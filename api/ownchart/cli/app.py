"""Argument parsing and dispatch for the ``ownchart`` operator CLI.

Run it on the host that runs the compose stack, from the repo root:

    ownchart doctor
    ownchart backup [--include-data]
    ownchart restore data/backups/ownchart-backup-<stamp> --yes-i-understand-this-overwrites-data
    ownchart upgrade [--pull]

Paths default to ``infra/docker-compose.yml``, ``infra/.env`` and the
``data/`` directory next to ``infra/`` (where the compose file mounts it).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from ownchart.cli.backup import BackupError, run_backup
from ownchart.cli.compose import (
    Compose,
    Context,
    HttpGet,
    Redactor,
    Runner,
    subprocess_runner,
    urllib_get,
)
from ownchart.cli.doctor import run_doctor
from ownchart.cli.restore import CONFIRM_FLAG, run_restore
from ownchart.cli.upgrade import run_upgrade
from ownchart.version import VERSION

DEFAULT_COMPOSE_FILE = Path("infra/docker-compose.yml")
DEFAULT_ENV_FILE = Path("infra/.env")
DEFAULT_API_PORT = 8801


def _stack_options() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--compose-file",
        type=Path,
        default=DEFAULT_COMPOSE_FILE,
        help=f"compose file (default: {DEFAULT_COMPOSE_FILE})",
    )
    common.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help=f"compose env file (default: {DEFAULT_ENV_FILE})",
    )
    common.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="data directory (default: data/ next to the compose file's directory)",
    )
    common.add_argument(
        "--api-port",
        type=int,
        default=DEFAULT_API_PORT,
        help=f"loopback port the api publishes (default: {DEFAULT_API_PORT})",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ownchart",
        description="Operate a self-hosted OwnChart compose install.",
    )
    parser.add_argument("--version", action="version", version=f"ownchart {VERSION}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    common = _stack_options()

    sub.add_parser("version", help="print the version")

    doctor = sub.add_parser("doctor", parents=[common], help="check the install (read-only)")
    doctor.add_argument("--json", action="store_true", help="print the checks as JSON")
    doctor.add_argument("--strict", action="store_true", help="exit 1 on warnings too")

    backup = sub.add_parser("backup", parents=[common], help="verified database backup")
    backup.add_argument(
        "--output-dir", type=Path, default=None, help="where to write (default: <data-dir>/backups)"
    )
    backup.add_argument(
        "--include-data",
        action="store_true",
        help="also archive the data directory (evidence, renders, exports)",
    )
    backup.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")

    restore = sub.add_parser("restore", parents=[common], help="replace the database from a backup")
    restore.add_argument("backup_path", type=Path, help="backup directory or .dump file")
    restore.add_argument(
        CONFIRM_FLAG,
        dest="confirmed",
        action="store_true",
        help="required: confirm the live database will be replaced",
    )
    restore.add_argument(
        "--skip-safety-backup",
        action="store_true",
        help="do not back up the live database first",
    )
    restore.add_argument("--dry-run", action="store_true", help="check the backup, change nothing")

    upgrade = sub.add_parser("upgrade", parents=[common], help="back up, migrate and restart")
    upgrade.add_argument(
        "--pull", action="store_true", help="pull upstream images and rebuild local ones first"
    )
    upgrade.add_argument(
        "--no-backup", action="store_true", help="skip the backup (no restore point)"
    )
    upgrade.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    return parser


def make_context(
    args: argparse.Namespace,
    *,
    runner: Runner,
    http_get: HttpGet,
    sleep: Callable[[float], None] | None,
    out: TextIO,
    err: TextIO,
) -> Context:
    compose_file: Path = args.compose_file.absolute()
    env_file: Path = args.env_file.absolute()
    data_dir: Path = (
        args.data_dir.absolute() if args.data_dir else compose_file.parent.parent / "data"
    )
    compose = Compose(compose_file, env_file, runner, Redactor.from_env_file(env_file))
    ctx = Context(compose, data_dir, args.api_port, out, err, http_get=http_get)
    if sleep is not None:
        ctx.sleep = sleep
    return ctx


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner = subprocess_runner,
    http_get: HttpGet = urllib_get,
    sleep: Callable[[float], None] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help(out)
        return 2
    if args.command == "version":
        out.write(f"ownchart {VERSION}\n")
        return 0

    ctx = make_context(args, runner=runner, http_get=http_get, sleep=sleep, out=out, err=err)
    try:
        if args.command == "doctor":
            return run_doctor(ctx, as_json=args.json, strict=args.strict)
        if args.command == "backup":
            try:
                run_backup(
                    ctx,
                    output_dir=args.output_dir.absolute() if args.output_dir else None,
                    include_data=args.include_data,
                    dry_run=args.dry_run,
                )
            except BackupError as exc:
                ctx.error(f"Backup failed: {exc}")
                return 1
            return 0
        if args.command == "restore":
            return run_restore(
                ctx,
                args.backup_path.absolute(),
                confirmed=args.confirmed,
                dry_run=args.dry_run,
                skip_safety_backup=args.skip_safety_backup,
            )
        if args.command == "upgrade":
            return run_upgrade(
                ctx, pull=args.pull, no_backup=args.no_backup, dry_run=args.dry_run
            )
    except KeyboardInterrupt:
        ctx.error("Interrupted.")
        return 130
    parser.error(f"unknown command {args.command}")
    return 2  # pragma: no cover - parser.error exits
