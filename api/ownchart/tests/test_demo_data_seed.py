"""Demo seed over the real synthetic bundle, and startup step isolation.

Regression for ownchart#89: `_date_for_with_fallback` returns
(date, precision, provenance) since Section C Phase 1, the demo seed
unpacked two values, and a fresh demo DB came up empty. The seed must
also stamp `person_record_id` (NOT NULL since migration 0031) and
handle Conditions the way the live connector sync does.

No Postgres in the test runner: a fake session records what the seed
adds, and the lifespan tests swap `SessionLocal` for a fake factory.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ownchart.core import demo_data_seed
from ownchart.core.demo_data_seed import _extract_facts_from_bundle
from ownchart.ingest import storage
from ownchart.models.evidence_anchor import EvidenceAnchor
from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.source_document import SourceDocument
from ownchart.routes.connectors import (
    _FHIR_TO_CLAIM,
    _build_encounter_date_index,
    _date_for_with_fallback,
)

BUNDLE_PATH = Path(__file__).resolve().parents[3] / "infra" / "demo_data" / "sample_patient.json"

Resource = dict[str, Any]


class FakeSession:
    """Records `add`; `flush` assigns ids the way the DB default would."""

    def __init__(self, execute_results: Iterable[_Result] = ()) -> None:
        self.added: list[Any] = []
        self.commits = 0
        self.closed = False
        self._execute_results = list(execute_results)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, _stmt: object) -> _Result:
        return self._execute_results.pop(0)

    def of(self, cls: type[Any]) -> list[Any]:
        return [o for o in self.added if isinstance(o, cls)]


class _Result:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value

    def scalar_one(self) -> object:
        return self._value


def _load_bundle() -> Resource:
    data: Resource = json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))
    return data


def _src(record_id: uuid.UUID) -> SourceDocument:
    return SourceDocument(id=uuid.uuid4(), person_record_id=record_id, source_type="fhir_bundle")


def _resources(bundle: Resource) -> list[Resource]:
    return [e["resource"] for e in bundle["entry"]]


def _expected_fact_resources(bundle: Resource) -> list[Resource]:
    return [r for r in _resources(bundle) if r["resourceType"] in _FHIR_TO_CLAIM]


# ---------------------------------------------------------------------------
# _extract_facts_from_bundle over the real bundle


async def test_real_bundle_extracts_every_clinical_resource() -> None:
    bundle = _load_bundle()
    record_id = uuid.uuid4()
    db = FakeSession()

    count = await _extract_facts_from_bundle(cast(AsyncSession, db), _src(record_id), bundle)

    expected = _expected_fact_resources(bundle)
    facts = db.of(ExtractedFact)
    anchors = db.of(EvidenceAnchor)
    assert count == len(expected) == len(facts) == len(anchors)
    # 35 Observation + 14 Immunization + 12 Encounter + 2 Condition
    # + 2 MedicationRequest + 2 DiagnosticReport + 1 AllergyIntolerance.
    # Patient / Organization / Practitioner produce no fact.
    assert count == 68

    by_type = Counter(a.section_path.split("/")[0] for a in anchors)
    assert by_type["Immunization"] == 14
    assert by_type["Observation"] == 35
    assert by_type["Encounter"] == 12
    assert "Patient" not in by_type

    imm_anchor_ids = {a.id for a in anchors if a.section_path.startswith("Immunization/")}
    imm_facts = [f for f in facts if f.evidence_anchor_ids[0] in imm_anchor_ids]
    assert len(imm_facts) == 14
    assert all(f.fact_type == "procedure" for f in imm_facts)
    assert all(f.date_start is not None for f in imm_facts)
    assert all(f.date_provenance == "explicit" for f in imm_facts)


async def test_real_bundle_stamps_record_and_provenance_like_live_sync() -> None:
    bundle = _load_bundle()
    record_id = uuid.uuid4()
    db = FakeSession()

    await _extract_facts_from_bundle(cast(AsyncSession, db), _src(record_id), bundle)

    snap: dict[str, list[Resource]] = {}
    for res in _resources(bundle):
        snap.setdefault(res["resourceType"], []).append(res)
    encounter_dates = _build_encounter_date_index(snap)
    by_path = {f"{r['resourceType']}/{r['id']}": r for r in _resources(bundle)}

    anchors = {a.id: a for a in db.of(EvidenceAnchor)}
    for fact in db.of(ExtractedFact):
        anchor = anchors[fact.evidence_anchor_ids[0]]
        assert fact.person_record_id == record_id
        assert anchor.person_record_id == record_id
        res = by_path[anchor.section_path]
        want = _date_for_with_fallback(res, encounter_dates)
        assert (fact.date_start, fact.date_precision, fact.date_provenance) == want

    provs = Counter(f.date_provenance for f in db.of(ExtractedFact))
    # The one AllergyIntolerance has no date and no encounter link.
    assert provs == {"explicit": 67, None: 1}


async def test_encounter_fallback_and_condition_lifecycle_match_live_sync() -> None:
    """The real bundle has no undated resources or non-active Conditions,
    so add synthetic ones that hit each branch of the live sync loop."""
    bundle = _load_bundle()
    encounter = next(r for r in _resources(bundle) if r["resourceType"] == "Encounter")
    enc_start = encounter["period"]["start"]
    extra = [
        {  # no own date, linked encounter -> encounter_proximate
            "resourceType": "Procedure",
            "id": "test-undated-proc",
            "code": {"text": "Synthetic undated procedure"},
            "encounter": {"reference": f"Encounter/{encounter['id']}"},
        },
        {  # only `issued` -> issued_approximate
            "resourceType": "Observation",
            "id": "test-issued-obs",
            "code": {"text": "Synthetic issued-only observation"},
            "issued": "2021-03-04T10:00:00Z",
        },
        {  # refuted -> dropped, no anchor
            "resourceType": "Condition",
            "id": "test-refuted",
            "code": {"text": "Synthetic refuted condition"},
            "verificationStatus": {"coding": [{"code": "refuted"}]},
            "onsetDateTime": "2020-01-01",
        },
        {  # resolved -> historical_status
            "resourceType": "Condition",
            "id": "test-resolved",
            "code": {"text": "Synthetic resolved condition"},
            "clinicalStatus": {"coding": [{"code": "resolved"}]},
            "onsetDateTime": "2019-05-01",
        },
    ]
    bundle = copy.deepcopy(bundle)
    bundle["entry"].extend({"resource": r} for r in extra)
    db = FakeSession()

    count = await _extract_facts_from_bundle(cast(AsyncSession, db), _src(uuid.uuid4()), bundle)

    assert count == 68 + 3  # refuted Condition is skipped
    anchors = {a.id: a.section_path for a in db.of(EvidenceAnchor)}
    assert "Condition/test-refuted" not in anchors.values()
    facts = {anchors[f.evidence_anchor_ids[0]]: f for f in db.of(ExtractedFact)}

    proc = facts["Procedure/test-undated-proc"]
    assert proc.date_provenance == "encounter_proximate"
    assert proc.date_start is not None
    assert proc.date_start.date().isoformat() == enc_start[:10]

    assert facts["Observation/test-issued-obs"].date_provenance == "issued_approximate"
    assert facts["Condition/test-resolved"].historical_status == "resolved"
    real_conditions = [
        f for p, f in facts.items() if p.startswith("Condition/") and "test-" not in p
    ]
    assert real_conditions and all(f.historical_status is None for f in real_conditions)


async def test_empty_bundle_creates_nothing() -> None:
    db = FakeSession()
    count = await _extract_facts_from_bundle(
        cast(AsyncSession, db), _src(uuid.uuid4()), {"entry": []}
    )
    assert count == 0
    assert db.added == []


# ---------------------------------------------------------------------------
# seed_demo_data_if_needed on a fresh DB


async def test_fresh_db_seed_stamps_demo_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    bundle_file = tmp_path / "sample_patient.json"
    bundle_file.write_bytes(BUNDLE_PATH.read_bytes())
    monkeypatch.setenv("OWNCHART_DEMO_BUNDLE_PATH", str(bundle_file))
    monkeypatch.setattr(
        demo_data_seed,
        "get_settings",
        lambda: SimpleNamespace(demo_mode=True, demo_user_email="demo@ownchart.me"),
    )

    async def _write_blob(_stream: object, suffix: str) -> SimpleNamespace:
        return SimpleNamespace(
            storage_uri=str(bundle_file), sha256="0" * 64, already_existed=False, size_bytes=1,
        )

    monkeypatch.setattr(storage, "write_blob", _write_blob)

    record_id = uuid.uuid4()
    ensured: list[object] = []

    async def _ensure(_db: object, user: object) -> uuid.UUID:
        ensured.append(user)
        return record_id

    monkeypatch.setattr(demo_data_seed, "_ensure_demo_record", _ensure)

    demo_user = SimpleNamespace(id=uuid.uuid4())
    db = FakeSession(execute_results=[_Result(demo_user), _Result(0)])

    assert await demo_data_seed.seed_demo_data_if_needed(cast(AsyncSession, db)) == 1

    assert ensured == [demo_user]
    assert db.commits == 1
    [src] = db.of(SourceDocument)
    assert src.person_record_id == record_id
    assert src.owner_user_id == demo_user.id
    assert len(db.of(ExtractedFact)) == 68
    assert all(o.person_record_id == record_id for o in db.of(EvidenceAnchor))
    assert all(o.person_record_id == record_id for o in db.of(ExtractedFact))


async def test_seed_skips_when_demo_user_already_has_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        demo_data_seed,
        "get_settings",
        lambda: SimpleNamespace(demo_mode=True, demo_user_email="demo@ownchart.me"),
    )
    db = FakeSession(execute_results=[_Result(SimpleNamespace(id=uuid.uuid4())), _Result(3)])
    assert await demo_data_seed.seed_demo_data_if_needed(cast(AsyncSession, db)) == 0
    assert db.added == [] and db.commits == 0


# ---------------------------------------------------------------------------
# Startup step isolation (main.run_startup_steps)


class _SessionFactory:
    def __init__(self) -> None:
        self.sessions: list[FakeSession] = []

    def __call__(self) -> AbstractAsyncContextManager[FakeSession]:
        factory = self

        class _Ctx:
            async def __aenter__(self_inner) -> FakeSession:
                s = FakeSession(execute_results=[_Result(1)])
                factory.sessions.append(s)
                return s

            async def __aexit__(self_inner, *exc: object) -> bool:
                factory.sessions[-1].closed = True
                return False

        return _Ctx()


@pytest.fixture
def startup(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from ownchart import main
    from ownchart.core import setup_token

    calls: list[tuple[str, object]] = []
    factory = _SessionFactory()
    monkeypatch.setattr(main, "SessionLocal", factory)

    def _step(
        name: str, result: object = None
    ) -> Callable[[FakeSession], Awaitable[object]]:
        async def _fn(db: FakeSession) -> object:
            calls.append((name, db))
            return result
        return _fn

    monkeypatch.setattr(main, "seed_provider_connectors", _step("connectors", 0))
    monkeypatch.setattr(main, "seed_demo_user_if_needed", _step("demo_user", False))
    monkeypatch.setattr(main, "seed_demo_calendar_if_needed", _step("demo_calendar", 0))
    monkeypatch.setattr(
        main,
        "purge_stale_demo_state_if_needed",
        _step("demo_purge", {"conversations": 0, "episodes": 0}),
    )
    monkeypatch.setattr(
        setup_token,
        "provision_setup_token_if_needed",
        lambda *, has_users: calls.append(("setup_token", has_users)),
    )
    return SimpleNamespace(main=main, calls=calls, factory=factory, step=_step, mp=monkeypatch)


async def test_demo_seed_failure_does_not_skip_purge_or_setup_token(
    startup: SimpleNamespace,
) -> None:
    main = startup.main
    startup.mp.setattr(main, "settings", SimpleNamespace(demo_mode=True, env="test"))
    seed_db: list[FakeSession] = []

    async def _boom(db: FakeSession) -> None:
        seed_db.append(db)
        db.add(object())  # half-written seed
        raise ValueError("too many values to unpack (expected 2)")

    startup.mp.setattr(main, "seed_demo_data_if_needed", _boom)

    await main.run_startup_steps()

    names = [n for n, _ in startup.calls]
    assert names == ["connectors", "demo_user", "demo_calendar", "demo_purge", "setup_token"]
    assert ("setup_token", True) in startup.calls
    # The failed seed's session is never reused, so nothing commits its
    # half-written rows.
    purge_db = dict(startup.calls)["demo_purge"]
    assert purge_db is not seed_db[0]
    assert seed_db[0].commits == 0 and seed_db[0].closed


async def test_every_step_failing_still_provisions_setup_token(startup: SimpleNamespace) -> None:
    main = startup.main
    startup.mp.setattr(main, "settings", SimpleNamespace(demo_mode=True, env="test"))

    async def _boom(_db: object) -> None:
        raise RuntimeError("db down")

    for attr in (
        "seed_provider_connectors",
        "seed_demo_user_if_needed",
        "seed_demo_data_if_needed",
        "seed_demo_calendar_if_needed",
        "purge_stale_demo_state_if_needed",
    ):
        startup.mp.setattr(main, attr, _boom)

    await main.run_startup_steps()

    assert startup.calls == [("setup_token", True)]


async def test_setup_token_failure_is_contained(startup: SimpleNamespace) -> None:
    main = startup.main
    startup.mp.setattr(main, "settings", SimpleNamespace(demo_mode=False, env="test"))
    from ownchart.core import setup_token

    def _raise(*, has_users: bool) -> None:
        raise OSError("read-only data dir")

    startup.mp.setattr(setup_token, "provision_setup_token_if_needed", _raise)

    async def _recover(_db: object) -> int:
        startup.calls.append(("recovery", None))
        return 0

    import ownchart.routes.connectors as connectors_mod
    startup.mp.setattr(connectors_mod, "reenqueue_stranded_clinical_notes", _recover)

    await main.run_startup_steps()  # must not raise

    assert [n for n, _ in startup.calls] == ["connectors", "recovery"]


async def test_non_demo_mode_skips_demo_steps(startup: SimpleNamespace) -> None:
    main = startup.main
    startup.mp.setattr(main, "settings", SimpleNamespace(demo_mode=False, env="test"))

    async def _recover(_db: object) -> int:
        startup.calls.append(("recovery", None))
        return 0

    import ownchart.routes.connectors as connectors_mod
    startup.mp.setattr(connectors_mod, "reenqueue_stranded_clinical_notes", _recover)

    await main.run_startup_steps()

    assert [n for n, _ in startup.calls] == ["connectors", "recovery", "setup_token"]
