"""Invitation lifecycle — FU-MULTITENANT-ONBOARDING.

Five endpoints, scoped to the Beta 1 use case "owner creates a
single-use invite, copies the URL out of band, invitee registers."

  POST   /api/invitations           Owner creates invite. Returns
                                    the raw URL ONCE.
  GET    /api/invitations           List invites the caller created
                                    OR that target records the
                                    caller owns.
  DELETE /api/invitations/{id}      Revoke an invite (creator or
                                    record owner). Idempotent.
  POST   /api/invitations/preview   UNAUTH. Takes the token in the
                                    JSON body and returns the invite
                                    shape for the accept page. LINK-01:
                                    body-not-query so the token never
                                    lands in access logs.
  GET    /api/invitations/preview   RETIRED (#126). Always 410; the
                                    query-string token leaked into
                                    access logs.
  GET    /api/invitations/records/{record_id}/members
                                    Owner-only. Active members of a
                                    record (#117).
  DELETE /api/invitations/records/{record_id}/members/{membership_id}
                                    Owner-only. Revoke a membership;
                                    never the last owner, never
                                    yourself (#117).

The member routes live on this router because it already owns record
sharing, and main.py mounts it at /api/invitations.

Acceptance happens in `routes/auth.py::register` — the register
route consumes `invite_token` and runs the membership/record
creation transaction. That keeps "make user, mark invite used,
create membership" in one SQL transaction.

PM resolution (2026-05-22) lockings reflected here:
  - No standalone "Add person record" path. Every new record
    flows through an invitation with `create_new_record=true`.
  - When `create_new_record=true`, role MUST be 'owner' (the
    invitee owns the new record they're about to create). The
    schema CHECK enforces this; the route layer rejects earlier
    with a clear 422.
  - Expiry presets: 24h / 7d / 30d at creation. Default 7d.
  - No outbound email — the owner copies the URL out of band.
  - Email binding is the verification; the register route checks
    case-insensitive equality on accept.
  - No rate limit in Beta 1.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.agreements import record_agreement_acceptance
from ..core.app_config import get_app_config
from ..core.auth_context import AuthContext, get_auth_context
from ..core.config import get_settings
from ..core.db import get_session
from ..core.device_auth import (
    get_user_from_device_token_or_session as get_current_user,
)
from ..core.email import is_smtp_configured, send_invitation_email
from ..core.logger import get_logger
from ..core.rate_limit import enforce_rate_limit
from ..core.security import (
    generate_invite_token,
    hash_invite_token,
    invite_lookup_prefix,
)
from ..models.audit_event import AuditEvent
from ..models.invitation import Invitation
from ..models.membership import Membership, role_rank
from ..models.person_record import PersonRecord
from ..models.user import User
from .auth import _consume_invite

router = APIRouter()
log = get_logger("ownchart.routes.invitations")


# ---------------------------------------------------------------------------
# Request / response shapes


_TARGET_KIND = Literal["existing_record", "new_record"]
_EXPIRY_PRESETS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
_INVITE_EXPIRY_NOTES: dict[str, str] = {
    "24h": "This invitation expires in 24 hours.",
    "7d": "This invitation expires in 7 days.",
    "30d": "This invitation expires in 30 days.",
}


class CreateInviteRequest(BaseModel):
    """Body of `POST /api/invitations`.

    `target_kind` switches between the two invite shapes:
      - "existing_record": `target_person_record_id` required; role
        is the caller's choice from the membership role enum.
      - "new_record": `target_person_record_id` MUST be null; role
        is locked to 'owner'. Optional `proposed_record_name`
        pre-fills the form the invitee sees.
    """
    invited_email: EmailStr
    target_kind: _TARGET_KIND
    target_person_record_id: uuid.UUID | None = None
    proposed_record_name: str | None = Field(default=None, max_length=255)
    role: Literal["viewer", "caregiver", "owner"]
    expiry_preset: Literal["24h", "7d", "30d"] = "7d"


class InviteOut(BaseModel):
    """Shape returned by list / single-item endpoints. Never carries
    the raw token — that's only ever in the create response."""
    id: str
    invited_email: str
    target_kind: _TARGET_KIND
    target_person_record_id: str | None
    target_display_name: str | None
    proposed_record_name: str | None
    role: str
    expires_at: datetime
    created_at: datetime
    created_by_user_id: str
    accepted_at: datetime | None
    accepted_by_user_id: str | None
    revoked_at: datetime | None
    status: Literal["active", "accepted", "revoked", "expired"]


class CreateInviteResponse(InviteOut):
    """Returned ONCE on `POST /api/invitations`. The `invite_url` is
    the raw token-bearing URL the owner copies out of band. After
    the response is delivered, the URL is unrecoverable — the DB
    stores only the hash.
    """
    invite_url: str


class InvitePreviewResponse(BaseModel):
    """Public-facing preview for the accept page (P0-4 hardened).

    Unauthenticated, so it reveals the MINIMUM: a MASKED invited email
    (enough for the real invitee to recognize their own address, not enough
    to hand an attacker the full address), the granted role, whether the
    invite creates a new record vs joins a shared one, and the expiry. It
    deliberately does NOT expose the record's display name, the proposed
    person name, the inviter's identity, or the raw token — those are
    person/record labels that must not leak before the accepter has proven
    they are entitled to the membership (authenticated + email match)."""
    invited_email_masked: str
    role: str
    target_kind: _TARGET_KIND
    expires_at: datetime


def mask_email(email: str) -> str:
    """Mask an email for an unauthenticated preview: ``nick@example.com`` →
    ``n***@e***.com``.

    Reveals the first character of the local part and of the domain name,
    plus the public TLD suffix, and nothing else. Pure + total: any
    malformed input collapses to a fully-masked ``***`` rather than raising
    or echoing the raw value. Deterministic so it's unit-testable.
    """
    raw = (email or "").strip()
    if "@" not in raw:
        return "***"
    local, _, domain = raw.partition("@")
    local_masked = (local[0] + "***") if local else "***"
    if not domain:
        return f"{local_masked}@***"
    if "." in domain:
        name, _, tld = domain.rpartition(".")
        name_masked = (name[0] + "***") if name else "***"
        return f"{local_masked}@{name_masked}.{tld}"
    return f"{local_masked}@{(domain[0] + '***') if domain else '***'}"


class PreviewInviteRequest(BaseModel):
    """Body of `POST /api/invitations/preview` (LINK-01).

    Carries the raw invite token in the JSON body instead of the URL
    query string, so the token can't be captured by reverse-proxy or
    web-server access logs the way a `?token=...` GET is. The response
    shape and 410 no-state-leak behavior are identical to the GET
    variant it supersedes."""
    token: str


# ---------------------------------------------------------------------------
# Pure-function helpers


def _classify_invite_state(
    invite: Invitation, *, now: datetime | None = None,
) -> Literal["active", "accepted", "revoked", "expired"]:
    n = now or datetime.now(UTC)
    if invite.accepted_at is not None:
        return "accepted"
    if invite.revoked_at is not None:
        return "revoked"
    if invite.expires_at <= n:
        return "expired"
    return "active"


def _to_invite_out(
    invite: Invitation,
    target_record: PersonRecord | None,
) -> InviteOut:
    return InviteOut(
        id=str(invite.id),
        invited_email=invite.invited_email,
        target_kind=(
            "new_record" if invite.create_new_record else "existing_record"
        ),
        target_person_record_id=(
            str(invite.target_person_record_id)
            if invite.target_person_record_id else None
        ),
        target_display_name=(
            target_record.display_name if target_record else None
        ),
        proposed_record_name=invite.proposed_record_name,
        role=invite.role,
        expires_at=invite.expires_at,
        created_at=invite.created_at,
        created_by_user_id=str(invite.created_by_user_id),
        accepted_at=invite.accepted_at,
        accepted_by_user_id=(
            str(invite.accepted_by_user_id)
            if invite.accepted_by_user_id else None
        ),
        revoked_at=invite.revoked_at,
        status=_classify_invite_state(invite),
    )


def _compute_invite_url(
    request: Request, token: str, public_base_url: str | None,
) -> str:
    """Compose the URL the invitee opens. Prefers OWNCHART_PUBLIC_BASE_URL
    (operator-configured) over the request origin so the URL is
    correct even when the owner is on localhost behind a reverse
    proxy. Falls back to scheme://host from the request when the
    config isn't set."""
    base = (public_base_url or "").rstrip("/")
    if not base:
        # request.base_url is FastAPI's resolved base — same scheme
        # the owner used to call us, so the invite URL is consistent
        # for them.
        base = str(request.base_url).rstrip("/")
    return f"{base}/invite/{token}"


def classify_authed_accept(
    *,
    create_new_record: bool,
    already_active_member: bool,
) -> Literal["ok", "new_record_for_existing_user", "already_member"]:
    """Decide what an ALREADY-AUTHENTICATED user's invite accept resolves to.

    Runs AFTER the invite has passed token/expiry/email verification
    (`_consume_invite`), so it only decides the two existing-user-specific
    branches:

      - "new_record_for_existing_user": the invite's shape is "create your
        own record", but the caller already has an account. Registration —
        not accept — is the path for that shape. Route maps this to 400.

      - "already_member": the caller already holds an active membership on
        the target record. Route maps this to 409 (idempotency is NOT
        assumed — we surface the conflict so the client can just switch to
        the record it already has).

      - "ok": create the membership on the target record.
    """
    if create_new_record:
        return "new_record_for_existing_user"
    if already_active_member:
        return "already_member"
    return "ok"


async def _user_owns_record(
    db: AsyncSession, user_id: uuid.UUID, record_id: uuid.UUID,
) -> bool:
    row = (await db.execute(
        select(Membership)
        .where(Membership.user_id == user_id)
        .where(Membership.person_record_id == record_id)
        .where(Membership.role == "owner")
        .where(Membership.revoked_at.is_(None))
        .limit(1)
    )).scalar_one_or_none()
    return row is not None


# ---------------------------------------------------------------------------
# POST /api/invitations


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_invitation(
    body: CreateInviteRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> CreateInviteResponse:
    """Owner-issued invite.

    Authorization model:
      - "existing_record" invites require the caller to be `owner`
        of the target record OR `is_instance_admin`.
      - "new_record" invites require the caller to be `is_instance_admin`
        OR `owner` of at least one existing record (i.e. has standing
        in the multi-tenant fabric of this instance). The latter
        gates a non-admin owner from spawning unlimited new records
        for arbitrary people; they at least need to be an owner
        themselves before they can grant ownership to others.

    Email-uniqueness: we don't block duplicate active invites to the
    same email. PM resolution (#6, no rate limit) defers that
    decision; the listing UI surfaces every outstanding invite so
    the owner can revoke stale ones.
    """
    now = datetime.now(UTC)
    invited_email = body.invited_email.lower().strip()

    if body.target_kind == "existing_record":
        if body.target_person_record_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "target_required",
                    "message": (
                        "target_person_record_id is required when "
                        "target_kind='existing_record'."
                    ),
                },
            )
        # Owner-of-target OR admin.
        if not ctx.user.is_instance_admin:
            owns = await _user_owns_record(
                db, ctx.user.id, body.target_person_record_id,
            )
            if not owns:
                # Don't leak whether the record exists — same response
                # as "you don't have access."
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "not_owner_of_record",
                        "message": (
                            "Only owners of this record can invite users to it."
                        ),
                    },
                )
        create_new_record = False
        target_record_id = body.target_person_record_id
        if body.role not in ("viewer", "caregiver", "owner"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "invalid_role", "message": "role invalid"},
            )
    else:
        # new_record path
        if body.target_person_record_id is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "target_xor_violation",
                    "message": (
                        "target_person_record_id must be null when "
                        "target_kind='new_record'."
                    ),
                },
            )
        if body.role != "owner":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "new_record_role_must_be_owner",
                    "message": (
                        "Invites that create a new record can only "
                        "grant 'owner'."
                    ),
                },
            )
        # Caller must be admin or own at least one record.
        if not ctx.user.is_instance_admin:
            owns_any = (await db.execute(
                select(Membership)
                .where(Membership.user_id == ctx.user.id)
                .where(Membership.role == "owner")
                .where(Membership.revoked_at.is_(None))
                .limit(1)
            )).scalar_one_or_none()
            if owns_any is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "not_an_owner",
                        "message": (
                            "Only owners or instance admins can issue "
                            "'create your own record' invites."
                        ),
                    },
                )
        create_new_record = True
        target_record_id = None

    raw_token = generate_invite_token()
    token_hash = hash_invite_token(raw_token)
    lookup_prefix = invite_lookup_prefix(raw_token)
    expires_at = now + _EXPIRY_PRESETS[body.expiry_preset]

    invite = Invitation(
        invited_email=invited_email,
        target_person_record_id=target_record_id,
        create_new_record=create_new_record,
        proposed_record_name=body.proposed_record_name,
        role=body.role,
        token_hash=token_hash,
        token_lookup_prefix=lookup_prefix,
        expires_at=expires_at,
        created_by_user_id=ctx.user.id,
        created_at=now,
    )
    db.add(invite)

    # Audit. Hash the email so the audit log doesn't become a PII
    # mining surface. Person-record scope when we know it; null
    # when create_new_record (the record doesn't exist yet).
    import hashlib
    email_hash = hashlib.sha256(invited_email.encode()).hexdigest()
    db.add(AuditEvent(
        user_id=ctx.user.id,
        person_record_id=target_record_id,
        event_type="invitation_created",
        subject_type="invitation",
        subject_id=str(invite.id),
        detail={
            "invited_email_hash": email_hash,
            "target_kind": body.target_kind,
            "role": body.role,
            "expiry_preset": body.expiry_preset,
        },
    ))
    await db.commit()
    await db.refresh(invite)

    target_record: PersonRecord | None = None
    if target_record_id is not None:
        target_record = await db.get(PersonRecord, target_record_id)

    base_url = None
    try:
        from ..core.config import get_settings
        base_url = get_settings().public_base_url or None
    except Exception:
        base_url = None
    invite_url = _compute_invite_url(request, raw_token, base_url)

    # Best-effort email delivery on top of the always-returned URL. When SMTP
    # is unconfigured this no-ops (self-hoster copies the URL by hand); when a
    # send fails we log and continue so a flaky MTA never fails invite
    # creation. The raw URL in the response is the authoritative fallback.
    if is_smtp_configured():
        try:
            await send_invitation_email(
                to=invited_email,
                invite_url=invite_url,
                role=body.role,
                expiry_note=_INVITE_EXPIRY_NOTES[body.expiry_preset],
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "invitation_email_failed",
                error=f"{type(exc).__name__}: {exc}",
            )

    out = _to_invite_out(invite, target_record)
    return CreateInviteResponse(**out.model_dump(), invite_url=invite_url)


# ---------------------------------------------------------------------------
# GET /api/invitations


@router.get("")
async def list_invitations(
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[InviteOut]:
    """List invites visible to the caller.

    Visibility model: callers see
      - invites they created themselves, AND
      - invites targeting records they own.

    Instance admins additionally see all invites in the system.

    Ordering: most-recently-created first.
    """
    # Memberships where caller is owner.
    owned_ids_q = (
        select(Membership.person_record_id)
        .where(Membership.user_id == ctx.user.id)
        .where(Membership.role == "owner")
        .where(Membership.revoked_at.is_(None))
    )

    if ctx.user.is_instance_admin:
        q = select(Invitation).order_by(Invitation.created_at.desc())
    else:
        q = (
            select(Invitation)
            .where(
                or_(
                    Invitation.created_by_user_id == ctx.user.id,
                    Invitation.target_person_record_id.in_(owned_ids_q),
                )
            )
            .order_by(Invitation.created_at.desc())
        )

    rows = (await db.execute(q)).scalars().all()
    # Bulk-load target records for display_name in one query.
    target_ids = {
        r.target_person_record_id for r in rows
        if r.target_person_record_id is not None
    }
    targets: dict[uuid.UUID, PersonRecord] = {}
    if target_ids:
        target_rows = (await db.execute(
            select(PersonRecord).where(PersonRecord.id.in_(target_ids))
        )).scalars().all()
        targets = {t.id: t for t in target_rows}
    return [
        _to_invite_out(r, targets.get(r.target_person_record_id))
        for r in rows
    ]


# ---------------------------------------------------------------------------
# DELETE /api/invitations/{id}


@router.delete("/{invitation_id}")
async def revoke_invitation(
    invitation_id: uuid.UUID,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Revoke an invite. Idempotent — revoking an already-revoked
    invite returns 200 and leaves the row alone.

    Authorization: caller must be the invite's creator OR an owner
    of the target record OR an instance admin.
    """
    invite = await db.get(Invitation, invitation_id)
    if invite is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "invitation_not_found", "message": "Not found."},
        )

    allowed = False
    if ctx.user.is_instance_admin:
        allowed = True
    elif invite.created_by_user_id == ctx.user.id:
        allowed = True
    elif invite.target_person_record_id is not None:
        if await _user_owns_record(
            db, ctx.user.id, invite.target_person_record_id,
        ):
            allowed = True
    if not allowed:
        # 404 not 403 to avoid leaking invite existence.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "invitation_not_found", "message": "Not found."},
        )

    if invite.accepted_at is not None:
        # Already accepted — nothing to revoke. Return 409 so the UI
        # can show "this invite has already been used."
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "invitation_already_accepted",
                "message": "This invite has already been accepted.",
            },
        )
    if invite.revoked_at is None:
        invite.revoked_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(invite)
    return {"ok": True, "id": str(invite.id), "status": "revoked"}


# ---------------------------------------------------------------------------
# Invite preview  (unauthenticated) — GET (deprecated) + POST (LINK-01)


async def _resolve_invite_preview(
    token: str,
    request: Request,
    db: AsyncSession,
) -> InvitePreviewResponse:
    """Shared preview resolution for the GET and POST variants.

    Looks up by lookup prefix, then verifies the token hash. Returns
    410 Gone for expired / accepted / revoked / unknown invites — the
    SAME response shape regardless, so we don't leak which terminal
    state the invite is in.

    Applies the SAME per-IP `invite_preview` rate-limit bucket for both
    entrypoints. Never echoes the token back, never logs it, never leaks
    the inviter's identity. Only the minimum the invitee needs to
    understand the invite they're about to accept.
    """
    from ..core.security import verify_invite_token

    # HIGH-7: this endpoint is unauthenticated and enumeration-shaped —
    # an attacker can probe token prefixes to find live invites. Throttle
    # per IP with a dedicated (tighter) bucket. No per-identifier
    # dimension: the token itself is the secret and must not seed a
    # counter key. This is the Lapland tenant launch gate's public face.
    _s = get_settings()
    await enforce_rate_limit(
        request,
        bucket="invite_preview",
        max_attempts=_s.rate_limit_invite_preview_max_attempts,
        window_seconds=_s.rate_limit_invite_preview_window_seconds,
    )

    if not token or len(token) < 12:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "code": "invitation_unavailable",
                "message": "This invite is no longer available.",
            },
        )
    prefix = invite_lookup_prefix(token)
    candidates = (await db.execute(
        select(Invitation).where(Invitation.token_lookup_prefix == prefix)
    )).scalars().all()
    invite: Invitation | None = None
    for cand in candidates:
        if verify_invite_token(token, cand.token_hash):
            invite = cand
            break
    if invite is None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "code": "invitation_unavailable",
                "message": "This invite is no longer available.",
            },
        )
    state = _classify_invite_state(invite)
    if state != "active":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "code": "invitation_unavailable",
                "message": "This invite is no longer available.",
            },
        )

    # P0-4: mask the email and omit every record/person label. The record's
    # display name is intentionally NOT looked up here — a pre-auth caller is
    # not entitled to know whose record this is.
    return InvitePreviewResponse(
        invited_email_masked=mask_email(invite.invited_email),
        role=invite.role,
        target_kind=(
            "new_record" if invite.create_new_record else "existing_record"
        ),
        expires_at=invite.expires_at,
    )


@router.post("/preview")
async def preview_invitation_post(
    body: PreviewInviteRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),
) -> InvitePreviewResponse:
    """Public preview for the /invite/[token] accept page (LINK-01).

    The token travels in the JSON body, NOT the URL, so it is never
    written to reverse-proxy / web-server access logs. This is the
    preferred entrypoint; the GET variant below is deprecated.
    """
    return await _resolve_invite_preview(body.token, request, db)


@router.get("/preview", status_code=status.HTTP_410_GONE)
async def preview_invitation_retired() -> None:
    """RETIRED (#126) — use `POST /api/invitations/preview` (LINK-01).

    The GET variant took the token in the query string, which leaked it
    into reverse-proxy and access logs. Web and iOS both use the POST
    body now. The route stays registered so an old client gets a clear
    410 instead of a 405; it never reads the query string, so no token
    is looked up, rate-counted or logged here.
    """
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "code": "endpoint_retired",
            "message": (
                "This preview endpoint was retired. Update the app and "
                "open the invite link again."
            ),
        },
    )


# ---------------------------------------------------------------------------
# Record members  (owner-only)  — #117


class MemberOut(BaseModel):
    """One active membership on a record, as an owner sees it."""
    id: str
    user_id: str
    email: str
    display_name: str | None
    role: str
    granted_at: datetime
    # True for the caller's own membership.
    is_self: bool
    # True for the person whose own record this is (a self record's
    # creator). They cannot be removed from it.
    is_record_subject: bool


def _record_subject_id(record: PersonRecord | None) -> uuid.UUID | None:
    """The user whose own record this is, if it is a self record."""
    if record is None or not record.is_self:
        return None
    return record.created_by_user_id


def _not_owner() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "not_owner_of_record",
            "message": "Only owners of this record can manage who has access.",
        },
    )


@router.get("/records/{record_id}/members")
async def list_record_members(
    record_id: uuid.UUID,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[MemberOut]:
    """Active members of a record the caller owns.

    Any record the caller owns, not only the active one, so Settings ->
    Records can show every shared record on one page. Instance admins
    get no special view: membership lists are the owners' business.
    """
    if not await _user_owns_record(db, ctx.user.id, record_id):
        raise _not_owner()
    record = await db.get(PersonRecord, record_id)
    subject_id = _record_subject_id(record)
    rows = (await db.execute(
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.person_record_id == record_id)
        .where(Membership.revoked_at.is_(None))
        .order_by(Membership.created_at.asc(), Membership.id.asc())
    )).all()
    members = [
        MemberOut(
            id=str(m.id),
            user_id=str(u.id),
            email=u.email,
            display_name=u.display_name,
            role=m.role,
            granted_at=m.accepted_at or m.created_at,
            is_self=u.id == ctx.user.id,
            is_record_subject=u.id == subject_id,
        )
        for m, u in rows
    ]
    # Owners first, then caregivers, then viewers; join order within a role.
    members.sort(key=lambda m: -role_rank(m.role))
    return members


@router.delete("/records/{record_id}/members/{membership_id}")
async def revoke_record_member(
    record_id: uuid.UUID,
    membership_id: uuid.UUID,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """Revoke one membership on a record the caller owns.

    Sets `revoked_at`; the row stays for the audit trail. The revoked
    user loses access on their next request (AuthContext re-checks
    membership every time) and no longer counts as an owner when either
    side deletes their account.

    Pending invitations the revoked member created for this record are
    revoked in the same transaction, so they cannot use one to get back in.

    409 `last_owner` when the target is the record's only active owner,
    409 `cannot_revoke_self` for the caller's own membership,
    409 `record_subject_protected` for the person whose own record this
    is (patient agency: a co-owner cannot lock the patient out), 404 when
    the membership is not an active member of this record.
    """
    # Lock the record's active memberships so two owners revoking each
    # other at once cannot leave the record with no owner.
    active = list((await db.execute(
        select(Membership)
        .where(Membership.person_record_id == record_id)
        .where(Membership.revoked_at.is_(None))
        .order_by(Membership.id)
        .with_for_update()
    )).scalars().all())
    if not any(
        m.user_id == ctx.user.id and m.role == "owner" for m in active
    ):
        raise _not_owner()
    target = next((m for m in active if m.id == membership_id), None)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "membership_not_found",
                "message": "That person is not an active member of this record.",
            },
        )
    owners = [m for m in active if m.role == "owner"]
    if target.role == "owner" and len(owners) <= 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "last_owner",
                "message": "A record must keep at least one owner.",
            },
        )
    if target.user_id == ctx.user.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "cannot_revoke_self",
                "message": (
                    "You can't remove your own access here. Ask another "
                    "owner to remove you."
                ),
            },
        )

    record = await db.get(PersonRecord, record_id)
    if target.user_id == _record_subject_id(record):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "record_subject_protected",
                "message": (
                    "This is their own record. They can't be removed from it."
                ),
            },
        )

    now = datetime.now(UTC)
    target_id, target_role = str(target.id), target.role
    target.revoked_at = now
    pending = await db.execute(
        update(Invitation)
        .where(Invitation.target_person_record_id == record_id)
        .where(Invitation.created_by_user_id == target.user_id)
        .where(Invitation.accepted_at.is_(None))
        .where(Invitation.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    invites_revoked = int(getattr(pending, "rowcount", 0) or 0)
    db.add(AuditEvent(
        user_id=ctx.user.id,
        person_record_id=record_id,
        event_type="membership_revoked",
        subject_type="membership",
        subject_id=target_id,
        detail={
            "revoked_user_id": str(target.user_id),
            "role": target_role,
            "invitations_revoked": invites_revoked,
        },
    ))
    await db.commit()
    log.info(
        "membership_revoked",
        membership_id=target_id,
        person_record_id=str(record_id),
        role=target_role,
    )
    return {"ok": True, "id": target_id, "status": "revoked"}


# ---------------------------------------------------------------------------
# POST /api/invitations/accept  (authenticated)


class AcceptInviteRequest(BaseModel):
    """Body of `POST /api/invitations/accept`.

    An already-authenticated user (iOS deep-link, or web while signed in)
    joins an existing record via an invite. `token` is the raw invite
    token from the deep-link. The optional agreement fields record Art. 9
    consent evidence when a tenant instance sends them (see register)."""
    token: str
    agreement_version: str | None = None
    consent_flags: dict | None = None


class AcceptInviteResponse(BaseModel):
    """The exact contract iOS built against (TENANT_IOS_RECORDS_REPORT §5)."""
    person_record_id: str
    role: str
    display_name: str


@router.post("/accept")
async def accept_invitation(
    body: AcceptInviteRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> AcceptInviteResponse:
    """Authenticated invite acceptance — an existing user joins another
    record (iOS handoff, TENANT_IOS_RECORDS_REPORT §5).

    Registration owns the *new-user* accept path; this owns the case where
    the person is already signed in when they open the invite deep-link.

    Token verification reuses `_consume_invite` verbatim (argon2 hash +
    lookup prefix, `FOR UPDATE` single-use lock, expiry, and email-binding
    against the CALLER's email). The invite is consumed atomically — its
    `accepted_at` / `accepted_by_user_id` are stamped in the same
    transaction as the new membership.

    Guard decisions:
      - A "create your own record" invite (`create_new_record`) is rejected
        with **400** — the user already has an account; that shape belongs
        to registration, not accept.
      - If the caller already holds an active membership on the target
        record, **409 already_a_member** (non-idempotent by choice: the
        client should just switch to the record it already has, rather
        than silently succeed and imply a state change happened).
      - Consumed / expired / revoked / unknown token → **410**; email
        mismatch → **403** (both inherited from `_consume_invite`).

    We do NOT change the caller's `default_person_record_id`: they already
    have records and choose the active one explicitly via the record
    switcher / `X-OwnChart-Person-Record`. Joining a record must not
    silently repoint their default.
    """
    # HIGH-7 / P0-4: throttle the authenticated accept path per IP + per
    # caller so a stolen device token can't be used to grind invite tokens
    # against a signed-in identity.
    _s = get_settings()
    await enforce_rate_limit(
        request,
        bucket="invite_accept",
        max_attempts=_s.rate_limit_auth_max_attempts,
        window_seconds=_s.rate_limit_auth_window_seconds,
        identifier=str(user.id),
    )

    # P0-4 mailbox-ownership gate: on a verification-required instance an
    # existing user must have a verified email before they can join a record.
    # `_consume_invite` already binds the invite to the caller's email, so a
    # verified-and-matching email proves both entitlement and mailbox
    # ownership. Login is already gated on verification, so a web caller here
    # is verified in practice; this closes the device-token path.
    cfg = get_app_config()
    from .auth import verification_is_required
    if verification_is_required(cfg) and not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "email_not_verified",
                "message": (
                    "Verify your email address before joining a shared "
                    "record. Check your inbox for the verification link."
                ),
            },
        )

    now = datetime.now(UTC)

    # Same verification + single-use lock as registration. Binds to the
    # signed-in caller's email, so an invite issued to someone else can't
    # be accepted here (403 invite_email_mismatch from _consume_invite).
    invite = await _consume_invite(
        db, raw_token=body.token, invitee_email=user.email,
    )

    # For an existing record we must know whether the caller is already a
    # member before classifying; a new-record invite has no target to check.
    already_member = False
    if not invite.create_new_record and invite.target_person_record_id is not None:
        already_member = (await db.execute(
            select(Membership)
            .where(Membership.user_id == user.id)
            .where(Membership.person_record_id == invite.target_person_record_id)
            .where(Membership.revoked_at.is_(None))
            .limit(1)
        )).scalar_one_or_none() is not None

    verdict = classify_authed_accept(
        create_new_record=invite.create_new_record,
        already_active_member=already_member,
    )

    if verdict == "new_record_for_existing_user":
        # Do NOT consume the invite — a genuine new user can still use it.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invite_creates_new_record",
                "message": (
                    "This invite creates a new account. You're already "
                    "signed in — it can't be used to add a record to your "
                    "existing account."
                ),
            },
        )
    if verdict == "already_member":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "already_a_member",
                "message": (
                    "You already have access to this record. Switch to it "
                    "instead of accepting the invite again."
                ),
            },
        )

    target_id = invite.target_person_record_id
    assert target_id is not None  # guaranteed: create_new_record is False here
    record = await db.get(PersonRecord, target_id)
    if record is None or record.disconnected_at is not None:
        # The target record was removed/disconnected out from under the
        # invite. Same terminal shape as any other unavailable invite.
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "code": "invitation_unavailable",
                "message": "This invite is no longer available.",
            },
        )

    membership = Membership(
        user_id=user.id,
        person_record_id=target_id,
        role=invite.role,
        invited_by_user_id=invite.created_by_user_id,
        invited_at=invite.created_at,
        accepted_at=now,
        created_at=now,
    )
    db.add(membership)

    invite.accepted_at = now
    invite.accepted_by_user_id = user.id

    import hashlib
    email_hash = hashlib.sha256(invite.invited_email.encode()).hexdigest()
    db.add(AuditEvent(
        user_id=user.id,
        person_record_id=target_id,
        event_type="membership_created",
        subject_type="membership",
        subject_id=str(membership.id),
        detail={
            "role": invite.role,
            "granted_via": "invitation_accept",
            "invitation_id": str(invite.id),
        },
    ))
    db.add(AuditEvent(
        user_id=user.id,
        person_record_id=target_id,
        event_type="invitation_accepted",
        subject_type="invitation",
        subject_id=str(invite.id),
        detail={
            "invited_email_hash": email_hash,
            "role": invite.role,
            "target_kind": "existing_record",
            "accepted_while_authenticated": True,
        },
    ))

    # Art. 9 consent evidence — records a row only when a version was sent.
    await record_agreement_acceptance(
        db,
        user_id=user.id,
        agreement_version=body.agreement_version,
        consent_flags=body.consent_flags,
        context="invite_accept",
        now=now,
    )

    await db.commit()

    # Acceptance receipt to the inviter (P0-4). Best-effort; never fails
    # the accept.
    from .auth import notify_inviter_of_acceptance
    await notify_inviter_of_acceptance(db, invite)

    return AcceptInviteResponse(
        person_record_id=str(target_id),
        role=invite.role,
        display_name=record.display_name,
    )
