"""Auth and device lifecycle hardening (ownchart#114, #120, #123).

  - #114: password change and device-token revoke refuse on the public demo
    at the route, behind the middleware.
  - #120: device pairing applies login's gates (case-insensitive lookup,
    disabled, unverified); bearer tokens expire after 90 idle days and are
    refused for unverified accounts; a password change revokes the user's
    other device tokens; sign-out bumps the session version (not on demo).
  - #123: sign-in and device events write audit rows without raw email;
    a 429 writes one row per lockout window; password re-checks are
    throttled; undismissing a Discover item appends instead of deleting.

Real route and dependency code with a fake session; no Postgres.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from ownchart.core import auth_audit, device_auth
from ownchart.core import rate_limit as rl
from ownchart.core.config import get_settings
from ownchart.core.security import hash_password, sign_session
from ownchart.models.audit_event import AuditEvent
from ownchart.models.device_token import DeviceToken
from ownchart.models.user import User
from ownchart.routes import account as account_routes
from ownchart.routes import auth as auth_routes
from ownchart.routes import auth_device
from ownchart.routes import discover as discover_routes

PASSWORD = "correct-horse-battery"
EMAIL = "tester@example.com"


# ---------------------------------------------------------------------------
# Fakes


class _R:
    def __init__(self, rows: list[Any], rowcount: int = 0) -> None:
        self._rows = list(rows)
        self.rowcount = rowcount

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _R:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _Db:
    def __init__(
        self,
        *,
        rows: list[Any] | None = None,
        get_map: dict[str, Any] | None = None,
        rowcount: int = 0,
    ) -> None:
        self.rows = rows or []
        self.get_map = get_map or {}
        self.rowcount = rowcount
        self.added: list[Any] = []
        self.statements: list[Any] = []
        self.commits = 0

    async def execute(self, stmt: Any, *a: Any, **k: Any) -> _R:
        self.statements.append(stmt)
        return _R(self.rows, self.rowcount)

    async def get(self, model: Any, pk: Any) -> Any:
        return self.get_map.get(str(pk))

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    async def rollback(self) -> None:
        pass

    def audit(self, event_type: str) -> list[AuditEvent]:
        return [
            o for o in self.added
            if isinstance(o, AuditEvent) and o.event_type == event_type
        ]


def _user(**over: Any) -> User:
    fields: dict[str, Any] = dict(
        id=uuid.uuid4(),
        email=EMAIL,
        password_hash=hash_password(PASSWORD),
        phi_consent_granted=True,
        is_instance_admin=False,
        session_token_version=2,
        disabled=False,
        email_verified=True,
    )
    fields.update(over)
    return User(**fields)


def _request(*, headers: list[tuple[bytes, bytes]] | None = None,
             method: str = "POST", path: str = "/") -> Request:
    req = Request({
        "type": "http", "method": method, "path": path, "query_string": b"",
        "headers": headers or [], "client": ("198.51.100.7", 50000),
    })
    req.state.device_token_id = None
    return req


def _bearer(token: str) -> Request:
    return _request(headers=[(b"authorization", b"Bearer " + token.encode())],
                    method="GET")


def _cookie_header(value: str) -> list[tuple[bytes, bytes]]:
    return [(b"cookie", f"{get_settings().session_cookie_name}={value}".encode())]


@pytest.fixture
def demo_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "demo_mode", True)


@pytest.fixture
def no_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)


# ---------------------------------------------------------------------------
# #114 — route-level demo refusals


async def test_change_password_refused_in_demo(demo_mode: None) -> None:
    db = _Db()
    with pytest.raises(HTTPException) as exc:
        await auth_routes.change_password(
            auth_routes.ChangePasswordRequest(
                current_password=PASSWORD, new_password="another-long-one",
            ),
            _request(), SimpleNamespace(), user=_user(), db=db,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 403
    assert "Demo mode" in str(exc.value.detail)
    assert db.commits == 0


async def test_revoke_device_token_refused_in_demo(demo_mode: None) -> None:
    db = _Db()
    with pytest.raises(HTTPException) as exc:
        await auth_device.revoke_device_token(
            uuid.uuid4(), _request(method="DELETE"), user=_user(), db=db,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 403
    assert db.statements == []


# ---------------------------------------------------------------------------
# #120 — pairing applies login's gates


def _pair_client(app: FastAPI, db: _Db) -> TestClient:
    from ownchart.core.db import get_session

    async def _fake() -> AsyncIterator[_Db]:
        yield db

    app.dependency_overrides[get_session] = _fake
    return TestClient(app)


def _pair_body(email: str = EMAIL, password: str = PASSWORD) -> dict[str, str]:
    return {"email": email, "password": password, "device_name": "Test phone"}


def test_pair_lookup_is_case_insensitive(app_fixture: FastAPI, no_rate_limit: None) -> None:
    db = _Db(rows=[_user()])
    r = _pair_client(app_fixture, db).post(
        "/api/auth/device/pair", json=_pair_body(email="Tester@Example.COM"),
    )
    assert r.status_code == 201, r.text
    sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "lower(users.email)" in sql
    assert "'tester@example.com'" in sql


def test_pair_refuses_disabled_account(app_fixture: FastAPI, no_rate_limit: None) -> None:
    db = _Db(rows=[_user(disabled=True)])
    r = _pair_client(app_fixture, db).post("/api/auth/device/pair", json=_pair_body())
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "account_disabled"
    assert not any(isinstance(o, DeviceToken) for o in db.added)


def test_pair_refuses_unverified_when_required(
    app_fixture: FastAPI, no_rate_limit: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth_device, "verification_is_required", lambda cfg: True)
    db = _Db(rows=[_user(email_verified=False)])
    r = _pair_client(app_fixture, db).post("/api/auth/device/pair", json=_pair_body())
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "email_not_verified"
    assert not any(isinstance(o, DeviceToken) for o in db.added)


def test_pair_allows_unverified_when_not_required(
    app_fixture: FastAPI, no_rate_limit: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth_device, "verification_is_required", lambda cfg: False)
    db = _Db(rows=[_user(email_verified=False)])
    r = _pair_client(app_fixture, db).post("/api/auth/device/pair", json=_pair_body())
    assert r.status_code == 201, r.text


def test_pair_wrong_password_on_disabled_account_is_still_401(
    app_fixture: FastAPI, no_rate_limit: None,
) -> None:
    db = _Db(rows=[_user(disabled=True)])
    r = _pair_client(app_fixture, db).post(
        "/api/auth/device/pair", json=_pair_body(password="WRONG"),
    )
    assert r.status_code == 401


def test_pair_writes_device_paired_audit_without_device_name(
    app_fixture: FastAPI, no_rate_limit: None,
) -> None:
    user = _user()
    db = _Db(rows=[user])
    r = _pair_client(app_fixture, db).post("/api/auth/device/pair", json=_pair_body())
    assert r.status_code == 201
    (event,) = db.audit("device_paired")
    assert event.user_id == user.id
    assert event.subject_id == r.json()["token_id"]
    assert "Test phone" not in str(event.detail)
    assert event.ip == "testclient"


def test_pair_failure_writes_login_failed_with_email_hash(
    app_fixture: FastAPI, no_rate_limit: None,
) -> None:
    user = _user()
    db = _Db(rows=[user])
    r = _pair_client(app_fixture, db).post(
        "/api/auth/device/pair", json=_pair_body(password="WRONG"),
    )
    assert r.status_code == 401
    (event,) = db.audit("login_failed")
    assert event.user_id == user.id
    assert event.detail["via"] == "device_pair"
    assert event.detail["email_hash"] == auth_audit.email_hash(EMAIL)
    assert EMAIL not in str(event.detail)


def test_pair_failure_for_unknown_email_stores_nothing(
    app_fixture: FastAPI, no_rate_limit: None,
) -> None:
    db = _Db(rows=[])
    r = _pair_client(app_fixture, db).post("/api/auth/device/pair", json=_pair_body())
    assert r.status_code == 401
    assert db.added == []


# ---------------------------------------------------------------------------
# #120 — bearer tokens: idle expiry, unverified accounts


def _token_row(user: User, *, last_used: datetime | None,
               created: datetime | None = None) -> DeviceToken:
    row = DeviceToken(
        id=uuid.uuid4(), user_id=user.id, name="phone",
        hashed_token=device_auth._hash_token("tok"),
    )
    row.last_used_at = last_used
    row.created_at = created  # type: ignore[assignment]
    return row


async def test_bearer_idle_past_90_days_is_revoked_and_401() -> None:
    user = _user()
    now = datetime.now(UTC)
    row = _token_row(user, last_used=now - timedelta(days=91))
    db = _Db(rows=[row], get_map={str(user.id): user})
    with pytest.raises(HTTPException) as exc:
        await device_auth.get_user_from_device_token_or_session(
            _bearer("tok"), db,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 401
    assert row.revoked_at is not None
    assert db.commits == 1


async def test_bearer_used_within_90_days_still_works() -> None:
    user = _user()
    row = _token_row(user, last_used=datetime.now(UTC) - timedelta(days=89))
    db = _Db(rows=[row], get_map={str(user.id): user})
    got = await device_auth.get_user_from_device_token_or_session(
        _bearer("tok"), db,  # type: ignore[arg-type]
    )
    assert got.id == user.id
    assert row.revoked_at is None


async def test_bearer_never_used_falls_back_to_created_at() -> None:
    user = _user()
    row = _token_row(
        user, last_used=None, created=datetime.now(UTC) - timedelta(days=120),
    )
    db = _Db(rows=[row], get_map={str(user.id): user})
    with pytest.raises(HTTPException):
        await device_auth.get_user_from_device_token_or_session(
            _bearer("tok"), db,  # type: ignore[arg-type]
        )
    assert row.revoked_at is not None


def test_idle_check_treats_naive_timestamps_as_utc() -> None:
    user = _user()
    row = _token_row(user, last_used=datetime(2020, 1, 1))  # noqa: DTZ001
    assert device_auth.token_idle_expired(row, datetime.now(UTC)) is True


async def test_bearer_of_unverified_user_refused_when_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.routes import auth as auth_mod

    monkeypatch.setattr(auth_mod, "verification_is_required", lambda cfg: True)
    user = _user(email_verified=False)
    row = _token_row(user, last_used=datetime.now(UTC))
    db = _Db(rows=[row], get_map={str(user.id): user})
    with pytest.raises(HTTPException) as exc:
        await device_auth.get_user_from_device_token_or_session(
            _bearer("tok"), db,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 401


async def test_bearer_of_unverified_user_allowed_when_not_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ownchart.routes import auth as auth_mod

    monkeypatch.setattr(auth_mod, "verification_is_required", lambda cfg: False)
    user = _user(email_verified=False)
    row = _token_row(user, last_used=datetime.now(UTC))
    db = _Db(rows=[row], get_map={str(user.id): user})
    got = await device_auth.get_user_from_device_token_or_session(
        _bearer("tok"), db,  # type: ignore[arg-type]
    )
    assert got.id == user.id


# ---------------------------------------------------------------------------
# #120 — password change revokes device tokens


def _device_token_update(db: _Db) -> Any:
    updates = [
        s for s in db.statements
        if getattr(s, "is_update", False) and s.table.name == "device_tokens"
    ]
    assert len(updates) == 1, db.statements
    return updates[0]


async def _change_password(db: _Db, user: User, request: Request) -> None:
    from starlette.responses import Response

    await auth_routes.change_password(
        auth_routes.ChangePasswordRequest(
            current_password=PASSWORD, new_password="a-different-long-password",
        ),
        request, Response(), user=user, db=db,  # type: ignore[arg-type]
    )


async def test_password_change_revokes_every_device_token_from_web(no_rate_limit: None) -> None:
    user = _user()
    db = _Db(rowcount=3)
    await _change_password(db, user, _request())
    stmt = _device_token_update(db)
    sql = str(stmt.compile())
    assert "device_tokens.user_id" in sql
    assert "device_tokens.revoked_at IS NULL" in sql
    assert "device_tokens.id !=" not in sql
    (event,) = db.audit("password_changed")
    assert event.detail["device_tokens_revoked"] == 3
    assert event.detail["kept_current_device"] is False
    assert user.session_token_version == 3


async def test_password_change_from_a_device_keeps_that_device(no_rate_limit: None) -> None:
    user = _user()
    db = _Db(rowcount=1)
    req = _request()
    current = uuid.uuid4()
    req.state.device_token_id = current
    await _change_password(db, user, req)
    stmt = _device_token_update(db)
    compiled = stmt.compile()
    assert "device_tokens.id !=" in str(compiled)
    assert current in compiled.params.values()
    (event,) = db.audit("password_changed")
    assert event.detail["kept_current_device"] is True


async def test_password_change_is_rate_limited_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def _fake_limit(request: Any, **kw: Any) -> None:
        calls.append(kw)
        raise rl.RateLimited(retry_after=30, first_in_window=True)

    monkeypatch.setattr(auth_routes, "enforce_rate_limit", _fake_limit)
    user = _user()
    db = _Db()
    with pytest.raises(HTTPException) as exc:
        await _change_password(db, user, _request())
    assert exc.value.status_code == 429
    assert calls[0]["bucket"] == "password_recheck"
    assert calls[0]["identifier"] == f"user:{user.id}"
    # Throttled before the argon2 verify and before any write.
    assert db.commits == 0


async def test_account_delete_is_rate_limited_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def _fake_limit(request: Any, **kw: Any) -> None:
        calls.append(kw)
        raise rl.RateLimited(retry_after=30, first_in_window=False)

    monkeypatch.setattr(account_routes, "enforce_rate_limit", _fake_limit)
    user = _user()
    with pytest.raises(HTTPException) as exc:
        await account_routes.delete_account(
            account_routes.DeleteAccountRequest(current_password=PASSWORD),
            _request(method="DELETE"), user=user, db=_Db(),  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 429
    assert calls[0]["bucket"] == "account_delete"
    assert calls[0]["identifier"] == f"user:{user.id}"


async def test_password_recheck_limit_trips_after_max_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The real limiter (in-process backend): attempt N+1 is a 429.
    monkeypatch.setattr(get_settings(), "rate_limit_auth_max_attempts", 2)
    limiter = rl.RateLimiter()
    limiter._redis_disabled = True
    monkeypatch.setattr(rl, "_limiter", limiter)
    user = _user()
    for _ in range(2):
        with pytest.raises(HTTPException) as exc:
            await auth_routes.change_password(
                auth_routes.ChangePasswordRequest(
                    current_password="WRONG", new_password="whatever-long",
                ),
                _request(), SimpleNamespace(), user=user, db=_Db(),  # type: ignore[arg-type]
            )
        assert exc.value.status_code == 401
    with pytest.raises(rl.RateLimited) as exc3:
        await auth_routes.change_password(
            auth_routes.ChangePasswordRequest(
                current_password=PASSWORD, new_password="whatever-long",
            ),
            _request(), SimpleNamespace(), user=user, db=_Db(),  # type: ignore[arg-type]
        )
    assert exc3.value.first_in_window is True


# ---------------------------------------------------------------------------
# #120 — logout revokes the session server-side


def _logout_client(app: FastAPI, db: _Db) -> TestClient:
    from ownchart.core.db import get_session

    async def _fake() -> AsyncIterator[_Db]:
        yield db

    app.dependency_overrides[get_session] = _fake
    return TestClient(app)


def _post_logout(app: FastAPI, db: _Db, cookie: str | None) -> httpx.Response:
    c = _logout_client(app, db)
    if cookie is not None:
        c.cookies.set(get_settings().session_cookie_name, cookie)
    r: httpx.Response = c.post("/api/auth/logout")
    return r


def test_logout_bumps_session_version(app_fixture: FastAPI) -> None:
    user = _user(session_token_version=5)
    db = _Db(get_map={str(user.id): user})
    r = _post_logout(app_fixture, db, sign_session({"uid": str(user.id), "stv": 5}))
    assert r.status_code == 200
    assert user.session_token_version == 6
    (event,) = db.audit("logout")
    assert event.user_id == user.id
    assert event.detail == {"sessions_revoked": True}
    assert get_settings().session_cookie_name in r.headers.get("set-cookie", "")


def test_logout_on_demo_does_not_sign_out_other_visitors(
    app_fixture: FastAPI, demo_mode: None,
) -> None:
    user = _user(session_token_version=5)
    db = _Db(get_map={str(user.id): user})
    r = _post_logout(app_fixture, db, sign_session({"uid": str(user.id), "stv": 5}))
    assert r.status_code == 200
    assert user.session_token_version == 5
    (event,) = db.audit("logout")
    assert event.detail == {"sessions_revoked": False}


def test_logout_with_stale_cookie_changes_nothing(app_fixture: FastAPI) -> None:
    user = _user(session_token_version=5)
    db = _Db(get_map={str(user.id): user})
    r = _post_logout(app_fixture, db, sign_session({"uid": str(user.id), "stv": 4}))
    assert r.status_code == 200
    assert user.session_token_version == 5
    assert db.added == []


@pytest.mark.parametrize("cookie", [None, "not-a-signed-cookie"])
def test_logout_without_valid_cookie_still_succeeds(
    app_fixture: FastAPI, cookie: str | None,
) -> None:
    db = _Db()
    r = _post_logout(app_fixture, db, cookie)
    assert r.status_code == 200
    assert db.commits == 0


def test_old_cookie_is_refused_after_logout(app_fixture: FastAPI) -> None:
    user = _user(session_token_version=0)
    cookie = sign_session({"uid": str(user.id), "stv": 0})
    db = _Db(get_map={str(user.id): user})
    _post_logout(app_fixture, db, cookie)
    c = _logout_client(app_fixture, db)
    c.cookies.set(get_settings().session_cookie_name, cookie)
    assert c.get("/api/auth/device/tokens").status_code == 401


# ---------------------------------------------------------------------------
# #123 — login audit events


def _login(
    app: FastAPI, db: _Db, password: str = PASSWORD, email: str = EMAIL,
) -> httpx.Response:
    from ownchart.core.db import get_session

    async def _fake() -> AsyncIterator[_Db]:
        yield db

    app.dependency_overrides[get_session] = _fake
    r: httpx.Response = TestClient(app).post(
        "/api/auth/login", json={"email": email, "password": password},
    )
    return r


def test_login_success_writes_login_succeeded(app_fixture: FastAPI, no_rate_limit: None) -> None:
    user = _user()
    db = _Db(rows=[user])
    assert _login(app_fixture, db).status_code == 200
    (event,) = db.audit("login_succeeded")
    assert event.user_id == user.id
    assert event.person_record_id is None


def test_login_failure_writes_hashed_email_never_raw(
    app_fixture: FastAPI, no_rate_limit: None,
) -> None:
    user = _user()
    db = _Db(rows=[user])
    assert _login(app_fixture, db, password="WRONG", email="Tester@Example.com").status_code == 401
    (event,) = db.audit("login_failed")
    assert event.user_id == user.id
    assert event.detail["reason"] == "invalid_credentials"
    assert event.detail["email_hash"] == auth_audit.email_hash(EMAIL)
    assert "example.com" not in str(event.detail).lower()


def test_login_failure_for_unknown_email_stores_nothing(
    app_fixture: FastAPI, no_rate_limit: None,
) -> None:
    # ownchart#123 review: an unknown email costs no argon2 work, so storing
    # a row per attempt would let random addresses grow audit_events.
    db = _Db(rows=[])
    assert _login(app_fixture, db).status_code == 401
    assert db.added == []
    assert db.commits == 0


def test_email_hash_is_keyed_not_plain_sha256() -> None:
    import hashlib

    assert auth_audit.email_hash(EMAIL) != hashlib.sha256(EMAIL.encode()).hexdigest()
    assert auth_audit.email_hash("Tester@Example.com") == auth_audit.email_hash(EMAIL)


def test_login_disabled_writes_reason(app_fixture: FastAPI, no_rate_limit: None) -> None:
    db = _Db(rows=[_user(disabled=True)])
    assert _login(app_fixture, db).status_code == 403
    (event,) = db.audit("login_failed")
    assert event.detail["reason"] == "account_disabled"


def test_login_rate_limited_audits_once_per_window(
    app_fixture: FastAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "rate_limit_auth_max_attempts", 1)
    limiter = rl.RateLimiter()
    limiter._redis_disabled = True
    monkeypatch.setattr(rl, "_limiter", limiter)
    db = _Db(rows=[])
    codes = [_login(app_fixture, db, password="WRONG").status_code for _ in range(4)]
    assert codes == [401, 429, 429, 429]
    (event,) = db.audit("login_rate_limited")
    assert event.detail["email_hash"] == auth_audit.email_hash(EMAIL)


async def test_audit_write_failure_does_not_block_sign_in() -> None:
    class _Broken(_Db):
        def add(self, obj: Any) -> None:
            raise RuntimeError("audit table unavailable")

    db = _Broken()
    await auth_audit.record_auth_event(
        db, _request(), event_type="login_succeeded",  # type: ignore[arg-type]
    )
    assert db.commits == 0


async def test_revoke_writes_device_token_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    user = _user()
    row = _token_row(user, last_used=datetime.now(UTC))
    db = _Db(rows=[row])
    req = _request(method="DELETE")
    req.state.device_token_id = row.id
    await auth_device.revoke_device_token(row.id, req, user=user, db=db)  # type: ignore[arg-type]
    assert row.revoked_at is not None
    (event,) = db.audit("device_token_revoked")
    assert event.subject_id == str(row.id)
    assert event.detail == {"by_self": True}


# ---------------------------------------------------------------------------
# #123 — Discover undismiss is append-only


def test_currently_dismissed_latest_event_wins() -> None:
    rows = [
        ("a", "discover_dismissed"),
        ("b", "discover_dismissed"),
        ("a", "discover_undismissed"),
        ("c", "discover_undismissed"),
        ("b", "discover_dismissed"),
        ("d", "discover_dismissed"),
        ("d", "discover_undismissed"),
        ("d", "discover_dismissed"),
    ]
    assert discover_routes.currently_dismissed(rows) == {"b", "d"}


async def test_undismiss_appends_and_never_deletes() -> None:
    user = _user()
    rec = uuid.uuid4()
    ctx = SimpleNamespace(user=user, active_record_id=rec)
    db = _Db()
    await discover_routes.undismiss_discover_item(
        "dense_period:2024", _request(), ctx=ctx, db=db,  # type: ignore[arg-type]
    )
    assert not any(getattr(s, "is_delete", False) for s in db.statements)
    (event,) = db.audit("discover_undismissed")
    assert (event.user_id, event.person_record_id) == (user.id, rec)
    assert event.subject_type == "discover_item"
    assert event.subject_id == "dense_period:2024"
    assert db.commits == 1



async def test_undismiss_truncates_long_user_agent() -> None:
    user = _user()
    ctx = SimpleNamespace(user=user, active_record_id=uuid.uuid4())
    db = _Db()
    req = _request(headers=[(b"user-agent", b"x" * 2000)])
    await discover_routes.undismiss_discover_item(
        "dense_period:2024", req, ctx=ctx, db=db,  # type: ignore[arg-type]
    )
    (event,) = db.audit("discover_undismissed")
    assert event.user_agent is not None
    assert len(event.user_agent) == 512
