"""Per-user monthly LLM spend ceiling enforcement.

Batch B. ``model_runs`` now carries ``user_id`` + ``estimated_cost_usd``,
so a user's month-to-date external LLM spend is a single SUM. The
``ai.monthly_spend_ceiling_usd`` setting (already in the registry) was
unenforced; this module is the enforcement.

Semantics
---------
- The ceiling is the per-user setting ``ai.monthly_spend_ceiling_usd``.
  ``None``/unset **or** ``<= 0`` means *unlimited* — the enforcement is
  opt-in, so a self-hoster (or a BYOK Lapland tenant) who never sets a
  cap is never blocked. Setting a positive number makes the cap real
  for that user, BYOK or not.
- Spend is summed over the CURRENT calendar month in UTC (``[first of
  month 00:00Z, now]``) from ``estimated_cost_usd``. Last month's spend
  never counts against this month.
- Enforcement happens at the single billed-call choke point
  (``llm/anthropic_client.py``), alongside BYOK/consent resolution, so
  no caller can bypass it. The free ``local_echo`` / no-key path is
  never checked and never blocked.

Over budget → ``MonthlyBudgetExceeded`` (an HTTP 402 subclass with a
structured ``code``), so it flows through the existing HTTP exception
handler for route callers and is caught by workers' broad handlers.

Reserve, then settle (ownchart#31, audit D5)
--------------------------------------------
A plain "read the month's spend, compare, call" lets N concurrent calls
all read the same total and all go out. On Postgres the check is
instead made under a per-user transaction advisory lock, and an
admitted call leaves a reservation behind before the lock is released:

1. ``enforce_monthly_ceiling`` opens its OWN short transaction (a new
   session on the caller's engine), takes the lock, sums settled spend
   plus the user's live reservations, and refuses if that total is
   already at or over the cap.
2. Otherwise it inserts the call's ``ModelRun`` row as a reservation
   and commits. The commit releases the lock, so no database lock is
   ever held while the provider request is in flight, and the caller's
   own transaction is never committed or rolled back here.
3. ``llm/anthropic_client.py`` settles that row in the caller's session
   with the real usage and cost. If the call raises or is cancelled
   before that commit, ``finish_reservation`` closes the row in another
   short transaction.

A reservation row has ``estimated_cost_usd = 0``; the reserved amount
lives in ``usage["budget_reservation"]``. Every existing reader of
``estimated_cost_usd`` (the usage view, admin totals, the data map)
therefore sees settled spend only, and a reservation left behind by a
killed process costs nothing on the books. It stops counting against
the cap after ``RESERVATION_TTL`` and the next reservation for that
user marks it expired.

The cap is a stop line, not an exact limit: a call is admitted while
settled + reserved spend is under the cap, so the last admitted call
can finish above it, by at most its own cost when its reservation
covered it. Concurrent calls can no longer each take that margin.

Without a Postgres engine bind (the scripted-session unit tests) the
check runs unlocked in the caller's session and reserves nothing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ..core.logger import get_logger
from ..models.model_run import ModelRun
from ..models.user import User
from ..settings.registry import effective as setting_effective
from .pricing import estimate_cost_usd

log = get_logger("ownchart.llm.budget")

BUDGET_EXCEEDED_CODE = "monthly_ai_budget_exceeded"


class MonthlyBudgetExceeded(HTTPException):
    """Raised before a billed LLM call when the user is at/over their cap.

    402 Payment Required — the request is well-formed and authorized, but
    the user's self-imposed monthly AI budget is exhausted.
    """

    def __init__(self, *, ceiling_usd: float, spent_usd: float, resets_at: datetime) -> None:
        self.ceiling_usd = ceiling_usd
        self.spent_usd = spent_usd
        self.resets_at = resets_at
        super().__init__(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": BUDGET_EXCEEDED_CODE,
                "message": (
                    f"Monthly AI budget reached: ${spent_usd:.2f} of "
                    f"${ceiling_usd:.2f} spent this month. New AI requests "
                    f"resume when the budget resets on "
                    f"{resets_at.date().isoformat()}. Raise or clear the "
                    f"limit in Settings → Privacy & AI to continue now."
                ),
                "ceiling_usd": round(ceiling_usd, 4),
                "spent_usd": round(spent_usd, 4),
                "resets_at": resets_at.isoformat(),
            },
        )


def ceiling_from_setting(value: object) -> float | None:
    """Interpret the raw ``ai.monthly_spend_ceiling_usd`` value.

    Returns the positive USD cap, or ``None`` for *unlimited* (unset,
    non-numeric, or ``<= 0``). Pure — no DB.
    """
    if value is None:
        return None
    try:
        cap = float(value)
    except (TypeError, ValueError):
        return None
    if cap <= 0:
        return None
    return cap


def month_start_utc(now: datetime) -> datetime:
    """First instant of ``now``'s calendar month, in UTC."""
    now = now.astimezone(UTC)
    return datetime(now.year, now.month, 1, tzinfo=UTC)


def next_month_start_utc(now: datetime) -> datetime:
    """First instant of the month AFTER ``now`` (when the budget resets)."""
    now = now.astimezone(UTC)
    if now.month == 12:
        return datetime(now.year + 1, 1, 1, tzinfo=UTC)
    return datetime(now.year, now.month + 1, 1, tzinfo=UTC)


async def month_to_date_spend_usd(
    db: AsyncSession, user_id: uuid.UUID, *, now: datetime | None = None,
) -> float:
    """Sum ``estimated_cost_usd`` for a user across the current UTC month."""
    now = now or datetime.now(UTC)
    start = month_start_utc(now)
    total = (await db.execute(
        select(func.coalesce(func.sum(ModelRun.estimated_cost_usd), 0))
        .where(ModelRun.user_id == user_id)
        .where(ModelRun.created_at >= start)
    )).scalar_one()
    return float(total or 0.0)


async def month_to_date_spend_by_user(
    db: AsyncSession, *, now: datetime | None = None,
) -> dict[uuid.UUID, float]:
    """Sum ``estimated_cost_usd`` per user across the current UTC month.

    The cross-user counterpart to ``month_to_date_spend_usd`` — one
    grouped query instead of N per-user sums, for the instance-admin
    usage view (Batch C). Rows whose ``user_id`` nulled out on account
    erasure are skipped (a deleted user has no admin row to attribute
    to). Returns a ``{user_id: usd}`` map; users with zero spend are
    simply absent.
    """
    now = now or datetime.now(UTC)
    start = month_start_utc(now)
    rows = (await db.execute(
        select(
            ModelRun.user_id,
            func.coalesce(func.sum(ModelRun.estimated_cost_usd), 0),
        )
        .where(ModelRun.created_at >= start)
        .where(ModelRun.user_id.is_not(None))
        .group_by(ModelRun.user_id)
    )).all()
    return {uid: float(total or 0.0) for uid, total in rows}


# ---------------------------------------------------------------------------
# Reservations

# Key in ``ModelRun.usage`` holding the reservation record:
# {"state": ..., "reserved_usd": float}.
RESERVATION_KEY = "budget_reservation"
STATE_RESERVED = "reserved"
STATE_SETTLED = "settled"
STATE_RELEASED = "released"
STATE_EXPIRED = "expired"

# ``ModelRun.error`` for a reservation that timed out without being
# settled (the process died mid-call). Receipts show it as an error.
EXPIRED_ERROR = "budget_reservation_expired"

# How long an unsettled reservation counts against the cap. The
# Anthropic SDK defaults to a 600 s timeout with 2 retries, so a single
# call can legitimately run ~30 min; 45 min covers that. A reservation
# left by a killed process blocks at most its own amount for this long.
RESERVATION_TTL = timedelta(minutes=45)

# Advisory lock namespace for the per-user budget check. This uses the
# two-int4 form ``pg_advisory_xact_lock(ns, hashtext(user_id))``, which
# Postgres keeps in a separate key space from the one-bigint form used
# by the bootstrap (0x0C0C0C01) and admin-mutation (0x0C0C0C02) locks.
# Among two-int4 locks the export lock uses namespace 0x0E5C; this one
# is 0x0B0D. Two users whose ids collide under hashtext just serialize
# their checks; correctness does not depend on the hash.
BUDGET_LOCK_NAMESPACE = 0x0B0D

# Waiting on the budget lock (or the FK check on ``users``) longer than
# this means something is wrong; fail the call instead of hanging it.
_LOCK_TIMEOUT = "10s"

# Rough chars-per-token used for the reservation estimate. English runs
# about 4; 3 over-estimates on purpose.
_CHARS_PER_TOKEN = 3
# Upper bound of what one image costs in input tokens on Anthropic
# (images are scaled to ~1.15 MP, ~1,600 tokens).
_TOKENS_PER_IMAGE = 1_600


def estimate_reservation_usd(
    model: str | None, *, input_chars: int, image_count: int, max_tokens: int,
) -> float:
    """Conservative USD cost of one call, before it is made.

    Input is priced as a cache write (the most expensive input bucket)
    and output as the full ``max_tokens``. Unknown model → 0.0, the
    same as its settled cost would be.
    """
    input_tokens = (
        max(0, input_chars) // _CHARS_PER_TOKEN + 1
        + max(0, image_count) * _TOKENS_PER_IMAGE
    )
    return estimate_cost_usd(model, {
        "cache_creation_input_tokens": input_tokens,
        "output_tokens": max(0, max_tokens),
    })


def reservation_record(usage: Any) -> dict[str, Any] | None:
    """The reservation entry in a ``ModelRun.usage`` value, if any."""
    if not isinstance(usage, dict):
        return None
    rec = usage.get(RESERVATION_KEY)
    return rec if isinstance(rec, dict) else None


def is_live_reservation(usage: Any, created_at: datetime, now: datetime) -> bool:
    """True while an unsettled reservation still counts against the cap."""
    rec = reservation_record(usage)
    if rec is None or rec.get("state") != STATE_RESERVED:
        return False
    return created_at > now - RESERVATION_TTL


def live_reserved_usd(rows: list[tuple[Any, datetime]], now: datetime) -> float:
    """Sum ``reserved_usd`` over (usage, created_at) rows still live."""
    total = 0.0
    for usage, created_at in rows:
        if not is_live_reservation(usage, created_at, now):
            continue
        rec = reservation_record(usage) or {}
        try:
            total += max(0.0, float(rec.get("reserved_usd") or 0.0))
        except (TypeError, ValueError):
            continue
    return total


@dataclass(frozen=True)
class BudgetReservation:
    """A committed reservation row the caller must settle.

    ``run_id`` is the ``ModelRun`` id. ``engine`` is the engine the row
    was committed on, used by ``finish_reservation`` to close the row
    out of band when the caller's own commit never happens.
    """

    run_id: uuid.UUID
    reserved_usd: float
    engine: AsyncEngine


def _postgres_engine(db: AsyncSession) -> AsyncEngine | None:
    """The caller's engine when it is Postgres, else None.

    Only an engine bind can open an independent transaction. A session
    bound to a single connection, or a test fake with no bind, gets the
    unlocked check.
    """
    bind = getattr(db, "bind", None)
    if not isinstance(bind, AsyncEngine):
        return None
    if bind.dialect.name != "postgresql":
        return None
    return bind


async def _lock_user_budget(s: AsyncSession, user_id: uuid.UUID) -> None:
    """Serialize budget checks for one user until ``s`` commits."""
    await s.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    await s.execute(
        text("SELECT pg_advisory_xact_lock(:ns, hashtext(:uid))"),
        {"ns": BUDGET_LOCK_NAMESPACE, "uid": str(user_id)},
    )


def _reservation_state() -> ColumnElement[str]:
    # JSONB path lookup; only issued on the Postgres path.
    state: ColumnElement[str] = ModelRun.usage[RESERVATION_KEY]["state"].astext
    return state


async def _expire_stale(s: AsyncSession, user_id: uuid.UUID, now: datetime) -> None:
    """Mark this user's reservations older than the TTL as expired."""
    await s.execute(
        update(ModelRun)
        .where(ModelRun.user_id == user_id)
        .where(_reservation_state() == STATE_RESERVED)
        .where(ModelRun.created_at <= now - RESERVATION_TTL)
        .values(
            error=EXPIRED_ERROR,
            usage=func.jsonb_set(
                ModelRun.usage,
                text(f"'{{{RESERVATION_KEY},state}}'"),
                text(f"""CAST('"{STATE_EXPIRED}"' AS jsonb)"""),
            ),
        )
        .execution_options(synchronize_session=False)
    )


async def _live_reserved(s: AsyncSession, user_id: uuid.UUID, now: datetime) -> float:
    rows = (await s.execute(
        select(ModelRun.usage, ModelRun.created_at)
        .where(ModelRun.user_id == user_id)
        .where(_reservation_state() == STATE_RESERVED)
        .where(ModelRun.created_at > now - RESERVATION_TTL)
    )).all()
    return live_reserved_usd([(u, c) for u, c in rows], now)


def _refuse(ceiling: float, spent: float, now: datetime) -> MonthlyBudgetExceeded:
    return MonthlyBudgetExceeded(
        ceiling_usd=ceiling, spent_usd=spent, resets_at=next_month_start_utc(now),
    )


async def enforce_monthly_ceiling(
    db: AsyncSession,
    user: User,
    *,
    run: ModelRun | None = None,
    estimate_usd: float = 0.0,
    now: datetime | None = None,
) -> BudgetReservation | None:
    """Refuse a billed LLM call when the user is at/over their monthly cap.

    No-op when the user has no ceiling set (unlimited). Call this only on
    the BILLED path — never for ``local_echo``.

    On Postgres, with ``run`` given, an admitted call is also reserved:
    ``run`` (an unsaved ``ModelRun`` carrying the call's id, provider,
    model, purpose, prompt version and user) is committed as a
    reservation of ``estimate_usd`` in its own transaction, and the
    returned ``BudgetReservation`` must be settled by the caller. ``run``
    itself is left detached; reload the row by ``run_id`` to settle it.
    Returns None when nothing was reserved (unlimited, no Postgres, or no
    ``run``).
    """
    if user is None:
        return None
    raw = await setting_effective(db, user, "ai.monthly_spend_ceiling_usd")
    ceiling = ceiling_from_setting(raw)
    if ceiling is None:
        return None  # unlimited
    now = now or datetime.now(UTC)

    engine = _postgres_engine(db)
    if engine is None or run is None:
        spent = await month_to_date_spend_usd(db, user.id, now=now)
        if spent >= ceiling:
            raise _refuse(ceiling, spent, now)
        return None

    reserved_usd = round(max(0.0, float(estimate_usd)), 6)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        await _lock_user_budget(s, user.id)
        await _expire_stale(s, user.id, now)
        spent = await month_to_date_spend_usd(s, user.id, now=now)
        reserved = await _live_reserved(s, user.id, now)
        if spent + reserved >= ceiling:
            # Commit the expiry sweep; that also drops the lock.
            await s.commit()
            raise _refuse(ceiling, spent + reserved, now)
        run.user_id = user.id
        run.estimated_cost_usd = Decimal(0)
        run.created_at = now
        run.usage = {
            **(run.usage or {}),
            RESERVATION_KEY: {"state": STATE_RESERVED, "reserved_usd": reserved_usd},
        }
        s.add(run)
        await s.commit()
    return BudgetReservation(run_id=run.id, reserved_usd=reserved_usd, engine=engine)


async def finish_reservation(
    reservation: BudgetReservation,
    *,
    cost_usd: float,
    error: str,
) -> None:
    """Close a reservation the caller could not settle in its own session.

    Used when the call raised or was cancelled after the reservation was
    committed. Records ``cost_usd`` (0 unless the provider already
    answered) and ``error``, in its own short transaction. Never raises:
    a failure here is logged and the TTL frees the reservation later.
    """
    try:
        async with AsyncSession(reservation.engine, expire_on_commit=False) as s:
            # The caller's session may still hold this row's lock (an
            # autoflushed settle that never committed); don't wait forever.
            await s.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
            row = await s.get(ModelRun, reservation.run_id, with_for_update=True)
            if row is None:
                return
            rec = dict(reservation_record(row.usage) or {})
            if rec.get("state") not in (STATE_RESERVED, STATE_EXPIRED):
                return  # already settled by the caller's commit
            rec["state"] = STATE_SETTLED if cost_usd > 0 else STATE_RELEASED
            row.usage = {**(row.usage or {}), RESERVATION_KEY: rec}
            row.estimated_cost_usd = Decimal(str(round(max(0.0, cost_usd), 6)))
            row.error = error
            await s.commit()
    except Exception as e:  # noqa: BLE001 — cleanup must not mask the original error
        log.warning("budget_reservation_finish_failed",
                    run_id=str(reservation.run_id), error=type(e).__name__)
