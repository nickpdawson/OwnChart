"""Live-Postgres check of retrieval coverage (ownchart#23, #105).

test_ask_absent_item_honesty.py proves the logic with canned rows. This
file runs build_retrieval_coverage against Postgres: the JSONB reads, the
latest-extraction-job subquery and the grouping all have to work, and
record B's facts, sources and jobs must not move record A's numbers.
The Event Intelligence coverage (ownchart#105) is checked the same way:
its Event-window count and record counts see record A only.

The scratch database is created empty, built with `metadata.create_all`,
and dropped afterwards.

Enabled only with OWNCHART_LIVE_PG_TESTS=1 and OWNCHART_DATABASE_URL set.
"""

from __future__ import annotations

import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from ownchart.canonical.episode_intelligence import plan_episode_intelligence
from ownchart.llm.episode_intelligence import build_ei_coverage, shown_fact_ids
from ownchart.llm.retrieval_coverage import build_retrieval_coverage
from ownchart.models.base import Base
from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.extraction_job import ExtractionJob
from ownchart.models.person_record import PersonRecord
from ownchart.models.source_document import SourceDocument
from ownchart.models.user import User

LIVE = os.environ.get("OWNCHART_LIVE_PG_TESTS") == "1"
DATABASE_URL = os.environ.get("OWNCHART_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (LIVE and DATABASE_URL),
    reason="live Postgres tests need OWNCHART_LIVE_PG_TESTS=1 and OWNCHART_DATABASE_URL",
)

SCRATCH_PREFIX = "oc_cov_"
SAFE_DB_NAME = re.compile(r"^[A-Za-z0-9_]+$")
NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    name = f"{SCRATCH_PREFIX}{secrets.token_hex(6)}"
    assert SAFE_DB_NAME.match(name)
    base = make_url(DATABASE_URL)
    maint = create_async_engine(
        base.set(database="postgres"), poolclass=NullPool, isolation_level="AUTOCOMMIT",
    )
    async with maint.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    engine: AsyncEngine = create_async_engine(base.set(database=name), poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as s:
            yield s
    finally:
        await engine.dispose()
        async with maint.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await maint.dispose()


async def _record(db: AsyncSession, user: User, name: str) -> uuid.UUID:
    r = PersonRecord(
        display_name=name, is_self=False, created_by_user_id=user.id,
        created_at=NOW, updated_at=NOW,
    )
    db.add(r)
    await db.flush()
    return r.id


async def _source(
    db: AsyncSession, user: User, rec: uuid.UUID, source_type: str,
    meta: dict[str, Any] | None = None,
) -> SourceDocument:
    s = SourceDocument(
        owner_user_id=user.id, person_record_id=rec, source_type=source_type,
        storage_uri=f"/x/{secrets.token_hex(4)}", hash=secrets.token_hex(8),
        acquired_at=NOW, raw_metadata=meta,
    )
    db.add(s)
    await db.flush()
    return s


def _fact(
    rec: uuid.UUID, state: str, when: datetime | None, *,
    fact_type: str = "condition", method: str = "fhir_r4",
) -> ExtractedFact:
    return ExtractedFact(
        person_record_id=rec, fact_type=fact_type, label=f"f-{secrets.token_hex(3)}",
        date_start=when, extraction_method=method, review_state=state,
        evidence_anchor_ids=[], created_at=NOW, updated_at=NOW,
    )


async def _job(
    db: AsyncSession, user: User, src: SourceDocument, status: str, age_days: int,
) -> None:
    assert src.person_record_id is not None
    db.add(ExtractionJob(
        source_document_id=src.id, person_record_id=src.person_record_id,
        user_id=user.id, status=status, created_at=NOW - timedelta(days=age_days),
    ))
    await db.flush()


async def _cov(db: AsyncSession, rec: uuid.UUID | None, **kw: Any) -> Any:
    args: dict[str, Any] = dict(scope_type="whole_record", facts_retrieved=3, retrieval_limit=25)
    args.update(kw)
    return await build_retrieval_coverage(db, person_record_id=rec, **args)


async def test_counts_on_postgres_and_record_isolation(session: AsyncSession) -> None:
    db = session
    user = User(email=f"{secrets.token_hex(4)}@example.test", password_hash=secrets.token_hex(8))
    db.add(user)
    await db.flush()
    rec_a = await _record(db, user, "A")
    rec_b = await _record(db, user, "B")
    rec_empty = await _record(db, user, "Empty")

    # Record A: processed sources, one PDF of each state, notes, photos.
    await _source(db, user, rec_a, "fhir_bundle")
    await _source(db, user, rec_a, "native_healthkit", {"anything": 1})
    await _source(db, user, rec_a, "pdf", {"pdf_render_status": "pending"})
    never = await _source(db, user, rec_a, "pdf", {"pdf_render_status": "completed"})
    done = await _source(db, user, rec_a, "fax_pdf", {"pdf_render_status": "completed"})
    await _job(db, user, done, "failed", 3)
    await _job(db, user, done, "completed", 1)  # latest wins
    retried = await _source(db, user, rec_a, "pdf", {"pdf_render_status": "completed"})
    await _job(db, user, retried, "completed", 3)
    await _job(db, user, retried, "failed", 1)
    partial = await _source(db, user, rec_a, "pdf", {"pdf_render_status": "completed"})
    db.add(ExtractionJob(
        source_document_id=partial.id, person_record_id=rec_a, user_id=user.id,
        status="completed", page_errors=[{"page": 2, "error": "x"}], created_at=NOW,
    ))
    subset = await _source(db, user, rec_a, "pdf", {"pdf_render_status": "completed"})
    db.add(ExtractionJob(
        source_document_id=subset.id, person_record_id=rec_a, user_id=user.id,
        status="completed", page_errors=[], only_pages=[1], created_at=NOW,
    ))
    await _source(db, user, rec_a, "clinical_note",
                  {"has_plaintext": True, "plaintext_length": 900})
    await _source(db, user, rec_a, "clinical_note",
                  {"has_plaintext": True, "plaintext_length": 900,
                   "extraction_status": "completed"})
    await _source(db, user, rec_a, "photo", {"vision": {"relevance_score": 10}})
    await _source(db, user, rec_a, "photo", {"vision_pending": True})
    for state, when in (
        ("confirmed", datetime(2009, 3, 1, tzinfo=UTC)),
        ("needs_review", datetime(2026, 11, 30, tzinfo=UTC)),
        ("extracted", None),
        ("deferred", datetime(1990, 1, 1, tzinfo=UTC)),
        ("source_only", datetime(2030, 1, 1, tzinfo=UTC)),
        ("rejected", datetime(1980, 1, 1, tzinfo=UTC)),
    ):
        db.add(_fact(rec_a, state, when))

    # Record B: a lot of everything, including a job on its own copy of a
    # PDF. None of it may show up in A's numbers.
    for _ in range(5):
        await _source(db, user, rec_b, "pdf", {"pdf_render_status": "completed"})
        await _source(db, user, rec_b, "clinical_note",
                      {"has_plaintext": True, "plaintext_length": 900})
    b_pdf = await _source(db, user, rec_b, "pdf", {"pdf_render_status": "completed"})
    await _job(db, user, b_pdf, "running", 0)
    for i in range(40):
        db.add(_fact(rec_b, "confirmed", datetime(1950 + i, 1, 1, tzinfo=UTC)))
    await db.commit()

    before = await _cov(db, rec_a)
    assert before.facts_total_in_record == 3
    assert before.facts_set_aside_in_record == 2
    assert before.facts_rejected_in_record == 1
    assert before.sources_total_in_record == 12
    assert before.pending_by_reason == {
        "pdf_partially_extracted": 2,
        "pdf_render_pending": 1,
        "pdf_not_extracted": 1,
        "extraction_failed": 1,
        "clinical_note_unextracted": 1,
        "photo_analysis_pending": 1,
    }
    assert before.unextracted_or_pending_sources == 7
    # Set-aside and rejected facts do not stretch the searchable span.
    assert (before.earliest_fact_date, before.latest_fact_date) == ("2009-03-01", "2026-11-30")
    assert before.completeness == "has_unextracted_sources"
    assert never.id  # the never-extracted PDF is the pdf_not_extracted one

    # B grows; A's coverage does not move.
    for _ in range(7):
        await _source(db, user, rec_b, "photo", {"vision_pending": True})
        db.add(_fact(rec_b, "deferred", None))
    await db.commit()
    after = await _cov(db, rec_a)
    assert after.as_dict() == before.as_dict()

    b = await _cov(db, rec_b)
    assert b.facts_total_in_record == 40
    assert b.facts_set_aside_in_record == 7
    assert b.pending_by_reason == {
        "pdf_not_extracted": 5, "pdf_extraction_pending": 1,
        "clinical_note_unextracted": 5, "photo_analysis_pending": 7,
    }

    empty = await _cov(db, rec_empty, facts_retrieved=0)
    assert empty.completeness == "empty_record"
    assert empty.facts_total_in_record == 0 and empty.sources_total_in_record == 0

    # No record id: nothing is counted at all.
    none = await _cov(db, None)
    assert none.completeness == "coverage_unavailable"
    assert none.facts_total_in_record is None


async def test_full_and_truncated_on_postgres(session: AsyncSession) -> None:
    db = session
    user = User(email=f"{secrets.token_hex(4)}@example.test", password_hash=secrets.token_hex(8))
    db.add(user)
    await db.flush()
    rec = await _record(db, user, "A")
    await _source(db, user, rec, "fhir_bundle")
    db.add(_fact(rec, "confirmed", datetime(2020, 1, 1, tzinfo=UTC)))
    await db.commit()

    full = await _cov(db, rec, facts_retrieved=0)
    assert full.completeness == "full_imported_record"
    assert full.limits == ()

    capped = await _cov(db, rec, facts_retrieved=25)
    assert capped.completeness == "truncated_retrieval"

    narrowed = await _cov(db, rec, scope_type="period", facts_retrieved=0)
    assert narrowed.completeness == "narrowed_scope"

    # The session is still usable for the caller's writes afterwards.
    db.add(_fact(rec, "confirmed", None))
    await db.commit()


async def test_event_intelligence_coverage_on_postgres(session: AsyncSession) -> None:
    db = session
    user = User(email=f"{secrets.token_hex(4)}@example.test", password_hash=secrets.token_hex(8))
    db.add(user)
    await db.flush()
    rec_a = await _record(db, user, "A")
    rec_b = await _record(db, user, "B")
    day = datetime(2024, 6, 1, 15, 0, tzinfo=UTC)

    await _source(db, user, rec_a, "fhir_bundle")
    await _source(db, user, rec_a, "clinical_note",
                  {"has_plaintext": True, "plaintext_length": 900})
    anchor = _fact(rec_a, "confirmed", day, fact_type="procedure")
    db.add(anchor)
    # Same-day observation: in the window, never shown as an entry.
    db.add(_fact(rec_a, "confirmed", day, fact_type="observation"))
    # Wearable data reaches the model only as aggregates.
    db.add(_fact(rec_a, "confirmed", day, fact_type="observation", method="native_healthkit"))
    db.add(_fact(rec_a, "confirmed", datetime(2010, 1, 1, tzinfo=UTC)))
    # Record B: same dates, more of everything.
    for _ in range(30):
        db.add(_fact(rec_b, "confirmed", day, fact_type="procedure"))
        await _source(db, user, rec_b, "pdf", {"pdf_render_status": "pending"})
    await db.commit()

    payload = await plan_episode_intelligence(
        db, person_record_id=rec_a, user_id=user.id, fact_id=anchor.id, now=NOW,
    )
    assert payload is not None
    assert shown_fact_ids(payload) == {anchor.id}

    cov = await build_ei_coverage(
        db, person_record_id=rec_a, planner_payload=payload,
        payload_chars=1000, searched_text=None, now=NOW,
    )
    assert cov.scope_type == "event_window"
    assert cov.facts_retrieved == 1
    # The observation is in A's window but was not shown.
    assert cov.retrieval_capped is True
    assert cov.facts_total_in_record == 4
    assert cov.sources_total_in_record == 2
    assert cov.pending_by_reason == {"clinical_note_unextracted": 1}
    assert (cov.earliest_fact_date, cov.latest_fact_date) == ("2010-01-01", "2024-06-01")
    assert cov.completeness == "narrowed_scope"
    assert "has_unextracted_sources" in cov.limits

    # Only the anchor in A's window: nothing more to show.
    db.add(_fact(rec_b, "confirmed", day, fact_type="observation"))
    await db.commit()
    lone = await _record(db, user, "Lone")
    only = _fact(lone, "confirmed", day, fact_type="procedure")
    db.add(only)
    await db.commit()
    lone_payload = await plan_episode_intelligence(
        db, person_record_id=lone, user_id=user.id, fact_id=only.id, now=NOW,
    )
    assert lone_payload is not None
    lone_cov = await build_ei_coverage(
        db, person_record_id=lone, planner_payload=lone_payload,
        payload_chars=1000, searched_text=None, now=NOW,
    )
    assert lone_cov.retrieval_capped is False
    assert lone_cov.facts_total_in_record == 1
    assert lone_cov.sources_total_in_record == 0
    assert lone_cov.completeness == "narrowed_scope"

    # A fact id from another record anchors nothing.
    assert await plan_episode_intelligence(
        db, person_record_id=lone, user_id=user.id, fact_id=anchor.id, now=NOW,
    ) is None
