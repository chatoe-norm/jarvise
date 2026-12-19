"""Background USD-M futures scan. Public market reads and an isolated SQLite cache."""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

import httpx

from jarvise_assist import ASSIST_TIMEFRAME
from jarvise_assist.explore import (
    analysis_timeframes,
    analyze_cached_candles,
    contract_rejection,
    store_closed_candles,
)
from jarvise_ingest.db import MARKET_TECHNICALS_SCHEMA, connect, load_latest_candle
from jarvise_ingest.providers.binance_klines import decode_closed_klines
from jarvise_ingest.timeframes import INTERVAL_MS

logger = logging.getLogger(__name__)

FAPI_BASE = "https://fapi.binance.com"
STABLECOIN_BASES = frozenset({"USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD"})
DEFAULT_TOP_N = 40
MARKET_SCAN_MAX_AGE_MS = (4 * 60 + 20) * 60_000
MIN_HISTORY = 200
# Fill the analyzer's EMA200 warm-up on new listings with sufficient history.
SEED_LIMIT = 1000
REQUEST_TIMEOUT_S = 10.0

_SCAN_SCHEMA = """
CREATE TABLE IF NOT EXISTS scan_run (
    run_id INTEGER PRIMARY KEY,
    started_ms INTEGER NOT NULL,
    finished_ms INTEGER,
    top_n INTEGER NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scan_row (
    run_id INTEGER NOT NULL REFERENCES scan_run(run_id),
    rank_by_volume INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    quote_volume REAL NOT NULL,
    bars_4h INTEGER NOT NULL,
    action TEXT,
    regime TEXT,
    confidence REAL,
    analysis_bar_open_ms INTEGER,
    skip_reason TEXT,
    PRIMARY KEY (run_id, rank_by_volume),
    UNIQUE (run_id, symbol)
);
"""


class _BudgetExpired(Exception):
    pass


def market_scan_enabled() -> bool:
    return (os.environ.get("JARVISE_ASSIST_MARKET_SCAN") or "").strip().lower() == "on"


def configured_top_n() -> int:
    try:
        return _clamp_top_n(int(os.environ.get("JARVISE_ASSIST_SCAN_TOP_N") or DEFAULT_TOP_N))
    except ValueError:
        return DEFAULT_TOP_N


def _clamp_top_n(top_n: int) -> int:
    return min(100, max(10, top_n))


def build_scan_universe(
    fetch_exchange_info: Callable[[], dict[str, Any]],
    fetch_ticker_24h: Callable[[], list[dict[str, Any]]],
    top_n: int,
) -> list[tuple[str, float]]:
    """Return eligible (symbol, quote volume) pairs, descending by volume."""
    exchange = fetch_exchange_info()
    tickers = fetch_ticker_24h()
    if not isinstance(exchange, dict) or not isinstance(exchange.get("symbols"), list):
        raise ValueError("unexpected exchangeInfo response")
    if not isinstance(tickers, list):
        raise ValueError("unexpected 24hr ticker response")
    eligible = {
        row["symbol"]
        for row in exchange["symbols"]
        if isinstance(row, dict)
        and isinstance(row.get("symbol"), str)
        and isinstance(row.get("baseAsset"), str)
        and row["baseAsset"] not in STABLECOIN_BASES
        and contract_rejection(row) is None
    }
    volumes: dict[str, float] = {}
    for row in tickers:
        if (
            not isinstance(row, dict)
            or not isinstance(symbol := row.get("symbol"), str)
            or symbol not in eligible
        ):
            continue
        try:
            volume = float(row["quoteVolume"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(volume) and volume >= 0:
            volumes[symbol] = volume
    return sorted(volumes.items(), key=lambda item: (-item[1], item[0]))[: max(0, top_n)]


def market_scan_db_path(main_db: Path) -> Path:
    return main_db.parent / "assist-scan.db"


def _scan_path(main_db: Path) -> Path:
    path = market_scan_db_path(main_db)
    if path.resolve() == main_db.resolve() or (path.exists() and main_db.exists() and path.samefile(main_db)):
        raise ValueError("market scan cache aliases the main ledger")
    return path


def _refresh_candles(
    conn: sqlite3.Connection,
    get: Callable[[str, dict[str, Any] | None], Any],
    symbol: str,
    timeframe: str,
    now_ms: int,
) -> None:
    step = INTERVAL_MS[timeframe]
    forming_open = now_ms // step * step
    latest = load_latest_candle(conn, symbol, timeframe)
    # Include one overlapping closed bar and room for the still-forming bar.
    limit = (
        SEED_LIMIT
        if latest is None
        else min(SEED_LIMIT, max(2, (forming_open - latest["timestamp"]) // step + 1))
    )
    rows = get("/fapi/v1/klines", {"symbol": symbol, "interval": timeframe, "limit": limit})
    if not isinstance(rows, list):
        raise ValueError("unexpected klines response")
    candles = decode_closed_klines(symbol, timeframe, rows, now_ms=now_ms)
    if candles:
        store_closed_candles(conn, candles)


def _scan_symbols(
    conn: sqlite3.Connection,
    get: Callable[[str, dict[str, Any] | None], Any],
    universe: list[tuple[str, float]],
    run_id: int,
    now_ms: int,
) -> str:
    timeframes = analysis_timeframes()
    step = INTERVAL_MS[ASSIST_TIMEFRAME]
    expected_open = now_ms // step * step - step
    for rank, (symbol, volume) in enumerate(universe, start=1):
        bars = 0
        analysis: dict[str, Any] = {}
        skip = None
        rate_limited = False
        try:
            _refresh_candles(conn, get, symbol, ASSIST_TIMEFRAME, now_ms)
            bars, newest = conn.execute(
                "SELECT COUNT(*), MAX(timestamp) FROM market_technicals WHERE symbol=? AND timeframe=?",
                (symbol, ASSIST_TIMEFRAME),
            ).fetchone()
            if bars < MIN_HISTORY:
                skip = "short_history"
            elif newest != expected_open:
                skip = "stale_4h"
            else:
                for timeframe in timeframes[1:]:
                    _refresh_candles(conn, get, symbol, timeframe, now_ms)
                analysis = analyze_cached_candles(conn, symbol)
        except _BudgetExpired:
            return "partial"
        except Exception as exc:  # noqa: BLE001 — a single symbol failure leaves the others usable
            logger.warning("assist scan skipped %s (%s)", symbol, type(exc).__name__)
            skip = "fetch_error"
            rate_limited = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {418, 429}
        conn.execute(
            """INSERT INTO scan_row VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                rank,
                symbol,
                volume,
                bars,
                analysis.get("action"),
                analysis.get("regime_state"),
                analysis.get("confidence_score"),
                analysis.get("timestamp"),
                skip,
            ),
        )
        conn.commit()
        if rate_limited:
            return "partial"
    return "complete"


def run_market_scan(
    main_db: Path,
    *,
    top_n: int,
    now_ms: int,
    budget_s: float,
    client: httpx.Client | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Refresh the snapshot and publish it once the run stops."""
    started = clock()
    deadline = started + budget_s
    top_n = _clamp_top_n(top_n)
    with closing(connect(_scan_path(main_db))) as conn:
        conn.executescript(MARKET_TECHNICALS_SCHEMA + _SCAN_SCHEMA)
        cursor = conn.execute(
            "INSERT INTO scan_run (started_ms, top_n, status) VALUES (?, ?, 'running')", (now_ms, top_n)
        )
        run_id = cursor.lastrowid
        assert run_id is not None
        conn.commit()
        with nullcontext(client) if client is not None else httpx.Client(trust_env=False) as http:

            def get(path: str, params: dict[str, Any] | None = None) -> Any:
                remaining = deadline - clock()
                if remaining <= 0:
                    raise _BudgetExpired
                try:
                    response = http.get(
                        f"{FAPI_BASE}{path}", params=params, timeout=min(remaining, REQUEST_TIMEOUT_S)
                    )
                except httpx.TimeoutException:
                    if clock() >= deadline:
                        raise _BudgetExpired from None
                    raise
                response.raise_for_status()
                return response.json()

            try:
                universe = build_scan_universe(
                    lambda: get("/fapi/v1/exchangeInfo"), lambda: get("/fapi/v1/ticker/24hr"), top_n
                )
                status = _scan_symbols(conn, get, universe, run_id, now_ms)
            except _BudgetExpired:
                status = "partial"
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("assist scan discovery failed (%s)", type(exc).__name__)
                status = "failed"

        finished = now_ms + int((clock() - started) * 1000)
        conn.execute("UPDATE scan_run SET status=?, finished_ms=? WHERE run_id=?", (status, finished, run_id))
        conn.commit()
    return {"ok": status != "failed", "status": status, "run_id": run_id, "top_n": top_n}


def latest_scan(main_db: Path, *, max_age_ms: int, now_ms: int | None = None) -> dict[str, Any] | None:
    """Read the newest completed or partial snapshot, never a run in progress."""
    path = _scan_path(main_db)
    if not path.is_file():
        return None
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_run'").fetchone():
            return None
        run = conn.execute(
            """SELECT * FROM scan_run WHERE finished_ms IS NOT NULL AND status IN ('complete', 'partial')
               ORDER BY finished_ms DESC, run_id DESC LIMIT 1"""
        ).fetchone()
        if run is None:
            return None
        at = now_ms if now_ms is not None else int(time.time() * 1000)
        age_ms = max(0, at - run["finished_ms"])
        if age_ms > max_age_ms:
            return None
        rows = conn.execute("SELECT * FROM scan_row WHERE run_id=? ORDER BY rank_by_volume", (run["run_id"],))
        return {**dict(run), "age_ms": age_ms, "rows": [dict(row) for row in rows]}
