#!/usr/bin/env bash
# Rebuild and force-recreate the Hermes services, then prove they are fresh and settled.
#
# Usage (from the checkout, normally /opt/jarvise, after vps-deploy.sh has
# settled the paper writers):
#   hermes-redeploy.sh DEPLOY_SHA DEPLOY_START_EPOCH
#   hermes-redeploy.sh --check-settings
#
# Bash here is glue: lock, settings, a private run directory, the build, and
# dispatch. hermes_deploy.py owns the stateful work:
#   prepare  freeze 'docker compose config --format json --profile hermes' once
#            into the run directory, guard option 1 on it, pick the targets
#            (hermes-firecrawl-proxy; jarvise-context-mcp when the effective
#            HERMES_CONTEXT_MCP is exactly "1"; hermes; hermes-dashboard-proxy
#            when it is already running), refuse a container created from a
#            compose file outside this checkout (owner cutover,
#            docs/ops/hermes-stage-a.md), and render + --check the gateway
#            config. A refusal stops the run before the build.
#   build    only the targets with a build: section (jarvise-worker:local and
#            jarvise-hermes:local), from the frozen file, under timeout(1).
#   apply    one admitted no-deploy-window span for all targets; per target the
#            guard again, 'up -d --no-deps --force-recreate --no-build', then a
#            settle: exactly one running container that was not there before,
#            on the image id just built, with a healthcheck, healthy, and
#            unchanged across DEPLOY_HERMES_SETTLE_S.
# hermes-egress and hermes-ingest are not built or recreated (known stale-code
# gap, docs/ops/deploy-hermes-rebuild.md).
#
# Exit codes: 0 verified or --check-settings valid; 1 a step failed (rerun
# redoes all of it); 2 refused (usage, window, live flags); 3 invalid setting.
#
# Settings: environment, then a name-only lookup in .env, then the default. A
# set empty value is invalid. Values are never echoed except validated numbers.
#   DEPLOY_HERMES_BUDGET_S      default 1800, max 3600  whole run, window wait included
#   DEPLOY_HERMES_SETTLE_S      default 30,   max 600   stable-healthy window per service
#   DEPLOY_HERMES_RENDER_CONFIG default missing         missing | force | off
#   DEPLOY_HERMES_STATE_DIR     default /var/lib/jarvise/hermes-redeploy
#                               private (0700, deploy user, not a symlink); holds
#                               only run.* directories, removed on exit
set -euo pipefail
export LC_ALL=C

# >>> deploy-lock
# The same host lock as vps-deploy.sh. Nested under vps-deploy.sh the inherited
# descriptor (JARVISE_DEPLOY_LOCK_FD, checked against the lock file's inode)
# re-enters at once; run standalone it waits for the lock like any deploy.
# JARVISE_DEPLOY_LOCK_FILE is test-only (vps-deploy.sh unsets it); do not set it
# on the VPS.
if [[ "${1:-}" != "--check-settings" ]]; then
  deploy_lock_file="${JARVISE_DEPLOY_LOCK_FILE:-/var/lock/jarvise-deploy.lock}"
  deploy_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if ! python3 "$deploy_dir/deploy_lock.py" check --file "$deploy_lock_file"; then
    if [[ -n "${JARVISE_DEPLOY_LOCK_REEXEC:-}" ]]; then
      echo "deploy refused: the deploy lock could not be confirmed" >&2
      exit 2
    fi
    export JARVISE_DEPLOY_LOCK_REEXEC=1
    exec python3 "$deploy_dir/deploy_lock.py" exec --file "$deploy_lock_file" --wait 600 -- \
      bash "$deploy_dir/hermes-redeploy.sh" "$@"
  fi
  unset JARVISE_DEPLOY_LOCK_REEXEC
fi
# <<< deploy-lock

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
build_s=900

env_get() { [[ -f .env ]] || return 0; awk -F= -v k="$1" '$1==k{sub(/^[^=]*=/,""); print; exit}' .env; }

# setting NAME DEFAULT [MAX]: prints the value; exit 3 naming NAME when invalid.
setting() {
  local name="$1" default="$2" max="${3:-}" value
  if [[ -n "${!name+x}" ]]; then
    value="${!name}"
  elif value="$(env_get "$name")" && grep -q "^$name=" .env 2>/dev/null; then
    :
  else
    value="$default"
  fi
  if [[ -n "$max" ]]; then
    if [[ ! "$value" =~ ^[1-9][0-9]{0,17}$ ]] || (( value > max )); then
      echo "hermes-redeploy: $name must be a positive integer, at most $max" >&2
      exit 3
    fi
  elif [[ -z "$value" ]]; then
    echo "hermes-redeploy: $name must not be empty" >&2
    exit 3
  fi
  printf '%s\n' "$value"
}

budget_s="$(setting DEPLOY_HERMES_BUDGET_S 1800 3600)"
settle_s="$(setting DEPLOY_HERMES_SETTLE_S 30 600)"
render_mode="$(setting DEPLOY_HERMES_RENDER_CONFIG missing)"
state_dir="$(setting DEPLOY_HERMES_STATE_DIR /var/lib/jarvise/hermes-redeploy)"
case "$render_mode" in
  missing|force|off) ;;
  *) echo "hermes-redeploy: DEPLOY_HERMES_RENDER_CONFIG must be missing, force or off" >&2; exit 3 ;;
esac
[[ "$state_dir" == /* ]] || { echo "hermes-redeploy: DEPLOY_HERMES_STATE_DIR must be an absolute path" >&2; exit 3; }

if [[ "${1:-}" == "--check-settings" && $# -eq 1 ]]; then
  exit 0
fi
if [[ $# -ne 2 || ! "$1" =~ ^[0-9a-f]{40}$ || ! "$2" =~ ^[1-9][0-9]{0,17}$ ]]; then
  echo "usage: hermes-redeploy.sh DEPLOY_SHA DEPLOY_START_EPOCH | hermes-redeploy.sh --check-settings (DEPLOY_SHA: 40 lowercase hex characters)" >&2
  exit 2
fi
command -v timeout >/dev/null 2>&1 || { echo "::error::timeout(1) is required" >&2; exit 1; }
unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PATH_SEPARATOR
export COMPOSE_PROFILES=""
echo "hermes step for $1"

run_dir="$(python3 "$here/compose_guard.py" mkrun --root "$state_dir")" || {
  echo "::error::DEPLOY_HERMES_STATE_DIR is not a private directory" >&2
  exit 1
}
trap 'rm -rf "$run_dir"' EXIT

python3 "$here/hermes_deploy.py" prepare --run-dir "$run_dir" --render-mode "$render_mode" --state-dir "$state_dir"

build=()
while IFS= read -r svc || [[ -n "$svc" ]]; do
  if [[ -n "$svc" ]]; then build+=("$svc"); fi
done < "$run_dir/build"
COMPOSE=(docker compose --project-name jarvise --project-directory "$PWD" --env-file "$run_dir/empty.env" -f "$run_dir/hermes.json" --profile hermes)
if (( ${#build[@]} > 0 )); then
  timeout "$build_s" "${COMPOSE[@]}" build "${build[@]}" || {
    echo "::error::docker compose build failed or took longer than ${build_s}s" >&2
    exit 1
  }
fi

python3 "$here/hermes_deploy.py" apply --run-dir "$run_dir" --budget "$budget_s" --settle "$settle_s"
