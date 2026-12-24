"""Write-access re-check for paths that bind data to a record without
going through `get_auth_context`.

OAuth callbacks and the Auto Export push bind incoming data to a
person_record named by a signed state or a stored token, not by the
caller's active record. Access can change between minting that
state/token and using it: the membership is revoked, downgraded to
viewer, or the record is disconnected. These paths call
`active_write_membership` at use time and refuse when it returns None.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.membership import MEMBERSHIP_ROLES, Membership, role_rank
from ..models.person_record import PersonRecord

# Roles that may write into a record: caregiver and above.
WRITE_ROLES: tuple[str, ...] = tuple(
    r for r in MEMBERSHIP_ROLES if role_rank(r) >= role_rank("caregiver")
)


async def active_write_membership(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    person_record_id: uuid.UUID,
) -> Membership | None:
    """The user's non-revoked caregiver/owner membership on a record
    that is not disconnected, or None."""
    membership = (await db.execute(
        select(Membership)
        .where(Membership.user_id == user_id)
        .where(Membership.person_record_id == person_record_id)
        .where(Membership.revoked_at.is_(None))
        .where(Membership.role.in_(WRITE_ROLES))
        .limit(1)
    )).scalar_one_or_none()
    if membership is None:
        return None
    record = await db.get(PersonRecord, person_record_id)
    if record is None or record.disconnected_at is not None:
        return None
    return membership
