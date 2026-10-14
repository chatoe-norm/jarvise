#!/usr/bin/env python3
"""Read-only candle context at the 11 losing entries. Not a signal."""

import sqlite3
from collections import defaultdict

conn = sqlite3.connect("file:/opt/jarvise/data/analytics/jarvise.db?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
orders = [
    dict(r)
    for r in conn.execute(
        "SELECT ts, symbol, timeframe, qty, price, fee_usd, reason, decision_source "
        "FROM paper_orders ORDER BY ts ASC, rowid ASC"
    )
]


def pair(symbol, tf, ts):
    rows = conn.execute(
        """
        SELECT timestamp, open, high, low, close
        FROM market_technicals
        WHERE symbol=? AND timeframe=? AND timestamp<=?
        ORDER BY timestamp DESC
        LIMIT 2
        """,
        (symbol, tf, ts),
    ).fetchall()
    return [dict(r) for r in rows]


def shape(bar, prev):
    o, h, l, c = (float(bar[k]) for k in ("open", "high", "low", "close"))
    body = abs(c - o)
    span = max(h - l, 1e-12)
    upper = h - max(o, c)
    lower = min(o, c) - l
    tags = []
    if lower >= 2 * max(body, span * 0.05) and c >= l + 0.66 * span:
        tags.append("hammer")
    if upper >= 2 * max(body, span * 0.05) and c <= l + 0.33 * span:
        tags.append("shooting_star")
    if prev is not None:
        po, pc = float(prev["open"]), float(prev["close"])
        if c > o and pc < po and o <= pc and c >= po and body > abs(pc - po):
            tags.append("bullish_engulfing")
        if c < o and pc > po and o >= pc and c <= po and body > abs(pc - po):
            tags.append("bearish_engulfing")
    if not tags:
        tags.append("bull_body" if c >= o else "bear_body")
    return tags


stacks = defaultdict(list)
against = 0
print("entry candle vs trade side")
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
    bars = pair(sym, tf, int(op["ts"]))
    if not bars:
        print(sym, side, "no candle")
        continue
    cur, prev = bars[0], bars[1] if len(bars) > 1 else None
    tags = shape(cur, prev)
    opposes = (side == "long" and ("shooting_star" in tags or "bearish_engulfing" in tags)) or (
        side == "short" and ("hammer" in tags or "bullish_engulfing" in tags)
    )
    supports = (side == "long" and ("hammer" in tags or "bullish_engulfing" in tags)) or (
        side == "short" and ("shooting_star" in tags or "bearish_engulfing" in tags)
    )
    if opposes:
        against += 1
    entry = float(op["price"])
    exit_px = float(o["price"])
    qty = float(op["qty"])
    gross = (exit_px - entry) * qty if side == "long" else (entry - exit_px) * qty
    pnl = gross - float(op["fee_usd"] or 0) - float(o["fee_usd"] or 0)
    print(
        f"{sym} {side} pnl={pnl:.2f} tags={','.join(tags)} "
        f"{'OPPOSES' if opposes else 'SUPPORTS' if supports else 'plain'} src={op['decision_source']}"
    )
print("opposing_reversal_bars", against)
conn.close()
