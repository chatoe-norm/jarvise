"""Minimal ledger copy for export tests. Not a pytest module.

Decoy money columns and ``partner_kyc_x`` hold exact tokens. A correct
export never selects them, so those tokens never appear in the files.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

SCHEMA = """
CREATE TABLE assist_signal (
    id TEXT PRIMARY KEY,
    analysis_id TEXT,
    symbol TEXT,
    side TEXT,
    entry REAL,
    stop REAL,
    target REAL,
    leverage INTEGER,
    leverage_capped INTEGER,
    uncapped_leverage INTEGER,
    created_at_ms INTEGER,
    expires_at_ms INTEGER,
    status TEXT,
    sent_at_ms INTEGER,
    qty TEXT,
    notional TEXT,
    loss_at_stop TEXT,
    balance_usdt TEXT,
    risk_pct TEXT,
    budget_usdt TEXT
);
CREATE TABLE assist_track (
    signal_id TEXT PRIMARY KEY,
    kind TEXT,
    cohort TEXT,
    block_reason TEXT,
    exit_at_ms INTEGER,
    exit_px REAL,
    exit_reason TEXT,
    gross_r REAL,
    pnl_usdt TEXT,
    funding_usdt TEXT,
    qty TEXT
);
CREATE TABLE analysis_output (
    analysis_id TEXT PRIMARY KEY,
    confidence_score REAL,
    thesis TEXT
);
CREATE TABLE derivatives_analytics (
    symbol TEXT,
    timestamp INTEGER,
    funding_rate REAL,
    ingested_at INTEGER,
    open_interest TEXT,
    PRIMARY KEY (symbol, timestamp, ingested_at)
);
CREATE TABLE market_technicals (
    symbol TEXT,
    timestamp INTEGER,
    timeframe TEXT,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    ema200 TEXT,
    PRIMARY KEY (symbol, timestamp, timeframe)
);
CREATE TABLE partner_kyc_x (note TEXT);
"""

QTY = "money-qty-do-not-export"
NOTIONAL = "money-notional-do-not-export"
LOSS = "money-loss-do-not-export"
BALANCE = "money-balance-do-not-export"
RISK = "money-risk-do-not-export"
BUDGET = "money-budget-do-not-export"
PNL = "money-pnl-do-not-export"
FUNDING_USDT = "money-funding-do-not-export"
THESIS = "thesis-do-not-export"
KYC = "kyc-secret-do-not-export"
OPEN_INTEREST = "oi-do-not-export"
EMA = "ema-do-not-export"

LEAK_TOKENS = (
    QTY,
    NOTIONAL,
    LOSS,
    BALANCE,
    RISK,
    BUDGET,
    PNL,
    FUNDING_USDT,
    THESIS,
    KYC,
    OPEN_INTEREST,
    EMA,
)


def write_ledger(
    path: Path,
    *,
    cards: Sequence[Mapping[str, object]],
    bars: Sequence[Mapping[str, object]],
    funding: Sequence[Mapping[str, object]],
) -> None:
    """Create ``path``. Does not create a ``-wal`` or ``-shm`` sidecar."""
    if path.exists():
        raise FileExistsError(path)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO partner_kyc_x (note) VALUES (?)", (KYC,))
        for card in cards:
            _insert_card(conn, card)
        for bar in bars:
            conn.execute(
                """
                INSERT INTO market_technicals (
                    symbol, timestamp, timeframe, open, high, low, close, volume, ema200
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bar["symbol"],
                    bar["timestamp"],
                    bar["timeframe"],
                    bar["open"],
                    bar["high"],
                    bar["low"],
                    bar["close"],
                    bar["volume"],
                    EMA,
                ),
            )
        for row in funding:
            conn.execute(
                """
                INSERT INTO derivatives_analytics (
                    symbol, timestamp, funding_rate, ingested_at, open_interest
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (row["symbol"], row["timestamp"], row["funding_rate"], row["ingested_at"], OPEN_INTEREST),
            )
        conn.commit()
    finally:
        conn.close()


def _insert_card(conn: sqlite3.Connection, card: Mapping[str, object]) -> None:
    confidence = card["confidence"]
    analysis_id = card["analysis_id"]
    if isinstance(confidence, float):
        conn.execute(
            "INSERT INTO analysis_output (analysis_id, confidence_score, thesis) VALUES (?, ?, ?)",
            (analysis_id, confidence, THESIS),
        )
    conn.execute(
        """
        INSERT INTO assist_signal (
            id, analysis_id, symbol, side, entry, stop, target, leverage, leverage_capped,
            uncapped_leverage, created_at_ms, expires_at_ms, status, sent_at_ms,
            qty, notional, loss_at_stop, balance_usdt, risk_pct, budget_usdt
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            card["id"],
            analysis_id,
            card["symbol"],
            card["side"],
            card["entry"],
            card["stop"],
            card["target"],
            card["leverage"],
            card["leverage_capped"],
            card["uncapped_leverage"],
            card["created_at_ms"],
            card["expires_at_ms"],
            card["status"],
            card["sent_at_ms"],
            QTY,
            NOTIONAL,
            LOSS,
            BALANCE,
            RISK,
            BUDGET,
        ),
    )
    conn.execute(
        """
        INSERT INTO assist_track (
            signal_id, kind, cohort, block_reason, exit_at_ms, exit_px, exit_reason, gross_r,
            pnl_usdt, funding_usdt, qty
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            card["id"],
            card["kind"],
            card["cohort"],
            card["block_reason"],
            card["exit_at_ms"],
            card["exit_px"],
            card["exit_reason"],
            card["gross_r"],
            PNL,
            FUNDING_USDT,
            QTY,
        ),
    )
