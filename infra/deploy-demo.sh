#!/usr/bin/env bash
# OwnChart demo deploy: ship one committed git ref to the demo host, then
# on the remote: build, `alembic upgrade head` in the one-shot migrate
# container, `up -d`, then a fail-closed smoke (infra/post-deploy-smoke.sh:
# /readyz ready, alembic current == head, web /login 200, each retried).
# No backup step: the demo database holds synthetic data only.
#
# Usage:
#   bash infra/deploy-demo.sh             # full deploy of the local main branch
#   bash infra/deploy-demo.sh --ref <ref> # full deploy of a branch, tag or SHA
#   bash infra/deploy-demo.sh --dry-run   # show what rsync would change, then stop
#   bash infra/deploy-demo.sh --logs      # tail remote logs
#   bash infra/deploy-demo.sh --down      # stop remote stack
#
# The public demo runs what has been released, so with no --ref the deploy
# ships refs/heads/main, whatever branch is checked out. Running it from
# dev does not ship dev. Fetch and fast-forward local main first; the
# script does not talk to origin.
#
# What gets shipped: `git archive <sha>` of the resolved ref, unpacked into
# a temp dir and rsynced from there, plus the local infra/.env.demo by
# name. The deploy refuses to start when the working tree has uncommitted
# changes or untracked files; --logs and --down skip that check. rsync
# --delete never removes data/, data-demo/, infra/.env, infra/.env.demo,
# infra/config.yaml (host-owned; template infra/config.example.yaml),
# DEPLOYED.json or DEPLOY_HISTORY.jsonl on the host. After a successful
# rollout the host gets DEPLOYED.json (sha, ref, UTC time, operator), also
# appended to DEPLOY_HISTORY.jsonl.
#
# Smoke retry knobs: OWNCHART_SMOKE_ATTEMPTS (default 20),
# OWNCHART_SMOKE_INTERVAL seconds (default 3), OWNCHART_SMOKE_TIMEOUT
# seconds per request (default 5).
#
# Requires: infra/.env.demo and infra/deploy.env on the LOCAL host
# (both gitignored). See infra/.env.demo.example and
# infra/deploy.env.example for the shape. Exported variables work in
# place of infra/deploy.env. The demo host comes only from
# OWNCHART_DEMO_USER + OWNCHART_DEMO_HOST (+ optional OWNCHART_DEMO_DIR,
# default /opt/ownchart-demo; on a new host it must already exist or be
# writable by OWNCHART_DEMO_USER). OWNCHART_DEPLOY_* is never read
# here, so a half-set demo block cannot borrow the personal host or dir.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "${REPO_ROOT}/infra/deploy.env" ]]; then
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/infra/deploy.env"
fi

usage() {
  sed -n '8,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

MODE=deploy
DRY_RUN=0
REF=main
REF_GIVEN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --logs|--down) MODE="${1#--}" ;;
    --dry-run) DRY_RUN=1 ;;
    --ref)
      [[ $# -ge 2 ]] || { echo "--ref needs a value" >&2; exit 2; }
      REF="$2"; REF_GIVEN=1; shift ;;
    --ref=*) REF="${1#--ref=}"; REF_GIVEN=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done
if [[ "$MODE" != deploy && ( $DRY_RUN -eq 1 || $REF_GIVEN -eq 1 ) ]]; then
  echo "--${MODE} takes no other options" >&2
  exit 2
fi
# Letters, digits and . _ / ~ ^ @ { } -, not starting with '-': covers
# branches, tags, SHAs and HEAD~1, keeps option injection out of git and
# keeps the value JSON-safe for DEPLOYED.json.
ref_re='^[A-Za-z0-9][A-Za-z0-9._/~^@{}-]*$'
if [[ ! "$REF" =~ $ref_re ]]; then
  echo "--ref '${REF}' is not a valid git ref" >&2
  exit 2
fi

REMOTE_USER="${OWNCHART_DEMO_USER:-}"
REMOTE_HOST="${OWNCHART_DEMO_HOST:-}"
# Default matches where the live demo runs (DEVOPS.md: discovery
# /opt/ownchart-demo); a different dir would start a second stack under
# the same compose project name on an empty data-demo.
REMOTE_DIR="${OWNCHART_DEMO_DIR:-/opt/ownchart-demo}"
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
  echo "Set both OWNCHART_DEMO_USER and OWNCHART_DEMO_HOST (OWNCHART_DEPLOY_* is not used for the demo)." >&2
  echo "Put them in infra/deploy.env or export before running." >&2
  exit 1
fi
# Same rules as deploy.sh: no leading '-' (ssh option injection), no
# user@ or :path smuggled into the host.
if [[ ! "$REMOTE_USER" =~ ^[A-Za-z_][A-Za-z0-9._-]*$ ]]; then
  echo "OWNCHART_DEMO_USER is not a valid user name (got '${REMOTE_USER}')" >&2
  exit 1
fi
if [[ ! "$REMOTE_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; then
  echo "OWNCHART_DEMO_HOST is not a valid host name (got '${REMOTE_HOST}')" >&2
  exit 1
fi

# Same rule as deploy.sh: the remote commands and rsync both use this path.
case "$REMOTE_DIR" in
  *[[:space:]]*|[!/]*|'')
    echo "OWNCHART_DEMO_DIR must be an absolute path without spaces (got '${REMOTE_DIR}')" >&2
    exit 1
    ;;
esac

# Checked up front so a bad value fails before anything changes, but not
# for --logs/--down, which the smoke failure message tells you to run.
if [[ "$MODE" == deploy ]]; then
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

# --- stage the git ref ------------------------------------------------------
# Runs before anything touches the host. The staging dir is removed on
# every exit path, including Ctrl-C.
STAGE_DIR=""
cleanup_stage() {
  if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then
    rm -rf -- "$STAGE_DIR"
  fi
}
trap cleanup_stage EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ "$MODE" == deploy ]]; then
  top="$(git -C "$REPO_ROOT" rev-parse --show-toplevel 2>/dev/null || true)"
  if [[ -z "$top" || "$(cd "$top" && pwd -P)" != "$(cd "$REPO_ROOT" && pwd -P)" ]]; then
    echo "${REPO_ROOT} is not a git checkout; deploys ship a committed ref." >&2
    exit 1
  fi
  dirty="$(git -C "$REPO_ROOT" status --porcelain=v1 --untracked-files=normal --ignore-submodules=none)"
  if [[ -n "$dirty" ]]; then
    echo "Working tree is not clean. Commit or stash these first (nothing was sent to the host):" >&2
    printf '%s\n' "$dirty" | head -n 20 >&2
    exit 1
  fi
  # "main" (the default, or --ref main) names the branch outright: a bare
  # "main" would resolve a tag called main ahead of the branch, and
  # DEPLOYED.json would still say "main".
  if [[ "$REF" == main ]]; then
    resolve="refs/heads/main"
  else
    resolve="$REF"
  fi
  DEPLOY_SHA="$(git -C "$REPO_ROOT" rev-parse --verify --quiet "${resolve}^{commit}" || true)"
  if [[ ! "$DEPLOY_SHA" =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]]; then
    if [[ $REF_GIVEN -eq 1 ]]; then
      echo "--ref '${REF}' does not resolve to a commit." >&2
    else
      echo "No local main branch. The demo deploys main by default; create it" >&2
      echo "(git fetch origin && git branch main origin/main) or pass --ref <git-ref>." >&2
    fi
    exit 1
  fi
  if [[ ! -f "infra/.env.demo" ]]; then
    echo "Missing local infra/.env.demo (gitignored)." >&2
    echo "Copy infra/.env.demo.example, fill in real values, and re-run." >&2
    exit 1
  fi
  if [[ -s "$(git -C "$REPO_ROOT" rev-parse --git-path info/attributes)" ]]; then
    echo ".git/info/attributes is set; it would change what git archive exports. Remove it first." >&2
    exit 1
  fi
  STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/ownchart-deploy.XXXXXX")"
  # rsync -a copies this dir's mode onto the remote deploy dir; mktemp's
  # 0700 would lock other host users out of it.
  chmod 755 "$STAGE_DIR"
  # Local .git/info/attributes or core.attributesFile could add
  # export-ignore/export-subst rules the commit does not have.
  if ! git -C "$REPO_ROOT" -c tar.umask=0022 -c core.attributesFile=/dev/null archive --format=tar "$DEPLOY_SHA" | tar -x -f - -C "$STAGE_DIR"; then
    echo "could not export ${DEPLOY_SHA} with git archive" >&2
    exit 1
  fi
  echo "deploying ${REF} at ${DEPLOY_SHA}"
fi

# Paths on the host that rsync --delete must never remove. Rsync excludes
# protect the receiver side too (no --delete-excluded). Anchored, so a
# tracked directory called data/ deeper in the tree still ships; no
# trailing slash on data dirs, so a symlinked data dir is kept as well.
# --checksum because git archive gives every file the commit time.
RSYNC_PROTECT=(
  --exclude '/data'
  --exclude '/data-demo'
  --exclude '/infra/.env'
  --exclude '/infra/.env.demo'
  --exclude '/infra/config.yaml'
  --exclude '/DEPLOYED.json'
  --exclude '/DEPLOYED.json.tmp'
  --exclude '/DEPLOY_HISTORY.jsonl'
  --exclude '/.git/'
  --exclude '**/node_modules/'
  --exclude '**/.next/'
  --exclude '**/.venv/'
  --exclude '**/__pycache__/'
)

# Write DEPLOYED.json on the host and append it to DEPLOY_HISTORY.jsonl.
# Every field is either a hex SHA, a ref that passed ref_re, a date, a
# name stripped to [A-Za-z0-9._-] or true/false, so printf builds valid
# JSON. images_built=false (--no-build) means the containers may still run
# images built from an earlier SHA.
write_deploy_record() {
  local script_name="$1" images_built="$2" now user host
  now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  user="$(id -un 2>/dev/null | LC_ALL=C tr -cd 'A-Za-z0-9._-')"
  host="$(hostname -s 2>/dev/null | LC_ALL=C tr -cd 'A-Za-z0-9._-')"
  printf '{"sha":"%s","ref":"%s","deployed_at":"%s","operator":"%s@%s","script":"%s","images_built":%s}\n' \
    "$DEPLOY_SHA" "$REF" "$now" "$user" "$host" "$script_name" "$images_built" \
    | ssh "${REMOTE_USER}@${REMOTE_HOST}" \
      "umask 022 && cd ${REMOTE_DIR_Q} && cat > DEPLOYED.json.tmp && mv -f DEPLOYED.json.tmp DEPLOYED.json && cat DEPLOYED.json >> DEPLOY_HISTORY.jsonl"
}

if ! ssh -o ConnectTimeout=5 -o BatchMode=yes "${REMOTE_USER}@${REMOTE_HOST}" true 2>/dev/null; then
  echo "Cannot SSH to ${REMOTE_USER}@${REMOTE_HOST}." >&2
  exit 1
fi

DC_REMOTE="cd ${REMOTE_DIR_Q} && docker compose -f ${COMPOSE_FILE} --env-file ${ENV_FILE} --project-name ${PROJECT_NAME}"

case "$MODE" in
  logs)
    ssh "${REMOTE_USER}@${REMOTE_HOST}" "${DC_REMOTE} logs -f --tail=200"
    exit 0
    ;;
  down)
    ssh "${REMOTE_USER}@${REMOTE_HOST}" "${DC_REMOTE} down"
    exit 0
    ;;
esac

if [[ $DRY_RUN -eq 1 ]]; then
  echo "dry run: changes rsync would make on ${REMOTE_HOST}:${REMOTE_DIR} (lines starting *deleting are removals)"
  rsync -az --checksum --delete -n --itemize-changes "${RSYNC_PROTECT[@]}" \
    "${STAGE_DIR}/" "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"
  echo "dry run only; nothing was changed on the host"
  exit 0
fi

echo "rsync ${DEPLOY_SHA} to ${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}"
ssh "${REMOTE_USER}@${REMOTE_HOST}" "mkdir -p ${REMOTE_DIR_Q}"
# The api/worker run as uid 1000 and write under /data (= data-demo).
# Create the subdirectories they need and hand them to that uid, or
# /readyz reports storage degraded and any write (model-run receipts,
# renders) fails on a root-owned mount. Postgres keeps its own dir.
ssh "${REMOTE_USER}@${REMOTE_HOST}" "mkdir -p ${REMOTE_DIR_Q}/data-demo/evidence ${REMOTE_DIR_Q}/data-demo/renders ${REMOTE_DIR_Q}/data-demo/exports ${REMOTE_DIR_Q}/data-demo/model_runs ${REMOTE_DIR_Q}/data-demo/directories && chown 1000:1000 ${REMOTE_DIR_Q}/data-demo/evidence ${REMOTE_DIR_Q}/data-demo/renders ${REMOTE_DIR_Q}/data-demo/exports ${REMOTE_DIR_Q}/data-demo/model_runs ${REMOTE_DIR_Q}/data-demo/directories"
# The demo bundle (infra/demo_data/) is tracked, so it ships with the tree.
rsync -az --checksum --delete "${RSYNC_PROTECT[@]}" \
  "${STAGE_DIR}/" "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"

# The demo env file is gitignored, so it is pushed by name. It never comes
# from the staged tree, and the tree rsync above leaves the host copy alone.
rsync -az infra/.env.demo "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/infra/.env.demo"

if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" "test -f ${REMOTE_DIR_Q}/infra/config.yaml"; then
  echo "WARNING: ${REMOTE_HOST}:${REMOTE_DIR}/infra/config.yaml is missing; the demo will run on built-in defaults." >&2
  echo "It is host-owned and not shipped from git: copy infra/config.example.yaml there and edit it." >&2
fi

echo "build on remote"
ssh "${REMOTE_USER}@${REMOTE_HOST}" "${DC_REMOTE} build"

# postgres alone first. compose recreates it only when its image, config or
# networks changed (e.g. the move onto the internal data network,
# ownchart#47) and keeps the bind-mounted data either way.
echo "migrate on remote (alembic upgrade head)"
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "${DC_REMOTE} up -d --wait postgres && ${DC_REMOTE} run --rm -T --no-deps migrate </dev/null"; then
  echo "Migration failed. Demo deploy aborted; api/worker/web were not rolled out." >&2
  echo "postgres may have been recreated with the new compose config; fix the cause and rerun." >&2
  echo "To go back to a ref older than the data network (ownchart#47), run --down first." >&2
  exit 1
fi

echo "up on remote"
ssh "${REMOTE_USER}@${REMOTE_HOST}" "${DC_REMOTE} up -d"

record_failed=0
if ! write_deploy_record deploy-demo.sh true; then
  echo "could not write DEPLOYED.json on the host; ${DEPLOY_SHA} is rolled out but unrecorded." >&2
  record_failed=1
fi

# Fails the deploy unless the new stack serves. Runs on the host because
# the api port is published on loopback only.
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "bash ${REMOTE_DIR_Q}/infra/post-deploy-smoke.sh ${REMOTE_DIR_Q} ${COMPOSE_FILE} ${ENV_FILE} ${PROJECT_NAME} ${SMOKE_API_PORT} ${SMOKE_WEB_PORT} ${SMOKE_ATTEMPTS} ${SMOKE_INTERVAL} ${SMOKE_TIMEOUT}"; then
  echo "Post-deploy smoke failed: the new demo containers are up but not serving correctly." >&2
  echo "Inspect with 'bash infra/deploy-demo.sh --logs'. The demo has no pre-deploy backup" >&2
  echo "(synthetic data only); redeploy the last good commit to recover." >&2
  exit 1
fi
if [[ $record_failed -ne 0 ]]; then
  exit 1
fi
echo "Demo deploy complete at ${DEPLOY_SHA} (${REF}). TLS check (demo.ownchart.me): verify NPM forwarder + DNS once live."
