"""PHI-safe structured logger.

Default behaviour: redact any field that smells like patient text. Raw payload
logging is gated behind OWNCHART_DEBUG_PAYLOADS=1 and emits a noisy WARN at
startup so it can never silently leak.
"""

import logging
import re
import sys
import traceback
from collections.abc import MutableMapping
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import structlog

from .config import get_settings
from .error_sanitize import scrub_text

# Field names that almost certainly carry PHI. Match conservatively — we'd
# rather over-redact than leak.
_REDACT_KEYS = {
    "text",
    "excerpt",
    "ocr",
    "ocr_text",
    "page_text",
    "note",
    "notes",
    "patient",
    "patient_name",
    "name",
    "dob",
    "address",
    "phone",
    "email",
    "ssn",
    "mrn",
    "narrative",
    "summary",
    "answer",
    "query",
    "question",
    "prompt",
    "system",
    "user_message",
    "completion",
    "anthropic_response",
    "claim",
    "fact",
    "value",
    "raw",
    "body",
    "content",
    "image_b64",
    "embedding",
    # Upload filenames and captions are patient-chosen text ("biopsy
    # results Jane.pdf"). P1-13.
    "filename",
    "original_filename",
    "file_name",
    "caption",
    "user_supplied_caption",
    "source_label",
}

# Free-text diagnostic fields. Their values are exception messages and
# similar, which can carry emails, tokens, URLs with OAuth codes or SQL
# parameters; field-name redaction cannot see that, so the value is
# scrubbed instead (core/error_sanitize.py). P1-13.
_SCRUB_KEYS = {"error", "exc", "detail", "reason", "message", "msg"}

# URL fields. A FHIR URL names the patient's health system in the host and
# carries patient and resource ids in the path and query (#124), so these
# keep only the scheme and the word-like path segments.
_URL_KEYS = {"url"}
_URL_WORD_SEGMENT = re.compile(r"^(?:[A-Za-z]{1,40}|[A-Za-z]{1,6}\d{1,2})$")

# Bounds on what one logged exception can emit.
_MAX_FRAMES = 40
_MAX_CHAIN = 3

_REDACT_TOKEN = "[REDACTED-PHI]"  # noqa: S105 - redaction marker, not a secret


def _redact_phi(
    _logger: Any, _name: str, event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    settings = get_settings()
    if settings.debug_payloads:
        return event_dict
    walked: MutableMapping[str, Any] = _walk(dict(event_dict))
    return walked


def _walk(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _walk_item(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk(v) for v in value]
    return value


def scrub_url(value: str) -> str:
    """``https://fhir.hospital.org/R4/Patient/eAB3?x=1`` →
    ``https://[host]/R4/Patient/:id``. Resource names and version
    segments stay; ids, host, port, credentials, query and fragment go."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return _REDACT_TOKEN
    segments = [
        seg if _URL_WORD_SEGMENT.match(seg) else ":id"
        for seg in parts.path.split("/") if seg
    ]
    path = "/" + "/".join(segments) if segments else ""
    if parts.scheme or parts.netloc:
        return f"{parts.scheme or 'unknown'}://[host]{path}"
    return path or _REDACT_TOKEN


def _walk_item(key: Any, value: Any) -> Any:
    if key in _REDACT_KEYS:
        return _REDACT_TOKEN
    if key in _URL_KEYS and value is not None and not isinstance(value, dict | list):
        return scrub_url(str(value))
    if key in _SCRUB_KEYS and isinstance(value, str):
        return scrub_text(value)
    return _walk(value)


def _exception_from(exc_info: Any) -> BaseException | None:
    if isinstance(exc_info, BaseException):
        return exc_info
    if isinstance(exc_info, tuple) and len(exc_info) == 3:
        value = exc_info[1]
        return value if isinstance(value, BaseException) else None
    if exc_info:
        return sys.exc_info()[1]
    return None


# Values that exception messages quote back. Pydantic prints the rejected
# input (`input_value='...'`), asyncpg the bad argument (`query argument
# $1: '...'`), Python itself the literal (`invalid literal for int():
# '...'`). All of them can be patient text, so every quoted literal goes.
_QUOTED = re.compile(r"'(?:[^'\\\n]|\\.)*'" + r'|"(?:[^"\\\n]|\\.)*"')
_INPUT_FIELD = re.compile(r"(?i)\binput_(value|type)=[^\n]*")
_QUERY_ARG = re.compile(r"(?i)(query argument \$\d+:)[^\n]*")


def _validation_summary(exc: BaseException) -> str | None:
    """Pydantic errors as `loc: type` pairs, never the input."""
    errors = getattr(exc, "errors", None)
    if not callable(errors) or type(exc).__name__ != "ValidationError":
        return None
    try:
        items = errors(include_input=False, include_url=False, include_context=False)
    except Exception:  # noqa: BLE001
        return None
    parts = [
        ".".join(str(p) for p in item.get("loc", ())) + ": " + str(item.get("type", ""))
        for item in items[:10]
    ]
    return f"{len(items)} validation error(s): " + "; ".join(parts)


def _scrubbed_message(exc: BaseException) -> str:
    summary = _validation_summary(exc)
    if summary is not None:
        return scrub_text(_QUOTED.sub("'[redacted]'", summary))
    try:
        msg = str(exc)
    except Exception:  # noqa: BLE001
        return ""
    # SQLAlchemy appends the bound values after "[parameters:"; they can
    # contain lists whose "]" ends scrub_text's pattern early, so cut the
    # whole tail before scrubbing.
    cut = msg.find("[parameters:")
    if cut >= 0:
        msg = msg[:cut] + "[parameters: [redacted]]"
    msg = _INPUT_FIELD.sub(r"input_\1=[redacted]", msg)
    msg = _QUERY_ARG.sub(r"\1 [redacted]", msg)
    msg = _QUOTED.sub("'[redacted]'", msg)
    return scrub_text(msg)


def _frames(tb: TracebackType | None) -> list[dict[str, Any]]:
    # File, line and function only: no locals and no source text, so
    # nothing from the request or the database reaches the log.
    frames = traceback.extract_tb(tb)[-_MAX_FRAMES:]
    return [
        {"file": f.filename, "line": f.lineno, "function": f.name}
        for f in frames
    ]


def _describe_exception(exc: BaseException, depth: int = 0) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": f"{type(exc).__module__}.{type(exc).__qualname__}",
        "message": _scrubbed_message(exc),
        "frames": _frames(exc.__traceback__),
    }
    cause = exc.__cause__
    if cause is None and not exc.__suppress_context__:
        cause = exc.__context__
    if cause is not None and depth + 1 < _MAX_CHAIN:
        out["cause"] = _describe_exception(cause, depth + 1)
    return out


def _scrub_exception(
    _logger: Any, _name: str, event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Replace `exc_info` with a structured, scrubbed exception (#124).

    Without this, `log.exception(...)` rendered only `"exc_info": true`
    and the traceback was lost. structlog's own formatter would print the
    raw message instead, which for a database error includes the bound
    SQL parameters. This keeps the frames and runs the message through
    scrub_text, also when OWNCHART_DEBUG_PAYLOADS is on.
    """
    exc_info = event_dict.pop("exc_info", None)
    exc = _exception_from(exc_info)
    if exc is not None:
        event_dict["exception"] = _describe_exception(exc)
    return event_dict


def configure_logging() -> None:
    settings = get_settings()

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=logging.INFO,
    )

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _scrub_exception,
            _redact_phi,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )

    if settings.debug_payloads:
        # Big loud warning so this is never silent.
        log = structlog.get_logger("ownchart.startup")
        log.warning(
            "phi_debug_payloads_enabled",
            note="Raw payload logging is on. PHI may appear in logs.",
        )


def get_logger(name: str) -> Any:
    return structlog.get_logger(name)
