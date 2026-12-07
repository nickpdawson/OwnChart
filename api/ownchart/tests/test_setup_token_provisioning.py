"""Setup-token provisioning edge cases (ownchart#106).

Covers what test_setup_token_bootstrap.py does not:

  1. A data dir the api cannot write: startup logs an operator error and
     never prints a generated token that the register route would refuse.
  2. ``OWNCHART_SETUP_TOKEN=""`` (what compose passes when ``.env`` omits
     it) counts as unset: a token is generated into the file, and "" is
     never a valid token.
  3. A pinned token wins over the file and survives a file rewrite.
  4. infra/docker-compose.yml forwards the variable to api only; the demo
     stack does not forward it.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from ownchart.core import setup_token as st

REPO_ROOT = Path(__file__).resolve().parents[3]
INFRA = REPO_ROOT / "infra"


class _RecordingLog:
    """Stands in for the module's structlog logger and keeps every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(self, level: str, event: str, kw: dict[str, Any]) -> None:
        self.calls.append((level, event, kw))

    def info(self, event: str, **kw: Any) -> None:
        self._record("info", event, kw)

    def warning(self, event: str, **kw: Any) -> None:
        self._record("warning", event, kw)

    def error(self, event: str, **kw: Any) -> None:
        self._record("error", event, kw)

    def events(self) -> list[str]:
        return [event for _level, event, _kw in self.calls]

    def fields(self, event: str) -> list[dict[str, Any]]:
        return [kw for _level, ev, kw in self.calls if ev == event]


def _use_data_dir(monkeypatch: pytest.MonkeyPatch, path: Path) -> _RecordingLog:
    monkeypatch.setattr(st, "get_settings", lambda: SimpleNamespace(data_dir=path))
    rec = _RecordingLog()
    monkeypatch.setattr(st, "log", rec)
    return rec


def _fail_token_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make opening the token file fail the way a root-owned data/ does."""
    real_open = os.open

    def _open(path: Any, flags: int, mode: int = 0o777, **kw: Any) -> int:
        if str(path).endswith("setup_token"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, mode, **kw)

    monkeypatch.setattr(os, "open", _open)


# ---------------------------------------------------------------------------
# 1. Unwritable data dir


def test_unwritable_data_dir_logs_error_and_never_the_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv(st._ENV_PIN, raising=False)
    rec = _use_data_dir(monkeypatch, tmp_path)
    minted: list[str] = []
    real_generate = st.generate_setup_token

    def _generate() -> str:
        minted.append(real_generate())
        return minted[-1]

    monkeypatch.setattr(st, "generate_setup_token", _generate)
    _fail_token_write(monkeypatch)

    st.provision_setup_token_if_needed(has_users=False)

    assert len(minted) == 1
    # The generated token appears nowhere in any log call.
    assert minted[0] not in repr(rec.calls)
    assert "setup_token_provisioned" not in rec.events()

    failed = rec.fields("setup_token_file_write_failed")
    assert len(failed) == 1
    assert failed[0]["error_type"] == "PermissionError"
    assert failed[0]["path"] == str(tmp_path / "setup_token")

    assert ("error", "setup_token_unavailable") in [
        (level, event) for level, event, _kw in rec.calls
    ]
    (unavailable,) = rec.fields("setup_token_unavailable")
    assert unavailable["data_dir"] == str(tmp_path)
    assert unavailable["stale_token_file_present"] is False
    assert "chown 1000:1000" in unavailable["hint"]
    assert "restart" in unavailable["hint"]
    assert "setup_token" not in unavailable

    assert st.active_setup_token() is None
    assert st.verify_setup_token(minted[0]) is False


def test_unwritable_token_file_drops_the_previous_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A leftover token file we can't overwrite must not keep an older
    token valid after a restart that failed to write a new one."""
    monkeypatch.delenv(st._ENV_PIN, raising=False)
    _use_data_dir(monkeypatch, tmp_path)
    (tmp_path / "setup_token").write_text("OLD_TOKEN")
    _fail_token_write(monkeypatch)

    st.provision_setup_token_if_needed(has_users=False)

    assert not (tmp_path / "setup_token").exists()
    assert st.verify_setup_token("OLD_TOKEN") is False


def test_real_read_only_data_dir_logs_no_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Same as above with real filesystem permissions instead of a patch."""
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    monkeypatch.delenv(st._ENV_PIN, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    rec = _use_data_dir(monkeypatch, data)
    data.chmod(0o500)
    try:
        st.provision_setup_token_if_needed(has_users=False)
    finally:
        data.chmod(0o700)

    assert "setup_token_provisioned" not in rec.events()
    assert "setup_token_unavailable" in rec.events()
    assert not (data / "setup_token").exists()
    assert st.active_setup_token() is None


def test_pinned_token_is_logged_when_the_file_write_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """With a pin the env is the source of truth, so the token works with
    no file and the provisioned line stays useful."""
    monkeypatch.setenv(st._ENV_PIN, "PINNED_TOKEN")
    rec = _use_data_dir(monkeypatch, tmp_path)
    _fail_token_write(monkeypatch)

    st.provision_setup_token_if_needed(has_users=False)

    assert "setup_token_unavailable" not in rec.events()
    (provisioned,) = rec.fields("setup_token_provisioned")
    assert provisioned["source"] == "env_pin"
    assert provisioned["file_written"] is False
    assert st.verify_setup_token("PINNED_TOKEN") is True


def test_generated_token_is_logged_once_and_matches_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv(st._ENV_PIN, raising=False)
    rec = _use_data_dir(monkeypatch, tmp_path)

    st.provision_setup_token_if_needed(has_users=False)

    (provisioned,) = rec.fields("setup_token_provisioned")
    assert provisioned["source"] == "generated"
    assert provisioned["file_written"] is True
    assert provisioned["setup_token"] == (tmp_path / "setup_token").read_text()
    assert "setup_token_unavailable" not in rec.events()


def test_read_only_token_file_in_read_only_dir_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """If the old file can be neither rewritten nor removed it stays the
    active token; the log has to say that, not "no token is active"."""
    if os.geteuid() == 0:
        pytest.skip("root ignores file permissions")
    monkeypatch.delenv(st._ENV_PIN, raising=False)
    data = tmp_path / "data"
    data.mkdir()
    (data / "setup_token").write_text("OLD_TOKEN")
    (data / "setup_token").chmod(0o400)
    rec = _use_data_dir(monkeypatch, data)
    data.chmod(0o500)
    try:
        st.provision_setup_token_if_needed(has_users=False)
    finally:
        data.chmod(0o700)

    (unavailable,) = rec.fields("setup_token_unavailable")
    assert unavailable["stale_token_file_present"] is True
    assert "still the active token" in unavailable["hint"]
    assert "OLD_TOKEN" not in repr(rec.calls)
    assert st.active_setup_token() == "OLD_TOKEN"


def test_non_ascii_token_is_refused_not_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv(st._ENV_PIN, raising=False)
    _use_data_dir(monkeypatch, tmp_path)
    (tmp_path / "setup_token").write_text("CORRECT")
    assert st.verify_setup_token("CÖRRECT") is False
    assert st.verify_setup_token("CORRECT\u200b") is False
    assert st.verify_setup_token("CORRECT") is True


def test_non_ascii_pin_still_verifies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(st._ENV_PIN, "tökén")
    _use_data_dir(monkeypatch, tmp_path)
    assert st.verify_setup_token("tökén") is True
    assert st.verify_setup_token("token") is False


# ---------------------------------------------------------------------------
# 2. Empty env pin


@pytest.mark.parametrize("blank", ["", " ", "\n", "\t \n"])
def test_empty_env_pin_counts_as_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, blank: str,
) -> None:
    monkeypatch.setenv(st._ENV_PIN, blank)
    rec = _use_data_dir(monkeypatch, tmp_path)

    assert st._env_pin() is None
    assert st.active_setup_token() is None
    assert st.verify_setup_token(blank) is False
    assert st.verify_setup_token("") is False

    st.provision_setup_token_if_needed(has_users=False)

    on_disk = (tmp_path / "setup_token").read_text()
    assert len(on_disk) >= 32
    assert ((tmp_path / "setup_token").stat().st_mode & 0o777) == 0o600
    (provisioned,) = rec.fields("setup_token_provisioned")
    assert provisioned["source"] == "generated"
    assert st.active_setup_token() == on_disk
    assert st.verify_setup_token(on_disk) is True
    assert st.verify_setup_token(blank) is False
    assert st.verify_setup_token("") is False


def test_empty_env_pin_with_empty_file_accepts_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(st._ENV_PIN, "")
    _use_data_dir(monkeypatch, tmp_path)
    (tmp_path / "setup_token").write_text("  \n")

    assert st.active_setup_token() is None
    assert st.verify_setup_token("") is False
    assert st.verify_setup_token("  \n") is False


# ---------------------------------------------------------------------------
# 3. Pinned token


def test_pinned_token_wins_over_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(st._ENV_PIN, "  valid-pinned-token\n")
    _use_data_dir(monkeypatch, tmp_path)
    token_file = tmp_path / "setup_token"
    token_file.write_text("OLD_FILE_TOKEN")

    st.provision_setup_token_if_needed(has_users=False)

    assert token_file.read_text() == "valid-pinned-token"
    assert (token_file.stat().st_mode & 0o777) == 0o600
    # Editing the file afterwards does not change the accepted token.
    token_file.write_text("EDITED")
    assert st.active_setup_token() == "valid-pinned-token"
    assert st.verify_setup_token("valid-pinned-token") is True
    assert st.verify_setup_token("EDITED") is False
    assert st.verify_setup_token("OLD_FILE_TOKEN") is False


# ---------------------------------------------------------------------------
# 4. Compose wiring


def _services(name: str) -> dict[str, Any]:
    path = INFRA / name
    if not path.is_file():
        pytest.skip("compose files are only present in a repo checkout")
    with path.open() as f:
        data: dict[str, Any] = yaml.safe_load(f)
    services: dict[str, Any] = data["services"]
    return services


def test_stock_compose_forwards_the_setup_token_to_api() -> None:
    services = _services("docker-compose.yml")
    assert services["api"]["environment"][st._ENV_PIN] == "${OWNCHART_SETUP_TOKEN:-}"
    # Only api provisions and checks the token.
    assert st._ENV_PIN not in services["worker"]["environment"]
    assert st._ENV_PIN not in services["web"]["environment"]


def test_demo_compose_does_not_forward_the_setup_token() -> None:
    services = _services("docker-compose.demo.yml")
    for svc in services.values():
        assert st._ENV_PIN not in (svc.get("environment") or {})
