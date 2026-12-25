"""Exercise the repository ignore rules without user/global Git configuration."""

# Git commands below use fixed arguments and synthetic fixtures, without a shell.
# ruff: noqa: S603, S607

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
IGNORED = [
    ".wrangler/state",
    "screenshots/audit-20261110/demo.png",
    "audit_codex_20261110.md",
    "sol_20260720_review.md",
    "sol_20260720_selfhosted_hosted_review.md",
    ".syncthing.audit_review.md.tmp",
    "Working Docs/foo.md",
    "infra/.env",
    "infra/deploy.env",
    "private/foo",
    "OwnChartiOS/OwnChart/foo.swift",
]
PUBLIC = [
    "README.md",
    "SECURITY.md",
    "PRIVACY.md",
    "PHILOSOPHY.md",
    "DEVOPS.md",
    "user-docs/INSTALL.md",
    "infra/demo_data/sample_patient.json",
    "site/screenshots/demo.png",
    "user-docs/audit_example.md",
    "user-docs/sol_example.md",
    "site/.wrangler/example.json",
    "site/.syncthing.example.tmp",
    "audit_example.json",
    "sol_example.py",
]


@pytest.fixture
def ignore_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A fresh index catches over-ignoring even when a public path is tracked
    # in the real checkout. No PHI fixtures are read or copied.
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
    return tmp_path


@pytest.mark.parametrize("path", IGNORED)
def test_private_artifacts_are_ignored(ignore_repo: Path, path: str) -> None:
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", "--", path], cwd=ignore_repo
    )
    assert result.returncode == 0, path


@pytest.mark.parametrize("path", PUBLIC)
def test_public_paths_are_not_ignored(ignore_repo: Path, path: str) -> None:
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", "--", path], cwd=ignore_repo
    )
    assert result.returncode == 1, path


def test_add_all_stages_only_public_fixtures(ignore_repo: Path) -> None:
    for path in IGNORED + PUBLIC:
        target = ignore_repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("synthetic regression fixture\n")
    subprocess.run(["git", "add", "-A"], cwd=ignore_repo, check=True)
    staged = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ignore_repo, check=True,
        capture_output=True, text=True,
    ).stdout.rstrip("\0").split("\0")
    assert set(staged) == {".gitignore", *PUBLIC}
