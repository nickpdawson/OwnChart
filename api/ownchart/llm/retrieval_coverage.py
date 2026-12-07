"""Retrieval coverage for Ask, Chat and Event Intelligence (ownchart#23, #105).

When a question asks about something that is not in the evidence, the
answer has to say which of two different things is true:

  * not retrieved — the record has facts or sources this turn did not
    reach: the conversation is scoped to a topic, period, source, Event
    or fact; the search hit its cap; or some imported sources have not
    been processed yet, so their content is not searchable.
  * not imported — the search reached every searchable imported fact
    and found nothing. That still is not proof the thing never happened:
    OwnChart only knows what the person has imported.

This module computes the numbers that let the model tell those apart,
renders them as a prompt block, and gives the dict that is stored on the
answer.

Every count is filtered by `person_record_id` and nothing else. No input
here can be changed by a demo visitor (sources, facts and extraction jobs
are read-only on the public demo), so two visitors on the shared demo
record see the same coverage. When there is no record id the counts are
not computed at all; a record-less query would count every record.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logger import get_logger
from ..models.extracted_fact import ExtractedFact
from ..models.extraction_job import ExtractionJob
from ..models.source_document import SourceDocument
from ..retrieval.topics import _STOPWORDS

log = get_logger("ownchart.llm.retrieval_coverage")

Completeness = Literal[
    "empty_record",
    "narrowed_scope",
    "truncated_retrieval",
    "short_terms_not_searched",
    "has_unextracted_sources",
    "full_imported_record",
    "coverage_unavailable",
]

# Review states search_facts() leaves out (retrieval/topics.py
# _HIDDEN_STATES). `rejected` is counted on its own: the patient said
# those facts are not true, so they are not a gap in the search.
SET_ASIDE_STATES: tuple[str, ...] = ("deferred", "source_only")
REJECTED_STATE = "rejected"

# Same thresholds as routes/connectors.py::_clinical_note_needs_extraction.
CLINICAL_NOTE_TYPES: tuple[str, ...] = ("clinical_note", "ccda_xml")
CLINICAL_NOTE_MIN_PLAINTEXT = 40
PDF_TYPES: tuple[str, ...] = ("pdf", "fax_pdf")
# A vision job ends `completed` even when pages failed (page_errors) or
# only some pages were asked for (only_pages). The coverage query reports
# such a job under this status instead.
JOB_COMPLETED_PARTIAL = "completed_partial"

# Plain-language names for each reason a source is not searchable yet.
PENDING_REASON_LABELS: dict[str, str] = {
    "pdf_render_pending": "PDFs still being prepared",
    "pdf_render_failed": "PDFs whose pages could not be read",
    "pdf_not_extracted": "PDFs uploaded but never extracted",
    "pdf_extraction_pending": "PDFs with extraction in progress",
    "pdf_partially_extracted": "PDFs with pages that were not extracted",
    "clinical_note_unextracted": "clinical notes not yet extracted",
    "extraction_pending": "sources with extraction in progress",
    "extraction_failed": "sources whose extraction failed",
    "photo_analysis_pending": "photos waiting for analysis",
    "photo_not_analyzed": "photos never analyzed",
    "photo_analysis_failed": "photos whose analysis failed",
}


@dataclass(frozen=True)
class RetrievalCoverage:
    scope_type: str
    facts_retrieved: int
    retrieval_limit: int
    retrieval_capped: bool
    facts_total_in_record: int | None
    facts_set_aside_in_record: int | None
    facts_rejected_in_record: int | None
    sources_total_in_record: int | None
    unextracted_or_pending_sources: int | None
    pending_by_reason: dict[str, int] = field(default_factory=dict)
    earliest_fact_date: str | None = None
    latest_fact_date: str | None = None
    unsearched_short_terms: int = 0
    completeness: Completeness = "coverage_unavailable"
    limits: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope_type": self.scope_type,
            "facts_retrieved": self.facts_retrieved,
            "retrieval_limit": self.retrieval_limit,
            "retrieval_capped": self.retrieval_capped,
            "unsearched_short_terms": self.unsearched_short_terms,
            "facts_total_in_record": self.facts_total_in_record,
            "facts_set_aside_in_record": self.facts_set_aside_in_record,
            "facts_rejected_in_record": self.facts_rejected_in_record,
            "sources_total_in_record": self.sources_total_in_record,
            "unextracted_or_pending_sources": self.unextracted_or_pending_sources,
            "pending_by_reason": dict(self.pending_by_reason),
            "date_range_imported": {
                "earliest": self.earliest_fact_date,
                "latest": self.latest_fact_date,
            },
            "completeness": self.completeness,
            "limits": list(self.limits),
        }


# ---------------------------------------------------------------------------
# Pure pieces

# The word search (retrieval/topics.py::_tokenize_query) skips stopwords
# and anything shorter than three characters. Two-letter clinical terms
# (CT, MI, TB, IV) are dropped with them, so the search never looks for
# them.
SEARCH_MIN_TOKEN_LEN = 3


def unsearched_short_terms(question: str | None) -> int:
    """Count words in the question the word search skips for being short.

    Stopwords ("my", "an", "of") do not count; they carry no meaning.
    """
    if not question:
        return 0
    words = re.split(r"[^\w]+", question.lower())
    return sum(
        1 for w in words
        if 2 <= len(w) < SEARCH_MIN_TOKEN_LEN and w not in _STOPWORDS
    )


def pending_reason(
    *,
    source_type: str | None,
    extraction_status: str | None,
    has_plaintext: str | None,
    plaintext_length: str | None,
    pdf_render_status: str | None,
    latest_job_status: str | None,
    vision_present: bool,
    vision_error: str | None,
    vision_pending: str | None,
) -> str | None:
    """Why this source's content is not searchable yet, or None when it is.

    Inputs are the JSONB text values as Postgres returns them (`->>`), so
    booleans arrive as "true"/"false" and numbers as strings.
    """
    st = (source_type or "").lower()
    if st in PDF_TYPES:
        if pdf_render_status in ("pending", "rendering"):
            return "pdf_render_pending"
        if pdf_render_status == "failed":
            return "pdf_render_failed"
        if latest_job_status in ("pending", "running"):
            return "pdf_extraction_pending"
        if latest_job_status in ("failed", "cancelled"):
            return "extraction_failed"
        if latest_job_status == JOB_COMPLETED_PARTIAL:
            return "pdf_partially_extracted"
        if latest_job_status is None:
            return "pdf_not_extracted"
        return None
    if st == "photo":
        if not vision_present:
            return "photo_analysis_pending" if vision_pending == "true" else "photo_not_analyzed"
        if vision_error:
            return "photo_analysis_failed"
        return None
    if extraction_status == "failed":
        return "extraction_failed"
    if extraction_status in ("pending", "running"):
        return "clinical_note_unextracted" if st in CLINICAL_NOTE_TYPES else "extraction_pending"
    if st in CLINICAL_NOTE_TYPES and extraction_status not in ("completed", "skipped"):
        try:
            length = int(plaintext_length or 0)
        except ValueError:
            length = 0
        if has_plaintext == "true" and length >= CLINICAL_NOTE_MIN_PLAINTEXT:
            return "clinical_note_unextracted"
    return None


def classify_completeness(
    *,
    scope_type: str,
    retrieval_capped: bool,
    facts_total: int | None,
    short_terms: int = 0,
    facts_set_aside: int | None,
    sources_total: int | None,
    pending_sources: int | None,
) -> tuple[Completeness, tuple[str, ...]]:
    """Return the headline state plus every limit that applies.

    The headline is the limit that most restricts what an absence can
    mean, in this order: nothing imported, scope narrowed, cap reached,
    question words the search skipped, unprocessed sources.
    `full_imported_record` only when none applies.
    Set-aside facts never make the headline but are always listed.
    """
    if facts_total is None or sources_total is None or pending_sources is None:
        return "coverage_unavailable", ("coverage_unavailable",)
    if sources_total == 0 and facts_total == 0 and not facts_set_aside:
        return "empty_record", ("empty_record",)
    limits: list[str] = []
    if scope_type != "whole_record":
        limits.append("narrowed_scope")
    if retrieval_capped:
        limits.append("truncated_retrieval")
    if short_terms > 0:
        limits.append("short_terms_not_searched")
    if pending_sources > 0:
        limits.append("has_unextracted_sources")
    if facts_set_aside:
        limits.append("set_aside_facts")
    for state in (
        "narrowed_scope", "truncated_retrieval", "short_terms_not_searched",
        "has_unextracted_sources",
    ):
        if state in limits:
            return state, tuple(limits)
    return "full_imported_record", tuple(limits)


_SCOPE_WORDS: dict[str, str] = {
    "whole_record": "the whole record",
    "topic": "one dossier topic plus a word search of the record",
    "period": "one date range",
    "source": "selected sources only",
    "episode": "one Event's member facts only",
    "fact": "one fact and the evidence around it only",
    # Event Intelligence (ownchart#105): the anchor's day plus +-21 days.
    "event_window": "one Event's day and the 21 days either side of it only",
}

_ABSENCE_RULES: dict[str, str] = {
    "empty_record": (
        "Nothing has been imported into this record yet. If asked whether "
        "something happened, say the record is empty and nothing can be "
        "checked; never say it did not happen."
    ),
    "narrowed_scope": (
        "This turn searched a narrowed scope, not the whole record. If the "
        "asked-about item is not in the evidence, say it was not in what was "
        "retrieved for this scope and that the rest of the record was not "
        "searched this turn. Do not say it is absent from the record or from "
        "the imported records."
    ),
    "truncated_retrieval": (
        "The search found more matching facts than it could show. If the "
        "item is not in the evidence, say it was not in the retrieved "
        "subset. Do not say it is absent from the record or from the "
        "imported records."
    ),
    "short_terms_not_searched": (
        "Some words in the question are too short for the word search (two-"
        "letter terms such as CT, MI or TB), so it did not look for them. If "
        "the item is not in the evidence, say it isn't in what was retrieved "
        "because the search could not check for that term, and suggest "
        "asking again with the term spelled out. Do not say it is absent "
        "from the record or from the imported records."
    ),
    "has_unextracted_sources": (
        "Some imported sources have not been processed, so their content is "
        "not searchable. If the item is not in the evidence, say it isn't in "
        "what was retrieved, name the unprocessed sources as a place it "
        "could still be, and do not say it is absent from the record or "
        "from the imported records."
    ),
    "full_imported_record": (
        "The search checked every searchable imported fact for the words in "
        "the question and was not cut off, and no imported source is waiting "
        "to be processed. If the item is not in the evidence, say it was not "
        "found in the imported records and name the coverage above (fact "
        "and source counts, date span). Add that this is not proof it never "
        "happened: OwnChart only holds what has been imported, and the "
        "search matches words, so an entry worded differently (a brand name, "
        "an abbreviation, another language) can be missed. Never say the "
        "person has never had it."
    ),
    "coverage_unavailable": (
        "Coverage could not be computed for this turn. Treat any absence as "
        "not retrieved: say the item was not in what was retrieved, never "
        "that it is absent from the record."
    ),
}


def _count(n: int | None, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def format_coverage_block(cov: RetrievalCoverage) -> str:
    """Render the coverage block for the prompt. Counts and fixed wording
    only; no text from documents, topics or the question goes in here."""
    scope = _SCOPE_WORDS.get(cov.scope_type, "a narrowed scope")
    lines = [f"- scope searched: {scope} (scope_type={cov.scope_type})"]
    if cov.retrieval_capped:
        lines.append(
            f"- facts shown: {cov.facts_retrieved}; the cap is {cov.retrieval_limit} "
            "and more matching facts exist than were shown"
        )
    else:
        lines.append(
            f"- facts shown: {cov.facts_retrieved}; below the cap of "
            f"{cov.retrieval_limit}, so this search returned every match it found"
        )
    if cov.completeness != "coverage_unavailable":
        span = (
            f"{cov.earliest_fact_date} to {cov.latest_fact_date}"
            if cov.earliest_fact_date and cov.latest_fact_date
            else "no dated facts"
        )
        lines.append(
            f"- imported record: {_count(cov.facts_total_in_record, 'searchable fact')} "
            f"from {_count(cov.sources_total_in_record, 'source')}; fact dates {span}"
        )
        if cov.facts_set_aside_in_record:
            lines.append(
                f"- set aside and not searched: {_count(cov.facts_set_aside_in_record, 'fact')} "
                "the person deferred or kept as source-only"
            )
        if cov.facts_rejected_in_record:
            lines.append(
                f"- rejected by the person: {_count(cov.facts_rejected_in_record, 'fact')} "
                "(not true for them; not searched)"
            )
        if cov.unextracted_or_pending_sources:
            parts = [
                f"{n} {PENDING_REASON_LABELS.get(reason, reason)}"
                for reason, n in sorted(cov.pending_by_reason.items())
            ]
            lines.append(
                f"- not yet processed, content not searchable: "
                f"{_count(cov.unextracted_or_pending_sources, 'source')} ({'; '.join(parts)})"
            )
        else:
            lines.append("- not yet processed: none")
    if cov.unsearched_short_terms:
        lines.append(
            f"- question words too short for the word search: "
            f"{cov.unsearched_short_terms} (not searched for)"
        )
    lines.append(f"- completeness: {cov.completeness}")
    if cov.limits:
        lines.append(f"- limits: {', '.join(cov.limits)}")
    lines.append(f"- absence rule: {_ABSENCE_RULES[cov.completeness]}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Database


async def has_more_matches(
    db: AsyncSession,
    question: str,
    *,
    shown: set[uuid.UUID],
    limit: int,
    user_id: uuid.UUID | None,
    person_record_id: uuid.UUID | None,
    search: Callable[..., Awaitable[Sequence[Any]]] | None = None,
) -> bool:
    """True when the word search finds facts that were not shown.

    The search's diversity step can fill its `limit` slots with the same
    fact twice and return fewer than `limit` unique facts while dropping
    others, so "fewer than the cap" does not prove it saw every match.
    A second pass at twice the limit finds what the first dropped. Same
    filters as the first pass, so it is record-scoped the same way.
    `search` lets a route pass the search function it imported.
    """
    if person_record_id is None:
        return False
    if search is None:
        from ..retrieval.topics import search_facts
        search = search_facts
    wider = await search(
        db, question, limit=limit * 2,
        user_id=user_id, person_record_id=person_record_id,
    )
    return any(f.id not in shown for f in wider)


def _iso_date(value: datetime | None) -> str | None:
    return value.date().isoformat() if value is not None else None


async def _record_counts(
    db: AsyncSession, person_record_id: uuid.UUID,
) -> tuple[int, int, int, datetime | None, datetime | None, int, dict[str, int]]:
    in_search = ExtractedFact.review_state.notin_(SET_ASIDE_STATES + (REJECTED_STATE,))
    fact_row = (await db.execute(
        select(
            func.count().filter(in_search),
            func.count().filter(ExtractedFact.review_state.in_(SET_ASIDE_STATES)),
            func.count().filter(ExtractedFact.review_state == REJECTED_STATE),
            func.min(ExtractedFact.date_start).filter(in_search),
            func.max(ExtractedFact.date_start).filter(in_search),
        ).where(ExtractedFact.person_record_id == person_record_id)
    )).one()

    rm = SourceDocument.raw_metadata
    is_pdf = SourceDocument.source_type.in_(PDF_TYPES)
    is_note = SourceDocument.source_type.in_(CLINICAL_NOTE_TYPES)
    job_status = case(
        (
            (ExtractionJob.status == "completed")
            & (
                (func.coalesce(func.jsonb_typeof(ExtractionJob.only_pages), "null") != "null")
                | (
                    (func.jsonb_typeof(ExtractionJob.page_errors) == "array")
                    & (func.jsonb_array_length(
                        case(
                            (func.jsonb_typeof(ExtractionJob.page_errors) == "array",
                             ExtractionJob.page_errors),
                            else_=None,
                        )
                    ) > 0)
                )
            ),
            JOB_COMPLETED_PARTIAL,
        ),
        else_=ExtractionJob.status,
    )
    latest_job = (
        select(job_status)
        .where(ExtractionJob.source_document_id == SourceDocument.id)
        .where(ExtractionJob.person_record_id == person_record_id)
        .order_by(ExtractionJob.created_at.desc())
        .limit(1)
        .correlate(SourceDocument)
        .scalar_subquery()
    )
    # Label the per-source values in a subquery and group the outer query
    # by those labels. Grouping by the expressions directly would not
    # work: each copy of a JSONB key gets its own bind parameter, so
    # Postgres would not see the SELECT and GROUP BY expressions as equal.
    per_source = (
        select(
            SourceDocument.source_type.label("st"),
            rm["extraction_status"].astext.label("ext"),
            case((is_note, rm["has_plaintext"].astext), else_=None).label("has_pt"),
            case((is_note, rm["plaintext_length"].astext), else_=None).label("pt_len"),
            case((is_pdf, rm["pdf_render_status"].astext), else_=None).label("render"),
            case((is_pdf, latest_job), else_=None).label("job"),
            func.coalesce(rm.has_key("vision"), False).label("vis"),
            rm[("vision", "error")].astext.label("vis_err"),
            rm["vision_pending"].astext.label("vis_pending"),
        )
        .where(SourceDocument.person_record_id == person_record_id)
        .subquery()
    )
    keys = [per_source.c[k] for k in (
        "st", "ext", "has_pt", "pt_len", "render", "job", "vis", "vis_err", "vis_pending",
    )]
    source_rows = (await db.execute(
        select(*keys, func.count()).group_by(*keys)
    )).all()

    sources_total = 0
    pending: dict[str, int] = {}
    for (st, ext, has_pt, pt_len, render, job, vis, vis_err, vis_pending, n) in source_rows:
        sources_total += n
        reason = pending_reason(
            source_type=st, extraction_status=ext, has_plaintext=has_pt,
            plaintext_length=pt_len, pdf_render_status=render,
            latest_job_status=job, vision_present=bool(vis),
            vision_error=vis_err, vision_pending=vis_pending,
        )
        if reason is not None:
            pending[reason] = pending.get(reason, 0) + n
    return (
        int(fact_row[0] or 0), int(fact_row[1] or 0), int(fact_row[2] or 0),
        fact_row[3], fact_row[4], sources_total, pending,
    )


async def build_retrieval_coverage(
    db: AsyncSession,
    *,
    person_record_id: uuid.UUID | None,
    scope_type: str,
    facts_retrieved: int,
    retrieval_limit: int,
    more_matches: bool = False,
    question: str | None = None,
) -> RetrievalCoverage:
    """Coverage for one Ask, Chat or Event Intelligence turn.

    `facts_retrieved` counts real facts handed to the model (no synthetic
    planner summaries). The cap counts as reached when that number is at
    or above `retrieval_limit` (every gather path stops there), or when
    the caller saw more matches than it showed (`more_matches`): the word
    search can return fewer than `retrieval_limit` facts while dropping
    some, because its diversity step fills slots before de-duplicating.

    `question` is the text the word search ran on; two-letter terms in it
    were not searched for.

    Never raises. A missing record id or a failed query gives
    `coverage_unavailable`, which tells the model to treat any absence as
    not retrieved.
    """
    # Scope comes from the client. Anything unrecognised is reported as
    # "other" (still a narrowed scope) so free text never reaches the prompt.
    if scope_type not in _SCOPE_WORDS:
        scope_type = "other"
    capped = facts_retrieved >= retrieval_limit or more_matches
    short_terms = unsearched_short_terms(question)

    def _unavailable() -> RetrievalCoverage:
        return RetrievalCoverage(
            scope_type=scope_type, facts_retrieved=facts_retrieved,
            retrieval_limit=retrieval_limit, retrieval_capped=capped,
            facts_total_in_record=None, facts_set_aside_in_record=None,
            facts_rejected_in_record=None, sources_total_in_record=None,
            unextracted_or_pending_sources=None,
            unsearched_short_terms=short_terms,
            completeness="coverage_unavailable", limits=("coverage_unavailable",),
        )

    if person_record_id is None:
        return _unavailable()
    try:
        # A savepoint keeps a failed read from poisoning the caller's
        # transaction, which still has the answer to write.
        async with db.begin_nested():
            counts = await _record_counts(db, person_record_id)
    except Exception as e:  # noqa: BLE001
        # Counts only; no record content goes in this log line.
        log.warning(
            "retrieval_coverage_unavailable",
            error_type=type(e).__name__, error=str(e)[:300],
        )
        return _unavailable()

    in_search, set_aside, rejected, earliest, latest, sources_total, pending = counts
    pending_total = sum(pending.values())
    completeness, limits = classify_completeness(
        scope_type=scope_type, retrieval_capped=capped, facts_total=in_search,
        short_terms=short_terms,
        facts_set_aside=set_aside, sources_total=sources_total,
        pending_sources=pending_total,
    )
    return RetrievalCoverage(
        scope_type=scope_type,
        facts_retrieved=facts_retrieved,
        retrieval_limit=retrieval_limit,
        retrieval_capped=capped,
        facts_total_in_record=in_search,
        facts_set_aside_in_record=set_aside,
        facts_rejected_in_record=rejected,
        sources_total_in_record=sources_total,
        unextracted_or_pending_sources=pending_total,
        pending_by_reason=pending,
        earliest_fact_date=_iso_date(earliest),
        latest_fact_date=_iso_date(latest),
        unsearched_short_terms=short_terms,
        completeness=completeness,
        limits=limits,
    )
