#!/usr/bin/env bash
# Runs ON THE DEPLOY HOST, called by infra/deploy.sh and infra/deploy-demo.sh
# after `docker compose up -d`. Fails the deploy unless the new stack is
# actually serving (ownchart#14).
#
# Usage:
#   bash infra/post-deploy-smoke.sh <deploy-dir> <compose-file> <env-file> \
#        <project-name|-> <api-port> <web-port> <attempts> <interval-s> <timeout-s>
#
# Checks, in order, each retried up to <attempts> times <interval-s> apart
# so containers that are still starting do not fail the deploy:
#   1. GET http://127.0.0.1:<api-port>/readyz -> HTTP 200 with top-level
#      "status":"ok" and db/migrations/storage "ok" (the contract in
#      api/ownchart/routes/health.py; redis/worker may be degraded).
#   2. Inside the api container, `alembic heads` names exactly one revision
#      and `alembic current` equals it.
#   3. GET http://127.0.0.1:<web-port>/login -> HTTP 200 (no redirects).
#
# Exit 0 only when all three pass. Ports are probed on loopback because the
# api port is published on 127.0.0.1 only.
#
# Nothing secret is printed: the readyz body holds only "ok"/"degraded"
# states, the login body and alembic stderr (which can quote connection
# errors) are never echoed.

set -euo pipefail
umask 077

usage="usage: post-deploy-smoke.sh <deploy-dir> <compose-file> <env-file> <project-name|-> <api-port> <web-port> <attempts> <interval-s> <timeout-s>"
[[ $# -eq 9 ]] || { echo "❌ smoke: ${usage}" >&2; exit 2; }

deploy_dir="$1"
compose_file="$2"
env_file="$3"
project="$4"
api_port="$5"
web_port="$6"
attempts="$7"
interval="$8"
timeout="$9"

positive_int() {
  case "$2" in
    ''|*[!0-9]*|0*) echo "❌ smoke: $1 must be a positive integer, got '$2'" >&2; exit 2 ;;
  esac
}
positive_int api-port "$api_port"
positive_int web-port "$web_port"
positive_int attempts "$attempts"
positive_int timeout "$timeout"
case "$interval" in
  0) ;;
  ''|*[!0-9]*|0*) echo "❌ smoke: interval must be a non-negative integer, got '${interval}'" >&2; exit 2 ;;
esac

command -v curl >/dev/null 2>&1 || { echo "❌ smoke: curl is not installed on this host" >&2; exit 1; }

cd "$deploy_dir"

compose_args=(-f "$compose_file" --env-file "$env_file")
[[ "$project" == "-" ]] || compose_args+=(--project-name "$project")

# `alembic current` connects to Postgres; bound each alembic command so a
# hung connect is a failed attempt, not a stalled deploy. `timeout` is GNU
# coreutils (the deploy hosts are Linux); without it the command is unbounded.
alembic_limit=$(( 30 + timeout * 6 ))
alembic_in_api() {
  if command -v timeout >/dev/null 2>&1; then
    timeout "$alembic_limit" docker compose "${compose_args[@]}" exec -T api alembic "$1"
  else
    docker compose "${compose_args[@]}" exec -T api alembic "$1"
  fi
}

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# Each check function returns 0 on pass and sets `detail` to a one-line,
# non-secret reason on failure.
detail=""

http_code() {
  # $1 = url, $2 = body file. Prints the status code ("000" when there was
  # no HTTP response at all). Never fails, so a refused connection is a
  # retryable result, not a `set -e` exit.
  # A curl error after the headers (timeout mid-body, reset) also counts
  # as no response: a 200 status line alone does not prove the page served.
  local code rc=0
  code="$(curl --silent --max-time "$timeout" --output "$2" --write-out '%{http_code}' "$1" 2>/dev/null)" || rc=$?
  [[ $rc -eq 0 && "$code" =~ ^[0-9]{3}$ ]] || code="000"
  printf '%s' "$code"
}

# The /readyz body, whitespace stripped, when it has the exact shape
# health.py returns: {"status":"<word>","components":{"<word>":"<word>",...}}.
# Anything else (a proxy error page, a stack trace) is not echoed.
# api/ownchart/tests/test_deploy_smoke.py checks this against the real route.
readyz_shape='^\{"status":"[a-z0-9_]+","components":\{("[a-z0-9_]+":"[a-z0-9_]+",)*"[a-z0-9_]+":"[a-z0-9_]+"\}\}$'

check_readyz() {
  local body="$workdir/readyz.json" code compact c
  : > "$body"
  code="$(http_code "http://127.0.0.1:${api_port}/readyz" "$body")"
  compact="$(tr -d '[:space:]' < "$body" | head -c 4096)"
  if [[ ! "$compact" =~ $readyz_shape ]]; then
    detail="HTTP ${code}, body is not the /readyz JSON"
    return 1
  fi
  if [[ "$code" != 200 ]]; then
    # States only; showing them names the degraded component.
    detail="HTTP ${code} ${compact}"
    return 1
  fi
  if [[ "$compact" != '{"status":"ok",'* ]]; then
    detail="HTTP 200 but status is not \"ok\": ${compact}"
    return 1
  fi
  for c in db migrations storage; do
    if [[ "$compact" != *"\"${c}\":\"ok\""* ]]; then
      detail="HTTP 200 but component ${c} is not \"ok\": ${compact}"
      return 1
    fi
  done
  return 0
}

# Revision ids from `alembic heads` / `alembic current` stdout: the first
# word of lines shaped "<rev>" or "<rev> (head)" etc. Log lines go to stderr.
revisions() {
  awk '$1 ~ /^[A-Za-z0-9_]+$/ && (NF == 1 || $2 ~ /^\(/) { print $1 }' "$1" | sort -u
}

check_alembic() {
  local heads current n_heads n_current
  if ! alembic_in_api heads > "$workdir/heads.out" 2> "$workdir/heads.err" </dev/null; then
    detail="'alembic heads' failed in the api container"
    return 1
  fi
  heads="$(revisions "$workdir/heads.out")"
  n_heads="$(printf '%s' "$heads" | grep -c . || true)"
  if [[ "$n_heads" != 1 ]]; then
    detail="expected exactly one alembic head, found ${n_heads}: $(printf '%s' "$heads" | tr '\n' ' ')"
    return 1
  fi
  if ! alembic_in_api current > "$workdir/current.out" 2> "$workdir/current.err" </dev/null; then
    detail="'alembic current' failed in the api container"
    return 1
  fi
  current="$(revisions "$workdir/current.out")"
  n_current="$(printf '%s' "$current" | grep -c . || true)"
  if [[ "$n_current" != 1 || "$current" != "$heads" ]]; then
    detail="database is at '$(printf '%s' "$current" | tr '\n' ' ')', image head is '${heads}'"
    return 1
  fi
  detail="$heads"
  return 0
}

check_login() {
  local code
  code="$(http_code "http://127.0.0.1:${web_port}/login" "$workdir/login.html")"
  if [[ "$code" != 200 ]]; then
    detail="HTTP ${code}"
    return 1
  fi
  return 0
}

# run_check <label> <function>
run_check() {
  local label="$1" fn="$2" i
  for (( i = 1; i <= attempts; i++ )); do
    detail=""
    if "$fn"; then
      echo "   ✓ ${label}${detail:+ (${detail})}"
      return 0
    fi
    echo "   … ${label}: attempt ${i}/${attempts}: ${detail}" >&2
    if (( i < attempts && interval > 0 )); then
      sleep "$interval"
    fi
  done
  echo "❌ smoke: ${label} failed after ${attempts} attempts: ${detail}" >&2
  return 1
}

echo "→ post-deploy smoke (up to ${attempts} attempts per check, ${interval}s apart, ${timeout}s per request)"
run_check "api /readyz on 127.0.0.1:${api_port}" check_readyz || exit 1
run_check "alembic current == head" check_alembic || exit 1
run_check "web /login on 127.0.0.1:${web_port}" check_login || exit 1
echo "✅ post-deploy smoke passed"
