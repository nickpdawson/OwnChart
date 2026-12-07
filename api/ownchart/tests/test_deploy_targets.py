"""Named deploy targets in infra/deploy.sh (ownchart#16).

personal and levi used to share OWNCHART_DEPLOY_HOST, so switching hosts
meant editing infra/deploy.env. Each target now has its own
OWNCHART_<NAME>_* block, chosen with --target <name> or
OWNCHART_DEFAULT_TARGET. A named target never falls back to the legacy
block or another target, and an ambiguous setup stops before any host is
touched. These tests run the real deploy.sh against the shims in
test_deploy_backup.py, with the blocks written to the fixture repo's
(gitignored) infra/deploy.env the way an operator would.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from ownchart.tests.test_deploy_backup import BASH, DB_PASSWORD, REPO_ROOT, git
from ownchart.tests.test_deploy_git_ref import RefDeploy

PERSONAL_SMTP = "smtpPERSONALsentinel0123"  # noqa: S105 - test sentinel
LEVI_SMTP = "smtpLEVIsentinel0123456"  # noqa: S105 - test sentinel
LEGACY_SMTP = "smtpLEGACYsentinel01234"  # noqa: S105 - test sentinel
PERSONAL_URL = "https://personal.example.test"
LEVI_URL = "https://levi.example.test"
LEGACY_URL = "https://legacy.example.test"

PERSONAL_SSH = "deployer-p@personal.invalid"
LEVI_SSH = "deployer-l@levi.invalid"
LEGACY_SSH = "deployer@legacy.invalid"

RECORD_KEYS = {"sha", "ref", "target", "deployed_at", "operator", "script", "images_built"}

HOST_ENV = (
    "POSTGRES_USER=ownchart\n"
    f"POSTGRES_PASSWORD={DB_PASSWORD}\n"
    "POSTGRES_DB=ownchart\n"
    "OWNCHART_TOKEN_DEK=dek\n"
    "OWNCHART_AUTO_EXPORT_TOKEN=aet\n"
    "ANTHROPIC_API_KEY=old\n"
)


class TargetDeploy(RefDeploy):
    """Two fake hosts plus the legacy one, each with its own deploy dir."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.existing_db()
        self.hosts: dict[str, Path] = {"legacy": self.remote}
        for name in ("personal", "levi"):
            root = tmp_path / f"{name}-host"
            (root / "infra").mkdir(parents=True)
            (root / "infra" / ".env").write_text(HOST_ENV)
            (root / "data" / "postgres").mkdir(parents=True)
            self.hosts[name] = root

    def block(self, name: str) -> dict[str, str]:
        stem = name.upper().replace("-", "_")
        short = name[0] if name in ("personal", "levi") else name
        return {
            f"OWNCHART_{stem}_USER": f"deployer-{short}",
            f"OWNCHART_{stem}_HOST": f"{name}.invalid",
            f"OWNCHART_{stem}_DIR": str(self.hosts[name]),
            f"OWNCHART_{stem}_PUBLIC_BASE_URL": {"personal": PERSONAL_URL, "levi": LEVI_URL}.get(
                name, f"https://{name}.example.test"
            ),
            f"OWNCHART_{stem}_SMTP_PASSWORD": {"personal": PERSONAL_SMTP, "levi": LEVI_SMTP}.get(
                name, f"smtp-{name}-sentinel"
            ),
        }

    def legacy(self) -> dict[str, str]:
        return {
            "OWNCHART_DEPLOY_USER": "deployer",
            "OWNCHART_DEPLOY_HOST": "legacy.invalid",
            "OWNCHART_DEPLOY_DIR": str(self.remote),
            "OWNCHART_PUBLIC_BASE_URL": LEGACY_URL,
            "OWNCHART_SMTP_PASSWORD": LEGACY_SMTP,
        }

    def write_env(self, values: dict[str, str]) -> None:
        lines = [f"{k}={v}" for k, v in values.items()]
        (self.repo / "infra" / "deploy.env").write_text("\n".join(lines) + "\n")

    def go(
        self, *args: str, bash: str | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        """Run deploy.sh with no OWNCHART_DEPLOY_* in the environment."""
        full_env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.repo),
            "TMPDIR": str(self.tmpdir),
            "SHIM_LOG_DIR": str(self.logs),
            "FAKE_REMOTE_DIR": str(self.remote),
            "FAKE_REPO": str(self.repo),
            **self.env_extra,
            **env,
        }
        shell = bash or BASH
        assert shell is not None
        return subprocess.run(  # noqa: S603 - fixed script path, shimmed PATH
            [shell, str(self.repo / "infra" / "deploy.sh"), *args],
            env=full_env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def ssh_targets(self) -> set[str]:
        out: set[str] = set()
        for line in self.log("ssh_argv.log").splitlines():
            out.update(w for w in line.split() if "@" in w and not w.startswith("-"))
        return out

    def rsync_dests(self) -> set[str]:
        return {line.split()[-1] for line in self.log("rsync_argv.log").splitlines()}

    def record_on(self, name: str) -> dict[str, object]:
        data: dict[str, object] = json.loads((self.hosts[name] / "DEPLOYED.json").read_text())
        return data

    def deployed_to(self, name: str) -> bool:
        return (self.hosts[name] / "DEPLOYED.json").exists() or (
            self.hosts[name] / "marker.txt"
        ).exists()

    def nothing_sent(self) -> bool:
        return not self.touched_host() and not any(self.deployed_to(n) for n in self.hosts)


@pytest.fixture
def td(tmp_path: Path) -> TargetDeploy:
    return TargetDeploy(tmp_path)


def both_and_legacy(td: TargetDeploy) -> dict[str, str]:
    return {**td.legacy(), **td.block("personal"), **td.block("levi")}


# --- --target picks one block and only that block ---------------------------------------


@pytest.mark.parametrize(("name", "other"), [("personal", "levi"), ("levi", "personal")])
def test_target_selects_its_own_host_dir_and_smtp(td: TargetDeploy, name: str, other: str) -> None:
    td.write_env(both_and_legacy(td))
    r = td.go("--target", name)
    assert r.returncode == 0, r.stderr

    want = PERSONAL_SSH if name == "personal" else LEVI_SSH
    assert td.ssh_targets() == {want}
    assert td.rsync_dests() == {f"{want}:{td.hosts[name]}/"}
    assert r.stdout.splitlines()[0] == (f"→ target {name} (--target): {want}:{td.hosts[name]}")

    rec = td.record_on(name)
    assert set(rec) == RECORD_KEYS
    assert rec["target"] == name
    assert rec["sha"] == td.head
    assert (td.hosts[name] / "marker.txt").exists()

    for untouched in (other, "legacy"):
        assert not td.deployed_to(untouched), untouched
    assert td.dumps() == []  # the legacy host's backups dir
    assert list((td.hosts[name] / "data" / "backups").glob("pre-deploy-*.dump"))

    env_here = (td.hosts[name] / "infra" / ".env").read_text()
    mine, theirs = (PERSONAL_SMTP, LEVI_SMTP) if name == "personal" else (LEVI_SMTP, PERSONAL_SMTP)
    assert f"OWNCHART_SMTP_PASSWORD={mine}" in env_here
    assert theirs not in env_here
    assert LEGACY_SMTP not in env_here
    assert (td.hosts[other] / "infra" / ".env").read_text() == HOST_ENV
    for secret in (PERSONAL_SMTP, LEVI_SMTP, LEGACY_SMTP):
        assert secret not in r.stdout + r.stderr + td.log("ssh_argv.log")


@pytest.mark.parametrize("form", ["space", "equals"])
def test_target_equals_form(td: TargetDeploy, form: str) -> None:
    td.write_env(both_and_legacy(td))
    args = ["--target", "levi"] if form == "space" else ["--target=levi"]
    r = td.go(*args)
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEVI_SSH}
    assert td.record_on("levi")["target"] == "levi"


@pytest.mark.parametrize(("name", "url"), [("personal", PERSONAL_URL), ("levi", LEVI_URL)])
def test_fresh_env_uses_the_targets_base_url_and_smtp(
    td: TargetDeploy, name: str, url: str
) -> None:
    td.write_env(both_and_legacy(td))
    (td.hosts[name] / "infra" / ".env").unlink()
    r = td.go("--target", name)
    assert r.returncode == 0, r.stderr
    env = (td.hosts[name] / "infra" / ".env").read_text()
    assert f"OWNCHART_PUBLIC_BASE_URL={url}\n" in env
    smtp = PERSONAL_SMTP if name == "personal" else LEVI_SMTP
    assert f"OWNCHART_SMTP_PASSWORD={smtp}\n" in env
    for foreign in {PERSONAL_URL, LEVI_URL, LEGACY_URL, PERSONAL_SMTP, LEVI_SMTP, LEGACY_SMTP} - {
        url,
        smtp,
    }:
        assert foreign not in env


def test_target_without_smtp_leaves_host_value_and_ignores_legacy(td: TargetDeploy) -> None:
    values = both_and_legacy(td)
    del values["OWNCHART_LEVI_SMTP_PASSWORD"]
    td.write_env(values)
    (td.hosts["levi"] / "infra" / ".env").write_text(HOST_ENV + "OWNCHART_SMTP_PASSWORD=onhost\n")
    r = td.go("--target", "levi")
    assert r.returncode == 0, r.stderr
    env = (td.hosts["levi"] / "infra" / ".env").read_text()
    assert "OWNCHART_SMTP_PASSWORD=onhost\n" in env
    assert LEGACY_SMTP not in env and PERSONAL_SMTP not in env


def test_fresh_env_without_target_url_does_not_borrow_legacy(td: TargetDeploy) -> None:
    values = both_and_legacy(td)
    del values["OWNCHART_LEVI_PUBLIC_BASE_URL"]
    del values["OWNCHART_LEVI_SMTP_PASSWORD"]
    td.write_env(values)
    (td.hosts["levi"] / "infra" / ".env").unlink()
    r = td.go("--target", "levi")
    assert r.returncode == 0, r.stderr
    env = (td.hosts["levi"] / "infra" / ".env").read_text()
    assert "OWNCHART_PUBLIC_BASE_URL=http://localhost:8080\n" in env
    assert "OWNCHART_SMTP_PASSWORD=\n" in env
    assert LEGACY_URL not in env and LEGACY_SMTP not in env and PERSONAL_URL not in env


def test_fresh_env_secrets_stay_out_of_argv_and_output(td: TargetDeploy) -> None:
    td.write_env(both_and_legacy(td))
    (td.hosts["levi"] / "infra" / ".env").unlink()
    r = td.go("--target", "levi")
    assert r.returncode == 0, r.stderr
    seen = r.stdout + r.stderr + td.log("ssh_argv.log") + td.log("rsync_argv.log")
    for secret in (PERSONAL_SMTP, LEVI_SMTP, LEGACY_SMTP):
        assert secret not in seen
    for line in (td.hosts["levi"] / "infra" / ".env").read_text().splitlines():
        if line.startswith(("POSTGRES_PASSWORD=", "SESSION_SECRET=", "OWNCHART_TOKEN_DEK=")):
            assert line.split("=", 1)[1] not in seen


def test_target_block_from_shell_env_works_too(td: TargetDeploy) -> None:
    r = td.go("--target", "levi", **td.block("levi"))
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEVI_SSH}


def test_deploy_env_file_beats_stale_shell_value(td: TargetDeploy) -> None:
    td.write_env(td.block("levi"))
    r = td.go("--target", "levi", OWNCHART_LEVI_HOST="stale.invalid")
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEVI_SSH}


def test_hyphenated_target_reads_underscored_block(td: TargetDeploy, tmp_path: Path) -> None:
    root = tmp_path / "levi-beta-host"
    (root / "infra").mkdir(parents=True)
    (root / "infra" / ".env").write_text(HOST_ENV)
    (root / "data" / "postgres").mkdir(parents=True)
    td.hosts["levi-beta"] = root
    td.write_env({**both_and_legacy(td), **td.block("levi-beta")})
    r = td.go("--target", "levi-beta")
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {"deployer-levi-beta@levi-beta.invalid"}
    # One spelling per block: recorded the same way as the automatic path.
    assert td.record_on("levi-beta")["target"] == "levi_beta"
    assert "→ target levi_beta (--target)" in r.stdout


def test_hyphenated_block_found_automatically_records_same_name(
    td: TargetDeploy, tmp_path: Path
) -> None:
    root = tmp_path / "levi-beta-host"
    (root / "infra").mkdir(parents=True)
    (root / "infra" / ".env").write_text(HOST_ENV)
    (root / "data" / "postgres").mkdir(parents=True)
    td.hosts["levi-beta"] = root
    td.write_env(td.block("levi-beta"))
    r = td.go()
    assert r.returncode == 0, r.stderr
    assert td.record_on("levi-beta")["target"] == "levi_beta"


def test_target_dir_defaults_to_home(td: TargetDeploy) -> None:
    values = td.block("levi")
    del values["OWNCHART_LEVI_DIR"]
    td.write_env(values)
    r = td.go("--target", "levi", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "→ target levi (--target): deployer-l@levi.invalid:/home/deployer-l/ownchart" in (
        r.stdout
    )
    assert td.rsync_dests() == {f"{LEVI_SSH}:/home/deployer-l/ownchart/"}


# --- fail closed: never fall back --------------------------------------------------------


@pytest.mark.parametrize("missing", ["USER", "HOST"])
def test_missing_target_var_fails_closed_without_fallback(td: TargetDeploy, missing: str) -> None:
    values = both_and_legacy(td)
    del values[f"OWNCHART_LEVI_{missing}"]
    td.write_env(values)
    r = td.go("--target", "levi")
    assert r.returncode == 1
    assert f"OWNCHART_LEVI_{missing}" in r.stderr
    assert "not configured" in r.stderr
    assert td.nothing_sent()
    assert td.staging_leftovers() == []


@pytest.mark.parametrize("missing", ["USER", "HOST"])
def test_empty_target_var_fails_closed(td: TargetDeploy, missing: str) -> None:
    td.write_env({**both_and_legacy(td), f"OWNCHART_LEVI_{missing}": ""})
    r = td.go("--target", "levi")
    assert r.returncode == 1
    assert td.nothing_sent()


def test_unknown_target_fails_closed(td: TargetDeploy) -> None:
    td.write_env(both_and_legacy(td))
    r = td.go("--target", "ruka")
    assert r.returncode == 1
    assert "OWNCHART_RUKA_USER" in r.stderr and "OWNCHART_RUKA_HOST" in r.stderr
    assert td.nothing_sent()


def test_default_target_missing_block_fails_closed(td: TargetDeploy) -> None:
    td.write_env({**td.legacy(), **td.block("personal"), "OWNCHART_DEFAULT_TARGET": "levi"})
    r = td.go()
    assert r.returncode == 1
    assert "OWNCHART_LEVI_HOST" in r.stderr
    assert td.nothing_sent()


@pytest.mark.parametrize(
    "values",
    [
        pytest.param(("personal", "levi"), id="two-named"),
        pytest.param(("personal", "levi", "legacy"), id="two-named-plus-legacy"),
        pytest.param(("levi", "legacy"), id="one-named-plus-legacy"),
    ],
)
def test_ambiguous_without_target_fails_closed(td: TargetDeploy, values: tuple[str, ...]) -> None:
    env: dict[str, str] = {}
    for v in values:
        env.update(td.legacy() if v == "legacy" else td.block(v))
    td.write_env(env)
    r = td.go()
    assert r.returncode == 2
    assert "--target" in r.stderr and "OWNCHART_DEFAULT_TARGET" in r.stderr
    assert td.nothing_sent()


@pytest.mark.parametrize(
    "partial",
    [
        pytest.param({"OWNCHART_LEVI_USER": "deployer-l"}, id="user-only"),
        pytest.param(
            {"OWNCHART_LEVI_USER": "deployer-l", "OWNCHART_LEVI_HOSTNAME": "x"}, id="typo"
        ),
        pytest.param({"OWNCHART_LEVI_DIR": "/opt/ownchart"}, id="dir-only"),
        pytest.param({"OWNCHART_LEVI_SMTP_PASSWORD": "x"}, id="smtp-only"),
    ],
)
@pytest.mark.parametrize("other", ["legacy", "personal"])
def test_half_written_block_makes_plain_deploy_ambiguous(
    td: TargetDeploy, partial: dict[str, str], other: str
) -> None:
    # A second host half-added must not leave the deploy quietly on the first.
    base = td.legacy() if other == "legacy" else td.block("personal")
    td.write_env({**base, **partial})
    r = td.go()
    assert r.returncode == 2
    assert "levi" in r.stderr
    assert td.nothing_sent()


@pytest.mark.parametrize(
    "leftover",
    [
        pytest.param({"OWNCHART_DEPLOY_USER": "deployer"}, id="user-only"),
        pytest.param({"OWNCHART_DEPLOY_DIR": "/opt/ownchart"}, id="dir-only"),
        pytest.param(
            {"OWNCHART_DEPLOY_DIR": "/opt/ownchart", "OWNCHART_SMTP_PASSWORD": "x"},
            id="dir-and-smtp",
        ),
    ],
)
def test_half_written_legacy_plus_one_named_is_ambiguous(
    td: TargetDeploy, leftover: dict[str, str]
) -> None:
    # A legacy block with HOST commented out must not hand a plain deploy to levi.
    td.write_env({**leftover, **td.block("levi")})
    r = td.go()
    assert r.returncode == 2
    assert "legacy" in r.stderr
    assert td.nothing_sent()


@pytest.mark.parametrize(
    "app_setting",
    [
        {"OWNCHART_PUBLIC_BASE_URL": LEGACY_URL},
        {"OWNCHART_SMTP_PASSWORD": LEGACY_SMTP},
        {"OWNCHART_DATA_DIR": "/data"},
    ],
)
def test_app_settings_do_not_count_as_targets(
    td: TargetDeploy, app_setting: dict[str, str]
) -> None:
    td.write_env(td.block("levi"))
    r = td.go(**app_setting)
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEVI_SSH}
    env = (td.hosts["levi"] / "infra" / ".env").read_text()
    assert LEGACY_SMTP not in env


def test_exported_data_dir_keeps_legacy_only_deploy_working(td: TargetDeploy) -> None:
    td.write_env(td.legacy())
    r = td.go(OWNCHART_DATA_DIR="/data")
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEGACY_SSH}


def test_half_written_only_block_fails_closed(td: TargetDeploy) -> None:
    td.write_env({"OWNCHART_LEVI_USER": "deployer-l"})
    r = td.go()
    assert r.returncode == 1
    assert "OWNCHART_LEVI_HOST" in r.stderr
    assert td.nothing_sent()


def test_ambiguity_message_mentions_removing_blocks(td: TargetDeploy) -> None:
    td.write_env({**td.legacy(), **td.block("levi")})
    r = td.go()
    assert r.returncode == 2
    assert "remove the blocks" in r.stderr


@pytest.mark.parametrize("flag", ["--logs", "--down", "--dry-run"])
def test_ambiguous_fails_for_every_mode(td: TargetDeploy, flag: str) -> None:
    td.write_env({**td.block("personal"), **td.block("levi")})
    r = td.go(flag)
    assert r.returncode == 2
    assert td.nothing_sent()


# --- resolution without --target ---------------------------------------------------------


def test_default_target_is_used(td: TargetDeploy) -> None:
    td.write_env({**both_and_legacy(td), "OWNCHART_DEFAULT_TARGET": "personal"})
    r = td.go()
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[0].startswith("→ target personal (OWNCHART_DEFAULT_TARGET): ")
    assert td.ssh_targets() == {PERSONAL_SSH}
    assert td.record_on("personal")["target"] == "personal"
    assert not td.deployed_to("levi") and not td.deployed_to("legacy")


def test_file_default_beats_exported_default(td: TargetDeploy) -> None:
    td.write_env({**both_and_legacy(td), "OWNCHART_DEFAULT_TARGET": "personal"})
    r = td.go(OWNCHART_DEFAULT_TARGET="levi")
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {PERSONAL_SSH}
    assert not td.deployed_to("levi")


def test_explicit_target_beats_default(td: TargetDeploy) -> None:
    td.write_env({**both_and_legacy(td), "OWNCHART_DEFAULT_TARGET": "personal"})
    r = td.go("--target", "levi")
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEVI_SSH}
    assert not td.deployed_to("personal")


def test_only_named_target_is_used(td: TargetDeploy) -> None:
    td.write_env(td.block("levi"))
    r = td.go()
    assert r.returncode == 0, r.stderr
    assert "(only configured target)" in r.stdout.splitlines()[0]
    assert td.record_on("levi")["target"] == "levi"


def test_legacy_only_still_works_and_records_legacy(td: TargetDeploy) -> None:
    td.write_env(td.legacy())
    r = td.go()
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[0] == (
        f"→ target legacy (OWNCHART_DEPLOY_*): {LEGACY_SSH}:{td.remote}"
    )
    assert td.ssh_targets() == {LEGACY_SSH}
    rec = td.record_on("legacy")
    assert set(rec) == RECORD_KEYS
    assert rec["target"] == "legacy"
    assert f"OWNCHART_SMTP_PASSWORD={LEGACY_SMTP}" in (td.remote / "infra" / ".env").read_text()


def test_demo_block_is_not_a_deploy_target(td: TargetDeploy) -> None:
    # OWNCHART_DEMO_* belongs to deploy-demo.sh; it must not count as a
    # named target and make the legacy setup ambiguous.
    td.write_env(
        {
            **td.legacy(),
            "OWNCHART_DEMO_USER": "demo",
            "OWNCHART_DEMO_HOST": "demo.invalid",
            "OWNCHART_DEMO_DIR": "/opt/ownchart-demo",
        }
    )
    r = td.go()
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEGACY_SSH}


def test_nothing_configured_fails(td: TargetDeploy) -> None:
    r = td.go()
    assert r.returncode == 1
    assert "OWNCHART_DEPLOY_HOST" in r.stderr
    assert td.nothing_sent()


# --- unsafe names and values --------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Levi",
        "LEVI",
        "1levi",
        "-levi",
        "_levi",
        "levi;id",
        "levi host",
        "$(touch pwned)",
        "`touch pwned`",
        "../levi",
        "levi/x",
        'levi"x',
        "levi\nx",
        "levi.beta",
        "deploy",
        "demo",
        "default",
        "legacy",
        "smtp",
        "public",
        "data",
    ],
)
def test_unsafe_or_reserved_target_name_rejected(td: TargetDeploy, name: str) -> None:
    td.write_env(both_and_legacy(td))
    r = td.go("--target", name)
    assert r.returncode == 2
    assert "target name" in r.stderr or "reserved" in r.stderr
    assert td.nothing_sent()
    assert not (td.repo / "pwned").exists()
    assert not (td.repo / "infra" / "pwned").exists()


@pytest.mark.parametrize("name", ["Levi", "levi;id", "demo", "$(id)"])
def test_unsafe_default_target_rejected(td: TargetDeploy, name: str) -> None:
    td.write_env(both_and_legacy(td))
    r = td.go(OWNCHART_DEFAULT_TARGET=name)
    assert r.returncode == 2
    assert "OWNCHART_DEFAULT_TARGET" in r.stderr
    assert td.nothing_sent()


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("USER", "-oProxyCommand=touch_pwned"),
        ("USER", "a@b"),
        ("USER", "a b"),
        ("HOST", "-oProxyCommand=touch_pwned"),
        ("HOST", "levi.invalid otherhost"),
        ("HOST", "levi.invalid:/tmp"),
        ("HOST", "user@levi.invalid"),
    ],
)
def test_unsafe_user_or_host_value_rejected(td: TargetDeploy, var: str, value: str) -> None:
    values = td.block("levi")
    del values[f"OWNCHART_LEVI_{var}"]
    td.write_env(values)
    r = td.go("--target", "levi", **{f"OWNCHART_LEVI_{var}": value})
    assert r.returncode == 1
    assert td.nothing_sent()


def test_relative_target_dir_rejected_naming_its_var(td: TargetDeploy) -> None:
    td.write_env({**td.block("levi"), "OWNCHART_LEVI_DIR": "relative/dir"})
    r = td.go("--target", "levi")
    assert r.returncode == 1
    assert "OWNCHART_LEVI_DIR" in r.stderr
    assert td.nothing_sent()


@pytest.mark.parametrize(
    "args",
    [
        ["--target"],
        ["--target", "levi", "--target", "personal"],
        ["--target=levi", "--target", "levi"],
    ],
)
def test_bad_target_arguments(td: TargetDeploy, args: list[str]) -> None:
    td.write_env(both_and_legacy(td))
    r = td.go(*args)
    assert r.returncode == 2
    assert td.nothing_sent()


# --- --target with the other modes ----------------------------------------------------------


@pytest.mark.parametrize("flag", ["--logs", "--down"])
@pytest.mark.parametrize("order", ["before", "after"])
def test_logs_and_down_go_to_the_target(td: TargetDeploy, flag: str, order: str) -> None:
    td.write_env(both_and_legacy(td))
    args = [flag, "--target", "levi"] if order == "after" else ["--target", "levi", flag]
    r = td.go(*args)
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEVI_SSH}
    assert td.events() == [f"COMPOSE_{flag.lstrip('-')}"]
    assert f"cd {td.hosts['levi']}" in td.log("ssh_argv.log")
    assert str(td.hosts["personal"]) not in td.log("ssh_argv.log")
    assert "→ target levi (--target)" in r.stdout


@pytest.mark.parametrize("flag", ["--logs", "--down"])
def test_logs_and_down_still_refuse_deploy_options(td: TargetDeploy, flag: str) -> None:
    td.write_env(both_and_legacy(td))
    r = td.go(flag, "--target", "levi", "--ref", "HEAD")
    assert r.returncode == 2
    assert td.nothing_sent()


def test_dry_run_with_target(td: TargetDeploy) -> None:
    td.write_env(both_and_legacy(td))
    r = td.go("--dry-run", "--target", "personal")
    assert r.returncode == 0, r.stderr
    assert td.rsync_dests() == {f"{PERSONAL_SSH}:{td.hosts['personal']}/"}
    assert td.ssh_targets() == {PERSONAL_SSH}
    assert td.events() == []
    assert not any(td.deployed_to(n) for n in td.hosts)


def test_ref_and_no_build_with_target(td: TargetDeploy) -> None:
    old = td.head
    git(td.repo, "tag", "-a", "v-old", "-m", "old")
    (td.repo / "marker.txt").write_text("newer\n")
    td.commit("newer")
    td.write_env(both_and_legacy(td))
    r = td.go("--target", "levi", "--ref", "v-old", "--no-build")
    assert r.returncode == 0, r.stderr
    rec = td.record_on("levi")
    assert rec == {**rec, "sha": old, "ref": "v-old", "target": "levi", "images_built": False}
    assert (td.hosts["levi"] / "marker.txt").read_text() == "head\n"
    history = (td.hosts["levi"] / "DEPLOY_HISTORY.jsonl").read_text().splitlines()
    assert [json.loads(h)["target"] for h in history] == ["levi"]
    assert not td.deployed_to("personal")


def test_target_is_printed_before_anything_runs(td: TargetDeploy) -> None:
    td.write_env(both_and_legacy(td))
    r = td.go("--target", "levi")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0].startswith("→ target levi ")
    assert lines[1].startswith("→ deploying HEAD at ")


# --- macOS bash 3.2 ------------------------------------------------------------------------


SYSTEM_BASH = "/bin/bash" if Path("/bin/bash").exists() else None


@pytest.mark.skipif(SYSTEM_BASH is None, reason="no /bin/bash")
def test_targets_work_under_system_bash(td: TargetDeploy) -> None:
    # Pins /bin/bash: 3.2 on macOS (no ${x^^}, no associative arrays) even
    # when a newer bash is first on PATH. On Linux it is just the system bash.
    td.write_env({**both_and_legacy(td), **td.block("personal")})
    assert SYSTEM_BASH is not None
    amb = td.go(bash=SYSTEM_BASH)
    assert amb.returncode == 2, amb.stderr
    assert td.nothing_sent()
    r = td.go("--target", "levi", bash=SYSTEM_BASH)
    assert r.returncode == 0, r.stderr
    assert td.ssh_targets() == {LEVI_SSH}
    assert td.record_on("levi")["target"] == "levi"
    bad = td.go("--target", "Levi", bash=SYSTEM_BASH)
    assert bad.returncode == 2


def test_example_env_declares_both_blocks() -> None:
    example = (REPO_ROOT / "infra" / "deploy.env.example").read_text()
    for name in ("PERSONAL", "LEVI"):
        for suffix in ("USER", "HOST", "DIR", "PUBLIC_BASE_URL", "SMTP_PASSWORD"):
            assert f"OWNCHART_{name}_{suffix}" in example
    assert "OWNCHART_DEFAULT_TARGET" in example
    # Placeholder hosts only; no real secrets in the tracked example.
    for line in example.splitlines():
        if line.startswith(("OWNCHART_", "# OWNCHART_")) and "SMTP_PASSWORD=" in line:
            assert line.rstrip().endswith("SMTP_PASSWORD=")
