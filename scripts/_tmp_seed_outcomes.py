from __future__ import annotations

from pathlib import Path

from jarvise_ingest.db import (
    insert_paper_order,
    open_db,
    resolve_approval,
    upsert_analysis_output,
    upsert_pending_approval,
)

p = Path("data/analytics/_tmp_outcomes.db")
p.parent.mkdir(parents=True, exist_ok=True)
if p.exists():
    p.unlink()
conn = open_db(p)
rows = [
    ("filled-a", "BTCUSDT", "long", 4, 0.75),
    ("hold-a", "BTCUSDT", "long", 3, 0.75),
    ("rej-a", "ETHUSDT", "long", 2, 0.65),
    ("flat-a", "ETHUSDT", "flat", 1, 0.10),
]
for aid, sym, action, off, conf in rows:
    upsert_analysis_output(
        conn,
        {
            "analysis_id": aid,
            "timestamp": 1_700_000_000_000 + off,
            "symbol": sym,
            "timeframe": "4h",
            "regime_state": "trend_up" if action == "long" else "range",
            "confidence_score": conf,
            "action": action,
            "invalidation_price": 90.0,
            "size_pct_equity": 1.0 if action == "long" else 0.0,
            "thesis": aid,
        },
    )
filled = upsert_pending_approval(
    conn,
    {
        "id": "ap-filled",
        "created_at_ms": 1_000,
        "expires_at_ms": 9_000,
        "symbol": "BTCUSDT",
        "timeframe": "4h",
        "analysis_id": "filled-a",
        "action": "long",
        "regime_state": "trend_up",
        "confidence_score": 0.75,
        "size_pct_equity": 1.0,
        "status": "pending",
    },
)
insert_paper_order(
    conn,
    {
        "order_id": "ord-fill",
        "ts": 1_100,
        "symbol": "BTCUSDT",
        "timeframe": "4h",
        "side": "buy",
        "qty": 0.01,
        "price": 100.0,
        "fee_usd": 0.0,
        "fee_bps": 0.0,
        "slip_bps": 0.0,
        "analysis_id": "filled-a",
        "reason": "open_long",
        "approval_id": filled["id"],
        "decision_source": "auto_claude",
    },
)
conn.commit()
resolve_approval(
    conn,
    filled["id"],
    status="approved",
    resolve_reason="auto:claude:approve",
    paper_order_ids_json='["ord-fill"]',
    resolved_at_ms=1_200,
)
hold = upsert_pending_approval(
    conn,
    {
        "id": "ap-hold",
        "created_at_ms": 2_000,
        "expires_at_ms": 9_000,
        "symbol": "BTCUSDT",
        "timeframe": "1h",
        "analysis_id": "hold-a",
        "action": "long",
        "regime_state": "trend_up",
        "confidence_score": 0.75,
        "size_pct_equity": 1.0,
        "status": "pending",
    },
)
resolve_approval(
    conn,
    hold["id"],
    status="approved",
    resolve_reason="auto:rule:same_side_hold",
    resolved_at_ms=2_100,
)
rej = upsert_pending_approval(
    conn,
    {
        "id": "ap-rej",
        "created_at_ms": 3_000,
        "expires_at_ms": 9_000,
        "symbol": "ETHUSDT",
        "timeframe": "4h",
        "analysis_id": "rej-a",
        "action": "long",
        "regime_state": "trend_up",
        "confidence_score": 0.65,
        "size_pct_equity": 1.0,
        "status": "pending",
    },
)
resolve_approval(conn, rej["id"], status="rejected", resolve_reason="ui", resolved_at_ms=3_100)
conn.close()
print(p.resolve())
