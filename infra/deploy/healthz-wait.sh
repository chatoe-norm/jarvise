#!/usr/bin/env bash
# Wait until a Jarvise web /healthz URL is healthy.
#
# Healthy means HTTP 200 and a valid JSON object whose top-level paper_only
# value is boolean true. A nested paper_only, false, a missing key, the string
# "true", the number 1, a top-level array, and malformed JSON are not healthy.
# The body is parsed with python3's json module. If python3 is missing, the
# wait fails closed. There is no regex fallback.
#
# Usage: healthz-wait.sh URL
#
# Settings are positive integers. Unset uses the default. An invalid value exits 2
# and names the variable (it does not fall back to the default):
#   DEPLOY_HEALTHZ_ATTEMPTS         default 30   maximum curl attempts
#   DEPLOY_HEALTHZ_INTERVAL_S       default 2    seconds to sleep between attempts
#   DEPLOY_HEALTHZ_TIMEOUT_S        default 90   overall deadline; each curl --max-time,
#                                                --connect-timeout, and each sleep is
#                                                capped to the seconds still remaining.
#                                                A response that finishes after the
#                                                deadline is not accepted.
#   DEPLOY_HEALTHZ_CURL_MAX_TIME_S  default 5    per-request curl --max-time ceiling
#
# GitHub Deploy runs vps-deploy.sh under sudo, which drops the caller's environment,
# so these defaults apply there. Override them on a manual run:
#   sudo DEPLOY_HEALTHZ_ATTEMPTS=60 /opt/jarvise/infra/deploy/vps-deploy.sh
#
# vps-deploy.sh replaces itself via `git checkout` while it is running.
# The first deploy after this change merges still runs the old single curl.
# This helper takes effect from the next deploy.
set -euo pipefail

export LC_ALL=C

if [[ $# -ne 1 || -z "${1:-}" ]]; then
  echo "usage: healthz-wait.sh URL" >&2
  exit 2
fi
url="$1"

require_pos_int() {
  local name="$1"
  local value="$2"
  local pattern='^[1-9][0-9]*$'
  if [[ ! "$value" =~ $pattern ]]; then
    echo "invalid ${name}: '${value}' is not a positive integer" >&2
    exit 2
  fi
}

# Top-level object and boolean true only. Never prints the body. Exit 0 or 1.
paper_only_true() {
  python3 -c 'import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        payload = json.load(handle)
except (OSError, UnicodeError, json.JSONDecodeError):
    raise SystemExit(1)
if type(payload) is not dict:
    raise SystemExit(1)
flag = payload.get("paper_only")
raise SystemExit(0 if type(flag) is bool and flag is True else 1)
' "$1" 2>/dev/null
}

attempts="${DEPLOY_HEALTHZ_ATTEMPTS-30}"
interval_s="${DEPLOY_HEALTHZ_INTERVAL_S-2}"
timeout_s="${DEPLOY_HEALTHZ_TIMEOUT_S-90}"
curl_max="${DEPLOY_HEALTHZ_CURL_MAX_TIME_S-5}"
require_pos_int DEPLOY_HEALTHZ_ATTEMPTS "$attempts"
require_pos_int DEPLOY_HEALTHZ_INTERVAL_S "$interval_s"
require_pos_int DEPLOY_HEALTHZ_TIMEOUT_S "$timeout_s"
require_pos_int DEPLOY_HEALTHZ_CURL_MAX_TIME_S "$curl_max"

if ! command -v python3 >/dev/null 2>&1; then
  echo "healthz wait failed: python3 is required to parse the healthz JSON body" >&2
  exit 1
fi

body_file=$(mktemp "${TMPDIR:-/tmp}/healthz-wait.XXXXXX")
trap 'rm -f "$body_file"' EXIT

attempt=0
last_reason="no attempt finished"
SECONDS=0

while (( attempt < attempts )); do
  remaining=$((timeout_s - SECONDS))
  if (( remaining < 1 )); then
    echo "healthz wait failed: deadline ${timeout_s}s exhausted after ${attempt} attempt(s): ${last_reason}" >&2
    exit 1
  fi
  attempt=$((attempt + 1))

  this_max=$curl_max
  if (( remaining < this_max )); then
    this_max=$remaining
  fi

  curl_rc=0
  http_code=$(
    curl --silent --show-error \
      --connect-timeout "$this_max" --max-time "$this_max" \
      --output "$body_file" --write-out '%{http_code}' -- "$url" 2>/dev/null
  ) || curl_rc=$?
  body=$(<"$body_file")

  if [[ "$curl_rc" -eq 0 && "$http_code" == "200" ]] && paper_only_true "$body_file"; then
    if (( SECONDS >= timeout_s )); then
      last_reason="healthy response arrived after the ${timeout_s}s deadline"
      echo "healthz wait failed: deadline ${timeout_s}s exhausted after ${attempt} attempt(s): ${last_reason}" >&2
      exit 1
    fi
    printf '%s\n' "$body"
    exit 0
  fi

  if [[ "$curl_rc" -ne 0 && ( -z "$http_code" || "$http_code" == "000" ) ]]; then
    last_reason="curl exit ${curl_rc}"
  else
    one_line=$(printf '%s' "$body" | tr '\n\r' ' ')
    prefix=${one_line:0:80}
    if [[ -n "$prefix" ]]; then
      last_reason="http ${http_code}: ${prefix}"
    else
      last_reason="http ${http_code}"
    fi
  fi
  echo "healthz attempt ${attempt}/${attempts}: ${last_reason}" >&2

  if (( attempt >= attempts )); then
    break
  fi
  remaining=$((timeout_s - SECONDS))
  if (( remaining < 1 )); then
    echo "healthz wait failed: deadline ${timeout_s}s exhausted after ${attempt} attempt(s): ${last_reason}" >&2
    exit 1
  fi
  sleep_for=$interval_s
  if (( remaining < sleep_for )); then
    sleep_for=$remaining
  fi
  sleep "$sleep_for"
done

echo "healthz wait failed: ${attempts} attempts exhausted: ${last_reason}" >&2
exit 1
