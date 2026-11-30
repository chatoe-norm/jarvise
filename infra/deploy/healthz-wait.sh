#!/usr/bin/env bash
# Wait until a Jarvise web /healthz URL is healthy, or only check the settings.
#
# Healthy means HTTP 200 and a valid JSON object whose top-level paper_only
# value is boolean true. A nested paper_only, false, a missing key, the string
# "true", the number 1, a top-level array, and malformed JSON are not healthy.
# The body is parsed with python3 -I (isolated mode: the checkout is not on
# sys.path). If python3 is missing, the wait fails closed. There is no regex
# fallback.
#
# Usage:
#   healthz-wait.sh URL
#   healthz-wait.sh --check-settings
#
# --check-settings validates the settings below and exits. It takes no URL and
# does not run curl or python3.
#
# Exit codes:
#   exit 0  healthy, or --check-settings and every setting is valid
#   exit 1  not healthy, the deadline is exhausted, or python3 is missing
#   exit 2  usage error (wrong arguments). Distinct from an invalid setting.
#   exit 3  invalid setting. The message names the variable. Distinct from
#           vps-deploy.sh die, which exits 2 for "deploy refused".
#
# Each setting is a positive integer of at most 18 digits, so the range check
# cannot overflow bash's signed 64-bit arithmetic. Unset uses the default. An
# invalid value, or a value above its MAX, exits 3 and names the variable (it
# does not fall back to the default). Each MAX is itself a setting:
#   DEPLOY_HEALTHZ_ATTEMPTS            default 30     maximum curl attempts
#   DEPLOY_HEALTHZ_ATTEMPTS_MAX        default 1000   upper bound for ATTEMPTS
#   DEPLOY_HEALTHZ_INTERVAL_S          default 2      seconds to sleep between attempts
#   DEPLOY_HEALTHZ_INTERVAL_S_MAX      default 300    upper bound for INTERVAL_S
#   DEPLOY_HEALTHZ_TIMEOUT_S           default 90     overall deadline in whole seconds
#                                                     (±1 s). Each curl --max-time,
#                                                     --connect-timeout, and each sleep
#                                                     is capped to the seconds still
#                                                     remaining. A response that finishes
#                                                     after the deadline is not accepted.
#   DEPLOY_HEALTHZ_TIMEOUT_S_MAX       default 3600   upper bound for TIMEOUT_S
#   DEPLOY_HEALTHZ_CURL_MAX_TIME_S     default 5      per-request curl --max-time ceiling
#   DEPLOY_HEALTHZ_CURL_MAX_TIME_S_MAX default 300    upper bound for CURL_MAX_TIME_S
#
# GitHub Deploy runs vps-deploy.sh under sudo. sudo's env_reset drops
# DEPLOY_HEALTHZ_*, so these defaults apply on that path and are changed by PR.
# This helper is run by path after git checkout, so a new default takes effect
# in the same deploy. A manual `sudo VAR=... vps-deploy.sh` override needs
# root, or a sudo rule that allows it (`ALL` or `SETENV`):
#   sudo DEPLOY_HEALTHZ_ATTEMPTS=60 /opt/jarvise/infra/deploy/vps-deploy.sh
#
# vps-deploy.sh calls --check-settings after git checkout and before build.
# Like any edit to vps-deploy.sh, that early check takes effect from the
# following deploy. vps-deploy.sh replaces itself via `git checkout` while it
# is running. The first deploy after this change merges still runs the old single curl.
# This helper takes effect from the next deploy.
set -euo pipefail

export LC_ALL=C

# 18 digits stays inside signed 64-bit (2^63-1 has 19 digits).
max_digits=18

mode="wait"
url=""
if [[ $# -eq 1 && "$1" == "--check-settings" ]]; then
  mode="check"
elif [[ $# -ne 1 || -z "${1:-}" ]]; then
  echo "usage: healthz-wait.sh URL | healthz-wait.sh --check-settings" >&2
  exit 2
else
  url="$1"
fi

require_pos_int() {
  local name="$1"
  local value="$2"
  local pattern='^[1-9][0-9]*$'
  if [[ ! "$value" =~ $pattern ]]; then
    echo "invalid ${name}: '${value}' is not a positive integer" >&2
    exit 3
  fi
  # Length only. The value itself is not evaluated as arithmetic here.
  if (( ${#value} > max_digits )); then
    echo "invalid ${name}: '${value}' exceeds ${max_digits} digits" >&2
    exit 3
  fi
}

require_at_most() {
  local name="$1"
  local value="$2"
  local max_name="$3"
  local max_value="$4"
  if (( value > max_value )); then
    echo "invalid ${name}: '${value}' is above ${max_name} (${max_value})" >&2
    exit 3
  fi
}

# Top-level object and boolean true only. Never prints the body. Exit 0 or 1.
paper_only_true() {
  python3 -I -c 'import json, sys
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
attempts_max="${DEPLOY_HEALTHZ_ATTEMPTS_MAX-1000}"
interval_s="${DEPLOY_HEALTHZ_INTERVAL_S-2}"
interval_max="${DEPLOY_HEALTHZ_INTERVAL_S_MAX-300}"
timeout_s="${DEPLOY_HEALTHZ_TIMEOUT_S-90}"
timeout_max="${DEPLOY_HEALTHZ_TIMEOUT_S_MAX-3600}"
curl_max="${DEPLOY_HEALTHZ_CURL_MAX_TIME_S-5}"
curl_max_max="${DEPLOY_HEALTHZ_CURL_MAX_TIME_S_MAX-300}"

require_pos_int DEPLOY_HEALTHZ_ATTEMPTS_MAX "$attempts_max"
require_pos_int DEPLOY_HEALTHZ_INTERVAL_S_MAX "$interval_max"
require_pos_int DEPLOY_HEALTHZ_TIMEOUT_S_MAX "$timeout_max"
require_pos_int DEPLOY_HEALTHZ_CURL_MAX_TIME_S_MAX "$curl_max_max"
require_pos_int DEPLOY_HEALTHZ_ATTEMPTS "$attempts"
require_pos_int DEPLOY_HEALTHZ_INTERVAL_S "$interval_s"
require_pos_int DEPLOY_HEALTHZ_TIMEOUT_S "$timeout_s"
require_pos_int DEPLOY_HEALTHZ_CURL_MAX_TIME_S "$curl_max"
require_at_most DEPLOY_HEALTHZ_ATTEMPTS "$attempts" DEPLOY_HEALTHZ_ATTEMPTS_MAX "$attempts_max"
require_at_most DEPLOY_HEALTHZ_INTERVAL_S "$interval_s" DEPLOY_HEALTHZ_INTERVAL_S_MAX "$interval_max"
require_at_most DEPLOY_HEALTHZ_TIMEOUT_S "$timeout_s" DEPLOY_HEALTHZ_TIMEOUT_S_MAX "$timeout_max"
require_at_most DEPLOY_HEALTHZ_CURL_MAX_TIME_S "$curl_max" DEPLOY_HEALTHZ_CURL_MAX_TIME_S_MAX "$curl_max_max"

if [[ "$mode" == "check" ]]; then
  exit 0
fi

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

  : > "$body_file"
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
    last_reason="(curl exit ${curl_rc})"
  else
    one_line=$(printf '%s' "$body" | tr '\n\r' ' ')
    prefix=${one_line:0:80}
    if [[ "$curl_rc" -ne 0 ]]; then
      curl_note=" (curl exit ${curl_rc})"
    else
      curl_note=""
    fi
    if [[ -n "$prefix" ]]; then
      last_reason="http ${http_code}: ${prefix}${curl_note}"
    else
      last_reason="http ${http_code}${curl_note}"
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
