"""Public LLM call entrypoint — dispatches through the provider registry.

Historically this module owned the Anthropic SDK wrapper directly.
After the docs/10 multi-provider refactor (2026-05-11 PM), the
Anthropic specifics moved to `providers/anthropic_provider.py` and
this file is a thin orchestration layer:

  1. Resolve the provider (preferred → fallback chain).
  2. Build the provider-neutral `LlmRequest`.
  3. Call the provider; catch errors.
  4. Write the `ModelRun` audit row regardless of outcome.

Public signature (`call_with_tool`) is unchanged so existing callers
(relabel, sensemaking, dossier_brief, ask) keep working. The new
`provider` kwarg lets a caller pin to a specific provider; without
it the registry picks the default.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.crypto import TokenCryptoError, decrypt_str
from ..core.logger import get_logger
from ..models.llm_provider_credential import LlmProviderCredential
from ..models.model_run import ModelRun
from ..models.user import User
from ..settings.registry import effective as setting_effective
from .budget import (
    RESERVATION_KEY,
    STATE_SETTLED,
    BudgetReservation,
    enforce_monthly_ceiling,
    estimate_reservation_usd,
    finish_reservation,
)
from .egress import authorize_egress
from .pricing import estimate_cost_usd
from .prompts import Prompt
from .providers import (
    LlmRequest,
    ProviderUnavailable,
)
from .providers import (
    resolve as resolve_provider,
)

log = get_logger("ownchart.llm")


@dataclass
class LlmCallResult:
    model_run_id: uuid.UUID
    tool_input: dict[str, Any] | None
    raw_text: str | None
    stop_reason: str | None
    usage: dict[str, Any]
    error: str | None
    # New 2026-05-11: provider/model actually used. Lets callers
    # persist these on conversation_messages without re-deriving.
    provider: str | None = None
    model: str | None = None


def _hash_payload(p: Any) -> str:
    return hashlib.sha256(json.dumps(p, sort_keys=True, default=str).encode()).hexdigest()


async def _user_credential_providers(db: AsyncSession, user: User) -> frozenset[str]:
    """Providers the user holds a live api_key credential for."""
    rows = (await db.execute(
        select(LlmProviderCredential.provider)
        .where(LlmProviderCredential.user_id == user.id)
        .where(LlmProviderCredential.auth_kind == "api_key")
        .where(LlmProviderCredential.revoked_at.is_(None))
    )).scalars().all()
    return frozenset(str(r) for r in rows)


# Provider exception text is not PHI-free: a 400 from a vendor can echo
# the request, which carried record excerpts. Persist and log only the
# exception class, an HTTP status when present, and a coarse hint; the
# raw text goes to the debug log only.
_ERROR_HINTS: tuple[tuple[str, str], ...] = (
    ("rate", "rate_limited"),
    ("overload", "overloaded"),
    ("timeout", "timeout"),
    ("timed out", "timeout"),
    ("authentication", "authentication"),
    ("invalid_api_key", "authentication"),
    ("api key", "authentication"),
    ("permission", "permission"),
    ("not_found", "not_found"),
    ("context", "context_length"),
    ("too long", "context_length"),
    ("invalid_request", "invalid_request"),
    ("connect", "connection"),
)


def _safe_error(e: BaseException) -> str:
    parts = [type(e).__name__]
    status_code = getattr(e, "status_code", None)
    if isinstance(status_code, int):
        parts.append(f"http_{status_code}")
    msg = str(e).lower()
    for needle, hint in _ERROR_HINTS:
        if needle in msg:
            parts.append(hint)
            break
    return " ".join(parts)


async def _resolve_user_api_key(
    db: AsyncSession, user: User, provider_key: str,
) -> tuple[str | None, uuid.UUID | None]:
    """Look up the user's non-revoked api_key credential for `provider_key`.

    Returns (plaintext_key, credential_id) when one exists and decrypts
    cleanly. Returns (None, None) when the user has no row, has only a
    revoked row, or the row's secret can't be decrypted (logged + audit
    suppressed; caller falls back to the deployment default key).
    """
    row = (await db.execute(
        select(LlmProviderCredential)
        .where(LlmProviderCredential.user_id == user.id)
        .where(LlmProviderCredential.provider == provider_key)
        .where(LlmProviderCredential.auth_kind == "api_key")
        .where(LlmProviderCredential.revoked_at.is_(None))
        .order_by(LlmProviderCredential.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    if row is None or row.encrypted_secret is None:
        return None, None
    try:
        plaintext = decrypt_str(row.encrypted_secret)
    except TokenCryptoError as e:
        log.warning("byok_decrypt_failed",
                    provider=provider_key, credential_id=str(row.id),
                    error=str(e))
        return None, None
    if not plaintext:
        return None, None
    return plaintext, row.id


# Strong references to in-flight reservation cleanups; the event loop
# only keeps weak ones.
_cleanup_tasks: set[asyncio.Task[None]] = set()


async def _finish_shielded(
    reservation: BudgetReservation, *, cost_usd: float, error: str,
) -> None:
    """Run ``finish_reservation`` so a repeated cancellation cannot stop it.

    anyio (Starlette's middleware task group) re-cancels on every await
    once a scope is cancelled, so a plain await in ``finally`` would die
    on its first database round trip and leave the row reserved until the
    TTL. The cleanup runs as its own task; if this await is cancelled
    again, the task still finishes.
    """
    task = asyncio.ensure_future(
        finish_reservation(reservation, cost_usd=cost_usd, error=error),
    )
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        pass  # the caller is already unwinding with its own exception


async def call_with_tool(
    db: AsyncSession,
    user: User,
    prompt: Prompt,
    *,
    user_vars: dict[str, Any],
    purpose: str,
    input_source_ids: list[uuid.UUID] | None = None,
    person_record_id: uuid.UUID | None = None,
    tool_name: str | None = None,
    image_b64: str | None = None,
    image_media_type: str | None = None,
    max_tokens: int = 4096,
    provider: str | None = None,
    payload_tier: str | None = None,
) -> LlmCallResult:
    """Call an LLM with optional tool-use enforcement and one image input.

    `tool_name` (when set) MUST match a tool defined in the prompt YAML;
    the provider will force structured emission via that tool.

    `provider` (optional) pins to a specific provider key. When it is
    None, the acting user's `ai.default_provider` setting decides, so
    every call site honors that choice without passing it (ownchart#118).
    A named provider is binding either way: unconfigured raises
    ProviderUnavailable instead of falling back. Only `auto` walks the
    registry chain (anthropic → openai → local_echo).

    `payload_tier` (optional) is what the payload carries: `metadata`,
    `selected_evidence` or `full_source` (see `llm/egress.py`). Any
    image, and whole-document purposes, are full_source whatever is
    declared; an undeclared call counts as selected_evidence.

    `person_record_id` (optional) is the active record at call time. It
    is stamped on the ModelRun for attribution; pass it where a record
    is in scope (route ctx / worker job / source row). Runs with no
    record (system/none) leave it null.

    Before any BILLED call, the acting user's monthly spend ceiling is
    enforced (`ai.monthly_spend_ceiling_usd`); over budget raises
    `MonthlyBudgetExceeded` (402). On Postgres an admitted call first
    commits its ModelRun as a budget reservation, then settles that row
    with the real cost (see `llm/budget.py`). The free local_echo path is
    never checked. Every completed run is stamped with the acting `user_id`,
    `person_record_id`, and an `estimated_cost_usd` derived from usage.
    """
    # Policy first, before anything is rendered or resolved: disabled
    # account, no PHI consent, AI turned off, or no active membership on
    # the record in scope all stop here. Raises LlmEgressDenied. This is
    # the single egress boundary; callers may pre-check for a friendlier
    # UI but must not rely on their own checks.
    await authorize_egress(
        db, user, person_record_id=person_record_id, purpose=purpose,
        payload_tier=payload_tier, has_image=bool(image_b64),
    )

    if provider is None:
        # Read fresh: a long-lived job session must see a provider
        # change made after it loaded the setting.
        preferred = await setting_effective(
            db, user, "ai.default_provider", fresh=True,
        )
        if isinstance(preferred, str):
            provider = preferred

    rendered_user = prompt.render(**user_vars)

    content: list[dict[str, Any]] = []
    if image_b64 and image_media_type:
        content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": image_media_type,
                    "data": image_b64,
                },
            }
        )
    content.append({"type": "text", "text": rendered_user})

    # Fail-closed: an explicit provider that is unknown or unconfigured
    # raises ProviderUnavailable here instead of quietly selecting a
    # different recipient. Only `auto`/None walks the fallback chain.
    # A user's own key (BYOK) makes a provider configured for them even
    # when the deployment has no key, so retry resolution with the set
    # of providers they hold credentials for before giving up.
    try:
        selected = resolve_provider(provider)
    except ProviderUnavailable:
        byok_keys = await _user_credential_providers(db, user)
        if not byok_keys:
            raise
        selected = resolve_provider(provider, extra_configured=byok_keys)
    # `local_echo` is the free, no-external-call fallback. Every other
    # provider makes a real, billed request — that's the line the
    # monthly ceiling and cost stamping care about.
    billed = selected.key != "local_echo"

    # BYOK: prefer the user's stored, non-revoked api_key credential
    # for this provider. Falls back to the deployment default key
    # (env var) when the user has no row. Decryption only at call time,
    # plaintext never persisted.
    user_key, user_credential_id = await _resolve_user_api_key(
        db, user, selected.key,
    )

    request = LlmRequest(
        model=prompt.model,
        system=prompt.system,
        messages=[{"role": "user", "content": content}],
        tools=prompt.tools,
        tool_choice=tool_name,
        max_tokens=max_tokens,
        api_key_override=user_key,
    )
    input_hash = _hash_payload({
        "model": request.model, "system": request.system,
        "messages": request.messages, "tools": request.tools,
        "tool_choice": request.tool_choice,
    })

    # Receipt: exactly which prompt text and which recipient. The
    # version tag alone cannot prove the text; the file hash can. Known
    # before the call, so a reservation row already carries it.
    receipt: dict[str, Any] = {
        "prompt_sha256": getattr(prompt, "content_sha256", None),
        "prompt_file": getattr(prompt, "source_file", None),
        "provider_key": selected.key,
        "requested_model": prompt.model,
    }
    # Stamp which credential was billed so cost can be attributed
    # per-user without exposing the key. Audit-only; doesn't change
    # behavior.
    if user_credential_id is not None:
        receipt["billed_credential_id"] = str(user_credential_id)
        receipt["billed_to"] = "user_byok"
    elif billed:
        receipt["billed_to"] = "deployment_default"
    else:
        receipt["billed_to"] = "local_echo"

    run = ModelRun(
        id=uuid.uuid4(),
        provider=selected.key,
        model=prompt.model,
        purpose=purpose,
        user_id=user.id if user is not None else None,
        input_source_ids=list(input_source_ids or []),
        input_hash=input_hash,
        prompt_version=prompt.version_tag,
        consent_state=user.phi_consent_granted,
        usage=dict(receipt),
    )

    # Monthly ceiling (Batch B), reserved atomically (ownchart#31).
    # Enforced here, the single choke point every LLM call funnels
    # through, so no route or worker can bypass it. Only the billed path
    # is checked; the free local_echo path is never blocked. Over budget
    # raises MonthlyBudgetExceeded (402) BEFORE any request leaves the
    # host, and nothing is written for the refusal. An admitted call on
    # Postgres comes back with a committed reservation row (`run`'s id)
    # that is settled below or closed by `finish_reservation`.
    reservation: BudgetReservation | None = None
    if billed:
        reservation = await enforce_monthly_ceiling(
            db, user,
            run=run,
            estimate_usd=estimate_reservation_usd(
                prompt.model,
                input_chars=(
                    len(prompt.system or "") + len(rendered_user)
                    + len(json.dumps(prompt.tools or [], default=str))
                ),
                image_count=1 if image_b64 and image_media_type else 0,
                max_tokens=max_tokens,
            ),
        )

    err: str | None = None
    abort: str | None = None
    tool_input: dict[str, Any] | None = None
    raw_text: str | None = None
    stop_reason: str | None = None
    usage: dict[str, Any] = {}
    output_hash = None
    cost = 0.0
    settled = False
    started = time.monotonic()
    try:
        try:
            resp = await selected.call(request)
            tool_input = resp.tool_input
            raw_text = resp.raw_text
            stop_reason = resp.stop_reason
            usage = dict(resp.usage or {})
            if stop_reason is not None:
                usage["stop_reason"] = stop_reason
            output_hash = _hash_payload({"tool_input": tool_input, "raw_text": raw_text})
        except ProviderUnavailable as e:
            err = _safe_error(e)
            usage = {"latency_ms": int((time.monotonic() - started) * 1000)}
            log.warning("llm_provider_unavailable", purpose=purpose,
                        provider=selected.key, error=err)
            log.debug("llm_error_detail", purpose=purpose, detail=str(e)[:500])
        except Exception as e:  # noqa: BLE001
            err = _safe_error(e)
            usage = {"latency_ms": int((time.monotonic() - started) * 1000)}
            log.warning("llm_call_failed", purpose=purpose,
                        provider=selected.key, error=err)
            log.debug("llm_error_detail", purpose=purpose, detail=str(e)[:500])

        usage.update(receipt)

        # Cost attribution (Batch B). The free local_echo path is $0 even
        # though prompt.model is a priced model id — only real external
        # calls count toward the ceiling and /usage totals.
        cost = estimate_cost_usd(prompt.model, usage) if billed else 0.0

        if reservation is not None:
            usage[RESERVATION_KEY] = {
                "state": STATE_SETTLED,
                "reserved_usd": reservation.reserved_usd,
            }
            # The reservation row was committed on another connection;
            # load it here so the settlement rides the caller's commit.
            reserved_row = await db.get(ModelRun, reservation.run_id)
            if reserved_row is not None:
                run = reserved_row
            else:
                db.add(run)
        else:
            db.add(run)
        run.person_record_id = person_record_id
        run.estimated_cost_usd = cost  # type: ignore[assignment]
        run.output_hash = output_hash
        run.usage = usage
        run.error = err

        # Touch last_used_at when a BYOK credential was actually used
        # (regardless of success — even a failed call indicates the key
        # was attempted, which is what Settings UI shows the user).
        if user_credential_id is not None:
            cred = await db.get(LlmProviderCredential, user_credential_id)
            if cred is not None and cred.revoked_at is None:
                cred.last_used_at = datetime.now(UTC)
        await db.commit()
        settled = True
    except BaseException as e:
        abort = type(e).__name__
        raise
    finally:
        # The call raised or was cancelled after the reservation was
        # committed, or the caller's commit failed. Close the row on its
        # own connection: the provider's cost if it answered, else $0.
        if reservation is not None and not settled:
            await _finish_shielded(
                reservation, cost_usd=cost, error=err or f"aborted {abort or ''}".strip(),
            )

    return LlmCallResult(
        model_run_id=run.id,
        tool_input=tool_input,
        raw_text=raw_text,
        stop_reason=stop_reason,
        usage=usage,
        error=err,
        provider=selected.key,
        model=prompt.model,
    )
