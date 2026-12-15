#!/bin/bash
# Bind-mount ownership for the non-root containers.
# Usage: fix-ownership.sh JARVISE_UID JARVISE_GID HERMES_UID HERMES_GID
# paper_deploy.py runs this from the checkout inside the admitted span, only
# after jobs and web are confirmed stopped, under a hard timeout. The ids come
# from the deploy's frozen compose config (compose_guard.owners: the jobs and
# hermes build args), never from the environment or a .env parse.
# Containers run as a non-root user (Dockerfile ARG JARVISE_UID/GID, default 1000). Bind mounts
# they must write (SQLite, HF cache, nlm session, Hermes digests) are chowned to that uid; secrets
# are made readable by it and nobody else. Co-tenant stacks under /opt/t4trip* are untouched.
set -euo pipefail
if [[ $# -ne 4 ]]; then
  echo "usage: fix-ownership.sh JARVISE_UID JARVISE_GID HERMES_UID HERMES_GID" >&2
  exit 2
fi
for _id in "$@"; do
  [[ "$_id" =~ ^[0-9]{1,10}$ ]] || { echo "fix-ownership: ids must be numbers" >&2; exit 2; }
done
uid="$1"
gid="$2"
hermes_uid="$3"
hermes_gid="$4"
# chown and chmod follow a final symlink; refuse one instead of changing its target.
if [[ -L data/hermes-external-context ]]; then
  echo "fix-ownership: data/hermes-external-context is a symlink" >&2
  exit 1
fi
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
# The gateway config.yaml is NOT written here: the Hermes step (hermes_deploy.py)
# is its only publisher, after a --check and inside its own admitted span.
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
