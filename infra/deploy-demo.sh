#!/usr/bin/env bash
# OwnChart demo deploy — rsync repo to the demo host, then on the remote:
# build, `alembic upgrade head` in the one-shot migrate container, `up -d`,
# then a fail-closed smoke (infra/post-deploy-smoke.sh: /readyz ready,
# alembic current == head, web /login 200, each retried).
# No backup step: the demo database holds synthetic data only.
#
# Smoke retry knobs: OWNCHART_SMOKE_ATTEMPTS (default 20),
# OWNCHART_SMOKE_INTERVAL seconds (default 3), OWNCHART_SMOKE_TIMEOUT
# seconds per request (default 5).
#
# Usage:
#   bash infra/deploy-demo.sh             # full deploy
#   bash infra/deploy-demo.sh --logs      # tail remote logs
#   bash infra/deploy-demo.sh --down      # stop remote stack
#
# Requires: infra/.env.demo and infra/deploy.env on the LOCAL host
# (both gitignored). See infra/.env.demo.example and
# infra/deploy.env.example for the shape.

set -euo pipefail

# Reuse the same deploy.env layout as production. The demo deploy
# uses the OWNCHART_DEMO_HOST var (falls back to OWNCHART_DEPLOY_HOST
# so a single-host setup doesn't need a separate file).
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "${REPO_ROOT}/infra/deploy.env" ]]; then
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/infra/deploy.env"
fi

REMOTE_USER="${OWNCHART_DEMO_USER:-${OWNCHART_DEPLOY_USER:-}}"
REMOTE_HOST="${OWNCHART_DEMO_HOST:-${OWNCHART_DEPLOY_HOST:-}}"
REMOTE_DIR="${OWNCHART_DEMO_DIR:-${OWNCHART_DEPLOY_DIR:-/home/${REMOTE_USER}/ownchart-demo}}"
PROJECT_NAME="ownchart-demo"
COMPOSE_FILE="infra/docker-compose.demo.yml"
ENV_FILE="infra/.env.demo"
REMOTE_DIR_Q="$(printf '%q' "$REMOTE_DIR")"
SMOKE_ATTEMPTS="${OWNCHART_SMOKE_ATTEMPTS:-20}"
SMOKE_INTERVAL="${OWNCHART_SMOKE_INTERVAL:-3}"
SMOKE_TIMEOUT="${OWNCHART_SMOKE_TIMEOUT:-5}"
# Published ports in infra/docker-compose.demo.yml (api on loopback only).
SMOKE_API_PORT=9981
SMOKE_WEB_PORT=9988

if [[ -z "$REMOTE_USER" || -z "$REMOTE_HOST" ]]; then
  echo "Set OWNCHART_DEMO_HOST + OWNCHART_DEMO_USER (or the OWNCHART_DEPLOY_* equivalents)." >&2
  echo "Put them in infra/deploy.env or export before running." >&2
  exit 1
fi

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

if ! ssh -o ConnectTimeout=5 -o BatchMode=yes "${REMOTE_USER}@${REMOTE_HOST}" true 2>/dev/null; then
  echo "Cannot SSH to ${REMOTE_USER}@${REMOTE_HOST}." >&2
  exit 1
fi

DC_REMOTE="cd ${REMOTE_DIR} && docker compose -f ${COMPOSE_FILE} --env-file ${ENV_FILE} --project-name ${PROJECT_NAME}"

case "${1:-}" in
  --logs)
    ssh "${REMOTE_USER}@${REMOTE_HOST}" "${DC_REMOTE} logs -f --tail=200"
    exit 0
    ;;
  --down)
    ssh "${REMOTE_USER}@${REMOTE_HOST}" "${DC_REMOTE} down"
    exit 0
    ;;
esac

if [[ ! -f "infra/.env.demo" ]]; then
  echo "Missing local infra/.env.demo (gitignored)." >&2
  echo "Copy infra/.env.demo.example, fill in real values, and re-run." >&2
  exit 1
fi

echo "rsync repo to ${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}"
ssh "${REMOTE_USER}@${REMOTE_HOST}" "mkdir -p ${REMOTE_DIR}"
# The api/worker run as uid 1000 and write under /data (= data-demo).
# Create the subdirectories they need and hand them to that uid, or
# /readyz reports storage degraded and any write (model-run receipts,
# renders) fails on a root-owned mount. Postgres keeps its own dir.
ssh "${REMOTE_USER}@${REMOTE_HOST}" "mkdir -p ${REMOTE_DIR}/data-demo/evidence ${REMOTE_DIR}/data-demo/renders ${REMOTE_DIR}/data-demo/exports ${REMOTE_DIR}/data-demo/model_runs ${REMOTE_DIR}/data-demo/directories && chown 1000:1000 ${REMOTE_DIR}/data-demo/evidence ${REMOTE_DIR}/data-demo/renders ${REMOTE_DIR}/data-demo/exports ${REMOTE_DIR}/data-demo/model_runs ${REMOTE_DIR}/data-demo/directories"
rsync -az --delete \
  --exclude '.git' \
  --exclude 'node_modules' \
  --exclude '__pycache__' \
  --exclude '.next' \
  --exclude 'data' \
  --exclude 'data-demo' \
  --exclude '.DS_Store' \
  --exclude 'anthropic_dev_key.txt' \
  --exclude 'Working Docs/' \
  --exclude 'private/' \
  --exclude 'athena.txt' \
  --exclude 'infra/.env' \
  ./ "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"

# Push the demo env file separately (rsync excluded it from the
# generic --exclude above to avoid leaking prod secrets if both
# files happen to live in the same tree).
rsync -az infra/.env.demo "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/infra/.env.demo"

# Optional: ship the demo bundle if present locally.
if [[ -f "infra/demo_data/sample_patient.json" ]]; then
  rsync -az infra/demo_data/ "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/infra/demo_data/"
fi

echo "build on remote"
ssh "${REMOTE_USER}@${REMOTE_HOST}" "${DC_REMOTE} build"

echo "migrate on remote (alembic upgrade head)"
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "${DC_REMOTE} up -d --no-recreate --wait postgres && ${DC_REMOTE} run --rm -T --no-deps migrate </dev/null"; then
  echo "Migration failed. Demo deploy aborted; api/worker/web were not rolled out." >&2
  exit 1
fi

echo "up on remote"
ssh "${REMOTE_USER}@${REMOTE_HOST}" "${DC_REMOTE} up -d"

# Fails the deploy unless the new stack serves. Runs on the host because
# the api port is published on loopback only.
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "bash ${REMOTE_DIR_Q}/infra/post-deploy-smoke.sh ${REMOTE_DIR_Q} ${COMPOSE_FILE} ${ENV_FILE} ${PROJECT_NAME} ${SMOKE_API_PORT} ${SMOKE_WEB_PORT} ${SMOKE_ATTEMPTS} ${SMOKE_INTERVAL} ${SMOKE_TIMEOUT}"; then
  echo "Post-deploy smoke failed: the new demo containers are up but not serving correctly." >&2
  echo "Inspect with 'bash infra/deploy-demo.sh --logs'. The demo has no pre-deploy backup" >&2
  echo "(synthetic data only); redeploy the last good commit to recover." >&2
  exit 1
fi
echo "Demo deploy complete. TLS check (demo.ownchart.me): verify NPM forwarder + DNS once live."
