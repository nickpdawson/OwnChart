"""Global timeline endpoint — buckets of clinical / wearable / source density.

Per docs/06 §99: the global timeline is the main chronological map.
Topic dossiers are *lenses* over this map, not the map itself. So this
endpoint queries the global evidence graph (extracted_facts +
source_documents) directly, not via topics.

Per Nick's milestone-1 brief: distinguish lanes (don't collapse into a
single undifferentiated event count). Three lanes:

- **Clinical** — extracted_facts where extraction_method != 'health_auto_export'.
  Grouped by fact_type so the bucket can show "2 procedures, 4 encounters".
- **Wearable** — extracted_facts where extraction_method == 'health_auto_export'.
  Grouped by the same normalized-label prefix the dossier clusters use,
  so the bucket can show "Heart rate: 27,832, Steps: 365".
- **Source/doc** — source_documents in the window. Dated by
  coalesce(captured_at, user_supplied_event_date, acquired_at) so
  a 2014 fax uploaded in 2026 lands in 2014, not 2026.

V1 is deterministic and infrastructure-light: SQL aggregates only, no
LLM, no zoom controls. Year and month grains.

Patient corrections (audit 2026-11-10 item 5, ownchart#24): the SQL
aggregates read raw ExtractedFact columns, so before this fix a fact the
patient relabelled or re-dated still counted under its extracted label,
in its extracted year, and rejected facts still counted in the lane
totals. Every endpoint now splits the record's facts in two:

  - facts with no `correct` assertion stay in SQL; a correlated
    `NOT EXISTS` on user_assertions keeps the corrected ones out;
  - the corrected facts (usually a handful) are projected through
    `retrieval.effective.apply_assertions` — the same latest-effective
    merge the AI evidence paths use — and folded into the same buckets,
    clusters and lists in Python under their effective label and date.

Only `correct` assertions change a label or date, so only they are
loaded; a later `confirm` or `annotate` cannot undo an earlier
correction. Whether a fact is rejected is read from `review_state`,
which facts.py rewrites on every assertion, so it is the patient's
latest disposition: reject then confirm shows the fact again. (The
effective projection's own `rejected` flag never clears, which is right
for "the patient once rejected this" in AI notes but would hide a
re-confirmed fact here.) The ExtractedFact rows are never written.

Buckets are truncated in UTC on both sides (`date_trunc(..., 'UTC')`
and `_bucket_start`), whatever the server's TimeZone setting.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import ColumnElement, case, func, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from ..canonical.significance import MAJOR
from ..core.auth_context import AuthContext, get_auth_context
from ..core.config import get_settings
from ..core.db import get_session
from ..core.demo_session import get_demo_session_id
from ..models.episode import Episode
from ..models.evidence_anchor import EvidenceAnchor
from ..models.extracted_fact import ExtractedFact
from ..models.source_document import SourceDocument
from ..models.user_assertion import UserAssertion
from ..retrieval.effective import EffectiveFact, apply_assertions

# Reuse the dossier route's cluster_id derivation so a cluster has the
# same id whether surfaced via a topic dossier or a global timeline
# period drill. Pure function, safe to import across routes.
from .topics import _clean_cluster_header, _cluster_id_for

router = APIRouter()

Grain = Literal["year", "month", "week"]

# Wearable / quantified-self extraction methods. These land in the
# wearable lane on the global timeline (vs the clinical lane). Per
# docs/07 §680: native HealthKit must be included alongside Auto
# Export. Garmin / Oura / Whoop / Fitbit go here as they land.
WEARABLE_METHODS = ("health_auto_export", "native_healthkit")


class LaneClinical(BaseModel):
    event_count: int
    by_type: dict[str, int]


class LaneWearable(BaseModel):
    fact_count: int
    # Top wearable label-prefixes in this bucket, sorted by count desc.
    # Frontend picks how many to render; we don't pre-group into
    # heart_rate/sleep/steps because the prefix vocabulary is open
    # (any new Auto Export metric should appear without a code change).
    by_metric: dict[str, int]


class LaneSource(BaseModel):
    document_count: int
    by_type: dict[str, int]


class NarrativeEvent(BaseModel):
    """One care-meaningful event the year's narrative may name."""

    fact_type: str          # procedure | condition | encounter
    label: str
    display_label: str | None = None
    source_label: str | None
    # The extracted wording, set only when the patient changed the label.
    original_label: str | None = None


class NarrativeImport(BaseModel):
    """An import / source contribution worth mentioning in the year's
    narrative when no genuine care events are present."""

    source_label: str
    fact_count: int


class BucketNarrative(BaseModel):
    """Patient-meaningful summary of a time bucket.

    `kind` is the editorial classification — UI uses it to choose
    voice. Three values, in order of confidence:

      - "care_meaningful": at least one procedure / condition /
        meaningful encounter happened. `summary` names what
        happened ("Your example surgery, follow-up encounters").
        `top_events` carries the underlying events.
      - "data_dense": the bucket has substantial data (FHIR import,
        HealthKit backfill, etc.) but OwnChart can't yet identify
        what care happened. `summary` is plain-spoken about the
        import: "A large EHR import and HealthKit backfill
        landed here. OwnChart hasn't yet surfaced the care story."
      - "quiet": low data and no signal. `summary` admits it:
        "OwnChart hasn't yet narrated this year."

    Critical constraint (per product/design team, 2026-05-10):
    NEVER imply a year is clinically meaningful just because the
    database is dense. Care density ≠ data density.
    """

    # Added 2026-05-11: "mixed" for buckets that have BOTH a named
    # care event AND substantial import volume — UI shows both
    # signals (saturn/mixed visual state) without overpromising.
    kind: Literal["care_meaningful", "mixed", "data_dense", "quiet"]
    summary: str
    top_events: list[NarrativeEvent]
    top_imports: list[NarrativeImport]


class BucketEpisode(BaseModel):
    """A canonical Episode that falls in this bucket's date range.

    Added 2026-05-11 PM: when the user has promoted candidates into
    Episodes, the year/period card surfaces them as durable markers
    instead of just floating clinical facts.
    """

    id: str
    title: str
    kind: str
    date_start: datetime | None
    date_end: datetime | None


class TimelineBucket(BaseModel):
    start: datetime
    end: datetime
    grain: Grain
    clinical: LaneClinical
    wearable: LaneWearable
    source: LaneSource
    narrative: BucketNarrative | None = None
    episodes: list[BucketEpisode] = []

    @property
    def total(self) -> int:
        return self.clinical.event_count + self.wearable.fact_count + self.source.document_count


class UndatedHistoryItem(BaseModel):
    """One NULL-date fact summarized for the "Undated history" group.

    Section C Phase 1. These are facts the FHIR ingest could not pin
    to a real occurrence date (typical case: a Condition with only a
    `recordedDate`, which we now drop from the event-date priority
    list). Before Phase 1 these were silently excluded from the
    Timeline query; they now surface in this group so the user knows
    they exist and can correct the date.
    """
    fact_id: str
    fact_type: str
    label: str
    display_label: str | None = None
    source_label: str | None = None
    original_label: str | None = None


class UndatedHistoryGroup(BaseModel):
    """Bucket-equivalent for NULL-date facts. Rendered as a
    collapsed-by-default section above (or after) the dated buckets."""
    total: int
    items: list[UndatedHistoryItem]


class TimelineResponse(BaseModel):
    grain: Grain
    range_start: datetime
    range_end: datetime
    buckets: list[TimelineBucket]
    # Section C Phase 1 — facts with date_start IS NULL. Empty group
    # (total=0) when no such facts exist; the UI hides the section.
    undated_history: UndatedHistoryGroup = UndatedHistoryGroup(total=0, items=[])


def _bucket_label(start: datetime, grain: Grain) -> str:
    """Human-readable bucket name for narrative copy. Year-grain
    returns the year; finer grains include the month."""
    if grain == "year":
        return str(start.year)
    if grain == "month":
        return start.strftime("%B %Y")
    return start.strftime("%b %d, %Y")


def _derive_narrative(slot: dict[str, Any], grain: Grain) -> BucketNarrative:
    """Classify a time bucket and emit patient-meaningful narrative copy.

    Three-way classification — care_meaningful > data_dense > quiet.

    The product/design team constraint (2026-05-10): care density is
    NOT data density. A year is not meaningful just because 1,000
    FHIR rows landed in it. Only assert care meaning when we can
    name a procedure / condition / encounter event. Otherwise be
    plain-spoken about the import shape, or admit the absence.
    """
    bucket_name = _bucket_label(slot["start"], grain)
    top_events: list[dict[str, Any]] = slot["top_events"]
    top_imports: list[dict[str, Any]] = slot["top_imports"]
    wearable_total = slot["wearable_count"]
    source_total = slot["source_count"]

    def _fmt_event_phrase(ev: dict[str, Any]) -> str:
        # "Your example surgery" if a source label is attached;
        # otherwise just the label. Prefer the candidate display_label
        # (R5) when present — patient-readable beats SNOMED-jargon
        # in narrative copy.
        nm = str(ev.get("display_label") or ev["label"])
        if ev["source_label"]:
            return f"{nm} at {ev['source_label']}"
        return nm

    # CARE-MEANINGFUL or MIXED: there's at least one real care event we
    # can name. If the bucket also has heavy import/wearable volume,
    # flag as "mixed" so the UI can show both signals without
    # promising the year was clinically dramatic.
    if top_events:
        # Cap the year subtitle per Nick (Q4): long prose makes the
        # timeline worse. Lead with the single top event; supporting
        # events live in `top_events[]` for the card body, not the
        # subtitle prose.
        head = _fmt_event_phrase(top_events[0])
        if len(top_events) > 1:
            head += f" (+{len(top_events) - 1} more)"

        also_dense = (
            wearable_total >= 1000
            or source_total >= 5
            or (top_imports and top_imports[0]["fact_count"] >= 50)
        )
        if also_dense:
            kind: Literal["care_meaningful", "mixed", "data_dense", "quiet"] = "mixed"
            tail = " · plus assembled data"
        else:
            kind = "care_meaningful"
            tail = ""
        summary = f"{bucket_name}: {head}{tail}"
        return BucketNarrative(
            kind=kind,
            summary=summary,
            top_events=[
                NarrativeEvent(
                    fact_type=ev["fact_type"],
                    label=ev["label"],
                    display_label=ev.get("display_label"),
                    source_label=ev["source_label"],
                    original_label=ev.get("original_label"),
                )
                for ev in top_events[:3]
            ],
            top_imports=[
                NarrativeImport(source_label=im["source_label"], fact_count=im["fact_count"])
                for im in top_imports[:2]
            ],
        )

    # DATA-DENSE: the bucket has substantial data but we can't name a
    # specific care event. Be honest about what landed — Stanford
    # import, HealthKit backfill, etc. — without implying care happened.
    data_dense = (
        wearable_total >= 1000
        or source_total >= 5
        or (top_imports and top_imports[0]["fact_count"] >= 50)
    )
    if data_dense:
        bits: list[str] = []
        if top_imports:
            names = [
                f"{im['source_label']} import ({im['fact_count']:,} facts)"
                for im in top_imports[:2]
            ]
            bits.append(" and ".join(names))
        if wearable_total >= 1000:
            bits.append(f"a HealthKit / Auto Export backfill ({wearable_total:,} readings)")
        if not bits and source_total > 0:
            bits.append(f"{source_total} source document{'s' if source_total != 1 else ''}")
        landed = " and ".join(bits) if bits else "data"
        summary = (
            f"{bucket_name}: {landed} landed here. "
            f"OwnChart hasn't yet surfaced specific care events."
        )
        return BucketNarrative(
            kind="data_dense",
            summary=summary,
            top_events=[],
            top_imports=[
                NarrativeImport(source_label=im["source_label"], fact_count=im["fact_count"])
                for im in top_imports[:2]
            ],
        )

    # QUIET: low data, no signal. Admit it plainly.
    return BucketNarrative(
        kind="quiet",
        summary=f"{bucket_name}: OwnChart hasn't yet narrated this period.",
        top_events=[],
        top_imports=[],
    )


def _bucket_end(start: datetime, grain: Grain) -> datetime:
    """Right edge of the bucket. Used for display and for the period
    drill on the frontend (clicking a year shows that year's window)."""
    if grain == "year":
        return start.replace(year=start.year + 1) - timedelta(microseconds=1)
    if grain == "month":
        if start.month == 12:
            return start.replace(year=start.year + 1, month=1) - timedelta(microseconds=1)
        return start.replace(month=start.month + 1) - timedelta(microseconds=1)
    # week
    return start + timedelta(days=7) - timedelta(microseconds=1)


def _norm_label_expr() -> ColumnElement[str]:
    """Same normalization the dossier cluster route uses.

    Heart rate: 72 bpm → "heart rate". CCDA / vision labels (no colon)
    pass through whitespace-collapsed and lower-cased.
    """
    return func.lower(
        func.trim(
            func.regexp_replace(
                func.split_part(ExtractedFact.label, ":", 1), r"\s+", " ", "g"
            )
        )
    )


def _representative_label_expr() -> ColumnElement[str]:
    """Pick a presentable form of the prefix (Title Case-ish).

    The normalization expression lower-cases for grouping. To render
    "Heart rate" in the response (not "heart rate") we keep the
    original split_part output and just trim/collapse whitespace.
    """
    return func.trim(
        func.regexp_replace(
            func.split_part(ExtractedFact.label, ":", 1), r"\s+", " ", "g"
        )
    )


def _source_event_date_expr() -> ColumnElement[datetime]:
    """A source document's "when" for timeline purposes.

    captured_at (EXIF) > user_supplied_event_date > acquired_at.
    Without the coalesce, a 2014 fax uploaded in 2026 would land in
    2026's bucket, which is wrong for life-view sensemaking.
    """
    return func.coalesce(
        SourceDocument.captured_at,
        SourceDocument.user_supplied_event_date,
        SourceDocument.acquired_at,
    )


# ---------------------------------------------------------------------------
# Patient corrections (ownchart#24)
# ---------------------------------------------------------------------------

# FHIR-ID fallback labels ("Encounter 4f1c…") never reach Home or the
# year narrative, even when significance is set. One pattern for SQL
# (`~`) and Python (`re`), so a corrected label is screened the same way.
_BAD_LABEL_PATTERN = (
    r"^(Encounter|MedicationRequest|MedicationDispense|MedicationStatement|Procedure"
    r"|Condition|Observation|DiagnosticReport|AllergyIntolerance|Immunization|Resource)"
    r" [A-Za-z0-9._\-]{12,}$"
)
_BAD_LABEL_RE = re.compile(_BAD_LABEL_PATTERN)

# Significance ranking for "top events" (2026-05-11): lower = more prominent.
_SIG_RANK: dict[str, int] = {
    "major_event": 1,
    "major_procedure": 2,
    "major_diagnosis": 3,
    "major_medication": 4,
    "major_activity_lifestyle": 5,
}
_SIG_RANK_OTHER = 99

# The only assertion kind that changes a label or a date
# (retrieval/effective.py merge rules).
_CORRECT = "correct"

_UTC = UTC


def _sig_rank_expr() -> ColumnElement[int]:
    return case(
        *((ExtractedFact.significance == k, v) for k, v in _SIG_RANK.items()),
        else_=_SIG_RANK_OTHER,
    )


def _sig_rank(significance: str | None) -> int:
    return _SIG_RANK.get(significance or "", _SIG_RANK_OTHER)


def _is_bad_label(label: str) -> bool:
    # fullmatch: Python's `$` also matches before a trailing newline, PG's does not.
    return _BAD_LABEL_RE.fullmatch(label) is not None


def _py_rep_label(label: str) -> str:
    """Python twin of `_representative_label_expr`."""
    return re.sub(r"\s+", " ", label.split(":", 1)[0]).strip()


def _py_norm_label(label: str) -> str:
    """Python twin of `_norm_label_expr`."""
    return _py_rep_label(label).lower()


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(_UTC) if dt.tzinfo else dt.replace(tzinfo=_UTC)


def _bucket_start(dt: datetime, grain: Grain) -> datetime:
    """Python twin of `date_trunc(grain, ts, 'UTC')`.

    Corrected facts are bucketed here, uncorrected ones by Postgres; both
    keys go through `_utc` so they land in the same dict slot.
    """
    d = _utc(dt).replace(hour=0, minute=0, second=0, microsecond=0)
    if grain == "year":
        return d.replace(month=1, day=1)
    if grain == "month":
        return d.replace(day=1)
    return d - timedelta(days=d.weekday())


def _in_window(dt: datetime | None, lo: datetime, hi: datetime) -> bool:
    return dt is not None and _utc(lo) <= _utc(dt) <= _utc(hi)


def _shown_display_label(ef: EffectiveFact) -> str | None:
    """display_label for a response row: the patient's label when they
    changed it, else the curated display label (may be None)."""
    return ef.label if ef.label_changed else ef.fact.display_label


def _original_label(ef: EffectiveFact) -> str | None:
    return ef.original_label if ef.label_changed else None


def _original_date(ef: EffectiveFact) -> datetime | None:
    return ef.original_date_start if ef.date_changed else None


def _has_correction() -> ColumnElement[bool]:
    """EXISTS a `correct` assertion on this fact, filed on the fact's own
    record. Correlates to the enclosing ExtractedFact."""
    return (
        select(UserAssertion.id)
        .where(UserAssertion.related_fact_id == ExtractedFact.id)
        .where(UserAssertion.person_record_id == ExtractedFact.person_record_id)
        .where(UserAssertion.assertion_type == _CORRECT)
        .exists()
    )


@dataclass(frozen=True)
class _Corrections:
    """The active record's facts that carry a `correct` assertion, each
    projected to its latest-effective values."""

    by_id: dict[uuid.UUID, EffectiveFact] = field(default_factory=dict)

    def sql_untouched(self) -> ColumnElement[bool]:
        """WHERE clause that keeps corrected facts out of SQL aggregates,
        so they are counted once, in Python, under their effective values.

        A correlated NOT EXISTS rather than NOT IN (ids): the clause has
        no bind parameter per fact, so it stays the same size however
        many corrections a record collects. Records with no corrections
        skip it entirely."""
        if not self.by_id:
            return true()
        return ~_has_correction()

    def visible(self, *, excluded_states: Sequence[str]) -> list[EffectiveFact]:
        """Corrected facts whose review state the calling query keeps.
        `review_state` carries the latest disposition (see module doc)."""
        return [ef for ef in self.by_id.values() if ef.fact.review_state not in excluded_states]


async def _load_corrections(db: AsyncSession, record_id: uuid.UUID) -> _Corrections:
    """One join, no id list. Both sides are scoped to the record: an
    assertion filed on another record never applies here, and an
    assertion here never pulls in a fact that belongs to another record."""
    rows = (await db.execute(
        select(ExtractedFact, UserAssertion)
        .join(UserAssertion, UserAssertion.related_fact_id == ExtractedFact.id)
        .where(ExtractedFact.person_record_id == record_id)
        .where(UserAssertion.person_record_id == record_id)
        .where(UserAssertion.assertion_type == _CORRECT)
        # Stable order so ties (e.g. two corrected readings naming a new
        # wearable metric) resolve the same way on every request.
        .order_by(ExtractedFact.created_at, ExtractedFact.id, UserAssertion.created_at)
    )).all()
    facts: dict[uuid.UUID, ExtractedFact] = {}
    by_fact: dict[uuid.UUID, list[UserAssertion]] = {}
    for fact, assertion in rows:
        facts[fact.id] = fact
        by_fact.setdefault(fact.id, []).append(assertion)
    return _Corrections({fid: apply_assertions(f, by_fact[fid]) for fid, f in facts.items()})


def _first_anchor(anchor_ids: Sequence[uuid.UUID] | None) -> uuid.UUID | None:
    return anchor_ids[0] if anchor_ids else None


@dataclass(frozen=True)
class _AnchorSource:
    source_id: uuid.UUID
    source_label: str | None
    original_filename: str | None

    @property
    def name(self) -> str | None:
        return self.source_label or self.original_filename


async def _anchor_sources(
    db: AsyncSession, anchor_ids: Iterable[uuid.UUID], record_id: uuid.UUID,
) -> dict[uuid.UUID, _AnchorSource]:
    """anchor id → its source document, scoped to the record."""
    ids = list(set(anchor_ids))
    if not ids:
        return {}
    rows = (await db.execute(
        select(
            EvidenceAnchor.id,
            SourceDocument.id,
            SourceDocument.source_label,
            SourceDocument.original_filename,
        )
        .join(SourceDocument, SourceDocument.id == EvidenceAnchor.source_document_id)
        .where(EvidenceAnchor.id.in_(ids))
        .where(SourceDocument.person_record_id == record_id)
    )).all()
    return {aid: _AnchorSource(sid, slabel, sfile) for aid, sid, slabel, sfile in rows}


_UNDATED_CAP = 50


@dataclass
class _EventRow:
    """One candidate for a bucket's top events, from SQL or a correction."""

    bucket: datetime
    fact_type: str
    label: str
    display_label: str | None
    significance: str | None
    confidence: int | None
    evidence_anchor_ids: Sequence[uuid.UUID] | None
    original_label: str | None = None

    def sort_key(self) -> tuple[float, int, int, int]:
        # bucket desc, significance rank asc, confidence desc nulls last.
        return (
            -self.bucket.timestamp(),
            _sig_rank(self.significance),
            1 if self.confidence is None else 0,
            -(self.confidence or 0),
        )


@dataclass
class _MetricAcc:
    """Running count + representative label for one wearable metric."""

    n: int = 0
    label: str | None = None

    def add(self, label: str | None, n: int) -> None:
        """SQL rows: one per metric, label already max()-ed by Postgres."""
        self.n += n
        if label and self.label is None:
            self.label = label

    def add_corrected(self, label: str) -> None:
        """A corrected reading names the metric only when SQL had none,
        so a case difference cannot rename an existing metric."""
        self.add(label, 1)

    def display(self, metric_key: str) -> str:
        return (self.label or "").strip() or metric_key or "(unlabeled)"


@router.get("")
async def get_timeline(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
    from_: datetime | None = Query(default=None, alias="from"),
    to_: datetime | None = Query(default=None, alias="to"),
    grain: Grain = Query(default="year"),
) -> TimelineResponse:
    """Bucketed event/density counts for the global timeline.

    The defaults (when from/to are omitted) span from the earliest
    dated fact to now, capped at a sane lower bound so a brand-new
    install with one 1980s fact doesn't render 45 empty buckets.

    M02 perimeter (Batch 7): every aggregation below filters by
    person_record_id == ctx.active_record_id. The pre-M02 timeline
    queried global facts (no user filter at all), so this batch
    also closes a pre-existing record-leak — not just a caregiver-
    upgrade. Counts, date ranges, and the narrative all derive
    from the active record only.

    ownchart#24: counts, labels and buckets use the patient's
    corrections; rejected facts are left out of every lane.
    """
    if grain not in ("year", "month", "week"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid grain")

    corrections = await _load_corrections(db, ctx.active_record_id)
    untouched = corrections.sql_untouched()
    not_rejected = ExtractedFact.review_state != "rejected"
    # Corrected facts that still count on the timeline at all.
    kept = corrections.visible(excluded_states=("rejected",))

    # Resolve window. We pull the earliest fact date if `from` was
    # omitted; if there are no dated facts at all, return an empty
    # response rather than guess a year.
    now = datetime.now(_UTC)
    if from_ is None:
        earliest: datetime | None = (await db.execute(
            select(func.min(ExtractedFact.date_start))
            .where(ExtractedFact.person_record_id == ctx.active_record_id)
            .where(untouched)
            .where(not_rejected)
        )).scalar_one_or_none()
        corrected_dates = [ef.date_start for ef in kept if ef.date_start is not None]
        if corrected_dates:
            low = min(_utc(d) for d in corrected_dates)
            earliest = low if earliest is None else min(_utc(earliest), low)
        from_ = earliest or now
    if to_ is None:
        to_ = now
    if from_ > to_:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="from > to")
    lo, hi = from_, to_

    in_window = (
        ExtractedFact.person_record_id == ctx.active_record_id,
        ExtractedFact.date_start.isnot(None),
        ExtractedFact.date_start >= lo,
        ExtractedFact.date_start <= hi,
        untouched,
    )
    kept_in_window = [ef for ef in kept if _in_window(ef.date_start, lo, hi)]

    def _bucket(ef: EffectiveFact) -> datetime:
        assert ef.date_start is not None  # kept_in_window guarantees it
        return _bucket_start(ef.date_start, grain)

    bucket_expr_facts = func.date_trunc(grain, ExtractedFact.date_start, "UTC")
    src_date = _source_event_date_expr()
    bucket_expr_sources = func.date_trunc(grain, src_date, "UTC")

    # 1. Clinical lane: extracted_facts grouped by (bucket, fact_type),
    #    excluding wearable methods. NULL date_start drops naturally —
    #    undated clinical facts don't belong on the timeline.
    clin_rows = (await db.execute(
        select(
            bucket_expr_facts.label("bucket"),
            ExtractedFact.fact_type,
            func.count().label("n"),
        )
        .where(*in_window)
        .where(not_rejected)
        .where(ExtractedFact.extraction_method.notin_(WEARABLE_METHODS))
        .group_by("bucket", ExtractedFact.fact_type)
    )).all()

    # 2. Wearable lane: extracted_facts grouped by (bucket, normalized
    #    label prefix), only wearable methods. Representative label is
    #    a max() of the cleaned-but-cased prefix — within a single
    #    metric the casing is consistent so this is stable.
    norm = _norm_label_expr()
    rep = _representative_label_expr()
    wear_rows = (await db.execute(
        select(
            bucket_expr_facts.label("bucket"),
            norm.label("metric_key"),
            func.max(rep).label("metric_label"),
            func.count().label("n"),
        )
        .where(*in_window)
        .where(not_rejected)
        .where(ExtractedFact.extraction_method.in_(WEARABLE_METHODS))
        .group_by("bucket", norm)
    )).all()

    # 3. Source lane: source_documents grouped by (bucket, source_type)
    #    using the coalesced event date. M02: scope by record, not by
    #    owner_user_id — a caregiver's uploads onto a parent's record
    #    should still surface on the parent's timeline.
    src_rows = (await db.execute(
        select(
            bucket_expr_sources.label("bucket"),
            SourceDocument.source_type,
            func.count().label("n"),
        )
        .where(SourceDocument.person_record_id == ctx.active_record_id)
        .where(src_date.isnot(None))
        .where(src_date >= lo)
        .where(src_date <= hi)
        .group_by("bucket", SourceDocument.source_type)
    )).all()

    # 4. Top care-meaningful events per bucket, RANKED BY SIGNIFICANCE
    #    (2026-05-11). The a recent eye surgery should dominate over
    #    cold-sore refills and routine problem-list entries.
    #    One row per (bucket, label) is kept below so repeated daily
    #    medications don't crowd out actual care events; defense-in-
    #    depth FHIR-resource-ID filter stays in case ingest leaks.
    event_excluded = ("deferred", "rejected", "source_only")
    event_sql_rows = (await db.execute(
        select(
            bucket_expr_facts.label("bucket"),
            ExtractedFact.fact_type,
            ExtractedFact.label,
            ExtractedFact.display_label,
            ExtractedFact.significance,
            ExtractedFact.confidence,
            ExtractedFact.evidence_anchor_ids,
        )
        .where(*in_window)
        .where(ExtractedFact.significance.in_(MAJOR))
        .where(ExtractedFact.review_state.notin_(event_excluded))
        .where(~ExtractedFact.label.op("~")(_BAD_LABEL_PATTERN))
    )).all()
    event_rows: list[_EventRow] = [
        _EventRow(
            bucket=_utc(r.bucket),
            fact_type=r.fact_type,
            label=r.label,
            display_label=r.display_label,
            significance=r.significance,
            confidence=r.confidence,
            evidence_anchor_ids=r.evidence_anchor_ids,
        )
        for r in event_sql_rows
    ]
    event_rows.extend(
        _EventRow(
            bucket=_bucket(ef),
            fact_type=ef.fact.fact_type,
            label=ef.label,
            display_label=_shown_display_label(ef),
            significance=ef.fact.significance,
            confidence=ef.fact.confidence,
            evidence_anchor_ids=ef.fact.evidence_anchor_ids,
            original_label=_original_label(ef),
        )
        for ef in kept_in_window
        if ef.fact.significance in MAJOR
        and ef.fact.review_state not in event_excluded
        and not _is_bad_label(ef.label)
    )
    event_rows.sort(key=_EventRow.sort_key)

    # 5. Top source-label contributions per bucket. Used when a year
    #    is data-dense but has no specific care events — the narrative
    #    leans on what landed instead of pretending care happened.
    #    Subquery unnests each fact's evidence_anchor_ids so we can
    #    JOIN against evidence_anchors → source_documents, same
    #    pattern routes/topics.py uses for cluster source counts.
    contrib_anchor_id = func.unnest(ExtractedFact.evidence_anchor_ids).label("anchor_id")
    contrib_sub = (
        select(
            bucket_expr_facts.label("bucket"),
            ExtractedFact.id.label("fact_id"),
            contrib_anchor_id,
        )
        .where(*in_window)
        .where(not_rejected)
        .subquery()
    )
    contrib_n = func.count(func.distinct(contrib_sub.c.fact_id))
    contrib_sql_rows = (await db.execute(
        select(
            contrib_sub.c.bucket,
            SourceDocument.source_label,
            SourceDocument.original_filename,
            contrib_n.label("n"),
        )
        .join(EvidenceAnchor, EvidenceAnchor.id == contrib_sub.c.anchor_id)
        .join(SourceDocument, SourceDocument.id == EvidenceAnchor.source_document_id)
        .where(SourceDocument.person_record_id == ctx.active_record_id)
        .group_by(
            contrib_sub.c.bucket, SourceDocument.source_label, SourceDocument.original_filename,
        )
    )).all()
    contrib: dict[tuple[datetime, str | None, str | None], int] = {}
    for r in contrib_sql_rows:
        ckey = (_utc(r.bucket), r.source_label, r.original_filename)
        contrib[ckey] = contrib.get(ckey, 0) + int(r.n)

    # One lookup covers the event rows' first anchors (narrative source
    # names) and every anchor of a corrected fact (its import counts).
    anchor_lookup: set[uuid.UUID] = set()
    for ev in event_rows:
        first = _first_anchor(ev.evidence_anchor_ids)
        if first is not None:
            anchor_lookup.add(first)
    for ef in kept_in_window:
        anchor_lookup.update(ef.fact.evidence_anchor_ids or ())
    anchors = await _anchor_sources(db, anchor_lookup, ctx.active_record_id)

    corrected_contrib: dict[tuple[datetime, str | None, str | None], set[uuid.UUID]] = {}
    for ef in kept_in_window:
        for aid in ef.fact.evidence_anchor_ids or ():
            src = anchors.get(aid)
            if src is None:
                continue
            ckey = (_bucket(ef), src.source_label, src.original_filename)
            corrected_contrib.setdefault(ckey, set()).add(ef.id)
    for ckey, fact_ids in corrected_contrib.items():
        contrib[ckey] = contrib.get(ckey, 0) + len(fact_ids)
    contrib_rows = sorted(
        contrib.items(), key=lambda kv: (-kv[0][0].timestamp(), -kv[1]),
    )

    # Merge into a single buckets dict keyed on the truncated start.
    buckets: dict[datetime, dict[str, Any]] = {}

    def _slot(bucket_start: datetime) -> dict[str, Any]:
        # Postgres returns timezone-aware datetimes from date_trunc on
        # tz-aware columns; normalize to UTC for stable map keys.
        bucket_start = _utc(bucket_start)
        if bucket_start not in buckets:
            buckets[bucket_start] = {
                "start": bucket_start,
                "clinical_count": 0,
                "clinical_by_type": {},
                "wearable_count": 0,
                "wearable_by_metric": {},
                "source_count": 0,
                "source_by_type": {},
                "top_events": [],
                "top_imports": [],
            }
        return buckets[bucket_start]

    def _add_clinical(bucket_start: datetime, fact_type: str, n: int) -> None:
        s = _slot(bucket_start)
        s["clinical_count"] += n
        s["clinical_by_type"][fact_type] = s["clinical_by_type"].get(fact_type, 0) + n

    for row in clin_rows:
        _add_clinical(row.bucket, row.fact_type, int(row.n))
    for ef in kept_in_window:
        if ef.fact.extraction_method not in WEARABLE_METHODS:
            _add_clinical(_bucket(ef), ef.fact.fact_type, 1)

    # Wearable metrics are merged on the normalized key first, then
    # rendered under the representative label (e.g. "Heart rate"); if
    # that's empty, fall back to the lower-cased normalized key.
    wear: dict[tuple[datetime, str], _MetricAcc] = {}
    for row in wear_rows:
        wkey = (_utc(row.bucket), row.metric_key or "")
        wear.setdefault(wkey, _MetricAcc()).add(row.metric_label, int(row.n))
    for ef in kept_in_window:
        if ef.fact.extraction_method in WEARABLE_METHODS:
            wkey = (_bucket(ef), _py_norm_label(ef.label))
            wear.setdefault(wkey, _MetricAcc()).add_corrected(_py_rep_label(ef.label))
    for (bucket_start, metric_key), acc in wear.items():
        s = _slot(bucket_start)
        s["wearable_count"] += acc.n
        key = acc.display(metric_key)
        s["wearable_by_metric"][key] = s["wearable_by_metric"].get(key, 0) + acc.n

    for row in src_rows:
        s = _slot(row.bucket)
        s["source_count"] += int(row.n)
        s["source_by_type"][row.source_type] = (
            s["source_by_type"].get(row.source_type, 0) + int(row.n)
        )

    # Top care-meaningful events per bucket — cap at 3, dedupe by label.
    for ev in event_rows:
        s = _slot(ev.bucket)
        if len(s["top_events"]) >= 3:
            continue
        if any(e["label"] == ev.label for e in s["top_events"]):
            continue
        first = _first_anchor(ev.evidence_anchor_ids)
        src = anchors.get(first) if first is not None else None
        s["top_events"].append({
            "fact_type": ev.fact_type,
            "label": ev.label,
            "display_label": ev.display_label,
            "source_label": src.name if src else None,
            "original_label": ev.original_label,
        })

    # Top imports per bucket — cap at 2. Skip rows with no
    # source_label AND no original_filename (nothing to name).
    for (bucket_start, slabel, sfile), n in contrib_rows:
        s = _slot(bucket_start)
        if len(s["top_imports"]) >= 2:
            continue
        name = (slabel or sfile or "").strip()
        if not name:
            continue
        s["top_imports"].append({
            "source_label": name,
            "fact_count": n,
        })

    # Canonical episodes that fall inside the window — bucket them
    # by start date so each year/period card carries its episode set.
    ep_stmt = (
        select(Episode)
        .where(Episode.person_record_id == ctx.active_record_id)
        .where(Episode.date_start.isnot(None))
        .where(Episode.date_start >= lo)
        .where(Episode.date_start <= hi)
        .order_by(Episode.date_start.asc())
    )
    if get_settings().demo_mode:
        # HIGH-8: saved Episodes on the shared demo account must not
        # bleed across visitors on the timeline. Seeded episodes
        # (created_by != 'user') stay visible; a visitor's own saves are
        # gated by payload->>demo_session_id. Mirrors routes/episodes.py.
        _sid = get_demo_session_id(request)
        if _sid:
            ep_stmt = ep_stmt.where(
                text(
                    "(episodes.created_by != 'user' "
                    "OR episodes.payload->>'demo_session_id' = :dsid)"
                ).bindparams(dsid=_sid)
            )
        else:
            ep_stmt = ep_stmt.where(text("episodes.created_by != 'user'"))
    ep_rows = list((await db.execute(ep_stmt)).scalars().all())
    eps_by_bucket: dict[datetime, list[BucketEpisode]] = {}
    for ep in ep_rows:
        if ep.date_start is None:
            continue
        eps_by_bucket.setdefault(_bucket_start(ep.date_start, grain), []).append(BucketEpisode(
            id=str(ep.id),
            title=ep.title,
            kind=ep.kind,
            date_start=ep.date_start,
            date_end=ep.date_end,
        ))

    out: list[TimelineBucket] = []
    for start in sorted(buckets.keys()):
        s = buckets[start]
        narrative = _derive_narrative(s, grain)
        out.append(
            TimelineBucket(
                start=s["start"],
                end=_bucket_end(s["start"], grain),
                grain=grain,
                clinical=LaneClinical(
                    event_count=s["clinical_count"],
                    by_type=s["clinical_by_type"],
                ),
                wearable=LaneWearable(
                    fact_count=s["wearable_count"],
                    by_metric=s["wearable_by_metric"],
                ),
                source=LaneSource(
                    document_count=s["source_count"],
                    by_type=s["source_by_type"],
                ),
                narrative=narrative,
                episodes=eps_by_bucket.get(s["start"], []),
            )
        )

    # Section C Phase 1 — surface NULL-date facts as their own group
    # rather than silently dropping them. Capped at 50 items for
    # response economy; the count is total. Excludes wearable methods
    # (high-volume, low-signal) and source_only review states. A fact
    # the patient dated leaves this group; one whose correction left
    # it undated stays here under the corrected label.
    undated_excluded = ("source_only", "rejected")
    undated_where = (
        ExtractedFact.person_record_id == ctx.active_record_id,
        ExtractedFact.date_start.is_(None),
        ExtractedFact.extraction_method.notin_(WEARABLE_METHODS),
        ExtractedFact.review_state.notin_(undated_excluded),
        untouched,
    )
    undated_rows = list((await db.execute(
        select(
            ExtractedFact.id,
            ExtractedFact.fact_type,
            ExtractedFact.label,
            ExtractedFact.display_label,
            ExtractedFact.evidence_anchor_ids,
        )
        .where(*undated_where)
        .order_by(ExtractedFact.label.asc())
        .limit(_UNDATED_CAP)
    )).all())
    undated_sql_total = (await db.execute(
        select(func.count()).select_from(ExtractedFact).where(*undated_where)
    )).scalar_one()
    undated_corrected = [
        ef for ef in corrections.visible(excluded_states=undated_excluded)
        if ef.date_start is None and ef.fact.extraction_method not in WEARABLE_METHODS
    ]

    def _undated_source(anchor_ids: Sequence[uuid.UUID] | None) -> str | None:
        # Only anchors already resolved for the dated rows are named here
        # (unchanged behaviour; undated facts cost no extra lookup).
        first = _first_anchor(anchor_ids)
        src = anchors.get(first) if first is not None else None
        return src.name if src else None

    undated_items = [
        UndatedHistoryItem(
            fact_id=str(r.id),
            fact_type=r.fact_type,
            label=r.label,
            display_label=r.display_label,
            source_label=_undated_source(r.evidence_anchor_ids),
        )
        for r in undated_rows
    ] + [
        UndatedHistoryItem(
            fact_id=str(ef.id),
            fact_type=ef.fact.fact_type,
            label=ef.label,
            display_label=_shown_display_label(ef),
            source_label=_undated_source(ef.fact.evidence_anchor_ids),
            original_label=_original_label(ef),
        )
        for ef in undated_corrected
    ]
    if undated_corrected:
        # Only re-sort when corrected items joined; otherwise keep the
        # database's collation order exactly as before.
        undated_items.sort(key=lambda it: it.label.casefold())

    return TimelineResponse(
        grain=grain,
        range_start=lo,
        range_end=hi,
        buckets=out,
        undated_history=UndatedHistoryGroup(
            total=int(undated_sql_total) + len(undated_corrected),
            items=undated_items[:_UNDATED_CAP],
        ),
    )


# ---------------------------------------------------------------------------
# Period drill — clicking a bucket on the timeline opens this view
# ---------------------------------------------------------------------------


class PeriodEvent(BaseModel):
    id: str
    fact_type: str
    label: str
    display_label: str | None = None
    date_start: datetime | None
    extraction_method: str
    review_state: str
    source_id: str | None
    source_anchor_id: str | None
    # Extracted values, set only when the patient corrected them.
    original_label: str | None = None
    original_date_start: datetime | None = None


class PeriodCluster(BaseModel):
    """Cluster of clinical facts inside a period.

    Mirrors the dossier's `FactCluster` shape so the visual contract
    on the frontend is the same: card with date range + counts +
    needs-review badge, click to expand to underlying events. The
    `cluster_id` matches the dossier's cluster_id derivation so a
    "Finasteride 1mg" cluster has the same id whether surfaced via a
    topic dossier or via this period drill.
    """

    cluster_id: str
    fact_type: str
    label: str  # representative
    fact_count: int
    source_count: int
    needs_review_count: int
    date_start_min: datetime | None
    date_start_max: datetime | None


class PeriodSource(BaseModel):
    id: str
    source_type: str
    original_filename: str | None
    source_label: str | None
    event_date: datetime  # the coalesced date used to place it on the timeline


class PeriodResponse(BaseModel):
    range_start: datetime
    range_end: datetime
    # Clinical lane: rolled-up clusters, not a flat fact list.
    # 4,000+ medication administrations in a year would otherwise
    # silently truncate at any flat-list cap *and* drown out the
    # actual non-medication clinical events the user wants to see.
    clinical_clusters: list[PeriodCluster]
    wearable_summary: LaneWearable
    sources: list[PeriodSource]


# Per-period caps. Year-grain windows can have hundreds of distinct
# clusters in pathological cases; the cap keeps the payload bounded
# while ordering ensures the most-actionable ones (needs-review then
# high fact_count) survive any clipping.
_PERIOD_CLUSTERS_CAP = 200
_PERIOD_SOURCES_CAP = 100
_PERIOD_WEARABLE_TOP = 12
# Default cap for /period/cluster/facts. Same rationale as the
# dossier's cluster-expand: 500 most-recent facts is plenty for
# casual drilling; pagination/Discover handles the long tail.
_PERIOD_CLUSTER_FACTS_DEFAULT = 500
_PERIOD_CLUSTER_FACTS_MAX = 2000


@dataclass
class _ClusterAcc:
    """Running aggregate for one (fact_type, normalized label) cluster."""

    fact_count: int = 0
    needs_review: int = 0
    dmin: datetime | None = None
    dmax: datetime | None = None
    labels: list[str] = field(default_factory=list)

    def widen(self, lo: datetime | None, hi: datetime | None) -> None:
        if lo is not None and (self.dmin is None or _utc(lo) < _utc(self.dmin)):
            self.dmin = lo
        if hi is not None and (self.dmax is None or _utc(hi) > _utc(self.dmax)):
            self.dmax = hi

    def representative(self) -> str:
        # Longest label wins, same as array_agg(label ORDER BY length DESC).
        for candidate in sorted(self.labels, key=len, reverse=True):
            if candidate:
                return candidate
        return ""


_PERIOD_EXCLUDED: tuple[str, ...] = ("deferred", "rejected")


def _period_clinical_corrections(
    corrections: _Corrections, start: datetime, end: datetime,
) -> list[tuple[tuple[str, str], EffectiveFact]]:
    """Corrected clinical facts whose effective date falls in the window,
    keyed by the cluster their effective label belongs to."""
    return [
        ((ef.fact.fact_type, _py_norm_label(ef.label)), ef)
        for ef in corrections.visible(excluded_states=_PERIOD_EXCLUDED)
        if ef.fact.extraction_method not in WEARABLE_METHODS
        and _in_window(ef.date_start, start, end)
    ]


def _ts(dt: datetime | None) -> float:
    return _utc(dt).timestamp() if dt is not None else 0.0


@router.get("/period")
async def get_timeline_period(
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
    start: datetime = Query(...),
    end: datetime = Query(...),
) -> PeriodResponse:
    """Cross-lane detail for a window. The "click a dense period" drill.

    Returns clinical clusters (rolled-up via the same grouping rule
    the dossier uses), a wearable aggregate summary, and source
    documents. Per docs/06: this is the cross-lane test — clusters,
    metrics, and evidence side-by-side for the same window.

    M02 perimeter (Batch 7): every aggregation below is scoped to
    ctx.active_record_id. Counts, date ranges, cluster ids, and
    source contributions all derive from the active record only.

    ownchart#24: a corrected fact joins the cluster of its corrected
    label, in the window of its corrected date; rejected facts are out.
    """
    if start > end:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="start > end")

    corrections = await _load_corrections(db, ctx.active_record_id)
    untouched = corrections.sql_untouched()

    norm = _norm_label_expr()
    base_clinical = (
        ExtractedFact.person_record_id == ctx.active_record_id,
        ExtractedFact.date_start.isnot(None),
        ExtractedFact.date_start >= start,
        ExtractedFact.date_start <= end,
        ExtractedFact.extraction_method.notin_(WEARABLE_METHODS),
        ExtractedFact.review_state.notin_(_PERIOD_EXCLUDED),
        untouched,
    )

    # Cluster aggregates: count, date range, needs-review-count, and a
    # representative label via array_agg(label ORDER BY length DESC).
    cluster_rows = (await db.execute(
        select(
            ExtractedFact.fact_type,
            norm.label("norm_label"),
            func.count().label("fact_count"),
            func.count()
                .filter(ExtractedFact.review_state == "needs_review")
                .label("needs_review_count"),
            func.min(ExtractedFact.date_start).label("dmin"),
            func.max(ExtractedFact.date_start).label("dmax"),
            (
                func.array_agg(
                    ExtractedFact.label,
                    order_by=func.length(ExtractedFact.label).desc().nullslast(),
                )
            ).label("labels_by_length"),
        )
        .where(*base_clinical)
        .group_by(ExtractedFact.fact_type, norm)
    )).all()

    clusters: dict[tuple[str, str], _ClusterAcc] = {}
    for r in cluster_rows:
        acc = clusters.setdefault((r.fact_type, r.norm_label or ""), _ClusterAcc())
        acc.fact_count += int(r.fact_count)
        acc.needs_review += int(r.needs_review_count)
        acc.widen(r.dmin, r.dmax)
        acc.labels.extend(lbl for lbl in (r.labels_by_length or []) if lbl)
    corrected = _period_clinical_corrections(corrections, start, end)
    for ckey, ef in corrected:
        acc = clusters.setdefault(ckey, _ClusterAcc())
        acc.fact_count += 1
        acc.needs_review += 1 if ef.fact.review_state == "needs_review" else 0
        acc.widen(ef.date_start, ef.date_start)
        acc.labels.append(ef.label)

    # Distinct sources per cluster: unnest(evidence_anchor_ids) JOIN
    # evidence_anchors, on the same key. Subquery so the WHERE clauses
    # match the cluster aggregate scope exactly. Source ids (not counts)
    # come back so a corrected fact's sources merge without double counting.
    anchor_id = func.unnest(ExtractedFact.evidence_anchor_ids).label("anchor_id")
    sub = (
        select(
            ExtractedFact.fact_type.label("ft"),
            norm.label("nl"),
            anchor_id,
        )
        .where(*base_clinical)
        .subquery()
    )
    src_pairs = (await db.execute(
        select(sub.c.ft, sub.c.nl, EvidenceAnchor.source_document_id)
        .join(EvidenceAnchor, EvidenceAnchor.id == sub.c.anchor_id)
        .distinct()
    )).all()
    src_by_key: dict[tuple[str, str], set[uuid.UUID]] = {}
    for ft, nl, sdid in src_pairs:
        src_by_key.setdefault((ft, nl or ""), set()).add(sdid)
    corrected_anchors = await _anchor_sources(
        db,
        (aid for _, ef in corrected for aid in (ef.fact.evidence_anchor_ids or ())),
        ctx.active_record_id,
    )
    for ckey, ef in corrected:
        for aid in ef.fact.evidence_anchor_ids or ():
            src = corrected_anchors.get(aid)
            if src is not None:
                src_by_key.setdefault(ckey, set()).add(src.source_id)

    clusters_out: list[PeriodCluster] = []
    for (fact_type, norm_label), acc in clusters.items():
        rep = acc.representative()
        clusters_out.append(
            PeriodCluster(
                cluster_id=_cluster_id_for(fact_type, norm_label),
                fact_type=fact_type,
                label=_clean_cluster_header(rep) or rep or norm_label,
                fact_count=acc.fact_count,
                source_count=len(src_by_key.get((fact_type, norm_label), ())),
                needs_review_count=acc.needs_review,
                date_start_min=acc.dmin,
                date_start_max=acc.dmax,
            )
        )

    # Surface attention-worthy clusters first, then largest, with a
    # latest-date tiebreak. Same ordering rule the dossier uses.
    clusters_out.sort(
        key=lambda c: (
            -c.needs_review_count,
            -c.fact_count,
            -_ts(c.date_start_max),
            c.label.lower(),
        )
    )
    clusters_out = clusters_out[:_PERIOD_CLUSTERS_CAP]

    # Wearable aggregate — top N metrics by count. The cap is applied
    # after corrected readings are merged in, so a corrected reading
    # can lift a metric into the top N.
    rep_expr = _representative_label_expr()
    w_rows = (await db.execute(
        select(
            norm.label("metric_key"),
            func.max(rep_expr).label("metric_label"),
            func.count().label("n"),
        )
        .where(ExtractedFact.person_record_id == ctx.active_record_id)
        .where(ExtractedFact.date_start.isnot(None))
        .where(ExtractedFact.date_start >= start)
        .where(ExtractedFact.date_start <= end)
        .where(ExtractedFact.extraction_method.in_(WEARABLE_METHODS))
        .where(ExtractedFact.review_state != "rejected")
        .where(untouched)
        .group_by(norm)
    )).all()
    metrics: dict[str, _MetricAcc] = {}
    for wr in w_rows:
        metrics.setdefault(wr.metric_key or "", _MetricAcc()).add(wr.metric_label, int(wr.n))
    for ef in corrections.visible(excluded_states=("rejected",)):
        if ef.fact.extraction_method in WEARABLE_METHODS and _in_window(ef.date_start, start, end):
            metrics.setdefault(_py_norm_label(ef.label), _MetricAcc()).add_corrected(
                _py_rep_label(ef.label),
            )
    top_metrics = sorted(metrics.items(), key=lambda kv: -kv[1].n)[:_PERIOD_WEARABLE_TOP]
    wear_by_metric: dict[str, int] = {}
    for metric_key, macc in top_metrics:
        wear_by_metric[macc.display(metric_key)] = macc.n
    wearable_summary = LaneWearable(
        fact_count=sum(m.n for _, m in top_metrics), by_metric=wear_by_metric,
    )

    # Sources in window — unchanged.
    src_date = _source_event_date_expr()
    s_rows = (await db.execute(
        select(SourceDocument, src_date.label("event_date"))
        .where(SourceDocument.person_record_id == ctx.active_record_id)
        .where(src_date.isnot(None))
        .where(src_date >= start)
        .where(src_date <= end)
        .order_by(src_date.asc())
        .limit(_PERIOD_SOURCES_CAP)
    )).all()
    sources = [
        PeriodSource(
            id=str(s.id),
            source_type=s.source_type,
            original_filename=s.original_filename,
            source_label=s.source_label,
            event_date=ed,
        )
        for s, ed in s_rows
    ]

    return PeriodResponse(
        range_start=start,
        range_end=end,
        clinical_clusters=clusters_out,
        wearable_summary=wearable_summary,
        sources=sources,
    )


class NotableEvent(BaseModel):
    """A single dated clinical event surfaced on Home / strips.

    The user's example: "I had eye surgery on May 1, 2026." That fact
    should be visible at a glance from Home, deep-linkable to the
    year-card on /timeline, and (eventually) to a focused episode page.

    Ranked by `significance` (2026-05-11) — major_* facts dominate over
    routine problem-list entries and cold-sore refills. Source_only
    facts are excluded entirely from this feed.
    """

    id: str
    label: str
    display_label: str | None = None
    fact_type: str
    significance: str | None = None
    date_start: datetime
    source_id: str | None
    source_label: str | None
    # Extracted values, set only when the patient corrected them.
    original_label: str | None = None
    original_date_start: datetime | None = None


class NotableEventsResponse(BaseModel):
    events: list[NotableEvent]


# Fact types that carry timeline weight on their own — procedures and
# surgeries are the canonical "I want to see this moment" events.
# Conditions and encounters land here too but with lighter visual
# treatment on the frontend.
_NOTABLE_FACT_TYPES: tuple[str, ...] = (
    "procedure",
    "condition",
    "encounter",
)


@router.get("/notable-events")
async def get_notable_events(
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
    limit: int = Query(default=8, ge=1, le=50),
) -> NotableEventsResponse:
    """Top N dated clinical events ranked by significance + date.

    Significance ranking (2026-05-11): major_event > major_procedure >
    major_diagnosis > major_medication > major_activity_lifestyle.
    source_only and background facts are excluded — the May 1 eye
    surgery should dominate over cold-sore refills.

    ownchart#24: ranked and shown by the corrected label and date;
    rejected facts never appear.
    """
    corrections = await _load_corrections(db, ctx.active_record_id)
    excluded = ("deferred", "rejected", "source_only")

    # Defense-in-depth: even with significance set, exclude FHIR-ID
    # fallback labels so a botched ingest doesn't reach Home. Sort by
    # significance rank (lower = more prominent), then by date desc.
    rows = (await db.execute(
        select(ExtractedFact)
        .where(ExtractedFact.person_record_id == ctx.active_record_id)
        .where(ExtractedFact.significance.in_(MAJOR))
        .where(ExtractedFact.date_start.isnot(None))
        .where(ExtractedFact.review_state.notin_(excluded))
        .where(~ExtractedFact.label.op("~")(_BAD_LABEL_PATTERN))
        .where(corrections.sql_untouched())
        .order_by(_sig_rank_expr().asc(), ExtractedFact.date_start.desc())
        .limit(limit)
    )).scalars().all()

    # The SQL rows are already the top `limit` of the uncorrected facts,
    # so the top `limit` of (those ∪ corrected facts) is the true top.
    candidates = [apply_assertions(f, ()) for f in rows]
    candidates.extend(
        ef for ef in corrections.visible(excluded_states=excluded)
        if ef.fact.significance in MAJOR
        and ef.date_start is not None
        and not _is_bad_label(ef.label)
    )
    candidates.sort(key=lambda ef: (_sig_rank(ef.fact.significance), -_ts(ef.date_start)))
    candidates = candidates[:limit]

    # Resolve first-anchor → source for each. Batched, same pattern
    # the period drill uses, so we can show "from KP HealthSummary."
    anchors = await _anchor_sources(
        db,
        (a for ef in candidates if (a := _first_anchor(ef.fact.evidence_anchor_ids)) is not None),
        ctx.active_record_id,
    )

    events: list[NotableEvent] = []
    for ef in candidates:
        assert ef.date_start is not None  # filtered in SQL and above
        first = _first_anchor(ef.fact.evidence_anchor_ids)
        src = anchors.get(first) if first is not None else None
        events.append(
            NotableEvent(
                id=str(ef.id),
                label=ef.label,
                display_label=_shown_display_label(ef),
                fact_type=ef.fact.fact_type,
                significance=ef.fact.significance,
                date_start=ef.date_start,
                source_id=str(src.source_id) if src else None,
                source_label=src.name if src else None,
                original_label=_original_label(ef),
                original_date_start=_original_date(ef),
            )
        )
    return NotableEventsResponse(events=events)


@router.get("/period/cluster/facts")
async def get_period_cluster_facts(
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
    start: datetime = Query(...),
    end: datetime = Query(...),
    cluster_id: str = Query(...),
    limit: int = Query(
        default=_PERIOD_CLUSTER_FACTS_DEFAULT, ge=1, le=_PERIOD_CLUSTER_FACTS_MAX,
    ),
) -> list[PeriodEvent]:
    """Expand one cluster within a period — return its facts, newest first.

    Cluster_id is resolved by re-running the same GROUP BY the period
    endpoint uses, then matching the hash. Same trick the dossier
    cluster-expand uses; cheap aggregate (~bounded number of rows)
    plus one bounded fact fetch.

    ownchart#24: cluster membership, labels and dates follow the
    patient's corrections, matching /period.
    """
    if start > end:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="start > end")

    corrections = await _load_corrections(db, ctx.active_record_id)
    norm = _norm_label_expr()
    base_clinical = (
        ExtractedFact.person_record_id == ctx.active_record_id,
        ExtractedFact.date_start.isnot(None),
        ExtractedFact.date_start >= start,
        ExtractedFact.date_start <= end,
        ExtractedFact.extraction_method.notin_(WEARABLE_METHODS),
        ExtractedFact.review_state.notin_(_PERIOD_EXCLUDED),
        corrections.sql_untouched(),
    )

    key_rows = (await db.execute(
        select(ExtractedFact.fact_type, norm.label("norm"))
        .where(*base_clinical)
        .group_by(ExtractedFact.fact_type, norm)
    )).all()
    corrected = _period_clinical_corrections(corrections, start, end)
    match: tuple[str, str] | None = None
    for ft, nl in [(r[0], r[1] or "") for r in key_rows] + [k for k, _ in corrected]:
        if _cluster_id_for(ft, nl) == cluster_id:
            match = (ft, nl)
            break
    if match is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="cluster not found in period",
        )

    fact_rows = (await db.execute(
        select(ExtractedFact)
        .where(*base_clinical)
        .where(ExtractedFact.fact_type == match[0])
        .where(norm == match[1])
        .order_by(
            ExtractedFact.date_start.desc().nullslast(),
            ExtractedFact.created_at.desc(),
        )
        .limit(limit)
    )).scalars().all()

    effs = [apply_assertions(f, ()) for f in fact_rows]
    effs.extend(ef for ckey, ef in corrected if ckey == match)
    effs.sort(key=lambda ef: (
        ef.date_start is None, -_ts(ef.date_start), -_ts(ef.fact.created_at),
    ))
    effs = effs[:limit]

    # Anchor-to-source resolution for view-source links.
    anchors = await _anchor_sources(
        db,
        (a for ef in effs if (a := _first_anchor(ef.fact.evidence_anchor_ids)) is not None),
        ctx.active_record_id,
    )

    events: list[PeriodEvent] = []
    for ef in effs:
        first = _first_anchor(ef.fact.evidence_anchor_ids)
        src = anchors.get(first) if first is not None else None
        events.append(
            PeriodEvent(
                id=str(ef.id),
                fact_type=ef.fact.fact_type,
                label=ef.label,
                display_label=_shown_display_label(ef),
                date_start=ef.date_start,
                extraction_method=ef.fact.extraction_method,
                review_state=ef.fact.review_state,
                source_id=str(src.source_id) if src else None,
                source_anchor_id=str(first) if first else None,
                original_label=_original_label(ef),
                original_date_start=_original_date(ef),
            )
        )
    return events
