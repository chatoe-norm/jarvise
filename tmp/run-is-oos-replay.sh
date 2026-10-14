#!/usr/bin/env bash
set -euo pipefail
echo "==== help ===="
docker exec jarvise-jobs-1 jarvise analyze --help | grep -n oos-since
SRC=/opt/jarvise/data/analytics/jarvise.db
DST=/opt/jarvise/data/analytics/replay-is-oos.db
rm -f "$DST" "$DST-wal" "$DST-shm"
python3 - <<'PY'
import sqlite3
src = sqlite3.connect("/opt/jarvise/data/analytics/jarvise.db")
dst = sqlite3.connect("/opt/jarvise/data/analytics/replay-is-oos.db")
src.backup(dst)
dst.close()
src.close()
print("backup ok")
PY
chown 1000:1000 "$DST"
ls -l "$DST"
echo "==== replay ===="
docker exec jarvise-jobs-1 jarvise analyze \
  --replay \
  --since 2024-01-01 \
  --oos-since 2025-07-01 \
  --until 2026-10-14 \
  --universe paper_core \
  --timeframe 4h \
  --db /app/data/analytics/replay-is-oos.db \
  --apply-paper \
  --paper-policy rules \
  --json > /tmp/replay-is-oos.json
python3 - <<'PY'
import json
report = json.load(open("/tmp/replay-is-oos.json"))
keep = {
    "ok": report.get("ok"),
    "since_ms": report.get("since_ms"),
    "oos_since_ms": report.get("oos_since_ms"),
    "until_ms": report.get("until_ms"),
    "note": report.get("note"),
    "duration_s": report.get("duration_s"),
}
for name in ("in_sample", "out_of_sample"):
    window = report[name]
    metrics = window.get("metrics") or {}
    keep[name] = {
        "ok": window.get("ok"),
        "bars": window.get("bars"),
        "fills": window.get("fills"),
        "action_counts": window.get("action_counts"),
        "policy_counts": window.get("policy_counts"),
        "errors": window.get("errors"),
        "closed_trades": metrics.get("closed_trades"),
        "expected_value_ev": metrics.get("expected_value_ev"),
        "win_rate": metrics.get("win_rate"),
        "by_symbol": window.get("by_symbol"),
    }
print(json.dumps(keep, indent=2))
PY
rm -f "$DST" "$DST-wal" "$DST-shm"
echo "==== copy removed ===="
ls /opt/jarvise/data/analytics/jarvise.db
