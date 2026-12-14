#!/bin/bash
# Rebuild the paper stack from origin/main, then recreate stale Hermes-profile
# containers that are already running. Run as root on the VPS (self-hosted runner → sudo).
# Usage: vps-deploy.sh [TESTED_SHA]
#   With TESTED_SHA (GitHub Deploy passes the CI run's head_sha), deploy exactly that commit:
#   skip if main has moved past it (the newer commit's CI run deploys), refuse if it is not
#   on main. Without it (manual fallback), deploy the current origin/main as before.
# Guards: refuse unsafe .env (default n8n password, missing Tailscale IP); fix bind-mount
# ownership for the non-root container user; print image digests for rollback.
# Before `stop jobs web`, deploy-window.sh waits out the Bangkok no-deploy windows
# (morning 08:13–08:21 and minutes :18–:26 of hours 00/04/08/12/16/20). Paper-stack
# `up` still does not select the hermes profile, so a stopped Hermes service stays
# stopped. After healthz, hermes-redeploy.sh rebuilds and recreates the running
# ones that are stale, and a failed check fails this deploy.
# The runner starts the copy of this file already on disk under /opt/jarvise, then
# the script checks out the new commit. This behavior first applies on the deploy
# after the merge that introduces it. A manual run, with owner OK, applies it then.
# Also: one host lock for every deploy (GitHub or manual); the live flags are
# read from the effective jobs/web 'docker compose config' (compose_guard.py,
# names only) after checkout and again right before the stop; the stop..healthz
# span is bounded phase by phase and reserved with deploy-window.sh --need; the
# writers are always stopped and confirmed quiescent before ownership changes,
# and are started again if the deploy fails after that.
set -euo pipefail

# Production entry point: the no-deploy table is fixed (ICT, defaults in
# deploy-window.sh). Drop any DEPLOY_WINDOW_* a manual shell carries, and any
# ambient Compose project selection.
for _var in ${!DEPLOY_WINDOW_@}; do
  unset "$_var"
done
unset _var COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PATH_SEPARATOR JARVISE_DEPLOY_LOCK_FILE
# Profiles come only from explicit flags (an empty shell value also overrides
# COMPOSE_PROFILES in .env).
export COMPOSE_PROFILES=""

# >>> bounded
# run_bounded SECONDS CMD...: timeout(1) when present (exit 124 on expiry).
run_bounded() {
  local s="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$s" "$@"
  else
    "$@"
  fi
}
# <<< bounded

# >>> deploy-lock
# One host lock for every deploy (GitHub concurrency only covers workflow jobs;
# this also covers manual runs and a standalone hermes-redeploy.sh). The script
# re-executes itself under deploy_lock.py, which holds the flock and passes the
# locked descriptor down in JARVISE_DEPLOY_LOCK_FD. 'check' accepts only a
# descriptor on this very lock file (same inode) that holds the lock, so a
# stray number in the environment cannot skip the wait.
deploy_lock_file=/var/lock/jarvise-deploy.lock
deploy_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! python3 "$deploy_dir/deploy_lock.py" check --file "$deploy_lock_file"; then
  if [[ -n "${JARVISE_DEPLOY_LOCK_REEXEC:-}" ]]; then
    echo "deploy refused: the deploy lock could not be confirmed" >&2
    exit 2
  fi
  export JARVISE_DEPLOY_LOCK_REEXEC=1
  exec python3 "$deploy_dir/deploy_lock.py" exec --file "$deploy_lock_file" --wait 600 -- \
    bash "$deploy_dir/vps-deploy.sh" "$@"
fi
unset JARVISE_DEPLOY_LOCK_REEXEC
# <<< deploy-lock

# >>> live-flags
# check_live_flags: the live flags of the EFFECTIVE jobs/web configuration
# ('docker compose config', so .env forms, quoting, and defaults are Compose's
# own) must satisfy the policy in compose_guard.py; JARVISE_ASSIST_EXECUTE is
# compared with the value the running containers already have. Only flag names
# are printed. Unreadable config fails closed.
check_live_flags() {
  local refused
  if ! refused="$(python3 infra/deploy/compose_guard.py live-flags)"; then
    die "live trading flags could not be read from the effective compose config"
  fi
  refused="$(printf '%s' "$refused" | tr '\n' ' ')"
  [[ -z "${refused// /}" ]] || die "live trading flags are not allowed for this deploy: ${refused% }"
}
# <<< live-flags

# >>> stop-writers
# writer_states SERVICE: one Docker state per container (unknown when Docker
# cannot say). writer_active reads them: succeeds when any is not stopped
# (running, restarting, paused, unknown all count as active).
writer_states() {
  local svc="$1" ids id st
  if ! ids=$("${COMPOSE[@]}" ps -a -q "$svc"); then
    echo unknown
    return 0
  fi
  for id in $ids; do
    if st=$(docker inspect --format '{{.State.Status}}' "$id"); then
      echo "$st"
    else
      echo unknown
    fi
  done
}
writer_active() {
  local st
  while IFS= read -r st; do
    case "$st" in
      created|exited|dead) ;;
      *) return 0 ;;
    esac
  done
  return 1
}
# restore_writers: start (or unpause) the writers that were active before the stop.
restore_writers() {
  local svc rc=0
  for svc in "${was_active[@]+"${was_active[@]}"}"; do
    "${COMPOSE[@]}" unpause "$svc" >/dev/null 2>&1 || true
    if ! "${COMPOSE[@]}" start "$svc" >/dev/null; then
      echo "::error::could not start $svc again" >&2
      rc=1
    fi
  done
  return $rc
}
# stop_writers: always 'stop jobs web', then require every container of both to
# be stopped. A failed stop or a writer still active (including restarting or
# paused) restores the previously active writers and returns 1, before any
# ownership change.
was_active=()
stop_writers() {
  local svc rc=0
  local -a still=()
  was_active=()
  for svc in jobs web; do
    if writer_states "$svc" | writer_active; then
      was_active+=("$svc")
    fi
  done
  run_bounded "$(( ${stop_timeout_s:-30} + 30 ))" "${COMPOSE[@]}" stop -t "${stop_timeout_s:-30}" jobs web >/dev/null || rc=$?
  for svc in jobs web; do
    if writer_states "$svc" | writer_active; then
      still+=("$svc")
    fi
  done
  if (( rc == 0 )) && [[ ${#still[@]} -eq 0 ]]; then
    return 0
  fi
  echo "::error::writers not confirmed stopped (stop exit $rc; still active: ${still[*]:-none}); ownership not changed" >&2
  restore_writers || true
  return 1
}
# <<< stop-writers

# >>> deploy-sha (tests extract this block)
# resolve_deploy_sha WANT FETCHED: print the commit to deploy, or nothing to skip.
# Exit 2 on a malformed WANT or a WANT that is not an ancestor of FETCHED.
resolve_deploy_sha() {
  local want="$1" fetched="$2"
  if [[ -z "$want" ]]; then
    printf '%s\n' "$fetched"
    return 0
  fi
  if [[ ! "$want" =~ ^[0-9a-f]{40}$ ]]; then
    echo "deploy refused: tested SHA must be 40 lowercase hex characters" >&2
    return 2
  fi
  if [[ "$want" == "$fetched" ]]; then
    printf '%s\n' "$want"
    return 0
  fi
  if git merge-base --is-ancestor "$want" "$fetched" 2>/dev/null; then
    echo "deploy skipped: main moved from tested $want to $fetched; that commit's CI run deploys it" >&2
    return 0
  fi
  echo "deploy refused: tested $want is not on origin/main ($fetched)" >&2
  return 2
}
# <<< deploy-sha

want_sha="${1:-}"
cd /opt/jarvise

env_get() { awk -F= -v k="$1" '$1==k{sub(/^[^=]*=/,""); print; exit}' .env; }
die() { echo "deploy refused: $*" >&2; exit 2; }

[[ -f .env ]] || die ".env missing"
tailscale_ip="$(env_get TAILSCALE_IP)"
[[ -n "$tailscale_ip" ]] || die "TAILSCALE_IP is empty in .env (control plane must bind to Tailscale)"
n8n_pw="$(env_get N8N_BASIC_AUTH_PASSWORD)"
[[ -n "$n8n_pw" && "$n8n_pw" != "change-me" ]] || die "N8N_BASIC_AUTH_PASSWORD is unset or still 'change-me'"
deploy_start_epoch=$(date +%s)

git fetch origin main
fetched_sha="$(git rev-parse FETCH_HEAD)"
deploy_sha="$(resolve_deploy_sha "$want_sha" "$fetched_sha")" || exit 2
if [[ -z "$deploy_sha" ]]; then
  echo "::notice::deploy skipped; main moved past the tested commit, the newer CI run deploys"
  exit 0
fi
previous_sha="$(git rev-parse HEAD 2>/dev/null || echo unknown)"
git checkout -f -B main "$deploy_sha"
echo "deploying $deploy_sha"

bash infra/deploy/healthz-wait.sh --check-settings
bash infra/deploy/deploy-window.sh --check-settings
bash infra/deploy/hermes-redeploy.sh --check-settings

uid="$(env_get JARVISE_UID)"; uid="${uid:-1000}"
gid="$(env_get JARVISE_GID)"; gid="${gid:-1000}"
export JARVISE_UID="$uid" JARVISE_GID="$gid"
COMPOSE=(docker compose --project-name jarvise --env-file .env -f docker-compose.yml -f docker-compose.prod.yml)

# Paper only: refuse before any build or container change if the effective
# jobs/web configuration of THIS checkout enables a live flag.
check_live_flags

# The paper stack is exactly the services without a profile, named explicitly so
# a profile selected in .env cannot start Hermes services here.
paper_out="$(python3 infra/deploy/compose_guard.py paper-services)" || die "could not list the paper services from the compose config"
paper_services=()
while IFS= read -r _svc; do
  [[ -n "$_svc" ]] && paper_services+=("$_svc")
done <<< "$paper_out"
[[ ${#paper_services[@]} -gt 0 ]] || die "the compose config lists no paper services"

# Phase budgets (seconds). Each phase below is bounded to its budget, so the
# window reservation is the sum, not a guess: stop (+30 command margin), the
# ownership work, 'up', the web health wait (healthz-wait.sh default 90, +30),
# and the time to start the writers again if something fails.
stop_timeout_s=30
ownership_s=300
up_s=300
health_s=120
restore_s=60

# Build first (no downtime), then stop our writers before changing ownership so no root-owned
# SQLite -wal/-shm file can race the new non-root containers.
"${COMPOSE[@]}" build

# Wait out the no-deploy windows before this stop. The stop restarts jobs, which
# those windows protect, and the Hermes recreate below uses the same helper.
# --need covers the whole span to healthz: stop (grace), chown, up, readiness.
paper_need_s=$(( stop_timeout_s + 30 + ownership_s + up_s + health_s + restore_s ))
bash infra/deploy/deploy-window.sh --need "$paper_need_s"

# Compose resolves its environment again after the build and the window wait:
# check the flags once more, right before anything is stopped.
check_live_flags

# If the deploy fails after the writers were stopped, start them again.
writers_stopped=0
paper_up_done=0
on_exit() {
  local rc=$?
  if (( rc != 0 && writers_stopped == 1 && paper_up_done == 0 )); then
    echo "::warning::deploy failed after stopping the writers; starting them again" >&2
    restore_writers || true
  fi
  return $rc
}
trap on_exit EXIT

# Containers run as a non-root user (Dockerfile ARG JARVISE_UID/GID, default 1000). Bind mounts
# they must write (SQLite, HF cache, nlm session, Hermes digests) are chowned to that uid; secrets
# are made readable by it and nobody else. Co-tenant stacks under /opt/t4trip* are untouched.
stop_writers || exit 1
writers_stopped=1
own_deadline=$(( SECONDS + ownership_s ))
bounded_own() {
  local left=$(( own_deadline - SECONDS ))
  (( left >= 1 )) || left=1
  run_bounded "$left" "$@"
}
mkdir -p data/analytics data/nlm data/.cache secrets
# Do not delete data/openclaw. Host retirement of that tree is a separate owner decision.
mkdir -p data/hermes/gateway data/hermes/adapter data/hermes/adapter-smoke data/hermes/pilot-digests data/hermes/digests data/hermes-context data/hermes-external data/hermes-external-context
# Exclude data/hermes/gateway from the recursive Jarvise chown so a running Hermes
# state directory is not briefly owned by JARVISE_UID mid-redeploy (P3-5).
# Do not stop jobs/web/trading services for this research-only path.
hermes_uid="$(env_get HERMES_UID)"; hermes_uid="${hermes_uid:-10000}"
hermes_gid="$(env_get HERMES_GID)"; hermes_gid="${hermes_gid:-10000}"
if command -v find >/dev/null 2>&1; then
  bounded_own find data -mindepth 1 -maxdepth 1 ! -name hermes -exec chown -R "$uid:$gid" {} +
  mkdir -p data/hermes
  bounded_own find data/hermes -mindepth 1 -maxdepth 1 ! -name gateway -exec chown -R "$uid:$gid" {} +
else
  bounded_own chown -R "$uid:$gid" data/analytics data/nlm data/.cache data/hermes-context data/hermes-external data/hermes-external-context 2>/dev/null || true
  bounded_own chown -R "$uid:$gid" data/hermes/adapter data/hermes/adapter-smoke data/hermes/pilot-digests data/hermes/digests
fi
# A missing gateway config is rendered from env (openrouter / HERMES_MODEL, cli =
# web + managed no_mcp block). The blank-template seed is only the fallback when
# HERMES_MODEL cannot be resolved, so hermes-redeploy.sh's 'missing' render mode
# finds the file present afterwards and only checks it.
gateway_cfg=data/hermes/gateway/config.yaml
if [[ ! -e "$gateway_cfg" && ! -L "$gateway_cfg" ]] && python3 infra/deploy/render_hermes_config.py --template config/hermes/config.yaml.template --output "$gateway_cfg" --env-file .env; then
  :
else
  python3 infra/docker/hermes_config_toolsets.py --seed data/hermes/gateway/config.yaml --template config/hermes/config.yaml.template
fi
bounded_own chown -R "$hermes_uid:$hermes_gid" data/hermes/gateway
# Adapter, smoke admission dir, smoke pilot dir, and canonical digests stay on JARVISE_UID.
# Do not chown data/hermes/gateway here (that tree is HERMES_UID above).
# data/hermes-context is outside data/hermes, so the gateway exclusion does not cover it.
bounded_own chown -R "$uid:$gid" data/hermes/adapter data/hermes/adapter-smoke data/hermes/pilot-digests data/hermes/digests
bounded_own chown -R "$uid:$gid" data/hermes-context data/hermes-external data/hermes-external-context
chmod 0750 data/hermes-external-context
if [[ -n "$(ls -A secrets 2>/dev/null)" ]]; then
  bounded_own chown -R "$uid:$gid" secrets
  bounded_own find secrets -type d -exec chmod 0500 {} +
  bounded_own find secrets -type f -exec chmod 0400 {} +
fi

# The paper services are named explicitly, so no Hermes-profile service starts
# here (a stopped one stays stopped). Already-running ones are recreated when
# stale after healthz.
run_bounded "$up_s" "${COMPOSE[@]}" up -d "${paper_services[@]}"
paper_up_done=1

# >>> retire-openclaw
# The openclaw service is no longer in this compose file, so `up -d` leaves a
# retired container behind. Remove this project's container and its compose
# network by label (the `docker compose ps -a -q openclaw` lookup). Never a
# name glob and never another project's container. Do not delete host files.
retire_openclaw_service() {
  local ids cid
  # Failures are warnings. Deploy still returns success. Labels stay project-scoped.
  if ! ids="$(docker ps -aq \
    --filter label=com.docker.compose.project=jarvise \
    --filter label=com.docker.compose.service=openclaw 2>/dev/null)"; then
    echo "::warning::OpenClaw cleanup pending: container lookup failed" >&2
    ids=""
  fi
  while IFS= read -r cid; do
    cid="${cid//$'\r'/}"
    [[ -n "$cid" ]] || continue
    if ! docker rm -f "$cid" >/dev/null 2>&1; then
      echo "::warning::OpenClaw cleanup pending: container removal failed for ${cid}" >&2
    fi
  done <<< "${ids}"
  if ! ids="$(docker network ls -q \
    --filter label=com.docker.compose.project=jarvise \
    --filter label=com.docker.compose.network=openclaw_net 2>/dev/null)"; then
    echo "::warning::OpenClaw cleanup pending: network lookup failed" >&2
    ids=""
  fi
  while IFS= read -r cid; do
    cid="${cid//$'\r'/}"
    [[ -n "$cid" ]] || continue
    if ! docker network rm "$cid" >/dev/null 2>&1; then
      echo "::warning::OpenClaw cleanup pending: network removal failed for ${cid}" >&2
    fi
  done <<< "${ids}"
  return 0
}
# <<< retire-openclaw
retire_openclaw_service || true

echo "image digests (for rollback via docker tag / compose image pin):"
"${COMPOSE[@]}" images 2>/dev/null || true
for svc in jobs web; do
  cid="$("${COMPOSE[@]}" ps -q "$svc" 2>/dev/null || true)"
  [[ -n "$cid" ]] && docker inspect --format "  $svc {{.Image}} {{.Config.User}}" "$cid" || true
done

bash infra/deploy/healthz-wait.sh "http://${tailscale_ip}:8080/healthz"
DEPLOY_PREVIOUS_SHA="$previous_sha" bash infra/deploy/hermes-redeploy.sh "${deploy_sha}" "${deploy_start_epoch}"
