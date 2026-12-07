"""Home defects from the 10 November browser audit (ownchart#25).

- one event shown on several cards (connected events per source, repeated
  rows for a future procedure, a merged saved event listed twice);
- the headline naming an older encounter or a seasonal vaccination as the
  "most recent major procedure";
- insights that call the whole record quiet because one stream stopped.

The consolidation, headline and freshness rules are pure functions, so
most tests drive them directly. The endpoint tests patch the DB loaders
and check the wiring, the auth perimeter and the response contract the
web Home page reads.
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from sqlalchemy.dialects import postgresql

from ownchart.routes import home_ai
from ownchart.routes.discover import (
    DiscoverItem,
    DiscoverResponse,
    EvidenceWindow,
    SignalStrength,
)
from ownchart.routes.home_ai import (
    EventRow,
    HomeEvent,
    StreamFreshness,
    consolidate_episodes,
    consolidate_events,
    fold_connected_events,
    format_freshness_lines,
    is_routine_vaccination,
    pick_headline,
    row_date_status,
    split_events,
    stream_aliases,
    unsourced_freshness_claim,
)
from ownchart.tests.conftest import authed_client, denied_client

NOW = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
# sqlalchemy's dialect constructors are untyped.
_PG: Any = postgresql.dialect
SRC_A = uuid.uuid4()
SRC_B = uuid.uuid4()
SRC_C = uuid.uuid4()


def _row(
    label: str,
    when: datetime,
    *,
    fact_type: str = "procedure",
    provenance: str | None = "explicit",
    source: uuid.UUID | None = SRC_A,
    source_label: str | None = "Clinic A summary",
    added: datetime | None = None,
    date_corrected: bool = False,
    label_corrected: bool = False,
    equivalence_key: str | None = None,
    patient_marked: bool = False,
    codes: tuple[str, ...] = (),
    fact_id: uuid.UUID | None = None,
) -> EventRow:
    return EventRow(
        fact_id=fact_id or uuid.uuid4(),
        label=label,
        fact_type=fact_type,
        date_start=when,
        date_provenance=provenance,
        date_corrected=date_corrected,
        label_corrected=label_corrected,
        added_at=added or NOW - timedelta(days=1),
        equivalence_key=equivalence_key,
        source_id=source,
        source_label=source_label,
        patient_marked=patient_marked,
        codes=codes,
    )


# ---------------------------------------------------------------------------
# Event consolidation


def test_same_event_from_three_sources_is_one_card_with_each_source() -> None:
    day = datetime(2026, 10, 3, 9, 0, tzinfo=UTC)
    rows = [
        _row("Knee arthroscopy", day, source=SRC_A, source_label="Clinic A summary"),
        _row("Knee arthroscopy", day.replace(hour=14), source=SRC_A,
             source_label="Clinic A summary"),
        _row("KNEE ARTHROSCOPY.", day, source=SRC_B, source_label="Hospital B FHIR"),
        _row("Knee arthroscopy", day, fact_type="encounter", source=SRC_C,
             source_label="Scanned op note"),
    ]
    events = consolidate_events(rows, NOW)
    assert len(events) == 1
    e = events[0]
    assert len(e.fact_ids) == 4
    assert e.fact_types == ["procedure", "encounter"]
    # Source differences stay inside the card, largest first.
    assert [(s.source_label, s.record_count) for s in e.sources] == [
        ("Clinic A summary", 2),
        ("Hospital B FHIR", 1),
        ("Scanned op note", 1),
    ]
    assert e.date_status == "occurred"


def test_future_procedure_repeated_five_times_is_one_scheduled_event() -> None:
    future = NOW + timedelta(days=20)
    rows = [_row("Colonoscopy", future, source=uuid.uuid4(), source_label=f"S{i}")
            for i in range(5)]
    events = consolidate_events(rows, NOW)
    assert len(events) == 1
    assert events[0].date_status == "scheduled"
    assert len(events[0].sources) == 5
    recent, upcoming = split_events(events, limit=6)
    assert recent == []
    assert [e.label for e in upcoming] == ["Colonoscopy"]


def test_same_label_on_different_days_stays_separate() -> None:
    rows = [
        _row("Physical therapy visit", datetime(2026, 9, 1, tzinfo=UTC)),
        _row("Physical therapy visit", datetime(2026, 9, 8, tzinfo=UTC)),
    ]
    assert len(consolidate_events(rows, NOW)) == 2


def test_shared_clinical_code_merges_different_wordings() -> None:
    day = datetime(2026, 8, 2, 9, tzinfo=UTC)
    rows = [
        _row("Total knee arthroplasty", day, codes=("snomed:609588000",)),
        _row("Knee replacement, right", day, source=SRC_B, source_label="Hospital B FHIR",
             codes=("cpt:27447", "snomed:609588000")),
        _row("Knee replacement, right", day + timedelta(days=60),
             codes=("snomed:609588000",)),
    ]
    events = consolidate_events(rows, NOW)
    # Same code on the same day merges; the follow-up 60 days later does not.
    assert len(events) == 2
    merged = events[1]
    assert len(merged.fact_ids) == 2
    assert len(merged.sources) == 2


def test_ccda_problems_sharing_section_codes_stay_separate() -> None:
    """CCDA puts the section's "Problem" and "Active" codes on every entry."""
    from ownchart.routes.home_ai import event_codes

    day = datetime(2026, 4, 1, 12, tzinfo=UTC)

    def problem(code: str) -> tuple[str, ...]:
        return event_codes({"snomed": [
            {"code": "55607006"}, {"code": code}, {"code": "55561003"},
            # A section code the stoplist does not list.
            {"code": "999999001"},
        ]})

    rows = [
        _row("Hypertension", day, fact_type="condition",
             codes=problem("38341003")),
        _row("Type 2 diabetes", day, fact_type="condition",
             codes=problem("44054006")),
    ]
    assert "snomed:55607006" not in rows[0].codes
    events = consolidate_events(rows, NOW)
    assert sorted(e.label for e in events) == ["Hypertension", "Type 2 diabetes"]
    assert all(e.other_labels == [] for e in events)


def test_shared_laterality_code_across_sources_does_not_merge() -> None:
    from ownchart.routes.home_ai import event_codes

    day = datetime(2026, 4, 1, 12, tzinfo=UTC)
    rows = [
        _row("Right knee osteoarthritis", day, fact_type="condition",
             codes=event_codes({"snomed": [{"code": "239873007"}, {"code": "24028007"}]})),
        _row("Right shoulder impingement", day, fact_type="condition", source=SRC_B,
             codes=event_codes({"snomed": [{"code": "39352004"}, {"code": "24028007"}]})),
    ]
    assert len(consolidate_events(rows, NOW)) == 2


def test_a_row_matching_two_groups_joins_them() -> None:
    day = datetime(2026, 8, 2, tzinfo=UTC)
    rows = [
        _row("Appendectomy", day, codes=()),
        _row("Lap appendectomy", day, codes=("cpt:44970",), source=SRC_B),
        # Same wording as the first, same code as the second.
        _row("Appendectomy", day, codes=("cpt:44970",), source=SRC_C),
    ]
    assert len(consolidate_events(rows, NOW)) == 1


def test_event_codes_reads_ccda_and_plain_shapes() -> None:
    from ownchart.routes.home_ai import event_codes

    coded = {
        "snomed": [{"code": "80146002", "system": "2.16.840.1.113883.6.96"}],
        "icd10": ["K35.80"],
        "other": [{"code": "123"}],
        "rxnorm": [{"code": "860975"}],
    }
    assert event_codes(coded) == ("snomed:80146002", "icd10:K35.80")
    assert event_codes(None) == ()


def test_shared_equivalence_key_merges_different_wordings() -> None:
    day = datetime(2026, 8, 2, tzinfo=UTC)
    rows = [
        _row("Appendectomy", day, equivalence_key="proc:44970|2026-08-02",
             fact_id=_LOW_ID),
        _row("Laparoscopic appendectomy", day, source=SRC_B,
             source_label="Hospital B FHIR", equivalence_key="proc:44970|2026-08-02",
             fact_id=_HIGH_ID),
    ]
    events = consolidate_events(rows, NOW)
    assert len(events) == 1
    assert events[0].label == "Appendectomy"
    assert events[0].other_labels == ["Laparoscopic appendectomy"]


_LOW_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")
_HIGH_ID = uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")


@pytest.mark.parametrize("encounter_first", [True, False])
def test_procedure_leads_encounter_whatever_the_fact_ids(encounter_first: bool) -> None:
    """Regression for #97: the lead was picked by random fact id on a tie."""
    day = datetime(2026, 10, 3, 9, 0, tzinfo=UTC)
    encounter = _row("Knee arthroscopy", day, fact_type="encounter", source=SRC_C,
                     source_label="Scanned op note", fact_id=_LOW_ID)
    procedure = _row("Knee arthroscopy", day, source=SRC_B,
                     source_label="Hospital B FHIR", fact_id=_HIGH_ID)
    rows = [encounter, procedure] if encounter_first else [procedure, encounter]
    e = consolidate_events(rows, NOW)[0]
    assert e.fact_id == str(_HIGH_ID)
    assert e.fact_types == ["procedure", "encounter"]
    assert e.fact_ids == [str(_HIGH_ID), str(_LOW_ID)]


def test_fact_types_rank_clinical_then_unlisted_then_visit_then_relationship() -> None:
    day = datetime(2026, 10, 3, tzinfo=UTC)
    types = ["provider_relationship", "encounter", "some_future_type", "lab_result",
             "condition"]
    rows = [_row("Knee arthroscopy", day, fact_type=t, fact_id=uuid.UUID(int=i))
            for i, t in enumerate(types)]
    e = consolidate_events(rows, NOW)[0]
    assert e.fact_types == ["condition", "lab_result", "some_future_type", "encounter",
                            "provider_relationship"]


def test_same_instant_events_keep_one_order_whatever_the_input_order() -> None:
    day = datetime(2026, 10, 3, 9, tzinfo=UTC)
    a = _row("Knee arthroscopy", day, fact_id=_LOW_ID)
    b = _row("Skin biopsy", day, fact_id=_HIGH_ID)
    first = [e.label for e in consolidate_events([a, b], NOW)]
    second = [e.label for e in consolidate_events([b, a], NOW)]
    assert first == second == ["Skin biopsy", "Knee arthroscopy"]


def test_unlabelled_sources_with_equal_counts_sort_by_source_id() -> None:
    day = datetime(2026, 10, 3, tzinfo=UTC)
    lo, hi = uuid.UUID(int=1), uuid.UUID(int=2)
    rows = [
        _row("Knee arthroscopy", day, source=hi, source_label=None),
        _row("Knee arthroscopy", day, source=lo, source_label=None),
    ]
    e = consolidate_events(rows, NOW)[0]
    assert [s.source_id for s in e.sources] == [str(lo), str(hi)]


def test_same_fact_type_ties_fall_back_to_fact_id() -> None:
    day = datetime(2026, 10, 3, tzinfo=UTC)
    rows = [
        _row("Knee arthroscopy", day, source=SRC_B, fact_id=_HIGH_ID),
        _row("Knee arthroscopy", day, fact_id=_LOW_ID),
    ]
    assert consolidate_events(rows, NOW)[0].fact_id == str(_LOW_ID)


def test_patient_correction_outranks_fact_type() -> None:
    day = datetime(2026, 10, 3, tzinfo=UTC)
    rows = [
        _row("Knee arthroscopy", day, fact_id=_LOW_ID),
        _row("Knee arthroscopy", day, fact_type="encounter", label_corrected=True,
             fact_id=_HIGH_ID),
    ]
    e = consolidate_events(rows, NOW)[0]
    assert e.fact_id == str(_HIGH_ID)
    assert e.fact_types == ["encounter", "procedure"]


def test_stronger_date_outranks_fact_type() -> None:
    day = datetime(2026, 10, 3, tzinfo=UTC)
    rows = [
        _row("Knee arthroscopy", day, provenance="issued_approximate", fact_id=_LOW_ID),
        _row("Knee arthroscopy", day, fact_type="encounter", fact_id=_HIGH_ID),
    ]
    e = consolidate_events(rows, NOW)[0]
    assert e.fact_id == str(_HIGH_ID)
    assert e.date_status == "occurred"


def test_patient_correction_leads_the_card() -> None:
    day = datetime(2026, 7, 4, tzinfo=UTC)
    corrected = _row("Left knee arthroscopy", day, label_corrected=True, source=SRC_B,
                     source_label="Hospital B FHIR")
    rows = [_row("Left knee arthroscopy", day), corrected]
    e = consolidate_events(rows, NOW)[0]
    assert e.fact_id == str(corrected.fact_id)


def test_events_are_newest_first_and_split_past_from_scheduled() -> None:
    rows = [
        _row("Old encounter", datetime(2025, 1, 5, tzinfo=UTC), fact_type="encounter"),
        _row("Recent biopsy", datetime(2026, 11, 1, tzinfo=UTC)),
        _row("Planned MRI", NOW + timedelta(days=3)),
        _row("Planned surgery", NOW + timedelta(days=40)),
    ]
    recent, upcoming = split_events(consolidate_events(rows, NOW), limit=6)
    assert [e.label for e in recent] == ["Recent biopsy", "Old encounter"]
    assert [e.label for e in upcoming] == ["Planned MRI", "Planned surgery"]


def test_added_at_is_the_first_time_any_source_arrived() -> None:
    day = datetime(2026, 6, 1, tzinfo=UTC)
    first = NOW - timedelta(days=30)
    rows = [
        _row("Cataract surgery", day, added=NOW - timedelta(days=2)),
        _row("Cataract surgery", day, source=SRC_B, added=first),
    ]
    assert consolidate_events(rows, NOW)[0].added_at == first


# ---------------------------------------------------------------------------
# Date status


@pytest.mark.parametrize(
    "provenance,corrected,offset,expected",
    [
        ("explicit", False, -1, "occurred"),
        ("explicit", False, 5, "scheduled"),
        ("explicit", True, -1, "patient_set"),
        ("user_canonical", False, -1, "patient_set"),
        ("encounter_proximate", False, -1, "approximate"),
        ("issued_approximate", False, -1, "approximate"),
        (None, False, -1, "uncertain"),
        ("something_else", False, -1, "uncertain"),
    ],
)
def test_row_date_status(
    provenance: str | None, corrected: bool, offset: int, expected: str,
) -> None:
    r = _row("X", NOW + timedelta(days=offset), provenance=provenance,
             date_corrected=corrected)
    assert row_date_status(r, NOW) == expected


def test_group_status_uses_the_strongest_dated_member() -> None:
    day = datetime(2026, 5, 5, tzinfo=UTC)
    rows = [
        _row("Echocardiogram", day, provenance="issued_approximate"),
        _row("Echocardiogram", day, provenance="explicit", source=SRC_B),
    ]
    assert consolidate_events(rows, NOW)[0].date_status == "occurred"


# ---------------------------------------------------------------------------
# Headline


def test_seasonal_vaccination_never_headlines() -> None:
    rows = [
        _row("Influenza vaccine, quadrivalent", datetime(2026, 10, 20, tzinfo=UTC)),
        _row("Knee arthroscopy", datetime(2026, 9, 2, tzinfo=UTC)),
    ]
    events = consolidate_events(rows, NOW)
    assert events[0].routine_vaccination is True
    head = pick_headline(events)
    assert head is not None and head.label == "Knee arthroscopy"


def test_immunization_fact_type_is_routine() -> None:
    assert is_routine_vaccination(["immunization"], ["Seasonal shot"])
    assert is_routine_vaccination(["procedure"], ["COVID-19 vaccine booster"])
    assert not is_routine_vaccination(["procedure"], ["Knee arthroscopy"])


def test_patient_marked_vaccination_can_headline() -> None:
    rows = [
        _row("Rabies vaccine series", datetime(2026, 10, 20, tzinfo=UTC),
             patient_marked=True),
        _row("Knee arthroscopy", datetime(2026, 9, 2, tzinfo=UTC)),
    ]
    head = pick_headline(consolidate_events(rows, NOW))
    assert head is not None and head.label == "Rabies vaccine series"


def test_headline_is_the_newest_event_not_the_highest_ranked_older_one() -> None:
    rows = [
        _row("Hospital admission", datetime(2024, 3, 1, tzinfo=UTC), fact_type="encounter"),
        _row("Skin biopsy", datetime(2026, 11, 2, tzinfo=UTC)),
    ]
    head = pick_headline(consolidate_events(rows, NOW))
    assert head is not None and head.label == "Skin biopsy"


def test_headline_skips_scheduled_and_uncertain_dates() -> None:
    rows = [
        _row("Planned surgery", NOW + timedelta(days=4)),
        _row("Condition from import", datetime(2026, 11, 5, tzinfo=UTC), provenance=None,
             fact_type="condition"),
        _row("Visit near a lab", datetime(2026, 11, 4, tzinfo=UTC),
             provenance="encounter_proximate", fact_type="encounter"),
        _row("Mole removal", datetime(2026, 10, 1, tzinfo=UTC)),
    ]
    head = pick_headline(consolidate_events(rows, NOW))
    assert head is not None and head.label == "Mole removal"


def test_no_headline_when_nothing_qualifies() -> None:
    rows = [_row("Flu shot", datetime(2026, 10, 1, tzinfo=UTC))]
    assert pick_headline(consolidate_events(rows, NOW)) is None


# ---------------------------------------------------------------------------
# Connected events in worth-noticing


def _connected(
    day: str, source: uuid.UUID | None, strength: SignalStrength = "strong",
) -> DiscoverItem:
    start = datetime.fromisoformat(f"{day}T00:00:00+00:00")
    return DiscoverItem(
        id=f"connected_episode:{day}:{source}",
        type="connected_episode",
        title=f"Connected Event: Knee arthroscopy ({day})",
        why_surfaced="X added 5 clinical facts. OwnChart thinks these are parts of one Event.",
        evidence_window=EvidenceWindow(start=start, end=start + timedelta(hours=23)),
        signal_strength=strength,
        suggested_action="Open the Event to see what happened.",
        action_href="/discover?fact=abc",
    )


def test_connected_events_for_one_day_fold_into_one_card_naming_each_source() -> None:
    items = [
        _connected("2026-10-03", SRC_A),
        _connected("2026-10-03", SRC_B, "moderate"),
        _connected("2026-10-03", SRC_C, "moderate"),
        DiscoverItem(
            id="long_gap:2019-2021", type="long_gap", title="A long gap",
            why_surfaced="No clinical events 2019-2021.", evidence_window=None,
            signal_strength="moderate", suggested_action="Look", action_href=None,
        ),
    ]
    names = {str(SRC_A): "Clinic A summary", str(SRC_B): "Hospital B FHIR",
             str(SRC_C): "Scanned op note"}
    out = fold_connected_events(items, names)
    assert [i.type for i in out] == ["connected_episode", "long_gap"]
    kept = out[0]
    assert kept.id == items[0].id
    assert kept.folded_ids == [items[1].id, items[2].id]
    assert "3 sources" in kept.why_surfaced
    for n in names.values():
        assert n in kept.why_surfaced
    # The per-source counts that disagreed are no longer stated.
    assert "5 clinical facts" not in kept.why_surfaced


def test_connected_events_on_different_days_stay_separate() -> None:
    out = fold_connected_events(
        [_connected("2026-10-03", SRC_A), _connected("2026-10-09", SRC_A)],
        {str(SRC_A): "Clinic A summary"},
    )
    assert len(out) == 2
    assert all(i.folded_ids == [] for i in out)
    # A single-source card keeps Discover's own wording.
    assert out[0].why_surfaced.startswith("X added 5")


# ---------------------------------------------------------------------------
# Freshness wording


STREAMS = [
    StreamFreshness(
        kind="wearable", name="Apple Health (iPhone app)",
        first_date=datetime(2019, 1, 3, tzinfo=UTC),
        last_date=datetime(2026, 9, 1, tzinfo=UTC), item_count=120_000,
        last_received_at=datetime(2026, 9, 2, tzinfo=UTC),
    ),
    StreamFreshness(
        kind="connector", name="Mountain Clinic Portal", item_count=812,
        last_successful_sync_at=datetime(2026, 11, 9, tzinfo=UTC), status="connected",
    ),
    StreamFreshness(
        kind="connector", name="Valley Clinic Portal", item_count=40,
        last_successful_sync_at=datetime(2026, 6, 1, tzinfo=UTC), status="expired",
    ),
]


@pytest.mark.parametrize(
    "body",
    [
        "I noticed your record has been quiet since September.",
        "Your whole record has gone quiet lately.",
        "Your chart is stale — worth a sync.",
        "Your data has been silent for two months.",
        # Names Apple Health but still speaks for the whole record.
        "Apple Health stopped in September, so your record has been quiet since.",
    ],
)
def test_record_wide_quiet_claims_are_rejected(body: str) -> None:
    assert unsourced_freshness_claim(body, stream_aliases(STREAMS))


@pytest.mark.parametrize(
    "body",
    [
        "Things have gone quiet since August. Worth a look at your knee follow-up.",
        "Your recent records have been quiet.",
        "Nothing has come in since September across your record.",
        "No new readings since September; your knee dossier is worth a look.",
        "Nothing new has shown up since September.",
        "Your file has been dormant since June.",
    ],
)
def test_review_probe_violations_are_rejected(body: str) -> None:
    assert unsourced_freshness_claim(body, stream_aliases(STREAMS))


@pytest.mark.parametrize(
    "body",
    [
        "Your record shows silent reflux noted at three ENT visits.",
        "Your record shows a 4-year gap between your two colonoscopies.",
        "Your records show you stopped taking metformin in March.",
        "I noticed your blood pressure readings stopped rising after March.",
        "Your record shows the ankle pain went quiet after physical therapy.",
        "I noticed you stopped taking metformin in March.",
        "There is a 4-year gap between your two colonoscopies.",
        "Your notes mention silent reflux twice this year.",
        "No new symptoms were reported at the September visit.",
    ],
)
def test_life_events_are_not_freshness_claims(body: str) -> None:
    assert not unsourced_freshness_claim(body, [])


def test_gap_claim_without_a_named_stream_is_rejected() -> None:
    body = "There's a gap since early September — nothing new has come in."
    assert unsourced_freshness_claim(body, stream_aliases(STREAMS))


@pytest.mark.parametrize(
    "body",
    [
        "Your Apple Health readings stopped on 2026-09-01; the last one arrived "
        "2026-09-02. Clinical records from Mountain Clinic Portal kept arriving.",
        "HealthKit hasn't synced since September 2.",
        "Your Sleep dossier has no new facts since March — worth a look.",
    ],
)
def test_stream_named_claims_pass(body: str) -> None:
    scopes = [*stream_aliases(STREAMS), "Sleep"]
    assert not unsourced_freshness_claim(body, scopes)


def test_insight_without_freshness_language_passes() -> None:
    body = "I noticed three orthopedic visits in six weeks after your fall."
    assert not unsourced_freshness_claim(body, [])


def test_freshness_lines_name_stream_dates_and_last_sync() -> None:
    text = format_freshness_lines(STREAMS)
    lines = text.splitlines()
    assert lines[0].startswith("  - Apple Health (iPhone app) (wearable)")
    assert "items dated 2019-01-03 to 2026-09-01" in lines[0]
    assert "last received 2026-09-02" in lines[0]
    assert "last successful sync 2026-11-09" in lines[1]
    assert "status expired" in lines[2]
    assert "status connected" not in lines[1]
    assert format_freshness_lines([]) == "  (no streams yet)"


def test_home_insight_prompt_v2_carries_the_freshness_rule() -> None:
    p = Path(home_ai.__file__).resolve().parents[1] / "prompts" / "home_insight.v2.yaml"
    data = yaml.safe_load(p.read_text())
    assert data["version"] == 2
    assert "{stream_freshness}" in data["user_template"]
    assert "Never describe the whole record" in data["system"]
    assert "quiet for a\n    while" not in data["system"]


def test_registry_serves_home_insight_v2() -> None:
    from ownchart.llm.prompts import get_registry
    assert get_registry().get("home_insight").version == 2


def test_insight_build_feeds_streams_and_drops_unsourced_claims() -> None:
    src = inspect.getsource(home_ai._build_home_insight)
    assert '"stream_freshness": format_freshness_lines(streams)' in src
    assert "unsourced_freshness_claim(body, stream_aliases(streams))" in src
    # The sync context is the record's, not every connection the user owns.
    assert "ProviderConnection.person_record_id == person_record_id" in src


def test_freshness_loader_is_record_scoped() -> None:
    src = inspect.getsource(home_ai.load_stream_freshness)
    assert src.count("person_record_id == person_record_id") == 3


# ---------------------------------------------------------------------------
# Saved events (episodes)


def _ep(title: str, kind: str, when: datetime | None, *, by: str = "llm",
        primary: uuid.UUID | None = None, display: str | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(), title=title, display_title=display, kind=kind,
        date_start=when, summary=None, created_by=by, primary_fact_id=primary,
    )


def test_saved_event_with_two_kinds_is_one_card() -> None:
    day = datetime(2026, 10, 3, 8, tzinfo=UTC)
    planner = _ep("Knee surgery", "surgery", day)
    mine = _ep("Knee surgery.", "injury", day.replace(hour=20), by="user")
    out = consolidate_episodes([planner, mine])
    assert len(out) == 1
    assert out[0].id == str(mine.id)
    assert out[0].kinds == ["injury", "surgery"]
    assert out[0].duplicate_ids == [str(planner.id)]


def test_saved_events_sharing_a_primary_fact_merge_despite_titles() -> None:
    fid = uuid.uuid4()
    a = _ep("Appendectomy", "surgery", datetime(2023, 6, 1, tzinfo=UTC), primary=fid)
    b = _ep("June hospital stay", "hospitalization", datetime(2023, 6, 2, tzinfo=UTC),
            primary=fid)
    out = consolidate_episodes([a, b])
    assert len(out) == 1
    assert out[0].kinds == ["surgery", "hospitalization"]


def test_distinct_saved_events_stay_separate_and_ordered() -> None:
    a = _ep("Knee surgery", "surgery", datetime(2026, 10, 3, tzinfo=UTC))
    b = _ep("Knee surgery", "surgery", datetime(2025, 2, 3, tzinfo=UTC))
    c = _ep("Undated note", "other", None)
    out = consolidate_episodes([a, b, c])
    assert [e.id for e in out] == [str(a.id), str(b.id), str(c.id)]


def test_home_episode_query_hides_merged_duplicates() -> None:
    src = inspect.getsource(home_ai.get_home_ai_partner)
    assert ".where(_not_merged_clause(demo))" in src
    assert "consolidate_episodes(eps)" in src


def test_merged_filter_keeps_seeded_events_on_demo() -> None:
    """A demo visitor's merge must not hide a seeded Event for everyone."""
    def sql(demo: bool) -> str:
        return str(home_ai._not_merged_clause(demo).compile(dialect=_PG()))

    assert sql(False) == "episodes.merged_into_id IS NULL"
    assert "episodes.merged_into_id IS NULL OR episodes.created_by !=" in sql(True)


# ---------------------------------------------------------------------------
# /api/home/events


HOME_EVENTS = "/api/home/events"


def test_home_events_403_on_record_access_revoked(app_fixture: Any) -> None:
    r = denied_client(app_fixture, code="record_access_revoked").get(HOME_EVENTS)
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "record_access_revoked"


def test_home_events_403_on_no_memberships(app_fixture: Any) -> None:
    r = denied_client(app_fixture, code="no_memberships").get(HOME_EVENTS)
    assert r.status_code == 403


@pytest.fixture
def patched_home(monkeypatch: pytest.MonkeyPatch, app_fixture: Any) -> dict[str, Any]:
    from ownchart.core.db import get_session

    seen: dict[str, Any] = {}
    today = datetime.now(UTC)
    day = (today - timedelta(days=30)).replace(hour=12, minute=0, second=0, microsecond=0)

    async def _rows(db: Any, record_id: uuid.UUID) -> list[EventRow]:
        seen["rows_record"] = record_id
        return [
            _row("Knee arthroscopy", day, source=SRC_A, source_label="Clinic A summary"),
            _row("Knee arthroscopy", day, source=SRC_B, source_label="Hospital B FHIR"),
            _row("Influenza vaccine", day + timedelta(days=5)),
            _row("Planned MRI", today + timedelta(days=9)),
        ]

    async def _fresh(db: Any, record_id: uuid.UUID) -> list[StreamFreshness]:
        seen["fresh_record"] = record_id
        return STREAMS[:2]

    async def _discover(
        *, ctx: Any, db: Any, limit: int, include_dismissed: bool,
    ) -> DiscoverResponse:
        seen["discover"] = (ctx.active_record_id, limit, include_dismissed)
        return DiscoverResponse(items=[
            _connected("2026-10-03", SRC_A), _connected("2026-10-03", SRC_B),
        ])

    async def _names(db: Any, items: Any, record_id: uuid.UUID) -> dict[str, str]:
        seen["names_record"] = record_id
        return {str(SRC_A): "Clinic A summary", str(SRC_B): "Hospital B FHIR"}

    async def _session() -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(home_ai, "load_event_rows", _rows)
    monkeypatch.setattr(home_ai, "load_stream_freshness", _fresh)
    monkeypatch.setattr(home_ai, "get_discover", _discover)
    monkeypatch.setattr(home_ai, "_source_names", _names)
    app_fixture.dependency_overrides[get_session] = _session
    return seen


def test_home_events_contract(app_fixture: Any, patched_home: dict[str, Any]) -> None:
    rid = uuid.uuid4()
    c = authed_client(app_fixture, active_record_id=rid, role="viewer")
    r = c.get(HOME_EVENTS)
    assert r.status_code == 200, r.text
    body = r.json()

    assert set(body) == {"headline", "recent", "upcoming", "freshness", "worth_noticing"}
    # One card for the two-source arthroscopy, one for the flu shot.
    assert [e["label"] for e in body["recent"]] == ["Influenza vaccine", "Knee arthroscopy"]
    knee = body["recent"][1]
    assert [s["source_label"] for s in knee["sources"]] == [
        "Clinic A summary", "Hospital B FHIR",
    ]
    assert body["headline"]["label"] == "Knee arthroscopy"
    assert body["upcoming"][0]["label"] == "Planned MRI"
    assert body["upcoming"][0]["date_status"] == "scheduled"
    assert [f["name"] for f in body["freshness"]] == [
        "Apple Health (iPhone app)", "Mountain Clinic Portal",
    ]
    assert len(body["worth_noticing"]) == 1
    assert len(body["worth_noticing"][0]["folded_ids"]) == 1

    # Every loader saw the active record.
    assert patched_home["rows_record"] == rid
    assert patched_home["fresh_record"] == rid
    assert patched_home["names_record"] == rid
    assert patched_home["discover"] == (rid, 100, False)


def test_home_events_makes_no_model_call(
    app_fixture: Any, patched_home: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic: no model call and no consent check, so Home gets
    events whether AI is on, off or declined."""
    called: list[str] = []

    async def _boom(*a: Any, **k: Any) -> None:
        called.append("llm")
        raise AssertionError("no model call on /api/home/events")

    monkeypatch.setattr("ownchart.llm.call_with_tool", _boom)
    r = authed_client(app_fixture).get(HOME_EVENTS)
    assert r.status_code == 200
    assert called == []
    src = inspect.getsource(home_ai.get_home_events)
    assert "call_with_tool" not in src
    assert "phi_consent" not in src


def test_home_events_handler_declares_auth_context() -> None:
    from typing import get_type_hints

    from ownchart.core.auth_context import AuthContext

    hints = get_type_hints(home_ai.get_home_events, include_extras=False)
    assert hints["ctx"] is AuthContext


def test_home_event_model_fields_match_web_contract() -> None:
    # web/lib/api.ts HomeEvent reads exactly these fields.
    assert set(HomeEvent.model_fields) == {
        "key", "fact_id", "fact_ids", "label", "other_labels", "fact_types",
        "date_start", "date_status", "added_at", "sources",
        "routine_vaccination", "patient_marked",
    }


# ---------------------------------------------------------------------------
# load_event_rows with a fake session: provenance, corrections, rejections


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _FakeDB:
    def __init__(self, *results: list[Any]) -> None:
        self._results = list(results)
        self.statements: list[Any] = []

    async def execute(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        return _Result(self._results.pop(0))


def _fact(label: str, when: datetime | None, provenance: str | None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(), label=label, description=None, date_start=when, date_end=None,
        display_label=None, fact_type="procedure", date_provenance=provenance,
        created_at=NOW - timedelta(days=2), equivalence_key=None,
        evidence_anchor_ids=[], significance_source=None,
        coded_concepts={"snomed": [{"code": "1"}]},
    )


async def test_load_event_rows_applies_corrections_and_drops_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.retrieval.effective import apply_assertions

    rid = uuid.uuid4()
    explicit = _fact("Biopsy", datetime(2026, 10, 1, tzinfo=UTC), "explicit")
    rejected = _fact("Wrong surgery", datetime(2026, 10, 2, tzinfo=UTC), "explicit")
    import_dated = _fact("Old condition", datetime(2026, 11, 1, tzinfo=UTC), None)
    redated = _fact("Fracture repair", datetime(2026, 11, 2, tzinfo=UTC),
                    "encounter_proximate")

    def assertion(kind: str, **kw: Any) -> Any:
        return SimpleNamespace(
            assertion_type=kind, created_at=NOW, id=uuid.uuid4(),
            canonical_label=kw.get("label"), canonical_description=None,
            canonical_date_start=kw.get("date"), canonical_date_end=None, reason=None,
        )

    by_fact = {
        rejected.id: [assertion("reject")],
        import_dated.id: [],
        redated.id: [assertion("correct", date=datetime(2026, 9, 9, tzinfo=UTC))],
    }

    async def _effective(
        db: Any, facts: list[Any], *, person_record_id: uuid.UUID,
    ) -> list[Any]:
        assert person_record_id == rid
        return [apply_assertions(f, by_fact.get(f.id, ())) for f in facts]

    async def _anchors(db: Any, ids: Any, record_id: uuid.UUID) -> dict[Any, Any]:
        assert record_id == rid
        list(ids)
        return {}

    monkeypatch.setattr(home_ai, "effective_facts", _effective)
    monkeypatch.setattr(home_ai, "_anchor_sources", _anchors)
    # SQL already filtered provenance for the newest list; the corrected
    # list is read whatever its provenance.
    db = _FakeDB([explicit, rejected], [import_dated, redated])
    rows = await home_ai.load_event_rows(db, rid)  # type: ignore[arg-type]

    by_label = {r.label: r for r in rows}
    assert set(by_label) == {"Biopsy", "Fracture repair"}
    assert by_label["Fracture repair"].date_corrected is True
    assert by_label["Fracture repair"].date_start == datetime(2026, 9, 9, tzinfo=UTC)
    assert by_label["Biopsy"].codes == ("snomed:1",)

    newest_sql = str(db.statements[0].compile(dialect=_PG()))
    assert "extracted_facts.date_provenance IN" in newest_sql
    assert "extracted_facts.person_record_id =" in newest_sql
    corrected_sql = str(db.statements[1].compile(dialect=_PG()))
    assert "user_assertions.person_record_id =" in corrected_sql


def test_uploads_stream_excludes_connector_attachments() -> None:
    src = inspect.getsource(home_ai.load_stream_freshness)
    assert "SourceDocument.parent_source_document_id.is_(None)" in src
