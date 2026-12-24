"""Device-pairing endpoints for the native iOS app (PR1).

`/pair` is the one-shot exchange: email + password + device name →
plaintext bearer token (shown exactly once in the response body).
The iOS app stores it in Keychain and uses it as
`Authorization: Bearer <token>` for every subsequent request.

`/tokens` lists the current user's active devices. `/tokens/{id}`
revokes one. Auth on the list/revoke endpoints accepts either the
device bearer token OR the session cookie — a paired phone can
manage its peers, and the web UI can revoke a phone.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.app_config import get_app_config
from ..core.auth_audit import email_hash, record_auth_event
from ..core.config import get_settings
from ..core.db import get_session
from ..core.device_auth import get_user_from_device_token_or_session
from ..core.password_policy import PASSWORD_FIELD_MAX_CHARS
from ..core.rate_limit import RateLimited, enforce_rate_limit
from ..core.security import normalize_email, verify_password
from ..models.device_token import DeviceToken
from ..models.user import User
from .auth import refuse_in_demo_mode, verification_is_required

_settings = get_settings()

router = APIRouter()


class PairRequest(BaseModel):
    email: EmailStr
    password: str = Field(max_length=PASSWORD_FIELD_MAX_CHARS)
    device_name: str


class ServerCapabilities(BaseModel):
    """Bundled with the pair response so the iOS app can feature-flag.

    Mirrors what would otherwise need a separate /api/server-info
    call. Capabilities list grows as endpoints land.
    """

    server_version: str
    healthkit_sync_endpoint: bool
    ask_endpoint: bool
    discover_endpoint: bool


class UserSummary(BaseModel):
    id: str
    email: EmailStr
    phi_consent_granted: bool


class PairResponse(BaseModel):
    token: str  # plaintext, only returned at pairing time
    token_id: str
    user: UserSummary
    server_capabilities: ServerCapabilities


class DeviceTokenReadout(BaseModel):
    id: str
    name: str
    created_at: datetime
    last_used_at: datetime | None
    is_current: bool


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _capabilities() -> ServerCapabilities:
    # Static for V1; expand as features land. The iOS app keys off
    # individual booleans, not the version string.
    return ServerCapabilities(
        server_version="0.1.0",
        healthkit_sync_endpoint=True,
        ask_endpoint=True,
        discover_endpoint=True,
    )


@router.post("/pair", status_code=status.HTTP_201_CREATED)
async def pair_device(
    body: PairRequest,
    request: Request,
    db: AsyncSession = Depends(get_session),
) -> PairResponse:
    """Issue a bearer token for a named device after email/password
    verification. Plaintext token is in the response exactly once.
    """
    # HIGH-7: device pairing is a password-verification endpoint too —
    # throttle it per IP + per email exactly like /login so it isn't a
    # brute-force bypass around the login limiter.
    attempt = {"email_hash": email_hash(body.email), "via": "device_pair"}
    try:
        await enforce_rate_limit(
            request,
            bucket="device_pair",
            max_attempts=_settings.rate_limit_auth_max_attempts,
            window_seconds=_settings.rate_limit_auth_window_seconds,
            identifier=body.email,
        )
    except RateLimited as exc:
        if exc.first_in_window:
            await record_auth_event(
                db, request, event_type="login_rate_limited", detail=attempt,
            )
        raise
    if not body.device_name.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="device_name is required",
        )

    # Same lookup and gates as /api/auth/login (ownchart#120): a
    # differently-cased email still resolves, and a disabled or (where the
    # instance requires it) unverified account cannot mint a bearer token
    # that login would have refused a cookie for. Both gates run after the
    # password check so they reveal nothing to an unauthenticated prober.
    user = (await db.execute(
        select(User).where(func.lower(User.email) == normalize_email(body.email))
    )).scalar_one_or_none()
    if user is None or not verify_password(body.password, user.password_hash):
        # An unknown email costs the caller no argon2 work, so it gets a log
        # line only: a stream of random addresses must not grow audit_events.
        # Failures against a real account are bounded by the per-email limit.
        await record_auth_event(
            db, request, event_type="login_failed",
            user_id=user.id if user else None,
            detail={**attempt, "reason": "invalid_credentials"},
            persist=user is not None,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )
    if getattr(user, "disabled", False):
        await record_auth_event(
            db, request, event_type="login_failed", user_id=user.id,
            detail={**attempt, "reason": "account_disabled"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "account_disabled",
                "message": (
                    "This account has been disabled by the instance "
                    "administrator. Contact them to restore access."
                ),
            },
        )
    if verification_is_required(get_app_config()) and not user.email_verified:
        await record_auth_event(
            db, request, event_type="login_failed", user_id=user.id,
            detail={**attempt, "reason": "email_not_verified"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "email_not_verified",
                "message": (
                    "Verify your email address before signing in. Check your "
                    "inbox for the verification link."
                ),
            },
        )

    # 32 bytes → 43-char URL-safe string, 256 bits of entropy. No need
    # for Argon2 — sha256 is sufficient for a high-entropy bearer.
    plaintext = secrets.token_urlsafe(32)
    row = DeviceToken(
        id=uuid.uuid4(),
        user_id=user.id,
        name=body.device_name.strip()[:255],
        hashed_token=_hash_token(plaintext),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)

    paired = PairResponse(
        token=plaintext,
        token_id=str(row.id),
        user=UserSummary(
            id=str(user.id),
            email=user.email,
            phi_consent_granted=user.phi_consent_granted,
        ),
        server_capabilities=_capabilities(),
    )
    # The device name is user-chosen free text (often a person's name, "Ann's
    # iPhone"), so it stays on the device_tokens row and out of the log.
    await record_auth_event(
        db, request, event_type="device_paired", user_id=user.id,
        subject_type="device_token", subject_id=str(row.id),
    )
    return paired


@router.get("/tokens")
async def list_device_tokens(
    request: Request,
    user: User = Depends(get_user_from_device_token_or_session),
    db: AsyncSession = Depends(get_session),
) -> list[DeviceTokenReadout]:
    """List active (non-revoked) device tokens for the current user."""
    rows = (await db.execute(
        select(DeviceToken)
        .where(
            DeviceToken.user_id == user.id,
            DeviceToken.revoked_at.is_(None),
        )
        .order_by(DeviceToken.created_at.desc())
    )).scalars().all()
    current_id = getattr(request.state, "device_token_id", None)
    return [
        DeviceTokenReadout(
            id=str(r.id),
            name=r.name,
            created_at=r.created_at,
            last_used_at=r.last_used_at,
            is_current=(current_id is not None and r.id == current_id),
        )
        for r in rows
    ]


@router.delete("/tokens/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_device_token(
    token_id: uuid.UUID,
    request: Request,
    user: User = Depends(get_user_from_device_token_or_session),
    db: AsyncSession = Depends(get_session),
) -> None:
    # The demo's paired devices belong to every visitor (App Review
    # included); one visitor must not be able to unpair the rest.
    refuse_in_demo_mode()
    row = (await db.execute(
        select(DeviceToken).where(
            DeviceToken.id == token_id,
            DeviceToken.user_id == user.id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        await db.commit()
        current_id = getattr(request.state, "device_token_id", None)
        await record_auth_event(
            db, request, event_type="device_token_revoked", user_id=user.id,
            subject_type="device_token", subject_id=str(row.id),
            detail={"by_self": current_id is not None and current_id == row.id},
        )
    return None
