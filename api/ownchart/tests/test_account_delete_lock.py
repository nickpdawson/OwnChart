"""DELETE /api/account takes the admin-mutation lock on every call (ownchart#95).

The handler is called directly with a fake session. The live-Postgres races
are in ``test_pg_advisory_locks.py``; these pin the decisions the handler
makes from the re-read row instead of the pre-lock one.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from ownchart.routes import account as account_routes
from ownchart.routes.account import DeleteAccountRequest, delete_account

# Stand-in argon2 digests and password: verify_password is patched out.
HASH_1 = "-".join(("hash", "1"))
HASH_2 = "-".join(("hash", "2"))
PASSWORD = "-".join(("pw", "1"))


@dataclass
class FakeUser:
    id: uuid.UUID
    is_instance_admin: bool = False
    disabled: bool = False
    password_hash: str = HASH_1


class _Scalar:
    def __init__(self, value: int) -> None:
        self._value = value

    def scalar_one(self) -> int:
        return self._value


@dataclass
class FakeDB:
    """Records calls. ``counts`` answers the two last-admin count queries
    in order (other enabled admins, then other users)."""

    reread: FakeUser | None
    counts: list[int] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    get_kwargs: dict[str, Any] = field(default_factory=dict)

    async def get(self, _model: Any, _ident: Any, **kwargs: Any) -> FakeUser | None:
        self.calls.append("get")
        self.get_kwargs = kwargs
        return self.reread

    async def execute(self, _stmt: Any, *_a: Any, **_k: Any) -> _Scalar:
        self.calls.append("count")
        return _Scalar(self.counts.pop(0))


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"deleted": None}

    async def lock(db: FakeDB) -> bool:
        db.calls.append("lock")
        return True

    async def fake_delete(db: FakeDB, user: FakeUser) -> dict[str, int]:
        db.calls.append("delete")
        state["deleted"] = user
        return {}

    monkeypatch.setattr(account_routes, "serialize_admin_mutation", lock)
    monkeypatch.setattr(account_routes, "delete_user_account", fake_delete)
    monkeypatch.setattr(account_routes, "verify_password", lambda _p, _h: True)
    return state


def _code(exc: HTTPException) -> str | None:
    detail: Any = exc.detail
    return detail.get("code") if isinstance(detail, dict) else None


async def _call(db: FakeDB, user: FakeUser) -> int:
    request = Request({
        "type": "http", "method": "DELETE", "path": "/api/account",
        "query_string": b"", "headers": [], "client": ("198.51.100.20", 50000),
    })
    resp = await delete_account(
        DeleteAccountRequest(current_password=PASSWORD),
        request,
        user=user,  # type: ignore[arg-type]
        db=db,  # type: ignore[arg-type]
    )
    return resp.status_code


async def test_non_admin_takes_the_lock_and_rereads_with_a_row_lock(
    harness: dict[str, Any],
) -> None:
    uid = uuid.uuid4()
    db = FakeDB(reread=FakeUser(uid))
    assert await _call(db, FakeUser(uid)) == 204
    assert db.calls == ["lock", "get", "delete"]
    assert db.get_kwargs == {"populate_existing": True, "with_for_update": {"key_share": True}}
    assert harness["deleted"] is db.reread


async def test_member_granted_admin_while_queued_gets_the_last_admin_check(
    harness: dict[str, Any],
) -> None:
    """Pre-lock the caller is a member; under the lock it is the only enabled
    admin and other users remain, so the delete is refused."""
    uid = uuid.uuid4()
    db = FakeDB(reread=FakeUser(uid, is_instance_admin=True), counts=[0, 2])
    with pytest.raises(HTTPException) as exc:
        await _call(db, FakeUser(uid, is_instance_admin=False))
    assert exc.value.status_code == 409
    assert _code(exc.value) == "last_admin_transfer_required"
    assert db.calls == ["lock", "get", "count", "count"]
    assert harness["deleted"] is None


async def test_admin_revoked_while_queued_skips_the_last_admin_check(
    harness: dict[str, Any],
) -> None:
    uid = uuid.uuid4()
    db = FakeDB(reread=FakeUser(uid, is_instance_admin=False))
    assert await _call(db, FakeUser(uid, is_instance_admin=True)) == 204
    assert db.calls == ["lock", "get", "delete"]


async def test_admin_with_another_enabled_admin_is_deleted(harness: dict[str, Any]) -> None:
    uid = uuid.uuid4()
    db = FakeDB(reread=FakeUser(uid, is_instance_admin=True), counts=[1, 3])
    assert await _call(db, FakeUser(uid, is_instance_admin=True)) == 204
    assert db.calls == ["lock", "get", "count", "count", "delete"]


@pytest.mark.parametrize(
    ("reread", "status", "code"),
    [
        (None, 401, None),
        ("disabled", 401, None),
        ("password_changed", 403, "invalid_current_password"),
    ],
)
async def test_stale_caller_is_refused_under_the_lock(
    harness: dict[str, Any],
    reread: str | None,
    status: int,
    code: str | None,
) -> None:
    uid = uuid.uuid4()
    row: FakeUser | None = None
    if reread == "disabled":
        row = FakeUser(uid, disabled=True)
    elif reread == "password_changed":
        row = FakeUser(uid, password_hash=HASH_2)
    db = FakeDB(reread=row)
    with pytest.raises(HTTPException) as exc:
        await _call(db, FakeUser(uid))
    assert exc.value.status_code == status
    assert _code(exc.value) == code
    assert db.calls == ["lock", "get"]
    assert harness["deleted"] is None


async def test_without_a_lock_the_prelock_row_stands(
    monkeypatch: pytest.MonkeyPatch,
    harness: dict[str, Any],
) -> None:
    """Off Postgres ``serialize_admin_mutation`` returns False: no re-read."""

    async def no_lock(db: FakeDB) -> bool:
        db.calls.append("lock")
        return False

    monkeypatch.setattr(account_routes, "serialize_admin_mutation", no_lock)
    uid = uuid.uuid4()
    caller = FakeUser(uid)
    db = FakeDB(reread=None)
    assert await _call(db, caller) == 204
    assert db.calls == ["lock", "delete"]
    assert harness["deleted"] is caller
