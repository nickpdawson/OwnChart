"""Demo data seed — ingests a bundled synthetic FHIR JSON file.

Runs once when OWNCHART_DEMO_MODE=true and the demo user has zero
sources. Looks for `/app/infra/demo_data/sample_patient.json` (or
the path set by OWNCHART_DEMO_BUNDLE_PATH). Skips silently if no
bundle is present so the demo container can still boot for UI work
without the full dataset.

Synthetic data sourcing options for the operator:
  - Synthea (https://github.com/synthetichealth/synthea) — generates
    Apache-2.0 FHIR bundles for arbitrary synthetic patients. The
    typical workflow: `./run_synthea -p 1 --exporter.fhir.export
    true`, then copy `output/fhir/*.json` to
    infra/demo_data/sample_patient.json.
  - Epic FHIR sandbox patient bundles — public sample data.
  - Hand-curated minimal bundle for QA.

The seed does NOT contact any remote FHIR server. Everything is
local file → DB.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sqlalchemy import CursorResult, Result, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..ingest import storage
from ..models.conversation import Conversation
from ..models.episode import Episode
from ..models.evidence_anchor import EvidenceAnchor
from ..models.extracted_fact import ExtractedFact
from ..models.source_document import SourceDocument
from ..models.topic import Topic
from ..models.user import User
from .config import get_settings
from .demo_calendar_seed import _ensure_demo_record
from .logger import get_logger

log = get_logger("ownchart.core.demo_data_seed")


_DEFAULT_BUNDLE_PATH = "/app/infra/demo_data/sample_patient.json"


def _bundle_path() -> Path:
    return Path(os.environ.get("OWNCHART_DEMO_BUNDLE_PATH", _DEFAULT_BUNDLE_PATH))


def _rowcount(result: Result[Any]) -> int:
    # A DELETE returns a CursorResult; execute() is typed as Result.
    return cast("CursorResult[Any]", result).rowcount or 0


async def purge_stale_demo_state_if_needed(
    db: AsyncSession,
    *,
    max_age_hours: int = 24,
) -> dict[str, int]:
    """Purge per-visitor conversations, user-saved episodes and
    visitor-saved dossiers older than ``max_age_hours`` from the shared
    demo account.

    The demo account is shared across visitors; per-visitor scoping
    (see core/demo_session.py) hides one visitor's chat from the next,
    but the rows still accumulate in the DB. This sweep keeps the DB
    bounded and limits the leakage window if a filter ever regresses
    — old chats are simply gone.

    No-op outside demo mode. Returns counts for observability.
    """
    s = get_settings()
    if not s.demo_mode:
        return {"conversations": 0, "episodes": 0, "topics": 0}

    demo_user = (await db.execute(
        select(User).where(User.email == s.demo_user_email)
    )).scalar_one_or_none()
    if demo_user is None:
        return {"conversations": 0, "episodes": 0, "topics": 0}

    cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)

    # Conversations: every demo-mode conversation is a visitor chat
    # (there's no seeded conversation in the demo bundle). Delete
    # anything older than cutoff, regardless of session id.
    conv_del = await db.execute(
        delete(Conversation)
        .where(Conversation.user_id == demo_user.id)
        .where(Conversation.created_at < cutoff)
    )

    # Episodes: only user-created saves get the per-visitor stamp.
    # Seeded / LLM / heuristic episodes stay forever; user saves
    # purge with their parent conversation.
    ep_del = await db.execute(
        delete(Episode)
        .where(Episode.user_id == demo_user.id)
        .where(Episode.created_by == "user")
        .where(Episode.created_at < cutoff)
    )

    # Topics: only save-as-topic dossiers carry a visitor stamp in
    # scope (ownchart#102). Seeded dossiers have scope NULL and stay.
    # Brief rows and brief messages cascade with the topic.
    topic_del = await db.execute(
        delete(Topic)
        .where(Topic.created_by == demo_user.id)
        .where(Topic.scope["demo_session_id"].astext.is_not(None))
        .where(Topic.created_at < cutoff)
    )

    await db.commit()

    return {
        "conversations": _rowcount(conv_del),
        "episodes": _rowcount(ep_del),
        "topics": _rowcount(topic_del),
    }


async def seed_demo_data_if_needed(db: AsyncSession) -> int:
    """If demo mode is on and the demo user has no sources, ingest
    the bundled FHIR JSON. Returns the number of source documents
    created (0 if nothing happened).
    """
    s = get_settings()
    if not s.demo_mode:
        return 0

    demo_user = (await db.execute(
        select(User).where(User.email == s.demo_user_email)
    )).scalar_one_or_none()
    if demo_user is None:
        log.info("demo_data_seed_skip_no_user")
        return 0

    existing = (await db.execute(
        select(func.count(SourceDocument.id))
        .where(SourceDocument.owner_user_id == demo_user.id)
    )).scalar_one() or 0
    if existing > 0:
        return 0

    path = _bundle_path()
    if not path.exists():
        log.info("demo_data_seed_skip_no_bundle", path=str(path))
        return 0

    # person_record_id is NOT NULL on source_documents, evidence_anchors
    # and extracted_facts (migration 0031). On a fresh DB the demo user
    # has no record yet, so create it here; the calendar seed reuses it.
    record_id = await _ensure_demo_record(db, demo_user)
    if record_id is None:
        log.warning("demo_data_seed_skip_no_record")
        return 0

    try:
        bundle_bytes = path.read_bytes()
        bundle = json.loads(bundle_bytes.decode("utf-8"))
    except (OSError, ValueError) as e:
        log.warning("demo_data_seed_read_failed", error=str(e))
        return 0

    # Persist the raw bundle as one SourceDocument — same shape the
    # SMART-on-FHIR live ingest produces.
    async def _stream():
        yield bundle_bytes

    blob = await storage.write_blob(_stream(), suffix=".json")
    src = SourceDocument(
        owner_user_id=demo_user.id,
        person_record_id=record_id,
        source_type="fhir_bundle",
        original_filename=path.name,
        storage_uri=blob.storage_uri,
        hash=f"sha256:{blob.sha256}",
        mime_type="application/fhir+json",
        acquired_at=datetime.now(UTC),
        source_system="demo:synthetic",
        source_label="Synthetic patient bundle (demo)",
        raw_metadata={
            "demo_seed": True,
            "deduplicated": blob.already_existed,
            "size_bytes": blob.size_bytes,
            "entries": _entry_count(bundle),
        },
    )
    db.add(src)
    await db.flush()

    # Extract individual ExtractedFact + EvidenceAnchor rows so the
    # dossiers, timeline, and Episode Intelligence pages have
    # something to render. Reuses the same helpers the live
    # connector sync uses (lazy import — routes/ depends on core/,
    # so core/ can't depend on routes/ statically).
    facts_created = await _extract_facts_from_bundle(db, src, bundle)
    await db.commit()
    log.info("demo_data_seed_done",
             source_id=str(src.id),
             entries=_entry_count(bundle),
             facts_extracted=facts_created)
    return 1


def _entry_count(bundle: dict) -> int:
    if not isinstance(bundle, dict):
        return 0
    entries = bundle.get("entry")
    return len(entries) if isinstance(entries, list) else 0


async def _extract_facts_from_bundle(
    db: AsyncSession,
    src: SourceDocument,
    bundle: dict,
) -> int:
    """Reshape Bundle.entry[] → {resourceType: [resources]} (the same
    `snap.fhir` shape the live SMART-on-FHIR fetcher produces), then
    walk the same per-resource steps as `routes.connectors.sync_connection`.
    Returns the number of ExtractedFact rows created.

    Keep this loop in step with the live sync: same date resolution
    (date, precision, provenance), same Condition lifecycle handling,
    and every anchor and fact stamped with the source's record.
    """
    snap_fhir: dict[str, list[dict]] = {}
    for entry in bundle.get("entry", []) or []:
        if not isinstance(entry, dict):
            continue
        res = entry.get("resource")
        if not isinstance(res, dict):
            continue
        rt = res.get("resourceType")
        if not isinstance(rt, str):
            continue
        snap_fhir.setdefault(rt, []).append(res)

    if not snap_fhir:
        return 0

    # Lazy imports — routes/connectors pulls in FastAPI deps. Doing
    # this here avoids an import cycle at module-load time.
    from ..ingest.fact_classifier import review_state_for_fhir
    from ..routes.connectors import (
        _FHIR_TO_CLAIM,
        _build_encounter_date_index,
        _classify_condition_lifecycle,
        _date_for_with_fallback,
        _label_for,
    )

    record_id = src.person_record_id

    encounter_dates = _build_encounter_date_index(snap_fhir)
    fact_count = 0
    skipped_refuted = 0
    for rt, resources in snap_fhir.items():
        fact_type = _FHIR_TO_CLAIM.get(rt)
        if not fact_type:
            continue
        for res in resources:
            historical_status: str | None = None
            if rt == "Condition":
                historical_status, should_skip = _classify_condition_lifecycle(res)
                if should_skip:
                    skipped_refuted += 1
                    continue
            anchor = EvidenceAnchor(
                source_document_id=src.id,
                person_record_id=record_id,
                anchor_type="fhir_resource",
                section_path=f"{rt}/{res.get('id', '?')}",
                text_excerpt=None,
            )
            db.add(anchor)
            await db.flush()
            ds, dp, prov = _date_for_with_fallback(res, encounter_dates)
            label = _label_for(res)
            db.add(ExtractedFact(
                fact_type=fact_type,
                person_record_id=record_id,
                label=label,
                description=None,
                date_start=ds,
                date_end=None,
                date_precision=dp,
                date_provenance=prov,
                historical_status=historical_status,
                confidence=85,
                review_state=review_state_for_fhir(label),
                evidence_anchor_ids=[anchor.id],
                extraction_method="fhir_resource",
            ))
            fact_count += 1
    if skipped_refuted:
        log.info("fhir_refuted_facts_skipped", count=skipped_refuted, source_id=str(src.id))
    return fact_count
