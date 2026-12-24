"""Home insight off the render path, dossier follow-up citation checks and
the structured crisis flag (ownchart#135, #121, #131).

- GET /api/home/ai-partner?cached_only=true never schedules a model call
  and reports `insight_pending`; POST /api/home/insight builds today's
  insight once, sharing a lock with the background build.
- POST /api/topics/{slug}/ask runs the same citation and claim checks as
  chat: out-of-evidence ids are counted, unsupported claims flagged.
- Chat replies carry `is_safety_response` / `safety_kind`, stamped by
  OwnChart from the model's `safety_response` or `emergency_red_flag`.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from ownchart.llm import conversations as lc
from ownchart.llm.prompts import get_registry
from ownchart.models.brief_message import BriefMessage
from ownchart.models.conversation import ConversationMessage
from ownchart.routes import home_ai, topics
from ownchart.routes.conversations import _message_out
from ownchart.routes.home_ai import HomeInsight
from ownchart.tests.conftest import authed_client
from ownchart.tests.test_claim_citations_eval import (
    _DB,
    _conv,
    _fact,
    _user,
    chat,  # noqa: F401  (pytest fixture)
)

AI_PARTNER = "/api/home/ai-partner"
BUILD = "/api/home/insight"


# ---------------------------------------------------------------------------
# Home insight (ownchart#135)


class _EmptyResult:
    def scalar_one_or_none(self) -> Any:
        return None

    def scalars(self) -> Any:
        return self

    def all(self) -> list[Any]:
        return []


class _EmptyDB:
    async def execute(self, stmt: Any) -> Any:
        return _EmptyResult()


def _insight(body: str = "Your sleep dipped after the move.") -> HomeInsight:
    return HomeInsight(body=body, generated_at=datetime.now(UTC))


@pytest.fixture
def home(app_fixture: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from ownchart.core.db import get_session

    seen: dict[str, Any] = {"state": (None, True), "scheduled": 0, "built": 0}

    async def _session() -> Any:
        return _EmptyDB()

    async def _state(db: Any, user: Any, now: Any, **kw: Any) -> Any:
        return seen["state"]

    async def _background(**kw: Any) -> None:
        seen["scheduled"] += 1

    async def _daily(db: Any, user: Any, now: Any, **kw: Any) -> Any:
        seen["built"] += 1
        return _insight()

    app_fixture.dependency_overrides[get_session] = _session
    monkeypatch.setattr(home_ai, "_cached_insight_state", _state)
    monkeypatch.setattr(home_ai, "_background_build_home_insight", _background)
    monkeypatch.setattr(home_ai, "_daily_home_insight", _daily)
    seen["client"] = authed_client(app_fixture)
    return seen


def test_cached_only_reports_pending_and_schedules_nothing(home: dict[str, Any]) -> None:
    r = home["client"].get(AI_PARTNER, params={"cached_only": "true"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["insight"] is None
    assert body["insight_pending"] is True
    assert home["scheduled"] == 0
    assert home["built"] == 0


def test_plain_get_still_warms_the_cache_for_older_clients(home: dict[str, Any]) -> None:
    r = home["client"].get(AI_PARTNER)
    assert r.status_code == 200, r.text
    assert r.json()["insight_pending"] is True
    assert home["scheduled"] == 1


def test_cached_insight_is_returned_inline_and_not_pending(home: dict[str, Any]) -> None:
    home["state"] = (_insight("cached"), False)
    r = home["client"].get(AI_PARTNER, params={"cached_only": "true"})
    body = r.json()
    assert body["insight"]["body"] == "cached"
    assert body["insight_pending"] is False
    assert home["scheduled"] == 0


def test_build_endpoint_skips_the_model_on_a_cache_hit(home: dict[str, Any]) -> None:
    home["state"] = (_insight("cached"), False)
    r = home["client"].post(BUILD)
    assert r.status_code == 200, r.text
    assert r.json()["insight"]["body"] == "cached"
    assert home["built"] == 0


def test_build_endpoint_builds_on_a_miss(home: dict[str, Any]) -> None:
    r = home["client"].post(BUILD)
    assert r.status_code == 200, r.text
    assert r.json()["insight"]["body"].startswith("Your sleep")
    assert home["built"] == 1


def test_build_endpoint_returns_null_when_ai_is_off(home: dict[str, Any]) -> None:
    home["state"] = (None, False)
    r = home["client"].post(BUILD)
    assert r.status_code == 200, r.text
    assert r.json() == {"insight": None}
    assert home["built"] == 0


async def test_cached_state_pending_only_for_a_consenting_cache_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.retrieval import effective as eff

    async def _revision(db: Any, rec: Any) -> str:
        return "rev1"

    monkeypatch.setattr(eff, "evidence_revision", _revision)
    user = _user()
    rec = uuid.uuid4()
    now = datetime.now(UTC)
    key = home_ai._insight_cache_key(user.id, rec, now.date().isoformat(), None, revision="rev1")
    try:
        assert await home_ai._cached_insight_state(
            cast(Any, None), user, now, person_record_id=rec, demo_session_id=None,
        ) == (None, True)
        user.phi_consent_granted = False
        assert await home_ai._cached_insight_state(
            cast(Any, None), user, now, person_record_id=rec, demo_session_id=None,
        ) == (None, False)
        user.phi_consent_granted = True
        # A cached "nothing to say today" is settled, not pending.
        home_ai._INSIGHT_CACHE[key] = None
        assert await home_ai._cached_insight_state(
            cast(Any, None), user, now, person_record_id=rec, demo_session_id=None,
        ) == (None, False)
    finally:
        home_ai._INSIGHT_CACHE.pop(key, None)


async def test_concurrent_daily_builds_call_the_model_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    charges = 0
    done: dict[str, HomeInsight] = {}

    async def _state(db: Any, user: Any, now: Any, **kw: Any) -> Any:
        return (done["x"], False) if "x" in done else (None, True)

    async def _build(db: Any, user: Any, now: Any, **kw: Any) -> HomeInsight:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        done["x"] = _insight()
        return done["x"]

    async def _charge() -> None:
        nonlocal charges
        charges += 1

    monkeypatch.setattr(home_ai, "_cached_insight_state", _state)
    monkeypatch.setattr(home_ai, "_build_home_insight", _build)
    user, rec, now = _user(), uuid.uuid4(), datetime.now(UTC)
    results = await asyncio.gather(*(
        home_ai._daily_home_insight(
            cast(Any, None), user, now, person_record_id=rec, before_build=_charge,
        )
        for _ in range(3)
    ))
    assert calls == 1
    # Callers that waited on the first build are not charged the demo
    # AI budget for a model call they did not make.
    assert charges == 1
    assert all(r is results[0] for r in results)
    assert not home_ai._INSIGHT_LOCKS


async def test_forced_refresh_builds_even_when_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def _state(db: Any, user: Any, now: Any, **kw: Any) -> Any:
        raise AssertionError("a forced refresh must not short-circuit on the cache")

    async def _build(db: Any, user: Any, now: Any, **kw: Any) -> HomeInsight:
        seen.update(kw)
        return _insight("fresh")

    monkeypatch.setattr(home_ai, "_cached_insight_state", _state)
    monkeypatch.setattr(home_ai, "_build_home_insight", _build)
    out = await home_ai._daily_home_insight(
        cast(Any, None), _user(), datetime.now(UTC),
        person_record_id=uuid.uuid4(), force_refresh=True,
    )
    assert out is not None and out.body == "fresh"
    assert seen["force_refresh"] is True


def test_refresh_endpoint_shares_the_daily_lock() -> None:
    src = inspect.getsource(home_ai.refresh_home_insight)
    assert "await _daily_home_insight(" in src
    assert "await _build_home_insight(" not in src


def test_background_build_goes_through_the_shared_lock() -> None:
    src = inspect.getsource(home_ai._background_build_home_insight)
    assert "await _daily_home_insight(" in src
    assert "await _build_home_insight(" not in src


# ---------------------------------------------------------------------------
# Dossier follow-up citations (ownchart#121)


def test_followup_prompt_v2_is_live_with_claims() -> None:
    p = get_registry().get("dossier_followup")
    assert p.version == 2
    schema = p.tools[0]["input_schema"]
    assert "claims" in schema["required"]
    support = schema["properties"]["claims"]["items"]["properties"]["support"]["enum"]
    assert "absent_in_imported" not in support
    flat = " ".join(p.system.split())
    assert "Emergency symptoms" in flat
    # Every v1 system line survives.
    v1 = get_registry().get("dossier_followup@1")
    missing = [ln for ln in v1.system.splitlines() if ln.strip() and ln not in p.system]
    assert not missing, missing[:3]


def test_followup_check_counts_drops_and_flags_unsupported_claims() -> None:
    shown, other = uuid.uuid4(), uuid.uuid4()
    reply = {
        "answer": "a",
        "citations": [
            {"fact_id": str(shown), "note": "A1c 6.1", "extra": "x"},
            {"fact_id": str(other)},
            {"fact_id": "not-a-uuid"},
            "junk",
        ],
        "claims": [
            {"statement": "A1c was 6.1.", "fact_ids": [str(shown)], "support": "direct"},
            {"statement": "Started metformin.", "fact_ids": [str(other)], "support": "direct"},
            {"statement": "No MRI on file.", "fact_ids": [], "support": "absent_in_imported"},
        ],
    }
    citations, claims, audit = topics._check_followup_citations(
        reply, allowed=frozenset({shown}),
    )
    # Only shown facts are stored, in the {fact_id, note} shape.
    assert citations == [{"fact_id": str(shown), "note": "A1c 6.1"}]
    assert audit["accepted"] == 1
    assert audit["dropped"] == 3
    assert audit["reasons"]["not_in_evidence:fact"] == 1
    assert audit["reasons"]["malformed"] == 2
    by = {c["statement"]: c for c in claims}
    assert by["A1c was 6.1."]["ungrounded"] is False
    assert by["Started metformin."]["ungrounded"] is True
    assert by["Started metformin."]["fact_ids"] == []
    # A dossier never searched the whole record.
    assert by["No MRI on file."]["support"] == "absent_in_retrieved"
    assert by["No MRI on file."]["absence_scope_conflict"] is True
    assert audit["claims_ungrounded"] == 2
    assert audit["stripped_ids_count"] == 3 + 1


def test_followup_check_adds_claim_ids_missing_from_the_flat_list() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    citations, _, audit = topics._check_followup_citations(
        {
            "citations": [{"fact_id": str(a)}],
            "claims": [{"statement": "s", "fact_ids": [str(b)], "support": "direct"}],
        },
        allowed=frozenset({a, b}),
    )
    assert [c["fact_id"] for c in citations] == [str(a), str(b)]
    assert audit["citations_added_from_claims"] == 1


def test_followup_check_without_claims_still_audits() -> None:
    a = uuid.uuid4()
    citations, claims, audit = topics._check_followup_citations(
        {"citations": [{"fact_id": str(a)}, {"fact_id": str(uuid.uuid4())}]},
        allowed=frozenset({a}),
    )
    assert claims == []
    assert len(citations) == 1
    assert audit["dropped"] == 1


def test_ask_followup_uses_the_shared_checks() -> None:
    src = inspect.getsource(topics.ask_followup)
    assert "_check_followup_citations(" in src
    assert "in_scope_fact_ids" not in src


def test_brief_message_readout_marks_replies_written_before_changes() -> None:
    written = datetime(2026, 12, 1, tzinfo=UTC)
    msg = BriefMessage(
        id=uuid.uuid4(), topic_id=uuid.uuid4(), user_id=uuid.uuid4(),
        role="assistant", content="c", citations=[], created_at=written,
    )
    later = topics._msg_readout(msg, changed_at=written + timedelta(hours=1))
    assert later.predates_changes is True
    same = topics._msg_readout(msg, changed_at=written)
    assert same.predates_changes is False
    assert topics._msg_readout(msg).predates_changes is False
    user_msg = BriefMessage(
        id=uuid.uuid4(), topic_id=uuid.uuid4(), user_id=uuid.uuid4(),
        role="user", content="q", citations=[], created_at=written,
    )
    assert topics._msg_readout(
        user_msg, changed_at=written + timedelta(hours=1),
    ).predates_changes is False


def test_followup_claim_check_survives_a_reload() -> None:
    # brief_messages has no claims column; the check rides in `citations`
    # as one `claim_check` entry that the readout takes back out.
    fid = str(uuid.uuid4())
    claims = [{"statement": "s", "fact_ids": [], "support": "direct", "ungrounded": True}]
    audit = {"accepted": 1, "claims_ungrounded": 1}
    msg = BriefMessage(
        id=uuid.uuid4(), topic_id=uuid.uuid4(), user_id=uuid.uuid4(),
        role="assistant", content="c", created_at=datetime.now(UTC),
        citations=[
            {"fact_id": fid},
            {topics._CLAIM_CHECK: {"claims": claims, "audit": audit, "emergency": False}},
        ],
    )
    out = topics._msg_readout(msg)
    assert out.citations == [{"fact_id": fid}]
    assert out.claims == claims
    assert out.citation_audit == audit
    assert out.safety_kind is None


def test_followup_reply_without_a_claim_check_reads_cleanly() -> None:
    msg = BriefMessage(
        id=uuid.uuid4(), topic_id=uuid.uuid4(), user_id=uuid.uuid4(),
        role="assistant", content="c", created_at=datetime.now(UTC),
        citations=[{"fact_id": "a", "note": "n"}],
    )
    out = topics._msg_readout(msg)
    assert out.citations == [{"fact_id": "a", "note": "n"}]
    assert out.claims == []
    assert out.citation_audit is None


def test_ask_followup_stores_the_claim_check_and_emergency_flag() -> None:
    src = inspect.getsource(topics.ask_followup)
    assert "_CLAIM_CHECK" in src
    assert '"emergency_red_flag"' in src


# ---------------------------------------------------------------------------
# Structured crisis flag (ownchart#131)


def test_dossier_followup_v2_carries_the_emergency_flag() -> None:
    p = get_registry().get("dossier_followup")
    assert p.version == 2
    schema = p.tools[0]["input_schema"]
    assert schema["properties"]["emergency_red_flag"]["type"] == "boolean"
    assert "emergency_red_flag" not in schema["required"]
    assert "Set `emergency_red_flag` to true" in " ".join(p.system.split())


def test_stored_dossier_emergency_reads_as_emergency() -> None:
    msg = BriefMessage(
        id=uuid.uuid4(), topic_id=uuid.uuid4(), user_id=uuid.uuid4(),
        role="assistant", content="Call 911 now.", created_at=datetime.now(UTC),
        citations=[{topics._CLAIM_CHECK: {"claims": [], "audit": {}, "emergency": True}}],
    )
    assert topics._msg_readout(msg).safety_kind == "emergency"
    self_harm = BriefMessage(
        id=uuid.uuid4(), topic_id=uuid.uuid4(), user_id=uuid.uuid4(),
        role="assistant", content="", created_at=datetime.now(UTC),
        citations=[], safety_response="988",
    )
    assert topics._msg_readout(self_harm).safety_kind == "self_harm"


def test_web_never_puts_a_question_in_an_ask_or_chat_url() -> None:
    # ownchart#126: suggested questions start a chat by POST. A `?q=` link
    # puts the health question in history, proxy logs and the Referer.
    web = Path(__file__).resolve().parents[3] / "web"
    if not web.is_dir():
        pytest.skip("web tree not present")
    pattern = re.compile(r"/(?:ask|chat)\?q=")
    hits = [
        str(f.relative_to(web))
        for sub in ("app", "components", "lib")
        for f in (web / sub).rglob("*.ts*")
        if pattern.search(f.read_text(encoding="utf-8"))
    ]
    assert hits == []


def test_general_ask_v9_carries_the_emergency_rule_and_flag() -> None:
    p = get_registry().get("general_ask")
    assert p.version == 9
    flat = " ".join(p.system.split())
    assert "Emergency symptoms" in flat
    assert "call 911" in flat
    props = p.tools[0]["input_schema"]["properties"]
    assert props["emergency_red_flag"]["type"] == "boolean"
    assert "safety_response" in props


async def test_self_harm_reply_is_stamped_as_a_safety_response(
    chat: dict[str, Any],  # noqa: F811
) -> None:
    chat["facts"] = [_fact()]
    chat["reply"] = {
        "answer": "", "claim_label": "unknown", "citations": [], "claims": [],
        "safety_response": "If you are in crisis, call or text 988.",
    }
    _, msg = await lc.add_user_message_and_reply(cast(Any, _DB()), _user(), _conv(), "q")
    so = msg.structured_output or {}
    assert so["is_safety_response"] is True
    assert so["safety_kind"] == "self_harm"
    assert msg.content == "If you are in crisis, call or text 988."
    out = _message_out(msg, [])
    assert out.is_safety_response is True
    assert out.safety_kind == "self_harm"


async def test_emergency_flag_is_stamped_and_keeps_the_answer(
    chat: dict[str, Any],  # noqa: F811
) -> None:
    chat["facts"] = [_fact()]
    chat["reply"] = {
        "answer": "Call 911 now.", "claim_label": "unknown", "citations": [],
        "claims": [], "emergency_red_flag": True,
    }
    _, msg = await lc.add_user_message_and_reply(cast(Any, _DB()), _user(), _conv(), "q")
    so = msg.structured_output or {}
    assert so["safety_kind"] == "emergency"
    assert msg.content == "Call 911 now."
    assert _message_out(msg, []).safety_kind == "emergency"


async def test_ordinary_reply_is_not_a_safety_response(
    chat: dict[str, Any],  # noqa: F811
) -> None:
    chat["facts"] = [_fact()]
    chat["reply"] = {
        "answer": "a", "claim_label": "unknown", "citations": [], "claims": [],
        # The model cannot set OwnChart's own flag by echoing the key.
        "is_safety_response": True, "safety_kind": "self_harm",
        "emergency_red_flag": "yes",
    }
    _, msg = await lc.add_user_message_and_reply(cast(Any, _DB()), _user(), _conv(), "q")
    so = msg.structured_output or {}
    assert so["is_safety_response"] is False
    assert so["safety_kind"] is None
    assert _message_out(msg, []).is_safety_response is False


def test_legacy_message_with_safety_response_reads_as_self_harm() -> None:
    msg = ConversationMessage(
        id=uuid.uuid4(), conversation_id=uuid.uuid4(), user_id=uuid.uuid4(),
        role="assistant", content="Call 988.",
        structured_output={"safety_response": "Call 988."},
        created_at=datetime.now(UTC),
    )
    out = _message_out(msg, [])
    assert out.is_safety_response is True
    assert out.safety_kind == "self_harm"
    user_msg = ConversationMessage(
        id=uuid.uuid4(), conversation_id=uuid.uuid4(), user_id=uuid.uuid4(),
        role="user", content="q", structured_output=None, created_at=datetime.now(UTC),
    )
    assert _message_out(user_msg, []).is_safety_response is False
