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
#
# Retention and encryption (ownchart#128). Each setting is read from the
# environment, or else from the same key in the deploy host's infra/.env
# (the deploy runs this over ssh, so the host's .env is where an operator
# sets them once):
#   OWNCHART_BACKUP_MAX_AGE_DAYS   delete dumps older than this many days,
#                                  on top of the keep count. Default 30;
#                                  0 turns age pruning off.
#   OWNCHART_BACKUP_AGE_RECIPIENT  an age public key (age1...), an ssh
#                                  public key, or the path to an age
#                                  recipients file. When set, the verified
#                                  dump is written as pre-deploy-*.dump.age
#                                  and no plaintext copy is kept. Needs the
#                                  `age` binary on the host. Unset: plain
#                                  .dump files, as before.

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

# One KEY=value line from infra/.env, never sourced. Surrounding quotes go.
env_file_value() {
  local key="$1" line=""
  [[ -r infra/.env ]] || return 0
  line="$(grep -E "^${key}=" infra/.env | tail -n 1 || true)"
  line="${line#*=}"
  line="${line%\"}"; line="${line#\"}"
  line="${line%\'}"; line="${line#\'}"
  printf '%s' "$line"
}

max_age_days="${OWNCHART_BACKUP_MAX_AGE_DAYS:-$(env_file_value OWNCHART_BACKUP_MAX_AGE_DAYS)}"
max_age_days="${max_age_days:-30}"
case "$max_age_days" in
  0) ;;
  ''|*[!0-9]*|0*) echo "❌ OWNCHART_BACKUP_MAX_AGE_DAYS must be a whole number of days (0 = off), got '${max_age_days}'" >&2; exit 2 ;;
esac

age_recipient="${OWNCHART_BACKUP_AGE_RECIPIENT:-$(env_file_value OWNCHART_BACKUP_AGE_RECIPIENT)}"
age_args=()
if [[ -n "$age_recipient" ]]; then
  if [[ "$age_recipient" =~ ^age1[0-9a-z]{20,}$ || "$age_recipient" =~ ^ssh-(ed25519|rsa)\ [A-Za-z0-9+/=]+ ]]; then
    age_args=(-r "$age_recipient")
  elif [[ "$age_recipient" == /* && -f "$age_recipient" && -r "$age_recipient" ]]; then
    age_args=(-R "$age_recipient")
  else
    echo "❌ OWNCHART_BACKUP_AGE_RECIPIENT must be an age1... key, an ssh public key, or an absolute path to a readable recipients file" >&2
    exit 2
  fi
  command -v age >/dev/null 2>&1 \
    || { echo "❌ OWNCHART_BACKUP_AGE_RECIPIENT is set but the age binary is not installed on this host" >&2; exit 2; }
fi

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
# of at least 1.5x the newest earlier dump, or 2.5x when encrypting (the
# plaintext and the ciphertext exist side by side until the swap).
newest="$(find "$backup_dir" -maxdepth 1 -type f \( -name 'pre-deploy-*.dump' -o -name 'pre-deploy-*.dump.age' \) | sort | tail -n 1)"
if [[ -n "$newest" ]]; then
  factor_tenths=15
  (( ${#age_args[@]} )) && factor_tenths=25
  need_kb=$(( ( $(wc -c < "$newest") * factor_tenths / 10 ) / 1024 + 1 ))
  free_kb="$(df -Pk "$backup_dir" | awk 'NR==2 {print $4}')"
  if [[ -n "$free_kb" ]] && (( free_kb < need_kb )); then
    fail "only ${free_kb} KB free in ${backup_dir}; need about ${need_kb} KB (${factor_tenths%?}.${factor_tenths: -1}x the last dump). Delete old data/backups/pre-deploy-*.dump files by hand (pruning only runs after a good dump)"
  fi
fi

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
final="${backup_dir}/pre-deploy-${stamp}.dump"
(( ${#age_args[@]} )) && final="${final}.age"
[[ -e "$final" ]] && fail "${final} already exists; another deploy ran this second"

tmp="$(mktemp "${backup_dir}/.pre-deploy-${stamp}.XXXXXX")"
enc_tmp=""
# Remove the partial files on any exit until the dump has been verified
# and renamed.
trap 'rm -f "$tmp" ${enc_tmp:+"$enc_tmp"}' EXIT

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

# Encrypt the verified plaintext, then check the ciphertext header. The
# plaintext temp file is removed on exit either way.
if (( ${#age_args[@]} )); then
  enc_tmp="$(mktemp "${backup_dir}/.pre-deploy-${stamp}.age.XXXXXX")"
  if ! age "${age_args[@]}" -o "$enc_tmp" "$tmp"; then
    fail "age encryption failed"
  fi
  [[ -s "$enc_tmp" ]] || fail "age produced an empty file"
  [[ "$(head -c 21 "$enc_tmp")" == "age-encryption.org/v1" ]] \
    || fail "encrypted dump does not start with the age header"
  rm -f "$tmp"
  tmp="$enc_tmp"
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

list_dumps() {
  find "$backup_dir" -maxdepth 1 -type f \( -name 'pre-deploy-*.dump' -o -name 'pre-deploy-*.dump.age' \) "$@"
}

# Names sort by UTC timestamp (plain and .age alike). Keep the newest
# $keep; never delete the dump just written, even if older files carry a
# later timestamp (clock skew).
pruned=0
count="$(list_dumps | wc -l | tr -d ' ')"
if (( count > keep )); then
  excess=$(( count - keep ))
  while IFS= read -r old; do
    (( excess > 0 )) || break
    [[ "$old" == "$final" ]] && continue
    rm -f -- "$old"
    pruned=$(( pruned + 1 ))
    excess=$(( excess - 1 ))
  done < <(list_dumps | sort)
fi

# Age limit: a dump holds the whole database, PHI included, so it should
# not outlive its use as a rollback point. Judged by file mtime, which is
# when the dump was written.
aged=0
if (( max_age_days > 0 )); then
  while IFS= read -r old; do
    [[ "$old" == "$final" ]] && continue
    rm -f -- "$old"
    aged=$(( aged + 1 ))
  done < <(list_dumps -mmin "+$(( max_age_days * 1440 ))")
fi

if (( pruned > 0 )); then
  echo "→ pruned ${pruned} old pre-deploy backup(s); keeping ${keep}"
fi
if (( aged > 0 )); then
  echo "→ deleted ${aged} pre-deploy backup(s) older than ${max_age_days} days"
fi
