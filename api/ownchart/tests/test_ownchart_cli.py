"""The ``ownchart`` operator CLI (ownchart#42) and the VERSION constant.

Docker is never called: a fake runner stands in for ``docker compose`` and
records every argv, so the tests pin command order, fail-closed behaviour,
file modes and the no-secrets-in-output/argv rules.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import stat
import tarfile
import tomllib
import urllib.request
from collections.abc import Sequence
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, BinaryIO

import pytest

import ownchart
from ownchart.cli import app as cli_app
from ownchart.cli import compose as cc
from ownchart.cli.compose import CmdResult
from ownchart.version import VERSION

API_ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = API_ROOT / "ownchart" / "cli"

ENV_VALUE_PG = "pg-SUPERSECRET-password-123"
ENV_VALUE_SESSION = "session-SECRET-abcdef0123456789"
ENV_VALUE_DEK = "dek-SECRET-0123456789abcdef"
ENV_VALUES = (ENV_VALUE_PG, ENV_VALUE_SESSION, ENV_VALUE_DEK)

REV = "a1b2c3d4e5f6"
DUMP_BYTES = b"PGDMP" + b"\x01\x0e" + b"fake custom archive body " * 40

READY_OK = (
    200,
    b'{"status":"ok","components":{"db":"ok","migrations":"ok","storage":"ok",'
    b'"redis":"ok","worker":"ok"}}',
)
READY_DEGRADED = (
    503,
    b'{"status":"degraded","components":{"db":"ok","migrations":"degraded","storage":"ok"}}',
)

PS_HEALTHY = "\n".join(
    json.dumps({"Service": s, "State": "running", "Health": h})
    for s, h in [
        ("postgres", "healthy"),
        ("redis", "healthy"),
        ("api", "healthy"),
        ("worker", ""),
        ("web", "healthy"),
    ]
)


# ---------------------------------------------------------------------------
# Fakes


class FakeDocker:
    """Scripted ``docker`` / ``docker compose``. ``fail`` holds op names that
    exit 1 with a stderr line quoting a secret (to prove redaction)."""

    def __init__(
        self,
        *,
        fail: Sequence[str] = (),
        db_rev: str | None = REV,
        head: str = REV,
        postgres_running: bool = True,
        dump_bytes: bytes = DUMP_BYTES,
        ps_json: str = PS_HEALTHY,
        restored_rev: str | None = None,
    ) -> None:
        self.fail = set(fail)
        self.db_rev = db_rev
        self.head = head
        self.postgres_running = postgres_running
        self.dump_bytes = dump_bytes
        self.ps_json = ps_json
        self.restored_rev = restored_rev
        self.ops: list[str] = []
        self.argvs: list[list[str]] = []
        self.timeouts: dict[str, float | None] = {}
        self.restored_input = b""

    def __call__(
        self,
        argv: Sequence[str],
        *,
        stdin: BinaryIO | bytes | None = None,
        stdout: BinaryIO | None = None,
        timeout: float | None = None,
    ) -> CmdResult:
        argv = list(argv)
        self.argvs.append(argv)
        op = self._classify(argv)
        self.ops.append(op)
        self.timeouts[op] = timeout
        if op in self.fail:
            return CmdResult(1, b"", f"error: auth failed for {ENV_VALUE_PG}\n".encode())
        return self._respond(op, stdin, stdout)

    def _classify(self, argv: list[str]) -> str:
        if argv[:2] == ["docker", "version"]:
            return "docker-version"
        if argv[:3] == ["docker", "compose", "version"]:
            return "compose-version"
        assert argv[:3] == ["docker", "compose", "-f"], argv
        assert argv[4] == "--env-file", argv
        rest = argv[6:]
        if rest == ["config", "--quiet"]:
            return "config"
        if rest[:4] == ["ps", "-q", "--status", "running"]:
            return f"ps-running:{rest[4]}"
        if rest == ["ps", "-a", "--format", "json"]:
            return "ps-json"
        if rest[0] == "up":
            if rest[-1] == "postgres":
                return "up-postgres"
            if rest[-2:] == ["api", "worker"]:
                return "up-api-worker"
            return "up-all"
        if rest == ["stop", "api", "worker"]:
            return "stop"
        if rest[:5] == ["exec", "-T", "postgres", "sh", "-c"]:
            return {
                cc.PG_ISREADY: "pg_isready",
                cc.PG_DUMP: "pg_dump",
                cc.PSQL: "psql",
                cc.PG_RECREATE_DB: "recreate-db",
                cc.PG_RESTORE: "pg_restore",
            }[rest[5]]
        if rest == ["exec", "-T", "postgres", "pg_restore", "--list"]:
            return "restore-list"
        if rest == ["exec", "-T", "postgres", "pg_restore", "--file=/dev/null"]:
            return "restore-read"
        if rest == ["exec", "-T", "api", "alembic", "heads"]:
            return "alembic-heads"
        if rest == ["run", "--rm", "-T", "--no-deps", "migrate"]:
            return "migrate"
        if rest[0] in ("pull", "build"):
            return rest[0]
        raise AssertionError(f"unexpected docker call {argv}")

    def _respond(
        self, op: str, stdin: BinaryIO | bytes | None, stdout: BinaryIO | None
    ) -> CmdResult:
        data = stdin if isinstance(stdin, bytes) else (stdin.read() if stdin else b"")
        if op == "docker-version":
            return CmdResult(0, b"28.4.0\n")
        if op == "compose-version":
            return CmdResult(0, b"2.39.1\n")
        if op.startswith("ps-running:"):
            running = op.endswith("postgres") and self.postgres_running
            return CmdResult(0, b"abc123\n" if running else b"")
        if op == "up-postgres":
            self.postgres_running = True
        if op == "ps-json":
            return CmdResult(0, self.ps_json.encode())
        if op == "pg_dump":
            assert stdout is not None
            stdout.write(self.dump_bytes)
            return CmdResult(0)
        if op == "psql":
            if b"to_regclass" in data:
                return CmdResult(0, b"t\n" if self.db_rev is not None else b"f\n")
            return CmdResult(0, f"{self.db_rev}\n".encode())
        if op == "restore-list":
            if not data.startswith(b"PGDMP"):
                return CmdResult(1, b"", b"pg_restore: error: input file is not a valid archive\n")
            return CmdResult(0, b";\n; Archive created\n;\n3; 2615 2200 SCHEMA - public\n")
        if op == "pg_restore":
            self.restored_input = data
            if self.restored_rev is not None:
                self.db_rev = self.restored_rev
        if op == "alembic-heads":
            return CmdResult(0, f"{self.head} (head)\n".encode())
        return CmdResult(0)

    def index(self, op: str) -> int:
        return self.ops.index(op)


class FakeHttp:
    def __init__(self, *responses: tuple[int, bytes]) -> None:
        self.responses = list(responses) or [READY_OK]
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float) -> tuple[int, bytes]:
        self.urls.append(url)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


@pytest.fixture
def install(tmp_path: Path) -> Path:
    """A repo-root-shaped install: infra/docker-compose.yml, infra/.env
    (0600, real-looking secrets), data/ with app subdirectories."""
    infra = tmp_path / "infra"
    infra.mkdir()
    (infra / "docker-compose.yml").write_text("services: {}\n")
    env = infra / ".env"
    env.write_text(
        "# OwnChart\n"
        f"POSTGRES_PASSWORD={ENV_VALUE_PG}\n"
        f"SESSION_SECRET='{ENV_VALUE_SESSION}'\n"
        f'OWNCHART_TOKEN_DEK="{ENV_VALUE_DEK}"\n'
        "OWNCHART_ENV=prod\n"
    )
    env.chmod(0o600)
    data = tmp_path / "data"
    for sub in ("evidence", "renders", "exports", "model_runs", "postgres"):
        (data / sub).mkdir(parents=True)
    (data / "evidence" / "scan-1.pdf").write_bytes(b"%PDF-1.7 synthetic")
    (data / "postgres" / "PG_VERSION").write_text("16\n")
    return tmp_path


def run_cli(
    install: Path,
    *args: str,
    docker: FakeDocker | None = None,
    http: FakeHttp | None = None,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_app.main(
        [
            *args,
            "--compose-file",
            str(install / "infra" / "docker-compose.yml"),
            "--env-file",
            str(install / "infra" / ".env"),
        ],
        runner=docker or FakeDocker(),
        http_get=http or FakeHttp(),
        sleep=lambda _s: None,
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


def assert_no_secrets(*texts: str) -> None:
    for text in texts:
        for secret in ENV_VALUES:
            assert secret not in text


def assert_no_secrets_in_argv(docker: FakeDocker) -> None:
    for argv in docker.argvs:
        assert_no_secrets(" ".join(argv))


def backups_in(directory: Path) -> list[Path]:
    return sorted(p for p in directory.iterdir()) if directory.exists() else []


def make_backup(install: Path, docker: FakeDocker | None = None) -> Path:
    code, out, err = run_cli(install, "backup", docker=docker or FakeDocker())
    assert code == 0, err
    (backup,) = [p for p in backups_in(install / "data" / "backups")]
    return backup


# ---------------------------------------------------------------------------
# VERSION


def test_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((API_ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == VERSION
    assert ownchart.VERSION == VERSION
    assert ownchart.__version__ == VERSION


def test_fastapi_app_reports_version() -> None:
    from ownchart.main import app

    assert app.version == VERSION


def test_console_script_registered() -> None:
    pyproject = tomllib.loads((API_ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["scripts"]["ownchart"] == "ownchart.cli:main"
    eps = [ep for ep in entry_points(group="console_scripts") if ep.name == "ownchart"]
    assert eps and eps[0].value == "ownchart.cli:main"


def test_dash_dash_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_app.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"ownchart {VERSION}"


def test_version_subcommand() -> None:
    out = io.StringIO()
    assert cli_app.main(["version"], out=out) == 0
    assert out.getvalue() == f"ownchart {VERSION}\n"


def test_no_command_prints_help() -> None:
    out = io.StringIO()
    assert cli_app.main([], out=out) == 2
    assert "doctor" in out.getvalue()


# ---------------------------------------------------------------------------
# Static safety: no shell anywhere in the CLI.


def test_cli_never_uses_a_shell() -> None:
    for path in sorted(CLI_DIR.glob("*.py")):
        source = path.read_text()
        assert "shell=True" not in source, path
        assert "os.system" not in source, path
        assert "os.popen" not in source, path
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    assert kw.arg != "shell", f"{path}: shell= keyword"
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr in (
                    "Popen",
                    "call",
                    "check_call",
                    "check_output",
                    "getoutput",
                    "getstatusoutput",
                ):
                    raise AssertionError(f"{path}: subprocess.{func.attr}; use subprocess_runner")


def test_subprocess_runner_is_list_based(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run(args: Any, **kwargs: Any) -> Any:
        seen["args"], seen["kwargs"] = args, kwargs

        class P:
            returncode = 0
            stdout = b"ok"
            stderr = b""

        return P()

    monkeypatch.setattr("subprocess.run", fake_run)
    result = cc.subprocess_runner(["docker", "compose", "ps"], stdin=b"x", timeout=5)
    assert result.ok and result.stdout == b"ok"
    assert seen["args"] == ["docker", "compose", "ps"]
    assert "shell" not in seen["kwargs"]
    assert seen["kwargs"]["input"] == b"x"


def test_subprocess_runner_missing_binary() -> None:
    result = cc.subprocess_runner(["ownchart-definitely-not-a-binary-xyz"])
    assert result.returncode == 127


# ---------------------------------------------------------------------------
# Parsing helpers


def test_parse_env_file_and_redactor(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(f"A={ENV_VALUE_PG}\nexport B='{ENV_VALUE_DEK}'\nSHORT=prod\n# C=nope\n")
    assert cc.parse_env_file(env) == {"A": ENV_VALUE_PG, "B": ENV_VALUE_DEK, "SHORT": "prod"}
    red = cc.Redactor.from_env_file(env)
    assert red(f"x {ENV_VALUE_PG} y {ENV_VALUE_DEK} prod") == "x [redacted] y [redacted] prod"


def test_parse_readyz_drops_unexpected_content() -> None:
    r = cc.parse_readyz(500, b"<html>Traceback: password=hunter2</html>")
    assert not r.ok and "hunter2" not in r.summary()
    r = cc.parse_readyz(200, b'{"status":"ok","components":{"db":"ok","evil":"a b c"}}')
    assert r.ok and r.components == {"db": "ok"}


def test_parse_alembic_heads() -> None:
    assert cc.parse_alembic_heads("abc123 (head)\n") == "abc123"
    with pytest.raises(cc.ComposeError):
        cc.parse_alembic_heads("abc (head)\ndef (head)\n")
    with pytest.raises(cc.ComposeError):
        cc.parse_alembic_heads("")


def test_parse_compose_ps_both_formats() -> None:
    lines = cc.parse_compose_ps(PS_HEALTHY)
    array = cc.parse_compose_ps(json.dumps([json.loads(x) for x in PS_HEALTHY.splitlines()]))
    assert lines == array
    assert lines["postgres"] == {"state": "running", "health": "healthy"}


def test_urllib_get_refuses_non_loopback() -> None:
    with pytest.raises(ValueError):
        cc.urllib_get("http://example.com/readyz", 1)


# ---------------------------------------------------------------------------
# doctor


@pytest.fixture
def roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    gib = 1024**3
    monkeypatch.setattr("shutil.disk_usage", lambda _p: _Usage(100 * gib, 50 * gib))


class _Usage:
    def __init__(self, total: int, free: int) -> None:
        self.total, self.free, self.used = total, free, total - free


def _statuses(out: str) -> dict[str, str]:
    data = json.loads(out)
    return {c["name"]: c["status"] for c in data["checks"]}


def test_doctor_healthy(install: Path, roomy_disk: None) -> None:
    make_backup(install)
    code, out, err = run_cli(install, "doctor", "--json")
    assert code == 0, out + err
    data = json.loads(out)
    assert data["ok"] is True and data["version"] == VERSION
    assert set(_statuses(out).values()) == {"pass"}
    assert_no_secrets(out, err)


def test_doctor_table_output(install: Path, roomy_disk: None) -> None:
    make_backup(install)
    code, out, _ = run_cli(install, "doctor")
    assert code == 0
    assert "PASS  readyz" in out and out.rstrip().endswith("OK")


def test_doctor_world_readable_env_warns(install: Path, roomy_disk: None) -> None:
    make_backup(install)
    (install / "infra" / ".env").chmod(0o644)
    code, out, _ = run_cli(install, "doctor", "--json")
    assert code == 0
    statuses = _statuses(out)
    assert statuses["env file permissions"] == "warn"
    detail = next(
        c["detail"] for c in json.loads(out)["checks"] if c["name"] == "env file permissions"
    )
    assert "0644" in detail and "world" in detail
    code, _, _ = run_cli(install, "doctor", "--json", "--strict")
    assert code == 1


def test_doctor_missing_compose_file_fails(install: Path, roomy_disk: None) -> None:
    (install / "infra" / "docker-compose.yml").unlink()
    docker = FakeDocker()
    code, out, _ = run_cli(install, "doctor", "--json", docker=docker)
    assert code == 1
    statuses = _statuses(out)
    assert statuses["compose file"] == "fail"
    assert statuses["compose config"] == "skip"
    assert "config" not in docker.ops


def test_doctor_docker_missing(install: Path, roomy_disk: None) -> None:
    docker = FakeDocker(fail=["docker-version"])
    code, out, err = run_cli(install, "doctor", "--json", docker=docker)
    assert code == 1
    statuses = _statuses(out)
    assert statuses["docker"] == "fail"
    assert statuses["containers"] == "skip"
    assert_no_secrets(out, err)
    assert "[redacted]" in out


def test_doctor_degraded_stack(install: Path, roomy_disk: None) -> None:
    ps = PS_HEALTHY.replace(
        '"Service": "worker", "State": "running"', '"Service": "worker", "State": "exited"'
    )
    docker = FakeDocker(ps_json=ps, db_rev="000000000000", head=REV)
    code, out, _ = run_cli(
        install, "doctor", "--json", docker=docker, http=FakeHttp(READY_DEGRADED)
    )
    assert code == 1
    statuses = _statuses(out)
    assert statuses["containers"] == "fail"
    assert statuses["readyz"] == "fail"
    assert statuses["migrations"] == "fail"
    assert statuses["backups"] == "warn"


def test_doctor_missing_required_setting_names_key_only(install: Path, roomy_disk: None) -> None:
    env = install / "infra" / ".env"
    env.write_text(f"POSTGRES_PASSWORD={ENV_VALUE_PG}\nSESSION_SECRET=\n")
    env.chmod(0o600)
    code, out, err = run_cli(install, "doctor", "--json")
    assert code == 1
    checks = json.loads(out)["checks"]
    detail = next(c["detail"] for c in checks if c["name"] == "required settings")
    assert "SESSION_SECRET" in detail and "OWNCHART_TOKEN_DEK" in detail
    assert "POSTGRES_PASSWORD" not in detail
    assert_no_secrets(out, err)


def test_doctor_compose_config_error_is_redacted(install: Path, roomy_disk: None) -> None:
    docker = FakeDocker(fail=["config"])
    code, out, err = run_cli(install, "doctor", docker=docker)
    assert code == 1
    assert "FAIL  compose config" in out
    assert_no_secrets(out, err)


def test_doctor_low_disk_fails(install: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    low = _Usage(100 * 1024**3, 512 * 1024**2)
    monkeypatch.setattr("shutil.disk_usage", lambda _p: low)
    code, out, _ = run_cli(install, "doctor", "--json")
    assert code == 1
    assert _statuses(out)["disk"] == "fail"


# ---------------------------------------------------------------------------
# backup


def test_backup_dry_run_changes_nothing(install: Path) -> None:
    docker = FakeDocker()
    code, out, _ = run_cli(install, "backup", "--dry-run", "--include-data", docker=docker)
    assert code == 0
    assert "Dry run" in out
    assert docker.ops == []
    assert not (install / "data" / "backups").exists()


def test_backup_happy_path(install: Path) -> None:
    docker = FakeDocker()
    code, out, err = run_cli(install, "backup", docker=docker)
    assert code == 0, err
    backup_dir = install / "data" / "backups"
    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
    (backup,) = backups_in(backup_dir)
    assert backup.name.startswith("ownchart-backup-")
    assert stat.S_IMODE(backup.stat().st_mode) == 0o700

    manifest = json.loads((backup / "manifest.json").read_text())
    assert manifest["format"] == "ownchart-backup"
    assert manifest["version"] == VERSION
    assert manifest["alembic_rev"] == REV
    assert manifest["created_at"].endswith("Z")
    assert manifest["includes_data"] is False
    (entry,) = manifest["files"]
    dump = backup / entry["name"]
    assert dump.read_bytes() == DUMP_BYTES
    assert entry["sha256"] == hashlib.sha256(DUMP_BYTES).hexdigest()
    assert entry["bytes"] == len(DUMP_BYTES)
    for f in backup.iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f

    # pg_dump, then both read-back checks, all before success.
    assert docker.index("psql") < docker.index("pg_dump")
    assert docker.index("pg_dump") < docker.index("restore-list") < docker.index("restore-read")
    assert docker.timeouts["pg_dump"] is None
    assert "Backup complete" in out
    assert_no_secrets(out, err)
    assert_no_secrets_in_argv(docker)


def test_backup_starts_postgres_when_stopped(install: Path) -> None:
    docker = FakeDocker(postgres_running=False)
    code, _, _ = run_cli(install, "backup", docker=docker)
    assert code == 0
    assert docker.index("up-postgres") < docker.index("pg_isready") < docker.index("pg_dump")
    up = docker.argvs[docker.index("up-postgres")]
    assert "--no-deps" in up and "--no-recreate" in up


def test_backup_include_data(install: Path) -> None:
    code, _, err = run_cli(install, "backup", "--include-data")
    assert code == 0, err
    (backup,) = backups_in(install / "data" / "backups")
    manifest = json.loads((backup / "manifest.json").read_text())
    kinds = {f["kind"]: f for f in manifest["files"]}
    tar_entry = kinds["data-tar-gz"]
    tar_path = backup / tar_entry["name"]
    assert stat.S_IMODE(tar_path.stat().st_mode) == 0o600
    assert hashlib.sha256(tar_path.read_bytes()).hexdigest() == tar_entry["sha256"]
    with tarfile.open(tar_path) as tar:
        names = tar.getnames()
    assert "data/evidence/scan-1.pdf" in names
    assert not any(n.startswith("data/postgres") for n in names)
    assert not any(n.startswith("data/backups") for n in names)


@pytest.mark.parametrize("failing_op", ["pg_dump", "restore-list", "restore-read", "psql"])
def test_backup_fails_closed_and_cleans_up(install: Path, failing_op: str) -> None:
    docker = FakeDocker(fail=[failing_op])
    code, out, err = run_cli(install, "backup", docker=docker)
    assert code == 1
    assert "Backup failed" in err
    assert backups_in(install / "data" / "backups") == []
    assert_no_secrets(out, err)


def test_backup_rejects_empty_and_non_custom_dumps(install: Path) -> None:
    for dump in (b"", b"-- plain SQL dump\n"):
        docker = FakeDocker(dump_bytes=dump)
        code, _, err = run_cli(install, "backup", docker=docker)
        assert code == 1
        assert backups_in(install / "data" / "backups") == []
        assert "restore-read" not in docker.ops


def test_backup_never_migrated_database(install: Path) -> None:
    docker = FakeDocker(db_rev=None)
    code, out, _ = run_cli(install, "backup", docker=docker)
    assert code == 0
    (backup,) = backups_in(install / "data" / "backups")
    assert json.loads((backup / "manifest.json").read_text())["alembic_rev"] is None
    assert "never migrated" in out


# ---------------------------------------------------------------------------
# restore


def test_restore_refuses_without_confirmation(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker()
    code, _, err = run_cli(install, "restore", str(backup), docker=docker)
    assert code == 2
    assert "--yes-i-understand-this-overwrites-data" in err
    assert docker.ops == []


def test_restore_rejects_bad_checksum_before_touching_anything(install: Path) -> None:
    backup = make_backup(install)
    dump = next(backup.glob("*.dump"))
    dump.write_bytes(DUMP_BYTES[:-1] + b"X")
    docker = FakeDocker()
    code, _, err = run_cli(
        install, "restore", str(backup), "--yes-i-understand-this-overwrites-data", docker=docker
    )
    assert code == 1
    assert "checksum mismatch" in err
    assert docker.ops == []


def test_restore_rejects_manifest_path_traversal(install: Path) -> None:
    backup = make_backup(install)
    manifest_path = backup / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0]["name"] = "../../infra/.env"
    manifest_path.write_text(json.dumps(manifest))
    docker = FakeDocker()
    code, _, err = run_cli(
        install, "restore", str(backup), "--yes-i-understand-this-overwrites-data", docker=docker
    )
    assert code == 1
    assert "outside the backup" in err
    assert docker.ops == []


def test_restore_dry_run(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker()
    code, out, _ = run_cli(install, "restore", str(backup), "--dry-run", docker=docker)
    assert code == 0
    assert "Backup checked" in out and "Dry run" in out
    assert docker.ops == []


def test_restore_happy_path_order(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker()
    http = FakeHttp((0, b""), READY_OK)
    code, out, err = run_cli(
        install,
        "restore",
        str(backup),
        "--yes-i-understand-this-overwrites-data",
        docker=docker,
        http=http,
    )
    assert code == 0, err
    ops = docker.ops
    # The backup is read through pg_restore before anything changes.
    assert ops.index("restore-list") < ops.index("stop")
    # Stop, safety backup (so it holds every write), recreate, restore, start.
    safety_dump = ops.index("pg_dump")
    assert ops.index("stop") < safety_dump < ops.index("recreate-db") < ops.index("pg_restore")
    assert ops.index("pg_restore") < ops.index("up-api-worker")
    assert docker.restored_input == DUMP_BYTES
    assert http.urls and http.urls[-1].endswith("/readyz")
    backups = backups_in(install / "data" / "backups")
    assert len(backups) == 2  # original + pre-restore safety backup
    labels = {json.loads((b / "manifest.json").read_text())["label"] for b in backups}
    assert labels == {"manual", "pre-restore"}
    assert "Restore complete" in out
    assert_no_secrets(out, err)
    assert_no_secrets_in_argv(docker)


def test_restore_skip_safety_backup(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker()
    code, _, _ = run_cli(
        install,
        "restore",
        str(backup),
        "--yes-i-understand-this-overwrites-data",
        "--skip-safety-backup",
        docker=docker,
    )
    assert code == 0
    assert "pg_dump" not in docker.ops


def test_restore_aborts_if_safety_backup_fails(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker(fail=["pg_dump"])
    code, _, err = run_cli(
        install, "restore", str(backup), "--yes-i-understand-this-overwrites-data", docker=docker
    )
    assert code == 1
    assert "safety backup failed" in err
    assert "recreate-db" not in docker.ops
    # The app is started again: nothing was changed.
    assert docker.index("stop") < docker.index("up-api-worker")


def test_restore_aborts_if_pg_restore_list_rejects(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker(fail=["restore-list"])
    code, _, err = run_cli(
        install, "restore", str(backup), "--yes-i-understand-this-overwrites-data", docker=docker
    )
    assert code == 1
    assert "before any change" in err
    assert "stop" not in docker.ops


def test_restore_revision_mismatch_leaves_app_stopped(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker(restored_rev="ffffffffffff")
    code, _, err = run_cli(
        install, "restore", str(backup), "--yes-i-understand-this-overwrites-data", docker=docker
    )
    assert code == 1
    assert "does not match" in err
    assert "up-api-worker" not in docker.ops
    assert "To go back: ownchart restore" in err


def test_restore_pg_restore_failure_points_at_safety_backup(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker(fail=["pg_restore"])
    code, out, err = run_cli(
        install, "restore", str(backup), "--yes-i-understand-this-overwrites-data", docker=docker
    )
    assert code == 1
    assert "pg_restore failed" in err
    assert "To go back: ownchart restore" in err
    assert "up-api-worker" not in docker.ops
    assert_no_secrets(out, err)


def test_restore_readyz_failure_is_nonzero(install: Path) -> None:
    backup = make_backup(install)
    code, _, err = run_cli(
        install,
        "restore",
        str(backup),
        "--yes-i-understand-this-overwrites-data",
        http=FakeHttp(READY_DEGRADED),
    )
    assert code == 1
    assert "/readyz is not ok" in err


def test_restore_bare_dump_without_manifest(install: Path, tmp_path: Path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir()
    dump = loose / "pre-deploy-20261201T000000Z.dump"
    dump.write_bytes(DUMP_BYTES)
    code, out, _ = run_cli(
        install, "restore", str(dump), "--yes-i-understand-this-overwrites-data"
    )
    assert code == 0
    assert "checksum not verified" in out


# ---------------------------------------------------------------------------
# upgrade


def test_upgrade_order(install: Path) -> None:
    docker = FakeDocker()
    code, out, err = run_cli(install, "upgrade", docker=docker)
    assert code == 0, err
    ops = docker.ops
    assert ops.index("pg_dump") < ops.index("restore-read") < ops.index("migrate")
    assert ops.index("migrate") < ops.index("up-all") < ops.index("alembic-heads")
    assert "pull" not in ops and "build" not in ops
    assert "Upgrade complete" in out
    assert_no_secrets_in_argv(docker)


def test_upgrade_with_pull(install: Path) -> None:
    docker = FakeDocker()
    code, _, _ = run_cli(install, "upgrade", "--pull", docker=docker)
    assert code == 0
    ops = docker.ops
    assert ops.index("restore-read") < ops.index("pull") < ops.index("build") < ops.index("migrate")
    # postgres is brought up on the freshly pulled image (no --no-recreate).
    up_pg = [docker.argvs[i] for i, op in enumerate(ops) if op == "up-postgres"]
    assert up_pg and "--no-recreate" not in up_pg[-1]


@pytest.mark.parametrize("failing_op", ["pg_dump", "restore-read"])
def test_upgrade_aborts_before_migrate_when_backup_fails(install: Path, failing_op: str) -> None:
    docker = FakeDocker(fail=[failing_op])
    code, out, err = run_cli(install, "upgrade", docker=docker)
    assert code == 1
    assert "backup failed" in err
    assert "migrate" not in docker.ops and "up-all" not in docker.ops
    assert_no_secrets(out, err)


def test_upgrade_migrate_failure_stops_before_up(install: Path) -> None:
    docker = FakeDocker(fail=["migrate"])
    code, out, err = run_cli(install, "upgrade", docker=docker)
    assert code == 1
    assert "up-all" not in docker.ops
    assert "Restore point" in err
    assert_no_secrets(out, err)


def test_upgrade_no_backup(install: Path) -> None:
    docker = FakeDocker()
    code, out, _ = run_cli(install, "upgrade", "--no-backup", docker=docker)
    assert code == 0
    assert "pg_dump" not in docker.ops
    assert "--no-backup" in out


def test_upgrade_dry_run(install: Path) -> None:
    docker = FakeDocker()
    code, out, _ = run_cli(install, "upgrade", "--dry-run", "--pull", docker=docker)
    assert code == 0
    assert "Dry run" in out
    assert docker.ops == []


def test_upgrade_head_mismatch_fails(install: Path) -> None:
    docker = FakeDocker(db_rev="000000000000", head=REV)
    code, _, err = run_cli(install, "upgrade", "--no-backup", docker=docker)
    assert code == 1
    assert "head is" in err


def test_upgrade_readyz_failure(install: Path) -> None:
    code, _, err = run_cli(install, "upgrade", "--no-backup", http=FakeHttp(READY_DEGRADED))
    assert code == 1
    assert "/readyz is not ok" in err


def test_restore_interrupt_mid_restore_prints_recovery(install: Path) -> None:
    backup = make_backup(install)

    class Interrupting(FakeDocker):
        def _respond(
            self, op: str, stdin: BinaryIO | bytes | None, stdout: BinaryIO | None
        ) -> CmdResult:
            if op == "pg_restore":
                raise KeyboardInterrupt
            return super()._respond(op, stdin, stdout)

    docker = Interrupting()
    code, _, err = run_cli(
        install, "restore", str(backup), "--yes-i-understand-this-overwrites-data", docker=docker
    )
    assert code == 130
    assert "To go back: ownchart restore" in err and "pre-restore" in err
    assert "up-api-worker" not in docker.ops


def test_restore_up_failure_prints_recovery(install: Path) -> None:
    backup = make_backup(install)
    docker = FakeDocker(fail=["up-api-worker"])
    code, _, err = run_cli(
        install, "restore", str(backup), "--yes-i-understand-this-overwrites-data", docker=docker
    )
    assert code == 1
    assert "To go back: ownchart restore" in err


def test_restore_notes_data_archive_is_not_extracted(install: Path) -> None:
    code, _, err = run_cli(install, "backup", "--include-data")
    assert code == 0, err
    (backup,) = backups_in(install / "data" / "backups")
    code, out, _ = run_cli(install, "restore", str(backup), "--dry-run")
    assert code == 0
    assert "is not extracted by restore" in out


def test_restore_rejects_malformed_manifest_revision(install: Path) -> None:
    backup = make_backup(install)
    manifest_path = backup / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["alembic_rev"] = "\x1b[2Jevil"
    manifest_path.write_text(json.dumps(manifest))
    docker = FakeDocker()
    code, out, err = run_cli(install, "restore", str(backup), "--dry-run", docker=docker)
    assert code == 1
    assert "\x1b" not in out + err
    assert docker.ops == []


def test_backup_leaves_existing_output_dir_mode_alone(install: Path, tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    code, _, err = run_cli(install, "backup", "--output-dir", str(shared))
    assert code == 0, err
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    (backup,) = backups_in(shared)
    assert stat.S_IMODE(backup.stat().st_mode) == 0o700


def test_backup_refuses_world_writable_output_dir(install: Path, tmp_path: Path) -> None:
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    open_dir.chmod(0o777)
    docker = FakeDocker()
    code, _, err = run_cli(install, "backup", "--output-dir", str(open_dir), docker=docker)
    assert code == 1
    assert "world-writable" in err
    assert stat.S_IMODE(open_dir.stat().st_mode) == 0o777
    assert docker.ops == []


def test_redactor_handles_inline_comments_and_short_secrets(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("SESSION_SECRET=supersecretvalue  # rotated\nPOSTGRES_PASSWORD=ab1\nMODE=prod\n")
    values = cc.parse_env_file(env)
    assert values.get("SESSION_SECRET") == "supersecretvalue"  # noqa: S105 - test fixture
    red = cc.Redactor.from_env_file(env)
    assert red("x supersecretvalue y ab1 prod") == "x [redacted] y [redacted] prod"


def test_readyz_probe_ignores_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    built: list[Any] = []
    real = urllib.request.build_opener

    def spy(*handlers: Any) -> Any:
        built.extend(handlers)
        return real(*handlers)

    monkeypatch.setattr("urllib.request.build_opener", spy)
    cc.urllib_get("http://127.0.0.1:1/readyz", 0.5)
    proxies = [h for h in built if isinstance(h, urllib.request.ProxyHandler)]
    assert proxies and getattr(proxies[0], "proxies", None) == {}


def test_redactor_escaped_quote_and_anchored_key_names(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text('POSTGRES_PASSWORD="abc\\"defghij"\nMONKEY_COUNT=1\nAPI_KEY=k9\n')
    red = cc.Redactor.from_env_file(env)
    assert "defghij" not in red('auth failed: abc\\"defghij')
    assert red("exit 1 at 10:41") == "exit 1 at 10:41"
    assert red("key k9 rejected") == "key [redacted] rejected"


def test_backup_refuses_group_writable_output_dir(install: Path, tmp_path: Path) -> None:
    shared = tmp_path / "groupw"
    shared.mkdir()
    shared.chmod(0o775)
    code, _, err = run_cli(install, "backup", "--output-dir", str(shared))
    assert code == 1
    assert "group-writable" in err


def test_upgrade_interrupt_prints_restore_point(install: Path) -> None:
    class Interrupting(FakeDocker):
        def _respond(
            self, op: str, stdin: BinaryIO | bytes | None, stdout: BinaryIO | None
        ) -> CmdResult:
            if op == "migrate":
                raise KeyboardInterrupt
            return super()._respond(op, stdin, stdout)

    code, _, err = run_cli(install, "upgrade", docker=Interrupting())
    assert code == 130
    assert "Restore point:" in err and "pre-upgrade" in err
