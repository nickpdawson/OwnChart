"""Backfill ExtractedFact.date_start from linked FHIR Encounters.

Some EHR FHIR endpoints ((observed on at least one EHR)) return Procedures and other
clinically-meaningful resources without their own date fields, while
the parent Encounter is properly dated. The new ingest code falls back
to the encounter date at write time; this script reapplies that
fallback to facts that were already ingested before that fix landed.

Run inside the api container:

    docker compose exec api python -m ownchart.scripts.backfill_encounter_dates

Idempotent: only updates facts whose `date_start IS NULL`. Each dated
fact gets the same `date_provenance` live sync would stamp ('explicit',
'issued_approximate' or 'encounter_proximate'), so display surfaces that
filter to 'explicit' do not mistake an encounter date for the event
date. Reads each `fhir_bundle` SourceDocument's stored JSON to resolve
the encounter graph; never re-fetches from the EHR.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.db import SessionLocal
from ..core.logger import get_logger
from ..models.evidence_anchor import EvidenceAnchor
from ..models.extracted_fact import ExtractedFact
from ..models.source_document import SourceDocument
from ..routes.connectors import (
    _build_encounter_date_index,
    _date_for_with_fallback,
)

log = get_logger("ownchart.scripts.backfill_encounter_dates")


def _load_snapshot(src: SourceDocument) -> dict[str, Any] | None:
    """Read the stored FHIR snapshot JSON for one source, or None if unusable."""
    bundle_path = Path(src.storage_uri)
    if not bundle_path.exists():
        log.warning("fhir_bundle_missing_on_disk", source_id=str(src.id), path=str(bundle_path))
        return None
    try:
        snap = json.loads(bundle_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log.warning(
            "fhir_bundle_parse_failed",
            source_id=str(src.id),
            error=f"{type(e).__name__}: {e}",
        )
        return None
    if not isinstance(snap, dict):
        log.warning("fhir_bundle_not_object", source_id=str(src.id))
        return None
    return snap


async def _backfill_for_source(db: AsyncSession, src: SourceDocument) -> tuple[int, int]:
    """Apply the date-resolution chain to undated facts anchored to one fhir_bundle source.

    Returns (facts_examined, facts_updated).
    """
    snap = _load_snapshot(src)
    if snap is None:
        return (0, 0)

    # No early return on an empty index: a resource's own date (e.g.
    # performedPeriod, added after some facts were ingested) can still
    # resolve when the bundle carries no dated Encounters.
    encounter_dates = _build_encounter_date_index(snap)

    # Build {section_path → resource} so we can look up by anchor.
    resource_by_section: dict[str, dict[str, Any]] = {}
    for rt, resources in snap.items():
        if not isinstance(resources, list):
            continue
        for res in resources:
            rid = res.get("id") if isinstance(res, dict) else None
            if isinstance(rid, str):
                resource_by_section[f"{rt}/{rid}"] = res

    # Pull all anchors on this source, then their facts.
    anc_q = await db.execute(
        select(EvidenceAnchor).where(EvidenceAnchor.source_document_id == src.id)
    )
    anchors_by_id: dict[uuid.UUID, EvidenceAnchor] = {}
    for a in anc_q.scalars().all():
        anchors_by_id[a.id] = a
    if not anchors_by_id:
        return (0, 0)

    anchor_ids = list(anchors_by_id.keys())
    fact_q = await db.execute(
        select(ExtractedFact)
        .where(ExtractedFact.evidence_anchor_ids.op("&&")(anchor_ids))
        .where(ExtractedFact.date_start.is_(None))
    )
    facts = list(fact_q.scalars().all())

    examined = len(facts)
    updated = 0
    for f in facts:
        if not f.evidence_anchor_ids:
            continue
        anc = anchors_by_id.get(f.evidence_anchor_ids[0])
        if anc is None or not anc.section_path:
            continue
        res = resource_by_section.get(anc.section_path)
        if not isinstance(res, dict):
            continue
        # Apply the full current date-resolution chain (own date first,
        # then encounter fallback). We don't pre-skip on `own date
        # exists` — earlier ingests ran before the performedPeriod fix
        # landed, so facts with null date_start may now resolve to a
        # date that *is* on the resource itself.
        ds, dp, prov = _date_for_with_fallback(res, encounter_dates)
        if ds is None:
            continue
        f.date_start = ds
        f.date_precision = dp or "day"
        f.date_provenance = prov
        updated += 1

    if updated:
        await db.commit()
    return (examined, updated)


async def main() -> int:
    total_examined = 0
    total_updated = 0
    sources_touched = 0
    async with SessionLocal() as db:
        srcs = (await db.execute(
            select(SourceDocument).where(SourceDocument.source_type == "fhir_bundle")
        )).scalars().all()
        for src in srcs:
            examined, updated = await _backfill_for_source(db, src)
            total_examined += examined
            total_updated += updated
            if updated:
                sources_touched += 1
                log.info(
                    "fhir_source_backfilled",
                    source_id=str(src.id),
                    examined=examined,
                    updated=updated,
                )
    print(
        f"Encounter-date backfill complete. "
        f"Sources scanned: {len(srcs)}; updated: {sources_touched}. "
        f"Facts examined (null date_start, FHIR-anchored): {total_examined}; "
        f"updated: {total_updated}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
