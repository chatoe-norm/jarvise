#!/bin/bash
# Deploy, stage 2. vps-deploy.sh (stage 1) takes the host lock, checks out the
# commit and execs THIS file from that checkout; hermes-redeploy.sh execs it
# with --hermes-only for a standalone Hermes step. It refuses to run without
# the deploy lock. It uses no absolute path except the fixed lock and run roots.
#
# Usage: deploy-run.sh DEPLOY_SHA | deploy-run.sh --hermes-only | deploy-run.sh --check-settings
#
# Order (nothing is stopped before the paper span; any refusal before it moves nothing):
#   freeze     the effective config ONCE (compose_guard.py freeze, paper and
#              Hermes services in one file) into a private run directory; every
#              later step reads only that file
#   preflight  from the frozen config: n8n password set, web bound to a host IP
#              (gives the /healthz URL)
#   guard      live flags, guard option 1 (names only)
#   prepare    Hermes targets and the gateway config check (hermes_deploy.py)
#   build      ONE build: the paper services and the Hermes targets that have a
#              build: section, one per image (compose_guard.py build-services),
#              under timeout(1)
#   paper      paper_deploy.py span: stop .. settled jobs/web (ownership via
#              fix-ownership.sh with the ids from the frozen config), then the
#              retired openclaw container/network
#   hermes     hermes_deploy.py apply
#   verify     deploy_containers.py verify: the final whole-deploy check over
#              jobs/web and the Hermes targets (read-only, always runs)
# One deadline: DEPLOY_BUDGET_S from the start of this stage (monotonic,
# deploy_containers.py deadline). The build, both no-deploy-window waits and
# both admitted spans must end before it; nothing is started that could not.
# A TERM/INT/HUP is forwarded to the running step, which restores what it
# stopped (writers, gateway config) and fails; this script then exits 143.
# Exit: 0 done; 1 failed; 2 refused; 3 invalid setting; 143 stopped by a signal.
#
# Settings come from the environment only; .env is not parsed here. sudo's
# env_reset drops them on GitHub Deploy, so the defaults apply there and are
# changed by PR. A set empty value is invalid. Values are never echoed.
#   DEPLOY_BUDGET_S             default 6000, max 6600  the whole stage, see above
#                                                       (deploy.yml: 120 min job - 10 min lock wait)
#   DEPLOY_HERMES_SETTLE_S      default 30,   max 600   stable-healthy window per target
#   DEPLOY_HERMES_RENDER_CONFIG default missing         missing | force | off
set -euo pipefail
export LC_ALL=C
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
deploy=infra/deploy
lock_file=/var/lock/jarvise-deploy.lock
build_s=900

die() { echo "deploy refused: $*" >&2; exit 2; }
fail() { echo "::error::$*" >&2; exit 1; }
usage() {
  echo "usage: deploy-run.sh DEPLOY_SHA | deploy-run.sh --hermes-only | deploy-run.sh --check-settings (DEPLOY_SHA: 40 lowercase hex characters)" >&2
  exit 2
}

# setting NAME DEFAULT [MAX]: prints the value; exit 3 naming NAME when invalid.
setting() {
  local name="$1" default="$2" max="${3:-}" value
  if [[ -n "${!name+x}" ]]; then
    value="${!name}"
  else
    value="$default"
  fi
  if [[ -n "$max" ]]; then
    if [[ ! "$value" =~ ^[1-9][0-9]{0,17}$ ]] || (( value > max )); then
      echo "deploy-run: $name must be a positive integer, at most $max" >&2
      exit 3
    fi
  elif [[ -z "$value" ]]; then
    echo "deploy-run: $name must not be empty" >&2
    exit 3
  fi
  printf '%s\n' "$value"
}

budget_s="$(setting DEPLOY_BUDGET_S 6000 6600)"
settle_s="$(setting DEPLOY_HERMES_SETTLE_S 30 600)"
render_mode="$(setting DEPLOY_HERMES_RENDER_CONFIG missing)"
case "$render_mode" in
  missing|force|off) ;;
  *) echo "deploy-run: DEPLOY_HERMES_RENDER_CONFIG must be missing, force or off" >&2; exit 3 ;;
esac

mode=full
case "${1:-}" in
  --check-settings)
    [[ $# -eq 1 ]] || usage
    bash "$deploy/healthz-wait.sh" --check-settings
    exit 0
    ;;
  --hermes-only)
    [[ $# -eq 1 ]] || usage
    mode=hermes
    ;;
  *)
    [[ $# -eq 1 && "$1" =~ ^[0-9a-f]{40}$ ]] || usage
    ;;
esac

python3 "$deploy/deploy_lock.py" check --file "$lock_file" \
  || die "deploy-run.sh runs only under the deploy lock (vps-deploy.sh or hermes-redeploy.sh)"
deadline="$(python3 "$deploy/deploy_containers.py" deadline --budget "$budget_s")" || fail "could not set the deploy deadline"

# step CMD...: run one long step in the background and wait for it, so a stop
# signal reaches it (a foreground child would be orphaned) and the step can
# restore what it changed before this script exits 143.
child=""
stopping=0
forward() {
  stopping=1
  if [[ -z "$child" ]]; then  # between steps: nothing is stopped, so just end
    echo "::error::deploy stopped by a signal" >&2
    exit 143
  fi
  kill -TERM "$child" 2>/dev/null || true
}
trap forward TERM INT HUP
step() {
  local rc=0
  "$@" &
  child=$!
  while :; do
    rc=0
    wait "$child" || rc=$?
    kill -0 "$child" 2>/dev/null || break
  done
  child=""
  (( stopping == 0 )) || { echo "::error::deploy stopped by a signal" >&2; exit 143; }
  return "$rc"
}
command -v timeout >/dev/null 2>&1 || fail "timeout(1) is required"
unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PATH_SEPARATOR
export COMPOSE_PROFILES=""
[[ -f .env ]] || die ".env missing"
if [[ "$mode" == full ]]; then
  bash "$deploy/healthz-wait.sh" --check-settings
  echo "stage 2 for $1"
else
  echo "hermes step (standalone)"
fi

# One frozen config per deploy. Run directories a killed deploy left behind are
# pruned first (we hold the lock, so none of them is live).
run_dir="$(python3 "$deploy/compose_guard.py" mkrun --clear-stale)" || fail "could not create a private run directory"
trap 'rm -rf "$run_dir"' EXIT
config="$run_dir/config.json"
python3 "$deploy/compose_guard.py" freeze --out "$config" || die "could not freeze the effective compose config"
COMPOSE=(docker compose --project-name jarvise --project-directory "$PWD" --env-file "$run_dir/empty.env" -f "$config")

# >>> live-flags
# check_live_flags: the live flags of the frozen effective jobs/web
# configuration ($config, 'docker compose config', so .env forms,
# quoting, and defaults are Compose's own) must satisfy guard option 1 in
# compose_guard.py; JARVISE_ASSIST_EXECUTE must equal the mode the one running
# container has (any change refused). Only flag names are printed. Unreadable
# config fails closed. paper_deploy.py repeats the check inside the span.
check_live_flags() {
  local refused
  if ! refused="$(python3 infra/deploy/compose_guard.py live-flags --config-file "$config")"; then
    die "live trading flags could not be read from the effective compose config"
  fi
  refused="$(printf '%s' "$refused" | tr '\n' ' ')"
  [[ -z "${refused// /}" ]] || die "live trading flags are not allowed for this deploy: ${refused% }"
}
# <<< live-flags

check_live_flags

paper_services=()
if [[ "$mode" == full ]]; then
  healthz_url="$(python3 "$deploy/compose_guard.py" preflight --config-file "$config")" || die "preflight failed"
  # The paper stack is exactly the services without a profile, named explicitly
  # so neither .env nor the frozen file can start a Hermes service in the paper up.
  paper_out="$(python3 "$deploy/compose_guard.py" paper-services --config-file "$config")" \
    || die "could not list the paper services from the compose config"
  while IFS= read -r _svc; do
    [[ -n "$_svc" ]] && paper_services+=("$_svc")
  done <<< "$paper_out"
  [[ ${#paper_services[@]} -gt 0 ]] || die "the compose config lists no paper services"
fi

python3 "$deploy/hermes_deploy.py" prepare --run-dir "$run_dir" --render-mode "$render_mode"
hermes_build=()
while IFS= read -r _svc || [[ -n "$_svc" ]]; do
  [[ -n "$_svc" ]] && hermes_build+=("$_svc")
done < "$run_dir/build"

build_out="$(python3 "$deploy/compose_guard.py" build-services --config-file "$config" ${paper_services[@]+"${paper_services[@]}"} ${hermes_build[@]+"${hermes_build[@]}"})" \
  || die "could not list the services to build"
build=()
while IFS= read -r _svc; do
  [[ -n "$_svc" ]] && build+=("$_svc")
done <<< "$build_out"
# Build first (no downtime), once. Nothing is stopped until the paper span is admitted.
if (( ${#build[@]} > 0 )); then
  # The build's timeout never passes the one deadline (budgets under ~15 min).
  build_t="$(python3 "$deploy/deploy_containers.py" left --deadline "$deadline" --cap "$build_s")" \
    || die "no time left before the deploy deadline for the build"
  step timeout --kill-after=10 "$build_t" "${COMPOSE[@]}" build "${build[@]}" || fail "docker compose build failed or took longer than ${build_t}s"
fi

if [[ "$mode" == full ]]; then
  # The span: admission for the whole stop..settle time, the final flag guard,
  # 'stop jobs web' with the writers confirmed stopped (every container row),
  # ownership (fix-ownership.sh), 'up -d --no-build' of the paper services, web
  # /healthz, jobs and web settled healthy, then the retired openclaw objects
  # (label scoped). Exit 2: refused before any stop; 1: failed (writers that
  # were active are started again when the failure came before 'up').
  step python3 "$deploy/paper_deploy.py" span \
    --config-file "$config" \
    --services "${paper_services[@]}" \
    --healthz-url "$healthz_url" \
    --own-cmd "$deploy/fix-ownership.sh" \
    --deadline "$deadline" \
    --settled-out "$run_dir"

  echo "image digests (for rollback via docker tag / compose image pin):"
  "${COMPOSE[@]}" images "${paper_services[@]}" 2>/dev/null || true
fi

rc=0
step python3 "$deploy/hermes_deploy.py" apply --run-dir "$run_dir" --settle "$settle_s" --deadline "$deadline" || rc=$?

# The final whole-deploy check, also after a failed Hermes step: jobs and web
# (settled-paper.json) and every Hermes target that settled must still be the
# same healthy container, RestartCount unchanged, after the whole Hermes span.
expect=()
[[ "$mode" == full ]] && expect=(paper)
(( rc != 0 )) || expect+=(hermes)
python3 "$deploy/deploy_containers.py" verify --run-dir "$run_dir" --expect "${expect[@]}" || (( rc != 0 )) || rc=1
exit "$rc"
