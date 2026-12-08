#!/bin/bash
# Restore a Jarvise backup directory produced by backup.sh.
#
# Usage:
#   infra/backup/restore.sh --from /opt/jarvise/backups/2026-10-03 --verify          # checksums + sqlite integrity only
#   infra/backup/restore.sh --from /opt/jarvise/backups/2026-10-03 --sqlite           # restore jarvise.db (stack stopped)
#   infra/backup/restore.sh --from DIR --sqlite --qdrant --redis --openclaw           # full restore
#
# Restores stop the affected services, replace data, and start them again. Nothing is
# deleted until the archive verifies.
#
# A SQLite or Redis restore stops the writers (jobs, web, n8n) first, restores the data,
# engages the kill switch in Redis and checks it, and only then starts the writers again.
# The switch stays engaged until the owner clears it on Ops after a written review. If it
# cannot be engaged, the writers stay stopped. The restore refuses to run while .env has
# JARVISE_LIVE_TRADING=true: with live on, an engaged switch makes risk_monitor flatten
# live spot positions.
set -euo pipefail

ROOT="${JARVISE_ROOT:-/opt/jarvise}"
COMPOSE=(docker compose -f "$ROOT/docker-compose.yml" -f "$ROOT/docker-compose.prod.yml")
KILL_KEY="jarvise:kill_switch"
KILL_REASON_KEY="jarvise:kill_switch:reason"
WRITERS=(jobs web n8n)
FROM=""; VERIFY=0; DO_SQLITE=0; DO_QDRANT=0; DO_REDIS=0; DO_OPENCLAW=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --from) FROM="$2"; shift 2 ;;
    --verify) VERIFY=1; shift ;;
    --sqlite) DO_SQLITE=1; shift ;;
    --qdrant) DO_QDRANT=1; shift ;;
    --redis) DO_REDIS=1; shift ;;
    --openclaw) DO_OPENCLAW=1; shift ;;
    --all) DO_SQLITE=1; DO_QDRANT=1; DO_REDIS=1; DO_OPENCLAW=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
[[ -d "$FROM" ]] || { echo "--from DIR required and must exist" >&2; exit 2; }
log() { printf '[restore %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
die() { echo "restore refused: $*" >&2; exit 2; }
# env_get KEY: the last KEY=value in $ROOT/.env, with CR, spaces, quotes and "export " removed.
env_get() {
  [[ -f "$ROOT/.env" ]] || return 0
  awk -v k="$1" '
    { sub(/\r$/, ""); sub(/^[ \t]*(export[ \t]+)?/, "") }
    index($0, k "=") == 1 { v = substr($0, length(k) + 2) }
    END {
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

redis_cli() { "${COMPOSE[@]}" exec -T redis redis-cli "$@"; }

wait_redis() {
  local i
  for i in $(seq 1 30); do
    [[ "$(redis_cli PING 2>/dev/null | tr -d '\r')" == "PONG" ]] && return 0
    sleep 1
  done
  return 1
}

# Engage and read back the kill switch. Any failure returns non-zero.
engage_kill_switch() {
  local reason="restore from $(basename "$FROM") at $(date -u +%FT%TZ); clear on Ops after review"
  wait_redis || return 1
  redis_cli SET "$KILL_KEY" 1 >/dev/null || return 1
  redis_cli SET "$KILL_REASON_KEY" "$reason" >/dev/null || return 1
  [[ "$(redis_cli GET "$KILL_KEY" 2>/dev/null | tr -d '\r')" == "1" ]]
}

compose_volume() {
  docker volume ls -q \
    --filter "label=com.docker.compose.project=jarvise" \
    --filter "label=com.docker.compose.volume=$1" | head -n 1
}

log "verifying checksums in $FROM"
( cd "$FROM" && sha256sum -c SHA256SUMS )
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
[[ "$VERIFY" -eq 1 && $((DO_SQLITE+DO_QDRANT+DO_REDIS+DO_OPENCLAW)) -eq 0 ]] && { log "verify only — done"; exit 0; }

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

if [[ "$SAFETY" -gt 0 ]]; then
  log "stopping writers (${WRITERS[*]}) until the kill switch is engaged"
  "${COMPOSE[@]}" stop "${WRITERS[@]}" >/dev/null
fi

if [[ "$DO_SQLITE" -eq 1 ]]; then
  log "restoring sqlite (owner $uid:$gid)"
  DB="$ROOT/data/analytics/jarvise.db"
  [[ -f "$DB" ]] && cp -a "$DB" "$DB.pre-restore.$(date -u +%s)"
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

if [[ "$SAFETY" -gt 0 ]]; then
  log "engaging the kill switch before any writer starts"
  if ! engage_kill_switch; then
    echo "restore stopped: the kill switch could not be engaged; ${WRITERS[*]} stay stopped." >&2
    echo "Fix Redis, set $KILL_KEY=1, then start them: ${COMPOSE[*]} start ${WRITERS[*]}" >&2
    exit 3
  fi
  log "kill switch engaged; starting writers (${WRITERS[*]})"
  "${COMPOSE[@]}" start "${WRITERS[@]}" >/dev/null
fi

if [[ "$DO_QDRANT" -eq 1 ]]; then
  QV="$(compose_volume jarvise_qdrant)"
  [[ -n "$QV" ]] || { echo "qdrant compose volume not found; run compose up once first" >&2; exit 1; }
  log "restoring qdrant volume ($QV)"
  "${COMPOSE[@]}" stop qdrant >/dev/null
  docker run --rm -v "$QV":/qdrant/storage -v "$FROM":/backup:ro alpine \
    sh -c 'rm -rf /qdrant/storage/* && tar xzf /backup/qdrant.tgz -C /qdrant/storage'
  "${COMPOSE[@]}" start qdrant >/dev/null
fi

if [[ "$DO_OPENCLAW" -eq 1 && -f "$FROM/openclaw.tgz" ]]; then
  log "restoring openclaw notes"
  "${COMPOSE[@]}" stop openclaw >/dev/null
  tar xzf "$FROM/openclaw.tgz" -C "$ROOT"
  "${COMPOSE[@]}" start openclaw >/dev/null
fi

log "restore complete — run: ${COMPOSE[*]} ps && curl -fsS http://\$TAILSCALE_IP:8080/healthz"
if [[ "$SAFETY" -gt 0 ]]; then
  log "the kill switch is ENGAGED; reconcile, review, then clear it on Ops (:8080/ops)"
else
  log "then open Ops (:8080/ops): confirm kill-switch state before any paper/live action"
fi
