#!/usr/bin/env bash
set -euo pipefail
DB=/opt/jarvise/data/analytics/jarvise.db
python3 - <<'PY'
import sqlite3
conn = sqlite3.connect("/opt/jarvise/data/analytics/jarvise.db")
conn.row_factory = sqlite3.Row
print("candles")
for row in conn.execute(
    """
    SELECT symbol, timeframe, COUNT(*) n,
           datetime(MIN(timestamp)/1000, 'unixepoch') mn,
           datetime(MAX(timestamp)/1000, 'unixepoch') mx
    FROM market_technicals
    WHERE timeframe IN ('4h','1d','1h')
      AND symbol IN ('BTCUSDT','ETHUSDT')
    GROUP BY symbol, timeframe
    ORDER BY timeframe, symbol
    """
):
    print(dict(row))
print("paper")
try:
    row = conn.execute(
        "SELECT COUNT(*) n FROM paper_orders"
    ).fetchone()
    print("orders", row[0])
except Exception as exc:
    print("orders err", exc)
conn.close()
PY
echo "==== jobs image ===="
docker ps --format '{{.Names}}' | grep -E 'job|worker' || true
