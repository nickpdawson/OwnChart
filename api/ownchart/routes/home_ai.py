"""Home AI partner endpoint (docs/10).

GET /api/home/ai-partner — the data the AI Partner header needs to
render. Suggested questions are deterministic and shaped by what
the user's record actually contains (we never invent a topic that
isn't on the record).

  {
    "suggested_questions": [{"visible_text", "submitted_text", "scope_hint", "scope"}, ...],
    "recent_conversations": [...up to 5],
    "make_sense_targets": [{"kind", "label", "href", "detail"}, ...],
    "providers": [{"key", "label", "configured"}, ...]
  }

Q-D2 (2026-05-11 PM): each suggested question carries BOTH a short
visible string the UI renders as a chip AND a longer submitted_text
that gets posted to /api/conversations when the user clicks. That
lets the chip read "Help me understand my May 1 surgery and recovery"
while the LLM receives the full evidence-rich prompt that includes
the travel/HRV/anesthesia angles.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..canonical.significance import MAJOR
from ..core.auth_context import AuthContext, get_auth_context, require_role
from ..core.config import get_settings
from ..core.db import get_session
from ..core.demo_session import (
    demo_seeded_or_owned_clause,
    demo_topic_clause_for_sid,
    get_demo_session_id,
)
from ..core.logger import get_logger
from ..core.rate_limit import enforce_demo_ai_budget
from ..llm.providers import available_providers
from ..models.conversation import Conversation
from ..models.episode import Episode
from ..models.extracted_fact import ExtractedFact
from ..models.sensemaking_candidate import SensemakingCandidate
from ..models.source_document import SourceDocument
from ..models.topic import Topic
from ..models.user import User
from ..models.user_assertion import UserAssertion
from ..retrieval.effective import EffectiveFact, effective_facts
from .discover import DiscoverItem, get_discover
from .timeline import WEARABLE_METHODS, _anchor_sources, _first_anchor, _is_bad_label

router = APIRouter()
log = get_logger("ownchart.routes.home_ai")


class SuggestedQuestion(BaseModel):
    visible_text: str
    submitted_text: str
    scope_hint: str
    scope: dict[str, Any] | None = None


class RecentConversation(BaseModel):
    id: str
    title: str | None
    kind: str
    provider: str | None
    model: str | None
    last_message_at: datetime | None


class MakeSenseTarget(BaseModel):
    # source | period | review_queue | dossier | unopened_import |
    # low_confidence_summary
    kind: str
    label: str
    href: str | None
    detail: str | None = None


class RecentEpisode(BaseModel):
    id: str
    title: str
    kind: str
    date_start: datetime | None
    summary: str | None
    # Every kind the same saved event was filed under. More than one
    # entry means two saved rows described one event (ownchart#25); Home
    # shows one card and names both kinds instead of two cards.
    kinds: list[str] = Field(default_factory=list)
    # Ids of the other saved rows folded into this card.
    duplicate_ids: list[str] = Field(default_factory=list)


class HomeInsight(BaseModel):
    body: str
    question: str | None = None
    related_fact_ids: list[str] = Field(default_factory=list)
    generated_at: datetime
    # Model that wrote it (ownchart#121 AI-summary frame). Additive.
    model: str | None = None


class HomeAiPartnerResponse(BaseModel):
    suggested_questions: list[SuggestedQuestion] = Field(default_factory=list)
    recent_conversations: list[RecentConversation] = Field(default_factory=list)
    recent_episodes: list[RecentEpisode] = Field(default_factory=list)
    make_sense_targets: list[MakeSenseTarget] = Field(default_factory=list)
    providers: list[dict[str, Any]] = Field(default_factory=list)
    # Proactive LLM-generated observation, ~2-4 sentences. None when
    # the model declined (sparse record) or generation failed.
    # Generated once per UTC day per user; cached in-process.
    insight: HomeInsight | None = None
    # True when today's insight is not cached yet and the user has AI
    # on. The web Home page renders without it and asks for it with
    # POST /api/home/insight from the browser (ownchart#135).
    insight_pending: bool = False


class HomeInsightResult(BaseModel):
    # None when the record is too sparse or the model declined today.
    insight: HomeInsight | None = None


# Insight cache: (user_id, person_record_id, YYYY-MM-DD, demo_session_id)
# → HomeInsight | None (see _insight_cache_key). None means "we tried
# today and the model declined / failed — don't re-try until tomorrow".
# The person_record_id dimension is load-bearing: caregivers switching
# between Mom's and Dad's records must see different insights. The
# demo_session_id dimension (HIGH-8) keeps demo visitors' insights
# separate on the shared demo account.
# Single-process scope is fine for V1; if the API scales horizontally
# we'd move this to Redis.
_INSIGHT_CACHE: dict[tuple, HomeInsight | None] = {}

# One build per (user, record, day, demo visitor) at a time. The browser
# build (POST /insight) and the background build scheduled by a plain
# GET /ai-partner can overlap; the second waiter finds the cached result
# instead of paying for a second model call.
@dataclass
class _InsightLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


_INSIGHT_LOCKS: dict[tuple[Any, ...], _InsightLock] = {}


def _insight_cache_key(
    user_id: uuid.UUID,
    person_record_id: uuid.UUID,
    day_iso: str,
    demo_session_id: str | None = None,
    revision: str = "",
) -> tuple:
    """Cache key for the daily Home insight.

    ``revision`` is the record's evidence revision (retrieval/effective.py):
    a correction or an import invalidates the cached insight the same day
    instead of waiting for midnight UTC (audit 2026-11-10, retention notes).

    HIGH-8 / MED-13: in demo mode ``user_id`` + ``person_record_id`` are
    the SAME shared demo account for every visitor, so without the
    ``demo_session_id`` dimension visitor A's cached insight (built over
    A's typed conversations/topics) is served to visitor B. Include the
    per-visitor id so each visitor's insight is stored independently.
    Outside demo mode ``demo_session_id`` is None and the key is
    unchanged from the pre-fix (user, record, day) shape.
    """
    return (user_id, person_record_id, day_iso, demo_session_id, revision)


@router.get("/ai-partner", response_model=HomeAiPartnerResponse)
async def get_home_ai_partner(
    background_tasks: BackgroundTasks,
    request: Request,
    cached_only: Annotated[bool, Query(
        description=(
            "Return the cached insight or none, and never schedule a "
            "model call. The web Home page sets it so server rendering "
            "never waits on the model; it builds the insight from the "
            "browser with POST /api/home/insight."
        ),
    )] = False,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> HomeAiPartnerResponse:
    """M02 perimeter (Batch 7): every aggregation below is scoped to
    ctx.active_record_id. Suggested questions, recent conversations,
    recent episodes, make-sense targets, and the cached insight all
    derive from the active record only."""
    user = ctx.user
    out = HomeAiPartnerResponse(providers=available_providers())
    now = datetime.now(UTC)
    # Demo per-visitor isolation (HIGH-8): computed once up front so
    # every visitor-writable reader below (topics, conversations,
    # episodes, insight cache) can gate consistently. Both are inert
    # outside demo mode.
    demo = get_settings().demo_mode
    demo_sid = get_demo_session_id(request) if demo else None

    # ---------------------------------------------------------------
    # Suggested questions — phrasings live in
    # prompts/suggested_questions.v1.yaml so they can be revised
    # without a code deploy. This route only resolves the context
    # (most recent major event + top topic + current date) and asks
    # the loader to render the YAML against it.
    # ---------------------------------------------------------------

    # Section C Phase 1: filter to date_provenance='explicit' so a
    # 2026-imported Condition with only a `recordedDate` cannot become
    # the "most recent major event" banner anchor. encounter_proximate
    # and issued_approximate facts can still surface in dossiers /
    # Chat — they just don't drive the Home banner.
    most_recent_major = (await db.execute(
        select(ExtractedFact)
        .where(ExtractedFact.person_record_id == ctx.active_record_id)
        .where(ExtractedFact.date_start.isnot(None))
        .where(ExtractedFact.date_provenance == "explicit")
        .where(ExtractedFact.significance.in_(
            ("major_event", "major_procedure")
        ))
        .where(ExtractedFact.review_state.notin_(
            ("deferred", "rejected", "source_only")
        ))
        .order_by(ExtractedFact.date_start.desc())
        .limit(1)
    )).scalar_one_or_none()

    major_event_ctx: dict[str, Any] | None = None
    if most_recent_major is not None and most_recent_major.date_start is not None:
        d = most_recent_major.date_start
        days_ago = max(1, (now - d).days)
        when_short = d.strftime("%b %-d") if days_ago < 365 else d.strftime("%b %Y")
        phrase = (
            "about a week ago" if days_ago <= 10
            else "about a month ago" if days_ago <= 45
            else f"{days_ago} days ago"
        )
        label = most_recent_major.display_label or most_recent_major.label
        kind_word = most_recent_major.fact_type.replace("_", " ")
        major_event_ctx = {
            "event_label": label,
            "fact_type": kind_word,
            "fact_id": str(most_recent_major.id),
            "iso_date": d.date().isoformat(),
            "short_date": when_short,
            "phrase": phrase,
        }

    top_topic_stmt = (
        select(Topic)
        .where(Topic.person_record_id == ctx.active_record_id)
        .order_by(Topic.created_at.asc()).limit(1)
    )
    if demo:
        top_topic_stmt = top_topic_stmt.where(
            demo_seeded_or_owned_clause(
                request, table="topics", json_col="scope",
            )
        )
    top_topic = (await db.execute(top_topic_stmt)).scalar_one_or_none()
    topic_ctx: dict[str, Any] | None = None
    if top_topic is not None:
        topic_ctx = {
            "topic_name": top_topic.name,
            "topic_lower": top_topic.name.lower(),
            "topic_slug": top_topic.slug,
        }

    from ..llm.suggested_questions import render_suggested_questions
    rendered = render_suggested_questions(
        has_major_event=major_event_ctx is not None,
        major_event_ctx=major_event_ctx,
        has_top_topic=topic_ctx is not None,
        topic_ctx=topic_ctx,
        now=now,
    )
    out.suggested_questions = [
        SuggestedQuestion(
            visible_text=q["visible_text"],
            submitted_text=q["submitted_text"],
            scope_hint=q["scope_hint"],
            scope=q.get("scope"),
        )
        for q in rendered
    ]

    # ---------------------------------------------------------------
    # Recent conversations
    # ---------------------------------------------------------------
    # Demo isolation (HIGH-8): the shared demo account would otherwise
    # surface every prior visitor's typed Ask threads here. Mirror the
    # conversations-list filter — a visitor with no cookie yet sees none.
    conv_stmt = (
        select(Conversation)
        .where(Conversation.user_id == user.id)
        .where(Conversation.person_record_id == ctx.active_record_id)
        .where(Conversation.archived.is_(False))
        .order_by(Conversation.last_message_at.desc().nullslast(),
                  Conversation.created_at.desc())
        .limit(5)
    )
    if demo:
        if demo_sid:
            conv_stmt = conv_stmt.where(
                text("conversations.scope->>'demo_session_id' = :dsid")
                .bindparams(dsid=demo_sid)
            )
        else:
            # No cookie yet — don't dump the shared list.
            conv_stmt = conv_stmt.where(text("1 = 0"))
    convs = list((await db.execute(conv_stmt)).scalars().all())
    out.recent_conversations = [
        RecentConversation(
            id=str(c.id),
            title=c.title,
            kind=c.kind,
            provider=c.provider,
            model=c.model,
            last_message_at=c.last_message_at,
        )
        for c in convs
    ]

    # ---------------------------------------------------------------
    # Recent canonical Episodes — permanence on Home (2026-05-11 PM)
    # ---------------------------------------------------------------
    ep_stmt = (
        select(Episode)
        .where(Episode.person_record_id == ctx.active_record_id)
        # A merged Event is a soft-deleted duplicate of its target; the
        # Events list already hides it (routes/episodes.py). Home showed
        # both, so one saved event appeared twice (ownchart#25).
        .where(_not_merged_clause(demo))
        .order_by(Episode.date_start.desc().nullslast(), Episode.created_at.desc())
        # Over-fetch so folding same-event rows still leaves six cards.
        .limit(_EPISODE_FETCH)
    )
    if demo:
        # Seeded episodes (created_by imported/llm/heuristic) stay
        # visible to all; a visitor's own saved events are gated by
        # payload->>demo_session_id. Mirrors routes/episodes.py.
        if demo_sid:
            ep_stmt = ep_stmt.where(
                text(
                    "(episodes.created_by != 'user' "
                    "OR episodes.payload->>'demo_session_id' = :dsid)"
                ).bindparams(dsid=demo_sid)
            )
        else:
            ep_stmt = ep_stmt.where(text("episodes.created_by != 'user'"))
    eps = list((await db.execute(ep_stmt)).scalars().all())
    out.recent_episodes = consolidate_episodes(eps)[:_EPISODE_SHOWN]

    # ---------------------------------------------------------------
    # Make Sense targets — Q-D1 expanded set
    # ---------------------------------------------------------------

    # a. Recent sources (last 30 days).
    cutoff_30 = now - timedelta(days=30)
    recent_sources = list((await db.execute(
        select(SourceDocument)
        .where(SourceDocument.person_record_id == ctx.active_record_id)
        .where(SourceDocument.acquired_at >= cutoff_30)
        .order_by(SourceDocument.acquired_at.desc())
        .limit(3)
    )).scalars().all())
    for s in recent_sources:
        label = s.source_label or s.original_filename or "Untitled source"
        out.make_sense_targets.append(MakeSenseTarget(
            kind="source",
            label=f"Make sense of {label}",
            href=f"/sources/{s.id}",
            detail=f"Ingested {s.acquired_at.date().isoformat()}",
        ))

    # b. Review queue (deterministic; always a target).
    out.make_sense_targets.append(MakeSenseTarget(
        kind="review_queue",
        label="Clean up the review queue",
        href="/review",
        detail="Group medication noise; surface decisions that change the story.",
    ))

    # c. Period digest (last 7 days).
    out.make_sense_targets.append(MakeSenseTarget(
        kind="period",
        label="Summarize the last 7 days",
        href="/timeline",
        detail="What landed and what changed in the past week.",
    ))

    # d. Recent dossiers with new evidence (last 14 days).
    # Topics that have at least one recent fact through their normal
    # membership clause. Cheap approximation: topics with the most
    # recent fact-text matches via Topic.created_at + a count subquery
    # would be ideal, but for V1 we just list the two most-recent
    # topics — the topic-membership runtime is downstream of /dossier.
    dossier_stmt = (
        select(Topic)
        .where(Topic.person_record_id == ctx.active_record_id)
        .order_by(Topic.created_at.desc())
        .limit(2)
    )
    if demo:
        # HIGH-8: don't surface another visitor's save-as-topic dossier
        # as a make-sense target. Seeded topics (scope NULL) still show.
        dossier_stmt = dossier_stmt.where(
            demo_seeded_or_owned_clause(
                request, table="topics", json_col="scope",
            )
        )
    dossier_rows = list((await db.execute(dossier_stmt)).scalars().all())
    for t in dossier_rows:
        out.make_sense_targets.append(MakeSenseTarget(
            kind="dossier",
            label=f"Make sense of {t.name}",
            href=f"/dossier/{t.slug}",
            detail="Recent evidence may have changed the story.",
        ))

    # e. Low-confidence source-summary candidates (LLM ran but flagged
    #    inferred/unknown). Surface so the user can revise or rerun.
    low_conf = list((await db.execute(
        select(SensemakingCandidate)
        .where(SensemakingCandidate.user_id == user.id)
        .where(SensemakingCandidate.person_record_id == ctx.active_record_id)
        .where(SensemakingCandidate.candidate_type == "source_summary")
        .where(SensemakingCandidate.disposition == "pending")
        .where(SensemakingCandidate.claim_label.in_(("inferred", "unknown")))
        .order_by(SensemakingCandidate.created_at.desc())
        .limit(2)
    )).scalars().all())
    for c in low_conf:
        sid = (c.source_ids or [None])[0]
        out.make_sense_targets.append(MakeSenseTarget(
            kind="low_confidence_summary",
            label=f"Review weak summary: {c.title or '(untitled)'}",
            href=f"/sources/{sid}" if sid else None,
            detail=f"Marked {c.claim_label}; consider re-running with more evidence.",
        ))

    # f. Unopened imports — sources ingested in the last 30 days that
    #    have NO conversation thread scoped to them. Crude but useful.
    if recent_sources:
        # Count conversations whose scope.source_ids JSON array
        # intersects the recent set. JSON containment is expensive on
        # large tables; for V1 we approximate by listing recent
        # conversations and checking client-side.
        opened_stmt = (
            select(Conversation.scope)
            .where(Conversation.user_id == user.id)
            .where(Conversation.person_record_id == ctx.active_record_id)
            .where(Conversation.created_at >= cutoff_30)
        )
        if demo:
            # Only THIS visitor's conversations decide which sources are
            # "already opened" — otherwise visitor B's opened set would
            # hide A's suggestions and vice versa.
            if demo_sid:
                opened_stmt = opened_stmt.where(
                    text("conversations.scope->>'demo_session_id' = :dsid")
                    .bindparams(dsid=demo_sid)
                )
            else:
                opened_stmt = opened_stmt.where(text("1 = 0"))
        conv_scopes = list((await db.execute(opened_stmt)).scalars().all())
        opened_ids: set[str] = set()
        for sc in conv_scopes:
            if not isinstance(sc, dict):
                continue
            for s in sc.get("source_ids", []) or []:
                opened_ids.add(str(s))
        for s in recent_sources:
            if str(s.id) in opened_ids:
                continue
            label = s.source_label or s.original_filename or "Untitled source"
            out.make_sense_targets.append(MakeSenseTarget(
                kind="unopened_import",
                label=f"Open {label}",
                href=f"/sources/{s.id}",
                detail="Ingested but you haven't asked about it yet.",
            ))

    # -----------------------------------------------------------------
    # Proactive insight (LLM-generated, cached per UTC day per user).
    #
    # NEVER block the home response on the LLM call. The Anthropic
    # call costs 30-60s and the in-process cache is wiped on every
    # API restart (= every deploy), so on a cold cache the entire
    # Home page used to wait for the model. Now:
    #
    #   - Cache hit (insight ready): return it inline. Hot path is
    #     instant.
    #   - Cache miss: schedule the build as a BackgroundTask and
    #     return insight=null. The Home page renders without it;
    #     the user can refresh later to pick it up.
    #
    # `insight=null` is already the documented client contract
    # (HomeInsight | None) — the InsightCard component handles it.
    # -----------------------------------------------------------------
    # M02 perimeter: cache key includes person_record_id so a
    # caregiver switching records gets each record's insight
    # independently. Same user_id viewing two different records
    # must NOT see the same cached body.
    # HIGH-8: also key by the demo visitor id so one visitor's insight
    # never renders for another on the shared demo account.
    cached, pending = await _cached_insight_state(
        db, user, now,
        person_record_id=ctx.active_record_id, demo_session_id=demo_sid,
    )
    out.insight = cached
    out.insight_pending = pending
    if pending and not cached_only:
        # Older clients (iOS) still rely on the GET warming the cache.
        # The hard stop is `authorize_egress` inside call_with_tool (it
        # also checks AI-off and membership at execution time);
        # `pending` is only set for a consenting user so we avoid
        # queueing work that would be refused.
        background_tasks.add_task(
            _background_build_home_insight,
            user_id=user.id,
            person_record_id=ctx.active_record_id,
            day_iso=now.date().isoformat(),
            demo_session_id=demo_sid,
        )

    return out


async def _cached_insight_state(
    db: AsyncSession, user: User, now: datetime,
    *,
    person_record_id: uuid.UUID,
    demo_session_id: str | None,
) -> tuple[HomeInsight | None, bool]:
    """(cached insight, pending) for today. Never calls a model.

    `pending` is True when nothing is cached for today's key and the
    user has AI on, so a build would be allowed. A cached None ("tried
    today, nothing to say") is not pending.
    """
    from ..retrieval.effective import evidence_revision
    key = _insight_cache_key(
        user.id, person_record_id, now.date().isoformat(), demo_session_id,
        revision=await evidence_revision(db, person_record_id),
    )
    if key in _INSIGHT_CACHE:
        return _INSIGHT_CACHE[key], False
    return None, bool(user.phi_consent_granted)


async def _daily_home_insight(
    db: AsyncSession, user: User, now: datetime,
    *,
    person_record_id: uuid.UUID,
    demo_session_id: str | None = None,
    force_refresh: bool = False,
    before_build: Callable[[], Awaitable[None]] | None = None,
) -> HomeInsight | None:
    """Today's insight, built by at most one caller per key at a time.

    The cache is checked again inside the lock: a caller that waited on
    another's build gets that result and `before_build` (the demo AI
    budget charge) never runs for it. `force_refresh` always builds.
    """
    lock_key = (user.id, person_record_id, now.date().isoformat(), demo_session_id)
    entry = _INSIGHT_LOCKS.setdefault(lock_key, _InsightLock())
    entry.users += 1
    try:
        async with entry.lock:
            if not force_refresh:
                cached, pending = await _cached_insight_state(
                    db, user, now,
                    person_record_id=person_record_id,
                    demo_session_id=demo_session_id,
                )
                if not pending:
                    return cached
            if before_build is not None:
                await before_build()
            return await _build_home_insight(
                db, user, now,
                person_record_id=person_record_id,
                force_refresh=force_refresh,
                demo_session_id=demo_session_id,
            )
    finally:
        # Drop the entry once nobody holds or waits on it, so the map
        # does not grow by one key per user per day.
        entry.users -= 1
        if entry.users == 0 and _INSIGHT_LOCKS.get(lock_key) is entry:
            del _INSIGHT_LOCKS[lock_key]


@router.post("/insight", response_model=HomeInsightResult)
async def build_home_insight(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> HomeInsightResult:
    """Today's Home insight, built now if it is not cached (ownchart#135).

    The web Home page calls this from the browser after rendering, so a
    cold model call (15-60 s) no longer holds up server rendering or the
    redirect after sign-in. Uses the daily cache exactly like the
    background build: one billed call per record per day at most, and
    a concurrent background build is awaited instead of repeated. The
    manual "Make sense of what changed" path stays POST /insight/refresh.
    """
    user = ctx.user
    now = datetime.now(UTC)
    demo_sid = (
        get_demo_session_id(request) if get_settings().demo_mode else None
    )
    cached, pending = await _cached_insight_state(
        db, user, now,
        person_record_id=ctx.active_record_id, demo_session_id=demo_sid,
    )
    if not pending:
        return HomeInsightResult(insight=cached)
    # Only a call that reaches the model counts against the shared demo's
    # AI budget, so the charge runs inside the lock after the cache
    # re-check. No-op outside demo mode.
    async def charge() -> None:
        await enforce_demo_ai_budget(request)

    insight = await _daily_home_insight(
        db, user, now,
        person_record_id=ctx.active_record_id, demo_session_id=demo_sid,
        before_build=charge,
    )
    return HomeInsightResult(insight=insight)


async def _background_build_home_insight(
    *,
    user_id: uuid.UUID,
    person_record_id: uuid.UUID,
    day_iso: str,
    demo_session_id: str | None = None,
) -> None:
    """Runs the home_insight prompt out-of-band so the home GET
    returns immediately. Opens its own DB session because the
    request session is closed by the time this fires.

    M02 perimeter (Batch 7): the active record id from the request
    is captured at schedule-time and passed in, so the background
    run can never drift to a different record's insight even if
    the user switches records before the background fires.

    HIGH-8: the demo visitor id is likewise captured at schedule-time
    and threaded through so the background build reads only this
    visitor's conversations/topics and caches under the per-visitor key.
    """
    from ..core.db import SessionLocal
    from ..core.logger import get_logger
    log = get_logger("ownchart.routes.home_ai")
    try:
        async with SessionLocal() as db:
            user = await db.get(User, user_id)
            if user is None:
                return
            # Use today's UTC date — not the request's `now`, since
            # the request and the background fire are separated by
            # at most a few ms but the request's `now` is in scope.
            now = datetime.now(UTC)
            # If the request thought today was day_iso but the
            # background ran past midnight UTC, we still build for
            # today's date — the cache key uses `now.date()`.
            del day_iso  # documentation; kept in signature for log lookup
            await _daily_home_insight(
                db, user, now,
                person_record_id=person_record_id,
                demo_session_id=demo_session_id,
            )
    except Exception as e:  # noqa: BLE001
        log.warning(
            "home_insight_bg_failed",
            user_id=str(user_id), error=f"{type(e).__name__}: {e}",
        )


async def _build_home_insight(
    db: AsyncSession, user: User, now: datetime,
    *,
    person_record_id: uuid.UUID,
    force_refresh: bool = False,
    demo_session_id: str | None = None,
) -> HomeInsight | None:
    """Run the home_insight prompt over recent record state and cache
    the result for the rest of the UTC day. Returns None when the
    cache says we already tried today, when the model declined, or
    when we have no facts to consider.

    `force_refresh=True` (manual "Make sense of what changed" trigger)
    bypasses the cache and adds a hint to the user_template focusing
    the model on what's new since the last refresh.

    M02 perimeter (Batch 7): `person_record_id` is required (keyword-
    only, no default). Every fact/conversation/topic query is scoped
    to the record; the cache key carries the record dimension so two
    records' insights are stored independently for the same user.

    HIGH-8: `demo_session_id` (demo mode only) further partitions the
    cache key AND filters the visitor-writable context (conversation
    titles, active dossiers, topics) so a visitor's insight never mixes
    in another visitor's typed content on the shared demo account.
    """
    demo = get_settings().demo_mode
    from ..retrieval.effective import evidence_revision
    key = _insight_cache_key(
        user.id, person_record_id, now.date().isoformat(),
        demo_session_id if demo else None,
        revision=await evidence_revision(db, person_record_id),
    )
    if not force_refresh and key in _INSIGHT_CACHE:
        return _INSIGHT_CACHE[key]

    cutoff_90 = now - timedelta(days=90)
    cutoff_30 = now - timedelta(days=30)

    recent_major = list((await db.execute(
        select(ExtractedFact)
        .where(ExtractedFact.person_record_id == person_record_id)
        .where(ExtractedFact.date_start.isnot(None))
        .where(ExtractedFact.date_start >= cutoff_90)
        .where(ExtractedFact.review_state.in_(("confirmed", "corrected", "pattern_managed")))
        .where(ExtractedFact.significance.in_((
            "major_event", "major_procedure", "major_diagnosis", "major_medication",
        )))
        .order_by(ExtractedFact.date_start.desc())
        .limit(20)
    )).scalars().all())

    recent_all = list((await db.execute(
        select(ExtractedFact)
        .where(ExtractedFact.person_record_id == person_record_id)
        .where(ExtractedFact.date_start.isnot(None))
        .where(ExtractedFact.date_start >= cutoff_30)
        .where(ExtractedFact.review_state.in_(("confirmed", "corrected", "pattern_managed")))
        .order_by(ExtractedFact.date_start.desc())
        .limit(40)
    )).scalars().all())

    # HIGH-8: in demo mode filter the visitor-writable context to THIS
    # visitor. Seeded Topics (scope NULL) stay visible; a visitor's own
    # save-as-topic dossiers and typed conversations are per-visitor.
    topics_stmt = (
        select(Topic)
        .where(Topic.person_record_id == person_record_id)
        .order_by(Topic.created_at.asc())
    )
    convo_titles_stmt = (
        select(Conversation.title)
        .where(Conversation.user_id == user.id)
        .where(Conversation.person_record_id == person_record_id)
        .where(Conversation.archived.is_(False))
        .where(Conversation.title.isnot(None))
        .where(Conversation.created_at >= cutoff_30)
        .order_by(Conversation.created_at.desc())
        .limit(10)
    )
    if demo:
        topics_stmt = topics_stmt.where(
            demo_topic_clause_for_sid(demo_session_id)
        )
        if demo_session_id:
            convo_titles_stmt = convo_titles_stmt.where(
                text("conversations.scope->>'demo_session_id' = :dsid")
                .bindparams(dsid=demo_session_id)
            )
        else:
            convo_titles_stmt = convo_titles_stmt.where(text("1 = 0"))

    topics_list = list((await db.execute(topics_stmt)).scalars().all())

    recent_convo_titles = list((await db.execute(
        convo_titles_stmt
    )).scalars().all())

    # If the record is too sparse to observe anything, don't even
    # spend the LLM call. Marker None in cache so we don't re-check
    # until tomorrow (skipped on force_refresh).
    if len(recent_all) < 5 and len(recent_major) == 0:
        if not force_refresh:
            _INSIGHT_CACHE[key] = None
        return None

    # Recent EHR/HK syncs (last 7d) — what's freshly arriving so the
    # model can lean into "since your Bridger sync this morning, …"
    # framing when relevant.
    cutoff_7 = now - timedelta(days=7)
    from ..models.provider_connection import ProviderConnection
    from ..models.provider_connector import ProviderConnector
    recent_syncs = list((await db.execute(
        select(ProviderConnection, ProviderConnector.name, ProviderConnector.ehr_vendor)
        .join(ProviderConnector,
              ProviderConnector.id == ProviderConnection.connector_id)
        .where(ProviderConnection.user_id == user.id)
        # A caregiver's own EHR sync is not news about the record they
        # are looking at.
        .where(ProviderConnection.person_record_id == person_record_id)
        .where(ProviderConnection.last_synced_at.isnot(None))
        .where(ProviderConnection.last_synced_at >= cutoff_7)
        .order_by(ProviderConnection.last_synced_at.desc())
    )).all())

    # Active dossiers: topics with conversations in last 30d.
    # Conversation.scope is JSONB → dict in Python, which isn't
    # hashable, so we extract slugs into a plain set first instead of
    # set-ing the dicts directly (caught Nick's golden-path walk
    # 2026-05-13).
    scope_rows = list((await db.execute(
        select(Conversation.scope)
        .where(Conversation.user_id == user.id)
        .where(Conversation.person_record_id == person_record_id)
        .where(Conversation.archived.is_(False))
        .where(Conversation.last_message_at >= cutoff_30)
    )).scalars().all())
    active_slugs: set[str] = set()
    for sc in scope_rows:
        if isinstance(sc, dict):
            slug = sc.get("topic_slug")
            if isinstance(slug, str):
                active_slugs.add(slug)
    active_topics = [t for t in topics_list if t.slug in active_slugs]

    # Patient corrections govern what the model sees (audit item 5).
    from ..retrieval.effective import effective_by_id, effective_facts
    effective = effective_by_id(await effective_facts(
        db, recent_major + recent_all, person_record_id=person_record_id,
    ))

    def _fmt_fact(f: ExtractedFact) -> str:
        ef = effective.get(f.id)
        start = ef.date_start if ef is not None else f.date_start
        d = start.date().isoformat() if start else "?"
        sig = f.significance or "background"
        label = ef.display_label if ef is not None else (f.display_label or f.label)
        line = f"  - {d} | id={f.id} | {sig} | {f.fact_type} | {label[:120]}"
        if ef is not None and ef.corrected:
            line += " | corrected by the patient"
        return line

    def _fmt_sync(row) -> str:
        conn, name, vendor = row
        when = conn.last_synced_at.date().isoformat() if conn.last_synced_at else "?"
        counts = conn.cached_resource_counts or {}
        top_counts = ", ".join(f"{k}={v}" for k, v in sorted(
            counts.items(), key=lambda kv: -kv[1])[:5]) if counts else "no counts"
        return f"  - {when} | {name} ({vendor or 'unknown'}): {top_counts}"

    # Per-stream date ranges and last syncs (ownchart#25). The prompt must
    # name one of these whenever it says anything about freshness or gaps.
    streams = await load_stream_freshness(db, person_record_id)

    user_vars = {
        "today": now.date().isoformat(),
        "stream_freshness": format_freshness_lines(streams),
        "trigger_mode": "manual refresh" if force_refresh else "daily auto",
        "trigger_hint": (
            "The patient just clicked 'Make sense of what changed' — focus "
            "especially on what's new since they last looked at their record."
            if force_refresh else
            "Daily auto-render — observe whatever stands out about the "
            "current state."
        ),
        "recent_syncs": "\n".join(_fmt_sync(r) for r in recent_syncs)
            or "  (no syncs in the last 7 days)",
        "recent_major_facts": "\n".join(_fmt_fact(f) for f in recent_major)
            or "  (none)",
        "recent_all_facts": "\n".join(_fmt_fact(f) for f in recent_all[:20])
            or "  (none)",
        "active_dossiers": "\n".join(f"  - {t.name}" for t in active_topics)
            or "  (none with recent activity)",
        "topics": "\n".join(f"  - {t.name}" for t in topics_list)
            or "  (none yet)",
        "recent_conversation_titles": "\n".join(
            f"  - {t}" for t in recent_convo_titles
        ) or "  (none)",
    }

    from ..llm import call_with_tool, get_registry
    prompt = get_registry().get("home_insight")
    result = await call_with_tool(
        db, user, prompt,
        user_vars=user_vars,
        purpose="home_insight",
        person_record_id=person_record_id,
        tool_name="emit_home_insight",
    )
    if result.error and not result.tool_input:
        _INSIGHT_CACHE[key] = None
        return None
    out = result.tool_input or {}
    if out.get("refuse") or not out.get("body"):
        _INSIGHT_CACHE[key] = None
        return None
    body = str(out.get("body", "")).strip()
    # Only stream names count: a dossier name does not say which stream
    # stopped. A sentence about a dossier with no new facts has no data
    # word and is not checked.
    if unsourced_freshness_claim(body, stream_aliases(streams)):
        # A gap in one stream said as if it were the whole record. Show
        # nothing rather than a claim the patient cannot trace.
        log.warning("home_insight_unsourced_freshness_dropped")
        _INSIGHT_CACHE[key] = None
        return None

    # Only ids the model was actually shown (audit item 7): the prompt
    # listed recent_major + recent_all[:20], nothing else.
    from ..llm.citations import filter_fact_ids
    shown_ids = {f.id for f in recent_major} | {f.id for f in recent_all[:20]}
    related, dropped = filter_fact_ids(out.get("related_fact_ids") or [], shown_ids)
    if dropped:
        log.warning("home_insight_related_ids_dropped", dropped=dropped)
    insight = HomeInsight(
        body=body,
        question=(str(out["question"]).strip() if out.get("question") else None),
        related_fact_ids=related,
        generated_at=now,
        model=result.model,
    )
    _INSIGHT_CACHE[key] = insight
    return insight


@router.post("/insight/refresh", response_model=HomeInsight)
async def refresh_home_insight(
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> HomeInsight:
    """Manual "Make sense of what changed" trigger. Bypasses the
    daily cache, runs the prompt with a force_refresh hint focused
    on recent change rather than generic observation, returns the
    fresh insight.

    Returns 422 if the record is too sparse for the model to observe
    anything (rather than the daily auto-render's silent skip).

    M02 perimeter (Batch 7): caregiver+ since this regenerates an
    LLM-shaped surface that influences how the user sees the record.
    Scoped to the active record's facts only.
    """
    user = ctx.user
    # G-1: the "Make sense of what changed" refresh bypasses the daily
    # cache and forces a billed LLM call — bound it on the shared public
    # demo (per visitor session + per IP / day). No-op outside demo mode.
    await enforce_demo_ai_budget(request)
    now = datetime.now(UTC)
    demo_sid = (
        get_demo_session_id(request) if get_settings().demo_mode else None
    )
    # Same lock as the daily build, so a refresh and a background build
    # for the same record never write the cache over each other.
    insight = await _daily_home_insight(
        db, user, now,
        person_record_id=ctx.active_record_id,
        force_refresh=True,
        demo_session_id=demo_sid,
    )
    if insight is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Not enough recent activity to observe a meaningful change. "
                "Add more sources or wait for sync activity."
            ),
        )
    return insight


# ---------------------------------------------------------------------------
# Home events, data freshness and worth-noticing (ownchart#25)
#
# The 10 November browser audit found Home showing one event several
# times: one surgery imported from three sources became three "connected
# event" cards with different counts, a future procedure filled five
# "newly assembled" rows, and a merged saved event appeared twice. It
# also found the headline naming an older encounter (notable-events ranks
# by significance, not date) or a seasonal flu shot as the "most recent
# major procedure", and an insight calling the whole record quiet because
# one wearable stream had stopped. Everything below exists to keep one
# event on one card, keep each source's version inside that card, and
# make every freshness statement name its stream.
# ---------------------------------------------------------------------------

_EPISODE_FETCH = 18
_EPISODE_SHOWN = 6

# Raw rows scanned for Home events. Duplicates collapse, so this needs
# headroom over the number of cards shown.
_EVENT_SCAN = 300
_UPCOMING_SHOWN = 3
_NOTICING_SHOWN = 3

_HIDDEN_STATES = ("deferred", "rejected", "source_only")

# Home lists only events whose date is an occurrence date the source gave
# or one the patient set. Visit-proximate, issue-date and import-date
# facts stay off Home (Section C; models/extracted_fact.py) and remain on
# the Timeline, where their date provenance is shown.
_HOME_DATE_PROVENANCE = ("explicit", "user_canonical")

DateStatus = Literal["scheduled", "occurred", "patient_set", "approximate", "uncertain"]

# Lower = stronger evidence that the date is when the event happened.
_STATUS_RANK: dict[str, int] = {
    "patient_set": 0,
    "occurred": 1,
    "approximate": 2,
    "uncertain": 3,
}

# Tie-break for the row that leads a merged Home card, applied after
# corrections, date status and arrival time. A visit is supporting
# evidence for the clinical event, so encounter and appointment rows rank
# below every clinical type, and relationship facts below those. Types
# not listed sit between the clinical types and visits. Values follow the
# fact_type list in models/extracted_fact.py plus the photo-vision prompt.
_FACT_TYPE_RANK: dict[str, int] = {
    "procedure": 0,
    "condition": 1,
    "finding": 2,
    "imaging_study": 3,
    "lab_result": 3,
    "observation": 3,
    "medication": 4,
    "immunization": 5,
    "vaccination": 5,
    "allergy": 6,
    "symptom": 7,
    "encounter": 20,
    "appointment": 21,
    "provider_relationship": 30,
    "inferred_relationship": 30,
}
_FACT_TYPE_RANK_OTHER = 10

# Seasonal and routine shots. They stay in the event list but never
# headline Home unless the patient marked one as significant themselves.
_ROUTINE_VACCINE_RE = re.compile(
    r"\b(vaccin\w*|immuni[sz]\w*|flu shot|booster|tdap|shingrix)\b",
    re.IGNORECASE,
)

_WEARABLE_NAMES: dict[str, str] = {
    "native_healthkit": "Apple Health (iPhone app)",
    "health_auto_export": "Health Auto Export",
}

# Source types that arrive through a stream already listed on its own
# (wearables, EHR connectors). Everything else is a file the patient added.
_STREAMED_SOURCE_TYPES = ("auto_export", "native_healthkit", "fhir_bundle", "fhir")


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _norm_text(value: str) -> str:
    """Case- and punctuation-insensitive form used as an identity key."""
    return " ".join(re.sub(r"[^0-9a-z]+", " ", value.lower()).split())


def _day_key(dt: datetime | None) -> str:
    return _utc(dt).date().isoformat() if dt is not None else "undated"


def _not_merged_clause(demo: bool) -> Any:
    """Hide merged Events, as the Events list does.

    On the shared demo account a visitor can merge a seeded Event (the
    merge route checks only the shared user id), which would hide it from
    every visitor's Home. In demo mode seeded Events therefore stay
    visible whatever their merge state; only a visitor's own saved rows
    are hidden when merged.
    """
    if demo:
        return (Episode.merged_into_id.is_(None)) | (Episode.created_by != "user")
    return Episode.merged_into_id.is_(None)


class _Groups:
    """Groups items that share any identity key (union-find).

    One item can carry several keys (a primary-fact id, a title+day, a
    clinical code+day). An item matching two existing groups joins them.
    Groups come out in the order their first member was added, and
    members keep insertion order, so callers keep their own sort.
    """

    def __init__(self) -> None:
        self._items: list[Any] = []
        self._parent: list[int] = []
        self._owner: dict[str, int] = {}

    def _find(self, i: int) -> int:
        while self._parent[i] != i:
            self._parent[i] = self._parent[self._parent[i]]
            i = self._parent[i]
        return i

    def add(self, item: Any, keys: Iterable[str]) -> None:
        i = len(self._items)
        self._items.append(item)
        self._parent.append(i)
        for k in keys:
            if k in self._owner:
                a, b = self._find(self._owner[k]), self._find(i)
                if a != b:
                    lo, hi = min(a, b), max(a, b)
                    self._parent[hi] = lo
            else:
                self._owner[k] = i

    @property
    def members(self) -> list[list[Any]]:
        out: dict[int, list[Any]] = {}
        for i, item in enumerate(self._items):
            out.setdefault(self._find(i), []).append(item)
        return [out[r] for r in sorted(out)]


def consolidate_episodes(eps: Sequence[Episode]) -> list[RecentEpisode]:
    """One card per saved event.

    Two rows are the same event when they share a primary fact, or when
    their titles match (ignoring case and punctuation) on the same day.
    The card links to the patient's own saved row when there is one and
    lists every kind the rows were filed under.
    """
    groups = _Groups()
    for e in eps:
        title = e.display_title or e.title
        keys = [f"title:{_norm_text(title)}|{_day_key(e.date_start)}"]
        if e.primary_fact_id is not None:
            keys.insert(0, f"fact:{e.primary_fact_id}")
        groups.add(e, keys)

    out: list[RecentEpisode] = []
    for members in groups.members:
        lead = next((m for m in members if m.created_by == "user"), members[0])
        kinds: list[str] = []
        for m in [lead, *members]:
            if m.kind not in kinds:
                kinds.append(m.kind)
        out.append(RecentEpisode(
            id=str(lead.id),
            title=lead.display_title or lead.title,
            kind=lead.kind,
            date_start=lead.date_start,
            summary=lead.summary,
            kinds=kinds,
            duplicate_ids=[str(m.id) for m in members if m is not lead],
        ))
    return out


@dataclass(frozen=True)
class EventRow:
    """One extracted fact, already carrying the patient's corrections."""

    fact_id: uuid.UUID
    label: str
    fact_type: str
    date_start: datetime
    date_provenance: str | None
    date_corrected: bool
    label_corrected: bool
    added_at: datetime | None
    equivalence_key: str | None
    source_id: uuid.UUID | None
    source_label: str | None
    patient_marked: bool
    # Clinical codes ("snomed:80146002") from the source, if any.
    codes: tuple[str, ...] = ()


# Code systems that name a clinical concept. Local or "other" codes are
# left out: two systems can reuse the same local number for different
# things.
_IDENTITY_CODE_SYSTEMS = ("snomed", "icd10", "icd9", "cpt")

# SNOMED codes CCDA attaches to every entry of a section: the section's
# generic "Problem"/"Finding"/"Diagnosis" code and status codes such as
# "Active" or "Resolved". They say nothing about which event an entry is.
_GENERIC_CODES = frozenset({
    "snomed:55607006",   # Problem
    "snomed:64572001",   # Disease
    "snomed:282291009",  # Diagnosis interpretation
    "snomed:404684003",  # Clinical finding
    "snomed:55561003",   # Active
    "snomed:73425007",   # Inactive
    "snomed:413322009",  # Resolved
    "snomed:246455001",  # Recurrence
    # Laterality and severity qualifiers CCDA nests inside an entry.
    "snomed:24028007",   # Right
    "snomed:7771000",    # Left
    "snomed:51440002",   # Bilateral
    "snomed:24484000",   # Severe
    "snomed:6736007",    # Moderate
    "snomed:255604002",  # Mild
})


def event_codes(coded: dict[str, Any] | None) -> tuple[str, ...]:
    """Clinical codes from a fact's coded_concepts, as "system:code"."""
    out: list[str] = []
    for system in _IDENTITY_CODE_SYSTEMS:
        for entry in (coded or {}).get(system) or []:
            code = entry.get("code") if isinstance(entry, dict) else entry
            if isinstance(code, str) and code.strip():
                key = f"{system}:{code.strip()}"
                if key not in _GENERIC_CODES:
                    out.append(key)
    return tuple(out)


def _ambiguous_codes(rows: Sequence[EventRow]) -> set[tuple[str, str]]:
    """(code, day) pairs one source used for differently worded facts.

    Within one source, two entries that share a code but not a wording
    are two things (a section-wide code the stoplist does not know). Such
    a code cannot identify an event. Across sources, the same code with
    different wording is the case the code key exists for.
    """
    labels: dict[tuple[str, str, uuid.UUID | None], set[str]] = {}
    for r in rows:
        day = _day_key(r.date_start)
        for c in r.codes:
            labels.setdefault((c, day, r.source_id), set()).add(_norm_text(r.label))
    return {(c, day) for (c, day, _), names in labels.items() if len(names) > 1}


class HomeEventSource(BaseModel):
    source_id: str | None
    source_label: str | None
    record_count: int


class HomeEvent(BaseModel):
    key: str
    # The fact the card opens; the others are listed in fact_ids.
    fact_id: str
    fact_ids: list[str]
    label: str
    # Other wordings the sources used for the same event.
    other_labels: list[str] = Field(default_factory=list)
    fact_types: list[str]
    date_start: datetime
    date_status: DateStatus
    # When OwnChart first received any record of this event.
    added_at: datetime | None
    sources: list[HomeEventSource]
    routine_vaccination: bool = False
    patient_marked: bool = False


class StreamFreshness(BaseModel):
    """Where one stream of data stands. Every freshness statement on Home
    is built from these rows, so it names the stream it is about."""

    kind: Literal["wearable", "connector", "uploads"]
    name: str
    # Earliest and newest dates the stream's items describe.
    first_date: datetime | None = None
    last_date: datetime | None = None
    item_count: int = 0
    # Newest item OwnChart received from the stream.
    last_received_at: datetime | None = None
    # EHR connectors only: last sync that finished, and the current status.
    last_successful_sync_at: datetime | None = None
    status: str | None = None


class HomeNoticing(DiscoverItem):
    # Discover items folded into this one because they describe the same
    # event from different sources.
    folded_ids: list[str] = Field(default_factory=list)


class HomeEventsResponse(BaseModel):
    headline: HomeEvent | None = None
    recent: list[HomeEvent] = Field(default_factory=list)
    upcoming: list[HomeEvent] = Field(default_factory=list)
    freshness: list[StreamFreshness] = Field(default_factory=list)
    worth_noticing: list[HomeNoticing] = Field(default_factory=list)


def row_date_status(row: EventRow, now: datetime) -> DateStatus:
    if _utc(row.date_start) > _utc(now):
        return "scheduled"
    if row.date_corrected or row.date_provenance == "user_canonical":
        return "patient_set"
    if row.date_provenance == "explicit":
        return "occurred"
    if row.date_provenance in ("encounter_proximate", "issued_approximate"):
        return "approximate"
    return "uncertain"


def is_routine_vaccination(fact_types: Iterable[str], labels: Iterable[str]) -> bool:
    if any(t == "immunization" for t in fact_types):
        return True
    return any(_ROUTINE_VACCINE_RE.search(label) for label in labels)


def consolidate_events(rows: Sequence[EventRow], now: datetime) -> list[HomeEvent]:
    """Collapse rows that describe the same event into one HomeEvent.

    Identity: on the same UTC day, the same wording (ignoring case and
    punctuation) or the same SNOMED/ICD/CPT code; or a shared
    cross-source equivalence key. So "Total knee arthroplasty" from one
    source and "Knee replacement, right" from another merge when both
    carry the same code. Fact type is not
    part of the key: an EHR can file one surgery as both a procedure and
    an encounter. Each source's count and wording stay inside the event.
    Output is newest first.
    """
    groups = _Groups()
    ambiguous = _ambiguous_codes(rows)
    # fact_id breaks same-instant ties so group order does not follow the
    # database's row order.
    for r in sorted(rows, key=lambda r: (_utc(r.date_start), str(r.fact_id)),
                    reverse=True):
        day = _day_key(r.date_start)
        keys = [f"label:{_norm_text(r.label)}|{day}"]
        keys.extend(f"code:{c}|{day}" for c in r.codes if (c, day) not in ambiguous)
        if r.equivalence_key:
            keys.insert(0, f"eq:{r.equivalence_key}")
        groups.add(r, keys)

    out: list[HomeEvent] = []
    for members in groups.members:
        ranked = sorted(
            members,
            key=lambda r: (
                not r.label_corrected,
                _STATUS_RANK.get(row_date_status(r, now), 9),
                _utc(r.added_at) if r.added_at else datetime.max.replace(tzinfo=UTC),
                _FACT_TYPE_RANK.get(r.fact_type, _FACT_TYPE_RANK_OTHER),
                r.fact_type,
                str(r.fact_id),
            ),
        )
        lead = ranked[0]
        status = row_date_status(lead, now)

        other_labels: list[str] = []
        seen = {_norm_text(lead.label)}
        for r in ranked[1:]:
            n = _norm_text(r.label)
            if n not in seen:
                seen.add(n)
                other_labels.append(r.label)

        fact_types: list[str] = []
        for r in ranked:
            if r.fact_type not in fact_types:
                fact_types.append(r.fact_type)

        counts: dict[uuid.UUID | None, int] = {}
        names: dict[uuid.UUID | None, str | None] = {}
        for r in members:
            counts[r.source_id] = counts.get(r.source_id, 0) + 1
            names.setdefault(r.source_id, r.source_label)
        sources = sorted(
            (
                HomeEventSource(
                    source_id=str(sid) if sid else None,
                    source_label=names[sid],
                    record_count=n,
                )
                for sid, n in counts.items()
            ),
            key=lambda s: (
                -s.record_count, s.source_label or "￿", s.source_id or "",
            ),
        )

        added = [_utc(r.added_at) for r in members if r.added_at is not None]
        out.append(HomeEvent(
            key=f"{_norm_text(lead.label)}|{_day_key(lead.date_start)}",
            fact_id=str(lead.fact_id),
            fact_ids=[str(r.fact_id) for r in ranked],
            label=lead.label,
            other_labels=other_labels,
            fact_types=fact_types,
            date_start=lead.date_start,
            date_status=status,
            added_at=min(added) if added else None,
            sources=sources,
            routine_vaccination=is_routine_vaccination(
                fact_types, [r.label for r in members],
            ),
            patient_marked=any(r.patient_marked for r in members),
        ))
    return out


def pick_headline(recent: Sequence[HomeEvent]) -> HomeEvent | None:
    """Newest past event with a trustworthy date.

    Approximate or uncertain dates never lead Home (Section C: the banner
    is explicit-date only). A routine vaccination leads only when the
    patient marked it significant.
    """
    for e in recent:
        if e.date_status not in ("occurred", "patient_set"):
            continue
        if e.routine_vaccination and not e.patient_marked:
            continue
        return e
    return None


def split_events(
    events: Sequence[HomeEvent], *, limit: int,
) -> tuple[list[HomeEvent], list[HomeEvent]]:
    """(past newest first, scheduled soonest first)."""
    recent = [e for e in events if e.date_status != "scheduled"]
    upcoming = sorted(
        (e for e in events if e.date_status == "scheduled"),
        key=lambda e: _utc(e.date_start),
    )
    return recent[:limit], upcoming[:_UPCOMING_SHOWN]


def _connected_source_id(item_id: str) -> str | None:
    # Discover ids are content-derived: connected_episode:{date}:{source_id}
    parts = item_id.split(":", 2)
    return parts[2] if len(parts) == 3 and parts[2] != "None" else None


def fold_connected_events(
    items: Sequence[DiscoverItem], source_names: dict[str, str],
) -> list[HomeNoticing]:
    """Merge Discover's connected-event cards that share a day.

    Discover builds one connected event per (day, source), so a surgery
    that three sources documented became three cards with three counts.
    The first card for a day (Discover's strongest) stays and names every
    source; the rest fold into it. Other item types pass through.
    """
    out: list[HomeNoticing] = []
    by_day: dict[str, HomeNoticing] = {}
    day_sources: dict[str, list[str]] = {}
    for item in items:
        if item.type != "connected_episode" or item.evidence_window is None:
            out.append(HomeNoticing(**item.model_dump()))
            continue
        day = _utc(item.evidence_window.start).date().isoformat()
        sid = _connected_source_id(item.id)
        name = source_names.get(sid or "", "an unnamed source")
        if day in by_day:
            by_day[day].folded_ids.append(item.id)
            if name not in day_sources[day]:
                day_sources[day].append(name)
            continue
        kept = HomeNoticing(**item.model_dump())
        by_day[day] = kept
        day_sources[day] = [name]
        out.append(kept)

    for day, kept in by_day.items():
        names = day_sources[day]
        if len(names) < 2:
            continue
        kept.why_surfaced = (
            f"{len(names)} sources recorded parts of this event on {day}: "
            f"{', '.join(names)}. Each source records different parts, so "
            "their counts differ. Open the event to compare them."
        )
    return out


# A freshness check reads one sentence at a time. A sentence makes a data
# freshness claim when it has freshness wording AND a word about data
# arriving. "You stopped taking metformin" or "a gap between your two
# colonoscopies" are about the patient's life, not about a data stream.
_FRESHNESS_WORDS_RE = re.compile(
    r"\b(quiet|silent|stale|stopped|paused|gaps?|lapsed?|no new|nothing new|"
    r"nothing (has )?(come|came) in|hasn'?t (been )?(updated|synced|changed|arrived)|"
    r"haven'?t (been )?(updated|synced|logged|recorded|arrived)|"
    r"since (your |the )?last sync)\b",
    re.IGNORECASE,
)
# Words about data arriving. "Record", "reading" and "chart" are left out
# on purpose: "Your record shows silent reflux" is about the patient.
_DATA_WORDS_RE = re.compile(
    r"\b(data|uploads?|sync\w*|imports?\w*|entries|logged|arriv\w*|come in|came in|"
    r"shown up|showed up)\b",
    re.IGNORECASE,
)
# Phrases that are a stream claim on their own: "no new readings",
# "records stopped arriving".
_STREAM_CLAIM_RE = re.compile(
    r"\b(no new|nothing new|no more)\s+(\w+\s+){0,2}(readings?|records?|data|entries|uploads?)\b"
    r"|\b(readings?|records?|data|entries|uploads?)\s+(have |has )?"
    r"(stopped|paused|ceased)\s+(arriving|syncing|coming)\b",
    re.IGNORECASE,
)
# A claim about the whole record rather than one stream. The freshness
# word has to be what the record IS, not a word later in the sentence.
_RECORD_WIDE_RE = re.compile(
    r"\b(your|the)( \w+){0,2} (records?|chart|data|file)('s| has| have| is| are)?"
    r"( been| gone| gotten| grown| fallen)? (quiet|silent|stale|dormant)\b"
    r"|\bacross (your|the) (whole |entire )?(record|chart|data)\b"
    r"|\b(things|everything)('s| has| have)? (been |gone |gotten |grown )?(quiet|silent|dormant)\b",
    re.IGNORECASE,
)
_SENTENCE_RE = re.compile(r"(?<=[.!?…])\s+")


def unsourced_freshness_claim(body: str, scope_names: Iterable[str]) -> bool:
    """True when an insight speaks for the whole record about freshness,
    or makes a data-freshness claim in a sentence that does not name the
    stream it is about. Such an insight is dropped."""
    names = [n.lower() for n in scope_names if n]
    for sentence in _SENTENCE_RE.split(body):
        if _RECORD_WIDE_RE.search(sentence):
            return True
        claim = _STREAM_CLAIM_RE.search(sentence) or (
            _FRESHNESS_WORDS_RE.search(sentence) and _DATA_WORDS_RE.search(sentence)
        )
        if not claim:
            continue
        lowered = sentence.lower()
        if not any(n in lowered for n in names):
            return True
    return False


def stream_aliases(streams: Sequence[StreamFreshness]) -> list[str]:
    """Words that count as naming a stream in generated text."""
    names: list[str] = []
    for s in streams:
        names.append(s.name)
        if s.kind == "wearable":
            names.extend(("Apple Health", "HealthKit", "Auto Export"))
    return names


def format_freshness_lines(streams: Sequence[StreamFreshness]) -> str:
    def d(dt: datetime | None) -> str:
        return _utc(dt).date().isoformat() if dt else "?"

    lines: list[str] = []
    for s in streams:
        parts = [f"  - {s.name} ({s.kind})"]
        if s.first_date or s.last_date:
            parts.append(f"items dated {d(s.first_date)} to {d(s.last_date)}")
        parts.append(f"{s.item_count} items")
        if s.kind == "connector":
            parts.append(f"last successful sync {d(s.last_successful_sync_at)}")
            if s.status and s.status != "connected":
                parts.append(f"status {s.status}")
        else:
            parts.append(f"last received {d(s.last_received_at)}")
        lines.append(" | ".join(parts))
    return "\n".join(lines) or "  (no streams yet)"


async def load_stream_freshness(
    db: AsyncSession, person_record_id: uuid.UUID,
) -> list[StreamFreshness]:
    """Per-stream date range and last sync for the record. Read-only
    aggregates; every query is scoped to the record."""
    from ..models.provider_connection import ProviderConnection
    from ..models.provider_connector import ProviderConnector
    from .timeline import _source_event_date_expr

    out: list[StreamFreshness] = []

    wear = (await db.execute(
        select(
            ExtractedFact.extraction_method,
            func.min(ExtractedFact.date_start),
            func.max(ExtractedFact.date_start),
            func.count(),
            func.max(ExtractedFact.created_at),
        )
        .where(ExtractedFact.person_record_id == person_record_id)
        .where(ExtractedFact.extraction_method.in_(WEARABLE_METHODS))
        .where(ExtractedFact.review_state != "rejected")
        .group_by(ExtractedFact.extraction_method)
    )).all()
    for method, first, last, n, received in wear:
        out.append(StreamFreshness(
            kind="wearable",
            name=_WEARABLE_NAMES.get(method, method),
            first_date=first, last_date=last, item_count=int(n or 0),
            last_received_at=received,
        ))

    conns = (await db.execute(
        select(ProviderConnection, ProviderConnector.name)
        .join(ProviderConnector, ProviderConnector.id == ProviderConnection.connector_id)
        .where(ProviderConnection.person_record_id == person_record_id)
        .order_by(ProviderConnector.name)
    )).all()
    for conn, name in conns:
        counts = conn.cached_resource_counts or {}
        out.append(StreamFreshness(
            kind="connector",
            name=name,
            item_count=sum(v for v in counts.values() if isinstance(v, int)),
            last_successful_sync_at=conn.last_synced_at,
            status=conn.status,
        ))

    when = _source_event_date_expr()
    first_u, last_u, n_u, received_u = (await db.execute(
        select(
            func.min(when), func.max(when), func.count(),
            func.max(SourceDocument.acquired_at),
        )
        .where(SourceDocument.person_record_id == person_record_id)
        .where(SourceDocument.source_type.notin_(_STREAMED_SOURCE_TYPES))
        # Attachments a connector pulled from an EHR are children of the
        # bundle; they belong to that connector, not to the patient.
        .where(SourceDocument.parent_source_document_id.is_(None))
    )).one()
    if n_u:
        out.append(StreamFreshness(
            kind="uploads",
            name="Files you added",
            first_date=first_u, last_date=last_u, item_count=int(n_u),
            last_received_at=received_u,
        ))
    return out


async def load_event_rows(
    db: AsyncSession, person_record_id: uuid.UUID,
) -> list[EventRow]:
    """Significant dated clinical facts for the record, with the patient's
    corrections applied and rejected facts removed."""
    base = (
        select(ExtractedFact)
        .where(ExtractedFact.person_record_id == person_record_id)
        .where(ExtractedFact.significance.in_(MAJOR))
        .where(ExtractedFact.review_state.notin_(_HIDDEN_STATES))
        .where(ExtractedFact.extraction_method.notin_(WEARABLE_METHODS))
    )
    newest = (await db.execute(
        base.where(ExtractedFact.date_start.isnot(None))
        .where(ExtractedFact.date_provenance.in_(_HOME_DATE_PROVENANCE))
        .order_by(ExtractedFact.date_start.desc(), ExtractedFact.id)
        .limit(_EVENT_SCAN)
    )).scalars().all()
    # A correction can move an old fact's date into range, so corrected
    # facts are read regardless of their extracted date.
    corrected = (await db.execute(
        base.where(
            select(UserAssertion.id)
            .where(UserAssertion.related_fact_id == ExtractedFact.id)
            .where(UserAssertion.person_record_id == person_record_id)
            .where(UserAssertion.assertion_type == "correct")
            .exists()
        )
    )).scalars().all()

    facts: dict[uuid.UUID, ExtractedFact] = {}
    for f in [*newest, *corrected]:
        facts.setdefault(f.id, f)
    effs: list[EffectiveFact] = [
        ef for ef in await effective_facts(
            db, list(facts.values()), person_record_id=person_record_id,
        )
        if not ef.rejected
        and ef.date_start is not None
        and not _is_bad_label(ef.label)
        and (ef.date_changed or ef.fact.date_provenance in _HOME_DATE_PROVENANCE)
    ]

    anchors = await _anchor_sources(
        db,
        (a for ef in effs if (a := _first_anchor(ef.fact.evidence_anchor_ids)) is not None),
        person_record_id,
    )
    rows: list[EventRow] = []
    for ef in effs:
        assert ef.date_start is not None
        first = _first_anchor(ef.fact.evidence_anchor_ids)
        src = anchors.get(first) if first is not None else None
        rows.append(EventRow(
            fact_id=ef.id,
            label=ef.display_label,
            fact_type=ef.fact.fact_type,
            date_start=ef.date_start,
            date_provenance=ef.fact.date_provenance,
            date_corrected=ef.date_changed,
            label_corrected=ef.label_changed,
            added_at=ef.fact.created_at,
            equivalence_key=ef.fact.equivalence_key,
            source_id=src.source_id if src else None,
            source_label=src.name if src else None,
            patient_marked=ef.fact.significance_source == "user",
            codes=event_codes(ef.fact.coded_concepts),
        ))
    return rows


async def _source_names(
    db: AsyncSession, items: Sequence[DiscoverItem], person_record_id: uuid.UUID,
) -> dict[str, str]:
    ids: list[uuid.UUID] = []
    for item in items:
        if item.type != "connected_episode":
            continue
        sid = _connected_source_id(item.id)
        if sid is None:
            continue
        try:
            ids.append(uuid.UUID(sid))
        except ValueError:
            continue
    if not ids:
        return {}
    rows = (await db.execute(
        select(SourceDocument.id, SourceDocument.source_label, SourceDocument.original_filename)
        .where(SourceDocument.id.in_(ids))
        .where(SourceDocument.person_record_id == person_record_id)
    )).all()
    return {str(i): (label or fname or "an unnamed source") for i, label, fname in rows}


@router.get("/events", response_model=HomeEventsResponse)
async def get_home_events(
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=20)] = 6,
) -> HomeEventsResponse:
    """Home's event cards, headline, per-stream freshness and the
    worth-noticing list, with one card per real event.

    Deterministic, no model call, so it renders the same with AI off or
    consent declined. Scoped to the active record. Facts and sources on
    the shared demo account are seeded only (demo refuses ingest writes),
    so nothing here is visitor-writable.
    """
    now = datetime.now(UTC)
    events = consolidate_events(
        await load_event_rows(db, ctx.active_record_id), now,
    )
    recent, upcoming = split_events(events, limit=limit)

    discover = await get_discover(ctx=ctx, db=db, limit=100, include_dismissed=False)
    names = await _source_names(db, discover.items, ctx.active_record_id)
    noticing = fold_connected_events(discover.items, names)[:_NOTICING_SHOWN]

    return HomeEventsResponse(
        # From every past event, not just the cards shown: a run of flu
        # shots must not push the real headline off the list.
        headline=pick_headline([e for e in events if e.date_status != "scheduled"]),
        recent=recent,
        upcoming=upcoming,
        freshness=await load_stream_freshness(db, ctx.active_record_id),
        worth_noticing=noticing,
    )
