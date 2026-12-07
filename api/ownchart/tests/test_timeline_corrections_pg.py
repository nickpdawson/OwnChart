"""Live-Postgres parity for timeline corrections (ownchart#24).

test_timeline_corrections.py drives the routes with a fake session, so it
cannot show that the SQL half and the Python half of each endpoint agree.
This file runs the real handlers against Postgres.

Parity check: record A holds facts as extracted plus the patient's
assertions; record B holds the same facts already stored with their
corrected values and no assertions. A's corrected facts go through the
Python path, B's through plain SQL. Every endpoint must give the same
answer for both, apart from ids and the `original_*` fields.

The scratch database is created empty, built with `metadata.create_all`
(the timeline tables have no pgvector columns), and dropped afterwards.
Its server TimeZone is set to America/Denver so a UTC-vs-local bucketing
mismatch shows up as a failure.

Enabled only with OWNCHART_LIVE_PG_TESTS=1 and OWNCHART_DATABASE_URL set.
Skipped otherwise, including in CI's api-tests job.
"""

from __future__ import annotations

import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from ownchart.models.base import Base
from ownchart.models.evidence_anchor import EvidenceAnchor
from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.person_record import PersonRecord
from ownchart.models.source_document import SourceDocument
from ownchart.models.user import User
from ownchart.models.user_assertion import UserAssertion
from ownchart.routes import timeline as tl
from ownchart.routes.topics import _cluster_id_for

LIVE = os.environ.get("OWNCHART_LIVE_PG_TESTS") == "1"
DATABASE_URL = os.environ.get("OWNCHART_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (LIVE and DATABASE_URL),
    reason="live Postgres tests need OWNCHART_LIVE_PG_TESTS=1 and OWNCHART_DATABASE_URL",
)

SCRATCH_PREFIX = "oc_tl_"
SAFE_DB_NAME = re.compile(r"^[A-Za-z0-9_]+$")
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _dt(y: int, m: int = 1, d: int = 1, h: int = 12) -> datetime:
    return datetime(y, m, d, h, 0, tzinfo=UTC)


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
        await conn.execute(text(f"ALTER DATABASE \"{name}\" SET timezone TO 'America/Denver'"))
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


# ---------------------------------------------------------------------------
# Seeding


@dataclass
class Spec:
    """One fact: extracted values, and what the patient did to it."""

    label: str
    when: datetime | None
    fact_type: str = "procedure"
    significance: str | None = "major_procedure"
    method: str = "fhir_r4"
    source: str = "Clinic A"
    # (kind, day, canonical_label, canonical_date_start)
    assertions: list[tuple[str, int, str | None, datetime | None]] = field(default_factory=list)
    final_state: str = "extracted"

    def effective(self) -> tuple[str, datetime | None]:
        label, when = self.label, self.when
        for kind, _, lbl, dt in sorted(self.assertions, key=lambda a: a[1]):
            if kind == "correct":
                label = lbl or label
                when = dt or when
        return label, when


def _specs() -> list[Spec]:
    hr = [
        Spec(f"Heart rate: {60 + i} bpm", _dt(2021, 1 + i % 12, 1 + i), "observation",
             None, "health_auto_export", "Apple Health")
        for i in range(20)
    ]
    return [
        # Untouched facts sharing clusters with corrected ones.
        Spec("Left knee arthroscopy", _dt(2024, 6, 1), source="Clinic B"),
        Spec("Left knee arthroscopy", _dt(2024, 9, 1), source="Clinic A"),
        Spec("Essential hypertension", _dt(2021, 5, 1), "condition", "major_diagnosis"),
        # Label fix into an existing cluster; same source as one of its facts.
        Spec("Right knee arthroscopy", _dt(2024, 3, 1), source="Clinic A",
             assertions=[("correct", 1, "Left knee arthroscopy", None)],
             final_state="corrected"),
        # Two label corrections: the later wins.
        Spec("Cataract extraction", _dt(2023, 5, 1),
             assertions=[("correct", 1, "Cataract surgery", None),
                         ("correct", 2, "Cataract surgery, left eye", None)],
             final_state="corrected"),
        # Label fix, annotation, date-only fix, annotation.
        Spec("Tonsil removal", _dt(2015, 5, 1),
             assertions=[("correct", 1, "Tonsillectomy", None), ("annotate", 2, None, None),
                         ("correct", 3, None, _dt(2015, 8, 20)), ("annotate", 4, None, None)],
             final_state="corrected"),
        # Date fix across years into an existing cluster.
        Spec("Essential hypertension", _dt(2019, 6, 1), "condition", "major_diagnosis",
             assertions=[("correct", 1, None, _dt(2021, 2, 10))], final_state="corrected"),
        # Late-evening Denver time that is next-year UTC.
        Spec("Flu shot", _dt(2019, 12, 31, 3), "immunization", "major_event",
             assertions=[("correct", 1, None, datetime(2020, 1, 1, 5, 30, tzinfo=UTC))],
             final_state="corrected"),
        # Corrected then rejected: gone.
        Spec("Appendectomy", _dt(2022, 8, 1),
             assertions=[("correct", 1, "Appendectomy (open)", None), ("reject", 2, None, None)],
             final_state="rejected"),
        # Rejected then corrected: back.
        Spec("Gallbladder removal", _dt(2016, 5, 1),
             assertions=[("reject", 1, None, None), ("correct", 2, "Cholecystectomy", None)],
             final_state="corrected"),
        # Rejected then confirmed (no correction): SQL path, visible.
        Spec("Colonoscopy", _dt(2018, 3, 3),
             assertions=[("reject", 1, None, None), ("confirm", 2, None, None)],
             final_state="confirmed"),
        # Undated, dated by the patient; undated, relabelled only.
        Spec("Tonsillectomy", None, assertions=[("correct", 1, None, _dt(2017, 9, 9))],
             final_state="corrected"),
        Spec("Fracture", None, "condition",
             assertions=[("correct", 1, "Left wrist fracture", None)], final_state="corrected"),
        Spec("Asthma", None, "condition"),
        # Wearable: one reading re-dated 2020 → 2021, merging with the rest.
        Spec("Heart rate: 72 bpm", _dt(2020, 4, 1), "observation", None,
             "health_auto_export", "Apple Health",
             assertions=[("correct", 1, None, _dt(2021, 4, 1))], final_state="corrected"),
        *hr,
    ]


@dataclass
class Seeded:
    corrected: uuid.UUID  # record A: extracted values + assertions
    baked: uuid.UUID  # record B: corrected values stored directly
    other: uuid.UUID  # record C: unrelated
    fact_ids_a: dict[str, uuid.UUID]


async def _seed(db: AsyncSession) -> Seeded:
    user = User(email=f"{secrets.token_hex(4)}@example.test", password_hash=secrets.token_hex(8))
    db.add(user)
    await db.flush()
    recs = []
    for name in ("A", "B", "C"):
        r = PersonRecord(
            display_name=name, is_self=False, created_by_user_id=user.id,
            created_at=NOW, updated_at=NOW,
        )
        db.add(r)
        recs.append(r)
    await db.flush()
    rec_a, rec_b, rec_c = recs

    async def anchor(rec: PersonRecord, source: str, cache: dict[str, uuid.UUID]) -> uuid.UUID:
        if source not in cache:
            doc = SourceDocument(
                owner_user_id=user.id, person_record_id=rec.id, source_type="fhir",
                storage_uri=f"/x/{secrets.token_hex(4)}", hash=secrets.token_hex(8),
                acquired_at=NOW, source_label=source,
            )
            db.add(doc)
            await db.flush()
            cache[source] = doc.id
        a = EvidenceAnchor(
            source_document_id=cache[source], person_record_id=rec.id, anchor_type="fhir_path",
        )
        db.add(a)
        await db.flush()
        return a.id

    docs_a: dict[str, uuid.UUID] = {}
    docs_b: dict[str, uuid.UUID] = {}
    ids_a: dict[str, uuid.UUID] = {}
    for i, sp in enumerate(_specs()):
        created = NOW + timedelta(seconds=i)
        fa = ExtractedFact(
            person_record_id=rec_a.id, fact_type=sp.fact_type, label=sp.label,
            date_start=sp.when, significance=sp.significance, extraction_method=sp.method,
            review_state=sp.final_state, confidence=80,
            evidence_anchor_ids=[await anchor(rec_a, sp.source, docs_a)],
            created_at=created, updated_at=created,
        )
        db.add(fa)
        await db.flush()
        ids_a.setdefault(sp.label, fa.id)
        for kind, day, lbl, dt in sp.assertions:
            db.add(UserAssertion(
                user_id=user.id, person_record_id=rec_a.id, related_fact_id=fa.id,
                assertion_type=kind, canonical_label=lbl, canonical_date_start=dt,
                created_at=NOW + timedelta(days=day), updated_at=NOW + timedelta(days=day),
            ))
        label, when = sp.effective()
        db.add(ExtractedFact(
            person_record_id=rec_b.id, fact_type=sp.fact_type, label=label,
            date_start=when, significance=sp.significance, extraction_method=sp.method,
            review_state=sp.final_state, confidence=80,
            evidence_anchor_ids=[await anchor(rec_b, sp.source, docs_b)],
            created_at=created, updated_at=created,
        ))
    # Record C: its own fact, plus an assertion filed on C that targets
    # one of A's facts. Neither may show up on A.
    fc = ExtractedFact(
        person_record_id=rec_c.id, fact_type="procedure", label="Foreign procedure",
        date_start=_dt(2024, 2, 2), significance="major_procedure",
        extraction_method="fhir_r4", review_state="extracted", evidence_anchor_ids=[],
        created_at=NOW, updated_at=NOW,
    )
    db.add(fc)
    db.add(UserAssertion(
        user_id=user.id, person_record_id=rec_c.id,
        related_fact_id=ids_a["Left knee arthroscopy"], assertion_type="correct",
        canonical_label="LEAKED LABEL", canonical_date_start=_dt(2010, 1, 1),
        created_at=NOW, updated_at=NOW,
    ))
    # An assertion filed on A that targets C's fact.
    db.add(UserAssertion(
        user_id=user.id, person_record_id=rec_a.id, related_fact_id=fc.id,
        assertion_type="correct", canonical_label="Foreign relabel",
        created_at=NOW, updated_at=NOW,
    ))
    await db.commit()
    return Seeded(rec_a.id, rec_b.id, rec_c.id, ids_a)


def _ctx(record_id: uuid.UUID) -> Any:
    return cast(Any, type("Ctx", (), {"active_record_id": record_id})())


# ---------------------------------------------------------------------------
# Normalization: drop what legitimately differs between A and B


def _without_originals(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _without_originals(v) for k, v in obj.items() if not k.startswith("original_")}
    if isinstance(obj, list):
        return [_without_originals(v) for v in obj]
    return obj


def _shown(item: dict[str, Any]) -> str:
    return str(item.get("display_label") or item["label"])


def _norm_timeline(body: dict[str, Any]) -> dict[str, Any]:
    buckets = []
    for b in body["buckets"]:
        n = b["narrative"]
        buckets.append({
            "start": b["start"],
            "clinical": b["clinical"],
            "wearable": b["wearable"],
            "source": b["source"],
            "kind": n["kind"],
            "events": [(e["fact_type"], _shown(e), e["source_label"]) for e in n["top_events"]],
            "imports": n["top_imports"],
        })
    und = body["undated_history"]
    return {
        "range_start": body["range_start"],
        "buckets": buckets,
        "undated_total": und["total"],
        "undated": sorted((i["fact_type"], _shown(i)) for i in und["items"]),
    }


def _norm_period(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "clusters": [
            {k: v for k, v in c.items()} for c in body["clinical_clusters"]
        ],
        "wearable": body["wearable_summary"],
    }


def _norm_events(events: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (e["fact_type"], _shown(e), e["date_start"], e.get("source_label"))
        for e in events
    ]


async def _timeline(db: AsyncSession, rec: uuid.UUID, grain: tl.Grain, **kw: Any) -> dict[str, Any]:
    resp = await tl.get_timeline(
        cast(Any, None), _ctx(rec), db, kw.get("from_"), kw.get("to_"), grain,
    )
    return resp.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Tests


@pytest.mark.parametrize("grain", ["year", "month", "week"])
async def test_timeline_matches_baked_record(session: AsyncSession, grain: tl.Grain) -> None:
    s = await _seed(session)
    window = {"from_": _dt(2010), "to_": NOW}
    a = await _timeline(session, s.corrected, grain, **window)
    b = await _timeline(session, s.baked, grain, **window)
    assert _norm_timeline(a) == _norm_timeline(b)


async def test_default_window_matches_baked_record(session: AsyncSession) -> None:
    s = await _seed(session)
    a = await _timeline(session, s.corrected, "year")
    b = await _timeline(session, s.baked, "year")
    assert a["range_start"] == b["range_start"]
    assert a["range_start"].startswith("2015-08-20")


async def test_timeline_content_on_corrected_record(session: AsyncSession) -> None:
    s = await _seed(session)
    a = await _timeline(session, s.corrected, "year", from_=_dt(2010), to_=NOW)
    text_a = str(_without_originals(a))
    assert "Cataract extraction" in str(a)  # kept as original_label
    for gone in ("Appendectomy", "Right knee", "Cataract extraction", "LEAKED", "Foreign"):
        assert gone not in text_a
    buckets = {b["start"][:4]: b for b in a["buckets"]}
    assert "2022" not in buckets and "2019" not in buckets
    # Flu shot: 2019-12-31 03:00Z extracted, corrected to 2020-01-01 05:30Z.
    assert buckets["2020"]["clinical"]["by_type"] == {"immunization": 1}
    assert buckets["2021"]["clinical"]["by_type"] == {"condition": 2}
    assert buckets["2021"]["wearable"]["fact_count"] == 21
    assert buckets["2024"]["clinical"]["by_type"] == {"procedure": 3}
    assert buckets["2018"]["clinical"]["by_type"] == {"procedure": 1}  # reject → confirm
    assert buckets["2016"]["narrative"]["top_events"][0]["label"] == "Cholecystectomy"


async def test_period_matches_baked_record(session: AsyncSession) -> None:
    s = await _seed(session)
    for start, end in [(_dt(2024), _dt(2025)), (_dt(2021), _dt(2022)), (_dt(2010), NOW)]:
        a = await tl.get_timeline_period(_ctx(s.corrected), session, start, end)
        b = await tl.get_timeline_period(_ctx(s.baked), session, start, end)
        assert _norm_period(a.model_dump(mode="json")) == _norm_period(b.model_dump(mode="json"))
    knee = next(
        c for c in (await tl.get_timeline_period(_ctx(s.corrected), session, _dt(2024), _dt(2025)))
        .clinical_clusters if c.label == "Left knee arthroscopy"
    )
    assert knee.fact_count == 3
    assert knee.source_count == 2  # Clinic A counted once


async def test_cluster_facts_match_baked_record(session: AsyncSession) -> None:
    s = await _seed(session)
    for ft, norm in [
        ("procedure", "left knee arthroscopy"),
        ("condition", "essential hypertension"),
        ("procedure", "cataract surgery, left eye"),
    ]:
        cid = _cluster_id_for(ft, norm)
        a = await tl.get_period_cluster_facts(_ctx(s.corrected), session, _dt(2010), NOW, cid, 500)
        b = await tl.get_period_cluster_facts(_ctx(s.baked), session, _dt(2010), NOW, cid, 500)
        ja = [e.model_dump(mode="json") for e in a]
        jb = [e.model_dump(mode="json") for e in b]
        assert _norm_events(ja) == _norm_events(jb)
        a1 = await tl.get_period_cluster_facts(_ctx(s.corrected), session, _dt(2010), NOW, cid, 1)
        b1 = await tl.get_period_cluster_facts(_ctx(s.baked), session, _dt(2010), NOW, cid, 1)
        assert _norm_events([e.model_dump(mode="json") for e in a1]) == _norm_events(
            [e.model_dump(mode="json") for e in b1]
        )


@pytest.mark.parametrize("limit", [1, 3, 5, 50])
async def test_notable_events_match_baked_record(session: AsyncSession, limit: int) -> None:
    s = await _seed(session)
    a = await tl.get_notable_events(_ctx(s.corrected), session, limit)
    b = await tl.get_notable_events(_ctx(s.baked), session, limit)
    ja = [e.model_dump(mode="json") for e in a.events]
    jb = [e.model_dump(mode="json") for e in b.events]
    assert _norm_events(ja) == _norm_events(jb)


async def test_source_rows_untouched(session: AsyncSession) -> None:
    s = await _seed(session)
    before = {
        f.id: (f.label, f.date_start, f.review_state)
        for f in (await session.execute(select(ExtractedFact))).scalars().all()
    }
    await _timeline(session, s.corrected, "year")
    await tl.get_timeline_period(_ctx(s.corrected), session, _dt(2010), NOW)
    await tl.get_notable_events(_ctx(s.corrected), session, 50)
    session.expire_all()
    after = {
        f.id: (f.label, f.date_start, f.review_state)
        for f in (await session.execute(select(ExtractedFact))).scalars().all()
    }
    assert before == after
    assert not session.new and not session.dirty


# ---------------------------------------------------------------------------
# Python twins against the SQL they mirror


async def test_bucket_start_matches_date_trunc_utc(session: AsyncSession) -> None:
    stamps = [
        datetime(2023, 12, 31, 23, 59, tzinfo=UTC),
        datetime(2024, 1, 1, 0, 0, tzinfo=UTC),
        datetime(2024, 3, 17, 6, 59, tzinfo=UTC),
        datetime(2021, 1, 2, 12, 0, tzinfo=UTC),
        datetime(2019, 12, 31, 3, 0, tzinfo=UTC),
        datetime(2024, 2, 29, 23, 0, tzinfo=UTC),
    ]
    for g in ("year", "month", "week"):
        for ts in stamps:
            sql = (await session.execute(
                text("SELECT date_trunc(:g, CAST(:ts AS timestamptz), 'UTC')"),
                {"g": g, "ts": ts},
            )).scalar_one()
            assert tl._bucket_start(ts, g) == sql.astimezone(UTC), (g, ts)


async def test_label_twins_match_sql(session: AsyncSession) -> None:
    s = await _seed(session)
    labels = [
        "Heart rate: 72 bpm", "  Step\t\tcount :10", "Left knee arthroscopy",
        "", "A:B:C", "Blood  pressure\n systolic: 120", "ÉCHO cardiaque",
    ]
    ids = []
    for label in labels:
        f = ExtractedFact(
            person_record_id=s.other, fact_type="t", label=label, extraction_method="x",
            evidence_anchor_ids=[], created_at=NOW, updated_at=NOW,
        )
        session.add(f)
        await session.flush()
        ids.append(f.id)
    rows = (await session.execute(
        select(ExtractedFact.label, tl._norm_label_expr(), tl._representative_label_expr())
        .where(ExtractedFact.id.in_(ids))
    )).all()
    assert len(rows) == len(labels)
    for label, sql_norm, sql_rep in rows:
        assert tl._py_norm_label(label) == sql_norm, label
        assert tl._py_rep_label(label) == sql_rep, label
    await session.rollback()


async def test_bad_label_twin_matches_sql(session: AsyncSession) -> None:
    for label in ["Encounter 4f1c2d3e4f5a6b7c", "Encounter 4f1c2d3e4f5a6b7c\n", "Encounter visit"]:
        sql = (await session.execute(
            text("SELECT CAST(:l AS text) ~ :p"), {"l": label, "p": tl._BAD_LABEL_PATTERN},
        )).scalar_one()
        assert tl._is_bad_label(label) == sql, label
