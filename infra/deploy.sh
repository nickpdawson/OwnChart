#!/usr/bin/env bash
# OwnChart deploy: ship one committed git ref to the host, build, back up,
# migrate, roll out.
#
# Usage:
#   bash infra/deploy.sh                  # full deploy of HEAD
#   bash infra/deploy.sh --target <name>  # deploy to a named target (combines with all below)
#   bash infra/deploy.sh --ref <ref>      # full deploy of a branch, tag or SHA
#   bash infra/deploy.sh --no-build       # rsync + up without rebuilding images
#   bash infra/deploy.sh --dry-run        # show what rsync would change, then stop
#   bash infra/deploy.sh --logs           # tail remote logs
#   bash infra/deploy.sh --down           # stop remote stack (does NOT delete data)
#
# Targets (ownchart#16): infra/deploy.env can hold one block per host,
# OWNCHART_<NAME>_{USER,HOST,DIR,PUBLIC_BASE_URL,SMTP_PASSWORD}, where
# <NAME> is the target name upper-cased with '-' turned into '_' (personal
# -> OWNCHART_PERSONAL_*, levi -> OWNCHART_LEVI_*). With --target <name>
# only that block is read: if its USER or HOST is unset the deploy stops,
# and it never falls back to OWNCHART_DEPLOY_* or another target. DIR
# defaults to /home/<USER>/ownchart. Without --target the target is, in
# order: OWNCHART_DEFAULT_TARGET; the legacy OWNCHART_DEPLOY_* block when
# no named block exists; the only named block when there is exactly one
# and no legacy block. Anything else is ambiguous and stops; a block with
# only some of its variables set still counts as a block. The resolved
# target is printed first and recorded in DEPLOYED.json.
#
# What gets shipped: `git archive <sha>` of the resolved ref, unpacked into
# a temp dir and rsynced from there. Untracked and ignored files in the
# working tree (Working Docs/, private/, infra/deploy.env, infra/.env.demo,
# key files, docs/) never reach the host. The deploy refuses to start when
# the working tree has uncommitted changes or untracked files, so "what is
# on the host" is always "what is in git at that SHA". --logs and --down
# skip that check.
#
# Host-owned files that rsync --delete never touches: data/, data-demo/,
# infra/.env, infra/.env.demo, infra/config.yaml, DEPLOYED.json and
# DEPLOY_HISTORY.jsonl. infra/config.yaml is per-instance and not in git:
# edit it on the host (template: infra/config.example.yaml).
#
# After a successful rollout the host gets DEPLOYED.json (sha, ref, target,
# UTC time, operator) in the deploy dir, and the same line is appended to
# DEPLOY_HISTORY.jsonl.
#
# Order on every path that runs `compose up` (full and --no-build):
#   1. build images (skipped with --no-build)
#   2. verified pg_dump of the existing database (infra/pre-deploy-backup.sh)
#   3. postgres alone (recreated only if its compose config changed), then
#      `alembic upgrade head` in a one-shot migrate container
#   4. `compose up -d` rolls out api/worker/web, then DEPLOYED.json is written
#   5. post-deploy smoke (infra/post-deploy-smoke.sh): /readyz ready,
#      alembic current == head, web /login 200, each retried
# A failure in 1-3 stops the deploy while the old api/worker/web keep
# running (after a postgres network change in step 3 they keep running but
# cannot reach the database until a deploy completes). A failure in 4-5
# exits non-zero with the new containers in place; the pre-deploy dump is
# the restore point. The api container itself never migrates (see the
# migrate service in infra/docker-compose.yml).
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

usage() {
  sed -n '5,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

MODE=deploy
NO_BUILD=0
DRY_RUN=0
REF=HEAD
REF_GIVEN=0
TARGET=""
TARGET_GIVEN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --logs|--down) MODE="${1#--}" ;;
    --no-build) NO_BUILD=1 ;;
    --dry-run) DRY_RUN=1 ;;
    --ref)
      [[ $# -ge 2 ]] || { echo "--ref needs a value" >&2; exit 2; }
      REF="$2"; REF_GIVEN=1; shift ;;
    --ref=*) REF="${1#--ref=}"; REF_GIVEN=1 ;;
    --target)
      [[ $# -ge 2 ]] || { echo "--target needs a value" >&2; exit 2; }
      [[ $TARGET_GIVEN -eq 0 ]] || { echo "--target given twice" >&2; exit 2; }
      TARGET="$2"; TARGET_GIVEN=1; shift ;;
    --target=*)
      [[ $TARGET_GIVEN -eq 0 ]] || { echo "--target given twice" >&2; exit 2; }
      TARGET="${1#--target=}"; TARGET_GIVEN=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done
if [[ "$MODE" != deploy && ( $NO_BUILD -eq 1 || $DRY_RUN -eq 1 || $REF_GIVEN -eq 1 ) ]]; then
  echo "--${MODE} takes no other options except --target" >&2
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

# --- resolve the deploy target --------------------------------------------
# Lower-case letters, digits, '_' and '-', starting with a letter. The name
# becomes part of a shell variable name and a JSON string, so nothing else
# gets through. Reserved names would read another script's or setting's
# variables: demo is deploy-demo.sh's OWNCHART_DEMO_*, deploy is the
# legacy block, the rest prefix unrelated OWNCHART_* settings.
target_re='^[a-z][a-z0-9_-]*$'
reserved_targets=" deploy demo default legacy smoke backup smtp public token auto data "

# OWNCHART_<STEM>_* prefix for a validated target name. tr, not ${x^^}:
# macOS ships bash 3.2.
target_stem() {
  printf '%s' "$1" | LC_ALL=C tr 'a-z-' 'A-Z_'
}

check_target_name() {
  local name="$1" what="$2"
  if [[ ! "$name" =~ $target_re ]]; then
    echo "${what} '${name}' is not a valid target name (use [a-z][a-z0-9_-]*)" >&2
    exit 2
  fi
  if [[ "$reserved_targets" == *" $(target_stem "$name" | LC_ALL=C tr 'A-Z' 'a-z') "* ]]; then
    echo "${what} '${name}' is reserved; pick another target name" >&2
    exit 2
  fi
}

# Named targets as lower-case stems: any block with a non-empty USER, HOST,
# DIR, PUBLIC_BASE_URL or SMTP_PASSWORD counts, so a half-written block
# makes a plain deploy ambiguous instead of being skipped silently.
configured_targets() {
  local v stem
  for v in $(compgen -v OWNCHART_); do
    [[ "$v" =~ ^OWNCHART_([A-Z][A-Z0-9_]*)_(USER|HOST|DIR|PUBLIC_BASE_URL|SMTP_PASSWORD)$ ]] || continue
    stem="${BASH_REMATCH[1]}"
    [[ -n "${!v:-}" ]] || continue
    stem="$(printf '%s' "$stem" | LC_ALL=C tr 'A-Z' 'a-z')"
    [[ "$reserved_targets" == *" ${stem} "* ]] && continue
    printf '%s\n' "$stem"
  done | LC_ALL=C sort -u
}

# Read OWNCHART_<STEM>_* for one named target and nothing else. A missing
# USER or HOST stops the deploy; there is no fallback to another block.
resolve_named_target() {
  local stem user_var host_var dir_var url_var smtp_var
  stem="$(target_stem "$TARGET")"
  # One spelling per block in the printout and DEPLOYED.json: levi-beta
  # and levi_beta both read OWNCHART_LEVI_BETA_* and are recorded levi_beta.
  TARGET="$(printf '%s' "$stem" | LC_ALL=C tr 'A-Z' 'a-z')"
  user_var="OWNCHART_${stem}_USER"
  host_var="OWNCHART_${stem}_HOST"
  dir_var="OWNCHART_${stem}_DIR"
  url_var="OWNCHART_${stem}_PUBLIC_BASE_URL"
  smtp_var="OWNCHART_${stem}_SMTP_PASSWORD"
  REMOTE_USER="${!user_var:-}"
  REMOTE_HOST="${!host_var:-}"
  if [[ -z "$REMOTE_USER" || -z "$REMOTE_HOST" ]]; then
    echo "Target '${TARGET}' is not configured: set ${user_var} and ${host_var}" >&2
    echo "(in infra/deploy.env; see infra/deploy.env.example). Nothing was sent to any host." >&2
    exit 1
  fi
  REMOTE_DIR="${!dir_var:-/home/${REMOTE_USER}/ownchart}"
  REMOTE_DIR_VAR="$dir_var"
  DEPLOY_PUBLIC_BASE_URL="${!url_var:-}"
  DEPLOY_SMTP_PASSWORD="${!smtp_var:-}"
}

resolve_legacy_target() {
  TARGET=legacy
  REMOTE_USER="${OWNCHART_DEPLOY_USER:-}"
  REMOTE_HOST="${OWNCHART_DEPLOY_HOST:-}"
  REMOTE_DIR="${OWNCHART_DEPLOY_DIR:-/home/${REMOTE_USER}/ownchart}"
  REMOTE_DIR_VAR=OWNCHART_DEPLOY_DIR
  DEPLOY_PUBLIC_BASE_URL="${OWNCHART_PUBLIC_BASE_URL:-}"
  DEPLOY_SMTP_PASSWORD="${OWNCHART_SMTP_PASSWORD:-}"
  if [[ -z "$REMOTE_USER" || -z "$REMOTE_HOST" ]]; then
    echo "Set OWNCHART_DEPLOY_USER and OWNCHART_DEPLOY_HOST, or a named target block" >&2
    echo "(export them, or drop them in infra/deploy.env; see infra/deploy.env.example)" >&2
    exit 1
  fi
}

REMOTE_USER=""
REMOTE_HOST=""
REMOTE_DIR=""
REMOTE_DIR_VAR=""
DEPLOY_PUBLIC_BASE_URL=""
DEPLOY_SMTP_PASSWORD=""
if [[ $TARGET_GIVEN -eq 1 ]]; then
  check_target_name "$TARGET" "--target"
  TARGET_SOURCE="--target"
  resolve_named_target
elif [[ -n "${OWNCHART_DEFAULT_TARGET:-}" ]]; then
  TARGET="$OWNCHART_DEFAULT_TARGET"
  check_target_name "$TARGET" "OWNCHART_DEFAULT_TARGET"
  TARGET_SOURCE="OWNCHART_DEFAULT_TARGET"
  resolve_named_target
else
  named_targets="$(configured_targets | tr '\n' ' ')"
  named_targets="${named_targets% }"
  # Any leftover legacy variable counts, so a commented-out HOST cannot
  # hand a plain deploy to the one named block. PUBLIC_BASE_URL and
  # SMTP_PASSWORD are left out: they are app settings too.
  legacy_present=0
  if [[ -n "${OWNCHART_DEPLOY_USER:-}${OWNCHART_DEPLOY_HOST:-}${OWNCHART_DEPLOY_DIR:-}" ]]; then
    legacy_present=1
  fi
  if [[ -z "$named_targets" ]]; then
    TARGET_SOURCE="OWNCHART_DEPLOY_*"
    resolve_legacy_target
  elif [[ "$named_targets" != *" "* && $legacy_present -eq 0 ]]; then
    TARGET="$named_targets"
    check_target_name "$TARGET" "configured target"
    TARGET_SOURCE="only configured target"
    resolve_named_target
  else
    echo "More than one deploy target is configured (${named_targets}$([[ $legacy_present -eq 1 ]] && printf ', plus legacy OWNCHART_DEPLOY_*')) and none was chosen." >&2
    echo "Pass --target <name>, set OWNCHART_DEFAULT_TARGET in infra/deploy.env, or remove the blocks" >&2
    echo "you do not use (a block with only some of its variables set still counts). Nothing was sent to any host." >&2
    exit 2
  fi
fi

# ssh takes "user@host" as one argv word; a leading '-' or odd characters
# there could turn into an ssh option or a second host.
if [[ ! "$REMOTE_USER" =~ ^[A-Za-z_][A-Za-z0-9._-]*$ ]]; then
  echo "Deploy user for target '${TARGET}' has characters ssh would misread (got '${REMOTE_USER}')" >&2
  exit 1
fi
if [[ ! "$REMOTE_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; then
  echo "Deploy host for target '${TARGET}' is not a plain hostname or IP (got '${REMOTE_HOST}')" >&2
  exit 1
fi
BACKUP_KEEP="${OWNCHART_BACKUP_KEEP:-14}"
SMOKE_ATTEMPTS="${OWNCHART_SMOKE_ATTEMPTS:-20}"
SMOKE_INTERVAL="${OWNCHART_SMOKE_INTERVAL:-3}"
SMOKE_TIMEOUT="${OWNCHART_SMOKE_TIMEOUT:-5}"
# Published ports in infra/docker-compose.yml (api on loopback only).
SMOKE_API_PORT=8801
SMOKE_WEB_PORT=8800


# The remote commands escape this path with %q, but rsync's remote-path
# handling and %q's treatment of a leading ~ differ between versions.
case "$REMOTE_DIR" in
  *[[:space:]]*|[!/]*|'')
    echo "${REMOTE_DIR_VAR} must be an absolute path without spaces (got '${REMOTE_DIR}')" >&2
    exit 1
    ;;
esac
REMOTE_DIR_Q="$(printf '%q' "$REMOTE_DIR")"
echo "→ target ${TARGET} (${TARGET_SOURCE}): ${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}"

case "$BACKUP_KEEP" in
  ''|*[!0-9]*|0*)
    echo "OWNCHART_BACKUP_KEEP must be a positive integer (got '${BACKUP_KEEP}')" >&2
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
    echo "❌ ${REPO_ROOT} is not a git checkout; deploys ship a committed ref." >&2
    exit 1
  fi
  dirty="$(git -C "$REPO_ROOT" status --porcelain=v1 --untracked-files=normal --ignore-submodules=none)"
  if [[ -n "$dirty" ]]; then
    echo "❌ Working tree is not clean. Commit or stash these first (nothing was sent to the host):" >&2
    printf '%s\n' "$dirty" | head -n 20 >&2
    exit 1
  fi
  DEPLOY_SHA="$(git -C "$REPO_ROOT" rev-parse --verify --quiet "${REF}^{commit}" || true)"
  if [[ ! "$DEPLOY_SHA" =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]]; then
    echo "❌ --ref '${REF}' does not resolve to a commit." >&2
    exit 1
  fi
  if [[ -s "$(git -C "$REPO_ROOT" rev-parse --git-path info/attributes)" ]]; then
    echo "❌ .git/info/attributes is set; it would change what git archive exports. Remove it first." >&2
    exit 1
  fi
  STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/ownchart-deploy.XXXXXX")"
  # rsync -a copies this dir's mode onto the remote deploy dir; mktemp's
  # 0700 would lock other host users out of it.
  chmod 755 "$STAGE_DIR"
  # Local .git/info/attributes or core.attributesFile could add
  # export-ignore/export-subst rules the commit does not have.
  if ! git -C "$REPO_ROOT" -c tar.umask=0022 -c core.attributesFile=/dev/null archive --format=tar "$DEPLOY_SHA" | tar -x -f - -C "$STAGE_DIR"; then
    echo "❌ could not export ${DEPLOY_SHA} with git archive" >&2
    exit 1
  fi
  echo "→ deploying ${REF} at ${DEPLOY_SHA}"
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
# Every field is either a hex SHA, a ref that passed ref_re, a target
# name that passed target_re (or "legacy"), a date, a
# name stripped to [A-Za-z0-9._-] or true/false, so printf builds valid
# JSON. images_built=false (--no-build) means the containers may still run
# images built from an earlier SHA.
write_deploy_record() {
  local script_name="$1" images_built="$2" now user host
  now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  user="$(id -un 2>/dev/null | LC_ALL=C tr -cd 'A-Za-z0-9._-')"
  host="$(hostname -s 2>/dev/null | LC_ALL=C tr -cd 'A-Za-z0-9._-')"
  printf '{"sha":"%s","ref":"%s","target":"%s","deployed_at":"%s","operator":"%s@%s","script":"%s","images_built":%s}\n' \
    "$DEPLOY_SHA" "$REF" "$TARGET" "$now" "$user" "$host" "$script_name" "$images_built" \
    | ssh "${REMOTE_USER}@${REMOTE_HOST}" \
      "umask 022 && cd ${REMOTE_DIR_Q} && cat > DEPLOYED.json.tmp && mv -f DEPLOYED.json.tmp DEPLOYED.json && cat DEPLOYED.json >> DEPLOY_HISTORY.jsonl"
}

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

case "$MODE" in
  logs)
    ssh "${REMOTE_USER}@${REMOTE_HOST}" \
      "cd ${REMOTE_DIR_Q} && docker compose -f infra/docker-compose.yml --env-file infra/.env logs -f --tail=200"
    exit 0
    ;;
  down)
    ssh "${REMOTE_USER}@${REMOTE_HOST}" \
      "cd ${REMOTE_DIR_Q} && docker compose -f infra/docker-compose.yml --env-file infra/.env down"
    exit 0
    ;;
esac

# --- rsync ------------------------------------------------------------------
if [[ $DRY_RUN -eq 1 ]]; then
  echo "→ dry run: changes rsync would make on ${REMOTE_HOST}:${REMOTE_DIR} (lines starting *deleting are removals)"
  rsync -az --checksum --delete -n --itemize-changes "${RSYNC_PROTECT[@]}" \
    "${STAGE_DIR}/" "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"
  echo "→ dry run only; nothing was changed on the host"
  exit 0
fi

echo "→ rsync ${DEPLOY_SHA} to ${REMOTE_HOST}:${REMOTE_DIR}"
# Pre-create data subdirs as administrator (matches container UID 1000) so
# the bind mount inherits admin ownership instead of root from the docker daemon.
ssh "${REMOTE_USER}@${REMOTE_HOST}" "mkdir -p ${REMOTE_DIR_Q}/data/evidence ${REMOTE_DIR_Q}/data/renders ${REMOTE_DIR_Q}/data/exports ${REMOTE_DIR_Q}/data/backups ${REMOTE_DIR_Q}/data/model_runs ${REMOTE_DIR_Q}/data/directories"

rsync -az --checksum --delete "${RSYNC_PROTECT[@]}" \
  "${STAGE_DIR}/" "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"

if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" "test -f ${REMOTE_DIR_Q}/infra/config.yaml"; then
  echo "⚠️  ${REMOTE_HOST}:${REMOTE_DIR}/infra/config.yaml is missing; the app will run on built-in defaults." >&2
  echo "   It is host-owned and not shipped from git: copy infra/config.example.yaml there and edit it." >&2
fi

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

  # Upsert OWNCHART_SMTP_PASSWORD from the target's block in
  # infra/deploy.env (OWNCHART_<NAME>_SMTP_PASSWORD, or the legacy
  # OWNCHART_SMTP_PASSWORD for the legacy target only).
  if [[ -n "$DEPLOY_SMTP_PASSWORD" ]]; then
    echo "→ upserting OWNCHART_SMTP_PASSWORD in remote .env"
    remote_env_upsert OWNCHART_SMTP_PASSWORD "$DEPLOY_SMTP_PASSWORD"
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

OWNCHART_PUBLIC_BASE_URL=${DEPLOY_PUBLIC_BASE_URL:-http://localhost:8080}

# Bearer the Health Auto Export iOS app sends to /api/auto-export/push.
# Reconfigure the iOS app if you ever rotate this.
OWNCHART_AUTO_EXPORT_TOKEN=${AUTO_EXPORT_TOKEN}

ANTHROPIC_API_KEY=${ANTHROPIC_KEY_VAL}
ANTHROPIC_DEFAULT_MODEL=claude-opus-4-7
ANTHROPIC_VISION_MODEL=claude-opus-4-7

# Outbound mail password (mailcow @ ownchart.me). Non-secret SMTP config
# (host/port/from) lives in infra/config.yaml; only the password is here.
OWNCHART_SMTP_PASSWORD=${DEPLOY_SMTP_PASSWORD}
EOF
fi

REMOTE_COMPOSE="cd ${REMOTE_DIR_Q} && docker compose -f infra/docker-compose.yml --env-file infra/.env"

# --- build -------------------------------------------------------------------
# Build before the backup so a broken image fails the deploy early and the
# backup is as close as possible to the migration.
if [[ $NO_BUILD -eq 0 ]]; then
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
# Postgres first, alone, then the one-shot migrate container. The backup
# above already ran against the old postgres container, so `up` may now
# recreate it: compose does that only when the service's image, config or
# networks changed (a digest bump, or the move onto the internal data
# network in ownchart#47), and leaves an unchanged container running. The
# data dir is a bind mount, so a recreate keeps the database. The old
# api/worker/web keep running until the rollout below, but after a network
# move they cannot reach the new postgres until they are rolled out too.
echo "→ remote: alembic upgrade head (migrate service)"
if ! ssh "${REMOTE_USER}@${REMOTE_HOST}" \
    "${REMOTE_COMPOSE} up -d --wait postgres && ${REMOTE_COMPOSE} run --rm -T --no-deps migrate </dev/null"; then
  echo "❌ Migration failed. Deploy aborted; api/worker/web were not rolled out." >&2
  echo "   postgres may have been recreated with the new compose config; if the old" >&2
  echo "   containers cannot reach it, fix the cause and rerun the deploy. To go back to" >&2
  echo "   a ref older than the data network (ownchart#47), run --down first (with the same" >&2
  echo "   --target), then deploy it." >&2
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

record_failed=0
if ! write_deploy_record deploy.sh "$([[ $NO_BUILD -eq 0 ]] && echo true || echo false)"; then
  echo "❌ could not write DEPLOYED.json on the host; ${DEPLOY_SHA} is rolled out but unrecorded." >&2
  record_failed=1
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
if [[ $record_failed -ne 0 ]]; then
  exit 1
fi
echo "✅ deploy complete: ${DEPLOY_SHA} (${REF})"
