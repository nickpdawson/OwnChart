"""Conversations API — docs/10 first-class object.

Five endpoints carry V1:

  POST   /api/conversations                — create
  GET    /api/conversations                — list (with search)
  GET    /api/conversations/{id}           — full thread
  POST   /api/conversations/{id}/messages  — send + get cited reply
  PATCH  /api/conversations/{id}           — star / archive / rename
  DELETE /api/conversations/{id}           — soft-delete (archive)

Plus a tiny provider catalog endpoint for the Settings UI:
  GET    /api/conversations/providers      — list configured providers
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth_context import AuthContext, get_auth_context, require_role
from ..core.body_limit import QUESTION_MAX_CHARS
from ..core.config import get_settings
from ..core.db import get_session
from ..core.demo_session import (
    demo_seeded_or_owned_clause,
    demo_session_owns,
    demo_topic_clause_for_sid,
    get_demo_session_id,
    require_demo_session_id,
)
from ..core.rate_limit import enforce_demo_ai_budget
from ..llm import call_with_tool, get_registry
from ..llm.conversations import (
    SAFETY_EMERGENCY,
    SAFETY_SELF_HARM,
    add_user_message_and_reply,
    create_conversation,
)
from ..llm.providers import available_providers
from ..models.conversation import (
    Conversation,
    ConversationCitation,
    ConversationMessage,
)
from ..models.topic import Topic

router = APIRouter()


async def _require_visible_scope_target(
    db: AsyncSession,
    scope: dict[str, Any] | None,
    ctx: AuthContext,
    demo_sid: str | None,
) -> None:
    """404 unless an episode- or topic-scoped chat points at a target
    this caller may read.

    Episode: same user, active record, and in demo mode a seeded Event
    or this visitor's own (ownchart#101). Topic: a dossier on the active
    record, and in demo mode a seeded one or this visitor's own save
    (ownchart#102), so a visitor can't hang a chat title on another
    visitor's dossier. Other scope types are checked where evidence is
    gathered (llm/conversations.py)."""
    from ..canonical.episode_intelligence import visible_episode_clauses
    from ..models.episode import Episode

    scope_type = (scope or {}).get("type")
    if scope_type == "topic":
        slug = (scope or {}).get("topic_slug")
        if not isinstance(slug, str) or not slug:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        topic_stmt = (
            select(Topic.id)
            .where(Topic.person_record_id == ctx.active_record_id)
            .where(Topic.slug == slug)
        )
        if get_settings().demo_mode:
            topic_stmt = topic_stmt.where(demo_topic_clause_for_sid(demo_sid))
        if (await db.execute(topic_stmt)).scalar_one_or_none() is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        return
    if scope_type != "episode":
        return
    try:
        episode_id = uuid.UUID(str((scope or {}).get("episode_id")))
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_404_NOT_FOUND) from None
    found = (await db.execute(
        select(Episode.id)
        .where(Episode.id == episode_id)
        .where(*visible_episode_clauses(
            user_id=ctx.user.id,
            person_record_id=ctx.active_record_id,
            demo_session_id=demo_sid,
        ))
    )).scalar_one_or_none()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)


# ---------------------------------------------------------------------------
# Shapes


class ConversationSummary(BaseModel):
    id: str
    title: str | None
    kind: str
    scope: dict[str, Any]
    provider: str | None
    model: str | None
    privacy_mode: str | None
    starred: bool
    archived: bool
    last_message_at: datetime | None
    created_at: datetime


class CitationOut(BaseModel):
    id: str
    citation_type: str
    subject_id: str
    claim_label: str | None
    excerpt: str | None
    note: str | None
    ordinal: int


class MessageOut(BaseModel):
    id: str
    role: str
    content: str
    provider: str | None
    model: str | None
    prompt_version: str | None
    privacy_mode: str | None
    model_run_id: str | None
    structured_output: dict[str, Any] | None
    usage: dict[str, Any] | None
    citations: list[CitationOut] = Field(default_factory=list)
    created_at: datetime
    # ownchart#131: true when the reply is a crisis or emergency-symptom
    # response; clients show a fixed, locally written crisis card. Read
    # from structured_output (stamped by llm/conversations.py); messages
    # saved before that stamp count as safety responses when they carry
    # the model's `safety_response`. Additive.
    is_safety_response: bool = False
    safety_kind: str | None = None


class ConversationDetail(ConversationSummary):
    messages: list[MessageOut]
    # Current evidence revision of the record (retrieval/effective.py).
    # Each assistant message stores the revision it was written against
    # in structured_output.evidence_revision; a mismatch means the record
    # changed (correction, import) after the answer was written.
    evidence_revision: str | None = None


class CreateRequest(BaseModel):
    kind: str = "ask"
    title: str | None = None
    scope: dict[str, Any] | None = None
    first_message: str | None = Field(default=None, max_length=QUESTION_MAX_CHARS)


class SendRequest(BaseModel):
    content: str = Field(max_length=QUESTION_MAX_CHARS)
    # Q-B2 (2026-05-11 PM): optional per-turn overrides. When omitted,
    # we fall through to ai.default_provider from settings.
    provider: str | None = None
    model: str | None = None


class PatchRequest(BaseModel):
    title: str | None = None
    starred: bool | None = None
    archived: bool | None = None


class ProviderShape(BaseModel):
    key: str
    label: str
    configured: bool
    capabilities: dict[str, Any]


# ---------------------------------------------------------------------------
# Conversions


def _summary(conv: Conversation) -> ConversationSummary:
    return ConversationSummary(
        id=str(conv.id),
        title=conv.title,
        kind=conv.kind,
        scope=conv.scope or {},
        provider=conv.provider,
        model=conv.model,
        privacy_mode=conv.privacy_mode,
        starred=conv.starred,
        archived=conv.archived,
        last_message_at=conv.last_message_at,
        created_at=conv.created_at,
    )


def _safety_state(m: ConversationMessage) -> tuple[bool, str | None]:
    if m.role != "assistant":
        return False, None
    so = m.structured_output if isinstance(m.structured_output, dict) else {}
    kind = so.get("safety_kind")
    if kind in (SAFETY_SELF_HARM, SAFETY_EMERGENCY):
        return True, kind
    if so.get("safety_response"):
        return True, SAFETY_SELF_HARM
    return False, None


def _message_out(m: ConversationMessage, citations: list[ConversationCitation]) -> MessageOut:
    is_safety, safety_kind = _safety_state(m)
    return MessageOut(
        is_safety_response=is_safety,
        safety_kind=safety_kind,
        id=str(m.id),
        role=m.role,
        content=m.content,
        provider=m.provider,
        model=m.model,
        prompt_version=m.prompt_version,
        privacy_mode=m.privacy_mode,
        model_run_id=str(m.model_run_id) if m.model_run_id else None,
        structured_output=m.structured_output,
        usage=m.usage,
        citations=[
            CitationOut(
                id=str(c.id),
                citation_type=c.citation_type,
                subject_id=str(c.subject_id),
                claim_label=c.claim_label,
                excerpt=c.excerpt,
                note=c.note,
                ordinal=c.ordinal,
            )
            for c in citations
        ],
        created_at=m.created_at,
    )


# ---------------------------------------------------------------------------
# Routes


@router.get("/providers", response_model=list[ProviderShape])
async def list_providers(
    _ctx: AuthContext = Depends(get_auth_context),
) -> list[ProviderShape]:
    return [ProviderShape(**p) for p in available_providers()]


# Episode-shaped question detector. When a /ask question carries a
# clinical-event word (surgery, fracture, hospitalization, …), it's
# almost always a "tell me about [event]" question that the episode
# planner is purpose-built for — it pulls same-day clinical facts,
# anesthesia, travel/life context, and aggregates HRV/sleep/RHR across
# ±21-day windows around the anchor. Routing it through general_ask
# instead misses the wearable context entirely and depends on
# substring matches between the user's natural language and the
# medically-codified labels (which often don't share words: "eye
# surgery" vs "STRABISMUS RECESSION/RESCJ 1 VER MUSC").
#
# Detection is intentionally narrow — false negatives just fall back
# to general_ask, which is fine. Caught during golden-path walk
# 2026-05-13 PM when Nick asked "I had eye surgery on may 1 2026,
# how did that affect my recovery (HR HRV) the week before and after?"
# and got "Your record doesn't show an eye surgery on May 1."
_EPISODE_KEYWORDS = re.compile(
    r"\b("
    r"surgery|surgical|operation|operative|surgeon|"
    r"procedure|operated|"
    r"fracture|broken|"
    r"hospitalization|hospitali[sz]ed|admitted|admission|"
    r"diagnos(?:ed|is)|"
    r"injury|injured|"
    r"er\s+visit|emergency\s+room"
    r")\b",
    re.IGNORECASE,
)


def _is_episode_shaped(text: str) -> bool:
    return bool(_EPISODE_KEYWORDS.search(text or ""))


async def _question_mentions_event_alias(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    text: str,
    person_record_id: uuid.UUID,
    demo_session_id: str | None = None,
) -> bool:
    """True if `text` literally contains an Event display_title or
    alias the user has registered. Used to route alias-only questions
    ("How did 2026 left eye affect my training?") into Episode
    Intelligence even when no episode-keyword fires.

    M02 perimeter (Batch 5): scopes by `person_record_id` when
    supplied so a caregiver's alias from another record can't trigger
    EI routing against the active record.

    ownchart#98: same Event set the planner's alias lookup reads (live
    Events on this record, and in demo only seeded ones plus this
    visitor's own), so another visitor's alias neither routes the
    question nor reveals that it exists.
    """
    from ..canonical.episode_intelligence import visible_episode_clauses
    from ..models.episode import Episode
    if not text:
        return False
    q = text.lower()
    ep_stmt = (
        select(Episode)
        .where(*visible_episode_clauses(
            user_id=user_id, person_record_id=person_record_id,
            demo_session_id=demo_session_id,
        ))
        .where(Episode.merged_into_id.is_(None))
        .where((Episode.aliases != []) | (Episode.display_title.isnot(None)))  # type: ignore[arg-type]
    )
    rows = list((await db.execute(ep_stmt)).scalars().all())
    for ep in rows:
        candidates: list[str] = []
        if ep.display_title:
            candidates.append(ep.display_title)
        candidates.extend(ep.aliases or [])
        for phrase in candidates:
            p = (phrase or "").strip().lower()
            if len(p) >= 3 and p in q:
                return True
    return False


@router.post("", response_model=ConversationDetail,
             status_code=status.HTTP_201_CREATED)
async def create_conversation_route(
    body: CreateRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> ConversationDetail:
    user = ctx.user
    # In demo mode, stamp the per-visitor session id so list / detail
    # filters can scope this conversation to its creator. Without the
    # cookie the row would carry no stamp and show up for every visitor
    # wherever a missing stamp reads as "seeded" (Event detail), so the
    # create is refused (ownchart#101). A client-sent stamp is always
    # overwritten. No-op outside demo.
    demo_sid = require_demo_session_id(request)
    scoped = dict(body.scope or {})
    scoped.pop("demo_session_id", None)
    if demo_sid:
        scoped["demo_session_id"] = demo_sid
    body = body.model_copy(update={"scope": scoped or None})
    await _require_visible_scope_target(db, body.scope, ctx, demo_sid)
    # G-1: cap cost-bearing AI on the shared public demo. Only a
    # first-message create reaches an LLM (the EI planner or the chat
    # reply); an empty-shell create is free and isn't charged. No-op
    # outside demo mode.
    if body.first_message:
        await enforce_demo_ai_budget(request)
    # Auto-route episode-shaped /ask questions to Episode Intelligence.
    # Only when the caller hasn't already chosen a scope (whole_record
    # is the default for /ask). Existing dossier / source / episode-
    # scoped flows are untouched.
    scope_type = (body.scope or {}).get("type", "whole_record")
    should_route_to_ei = False
    if (
        body.first_message
        and body.kind == "ask"
        and scope_type == "whole_record"
    ):
        if _is_episode_shaped(body.first_message):
            should_route_to_ei = True
        elif await _question_mentions_event_alias(
            db, user_id=user.id, text=body.first_message,
            person_record_id=ctx.active_record_id,
            demo_session_id=demo_sid,
        ):
            should_route_to_ei = True
    if should_route_to_ei:
        # P0-3 (2026-05-14): seed the conversation synchronously and
        # schedule the planner+LLM as a background task. Returns to
        # the client in <1s with kind=episode_intelligence and a user
        # message; the assistant message lands when the background
        # task finishes (~60s). The frontend polls.
        #
        # Previously this awaited run_episode_intelligence inline,
        # which tied up the HTTP request for the full LLM call and
        # tripped on 504 / 500 timeouts on Cloudflare and inside the
        # Next.js proxy.
        from ..llm.episode_intelligence import (
            run_episode_intelligence_in_background,
            seed_episode_intelligence_conversation,
        )
        # Demo-mode visitors get a per-visitor scope stamp so their EI
        # thread doesn't leak into the shared demo account's list.
        ei_extra: dict = {}
        if demo_sid:
            ei_extra["demo_session_id"] = demo_sid
        ei_conv = await seed_episode_intelligence_conversation(
            db, user, first_message=body.first_message,
            extra_scope=ei_extra or None,
            person_record_id=ctx.active_record_id,
        )
        background_tasks.add_task(
            run_episode_intelligence_in_background,
            conversation_id=ei_conv.id,
            user_id=user.id,
            natural_language=body.first_message,
            person_record_id=ctx.active_record_id,
            demo_session_id=demo_sid,
        )
        # Fetch the seeded conv + its single user message and return.
        msgs = list((await db.execute(
            select(ConversationMessage)
            .where(ConversationMessage.conversation_id == ei_conv.id)
            .order_by(ConversationMessage.created_at.asc())
        )).scalars().all())
        messages_out: list[MessageOut] = []
        for m in msgs:
            cits = list((await db.execute(
                select(ConversationCitation)
                .where(ConversationCitation.message_id == m.id)
                .order_by(ConversationCitation.ordinal)
            )).scalars().all())
            messages_out.append(_message_out(m, cits))
        return ConversationDetail(
            **_summary(ei_conv).model_dump(),
            messages=messages_out,
        )

    conv = await create_conversation(
        db, user,
        kind=body.kind,
        title=body.title,
        scope=body.scope,
        person_record_id=ctx.active_record_id,
    )
    messages_out: list[MessageOut] = []
    if body.first_message:
        u_msg, a_msg = await add_user_message_and_reply(db, user, conv, body.first_message)
        await db.refresh(conv)
        cits_u = list((await db.execute(
            select(ConversationCitation)
            .where(ConversationCitation.message_id == u_msg.id)
            .order_by(ConversationCitation.ordinal)
        )).scalars().all())
        cits_a = list((await db.execute(
            select(ConversationCitation)
            .where(ConversationCitation.message_id == a_msg.id)
            .order_by(ConversationCitation.ordinal)
        )).scalars().all())
        messages_out = [_message_out(u_msg, cits_u), _message_out(a_msg, cits_a)]

    return ConversationDetail(
        **_summary(conv).model_dump(),
        messages=messages_out,
    )


@router.get("", response_model=list[ConversationSummary])
async def list_conversations(
    request: Request,
    q: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    starred: bool | None = Query(default=None),
    archived: bool | None = Query(default=None),
    anchor_fact_id: str | None = Query(default=None),
    limit: int = Query(default=50, le=200),
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[ConversationSummary]:
    user = ctx.user
    # Demo-mode scoping: a shared demo account would otherwise leak
    # every prior visitor's typed chat into this visitor's list. The
    # demo_session_id cookie isolates by browser visit.
    if get_settings().demo_mode:
        sid = get_demo_session_id(request)
        if not sid:
            # First request from this visitor — cookie isn't on the
            # request yet (the middleware sets it on the response).
            # Return empty rather than dump the whole shared list.
            return []
    # M02 perimeter (Batch 5): scope by active record AND keep the
    # user_id filter. The user_id filter is preserved because
    # conversations are user-owned (the actor); person_record_id
    # gates which record the thread is about. A caregiver switching
    # active records sees a different list each time.
    stmt = (
        select(Conversation)
        .where(Conversation.user_id == user.id)
        .where(Conversation.person_record_id == ctx.active_record_id)
        .order_by(Conversation.last_message_at.desc().nullslast(),
                  Conversation.created_at.desc())
        .limit(limit)
    )
    if get_settings().demo_mode:
        stmt = stmt.where(
            text("conversations.scope->>'demo_session_id' = :dsid")
            .bindparams(dsid=get_demo_session_id(request))
        )
    if kind:
        stmt = stmt.where(Conversation.kind == kind)
    if starred is not None:
        stmt = stmt.where(Conversation.starred == starred)
    if archived is not None:
        stmt = stmt.where(Conversation.archived == archived)
    if anchor_fact_id:
        # Powers the Event page's "Conversations about this Event"
        # section. Conversations created via Episode Intelligence
        # stamp scope.anchor_fact_id at completion time.
        stmt = stmt.where(
            text("conversations.scope->>'anchor_fact_id' = :afid")
            .bindparams(afid=anchor_fact_id)
        )
    if q:
        # Q-B1 (2026-05-11 PM): full-text over message bodies via the
        # tsvector index added in migration 0023, OR title match.
        # plainto_tsquery is parameterized; the EXISTS subquery is
        # cheap because of the GIN index.
        pattern = f"%{q}%"
        body_match = text(
            "EXISTS (SELECT 1 FROM conversation_messages cm "
            "WHERE cm.conversation_id = conversations.id "
            "AND cm.search_tsv @@ plainto_tsquery('english', :q))"
        ).bindparams(q=q)
        stmt = stmt.where(or_(Conversation.title.ilike(pattern), body_match))
    rows = list((await db.execute(stmt)).scalars().all())
    return [_summary(c) for c in rows]


@router.get("/{conv_id}", response_model=ConversationDetail)
async def get_conversation_route(
    conv_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> ConversationDetail:
    user = ctx.user
    conv = await db.get(Conversation, conv_id)
    # M02 perimeter: 404 on cross-record. Existing user_id + demo
    # checks are preserved (they're orthogonal — record gates which
    # patient; user/demo gates which actor + visitor).
    if (
        conv is None
        or conv.user_id != user.id
        or conv.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not demo_session_owns(conv.scope, request):
        # Demo mode: another visitor's conversation, or one with no
        # stamp. 404 — never disclose that the row exists.
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    msg_rows = list((await db.execute(
        select(ConversationMessage)
        .where(ConversationMessage.conversation_id == conv.id)
        .order_by(ConversationMessage.created_at.asc())
    )).scalars().all())
    cits_by_msg: dict[uuid.UUID, list[ConversationCitation]] = {}
    if msg_rows:
        msg_ids = [m.id for m in msg_rows]
        cit_rows = list((await db.execute(
            select(ConversationCitation)
            .where(ConversationCitation.message_id.in_(msg_ids))
            .order_by(ConversationCitation.message_id, ConversationCitation.ordinal)
        )).scalars().all())
        for c in cit_rows:
            cits_by_msg.setdefault(c.message_id, []).append(c)
    from ..retrieval.effective import evidence_revision
    current_revision = (
        await evidence_revision(db, conv.person_record_id)
        if conv.person_record_id is not None else None
    )
    return ConversationDetail(
        **_summary(conv).model_dump(),
        messages=[_message_out(m, cits_by_msg.get(m.id, [])) for m in msg_rows],
        evidence_revision=current_revision,
    )


@router.post("/{conv_id}/messages", response_model=ConversationDetail)
async def post_message_route(
    conv_id: uuid.UUID,
    body: SendRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> ConversationDetail:
    user = ctx.user
    conv = await db.get(Conversation, conv_id)
    if (
        conv is None
        or conv.user_id != user.id
        or conv.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not demo_session_owns(conv.scope, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    # Re-check the scope target on every turn: the row may predate the
    # create-time check, or the Event may have been deleted since.
    await _require_visible_scope_target(
        db, conv.scope, ctx,
        get_demo_session_id(request) if get_settings().demo_mode else None,
    )
    if not (body.content or "").strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="empty message")
    # G-1: each chat continuation is a billed LLM call — bound it on the
    # shared public demo (per visitor session + per IP / day). No-op
    # outside demo mode.
    await enforce_demo_ai_budget(request)
    await add_user_message_and_reply(
        db, user, conv, body.content,
        provider_override=body.provider,
        model_override=body.model,
    )
    return await get_conversation_route(conv_id, request, ctx, db)


@router.patch("/{conv_id}", response_model=ConversationSummary)
async def patch_conversation_route(
    conv_id: uuid.UUID,
    body: PatchRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> ConversationSummary:
    user = ctx.user
    conv = await db.get(Conversation, conv_id)
    if (
        conv is None
        or conv.user_id != user.id
        or conv.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not demo_session_owns(conv.scope, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if body.title is not None:
        conv.title = body.title
    if body.starred is not None:
        conv.starred = body.starred
    if body.archived is not None:
        conv.archived = body.archived
    await db.commit()
    return _summary(conv)


@router.delete("/{conv_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation_route(
    conv_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> None:
    user = ctx.user
    conv = await db.get(Conversation, conv_id)
    if (
        conv is None
        or conv.user_id != user.id
        or conv.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not demo_session_owns(conv.scope, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    # Soft-delete = archive. Hard delete is a future admin action.
    conv.archived = True
    await db.commit()


class CandidateRefOut(BaseModel):
    id: str
    candidate_type: str
    title: str | None
    disposition: str
    # Q-A1: surface the planner's anchor match confidence so the chat
    # thread page can render a loud low-confidence banner without
    # fetching the full candidate payload.
    match_confidence: str | None = None
    match_explanation: str | None = None


@router.get("/{conv_id}/candidates", response_model=list[CandidateRefOut])
async def list_conversation_candidates(
    conv_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[CandidateRefOut]:
    """Candidates produced by this conversation's most recent sensemaking
    job. Lets the chat thread page show 'Save as Episode' when an
    episode candidate is still pending."""
    from ..models.sensemaking_candidate import SensemakingCandidate
    from ..models.sensemaking_job import SensemakingJob

    user = ctx.user
    conv = await db.get(Conversation, conv_id)
    if (
        conv is None
        or conv.user_id != user.id
        or conv.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not demo_session_owns(conv.scope, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    # Find the most recent job whose model_run_id matches any assistant
    # message in this conversation, then list its candidates.
    msg_run_ids = [
        m.model_run_id for m in (await db.execute(
            select(ConversationMessage)
            .where(ConversationMessage.conversation_id == conv.id)
            .where(ConversationMessage.role == "assistant")
            .where(ConversationMessage.model_run_id.isnot(None))
        )).scalars().all()
        if m.model_run_id is not None
    ]
    if not msg_run_ids:
        return []
    # M02 perimeter: scope SensemakingJob by active record so a
    # model_run_id collision (astronomically improbable but cheap to
    # guard) cannot surface a job from a different record.
    jobs = list((await db.execute(
        select(SensemakingJob)
        .where(SensemakingJob.user_id == user.id)
        .where(SensemakingJob.person_record_id == ctx.active_record_id)
        .where(SensemakingJob.model_run_id.in_(msg_run_ids))
        .order_by(SensemakingJob.created_at.desc())
    )).scalars().all())
    if not jobs:
        return []
    cands = list((await db.execute(
        select(SensemakingCandidate)
        .where(SensemakingCandidate.person_record_id == ctx.active_record_id)
        .where(SensemakingCandidate.job_id.in_([j.id for j in jobs]))
        .order_by(SensemakingCandidate.created_at.asc())
    )).scalars().all())
    out_list: list[CandidateRefOut] = []
    for c in cands:
        planner = (c.payload or {}).get("planner") if isinstance(c.payload, dict) else None
        anchor = (planner or {}).get("anchor") if isinstance(planner, dict) else None
        out_list.append(CandidateRefOut(
            id=str(c.id),
            candidate_type=c.candidate_type,
            title=c.title,
            disposition=c.disposition,
            match_confidence=(
                anchor.get("match_confidence") if isinstance(anchor, dict) else None
            ),
            match_explanation=(
                anchor.get("match_explanation") if isinstance(anchor, dict) else None
            ),
        ))
    return out_list


# ---------------------------------------------------------------------------
# Save-as-Dossier — promote a chat to a Topic the conversation lives under.
# ---------------------------------------------------------------------------
#
# Pair of endpoints. `suggest-topic` runs an LLM to pre-fill the modal so the
# user has a starting point. `save-as-topic` takes the user-edited form and
# creates the Topic + re-scopes the conversation to it, so subsequent
# messages retrieve topic-bounded facts via the existing scope handler in
# llm/conversations.py.


class TopicSuggestion(BaseModel):
    refuse: bool = False
    refuse_reason: str | None = None
    name: str | None = None
    aliases: list[str] = []
    description: str | None = None


class SaveAsTopicBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    aliases: list[str] = []
    description: str | None = None


class SaveAsTopicResponse(BaseModel):
    topic_id: str
    slug: str
    conflict: bool = False


@router.post("/{conv_id}/suggest-topic", response_model=TopicSuggestion)
async def suggest_topic_route(
    conv_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> TopicSuggestion:
    """LLM-suggested Topic for promoting this chat to a Dossier.

    Pulls the user's last question + the assistant's last answer, lists
    existing topics so the model can avoid duplicates, returns a
    `{name, aliases, description}` triple the frontend can pre-fill the
    Save-as-Dossier modal with. The user is the final editor; this is
    just a starting point.
    """
    user = ctx.user
    conv = await db.get(Conversation, conv_id)
    if (
        conv is None
        or conv.user_id != user.id
        or conv.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not demo_session_owns(conv.scope, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)

    msgs = list((await db.execute(
        select(ConversationMessage)
        .where(ConversationMessage.conversation_id == conv.id)
        .order_by(ConversationMessage.created_at.asc())
    )).scalars().all())
    user_msg = next((m for m in msgs if m.role == "user"), None)
    last_assistant = next(
        (m for m in reversed(msgs) if m.role == "assistant" and m.content),
        None,
    )
    if user_msg is None or last_assistant is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Conversation has no user question + assistant answer yet",
        )
    # G-1: a billed LLM call like any chat turn. No-op outside demo mode.
    await enforce_demo_ai_budget(request)

    # M02 perimeter: only the active record's topics. Topic names
    # repeat across records ("Pregnancy" on multiple records); we
    # must not leak the parent's topic list into the caregiver's
    # save-as-dossier modal.
    # Demo: seeded topics plus this visitor's own, never another
    # visitor's dossier names.
    topics_stmt = (
        select(Topic)
        .where(Topic.person_record_id == ctx.active_record_id)
        .order_by(Topic.name)
    )
    demo_topics = demo_seeded_or_owned_clause(request, table="topics", json_col="scope")
    if demo_topics is not None:
        topics_stmt = topics_stmt.where(demo_topics)
    existing_topics = [
        t.name for t in (await db.execute(topics_stmt)).scalars().all()
    ]
    existing_block = (
        "\n".join(f"  - {n}" for n in existing_topics) if existing_topics
        else "  (none yet)"
    )

    prompt = get_registry().get("suggest_topic_from_chat")
    result = await call_with_tool(
        db, user, prompt,
        user_vars={
            "existing_topics": existing_block,
            "user_question": user_msg.content[:4000],
            "assistant_answer": last_assistant.content[:6000],
        },
        purpose="suggest_topic_from_chat",
        person_record_id=ctx.active_record_id,
        tool_name="emit_topic_suggestion",
    )
    if result.error and not result.tool_input:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"LLM call failed: {result.error}",
        )
    out = result.tool_input or {}
    return TopicSuggestion(
        refuse=bool(out.get("refuse", False)),
        refuse_reason=out.get("refuse_reason"),
        name=out.get("name"),
        aliases=[a for a in (out.get("aliases") or []) if isinstance(a, str) and a.strip()],
        description=out.get("description"),
    )


@router.post("/{conv_id}/save-as-topic", response_model=SaveAsTopicResponse,
             status_code=status.HTTP_201_CREATED)
async def save_as_topic_route(
    conv_id: uuid.UUID,
    body: SaveAsTopicBody,
    request: Request,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> SaveAsTopicResponse:
    """Create a Topic from this conversation and re-scope the chat to it.

    After this, posting to /conversations/{conv_id}/messages retrieves
    facts via topic_membership_clause, so the thread keeps living in the
    new dossier. Frontend redirects to /dossier/<slug> on success.

    Slug collision: return existing Topic id with `conflict=true` so the
    UI can prompt "Add this conversation to your existing X dossier?"
    rather than failing the save.

    M02 perimeter (Batch 5): requires caregiver+ since this creates a
    record-level Topic, which shapes how every dossier surface
    retrieves facts. Slug collision is now per-record (Topics post-
    migration 0032 have UNIQUE(person_record_id, slug)) so two records
    can each have a "Pregnancy" dossier without colliding.
    """
    from .topics import _slugify  # local import; topics.py defines it

    user = ctx.user
    conv = await db.get(Conversation, conv_id)
    if (
        conv is None
        or conv.user_id != user.id
        or conv.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not demo_session_owns(conv.scope, request):
        raise HTTPException(status.HTTP_404_NOT_FOUND)

    name = body.name.strip()
    slug = _slugify(name)
    aliases = [a.strip() for a in body.aliases if a and a.strip()]
    description = body.description.strip() if body.description else None

    # The conversation keeps its visitor stamp through the re-scope;
    # dropping it made the thread readable by every demo visitor.
    keep: dict[str, Any] = {}
    if get_settings().demo_mode and isinstance(
        (conv.scope or {}).get("demo_session_id"), str,
    ):
        keep["demo_session_id"] = conv.scope["demo_session_id"]

    async def _topic_with_slug(s: str) -> Topic | None:
        # M02 perimeter: per-record slug collision check.
        return (await db.execute(
            select(Topic)
            .where(Topic.person_record_id == ctx.active_record_id)
            .where(Topic.slug == s)
        )).scalar_one_or_none()

    existing = await _topic_with_slug(slug)
    if existing is not None and not demo_session_owns(existing.scope, request):
        # Demo: the slug is seeded or another visitor's. Attaching there
        # would list this chat's title on a dossier other visitors open
        # (topics.py lists a topic's conversations by slug), or hand this
        # visitor someone else's dossier. Give the visitor's own topic its
        # own slug instead. Outside demo mode every topic is "owned".
        sid = get_demo_session_id(request) or ""
        slug = f"{slug}-{sid[:8]}"
        existing = await _topic_with_slug(slug)
        if existing is not None and not demo_session_owns(existing.scope, request):
            raise HTTPException(status.HTTP_409_CONFLICT, detail="Choose another name.")
    if existing is not None:
        # Don't overwrite the existing topic — attach the conversation
        # to it and return conflict=true so the UI can confirm.
        conv.scope = {"type": "topic", "topic_slug": existing.slug, **keep}
        conv.kind = "dossier_followup"
        await db.commit()
        return SaveAsTopicResponse(
            topic_id=str(existing.id),
            slug=existing.slug,
            conflict=True,
        )

    topic = Topic(
        name=name,
        slug=slug,
        aliases=aliases,
        label_patterns=[],
        description=description,
        related_concepts=[],
        created_by=user.id,
        person_record_id=ctx.active_record_id,
        # MED-7: stamp the per-visitor demo session id so a Topic a demo
        # visitor creates isn't visible to other visitors of the shared
        # demo account (topics list / stats / fact-context / Home). NULL
        # outside demo mode — non-demo Topics are unchanged.
        scope=dict(keep) or None,
    )
    # Two concurrent saves with the same name race to the
    # (person_record_id, slug) and (person_record_id, name) unique
    # indexes. The savepoint keeps the loser's transaction usable: re-read
    # the winner and attach to it as a conflict, as if this request had
    # come second (ownchart#102).
    try:
        async with db.begin_nested():
            db.add(topic)
            await db.flush()
    except IntegrityError:
        winner = await _topic_with_slug(slug)
        if winner is None or not demo_session_owns(winner.scope, request):
            # The name is taken by a dossier this caller can't attach to
            # (in demo: seeded or another visitor's), or the slug lost to
            # a different name. Nothing was written.
            raise HTTPException(
                status.HTTP_409_CONFLICT, detail="Choose another name.",
            ) from None
        conv.scope = {"type": "topic", "topic_slug": winner.slug, **keep}
        conv.kind = "dossier_followup"
        await db.commit()
        return SaveAsTopicResponse(
            topic_id=str(winner.id),
            slug=winner.slug,
            conflict=True,
        )

    conv.scope = {"type": "topic", "topic_slug": topic.slug, **keep}
    conv.kind = "dossier_followup"  # match existing topic-conversation pattern
    await db.commit()
    await db.refresh(topic)

    return SaveAsTopicResponse(
        topic_id=str(topic.id),
        slug=topic.slug,
        conflict=False,
    )
