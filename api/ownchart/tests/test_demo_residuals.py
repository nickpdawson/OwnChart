"""Demo-visitor isolation residuals from the #101 review (ownchart#102).

  1. Event detail, save-as-event, attach-to-Event and EI candidates
     treat an unstamped conversation as nobody's (``demo_session_owns``),
     not as seeded. Nothing seeds conversations.
  2. ``POST /api/ask`` without the visitor cookie is refused (403) before
     any AI budget is spent or any conversation is written.
  3. The 24h demo purge also deletes visitor-saved dossiers
     (``topics.scope->>'demo_session_id'`` set). Seeded dossiers stay.
  4. Two concurrent save-as-topic calls with the same name: the loser
     re-reads the winner and returns ``conflict=true`` instead of a 500.
  5. ``routes/topics.py`` writes carry their own demo guards, so they stay
     safe if the read-only middleware ever lets ``/api/topics`` through.
  6. A dossier lists only this visitor's conversations, and
     ``POST /api/conversations`` with a topic scope 404s unless the topic
     is on the active record and (in demo) seeded or the visitor's own.
  7. ``_gather_evidence`` ignores a non-string ``topic_slug``.

Handlers run for real against the in-memory ``FakeDB`` sessions of
``test_demo_chat_hk_isolation`` and ``test_episodes_demo_gate``, which
evaluate each statement's WHERE clause, so a dropped filter fails here.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import operators
from sqlalchemy.sql.dml import Delete
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList

from ownchart import main as app_main
from ownchart.canonical import episode_intelligence as planner
from ownchart.core import demo_data_seed as dds
from ownchart.core import demo_session as ds
from ownchart.llm import conversations as lc
from ownchart.models.audit_event import AuditEvent
from ownchart.models.conversation import Conversation
from ownchart.models.episode import Episode, EpisodeMember
from ownchart.models.topic import Topic
from ownchart.models.user import User
from ownchart.routes import ask as ask_mod
from ownchart.routes import conversations as convs
from ownchart.routes import episodes as eps
from ownchart.routes import topics as tp
from ownchart.tests import test_demo_chat_hk_isolation as hi
from ownchart.tests import test_episodes_demo_gate as eg

VISITOR_A = "a" * 32
VISITOR_B = "b" * 32
REC = hi.REC
OTHER_REC = hi.OTHER_REC
NOW = hi.NOW

# SQL the topics routes add, taught to the shared FakeDB evaluator.
hi._KNOWN_TEXT.update({
    "scope->>'topic_slug' = :slug": lambda r, p: (
        (r.scope or {}).get("topic_slug") == p["slug"]
    ),
    "conversations.scope->>'demo_session_id' = :dsid": lambda r, p: (
        (r.scope or {}).get("demo_session_id") == p["dsid"]
    ),
})


# ---------------------------------------------------------------------------
# Settings, requests, helpers


def _use_settings(monkeypatch: pytest.MonkeyPatch, demo: bool) -> None:
    s = SimpleNamespace(
        demo_mode=demo, env="test", debug_payloads=False,
        demo_user_email="demo@ownchart.me",
    )
    for mod in (ds, convs, lc, tp, eps, planner, dds):
        monkeypatch.setattr(mod, "get_settings", lambda s=s: s, raising=False)


@pytest.fixture
def demo(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, demo=True)


@pytest.fixture
def full(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_settings(monkeypatch, demo=False)


class _Reached(Exception):
    """Raised by a stub to prove a handler got past its guards."""


def _req(sid: str | None) -> Any:
    return hi._req(sid)


def _ctx(rec: uuid.UUID = REC) -> Any:
    return hi._ctx(rec=rec)


async def _status(coro: Any) -> int:
    try:
        await coro
    except HTTPException as e:
        return e.status_code
    except _Reached:
        return 299
    return 200


def _topic(db: Any, slug: str, *, sid: str | None = None,
           rec: uuid.UUID = REC, name: str | None = None) -> Topic:
    t = db.put(Topic(
        name=name or slug.replace("-", " ").title(), slug=slug, person_record_id=rec,
        aliases=[], label_patterns=[], related_concepts=[],
        scope={"demo_session_id": sid} if sid is not None else None,
        created_by=hi.USER_ID,
    ))
    assert isinstance(t, Topic)
    return t


def _topic_conv(db: Any, slug: str, *, sid: str | None, title: str = "t",
                kind: str = "dossier_followup") -> Conversation:
    c = hi._conversation(db, sid=sid, scope={"type": "topic", "topic_slug": slug})
    c.title = title
    c.kind = kind
    return c


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    rec = SimpleNamespace(budget=0)

    async def _budget(request: Any) -> None:
        rec.budget += 1

    monkeypatch.setattr(convs, "enforce_demo_ai_budget", _budget)
    return rec


# ---------------------------------------------------------------------------
# 1. Event routes: an unstamped conversation is nobody's


async def test_demo_event_detail_hides_unstamped_conversations(demo: None) -> None:
    db: Any = eg.FakeDB()
    fact_id = uuid.uuid4()
    ev = eg._episode(db, "Seeded", primary_fact_id=fact_id)
    unstamped_member = eg._conversation(db, "no stamp, member")
    eg._conversation(db, "no stamp, anchor", anchor=fact_id)
    own = eg._conversation(db, "A asks", sid=VISITOR_A, anchor=fact_id)
    eg._member(db, ev, unstamped_member.id, "conversation")
    out = await eps.get_episode_route(ev.id, eg._req(VISITOR_A), eg.CTX, db)
    assert {c.id for c in out.related_conversations} == {str(own.id)}
    # A visitor with no cookie sees none of them.
    out = await eps.get_episode_route(ev.id, eg._req(None), eg.CTX, db)
    assert out.related_conversations == []


async def test_full_mode_event_detail_lists_unstamped_conversations(full: None) -> None:
    db: Any = eg.FakeDB()
    fact_id = uuid.uuid4()
    ev = eg._episode(db, "Seeded", primary_fact_id=fact_id)
    member = eg._conversation(db, "member")
    anchor = eg._conversation(db, "anchor", anchor=fact_id)
    eg._member(db, ev, member.id, "conversation")
    out = await eps.get_episode_route(ev.id, eg._req(None), eg.CTX, db)
    assert {c.id for c in out.related_conversations} == {str(member.id), str(anchor.id)}


async def test_demo_save_unstamped_conversation_as_event_404(demo: None) -> None:
    db: Any = eg.FakeDB()
    conv = eg._conversation(db, "no stamp")
    code = await _status(eps.save_conversation_as_event_route(
        conv.id, eps.SaveAsEventRequest(title="x"), eg._req(VISITOR_A), eg.CTX, db))
    assert code == 404
    assert db.of(Episode) == []


async def test_demo_save_as_event_without_cookie_403_before_lookup(demo: None) -> None:
    db: Any = eg.FakeDB()
    conv = eg._conversation(db, "A's chat", sid=VISITOR_A)
    code = await _status(eps.save_conversation_as_event_route(
        conv.id, eps.SaveAsEventRequest(title="x"), eg._req(None), eg.CTX, db))
    assert code == 403
    assert db.of(Episode) == []


async def test_demo_save_own_conversation_as_event_stamps_visitor(demo: None) -> None:
    db: Any = eg.FakeDB()
    conv = eg._conversation(db, "A's chat", sid=VISITOR_A)
    out = await eps.save_conversation_as_event_route(
        conv.id, eps.SaveAsEventRequest(title="Knee"), eg._req(VISITOR_A), eg.CTX, db)
    ep = db.rows[Episode][uuid.UUID(out.episode_id)]
    assert ep.payload["demo_session_id"] == VISITOR_A


async def test_full_mode_save_unstamped_conversation_as_event(full: None) -> None:
    db: Any = eg.FakeDB()
    conv = eg._conversation(db, "chat")
    out = await eps.save_conversation_as_event_route(
        conv.id, eps.SaveAsEventRequest(title="Knee"), eg._req(None), eg.CTX, db)
    assert "demo_session_id" not in (db.rows[Episode][uuid.UUID(out.episode_id)].payload or {})


async def test_demo_attach_unstamped_conversation_to_own_event_404(demo: None) -> None:
    db: Any = eg.FakeDB()
    own = eg._episode(db, "Mine", by="user", sid=VISITOR_A)
    conv = eg._conversation(db, "no stamp")
    code = await _status(eps.attach_conversation_to_episode_route(
        own.id, eps.AttachConversationRequest(conversation_id=conv.id),
        eg._req(VISITOR_A), eg.CTX, db))
    assert code == 404
    assert db.of(EpisodeMember) == []


async def test_demo_attach_own_conversation_to_own_event(demo: None) -> None:
    db: Any = eg.FakeDB()
    own = eg._episode(db, "Mine", by="user", sid=VISITOR_A)
    conv = eg._conversation(db, "A's", sid=VISITOR_A)
    code = await _status(eps.attach_conversation_to_episode_route(
        own.id, eps.AttachConversationRequest(conversation_id=conv.id),
        eg._req(VISITOR_A), eg.CTX, db))
    assert code == 200
    assert [m.subject_id for m in db.of(EpisodeMember)] == [conv.id]


async def test_demo_candidate_from_unstamped_conversation_404(demo: None) -> None:
    db: Any = eg.FakeDB()
    cand = eg._candidate(db, eg._conversation(db, "no stamp EI"))
    own = eg._episode(db, "Mine", by="user", sid=VISITOR_A)
    assert await _status(eps.promote_candidate_route(
        cand.id, eg._req(VISITOR_A), None, eg.CTX, db)) == 404
    assert await _status(eps.attach_candidate_to_episode_route(
        own.id, cand.id, eg._req(VISITOR_A), eg.CTX, db)) == 404
    assert cand.disposition == "pending"


async def test_full_mode_candidate_from_unstamped_conversation(full: None) -> None:
    db: Any = eg.FakeDB()
    cand = eg._candidate(db, eg._conversation(db, "EI"))
    out = await eps.promote_candidate_route(cand.id, eg._req(None), None, eg.CTX, db)
    assert uuid.UUID(out.id) in db.rows[Episode]
    assert cand.disposition == "accepted"


# ---------------------------------------------------------------------------
# 2. /api/ask without the visitor cookie


@pytest.fixture
def ask_spy(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Budget charge stops the handler, so nothing past it runs."""
    rec = SimpleNamespace(budget=0)

    async def _budget(request: Any) -> None:
        rec.budget += 1
        raise _Reached

    monkeypatch.setattr(ask_mod, "enforce_demo_ai_budget", _budget)
    return rec


@pytest.mark.parametrize("cookie", [None, ""])
async def test_demo_ask_without_cookie_403_no_budget_no_row(
    demo: None, ask_spy: SimpleNamespace, cookie: str | None,
) -> None:
    db: Any = hi.FakeDB()
    code = await _status(ask_mod.ask(
        ask_mod.AskRequest(question="what about my knee?"), _req(cookie), _ctx(), db))
    assert code == 403
    assert ask_spy.budget == 0
    assert db.of(Conversation) == []


async def test_demo_ask_with_cookie_reaches_budget(demo: None, ask_spy: SimpleNamespace) -> None:
    db: Any = hi.FakeDB()
    code = await _status(ask_mod.ask(
        ask_mod.AskRequest(question="what about my knee?"), _req(VISITOR_A), _ctx(), db))
    assert code == 299
    assert ask_spy.budget == 1


async def test_full_mode_ask_without_cookie_reaches_budget(
    full: None, ask_spy: SimpleNamespace,
) -> None:
    db: Any = hi.FakeDB()
    code = await _status(ask_mod.ask(
        ask_mod.AskRequest(question="what about my knee?"), _req(None), _ctx(), db))
    assert code == 299
    assert ask_spy.budget == 1


async def test_demo_ask_self_harm_answer_needs_no_cookie(
    demo: None, ask_spy: SimpleNamespace,
) -> None:
    """The crisis response is free and writes nothing; never gate it."""
    db: Any = hi.FakeDB()
    out = await ask_mod.ask(
        ask_mod.AskRequest(question="I want to kill myself"), _req(None), _ctx(), db)
    assert out.safety_response
    assert ask_spy.budget == 0
    assert db.of(Conversation) == []


# ---------------------------------------------------------------------------
# 3. 24h purge deletes visitor dossiers


class _PurgeDB(hi.FakeDB):
    """FakeDB that also runs DELETE statements, with ``<`` support."""

    def __init__(self) -> None:
        super().__init__()
        self.deleted: dict[type, list[Any]] = {}
        self.statements: list[Any] = []

    def _match(self, clause: Any, row: Any) -> bool:
        if isinstance(clause, BooleanClauseList) and clause.operator is operators.and_:
            return all(self._match(c, row) for c in clause.clauses)
        if isinstance(clause, BinaryExpression) and clause.operator is operators.lt:
            left = hi._value(clause.left, row)
            right = hi._value(clause.right, row)
            return left is not None and right is not None and left < right
        return hi._matches(clause, row)

    async def execute(self, stmt: Any) -> Any:
        if isinstance(stmt, Delete):
            self.statements.append(stmt)
            cls = stmt.entity_description["entity"]
            gone = [r for r in self.of(cls) if self._match(stmt.whereclause, r)]
            for r in gone:
                del self.rows[cls][r.id]
            self.deleted.setdefault(cls, []).extend(gone)
            return SimpleNamespace(rowcount=len(gone))
        return await super().execute(stmt)


def _purge_fixture() -> tuple[_PurgeDB, dict[str, Topic]]:
    db = _PurgeDB()
    demo_user = db.put(User(email="demo@ownchart.me", display_name="Demo"))
    old = NOW - timedelta(hours=30)
    fresh = datetime.now(UTC)
    rows = {
        "old_visitor": _topic(db, "old-visitor", sid=VISITOR_A),
        "fresh_visitor": _topic(db, "fresh-visitor", sid=VISITOR_B),
        "old_seeded": _topic(db, "old-seeded"),
        "old_other_user": _topic(db, "old-other-user", sid=VISITOR_A),
    }
    for t in rows.values():
        t.created_by = demo_user.id
        t.created_at = old
    rows["fresh_visitor"].created_at = fresh
    rows["old_other_user"].created_by = uuid.uuid4()
    return db, rows


async def test_demo_purge_deletes_old_visitor_topics_only(demo: None) -> None:
    db: Any
    db, rows = _purge_fixture()
    out = await dds.purge_stale_demo_state_if_needed(db)
    assert out["topics"] == 1
    left = {t.slug for t in db.of(Topic)}
    assert left == {"fresh-visitor", "old-seeded", "old-other-user"}
    assert [t.slug for t in db.deleted[Topic]] == ["old-visitor"]


async def test_full_mode_purge_touches_no_topic(full: None) -> None:
    db: Any
    db, _rows = _purge_fixture()
    out = await dds.purge_stale_demo_state_if_needed(db)
    assert out == {"conversations": 0, "episodes": 0, "topics": 0}
    assert len(db.of(Topic)) == 4


async def test_purge_topic_delete_sql_targets_the_visitor_stamp(demo: None) -> None:
    """The live-PG shape: the JSONB stamp, not the whole scope column."""
    db: Any
    db, _rows = _purge_fixture()
    await dds.purge_stale_demo_state_if_needed(db)
    (stmt,) = [s for s in db.statements if s.table.name == "topics"]
    pg: Any = PGDialect  # untyped constructor
    compiled = stmt.compile(dialect=pg())
    sql = str(compiled)
    assert "(topics.scope ->> %(scope_1)s) IS NOT NULL" in sql
    assert compiled.params["scope_1"] == "demo_session_id"
    assert "topics.created_by = " in sql
    assert "topics.created_at < " in sql


# ---------------------------------------------------------------------------
# 4. save-as-topic race on the unique index


class _RacingDB(hi.FakeDB):
    """The Topic insert loses a race: another request commits a topic
    with the same slug (or name) between the pre-check and the flush."""

    def __init__(self, winner: dict[str, Any]) -> None:
        super().__init__()
        self.winner = winner
        self.pending: Topic | None = None
        self.raised = 0

    def add(self, obj: Any) -> None:
        if isinstance(obj, Topic) and self.raised == 0:
            self.pending = obj
            return
        super().add(obj)

    async def flush(self) -> None:
        if self.pending is not None:
            self.pending = None
            self.raised += 1
            _topic(self, **self.winner)
            raise IntegrityError("INSERT INTO topics", {}, Exception("duplicate key"))


def _save(db: Any, conv: Conversation, sid: str | None, name: str = "Left knee") -> Any:
    return convs.save_as_topic_route(
        conv.id, convs.SaveAsTopicBody(name=name), _req(sid), _ctx(), db,
    )


async def test_demo_save_as_topic_race_with_own_save_returns_conflict(demo: None) -> None:
    db = _RacingDB({"slug": "left-knee", "sid": VISITOR_A})
    conv = hi._conversation(db, sid=VISITOR_A)
    out = await _save(db, conv, VISITOR_A)
    assert db.raised == 1
    assert out.conflict is True
    (winner,) = db.of(Topic)
    assert out.topic_id == str(winner.id)
    assert conv.scope == {"type": "topic", "topic_slug": "left-knee",
                          "demo_session_id": VISITOR_A}


async def test_demo_save_as_topic_race_with_other_visitor_409(demo: None) -> None:
    db = _RacingDB({"slug": "left-knee", "sid": VISITOR_B})
    conv = hi._conversation(db, sid=VISITOR_A)
    before = dict(conv.scope)
    code = await _status(_save(db, conv, VISITOR_A))
    assert code == 409
    assert conv.scope == before


async def test_demo_save_as_topic_name_taken_by_seeded_409(demo: None) -> None:
    """Seeded "Left knee" exists: the visitor's topic gets a suffixed slug,
    then its name hits the (record, name) unique index. 409, not 500."""
    db = _RacingDB({"slug": "other-slug", "name": "Left knee"})
    _topic(db, "left-knee", name="Left knee")
    conv = hi._conversation(db, sid=VISITOR_A)
    before = dict(conv.scope)
    code = await _status(_save(db, conv, VISITOR_A))
    assert code == 409
    assert conv.scope == before


async def test_full_mode_save_as_topic_race_returns_conflict(full: None) -> None:
    db = _RacingDB({"slug": "left-knee"})
    conv = hi._conversation(db, sid=None)
    out = await _save(db, conv, None)
    assert out.conflict is True
    assert conv.scope == {"type": "topic", "topic_slug": "left-knee"}
    assert conv.kind == "dossier_followup"


async def test_save_as_topic_without_race_creates_topic(full: None) -> None:
    db: Any = hi.FakeDB()
    conv = hi._conversation(db, sid=None)
    out = await _save(db, conv, None)
    assert out.conflict is False
    assert [t.slug for t in db.of(Topic)] == ["left-knee"]


# ---------------------------------------------------------------------------
# 5. topics.py write routes carry their own demo guards


def test_topic_writes_are_still_outside_the_demo_allowlist() -> None:
    assert not any(
        "/api/topics".startswith(p) for p in app_main._DEMO_WRITE_ALLOWED_PREFIXES
    )


@pytest.fixture
def no_topic_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop brief / follow-up handlers at their first retrieval call."""
    async def _stop(*a: Any, **k: Any) -> list[Any]:
        raise _Reached

    monkeypatch.setattr(tp, "facts_for_topic", _stop)


def _brief(db: Any, slug: str, sid: str | None) -> Any:
    return tp.generate_exec_brief(slug, _req(sid), _ctx(), db)


def _followup(db: Any, slug: str, sid: str | None, q: str = "how is it?") -> Any:
    return tp.ask_followup(slug, tp.FollowupRequest(question=q), _req(sid), _ctx(), db)


@pytest.mark.parametrize("call", [_brief, _followup])
async def test_demo_seeded_dossier_brief_and_thread_read_only(
    demo: None, no_topic_facts: None, call: Any,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    assert await _status(call(db, "knee", VISITOR_A)) == 403
    assert await _status(call(db, "knee", None)) == 403


@pytest.mark.parametrize("call", [_brief, _followup])
async def test_demo_other_visitors_dossier_brief_and_thread_404(
    demo: None, no_topic_facts: None, call: Any,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee", sid=VISITOR_B)
    assert await _status(call(db, "knee", VISITOR_A)) == 404


@pytest.mark.parametrize("call", [_brief, _followup])
async def test_demo_own_dossier_brief_and_thread_allowed(
    demo: None, no_topic_facts: None, call: Any,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee", sid=VISITOR_A)
    assert await _status(call(db, "knee", VISITOR_A)) == 299
    # Without the cookie the owner's dossier is not even resolvable.
    assert await _status(call(db, "knee", None)) == 404


@pytest.mark.parametrize("call", [_brief, _followup])
async def test_full_mode_brief_and_thread_unchanged(
    full: None, no_topic_facts: None, call: Any,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    assert await _status(call(db, "knee", None)) == 299


async def test_demo_self_harm_followup_on_seeded_dossier_writes_nothing(demo: None) -> None:
    from ownchart.models.brief_message import BriefMessage
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    code = await _status(_followup(db, "knee", VISITOR_A, q="I want to kill myself"))
    assert code == 403
    assert db.of(BriefMessage) == []


def _create_topic(db: Any, sid: str | None, name: str = "Left knee") -> Any:
    return tp.create_topic(tp.CreateTopic(name=name), _req(sid), _ctx(), db)


async def test_demo_create_topic_without_cookie_403(demo: None) -> None:
    db: Any = hi.FakeDB()
    assert await _status(_create_topic(db, None)) == 403
    assert db.of(Topic) == []


async def test_demo_create_topic_stamps_visitor(demo: None) -> None:
    db: Any = hi.FakeDB()
    out = await _create_topic(db, VISITOR_A)
    (t,) = db.of(Topic)
    assert t.scope == {"demo_session_id": VISITOR_A}
    assert out.slug == "left-knee"


@pytest.mark.parametrize("owner", [None, VISITOR_B])
async def test_demo_create_topic_collision_does_not_echo_slug(
    demo: None, owner: str | None,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "left-knee", sid=owner)
    try:
        await _create_topic(db, VISITOR_A)
    except HTTPException as e:
        assert e.status_code == 409
        assert "left-knee" not in str(e.detail)
    else:
        raise AssertionError("expected 409")
    assert len(db.of(Topic)) == 1


async def test_full_mode_create_topic_unchanged(full: None) -> None:
    db: Any = hi.FakeDB()
    await _create_topic(db, None)
    (t,) = db.of(Topic)
    assert t.scope is None
    try:
        await _create_topic(db, None)
    except HTTPException as e:
        assert e.status_code == 409
        assert "left-knee" in str(e.detail)
    else:
        raise AssertionError("expected 409")


def _topic_conversation(db: Any, slug: str, sid: str | None) -> Any:
    return tp.get_or_create_topic_conversation(slug, _req(sid), _ctx(), db)


async def test_demo_topic_conversation_without_cookie_403(demo: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    assert await _status(_topic_conversation(db, "knee", None)) == 403
    assert db.of(Conversation) == []


async def test_demo_topic_conversation_never_reuses_another_visitors_thread(
    demo: None,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    b_conv = _topic_conv(db, "knee", sid=VISITOR_B)
    unstamped = _topic_conv(db, "knee", sid=None)
    out = await _topic_conversation(db, "knee", VISITOR_A)
    assert out.created is True
    assert out.conversation_id not in {str(b_conv.id), str(unstamped.id)}
    new = db.rows[Conversation][uuid.UUID(out.conversation_id)]
    assert new.scope == {"type": "topic", "topic_slug": "knee",
                         "demo_session_id": VISITOR_A}
    # Second call reuses the visitor's own thread.
    again = await _topic_conversation(db, "knee", VISITOR_A)
    assert again.created is False
    assert again.conversation_id == out.conversation_id


async def test_demo_topic_conversation_on_other_visitors_dossier_404(demo: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee", sid=VISITOR_B)
    assert await _status(_topic_conversation(db, "knee", VISITOR_A)) == 404
    assert db.of(Conversation) == []


async def test_full_mode_topic_conversation_unchanged(full: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    existing = _topic_conv(db, "knee", sid=None)
    out = await _topic_conversation(db, "knee", None)
    assert out.created is False
    assert out.conversation_id == str(existing.id)


def _attach(db: Any, slug: str, conv: Conversation, sid: str | None) -> Any:
    return tp.attach_conversation_to_topic_route(
        slug, tp.AttachConversationToTopicRequest(conversation_id=conv.id),
        _req(sid), _ctx(), db,
    )


@pytest.mark.parametrize("conv_sid", [None, VISITOR_B])
async def test_demo_attach_conversation_not_owned_404(demo: None, conv_sid: str | None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    conv = hi._conversation(db, sid=conv_sid)
    before = dict(conv.scope)
    assert await _status(_attach(db, "knee", conv, VISITOR_A)) == 404
    assert conv.scope == before
    assert db.of(AuditEvent) == []


async def test_demo_attach_without_cookie_403(demo: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    conv = hi._conversation(db, sid=VISITOR_A)
    assert await _status(_attach(db, "knee", conv, None)) == 403


async def test_demo_attach_to_other_visitors_dossier_404(demo: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee", sid=VISITOR_B)
    conv = hi._conversation(db, sid=VISITOR_A)
    before = dict(conv.scope)
    assert await _status(_attach(db, "knee", conv, VISITOR_A)) == 404
    assert conv.scope == before


async def test_demo_attach_own_conversation_keeps_the_stamp(demo: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    conv = hi._conversation(db, sid=VISITOR_A)
    out = await _attach(db, "knee", conv, VISITOR_A)
    assert out.already_attached is False
    assert conv.scope["topic_slug"] == "knee"
    assert conv.scope["demo_session_id"] == VISITOR_A
    assert ds.demo_session_owns(conv.scope, _req(VISITOR_A))
    assert not ds.demo_session_owns(conv.scope, _req(VISITOR_B))


async def test_full_mode_attach_unchanged(full: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    conv = hi._conversation(db, sid=None)
    out = await _attach(db, "knee", conv, None)
    assert out.already_attached is False
    assert "demo_session_id" not in conv.scope
    assert conv.scope["topic_slug"] == "knee"
    assert len(db.of(AuditEvent)) == 1


# ---------------------------------------------------------------------------
# 6. Dossier conversation list + topic-scoped chat create


def _list(db: Any, slug: str, sid: str | None) -> Any:
    return tp.list_topic_conversations(slug, _req(sid), _ctx(), db)


async def test_demo_dossier_lists_only_this_visitors_conversations(demo: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    a = _topic_conv(db, "knee", sid=VISITOR_A, title="A's question")
    _topic_conv(db, "knee", sid=VISITOR_B, title="B's private question")
    _topic_conv(db, "knee", sid=None, title="unstamped")
    titles = [r.title for r in await _list(db, "knee", VISITOR_A)]
    assert titles == ["A's question"]
    assert [r.id for r in await _list(db, "knee", VISITOR_A)] == [str(a.id)]
    assert await _list(db, "knee", None) == []


async def test_full_mode_dossier_lists_every_conversation(full: None) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    _topic_conv(db, "knee", sid=None, title="one")
    _topic_conv(db, "knee", sid=None, title="two")
    assert {r.title for r in await _list(db, "knee", None)} == {"one", "two"}


def _create(db: Any, sid: str | None, scope: dict[str, Any], *, rec: uuid.UUID = REC) -> Any:
    body = convs.CreateRequest(kind="ask", scope=scope, title="My private worry")
    tasks: Any = hi._Tasks()
    return convs.create_conversation_route(body, tasks, _req(sid), _ctx(rec), db)


async def test_demo_topic_chat_on_another_visitors_dossier_404(
    demo: None, spy: SimpleNamespace,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "b-knee", sid=VISITOR_B)
    code = await _status(_create(db, VISITOR_A, {"type": "topic", "topic_slug": "b-knee"}))
    assert code == 404
    assert db.of(Conversation) == []
    assert spy.budget == 0


@pytest.mark.parametrize("owner", [None, VISITOR_A])
async def test_demo_topic_chat_on_seeded_or_own_dossier_is_stamped(
    demo: None, spy: SimpleNamespace, owner: str | None,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee", sid=owner)
    out = await _create(db, VISITOR_A, {"type": "topic", "topic_slug": "knee"})
    assert out.scope["demo_session_id"] == VISITOR_A
    # The seeded dossier's list shows it to its creator only.
    assert [r.id for r in await _list(db, "knee", VISITOR_A)] == [out.id]
    if owner is None:
        assert await _list(db, "knee", VISITOR_B) == []


@pytest.mark.parametrize("slug", ["no-such-topic", ["knee"], {"x": 1}, "", None, 7])
async def test_topic_chat_on_missing_or_malformed_slug_404(
    full: None, spy: SimpleNamespace, slug: Any,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    code = await _status(_create(db, None, {"type": "topic", "topic_slug": slug}))
    assert code == 404
    assert db.of(Conversation) == []


async def test_full_mode_topic_chat_on_another_records_dossier_404(
    full: None, spy: SimpleNamespace,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee", rec=OTHER_REC)
    code = await _status(_create(db, None, {"type": "topic", "topic_slug": "knee"}))
    assert code == 404
    assert db.of(Conversation) == []


async def test_full_mode_topic_chat_on_own_dossier_unchanged(
    full: None, spy: SimpleNamespace,
) -> None:
    db: Any = hi.FakeDB()
    _topic(db, "knee")
    out = await _create(db, None, {"type": "topic", "topic_slug": "knee"})
    assert out.scope == {"type": "topic", "topic_slug": "knee"}


async def test_whole_record_chat_needs_no_topic(demo: None, spy: SimpleNamespace) -> None:
    db: Any = hi.FakeDB()
    out = await _create(db, VISITOR_A, {"type": "whole_record"})
    assert out.scope["demo_session_id"] == VISITOR_A


# ---------------------------------------------------------------------------
# 7. Evidence builder ignores a non-string topic_slug


class _NoTopicQueryDB(hi.FakeDB):
    def __init__(self) -> None:
        super().__init__()
        self.topic_queries = 0

    async def execute(self, stmt: Any) -> Any:
        descs = getattr(stmt, "column_descriptions", None) or []
        if descs and descs[0].get("entity") is Topic:
            self.topic_queries += 1
        return await super().execute(stmt)


@pytest.mark.parametrize("slug", [["knee"], {"slug": "knee"}, 7, True])
async def test_evidence_ignores_non_string_topic_slug(
    full: None, monkeypatch: pytest.MonkeyPatch, slug: Any,
) -> None:
    async def _none(*a: Any, **k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(lc, "search_facts", _none)
    db: Any = _NoTopicQueryDB()
    _topic(db, "knee")
    facts, _ = await lc._gather_evidence(
        db, scope={"type": "topic", "topic_slug": slug}, question="q",
        user_id=hi.USER_ID, person_record_id=REC, demo_session_id=None,
    )
    assert facts == []
    assert db.topic_queries == 0


async def test_evidence_reads_a_string_topic_slug(
    full: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.retrieval import topics as rt

    async def _none(*a: Any, **k: Any) -> list[Any]:
        return []

    read: list[str] = []

    async def _facts_for_topic(db: Any, topic: Any, **kw: Any) -> list[Any]:
        read.append(topic.slug)
        return []

    monkeypatch.setattr(lc, "search_facts", _none)
    monkeypatch.setattr(rt, "facts_for_topic", _facts_for_topic)
    db: Any = _NoTopicQueryDB()
    _topic(db, "knee")
    await lc._gather_evidence(
        db, scope={"type": "topic", "topic_slug": "knee"}, question="q",
        user_id=hi.USER_ID, person_record_id=REC, demo_session_id=None,
    )
    assert db.topic_queries == 1
    assert read == ["knee"]
