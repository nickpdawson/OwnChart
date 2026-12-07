"""``ownchart upgrade``: back up, migrate, restart, verify.

Order, each step gating the next:

1. Verified backup (``--no-backup`` skips it). A failed backup stops the
   upgrade before anything else runs.
2. With ``--pull``: pull the upstream images and rebuild the local ones.
3. Bring postgres up on its (possibly new) image and wait for it.
4. Run the one-shot ``migrate`` service (``alembic upgrade head``).
5. ``up -d`` the whole stack.
6. ``/readyz`` ok and the database revision equals the image's head.
"""

from __future__ import annotations

from ownchart.cli.backup import BackupError, run_backup
from ownchart.cli.compose import ComposeError, Context, wait_readyz


def run_upgrade(
    ctx: Context,
    *,
    pull: bool = False,
    no_backup: bool = False,
    dry_run: bool = False,
) -> int:
    if dry_run:
        ctx.info("Dry run: nothing will be changed. A real upgrade would:")
        ctx.info("  1. (backup skipped)" if no_backup else f"  1. back up to {ctx.backup_dir}")
        if pull:
            ctx.info("  2. docker compose pull --ignore-buildable, then build --pull")
        else:
            ctx.info("  2. (no pull or build: the images already built are used)")
        ctx.info("  3. start postgres on its current image and wait for it")
        ctx.info("  4. docker compose run --rm migrate (alembic upgrade head)")
        ctx.info("  5. docker compose up -d")
        ctx.info("  6. wait for /readyz and check alembic current == head")
        return 0

    compose = ctx.compose
    if not pull:
        ctx.info(
            "note: images are not rebuilt without --pull; this migrates and restarts "
            "the images already built"
        )
    safety = None
    if no_backup:
        ctx.info("warning: --no-backup given; there is no restore point for this upgrade")
    else:
        try:
            safety = run_backup(ctx, label="pre-upgrade")
        except BackupError as exc:
            ctx.error(f"Upgrade aborted: backup failed: {exc}")
            return 1

    try:
        if pull:
            ctx.info("-> pulling upstream images")
            compose.check("docker compose pull", "pull", "--ignore-buildable", timeout=1800)
            ctx.info("-> building local images")
            compose.check("docker compose build", "build", "--pull", timeout=3600)
        ctx.info("-> starting postgres")
        compose.ensure_postgres(sleep=ctx.sleep, tries=ctx.pg_wait_tries, recreate=pull)
        ctx.info("-> running migrations")
        # No timeout: killing the client would leave alembic running in
        # the container while this reports a failure.
        compose.check("migrate", "run", "--rm", "-T", "--no-deps", "migrate", timeout=None)
        ctx.info("-> starting the stack")
        compose.check("docker compose up", "up", "-d", "--no-build", timeout=900)
    except ComposeError as exc:
        ctx.error(f"Upgrade failed: {exc}")
        if safety is not None:
            ctx.error(f"Restore point: {safety.path}")
        return 1
    except BaseException:
        ctx.error("Upgrade interrupted.")
        if safety is not None:
            ctx.error(f"Restore point: {safety.path}")
        raise

    ready = wait_readyz(
        ctx.http_get,
        ctx.api_port,
        attempts=ctx.readyz_attempts,
        interval=ctx.readyz_interval,
        sleep=ctx.sleep,
    )
    if not ready.ok:
        ctx.error(f"Upgrade finished but /readyz is not ok: {ready.summary()}")
        return 1
    try:
        current = compose.db_alembic_rev()
        head = compose.image_alembic_head()
    except ComposeError as exc:
        ctx.error(f"Upgrade finished but the migration check failed: {exc}")
        return 1
    if current != head:
        ctx.error(f"Database is at {current}, the image's head is {head}")
        return 1
    ctx.info(f"Upgrade complete. /readyz ok, alembic at head {head}.")
    return 0
