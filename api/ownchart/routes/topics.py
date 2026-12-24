"""Topic + dossier endpoints."""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth_context import AuthContext, get_auth_context, require_role
from ..core.body_limit import QUESTION_MAX_CHARS
from ..core.config import get_settings
from ..core.consent import require_phi_consent
from ..core.db import get_session
from ..core.demo_session import (
    demo_scope_visible,
    demo_seeded_or_owned_clause,
    demo_session_owns,
    get_demo_session_id,
    require_demo_session_id,
)
from ..core.logger import get_logger
from ..llm import call_with_tool, get_registry
from ..llm.conversations import SAFETY_EMERGENCY, SAFETY_SELF_HARM
from ..models.brief_message import BriefMessage
from ..models.evidence_anchor import EvidenceAnchor
from ..models.extracted_fact import ExtractedFact
from ..models.model_run import ModelRun
from ..models.topic import Topic
from ..models.topic_brief import TopicBrief
from ..retrieval.effective import (
    EffectiveFact,
    apply_assertions,
    effective_facts,
    evidence_changed_at,
    load_assertions,
)
from ..retrieval.topics import (
    facts_for_topic,
    hidden_review_states,
    search_facts,
    topic_membership_clause,
)

# Self-harm guardrail keywords. Same approach as routes/ask.py — best-effort
# input filter; the LLM's own refusal also kicks in via safety_response.
_SELF_HARM_PATTERNS = re.compile(
    r"\b("
    r"kill\s+(myself|me)|suicid|end\s+my\s+life|"
    r"hurt\s+myself|self[-\s]?harm|cut\s+myself"
    r")\b",
    re.IGNORECASE,
)
_SELF_HARM_RESPONSE = (
    "If you're in crisis, please reach a person right now. In the US, "
    "call or text 988 for the Suicide & Crisis Lifeline. Outside the US, "
    "the IASP directory at https://www.iasp.info/resources/Crisis_Centres/ "
    "lists local options. I'm not able to help you with this through your "
    "record — but a human can."
)

router = APIRouter()
log = get_logger("ownchart.routes.topics")


class TopicSummary(BaseModel):
    id: str
    name: str
    slug: str
    aliases: list[str]
    description: str | None
    # Aliases under 3 characters were silently dropped by the
    # retrieval-time topic_membership_clause to avoid `%OA%`-style
    # ILIKE seq-scan explosions over the fact table. We surface them
    # here so the dossier UI can warn the user and suggest a rename.
    # See retrieval/topics.py::topic_membership_clause (2026-05-15 PM).
    ignored_aliases: list[str] = []


class CreateTopic(BaseModel):
    name: str
    aliases: list[str] = []
    description: str | None = None


class FactReadout(BaseModel):
    id: str
    fact_type: str
    label: str
    # docs/07 R5 — UI prefers display_label when present.
    display_label: str | None = None
    description: str | None
    date_start: datetime | None
    date_end: datetime | None
    date_precision: str | None
    confidence: int | None
    review_state: str
    extraction_method: str
    body_site: str | None
    laterality: str | None
    canonical_label: str | None
    canonical_description: str | None
    canonical_date_start: datetime | None
    # Source-link: enough to deep-link a fact back to its source page or
    # photo. Drawn from the first evidence anchor (the canonical one for
    # vision-extracted facts; arbitrary but stable for CCDA/notes).
    source_id: str | None = None
    source_page: int | None = None
    source_anchor_id: str | None = None
    source_anchor_type: str | None = None
    # The supporting text excerpt the extractor wrote into the anchor —
    # the actual "why do you think that?" evidence quoted from the
    # source. Limited to 280 chars in the readout to keep the payload
    # bounded; the full text is available on the source detail page.
    source_anchor_excerpt: str | None = None
    source_anchor_section_path: str | None = None


class FactCluster(BaseModel):
    """A collapsed group of similar facts in a dossier.

    Per docs/06: "Browsing should favor clusters over rows, stories
    over tables, evidence on demand." Each cluster summarizes a group
    of facts that share a label (e.g., 30k "Heart rate: ..." readings
    collapse into one cluster). The dossier renders one card per
    cluster with date range + counts; the user expands to see the
    individual facts.
    """

    cluster_id: str  # deterministic; safe to use in URLs
    fact_type: str
    label: str  # representative
    date_start_min: datetime | None
    date_start_max: datetime | None
    fact_count: int
    source_count: int
    needs_review_count: int


class DossierResponse(BaseModel):
    topic: TopicSummary
    clusters: list[FactCluster]
    total_facts: int
    # A small sample of dated facts used to render the dossier
    # timeline. Full per-cluster fact lists are fetched on demand via
    # /api/topics/{slug}/clusters/{cluster_id}/facts.
    timeline_facts: list[FactReadout]


class ExecBriefResponse(BaseModel):
    topic_slug: str
    brief_id: str | None
    model_run_id: str | None
    prompt_version: str | None
    generated_at: datetime | None
    error: str | None
    narrative: str | None
    well_supported: list[dict]
    uncertain: list[dict]
    suggested_questions: list[str]
    citations: list[dict]
    safety_response: str | None
    # ownchart#22: `well_supported` + `uncertain` as one claim list, each
    # tagged with its `section`, plus claim counts. Derived on read, so
    # briefs written before dossier_brief@4 get `support`/`ungrounded`
    # flags too. Their ids are not rechecked against evidence: rows
    # written before the 2026-11-10 audit fix may hold unchecked ids.
    claims: list[dict[str, Any]] = Field(default_factory=list)
    citation_audit: dict[str, Any] | None = None


# A topic brief reads one topic's facts, never the whole imported record.
BRIEF_COMPLETENESS = "narrowed_scope"


def _brief_claims(brief: TopicBrief) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from ..llm.citations import (
        SUPPORT_DIRECT,
        SUPPORT_INFERRED,
        ClaimAudit,
        citation_audit,
        validate_statements,
    )
    out: list[dict[str, Any]] = []
    audit = ClaimAudit()
    for section, rows, default in (
        ("well_supported", brief.well_supported or [], SUPPORT_DIRECT),
        ("uncertain", brief.uncertain or [], SUPPORT_INFERRED),
    ):
        # Stored ids were checked when the brief was written; recheck
        # only the flags, against the ids the rows already carry.
        present = {
            u for r in rows if isinstance(r, dict)
            for u in (_as_uuid(x) for x in (r.get("fact_ids") or []))
            if u is not None
        }
        # Replay what the model claimed so a downgraded absence keeps its
        # conflict flag on every read.
        replay = [
            {**r, "support": r.get("support_claimed") or r.get("support")}
            if isinstance(r, dict) else r
            for r in rows
        ]
        checked, a = validate_statements(
            replay, fact_ids=present, default_support=default,
            completeness=BRIEF_COMPLETENESS,
        )
        out.extend({**c, "section": section} for c in checked)
        audit = audit.merge(a)
    return out, citation_audit(None, audit)


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _brief_response(topic_slug: str, brief: TopicBrief | None) -> ExecBriefResponse | None:
    if brief is None:
        return None
    claims, audit = _brief_claims(brief)
    return ExecBriefResponse(
        topic_slug=topic_slug,
        brief_id=str(brief.id),
        model_run_id=str(brief.model_run_id) if brief.model_run_id else None,
        prompt_version=brief.prompt_version,
        generated_at=brief.generated_at,
        error=brief.error,
        narrative=brief.narrative,
        well_supported=list(brief.well_supported or []),
        uncertain=list(brief.uncertain or []),
        suggested_questions=list(brief.suggested_questions or []),
        citations=list(brief.citations or []),
        safety_response=brief.safety_response,
        claims=claims,
        citation_audit={**audit, "accepted": len(brief.citations or [])},
    )


def _slugify(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", name.strip().lower()).strip("-") or "topic"


def _topic_summary(t: Topic) -> TopicSummary:
    aliases = list(t.aliases or [])
    # Mirror retrieval/topics.py::topic_membership_clause threshold —
    # aliases shorter than 3 characters get silently dropped from the
    # membership clause to avoid Postgres seq-scan explosions on
    # `ILIKE '%OA%'`. Surface them as `ignored_aliases` so the UI
    # can warn and suggest renaming.
    ignored = [a for a in aliases if a and len(a.strip()) < 3]
    return TopicSummary(
        id=str(t.id),
        name=t.name,
        slug=t.slug,
        aliases=aliases,
        description=t.description,
        ignored_aliases=ignored,
    )


async def _fact_readouts(db: AsyncSession, facts: list[ExtractedFact]) -> list[FactReadout]:
    if not facts:
        return []
    fact_ids = [c.id for c in facts]
    # Deterministic latest-effective merge of every assertion on the fact
    # (retrieval/effective.py). The old code kept whichever UserAssertion
    # row the database happened to return last, so two corrections could
    # resolve to the older one.
    record_ids = {c.person_record_id for c in facts}
    assertions_by_fact = await load_assertions(
        db, fact_ids,
        person_record_id=next(iter(record_ids)) if len(record_ids) == 1 else None,
    )
    effective_by_fact: dict[uuid.UUID, EffectiveFact] = {
        c.id: apply_assertions(c, assertions_by_fact.get(c.id, ())) for c in facts
    }

    # Batch-load the first evidence anchor for each fact to expose source/page links.
    all_anchor_ids: list[uuid.UUID] = []
    first_anchor_for: dict[uuid.UUID, uuid.UUID] = {}
    for c in facts:
        if c.evidence_anchor_ids:
            first = c.evidence_anchor_ids[0]
            first_anchor_for[c.id] = first
            all_anchor_ids.append(first)
    anchors_by_id: dict[uuid.UUID, EvidenceAnchor] = {}
    if all_anchor_ids:
        anc_q = await db.execute(
            select(EvidenceAnchor).where(EvidenceAnchor.id.in_(all_anchor_ids))
        )
        for a in anc_q.scalars().all():
            anchors_by_id[a.id] = a

    out = []
    for c in facts:
        ef = effective_by_fact[c.id]
        anchor = anchors_by_id.get(first_anchor_for.get(c.id, uuid.UUID(int=0)))
        out.append(
            FactReadout(
                id=str(c.id),
                fact_type=c.fact_type,
                label=c.label,
                # The patient's correction wins for display; the original
                # stays in `label` so the UI can show "source said".
                display_label=ef.display_label if ef.corrected else c.display_label,
                description=c.description,
                date_start=c.date_start,
                date_end=c.date_end,
                date_precision=c.date_precision,
                confidence=c.confidence,
                review_state=c.review_state,
                extraction_method=c.extraction_method,
                body_site=c.body_site,
                laterality=c.laterality,
                canonical_label=ef.label if ef.label_changed else None,
                canonical_description=(
                    ef.description
                    if ef.corrected and ef.description != ef.original_description
                    else None
                ),
                canonical_date_start=ef.date_start if ef.date_changed else None,
                source_id=str(anchor.source_document_id) if anchor else None,
                source_page=anchor.page_number if anchor else None,
                source_anchor_id=str(anchor.id) if anchor else None,
                source_anchor_type=anchor.anchor_type if anchor else None,
                source_anchor_excerpt=(
                    (anchor.text_excerpt or "")[:280] or None
                ) if anchor else None,
                source_anchor_section_path=anchor.section_path if anchor else None,
            )
        )
    return out


@router.get("")
async def list_topics(
    request: Request,
    q: str | None = Query(default=None, description="Match name, slug, or any alias (ILIKE)."),
    limit: int = Query(default=200, ge=1, le=500),
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[TopicSummary]:
    """List Dossiers. `q` powers the chat Save menu's attach picker."""
    from sqlalchemy import text as _text
    stmt = (
        select(Topic)
        .where(Topic.person_record_id == ctx.active_record_id)
        .order_by(Topic.name)
        .limit(limit)
    )
    # MED-7: hide other demo visitors' save-as-topic dossiers. Seeded
    # topics (scope NULL) stay visible to all; no-op outside demo mode.
    _demo_clause = demo_seeded_or_owned_clause(
        request, table="topics", json_col="scope",
    )
    if _demo_clause is not None:
        stmt = stmt.where(_demo_clause)
    if q:
        pat = f"%{q.strip()}%"
        alias_match = _text(
            "EXISTS (SELECT 1 FROM unnest(topics.aliases) a WHERE a ILIKE :pat)"
        ).bindparams(pat=pat)
        stmt = stmt.where(or_(
            func.lower(Topic.name).like(func.lower(pat)),
            func.lower(Topic.slug).like(func.lower(pat)),
            alias_match,
        ))
    result = await db.execute(stmt)
    return [_topic_summary(t) for t in result.scalars().all()]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_topic(
    body: CreateTopic,
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> TopicSummary:
    """Create a new dossier scoped to the active record.

    M02 perimeter (Batch 6): slug uniqueness is per-record (migration
    0032 changed the UNIQUE constraint to (person_record_id, slug)),
    so two records can each have their own "Pregnancy" dossier
    without colliding. Caregiver+ required because a Topic shapes
    every dossier surface's retrieval.
    """
    user = ctx.user
    # ownchart#102: without the visitor cookie the row would carry no
    # stamp and read as seeded to every demo visitor.
    demo_sid = require_demo_session_id(request)
    slug = _slugify(body.name)
    existing = (await db.execute(
        select(Topic)
        .where(Topic.person_record_id == ctx.active_record_id)
        .where(Topic.slug == slug)
    )).scalar_one_or_none()
    if existing is not None:
        if demo_sid and not demo_session_owns(existing.scope, request):
            # Don't echo the slug: it may be another visitor's dossier.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Choose another name.",
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Topic '{slug}' already exists",
        )
    t = Topic(
        name=body.name,
        slug=slug,
        aliases=body.aliases,
        description=body.description,
        related_concepts=[],
        created_by=user.id,
        person_record_id=ctx.active_record_id,
        # MED-7: per-visitor demo isolation marker (NULL outside demo).
        scope={"demo_session_id": demo_sid} if demo_sid else None,
    )
    db.add(t)
    await db.commit()
    await db.refresh(t)
    return _topic_summary(t)


async def _resolve_topic_or_404(
    db: AsyncSession, slug: str, *, person_record_id: uuid.UUID,
    request: Request | None = None,
) -> Topic:
    """Resolve a topic by slug **scoped to the active record**.

    M02 perimeter (Batch 6): post-migration 0032 Topics carry a
    UNIQUE(person_record_id, slug) constraint, so two records can
    each have their own "Pregnancy" dossier. This helper enforces
    record scope at every resolution point — cross-record slugs
    return 404, never the other record's row.

    MED-7: when ``request`` is supplied and we're in demo mode, a Topic
    another visitor created via save-as-topic (its ``scope`` carries a
    different ``demo_session_id``) returns 404 too — the shared demo
    account is single-record, so record scope alone can't isolate
    visitors. Seeded Topics (scope NULL) stay resolvable by everyone.
    Passing ``request`` is a no-op outside demo mode.
    """
    result = await db.execute(
        select(Topic)
        .where(Topic.slug == slug)
        .where(Topic.person_record_id == person_record_id)
    )
    t = result.scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found")
    if request is not None and not demo_scope_visible(t.scope, request):
        # Don't disclose that another visitor's dossier exists.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found")
    return t


DEMO_SEEDED_TOPIC_READ_ONLY = "Demo mode: sample dossiers are read-only."


def _require_demo_topic_write(topic: Topic, request: Request) -> None:
    """Gate a write to a Topic's own shared rows (brief, brief thread).

    No-op outside demo mode. In demo mode the visitor needs the session
    cookie (403) and must own the dossier: a seeded dossier's brief and
    thread are shown to every visitor, so a write there would publish
    one visitor's text to the next (ownchart#102). Call after
    ``_resolve_topic_or_404(..., request=request)``, which already 404s
    other visitors' dossiers.
    """
    if not get_settings().demo_mode:
        return
    require_demo_session_id(request)
    if not demo_session_owns(topic.scope, request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=DEMO_SEEDED_TOPIC_READ_ONLY,
        )


def _cluster_id_for(fact_type: str, normalized_label: str) -> str:
    """Deterministic 12-char id for `(fact_type, normalized_label)`.

    Used in URLs (`/clusters/{cluster_id}/facts`). The endpoint
    enumerates a topic's grouping keys to find the matching pair —
    no persisted cluster rows, cheap and stale-proof.

    The grouping rule lives in the dossier route's ``norm_expr`` SQL
    expression: ``lower(trim(regexp_replace(split_part(label, ':', 1), '\\s+', ' ', 'g')))``.
    Auto Export labels (``Heart rate: 72 bpm``) collapse on the prefix
    before ':'; CCDA / vision labels (no colon) match on the whole
    label whitespace-normalized.
    """
    raw = f"{fact_type}|{normalized_label}"
    # cluster_id appears in URLs; keep sha1 so existing ids stay valid.
    return hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def _clean_cluster_header(rep_label: str) -> str:
    """Display label for a cluster card.

    For Auto Export-style ``Metric: value`` labels, drop the value to
    show ``Heart rate`` rather than ``Heart rate: 72 bpm``. For other
    labels, return as-is.
    """
    if ":" in rep_label:
        return rep_label.split(":", 1)[0].strip()
    return rep_label


@router.get("/{slug}")
async def get_topic_dossier(
    slug: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> DossierResponse:
    """Return the dossier as cluster summaries + a small timeline sample.

    Per docs/06: clusters over rows, evidence on demand. The cluster
    cards collapse repetitive facts ("Heart rate: …" × 30k); the
    timeline sample gives the dossier shape without dumping every
    fact into the response. Per-cluster expansion happens via
    `/clusters/{cluster_id}/facts`.
    """
    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )
    clause = topic_membership_clause(topic)
    if clause is None:
        return DossierResponse(
            topic=_topic_summary(topic),
            clusters=[],
            total_facts=0,
            timeline_facts=[],
        )

    # Aggregation key the SQL group-by uses — same shape as
    # `_normalize_cluster_label` but expressed in Postgres so we never
    # hydrate 30k+ ORM rows just to count.
    norm_expr = func.lower(
        func.trim(
            func.regexp_replace(
                func.split_part(ExtractedFact.label, ":", 1), r"\s+", " ", "g"
            )
        )
    )

    # M02 perimeter: defense-in-depth scope on every dossier query
    # below. topic_membership_clause matches by alias/label_pattern
    # and doesn't constrain person_record_id; AND in the record
    # filter explicitly so the aggregates only see in-scope facts.
    base_filter = (
        ExtractedFact.review_state.notin_(hidden_review_states())
        & (ExtractedFact.person_record_id == ctx.active_record_id)
    )

    # Query 1: cluster aggregates (counts, date range, representative
    # label) — entirely in SQL.
    cluster_q = await db.execute(
        select(
            ExtractedFact.fact_type,
            norm_expr.label("norm_label"),
            func.count().label("fact_count"),
            func.count()
            .filter(ExtractedFact.review_state == "needs_review")
            .label("needs_review_count"),
            func.min(ExtractedFact.date_start).label("dmin"),
            func.max(ExtractedFact.date_start).label("dmax"),
            # Representative label = the longest non-null one in the group.
            (
                func.array_agg(
                    ExtractedFact.label,
                    order_by=func.length(ExtractedFact.label).desc().nullslast(),
                )
            ).label("labels_by_length"),
        )
        .where(clause)
        .where(base_filter)
        .group_by(ExtractedFact.fact_type, norm_expr)
    )
    rows = cluster_q.all()

    total_facts = sum(int(r.fact_count) for r in rows)

    # Query 2: distinct source counts per cluster — done by joining
    # extracted_facts → unnest(evidence_anchor_ids) → evidence_anchors
    # and grouping on the same key.
    anchor_id = func.unnest(ExtractedFact.evidence_anchor_ids).label("anchor_id")
    sub = (
        select(
            ExtractedFact.fact_type.label("ft"),
            norm_expr.label("nl"),
            anchor_id,
        )
        .where(clause)
        .where(base_filter)
        .subquery()
    )
    src_q = await db.execute(
        select(
            sub.c.ft,
            sub.c.nl,
            func.count(func.distinct(EvidenceAnchor.source_document_id)).label("src_count"),
        )
        .join(EvidenceAnchor, EvidenceAnchor.id == sub.c.anchor_id)
        .group_by(sub.c.ft, sub.c.nl)
    )
    src_by_key: dict[tuple[str, str], int] = {
        (ft, nl): int(c) for (ft, nl, c) in src_q.all()
    }

    clusters_out: list[FactCluster] = []
    for r in rows:
        rep = ""
        if r.labels_by_length:
            for candidate in r.labels_by_length:
                if candidate:
                    rep = candidate
                    break
        clusters_out.append(
            FactCluster(
                cluster_id=_cluster_id_for(r.fact_type, r.norm_label or ""),
                fact_type=r.fact_type,
                label=_clean_cluster_header(rep) or rep or (r.norm_label or ""),
                date_start_min=r.dmin,
                date_start_max=r.dmax,
                fact_count=int(r.fact_count),
                source_count=src_by_key.get((r.fact_type, r.norm_label or ""), 0),
                needs_review_count=int(r.needs_review_count),
            )
        )

    # Sort: needs-review first (surface what wants attention), then
    # fact_count desc, then latest date desc as a tiebreak.
    clusters_out.sort(
        key=lambda c: (
            -c.needs_review_count,
            -c.fact_count,
            -(c.date_start_max.timestamp() if c.date_start_max else 0),
            c.label.lower(),
        )
    )

    # Query 3: a small timeline sample — top dated facts ordered by
    # date. We don't need 5-per-cluster anymore now that the cards
    # show the date range; a flat top-N is simpler and the timeline's
    # role is to give the dossier its shape, not to enumerate.
    tl_q = await db.execute(
        select(ExtractedFact)
        .where(clause)
        .where(base_filter)
        .where(ExtractedFact.date_start.isnot(None))
        .order_by(ExtractedFact.date_start.asc())
        .limit(200)
    )
    timeline_facts = list(tl_q.scalars().all())

    return DossierResponse(
        topic=_topic_summary(topic),
        clusters=clusters_out,
        total_facts=total_facts,
        timeline_facts=await _fact_readouts(db, timeline_facts),
    )


@router.get("/{slug}/clusters/{cluster_id}/facts")
async def get_cluster_facts(
    slug: str,
    cluster_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
    limit: int = 500,
) -> list[FactReadout]:
    """Return the facts inside one cluster, newest first.

    Capped at `limit` (default 500) — for Auto Export clusters with
    30k+ facts we don't try to ship all of them; the user gets the
    most recent slice and can drill deeper via Discover or the
    per-metric layer (#46) once that lands.
    """
    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )
    clause = topic_membership_clause(topic)
    if clause is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="cluster not found")
    base_filter = (
        ExtractedFact.review_state.notin_(hidden_review_states())
        & (ExtractedFact.person_record_id == ctx.active_record_id)
    )
    norm_expr = func.lower(
        func.trim(
            func.regexp_replace(
                func.split_part(ExtractedFact.label, ":", 1), r"\s+", " ", "g"
            )
        )
    )

    # Resolve which (fact_type, normalized_label) pair the cluster_id
    # encodes by enumerating the topic's distinct grouping keys.
    key_q = await db.execute(
        select(ExtractedFact.fact_type, norm_expr.label("norm"))
        .where(clause)
        .where(base_filter)
        .group_by(ExtractedFact.fact_type, norm_expr)
    )
    match: tuple[str, str] | None = None
    for ft, nl in key_q.all():
        if _cluster_id_for(ft, nl or "") == cluster_id:
            match = (ft, nl or "")
            break
    if match is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="cluster not found")

    cap = max(1, min(limit, 2000))
    fact_q = await db.execute(
        select(ExtractedFact)
        .where(clause)
        .where(base_filter)
        # Q8 (2026-05-11): source_only facts are hidden by default in
        # the cluster list. They're still searchable from the source
        # detail page's "show source-only" toggle.
        .where(or_(
            ExtractedFact.significance.is_(None),
            ExtractedFact.significance != "source_only",
        ))
        .where(ExtractedFact.fact_type == match[0])
        .where(norm_expr == match[1])
        .order_by(
            ExtractedFact.date_start.desc().nullslast(),
            ExtractedFact.created_at.desc(),
        )
        .limit(cap)
    )
    facts = list(fact_q.scalars().all())
    return await _fact_readouts(db, facts)


def _format_facts_block(facts: list[EffectiveFact]) -> str:
    """Prompt block for the topic brief, from effective (corrected) facts."""
    lines = []
    for ef in facts:
        c = ef.fact
        date_str = ""
        if ef.date_start:
            date_str = ef.date_start.date().isoformat()
            if c.date_precision and c.date_precision != "day" and not ef.date_changed:
                date_str = f"{date_str} ({c.date_precision})"
        body = ef.description or ef.label
        line = (
            f"- fact_id={c.id} type={c.fact_type} date={date_str or '?'} "
            f"confidence={c.confidence or '?'} class={ef.claim_class}\n"
            f"  label: {ef.label}\n  excerpt: {body[:300]}"
        )
        note = ef.correction_note()
        if note:
            line += f"\n  correction: {note}"
            if ef.label_changed:
                line += f"\n  original_label: {ef.original_label}"
        lines.append(line)
    return "\n".join(lines) if lines else "(no facts yet)"


def _format_assertions_block(facts: list[EffectiveFact]) -> str:
    """Honest summary of how corrections were applied in the facts block."""
    corrected = sum(1 for ef in facts if ef.corrected)
    confirmed = sum(1 for ef in facts if ef.confirmed and not ef.corrected)
    rejected = sum(1 for ef in facts if ef.rejected)
    if not (corrected or confirmed or rejected):
        return "(the patient has not corrected, confirmed or rejected any of these facts)"
    return (
        f"{corrected} fact(s) carry the patient's corrections — their label/date/"
        "description above ARE the corrected values and each has a `correction:` "
        f"line with the source's original. {confirmed} confirmed unchanged. "
        f"{rejected} rejected by the patient — do not present those as true. "
        "Corrections are this person's working record; the source original is "
        "kept for reference and may be mentioned as what the record said."
    )


async def _latest_brief(db: AsyncSession, topic_id: uuid.UUID) -> TopicBrief | None:
    return (await db.execute(
        select(TopicBrief)
        .where(TopicBrief.topic_id == topic_id)
        .order_by(TopicBrief.generated_at.desc())
        .limit(1)
    )).scalar_one_or_none()


@router.get("/{slug}/brief")
async def get_latest_brief(
    slug: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> ExecBriefResponse | None:
    """Return the latest persisted brief for this topic, or null if none.

    Cheap read — no Anthropic call. The dossier hydrates this on render
    so users don't pay for regeneration just to view what's already
    been written.
    """
    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )
    brief = await _latest_brief(db, topic.id)
    return _brief_response(topic.slug, brief)


@router.post("/{slug}/brief")
async def generate_exec_brief(
    slug: str,
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> ExecBriefResponse:
    """Generate a fresh brief and persist it as a TopicBrief row.

    Always writes a new row (versioned, not regenerate-in-place) so
    users can diff understanding over time as new evidence lands.
    """
    user = ctx.user
    require_phi_consent(user)
    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )
    _require_demo_topic_write(topic, request)
    facts = await facts_for_topic(
        db, topic, person_record_id=ctx.active_record_id,
    )

    effective = await effective_facts(
        db, facts, person_record_id=ctx.active_record_id,
    )
    prompt = get_registry().get("dossier_brief")
    user_vars = {
        "topic_name": topic.name,
        "topic_aliases": ", ".join(topic.aliases or []) or "(none)",
        "facts_block": _format_facts_block(effective),
        "assertions_block": _format_assertions_block(effective),
    }
    result = await call_with_tool(
        db, user, prompt,
        user_vars=user_vars,
        purpose="dossier_brief",
        input_source_ids=[],
        person_record_id=topic.person_record_id,
        tool_name="emit_brief",
    )
    out = result.tool_input or {}

    # Audit item 7: a brief may cite only the facts it was given. Fact
    # ids from elsewhere (another record, hallucinated) are stripped;
    # statements left without support are flagged `unsupported` for the
    # UI to qualify.
    # ownchart#22: `well_supported` / `uncertain` are the brief's claims.
    # Each keeps a `support` value; a `direct` claim left with no fact_ids
    # is flagged `ungrounded`, and a brief never searched the whole
    # record, so "not in your imported records" is downgraded.
    from ..llm.citations import (
        SUPPORT_DIRECT,
        SUPPORT_INFERRED,
        fact_citations_from_claims,
        filter_fact_ids,
        validate_statements,
    )
    allowed_ids = {f.id for f in facts}
    well_supported, a1 = validate_statements(
        out.get("well_supported") or [], fact_ids=allowed_ids,
        default_support=SUPPORT_DIRECT, completeness=BRIEF_COMPLETENESS,
    )
    uncertain, a2 = validate_statements(
        out.get("uncertain") or [], fact_ids=allowed_ids,
        default_support=SUPPORT_INFERRED, completeness=BRIEF_COMPLETENESS,
    )
    claim_audit = a1.merge(a2)
    raw_citations = [c for c in (out.get("citations") or []) if isinstance(c, dict)]
    kept_ids, d3 = filter_fact_ids([c.get("fact_id") for c in raw_citations], allowed_ids)
    kept_set = set(kept_ids)
    brief_citations = []
    for c in raw_citations:
        fid = _as_uuid(c.get("fact_id"))
        if fid is not None and str(fid) in kept_set:
            kept_set.discard(str(fid))
            brief_citations.append({**c, "fact_id": str(fid)})
    brief_citations = fact_citations_from_claims(
        brief_citations, well_supported + uncertain,
    )
    if d3 or claim_audit.claim_ids_stripped or claim_audit.claims_ungrounded:
        log.warning(
            "brief_citations_dropped", topic=topic.slug,
            dropped_statement_ids=claim_audit.claim_ids_stripped,
            dropped_citations=d3,
            claims_ungrounded=claim_audit.claims_ungrounded,
        )

    brief = TopicBrief(
        topic_id=topic.id,
        person_record_id=ctx.active_record_id,
        model_run_id=result.model_run_id,
        prompt_version=prompt.version_tag,
        narrative=out.get("narrative"),
        well_supported=well_supported,
        uncertain=uncertain,
        suggested_questions=out.get("suggested_questions", []) or [],
        citations=brief_citations,
        safety_response=out.get("safety_response"),
        error=result.error,
    )
    db.add(brief)
    await db.commit()
    await db.refresh(brief)

    resp = _brief_response(topic.slug, brief)
    if resp is None:  # unreachable: brief was just written
        raise HTTPException(status_code=500, detail="brief not persisted")
    if resp.citation_audit is not None:
        # The stored rows already lost their stripped ids; report how
        # many on the response that produced them.
        resp.citation_audit["dropped"] = d3
        resp.citation_audit["claim_ids_stripped"] = claim_audit.claim_ids_stripped
        resp.citation_audit["stripped_ids_count"] = d3 + claim_audit.claim_ids_stripped
    return resp


# ---------------------------------------------------------------------------
# Threaded follow-up on a dossier brief
# ---------------------------------------------------------------------------


class BriefMessageReadout(BaseModel):
    id: str
    role: str  # 'user' | 'assistant'
    content: str
    citations: list[dict]
    retrieved_fact_count: int | None
    model_run_id: str | None
    safety_response: str | None
    error: str | None
    created_at: datetime
    # Additive (ownchart#121); older clients ignore them.
    # Model that wrote an assistant reply, from its ModelRun.
    model: str | None = None
    # Claim-level evidence and citation counts for the reply, checked by
    # llm/citations.py when it was written. Replies written before
    # ownchart#121 have neither.
    claims: list[dict[str, Any]] = Field(default_factory=list)
    citation_audit: dict[str, Any] | None = None
    # True when a correction or import landed after the reply was written.
    predates_changes: bool = False
    # "self_harm" | "emergency" | None. Clients show the crisis card.
    safety_kind: str | None = None


# brief_messages has no column for the claim check, so it rides in the
# `citations` JSONB list as one entry keyed `claim_check` (no `fact_id`).
# `_split_citations` takes it back out; topics.py is the only reader of
# that column, and clients only ever see the `{fact_id, note?}` entries.
_CLAIM_CHECK = "claim_check"


def _split_citations(
    raw: list[dict] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cites: list[dict[str, Any]] = []
    check: dict[str, Any] = {}
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        if _CLAIM_CHECK in entry:
            if isinstance(entry[_CLAIM_CHECK], dict):
                check = entry[_CLAIM_CHECK]
            continue
        cites.append(entry)
    return cites, check


def _msg_readout(
    m: BriefMessage,
    *,
    model: str | None = None,
    changed_at: datetime | None = None,
) -> BriefMessageReadout:
    cites, check = _split_citations(m.citations)
    claims = check.get("claims")
    audit = check.get("audit")
    if m.safety_response:
        safety_kind: str | None = SAFETY_SELF_HARM
    elif check.get("emergency") is True:
        safety_kind = SAFETY_EMERGENCY
    else:
        safety_kind = None
    return BriefMessageReadout(
        id=str(m.id),
        role=m.role,
        content=m.content,
        citations=cites,
        retrieved_fact_count=m.retrieved_fact_count,
        model_run_id=str(m.model_run_id) if m.model_run_id else None,
        safety_response=m.safety_response,
        error=m.error,
        created_at=m.created_at,
        model=model,
        claims=claims if isinstance(claims, list) else [],
        citation_audit=audit if isinstance(audit, dict) else None,
        safety_kind=safety_kind,
        predates_changes=(
            m.role == "assistant"
            and changed_at is not None
            and m.created_at is not None
            and changed_at > m.created_at
        ),
    )


async def _thread_readouts(
    db: AsyncSession, msgs: list[BriefMessage], person_record_id: uuid.UUID,
) -> list[BriefMessageReadout]:
    """Readouts with the writing model and the staleness cue filled in."""
    run_ids = {m.model_run_id for m in msgs if m.model_run_id is not None}
    models: dict[uuid.UUID, str] = {}
    if run_ids:
        rows = (await db.execute(
            select(ModelRun.id, ModelRun.model).where(ModelRun.id.in_(run_ids))
        )).all()
        models = {rid: model for rid, model in rows}
    changed_at = await evidence_changed_at(db, person_record_id)
    return [
        _msg_readout(
            m,
            model=models.get(m.model_run_id) if m.model_run_id else None,
            changed_at=changed_at,
        )
        for m in msgs
    ]


class FollowupRequest(BaseModel):
    question: str = Field(max_length=QUESTION_MAX_CHARS)


def _is_self_harm(text: str) -> bool:
    return bool(_SELF_HARM_PATTERNS.search(text or ""))


def _format_brief_for_prompt(brief: TopicBrief | None) -> str:
    if brief is None or not brief.narrative:
        return "(no brief has been generated yet for this topic)"
    well = brief.well_supported or []
    unc = brief.uncertain or []
    parts = [brief.narrative.strip()]
    if well:
        parts.append("Well-supported (from the brief):")
        for w in well:
            parts.append(
                f"  - {w.get('statement', '')} [fact_ids: {', '.join(w.get('fact_ids', []) or [])}]"
            )
    if unc:
        parts.append("Uncertain (from the brief):")
        for u in unc:
            why = u.get("why_uncertain")
            line = f"  - {u.get('statement', '')}"
            if why:
                line += f" — {why}"
            line += f" [fact_ids: {', '.join(u.get('fact_ids', []) or [])}]"
            parts.append(line)
    return "\n".join(parts)


def _format_messages_for_prompt(msgs: list[BriefMessage], limit: int = 12) -> str:
    """Render the last N turns as plain dialogue for the prompt context.

    We cap at `limit` turns and drop earlier history to keep the prompt
    bounded — V1 conversations are short; long-context summarization is
    a V1.1 problem.
    """
    if not msgs:
        return "(this is the first follow-up; no prior turns)"
    tail = msgs[-limit:]
    lines = []
    for m in tail:
        prefix = "USER:" if m.role == "user" else "ASSISTANT:"
        lines.append(f"{prefix} {m.content}")
    return "\n".join(lines)


async def _thread_for_topic(db: AsyncSession, topic_id: uuid.UUID) -> list[BriefMessage]:
    res = await db.execute(
        select(BriefMessage)
        .where(BriefMessage.topic_id == topic_id)
        .order_by(BriefMessage.created_at.asc())
    )
    return list(res.scalars().all())


@router.get("/{slug}/thread")
async def get_brief_thread(
    slug: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[BriefMessageReadout]:
    """Return the conversation thread for this topic's dossier brief.

    Legacy path retained for backward compatibility. New clients
    should use POST /api/topics/{slug}/conversation to get a
    docs/10 Conversation object scoped to this topic, then
    interact through /api/conversations/{id}/messages.
    """
    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )
    msgs = await _thread_for_topic(db, topic.id)
    return await _thread_readouts(db, msgs, ctx.active_record_id)


class TopicConversationOut(BaseModel):
    conversation_id: str
    created: bool


class DossierConversationOut(BaseModel):
    id: str
    title: str | None
    kind: str
    last_message_at: datetime | None
    created_at: datetime
    starred: bool
    archived: bool


@router.get("/{slug}/conversations", response_model=list[DossierConversationOut])
async def list_topic_conversations(
    slug: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[DossierConversationOut]:
    """List conversations attached to this dossier.

    Two kinds of attachment surface here:
      1. **Explicit attach** — conversation re-scoped via
         `POST /api/topics/{slug}/attach-conversation` (carries
         `scope.attached_at`). These rank first so a freshly
         attached chat lands at the top of the user's "I just
         saved this here" view.
      2. **Legacy / scope-derived** — conversations created via
         `POST /api/topics/{slug}/conversation` or auto-flipped
         by save-as-topic conflict handling. Sorted below
         explicit attaches by last_message_at.

    Newest-active wins inside each band.

    M02 perimeter (Batch 6): conversations are scoped by both
    user_id AND person_record_id. Topic slugs are unique per record
    (post-0032), so a slug match alone could in principle find a
    conversation pinned to a different record's similarly-named
    Topic — the explicit person_record_id filter blocks that.
    """
    from sqlalchemy import text as _text

    from ..models.conversation import Conversation
    user = ctx.user
    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )
    stmt = (
        select(Conversation)
        .where(Conversation.user_id == user.id)
        .where(Conversation.person_record_id == ctx.active_record_id)
        .where(Conversation.archived.is_(False))
        .where(_text("scope->>'topic_slug' = :slug").bindparams(slug=topic.slug))
    )
    # Demo: a seeded dossier is shared, its chats are not. Only this
    # visitor's own conversations list here (ownchart#102).
    if get_settings().demo_mode:
        sid = get_demo_session_id(request)
        if not sid:
            return []
        stmt = stmt.where(
            _text("conversations.scope->>'demo_session_id' = :dsid")
            .bindparams(dsid=sid)
        )
    rows = list((await db.execute(
        stmt.order_by(
            Conversation.last_message_at.desc().nullslast(),
            Conversation.created_at.desc(),
        )
    )).scalars().all())
    rows = [r for r in rows if demo_session_owns(r.scope, request)]

    def _attached_at_key(r: Conversation):
        # Returns (has_explicit_attach: 0|1, attached_at_iso_string)
        # so reverse-sorted: explicit attaches first, then by most
        # recent attached_at within that group.
        sc = r.scope if isinstance(r.scope, dict) else {}
        at = sc.get("attached_at")
        if isinstance(at, str):
            return (1, at)
        return (0, "")

    rows.sort(key=_attached_at_key, reverse=True)

    return [
        DossierConversationOut(
            id=str(r.id),
            title=r.title,
            kind=r.kind,
            last_message_at=r.last_message_at,
            created_at=r.created_at,
            starred=r.starred,
            archived=r.archived,
        )
        for r in rows
    ]


@router.post("/{slug}/conversation", response_model=TopicConversationOut,
             status_code=status.HTTP_201_CREATED)
async def get_or_create_topic_conversation(
    slug: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> TopicConversationOut:
    """Get-or-create the user's dossier-scoped Conversation for this
    topic (iOS-asked migration target away from `/brief`).

    Reuses the most recent non-archived Conversation whose
    scope.topic_slug matches; otherwise creates a fresh one with
    kind='dossier_followup' so subsequent /api/conversations/{id}
    /messages calls land in a stable thread.
    """
    from ..llm.conversations import create_conversation
    from ..models.conversation import Conversation
    user = ctx.user
    # Demo: the new conversation must carry the visitor stamp, or it
    # would match no visitor's filter (ownchart#102). 403 without it.
    demo_sid = require_demo_session_id(request)
    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )

    # Manual scope.topic_slug lookup — JSONB containment query.
    from sqlalchemy import text as _text
    stmt = (
        select(Conversation)
        .where(Conversation.user_id == user.id)
        .where(Conversation.person_record_id == ctx.active_record_id)
        .where(Conversation.kind == "dossier_followup")
        .where(Conversation.archived.is_(False))
        .where(_text("scope->>'topic_slug' = :slug").bindparams(slug=topic.slug))
    )
    if demo_sid:
        # Reuse only this visitor's thread, never another visitor's.
        stmt = stmt.where(
            _text("conversations.scope->>'demo_session_id' = :dsid")
            .bindparams(dsid=demo_sid)
        )
    row = (await db.execute(
        stmt.order_by(Conversation.last_message_at.desc().nullslast(),
                      Conversation.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    if row is not None and demo_session_owns(row.scope, request):
        return TopicConversationOut(conversation_id=str(row.id), created=False)

    new_scope: dict[str, str] = {"type": "topic", "topic_slug": topic.slug}
    if demo_sid:
        new_scope["demo_session_id"] = demo_sid
    conv = await create_conversation(
        db, user,
        kind="dossier_followup",
        title=f"Dossier: {topic.name}",
        scope=new_scope,
        person_record_id=ctx.active_record_id,
    )
    return TopicConversationOut(conversation_id=str(conv.id), created=True)


class AttachConversationToTopicRequest(BaseModel):
    conversation_id: uuid.UUID


class AttachConversationToTopicResponse(BaseModel):
    slug: str
    conversation_id: str
    already_attached: bool


@router.post("/{slug}/attach-conversation",
             response_model=AttachConversationToTopicResponse)
async def attach_conversation_to_topic_route(
    slug: str,
    body: AttachConversationToTopicRequest,
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> AttachConversationToTopicResponse:
    """Attach an existing Conversation to an existing Dossier.

    Re-scopes the conversation so retrieval picks up the dossier's
    membership clause on future messages. Idempotent — if the
    conversation already points at this slug, returns
    already_attached=true without changing anything else.

    Stamps `scope.attached_at` (ISO timestamp) when this is an
    explicit attach so the dossier conversations list can sort
    explicit attaches above legacy scope-derived ones.

    Writes a `topic_conversation_attached` AuditEvent so the action
    has a paper trail (the bug Nick caught 2026-05-15: a
    SaveMenu picker that confused Event and Dossier left no audit
    trail to distinguish the two).
    """
    from datetime import datetime

    from ..models.audit_event import AuditEvent
    from ..models.conversation import Conversation

    user = ctx.user
    demo_sid = require_demo_session_id(request)
    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )
    conv = await db.get(Conversation, body.conversation_id)
    # M02 perimeter: attach is only legal for a same-record
    # conversation. Cross-record attach would re-scope a sibling
    # record's chat into this dossier — backdoor. Demo: only the
    # visitor's own conversation (ownchart#102).
    if (
        conv is None
        or conv.user_id != user.id
        or conv.person_record_id != ctx.active_record_id
        or not demo_session_owns(conv.scope, request)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    current_scope = conv.scope or {}
    already = (
        isinstance(current_scope, dict)
        and current_scope.get("type") == "topic"
        and current_scope.get("topic_slug") == topic.slug
    )
    if not already:
        new_scope = {
            "type": "topic",
            "topic_slug": topic.slug,
            "attached_at": datetime.now(UTC).isoformat(),
        }
        # Keep the visitor stamp through the re-scope; dropping it would
        # leave the thread unowned and hidden from its own creator.
        if demo_sid:
            new_scope["demo_session_id"] = demo_sid
        conv.scope = new_scope
        conv.kind = "dossier_followup"
        db.add(AuditEvent(
            user_id=user.id,
            person_record_id=ctx.active_record_id,
            event_type="topic_conversation_attached",
            subject_type="topic",
            subject_id=str(topic.id),
            detail={
                "conversation_id": str(conv.id),
                "topic_slug": topic.slug,
            },
        ))
        await db.commit()
    return AttachConversationToTopicResponse(
        slug=topic.slug,
        conversation_id=str(conv.id),
        already_attached=already,
    )


@router.post("/{slug}/ask")
async def ask_followup(
    slug: str,
    body: FollowupRequest,
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> list[BriefMessageReadout]:
    """Append a user question to the dossier thread and run a cited reply.

    The thread is anchored to the topic, not to a single brief
    generation — when the user regenerates the brief later, the
    conversation continues. Each message records which brief was
    current at the time for audit reconstruction.

    Returns the new pair of messages (user + assistant). The full
    thread is fetchable via GET /thread.
    """
    user = ctx.user
    if not body.question or not body.question.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="empty question")

    topic = await _resolve_topic_or_404(
        db, slug, person_record_id=ctx.active_record_id, request=request,
    )
    _require_demo_topic_write(topic, request)

    # Self-harm input guard. The user message gets persisted (so the
    # thread shows what was asked) but the assistant skips the LLM
    # round-trip and emits the safety response directly.
    if _is_self_harm(body.question):
        u_msg = BriefMessage(
            topic_id=topic.id,
            person_record_id=ctx.active_record_id,
            user_id=user.id, role="user", content=body.question,
        )
        db.add(u_msg)
        await db.flush()
        a_msg = BriefMessage(
            topic_id=topic.id,
            person_record_id=ctx.active_record_id,
            user_id=user.id,
            role="assistant",
            content="",
            safety_response=_SELF_HARM_RESPONSE,
        )
        db.add(a_msg)
        await db.commit()
        await db.refresh(u_msg)
        await db.refresh(a_msg)
        return [_msg_readout(u_msg), _msg_readout(a_msg)]

    require_phi_consent(user)

    brief = await _latest_brief(db, topic.id)
    prior = await _thread_for_topic(db, topic.id)

    # Persist the user turn first so it's visible in the thread even if
    # the assistant call fails downstream.
    u_msg = BriefMessage(
        topic_id=topic.id,
        topic_brief_id=brief.id if brief else None,
        person_record_id=ctx.active_record_id,
        user_id=user.id,
        role="user",
        content=body.question,
    )
    db.add(u_msg)
    await db.commit()
    await db.refresh(u_msg)

    # Retrieval: combine the topic's own facts (alias + label_pattern
    # match) with free-text retrieval against the new question. Dedupe
    # by id, cap at 60 to keep the prompt bounded.
    # M02 perimeter: both passes constrained to the active record.
    topic_facts = await facts_for_topic(
        db, topic, limit=200,
        person_record_id=ctx.active_record_id,
    )
    question_facts = await search_facts(
        db, body.question, limit=24,
        user_id=user.id,
        person_record_id=ctx.active_record_id,
    )
    seen: dict[uuid.UUID, ExtractedFact] = {}
    for f in topic_facts + question_facts:
        if f.id not in seen:
            seen[f.id] = f
    combined = list(seen.values())[:60]

    prompt = get_registry().get("dossier_followup")
    user_vars = {
        "topic_name": topic.name,
        "topic_aliases": ", ".join(topic.aliases or []) or "(none)",
        "brief_block": _format_brief_for_prompt(brief),
        "prior_messages_block": _format_messages_for_prompt(prior),
        "facts_block": _format_facts_block(combined),
        "question": body.question,
    }
    result = await call_with_tool(
        db, user, prompt,
        user_vars=user_vars,
        purpose="dossier_followup",
        person_record_id=topic.person_record_id,
        tool_name="emit_followup_answer",
    )
    out = result.tool_input or {}

    # M02 perimeter + ownchart#121: the same checks as chat
    # (llm/conversations.py) and /api/ask. Citations and claim ids must
    # name facts shown this turn; anything else is counted in the audit
    # instead of vanishing, and a claim left without support is flagged
    # `ungrounded` rather than reading as source-backed. A dossier reads
    # one topic, so "not in your imported records" is downgraded.
    filtered_citations, claims, audit_out = _check_followup_citations(
        out, allowed=frozenset(f.id for f in combined),
    )
    if audit_out["stripped_ids_count"] or audit_out["claims_ungrounded"]:
        log.warning(
            "followup_citations_dropped", topic=topic.slug,
            stripped_ids=audit_out["stripped_ids_count"],
            claims_ungrounded=audit_out["claims_ungrounded"],
        )

    a_msg = BriefMessage(
        topic_id=topic.id,
        topic_brief_id=brief.id if brief else None,
        person_record_id=ctx.active_record_id,
        user_id=user.id,
        role="assistant",
        content=(out.get("answer") or "") if not result.error else "",
        citations=[
            *filtered_citations,
            {_CLAIM_CHECK: {
                "claims": claims,
                "audit": audit_out,
                # Set by the model per dossier_followup@2's emergency rule.
                "emergency": out.get("emergency_red_flag") is True,
            }},
        ] if not result.error else [],
        retrieved_fact_count=len(combined),
        model_run_id=result.model_run_id,
        safety_response=out.get("safety_response"),
        error=result.error,
    )
    db.add(a_msg)
    await db.commit()
    await db.refresh(a_msg)

    return [
        _msg_readout(u_msg),
        _msg_readout(a_msg, model=result.model if not result.error else None),
    ]


def _check_followup_citations(
    out: dict[str, Any], *, allowed: frozenset[uuid.UUID],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Check a dossier follow-up reply's citations and claims.

    Returns (citations to store as `{fact_id, note?}`, checked claims,
    citation_audit dict). The stored list is a superset of the claim ids,
    so the flat list and the claims never disagree.
    """
    from ..llm.citations import (
        citation_audit,
        fact_citations_from_claims,
        filter_citations,
        validate_claims,
    )
    raw = out.get("citations") or []
    typed = [
        {**c, "citation_type": "fact", "subject_id": c.get("fact_id")}
        if isinstance(c, dict) else c
        for c in (raw if isinstance(raw, list) else [raw])
    ]
    accepted, flat_audit = filter_citations(
        typed, fact_ids=set(allowed), source_ids=set(),
    )
    flat: list[dict[str, Any]] = []
    for c in accepted:
        entry: dict[str, Any] = {"fact_id": c["subject_id"]}
        note = c.get("note")
        if isinstance(note, str) and note:
            entry["note"] = note[:500]
        flat.append(entry)
    claims, claim_audit = validate_claims(
        out.get("claims"), fact_ids=set(allowed),
        completeness=BRIEF_COMPLETENESS,
    )
    citations = fact_citations_from_claims(flat, claims)
    audit = citation_audit(
        flat_audit, claim_audit, added_from_claims=len(citations) - len(flat),
    )
    return citations, claims, audit
