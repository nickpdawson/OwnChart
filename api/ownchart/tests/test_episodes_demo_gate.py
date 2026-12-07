"""Demo-session isolation for /api/episodes (ownchart#96).

Every demo visitor signs in as the same user, so the user-id check alone
let visitor A merge, rename or re-alias a seeded Event for everyone, and
reach visitor B's saved Events by id. The rules pinned here:

  - Seeded Events (no ``payload.demo_session_id``) are readable by every
    visitor and writable by none: 403.
  - A visitor's saved Event is visible and writable only with that
    visitor's cookie; anyone else gets 404, never a hint it exists.
  - Merge checks both Events.
  - The Events list and /recent hide merged rows the way Home does.
  - Outside demo mode nothing changes.

The handlers run for real against ``FakeDB``, an in-memory session that
evaluates each statement's actual WHERE clause, so a filter that is
dropped or loosened fails here.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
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

from ownchart.core import demo_session as ds
from ownchart.models.conversation import Conversation, ConversationMessage
from ownchart.models.episode import Episode, EpisodeMember
from ownchart.models.extracted_fact import ExtractedFact
from ownchart.models.sensemaking_candidate import SensemakingCandidate
from ownchart.models.sensemaking_job import SensemakingJob
from ownchart.routes import episodes as eps
from ownchart.routes.home_ai import _not_merged_clause

USER_ID = uuid.uuid4()
RECORD_ID = uuid.uuid4()
VISITOR_A = "a" * 32
VISITOR_B = "b" * 32
NOW = datetime(2026, 12, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# In-memory session


_KNOWN_TEXT = {
    "(episodes.created_by != 'user' "
    "OR episodes.payload->>'demo_session_id' = :dsid)": lambda r, p: (
        r.created_by != "user"
        or (r.payload or {}).get("demo_session_id") == p["dsid"]
    ),
    "episodes.created_by != 'user'": lambda r, p: r.created_by != "user",
    "conversations.scope->>'anchor_fact_id' = :afid": lambda r, p: (
        (r.scope or {}).get("anchor_fact_id") == p["afid"]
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
        if op is operators.eq:
            return bool(left == right)
        if op is operators.ne:
            # SQL: NULL != x is NULL, i.e. not matched.
            return left is not None and left != right
        if op is operators.in_op:
            return left in right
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
        row = self._rows[0]
        return row if self._entity else row[0]


class FakeDB:
    def __init__(self) -> None:
        self.rows: dict[type, dict[uuid.UUID, Any]] = {}
        self.commits = 0

    def put(self, obj: Any) -> Any:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.rows.setdefault(type(obj), {})[obj.id] = obj
        return obj

    def add(self, obj: Any) -> None:
        self.put(obj)

    async def get(self, cls: type, key: Any) -> Any:
        return self.rows.get(cls, {}).get(key)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    async def execute(self, stmt: Any) -> _Result:
        descs = stmt.column_descriptions
        cls = descs[0]["entity"]
        whole = len(descs) == 1 and descs[0]["expr"] is cls
        found = [
            r for r in self.rows.get(cls, {}).values()
            if _matches(stmt.whereclause, r)
        ]
        limit = stmt._limit
        if limit is not None:
            found = found[:limit]
        if whole:
            return _Result(found, entity=True)
        return _Result(
            [tuple(getattr(r, d["name"]) for d in descs) for r in found],
            entity=False,
        )

    def of(self, cls: type) -> list[Any]:
        return list(self.rows.get(cls, {}).values())


# ---------------------------------------------------------------------------
# Fixtures


def _req(sid: str | None) -> Any:
    cookies = {ds.DEMO_SESSION_COOKIE: sid} if sid is not None else {}
    return SimpleNamespace(cookies=cookies, client=None, headers={})


_NO_TASKS: Any = SimpleNamespace(add_task=lambda *a, **k: None)
CTX: Any = SimpleNamespace(user=SimpleNamespace(id=USER_ID), active_record_id=RECORD_ID)


@pytest.fixture
def demo(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(demo_mode=True, env="test", debug_payloads=False)
    monkeypatch.setattr(eps, "get_settings", lambda: settings)
    monkeypatch.setattr(ds, "get_settings", lambda: settings)


@pytest.fixture
def full(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(demo_mode=False, env="test", debug_payloads=False)
    monkeypatch.setattr(eps, "get_settings", lambda: settings)
    monkeypatch.setattr(ds, "get_settings", lambda: settings)


def _episode(
    db: Any, title: str, *, by: str = "llm", sid: str | None = None,
    aliases: Iterable[str] = (), merged_into: uuid.UUID | None = None,
    primary_fact_id: uuid.UUID | None = None,
) -> Any:
    payload: dict[str, Any] = {"demo_session_id": sid} if sid is not None else {}
    return db.put(Episode(
        user_id=USER_ID, person_record_id=RECORD_ID, title=title,
        display_title=None, aliases=list(aliases), summary=None, kind="other",
        date_start=NOW, date_end=NOW, primary_fact_id=primary_fact_id,
        merged_into_id=merged_into, created_by=by, payload=payload,
        created_at=NOW, updated_at=NOW,
    ))


def _member(db: Any, ep: Episode, subject: uuid.UUID, mtype: str = "fact") -> None:
    db.put(EpisodeMember(
        episode_id=ep.id, member_type=mtype, subject_id=subject,
        role="component", ordinal=0, note=None, created_at=NOW,
    ))


def _conversation(
    db: Any, title: str, *, sid: str | None = None, anchor: uuid.UUID | None = None,
) -> Any:
    scope: dict[str, Any] = {"type": "whole_record"}
    if sid is not None:
        scope["demo_session_id"] = sid
    if anchor is not None:
        scope["anchor_fact_id"] = str(anchor)
    return db.put(Conversation(
        user_id=USER_ID, person_record_id=RECORD_ID, title=title, kind="ask",
        scope=scope, archived=False, last_message_at=NOW,
    ))


def _candidate(db: Any, conv: Any) -> Any:
    run_id = uuid.uuid4()
    job = db.put(SensemakingJob(
        user_id=USER_ID, person_record_id=RECORD_ID, job_type="episode_intelligence",
        status="completed", privacy_mode="standard", scope={}, model_run_id=run_id,
    ))
    db.put(ConversationMessage(
        conversation_id=conv.id, user_id=USER_ID, person_record_id=RECORD_ID,
        role="assistant", content="x", model_run_id=run_id, created_at=NOW,
    ))
    return db.put(SensemakingCandidate(
        user_id=USER_ID, person_record_id=RECORD_ID, job_id=job.id,
        candidate_type="episode", title="Knee surgery", summary_text=None,
        payload={"planner": {"anchor": {}}}, disposition="pending",
    ))


def _snapshot(ep: Episode) -> tuple[Any, ...]:
    return (
        ep.title, ep.display_title, list(ep.aliases), ep.kind, ep.summary,
        ep.merged_into_id, dict(ep.payload), ep.intelligence_stale_after,
    )


async def _status(coro: Any) -> int:
    try:
        await coro
    except HTTPException as e:
        return e.status_code
    return 200


def _patch_body(**kw: Any) -> eps.EpisodePatchRequest:
    return eps.EpisodePatchRequest(**kw)


async def _list_ids(db: Any, sid: str | None) -> set[str]:
    rows = await eps.list_episodes_route(
        _req(sid), q=None, kind=None, date_from=None, date_to=None,
        limit=100, ctx=CTX, db=db,
    )
    return {r.id for r in rows}


async def _recent_ids(db: Any, sid: str | None) -> set[str]:
    rows = await eps.list_recent_episodes_route(_req(sid), limit=50, ctx=CTX, db=db)
    return {r.id for r in rows}


def _write_calls(ep_id: uuid.UUID, db: Any, sid: str | None) -> dict[str, Any]:
    """One call per handler that changes a single Event."""
    conv = _conversation(db, "spare", sid=sid)
    cand = _candidate(db, conv)
    req = _req(sid)
    return {
        "patch": lambda: eps.patch_episode_route(
            ep_id, _patch_body(display_title="Renamed"), req, CTX, db),
        "add-alias": lambda: eps.add_episode_alias_route(
            ep_id, eps.EpisodeAliasRequest(alias="mine"), req, CTX, db),
        "remove-alias": lambda: eps.remove_episode_alias_route(
            ep_id, "knee", req, CTX, db),
        "attach-conversation": lambda: eps.attach_conversation_to_episode_route(
            ep_id, eps.AttachConversationRequest(conversation_id=conv.id), req, CTX, db),
        "attach-candidate": lambda: eps.attach_candidate_to_episode_route(
            ep_id, cand.id, req, CTX, db),
        "refresh": lambda: eps.refresh_episode_intelligence_route(
            ep_id, _NO_TASKS, req, CTX, db),
    }


WRITE_LABELS = [
    "patch", "add-alias", "remove-alias", "attach-conversation",
    "attach-candidate", "refresh",
]


# ---------------------------------------------------------------------------
# Merge


async def test_visitor_cannot_merge_two_seeded_events(demo: None) -> None:
    db: Any = FakeDB()
    s1 = _episode(db, "Seeded one", aliases=["knee"])
    s2 = _episode(db, "Seeded two")
    _member(db, s1, uuid.uuid4())
    before = (_snapshot(s1), _snapshot(s2), len(db.of(EpisodeMember)))
    code = await _status(eps.merge_episodes_route(s1.id, s2.id, _req(VISITOR_A), CTX, db))
    assert code == 403
    assert (_snapshot(s1), _snapshot(s2), len(db.of(EpisodeMember))) == before
    assert db.commits == 0
    # Both still listed for another visitor.
    assert {str(s1.id), str(s2.id)} <= await _list_ids(db, VISITOR_B)


@pytest.mark.parametrize("direction", ["own-into-seeded", "seeded-into-own"])
async def test_visitor_cannot_merge_own_event_with_seeded(demo: None, direction: str) -> None:
    db: Any = FakeDB()
    seeded = _episode(db, "Seeded", aliases=["knee"])
    own = _episode(db, "Mine", by="user", sid=VISITOR_A, aliases=["my knee"])
    src, tgt = (own, seeded) if direction == "own-into-seeded" else (seeded, own)
    before = (_snapshot(seeded), _snapshot(own))
    code = await _status(eps.merge_episodes_route(src.id, tgt.id, _req(VISITOR_A), CTX, db))
    assert code == 403
    assert (_snapshot(seeded), _snapshot(own)) == before
    assert db.commits == 0


@pytest.mark.parametrize("direction", ["b-into-a", "a-into-b"])
async def test_visitor_cannot_merge_with_another_visitors_event(demo: None, direction: str) -> None:
    db: Any = FakeDB()
    a = _episode(db, "A's", by="user", sid=VISITOR_A)
    b = _episode(db, "B's", by="user", sid=VISITOR_B)
    src, tgt = (b, a) if direction == "b-into-a" else (a, b)
    before = (_snapshot(a), _snapshot(b))
    code = await _status(eps.merge_episodes_route(src.id, tgt.id, _req(VISITOR_A), CTX, db))
    assert code == 404
    assert (_snapshot(a), _snapshot(b)) == before


async def test_visitor_without_cookie_cannot_merge_seeded(demo: None) -> None:
    db: Any = FakeDB()
    s1, s2 = _episode(db, "one"), _episode(db, "two")
    code = await _status(eps.merge_episodes_route(s1.id, s2.id, _req(None), CTX, db))
    assert code == 403
    assert s1.merged_into_id is None


async def test_visitor_merges_own_events_and_other_visitor_never_sees_them(demo: None) -> None:
    db: Any = FakeDB()
    seeded = _episode(db, "Seeded")
    conv1 = _conversation(db, "chat 1", sid=VISITOR_A)
    conv2 = _conversation(db, "chat 2", sid=VISITOR_A)
    a_req = _req(VISITOR_A)
    r1 = await eps.save_conversation_as_event_route(
        conv1.id, eps.SaveAsEventRequest(title="Knee scope"), a_req, CTX, db)
    r2 = await eps.save_conversation_as_event_route(
        conv2.id, eps.SaveAsEventRequest(title="Knee surgery"), a_req, CTX, db)
    e1 = db.rows[Episode][uuid.UUID(r1.episode_id)]
    e2 = db.rows[Episode][uuid.UUID(r2.episode_id)]
    assert e1.payload["demo_session_id"] == VISITOR_A

    out = await eps.patch_episode_route(
        e1.id, _patch_body(display_title="Scope"), a_req, CTX, db)
    assert out.display_title == "Scope"
    await eps.add_episode_alias_route(
        e1.id, eps.EpisodeAliasRequest(alias="arthroscopy"), a_req, CTX, db)
    merged = await eps.merge_episodes_route(e1.id, e2.id, a_req, CTX, db)

    assert e1.merged_into_id == e2.id
    assert {"arthroscopy", "Scope"} <= set(merged.aliases)
    assert {m.subject_id for m in merged.members} == {str(conv1.id), str(conv2.id)}
    assert await _list_ids(db, VISITOR_A) == {str(seeded.id), str(e2.id)}
    assert await _recent_ids(db, VISITOR_A) == {str(seeded.id), str(e2.id)}
    for sid in (VISITOR_B, None):
        assert await _list_ids(db, sid) == {str(seeded.id)}
        assert await _recent_ids(db, sid) == {str(seeded.id)}
        for e in (e1, e2):
            assert await _status(eps.get_episode_route(e.id, _req(sid), CTX, db)) == 404


# ---------------------------------------------------------------------------
# Single-Event writes and reads


@pytest.mark.parametrize("label", WRITE_LABELS)
async def test_seeded_event_is_read_only_for_visitors(demo: None, label: str) -> None:
    db: Any = FakeDB()
    seeded = _episode(db, "Seeded", aliases=["knee"])
    before = _snapshot(seeded)
    members_before = len(db.of(EpisodeMember))
    call = _write_calls(seeded.id, db, VISITOR_A)[label]
    assert await _status(call()) == 403
    assert _snapshot(seeded) == before
    assert len(db.of(EpisodeMember)) == members_before
    assert db.commits == 0
    # Still readable.
    out = await eps.get_episode_route(seeded.id, _req(VISITOR_A), CTX, db)
    assert out.id == str(seeded.id)


@pytest.mark.parametrize("label", WRITE_LABELS)
async def test_visitor_cannot_touch_another_visitors_event(demo: None, label: str) -> None:
    db: Any = FakeDB()
    b_ep = _episode(db, "B's", by="user", sid=VISITOR_B, aliases=["knee"])
    before = _snapshot(b_ep)
    call = _write_calls(b_ep.id, db, VISITOR_A)[label]
    assert await _status(call()) == 404
    assert _snapshot(b_ep) == before
    assert db.commits == 0
    assert await _status(eps.get_episode_route(b_ep.id, _req(VISITOR_A), CTX, db)) == 404


@pytest.mark.parametrize("label", WRITE_LABELS)
async def test_visitor_can_change_own_event(demo: None, label: str) -> None:
    db: Any = FakeDB()
    own = _episode(db, "Mine", by="user", sid=VISITOR_A, aliases=["knee"])
    call = _write_calls(own.id, db, VISITOR_A)[label]
    assert await _status(call()) == 200
    assert db.commits >= 1


@pytest.mark.parametrize("sid", [None, ""])
async def test_missing_or_empty_cookie_reaches_no_visitor_event(
    demo: None,
    sid: str | None,
) -> None:
    db: Any = FakeDB()
    own = _episode(db, "A's", by="user", sid=VISITOR_A)
    assert await _status(eps.get_episode_route(own.id, _req(sid), CTX, db)) == 404
    call = _write_calls(own.id, db, sid)["patch"]
    assert await _status(call()) == 404


@pytest.mark.parametrize("row_sid", [None, "", 0, ["a" * 32]])
async def test_user_row_with_unusable_stamp_is_not_writable(demo: None, row_sid: Any) -> None:
    db: Any = FakeDB()
    ep = _episode(db, "odd", by="user")
    ep.payload = {"demo_session_id": row_sid}
    assert not eps._episode_writable_in_demo(ep, _req(VISITOR_A))
    assert not eps._episode_writable_in_demo(ep, _req(""))


async def test_seeded_event_stamped_by_a_visitor_is_writable_only_by_that_visitor(
    demo: None,
) -> None:
    # Not produced by any route today; pins that the stamp, not
    # created_by, decides who may write.
    db: Any = FakeDB()
    ep = _episode(db, "stamped", by="llm", sid=VISITOR_A)
    assert eps._episode_writable_in_demo(ep, _req(VISITOR_A))
    assert not eps._episode_writable_in_demo(ep, _req(VISITOR_B))


async def test_significance_change_refused_in_demo_even_on_own_event(demo: None) -> None:
    db: Any = FakeDB()
    fact = db.put(ExtractedFact(
        person_record_id=RECORD_ID, significance="routine",
    ))
    own = _episode(db, "Mine", by="user", sid=VISITOR_A, primary_fact_id=fact.id)
    before = _snapshot(own)
    code = await _status(eps.patch_episode_route(
        own.id, _patch_body(display_title="x", significance="major_event"),
        _req(VISITOR_A), CTX, db))
    assert code == 403
    assert fact.significance == "routine"
    assert _snapshot(own) == before


async def test_attach_another_visitors_conversation_refused(demo: None) -> None:
    db: Any = FakeDB()
    own = _episode(db, "Mine", by="user", sid=VISITOR_A)
    b_conv = _conversation(db, "B's private chat", sid=VISITOR_B)
    code = await _status(eps.attach_conversation_to_episode_route(
        own.id, eps.AttachConversationRequest(conversation_id=b_conv.id),
        _req(VISITOR_A), CTX, db))
    assert code == 404
    assert db.of(EpisodeMember) == []


async def test_detail_hides_other_visitors_linked_conversations(demo: None) -> None:
    db: Any = FakeDB()
    fact_id = uuid.uuid4()
    seeded = _episode(db, "Seeded", primary_fact_id=fact_id)
    seeded_conv = _conversation(db, "seeded chat", anchor=fact_id)
    a_conv = _conversation(db, "A asks", sid=VISITOR_A, anchor=fact_id)
    b_conv = _conversation(db, "B asks", sid=VISITOR_B, anchor=fact_id)
    _member(db, seeded, b_conv.id, "conversation")
    out = await eps.get_episode_route(seeded.id, _req(VISITOR_A), CTX, db)
    ids = {c.id for c in out.related_conversations}
    # ownchart#102: nothing seeds conversations, so an unstamped one is
    # nobody's and stays hidden like another visitor's.
    assert ids == {str(a_conv.id)}
    assert str(seeded_conv.id) not in ids


# ---------------------------------------------------------------------------
# Create paths stamp the visitor


async def test_save_from_conversation_without_cookie_refused(demo: None) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, "seeded chat")
    code = await _status(eps.save_conversation_as_event_route(
        conv.id, eps.SaveAsEventRequest(title="x"), _req(None), CTX, db))
    assert code == 403
    assert db.of(Episode) == []


async def test_promote_own_candidate_stamps_visitor(demo: None) -> None:
    db: Any = FakeDB()
    cand = _candidate(db, _conversation(db, "A's EI", sid=VISITOR_A))
    out = await eps.promote_candidate_route(cand.id, _req(VISITOR_A), None, CTX, db)
    ep = db.rows[Episode][uuid.UUID(out.id)]
    assert ep.payload["demo_session_id"] == VISITOR_A
    assert cand.disposition == "accepted"
    assert await _status(eps.get_episode_route(ep.id, _req(VISITOR_B), CTX, db)) == 404


async def test_promote_unstamped_candidate_refused(demo: None) -> None:
    # ownchart#102: a candidate from an unstamped conversation is
    # nobody's, so no visitor may promote it.
    db: Any = FakeDB()
    cand = _candidate(db, _conversation(db, "seeded EI"))
    assert await _status(eps.promote_candidate_route(
        cand.id, _req(VISITOR_A), None, CTX, db)) == 404
    assert cand.disposition == "pending"
    assert db.of(Episode) == []


async def test_promote_or_attach_another_visitors_candidate_refused(demo: None) -> None:
    db: Any = FakeDB()
    cand = _candidate(db, _conversation(db, "B's EI", sid=VISITOR_B))
    own = _episode(db, "Mine", by="user", sid=VISITOR_A)
    assert await _status(eps.promote_candidate_route(
        cand.id, _req(VISITOR_A), None, CTX, db)) == 404
    assert await _status(eps.attach_candidate_to_episode_route(
        own.id, cand.id, _req(VISITOR_A), CTX, db)) == 404
    assert cand.disposition == "pending"
    assert [e.id for e in db.of(Episode)] == [own.id]


async def test_candidate_without_a_conversation_refused_in_demo(demo: None) -> None:
    db: Any = FakeDB()
    cand = _candidate(db, _conversation(db, "A's EI", sid=VISITOR_A))
    db.rows[ConversationMessage].clear()
    assert await _status(eps.promote_candidate_route(
        cand.id, _req(VISITOR_A), None, CTX, db)) == 404


# ---------------------------------------------------------------------------
# Episode Intelligence


async def test_intelligence_refuses_another_visitors_event_anchor(
    demo: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = FakeDB()
    b_ep = _episode(db, "B's", by="user", sid=VISITOR_B)

    async def no_budget(request: Any) -> None:
        return None

    async def must_not_run(*a: Any, **k: Any) -> dict[str, Any]:
        raise AssertionError("EI must not run")

    monkeypatch.setattr(eps, "enforce_demo_ai_budget", no_budget)
    monkeypatch.setattr(eps, "run_episode_intelligence", must_not_run)
    code = await _status(eps.run_intelligence_route(
        eps.IntelligenceRequest(episode_id=b_ep.id), _req(VISITOR_A), CTX, db))
    assert code == 404


async def test_intelligence_seeds_a_stamped_conversation_in_demo(
    demo: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.llm import episode_intelligence as ei

    db: Any = FakeDB()
    fact = db.put(ExtractedFact(person_record_id=RECORD_ID))
    seen: dict[str, Any] = {}

    async def no_budget(request: Any) -> None:
        return None

    async def seed(db_: Any, user: Any, *, first_message: str,
                   extra_scope: dict[str, Any] | None = None,
                   person_record_id: Any = None) -> Any:
        return _conversation(db, first_message, sid=(extra_scope or {}).get("demo_session_id"))

    async def run(db_: Any, user: Any, **kw: Any) -> dict[str, Any]:
        seen.update(kw)
        return {"job_id": "j", "status": "refused", "error": "no anchor",
                "candidate": None, "conversation_id": None}

    monkeypatch.setattr(eps, "enforce_demo_ai_budget", no_budget)
    monkeypatch.setattr(ei, "seed_episode_intelligence_conversation", seed)
    monkeypatch.setattr(eps, "run_episode_intelligence", run)
    await eps.run_intelligence_route(
        eps.IntelligenceRequest(fact_id=fact.id, question="why?"),
        _req(VISITOR_A), CTX, db)
    (conv,) = db.of(Conversation)
    assert conv.scope["demo_session_id"] == VISITOR_A
    assert seen["prefilled_conversation_id"] == conv.id
    # A run that never filled the seed stops the spinner.
    assert conv.scope["status"] == "failed"


async def test_intelligence_unchanged_outside_demo(
    full: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Any = FakeDB()
    fact = db.put(ExtractedFact(person_record_id=RECORD_ID))
    seen: dict[str, Any] = {}

    async def run(db_: Any, user: Any, **kw: Any) -> dict[str, Any]:
        seen.update(kw)
        return {"job_id": "j", "status": "completed", "error": None,
                "candidate": None, "conversation_id": "c"}

    monkeypatch.setattr(eps, "run_episode_intelligence", run)
    await eps.run_intelligence_route(
        eps.IntelligenceRequest(fact_id=fact.id), _req(None), CTX, db)
    assert seen["prefilled_conversation_id"] is None
    assert db.of(Conversation) == []


# ---------------------------------------------------------------------------
# Events list matches Home


async def test_events_list_hides_merged_and_isolates_visitors(demo: None) -> None:
    db: Any = FakeDB()
    seeded = _episode(db, "Seeded")
    # A seeded Event merged before this gate existed stays listed, as on Home.
    legacy = _episode(db, "Seeded, merged long ago", merged_into=seeded.id)
    a_live = _episode(db, "A live", by="user", sid=VISITOR_A)
    a_merged = _episode(db, "A merged", by="user", sid=VISITOR_A, merged_into=a_live.id)
    b_live = _episode(db, "B live", by="user", sid=VISITOR_B)
    _episode(db, "B merged", by="user", sid=VISITOR_B, merged_into=b_live.id)
    shared = {str(seeded.id), str(legacy.id)}
    for fetch in (_list_ids, _recent_ids):
        assert await fetch(db, VISITOR_A) == shared | {str(a_live.id)}
        assert await fetch(db, VISITOR_B) == shared | {str(b_live.id)}
        assert await fetch(db, None) == shared
    assert str(a_merged.id) not in await _list_ids(db, VISITOR_A)


def _sql(clause: Any) -> str:
    return str(clause)


def test_events_list_merge_rule_is_homes(demo: None) -> None:
    (merge_rule, _vis) = eps._listable_clauses(_req(VISITOR_A))
    assert _sql(merge_rule) == _sql(_not_merged_clause(True))


def test_events_list_merge_rule_is_homes_outside_demo(full: None) -> None:
    (merge_rule,) = eps._listable_clauses(_req(VISITOR_A))
    assert _sql(merge_rule) == _sql(_not_merged_clause(False))


# ---------------------------------------------------------------------------
# Non-demo behavior is unchanged


async def test_owner_merges_any_events_outside_demo(full: None) -> None:
    db: Any = FakeDB()
    src = _episode(db, "Imported", aliases=["knee"])
    tgt = _episode(db, "Saved", by="user")
    _member(db, src, uuid.uuid4())
    out = await eps.merge_episodes_route(src.id, tgt.id, _req(None), CTX, db)
    assert src.merged_into_id == tgt.id
    assert "knee" in out.aliases
    assert len(out.members) == 1
    assert await _list_ids(db, None) == {str(tgt.id)}
    assert await _recent_ids(db, None) == {str(tgt.id)}


async def test_owner_edits_and_marks_significance_outside_demo(full: None) -> None:
    db: Any = FakeDB()
    fact = db.put(ExtractedFact(
        person_record_id=RECORD_ID, significance="routine",
    ))
    ep = _episode(db, "Imported", primary_fact_id=fact.id, aliases=["knee"])
    out = await eps.patch_episode_route(
        ep.id, _patch_body(display_title="Knee", significance="major_event"),
        _req(None), CTX, db)
    assert out.display_title == "Knee"
    assert fact.significance == "major_event"
    for label in WRITE_LABELS:
        assert await _status(_write_calls(ep.id, db, None)[label]()) == 200, label


async def test_owner_saves_event_without_stamp_outside_demo(full: None) -> None:
    db: Any = FakeDB()
    conv = _conversation(db, "chat")
    r = await eps.save_conversation_as_event_route(
        conv.id, eps.SaveAsEventRequest(title="x"), _req(None), CTX, db)
    assert db.rows[Episode][uuid.UUID(r.episode_id)].payload == {}


async def test_cross_record_merge_still_404_outside_demo(full: None) -> None:
    db: Any = FakeDB()
    src = _episode(db, "mine")
    other = _episode(db, "other record")
    other.person_record_id = uuid.uuid4()
    code = await _status(eps.merge_episodes_route(src.id, other.id, _req(None), CTX, db))
    assert code == 404
    assert src.merged_into_id is None


# ---------------------------------------------------------------------------
# Review follow-ups


async def test_intelligence_failure_marks_demo_seed_failed(
    demo: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.llm import episode_intelligence as ei

    db: Any = FakeDB()

    async def no_budget(request: Any) -> None:
        return None

    async def seed(db_: Any, user: Any, *, first_message: str,
                   extra_scope: dict[str, Any] | None = None,
                   person_record_id: Any = None) -> Any:
        return _conversation(db, first_message, sid=(extra_scope or {}).get("demo_session_id"))

    async def boom(db_: Any, user: Any, **kw: Any) -> dict[str, Any]:
        raise RuntimeError("provider down")

    monkeypatch.setattr(eps, "enforce_demo_ai_budget", no_budget)
    monkeypatch.setattr(ei, "seed_episode_intelligence_conversation", seed)
    monkeypatch.setattr(eps, "run_episode_intelligence", boom)
    code = await _status(eps.run_intelligence_route(
        eps.IntelligenceRequest(natural_language="knee"), _req(VISITOR_A), CTX, db))
    assert code == 500
    (conv,) = db.of(Conversation)
    assert conv.scope["status"] == "failed"
    assert conv.scope["demo_session_id"] == VISITOR_A


@pytest.mark.parametrize("case", ["no-cookie", "hidden-anchor"])
async def test_refused_intelligence_spends_no_budget(
    demo: None, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    db: Any = FakeDB()
    spent: list[Any] = []

    async def budget(request: Any) -> None:
        spent.append(request)

    monkeypatch.setattr(eps, "enforce_demo_ai_budget", budget)
    if case == "no-cookie":
        body = eps.IntelligenceRequest(natural_language="knee")
        req = _req(None)
    else:
        b_ep = _episode(db, "B's", by="user", sid=VISITOR_B)
        body = eps.IntelligenceRequest(episode_id=b_ep.id)
        req = _req(VISITOR_A)
    assert await _status(eps.run_intelligence_route(body, req, CTX, db)) in (403, 404)
    assert spent == []
    assert db.of(Conversation) == []


async def test_other_visitors_candidate_type_is_not_disclosed(demo: None) -> None:
    db: Any = FakeDB()
    cand = _candidate(db, _conversation(db, "B's EI", sid=VISITOR_B))
    cand.candidate_type = "safety_response"
    own = _episode(db, "Mine", by="user", sid=VISITOR_A)
    assert await _status(eps.promote_candidate_route(
        cand.id, _req(VISITOR_A), None, CTX, db)) == 404
    assert await _status(eps.attach_candidate_to_episode_route(
        own.id, cand.id, _req(VISITOR_A), CTX, db)) == 404


async def test_detail_payload_omits_the_visitor_stamp(demo: None) -> None:
    db: Any = FakeDB()
    own = _episode(db, "Mine", by="user", sid=VISITOR_A)
    own.payload = {"demo_session_id": VISITOR_A, "intelligence": {"x": 1}}
    out = await eps.get_episode_route(own.id, _req(VISITOR_A), CTX, db)
    assert out.payload == {"intelligence": {"x": 1}}
    assert own.payload["demo_session_id"] == VISITOR_A
