"""Declarative, non-secret application config loaded from YAML.

Three-tier config shape for OwnChart (open-source self-hosted posture):

  Tier 1 — Secrets (env vars from infra/.env):
            session_secret, token_dek, db_password, anthropic_api_key,
            *_CLIENT_ID, smtp_password, etc. Already handled by
            `core.config.Settings` (BaseSettings).

  Tier 2 — Non-secret app config (this module, infra/config.yaml):
            instance branding, auth posture, smtp settings sans password,
            llm model defaults, ingest caps, privacy defaults.

  Tier 3 — Domain seed data (infra/connectors.seed.yaml,
            api/ownchart/prompts/*.yaml): provider connectors, LLM prompts.

`get_app_config()` is the single read entry point. Defaults are reasonable
when no config.yaml is present (env-only deployments work). When config.yaml
is mounted at /app/infra/config.yaml, its values take effect.

Keys that also exist as ``OWNCHART_*`` settings (public URL, session
cookie, LLM models, debug payloads) are resolved once in
``core/config.py`` (environment over config.yaml over default), and
``get_app_config()`` reports those effective values, so the two views
never disagree. See ``FILE_OVERLAY`` there.

A malformed or invalid config.yaml fails startup when ``env`` is ``prod``.
Elsewhere it logs a warning and runs on defaults so a developer can still
log in and fix it. Keys the model does not know are ignored and named in
the startup report: a typo or a removed key is visible, not silent.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from .config import ConfigError, get_settings
from .logger import get_logger

log = get_logger("ownchart.core.app_config")

DEFAULT_CONFIG_PATH = "/app/infra/config.yaml"


class InstanceConfig(BaseModel):
    name: str = "OwnChart"
    # Overlaps OWNCHART_PUBLIC_BASE_URL; resolved in core/config.py.
    public_base_url: str = "http://localhost:8080"


class ServerConfig(BaseModel):
    """Network / reverse-proxy trust (P1-8a).

    ``trusted_proxies`` is the allowlist of reverse proxies that sit in
    front of OwnChart, as plain IPs or CIDR blocks (e.g.
    ``["10.25.1.182/32", "173.245.48.0/20"]``). Client-IP attribution
    (rate limiting, audit) trusts ``X-Forwarded-For`` ONLY when the direct
    socket peer matches one of these (or the compose web hop named by
    ``OWNCHART_TRUSTED_WEB_HOST``) — otherwise the forwarded headers are
    attacker-controlled and are ignored in favour of the socket peer. The
    header is walked right-to-left past trusted entries; the first address
    that is not trusted is the client. Empty (the default) = trust nothing
    beyond the web hop.
    """

    trusted_proxies: list[str] = Field(default_factory=list)
    # Cloudflare edge ranges. ``CF-Connecting-IP`` is believed only when the
    # hop that handed the request to the trusted chain is inside one of
    # these; otherwise any client could choose its own bucket by sending
    # the header. Empty (the default) = the header is ignored.
    cloudflare_proxy_cidrs: list[str] = Field(default_factory=list)


class AuthConfig(BaseModel):
    allow_self_registration: bool = False  # V1 single-tenant
    require_email_verification: bool = False  # only meaningful with smtp.enabled
    # Both overlap OWNCHART_SESSION_*; resolved in core/config.py.
    session_max_age_days: int = Field(default=14, ge=1)
    session_cookie_name: str = "ownchart_session"


class SmtpConfig(BaseModel):
    """When `enabled=False` (default), password reset / email verification UI
    affordances are hidden and any backend code that would email is a no-op.
    Password is sourced from OWNCHART_SMTP_PASSWORD env var (Tier 1)."""

    enabled: bool = False
    host: str | None = None
    port: int = 587
    use_tls: bool = True
    username: str | None = None
    from_address: str | None = None


class LlmConfig(BaseModel):
    # Both overlap OWNCHART_ANTHROPIC_*_MODEL; resolved in core/config.py.
    default_model: str = "claude-opus-4-7"
    vision_model: str = "claude-opus-4-7"


class PrivacyConfig(BaseModel):
    """Overlaps OWNCHART_DEBUG_PAYLOADS; resolved in core/config.py, where
    an explicit environment value wins. Refused outright when env=prod."""

    debug_payloads_default: bool = False


class IngestConfig(BaseModel):
    # Resource boundary for every upload / extraction lane (P0-5, release
    # review 2026-07-20). These YAML values are the single source of truth;
    # they are read + enforced by `ingest/limits.py` on every ingest path
    # (photo, PDF, CCDA, voice, note, auto-export file + REST push).
    max_attachment_bytes: int = 50 * 1024 * 1024  # 50 MB per uploaded file / body
    max_pdf_pages: int = 200                       # render/OCR at most this many pages
    max_image_pixels: int = 100 * 1000 * 1000      # 100 MP decompression-bomb guard
    max_files_per_request: int = 50                # file-count cap on multi-file endpoints


class AppConfig(BaseModel):
    instance: InstanceConfig = Field(default_factory=InstanceConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    smtp: SmtpConfig = Field(default_factory=SmtpConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    ingest: IngestConfig = Field(default_factory=IngestConfig)


def unknown_keys(raw: Any, model: type[BaseModel] = AppConfig, prefix: str = "") -> list[str]:
    """Dotted paths in ``raw`` that ``model`` does not define (pure).

    Pydantic ignores them, so without this a typo or a key removed in a
    release (``ingest.vision_extraction_enabled``, ``retention.*``) would
    look configured and do nothing.
    """
    if not isinstance(raw, dict):
        return []
    found: list[str] = []
    for key, value in raw.items():
        path = f"{prefix}{key}"
        field = model.model_fields.get(str(key))
        if field is None:
            found.append(path)
            continue
        sub = field.annotation
        if isinstance(sub, type) and issubclass(sub, BaseModel):
            found.extend(unknown_keys(value, sub, prefix=f"{path}."))
    return sorted(found)


def config_path() -> Path:
    return Path(os.environ.get("OWNCHART_CONFIG_PATH", DEFAULT_CONFIG_PATH))


def load_app_config(*, strict: bool, path: Path | None = None) -> tuple[AppConfig, list[str]]:
    """Read config.yaml. Returns the config and notes for the startup report.

    Does not log: ``core/config.get_settings`` calls this while it is
    being computed, and the logger's PHI filter calls ``get_settings``.
    ``strict`` (env=prod) turns a malformed or invalid file into
    ``ConfigError`` instead of a silent fallback to defaults.
    """
    p = path or config_path()
    notes: list[str] = []
    if not p.exists():
        notes.append(f"{p} not present; config.yaml defaults apply")
        return AppConfig(), notes
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("top level is not a mapping")
        cfg = AppConfig.model_validate(raw)
    except Exception as e:  # noqa: BLE001
        # The class name only: pydantic and YAML errors quote the input.
        reason = f"{p} is not valid ({type(e).__name__})"
        if strict:
            raise ConfigError(f"Refusing to start with env=prod: {reason}") from None
        notes.append(f"{reason}; running on config.yaml defaults")
        return AppConfig(), notes
    ignored = unknown_keys(raw)
    if ignored:
        notes.append("config.yaml keys ignored (unknown): " + ", ".join(ignored))
    return cfg, notes


def _with_effective_values(cfg: AppConfig) -> AppConfig:
    """Copy of ``cfg`` whose overlapping keys hold the values
    ``get_settings()`` resolved, so both views agree."""
    s = get_settings()
    out = cfg.model_copy(deep=True)
    out.instance.public_base_url = s.public_base_url
    out.auth.session_cookie_name = s.session_cookie_name
    out.auth.session_max_age_days = max(1, s.session_max_age_seconds // 86400)
    out.llm.default_model = s.anthropic_default_model
    out.llm.vision_model = s.anthropic_vision_model
    out.privacy.debug_payloads_default = s.debug_payloads
    return out


@lru_cache(maxsize=1)
def get_app_config() -> AppConfig:
    s = get_settings()
    cfg, _notes = load_app_config(strict=s.env == "prod")
    effective = _with_effective_values(cfg)
    log.info("app_config_loaded", path=str(config_path()), instance=effective.instance.name)
    return effective
