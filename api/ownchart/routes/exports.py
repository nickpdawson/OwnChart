"""Export routes (M02 Slice 4).

Five endpoints, all under /api/exports/*, all wired through the
Slice 1 perimeter (AuthContext + require_role + person_record_id
stamping + cross-record 404):

  POST   /api/exports                 caregiver+ — request a new export;
                                      a caregiver also confirms their
                                      password (#128)
  GET    /api/exports                 viewer+    — list active exports
  GET    /api/exports/{id}            viewer+    — one export's metadata
  GET    /api/exports/{id}/download   viewer+    — stream a rendered file
  DELETE /api/exports/{id}            caregiver+ — soft-delete (deleted_at)

PM revised Group-C: owner/caregiver only on writes; viewer can list
+ download (their own record's exports). The role split mirrors
Slice 3's calendar split.

POST stores the job as ``pending`` and hands it to the ``run_export``
arq job (#26); the snapshot and files are built off the request path,
under the ``export_max_bytes`` cap. Each record may have at most
MAX_IN_FLIGHT_PER_RECORD exports pending or running at once.

Audit events across the lifecycle:
  POST /api/exports               → EXPORT_REQUESTED
  worker (workers/export_job.py)  → EXPORT_COMPLETED or EXPORT_FAILED
  GET  /api/exports/{id}/download → EXPORT_DOWNLOADED
  DELETE /api/exports/{id}        → EXPORT_DELETED
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth_context import AuthContext, require_role
from ..core.config import get_settings
from ..core.db import get_session
from ..core.demo_session import apply_demo_session_scope, demo_session_matches
from ..core.rate_limit import enforce_rate_limit
from ..core.security import verify_password
from ..exports import (
    EXPORT_DELETED,
    EXPORT_DOWNLOADED,
    EXPORT_REQUESTED,
    job_state,
)
from ..exports.audit import EXPORT_SUBJECT_TYPE
from ..exports.runner import (
    delete_job_files_on_disk,
    resolve_file_path_for_download,
)
from ..models.audit_event import AuditEvent
from ..models.export_file import ExportFile
from ..models.export_job import ExportJob
from ..workers.export_job import (
    CANCELLED,
    EXPORT_JOB_TIMEOUT_SECONDS,
    enqueue_export,
    run_export,
)

router = APIRouter()
log = logging.getLogger("ownchart.routes.exports")

# Pending + running exports allowed per record (per visitor in demo
# mode). Each one holds a snapshot in memory and up to export_max_bytes
# on disk; two covers "one running, one queued behind it".
MAX_IN_FLIGHT_PER_RECORD = 2
# POST waits this long for a small export to finish so the response can
# carry the files, as it did when exports ran inline. The wait is an
# await on the job, not work on the event loop.
INLINE_WAIT_SECONDS = 2.0
_POLL_SECONDS = 0.1
# Namespace for the per-record advisory lock that serializes the
# in-flight count check with the insert.
_EXPORT_LOCK_NAMESPACE = 0x0E5C
# Strong references to in-process fallback runs (Redis down); the event
# loop only keeps weak ones.
_fallback_tasks: set[asyncio.Task[Any]] = set()


# ---------------------------------------------------------------------------
# IO shapes


class ExportFilters(BaseModel):
    """Section D — request-time filter envelope.

    `domains` is a non-empty subset of {clinical, body_signals,
    calendar}. The UI shows AI summaries as "coming soon" since
    the backend doesn't surface conversations into the snapshot
    yet; if the option is ever wired we'll add the value here.

    `date_range_kind = 'custom'` requires `date_range_start`; the
    end defaults to now() at snapshot time when omitted.
    """
    date_range_kind: Literal["all", "last_90d", "last_1y", "custom"] = "all"
    date_range_start: datetime | None = None
    date_range_end: datetime | None = None
    domains: list[Literal["clinical", "body_signals", "calendar"]] = Field(
        default_factory=lambda: ["clinical", "body_signals", "calendar"],
    )


class CreateExportRequest(BaseModel):
    requested_format: Literal[
        "ownchart_json", "txt", "pictal_json", "all"
    ] = "all"
    filters: ExportFilters = Field(default_factory=ExportFilters)
    # Required when the caller is not an owner of the record (#128).
    # SecretStr keeps it out of reprs and logs. A value over max_length
    # comes back in FastAPI's 422 body, to the same client that sent it.
    current_password: SecretStr | None = Field(default=None, max_length=1024)


class ExportFileOut(BaseModel):
    id: str
    file_type: str
    byte_size: int | None
    sha256: str | None


class ExportJobOut(BaseModel):
    id: str
    requested_format: str
    status: str
    requested_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    failed_at: datetime | None
    expires_at: datetime | None
    error_message: str | None
    files: list[ExportFileOut] = Field(default_factory=list)
    # Section D — echo the filter envelope so the UI can render
    # "From the last 90 days, clinical + body signals" next to each
    # job. None for pre-Section-D rows.
    filters: dict | None = None
    # #26 progress. stage: queued | snapshot | rendering | completed |
    # failed. items_* count files; bytes_written is the total on disk.
    stage: str | None = None
    progress_pct: int = 0
    items_done: int = 0
    items_total: int | None = None
    bytes_written: int | None = None
    error_code: str | None = None
    max_bytes: int = 0


# ---------------------------------------------------------------------------
# Helpers


def _job_to_out(
    job: ExportJob, files: list[ExportFile],
) -> ExportJobOut:
    state = job_state.run_state(job.filters)
    stage = state.get("stage")
    if stage is None:
        # Rows from before #26 carry no run state.
        stage = {"pending": job_state.STAGE_QUEUED}.get(job.status, job.status)
    items_total = state.get("items_total")
    return ExportJobOut(
        id=str(job.id),
        requested_format=job.requested_format,
        status=job.status,
        requested_at=job.requested_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        failed_at=job.failed_at,
        expires_at=job.expires_at,
        error_message=job.error_message,
        files=[
            ExportFileOut(
                id=str(f.id),
                file_type=f.file_type,
                byte_size=f.byte_size,
                sha256=f.sha256,
            )
            for f in files
        ],
        filters=job_state.user_filters(job.filters),
        stage=stage,
        progress_pct=job_state.progress_pct(job.status, state),
        items_done=int(state.get("items_done") or 0),
        items_total=int(items_total) if items_total is not None else None,
        bytes_written=(
            int(state["bytes_written"]) if state.get("bytes_written") is not None else None
        ),
        error_code=state.get("error_code"),
        max_bytes=int(get_settings().export_max_bytes),
    )


def _visible(job: ExportJob, request: Request) -> bool:
    """Demo mode: each visitor of the shared demo account sees only the
    exports they requested. Always True outside demo mode."""
    return demo_session_matches(job_state.run_state(job.filters), request)


async def _lock_record_exports(db: AsyncSession, record_id: uuid.UUID) -> None:
    """Serialize export creation per record so two concurrent POSTs
    cannot both pass the in-flight check. Released at commit. No-op on
    non-Postgres backends (the test fakes)."""
    try:
        dialect_name = db.get_bind().dialect.name
    except Exception:  # noqa: BLE001 — test fakes have no bind
        return
    if dialect_name != "postgresql":
        return
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:ns, hashtext(:rid))"),
        {"ns": _EXPORT_LOCK_NAMESPACE, "rid": str(record_id)},
    )


async def _in_flight_count(
    db: AsyncSession, record_id: uuid.UUID, request: Request,
) -> int:
    jobs = (await db.execute(
        select(ExportJob)
        .where(ExportJob.person_record_id == record_id)
        .where(ExportJob.status.in_(("pending", "running")))
        .where(ExportJob.deleted_at.is_(None))
    )).scalars().all()
    return sum(1 for j in jobs if _visible(j, request))


def _start_fallback(job_id: str) -> asyncio.Task[Any]:
    # Same time limit arq applies in the worker, so a stuck in-process
    # run is cancelled (and hands the row back) rather than left for
    # the sweep to race.
    task = asyncio.create_task(
        asyncio.wait_for(run_export({}, job_id), timeout=EXPORT_JOB_TIMEOUT_SECONDS)
    )
    _fallback_tasks.add(task)
    task.add_done_callback(_fallback_done)
    return task


def _fallback_done(task: asyncio.Task[Any]) -> None:
    _fallback_tasks.discard(task)
    # Read the outcome so a timeout or crash is logged once, by class
    # name, instead of asyncio's "exception was never retrieved".
    if not task.cancelled() and task.exception() is not None:
        log.warning(
            "export_fallback_failed",
            extra={"error_type": type(task.exception()).__name__},
        )


async def _schedule(job_id: str) -> asyncio.Task[Any] | None:
    """Queue the job for the worker. If Redis is down, run it in this
    process as a task; the job keeps rendering in a thread either way,
    and the worker's sweep requeues it if this process dies first.
    Returns the fallback task, or None when queued."""
    try:
        await enqueue_export(job_id)
        return None
    except Exception as e:  # noqa: BLE001
        log.warning(
            "export_enqueue_failed",
            extra={"export_job_id": job_id, "error_type": type(e).__name__},
        )
    return _start_fallback(job_id)


async def _wait_briefly(
    db: AsyncSession, job_id: uuid.UUID, task: asyncio.Task[Any] | None,
) -> None:
    """Give a small export up to INLINE_WAIT_SECONDS to finish. Never
    cancels the job: a timeout just means the client polls."""
    if task is not None:
        await asyncio.wait({task}, timeout=INLINE_WAIT_SECONDS)
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + INLINE_WAIT_SECONDS
    while loop.time() < deadline:
        status_now = (await db.execute(
            select(ExportJob.status).where(ExportJob.id == job_id)
        )).scalar_one_or_none()
        # End the read transaction between polls. Commit, not rollback:
        # rollback would expire the request's loaded rows.
        await db.commit()
        if status_now in ("completed", "failed", None):
            return
        await asyncio.sleep(_POLL_SECONDS)


def _filters_to_jsonb(f: ExportFilters) -> dict:
    """Pydantic → JSON-serializable dict for ExportJob.filters. Keeps
    the datetime → isoformat conversion explicit so the runner sees a
    deterministic shape regardless of how Pydantic v2 chose to dump."""
    out: dict[str, object] = {
        "date_range_kind": f.date_range_kind,
        "date_range_start": (
            f.date_range_start.isoformat() if f.date_range_start else None
        ),
        "date_range_end": (
            f.date_range_end.isoformat() if f.date_range_end else None
        ),
        "domains": list(f.domains),
    }
    return out


async def _emit_audit(
    db: AsyncSession,
    *,
    event_type: str,
    user_id: uuid.UUID,
    person_record_id: uuid.UUID,
    subject_id: uuid.UUID,
    detail: dict | None = None,
    request: Request | None = None,
) -> None:
    """Append-only AuditEvent insert. The export lifecycle emits five
    distinct event_types via this helper so the audit query layer
    has a uniform shape to filter on."""
    db.add(AuditEvent(
        id=uuid.uuid4(),
        user_id=user_id,
        person_record_id=person_record_id,
        event_type=event_type,
        subject_type=EXPORT_SUBJECT_TYPE,
        subject_id=str(subject_id),
        detail=detail or {},
        ip=(request.client.host if request and request.client else None),
        user_agent=(
            request.headers.get("user-agent") if request else None
        ),
        created_at=datetime.now(UTC),
    ))


def _password_matches(plain: str, hashed: str) -> bool:
    try:
        return verify_password(plain, hashed)
    except Exception:  # noqa: BLE001 - a malformed stored hash is a mismatch
        return False


async def _confirm_export_password(
    request: Request, ctx: AuthContext, password: SecretStr | None,
) -> None:
    """A full export copies the whole record off the instance. Owners can
    take one directly; anyone else with export rights (caregivers) must
    confirm their password, so a stolen session or an unlocked device is
    not enough to walk off with someone else's record (#128)."""
    if ctx.active_role == "owner":
        return
    if password is None or not password.get_secret_value():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "password_required",
                "message": (
                    "Enter your password to export a record you do not own."
                ),
            },
        )
    _s = get_settings()
    await enforce_rate_limit(
        request,
        bucket="export_password_recheck",
        max_attempts=_s.rate_limit_auth_max_attempts,
        window_seconds=_s.rate_limit_auth_window_seconds,
        identifier=f"user:{ctx.user.id}",
    )
    if not _password_matches(password.get_secret_value(), ctx.user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "invalid_current_password",
                "message": "Current password is incorrect.",
            },
        )


# ---------------------------------------------------------------------------
# POST /api/exports — create + (skeleton) run inline


@router.post(
    "",
    response_model=ExportJobOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_export(
    body: CreateExportRequest,
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> ExportJobOut:
    """Request a new export.

    Stores the job as ``pending``, emits EXPORT_REQUESTED, commits, and
    queues the ``run_export`` worker job. Returns 201 with the job; a
    small export usually finishes within INLINE_WAIT_SECONDS and comes
    back ``completed`` with its files, a larger one comes back
    ``pending``/``running`` and the client polls GET /api/exports.

    429 when the record already has MAX_IN_FLIGHT_PER_RECORD exports
    pending or running. 403 ``password_required`` /
    ``invalid_current_password`` when a non-owner omits or mistypes
    ``current_password``.
    """
    await _confirm_export_password(request, ctx, body.current_password)
    # Ids are read up front: the handler ends transactions below, and
    # ctx's ORM rows belong to this session.
    record_id = ctx.active_record_id
    user_id = ctx.user.id
    await _lock_record_exports(db, record_id)
    if await _in_flight_count(db, record_id, request) >= MAX_IN_FLIGHT_PER_RECORD:
        # Releases the advisory lock; commit (unlike rollback) does not
        # expire loaded rows, and nothing was written.
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "export_in_progress",
                "message": (
                    "An export for this record is already in progress. "
                    "Wait for it to finish, or delete it, then try again."
                ),
            },
        )

    now = datetime.now(UTC)
    filters_jsonb = _filters_to_jsonb(body.filters)
    run_init = apply_demo_session_scope(
        {"stage": job_state.STAGE_QUEUED, "attempts": 0}, request,
    )
    job = ExportJob(
        id=uuid.uuid4(),
        person_record_id=ctx.active_record_id,
        user_id=ctx.user.id,
        requested_at=now,
        requested_format=body.requested_format,
        status="pending",
        filters={**filters_jsonb, job_state.RUN_KEY: run_init},
    )
    db.add(job)
    await db.flush()  # establish job.id

    await _emit_audit(
        db,
        event_type=EXPORT_REQUESTED,
        user_id=user_id,
        person_record_id=record_id,
        subject_id=job.id,
        detail={
            "requested_format": body.requested_format,
            "filters": filters_jsonb,
        },
        request=request,
    )
    job_id = job.id
    await db.commit()

    # The row is committed before the job is queued, so the worker
    # always finds it.
    task = await _schedule(str(job_id))
    await _wait_briefly(db, job_id, task)

    fresh = (await db.execute(
        select(ExportJob)
        .where(ExportJob.id == job_id)
        .where(ExportJob.person_record_id == record_id)
        .execution_options(populate_existing=True)
    )).scalar_one()
    files = (await db.execute(
        select(ExportFile)
        .where(ExportFile.export_job_id == job_id)
        .where(ExportFile.person_record_id == record_id)
    )).scalars().all()
    out = _job_to_out(fresh, list(files))
    await db.commit()
    log.info(
        "export_requested",
        extra={
            "export_job_id": str(job_id),
            "requested_format": body.requested_format,
            "person_record_id": str(record_id),
            "status": out.status,
            "queued": task is None,
        },
    )
    return out


# ---------------------------------------------------------------------------
# GET /api/exports


@router.get("", response_model=list[ExportJobOut])
async def list_exports(
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> list[ExportJobOut]:
    """List the active (non-deleted) exports for the active record,
    most-recent first."""
    jobs = [j for j in (await db.execute(
        select(ExportJob)
        .where(ExportJob.person_record_id == ctx.active_record_id)
        .where(ExportJob.deleted_at.is_(None))
        .order_by(ExportJob.requested_at.desc())
    )).scalars().all() if _visible(j, request)]
    if not jobs:
        return []
    job_ids = [j.id for j in jobs]
    files = (await db.execute(
        select(ExportFile)
        .where(ExportFile.export_job_id.in_(job_ids))
        .where(ExportFile.person_record_id == ctx.active_record_id)
    )).scalars().all()
    by_job: dict[uuid.UUID, list[ExportFile]] = {}
    for f in files:
        by_job.setdefault(f.export_job_id, []).append(f)
    return [_job_to_out(j, by_job.get(j.id, [])) for j in jobs]


# ---------------------------------------------------------------------------
# GET /api/exports/{id}


@router.get("/{export_id}", response_model=ExportJobOut)
async def get_export(
    export_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> ExportJobOut:
    job = (await db.execute(
        select(ExportJob)
        .where(ExportJob.id == export_id)
        .where(ExportJob.person_record_id == ctx.active_record_id)
        .where(ExportJob.deleted_at.is_(None))
    )).scalar_one_or_none()
    if job is None or not _visible(job, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    files = (await db.execute(
        select(ExportFile)
        .where(ExportFile.export_job_id == job.id)
        .where(ExportFile.person_record_id == ctx.active_record_id)
    )).scalars().all()
    return _job_to_out(job, list(files))


# ---------------------------------------------------------------------------
# GET /api/exports/{id}/download


@router.get("/{export_id}/download")
async def download_export(
    export_id: uuid.UUID,
    request: Request,
    file_type: Literal["ownchart_json", "txt", "pictal_json"] = Query(...),
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
):
    """Stream one rendered file. Emits EXPORT_DOWNLOADED audit event
    on success.

    Five rejection paths (Slice 4 hardening per PM 2026-05-19):
      404 — cross-record probe, missing row, or soft-deleted.
      409 — job not yet completed (still pending or running).
      410 — past expires_at (TTL elapsed; purge worker hasn't run
            yet but the file is conceptually gone).
      404 — requested file_type not produced by this job.
      410 — file on disk missing (purged early or never written).
    """
    job = (await db.execute(
        select(ExportJob)
        .where(ExportJob.id == export_id)
        .where(ExportJob.person_record_id == ctx.active_record_id)
        .where(ExportJob.deleted_at.is_(None))
    )).scalar_one_or_none()
    if job is None or not _visible(job, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if job.status != "completed":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"export status is {job.status!r}; not ready for download",
        )
    # Expired-but-not-yet-purged: the purge worker runs hourly, so
    # there's a window between expires_at < now() and the worker's
    # next pass where the row is technically still here. Refuse the
    # download — the user-visible contract is "72 hours then gone."
    if job.expires_at is not None and job.expires_at < datetime.now(UTC):
        raise HTTPException(
            status.HTTP_410_GONE,
            detail="export has expired (past 72-hour TTL)",
        )

    file_row = (await db.execute(
        select(ExportFile)
        .where(ExportFile.export_job_id == job.id)
        .where(ExportFile.person_record_id == ctx.active_record_id)
        .where(ExportFile.file_type == file_type)
    )).scalar_one_or_none()
    if file_row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"file_type {file_type!r} not produced for this export",
        )

    settings = get_settings()
    path = resolve_file_path_for_download(
        data_dir=Path(settings.data_dir),
        job_id=job.id,
        file_type=file_type,
    )
    if not path.exists():
        # File on disk gone (purged early?) — surface 410 so the
        # client knows the metadata still exists but the bytes don't.
        raise HTTPException(
            status.HTTP_410_GONE,
            detail="export file no longer on disk",
        )

    media_type = "text/plain" if file_type == "txt" else "application/json"
    suffix_for_user = "txt" if file_type == "txt" else "json"
    filename_for_user = f"ownchart-{job.id}.{suffix_for_user}"

    await _emit_audit(
        db,
        event_type=EXPORT_DOWNLOADED,
        user_id=ctx.user.id,
        person_record_id=ctx.active_record_id,
        subject_id=job.id,
        detail={"file_type": file_type},
        request=request,
    )
    await db.commit()

    return FileResponse(
        path=path,
        media_type=media_type,
        filename=filename_for_user,
        # A full-record export must not sit in a browser or proxy cache.
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


# ---------------------------------------------------------------------------
# DELETE /api/exports/{id}


@router.delete("/{export_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_export(
    export_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> None:
    """Soft-delete an export.

    Hard delete (DB row + on-disk files removed) happens via the
    72h purge worker (PM C-6); soft-delete just hides the export
    from the UI and starts the on-disk cleanup. The audit row stays
    forever — it's append-only.
    """
    # FOR UPDATE: the worker's completion step locks the same row, so a
    # delete never overwrites a completion it did not see.
    job = (await db.execute(
        select(ExportJob)
        .where(ExportJob.id == export_id)
        .where(ExportJob.person_record_id == ctx.active_record_id)
        .where(ExportJob.deleted_at.is_(None))
        .with_for_update()
    )).scalar_one_or_none()
    if job is None or not _visible(job, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)

    now = datetime.now(UTC)
    values: dict[str, Any] = {"deleted_at": now, "updated_at": now}
    if job.status in ("pending", "running"):
        # Stop an unfinished export: a pending one is never claimed, and
        # a running one loses its claim, so the worker stops at its next
        # checkpoint and removes anything it wrote after this point.
        values.update(
            status="failed",
            failed_at=now,
            error_message=CANCELLED,
            filters=job_state.with_run_state(
                job.filters,
                stage=job_state.STAGE_FAILED,
                error_code=CANCELLED,
                claim=None,
            ),
        )
    await db.execute(
        update(ExportJob)
        .where(ExportJob.id == job.id)
        .values(**values)
    )

    # Clean the on-disk directory up-front so the file bytes are
    # gone immediately at the user-visible delete (the DB row stays
    # for the audit window; the purge worker removes it after TTL).
    settings = get_settings()
    delete_job_files_on_disk(
        data_dir=Path(settings.data_dir), job_id=job.id,
    )

    await _emit_audit(
        db,
        event_type=EXPORT_DELETED,
        user_id=ctx.user.id,
        person_record_id=ctx.active_record_id,
        subject_id=job.id,
        detail={},
        request=request,
    )
    await db.commit()
