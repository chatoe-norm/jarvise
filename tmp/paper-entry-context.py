#!/usr/bin/env python3
"""Read-only: were the 11 losing entries extended past EMA20?"""

import sqlite3
from collections import defaultdict

conn = sqlite3.connect("file:/opt/jarvise/data/analytics/jarvise.db?mode=ro", uri=True)
conn.row_factory = sqlite3.Row

orders = [
    dict(r)
    for r in conn.execute(
        """
    SELECT order_id, ts, symbol, timeframe, qty, price, fee_usd, reason,
           decision_source, analysis_id
    FROM paper_orders
    ORDER BY ts ASC, rowid ASC
    """
    )
]


def candle_asof(symbol, tf, ts):
    row = conn.execute(
        """
        SELECT timestamp, open, high, low, close, atr_14, ema_20, ema_200, rsi_14
        FROM market_technicals
        WHERE symbol=? AND timeframe=? AND timestamp<=?
        ORDER BY timestamp DESC
        LIMIT 1
        """,
        (symbol, tf, ts),
    ).fetchone()
    return dict(row) if row else None


def analysis(analysis_id):
    if not analysis_id:
        return None
    row = conn.execute(
        """
        SELECT timestamp, timeframe, regime_state, confidence_score, action,
               invalidation_price, size_pct_equity, thesis
        FROM analysis_output WHERE analysis_id=?
        """,
        (analysis_id,),
    ).fetchone()
    return dict(row) if row else None


stacks = defaultdict(list)
print("entry context (4h candle at or before the fill)")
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
    bar = candle_asof(sym, tf, int(op["ts"]))
    ana = analysis(op["analysis_id"])
    entry = float(op["price"])
    qty = float(op["qty"])
    exit_px = float(o["price"])
    gross = (exit_px - entry) * qty if side == "long" else (entry - exit_px) * qty
    pnl = gross - float(op["fee_usd"] or 0) - float(o["fee_usd"] or 0)
    ext = None
    stop_atr = None
    if bar and bar["atr_14"] and bar["ema_20"] and float(bar["atr_14"]) > 0:
        atr = float(bar["atr_14"])
        ema = float(bar["ema_20"])
        ext = (entry - ema) / atr if side == "long" else (ema - entry) / atr
        if ana and ana["invalidation_price"] is not None:
            stop_atr = abs(entry - float(ana["invalidation_price"])) / atr
    regime = ana["regime_state"] if ana else None
    conf = ana["confidence_score"] if ana else None
    action = ana["action"] if ana else None
    print(
        f"{sym} {side} pnl={pnl:.2f} tf={tf} ext_atr={None if ext is None else round(ext, 2)} "
        f"stop_atr={None if stop_atr is None else round(stop_atr, 2)} "
        f"regime={regime} conf={None if conf is None else round(conf, 2)} action={action} "
        f"exit={o['reason']} src={op['decision_source']}"
    )

print("--- open positions ---")
for row in conn.execute(
    "SELECT symbol, side, qty, entry_price, entry_ts, stop_price, stop_source FROM paper_positions"
):
    pos = dict(row)
    bar = candle_asof(pos["symbol"], "4h", 9_999_999_999_999)
    last = bar["close"] if bar else None
    print(pos, "last_4h_close", last)
conn.close()
