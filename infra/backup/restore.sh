#!/bin/bash
# Restore a Jarvise backup directory produced by backup.sh.
#
# Usage:
#   infra/backup/restore.sh --from /opt/jarvise/backups/2026-10-03 --verify          # checksums + sqlite integrity only
#   infra/backup/restore.sh --from /opt/jarvise/backups/2026-10-03 --sqlite           # restore jarvise.db (stack stopped)
#   infra/backup/restore.sh --from DIR --all                                         # manifest-selected full restore
#   infra/backup/restore.sh --from DIR --sqlite --qdrant --redis --hermes-digests    # named components
#   infra/backup/restore.sh --from DIR --openclaw                                    # legacy files only
#   infra/backup/restore.sh --from DIR --tactics                                     # tactic exports only
#
# Restores stop the affected services, replace data, and start jobs, web, and n8n again.
# hermes-ingest is stopped before a digest extract and is never started by this script.
# The extract runs only after that stop succeeded and the container is not running,
# or compose has confirmed the service or container is absent. A docker error that
# cannot prove either state aborts before any live file is replaced.
# Nothing is deleted until every requested archive exists, is listed in SHA256SUMS, passes
# sha256sum --strict, and each requested tarball extracts as a tar with at least one
# member. Gzip that is not a tar, a truncated tar, and a zero-member tar are refused
# before any writer stops. backup.sh stores `.` (Redis, Qdrant), `data/hermes/digests`
# plus `data/hermes/adapter`, or `data/openclaw/exports/tactics`.
#
# Order: checksum preflight, stop writers, restore, kill-switch engage and readback,
# then start jobs, web, and n8n only. --all includes hermes-digests, legacy openclaw,
# and tactics only when SHA256SUMS lists that archive. Explicit flags stay strict.
# A SQLite or Redis restore stops jobs, web, and n8n first, restores every requested
# component, engages the kill switch in Redis and checks it, and only then starts those
# writers again. The switch stays engaged until the owner clears it on Ops after a written
# review. If it cannot be engaged, or a later component fails, the writers stay stopped
# and stderr says not to start them until jarvise:kill_switch=1 is set. The restore refuses
# to run while .env or an existing writer container (running, stopped, or restarting) has
# JARVISE_LIVE_TRADING on. A service with no container is skipped. With live on, an engaged
# switch makes risk_monitor flatten live spot positions.
set -euo pipefail

ROOT="${JARVISE_ROOT:-/opt/jarvise}"
COMPOSE=(docker compose -f "$ROOT/docker-compose.yml" -f "$ROOT/docker-compose.prod.yml")
KILL_KEY="jarvise:kill_switch"
KILL_REASON_KEY="jarvise:kill_switch:reason"
WRITERS=(jobs web n8n)
FROM=""; VERIFY=0; DO_SQLITE=0; DO_QDRANT=0; DO_REDIS=0; DO_HERMES=0; DO_OPENCLAW=0; DO_TACTICS=0; DO_ALL=0
WRITERS_STOPPED=0
HERMES_INGEST_HELD=0
# Never inherit TMP or TAR_TMP from the caller: cleanup deletes them (as root on the VPS).
TMP=""
TAR_TMP=""
HERMES_STOP_ERR=""
# Filled on first use so a caller cannot force the probe locale.
TAR_LC=""
# Removes TMP and TAR_TMP and, after the writers were stopped, tells the operator not to
# start them on any abort, including a signal that leaves $? at 0. trap - EXIT before exit
# keeps the original status (bash 3.2 would otherwise replace it with the trap's status).
cleanup() {
  local status=$?
  trap - EXIT
  if [[ -n "${TMP:-}" ]]; then
    rm -rf "$TMP" || true
  fi
  if [[ -n "${TAR_TMP:-}" ]]; then
    rm -rf "$TAR_TMP" || true
  fi
  if [[ -n "${HERMES_STOP_ERR:-}" ]]; then
    rm -f "$HERMES_STOP_ERR" || true
  fi
  if [[ "$WRITERS_STOPPED" -eq 1 ]]; then
    echo "restore aborted after the writers were stopped; do NOT start jobs web n8n until jarvise:kill_switch=1 is set (see docs/ops/disaster-recovery.md)" >&2
  fi
  # Printed on success and on failure. This script never starts hermes-ingest.
  if [[ "$HERMES_INGEST_HELD" -eq 1 ]]; then
    echo "hermes-ingest stays stopped; start it by name after review: ${COMPOSE[*]} --profile hermes start hermes-ingest" >&2
  fi
  exit "$status"
}
trap cleanup EXIT

while [[ $# -gt 0 ]]; do
  case "$1" in
    --from) FROM="$2"; shift 2 ;;
    --verify) VERIFY=1; shift ;;
    --sqlite) DO_SQLITE=1; shift ;;
    --qdrant) DO_QDRANT=1; shift ;;
    --redis) DO_REDIS=1; shift ;;
    --hermes-digests) DO_HERMES=1; shift ;;
    # Legacy: extract openclaw.tgz only. Never starts or stops a container.
    --openclaw) DO_OPENCLAW=1; shift ;;
    # Tactic exports only. Never starts or stops a container.
    --tactics) DO_TACTICS=1; shift ;;
    # Optional archives come from SHA256SUMS (see resolve_manifest_optionals).
    --all) DO_SQLITE=1; DO_QDRANT=1; DO_REDIS=1; DO_ALL=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
[[ -d "$FROM" ]] || { echo "--from DIR required and must exist" >&2; exit 2; }
# docker run -v needs an absolute path. A relative --from breaks after the writers stop.
FROM="$(cd "$FROM" && pwd)"
log() { printf '[restore %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
die() { echo "restore refused: $*" >&2; exit 2; }
# env_get KEY: the last KEY=value in $ROOT/.env. Strips CR, surrounding space, quotes,
# a leading "export ", and a trailing " # comment" (a # with whitespace before it,
# outside quotes). A # inside quotes, or with no preceding whitespace, stays in the value.
env_get() {
  [[ -f "$ROOT/.env" ]] || return 0
  awk -v k="$1" '
    function strip_inline_comment(s,    i, n, c, q) {
      n = length(s)
      q = ""
      for (i = 1; i <= n; i++) {
        c = substr(s, i, 1)
        if (q == "") {
          if (c == "\"" || c == "\047") {
            q = c
          } else if (c == "#" && i > 1 && (substr(s, i - 1, 1) == " " || substr(s, i - 1, 1) == "\t")) {
            return substr(s, 1, i - 1)
          }
        } else if (c == q) {
          q = ""
        }
      }
      return s
    }
    { sub(/\r$/, ""); sub(/^[ \t]*(export[ \t]+)?/, "") }
    index($0, k "=") == 1 { v = substr($0, length(k) + 2) }
    END {
      gsub(/^[ \t]+|[ \t]+$/, "", v)
      v = strip_inline_comment(v)
      gsub(/^[ \t]+|[ \t]+$/, "", v)
      if (v ~ /^".*"$/ || v ~ /^\047.*\047$/) v = substr(v, 2, length(v) - 2)
      print v
    }' "$ROOT/.env"
}

# Same truth set as jarvise_trade.flags.live_trading_enabled.
live_trading_on() {
  case "$(env_get JARVISE_LIVE_TRADING | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

# SHA256SUMS records are "<hex hash><whitespace>[*]<rest of line>".
# The name is the remainder of the line, not awk $2, so a space in the filename
# cannot satisfy a shorter requested name.
archive_listed() {
  local name="$1"
  awk -v name="$name" '
    {
      # sha256sum format: hash, one space, then a space (text) or * (binary), then the name.
      if (match($0, /^[0-9a-fA-F]+ [ *]/)) {
        f = substr($0, RLENGTH + 1)
        sub(/\r$/, "", f)
        if (f == name) ok = 1
      }
    }
    END { exit(ok ? 0 : 1) }
  ' "$FROM/SHA256SUMS"
}

# --all includes an optional archive only when SHA256SUMS lists it. A listed name is
# required (the file must exist and verify). An unlisted name is skipped. Explicit
# --hermes-digests, --openclaw, and --tactics stay strict when the name is absent.
resolve_manifest_optionals() {
  [[ "$DO_ALL" -eq 1 ]] || return 0
  [[ -f "$FROM/SHA256SUMS" ]] || return 0
  if archive_listed "hermes-digests.tgz"; then
    DO_HERMES=1
  elif [[ "$DO_HERMES" -eq 0 ]]; then
    log "hermes-digests.tgz is not listed in SHA256SUMS; skipping hermes digests"
  fi
  if archive_listed "openclaw.tgz"; then
    DO_OPENCLAW=1
  elif [[ "$DO_OPENCLAW" -eq 0 ]]; then
    log "openclaw.tgz is not listed in SHA256SUMS; skipping legacy openclaw files"
  fi
  if archive_listed "tactics.tgz"; then
    DO_TACTICS=1
  elif [[ "$DO_TACTICS" -eq 0 ]]; then
    log "tactics.tgz is not listed in SHA256SUMS; skipping tactics"
  fi
}

# Every requested archive must exist and be named in SHA256SUMS before any stop or wipe.
require_requested_archives() {
  local name
  local -a names=()
  [[ "$DO_SQLITE" -eq 1 ]] && names+=(jarvise.db.gz)
  [[ "$DO_REDIS" -eq 1 ]] && names+=(redis.tgz)
  [[ "$DO_QDRANT" -eq 1 ]] && names+=(qdrant.tgz)
  [[ "$DO_HERMES" -eq 1 ]] && names+=(hermes-digests.tgz)
  [[ "$DO_OPENCLAW" -eq 1 ]] && names+=(openclaw.tgz)
  [[ "$DO_TACTICS" -eq 1 ]] && names+=(tactics.tgz)
  [[ ${#names[@]} -eq 0 ]] && return 0
  [[ -f "$FROM/SHA256SUMS" ]] || die "missing SHA256SUMS in $FROM"
  for name in "${names[@]}"; do
    [[ -f "$FROM/$name" ]] || die "missing archive $name in $FROM"
    archive_listed "$name" || die "$name is not listed in SHA256SUMS"
  done
}

# English archive diagnostics. GNU tar's wording is translated under a non-C LC_ALL, and
# LC_ALL overrides LC_MESSAGES, so the probe sets LC_ALL. C.UTF-8 keeps non-ASCII member
# names intact; C is the fallback when that locale is not installed.
tar_lc() {
  if [[ -n "$TAR_LC" ]]; then
    return 0
  fi
  local locs
  locs="$(locale -a 2>/dev/null || true)"
  case "$locs" in
    *C.UTF-8*|*C.utf8*) TAR_LC="C.UTF-8" ;;
    *) TAR_LC="C" ;;
  esac
}

# GNU tar can exit 0 while printing these. bsdtar exits non-zero for the same files.
# Stored in a variable: bash 3.2 treats a quoted [[ =~ ]] pattern as literal text.
TAR_FATAL_RE='does not look like a tar archive|Skipping to next header|Unexpected EOF|Exiting with failure status|Unrecognized archive format|truncated gzip|Truncated tar|Damaged tar archive|Error opening archive|not recoverable|unexpected end of file|Child returned status'

tar_stderr_fatal() {
  local text
  text="$(cat "$1" 2>/dev/null || true)"
  [[ "$text" =~ $TAR_FATAL_RE ]]
}

# A requested tarball is valid only when both the listing and the extract exit 0, neither
# diagnostic is an archive rejection, and the listing has at least one member. Every
# member other than `.` or `./` must exist in the extract. `.` counts: that is the member
# `tar czf -C dir .` stores for an empty Redis or Qdrant volume. A zero-member tar (what
# GNU tar writes for an empty file list) is refused. Listing alone is not enough: GNU tar
# exits 0 for gzip that is not a tar. Member names that escape the probe directory are
# refused before the extract. TAR_TMP is global so the EXIT trap still deletes it after
# this function returns; it is never an inherited path.
tar_archive_ok() {
  local archive="$1"
  local list_status=0
  local extract_status=0
  local members=0
  local member=""
  local rel=""
  tar_lc
  TAR_TMP="$(mktemp -d)" || return 1
  mkdir -p "$TAR_TMP/root" "$TAR_TMP/meta" || return 1
  LC_ALL="$TAR_LC" tar tzf "$archive" \
    >"$TAR_TMP/meta/list.out" 2>"$TAR_TMP/meta/list.err" </dev/null || list_status=$?
  while IFS= read -r member || [[ -n "$member" ]]; do
    [[ -n "$member" ]] || continue
    case "$member" in
      /*|..|../*|*/..|*/../*) return 1 ;;
    esac
    members=$((members + 1))
  done < "$TAR_TMP/meta/list.out"
  # Extract even when the listing already looks empty or rejected. GNU tar's list of
  # gzip-wrapped junk exits 0; the extract status and its stderr are what we trust,
  # together with the member count below.
  LC_ALL="$TAR_LC" tar xzf "$archive" -C "$TAR_TMP/root" \
    >/dev/null 2>"$TAR_TMP/meta/extract.err" </dev/null || extract_status=$?
  if [[ "$extract_status" -ne 0 || "$list_status" -ne 0 ]]; then
    return 1
  fi
  if tar_stderr_fatal "$TAR_TMP/meta/extract.err" || tar_stderr_fatal "$TAR_TMP/meta/list.err"; then
    return 1
  fi
  [[ "$members" -ge 1 ]] || return 1
  while IFS= read -r member || [[ -n "$member" ]]; do
    [[ -n "$member" ]] || continue
    rel="${member#./}"
    rel="${rel%/}"
    [[ -z "$rel" || "$rel" == "." ]] && continue
    if [[ ! -e "$TAR_TMP/root/$rel" && ! -L "$TAR_TMP/root/$rel" ]]; then
      return 1
    fi
  done < "$TAR_TMP/meta/list.out"
  rm -rf "$TAR_TMP" || return 1
  TAR_TMP=""
  return 0
}

# Requested tarballs must extract before any stop or volume wipe. SQLite is checked below.
require_requested_tars() {
  local name
  local -a names=()
  [[ "$DO_REDIS" -eq 1 ]] && names+=(redis.tgz)
  [[ "$DO_QDRANT" -eq 1 ]] && names+=(qdrant.tgz)
  [[ "$DO_HERMES" -eq 1 ]] && names+=(hermes-digests.tgz)
  [[ "$DO_OPENCLAW" -eq 1 ]] && names+=(openclaw.tgz)
  [[ "$DO_TACTICS" -eq 1 ]] && names+=(tactics.tgz)
  [[ ${#names[@]} -eq 0 ]] && return 0
  for name in "${names[@]}"; do
    if ! tar_archive_ok "$FROM/$name"; then
      die "$name is not a valid tar archive"
    fi
  done
}

# Print only JARVISE_LIVE_TRADING. The template never emits the rest of Config.Env.
container_live_flag() {
  docker inspect --format '{{range $v := .Config.Env}}{{if eq (index (split $v "=") 0) "JARVISE_LIVE_TRADING"}}{{index (split $v "=") 1}}{{end}}{{end}}' "$1"
}

# compose start reuses a stopped or restarting container's old environment, so every
# existing writer is checked. A service with no container is skipped. A failed list
# or inspect refuses before anything stops.
refuse_if_existing_writer_live() {
  local svc ids id val
  for svc in "${WRITERS[@]}"; do
    if ! ids="$("${COMPOSE[@]}" ps -a -q "$svc")"; then
      die "could not list ${svc} containers; refusing before anything stops"
    fi
    while IFS= read -r id; do
      id="${id//$'\r'/}"
      [[ -n "$id" ]] || continue
      if ! val="$(container_live_flag "$id" 2>/dev/null)"; then
        die "could not read JARVISE_LIVE_TRADING from a ${svc} container; refusing before anything stops"
      fi
      val="$(printf '%s' "$val" | tr -d '\r' | tr '[:upper:]' '[:lower:]')"
      val="${val#"${val%%[![:space:]]*}"}"
      val="${val%"${val##*[![:space:]]}"}"
      case "$val" in
        1|true|yes|on)
          die "JARVISE_LIVE_TRADING is on in a ${svc} container; set it to false and redeploy first (an engaged kill switch flattens live spot)"
          ;;
      esac
    done <<< "$ids"
  done
}

# Bound each call so a hung `compose exec` still reaches exit 3. Unwrapped when
# `timeout` is not installed. RESTORE_REDIS_CALL_TIMEOUT_S defaults to 10.
# stdin is /dev/null: GNU timeout puts the child in a background process group, and a
# TTY read there stops on SIGTTIN. PING, SET, and GET never need stdin.
redis_cli() {
  if command -v timeout >/dev/null 2>&1; then
    timeout "${RESTORE_REDIS_CALL_TIMEOUT_S:-10}" "${COMPOSE[@]}" exec -T redis redis-cli "$@" </dev/null
  else
    "${COMPOSE[@]}" exec -T redis redis-cli "$@" </dev/null
  fi
}

# RESTORE_REDIS_PING_ATTEMPTS defaults to 30 (tests shorten the hang case).
# PONG counts only when PING itself exits 0.
wait_redis() {
  local i attempts="${RESTORE_REDIS_PING_ATTEMPTS:-30}" reply=""
  for i in $(seq 1 "$attempts"); do
    if reply="$(redis_cli PING 2>/dev/null)"; then
      [[ "$(printf '%s' "$reply" | tr -d '\r')" == "PONG" ]] && return 0
    fi
    sleep 1
  done
  return 1
}

# Engage and read back the kill switch. Any failure returns non-zero.
# Each SET must exit 0 and print OK. GET must exit 0 and print 1.
engage_kill_switch() {
  local reason="restore from $(basename "$FROM") at $(date -u +%FT%TZ); clear on Ops after review"
  local reply=""
  wait_redis || return 1
  reply="$(redis_cli SET "$KILL_KEY" 1)" || return 1
  [[ "$(printf '%s' "$reply" | tr -d '\r')" == "OK" ]] || return 1
  reply="$(redis_cli SET "$KILL_REASON_KEY" "$reason")" || return 1
  [[ "$(printf '%s' "$reply" | tr -d '\r')" == "OK" ]] || return 1
  reply="$(redis_cli GET "$KILL_KEY" 2>/dev/null)" || return 1
  [[ "$(printf '%s' "$reply" | tr -d '\r')" == "1" ]]
}

compose_volume() {
  docker volume ls -q \
    --filter "label=com.docker.compose.project=jarvise" \
    --filter "label=com.docker.compose.volume=$1" | head -n 1
}

# Absent is only the compose wording for a missing service or container.
# A daemon error can contain other text and must not count as absence.
hermes_compose_says_absent() {
  local text="$1"
  case "$text" in
    *"Cannot connect to the Docker daemon"*|*"error during connect"*|*"Is the docker daemon running"*)
      return 1
      ;;
  esac
  case "$text" in
    *"no such service"*|*"No such service"*|*"no such container"*|*"No such container"*)
      return 0
      ;;
  esac
  return 1
}

# Stop hermes-ingest, then require a not-running container or a confirmed absence.
# This script never starts the adapter. Failure aborts before any live file is replaced.
confirm_hermes_ingest_stopped() {
  local err stop_status=0 ids="" id="" running="" text=""
  err="$(mktemp)" || die "could not record the hermes-ingest stop result"
  HERMES_STOP_ERR="$err"
  log "stopping hermes-ingest before digest restore; it stays stopped"
  if ! "${COMPOSE[@]}" --profile hermes stop hermes-ingest >/dev/null 2>"$err"; then
    stop_status=1
  fi
  if [[ "$stop_status" -ne 0 ]]; then
    text="$(cat "$err" 2>/dev/null || true)"
    rm -f "$err"
    HERMES_STOP_ERR=""
    if hermes_compose_says_absent "$text"; then
      log "hermes-ingest is absent; digest restore continues and does not start it"
      HERMES_INGEST_HELD=1
      return 0
    fi
    die "hermes-ingest could not be confirmed stopped"
  fi
  if ! ids="$("${COMPOSE[@]}" --profile hermes ps -q hermes-ingest 2>>"$err")"; then
    rm -f "$err"
    HERMES_STOP_ERR=""
    die "hermes-ingest could not be confirmed stopped"
  fi
  rm -f "$err"
  HERMES_STOP_ERR=""
  while IFS= read -r id || [[ -n "$id" ]]; do
    id="${id//$'\r'/}"
    id="${id#"${id%%[![:space:]]*}"}"
    id="${id%"${id##*[![:space:]]}"}"
    [[ -n "$id" ]] || continue
    # ps -q listed a container. Accept only an inspect that says it is not running.
    if ! running="$(docker inspect --format '{{.State.Running}}' "$id" 2>/dev/null)"; then
      die "hermes-ingest could not be confirmed stopped"
    fi
    running="$(printf '%s' "$running" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
    if [[ "$running" != "false" ]]; then
      die "hermes-ingest could not be confirmed stopped"
    fi
  done <<< "$ids"
  HERMES_INGEST_HELD=1
}

log "verifying checksums in $FROM"
resolve_manifest_optionals
require_requested_archives
if ! ( cd "$FROM" && sha256sum --strict -c SHA256SUMS ); then
  # --verify with no component flags keeps sha256sum's own failure status.
  if [[ $((DO_SQLITE + DO_QDRANT + DO_REDIS + DO_HERMES + DO_OPENCLAW + DO_TACTICS)) -eq 0 ]]; then
    exit 1
  fi
  die "checksum verification failed in $FROM"
fi
require_requested_tars
if [[ -f "$FROM/jarvise.db.gz" ]]; then
  TMP="$(mktemp -d)"
  gunzip -c "$FROM/jarvise.db.gz" > "$TMP/jarvise.db"
  python3 - "$TMP/jarvise.db" <<'PY'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as c:
    ok = c.execute("PRAGMA integrity_check").fetchone()[0]
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")]
print(f"sqlite integrity={ok} user_version={ver} tables={len(tables)}")
sys.exit(0 if ok == "ok" else 1)
PY
fi
if [[ -f "$FROM/qdrant.tgz" ]]; then
  log "qdrant archive entries: $(tar tzf "$FROM/qdrant.tgz" | wc -l)"
fi
cat "$FROM/MANIFEST" 2>/dev/null || true
[[ "$VERIFY" -eq 1 && $((DO_SQLITE+DO_QDRANT+DO_REDIS+DO_HERMES+DO_OPENCLAW+DO_TACTICS)) -eq 0 ]] && { log "verify only — done"; exit 0; }

SAFETY=$((DO_SQLITE+DO_REDIS))
if [[ "$SAFETY" -gt 0 ]] && live_trading_on; then
  die "JARVISE_LIVE_TRADING is on (JARVISE_LIVE_TRADING=true or 1/yes/on) in $ROOT/.env; set it to false and redeploy first (an engaged kill switch flattens live spot)"
fi
if [[ "$DO_SQLITE" -eq 1 ]]; then
  [[ -n "${TMP:-}" ]] || { echo "no jarvise.db.gz in archive" >&2; exit 1; }
  uid="$(env_get JARVISE_UID)"; uid="${uid:-1000}"
  gid="$(env_get JARVISE_GID)"; gid="${gid:-1000}"
  [[ "$uid" =~ ^[0-9]+$ && "$gid" =~ ^[0-9]+$ ]] || die "JARVISE_UID/JARVISE_GID must be numeric"
fi
if [[ "$DO_REDIS" -eq 1 ]]; then
  RV="$(compose_volume jarvise_redis)"
  [[ -n "$RV" ]] || { echo "redis compose volume not found; run compose up once first" >&2; exit 1; }
fi
if [[ "$DO_QDRANT" -eq 1 ]]; then
  QV="$(compose_volume jarvise_qdrant)"
  [[ -n "$QV" ]] || { echo "qdrant compose volume not found; run compose up once first" >&2; exit 1; }
fi
if [[ "$SAFETY" -gt 0 ]]; then
  refuse_if_existing_writer_live
fi

if [[ "$SAFETY" -gt 0 ]]; then
  log "stopping writers (${WRITERS[*]}) until the kill switch is engaged"
  WRITERS_STOPPED=1  # set first: a stop that fails halfway may still have stopped some
  "${COMPOSE[@]}" stop "${WRITERS[@]}" >/dev/null
fi
if [[ "$DO_HERMES" -eq 1 ]]; then
  # Before any live file is replaced. Never starts hermes-ingest.
  confirm_hermes_ingest_stopped
fi

if [[ "$DO_SQLITE" -eq 1 ]]; then
  log "restoring sqlite (owner $uid:$gid)"
  DB="$ROOT/data/analytics/jarvise.db"
  if [[ -f "$DB" ]]; then
    stamp="$(date -u +%s)"
    cp -a "$DB" "$DB.pre-restore.$stamp"
    [[ -f "$DB-wal" ]] && cp -a "$DB-wal" "$DB-wal.pre-restore.$stamp"
    [[ -f "$DB-shm" ]] && cp -a "$DB-shm" "$DB-shm.pre-restore.$stamp"
  fi
  rm -f "$DB-wal" "$DB-shm"
  # The containers run as JARVISE_UID and need write access for WAL and -shm.
  install -o "$uid" -g "$gid" -m 0644 "$TMP/jarvise.db" "$DB"
fi

if [[ "$DO_REDIS" -eq 1 ]]; then
  log "restoring redis volume ($RV)"
  "${COMPOSE[@]}" stop redis >/dev/null
  docker run --rm -v "$RV":/data -v "$FROM":/backup:ro alpine \
    sh -c 'rm -rf /data/* && tar xzf /backup/redis.tgz -C /data'
  "${COMPOSE[@]}" start redis >/dev/null
fi

if [[ "$DO_QDRANT" -eq 1 ]]; then
  log "restoring qdrant volume ($QV)"
  "${COMPOSE[@]}" stop qdrant >/dev/null
  docker run --rm -v "$QV":/qdrant/storage -v "$FROM":/backup:ro alpine \
    sh -c 'rm -rf /qdrant/storage/* && tar xzf /backup/qdrant.tgz -C /qdrant/storage'
  "${COMPOSE[@]}" start qdrant >/dev/null
fi

if [[ "$DO_HERMES" -eq 1 ]]; then
  log "restoring hermes digests and adapter state (no gateway secrets)"
  tar xzf "$FROM/hermes-digests.tgz" -C "$ROOT"
fi

if [[ "$DO_OPENCLAW" -eq 1 ]]; then
  log "restoring legacy openclaw files only; not starting a container"
  tar xzf "$FROM/openclaw.tgz" -C "$ROOT"
fi

if [[ "$DO_TACTICS" -eq 1 ]]; then
  log "restoring tactic exports (files only); not starting a container"
  tar xzf "$FROM/tactics.tgz" -C "$ROOT"
fi

if [[ "$SAFETY" -gt 0 ]]; then
  log "engaging the kill switch before any writer starts"
  if ! engage_kill_switch; then
    echo "restore stopped: the kill switch could not be engaged; ${WRITERS[*]} stay stopped." >&2
    echo "Fix Redis, set $KILL_KEY=1, then start them: ${COMPOSE[*]} start ${WRITERS[*]}" >&2
    exit 3
  fi
  log "kill switch engaged; starting writers (${WRITERS[*]})"
  WRITERS_STOPPED=0
  "${COMPOSE[@]}" start "${WRITERS[@]}" >/dev/null
fi

log "restore complete — run: ${COMPOSE[*]} ps && curl -fsS http://\$TAILSCALE_IP:8080/healthz"
if [[ "$SAFETY" -gt 0 ]]; then
  log "the kill switch is ENGAGED; reconcile, review, then clear it on Ops (:8080/ops)"
else
  log "then open Ops (:8080/ops): confirm kill-switch state before any paper/live action"
fi
