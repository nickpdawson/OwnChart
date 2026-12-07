"""Run state for an export job, kept in ``ExportJob.filters["_job"]``.

``export_jobs`` has no column for progress, attempts or the worker's
claim, and #26 ships without a migration. The run state lives under one
reserved key in the existing ``filters`` JSONB. ``user_filters`` strips
it before the filters reach the snapshot builder, the audit log or an
API response, so the request envelope those see is unchanged.

Keys:
  stage            queued | snapshot | rendering | completed | failed
  items_done       files written so far
  items_total      files this job produces
  bytes_written    bytes on disk so far, all files together
  attempts         runs claimed so far (bounded; see workers/export_job.py)
  claim            hex token of the run that owns the row, or absent
  heartbeat_at     ISO time of the owner's last checkpoint
  error_code       stable failure code (class name), never record text
  demo_session_id  demo visitor that requested it (demo mode only)
"""

from __future__ import annotations

from typing import Any

RUN_KEY = "_job"

STAGE_QUEUED = "queued"
STAGE_SNAPSHOT = "snapshot"
STAGE_RENDERING = "rendering"
STAGE_COMPLETED = "completed"
STAGE_FAILED = "failed"


def run_state(filters: dict[str, Any] | None) -> dict[str, Any]:
    value = (filters or {}).get(RUN_KEY)
    return dict(value) if isinstance(value, dict) else {}


def user_filters(filters: dict[str, Any] | None) -> dict[str, Any] | None:
    """The request's filter envelope without the run state. None stays
    None (pre-Section-D jobs mean "full record")."""
    if filters is None:
        return None
    out = {k: v for k, v in filters.items() if k != RUN_KEY}
    # A job created with filters=None carries only the run key.
    return out or None


def with_run_state(filters: dict[str, Any] | None, **changes: Any) -> dict[str, Any]:
    """New filters dict with ``changes`` merged into the run state.
    Keys set to None are removed. Returns a fresh dict so SQLAlchemy
    sees the JSONB change."""
    out = dict(filters or {})
    state = run_state(filters)
    for key, value in changes.items():
        if value is None:
            state.pop(key, None)
        else:
            state[key] = value
    out[RUN_KEY] = state
    return out


def progress_pct(status: str, state: dict[str, Any]) -> int:
    """Coarse, honest progress: 0 while queued, 5 while the snapshot is
    read, then 10-95 by files written, 100 when complete."""
    if status == "completed":
        return 100
    if status == "pending":
        return 0
    if status == "failed":
        total = int(state.get("items_total") or 0)
        done = int(state.get("items_done") or 0)
        return 10 + (85 * done) // total if total else 0
    stage = state.get("stage")
    if stage == STAGE_RENDERING:
        total = int(state.get("items_total") or 0)
        done = int(state.get("items_done") or 0)
        return 10 + (85 * done) // total if total else 10
    return 5


__all__ = [
    "RUN_KEY",
    "STAGE_COMPLETED",
    "STAGE_FAILED",
    "STAGE_QUEUED",
    "STAGE_RENDERING",
    "STAGE_SNAPSHOT",
    "progress_pct",
    "run_state",
    "user_filters",
    "with_run_state",
]
