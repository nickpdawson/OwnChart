"""ownchart#125: request-body caps, field caps and prod API docs.

- `/openapi.json`, `/docs` and `/redoc` are off when env is prod and on in
  dev/test (the openapi contract tests rely on that).
- /api bodies over 1 MiB get a 413 before FastAPI parses them, whether or
  not Content-Length is declared and whatever the content type. Device bulk
  pushes get 32 MiB; the auto-export push and the multipart upload routes
  cap themselves.
- Password fields and every free-text question field carry a max_length.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, MutableMapping
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ownchart.core.body_limit import (
    BULK_JSON_MAX_BYTES,
    CODE_BODY_TOO_LARGE,
    DEFAULT_JSON_MAX_BYTES,
    QUESTION_MAX_CHARS,
    BodySizeLimitMiddleware,
    body_limit_for,
)
from ownchart.core.password_policy import PASSWORD_FIELD_MAX_CHARS, PASSWORD_MAX_LENGTH
from ownchart.main import api_docs_urls

# --- API docs ---------------------------------------------------------------


def test_docs_urls_are_off_in_prod() -> None:
    assert api_docs_urls("prod") == {
        "openapi_url": None, "docs_url": None, "redoc_url": None,
    }


def test_docs_urls_stay_on_outside_prod() -> None:
    for env in ("dev", "test", ""):
        assert api_docs_urls(env)["openapi_url"] == "/openapi.json"


def test_prod_app_serves_no_schema_or_docs() -> None:
    app = FastAPI(**api_docs_urls("prod"))

    @app.get("/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    c = TestClient(app)
    for path in ("/openapi.json", "/docs", "/redoc"):
        assert c.get(path).status_code == 404, path
    assert c.get("/ping").status_code == 200


def test_test_env_app_still_serves_schema(client: TestClient) -> None:
    assert client.get("/openapi.json").status_code == 200


# --- body size middleware through the real app ------------------------------


def test_oversized_json_body_is_413_with_api_headers(client: TestClient) -> None:
    body = b'{"email":"a@b.example","password":"' + b"x" * DEFAULT_JSON_MAX_BYTES + b'"}'
    r = client.post(
        "/api/auth/login", content=body, headers={"content-type": "application/json"},
    )
    assert r.status_code == 413
    assert r.json()["detail"]["code"] == CODE_BODY_TOO_LARGE
    assert r.json()["detail"]["max_bytes"] == DEFAULT_JSON_MAX_BYTES
    # Still inside the security-header middleware.
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("cache-control") == "private, no-store"


def test_non_json_content_type_is_capped_too(client: TestClient) -> None:
    # FastAPI parses a text/plain or missing content type as JSON for body
    # models, so the cap cannot key on application/json alone.
    body = b"x" * (DEFAULT_JSON_MAX_BYTES + 1)
    r = client.post("/api/auth/login", content=body, headers={"content-type": "text/plain"})
    assert r.status_code == 413


def test_oversized_chunked_body_is_413(client: TestClient) -> None:
    def gen() -> Iterator[bytes]:
        for _ in range(3):
            yield b"x" * (DEFAULT_JSON_MAX_BYTES // 2)

    r = client.post(
        "/api/auth/login", content=gen(), headers={"content-type": "application/json"},
    )
    assert r.status_code == 413


def test_multipart_content_type_does_not_bypass_the_cap(client: TestClient) -> None:
    # A JSON route still buffers a multipart-labelled body in full.
    body = b"x" * (DEFAULT_JSON_MAX_BYTES + 1)
    r = client.post(
        "/api/auth/login",
        content=body,
        headers={"content-type": "multipart/form-data; boundary=z"},
    )
    assert r.status_code == 413


def test_body_under_cap_reaches_the_route(client: TestClient) -> None:
    r = client.post("/api/auth/login", json={})
    assert r.status_code == 422


def test_healthkit_sync_accepts_bodies_past_the_default_cap(client: TestClient) -> None:
    body = b'{"pad":"' + b"x" * (2 * DEFAULT_JSON_MAX_BYTES) + b'"}'
    for path in ("/api/healthkit/sync", "/api/healthkit/sync/deletions", "/api/calendar/ingest"):
        r = client.post(path, content=body, headers={"content-type": "application/json"})
        assert r.status_code != 413, path


def test_healthkit_sync_has_its_own_cap(client: TestClient) -> None:
    body = b"x" * (BULK_JSON_MAX_BYTES + 1)
    r = client.post(
        "/api/healthkit/sync", content=body, headers={"content-type": "application/json"},
    )
    assert r.status_code == 413
    assert r.json()["detail"]["max_bytes"] == BULK_JSON_MAX_BYTES


def test_auto_export_push_is_left_to_its_route(client: TestClient) -> None:
    body = b"x" * (2 * DEFAULT_JSON_MAX_BYTES)
    r = client.post(
        "/api/auto-export/push", content=body, headers={"content-type": "application/json"},
    )
    assert r.status_code != 413


def test_body_limit_for_paths() -> None:
    assert body_limit_for("/api/auth/login") == DEFAULT_JSON_MAX_BYTES
    assert body_limit_for("/api/healthkit/sync/") == BULK_JSON_MAX_BYTES
    assert body_limit_for("/api/healthkit/sync/cursors") == DEFAULT_JSON_MAX_BYTES
    assert body_limit_for("/api/auto-export/push") is None


# --- middleware in isolation -------------------------------------------------


def _run(
    scope_extra: dict[str, Any], chunks: list[bytes],
) -> tuple[list[MutableMapping[str, Any]], bytes | None]:
    """Drive the middleware with a fake app that records the body it saw."""
    seen: dict[str, bytes] = {}

    async def app(scope: Any, receive: Any, send: Any) -> None:
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        seen["body"] = body
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    queue = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
        for i, c in enumerate(chunks)
    ]

    async def receive() -> dict[str, Any]:
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    sent: list[MutableMapping[str, Any]] = []

    async def send(m: MutableMapping[str, Any]) -> None:
        sent.append(m)

    scope: dict[str, Any] = {"type": "http", "method": "POST", "path": "/api/ask", "headers": []}
    scope.update(scope_extra)
    asyncio.run(BodySizeLimitMiddleware(app)(scope, receive, send))
    return sent, seen.get("body")


def test_middleware_replays_body_to_the_app() -> None:
    sent, body = _run({}, [b'{"a":', b"1}"])
    assert body == b'{"a":1}'
    assert sent[0]["status"] == 200


def test_middleware_refuses_declared_length_without_reading() -> None:
    sent, body = _run(
        {"headers": [(b"content-length", str(DEFAULT_JSON_MAX_BYTES + 1).encode())]},
        [b"{}"],
    )
    assert body is None
    assert sent[0]["status"] == 413


def test_middleware_caps_a_body_longer_than_its_declared_length() -> None:
    half = b"x" * (DEFAULT_JSON_MAX_BYTES // 2 + 1)
    sent, body = _run({"headers": [(b"content-length", b"10")]}, [half, half])
    assert body is None
    assert sent[0]["status"] == 413


def test_middleware_skips_multipart_only_on_upload_routes() -> None:
    big = b"x" * (DEFAULT_JSON_MAX_BYTES + 1)
    multipart = [(b"content-type", b"multipart/form-data; boundary=z")]
    sent, body = _run({"path": "/api/sources/pdf", "headers": multipart}, [big])
    assert body == big
    assert sent[0]["status"] == 200
    for path in ("/api/ask", "/api/sources/note"):
        sent, body = _run({"path": path, "headers": multipart}, [big])
        assert body is None, path
        assert sent[0]["status"] == 413, path


def test_upload_path_list_matches_the_upload_routes() -> None:
    from ownchart.core.body_limit import MULTIPART_UPLOAD_PATHS
    from ownchart.main import app
    from ownchart.tests.conftest import iter_api_routes

    upload_paths = set()
    for path, route in iter_api_routes(app):  # type: ignore[no-untyped-call]
        body_field = getattr(route, "body_field", None)
        if body_field is None:
            continue
        annotation = str(getattr(route.endpoint, "__annotations__", {}))
        if "UploadFile" in annotation:
            upload_paths.add(path)
    assert upload_paths == MULTIPART_UPLOAD_PATHS


def test_middleware_ignores_non_api_and_get() -> None:
    big = b"x" * (DEFAULT_JSON_MAX_BYTES + 1)
    assert _run({"path": "/healthz"}, [big])[1] == big
    assert _run({"method": "GET"}, [big])[1] == big


# --- field caps -------------------------------------------------------------


def test_oversized_login_password_is_422(client: TestClient) -> None:
    r = client.post(
        "/api/auth/login",
        json={"email": "a@b.example", "password": "x" * (PASSWORD_FIELD_MAX_CHARS + 1)},
    )
    assert r.status_code == 422


def test_password_models_cap_every_field() -> None:
    from ownchart.routes.account import DeleteAccountRequest
    from ownchart.routes.auth import ChangePasswordRequest, LoginRequest, RegisterRequest
    from ownchart.routes.auth_device import PairRequest
    from ownchart.routes.auth_recovery import ResetPasswordBody

    long_pw = "x" * (PASSWORD_FIELD_MAX_CHARS + 1)
    ok_pw = "x" * PASSWORD_FIELD_MAX_CHARS
    cases: list[tuple[Any, dict[str, str], str]] = [
        (LoginRequest, {"email": "a@b.example"}, "password"),
        (RegisterRequest, {"email": "a@b.example"}, "password"),
        (ChangePasswordRequest, {"new_password": "y" * 8}, "current_password"),
        (ChangePasswordRequest, {"current_password": "y" * 8}, "new_password"),
        (DeleteAccountRequest, {}, "current_password"),
        (PairRequest, {"email": "a@b.example", "device_name": "phone"}, "password"),
        (ResetPasswordBody, {"token": "t"}, "new_password"),
    ]
    for model, base, field in cases:
        with pytest.raises(ValidationError):
            model(**base, **{field: long_pw})
        model(**base, **{field: ok_pw})


def test_wire_cap_sits_above_the_policy_cap() -> None:
    # So set-password sites still answer 257..1024 with the structured
    # password_policy 422 instead of a bare pydantic error.
    assert PASSWORD_FIELD_MAX_CHARS > PASSWORD_MAX_LENGTH


def test_every_question_field_is_capped() -> None:
    from ownchart.routes.ask import AskRequest
    from ownchart.routes.conversations import CreateRequest, SendRequest
    from ownchart.routes.episodes import IntelligenceRequest
    from ownchart.routes.topics import FollowupRequest

    cases: list[tuple[Any, str]] = [
        (AskRequest, "question"),
        (CreateRequest, "first_message"),
        (SendRequest, "content"),
        (FollowupRequest, "question"),
        (IntelligenceRequest, "natural_language"),
        (IntelligenceRequest, "question"),
    ]
    for model, field in cases:
        model(**{field: "x" * QUESTION_MAX_CHARS})
        with pytest.raises(ValidationError):
            model(**{field: "x" * (QUESTION_MAX_CHARS + 1)})
