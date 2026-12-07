"""Demo-visitor and record isolation for chat and HealthKit (ownchart#101).

Three gaps found in the #98 review:

  1. ``POST /api/conversations`` without the ``oc_demo_session`` cookie
     created an unstamped conversation. Readers that treat a missing
     stamp as "seeded" (Event detail) then showed it to every visitor.
     Now: 403 in demo mode, nothing written, no AI budget spent. The
     per-conversation routes treat an unstamped row as nobody's.
  2. Episode-scoped chat checked only the Event's record. Visitor B
     could scope a chat to visitor A's saved Event by id, and a user
     could name another user's Event. Now the route 404s and the
     evidence builder gathers nothing, for create and every turn.
  3. HealthKit sync could write unstamped facts onto the shared demo
     record that the 24h purge never removes. Both POST routes now
     refuse in demo mode on their own, behind the read-only middleware.

Handlers run for real against ``FakeDB``, an in-memory session that
evaluates each statement's WHERE clause, so a dropped filter fails here.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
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
)
from sqlalchemy.sql.schema import Column

from ownchart import main as app_main
from ownchart.canonical import episode_intelligence as planner
from ownchart.core import demo_session as ds
from ownchart.llm import conversations as lc
from ownchart.models.conversation import Conversation, ConversationMessage
from ownchart.models.episode import Episode, EpisodeMember
from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.topic import Topic
from ownchart.routes import conversations as convs
from ownchart.routes import healthkit_sync as hk

USER_ID = uuid.uuid4()
OTHER_USER = uuid.uuid4()
REC = uuid.uuid4()
OTHER_REC = uuid.uuid4()
VISITOR_A = "a" * 32
VISITOR_B = "b" * 32
NOW = datetime(2026, 12, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# In-memory session


_KNOWN_TEXT = {
    "(topics.scope->>'demo_session_id' IS NULL "
    "OR topics.scope->>'demo_session_id' = :dsid)": lambda r, p: (
        (r.scope or {}).get("demo_session_id") in (None, p["dsid"])
    ),
    "topics.scope->>'demo_session_id' IS NULL": lambda r, p: (
        (r.scope or {}).get("demo_session_id") is None
    ),
}


def _value(node: Any, row: Any) -> Any:
    if isinstance(node, Grouping):
        return _value(node.element, row)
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
        doc = _value(node.left, row)
        key = _value(node.right, row)
        val = (doc or {}).get(key) if isinstance(doc, dict) else None
        return None if val is None else str(val)
    raise AssertionError(f"FakeDB cannot evaluate {type(node).__name__}: {node}")


def _matches(clause: Any, row: Any) -> bool:
    if clause is None:
        return True
    if isinstance(clause, Grouping):
        return _matches(clause.element, row)
    if isinstance(clause, BooleanClauseList):
        parts = [_matches(c, row) for c in clause.clauses]
        return all(parts) if clause.operator is operators.and_ else any(parts)
    if isinstance(clause, TextClause):
        fn = _KNOWN_TEXT.get(clause.text)
        assert fn is not None, f"FakeDB does not know this SQL: {clause.text}"
        params = {k: b.value for k, b in clause._bindparams.items()}
        return bool(fn(row, params))
    if isinstance(clause, BinaryExpression):
        op = clause.operator
        left = _value(clause.left, row)
        right = _value(clause.right, row)
        if op is operators.is_:
            return left is right
        if op is operators.is_not:
            return left is not right
        # SQL: a comparison with NULL never matches.
        if left is None or right is None:
            return False
        if op is operators.eq:
            return bool(left == right)
        if op is operators.ne:
            return bool(left != right)
        if op is operators.in_op:
            return left in right
        if op is operators.not_in_op:
            return left not in right
    raise AssertionError(f"FakeDB cannot evaluate {clause!r}")


class _Result:
    def __init__(self, rows: list[Any], *, entity: bool) -> None:
        self._rows = rows
        self._entity = entity

    def scalars(self) -> _Result:
        if self._entity:
            return self
        return _Result([r[0] for r in self._rows], entity=True)

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        if not self._rows:
            return None
        assert len(self._rows) == 1, "scalar_one_or_none got several rows"
        row = self._rows[0]
        return row if self._entity else row[0]


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class FakeDB:
    def __init__(self) -> None:
        self.rows: dict[type, dict[uuid.UUID, Any]] = {}

    def put(self, obj: Any) -> Any:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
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

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    async def refresh(self, obj: Any) -> None:
        return None

    async def execute(self, stmt: Any) -> _Result:
        descs = stmt.column_descriptions
        cls = descs[0]["entity"]
        whole = len(descs) == 1 and descs[0]["expr"] is cls
        found = [r for r in self.of(cls) if _matches(stmt.whereclause, r)]
        if stmt._limit is not None:
            found = found[: stmt._limit]
        if whole:
            return _Result(found, entity=True)
        return _Result([tuple(getattr(r, d["name"]) for d in descs) for r in found],
                       entity=False)

    def of(self, cls: type) -> list[Any]:
        return list(self.rows.get(cls, {}).values())


# ---------------------------------------------------------------------------
# Settings, requests, stubs


def _use_settings(monkeypatch: pytest.MonkeyPatch, demo: bool) -> None:
    s = SimpleNamespace(demo_mode=demo, env="test", debug_payloads=False)
    for mod in (planner, convs, ds, lc, hk):
        monkeypatch.setattr(mod, "get_settings", lambda s=s: s)


@pytest.fixture
def demo(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, demo=True)


@pytest.fixture
def full(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, demo=False)


def _req(sid: str | None) -> Any:
    cookies = {ds.DEMO_SESSION_COOKIE: sid} if sid is not None else {}
    return SimpleNamespace(cookies=cookies, client=None, headers={})


def _ctx(user_id: uuid.UUID = USER_ID, rec: uuid.UUID = REC) -> Any:
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, phi_consent_granted=True),
        active_record_id=rec,
    )


class _Tasks:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add_task(self, fn: Any, *a: Any, **k: Any) -> None:
        self.added.append((fn, k))


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Records AI budget spends and chat replies; replies never reach an LLM."""
    rec = SimpleNamespace(budget=0, replies=[])

    async def _budget(request: Any) -> None:
        rec.budget += 1

    async def _reply(db: Any, user: Any, conv: Any, content: str, **kw: Any) -> Any:
        rec.replies.append((conv.id, dict(conv.scope or {})))
        u = db.put(ConversationMessage(
            conversation_id=conv.id, user_id=user.id, person_record_id=conv.person_record_id,
            role="user", content=content, created_at=NOW,
        ))
        a = db.put(ConversationMessage(
            conversation_id=conv.id, user_id=user.id, person_record_id=conv.person_record_id,
            role="assistant", content="ok", created_at=NOW,
        ))
        return u, a

    monkeypatch.setattr(convs, "enforce_demo_ai_budget", _budget)
    monkeypatch.setattr(convs, "add_user_message_and_reply", _reply)
    return rec


async def _status(coro: Any) -> int:
    try:
        await coro
    except HTTPException as e:
        return e.status_code
    return 200


def _episode(db: FakeDB, *, by: str = "llm", sid: str | None = None,
             user_id: uuid.UUID = USER_ID, rec: uuid.UUID = REC) -> Episode:
    payload: dict[str, Any] = {"demo_session_id": sid} if sid is not None else {}
    ep = db.put(Episode(
        user_id=user_id, person_record_id=rec, title="Knee scope",
        display_title=None, aliases=[], summary=None, kind="other",
        date_start=NOW, date_end=NOW, primary_fact_id=None, merged_into_id=None,
        created_by=by, payload=payload, created_at=NOW, updated_at=NOW,
    ))
    assert isinstance(ep, Episode)
    return ep


def _fact_in(db: FakeDB, ep: Episode, label: str) -> ExtractedFact:
    f = db.put(ExtractedFact(
        person_record_id=ep.person_record_id, fact_type="procedure", label=label,
        description=label, date_start=NOW, extraction_method="fhir_r4",
        evidence_anchor_ids=[], significance="minor", review_state="accepted",
    ))
    db.put(EpisodeMember(
        episode_id=ep.id, member_type="fact", subject_id=f.id,
        role="component", ordinal=0, note=None, created_at=NOW,
    ))
    assert isinstance(f, ExtractedFact)
    return f


def _conversation(db: FakeDB, *, sid: str | None, scope: dict[str, Any] | None = None,
                  ) -> Conversation:
    sc: dict[str, Any] = dict(scope or {"type": "whole_record"})
    if sid is not None:
        sc["demo_session_id"] = sid
    c = db.put(Conversation(
        user_id=USER_ID, person_record_id=REC, title="t", kind="ask", scope=sc,
        starred=False, archived=False, last_message_at=NOW, created_at=NOW, updated_at=NOW,
    ))
    assert isinstance(c, Conversation)
    return c


def _create(db: Any, sid: str | None, *, scope: dict[str, Any] | None = None,
            first: str | None = None, ctx: Any = None, tasks: Any = None) -> Any:
    body = convs.CreateRequest(kind="ask", scope=scope, first_message=first)
    bg: Any = tasks or _Tasks()
    return convs.create_conversation_route(
        body, bg, _req(sid), ctx or _ctx(), db,
    )


# ---------------------------------------------------------------------------
# 1. Create without the demo cookie


@pytest.mark.parametrize("first", [
    None,                                  # empty shell
    "What were my last labs?",             # chat reply path
    "How did my knee surgery go?",         # Episode Intelligence path
])
async def test_demo_create_without_cookie_refused(
    demo: None, spy: SimpleNamespace, first: str | None,
) -> None:
    db: Any = FakeDB()
    tasks = _Tasks()
    with pytest.raises(HTTPException) as ei:
        await _create(db, None, first=first, tasks=tasks)
    assert ei.value.status_code == 403
    assert ei.value.detail == ds.DEMO_NO_SESSION_DETAIL
    assert db.of(Conversation) == []
    assert db.of(ConversationMessage) == []
    assert spy.budget == 0 and spy.replies == [] and tasks.added == []


async def test_demo_create_with_empty_cookie_refused(demo: None, spy: SimpleNamespace) -> None:
    db: Any = FakeDB()
    assert await _status(_create(db, "", first="hello")) == 403
    assert db.of(Conversation) == []


async def test_demo_create_with_fact_anchor_without_cookie_refused(
    demo: None, spy: SimpleNamespace,
) -> None:
    """The leak in the issue: an unstamped thread anchored on a seeded
    fact shows in every visitor's Event detail."""
    db: Any = FakeDB()
    scope = {"type": "fact", "anchor_fact_id": str(uuid.uuid4())}
    assert await _status(_create(db, None, scope=scope)) == 403
    assert db.of(Conversation) == []


@pytest.mark.parametrize("first", [None, "What were my last labs?", "How did my knee surgery go?"])
async def test_demo_create_with_cookie_stamps_the_visitor(
    demo: None, spy: SimpleNamespace, first: str | None,
) -> None:
    db: Any = FakeDB()
    out = await _create(db, VISITOR_A, first=first)
    rows = db.of(Conversation)
    assert len(rows) == 1
    assert rows[0].scope["demo_session_id"] == VISITOR_A
    assert out.scope["demo_session_id"] == VISITOR_A


async def test_demo_create_overwrites_a_client_sent_stamp(
    demo: None, spy: SimpleNamespace,
) -> None:
    db: Any = FakeDB()
    await _create(db, VISITOR_B, scope={"type": "whole_record", "demo_session_id": VISITOR_A})
    (row,) = db.of(Conversation)
    assert row.scope["demo_session_id"] == VISITOR_B


async def test_full_mode_create_without_cookie_unchanged(full: None, spy: SimpleNamespace) -> None:
    db: Any = FakeDB()
    out = await _create(db, None, first="What were my last labs?")
    (row,) = db.of(Conversation)
    assert "demo_session_id" not in (row.scope or {})
    assert len(out.messages) == 2 and len(spy.replies) == 1


# ---------------------------------------------------------------------------
# 1b. Per-conversation routes: an unstamped row is nobody's in demo mode


def _per_conversation_calls(db: Any, conv_id: uuid.UUID, sid: str | None) -> dict[str, Any]:
    req = _req(sid)
    ctx = _ctx()
    return {
        "detail": lambda: convs.get_conversation_route(conv_id, req, ctx, db),
        "messages": lambda: convs.post_message_route(
            conv_id, convs.SendRequest(content="hi"), req, ctx, db),
        "patch": lambda: convs.patch_conversation_route(
            conv_id, convs.PatchRequest(starred=True), req, ctx, db),
        "delete": lambda: convs.delete_conversation_route(conv_id, req, ctx, db),
        "candidates": lambda: convs.list_conversation_candidates(conv_id, req, ctx, db),
        "suggest-topic": lambda: convs.suggest_topic_route(conv_id, req, ctx, db),
        "save-as-topic": lambda: convs.save_as_topic_route(
            conv_id, convs.SaveAsTopicBody(name="Knee"), req, ctx, db),
    }


CALLS = ["detail", "messages", "patch", "delete", "candidates", "suggest-topic", "save-as-topic"]


@pytest.fixture
def no_evidence_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    from ownchart.retrieval import effective

    async def _rev(db: Any, rec: Any) -> str:
        return "rev"

    monkeypatch.setattr(effective, "evidence_revision", _rev)


@pytest.mark.parametrize("label", CALLS)
@pytest.mark.parametrize("sid", [None, VISITOR_A])
async def test_demo_unstamped_conversation_reaches_nobody(
    demo: None, spy: SimpleNamespace, no_evidence_revision: None, label: str, sid: str | None,
) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, sid=None)
    before = dict(conv.scope)
    code = await _status(_per_conversation_calls(db, conv.id, sid)[label]())
    assert code == 404, label
    assert conv.scope == before and conv.starred is False and conv.archived is False
    assert spy.replies == [] and spy.budget == 0
    assert db.of(Topic) == []


@pytest.mark.parametrize("label", CALLS)
async def test_demo_other_visitors_conversation_404(
    demo: None, spy: SimpleNamespace, no_evidence_revision: None, label: str,
) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, sid=VISITOR_A)
    code = await _status(_per_conversation_calls(db, conv.id, VISITOR_B)[label]())
    assert code == 404, label
    assert spy.replies == []


@pytest.mark.parametrize("label", ["detail", "messages", "patch", "delete", "candidates"])
async def test_demo_owner_reaches_own_conversation(
    demo: None, spy: SimpleNamespace, no_evidence_revision: None, label: str,
) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, sid=VISITOR_A)
    assert await _status(_per_conversation_calls(db, conv.id, VISITOR_A)[label]()) == 200


@pytest.mark.parametrize("label", ["detail", "messages", "patch", "delete", "candidates"])
async def test_full_mode_unstamped_conversation_unchanged(
    full: None, spy: SimpleNamespace, no_evidence_revision: None, label: str,
) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, sid=None)
    assert await _status(_per_conversation_calls(db, conv.id, None)[label]()) == 200


async def test_demo_save_as_topic_keeps_the_visitor_stamp(demo: None) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, sid=VISITOR_A)
    out = await convs.save_as_topic_route(
        conv.id, convs.SaveAsTopicBody(name="Left knee"), _req(VISITOR_A), _ctx(), db,
    )
    assert conv.scope == {"type": "topic", "topic_slug": out.slug, "demo_session_id": VISITOR_A}
    (topic,) = db.of(Topic)
    assert topic.scope == {"demo_session_id": VISITOR_A}
    # Still the owner's, still nobody else's.
    assert ds.demo_session_owns(conv.scope, _req(VISITOR_A))
    assert not ds.demo_session_owns(conv.scope, _req(VISITOR_B))


async def test_demo_save_as_topic_never_attaches_to_another_visitors_topic(demo: None) -> None:
    db: Any = FakeDB()
    a_topic = db.put(Topic(name="Left knee", slug="left-knee", person_record_id=REC,
                           aliases=[], label_patterns=[], related_concepts=[],
                           scope={"demo_session_id": VISITOR_A}))
    conv = _conversation(db, sid=VISITOR_B)
    out = await convs.save_as_topic_route(
        conv.id, convs.SaveAsTopicBody(name="Left knee"), _req(VISITOR_B), _ctx(), db,
    )
    assert out.conflict is False
    assert out.topic_id != str(a_topic.id)
    assert out.slug == f"left-knee-{VISITOR_B[:8]}"
    assert conv.scope["topic_slug"] == out.slug


async def test_demo_save_as_topic_never_attaches_to_a_seeded_topic(demo: None) -> None:
    """Every visitor opens the seeded dossier, and topics.py lists its
    conversations by slug, so a visitor's chat title must not land there."""
    db: Any = FakeDB()
    seeded = db.put(Topic(name="Left knee", slug="left-knee", person_record_id=REC,
                          aliases=[], label_patterns=[], related_concepts=[], scope=None))
    conv = _conversation(db, sid=VISITOR_B)
    out = await convs.save_as_topic_route(
        conv.id, convs.SaveAsTopicBody(name="Left knee"), _req(VISITOR_B), _ctx(), db,
    )
    assert out.conflict is False and out.topic_id != str(seeded.id)
    assert conv.scope["topic_slug"] == f"left-knee-{VISITOR_B[:8]}" != seeded.slug
    assert conv.scope["demo_session_id"] == VISITOR_B


async def test_demo_save_as_topic_reuses_the_visitors_own_topic(demo: None) -> None:
    db: Any = FakeDB()
    first = _conversation(db, sid=VISITOR_A)
    made = await convs.save_as_topic_route(
        first.id, convs.SaveAsTopicBody(name="Left knee"), _req(VISITOR_A), _ctx(), db,
    )
    second = _conversation(db, sid=VISITOR_A)
    again = await convs.save_as_topic_route(
        second.id, convs.SaveAsTopicBody(name="Left knee"), _req(VISITOR_A), _ctx(), db,
    )
    assert again.conflict is True and again.topic_id == made.topic_id
    assert second.scope["topic_slug"] == made.slug


async def test_demo_save_as_topic_409_when_suffixed_slug_is_taken(demo: None) -> None:
    db: Any = FakeDB()
    for slug, sid in (("left-knee", VISITOR_A), (f"left-knee-{VISITOR_B[:8]}", VISITOR_A)):
        db.put(Topic(name="Left knee", slug=slug, person_record_id=REC, aliases=[],
                     label_patterns=[], related_concepts=[], scope={"demo_session_id": sid}))
    conv = _conversation(db, sid=VISITOR_B)
    code = await _status(convs.save_as_topic_route(
        conv.id, convs.SaveAsTopicBody(name="Left knee"), _req(VISITOR_B), _ctx(), db,
    ))
    assert code == 409
    assert conv.scope["type"] == "whole_record"
    assert len(db.of(Topic)) == 2


async def test_full_mode_save_as_topic_attaches_to_existing(full: None) -> None:
    db: Any = FakeDB()
    existing = db.put(Topic(name="Left knee", slug="left-knee", person_record_id=REC,
                            aliases=[], label_patterns=[], related_concepts=[], scope=None))
    conv = _conversation(db, sid=None)
    out = await convs.save_as_topic_route(
        conv.id, convs.SaveAsTopicBody(name="Left knee"), _req(None), _ctx(), db,
    )
    assert out.conflict is True and out.topic_id == str(existing.id)
    assert conv.scope == {"type": "topic", "topic_slug": "left-knee"}


async def test_full_mode_save_as_topic_unchanged(full: None) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, sid=None)
    out = await convs.save_as_topic_route(
        conv.id, convs.SaveAsTopicBody(name="Left knee"), _req(None), _ctx(), db,
    )
    assert conv.scope == {"type": "topic", "topic_slug": "left-knee"}
    assert out.slug == "left-knee"
    (topic,) = db.of(Topic)
    assert topic.scope is None


async def test_demo_suggest_topic_hides_other_visitors_topic_names(
    demo: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = FakeDB()
    for name, sid in (("Seeded knee", None), ("Mine", VISITOR_B), ("ALPHA secret", VISITOR_A)):
        db.put(Topic(name=name, slug=name.lower().replace(" ", "-"), person_record_id=REC,
                     aliases=[], label_patterns=[], related_concepts=[],
                     scope={"demo_session_id": sid} if sid else None))
    conv = _conversation(db, sid=VISITOR_B)
    db.put(ConversationMessage(conversation_id=conv.id, user_id=USER_ID, person_record_id=REC,
                               role="user", content="q", created_at=NOW))
    db.put(ConversationMessage(conversation_id=conv.id, user_id=USER_ID, person_record_id=REC,
                               role="assistant", content="a", created_at=NOW))
    seen: dict[str, Any] = {}

    async def _call(db: Any, user: Any, prompt: Any, **kw: Any) -> Any:
        seen.update(kw["user_vars"])
        return SimpleNamespace(error=None, tool_input={"name": "x"})

    monkeypatch.setattr(convs, "call_with_tool", _call)
    monkeypatch.setattr(convs, "get_registry", lambda: SimpleNamespace(get=lambda k: k))
    await convs.suggest_topic_route(conv.id, _req(VISITOR_B), _ctx(), db)
    assert "Seeded knee" in seen["existing_topics"]
    assert "Mine" in seen["existing_topics"]
    assert "ALPHA" not in seen["existing_topics"]


async def test_demo_suggest_topic_spends_ai_budget(
    demo: None, spy: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, sid=VISITOR_A)
    for role in ("user", "assistant"):
        db.put(ConversationMessage(conversation_id=conv.id, user_id=USER_ID,
                                   person_record_id=REC, role=role, content="x",
                                   created_at=NOW))

    async def _call(*a: Any, **kw: Any) -> Any:
        assert spy.budget == 1, "LLM called before the budget check"
        return SimpleNamespace(error=None, tool_input={"name": "x"})

    monkeypatch.setattr(convs, "call_with_tool", _call)
    monkeypatch.setattr(convs, "get_registry", lambda: SimpleNamespace(get=lambda k: k))
    await convs.suggest_topic_route(conv.id, _req(VISITOR_A), _ctx(), db)
    assert spy.budget == 1


# ---------------------------------------------------------------------------
# 2. Episode-scoped chat: route


def _ep_scope(ep_id: Any) -> dict[str, Any]:
    return {"type": "episode", "episode_id": str(ep_id)}


async def test_demo_visitor_cannot_scope_chat_to_another_visitors_event(
    demo: None, spy: SimpleNamespace,
) -> None:
    db: Any = FakeDB()
    a_event = _episode(db, by="user", sid=VISITOR_A)
    with pytest.raises(HTTPException) as ei:
        await _create(db, VISITOR_B, scope=_ep_scope(a_event.id), first="what happened?")
    assert ei.value.status_code == 404
    assert db.of(Conversation) == []
    assert spy.replies == [] and spy.budget == 0


@pytest.mark.parametrize("owner", ["seeded", "own"])
async def test_demo_visitor_scopes_chat_to_seeded_or_own_event(
    demo: None, spy: SimpleNamespace, owner: str,
) -> None:
    db: Any = FakeDB()
    ev = _episode(db) if owner == "seeded" else _episode(db, by="user", sid=VISITOR_A)
    await _create(db, VISITOR_A, scope=_ep_scope(ev.id), first="what happened?")
    (row,) = db.of(Conversation)
    assert row.scope["episode_id"] == str(ev.id)
    assert len(spy.replies) == 1


async def test_demo_user_event_with_no_stamp_hidden_from_visitors(
    demo: None, spy: SimpleNamespace,
) -> None:
    db: Any = FakeDB()
    ev = _episode(db, by="user", sid=None)
    assert await _status(_create(db, VISITOR_A, scope=_ep_scope(ev.id))) == 404


@pytest.mark.parametrize("mode", ["demo", "full"])
async def test_event_on_another_record_404(
    monkeypatch: pytest.MonkeyPatch, spy: SimpleNamespace, mode: str,
) -> None:
    _use_settings(monkeypatch, demo=mode == "demo")
    db: Any = FakeDB()
    ev = _episode(db, rec=OTHER_REC)
    assert await _status(_create(db, VISITOR_A, scope=_ep_scope(ev.id), first="q")) == 404
    assert db.of(Conversation) == [] and spy.replies == []


async def test_full_mode_other_users_event_404(full: None, spy: SimpleNamespace) -> None:
    db: Any = FakeDB()
    ev = _episode(db, user_id=OTHER_USER)
    assert await _status(_create(db, None, scope=_ep_scope(ev.id), first="q")) == 404
    assert db.of(Conversation) == [] and spy.replies == []


@pytest.mark.parametrize("bad", ["not-a-uuid", None, str(uuid.uuid4())])
async def test_full_mode_bad_or_missing_event_id_404(
    full: None, spy: SimpleNamespace, bad: Any,
) -> None:
    db: Any = FakeDB()
    scope = {"type": "episode", "episode_id": bad}
    assert await _status(_create(db, None, scope=scope)) == 404
    assert db.of(Conversation) == []


async def test_full_mode_own_event_chat_unchanged(full: None, spy: SimpleNamespace) -> None:
    db: Any = FakeDB()
    ev = _episode(db, by="user")
    out = await _create(db, None, scope=_ep_scope(ev.id), first="q")
    assert out.scope == _ep_scope(ev.id)
    assert len(spy.replies) == 1


async def test_demo_message_on_conversation_scoped_to_hidden_event_404(
    demo: None, spy: SimpleNamespace, no_evidence_revision: None,
) -> None:
    """A row that predates the create check, owned by B but scoped to A's
    Event: every turn re-checks before any reply."""
    db: Any = FakeDB()
    a_event = _episode(db, by="user", sid=VISITOR_A)
    conv = _conversation(db, sid=VISITOR_B, scope=_ep_scope(a_event.id))
    code = await _status(convs.post_message_route(
        conv.id, convs.SendRequest(content="tell me"), _req(VISITOR_B), _ctx(), db,
    ))
    assert code == 404
    assert spy.replies == [] and spy.budget == 0


async def test_full_mode_message_on_other_users_event_404(
    full: None, spy: SimpleNamespace, no_evidence_revision: None,
) -> None:
    db: Any = FakeDB()
    ev = _episode(db, user_id=OTHER_USER)
    conv = _conversation(db, sid=None, scope=_ep_scope(ev.id))
    code = await _status(convs.post_message_route(
        conv.id, convs.SendRequest(content="tell me"), _req(None), _ctx(), db,
    ))
    assert code == 404 and spy.replies == []


# ---------------------------------------------------------------------------
# 2b. Episode- and topic-scoped chat: evidence builder (defense in depth)


@pytest.fixture
def no_search(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*a: Any, **k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(lc, "search_facts", _none)


async def _gather(db: Any, scope: dict[str, Any], *, sid: str | None,
                  user_id: uuid.UUID | None = USER_ID,
                  rec: uuid.UUID | None = REC) -> set[str]:
    facts, _ = await lc._gather_evidence(
        db, scope=scope, question="what happened?",
        user_id=user_id, person_record_id=rec, demo_session_id=sid,
    )
    return {f.label for f in facts}


async def test_demo_evidence_skips_another_visitors_event(demo: None, no_search: None) -> None:
    db: Any = FakeDB()
    a_event = _episode(db, by="user", sid=VISITOR_A)
    _fact_in(db, a_event, "ALPHA private procedure")
    assert await _gather(db, _ep_scope(a_event.id), sid=VISITOR_B) == set()
    assert await _gather(db, _ep_scope(a_event.id), sid=None) == set()
    assert await _gather(db, _ep_scope(a_event.id), sid=VISITOR_A) == {"ALPHA private procedure"}


async def test_demo_evidence_reads_seeded_event(demo: None, no_search: None) -> None:
    db: Any = FakeDB()
    ev = _episode(db)
    _fact_in(db, ev, "Seeded procedure")
    assert await _gather(db, _ep_scope(ev.id), sid=VISITOR_B) == {"Seeded procedure"}
    assert await _gather(db, _ep_scope(ev.id), sid=None) == {"Seeded procedure"}


async def test_evidence_skips_other_users_event(full: None, no_search: None) -> None:
    db: Any = FakeDB()
    ev = _episode(db, user_id=OTHER_USER)
    _fact_in(db, ev, "Other user's procedure")
    assert await _gather(db, _ep_scope(ev.id), sid=None) == set()
    assert await _gather(db, _ep_scope(ev.id), sid=None, user_id=OTHER_USER) == {
        "Other user's procedure",
    }


async def test_evidence_skips_event_on_another_record(full: None, no_search: None) -> None:
    db: Any = FakeDB()
    ev = _episode(db, rec=OTHER_REC)
    _fact_in(db, ev, "Other record")
    assert await _gather(db, _ep_scope(ev.id), sid=None) == set()


@pytest.mark.parametrize("missing", ["user", "record"])
async def test_evidence_fails_closed_without_user_or_record(
    full: None, no_search: None, missing: str,
) -> None:
    db: Any = FakeDB()
    ev = _episode(db)
    _fact_in(db, ev, "Any")
    got = await _gather(
        db, _ep_scope(ev.id), sid=None,
        user_id=None if missing == "user" else USER_ID,
        rec=None if missing == "record" else REC,
    )
    assert got == set()


async def test_evidence_ignores_malformed_event_id(full: None, no_search: None) -> None:
    db: Any = FakeDB()
    assert await _gather(db, {"type": "episode", "episode_id": "nope"}, sid=None) == set()


@pytest.mark.parametrize("scope", [
    {"type": "period", "period": {"from": "not-a-date"}},
    {"type": "period", "period": "2026"},
    {"type": "source", "source_ids": ["nope"]},
    {"type": "source", "source_ids": "nope"},
])
async def test_malformed_scope_gathers_nothing(
    full: None, no_search: None, scope: dict[str, Any],
) -> None:
    db: Any = FakeDB()
    assert await _gather(db, scope, sid=None) == set()
    assert isinstance(lc._scope_description(scope), str)


async def test_demo_topic_evidence_skips_another_visitors_topic(
    demo: None, no_search: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.retrieval import topics as rt
    db: Any = FakeDB()
    db.put(Topic(name="ALPHA", slug="alpha", person_record_id=REC, aliases=[],
                 label_patterns=[], related_concepts=[],
                 scope={"demo_session_id": VISITOR_A}))
    read: list[str] = []

    async def _facts_for_topic(db: Any, topic: Any, **kw: Any) -> list[Any]:
        read.append(topic.slug)
        return []

    monkeypatch.setattr(rt, "facts_for_topic", _facts_for_topic)
    scope = {"type": "topic", "topic_slug": "alpha"}
    await _gather(db, scope, sid=VISITOR_B)
    await _gather(db, scope, sid=None)
    assert read == []
    await _gather(db, scope, sid=VISITOR_A)
    assert read == ["alpha"]


async def test_reply_passes_the_conversation_stamp_to_evidence(
    demo: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """add_user_message_and_reply hands the conversation's own visitor
    stamp to the evidence builder; stop right after that call."""
    seen: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    async def _gather_spy(db: Any, **kw: Any) -> Any:
        seen.update(kw)
        raise _Stop

    async def _setting(db: Any, user: Any, key: str) -> Any:
        return "standard"

    monkeypatch.setattr(lc, "_gather_evidence", _gather_spy)
    monkeypatch.setattr(lc, "setting_effective", _setting)
    db: Any = FakeDB()
    conv = _conversation(db, sid=VISITOR_B, scope=_ep_scope(uuid.uuid4()))
    with pytest.raises(_Stop):
        await lc.add_user_message_and_reply(db, _ctx().user, conv, "q")
    assert seen["demo_session_id"] == VISITOR_B
    assert seen["user_id"] == USER_ID and seen["person_record_id"] == REC


# ---------------------------------------------------------------------------
# 3. HealthKit writes in demo mode


def _sync_body() -> Any:
    return hk.SyncRequest(
        device_id="dev", identifier="HKQuantityTypeIdentifierStepCount",
        strategy="daily_aggregate", samples=[hk.SyncSample(
            client_sample_key="agg-steps-2026-12-01", start_at=NOW, end_at=NOW, value=1.0,
        )],
    )


@pytest.fixture
def inner_spy(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def _inner(body: Any, request: Any, user: Any, ctx: Any, db: Any) -> str:
        calls.append(body.identifier)
        return "synced"

    monkeypatch.setattr(hk, "_sync_healthkit_inner", _inner)
    return calls


async def test_demo_healthkit_sync_refused_by_the_route(demo: None, inner_spy: list[Any]) -> None:
    db: Any = FakeDB()
    with pytest.raises(HTTPException) as ei:
        await hk.sync_healthkit(_sync_body(), _req(VISITOR_A), _ctx(), db)
    assert ei.value.status_code == 403
    assert "Demo mode" in ei.value.detail
    assert inner_spy == [] and db.rows == {}


async def test_demo_healthkit_deletions_refused_by_the_route(demo: None) -> None:
    db: Any = FakeDB()
    body = hk.DeletionsRequest(identifier="HKQuantityTypeIdentifierStepCount",
                               client_sample_keys=["k"])
    assert await _status(hk.post_deletions(body, _ctx(), db)) == 403


async def test_full_mode_healthkit_sync_unchanged(full: None, inner_spy: list[Any]) -> None:
    out: Any = await hk.sync_healthkit(_sync_body(), _req(None), _ctx(), FakeDB())  # type: ignore[arg-type]
    assert out == "synced"
    assert inner_spy == ["HKQuantityTypeIdentifierStepCount"]


async def test_full_mode_healthkit_deletions_unchanged(full: None) -> None:
    body = hk.DeletionsRequest(identifier="HKQuantityTypeIdentifierStepCount",
                               client_sample_keys=["k"])
    calls: list[Any] = []

    class _DB:
        async def execute(self, stmt: Any) -> Any:
            calls.append(stmt)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

        async def commit(self) -> None:
            calls.append("commit")

    out = await hk.post_deletions(body, _ctx(), _DB())  # type: ignore[arg-type]
    assert out.tombstoned == 0
    assert len(calls) == 2 and calls[-1] == "commit"


def _hk_write_paths() -> list[str]:
    from ownchart.tests.conftest import iter_api_routes
    out = []
    for path, r in iter_api_routes(app_main.app):  # type: ignore[no-untyped-call]
        methods: set[str] = getattr(r, "methods", set()) or set()
        if path.startswith("/api/healthkit") and methods & {"POST", "PUT", "PATCH", "DELETE"}:
            out.append(path)
    return out


def test_every_healthkit_write_route_is_outside_the_demo_allowlist() -> None:
    paths = _hk_write_paths()
    assert set(paths) == {"/api/healthkit/sync", "/api/healthkit/sync/deletions"}, paths
    for p in paths:
        assert not any(p.startswith(a) for a in app_main._DEMO_WRITE_ALLOWED_PREFIXES), p


@pytest.mark.parametrize("path", ["/api/healthkit/sync", "/api/healthkit/sync/deletions"])
def test_demo_middleware_refuses_healthkit_writes(
    monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    from fastapi.testclient import TestClient
    monkeypatch.setattr(app_main.settings, "demo_mode", True)
    r = TestClient(app_main.app).post(path, json={}, cookies={ds.DEMO_SESSION_COOKIE: VISITOR_A})
    assert r.status_code == 403
    assert "Demo mode" in r.json()["detail"]
