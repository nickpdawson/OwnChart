"""`backfill_encounter_dates._backfill_for_source` over synthetic FHIR snapshots.

Regression for ownchart#90: `_date_for_with_fallback` returns
(date, precision, provenance) since Section C Phase 1, the script unpacked
two values and raised on the first fact it reached, and it never stamped
`date_provenance`, so an encounter-derived date would have looked
'explicit'-less to display surfaces.

No Postgres in the test runner: a fake session hands back the anchors and
facts the two `select`s would return and records the statements, commits
and adds.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ownchart.models.evidence_anchor import EvidenceAnchor
from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.source_document import SourceDocument
from ownchart.scripts import backfill_encounter_dates as backfill

ENC_START = "2021-03-04T09:30:00Z"
ENC_DATE = datetime(2021, 3, 4, 9, 30, tzinfo=UTC)


class _Scalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Scalars:
        return _Scalars(self._rows)


class FakeSession:
    """Returns queued results from `execute` in order and records everything."""

    def __init__(self, *results: list[Any]) -> None:
        self._results = [_Result(r) for r in results]
        self.statements: list[Any] = []
        self.commits = 0
        self.added: list[Any] = []

    async def execute(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        return self._results.pop(0)

    async def commit(self) -> None:
        self.commits += 1

    def add(self, obj: Any) -> None:
        self.added.append(obj)


def _snapshot() -> dict[str, list[dict[str, Any]]]:
    """Shape of a stored `fhir_bundle` blob: {resourceType: [resource, ...]}."""
    return {
        "Encounter": [
            {"resourceType": "Encounter", "id": "enc-1", "period": {"start": ENC_START}},
            {"resourceType": "Encounter", "id": "enc-undated"},
        ],
        "Procedure": [
            # The observed EHR shape: no date of its own, parent Encounter dated.
            {
                "resourceType": "Procedure",
                "id": "proc-undated",
                "encounter": {"reference": "Encounter/enc-1"},
            },
            # String-form reference.
            {
                "resourceType": "Procedure",
                "id": "proc-undated-strref",
                "encounter": "Encounter/enc-1",
            },
            # Own date wins over the encounter.
            {
                "resourceType": "Procedure",
                "id": "proc-own-period",
                "performedPeriod": {"start": "2019-07-01T00:00:00Z"},
                "encounter": {"reference": "Encounter/enc-1"},
            },
            # Linked to an Encounter that is missing or undated: stays undated.
            {
                "resourceType": "Procedure",
                "id": "proc-unknown-enc",
                "encounter": {"reference": "Encounter/enc-missing"},
            },
            {
                "resourceType": "Procedure",
                "id": "proc-undated-enc",
                "encounter": {"reference": "Encounter/enc-undated"},
            },
            {"resourceType": "Procedure", "id": "proc-no-enc"},
        ],
        "Observation": [
            {"resourceType": "Observation", "id": "obs-issued", "issued": "2018-02-02T00:00:00Z"},
        ],
        "Condition": [
            # recordedDate is documentation time, not an event date: no date.
            {
                "resourceType": "Condition",
                "id": "cond-recorded-only",
                "recordedDate": "2020-01-01",
            },
        ],
    }


def _write_source(tmp_path: Path, snap: Any) -> SourceDocument:
    path = tmp_path / f"{uuid.uuid4()}.json"
    path.write_text(json.dumps(snap), encoding="utf-8")
    return SourceDocument(id=uuid.uuid4(), source_type="fhir_bundle", storage_uri=str(path))


def _anchor(src: SourceDocument, section_path: str | None) -> EvidenceAnchor:
    return EvidenceAnchor(
        id=uuid.uuid4(),
        source_document_id=src.id,
        anchor_type="fhir_resource",
        section_path=section_path,
    )


def _fact(*anchor_ids: uuid.UUID) -> ExtractedFact:
    return ExtractedFact(
        id=uuid.uuid4(),
        fact_type="procedure",
        label="x",
        date_start=None,
        date_precision=None,
        date_provenance=None,
        evidence_anchor_ids=list(anchor_ids),
    )


def _dates(f: ExtractedFact) -> tuple[Any, Any, Any]:
    return (f.date_start, f.date_precision, f.date_provenance)


def _sql(stmt: Any) -> str:
    return str(stmt)


# ---------------------------------------------------------------------------
# Encounter fallback


async def test_undated_encounter_linked_resource_gets_encounter_proximate(tmp_path: Path) -> None:
    src = _write_source(tmp_path, _snapshot())
    a_obj = _anchor(src, "Procedure/proc-undated")
    a_str = _anchor(src, "Procedure/proc-undated-strref")
    f_obj, f_str = _fact(a_obj.id), _fact(a_str.id)
    db = FakeSession([a_obj, a_str], [f_obj, f_str])

    result = await backfill._backfill_for_source(db, src)  # type: ignore[arg-type]

    assert result == (2, 2)
    for f in (f_obj, f_str):
        assert _dates(f) == (ENC_DATE, "day", "encounter_proximate")
    assert db.commits == 1
    assert db.added == []


async def test_own_date_beats_encounter_and_is_explicit(tmp_path: Path) -> None:
    src = _write_source(tmp_path, _snapshot())
    a = _anchor(src, "Procedure/proc-own-period")
    f = _fact(a.id)
    db = FakeSession([a], [f])

    assert await backfill._backfill_for_source(db, src) == (1, 1)  # type: ignore[arg-type]
    assert _dates(f) == (datetime(2019, 7, 1, tzinfo=UTC), "day", "explicit")


async def test_issued_only_observation_is_issued_approximate(tmp_path: Path) -> None:
    src = _write_source(tmp_path, _snapshot())
    a = _anchor(src, "Observation/obs-issued")
    f = _fact(a.id)
    db = FakeSession([a], [f])

    assert await backfill._backfill_for_source(db, src) == (1, 1)  # type: ignore[arg-type]
    assert _dates(f) == (
        datetime(2018, 2, 2, tzinfo=UTC),
        "day",
        "issued_approximate",
    )


async def test_own_date_resolves_when_bundle_has_no_dated_encounters(tmp_path: Path) -> None:
    snap = _snapshot()
    snap["Encounter"] = [{"resourceType": "Encounter", "id": "enc-undated"}]
    src = _write_source(tmp_path, snap)
    a_own = _anchor(src, "Procedure/proc-own-period")
    a_enc = _anchor(src, "Procedure/proc-undated")
    f_own, f_enc = _fact(a_own.id), _fact(a_enc.id)
    db = FakeSession([a_own, a_enc], [f_own, f_enc])

    assert await backfill._backfill_for_source(db, src) == (2, 1)  # type: ignore[arg-type]
    assert f_own.date_provenance == "explicit"
    assert _dates(f_enc) == (None, None, None)


async def test_result_matches_live_sync_resolver_for_every_resource(tmp_path: Path) -> None:
    """The script must stamp exactly what live sync would for the same resource."""
    from ownchart.routes.connectors import (
        _build_encounter_date_index,
        _date_for_with_fallback,
    )

    snap = _snapshot()
    src = _write_source(tmp_path, snap)
    pairs = []
    for rt, resources in snap.items():
        for res in resources:
            a = _anchor(src, f"{rt}/{res['id']}")
            pairs.append((res, a, _fact(a.id)))
    db = FakeSession([a for _, a, _ in pairs], [f for _, _, f in pairs])

    await backfill._backfill_for_source(db, src)  # type: ignore[arg-type]

    index = _build_encounter_date_index(snap)
    for res, _a, f in pairs:
        want = _date_for_with_fallback(res, index)
        if want[0] is None:
            assert _dates(f) == (None, None, None), res["id"]
        else:
            assert _dates(f) == want, res["id"]


# ---------------------------------------------------------------------------
# Facts the script must leave alone


async def test_unresolvable_facts_are_untouched_and_nothing_commits(tmp_path: Path) -> None:
    src = _write_source(tmp_path, _snapshot())
    a_unknown_enc = _anchor(src, "Procedure/proc-unknown-enc")
    a_undated_enc = _anchor(src, "Procedure/proc-undated-enc")
    a_no_enc = _anchor(src, "Procedure/proc-no-enc")
    a_condition = _anchor(src, "Condition/cond-recorded-only")
    a_missing_res = _anchor(src, "Procedure/not-in-bundle")
    a_no_path = _anchor(src, None)
    anchors = [a_unknown_enc, a_undated_enc, a_no_enc, a_condition, a_missing_res, a_no_path]
    facts = [_fact(a.id) for a in anchors]
    # First anchor id is not one of this source's anchors.
    facts.append(_fact(uuid.uuid4(), a_unknown_enc.id))
    # No anchors at all.
    facts.append(_fact())
    db = FakeSession(anchors, facts)

    assert await backfill._backfill_for_source(db, src) == (len(facts), 0)  # type: ignore[arg-type]
    for f in facts:
        assert _dates(f) == (None, None, None)
    assert db.commits == 0
    assert db.added == []


async def test_mixed_batch_updates_only_resolvable_and_commits_once(tmp_path: Path) -> None:
    src = _write_source(tmp_path, _snapshot())
    a_ok = _anchor(src, "Procedure/proc-undated")
    a_bad = _anchor(src, "Procedure/proc-no-enc")
    f_ok, f_bad = _fact(a_ok.id), _fact(a_bad.id)
    db = FakeSession([a_ok, a_bad], [f_ok, f_bad])

    assert await backfill._backfill_for_source(db, src) == (2, 1)  # type: ignore[arg-type]
    assert f_ok.date_provenance == "encounter_proximate"
    assert _dates(f_bad) == (None, None, None)
    assert db.commits == 1


async def test_fact_query_selects_only_undated_facts_on_these_anchors(tmp_path: Path) -> None:
    """Idempotency lives in the SQL: already-dated facts are never loaded."""
    src = _write_source(tmp_path, _snapshot())
    a = _anchor(src, "Procedure/proc-undated")
    db = FakeSession([a], [])

    assert await backfill._backfill_for_source(db, src) == (0, 0)  # type: ignore[arg-type]
    assert db.commits == 0
    anchor_sql, fact_sql = (_sql(s) for s in db.statements)
    assert "evidence_anchors.source_document_id =" in anchor_sql
    assert "extracted_facts.date_start IS NULL" in fact_sql
    assert "extracted_facts.evidence_anchor_ids &&" in fact_sql


async def test_source_without_anchors_skips_fact_query(tmp_path: Path) -> None:
    src = _write_source(tmp_path, _snapshot())
    db = FakeSession([])

    assert await backfill._backfill_for_source(db, src) == (0, 0)  # type: ignore[arg-type]
    assert len(db.statements) == 1
    assert db.commits == 0


# ---------------------------------------------------------------------------
# Unusable snapshots


@pytest.mark.parametrize(
    "content",
    [None, "{not json", json.dumps(["Encounter"]), json.dumps("x")],
    ids=["missing-file", "bad-json", "json-list", "json-string"],
)
async def test_unusable_snapshot_returns_zero_without_querying(
    tmp_path: Path, content: str | None
) -> None:
    path = tmp_path / "bundle.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    src = SourceDocument(id=uuid.uuid4(), source_type="fhir_bundle", storage_uri=str(path))
    db = FakeSession()

    assert await backfill._backfill_for_source(db, src) == (0, 0)  # type: ignore[arg-type]
    assert db.statements == []
    assert db.commits == 0


async def test_non_list_and_non_dict_entries_in_snapshot_are_ignored(tmp_path: Path) -> None:
    snap: dict[str, Any] = dict(_snapshot())
    snap["meta"] = {"note": "not a resource list"}
    snap["Procedure"] = [*snap["Procedure"], "junk", {"resourceType": "Procedure"}]
    src = _write_source(tmp_path, snap)
    a = _anchor(src, "Procedure/proc-undated")
    f = _fact(a.id)
    db = FakeSession([a], [f])

    assert await backfill._backfill_for_source(db, src) == (1, 1)  # type: ignore[arg-type]
    assert f.date_provenance == "encounter_proximate"
