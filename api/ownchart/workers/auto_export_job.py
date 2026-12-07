"""Background processing for Health Auto Export pushes.

The push endpoint can't process the JSON synchronously: an 8 MB push
with ~40k facts takes ~15 seconds of upload + parsing + DB writes,
which is past the iOS Health Auto Export app's request timeout. The
app gives up client-side, the server keeps going, the facts persist,
the app retries the same payload — duplicate ingest forever.

Fix: the push endpoint writes the raw bytes to storage, creates a
SourceDocument with `processing_status='pending'`, enqueues this
worker, and returns 202 immediately. The worker reads the saved
JSON, parses, and writes facts in batches.

The Arq task name is `process_auto_export_push` and is registered
on the same WorkerSettings as vision extraction so a single worker
container handles both.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ..core.db import SessionLocal
from ..core.error_sanitize import safe_error_summary
from ..core.logger import get_logger
from ..ingest import auto_export as auto_export_ingest
from ..ingest.auto_export_persist import (
    build_anchor_and_fact,
    existing_client_sample_keys,
)
from ..models.evidence_anchor import EvidenceAnchor
from ..models.extracted_fact import ExtractedFact
from ..models.source_document import SourceDocument

log = get_logger("ownchart.workers.auto_export")


async def process_auto_export_push(ctx: dict[str, Any], source_id: str) -> dict[str, Any]:
    """Parse a saved Auto Export push and create facts.

    Idempotent: if `processing_status` is already 'completed' or
    'failed', returns immediately without re-processing. Reads the raw
    JSON from `storage_uri`; never re-fetches from the iOS app.
    """
    src_uuid = uuid.UUID(source_id)
    async with SessionLocal() as db:
        # Claim under a row lock (P1-6): a recovery requeue and arq's own
        # retry can both deliver this job, and a second run would insert
        # every fact again. Only a pending push is taken.
        src = (await db.execute(
            select(SourceDocument).where(SourceDocument.id == src_uuid).with_for_update()
        )).scalar_one_or_none()
        if src is None:
            log.warning("auto_export_source_missing", source_id=source_id)
            return {"error": "source missing"}
        meta = dict(src.raw_metadata or {})
        if meta.get("processing_status") not in (None, "pending"):
            await db.rollback()
            log.info(
                "auto_export_already_processed",
                source_id=source_id,
                status=meta.get("processing_status"),
            )
            return {"status": meta.get("processing_status")}

        meta["processing_status"] = "running"
        meta["processing_started_at"] = datetime.now(UTC).isoformat()
        src.raw_metadata = meta
        # Slice 1 perimeter — capture record id while the row is
        # attached. Subsequent EvidenceAnchor / ExtractedFact INSERTs
        # happen outside this session and need the stamp; Round-2.
        record_id = src.person_record_id
        await db.commit()

    # Load + parse outside the DB session to keep the transaction short.
    bundle_path = Path(src.storage_uri)
    if not await asyncio.to_thread(bundle_path.exists):
        async with SessionLocal() as db:
            row = await db.get(SourceDocument, src_uuid)
            if row is not None:
                m = dict(row.raw_metadata or {})
                m["processing_status"] = "failed"
                m["processing_error"] = "BundleMissing"
                m["processing_completed_at"] = datetime.now(UTC).isoformat()
                row.raw_metadata = m
                await db.commit()
        log.warning("auto_export_bundle_missing", source_id=source_id, path=str(bundle_path))
        return {"status": "failed", "error": "bundle missing"}

    try:
        payload = json.loads(await asyncio.to_thread(bundle_path.read_text, encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        async with SessionLocal() as db:
            row = await db.get(SourceDocument, src_uuid)
            if row is not None:
                m = dict(row.raw_metadata or {})
                m["processing_status"] = "failed"
                # raw_metadata is returned to clients; the parser message
                # can quote the payload.
                m["processing_error"] = safe_error_summary(e, code="json_parse_failed")
                m["processing_completed_at"] = datetime.now(UTC).isoformat()
                row.raw_metadata = m
                await db.commit()
        log.warning("auto_export_parse_failed", source_id=source_id, error=str(e))
        return {"status": "failed", "error": safe_error_summary(e, code="json_parse_failed")}

    parsed = auto_export_ingest.parse_health_auto_export(payload)

    # Write the facts in chunks so a giant push doesn't hold one
    # transaction open forever.
    BATCH = 500
    fact_count = 0
    skipped_dupe_count = 0
    pending: list[tuple[EvidenceAnchor, ExtractedFact]] = []

    # Cross-push dedup (2026-05-15): the Health Auto Export iOS app
    # re-pushes the full medication history on every push, not just
    # deltas. Without this filter, the same scheduled dose lands as
    # N copies (observed: 16 identical Celebrex / Taken rows). Each
    # auto-export medication fact carries a deterministic
    # `client_sample_key` derived from (drug, exact scheduled time,
    # status); facts whose key already exists in the DB are dropped
    # before they reach the insert path. Anchors for dropped facts
    # are skipped too — no orphans.
    csks_in_payload = [
        f.client_sample_key for f in parsed.facts if f.client_sample_key
    ]
    existing_csks: set[str] = set()
    if csks_in_payload:
        async with SessionLocal() as db:
            # Per-record scoping (migration 0048): only treat a key as a
            # dupe if it already exists on THIS record.
            existing_csks = await existing_client_sample_keys(
                db, csks_in_payload, person_record_id=record_id,
            )

    async def _flush() -> None:
        nonlocal fact_count, pending
        if not pending:
            return
        async with SessionLocal() as db:
            for anchor, _fact in pending:
                db.add(anchor)
            await db.flush()
            for anchor, fact in pending:
                fact.evidence_anchor_ids = [anchor.id]
                db.add(fact)
            await db.commit()
        fact_count += len(pending)
        pending = []

    for f in parsed.facts:
        # Skip facts that already exist on this record (cross-push
        # dupes) — plus the within-push tracking below.
        if f.client_sample_key and f.client_sample_key in existing_csks:
            skipped_dupe_count += 1
            continue
        # Shared builder — honors every per-fact override
        # (extraction_method / review_state / anchor_type /
        # equivalence_key / why_* / client_sample_key). Slice 1
        # perimeter: record id captured while the SourceDocument was
        # attached (its session closed earlier).
        anchor, ef = build_anchor_and_fact(
            f, source_id=src_uuid, person_record_id=record_id,
        )
        # Track keys we've added in this push so the same key emitted
        # twice in one payload (defense-in-depth) doesn't go to the
        # batch twice.
        if f.client_sample_key:
            existing_csks.add(f.client_sample_key)
        pending.append((anchor, ef))
        if len(pending) >= BATCH:
            await _flush()
    await _flush()

    async with SessionLocal() as db:
        row = await db.get(SourceDocument, src_uuid)
        if row is not None:
            m = dict(row.raw_metadata or {})
            m["processing_status"] = "completed"
            m["processing_completed_at"] = datetime.now(UTC).isoformat()
            m["metric_counts"] = parsed.metric_counts
            m["workout_count"] = parsed.workout_count
            m["sleep_session_count"] = parsed.sleep_session_count
            m["medication_count"] = parsed.medication_count
            m["symptom_count"] = parsed.symptom_count
            m["fact_count"] = fact_count
            # Cross-push dedup count: rows in this push that hashed to
            # the same client_sample_key as something already in the DB.
            # Healthy chronic-med setup will see this >0 on every push
            # because the iOS app re-sends history; if it's 0 on a fresh
            # push the dedup may not be firing.
            m["dedup_skipped_count"] = skipped_dupe_count
            m["skipped_metrics"] = sorted(set(parsed.skipped_metrics))
            m["unhandled_sections"] = sorted(set(parsed.unhandled_sections))
            m["parse_warnings"] = parsed.parse_warnings[:50]
            row.raw_metadata = m
            await db.commit()

    log.info(
        "auto_export_push_processed",
        source_id=source_id,
        fact_count=fact_count,
        dedup_skipped=skipped_dupe_count,
        workouts=parsed.workout_count,
        sleep_sessions=parsed.sleep_session_count,
        medications=parsed.medication_count,
        symptoms=parsed.symptom_count,
    )
    return {"status": "completed", "fact_count": fact_count}
