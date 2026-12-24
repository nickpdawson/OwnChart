"""Public demo boundary (audit 2026-11-10, item 2).

  - In demo mode, writes to sources / connectors / facts / topics /
    settings / llm-providers are refused even when the old
    OWNCHART_DEMO_ALLOW_INGEST flag is set — the escape hatch is gone.
  - The conversation / episode / consent allowlist still works.
  - The demo persona is created non-admin and demoted on startup if it
    somehow became an instance admin.
  - Source sensemaking's topic lookup is scoped to the source's record.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ownchart import main as m
from ownchart.core import demo_seed
from ownchart.llm import sensemaking


@pytest.fixture
def demo_client(monkeypatch):
    monkeypatch.setattr(m.settings, "demo_mode", True)
    monkeypatch.setattr(m.settings, "demo_allow_ingest", True, raising=False)
    return TestClient(m.app)


@pytest.mark.parametrize("path", [
    "/api/sources/pdf",
    "/api/connectors/epic/connect",
    "/api/facts/abc/correct",
    "/api/topics",
    "/api/settings/ai.privacy_mode",
    "/api/llm-providers/credentials",
    "/api/healthkit/sync",
    "/api/auto-export/ingest",
])
def test_demo_refuses_ingest_writes_even_with_legacy_flag(demo_client, path):
    r = demo_client.post(path, json={})
    assert r.status_code == 403, (path, r.status_code, r.text[:200])
    assert "Demo mode" in r.json()["detail"]


@pytest.mark.parametrize("method,path", [
    # ownchart#114: the shared account's password, global consent and the
    # demo's paired devices are not visitor-writable.
    ("POST", "/api/auth/password"),
    ("POST", "/api/auth/password/"),
    ("PUT", "/api/consent"),
    ("PUT", "/api/consent/"),
    ("DELETE", f"/api/auth/device/tokens/{uuid.uuid4()}"),
    ("POST", "/api/auth/register"),
    ("POST", "/api/auth/password/reset"),
    ("POST", "/api/auth/password/reset-request"),
    ("POST", "/api/auth/verify-email"),
    ("POST", "/api/auth/login/../password"),
    ("POST", "/api/auth/loginx"),
    ("POST", "/api/homework"),
])
def test_demo_refuses_credential_and_consent_writes(
    demo_client: TestClient, method: str, path: str,
) -> None:
    r = demo_client.request(method, path, json={})
    assert r.status_code == 403, (method, path, r.status_code, r.text[:200])
    assert "Demo mode" in r.json()["detail"]


@pytest.mark.parametrize("path", [
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/set-active-record",
    "/api/auth/device/pair",
])
def test_demo_exact_auth_paths_still_pass(demo_client: TestClient, path: str) -> None:
    # Reaches the route (422 / 401 / 200), proving the middleware let it by.
    r = demo_client.post(path, json={})
    assert r.status_code != 403, (path, r.status_code, r.text[:200])


def test_demo_allowlist_has_no_broad_auth_or_consent_prefix() -> None:
    assert "/api/auth/" not in m._DEMO_WRITE_ALLOWED_PREFIXES
    assert "/api/consent" not in m._DEMO_WRITE_ALLOWED_PREFIXES
    assert not any(p.startswith("/api/auth") for p in m._DEMO_WRITE_ALLOWED_PREFIXES)


def test_demo_allowlist_still_passes_through(demo_client):
    # Reaches the real route (auth fails → 401), proving the middleware
    # did not 403 it.
    r = demo_client.post("/api/conversations", json={})
    assert r.status_code != 403


def test_demo_reads_are_not_blocked(demo_client):
    r = demo_client.get("/api/sources")
    assert r.status_code != 403


def test_no_ingest_prefix_list_remains():
    assert not hasattr(m, "_DEMO_INGEST_ALLOWED_PREFIXES")


# ---------------------------------------------------------------------------
# Demo persona


class _Result:
    def __init__(self, v):
        self._v = v

    def scalar_one_or_none(self):
        return self._v


class _DB:
    def __init__(self, existing: Any) -> None:
        self.existing = existing
        self.added: list[Any] = []
        self.commits = 0

    async def execute(self, *a: Any, **k: Any) -> _Result:
        return _Result(self.existing)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


def _demo_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    s = SimpleNamespace(
        demo_mode=True,
        demo_user_email="demo@ownchart.me",
        demo_user_password=SimpleNamespace(get_secret_value=lambda: "pw"),
    )
    monkeypatch.setattr(demo_seed, "get_settings", lambda: s)
    monkeypatch.setattr(demo_seed, "hash_password", lambda p: f"hashed:{p}")
    monkeypatch.setattr(
        demo_seed, "verify_password", lambda p, h: h == f"hashed:{p}",
    )


def _existing(**over: Any) -> Any:
    base = dict(
        is_instance_admin=False,
        email="demo@ownchart.me",
        password_hash="hashed:pw",
        phi_consent_granted=True,
        session_token_version=3,
    )
    base.update(over)
    return SimpleNamespace(**base)


async def test_new_demo_user_is_not_instance_admin(monkeypatch):
    _demo_settings(monkeypatch)
    db = _DB(existing=None)
    assert await demo_seed.seed_demo_user_if_needed(db) is True  # type: ignore[arg-type]
    user = db.added[0]
    assert user.is_instance_admin is False
    assert user.phi_consent_granted is True


async def test_existing_admin_demo_user_is_demoted(monkeypatch):
    _demo_settings(monkeypatch)
    existing = _existing(is_instance_admin=True)
    db = _DB(existing=existing)
    assert await demo_seed.seed_demo_user_if_needed(db) is False  # type: ignore[arg-type]
    assert existing.is_instance_admin is False
    assert db.commits == 1


async def test_existing_non_admin_demo_user_untouched(monkeypatch):
    _demo_settings(monkeypatch)
    existing = _existing()
    db = _DB(existing=existing)
    await demo_seed.seed_demo_user_if_needed(db)  # type: ignore[arg-type]
    assert db.commits == 0
    assert existing.session_token_version == 3


async def test_drifted_demo_password_is_restored_and_sessions_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ownchart#114: a visitor changed the published password before the
    # allowlist was narrowed. Startup puts it back and bumps the session
    # version so the visitor's re-issued cookie stops working.
    _demo_settings(monkeypatch)
    existing = _existing(password_hash="hashed:attacker-choice")
    db = _DB(existing=existing)
    assert await demo_seed.seed_demo_user_if_needed(db) is False  # type: ignore[arg-type]
    assert existing.password_hash == "hashed:pw"
    assert existing.session_token_version == 4
    assert db.commits == 1


async def test_malformed_demo_password_hash_counts_as_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _demo_settings(monkeypatch)

    def _raises(p: str, h: str) -> bool:
        raise ValueError("not an argon2 hash")

    monkeypatch.setattr(demo_seed, "verify_password", _raises)
    existing = _existing(password_hash="garbage")
    db = _DB(existing=existing)
    await demo_seed.seed_demo_user_if_needed(db)  # type: ignore[arg-type]
    assert existing.password_hash == "hashed:pw"
    assert db.commits == 1


async def test_revoked_demo_consent_is_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    _demo_settings(monkeypatch)
    existing = _existing(phi_consent_granted=False)
    db = _DB(existing=existing)
    await demo_seed.seed_demo_user_if_needed(db)  # type: ignore[arg-type]
    assert existing.phi_consent_granted is True
    # Consent alone does not sign anyone out.
    assert existing.session_token_version == 3
    assert db.commits == 1


async def test_admin_and_password_and_consent_drift_heal_in_one_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _demo_settings(monkeypatch)
    existing = _existing(
        is_instance_admin=True, password_hash="hashed:x", phi_consent_granted=False,
    )
    db = _DB(existing=existing)
    await demo_seed.seed_demo_user_if_needed(db)  # type: ignore[arg-type]
    assert (existing.is_instance_admin, existing.phi_consent_granted) == (False, True)
    assert existing.password_hash == "hashed:pw"
    assert db.commits == 1


# ---------------------------------------------------------------------------
# Sensemaking topic scope


def test_sensemaking_topic_lookup_is_record_scoped():
    rid = uuid.uuid4()
    stmt = sensemaking.topics_for_record_stmt(rid)
    sql = str(stmt.compile(compile_kwargs={"literal_binds": False}))
    assert "topics.person_record_id" in sql
    assert stmt.compile().params[next(iter(stmt.compile().params))] == rid
