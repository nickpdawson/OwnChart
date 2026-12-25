from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TypedDict

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from .core.body_limit import BodySizeLimitMiddleware
from .core.config import effective_config_report, get_settings
from .core.db import SessionLocal
from .core.demo_calendar_seed import seed_demo_calendar_if_needed
from .core.demo_data_seed import (
    purge_stale_demo_state_if_needed,
    seed_demo_data_if_needed,
)
from .core.demo_seed import seed_demo_user_if_needed
from .core.demo_session import DemoSessionMiddleware
from .core.logger import configure_logging, get_logger
from .core.seed import seed_provider_connectors
from .core.upload_audit import upload_audit_from_request
from .llm.egress import LlmEgressDenied
from .llm.providers.base import ProviderUnavailable
from .routes import (
    account,
    admin,
    ask,
    audit,
    auth,
    auth_device,
    auth_recovery,
    auto_export,
    calendar,
    calendar_google,
    connectors,
    consent,
    conversations,
    data_map,
    discover,
    episodes,
    exports,
    facts,
    health,
    healthkit_sync,
    home_ai,
    instance,
    invitations,
    llm_providers,
    model_runs,
    sensemaking,
    sources,
    stats,
    timeline,
    topics,
)
from .routes import (
    settings as settings_routes,
)
from .version import VERSION

configure_logging()
log = get_logger("ownchart.main")
settings = get_settings()


async def _run_startup_step(
    name: str, step: Callable[[AsyncSession], Awaitable[object]]
) -> object | None:
    """Run one startup step in its own session.

    A failure is logged and rolled back (the session closes without a
    commit) and does not stop the steps after it. One shared session
    would let a half-finished demo seed be committed by the purge, and
    one shared try/except would let any seed error skip the 24h demo
    purge and setup-token provisioning.
    """
    try:
        async with SessionLocal() as db:
            return await step(db)
    except Exception as e:  # noqa: BLE001
        log.warning("startup_seed_failed", step=name, error=f"{type(e).__name__}: {e}")
        return None


async def _seed_connectors(db: AsyncSession) -> None:
    count = await seed_provider_connectors(db)
    log.info("startup_seed_done", connectors_upserted=count)


async def _recover_clinical_notes(db: AsyncSession) -> None:
    # Recover clinical-note extractions stranded by a mid-extraction
    # redeploy (the in-process BackgroundTask is lost on restart; vision
    # jobs get worker-startup recovery, clinical notes need this).
    from .routes.connectors import reenqueue_stranded_clinical_notes
    reenqueued = await reenqueue_stranded_clinical_notes(db)
    log.info("clinical_note_recovery_done", reenqueued=reenqueued)


async def _seed_demo_user(db: AsyncSession) -> None:
    seeded_user = await seed_demo_user_if_needed(db)
    log.info("demo_user_seeded", seeded=seeded_user)


async def _seed_demo_data(db: AsyncSession) -> None:
    seeded_data = await seed_demo_data_if_needed(db)
    log.info("demo_data_seeded", sources=seeded_data)


async def _seed_demo_calendar(db: AsyncSession) -> None:
    seeded_cal = await seed_demo_calendar_if_needed(db)
    log.info("demo_calendar_seeded", events=seeded_cal)


async def _purge_demo_state(db: AsyncSession) -> None:
    # Bound leakage window: drop visitor chats / saved events older than
    # 24h on every restart. Per-visitor scoping in core/demo_session.py
    # is the primary defense; this is belt-and-suspenders + DB hygiene.
    purged = await purge_stale_demo_state_if_needed(db)
    log.info("demo_state_purged", **purged)


async def _provision_setup_token(db: AsyncSession) -> None:
    # P0-1: mint/clear the first-owner bootstrap setup token. Runs AFTER
    # any demo seed so a seeded demo user correctly closes the bootstrap
    # window. On a genuinely fresh self-host DB (zero users) this logs a
    # one-time token the operator uses at /setup.
    from sqlalchemy import func
    from sqlalchemy import select as _select

    from .core.setup_token import provision_setup_token_if_needed
    from .models.user import User as _User
    user_count = (
        await db.execute(_select(func.count()).select_from(_User))
    ).scalar_one()
    provision_setup_token_if_needed(has_users=user_count > 0)


async def run_startup_steps() -> None:
    await _run_startup_step("provider_connectors", _seed_connectors)
    if not settings.demo_mode:
        # Skipped in demo mode (seed-only, no real clinical notes, no
        # LLM spend).
        await _run_startup_step("clinical_note_recovery", _recover_clinical_notes)
    if settings.demo_mode:
        await _run_startup_step("demo_user", _seed_demo_user)
        await _run_startup_step("demo_data", _seed_demo_data)
        await _run_startup_step("demo_calendar", _seed_demo_calendar)
        await _run_startup_step("demo_purge", _purge_demo_state)
    await _run_startup_step("setup_token", _provision_setup_token)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    log.info("ownchart_api_starting", env=settings.env, demo_mode=settings.demo_mode)
    # P1-2: one secret-free line with every effective value and where it
    # came from (env / config.yaml / default). The worker logs the same.
    log.info("effective_config", component="api", **effective_config_report())
    await run_startup_steps()
    yield
    log.info("ownchart_api_stopping")


# Demo-mode write guard. When OWNCHART_DEMO_MODE=true, every mutating
# request outside an allowlist gets a 403. Auth writes are allowed by
# exact path only: sign in, sign out, switch record, pair a device.
# Everything else under /api/auth (password change, device-token
# revoke, register, reset, verify) and every /api/consent write is
# refused. The credentials are public, so a broad "/api/auth/" prefix
# let any visitor change the shared password or revoke consent for
# everyone (ownchart#114).
_DEMO_WRITE_ALLOWED_PATHS: frozenset[str] = frozenset({
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/set-active-record",
    "/api/auth/device/pair",
})

# Conversation/episode/sensemaking writes are the point of the demo.
# They write per-visitor state that the demo purge resets; they never
# mutate sample evidence.
_DEMO_WRITE_ALLOWED_PREFIXES: tuple[str, ...] = (
    "/api/conversations",
    "/api/episodes",
    "/api/sensemaking",
    "/api/home",
    "/api/ask",  # free-form Ask page — read-only LLM query over facts
    "/api/facts/significance-backfill",  # admin task; user-scoped
)

# There is deliberately no ingest escape hatch here. Until 2026-11-10
# `OWNCHART_DEMO_ALLOW_INGEST=true` opened sources, connectors, facts,
# topics, settings and LLM-provider writes to anyone holding the
# published demo credentials, into the shared sample record. The public
# demo cannot safely accept visitors' records. Operator seeding goes
# through OWNCHART_DEMO_BUNDLE_PATH at startup instead.
_DEMO_BLOCKED_METHODS: frozenset[str] = frozenset({"POST", "PATCH", "PUT", "DELETE"})


def _demo_write_allowed(path: str) -> bool:
    # A trailing slash must not slip past the exact-path set, and must not
    # turn "/api/auth/login/" into a prefix match either.
    exact = path.rstrip("/") or "/"
    if exact in _DEMO_WRITE_ALLOWED_PATHS:
        return True
    return any(
        exact == p or path.startswith(p + "/") for p in _DEMO_WRITE_ALLOWED_PREFIXES
    )


async def _demo_readonly_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if not settings.demo_mode:
        return await call_next(request)
    if request.method not in _DEMO_BLOCKED_METHODS:
        return await call_next(request)
    path = request.url.path
    if _demo_write_allowed(path):
        return await call_next(request)
    return JSONResponse(
        status_code=403,
        content={
            "detail": (
                "Demo mode: this endpoint is read-only on the public "
                "demo. Stand up your own instance to write data."
            ),
        },
    )


class ApiDocsUrls(TypedDict):
    openapi_url: str | None
    docs_url: str | None
    redoc_url: str | None


def api_docs_urls(env: str) -> ApiDocsUrls:
    """OpenAPI schema and docs UIs are off in prod (ownchart#125).

    The schema maps every route and request model, which helps nobody on a
    production instance but an attacker. Dev and test keep it: local tooling
    and the openapi contract tests read /openapi.json.
    """
    if env == "prod":
        return {"openapi_url": None, "docs_url": None, "redoc_url": None}
    return {"openapi_url": "/openapi.json", "docs_url": "/docs", "redoc_url": "/redoc"}


app = FastAPI(
    title="OwnChart API",
    version=VERSION,
    description="Patient-owned longitudinal health intelligence.",
    lifespan=lifespan,
    **api_docs_urls(settings.env),
)

if settings.cors_allow_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Demo-mode read-only guard. Registered unconditionally; the
# middleware itself short-circuits when settings.demo_mode is False.
app.middleware("http")(_demo_readonly_middleware)

# Per-visitor cookie issuer for the shared demo account. No-op
# outside demo mode. See core/demo_session.py for the rationale —
# without this, every visitor's Ask chat lands on the same shared
# demo user_id and ends up visible to subsequent visitors.
app.add_middleware(DemoSessionMiddleware)

# Refuse oversized request bodies before FastAPI buffers and parses them
# (ownchart#125). Outside the demo guard and session issuer so a 413 costs
# no session work; inside the security-header middleware below so the 413
# still carries nosniff / no-store. Caps and exemptions: core/body_limit.py.
app.add_middleware(BodySizeLimitMiddleware)


# P1-8b: security headers on every /api response. The web tier sets the
# browser-facing headers (HSTS/CSP/etc, see web/next.config.mjs); here we
# harden the API surface itself — nosniff, and `private, no-store` so PHI
# behind /api is never retained by a shared cache. Registered LAST so it is
# the outermost user middleware and also stamps demo-guard 403s and the
# exception-handler error responses. `setdefault` leaves any explicit
# per-route Cache-Control intact (there are no public-cacheable /api routes
# today — the FileResponse endpoints serve PHI and want no-store too).
@app.middleware("http")
async def _api_security_headers(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    response = await call_next(request)
    if request.url.path.startswith("/api"):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cache-Control", "private, no-store")
    return response


# Catch-all exception handler. Without this, an unhandled exception in
# any route lets uvicorn return a plain-text "Internal Server Error"
# (21 bytes), which iOS can't decode into OCError.detail — the user
# sees only "Server error 500" with no actionable info. With this
# handler we always return JSON `{"detail": "..."}` and log the real
# exception with traceback. Triggered for the alpha by photo-upload
# 500s on 2026-05-15 — Nick reported repeated upload failures with no
# server-side context anywhere because nothing was logging.
#
# Upload-audit echo: when the request carries X-Client-Batch-Id /
# X-Client-Item-Id, mirror them into the response body so iOS can
# correlate a 500 back to the specific file in its local batch map.
# Without the echo, the user sees an opaque server error and the
# client has no way to know which of N parallel uploads it belongs to.
@app.exception_handler(Exception)
async def _structured_error_handler(request: Request, exc: Exception) -> JSONResponse:
    audit = upload_audit_from_request(request)
    log.exception(
        "unhandled_exception",
        method=request.method,
        path=request.url.path,
        exc_type=exc.__class__.__name__,
        client_batch_id=(audit or {}).get("client_batch_id"),
        client_item_id=(audit or {}).get("client_item_id"),
    )
    body: dict[str, object] = {
        "detail": (
            f"Server error: {exc.__class__.__name__}. "
            "The exception is logged server-side; share the timestamp "
            "with your administrator."
        ),
    }
    if audit:
        body["upload_audit"] = audit
    return JSONResponse(status_code=500, content=body)


# AI egress refusals (llm/egress.py) and fail-closed provider selection
# (llm/providers/registry.py) surface as structured errors the web and
# iOS clients can act on: 412 keeps the pre-existing consent contract
# (`{"error": "phi_consent_required"}`), everything else is 403, and an
# unavailable provider is 503 so the client shows "not available" rather
# than a server error.
@app.exception_handler(LlmEgressDenied)
async def _llm_egress_denied_handler(
    request: Request, exc: LlmEgressDenied,
) -> JSONResponse:
    status_code = 412 if exc.code == "phi_consent_required" else 403
    return JSONResponse(
        status_code=status_code,
        content={"detail": {"error": exc.code, "message": exc.message}},
    )


@app.exception_handler(ProviderUnavailable)
async def _provider_unavailable_handler(
    request: Request, exc: ProviderUnavailable,
) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": {"error": "ai_provider_unavailable", "message": str(exc)}},
    )


# Same correlation for FastAPI's HTTPException path — without this,
# the 4xx responses iOS gets back (415/400/507/etc) carry only
# `{"detail": "..."}` and the client can't link them to its local
# batch state. iOS needs the echo on errors regardless of whether
# the error originated from our raise HTTPException(...) calls or
# from an unhandled exception.
@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(
    request: Request, exc: StarletteHTTPException,
) -> JSONResponse:
    audit = upload_audit_from_request(request)
    body: dict[str, object] = {"detail": exc.detail}
    if audit:
        body["upload_audit"] = audit
    return JSONResponse(
        status_code=exc.status_code,
        content=body,
        headers=getattr(exc, "headers", None) or {},
    )

app.include_router(health.router)
app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
app.include_router(account.router, prefix="/api/account", tags=["account"])
app.include_router(data_map.router, prefix="/api/account", tags=["account"])
app.include_router(model_runs.router, prefix="/api/model-runs", tags=["model-runs"])
app.include_router(auth_device.router, prefix="/api/auth/device", tags=["auth-device"])
app.include_router(auth_recovery.router, prefix="/api/auth", tags=["auth"])
app.include_router(consent.router, prefix="/api/consent", tags=["consent"])
app.include_router(sources.router, prefix="/api/sources", tags=["sources"])
app.include_router(topics.router, prefix="/api/topics", tags=["topics"])
app.include_router(facts.router, prefix="/api/facts", tags=["facts"])
app.include_router(ask.router, prefix="/api/ask", tags=["ask"])
app.include_router(audit.router, prefix="/api/audit", tags=["audit"])
app.include_router(connectors.router, prefix="/api/connectors", tags=["connectors"])
app.include_router(stats.router, prefix="/api/dashboard", tags=["dashboard"])
app.include_router(auto_export.router, prefix="/api/auto-export", tags=["auto-export"])
app.include_router(timeline.router, prefix="/api/timeline", tags=["timeline"])
app.include_router(discover.router, prefix="/api/discover", tags=["discover"])
app.include_router(healthkit_sync.router, prefix="/api/healthkit", tags=["healthkit"])
app.include_router(calendar.router, prefix="/api/calendar", tags=["calendar"])
app.include_router(
    calendar_google.router,
    prefix="/api/calendar/google",
    tags=["calendar"],
)
app.include_router(exports.router, prefix="/api/exports", tags=["exports"])
app.include_router(settings_routes.router, prefix="/api/settings", tags=["settings"])
app.include_router(sensemaking.router, prefix="/api", tags=["sensemaking"])
app.include_router(conversations.router, prefix="/api/conversations", tags=["conversations"])
app.include_router(episodes.router, prefix="/api/episodes", tags=["episodes"])
app.include_router(home_ai.router, prefix="/api/home", tags=["home"])
app.include_router(llm_providers.router, prefix="/api/llm-providers", tags=["llm-providers"])
app.include_router(instance.router, prefix="/api/instance", tags=["instance"])
app.include_router(invitations.router, prefix="/api/invitations", tags=["invitations"])
app.include_router(admin.router, prefix="/api/admin", tags=["admin"])
