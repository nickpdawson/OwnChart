"""Episode Intelligence planner isolation (ownchart#98).

Two leaks, both in the EI planner:

  1. Cross-record facts. Every fact query in the planner (fact window,
     relative-window anchor, keyword anchor, fallback, direct fact_id,
     the Event's primary fact) selected by date or label only, so record
     A's run read record B's same-day facts into its payload, prompt and
     candidate.
  2. Demo alias leak. The alias lookup filtered on user only. On the
     shared demo every visitor is the same user, so visitor B naming
     visitor A's alias anchored B's run on A's saved Event and put its
     title into B's anchor, explanation, conversation title and prompt.

The planner, the EI runner and both routes run for real against
``FakeDB``, an in-memory session that evaluates each statement's actual
WHERE / ORDER BY / LIMIT, so a dropped filter fails here. The same world
runs against real Postgres in test_cross_record_authz_pg.py.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import (
    BinaryExpression,
    BindParameter,
    BooleanClauseList,
    False_,
    Grouping,
    Null,
    TextClause,
    True_,
    UnaryExpression,
)
from sqlalchemy.sql.schema import Column

from ownchart.canonical import episode_intelligence as planner
from ownchart.core import db as core_db
from ownchart.core import demo_session as ds
from ownchart.llm import episode_intelligence as ei
from ownchart.models.conversation import Conversation
from ownchart.models.episode import Episode
from ownchart.models.evidence_anchor import EvidenceAnchor
from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.sensemaking_candidate import SensemakingCandidate
from ownchart.models.source_document import SourceDocument
from ownchart.models.user import User
from ownchart.routes import conversations as convs
from ownchart.routes import episodes as eps

USER_ID = uuid.uuid4()
REC_A = uuid.uuid4()
REC_B = uuid.uuid4()
# Upper-case letters outside A-F: cannot occur inside a UUID.
ALPHA = "ALPHAZQX"
BRAVO = "BRAVOZQX"
DAY = datetime(2024, 6, 1, 13, 0, tzinfo=UTC)
NOW = datetime(2024, 6, 20, 12, 0, tzinfo=UTC)
SHARED_ALIAS = "knee scope"
VISITOR_A = "a" * 32
VISITOR_B = "b" * 32
A_PRIVATE_ALIAS = "my secret visit"
A_PRIVATE_TITLE = f"{ALPHA} private colonoscopy"


# ---------------------------------------------------------------------------
# In-memory session


def _column_value(node: Any, row: Any) -> Any:
    if isinstance(node, Grouping):
        return _column_value(node.element, row)
    if isinstance(node, Column):
        return getattr(row, node.key)
    if isinstance(node, BindParameter):
        return node.value
    if isinstance(node, Null):
        return None
    if isinstance(node, True_):
        return True
    if isinstance(node, False_):
        return False
    if isinstance(node, BinaryExpression) and getattr(node.operator, "opstring", "") == "->>":
        doc = _column_value(node.left, row)
        key = _column_value(node.right, row)
        val = (doc or {}).get(key) if isinstance(doc, dict) else None
        return None if val is None else str(val)
    raise AssertionError(f"FakeDB cannot evaluate {type(node).__name__}: {node}")


def _like(value: Any, pattern: str) -> bool:
    if value is None:
        return False
    needle = pattern.strip("%").lower()
    assert "%" not in needle and "_" not in needle, pattern
    return needle in str(value).lower()


def _matches(clause: Any, row: Any) -> bool:
    if clause is None:
        return True
    if isinstance(clause, Grouping):
        return _matches(clause.element, row)
    if isinstance(clause, BooleanClauseList):
        parts = [_matches(c, row) for c in clause.clauses]
        return all(parts) if clause.operator is operators.and_ else any(parts)
    if isinstance(clause, BinaryExpression):
        op = clause.operator
        left = _column_value(clause.left, row)
        right = _column_value(clause.right, row)
        if op is operators.is_:
            return left is right
        if op is operators.is_not:
            return left is not right
        # SQL three-valued logic: a comparison with NULL is not a match.
        if left is None or (right is None and op is not operators.ne):
            return False
        if op is operators.eq:
            return bool(left == right)
        if op is operators.ne:
            return right is not None and left != right
        if op is operators.ge:
            return bool(left >= right)
        if op is operators.le:
            return bool(left <= right)
        if op is operators.in_op:
            return left in right
        if op is operators.not_in_op:
            return left not in right
        if op is operators.ilike_op:
            return _like(left, right)
    raise AssertionError(f"FakeDB cannot evaluate {clause!r}")


def _order_key(clause: Any) -> tuple[Any, bool, bool]:
    """(column, descending, nulls_last) for one ORDER BY item."""
    desc = False
    nulls_last: bool | None = None
    node = clause
    while isinstance(node, UnaryExpression):
        if node.modifier is operators.desc_op:
            desc = True
        elif node.modifier is operators.nulls_last_op:
            nulls_last = True
        elif node.modifier is operators.nulls_first_op:
            nulls_last = False
        node = node.element
    # Postgres default: NULLs sort as the largest value.
    return node, desc, (not desc) if nulls_last is None else nulls_last


def _sort(rows: list[Any], order_by: tuple[Any, ...]) -> list[Any]:
    out = list(rows)
    for clause in reversed(order_by):
        col, desc, nulls_last = _order_key(clause)
        present = [r for r in out if _column_value(col, r) is not None]
        absent = [r for r in out if _column_value(col, r) is None]
        def key(r: Any, c: Any = col) -> Any:
            return _column_value(c, r)
        present.sort(key=key, reverse=desc)
        out = present + absent if nulls_last else absent + present
    return out


class _Result:
    def __init__(self, rows: list[Any], *, entity: bool) -> None:
        self._rows = rows
        self._entity = entity

    def scalars(self) -> _Result:
        if self._entity:
            return self
        return _Result([r[0] for r in self._rows], entity=True)

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        if not self._rows:
            return None
        assert len(self._rows) == 1, "scalar_one_or_none got several rows"
        row = self._rows[0]
        return row if self._entity else row[0]


_NOTES_SQL_NEEDS = ("owner_user_id = :uid", "person_record_id = :prid",
                    "source_type = 'clinical_note'")


class FakeDB:
    def __init__(self) -> None:
        self.rows: dict[type, dict[uuid.UUID, Any]] = {}
        self.statements: list[str] = []

    def put(self, obj: Any) -> Any:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        # Column defaults fire at INSERT in a real session; fill the
        # scalar ones so response models see what Postgres would return.
        table = getattr(type(obj), "__table__", None)
        if table is not None:
            for col in table.columns:
                d = col.default
                if getattr(obj, col.key, None) is None and d is not None and d.is_scalar:
                    setattr(obj, col.key, d.arg)
        self.rows.setdefault(type(obj), {})[obj.id] = obj
        return obj

    def add(self, obj: Any) -> None:
        self.put(obj)

    async def get(self, cls: type, key: Any) -> Any:
        return self.rows.get(cls, {}).get(key)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def refresh(self, obj: Any) -> None:
        return None

    def _notes(self, stmt: TextClause) -> _Result:
        sql = " ".join(stmt.text.split())
        for needed in _NOTES_SQL_NEEDS:
            assert needed in sql, f"clinical-note query lost `{needed}`"
        p = {k: b.value for k, b in stmt._bindparams.items()}
        found = [
            {"id": s.id, "source_label": s.source_label, "source_system": s.source_system,
             "original_filename": s.original_filename, "acquired_at": s.acquired_at,
             "raw_metadata": s.raw_metadata}
            for s in self.of(SourceDocument)
            if s.owner_user_id == p["uid"] and s.person_record_id == p["prid"]
            and s.source_type == "clinical_note"
            and p["start"] <= s.acquired_at <= p["end"]
        ]
        return _Result(found[: p["lim"]], entity=True)

    async def execute(self, stmt: Any) -> _Result:
        if isinstance(stmt, TextClause):
            return self._notes(stmt)
        self.statements.append(str(stmt))
        descs = stmt.column_descriptions
        cls = descs[0]["entity"]
        whole = len(descs) == 1 and descs[0]["expr"] is cls
        found = [r for r in self.of(cls) if _matches(stmt.whereclause, r)]
        found = _sort(found, stmt._order_by_clauses)
        if stmt._limit is not None:
            found = found[: stmt._limit]
        if whole:
            return _Result(found, entity=True)
        return _Result([tuple(getattr(r, d["name"]) for d in descs) for r in found],
                       entity=False)

    def of(self, cls: type) -> list[Any]:
        return list(self.rows.get(cls, {}).values())


# ---------------------------------------------------------------------------
# Settings


def _settings(demo: bool) -> SimpleNamespace:
    return SimpleNamespace(demo_mode=demo, env="test", debug_payloads=False)


def _use_settings(monkeypatch: pytest.MonkeyPatch, demo: bool) -> None:
    s = _settings(demo)
    for mod in (planner, eps, convs, ds):
        monkeypatch.setattr(mod, "get_settings", lambda s=s: s)


@pytest.fixture
def full(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, demo=False)


@pytest.fixture
def demo(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, demo=True)


# ---------------------------------------------------------------------------
# World: one user who is a member of two records, A and B. Both records
# hold the same kinds of facts on the same day, share keywords and an
# Event alias. Record A's rows are later in time than record B's, so an
# unscoped "most recent" query would pick A's.


def _fact(db: FakeDB, rec: uuid.UUID, label: str, when: datetime | None, *,
          fact_type: str = "procedure", significance: str = "minor",
          method: str = "fhir_r4", anchors: list[uuid.UUID] | None = None) -> ExtractedFact:
    obj = db.put(ExtractedFact(
        person_record_id=rec, fact_type=fact_type, label=label,
        description=label, date_start=when, extraction_method=method,
        evidence_anchor_ids=anchors or [], significance=significance,
        review_state="accepted",
    ))
    assert isinstance(obj, ExtractedFact)
    return obj


def _source(db: FakeDB, rec: uuid.UUID, mark: str, *, kind: str = "pdf",
            when: datetime = DAY) -> SourceDocument:
    obj = db.put(SourceDocument(
        owner_user_id=USER_ID, person_record_id=rec, source_type=kind,
        original_filename=f"{mark} {kind}.pdf", source_label=f"{mark} {kind} source",
        storage_uri="/nonexistent", hash=uuid.uuid4().hex, mime_type="application/pdf",
        acquired_at=when,
        raw_metadata={"plaintext_excerpt": f"{mark} anesthesia note excerpt"},
    ))
    assert isinstance(obj, SourceDocument)
    return obj


def _episode(db: FakeDB, rec: uuid.UUID, title: str, *, aliases: list[str],
             primary: uuid.UUID | None, by: str = "llm", sid: str | None = None,
             merged_into: uuid.UUID | None = None) -> Episode:
    obj = db.put(Episode(
        user_id=USER_ID, person_record_id=rec, title=title, display_title=title,
        aliases=aliases, kind="surgery", date_start=DAY, primary_fact_id=primary,
        merged_into_id=merged_into, created_by=by,
        payload={"demo_session_id": sid} if sid else {},
    ))
    assert isinstance(obj, Episode)
    return obj


def _seed_record(db: FakeDB, rec: uuid.UUID, mark: str, shift: timedelta) -> dict[str, Any]:
    src = _source(db, rec, mark)
    _source(db, rec, mark, kind="clinical_note", when=DAY + shift)
    anchor = db.put(EvidenceAnchor(
        source_document_id=src.id, person_record_id=rec, anchor_type="page",
        page_number=1, text_excerpt=f"{mark} excerpt",
    ))
    when = DAY + shift
    proc = _fact(db, rec, f"{mark} left knee arthroscopy", when,
                 significance="major_procedure", anchors=[anchor.id])
    _fact(db, rec, f"{mark} meniscus repair", when,
          significance="major_procedure", anchors=[anchor.id])
    _fact(db, rec, f"{mark} propofol infusion", when, fact_type="medication")
    _fact(db, rec, f"{mark} ondansetron 4 mg", when, fact_type="medication")
    _fact(db, rec, f"{mark} knee pain", when, fact_type="condition")
    _fact(db, rec, f"{mark} flight to Denver", when + timedelta(days=5),
          fact_type="life_context_event")
    # Undated keyword hit: only the keyword path can reach it.
    _fact(db, rec, f"{mark} tympanoplasty", None, significance="major_procedure")
    wearables = 3 if mark == ALPHA else 1
    for i in range(wearables):
        _fact(db, rec, f"Resting heart rate: {60 + i} count/min",
              when + timedelta(days=2, hours=i), fact_type="observation",
              method="native_healthkit")
    ep = _episode(db, rec, f"{mark} knee surgery event", aliases=[SHARED_ALIAS],
                  primary=proc.id)
    return {"proc": proc, "episode": ep, "anchor": anchor, "source": src}


@pytest.fixture
def world() -> Any:
    db = FakeDB()
    a = _seed_record(db, REC_A, ALPHA, timedelta(hours=4))
    b = _seed_record(db, REC_B, BRAVO, timedelta(0))
    # A later major procedure on A: what an unscoped fallback would pick.
    _fact(db, REC_A, f"{ALPHA} hip replacement", DAY + timedelta(days=10),
          significance="major_procedure")
    # A corrupt B fact citing A's anchor: the source join must not follow it.
    _fact(db, REC_B, f"{BRAVO} cross-cited encounter", DAY, fact_type="encounter",
          anchors=[a["anchor"].id])
    return db, a, b


def _dump(obj: Any) -> str:
    return json.dumps(obj, default=str)


def _fact_ids(payload: dict[str, Any]) -> set[str]:
    out: set[str] = set()

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            if isinstance(v.get("fact_id"), str):
                out.add(v["fact_id"])
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(payload)
    return out


# ---------------------------------------------------------------------------
# Two-record isolation


ANCHOR_MODES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "fact_id": lambda b: {"fact_id": b["proc"].id},
    "episode_id": lambda b: {"episode_id": b["episode"].id},
    "alias": lambda b: {"natural_language": f"How did my {SHARED_ALIAS} go?"},
    "keyword": lambda b: {"natural_language": "Tell me about my arthroscopy"},
    "undated_keyword": lambda b: {"natural_language": "my tympanoplasty"},
    "absolute_date": lambda b: {"natural_language": "what happened on June 1 2024"},
    "relative_window": lambda b: {"natural_language": "my surgery 19 days ago"},
    "fallback": lambda b: {"natural_language": "hello there"},
}


@pytest.mark.parametrize("mode", list(ANCHOR_MODES))
async def test_record_b_plan_holds_no_record_a_data(
    full: None, world: Any, mode: str,
) -> None:
    db, a, b = world
    payload = await planner.plan_episode_intelligence(
        db, person_record_id=REC_B, user_id=USER_ID, now=NOW,
        **ANCHOR_MODES[mode](b),
    )
    assert payload is not None, mode
    text = _dump(payload)
    assert ALPHA not in text, f"{mode}: record A leaked into B's plan"
    b_ids = {str(f.id) for f in db.of(ExtractedFact) if f.person_record_id == REC_B}
    assert _fact_ids(payload) <= b_ids, mode
    assert str(a["anchor"].id) not in text
    assert str(a["source"].id) not in text
    # B's day has one wearable sample in the 7d_after window; A's three
    # would show up in the count even though their labels carry no marker.
    if mode != "undated_keyword" and mode != "fallback":
        windows = {w["name"]: w for w in payload["body_response"]["windows"]}
        assert windows["7d_after"]["wearable_fact_count"] == 1, mode


async def test_record_b_plan_has_its_own_same_day_evidence(
    full: None, world: Any,
) -> None:
    db, _a, b = world
    payload = await planner.plan_episode_intelligence(
        db, person_record_id=REC_B, user_id=USER_ID, fact_id=b["proc"].id, now=NOW,
    )
    assert payload is not None
    text = _dump(payload)
    for needle in ("left knee arthroscopy", "propofol", "ondansetron", "knee pain",
                   "flight to Denver", "anesthesia note excerpt"):
        assert f"{BRAVO} {needle}" in text, needle
    # The cross-cited encounter is B's, but its anchor is A's: no source.
    enc = payload["what_happened"]["encounters"]
    assert [e["source_id"] for e in enc] == [None]


@pytest.mark.parametrize("mode", list(ANCHOR_MODES))
async def test_record_a_plan_mirrors_record_b(
    full: None, world: Any, mode: str,
) -> None:
    db, a, _b = world
    payload = await planner.plan_episode_intelligence(
        db, person_record_id=REC_A, user_id=USER_ID, now=NOW,
        **ANCHOR_MODES[mode](a),
    )
    assert payload is not None, mode
    assert BRAVO not in _dump(payload), mode


async def test_cross_record_fact_and_event_ids_resolve_to_nothing(
    full: None, world: Any,
) -> None:
    db, a, _b = world
    for kw in ({"fact_id": a["proc"].id}, {"episode_id": a["episode"].id}):
        assert await planner.resolve_anchor(
            db, person_record_id=REC_B, user_id=USER_ID, now=NOW, **kw,
        ) is None, kw
        assert await planner.plan_episode_intelligence(
            db, person_record_id=REC_B, user_id=USER_ID, now=NOW, **kw,
        ) is None, kw


async def test_event_on_record_b_pointing_at_record_a_fact_resolves_to_nothing(
    full: None, world: Any,
) -> None:
    db, a, _b = world
    bad = _episode(db, REC_B, f"{BRAVO} odd event", aliases=["odd event"],
                   primary=a["proc"].id)
    assert await planner.resolve_anchor(
        db, person_record_id=REC_B, user_id=USER_ID, episode_id=bad.id, now=NOW,
    ) is None
    hit = await planner.resolve_anchor(
        db, person_record_id=REC_B, user_id=USER_ID, natural_language="my odd event",
        now=NOW,
    )
    a_ids = {str(f.id) for f in db.of(ExtractedFact) if f.person_record_id == REC_A}
    assert hit is None or (ALPHA not in _dump(hit) and hit["fact_id"] not in a_ids)


async def test_another_users_event_does_not_anchor(
    full: None, world: Any,
) -> None:
    db, _a, b = world
    other = _episode(db, REC_B, f"{ALPHA} someone else's event",
                     aliases=["someone else"], primary=b["proc"].id)
    other.user_id = uuid.uuid4()
    assert await planner.resolve_anchor(
        db, person_record_id=REC_B, user_id=USER_ID, episode_id=other.id, now=NOW,
    ) is None
    hit = await planner.resolve_anchor(
        db, person_record_id=REC_B, user_id=USER_ID,
        natural_language="tell me about someone else", now=NOW,
    )
    assert hit is None or ALPHA not in _dump(hit)


async def test_planner_refuses_to_run_without_a_record(
    full: None, world: Any,
) -> None:
    db, _a, b = world
    with pytest.raises(ValueError):
        await planner.plan_episode_intelligence(
            db, person_record_id=None, fact_id=b["proc"].id,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        await planner.resolve_anchor(
            db, person_record_id=None, natural_language="hello",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        await planner._facts_in_window(
            db, DAY, DAY, person_record_id=None,  # type: ignore[arg-type]
        )


def test_every_fact_query_in_the_planner_names_the_record() -> None:
    """Static backstop: each select(ExtractedFact ...) in the planner
    carries a person_record_id filter within the same statement."""
    import inspect
    src = inspect.getsource(planner)
    starts = [i for i in range(len(src)) if src.startswith("select(ExtractedFact)", i)]
    assert len(starts) >= 5
    for i in starts:
        stmt = src[i: i + 400]
        assert "person_record_id" in stmt, src[i: i + 200]


# ---------------------------------------------------------------------------
# EI runner: what reaches the model and the stored rows


class Tap:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, db: Any, user: Any, prompt: Any, **kw: Any) -> Any:
        self.calls.append(kw)
        return SimpleNamespace(model_run_id=uuid.uuid4(), tool_input=None,
                               error="model tap", provider="tap", model="tap",
                               usage=None)


@pytest.fixture
def tap(monkeypatch: pytest.MonkeyPatch) -> Tap:
    t = Tap()

    async def setting(db: Any, user: Any, key: str) -> Any:
        return "standard" if key == "ai.privacy_mode" else None

    monkeypatch.setattr(ei, "call_with_tool", t)
    monkeypatch.setattr(ei, "setting_effective", setting)
    return t


USER: Any = SimpleNamespace(id=USER_ID, phi_consent_granted=True)


async def test_runner_sends_record_b_only_to_the_model(
    full: None, tap: Tap, world: Any,
) -> None:
    db, _a, _b = world
    out = await ei.run_episode_intelligence(
        db, USER, natural_language=f"how did my {SHARED_ALIAS} go",
        question="how did it go", person_record_id=REC_B,
    )
    assert out["conversation_id"] is not None
    (call,) = tap.calls
    assert call["person_record_id"] == REC_B
    assert ALPHA not in _dump(call["user_vars"])
    assert BRAVO in call["user_vars"]["planner_json"]


async def test_runner_refuses_without_a_record(
    full: None, tap: Tap, world: Any,
) -> None:
    db, _a, _b = world
    out = await ei.run_episode_intelligence(
        db, USER, natural_language="hello", person_record_id=None,
    )
    assert out["status"] == "refused"
    assert tap.calls == []


async def test_runner_takes_the_record_from_the_seeded_conversation(
    full: None, tap: Tap, world: Any,
) -> None:
    db, _a, _b = world
    conv = await ei.seed_episode_intelligence_conversation(
        db, USER, first_message="my arthroscopy", person_record_id=REC_B,
    )
    await ei.run_episode_intelligence(
        db, USER, natural_language="my arthroscopy",
        prefilled_conversation_id=conv.id, person_record_id=REC_A,
    )
    (call,) = tap.calls
    assert call["person_record_id"] == REC_B
    assert ALPHA not in _dump(call["user_vars"])
    assert ALPHA not in (conv.title or "")


# ---------------------------------------------------------------------------
# Demo: two visitors on the shared account (one record)


@pytest.fixture
def demo_world() -> Any:
    db = FakeDB()
    seeded_fact = _fact(db, REC_A, "Seeded colon screening", DAY,
                        significance="major_procedure")
    seeded = _episode(db, REC_A, "Seeded Knee Event", aliases=["seeded knee event"],
                      primary=seeded_fact.id)
    mine = _episode(db, REC_A, A_PRIVATE_TITLE, aliases=[A_PRIVATE_ALIAS],
                    primary=seeded_fact.id, by="user", sid=VISITOR_A)
    a_merged = _episode(db, REC_A, f"{ALPHA} old merged visit",
                        aliases=["old merged visit"], primary=seeded_fact.id,
                        by="user", sid=VISITOR_A, merged_into=mine.id)
    seeded_merged = _episode(db, REC_A, f"{ALPHA} seeded merged",
                             aliases=["seeded merged"], primary=seeded_fact.id,
                             merged_into=seeded.id)
    return db, {"seeded": seeded, "mine": mine, "a_merged": a_merged,
                "seeded_merged": seeded_merged, "fact": seeded_fact}


async def _anchor(db: Any, sid: str | None, question: str) -> dict[str, Any] | None:
    return await planner.resolve_anchor(
        db, person_record_id=REC_A, user_id=USER_ID, demo_session_id=sid,
        natural_language=question, now=NOW,
    )


def _no_secret(blob: Any) -> None:
    text = _dump(blob)
    assert ALPHA not in text, text[:400]
    assert "Resolved alias 'my secret visit'" not in text


@pytest.mark.parametrize("sid", [VISITOR_B, None])
async def test_visitor_b_never_resolves_visitor_a_alias(
    demo: None, demo_world: Any, sid: str | None,
) -> None:
    db, w = demo_world
    hit = await _anchor(db, sid, f"How was {A_PRIVATE_ALIAS}?")
    _no_secret(hit)
    payload = await planner.plan_episode_intelligence(
        db, person_record_id=REC_A, user_id=USER_ID, demo_session_id=sid,
        natural_language=f"How was {A_PRIVATE_ALIAS}?", now=NOW,
    )
    _no_secret(payload)
    assert await planner.resolve_anchor(
        db, person_record_id=REC_A, user_id=USER_ID, demo_session_id=sid,
        episode_id=w["mine"].id, now=NOW,
    ) is None


async def test_visitor_a_resolves_own_alias(
    demo: None, demo_world: Any,
) -> None:
    db, _w = demo_world
    hit = await _anchor(db, VISITOR_A, f"How was {A_PRIVATE_ALIAS}?")
    assert hit is not None and hit["label"] == A_PRIVATE_TITLE


@pytest.mark.parametrize("sid", [VISITOR_A, VISITOR_B, None])
async def test_every_visitor_resolves_seeded_aliases(
    demo: None, demo_world: Any, sid: str | None,
) -> None:
    db, w = demo_world
    hit = await _anchor(db, sid, "what about the seeded knee event")
    assert hit is not None and hit["label"] == "Seeded Knee Event"
    by_id = await planner.resolve_anchor(
        db, person_record_id=REC_A, user_id=USER_ID, demo_session_id=sid,
        episode_id=w["seeded"].id, now=NOW,
    )
    assert by_id is not None and by_id["fact_id"] == str(w["fact"].id)


@pytest.mark.parametrize("sid", [VISITOR_A, VISITOR_B])
async def test_merged_events_are_ignored_by_alias_lookup(
    demo: None, demo_world: Any, sid: str,
) -> None:
    db, _w = demo_world
    for q in ("the old merged visit", "the seeded merged one"):
        hit = await _anchor(db, sid, q)
        assert hit is None or ALPHA not in _dump(hit), (sid, q)


async def test_outside_demo_the_owner_resolves_their_saved_alias(
    full: None, demo_world: Any,
) -> None:
    db, _w = demo_world
    hit = await _anchor(db, None, f"How was {A_PRIVATE_ALIAS}?")
    assert hit is not None and hit["label"] == A_PRIVATE_TITLE


def _req(sid: str | None) -> Any:
    cookies = {ds.DEMO_SESSION_COOKIE: sid} if sid is not None else {}
    return SimpleNamespace(cookies=cookies, client=None, headers={})


CTX: Any = SimpleNamespace(user=USER, active_record_id=REC_A)


async def _no_budget(request: Any) -> None:
    return None


async def test_intelligence_route_visitor_b_does_not_resolve_a_alias(
    demo: None, tap: Tap, demo_world: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _w = demo_world
    monkeypatch.setattr(eps, "enforce_demo_ai_budget", _no_budget)
    out = await eps.run_intelligence_route(
        eps.IntelligenceRequest(natural_language=f"How was {A_PRIVATE_ALIAS}?"),
        _req(VISITOR_B), CTX, db,
    )
    _no_secret(out.model_dump())
    for call in tap.calls:
        _no_secret(call["user_vars"])
    for conv in db.of(Conversation):
        _no_secret({"title": conv.title, "scope": conv.scope})
    for cand in db.of(SensemakingCandidate):
        _no_secret({"title": cand.title, "payload": cand.payload})


async def test_intelligence_route_visitor_a_resolves_own_alias(
    demo: None, tap: Tap, demo_world: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _w = demo_world
    monkeypatch.setattr(eps, "enforce_demo_ai_budget", _no_budget)
    await eps.run_intelligence_route(
        eps.IntelligenceRequest(natural_language=f"How was {A_PRIVATE_ALIAS}?"),
        _req(VISITOR_A), CTX, db,
    )
    (call,) = tap.calls
    assert call["user_vars"]["anchor_label"] == A_PRIVATE_TITLE


class _Tasks:
    def __init__(self) -> None:
        self.tasks: list[tuple[Any, dict[str, Any]]] = []

    def add_task(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        assert not args
        self.tasks.append((fn, kwargs))


def _session_from(db: FakeDB) -> Any:
    @asynccontextmanager
    async def factory() -> AsyncIterator[FakeDB]:
        yield db
    return factory


async def _ask(db: Any, sid: str | None, question: str,
               monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(convs, "enforce_demo_ai_budget", _no_budget)
    monkeypatch.setattr(core_db, "SessionLocal", _session_from(db))
    # The background run loads the user from its own session.
    db.rows.setdefault(User, {})[USER_ID] = USER
    tasks = _Tasks()
    out = await convs.create_conversation_route(
        convs.CreateRequest(kind="ask", first_message=question),
        tasks, _req(sid), CTX, db,  # type: ignore[arg-type]
    )
    for fn, kwargs in tasks.tasks:
        await fn(**kwargs)
    return out


async def test_conversations_ei_path_visitor_b_does_not_resolve_a_alias(
    demo: None, tap: Tap, demo_world: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _w = demo_world
    # "surgery" routes this to Episode Intelligence on its own.
    out = await _ask(db, VISITOR_B, f"How did {A_PRIVATE_ALIAS} surgery go?", monkeypatch)
    assert out.kind == "episode_intelligence"
    _no_secret(out.model_dump())
    assert tap.calls, "the EI run did not reach the model"
    for call in tap.calls:
        assert call["person_record_id"] == REC_A
        _no_secret(call["user_vars"])
    for conv in db.of(Conversation):
        _no_secret({"title": conv.title, "scope": conv.scope})


async def test_conversations_alias_only_question_routes_for_owner_only(
    demo: None, tap: Tap, demo_world: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _w = demo_world
    q = f"tell me about {A_PRIVATE_ALIAS}"
    for sid in (VISITOR_B, None):
        assert not await convs._question_mentions_event_alias(
            db, user_id=USER_ID, text=q, person_record_id=REC_A, demo_session_id=sid,
        ), sid
    assert await convs._question_mentions_event_alias(
        db, user_id=USER_ID, text=q, person_record_id=REC_A, demo_session_id=VISITOR_A,
    )
    assert not await convs._question_mentions_event_alias(
        db, user_id=USER_ID, text="the old merged visit", person_record_id=REC_A,
        demo_session_id=VISITOR_A,
    )
    # End to end: A's alias routes A's question to EI, anchored on A's Event.
    out = await _ask(db, VISITOR_A, q, monkeypatch)
    assert out.kind == "episode_intelligence"
    (call,) = tap.calls
    assert call["user_vars"]["anchor_label"] == A_PRIVATE_TITLE


async def test_conversations_alias_is_record_scoped(
    full: None, world: Any,
) -> None:
    db, _a, _b = world
    _episode(db, REC_A, f"{ALPHA} only on A", aliases=["only on a"], primary=None)
    assert not await convs._question_mentions_event_alias(
        db, user_id=USER_ID, text="what about only on a", person_record_id=REC_B,
    )
    assert await convs._question_mentions_event_alias(
        db, user_id=USER_ID, text="what about only on a", person_record_id=REC_A,
    )
    # The planner's alias lookup: A's Event has no anchor fact, so only
    # the record filter keeps its title out of B's anchor.
    hit = await planner.resolve_anchor(
        db, person_record_id=REC_B, user_id=USER_ID,
        natural_language="what about only on a", now=NOW,
    )
    assert hit is None or ALPHA not in _dump(hit)
