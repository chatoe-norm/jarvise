#!/bin/bash
set -euo pipefail
cd /opt/jarvise
DB=/opt/jarvise/data/analytics/jarvise.db
SINCE=2026-04-05
COPY=/opt/jarvise/data/analytics/jarvise-bt-6m.db

echo "=== baseline 4h coverage ==="
docker compose exec -T jobs python - <<'PY'
import os, sqlite3
from datetime import datetime, timezone
p = os.environ.get("JARVISE_DB", "/app/data/analytics/jarvise.db")
c = sqlite3.connect(p)
print("db", p)
for row in c.execute(
    "SELECT symbol, timeframe, COUNT(*), MIN(timestamp), MAX(timestamp) "
    "FROM market_technicals WHERE timeframe='4h' GROUP BY 1,2 ORDER BY 1"
):
    mn = datetime.fromtimestamp(row[3] / 1000, tz=timezone.utc).isoformat() if row[3] else None
    mx = datetime.fromtimestamp(row[4] / 1000, tz=timezone.utc).isoformat() if row[4] else None
    print(row[0], row[1], "n=", row[2], "min=", mn, "max=", mx)
PY

echo "=== ingest paper_core 4h since ${SINCE} (Binance klines, skip deriv/book/macro) ==="
docker compose exec -T jobs jarvise ingest \
  --universe paper_core \
  --timeframe 4h \
  --since "${SINCE}" \
  --skip-derivatives \
  --skip-book \
  --skip-macro \
  --json

echo "=== post-ingest 4h coverage ==="
docker compose exec -T jobs python - <<'PY'
import os, sqlite3
from datetime import datetime, timezone
p = os.environ.get("JARVISE_DB", "/app/data/analytics/jarvise.db")
c = sqlite3.connect(p)
for row in c.execute(
    "SELECT symbol, timeframe, COUNT(*), MIN(timestamp), MAX(timestamp) "
    "FROM market_technicals WHERE timeframe='4h' GROUP BY 1,2 ORDER BY 1"
):
    mn = datetime.fromtimestamp(row[3] / 1000, tz=timezone.utc).isoformat() if row[3] else None
    mx = datetime.fromtimestamp(row[4] / 1000, tz=timezone.utc).isoformat() if row[4] else None
    print(row[0], row[1], "n=", row[2], "min=", mn, "max=", mx)
PY

echo "=== sqlite backup to isolated copy (does not touch live ledger after copy) ==="
rm -f "${COPY}"
docker compose exec -T jobs python - <<'PY'
import os, sqlite3
src = os.environ.get("JARVISE_DB", "/app/data/analytics/jarvise.db")
dst = "/app/data/analytics/jarvise-bt-6m.db"
if os.path.exists(dst):
    os.remove(dst)
src_conn = sqlite3.connect(src)
dst_conn = sqlite3.connect(dst)
src_conn.backup(dst_conn)
dst_conn.close()
src_conn.close()
print("copied", src, "->", dst)
PY

echo "=== replay apply-paper on isolated copy ==="
docker compose exec -T jobs jarvise analyze \
  --replay \
  --since "${SINCE}" \
  --universe paper_core \
  --timeframe 4h \
  --db /app/data/analytics/jarvise-bt-6m.db \
  --apply-paper \
  --json

echo "=== isolated copy paper + analysis regime mix (live ledger untouched) ==="
docker compose exec -T jobs python - <<'PY'
import os, sqlite3, json
p = "/app/data/analytics/jarvise-bt-6m.db"
c = sqlite3.connect(p)
c.row_factory = sqlite3.Row
print("copy_db", p)
print("paper_accounts", [dict(r) for r in c.execute("SELECT * FROM paper_accounts")])
print("positions", [dict(r) for r in c.execute("SELECT symbol, side, qty FROM paper_positions")])
print("orders_n", c.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0])
reg = c.execute(
    "SELECT regime_state, action, COUNT(*) n FROM analysis_output "
    "WHERE timeframe='4h' GROUP BY 1,2 ORDER BY n DESC"
).fetchall()
print("regime_action", [dict(r) for r in reg])
PY
