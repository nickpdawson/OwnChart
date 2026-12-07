"""Episode Intelligence runtime — joins planner + LLM + persistence.

End-to-end:
  1. Resolve the anchor (fact_id / episode_id / NL phrase).
  2. Run the deterministic planner (canonical/episode_intelligence.py).
  3. Call the LLM with the planner JSON; force structured emission.
  4. Persist:
     - A SensemakingJob row (job_type='episode_intelligence').
     - A SensemakingCandidate (candidate_type='episode') holding the
       structured output — promotion to a canonical Episode is a
       separate explicit user action.
     - A Conversation (kind='episode_intelligence') with the user's
       question + the LLM's narrative + cited evidence.

Privacy: refuses cleanly when `ai.privacy_mode='off'` or PHI consent
is missing — same contract as the other sensemaking jobs.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ..canonical.episode_intelligence import plan_episode_intelligence
from ..core.logger import get_logger
from ..models.audit_event import AuditEvent
from ..models.conversation import (
    Conversation,
    ConversationCitation,
    ConversationMessage,
)
from ..models.sensemaking_candidate import SensemakingCandidate
from ..models.sensemaking_job import SensemakingJob
from ..models.user import User
from ..settings.registry import effective as setting_effective
from .anthropic_client import call_with_tool
from .egress import LlmEgressDenied
from .prompts import get_registry

log = get_logger("ownchart.llm.episode_intelligence")


def uuid_strings_in(payload: object) -> set[uuid.UUID]:
    """Every UUID-shaped string anywhere in a JSON-like payload.

    The planner payload is the complete evidence the model saw, so this
    is the set of ids an Episode Intelligence answer may cite.
    """
    found: set[uuid.UUID] = set()

    def _walk(v: object) -> None:
        if isinstance(v, dict):
            for x in v.values():
                _walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                _walk(x)
        elif isinstance(v, str) and len(v) == 36:
            try:
                found.add(uuid.UUID(v))
            except ValueError:
                return

    _walk(payload)
    return found


class EpisodeIntelligenceError(RuntimeError):
    pass


async def run_episode_intelligence(
    db: AsyncSession,
    user: User,
    *,
    fact_id: uuid.UUID | None = None,
    episode_id: uuid.UUID | None = None,
    natural_language: str | None = None,
    question: str | None = None,
    prefilled_conversation_id: uuid.UUID | None = None,
    person_record_id: uuid.UUID | None,
    demo_session_id: str | None = None,
) -> dict[str, Any]:
    """Returns a dict with the persisted job_id / conversation_id /
    candidate_id and the rendered structured output. Caller (the
    route) wraps it in a Pydantic response.

    When `prefilled_conversation_id` is supplied, the run reuses that
    existing conversation (and the user message already on it)
    instead of creating a new one. This is the path the async
    POST /api/conversations takes: the route seeds the conversation
    synchronously, returns immediately, and schedules this function
    as a background task. The frontend polls the conversation for
    the assistant message to appear.

    M02 perimeter (Batch 5): `person_record_id` stamps the active
    record onto SensemakingJob, the (possibly-new) Conversation,
    Messages, Candidate, and AuditEvent rows. When prefilled, we
    inherit it from the seeded Conversation so the background path
    can't drift from what the route set.

    ownchart#98: the planner reads only `person_record_id`. With no
    record (none passed and none on the seeded conversation) the run is
    refused rather than reading every record. `demo_session_id` limits
    which demo Events can anchor the run; a seeded conversation's own
    stamp wins over the kwarg.
    """
    now = datetime.now(timezone.utc)
    privacy_mode = await setting_effective(db, user, "ai.privacy_mode")

    job = SensemakingJob(
        user_id=user.id,
        person_record_id=person_record_id,
        job_type="episode_intelligence",
        status="pending",
        privacy_mode=str(privacy_mode) if privacy_mode is not None else "unknown",
        scope={
            "fact_id": str(fact_id) if fact_id else None,
            "episode_id": str(episode_id) if episode_id else None,
            "natural_language": natural_language,
            "question": question,
        },
        started_at=now,
    )
    db.add(job)
    await db.flush()
    db.add(AuditEvent(
        user_id=user.id,
        person_record_id=person_record_id,
        event_type="episode_intelligence_started",
        subject_type="sensemaking_job",
        subject_id=str(job.id),
        detail={"privacy_mode": privacy_mode},
    ))

    if privacy_mode == "off" or not user.phi_consent_granted:
        job.status = "refused"
        job.error = "ai.privacy_mode is off or PHI consent missing"
        job.completed_at = datetime.now(timezone.utc)
        await db.commit()
        return {"job_id": str(job.id), "status": "refused",
                "error": job.error, "candidate": None,
                "conversation_id": None}

    # Load the seeded conversation before planning: its record and demo
    # stamp decide what the planner may read.
    conv: Conversation | None = None
    if prefilled_conversation_id is not None:
        conv = await db.get(Conversation, prefilled_conversation_id)
        if conv is None or conv.user_id != user.id:
            job.status = "failed"
            job.error = "prefilled_conversation_id missing or not owned by user"
            job.completed_at = datetime.now(timezone.utc)
            await db.commit()
            return {"job_id": str(job.id), "status": "failed",
                    "error": job.error, "candidate": None,
                    "conversation_id": None}
        # M02 perimeter: prefer the conversation's record over the
        # caller's kwarg. The seeded conversation is the source of
        # truth for the background path; if a caller passed a
        # different person_record_id, we drift back to the seed.
        if conv.person_record_id is not None:
            person_record_id = conv.person_record_id
            job.person_record_id = person_record_id
        conv_sid = (conv.scope or {}).get("demo_session_id")
        if isinstance(conv_sid, str) and conv_sid:
            demo_session_id = conv_sid

    if person_record_id is None:
        job.status = "refused"
        job.error = "no active person record"
        job.completed_at = now
        await db.commit()
        return {"job_id": str(job.id), "status": "refused",
                "error": "No active record selected.",
                "candidate": None, "conversation_id": None}

    try:
        planner_payload = await plan_episode_intelligence(
            db,
            person_record_id=person_record_id,
            user_id=user.id,
            demo_session_id=demo_session_id,
            fact_id=fact_id,
            episode_id=episode_id,
            natural_language=natural_language,
            now=now,
        )
    except Exception as e:  # noqa: BLE001
        # Planner errors are diagnostic, not user-facing. Save the
        # detail on the job for the audit trail; tell the user
        # gracefully that we couldn't analyze yet.
        log.warning(
            "episode_intelligence_planner_failed",
            error=f"{type(e).__name__}: {e}",
        )
        job.status = "failed"
        job.error = f"planner_error: {type(e).__name__}: {e}"
        job.completed_at = datetime.now(timezone.utc)
        await db.commit()
        return {"job_id": str(job.id), "status": "failed",
                "error": "OwnChart hit an error gathering the evidence for this question. Try a more specific anchor (a fact id) or check the API logs.",
                "candidate": None,
                "conversation_id": None}
    if planner_payload is None:
        # iOS asked us to make "no anchor resolved" a refused-shape
        # response so the client doesn't retry-bounce. Reasoning:
        # 'failed' implies a transient error; 'refused' is a
        # deterministic "we can't answer this with what we have."
        job.status = "refused"
        job.error = "could not resolve an anchor"
        job.completed_at = datetime.now(timezone.utc)
        await db.commit()
        return {"job_id": str(job.id), "status": "refused",
                "error": (
                    "OwnChart couldn't pin this question to a specific event "
                    "on your record. Try linking it to a specific fact "
                    "(open a moment and tap 'Ask about this'), or ingest "
                    "more sources first."
                ),
                "candidate": None,
                "conversation_id": None}

    anchor = planner_payload["anchor"]

    # Conversation handling — either reuse the one the route seeded
    # (async path) or create one now (sync path).
    if conv is not None:
        # Stamp the resolved anchor on the conv so the UI can navigate
        # to the Event later from this conversation.
        scope = dict(conv.scope or {})
        scope["type"] = "fact"
        scope["anchor_fact_id"] = anchor.get("fact_id")
        scope.pop("status", None)
        conv.scope = scope
        if anchor.get("label"):
            conv.title = (anchor.get("label") or conv.title)[:96]
        conv.updated_at = now
        # User message was already written by the seed step. Don't
        # duplicate.
    else:
        conv = Conversation(
            user_id=user.id,
            person_record_id=person_record_id,
            title=(question or anchor.get("label") or "Episode Intelligence")[:96],
            kind="episode_intelligence",
            scope={"type": "fact", "anchor_fact_id": anchor.get("fact_id")},
            created_at=now,
            updated_at=now,
        )
        db.add(conv)
        await db.flush()

        if question:
            db.add(ConversationMessage(
                conversation_id=conv.id,
                user_id=user.id,
                person_record_id=person_record_id,
                role="user",
                content=question,
                created_at=now,
            ))

    preferred = await setting_effective(db, user, "ai.default_provider")
    prompt = get_registry().get("episode_intelligence")
    # Trim the planner payload before sending — wearable windows can
    # be hundreds of metric points each; the LLM only needs the
    # aggregates the planner already computed.
    # Cap at 240k chars (≈ 60k tokens). The 48k cap was a relic of
    # before clinical-note extraction added 200+ same-day facts per
    # Event — at 75kB compact, the body_response section (which the
    # planner appends last) got clipped off, so the LLM hallucinated
    # "no wearable windows returned" even when they were there.
    # Caught 2026-05-14 during the Make-The-Record-Actually-Readable
    # acceptance walk.
    payload_json = json.dumps(planner_payload, default=str)[:240_000]

    # Build input_source_ids defensively — a malformed source_id in the
    # planner payload mustn't blow up the whole call.
    input_source_ids: list[uuid.UUID] = []
    for s in (planner_payload.get("what_happened", {}).get("sources") or []):
        sid = s.get("source_id") if isinstance(s, dict) else None
        if not sid:
            continue
        try:
            input_source_ids.append(uuid.UUID(str(sid)))
        except (TypeError, ValueError):
            continue

    try:
        result = await call_with_tool(
            db, user, prompt,
            user_vars={
                "anchor_fact_id": anchor.get("fact_id") or "?",
                "anchor_label": anchor.get("label") or "?",
                "anchor_date": anchor.get("date_start") or "?",
                "match_confidence": anchor.get("match_confidence") or "?",
                "match_explanation": anchor.get("match_explanation") or "?",
                "planner_json": payload_json,
                "question": (
                    question
                    or "(no explicit question — produce the full structured answer)"
                ),
            },
            purpose="episode_intelligence",
            input_source_ids=input_source_ids,
            person_record_id=person_record_id,
            tool_name="emit_episode_intelligence",
            provider=preferred if isinstance(preferred, str) else None,
            # 9 required structured sections, each often multi-paragraph.
            # The 4096 default was truncating Opus mid-tool-call, leaving
            # only 2–3 keys populated and dumping XML markup into the last
            # completed parameter. Caught 2026-05-13 PM.
            max_tokens=16384,
        )
    except LlmEgressDenied as e:
        # The gate re-checks consent, AI-off, account state and record
        # access at call time. The planner can run for a while after
        # the user was loaded; if any of those changed meanwhile, close
        # the job as refused instead of leaving it pending.
        job.status = "refused"
        job.error = f"ai_refused:{e.code}"
        job.completed_at = datetime.now(UTC)
        await db.commit()
        raise

    job.model_run_id = result.model_run_id
    job.completed_at = datetime.now(timezone.utc)

    structured: dict[str, Any] | None = result.tool_input
    if result.error or not structured:
        job.status = "failed"
        job.error = result.error or "no structured tool output"
        await db.commit()
        return {"job_id": str(job.id), "status": "failed",
                "error": job.error, "candidate": None,
                "conversation_id": str(conv.id)}

    # Safety refusal short-circuit.
    if structured.get("safety_response"):
        job.status = "completed"
        db.add(SensemakingCandidate(
            user_id=user.id,
            person_record_id=person_record_id,
            job_id=job.id,
            candidate_type="safety_response",
            title=None,
            summary_text=structured["safety_response"],
            payload={"raw": structured, "planner": planner_payload},
            claim_label="unknown",
            disposition="pending",
        ))
        db.add(ConversationMessage(
            conversation_id=conv.id,
            user_id=user.id,
            person_record_id=person_record_id,
            role="assistant",
            content=structured["safety_response"],
            provider=result.provider,
            model=result.model,
            prompt_version=prompt.version_tag,
            privacy_mode=str(privacy_mode) if privacy_mode is not None else None,
            model_run_id=result.model_run_id,
            structured_output=structured,
            usage=result.usage,
            created_at=datetime.now(timezone.utc),
        ))
        conv.last_message_at = datetime.now(timezone.utc)
        conv.updated_at = conv.last_message_at
        await db.commit()
        return {"job_id": str(job.id), "status": "completed",
                "candidate": {"safety_response": structured["safety_response"]},
                "conversation_id": str(conv.id)}

    job.status = "completed"

    # Compose the narrative for the conversation transcript.
    # Defensive on two LLM quirks:
    #
    # 1. Section can come back as a dict ({summary, cited_fact_ids}) or
    #    a bare string. AttributeError otherwise.
    # 2. Opus occasionally leaks XML-style parameter wrappers into the
    #    value, like  <parameter name="summary">your record …</parameter>
    #    inside what should be plain prose. Strip them — the parameter
    #    name is already in the section header, the user doesn't need
    #    to see the schema scaffolding.
    import re as _re
    _XML_PARAM_OPEN = _re.compile(r"<parameter\s+name=[\"'][^\"']*[\"']\s*>", _re.IGNORECASE)
    _XML_PARAM_CLOSE = _re.compile(r"</parameter\s*>", _re.IGNORECASE)

    def _strip_xml(s: str) -> str:
        s = _XML_PARAM_OPEN.sub("", s)
        s = _XML_PARAM_CLOSE.sub("", s)
        return s.strip()

    def _section_text(key: str, dict_field: str = "summary") -> str:
        val = structured.get(key)
        if isinstance(val, dict):
            return _strip_xml(str(val.get(dict_field) or ""))
        if isinstance(val, str):
            return _strip_xml(val)
        return ""

    # Narrative shape (post-2026-05-13 directive):
    #   1. short_answer first — directly answers the user.
    #   2. Anchor / "what & where" — compact context.
    #   3. Found vs Missing — explicit, separate, no fabrication.
    #   4. Body response — endurance-aware.
    #   5. Interpretation — humble.
    #   6. Evidence — sources the answer leans on.
    # Each `_section_text` access is defensive against the dict-vs-string
    # shape Opus sometimes returns under schema confusion, and strips
    # any leaked `<parameter name="...">` markers.
    short_answer = _section_text("short_answer")
    anchor_ack = _strip_xml(structured.get("anchor_acknowledgment") or "")
    parts: list[str] = []
    if short_answer:
        parts.append(short_answer)
    if anchor_ack:
        parts.append(f"\n\n_{anchor_ack}_")
    for header, key, dict_field in [
        ("What happened",                "what_happened",         "summary"),
        ("What they did",                "what_they_did",         "translation"),
        ("Meds found",                   "meds_found",            "summary"),
        ("Meds missing",                 "meds_missing",          "summary"),
        ("Body response",                "body_response",         "summary"),
        ("Travel & life context",        "travel_and_life",       "summary"),
        ("Interpretation",               "interpretation",        "summary"),
        ("Evidence",                     "evidence_summary",      "summary"),
    ]:
        body = _section_text(key, dict_field)
        if body:
            parts.append(f"\n\n**{header}**\n{body}")
    narrative = "".join(parts).strip()

    a_msg = ConversationMessage(
        conversation_id=conv.id,
        user_id=user.id,
        person_record_id=person_record_id,
        role="assistant",
        content=narrative,
        provider=result.provider,
        model=result.model,
        prompt_version=prompt.version_tag,
        privacy_mode=str(privacy_mode) if privacy_mode is not None else None,
        model_run_id=result.model_run_id,
        structured_output=structured,
        usage=result.usage,
        created_at=datetime.now(timezone.utc),
    )
    db.add(a_msg)
    await db.flush()

    # Persist citations — only ones that name evidence the planner
    # actually put in front of the model (audit 2026-11-10, item 7: this
    # path used to insert any well-formed UUID). The planner payload is
    # the complete evidence set, so every UUID in it is citable; ids from
    # anywhere else are dropped and counted on the message.
    from .citations import filter_citations
    shown = uuid_strings_in(planner_payload)
    accepted, audit = filter_citations(
        structured.get("citations") or [],
        fact_ids=shown, source_ids=shown, anchor_ids=shown,
    )
    for ord_, c in enumerate(accepted):
        db.add(ConversationCitation(
            message_id=a_msg.id,
            citation_type=c["citation_type"],
            subject_id=uuid.UUID(c["subject_id"]),
            claim_label=c.get("claim_label"),
            excerpt=c.get("excerpt"),
            note=c.get("note"),
            ordinal=ord_,
            created_at=datetime.now(timezone.utc),
        ))
    a_msg.structured_output = {
        **(structured or {}),
        "citations": accepted,
        "citation_audit": audit.as_dict(),
    }

    # Persist a SensemakingCandidate so the user can "Save as Episode."
    # Defend the anchor UUID parse — historically a malformed anchor
    # id 500'd the whole route.
    anchor_fact_uuids: list[uuid.UUID] = []
    anchor_fact_raw = anchor.get("fact_id")
    if isinstance(anchor_fact_raw, str):
        try:
            anchor_fact_uuids.append(uuid.UUID(anchor_fact_raw))
        except (TypeError, ValueError):
            log.warning(
                "episode_intelligence_anchor_uuid_invalid",
                anchor_fact_id=anchor_fact_raw,
            )
    candidate = SensemakingCandidate(
        user_id=user.id,
        person_record_id=person_record_id,
        job_id=job.id,
        candidate_type="episode",
        title=anchor.get("label") or "Episode",
        summary_text=_section_text("what_happened", "summary"),
        payload={
            "planner": planner_payload,
            "structured": structured,
            "follow_up_questions": structured.get("follow_up_questions") or [],
        },
        claim_label="source_backed",
        fact_ids=anchor_fact_uuids,
        disposition="pending",
    )
    db.add(candidate)

    conv.provider = result.provider
    conv.model = result.model
    conv.privacy_mode = str(privacy_mode) if privacy_mode is not None else None
    conv.last_message_at = a_msg.created_at
    conv.updated_at = a_msg.created_at

    db.add(AuditEvent(
        user_id=user.id,
        person_record_id=person_record_id,
        event_type="episode_intelligence_completed",
        subject_type="sensemaking_job",
        subject_id=str(job.id),
        detail={
            "conversation_id": str(conv.id),
            "candidate_id": str(candidate.id),
            "anchor_fact_id": anchor.get("fact_id"),
            "match_confidence": anchor.get("match_confidence"),
        },
    ))
    await db.commit()

    return {
        "job_id": str(job.id),
        "status": "completed",
        "conversation_id": str(conv.id),
        "candidate": {
            "id": str(candidate.id),
            "structured": structured,
            "planner": planner_payload,
        },
    }


# ---------------------------------------------------------------------------
# Async entry point — used by POST /api/conversations to seed an EI
# conversation immediately and schedule the planner+LLM in the
# background. Avoids 60+ second blocking HTTP requests.


async def seed_episode_intelligence_conversation(
    db: AsyncSession,
    user: User,
    *,
    first_message: str,
    extra_scope: dict | None = None,
    person_record_id: uuid.UUID | None = None,
) -> Conversation:
    """Create a kind=episode_intelligence Conversation + its user
    message synchronously. Returns the persisted Conversation (with
    its row id) so the route can include it in the response body
    immediately, before the planner / LLM run.

    The conversation's scope is marked `status: "running"` so the
    frontend knows to show a "OwnChart is reading the record"
    placeholder and poll until the assistant message appears.

    `extra_scope` is shallow-merged on top of the base scope. Used by
    the route in demo mode to stamp the per-visitor session id (see
    core/demo_session.py).

    M02 perimeter (Batch 5): `person_record_id` stamps the active
    record onto the Conversation + its first ConversationMessage so
    the background EI run inherits the scope from the seed row.
    """
    now = datetime.now(timezone.utc)
    scope: dict = {"type": "whole_record", "status": "running"}
    if extra_scope:
        scope.update(extra_scope)
    conv = Conversation(
        user_id=user.id,
        person_record_id=person_record_id,
        title=(first_message or "Episode Intelligence")[:96],
        kind="episode_intelligence",
        scope=scope,
        created_at=now,
        updated_at=now,
    )
    db.add(conv)
    await db.flush()
    db.add(ConversationMessage(
        conversation_id=conv.id,
        user_id=user.id,
        person_record_id=person_record_id,
        role="user",
        content=first_message,
        created_at=now,
    ))
    conv.last_message_at = now
    await db.commit()
    return conv


async def run_episode_intelligence_in_background(
    *,
    conversation_id: uuid.UUID,
    user_id: uuid.UUID,
    natural_language: str,
    person_record_id: uuid.UUID | None = None,
    demo_session_id: str | None = None,
) -> None:
    """Background task entry point. Opens its own SessionLocal —
    callers (FastAPI BackgroundTasks) run this after the response
    has already been sent and the request's DB session is closed.

    On any exception, persists an assistant message with the error
    so the frontend's poll loop terminates and the user sees a
    clear failure instead of a forever-spinner.

    M02 perimeter (Batch 5): the route passes the active record's
    id explicitly. `run_episode_intelligence` will overwrite it
    from the seeded conversation's person_record_id if they differ,
    so the seed is authoritative, and refuses when neither has one.
    """
    from ..core.db import SessionLocal  # local import: avoid cycles
    from ..models.user import User as _User

    async with SessionLocal() as db:
        user = await db.get(_User, user_id)
        if user is None:
            log.warning("ei_background_user_missing", user_id=str(user_id))
            return
        try:
            await run_episode_intelligence(
                db, user,
                natural_language=natural_language,
                question=natural_language,
                prefilled_conversation_id=conversation_id,
                person_record_id=person_record_id,
                demo_session_id=demo_session_id,
            )
        except LlmEgressDenied as e:
            # Refused before anything was sent. Tell the user why in the
            # thread so the poll loop ends; the message is the gate's
            # fixed text, never record content.
            log.warning(
                "ei_background_refused",
                conversation_id=str(conversation_id),
                code=e.code,
            )
            conv = await db.get(Conversation, conversation_id)
            if conv is not None and conv.user_id == user_id:
                scope = dict(conv.scope or {})
                scope["status"] = "refused"
                conv.scope = scope
                db.add(ConversationMessage(
                    conversation_id=conv.id,
                    user_id=user_id,
                    person_record_id=conv.person_record_id,
                    role="assistant",
                    content=f"Nothing was sent to an AI provider. {e.message}",
                    created_at=datetime.now(UTC),
                ))
                conv.last_message_at = datetime.now(UTC)
                await db.commit()
        except Exception as e:  # noqa: BLE001
            log.warning(
                "ei_background_failed",
                conversation_id=str(conversation_id),
                error=f"{type(e).__name__}: {e}",
            )
            # Surface the failure to the user instead of hanging.
            try:
                conv = await db.get(Conversation, conversation_id)
                if conv is not None and conv.user_id == user_id:
                    scope = dict(conv.scope or {})
                    scope["status"] = "failed"
                    conv.scope = scope
                    db.add(ConversationMessage(
                        conversation_id=conv.id,
                        user_id=user_id,
                        # Inherit the conversation's record scope so
                        # the failure message lives where the thread
                        # is filtered (otherwise it stays NULL until
                        # backfill and the thread looks half-empty).
                        person_record_id=conv.person_record_id,
                        role="assistant",
                        content=(
                            "OwnChart hit an error while reading your "
                            "record for this question. The system has "
                            "logged the detail; try a more specific "
                            "anchor, or check back in a moment."
                        ),
                        created_at=datetime.now(timezone.utc),
                    ))
                    conv.last_message_at = datetime.now(timezone.utc)
                    await db.commit()
            except Exception:  # noqa: BLE001
                pass
