"""Timeline aggregates follow the patient's corrections (ownchart#24).

Audit 2026-11-10 item 5 residual: the timeline's SQL aggregates read raw
ExtractedFact columns, so a relabelled, re-dated or rejected fact still
showed under its extracted wording, in its extracted year.

The routes keep corrected facts out of SQL (correlated NOT EXISTS) and
fold them back in through `retrieval.effective.apply_assertions`. These
tests drive the real route handlers through TestClient with a fake
session that:

  - answers the corrected-fact loader (extracted_facts JOIN
    user_assertions) with (fact, `correct` assertion) pairs on the
    record id bound into the statement, after checking the statement
    filters both tables by record;
  - answers every other statement from `canned` (empty by default), so
    what comes back is what the correction path produced.

The SQL itself (NOT EXISTS correlation, date_trunc in UTC, label
normalization, ranking and limits) is checked against a real Postgres
in test_timeline_corrections_pg.py.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.user_assertion import UserAssertion
from ownchart.routes import timeline as tl
from ownchart.routes.topics import _cluster_id_for
from ownchart.tests.conftest import authed_client

REC = uuid.uuid4()
OTHER_REC = uuid.uuid4()
USER = uuid.uuid4()


def _dt(y: int, m: int = 1, d: int = 1) -> datetime:
    return datetime(y, m, d, 12, 0, tzinfo=UTC)


def _fact(label: str, when: datetime | None, **over: Any) -> ExtractedFact:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        person_record_id=REC,
        fact_type="procedure",
        label=label,
        display_label=None,
        description=None,
        date_start=when,
        date_end=None,
        confidence=80,
        review_state="extracted",
        significance="major_procedure",
        evidence_anchor_ids=[],
        extraction_method="fhir_r4",
        created_at=_dt(2026, 1, 1),
        updated_at=_dt(2026, 1, 1),
    )
    base.update(over)
    return ExtractedFact(**base)


def _assert(
    fact: ExtractedFact, kind: str, day: int, *, record: uuid.UUID = REC, **over: Any,
) -> UserAssertion:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        user_id=USER,
        person_record_id=record,
        related_fact_id=fact.id,
        assertion_type=kind,
        canonical_label=None,
        canonical_description=None,
        canonical_date_start=None,
        canonical_date_end=None,
        reason=None,
        created_at=datetime(2026, 2, day, tzinfo=UTC),
        updated_at=datetime(2026, 2, day, tzinfo=UTC),
    )
    base.update(over)
    return UserAssertion(**base)


class _Result:
    def __init__(self, rows: list[Any], scalar: Any = None) -> None:
        self._rows = rows
        self._scalar = scalar

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> _Result:
        return self

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalar_one(self) -> Any:
        return 0 if self._scalar is None else self._scalar


def _record_param(params: dict[str, Any]) -> uuid.UUID:
    vals = [v for k, v in params.items() if k.startswith("person_record_id")]
    assert vals, "statement has no person_record_id filter"
    assert len(set(vals)) == 1
    rec = vals[0]
    assert isinstance(rec, uuid.UUID)
    return rec


class FakeDB:
    def __init__(
        self,
        facts: list[ExtractedFact],
        assertions: list[UserAssertion],
        canned: list[tuple[Callable[[str], bool], list[Any]]] | None = None,
    ) -> None:
        self.facts = facts
        self.assertions = assertions
        self.canned = canned or []
        self.sql: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def execute(self, stmt: Any) -> _Result:
        sql = str(stmt)
        params = dict(stmt.compile().params)
        self.sql.append(sql)
        self.params.append(params)
        if "FROM extracted_facts JOIN user_assertions" in sql:
            assert "extracted_facts.person_record_id = :person_record_id" in sql
            assert "user_assertions.person_record_id = :person_record_id" in sql
            rec = _record_param(params)
            facts = {f.id: f for f in self.facts if f.person_record_id == rec}
            return _Result([
                (facts[a.related_fact_id], a)
                for a in self.assertions
                if a.assertion_type == "correct"
                and a.person_record_id == rec
                and a.related_fact_id in facts
            ])
        for match, rows in self.canned:
            if match(sql):
                return _Result(rows)
        return _Result([])


def _client(app: FastAPI, db: FakeDB) -> TestClient:
    from ownchart.core.db import get_session

    async def _session() -> AsyncIterator[FakeDB]:
        yield db

    c = authed_client(app, active_record_id=REC)
    app.dependency_overrides[get_session] = _session
    return c


# ---------------------------------------------------------------------------
# A record with one of each kind of correction


class Scenario:
    def __init__(self) -> None:
        # review_state values are what routes/facts.py leaves behind
        # after the assertions below.
        # Label fix: wrong side.
        self.knee = _fact("Right knee arthroscopy", _dt(2024, 3, 1), review_state="corrected")
        # Date fix across years and months: 2019-06 → 2021-02.
        self.htn = _fact(
            "Essential hypertension", _dt(2019, 6, 1),
            fact_type="condition", significance="major_diagnosis", review_state="corrected",
        )
        # Corrected, then rejected: the later rejection wins.
        self.appy = _fact("Appendectomy", _dt(2022, 8, 1), review_state="rejected")
        # Rejected, then corrected: the later correction brings it back.
        self.revived = _fact(
            "Gallbladder removal", _dt(2016, 5, 1), review_state="corrected",
        )
        # Label fix, then an annotation, then a date-only fix.
        self.cataract = _fact("Cataract extraction", _dt(2023, 5, 1), review_state="corrected")
        # Undated, then dated by the patient.
        self.undated_dated = _fact("Tonsillectomy", None, review_state="corrected")
        # Undated, relabelled only — stays undated.
        self.undated_label = _fact(
            "Fracture", None, fact_type="condition", review_state="corrected",
        )
        # Wearable reading re-dated 2020 → 2021.
        self.hr = _fact(
            "Heart rate: 72 bpm", _dt(2020, 4, 1),
            fact_type="observation", significance=None,
            extraction_method="health_auto_export", review_state="corrected",
        )
        # A fact on this record that only another record's assertion names.
        self.untouched = _fact("Colonoscopy", _dt(2018, 1, 1))
        # A fact on another record that this record's assertion names.
        self.foreign = _fact("Foreign procedure", _dt(2020, 1, 1), person_record_id=OTHER_REC)

        self.assertions = [
            _assert(self.knee, "correct", 1,
                    canonical_label="Left knee arthroscopy", reason="wrong side"),
            _assert(self.htn, "correct", 2, canonical_date_start=_dt(2021, 2, 10)),
            _assert(self.appy, "correct", 3, canonical_label="Appendectomy (open)"),
            _assert(self.appy, "reject", 4, reason="never had this"),
            _assert(self.revived, "reject", 3),
            _assert(self.revived, "correct", 4, canonical_label="Cholecystectomy"),
            _assert(self.cataract, "correct", 4, canonical_label="Cataract surgery, left eye"),
            _assert(self.cataract, "annotate", 5, reason="Dr. note says left"),
            _assert(self.cataract, "correct", 6, canonical_date_start=_dt(2023, 7, 15)),
            _assert(self.cataract, "annotate", 7, reason="follow-up later"),
            _assert(self.undated_dated, "correct", 8, canonical_date_start=_dt(2017, 9, 9)),
            _assert(self.undated_label, "correct", 9, canonical_label="Left wrist fracture"),
            _assert(self.hr, "correct", 10, canonical_date_start=_dt(2021, 4, 1)),
            _assert(self.untouched, "correct", 11, record=OTHER_REC,
                    canonical_label="LEAKED LABEL", canonical_date_start=_dt(2010, 1, 1)),
            _assert(self.foreign, "correct", 12,
                    canonical_label="Foreign relabel", canonical_date_start=_dt(2024, 1, 1)),
        ]
        self.facts = [
            self.knee, self.htn, self.appy, self.revived, self.cataract, self.undated_dated,
            self.undated_label, self.hr, self.untouched, self.foreign,
        ]

    def db(self, canned: list[tuple[Callable[[str], bool], list[Any]]] | None = None) -> FakeDB:
        return FakeDB(self.facts, self.assertions, canned)


def _buckets(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {b["start"][:10]: b for b in body["buckets"]}


@pytest.fixture
def scenario() -> Scenario:
    return Scenario()


# ---------------------------------------------------------------------------
# GET /api/timeline


def test_label_correction_reaches_year_narrative(app_fixture: FastAPI, scenario: Scenario) -> None:
    body = _client(app_fixture, scenario.db()).get("/api/timeline?grain=year").json()
    b2024 = _buckets(body)["2024-01-01"]
    ev = b2024["narrative"]["top_events"][0]
    assert ev["label"] == "Left knee arthroscopy"
    assert ev["display_label"] == "Left knee arthroscopy"
    assert ev["original_label"] == "Right knee arthroscopy"
    assert "Left knee arthroscopy" in b2024["narrative"]["summary"]
    assert "Right knee" not in b2024["narrative"]["summary"]
    assert b2024["clinical"]["by_type"] == {"procedure": 1}


def test_date_correction_moves_fact_across_years(app_fixture: FastAPI, scenario: Scenario) -> None:
    body = _client(app_fixture, scenario.db()).get("/api/timeline?grain=year").json()
    buckets = _buckets(body)
    assert "2019-01-01" not in buckets
    assert buckets["2021-01-01"]["clinical"]["by_type"].get("condition") == 1
    labels = [e["label"] for e in buckets["2021-01-01"]["narrative"]["top_events"]]
    assert "Essential hypertension" in labels


def test_date_correction_moves_fact_across_months(app_fixture: FastAPI, scenario: Scenario) -> None:
    c = _client(app_fixture, scenario.db())
    body = c.get(
        "/api/timeline?grain=month&from=2019-01-01T00:00:00Z&to=2021-12-31T00:00:00Z",
    ).json()
    buckets = _buckets(body)
    assert "2019-06-01" not in buckets
    assert buckets["2021-02-01"]["clinical"]["by_type"] == {"condition": 1}


def test_rejected_fact_left_out_of_every_lane(app_fixture: FastAPI, scenario: Scenario) -> None:
    resp = _client(app_fixture, scenario.db()).get("/api/timeline?grain=year")
    assert "2022-01-01" not in _buckets(resp.json())
    assert "Appendectomy" not in resp.text


def test_correction_after_rejection_brings_fact_back(
    app_fixture: FastAPI, scenario: Scenario,
) -> None:
    body = _client(app_fixture, scenario.db()).get("/api/timeline?grain=year").json()
    b2016 = _buckets(body)["2016-01-01"]
    assert b2016["clinical"]["by_type"] == {"procedure": 1}
    assert b2016["narrative"]["top_events"][0]["label"] == "Cholecystectomy"


def test_annotation_after_correction_keeps_label_and_date(
    app_fixture: FastAPI, scenario: Scenario,
) -> None:
    body = _client(app_fixture, scenario.db()).get("/api/timeline?grain=month").json()
    buckets = _buckets(body)
    assert "2023-05-01" not in buckets
    ev = buckets["2023-07-01"]["narrative"]["top_events"][0]
    assert ev["label"] == "Cataract surgery, left eye"
    assert ev["original_label"] == "Cataract extraction"


def test_undated_group_follows_corrections(app_fixture: FastAPI, scenario: Scenario) -> None:
    body = _client(app_fixture, scenario.db()).get("/api/timeline?grain=year").json()
    undated = body["undated_history"]
    assert undated["total"] == 1
    (item,) = undated["items"]
    assert item["label"] == "Left wrist fracture"
    assert item["original_label"] == "Fracture"
    # The fact the patient dated left the group and landed in its year.
    assert _buckets(body)["2017-01-01"]["clinical"]["by_type"] == {"procedure": 1}


def test_wearable_lane_buckets_by_corrected_date(app_fixture: FastAPI, scenario: Scenario) -> None:
    buckets = _buckets(_client(app_fixture, scenario.db()).get("/api/timeline").json())
    assert "2020-01-01" not in buckets
    assert buckets["2021-01-01"]["wearable"] == {"fact_count": 1, "by_metric": {"Heart rate": 1}}


def test_default_window_starts_at_earliest_effective_date(
    app_fixture: FastAPI, scenario: Scenario,
) -> None:
    body = _client(app_fixture, scenario.db()).get("/api/timeline").json()
    # 2016-05-01 is the fact the patient rejected and then corrected
    # back; the other record's 2010 "correction" must not pull the
    # window back, and the rejected 2022 fact plays no part.
    assert body["range_start"].startswith("2016-05-01")


def test_other_records_assertions_do_not_leak(app_fixture: FastAPI, scenario: Scenario) -> None:
    db = scenario.db()
    resp = _client(app_fixture, db).get("/api/timeline?grain=year")
    assert "LEAKED LABEL" not in resp.text
    assert "Foreign" not in resp.text
    assert "2010-01-01" not in _buckets(resp.json())
    # The SQL path's exclusion is correlated to the fact's own record,
    # so another record's assertion cannot pull a fact out of SQL.
    not_exists = [s for s in db.sql if "NOT (EXISTS" in s]
    assert not_exists
    for s in not_exists:
        assert "user_assertions.person_record_id = extracted_facts.person_record_id" in s


def test_corrected_facts_are_kept_out_of_sql_aggregates(
    app_fixture: FastAPI, scenario: Scenario,
) -> None:
    db = scenario.db()
    _client(app_fixture, db).get("/api/timeline?grain=year")
    fact_queries = [
        s for s in db.sql
        if "FROM extracted_facts" in s and "JOIN user_assertions" not in s
    ]
    assert len(fact_queries) >= 7
    for s in fact_queries:
        assert "NOT (EXISTS" in s, s[:200]
        # No per-fact bind parameters.
        assert "extracted_facts.id NOT IN" not in s


def test_corrected_fact_adds_to_sql_counts_without_double_counting(
    app_fixture: FastAPI, scenario: Scenario,
) -> None:
    def clinical_lane(sql: str) -> bool:
        return (
            "GROUP BY bucket, extracted_facts.fact_type" in sql
            and "extracted_facts.extraction_method NOT IN" in sql
        )

    sql_row = type("Row", (), {
        "bucket": datetime(2024, 1, 1, tzinfo=UTC), "fact_type": "procedure", "n": 4,
    })()
    db = scenario.db(canned=[(clinical_lane, [sql_row])])
    body = _client(app_fixture, db).get("/api/timeline?grain=year").json()
    b2024 = _buckets(body)["2024-01-01"]
    assert b2024["clinical"]["by_type"]["procedure"] == 5
    assert b2024["clinical"]["event_count"] == 5


def test_no_assertions_leaves_sql_unfiltered(app_fixture: FastAPI) -> None:
    db = FakeDB([_fact("Anything", _dt(2024))], [])
    assert _client(app_fixture, db).get("/api/timeline").status_code == 200
    assert not any("NOT (EXISTS" in s for s in db.sql)


# ---------------------------------------------------------------------------
# GET /api/timeline/period and /period/cluster/facts


def test_period_cluster_uses_corrected_label(app_fixture: FastAPI, scenario: Scenario) -> None:
    c = _client(app_fixture, scenario.db())
    body = c.get(
        "/api/timeline/period?start=2024-01-01T00:00:00Z&end=2024-12-31T23:59:59Z",
    ).json()
    (cluster,) = body["clinical_clusters"]
    assert cluster["label"] == "Left knee arthroscopy"
    assert cluster["fact_count"] == 1
    assert cluster["cluster_id"] == _cluster_id_for("procedure", "left knee arthroscopy")


def test_period_follows_corrected_dates_and_rejections(
    app_fixture: FastAPI, scenario: Scenario,
) -> None:
    c = _client(app_fixture, scenario.db())

    def clusters(start: str, end: str) -> list[dict[str, Any]]:
        url = f"/api/timeline/period?start={start}T00:00:00Z&end={end}T23:59:59Z"
        out: list[dict[str, Any]] = c.get(url).json()["clinical_clusters"]
        return out

    assert clusters("2019-01-01", "2019-12-31") == []
    assert [x["label"] for x in clusters("2021-01-01", "2021-12-31")] == ["Essential hypertension"]
    assert clusters("2022-01-01", "2022-12-31") == []


def test_period_wearable_summary_follows_corrected_date(
    app_fixture: FastAPI, scenario: Scenario,
) -> None:
    c = _client(app_fixture, scenario.db())
    url = "/api/timeline/period?start={y}-01-01T00:00:00Z&end={y}-12-31T23:59:59Z"
    assert c.get(url.format(y=2020)).json()["wearable_summary"]["fact_count"] == 0
    assert c.get(url.format(y=2021)).json()["wearable_summary"] == {
        "fact_count": 1, "by_metric": {"Heart rate": 1},
    }


def test_cluster_facts_show_effective_and_original_values(
    app_fixture: FastAPI, scenario: Scenario,
) -> None:
    c = _client(app_fixture, scenario.db())
    cid = _cluster_id_for("procedure", "cataract surgery, left eye")
    resp = c.get(
        "/api/timeline/period/cluster/facts"
        f"?start=2023-01-01T00:00:00Z&end=2023-12-31T23:59:59Z&cluster_id={cid}",
    )
    (ev,) = resp.json()
    assert ev["id"] == str(scenario.cataract.id)
    assert ev["label"] == "Cataract surgery, left eye"
    assert ev["date_start"].startswith("2023-07-15")
    assert ev["original_label"] == "Cataract extraction"
    assert ev["original_date_start"].startswith("2023-05-01")
    # The extracted cluster no longer exists.
    old = _cluster_id_for("procedure", "cataract extraction")
    resp_old = c.get(
        "/api/timeline/period/cluster/facts"
        f"?start=2023-01-01T00:00:00Z&end=2023-12-31T23:59:59Z&cluster_id={old}",
    )
    assert resp_old.status_code == 404


def test_cluster_facts_hide_rejected_fact(app_fixture: FastAPI, scenario: Scenario) -> None:
    c = _client(app_fixture, scenario.db())
    cid = _cluster_id_for("procedure", "appendectomy")
    resp = c.get(
        "/api/timeline/period/cluster/facts"
        f"?start=2022-01-01T00:00:00Z&end=2022-12-31T23:59:59Z&cluster_id={cid}",
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# GET /api/timeline/notable-events


def test_notable_events_use_effective_values(app_fixture: FastAPI, scenario: Scenario) -> None:
    resp = _client(app_fixture, scenario.db()).get("/api/timeline/notable-events?limit=20")
    events = {e["id"]: e for e in resp.json()["events"]}
    assert str(scenario.appy.id) not in events
    assert "LEAKED LABEL" not in resp.text and "Foreign" not in resp.text
    knee = events[str(scenario.knee.id)]
    assert knee["label"] == "Left knee arthroscopy"
    assert knee["original_label"] == "Right knee arthroscopy"
    assert knee["original_date_start"] is None
    htn = events[str(scenario.htn.id)]
    assert htn["date_start"].startswith("2021-02-10")
    assert htn["original_date_start"].startswith("2019-06-01")
    assert htn["original_label"] is None


def test_notable_events_rank_by_effective_date(app_fixture: FastAPI, scenario: Scenario) -> None:
    resp = _client(app_fixture, scenario.db()).get("/api/timeline/notable-events?limit=20")
    procedures = [e["label"] for e in resp.json()["events"] if e["fact_type"] == "procedure"]
    # Same significance rank, so newest effective date first.
    assert procedures[:3] == [
        "Left knee arthroscopy", "Cataract surgery, left eye", "Tonsillectomy",
    ]


def test_notable_events_limit_applies_after_merge(app_fixture: FastAPI, scenario: Scenario) -> None:
    resp = _client(app_fixture, scenario.db()).get("/api/timeline/notable-events?limit=1")
    assert [e["label"] for e in resp.json()["events"]] == ["Left knee arthroscopy"]


# ---------------------------------------------------------------------------
# Python twins of the SQL expressions


@pytest.mark.parametrize(
    ("grain", "expected"),
    [
        ("year", datetime(2024, 1, 1, tzinfo=UTC)),
        ("month", datetime(2024, 3, 1, tzinfo=UTC)),
        ("week", datetime(2024, 3, 11, tzinfo=UTC)),  # Monday
    ],
)
def test_bucket_start_matches_date_trunc(grain: tl.Grain, expected: datetime) -> None:
    assert tl._bucket_start(datetime(2024, 3, 14, 18, 30, tzinfo=UTC), grain) == expected


def test_bucket_start_converts_to_utc() -> None:
    from datetime import timedelta, timezone

    mst = timezone(timedelta(hours=-7))
    # 2023-12-31 20:00 MST is 2024-01-01 03:00 UTC.
    assert tl._bucket_start(datetime(2023, 12, 31, 20, 0, tzinfo=mst), "year") == datetime(
        2024, 1, 1, tzinfo=UTC,
    )


@pytest.mark.parametrize(
    ("label", "norm", "rep"),
    [
        ("Heart rate: 72 bpm", "heart rate", "Heart rate"),
        ("  Step   count:10", "step count", "Step count"),
        ("Left knee arthroscopy", "left knee arthroscopy", "Left knee arthroscopy"),
        ("", "", ""),
    ],
)
def test_label_twins_match_sql_normalization(label: str, norm: str, rep: str) -> None:
    assert tl._py_norm_label(label) == norm
    assert tl._py_rep_label(label) == rep


def test_bad_label_screen_applies_to_corrected_labels() -> None:
    assert tl._is_bad_label("Encounter 4f1c2d3e4f5a6b7c")
    assert not tl._is_bad_label("Left knee arthroscopy")
