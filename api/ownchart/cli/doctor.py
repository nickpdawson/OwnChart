"""``ownchart doctor``: read-only health checks for a compose install.

Every check reports pass / warn / fail with a one-line detail. Details
carry file modes, state words, revision ids and sizes, never env values
or record content. Exit 0 when nothing failed (``--strict``: and nothing
warned), 1 otherwise.
"""

from __future__ import annotations

import json
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from ownchart.cli.compose import (
    ComposeError,
    Context,
    parse_compose_ps,
    parse_env_file,
    probe_readyz,
)
from ownchart.version import VERSION

PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"

# Compose refuses to start without these (`:?set in infra/.env`).
REQUIRED_ENV = ("POSTGRES_PASSWORD", "SESSION_SECRET", "OWNCHART_TOKEN_DEK")
SERVICES = ("postgres", "redis", "api", "worker", "web")

GIB = 1024**3
BACKUP_WARN_AGE_DAYS = 7


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


def _check_file(path: Path, label: str) -> Check:
    if not path.is_file():
        return Check(label, FAIL, f"{path} not found")
    return Check(label, PASS, str(path))


def _check_env(env_file: Path) -> list[Check]:
    if not env_file.is_file():
        return [Check("env file", FAIL, f"{env_file} not found")]
    checks: list[Check] = []
    mode = stat.S_IMODE(env_file.stat().st_mode)
    if mode & 0o007:
        checks.append(
            Check("env file permissions", WARN, f"mode {mode:04o} is world-accessible; chmod 600")
        )
    elif mode & 0o070:
        checks.append(
            Check("env file permissions", WARN, f"mode {mode:04o} is group-accessible; chmod 600")
        )
    else:
        checks.append(Check("env file permissions", PASS, f"mode {mode:04o}"))
    try:
        values = parse_env_file(env_file)
    except OSError as exc:
        return [*checks, Check("required settings", FAIL, f"cannot read env file: {exc.strerror}")]
    missing = [k for k in REQUIRED_ENV if not values.get(k)]
    if missing:
        checks.append(Check("required settings", FAIL, "missing or empty: " + ", ".join(missing)))
    else:
        checks.append(Check("required settings", PASS, "all set (" + ", ".join(REQUIRED_ENV) + ")"))
    return checks


def _check_docker(ctx: Context) -> tuple[list[Check], bool]:
    runner = ctx.compose.runner
    redact = ctx.compose.redact
    docker = runner(["docker", "version", "--format", "{{.Server.Version}}"], timeout=30)
    if not docker.ok:
        return [Check("docker", FAIL, redact.stderr_line(docker))], False
    checks = [Check("docker", PASS, f"server {docker.text().strip()[:40]}")]
    compose = runner(["docker", "compose", "version", "--short"], timeout=30)
    if not compose.ok:
        return [*checks, Check("docker compose", FAIL, redact.stderr_line(compose))], False
    checks.append(Check("docker compose", PASS, compose.text().strip()[:40]))
    return checks, True


def _check_compose_config(ctx: Context) -> Check:
    result = ctx.compose.run("config", "--quiet", timeout=60)
    if result.ok:
        return Check("compose config", PASS, "valid")
    return Check("compose config", FAIL, ctx.compose.redact.stderr_line(result))


def _check_containers(ctx: Context) -> tuple[Check, dict[str, dict[str, str]]]:
    result = ctx.compose.run("ps", "-a", "--format", "json", timeout=60)
    if not result.ok:
        return Check("containers", FAIL, ctx.compose.redact.stderr_line(result)), {}
    try:
        services = parse_compose_ps(result.text())
    except ValueError:
        return Check("containers", FAIL, "could not parse docker compose ps output"), {}
    problems = []
    for name in SERVICES:
        svc = services.get(name)
        if svc is None:
            problems.append(f"{name}=absent")
        elif svc["state"] != "running":
            problems.append(f"{name}={svc['state'] or 'unknown'}")
        elif svc["health"] not in ("", "healthy"):
            problems.append(f"{name}={svc['health']}")
    if problems:
        return Check("containers", FAIL, ", ".join(problems)), services
    return Check("containers", PASS, "all running: " + ", ".join(SERVICES)), services


def _check_readyz(ctx: Context) -> Check:
    ready = probe_readyz(ctx.http_get, ctx.api_port)
    return Check("readyz", PASS if ready.ok else FAIL, ready.summary())


def _check_migrations(ctx: Context, services: dict[str, dict[str, str]]) -> Check:
    if services.get("postgres", {}).get("state") != "running":
        return Check("migrations", SKIP, "postgres is not running")
    if services.get("api", {}).get("state") != "running":
        return Check("migrations", SKIP, "api is not running; cannot read the image head")
    try:
        current = ctx.compose.db_alembic_rev()
        head = ctx.compose.image_alembic_head()
    except ComposeError as exc:
        return Check("migrations", FAIL, str(exc))
    if current == head:
        return Check("migrations", PASS, f"at head {head}")
    return Check("migrations", FAIL, f"database at {current or '(none)'}, image head {head}")


def _check_disk(data_dir: Path) -> Check:
    probe = data_dir if data_dir.exists() else data_dir.parent
    if not probe.exists():
        return Check("disk", FAIL, f"{data_dir} not found")
    usage = shutil.disk_usage(probe)
    free_gib = usage.free / GIB
    pct = 100 * usage.free / usage.total if usage.total else 0.0
    detail = f"{free_gib:.1f} GiB free ({pct:.0f}%) at {probe}"
    if usage.free < 1 * GIB:
        return Check("disk", FAIL, detail)
    if usage.free < 5 * GIB or pct < 10:
        return Check("disk", WARN, detail)
    return Check("disk", PASS, detail)


def _check_backups(backup_dir: Path, now: float) -> Check:
    if not backup_dir.is_dir():
        return Check("backups", WARN, f"{backup_dir} does not exist; run ownchart backup")
    found = list(backup_dir.glob("pre-deploy-*.dump"))
    found += [p for p in backup_dir.glob("ownchart-backup-*") if (p / "manifest.json").is_file()]
    if not found:
        return Check("backups", WARN, f"no backups in {backup_dir}; run ownchart backup")
    newest = max(found, key=lambda p: p.stat().st_mtime)
    age_days = (now - newest.stat().st_mtime) / 86400
    detail = f"newest {newest.name}, {age_days:.1f} days old"
    if age_days > BACKUP_WARN_AGE_DAYS:
        return Check("backups", WARN, detail)
    return Check("backups", PASS, detail)


def run_checks(ctx: Context, *, clock: Callable[[], float] = time.time) -> list[Check]:
    compose = ctx.compose
    checks = [_check_file(compose.compose_file, "compose file")]
    checks += _check_env(compose.env_file)
    docker_checks, docker_ok = _check_docker(ctx)
    checks += docker_checks
    config_ok = False
    if docker_ok and compose.compose_file.is_file() and compose.env_file.is_file():
        config = _check_compose_config(ctx)
        checks.append(config)
        config_ok = config.status == PASS
    else:
        checks.append(Check("compose config", SKIP, "needs docker, the compose file and env file"))
    if config_ok:
        containers, services = _check_containers(ctx)
        checks.append(containers)
        checks.append(_check_readyz(ctx))
        checks.append(_check_migrations(ctx, services))
    else:
        for name in ("containers", "readyz", "migrations"):
            checks.append(Check(name, SKIP, "compose config did not pass"))
    checks.append(_check_disk(ctx.data_dir))
    checks.append(_check_backups(ctx.backup_dir, clock()))
    return checks


def run_doctor(ctx: Context, *, as_json: bool = False, strict: bool = False) -> int:
    checks = run_checks(ctx)
    failed = any(c.status == FAIL for c in checks)
    warned = any(c.status == WARN for c in checks)
    healthy = not failed and not (strict and warned)
    if as_json:
        ctx.out.write(
            json.dumps(
                {"version": VERSION, "ok": healthy, "checks": [asdict(c) for c in checks]},
                indent=2,
            )
            + "\n"
        )
    else:
        width = max(len(c.name) for c in checks)
        ctx.info(f"ownchart {VERSION} doctor")
        for c in checks:
            ctx.info(f"  {c.status.upper():4}  {c.name:<{width}}  {c.detail}")
        if failed:
            summary = "FAILED"
        elif warned:
            summary = "OK with warnings"
        else:
            summary = "OK"
        ctx.info(summary)
    return 0 if healthy else 1
