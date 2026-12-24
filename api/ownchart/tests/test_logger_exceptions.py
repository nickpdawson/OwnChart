"""Scrubbed exception logging and URL fields (ownchart#124).

`log.exception(...)` used to render only `"exc_info": true`, so a 500
left no traceback. The structlog chain now turns exc_info into a
structured exception: type, scrubbed message, frames (file, line,
function), and the cause chain. Bound SQL parameters, emails and query
strings never reach the output. `url` fields keep only the scheme and
word-like path segments.
"""

from __future__ import annotations

import json
from typing import Any

import structlog

from ownchart.core import logger as oc_logger

EMAIL = "jane.patient@example.com"
NAME = "Janet Q Patient"


def _render(event_dict: dict[str, Any]) -> dict[str, Any]:
    """Run the processors configure_logging installs, minus timestamps."""
    out = oc_logger._scrub_exception(None, "error", event_dict)
    out = oc_logger._redact_phi(None, "error", dict(out))
    rendered: dict[str, Any] = json.loads(
        structlog.processors.JSONRenderer()(None, "error", out),
    )
    return rendered


class FakeStatementError(Exception):
    """Shaped like SQLAlchemy's DBAPIError text: statement, then params."""


def _boom() -> None:
    raise FakeStatementError(
        "duplicate key value violates unique constraint\n"
        "[SQL: INSERT INTO users (email, display_name) VALUES ($1, $2)]\n"
        "[parameters: ('" + EMAIL + "', ['" + NAME + "]', 'x'])]"
    )


def test_exception_is_structured_and_scrubbed() -> None:
    try:
        _boom()
    except FakeStatementError:
        rendered = _render({"event": "unhandled_exception", "exc_info": True})

    raw = json.dumps(rendered)
    assert "exc_info" not in rendered
    exc = rendered["exception"]
    assert exc["type"].endswith("FakeStatementError")
    assert "duplicate key value" in exc["message"]
    assert EMAIL not in raw
    assert NAME not in raw
    assert "[parameters: [redacted]]" in exc["message"]
    functions = [f["function"] for f in exc["frames"]]
    assert "_boom" in functions
    assert all(set(f) == {"file", "line", "function"} for f in exc["frames"])
    assert any(f["file"].endswith("test_logger_exceptions.py") for f in exc["frames"])


def test_postgres_detail_line_is_dropped() -> None:
    try:
        raise FakeStatementError(
            "duplicate key\nDETAIL: Key (display_name)=(" + NAME + ") already exists."
        )
    except FakeStatementError:
        rendered = _render({"event": "x", "exc_info": True})
    assert NAME not in json.dumps(rendered)


def test_cause_chain_is_included_and_scrubbed() -> None:
    try:
        try:
            raise ValueError("bad token=abcdef0123456789 for " + EMAIL)
        except ValueError as inner:
            raise RuntimeError("wrapper") from inner
    except RuntimeError as e:
        rendered = _render({"event": "x", "exc_info": e})

    exc = rendered["exception"]
    assert exc["type"] == "builtins.RuntimeError"
    assert exc["cause"]["type"] == "builtins.ValueError"
    assert "abcdef0123456789" not in json.dumps(rendered)
    assert EMAIL not in json.dumps(rendered)


def test_cause_chain_is_bounded() -> None:
    def nest(n: int) -> None:
        if n == 0:
            raise KeyError("root")
        try:
            nest(n - 1)
        except Exception as e:
            raise RuntimeError(f"level {n}") from e

    try:
        nest(10)
    except RuntimeError as e:
        exc = _render({"event": "x", "exc_info": e})["exception"]
    depth = 0
    while "cause" in exc:
        exc = exc["cause"]
        depth += 1
    assert depth == oc_logger._MAX_CHAIN - 1


def test_scrubbed_even_with_debug_payloads(monkeypatch: Any) -> None:
    from ownchart.core.config import get_settings

    monkeypatch.setattr(get_settings(), "debug_payloads", True)
    try:
        _boom()
    except FakeStatementError:
        rendered = _render({"event": "x", "exc_info": True})
    assert EMAIL not in json.dumps(rendered)
    assert "frames" in rendered["exception"]


def test_no_exc_info_leaves_event_alone() -> None:
    assert _render({"event": "ok", "exc_info": False}) == {"event": "ok"}
    assert _render({"event": "ok"}) == {"event": "ok"}


def test_configure_logging_installs_the_processor_before_redaction() -> None:
    oc_logger.configure_logging()
    procs = structlog.get_config()["processors"]
    assert oc_logger._scrub_exception in procs
    assert procs.index(oc_logger._scrub_exception) < procs.index(oc_logger._redact_phi)
    assert isinstance(procs[-1], structlog.processors.JSONRenderer)


def test_url_fields_drop_host_ids_and_query() -> None:
    url = "https://fhir.stmarys-health.org/api/FHIR/R4/Patient/eXyZ12-3abc/$everything?_since=2024-01-01&code=SECRET"
    rendered = _render({"event": "fhir_fetch_failed", "url": url})
    assert rendered["url"] == "https://[host]/api/FHIR/R4/Patient/:id/:id"
    nested = _render({"event": "x", "ctx": {"url": "https://ehr.example.org/Observation/12345678"}})
    assert nested["ctx"]["url"] == "https://[host]/Observation/:id"


def test_url_scrub_edge_cases() -> None:
    assert oc_logger.scrub_url("/api/connectors/abc-123/sync") == "/api/connectors/:id/sync"
    assert oc_logger.scrub_url("") == oc_logger._REDACT_TOKEN
    assert oc_logger.scrub_url("https://user:pw@host.example:8443") == "https://[host]"
    assert oc_logger.scrub_url("http://[::1") == oc_logger._REDACT_TOKEN
    rendered = _render({"event": "x", "url": None})
    assert rendered["url"] is None


def test_pydantic_validation_error_never_logs_the_input() -> None:
    from pydantic import BaseModel, ValidationError

    class Patient(BaseModel):
        birthDate: int

    secret = "Janet Patient has HIV, lives at 12 Elm St"
    try:
        Patient.model_validate({"birthDate": secret})
    except ValidationError:
        rendered = _render({"event": "x", "exc_info": True})
    raw = json.dumps(rendered)
    assert "Janet" not in raw and "Elm" not in raw
    assert "birthDate: int_parsing" in rendered["exception"]["message"]


def test_driver_and_builtin_messages_drop_quoted_and_argument_values() -> None:
    for exc in (
        Exception("invalid input for query argument $1: Janet Patient (expected int)"),
        ValueError("invalid literal for int() with base 10: 'Janet Patient'"),
        KeyError("Janet Patient"),
        Exception('Value error, "Janet Patient" input_value=Janet Patient, input_type=str'),
    ):
        try:
            raise exc
        except Exception:
            rendered = _render({"event": "x", "exc_info": True})
        assert "Janet" not in json.dumps(rendered), exc
