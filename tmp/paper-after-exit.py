#!/usr/bin/env python3
"""Read-only path after each closed paper loss. No ledger writes."""

import sqlite3
from collections import defaultdict

conn = sqlite3.connect("file:/opt/jarvise/data/analytics/jarvise.db?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
orders = [
    dict(r)
    for r in conn.execute(
        """
    SELECT ts, symbol, timeframe, qty, price, fee_usd, reason, decision_source
    FROM paper_orders ORDER BY ts ASC, rowid ASC
    """
    )
]


def bars_after(symbol, tf, ts, n=6):
    rows = conn.execute(
        """
        SELECT timestamp, high, low, close, atr_14
        FROM market_technicals
        WHERE symbol=? AND timeframe=? AND timestamp>?
        ORDER BY timestamp ASC
        LIMIT ?
        """,
        (symbol, tf, ts, n),
    ).fetchall()
    return [dict(r) for r in rows]


stacks = defaultdict(list)
print("after exit, next 6 closed 4h bars")
flat_fav = []
stop_cont = []
for o in orders:
    reason = o["reason"] or ""
    sym = (o["symbol"] or "").upper()
    if reason.startswith("open_"):
        stacks[sym].append(o)
        continue
    if not (reason.startswith("close_") or reason == "stop_hit"):
        continue
    op = stacks[sym].pop(0)
    side = "long" if "long" in (op["reason"] or "") else "short"
    tf = op["timeframe"] or "4h"
    entry = float(op["price"])
    exit_px = float(o["price"])
    qty = float(op["qty"])
    gross = (exit_px - entry) * qty if side == "long" else (entry - exit_px) * qty
    pnl = gross - float(op["fee_usd"] or 0) - float(o["fee_usd"] or 0)
    future = bars_after(sym, tf, int(o["ts"]), 6)
    if not future:
        print(sym, side, "no bars after exit", reason, round(pnl, 2))
        continue
    atr = float(future[0]["atr_14"] or 0)
    if side == "long":
        mfe = max(float(b["high"]) for b in future) - exit_px
        mae = exit_px - min(float(b["low"]) for b in future)
    else:
        mfe = exit_px - min(float(b["low"]) for b in future)
        mae = max(float(b["high"]) for b in future) - exit_px
    mfe_atr = mfe / atr if atr else None
    mae_atr = mae / atr if atr else None
    hold_h = (int(o["ts"]) - int(op["ts"])) / 3_600_000
    kind = "stop" if reason == "stop_hit" else "flat"
    print(
        f"{sym} {side} {kind} pnl={pnl:.2f} hold_h={hold_h:.1f} "
        f"mfe_atr={None if mfe_atr is None else round(mfe_atr, 2)} "
        f"mae_atr={None if mae_atr is None else round(mae_atr, 2)} "
        f"bars={len(future)} src={op['decision_source']}"
    )
    if kind == "flat" and mfe_atr is not None:
        flat_fav.append(mfe_atr)
    if kind == "stop" and mae_atr is not None:
        stop_cont.append(mae_atr)


def avg(xs):
    return round(sum(xs) / len(xs), 2) if xs else None


print(
    "flat_exits",
    len(flat_fav),
    "mean_mfe_atr",
    avg(flat_fav),
    "n_mfe_gt_1",
    sum(1 for x in flat_fav if x > 1),
)
print(
    "stops", len(stop_cont), "mean_mae_atr", avg(stop_cont), "n_mae_gt_1", sum(1 for x in stop_cont if x > 1)
)
conn.close()
