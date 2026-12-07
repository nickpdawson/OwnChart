"""Arq job: render a patient-uploaded PDF and OCR it (#21).

`POST /api/sources/pdf` used to render every page with PyMuPDF and run
Tesseract inside the request handler, on the event loop thread. A large
scanned fax held the whole api process for minutes. The upload now stores
the blob, marks the source `pdf_render_status = "pending"`, returns 201 and
enqueues this job.

State machine on `raw_metadata["pdf_render_status"]`:

    pending ──claim──▶ rendering ──▶ completed
                           └───────▶ failed

The claim is a short `SELECT … FOR UPDATE` transaction, so two copies of
the job (a startup re-enqueue racing arq's own retry) cannot both render
the same source; the loser sees "rendering" and returns. Render + OCR run
in a worker thread with no transaction open. The results are written in a
second short transaction that checks the claim is still ours.

Failures store an exception class name only. Tesseract and PyMuPDF
messages can echo document text, and raw_metadata is returned to clients.
"""

from __future__ import annotations

import asyncio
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
from ..ingest import pdf as pdf_ingest
from ..models.source_document import SourceDocument

log = get_logger("ownchart.workers.pdf_render")

TASK_NAME = "render_pdf_source"
PDF_SOURCE_TYPES = ("pdf", "fax_pdf")

# A PDF that kills the worker mid-render (OOM, PyMuPDF crash) is tried this
# many times in total, then marked failed with ABANDONED.
MAX_RENDER_ATTEMPTS = 2
ABANDONED = "RenderAbandoned"
# The sweep treats a "pending" row older than this as a lost enqueue.
PENDING_STALE_AFTER = timedelta(minutes=10)
# Must exceed WorkerSettings.job_timeout (4 h) so the sweep never resets a
# job arq is still running.
RENDERING_STALE_AFTER = timedelta(hours=4, minutes=15)


async def enqueue_pdf_render(source_id: str) -> str:
    """Queue the render job for one source. Returns the arq job id."""
    pool = await get_arq_pool()
    job = await pool.enqueue_job(TASK_NAME, source_id)
    return job.job_id if job is not None else ""


def _blob_path(storage_uri: str) -> Path:
    path = Path(storage_uri)
    if not path.is_absolute():
        path = get_settings().data_dir / path
    return path


async def _lock_source(db: AsyncSession, source_uuid: uuid.UUID) -> SourceDocument | None:
    row = await db.execute(
        select(SourceDocument)
        .where(SourceDocument.id == source_uuid)
        .with_for_update()
    )
    return row.scalar_one_or_none()


def _set_status(src: SourceDocument, status: str, **extra: Any) -> None:
    meta = dict(src.raw_metadata or {})
    meta[pdf_ingest.RENDER_STATUS_KEY] = status
    meta.update(extra)
    src.raw_metadata = meta


async def _mark_failed(source_uuid: uuid.UUID, claim: str, error_code: str) -> bool:
    """Record a failure if this run still owns the row. Returns whether
    it did, so the caller knows the render directory is its to delete."""
    async with SessionLocal() as db:
        src = await _lock_source(db, source_uuid)
        if src is None:
            return False
        meta = src.raw_metadata or {}
        if meta.get("pdf_render_claim") != claim:
            # Someone else owns the row now; leave their state and files alone.
            await db.rollback()
            return False
        _set_status(
            src,
            pdf_ingest.RENDER_FAILED,
            pdf_render_claim=None,
            pdf_render_error=error_code,
            pdf_render_failed_at=datetime.now(UTC).isoformat(),
        )
        await db.commit()
        return True


async def _release_claim(source_uuid: uuid.UUID, claim: str) -> None:
    """Put a cancelled run's row back to "pending" so arq's re-run (or
    the next sweep) can claim it. The attempt counter is kept, so the
    claim step's cap still ends a timeout loop."""
    async with SessionLocal() as db:
        src = await _lock_source(db, source_uuid)
        if src is None or (src.raw_metadata or {}).get("pdf_render_claim") != claim:
            await db.rollback()
            return
        _set_status(src, pdf_ingest.RENDER_PENDING, pdf_render_claim=None)
        await db.commit()


async def _fail(source_id: str, claim: str, error_code: str) -> None:
    if await _mark_failed(uuid.UUID(source_id), claim, error_code):
        await asyncio.to_thread(pdf_ingest.discard_renders, source_id)


async def render_pdf_source(ctx: dict[str, Any], source_id: str) -> dict[str, Any]:
    """Render + OCR one uploaded PDF and write anchors and metadata."""
    source_uuid = uuid.UUID(source_id)
    claim = uuid.uuid4().hex

    # 1. Claim.
    async with SessionLocal() as db:
        src = await _lock_source(db, source_uuid)
        if src is None:
            log.warning("pdf_render_source_missing", source_id=source_id)
            return {"status": "missing"}
        meta = src.raw_metadata or {}
        status = meta.get(pdf_ingest.RENDER_STATUS_KEY)
        if src.source_type not in PDF_SOURCE_TYPES or status != pdf_ingest.RENDER_PENDING:
            await db.rollback()
            log.info("pdf_render_skipped", source_id=source_id, status=status)
            return {"status": "skipped", "render_status": status}
        attempts = int(meta.get("pdf_render_attempts") or 0) + 1
        if attempts > MAX_RENDER_ATTEMPTS:
            _set_status(
                src,
                pdf_ingest.RENDER_FAILED,
                pdf_render_error=ABANDONED,
                pdf_render_failed_at=datetime.now(UTC).isoformat(),
            )
            await db.commit()
            await asyncio.to_thread(pdf_ingest.discard_renders, source_id)
            log.warning("pdf_render_abandoned", source_id=source_id, attempts=attempts - 1)
            return {"status": "failed", "error": ABANDONED}
        _set_status(
            src,
            pdf_ingest.RENDER_RUNNING,
            pdf_render_claim=claim,
            pdf_render_attempts=attempts,
            pdf_render_started_at=datetime.now(UTC).isoformat(),
        )
        blob_path = _blob_path(src.storage_uri)
        await db.commit()

    log.info("pdf_render_started", source_id=source_id, attempt=attempts)

    try:
        return await _render_claimed(source_id, claim, blob_path)
    except asyncio.CancelledError:
        # A graceful worker shutdown (deploy) or arq's job_timeout. arq
        # re-runs jobs cancelled by shutdown, so hand the row back as
        # "pending" rather than failing it; a source that times out twice
        # hits MAX_RENDER_ATTEMPTS at the next claim.
        log.warning("pdf_render_cancelled", source_id=source_id)
        await asyncio.shield(_release_claim(source_uuid, claim))
        raise


async def _render_claimed(source_id: str, claim: str, blob_path: Path) -> dict[str, Any]:
    source_uuid = uuid.UUID(source_id)

    # 2. Render + OCR in a thread, no transaction open.
    try:
        raw = await asyncio.to_thread(blob_path.read_bytes)
        result = await asyncio.to_thread(pdf_ingest.run_pdf_pipeline, raw, source_id)
    except Exception as e:  # noqa: BLE001
        code = type(e).__name__
        log.warning("pdf_render_failed", source_id=source_id, error_type=code)
        await _fail(source_id, claim, code)
        return {"status": "failed", "error": code}

    # 3. Write results if the claim is still ours.
    try:
        async with SessionLocal() as db:
            src = await _lock_source(db, source_uuid)
            if src is None:
                await asyncio.to_thread(pdf_ingest.discard_renders, source_id)
                log.info("pdf_render_source_deleted", source_id=source_id)
                return {"status": "missing"}
            if (src.raw_metadata or {}).get("pdf_render_claim") != claim:
                await db.rollback()
                log.info("pdf_render_claim_lost", source_id=source_id)
                return {"status": "superseded"}
            stats = await pdf_ingest.apply_pdf_pipeline_result(
                db, src, result, refine_source_type=True,
            )
            _set_status(
                src,
                pdf_ingest.RENDER_COMPLETED,
                pdf_render_claim=None,
                pdf_render_completed_at=datetime.now(UTC).isoformat(),
            )
            await db.commit()
    except Exception as e:  # noqa: BLE001
        code = type(e).__name__
        log.warning("pdf_render_persist_failed", source_id=source_id, error_type=code)
        await _fail(source_id, claim, code)
        return {"status": "failed", "error": code}

    log.info(
        "pdf_render_completed",
        source_id=source_id,
        page_count=stats["page_count"],
        total_page_count=stats["total_page_count"],
        truncated=stats["truncated"],
        ocr_ran=stats["ocr_ran"],
    )
    return {"status": "completed", **stats}


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


async def recover_pdf_renders(ctx: dict[str, Any], *, at_startup: bool) -> int:
    """Requeue PDFs stranded in "pending" or "rendering".

    At worker startup every in-flight row counts: one worker container
    runs these jobs, so nothing is rendering yet and a "rendering" row
    means the previous worker died mid-job. The periodic sweep only takes
    rows that have waited longer than a live job could: "pending" past
    PENDING_STALE_AFTER (the enqueue was lost) and "rendering" past
    RENDERING_STALE_AFTER (the api-process fallback died with its process).

    A "rendering" row that already used MAX_RENDER_ATTEMPTS is marked
    failed instead of requeued, so a PDF that crashes or OOM-kills the
    worker cannot put it in a restart loop. A duplicate of a job arq still
    holds is harmless: the claim step lets only one copy render.
    """
    pool = ctx.get("redis")
    if pool is None:
        log.warning("pdf_render_recovery_skipped_no_redis_pool")
        return 0
    now = datetime.now(UTC)
    status_col = SourceDocument.raw_metadata[pdf_ingest.RENDER_STATUS_KEY].astext
    requeue: list[str] = []
    abandoned: list[str] = []
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(SourceDocument)
            .where(SourceDocument.source_type.in_(PDF_SOURCE_TYPES))
            .where(status_col.in_(pdf_ingest.RENDER_IN_FLIGHT))
            .with_for_update()
        )).scalars().all()
        for src in rows:
            meta = src.raw_metadata or {}
            status = meta.get(pdf_ingest.RENDER_STATUS_KEY)
            if status == pdf_ingest.RENDER_PENDING:
                acquired = src.acquired_at
                if acquired is not None and acquired.tzinfo is None:
                    acquired = acquired.replace(tzinfo=UTC)
                if at_startup or acquired is None or now - acquired > PENDING_STALE_AFTER:
                    requeue.append(str(src.id))
                continue
            started = _parse_ts(meta.get("pdf_render_started_at"))
            if not at_startup and started is not None and now - started <= RENDERING_STALE_AFTER:
                continue
            if int(meta.get("pdf_render_attempts") or 0) >= MAX_RENDER_ATTEMPTS:
                _set_status(
                    src,
                    pdf_ingest.RENDER_FAILED,
                    pdf_render_claim=None,
                    pdf_render_error=ABANDONED,
                    pdf_render_failed_at=now.isoformat(),
                )
                abandoned.append(str(src.id))
                continue
            _set_status(src, pdf_ingest.RENDER_PENDING, pdf_render_claim=None)
            requeue.append(str(src.id))
        await db.commit()

    for sid in abandoned:
        await asyncio.to_thread(pdf_ingest.discard_renders, sid)
        log.warning("pdf_render_recovery_abandoned", source_id=sid)
    for sid in requeue:
        try:
            await pool.enqueue_job(TASK_NAME, sid)
            log.info("pdf_render_recovery_reenqueued", source_id=sid)
        except Exception as e:  # noqa: BLE001
            log.warning(
                "pdf_render_recovery_failed",
                source_id=sid,
                error_type=type(e).__name__,
            )
    if not requeue and not abandoned:
        log.info("pdf_render_recovery_clean", at_startup=at_startup)
    return len(requeue)


async def reenqueue_stranded_pdf_renders(ctx: dict[str, Any]) -> int:
    """Worker startup hook."""
    return await recover_pdf_renders(ctx, at_startup=True)


async def sweep_stale_pdf_renders_cron(ctx: dict[str, Any]) -> int:
    """Periodic arq cron: requeue renders that stalled without a restart."""
    return await recover_pdf_renders(ctx, at_startup=False)
