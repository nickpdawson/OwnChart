"""Event Intelligence answers separate "not retrieved" from "not imported"
(ownchart#105).

A first Chat message that reads like an Event question is answered by
Event Intelligence. It reads one Event's window, never the whole record,
so an item it does not find was not retrieved. Covers:

  * the coverage numbers: facts shown, the window count, clipped lists,
    the planner limits they mirror;
  * the prompt: episode_intelligence@4 carries the general_ask@7 absence
    rules and renders the coverage block outside the evidence markers;
  * completeness for an Event window, unparsed clinical notes, and a
    full imported record (which an Event window never reports);
  * wiring: the block reaches the model, `retrieval_coverage` is stored
    on the answer, refused and anchor-less runs count nothing;
  * record isolation: every count is filtered to the run's record, and a
    seeded conversation's record wins over the caller's.

The same counts run against Postgres in test_ask_absent_item_honesty_pg.py.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql

from ownchart.llm import episode_intelligence as ei
from ownchart.llm import retrieval_coverage as rc
from ownchart.llm.prompts import get_registry
from ownchart.llm.retrieval_coverage import (
    RetrievalCoverage,
    classify_completeness,
    format_coverage_block,
)
from ownchart.models.conversation import Conversation, ConversationMessage

REC_A = uuid.uuid4()
REC_B = uuid.uuid4()
USER_ID = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
ANCHOR_DAY = "2024-06-01T15:00:00+00:00"
PLANNER_SRC = (
    Path(__file__).resolve().parents[1] / "canonical" / "episode_intelligence.py"
).read_text()


def _fid() -> str:
    return str(uuid.uuid4())


def _payload(**kw: Any) -> dict[str, Any]:
    anchor_id = _fid()
    base: dict[str, Any] = {
        "anchor": {
            "fact_id": anchor_id, "label": "Knee arthroscopy",
            "date_start": ANCHOR_DAY, "significance": "major_procedure",
            "match_confidence": "high", "match_explanation": "explicit",
        },
        "what_happened": {
            "procedures": [{"fact_id": anchor_id, "source_id": _fid()}],
            "conditions": [{"fact_id": _fid()}],
            "encounters": [],
            "sources": [{"source_id": _fid(), "source_name": "bundle"}],
        },
        "anesthesia_meds": {
            "facts": [], "missing_anesthesia_record": True,
            "other_meds_same_day": [],
            "unresolved_medication_references": {"count": 0, "samples": []},
        },
        "perioperative_support_meds": {"facts": []},
        "travel_and_life": {"events": [{"fact_id": _fid()}], "window_days": 21},
        "body_response": {"windows": [
            {"name": "day_of", "wearable_fact_count": 40,
             "metrics": {"samples": [{"fact_id": _fid()}]}},
        ]},
        "unparsed_clinical_notes": [],
        "follow_up_questions": [],
    }
    base.update(kw)
    return base


def _cov(**kw: Any) -> RetrievalCoverage:
    base: dict[str, Any] = dict(
        scope_type="event_window", facts_retrieved=3, retrieval_limit=500,
        retrieval_capped=False, facts_total_in_record=120,
        facts_set_aside_in_record=0, facts_rejected_in_record=0,
        sources_total_in_record=14, unextracted_or_pending_sources=0,
        pending_by_reason={}, earliest_fact_date="2009-03-01",
        latest_fact_date="2026-11-30",
    )
    base.update(kw)
    state, limits = classify_completeness(
        scope_type=base["scope_type"], retrieval_capped=base["retrieval_capped"],
        facts_total=base["facts_total_in_record"],
        facts_set_aside=base["facts_set_aside_in_record"],
        sources_total=base["sources_total_in_record"],
        pending_sources=base["unextracted_or_pending_sources"],
    )
    return RetrievalCoverage(**base, completeness=state, limits=limits)


# ---------------------------------------------------------------------------
# Numbers


def test_planner_limits_match_the_mirrored_constants() -> None:
    """The coverage reasons about the planner's caps; fail if they move."""
    assert f"clinical_only=True, limit={ei.EI_DAY_CLINICAL_LIMIT}," in PLANNER_SRC
    assert f"clinical_only=True, limit={ei.EI_WINDOW_CLINICAL_LIMIT}," in PLANNER_SRC
    assert f"wearable_only=True, limit={ei.EI_WEARABLE_WINDOW_LIMIT}," in PLANNER_SRC
    assert f"timedelta(days={ei.EI_WINDOW_DAYS})" in PLANNER_SRC
    assert f"other_meds[:{ei.EI_OTHER_MEDS_SHOWN}]" in PLANNER_SRC
    assert f"unresolved_med_refs[:{ei.EI_UNRESOLVED_SAMPLES_SHOWN}]" in PLANNER_SRC
    assert f"limit: int = {ei.EI_UNPARSED_NOTES_LIMIT}," in PLANNER_SRC
    assert "_WEARABLE_METHODS = (" in PLANNER_SRC
    assert ei.EI_DAY_CLINICAL_LIMIT <= ei.EI_WINDOW_CLINICAL_LIMIT


def test_shown_fact_ids_counts_entries_once_and_skips_wearable_aggregates() -> None:
    p = _payload()
    shown = ei.shown_fact_ids(p)
    anchor = uuid.UUID(p["anchor"]["fact_id"])
    # Anchor (also listed as a procedure), one condition, one travel event.
    assert len(shown) == 3
    assert anchor in shown
    wearable = uuid.UUID(p["body_response"]["windows"][0]["metrics"]["samples"][0]["fact_id"])
    assert wearable not in shown


def test_shown_fact_ids_ignores_malformed_ids() -> None:
    p = _payload()
    p["what_happened"]["conditions"].append({"fact_id": "not-a-uuid"})
    p["what_happened"]["conditions"].append({"fact_id": None})
    assert len(ei.shown_fact_ids(p)) == 3


@pytest.mark.parametrize("change,clipped", [
    ({}, False),
    ({"payload_chars": ei.EI_PAYLOAD_CHAR_CAP + 1}, True),
    ({"other_meds": ei.EI_OTHER_MEDS_SHOWN}, True),
    ({"other_meds": ei.EI_OTHER_MEDS_SHOWN - 1}, False),
    ({"unresolved": (9, 5)}, True),
    ({"unresolved": (3, 3)}, False),
    ({"notes": ei.EI_UNPARSED_NOTES_LIMIT}, True),
    ({"wearable": ei.EI_WEARABLE_WINDOW_LIMIT}, True),
])
def test_planner_clipped(change: dict[str, Any], clipped: bool) -> None:
    p = _payload()
    meds = p["anesthesia_meds"]
    if "other_meds" in change:
        meds["other_meds_same_day"] = [{"fact_id": _fid()} for _ in range(change["other_meds"])]
    if "unresolved" in change:
        count, shown = change["unresolved"]
        meds["unresolved_medication_references"] = {
            "count": count, "samples": [{"fact_id": _fid()} for _ in range(shown)],
        }
    if "notes" in change:
        p["unparsed_clinical_notes"] = [{"source_id": _fid()} for _ in range(change["notes"])]
    if "wearable" in change:
        p["body_response"]["windows"][0]["wearable_fact_count"] = change["wearable"]
    chars = change.get("payload_chars", 1000)
    assert ei.planner_clipped(p, payload_chars=chars) is clipped


def test_anchor_day_and_window_text() -> None:
    day = ei.anchor_day(_payload(), now=NOW)
    assert day.date().isoformat() == "2024-06-01"
    text = ei.event_window_text(day)
    assert "clinical entries: 2024-06-01 only" in text
    assert "2024-05-11 to 2024-06-22" in text
    assert "wearable data: summaries only" in text
    assert "the rest of the record was not searched" in text


def test_anchor_without_a_date_uses_now_like_the_planner() -> None:
    p = _payload()
    p["anchor"]["date_start"] = None
    assert ei.anchor_day(p, now=NOW) == NOW
    p["anchor"]["date_start"] = "garbage"
    assert ei.anchor_day(p, now=NOW) == NOW
    # The planner falls back the same way.
    assert 'if anchor.get("date_start") else now' in PLANNER_SRC


# ---------------------------------------------------------------------------
# Completeness for an Event window


def test_event_window_scope_is_always_narrowed() -> None:
    cov = _cov()
    assert cov.completeness == "narrowed_scope"
    block = format_coverage_block(cov)
    assert "one Event's day and the 21 days either side of it only" in block
    assert "scope_type=event_window" in block
    assert "the rest of the record was not searched this turn" in block
    assert "Do not say it is absent from the record" in block


def test_event_window_with_unparsed_clinical_notes() -> None:
    cov = _cov(
        unextracted_or_pending_sources=2,
        pending_by_reason={"clinical_note_unextracted": 2},
        retrieval_capped=True, facts_retrieved=4,
    )
    assert cov.completeness == "narrowed_scope"
    assert cov.limits == ("narrowed_scope", "truncated_retrieval", "has_unextracted_sources")
    block = format_coverage_block(cov)
    assert "2 sources (2 clinical notes not yet extracted)" in block
    assert "the cap is 500 and more matching facts exist than were shown" in block


def test_full_imported_record_wording_needs_the_whole_record() -> None:
    """An Event window never reaches full_imported_record; the same counts
    over the whole record do, and only then may an answer say "not in
    your imported records"."""
    window = _cov()
    whole = _cov(scope_type="whole_record")
    assert window.completeness == "narrowed_scope"
    assert whole.completeness == "full_imported_record"
    assert "not found in the imported records" in format_coverage_block(whole)
    assert "not found in the imported records" not in format_coverage_block(window)


def test_event_window_scope_is_a_known_scope() -> None:
    assert ei.EI_SCOPE_TYPE in rc._SCOPE_WORDS


# ---------------------------------------------------------------------------
# build_ei_coverage, with a recording session


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def one(self) -> tuple[Any, ...]:
        return self._rows[0]

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows

    def scalar_one(self) -> Any:
        return self._rows[0][0]


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _CountDB:
    """Answers the window count, then the record fact row, then the
    source rows. Records each statement."""

    def __init__(self, window: int = 3, fail_window: bool = False) -> None:
        self.statements: list[Any] = []
        self.window = window
        self.fail_window = fail_window

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        n = len(self.statements)
        if n == 1:
            if self.fail_window:
                raise RuntimeError("db down")
            return _Result([(self.window,)])
        if n == 2:
            return _Result([(120, 0, 0, datetime(2009, 3, 1, tzinfo=UTC),
                             datetime(2026, 11, 30, tzinfo=UTC))])
        return _Result([
            ("clinical_note", None, "true", "900", None, None, False, None, None, 1),
            ("fhir_bundle", None, None, None, None, None, False, None, None, 3),
        ])


def _compiled(stmt: Any) -> tuple[str, dict[str, Any]]:
    c = stmt.compile(dialect=cast(Any, postgresql).dialect())
    return str(c), dict(c.params)


async def _build(db: _CountDB, payload: dict[str, Any] | None = None,
                 **kw: Any) -> RetrievalCoverage:
    args: dict[str, Any] = dict(
        person_record_id=REC_A, planner_payload=payload or _payload(),
        payload_chars=1000, searched_text=None, now=NOW,
    )
    args.update(kw)
    return await ei.build_ei_coverage(cast(Any, db), **args)


async def test_window_holding_only_shown_facts_is_not_capped() -> None:
    db = _CountDB(window=0)
    cov = await _build(db)
    assert cov.scope_type == "event_window"
    assert cov.facts_retrieved == 3
    assert cov.retrieval_limit == ei.EI_WINDOW_CLINICAL_LIMIT
    assert cov.retrieval_capped is False
    assert cov.facts_total_in_record == 120
    assert cov.sources_total_in_record == 4
    assert cov.pending_by_reason == {"clinical_note_unextracted": 1}
    assert cov.completeness == "narrowed_scope"
    assert cov.limits == ("narrowed_scope", "has_unextracted_sources")


async def test_window_with_unshown_facts_is_capped() -> None:
    cov = await _build(_CountDB(window=1))
    assert cov.retrieval_capped is True
    assert "truncated_retrieval" in cov.limits
    assert cov.completeness == "narrowed_scope"


async def test_failed_window_count_is_treated_as_capped() -> None:
    db = _CountDB(fail_window=True)
    cov = await _build(db)
    assert cov.retrieval_capped is True
    # The record counts still ran in their own savepoint.
    assert cov.facts_total_in_record == 120


async def test_clipped_payload_is_capped() -> None:
    cov = await _build(_CountDB(window=0), payload_chars=ei.EI_PAYLOAD_CHAR_CAP + 5)
    assert cov.retrieval_capped is True


async def test_short_terms_only_count_when_the_anchor_came_from_words() -> None:
    worded = await _build(_CountDB(), searched_text="did I have a CT scan")
    explicit = await _build(_CountDB(), searched_text=None)
    assert worded.unsearched_short_terms == 1
    assert "short_terms_not_searched" in worded.limits
    assert explicit.unsearched_short_terms == 0


async def test_every_count_is_filtered_to_the_record() -> None:
    db = _CountDB()
    await _build(db)
    assert len(db.statements) == 3
    window_sql, window_params = _compiled(db.statements[0])
    assert "extracted_facts.person_record_id = %(person_record_id_1)s" in window_sql
    assert window_params["person_record_id_1"] == REC_A
    assert REC_B not in window_params.values()
    # Window bounds are the anchor day +-21 days, wearable methods left out.
    assert datetime(2024, 5, 11, 15, 0, tzinfo=UTC) in window_params.values()
    assert datetime(2024, 6, 22, 15, 0, tzinfo=UTC) in window_params.values()
    assert "NOT IN" in window_sql
    # Facts the model was shown are left out of the unshown count.
    assert "extracted_facts.id NOT IN" in window_sql
    for stmt in db.statements[1:]:
        sql, params = _compiled(stmt)
        assert REC_A in params.values()
        assert REC_B not in params.values()
    # Nothing keyed by user or demo visitor is read.
    for stmt in db.statements:
        sql, _ = _compiled(stmt)
        for table in ("conversations", "episodes", "topics", "users", "memberships"):
            assert not re.search(rf"\bFROM {table}\b|\bJOIN {table}\b", sql), (table, sql)


def test_build_ei_coverage_takes_no_user_or_visitor_argument() -> None:
    import inspect

    params = set(inspect.signature(ei.build_ei_coverage).parameters)
    assert params == {
        "db", "person_record_id", "planner_payload", "payload_chars",
        "searched_text", "now",
    }


# ---------------------------------------------------------------------------
# Prompt


def test_ei_v4_is_live_with_the_general_ask_absence_rules() -> None:
    reg = get_registry()
    p = reg.get("episode_intelligence")
    assert p.version == 4
    assert p.source_file == "episode_intelligence.v4.yaml"
    assert "{coverage_block}" in p.user_template
    assert "{event_window}" in p.user_template
    flat = " ".join(p.system.split())
    assert '"not retrieved" versus "not imported"' in flat
    assert "Event Intelligence never searches the whole record." in flat
    # Each v7 absence bullet is carried over word for word.
    ask = reg.get("general_ask@7").system
    start = ask.index("- Follow the coverage block's absence rule.")
    end = ask.index("- Other instructions here")
    v7_bullets = [ln for ln in ask[start:end].splitlines() if ln.strip()]
    missing = [ln for ln in v7_bullets if ln not in p.system]
    assert not missing, missing[:3]
    # v3 rules survive apart from the reworded machinery example.
    v3 = reg.get("episode_intelligence@3")
    reworded = {
        '  what it lacks in plain words: "no anesthesia record is on file for',
        '  this".',
    }
    gone = [ln for ln in v3.system.splitlines()
            if ln.strip() and ln not in p.system and ln not in reworded]
    assert not gone, gone[:3]
    assert p.content_sha256 != v3.content_sha256


def test_ei_v4_renders_coverage_outside_the_evidence_markers() -> None:
    p = get_registry().get("episode_intelligence")
    block = format_coverage_block(_cov())
    window = ei.event_window_text(ei.anchor_day(_payload(), now=NOW))
    rendered = p.render(
        anchor_fact_id=_fid(), anchor_label="Knee arthroscopy", anchor_date=ANCHOR_DAY,
        match_confidence="high", match_explanation="explicit",
        planner_json="{}", event_window=window, coverage_block=block,
        question="Did I have shoulder surgery?",
    )
    end = rendered.index("<<<END EVIDENCE>>>")
    assert end < rendered.index(window) < rendered.index(block)
    assert rendered.index(block) < rendered.index("Did I have shoulder surgery?")
    assert rendered.count("<<<END EVIDENCE>>>") == 1
    assert "follow the absence rule in the retrieval coverage block" in " ".join(
        rendered.split(),
    )


# ---------------------------------------------------------------------------
# run_episode_intelligence wiring


class _RunDB:
    """Enough of an AsyncSession for run_episode_intelligence."""

    def __init__(self, conv: Conversation | None = None) -> None:
        self.added: list[Any] = []
        self.conv = conv
        self.commits = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for o in self.added:
            if getattr(o, "id", "x") is None:
                o.id = uuid.uuid4()

    async def commit(self) -> None:
        await self.flush()
        self.commits += 1

    async def get(self, model: Any, key: Any) -> Any:
        if model is Conversation and self.conv is not None and self.conv.id == key:
            return self.conv
        return None


def _user(consent: bool = True) -> Any:
    from ownchart.tests.conftest import _synthetic_user
    u = _synthetic_user(user_id=USER_ID)
    u.phi_consent_granted = consent
    return u


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"coverage_calls": [], "planner_calls": [], "tool": None}

    async def _setting(db: Any, user: Any, key: str) -> Any:
        return seen.get(key, "full" if key == "ai.privacy_mode" else None)

    async def _plan(db: Any, **kw: Any) -> Any:
        seen["planner_calls"].append(kw)
        return seen.get("payload", _payload())

    async def _coverage(db: Any, **kw: Any) -> RetrievalCoverage:
        seen["coverage_calls"].append(kw)
        return _cov(
            unextracted_or_pending_sources=1,
            pending_by_reason={"clinical_note_unextracted": 1},
        )

    async def _call(db: Any, user: Any, prompt: Any, **kw: Any) -> Any:
        seen["prompt"] = prompt
        seen["rendered"] = prompt.render(**kw["user_vars"])
        seen["call_record"] = kw["person_record_id"]

        class _R:
            tool_input: dict[str, Any] | None = seen["tool"] or {
                "short_answer": "It isn't in what I retrieved for this question.",
                "anchor_acknowledgment": "", "what_happened": "",
                "what_they_did": "", "meds_found": "", "meds_missing": "",
                "travel_and_life": "", "body_response": "",
                "body_response_observations": [], "interpretation": "",
                "evidence_summary": "", "follow_up_questions": [],
                "citations": [],
            }
            provider = "anthropic"
            model = "m"
            model_run_id = uuid.uuid4()
            usage: dict[str, Any] = {}
            error = None
        return _R()

    monkeypatch.setattr(ei, "setting_effective", _setting)
    monkeypatch.setattr(ei, "plan_episode_intelligence", _plan)
    monkeypatch.setattr(ei, "build_ei_coverage", _coverage)
    monkeypatch.setattr(ei, "call_with_tool", _call)
    return seen


def _assistant(db: _RunDB) -> ConversationMessage:
    msgs = [o for o in db.added
            if isinstance(o, ConversationMessage) and o.role == "assistant"]
    assert len(msgs) == 1
    return msgs[0]


async def test_coverage_reaches_the_model_and_is_stored(run: dict[str, Any]) -> None:
    db = _RunDB()
    out = await ei.run_episode_intelligence(
        cast(Any, db), _user(), natural_language="Did I have shoulder surgery?",
        question="Did I have shoulder surgery?", person_record_id=REC_A,
    )
    assert out["status"] == "completed"
    assert run["prompt"].version == 4
    assert "Retrieval coverage (computed by OwnChart from the database):" in run["rendered"]
    assert "scope_type=event_window" in run["rendered"]
    assert "1 source (1 clinical notes not yet extracted)" in run["rendered"]
    assert "clinical entries: 2024-06-01 only" in run["rendered"]

    (call,) = run["coverage_calls"]
    assert call["person_record_id"] == REC_A
    assert call["searched_text"] == "Did I have shoulder surgery?"
    assert call["now"] == run["planner_calls"][0]["now"]

    stored = _assistant(db).structured_output or {}
    cov = stored["retrieval_coverage"]
    assert cov["scope_type"] == "event_window"
    assert cov["completeness"] == "narrowed_scope"
    assert cov["pending_by_reason"] == {"clinical_note_unextracted": 1}
    # Existing keys are still there.
    assert stored["short_answer"].startswith("It isn't in what I retrieved")
    assert "citation_audit" in stored
    assert out["candidate"]["retrieval_coverage"] == cov


async def test_explicit_anchor_does_not_count_short_terms(run: dict[str, Any]) -> None:
    db = _RunDB()
    await ei.run_episode_intelligence(
        cast(Any, db), _user(), fact_id=uuid.uuid4(), natural_language="my CT",
        question="my CT", person_record_id=REC_A,
    )
    (call,) = run["coverage_calls"]
    assert call["searched_text"] is None


async def test_safety_answer_also_stores_coverage(run: dict[str, Any]) -> None:
    run["tool"] = {"safety_response": "Please reach out to someone now."}
    db = _RunDB()
    out = await ei.run_episode_intelligence(
        cast(Any, db), _user(), natural_language="x", question="x",
        person_record_id=REC_A,
    )
    assert out["status"] == "completed"
    stored = _assistant(db).structured_output or {}
    assert stored["safety_response"].startswith("Please reach out")
    assert stored["retrieval_coverage"]["scope_type"] == "event_window"


async def test_refused_runs_count_nothing(run: dict[str, Any]) -> None:
    db = _RunDB()
    out = await ei.run_episode_intelligence(
        cast(Any, db), _user(consent=False), natural_language="x",
        question="x", person_record_id=REC_A,
    )
    assert out["status"] == "refused"
    assert run["coverage_calls"] == [] and run["planner_calls"] == []

    run["ai.privacy_mode"] = "off"
    out = await ei.run_episode_intelligence(
        cast(Any, _RunDB()), _user(), natural_language="x", question="x",
        person_record_id=REC_A,
    )
    assert out["status"] == "refused"
    assert run["coverage_calls"] == []


async def test_no_record_counts_nothing(run: dict[str, Any]) -> None:
    out = await ei.run_episode_intelligence(
        cast(Any, _RunDB()), _user(), natural_language="x", question="x",
        person_record_id=None,
    )
    assert out["status"] == "refused"
    assert run["coverage_calls"] == [] and run["planner_calls"] == []


async def test_no_anchor_counts_nothing(run: dict[str, Any]) -> None:
    run["payload"] = None
    db = _RunDB()
    out = await ei.run_episode_intelligence(
        cast(Any, db), _user(), natural_language="Did I have shoulder surgery?",
        question="Did I have shoulder surgery?", person_record_id=REC_A,
    )
    assert out["status"] == "refused"
    assert out["conversation_id"] is None
    assert run["coverage_calls"] == []
    assert not any(isinstance(o, ConversationMessage) for o in db.added)


async def test_seeded_conversation_record_wins_for_coverage(run: dict[str, Any]) -> None:
    conv = Conversation(
        id=uuid.uuid4(), user_id=USER_ID, person_record_id=REC_A, title="t",
        kind="episode_intelligence",
        scope={"type": "whole_record", "status": "running", "demo_session_id": "visitor-a"},
        starred=False, archived=False,
    )
    db = _RunDB(conv)
    await ei.run_episode_intelligence(
        cast(Any, db), _user(), natural_language="x", question="x",
        prefilled_conversation_id=conv.id, person_record_id=REC_B,
        demo_session_id="visitor-b",
    )
    (call,) = run["coverage_calls"]
    assert call["person_record_id"] == REC_A
    assert run["planner_calls"][0]["person_record_id"] == REC_A
    assert run["planner_calls"][0]["demo_session_id"] == "visitor-a"
    assert run["call_record"] == REC_A
    stored = _assistant(db).structured_output or {}
    assert stored["retrieval_coverage"]["scope_type"] == "event_window"


async def test_demo_visitors_get_the_same_coverage_inputs(run: dict[str, Any]) -> None:
    """Coverage takes no visitor input, so two demo visitors asking on the
    shared record build it from the same arguments."""
    run["payload"] = _payload()
    calls = []
    for sid in ("visitor-a", "visitor-b"):
        await ei.run_episode_intelligence(
            cast(Any, _RunDB()), _user(), natural_language="x", question="x",
            person_record_id=REC_A, demo_session_id=sid,
        )
        calls.append(run["coverage_calls"][-1])
    a, b = calls
    assert a.keys() == b.keys()
    assert a["person_record_id"] == b["person_record_id"] == REC_A
    assert a["planner_payload"] == b["planner_payload"]
