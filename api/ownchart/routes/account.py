"""Account lifecycle — self-service deletion (App Store 5.1.1(v)).

``DELETE /api/account`` deletes the authenticated user's account and the
data they solely own. The current password is required in the body as a
second factor so a stolen-but-still-valid session can't trigger an
irreversible deletion. Verified against the argon2 hash before anything
is touched.

The cascade semantics + the co-owned-record survival rule live in
``core/account_deletion.py``. On-disk evidence-blob GC is a deliberate
follow-up (the content-addressed vault is deduped across records, so a
blob may be shared with a surviving record) — the DB purge is the
primary, verifiable requirement.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.account_deletion import delete_user_account
from ..core.config import get_settings
from ..core.db import get_session
from ..core.logger import get_logger
from ..core.password_policy import PASSWORD_FIELD_MAX_CHARS
from ..core.rate_limit import enforce_rate_limit
from ..core.security import verify_password
from ..models.user import User
from .admin import ensure_admin_self_deletion_allowed, serialize_admin_mutation
from .auth import get_current_user

router = APIRouter()
log = get_logger("ownchart.routes.account")
_settings = get_settings()


class DeleteAccountRequest(BaseModel):
    """Body of ``DELETE /api/account`` — password re-confirmation."""

    current_password: str = Field(max_length=PASSWORD_FIELD_MAX_CHARS)


async def _reload_self_after_lock(db: AsyncSession, user: User) -> User:
    """Re-read the deleting user once the admin-mutation lock is held.

    While the request waited, an admin may have granted or revoked admin,
    disabled the account, or the account may have been deleted by a
    concurrent request; the password may also have changed. FOR NO KEY
    UPDATE, as in ``admin._reload_after_lock``: a deletion of this row that
    is still in flight is waited for, and then the row is gone."""
    verified_hash = user.password_hash
    current = await db.get(
        User, user.id, populate_existing=True, with_for_update={"key_share": True},
    )
    if current is None:
        # Already deleted by a concurrent request; the session points at
        # nothing, as the auth dependency would now report.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    if current.disabled:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Account disabled",
        )
    if current.password_hash != verified_hash:
        # The password checked above is no longer the account's password.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "invalid_current_password",
                "message": "Current password is incorrect.",
            },
        )
    return current


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    body: DeleteAccountRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> Response:
    """Delete the authenticated user's account + solely-owned data.

    Requires the current password (argon2-verified) as confirmation. A
    co-owned PersonRecord (another user still holds an active owner
    membership) survives; a record this user solely owns is fully
    purged along with all its sources, facts, conversations, episodes,
    exports, and connected-provider state. Returns ``204`` on success
    and clears the session cookie so the now-orphaned session doesn't
    linger in the browser.

    Wrong password → ``403`` (never reveal whether the account exists to
    an attacker riding a stale session).

    The password check is throttled per user and per IP like login, so a
    stolen session cannot use this endpoint to grind the password
    (ownchart#123).
    """
    await enforce_rate_limit(
        request,
        bucket="account_delete",
        max_attempts=_settings.rate_limit_auth_max_attempts,
        window_seconds=_settings.rate_limit_auth_window_seconds,
        identifier=f"user:{user.id}",
    )
    if not verify_password(body.current_password, user.password_hash):
        log.info("account_delete_denied_bad_password", user_id=str(user.id))
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "invalid_current_password",
                "message": "Current password is incorrect.",
            },
        )

    # P2-1: an admin can't delete themselves out of the last-enabled-admin
    # slot while other users remain. Solo self-host is always allowed; see
    # ``ensure_admin_self_deletion_allowed`` for the App Store 5.1.1(v)
    # carve-out.
    #
    # ownchart#95: every self-delete takes the admin-mutation lock, not only
    # an admin's. ``user`` was loaded before the lock, so a member who starts
    # deleting as a non-admin may be granted admin while the request waits;
    # deciding from the stale flag let the member's delete and the old
    # admin's revoke or self-delete both pass and leave zero enabled admins.
    # Off Postgres (test fakes) there is no lock and the pre-lock row stands.
    if await serialize_admin_mutation(db):
        user = await _reload_self_after_lock(db, user)

    if user.is_instance_admin:
        other_active_admins = int((await db.execute(
            select(func.count()).select_from(User)
            .where(User.is_instance_admin.is_(True))
            .where(User.disabled.is_(False))
            .where(User.id != user.id)
        )).scalar_one())
        other_users = int((await db.execute(
            select(func.count()).select_from(User).where(User.id != user.id)
        )).scalar_one())
        ensure_admin_self_deletion_allowed(
            deleter_is_active_admin=not bool(getattr(user, "disabled", False)),
            other_active_admins=other_active_admins,
            other_users=other_users,
        )

    await delete_user_account(db, user)

    # Clear THIS session's cookie. Device bearer tokens were cascaded
    # away with the user row; the cookie is the only client-held artifact
    # left to invalidate here.
    resp = Response(status_code=status.HTTP_204_NO_CONTENT)
    resp.delete_cookie(_settings.session_cookie_name, path="/")
    return resp
