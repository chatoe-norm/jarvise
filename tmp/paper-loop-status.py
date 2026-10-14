#!/usr/bin/env python3
"""Read-only: is the paper loop still producing decisions?"""

import sqlite3
from datetime import UTC, datetime

conn = sqlite3.connect("file:/opt/jarvise/data/analytics/jarvise.db?mode=ro", uri=True)
conn.row_factory = sqlite3.Row


def iso(ms):
    if ms is None:
        return None
    return datetime.fromtimestamp(int(ms) / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC")


print("orders", conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0])
last = conn.execute(
    "SELECT ts, symbol, reason, decision_source FROM paper_orders ORDER BY ts DESC LIMIT 5"
).fetchall()
print("latest orders")
for r in last:
    d = dict(r)
    d["ts"] = iso(d["ts"])
    print(" ", d)

print("open")
for r in conn.execute("SELECT symbol, side, entry_price, stop_price, entry_ts FROM paper_positions"):
    d = dict(r)
    d["entry_ts"] = iso(d["entry_ts"])
    print(" ", d)

print("latest approvals")
for r in conn.execute(
    """
    SELECT created_at_ms, status, symbol, action, resolve_reason
    FROM approval_queue ORDER BY created_at_ms DESC LIMIT 8
    """
):
    d = dict(r)
    d["created_at_ms"] = iso(d["created_at_ms"])
    print(" ", d)

print("auto runs")
try:
    cols = [c[1] for c in conn.execute("PRAGMA table_info(paper_auto_runs)")]
    print(" cols", cols)
    for r in conn.execute("SELECT * FROM paper_auto_runs ORDER BY at_ms DESC LIMIT 5"):
        d = dict(r)
        if "at_ms" in d:
            d["at_ms"] = iso(d["at_ms"])
        print(" ", d)
except sqlite3.OperationalError as exc:
    print(" ", exc)

print("latest 4h candles")
for r in conn.execute(
    """
    SELECT symbol, datetime(MAX(timestamp)/1000, 'unixepoch') mx, COUNT(*) n
    FROM market_technicals WHERE timeframe='4h' AND symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT')
    GROUP BY symbol
    """
):
    print(" ", dict(r))
conn.close()
