#!/usr/bin/env bash
# Wait until a Jarvise web /healthz URL is healthy.
#
# Healthy means HTTP 200 and a JSON boolean "paper_only": true.
# Whitespace around the colon is ignored. false, a string "true", and a missing key are not healthy.
#
# Usage: healthz-wait.sh URL
#
# Settings are positive integers. Unset uses the default. An invalid value exits 2
# and names the variable (it does not fall back to the default):
#   DEPLOY_HEALTHZ_ATTEMPTS         default 30   maximum curl attempts
#   DEPLOY_HEALTHZ_INTERVAL_S       default 2    seconds to sleep between attempts
#   DEPLOY_HEALTHZ_TIMEOUT_S        default 90   overall deadline; stop when attempts or this deadline is exhausted
#   DEPLOY_HEALTHZ_CURL_MAX_TIME_S  default 5    per-request curl --max-time
#
# GitHub Deploy runs vps-deploy.sh under sudo, which drops the caller's environment,
# so these defaults apply there. Override them on a manual run:
#   sudo DEPLOY_HEALTHZ_ATTEMPTS=60 /opt/jarvise/infra/deploy/vps-deploy.sh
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

paper_only_true() {
  # JSON boolean true after "paper_only", not the string "true" and not a longer token.
  local pattern='"paper_only"[[:space:]]*:[[:space:]]*true([^[:alnum:]_]|$)'
  [[ "$1" =~ $pattern ]]
}

attempts="${DEPLOY_HEALTHZ_ATTEMPTS-30}"
interval_s="${DEPLOY_HEALTHZ_INTERVAL_S-2}"
timeout_s="${DEPLOY_HEALTHZ_TIMEOUT_S-90}"
curl_max="${DEPLOY_HEALTHZ_CURL_MAX_TIME_S-5}"
require_pos_int DEPLOY_HEALTHZ_ATTEMPTS "$attempts"
require_pos_int DEPLOY_HEALTHZ_INTERVAL_S "$interval_s"
require_pos_int DEPLOY_HEALTHZ_TIMEOUT_S "$timeout_s"
require_pos_int DEPLOY_HEALTHZ_CURL_MAX_TIME_S "$curl_max"

body_file=$(mktemp "${TMPDIR:-/tmp}/healthz-wait.XXXXXX")
trap 'rm -f "$body_file"' EXIT

attempt=0
last_reason="no attempt finished"
SECONDS=0

while (( attempt < attempts )); do
  if (( SECONDS >= timeout_s )); then
    echo "healthz wait failed: deadline ${timeout_s}s exhausted after ${attempt} attempt(s): ${last_reason}" >&2
    exit 1
  fi
  attempt=$((attempt + 1))

  curl_rc=0
  http_code=$(
    curl --silent --show-error --max-time "$curl_max" \
      --output "$body_file" --write-out '%{http_code}' -- "$url" 2>/dev/null
  ) || curl_rc=$?
  body=$(<"$body_file")

  if [[ "$curl_rc" -eq 0 && "$http_code" == "200" ]] && paper_only_true "$body"; then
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
  if (( SECONDS >= timeout_s )); then
    echo "healthz wait failed: deadline ${timeout_s}s exhausted after ${attempt} attempt(s): ${last_reason}" >&2
    exit 1
  fi
  sleep "$interval_s"
done

echo "healthz wait failed: ${attempts} attempts exhausted: ${last_reason}" >&2
exit 1
