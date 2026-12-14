#!/usr/bin/env bash
# Standalone Hermes step: rebuild and force-recreate the running Hermes targets
# without touching jobs/web.
# Usage (from the checkout, normally /opt/jarvise):
#   hermes-redeploy.sh                   take the deploy lock, then deploy-run.sh --hermes-only
#   hermes-redeploy.sh --check-settings  validate the settings only
# A full deploy does not call this file: vps-deploy.sh execs deploy-run.sh, which
# runs the same Hermes step on the deploy's one frozen config. The lock is the
# fixed host lock; deploy_lock.py re-enters only through an inherited descriptor
# on that lock file's own inode, and otherwise waits up to 600s like any deploy.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${1:-}" == "--check-settings" && $# -eq 1 ]]; then
  exec bash "$here/deploy-run.sh" --check-settings
fi
if [[ $# -ne 0 ]]; then
  echo "usage: hermes-redeploy.sh | hermes-redeploy.sh --check-settings" >&2
  exit 2
fi
unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PATH_SEPARATOR
export COMPOSE_PROFILES=""
# >>> deploy-lock
exec python3 "$here/deploy_lock.py" exec --file /var/lock/jarvise-deploy.lock --wait 600 -- \
  bash "$here/deploy-run.sh" --hermes-only
# <<< deploy-lock
