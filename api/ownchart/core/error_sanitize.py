"""Error text that is safe to store or return (P1-13).

Exception messages are not PHI-free. A vendor 400 can echo the request
(record excerpts), a SQL error carries bound parameter values, an httpx
error carries the URL with its query string (OAuth codes, tokens), and a
parser error can quote document text. Field-name redaction in the logger
cannot catch any of that, because the sensitive part is the value.

Two helpers:

- ``safe_error_summary(exc)`` is what goes into Postgres columns
  (``error``, ``last_error``, ``error_message``, ``page_errors``,
  ``raw_metadata``), HTTP error bodies and arq job results. It never
  contains the exception message: only the class name, an HTTP status
  when the exception carries one, and one hint picked from a fixed
  vocabulary by matching the message. Every output token comes from code,
  not from the exception.

- ``scrub_text(text)`` is for the log channel, where some detail helps an
  operator. It removes emails, bearer/basic credentials, ``key=value``
  secrets, URL query strings and fragments, long digit runs (MRNs, phone
  numbers, account numbers) and date-of-birth shaped tokens, and caps the
  length. It is a best-effort filter, not a guarantee, which is why
  database columns use ``safe_error_summary`` instead.
"""

from __future__ import annotations

import re

# (needle in the lower-cased message, hint). First match wins. Hints are
# fixed strings, so nothing from the message is ever copied out.
_HINTS: tuple[tuple[str, str], ...] = (
    ("revoked", "revoked"),
    ("invalid_grant", "invalid_grant"),
    ("expired", "expired"),
    ("rate limit", "rate_limited"),
    ("rate_limit", "rate_limited"),
    ("too many requests", "rate_limited"),
    ("overload", "overloaded"),
    ("timed out", "timeout"),
    ("timeout", "timeout"),
    ("unauthorized", "unauthorized"),
    ("authentication", "authentication"),
    ("invalid_api_key", "authentication"),
    ("forbidden", "forbidden"),
    ("permission", "permission"),
    ("not found", "not_found"),
    ("not_found", "not_found"),
    ("context length", "context_length"),
    ("too long", "context_length"),
    ("invalid_request", "invalid_request"),
    ("connection", "connection"),
    ("connect", "connection"),
    ("ssl", "tls"),
    ("certificate", "tls"),
    ("json", "parse"),
    ("decode", "parse"),
    ("not configured", "not_configured"),
    ("not_configured", "not_configured"),
    ("no space", "disk_full"),
    ("disk", "disk"),
)

_CLASS_NAME = re.compile(r"[^A-Za-z0-9_.]")
_HTTP_IN_MESSAGE = re.compile(r"\bHTTP[ /_]?(\d{3})\b", re.IGNORECASE)


def _status_code(exc: BaseException) -> int | None:
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and 100 <= value <= 599:
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    if isinstance(value, int) and 100 <= value <= 599:
        return value
    # Our own messages often say "HTTP 401". Only the three digits are
    # taken, and only when they form a valid status.
    try:
        m = _HTTP_IN_MESSAGE.search(str(exc))
    except Exception:  # noqa: BLE001
        return None
    if m and 100 <= int(m.group(1)) <= 599:
        return int(m.group(1))
    return None


def error_hint(exc: BaseException) -> str | None:
    """The first fixed hint whose needle appears in the message, if any."""
    try:
        msg = str(exc).lower()
    except Exception:  # noqa: BLE001
        return None
    for needle, hint in _HINTS:
        if needle in msg:
            return hint
    return None


def safe_error_summary(exc: BaseException, *, code: str | None = None) -> str:
    """A storable description of ``exc`` with no text from its message.

    ``code`` is an optional caller-chosen stable code (a literal in the
    calling code, never derived from input) put first, e.g.
    ``safe_error_summary(e, code="refresh_failed")`` →
    ``"refresh_failed: HTTPStatusError http_401 unauthorized"``.
    """
    parts = [_CLASS_NAME.sub("", type(exc).__name__)[:64] or "Exception"]
    status = _status_code(exc)
    if status is not None:
        parts.append(f"http_{status}")
    hint = error_hint(exc)
    if hint is not None:
        parts.append(hint)
    summary = " ".join(parts)
    return f"{code}: {summary}" if code else summary


_REDACTED = "[redacted]"
_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization headers and bare bearer/basic credentials.
    (re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + _REDACTED),
    # key=value / key: value secrets (password, token, secret, code, key).
    (
        re.compile(
            r"(?i)\b([a-z_]*(?:password|passwd|secret|token|api[_-]?key|"
            r"client[_-]?secret|code|session|cookie|authorization)[a-z_]*)"
            r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&)\]}]+)"
        ),
        r"\1\2" + _REDACTED,
    ),
    # URL query strings and fragments: keep scheme/host/path, drop the rest.
    (re.compile(r"(https?://[^\s?#\"'<>]+)[?#][^\s\"'<>]*"), r"\1?" + _REDACTED),
    # Email addresses.
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), _REDACTED),
    # JWT-shaped tokens.
    (re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}"), _REDACTED),
    # Date-of-birth shaped dates (1990-01-31, 01/31/1990).
    (re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b"), _REDACTED),
    (re.compile(r"\b\d{1,2}/\d{1,2}/(?:19|20)?\d{2}\b"), _REDACTED),
    # Long digit runs: MRNs, phone and account numbers, SSNs with dashes.
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), _REDACTED),
    (re.compile(r"\+?\d[\d -]{6,}\d"), _REDACTED),
    # SQL parameter dumps from SQLAlchemy / asyncpg.
    (re.compile(r"(?is)\[parameters:.*?\]"), "[parameters: " + _REDACTED + "]"),
    (re.compile(r"(?is)\bDETAIL:.*"), "DETAIL: " + _REDACTED),
)

MAX_SCRUBBED_LEN = 300


def scrub_text(text: str, *, max_len: int = MAX_SCRUBBED_LEN) -> str:
    """Best-effort removal of secrets and identifiers from free text."""
    out = text
    for pattern, repl in _SCRUB_PATTERNS:
        out = pattern.sub(repl, out)
    if len(out) > max_len:
        out = out[:max_len] + "…"
    return out


def scrubbed_error(exc: BaseException) -> str:
    """``ClassName: scrubbed message`` for the log channel only."""
    try:
        msg = str(exc)
    except Exception:  # noqa: BLE001
        msg = ""
    name = type(exc).__name__
    return f"{name}: {scrub_text(msg)}" if msg else name


__all__ = [
    "MAX_SCRUBBED_LEN",
    "error_hint",
    "safe_error_summary",
    "scrub_text",
    "scrubbed_error",
]
