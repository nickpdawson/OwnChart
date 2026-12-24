from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.db import get_session
from ..core.rate_limit import client_ip
from ..models.audit_event import AuditEvent
from ..models.user import User
from .auth import get_current_user

router = APIRouter()


class ConsentState(BaseModel):
    granted: bool


class ConsentUpdate(ConsentState):
    # Which consent text the person saw when they chose, as the client
    # labels it. Optional so older clients keep working (ownchart#127).
    copy_version: str | None = Field(default=None, max_length=64)


@router.get("")
async def get_consent(user: User = Depends(get_current_user)) -> ConsentState:
    return ConsentState(granted=user.phi_consent_granted)


@router.put("")
async def set_consent(
    body: ConsentUpdate,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
) -> ConsentState:
    previous = bool(user.phi_consent_granted)
    user.phi_consent_granted = body.granted
    # Every PUT is recorded, including one that repeats the current
    # value: a re-grant after reading new copy is still a decision.
    db.add(AuditEvent(
        user_id=user.id,
        event_type="consent_changed",
        subject_type="user",
        subject_id=str(user.id),
        detail={
            "consent": "phi_llm",
            "from": previous,
            "to": body.granted,
            "copy_version": body.copy_version,
            "changed_at": datetime.now(UTC).isoformat(),
        },
        ip=client_ip(request),
        user_agent=(request.headers.get("user-agent") or "")[:512] or None,
    ))
    await db.commit()
    return ConsentState(granted=user.phi_consent_granted)
