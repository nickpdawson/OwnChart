"""PDF ingest lane.

Three things this module does:
  - text-layer extraction via PyMuPDF (fast, exact, when the PDF has selectable text)
  - per-page PNG render under {DATA_DIR}/renders/{source_id}/page-NNNN.png
  - the all-in-one `process_pdf_source` helper that ties render + per-page
    EvidenceAnchor creation + Tesseract OCR fallback together. The
    `render_pdf_source` worker job (patient uploads) and the FHIR sync
    (DocumentReference PDF attachments) use it.

PyMuPDF rendering and Tesseract are synchronous and can take minutes on a
large scan. They always run in a worker thread (`asyncio.to_thread`) so no
caller, api or arq worker, stalls its event loop on them (#21).
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pymupdf
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import get_settings
from ..core.logger import get_logger
from ..extract import ocr as ocr_extract
from ..models.evidence_anchor import EvidenceAnchor
from ..models.source_document import SourceDocument
from .limits import max_pdf_pages
from .text_sanitize import strip_nul

log = get_logger("ownchart.ingest.pdf")

# Lifecycle of page render + OCR, kept in `raw_metadata["pdf_render_status"]`.
# Patient uploads start at "pending"; the worker claims a row by moving it to
# "rendering" and ends at "completed" or "failed". Sources rendered before
# #21 (inline in the request) carry no status and count as rendered.
RENDER_STATUS_KEY = "pdf_render_status"
RENDER_PENDING = "pending"
RENDER_RUNNING = "rendering"
RENDER_COMPLETED = "completed"
RENDER_FAILED = "failed"
RENDER_IN_FLIGHT = (RENDER_PENDING, RENDER_RUNNING)

# A letter page at 200 dpi is about 3.7 MP. A PDF can declare a page many
# metres wide, and rendering that at full dpi allocates gigabytes. Pages
# over this budget are rendered at a lower zoom and listed in
# `pages_downscaled` so the metadata says which pages lost resolution.
MAX_PAGE_PIXELS = 40_000_000


@dataclass
class PageRender:
    page_number: int           # 1-indexed
    image_path: str            # absolute filesystem path to PNG
    text_layer: str | None     # selectable text from the PDF, if any
    has_text_layer: bool


@dataclass
class PdfIngest:
    page_count: int                        # pages actually rendered (== len(pages))
    pages: list[PageRender] = field(default_factory=list)
    pdf_metadata: dict[str, object] = field(default_factory=dict)
    total_page_count: int = 0              # pages in the source PDF (>= page_count)
    truncated: bool = False                # True when total_page_count > cap


def _renders_dir(source_id: str) -> Path:
    return get_settings().data_dir / "renders" / source_id


def discard_renders(source_id: str) -> None:
    """Delete a source's page PNGs, e.g. after a failed render left a
    partial set on disk. Missing directory is fine."""
    shutil.rmtree(_renders_dir(source_id), ignore_errors=True)


@dataclass
class PdfPipelineResult:
    """Output of the CPU-bound half of the pipeline (render + OCR)."""

    ingest: PdfIngest
    ocr_results: list[ocr_extract.PageOcrResult] | None  # None = OCR not needed


def run_pdf_pipeline(blob_bytes: bytes, source_id: str) -> PdfPipelineResult:
    """Render pages, then OCR them when no page has a text layer.

    Synchronous and slow by design: call it through `asyncio.to_thread`,
    never directly from a coroutine.
    """
    ingest = render_pdf(blob_bytes, source_id)
    ocr_results = None
    if not ingest.pdf_metadata.get("any_page_has_text"):
        ocr_results = ocr_extract.ocr_pages([p.image_path for p in ingest.pages])
    return PdfPipelineResult(ingest=ingest, ocr_results=ocr_results)


def render_pdf(
    blob_bytes: bytes,
    source_id: str,
    dpi: int = 200,
    max_pages: int | None = None,
) -> PdfIngest:
    """Render up to ``max_pages`` pages of a PDF to PNG and capture text layers.

    Args:
      blob_bytes: full PDF bytes
      source_id: SourceDocument.id (str) — used as the renders subdirectory
      dpi: render DPI; 200 is a good fax-readable default
      max_pages: hard cap on pages rendered/OCR'd (P0-5). Defaults to
        ``ingest.max_pdf_pages`` from config. A PDF with more pages is rendered
        up to the cap and marked truncated so provenance stays honest — we
        never silently claim to have read pages we skipped.
    """
    cap = max_pdf_pages() if max_pages is None else max_pages
    out_dir = _renders_dir(source_id)
    out_dir.mkdir(parents=True, exist_ok=True)

    doc = pymupdf.open(stream=blob_bytes, filetype="pdf")
    try:
        total_pages = doc.page_count
        truncated = total_pages > cap
        zoom = dpi / 72.0
        matrix = pymupdf.Matrix(zoom, zoom)
        pages: list[PageRender] = []
        downscaled: list[int] = []
        for i, page in enumerate(doc, start=1):
            if i > cap:
                break
            png_path = out_dir / f"page-{i:04d}.png"
            page_matrix = matrix
            area_pt = float(page.rect.width) * float(page.rect.height)
            if area_pt > 0 and area_pt * zoom * zoom > MAX_PAGE_PIXELS:
                small = (MAX_PAGE_PIXELS / area_pt) ** 0.5
                page_matrix = pymupdf.Matrix(small, small)  # type: ignore[no-untyped-call]
                downscaled.append(i)
            pix = page.get_pixmap(matrix=page_matrix, alpha=False)
            pix.save(png_path)
            # PDF text layers can carry embedded NUL bytes; Postgres
            # text/jsonb rejects them (asyncpg UntranslatableCharacterError)
            # and rolls back the whole sync. Strip here at the source so
            # every downstream sink (EvidenceAnchor.text_excerpt,
            # raw_metadata) is NUL-free.
            text = strip_nul(page.get_text("text") or "")
            text = text.strip()
            pages.append(
                PageRender(
                    page_number=i,
                    image_path=str(png_path),
                    text_layer=text or None,
                    has_text_layer=bool(text),
                )
            )
        # PDF metadata (title/author/creator/producer) is attacker- or
        # scanner-controlled and can carry embedded NUL bytes; sanitize
        # every value before it lands in raw_metadata JSONB.
        meta = {
            "page_count": len(pages),
            "total_page_count": total_pages,
            "pages_truncated": truncated,
            "max_pdf_pages": cap,
            "title": strip_nul(doc.metadata.get("title")) if doc.metadata else None,
            "author": strip_nul(doc.metadata.get("author")) if doc.metadata else None,
            "creator": strip_nul(doc.metadata.get("creator")) if doc.metadata else None,
            "producer": strip_nul(doc.metadata.get("producer")) if doc.metadata else None,
            "any_page_has_text": any(p.has_text_layer for p in pages),
        }
        if downscaled:
            meta["pages_downscaled"] = downscaled
        log.info(
            "pdf_rendered",
            source_id=source_id,
            page_count=len(pages),
            total_page_count=total_pages,
            truncated=truncated,
            any_text=meta["any_page_has_text"],
        )
        return PdfIngest(
            page_count=len(pages),
            pages=pages,
            pdf_metadata=meta,
            total_page_count=total_pages,
            truncated=truncated,
        )
    finally:
        doc.close()


async def process_pdf_source(
    db: AsyncSession,
    src: SourceDocument,
    raw_bytes: bytes,
    *,
    refine_source_type: bool = False,
) -> dict[str, Any]:
    """Run the standard PDF pipeline for an existing SourceDocument.

    Render + OCR run in a worker thread; the anchor and metadata writes
    run on the caller's session. See `apply_pdf_pipeline_result`.
    """
    result = await asyncio.to_thread(run_pdf_pipeline, raw_bytes, str(src.id))
    return await apply_pdf_pipeline_result(
        db, src, result, refine_source_type=refine_source_type,
    )


async def apply_pdf_pipeline_result(
    db: AsyncSession,
    src: SourceDocument,
    result: PdfPipelineResult,
    *,
    refine_source_type: bool = False,
) -> dict[str, Any]:
    """Write a finished render + OCR pass onto a SourceDocument.

    1. Create one `pdf_page` EvidenceAnchor per rendered page (replacing
       any earlier set, so a rerun never duplicates).
    2. Backfill `EvidenceAnchor.text_excerpt` from OCR when it ran.
    3. Update `src.raw_metadata` with page_renders, truncation, the OCR
       summary and `pdf_render_status = "completed"`.

    `refine_source_type=True` lets a caller flip 'pdf' → 'fax_pdf' when the
    rendered PDF turns out to be image-only.

    Returns a small dict of stats for surfacing back to the caller.
    """
    ingest = result.ingest

    if (
        refine_source_type
        and not ingest.pdf_metadata.get("any_page_has_text")
        and src.source_type == "pdf"
    ):
        src.source_type = "fax_pdf"

    existing_q = await db.execute(
        select(EvidenceAnchor).where(
            EvidenceAnchor.source_document_id == src.id,
            EvidenceAnchor.anchor_type == "pdf_page",
        )
    )
    for old in existing_q.scalars().all():
        await db.delete(old)

    page_anchors: list[EvidenceAnchor] = []
    for p in ingest.pages:
        anchor = EvidenceAnchor(
            source_document_id=src.id,
            # M02 perimeter (Batch 2c): denormalize record scope
            # from the parent SourceDocument so retrieval can filter
            # without traversing the anchor chain at every read.
            person_record_id=src.person_record_id,
            anchor_type="pdf_page",
            page_number=p.page_number,
            text_excerpt=(p.text_layer or None) and p.text_layer[:2000],
        )
        db.add(anchor)
        page_anchors.append(anchor)
    await db.flush()

    ocr_summary: dict[str, Any] = {"ran": False}
    if result.ocr_results is not None:
        results = result.ocr_results
        anchor_by_page = {a.page_number: a for a in page_anchors}
        for r in results:
            anchor = anchor_by_page.get(r.page_number)
            if anchor and r.text:
                anchor.text_excerpt = strip_nul(r.text)[:2000]
        confs = [r.mean_confidence for r in results if r.mean_confidence is not None]
        ocr_summary = {
            "ran": True,
            "page_count": len(results),
            "total_words": sum(r.word_count for r in results),
            "mean_confidence": (sum(confs) / len(confs)) if confs else None,
        }

    meta = dict(src.raw_metadata or {})
    meta.update(ingest.pdf_metadata)
    meta["page_renders"] = [
        {"page": p.page_number, "image_path": p.image_path} for p in ingest.pages
    ]
    if ocr_summary.get("ran"):
        meta["ocr"] = ocr_summary
    meta[RENDER_STATUS_KEY] = RENDER_COMPLETED
    meta.pop("pdf_render_error", None)
    src.raw_metadata = meta

    log.info(
        "pdf_source_processed",
        source_id=str(src.id),
        page_count=ingest.page_count,
        any_text=ingest.pdf_metadata.get("any_page_has_text"),
        ocr_ran=ocr_summary.get("ran", False),
    )
    return {
        "page_count": ingest.page_count,
        "total_page_count": ingest.total_page_count,
        "truncated": ingest.truncated,
        "any_page_has_text": ingest.pdf_metadata.get("any_page_has_text", False),
        "ocr_ran": ocr_summary.get("ran", False),
        "ocr_total_words": ocr_summary.get("total_words"),
    }
