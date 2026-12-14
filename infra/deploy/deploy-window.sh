#!/usr/bin/env bash
# Block (wait out) Jarvise no-deploy windows, or only check the settings.
#
# Clocks are Asia/Bangkok. The offset below is added to a UTC epoch. This
# script does not call `date -d` or `date --date` (those differ on GNU and BSD).
# It uses `date +%s` only when DEPLOY_WINDOW_NOW_EPOCH is unset, then arithmetic
# on epoch seconds.
#
# Windows (defaults), inclusive of every second in those minutes:
#   morning batch: minute-of-day 493 through 501 (08:13:00 through 08:21:59),
#                  clear at 08:22:00
#   scan slots:    hours where hour % 4 == 0, i.e. 00, 04, 08, 12, 16, 20,
#                  minutes 18 through 26, clear at :27:00
# Hour 08 chains: 08:13 is inside the morning window, and 08:22 is still inside
# the 08:18–08:26 scan window, so a wait that starts at 08:13 runs until 08:27.
#
# Usage:
#   deploy-window.sh
#   deploy-window.sh --need SECONDS
#   deploy-window.sh --check-settings
#
# --check-settings validates the settings below and exits. It does not sleep.
# --need SECONDS also treats a window that starts within SECONDS from now as
# active, so a restart that takes up to SECONDS (stop grace + recreate +
# readiness) cannot run into a window. hermes-redeploy.sh and vps-deploy.sh
# call it this way. SECONDS is a positive integer, at most 7200 (else exit 3).
#
# Exit codes:
#   exit 0  outside every window, the wait finished, or --check-settings is valid
#   exit 1  the wait until clear would exceed DEPLOY_WINDOW_MAX_WAIT_S
#           (nothing is deployed; this script does not sleep in that case)
#   exit 2  usage error (wrong arguments). Distinct from an invalid setting.
#   exit 3  invalid setting. The message names the variable. Distinct from
#           vps-deploy.sh die, which exits 2 for "deploy refused".
#
# There is no off switch. Unset uses the default. An invalid value, including
# an empty one, or a value above its MAX, exits 3 and names the variable (it
# does not fall back to the default). Each MAX is itself a setting. Each
# number is a positive integer of at most 18 digits, so the range check cannot
# overflow bash's signed 64-bit arithmetic.
#
#   DEPLOY_WINDOW_UTC_OFFSET_S       default 25200   seconds added to UTC (Bangkok)
#   DEPLOY_WINDOW_UTC_OFFSET_S_MAX   default 50400   upper bound (UTC+14)
#   DEPLOY_WINDOW_MORNING_START_MIN  default 493     minute of day, 08:13
#   DEPLOY_WINDOW_MORNING_START_MIN_MAX default 1439
#   DEPLOY_WINDOW_MORNING_END_MIN    default 501     minute of day, 08:21
#   DEPLOY_WINDOW_MORNING_END_MIN_MAX default 1439
#   DEPLOY_WINDOW_SCAN_HOUR_STEP     default 4       hour % step == 0 is a scan hour
#   DEPLOY_WINDOW_SCAN_HOUR_STEP_MAX default 24
#   DEPLOY_WINDOW_SCAN_START_MIN     default 18      minute of the scan hour
#   DEPLOY_WINDOW_SCAN_START_MIN_MAX default 59
#   DEPLOY_WINDOW_SCAN_END_MIN       default 26
#   DEPLOY_WINDOW_SCAN_END_MIN_MAX   default 59
#   DEPLOY_WINDOW_MAX_WAIT_S         default 1800    longest total sleep, 30 minutes
#   DEPLOY_WINDOW_MAX_WAIT_S_MAX     default 3600
#   DEPLOY_WINDOW_POLL_S             default 15      re-check the windows after each sleep
#   DEPLOY_WINDOW_POLL_S_MAX         default 600
#
# DEPLOY_WINDOW_NOW_EPOCH (test-only) replaces `date +%s` as the start epoch.
# Slept seconds are still added, so a shimmed `sleep` advances the clock by the
# argument even when the epoch is frozen. Do not set this on the VPS.
# Without it, the real clock is read again after every sleep (a clock that
# steps back keeps the wait going), and the DEPLOY_WINDOW_MAX_WAIT_S budget
# counts the seconds actually slept, not wall-clock differences.
# vps-deploy.sh, the production entry point, unsets every DEPLOY_WINDOW_*
# variable before it runs, so a manual shell cannot shift the ICT table.
#
# GitHub Deploy runs vps-deploy.sh under sudo. sudo's env_reset drops
# DEPLOY_WINDOW_*, so these defaults apply on that path and are changed by PR.
# vps-deploy.sh calls this helper by path after git checkout, immediately
# before `stop jobs web`. The copy of vps-deploy.sh that starts is the file
# already on disk, so this wait first runs on the deploy after the merge.
set -euo pipefail

export LC_ALL=C

max_digits=18

usage_exit() {
  echo "usage: deploy-window.sh [--check-settings | --need SECONDS]" >&2
  exit 2
}
mode="wait"
need_s=0
if [[ $# -eq 1 && "$1" == "--check-settings" ]]; then
  mode="check"
elif [[ $# -eq 2 && "$1" == "--need" ]]; then
  if [[ ! "$2" =~ ^[1-9][0-9]{0,3}$ ]] || (( $2 > 7200 )); then
    echo "invalid --need: not a positive integer of at most 7200 seconds" >&2
    exit 3
  fi
  need_s=$2
elif [[ $# -ne 0 ]]; then
  usage_exit
fi

require_pos_int() {
  local name="$1"
  local value="$2"
  local pattern='^[1-9][0-9]*$'
  if [[ ! "$value" =~ $pattern ]]; then
    echo "invalid ${name}: '${value}' is not a positive integer" >&2
    exit 3
  fi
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

require_order() {
  local end_name="$1"
  local end_value="$2"
  local start_name="$3"
  local start_value="$4"
  if (( end_value < start_value )); then
    echo "invalid ${end_name}: '${end_value}' is below ${start_name} (${start_value})" >&2
    exit 3
  fi
}

offset_s="${DEPLOY_WINDOW_UTC_OFFSET_S-25200}"
offset_max="${DEPLOY_WINDOW_UTC_OFFSET_S_MAX-50400}"
morning_start="${DEPLOY_WINDOW_MORNING_START_MIN-493}"
morning_start_max="${DEPLOY_WINDOW_MORNING_START_MIN_MAX-1439}"
morning_end="${DEPLOY_WINDOW_MORNING_END_MIN-501}"
morning_end_max="${DEPLOY_WINDOW_MORNING_END_MIN_MAX-1439}"
scan_step="${DEPLOY_WINDOW_SCAN_HOUR_STEP-4}"
scan_step_max="${DEPLOY_WINDOW_SCAN_HOUR_STEP_MAX-24}"
scan_start="${DEPLOY_WINDOW_SCAN_START_MIN-18}"
scan_start_max="${DEPLOY_WINDOW_SCAN_START_MIN_MAX-59}"
scan_end="${DEPLOY_WINDOW_SCAN_END_MIN-26}"
scan_end_max="${DEPLOY_WINDOW_SCAN_END_MIN_MAX-59}"
max_wait="${DEPLOY_WINDOW_MAX_WAIT_S-1800}"
max_wait_max="${DEPLOY_WINDOW_MAX_WAIT_S_MAX-3600}"
poll_s="${DEPLOY_WINDOW_POLL_S-15}"
poll_max="${DEPLOY_WINDOW_POLL_S_MAX-600}"

require_pos_int DEPLOY_WINDOW_UTC_OFFSET_S_MAX "$offset_max"
require_pos_int DEPLOY_WINDOW_MORNING_START_MIN_MAX "$morning_start_max"
require_pos_int DEPLOY_WINDOW_MORNING_END_MIN_MAX "$morning_end_max"
require_pos_int DEPLOY_WINDOW_SCAN_HOUR_STEP_MAX "$scan_step_max"
require_pos_int DEPLOY_WINDOW_SCAN_START_MIN_MAX "$scan_start_max"
require_pos_int DEPLOY_WINDOW_SCAN_END_MIN_MAX "$scan_end_max"
require_pos_int DEPLOY_WINDOW_MAX_WAIT_S_MAX "$max_wait_max"
require_pos_int DEPLOY_WINDOW_POLL_S_MAX "$poll_max"
require_pos_int DEPLOY_WINDOW_UTC_OFFSET_S "$offset_s"
require_pos_int DEPLOY_WINDOW_MORNING_START_MIN "$morning_start"
require_pos_int DEPLOY_WINDOW_MORNING_END_MIN "$morning_end"
require_pos_int DEPLOY_WINDOW_SCAN_HOUR_STEP "$scan_step"
require_pos_int DEPLOY_WINDOW_SCAN_START_MIN "$scan_start"
require_pos_int DEPLOY_WINDOW_SCAN_END_MIN "$scan_end"
require_pos_int DEPLOY_WINDOW_MAX_WAIT_S "$max_wait"
require_pos_int DEPLOY_WINDOW_POLL_S "$poll_s"
require_at_most DEPLOY_WINDOW_UTC_OFFSET_S "$offset_s" DEPLOY_WINDOW_UTC_OFFSET_S_MAX "$offset_max"
require_at_most DEPLOY_WINDOW_MORNING_START_MIN "$morning_start" DEPLOY_WINDOW_MORNING_START_MIN_MAX "$morning_start_max"
require_at_most DEPLOY_WINDOW_MORNING_END_MIN "$morning_end" DEPLOY_WINDOW_MORNING_END_MIN_MAX "$morning_end_max"
require_at_most DEPLOY_WINDOW_SCAN_HOUR_STEP "$scan_step" DEPLOY_WINDOW_SCAN_HOUR_STEP_MAX "$scan_step_max"
require_at_most DEPLOY_WINDOW_SCAN_START_MIN "$scan_start" DEPLOY_WINDOW_SCAN_START_MIN_MAX "$scan_start_max"
require_at_most DEPLOY_WINDOW_SCAN_END_MIN "$scan_end" DEPLOY_WINDOW_SCAN_END_MIN_MAX "$scan_end_max"
require_at_most DEPLOY_WINDOW_MAX_WAIT_S "$max_wait" DEPLOY_WINDOW_MAX_WAIT_S_MAX "$max_wait_max"
require_at_most DEPLOY_WINDOW_POLL_S "$poll_s" DEPLOY_WINDOW_POLL_S_MAX "$poll_max"
require_order DEPLOY_WINDOW_MORNING_END_MIN "$morning_end" DEPLOY_WINDOW_MORNING_START_MIN "$morning_start"
require_order DEPLOY_WINDOW_SCAN_END_MIN "$scan_end" DEPLOY_WINDOW_SCAN_START_MIN "$scan_start"

now_override="${DEPLOY_WINDOW_NOW_EPOCH-}"
if [[ -n "$now_override" ]]; then
  now_pattern='^(0|[1-9][0-9]*)$'
  if [[ ! "$now_override" =~ $now_pattern ]]; then
    echo "invalid DEPLOY_WINDOW_NOW_EPOCH: not an epoch integer" >&2
    exit 3
  fi
  if (( ${#now_override} > max_digits )); then
    echo "invalid DEPLOY_WINDOW_NOW_EPOCH: exceeds ${max_digits} digits" >&2
    exit 3
  fi
fi

if [[ "$mode" == "check" ]]; then
  exit 0
fi

# Seconds after local midnight. offset is added to the UTC epoch first.
local_sod() {
  local epoch="$1"
  local shifted sod
  shifted=$((epoch + offset_s))
  sod=$((shifted % 86400))
  if (( sod < 0 )); then
    sod=$((sod + 86400))
  fi
  printf '%s\n' "$sod"
}

morning_active() {
  local sod="$1"
  local mod
  mod=$((sod / 60))
  (( mod >= morning_start && mod <= morning_end ))
}

scan_active() {
  local sod="$1"
  local hour minute
  hour=$((sod / 3600))
  minute=$(( (sod % 3600) / 60 ))
  (( hour % scan_step == 0 && minute >= scan_start && minute <= scan_end ))
}

window_active_epoch() {
  local sod
  sod=$(local_sod "$1")
  if morning_active "$sod"; then
    return 0
  fi
  if scan_active "$sod"; then
    return 0
  fi
  return 1
}

# midnight_epoch + seconds, which may be 86400 (next local midnight).
day_offset_epoch() {
  local midnight="$1"
  local sod_off="$2"
  printf '%s\n' $((midnight + sod_off))
}

soonest_end_epoch() {
  local epoch="$1"
  local sod midnight cand best=""
  local hour send
  sod=$(local_sod "$epoch")
  midnight=$((epoch - sod))
  if morning_active "$sod"; then
    cand=$(day_offset_epoch "$midnight" $(( (morning_end + 1) * 60 )))
    best=$cand
  fi
  if scan_active "$sod"; then
    hour=$((sod / 3600))
    send=$(( hour * 3600 + (scan_end + 1) * 60 ))
    cand=$(day_offset_epoch "$midnight" "$send")
    if [[ -z "$best" || "$cand" -lt "$best" ]]; then
      best=$cand
    fi
  fi
  if [[ -z "$best" ]]; then
    printf '::error::no-deploy window: clock is inside a window but it has no end\n'
    exit 1
  fi
  if (( best <= epoch )); then
    printf '::error::no-deploy window: end %s is not after %s\n' "$best" "$epoch"
    exit 1
  fi
  printf '%s\n' "$best"
}

# First minute boundary in (epoch, epoch + need_s] that is inside a window, or
# nothing. Windows start on a whole local minute, so boundaries are enough.
next_start_within() {
  local epoch="$1"
  local sod b last
  (( need_s > 0 )) || return 0
  sod=$(local_sod "$epoch")
  b=$((epoch + 60 - sod % 60))
  last=$((epoch + need_s))
  while (( b <= last )); do
    if window_active_epoch "$b"; then
      printf '%s\n' "$b"
      return 0
    fi
    b=$((b + 60))
  done
}

# Blocked: inside a window now, or one starts before need_s seconds pass.
blocked_epoch() {
  window_active_epoch "$1" || [[ -n "$(next_start_within "$1")" ]]
}

# Earliest time from which need_s seconds are clear of every window.
clear_for_need() {
  local t="$1"
  local n=0 start
  while true; do
    if window_active_epoch "$t"; then
      t=$(clear_of "$t")
    else
      start=$(next_start_within "$t")
      if [[ -z "$start" ]]; then
        break
      fi
      t=$(clear_of "$start")
    fi
    n=$((n + 1))
    if (( n > 8 )); then
      printf '::error::no-deploy window: no clear slot of %ss found\n' "$need_s"
      exit 1
    fi
  done
  printf '%s\n' "$t"
}

# Walk chained windows (morning into the hour-08 scan slot).
clear_of() {
  local t="$1"
  local n=0
  local next
  while window_active_epoch "$t"; do
    next=$(soonest_end_epoch "$t")
    t=$next
    n=$((n + 1))
    if (( n > 4 )); then
      printf '::error::no-deploy window: chained windows did not end\n'
      exit 1
    fi
  done
  printf '%s\n' "$t"
}

fmt_bkk() {
  local sod h m s
  sod=$(local_sod "$1")
  h=$((sod / 3600))
  m=$(( (sod % 3600) / 60 ))
  s=$((sod % 60))
  printf '%02d:%02d:%02d' "$h" "$m" "$s"
}

current_epoch() {
  if [[ -n "$now_override" ]]; then
    printf '%s\n' "$now_override"
  else
    date +%s
  fi
}

origin=$(current_epoch)
if ! blocked_epoch "$origin"; then
  exit 0
fi

clear_epoch=$(clear_for_need "$origin")
wait_s=$((clear_epoch - origin))
if (( wait_s > max_wait )); then
  printf '::error::no-deploy window: waiting %ss until Asia/Bangkok %s exceeds DEPLOY_WINDOW_MAX_WAIT_S (%s); not deploying\n' \
    "$wait_s" "$(fmt_bkk "$clear_epoch")" "$max_wait"
  exit 1
fi

printf '::notice::no-deploy window: Asia/Bangkok %s, waiting %ss until %s\n' \
  "$(fmt_bkk "$origin")" "$wait_s" "$(fmt_bkk "$clear_epoch")"

slept=0
while true; do
  if [[ -n "$now_override" ]]; then
    now=$((origin + slept))
  else
    now=$(date +%s)
  fi
  if ! blocked_epoch "$now"; then
    exit 0
  fi
  clear_epoch=$(clear_for_need "$now")
  remain=$((clear_epoch - now))
  if (( slept + remain > max_wait )); then
    printf '::error::no-deploy window: waiting %ss until Asia/Bangkok %s exceeds DEPLOY_WINDOW_MAX_WAIT_S (%s); not deploying\n' \
      "$((slept + remain))" "$(fmt_bkk "$clear_epoch")" "$max_wait"
    exit 1
  fi
  if (( remain < 1 )); then
    printf '::error::no-deploy window: still inside at Asia/Bangkok %s\n' "$(fmt_bkk "$now")"
    exit 1
  fi
  chunk=$poll_s
  if (( chunk > remain )); then
    chunk=$remain
  fi
  sleep "$chunk"
  slept=$((slept + chunk))
done
