"""Live-Postgres races for the first-owner bootstrap and last-admin locks (ownchart#86)
and the per-user monthly AI budget reservation (ownchart#31).

``test_setup_token_bootstrap.py`` and ``test_admin_invariant_locking.py`` only
check that the advisory-lock SQL is issued. These tests race real requests
against a real Postgres and check the outcome.

How a race is forced, not hoped for:
  * Every request runs through the real FastAPI app (httpx ASGITransport) with
    ``get_session`` bound to a NullPool engine, so each request has its own
    connection and its own transaction. Nothing shares an AsyncSession.
  * Before the requests start, a separate "gate" connection takes the same
    advisory lock the handler takes. Each request runs its pre-lock reads
    (auth, target lookup) and then blocks in ``pg_advisory_xact_lock``. The
    test polls ``pg_locks`` until every request is a distinct waiting backend,
    then releases the gate. At that point all of them have already read the
    pre-race state; only the lock decides who goes first.
  * Postgres hands a released lock to waiters in queue order, so the admin
    cases control arrival order and check both orders.

Isolation: each test clones the migrated database named in
OWNCHART_DATABASE_URL (``CREATE DATABASE ... TEMPLATE``) and drops the clone
afterwards. The template is never written to, and the fixture refuses a
template that has users in it, so pointing this at a real instance cannot copy
or touch real records.

Enabled only with OWNCHART_LIVE_PG_TESTS=1 and OWNCHART_DATABASE_URL set (CI's
alembic-check job, after ``alembic upgrade head``). Skipped otherwise.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from ownchart.core import setup_token as st
from ownchart.core.account_deletion import delete_user_account
from ownchart.core.app_config import AppConfig, AuthConfig
from ownchart.core.config import get_settings
from ownchart.core.db import get_session
from ownchart.core.security import hash_password, sign_session
from ownchart.llm import anthropic_client as llm_client
from ownchart.llm import budget
from ownchart.llm.budget import MonthlyBudgetExceeded
from ownchart.llm.prompts import Prompt
from ownchart.llm.providers import LlmRequest, LlmResponse
from ownchart.models.model_run import ModelRun
from ownchart.models.user import User
from ownchart.models.user_setting import UserSetting
from ownchart.routes import account as account_routes
from ownchart.routes import admin as admin_routes
from ownchart.routes import auth as auth_routes

LIVE = os.environ.get("OWNCHART_LIVE_PG_TESTS") == "1"
DATABASE_URL = os.environ.get("OWNCHART_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (LIVE and DATABASE_URL),
    reason="live Postgres race tests need OWNCHART_LIVE_PG_TESTS=1 and OWNCHART_DATABASE_URL",
)

SCRATCH_PREFIX = "oc_lock_"
SAFE_DB_NAME = re.compile(r"^[A-Za-z0-9_]+$")
WAIT_SECONDS = 30.0

BOOTSTRAP_KEY = auth_routes._BOOTSTRAP_ADVISORY_LOCK_KEY
ADMIN_KEY = admin_routes._ADMIN_MUTATION_LOCK_KEY


# ---------------------------------------------------------------------------
# Scratch database per test


@dataclass
class Scratch:
    name: str
    engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]


def _quote(name: str) -> str:
    if not SAFE_DB_NAME.match(name):
        pytest.fail(f"refusing database name {name!r}: letters, digits and _ only")
    return f'"{name}"'


async def _users_in(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return int((await conn.execute(text("SELECT count(*) FROM users"))).scalar_one())


async def _scratch_databases(maintenance: AsyncEngine) -> list[str]:
    async with maintenance.connect() as conn:
        rows = await conn.execute(
            text("SELECT datname FROM pg_database WHERE starts_with(datname, :p)"),
            {"p": SCRATCH_PREFIX},
        )
        return [str(r[0]) for r in rows]


def _maintenance_engine() -> AsyncEngine:
    url = make_url(DATABASE_URL).set(database="postgres")
    return create_async_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")


@pytest.fixture
async def scratch() -> AsyncIterator[Scratch]:
    base = make_url(DATABASE_URL)
    template = base.database or ""
    template_q = _quote(template)

    template_engine = create_async_engine(base, poolclass=NullPool)
    try:
        populated = await _users_in(template_engine)
    finally:
        await template_engine.dispose()
    if populated:
        pytest.fail(
            f"{template} has {populated} users; point OWNCHART_DATABASE_URL at a freshly "
            "migrated, empty database"
        )

    name = f"{SCRATCH_PREFIX}{uuid.uuid4().hex[:12]}"
    maintenance = _maintenance_engine()
    async with maintenance.connect() as conn:
        await conn.execute(text(f"CREATE DATABASE {_quote(name)} TEMPLATE {template_q}"))

    engine = create_async_engine(base.set(database=name), poolclass=NullPool)
    try:
        yield Scratch(name, engine, async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
        async with maintenance.connect() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS {_quote(name)} WITH (FORCE)"))
        leftover = await _scratch_databases(maintenance)
        await maintenance.dispose()
        assert name not in leftover, f"scratch database {name} was not dropped"


@pytest.fixture
async def client(scratch: Scratch) -> AsyncIterator[httpx.AsyncClient]:
    from ownchart.main import app

    async def scratch_session() -> AsyncIterator[AsyncSession]:
        async with scratch.sessions() as session:
            yield session

    previous = app.dependency_overrides.get(get_session)
    app.dependency_overrides[get_session] = scratch_session
    # raise_app_exceptions=False: a handler crash comes back as a 500 response
    # the test can count, instead of an exception that hides the other results.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            yield c
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_session, None)
        else:
            app.dependency_overrides[get_session] = previous


# ---------------------------------------------------------------------------
# Lock gate


class LockGate:
    """Holds an advisory lock on its own connection so requests pile up behind it."""

    def __init__(self, engine: AsyncEngine, key: int) -> None:
        # pg_locks splits the key as two unsigned 32-bit halves; both lock
        # keys are small positive constants.
        assert 0 < key < 2**63
        self._engine = engine
        self._key = key
        self._conn: AsyncConnection | None = None

    async def __aenter__(self) -> LockGate:
        self._conn = await self._engine.connect()
        await self._conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": self._key})
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._conn is not None:
            await self._conn.rollback()
            await self._conn.close()
            self._conn = None

    async def waiting_pids(self) -> set[int]:
        assert self._conn is not None
        # A bigint advisory key shows up as classid = high 32 bits,
        # objid = low 32 bits, objsubid = 1.
        rows = await self._conn.execute(
            text(
                "SELECT pid FROM pg_locks WHERE locktype = 'advisory' "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "AND classid = :hi AND objid = :lo AND objsubid = 1 AND NOT granted"
            ),
            {"hi": (self._key >> 32) & 0xFFFFFFFF, "lo": self._key & 0xFFFFFFFF},
        )
        return {int(r[0]) for r in rows}

    async def wait_for(self, count: int, tasks: list[asyncio.Task[httpx.Response]]) -> set[int]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + WAIT_SECONDS
        while True:
            pids = await self.waiting_pids()
            if len(pids) >= count:
                return pids
            finished = [t for t in tasks if t.done()]
            if finished:
                detail = [
                    t.exception() or (t.result().status_code, t.result().text) for t in finished
                ]
                pytest.fail(f"a request finished before reaching the lock: {detail}")
            if loop.time() > deadline:
                pytest.fail(f"only {len(pids)} of {count} requests reached the lock")
            await asyncio.sleep(0.02)

    async def release(self) -> None:
        assert self._conn is not None
        await self._conn.commit()

    async def own_pid(self) -> int:
        assert self._conn is not None
        return int((await self._conn.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def _finish(tasks: list[asyncio.Task[httpx.Response]]) -> list[httpx.Response]:
    return await asyncio.wait_for(asyncio.gather(*tasks), WAIT_SECONDS)


def _assert_no_server_errors(responses: list[httpx.Response]) -> None:
    crashes = [(r.request.method, r.request.url.path, r.status_code, r.text) for r in responses]
    assert all(r.status_code < 500 for r in responses), crashes


def _code(response: httpx.Response) -> str | None:
    if not response.content:  # 204 from a successful account delete
        return None
    detail = response.json().get("detail")
    return detail.get("code") if isinstance(detail, dict) else None


# ---------------------------------------------------------------------------
# Shared setup


async def _count(scratch: Scratch, *where: Any) -> int:
    async with scratch.sessions() as s:
        stmt = select(func.count()).select_from(User)
        for clause in where:
            stmt = stmt.where(clause)
        return int((await s.execute(stmt)).scalar_one())


async def _active_admins(scratch: Scratch) -> int:
    return await _count(scratch, User.is_instance_admin.is_(True), User.disabled.is_(False))


async def _no_rate_limit(*_args: Any, **_kwargs: Any) -> None:
    return None


@pytest.fixture
def setup_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """A setup token on disk in a throwaway data dir; self-registration closed."""
    token = st.generate_setup_token()
    monkeypatch.setattr(st, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.delenv("OWNCHART_SETUP_TOKEN", raising=False)
    (tmp_path / "setup_token").write_text(token, encoding="utf-8")
    # The limiter is not under test, and a shared per-IP bucket would turn
    # some racers into 429s before they reach the lock.
    monkeypatch.setattr(auth_routes, "enforce_rate_limit", _no_rate_limit)
    closed = AppConfig(auth=AuthConfig(allow_self_registration=False))
    monkeypatch.setattr(auth_routes, "get_app_config", lambda: closed)
    return token


def _register(client: httpx.AsyncClient, i: int, token: str) -> Coroutine[Any, Any, httpx.Response]:
    return client.post(
        "/api/auth/register",
        json={
            "email": f"race-owner-{i}@example.com",
            "password": secrets.token_urlsafe(16),
            "setup_token": token,
        },
    )


Account = tuple[uuid.UUID, str, str]  # id, session cookie header, password


async def _seed(scratch: Scratch, admins: tuple[str, ...]) -> dict[str, Account]:
    """The named admins plus one ordinary member, so self-deletion by the last
    admin is the guarded multi-user case, not the solo-host carve-out."""
    password = secrets.token_urlsafe(16)
    digest = hash_password(password)
    now = datetime.now(UTC)
    users = {
        label: User(
            email=f"{label}@example.com",
            password_hash=digest,
            is_instance_admin=label != "member",
            email_verified=True,
            email_verified_at=now,
        )
        for label in (*admins, "member")
    }
    async with scratch.sessions() as s:
        s.add_all(users.values())
        await s.commit()
    cookie_name = get_settings().session_cookie_name
    accounts: dict[str, Account] = {}
    for label, u in users.items():
        payload = auth_routes._compose_session_payload(
            user_id=str(u.id), session_token_version=u.session_token_version
        )
        accounts[label] = (u.id, f"{cookie_name}={sign_session(payload)}", password)
    return accounts


Op = Literal["revoke", "disable", "delete", "make_admin", "enable"]

ADMIN_PATHS: dict[Op, str] = {
    "revoke": "revoke-admin",
    "disable": "disable",
    "make_admin": "make-admin",
    "enable": "enable",
}


def _admin_op(
    client: httpx.AsyncClient, op: Op, *, actor: Account, target: Account
) -> Callable[[], Coroutine[Any, Any, httpx.Response]]:
    """revoke / disable / make_admin / enable ``target`` as ``actor``; delete
    is ``target`` deleting its own account (``actor`` must be the same
    account)."""
    if op == "delete":
        assert actor == target, "an account can only delete itself"
        return lambda: client.request(
            "DELETE",
            "/api/account",
            json={"current_password": target[2]},
            headers={"cookie": target[1]},
        )
    path = ADMIN_PATHS[op]
    return lambda: client.post(f"/api/admin/users/{target[0]}/{path}", headers={"cookie": actor[1]})


async def _set_disabled(scratch: Scratch, account: Account) -> None:
    async with scratch.sessions() as s:
        user = await s.get(User, account[0])
        assert user is not None
        user.disabled = True
        await s.commit()


async def _member_state(scratch: Scratch, account: Account) -> tuple[bool, bool] | None:
    """(is_instance_admin, disabled), or None once the row is gone."""
    async with scratch.sessions() as s:
        row = (
            await s.execute(
                select(User.is_instance_admin, User.disabled).where(User.id == account[0])
            )
        ).one_or_none()
        return None if row is None else (bool(row[0]), bool(row[1]))


async def _race_in_order(
    gate: LockGate, sends: list[Callable[[], Coroutine[Any, Any, httpx.Response]]]
) -> list[httpx.Response]:
    """Queue the requests on the held lock one at a time, in list order, then
    release. Postgres grants a released lock to its waiters in queue order."""
    tasks: list[asyncio.Task[httpx.Response]] = []
    for send in sends:
        tasks.append(asyncio.create_task(send()))
        waiting = await gate.wait_for(len(tasks), tasks)
    assert len(waiting) == len(sends)
    await gate.release()
    return await _finish(tasks)


async def _enabled_admin(scratch: Scratch, account: Account) -> bool:
    return (
        await _count(
            scratch,
            User.id == account[0],
            User.is_instance_admin.is_(True),
            User.disabled.is_(False),
        )
        == 1
    )


# ---------------------------------------------------------------------------
# Bootstrap


async def test_concurrent_bootstrap_creates_exactly_one_owner(
    scratch: Scratch, client: httpx.AsyncClient, setup_token: str
) -> None:
    racers = 6
    async with LockGate(scratch.engine, BOOTSTRAP_KEY) as gate:
        tasks = [asyncio.create_task(_register(client, i, setup_token)) for i in range(racers)]
        waiting = await gate.wait_for(racers, tasks)
        # One backend per request: the requests really hold separate
        # connections and are all inside the handler at the same time.
        assert len(waiting) == racers
        assert await gate.own_pid() not in waiting
        await gate.release()
        responses = await _finish(tasks)

    _assert_no_server_errors(responses)
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201] + [403] * (racers - 1), [(r.status_code, r.text) for r in responses]
    assert {_code(r) for r in responses if r.status_code == 403} == {"invite_required"}

    winner = next(r for r in responses if r.status_code == 201).json()
    assert await _count(scratch) == 1
    assert await _count(scratch, User.is_instance_admin.is_(True)) == 1
    assert await _count(scratch, User.email == winner["email"]) == 1
    # The winner's commit closed the bootstrap path.
    assert st.active_setup_token() is None


async def test_bootstrap_refusals_without_a_token_still_hold_under_the_lock(
    scratch: Scratch, client: httpx.AsyncClient, setup_token: str
) -> None:
    """Racers with no token or a wrong token never become the owner, even
    when they reach the empty-table check before the real owner commits."""
    async with LockGate(scratch.engine, BOOTSTRAP_KEY) as gate:
        tasks = [
            asyncio.create_task(_register(client, 0, "")),
            asyncio.create_task(_register(client, 1, st.generate_setup_token())),
        ]
        await gate.wait_for(2, tasks)
        tasks.append(asyncio.create_task(_register(client, 2, setup_token)))
        await gate.wait_for(3, tasks)
        await gate.release()
        responses = await _finish(tasks)

    _assert_no_server_errors(responses)
    assert [r.status_code for r in responses] == [403, 403, 201]
    assert [_code(r) for r in responses[:2]] == ["setup_token_required", "setup_token_invalid"]
    assert await _count(scratch) == 1
    assert await _count(scratch, User.email == "race-owner-2@example.com") == 1


# ---------------------------------------------------------------------------
# Last admin


OPS: tuple[Op, ...] = ("revoke", "disable", "delete")


@pytest.mark.parametrize("first", OPS)
@pytest.mark.parametrize("second", OPS)
async def test_racing_admin_removals_leave_an_enabled_admin(
    scratch: Scratch, client: httpx.AsyncClient, first: Op, second: Op
) -> None:
    """Two requests that would each remove one of the last two enabled admins.

    ``first`` targets admin A (sent by B, or by A for delete) and queues on
    the lock first; ``second`` targets B. Both have authenticated and loaded
    their target before either runs its check. Every ordered pair of
    revoke / disable / delete is covered, so each mixed pair runs in both
    orders."""
    acc = await _seed(scratch, ("a", "b"))
    a, b = acc["a"], acc["b"]
    async with LockGate(scratch.engine, ADMIN_KEY) as gate:
        responses = await _race_in_order(
            gate,
            [
                _admin_op(client, first, actor=a if first == "delete" else b, target=a),
                _admin_op(client, second, actor=b if second == "delete" else a, target=b),
            ],
        )

    _assert_no_server_errors(responses)
    detail = [(r.status_code, r.text) for r in responses]
    assert responses[0].status_code in (200, 204), detail
    # A is gone as an enabled admin. B deleting itself is the last-admin
    # refusal; revoke / disable of B were sent by A, who is no longer an
    # admin by the time its request holds the lock.
    if second == "delete":
        assert (responses[1].status_code, _code(responses[1])) == (
            409,
            "last_admin_transfer_required",
        ), detail
    else:
        assert (responses[1].status_code, _code(responses[1])) == (
            403,
            "instance_admin_required",
        ), detail
    assert not await _enabled_admin(scratch, a)
    assert await _enabled_admin(scratch, b)


async def test_admin_removal_storm_leaves_an_enabled_admin(
    scratch: Scratch, client: httpx.AsyncClient
) -> None:
    """All six removals (revoke, disable, delete for both admins) at once."""
    acc = await _seed(scratch, ("a", "b"))
    pairs = ((acc["a"], acc["b"]), (acc["b"], acc["a"]))
    sends = [
        _admin_op(client, op, actor=target if op == "delete" else other, target=target)
        for op in OPS
        for target, other in pairs
    ]
    async with LockGate(scratch.engine, ADMIN_KEY) as gate:
        tasks = [asyncio.create_task(send()) for send in sends]
        waiting = await gate.wait_for(len(sends), tasks)
        assert len(waiting) == len(sends)
        await gate.release()
        responses = await _finish(tasks)

    _assert_no_server_errors(responses)
    # 401: an admin disabled while its own delete was queued (ownchart#95).
    assert {r.status_code for r in responses} <= {200, 204, 401, 403, 404, 409}, [
        (r.status_code, r.text) for r in responses
    ]
    assert await _active_admins(scratch) >= 1
    assert await _count(scratch, User.email == "member@example.com") == 1


# (first op, its actor, its target, second op, its actor, its target,
#  the second's status and code). Three admins, so no last-admin guard fires:
# the second request must notice the first changed its actor or target while
# it waited on the lock.
STALE_CASES = [
    ("delete", "b", "b", "revoke", "a", "b", 404, "user_not_found"),
    ("delete", "b", "b", "disable", "a", "b", 404, "user_not_found"),
    ("delete", "a", "a", "revoke", "a", "c", 403, "instance_admin_required"),
    ("delete", "a", "a", "disable", "a", "c", 403, "instance_admin_required"),
    ("revoke", "a", "b", "revoke", "b", "c", 403, "instance_admin_required"),
    ("revoke", "a", "b", "disable", "b", "c", 403, "instance_admin_required"),
    ("disable", "a", "b", "revoke", "b", "c", 403, "instance_admin_required"),
    ("disable", "a", "b", "disable", "b", "c", 403, "instance_admin_required"),
]


@pytest.mark.parametrize(
    ("op1", "actor1", "target1", "op2", "actor2", "target2", "status", "code"), STALE_CASES
)
async def test_queued_admin_request_rereads_actor_and_target(
    scratch: Scratch,
    client: httpx.AsyncClient,
    op1: Op,
    actor1: str,
    target1: str,
    op2: Op,
    actor2: str,
    target2: str,
    status: int,
    code: str,
) -> None:
    acc = await _seed(scratch, ("a", "b", "c"))
    async with LockGate(scratch.engine, ADMIN_KEY) as gate:
        responses = await _race_in_order(
            gate,
            [
                _admin_op(client, op1, actor=acc[actor1], target=acc[target1]),
                _admin_op(client, op2, actor=acc[actor2], target=acc[target2]),
            ],
        )

    _assert_no_server_errors(responses)
    detail = [(r.status_code, r.text) for r in responses]
    assert responses[0].status_code in (200, 204), detail
    assert (responses[1].status_code, _code(responses[1])) == (status, code), detail
    if target2 == "c":
        assert await _enabled_admin(scratch, acc["c"])
    assert await _active_admins(scratch) == 2


# ---------------------------------------------------------------------------
# Grants and account flips by a caller who lost admin while queued (ownchart#93)
#
# make-admin, enable and disable-of-a-non-admin change nothing about the admin
# count, so before #93 they ran without the lock and acted on the caller's
# pre-lock admin status. Admins A and B plus an ordinary member: B removes A,
# A acts on the member. The member is disabled first when A's action is enable,
# so every action would change it.

GRANTS: tuple[Op, ...] = ("make_admin", "enable", "disable")
REMOVALS: tuple[Op, ...] = ("revoke", "disable")


def _member_after(grant: Op, before: tuple[bool, bool]) -> tuple[bool, bool]:
    is_admin, disabled = before
    if grant == "make_admin":
        return True, disabled
    return is_admin, grant == "disable"


@pytest.mark.parametrize("grant", GRANTS)
@pytest.mark.parametrize("removal", REMOVALS)
async def test_caller_removed_while_queued_cannot_grant_or_flip(
    scratch: Scratch, client: httpx.AsyncClient, removal: Op, grant: Op
) -> None:
    acc = await _seed(scratch, ("a", "b"))
    a, b, member = acc["a"], acc["b"], acc["member"]
    if grant == "enable":
        await _set_disabled(scratch, member)
    before = await _member_state(scratch, member)
    assert before is not None

    async with LockGate(scratch.engine, ADMIN_KEY) as gate:
        responses = await _race_in_order(
            gate,
            [
                _admin_op(client, removal, actor=b, target=a),
                _admin_op(client, grant, actor=a, target=member),
            ],
        )

    _assert_no_server_errors(responses)
    detail = [(r.status_code, r.text) for r in responses]
    assert responses[0].status_code == 200, detail
    assert (responses[1].status_code, _code(responses[1])) == (
        403,
        "instance_admin_required",
    ), detail
    assert await _member_state(scratch, member) == before
    assert not await _enabled_admin(scratch, a)
    assert await _enabled_admin(scratch, b)


@pytest.mark.parametrize("grant", GRANTS)
@pytest.mark.parametrize("removal", REMOVALS)
async def test_grant_queued_before_the_removal_lands(
    scratch: Scratch, client: httpx.AsyncClient, removal: Op, grant: Op
) -> None:
    """The other order: A still holds admin when its request gets the lock."""
    acc = await _seed(scratch, ("a", "b"))
    a, b, member = acc["a"], acc["b"], acc["member"]
    if grant == "enable":
        await _set_disabled(scratch, member)
    before = await _member_state(scratch, member)
    assert before is not None

    async with LockGate(scratch.engine, ADMIN_KEY) as gate:
        responses = await _race_in_order(
            gate,
            [
                _admin_op(client, grant, actor=a, target=member),
                _admin_op(client, removal, actor=b, target=a),
            ],
        )

    _assert_no_server_errors(responses)
    assert [r.status_code for r in responses] == [200, 200], [
        (r.status_code, r.text) for r in responses
    ]
    assert await _member_state(scratch, member) == _member_after(grant, before)
    assert not await _enabled_admin(scratch, a)
    assert await _enabled_admin(scratch, b)


# ---------------------------------------------------------------------------
# Target deleted while the request waits (ownchart#93)
#
# Two windows: the target deleted while the admin request is queued on the
# lock, and the deletion still in flight when the request re-reads the target.
# Since ownchart#95 a self-delete takes the admin lock too, so through the API
# it can only get ahead of a queued request by queueing first; a direct DELETE
# stands in for any other path that removes the row without the lock.


async def _delete_member_directly(conn: AsyncConnection, account: Account) -> None:
    """The last statement of ``delete_user_account``. A disabled account
    cannot reach DELETE /api/account, and the in-flight case needs the delete
    held open, so these tests issue it themselves."""
    await conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": account[0]})


@pytest.mark.parametrize("grant", GRANTS)
async def test_target_deleted_while_queued_is_a_clean_404(
    scratch: Scratch, client: httpx.AsyncClient, grant: Op
) -> None:
    acc = await _seed(scratch, ("a", "b"))
    a, member = acc["a"], acc["member"]
    if grant == "enable":
        await _set_disabled(scratch, member)

    async with LockGate(scratch.engine, ADMIN_KEY) as gate:
        if grant == "enable":
            tasks = [asyncio.create_task(_admin_op(client, grant, actor=a, target=member)())]
            await gate.wait_for(1, tasks)
            async with scratch.engine.begin() as conn:
                await _delete_member_directly(conn, member)
            assert await _member_state(scratch, member) is None
            await gate.release()
            responses = await _finish(tasks)
        else:
            # Both have read the member before either holds the lock.
            deleted, *responses = await _race_in_order(
                gate,
                [
                    _admin_op(client, "delete", actor=member, target=member),
                    _admin_op(client, grant, actor=a, target=member),
                ],
            )
            assert deleted.status_code == 204, deleted.text

    _assert_no_server_errors(responses)
    assert (responses[0].status_code, _code(responses[0])) == (404, "user_not_found"), [
        (r.status_code, r.text) for r in responses
    ]
    assert await _member_state(scratch, member) is None
    assert await _enabled_admin(scratch, a)


async def _wait_for_row_lock_waiter(
    engine: AsyncEngine, tasks: list[asyncio.Task[httpx.Response]]
) -> None:
    """Poll from a fresh autocommit connection (pg_stat_activity is a
    per-transaction snapshot) until a backend in this database waits on a
    row: a transaction or tuple lock, not an advisory one."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_SECONDS
    async with engine.connect() as raw:
        conn = await raw.execution_options(isolation_level="AUTOCOMMIT")
        while True:
            waiting = int(
                (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                            "AND wait_event IN ('transactionid', 'tuple')"
                        )
                    )
                ).scalar_one()
            )
            if waiting:
                return
            finished = [t for t in tasks if t.done()]
            if finished:
                detail = [
                    t.exception() or (t.result().status_code, t.result().text) for t in finished
                ]
                pytest.fail(f"the request finished before waiting on the row: {detail}")
            if loop.time() > deadline:
                pytest.fail("the request never waited on the target row")
            await asyncio.sleep(0.02)


async def _commit_after_row_wait(
    engine: AsyncEngine, deleter: AsyncConnection, tasks: list[asyncio.Task[httpx.Response]]
) -> list[httpx.Response]:
    """Commit the held delete once the request waits on the row. If the wait
    check fails, cancel the request so it does not outlive the test."""
    try:
        await _wait_for_row_lock_waiter(engine, tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    await deleter.commit()
    return await _finish(tasks)


@pytest.mark.parametrize("grant", GRANTS)
async def test_target_deletion_in_flight_at_reread_is_a_clean_404(
    scratch: Scratch, client: httpx.AsyncClient, grant: Op
) -> None:
    """The delete has removed the row but not committed when the request
    re-reads the target under the lock. The re-read takes a row lock, waits
    for the delete, and finds nothing. Without the row lock it would read the
    still-visible row and its UPDATE would then match zero rows (500)."""
    acc = await _seed(scratch, ("a", "b"))
    a, member = acc["a"], acc["member"]
    if grant == "enable":
        await _set_disabled(scratch, member)

    async with scratch.engine.connect() as deleter:
        await _delete_member_directly(deleter, member)
        tasks = [asyncio.create_task(_admin_op(client, grant, actor=a, target=member)())]
        responses = await _commit_after_row_wait(scratch.engine, deleter, tasks)

    _assert_no_server_errors(responses)
    assert (responses[0].status_code, _code(responses[0])) == (404, "user_not_found"), [
        (r.status_code, r.text) for r in responses
    ]
    assert await _member_state(scratch, member) is None
    assert await _enabled_admin(scratch, a)


# ---------------------------------------------------------------------------
# Member self-delete racing a grant to that member (ownchart#95)
#
# Sole admin A, member M and a bystander who stays throughout. M deletes its
# account, A grants M admin, and A revokes or deletes itself. M authenticated
# as a non-admin before the lock. Before #95 M's delete skipped the lock on
# that stale flag: with the grant committed first and A's removal counting M
# as the other enabled admin, M's delete then removed the last one.

Step = Literal["grant", "member_delete", "removal"]
REMOVAL_OPS: tuple[Op, ...] = ("revoke", "delete")


def _expected(order: tuple[Step, ...], removal: Op) -> dict[Step, tuple[int, str | None]]:
    """Each step's (status, code) when the steps run one at a time in ``order``."""
    removed_ok = (200 if removal == "revoke" else 204, None)
    removal_refused = (
        409,
        "last_admin" if removal == "revoke" else "last_admin_transfer_required",
    )
    member_admin = member_gone = admin_gone = False
    out: dict[Step, tuple[int, str | None]] = {}
    for step in order:
        if step == "grant":
            out[step] = (404, "user_not_found") if member_gone else (200, None)
            member_admin = not member_gone
        elif step == "member_delete":
            if member_admin and admin_gone:
                out[step] = (409, "last_admin_transfer_required")
            else:
                out[step] = (204, None)
                member_gone = True
        else:
            if member_admin and not member_gone:
                out[step] = removed_ok
                admin_gone = True
            else:
                out[step] = removal_refused
    return out


async def _add_bystander(scratch: Scratch) -> uuid.UUID:
    async with scratch.sessions() as s:
        user = User(
            email="bystander@example.com",
            password_hash=hash_password(secrets.token_urlsafe(16)),
            email_verified=True,
            email_verified_at=datetime.now(UTC),
        )
        s.add(user)
        await s.commit()
        return user.id


@pytest.mark.parametrize("removal", REMOVAL_OPS)
@pytest.mark.parametrize(
    "order",
    list(itertools.permutations(("grant", "member_delete", "removal"))),
    ids="-".join,
)
async def test_member_self_delete_racing_a_grant_leaves_an_enabled_admin(
    scratch: Scratch, client: httpx.AsyncClient, order: tuple[Step, ...], removal: Op
) -> None:
    acc = await _seed(scratch, ("a",))
    a, member = acc["a"], acc["member"]
    bystander = await _add_bystander(scratch)
    sends: dict[Step, Callable[[], Coroutine[Any, Any, httpx.Response]]] = {
        "grant": _admin_op(client, "make_admin", actor=a, target=member),
        "member_delete": _admin_op(client, "delete", actor=member, target=member),
        "removal": _admin_op(client, removal, actor=a, target=a),
    }
    async with LockGate(scratch.engine, ADMIN_KEY) as gate:
        responses = await _race_in_order(gate, [sends[step] for step in order])

    _assert_no_server_errors(responses)
    got = {step: (r.status_code, _code(r)) for step, r in zip(order, responses, strict=True)}
    assert got == _expected(order, removal), [(r.status_code, r.text) for r in responses]
    assert await _count(scratch, User.id == bystander) == 1
    assert await _active_admins(scratch) == 1


# ---------------------------------------------------------------------------
# The harness must be able to fail. With the lock replaced by a stand-in
# that holds every request at its commit until all of them get there (so
# every check runs before any write lands), the same races break the
# invariants. If these ever pass with the lock gone, the tests above prove
# nothing.


def _no_lock_commit_together(
    monkeypatch: pytest.MonkeyPatch, racers: int
) -> Callable[[AsyncSession], Coroutine[Any, Any, bool]]:
    barrier = asyncio.Barrier(racers)

    async def no_lock(db: AsyncSession) -> bool:
        real_commit = db.commit

        async def commit_together() -> None:
            await asyncio.wait_for(barrier.wait(), WAIT_SECONDS)
            await real_commit()

        monkeypatch.setattr(db, "commit", commit_together)
        # Report "locked" so the post-lock re-read still runs: only the lock
        # itself is missing.
        return True

    return no_lock


async def test_harness_detects_a_missing_bootstrap_lock(
    scratch: Scratch,
    client: httpx.AsyncClient,
    setup_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        auth_routes, "_serialize_bootstrap", _no_lock_commit_together(monkeypatch, 2)
    )
    responses = await _finish(
        [asyncio.create_task(_register(client, i, setup_token)) for i in range(2)]
    )
    assert [r.status_code for r in responses] == [201, 201]
    assert await _count(scratch, User.is_instance_admin.is_(True)) == 2


@pytest.mark.parametrize("op", OPS)
async def test_harness_detects_a_missing_admin_lock(
    scratch: Scratch, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, op: Op
) -> None:
    stand_in = _no_lock_commit_together(monkeypatch, 2)
    # account.py imports the helper by name, so patch both modules.
    monkeypatch.setattr(admin_routes, "serialize_admin_mutation", stand_in)
    monkeypatch.setattr(account_routes, "serialize_admin_mutation", stand_in)
    acc = await _seed(scratch, ("a", "b"))
    a, b = acc["a"], acc["b"]
    sends = [
        _admin_op(client, op, actor=a if op == "delete" else b, target=a),
        _admin_op(client, op, actor=b if op == "delete" else a, target=b),
    ]
    responses = await _finish([asyncio.create_task(send()) for send in sends])
    assert all(r.status_code in (200, 204) for r in responses), [
        (r.status_code, r.text) for r in responses
    ]
    assert await _active_admins(scratch) == 0


async def test_harness_detects_a_missing_target_row_lock(
    scratch: Scratch, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-flight deletion test above must fail without the row lock on
    the re-read: the request then reads the uncommitted-deleted row, and its
    UPDATE matches zero rows once the delete commits."""

    async def reread_without_row_lock(
        db: AsyncSession, admin: User, target_id: uuid.UUID
    ) -> User:
        target = await db.get(User, target_id, populate_existing=True)
        assert target is not None
        return target

    monkeypatch.setattr(admin_routes, "_reload_after_lock", reread_without_row_lock)
    acc = await _seed(scratch, ("a", "b"))
    a, member = acc["a"], acc["member"]

    async with scratch.engine.connect() as deleter:
        await _delete_member_directly(deleter, member)
        tasks = [asyncio.create_task(_admin_op(client, "make_admin", actor=a, target=member)())]
        responses = await _commit_after_row_wait(scratch.engine, deleter, tasks)

    assert responses[0].status_code == 500, responses[0].text


async def test_harness_detects_a_member_delete_without_the_lock(
    scratch: Scratch, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pre-#95 account route: a non-admin's delete takes no lock and
    trusts its pre-lock read. Held between that read and the delete while
    the grant and A's revoke land, it removes the last enabled admin."""
    reached = asyncio.Event()
    proceed = asyncio.Event()

    async def no_lock(db: AsyncSession) -> bool:
        return False

    async def held_delete(db: AsyncSession, user: User) -> dict[str, int]:
        reached.set()
        await asyncio.wait_for(proceed.wait(), WAIT_SECONDS)
        return await delete_user_account(db, user)

    monkeypatch.setattr(account_routes, "serialize_admin_mutation", no_lock)
    monkeypatch.setattr(account_routes, "delete_user_account", held_delete)
    acc = await _seed(scratch, ("a",))
    a, member = acc["a"], acc["member"]
    bystander = await _add_bystander(scratch)

    deleting = asyncio.create_task(_admin_op(client, "delete", actor=member, target=member)())
    try:
        await asyncio.wait_for(reached.wait(), WAIT_SECONDS)
        granted = await _admin_op(client, "make_admin", actor=a, target=member)()
        revoked = await _admin_op(client, "revoke", actor=a, target=a)()
    finally:
        proceed.set()
    deleted = await asyncio.wait_for(deleting, WAIT_SECONDS)

    assert [granted.status_code, revoked.status_code, deleted.status_code] == [200, 200, 204]
    assert await _count(scratch, User.id == bystander) == 1
    assert await _active_admins(scratch) == 0


# ---------------------------------------------------------------------------
# Monthly AI budget (ownchart#31, audit D5)
#
# Each racer is a full ``call_with_tool`` on its own session and connection,
# against a fake billed provider. The gate holds the user's budget lock (the
# two-int4 form, so pg_locks shows objsubid = 2) until every racer is queued
# on it; after that only the lock orders the checks.

BUDGET_MODEL = "claude-haiku-4-5"  # $0.80 in / $4.00 out per MTok
BUDGET_MAX_TOKENS = 10_000  # reservation ~= $0.04, almost all of it output
RESERVATION_USD = 0.04
# What the fake provider reports: 1000 in + 500 out = $0.0028.
ACTUAL_USAGE = {"input_tokens": 1000, "output_tokens": 500}
ACTUAL_USD = 0.0028


class BudgetGate:
    """Holds one user's budget lock on its own connection."""

    def __init__(self, engine: AsyncEngine, user_id: uuid.UUID) -> None:
        self._engine = engine
        self._uid = str(user_id)
        self._conn: AsyncConnection | None = None
        self._objid = 0

    async def __aenter__(self) -> BudgetGate:
        self._conn = await self._engine.connect()
        await self._conn.execute(
            text("SELECT pg_advisory_xact_lock(:ns, hashtext(:uid))"),
            {"ns": budget.BUDGET_LOCK_NAMESPACE, "uid": self._uid},
        )
        h = (
            await self._conn.execute(text("SELECT hashtext(:uid)"), {"uid": self._uid})
        ).scalar_one()
        self._objid = int(h) & 0xFFFFFFFF
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._conn is not None:
            await self._conn.rollback()
            await self._conn.close()
            self._conn = None

    async def wait_for(self, count: int, tasks: list[asyncio.Task[Any]]) -> None:
        assert self._conn is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + WAIT_SECONDS
        while True:
            rows = await self._conn.execute(
                text(
                    "SELECT pid FROM pg_locks WHERE locktype = 'advisory' "
                    "AND database = (SELECT oid FROM pg_database "
                    "WHERE datname = current_database()) "
                    "AND classid = :ns AND objid = :obj AND objsubid = 2 AND NOT granted"
                ),
                {"ns": budget.BUDGET_LOCK_NAMESPACE, "obj": self._objid},
            )
            if len({int(r[0]) for r in rows}) >= count:
                return
            finished = [t for t in tasks if t.done()]
            if finished:
                pytest.fail(f"a call finished before reaching the budget lock: "
                            f"{[t.exception() for t in finished]}")
            if loop.time() > deadline:
                pytest.fail(f"fewer than {count} calls reached the budget lock")
            await asyncio.sleep(0.02)

    async def release(self) -> None:
        assert self._conn is not None
        await self._conn.commit()


class FakeBilledProvider:
    """A billed provider whose calls park until ``answer`` is set."""

    key = "anthropic"
    label = "Fake"

    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.entered = asyncio.Event()
        self.answer = asyncio.Event()
        self.fail = fail

    def is_configured(self) -> bool:
        return True

    async def call(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        self.entered.set()
        await asyncio.wait_for(self.answer.wait(), WAIT_SECONDS)
        if self.fail:
            raise RuntimeError("provider overloaded")
        return LlmResponse(
            raw_text="ok", tool_input=None, stop_reason="end_turn",
            usage=dict(ACTUAL_USAGE), provider=self.key, model=request.model,
        )


BUDGET_PROMPT = Prompt(
    id="budget_race", version=1, model=BUDGET_MODEL, purpose="budget_race",
    system="test", user_template="hello",
)


async def _allow_egress(*_args: Any, **_kwargs: Any) -> None:
    return None


@pytest.fixture
def billed(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeBilledProvider]:
    """Install a fresh fake provider; consent/membership policy is not under test."""
    monkeypatch.setattr(llm_client, "authorize_egress", _allow_egress)
    # Racers queue on the gate for as long as CI takes to start them all;
    # the production 10 s lock_timeout is not what these tests measure.
    monkeypatch.setattr(budget, "_LOCK_TIMEOUT", f"{int(WAIT_SECONDS) * 2}s")

    def install(*, fail: bool = False) -> FakeBilledProvider:
        provider = FakeBilledProvider(fail=fail)
        monkeypatch.setattr(
            llm_client, "resolve_provider",
            lambda pref=None, *, extra_configured=frozenset(): provider,
        )
        return provider

    return install


async def _budget_user(scratch: Scratch, ceiling_usd: float) -> uuid.UUID:
    user = User(
        email=f"budget-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password(secrets.token_urlsafe(16)),
        phi_consent_granted=True,
    )
    async with scratch.sessions() as s:
        s.add(user)
        await s.flush()
        s.add(UserSetting(user_id=user.id, key="ai.monthly_spend_ceiling_usd", value=ceiling_usd))
        await s.commit()
    return user.id


async def _call(scratch: Scratch, user_id: uuid.UUID) -> uuid.UUID:
    async with scratch.sessions() as s:
        user = await s.get(User, user_id)
        assert user is not None
        result = await llm_client.call_with_tool(
            s, user, BUDGET_PROMPT, user_vars={}, purpose="budget_race",
            max_tokens=BUDGET_MAX_TOKENS,
        )
        return result.model_run_id


async def _runs(scratch: Scratch, user_id: uuid.UUID) -> list[ModelRun]:
    async with scratch.sessions() as s:
        return list((await s.execute(
            select(ModelRun).where(ModelRun.user_id == user_id).order_by(ModelRun.created_at)
        )).scalars().all())


def _state(run: ModelRun) -> str | None:
    rec = budget.reservation_record(run.usage)
    return None if rec is None else str(rec.get("state"))


async def _race_budget(
    scratch: Scratch, user_id: uuid.UUID, provider: FakeBilledProvider, racers: int,
) -> tuple[list[asyncio.Task[uuid.UUID]], list[asyncio.Task[uuid.UUID]]]:
    """Queue ``racers`` calls on the held budget lock, release it, and wait
    until the admitted ones sit in the provider and the rest are refused.
    Returns (admitted, refused); admitted tasks are still in flight."""
    async with BudgetGate(scratch.engine, user_id) as gate:
        tasks = [asyncio.create_task(_call(scratch, user_id)) for _ in range(racers)]
        await gate.wait_for(racers, tasks)
        await gate.release()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_SECONDS
    while True:
        done = [t for t in tasks if t.done()]
        if len(done) + provider.calls == racers:
            break
        if loop.time() > deadline:
            pytest.fail(f"{len(done)} refused + {provider.calls} admitted != {racers}")
        await asyncio.sleep(0.02)
    refused = [t for t in tasks if t.done()]
    for t in refused:
        exc = t.exception()
        assert isinstance(exc, MonthlyBudgetExceeded), repr(exc)
        assert exc.status_code == 402
    return [t for t in tasks if not t.done()], refused


@pytest.mark.parametrize("capacity", [1, 2])
async def test_concurrent_calls_reserve_no_more_than_the_ceiling_fits(
    scratch: Scratch, billed: Callable[..., FakeBilledProvider], capacity: int,
) -> None:
    # Each call reserves ~$0.04. The ceiling sits half a reservation past
    # `capacity` of them: that many fit, the next one does not.
    user_id = await _budget_user(scratch, (capacity - 0.5) * RESERVATION_USD)
    provider = billed()
    racers = 6

    admitted, refused = await _race_budget(scratch, user_id, provider, racers)

    assert provider.calls == capacity
    assert len(admitted) == capacity and len(refused) == racers - capacity
    # While the admitted calls are in flight: one committed reservation
    # each, at $0 on the books, nothing written for the refusals.
    runs = await _runs(scratch, user_id)
    assert [_state(r) for r in runs] == ["reserved"] * capacity
    assert all(float(r.estimated_cost_usd or 0) == 0.0 for r in runs)
    reserved = [budget.reservation_record(r.usage) or {} for r in runs]
    assert all(float(rec["reserved_usd"]) >= RESERVATION_USD for rec in reserved)

    provider.answer.set()
    ids = await asyncio.wait_for(asyncio.gather(*admitted), WAIT_SECONDS)

    runs = await _runs(scratch, user_id)
    assert sorted(r.id for r in runs) == sorted(ids)
    assert [_state(r) for r in runs] == ["settled"] * capacity
    assert all(float(r.estimated_cost_usd or 0) == pytest.approx(ACTUAL_USD) for r in runs)
    assert all(r.error is None and r.output_hash for r in runs)

    # Settled spend (capacity * $0.0028) is well under the ceiling, so the
    # freed reservations are capacity again: the next call goes through.
    provider = billed()
    provider.answer.set()
    await asyncio.wait_for(_call(scratch, user_id), WAIT_SECONDS)
    assert provider.calls == 1
    async with scratch.sessions() as s:
        spent = await budget.month_to_date_spend_usd(s, user_id)
    assert spent == pytest.approx((capacity + 1) * ACTUAL_USD)


async def test_failed_call_releases_its_reservation(
    scratch: Scratch, billed: Callable[..., FakeBilledProvider],
) -> None:
    user_id = await _budget_user(scratch, 0.5 * RESERVATION_USD)  # room for one
    provider = billed(fail=True)
    provider.answer.set()
    await asyncio.wait_for(_call(scratch, user_id), WAIT_SECONDS)

    (run,) = await _runs(scratch, user_id)
    assert _state(run) == "settled"  # settled at the real cost of a failure: $0
    assert float(run.estimated_cost_usd or 0) == 0.0
    assert run.error is not None and "RuntimeError" in run.error

    provider = billed()
    provider.answer.set()
    await asyncio.wait_for(_call(scratch, user_id), WAIT_SECONDS)
    assert provider.calls == 1


async def test_cancelled_call_releases_its_reservation(
    scratch: Scratch, billed: Callable[..., FakeBilledProvider],
) -> None:
    user_id = await _budget_user(scratch, 0.5 * RESERVATION_USD)
    provider = billed()
    task = asyncio.create_task(_call(scratch, user_id))
    await asyncio.wait_for(provider.entered.wait(), WAIT_SECONDS)

    # In flight, the reservation fills the budget.
    blocked = billed()
    with pytest.raises(MonthlyBudgetExceeded):
        await _call(scratch, user_id)
    assert blocked.calls == 0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    (run,) = await _runs(scratch, user_id)
    assert _state(run) == "released"
    assert float(run.estimated_cost_usd or 0) == 0.0
    assert run.error == "aborted CancelledError"

    provider = billed()
    provider.answer.set()
    await asyncio.wait_for(_call(scratch, user_id), WAIT_SECONDS)
    assert provider.calls == 1


async def test_stale_reservation_expires_instead_of_wedging_the_budget(
    scratch: Scratch, billed: Callable[..., FakeBilledProvider],
) -> None:
    """A process killed mid-call leaves a reservation nobody settles."""
    user_id = await _budget_user(scratch, 0.5 * RESERVATION_USD)
    orphan_id = uuid.uuid4()
    async with scratch.sessions() as s:
        s.add(ModelRun(
            id=orphan_id, provider="anthropic", model=BUDGET_MODEL, purpose="budget_race",
            user_id=user_id, prompt_version="budget_race@1", consent_state=True,
            estimated_cost_usd=0,
            usage={budget.RESERVATION_KEY: {"state": "reserved", "reserved_usd": 100.0}},
            created_at=datetime.now(UTC) - budget.RESERVATION_TTL - timedelta(minutes=1),
        ))
        await s.commit()

    provider = billed()
    provider.answer.set()
    await asyncio.wait_for(_call(scratch, user_id), WAIT_SECONDS)
    assert provider.calls == 1

    async with scratch.sessions() as s:
        orphan = await s.get(ModelRun, orphan_id)
    assert orphan is not None
    assert _state(orphan) == "expired"
    assert orphan.error == budget.EXPIRED_ERROR
    assert float(orphan.estimated_cost_usd or 0) == 0.0


async def test_live_reservation_still_counts(
    scratch: Scratch, billed: Callable[..., FakeBilledProvider],
) -> None:
    """The same row inside the TTL blocks the call: expiry is by age only."""
    user_id = await _budget_user(scratch, 0.5 * RESERVATION_USD)
    async with scratch.sessions() as s:
        s.add(ModelRun(
            provider="anthropic", model=BUDGET_MODEL, purpose="budget_race",
            user_id=user_id, prompt_version="budget_race@1", consent_state=True,
            estimated_cost_usd=0,
            usage={budget.RESERVATION_KEY: {"state": "reserved", "reserved_usd": 100.0}},
            created_at=datetime.now(UTC) - budget.RESERVATION_TTL + timedelta(minutes=1),
        ))
        await s.commit()
    provider = billed()
    with pytest.raises(MonthlyBudgetExceeded):
        await _call(scratch, user_id)
    assert provider.calls == 0
    runs = await _runs(scratch, user_id)
    assert [_state(r) for r in runs] == ["reserved"]


async def test_harness_detects_a_missing_budget_lock(
    scratch: Scratch, billed: Callable[..., FakeBilledProvider], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the lock, racers that all read before any of them reserves
    all get through: the pre-#31 overshoot the race test above rules out.
    The barrier sits after the reservation read, so every racer has read
    an empty budget before any of them inserts."""
    racers = 4
    arrived = 0
    everyone = asyncio.Event()
    real_live_reserved = budget._live_reserved

    async def no_lock(s: AsyncSession, user_id: uuid.UUID) -> None:
        return None

    async def read_then_wait(s: AsyncSession, user_id: uuid.UUID, now: datetime) -> float:
        nonlocal arrived
        reserved = await real_live_reserved(s, user_id, now)
        arrived += 1
        if arrived == racers:
            everyone.set()
        await asyncio.wait_for(everyone.wait(), WAIT_SECONDS)
        return reserved

    monkeypatch.setattr(budget, "_lock_user_budget", no_lock)
    monkeypatch.setattr(budget, "_live_reserved", read_then_wait)
    user_id = await _budget_user(scratch, 0.5 * RESERVATION_USD)  # room for one
    provider = billed()
    tasks = [asyncio.create_task(_call(scratch, user_id)) for _ in range(racers)]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_SECONDS
    while provider.calls < racers:
        if any(t.done() for t in tasks) or loop.time() > deadline:
            pytest.fail(f"only {provider.calls} of {racers} unlocked calls went out")
        await asyncio.sleep(0.02)
    provider.answer.set()
    await asyncio.wait_for(asyncio.gather(*tasks), WAIT_SECONDS)
    assert provider.calls == racers


# ---------------------------------------------------------------------------
# Isolation


@pytest.fixture(scope="module", autouse=True)
def no_scratch_left_behind() -> Iterator[None]:
    """After the module: every clone was dropped and the migrated template
    the clones came from still has no users. Not set up when the module is
    skipped."""
    yield

    async def check() -> tuple[list[str], int]:
        maintenance = _maintenance_engine()
        template = create_async_engine(DATABASE_URL, poolclass=NullPool)
        try:
            return await _scratch_databases(maintenance), await _users_in(template)
        finally:
            await maintenance.dispose()
            await template.dispose()

    leftover, users = asyncio.run(check())
    assert leftover == [], f"scratch databases left behind: {leftover}"
    assert users == 0, "the template database gained users"
