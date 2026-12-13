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
set -euo pipefail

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
if [[ "$(env_get JARVISE_LIVE_TRADING | tr '[:upper:]' '[:lower:]')" == "true" ]]; then
  [[ -n "$(env_get BINANCE_TRADE_API_KEY)" ]] || die "JARVISE_LIVE_TRADING=true but BINANCE_TRADE_API_KEY is empty"
  echo "WARNING: JARVISE_LIVE_TRADING=true — live spot submit on Approve is enabled" >&2
fi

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
bash infra/deploy/deploy-window.sh

# Containers run as a non-root user (Dockerfile ARG JARVISE_UID/GID, default 1000). Bind mounts
# they must write (SQLite, HF cache, nlm session, Hermes digests) are chowned to that uid; secrets
# are made readable by it and nobody else. Co-tenant stacks under /opt/t4trip* are untouched.
"${COMPOSE[@]}" stop jobs web >/dev/null 2>&1 || true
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
