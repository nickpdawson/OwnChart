"""Per-visitor session isolation for the shared demo account.

Problem: ``demo@ownchart.me`` is a shared login. Every visitor signs
in as the same user, so a conversation written by visitor A is
visible to visitor B in ``GET /api/conversations`` and via the
detail endpoint. Even though our patient record is synthetic and
read-only, the Ask box accepts free-form text the visitor types,
which could include their own medical situation.

PM's fix (preferred option 1, 2026-05-16): in demo mode, every
visitor gets an ``oc_demo_session`` cookie carrying a random UUID.
Conversations created by that visitor stamp the UUID into
``Conversation.scope.demo_session_id``. List + detail endpoints
filter by that UUID, so prior visitors' chats simply don't appear.

This module owns:
  - The middleware that issues the cookie on every demo-mode response
    that doesn't already carry one.
  - The dependency / helper for reading the current visitor's UUID
    out of the request.

The cookie is httpOnly + SameSite=Lax. It carries no PHI — just an
opaque UUID. A second visitor in the same browser still gets a fresh
cookie if the first session expired (24h).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException, Request, Response, status
from sqlalchemy import text
from sqlalchemy.sql.elements import TextClause
from starlette.middleware.base import BaseHTTPMiddleware

from .config import get_settings

# Cookie name. Distinct from the session cookie (which authenticates
# the demo user); this one identifies the *visitor* inside that
# shared account.
DEMO_SESSION_COOKIE = "oc_demo_session"

# 24 hours. Long enough that a visitor can come back the same day
# and see their own chat; short enough that the leakage window if
# we ever miss a filter is bounded.
DEMO_SESSION_MAX_AGE_SECONDS = 60 * 60 * 24


def _new_session_id() -> str:
    return uuid.uuid4().hex


def get_demo_session_id(request: Request) -> str | None:
    """Read the visitor's session id from the request cookie.

    Returns None if the cookie isn't set. Callers that need a value
    even on the first request should use ``ensure_demo_session_id``
    via the middleware path (the middleware writes the cookie on the
    response so subsequent requests have it).
    """
    raw = request.cookies.get(DEMO_SESSION_COOKIE)
    if not raw:
        return None
    # Defensive: cap at 64 chars even though we always write 32-hex.
    # If the cookie was tampered with, we'd rather return a bounded
    # string than risk a giant value flowing into JSONB.
    return raw[:64]


def apply_demo_session_scope(
    scope: dict | None,
    request: Request,
) -> dict:
    """Stamp the per-visitor demo session id onto a Conversation /
    Episode scope dict.

    No-op outside demo mode. Returns a new dict; never mutates the
    input. Use at row-create time so listing/detail filters can match.
    """
    base = dict(scope or {})
    if not get_settings().demo_mode:
        return base
    sid = get_demo_session_id(request)
    if sid:
        base["demo_session_id"] = sid
    return base


def demo_session_matches(scope: dict | None, request: Request) -> bool:
    """Return True if this request's cookie matches the demo session
    id stamped on the row, OR if the row has no demo_session_id (i.e.
    it was seeded / pre-demo / created outside the visitor flow).

    Outside demo mode always True — this is a demo-only gate.

    Use to defend conversation / episode detail endpoints in demo
    mode: if False, return 404 (don't disclose the resource exists).
    """
    if not get_settings().demo_mode:
        return True
    sid_on_row = (scope or {}).get("demo_session_id") if scope else None
    if sid_on_row is None:
        # Seeded resource — visible to every visitor.
        return True
    return sid_on_row == get_demo_session_id(request)


# Shown when a demo write arrives without the visitor cookie. Same text
# as routes/episodes.py.
DEMO_NO_SESSION_DETAIL = (
    "Your demo session cookie is missing. Reload the page and try again."
)


def require_demo_session_id(request: Request) -> str | None:
    """Visitor id for a row a demo visitor creates.

    None outside demo mode. In demo mode a request without the cookie
    gets 403: an unstamped row would match no visitor's filter, and the
    readers that treat a missing stamp as "seeded" would show it to
    every visitor (ownchart#101).
    """
    if not get_settings().demo_mode:
        return None
    sid = get_demo_session_id(request)
    if not sid:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=DEMO_NO_SESSION_DETAIL)
    return sid


def demo_session_owns(scope: dict[str, Any] | None, request: Request) -> bool:
    """True when this request's visitor created the row.

    Stricter than :func:`demo_session_matches`: a row without a stamp
    belongs to nobody, so in demo mode it is hidden instead of shared.
    Conversations use this; nothing seeds conversations, so every
    legitimate one carries its creator's stamp. Always True outside
    demo mode.
    """
    if not get_settings().demo_mode:
        return True
    sid = get_demo_session_id(request)
    row_sid = (scope or {}).get("demo_session_id")
    return bool(sid) and isinstance(row_sid, str) and row_sid == sid


def _seeded_or_owned_text(
    sid: str | None, *, table: str, json_col: str,
) -> TextClause:
    """Build the seeded-or-owned SQL clause for a raw session id.

    A row is visible if ``<table>.<json_col>->>'demo_session_id'`` is
    NULL (seeded / non-demo — visible to everyone) OR equals ``sid``.
    With ``sid`` None (visitor has no cookie yet) only seeded rows show.
    """
    col = f"{table}.{json_col}->>'demo_session_id'"
    if sid:
        return text(f"({col} IS NULL OR {col} = :dsid)").bindparams(dsid=sid)
    return text(f"{col} IS NULL")


def demo_seeded_or_owned_clause(
    request: Request,
    *,
    table: str,
    json_col: str,
) -> TextClause | None:
    """SQL WHERE clause for Topic-style readers in demo mode.

    Semantics (matches ``demo_session_matches``, in SQL): a row is
    visible if its ``<table>.<json_col>->>'demo_session_id'`` is NULL
    (seeded / non-demo — visible to everyone) OR equals THIS visitor's
    session id. A visitor with no cookie yet sees only seeded rows.

    Returns ``None`` outside demo mode so callers can skip adding any
    filter — non-demo behavior is completely unchanged.

    Used by the Topic readers (topics list, stats dashboard, Home
    dossier targets, fact-context) where seeded Topics must stay visible
    to all visitors of the shared demo account but a visitor's own
    ``save-as-topic`` dossier must not leak to other visitors.
    """
    if not get_settings().demo_mode:
        return None
    return _seeded_or_owned_text(
        get_demo_session_id(request), table=table, json_col=json_col,
    )


def demo_topic_clause_for_sid(sid: str | None) -> TextClause:
    """Topic-scope visibility clause from a raw demo session id.

    For background contexts (e.g. the Home insight builder) that carry
    the visitor id as a string rather than a live ``Request``. Always
    returns a clause; callers gate on demo-mode themselves.
    """
    return _seeded_or_owned_text(sid, table="topics", json_col="scope")


def demo_scope_visible(scope: dict | None, request: Request) -> bool:
    """Python-side counterpart of :func:`demo_seeded_or_owned_clause`
    for post-fetch gating of a single Topic-style row.

    Alias of ``demo_session_matches`` (same NULL-visible semantics) kept
    under a Topic-oriented name so the intent reads clearly at call
    sites that gate a resolved Topic. Any object exposing a ``scope``
    dict works."""
    return demo_session_matches(scope, request)


class DemoSessionMiddleware(BaseHTTPMiddleware):
    """Issue the per-visitor cookie on every demo-mode response.

    The middleware runs after the route handler. Reading the cookie
    inside the handler uses ``get_demo_session_id`` against the
    request; on the *first* request from a visitor that returns None,
    so the handler must defensively treat 'no cookie' as 'no scoping
    match' (which falls back to empty list on the list path — the
    visitor will see their own chat starting from the *next* request).

    Outside demo mode this middleware is a no-op fast path.
    """

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        s = get_settings()
        if not s.demo_mode:
            return await call_next(request)
        existing = request.cookies.get(DEMO_SESSION_COOKIE)
        response = await call_next(request)
        if not existing:
            response.set_cookie(
                key=DEMO_SESSION_COOKIE,
                value=_new_session_id(),
                max_age=DEMO_SESSION_MAX_AGE_SECONDS,
                httponly=True,
                samesite="lax",
                # Secure tied to env=prod via the same heuristic the
                # session cookie uses. Behind the public demo's
                # reverse proxy this is always HTTPS, but local dev
                # over HTTP would lose the cookie if we hard-set
                # Secure=True.
                secure=s.env == "prod",
                path="/",
            )
        return response
