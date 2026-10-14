"""Read-only paper turnover summary. Prints counts only."""

import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

DB = Path("/opt/jarvise/data/analytics/jarvise.db")
now = int(time.time() * 1000)
DAY = 86_400_000


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M")


con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
con.row_factory = sqlite3.Row

positions = list(con.execute("SELECT symbol, side, qty, entry_ts FROM paper_positions"))
print("open_positions", len(positions))
for row in positions:
    age_h = (now - int(row["entry_ts"])) / 3_600_000
    print(f"  {row['symbol']} {row['side']} age_h={age_h:.1f} since={iso(int(row['entry_ts']))}")

orders = list(con.execute("SELECT ts, symbol, side, reason, decision_source FROM paper_orders ORDER BY ts"))
print("fills_all", len(orders))


def kind(reason: str) -> str:
    reason = reason or ""
    if reason == "stop_hit" or reason.startswith("stop"):
        return "stop"
    if reason.startswith("close"):
        return "close"
    if reason.startswith("open"):
        return "open"
    return "other"


for label, window in (("24h", DAY), ("7d", 7 * DAY), ("30d", 30 * DAY)):
    rows = [r for r in orders if int(r["ts"]) >= now - window]
    c = Counter(kind(r["reason"]) for r in rows)
    src = Counter((r["decision_source"] or "none") for r in rows)
    print(f"window_{label}", "n", len(rows), "kinds", dict(c), "sources", dict(src))
    by_sym = Counter(r["symbol"] for r in rows)
    print(f"  symbols {dict(by_sym)}")

# Round-trip duration for the last 30 days: pair open then next close/stop per symbol.
recent = [r for r in orders if int(r["ts"]) >= now - 30 * DAY]
open_ts: dict[str, int] = {}
trips = []
for row in recent:
    symbol = row["symbol"]
    k = kind(row["reason"])
    if k == "open":
        open_ts[symbol] = int(row["ts"])
    elif k in {"close", "stop"} and symbol in open_ts:
        hours = (int(row["ts"]) - open_ts.pop(symbol)) / 3_600_000
        trips.append((symbol, k, hours))
if trips:
    hours = [t[2] for t in trips]
    print(
        "round_trips_30d",
        len(trips),
        "median_hold_h",
        round(sorted(hours)[len(hours) // 2], 1),
        "min_hold_h",
        round(min(hours), 1),
        "under_8h",
        sum(1 for h in hours if h < 8),
        "under_24h",
        sum(1 for h in hours if h < 24),
    )
    print("last_trips")
    for symbol, k, h in trips[-8:]:
        print(f"  {symbol} {k} hold_h={h:.1f}")
else:
    print("round_trips_30d", 0)

queue = list(
    con.execute(
        """
        SELECT status, resolve_reason, symbol
        FROM approval_queue
        WHERE created_at_ms >= ?
        """,
        (now - 7 * DAY,),
    )
)
print("queue_7d", len(queue), dict(Counter(r["status"] for r in queue)))
reasons = Counter((r["resolve_reason"] or r["status"]) for r in queue)
print("queue_reasons", dict(reasons.most_common(12)))
