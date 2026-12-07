"""Monthly AI budget: reserve, then settle (ownchart#31, audit D5).

No Postgres here. These pin the pure pieces of ``llm/budget.py`` and how
``call_with_tool`` drives a reservation: settle on success or provider
failure, close it out of band on cancellation or a failed commit, refuse
before the provider is called. The locking itself, the TTL sweep and the
concurrent race run against real Postgres in ``test_pg_advisory_locks.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from ownchart.llm import anthropic_client as ac
from ownchart.llm import budget
from ownchart.llm.budget import (
    RESERVATION_KEY,
    RESERVATION_TTL,
    BudgetReservation,
    MonthlyBudgetExceeded,
    enforce_monthly_ceiling,
    estimate_reservation_usd,
    finish_reservation,
    is_live_reservation,
    live_reserved_usd,
)
from ownchart.llm.pricing import estimate_cost_usd
from ownchart.llm.prompts import Prompt
from ownchart.llm.providers import LlmRequest, LlmResponse
from ownchart.models.model_run import ModelRun

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
MODEL = "claude-haiku-4-5"  # $0.80 in / $4.00 out per MTok


# ---------------------------------------------------------------------------
# 1. Reservation estimate


def test_estimate_covers_a_full_length_answer() -> None:
    est = estimate_reservation_usd(MODEL, input_chars=3000, image_count=0, max_tokens=4096)
    # Even a run that used every output token and more input than the
    # chars suggest costs less than the reservation.
    actual = estimate_cost_usd(MODEL, {"input_tokens": 900, "output_tokens": 4096})
    assert est > actual > 0


def test_estimate_grows_with_max_tokens_and_images() -> None:
    small = estimate_reservation_usd(MODEL, input_chars=100, image_count=0, max_tokens=100)
    large = estimate_reservation_usd(MODEL, input_chars=100, image_count=0, max_tokens=8000)
    image = estimate_reservation_usd(MODEL, input_chars=100, image_count=1, max_tokens=100)
    assert large > small
    assert image > small


def test_estimate_for_unknown_model_is_zero() -> None:
    assert estimate_reservation_usd(
        "no-such-model", input_chars=10_000, image_count=1, max_tokens=4096,
    ) == 0.0


def test_estimate_tolerates_negative_inputs() -> None:
    assert estimate_reservation_usd(MODEL, input_chars=-5, image_count=-1, max_tokens=-1) >= 0.0


# ---------------------------------------------------------------------------
# 2. Which reservations still count


def _res(state: str, usd: Any = 1.0) -> dict[str, Any]:
    return {RESERVATION_KEY: {"state": state, "reserved_usd": usd}}


def test_live_reservation_counts_until_ttl() -> None:
    fresh = NOW - RESERVATION_TTL + timedelta(seconds=1)
    stale = NOW - RESERVATION_TTL
    assert is_live_reservation(_res("reserved"), fresh, NOW)
    assert not is_live_reservation(_res("reserved"), stale, NOW)


@pytest.mark.parametrize("state", ["settled", "released", "expired"])
def test_closed_reservations_never_count(state: str) -> None:
    assert not is_live_reservation(_res(state), NOW, NOW)


def test_rows_without_a_reservation_never_count() -> None:
    assert not is_live_reservation(None, NOW, NOW)
    assert not is_live_reservation({"input_tokens": 3}, NOW, NOW)
    assert not is_live_reservation({RESERVATION_KEY: "reserved"}, NOW, NOW)


def test_live_reserved_sum_skips_stale_and_garbage() -> None:
    rows = [
        (_res("reserved", 0.25), NOW),
        (_res("reserved", "0.5"), NOW - timedelta(minutes=1)),
        (_res("reserved", 100.0), NOW - RESERVATION_TTL - timedelta(minutes=1)),  # stale
        (_res("settled", 9.0), NOW),
        (_res("reserved", "abc"), NOW),
        (_res("reserved", -3.0), NOW),
        (_res("reserved", None), NOW),
    ]
    assert live_reserved_usd(rows, NOW) == pytest.approx(0.75)


def test_ttl_covers_sdk_retry_window() -> None:
    # Anthropic SDK default: 600 s timeout, 2 retries.
    assert timedelta(minutes=30) < RESERVATION_TTL


def test_lock_namespace_is_its_own() -> None:
    from ownchart.routes import admin, auth, exports

    assert budget.BUDGET_LOCK_NAMESPACE != exports._EXPORT_LOCK_NAMESPACE
    # Single-bigint locks live in a different Postgres key space; still
    # keep the values apart so pg_locks output is unambiguous.
    assert budget.BUDGET_LOCK_NAMESPACE not in (
        auth._BOOTSTRAP_ADVISORY_LOCK_KEY, admin._ADMIN_MUTATION_LOCK_KEY,
    )
    assert 0 < budget.BUDGET_LOCK_NAMESPACE < 2**31  # fits int4


# ---------------------------------------------------------------------------
# 3. enforce_monthly_ceiling without Postgres


class _Result:
    def __init__(self, scalar: Any) -> None:
        self._scalar = scalar

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalar_one(self) -> Any:
        return self._scalar


class _Scripted:
    def __init__(self, *results: Any, bind: Any = None) -> None:
        self._results = list(results)
        self.bind = bind
        self.executed = 0

    async def execute(self, *_a: Any, **_k: Any) -> _Result:
        self.executed += 1
        return _Result(self._results.pop(0))


def _user() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), phi_consent_granted=True)


def _ceiling(usd: float) -> SimpleNamespace:
    return SimpleNamespace(value=usd)


def test_only_a_postgres_engine_bind_gets_the_locked_path() -> None:
    pg = create_async_engine("postgresql+asyncpg://u@127.0.0.1:1/x")
    assert budget._postgres_engine(_Scripted(bind=pg)) is pg  # type: ignore[arg-type]
    # A scripted fake, or a session bound to one connection, gets the
    # unlocked check: it cannot open an independent transaction.
    assert budget._postgres_engine(_Scripted()) is None  # type: ignore[arg-type]
    assert budget._postgres_engine(_Scripted(bind=object())) is None  # type: ignore[arg-type]


async def test_unlocked_path_reserves_nothing_under_budget() -> None:
    s = _Scripted(_ceiling(25), 10.0)
    run = ModelRun(id=uuid.uuid4())
    got = await enforce_monthly_ceiling(s, _user(), run=run, estimate_usd=1.0)  # type: ignore[arg-type]
    assert got is None
    assert s.executed == 2  # setting + month sum, nothing else


async def test_unlocked_path_refuses_at_ceiling() -> None:
    s = _Scripted(_ceiling(25), 25.0)
    with pytest.raises(MonthlyBudgetExceeded) as ei:
        await enforce_monthly_ceiling(s, _user(), run=ModelRun(), estimate_usd=1.0, now=NOW)  # type: ignore[arg-type]
    assert ei.value.status_code == 402
    detail: Any = ei.value.detail
    assert detail["resets_at"].startswith("2027-01-01")


async def test_unlimited_ceiling_skips_everything() -> None:
    s = _Scripted(None)  # no setting row → registry default → unlimited
    assert await enforce_monthly_ceiling(s, _user(), run=ModelRun(), estimate_usd=5.0) is None  # type: ignore[arg-type]
    assert s.executed == 1


async def test_finish_reservation_never_raises() -> None:
    dead = create_async_engine("postgresql+asyncpg://u@127.0.0.1:1/x", connect_args={"timeout": 2})
    try:
        await finish_reservation(
            BudgetReservation(run_id=uuid.uuid4(), reserved_usd=1.0, engine=dead),
            cost_usd=0.0, error="aborted",
        )
    finally:
        await dead.dispose()


# ---------------------------------------------------------------------------
# 4. call_with_tool drives the reservation


def _prompt() -> Prompt:
    return Prompt(id="race", version=1, model=MODEL, purpose="t", system="sys",
                  user_template="hello")


class _Session:
    """Fake AsyncSession with no BYOK credential and no rows."""

    def __init__(self, *, fail_commit: bool = False) -> None:
        self.added: list[Any] = []
        self.commits = 0
        self.fail_commit = fail_commit

    async def execute(self, *_a: Any, **_k: Any) -> _Result:
        return _Result(None)  # no BYOK credential

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def get(self, *_a: Any, **_k: Any) -> Any:
        return None

    async def commit(self) -> None:
        if self.fail_commit:
            raise RuntimeError("commit failed")
        self.commits += 1


class _Provider:
    key = "anthropic"
    label = "Fake"

    def __init__(self, behaviour: str = "ok", usage: dict[str, int] | None = None) -> None:
        self.behaviour = behaviour
        self.usage = usage or {"input_tokens": 1000, "output_tokens": 500}
        self.calls = 0

    def is_configured(self) -> bool:
        return True

    async def call(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        if self.behaviour == "fail":
            raise RuntimeError("overloaded")
        if self.behaviour == "cancel":
            raise asyncio.CancelledError()
        return LlmResponse(raw_text="ok", tool_input=None, stop_reason="end_turn",
                           usage=dict(self.usage), provider=self.key, model=request.model)


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, provider: _Provider, *,
                 reserve: bool = True, refuse: bool = False) -> None:
        self.provider = provider
        self.enforce_calls: list[dict[str, Any]] = []
        self.finished: list[dict[str, Any]] = []
        self.reserved_row: ModelRun | None = None

        async def _egress(*_a: Any, **_k: Any) -> None:
            return None

        async def _enforce(db: Any, user: Any, **k: Any) -> BudgetReservation | None:
            self.enforce_calls.append(k)
            if refuse:
                raise MonthlyBudgetExceeded(ceiling_usd=1.0, spent_usd=1.0, resets_at=NOW)
            if not reserve:
                return None
            run: ModelRun = k["run"]
            # What the Postgres path commits: the row at $0 with the
            # reservation record in usage.
            self.reserved_row = ModelRun(
                id=run.id, provider=run.provider, model=run.model, purpose=run.purpose,
                user_id=user.id, prompt_version=run.prompt_version,
                consent_state=run.consent_state, estimated_cost_usd=Decimal(0),
                usage={**(run.usage or {}), RESERVATION_KEY: {
                    "state": "reserved", "reserved_usd": k["estimate_usd"]}},
            )
            return BudgetReservation(
                run_id=run.id, reserved_usd=k["estimate_usd"],
                engine=create_async_engine("postgresql+asyncpg://u@127.0.0.1:1/x"),
            )

        async def _finish(res: BudgetReservation, *, cost_usd: float, error: str) -> None:
            self.finished.append({"run_id": res.run_id, "cost_usd": cost_usd, "error": error})

        monkeypatch.setattr(ac, "authorize_egress", _egress)
        monkeypatch.setattr(ac, "resolve_provider", lambda pref=None, **k: provider)
        monkeypatch.setattr(ac, "enforce_monthly_ceiling", _enforce)
        monkeypatch.setattr(ac, "finish_reservation", _finish)

    async def run(self, session: _Session, *, max_tokens: int = 4096,
                  record_id: uuid.UUID | None = None) -> ac.LlmCallResult:
        return await ac.call_with_tool(
            session, _user(), _prompt(), user_vars={}, purpose="t",  # type: ignore[arg-type]
            max_tokens=max_tokens, person_record_id=record_id,
        )


async def _reserved_session(h: _Harness, **kw: Any) -> _Session:
    """A session whose ``get`` returns the reserved row, as Postgres does
    once the reservation has committed on another connection."""
    s = _Session(**kw)

    async def get(model: Any, ident: Any, **_k: Any) -> Any:
        row = h.reserved_row
        if row is not None and model is ModelRun and ident == row.id:
            return row
        return None

    s.get = get  # type: ignore[method-assign]
    return s


@pytest.mark.parametrize("usage", [
    {"input_tokens": 10, "output_tokens": 5},             # far below the estimate
    {"input_tokens": 2_000_000, "output_tokens": 50_000},  # above it
])
async def test_success_settles_the_reserved_row_at_the_real_cost(
    monkeypatch: pytest.MonkeyPatch, usage: dict[str, int],
) -> None:
    h = _Harness(monkeypatch, _Provider(usage=usage))
    s = await _reserved_session(h)
    rid = uuid.uuid4()
    result = await h.run(s, record_id=rid)

    row = h.reserved_row
    assert row is not None and result.model_run_id == row.id
    assert s.added == []  # updated in place, no second row
    assert s.commits == 1 and h.finished == []
    assert float(row.estimated_cost_usd or 0) == pytest.approx(estimate_cost_usd(MODEL, usage))
    assert row.usage is not None
    assert row.usage[RESERVATION_KEY]["state"] == "settled"
    assert row.usage["input_tokens"] == usage["input_tokens"]
    assert row.usage["billed_to"] == "deployment_default"
    assert row.output_hash and row.error is None
    assert row.person_record_id == rid


async def test_reservation_carries_the_receipt_and_an_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, _Provider())
    await h.run(await _reserved_session(h), max_tokens=100)
    await h.run(await _reserved_session(h), max_tokens=8000)
    small, large = (c["estimate_usd"] for c in h.enforce_calls)
    assert 0 < small < large
    run: ModelRun = h.enforce_calls[0]["run"]
    assert run.usage is not None
    assert run.usage["provider_key"] == "anthropic"
    assert run.usage["requested_model"] == MODEL
    # The reservation is inserted on its own connection: the record FK
    # is only set at settlement, inside the caller's transaction.
    assert run.person_record_id is None


async def test_provider_failure_settles_at_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, _Provider("fail"))
    s = await _reserved_session(h)
    result = await h.run(s)
    row = h.reserved_row
    assert row is not None
    assert result.error and "RuntimeError" in result.error
    assert float(row.estimated_cost_usd or 0) == 0.0
    assert row.error == result.error
    assert s.commits == 1 and h.finished == []


async def test_cancellation_releases_the_reservation(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, _Provider("cancel"))
    s = await _reserved_session(h)
    with pytest.raises(asyncio.CancelledError):
        await h.run(s)
    row = h.reserved_row
    assert row is not None
    assert s.commits == 0
    assert h.finished == [{"run_id": row.id, "cost_usd": 0.0, "error": "aborted CancelledError"}]


async def test_failed_commit_records_the_cost_out_of_band(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, _Provider())
    s = await _reserved_session(h, fail_commit=True)
    with pytest.raises(RuntimeError, match="commit failed"):
        await h.run(s)
    (done,) = h.finished
    assert done["cost_usd"] == pytest.approx(
        estimate_cost_usd(MODEL, {"input_tokens": 1000, "output_tokens": 500}))
    assert done["error"] == "aborted RuntimeError"


async def test_over_budget_refuses_before_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _Provider()
    h = _Harness(monkeypatch, provider, refuse=True)
    s = _Session()
    with pytest.raises(MonthlyBudgetExceeded) as ei:
        await h.run(s)
    assert ei.value.status_code == 402
    assert provider.calls == 0
    assert s.added == [] and s.commits == 0 and h.finished == []


async def test_unlimited_ceiling_writes_one_row_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, _Provider(), reserve=False)
    s = _Session()
    result = await h.run(s)
    (row,) = s.added
    assert row.id == result.model_run_id
    assert RESERVATION_KEY not in (row.usage or {})
    assert float(row.estimated_cost_usd) > 0
    assert s.commits == 1 and h.finished == []


async def test_local_echo_is_never_budget_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _Provider()
    provider.key = "local_echo"
    h = _Harness(monkeypatch, provider)
    s = _Session()
    await h.run(s)
    assert h.enforce_calls == []
    (row,) = s.added
    assert float(row.estimated_cost_usd) == 0.0
    assert row.usage["billed_to"] == "local_echo"


async def test_release_survives_a_second_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    """anyio cancels again on every await once a scope is cancelled (a
    client disconnect under Starlette's middleware). The release must
    still finish."""
    h = _Harness(monkeypatch, _Provider("cancel"))
    started = asyncio.Event()
    proceed = asyncio.Event()
    finished: list[str] = []

    async def slow_finish(res: BudgetReservation, *, cost_usd: float, error: str) -> None:
        started.set()
        await proceed.wait()
        finished.append(error)

    monkeypatch.setattr(ac, "finish_reservation", slow_finish)
    task = asyncio.create_task(h.run(await _reserved_session(h)))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()  # the second cancellation lands inside the cleanup
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == []
    proceed.set()
    for _ in range(50):
        if finished:
            break
        await asyncio.sleep(0.01)
    assert finished == ["aborted CancelledError"]
