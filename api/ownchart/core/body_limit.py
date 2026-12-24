"""Request-body size cap for non-multipart API bodies (ownchart#125).

FastAPI buffers and parses a JSON body before any route code runs, so a
route-level check comes too late: a multi-MB `password` or `question` has
already been read, decoded and validated. This ASGI middleware rejects an
oversized body with a 413 before the app sees it.

Scope:
- Applies to every POST/PUT/PATCH/DELETE body under `/api/`, whatever the
  content type: FastAPI buffers the whole body for any body-model route,
  and parses a missing or non-JSON content type as JSON, so a check keyed
  on the content type is easy to dodge.
- Multipart bodies to the file upload routes (`MULTIPART_UPLOAD_PATHS`)
  are skipped; they stream through `ingest/limits.py` with their own
  per-file cap. Multipart anywhere else, including the JSON routes under
  `/api/sources/`, is capped like any other body.
- Device bulk pushes (HealthKit sync and deletions, calendar ingest) carry
  up to 5,000 rows per batch and get `BULK_JSON_MAX_BYTES`.
- `/api/auto-export/push` is skipped: the route reads the raw stream itself
  with `limits.read_body_capped` against `ingest.max_attachment_bytes`.

A declared Content-Length over the cap is refused without reading. A body
with no or a lying Content-Length is read up to the cap, then replayed to
the app, so memory use per request stays bounded by the cap.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

DEFAULT_JSON_MAX_BYTES = 1024 * 1024  # 1 MiB
# HealthKit allows 5,000 samples per batch (routes/healthkit_sync.py
# BATCH_CAP); a sample with metadata is well under 2 KiB, so 32 MiB leaves
# room without letting one request pin unbounded memory.
BULK_JSON_MAX_BYTES = 32 * 1024 * 1024

# Exact paths (trailing slash ignored).
BULK_JSON_PATHS: frozenset[str] = frozenset({
    "/api/healthkit/sync",
    "/api/healthkit/sync/deletions",
    "/api/calendar/ingest",
})
UNCAPPED_PATHS: frozenset[str] = frozenset({
    "/api/auto-export/push",
})

# The routes that take UploadFile (routes/sources.py). Add a path here when
# a new upload route lands, or its uploads get the 1 MiB cap.
MULTIPART_UPLOAD_PATHS: frozenset[str] = frozenset({
    "/api/sources/photo",
    "/api/sources/voice",
    "/api/sources/pdf",
    "/api/sources/ccda",
    "/api/sources/auto-export",
})

# Free-text questions to the record (Ask, chat, topic follow-up, Episode
# Intelligence). Far above any real question; keeps a near-1 MiB string out
# of retrieval, the self-harm regexes and the LLM prompt.
QUESTION_MAX_CHARS = 10_000

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CODE_BODY_TOO_LARGE = "request_body_too_large"


def body_limit_for(path: str) -> int | None:
    """Byte cap for a request path, or None when the route caps itself."""
    exact = path.rstrip("/") or "/"
    if exact in UNCAPPED_PATHS:
        return None
    if exact in BULK_JSON_PATHS:
        return BULK_JSON_MAX_BYTES
    return DEFAULT_JSON_MAX_BYTES


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return str(value.decode("latin-1"))
    return None


async def _send_413(send: Send, limit: int) -> None:
    body = json.dumps({
        "detail": {
            "code": CODE_BODY_TOO_LARGE,
            "message": f"Request body exceeds the {limit} byte limit.",
            "max_bytes": limit,
        },
    }).encode()
    await send({
        "type": "http.response.start",
        "status": 413,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"connection", b"close"),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in _BODY_METHODS:
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path") or ""
        if not path.startswith("/api/"):
            await self.app(scope, receive, send)
            return
        content_type = (_header(scope, b"content-type") or "").lower()
        if (
            content_type.startswith("multipart/form-data")
            and (path.rstrip("/") or "/") in MULTIPART_UPLOAD_PATHS
        ):
            await self.app(scope, receive, send)
            return
        limit = body_limit_for(path)
        if limit is None:
            await self.app(scope, receive, send)
            return

        declared = _header(scope, b"content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    await _send_413(send, limit)
                    return
            except ValueError:
                pass

        # Read the body up to the cap, then hand the app a receive() that
        # replays it. Anything past the cap is refused before buffering more.
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > limit:
                await _send_413(send, limit)
                return
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body", False):
                break

        replayed = False
        body = b"".join(chunks)

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
