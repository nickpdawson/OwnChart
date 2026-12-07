"""PDF render + OCR run off the request path and off the event loop (#21).

Covers:
  - POST /api/sources/pdf persists the source, queues `render_pdf_source`
    and returns 201 without rendering or OCR'ing anything inline.
  - The upload stamps upload-audit headers and still rejects oversized
    (413) and non-PDF (422) bodies with the audit echo.
  - The worker job runs render + OCR in a thread: a heartbeat coroutine
    keeps ticking while a deliberately blocking render runs.
  - The job writes record-scoped page anchors, OCR text, the 200-page
    truncation metadata, and the pdf → fax_pdf refinement.
  - Failures store an exception class name only and remove partial renders.
  - Claim / skip rules make retries and duplicate jobs safe, and worker
    startup requeues stranded renders.
  - extract-facts refuses a PDF whose pages are not rendered yet.

No Postgres: sessions are in-memory fakes that answer the handful of
queries these paths issue.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import pymupdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from ownchart.core.db import get_session
from ownchart.extract import ocr as ocr_extract
from ownchart.ingest import limits, storage
from ownchart.ingest import pdf as pdf_ingest
from ownchart.models.evidence_anchor import EvidenceAnchor
from ownchart.models.source_document import SourceDocument
from ownchart.routes import sources as sources_route
from ownchart.tests.conftest import authed_client
from ownchart.workers import pdf_render_job, vision_extract_job

_AUDIT_HEADERS = {"X-Client-Batch-Id": "batch-21", "X-Client-Item-Id": "item-3"}


# ---------------------------------------------------------------------------
# Fixtures and fakes


def _make_pdf(pages: int, *, with_text: bool = True) -> bytes:
    doc = pymupdf.open()  # type: ignore[no-untyped-call]
    for i in range(pages):
        page = doc.new_page()
        if with_text:
            page.insert_text((72, 72), f"Synthetic page {i + 1}")
    out: bytes = doc.tobytes()  # type: ignore[no-untyped-call]
    doc.close()  # type: ignore[no-untyped-call]
    return out


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class FakeDb:
    """Minimal AsyncSession stand-in.

    Selects on EvidenceAnchor return the anchors added so far for the
    source; any other select returns the configured SourceDocument rows.
    Commit/rollback/flush are recorded, not executed.
    """

    def __init__(self, sources: list[SourceDocument] | None = None) -> None:
        self.sources = list(sources or [])
        self.added: list[Any] = []
        self.deleted: list[Any] = []
        self.commits = 0
        self.rollbacks = 0

    def _entity(self, stmt: Any) -> Any:
        try:
            return stmt.column_descriptions[0]["entity"]
        except Exception:  # noqa: BLE001
            return None

    async def execute(self, stmt: Any) -> _Result:
        if self._entity(stmt) is EvidenceAnchor:
            return _Result([a for a in self.added if isinstance(a, EvidenceAnchor)
                            and a not in self.deleted])
        return _Result(self.sources)

    async def get(self, model: Any, key: Any) -> Any:
        for s in self.sources:
            if s.id == key:
                return s
        return None

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        if isinstance(obj, SourceDocument):
            self.sources.append(obj)

    async def delete(self, obj: Any) -> None:
        self.deleted.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def refresh(self, obj: Any) -> None:
        return None


def _install_sessions(monkeypatch: pytest.MonkeyPatch, db: FakeDb) -> None:
    @asynccontextmanager
    async def _session_local() -> AsyncIterator[FakeDb]:
        yield db

    monkeypatch.setattr(pdf_render_job, "SessionLocal", _session_local)


def _source(tmp_path: Path, blob: bytes | None, *, status: str | None = "pending",
            source_type: str = "pdf") -> SourceDocument:
    blob_path = tmp_path / "blob.pdf"
    if blob is not None:
        blob_path.write_bytes(blob)
    meta: dict[str, Any] = {"size_bytes": len(blob or b"")}
    if status is not None:
        meta[pdf_ingest.RENDER_STATUS_KEY] = status
    return SourceDocument(
        id=uuid.uuid4(),
        owner_user_id=uuid.uuid4(),
        person_record_id=uuid.uuid4(),
        source_type=source_type,
        original_filename="scan.pdf",
        storage_uri=str(blob_path),
        hash="sha256:x",
        mime_type="application/pdf",
        acquired_at=datetime.now(UTC),
        source_system="patient_upload",
        raw_metadata=meta,
    )


@pytest.fixture
def renders_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root: Path = tmp_path / "renders"
    monkeypatch.setattr(pdf_ingest, "_renders_dir", lambda sid: root / sid)
    return root


@pytest.fixture
def no_inline_render(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any render or OCR call fails the test: the request path must not
    touch them."""
    def _boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("render/OCR ran inside the request")

    monkeypatch.setattr(pdf_ingest, "render_pdf", _boom)
    monkeypatch.setattr(pdf_ingest, "run_pdf_pipeline", _boom)
    monkeypatch.setattr(ocr_extract, "ocr_pages", _boom)


class _Blob:
    storage_uri = "/data/blobs/ab/abcdef.pdf"
    sha256 = "abcdef"
    already_existed = False
    size_bytes = 1234


@pytest.fixture
def upload_client(
    app_fixture: FastAPI, monkeypatch: pytest.MonkeyPatch, no_inline_render: None,
) -> tuple[TestClient, FakeDb]:
    db = FakeDb()

    async def _write_blob(stream: AsyncIterator[bytes], suffix: str) -> _Blob:
        async for _ in stream:
            pass
        return _Blob()

    monkeypatch.setattr(storage, "write_blob", _write_blob)

    async def _db_dep() -> AsyncIterator[FakeDb]:
        yield db

    app_fixture.dependency_overrides[get_session] = _db_dep
    client = authed_client(app_fixture, role="caregiver")
    return client, db


# ---------------------------------------------------------------------------
# Upload route


def test_upload_returns_201_pending_and_queues_job(
    upload_client: tuple[TestClient, FakeDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = upload_client
    queued: list[str] = []

    async def _enqueue(source_id: str) -> str:
        queued.append(source_id)
        return "arq-1"

    monkeypatch.setattr(sources_route, "enqueue_pdf_render", _enqueue)

    started = time.monotonic()
    resp = client.post(
        "/api/sources/pdf",
        files={"file": ("scan.pdf", _make_pdf(3), "application/pdf")},
        data={"source_label": "Clinic fax"},
        headers=_AUDIT_HEADERS,
    )
    elapsed = time.monotonic() - started

    assert resp.status_code == 201, resp.text
    body = resp.json()
    # Wire contract kept: SourceDetail with an id the web uploader reads.
    assert body["id"]
    assert body["source_type"] == "pdf"
    assert body["source_label"] == "Clinic fax"
    assert body["has_gps"] is False
    assert body["pdf_render_status"] == "pending"
    meta = body["raw_metadata"]
    assert meta[pdf_ingest.RENDER_STATUS_KEY] == "pending"
    assert meta["size_bytes"] == 1234
    assert "page_renders" not in meta
    assert meta["upload_audit"] == {"client_batch_id": "batch-21", "client_item_id": "item-3"}
    # Committed before queueing, queued exactly once with the new id.
    assert db.commits >= 1
    assert queued == [body["id"]]
    assert elapsed < 5
    # Record scope stamped from the auth context.
    src = db.sources[0]
    assert src.person_record_id is not None


def test_upload_falls_back_to_background_task_when_queue_down(
    upload_client: tuple[TestClient, FakeDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _db = upload_client
    ran: list[str] = []

    async def _enqueue_down(source_id: str) -> str:
        raise ConnectionError("redis unreachable")

    async def _render(ctx: dict[str, Any], source_id: str) -> dict[str, Any]:
        ran.append(source_id)
        return {"status": "completed"}

    monkeypatch.setattr(sources_route, "enqueue_pdf_render", _enqueue_down)
    monkeypatch.setattr(sources_route, "render_pdf_source", _render)

    resp = client.post(
        "/api/sources/pdf",
        files={"file": ("scan.pdf", _make_pdf(1), "application/pdf")},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["pdf_render_status"] == "pending"
    # TestClient runs background tasks after the response is built.
    assert ran == [body["id"]]


def test_pdf_oversized_413_echoes_audit(
    app_fixture: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    no_inline_render: None,
) -> None:
    monkeypatch.setattr(limits, "max_attachment_bytes", lambda: 512)
    client = authed_client(app_fixture, role="caregiver")
    resp = client.post(
        "/api/sources/pdf",
        files={"file": ("d.pdf", b"%PDF-1.4\n" + b"0" * 2048, "application/pdf")},
        headers=_AUDIT_HEADERS,
    )
    assert resp.status_code == 413
    body = resp.json()
    assert body["detail"]["code"] == limits.CODE_TOO_LARGE
    assert body["upload_audit"] == {"client_batch_id": "batch-21", "client_item_id": "item-3"}


def test_pdf_magic_mismatch_422_echoes_audit(app_fixture: FastAPI, no_inline_render: None) -> None:
    client = authed_client(app_fixture, role="caregiver")
    resp = client.post(
        "/api/sources/pdf",
        files={"file": ("d.pdf", b"\x89PNG\r\n\x1a\n" + b"0" * 64, "application/pdf")},
        headers=_AUDIT_HEADERS,
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["detail"]["code"] == limits.CODE_UNSUPPORTED_MEDIA
    assert body["upload_audit"] == {"client_batch_id": "batch-21", "client_item_id": "item-3"}


async def test_upload_handler_does_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    no_inline_render: None,
) -> None:
    """Drive the handler on a live loop next to a heartbeat. Rendering is
    booby-trapped (no_inline_render), so a 201 here also proves nothing
    synchronous and slow ran inline."""
    db = FakeDb()

    async def _write_blob(stream: AsyncIterator[bytes], suffix: str) -> _Blob:
        async for _ in stream:
            pass
        return _Blob()

    async def _enqueue(source_id: str) -> str:
        return "arq-1"

    monkeypatch.setattr(storage, "write_blob", _write_blob)
    monkeypatch.setattr(sources_route, "enqueue_pdf_render", _enqueue)

    from ownchart.core.auth_context import get_auth_context
    from ownchart.main import app

    ctx_holder = authed_client(app, role="caregiver")  # installs auth overrides
    del ctx_holder

    async def _db_dep() -> AsyncIterator[FakeDb]:
        yield db

    app.dependency_overrides[get_session] = _db_dep
    ticks = 0
    stop = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    hb = asyncio.create_task(_heartbeat())
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as ac:
            resp = await ac.post(
                "/api/sources/pdf",
                files={"file": ("scan.pdf", _make_pdf(2), "application/pdf")},
            )
    finally:
        stop.set()
        await hb
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_auth_context, None)
        app.dependency_overrides.clear()
    assert resp.status_code == 201
    assert resp.json()["pdf_render_status"] == "pending"
    assert ticks >= 1


# ---------------------------------------------------------------------------
# Worker job


async def test_worker_renders_in_thread_without_blocking_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(2))
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)

    real_render = pdf_ingest.render_pdf
    loop_threads: list[bool] = []

    def _slow_render(blob: bytes, source_id: str, *a: Any, **k: Any) -> pdf_ingest.PdfIngest:
        # A blocking call: if this ran on the loop thread the heartbeat
        # below could not tick at all while it slept.
        try:
            asyncio.get_running_loop()
            loop_threads.append(True)
        except RuntimeError:
            loop_threads.append(False)
        time.sleep(0.4)
        return real_render(blob, source_id, dpi=36)

    monkeypatch.setattr(pdf_ingest, "render_pdf", _slow_render)

    ticks = 0
    stop = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    hb = asyncio.create_task(_heartbeat())
    out = await pdf_render_job.render_pdf_source({}, str(src.id))
    stop.set()
    await hb

    assert out["status"] == "completed"
    assert loop_threads == [False], "render ran on the event loop thread"
    assert ticks >= 15, f"event loop stalled during render (ticks={ticks})"


async def test_worker_persists_pages_anchors_and_record_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(3))
    src.raw_metadata = {**(src.raw_metadata or {}), "upload_audit": {"client_batch_id": "b"}}
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)
    monkeypatch.setattr(ocr_extract, "ocr_pages",
                        lambda *a, **k: pytest.fail("OCR should not run on a text PDF"))

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out["status"] == "completed"
    assert out["page_count"] == 3
    meta = src.raw_metadata or {}
    assert meta[pdf_ingest.RENDER_STATUS_KEY] == "completed"
    assert meta["pdf_render_claim"] is None
    assert meta["upload_audit"] == {"client_batch_id": "b"}
    assert [p["page"] for p in meta["page_renders"]] == [1, 2, 3]
    assert all(Path(p["image_path"]).is_file() for p in meta["page_renders"])  # noqa: ASYNC240
    assert meta["any_page_has_text"] is True
    assert src.source_type == "pdf"
    anchors = [a for a in db.added if isinstance(a, EvidenceAnchor)]
    assert [a.page_number for a in anchors] == [1, 2, 3]
    assert all(a.person_record_id == src.person_record_id for a in anchors)
    assert all(a.source_document_id == src.id for a in anchors)
    assert "Synthetic page 2" in (anchors[1].text_excerpt or "")


async def test_worker_respects_page_cap_and_records_truncation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(5))
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)
    monkeypatch.setattr(pdf_ingest, "max_pdf_pages", lambda: 2)

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out["status"] == "completed"
    assert out["truncated"] is True
    meta = src.raw_metadata or {}
    assert meta["pages_truncated"] is True
    assert meta["total_page_count"] == 5
    assert meta["page_count"] == 2
    assert meta["max_pdf_pages"] == 2
    assert len(meta["page_renders"]) == 2
    assert len([a for a in db.added if isinstance(a, EvidenceAnchor)]) == 2


async def test_worker_ocrs_image_only_pdf_in_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(2, with_text=False))
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)
    on_loop: list[bool] = []

    def _ocr(paths: list[str], lang: str = "eng") -> list[ocr_extract.PageOcrResult]:
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return [
            ocr_extract.PageOcrResult(page_number=i, text=f"ocr\x00 text {i}",
                                      word_count=3, mean_confidence=90.0)
            for i, _ in enumerate(paths, start=1)
        ]

    monkeypatch.setattr(ocr_extract, "ocr_pages", _ocr)

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out["status"] == "completed"
    assert out["ocr_ran"] is True
    assert on_loop == [False], "OCR ran on the event loop thread"
    assert src.source_type == "fax_pdf"
    meta = src.raw_metadata or {}
    assert meta["ocr"]["ran"] is True
    assert meta["ocr"]["total_words"] == 6
    anchors = [a for a in db.added if isinstance(a, EvidenceAnchor)]
    assert [a.text_excerpt for a in anchors] == ["ocr text 1", "ocr text 2"]


async def test_worker_failure_is_clean_and_phi_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(2))
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)
    phi_text = "Jane Example DOB 1970-01-01 MRN 12345"

    def _explode(blob: bytes, source_id: str) -> pdf_ingest.PdfPipelineResult:
        # Leave a partial render behind, then fail with document text in
        # the message, the way a parser error can.
        (renders_dir / source_id).mkdir(parents=True)
        (renders_dir / source_id / "page-0001.png").write_bytes(b"x")
        raise RuntimeError(phi_text)

    monkeypatch.setattr(pdf_ingest, "run_pdf_pipeline", _explode)

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out == {"status": "failed", "error": "RuntimeError"}
    meta = src.raw_metadata or {}
    assert meta[pdf_ingest.RENDER_STATUS_KEY] == "failed"
    assert meta["pdf_render_error"] == "RuntimeError"
    assert phi_text not in repr(meta)
    assert not (renders_dir / str(src.id)).exists()
    assert not [a for a in db.added if isinstance(a, EvidenceAnchor)]


async def test_worker_missing_blob_fails_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    src = _source(tmp_path, None)
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out["status"] == "failed"
    assert (src.raw_metadata or {})[pdf_ingest.RENDER_STATUS_KEY] == "failed"
    assert (src.raw_metadata or {})["pdf_render_error"] == "FileNotFoundError"


@pytest.mark.parametrize("status", ["completed", "failed", "rendering", None])
async def test_worker_skips_unless_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
    status: str | None,
) -> None:
    src = _source(tmp_path, _make_pdf(1), status=status)
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)
    monkeypatch.setattr(pdf_ingest, "run_pdf_pipeline",
                        lambda *a, **k: pytest.fail("rendered a source it did not claim"))

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out["status"] == "skipped"
    assert (src.raw_metadata or {}).get(pdf_ingest.RENDER_STATUS_KEY) == status


async def test_worker_skips_non_pdf_and_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(1), source_type="photo")
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)
    assert (await pdf_render_job.render_pdf_source({}, str(src.id)))["status"] == "skipped"

    _install_sessions(monkeypatch, FakeDb([]))
    assert (await pdf_render_job.render_pdf_source({}, str(uuid.uuid4())))["status"] == "missing"


async def test_worker_drops_results_when_claim_lost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    """A second copy re-claimed the row while this one rendered: this copy
    must not write anchors over the other's."""
    src = _source(tmp_path, _make_pdf(1))
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)
    real = pdf_ingest.run_pdf_pipeline

    def _render_then_lose_claim(blob: bytes, source_id: str) -> pdf_ingest.PdfPipelineResult:
        res = real(blob, source_id)
        src.raw_metadata = {**(src.raw_metadata or {}), "pdf_render_claim": "someone-else"}
        return res

    monkeypatch.setattr(pdf_ingest, "run_pdf_pipeline", _render_then_lose_claim)

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out["status"] == "superseded"
    assert not [a for a in db.added if isinstance(a, EvidenceAnchor)]
    assert (src.raw_metadata or {})[pdf_ingest.RENDER_STATUS_KEY] == "rendering"


async def test_rerun_replaces_anchors_instead_of_duplicating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(2))
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)

    assert (await pdf_render_job.render_pdf_source({}, str(src.id)))["status"] == "completed"
    # Recovery put it back to pending (e.g. worker died after commit was
    # sent but before the job result was stored).
    src.raw_metadata = {**(src.raw_metadata or {}), pdf_ingest.RENDER_STATUS_KEY: "pending"}
    assert (await pdf_render_job.render_pdf_source({}, str(src.id)))["status"] == "completed"

    live = [a for a in db.added if isinstance(a, EvidenceAnchor) and a not in db.deleted]
    assert sorted(a.page_number or 0 for a in live) == [1, 2]


async def test_process_pdf_source_runs_pipeline_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    renders_dir: Path,
) -> None:
    """The FHIR-attachment path still renders inline in its sync request,
    so the shared helper itself must keep render + OCR off the loop."""
    src = _source(tmp_path, _make_pdf(1, with_text=False), status=None)
    db = FakeDb([src])
    seen: list[bool] = []

    def _ocr(paths: list[str], lang: str = "eng") -> list[ocr_extract.PageOcrResult]:
        try:
            asyncio.get_running_loop()
            seen.append(True)
        except RuntimeError:
            seen.append(False)
        time.sleep(0.2)
        return [ocr_extract.PageOcrResult(page_number=1, text="t", word_count=1,
                                          mean_confidence=None)]

    monkeypatch.setattr(ocr_extract, "ocr_pages", _ocr)
    ticks = 0
    stop = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    hb = asyncio.create_task(_heartbeat())
    stats = await pdf_ingest.process_pdf_source(
        cast(AsyncSession, db), src, _make_pdf(1, with_text=False), refine_source_type=True,
    )
    stop.set()
    await hb

    assert seen == [False]
    assert ticks >= 8
    assert stats["ocr_ran"] is True
    assert (src.raw_metadata or {})[pdf_ingest.RENDER_STATUS_KEY] == "completed"


# ---------------------------------------------------------------------------
# Startup recovery + worker registration


class _Pool:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...]]] = []

    async def enqueue_job(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.jobs.append((name, args))
        return None


async def test_startup_recovery_requeues_stranded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = _source(tmp_path, b"%PDF", status="pending")
    stuck = _source(tmp_path, b"%PDF", status="rendering")
    stuck.raw_metadata = {**(stuck.raw_metadata or {}), "pdf_render_claim": "dead"}
    db = FakeDb([pending, stuck])
    _install_sessions(monkeypatch, db)
    pool = _Pool()

    n = await pdf_render_job.reenqueue_stranded_pdf_renders({"redis": pool})

    assert n == 2
    assert db.commits == 1
    assert (stuck.raw_metadata or {})[pdf_ingest.RENDER_STATUS_KEY] == "pending"
    assert (stuck.raw_metadata or {})["pdf_render_claim"] is None
    assert sorted(a[0] for _, a in pool.jobs) == sorted([str(pending.id), str(stuck.id)])
    assert {name for name, _ in pool.jobs} == {pdf_render_job.TASK_NAME}


async def test_startup_recovery_without_pool_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await pdf_render_job.reenqueue_stranded_pdf_renders({}) == 0


def test_recovery_query_filters_pdf_in_flight() -> None:
    """Pin the SQL: only pdf/fax_pdf rows whose status is pending/rendering."""
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql

    status_col = SourceDocument.raw_metadata[pdf_ingest.RENDER_STATUS_KEY].astext
    stmt = (
        select(SourceDocument)
        .where(SourceDocument.source_type.in_(pdf_render_job.PDF_SOURCE_TYPES))
        .where(status_col.in_(pdf_ingest.RENDER_IN_FLIGHT))
    )
    sql = str(stmt.compile(dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
                           compile_kwargs={"literal_binds": True}))
    assert "raw_metadata ->> 'pdf_render_status'" in sql
    assert "'pending'" in sql and "'rendering'" in sql
    assert "'fax_pdf'" in sql


def test_worker_settings_register_job_and_recovery() -> None:
    ws = vision_extract_job.WorkerSettings
    assert pdf_render_job.render_pdf_source in ws.functions
    assert ws.on_startup is vision_extract_job._on_startup


async def test_on_startup_runs_both_recoveries_even_if_one_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def _vision(ctx: dict[str, Any]) -> None:
        calls.append("vision")
        raise RuntimeError("db down")

    async def _pdf(ctx: dict[str, Any]) -> int:
        calls.append("pdf")
        return 0

    monkeypatch.setattr(vision_extract_job, "_reenqueue_stranded_jobs", _vision)
    monkeypatch.setattr(vision_extract_job, "reenqueue_stranded_pdf_renders", _pdf)
    await vision_extract_job._on_startup({})
    assert calls == ["vision", "pdf"]


# ---------------------------------------------------------------------------
# Read + extract-facts surfaces


def _client_with_source(
    app_fixture: FastAPI, monkeypatch: pytest.MonkeyPatch, src: SourceDocument,
) -> tuple[TestClient, FakeDb]:
    db = FakeDb([src])

    async def _db_dep() -> AsyncIterator[FakeDb]:
        yield db

    app_fixture.dependency_overrides[get_session] = _db_dep
    client = authed_client(app_fixture, role="caregiver",
                           active_record_id=src.person_record_id)
    monkeypatch.setattr(sources_route, "require_phi_consent", lambda user: None)
    return client, db


@pytest.mark.parametrize("status", ["pending", "rendering", "failed"])
def test_extract_facts_refuses_unrendered_pdf(
    app_fixture: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: str | None,
) -> None:
    src = _source(tmp_path, b"%PDF", status=status)
    client, db = _client_with_source(app_fixture, monkeypatch, src)
    monkeypatch.setattr(sources_route, "enqueue_extraction_job",
                        lambda *a: pytest.fail("vision job queued on unrendered PDF"))

    resp = client.post(f"/api/sources/{src.id}/extract-facts", json={})

    assert resp.status_code == 409
    assert isinstance(resp.json()["detail"], str)
    assert db.commits == 0


def test_extract_facts_cross_record_still_404(
    app_fixture: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    src = _source(tmp_path, b"%PDF", status="pending")
    db = FakeDb([src])

    async def _db_dep() -> AsyncIterator[FakeDb]:
        yield db

    app_fixture.dependency_overrides[get_session] = _db_dep
    client = authed_client(app_fixture, role="caregiver")  # different record
    monkeypatch.setattr(sources_route, "require_phi_consent", lambda user: None)
    resp = client.post(f"/api/sources/{src.id}/extract-facts", json={})
    assert resp.status_code == 404


def test_get_source_exposes_render_status(
    app_fixture: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    src = _source(tmp_path, b"%PDF", status="rendering")
    client, _ = _client_with_source(app_fixture, monkeypatch, src)
    resp = client.get(f"/api/sources/{src.id}")
    assert resp.status_code == 200
    assert resp.json()["pdf_render_status"] == "rendering"


def test_get_source_legacy_pdf_has_no_render_status(
    app_fixture: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    src = _source(tmp_path, b"%PDF", status=None)
    client, _ = _client_with_source(app_fixture, monkeypatch, src)
    resp = client.get(f"/api/sources/{src.id}")
    assert resp.status_code == 200
    assert resp.json()["pdf_render_status"] is None


# ---------------------------------------------------------------------------
# Review follow-ups: retry cap, cancellation, stale sweep, page pixel cap


async def test_claim_refuses_source_past_attempt_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(1))
    src.raw_metadata = {
        **(src.raw_metadata or {}),
        "pdf_render_attempts": pdf_render_job.MAX_RENDER_ATTEMPTS,
    }
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)

    def _no_render(*a: Any, **k: Any) -> Any:
        pytest.fail("rendered a source past its attempt cap")

    monkeypatch.setattr(pdf_ingest, "run_pdf_pipeline", _no_render)

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out == {"status": "failed", "error": pdf_render_job.ABANDONED}
    assert (src.raw_metadata or {})[pdf_ingest.RENDER_STATUS_KEY] == "failed"


async def test_cancelled_job_returns_row_to_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders_dir: Path,
) -> None:
    """A deploy's graceful shutdown or arq's job_timeout cancels the job.
    The row goes back to "pending" for arq's re-run, keeping its attempt
    count, instead of sitting in "rendering" or failing for good."""
    src = _source(tmp_path, _make_pdf(1))
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)

    def _slow(blob: bytes, source_id: str) -> pdf_ingest.PdfPipelineResult:
        time.sleep(0.5)
        raise AssertionError("unreachable: the job was cancelled")

    monkeypatch.setattr(pdf_ingest, "run_pdf_pipeline", _slow)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(pdf_render_job.render_pdf_source({}, str(src.id)), 0.1)

    meta = src.raw_metadata or {}
    assert meta[pdf_ingest.RENDER_STATUS_KEY] == "pending"
    assert meta["pdf_render_claim"] is None
    assert meta["pdf_render_attempts"] == 1
    await asyncio.sleep(0.6)  # let the orphaned render thread finish

    # A second cancellation uses the last attempt; the third claim abandons.
    monkeypatch.setattr(pdf_ingest, "run_pdf_pipeline", _slow)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(pdf_render_job.render_pdf_source({}, str(src.id)), 0.1)
    await asyncio.sleep(0.6)
    out = await pdf_render_job.render_pdf_source({}, str(src.id))
    assert out == {"status": "failed", "error": pdf_render_job.ABANDONED}


async def test_failure_after_claim_lost_keeps_other_runs_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders_dir: Path,
) -> None:
    src = _source(tmp_path, _make_pdf(1))
    db = FakeDb([src])
    _install_sessions(monkeypatch, db)
    other_png = renders_dir / str(src.id) / "page-0001.png"

    def _lose_claim_then_fail(blob: bytes, source_id: str) -> pdf_ingest.PdfPipelineResult:
        other_png.parent.mkdir(parents=True)
        other_png.write_bytes(b"winner")
        src.raw_metadata = {**(src.raw_metadata or {}), "pdf_render_claim": "winner"}
        raise RuntimeError("boom")

    monkeypatch.setattr(pdf_ingest, "run_pdf_pipeline", _lose_claim_then_fail)

    out = await pdf_render_job.render_pdf_source({}, str(src.id))

    assert out["status"] == "failed"
    assert other_png.is_file()
    assert (src.raw_metadata or {})[pdf_ingest.RENDER_STATUS_KEY] == "rendering"


async def test_startup_recovery_abandons_source_that_keeps_killing_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders_dir: Path,
) -> None:
    poison = _source(tmp_path, b"%PDF", status="rendering")
    poison.raw_metadata = {
        **(poison.raw_metadata or {}),
        "pdf_render_attempts": pdf_render_job.MAX_RENDER_ATTEMPTS,
        "pdf_render_claim": "dead",
    }
    (renders_dir / str(poison.id)).mkdir(parents=True)
    retry = _source(tmp_path, b"%PDF", status="rendering")
    retry.raw_metadata = {**(retry.raw_metadata or {}), "pdf_render_attempts": 1}
    db = FakeDb([poison, retry])
    _install_sessions(monkeypatch, db)
    pool = _Pool()

    n = await pdf_render_job.reenqueue_stranded_pdf_renders({"redis": pool})

    assert n == 1
    assert [a[0] for _, a in pool.jobs] == [str(retry.id)]
    pmeta = poison.raw_metadata or {}
    assert pmeta[pdf_ingest.RENDER_STATUS_KEY] == "failed"
    assert pmeta["pdf_render_error"] == pdf_render_job.ABANDONED
    assert not (renders_dir / str(poison.id)).exists()
    assert (retry.raw_metadata or {})[pdf_ingest.RENDER_STATUS_KEY] == "pending"


async def test_sweep_only_takes_stale_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders_dir: Path,
) -> None:
    from datetime import timedelta

    now = datetime.now(UTC)
    fresh_pending = _source(tmp_path, b"%PDF", status="pending")
    old_pending = _source(tmp_path, b"%PDF", status="pending")
    old_pending.acquired_at = now - timedelta(hours=1)
    live_render = _source(tmp_path, b"%PDF", status="rendering")
    live_render.raw_metadata = {
        **(live_render.raw_metadata or {}),
        "pdf_render_started_at": (now - timedelta(minutes=30)).isoformat(),
        "pdf_render_attempts": 1,
        "pdf_render_claim": "live",
    }
    dead_render = _source(tmp_path, b"%PDF", status="rendering")
    dead_render.raw_metadata = {
        **(dead_render.raw_metadata or {}),
        "pdf_render_started_at": (now - timedelta(hours=5)).isoformat(),
        "pdf_render_attempts": 1,
        "pdf_render_claim": "dead",
    }
    db = FakeDb([fresh_pending, old_pending, live_render, dead_render])
    _install_sessions(monkeypatch, db)
    pool = _Pool()

    n = await pdf_render_job.sweep_stale_pdf_renders_cron({"redis": pool})

    assert n == 2
    assert sorted(a[0] for _, a in pool.jobs) == sorted([str(old_pending.id), str(dead_render.id)])
    assert (live_render.raw_metadata or {})["pdf_render_claim"] == "live"
    assert (dead_render.raw_metadata or {})[pdf_ingest.RENDER_STATUS_KEY] == "pending"


def test_rendering_stale_window_exceeds_job_timeout() -> None:
    ws = vision_extract_job.WorkerSettings
    assert pdf_render_job.RENDERING_STALE_AFTER.total_seconds() > ws.job_timeout
    names = {getattr(c.coroutine, "__name__", "") for c in ws.cron_jobs}
    assert "sweep_stale_pdf_renders_cron" in names


def test_render_pdf_downscales_oversized_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders_dir: Path,
) -> None:
    monkeypatch.setattr(pdf_ingest, "MAX_PAGE_PIXELS", 1_000_000)
    doc = pymupdf.open()  # type: ignore[no-untyped-call]
    doc.new_page(width=2000, height=2000)
    doc.new_page()  # A4 default (~0.5 MP at 72 dpi) stays under the cap
    blob: bytes = doc.tobytes()  # type: ignore[no-untyped-call]
    doc.close()  # type: ignore[no-untyped-call]

    out = pdf_ingest.render_pdf(blob, "src-huge", dpi=72)

    assert out.pdf_metadata["pages_downscaled"] == [1]
    pix = pymupdf.Pixmap(out.pages[0].image_path)  # type: ignore[no-untyped-call]
    assert pix.width * pix.height <= 1_000_000 * 1.01
