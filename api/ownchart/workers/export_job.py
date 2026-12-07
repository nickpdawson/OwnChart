"""Arq job: build one record export off the request path (#26).

``POST /api/exports`` used to build the snapshot and render every file
inside the request handler, with no size limit. It now stores the job as
``pending``, commits, enqueues this job and returns.

State machine on ``ExportJob.status`` (run state in ``filters["_job"]``,
see ``exports/job_state.py``):

    pending ──claim──▶ running ──▶ completed
                          └──────▶ failed

The claim is a short ``SELECT … FOR UPDATE`` transaction, so a startup
re-enqueue racing arq's own retry cannot run the same job twice; the
loser sees ``running`` and returns. The snapshot is read in its own
session; rendering runs in a worker thread with no transaction open.
Every checkpoint (after the snapshot, after each file, at completion)
re-locks the row and checks that the claim is still ours and the job was
not deleted, so a user delete stops the run at the next checkpoint and
its files are removed.

Failures store a class name only (plus the size cap, which names no
record data). Mapper and filesystem messages can echo record text, and
``error_message`` is returned to clients.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.arq_pool import get_arq_pool
from ..core.config import get_settings
from ..core.db import SessionLocal
from ..core.logger import get_logger
from ..exports import job_state
from ..exports.audit import EXPORT_COMPLETED, EXPORT_FAILED, EXPORT_SUBJECT_TYPE
from ..exports.expiry import compute_export_expiry
from ..exports.runner import (
    ExportSizeLimitExceeded,
    RenderedFile,
    delete_job_files_on_disk,
    discard_run_dir,
    file_types_for,
    prepare_run_dir,
    publish_run,
    render_export_file,
)
from ..exports.snapshot import ExportSnapshot, build_export_snapshot
from ..models.audit_event import AuditEvent
from ..models.export_file import ExportFile
from ..models.export_job import ExportJob

log = get_logger("ownchart.workers.export")

TASK_NAME = "run_export"

# An export that kills the worker mid-run (OOM, timeout) is tried this
# many times in total, then marked failed with ABANDONED.
MAX_EXPORT_ATTEMPTS = 2
ABANDONED = "ExportAbandoned"
CANCELLED = "ExportCancelled"
# arq timeout for one export run. A real record renders in seconds; this
# only bounds a runaway.
EXPORT_JOB_TIMEOUT_SECONDS = 30 * 60
# The sweep treats a "pending" row older than this as a lost enqueue.
PENDING_STALE_AFTER = timedelta(minutes=10)
# A "running" row whose owner has not checkpointed for this long is
# presumed dead. Must exceed EXPORT_JOB_TIMEOUT_SECONDS so the sweep
# never resets a job arq is still running.
RUNNING_STALE_AFTER = timedelta(seconds=EXPORT_JOB_TIMEOUT_SECONDS) + timedelta(minutes=15)
# How long a cancelled run waits for its render thread to notice the
# cancel flag and remove its partial file.
_THREAD_DRAIN_SECONDS = 10.0


async def enqueue_export(job_id: str) -> str:
    """Queue the export job. Returns the arq job id."""
    pool = await get_arq_pool()
    job = await pool.enqueue_job(TASK_NAME, job_id)
    return job.job_id if job is not None else ""


class _ClaimLost(Exception):
    """The row was deleted, re-claimed or finished by someone else."""

    def __init__(self, deleted: bool) -> None:
        self.deleted = deleted
        super().__init__("claim lost")


def _now() -> datetime:
    return datetime.now(UTC)


def _data_dir() -> Path:
    return Path(get_settings().data_dir)


async def _lock_job(db: AsyncSession, job_uuid: uuid.UUID) -> ExportJob | None:
    row = await db.execute(
        select(ExportJob).where(ExportJob.id == job_uuid).with_for_update()
    )
    return row.scalar_one_or_none()


def _audit(job: ExportJob, event_type: str, detail: dict[str, Any]) -> AuditEvent:
    return AuditEvent(
        id=uuid.uuid4(),
        user_id=job.user_id,
        person_record_id=job.person_record_id,
        event_type=event_type,
        subject_type=EXPORT_SUBJECT_TYPE,
        subject_id=str(job.id),
        detail=detail,
        ip=None,
        user_agent=None,
        created_at=_now(),
    )


def _set_failed(job: ExportJob, code: str, message: str, now: datetime) -> None:
    job.status = "failed"
    job.failed_at = now
    job.error_message = message[:512]
    job.filters = job_state.with_run_state(
        job.filters,
        stage=job_state.STAGE_FAILED,
        error_code=code,
        claim=None,
        heartbeat_at=now.isoformat(),
    )


def _discard(job_uuid: uuid.UUID) -> None:
    """Remove every file of a job. Only for a job no live run owns:
    failed by this run, abandoned, or deleted by the user."""
    delete_job_files_on_disk(data_dir=_data_dir(), job_id=job_uuid)


def _discard_run(job_uuid: uuid.UUID, claim: str) -> None:
    """Remove this run's staging directory and nothing else."""
    discard_run_dir(data_dir=_data_dir(), job_id=job_uuid, claim=claim)


async def _checkpoint(job_uuid: uuid.UUID, claim: str, **changes: Any) -> None:
    """Record progress if the run still owns the row; raise _ClaimLost
    otherwise."""
    async with SessionLocal() as db:
        job = await _lock_job(db, job_uuid)
        if job is None:
            await db.rollback()
            raise _ClaimLost(deleted=True)
        state = job_state.run_state(job.filters)
        # Read before rollback: rollback expires the instance.
        deleted = job.deleted_at is not None
        if deleted or state.get("claim") != claim or job.status != "running":
            await db.rollback()
            raise _ClaimLost(deleted=deleted)
        job.filters = job_state.with_run_state(
            job.filters, heartbeat_at=_now().isoformat(), **changes,
        )
        await db.commit()


async def _mark_failed(job_uuid: uuid.UUID, claim: str, code: str, message: str) -> bool:
    """Record a failure if this run still owns the row. Returns whether
    it did, so the caller knows the job directory is its to delete."""
    async with SessionLocal() as db:
        job = await _lock_job(db, job_uuid)
        if job is None:
            await db.rollback()
            return True
        deleted = job.deleted_at is not None
        if job_state.run_state(job.filters).get("claim") != claim or job.status != "running":
            await db.rollback()
            return deleted
        _set_failed(job, code, message, _now())
        if job.deleted_at is None:
            db.add(_audit(job, EXPORT_FAILED, {"status": "failed", "error_code": code}))
        await db.commit()
        return True


async def _fail(job_uuid: uuid.UUID, claim: str, code: str, message: str) -> None:
    await asyncio.to_thread(_discard_run, job_uuid, claim)
    if await _mark_failed(job_uuid, claim, code, message):
        # The row was ours (or deleted): nothing in the job directory is
        # anyone else's any more.
        await asyncio.to_thread(_discard, job_uuid)


async def _release_claim(job_uuid: uuid.UUID, claim: str) -> None:
    """Hand a cancelled run's row back as "pending" so arq's re-run (or
    the next sweep) can claim it. The attempt counter is kept, so the
    claim step's cap still ends a timeout loop."""
    async with SessionLocal() as db:
        job = await _lock_job(db, job_uuid)
        if job is None or job.status != "running" or (
            job_state.run_state(job.filters).get("claim") != claim
        ):
            await db.rollback()
            return
        job.status = "pending"
        job.filters = job_state.with_run_state(
            job.filters, stage=job_state.STAGE_QUEUED, claim=None,
            items_done=0, bytes_written=0,
        )
        await db.commit()


async def run_export(ctx: dict[str, Any], job_id: str) -> dict[str, Any]:
    """Build every file for one export job and mark it completed."""
    job_uuid = uuid.UUID(job_id)
    claim = uuid.uuid4().hex

    # 1. Claim.
    async with SessionLocal() as db:
        job = await _lock_job(db, job_uuid)
        if job is None:
            log.warning("export_job_missing", job_id=job_id)
            return {"status": "missing"}
        if job.deleted_at is not None or job.status != "pending":
            current = job.status
            await db.rollback()
            log.info("export_job_skipped", job_id=job_id, status=current)
            return {"status": "skipped", "job_status": current}
        state = job_state.run_state(job.filters)
        attempts = int(state.get("attempts") or 0) + 1
        now = _now()
        if attempts > MAX_EXPORT_ATTEMPTS:
            _set_failed(job, ABANDONED, ABANDONED, now)
            db.add(_audit(job, EXPORT_FAILED, {"status": "failed", "error_code": ABANDONED}))
            await db.commit()
            await asyncio.to_thread(_discard, job_uuid)
            log.warning("export_job_abandoned", job_id=job_id, attempts=attempts - 1)
            return {"status": "failed", "error": ABANDONED}
        job.status = "running"
        job.started_at = now
        job.filters = job_state.with_run_state(
            job.filters,
            stage=job_state.STAGE_SNAPSHOT,
            claim=claim,
            attempts=attempts,
            heartbeat_at=now.isoformat(),
            items_done=0,
            bytes_written=0,
        )
        person_record_id = job.person_record_id
        requested_format = job.requested_format
        filters = job_state.user_filters(job.filters)
        await db.commit()

    log.info("export_job_started", job_id=job_id, attempt=attempts)

    cancel = threading.Event()
    try:
        return await _run_claimed(
            job_uuid, claim, cancel,
            person_record_id=person_record_id,
            requested_format=requested_format,
            filters=filters,
        )
    except asyncio.CancelledError:
        # A graceful worker shutdown (deploy) or arq's job timeout. arq
        # re-runs jobs cancelled by shutdown, so hand the row back as
        # "pending" rather than failing it; an export that times out
        # twice hits MAX_EXPORT_ATTEMPTS at the next claim.
        cancel.set()
        log.warning("export_job_cancelled", job_id=job_id)
        await asyncio.shield(_discard_and_release(job_uuid, claim))
        raise


async def _discard_and_release(job_uuid: uuid.UUID, claim: str) -> None:
    # Only this run's staging goes: published files and other runs'
    # staging are not ours to delete, even if the cancel arrived after
    # completion or after another run took the row over.
    await asyncio.to_thread(_discard_run, job_uuid, claim)
    await _release_claim(job_uuid, claim)


async def _render_in_thread(
    snapshot: ExportSnapshot,
    cancel: threading.Event,
    **kwargs: Any,
) -> RenderedFile:
    """Run one file render in a thread. On cancellation, flag the thread
    and wait (bounded) for it to stop and remove its ``.part`` file, so
    nothing keeps writing after the job has let go of the row."""
    task = asyncio.ensure_future(
        asyncio.to_thread(render_export_file, snapshot, cancel=cancel, **kwargs)
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel.set()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=_THREAD_DRAIN_SECONDS)
        except BaseException as e:  # noqa: BLE001 — the thread's own outcome is moot now
            log.info("export_render_thread_stopped", outcome=type(e).__name__)
        raise


async def _run_claimed(
    job_uuid: uuid.UUID,
    claim: str,
    cancel: threading.Event,
    *,
    person_record_id: uuid.UUID,
    requested_format: str,
    filters: dict[str, Any] | None,
) -> dict[str, Any]:
    job_id = str(job_uuid)
    data_dir = _data_dir()
    max_bytes = int(get_settings().export_max_bytes)
    try:
        # 2. Snapshot: read-only, record-scoped, its own session.
        async with SessionLocal() as db:
            snapshot = await build_export_snapshot(
                db,
                person_record_id=person_record_id,
                now=_now(),
                filters=filters,
            )
            await db.rollback()

        types = file_types_for(requested_format)
        await _checkpoint(
            job_uuid, claim,
            stage=job_state.STAGE_RENDERING, items_total=len(types), items_done=0,
        )

        # 3. Render each file in a thread, under one shared byte budget.
        out_dir = await asyncio.to_thread(
            prepare_run_dir, data_dir=data_dir, job_id=job_uuid, claim=claim,
        )
        rendered: list[RenderedFile] = []
        written = 0
        for file_type in types:
            f = await _render_in_thread(
                snapshot, cancel,
                file_type=file_type,
                out_dir=out_dir,
                budget=max_bytes - written,
                max_bytes=max_bytes,
            )
            rendered.append(f)
            written += f.byte_size
            await _checkpoint(
                job_uuid, claim, items_done=len(rendered), bytes_written=written,
            )

        # 4. Complete if the claim is still ours.
        async with SessionLocal() as db:
            job = await _lock_job(db, job_uuid)
            deleted = job is None or job.deleted_at is not None
            if deleted or job is None or job.status != "running" or (
                job_state.run_state(job.filters).get("claim") != claim
            ):
                await db.rollback()
                raise _ClaimLost(deleted=deleted)
            # Publish under the row lock: only the claim holder moves files
            # into the job directory.
            rendered = await asyncio.to_thread(
                publish_run, data_dir=data_dir, job_id=job_uuid, claim=claim, files=rendered,
            )
            for f in rendered:
                db.add(ExportFile(
                    id=uuid.uuid4(),
                    export_job_id=job.id,
                    person_record_id=job.person_record_id,
                    file_type=f.file_type,
                    storage_uri=f"file://{f.path}",
                    byte_size=f.byte_size,
                    sha256=f.sha256,
                ))
            done_at = _now()
            job.status = "completed"
            job.completed_at = done_at
            job.expires_at = compute_export_expiry(completed_at=done_at)
            job.filters = job_state.with_run_state(
                job.filters,
                stage=job_state.STAGE_COMPLETED,
                claim=None,
                heartbeat_at=done_at.isoformat(),
            )
            db.add(_audit(job, EXPORT_COMPLETED, {"requested_format": job.requested_format}))
            await db.commit()
    except _ClaimLost as lost:
        cancel.set()
        if lost.deleted:
            # The user deleted the export mid-run: its bytes go now.
            await asyncio.to_thread(_discard, job_uuid)
        else:
            # Another run owns the row; leave its files alone.
            await asyncio.to_thread(_discard_run, job_uuid, claim)
        log.info("export_job_claim_lost", job_id=job_id, deleted=lost.deleted)
        return {"status": "deleted" if lost.deleted else "superseded"}
    except ExportSizeLimitExceeded as e:
        log.warning("export_job_too_large", job_id=job_id, max_bytes=max_bytes)
        await _fail(job_uuid, claim, e.code, f"{e.code}: {e}")
        return {"status": "failed", "error": e.code}
    except Exception as e:  # noqa: BLE001
        code = type(e).__name__
        log.warning("export_job_failed", job_id=job_id, error_type=code)
        await _fail(job_uuid, claim, code, code)
        return {"status": "failed", "error": code}

    log.info(
        "export_job_completed",
        job_id=job_id,
        file_count=len(rendered),
        bytes_written=written,
    )
    return {"status": "completed", "file_count": len(rendered), "bytes_written": written}


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _aware(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


async def recover_exports(ctx: dict[str, Any], *, at_startup: bool) -> int:
    """Requeue exports stranded in "pending" or "running".

    At worker startup every in-flight row counts: one worker container
    runs these jobs, so nothing is running yet and a "running" row means
    the previous worker died mid-job. The periodic sweep only takes rows
    that have waited longer than a live job could: "pending" past
    PENDING_STALE_AFTER (the enqueue was lost) and "running" with no
    checkpoint for RUNNING_STALE_AFTER (the api-process fallback died
    with its process).

    A "running" row that already used MAX_EXPORT_ATTEMPTS is marked
    failed instead of requeued, so an export that crashes or OOM-kills
    the worker cannot put it in a restart loop. A soft-deleted in-flight
    row is closed as failed and its files removed. A duplicate of a job
    arq still holds is harmless: the claim step lets only one copy run.
    """
    pool = ctx.get("redis")
    if pool is None:
        log.warning("export_recovery_skipped_no_redis_pool")
        return 0
    now = _now()
    requeue: list[str] = []
    discard: list[uuid.UUID] = []
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(ExportJob)
            .where(ExportJob.status.in_(("pending", "running")))
            .with_for_update()
        )).scalars().all()
        for job in rows:
            state = job_state.run_state(job.filters)
            if job.deleted_at is not None:
                _set_failed(job, CANCELLED, CANCELLED, now)
                discard.append(job.id)
                continue
            if job.status == "pending":
                requested = _aware(job.requested_at)
                if at_startup or requested is None or now - requested > PENDING_STALE_AFTER:
                    requeue.append(str(job.id))
                continue
            beat = _parse_ts(state.get("heartbeat_at")) or _aware(job.started_at)
            if not at_startup and beat is not None and now - beat <= RUNNING_STALE_AFTER:
                continue
            if int(state.get("attempts") or 0) >= MAX_EXPORT_ATTEMPTS:
                _set_failed(job, ABANDONED, ABANDONED, now)
                db.add(_audit(job, EXPORT_FAILED, {"status": "failed", "error_code": ABANDONED}))
                discard.append(job.id)
                continue
            job.status = "pending"
            job.filters = job_state.with_run_state(
                job.filters, stage=job_state.STAGE_QUEUED, claim=None,
                items_done=0, bytes_written=0,
            )
            requeue.append(str(job.id))
        await db.commit()

    for jid in discard:
        await asyncio.to_thread(_discard, jid)
        log.warning("export_recovery_closed", job_id=str(jid))
    for sid in requeue:
        try:
            await pool.enqueue_job(TASK_NAME, sid)
            log.info("export_recovery_reenqueued", job_id=sid)
        except Exception as e:  # noqa: BLE001
            log.warning("export_recovery_failed", job_id=sid, error_type=type(e).__name__)
    if not requeue and not discard:
        log.info("export_recovery_clean", at_startup=at_startup)
    return len(requeue)


async def reenqueue_stranded_exports(ctx: dict[str, Any]) -> int:
    """Worker startup hook."""
    return await recover_exports(ctx, at_startup=True)


async def sweep_stale_exports_cron(ctx: dict[str, Any]) -> int:
    """Periodic arq cron: requeue exports that stalled without a restart."""
    return await recover_exports(ctx, at_startup=False)
