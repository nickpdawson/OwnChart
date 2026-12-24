"""LINK-01 — POST /api/invitations/preview (token in body, not query).

The invite token used to ride in the `GET .../preview?token=...` query
string, where a reverse proxy / web server captures it in access logs.
LINK-01 moves it into the JSON body. These tests exercise the POST-body
variant:

  - happy path returns the invite shape and never echoes the token;
  - expired / consumed / revoked / unknown → a uniform 410 that doesn't
    leak which terminal state the invite is in;
  - GET and POST share the SAME per-IP `invite_preview` rate-limit bucket;
  - the raw token appears in no log output.

Route DB is faked (same pattern as test_invite_authed_accept). The token
is real — `verify_invite_token` runs for true — so the lookup path is
exercised end to end without a Postgres.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from ownchart.core.security import (
    generate_invite_token,
    hash_invite_token,
    invite_lookup_prefix,
)
from ownchart.models.invitation import Invitation
from ownchart.models.person_record import PersonRecord

# ---------------------------------------------------------------------------
# Fakes — a session that returns preset candidate rows and records.


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, get_map=None, execute_rows=None):
        self._get_map = get_map or {}
        self._execute_rows = execute_rows or []

    async def execute(self, *a, **k):
        return _FakeResult(self._execute_rows)

    async def get(self, model, pk):
        return self._get_map.get(pk)


def _override_session(app, session):
    from ownchart.core.db import get_session

    async def _fake():
        yield session

    app.dependency_overrides[get_session] = _fake


def _client(app, session):
    from fastapi.testclient import TestClient

    _override_session(app, session)
    return TestClient(app)


def _invite(
    token: str,
    *,
    create_new_record: bool = True,
    target_id=None,
    role: str = "owner",
    proposed_record_name: str | None = "New Person",
    expires_at: datetime | None = None,
    accepted_at: datetime | None = None,
    revoked_at: datetime | None = None,
) -> Invitation:
    now = datetime.now(UTC)
    return Invitation(
        id=uuid.uuid4(),
        invited_email="b@example.com",
        target_person_record_id=target_id,
        create_new_record=create_new_record,
        proposed_record_name=proposed_record_name,
        role=role,
        token_hash=hash_invite_token(token),
        token_lookup_prefix=invite_lookup_prefix(token),
        expires_at=expires_at or (now + timedelta(days=1)),
        created_by_user_id=uuid.uuid4(),
        created_at=now,
        accepted_at=accepted_at,
        accepted_by_user_id=None,
        revoked_at=revoked_at,
    )


def _record(rid, name="Mom"):
    now = datetime.now(UTC)
    return PersonRecord(
        id=rid,
        display_name=name,
        is_self=False,
        created_by_user_id=uuid.uuid4(),
        created_at=now,
        updated_at=now,
    )


# A unique X-Forwarded-For per call keeps each test in its own rate-limit
# bucket so the module-singleton limiter can't bleed counts across tests.
def _ip():
    return {"X-Forwarded-For": f"198.51.100.{uuid.uuid4().int % 250 + 1}"}


_UNIFORM_410 = {
    "code": "invitation_unavailable",
    "message": "This invite is no longer available.",
}


# ---------------------------------------------------------------------------
# Happy path


def test_post_preview_happy_new_record_is_masked(app_fixture):
    # P0-4: the pre-auth preview returns a MASKED email + role + target_kind
    # + expiry, and NOTHING else — no full email, no person/record label.
    token = generate_invite_token()
    invite = _invite(token, create_new_record=True, role="owner")
    c = _client(app_fixture, _FakeSession(execute_rows=[invite]))

    r = c.post("/api/invitations/preview", json={"token": token}, headers=_ip())

    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "invited_email_masked": "b***@e***.com",
        "role": "owner",
        "target_kind": "new_record",
        "expires_at": body["expires_at"],  # presence asserted below
    }
    assert body["expires_at"]  # present
    # The full address is never in the response body.
    assert "b@example.com" not in r.text
    # The proposed person name is never leaked pre-auth.
    assert "New Person" not in r.text
    # Never echo the token back.
    assert token not in r.text


def test_post_preview_existing_record_hides_record_label(app_fixture):
    # An existing-record invite must NOT reveal the record's display name to
    # an unauthenticated caller — only the generic target_kind.
    token = generate_invite_token()
    rid = uuid.uuid4()
    invite = _invite(
        token, create_new_record=False, target_id=rid, role="caregiver",
        proposed_record_name=None,
    )
    c = _client(
        app_fixture,
        _FakeSession(get_map={rid: _record(rid, "Mom")}, execute_rows=[invite]),
    )

    r = c.post("/api/invitations/preview", json={"token": token}, headers=_ip())

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["target_kind"] == "existing_record"
    assert body["role"] == "caregiver"
    assert body["invited_email_masked"] == "b***@e***.com"
    # No record/person label and no full email anywhere in the response.
    assert "target_display_name" not in body
    assert "Mom" not in r.text
    assert "b@example.com" not in r.text
    assert token not in r.text


def test_mask_email_shapes():
    from ownchart.routes.invitations import mask_email

    assert mask_email("nick@example.com") == "n***@e***.com"
    assert mask_email("b@example.com") == "b***@e***.com"
    assert mask_email("a@b.co.uk") == "a***@b***.uk"
    # No dot in the domain (rare, but total): mask the domain too.
    assert mask_email("x@localhost") == "x***@l***"
    # Malformed / empty inputs collapse to a fully-masked token, never raise
    # and never echo the raw value.
    assert mask_email("not-an-email") == "***"
    assert mask_email("") == "***"
    assert mask_email("@example.com") == "***@e***.com"


# ---------------------------------------------------------------------------
# Terminal states → uniform 410 (no state leak)


def _assert_uniform_410(r, token):
    assert r.status_code == 410, r.text
    assert r.json()["detail"] == _UNIFORM_410
    assert token not in r.text


def test_post_preview_expired_410(app_fixture):
    token = generate_invite_token()
    past = datetime.now(UTC) - timedelta(minutes=1)
    invite = _invite(token, expires_at=past)
    c = _client(app_fixture, _FakeSession(execute_rows=[invite]))
    r = c.post("/api/invitations/preview", json={"token": token}, headers=_ip())
    _assert_uniform_410(r, token)


def test_post_preview_consumed_410(app_fixture):
    token = generate_invite_token()
    invite = _invite(token, accepted_at=datetime.now(UTC))
    c = _client(app_fixture, _FakeSession(execute_rows=[invite]))
    r = c.post("/api/invitations/preview", json={"token": token}, headers=_ip())
    _assert_uniform_410(r, token)


def test_post_preview_revoked_410(app_fixture):
    token = generate_invite_token()
    invite = _invite(token, revoked_at=datetime.now(UTC))
    c = _client(app_fixture, _FakeSession(execute_rows=[invite]))
    r = c.post("/api/invitations/preview", json={"token": token}, headers=_ip())
    _assert_uniform_410(r, token)


def test_post_preview_unknown_token_410(app_fixture):
    token = generate_invite_token()
    # No candidates match the lookup prefix.
    c = _client(app_fixture, _FakeSession(execute_rows=[]))
    r = c.post("/api/invitations/preview", json={"token": token}, headers=_ip())
    _assert_uniform_410(r, token)


def test_post_preview_short_token_410_without_db_hit(app_fixture):
    # Too-short tokens are rejected before any lookup — same uniform 410.
    c = _client(app_fixture, _FakeSession(execute_rows=[]))
    r = c.post("/api/invitations/preview", json={"token": "short"}, headers=_ip())
    _assert_uniform_410(r, "short")


def test_post_preview_missing_token_422(app_fixture):
    # `token` is required by the Pydantic model.
    c = _client(app_fixture, _FakeSession(execute_rows=[]))
    r = c.post("/api/invitations/preview", json={}, headers=_ip())
    assert r.status_code == 422, r.text


# ---------------------------------------------------------------------------
# GET is retired (#126): always 410, never looks the token up, never
# spends the POST variant's rate-limit budget.


def test_get_preview_is_retired_and_ignores_the_token(
    app_fixture: Any, monkeypatch: Any, capsys: Any,
) -> None:
    from ownchart.core.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "rate_limit_invite_preview_max_attempts", 2)

    token = generate_invite_token()
    live = _invite(token, create_new_record=True)
    make_client: Any = _client
    fake: Any = _FakeSession
    c = make_client(app_fixture, fake(execute_rows=[live]))
    ip = {"X-Forwarded-For": "203.0.113.78"}
    capsys.readouterr()

    for _ in range(4):
        r = c.get("/api/invitations/preview", params={"token": token}, headers=ip)
        assert r.status_code == 410, r.text
        assert r.json()["detail"]["code"] == "endpoint_retired"
        assert token not in r.text

    # The GETs above did not count against the POST bucket.
    ok = c.post("/api/invitations/preview", json={"token": token}, headers=ip)
    assert ok.status_code == 200, ok.text

    captured = capsys.readouterr()
    assert token not in captured.out + captured.err


def test_post_preview_rate_limited_per_ip(app_fixture: Any, monkeypatch: Any) -> None:
    from ownchart.core.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "rate_limit_invite_preview_max_attempts", 3)

    make_client: Any = _client
    fake: Any = _FakeSession
    c = make_client(app_fixture, fake(execute_rows=[]))
    ip = {"X-Forwarded-For": "203.0.113.77"}
    tok = generate_invite_token()
    codes = [
        c.post("/api/invitations/preview", json={"token": tok}, headers=ip).status_code
        for _ in range(3)
    ]
    assert codes == [410, 410, 410]
    r4 = c.post("/api/invitations/preview", json={"token": tok}, headers=ip)
    assert r4.status_code == 429, r4.text
    assert r4.json()["detail"]["code"] == "rate_limited"


# ---------------------------------------------------------------------------
# Token never appears in log output


def test_post_preview_does_not_log_token(app_fixture, capsys):
    token = generate_invite_token()
    invite = _invite(token, create_new_record=True)
    c = _client(app_fixture, _FakeSession(execute_rows=[invite]))

    # Drain anything already buffered, then exercise happy + terminal paths.
    capsys.readouterr()
    ok = c.post("/api/invitations/preview", json={"token": token}, headers=_ip())
    assert ok.status_code == 200, ok.text

    gone_token = generate_invite_token()
    gone = _invite(gone_token, revoked_at=datetime.now(UTC))
    c2 = _client(app_fixture, _FakeSession(execute_rows=[gone]))
    r = c2.post(
        "/api/invitations/preview", json={"token": gone_token}, headers=_ip(),
    )
    assert r.status_code == 410, r.text

    captured = capsys.readouterr()
    assert token not in captured.out
    assert token not in captured.err
    assert gone_token not in captured.out
    assert gone_token not in captured.err


# ---------------------------------------------------------------------------
# Structural — neither preview route depends on auth


def test_both_preview_routes_have_no_auth_dependency(app_fixture):
    from ownchart.core.auth_context import get_auth_context
    from ownchart.core.device_auth import (
        get_user_from_device_token_or_session,
    )
    from ownchart.tests.conftest import iter_api_routes

    preview_routes = [
        r for path, r in iter_api_routes(app_fixture)
        if path == "/api/invitations/preview"
    ]
    # Both GET and POST must be registered.
    methods = set()
    for pr in preview_routes:
        methods |= set(getattr(pr, "methods", set()) or set())
    assert {"GET", "POST"} <= methods, methods

    for pr in preview_routes:
        seen = []
        stack = list(pr.dependant.dependencies)
        while stack:
            d = stack.pop()
            seen.append(d.call)
            stack.extend(d.dependencies)
        assert get_auth_context not in seen, pr.methods
        assert get_user_from_device_token_or_session not in seen, pr.methods
