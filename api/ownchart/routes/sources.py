"""SourceDocument endpoints.

Phase 2.A ships:
  POST /api/sources/photo  — multipart upload of a single image
  GET  /api/sources         — list (already in Phase 1)
  GET  /api/sources/{id}    — fetch one
  GET  /api/sources/{id}/thumb/{size} — serve thumbnail (sm | md)

PDF / CCDA / FHIR / Auto Export lanes land in 2.B.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.arq_pool import (
    enqueue_extraction_job,
    enqueue_personal_photo_vision,
    photo_vision_queued_meta,
)
from ..core.auth_context import AuthContext, get_auth_context, require_role
from ..core.consent import require_phi_consent
from ..core.db import get_session
from ..core.logger import get_logger
from ..core.upload_audit import stamp_raw_metadata, upload_audit_dep
from ..core.upload_context import attach_nearby_clinical_events
from ..ingest import auto_export as auto_export_ingest
from ..ingest import ccda as ccda_ingest
from ..ingest import images, limits, pdf, storage
from ..ingest.auto_export_persist import (
    build_anchor_and_fact,
    existing_client_sample_keys,
)
from ..ingest.fact_classifier import review_state_for_fhir
from ..models.evidence_anchor import EvidenceAnchor
from ..models.extracted_fact import ExtractedFact
from ..models.extraction_job import ExtractionJob
from ..models.source_document import SourceDocument
from ..models.user import User
from ..workers.pdf_render_job import enqueue_pdf_render, render_pdf_source

router = APIRouter()
log = get_logger("ownchart.routes.sources")


class SourceSummary(BaseModel):
    id: str
    source_type: str
    original_filename: str | None
    source_label: str | None
    captured_at: datetime | None
    user_supplied_event_date: datetime | None
    user_supplied_caption: str | None


class SourceDetail(SourceSummary):
    storage_uri: str
    hash: str
    mime_type: str | None
    acquired_at: datetime
    raw_metadata: dict | None
    exif_metadata: dict | None
    has_gps: bool
    # Surface the background-extraction state at the top level so the
    # UI doesn't have to dig into raw_metadata. Nick RC review 2026-05-14:
    # "the user/admin must be able to see when sync succeeds but
    # extraction fails 30 seconds later."
    extraction_status: str | None = None  # "completed" | "failed" | "skipped" | "pending" | None
    extraction_fact_count: int | None = None
    extraction_error: str | None = None
    extraction_run_at: datetime | None = None
    extraction_failed_at: datetime | None = None
    # Photo-vision lifecycle (2026-05-16). Distinct from
    # extraction_*: this covers Claude vision on personal-photo
    # uploads (camera-roll), not the clinical-note extractor that
    # runs on EHR-fetched RTF/HTML/CCDA.
    #
    #   vision_status: uploaded | analysis_queued | analysis_complete | analysis_failed | none
    #   vision_structured_fact_count: number of structured_facts
    #       persisted from a screenshot (vaccine card, lab result,
    #       prescription label, etc.). Zero on body/device/setting
    #       photos — those produce a description but no structured
    #       fact rows.
    #   vision_relevance_score: 0–100, the model's call on how
    #       clinically relevant the photo is. <30 hides from
    #       clinical retrieval.
    vision_status: str | None = None
    vision_structured_fact_count: int | None = None
    vision_relevance_score: int | None = None
    # PDF page render + OCR lifecycle (#21): pending | rendering |
    # completed | failed. None for non-PDF sources and for PDFs rendered
    # before rendering moved to the worker.
    pdf_render_status: str | None = None


def _to_summary(s: SourceDocument) -> SourceSummary:
    return SourceSummary(
        id=str(s.id),
        source_type=s.source_type,
        original_filename=s.original_filename,
        source_label=s.source_label,
        captured_at=s.captured_at,
        user_supplied_event_date=s.user_supplied_event_date,
        user_supplied_caption=s.user_supplied_caption,
    )


@router.get("")
async def list_sources(
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[SourceSummary]:
    # Record-scoped (M02 perimeter batch 2). Only sources belonging
    # to the active person_record surface here.
    result = await db.execute(
        select(SourceDocument)
        .where(SourceDocument.person_record_id == ctx.active_record_id)
        .order_by(SourceDocument.acquired_at.desc())
    )
    return [_to_summary(s) for s in result.scalars().all()]


@router.get("/{source_id}")
async def get_source(
    source_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> SourceDetail:
    # Accept UUID prefixes (>=8 chars) so citation chips like
    # `[source:affdb681]` from the LLM resolve to a real row instead
    # of 422-ing the Next.js server render. The chip emitter (see
    # ThreadClient.tsx CITATION_PATTERN) captures 6-36 hex chars,
    # so we mirror that range here. Full UUIDs still take the fast
    # path via db.get; prefixes do an indexed text-LIKE lookup.
    sid = (source_id or "").strip()
    if not sid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    src: SourceDocument | None = None
    try:
        src = await db.get(SourceDocument, uuid.UUID(sid))
    except ValueError:
        # Not a full UUID — try prefix resolution.
        if len(sid) < 8 or not all(c in "0123456789abcdefABCDEF-" for c in sid):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from None
        from sqlalchemy import text as _text

        like_pat = f"{sid.lower()}%"
        matches = list((await db.execute(
            select(SourceDocument)
            .where(_text("cast(id as text) like :pat").bindparams(pat=like_pat))
            .limit(2)
        )).scalars().all())
        if len(matches) == 1:
            src = matches[0]
        # 0 or >1 → fall through to 404 below
    if src is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # Record-scope check (M02 perimeter batch 2). 404 (not 403)
    # to avoid disclosing that a source exists on another record.
    if src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    has_gps = bool((src.exif_metadata or {}).get("GPSInfo"))
    rm = src.raw_metadata or {}

    def _parse_dt(v: Any) -> datetime | None:
        if isinstance(v, str):
            try:
                return datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError:
                return None
        return None

    # Derive vision-pipeline state from raw_metadata for photos.
    # `vision_status`:
    #   - "uploaded"          → photo persisted but no vision data
    #                           (either bulk-import not yet analyzed
    #                            or non-photo source type)
    #   - "analysis_queued"   → vision_pending flag set, no vision
    #                           data yet
    #   - "analysis_complete" → raw_metadata.vision is populated
    #   - "analysis_failed"   → raw_metadata.vision.error set
    vision_blob = rm.get("vision") if isinstance(rm.get("vision"), dict) else None
    if src.source_type != "photo":
        vision_status = None
        vision_sf = None
        vision_relev = None
    elif vision_blob is None:
        vision_status = "analysis_queued" if rm.get("vision_pending") else "uploaded"
        vision_sf = None
        vision_relev = None
    elif vision_blob.get("error"):
        vision_status = "analysis_failed"
        vision_sf = vision_blob.get("structured_fact_count")
        vision_relev = vision_blob.get("relevance_score")
    else:
        vision_status = "analysis_complete"
        vision_sf = vision_blob.get("structured_fact_count") or 0
        vision_relev = vision_blob.get("relevance_score")

    return SourceDetail(
        **_to_summary(src).model_dump(),
        storage_uri=src.storage_uri,
        hash=src.hash,
        mime_type=src.mime_type,
        acquired_at=src.acquired_at,
        raw_metadata=src.raw_metadata,
        exif_metadata=src.exif_metadata,
        has_gps=has_gps,
        extraction_status=rm.get("extraction_status"),
        extraction_fact_count=rm.get("extraction_fact_count"),
        extraction_error=rm.get("extraction_error"),
        extraction_run_at=_parse_dt(rm.get("extraction_run_at")),
        extraction_failed_at=_parse_dt(rm.get("extraction_failed_at")),
        vision_status=vision_status,
        vision_structured_fact_count=vision_sf,
        vision_relevance_score=vision_relev,
        pdf_render_status=rm.get(pdf.RENDER_STATUS_KEY),
    )


# Photo upload safeguards (2026-05-13 PM):
# - Files smaller than this are almost always thumbnails, icons, or
#   accidental empty captures. Reject with a clear 415 rather than
#   spending vision tokens on them.
_PHOTO_MIN_BYTES = 8 * 1024  # 8 KB
# - Bulk camera-roll imports should NOT auto-trigger Claude vision
#   per photo. Vision spend on 200 vacation photos is wasted; user
#   wants to opt in via an explicit "Analyze these" action. iOS sends
#   batch_import=true when the photo came from a multi-pick gesture.
# - Intentional single-photo uploads (camera button, "add a photo of
#   …") keep auto-vision on the V1 path.


@router.post("/photo", status_code=status.HTTP_201_CREATED)
async def upload_photo(
    request: Request,
    file: UploadFile = File(...),
    caption: str | None = Form(default=None),
    event_date: datetime | None = Form(default=None),
    source_label: str | None = Form(default=None),
    batch_import: bool = Form(default=False),
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
    upload_audit: dict[str, str] | None = Depends(upload_audit_dep),
) -> SourceDetail:
    # M02 perimeter (Batch 2c): caregiver+ on the active record.
    # `ctx.user` is the actor; `ctx.active_record_id` is the target
    # record. Inserted rows stamp both.
    user = ctx.user
    # Reliability doctrine (alpha P0, 2026-05-15): every error path must
    # return structured JSON with a user-safe `detail` and log the real
    # exception server-side. Bare 500s from uvicorn (the 21-byte plain
    # "Internal Server Error" body) leave iOS unable to decode anything
    # and the user sees only "Server error 500". Catch broadly, log
    # narrowly.
    if file.content_type and file.content_type not in images.SUPPORTED_MIME:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported content-type: {file.content_type}",
        )

    # Resource boundary (P0-5): fast Content-Length reject, then a streaming
    # byte-capped read. Bounds the resident-memory cost of buffering and
    # rejects an oversized upload before any decode / thumbnail / vision work.
    limits.reject_if_declared_length_over(request, limits.max_attachment_bytes())
    try:
        raw = await limits.read_upload_capped(file)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("photo_upload_read_failed")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Couldn't read uploaded file: {e.__class__.__name__}",
        ) from e
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Empty file",
        )
    if len(raw) < _PHOTO_MIN_BYTES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=(
                f"Image is {len(raw)} bytes — too small to be a useful "
                "health photo (likely a thumbnail or icon). Send the "
                "full-resolution image, or upload as a note instead."
            ),
        )

    # Signature check (P0-5): the declared content-type must match the real
    # bytes. A PDF or HTML page renamed to .png is rejected before Pillow
    # touches it. Stable 422 unsupported_media_type on positive mismatch.
    limits.verify_upload_signature(raw, file.content_type, kind="image")

    # Persist raw bytes content-addressed.
    suffix = Path(file.filename or "").suffix.lower()

    async def _stream():
        yield raw

    try:
        blob = await storage.write_blob(_stream(), suffix=suffix)
    except OSError as e:
        log.exception("photo_upload_storage_failed", size_bytes=len(raw))
        raise HTTPException(
            status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
            detail=f"Couldn't write to evidence vault: {e.__class__.__name__}",
        ) from e

    # Allocate the SourceDocument id BEFORE thumbnailing so renders dir is
    # keyed by it.
    src_id = uuid.uuid4()
    try:
        meta = images.analyze_and_thumbnail(raw, str(src_id))
    except limits.PixelLimitExceeded as e:
        # Decompression-bomb guard: rejected before decode. Stable 422.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": limits.CODE_IMAGE_TOO_LARGE,
                "message": (
                    "Image dimensions exceed the allowed pixel count."
                ),
                "max_pixels": e.max_pixels,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=str(e),
        ) from e
    except OSError as e:
        # PIL's UnidentifiedImageError (subclass of OSError) and HEIC
        # decode failures land here. So do disk-write failures during
        # thumbnail save. Treat decode-class as 415, disk-class as 507.
        log.exception("photo_upload_image_processing_failed",
                      size_bytes=len(raw),
                      content_type=file.content_type)
        # Heuristic: errno set → real I/O error; no errno → PIL identify
        if getattr(e, "errno", None):
            raise HTTPException(
                status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
                detail=f"Couldn't process image: {e.__class__.__name__}",
            ) from e
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=(
                "Couldn't decode this image. The file may be corrupt or "
                "an unsupported variant (e.g. HEIC depth or burst). "
                "Try a JPEG export."
            ),
        ) from e
    except Exception as e:  # noqa: BLE001
        log.exception("photo_upload_image_unexpected_failure",
                      size_bytes=len(raw),
                      content_type=file.content_type)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Image processing failed: {e.__class__.__name__}",
        ) from e

    src = SourceDocument(
        id=src_id,
        owner_user_id=user.id,
        person_record_id=ctx.active_record_id,
        source_type="photo",
        original_filename=file.filename,
        storage_uri=blob.storage_uri,
        hash=f"sha256:{blob.sha256}",
        mime_type=file.content_type,
        acquired_at=datetime.now(UTC),
        source_system="patient_upload",
        source_label=source_label,
        raw_metadata=stamp_raw_metadata({
            "format": meta.pil_format,
            "width": meta.width,
            "height": meta.height,
            "thumbnails": meta.thumbnails,
            "deduplicated": blob.already_existed,
            "size_bytes": blob.size_bytes,
            # batch_import=true means iOS imported this from a multi-
            # pick camera-roll gesture; defer auto-vision to an
            # explicit "Analyze these" action via POST /sources/{id}/analyze.
            # batch_import=false (default) keeps the intentional single-
            # upload path on auto-vision.
            "batch_import": batch_import,
            "vision_pending": batch_import,  # true if vision is deferred
            # Postgres record that vision is owed (P1-6); the worker
            # clears it. Deferred batch imports owe nothing yet.
            **({} if batch_import else {"vision_queued_at": datetime.now(UTC).isoformat()}),
        }, upload_audit),
        captured_at=meta.captured_at,
        exif_metadata=meta.exif or None,
        user_supplied_event_date=event_date,
        user_supplied_caption=caption,
    )
    db.add(src)
    await db.flush()

    # If the user gave the photo any context (caption or event_date), create
    # a confirmed life_context_event fact so the photo lands on dossiers
    # via the same retrieval as notes. Untagged photos stay in the vault
    # only — they don't pollute topic timelines.
    photo_date = event_date or meta.captured_at
    if caption or photo_date:
        anchor = EvidenceAnchor(
            source_document_id=src.id,
            person_record_id=ctx.active_record_id,
            anchor_type="image_full",
            text_excerpt=caption[:2000] if caption else None,
        )
        db.add(anchor)
        await db.flush()
        claim_label = caption or file.filename or "photo"
        fact = ExtractedFact(
            fact_type="life_context_event",
            person_record_id=ctx.active_record_id,
            label=claim_label[:512],
            description=caption,
            date_start=photo_date,
            date_end=None,
            date_precision="day" if photo_date else None,
            confidence=100,
            review_state="confirmed",
            evidence_anchor_ids=[anchor.id],
            extraction_method="patient_self_report",
        )
        db.add(fact)

    # Auto-association: pin nearby major clinical events onto the
    # source so the source detail page can show "this photo is on the
    # same day as your appendectomy / fibula fracture" without the
    # user manually associating it. Runs synchronously — it's one DB
    # query against confirmed facts in a ±7 day window.
    #
    # Reliability: failure here must NOT fail the upload. The photo +
    # blob + fact have already been written; nearby_clinical_events is
    # a UI nicety. Log the exception, set the field to [], move on.
    try:
        nearby = await attach_nearby_clinical_events(db, user, src)
    except Exception as e:  # noqa: BLE001
        log.exception("photo_upload_nearby_events_failed",
                      source_id=str(src_id))
        nearby = []
        # Don't leave the session dirty from a half-applied query.
        try:
            raw_meta = dict(src.raw_metadata or {})
            raw_meta["nearby_clinical_events"] = []
            raw_meta["nearby_clinical_events_error"] = e.__class__.__name__
            src.raw_metadata = raw_meta
        except Exception as meta_err:  # noqa: BLE001
            log.warning(
                "photo_upload_nearby_events_meta_failed",
                source_id=str(src_id),
                error_type=type(meta_err).__name__,
            )

    try:
        await db.commit()
        await db.refresh(src)
    except Exception as e:  # noqa: BLE001
        log.exception("photo_upload_commit_failed", source_id=str(src_id))
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Couldn't save photo metadata: {e.__class__.__name__}",
        ) from e

    # Fire-and-forget Claude vision over the photo — unless this is a
    # bulk camera-roll import (batch_import=true). For batched imports
    # the photo lands in the vault but vision is deferred until the
    # user explicitly triggers it via POST /sources/{id}/analyze.
    # raw_metadata.vision_pending=true is the UI's signal that the
    # photo is awaiting analysis.
    if not batch_import:
        try:
            await enqueue_personal_photo_vision(str(src.id))
        except Exception as e:  # noqa: BLE001
            log.warning("photo_vision_enqueue_failed",
                        source_id=str(src.id), error=str(e))

    log.info(
        "photo_uploaded",
        source_id=str(src.id),
        format=meta.pil_format,
        width=meta.width,
        height=meta.height,
        has_gps=meta.has_gps,
        deduplicated=blob.already_existed,
        captioned=bool(caption),
        dated=bool(photo_date),
        nearby_clinical_events=len(nearby),
        client_batch_id=(upload_audit or {}).get("client_batch_id"),
        client_item_id=(upload_audit or {}).get("client_item_id"),
    )

    return SourceDetail(
        **_to_summary(src).model_dump(),
        storage_uri=src.storage_uri,
        hash=src.hash,
        mime_type=src.mime_type,
        acquired_at=src.acquired_at,
        raw_metadata=src.raw_metadata,
        exif_metadata=src.exif_metadata,
        has_gps=meta.has_gps,
    )


# ---------------------------------------------------------------------------
# Personal-lane uploads — note + voice memo (Upload tab on iOS)
# ---------------------------------------------------------------------------
#
# These mirror the /photo endpoint's contract: store the raw artifact +
# generate a confirmed life_context_event fact at the supplied event_date so
# it lands on the timeline / dossier surfaces via the same retrieval path as
# captioned photos. The artifact stays the canonical evidence; the fact is
# just the index entry so date-proximity clustering works ("photo of the day
# I broke my ankle" sits next to the 2023-07-15 fracture facts).
#
# STT model: iOS sends the audio file PLUS an on-device transcript
# (Speech framework) when permission is granted. The transcript becomes the
# fact's description and participates in search_facts retrieval. The raw
# audio is stored unmodified so a future server-side Whisper pass can
# re-transcribe if needed. If iOS posts audio without a transcript, the
# source is stored but no fact is created — V1.1 will add a transcription
# worker that fills in retroactively.


# NOTE: a prior duplicate `@router.post("/note")` handler used to
# live here (with a `NoteCreate` model carrying `event_date` +
# `source_label`, body length cap, and a `attach_nearby_clinical_events`
# call). FastAPI's last-registered-wins router resolution meant the
# *second* `/note` handler further down in this file always shadowed
# it — the duplicate was dead code as far back as Round-2 smoke.
# Removed in M02 Slice 1 cleanup (BE-2 audit finding).
#
# Followup: the surviving `/note` handler (search this file for
# `class NoteUpload`) lacks the body-size cap and the nearby-event
# attachment. Both are worth restoring as part of the perimeter
# rollout work for /api/sources/* (batch 2), but kept as separate
# fixes from the dead-code removal so the diff stays minimal.

_AUDIO_MIME_PREFIXES = ("audio/",)


@router.post("/voice", status_code=status.HTTP_201_CREATED)
async def upload_voice(
    request: Request,
    file: UploadFile = File(...),
    transcript: str | None = Form(default=None),
    title: str | None = Form(default=None),
    event_date: datetime | None = Form(default=None),
    source_label: str | None = Form(default=None),
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> SourceDetail:
    # M02 perimeter (Batch 2c).
    user = ctx.user
    """Voice memo from the iOS Upload tab.

    iOS does on-device transcription via Apple's Speech framework when
    permission is granted and sends the resulting text as `transcript`.
    The audio file is the canonical evidence; the transcript is the
    indexable form. If `transcript` is omitted, the audio is stored but
    no fact is generated — a future V1.1 worker will run server-side
    Whisper on un-transcribed voice sources and backfill.
    """
    if not file.content_type or not file.content_type.startswith(_AUDIO_MIME_PREFIXES):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported content-type: {file.content_type}; expected audio/*",
        )
    # Resource boundary (P0-5): CL fast-reject + streaming byte cap.
    limits.reject_if_declared_length_over(request, limits.max_attachment_bytes())
    raw = await limits.read_upload_capped(file)
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Empty audio file",
        )

    suffix = Path(file.filename or "").suffix.lower() or ".m4a"

    async def _stream():
        yield raw

    blob = await storage.write_blob(_stream(), suffix=suffix)
    src_id = uuid.uuid4()
    event_at = event_date or datetime.now(UTC)
    transcript_text = (transcript or "").strip()

    src = SourceDocument(
        id=src_id,
        owner_user_id=user.id,
        person_record_id=ctx.active_record_id,
        source_type="voice_memo",
        original_filename=file.filename,
        storage_uri=blob.storage_uri,
        hash=f"sha256:{blob.sha256}",
        mime_type=file.content_type,
        acquired_at=datetime.now(UTC),
        source_system="patient_upload",
        source_label=source_label or title,
        raw_metadata={
            "title": title,
            "transcript": transcript_text or None,
            "has_transcript": bool(transcript_text),
            "size_bytes": blob.size_bytes,
            "deduplicated": blob.already_existed,
        },
        captured_at=event_date,
        user_supplied_event_date=event_date,
    )
    db.add(src)
    await db.flush()

    # Only create a fact if we have content to index. Bare audio without a
    # transcript stays in the vault until server-side STT runs (V1.1).
    if transcript_text:
        anchor = EvidenceAnchor(
            source_document_id=src.id,
            person_record_id=ctx.active_record_id,
            anchor_type="voice_transcript",
            text_excerpt=transcript_text[:2000],
        )
        db.add(anchor)
        await db.flush()

        label = (title or transcript_text.split("\n", 1)[0])[:512]
        fact = ExtractedFact(
            fact_type="life_context_event",
            person_record_id=ctx.active_record_id,
            label=label,
            description=transcript_text[:4000],
            date_start=event_at,
            date_end=None,
            date_precision="day",
            confidence=95,
            review_state="confirmed",
            evidence_anchor_ids=[anchor.id],
            extraction_method="patient_self_report",
        )
        db.add(fact)

    # Auto-association — same pattern as photo / note upload.
    nearby = await attach_nearby_clinical_events(db, user, src)

    await db.commit()
    await db.refresh(src)

    log.info(
        "voice_uploaded",
        source_id=str(src.id),
        size_bytes=blob.size_bytes,
        has_transcript=bool(transcript_text),
        transcript_chars=len(transcript_text),
        dated=bool(event_date),
        nearby_clinical_events=len(nearby),
    )

    return SourceDetail(
        **_to_summary(src).model_dump(),
        storage_uri=src.storage_uri,
        hash=src.hash,
        mime_type=src.mime_type,
        acquired_at=src.acquired_at,
        raw_metadata=src.raw_metadata,
        exif_metadata=None,
        has_gps=False,
    )


@router.post("/pdf", status_code=status.HTTP_201_CREATED)
async def upload_pdf(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    source_label: str | None = Form(default=None),
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
    upload_audit: Annotated[dict[str, str] | None, Depends(upload_audit_dep)] = None,
) -> SourceDetail:
    """Store a PDF and return 201 as soon as the source is persisted.

    Page render + OCR used to run here, on the event loop, and a large
    scan stalled the whole api for minutes (#21). They now run in the
    `render_pdf_source` worker job. The response carries
    `pdf_render_status = "pending"`; page_renders, anchors, OCR text and
    the pdf → fax_pdf refinement appear when the job finishes.
    """
    # M02 perimeter (Batch 2c).
    user = ctx.user
    if file.content_type and file.content_type not in {"application/pdf", "application/x-pdf"}:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported content-type: {file.content_type}",
        )
    # Resource boundary (P0-5): CL fast-reject + streaming byte cap, then a
    # signature check so a non-PDF renamed to .pdf is rejected before render.
    limits.reject_if_declared_length_over(request, limits.max_attachment_bytes())
    raw = await limits.read_upload_capped(file)
    if not raw:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty file")
    limits.verify_upload_signature(raw, file.content_type, kind="pdf")

    suffix = ".pdf"

    async def _stream():
        yield raw

    blob = await storage.write_blob(_stream(), suffix=suffix)
    src_id = uuid.uuid4()

    src = SourceDocument(
        id=src_id,
        owner_user_id=user.id,
        person_record_id=ctx.active_record_id,
        source_type="pdf",  # the render job flips to fax_pdf if image-only
        original_filename=file.filename,
        storage_uri=blob.storage_uri,
        hash=f"sha256:{blob.sha256}",
        mime_type=file.content_type or "application/pdf",
        acquired_at=datetime.now(UTC),
        source_system="patient_upload",
        source_label=source_label,
        raw_metadata=stamp_raw_metadata(
            {
                "deduplicated": blob.already_existed,
                "size_bytes": blob.size_bytes,
                pdf.RENDER_STATUS_KEY: pdf.RENDER_PENDING,
            },
            upload_audit,
        ),
    )
    db.add(src)
    await db.commit()
    await db.refresh(src)

    # The row is committed before the job is queued, so the worker always
    # finds it. If Redis is down, render in this process after the
    # response is sent; the job keeps render + OCR in a thread either way.
    # A source that still ends up stranded is requeued at worker startup.
    queued = True
    try:
        await enqueue_pdf_render(str(src.id))
    except Exception as e:  # noqa: BLE001
        queued = False
        log.warning(
            "pdf_render_enqueue_failed",
            source_id=str(src.id),
            error_type=type(e).__name__,
        )
        background_tasks.add_task(render_pdf_source, {}, str(src.id))

    log.info(
        "pdf_uploaded",
        source_id=str(src.id),
        size_bytes=blob.size_bytes,
        deduplicated=blob.already_existed,
        render_queued=queued,
        client_batch_id=(upload_audit or {}).get("client_batch_id"),
        client_item_id=(upload_audit or {}).get("client_item_id"),
    )
    return SourceDetail(
        **_to_summary(src).model_dump(),
        storage_uri=src.storage_uri,
        hash=src.hash,
        mime_type=src.mime_type,
        acquired_at=src.acquired_at,
        raw_metadata=src.raw_metadata,
        exif_metadata=src.exif_metadata,
        has_gps=False,
        pdf_render_status=(src.raw_metadata or {}).get(pdf.RENDER_STATUS_KEY),
    )


class CcdaImportItem(BaseModel):
    filename: str | None
    status: str  # 'parsed' | 'skipped' | 'error'
    source_id: str | None = None
    fact_count: int | None = None
    reason: str | None = None  # populated for skipped / error


class CcdaImportSummary(BaseModel):
    documents_found: int
    parsed: int
    skipped: int
    errors: int
    total_facts_created: int
    items: list[CcdaImportItem]


def _looks_like_ccda(raw: bytes) -> bool:
    head = raw[:300].lower()
    return b"<?xml" in head or b"<clinicaldocument" in head


async def _ingest_one_ccda(
    db: AsyncSession,
    user: User,
    raw: bytes,
    filename: str | None,
    mime_type: str | None,
    source_label: str | None,
    parent_source_document_id: uuid.UUID | None,
    *,
    person_record_id: uuid.UUID,
) -> tuple[SourceDocument, int]:
    """Ingest a single CCDA XML's bytes. Caller commits.

    Reused by both single-file and multi-file upload paths, and the
    structural seam where future bundle/archive ingestion (unzip →
    iterate) plugs in: an unzipper just needs to call this for each
    inner XML with the parent archive's source_id.

    Raises if the bytes don't parse as CCDA. Caller decides how to
    surface that — single-file path raises HTTP 422; multi-file path
    catches and reports per-file in the import summary.
    """
    parsed = ccda_ingest.parse_ccda(raw)

    async def _stream():
        yield raw

    blob = await storage.write_blob(_stream(), suffix=".xml")

    src = SourceDocument(
        id=uuid.uuid4(),
        owner_user_id=user.id,
        person_record_id=person_record_id,
        parent_source_document_id=parent_source_document_id,
        source_type="ccda_xml",
        original_filename=filename,
        storage_uri=blob.storage_uri,
        hash=f"sha256:{blob.sha256}",
        mime_type=mime_type or "application/xml",
        acquired_at=datetime.now(UTC),
        source_system=parsed.document_title or "ccda",
        source_label=source_label,
        raw_metadata={
            "patient_name": parsed.patient_name,
            "patient_dob": parsed.patient_dob.isoformat() if parsed.patient_dob else None,
            "document_title": parsed.document_title,
            "document_effective": parsed.document_effective.isoformat()
            if parsed.document_effective
            else None,
            "fact_count": len(parsed.facts),
            "deduplicated": blob.already_existed,
            "size_bytes": blob.size_bytes,
        },
    )
    db.add(src)
    await db.flush()

    for cc in parsed.facts:
        anchor = EvidenceAnchor(
            source_document_id=src.id,
            person_record_id=person_record_id,
            anchor_type="ccda_section",
            section_path=cc.section_path,
            text_excerpt=(cc.text_excerpt or "")[:2000] or None,
        )
        db.add(anchor)
        await db.flush()

        fact = ExtractedFact(
            fact_type=cc.fact_type,
            person_record_id=person_record_id,
            label=cc.label,
            description=cc.description,
            date_start=cc.date_start,
            date_end=cc.date_end,
            date_precision=cc.date_precision,
            # Echo Phase 0 — CCDA effectiveTime is a provider-attested
            # occurrence date (0044's docstring already counts it as
            # 'explicit'); a dated entry is explicit, an undated one
            # stays NULL. Same COLUMN-is-authoritative contract as the
            # FHIR and LLM paths.
            date_provenance="explicit" if cc.date_start is not None else None,
            coded_concepts=cc.coded_concepts or None,
            confidence=cc.confidence,
            # CCDA is provider-attested like FHIR — auto-classify the same way:
            # template noise → 'deferred', clinical content → 'confirmed'.
            review_state=review_state_for_fhir(cc.label, cc.description),
            evidence_anchor_ids=[anchor.id],
            extraction_method="ccda_xpath",
        )
        db.add(fact)

    return src, len(parsed.facts)


@router.post("/ccda", status_code=status.HTTP_201_CREATED)
async def upload_ccda(
    request: Request,
    files: list[UploadFile] = File(...),
    source_label: str | None = Form(default=None),
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> CcdaImportSummary:
    # M02 perimeter (Batch 2c).
    user = ctx.user
    """Multi-file CCDA ingest.

    Accepts one or more XML files in a single request. Each file is
    parsed and stored as its own SourceDocument with anchors and
    extracted facts; failures and skips are reported per-file in the
    summary rather than failing the whole batch. This is the seam
    Epic IHE_XDM bundle ingestion will plug into (the eventual
    bundle endpoint unzips → calls `_ingest_one_ccda` for each
    inner XML, with the parent archive's source_id).

    Per-file commit so partial success survives — if file 5 of 11
    fails, files 1–4 are persisted and the user sees what to retry.
    """
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No files")

    # Resource boundary (P0-5): file-count cap + total-body fast reject up
    # front; each file is then read through the streaming byte cap.
    limits.enforce_file_count(files)
    limits.reject_if_declared_length_over(request, limits.max_attachment_bytes())

    items: list[CcdaImportItem] = []
    parsed_n = 0
    skipped_n = 0
    error_n = 0
    total_facts = 0

    for f in files:
        fname = f.filename
        try:
            raw = await limits.read_upload_capped(f)
        except HTTPException as e:
            # Keep the batch's partial-success contract: an oversized single
            # file is skipped with a stable reason, the rest still process.
            if e.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE:
                items.append(CcdaImportItem(
                    filename=fname, status="skipped",
                    reason="file exceeds size limit",
                ))
                skipped_n += 1
                continue
            raise
        if not raw:
            items.append(CcdaImportItem(
                filename=fname, status="skipped", reason="empty file",
            ))
            skipped_n += 1
            continue
        if not _looks_like_ccda(raw):
            items.append(CcdaImportItem(
                filename=fname, status="skipped",
                reason="not an XML/CCDA document",
            ))
            skipped_n += 1
            continue

        try:
            src, fact_count = await _ingest_one_ccda(
                db, user, raw,
                filename=fname,
                mime_type=f.content_type,
                source_label=source_label,
                parent_source_document_id=None,
                person_record_id=ctx.active_record_id,
            )
            await db.commit()
            await db.refresh(src)
        except Exception as e:  # noqa: BLE001
            await db.rollback()
            log.warning("ccda_ingest_failed", exc_type=e.__class__.__name__)
            items.append(CcdaImportItem(
                filename=fname, status="error",
                reason="could not parse as a CCDA/XML document",
            ))
            error_n += 1
            continue

        items.append(CcdaImportItem(
            filename=fname, status="parsed",
            source_id=str(src.id), fact_count=fact_count,
        ))
        parsed_n += 1
        total_facts += fact_count
        log.info("ccda_ingested", source_id=str(src.id), fact_count=fact_count)

    return CcdaImportSummary(
        documents_found=len(files),
        parsed=parsed_n,
        skipped=skipped_n,
        errors=error_n,
        total_facts_created=total_facts,
        items=items,
    )


class NoteUpload(BaseModel):
    body: str
    title: str | None = None
    occurred_at: datetime | None = None
    body_site: str | None = None
    laterality: str | None = None  # left | right | bilateral | unknown


@router.post("/note", status_code=status.HTTP_201_CREATED)
async def upload_note(
    body: NoteUpload,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> SourceDetail:
    user = ctx.user
    if not body.body.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty note")

    text_bytes = body.body.encode("utf-8")

    async def _stream():
        yield text_bytes

    blob = await storage.write_blob(_stream(), suffix=".txt")
    src_id = uuid.uuid4()

    src = SourceDocument(
        id=src_id,
        owner_user_id=user.id,
        person_record_id=ctx.active_record_id,
        source_type="note",
        original_filename=(body.title + ".txt") if body.title else None,
        storage_uri=blob.storage_uri,
        hash=f"sha256:{blob.sha256}",
        mime_type="text/plain",
        acquired_at=datetime.now(UTC),
        source_system="patient_self_report",
        source_label=body.title,
        raw_metadata={"deduplicated": blob.already_existed, "size_bytes": blob.size_bytes},
        user_supplied_event_date=body.occurred_at,
        user_supplied_caption=body.title,
    )
    db.add(src)
    await db.flush()

    anchor = EvidenceAnchor(
        source_document_id=src.id,
        person_record_id=ctx.active_record_id,
        anchor_type="note_full",
        text_excerpt=body.body[:2000],
    )
    db.add(anchor)
    await db.flush()

    fact = ExtractedFact(
        fact_type="life_context_event",
        person_record_id=ctx.active_record_id,
        label=body.title or body.body[:120],
        description=body.body,
        date_start=body.occurred_at,
        date_end=None,
        date_precision="day" if body.occurred_at else None,
        body_site=body.body_site,
        laterality=body.laterality,
        confidence=100,
        review_state="confirmed",
        evidence_anchor_ids=[anchor.id],
        extraction_method="patient_self_report",
    )
    db.add(fact)

    await db.commit()
    await db.refresh(src)
    log.info("note_uploaded", source_id=str(src.id))
    return SourceDetail(
        **_to_summary(src).model_dump(),
        storage_uri=src.storage_uri,
        hash=src.hash,
        mime_type=src.mime_type,
        acquired_at=src.acquired_at,
        raw_metadata=src.raw_metadata,
        exif_metadata=src.exif_metadata,
        has_gps=False,
    )


@router.post("/auto-export", status_code=status.HTTP_201_CREATED)
async def upload_auto_export(
    request: Request,
    file: UploadFile = File(...),
    source_label: str | None = Form(default=None),
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> SourceDetail:
    """Ingest a Health Auto Export payload (JSON for V1).

    Per docs/03 Lane 4 + the locked-in V1 decision in docs/05:
    Health Auto Export iOS app first; HealthKit XML archive importer
    is a follow-up. Each metric becomes an ExtractedFact with
    extraction_method='health_auto_export', confidence=95,
    review_state='confirmed' (sensor data is high-trust at the
    value level; user can correct anything).

    Lab-shaped HealthKit quantities are intentionally skipped — labs
    belong in the clinical lane (FHIR/CCDA), not the wearable lane.
    """
    user = ctx.user
    # Resource boundary (P0-5): CL fast-reject + streaming byte cap.
    limits.reject_if_declared_length_over(request, limits.max_attachment_bytes())
    raw = await limits.read_upload_capped(file)
    if not raw:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty file")

    fname = (file.filename or "").lower()
    is_json = fname.endswith(".json") or (file.content_type or "").startswith("application/json")
    if not is_json:
        # CSV-per-metric path lands later. For V1 require JSON which
        # is the format the iOS app's "Export → JSON" produces.
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="V1 expects a Health Auto Export JSON payload (CSV support is a follow-up).",
        )

    import json as _json
    try:
        payload = _json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        # Stable code, no parser exception text in the response (P0-5 / P1-13).
        limits.reject_unprocessable(
            "Could not parse the upload as Health Auto Export JSON."
        )

    parsed = auto_export_ingest.parse_health_auto_export(payload)

    async def _stream():
        yield raw

    blob = await storage.write_blob(_stream(), suffix=".json")

    src_id = uuid.uuid4()
    src = SourceDocument(
        id=src_id,
        owner_user_id=user.id,
        person_record_id=ctx.active_record_id,
        source_type="auto_export",
        original_filename=file.filename,
        storage_uri=blob.storage_uri,
        hash=f"sha256:{blob.sha256}",
        mime_type="application/json",
        acquired_at=datetime.now(UTC),
        source_system="health_auto_export",
        source_label=source_label or (file.filename or "Auto Export"),
        raw_metadata={
            "deduplicated": blob.already_existed,
            "size_bytes": blob.size_bytes,
            "metric_counts": parsed.metric_counts,
            "workout_count": parsed.workout_count,
            "sleep_session_count": parsed.sleep_session_count,
            "fact_count": len(parsed.facts),
            "skipped_metrics": sorted(set(parsed.skipped_metrics)),
            "parse_warnings": parsed.parse_warnings[:50],
        },
    )
    db.add(src)
    await db.flush()

    # Persist through the SAME parser/dedup path the REST-push worker
    # uses (ingest/auto_export_persist.build_anchor_and_fact). Hardcoding
    # review_state / extraction_method here — and dropping the parser's
    # client_sample_key / equivalence_key — is exactly what let a
    # re-upload of the same JSON duplicate every medication dose and
    # mark Skipped doses "confirmed". `build_anchor_and_fact` honors
    # every per-fact override; the per-record client_sample_key filter
    # (migration 0048) drops re-uploaded doses.
    csks_in_payload = [
        f.client_sample_key for f in parsed.facts if f.client_sample_key
    ]
    seen_csks = await existing_client_sample_keys(
        db, csks_in_payload, person_record_id=ctx.active_record_id,
    )
    fact_count = 0
    dedup_skipped = 0
    for f in parsed.facts:
        # Cross-upload dedup: the iOS app re-sends full medication
        # history on every export, so skip keys already stored on this
        # record (plus within-this-upload duplicates tracked below).
        if f.client_sample_key and f.client_sample_key in seen_csks:
            dedup_skipped += 1
            continue
        anchor, fact = build_anchor_and_fact(
            f, source_id=src.id, person_record_id=ctx.active_record_id,
        )
        db.add(anchor)
        await db.flush()
        fact.evidence_anchor_ids = [anchor.id]
        db.add(fact)
        if f.client_sample_key:
            seen_csks.add(f.client_sample_key)
        fact_count += 1

    # Keep the persisted fact_count truthful now that dedup can drop rows.
    if src.raw_metadata is not None:
        src.raw_metadata = {
            **src.raw_metadata,
            "fact_count": fact_count,
            "dedup_skipped_count": dedup_skipped,
        }

    await db.commit()
    await db.refresh(src)
    log.info(
        "auto_export_ingested",
        source_id=str(src.id),
        fact_count=fact_count,
        dedup_skipped=dedup_skipped,
        workouts=parsed.workout_count,
        sleep_sessions=parsed.sleep_session_count,
        skipped_metrics=len(set(parsed.skipped_metrics)),
    )
    return SourceDetail(
        **_to_summary(src).model_dump(),
        storage_uri=src.storage_uri,
        hash=src.hash,
        mime_type=src.mime_type,
        acquired_at=src.acquired_at,
        raw_metadata=src.raw_metadata,
        exif_metadata=src.exif_metadata,
        has_gps=False,
    )


class ExtractFactsRequest(BaseModel):
    only_pages: list[int] | None = None
    patient_context: str | None = None


# Default for a POST with no body. FastAPI copies defaults per request.
_NO_EXTRACT_OPTIONS = ExtractFactsRequest()


class ExtractionJobReadout(BaseModel):
    job_id: str
    status: str  # pending | running | completed | failed | cancelled
    total_pages: int
    completed_pages: int
    facts_added: int
    page_errors: list[dict]
    error: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


def _job_readout(j: ExtractionJob) -> ExtractionJobReadout:
    return ExtractionJobReadout(
        job_id=str(j.id),
        status=j.status,
        total_pages=j.total_pages,
        completed_pages=j.completed_pages,
        facts_added=j.facts_added,
        page_errors=list(j.page_errors or []),
        error=j.error,
        created_at=j.created_at,
        started_at=j.started_at,
        completed_at=j.completed_at,
    )


class PatchSourceBody(BaseModel):
    event_date: datetime | None = None
    caption: str | None = None
    source_label: str | None = None


@router.patch("/{source_id}", response_model=SourceDetail)
async def patch_source(
    source_id: uuid.UUID,
    body: PatchSourceBody,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> SourceDetail:
    """Mutate user-supplied fields on a SourceDocument.

    Currently scoped to event_date / caption / source_label. The
    primary use case is the "No date on this upload" hint on the
    source detail page — user sets an event date after the fact so
    the upload can participate in timeline / dossier retrieval.

    Setting event_date also re-runs attach_nearby_clinical_events so
    the "Same window in your record" panel populates with whatever
    major facts lived in the now-known window.
    """
    user = ctx.user
    src = await db.get(SourceDocument, source_id)
    # M02 perimeter: record-scope the lookup. 404 (not 403) on
    # cross-record so we don't disclose existence of someone else's
    # source.
    if src is None or src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    touched = False
    if body.event_date is not None:
        src.user_supplied_event_date = body.event_date
        # captured_at is for EXIF-derived dates; user-supplied dates
        # live in user_supplied_event_date. Both feed the upload
        # context anchor.
        touched = True
    if body.caption is not None:
        src.user_supplied_caption = body.caption.strip() or None
        touched = True
    if body.source_label is not None:
        src.source_label = body.source_label.strip() or None
        touched = True
    if touched and src.source_type in {"photo", "note", "voice_memo"}:
        await attach_nearby_clinical_events(db, user, src)
    await db.commit()
    await db.refresh(src)
    return SourceDetail(
        **_to_summary(src).model_dump(),
        storage_uri=src.storage_uri,
        hash=src.hash,
        mime_type=src.mime_type,
        acquired_at=src.acquired_at,
        raw_metadata=src.raw_metadata,
        exif_metadata=src.exif_metadata,
        has_gps=bool(src.exif_metadata and src.exif_metadata.get("gps")),
    )


@router.post("/{source_id}/analyze", status_code=status.HTTP_202_ACCEPTED)
async def trigger_photo_analyze(
    source_id: uuid.UUID,
    force: bool = False,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """Explicit "Analyze these" trigger for a personal photo upload.

    Companion to the batch_import=true upload mode: bulk camera-roll
    imports land without auto-vision; this endpoint lets the user
    cherry-pick which ones to actually analyze. Idempotent by default
    — if raw_metadata.vision is already populated, returns
    `already_analyzed` without re-running so we don't double-charge
    on content that hasn't changed.

    Pass `?force=true` to re-run vision on a photo that has already
    been analyzed. Use case: the personal-photo prompt has changed
    materially (e.g. 2026-05-16's structured_facts addition) and
    older photos need to be re-extracted to pick up the new fields.
    """
    src = await db.get(SourceDocument, source_id)
    # M02 perimeter: 404 on cross-record so we don't disclose
    # existence of someone else's source.
    if src is None or src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if src.source_type != "photo":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"/analyze only supports photo sources, got {src.source_type}",
        )
    if not force and (src.raw_metadata or {}).get("vision") is not None:
        return {"status": "already_analyzed"}

    # Mark pending (the UI spins until the worker completes) and record
    # that vision is owed before enqueueing, so a lost enqueue is
    # recovered from Postgres (P1-6).
    raw = photo_vision_queued_meta(src.raw_metadata)
    raw["vision_pending"] = True
    src.raw_metadata = raw
    await db.commit()
    job_id = await enqueue_personal_photo_vision(str(src.id))
    return {"status": "enqueued", "job_id": job_id, "forced": str(force).lower()}


@router.post("/{source_id}/extract-facts", status_code=status.HTTP_202_ACCEPTED)
async def extract_facts_from_source(
    source_id: uuid.UUID,
    body: ExtractFactsRequest = _NO_EXTRACT_OPTIONS,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> ExtractionJobReadout:
    """Enqueue a background vision-extraction job and return immediately.

    The actual page-by-page Anthropic calls run in the Arq worker. The
    UI polls `GET /api/sources/{source_id}/extraction-status` for
    progress (one notification per page completed). A partial unique
    DB index prevents two concurrent jobs against the same source, so
    a re-click while one is running returns the existing job.
    """
    user = ctx.user
    require_phi_consent(user)
    src = await db.get(SourceDocument, source_id)
    # M02 perimeter: 404 on cross-record. Without this, a caregiver
    # could enqueue work against another record's source.
    if src is None or src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if src.source_type not in {"pdf", "fax_pdf"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Vision extraction supports pdf/fax_pdf sources, got {src.source_type}",
        )
    # Vision reads the page renders. Before the render job finishes there
    # are none, and a job queued now would "complete" with zero pages.
    # Plain-string details: the web button interpolates `detail` as text.
    render_status = (src.raw_metadata or {}).get(pdf.RENDER_STATUS_KEY)
    if render_status in pdf.RENDER_IN_FLIGHT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This PDF's pages are still being prepared. Try again in a minute.",
        )
    if render_status == pdf.RENDER_FAILED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="OwnChart couldn't read the pages of this PDF. Upload it again to retry.",
        )

    # If an in-flight job already exists, return it instead of erroring.
    in_flight = (await db.execute(
        select(ExtractionJob)
        .where(ExtractionJob.source_document_id == source_id)
        .where(ExtractionJob.status.in_(("pending", "running")))
        .order_by(ExtractionJob.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    if in_flight is not None:
        return _job_readout(in_flight)

    job = ExtractionJob(
        source_document_id=source_id,
        person_record_id=ctx.active_record_id,
        user_id=user.id,
        status="pending",
        only_pages=body.only_pages,
        patient_context=body.patient_context,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    arq_job_id = await enqueue_extraction_job(str(job.id))
    if arq_job_id:
        job.arq_job_id = arq_job_id
        await db.commit()

    log.info("vision_job_enqueued", job_id=str(job.id), source_id=str(source_id))
    return _job_readout(job)


@router.get("/{source_id}/extraction-status")
async def get_extraction_status(
    source_id: uuid.UUID,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> ExtractionJobReadout | None:
    """Latest extraction job for this source, or null if none yet.

    Polled by the UI every few seconds while a job is running.
    """
    src = await db.get(SourceDocument, source_id)
    if src is None or src.person_record_id != ctx.active_record_id:
        # 404 (not 403) on cross-record so we don't disclose
        # existence of someone else's source.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    job = (await db.execute(
        select(ExtractionJob)
        .where(ExtractionJob.source_document_id == source_id)
        .order_by(ExtractionJob.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    if job is None:
        return None
    return _job_readout(job)


class AnchorReadout(BaseModel):
    id: str
    anchor_type: str
    page_number: int | None
    section_path: str | None
    text_excerpt: str | None


@router.get("/{source_id}/anchors")
async def list_anchors(
    source_id: uuid.UUID,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[AnchorReadout]:
    """Return every evidence anchor on this source.

    Used by the source detail page to surface the supporting text
    excerpt next to each rendered page (CAIHL "why do you think
    that?" — the user sees the actual quote that grounds each
    extracted fact, not just the page image).
    """
    src = await db.get(SourceDocument, source_id)
    if src is None or src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    rows = (await db.execute(
        select(EvidenceAnchor)
        .where(EvidenceAnchor.source_document_id == source_id)
        .order_by(
            EvidenceAnchor.page_number.asc().nullslast(),
            EvidenceAnchor.created_at.asc(),
        )
    )).scalars().all()
    return [
        AnchorReadout(
            id=str(a.id),
            anchor_type=a.anchor_type,
            page_number=a.page_number,
            section_path=a.section_path,
            text_excerpt=a.text_excerpt,
        )
        for a in rows
    ]


@router.get("/{source_id}/page/{page_number}")
async def get_page_image(
    source_id: uuid.UUID,
    page_number: int,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> FileResponse:
    src = await db.get(SourceDocument, source_id)
    if src is None or src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    page_renders = (src.raw_metadata or {}).get("page_renders", []) or []
    match = next((p for p in page_renders if int(p.get("page", 0)) == page_number), None)
    if match is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    p = Path(str(match.get("image_path", "")))
    if not await asyncio.to_thread(p.exists):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Page image missing on disk"
        )
    return FileResponse(p, media_type="image/png")


@router.get("/{source_id}/thumb/{size}")
async def get_thumbnail(
    source_id: uuid.UUID,
    size: str,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> FileResponse:
    if size not in images.THUMB_SIZES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid size")
    src = await db.get(SourceDocument, source_id)
    if src is None or src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    thumbs = (src.raw_metadata or {}).get("thumbnails", {})
    path_str = thumbs.get(size)
    if not path_str:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Thumbnail not generated")
    p = Path(path_str)
    if not await asyncio.to_thread(p.exists):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Thumbnail file missing")
    return FileResponse(p, media_type="image/webp")


# ---------------------------------------------------------------------------
# Contribution summary per source (docs/07 R2 — patient-meaningful lead)
# ---------------------------------------------------------------------------


class SourceDossierLinkage(BaseModel):
    slug: str
    name: str
    fact_count: int


class SourceTopEvent(BaseModel):
    id: str
    fact_type: str
    label: str
    display_label: str | None = None
    date_start: datetime | None
    review_state: str


class SourceContributionSummary(BaseModel):
    """Patient-meaningful narrative for a single source.

    Replaces the file-inspector lead ("filename / MIME / SHA-256 /
    424 facts") with "what this source actually contributed to your
    record": volume, time span, connected dossiers, the most-named
    care event if one exists, and what still needs review.
    """

    source_id: str
    source_name: str
    summary: str            # one-paragraph patient-readable
    total_facts: int
    needs_review_count: int
    fact_type_counts: dict[str, int]
    date_min: datetime | None
    date_max: datetime | None
    top_events: list[SourceTopEvent]
    dossier_linkages: list[SourceDossierLinkage]


# Same FHIR-resource-ID pattern as Notable moments / narrative —
# exclude legacy garbage labels from "top events."
_FHIR_ID_LABEL_RE = re.compile(
    r"^(Encounter|MedicationRequest|MedicationDispense|MedicationStatement|"
    r"Procedure|Condition|Observation|DiagnosticReport|AllergyIntolerance|"
    r"Immunization|Resource) [A-Za-z0-9._\-]{12,}$"
)


def _fact_matches_topic(fact: ExtractedFact, topic) -> bool:
    """Replicate `topic_membership_clause` semantics in Python so we
    can score this source's already-fetched facts against every topic
    without running N SQL queries. Substring on aliases + name;
    case-insensitive regex on `label_patterns`."""
    label = (fact.label or "").lower()
    desc = (fact.description or "").lower()
    for alias in (topic.name, *(topic.aliases or [])):
        if not alias:
            continue
        a = alias.lower()
        if a in label or a in desc:
            return True
    for pat in (topic.label_patterns or []):
        if not pat:
            continue
        try:
            if re.search(pat, fact.label or "", re.IGNORECASE):
                return True
            if re.search(pat, fact.description or "", re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def _build_source_narrative(
    src: SourceDocument,
    *,
    total_facts: int,
    needs_review_count: int,
    fact_type_counts: dict[str, int],
    date_min: datetime | None,
    date_max: datetime | None,
    top_events: list[ExtractedFact],
    linkages: list[dict],
) -> str:
    """One-paragraph narrative. Patient-readable, never the resource
    ID. Care-meaningful events lead when present; otherwise the
    narrative names the import volume + scope honestly."""
    name = (src.source_label or src.original_filename or "Untitled source").strip()

    # Time framing
    if date_min and date_max:
        if date_min.year == date_max.year:
            span_clause = f"events from {date_min.year}"
        else:
            span_clause = f"events from {date_min.year}–{date_max.year}"
    elif date_min:
        span_clause = f"events from {date_min.year}"
    else:
        span_clause = "no dated events"

    parts: list[str] = []
    parts.append(
        f"**{name}**, ingested "
        f"{src.acquired_at.date().isoformat()}."
    )
    parts.append(
        f"This source added {total_facts:,} fact{'' if total_facts == 1 else 's'} "
        f"to your record, with {span_clause}."
    )

    # Care-meaningful anchor — only when there's a real labeled event.
    anchor = None
    for ev in top_events:
        if ev.date_start is not None:
            anchor = ev
            break
    if anchor is not None:
        date_str = anchor.date_start.date().isoformat()
        parts.append(
            f"Anchors around {anchor.label} on {date_str}."
        )

    # Dossier linkages
    if linkages:
        if len(linkages) == 1:
            parts.append(f"Connected into the {linkages[0]['name']} dossier.")
        else:
            names = ", ".join(link["name"] for link in linkages[:4])
            parts.append(
                f"Connected into {len(linkages)} dossier"
                f"{'' if len(linkages) == 1 else 's'}: {names}."
            )

    # Review-still-needed reminder
    if needs_review_count > 0:
        parts.append(
            f"{needs_review_count:,} fact"
            f"{'' if needs_review_count == 1 else 's'} need your review."
        )

    return " ".join(parts)


@router.get("/{source_id}/contribution-summary")
async def get_source_contribution_summary(
    source_id: uuid.UUID,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> SourceContributionSummary:
    """Patient-meaningful narrative + structured contribution data
    for a single source. Powers the source detail page lead (R2 of
    the 2026-05-10 product reframe)."""
    src = await db.get(SourceDocument, source_id)
    if src is None or src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    # Resolve all anchors for this source, then all facts.
    anchor_ids = list((await db.execute(
        select(EvidenceAnchor.id).where(EvidenceAnchor.source_document_id == source_id)
    )).scalars().all())
    if not anchor_ids:
        return SourceContributionSummary(
            source_id=str(source_id),
            source_name=(src.source_label or src.original_filename or "Untitled source"),
            summary=(
                f"{src.source_label or src.original_filename or 'Untitled source'}, "
                f"ingested {src.acquired_at.date().isoformat()}. "
                "This source hasn't produced any extracted facts yet."
            ),
            total_facts=0,
            needs_review_count=0,
            fact_type_counts={},
            date_min=None,
            date_max=None,
            top_events=[],
            dossier_linkages=[],
        )

    facts = list((await db.execute(
        select(ExtractedFact).where(
            ExtractedFact.evidence_anchor_ids.op("&&")(anchor_ids)
        )
    )).scalars().all())

    total_facts = len(facts)
    fact_type_counts: dict[str, int] = {}
    needs_review_count = 0
    dated: list[ExtractedFact] = []
    for f in facts:
        fact_type_counts[f.fact_type] = fact_type_counts.get(f.fact_type, 0) + 1
        if f.review_state == "needs_review":
            needs_review_count += 1
        if f.date_start is not None:
            dated.append(f)

    date_min = min((f.date_start for f in dated), default=None)
    date_max = max((f.date_start for f in dated), default=None)

    # Top events: care-meaningful types (procedure / condition /
    # encounter), labeled (not a FHIR resource ID), most recent first.
    candidate_events = [
        f for f in facts
        if f.fact_type in {"procedure", "condition", "encounter"}
        and not _FHIR_ID_LABEL_RE.match(f.label or "")
        and f.review_state not in ("deferred", "rejected", "source_only")
    ]
    candidate_events.sort(
        key=lambda f: (
            f.date_start.timestamp() if f.date_start else 0,
            f.confidence or 0,
        ),
        reverse=True,
    )
    top_events_raw = candidate_events[:5]
    top_events_out = [
        SourceTopEvent(
            id=str(f.id),
            fact_type=f.fact_type,
            label=f.label,
            display_label=f.display_label,
            date_start=f.date_start,
            review_state=f.review_state,
        )
        for f in top_events_raw
    ]

    # Dossier linkages — N topics, each scored against the
    # already-fetched facts. Cheaper than re-fetching for each topic
    # via SQL; typical install has < 20 topics.
    from ..models.topic import Topic

    topics = list((await db.execute(select(Topic))).scalars().all())
    linkages: list[dict] = []
    for t in topics:
        matched = sum(1 for f in facts if _fact_matches_topic(f, t))
        if matched > 0:
            linkages.append({"slug": t.slug, "name": t.name, "fact_count": matched})
    linkages.sort(key=lambda x: -x["fact_count"])
    linkages_out = [
        SourceDossierLinkage(slug=link["slug"], name=link["name"], fact_count=link["fact_count"])
        for link in linkages
    ]

    summary = _build_source_narrative(
        src,
        total_facts=total_facts,
        needs_review_count=needs_review_count,
        fact_type_counts=fact_type_counts,
        date_min=date_min,
        date_max=date_max,
        top_events=top_events_raw,
        linkages=linkages,
    )

    return SourceContributionSummary(
        source_id=str(source_id),
        source_name=(src.source_label or src.original_filename or "Untitled source"),
        summary=summary,
        total_facts=total_facts,
        needs_review_count=needs_review_count,
        fact_type_counts=fact_type_counts,
        date_min=date_min,
        date_max=date_max,
        top_events=top_events_out,
        dossier_linkages=linkages_out,
    )


# ---------------------------------------------------------------------------
# Review summary per source (docs/07 Priority 1 §453-468)
# ---------------------------------------------------------------------------


class SourceReviewSummary(BaseModel):
    """Aggregate of a source's review backlog so the user can clear a
    whole CCDA/fax in one decision instead of N small ones.

    Counts segment the source's facts into three buckets:
      - timeline_relevant: confirmed or needs_review on substantive
        fact_types (procedure, condition, medication, encounter,
        symptom, observation, lab_result, imaging_study,
        life_context_event, inferred_relationship)
      - provider_contact: provider_relationship facts (the noise lane)
      - already_resolved: rejected / deferred / source_only / corrected

    The detail page renders a one-paragraph callout with these counts
    and a small action row: review timeline-relevant, defer all
    provider-contact, keep provider-contact as source-only, open the
    full fact table.
    """

    source_id: str
    total_facts: int
    needs_review_count: int
    timeline_relevant_needs_review: int
    provider_contact_needs_review: int
    confirmed_count: int
    deferred_or_resolved_count: int
    by_fact_type: dict[str, int]


_PROVIDER_FACT_TYPES = ("provider_relationship",)
_RESOLVED_STATES = ("rejected", "deferred", "source_only", "corrected")


@router.get("/{source_id}/review-summary")
async def get_source_review_summary(
    source_id: uuid.UUID,
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> SourceReviewSummary:
    """One-shot summary of this source's review backlog. Powers the
    Source detail page's review callout — "412 extracted facts, 37
    timeline-relevant, 9 may duplicate, 344 are provider/contact
    details" (docs/07 §458-464)."""
    # M02 perimeter: confirm the source belongs to the active record
    # before doing any work. 404 (not 403) on cross-record so we
    # don't disclose existence.
    src = await db.get(SourceDocument, source_id)
    if src is None or src.person_record_id != ctx.active_record_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # Resolve anchors for the source so we can find its facts.
    anchor_ids = list((await db.execute(
        select(EvidenceAnchor.id).where(EvidenceAnchor.source_document_id == source_id)
    )).scalars().all())
    if not anchor_ids:
        return SourceReviewSummary(
            source_id=str(source_id),
            total_facts=0,
            needs_review_count=0,
            timeline_relevant_needs_review=0,
            provider_contact_needs_review=0,
            confirmed_count=0,
            deferred_or_resolved_count=0,
            by_fact_type={},
        )

    rows = (await db.execute(
        select(
            ExtractedFact.fact_type,
            ExtractedFact.review_state,
            func.count().label("n"),
        )
        .where(ExtractedFact.evidence_anchor_ids.op("&&")(anchor_ids))
        .group_by(ExtractedFact.fact_type, ExtractedFact.review_state)
    )).all()

    total = 0
    needs_review = 0
    timeline_relevant_review = 0
    provider_review = 0
    confirmed = 0
    resolved = 0
    by_fact_type: dict[str, int] = {}
    for fact_type, state, n in rows:
        n = int(n)
        total += n
        by_fact_type[fact_type] = by_fact_type.get(fact_type, 0) + n
        if state == "needs_review":
            needs_review += n
            if fact_type in _PROVIDER_FACT_TYPES:
                provider_review += n
            else:
                timeline_relevant_review += n
        elif state in ("confirmed", "auto_confirmed"):
            confirmed += n
        elif state in _RESOLVED_STATES:
            resolved += n
        else:
            # 'new' or anything unforeseen — count as needs_review for
            # the UI summary so it doesn't silently disappear.
            needs_review += n
            timeline_relevant_review += n

    return SourceReviewSummary(
        source_id=str(source_id),
        total_facts=total,
        needs_review_count=needs_review,
        timeline_relevant_needs_review=timeline_relevant_review,
        provider_contact_needs_review=provider_review,
        confirmed_count=confirmed,
        deferred_or_resolved_count=resolved,
        by_fact_type=by_fact_type,
    )
