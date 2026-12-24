"""Audit rows + structured logs for sign-in and device lifecycle events.

ownchart#123: login success/failure, rate-limit trips, logout, device
pairing and device-token revocation left no trace, so a credential-spray
or a stolen-token session could not be reconstructed afterwards. Each
event here writes one ``audit_events`` row (systemic: no
``person_record_id``) and one log line with the same fields.

Raw email addresses never go into either. Failed and throttled attempts
carry ``email_hash`` (HMAC-SHA256 of the normalized address, keyed with
the session secret) so repeated attempts against one account can be
correlated without the log or table listing who tried, and without
anyone holding the logs being able to confirm a guessed address.

A failed sign-in for an email with no account is logged but not stored:
it costs the caller nothing, so storing it would let random addresses
grow the table without limit.

The write is best-effort: a failed audit insert is logged and rolled
back, and the sign-in itself proceeds. Refusing every login because the
audit table is unavailable would turn an audit outage into a full
lockout.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit_event import AuditEvent
from .logger import get_logger
from .rate_limit import _key_secret, client_ip
from .security import normalize_email

log = get_logger("ownchart.core.auth_audit")


def email_hash(email: str) -> str:
    return hmac.new(
        _key_secret(), normalize_email(email).encode("utf-8"), hashlib.sha256,
    ).hexdigest()


async def record_auth_event(
    db: AsyncSession,
    request: Request | None,
    *,
    event_type: str,
    user_id: uuid.UUID | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    detail: dict[str, Any] | None = None,
    persist: bool = True,
) -> None:
    ip = client_ip(request) if request is not None else None
    user_agent = request.headers.get("user-agent") if request is not None else None
    fields = dict(detail or {})
    log.info(
        event_type,
        user_id=str(user_id) if user_id else None,
        subject_type=subject_type,
        subject_id=subject_id,
        ip=ip,
        **fields,
    )
    if not persist:
        return
    try:
        db.add(AuditEvent(
            user_id=user_id,
            person_record_id=None,
            event_type=event_type,
            subject_type=subject_type,
            subject_id=subject_id,
            detail=fields,
            ip=ip,
            user_agent=(user_agent or "")[:512] or None,
        ))
        await db.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "auth_audit_write_failed",
            event_type=event_type,
            error=f"{type(exc).__name__}: {exc}",
        )
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001, S110 — the session may already be unusable
            pass
