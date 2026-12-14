#!/bin/bash
# Deploy, stage 1: lock, fetch, checkout, then hand over to stage 2 from the
# checkout. Run as root on the VPS (self-hosted runner -> sudo).
# Usage: vps-deploy.sh [TESTED_SHA]
#   With TESTED_SHA (GitHub Deploy passes the CI run's head_sha), deploy exactly that commit:
#   skip if main has moved past it (the newer commit's CI run deploys), refuse if it is not
#   on main. Without it (manual fallback), deploy the current origin/main as before.
# This file only takes the host lock (deploy_lock.py), resolves and checks out
# the commit, and then execs infra/deploy/deploy-run.sh FROM THE CHECKED-OUT
# TREE with the lock descriptor inherited. Stage 2 does everything else (one
# frozen config, guards, one build, the paper span, the Hermes step, the final
# check), so a deploy runs one version of the glue and of the Python it calls.
# The runner starts the copy of this file already on disk under /opt/jarvise,
# so a change to THIS file first applies on the deploy after the merge that
# introduces it; a change to stage 2 applies on the same deploy.
set -euo pipefail

# Production entry point: the no-deploy table is fixed (ICT). Drop any
# DEPLOY_WINDOW_* a manual shell carries, and any ambient Compose project selection.
for _var in ${!DEPLOY_WINDOW_@}; do
  unset "$_var"
done
unset _var COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PATH_SEPARATOR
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
[[ -f .env ]] || { echo "deploy refused: .env missing" >&2; exit 2; }

git fetch origin main
fetched_sha="$(git rev-parse FETCH_HEAD)"
deploy_sha="$(resolve_deploy_sha "$want_sha" "$fetched_sha")" || exit 2
if [[ -z "$deploy_sha" ]]; then
  echo "::notice::deploy skipped; main moved past the tested commit, the newer CI run deploys"
  exit 0
fi
git checkout -f -B main "$deploy_sha"
echo "deploying $deploy_sha"

# Stage 2 from the tree just checked out (relative path: the checkout's own copy).
exec bash infra/deploy/deploy-run.sh "$deploy_sha"
