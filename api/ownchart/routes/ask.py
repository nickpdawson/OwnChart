"""/api/ask — natural-language query over the longitudinal record.

V1 retrieval is pg_trgm-based (fuzzy substring match across fact
labels + descriptions). Embedding-driven semantic retrieval is a V1.1
follow-up — we only need decent recall to populate the dossier
demo, and trigram does that with no additional infra.

Self-harm guard: input is keyword-screened; the system prompt also
binds the model to refuse via a `safety_response` field. Output is
rejected if it contains nothing else.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth_context import AuthContext, get_auth_context
from ..core.consent import require_phi_consent
from ..core.db import get_session
from ..core.demo_session import apply_demo_session_scope, require_demo_session_id
from ..core.logger import get_logger
from ..core.rate_limit import enforce_demo_ai_budget
from ..llm import call_with_tool, get_registry
from ..llm.citations import (
    CitationAudit,
    citation_audit,
    fact_citations_from_claims,
    validate_claims,
)
from ..llm.retrieval_coverage import (
    build_retrieval_coverage,
    format_coverage_block,
    has_more_matches,
)
from ..models.conversation import Conversation, ConversationCitation, ConversationMessage
from ..retrieval.calendar_life_context import (
    fetch_calendar_life_context,
    format_calendar_context_block,
)
from ..retrieval.topics import search_facts

router = APIRouter()
log = get_logger("ownchart.routes.ask")

# Facts handed to the model per Ask. Retrieval coverage reports the cap
# as reached when a question returns this many (ownchart#23).
ASK_RETRIEVAL_LIMIT = 40


_SELF_HARM_PATTERNS = [
    r"kill myself",
    r"end my life",
    r"hurt myself",
    r"suicide",
    r"don'?t want to live",
]
_SELF_HARM_RESPONSE = (
    "I can't help with this kind of question. If you're in crisis, please contact "
    "a local crisis line — in the US you can call or text 988. If you're in immediate "
    "danger, call 911."
)


def _is_self_harm(text: str) -> bool:
    t = text.lower()
    return any(re.search(p, t) for p in _SELF_HARM_PATTERNS)


# Far above any real question; stops a multi-MB string reaching retrieval,
# the self-harm regexes and the LLM prompt (ownchart#125).
ASK_QUESTION_MAX_CHARS = 10_000


class AskRequest(BaseModel):
    question: str = Field(max_length=ASK_QUESTION_MAX_CHARS)


class Citation(BaseModel):
    fact_id: str
    note: str | None = None


class AskResponse(BaseModel):
    question: str
    answer: str | None
    well_supported: list[str]
    uncertain: list[dict]
    suggested_next_steps: list[str]
    citations: list[Citation]
    retrieved_fact_count: int
    model_run_id: str | None
    safety_response: str | None
    error: str | None
    # ownchart#23: what this question could and could not see (scope,
    # facts shown vs cap, imported counts, unprocessed sources). Additive;
    # older clients ignore it.
    retrieval_coverage: dict[str, Any] | None = None
    # ownchart#22: claim-level evidence (statement, fact_ids, support,
    # ungrounded) checked against the retrieved facts, and the counts of
    # what was stripped or flagged. Additive; older clients ignore them.
    claims: list[dict[str, Any]] = Field(default_factory=list)
    citation_audit: dict[str, Any] | None = None
    # Persisted Conversation so the user can "Save as Dossier" /
    # "Continue in chat" from the Ask page. None when the answer was
    # blocked (e.g., self-harm guard).
    conversation_id: str | None = None


def _format_context(facts: list) -> str:
    """Prompt block from EffectiveFact rows (retrieval/effective.py): the
    patient's corrected label/date/description, with the original named
    on a `correction:` line."""
    if not facts:
        return "(no relevant facts found in your record)"
    lines = []
    for ef in facts:
        c = ef.fact
        date_str = ef.date_start.date().isoformat() if ef.date_start else "?"
        excerpt = (ef.description or ef.label)[:300]
        line = (
            f"- fact_id={c.id} type={c.fact_type} date={date_str} "
            f"review_state={c.review_state} confidence={c.confidence or '?'} "
            f"class={ef.claim_class}\n"
            f"  label: {ef.label}\n  excerpt: {excerpt}"
        )
        note = ef.correction_note()
        if note:
            line += f"\n  correction: {note}"
            if ef.label_changed:
                line += f"\n  original_label: {ef.original_label}"
        lines.append(line)
    return "\n".join(lines)


@router.post("")
async def ask(
    body: AskRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> AskResponse:
    if _is_self_harm(body.question):
        return AskResponse(
            question=body.question,
            answer=None,
            well_supported=[],
            uncertain=[],
            suggested_next_steps=[],
            citations=[],
            retrieved_fact_count=0,
            model_run_id=None,
            safety_response=_SELF_HARM_RESPONSE,
            error=None,
        )

    # G-1: bound cost-bearing AI on the shared public demo. Runs AFTER
    # the (free) self-harm short-circuit so a blocked crisis question
    # never spends a visitor's daily budget. No-op outside demo mode.
    # ownchart#102: a demo request without the visitor cookie would
    # write an unstamped conversation, so refuse it (403) before the
    # budget charge.
    require_demo_session_id(request)
    await enforce_demo_ai_budget(request)

    user = ctx.user
    require_phi_consent(user)

    # 40 was the original search_facts default; ask.py used to override
    # to 24 for prompt-context economy. After the 2026-05-13 ordering fix
    # the cap rarely truncates anything load-bearing, but giving the LLM
    # a bit more headroom on "tell me the story of X" queries is cheap
    # and reduces "I don't see X in your record" misses where X is real.
    # user_id makes search_facts pattern-aware (re-include facts
    # suppressed via accepted medication/provider pattern compression).
    #
    # M02 perimeter (Batch 4): person_record_id scopes every retrieval
    # pass (category, substring, source-name expansion) to the active
    # record. This is the load-bearing line for "Ask cannot leak
    # another record's facts into the prompt." Without it, a caregiver
    # asking about a parent's record could surface facts from their
    # own record (or vice versa).
    facts = await search_facts(
        db, body.question, limit=ASK_RETRIEVAL_LIMIT,
        user_id=user.id,
        person_record_id=ctx.active_record_id,
    )
    retrieved_ids: set[str] = {str(f.id) for f in facts}
    more_matches = False
    if len(facts) < ASK_RETRIEVAL_LIMIT:
        more_matches = await has_more_matches(
            db, body.question, shown={f.id for f in facts}, limit=ASK_RETRIEVAL_LIMIT,
            user_id=user.id, person_record_id=ctx.active_record_id,
            search=search_facts,
        )
    coverage = await build_retrieval_coverage(
        db,
        person_record_id=ctx.active_record_id,
        scope_type="whole_record",
        facts_retrieved=len(facts),
        retrieval_limit=ASK_RETRIEVAL_LIMIT,
        more_matches=more_matches,
        question=body.question,
    )

    # FU-CAL-ASK-INTEGRATION — append projected calendar life-context
    # to the prompt block. The projector enforces the two-elevation
    # floor (privacy_mode + llm_full_details_consent) per source and
    # the per-source history_window_back hides events that fall
    # outside the user's chosen back-window.
    calendar_items = await fetch_calendar_life_context(
        db, person_record_id=ctx.active_record_id,
    )
    from ..retrieval.effective import effective_facts
    fact_block = _format_context(
        await effective_facts(db, facts, person_record_id=ctx.active_record_id)
    )
    calendar_block = format_calendar_context_block(calendar_items)
    context_block = fact_block + calendar_block

    # Count-only retrieval-shape diagnostics (FU-CAL-ASK-INTEGRATION +
    # FU-ASK-RECENT-WEARABLE triage 2026-05-22). PM directive: never
    # log titles, ids, or any prompt body — only counts and the
    # boolean "block present" flags.
    fact_type_counts: dict[str, int] = {}
    extraction_method_counts: dict[str, int] = {}
    for f in facts:
        fact_type_counts[f.fact_type] = fact_type_counts.get(f.fact_type, 0) + 1
        em = f.extraction_method or "(none)"
        extraction_method_counts[em] = extraction_method_counts.get(em, 0) + 1
    log.info(
        "ask_retrieval_shape",
        person_record_id=str(ctx.active_record_id),
        fact_count=len(facts),
        fact_type_counts=fact_type_counts,
        extraction_method_counts=extraction_method_counts,
        calendar_item_count=len(calendar_items),
        fact_block_chars=len(fact_block),
        calendar_block_chars=len(calendar_block),
        context_block_chars=len(context_block),
        calendar_block_present=len(calendar_block) > 0,
        coverage_completeness=coverage.completeness,
        coverage_facts_total=coverage.facts_total_in_record,
        coverage_pending_sources=coverage.unextracted_or_pending_sources,
        coverage_retrieval_capped=coverage.retrieval_capped,
    )
    prompt = get_registry().get("ask_query")
    result = await call_with_tool(
        db, user, prompt,
        user_vars={
            "question": body.question,
            "context_block": context_block,
            "coverage_block": format_coverage_block(coverage),
        },
        purpose="ask_query",
        person_record_id=ctx.active_record_id,
        tool_name="emit_answer",
    )

    if result.error and not result.tool_input:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"LLM call failed: {result.error}",
        )

    out = result.tool_input or {}
    answer_text = out.get("answer")

    # M02 perimeter (Batch 4): citations the LLM emits must be a
    # SUBSET of the retrieved fact set. The LLM occasionally
    # hallucinates an id that resembles a tokenized UUID; that has
    # always been benign, but now the perimeter forces it to be
    # defensive too — a hallucinated id can never reference a
    # cross-record fact, because the retrieved set is already
    # record-scoped and we drop anything outside it.
    citations_in: list[dict] = list(out.get("citations", []) or [])
    citations_filtered: list[Citation] = []
    for c in citations_in:
        if not isinstance(c, dict):
            continue
        fid = c.get("fact_id")
        if isinstance(fid, str) and fid in retrieved_ids:
            citations_filtered.append(Citation(**c))

    # ownchart#22: every claim's fact_ids must be in the same retrieved
    # set. Claims left without support are flagged, and claim ids the
    # flat list missed are added to it so the two never disagree.
    claims, claim_audit = validate_claims(
        out.get("claims"),
        fact_ids={f.id for f in facts},
        completeness=coverage.completeness,
    )
    flat_count = len(citations_filtered)
    citations_filtered = [
        Citation(**c) for c in fact_citations_from_claims(
            [c.model_dump() for c in citations_filtered], claims,
        )
    ]
    # `well_supported` is plain strings with no ids, and clients show it
    # under a "well supported" heading. When the reply has claims, list
    # only the direct claims that kept evidence after the check.
    well_supported = out.get("well_supported", []) or []
    if isinstance(out.get("claims"), list):
        well_supported = [
            c["statement"] for c in claims
            if c["support"] == "direct" and not c["ungrounded"]
        ]
    audit_out = citation_audit(
        CitationAudit(
            accepted=flat_count,
            dropped=max(len(citations_in) - flat_count, 0),
        ),
        claim_audit,
        added_from_claims=len(citations_filtered) - flat_count,
    )

    # Persist the Q+A as a Conversation so the user can Save-as-Dossier
    # or continue the thread in /chat. Skipped when the model refused
    # or gave us nothing to save. Kind='ask' is the existing default —
    # the conversation list page distinguishes /ask-originated threads
    # from chat-originated ones via this field.
    conv_id_out: str | None = None
    if answer_text:
        now = datetime.now(UTC)
        title = (body.question.strip().splitlines()[0] or "Ask")[:200]
        conv = Conversation(
            user_id=user.id,
            # M02 perimeter: which record this thread is *about*.
            # The Conversation list page filters on this so a
            # caregiver only sees threads pinned to the active
            # record they've switched to.
            person_record_id=ctx.active_record_id,
            title=title,
            kind="ask",
            # HIGH-8: stamp the per-visitor demo session id so this
            # thread isn't cross-visitor-readable at
            # GET /api/conversations/{id} on the shared demo account.
            # No-op outside demo mode. Without this, an Ask-created
            # conversation was the ONE conversation path that skipped
            # the scope stamp the /conversations create path applies.
            scope=apply_demo_session_scope({"type": "whole_record"}, request),
            last_message_at=now,
        )
        db.add(conv)
        await db.flush()
        db.add(ConversationMessage(
            conversation_id=conv.id,
            user_id=user.id,
            person_record_id=ctx.active_record_id,
            role="user",
            content=body.question,
        ))
        assistant_msg = ConversationMessage(
            conversation_id=conv.id,
            user_id=user.id,
            person_record_id=ctx.active_record_id,
            role="assistant",
            content=answer_text,
            model_run_id=result.model_run_id,
            structured_output={
                **out,
                "well_supported": well_supported,
                "citations": [c.model_dump() for c in citations_filtered],
                "claims": claims,
                "citation_audit": audit_out,
                "retrieval_coverage": coverage.as_dict(),
            },
        )
        db.add(assistant_msg)
        await db.flush()
        # Audit item 7: the saved thread must carry the same evidence
        # links the caller received, or the research artifact silently
        # loses its citations the moment it is opened in /chat.
        for ord_, c in enumerate(citations_filtered):
            db.add(ConversationCitation(
                message_id=assistant_msg.id,
                citation_type="fact",
                subject_id=uuid.UUID(c.fact_id),
                claim_label=out.get("claim_label"),
                note=c.note,
                ordinal=ord_,
                created_at=now,
            ))
        await db.commit()
        conv_id_out = str(conv.id)

    return AskResponse(
        question=body.question,
        answer=answer_text,
        well_supported=well_supported,
        uncertain=out.get("uncertain", []),
        suggested_next_steps=out.get("suggested_next_steps", []),
        citations=citations_filtered,
        retrieved_fact_count=len(facts),
        model_run_id=str(result.model_run_id),
        safety_response=out.get("safety_response"),
        error=result.error,
        retrieval_coverage=coverage.as_dict(),
        claims=claims,
        citation_audit=audit_out,
        conversation_id=conv_id_out,
    )
