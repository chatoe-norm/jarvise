#!/bin/bash
# Bind-mount ownership for the non-root containers. paper_deploy.py runs this
# from /opt/jarvise inside the admitted span, only after jobs and web are
# confirmed stopped, under a hard timeout. Inputs (exported by vps-deploy.sh):
# JARVISE_UID/JARVISE_GID, DEPLOY_OWN_HERMES_UID/DEPLOY_OWN_HERMES_GID.
# Containers run as a non-root user (Dockerfile ARG JARVISE_UID/GID, default 1000). Bind mounts
# they must write (SQLite, HF cache, nlm session, Hermes digests) are chowned to that uid; secrets
# are made readable by it and nobody else. Co-tenant stacks under /opt/t4trip* are untouched.
set -euo pipefail
uid="${JARVISE_UID:?}"
gid="${JARVISE_GID:?}"
hermes_uid="${DEPLOY_OWN_HERMES_UID:?}"
hermes_gid="${DEPLOY_OWN_HERMES_GID:?}"
mkdir -p data/analytics data/nlm data/.cache secrets
# Do not delete data/openclaw. Host retirement of that tree is a separate owner decision.
mkdir -p data/hermes/gateway data/hermes/adapter data/hermes/adapter-smoke data/hermes/pilot-digests data/hermes/digests data/hermes-context data/hermes-external data/hermes-external-context
# Exclude data/hermes/gateway from the recursive Jarvise chown so a running Hermes
# state directory is not briefly owned by JARVISE_UID mid-redeploy (P3-5).
# Do not stop jobs/web/trading services for this research-only path.
if command -v find >/dev/null 2>&1; then
  find data -mindepth 1 -maxdepth 1 ! -name hermes -exec chown -R "$uid:$gid" {} +
  mkdir -p data/hermes
  find data/hermes -mindepth 1 -maxdepth 1 ! -name gateway -exec chown -R "$uid:$gid" {} +
else
  chown -R "$uid:$gid" data/analytics data/nlm data/.cache data/hermes-context data/hermes-external data/hermes-external-context 2>/dev/null || true
  chown -R "$uid:$gid" data/hermes/adapter data/hermes/adapter-smoke data/hermes/pilot-digests data/hermes/digests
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

