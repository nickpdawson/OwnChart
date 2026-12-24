"""Privacy tiers, the YAML `off` fix, the binding default provider, and
the consent audit row (ownchart#112, #113, #118, #127).

Fake session and fake provider throughout: no database, no network.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ownchart.extract import clinical_note as cn
from ownchart.extract import vision
from ownchart.llm import anthropic_client as ac
from ownchart.llm import egress
from ownchart.llm.providers import registry as provider_registry
from ownchart.llm.providers.base import LlmResponse, ProviderUnavailable
from ownchart.models.audit_event import AuditEvent
from ownchart.routes import consent as consent_route
from ownchart.settings import registry as settings_registry

# ---------------------------------------------------------------------------
# Fakes


def _prompt() -> SimpleNamespace:
    return SimpleNamespace(
        model="claude-haiku-4-5", system="s", tools=[],
        version_tag="t@1", render=lambda **kw: "rendered",
    )


def _user(**over: Any) -> SimpleNamespace:
    base = dict(id=uuid.uuid4(), phi_consent_granted=True, disabled=False)
    base.update(over)
    return SimpleNamespace(**base)


class _Result:
    def __init__(self, value: Any) -> None:
        self._v = value

    def scalar_one_or_none(self) -> Any:
        return self._v


class _Session:
    """Answers user_settings lookups per key; everything else is None."""

    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self.settings = settings or {}
        self.added: list[Any] = []
        self.commits = 0

    async def execute(self, stmt: Any, *a: Any, **k: Any) -> _Result:
        if "user_settings" in str(stmt):
            params = stmt.compile().params
            key = next((v for v in params.values() if v in self.settings), None)
            if key is not None:
                return _Result(SimpleNamespace(key=key, value=self.settings[key]))
        return _Result(None)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def get(self, *a: Any, **k: Any) -> None:
        return None


def _fake_provider(calls: list[Any], key: str = "anthropic") -> SimpleNamespace:
    async def _call(request: Any) -> LlmResponse:
        calls.append(request)
        return LlmResponse(
            raw_text="ok", tool_input={"a": 1}, stop_reason="end_turn",
            usage={"input_tokens": 1}, provider=key, model=request.model,
        )
    return SimpleNamespace(key=key, label="Fake", is_configured=lambda: True, call=_call)


def _install(monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> list[Any]:
    """Patch provider resolution and the budget; returns the preferences
    resolve_provider was called with."""
    prefs: list[Any] = []

    def _resolve(pref: Any = None, **kw: Any) -> SimpleNamespace:
        prefs.append(pref)
        return _fake_provider(calls)
    monkeypatch.setattr(ac, "resolve_provider", _resolve)

    async def _enforce(db: Any, user: Any, **k: Any) -> None:
        return None
    monkeypatch.setattr(ac, "enforce_monthly_ceiling", _enforce)
    return prefs


async def _call(session: _Session, *, purpose: str = "unit_test", **kw: Any) -> Any:
    return await ac.call_with_tool(
        session, _user(), _prompt(), user_vars={}, purpose=purpose, **kw,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# ownchart#113: the registry never holds a boolean where a string belongs


def test_privacy_mode_off_is_the_string_off() -> None:
    s = settings_registry.get_registry().get("ai.privacy_mode")
    assert "off" in s.choices
    assert False not in s.choices
    assert all(isinstance(c, str) for c in s.choices)


def test_every_enum_choice_in_the_registry_is_a_string() -> None:
    for s in settings_registry.list_settings():
        if s.type == "enum":
            assert s.choices and all(isinstance(c, str) for c in s.choices), s.key
            assert s.default in s.choices, s.key


def test_loader_refuses_an_unquoted_yaml_off(tmp_path: Path) -> None:
    bad = tmp_path / "registry.yaml"
    bad.write_text(
        "settings:\n"
        "  - key: x.mode\n"
        "    label: X\n"
        "    description: X\n"
        "    section: s\n"
        "    scope: user\n"
        "    storage: database\n"
        "    type: enum\n"
        "    choices: [off, on_demand]\n"
        "    default: on_demand\n",
        encoding="utf-8",
    )
    with pytest.raises(settings_registry.SettingsError, match="non-string choices"):
        settings_registry._Registry(bad)


def test_loader_refuses_a_default_outside_the_choices(tmp_path: Path) -> None:
    bad = tmp_path / "registry.yaml"
    bad.write_text(
        "settings:\n"
        "  - key: x.mode\n"
        "    label: X\n"
        "    description: X\n"
        "    section: s\n"
        "    scope: user\n"
        "    storage: database\n"
        "    type: enum\n"
        "    choices: [\"off\", daily]\n"
        "    default: weekly\n",
        encoding="utf-8",
    )
    with pytest.raises(settings_registry.SettingsError, match="not one of its choices"):
        settings_registry._Registry(bad)


async def test_legacy_false_row_reads_back_as_off() -> None:
    session = _Session({"ai.privacy_mode": False})
    value = await settings_registry.effective(session, _user(), "ai.privacy_mode")  # type: ignore[arg-type]
    assert value == "off"


async def test_privacy_mode_off_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    _install(monkeypatch, calls)
    s = _Session({"ai.privacy_mode": "off"})
    with pytest.raises(egress.LlmEgressDenied) as ei:
        await _call(s)
    assert ei.value.code == "ai_off"
    assert calls == [] and s.added == [] and s.commits == 0


@pytest.mark.parametrize("stored", [False, None, "", "everything", 0])
async def test_unknown_or_legacy_privacy_values_fail_closed(
    monkeypatch: pytest.MonkeyPatch, stored: Any,
) -> None:
    """A gate that only matches the exact string "off" let a YAML
    boolean through. Anything that is not a known mode now refuses."""
    calls: list[Any] = []
    _install(monkeypatch, calls)
    # A None value means "row holds null", not "no row".
    s = _Session({"ai.privacy_mode": stored})
    with pytest.raises(egress.LlmEgressDenied) as ei:
        await _call(s)
    assert ei.value.code == "ai_off"
    assert calls == []


# ---------------------------------------------------------------------------
# ownchart#112: payload tiers


@pytest.mark.parametrize(("purpose", "has_image", "declared", "want"), [
    ("ask_query", False, None, "selected_evidence"),
    ("source_sensemaking", False, "metadata", "metadata"),
    ("ask_query", True, None, "full_source"),
    ("ask_query", True, "metadata", "full_source"),
    ("extract_clinical_note", False, None, "full_source"),
    ("extract_clinical_note", False, "metadata", "full_source"),
    ("extract_fax_vision", False, "selected_evidence", "full_source"),
    ("personal_photo_vision", False, None, "full_source"),
])
def test_required_payload_tier(
    purpose: str, has_image: bool, declared: str | None, want: str,
) -> None:
    assert egress.required_payload_tier(
        purpose, has_image=has_image, declared=declared,
    ) == want


def test_unknown_declared_tier_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="unknown payload tier"):
        egress.required_payload_tier("ask_query", declared="full")


@pytest.mark.parametrize(("mode", "kwargs", "allowed"), [
    # metadata_only
    ("metadata_only", {}, False),
    ("metadata_only", {"payload_tier": "metadata"}, True),
    ("metadata_only", {"payload_tier": "selected_evidence"}, False),
    ("metadata_only", {"payload_tier": "metadata", "image_b64": "aGk=",
                       "image_media_type": "image/png"}, False),
    ("metadata_only", {"payload_tier": "metadata", "purpose": "extract_clinical_note"}, False),
    # selected_evidence (the default)
    ("selected_evidence", {}, True),
    ("selected_evidence", {"payload_tier": "metadata"}, True),
    ("selected_evidence", {"image_b64": "aGk=", "image_media_type": "image/png"}, False),
    ("selected_evidence", {"purpose": "extract_clinical_note"}, False),
    ("selected_evidence", {"purpose": "extract_fax_vision", "payload_tier": "full_source"}, False),
    # full_source
    ("full_source", {"image_b64": "aGk=", "image_media_type": "image/png"}, True),
    ("full_source", {"purpose": "extract_clinical_note", "payload_tier": "full_source"}, True),
    ("full_source", {}, True),
])
async def test_privacy_mode_caps_the_payload(
    monkeypatch: pytest.MonkeyPatch, mode: str, kwargs: dict[str, Any], allowed: bool,
) -> None:
    calls: list[Any] = []
    _install(monkeypatch, calls)
    s = _Session({"ai.privacy_mode": mode})
    if allowed:
        await _call(s, **kwargs)
        assert len(calls) == 1
        return
    with pytest.raises(egress.LlmEgressDenied) as ei:
        await _call(s, **kwargs)
    assert ei.value.code == "privacy_mode_blocks_payload"
    assert "Nothing was sent" in ei.value.message
    assert calls == [] and s.added == [] and s.commits == 0


def test_default_privacy_mode_is_selected_evidence() -> None:
    """Pinned because tier tests and the vision/clinical-note refusals
    below depend on it: the default does not allow full source."""
    s = settings_registry.get_registry().get("ai.privacy_mode")
    assert s.default == "selected_evidence"


async def test_clinical_note_refusal_returns_a_stable_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    _install(monkeypatch, calls)
    s = _Session()  # default privacy mode: selected_evidence
    source = SimpleNamespace(
        id=uuid.uuid4(), source_type="clinical_note", storage_uri="/nonexistent/note.txt",
        mime_type="text/plain", person_record_id=None, source_label="ED note",
        source_system=None, original_filename="note.txt",
        raw_metadata={"plaintext_excerpt": "Synthetic discharge summary. " * 5},
    )
    res = await cn.extract_clinical_note(s, _user(), source)  # type: ignore[arg-type]
    assert res.error == "ai_refused:privacy_mode_blocks_payload"
    assert res.fact_count == 0 and res.model_run_id is None
    assert calls == [] and s.added == []


async def test_personal_photo_refusal_returns_a_stable_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[Any] = []
    _install(monkeypatch, calls)
    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
    source = SimpleNamespace(
        id=uuid.uuid4(), person_record_id=None, captured_at=None,
        user_supplied_event_date=None, user_supplied_caption=None,
        original_filename="photo.png",
    )
    res = await vision.extract_personal_photo(
        _Session({"ai.privacy_mode": "selected_evidence"}), _user(), source, img,  # type: ignore[arg-type]
    )
    assert res.error == "ai_refused:privacy_mode_blocks_payload"
    assert res.structured_facts == []
    assert calls == []


async def test_personal_photo_with_unconfigured_provider_returns_a_stable_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A binding provider choice with no key must not crash the photo
    job (arq max_tries=1); it records a clean failure instead."""
    def _resolve(pref: Any = None, **kw: Any) -> Any:
        raise ProviderUnavailable("OpenAI is selected but has no API key configured.")
    monkeypatch.setattr(ac, "resolve_provider", _resolve)

    async def _no_byok(db: Any, user: Any) -> frozenset[str]:
        return frozenset()
    monkeypatch.setattr(ac, "_user_credential_providers", _no_byok)
    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
    source = SimpleNamespace(
        id=uuid.uuid4(), person_record_id=None, captured_at=None,
        user_supplied_event_date=None, user_supplied_caption=None,
        original_filename="photo.png",
    )
    res = await vision.extract_personal_photo(
        _Session({"ai.privacy_mode": "full_source", "ai.default_provider": "openai"}),  # type: ignore[arg-type]
        _user(), source, img,  # type: ignore[arg-type]
    )
    assert res.error == "ai_refused:ai_provider_unavailable"


async def test_fax_page_refusal_raises_for_the_job_to_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """extract_page keeps raising: the vision worker turns the refusal
    into a cancelled job with the stable code (see the s1 live test)."""
    calls: list[Any] = []
    _install(monkeypatch, calls)
    img = tmp_path / "page-1.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
    source = SimpleNamespace(
        id=uuid.uuid4(), person_record_id=None, source_label="fax",
        original_filename="fax.pdf",
    )
    with pytest.raises(egress.LlmEgressDenied) as ei:
        await vision.extract_page(
            _Session({"ai.privacy_mode": "selected_evidence"}), _user(), source,  # type: ignore[arg-type]
            page_number=1, image_path=img, page_anchor=SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert ei.value.code == "privacy_mode_blocks_payload"
    assert calls == []


# ---------------------------------------------------------------------------
# ownchart#118: ai.default_provider is binding at every call site


async def test_unset_default_provider_resolves_as_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    prefs = _install(monkeypatch, calls)
    await _call(_Session())
    assert prefs == ["auto"]
    assert len(calls) == 1


async def test_default_provider_setting_is_used_when_caller_passes_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    prefs = _install(monkeypatch, calls)
    await _call(_Session({"ai.default_provider": "openai"}))
    assert prefs == ["openai"]


async def test_explicit_provider_argument_wins_over_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    prefs = _install(monkeypatch, calls)
    await _call(_Session({"ai.default_provider": "openai"}), provider="anthropic")
    assert prefs == ["anthropic"]


async def test_unconfigured_default_provider_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """openai chosen, no key anywhere, Anthropic configured: the call
    must raise rather than quietly go to Anthropic."""
    anthropic_calls: list[Any] = []
    providers = {
        "anthropic": _fake_provider(anthropic_calls, "anthropic"),
        "openai": SimpleNamespace(key="openai", label="OpenAI", is_configured=lambda: False),
        "local_echo": _fake_provider([], "local_echo"),
    }
    monkeypatch.setattr(provider_registry, "_PROVIDERS", providers)
    monkeypatch.setattr(ac, "resolve_provider", provider_registry.resolve)

    async def _no_byok(db: Any, user: Any) -> frozenset[str]:
        return frozenset()
    monkeypatch.setattr(ac, "_user_credential_providers", _no_byok)

    with pytest.raises(ProviderUnavailable):
        await _call(_Session({"ai.default_provider": "openai"}))
    assert anthropic_calls == []


# ---------------------------------------------------------------------------
# ownchart#127: PUT /api/consent writes an audit row


class _Request:
    def __init__(self) -> None:
        self.client = SimpleNamespace(host="203.0.113.7")
        self.headers = {"user-agent": "pytest"}


@pytest.mark.parametrize(("before", "after"), [(False, True), (True, False), (True, True)])
async def test_consent_put_writes_consent_changed_audit_event(
    before: bool, after: bool,
) -> None:
    user = _user(phi_consent_granted=before)
    s = _Session()
    out = await consent_route.set_consent(
        consent_route.ConsentUpdate(granted=after, copy_version="settings-2026-12"),
        _Request(),  # type: ignore[arg-type]
        user,  # type: ignore[arg-type]
        s,  # type: ignore[arg-type]
    )
    assert out.granted is after
    assert user.phi_consent_granted is after
    assert s.commits == 1
    events = [e for e in s.added if isinstance(e, AuditEvent)]
    assert len(events) == 1
    ev = events[0]
    assert ev.event_type == "consent_changed"
    assert ev.user_id == user.id
    assert ev.detail["from"] is before and ev.detail["to"] is after
    assert ev.detail["copy_version"] == "settings-2026-12"
    assert ev.detail["changed_at"]
    assert ev.ip == "203.0.113.7"
    assert ev.user_agent == "pytest"


def test_consent_copy_version_is_optional_and_bounded() -> None:
    assert consent_route.ConsentUpdate(granted=True).copy_version is None
    with pytest.raises(ValueError):
        consent_route.ConsentUpdate(granted=True, copy_version="x" * 65)
