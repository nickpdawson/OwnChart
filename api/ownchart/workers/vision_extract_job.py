"""Background-job worker for Claude vision extraction.

Doctrine: a 6-minute foreground extraction is "spinner of mystery" UX
and tempts double-clicks. The worker pattern fixes both — POST returns
immediately, the worker processes pages serially, commits per-page so
the UI can show real progress, and survives browser disconnects.

The worker is launched as a separate Docker service:

    docker compose run worker
    # or via the compose service: ownchart-worker-1

It connects to the same Postgres + Redis the api uses; it does NOT
import the FastAPI app (no HTTP, no auth — it operates by job_id and
trusts the row already passed the consent gate when the api enqueued).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from arq import cron, func
from arq.connections import RedisSettings
from sqlalchemy import select

from ..core.config import get_settings
from ..core.db import SessionLocal
from ..core.error_sanitize import safe_error_summary
from ..core.logger import get_logger
from ..extract import vision as vision_extract
from ..llm.egress import LlmEgressDenied
from ..models.evidence_anchor import EvidenceAnchor
from ..models.extracted_fact import ExtractedFact
from ..models.extraction_job import ExtractionJob
from ..models.source_document import SourceDocument
from ..models.user import User

log = get_logger("ownchart.workers.vision")


async def extract_pages_task(ctx: dict[str, Any], job_id: str) -> dict[str, Any]:
    """Run vision extraction for one ExtractionJob.

    Idempotent enough: if the job is already 'completed' / 'failed',
    returns its current state without re-running. Reads only_pages /
    patient_context from the row.
    """
    job_uuid = uuid.UUID(job_id)
    # Claim the row (P1-6). Recovery may requeue a job whose original arq
    # entry arq later retries too; whichever copy claims first runs, the
    # other sees another owner and returns. ``arq_job_id`` holds the owner.
    run_id = str(ctx.get("job_id") or uuid.uuid4().hex)
    async with SessionLocal() as db:
        job = (await db.execute(
            select(ExtractionJob).where(ExtractionJob.id == job_uuid).with_for_update()
        )).scalar_one_or_none()
        if job is None:
            log.warning("vision_job_not_found", job_id=job_id)
            return {"error": "job not found"}
        if job.status in ("completed", "failed", "cancelled"):
            log.info("vision_job_already_terminal", job_id=job_id, status=job.status)
            return {"status": job.status}
        if job.status == "running" and job.arq_job_id and job.arq_job_id != run_id:
            await db.rollback()
            log.info("vision_job_owned_elsewhere", job_id=job_id)
            return {"status": "superseded"}
        job.status = "running"
        job.arq_job_id = run_id
        job.started_at = datetime.now(UTC)
        await db.commit()

    async with SessionLocal() as db:
        job = await db.get(ExtractionJob, job_uuid)
        if job is None:
            return {"status": "missing"}

        source = await db.get(SourceDocument, job.source_document_id)
        user = await db.get(User, job.user_id)
        if source is None or user is None:
            job.status = "failed"
            job.error = "source or user missing"
            job.completed_at = datetime.now(UTC)
            await db.commit()
            return {"status": "failed"}

        # Discover the pages to process from the source's render manifest.
        page_renders = (source.raw_metadata or {}).get("page_renders", []) or []
        page_entries: list[dict[str, Any]] = []
        for entry in page_renders:
            try:
                pn = int(entry.get("page", 0))
            except (TypeError, ValueError):
                continue
            if job.only_pages and pn not in job.only_pages:
                continue
            page_entries.append({"page": pn, "image_path": entry.get("image_path")})

        # Look up the per-page anchors (one PDF render anchor per page,
        # written by the upload pipeline).
        anc_q = await db.execute(
            select(EvidenceAnchor)
            .where(EvidenceAnchor.source_document_id == source.id)
            .where(EvidenceAnchor.anchor_type == "pdf_page")
        )
        by_page: dict[int, EvidenceAnchor] = {}
        for a in anc_q.scalars().all():
            if a.page_number is not None:
                by_page[a.page_number] = a

        # Idempotency (#42): skip pages that already have at least one
        # claude_vision_v1 fact. Lets a re-enqueued job — orphan
        # recovery on worker startup, or manual retry — only do the
        # missing work without writing duplicates.
        #
        # Vision extraction writes one EvidenceAnchor per fact (with
        # the per-fact excerpt for "why do you think that?"), in
        # addition to the one base pdf_page anchor per page from the
        # PDF render. So the same page is referenced via many anchors;
        # we have to consider all of them, not just by_page's one.
        src_anchor_q = await db.execute(
            select(EvidenceAnchor.id, EvidenceAnchor.page_number)
            .where(EvidenceAnchor.source_document_id == source.id)
            .where(EvidenceAnchor.page_number.isnot(None))
        )
        anchor_to_page: dict[uuid.UUID, int] = {
            aid: pn for (aid, pn) in src_anchor_q.all()
        }
        already_done: set[int] = set()
        if anchor_to_page:
            all_source_anchor_ids = list(anchor_to_page.keys())
            fact_q = await db.execute(
                select(ExtractedFact.evidence_anchor_ids)
                .where(ExtractedFact.extraction_method == "claude_vision_v1")
                .where(ExtractedFact.evidence_anchor_ids.op("&&")(all_source_anchor_ids))
            )
            for (arr,) in fact_q.all():
                for aid in (arr or []):
                    pn = anchor_to_page.get(aid)
                    if pn is not None:
                        already_done.add(pn)
        if already_done:
            before = len(page_entries)
            page_entries = [e for e in page_entries if e["page"] not in already_done]
            skipped = before - len(page_entries)
            if skipped:
                log.info(
                    "vision_skipping_already_extracted",
                    source_id=str(source.id),
                    skipped_pages=skipped,
                    remaining=len(page_entries),
                )

        job.status = "running"
        job.started_at = datetime.now(UTC)
        job.total_pages = len(page_entries)
        await db.commit()

    log.info("vision_job_started", job_id=job_id, total_pages=len(page_entries))

    page_errors: list[dict[str, Any]] = []
    facts_added = 0
    refused: LlmEgressDenied | None = None

    for entry in page_entries:
        page_n = entry["page"]
        image_path = entry["image_path"]

        async with SessionLocal() as db:
            source = await db.get(SourceDocument, job.source_document_id)
            user = await db.get(User, job.user_id)
            anchor = by_page.get(page_n)
            if anchor is None or source is None or user is None:
                page_errors.append({"page": page_n, "error": "page anchor missing"})
                continue
            anchor = await db.merge(anchor)
            try:
                res = await vision_extract.extract_page(
                    db, user, source,
                    page_number=page_n,
                    image_path=Path(str(image_path)),
                    page_anchor=anchor,
                    patient_context=job.patient_context,
                )
            except LlmEgressDenied as e:
                # Consent withdrawn, AI turned off, account disabled or
                # membership revoked while the job ran. The gate refused
                # before anything left the host; every later page would
                # be refused the same way, so stop here.
                refused = e
                break
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "vision_page_failed",
                    job_id=job_id,
                    source_id=str(job.source_document_id),
                    page=page_n,
                    error=str(e),
                )
                # page_errors is returned to clients: class + coarse hint
                # only, never the message (it can quote the page).
                page_errors.append({"page": page_n, "error": safe_error_summary(e)})
                # Refresh job and increment completed_pages
                live = await db.get(ExtractionJob, job_uuid)
                if live is not None:
                    live.completed_pages += 1
                    live.page_errors = list(page_errors)
                    await db.commit()
                continue

            if res.error:
                page_errors.append({"page": page_n, "error": res.error})
            facts_added += res.fact_count

            live = await db.get(ExtractionJob, job_uuid)
            if live is not None:
                live.completed_pages += 1
                live.facts_added = facts_added
                live.page_errors = list(page_errors)
                await db.commit()

    if refused is not None:
        log.warning(
            "vision_job_refused",
            job_id=job_id,
            code=refused.code,
            facts_added=facts_added,
        )
        async with SessionLocal() as db:
            live = await db.get(ExtractionJob, job_uuid)
            if live is None:
                return {"status": "missing"}
            # Facts from pages finished before the refusal were sent
            # while AI was allowed and stay. The error is the stable
            # refusal code only, never page text.
            live.status = "cancelled"
            live.error = f"ai_refused:{refused.code}"
            live.completed_at = datetime.now(UTC)
            live.facts_added = facts_added
            live.page_errors = list(page_errors)
            await db.commit()
        return {"status": "cancelled", "code": refused.code, "facts_added": facts_added}

    async with SessionLocal() as db:
        live = await db.get(ExtractionJob, job_uuid)
        if live is None:
            return {"status": "missing"}
        live.status = "completed"
        live.completed_at = datetime.now(UTC)
        live.facts_added = facts_added
        live.page_errors = list(page_errors)
        await db.commit()

    log.info(
        "vision_job_completed",
        job_id=job_id,
        facts_added=facts_added,
        page_errors=len(page_errors),
    )
    return {"status": "completed", "facts_added": facts_added}


from .auto_export_job import process_auto_export_push  # noqa: E402
from .deletion_ledger_job import retry_deletion_ledger_cron  # noqa: E402
from .export_job import (  # noqa: E402
    EXPORT_JOB_TIMEOUT_SECONDS,
    reenqueue_stranded_exports,
    run_export,
    sweep_stale_exports_cron,
)
from .job_recovery import (  # noqa: E402
    PHOTO_RUN_KEYS,
    photo_run_active,
    recover_all,
    sweep_stranded_jobs_cron,
)
from .pdf_render_job import (  # noqa: E402
    reenqueue_stranded_pdf_renders,
    render_pdf_source,
    sweep_stale_pdf_renders_cron,
)


async def _reenqueue_stranded_jobs(ctx: dict[str, Any]) -> None:
    """On worker startup, recover every lane whose state lives in Postgres
    and whose delivery lives in Redis: vision extraction, Auto Export
    pushes, personal photo vision, and stranded Episode Intelligence /
    Make Sense runs. See ``workers/job_recovery.py`` for the per-lane
    rules (claims, poison caps, what is closed instead of re-run)."""
    await recover_all(ctx, at_startup=True)


async def _on_startup(ctx: dict[str, Any]) -> None:
    """Start the liveness heartbeat, then recover work a previous worker
    left half done: vision jobs, PDF renders (#21), then exports (#26),
    then account-deletion leftovers. One failing must not skip the others.

    The heartbeat starts first so a slow recovery does not leave the
    container looking dead."""
    if ctx.get("redis") is not None:
        ctx[_HEARTBEAT_TASK] = asyncio.create_task(_worker_heartbeat_loop(ctx["redis"]))
        from ..core.config import effective_config_report
        log.info("effective_config", component="worker", **effective_config_report())
    try:
        await _reenqueue_stranded_jobs(ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("orphan_recovery_crashed", error_type=type(e).__name__)
    try:
        await reenqueue_stranded_pdf_renders(ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("pdf_render_recovery_crashed", error_type=type(e).__name__)
    try:
        await reenqueue_stranded_exports(ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("export_recovery_crashed", error_type=type(e).__name__)
    try:
        await retry_deletion_ledger_cron(ctx)
    except Exception as e:  # noqa: BLE001
        log.warning("deletion_ledger_recovery_crashed", error_type=type(e).__name__)


async def process_personal_photo(ctx: dict[str, Any], source_id: str) -> dict[str, Any]:
    """Run Claude vision over a personal photo upload.

    Distinct from the multi-page PDF extraction above — this is a
    single one-shot call that enriches the existing life_context_event
    fact created at upload time. Output:

    - The fact's `description` is replaced/augmented with the vision-
      derived clinical-lens description.
    - `body_parts_visible` + `medical_devices` are appended to the
      anchor's `text_excerpt` so search_facts retrieves the photo on
      "tell me about my ankle" / "tell me about the brace" queries.
    - The full structured output is persisted under
      `source.raw_metadata['vision']` for the source detail page.
    - Photos with `relevance_score < 30` get `significance='source_only'`
      on their fact so they hide from clinical retrieval surfaces
      (timeline / dossier) while staying in the evidence vault.
    """
    from pathlib import Path

    from sqlalchemy import select

    source_uuid = uuid.UUID(source_id)
    # Claim (P1-6): only run when vision is owed (``vision_queued_at``) and
    # no other run started inside the job timeout. A recovery requeue, an
    # analyze click while a job is queued, or arq's retry would otherwise
    # pay for the same photo twice and insert its facts twice.
    run_id = str(ctx.get("job_id") or uuid.uuid4().hex)
    async with SessionLocal() as db:
        locked = (await db.execute(
            select(SourceDocument).where(SourceDocument.id == source_uuid).with_for_update()
        )).scalar_one_or_none()
        if locked is None:
            log.warning("personal_photo_source_missing", source_id=source_id)
            return {"error": "source missing"}
        claim_meta = dict(locked.raw_metadata or {})
        if locked.source_type == "photo":
            if "vision_queued_at" not in claim_meta:
                await db.rollback()
                log.info("personal_photo_nothing_owed", source_id=source_id)
                return {"status": "skipped", "reason": "nothing owed"}
            if photo_run_active(claim_meta, run_id, now=datetime.now(UTC)):
                await db.rollback()
                log.info("personal_photo_owned_elsewhere", source_id=source_id)
                return {"status": "superseded"}
            claim_meta["vision_run_id"] = run_id
            claim_meta["vision_started_at"] = datetime.now(UTC).isoformat()
            locked.raw_metadata = claim_meta
            await db.commit()

    async with SessionLocal() as db:
        source = await db.get(SourceDocument, source_uuid)
        if source is None:
            log.warning("personal_photo_source_missing", source_id=source_id)
            return {"error": "source missing"}
        user = await db.get(User, source.owner_user_id)
        if user is None:
            log.warning("personal_photo_user_missing", source_id=source_id)
            return {"error": "user missing"}
        if source.source_type != "photo":
            log.info("personal_photo_skip_non_photo",
                     source_id=source_id, source_type=source.source_type)
            return {"status": "skipped", "reason": "not a photo"}

        # Resolve the on-disk path. storage.write_blob writes under
        # OWNCHART_DATA_DIR/blobs/<sha-prefix>/<sha>.<suffix>; the
        # storage_uri stored on the row is the full path.
        image_path = Path(source.storage_uri)
        if not image_path.is_absolute():
            # Older or relative URIs — fall back to data_dir/blobs.
            image_path = get_settings().data_dir / image_path

        from ..extract.vision import extract_personal_photo
        result = await extract_personal_photo(db, user, source, image_path)
        if result.error:
            log.warning("personal_photo_vision_failed",
                        source_id=source_id, error=result.error)
            # Done with this request either way: clear the queue marker so
            # recovery does not re-run a photo that failed cleanly.
            failed_meta = dict(source.raw_metadata or {})
            for key in PHOTO_RUN_KEYS:
                failed_meta.pop(key, None)
            failed_meta["vision_pending"] = False
            failed_meta["vision_failed"] = "VisionFailed"
            source.raw_metadata = failed_meta
            await db.commit()
            return {"status": "failed", "error": "VisionFailed"}
        if result.safety_response:
            log.warning("personal_photo_safety_decline",
                        source_id=source_id, reason=result.safety_response)

        # Find the life_context_event fact created at upload time
        # (anchor_type='image_full'). There's at most one per photo,
        # but we tolerate zero (uncaptioned + undated photos don't get a
        # fact; they stay in the vault).
        anchor_rows = (await db.execute(
            select(EvidenceAnchor)
            .where(EvidenceAnchor.source_document_id == source.id)
            .where(EvidenceAnchor.anchor_type == "image_full")
        )).scalars().all()
        anchor = anchor_rows[0] if anchor_rows else None

        fact = None
        if anchor is not None:
            fact = (await db.execute(
                select(ExtractedFact)
                .where(ExtractedFact.evidence_anchor_ids.op("&&")([anchor.id]))
                .where(ExtractedFact.fact_type == "life_context_event")
                .order_by(ExtractedFact.created_at.desc())
                .limit(1)
            )).scalars().first()

        # Compose the rich description (user caption + vision text).
        # User's words come first; vision is appended as observational
        # context so the user's framing dominates the retrieval body.
        parts: list[str] = []
        if source.user_supplied_caption:
            parts.append(source.user_supplied_caption.strip())
        if result.description:
            parts.append(result.description.strip())
        if result.body_parts_visible:
            parts.append("Body parts visible: " + ", ".join(result.body_parts_visible))
        if result.medical_devices:
            parts.append("Medical devices: " + ", ".join(result.medical_devices))
        if result.recovery_signals:
            parts.append("Recovery signals: " + ", ".join(result.recovery_signals))
        rich_description = "\n\n".join(parts) if parts else None

        if anchor is not None and rich_description:
            anchor.text_excerpt = rich_description[:2000]

        if fact is not None:
            if rich_description:
                fact.description = rich_description[:4000]
            if result.relevance_score < 30:
                # Hide casual photos from timeline / dossier retrieval
                # without deleting them. Source detail page still shows.
                fact.significance = "source_only"
                fact.significance_source = "personal_photo_vision"
                fact.significance_set_at = datetime.now(UTC)

        # Structured-screenshot facts (P0-3, 2026-05-16). When the
        # photo is a screenshot of a vaccine card / lab result /
        # prescription / etc., the prompt fills `structured_facts`
        # with one entry per labeled field. Persist each as an
        # ExtractedFact with its own EvidenceAnchor so the
        # source-detail page can show the OCR'd row alongside the
        # original image, AND so the fact lands on the right dossier
        # (a vaccination shows up under vaccines, a med shows up on
        # the medication dossier, etc.).
        structured_facts_persisted = 0
        structured = getattr(result, "structured_facts", None) or []
        for sf in structured:
            ft = (sf.get("fact_type") or "").strip()
            label = (sf.get("label") or "").strip()
            if not ft or not label:
                continue
            confidence_word = (sf.get("confidence") or "medium").lower()
            conf_int = {"high": 90, "medium": 65, "low": 35}.get(confidence_word, 65)
            # Mirror clinical-note review-state convention: low or
            # medium confidence → needs_review; high → confirmed.
            review_state = "needs_review" if conf_int < 80 else "confirmed"
            # Date: only persist when the LLM gave us one. NEVER
            # default to the photo capture date — that's a different
            # event (the moment of upload, not the moment of
            # vaccination). Same RC#3 doctrine.
            date_iso = sf.get("date_start")
            date_start = None
            if isinstance(date_iso, str) and date_iso.strip():
                try:
                    s = date_iso.strip()
                    if len(s) == 10:
                        date_start = datetime.fromisoformat(s).replace(tzinfo=UTC)
                    else:
                        date_start = datetime.fromisoformat(s.replace("Z", "+00:00"))
                except ValueError:
                    date_start = None
            coded = sf.get("coded_concepts") if isinstance(sf.get("coded_concepts"), dict) else None
            sf_anchor = EvidenceAnchor(
                source_document_id=source.id,
                # Slice 1 perimeter — Round-2 stamp from parent source.
                person_record_id=source.person_record_id,
                anchor_type="image_structured_field",
                text_excerpt=(sf.get("description") or label)[:2000],
            )
            db.add(sf_anchor)
            await db.flush()
            sf_fact = ExtractedFact(
                fact_type=ft,
                label=label[:512],
                description=(sf.get("description") or None),
                date_start=date_start,
                date_end=date_start,
                date_precision="day" if date_start else None,
                coded_concepts=coded,
                confidence=conf_int,
                review_state=review_state,
                evidence_anchor_ids=[sf_anchor.id],
                extraction_method="claude_vision_v1",
                # Slice 1 perimeter — Round-2 stamp from parent source.
                person_record_id=source.person_record_id,
            )
            db.add(sf_fact)
            structured_facts_persisted += 1

        # Persist the full structured output for the source detail page
        # and for future debugging. Clear vision_pending so the UI can
        # stop spinning on bulk-import photos that were just analyzed
        # via /sources/{id}/analyze.
        raw = dict(source.raw_metadata or {})
        raw["vision"] = {
            "description": result.description,
            "body_parts_visible": result.body_parts_visible,
            "medical_devices": result.medical_devices,
            "setting": result.setting,
            "recovery_signals": result.recovery_signals,
            "relevance_score": result.relevance_score,
            "structured_fact_count": structured_facts_persisted,
            "model_run_id": str(result.model_run_id) if result.model_run_id else None,
            "safety_response": result.safety_response,
        }
        raw["vision_pending"] = False
        for key in (*PHOTO_RUN_KEYS, "vision_failed"):
            raw.pop(key, None)
        source.raw_metadata = raw

        await db.commit()

    log.info("personal_photo_extracted",
             source_id=source_id,
             relevance=result.relevance_score,
             body_parts=len(result.body_parts_visible),
             devices=len(result.medical_devices),
             structured_facts=structured_facts_persisted)
    return {
        "status": "completed",
        "relevance_score": result.relevance_score,
        "structured_facts": structured_facts_persisted,
    }


# Interval between heartbeat writes. The key's TTL
# (``WORKER_HEARTBEAT_TTL_SECONDS``, 180 s) covers two missed writes.
WORKER_HEARTBEAT_INTERVAL_SECONDS = 60
_HEARTBEAT_TASK = "ownchart_heartbeat_task"


async def write_worker_heartbeat(redis: Any) -> None:
    """Set the worker liveness key (P1-7) read by ``/readyz`` and by the
    container healthcheck (``workers/healthcheck.py``, ownchart#109)."""
    import time

    from ..routes.health import (
        WORKER_HEARTBEAT_KEY,
        WORKER_HEARTBEAT_TTL_SECONDS,
    )

    await redis.set(
        WORKER_HEARTBEAT_KEY,
        str(int(time.time())),
        ex=WORKER_HEARTBEAT_TTL_SECONDS,
    )


async def _worker_heartbeat_loop(redis: Any) -> None:
    """Refresh the liveness key every minute from a plain asyncio task.

    This used to be an arq cron, but arq starts a cron like any other job:
    only while fewer than ``max_jobs`` jobs run. Two long PDF extractions
    held both slots for longer than the TTL, the key expired, and a busy,
    healthy worker read as dead (ownchart#109 review). A task on the
    worker's event loop still stops when that loop is blocked or the
    process dies, which is what the key is meant to show.
    """
    while True:
        try:
            await write_worker_heartbeat(redis)
        except Exception as e:  # noqa: BLE001 - a Redis blip must not end the loop
            log.warning("worker_heartbeat_failed", error_type=type(e).__name__)
        await asyncio.sleep(WORKER_HEARTBEAT_INTERVAL_SECONDS)


async def _on_shutdown(ctx: dict[str, Any]) -> None:
    """Stop the heartbeat and delete the key, so ``/readyz`` and a
    replacement container do not see this worker as alive for up to the
    TTL after it exits. arq calls this from ``Worker.close()`` once running
    jobs have finished or been cancelled (SIGTERM cancels them), with the
    pool still open. A SIGKILL skips it; the key then expires on its TTL."""
    task = ctx.pop(_HEARTBEAT_TASK, None)
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    redis = ctx.get("redis")
    if redis is None:
        return
    from ..routes.health import WORKER_HEARTBEAT_KEY

    try:
        await redis.delete(WORKER_HEARTBEAT_KEY)
    except Exception as e:  # noqa: BLE001 - shutdown must not raise
        log.warning("worker_heartbeat_delete_failed", error_type=type(e).__name__)


async def purge_exports_cron(ctx: dict[str, Any]) -> dict[str, Any]:
    """Hourly arq cron (HIGH-6): hard-delete expired completed exports
    and sweep failed jobs' partial files.

    Before this was wired, ``purge_expired_exports`` had zero
    non-test callers — full-record PHI snapshots and failed-run partial
    files accrued on disk forever. Runs against the api's Postgres +
    ``settings.data_dir`` so the on-disk cleanup actually happens.
    """
    settings = get_settings()
    async with SessionLocal() as db:
        from ..exports.expiry import purge_expired_exports
        cleaned = await purge_expired_exports(db, data_dir=settings.data_dir)
        await db.commit()
    log.info("export_purge_cron_ran", jobs_cleaned=cleaned)
    return {"jobs_cleaned": cleaned}


async def purge_demo_state_cron(ctx: dict[str, Any]) -> dict[str, int]:
    """Hourly: drop demo visitors' conversations and saved events older
    than 24 h. The startup-only sweep meant "delete when restarted", not
    "retain at most 24 h" (audit 2026-11-10); a container that stays up
    for months kept every visitor's chat. No-op outside demo mode.
    """
    from ..core.demo_data_seed import purge_stale_demo_state_if_needed
    async with SessionLocal() as db:
        purged = await purge_stale_demo_state_if_needed(db)
    if any(purged.values()):
        log.info("demo_state_purge_cron_ran", **purged)
    return purged


class WorkerSettings:
    """Arq config — `arq ownchart.workers.vision_extract_job.WorkerSettings`.

    Single worker container handles both vision extraction and Auto
    Export push processing. Different concurrency profiles are
    irrelevant in V1; if Auto Export pushes ever back up the queue
    behind a long vision extraction we'll split workers later.
    """

    # Imported lazily so a circular-import between this module and
    # google_calendar_sync (which imports calendar_eventkit which
    # doesn't pull workers, but keep symmetry with how the other
    # functions are added inline above) doesn't fire at module load.
    from .google_calendar_sync import sync_google_calendar_source

    functions = [
        extract_pages_task,
        process_auto_export_push,
        # One arq try: a photo that kills the worker is retried by
        # job_recovery (capped at MAX_PHOTO_VISION_ATTEMPTS), not by arq's
        # own 5 tries on top of it.
        func(process_personal_photo, max_tries=1),
        sync_google_calendar_source,
        render_pdf_source,
        # #26: exports get their own, shorter timeout than the 4 h default.
        func(run_export, timeout=EXPORT_JOB_TIMEOUT_SECONDS),
    ]
    # HIGH-6: run the export purge at the top of every hour. `cron` with
    # only `minute` set fires once per hour (arq matches any hour/day).
    cron_jobs = [
        cron(purge_exports_cron, minute=0, run_at_startup=False),
        # Demo visitor-state retention runs on its own clock, not the
        # container's restart schedule. Offset from the export purge.
        cron(purge_demo_state_cron, minute=30, run_at_startup=False),
        # The P1-7 liveness heartbeat is not a cron: it runs as a task
        # started in _on_startup so it never waits for a job slot (#109).
        # #21: requeue PDF renders whose enqueue was lost or whose api-side
        # fallback died, without waiting for a worker restart.
        cron(sweep_stale_pdf_renders_cron, minute={5, 20, 35, 50}, run_at_startup=False),
        # #26: same for exports, offset from the PDF sweep.
        cron(sweep_stale_exports_cron, minute={10, 25, 40, 55}, run_at_startup=False),
        # P1-6: requeue or close vision, Auto Export, photo and
        # Episode Intelligence rows whose Redis entry was lost.
        cron(sweep_stranded_jobs_cron, minute={2, 17, 32, 47}, run_at_startup=False),
        # P1-13: retry account-deletion unlinks that failed, and remove
        # render/export directories whose rows are gone.
        cron(retry_deletion_ledger_cron, minute={7, 37}, run_at_startup=False),
    ]
    on_startup = _on_startup
    on_shutdown = _on_shutdown
    max_jobs = 2  # one extraction is plenty heavy; cap concurrency
    # Default Arq job_timeout is 300s, which is comically short for our
    # use case — a 100-page PDF at ~30s/page takes ~50 min. Bump to
    # 4 hours to cover any reasonable PDF + Anthropic latency spike.
    # (Found the hard way when a 125-page Alpine PDF got cancelled
    # mid-run on the default timeout.)
    job_timeout = 14400  # seconds — 4h
    # No results in Redis (P1-6/P1-13). arq pickles a task's return value,
    # or the exception it raised with its full message, into the result
    # key; with the append-only file that text would reach disk. Nothing
    # reads arq results: every lane's state is its Postgres row.
    keep_result = 0
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
