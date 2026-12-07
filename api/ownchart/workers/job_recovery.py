"""Postgres is the job ledger; Redis is only the delivery queue (P1-6).

Every asynchronous lane keeps its state in a Postgres row. Redis holds
arq's queue entries and nothing that cannot be rebuilt from those rows.
After any Redis loss (restart without the append-only file, a flushed or
replaced volume, an OOM kill), the worker's startup hook and the periodic
sweep re-enqueue or close every row that was queued or in flight:

- vision extraction: ``extraction_jobs.status`` pending / running.
  Requeued; the task claims the row through ``arq_job_id``; closed as
  ``ExtractionAbandoned`` after ``MAX_EXTRACTION_INTERRUPTIONS``.
- PDF render: ``raw_metadata.pdf_render_status``
  (``pdf_render_job.recover_pdf_renders``).
- export: ``export_jobs.status`` (``export_job.recover_exports``).
- Auto Export push: ``raw_metadata.processing_status``. Pending is
  requeued; running is closed as failed, because its fact inserts are
  not idempotent and the app sends the window again on its next push.
- personal photo vision: ``raw_metadata.vision_queued_at``. Requeued;
  closed as ``VisionAbandoned`` after ``MAX_PHOTO_VISION_ATTEMPTS``.
- Episode Intelligence / Make Sense: ``sensemaking_jobs.status`` and the
  conversation scope. These run in the api process, not arq; a run left
  open is closed as failed with a message in the thread.
- clinical notes: ``raw_metadata.extraction_status``, requeued at api
  startup (``routes/connectors.reenqueue_stranded_clinical_notes``).
- Google Calendar sync: no queued state; the upsert is idempotent and
  the next trigger syncs again.

Every requeue is safe against duplicate delivery: each task claims its
row under ``SELECT … FOR UPDATE`` and a second copy returns without work.
A row whose run keeps killing the worker is closed after a fixed number
of tries, so a poison job cannot loop forever. Before requeueing, the
sweep reads arq's queue and skips rows that still have a job there, so
a long queue does not collect copies.

Recovery runs only inside a real worker (``ctx["redis"]`` set). The
stored failure codes are fixed strings; no exception text is written.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, select

from ..core.db import SessionLocal
from ..core.logger import get_logger
from ..models.conversation import Conversation, ConversationMessage
from ..models.extraction_job import ExtractionJob
from ..models.sensemaking_job import SensemakingJob
from ..models.source_document import SourceDocument

log = get_logger("ownchart.workers.job_recovery")

EXTRACTION_TASK = "extract_pages_task"
AUTO_EXPORT_TASK = "process_auto_export_push"
PHOTO_VISION_TASK = "process_personal_photo"

# A queued row older than this with no arq job behind it lost its enqueue.
PENDING_STALE_AFTER = timedelta(minutes=10)
# Must exceed WorkerSettings.job_timeout (4 h) so a sweep never takes a
# row arq is still running.
RUNNING_STALE_AFTER = timedelta(hours=4, minutes=15)
# Episode Intelligence and Make Sense run inside the api process for
# well under a minute; a row still open after this lost its process.
SENSEMAKING_STALE_AFTER = timedelta(minutes=30)

MAX_EXTRACTION_INTERRUPTIONS = 3
EXTRACTION_ABANDONED = "ExtractionAbandoned"
INTERRUPTED_PREFIX = "WorkerInterrupted x"

MAX_PHOTO_VISION_ATTEMPTS = 3
PHOTO_VISION_ABANDONED = "VisionAbandoned"
# raw_metadata keys a photo-vision run owns; all removed when it ends.
PHOTO_RUN_KEYS = ("vision_queued_at", "vision_attempts", "vision_run_id", "vision_started_at")

AUTO_EXPORT_INTERRUPTED = "ProcessingInterrupted"
SENSEMAKING_INTERRUPTED = "interrupted: the server restarted before the run finished"
EI_INTERRUPTED_MESSAGE = (
    "OwnChart was restarted before it finished reading your record for "
    "this question. Nothing more will arrive in this thread; ask again "
    "to start a new run."
)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(ts: datetime | None) -> datetime | None:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


async def queued_row_ids(pool: Any, task: str) -> set[str] | None:
    """Row ids that Redis holds a queued or running ``task`` job for.

    arq keeps a job in its queue until it finishes, so this covers
    running jobs too. ``None`` when the queue cannot be read: callers
    then requeue nothing, so a Redis hiccup never causes duplicates.
    """
    try:
        jobs = await pool.queued_jobs()
    except Exception as e:  # noqa: BLE001
        log.warning("job_recovery_queue_unreadable", task=task, error_type=type(e).__name__)
        return None
    return {
        str(j.args[0]) for j in jobs
        if getattr(j, "function", None) == task and getattr(j, "args", None)
    }


async def _enqueue(pool: Any, task: str, arg: str) -> str | None:
    try:
        job = await pool.enqueue_job(task, arg)
    except Exception as e:  # noqa: BLE001
        log.warning("job_recovery_enqueue_failed", task=task, row_id=arg,
                    error_type=type(e).__name__)
        return None
    return getattr(job, "job_id", None) or ""


# ---------------------------------------------------------------------------
# Vision extraction


def interruptions(error: str | None) -> int:
    """How many times recovery has restarted this extraction."""
    if error and error.startswith(INTERRUPTED_PREFIX):
        try:
            return int(error[len(INTERRUPTED_PREFIX):])
        except ValueError:
            return 0
    return 0


def plan_extraction(
    job: ExtractionJob, *, now: datetime, at_startup: bool, alive: bool,
) -> str:
    """``skip`` / ``requeue`` / ``restart`` / ``abandon`` for one row (pure).

    ``alive`` = Redis still holds the row's arq job (queued or running).
    ``restart`` = a running row whose worker is gone: count the
    interruption, put it back to pending and requeue.
    """
    if job.status == "pending":
        if alive:
            return "skip"
        created = _aware(job.created_at)
        if at_startup or created is None or now - created > PENDING_STALE_AFTER:
            return "requeue"
        # Young and not in Redis yet: the api may be between its commit
        # and its enqueue.
        return "skip"
    # running. At startup nothing runs yet (one worker container). Later,
    # a row inside the job timeout may still be running in this worker
    # even if Redis lost its key; leave it until it is past the timeout.
    started = _aware(job.started_at)
    if not at_startup and started is not None and now - started <= RUNNING_STALE_AFTER:
        return "skip"
    if interruptions(job.error) + 1 >= MAX_EXTRACTION_INTERRUPTIONS:
        return "abandon"
    return "restart"


async def recover_extraction_jobs(ctx: dict[str, Any], *, at_startup: bool) -> int:
    pool = ctx.get("redis")
    if pool is None:
        log.warning("extraction_recovery_skipped_no_redis_pool")
        return 0
    queued = await queued_row_ids(pool, EXTRACTION_TASK)
    if queued is None:
        return 0
    now = _now()
    requeue: list[uuid.UUID] = []
    abandoned: list[str] = []
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(ExtractionJob)
            .where(ExtractionJob.status.in_(("pending", "running")))
            .where(ExtractionJob.completed_at.is_(None))
            .with_for_update()
        )).scalars().all()
        for job in rows:
            alive = str(job.id) in queued
            action = plan_extraction(job, now=now, at_startup=at_startup, alive=alive)
            if action == "skip":
                continue
            if action == "abandon":
                job.status = "failed"
                job.error = EXTRACTION_ABANDONED
                job.completed_at = now
                abandoned.append(str(job.id))
                continue
            if action == "restart":
                job.error = f"{INTERRUPTED_PREFIX}{interruptions(job.error) + 1}"
                job.status = "pending"
            # The new run claims the row; the old owner no longer counts.
            job.arq_job_id = None
            requeue.append(job.id)
        await db.commit()

    for jid in abandoned:
        log.warning("extraction_recovery_abandoned", job_id=jid)
    for job_uuid in requeue:
        if await _enqueue(pool, EXTRACTION_TASK, str(job_uuid)) is not None:
            log.info("extraction_recovery_reenqueued", job_id=str(job_uuid))
    return len(requeue)


# ---------------------------------------------------------------------------
# Auto Export push


def plan_auto_export(
    meta: dict[str, Any], *, created_at: datetime | None, now: datetime,
    at_startup: bool, alive: bool = False,
) -> str:
    """``skip`` / ``requeue`` / ``close`` for one push source (pure).

    A pending push never started, so requeueing it is safe. A running one
    may have committed some fact batches; running it again would insert
    those again, so it is closed as failed. The Health Auto Export app
    sends the full window again on its next push.
    """
    status = meta.get("processing_status")
    if status == "pending":
        if alive:
            return "skip"
        created = _aware(created_at)
        if at_startup or created is None or now - created > PENDING_STALE_AFTER:
            return "requeue"
        return "skip"
    if status == "running":
        started = _parse_ts(meta.get("processing_started_at"))
        if not at_startup and started is not None and now - started <= RUNNING_STALE_AFTER:
            return "skip"
        return "close"
    return "skip"


async def recover_auto_export_pushes(ctx: dict[str, Any], *, at_startup: bool) -> int:
    pool = ctx.get("redis")
    if pool is None:
        log.warning("auto_export_recovery_skipped_no_redis_pool")
        return 0
    queued = await queued_row_ids(pool, AUTO_EXPORT_TASK)
    if queued is None:
        return 0
    now = _now()
    status_col = SourceDocument.raw_metadata["processing_status"].astext
    requeue: list[uuid.UUID] = []
    closed = 0
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(SourceDocument)
            .where(status_col.in_(("pending", "running")))
            .with_for_update()
        )).scalars().all()
        for src in rows:
            meta = dict(src.raw_metadata or {})
            alive = str(src.id) in queued
            action = plan_auto_export(
                meta, created_at=src.created_at, now=now, at_startup=at_startup,
                alive=alive,
            )
            if action == "requeue":
                requeue.append(src.id)
            elif action == "close":
                meta["processing_status"] = "failed"
                meta["processing_error"] = AUTO_EXPORT_INTERRUPTED
                meta["processing_completed_at"] = now.isoformat()
                src.raw_metadata = meta
                closed += 1
        await db.commit()
    if closed:
        log.warning("auto_export_recovery_closed", count=closed)
    for sid in requeue:
        if await _enqueue(pool, AUTO_EXPORT_TASK, str(sid)) is not None:
            log.info("auto_export_recovery_reenqueued", source_id=str(sid))
    return len(requeue)


# ---------------------------------------------------------------------------
# Personal photo vision


def photo_run_active(meta: dict[str, Any], run_id: str | None, *, now: datetime) -> bool:
    """Another run claimed this photo and may still be running (pure)."""
    owner = meta.get("vision_run_id")
    if not owner or owner == run_id:
        return False
    started = _parse_ts(meta.get("vision_started_at"))
    return started is not None and now - started <= RUNNING_STALE_AFTER


def plan_photo_vision(
    meta: dict[str, Any], *, now: datetime, at_startup: bool, alive: bool = False,
) -> str:
    """``skip`` / ``requeue`` / ``abandon`` for one photo (pure).

    ``vision_queued_at`` is stamped when vision is enqueued and removed
    when the worker finishes (either way), so its presence means work is
    owed. ``vision_attempts`` counts recovery requeues.
    """
    queued = _parse_ts(meta.get("vision_queued_at"))
    if queued is None or alive:
        return "skip"
    if not at_startup and now - queued <= PENDING_STALE_AFTER:
        return "skip"
    # A run that started inside the job timeout may still be going in this
    # worker even if Redis lost its entry. At startup nothing runs yet.
    if not at_startup and photo_run_active(meta, None, now=now):
        return "skip"
    if int(meta.get("vision_attempts") or 0) >= MAX_PHOTO_VISION_ATTEMPTS:
        return "abandon"
    return "requeue"


async def recover_photo_vision(ctx: dict[str, Any], *, at_startup: bool) -> int:
    pool = ctx.get("redis")
    if pool is None:
        log.warning("photo_vision_recovery_skipped_no_redis_pool")
        return 0
    queued = await queued_row_ids(pool, PHOTO_VISION_TASK)
    if queued is None:
        return 0
    now = _now()
    requeue: list[uuid.UUID] = []
    abandoned = 0
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(SourceDocument)
            .where(SourceDocument.source_type == "photo")
            .where(SourceDocument.raw_metadata.has_key("vision_queued_at"))
            .with_for_update()
        )).scalars().all()
        for src in rows:
            meta = dict(src.raw_metadata or {})
            alive = str(src.id) in queued
            action = plan_photo_vision(meta, now=now, at_startup=at_startup, alive=alive)
            if action == "skip":
                continue
            if action == "abandon":
                for key in PHOTO_RUN_KEYS:
                    meta.pop(key, None)
                meta["vision_pending"] = False
                meta["vision_failed"] = PHOTO_VISION_ABANDONED
                abandoned += 1
            else:
                meta["vision_attempts"] = int(meta.get("vision_attempts") or 0) + 1
                meta["vision_queued_at"] = now.isoformat()
                meta.pop("vision_run_id", None)
                meta.pop("vision_started_at", None)
                requeue.append(src.id)
            src.raw_metadata = meta
        await db.commit()
    if abandoned:
        log.warning("photo_vision_recovery_abandoned", count=abandoned)
    for sid in requeue:
        if await _enqueue(pool, PHOTO_VISION_TASK, str(sid)) is not None:
            log.info("photo_vision_recovery_reenqueued", source_id=str(sid))
    return len(requeue)


# ---------------------------------------------------------------------------
# Episode Intelligence / Make Sense (api-process background work)


async def close_stranded_sensemaking(*, now: datetime | None = None) -> dict[str, int]:
    """Close Make Sense / EI runs whose api process died mid-run.

    They are not re-run: each run bills a model call, and the user may
    have moved on. The job is marked failed with a fixed reason and an
    Episode Intelligence thread still waiting gets an assistant message
    saying so, which ends the client's poll.
    """
    cutoff = (now or _now()) - SENSEMAKING_STALE_AFTER
    stamp = now or _now()
    jobs_closed = 0
    threads_closed = 0
    async with SessionLocal() as db:
        jobs = (await db.execute(
            select(SensemakingJob)
            .where(SensemakingJob.status.in_(("pending", "running")))
            .where(SensemakingJob.created_at < cutoff)
            .with_for_update(skip_locked=True)
        )).scalars().all()
        for job in jobs:
            job.status = "failed"
            job.error = SENSEMAKING_INTERRUPTED
            job.completed_at = stamp
            jobs_closed += 1

        has_reply = exists().where(
            ConversationMessage.conversation_id == Conversation.id,
            ConversationMessage.role == "assistant",
        )
        convs = (await db.execute(
            select(Conversation)
            .where(Conversation.kind == "episode_intelligence")
            .where(Conversation.scope["status"].astext == "running")
            .where(Conversation.created_at < cutoff)
            .where(~has_reply)
            .with_for_update(skip_locked=True)
        )).scalars().all()
        for conv in convs:
            scope = dict(conv.scope or {})
            scope["status"] = "failed"
            conv.scope = scope
            db.add(ConversationMessage(
                id=uuid.uuid4(),
                conversation_id=conv.id,
                user_id=conv.user_id,
                person_record_id=conv.person_record_id,
                role="assistant",
                content=EI_INTERRUPTED_MESSAGE,
                created_at=stamp,
            ))
            conv.last_message_at = stamp
            threads_closed += 1
        await db.commit()
    if jobs_closed or threads_closed:
        log.warning("sensemaking_recovery_closed", jobs=jobs_closed, threads=threads_closed)
    return {"jobs": jobs_closed, "threads": threads_closed}


async def recover_sensemaking(ctx: dict[str, Any]) -> dict[str, int]:
    if ctx.get("redis") is None:
        return {"jobs": 0, "threads": 0}
    return await close_stranded_sensemaking()


# ---------------------------------------------------------------------------
# Entry points


async def recover_all(ctx: dict[str, Any], *, at_startup: bool) -> dict[str, Any]:
    """Run every lane's recovery here; one failing does not skip the rest."""
    results: dict[str, Any] = {}
    steps = (
        ("extraction", lambda: recover_extraction_jobs(ctx, at_startup=at_startup)),
        ("auto_export", lambda: recover_auto_export_pushes(ctx, at_startup=at_startup)),
        ("photo_vision", lambda: recover_photo_vision(ctx, at_startup=at_startup)),
        ("sensemaking", lambda: recover_sensemaking(ctx)),
    )
    for name, step in steps:
        try:
            results[name] = await step()
        except Exception as e:  # noqa: BLE001
            log.warning("job_recovery_step_crashed", step=name, error_type=type(e).__name__)
            results[name] = None
    return results


async def sweep_stranded_jobs_cron(ctx: dict[str, Any]) -> dict[str, Any]:
    """Periodic arq cron: recover lanes that stalled without a restart,
    e.g. after Redis lost its queue while the worker kept running."""
    return await recover_all(ctx, at_startup=False)


__all__ = [
    "EXTRACTION_ABANDONED",
    "MAX_EXTRACTION_INTERRUPTIONS",
    "MAX_PHOTO_VISION_ATTEMPTS",
    "PHOTO_RUN_KEYS",
    "close_stranded_sensemaking",
    "interruptions",
    "plan_auto_export",
    "plan_extraction",
    "photo_run_active",
    "plan_photo_vision",
    "queued_row_ids",
    "recover_all",
    "recover_auto_export_pushes",
    "recover_extraction_jobs",
    "recover_photo_vision",
    "sweep_stranded_jobs_cron",
]
