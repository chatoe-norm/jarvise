#!/bin/bash
# Rebuild the paper stack from origin/main, then rebuild and recreate the Hermes
# services. Run as root on the VPS (self-hosted runner -> sudo).
# Usage: vps-deploy.sh [TESTED_SHA]
#   With TESTED_SHA (GitHub Deploy passes the CI run's head_sha), deploy exactly that commit:
#   skip if main has moved past it (the newer commit's CI run deploys), refuse if it is not
#   on main. Without it (manual fallback), deploy the current origin/main as before.
# Guards: refuse unsafe .env (default n8n password, missing Tailscale IP); fix bind-mount
# ownership for the non-root container user; print image digests for rollback.
# Bash here is glue: lock, fetch/checkout, build, dispatch. The stateful steps
# are Python: deploy_lock.py (one host lock), compose_guard.py (live flags from
# the effective compose config, names only), paper_deploy.py (one admitted
# span from 'stop jobs web' to a settled jobs/web: Bangkok no-deploy windows
# from deploy_window.py, final flag guard, writers confirmed stopped,
# ownership, paper 'up', /healthz, writers restored on failure), then
# hermes-redeploy.sh for the Hermes services.
# The runner starts the copy of this file already on disk under /opt/jarvise, then
# the script checks out the new commit, so a change here first applies on the
# deploy after the merge that introduces it. A manual run, with owner OK, applies it then.
set -euo pipefail

# Production entry point: the no-deploy table is fixed (ICT). Drop any
# DEPLOY_WINDOW_* a manual shell carries, and any ambient Compose project selection.
for _var in ${!DEPLOY_WINDOW_@}; do
  unset "$_var"
done
unset _var COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PATH_SEPARATOR JARVISE_DEPLOY_LOCK_FILE
# Profiles come only from explicit flags (an empty shell value also overrides
# COMPOSE_PROFILES in .env).
export COMPOSE_PROFILES=""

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
# check_live_flags: the live flags of the frozen effective jobs/web
# configuration ($run_dir/paper.json, 'docker compose config', so .env forms,
# quoting, and defaults are Compose's own) must satisfy guard option 1 in
# compose_guard.py; JARVISE_ASSIST_EXECUTE must equal the mode the one running
# container has (any change refused). Only flag names are printed. Unreadable
# config fails closed. paper_deploy.py repeats the check inside the span.
check_live_flags() {
  local refused
  if ! refused="$(python3 infra/deploy/compose_guard.py live-flags --config-file "$run_dir/paper.json")"; then
    die "live trading flags could not be read from the effective compose config"
  fi
  refused="$(printf '%s' "$refused" | tr '\n' ' ')"
  [[ -z "${refused// /}" ]] || die "live trading flags are not allowed for this deploy: ${refused% }"
}
# <<< live-flags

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
bash infra/deploy/hermes-redeploy.sh --check-settings

uid="$(env_get JARVISE_UID)"; uid="${uid:-1000}"
gid="$(env_get JARVISE_GID)"; gid="${gid:-1000}"
hermes_uid="$(env_get HERMES_UID)"; hermes_uid="${hermes_uid:-10000}"
hermes_gid="$(env_get HERMES_GID)"; hermes_gid="${hermes_gid:-10000}"
export JARVISE_UID="$uid" JARVISE_GID="$gid"
export DEPLOY_OWN_HERMES_UID="$hermes_uid" DEPLOY_OWN_HERMES_GID="$hermes_gid"

# Resolve the effective configuration of THIS checkout once. The guard, the
# build and every container change below read only this frozen file, so an
# edit to .env or the compose files after the guard cannot slip in.
# compose_guard.py proves the file round-trips before it is used.
run_dir="$(python3 infra/deploy/compose_guard.py mkrun --root /var/lib/jarvise/deploy)" || die "could not create a private run directory"
trap 'rm -rf "$run_dir"' EXIT
python3 infra/deploy/compose_guard.py freeze --out "$run_dir/paper.json" || die "could not freeze the effective compose config"
COMPOSE=(docker compose --project-name jarvise --project-directory /opt/jarvise --env-file "$run_dir/empty.env" -f "$run_dir/paper.json")

# Paper only: refuse before any build or container change if the frozen
# jobs/web configuration enables a live flag.
check_live_flags

# The paper stack is exactly the services without a profile, named explicitly so
# a profile selected in .env cannot start Hermes services here.
paper_out="$(python3 infra/deploy/compose_guard.py paper-services --config-file "$run_dir/paper.json")" || die "could not list the paper services from the compose config"
paper_services=()
while IFS= read -r _svc; do
  [[ -n "$_svc" ]] && paper_services+=("$_svc")
done <<< "$paper_out"
[[ ${#paper_services[@]} -gt 0 ]] || die "the compose config lists no paper services"

# Build first (no downtime). Nothing is stopped until paper_deploy.py has an
# admitted span.
"${COMPOSE[@]}" build

# The span: admission for the whole stop..settle time, the final flag guard,
# 'stop jobs web' with the writers confirmed stopped (every container row),
# ownership (fix-ownership.sh), 'up -d' of the paper services, web /healthz
# (healthz-wait.sh "http://${tailscale_ip}:8080/healthz"), and jobs and web
# settled healthy. Exit 2: refused before any stop; 1: failed (writers that
# were active are started again when the failure came before 'up').
python3 infra/deploy/paper_deploy.py span \
  --config-file "$run_dir/paper.json" \
  --services "${paper_services[@]}" \
  --healthz-url "http://${tailscale_ip}:8080/healthz" \
  --own-cmd infra/deploy/fix-ownership.sh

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

DEPLOY_PREVIOUS_SHA="$previous_sha" bash infra/deploy/hermes-redeploy.sh "${deploy_sha}" "${deploy_start_epoch}"
