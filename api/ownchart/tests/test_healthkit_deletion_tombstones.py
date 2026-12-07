"""HealthKit deletion tombstones (ownchart#50), without a database.

The behaviour against real rows (record isolation, role gates, non-HealthKit
facts out of reach, idempotency, /sync replay, audit rows, and the read
paths that must drop a tombstoned fact) runs on live Postgres in
test_cross_record_authz_pg.py, section 8. This file pins the parts that
need no database: the route's auth, the request bounds, the wire shape iOS
decodes, the SQL the route sends, and the audit row it writes.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from ownchart.canonical import episode_intelligence as planner
from ownchart.core.auth_context import get_auth_context
from ownchart.models.audit_event import AuditEvent
from ownchart.retrieval import wearable_summary
from ownchart.routes import healthkit_sync as hk

REC = uuid.uuid4()
USER = uuid.uuid4()
HR = "HKQuantityTypeIdentifierRestingHeartRate"
PG: Any = cast(Any, postgresql).dialect()


class _FakeDB:
    """Records what the route sends; returns ``ids`` from the UPDATE."""

    def __init__(self, ids: list[uuid.UUID] | None = None) -> None:
        self.ids = ids or []
        self.executed: list[Any] = []
        self.added: list[Any] = []
        self.commits = 0

    async def execute(self, stmt: Any) -> Any:
        self.executed.append(stmt)
        ids = self.ids
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(ids)))

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


def _DB(ids: list[uuid.UUID] | None = None) -> Any:  # noqa: N802
    return _FakeDB(ids)


def _ctx() -> Any:
    return SimpleNamespace(user=SimpleNamespace(id=USER), active_record_id=REC)


@pytest.fixture(autouse=True)
def _full_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hk, "get_settings", lambda: SimpleNamespace(demo_mode=False))


def _sql(identifier: str, keys: list[str] | None = None) -> str:
    stmt = hk.tombstone_statement(
        person_record_id=REC, identifier=identifier,
        client_sample_keys=keys or ["k1"], tombstone={"reason": "healthkit_deletion"},
    )
    return str(stmt.compile(dialect=PG))


# ---------------------------------------------------------------------------
# Auth


def _deletions_route() -> APIRoute:
    from ownchart.main import app
    from ownchart.tests.test_cross_record_authz_pg import _api_routes

    for path, r in _api_routes(list(app.routes)):
        if path == "/api/healthkit/sync/deletions":
            return r
    raise AssertionError("deletions route not mounted")


def _calls(dependant: Any) -> list[Any]:
    out = [dependant.call]
    for sub in dependant.dependencies:
        out += _calls(sub)
    return out


def test_route_resolves_the_active_record_and_needs_caregiver() -> None:
    from ownchart.tests.test_cross_record_authz_pg import route_inventory

    route = _deletions_route()
    assert get_auth_context in _calls(route.dependant)
    info = [r for r in route_inventory()
            if r.path == "/api/healthkit/sync/deletions" and r.method == "POST"]
    assert len(info) == 1 and info[0].record_scoped and info[0].min_role == "caregiver"


def test_route_takes_the_same_auth_as_sync() -> None:
    sync = inspect.signature(hk.sync_healthkit).parameters["ctx"].default
    dele = inspect.signature(hk.post_deletions).parameters["ctx"].default
    assert sync.dependency.__qualname__ == dele.dependency.__qualname__


# ---------------------------------------------------------------------------
# Wire shape


def test_response_decodes_as_the_ios_sync_receipt() -> None:
    # iOS decodes /sync/deletions with HealthKitSyncReceipt, which requires
    # `accepted` and `deduplicated` (OwnChartClient.postHealthKitDeletions).
    body = hk.DeletionsResponse(tombstoned=2, accepted=2, deduplicated=1).model_dump()
    assert body == {"tombstoned": 2, "accepted": 2, "deduplicated": 1}


def test_request_matches_the_ios_payload() -> None:
    req = hk.DeletionsRequest.model_validate(
        {"identifier": HR, "client_sample_keys": ["0a1b2c3d-aaaa-bbbb-cccc-111122223333"]}
    )
    assert req.client_sample_keys == ["0a1b2c3d-aaaa-bbbb-cccc-111122223333"]


def test_overlong_key_is_a_validation_error() -> None:
    with pytest.raises(ValidationError):
        hk.DeletionsRequest(identifier=HR, client_sample_keys=["x" * 129])


# ---------------------------------------------------------------------------
# Request bounds


async def _status(coro: Any) -> int:
    try:
        await coro
    except HTTPException as e:
        return e.status_code
    return 200


async def test_demo_mode_refuses_before_touching_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hk, "get_settings", lambda: SimpleNamespace(demo_mode=True))
    db = _DB()
    body = hk.DeletionsRequest(identifier=HR, client_sample_keys=["k"])
    assert await _status(hk.post_deletions(body, _ctx(), db)) == 403
    assert db.executed == [] and db.commits == 0


async def test_oversized_batch_is_413_and_unknown_identifier_is_400() -> None:
    db = _DB()
    big = hk.DeletionsRequest(identifier=HR,
                              client_sample_keys=[f"k{i}" for i in range(hk.BATCH_CAP + 1)])
    assert await _status(hk.post_deletions(big, _ctx(), db)) == 413
    odd = hk.DeletionsRequest(identifier="HKNotAType", client_sample_keys=["k"])
    assert await _status(hk.post_deletions(odd, _ctx(), db)) == 400
    assert db.executed == []


async def test_full_batch_at_the_cap_is_accepted() -> None:
    db = _DB()
    body = hk.DeletionsRequest(identifier=HR,
                               client_sample_keys=[f"k{i}" for i in range(hk.BATCH_CAP)])
    out = await hk.post_deletions(body, _ctx(), db)
    assert out.deduplicated == hk.BATCH_CAP and len(db.executed) == 1


async def test_empty_or_blank_batch_does_no_work() -> None:
    db = _DB()
    for keys in ([], ["", "  "]):
        out = await hk.post_deletions(
            hk.DeletionsRequest(identifier=HR, client_sample_keys=keys), _ctx(), db)
        assert (out.tombstoned, out.accepted, out.deduplicated) == (0, 0, 0)
    assert db.executed == [] and db.commits == 0


def test_keys_are_stripped_and_deduplicated_in_order() -> None:
    assert hk._unique_keys(["b", " a ", "b", "", "a", "c"]) == ["b", "a", "c"]


async def test_legacy_identifier_alias_is_normalized() -> None:
    from ownchart.ingest.healthkit import LEGACY_IDENTIFIER_ALIASES

    legacy, canonical = next(iter(LEGACY_IDENTIFIER_ALIASES.items()))
    db = _DB()
    await hk.post_deletions(
        hk.DeletionsRequest(identifier=legacy, client_sample_keys=["k"]), _ctx(), db)
    params = db.executed[0].compile(dialect=PG).params
    assert params["coded_concepts_1"] == {"hkquantitytype": [canonical]}


# ---------------------------------------------------------------------------
# The UPDATE


def test_update_is_scoped_to_the_record_and_healthkit_raw_samples() -> None:
    sql = _sql(HR)
    assert sql.startswith("UPDATE extracted_facts SET")
    for clause in (
        "extracted_facts.person_record_id = ",
        "extracted_facts.client_sample_key IN",
        "extracted_facts.date_precision IS NULL",
        "raw_metadata ? ",
        "evidence_anchors.id = ANY (extracted_facts.evidence_anchor_ids)",
        "evidence_anchors.anchor_type = ",
        "evidence_anchors.person_record_id = ",
        "source_documents.source_type = ",
        "source_documents.person_record_id = ",
        "extracted_facts.coded_concepts @> ",
        "RETURNING extracted_facts.id",
    ):
        assert clause in sql, clause


def test_update_binds_the_right_anchor_type_and_identifier() -> None:
    def params(identifier: str) -> dict[str, Any]:
        stmt = hk.tombstone_statement(
            person_record_id=REC, identifier=identifier, client_sample_keys=["k"],
            tombstone={"reason": "healthkit_deletion"},
        )
        return dict(stmt.compile(dialect=PG).params)

    raw = params(HR)
    assert raw["anchor_type_1"] == "healthkit_sample"
    assert raw["source_type_1"] == "native_healthkit"
    assert raw["coded_concepts_1"] == {"hkquantitytype": [HR]}
    assert raw["review_state"] == "rejected"
    assert {raw["person_record_id_1"], raw["person_record_id_2"],
            raw["person_record_id_3"]} == {REC}

    workout = params("HKWorkoutType")
    # The workout anchor, or (workouts synced before 2026-05-18) the
    # generic anchor naming HKWorkoutType.
    assert (workout["anchor_type_1"], workout["anchor_type_2"]) == (
        "healthkit_workout", "healthkit_sample")
    assert workout["coded_concepts_1"] == {"hkquantitytype": ["HKWorkoutType"]}
    assert " OR " in _sql("HKWorkoutType") and " OR " not in _sql(HR)


def test_merge_keeps_existing_metadata_objects_only() -> None:
    # /sync writes None as JSON null; `null || {...}` would build an array.
    sql = _sql(HR)
    assert "CASE WHEN (jsonb_typeof(extracted_facts.raw_metadata) = " in sql
    assert "END || jsonb_build_object(" in sql
    # The stamp keeps the state the fact had before the tombstone.
    assert "jsonb_build_object(%(jsonb_build_object_2)s, extracted_facts.review_state)" in sql


async def test_tombstones_write_one_phi_free_audit_row() -> None:
    ids = [uuid.uuid4(), uuid.uuid4()]
    db = _DB(ids=ids)
    body = hk.DeletionsRequest(identifier=HR, client_sample_keys=["k1", "k2", "k2", "k3"])
    out = await hk.post_deletions(body, _ctx(), db)
    assert (out.tombstoned, out.accepted, out.deduplicated) == (2, 2, 1)
    assert db.commits == 1
    [audit] = db.added
    assert isinstance(audit, AuditEvent)
    assert audit.person_record_id == REC and audit.user_id == USER
    assert audit.event_type == "healthkit_samples_tombstoned"
    assert audit.subject_id == HR
    assert audit.detail == {"identifier": HR, "tombstoned": 2, "requested": 3}


async def test_no_match_writes_no_audit_row() -> None:
    db = _DB(ids=[])
    out = await hk.post_deletions(
        hk.DeletionsRequest(identifier=HR, client_sample_keys=["k1"]), _ctx(), db)
    assert (out.tombstoned, out.deduplicated) == (0, 1)
    assert db.added == [] and db.commits == 1


async def test_tombstone_stamp_names_reason_identifier_and_actor() -> None:
    db = _DB()
    await hk.post_deletions(
        hk.DeletionsRequest(identifier=HR, client_sample_keys=["k"]), _ctx(), db)
    params = db.executed[0].compile(dialect=PG).params
    stamps = [v for v in params.values() if isinstance(v, dict) and "reason" in v]
    assert len(stamps) == 1
    stamp = stamps[0]
    # previous_review_state is added in SQL from the row itself.
    assert set(stamp) == {"reason", "at", "identifier", "by_user_id"}
    assert stamp["reason"] == "healthkit_deletion"
    assert stamp["identifier"] == HR and stamp["by_user_id"] == str(USER)


# ---------------------------------------------------------------------------
# Readers that had no review_state filter before #50


def test_readers_without_a_state_filter_now_drop_rejected_facts() -> None:
    from ownchart.llm import episode_intelligence as ei_llm
    from ownchart.llm import sensemaking

    for fn in (wearable_summary.summarize_wearable_window, planner._facts_in_window,
               ei_llm._window_unshown_count, sensemaking.summarize_source):
        assert '.where(ExtractedFact.review_state != "rejected")' in inspect.getsource(fn), fn
    # Excerpts from anchors cited only by rejected facts stay out too.
    src = inspect.getsource(sensemaking.summarize_source)
    assert "EvidenceAnchor.id.in_(excerpt_anchor_ids)" in src
