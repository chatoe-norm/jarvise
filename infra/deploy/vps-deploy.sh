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
# Also: one host lock for every deploy (GitHub or manual), live-trading flags
# must resolve to off before any container changes, a deploy needs a clear
# slot for the whole stop..healthz span (deploy-window.sh --need), and a
# failed stop of the SQLite writers aborts before ownership changes.
set -euo pipefail

# Production entry point: the no-deploy table is fixed (ICT, defaults in
# deploy-window.sh). Drop any DEPLOY_WINDOW_* a manual shell carries, and any
# ambient Compose project selection.
for _var in ${!DEPLOY_WINDOW_@}; do
  unset "$_var"
done
unset _var COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_PROFILES

# >>> deploy-lock
# acquire_deploy_lock FILE WAIT_S: hold an exclusive flock on fd 9 until exit.
# GitHub concurrency only covers workflow jobs; this also covers manual runs.
acquire_deploy_lock() {
  local file="$1" wait_s="$2"
  exec 9>>"$file" || return 1
  if ! flock -w "$wait_s" 9; then
    echo "deploy refused: another deploy holds $file" >&2
    return 1
  fi
}
# <<< deploy-lock

# >>> live-flags
# live_flags_on ENV_FILE: print the name of each live flag that Compose would
# pass to jobs/web as on. A set shell variable wins over .env (as in Compose);
# every .env occurrence counts. Values are never printed.
live_flag_names="JARVISE_LIVE_TRADING JARVISE_QUICK_EXECUTE JARVISE_ASSIST_EXECUTE JARVISE_ASSIST_REDUCE JARVISE_ASSIST_CANCEL_OWNER"
live_value_on() {
  local name="$1" v="$2"
  v=${v//$'\r'/}
  v="${v#"${v%%[![:space:]]*}"}"
  v="${v%"${v##*[![:space:]]}"}"
  v=${v#[\"\']}
  v=${v%[\"\']}
  v=$(printf '%s' "$v" | tr '[:upper:]' '[:lower:]')
  if [[ "$name" == "JARVISE_ASSIST_EXECUTE" ]]; then
    case "$v" in
      ""|off|paper|testnet) return 1 ;;
    esac
    return 0
  fi
  case "$v" in
    ""|0|off|false|no) return 1 ;;
  esac
  return 0
}
live_flags_on() {
  local file="$1" name val
  local -a vals
  for name in $live_flag_names; do
    vals=()
    if [[ -n "${!name+x}" ]]; then
      vals=("${!name}")
    elif [[ -f "$file" ]]; then
      while IFS= read -r val; do
        vals+=("$val")
      done < <(awk -F= -v k="$name" '{ sub(/^[ \t]*export[ \t]+/, "") } $1 == k { sub(/^[^=]*=/, ""); print }' "$file")
    fi
    for val in "${vals[@]+"${vals[@]}"}"; do
      if live_value_on "$name" "$val"; then
        printf '%s\n' "$name"
        break
      fi
    done
  done
}
# <<< live-flags

# >>> stop-writers
# stop_writers: stop the running SQLite writers (jobs, web) and prove they are
# down before ownership changes. On a partial stop, start the ones this call
# stopped again and return 1. Uses the COMPOSE array.
stop_writers() {
  local svc out
  local -a running=() still=()
  for svc in jobs web; do
    if ! out=$("${COMPOSE[@]}" ps -q --status running "$svc"); then
      echo "::error::cannot read the state of $svc before stopping it" >&2
      return 1
    fi
    if [[ -n "${out//[[:space:]]/}" ]]; then
      running+=("$svc")
    fi
  done
  if [[ ${#running[@]} -eq 0 ]]; then
    return 0
  fi
  if ! "${COMPOSE[@]}" stop "${running[@]}" >/dev/null; then
    echo "::warning::compose stop reported a failure; checking the writers" >&2
  fi
  for svc in "${running[@]}"; do
    if ! out=$("${COMPOSE[@]}" ps -q --status running "$svc") || [[ -n "${out//[[:space:]]/}" ]]; then
      still+=("$svc")
    fi
  done
  if [[ ${#still[@]} -eq 0 ]]; then
    return 0
  fi
  echo "::error::writers still running after stop: ${still[*]}; ownership not changed" >&2
  for svc in "${running[@]}"; do
    case " ${still[*]} " in
      *" $svc "*) ;;
      *) "${COMPOSE[@]}" start "$svc" >/dev/null || echo "::error::could not restart $svc" >&2 ;;
    esac
  done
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
acquire_deploy_lock /var/lock/jarvise-deploy.lock 900 || exit 2

env_get() { awk -F= -v k="$1" '$1==k{sub(/^[^=]*=/,""); print; exit}' .env; }
die() { echo "deploy refused: $*" >&2; exit 2; }

[[ -f .env ]] || die ".env missing"
tailscale_ip="$(env_get TAILSCALE_IP)"
[[ -n "$tailscale_ip" ]] || die "TAILSCALE_IP is empty in .env (control plane must bind to Tailscale)"
n8n_pw="$(env_get N8N_BASIC_AUTH_PASSWORD)"
[[ -n "$n8n_pw" && "$n8n_pw" != "change-me" ]] || die "N8N_BASIC_AUTH_PASSWORD is unset or still 'change-me'"
# Paper only: refuse before any build or container change if a live flag is on.
live_on="$(live_flags_on .env | tr '\n' ' ')"
[[ -z "${live_on// /}" ]] || die "live trading flags must be off for this deploy: ${live_on% }"

deploy_start_epoch=$(date +%s)

git fetch origin main
fetched_sha="$(git rev-parse FETCH_HEAD)"
deploy_sha="$(resolve_deploy_sha "$want_sha" "$fetched_sha")" || exit 2
if [[ -z "$deploy_sha" ]]; then
  echo "::notice::deploy skipped; main moved past the tested commit, the newer CI run deploys"
  exit 0
fi
git checkout -f -B main "$deploy_sha"
echo "deploying $deploy_sha"

bash infra/deploy/healthz-wait.sh --check-settings
bash infra/deploy/deploy-window.sh --check-settings
bash infra/deploy/hermes-redeploy.sh --check-settings

uid="$(env_get JARVISE_UID)"; uid="${uid:-1000}"
gid="$(env_get JARVISE_GID)"; gid="${gid:-1000}"
export JARVISE_UID="$uid" JARVISE_GID="$gid"
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)

# Build first (no downtime), then stop our writers before changing ownership so no root-owned
# SQLite -wal/-shm file can race the new non-root containers.
"${COMPOSE[@]}" build

# Wait out the no-deploy windows before this stop. The stop restarts jobs, which
# those windows protect, and the Hermes recreate below uses the same helper.
# --need covers the whole span to healthz: stop (grace), chown, up, readiness.
paper_need_s=900
bash infra/deploy/deploy-window.sh --need "$paper_need_s"

# Containers run as a non-root user (Dockerfile ARG JARVISE_UID/GID, default 1000). Bind mounts
# they must write (SQLite, HF cache, nlm session, Hermes digests) are chowned to that uid; secrets
# are made readable by it and nobody else. Co-tenant stacks under /opt/t4trip* are untouched.
stop_writers || exit 1
mkdir -p data/analytics data/nlm data/.cache secrets
# Do not delete data/openclaw. Host retirement of that tree is a separate owner decision.
mkdir -p data/hermes/gateway data/hermes/adapter data/hermes/adapter-smoke data/hermes/pilot-digests data/hermes/digests data/hermes-context data/hermes-external data/hermes-external-context
# Exclude data/hermes/gateway from the recursive Jarvise chown so a running Hermes
# state directory is not briefly owned by JARVISE_UID mid-redeploy (P3-5).
# Do not stop jobs/web/trading services for this research-only path.
hermes_uid="$(env_get HERMES_UID)"; hermes_uid="${hermes_uid:-10000}"
hermes_gid="$(env_get HERMES_GID)"; hermes_gid="${hermes_gid:-10000}"
if command -v find >/dev/null 2>&1; then
  find data -mindepth 1 -maxdepth 1 ! -name hermes -exec chown -R "$uid:$gid" {} +
  mkdir -p data/hermes
  find data/hermes -mindepth 1 -maxdepth 1 ! -name gateway -exec chown -R "$uid:$gid" {} +
else
  chown -R "$uid:$gid" data/analytics data/nlm data/.cache data/hermes-context data/hermes-external data/hermes-external-context 2>/dev/null || true
  chown -R "$uid:$gid" data/hermes/adapter data/hermes/adapter-smoke data/hermes/pilot-digests data/hermes/digests
fi
python3 infra/docker/hermes_config_toolsets.py --seed data/hermes/gateway/config.yaml --template config/hermes/config.yaml.template
chown -R "$hermes_uid:$hermes_gid" data/hermes/gateway
# Adapter, smoke admission dir, smoke pilot dir, and canonical digests stay on JARVISE_UID.
# Do not chown data/hermes/gateway here (that tree is HERMES_UID above).
# data/hermes-context is outside data/hermes, so the gateway exclusion does not cover it.
chown -R "$uid:$gid" data/hermes/adapter data/hermes/adapter-smoke data/hermes/pilot-digests data/hermes/digests
chown -R "$uid:$gid" data/hermes-context data/hermes-external data/hermes-external-context
chmod 0750 data/hermes-external-context
if [[ -n "$(ls -A secrets 2>/dev/null)" ]]; then
  chown -R "$uid:$gid" secrets
  find secrets -type d -exec chmod 0500 {} +
  find secrets -type f -exec chmod 0400 {} +
fi

# Paper-stack up does not select the hermes profile, so a stopped Hermes service
# stays stopped. Already-running ones are recreated when stale after healthz.
"${COMPOSE[@]}" up -d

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
docker compose -f docker-compose.yml -f docker-compose.prod.yml images 2>/dev/null || true
for svc in jobs web; do
  cid="$(docker compose -f docker-compose.yml -f docker-compose.prod.yml ps -q "$svc" 2>/dev/null || true)"
  [[ -n "$cid" ]] && docker inspect --format "  $svc {{.Image}} {{.Config.User}}" "$cid" || true
done

bash infra/deploy/healthz-wait.sh "http://${tailscale_ip}:8080/healthz"
bash infra/deploy/hermes-redeploy.sh "${deploy_sha}" "${deploy_start_epoch}"
