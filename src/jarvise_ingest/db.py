"""SQLite helpers for Jarvise MVAS tables.

Timestamps are INTEGER Unix milliseconds (UTC).
GET-only analytics storage — no order placement.

Derivatives rows are bitemporal: `timestamp` is event time (the bar CoinGlass
attributes) and `ingested_at` is when Jarvise learned the values. Revisions
append a new version; they never overwrite the prior one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from jarvise_ingest.timeframes import INTERVAL_MS

logger = logging.getLogger(__name__)

MARKET_TECHNICALS_SCHEMA = """
-- Timestamps: INTEGER Unix milliseconds (UTC)
CREATE TABLE IF NOT EXISTS market_technicals (
    symbol TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    timeframe TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    vwap REAL,
    atr_14 REAL,
    rsi_14 REAL,
    adx_14 REAL,
    ema_20 REAL,
    ema_200 REAL,
    sma_20 REAL,
    macd_line REAL,
    macd_signal REAL,
    macd_hist REAL,
    bb_mid REAL,
    bb_upper REAL,
    bb_lower REAL,
    PRIMARY KEY (symbol, timestamp, timeframe)
);

"""

SCHEMA_SQL = (
    MARKET_TECHNICALS_SCHEMA
    + """CREATE TABLE IF NOT EXISTS derivatives_analytics (
    symbol TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    ingested_at INTEGER NOT NULL,
    open_interest_usd REAL,
    funding_rate REAL,
    long_short_ratio REAL,
    liquidations_24h_usd REAL,
    PRIMARY KEY (symbol, timestamp, ingested_at)
);

CREATE TABLE IF NOT EXISTS order_book_microstructure (
    symbol TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    bid_ask_spread REAL,
    bid_depth_1pct_usd REAL,
    ask_depth_1pct_usd REAL,
    largest_buy_wall_price REAL,
    largest_sell_wall_price REAL,
    spoof_wall_detected INTEGER,
    PRIMARY KEY (symbol, timestamp)
);

CREATE TABLE IF NOT EXISTS macro_onchain_sentiment (
    timestamp INTEGER NOT NULL PRIMARY KEY,
    fear_greed_index INTEGER,
    altcoin_season_index INTEGER,
    btc_dominance_pct REAL,
    exchange_netflow_btc REAL,
    exchange_reserve_btc REAL,
    etf_net_flow_usd REAL,
    global_market_cap_usd REAL
);

CREATE TABLE IF NOT EXISTS performance_risk_metrics (
    strategy_id TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    expected_value_ev REAL,
    sharpe_ratio REAL,
    sortino_ratio REAL,
    max_drawdown_pct REAL,
    daily_pnl_usd REAL,
    regime_state TEXT,
    confidence_score REAL,
    PRIMARY KEY (strategy_id, timestamp)
);

CREATE TABLE IF NOT EXISTS analysis_output (
    analysis_id TEXT NOT NULL PRIMARY KEY,
    timestamp INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL DEFAULT '',
    regime_state TEXT NOT NULL,
    confidence_score REAL NOT NULL,
    action TEXT NOT NULL,
    invalidation_price REAL,
    size_pct_equity REAL,
    thesis TEXT
);

-- Point-in-time tradable set. listed_at / delisted_at are event times (ms UTC).
-- A symbol is eligible at as_of when listed_at <= as_of AND
-- (delisted_at IS NULL OR delisted_at > as_of).
CREATE TABLE IF NOT EXISTS universe_membership (
    universe_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    listed_at INTEGER NOT NULL,
    delisted_at INTEGER,
    PRIMARY KEY (universe_id, symbol, listed_at)
);

-- Simulated paper ledger (P2). No exchange order placement.
CREATE TABLE IF NOT EXISTS paper_account (
    key TEXT NOT NULL PRIMARY KEY,
    value REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_orders (
    order_id TEXT NOT NULL PRIMARY KEY,
    ts INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    price REAL NOT NULL,
    fee_usd REAL NOT NULL,
    fee_bps REAL,
    slip_bps REAL NOT NULL,
    analysis_id TEXT,
    reason TEXT,
    approval_id TEXT,
    decision_source TEXT,
    initial_stop_price REAL
);

CREATE TABLE IF NOT EXISTS paper_positions (
    symbol TEXT NOT NULL PRIMARY KEY,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    entry_price REAL NOT NULL,
    entry_ts INTEGER NOT NULL,
    unrealized_pnl REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    stop_price REAL,
    stop_source TEXT,
    approval_id TEXT,
    initial_stop_price REAL,
    stop_moved_ts INTEGER
);

CREATE TABLE IF NOT EXISTS approval_queue (
    id TEXT NOT NULL PRIMARY KEY,
    created_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    analysis_id TEXT,
    action TEXT NOT NULL,
    regime_state TEXT,
    confidence_score REAL,
    size_pct_equity REAL,
    invalidation_price REAL,
    status TEXT NOT NULL,
    resolved_at_ms INTEGER,
    resolve_reason TEXT,
    paper_order_ids_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_approval_queue_status_expires
    ON approval_queue (status, expires_at_ms);
CREATE INDEX IF NOT EXISTS idx_approval_queue_symbol_tf_status
    ON approval_queue (symbol, timeframe, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_approval_queue_pending_symbol_tf
    ON approval_queue (symbol, timeframe) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS paper_equity_snapshots (
    ts INTEGER PRIMARY KEY,
    equity REAL NOT NULL,
    cash REAL NOT NULL,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS live_orders (
    id TEXT NOT NULL PRIMARY KEY,
    created_at_ms INTEGER NOT NULL,
    approval_id TEXT,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    requested_qty REAL,
    requested_notional_usd REAL,
    status TEXT NOT NULL,
    venue_order_id TEXT,
    venue_response_json TEXT,
    error TEXT,
    kill_switch_clear INTEGER NOT NULL,
    caps_ok INTEGER NOT NULL,
    realized_pnl_usd REAL,
    client_order_id TEXT,
    venue_status TEXT,
    executed_qty REAL,
    cummulative_quote_qty REAL,
    fills_count INTEGER,
    reconciled_at_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_live_orders_created
    ON live_orders (created_at_ms);
-- idx_live_orders_client is created by migration 5 (after the column exists on legacy DBs).

-- Read-only exchange spot wallet snapshots (P3). Amounts as TEXT decimal strings.
CREATE TABLE IF NOT EXISTS exchange_balances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venue TEXT NOT NULL,
    asset TEXT NOT NULL,
    free TEXT NOT NULL,
    locked TEXT NOT NULL,
    total TEXT NOT NULL,
    fetched_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exchange_balances_venue_fetched
    ON exchange_balances (venue, fetched_at_ms DESC);

-- Second-layer LLM reviews for paper approvals (auto-decide audit). Paper only.
CREATE TABLE IF NOT EXISTS approval_llm_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    approval_id TEXT NOT NULL,
    model TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT,
    brief_hash TEXT,
    created_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approval_llm_reviews_approval
    ON approval_llm_reviews (approval_id, created_at_ms);

-- Closed-trade outcomes attributed to the approving decision (T2.1 feedback).
CREATE TABLE IF NOT EXISTS paper_decision_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    approval_id TEXT,
    open_order_id TEXT NOT NULL,
    close_order_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    pnl_usd REAL NOT NULL,
    r_multiple REAL,
    return_on_notional REAL,
    hold_ms INTEGER,
    decision_source TEXT NOT NULL,
    prompt_version TEXT,
    closed_at_ms INTEGER NOT NULL,
    UNIQUE(open_order_id, close_order_id)
);
CREATE INDEX IF NOT EXISTS idx_paper_decision_outcomes_source_closed
    ON paper_decision_outcomes (decision_source, closed_at_ms);

-- Durable auto-decide run summaries (Redis last-run alone is not enough).
CREATE TABLE IF NOT EXISTS paper_auto_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms INTEGER NOT NULL,
    model TEXT,
    prompt_version TEXT,
    ok INTEGER NOT NULL,
    skipped INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    processed INTEGER,
    approved_n INTEGER,
    rejected_n INTEGER,
    deferred_n INTEGER,
    apply_failed_n INTEGER,
    duration_s REAL,
    payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_paper_auto_runs_at
    ON paper_auto_runs (at_ms DESC);

-- Owner latch for the auto EV gate. A thin sample must not clear latched=1.
CREATE TABLE IF NOT EXISTS paper_ev_gate_latch (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    latched INTEGER NOT NULL DEFAULT 0,
    latched_at_ms INTEGER,
    reason TEXT,
    sample_n INTEGER,
    sample_ev REAL,
    cleared_at_ms INTEGER
);

-- Owner written review before clearing the EV-gate latch or the kill switch.
-- Jobs, risk-monitor, and market safety do not write this table.
CREATE TABLE IF NOT EXISTS owner_decision_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT,
    actor TEXT NOT NULL,
    payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_owner_decision_log_at
    ON owner_decision_log (at_ms DESC);

-- Shadow veto decision log. Ingest, the analyzer, RAG, and auto_decide do not read these.
CREATE TABLE IF NOT EXISTS paper_shadow_track (
    analysis_id TEXT NOT NULL PRIMARY KEY,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    entry_ts INTEGER NOT NULL,
    entry_px REAL NOT NULL,
    invalidation REAL NOT NULL,
    exit_ts INTEGER,
    exit_px REAL,
    exit_reason TEXT,
    gross_r REAL,
    net_r REAL,
    pnl_ref_usd REAL,
    bars_held INTEGER,
    resolved_at INTEGER
);

CREATE TABLE IF NOT EXISTS paper_shadow_verdicts (
    analysis_id TEXT NOT NULL PRIMARY KEY,
    verdict TEXT NOT NULL,
    reason_category TEXT NOT NULL,
    reason_th TEXT NOT NULL,
    inputs_cited_json TEXT NOT NULL,
    brief_sha256 TEXT,
    digest_name TEXT,
    digest_sha256 TEXT,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    timing TEXT NOT NULL,
    FOREIGN KEY (analysis_id) REFERENCES paper_shadow_track(analysis_id)
);
"""
)

_DERIV_METRIC_KEYS = (
    "open_interest_usd",
    "funding_rate",
    "long_short_ratio",
    "liquidations_24h_usd",
)


BUSY_TIMEOUT_MS = 15000


def connect(db_path: Path) -> sqlite3.Connection:
    """Open SQLite with durability + concurrency pragmas.

    WAL lets jobs, web, and the CLI read while one writer commits; busy_timeout turns
    "database is locked" into a short wait; synchronous=NORMAL is safe under WAL.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        # Read-only filesystems or exotic mounts may refuse WAL; keep working with the default.
        pass
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)


def db_pragmas(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "user_version": schema_version(conn),
        "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]),
        "synchronous": int(conn.execute("PRAGMA synchronous").fetchone()[0]),
        "busy_timeout_ms": int(conn.execute("PRAGMA busy_timeout").fetchone()[0]),
        "foreign_keys": bool(conn.execute("PRAGMA foreign_keys").fetchone()[0]),
    }


def _migrate_derivatives_bitemporal(conn: sqlite3.Connection) -> None:
    """Rebuild legacy (symbol, timestamp) PK tables to include ingested_at."""
    cols = _table_columns(conn, "derivatives_analytics")
    if not cols or "ingested_at" in cols:
        return

    conn.executescript(
        """
        ALTER TABLE derivatives_analytics RENAME TO derivatives_analytics_legacy;
        CREATE TABLE derivatives_analytics (
            symbol TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            ingested_at INTEGER NOT NULL,
            open_interest_usd REAL,
            funding_rate REAL,
            long_short_ratio REAL,
            liquidations_24h_usd REAL,
            PRIMARY KEY (symbol, timestamp, ingested_at)
        );
        INSERT INTO derivatives_analytics (
            symbol, timestamp, ingested_at,
            open_interest_usd, funding_rate, long_short_ratio, liquidations_24h_usd
        )
        SELECT
            symbol, timestamp, timestamp,
            open_interest_usd, funding_rate, long_short_ratio, liquidations_24h_usd
        FROM derivatives_analytics_legacy;
        DROP TABLE derivatives_analytics_legacy;
        """
    )


def _migrate_analysis_timeframe(conn: sqlite3.Connection) -> None:
    """Add timeframe column to legacy analysis_output tables."""
    cols = _table_columns(conn, "analysis_output")
    if not cols or "timeframe" in cols:
        return
    conn.execute("ALTER TABLE analysis_output ADD COLUMN timeframe TEXT NOT NULL DEFAULT ''")


def _migrate_macro_global_mcap(conn: sqlite3.Connection) -> None:
    """Add global_market_cap_usd to legacy macro_onchain_sentiment tables."""
    cols = _table_columns(conn, "macro_onchain_sentiment")
    if not cols or "global_market_cap_usd" in cols:
        return
    conn.execute("ALTER TABLE macro_onchain_sentiment ADD COLUMN global_market_cap_usd REAL")


def _migrate_paper_orders_fee_bps(conn: sqlite3.Connection) -> None:
    """Add fee_bps to legacy paper_orders (bps used on that fill)."""
    cols = _table_columns(conn, "paper_orders")
    if not cols or "fee_bps" in cols:
        return
    conn.execute("ALTER TABLE paper_orders ADD COLUMN fee_bps REAL")


_LIVE_ORDER_RECONCILE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("client_order_id", "TEXT"),
    ("venue_status", "TEXT"),
    ("executed_qty", "REAL"),
    ("cummulative_quote_qty", "REAL"),
    ("fills_count", "INTEGER"),
    ("reconciled_at_ms", "INTEGER"),
)


def _migrate_live_orders_reconcile(conn: sqlite3.Connection) -> None:
    """Add idempotency + fill reconciliation columns to legacy live_orders."""
    cols = _table_columns(conn, "live_orders")
    if not cols:
        return
    for name, typ in _LIVE_ORDER_RECONCILE_COLUMNS:
        if name not in cols:
            conn.execute(f"ALTER TABLE live_orders ADD COLUMN {name} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_live_orders_client ON live_orders (client_order_id)")


def _migrate_exchange_balances(conn: sqlite3.Connection) -> None:
    """exchange_balances used to live in jarvise_exchange.db; SCHEMA_SQL now owns it."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS exchange_balances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            venue TEXT NOT NULL,
            asset TEXT NOT NULL,
            free TEXT NOT NULL,
            locked TEXT NOT NULL,
            total TEXT NOT NULL,
            fetched_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_exchange_balances_venue_fetched "
        "ON exchange_balances (venue, fetched_at_ms DESC)"
    )


def _migrate_decision_feedback(conn: sqlite3.Connection) -> None:
    """Stamp paper fills with approval attribution + durable outcome/auto-run tables."""
    cols = _table_columns(conn, "paper_orders")
    if cols:
        if "approval_id" not in cols:
            conn.execute("ALTER TABLE paper_orders ADD COLUMN approval_id TEXT")
        if "decision_source" not in cols:
            conn.execute("ALTER TABLE paper_orders ADD COLUMN decision_source TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_paper_orders_approval ON paper_orders (approval_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_decision_outcomes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            approval_id TEXT,
            open_order_id TEXT NOT NULL,
            close_order_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            pnl_usd REAL NOT NULL,
            r_multiple REAL,
            hold_ms INTEGER,
            decision_source TEXT NOT NULL,
            prompt_version TEXT,
            closed_at_ms INTEGER NOT NULL,
            UNIQUE(open_order_id, close_order_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_paper_decision_outcomes_source_closed "
        "ON paper_decision_outcomes (decision_source, closed_at_ms)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_auto_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at_ms INTEGER NOT NULL,
            model TEXT,
            prompt_version TEXT,
            ok INTEGER NOT NULL,
            skipped INTEGER NOT NULL DEFAULT 0,
            reason TEXT,
            processed INTEGER,
            approved_n INTEGER,
            rejected_n INTEGER,
            deferred_n INTEGER,
            apply_failed_n INTEGER,
            duration_s REAL,
            payload_json TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_paper_auto_runs_at ON paper_auto_runs (at_ms DESC)")


def _migrate_ev_gate_latch(conn: sqlite3.Connection) -> None:
    """Singleton latch so a thin 30-day sample cannot release a blocked EV gate."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_ev_gate_latch (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            latched INTEGER NOT NULL DEFAULT 0,
            latched_at_ms INTEGER,
            reason TEXT,
            sample_n INTEGER,
            sample_ev REAL,
            cleared_at_ms INTEGER
        )
        """
    )


def _migrate_owner_decision_log(conn: sqlite3.Connection) -> None:
    """Additive log of owner resets. Does not rewrite the paper ledger."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS owner_decision_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at_ms INTEGER NOT NULL,
            kind TEXT NOT NULL,
            reason TEXT,
            actor TEXT NOT NULL,
            payload_json TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_decision_log_at ON owner_decision_log (at_ms DESC)")


def _migrate_outcome_r(conn: sqlite3.Connection) -> None:
    """Store the open fill's starting stop; split true R from return on notional."""
    _add_column_if_missing(conn, "paper_orders", "initial_stop_price", "REAL")
    _add_column_if_missing(conn, "paper_decision_outcomes", "return_on_notional", "REAL")


def _migrate_assist_explore(conn: sqlite3.Connection) -> None:
    """Owner explore-list membership. Candles and analysis stay in assist-explore.db."""
    _add_column_if_missing(conn, "assist_settings", "awaiting_explore", "INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_explore_symbols (
            symbol TEXT NOT NULL PRIMARY KEY,
            added_at_ms INTEGER NOT NULL
        )
        """
    )


def _migrate_assist_listen(conn: sqlite3.Connection) -> None:
    """Telegram listener, pause, and virtual-track fields. Never writes paper/live/approval."""
    _add_column_if_missing(conn, "assist_settings", "paused_until_ms", "INTEGER")
    _add_column_if_missing(conn, "assist_settings", "awaiting_risk", "TEXT")
    _add_column_if_missing(conn, "assist_settings", "pending_risk_pct", "REAL")
    _add_column_if_missing(conn, "assist_signal", "telegram_message_id", "INTEGER")
    _add_column_if_missing(conn, "assist_track", "net_r", "REAL")
    _add_column_if_missing(conn, "assist_track", "fee_usdt", "REAL")
    for name, typ in (
        ("streak_anchor_ms", "INTEGER"),
        ("week_pause_id", "TEXT"),
        ("listener_down_since_ms", "INTEGER"),
        ("listener_down_alerted", "INTEGER NOT NULL DEFAULT 0"),
        ("resume_alerted", "INTEGER NOT NULL DEFAULT 0"),
    ):
        _add_column_if_missing(conn, "assist_edge", name, typ)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_telegram (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_update_id INTEGER,
            keyboard_sent INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    if conn.execute("SELECT 1 FROM assist_telegram WHERE id = 1 LIMIT 1").fetchone() is None:
        conn.execute(
            "INSERT OR IGNORE INTO assist_telegram (id, last_update_id, keyboard_sent) VALUES (1, NULL, 0)"
        )


def _migrate_assist_track_measure(conn: sqlite3.Connection) -> None:
    """Cohort + kind + virtual funding on assist_track. Never writes paper/live/approval."""
    _add_column_if_missing(conn, "assist_track", "cohort", "TEXT")
    if conn.execute("SELECT 1 FROM assist_track WHERE cohort IS NULL LIMIT 1").fetchone() is not None:
        conn.execute("UPDATE assist_track SET cohort='core7_4h_v1' WHERE cohort IS NULL")
    _add_column_if_missing(conn, "assist_track", "kind", "TEXT NOT NULL DEFAULT 'sent'")
    _add_column_if_missing(conn, "assist_track", "funding_usdt", "REAL")
    _add_column_if_missing(conn, "assist_track", "funding_missing", "INTEGER")


def _migrate_assist_blocked_track(conn: sqlite3.Connection) -> None:
    """Reason text on blocked virtual tracks. Never writes paper/live/approval."""
    _add_column_if_missing(conn, "assist_track", "block_reason", "TEXT")


def _migrate_assist_actual_r(conn: sqlite3.Connection) -> None:
    """Actual R next to planned R. Nullable. Does not rewrite existing rows."""
    _add_column_if_missing(conn, "assist_real_trade", "risk_actual_usdt", "REAL")
    _add_column_if_missing(conn, "assist_real_trade", "net_r_actual", "REAL")


def _migrate_assist_card_sizing(conn: sqlite3.Connection) -> None:
    """Sizing inputs on assist_signal. Nullable. Does not rewrite existing rows."""
    for name, typ in (
        ("balance_usdt", "REAL"),
        ("risk_pct", "REAL"),
        ("budget_usdt", "REAL"),
        ("reduce_reasons", "TEXT"),
        ("requote_anchor_id", "TEXT"),
    ):
        _add_column_if_missing(conn, "assist_signal", name, typ)


def _migrate_assist_quick(conn: sqlite3.Connection) -> None:
    """Quick (scalping) settings, registration, and tagged trades. Bookkeeping only."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_quick_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            risk_pct REAL NOT NULL DEFAULT 1.0,
            day_max_loss_r REAL NOT NULL DEFAULT 2,
            streak_lock_n INTEGER NOT NULL DEFAULT 3,
            cap_pct REAL NOT NULL DEFAULT 1.0,
            locked_until_ms INTEGER,
            lock_reason TEXT,
            lock_day_id TEXT,
            updated_at_ms INTEGER
        )
        """
    )
    if conn.execute("SELECT 1 FROM assist_quick_settings WHERE id = 1 LIMIT 1").fetchone() is None:
        conn.execute(
            """
            INSERT OR IGNORE INTO assist_quick_settings (id, risk_pct, day_max_loss_r, streak_lock_n, cap_pct)
            VALUES (1, 1.0, 2, 3, 1.0)
            """
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_quick_registration (
            id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('long', 'short')),
            planned_entry REAL NOT NULL,
            planned_stop REAL NOT NULL,
            qty REAL NOT NULL,
            created_at_ms INTEGER NOT NULL,
            expires_at_ms INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('open', 'tagged', 'expired')),
            trade_id TEXT,
            updated_at_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_quick_trade (
            id TEXT PRIMARY KEY,
            registration_id TEXT NOT NULL UNIQUE,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            planned_stop REAL,
            entry_time_ms INTEGER,
            entry_qty REAL,
            entry_avg REAL,
            closed_at_ms INTEGER,
            exit_avg REAL,
            entry_trade_ids TEXT,
            exit_trade_ids TEXT,
            realized_pnl_usdt REAL,
            commission_usdt REAL,
            commission_other_asset TEXT,
            funding_usdt REAL,
            net_usdt REAL,
            risk_usdt REAL,
            net_r REAL,
            fee_r REAL,
            status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
            updated_at_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_quick_trade_status_symbol
        ON assist_quick_trade (status, symbol)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_quick_trade_closed
        ON assist_quick_trade (closed_at_ms)
        """
    )


def _migrate_assist_quick_m1a1(conn: sqlite3.Connection) -> None:
    """Quick card stepper storage and notice timestamps (M1a-1)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_quick_card (
            id TEXT PRIMARY KEY,
            side TEXT NOT NULL CHECK (side IN ('long', 'short')),
            symbol TEXT,
            stop_kind TEXT CHECK (stop_kind IN ('pct', 'price')),
            stop_value TEXT,
            status TEXT NOT NULL CHECK (
                status IN (
                    'pick_symbol', 'pick_stop', 'quoted',
                    'registered', 'cancelled', 'expired'
                )
            ),
            quoted_at_ms INTEGER,
            quote_entry REAL,
            quote_stop REAL,
            quote_qty REAL,
            registration_id TEXT,
            message_id INTEGER,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_quick_card_status_created
        ON assist_quick_card (status, created_at_ms)
        """
    )
    _add_column_if_missing(conn, "assist_quick_registration", "notice_sent_at_ms", "INTEGER")
    _add_column_if_missing(conn, "assist_quick_trade", "close_notice_at_ms", "INTEGER")


def _migrate_assist_quick_p1a(conn: sqlite3.Connection) -> None:
    """Quick P1a: card size_mode for min-lot / fit-margin offers."""
    _add_column_if_missing(conn, "assist_quick_card", "size_mode", "TEXT")


def _migrate_assist_quick_p1b(conn: sqlite3.Connection) -> None:
    """Quick P1b: idempotent cutoff notice day on trades and registrations."""
    _add_column_if_missing(conn, "assist_quick_trade", "cutoff_notice_day", "TEXT")
    _add_column_if_missing(conn, "assist_quick_registration", "cutoff_notice_day", "TEXT")


def _migrate_assist_quick_config(conn: sqlite3.Connection) -> None:
    """Quick Plan A0: key-value config, audit log, pending input, inert exec_intent_id.

    Additive only. No INSERT/UPDATE of settings rows. Missing keys use code defaults.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_quick_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_quick_config_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            source TEXT NOT NULL,
            at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_quick_config_log_at
        ON assist_quick_config_log (at_ms)
        """
    )
    _add_column_if_missing(conn, "assist_quick_registration", "exec_intent_id", "TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_quick_reg_exec_intent
        ON assist_quick_registration (exec_intent_id)
        WHERE exec_intent_id IS NOT NULL
        """
    )
    _add_column_if_missing(conn, "assist_settings", "awaiting_quick_input", "TEXT")
    _add_column_if_missing(conn, "assist_settings", "awaiting_quick_until_ms", "INTEGER")


def _migrate_partner_web_auth(conn: sqlite3.Connection) -> None:
    """Partner web login (migration 40). Additive only; no ledger math.

    ``partner_web_account`` links one login identity to one partner row.
    Passkeys, TOTP, and document acceptances are separate tables.
    Deposit slip metadata lives on ``partner_request`` so admin confirm stays
    on the existing request id.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_web_account (
            partner_id TEXT PRIMARY KEY REFERENCES partner (id),
            email TEXT,
            password_hash TEXT,
            google_sub TEXT,
            display_name TEXT NOT NULL,
            referrer_partner_id TEXT REFERENCES partner (id),
            totp_secret_enc BLOB,
            totp_enabled INTEGER NOT NULL DEFAULT 0,
            recovery_hash TEXT,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_partner_web_email
        ON partner_web_account (email) WHERE email IS NOT NULL
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_partner_web_google
        ON partner_web_account (google_sub) WHERE google_sub IS NOT NULL
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_web_session (
            id TEXT PRIMARY KEY,
            partner_id TEXT NOT NULL REFERENCES partner (id),
            token_hash TEXT NOT NULL UNIQUE,
            expires_at_ms INTEGER NOT NULL,
            created_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_web_session_partner
        ON partner_web_session (partner_id, expires_at_ms)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_web_passkey (
            id TEXT PRIMARY KEY,
            partner_id TEXT NOT NULL REFERENCES partner (id),
            credential_id TEXT NOT NULL UNIQUE,
            public_key BLOB NOT NULL,
            sign_count INTEGER NOT NULL DEFAULT 0,
            transports TEXT,
            created_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_web_passkey_partner
        ON partner_web_passkey (partner_id)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_web_acceptance (
            id TEXT PRIMARY KEY,
            partner_id TEXT NOT NULL REFERENCES partner (id),
            doc_kind TEXT NOT NULL CHECK (doc_kind IN ('terms', 'privacy')),
            doc_version TEXT NOT NULL,
            accepted_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_web_acceptance_partner
        ON partner_web_acceptance (partner_id, doc_kind)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_web_challenge (
            id TEXT PRIMARY KEY,
            partner_id TEXT REFERENCES partner (id),
            kind TEXT NOT NULL CHECK (kind IN ('passkey_reg', 'passkey_auth')),
            challenge TEXT NOT NULL,
            expires_at_ms INTEGER NOT NULL
        )
        """
    )
    _add_column_if_missing(conn, "partner_request", "deposit_thb_satang", "INTEGER DEFAULT NULL")
    _add_column_if_missing(conn, "partner_request", "slip_relpath", "TEXT DEFAULT NULL")


def _migrate_partner_web_approval(conn: sqlite3.Connection) -> None:
    """Web signup admin gate (migration 41). Additive only.

    Existing rows get DEFAULT ``approved`` when the column is first added.
    New signups INSERT ``pending`` explicitly. repair re-runs are no-ops once
    the column exists (do not rewrite pending → approved).
    """
    _add_column_if_missing(
        conn,
        "partner_web_account",
        "approval_status",
        "TEXT NOT NULL DEFAULT 'approved'",
    )


def _migrate_partner_web_line(conn: sqlite3.Connection) -> None:
    """LINE Mini App identity (migration 43). Additive only.

    ``line_sub`` is the LINE user id from a verified ID token. Email and
    password stay optional so existing web rows are unchanged.
    """
    _add_column_if_missing(conn, "partner_web_account", "line_sub", "TEXT")
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_partner_web_line
        ON partner_web_account (line_sub) WHERE line_sub IS NOT NULL
        """
    )


def _migrate_partner_deposit_fx(conn: sqlite3.Connection) -> None:
    """Deposit FX audit columns on partner_request (migration 44). Additive only.

    All columns are nullable and only portal deposits created after this step
    fill them. Existing rows, admin deposits and non-deposit requests stay NULL.
    Rates are THB per 1 USDT as exact decimal text:
    ``deposit_fx_rate`` is the final rate used (base plus spread),
    ``deposit_fx_base_rate`` the market or env rate before the spread,
    ``deposit_fx_source`` ``binance_th`` or ``env``,
    ``deposit_fx_spread_bps`` the owner spread in basis points,
    ``deposit_fx_quote_id`` the single-use id of the locked quote token (NULL when re-quoted),
    ``deposit_fx_quote_expires_at_ms`` that token's expiry,
    ``deposit_fx_requoted`` 1 when the locked quote was missing, expired, invalid or already used.
    The partial unique index makes each quote token usable for one request only.
    No partner_kyc* table, partner balance, ledger or unit column is touched.

    Rollback: reverting the code leaves these columns and the index unused; old
    INSERTs that do not name them keep working. Dropping them is a manual owner
    step. Like earlier steps, code rolled back to schema 43 on a database at
    user_version 44 makes commands that check ``user_version != SCHEMA_VERSION``
    exit with "schema mismatch". A repair re-run writes nothing once the
    columns and index exist.
    """
    _add_column_if_missing(conn, "partner_request", "deposit_fx_rate", "TEXT DEFAULT NULL")
    _add_column_if_missing(conn, "partner_request", "deposit_fx_base_rate", "TEXT DEFAULT NULL")
    _add_column_if_missing(conn, "partner_request", "deposit_fx_source", "TEXT DEFAULT NULL")
    _add_column_if_missing(conn, "partner_request", "deposit_fx_spread_bps", "INTEGER DEFAULT NULL")
    _add_column_if_missing(conn, "partner_request", "deposit_fx_quote_id", "TEXT DEFAULT NULL")
    _add_column_if_missing(conn, "partner_request", "deposit_fx_quote_expires_at_ms", "INTEGER DEFAULT NULL")
    _add_column_if_missing(conn, "partner_request", "deposit_fx_requoted", "INTEGER DEFAULT NULL")
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_partner_request_fx_quote
        ON partner_request (deposit_fx_quote_id) WHERE deposit_fx_quote_id IS NOT NULL
        """
    )


def _migrate_partner_fee_settings(conn: sqlite3.Connection) -> None:
    """Default admin share, per-partner override, and portal limits (migration 46).

    Additive only. A second open probes and returns before any write, so an
    up-to-date database does not take the WAL write lock. The backfill runs
    once: a later NULL override means "use the default", and a repair must not
    copy ``fee_rate_bps`` back into it.
    """
    cols = _table_columns(conn, "partner")
    has_column = "fee_rate_override_bps" in cols
    seeded = False
    if has_column:
        names = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?)",
                ("partner_settings", "partner_settings_log"),
            ).fetchall()
        }
        if names == {"partner_settings", "partner_settings_log"}:
            keys = {str(row[0]) for row in conn.execute("SELECT key FROM partner_settings").fetchall()}
            seeded = {
                "fee_default_bps",
                "min_convert_share_usdt",
                "min_withdraw_cash_usdt",
                "min_deposit_usdt",
                "close_min_days",
                "_fee_override_backfilled",
            } <= keys
    if has_column and seeded:
        return
    _add_column_if_missing(conn, "partner", "fee_rate_override_bps", "INTEGER")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_ms INTEGER NOT NULL,
            updated_by TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_settings_log (
            id INTEGER PRIMARY KEY,
            key TEXT NOT NULL,
            partner_id TEXT,
            old_value TEXT,
            new_value TEXT,
            source TEXT NOT NULL,
            at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_settings_log_at
        ON partner_settings_log (at_ms)
        """
    )
    seeds = (
        ("fee_default_bps", "5000"),
        ("min_convert_share_usdt", "10"),
        ("min_withdraw_cash_usdt", "10"),
        ("min_deposit_usdt", "100"),
        ("close_min_days", "30"),
    )
    for key, value in seeds:
        conn.execute(
            """
            INSERT OR IGNORE INTO partner_settings (key, value, updated_ms, updated_by)
            VALUES (?, ?, 0, 'migration')
            """,
            (key, value),
        )
    already = conn.execute(
        "SELECT 1 FROM partner_settings WHERE key = ?",
        ("_fee_override_backfilled",),
    ).fetchone()
    if already is None:
        conn.execute(
            """
            UPDATE partner
            SET fee_rate_override_bps = fee_rate_bps
            WHERE is_admin = 0 AND fee_rate_bps != 5000 AND fee_rate_override_bps IS NULL
            """
        )
        conn.execute(
            """
            INSERT INTO partner_settings (key, value, updated_ms, updated_by)
            VALUES ('_fee_override_backfilled', '1', 0, 'migration')
            """
        )


def _partner_fx_spread_seed() -> str:
    """Copy the current env spread once. Invalid or out of range → 0."""
    raw = (os.environ.get("JARVISE_PARTNER_FX_SPREAD_BPS") or "").strip()
    if not raw:
        return "0"
    try:
        value = int(raw)
    except ValueError:
        logger.warning("partner condition seed fx_spread_bps: env not an integer; using 0")
        return "0"
    if value < 0 or value > 500:
        logger.warning("partner condition seed fx_spread_bps: env %s out of 0..500; using 0", value)
        return "0"
    return str(value)


def _migrate_partner_condition_settings(conn: sqlite3.Connection) -> None:
    """Request/invite TTL, max deposit THB, FX spread (migration 47).

    Additive only. A second open probes and returns before any write. Existing
    migration-46 rows are never rewritten. The FX spread is copied from
    ``JARVISE_PARTNER_FX_SPREAD_BPS`` once when the row is first inserted.
    """
    names = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            ("partner_settings",),
        ).fetchall()
    }
    if "partner_settings" not in names:
        return
    keys = {str(row[0]) for row in conn.execute("SELECT key FROM partner_settings").fetchall()}
    needed = {
        "request_ttl_hours",
        "invite_ttl_hours",
        "max_deposit_thb",
        "fx_spread_bps",
    }
    if needed <= keys:
        return
    seeds = (
        ("request_ttl_hours", "24"),
        ("invite_ttl_hours", "24"),
        ("max_deposit_thb", "10000000"),
        ("fx_spread_bps", _partner_fx_spread_seed()),
    )
    for key, value in seeds:
        conn.execute(
            """
            INSERT OR IGNORE INTO partner_settings (key, value, updated_ms, updated_by)
            VALUES (?, ?, 0, 'migration')
            """,
            (key, value),
        )


def _migrate_partner_web_commands(conn: sqlite3.Connection) -> None:
    """Audit trail for Ops web partner commands (migration 45). Additive only.

    The plain confirm token is never stored. Invite rows keep the partner name
    only; ``cmd_text`` has no invite code.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_web_commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash TEXT,
            cmd_text TEXT NOT NULL,
            cmd TEXT NOT NULL,
            partner_name TEXT,
            status TEXT NOT NULL CHECK (
                status IN (
                    'pending', 'confirmed', 'cancelled', 'expired', 'dispatched', 'failed'
                )
            ),
            reason TEXT,
            created_ms INTEGER NOT NULL,
            expires_ms INTEGER NOT NULL,
            decided_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_web_commands_created
        ON partner_web_commands (created_ms)
        """
    )


def _migrate_partner_web_verified_auth(conn: sqlite3.Connection) -> None:
    """Quarantine keys and sessions created by the unverified PWA prototype.

    Only web authentication state changes. Partner balances, acceptance logs,
    TOTP secrets and all trading ledgers are preserved. This runs once, never
    as a repair on ordinary database opens.
    """
    _add_column_if_missing(conn, "partner_web_passkey", "verified_at_ms", "INTEGER")
    conn.execute("DELETE FROM partner_web_session")
    conn.execute("DELETE FROM partner_web_challenge")
    conn.execute("DELETE FROM partner_web_passkey WHERE verified_at_ms IS NULL")


def _migrate_assist_income_status(conn: sqlite3.Connection) -> None:
    """Income completeness on closed real trades. Nullable. Does not rewrite existing rows.

    NULL means the row was written before this column existed. The next sync
    sets complete, pending, or missing. Commission has no pending state.
    """
    _add_column_if_missing(conn, "assist_real_trade", "income_status", "TEXT")


def _migrate_assist_day_loss(conn: sqlite3.Connection) -> None:
    """Day-loss pause markers on the single assist_edge row.

    Nullable defaults only. Existing streak, week, and resume values are not rewritten.
    """
    for name, typ in (
        ("day_pause_id", "TEXT DEFAULT NULL"),
        ("day_resume_net_r", "REAL DEFAULT NULL"),
        ("day_resume_id", "TEXT DEFAULT NULL"),
        ("day_deeper_pause_id", "TEXT DEFAULT NULL"),
    ):
        _add_column_if_missing(conn, "assist_edge", name, typ)


def _migrate_assist_week_risk(conn: sqlite3.Connection) -> None:
    """Frozen week risk for the week-loss pause; nullable defaults only; existing edge values are not rewritten."""
    _add_column_if_missing(conn, "assist_edge", "week_risk_id", "TEXT DEFAULT NULL")
    _add_column_if_missing(conn, "assist_edge", "week_risk_pct", "REAL DEFAULT NULL")


def _migrate_assist_pause_reason(conn: sqlite3.Connection) -> None:
    """Why the active pause was set (streak / week_loss / day_loss / day_loss_deeper).

    Nullable. Existing rows are not rewritten, so a pause set before migration 29 keeps NULL.
    """
    _add_column_if_missing(conn, "assist_settings", "pause_reason", "TEXT DEFAULT NULL")


def _migrate_partner_ledger(conn: sqlite3.Connection) -> None:
    """Partner unit/NAV fund tables. Additive only; no Telegram/Binance wiring."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
            fee_rate_bps INTEGER NOT NULL DEFAULT 5000
                CHECK (fee_rate_bps BETWEEN 0 AND 10000),
            units_e8 INTEGER NOT NULL DEFAULT 0 CHECK (units_e8 >= 0),
            cost_micro INTEGER NOT NULL DEFAULT 0 CHECK (cost_micro >= 0),
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'closed')),
            telegram_user_id TEXT UNIQUE,
            invite_hash TEXT,
            invite_expires_at_ms INTEGER,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_partner_single_admin
        ON partner (is_admin) WHERE is_admin = 1
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_event (
            id TEXT PRIMARY KEY,
            partner_id TEXT NOT NULL REFERENCES partner (id),
            kind TEXT NOT NULL CHECK (
                kind IN (
                    'deposit', 'convert', 'withdraw_profit', 'close',
                    'fee_credit', 'adjust_cost'
                )
            ),
            request_id TEXT,
            related_event_id TEXT,
            account_value_micro INTEGER NOT NULL,
            total_units_before_e8 INTEGER NOT NULL,
            nav TEXT NOT NULL,
            units_delta_e8 INTEGER NOT NULL,
            cost_delta_micro INTEGER NOT NULL,
            cash_micro INTEGER NOT NULL DEFAULT 0,
            fee_micro INTEGER NOT NULL DEFAULT 0,
            units_after_e8 INTEGER NOT NULL,
            cost_after_micro INTEGER NOT NULL,
            actor TEXT NOT NULL DEFAULT 'admin',
            note TEXT,
            created_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_event_partner
        ON partner_event (partner_id, created_at_ms)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_request (
            id TEXT PRIMARY KEY,
            partner_id TEXT NOT NULL REFERENCES partner (id),
            kind TEXT NOT NULL CHECK (
                kind IN ('deposit', 'convert', 'withdraw_profit', 'close')
            ),
            status TEXT NOT NULL CHECK (
                status IN (
                    'pending', 'confirmed', 'rejected', 'expired', 'cancelled'
                )
            ),
            quote_account_value_micro INTEGER,
            quote_nav TEXT,
            quote_gross_micro INTEGER,
            quote_cost_micro INTEGER,
            quote_fee_micro INTEGER,
            quote_cash_micro INTEGER,
            payout_state TEXT NOT NULL DEFAULT 'none'
                CHECK (payout_state IN ('none', 'due', 'paid')),
            payout_micro INTEGER,
            admin_message_id INTEGER,
            partner_message_id INTEGER,
            created_at_ms INTEGER NOT NULL,
            expires_at_ms INTEGER NOT NULL,
            decided_at_ms INTEGER,
            paid_at_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_partner_request_one_pending
        ON partner_request (partner_id) WHERE status = 'pending'
        """
    )


def _migrate_partner_request_source(conn: sqlite3.Connection) -> None:
    """Who created a partner_request: 'portal' (partner tapped) or 'admin' (owner command).

    Nullable. Existing rows are not rewritten, so a request created before migration 31 keeps NULL.
    """
    _add_column_if_missing(conn, "partner_request", "source", "TEXT DEFAULT NULL")


def _migrate_partner_kyc(conn: sqlite3.Connection) -> None:
    """Partner payout KYC (migration 33). Additive and append-only.

    ``partner_kyc`` is history: one row per version, no UPDATE and no DELETE.
    ``partner_kyc_draft`` is the 15-minute confirm step and may be replaced.
    ``partner_request.payout_kyc_id`` records the KYC row a cash payout was
    confirmed against. Existing rows stay NULL.

    Rollback: this step only adds tables, indexes, triggers, and one nullable
    column. Reverting the code leaves those objects unused. Dropping them is a
    manual owner step and is not done here. A repair re-run writes nothing
    when the objects already exist.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_kyc (
            id TEXT PRIMARY KEY,
            partner_id TEXT NOT NULL REFERENCES partner (id),
            version INTEGER NOT NULL CHECK (version >= 1),
            source TEXT NOT NULL CHECK (source IN ('portal', 'admin')),
            key_id TEXT NOT NULL,
            real_name_enc BLOB NOT NULL,
            phone_enc BLOB NOT NULL,
            account_no_enc BLOB NOT NULL,
            holder_name_enc BLOB NOT NULL,
            bank_code TEXT NOT NULL,
            account_last4 TEXT NOT NULL CHECK (length(account_last4) = 4),
            phone_last4 TEXT NOT NULL CHECK (length(phone_last4) = 4),
            real_name_mask TEXT NOT NULL,
            holder_name_mask TEXT NOT NULL,
            holder_matches INTEGER NOT NULL CHECK (holder_matches IN (0, 1)),
            account_fp TEXT NOT NULL,
            phone_fp TEXT NOT NULL,
            change_reason TEXT,
            created_at_ms INTEGER NOT NULL,
            UNIQUE (partner_id, version)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_kyc_account_fp
        ON partner_kyc (account_fp)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_kyc_phone_fp
        ON partner_kyc (phone_fp)
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_kyc_no_delete
        BEFORE DELETE ON partner_kyc
        BEGIN
            SELECT RAISE(ABORT, 'partner_kyc immutable');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_kyc_no_update
        BEFORE UPDATE ON partner_kyc
        BEGIN
            SELECT RAISE(ABORT, 'partner_kyc immutable');
        END
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_kyc_draft (
            partner_id TEXT PRIMARY KEY REFERENCES partner (id),
            token TEXT NOT NULL,
            key_id TEXT NOT NULL,
            real_name_enc BLOB NOT NULL,
            phone_enc BLOB NOT NULL,
            account_no_enc BLOB NOT NULL,
            holder_name_enc BLOB NOT NULL,
            bank_code TEXT NOT NULL,
            account_last4 TEXT NOT NULL,
            phone_last4 TEXT NOT NULL,
            real_name_mask TEXT NOT NULL,
            holder_name_mask TEXT NOT NULL,
            holder_matches INTEGER NOT NULL CHECK (holder_matches IN (0, 1)),
            account_fp TEXT NOT NULL,
            phone_fp TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            expires_at_ms INTEGER NOT NULL
        )
        """
    )
    _add_column_if_missing(conn, "partner_request", "payout_kyc_id", "TEXT DEFAULT NULL")


def _migrate_partner_payout_fx(conn: sqlite3.Connection) -> None:
    """THB payout record and USDT leftover carry (migration 34). Additive only.

    ``partner_payout_fx`` is one append-only version per cash payout.
    ``partner_usdt_carry`` is the admin-held leftover outside the pool ledger.
    ``partner_payout_fx_draft`` is the replaceable 15-minute confirm step.
    ``partner_kyc_draft.confirm_message_id`` is the confirm message to delete
    later. Existing drafts stay NULL.
    Nothing here rewrites partner, partner_event, or partner_request.

    Rollback: this step only adds tables, indexes, triggers, and one nullable
    column. Reverting the code leaves those objects unused. Dropping them is a
    manual owner step and is not done here. A repair re-run writes nothing
    when the objects already exist. If the code is rolled back to schema 33
    while this database is at user_version 34, jarvise commands that check
    ``user_version != SCHEMA_VERSION`` (``src/jarvise/cli.py`` around lines
    573 and 646) exit with "schema mismatch", the same way a rollback of
    migration 33 does.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_payout_fx (
            id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL REFERENCES partner_request (id),
            partner_id TEXT NOT NULL REFERENCES partner (id),
            version INTEGER NOT NULL CHECK (version >= 1),
            supersedes_id TEXT REFERENCES partner_payout_fx (id),
            paid_kyc_id TEXT REFERENCES partner_kyc (id),
            usdt_payout_micro INTEGER NOT NULL CHECK (usdt_payout_micro > 0),
            carry_in_micro INTEGER NOT NULL DEFAULT 0 CHECK (carry_in_micro >= 0),
            chain_fee_micro INTEGER NOT NULL DEFAULT 0 CHECK (chain_fee_micro >= 0),
            usdt_sold_micro INTEGER NOT NULL CHECK (usdt_sold_micro > 0),
            usdt_leftover_micro INTEGER NOT NULL CHECK (usdt_leftover_micro >= 0),
            rate_e4 INTEGER NOT NULL CHECK (rate_e4 > 0),
            gross_satang INTEGER NOT NULL CHECK (gross_satang > 0),
            trade_fee_satang INTEGER NOT NULL DEFAULT 0 CHECK (trade_fee_satang >= 0),
            thb_wd_fee_satang INTEGER NOT NULL DEFAULT 0 CHECK (thb_wd_fee_satang >= 0),
            bank_fee_satang INTEGER NOT NULL DEFAULT 0 CHECK (bank_fee_satang >= 0),
            residual_satang INTEGER NOT NULL DEFAULT 0,
            residual_tol_satang INTEGER NOT NULL CHECK (residual_tol_satang >= 0),
            net_satang INTEGER NOT NULL CHECK (net_satang > 0),
            ref_status TEXT NOT NULL CHECK (ref_status IN ('ok', 'unavailable', 'off')),
            ref_rate_e4 INTEGER CHECK (ref_rate_e4 IS NULL OR ref_rate_e4 > 0),
            ref_source TEXT,
            ref_fetched_at_ms INTEGER,
            ref_error TEXT,
            deviation_bps INTEGER,
            threshold_bps INTEGER NOT NULL CHECK (threshold_bps > 0),
            reason TEXT,
            slip_ref TEXT CHECK (slip_ref IS NULL OR length(slip_ref) <= 40),
            sale_ref TEXT CHECK (sale_ref IS NULL OR length(sale_ref) <= 40),
            entered_by TEXT NOT NULL,
            entered_at_ms INTEGER NOT NULL,
            UNIQUE (request_id, version),
            CHECK (
                usdt_payout_micro IS NOT NULL
                AND carry_in_micro IS NOT NULL
                AND chain_fee_micro IS NOT NULL
                AND usdt_sold_micro IS NOT NULL
                AND usdt_leftover_micro IS NOT NULL
                AND usdt_leftover_micro
                    = usdt_payout_micro + carry_in_micro - chain_fee_micro - usdt_sold_micro
            ),
            CHECK (typeof(usdt_sold_micro) = 'integer' AND usdt_sold_micro <= 1000000000000),
            CHECK (typeof(usdt_sold_micro * rate_e4) = 'integer'),
            CHECK (typeof(rate_e4) = 'integer' AND rate_e4 <= 1000000),
            CHECK (
                usdt_sold_micro IS NOT NULL
                AND rate_e4 IS NOT NULL
                AND gross_satang IS NOT NULL
                AND gross_satang = (usdt_sold_micro * rate_e4) / 100000000
            ),
            CHECK (
                net_satang IS NOT NULL
                AND gross_satang IS NOT NULL
                AND trade_fee_satang IS NOT NULL
                AND thb_wd_fee_satang IS NOT NULL
                AND bank_fee_satang IS NOT NULL
                AND residual_satang IS NOT NULL
                AND net_satang = gross_satang - trade_fee_satang - thb_wd_fee_satang
                    - bank_fee_satang - residual_satang
            ),
            CHECK (
                version IS NOT NULL
                AND (
                    (version = 1 AND supersedes_id IS NULL)
                    OR (version > 1 AND supersedes_id IS NOT NULL)
                )
            ),
            CHECK (
                (
                    ref_status = 'ok'
                    AND ref_rate_e4 IS NOT NULL
                    AND ref_source IS NOT NULL
                    AND ref_fetched_at_ms IS NOT NULL
                    AND deviation_bps IS NOT NULL
                )
                OR (
                    ref_status <> 'ok'
                    AND ref_rate_e4 IS NULL
                    AND deviation_bps IS NULL
                )
            ),
            CHECK (
                CASE
                    WHEN version IS NULL
                        OR residual_satang IS NULL
                        OR residual_tol_satang IS NULL
                        OR threshold_bps IS NULL
                    THEN 0
                    WHEN (
                        (deviation_bps IS NOT NULL AND abs(deviation_bps) > threshold_bps)
                        OR abs(residual_satang) > residual_tol_satang
                        OR version > 1
                    )
                    THEN length(trim(coalesce(reason, ''), char(32, 9, 10, 13))) >= 10
                    ELSE 1
                END
            ),
            CHECK (
                typeof(version) = 'integer'
                AND typeof(usdt_payout_micro) = 'integer'
                AND typeof(carry_in_micro) = 'integer'
                AND typeof(chain_fee_micro) = 'integer'
                AND typeof(usdt_leftover_micro) = 'integer'
                AND typeof(gross_satang) = 'integer'
                AND typeof(trade_fee_satang) = 'integer'
                AND typeof(thb_wd_fee_satang) = 'integer'
                AND typeof(bank_fee_satang) = 'integer'
                AND typeof(residual_satang) = 'integer'
                AND typeof(residual_tol_satang) = 'integer'
                AND typeof(net_satang) = 'integer'
                AND typeof(threshold_bps) = 'integer'
                AND typeof(entered_at_ms) = 'integer'
                AND (ref_rate_e4 IS NULL OR typeof(ref_rate_e4) = 'integer')
                AND (ref_fetched_at_ms IS NULL OR typeof(ref_fetched_at_ms) = 'integer')
                AND (deviation_bps IS NULL OR typeof(deviation_bps) = 'integer')
            )
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_partner_payout_fx_partner
        ON partner_payout_fx (partner_id, entered_at_ms)
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_payout_fx_no_update
        BEFORE UPDATE ON partner_payout_fx
        BEGIN
            SELECT RAISE(ABORT, 'partner_payout_fx immutable');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_payout_fx_no_delete
        BEFORE DELETE ON partner_payout_fx
        BEGIN
            SELECT RAISE(ABORT, 'partner_payout_fx immutable');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_payout_fx_link
        BEFORE INSERT ON partner_payout_fx
        BEGIN
            SELECT RAISE(ABORT, 'partner_payout_fx link')
            WHERE NOT EXISTS (
                SELECT 1 FROM partner_request
                WHERE id = NEW.request_id
                  AND partner_id = NEW.partner_id
                  AND kind IN ('withdraw_profit', 'close')
                  AND status = 'confirmed'
                  AND payout_state = 'paid'
                  AND payout_micro IS NOT NULL
                  AND payout_micro = NEW.usdt_payout_micro
            )
            OR NOT (
                NEW.paid_kyc_id IS NULL
                OR EXISTS (
                    SELECT 1 FROM partner_kyc
                    WHERE id = NEW.paid_kyc_id
                      AND partner_id = NEW.partner_id
                )
            );
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_payout_fx_chain
        BEFORE INSERT ON partner_payout_fx
        BEGIN
            SELECT RAISE(ABORT, 'partner_payout_fx chain')
            WHERE (
                NEW.version > 1
                AND NOT EXISTS (
                    SELECT 1 FROM partner_payout_fx
                    WHERE id = NEW.supersedes_id
                      AND request_id = NEW.request_id
                      AND version = NEW.version - 1
                )
            )
            OR (
                NEW.version = 1
                AND EXISTS (
                    SELECT 1 FROM partner_payout_fx
                    WHERE request_id = NEW.request_id
                )
            );
        END
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_usdt_carry (
            id TEXT PRIMARY KEY,
            partner_id TEXT NOT NULL REFERENCES partner (id),
            seq INTEGER NOT NULL CHECK (seq >= 1),
            kind TEXT NOT NULL CHECK (kind IN ('leftover', 'apply', 'reverse', 'settle')),
            amount_micro INTEGER NOT NULL CHECK (amount_micro <> 0),
            balance_after_micro INTEGER NOT NULL CHECK (balance_after_micro >= 0),
            fx_id TEXT REFERENCES partner_payout_fx (id),
            reverses_id TEXT REFERENCES partner_usdt_carry (id),
            reason TEXT,
            entered_by TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            UNIQUE (partner_id, seq),
            UNIQUE (reverses_id),
            CHECK (
                kind IS NOT NULL
                AND amount_micro IS NOT NULL
                AND (
                    (kind = 'leftover' AND amount_micro > 0)
                    OR (kind = 'apply' AND amount_micro < 0)
                    OR (kind = 'settle' AND amount_micro < 0)
                    OR kind = 'reverse'
                )
            ),
            CHECK (
                (kind = 'leftover' AND fx_id IS NOT NULL AND reverses_id IS NULL)
                OR (kind = 'apply' AND fx_id IS NOT NULL AND reverses_id IS NULL)
                OR (kind = 'reverse' AND fx_id IS NOT NULL AND reverses_id IS NOT NULL)
                OR (
                    kind = 'settle'
                    AND fx_id IS NULL
                    AND reverses_id IS NULL
                    AND length(trim(coalesce(reason, ''), char(32, 9, 10, 13))) >= 10
                )
            ),
            CHECK (
                typeof(seq) = 'integer'
                AND typeof(amount_micro) = 'integer'
                AND typeof(balance_after_micro) = 'integer'
                AND typeof(created_at_ms) = 'integer'
            )
        )
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_usdt_carry_no_update
        BEFORE UPDATE ON partner_usdt_carry
        BEGIN
            SELECT RAISE(ABORT, 'partner_usdt_carry immutable');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_usdt_carry_no_delete
        BEFORE DELETE ON partner_usdt_carry
        BEGIN
            SELECT RAISE(ABORT, 'partner_usdt_carry immutable');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_usdt_carry_balance
        BEFORE INSERT ON partner_usdt_carry
        BEGIN
            SELECT RAISE(ABORT, 'partner_usdt_carry balance')
            WHERE NEW.seq IS NOT (
                SELECT coalesce(max(seq), 0) + 1
                FROM partner_usdt_carry
                WHERE partner_id = NEW.partner_id
            )
            OR NEW.balance_after_micro IS NOT (
                SELECT coalesce((
                    SELECT balance_after_micro
                    FROM partner_usdt_carry
                    WHERE partner_id = NEW.partner_id
                    ORDER BY seq DESC
                    LIMIT 1
                ), 0) + NEW.amount_micro
            )
            OR (
                NEW.kind = 'reverse'
                AND NOT EXISTS (
                    SELECT 1 FROM partner_usdt_carry AS prev
                    WHERE prev.id = NEW.reverses_id
                      AND prev.partner_id = NEW.partner_id
                      AND NEW.amount_micro = -prev.amount_micro
                )
            );
        END
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_payout_fx_draft (
            request_id TEXT PRIMARY KEY REFERENCES partner_request (id),
            token TEXT NOT NULL,
            mode TEXT NOT NULL CHECK (mode IN ('paid', 'fix')),
            base_fx_id TEXT REFERENCES partner_payout_fx (id),
            payload_json TEXT NOT NULL,
            admin_message_id INTEGER,
            created_by TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            expires_at_ms INTEGER NOT NULL
        )
        """
    )
    _add_column_if_missing(conn, "partner_kyc_draft", "confirm_message_id", "INTEGER DEFAULT NULL")


def _migrate_assist_exit_telemetry(conn: sqlite3.Connection) -> None:
    """Exit-card snapshots, tap/ignore, and exchange-stop history. Additive only.

    Realised commission and funding stay on assist_real_trade (commission_usdt,
    funding_usdt). exit_source and atr_at_entry are new nullable columns beside them.
    Existing rows are not rewritten.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_exit_card (
            id TEXT PRIMARY KEY,
            advice_id TEXT,
            intent_id TEXT,
            symbol TEXT NOT NULL,
            position_side TEXT NOT NULL,
            side TEXT NOT NULL,
            kind TEXT NOT NULL,
            source TEXT,
            shown_at_ms INTEGER NOT NULL,
            mark REAL,
            wick REAL,
            close_1h REAL,
            r_now REAL,
            suggested_stop REAL,
            approx_r_after_fees REAL,
            exchange_stop REAL,
            had_button INTEGER NOT NULL DEFAULT 0,
            delivered INTEGER NOT NULL DEFAULT 1,
            atr_at_entry REAL,
            gap_r REAL,
            entry REAL,
            initial_stop REAL,
            qty REAL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_exit_card_pos
        ON assist_exit_card (symbol, position_side, shown_at_ms)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_exit_response (
            id TEXT PRIMARY KEY,
            card_id TEXT,
            intent_id TEXT,
            symbol TEXT NOT NULL,
            kind TEXT NOT NULL,
            action TEXT NOT NULL,
            shown_at_ms INTEGER,
            action_at_ms INTEGER NOT NULL,
            latency_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_assist_exit_response_intent_action
        ON assist_exit_response (intent_id, action)
        WHERE intent_id IS NOT NULL
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_assist_exit_response_card_action
        ON assist_exit_response (card_id, action)
        WHERE card_id IS NOT NULL
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_exchange_stop (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            position_side TEXT NOT NULL,
            observed_at_ms INTEGER NOT NULL,
            stop_price REAL,
            covered_qty REAL,
            position_qty REAL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_exchange_stop_pos
        ON assist_exchange_stop (symbol, position_side, observed_at_ms)
        """
    )
    _add_column_if_missing(conn, "assist_exit_card", "gap_r", "REAL")
    _add_column_if_missing(conn, "assist_exit_card", "entry", "REAL")
    _add_column_if_missing(conn, "assist_exit_card", "initial_stop", "REAL")
    _add_column_if_missing(conn, "assist_exit_card", "qty", "REAL")
    _add_column_if_missing(conn, "assist_real_trade", "exit_source", "TEXT")
    _add_column_if_missing(conn, "assist_real_trade", "atr_at_entry", "REAL")
    _add_column_if_missing(conn, "assist_watch_position", "atr_at_entry", "REAL")


def _migrate_assist_journal(conn: sqlite3.Connection) -> None:
    """Owner grade card per closed assist trade. Never copies fills or places orders."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_journal (
            entry_order_id TEXT PRIMARY KEY,
            auto_checks_json TEXT,
            grade TEXT CHECK (grade IS NULL OR grade IN ('pass', 'fail')),
            mistake_tags TEXT,
            note TEXT,
            card_message_id INTEGER,
            created_at_ms INTEGER,
            graded_at_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_journal_card
        ON assist_journal (card_message_id)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_journal_sync (
            symbol TEXT NOT NULL,
            position_side TEXT NOT NULL,
            closed_at_ms INTEGER NOT NULL,
            attempts INTEGER NOT NULL,
            last_attempt_ms INTEGER NOT NULL,
            gave_up_logged INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (symbol, position_side, closed_at_ms)
        )
        """
    )


def _migrate_assist_real_trades(conn: sqlite3.Connection) -> None:
    """Confirm-mark reference on intents + durable real-vs-virtual rows. Never writes paper/live."""
    _add_column_if_missing(conn, "assist_exec_intent", "ref_price", "TEXT")
    _add_column_if_missing(conn, "assist_exec_intent", "ref_source", "TEXT")
    _add_column_if_missing(conn, "assist_exec_intent", "ref_at_ms", "INTEGER")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_real_trade (
            intent_id TEXT,
            signal_id TEXT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            entry_order_id TEXT NOT NULL UNIQUE,
            entry_client_id TEXT,
            entry_time_ms INTEGER,
            entry_qty REAL,
            entry_fill_avg REAL,
            ref_price REAL,
            ref_source TEXT,
            signal_entry REAL,
            planned_stop REAL,
            loss_at_stop REAL,
            exit_time_ms INTEGER,
            exit_fill_avg REAL,
            exit_kind TEXT,
            exit_order_ids TEXT,
            stop_trigger REAL,
            commission_usdt REAL,
            commission_other_asset TEXT,
            funding_usdt REAL,
            realized_pnl_usdt REAL,
            net_r_real REAL,
            net_r_virtual REAL,
            slip_entry_bps REAL,
            drift_signal_bps REAL,
            slip_stop_bps REAL,
            status TEXT NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_real_trade_status
        ON assist_real_trade (status, entry_time_ms)
        """
    )


def _migrate_assist_execute(conn: sqlite3.Connection) -> None:
    """Owner-confirm execution intents and write logs. Separate from paper/live ledgers."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_exec_intent (
            id TEXT NOT NULL PRIMARY KEY,
            kind TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            preview_json TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            expires_at_ms INTEGER NOT NULL,
            status TEXT NOT NULL,
            result_text TEXT,
            telegram_message_id INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_exec_intent_status
        ON assist_exec_intent (status, expires_at_ms)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_exec_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            intent_id TEXT NOT NULL,
            step TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            client_order_id TEXT,
            http_status INTEGER,
            binance_code INTEGER,
            order_or_algo_id TEXT,
            created_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_exec_log_intent
        ON assist_exec_log (intent_id, created_at_ms)
        """
    )


def _migrate_assist_watch(conn: sqlite3.Connection) -> None:
    """Position-watch state for trade assistant. Never writes paper/live/approval rows."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_watch_position (
            symbol TEXT NOT NULL,
            position_side TEXT NOT NULL,
            side TEXT NOT NULL,
            entry REAL NOT NULL,
            qty REAL NOT NULL,
            in_universe INTEGER NOT NULL DEFAULT 1,
            signal_id TEXT,
            initial_stop REAL,
            initial_stop_source TEXT,
            entry_time_ms INTEGER,
            no_stop_latched INTEGER NOT NULL DEFAULT 0,
            last_seen_ms INTEGER NOT NULL,
            closed_at_ms INTEGER,
            PRIMARY KEY (symbol, position_side)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_watch_advice (
            id TEXT NOT NULL PRIMARY KEY,
            symbol TEXT NOT NULL,
            position_side TEXT NOT NULL,
            kind TEXT NOT NULL,
            reason TEXT,
            level REAL,
            approx_r REAL,
            status TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            sent_at_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_assist_watch_advice_pos
        ON assist_watch_advice (symbol, position_side, kind, status)
        """
    )


def _migrate_trade_assist(conn: sqlite3.Connection) -> None:
    """Trade assistant tables. Never writes paper/live/approval rows."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            risk_pct REAL NOT NULL DEFAULT 1.0,
            enabled INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    if conn.execute("SELECT 1 FROM assist_settings WHERE id = 1 LIMIT 1").fetchone() is None:
        conn.execute("INSERT OR IGNORE INTO assist_settings (id, risk_pct, enabled) VALUES (1, 1.0, 1)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_edge (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            futures_down_since_ms INTEGER,
            futures_down_alerted INTEGER NOT NULL DEFAULT 0,
            permission_error_reported INTEGER NOT NULL DEFAULT 0,
            key_unsafe_reported INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    _add_column_if_missing(conn, "assist_edge", "key_unsafe_reported", "INTEGER NOT NULL DEFAULT 0")
    if conn.execute("SELECT 1 FROM assist_edge WHERE id = 1 LIMIT 1").fetchone() is None:
        conn.execute(
            """
            INSERT OR IGNORE INTO assist_edge (
                id, futures_down_since_ms, futures_down_alerted,
                permission_error_reported, key_unsafe_reported
            ) VALUES (1, NULL, 0, 0, 0)
            """
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_signal (
            id TEXT NOT NULL PRIMARY KEY,
            analysis_id TEXT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            entry REAL NOT NULL,
            stop REAL NOT NULL,
            target REAL NOT NULL,
            qty REAL NOT NULL,
            notional REAL NOT NULL,
            leverage INTEGER NOT NULL,
            loss_at_stop REAL NOT NULL,
            created_at_ms INTEGER NOT NULL,
            expires_at_ms INTEGER NOT NULL,
            status TEXT NOT NULL,
            sent_at_ms INTEGER,
            leverage_capped INTEGER NOT NULL DEFAULT 0,
            uncapped_leverage INTEGER
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_assist_signal_symbol_status ON assist_signal (symbol, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_assist_signal_status_created ON assist_signal (status, created_at_ms)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_track (
            signal_id TEXT NOT NULL PRIMARY KEY,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            entry REAL NOT NULL,
            stop REAL NOT NULL,
            target REAL NOT NULL,
            qty REAL NOT NULL,
            sent_at_ms INTEGER NOT NULL,
            exit_at_ms INTEGER,
            exit_px REAL,
            exit_reason TEXT,
            gross_r REAL,
            pnl_usdt REAL,
            FOREIGN KEY (signal_id) REFERENCES assist_signal(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assist_position_seen (
            symbol TEXT NOT NULL,
            position_side TEXT NOT NULL,
            qty REAL NOT NULL,
            entry_price REAL NOT NULL,
            updated_at_ms INTEGER NOT NULL,
            PRIMARY KEY (symbol, position_side)
        )
        """
    )


def _migrate_shadow_veto(conn: sqlite3.Connection) -> None:
    """Decision log for the counterfactual shadow track. Not market truth."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_shadow_track (
            analysis_id TEXT NOT NULL PRIMARY KEY,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            entry_ts INTEGER NOT NULL,
            entry_px REAL NOT NULL,
            invalidation REAL NOT NULL,
            exit_ts INTEGER,
            exit_px REAL,
            exit_reason TEXT,
            gross_r REAL,
            net_r REAL,
            pnl_ref_usd REAL,
            bars_held INTEGER,
            resolved_at INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_shadow_verdicts (
            analysis_id TEXT NOT NULL PRIMARY KEY,
            verdict TEXT NOT NULL,
            reason_category TEXT NOT NULL,
            reason_th TEXT NOT NULL,
            inputs_cited_json TEXT NOT NULL,
            brief_sha256 TEXT,
            digest_name TEXT,
            digest_sha256 TEXT,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            latency_ms INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            timing TEXT NOT NULL,
            FOREIGN KEY (analysis_id) REFERENCES paper_shadow_track(analysis_id)
        )
        """
    )


def _add_column_if_missing(conn: sqlite3.Connection, table: str, name: str, typ: str) -> None:
    cols = _table_columns(conn, table)
    if not cols or name in cols:
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")


def _migrate_stop_and_marks(conn: sqlite3.Connection) -> None:
    """Stops on approvals/positions + paper equity snapshots (additive)."""
    _add_column_if_missing(conn, "approval_queue", "invalidation_price", "REAL")
    _add_column_if_missing(conn, "paper_positions", "stop_price", "REAL")
    _add_column_if_missing(conn, "paper_positions", "stop_source", "TEXT")
    _add_column_if_missing(conn, "paper_positions", "approval_id", "TEXT")
    _add_column_if_missing(conn, "paper_positions", "initial_stop_price", "REAL")
    _add_column_if_missing(conn, "paper_positions", "stop_moved_ts", "INTEGER")
    if (
        conn.execute(
            """
            SELECT 1 FROM paper_positions
            WHERE initial_stop_price IS NULL AND stop_price IS NOT NULL
            LIMIT 1
            """
        ).fetchone()
        is not None
    ):
        conn.execute(
            """
            UPDATE paper_positions
            SET initial_stop_price = stop_price
            WHERE initial_stop_price IS NULL AND stop_price IS NOT NULL
            """
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_equity_snapshots (
            ts INTEGER PRIMARY KEY,
            equity REAL NOT NULL,
            cash REAL NOT NULL,
            source TEXT NOT NULL
        )
        """
    )


def _migrate_indicator_context(conn: sqlite3.Connection) -> None:
    """MACD / Bollinger / SMA context columns (analyzer does not consume them)."""
    for name in (
        "sma_20",
        "macd_line",
        "macd_signal",
        "macd_hist",
        "bb_mid",
        "bb_upper",
        "bb_lower",
    ):
        _add_column_if_missing(conn, "market_technicals", name, "REAL")


_PARTNER_EVENT_OLD_COLS = (
    "id",
    "partner_id",
    "kind",
    "request_id",
    "related_event_id",
    "account_value_micro",
    "total_units_before_e8",
    "nav",
    "units_delta_e8",
    "cost_delta_micro",
    "cash_micro",
    "fee_micro",
    "units_after_e8",
    "cost_after_micro",
    "actor",
    "note",
    "created_at_ms",
)

# Due at event E, excluding E's own request (admin confirms share the event timestamp).
# NULL when a confirmed due/paid row has no decided_at_ms or payout_micro, so a wrong
# zero cannot be frozen by the append-only triggers. No matching rows → 0.
_PARTNER_EVENT_DUE_BACKFILL = """
CASE
    WHEN EXISTS (
        SELECT 1 FROM partner_request R
        WHERE R.status = 'confirmed'
          AND R.payout_state IN ('due', 'paid')
          AND R.id IS NOT partner_event.request_id
          AND (R.payout_micro IS NULL OR R.decided_at_ms IS NULL)
    )
    THEN NULL
    ELSE COALESCE((
        SELECT SUM(R.payout_micro)
        FROM partner_request R
        WHERE R.status = 'confirmed'
          AND R.payout_state IN ('due', 'paid')
          AND R.decided_at_ms < partner_event.created_at_ms
          AND (R.paid_at_ms IS NULL OR R.paid_at_ms > partner_event.created_at_ms)
          AND R.id IS NOT partner_event.request_id
    ), 0)
END
"""


def _partner_event_checksum(conn: sqlite3.Connection) -> tuple[int, str]:
    """Row count and sha256 over (rowid, id, units_after_e8, cost_after_micro) by rowid."""
    rows = conn.execute(
        """
        SELECT rowid, id, units_after_e8, cost_after_micro
        FROM partner_event -- partner-event: one-off
        ORDER BY rowid
        """
    ).fetchall()
    payload = "\n".join(f"{int(row[0])}|{row[1]}|{int(row[2])}|{int(row[3])}" for row in rows)
    return len(rows), hashlib.sha256(payload.encode()).hexdigest()


def _partner_event_append_only_triggers(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_event_append_only_update
        BEFORE UPDATE ON partner_event
        BEGIN
            SELECT RAISE(ABORT, 'partner_event is append-only');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_event_append_only_delete
        BEFORE DELETE ON partner_event
        BEGIN
            SELECT RAISE(ABORT, 'partner_event is append-only');
        END
        """
    )


def _migrate_partner_ledger_owner_flows(conn: sqlite3.Connection) -> None:
    """Owner-flow columns on partner_event (migration 37). Version-gated; repair=False.

    Rebuilds ``partner_event`` inside one ``BEGIN IMMEDIATE`` so a second process
    cannot rebuild the finished table. Rowids are copied explicitly because
    ``verify_ledger``, ``_latest_nav``, and P4 tie-break on rowid.

    Rollback: reverting this code leaves user_version 37. Commands that check
    ``user_version != SCHEMA_VERSION`` (``src/jarvise/cli.py`` real-report and
    partner-audit schema checks) exit with "schema mismatch". Old code can still
    INSERT, because the new columns are nullable, and the triggers only block
    UPDATE and DELETE, which src never does.

    VACUUM can renumber implicit rowids, so never VACUUM this DB without
    re-running verify_ledger.
    """
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cols = _table_columns(conn, "partner_event")
        if {"effective_at_ms", "origin", "payouts_due_micro"} <= cols:
            _partner_event_append_only_triggers(conn)
            conn.execute("PRAGMA user_version = 37")
            conn.execute("COMMIT")
            return
        count_before, digest_before = _partner_event_checksum(conn)
        col_list = ", ".join(_PARTNER_EVENT_OLD_COLS)
        conn.execute(
            """
            CREATE TABLE partner_event_new (
                id TEXT PRIMARY KEY,
                partner_id TEXT NOT NULL REFERENCES partner (id),
                kind TEXT NOT NULL CHECK (
                    kind IN (
                        'deposit', 'convert', 'withdraw_profit', 'close',
                        'fee_credit', 'adjust_cost',
                        'owner_deposit', 'owner_redeem'
                    )
                ),
                request_id TEXT,
                related_event_id TEXT,
                account_value_micro INTEGER NOT NULL,
                total_units_before_e8 INTEGER NOT NULL,
                nav TEXT NOT NULL,
                units_delta_e8 INTEGER NOT NULL,
                cost_delta_micro INTEGER NOT NULL,
                cash_micro INTEGER NOT NULL DEFAULT 0,
                fee_micro INTEGER NOT NULL DEFAULT 0,
                units_after_e8 INTEGER NOT NULL,
                cost_after_micro INTEGER NOT NULL,
                actor TEXT NOT NULL DEFAULT 'admin',
                note TEXT,
                created_at_ms INTEGER NOT NULL,
                effective_at_ms INTEGER NULL,
                origin TEXT NULL CHECK (origin IN ('manual', 'portal', 'binance_transfer')),
                payouts_due_micro INTEGER NULL
            )
            """
        )
        conn.execute(
            f"""
            INSERT INTO partner_event_new (
                rowid, {col_list}, payouts_due_micro
            )
            SELECT rowid, {col_list}, {_PARTNER_EVENT_DUE_BACKFILL}
            FROM partner_event -- partner-event: one-off
            ORDER BY rowid
            """
        )
        conn.execute("DROP TABLE partner_event")
        conn.execute("ALTER TABLE partner_event_new RENAME TO partner_event")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_partner_event_partner
            ON partner_event (partner_id, created_at_ms)
            """
        )
        _partner_event_append_only_triggers(conn)
        fk_bad = conn.execute("PRAGMA foreign_key_check(partner_event)").fetchall()
        if fk_bad:
            raise RuntimeError(f"partner_event foreign_key_check failed: {len(fk_bad)} row(s)")
        count_after, digest_after = _partner_event_checksum(conn)
        if count_after != count_before or digest_after != digest_before:
            raise RuntimeError(
                "partner_event rebuild checksum mismatch: "
                f"count {count_before}->{count_after} digest {digest_before}->{digest_after}"
            )
        conn.execute("PRAGMA user_version = 37")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


_ASSIST_QUICK_LIVE_FOUNDATIONS_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS assist_quick_identity (
    intent_id        TEXT NOT NULL PRIMARY KEY,  -- assist_exec_intent.id, no FK (§7 Q5)
    venue            TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp       TEXT NOT NULL,             -- stable account fingerprint (§3.2)
    trade_key_fp     TEXT NOT NULL,             -- key fingerprint (§3.1)
    read_key_fp      TEXT NOT NULL,
    trade_key_id     TEXT NOT NULL,             -- short non-secret label
    read_key_id      TEXT NOT NULL,
    credential_era   INTEGER NOT NULL CHECK (credential_era >= 0),
    origin           TEXT NOT NULL,             -- 'quick'; grows when Main stamps (PR-2c)
    cfg_version      INTEGER NOT NULL,
    position_gen     INTEGER NOT NULL DEFAULT 0 CHECK (position_gen >= 0),
    audit_degraded   INTEGER NOT NULL DEFAULT 0 CHECK (audit_degraded IN (0,1)),  -- §3.2 DB-failure flag
    symbol           TEXT NOT NULL,
    stamped_at_ms    INTEGER NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_identity_acct_symbol
    ON assist_quick_identity (venue, account_fp, symbol)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_account (
    venue               TEXT NOT NULL PRIMARY KEY CHECK (venue IN ('demo','live','paper')),
    account_fp          TEXT NOT NULL,
    fp_source           TEXT NOT NULL CHECK (fp_source IN ('uid','label')),
    fp_scheme           TEXT NOT NULL,           -- 'jvq-acctfp-v1'
    trade_key_fp        TEXT NOT NULL,
    read_key_fp         TEXT NOT NULL,
    credential_era      INTEGER NOT NULL DEFAULT 0 CHECK (credential_era >= 0),  -- per venue (§3.3)
    rotation_pending    INTEGER NOT NULL DEFAULT 0 CHECK (rotation_pending IN (0,1)),  -- §3.3
    confirmed_by_owner  INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_by_owner IN (0,1)),
    confirmed_at_ms     INTEGER,
    updated_at_ms       INTEGER NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_attempt (
    attempt_id            TEXT NOT NULL PRIMARY KEY,
    intent_id             TEXT NOT NULL,
    venue                 TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp            TEXT NOT NULL,
    symbol                TEXT NOT NULL,
    leg                   TEXT NOT NULL CHECK (leg IN ('entry','sl','tp1','tp2','close','limit','cancel','trim','margin','leverage')),
    leg_gen               INTEGER NOT NULL DEFAULT 0,
    position_gen          INTEGER NOT NULL DEFAULT 0,
    epoch                 INTEGER,              -- lease epoch, PR-2a
    client_order_id       TEXT NOT NULL,        -- id prefix decided by §13d M-1; not fixed here
    state                 TEXT NOT NULL CHECK (state IN (
                              'PLANNED','RECORDED','SENT','ACCEPTED_NOT_TERMINAL',
                              'TERMINAL','UNKNOWN_HELD','ABORTED','WRITTEN_OFF')),
    terminal_outcome      TEXT CHECK (terminal_outcome IN ('FILLED','CANCELED','EXPIRED','REJECTED')
                                      OR terminal_outcome IS NULL),
    planned_slot          TEXT CHECK (planned_slot IN ('sl0','sl1','c0') OR planned_slot IS NULL),
    planned_used          INTEGER NOT NULL DEFAULT 0 CHECK (planned_used IN (0,1)),
    dispatch_signed_ts_ms INTEGER,              -- immutable dispatch record (§3.2 item 1)
    dispatch_recv_window_ms INTEGER,
    dispatch_payload_hash TEXT,                 -- sha256 of signed payload, never the payload
    dispatch_lease_expires_mono_ms INTEGER,     -- local fence within one process
    dispatch_lease_expires_wall_ms INTEGER,     -- audit/takeover view after restart
    exchange_order_id     TEXT,                 -- the order this attempt created; 'algo:' prefix for algo ids (see note below)
    target_client_order_id   TEXT,              -- cancel only: client id of the targeted order; never in a UNIQUE
    target_exchange_order_id TEXT,              -- cancel only: exchange id of the targeted order; never in a UNIQUE
    created_at_ms         INTEGER NOT NULL,
    updated_at_ms         INTEGER NOT NULL,
    CHECK (leg = 'cancel' OR (target_client_order_id IS NULL AND target_exchange_order_id IS NULL)),
    CHECK (leg <> 'cancel' OR target_client_order_id IS NOT NULL OR target_exchange_order_id IS NOT NULL),
    CHECK (leg <> 'cancel' OR exchange_order_id IS NULL),  -- a cancel has no exchange id of its own (Claude r3 MINOR 4)
    CHECK (state <> 'PLANNED' OR planned_slot IS NOT NULL),
    CHECK (planned_used = 0 OR planned_slot IS NOT NULL),
    CHECK ((state = 'TERMINAL') = (terminal_outcome IS NOT NULL)),
    UNIQUE (venue, account_fp, client_order_id)
)""",
    """-- PLANNED slots (sl0, sl1, c0) exist once per intent: no entry retry under the same intent,
-- and not per position_gen.
CREATE UNIQUE INDEX IF NOT EXISTS uq_assist_quick_attempt_planned_slot
    ON assist_quick_attempt (intent_id, planned_slot)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_assist_quick_attempt_exchange_order
    ON assist_quick_attempt (venue, account_fp, symbol, exchange_order_id)
    WHERE exchange_order_id IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_attempt_intent ON assist_quick_attempt (intent_id)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_attempt_symbol_state
    ON assist_quick_attempt (venue, account_fp, symbol, state)""",
    """-- Immutable dispatch record: once any dispatch_* column is set it cannot change.
CREATE TRIGGER IF NOT EXISTS assist_quick_attempt_dispatch_immutable
BEFORE UPDATE OF dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                 dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
ON assist_quick_attempt
WHEN (OLD.dispatch_signed_ts_ms IS NOT NULL AND NEW.dispatch_signed_ts_ms IS NOT OLD.dispatch_signed_ts_ms)
  OR (OLD.dispatch_recv_window_ms IS NOT NULL AND NEW.dispatch_recv_window_ms IS NOT OLD.dispatch_recv_window_ms)
  OR (OLD.dispatch_payload_hash IS NOT NULL AND NEW.dispatch_payload_hash IS NOT OLD.dispatch_payload_hash)
  OR (OLD.dispatch_lease_expires_mono_ms IS NOT NULL AND NEW.dispatch_lease_expires_mono_ms IS NOT OLD.dispatch_lease_expires_mono_ms)
  OR (OLD.dispatch_lease_expires_wall_ms IS NOT NULL AND NEW.dispatch_lease_expires_wall_ms IS NOT OLD.dispatch_lease_expires_wall_ms)
BEGIN SELECT RAISE(ABORT, 'dispatch record is immutable'); END""",
    """-- Attempts are never deleted: a PLANNED id is never reused, and the dispatch record cannot be
-- removed by deleting its row. Known SQLite limit: INSERT OR REPLACE deletes without firing
-- BEFORE DELETE triggers unless PRAGMA recursive_triggers = ON, so repo never uses
-- INSERT OR REPLACE / REPLACE on this table (test 5b).
CREATE TRIGGER IF NOT EXISTS assist_quick_attempt_no_delete
BEFORE DELETE ON assist_quick_attempt
BEGIN SELECT RAISE(ABORT, 'attempts are never deleted'); END""",
    """CREATE TABLE IF NOT EXISTS assist_quick_event (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id     TEXT,
    attempt_id    TEXT,
    venue         TEXT CHECK (venue IN ('demo','live','paper') OR venue IS NULL),
    symbol        TEXT,
    kind          TEXT NOT NULL,
    epoch         INTEGER,
    detail_json   TEXT,                         -- no secrets
    created_at_ms INTEGER NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_event_intent ON assist_quick_event (intent_id, id)""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_event_no_update
    BEFORE UPDATE ON assist_quick_event BEGIN SELECT RAISE(ABORT, 'append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_event_no_delete
    BEFORE DELETE ON assist_quick_event BEGIN SELECT RAISE(ABORT, 'append-only'); END""",
    """CREATE TABLE IF NOT EXISTS assist_quick_heartbeat (
    worker        TEXT NOT NULL PRIMARY KEY,    -- e.g. 'quick_guard'
    last_ok_ms    INTEGER NOT NULL,
    quick_mode    TEXT,
    guard_mode    TEXT,
    updated_at_ms INTEGER NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_rate_state (
    venue             TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    scope             TEXT NOT NULL CHECK (scope IN ('ip','account')),
    scope_id          TEXT NOT NULL,            -- account_fp for 'account'; egress IP label for 'ip'
    kind              TEXT NOT NULL,            -- 'ip_weight' | 'account_orders' (grows)
    interval_s        INTEGER NOT NULL CHECK (interval_s > 0),
    used              INTEGER NOT NULL DEFAULT 0,
    limit_value       INTEGER,
    window_start_ms   INTEGER,
    cooldown_until_ms INTEGER,
    ban_until_ms      INTEGER,
    updated_at_ms     INTEGER NOT NULL,
    PRIMARY KEY (venue, scope, scope_id, kind, interval_s)
)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_ledger_entry (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    venue                 TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp            TEXT NOT NULL,
    symbol                TEXT NOT NULL,        -- '' for account-wide resources
    resource              TEXT NOT NULL CHECK (resource IN ('risk','margin','slot','algo_slot')),
    source                TEXT NOT NULL CHECK (source IN ('intent','trade','snapshot','income')),
    source_id             TEXT NOT NULL,        -- intent_id | trade_id | snapshot_server_ts | income tranId
    entry_kind            TEXT NOT NULL CHECK (entry_kind IN ('reservation','exposure','realised')),
    amount                TEXT NOT NULL,        -- decimal string
    state                 TEXT NOT NULL CHECK (state IN ('open','consumed','released')),
    exchange_event_ts_ms  INTEGER,              -- required for entry_kind='realised'
    created_at_ms         INTEGER NOT NULL,
    updated_at_ms         INTEGER NOT NULL,
    UNIQUE (venue, account_fp, symbol, resource, source, source_id, entry_kind),
    CHECK (entry_kind <> 'realised' OR exchange_event_ts_ms IS NOT NULL)
)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_ledger_symbol
    ON assist_quick_ledger_entry (venue, account_fp, symbol, resource)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_ledger_watermark (
    venue            TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp       TEXT NOT NULL,
    symbol           TEXT NOT NULL,             -- '' for account-wide streams
    stream           TEXT NOT NULL CHECK (stream IN ('positions','open_orders','algo_orders','trades','income')),
    server_ts        INTEGER,
    last_trade_id    INTEGER,
    applied_trade_id INTEGER,                   -- last trade id reflected in the ledger (§4.5)
    updated_at_ms    INTEGER NOT NULL,
    PRIMARY KEY (venue, account_fp, symbol, stream)
)""",
)


def _migrate_assist_quick_live_foundations(conn: sqlite3.Connection) -> None:
    """Quick live foundations (migration 48). Additive and idempotent.

    Identity, account, attempts (dispatch record and one-shot PLANNED slots),
    append-only events, heartbeat, rate state, and ledger tables. Each statement
    is ``CREATE ... IF NOT EXISTS`` via ``conn.execute``. No ``executescript``
    (it commits), no ``ALTER`` of existing tables, and no data writes.
    """
    for statement in _ASSIST_QUICK_LIVE_FOUNDATIONS_SQL:
        conn.execute(statement)


_ASSIST_QUICK_LIVE_LEASE_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS assist_quick_lease (
    venue           TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp      TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    holder_id       TEXT,
    epoch           INTEGER NOT NULL CHECK (epoch >= 1),
    expires_at_ms   INTEGER,
    expires_mono_ms INTEGER,
    acquired_at_ms  INTEGER,
    renewed_at_ms   INTEGER,
    released_at_ms  INTEGER,
    PRIMARY KEY (venue, account_fp, symbol),
    CHECK (length(holder_id) > 0 OR holder_id IS NULL),
    CHECK ((holder_id IS NULL) = (expires_at_ms IS NULL)),
    CHECK ((holder_id IS NULL) = (expires_mono_ms IS NULL))
)""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_lease_epoch_monotonic
BEFORE UPDATE OF epoch ON assist_quick_lease
WHEN NEW.epoch < OLD.epoch
BEGIN SELECT RAISE(ABORT, 'lease epoch never decreases'); END""",
    """CREATE TABLE IF NOT EXISTS assist_quick_intent (
    intent_id     TEXT NOT NULL PRIMARY KEY,
    venue         TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp    TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    origin        TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN (
                      'WORKING_LIMIT','EXITING','SETTLING','SETTLE_PENDING',
                      'RELEASED_OPEN','DETACHED','QUARANTINED','FLAT','OPEN',
                      'CLEANED','CLAIMED','PROTECTED','ENTRY_ATTEMPTED')),
    position_flat INTEGER NOT NULL DEFAULT 0 CHECK (position_flat IN (0,1)),
    updated_at_ms INTEGER NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_intent_symbol
    ON assist_quick_intent (venue, account_fp, symbol, state)""",
)


def _migrate_assist_quick_live_lease(conn: sqlite3.Connection) -> None:
    """Quick symbol lease and intent state (migration 49). Additive and idempotent.

    ``CREATE ... IF NOT EXISTS`` via ``conn.execute`` only. No ``executescript``,
    no ``ALTER`` of existing tables, and no data writes. Epochs already stored
    are not modified; the trigger rejects an update that would lower one.
    """
    for statement in _ASSIST_QUICK_LIVE_LEASE_SQL:
        conn.execute(statement)


_PARTNER_LEDGER_EPOCH_SQL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS partner_epoch (
        epoch_id INTEGER PRIMARY KEY AUTOINCREMENT,
        reset_id TEXT NOT NULL UNIQUE,
        cutover_event_rowid INTEGER NOT NULL,
        cutover_event_id TEXT,
        cutover_at_ms INTEGER NOT NULL,
        applied_at_ms INTEGER NOT NULL,
        nav_seed TEXT NOT NULL,
        account_value_micro INTEGER NOT NULL,
        seed_total_units_e8 INTEGER NOT NULL,
        restart_join_clock INTEGER NOT NULL CHECK (restart_join_clock IN (0, 1)),
        inputs_digest TEXT NOT NULL,
        settings_json TEXT NOT NULL,
        backup_path TEXT NOT NULL,
        backup_sha256 TEXT NOT NULL,
        decision_log_id INTEGER NOT NULL REFERENCES owner_decision_log (id),
        note TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS partner_epoch_partner (
        epoch_id INTEGER NOT NULL REFERENCES partner_epoch (epoch_id),
        partner_id TEXT NOT NULL REFERENCES partner (id),
        pre_units_e8 INTEGER NOT NULL,
        pre_cost_micro INTEGER NOT NULL,
        pre_status TEXT NOT NULL,
        pre_nav TEXT,
        pre_value_micro INTEGER,
        seed_amount_micro INTEGER NOT NULL DEFAULT 0,
        seed_units_e8 INTEGER NOT NULL DEFAULT 0,
        seed_event_id TEXT,
        retired INTEGER NOT NULL DEFAULT 0 CHECK (retired IN (0, 1)),
        pre_name TEXT,
        retired_name TEXT,
        retire_event_id TEXT,
        pre_telegram_bound INTEGER,
        PRIMARY KEY (epoch_id, partner_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS partner_epoch_request (
        epoch_id INTEGER NOT NULL REFERENCES partner_epoch (epoch_id),
        request_id TEXT NOT NULL REFERENCES partner_request (id),
        prior_status TEXT NOT NULL,
        PRIMARY KEY (epoch_id, request_id)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS partner_epoch_no_update
    BEFORE UPDATE ON partner_epoch
    BEGIN
        SELECT RAISE(ABORT, 'partner_epoch immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS partner_epoch_no_delete
    BEFORE DELETE ON partner_epoch
    BEGIN
        SELECT RAISE(ABORT, 'partner_epoch immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS partner_epoch_partner_no_update
    BEFORE UPDATE ON partner_epoch_partner
    BEGIN
        SELECT RAISE(ABORT, 'partner_epoch_partner immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS partner_epoch_partner_no_delete
    BEFORE DELETE ON partner_epoch_partner
    BEGIN
        SELECT RAISE(ABORT, 'partner_epoch_partner immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS partner_epoch_request_no_update
    BEFORE UPDATE ON partner_epoch_request
    BEGIN
        SELECT RAISE(ABORT, 'partner_epoch_request immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS partner_epoch_request_no_delete
    BEFORE DELETE ON partner_epoch_request
    BEGIN
        SELECT RAISE(ABORT, 'partner_epoch_request immutable');
    END
    """,
)


def _migrate_partner_ledger_epoch(conn: sqlite3.Connection) -> None:
    """Partner-ledger epoch marker. Additive and idempotent.

    ``CREATE ... IF NOT EXISTS`` via ``conn.execute`` only. No ``executescript``,
    no ``ALTER``, and no data writes. The version number lives in ``MIGRATIONS``.
    """
    for statement in _PARTNER_LEDGER_EPOCH_SQL:
        conn.execute(statement)


def _migrate_partner_username(conn: sqlite3.Connection) -> None:
    """Partner self-set username (migration 51). Additive and idempotent.

    Column sniff + ``ALTER ADD`` only when missing, then
    ``CREATE ... IF NOT EXISTS``. No INSERT/UPDATE when nothing is missing.
    """
    _add_column_if_missing(
        conn,
        "partner_web_account",
        "username_change_count",
        "INTEGER NOT NULL DEFAULT 0",
    )
    _add_column_if_missing(conn, "partner_web_account", "username_set_at_ms", "INTEGER")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_username_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            partner_id TEXT NOT NULL REFERENCES partner (id),
            old_name TEXT NOT NULL,
            new_name TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN ('partner', 'admin')),
            actor TEXT,
            at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_username_log_no_update
        BEFORE UPDATE ON partner_username_log
        BEGIN
            SELECT RAISE(ABORT, 'append-only');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS partner_username_log_no_delete
        BEFORE DELETE ON partner_username_log
        BEGIN
            SELECT RAISE(ABORT, 'append-only');
        END
        """
    )


_ASSIST_QUICK_LIVE_LEDGER_SQL: tuple[str, ...] = (
    """CREATE TRIGGER IF NOT EXISTS assist_quick_lease_no_delete
BEFORE DELETE ON assist_quick_lease
BEGIN SELECT RAISE(ABORT, 'lease rows are never deleted'); END""",
    """CREATE TABLE IF NOT EXISTS assist_quick_inert_setting (
    key           TEXT NOT NULL PRIMARY KEY,
    value         TEXT NOT NULL,
    source        TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_intent_plan (
    intent_id                 TEXT NOT NULL PRIMARY KEY,
    venue                     TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp                TEXT NOT NULL,
    symbol                    TEXT NOT NULL,
    side                      TEXT NOT NULL CHECK (side IN ('long','short')),
    planned_qty               TEXT NOT NULL CHECK (CAST(planned_qty AS NUMERIC) > 0),
    planned_risk_u            TEXT NOT NULL CHECK (CAST(planned_risk_u AS NUMERIC) > 0),
    planned_margin            TEXT NOT NULL CHECK (CAST(planned_margin AS NUMERIC) >= 0),
    planned_algo_slots        INTEGER NOT NULL CHECK (planned_algo_slots >= 0),
    unit_usdt                 TEXT NOT NULL CHECK (CAST(unit_usdt AS NUMERIC) > 0),
    generation_start_trade_id INTEGER NOT NULL,
    created_at_ms             INTEGER NOT NULL
)""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_intent_plan_no_update
BEFORE UPDATE ON assist_quick_intent_plan
BEGIN SELECT RAISE(ABORT, 'plan rows are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_intent_plan_no_delete
BEFORE DELETE ON assist_quick_intent_plan
BEGIN SELECT RAISE(ABORT, 'plan rows are immutable'); END""",
    """CREATE TABLE IF NOT EXISTS assist_quick_order_ref (
    venue              TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp         TEXT NOT NULL,
    symbol             TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('regular','algo')),
    exchange_id        TEXT NOT NULL CHECK (
                           length(trim(exchange_id)) > 0 AND exchange_id NOT LIKE 'algo:%'
                       ),
    attempt_id         TEXT NOT NULL,
    intent_id          TEXT NOT NULL,
    role               TEXT NOT NULL CHECK (role IN ('created','adopted','algo_child')),
    parent_exchange_id TEXT,
    created_at_ms      INTEGER NOT NULL,
    PRIMARY KEY (venue, account_fp, symbol, kind, exchange_id)
)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_order_ref_attempt
ON assist_quick_order_ref (attempt_id)""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_order_ref_no_update
BEFORE UPDATE ON assist_quick_order_ref
BEGIN SELECT RAISE(ABORT, 'order refs are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_order_ref_no_delete
BEFORE DELETE ON assist_quick_order_ref
BEGIN SELECT RAISE(ABORT, 'order refs are immutable'); END""",
    """CREATE TABLE IF NOT EXISTS assist_quick_fill (
    venue            TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp       TEXT NOT NULL,
    symbol           TEXT NOT NULL,
    trade_id         INTEGER NOT NULL,
    order_id         TEXT NOT NULL,
    qty_signed       TEXT NOT NULL,
    price            TEXT,
    realized_pnl     TEXT,
    commission       TEXT,
    commission_asset TEXT,
    asset_price      TEXT,
    event_ts_ms      INTEGER NOT NULL,
    intent_id        TEXT,
    attempt_id       TEXT,
    leg              TEXT,
    first_seen_at_ms INTEGER NOT NULL,
    PRIMARY KEY (venue, account_fp, symbol, trade_id)
)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_fill_open
ON assist_quick_fill (venue, account_fp, symbol, intent_id)""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_fill_facts_immutable
BEFORE UPDATE ON assist_quick_fill
WHEN NEW.order_id IS NOT OLD.order_id
  OR NEW.qty_signed IS NOT OLD.qty_signed
  OR NEW.price IS NOT OLD.price
  OR NEW.realized_pnl IS NOT OLD.realized_pnl
  OR NEW.commission IS NOT OLD.commission
  OR NEW.commission_asset IS NOT OLD.commission_asset
  OR NEW.event_ts_ms IS NOT OLD.event_ts_ms
  OR NEW.first_seen_at_ms IS NOT OLD.first_seen_at_ms
  OR (OLD.intent_id IS NOT NULL AND NEW.intent_id IS NOT OLD.intent_id)
  OR (OLD.attempt_id IS NOT NULL AND NEW.attempt_id IS NOT OLD.attempt_id)
  OR (OLD.leg IS NOT NULL AND NEW.leg IS NOT OLD.leg)
  OR (OLD.asset_price IS NOT NULL AND NEW.asset_price IS NOT OLD.asset_price)
BEGIN SELECT RAISE(ABORT, 'fill facts are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_fill_identity_immutable
BEFORE UPDATE ON assist_quick_fill
WHEN NEW.venue IS NOT OLD.venue
  OR NEW.account_fp IS NOT OLD.account_fp
  OR NEW.symbol IS NOT OLD.symbol
  OR NEW.trade_id IS NOT OLD.trade_id
  OR (NEW.intent_id IS NOT NULL AND NEW.leg IS NULL)
  OR (NEW.attempt_id IS NOT NULL AND NEW.leg IS NULL)
BEGIN SELECT RAISE(ABORT, 'fill identity is immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS assist_quick_fill_no_delete
BEFORE DELETE ON assist_quick_fill
BEGIN SELECT RAISE(ABORT, 'fill rows are never deleted'); END""",
    """CREATE TABLE IF NOT EXISTS assist_quick_parent_mark (
    attempt_id    TEXT NOT NULL,
    algo_id       TEXT NOT NULL,
    venue         TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp    TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    intent_id     TEXT NOT NULL,
    op            TEXT NOT NULL CHECK (op IN ('parent_query','parent_terminal')),
    status        TEXT,
    next_ms       INTEGER,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY (attempt_id, algo_id)
)""",
)


def _migrate_assist_quick_live_ledger(conn: sqlite3.Connection) -> None:
    """Quick ledger guards and fact tables (migration 52). Additive and idempotent.

    Lease no-delete trigger, hidden inert overrides, and the fact store:
    immutable plans, order refs, and fills, plus the latest algo-parent mark.
    ``CREATE ... IF NOT EXISTS`` via
    ``conn.execute`` only. No ``executescript``, no ``ALTER`` of existing
    tables, and no data writes.
    """
    for statement in _ASSIST_QUICK_LIVE_LEDGER_SQL:
        conn.execute(statement)


_ASSIST_VENUE_WINDOW_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS assist_main_venue_tag (
    row_kind        TEXT NOT NULL CHECK (row_kind IN ('exec_intent', 'watch_position')),
    row_id          TEXT NOT NULL,
    venue           TEXT NOT NULL CHECK (venue IN ('live', 'demo')),
    credential_era  INTEGER NOT NULL CHECK (credential_era >= 0),
    created_at_ms   INTEGER NOT NULL,
    PRIMARY KEY (row_kind, row_id)
)""",
    """CREATE TABLE IF NOT EXISTS assist_venue_window (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    state       TEXT NOT NULL CHECK (state IN ('closed', 'freeze_new', 'blocked')),
    set_at_ms   INTEGER NOT NULL,
    set_by      TEXT NOT NULL,
    reason      TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS assist_venue_window_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    state       TEXT NOT NULL CHECK (state IN ('closed', 'freeze_new', 'blocked')),
    set_at_ms   INTEGER NOT NULL,
    set_by      TEXT NOT NULL,
    reason      TEXT NOT NULL
)""",
    """CREATE TRIGGER IF NOT EXISTS assist_venue_window_audit_no_update
BEFORE UPDATE ON assist_venue_window_audit
BEGIN SELECT RAISE(ABORT, 'venue window audit is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS assist_venue_window_audit_no_delete
BEFORE DELETE ON assist_venue_window_audit
BEGIN SELECT RAISE(ABORT, 'venue window audit is append-only'); END""",
)


def _migrate_assist_venue_window(conn: sqlite3.Connection) -> None:
    """Main venue-window gate (migration 53). Additive and idempotent.

    Side table for Main intent and watch-position venue/era stamps, one window
    row, and an append-only audit. ``CREATE ... IF NOT EXISTS`` via
    ``conn.execute`` only. No ``executescript``, no ``ALTER`` of existing
    tables, and no data writes. A missing window row means closed.
    """
    for statement in _ASSIST_VENUE_WINDOW_SQL:
        conn.execute(statement)


_ASSIST_SHARED_RESERVATION_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS assist_shared_reservation (
    venue          TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp     TEXT NOT NULL,
    source         TEXT NOT NULL CHECK (source = 'main'),
    source_id      TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    side           TEXT NOT NULL CHECK (side IN ('long','short')),
    risk_usdt      TEXT NOT NULL,
    margin_usdt    TEXT NOT NULL,
    algo_slots     INTEGER NOT NULL CHECK (algo_slots >= 0),
    created_at_ms  INTEGER NOT NULL,
    released_at_ms INTEGER,
    release_reason TEXT,
    PRIMARY KEY (venue, account_fp, source, source_id)
)""",
    """CREATE TABLE IF NOT EXISTS assist_shared_admission_audit (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    mode      TEXT NOT NULL CHECK (mode IN ('observe','enforced')),
    set_at_ms INTEGER NOT NULL,
    set_by    TEXT NOT NULL,
    reason    TEXT NOT NULL
)""",
    """CREATE TRIGGER IF NOT EXISTS assist_shared_admission_audit_no_update
BEFORE UPDATE ON assist_shared_admission_audit
BEGIN SELECT RAISE(ABORT, 'shared admission audit is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS assist_shared_admission_audit_no_delete
BEFORE DELETE ON assist_shared_admission_audit
BEGIN SELECT RAISE(ABORT, 'shared admission audit is append-only'); END""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_fill_intent
ON assist_quick_fill (intent_id)""",
)


def _migrate_assist_shared_reservation(conn: sqlite3.Connection) -> None:
    """Main in-flight reservations (migration 54). Additive and idempotent.

    ``CREATE ... IF NOT EXISTS`` via ``conn.execute`` only. No ``executescript``,
    no ``ALTER`` of existing tables, and no data writes. A missing admission
    setting row means observe. The fill index is additive on the ledger table.
    """
    for statement in _ASSIST_SHARED_RESERVATION_SQL:
        conn.execute(statement)


_ASSIST_QUICK_MONITOR_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS assist_quick_feed_state (
    venue TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp TEXT NOT NULL,
    last_attempt_ms INTEGER,
    last_ok_ms INTEGER,
    last_reason TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (venue, account_fp)
)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_equity_sample (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    venue TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp TEXT NOT NULL,
    wallet_usdt TEXT NOT NULL,
    upnl_usdt TEXT NOT NULL,
    equity_usdt TEXT NOT NULL,
    source TEXT NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_equity_sample_account
ON assist_quick_equity_sample (venue, account_fp, ts_ms)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_spread_sample (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    venue TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    symbol TEXT NOT NULL,
    bid TEXT,
    ask TEXT,
    spread_bps TEXT,
    mark TEXT,
    last TEXT,
    mark_last_dev_pct TEXT,
    quote_age_ms INTEGER,
    source TEXT NOT NULL CHECK (source IN ('interval','confirm'))
)""",
    """CREATE INDEX IF NOT EXISTS idx_assist_quick_spread_sample_symbol
ON assist_quick_spread_sample (symbol, ts_ms)""",
    # `equity_sample:` keys are reserved by the feed. On those rows last_sent_ms
    # is the last sample attempt, not the time an alert was sent.
    """CREATE TABLE IF NOT EXISTS assist_quick_alert_state (
    alert_key TEXT NOT NULL PRIMARY KEY,
    claim_ms INTEGER,
    last_sent_ms INTEGER,
    last_kind TEXT,
    detail_json TEXT
)""",
)


def _migrate_assist_quick_monitor(conn: sqlite3.Connection) -> None:
    """Quick monitor tables (migration 55). Additive and idempotent.

    ``CREATE ... IF NOT EXISTS`` via ``conn.execute`` only. No ``executescript``,
    no ``ALTER``, and no data writes. Decimals are TEXT. Spread rows stay empty
    until a later PR. The alert table holds the equity-sample failure streak.
    """
    for statement in _ASSIST_QUICK_MONITOR_SQL:
        conn.execute(statement)


_ASSIST_QUICK_POLICY_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS assist_quick_day_record (
    venue TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp TEXT NOT NULL,
    day_id TEXT NOT NULL,
    day_start_ms INTEGER NOT NULL,
    day_end_ms INTEGER NOT NULL CHECK (day_end_ms > day_start_ms),
    reset_hhmm TEXT NOT NULL,
    day_start_equity TEXT NOT NULL,
    risk_pct_frozen TEXT NOT NULL,
    u TEXT NOT NULL,
    frozen_at_ms INTEGER NOT NULL,
    PRIMARY KEY (venue, account_fp, day_id)
)""",
    """CREATE TABLE IF NOT EXISTS assist_quick_streak_lock (
    venue TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp TEXT NOT NULL,
    locked INTEGER NOT NULL CHECK (locked IN (0, 1)),
    locked_at_ms INTEGER,
    locked_day_id TEXT,
    reenable_baseline_ms INTEGER NOT NULL,
    set_by TEXT NOT NULL,
    PRIMARY KEY (venue, account_fp)
)""",
)


_HERMES_REVIEW_SQL = (
    """
CREATE TABLE IF NOT EXISTS hermes_review (
    signal_id TEXT NOT NULL PRIMARY KEY,
    claim_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('claimed', 'finished', 'released', 'unclaimed')),
    run_id TEXT,
    model TEXT,
    fallback_used INTEGER NOT NULL DEFAULT 0,
    verdict TEXT,
    cost_usd REAL NOT NULL DEFAULT 0,
    reserved_usd REAL NOT NULL DEFAULT 0,
    bundle_json TEXT,
    created_at_ms INTEGER NOT NULL,
    claimed_at_ms INTEGER NOT NULL,
    finished_at_ms INTEGER,
    sent_message_id INTEGER,
    retry_count INTEGER NOT NULL DEFAULT 0,
    cross_check INTEGER NOT NULL DEFAULT 0,
    claim_attempts INTEGER NOT NULL DEFAULT 0,
    delivery TEXT NOT NULL DEFAULT 'none',
    delivery_error TEXT,
    overrun_delivery TEXT,
    key_usage_before_usd REAL
)
""",
    """
CREATE TABLE IF NOT EXISTS hermes_review_budget_alert (
    month_key TEXT NOT NULL PRIMARY KEY,
    sent_at_ms INTEGER NOT NULL,
    total_usd REAL NOT NULL,
    sent_message_id INTEGER,
    delivery TEXT NOT NULL DEFAULT 'pending',
    delivery_error TEXT
)
""",
)


def _migrate_assist_quick_setup_legs(conn: sqlite3.Connection) -> None:
    """Allow margin and leverage attempt legs (migration 58). Additive and idempotent.

    SQLite cannot widen a CHECK in place, so an old ``assist_quick_attempt``
    table is rebuilt and every existing row is copied. A table that already
    allows the new legs is left unchanged.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='assist_quick_attempt'"
    ).fetchone()
    if row is None or row[0] is None:
        return
    if "'margin'" in str(row[0]) and "'leverage'" in str(row[0]):
        return
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            CREATE TABLE assist_quick_attempt_new (
                attempt_id            TEXT NOT NULL PRIMARY KEY,
                intent_id             TEXT NOT NULL,
                venue                 TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
                account_fp            TEXT NOT NULL,
                symbol                TEXT NOT NULL,
                leg                   TEXT NOT NULL CHECK (leg IN ('entry','sl','tp1','tp2','close','limit','cancel','trim','margin','leverage')),
                leg_gen               INTEGER NOT NULL DEFAULT 0,
                position_gen          INTEGER NOT NULL DEFAULT 0,
                epoch                 INTEGER,
                client_order_id       TEXT NOT NULL,
                state                 TEXT NOT NULL CHECK (state IN (
                                          'PLANNED','RECORDED','SENT','ACCEPTED_NOT_TERMINAL',
                                          'TERMINAL','UNKNOWN_HELD','ABORTED','WRITTEN_OFF')),
                terminal_outcome      TEXT CHECK (terminal_outcome IN ('FILLED','CANCELED','EXPIRED','REJECTED')
                                                  OR terminal_outcome IS NULL),
                planned_slot          TEXT CHECK (planned_slot IN ('sl0','sl1','c0') OR planned_slot IS NULL),
                planned_used          INTEGER NOT NULL DEFAULT 0 CHECK (planned_used IN (0,1)),
                dispatch_signed_ts_ms INTEGER,
                dispatch_recv_window_ms INTEGER,
                dispatch_payload_hash TEXT,
                dispatch_lease_expires_mono_ms INTEGER,
                dispatch_lease_expires_wall_ms INTEGER,
                exchange_order_id     TEXT,
                target_client_order_id   TEXT,
                target_exchange_order_id TEXT,
                created_at_ms         INTEGER NOT NULL,
                updated_at_ms         INTEGER NOT NULL,
                CHECK (leg = 'cancel' OR (target_client_order_id IS NULL AND target_exchange_order_id IS NULL)),
                CHECK (leg <> 'cancel' OR target_client_order_id IS NOT NULL OR target_exchange_order_id IS NOT NULL),
                CHECK (leg <> 'cancel' OR exchange_order_id IS NULL),
                CHECK (state <> 'PLANNED' OR planned_slot IS NOT NULL),
                CHECK (planned_used = 0 OR planned_slot IS NOT NULL),
                CHECK ((state = 'TERMINAL') = (terminal_outcome IS NOT NULL)),
                UNIQUE (venue, account_fp, client_order_id)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_attempt_new
            SELECT attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
                   epoch, client_order_id, state, terminal_outcome, planned_slot, planned_used,
                   dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                   dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms, exchange_order_id,
                   target_client_order_id, target_exchange_order_id, created_at_ms, updated_at_ms
            FROM assist_quick_attempt
            """
        )
        before = conn.execute("SELECT COUNT(*) FROM assist_quick_attempt").fetchone()[0]
        after = conn.execute("SELECT COUNT(*) FROM assist_quick_attempt_new").fetchone()[0]
        if int(before) != int(after):
            raise RuntimeError("assist_quick_attempt rebuild lost rows")
        conn.execute("DROP TABLE assist_quick_attempt")
        conn.execute("ALTER TABLE assist_quick_attempt_new RENAME TO assist_quick_attempt")
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_assist_quick_attempt_planned_slot
                ON assist_quick_attempt (intent_id, planned_slot)
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_assist_quick_attempt_exchange_order
                ON assist_quick_attempt (venue, account_fp, symbol, exchange_order_id)
                WHERE exchange_order_id IS NOT NULL
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_assist_quick_attempt_intent ON assist_quick_attempt (intent_id)"
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_assist_quick_attempt_symbol_state
                ON assist_quick_attempt (venue, account_fp, symbol, state)
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS assist_quick_attempt_dispatch_immutable
            BEFORE UPDATE OF dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                             dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
            ON assist_quick_attempt
            WHEN (OLD.dispatch_signed_ts_ms IS NOT NULL AND NEW.dispatch_signed_ts_ms IS NOT OLD.dispatch_signed_ts_ms)
              OR (OLD.dispatch_recv_window_ms IS NOT NULL AND NEW.dispatch_recv_window_ms IS NOT OLD.dispatch_recv_window_ms)
              OR (OLD.dispatch_payload_hash IS NOT NULL AND NEW.dispatch_payload_hash IS NOT OLD.dispatch_payload_hash)
              OR (OLD.dispatch_lease_expires_mono_ms IS NOT NULL AND NEW.dispatch_lease_expires_mono_ms IS NOT OLD.dispatch_lease_expires_mono_ms)
              OR (OLD.dispatch_lease_expires_wall_ms IS NOT NULL AND NEW.dispatch_lease_expires_wall_ms IS NOT OLD.dispatch_lease_expires_wall_ms)
            BEGIN SELECT RAISE(ABORT, 'dispatch record is immutable'); END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS assist_quick_attempt_no_delete
            BEFORE DELETE ON assist_quick_attempt
            BEGIN SELECT RAISE(ABORT, 'attempts are never deleted'); END
            """
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _migrate_hermes_review(conn: sqlite3.Connection) -> None:
    """Reviewer claim rows (migration 57). Additive and idempotent.

    ``CREATE ... IF NOT EXISTS`` only. No ``executescript``, no ``ALTER``,
    and no data writes. A missing account snapshot is not filled in here.
    """
    for statement in _HERMES_REVIEW_SQL:
        conn.execute(statement)


def _migrate_assist_quick_policy(conn: sqlite3.Connection) -> None:
    """Bot-Quick day record and streak lock (migration 56). Additive and idempotent.

    ``CREATE ... IF NOT EXISTS`` via ``conn.execute`` only. No ``executescript``,
    no ``ALTER`` of existing tables, and no data writes. Equity, the frozen
    risk percent, and U are TEXT decimals. A garbled row is refused at read.
    """
    for statement in _ASSIST_QUICK_POLICY_SQL:
        conn.execute(statement)


# Ordered, numbered migrations. PRAGMA user_version records the last applied step so a
# multi-step evolution runs exactly once per database. ``repair=True`` marks cheap,
# idempotent additive steps (column sniff + ALTER ADD) that also re-run on every open so
# schema drift self-heals. Two steps are version-gated (repair=False): the destructive
# bitemporal rebuild and the partner_event owner-flow rebuild.
# Repair steps must not write when there is nothing to repair (enforced by test 1).
MIGRATIONS: tuple[tuple[int, str, Any, bool], ...] = (
    (1, "derivatives_bitemporal", _migrate_derivatives_bitemporal, False),
    (2, "analysis_timeframe", _migrate_analysis_timeframe, True),
    (3, "macro_global_mcap", _migrate_macro_global_mcap, True),
    (4, "paper_orders_fee_bps", _migrate_paper_orders_fee_bps, True),
    (5, "live_orders_reconcile", _migrate_live_orders_reconcile, True),
    (6, "exchange_balances", _migrate_exchange_balances, True),
    (7, "decision_feedback", _migrate_decision_feedback, True),
    (8, "stop_and_marks", _migrate_stop_and_marks, True),
    (9, "indicator_context", _migrate_indicator_context, True),
    (10, "ev_gate_latch", _migrate_ev_gate_latch, True),
    (11, "shadow_veto", _migrate_shadow_veto, True),
    (12, "owner_decision_log", _migrate_owner_decision_log, True),
    (13, "outcome_r", _migrate_outcome_r, True),
    (14, "trade_assist", _migrate_trade_assist, True),
    (15, "assist_watch", _migrate_assist_watch, True),
    (16, "assist_listen", _migrate_assist_listen, True),
    (17, "assist_explore", _migrate_assist_explore, True),
    (18, "assist_execute", _migrate_assist_execute, True),
    (19, "assist_track_measure", _migrate_assist_track_measure, True),
    (20, "assist_real_trades", _migrate_assist_real_trades, True),
    (21, "assist_blocked_track", _migrate_assist_blocked_track, True),
    (22, "assist_journal", _migrate_assist_journal, True),
    (23, "assist_day_loss", _migrate_assist_day_loss, True),
    (24, "assist_actual_r", _migrate_assist_actual_r, True),
    (25, "assist_income_status", _migrate_assist_income_status, True),
    (26, "assist_card_sizing", _migrate_assist_card_sizing, True),
    (27, "assist_quick", _migrate_assist_quick, True),
    (28, "assist_week_risk", _migrate_assist_week_risk, True),
    (29, "assist_pause_reason", _migrate_assist_pause_reason, True),
    (30, "partner_ledger", _migrate_partner_ledger, True),
    (31, "partner_request_source", _migrate_partner_request_source, True),
    (32, "assist_exit_telemetry", _migrate_assist_exit_telemetry, True),
    (33, "partner_kyc", _migrate_partner_kyc, True),
    (34, "partner_payout_fx", _migrate_partner_payout_fx, True),
    (35, "assist_quick_m1a1", _migrate_assist_quick_m1a1, True),
    (36, "assist_quick_p1a", _migrate_assist_quick_p1a, True),
    (37, "partner_ledger_owner_flows", _migrate_partner_ledger_owner_flows, False),
    (38, "assist_quick_p1b", _migrate_assist_quick_p1b, True),
    (39, "assist_quick_config", _migrate_assist_quick_config, True),
    (40, "partner_web_auth", _migrate_partner_web_auth, True),
    (41, "partner_web_approval", _migrate_partner_web_approval, True),
    (42, "partner_web_verified_auth", _migrate_partner_web_verified_auth, False),
    (43, "partner_web_line", _migrate_partner_web_line, True),
    (44, "partner_deposit_fx", _migrate_partner_deposit_fx, True),
    (45, "partner_web_commands", _migrate_partner_web_commands, True),
    (46, "partner_fee_settings", _migrate_partner_fee_settings, True),
    (47, "partner_condition_settings", _migrate_partner_condition_settings, True),
    (48, "assist_quick_live_foundations", _migrate_assist_quick_live_foundations, True),
    (49, "assist_quick_live_lease", _migrate_assist_quick_live_lease, True),
    (50, "partner_ledger_epoch", _migrate_partner_ledger_epoch, True),
    (51, "partner_username", _migrate_partner_username, True),
    (52, "assist_quick_live_ledger", _migrate_assist_quick_live_ledger, True),
    (53, "assist_venue_window", _migrate_assist_venue_window, True),
    (54, "assist_shared_reservation", _migrate_assist_shared_reservation, True),
    (55, "assist_quick_monitor", _migrate_assist_quick_monitor, True),
    (56, "assist_quick_policy", _migrate_assist_quick_policy, True),
    (57, "hermes_review", _migrate_hermes_review, True),
    (58, "assist_quick_setup_legs", _migrate_assist_quick_setup_legs, True),
)
SCHEMA_VERSION = MIGRATIONS[-1][0]


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Create missing tables, apply numbered migrations above user_version, re-run repairs.

    Returns the list of ``version:name`` steps that advanced user_version.
    """
    conn.executescript(SCHEMA_SQL)
    current = schema_version(conn)
    applied: list[str] = []
    for version, name, fn, repair in MIGRATIONS:
        if version <= current:
            if repair:
                fn(conn)
            continue
        fn(conn)
        conn.execute(f"PRAGMA user_version = {int(version)}")
        applied.append(f"{version}:{name}")
    conn.commit()
    return applied


def open_db(db_path: Path) -> sqlite3.Connection:
    conn = connect(db_path)
    try:
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE → commit, or rollback on any error."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def _commit(conn: sqlite3.Connection, *, commit: bool) -> None:
    if commit:
        conn.commit()


def upsert_market_technicals(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """Write OHLCV only.

    Indicator columns are derived from the whole stored series by
    `series.recompute_indicators`, never from one ingest window.
    """
    if not rows:
        return 0
    sql = """
    INSERT INTO market_technicals (
        symbol, timestamp, timeframe, open, high, low, close, volume
    ) VALUES (
        :symbol, :timestamp, :timeframe, :open, :high, :low, :close, :volume
    )
    ON CONFLICT(symbol, timestamp, timeframe) DO UPDATE SET
        open=excluded.open,
        high=excluded.high,
        low=excluded.low,
        close=excluded.close,
        volume=excluded.volume
    """
    conn.executemany(sql, rows)
    conn.commit()
    return len(rows)


def load_candle_series(conn: sqlite3.Connection, symbol: str, timeframe: str) -> list[sqlite3.Row]:
    cur = conn.execute(
        "SELECT timestamp, high, low, close FROM market_technicals "
        "WHERE symbol=? AND timeframe=? ORDER BY timestamp",
        (symbol, timeframe),
    )
    return cur.fetchall()


def write_indicators(conn: sqlite3.Connection, rows: list[dict]) -> int:
    if not rows:
        return 0
    keys = (
        "symbol",
        "timeframe",
        "timestamp",
        "atr_14",
        "rsi_14",
        "ema_20",
        "ema_200",
        "sma_20",
        "macd_line",
        "macd_signal",
        "macd_hist",
        "bb_mid",
        "bb_upper",
        "bb_lower",
    )
    filled = [{key: row.get(key) for key in keys} for row in rows]
    sql = """
    UPDATE market_technicals SET
        atr_14=:atr_14,
        rsi_14=:rsi_14,
        ema_20=:ema_20,
        ema_200=:ema_200,
        sma_20=:sma_20,
        macd_line=:macd_line,
        macd_signal=:macd_signal,
        macd_hist=:macd_hist,
        bb_mid=:bb_mid,
        bb_upper=:bb_upper,
        bb_lower=:bb_lower
    WHERE symbol=:symbol AND timeframe=:timeframe AND timestamp=:timestamp
    """
    conn.executemany(sql, filled)
    conn.commit()
    return len(rows)


def _metrics_equal(left: dict | sqlite3.Row, right: dict) -> bool:
    for key in _DERIV_METRIC_KEYS:
        lv = left[key] if not isinstance(left, dict) else left.get(key)
        rv = right.get(key)
        if lv is None and rv is None:
            continue
        if lv is None or rv is None:
            return False
        if float(lv) != float(rv):
            return False
    return True


def append_derivatives(
    conn: sqlite3.Connection,
    rows: list[dict],
    *,
    ingested_at: int | None = None,
) -> int:
    """Append a knowledge-time version of each row; skip unchanged payloads.

    `timestamp` is event time. `ingested_at` is when Jarvise learned the values.
    """
    if not rows:
        return 0
    stamp = ingested_at if ingested_at is not None else int(time.time() * 1000)
    insert_sql = """
    INSERT INTO derivatives_analytics (
        symbol, timestamp, ingested_at, open_interest_usd, funding_rate,
        long_short_ratio, liquidations_24h_usd
    ) VALUES (
        :symbol, :timestamp, :ingested_at, :open_interest_usd, :funding_rate,
        :long_short_ratio, :liquidations_24h_usd
    )
    """
    latest_sql = """
    SELECT open_interest_usd, funding_rate, long_short_ratio, liquidations_24h_usd
    FROM derivatives_analytics
    WHERE symbol=? AND timestamp=?
    ORDER BY ingested_at DESC
    LIMIT 1
    """
    written = 0
    for row in rows:
        previous = conn.execute(latest_sql, (row["symbol"], row["timestamp"])).fetchone()
        if previous is not None and _metrics_equal(previous, row):
            continue
        payload = {
            "symbol": row["symbol"],
            "timestamp": row["timestamp"],
            "ingested_at": stamp,
            "open_interest_usd": row.get("open_interest_usd"),
            "funding_rate": row.get("funding_rate"),
            "long_short_ratio": row.get("long_short_ratio"),
            "liquidations_24h_usd": row.get("liquidations_24h_usd"),
        }
        conn.execute(insert_sql, payload)
        written += 1
    conn.commit()
    return written


def as_of_derivatives(conn: sqlite3.Connection, symbol: str, as_of_ms: int) -> list[dict]:
    """Latest version of each event-time row that was known by `as_of_ms`."""
    sql = """
    SELECT d.symbol, d.timestamp, d.ingested_at,
           d.open_interest_usd, d.funding_rate,
           d.long_short_ratio, d.liquidations_24h_usd
    FROM derivatives_analytics d
    INNER JOIN (
        SELECT timestamp, MAX(ingested_at) AS ingested_at
        FROM derivatives_analytics
        WHERE symbol=? AND ingested_at <= ?
        GROUP BY timestamp
    ) latest
      ON d.timestamp = latest.timestamp
     AND d.ingested_at = latest.ingested_at
    WHERE d.symbol=?
    ORDER BY d.timestamp
    """
    cur = conn.execute(sql, (symbol, as_of_ms, symbol))
    return [dict(row) for row in cur.fetchall()]


def upsert_derivatives(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """Backward-compatible alias — appends versions; does not overwrite."""
    return append_derivatives(conn, rows)


def count_market(conn: sqlite3.Connection, symbol: str, timeframe: str) -> int:
    cur = conn.execute(
        "SELECT COUNT(*) FROM market_technicals WHERE symbol=? AND timeframe=?",
        (symbol, timeframe),
    )
    return int(cur.fetchone()[0])


def count_derivatives(conn: sqlite3.Connection, symbol: str) -> int:
    cur = conn.execute(
        "SELECT COUNT(*) FROM derivatives_analytics WHERE symbol=?",
        (symbol,),
    )
    return int(cur.fetchone()[0])


_INDICATOR_COLUMNS = frozenset({"atr_14", "rsi_14", "ema_20", "ema_200"})


def count_indicator_ready(
    conn: sqlite3.Connection,
    symbol: str,
    timeframe: str,
    *,
    column: str = "ema_200",
) -> int:
    """Rows where an indicator column is populated (warm-up complete)."""
    if column not in _INDICATOR_COLUMNS:
        raise ValueError(f"unknown indicator column: {column}")
    cur = conn.execute(
        f"SELECT COUNT(*) FROM market_technicals WHERE symbol=? AND timeframe=? AND {column} IS NOT NULL",
        (symbol.upper(), timeframe),
    )
    return int(cur.fetchone()[0])


def upsert_order_book(conn: sqlite3.Connection, row: dict) -> int:
    """Insert or replace one order_book_microstructure snapshot."""
    sql = """
    INSERT INTO order_book_microstructure (
        symbol, timestamp, bid_ask_spread, bid_depth_1pct_usd, ask_depth_1pct_usd,
        largest_buy_wall_price, largest_sell_wall_price, spoof_wall_detected
    ) VALUES (
        :symbol, :timestamp, :bid_ask_spread, :bid_depth_1pct_usd, :ask_depth_1pct_usd,
        :largest_buy_wall_price, :largest_sell_wall_price, :spoof_wall_detected
    )
    ON CONFLICT(symbol, timestamp) DO UPDATE SET
        bid_ask_spread=excluded.bid_ask_spread,
        bid_depth_1pct_usd=excluded.bid_depth_1pct_usd,
        ask_depth_1pct_usd=excluded.ask_depth_1pct_usd,
        largest_buy_wall_price=excluded.largest_buy_wall_price,
        largest_sell_wall_price=excluded.largest_sell_wall_price,
        spoof_wall_detected=excluded.spoof_wall_detected
    """
    conn.execute(
        sql,
        {
            "symbol": str(row["symbol"]).upper(),
            "timestamp": int(row["timestamp"]),
            "bid_ask_spread": row.get("bid_ask_spread"),
            "bid_depth_1pct_usd": row.get("bid_depth_1pct_usd"),
            "ask_depth_1pct_usd": row.get("ask_depth_1pct_usd"),
            "largest_buy_wall_price": row.get("largest_buy_wall_price"),
            "largest_sell_wall_price": row.get("largest_sell_wall_price"),
            "spoof_wall_detected": int(row.get("spoof_wall_detected") or 0),
        },
    )
    conn.commit()
    return 1


def latest_order_book(conn: sqlite3.Connection, symbol: str, *, as_of_ms: int | None = None) -> dict | None:
    if as_of_ms is None:
        cur = conn.execute(
            """
            SELECT symbol, timestamp, bid_ask_spread, bid_depth_1pct_usd, ask_depth_1pct_usd,
                   largest_buy_wall_price, largest_sell_wall_price, spoof_wall_detected
            FROM order_book_microstructure
            WHERE symbol=?
            ORDER BY timestamp DESC
            LIMIT 1
            """,
            (symbol.upper(),),
        )
    else:
        cur = conn.execute(
            """
            SELECT symbol, timestamp, bid_ask_spread, bid_depth_1pct_usd, ask_depth_1pct_usd,
                   largest_buy_wall_price, largest_sell_wall_price, spoof_wall_detected
            FROM order_book_microstructure
            WHERE symbol=? AND timestamp <= ?
            ORDER BY timestamp DESC
            LIMIT 1
            """,
            (symbol.upper(), int(as_of_ms)),
        )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def upsert_macro_sentiment(conn: sqlite3.Connection, row: dict) -> int:
    """Insert or replace one macro_onchain_sentiment snapshot."""
    sql = """
    INSERT INTO macro_onchain_sentiment (
        timestamp, fear_greed_index, altcoin_season_index, btc_dominance_pct,
        exchange_netflow_btc, exchange_reserve_btc, etf_net_flow_usd,
        global_market_cap_usd
    ) VALUES (
        :timestamp, :fear_greed_index, :altcoin_season_index, :btc_dominance_pct,
        :exchange_netflow_btc, :exchange_reserve_btc, :etf_net_flow_usd,
        :global_market_cap_usd
    )
    ON CONFLICT(timestamp) DO UPDATE SET
        fear_greed_index=COALESCE(excluded.fear_greed_index, macro_onchain_sentiment.fear_greed_index),
        altcoin_season_index=COALESCE(
            excluded.altcoin_season_index, macro_onchain_sentiment.altcoin_season_index
        ),
        btc_dominance_pct=COALESCE(
            excluded.btc_dominance_pct, macro_onchain_sentiment.btc_dominance_pct
        ),
        exchange_netflow_btc=COALESCE(
            excluded.exchange_netflow_btc, macro_onchain_sentiment.exchange_netflow_btc
        ),
        exchange_reserve_btc=COALESCE(
            excluded.exchange_reserve_btc, macro_onchain_sentiment.exchange_reserve_btc
        ),
        etf_net_flow_usd=COALESCE(excluded.etf_net_flow_usd, macro_onchain_sentiment.etf_net_flow_usd),
        global_market_cap_usd=COALESCE(
            excluded.global_market_cap_usd, macro_onchain_sentiment.global_market_cap_usd
        )
    """
    conn.execute(
        sql,
        {
            "timestamp": int(row["timestamp"]),
            "fear_greed_index": row.get("fear_greed_index"),
            "altcoin_season_index": row.get("altcoin_season_index"),
            "btc_dominance_pct": row.get("btc_dominance_pct"),
            "exchange_netflow_btc": row.get("exchange_netflow_btc"),
            "exchange_reserve_btc": row.get("exchange_reserve_btc"),
            "etf_net_flow_usd": row.get("etf_net_flow_usd"),
            "global_market_cap_usd": row.get("global_market_cap_usd"),
        },
    )
    conn.commit()
    return 1


def latest_macro_sentiment(conn: sqlite3.Connection) -> dict | None:
    cur = conn.execute(
        """
        SELECT timestamp, fear_greed_index, altcoin_season_index, btc_dominance_pct,
               exchange_netflow_btc, exchange_reserve_btc, etf_net_flow_usd,
               global_market_cap_usd
        FROM macro_onchain_sentiment
        ORDER BY timestamp DESC
        LIMIT 1
        """
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def latest_derivatives_as_of(
    conn: sqlite3.Connection, symbol: str, *, as_of_ms: int | None = None
) -> dict | None:
    """Newest CoinGlass coin row known by as_of (pair symbol → base coin)."""
    coin = symbol.upper()
    for quote in ("USDT", "USD", "BUSD", "USDC"):
        if coin.endswith(quote) and len(coin) > len(quote):
            coin = coin[: -len(quote)]
            break
    cutoff = int(as_of_ms if as_of_ms is not None else time.time() * 1000)
    rows = as_of_derivatives(conn, coin, cutoff)
    return rows[-1] if rows else None


def load_newest_close(conn: sqlite3.Connection, symbol: str) -> float | None:
    cur = conn.execute(
        """
        SELECT close FROM market_technicals
        WHERE symbol=? AND close IS NOT NULL
        ORDER BY timestamp DESC
        LIMIT 1
        """,
        (symbol.upper(),),
    )
    row = cur.fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0])


def load_newest_candle_close_ms(conn: sqlite3.Connection, symbol: str) -> tuple[int | None, int | None]:
    """Newest candle close time and shortest stored interval for ``symbol``.

    ``market_technicals.timestamp`` is the candle open. Close = open + INTERVAL_MS.
    Returns ``(newest_close_ms, shortest_interval_ms)``, or ``(None, None)`` when
    no known timeframe rows exist.
    """
    cur = conn.execute(
        """
        SELECT timeframe, MAX(timestamp) AS open_ts
        FROM market_technicals
        WHERE symbol=?
        GROUP BY timeframe
        """,
        (symbol.upper(),),
    )
    newest_close: int | None = None
    shortest: int | None = None
    for row in cur.fetchall():
        tf = str(row[0] or "")
        open_ts = row[1]
        if open_ts is None or tf not in INTERVAL_MS:
            continue
        interval = int(INTERVAL_MS[tf])
        close_ms = int(open_ts) + interval
        if newest_close is None or close_ms > newest_close:
            newest_close = close_ms
        if shortest is None or interval < shortest:
            shortest = interval
    return newest_close, shortest


def range_since_entry(
    conn: sqlite3.Connection,
    symbol: str,
    *,
    entry_ts: int,
    until_ms: int | None = None,
) -> tuple[float | None, float | None]:
    if until_ms is None:
        cur = conn.execute(
            """
            SELECT MIN(low), MAX(high) FROM market_technicals
            WHERE symbol=? AND timestamp >= ?
            """,
            (symbol.upper(), int(entry_ts)),
        )
    else:
        cur = conn.execute(
            """
            SELECT MIN(low), MAX(high) FROM market_technicals
            WHERE symbol=? AND timestamp >= ? AND timestamp <= ?
            """,
            (symbol.upper(), int(entry_ts), int(until_ms)),
        )
    row = cur.fetchone()
    if row is None:
        return None, None
    lo, hi = row[0], row[1]
    return (None if lo is None else float(lo), None if hi is None else float(hi))


def load_latest_candle(conn: sqlite3.Connection, symbol: str, timeframe: str) -> dict | None:
    cur = conn.execute(
        """
        SELECT symbol, timestamp, timeframe, open, high, low, close, volume,
               atr_14, rsi_14, ema_20, ema_200
        FROM market_technicals
        WHERE symbol=? AND timeframe=?
        ORDER BY timestamp DESC
        LIMIT 1
        """,
        (symbol.upper(), timeframe),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def load_candle_at(
    conn: sqlite3.Connection,
    symbol: str,
    timeframe: str,
    timestamp: int,
) -> dict | None:
    """Single closed candle at exact timestamp (for confidence explainability)."""
    cur = conn.execute(
        """
        SELECT symbol, timestamp, timeframe, open, high, low, close, volume,
               atr_14, rsi_14, ema_20, ema_200
        FROM market_technicals
        WHERE symbol=? AND timeframe=? AND timestamp=?
        LIMIT 1
        """,
        (symbol.upper(), timeframe, int(timestamp)),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def load_recent_ohlcv(
    conn: sqlite3.Connection,
    symbol: str,
    timeframe: str,
    *,
    limit: int = 48,
) -> list[dict]:
    """Newest closed OHLC bars, oldest first. Cap 120. SQLite only (no live fetch)."""
    cap = max(1, min(int(limit), 120))
    cur = conn.execute(
        """
        SELECT timestamp, open, high, low, close, ema_20, ema_200
        FROM market_technicals
        WHERE symbol=? AND timeframe=?
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (symbol.upper(), timeframe, cap),
    )
    rows = [dict(row) for row in cur.fetchall()]
    rows.reverse()
    return rows


def load_candles_in_range(
    conn: sqlite3.Connection,
    symbol: str,
    timeframe: str,
    *,
    since_ms: int,
    until_ms: int,
) -> list[dict]:
    """Closed candles with indicators in [since_ms, until_ms], oldest first."""
    cur = conn.execute(
        """
        SELECT symbol, timestamp, timeframe, open, high, low, close, volume,
               atr_14, rsi_14, ema_20, ema_200
        FROM market_technicals
        WHERE symbol=? AND timeframe=?
          AND timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp ASC
        """,
        (symbol.upper(), timeframe, int(since_ms), int(until_ms)),
    )
    return [dict(row) for row in cur.fetchall()]


def upsert_analysis_output(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(
        """
        INSERT INTO analysis_output (
            analysis_id, timestamp, symbol, timeframe, regime_state, confidence_score,
            action, invalidation_price, size_pct_equity, thesis
        ) VALUES (
            :analysis_id, :timestamp, :symbol, :timeframe, :regime_state, :confidence_score,
            :action, :invalidation_price, :size_pct_equity, :thesis
        )
        ON CONFLICT(analysis_id) DO UPDATE SET
            timestamp=excluded.timestamp,
            symbol=excluded.symbol,
            timeframe=excluded.timeframe,
            regime_state=excluded.regime_state,
            confidence_score=excluded.confidence_score,
            action=excluded.action,
            invalidation_price=excluded.invalidation_price,
            size_pct_equity=excluded.size_pct_equity,
            thesis=excluded.thesis
        """,
        {
            "analysis_id": row["analysis_id"],
            "timestamp": row["timestamp"],
            "symbol": row["symbol"],
            "timeframe": row.get("timeframe") or "",
            "regime_state": row["regime_state"],
            "confidence_score": row["confidence_score"],
            "action": row["action"],
            "invalidation_price": row.get("invalidation_price"),
            "size_pct_equity": row["size_pct_equity"],
            "thesis": row.get("thesis"),
        },
    )
    conn.commit()


def _analysis_output_where(
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if symbol:
        clauses.append("symbol = ?")
        params.append(symbol.upper())
    if timeframe:
        clauses.append("timeframe = ?")
        params.append(timeframe)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def count_analysis_output(
    conn: sqlite3.Connection,
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
) -> int:
    """Count analysis_output rows matching optional filters."""
    where, params = _analysis_output_where(symbol=symbol, timeframe=timeframe)
    cur = conn.execute(
        f"SELECT COUNT(*) AS n FROM analysis_output {where}",
        params,
    )
    row = cur.fetchone()
    return int(row["n"] if row is not None else 0)


def list_analysis_output(
    conn: sqlite3.Connection,
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """Return latest analysis_output rows, newest first."""
    where, params = _analysis_output_where(symbol=symbol, timeframe=timeframe)
    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    params.extend([lim, off])
    cur = conn.execute(
        f"""
        SELECT analysis_id, timestamp, symbol, timeframe, regime_state,
               confidence_score, action, invalidation_price, size_pct_equity, thesis
        FROM analysis_output
        {where}
        ORDER BY timestamp DESC
        LIMIT ? OFFSET ?
        """,
        params,
    )
    return [dict(row) for row in cur.fetchall()]


_SQLITE_IN_CHUNK = 400


def _parse_order_id_json(raw: object) -> list[str]:
    if raw is None or raw == "":
        return []
    parsed: object = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if item is not None and str(item) != ""]


def _chunked(values: list[str], size: int = _SQLITE_IN_CHUNK) -> Iterator[list[str]]:
    for i in range(0, len(values), size):
        yield values[i : i + size]


def list_analysis_outcomes(
    conn: sqlite3.Connection,
    analysis_ids: list[str],
) -> dict[str, dict]:
    """Latest approval + fill counts keyed by analysis_id (empty ids omitted)."""
    ids = [str(item) for item in analysis_ids if item]
    if not ids:
        return {}
    unique = list(dict.fromkeys(ids))
    latest: dict[str, dict] = {}
    for chunk in _chunked(unique):
        placeholders = ",".join("?" * len(chunk))
        cur = conn.execute(
            f"""
            SELECT id, analysis_id, status, resolve_reason, resolved_at_ms,
                   paper_order_ids_json, created_at_ms
            FROM approval_queue
            WHERE analysis_id IN ({placeholders})
            ORDER BY COALESCE(resolved_at_ms, created_at_ms) DESC, created_at_ms DESC
            """,
            chunk,
        )
        for row in cur.fetchall():
            aid = str(row["analysis_id"] or "")
            if not aid or aid in latest:
                continue
            latest[aid] = dict(row)

    orders_by_aid: dict[str, list[dict]] = {aid: [] for aid in unique}
    orders_by_oid: dict[str, dict] = {}
    for chunk in _chunked(unique):
        placeholders = ",".join("?" * len(chunk))
        cur = conn.execute(
            f"""
            SELECT order_id, analysis_id, reason, approval_id
            FROM paper_orders
            WHERE analysis_id IN ({placeholders})
            """,
            chunk,
        )
        for row in cur.fetchall():
            rec = dict(row)
            aid = str(rec.get("analysis_id") or "")
            oid = str(rec.get("order_id") or "")
            if aid:
                orders_by_aid.setdefault(aid, []).append(rec)
            if oid:
                orders_by_oid[oid] = rec

    extra_oids: list[str] = []
    for queued_row in latest.values():
        extra_oids.extend(_parse_order_id_json(queued_row.get("paper_order_ids_json")))
    missing = [oid for oid in dict.fromkeys(extra_oids) if oid and oid not in orders_by_oid]
    for chunk in _chunked(missing):
        placeholders = ",".join("?" * len(chunk))
        cur = conn.execute(
            f"""
            SELECT order_id, analysis_id, reason, approval_id
            FROM paper_orders
            WHERE order_id IN ({placeholders})
            """,
            chunk,
        )
        for row in cur.fetchall():
            rec = dict(row)
            oid = str(rec.get("order_id") or "")
            if oid:
                orders_by_oid[oid] = rec

    out: dict[str, dict] = {}
    for aid in unique:
        approval_row: dict | None = latest.get(aid)
        json_ids = _parse_order_id_json(approval_row.get("paper_order_ids_json") if approval_row else None)
        if json_ids:
            fills = len(json_ids)
            fill_reasons = [
                str(orders_by_oid[oid].get("reason") or "")
                for oid in json_ids
                if oid in orders_by_oid and orders_by_oid[oid].get("reason")
            ]
        else:
            by_aid = orders_by_aid.get(aid) or []
            fills = len(by_aid)
            fill_reasons = [str(row.get("reason") or "") for row in by_aid if row.get("reason")]
        out[aid] = {
            "approval_id": approval_row.get("id") if approval_row else None,
            "approval_status": approval_row.get("status") if approval_row else None,
            "resolve_reason": approval_row.get("resolve_reason") if approval_row else None,
            "resolved_at_ms": approval_row.get("resolved_at_ms") if approval_row else None,
            "paper_order_ids_json": approval_row.get("paper_order_ids_json") if approval_row else None,
            "fills": fills,
            "fill_reasons": fill_reasons,
        }
    return out


def iter_analysis_outcome_facts(
    conn: sqlite3.Connection,
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
) -> list[dict]:
    """Action + latest approval/fill facts for every matching analysis_output row."""
    where, params = _analysis_output_where(symbol=symbol, timeframe=timeframe)
    cur = conn.execute(
        f"SELECT analysis_id, action FROM analysis_output {where}",
        params,
    )
    rows = [dict(row) for row in cur.fetchall()]
    outcomes = list_analysis_outcomes(conn, [str(row["analysis_id"]) for row in rows])
    facts: list[dict] = []
    for row in rows:
        aid = str(row.get("analysis_id") or "")
        o = outcomes.get(aid) or {}
        approval = None
        if o.get("approval_id"):
            approval = {
                "id": o.get("approval_id"),
                "status": o.get("approval_status"),
                "resolve_reason": o.get("resolve_reason"),
                "resolved_at_ms": o.get("resolved_at_ms"),
            }
        facts.append(
            {
                "analysis_id": aid,
                "action": row.get("action"),
                "approval": approval,
                "fills": int(o.get("fills") or 0),
                "fill_reasons": list(o.get("fill_reasons") or []),
            }
        )
    return facts


STARTING_PAPER_EQUITY = 10_000.0


def reset_paper_ledger(conn: sqlite3.Connection, *, starting_equity: float = STARTING_PAPER_EQUITY) -> None:
    """Wipe paper fills/positions and reset cash/equity (for isolated backtests)."""
    conn.execute("DELETE FROM paper_orders")
    conn.execute("DELETE FROM paper_positions")
    start = float(starting_equity)
    for key, value in (
        ("starting_equity", start),
        ("cash", start),
        ("equity", start),
    ):
        conn.execute(
            """
            INSERT INTO paper_account (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )
    conn.commit()


def ensure_paper_account(
    conn: sqlite3.Connection, *, starting_equity: float = STARTING_PAPER_EQUITY
) -> dict[str, float]:
    """Ensure paper_account keys exist; return cash/equity/starting_equity."""
    row = conn.execute("SELECT value FROM paper_account WHERE key='starting_equity'").fetchone()
    if row is None:
        conn.executemany(
            "INSERT INTO paper_account (key, value) VALUES (?, ?)",
            [
                ("starting_equity", float(starting_equity)),
                ("cash", float(starting_equity)),
                ("equity", float(starting_equity)),
            ],
        )
        conn.commit()
    return get_paper_account(conn)


def get_paper_account(conn: sqlite3.Connection) -> dict[str, float]:
    rows = conn.execute("SELECT key, value FROM paper_account").fetchall()
    data = {str(r[0]): float(r[1]) for r in rows}
    return {
        "starting_equity": data.get("starting_equity", STARTING_PAPER_EQUITY),
        "cash": data.get("cash", STARTING_PAPER_EQUITY),
        "equity": data.get("equity", STARTING_PAPER_EQUITY),
    }


def set_paper_account_value(conn: sqlite3.Connection, key: str, value: float) -> None:
    conn.execute(
        """
        INSERT INTO paper_account (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (key, float(value)),
    )


def insert_paper_order(conn: sqlite3.Connection, row: dict) -> None:
    payload = dict(row)
    payload.setdefault("fee_bps", None)
    payload.setdefault("approval_id", None)
    payload.setdefault("decision_source", None)
    payload.setdefault("initial_stop_price", None)
    conn.execute(
        """
        INSERT INTO paper_orders (
            order_id, ts, symbol, timeframe, side, qty, price,
            fee_usd, fee_bps, slip_bps, analysis_id, reason,
            approval_id, decision_source, initial_stop_price
        ) VALUES (
            :order_id, :ts, :symbol, :timeframe, :side, :qty, :price,
            :fee_usd, :fee_bps, :slip_bps, :analysis_id, :reason,
            :approval_id, :decision_source, :initial_stop_price
        )
        """,
        payload,
    )


def upsert_paper_position(conn: sqlite3.Connection, row: dict) -> None:
    payload = dict(row)
    payload.setdefault("stop_price", None)
    payload.setdefault("stop_source", None)
    payload.setdefault("approval_id", None)
    payload.setdefault("initial_stop_price", payload.get("stop_price"))
    payload.setdefault("stop_moved_ts", None)
    conn.execute(
        """
        INSERT INTO paper_positions (
            symbol, side, qty, entry_price, entry_ts, unrealized_pnl, realized_pnl,
            stop_price, stop_source, approval_id, initial_stop_price, stop_moved_ts
        ) VALUES (
            :symbol, :side, :qty, :entry_price, :entry_ts, :unrealized_pnl, :realized_pnl,
            :stop_price, :stop_source, :approval_id, :initial_stop_price, :stop_moved_ts
        )
        ON CONFLICT(symbol) DO UPDATE SET
            side=excluded.side,
            qty=excluded.qty,
            entry_price=excluded.entry_price,
            entry_ts=excluded.entry_ts,
            unrealized_pnl=excluded.unrealized_pnl,
            realized_pnl=excluded.realized_pnl,
            stop_price=excluded.stop_price,
            stop_source=excluded.stop_source,
            approval_id=excluded.approval_id,
            initial_stop_price=excluded.initial_stop_price,
            stop_moved_ts=excluded.stop_moved_ts
        """,
        payload,
    )


def delete_paper_position(conn: sqlite3.Connection, symbol: str) -> None:
    conn.execute("DELETE FROM paper_positions WHERE symbol=?", (symbol.upper(),))


def get_paper_position(conn: sqlite3.Connection, symbol: str) -> dict | None:
    cur = conn.execute(
        """
        SELECT symbol, side, qty, entry_price, entry_ts, unrealized_pnl, realized_pnl,
               stop_price, stop_source, approval_id, initial_stop_price, stop_moved_ts
        FROM paper_positions WHERE symbol=?
        """,
        (symbol.upper(),),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def list_paper_positions(conn: sqlite3.Connection) -> list[dict]:
    cur = conn.execute(
        """
        SELECT symbol, side, qty, entry_price, entry_ts, unrealized_pnl, realized_pnl,
               stop_price, stop_source, approval_id, initial_stop_price, stop_moved_ts
        FROM paper_positions
        ORDER BY symbol
        """
    )
    return [dict(row) for row in cur.fetchall()]


def list_paper_orders(conn: sqlite3.Connection, *, limit: int = 50) -> list[dict]:
    lim = max(1, min(int(limit), 500))
    cur = conn.execute(
        """
        SELECT order_id, ts, symbol, timeframe, side, qty, price,
               fee_usd, fee_bps, slip_bps, analysis_id, reason,
               approval_id, decision_source, initial_stop_price
        FROM paper_orders
        ORDER BY ts DESC
        LIMIT ?
        """,
        (lim,),
    )
    return [dict(row) for row in cur.fetchall()]


def list_paper_orders_asc(conn: sqlite3.Connection) -> list[dict]:
    """All paper fills oldest-first (for round-trip reconstruction)."""
    cur = conn.execute(
        """
        SELECT order_id, ts, symbol, timeframe, side, qty, price,
               fee_usd, fee_bps, slip_bps, analysis_id, reason,
               approval_id, decision_source, initial_stop_price
        FROM paper_orders
        ORDER BY ts ASC, order_id ASC
        """
    )
    return [dict(row) for row in cur.fetchall()]


def upsert_paper_decision_outcome(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(
        """
        INSERT INTO paper_decision_outcomes (
            approval_id, open_order_id, close_order_id, symbol, side,
            pnl_usd, r_multiple, return_on_notional, hold_ms, decision_source,
            prompt_version, closed_at_ms
        ) VALUES (
            :approval_id, :open_order_id, :close_order_id, :symbol, :side,
            :pnl_usd, :r_multiple, :return_on_notional, :hold_ms, :decision_source,
            :prompt_version, :closed_at_ms
        )
        ON CONFLICT(open_order_id, close_order_id) DO UPDATE SET
            approval_id=excluded.approval_id,
            symbol=excluded.symbol,
            side=excluded.side,
            pnl_usd=excluded.pnl_usd,
            r_multiple=excluded.r_multiple,
            return_on_notional=excluded.return_on_notional,
            hold_ms=excluded.hold_ms,
            decision_source=excluded.decision_source,
            prompt_version=excluded.prompt_version,
            closed_at_ms=excluded.closed_at_ms
        """,
        {
            "approval_id": row.get("approval_id"),
            "open_order_id": str(row["open_order_id"]),
            "close_order_id": str(row["close_order_id"]),
            "symbol": str(row["symbol"]).upper(),
            "side": str(row["side"]),
            "pnl_usd": float(row["pnl_usd"]),
            "r_multiple": row.get("r_multiple"),
            "return_on_notional": row.get("return_on_notional"),
            "hold_ms": row.get("hold_ms"),
            "decision_source": str(row.get("decision_source") or "unknown"),
            "prompt_version": row.get("prompt_version"),
            "closed_at_ms": int(row["closed_at_ms"]),
        },
    )


def insert_paper_auto_run(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(
        """
        INSERT INTO paper_auto_runs (
            at_ms, model, prompt_version, ok, skipped, reason, processed,
            approved_n, rejected_n, deferred_n, apply_failed_n, duration_s, payload_json
        ) VALUES (
            :at_ms, :model, :prompt_version, :ok, :skipped, :reason, :processed,
            :approved_n, :rejected_n, :deferred_n, :apply_failed_n, :duration_s, :payload_json
        )
        """,
        {
            "at_ms": int(row["at_ms"]),
            "model": row.get("model"),
            "prompt_version": row.get("prompt_version"),
            "ok": 1 if row.get("ok") else 0,
            "skipped": 1 if row.get("skipped") else 0,
            "reason": row.get("reason"),
            "processed": row.get("processed"),
            "approved_n": row.get("approved_n"),
            "rejected_n": row.get("rejected_n"),
            "deferred_n": row.get("deferred_n"),
            "apply_failed_n": row.get("apply_failed_n"),
            "duration_s": row.get("duration_s"),
            "payload_json": row.get("payload_json"),
        },
    )
    conn.commit()


def list_paper_decision_outcomes(
    conn: sqlite3.Connection,
    *,
    since_ms: int | None = None,
    limit: int = 500,
) -> list[dict]:
    lim = max(1, min(int(limit), 5_000))
    if since_ms is None:
        cur = conn.execute(
            """
            SELECT id, approval_id, open_order_id, close_order_id, symbol, side,
                   pnl_usd, r_multiple, return_on_notional, hold_ms, decision_source,
                   prompt_version, closed_at_ms
            FROM paper_decision_outcomes
            ORDER BY closed_at_ms DESC
            LIMIT ?
            """,
            (lim,),
        )
    else:
        cur = conn.execute(
            """
            SELECT id, approval_id, open_order_id, close_order_id, symbol, side,
                   pnl_usd, r_multiple, return_on_notional, hold_ms, decision_source,
                   prompt_version, closed_at_ms
            FROM paper_decision_outcomes
            WHERE closed_at_ms >= ?
            ORDER BY closed_at_ms DESC
            LIMIT ?
            """,
            (int(since_ms), lim),
        )
    return [dict(row) for row in cur.fetchall()]


def load_latest_analysis(conn: sqlite3.Connection, symbol: str, timeframe: str) -> dict | None:
    cur = conn.execute(
        """
        SELECT analysis_id, timestamp, symbol, timeframe, regime_state,
               confidence_score, action, invalidation_price, size_pct_equity, thesis
        FROM analysis_output
        WHERE symbol=? AND timeframe=?
        ORDER BY timestamp DESC
        LIMIT 1
        """,
        (symbol.upper(), timeframe),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def load_analysis_available_at(
    conn: sqlite3.Connection,
    symbol: str,
    timeframe: str,
    *,
    asof_ms: int,
    lag_ms: int,
) -> dict | None:
    """Newest analysis row that would have been published by asof_ms.

    Analysis rows store the bar OPEN time. A 4h row becomes available about
    lag_ms after that open (bar close + one hour for a 4h bar when lag_ms is 5h).
    """
    cur = conn.execute(
        """
        SELECT analysis_id, timestamp, symbol, timeframe, regime_state,
               confidence_score, action, invalidation_price, size_pct_equity, thesis
        FROM analysis_output
        WHERE symbol=? AND timeframe=?
          AND timestamp + ? <= ?
        ORDER BY timestamp DESC
        LIMIT 1
        """,
        (symbol.upper(), timeframe, int(lag_ms), int(asof_ms)),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def upsert_performance_risk_metrics(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(
        """
        INSERT INTO performance_risk_metrics (
            strategy_id, timestamp, expected_value_ev, sharpe_ratio, sortino_ratio,
            max_drawdown_pct, daily_pnl_usd, regime_state, confidence_score
        ) VALUES (
            :strategy_id, :timestamp, :expected_value_ev, :sharpe_ratio, :sortino_ratio,
            :max_drawdown_pct, :daily_pnl_usd, :regime_state, :confidence_score
        )
        ON CONFLICT(strategy_id, timestamp) DO UPDATE SET
            expected_value_ev=excluded.expected_value_ev,
            sharpe_ratio=excluded.sharpe_ratio,
            sortino_ratio=excluded.sortino_ratio,
            max_drawdown_pct=excluded.max_drawdown_pct,
            daily_pnl_usd=excluded.daily_pnl_usd,
            regime_state=excluded.regime_state,
            confidence_score=excluded.confidence_score
        """,
        row,
    )


def record_membership(
    conn: sqlite3.Connection,
    *,
    universe_id: str,
    symbol: str,
    asset_class: str,
    listed_at: int,
    delisted_at: int | None = None,
) -> int:
    """Insert one membership interval; return 1 if new, 0 if already present."""
    existing = conn.execute(
        "SELECT 1 FROM universe_membership WHERE universe_id=? AND symbol=? AND listed_at=?",
        (universe_id, symbol.upper(), listed_at),
    ).fetchone()
    if existing is not None:
        return 0
    conn.execute(
        """
        INSERT INTO universe_membership (
            universe_id, symbol, asset_class, listed_at, delisted_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (universe_id, symbol.upper(), asset_class, listed_at, delisted_at),
    )
    conn.commit()
    return 1


def universe_as_of(conn: sqlite3.Connection, universe_id: str, as_of_ms: int) -> list[str]:
    """Symbols eligible in `universe_id` at knowledge/event cutoff `as_of_ms`."""
    cur = conn.execute(
        """
        SELECT symbol FROM universe_membership
        WHERE universe_id=?
          AND listed_at <= ?
          AND (delisted_at IS NULL OR delisted_at > ?)
        ORDER BY symbol
        """,
        (universe_id, as_of_ms, as_of_ms),
    )
    return [str(row[0]) for row in cur.fetchall()]


def list_universe_memberships(
    conn: sqlite3.Connection,
    universe_id: str | None = None,
) -> list[dict[str, Any]]:
    """List memberships from universe_membership, optionally filtered by universe_id."""
    if universe_id:
        cur = conn.execute(
            """
            SELECT universe_id, symbol, asset_class, listed_at, delisted_at
            FROM universe_membership
            WHERE universe_id=?
            ORDER BY symbol
            """,
            (universe_id,),
        )
    else:
        cur = conn.execute(
            """
            SELECT universe_id, symbol, asset_class, listed_at, delisted_at
            FROM universe_membership
            ORDER BY universe_id, symbol
            """
        )
    return [
        {
            "universe_id": str(r[0]),
            "symbol": str(r[1]),
            "asset_class": str(r[2]),
            "listed_at": int(r[3]),
            "delisted_at": int(r[4]) if r[4] is not None else None,
        }
        for r in cur.fetchall()
    ]


def _open_membership(conn: sqlite3.Connection, universe_id: str, symbol: str, now_ms: int) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM universe_membership
        WHERE universe_id=? AND symbol=? AND listed_at <= ?
          AND (delisted_at IS NULL OR delisted_at > ?)
        """,
        (universe_id, symbol, now_ms, now_ms),
    ).fetchone()
    return row is not None


def add_universe_symbol(
    conn: sqlite3.Connection,
    *,
    universe_id: str,
    symbol: str,
    asset_class: str = "crypto",
    listed_at: int = 1_609_459_200_000,
    now_ms: int | None = None,
) -> bool:
    """Add a symbol to a universe without rewriting its point-in-time history.

    First membership ever: one interval from `listed_at` (the conservative lower bound the
    named universes use). Re-adding after a removal: a new interval from now, so replays
    over the gap still see the symbol as out of the universe. Already active: no-op.
    """
    sym = symbol.strip().upper()
    if not sym:
        return False
    ts = int(now_ms if now_ms is not None else time.time() * 1000)
    if _open_membership(conn, universe_id, sym, ts):
        return True
    has_history = (
        conn.execute(
            "SELECT 1 FROM universe_membership WHERE universe_id=? AND symbol=?",
            (universe_id, sym),
        ).fetchone()
        is not None
    )
    start = ts if has_history else min(listed_at, ts)
    conn.execute(
        """
        INSERT OR IGNORE INTO universe_membership
            (universe_id, symbol, asset_class, listed_at, delisted_at)
        VALUES (?, ?, ?, ?, NULL)
        """,
        (universe_id, sym, asset_class, start),
    )
    conn.commit()
    return True


def remove_universe_symbol(
    conn: sqlite3.Connection,
    *,
    universe_id: str,
    symbol: str,
    now_ms: int | None = None,
) -> bool:
    """Close the symbol's open membership at now (delisted_at), keeping history.

    Hard-deleting rows rewrote point-in-time history and let seeding re-insert the
    interval on the next read, so the symbol came straight back.
    """
    sym = symbol.strip().upper()
    if not sym:
        return False
    ts = int(now_ms if now_ms is not None else time.time() * 1000)
    cur = conn.execute(
        """
        UPDATE universe_membership SET delisted_at=?
        WHERE universe_id=? AND symbol=? AND listed_at <= ?
          AND (delisted_at IS NULL OR delisted_at > ?)
        """,
        (ts, universe_id, sym, ts, ts),
    )
    conn.commit()
    return cur.rowcount > 0


def reset_universe_members(
    conn: sqlite3.Connection,
    *,
    universe_id: str,
    members: list[tuple[str, str]],
    now_ms: int | None = None,
) -> dict[str, list[str]]:
    """Make `members` the active set of `universe_id` from now on.

    Active symbols not in `members` are closed (delisted_at=now); missing members are
    added via add_universe_symbol. History is never deleted.
    """
    ts = int(now_ms if now_ms is not None else time.time() * 1000)
    wanted = {sym.upper(): asset_class for sym, asset_class in members}
    removed: list[str] = []
    added: list[str] = []
    for sym in universe_as_of(conn, universe_id, ts):
        if sym not in wanted and remove_universe_symbol(conn, universe_id=universe_id, symbol=sym, now_ms=ts):
            removed.append(sym)
    for sym, asset_class in wanted.items():
        if not _open_membership(conn, universe_id, sym, ts):
            add_universe_symbol(conn, universe_id=universe_id, symbol=sym, asset_class=asset_class, now_ms=ts)
            added.append(sym)
    return {"removed": removed, "added": added}


def list_all_known_symbols(conn: sqlite3.Connection) -> list[str]:
    """Union of symbols present in universe_membership and market_technicals."""
    cur = conn.execute(
        """
        SELECT DISTINCT symbol FROM universe_membership
        UNION
        SELECT DISTINCT symbol FROM market_technicals
        ORDER BY symbol
        """
    )
    return [str(r[0]) for r in cur.fetchall()]


_APPROVAL_COLUMNS = """
    id, created_at_ms, expires_at_ms, symbol, timeframe, analysis_id,
    action, regime_state, confidence_score, size_pct_equity, invalidation_price, status,
    resolved_at_ms, resolve_reason, paper_order_ids_json
"""


def get_approval(conn: sqlite3.Connection, approval_id: str) -> dict | None:
    cur = conn.execute(
        f"""
        SELECT {_APPROVAL_COLUMNS}
        FROM approval_queue
        WHERE id = ?
        """,
        (approval_id,),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def list_approvals(
    conn: sqlite3.Connection,
    *,
    status: str | None = "pending",
    limit: int = 50,
) -> list[dict]:
    lim = max(1, min(int(limit), 500))
    if status is None:
        cur = conn.execute(
            f"""
            SELECT {_APPROVAL_COLUMNS}
            FROM approval_queue
            ORDER BY created_at_ms DESC
            LIMIT ?
            """,
            (lim,),
        )
    else:
        cur = conn.execute(
            f"""
            SELECT {_APPROVAL_COLUMNS}
            FROM approval_queue
            WHERE status = ?
            ORDER BY created_at_ms DESC
            LIMIT ?
            """,
            (status, lim),
        )
    return [dict(row) for row in cur.fetchall()]


def upsert_pending_approval(conn: sqlite3.Connection, row: dict) -> dict:
    symbol = str(row["symbol"]).upper()
    timeframe = str(row["timeframe"])
    existing = conn.execute(
        """
        SELECT id FROM approval_queue
        WHERE symbol = ? AND timeframe = ? AND status = 'pending'
        LIMIT 1
        """,
        (symbol, timeframe),
    ).fetchone()
    approval_id = existing["id"] if existing else str(row["id"])
    payload = {
        "id": approval_id,
        "created_at_ms": int(row["created_at_ms"]),
        "expires_at_ms": int(row["expires_at_ms"]),
        "symbol": symbol,
        "timeframe": timeframe,
        "analysis_id": row.get("analysis_id"),
        "action": str(row["action"]),
        "regime_state": row.get("regime_state"),
        "confidence_score": row.get("confidence_score"),
        "size_pct_equity": row.get("size_pct_equity"),
        "invalidation_price": row.get("invalidation_price"),
    }
    try:
        conn.execute(
            """
            INSERT INTO approval_queue (
                id, created_at_ms, expires_at_ms, symbol, timeframe, analysis_id,
                action, regime_state, confidence_score, size_pct_equity, invalidation_price, status,
                resolved_at_ms, resolve_reason, paper_order_ids_json
            ) VALUES (
                :id, :created_at_ms, :expires_at_ms, :symbol, :timeframe, :analysis_id,
                :action, :regime_state, :confidence_score, :size_pct_equity, :invalidation_price, 'pending',
                NULL, NULL, NULL
            )
            ON CONFLICT(id) DO UPDATE SET
                created_at_ms=excluded.created_at_ms,
                expires_at_ms=excluded.expires_at_ms,
                analysis_id=excluded.analysis_id,
                action=excluded.action,
                regime_state=excluded.regime_state,
                confidence_score=excluded.confidence_score,
                size_pct_equity=excluded.size_pct_equity,
                invalidation_price=excluded.invalidation_price,
                status='pending',
                resolved_at_ms=NULL,
                resolve_reason=NULL,
                paper_order_ids_json=NULL
            """,
            payload,
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        existing = conn.execute(
            """
            SELECT id FROM approval_queue
            WHERE symbol = ? AND timeframe = ? AND status = 'pending'
            LIMIT 1
            """,
            (symbol, timeframe),
        ).fetchone()
        if existing is None:
            raise
        approval_id = existing["id"]
        conn.execute(
            """
            UPDATE approval_queue SET
                created_at_ms=:created_at_ms,
                expires_at_ms=:expires_at_ms,
                analysis_id=:analysis_id,
                action=:action,
                regime_state=:regime_state,
                confidence_score=:confidence_score,
                size_pct_equity=:size_pct_equity,
                invalidation_price=:invalidation_price,
                status='pending',
                resolved_at_ms=NULL,
                resolve_reason=NULL,
                paper_order_ids_json=NULL
            WHERE id = :id
            """,
            {**payload, "id": approval_id},
        )
        conn.commit()
    return dict(get_approval(conn, approval_id) or {})


def claim_approval_for_fill(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    now_ms: int,
    resolve_reason: str = "paper_fill",
    expected_analysis_id: str | None = None,
    commit: bool = True,
) -> dict | None:
    """Atomically claim a pending, unexpired row before paper or live fill."""
    ts = int(now_ms)
    sql = """
        UPDATE approval_queue SET
            status = 'approved',
            resolved_at_ms = ?,
            resolve_reason = ?
        WHERE id = ? AND status = 'pending' AND expires_at_ms > ?
        """
    params: list[Any] = [ts, resolve_reason, approval_id, ts]
    if expected_analysis_id is not None:
        # Guards the auto path: the row must still be the exact analysis that was reviewed.
        sql += " AND analysis_id = ?"
        params.append(expected_analysis_id)
    cur = conn.execute(sql, params)
    _commit(conn, commit=commit)
    if cur.rowcount == 0:
        return None
    row = get_approval(conn, approval_id)
    return dict(row) if row is not None else None


def set_approval_paper_order_ids(
    conn: sqlite3.Connection,
    approval_id: str,
    paper_order_ids_json: str | None,
    *,
    commit: bool = True,
) -> dict | None:
    conn.execute(
        """
        UPDATE approval_queue SET paper_order_ids_json = ?
        WHERE id = ?
        """,
        (paper_order_ids_json, approval_id),
    )
    _commit(conn, commit=commit)
    row = get_approval(conn, approval_id)
    return dict(row) if row is not None else None


def mark_approval_failed(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    resolve_reason: str,
    resolved_at_ms: int,
) -> dict | None:
    conn.execute(
        """
        UPDATE approval_queue SET
            status = 'failed',
            resolve_reason = ?,
            resolved_at_ms = ?
        WHERE id = ?
        """,
        (resolve_reason, int(resolved_at_ms), approval_id),
    )
    conn.commit()
    row = get_approval(conn, approval_id)
    return dict(row) if row is not None else None


def set_position_stop(
    conn: sqlite3.Connection,
    symbol: str,
    *,
    stop_price: float,
    stop_source: str,
    moved_ts: int | None = None,
    commit: bool = True,
) -> None:
    conn.execute(
        """
        UPDATE paper_positions
        SET stop_price = ?, stop_source = ?, stop_moved_ts = COALESCE(?, stop_moved_ts)
        WHERE symbol = ?
        """,
        (float(stop_price), stop_source, None if moved_ts is None else int(moved_ts), symbol.upper()),
    )
    _commit(conn, commit=commit)


def insert_equity_snapshot(
    conn: sqlite3.Connection,
    *,
    ts: int,
    equity: float,
    cash: float,
    source: str,
    commit: bool = True,
) -> None:
    conn.execute(
        """
        INSERT INTO paper_equity_snapshots (ts, equity, cash, source)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(ts) DO UPDATE SET
            equity=excluded.equity,
            cash=excluded.cash,
            source=excluded.source
        """,
        (int(ts), float(equity), float(cash), source),
    )
    _commit(conn, commit=commit)


def day_open_equity(conn: sqlite3.Connection, day_start_ms: int) -> float | None:
    cur = conn.execute(
        """
        SELECT equity FROM paper_equity_snapshots
        WHERE ts >= ?
        ORDER BY ts ASC
        LIMIT 1
        """,
        (int(day_start_ms),),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return float(row[0])


def cancel_pending_approvals(conn: sqlite3.Connection, *, reason: str, ts: int, commit: bool = True) -> int:
    cur = conn.execute(
        """
        UPDATE approval_queue SET
            status = 'rejected',
            resolve_reason = ?,
            resolved_at_ms = ?
        WHERE status = 'pending'
        """,
        (reason, int(ts)),
    )
    _commit(conn, commit=commit)
    return int(cur.rowcount)


def resolve_approval(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    status: str,
    resolve_reason: str | None = None,
    paper_order_ids_json: str | None = None,
    resolved_at_ms: int | None = None,
) -> dict | None:
    resolved = int(resolved_at_ms) if resolved_at_ms is not None else int(time.time() * 1000)
    cur = conn.execute(
        """
        UPDATE approval_queue SET
            status = ?,
            resolve_reason = ?,
            paper_order_ids_json = ?,
            resolved_at_ms = ?
        WHERE id = ? AND status = 'pending'
        """,
        (status, resolve_reason, paper_order_ids_json, resolved, approval_id),
    )
    conn.commit()
    if cur.rowcount == 0:
        return None
    row = get_approval(conn, approval_id)
    return dict(row) if row is not None else None


def expire_pending_approvals(conn: sqlite3.Connection, *, now_ms: int) -> int:
    cur = conn.execute(
        """
        UPDATE approval_queue SET
            status = 'timed_out',
            resolved_at_ms = ?
        WHERE status = 'pending' AND expires_at_ms <= ?
        """,
        (int(now_ms), int(now_ms)),
    )
    conn.commit()
    return int(cur.rowcount)


def list_expired_pending_approvals(conn: sqlite3.Connection, *, now_ms: int) -> list[dict]:
    cur = conn.execute(
        f"""
        SELECT {_APPROVAL_COLUMNS}
        FROM approval_queue
        WHERE status = 'pending' AND expires_at_ms <= ?
        ORDER BY expires_at_ms ASC
        """,
        (int(now_ms),),
    )
    return [dict(row) for row in cur.fetchall()]


def set_approval_resolve_reason(
    conn: sqlite3.Connection,
    approval_id: str,
    reason: str,
    *,
    resolved_at_ms: int | None = None,
    commit: bool = True,
) -> dict | None:
    """Overwrite resolve_reason only. With resolved_at_ms, only when the row was resolved at exactly that instant (same run)."""
    if resolved_at_ms is not None:
        cur = conn.execute(
            "UPDATE approval_queue SET resolve_reason = ? WHERE id = ? AND resolved_at_ms = ?",
            (reason, approval_id, int(resolved_at_ms)),
        )
        _commit(conn, commit=commit)
        if cur.rowcount == 0:
            return None
        return get_approval(conn, approval_id)
    conn.execute(
        "UPDATE approval_queue SET resolve_reason = ? WHERE id = ?",
        (reason, approval_id),
    )
    _commit(conn, commit=commit)
    return get_approval(conn, approval_id)


def get_analysis_output(conn: sqlite3.Connection, analysis_id: str) -> dict | None:
    cur = conn.execute(
        """
        SELECT analysis_id, timestamp, symbol, timeframe, regime_state,
               confidence_score, action, invalidation_price, size_pct_equity, thesis
        FROM analysis_output
        WHERE analysis_id = ?
        """,
        (analysis_id,),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


_LLM_REVIEW_COLUMNS = "approval_id, model, decision, reason, brief_hash, created_at_ms"


def insert_llm_review(conn: sqlite3.Connection, row: dict) -> dict:
    """Append one LLM decision for an approval; returns the stored row."""
    conn.execute(
        f"""
        INSERT INTO approval_llm_reviews ({_LLM_REVIEW_COLUMNS})
        VALUES (:approval_id, :model, :decision, :reason, :brief_hash, :created_at_ms)
        """,
        {
            "approval_id": str(row["approval_id"]),
            "model": str(row["model"]),
            "decision": str(row["decision"]),
            "reason": row.get("reason"),
            "brief_hash": row.get("brief_hash"),
            "created_at_ms": int(row["created_at_ms"]),
        },
    )
    conn.commit()
    latest = get_latest_llm_review(conn, str(row["approval_id"]))
    if latest is None:
        raise RuntimeError("approval_llm_reviews insert did not persist")
    return latest


def get_latest_llm_review(conn: sqlite3.Connection, approval_id: str) -> dict | None:
    cur = conn.execute(
        f"""
        SELECT {_LLM_REVIEW_COLUMNS}
        FROM approval_llm_reviews
        WHERE approval_id = ?
        ORDER BY created_at_ms DESC, id DESC
        LIMIT 1
        """,
        (approval_id,),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


_LIVE_ORDER_COLUMNS = (
    "id, created_at_ms, approval_id, venue, symbol, side, order_type, "
    "requested_qty, requested_notional_usd, status, venue_order_id, "
    "venue_response_json, error, kill_switch_clear, caps_ok, realized_pnl_usd, "
    "client_order_id, venue_status, executed_qty, cummulative_quote_qty, "
    "fills_count, reconciled_at_ms"
)
LIVE_ORDER_OPEN_STATUSES = ("submitted", "partially_filled")


def insert_live_order(conn: sqlite3.Connection, row: dict) -> dict:
    """Insert one live order audit row. Returns the stored dict."""
    conn.execute(
        """
        INSERT INTO live_orders (
            id, created_at_ms, approval_id, venue, symbol, side, order_type,
            requested_qty, requested_notional_usd, status, venue_order_id,
            venue_response_json, error, kill_switch_clear, caps_ok, realized_pnl_usd,
            client_order_id, venue_status, executed_qty, cummulative_quote_qty,
            fills_count, reconciled_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["id"],
            int(row["created_at_ms"]),
            row.get("approval_id"),
            row["venue"],
            row["symbol"],
            row["side"],
            row["order_type"],
            row.get("requested_qty"),
            row.get("requested_notional_usd"),
            row["status"],
            row.get("venue_order_id"),
            row.get("venue_response_json"),
            row.get("error"),
            int(row.get("kill_switch_clear", 0)),
            int(row.get("caps_ok", 0)),
            row.get("realized_pnl_usd"),
            row.get("client_order_id"),
            row.get("venue_status"),
            row.get("executed_qty"),
            row.get("cummulative_quote_qty"),
            row.get("fills_count"),
            row.get("reconciled_at_ms"),
        ),
    )
    conn.commit()
    return get_live_order(conn, row["id"]) or dict(row)


def get_live_order(conn: sqlite3.Connection, order_id: str) -> dict | None:
    cur = conn.execute(
        f"SELECT {_LIVE_ORDER_COLUMNS} FROM live_orders WHERE id = ?",
        (order_id,),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def get_live_order_by_client_id(conn: sqlite3.Connection, client_order_id: str) -> dict | None:
    """Latest live order row carrying this venue client order id (idempotency lookup)."""
    cur = conn.execute(
        f"""
        SELECT {_LIVE_ORDER_COLUMNS} FROM live_orders
        WHERE client_order_id = ?
        ORDER BY created_at_ms DESC
        LIMIT 1
        """,
        (client_order_id,),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def list_live_orders_open(conn: sqlite3.Connection, *, limit: int = 200) -> list[dict]:
    """Live orders not yet terminal on the venue (need reconciliation)."""
    placeholders = ",".join("?" for _ in LIVE_ORDER_OPEN_STATUSES)
    cur = conn.execute(
        f"""
        SELECT {_LIVE_ORDER_COLUMNS} FROM live_orders
        WHERE status IN ({placeholders}) AND client_order_id IS NOT NULL
        ORDER BY created_at_ms ASC
        LIMIT ?
        """,
        (*LIVE_ORDER_OPEN_STATUSES, max(1, min(int(limit), 1000))),
    )
    return [dict(row) for row in cur.fetchall()]


def live_spot_inventory(
    conn: sqlite3.Connection,
    symbol: str,
    *,
    exclude_id: str | None = None,
) -> tuple[float, float]:
    """Net filled base qty and average entry from live fills (BUY minus SELL)."""
    if exclude_id:
        rows = conn.execute(
            """
            SELECT side, executed_qty, cummulative_quote_qty
            FROM live_orders
            WHERE symbol = ?
              AND id != ?
              AND executed_qty IS NOT NULL
              AND executed_qty > 0
            ORDER BY created_at_ms ASC
            """,
            (symbol.upper(), exclude_id),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT side, executed_qty, cummulative_quote_qty
            FROM live_orders
            WHERE symbol = ?
              AND executed_qty IS NOT NULL
              AND executed_qty > 0
            ORDER BY created_at_ms ASC
            """,
            (symbol.upper(),),
        ).fetchall()
    qty = 0.0
    cost = 0.0
    for row in rows:
        filled = float(row["executed_qty"] or 0)
        quote = float(row["cummulative_quote_qty"] or 0)
        if str(row["side"]).upper() == "BUY":
            qty += filled
            cost += quote
            continue
        if qty <= 0:
            continue
        avg = cost / qty
        sold = min(filled, qty)
        cost -= avg * sold
        qty -= sold
    avg_entry = (cost / qty) if qty > 0 else 0.0
    return qty, avg_entry


def list_live_symbols(conn: sqlite3.Connection) -> list[str]:
    """Symbols with at least one live fill (candidates for non-zero inventory)."""
    cur = conn.execute(
        """
        SELECT DISTINCT symbol FROM live_orders
        WHERE executed_qty IS NOT NULL AND executed_qty > 0
        ORDER BY symbol
        """
    )
    return [str(row[0]) for row in cur.fetchall()]


def get_latest_live_buy(conn: sqlite3.Connection, symbol: str) -> dict | None:
    """Most recent filled (or partially filled) live BUY for a symbol."""
    cur = conn.execute(
        f"""
        SELECT {_LIVE_ORDER_COLUMNS} FROM live_orders
        WHERE symbol = ? AND side = 'BUY' AND executed_qty IS NOT NULL AND executed_qty > 0
        ORDER BY created_at_ms DESC, id DESC
        LIMIT 1
        """,
        (symbol.upper(),),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def update_live_order_fill(
    conn: sqlite3.Connection,
    order_id: str,
    *,
    status: str,
    venue_status: str | None,
    executed_qty: float | None,
    cummulative_quote_qty: float | None,
    fills_count: int | None,
    venue_order_id: str | None,
    venue_response_json: str | None,
    reconciled_at_ms: int,
    error: str | None = None,
    realized_pnl_usd: float | None = None,
) -> dict | None:
    """Write reconciled fill state for one live order."""
    conn.execute(
        """
        UPDATE live_orders
        SET status = ?, venue_status = ?, executed_qty = ?, cummulative_quote_qty = ?,
            fills_count = ?, venue_order_id = COALESCE(?, venue_order_id),
            venue_response_json = COALESCE(?, venue_response_json),
            reconciled_at_ms = ?, error = COALESCE(?, error),
            realized_pnl_usd = COALESCE(?, realized_pnl_usd)
        WHERE id = ?
        """,
        (
            status,
            venue_status,
            executed_qty,
            cummulative_quote_qty,
            fills_count,
            venue_order_id,
            venue_response_json,
            int(reconciled_at_ms),
            error,
            realized_pnl_usd,
            order_id,
        ),
    )
    conn.commit()
    return get_live_order(conn, order_id)


def sum_live_realized_pnl_utc_day(conn: sqlite3.Connection, *, day_start_ms: int, day_end_ms: int) -> float:
    """Sum realized_pnl_usd for live_orders created in [day_start_ms, day_end_ms)."""
    cur = conn.execute(
        """
        SELECT COALESCE(SUM(realized_pnl_usd), 0)
        FROM live_orders
        WHERE created_at_ms >= ? AND created_at_ms < ?
          AND realized_pnl_usd IS NOT NULL
        """,
        (int(day_start_ms), int(day_end_ms)),
    )
    return float(cur.fetchone()[0] or 0.0)
