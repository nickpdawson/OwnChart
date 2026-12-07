#!/usr/bin/env bash
# OwnChart deploy: rsync the repo to the host, build, back up, migrate, roll out.
#
# Usage:
#   bash infra/deploy.sh                  # full deploy
#   bash infra/deploy.sh --no-build       # rsync + up without rebuilding images
#   bash infra/deploy.sh --logs           # tail remote logs
#   bash infra/deploy.sh --down           # stop remote stack (does NOT delete data)
#
# Order on every path that runs `compose up` (full and --no-build):
#   1. build images (skipped with --no-build)
#   2. verified pg_dump of the existing database (infra/pre-deploy-backup.sh)
#   3. `alembic upgrade head` in a one-shot migrate container
#   4. `compose up -d` rolls out api/worker/web
#   5. post-deploy smoke (infra/post-deploy-smoke.sh): /readyz ready,
#      alembic current == head, web /login 200, each retried
# A failure in 1-3 stops the deploy while the old api/worker/web keep
# running. A failure in 4-5 exits non-zero with the new containers in
# place; the pre-deploy dump is the restore point. The api container
# itself never migrates (see the migrate service in
# infra/docker-compose.yml).
#
# Smoke retry knobs (env or infra/deploy.env): OWNCHART_SMOKE_ATTEMPTS
# (default 20), OWNCHART_SMOKE_INTERVAL seconds between attempts (default
# 3), OWNCHART_SMOKE_TIMEOUT seconds per request (default 5).
#
# This script never prints secrets and never commits .env to git. Secret
# values reach the remote over ssh stdin, never in ssh argv.

set -euo pipefail

# Configure your deploy target via env vars or a local infra/deploy.env
# file (gitignored). Source the local file FIRST so its values take
# precedence over any stale ones in the parent shell — and so the
# REMOTE_DIR default below sees the resolved REMOTE_USER.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "${REPO_ROOT}/infra/deploy.env" ]]; then
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/infra/deploy.env"
fi

REMOTE_USER="${OWNCHART_DEPLOY_USER:-}"
REMOTE_HOST="${OWNCHART_DEPLOY_HOST:-}"
REMOTE_DIR="${OWNCHART_DEPLOY_DIR:-/home/${REMOTE_USER}/ownchart}"
REMOTE_DIR_Q="$(printf '%q' "$REMOTE_DIR")"
BACKUP_KEEP="${OWNCHART_BACKUP_KEEP:-14}"
SMOKE_ATTEMPTS="${OWNCHART_SMOKE_ATTEMPTS:-20}"
SMOKE_INTERVAL="${OWNCHART_SMOKE_INTERVAL:-3}"
SMOKE_TIMEOUT="${OWNCHART_SMOKE_TIMEOUT:-5}"
# Published ports in infra/docker-compose.yml (api on loopback only).
SMOKE_API_PORT=8801
SMOKE_WEB_PORT=8800

if [[ -z "$REMOTE_USER" || -z "$REMOTE_HOST" ]]; then
  echo "Set OWNCHART_DEPLOY_USER and OWNCHART_DEPLOY_HOST" >&2
  echo "(export them, or drop them in infra/deploy.env)" >&2
  exit 1
fi

# The remote commands escape this path with %q, but rsync's remote-path
# handling and %q's treatment of a leading ~ differ between versions.
case "$REMOTE_DIR" in
  *[[:space:]]*|[!/]*|'')
    echo "OWNCHART_DEPLOY_DIR must be an absolute path without spaces (got '${REMOTE_DIR}')" >&2
    exit 1
    ;;
esac

case "$BACKUP_KEEP" in
  ''|*[!0-9]*|0*)
    echo "OWNCHART_BACKUP_KEEP must be a positive integer (got '${BACKUP_KEEP}')" >&2
    exit 1
    ;;
esac

# Checked up front so a bad value fails before anything changes, but not
# for --logs/--down, which the smoke failure message tells you to run.
if [[ "${1:-}" != --logs && "${1:-}" != --down ]]; then
  for knob in SMOKE_ATTEMPTS SMOKE_TIMEOUT; do
    case "${!knob}" in
      ''|*[!0-9]*|0*)
        echo "OWNCHART_${knob} must be a positive integer (got '${!knob}')" >&2
        exit 1
        ;;
    esac
  done
  case "$SMOKE_INTERVAL" in
    0) ;;
    ''|*[!0-9]*|0*)
      echo "OWNCHART_SMOKE_INTERVAL must be a non-negative integer (got '${SMOKE_INTERVAL}')" >&2
      exit 1
      ;;
  esac
fi

cd "$REPO_ROOT"

# Random [A-Za-z0-9_-] string of length $1. `head` closing the pipe kills
# `tr` with SIGPIPE, which pipefail would turn into a failed deploy, so
# pipefail is off inside the substitution and the length is checked instead.
rand_token() {
  local out
  out="$(set +o pipefail; LC_ALL=C tr -dc 'A-Za-z0-9_-' </dev/urandom | head -c "$1")"
  [[ ${#out} -eq $1 ]] || { echo "❌ could not generate a random token" >&2; exit 1; }
  printf '%s' "$out"
}

# Replace or add KEY=value in the remote infra/.env. The value goes over
# ssh stdin so it never appears in argv or the remote process table. grep
# exits 1 when it selects no lines, which is fine; 2 means it could not
# read .env, and then the file is left alone instead of being replaced by
# a one-line copy.
remote_env_upsert() {
  local key="$1" value="$2"
  printf '%s=%s\n' "$key" "$value" | ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "umask 077 && cd ${REMOTE_DIR_Q} && { grep -v '^${key}=' infra/.env > infra/.env.upsert; [ \$? -le 1 ]; } && cat >> infra/.env.upsert && mv infra/.env.upsert infra/.env || { rm -f infra/.env.upsert; exit 1; }" \
    || { echo "❌ could not update ${key} in remote infra/.env; it was left as it was" >&2; exit 1; }
}

# --- preflight -------------------------------------------------------------
if ! ssh -o ConnectTimeout=5 -o BatchMode=yes "${REMOTE_USER}@${REMOTE_HOST}" true 2>/dev/null; then
  echo "❌ Cannot SSH to ${REMOTE_USER}@${REMOTE_HOST}." >&2
  echo "   Check your SSH agent and that the host accepts your key." >&2
  exit 1
fi

: "${ANTHROPIC_KEY_VAL:=}"
# The key file is a convenience for refreshing ANTHROPIC_API_KEY on
# the remote. Check both the legacy repo-root path and the
# "Working Docs/" scratchpad (Nick's preferred location for
# sensitive dev files). When absent or empty, skip the refresh and
# leave the existing remote value alone — the user may have
# intentionally omitted it (e.g. credits not repaired, BYOK
# rotation in flight).
for candidate in "${REPO_ROOT}/anthropic_dev_key.txt" "${REPO_ROOT}/Working Docs/anthropic_dev_key.txt"; do
  if [[ -s "$candidate" ]]; then
    ANTHROPIC_KEY_VAL="$(tr -d '[:space:]' < "$candidate")"
    echo "→ using anthropic_dev_key.txt from: $candidate"
    break
  fi
done
if [[ -z "$ANTHROPIC_KEY_VAL" ]]; then
  echo "→ no anthropic_dev_key.txt found — leaving remote ANTHROPIC_API_KEY untouched"
fi

case "${1:-}" in
  --logs)
    ssh "${REMOTE_USER}@${REMOTE_HOST}" \
      "cd ${REMOTE_DIR_Q} && docker compose -f infra/docker-compose.yml --env-file infra/.env logs -f --tail=200"
    exit 0
    ;;
  --down)
    ssh "${REMOTE_USER}@${REMOTE_HOST}" \
      "cd ${REMOTE_DIR_Q} && docker compose -f infra/docker-compose.yml --env-file infra/.env down"
    exit 0
    ;;
esac

# --- rsync ------------------------------------------------------------------
echo "→ rsync repo to ${REMOTE_HOST}:${REMOTE_DIR}"
# Pre-create data subdirs as administrator (matches container UID 1000) so
# the bind mount inherits admin ownership instead of root from the docker daemon.
ssh "${REMOTE_USER}@${REMOTE_HOST}" "mkdir -p ${REMOTE_DIR_Q}/data/evidence ${REMOTE_DIR_Q}/data/renders ${REMOTE_DIR_Q}/data/exports ${REMOTE_DIR_Q}/data/backups ${REMOTE_DIR_Q}/data/model_runs ${REMOTE_DIR_Q}/data/directories"

rsync -az --delete \
  --exclude '.git/' \
  --exclude 'data/' \
  --exclude '**/node_modules/' \
  --exclude '**/.next/' \
  --exclude '**/.venv/' \
  --exclude '**/__pycache__/' \
  --exclude '**/.pytest_cache/' \
  --exclude '**/.mypy_cache/' \
  --exclude '**/.ruff_cache/' \
  --exclude 'anthropic_dev_key.txt' \
  --exclude 'Working Docs/' \
  --exclude 'private/' \
  --exclude 'athena.txt' \
  --exclude 'infra/.env' \
  --exclude '*.log' \
  ./ "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"

# --- write infra/.env on the remote ----------------------------------------
# Generate fresh secrets the first time; on subsequent deploys, leave the
# existing infra/.env alone so the Postgres password stays consistent with
# the data volume.
echo "→ checking remote infra/.env"

# ANTHROPIC_KEY_VAL is set above (empty when the local key file is
# absent — the remote .env stays untouched in that case).

# Disable -e for this lookup so an absent file doesn't abort.
set +e
remote_env_exists=$(ssh "${REMOTE_USER}@${REMOTE_HOST}" "test -f ${REMOTE_DIR_Q}/infra/.env && echo yes || echo no")
ssh_rc=$?
set -e
if [[ $ssh_rc -ne 0 ]]; then
  echo "❌ ssh lookup of remote .env failed (rc=$ssh_rc)" >&2
  exit 1
fi

if [[ "$remote_env_exists" == "yes" ]]; then
  if [[ -n "$ANTHROPIC_KEY_VAL" ]]; then
    echo "→ remote infra/.env exists — refreshing ANTHROPIC_API_KEY (preserving Postgres + session + token DEK)"
    remote_env_upsert ANTHROPIC_API_KEY "$ANTHROPIC_KEY_VAL"
  else
    echo "→ remote infra/.env exists — local key file absent, leaving ANTHROPIC_API_KEY as-is"
  fi

  # Backfill OWNCHART_TOKEN_DEK if absent (older deployments). Generate
  # ONLY when missing — losing the DEK invalidates encrypted tokens.
  has_dek=$(ssh "${REMOTE_USER}@${REMOTE_HOST}" "grep -c '^OWNCHART_TOKEN_DEK=' ${REMOTE_DIR_Q}/infra/.env || true")
  if [[ "$has_dek" == "0" ]]; then
    echo "→ adding OWNCHART_TOKEN_DEK to existing .env (one-time)"
    NEW_DEK="$(LC_ALL=C dd if=/dev/urandom bs=32 count=1 2>/dev/null | base64 | tr -d '\n')"
    remote_env_upsert OWNCHART_TOKEN_DEK "$NEW_DEK"
  fi

  # Backfill OWNCHART_AUTO_EXPORT_TOKEN if absent. This is the bearer
  # the Health Auto Export iOS app sends. Generate once and persist;
  # rotating it requires reconfiguring the iOS app, so we don't churn.
  has_aet=$(ssh "${REMOTE_USER}@${REMOTE_HOST}" "grep -c '^OWNCHART_AUTO_EXPORT_TOKEN=' ${REMOTE_DIR_Q}/infra/.env || true")
  if [[ "$has_aet" == "0" ]]; then
    echo "→ adding OWNCHART_AUTO_EXPORT_TOKEN to existing .env (one-time)"
    NEW_AET="$(rand_token 48)"
    remote_env_upsert OWNCHART_AUTO_EXPORT_TOKEN "$NEW_AET"
  fi

  # Upsert OWNCHART_SMTP_PASSWORD from infra/deploy.env.
  if [[ -n "${OWNCHART_SMTP_PASSWORD:-}" ]]; then
    echo "→ upserting OWNCHART_SMTP_PASSWORD in remote .env"
    remote_env_upsert OWNCHART_SMTP_PASSWORD "$OWNCHART_SMTP_PASSWORD"
  fi
else
  echo "→ writing fresh remote infra/.env"
  PG_PASSWORD="$(rand_token 32)"
  SESSION_SECRET_VAL="$(rand_token 64)"
  TOKEN_DEK="$(LC_ALL=C dd if=/dev/urandom bs=32 count=1 2>/dev/null | base64 | tr -d '\n')"
  AUTO_EXPORT_TOKEN="$(rand_token 48)"
  ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "umask 077 && cat > ${REMOTE_DIR_Q}/infra/.env" <<EOF
POSTGRES_USER=ownchart
POSTGRES_PASSWORD=${PG_PASSWORD}
POSTGRES_DB=ownchart

OWNCHART_ENV=prod
OWNCHART_DEBUG_PAYLOADS=false

SESSION_SECRET=${SESSION_SECRET_VAL}

# Encrypts OAuth tokens (provider_connections) at rest. Losing this
# invalidates every connected provider — preserve across deploys.
OWNCHART_TOKEN_DEK=${TOKEN_DEK}

OWNCHART_PUBLIC_BASE_URL=${OWNCHART_PUBLIC_BASE_URL:-http://localhost:8080}

# Bearer the Health Auto Export iOS app sends to /api/auto-export/push.
# Reconfigure the iOS app if you ever rotate this.
OWNCHART_AUTO_EXPORT_TOKEN=${AUTO_EXPORT_TOKEN}

ANTHROPIC_API_KEY=${ANTHROPIC_KEY_VAL}
ANTHROPIC_DEFAULT_MODEL=claude-opus-4-7
ANTHROPIC_VISION_MODEL=claude-opus-4-7

# Outbound mail password (mailcow @ ownchart.me). Non-secret SMTP config
# (host/port/from) lives in infra/config.yaml; only the password is here.
OWNCHART_SMTP_PASSWORD=${OWNCHART_SMTP_PASSWORD:-}
EOF
fi

REMOTE_COMPOSE="cd ${REMOTE_DIR_Q} && docker compose -f infra/docker-compose.yml --env-file infra/.env"

# --- build -------------------------------------------------------------------
# Build before the backup so a broken image fails the deploy early and the
# backup is as close as possible to the migration.
if [[ "${1:-}" != "--no-build" ]]; then
  echo "→ remote: build images"
  if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" "${REMOTE_COMPOSE} build"; then
    echo "❌ Image build failed. Deploy aborted; nothing was backed up, migrated or restarted." >&2
    exit 1
  fi
fi

# --- pre-deploy backup ------------------------------------------------------
# On any failure stop here, before the migration and before any app
# container is touched.
echo "→ pre-deploy Postgres backup (keeping ${BACKUP_KEEP})"
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "bash ${REMOTE_DIR_Q}/infra/pre-deploy-backup.sh ${REMOTE_DIR_Q} ${BACKUP_KEEP}"; then
  echo "❌ Pre-deploy backup failed. Deploy aborted; api/worker/web were not restarted and no migration ran." >&2
  echo "   Fix the backup (disk space, postgres health) and rerun. See the messages above." >&2
  exit 1
fi

# --- migrate -----------------------------------------------------------------
# Postgres first (alone, and not recreated, so the migration runs against
# the server that was just backed up), then the one-shot migrate container.
# The old api/worker/web keep serving until the rollout below.
echo "→ remote: alembic upgrade head (migrate service)"
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "${REMOTE_COMPOSE} up -d --no-recreate --wait postgres && ${REMOTE_COMPOSE} run --rm -T --no-deps migrate </dev/null"; then
  echo "❌ Migration failed. Deploy aborted; api/worker/web were not rolled out." >&2
  echo "   The pre-deploy dump is in data/backups/ on the host if the schema needs restoring." >&2
  exit 1
fi

# --- roll out ---------------------------------------------------------------
# Images are already built; `up` re-runs migrate as a no-op before api/worker.
echo "→ remote: docker compose up -d"
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" "${REMOTE_COMPOSE} up -d"; then
  echo "❌ Rollout failed after a successful migration. Check 'bash infra/deploy.sh --logs';" >&2
  echo "   the pre-deploy dump is in data/backups/ on the host." >&2
  exit 1
fi

# --- post-deploy smoke -------------------------------------------------------
# Fails the deploy unless the new stack serves: /readyz ready, the schema at
# the image's single alembic head, and the web login page. Runs on the host
# because the api port is published on loopback only.
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "bash ${REMOTE_DIR_Q}/infra/post-deploy-smoke.sh ${REMOTE_DIR_Q} infra/docker-compose.yml infra/.env - ${SMOKE_API_PORT} ${SMOKE_WEB_PORT} ${SMOKE_ATTEMPTS} ${SMOKE_INTERVAL} ${SMOKE_TIMEOUT}"; then
  echo "❌ Post-deploy smoke failed: the new containers are up but not serving correctly." >&2
  echo "   Inspect with 'bash infra/deploy.sh --logs'. The pre-deploy dump in" >&2
  echo "   data/backups/ on the host is the restore point if the migration is at fault." >&2
  exit 1
fi
echo "✅ deploy complete"
