"""SMART on FHIR connector endpoints.

GET  /api/connectors                       — list with status for this user
POST /api/connectors/{slug}/connect        — start OAuth (returns authorize URL)
GET  /api/connectors/callback              — token exchange (EHR redirects here)
POST /api/connectors/{conn_id}/sync        — pull FHIR snapshot, persist
POST /api/connectors/{conn_id}/disconnect

Tokens are encrypted at rest (AES-256-GCM via core/crypto). The
public-base-url + `/api/connectors/callback` path must match the redirect_uri
registered with the EHR vendor (e.g. on file with Epic at fhir.epic.com).
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth_context import AuthContext, get_auth_context, require_role
from ..core.config import get_settings
from ..core.crypto import decrypt_str, encrypt
from ..core.db import get_session
from ..core.device_auth import get_user_from_device_token_or_session
from ..core.error_sanitize import safe_error_summary
from ..core.logger import get_logger
from ..core.net_guard import UnsafeDestinationError
from ..core.oauth_state import (
    OAuthStateError,
    decode_oauth_state,
    sign_oauth_state,
)
from ..core.record_access import active_write_membership
from ..ingest import fhir as fhir_ingest
from ..ingest import fhir_attachments, provider_directory, storage
from ..ingest import pdf as pdf_ingest
from ..ingest.fact_classifier import review_state_for_fhir
from ..models.evidence_anchor import EvidenceAnchor
from ..models.extracted_fact import ExtractedFact
from ..models.oauth_session import OAuthSession
from ..models.provider_connection import ProviderConnection
from ..models.provider_connector import ProviderConnector
from ..models.source_document import SourceDocument
from ..models.user import User

router = APIRouter()
log = get_logger("ownchart.routes.connectors")
_settings = get_settings()


def _redirect_uri() -> str:
    return f"{_settings.public_base_url.rstrip('/')}/api/connectors/callback"


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ConnectorSummary(BaseModel):
    id: str
    slug: str
    name: str
    ehr_vendor: str | None
    fhir_base: str
    enabled: bool
    has_client_id: bool
    # {id, status, expires_at, last_synced_at, last_error, has_refresh_token,
    #  patient_display_name, cached_resource_counts}
    connection: dict | None


class ConnectStartResponse(BaseModel):
    authorize_url: str
    state: str
    connector: str


class SyncResponse(BaseModel):
    connection_id: str
    counts: dict
    source_id: str  # the SourceDocument that holds the raw FHIR snapshot
    fact_count: int
    attachment_count: int
    attachment_errors: list[str]
    error: str | None


class DirectoryEntryReadout(BaseModel):
    name: str
    fhir_base: str
    ehr_vendor: str
    suggested_slug: str
    has_client_id: bool


class CreateConnectorRequest(BaseModel):
    name: str
    fhir_base: str
    ehr_vendor: str  # 'epic' | 'athena' | 'cerner' | 'unknown'
    scopes: str | None = None


_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")

# ehr_vendor values a connector may carry. The vendor string names the
# OWNCHART_<VENDOR>_CLIENT_ID / _CLIENT_SECRET env vars, so an
# unchecked value could read another integration's credentials (for
# example OWNCHART_GOOGLE_CALENDAR_CLIENT_SECRET) and send them to the
# connector's token endpoint.
KNOWN_EHR_VENDORS: frozenset[str] = frozenset(
    {"epic", "athena", "cerner", "modmed", "unknown"}
)


def _slugify(name: str) -> str:
    s = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return s or "provider"


def _client_id_env_for(ehr_vendor: str) -> str:
    return f"OWNCHART_{ehr_vendor.upper()}_CLIENT_ID"


def _client_secret_env_for(ehr_vendor: str) -> str:
    return f"OWNCHART_{ehr_vendor.upper()}_CLIENT_SECRET"


def _client_secret_for(ehr_vendor: str | None) -> str | None:
    """Optional confidential-client secret for the vendor's token endpoint.

    Read from the environment at token time and never stored in the
    DB. Epic only issues refresh tokens to confidential clients, so an
    operator who wants Epic connections to outlive the one-hour access
    token registers the app as a frontend confidential client, lets
    the Epic on FHIR site generate a secret, and sets
    OWNCHART_EPIC_CLIENT_SECRET. Without it, every Epic connection
    needs a manual reconnect once the access token expires.
    """
    if not ehr_vendor or ehr_vendor.lower() not in KNOWN_EHR_VENDORS:
        return None
    return os.environ.get(_client_secret_env_for(ehr_vendor)) or None


def _unsafe_destination(what: str, e: UnsafeDestinationError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "code": "unsafe_connector_url",
            "message": (
                f"The connector's {what} must be an https URL on a public "
                f"host ({e.reason})."
            ),
        },
    )


# Per-vendor SMART scope defaults. Epic accepts the wildcard
# `patient/*.read` and grants all approved resource scopes; Athena's
# R4 SMART V1 catalog is more restrictive — wildcard fails Okta
# policy evaluation. Two specific Athena quirks shape the default:
#
# 1. V1 has no per-patient Medication SEARCH endpoint. The V1 scope
#    `patient/Medication.read` covers Medication-by-id reads only;
#    `GET /Medication?patient=...` returns 403. To actually pull
#    a patient's medication list from Athena, we need V2-shaped
#    scopes (`patient/MedicationRequest.rs`, MedicationStatement,
#    MedicationDispense), which Athena's dev portal exposes
#    separately. Including BOTH V1 and V2 med scopes is harmless
#    when the V2 ones are approved on the app and gives the
#    fetcher real data to pull.
#
# 2. offline_access is gated by a separate Okta authorization-
#    server policy from FHIR scopes. Including it when the app
#    doesn't have it pre-approved causes the whole request to
#    fail access_denied. We omit it from the default; can be
#    added per-connector via DB override once the operator gets
#    Athena dev support to enable it.
#
# See memory/reference_athena_smart_quirks.md for the full catalog.
_ATHENA_DEFAULT_SCOPES = (
    "openid fhirUser launch/patient "
    # V1 resource scopes
    "patient/Patient.read patient/Observation.read patient/Condition.read "
    "patient/Medication.read patient/AllergyIntolerance.read "
    "patient/Procedure.read patient/Immunization.read "
    "patient/DiagnosticReport.read patient/Encounter.read "
    "patient/CarePlan.read patient/CareTeam.read patient/Goal.read "
    "patient/DocumentReference.read "
    # V2 medication scopes — required for patient-scoped med SEARCH
    "patient/MedicationRequest.rs patient/MedicationStatement.rs "
    "patient/MedicationDispense.rs"
)
_DEFAULT_SCOPES = "openid fhirUser launch/patient patient/*.read"

# Epic: the wildcard is fine, and offline_access is requested so a
# confidential-client registration (OWNCHART_EPIC_CLIENT_SECRET set)
# receives a refresh token. Epic accepts offline_access from a public
# PKCE client too — it is echoed in the granted scope — but issues no
# refresh_token in that case, so public-client connections still die
# after the one-hour access token and surface as "expired".
_EPIC_DEFAULT_SCOPES = "openid fhirUser launch/patient offline_access patient/*.read"

# ModMed (Modernizing Medicine) — Drummond-certified FHIR R4 API,
# per-practice fhir_base (NOT multi-tenant like Athena), specialty-
# focused EHR (derm / ophth / ortho / GI / plastic / urology).
# Standalone Patient launch flow with PKCE S256.
#
# Scope shape (PM correction 2026-05-23 round 2, after reading the
# actual ModMed FHIR vendor dashboard for Nick's registered app):
#
#   - SMART v2 `.rs` permission suffix (read+search), NOT v1 `.read`.
#   - `online_access` (not `offline_access`). Refresh tokens require
#     a separate ModMed app-registration approval Nick's app doesn't
#     have today; requesting `offline_access` returns access_denied.
#   - **Explicit 23-resource list, NOT the wildcard `patient/*.rs`.**
#     ModMed's vendor dashboard shows 23 individual `patient/<R>.rs`
#     scopes selected on Nick's app. The wildcard form is not in the
#     selected set — most EHRs that approve explicit resources
#     reject the wildcard even when individual resources are granted.
#   - **No `fhirUser`.** Available on the ModMed app catalog but
#     NOT selected on this registration; requesting it pre-approval
#     would fail `invalid_scope`. (Standalone Patient launch returns
#     a `patient` context anyway — fhirUser would only add WHO is
#     signed in, useful but optional.)
#
# If ModMed adds approval for fhirUser / offline_access later,
# update this constant and the matching tests in test_modmed_scopes.
#
# memory/reference_modmed_smart_quirks.md is the long-form notes.
_MODMED_PATIENT_RESOURCES: tuple[str, ...] = (
    "Patient",
    "AllergyIntolerance",
    "CarePlan",
    "CareTeam",
    "Condition",
    "Coverage",
    "Device",
    "DiagnosticReport",
    "DocumentReference",
    "Encounter",
    "Goal",
    "Immunization",
    "Location",
    "Medication",
    "MedicationRequest",
    "Observation",
    "Organization",
    "Practitioner",
    "PractitionerRole",
    "Procedure",
    "Provenance",
    "RelatedPerson",
    "ServiceRequest",
)
_MODMED_DEFAULT_SCOPES = " ".join(
    ["launch/patient", "online_access", "openid"]
    + [f"patient/{r}.rs" for r in _MODMED_PATIENT_RESOURCES]
)


# Cerner / Oracle Health Millennium — per-tenant fhir_base under
# `https://fhir-myrecord.cerner.com/r4/<tenant-id>/`. Public client
# (no client secret), PKCE S256 mandatory, SMART v1 endpoints
# advertised by the tenant's `/.well-known/smart-configuration`.
# Centra Health's SMART config (the smoke target) lists explicit
# per-resource scopes — wildcards aren't honored, same posture as
# ModMed. We mirror the 25 patient resources Centra's app exposes;
# this is also a reasonable USCDI-aligned default for any other
# Cerner tenant in Beta 1. Operators with non-standard tenants can
# override via the per-connector `scopes` column.
#
# fhirUser IS included for Cerner: their app registrations grant
# the OIDC fhirUser claim by default, unlike ModMed where it's a
# separate approval. Beta 1 does NOT request offline_access (PM
# directive — only request it if Nick confirms the registration
# has refresh-token approval).
_CERNER_PATIENT_RESOURCES: tuple[str, ...] = (
    "Patient",
    "AllergyIntolerance",
    "CarePlan",
    "CareTeam",
    "Condition",
    "Coverage",
    "Device",
    "DiagnosticReport",
    "DocumentReference",
    "Encounter",
    "FamilyMemberHistory",
    "Goal",
    "Immunization",
    "MedicationAdministration",
    "MedicationDispense",
    "MedicationRequest",
    "Observation",
    "Person",
    "Procedure",
    "Provenance",
    "Questionnaire",
    "QuestionnaireResponse",
    "RelatedPerson",
    "ServiceRequest",
    "Specimen",
)
_CERNER_DEFAULT_SCOPES = " ".join(
    ["openid", "fhirUser", "launch/patient", "online_access"]
    + [f"patient/{r}.rs" for r in _CERNER_PATIENT_RESOURCES]
)


def _default_scopes_for(ehr_vendor: str | None) -> str:
    v = (ehr_vendor or "").lower()
    if v == "athena":
        return _ATHENA_DEFAULT_SCOPES
    if v == "modmed":
        return _MODMED_DEFAULT_SCOPES
    if v == "cerner":
        return _CERNER_DEFAULT_SCOPES
    if v == "epic":
        return _EPIC_DEFAULT_SCOPES
    return _DEFAULT_SCOPES


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


@router.get("")
async def list_connectors(
    ctx: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_session),
) -> list[ConnectorSummary]:
    """List connectors and the user's connections.

    M02 perimeter (Batch 8): connection rows are filtered by user
    AND active person_record. A caregiver switching between Mom's
    and Dad's records sees a different "is connected" badge per
    record — because the OAuth grant is bound to the record it was
    set up to fill. Pre-migration connections (NULL
    person_record_id) are surfaced under any record so legacy
    users don't see all their connections vanish.
    """
    user = ctx.user
    cs = (await db.execute(
        select(ProviderConnector).order_by(ProviderConnector.name)
    )).scalars().all()
    # OR-style filter: rows on the active record OR pre-migration
    # rows with no record binding. Once 0034 backfills, the second
    # clause becomes dead code; safe to keep for now.
    from sqlalchemy import or_
    conns = (await db.execute(
        select(ProviderConnection)
        .where(ProviderConnection.user_id == user.id)
        .where(or_(
            ProviderConnection.person_record_id == ctx.active_record_id,
            ProviderConnection.person_record_id.is_(None),
        ))
    )).scalars().all()
    by_connector: dict[uuid.UUID, ProviderConnection] = {c.connector_id: c for c in conns}

    out = []
    for c in cs:
        link = by_connector.get(c.id)
        out.append(
            ConnectorSummary(
                id=str(c.id),
                slug=c.slug,
                name=c.name,
                ehr_vendor=c.ehr_vendor,
                fhir_base=c.fhir_base,
                enabled=c.enabled,
                has_client_id=bool(c.client_id),
                connection=(
                    {
                        "id": str(link.id),
                        "status": link.status,
                        "expires_at": link.expires_at.isoformat() if link.expires_at else None,
                        "last_synced_at": link.last_synced_at.isoformat()
                        if link.last_synced_at
                        else None,
                        "last_error": link.last_error,
                        "has_refresh_token": bool(link.refresh_token_enc),
                        "patient_display_name": link.patient_display_name,
                        "cached_resource_counts": link.cached_resource_counts,
                    }
                    if link
                    else None
                ),
            )
        )
    return out


# ---------------------------------------------------------------------------
# OAuth start
# ---------------------------------------------------------------------------


_DIRECTORY_VENDORS_SUPPORTED: tuple[str, ...] = ("epic", "cerner")


@router.get("/directory/search")
async def directory_search(
    q: str = Query(default="", description="Substring/keyword query (e.g. 'stanford')"),
    vendor: str = Query(default="epic"),
    limit: int = Query(default=25, le=100),
    _ctx: AuthContext = Depends(get_auth_context),
) -> list[DirectoryEntryReadout]:
    """Search a vendor's published FHIR endpoint directory.

    Supported vendors (Beta 1):
      - epic   — Epic's open R4 endpoint HTML page
      - cerner — Oracle Health Millennium's patient R4 endpoint
        Bundle (oracle-samples/ignite-endpoints on GitHub)

    Other vendors (e.g. Athena) don't publish a clean directory; for
    those the user pastes a fhir_base URL via POST /api/connectors.
    """
    if vendor not in _DIRECTORY_VENDORS_SUPPORTED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Directory search isn't available for {vendor} yet. "
                "Use POST /api/connectors with a known fhir_base."
            ),
        )
    entries = await provider_directory.get_directory(vendor)
    matches = provider_directory.search(entries, q, limit=limit)
    has_cid = bool(os.environ.get(_client_id_env_for(vendor)))
    return [
        DirectoryEntryReadout(
            name=e.name,
            fhir_base=e.fhir_base,
            ehr_vendor=e.ehr_vendor,
            suggested_slug=_slugify(e.name),
            has_client_id=has_cid,
        )
        for e in matches
    ]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_connector(
    body: CreateConnectorRequest,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> ConnectorSummary:
    """Materialize a directory hit (or a manually-typed entry) into a
    provider_connectors row users can then Connect to.

    Instance-admin only, like DELETE. The catalog is instance-global:
    a row added here is offered to every user, and its fhir_base
    decides where OwnChart fetches SMART configuration and sends the
    vendor's client credentials. The fhir_base must be https on a
    public host.
    """
    if not ctx.user.is_instance_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "not_instance_admin",
                "message": (
                    "Only an instance admin can add provider catalog "
                    "rows. Ask the person who hosts this OwnChart to "
                    "add the provider."
                ),
            },
        )
    if not body.name.strip() or not body.fhir_base.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="name and fhir_base required"
        )
    vendor = body.ehr_vendor.strip().lower()
    if vendor not in KNOWN_EHR_VENDORS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"ehr_vendor must be one of {sorted(KNOWN_EHR_VENDORS)}",
        )
    try:
        await fhir_ingest.assert_public_https(body.fhir_base.strip())
    except UnsafeDestinationError as e:
        raise _unsafe_destination("FHIR base URL", e) from None
    slug = _slugify(body.name)
    existing = (await db.execute(
        select(ProviderConnector).where(ProviderConnector.slug == slug)
    )).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Connector '{slug}' already exists",
        )

    client_id = os.environ.get(_client_id_env_for(vendor))
    scopes = body.scopes or _default_scopes_for(vendor)

    c = ProviderConnector(
        slug=slug,
        name=body.name.strip()[:255],
        ehr_vendor=vendor,
        fhir_base=body.fhir_base.strip(),
        scopes=scopes,
        client_id=client_id,
        enabled=True,
    )
    db.add(c)
    await db.commit()
    await db.refresh(c)
    return ConnectorSummary(
        id=str(c.id),
        slug=c.slug,
        name=c.name,
        ehr_vendor=c.ehr_vendor,
        fhir_base=c.fhir_base,
        enabled=c.enabled,
        has_client_id=bool(c.client_id),
        connection=None,
    )


@router.delete("/{conn_id_or_slug}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connector(
    conn_id_or_slug: str,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> None:
    """Delete a catalog connector row.

    Beta 1 patch (2026-05-24, PM #214 promotion): tightened to
    instance-admin-only. ProviderConnector is instance-global
    (visible under "Provider catalog on this instance" for every
    user on the host); allowing any caregiver/owner to delete
    operator-curated rows is too broad in the multi-tenant posture.
    Creator-scoped delete (allow the user who Added a row to
    Remove it) requires a `created_by_user_id` column on
    ProviderConnector, which doesn't exist today — filed as a
    follow-up after this Beta 1 patch lands.

    Refuses to delete a connector with active ProviderConnection
    rows (409); the caller must Disconnect first. That guard
    pre-existed and is the reason the route stays at 204-no-content
    on success — no PHI ever touches the response.

    Log shape: slug + user_id only. No client_id, no tokens, no
    patient names. Body is empty (204). Audit trail of who deleted
    what stays in the structured log for post-incident review.
    """
    if not ctx.user.is_instance_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "not_instance_admin",
                "message": (
                    "Only an instance admin can remove provider "
                    "catalog rows. Ask the person who hosts this "
                    "OwnChart if you need a row removed."
                ),
            },
        )

    # Resolve by id or by slug.
    target: ProviderConnector | None = None
    try:
        target = await db.get(ProviderConnector, uuid.UUID(conn_id_or_slug))
    except ValueError:
        pass
    if target is None:
        target = (await db.execute(
            select(ProviderConnector).where(ProviderConnector.slug == conn_id_or_slug)
        )).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    has_conn = (await db.execute(
        select(ProviderConnection).where(ProviderConnection.connector_id == target.id).limit(1)
    )).scalar_one_or_none()
    if has_conn is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "has_active_connection",
                "message": (
                    "Someone has connected this provider. Disconnect "
                    "active connections first."
                ),
            },
        )
    await db.delete(target)
    await db.commit()
    log.info(
        "connector_deleted", slug=target.slug, user_id=str(ctx.user.id),
    )


@router.post("/{slug}/connect")
async def start_connect(
    slug: str,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> ConnectStartResponse:
    """Start an OAuth flow against an EHR connector.

    M02 perimeter (Batch 8): the state param is a SIGNED token (not
    a raw OAuthSession.id) carrying user_id + person_record_id +
    csrf_nonce + oauth_session_id. The callback decodes the state
    and binds the resulting ProviderConnection to the SIGNED
    person_record_id — never to whatever active record the user
    has switched to mid-flow. This prevents a caregiver from
    starting OAuth on Mom's record, switching to Dad's tab, and
    accidentally landing the EHR data on Dad's record.
    """
    user = ctx.user
    c = (await db.execute(
        select(ProviderConnector).where(ProviderConnector.slug == slug)
    )).scalar_one_or_none()
    if c is None or not c.enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown or disabled connector"
        )
    if not c.client_id:
        raise HTTPException(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail=(
                f"{c.name} has no client_id configured. "
                "Register OwnChart with the EHR and set client_id."
            ),
        )

    # Re-check the FHIR base on every connect: rows created before the
    # https/public-host rule (or edited in the DB) are not trusted.
    try:
        await fhir_ingest.assert_public_https(c.fhir_base)
    except UnsafeDestinationError as e:
        log.warning("connector_unsafe_fhir_base", slug=c.slug, reason=e.reason)
        raise _unsafe_destination("FHIR base URL", e) from None

    # Discover authorize/token endpoints if we don't already have them cached.
    if not c.authorize_endpoint or not c.token_endpoint:
        try:
            smart = await fhir_ingest.discover_smart_config(c.fhir_base)
        except UnsafeDestinationError as e:
            log.warning("smart_discovery_unsafe", slug=c.slug, reason=e.reason)
            raise _unsafe_destination("SMART configuration", e) from None
        except Exception as e:  # noqa: BLE001
            # Network or HTTP failure on the EHR's SMART config endpoint.
            # Surface a useful 502 instead of a bare 500 — this happens for
            # endpoints that block egress, return non-standard responses,
            # or whose host is unreachable from this deployment.
            log.warning(
                "smart_discovery_failed",
                slug=c.slug,
                fhir_base=c.fhir_base,
                error=f"{type(e).__name__}: {e}",
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    f"Could not reach {c.name}'s SMART configuration endpoint "
                    f"({type(e).__name__}). The provider's FHIR base URL may be "
                    "wrong, behind a firewall, or non-standard."
                ),
            ) from e
        c.authorize_endpoint = smart.authorize_endpoint
        c.token_endpoint = smart.token_endpoint
        c.smart_config_url = c.smart_config_url or fhir_ingest._smart_config_url(c.fhir_base)
        c.raw_config = smart.raw
    else:
        # Cached endpoints get the same check as freshly discovered ones.
        try:
            await fhir_ingest.assert_public_https(c.authorize_endpoint)
            await fhir_ingest.assert_public_https(c.token_endpoint)
        except UnsafeDestinationError as e:
            log.warning("connector_unsafe_cached_endpoint", slug=c.slug, reason=e.reason)
            raise _unsafe_destination("OAuth endpoint", e) from None

    verifier, challenge = fhir_ingest.generate_pkce_pair()
    sess = OAuthSession(
        user_id=user.id,
        person_record_id=ctx.active_record_id,
        connector_id=c.id,
        pkce_verifier=verifier,
        redirect_back_to="/connectors",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db.add(sess)
    await db.commit()
    await db.refresh(sess)

    # M02 perimeter: SIGNED state param carrying user, record, and
    # session id. The callback re-decodes and verifies — never
    # trusts the active record from the callback's own request.
    signed_state = sign_oauth_state(
        user_id=user.id,
        person_record_id=ctx.active_record_id,
        oauth_session_id=sess.id,
    )

    authorize_url = fhir_ingest.build_authorize_url(
        authorize_endpoint=c.authorize_endpoint,
        client_id=c.client_id,
        redirect_uri=_redirect_uri(),
        scope=c.scopes,
        state=signed_state,
        pkce_challenge=challenge,
        aud=c.fhir_base,
    )
    # The browser navigates to this URL; anything but https (a
    # javascript: or data: URL from a poisoned row) is refused here
    # and again in the web client.
    if not authorize_url.lower().startswith("https://"):
        raise _unsafe_destination(
            "authorize URL", UnsafeDestinationError("not_https"),
        )
    log.info(
        "connector_oauth_start",
        connector=slug,
        user_id=str(user.id),
        person_record_id=str(ctx.active_record_id),
    )
    return ConnectStartResponse(
        authorize_url=authorize_url,
        state=signed_state,
        connector=slug,
    )


# ---------------------------------------------------------------------------
# OAuth callback — EHR redirects user-browser here with ?code=&state=
# ---------------------------------------------------------------------------


@router.get("/callback")
async def oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    # M02 perimeter (Batch 8): NB the callback depends on the bare
    # device/session auth dep (NOT get_auth_context). The callback
    # must NOT depend on a current active record — the record id
    # comes from the signed state, decoded below. If we used
    # AuthContext here, a user mid-flow who switched records would
    # have the new active record bound to the OAuth grant by the
    # implicit fallback, exactly the bug PM A-3 prevents.
    user: User = Depends(get_user_from_device_token_or_session),
    db: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    redirect_to = "/connectors"
    if error:
        log.warning("oauth_callback_provider_error", error=error, desc=error_description)
        return RedirectResponse(
            url=f"{redirect_to}?error={error}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if not code or not state:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing code or state")

    # PM A-3: state is a signed token, not a raw UUID. Decode and
    # verify before touching the DB. Catches: expired flow, tampered
    # state, replayed state from another user.
    try:
        payload = decode_oauth_state(state)
    except OAuthStateError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Bad state: {e}",
        ) from e

    # The session user must match the user the state was signed for.
    # Mid-flow account switch (or someone hijacking the callback URL)
    # falls here.
    if payload.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="State does not match session user",
        )

    # Look up the OAuthSession row by the signed session id.
    if payload.oauth_session_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="State missing oauth_session_id",
        )
    sess = await db.get(OAuthSession, payload.oauth_session_id)
    if sess is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown state")
    if sess.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="State does not match session user"
        )
    # Defense-in-depth: the DB row's person_record_id must match
    # what was signed. If they differ, someone tampered with the DB
    # or replayed an old state — refuse.
    if (
        sess.person_record_id is not None
        and sess.person_record_id != payload.person_record_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="State record binding does not match session",
        )
    if sess.expires_at < datetime.now(UTC):
        await db.delete(sess)
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_410_GONE, detail="State expired; restart connect flow"
        )

    connector = await db.get(ProviderConnector, sess.connector_id)
    if connector is None or not connector.token_endpoint or not connector.client_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Connector misconfigured"
        )

    # The destination record for the new ProviderConnection. Comes
    # from the SIGNED state, not the request.
    bound_person_record_id = payload.person_record_id

    # P1-11 / #119: re-verify the user still holds an ACTIVE caregiver or
    # owner membership on the record this grant will write into, and that
    # the record is not disconnected. Membership can be revoked or
    # downgraded to viewer between connect-start and this callback; a
    # viewer must never bind a connector. Done BEFORE the token exchange so
    # the code is never redeemed for a user without write access. iOS/web
    # surface the 403 as a lost-access state.
    active_membership = await active_write_membership(
        db, user_id=user.id, person_record_id=bound_person_record_id,
    )
    if active_membership is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "record_access_revoked",
                "message": (
                    "Your access to this record was revoked. Reconnect the "
                    "provider once access is restored."
                ),
            },
        )

    try:
        tok = await fhir_ingest.exchange_code_for_token(
            token_endpoint=connector.token_endpoint,
            client_id=connector.client_id,
            code=code,
            redirect_uri=_redirect_uri(),
            pkce_verifier=sess.pkce_verifier,
            client_secret=_client_secret_for(connector.ehr_vendor),
            fhir_base=connector.fhir_base,
            ehr_vendor=connector.ehr_vendor,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("oauth_token_exchange_failed", connector=connector.slug, error=str(e))
        await db.delete(sess)
        await db.commit()
        return RedirectResponse(
            url=f"{redirect_to}?error=token_exchange_failed",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    expires_at = (
        datetime.now(UTC) + timedelta(seconds=tok.expires_in)
        if tok.expires_in
        else None
    )

    # Upsert the connection. One per (user, connector, person_record);
    # refresh tokens on re-connect. M02 perimeter: the connection
    # binds to the record from the SIGNED state, so a caregiver who
    # connects the same EHR to both Mom's and Dad's records gets
    # two distinct rows. Without this, the second connect would
    # overwrite the first's tokens AND silently re-bind which
    # record the data flowed into.
    existing = (await db.execute(
        select(ProviderConnection).where(
            ProviderConnection.user_id == user.id,
            ProviderConnection.connector_id == connector.id,
            ProviderConnection.person_record_id == bound_person_record_id,
        )
    )).scalar_one_or_none()
    if existing is None:
        existing = ProviderConnection(
            user_id=user.id,
            person_record_id=bound_person_record_id,
            connector_id=connector.id,
        )
        db.add(existing)
    else:
        # Defense-in-depth: never let an existing row drift to a
        # different record. If we found a row, its person_record_id
        # MUST already equal bound_person_record_id (the WHERE
        # filter guarantees it for new schemas; for pre-migration
        # NULL rows we set it now).
        if existing.person_record_id is None:
            existing.person_record_id = bound_person_record_id

    existing.access_token_enc = encrypt(tok.access_token)
    existing.refresh_token_enc = encrypt(tok.refresh_token) if tok.refresh_token else None
    existing.expires_at = expires_at
    existing.scope_granted = tok.scope
    existing.patient_fhir_id = tok.patient
    existing.status = "connected"
    existing.last_error = None

    # Single-use state.
    await db.delete(sess)
    await db.commit()

    # P1-11: do NOT log the FHIR patient identifier (tok.patient) — it's an
    # externally-meaningful health-record identifier. The opaque connection id
    # is enough to correlate this grant in the logs.
    log.info(
        "connector_oauth_complete",
        connector=connector.slug,
        user_id=str(user.id),
        person_record_id=str(bound_person_record_id),
        has_refresh=bool(tok.refresh_token),
        connection_id=str(existing.id),
    )
    return RedirectResponse(
        url=f"{redirect_to}?connected={connector.slug}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


# ---------------------------------------------------------------------------
# Sync — pull FHIR snapshot, persist as one SourceDocument + facts
# ---------------------------------------------------------------------------


_FHIR_TO_CLAIM = {
    "Encounter": "encounter",
    "Condition": "condition",
    "Procedure": "procedure",
    "MedicationRequest": "medication",
    "MedicationStatement": "medication",
    "MedicationDispense": "medication",
    "AllergyIntolerance": "condition",
    "Immunization": "procedure",
    "Observation": "observation",
    "DiagnosticReport": "observation",
    "ImagingStudy": "imaging_study",
}


def _coding_display(cc: dict | None) -> str | None:
    """Return a human-readable display string from a CodeableConcept,
    or None. Prefers `.text` over `.coding[].display`."""
    if not isinstance(cc, dict):
        return None
    text = cc.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    for cod in (cc.get("coding") or []):
        if isinstance(cod, dict):
            disp = cod.get("display")
            if isinstance(disp, str) and disp.strip():
                return disp.strip()
    return None


def _label_for(resource: dict) -> str:
    """Derive a patient-readable label for a FHIR resource.

    Priority: code.text → code.coding[].display → resource-type-
    specific fields (Encounter.type / class / serviceType,
    MedicationRequest.medicationCodeableConcept, etc.) → "Resource
    on YYYY-MM-DD" date fallback → "Resource (no display)" last
    resort.

    NEVER returns "{type} {resource_id}" — the FHIR resource ID is
    opaque to the patient and was the source of "Encounter
    enZx7fBPAul..." garbage in the Notable moments rail (UX polish
    pass 2026-05-10).
    """
    # 1. CodeableConcept on `code` — covers Procedure, Observation,
    # Condition, DiagnosticReport, AllergyIntolerance.
    disp = _coding_display(resource.get("code"))
    if disp:
        return disp[:512]

    rt = resource.get("resourceType", "Resource")

    # 2. Resource-type-specific fields.
    if rt == "Encounter":
        # type is a list of CodeableConcept; first non-empty wins.
        for t in (resource.get("type") or []):
            disp = _coding_display(t)
            if disp:
                return disp[:512]
        # class is a Coding (singular) — "AMB" / "IMP" / etc.
        cls = resource.get("class")
        if isinstance(cls, dict):
            d = cls.get("display") or cls.get("code")
            if isinstance(d, str) and d.strip():
                # Make "AMB" read as "Ambulatory visit" — the codes
                # are well-known and a few labels go a long way.
                pretty = _ENCOUNTER_CLASS_LABEL.get(d.strip().upper(), d.strip())
                return f"{pretty}"[:512]
        # serviceType / reasonCode CodeableConcepts.
        for fld in ("serviceType", "priority"):
            disp = _coding_display(resource.get(fld))
            if disp:
                return disp[:512]
        for r in (resource.get("reasonCode") or []):
            disp = _coding_display(r)
            if disp:
                return disp[:512]

    elif rt in {
        "MedicationRequest",
        "MedicationDispense",
        "MedicationStatement",
        "MedicationAdministration",
    }:
        disp = _coding_display(resource.get("medicationCodeableConcept"))
        if disp:
            return disp[:512]
        # medicationReference is to a Medication resource we don't
        # follow here; the contained Medication is sometimes inline.
        ref = resource.get("medicationReference")
        if isinstance(ref, dict):
            d = ref.get("display")
            if isinstance(d, str) and d.strip():
                return d.strip()[:512]

    elif rt == "AllergyIntolerance":
        disp = _coding_display(resource.get("code"))
        if disp:
            return disp[:512]

    elif rt == "Immunization":
        disp = _coding_display(resource.get("vaccineCode"))
        if disp:
            return disp[:512]

    # 3. Last resort: humane date-based fallback. Better to render
    # "Encounter on 2026-05-01" than "Encounter enZx7fBPAul..." —
    # the resource ID conveys nothing to the patient.
    for fld in (
        "performedDateTime", "occurrenceDateTime", "effectiveDateTime",
        "onsetDateTime", "authoredOn", "recordedDate", "issued",
    ):
        v = resource.get(fld)
        if isinstance(v, str) and len(v) >= 10:
            return f"{rt} on {v[:10]}"[:512]
    for pf in ("performedPeriod", "effectivePeriod", "occurrencePeriod", "period"):
        period = resource.get(pf)
        if isinstance(period, dict):
            v = period.get("start") or period.get("end")
            if isinstance(v, str) and len(v) >= 10:
                return f"{rt} on {v[:10]}"[:512]

    # 4. Final fallback — explicit "no display" so it's grep-able in
    # the data when we need to fix root cause. Never returns the
    # opaque resource ID.
    return f"{rt} (no display)"[:512]


# Encounter.class is a coded value-set; render the common ones in
# plain English. Falls through to the raw code when unrecognized.
_ENCOUNTER_CLASS_LABEL: dict[str, str] = {
    "AMB":     "Ambulatory visit",
    "EMER":    "Emergency visit",
    "IMP":     "Inpatient stay",
    "ACUTE":   "Acute inpatient stay",
    "NONAC":   "Non-acute inpatient stay",
    "OBSENC":  "Observation",
    "HH":      "Home health visit",
    "VR":      "Virtual visit",
    "FLD":     "Field visit",
    "PRENC":   "Pre-admission",
    "SS":      "Short-stay visit",
}


def _parse_iso(v: object) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def _date_for(
    resource: dict,
) -> tuple[datetime | None, str | None, str | None]:
    """Resolve `(date, precision, provenance)` for a FHIR resource.

    Section C Phase 1 — the resolver no longer treats documentation
    timestamps as event dates. Specifically:

      - Condition's `recordedDate` / `assertedDate` are REMOVED from
        the event-date priority list. They're "when noted in chart,"
        not "when the condition started." A Condition with only
        recordedDate now returns (None, None, None) and the resulting
        ExtractedFact has `date_start=NULL` so display surfaces can
        place it in the "Undated history" group rather than backdate
        it to the import day. UVA bug class.

      - Observation / DiagnosticReport `issued` is kept as a
        last-resort fallback but tagged `provenance='issued_approximate'`
        so the UI surfaces "approximate" instead of treating it as
        canonical.

      - Everything else returns `provenance='explicit'`.

    Caller is responsible for the encounter fallback (see
    `_date_for_with_fallback`), which tags `provenance='encounter_proximate'`.
    """
    # Explicit occurrence-date fields. Order matters when a resource
    # has more than one — `effectiveDateTime` beats `issued` because
    # the former is the clinical event time.
    for fld in (
        "effectiveDateTime",
        "performedDateTime",
        "occurrenceDateTime",
        "onsetDateTime",
        "authoredOn",
    ):
        d = _parse_iso(resource.get(fld))
        if d is not None:
            return d, "day", "explicit"

    # Period-shaped explicit fields.
    for pf in ("performedPeriod", "effectivePeriod", "occurrencePeriod", "period"):
        period = resource.get(pf)
        if isinstance(period, dict):
            d = _parse_iso(period.get("start") or period.get("end"))
            if d is not None:
                return d, "day", "explicit"

    # Last-resort: `issued` is "when the report was authored," not
    # "when the observation was taken." Often within hours for fresh
    # results, but for old records re-issued in a new system it can be
    # off by years. Mark approximate so the UI can soften the claim.
    issued = _parse_iso(resource.get("issued"))
    if issued is not None:
        return issued, "day", "issued_approximate"

    return None, None, None


# FHIR Condition.clinicalStatus / verificationStatus terminology. See
# https://www.hl7.org/fhir/condition.html for the value sets. We only
# consume the ones that change OwnChart's display posture.
_HISTORICAL_CLINICAL_STATUSES = frozenset({"resolved", "inactive", "remission"})
_SKIP_VERIFICATION_STATUSES = frozenset({"refuted", "entered-in-error"})


def _condition_status_codes(resource: dict) -> tuple[str | None, str | None]:
    """Pull (clinicalStatus.code, verificationStatus.code) from a
    FHIR Condition resource. Returns `(None, None)` for any non-Condition
    or missing-field shape — caller checks `resourceType` separately.

    FHIR shape:

        {
          "clinicalStatus": {
            "coding": [{"system": "...", "code": "resolved", "display": "..."}]
          },
          "verificationStatus": {
            "coding": [{"system": "...", "code": "refuted", ...}]
          }
        }
    """
    def _first_code(cc: dict | None) -> str | None:
        if not isinstance(cc, dict):
            return None
        for cod in (cc.get("coding") or []):
            if isinstance(cod, dict):
                code = cod.get("code")
                if isinstance(code, str) and code.strip():
                    return code.strip().lower()
        return None
    return (
        _first_code(resource.get("clinicalStatus")),
        _first_code(resource.get("verificationStatus")),
    )


def _classify_condition_lifecycle(
    resource: dict,
) -> tuple[str | None, bool]:
    """Return `(historical_status, should_skip)` for a Condition resource.

      - historical_status: 'resolved' | 'inactive' | 'remission' | None
      - should_skip: True when `verificationStatus IN ('refuted',
        'entered-in-error')` — the caller drops the fact entirely.

    Pure-function; testable without the full ingest pipeline.
    """
    clin, verif = _condition_status_codes(resource)
    if verif in _SKIP_VERIFICATION_STATUSES:
        return None, True
    historical = clin if clin in _HISTORICAL_CLINICAL_STATUSES else None
    return historical, False


_ENCOUNTER_REF_RE = re.compile(r"^Encounter/(.+)$")


def _build_encounter_date_index(
    snap_fhir: dict[str, list[dict]],
) -> dict[str, tuple[datetime, str]]:
    """Map encounter id → its earliest dated period start (or end fallback).

    Used so resources that reference an Encounter but lack their own date
    (observed on at least one EHR: Procedure.performedDateTime missing, but the
    parent Encounter has period.start) can fall back cleanly. Section C
    Phase 1 tags every fallback-derived fact with
    `date_provenance='encounter_proximate'` so the UI surfaces "from
    this visit" rather than presenting the encounter date as the
    procedure's canonical date.
    """
    out: dict[str, tuple[datetime, str]] = {}
    for enc in snap_fhir.get("Encounter", []) or []:
        eid = enc.get("id")
        if not isinstance(eid, str):
            continue
        d, p, _prov = _date_for(enc)
        if d is not None:
            out[eid] = (d, p or "day")
    return out


def _encounter_id_from(resource: dict) -> str | None:
    """Pull the linked encounter id from FHIR's `encounter.reference` shape.

    Handles both string-shaped references ("Encounter/abc123") and the
    full Reference object form ({"reference": "Encounter/abc123"}).
    """
    enc = resource.get("encounter")
    if isinstance(enc, dict):
        ref = enc.get("reference")
    else:
        ref = enc
    if not isinstance(ref, str):
        return None
    m = _ENCOUNTER_REF_RE.match(ref)
    return m.group(1) if m else None


def _date_for_with_fallback(
    resource: dict, encounter_dates: dict[str, tuple[datetime, str]]
) -> tuple[datetime | None, str | None, str | None]:
    """Resource's own date; if missing, fall back to its linked Encounter.

    Returns `(date, precision, provenance)`. When the encounter
    fallback path fires, provenance is 'encounter_proximate' — the
    display layer renders these with a "from this visit" qualifier.
    """
    d, p, prov = _date_for(resource)
    if d is not None:
        return d, p, prov
    eid = _encounter_id_from(resource)
    if eid and eid in encounter_dates:
        ed, ep = encounter_dates[eid]
        return ed, ep, "encounter_proximate"
    return None, None, None


@router.post("/{conn_id}/sync")
async def sync_connection(
    conn_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> SyncResponse:
    """Pull a fresh FHIR snapshot and persist as one SourceDocument.

    M02 perimeter (Batch 8): the destination record comes from
    `conn.person_record_id` — the binding set at OAuth callback
    time from the SIGNED state. The caller's `ctx.active_record_id`
    is verified to MATCH the connection's bound record so a
    caregiver can't trigger a sync on a connection that belongs
    to a different record. Cross-record sync attempts 404.
    """
    user = ctx.user
    conn = await db.get(ProviderConnection, conn_id)
    if conn is None or conn.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # Cross-record sync attempt: 404 so existence isn't disclosed.
    # Pre-migration NULL bindings are allowed (legacy connections
    # without a record stamp); the source insert below will adopt
    # the active record id in that case.
    if (
        conn.person_record_id is not None
        and conn.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # Resolve the destination record. Prefer the bound value; fall
    # back to active for pre-migration connections.
    dest_record_id = conn.person_record_id or ctx.active_record_id
    connector = await db.get(ProviderConnector, conn.connector_id)
    if connector is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Connector missing"
        )

    # The bearer token goes to fhir_base on every query. Rows created
    # before the https/public-host rule (any caregiver could add one)
    # are re-checked here, before a refresh or fetch sends anything.
    try:
        await fhir_ingest.assert_public_https(connector.fhir_base)
    except UnsafeDestinationError as e:
        conn.status = "error"
        conn.last_error = f"unsafe_connector_url: {e.reason}"
        await db.commit()
        log.warning(
            "connector_sync_unsafe_fhir_base",
            connector=connector.slug,
            connection_id=str(conn.id),
            reason=e.reason,
        )
        raise _unsafe_destination("FHIR base URL", e) from None

    access_token = decrypt_str(conn.access_token_enc)
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="No access token; reconnect"
        )

    # Refresh if expired (or close to it).
    now = datetime.now(UTC)
    if conn.expires_at and conn.expires_at <= now + timedelta(seconds=30):
        refresh_token = decrypt_str(conn.refresh_token_enc)
        if not (refresh_token and connector.token_endpoint and connector.client_id):
            # No refresh token: the provider issued a one-shot access
            # token (Epic does this for public clients). Until
            # 2026-11-10 this fell through and sent the dead token;
            # every query 401'd, the fetcher swallowed it, and the
            # connection stayed "connected" with an empty snapshot.
            conn.status = "expired"
            conn.last_error = (
                "Access token expired and the provider issued no refresh "
                "token. Reconnect to keep syncing."
            )
            await db.commit()
            log.warning(
                "connector_sync_expired_no_refresh",
                connector=connector.slug,
                connection_id=str(conn.id),
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Your {connector.name} session expired. Reconnect to keep syncing.",
            )
        try:
            tok = await fhir_ingest.refresh_access_token(
                token_endpoint=connector.token_endpoint,
                client_id=connector.client_id,
                refresh_token=refresh_token,
                client_secret=_client_secret_for(connector.ehr_vendor),
                fhir_base=connector.fhir_base,
                ehr_vendor=connector.ehr_vendor,
            )
            access_token = tok.access_token
            conn.access_token_enc = encrypt(tok.access_token)
            if tok.refresh_token:
                conn.refresh_token_enc = encrypt(tok.refresh_token)
            conn.expires_at = (
                datetime.now(UTC) + timedelta(seconds=tok.expires_in)
                if tok.expires_in
                else None
            )
            await db.commit()
        except Exception as e:  # noqa: BLE001
            conn.status = "expired"
            conn.last_error = safe_error_summary(e, code="refresh_failed")
            await db.commit()
            log.warning(
                "connector_sync_refresh_failed",
                connector=connector.slug,
                connection_id=str(conn.id),
                error=str(e)[:300],
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Could not renew your {connector.name} session. Reconnect to keep syncing.",
            ) from e

    if not conn.patient_fhir_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "No patient context on this connection. "
                "Re-connect to obtain launch/patient scope."
            ),
        )

    try:
        snap = await fhir_ingest.fetch_patient_record(
            fhir_base=connector.fhir_base,
            access_token=access_token,
            patient_fhir_id=conn.patient_fhir_id,
            ehr_vendor=connector.ehr_vendor,
        )
    except fhir_ingest.FhirAuthError as e:
        # The token looked current (or there is no expires_at to go
        # by) but the server rejected it: revoked at the portal, or
        # the provider's session lifetime is shorter than advertised.
        conn.status = "expired"
        conn.last_error = safe_error_summary(e, code="access_token_rejected")
        await db.commit()
        log.warning(
            "connector_sync_unauthorized",
            connector=connector.slug,
            connection_id=str(conn.id),
            error=str(e)[:300],
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{connector.name} rejected OwnChart's access. Reconnect to keep syncing.",
        ) from e
    except UnsafeDestinationError as e:
        # The base passed the check above but resolved somewhere
        # internal by fetch time (DNS changed in between). Nothing sent.
        conn.status = "error"
        conn.last_error = f"unsafe_connector_url: {e.reason}"
        await db.commit()
        raise _unsafe_destination("FHIR base URL", e) from None
    except fhir_ingest.FhirFetchError as e:
        # Token fine, nothing came back: outage, network, 5xx. Keep the
        # tokens, record the failure, do not write an empty snapshot.
        conn.status = "error"
        conn.last_error = safe_error_summary(e, code="sync_failed")
        await db.commit()
        log.warning(
            "connector_sync_fetch_failed",
            connector=connector.slug,
            connection_id=str(conn.id),
            error=str(e)[:300],
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Could not pull anything from {connector.name} "
                f"({safe_error_summary(e)}). Try again later."
            ),
        ) from e

    # Persist the raw bundle as one SourceDocument (source_type='fhir_bundle').
    bundle_bytes = json.dumps(snap.fhir, sort_keys=True, default=str).encode("utf-8")

    async def _stream():
        yield bundle_bytes

    blob = await storage.write_blob(_stream(), suffix=".json")

    src = SourceDocument(
        owner_user_id=user.id,
        person_record_id=dest_record_id,
        source_type="fhir_bundle",
        original_filename=f"{connector.slug}-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.json",
        storage_uri=blob.storage_uri,
        hash=f"sha256:{blob.sha256}",
        mime_type="application/fhir+json",
        acquired_at=datetime.now(UTC),
        source_system=f"{connector.ehr_vendor or 'fhir'}:{connector.slug}",
        source_label=connector.name,
        raw_metadata={
            "fhir_base": connector.fhir_base,
            "patient_fhir_id": conn.patient_fhir_id,
            "counts": snap.counts,
            "deduplicated": blob.already_existed,
            "size_bytes": blob.size_bytes,
        },
    )
    db.add(src)
    await db.flush()

    # Normalize each clinically-meaningful resource into ExtractedFact +
    # EvidenceAnchor. DocumentReference attachments become separate
    # SourceDocuments in a follow-up — for V1, we just point facts at
    # the FHIR snapshot itself.
    encounter_dates = _build_encounter_date_index(snap.fhir)
    fact_count = 0
    fallback_dated = 0
    skipped_refuted = 0
    historical_marked = 0
    for rt, resources in snap.fhir.items():
        fact_type = _FHIR_TO_CLAIM.get(rt)
        if not fact_type:
            continue
        for res in resources:
            # Section C Phase 1: drop refuted / entered-in-error
            # Conditions BEFORE creating an anchor. These are the EHR's
            # own corrections; honor them silently — the patient
            # shouldn't see "this was once suspected but disconfirmed."
            historical_status: str | None = None
            if rt == "Condition":
                historical_status, should_skip = _classify_condition_lifecycle(res)
                if should_skip:
                    skipped_refuted += 1
                    continue
                if historical_status is not None:
                    historical_marked += 1
            anchor = EvidenceAnchor(
                source_document_id=src.id,
                person_record_id=dest_record_id,
                anchor_type="fhir_resource",
                section_path=f"{rt}/{res.get('id', '?')}",
                text_excerpt=None,
            )
            db.add(anchor)
            await db.flush()
            _, _, own_prov = _date_for(res)
            ds, dp, prov = _date_for_with_fallback(res, encounter_dates)
            if ds is not None and own_prov is None:
                fallback_dated += 1
            label = _label_for(res)
            db.add(
                ExtractedFact(
                    fact_type=fact_type,
                    person_record_id=dest_record_id,
                    label=label,
                    description=None,
                    date_start=ds,
                    date_end=None,
                    date_precision=dp,
                    # Section C Phase 1 — record where this date came
                    # from so display surfaces can soften the claim
                    # (or drop it from cluster-defining queries) when
                    # it's not an explicit occurrence date.
                    date_provenance=prov,
                    historical_status=historical_status,
                    confidence=85,  # FHIR is structured + provider-attested; high baseline
                    review_state=review_state_for_fhir(label),
                    evidence_anchor_ids=[anchor.id],
                    extraction_method="fhir_resource",
                )
            )
            fact_count += 1
    if fallback_dated:
        log.info("encounter_date_fallback_applied", count=fallback_dated)
    if skipped_refuted:
        log.info(
            "fhir_refuted_facts_skipped",
            count=skipped_refuted,
            source_id=str(src.id),
            source_label=connector.name,
        )
        # Per Section C confirmation: emit a count-only audit event so
        # "why don't I see my X diagnosis?" is answerable.
        from ..models.audit_event import AuditEvent
        db.add(AuditEvent(
            user_id=user.id,
            person_record_id=dest_record_id,
            event_type="fhir_refuted_facts_skipped",
            subject_type="source_document",
            subject_id=str(src.id),
            detail={
                "count": skipped_refuted,
                "source_label": connector.name,
                "ehr_vendor": connector.ehr_vendor,
            },
        ))
    if historical_marked:
        log.info(
            "fhir_historical_conditions_marked",
            count=historical_marked,
            source_id=str(src.id),
        )

    # ----------------------------------------------------------------------
    # Attachments — DocumentReference + DiagnosticReport binary content
    # ----------------------------------------------------------------------
    refs = fhir_attachments.collect_attachment_refs(snap.fhir)
    attachment_summary = await fhir_attachments.fetch_attachments(
        fhir_base=connector.fhir_base,
        access_token=access_token,
        refs=refs,
    )
    attachment_count = 0
    for att in attachment_summary.fetched:
        suffix = fhir_attachments.ext_for_mime(att.mime)

        async def _stream(b: bytes = att.bytes_):
            yield b

        att_blob = await storage.write_blob(_stream(), suffix=suffix)
        meta = fhir_attachments.summary_for_metadata(att, conn.id)
        if att.plaintext:
            meta["plaintext_excerpt"] = att.plaintext[:2000]
        att_src = SourceDocument(
            owner_user_id=user.id,
            person_record_id=dest_record_id,
            source_type=fhir_attachments.derive_source_type(att.mime),
            original_filename=(
                att.ref.title
                or (
                    f"{att.ref.source_resource_type}-{att.ref.source_resource_id}"
                    f"-{att.ref.content_index}"
                )
            )[:512],
            storage_uri=att_blob.storage_uri,
            hash=f"sha256:{att_blob.sha256}",
            mime_type=att.mime,
            acquired_at=datetime.now(UTC),
            source_system=f"{connector.ehr_vendor or 'fhir'}:{connector.slug}",
            source_label=connector.name,
            raw_metadata=meta,
        )
        db.add(att_src)
        await db.flush()

        # If the attachment is a PDF, run the same render+OCR pipeline that
        # manual /api/sources/pdf upload triggers — pages on disk + per-
        # page EvidenceAnchors + Tesseract excerpts where there's no text
        # layer. This makes attachment-derived PDFs first-class on the
        # source detail page, the dossier source-link, and the future
        # Claude Vision extract-facts path.
        if att_src.source_type == "pdf":
            try:
                await pdf_ingest.process_pdf_source(
                    db, att_src, att.bytes_, refine_source_type=True,
                )
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "attachment_pdf_pipeline_failed",
                    source_id=str(att_src.id),
                    error=str(e),
                )
        # Clinical notes (RTF/HTML/text DocumentReferences) and ccda_xml
        # encounter summaries: schedule the LLM extractor as a
        # background task so the user gets a fast 201 on /sync and the
        # facts land within ~30s. This is the auto-extraction hook
        # Nick asked about 2026-05-14 — without it, only the manual
        # backfill script populates facts, and new syncs leave content
        # invisible to EI until someone reruns the script.
        elif att_src.source_type in ("clinical_note", "ccda_xml"):
            if (att.plaintext or "") and len(att.plaintext or "") >= 40:
                background_tasks.add_task(
                    _extract_clinical_note_in_background,
                    source_id=att_src.id,
                    user_id=user.id,
                )

        # Anchor on the FHIR snapshot pointing back to the attachment SourceDocument.
        anchor = EvidenceAnchor(
            source_document_id=src.id,
            person_record_id=dest_record_id,
            anchor_type="fhir_attachment",
            section_path=(
                f"{att.ref.source_resource_type}/{att.ref.source_resource_id}"
                f"/content/{att.ref.content_index} → SourceDocument/{att_src.id}"
            ),
            text_excerpt=(att.plaintext or "")[:2000] or None,
        )
        db.add(anchor)
        attachment_count += 1

    conn.last_synced_at = datetime.now(UTC)
    conn.cached_resource_counts = {**snap.counts, "_attachments": attachment_count}
    # A sync that reached here fetched real data: clear any earlier
    # "error" state so the UI stops showing a stale failure.
    conn.status = "connected"
    conn.last_error = None
    await db.commit()

    log.info(
        "connector_sync_complete",
        connector=connector.slug,
        counts=snap.counts,
        facts=fact_count,
        attachments=attachment_count,
        attachment_errors=len(attachment_summary.errors),
    )
    return SyncResponse(
        connection_id=str(conn.id),
        counts=snap.counts,
        source_id=str(src.id),
        fact_count=fact_count,
        attachment_count=attachment_count,
        attachment_errors=attachment_summary.errors[:20],
        error=None,
    )


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------


@router.post("/{conn_id}/disconnect", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(
    conn_id: uuid.UUID,
    ctx: AuthContext = Depends(require_role("caregiver")),
    db: AsyncSession = Depends(get_session),
) -> None:
    user = ctx.user
    conn = await db.get(ProviderConnection, conn_id)
    if conn is None or conn.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # M02 perimeter: cross-record disconnect 404s — caregivers can
    # only revoke a grant for the record they're acting on. Legacy
    # NULL bindings are allowed through.
    if (
        conn.person_record_id is not None
        and conn.person_record_id != ctx.active_record_id
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # Wipe tokens but keep the row for audit (status=revoked).
    conn.access_token_enc = None
    conn.refresh_token_enc = None
    conn.status = "revoked"
    await db.commit()
    log.info("connector_disconnected", connection_id=str(conn.id), user_id=str(user.id))


# ---------------------------------------------------------------------------
# Background extraction hooks — invoked from /sync after a clinical_note
# or ccda_xml attachment lands. Opens a fresh SessionLocal because the
# request's session closes when the response is sent.


async def _extract_clinical_note_in_background(
    *,
    source_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Background-task wrapper. Visible failures are required —
    a silent log line is not enough — so this stamps
    raw_metadata.extraction_status = 'failed' + extraction_error on
    the SourceDocument when anything goes wrong, and the audit-event
    feed records the failure for the inbox. The UI can then offer a
    Retry button on the affected source.
    """
    from datetime import datetime as _dt

    from ..core.db import SessionLocal
    from ..extract.clinical_note import extract_clinical_note
    from ..models.audit_event import AuditEvent
    from ..models.source_document import SourceDocument as _Src
    from ..models.user import User as _User

    async with SessionLocal() as db:
        src = await db.get(_Src, source_id)
        usr = await db.get(_User, user_id)
        if src is None or usr is None:
            return
        error_msg: str | None = None
        try:
            res = await extract_clinical_note(db, usr, src)
            error_msg = res.error  # extractor's own non-exception errors
        except Exception as e:  # noqa: BLE001
            # Stored in raw_metadata and the audit detail below, both
            # returned to clients: class + hint only (P1-13).
            error_msg = safe_error_summary(e)
            log.warning(
                "clinical_note_extract_background_failed",
                source_id=str(source_id),
                error=str(e),
            )

        if error_msg:
            # A DB error inside extract_clinical_note leaves the session
            # in a pending-rollback state; the very next db.get() would
            # raise PendingRollbackError and we'd stamp nothing — no
            # 'failed' status, no AuditEvent. Roll back first so the
            # session is clean before we record the failure. (Harmless
            # when the error was a non-DB exception — the rollback is a
            # no-op on a clean session.)
            await db.rollback()
            # Stamp the source so the UI / a future inbox surface can
            # show "extraction failed — Retry" affordances. Refetch
            # in case the failed extractor mutation didn't commit.
            src2 = await db.get(_Src, source_id)
            if src2 is not None:
                rm = dict(src2.raw_metadata or {})
                rm["extraction_status"] = "failed"
                rm["extraction_error"] = error_msg[:1000]
                rm["extraction_failed_at"] = _dt.now(UTC).isoformat()
                src2.raw_metadata = rm
                db.add(AuditEvent(
                    user_id=user_id,
                    event_type="clinical_note_extract_failed",
                    subject_type="source_document",
                    subject_id=str(source_id),
                    detail={"error": error_msg[:1000]},
                ))
                await db.commit()


# ---------------------------------------------------------------------------
# Startup recovery for stranded clinical-note extractions.
#
# `_extract_clinical_note_in_background` runs as an in-process FastAPI
# BackgroundTask. If the api container is rebuilt/redeployed between a
# clinical_note/ccda_xml attachment landing and its extractor finishing,
# the task is lost — the note sits with plaintext on disk and zero facts
# forever, and (unlike vision jobs, which `_reenqueue_stranded_jobs`
# recovers on worker startup) nothing re-scans it. This mirrors that
# recovery for the clinical-note path, driven from main.py's lifespan.


_CLINICAL_NOTE_SOURCE_TYPES = ("clinical_note", "ccda_xml")

# Module-level anchor for fire-and-forget recovery tasks. asyncio only
# holds weak references to tasks created via create_task(), so a task
# whose only strong ref is a function-local can be GC'd mid-flight.
# Keeping the ref here (discarded on completion) prevents that.
_RECOVERY_TASKS: set = set()


def _clinical_note_needs_extraction(
    source_type: str, raw_metadata: dict | None,
) -> bool:
    """Pure predicate: is this source a clinical note whose extraction
    never completed?

    Stranded == a clinical_note/ccda_xml source that HAS extractable
    plaintext (>= 40 chars, matching the /sync scheduling threshold)
    but carries NO terminal `extraction_status`. A 'completed' or
    'failed' stamp means the extractor (or its failure handler) already
    ran — those are not re-driven ('failed' keeps its Retry affordance).
    """
    if source_type not in _CLINICAL_NOTE_SOURCE_TYPES:
        return False
    rm = raw_metadata or {}
    if rm.get("extraction_status") in ("completed", "failed", "running"):
        return False
    if not rm.get("has_plaintext"):
        return False
    return int(rm.get("plaintext_length") or 0) >= 40


async def reenqueue_stranded_clinical_notes(db: AsyncSession) -> int:
    """Find clinical-note sources stranded mid-extraction and re-drive
    their extractor as background tasks. Returns the count re-driven.

    Runs at api startup (main.py lifespan). Each spawned task opens its
    own SessionLocal and handles/records its own failures, so this does
    not block startup and does not depend on `db` staying open.
    """
    import asyncio

    from ..models.source_document import SourceDocument as _Src

    rows = (await db.execute(
        select(_Src).where(_Src.source_type.in_(_CLINICAL_NOTE_SOURCE_TYPES))
    )).scalars().all()

    stranded = [
        r for r in rows
        if _clinical_note_needs_extraction(r.source_type, r.raw_metadata)
    ]
    if not stranded:
        log.info("clinical_note_recovery_clean")
        return 0

    # Keep references so the fire-and-forget tasks aren't GC'd.
    for src in stranded:
        t = asyncio.create_task(
            _extract_clinical_note_in_background(
                source_id=src.id, user_id=src.owner_user_id,
            )
        )
        _RECOVERY_TASKS.add(t)
        t.add_done_callback(_RECOVERY_TASKS.discard)
        log.info(
            "clinical_note_recovery_reenqueued",
            source_id=str(src.id),
            source_type=src.source_type,
        )
    log.info("clinical_note_recovery_scan_complete", reenqueued=len(stranded))
    return len(stranded)
