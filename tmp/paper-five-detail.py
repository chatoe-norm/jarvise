#!/usr/bin/env python3
import sqlite3
from collections import defaultdict

conn = sqlite3.connect("file:/opt/jarvise/data/analytics/jarvise.db?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
orders = [
    dict(r)
    for r in conn.execute(
        "SELECT order_id, ts, symbol, side, qty, price, fee_usd, reason, decision_source, approval_id "
        "FROM paper_orders ORDER BY ts ASC, rowid ASC"
    )
]
approvals = {
    r["id"]: dict(r)
    for r in conn.execute("SELECT id, status, resolve_reason, action, symbol FROM approval_queue")
}
stacks = defaultdict(list)
print("closed trades")
for o in orders:
    reason = o["reason"] or ""
    sym = (o["symbol"] or "").upper()
    if reason.startswith("open_"):
        stacks[sym].append(o)
        continue
    if reason.startswith("close_") or reason == "stop_hit":
        op = stacks[sym].pop(0)
        side = "long" if "long" in (op["reason"] or "") else "short"
        qty = float(op["qty"])
        entry = float(op["price"])
        exit_px = float(o["price"])
        gross = (exit_px - entry) * qty if side == "long" else (entry - exit_px) * qty
        pnl = gross - float(op["fee_usd"] or 0) - float(o["fee_usd"] or 0)
        ap = approvals.get(o["approval_id"]) or {}
        print(
            f"{sym} {side} pnl={pnl:.2f} exit={reason} open_src={op['decision_source']} "
            f"close_src={o['decision_source']} close_resolve={ap.get('resolve_reason')}"
        )
print(
    "same_side_hold",
    conn.execute(
        "SELECT COUNT(*) FROM approval_queue WHERE resolve_reason='auto:rule:same_side_hold'"
    ).fetchone()[0],
)
print(
    "timeout_flat",
    conn.execute("SELECT COUNT(*) FROM approval_queue WHERE resolve_reason='timeout_flat'").fetchone()[0],
)
conn.close()
