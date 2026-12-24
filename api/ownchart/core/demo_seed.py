"""Demo user seed (demo.ownchart.me).

Runs at API startup when OWNCHART_DEMO_MODE=true. Idempotent: creates
the demo user if it doesn't already exist, and otherwise puts the shared
account back into its published state. PHI consent is pre-granted on the
demo user so visitors can exercise the AI partner without being routed
through the consent flow.

NEVER call this from a production seed path. The credentials are
public on purpose (demo@ownchart.me / MYHEALTHdata) — they're a
read-only entrypoint into synthetic Epic FHIR sandbox data.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.user import User
from .config import get_settings
from .logger import get_logger
from .security import hash_password, verify_password

log = get_logger("ownchart.core.demo_seed")


def _password_matches(plain: str, hashed: str | None) -> bool:
    # A missing or malformed hash counts as drift: argon2 raises on those
    # instead of returning False.
    try:
        return bool(hashed) and verify_password(plain, hashed or "")
    except Exception:  # noqa: BLE001
        return False


async def seed_demo_user_if_needed(db: AsyncSession) -> bool:
    s = get_settings()
    if not s.demo_mode:
        return False
    email = s.demo_user_email
    existing = (await db.execute(
        select(User).where(User.email == email)
    )).scalar_one_or_none()
    if existing is not None:
        # The public persona must never hold instance authority. The
        # first user on a fresh DB is promoted to instance admin, and on
        # demo.ownchart.me that first user was this account — the audit
        # found the published credentials signed in as an admin. Demote
        # on every startup so a manual promotion cannot persist either.
        changed = False
        if existing.is_instance_admin:
            existing.is_instance_admin = False
            changed = True
            log.warning("demo_user_demoted_from_instance_admin", email=email)
        # ownchart#114: until the write allowlist was narrowed, any visitor
        # could change the published password (locking every other visitor
        # out) or revoke consent for everyone. Restore both on startup so
        # drifted state heals on the next restart. The session version bump
        # signs out whoever changed the password; their cookie was re-issued
        # at the version the change produced.
        password = s.demo_user_password.get_secret_value()
        if not _password_matches(password, existing.password_hash):
            existing.password_hash = hash_password(password)
            existing.session_token_version = (existing.session_token_version or 0) + 1
            changed = True
            log.warning("demo_user_password_restored", email=email)
        if not existing.phi_consent_granted:
            existing.phi_consent_granted = True
            changed = True
            log.warning("demo_user_consent_restored", email=email)
        if changed:
            await db.commit()
        return False
    user = User(
        email=email,
        password_hash=hash_password(s.demo_user_password.get_secret_value()),
        phi_consent_granted=True,
        is_instance_admin=False,
    )
    db.add(user)
    await db.commit()
    log.info("demo_user_seeded", email=email)
    return True
