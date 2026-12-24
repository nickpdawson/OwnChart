"""One policy check before any data leaves for a model provider.

Every LLM request funnels through `call_with_tool`, which calls
`authorize_egress` first. The audit of 2026-11-10 found the old layout
let PHI reach a provider with consent recorded as false: Home scheduled
insight generation on a cache miss with no consent check, the background
builder reloaded the user without rechecking anything, and the shared
caller logged `consent_state` after the request had already gone out.

The checks, in order (first failure wins):

  1. account disabled
  2. global PHI consent not granted
  3. `ai.privacy_mode` is `off` (or holds a value this code does not know)
  4. the payload is richer than `ai.privacy_mode` allows (ownchart#112)
  5. the acting user holds no active membership on the record in scope

Payload tiers, lowest to highest, and the privacy mode each needs:

  metadata           labels, types, dates           metadata_only and up
  selected_evidence  short excerpts the job needs   selected_evidence and up
  full_source        page images, whole notes       full_source only

A caller may declare its tier; the gate never accepts a declaration
lower than what it can see for itself. Any image, and the purposes in
`FULL_SOURCE_PURPOSES`, are always full_source. Everything else that
declares nothing counts as selected_evidence, so a new call site is
blocked under metadata_only until someone decides it sends only
metadata.

Each check reads the database at call time, not the `User` object the
caller passed in. Sessions use expire_on_commit=False, so a job that
loaded the user before the person withdrew consent or turned AI off
would otherwise keep sending (audit 2026-11-10 acceptance: consent
withdrawn mid-job).

Routes translate `LlmEgressDenied` to HTTP in `main.py`; background jobs
log it and stop. Provider selection is a separate fail-closed step in
`providers/registry.py` so an explicit provider choice can never resolve
to a different recipient.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import NoReturn

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logger import get_logger
from ..models.membership import Membership
from ..models.user import User
from ..settings.registry import effective

log = get_logger("ownchart.llm.egress")


class LlmEgressDenied(Exception):
    """Refused before any request left the host.

    `code` is stable for clients: account_disabled, phi_consent_required,
    ai_off, privacy_mode_blocks_payload, record_access_revoked.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


PAYLOAD_TIERS: tuple[str, ...] = ("metadata", "selected_evidence", "full_source")
_TIER_RANK: dict[str, int] = {t: i for i, t in enumerate(PAYLOAD_TIERS)}

# The highest payload tier each privacy mode allows. `off` is absent on
# purpose: it allows nothing, and so does any value not listed here.
_MODE_MAX_TIER: dict[str, str] = {
    "metadata_only": "metadata",
    "selected_evidence": "selected_evidence",
    "full_source": "full_source",
}

# Purposes whose prompt carries a whole document. The vision purposes
# also send an image, which alone makes a call full_source.
FULL_SOURCE_PURPOSES: frozenset[str] = frozenset({
    "extract_fax_vision",
    "personal_photo_vision",
    "extract_clinical_note",
})

_TIER_WORDS: dict[str, str] = {
    "selected_evidence": "excerpts from your records",
    "full_source": "whole documents or images",
}
_MODE_WORDS: dict[str, str] = {
    "metadata_only": "Metadata only",
    "selected_evidence": "Selected evidence",
}


def required_payload_tier(
    purpose: str, *, has_image: bool = False, declared: str | None = None,
) -> str:
    """The payload tier a call needs, never lower than what it carries.

    Raises ValueError for a declared tier that is not one of
    PAYLOAD_TIERS, so a typo fails in tests instead of at the gate.
    """
    if declared is not None and declared not in _TIER_RANK:
        raise ValueError(f"unknown payload tier: {declared!r}")
    if has_image or purpose in FULL_SOURCE_PURPOSES:
        return "full_source"
    return declared or "selected_evidence"


@dataclass(frozen=True)
class EgressDecision:
    privacy_mode: str
    payload_tier: str = "selected_evidence"


async def record_membership_active(
    db: AsyncSession, user: User, person_record_id: uuid.UUID,
) -> bool:
    row = (await db.execute(
        select(Membership.id)
        .where(Membership.user_id == user.id)
        .where(Membership.person_record_id == person_record_id)
        .where(Membership.revoked_at.is_(None))
        .limit(1)
    )).scalar_one_or_none()
    return row is not None


async def authorize_egress(
    db: AsyncSession,
    user: User | None,
    *,
    person_record_id: uuid.UUID | None,
    purpose: str,
    payload_tier: str | None = None,
    has_image: bool = False,
) -> EgressDecision:
    tier = required_payload_tier(
        purpose, has_image=has_image, declared=payload_tier,
    )
    if user is None:
        raise LlmEgressDenied("no_user", "No acting user for this AI request.")
    current = await _current_user(db, user)
    if current is None:
        _refuse("no_user", purpose, "No acting user for this AI request.")
    user = current
    if getattr(user, "disabled", False):
        _refuse("account_disabled", purpose, "This account is disabled.")
    if not getattr(user, "phi_consent_granted", False):
        _refuse(
            "phi_consent_required", purpose,
            "This action would send health information to an AI provider. "
            "Enable AI in Settings to continue.",
        )
    privacy_mode = await effective(db, user, "ai.privacy_mode", fresh=True)
    # Fail closed: `off`, a legacy boolean false (registry.yaml once
    # parsed an unquoted `off` as False, ownchart#113), None, or any
    # value this code does not know all mean nothing leaves.
    max_tier = (
        _MODE_MAX_TIER.get(privacy_mode) if isinstance(privacy_mode, str) else None
    )
    if max_tier is None:
        _refuse(
            "ai_off", purpose,
            "AI is turned off for this account (LLM privacy mode is Off). "
            "Change it in Settings to continue.",
        )
    if _TIER_RANK[tier] > _TIER_RANK[max_tier]:
        _refuse(
            "privacy_mode_blocks_payload", purpose,
            f"This action would send {_TIER_WORDS[tier]} to an AI provider, "
            f"but your LLM privacy mode is {_MODE_WORDS[privacy_mode]}. "
            "Nothing was sent. To allow it, change LLM privacy mode in "
            "Settings.",
            tier=tier, privacy_mode=privacy_mode,
        )
    if person_record_id is not None:
        if not await record_membership_active(db, user, person_record_id):
            _refuse(
                "record_access_revoked", purpose,
                "You no longer have access to this record, so nothing from "
                "it can be sent to an AI provider.",
            )
    return EgressDecision(privacy_mode=privacy_mode, payload_tier=tier)


async def _current_user(db: AsyncSession, user: User) -> User | None:
    """The acting user's row as the database holds it now.

    populate_existing overwrites the copy this session already holds,
    so the caller's object reflects the refusal too. None when the row
    is gone. An object that never came from the database (a transient
    or synthetic actor) has no row to reload and is checked as given.
    """
    state = sa_inspect(user, raiseerr=False)
    if state is None or not state.has_identity:
        return user
    return (await db.execute(
        select(User)
        .where(User.id == user.id)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()


def _refuse(code: str, purpose: str, message: str, **extra: str) -> NoReturn:
    log.warning("llm_egress_denied", code=code, purpose=purpose, **extra)
    raise LlmEgressDenied(code, message)
