#!/usr/bin/env bash
# Runs ON THE DEPLOY HOST, called by infra/deploy.sh after rsync and the
# image build, and before the one-shot `migrate` service runs
# `alembic upgrade head` (the api container no longer migrates on start).
# This dump is the restore point for every migration; see "Restoring a
# pre-deploy dump" in infra/DEPLOYMENT-production-beta.md.
#
# Usage: bash infra/pre-deploy-backup.sh <deploy-dir> [keep-count]
#
# Exit 0: dump written and verified, or there is no database yet (first
# deploy). Any other exit: the deploy must stop before touching containers.
#
# No password is needed or handled here: pg_dump runs inside the postgres
# container over its local socket as $POSTGRES_USER, which the official
# image trusts. The variables expand inside the container, not in argv.

set -euo pipefail
umask 077

deploy_dir="${1:?usage: pre-deploy-backup.sh <deploy-dir> [keep-count]}"
keep="${2:-14}"
wait_tries="${OWNCHART_BACKUP_PG_WAIT_TRIES:-60}"

case "$keep" in
  ''|*[!0-9]*|0*) echo "❌ backup keep count must be a positive integer, got '${keep}'" >&2; exit 2 ;;
esac
case "$wait_tries" in
  ''|*[!0-9]*|0*) echo "❌ OWNCHART_BACKUP_PG_WAIT_TRIES must be a positive integer" >&2; exit 2 ;;
esac

cd "$deploy_dir"

compose() {
  docker compose -f infra/docker-compose.yml --env-file infra/.env "$@"
}

fail() {
  echo "❌ pre-deploy backup: $*" >&2
  exit 1
}

# --- is there a database to protect? ---------------------------------------
# data/postgres is the bind mount in infra/docker-compose.yml. The directory
# itself is 0700 and owned by the postgres uid, so only test that it exists.
has_data=no
[[ -e data/postgres ]] && has_data=yes

if ! pg_cid="$(compose ps -a -q postgres)"; then
  fail "could not query docker compose for the postgres container"
fi

if [[ "$has_data" == no && -z "$pg_cid" ]]; then
  echo "→ no Postgres data directory and no postgres container: first deploy, nothing to back up"
  exit 0
fi

# --- make sure postgres is up, without touching any other service -----------
if ! running="$(compose ps -q --status running postgres)"; then
  fail "could not query docker compose for the running postgres container"
fi
if [[ -z "$running" ]]; then
  echo "→ postgres is not running; starting it alone for the backup"
  # --no-recreate keeps an existing container (and its image) as is;
  # --no-deps leaves api/worker/web alone, so no migration runs.
  compose up -d --no-deps --no-recreate --no-build postgres \
    || fail "could not start the postgres container"
fi

ready=no
for _ in $(seq 1 "$wait_tries"); do
  if compose exec -T postgres sh -c 'pg_isready -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >/dev/null 2>&1; then
    ready=yes
    break
  fi
  sleep 2
done
[[ "$ready" == yes ]] || fail "postgres did not become ready"

# --- dump --------------------------------------------------------------------
backup_dir="data/backups"
mkdir -p "$backup_dir"

# Dumps share a filesystem with data/postgres. Refuse to start a dump that
# would likely fill the disk and crash the live database: require free space
# of at least 1.5x the newest earlier dump.
newest="$(find "$backup_dir" -maxdepth 1 -type f -name 'pre-deploy-*.dump' | sort | tail -n 1)"
if [[ -n "$newest" ]]; then
  need_kb=$(( ( $(wc -c < "$newest") * 3 / 2 ) / 1024 + 1 ))
  free_kb="$(df -Pk "$backup_dir" | awk 'NR==2 {print $4}')"
  if [[ -n "$free_kb" ]] && (( free_kb < need_kb )); then
    fail "only ${free_kb} KB free in ${backup_dir}; need about ${need_kb} KB (1.5x the last dump). Delete old data/backups/pre-deploy-*.dump files by hand (pruning only runs after a good dump)"
  fi
fi

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
final="${backup_dir}/pre-deploy-${stamp}.dump"
[[ -e "$final" ]] && fail "${final} already exists; another deploy ran this second"

tmp="$(mktemp "${backup_dir}/.pre-deploy-${stamp}.XXXXXX")"
# Remove the partial file on any exit until it has been verified and renamed.
trap 'rm -f "$tmp"' EXIT

echo "→ pg_dump (custom format) → ${deploy_dir}/${final}"
if ! compose exec -T postgres sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' > "$tmp"; then
  fail "pg_dump failed"
fi

# --- verify --------------------------------------------------------------------
[[ -s "$tmp" ]] || fail "pg_dump produced an empty file"

magic="$(head -c 5 "$tmp")"
[[ "$magic" == "PGDMP" ]] || fail "dump does not start with the pg_dump custom-format header"

# A dump streamed through a pipe has no data offsets in its table of
# contents, so `pg_restore --list` alone would pass a truncated file.
# Render the whole archive to /dev/null instead: every data block is read
# and decompressed, nothing touches the database.
if ! compose exec -T postgres pg_restore --file=/dev/null < "$tmp"; then
  fail "pg_restore could not read the whole dump"
fi

# ln fails if $final exists, so a concurrent deploy cannot overwrite it.
ln "$tmp" "$final" || fail "could not move the verified dump into place at ${final}"
rm -f "$tmp"
trap - EXIT

size="$(wc -c < "$final" | tr -d ' ')"
echo "✅ pre-deploy backup verified: ${deploy_dir}/${final} (${size} bytes)"

# --- retention -------------------------------------------------------------
# Partial files left by a killed run (the EXIT trap cannot fire on SIGKILL).
find "$backup_dir" -maxdepth 1 -type f -name '.pre-deploy-*' -mmin +1440 -exec rm -f -- {} +

# Names sort by UTC timestamp. Keep the newest $keep; never delete the dump
# just written, even if older files carry a later timestamp (clock skew).
pruned=0
count="$(find "$backup_dir" -maxdepth 1 -type f -name 'pre-deploy-*.dump' | wc -l | tr -d ' ')"
if (( count > keep )); then
  excess=$(( count - keep ))
  while IFS= read -r old; do
    (( excess > 0 )) || break
    [[ "$old" == "$final" ]] && continue
    rm -f -- "$old"
    pruned=$(( pruned + 1 ))
    excess=$(( excess - 1 ))
  done < <(find "$backup_dir" -maxdepth 1 -type f -name 'pre-deploy-*.dump' | sort)
fi
if (( pruned > 0 )); then
  echo "→ pruned ${pruned} old pre-deploy backup(s); keeping ${keep}"
fi
