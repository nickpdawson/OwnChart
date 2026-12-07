# OwnChart API container
# Multi-stage with uv for fast, deterministic builds.
#
# Base images are pinned to an exact tag plus the multi-arch index digest
# (linux/amd64 + linux/arm64), ownchart#47. Bump tag and digest together.
# Astral stopped publishing versioned python3.12-bookworm-slim uv images
# after 0.9.30; the floating python3.12-bookworm-slim tag still points at
# that same digest, so this pin matches what the build already used.

FROM ghcr.io/astral-sh/uv:0.9.30-python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58 AS builder

WORKDIR /app

# System deps for native wheels we actually use:
# - lxml (libxml2/libxslt)
# - PyMuPDF ships its own libs but needs build essentials on slim
# - psycopg/asyncpg builds cleanly without extras
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libxml2-dev \
    libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv

# Require the lockfile explicitly (no glob) so a missing uv.lock fails the
# COPY, and `--frozen` with no fallback so a stale lock fails the build loudly
# instead of silently resolving fresh dependencies.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY ownchart ./ownchart
COPY alembic.ini ./
COPY alembic ./alembic
RUN uv sync --frozen --no-dev

# --- runtime stage -----------------------------------------------------------
FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime

# Tesseract + poppler are intentionally NOT installed here.
# The worker image (later) will install them; the API stays lean.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libxml2 \
    libxslt1.1 \
    curl \
    tesseract-ocr \
    tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --create-home --uid 1000 ownchart

WORKDIR /app
COPY --from=builder --chown=ownchart:ownchart /opt/venv /opt/venv
COPY --from=builder --chown=ownchart:ownchart /app /app

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

USER ownchart

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://localhost:8000/healthz || exit 1

CMD ["uvicorn", "ownchart.main:app", "--host", "0.0.0.0", "--port", "8000"]
