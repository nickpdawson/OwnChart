"""Worker side of the deletion ledger (P1-13, ``core/deletion_ledger.py``).

Runs at worker startup and twice an hour:

1. retry every ledger entry left by an account deletion whose file
   removal failed;
2. remove ``renders/<source_id>`` and ``exports/<job_id>`` directories
   whose row no longer exists and that are older than an hour.

Step 2 is what makes deletion complete even when a render or export job
was still writing when the account was deleted: the job's files land
after the deletion's own cleanup, and the next sweep removes them.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ..core.config import get_settings
from ..core.db import SessionLocal
from ..core.deletion_ledger import (
    candidate_dir_ids,
    orphan_dirs,
    record_pending,
    remove_paths,
    retry_ledger,
)
from ..core.logger import get_logger
from ..models.export_job import ExportJob
from ..models.source_document import SourceDocument

log = get_logger("ownchart.workers.deletion_ledger")

_CHUNK = 1000


async def _live_ids(model: Any, ids: list[uuid.UUID]) -> set[uuid.UUID]:
    live: set[uuid.UUID] = set()
    if not ids:
        return live
    async with SessionLocal() as db:
        for i in range(0, len(ids), _CHUNK):
            chunk = ids[i:i + _CHUNK]
            rows = (await db.execute(select(model.id).where(model.id.in_(chunk)))).scalars().all()
            live.update(rows)
    return live


async def sweep_orphan_dirs(data_dir: Path | None = None) -> dict[str, int]:
    """Remove render/export directories with no row. Returns counts."""
    base = Path(data_dir or get_settings().data_dir)
    render_ids = candidate_dir_ids("renders", base)
    export_ids = candidate_dir_ids("exports", base)
    live_sources = await _live_ids(SourceDocument, render_ids)
    live_exports = await _live_ids(ExportJob, export_ids)
    orphans = (
        orphan_dirs(base / "renders", live_sources)
        + orphan_dirs(base / "exports", live_exports)
    )
    if not orphans:
        return {"orphans": 0, "removed": 0, "pending": 0}
    result = await asyncio.to_thread(remove_paths, [str(p) for p in orphans], data_dir=base)
    if result.failed:
        record_pending(result.failed, reason="orphan_sweep", data_dir=base)
    log.info("orphan_dir_sweep", orphans=len(orphans), removed=len(result.removed),
             pending=len(result.failed))
    return {"orphans": len(orphans), "removed": len(result.removed), "pending": len(result.failed)}


async def retry_deletion_ledger_cron(ctx: dict[str, Any]) -> dict[str, Any]:
    if ctx.get("redis") is None:
        # Not a real worker (unit tests call the startup hook with {}).
        return {}
    ledger = await asyncio.to_thread(retry_ledger)
    try:
        orphans = await sweep_orphan_dirs()
    except Exception as e:  # noqa: BLE001
        log.warning("orphan_dir_sweep_failed", error_type=type(e).__name__)
        orphans = {}
    return {"ledger": ledger, "orphans": orphans}


__all__ = ["retry_deletion_ledger_cron", "sweep_orphan_dirs"]
