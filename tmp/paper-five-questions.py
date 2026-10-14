#!/usr/bin/env python3
"""Read-only five-question review of the live paper ledger."""

import sqlite3
from collections import defaultdict

conn = sqlite3.connect("file:/opt/jarvise/data/analytics/jarvise.db?mode=ro", uri=True)
conn.row_factory = sqlite3.Row

orders = [
    dict(r)
    for r in conn.execute(
        "SELECT order_id, ts, symbol, side, qty, price, fee_usd, reason, decision_source "
        "FROM paper_orders ORDER BY ts ASC, rowid ASC"
    )
]
print("orders", len(orders))
reasons = defaultdict(int)
for o in orders:
    reasons[o["reason"]] += 1
print("order_reasons", dict(reasons))

sources = defaultdict(int)
for o in orders:
    sources[o["decision_source"]] += 1
print("order_sources", dict(sources))

approvals = [
    dict(r) for r in conn.execute("SELECT status, resolve_reason, action, symbol FROM approval_queue")
]
print("approvals", len(approvals))
ar = defaultdict(int)
for a in approvals:
    ar[(a["status"], a["resolve_reason"])] += 1
print("approval_status_reason")
for k, n in sorted(ar.items(), key=lambda kv: -kv[1]):
    print(f"  {n:4d}  {k}")

stacks = defaultdict(list)
trades = []
for o in orders:
    reason = o["reason"] or ""
    sym = (o["symbol"] or "").upper()
    if reason.startswith("open_"):
        stacks[sym].append(o)
        continue
    if reason.startswith("close_") or reason == "stop_hit":
        stack = stacks[sym]
        if not stack:
            continue
        op = stack.pop(0)
        side = "long" if "long" in (op["reason"] or "") else "short"
        qty = float(op["qty"])
        entry = float(op["price"])
        exit_px = float(o["price"])
        gross = (exit_px - entry) * qty if side == "long" else (entry - exit_px) * qty
        fees = float(op["fee_usd"] or 0) + float(o["fee_usd"] or 0)
        pnl = gross - fees
        trades.append(
            {
                "symbol": sym,
                "side": side,
                "pnl": pnl,
                "notional": abs(entry * qty),
                "exit": reason,
                "source": op["decision_source"] or "unknown",
                "open_ts": op["ts"],
                "close_ts": o["ts"],
            }
        )

print("closed", len(trades), "open_legs", sum(len(v) for v in stacks.values()))
losers = [t for t in trades if t["pnl"] < 0]
winners = [t for t in trades if t["pnl"] > 0]
print("wins", len(winners), "losses", len(losers))

exit_counts = defaultdict(lambda: {"n": 0, "pnl": 0.0})
for t in losers:
    bucket = t["exit"]
    exit_counts[bucket]["n"] += 1
    exit_counts[bucket]["pnl"] += t["pnl"]
print("loser_exits")
for k, v in sorted(exit_counts.items(), key=lambda kv: -kv[1]["n"]):
    print(f"  {v['n']:4d}  pnl={v['pnl']:.2f}  {k}")

by_sym = defaultdict(lambda: {"n": 0, "pnl": 0.0})
for t in trades:
    by_sym[t["symbol"]]["n"] += 1
    by_sym[t["symbol"]]["pnl"] += t["pnl"]
print("by_symbol")
for k, v in sorted(by_sym.items()):
    print(f"  {k} n={v['n']} pnl={v['pnl']:.2f}")

if trades:
    best = max(trades, key=lambda t: t["pnl"])
    worst = min(trades, key=lambda t: t["pnl"])
    print(
        "best",
        {
            k: round(best[k], 4) if isinstance(best[k], float) else best[k]
            for k in ("symbol", "side", "pnl", "notional", "exit", "source")
        },
    )
    print(
        "worst",
        {
            k: round(worst[k], 4) if isinstance(worst[k], float) else worst[k]
            for k in ("symbol", "side", "pnl", "notional", "exit", "source")
        },
    )
    notionals = sorted(t["notional"] for t in trades)
    mid = notionals[len(notionals) // 2]
    print("notional_min", round(notionals[0], 2), "median", round(mid, 2), "max", round(notionals[-1], 2))

by_src = defaultdict(list)
for t in trades:
    src = t["source"]
    if src in ("auto_claude", "auto_rule") or str(src).startswith("auto_"):
        by_src[src].append(t["pnl"])
    else:
        by_src[src].append(t["pnl"])
print("by_source")
auto_n = 0
auto_pnl = []
for src, pnls in sorted(by_src.items()):
    ev = sum(pnls) / len(pnls) if pnls else 0
    print(f"  {src} n={len(pnls)} ev={ev:.4f} sum={sum(pnls):.2f}")
    if str(src).startswith("auto_"):
        auto_n += len(pnls)
        auto_pnl.extend(pnls)
if auto_pnl:
    print(
        "auto_star n", auto_n, "ev", round(sum(auto_pnl) / len(auto_pnl), 4), "sum", round(sum(auto_pnl), 2)
    )
else:
    print("auto_star n 0")

positions = [dict(r) for r in conn.execute("SELECT symbol, side, qty, entry_price FROM paper_positions")]
print("open_positions", positions)
acct = [dict(r) for r in conn.execute("SELECT key, value FROM paper_account")]
print("account", acct)
conn.close()
