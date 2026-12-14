#!/usr/bin/env bash
# Compatibility shim. The no-deploy windows now live in deploy_window.py, which
# vps-deploy.sh and the Hermes step call directly. This file stays for the
# first automatic deploy: a launcher already on disk may still call
#   deploy-window.sh --check-settings | --need SECONDS
# after it checks out this tree. Remove it once no launcher calls it.
# Exit: 0 clear (after any wait), 1 the wait would exceed DEPLOY_WINDOW_MAX_WAIT_S
# (default 1800), 2 usage, 3 invalid setting.
set -euo pipefail
exec python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deploy_window.py" shim "$@"
