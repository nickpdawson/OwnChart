"""Event Intelligence candidates carry the claim label their support earns
(ownchart#107, follow-up to #22).

The `episode` SensemakingCandidate used to be stamped `source_backed`
whatever the answer said. The label now comes from the checked claims and
audit counts:

  * `derive_claim_label` on its own: grounded direct claims, ungrounded
    claims, stripped or fabricated ids, inferred-only and absence-only
    answers, and replies with no `claims` at all;
  * wiring: the stored candidate's label for each of those replies, the
    safety branch, and section ids that named rows the model was not shown;
  * vocabulary: every label is one the EI prompt schema and the
    String(32) column accept (iOS `claimLabelDisplay` renders all three).
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from ownchart.llm import episode_intelligence as ei
from ownchart.llm.citations import (
    LABEL_INFERRED,
    LABEL_SOURCE_BACKED,
    LABEL_UNKNOWN,
    ClaimAudit,
    derive_claim_label,
    filter_citations,
    validate_claims,
)
from ownchart.llm.retrieval_coverage import RetrievalCoverage
from ownchart.models.sensemaking_candidate import SensemakingCandidate
from ownchart.tests.test_claim_citations_eval import (
    _DB,
    REC_A,
    _cov,
    _ei_reply,
    _payload,
    _Result,
    _user,
)

PROMPTS = Path(__file__).resolve().parents[1] / "prompts"


def _uid() -> str:
    return str(uuid.uuid4())


def _label(
    raw_claims: object,
    *,
    shown: set[uuid.UUID],
    citations: list[dict[str, Any]] | None = None,
    completeness: str | None = None,
) -> str:
    """Run the same checks EI runs, then derive the label."""
    claims, claim_audit = validate_claims(
        raw_claims, fact_ids=shown, source_ids=shown, completeness=completeness,
    )
    accepted, audit = filter_citations(
        citations or [], fact_ids=shown, source_ids=shown, anchor_ids=shown,
    )
    return derive_claim_label(claims, claim_audit, audit, cited=len(accepted))


# ---------------------------------------------------------------------------
# derive_claim_label


def test_all_direct_claims_grounded_is_source_backed() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    label = _label(
        [
            {"statement": "Knee arthroscopy on June 1.", "fact_ids": [str(a)],
             "support": "direct"},
            {"statement": "Discharged the same day.", "source_ids": [str(b)],
             "support": "direct"},
        ],
        shown={a, b},
        citations=[{"citation_type": "fact", "subject_id": str(a)}],
    )
    assert label == LABEL_SOURCE_BACKED


def test_grounded_direct_plus_retrieved_absence_is_source_backed() -> None:
    """A "not retrieved" claim asserts nothing about the record's content,
    so it does not pull a fully cited answer down."""
    a = uuid.uuid4()
    label = _label(
        [
            {"statement": "Knee arthroscopy on June 1.", "fact_ids": [str(a)],
             "support": "direct"},
            {"statement": "No anesthesia note was retrieved.",
             "support": "absent_in_retrieved"},
        ],
        shown={a},
    )
    assert label == LABEL_SOURCE_BACKED


@pytest.mark.parametrize("inferred_ids", [False, True])
def test_grounded_direct_plus_inference_is_inferred(inferred_ids: bool) -> None:
    """One cited fact must not lend the source-backed badge to an
    interpretation beside it, cited or not."""
    a, b = uuid.uuid4(), uuid.uuid4()
    label = _label(
        [
            {"statement": "Knee arthroscopy on June 1.", "fact_ids": [str(a)],
             "support": "direct"},
            {"statement": "The slow recovery was likely the long flight.",
             "fact_ids": [str(b)] if inferred_ids else [], "support": "inferred"},
        ],
        shown={a, b},
    )
    assert label == LABEL_INFERRED


def test_one_ungrounded_claim_among_grounded_is_not_source_backed() -> None:
    a = uuid.uuid4()
    label = _label(
        [
            {"statement": "Knee arthroscopy on June 1.", "fact_ids": [str(a)],
             "support": "direct"},
            {"statement": "You were on warfarin.", "fact_ids": [], "support": "direct"},
        ],
        shown={a},
    )
    assert label == LABEL_UNKNOWN


def test_fabricated_id_on_one_claim_is_not_source_backed() -> None:
    a = uuid.uuid4()
    label = _label(
        [
            {"statement": "Knee arthroscopy.", "fact_ids": [str(a)], "support": "direct"},
            {"statement": "Shoulder surgery.", "fact_ids": [_uid()], "support": "direct"},
        ],
        shown={a},
    )
    assert label == LABEL_UNKNOWN


def test_claim_that_kept_a_real_id_but_lost_a_fake_one_is_not_source_backed() -> None:
    """The claim stays grounded, but the reply named a row the model was
    not shown; the overall label does not vouch for it."""
    a = uuid.uuid4()
    label = _label(
        [{"statement": "Knee arthroscopy.", "fact_ids": [str(a), _uid()],
          "support": "direct"}],
        shown={a},
    )
    assert label == LABEL_UNKNOWN


def test_all_claims_stripped_is_not_source_backed() -> None:
    label = _label(
        [
            {"statement": "Knee arthroscopy.", "fact_ids": [_uid()], "support": "direct"},
            {"statement": "Probably recovered.", "fact_ids": [_uid()],
             "support": "inferred"},
        ],
        shown={uuid.uuid4()},
    )
    assert label == LABEL_UNKNOWN


def test_imported_absence_outside_a_full_search_is_not_source_backed() -> None:
    a = uuid.uuid4()
    label = _label(
        [
            {"statement": "Knee arthroscopy.", "fact_ids": [str(a)], "support": "direct"},
            {"statement": "No anesthesia note in your imported records.",
             "support": "absent_in_imported"},
        ],
        shown={a},
        completeness="event_window",
    )
    assert label == LABEL_UNKNOWN


def test_inferred_claims_only_are_inferred() -> None:
    a = uuid.uuid4()
    label = _label(
        [
            {"statement": "Recovery looks typical.", "fact_ids": [str(a)],
             "support": "inferred"},
            {"statement": "Likely outpatient.", "support": "inferred"},
        ],
        shown={a},
        citations=[{"citation_type": "fact", "subject_id": str(a)}],
    )
    assert label == LABEL_INFERRED


def test_inferred_plus_retrieved_absence_is_inferred() -> None:
    label = _label(
        [
            {"statement": "Likely outpatient.", "support": "inferred"},
            {"statement": "No anesthesia note retrieved.",
             "support": "absent_in_retrieved"},
        ],
        shown=set(),
    )
    assert label == LABEL_INFERRED


@pytest.mark.parametrize("support", ["absent_in_retrieved", "absent_in_imported"])
def test_absence_claims_only_are_unknown(support: str) -> None:
    label = _label(
        [{"statement": "No anesthesia note.", "support": support}],
        shown=set(),
        completeness="full_imported_record",
    )
    assert label == LABEL_UNKNOWN


def test_legacy_reply_with_accepted_citations_is_source_backed() -> None:
    a = uuid.uuid4()
    label = _label(None, shown={a}, citations=[{"citation_type": "fact",
                                                  "subject_id": str(a)}])
    assert label == LABEL_SOURCE_BACKED


def test_legacy_reply_without_citations_is_unknown() -> None:
    assert _label(None, shown={uuid.uuid4()}) == LABEL_UNKNOWN
    assert _label([], shown={uuid.uuid4()}, citations=[]) == LABEL_UNKNOWN


def test_legacy_reply_with_a_fabricated_citation_is_unknown() -> None:
    a = uuid.uuid4()
    label = _label(
        None, shown={a},
        citations=[
            {"citation_type": "fact", "subject_id": str(a)},
            {"citation_type": "fact", "subject_id": _uid()},
        ],
    )
    assert label == LABEL_UNKNOWN


def test_unverifiable_or_malformed_flat_citations_do_not_downgrade() -> None:
    """A citation type the app cannot check is dropped, but it did not
    name a row outside the evidence."""
    a = uuid.uuid4()
    label = _label(
        None, shown={a},
        citations=[
            {"citation_type": "fact", "subject_id": str(a)},
            {"citation_type": "episode", "subject_id": _uid()},
            cast(dict[str, Any], "not-a-dict"),
        ],
    )
    assert label == LABEL_SOURCE_BACKED


def test_unusable_claims_are_unknown_even_with_citations() -> None:
    """A reply that sent `claims` but none survived checking does not fall
    back to the flat list: the anchor fact is always citable, so one
    citation of it proves nothing about the answer."""
    a = uuid.uuid4()
    cite = [{"citation_type": "fact", "subject_id": str(a)}]
    assert _label("nonsense", shown={a}, citations=cite) == LABEL_UNKNOWN
    assert _label([None, 3, {"statement": ""}], shown={a}, citations=cite) == LABEL_UNKNOWN


def test_section_ids_stripped_after_validation_downgrade() -> None:
    """EI adds section `cited_fact_ids` drops to the claim audit after
    validate_claims; the helper reads that total."""
    a = uuid.uuid4()
    claims, claim_audit = validate_claims(
        [{"statement": "Knee arthroscopy.", "fact_ids": [str(a)], "support": "direct"}],
        fact_ids={a}, source_ids={a},
    )
    assert derive_claim_label(claims, claim_audit, None, cited=1) == LABEL_SOURCE_BACKED
    claim_audit.claim_ids_stripped += 1
    assert derive_claim_label(claims, claim_audit, None, cited=1) == LABEL_UNKNOWN


def test_claim_flag_alone_is_enough_to_downgrade() -> None:
    """A claims list carrying `ungrounded` with a zero audit (replayed or
    hand-built) still cannot read as source-backed."""
    a = str(uuid.uuid4())
    claims = [{"statement": "x", "fact_ids": [a], "support": "direct", "ungrounded": True}]
    assert derive_claim_label(claims, ClaimAudit(), None, cited=1) == LABEL_UNKNOWN


# ---------------------------------------------------------------------------
# Event Intelligence wiring


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    async def _setting(db: Any, user: Any, key: str) -> Any:
        return "full" if key == "ai.privacy_mode" else None

    async def _plan(db: Any, **kw: Any) -> Any:
        return seen["payload"]

    async def _coverage(db: Any, **kw: Any) -> RetrievalCoverage:
        return _cov(scope_type="event_window")

    async def _call(db: Any, user: Any, prompt: Any, **kw: Any) -> Any:
        return _Result(seen["reply"])

    monkeypatch.setattr(ei, "setting_effective", _setting)
    monkeypatch.setattr(ei, "plan_episode_intelligence", _plan)
    monkeypatch.setattr(ei, "build_ei_coverage", _coverage)
    monkeypatch.setattr(ei, "call_with_tool", _call)
    return seen


async def _candidate(run: dict[str, Any], reply: dict[str, Any]) -> SensemakingCandidate:
    anchor, source, condition = run["ids"]
    run["payload"] = _payload(anchor, source, condition)
    run["reply"] = reply
    db = _DB()
    await ei.run_episode_intelligence(
        cast(Any, db), _user(), natural_language="knee", question="What happened?",
        person_record_id=REC_A,
    )
    (cand,) = [o for o in db.added if isinstance(o, SensemakingCandidate)]
    return cand


@pytest.fixture
def ids(run: dict[str, Any]) -> tuple[str, str, str]:
    run["ids"] = (_uid(), _uid(), _uid())
    return cast(tuple[str, str, str], run["ids"])


async def test_ei_grounded_direct_claims_store_source_backed(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    anchor, source, _ = ids
    cand = await _candidate(run, _ei_reply(
        citations=[{"citation_type": "fact", "subject_id": anchor}],
        claims=[{"statement": "You had a knee arthroscopy.", "fact_ids": [anchor],
                 "source_ids": [source], "support": "direct"}],
    ))
    assert cand.candidate_type == "episode"
    assert cand.claim_label == "source_backed"


async def test_ei_response_carries_the_stored_label(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    anchor, source, condition = ids
    run["payload"] = _payload(anchor, source, condition)
    run["reply"] = _ei_reply(claims=[
        {"statement": "You had a knee arthroscopy.", "fact_ids": [anchor],
         "support": "direct"},
        {"statement": "Recovery looks typical.", "support": "inferred"},
    ])
    db = _DB()
    out = await ei.run_episode_intelligence(
        cast(Any, db), _user(), natural_language="knee", question="q",
        person_record_id=REC_A,
    )
    (cand,) = [o for o in db.added if isinstance(o, SensemakingCandidate)]
    assert cand.claim_label == "inferred"
    assert out["candidate"]["claim_label"] == "inferred"


async def test_ei_one_ungrounded_claim_stores_unknown(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    anchor, _, _ = ids
    cand = await _candidate(run, _ei_reply(
        claims=[
            {"statement": "You had a knee arthroscopy.", "fact_ids": [anchor],
             "support": "direct"},
            {"statement": "You also had shoulder surgery.", "fact_ids": [_uid()],
             "support": "direct"},
        ],
    ))
    assert cand.claim_label == "unknown"


async def test_ei_all_claims_ungrounded_stores_unknown(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    cand = await _candidate(run, _ei_reply(
        claims=[
            {"statement": "You had shoulder surgery.", "fact_ids": [_uid()],
             "support": "direct"},
            {"statement": "You were on warfarin.", "support": "direct"},
        ],
    ))
    assert cand.claim_label == "unknown"


async def test_ei_inferred_only_stores_inferred(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    _, _, condition = ids
    cand = await _candidate(run, _ei_reply(
        claims=[{"statement": "Recovery looks typical.", "fact_ids": [condition],
                 "support": "inferred"}],
    ))
    assert cand.claim_label == "inferred"


async def test_ei_absence_only_stores_unknown(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    cand = await _candidate(run, _ei_reply(
        claims=[{"statement": "No anesthesia note was retrieved.",
                 "support": "absent_in_retrieved"}],
    ))
    assert cand.claim_label == "unknown"


async def test_ei_legacy_reply_with_citation_stores_source_backed(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    anchor, _, _ = ids
    cand = await _candidate(run, _ei_reply(
        citations=[{"citation_type": "fact", "subject_id": anchor}],
    ))
    assert cand.claim_label == "source_backed"


async def test_ei_legacy_reply_without_citations_stores_unknown(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    cand = await _candidate(run, _ei_reply())
    assert cand.claim_label == "unknown"


async def test_ei_fabricated_section_id_stores_unknown(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    anchor, _, _ = ids
    cand = await _candidate(run, _ei_reply(
        what_happened={"summary": "s", "cited_fact_ids": [anchor, _uid()]},
        claims=[{"statement": "You had a knee arthroscopy.", "fact_ids": [anchor],
                 "support": "direct"}],
    ))
    assert cand.claim_label == "unknown"


async def test_ei_model_cannot_set_its_own_label(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    cand = await _candidate(run, _ei_reply(
        claim_label="source_backed",
        claims=[{"statement": "You were on warfarin.", "support": "direct"}],
    ))
    assert cand.claim_label == "unknown"


async def test_ei_safety_branch_stays_unknown(
    run: dict[str, Any], ids: tuple[str, str, str],
) -> None:
    anchor, _, _ = ids
    cand = await _candidate(run, _ei_reply(
        safety_response="Please reach out to 988.",
        claims=[{"statement": "x", "fact_ids": [anchor], "support": "direct"}],
    ))
    assert cand.candidate_type == "safety_response"
    assert cand.claim_label == "unknown"


# ---------------------------------------------------------------------------
# Vocabulary


def _ei_prompt_label_enum() -> set[str]:
    """The claim_label enum in the newest EI prompt's citation schema."""
    newest = max(
        PROMPTS.glob("episode_intelligence.v*.yaml"),
        key=lambda p: int(re.search(r"\.v(\d+)\.yaml$", p.name).group(1)),  # type: ignore[union-attr]
    )
    found: set[str] = set()

    def _walk(v: object) -> None:
        if isinstance(v, dict):
            label = v.get("claim_label")
            if isinstance(label, dict) and isinstance(label.get("enum"), list):
                found.update(label["enum"])
            for x in v.values():
                _walk(x)
        elif isinstance(v, list):
            for x in v:
                _walk(x)

    _walk(yaml.safe_load(newest.read_text()))
    return found


def test_labels_are_known_vocabulary_and_fit_the_column() -> None:
    labels = {LABEL_SOURCE_BACKED, LABEL_INFERRED, LABEL_UNKNOWN}
    assert labels <= _ei_prompt_label_enum()
    table = cast(Any, SensemakingCandidate.__table__)
    length = table.c.claim_label.type.length
    assert all(len(v) <= length for v in labels)
    # No CHECK constraint restricts the column today; if one is added it
    # must admit these labels.
    for constraint in table.constraints:
        text = str(getattr(constraint, "sqltext", ""))
        if "claim_label" in text:
            assert all(v in text for v in labels)
