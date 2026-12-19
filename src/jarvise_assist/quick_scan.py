"""Read-only Quick screen and independent cohort log in the market scan cache."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

import httpx

from jarvise_analyze.engine import CONFIDENCE_THRESHOLD
from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.explore import connection_path, contract_rejection, explore_db_path, store_closed_candles
from jarvise_assist.futures import build_futures_client
from jarvise_assist.market_scan import (
    FAPI_BASE,
    MARKET_SCAN_MAX_AGE_MS,
    _scan_path,
    latest_scan,
    market_scan_enabled,
)
from jarvise_assist.messages import fmt_price, fmt_qty
from jarvise_assist.quick_config import get_quick_config, stop_far_limit
from jarvise_assist.quick_execute import build_bot_plan, quick_stop_buffer_ok
from jarvise_assist.quick_regime import quick_trend_4h
from jarvise_assist.quick_tags import quick_symbols
from jarvise_assist.sizing import below_min_notional, round_level_to_tick
from jarvise_assist.store import list_explore_symbols
from jarvise_assist.trend_view import MARKET_TREND_STALE
from jarvise_ingest.db import MARKET_TECHNICALS_SCHEMA, connect, load_latest_analysis, load_latest_candle
from jarvise_ingest.providers.binance_klines import decode_closed_klines
from jarvise_ingest.timeframes import INTERVAL_MS
from jarvise_review.structure_gate import shadow_structure_gate

logger = logging.getLogger(__name__)
_scan_lock = Lock()
PULLBACK_ATR = Decimal("0.5")
RSI_MIN = Decimal("40")
RSI_MAX = Decimal("60")
STOP_ATR = Decimal("1.5")
TP1_R = Decimal("1")
TP1_CLOSE_PCT = 50
TP2_R = Decimal("2")
MAX_LEVERAGE = 5
SCREEN_TIMEFRAME = "15m"
SEED_BARS = 200
MAX_WORKERS = 8
REFRESH_BUDGET_S = 20
CACHE_MS = 5 * 60_000
CARD_CAP = 5
COHORT = "quick_scan_v1"
SHADOW_VERSION = "quick_shadow_4h_v1"
# Wilder ADX/ATR depend on series length, so these match REVIEWER_HISTORY_BARS_4H/1H.
SHADOW_BARS = 300
SHADOW_BARS_1H = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS quick_scan_run (
    run_id INTEGER PRIMARY KEY,
    started_ms INTEGER NOT NULL,
    finished_ms INTEGER,
    status TEXT NOT NULL,
    candidates INTEGER NOT NULL DEFAULT 0,
    misses_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS quick_scan_hit (
    run_id INTEGER NOT NULL REFERENCES quick_scan_run(run_id),
    symbol TEXT NOT NULL,
    cohort TEXT NOT NULL,
    source_4h_ms INTEGER NOT NULL,
    side TEXT NOT NULL,
    confidence REAL NOT NULL,
    bar_open_ms INTEGER NOT NULL,
    close TEXT NOT NULL,
    ema20 TEXT NOT NULL,
    atr14 TEXT NOT NULL,
    rsi14 TEXT NOT NULL,
    tick_size TEXT NOT NULL,
    stop_far_pct TEXT NOT NULL,
    best_bid TEXT NOT NULL,
    best_ask TEXT NOT NULL,
    mark_price TEXT NOT NULL,
    "limit" TEXT NOT NULL,
    stop TEXT NOT NULL,
    tp1 TEXT NOT NULL,
    tp2 TEXT NOT NULL,
    qty TEXT,
    leverage INTEGER,
    risk_usdt TEXT,
    reason TEXT,
    PRIMARY KEY (run_id, symbol)
);
"""

_SHADOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS quick_scan_shadow (
    run_id INTEGER NOT NULL REFERENCES quick_scan_run(run_id),
    symbol TEXT NOT NULL,
    version TEXT NOT NULL,
    status TEXT NOT NULL,
    adx_4h REAL,
    di_gap REAL,
    adx_pass INTEGER NOT NULL,
    di_gap_pass INTEGER NOT NULL,
    btc_filter TEXT NOT NULL,
    btc_pass INTEGER NOT NULL,
    reachable_r REAL,
    pass_1r INTEGER NOT NULL,
    pass_1_5r INTEGER NOT NULL,
    would_drop INTEGER NOT NULL,
    unavailable INTEGER NOT NULL,
    PRIMARY KEY (run_id, symbol, version)
);
"""

Get = Callable[[str, dict[str, Any], float], Any]


class _RateLimited(Exception):
    pass


@dataclass(frozen=True)
class Candidate:
    symbol: str
    side: str
    confidence: float
    source_4h_ms: int


def quick_scan_enabled() -> bool:
    return market_scan_enabled() and (os.environ.get("JARVISE_QUICK_SCAN") or "").strip().lower() == "on"


def _readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def candidates(
    conn: Any,
    now_ms: int,
    *,
    snapshot: dict[str, Any],
    positions: list[Any],
    explore_conn: sqlite3.Connection | None = None,
) -> list[Candidate]:
    """Combine the market list and core, respecting existing Quick trend precedence."""
    market = {
        row["symbol"]: row
        for row in snapshot["rows"]
        if row["skip_reason"] is None
        and row["action"] in {"long", "short"}
        and row["confidence"] is not None
        and row["confidence"] >= CONFIDENCE_THRESHOLD
    }
    busy = set(quick_symbols(conn)) | {p.symbol for p in positions if p.position_amt != 0}
    explore = set(list_explore_symbols(conn))
    result = []
    for symbol in sorted((set(market) | set(ASSIST_SYMBOLS)) - busy):
        if symbol in ASSIST_SYMBOLS:
            source = load_latest_analysis(conn, symbol, "4h")
        elif symbol in explore:
            source = load_latest_analysis(explore_conn, symbol, "4h") if explore_conn is not None else None
        else:
            row = market[symbol]
            source = {"timestamp": row["analysis_bar_open_ms"], "confidence_score": row["confidence"]}
        if not source or source["timestamp"] is None:
            continue
        confidence = float(source["confidence_score"] or 0)
        if not CONFIDENCE_THRESHOLD <= confidence <= 1:
            continue
        trend = quick_trend_4h(conn, symbol, now_ms=now_ms, explore_conn=explore_conn, scan_snapshot=snapshot)
        if trend != "unknown":
            result.append(
                Candidate(symbol, "long" if trend == "up" else "short", confidence, int(source["timestamp"]))
            )
    return sorted(result, key=lambda item: (-item.confidence, item.symbol))


def _public_get(path: str, params: dict[str, Any], timeout: float) -> Any:
    with httpx.Client(trust_env=False, timeout=timeout) as client:
        response = client.get(f"{FAPI_BASE}{path}", params=params)
        response.raise_for_status()
        return response.json()


def _bounded_reads(
    symbols: list[str],
    read: Callable[[str, float], Any],
    *,
    deadline: float,
    consume: Callable[[str, Any], Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Workers perform GETs only. Results after the deadline cannot touch SQLite."""
    results: dict[str, Any] = {}
    misses = dict.fromkeys(symbols, "budget")
    rate_limited = Event()

    def task(symbol: str) -> Any:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        if rate_limited.is_set():
            raise _RateLimited
        try:
            return read(symbol, remaining)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {418, 429}:
                rate_limited.set()
                raise _RateLimited from None
            raise

    pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
    jobs = {pool.submit(task, symbol): symbol for symbol in symbols}
    try:
        for job in as_completed(jobs, timeout=max(0, deadline - time.monotonic())):
            symbol = jobs[job]
            try:
                raw = job.result()
                if time.monotonic() >= deadline:
                    continue
                results[symbol] = consume(symbol, raw) if consume is not None else raw
            except TimeoutError:
                continue
            except _RateLimited:
                misses[symbol] = "rate_limit"
            except Exception as exc:  # noqa: BLE001 — individual public read failures skip that symbol
                logger.warning("quick scan read failed for %s (%s)", symbol, type(exc).__name__)
                misses[symbol] = "fetch_error"
            else:
                misses.pop(symbol)
    except TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results, misses


def refresh_15m(
    cache: sqlite3.Connection, symbols: list[str], now_ms: int, *, get: Get = _public_get
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Refresh closed 15m data incrementally, with an eight-worker 20s budget."""
    deadline = time.monotonic() + REFRESH_BUDGET_S
    step = INTERVAL_MS[SCREEN_TIMEFRAME]
    forming = now_ms // step * step
    limits = {}
    for symbol in symbols:
        last = load_latest_candle(cache, symbol, SCREEN_TIMEFRAME)
        limits[symbol] = (
            SEED_BARS if last is None else min(SEED_BARS, max(2, (forming - last["timestamp"]) // step))
        )

    def read(symbol: str, timeout: float) -> Any:
        return get(
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": SCREEN_TIMEFRAME, "limit": limits[symbol], "endTime": forming - 1},
            timeout,
        )

    def consume(symbol: str, rows: Any) -> tuple[dict[str, Any] | None, str | None]:
        decoded = decode_closed_klines(symbol, SCREEN_TIMEFRAME, rows, now_ms=now_ms)
        store_closed_candles(cache, decoded)
        newest = load_latest_candle(cache, symbol, SCREEN_TIMEFRAME)
        timestamps = [
            row[0]
            for row in cache.execute(
                "SELECT timestamp FROM market_technicals WHERE symbol=? AND timeframe=? "
                "ORDER BY timestamp DESC LIMIT ?",
                (symbol, SCREEN_TIMEFRAME, SEED_BARS),
            )
        ]
        expected = [forming - step * i for i in range(1, SEED_BARS + 1)]
        if newest is None or timestamps != expected:
            return None, "stale_15m"
        if time.monotonic() >= deadline:
            return None, "budget"
        return newest, None

    raw, misses = _bounded_reads(symbols, read, deadline=deadline, consume=consume)
    candles = {}
    for symbol, (bar, reason) in raw.items():
        if reason is not None:
            misses[symbol] = reason
        else:
            candles[symbol] = bar
    return candles, misses


def screen(
    conn: Any, candidate: Candidate, candle: dict[str, Any], *, tick: Decimal
) -> tuple[dict[str, Any] | None, str | None]:
    """Evaluate the frozen screen and round prices before sizing or book checks."""
    try:
        close, ema, atr, rsi = (Decimal(str(candle[key])) for key in ("close", "ema_20", "atr_14", "rsi_14"))
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None, "indicators"
    if not all(v.is_finite() for v in (close, ema, atr, rsi, tick)) or min(close, ema, atr, tick) <= 0:
        return None, "indicators"
    side = candidate.side
    long = side == "long"
    if (long and close <= ema) or (not long and close >= ema):
        return None, "trend_side"
    if abs(close - ema) > PULLBACK_ATR * atr:
        return None, "pullback"
    if not RSI_MIN <= rsi <= RSI_MAX:
        return None, "rsi"

    entry = (ema / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
    far_pct = stop_far_limit(conn)
    cap = entry * far_pct / Decimal("100")
    distance = min(STOP_ATR * atr, cap)
    sign = Decimal(1 if long else -1)
    raw_stop = entry - sign * distance
    stop = round_level_to_tick(raw_stop, tick, side=side, kind="stop")
    if abs(entry - stop) > cap:
        stop = round_level_to_tick(raw_stop, tick, side=side, kind="target")
    risk = abs(entry - stop)
    if min(entry, stop, risk) <= 0:
        return None, "stop"
    cfg = get_quick_config(conn).values
    if not quick_stop_buffer_ok(
        side=side,
        mark=entry,
        stop=stop,
        tick=tick,
        buffer_pct=Decimal(str(cfg["quick_stop_buffer_pct"])),
        buffer_ticks=int(cfg["quick_stop_buffer_ticks"]),
    ):
        return None, "stop"
    tp1 = round_level_to_tick(entry + sign * TP1_R * risk, tick, side=side, kind="target")
    tp2 = round_level_to_tick(entry + sign * TP2_R * risk, tick, side=side, kind="target")
    if min(tp1, tp2) <= 0:
        return None, "stop"
    return {
        "symbol": candidate.symbol,
        "side": side,
        "confidence": candidate.confidence,
        "source_4h_ms": candidate.source_4h_ms,
        "bar_open_ms": candle["timestamp"],
        "close": str(close),
        "ema20": str(ema),
        "atr14": str(atr),
        "rsi14": str(rsi),
        "tick_size": str(tick),
        "stop_far_pct": str(far_pct),
        "limit": str(entry),
        "stop": str(stop),
        "tp1": str(tp1),
        "tp2": str(tp2),
        "qty": None,
        "leverage": None,
        "risk_usdt": None,
        "reason": None,
    }, None


def _book_check(
    conn: Any, hit: dict[str, Any], book: dict[str, Any], mark: Decimal, tick: Decimal
) -> str | None:
    try:
        bid, ask = Decimal(str(book["bidPrice"])), Decimal(str(book["askPrice"]))
        entry, stop = Decimal(hit["limit"]), Decimal(hit["stop"])
        if not all(v.is_finite() for v in (bid, ask, mark)) or not 0 < bid <= ask or mark <= 0:
            return "book"
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return "book"
    long = hit["side"] == "long"
    if (long and entry >= ask) or (not long and entry <= bid):
        return "marketable"
    cfg = get_quick_config(conn).values
    if not quick_stop_buffer_ok(
        side=hit["side"],
        mark=mark,
        stop=stop,
        tick=tick,
        buffer_pct=Decimal(str(cfg["quick_stop_buffer_pct"])),
        buffer_ticks=int(cfg["quick_stop_buffer_ticks"]),
    ):
        return "stop"
    hit.update(best_bid=str(bid), best_ask=str(ask), mark_price=str(mark))
    return None


def _size(
    conn: Any,
    hit: dict[str, Any],
    filters: Any,
    *,
    balance: Decimal,
    available: Decimal,
    positions: list[Any],
    orders: list[Any],
    now_ms: int,
    explore_conn: sqlite3.Connection | None,
) -> None:
    entry, stop = Decimal(hit["limit"]), Decimal(hit["stop"])
    try:
        plan = build_bot_plan(
            conn,
            symbol=hit["symbol"],
            side=hit["side"],
            entry=entry,
            stop=stop,
            balance=balance,
            available=available,
            step=filters.step_size,
            tick=filters.tick_size,
            min_qty=filters.min_qty,
            min_notional=filters.min_notional,
            now_ms=now_ms,
            positions=positions,
            orders=orders,
            explore_conn=explore_conn,
        )
        if (
            plan
            and plan["trend"] == ("up" if hit["side"] == "long" else "down")
            and plan["qty"] > 0
            and 1 <= plan["leverage"] <= MAX_LEVERAGE
            and not below_min_notional(
                qty=plan["qty"],
                notional=plan["qty"] * entry,
                min_qty=filters.min_qty,
                min_notional=filters.min_notional,
            )
        ):
            hit.update(
                qty=str(plan["qty"]), leverage=plan["leverage"], risk_usdt=str(plan["loss_at_stop_incl_fees"])
            )
            return
    except Exception as exc:  # noqa: BLE001 — a sizing failure leaves an un-sized display hit
        logger.warning("quick scan sizing failed for %s (%s)", hit["symbol"], type(exc).__name__)
    hit["reason"] = "size"


def _evaluate(
    conn: Any,
    cache: sqlite3.Connection,
    snapshot: dict[str, Any],
    futures: Any,
    now_ms: int,
    get: Get,
    explore_conn: sqlite3.Connection | None,
) -> tuple[int, list[dict[str, Any]], dict[str, str]]:
    positions = futures.position_risk()
    eligible = candidates(conn, now_ms, snapshot=snapshot, positions=positions, explore_conn=explore_conn)
    bars, misses = refresh_15m(cache, [item.symbol for item in eligible], now_ms, get=get)
    if "rate_limit" in misses.values():
        misses.update(dict.fromkeys(bars, "rate_limit"))
        return len(eligible), [], misses
    proposed = {}
    for candidate in eligible:
        symbol = candidate.symbol
        if symbol not in bars:
            continue
        try:
            if contract_rejection(futures.exchange_symbol(symbol)) is not None:
                misses[symbol] = "contract"
                continue
            filters = futures.symbol_filters(symbol)
            hit, reason = screen(conn, candidate, bars[symbol], tick=filters.tick_size)
            if hit is None:
                misses[symbol] = reason or "indicators"
            else:
                proposed[symbol] = (hit, filters)
        except Exception as exc:  # noqa: BLE001 — invalid or unreadable filters skip symbol
            logger.warning("quick scan filters failed for %s (%s)", symbol, type(exc).__name__)
            misses[symbol] = "filters"

    deadline = time.monotonic() + REFRESH_BUDGET_S

    def read_book(symbol: str, timeout: float) -> Any:
        book = get("/fapi/v1/ticker/bookTicker", {"symbol": symbol}, timeout)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        mark = get("/fapi/v1/premiumIndex", {"symbol": symbol}, remaining)
        return book, Decimal(str(mark["markPrice"]))

    quotes, failed = _bounded_reads(list(proposed), read_book, deadline=deadline)
    misses.update(failed)
    hits = []
    for symbol, (book, mark) in quotes.items():
        hit, filters = proposed[symbol]
        reason = _book_check(conn, hit, book, mark, filters.tick_size)
        if reason is not None:
            misses[symbol] = reason
        else:
            hits.append(hit)
    if hits:
        try:
            balance, available = futures.usdt_wallet_and_available()
            orders = futures.all_open_orders()
        except Exception as exc:  # noqa: BLE001 — market hits survive an unavailable size read
            logger.warning("quick scan account sizing reads failed (%s)", type(exc).__name__)
            for hit in hits:
                hit["reason"] = "size"
        else:
            for hit in hits:
                _size(
                    conn,
                    hit,
                    proposed[hit["symbol"]][1],
                    balance=balance,
                    available=available,
                    positions=positions,
                    orders=orders,
                    now_ms=now_ms,
                    explore_conn=explore_conn,
                )
    for hit in hits:
        if hit["reason"]:
            misses[hit["symbol"]] = hit["reason"]
    return len(eligible), hits, misses


def _closed_tail(
    conn: sqlite3.Connection | None,
    symbol: str,
    timeframe: str,
    now_ms: int,
    limit: int,
) -> list[list[float]]:
    """Read the newest closed bars for one symbol. The query itself is bounded."""
    if conn is None:
        return []
    step = INTERVAL_MS[timeframe]
    rows = conn.execute(
        """
        SELECT timestamp, open, high, low, close, volume
        FROM market_technicals
        WHERE symbol=? AND timeframe=? AND timestamp + ? <= ?
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (symbol, timeframe, step, now_ms, limit),
    ).fetchall()
    bars = [
        [
            float(row[0]),
            float(row[1]),
            float(row[2]),
            float(row[3]),
            float(row[4]),
            0.0 if row[5] is None else float(row[5]),
        ]
        for row in reversed(rows)
    ]
    return bars


def _series_problem(bars: list[list[float]], timeframe: str, now_ms: int, source_ms: int | None) -> bool:
    """True when the series is missing, stale, gapped, or not the candidate source bar."""
    if not bars:
        return True
    step = INTERVAL_MS[timeframe]
    newest = int(bars[-1][0])
    if now_ms - (newest + step) > step:
        return True
    if source_ms is not None and newest != source_ms:
        return True
    return any(int(bars[i][0]) - int(bars[i - 1][0]) != step for i in range(1, len(bars)))


def _shadow_source(
    symbol: str,
    main: sqlite3.Connection,
    explore_conn: sqlite3.Connection | None,
    cache_conn: sqlite3.Connection | None,
    explore_symbols: set[str],
) -> sqlite3.Connection | None:
    if symbol in ASSIST_SYMBOLS:
        return main
    if symbol in explore_symbols:
        return explore_conn
    return cache_conn


def shadow_diagnostics(
    main: sqlite3.Connection,
    hits: list[dict[str, Any]],
    now_ms: int,
    *,
    explore_conn: sqlite3.Connection | None = None,
    cache_conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """4h structure-gate shadow rows. Does not change hits or Telegram cards."""
    try:
        explore_symbols = set(list_explore_symbols(main))
    except sqlite3.Error:
        explore_symbols = set()
    btc_4h = _closed_tail(main, "BTCUSDT", "4h", now_ms, SHADOW_BARS)
    if _series_problem(btc_4h, "4h", now_ms, None):
        btc_4h = []
    rows: list[dict[str, Any]] = []
    for hit in hits:
        symbol = str(hit["symbol"])
        source = _shadow_source(symbol, main, explore_conn, cache_conn, explore_symbols)
        bars_4h = _closed_tail(source, symbol, "4h", now_ms, SHADOW_BARS)
        bars_1h = _closed_tail(source, symbol, "1h", now_ms, SHADOW_BARS_1H)
        source_ms = hit.get("source_4h_ms")
        source_open = int(source_ms) if isinstance(source_ms, int) else None
        if _series_problem(bars_4h, "4h", now_ms, source_open) or _series_problem(
            bars_1h, "1h", now_ms, None
        ):
            bars_4h = []
            bars_1h = []
        gate = shadow_structure_gate(
            side=str(hit["side"]),
            limit=float(hit["limit"]),
            stop=float(hit["stop"]),
            tp2=float(hit["tp2"]) if hit.get("tp2") not in {None, ""} else None,
            symbol_4h=bars_4h,
            btc_4h=btc_4h or None,
            symbol_1h=bars_1h or None,
        )
        rows.append({"symbol": symbol, "version": SHADOW_VERSION, **gate})
    return rows


def _write_shadow(cache: sqlite3.Connection, run_id: int | None, shadow_rows: list[dict[str, Any]]) -> None:
    """Insert shadow rows inside a savepoint. A failure drops only the shadow rows."""
    cache.execute("SAVEPOINT quick_shadow")
    try:
        cache.executemany(
            """INSERT INTO quick_scan_shadow (
                run_id,symbol,version,status,adx_4h,di_gap,adx_pass,di_gap_pass,btc_filter,btc_pass,
                reachable_r,pass_1r,pass_1_5r,would_drop,unavailable)
                VALUES (:run_id,:symbol,:version,:status,:adx_4h,:di_gap,:adx_pass,:di_gap_pass,
                :btc_filter,:btc_pass,:reachable_r,:pass_1r,:pass_1_5r,:would_drop,:unavailable)""",
            [
                {
                    "run_id": run_id,
                    "symbol": row["symbol"],
                    "version": row["version"],
                    "status": row["status"],
                    "adx_4h": row["adx_4h"],
                    "di_gap": row["di_gap"],
                    "adx_pass": int(bool(row["adx_pass"])),
                    "di_gap_pass": int(bool(row["di_gap_pass"])),
                    "btc_filter": row["btc_filter"],
                    "btc_pass": int(bool(row["btc_pass"])),
                    "reachable_r": row["reachable_r"],
                    "pass_1r": int(bool(row["pass_1r"])),
                    "pass_1_5r": int(bool(row["pass_1_5r"])),
                    "would_drop": int(bool(row["would_drop"])),
                    "unavailable": int(bool(row["unavailable"])),
                }
                for row in shadow_rows
            ],
        )
    except Exception as exc:  # noqa: BLE001 — shadow must not fail the v1 cohort
        logger.warning("quick scan shadow write failed (%s)", type(exc).__name__)
        cache.execute("ROLLBACK TO SAVEPOINT quick_shadow")
    cache.execute("RELEASE SAVEPOINT quick_shadow")


def _cached(cache: sqlite3.Connection, now_ms: int) -> dict[str, Any] | None:
    row = cache.execute(
        "SELECT * FROM quick_scan_run WHERE status='complete' AND finished_ms>? "
        "ORDER BY finished_ms DESC, run_id DESC LIMIT 1",
        (now_ms - CACHE_MS,),
    ).fetchone()
    if row is None:
        return None
    hits = cache.execute(
        "SELECT * FROM quick_scan_hit WHERE run_id=? ORDER BY confidence DESC, symbol", (row["run_id"],)
    )
    return {**dict(row), "hits": [dict(hit) for hit in hits], "misses": json.loads(row["misses_json"])}


def run_scan(conn: Any, *, futures: Any, now_ms: int, get: Get = _public_get) -> dict[str, Any] | None:
    """Return a five-minute cached scan or record all hits in one isolated transaction."""
    if not quick_scan_enabled():
        return {"status": "disabled"}
    started = time.monotonic()
    main_path = connection_path(conn)
    snapshot = latest_scan(main_path, max_age_ms=MARKET_SCAN_MAX_AGE_MS, now_ms=now_ms)
    if snapshot is None:
        return None
    with closing(connect(_scan_path(main_path))) as cache, ExitStack() as stack:
        cache.executescript(MARKET_TECHNICALS_SCHEMA + _SCHEMA)
        try:
            cache.executescript(_SHADOW_SCHEMA)
        except Exception as exc:  # noqa: BLE001 — shadow DDL must not block the v1 cohort
            logger.warning("quick scan shadow schema failed (%s)", type(exc).__name__)
        cache.execute("BEGIN IMMEDIATE")
        previous = _cached(cache, now_ms)
        if previous is not None:
            cache.commit()
            return previous
        running = cache.execute(
            "SELECT 1 FROM quick_scan_run WHERE status='running' AND started_ms>?", (now_ms - CACHE_MS,)
        ).fetchone()
        if running is not None:
            cache.commit()
            return {"status": "running"}
        if futures is None:
            cache.commit()
            return {"status": "unavailable"}
        run_id = cache.execute(
            "INSERT INTO quick_scan_run(started_ms,status) VALUES (?,'running')", (now_ms,)
        ).lastrowid
        cache.commit()
        try:
            main = stack.enter_context(closing(_readonly(main_path)))
            main.execute("BEGIN")
            explore_path = explore_db_path(main_path)
            explore = (
                stack.enter_context(closing(_readonly(explore_path))) if explore_path.is_file() else None
            )
            count, hits, misses = _evaluate(main, cache, snapshot, futures, now_ms, get, explore)
            finished = now_ms + int((time.monotonic() - started) * 1000)
            try:
                shadow_rows = shadow_diagnostics(main, hits, now_ms, explore_conn=explore, cache_conn=cache)
            except Exception as exc:  # noqa: BLE001 — shadow must not fail the v1 cohort
                logger.warning("quick scan shadow failed (%s)", type(exc).__name__)
                shadow_rows = []
            cache.executemany(
                """INSERT INTO quick_scan_hit (
                    run_id,cohort,symbol,source_4h_ms,side,confidence,bar_open_ms,close,ema20,atr14,rsi14,
                    tick_size,stop_far_pct,best_bid,best_ask,mark_price,"limit",stop,tp1,tp2,qty,leverage,risk_usdt,reason)
                    VALUES (:run_id,:cohort,:symbol,:source_4h_ms,:side,:confidence,:bar_open_ms,:close,:ema20,
                    :atr14,:rsi14,:tick_size,:stop_far_pct,:best_bid,:best_ask,:mark_price,
                    :limit,:stop,:tp1,:tp2,:qty,:leverage,:risk_usdt,:reason)""",
                [{**hit, "run_id": run_id, "cohort": COHORT} for hit in hits],
            )
            if shadow_rows:
                _write_shadow(cache, run_id, shadow_rows)
            cache.execute(
                "UPDATE quick_scan_run SET finished_ms=?,status='complete',candidates=?,misses_json=? WHERE run_id=?",
                (finished, count, json.dumps(misses), run_id),
            )
            cache.commit()
            return _cached(cache, finished)
        except Exception as exc:  # noqa: BLE001 — no partial cohort is published
            logger.warning("quick scan failed (%s)", type(exc).__name__)
            cache.rollback()
            cache.execute("UPDATE quick_scan_run SET status='failed' WHERE run_id=?", (run_id,))
            cache.commit()
            return {"status": "unavailable"}


def render_summary(result: dict[str, Any]) -> str:
    misses = Counter(result["misses"].values())
    reasons = ", ".join(f"{reason} {count}" for reason, count in misses.most_common(3)) or "—"
    return f"🔍 หาเหรียญ Quick · คัดกรอง {result['candidates']} เหรียญ\nผ่าน {len(result['hits'])} เหรียญ\nเหตุผลหลักที่ไม่ผ่าน/ไม่มีขนาด: {reasons}"


def render_card(hit: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    entry, stop = Decimal(hit["limit"]), Decimal(hit["stop"])
    direction = "LONG ⬆️" if hit["side"] == "long" else "SHORT ⬇️"
    lines = [
        f"⚡ {hit['symbol']} · {direction}",
        f"เทรนด์ 4h: {direction} · มั่นใจ {hit['confidence']:.0%} · RSI 15m: {Decimal(hit['rsi14']):.1f}",
        f"Limit: {fmt_price(entry)}",
        f"Stop: {fmt_price(stop)} ({abs(entry - stop) / entry:.2%})",
        f"TP1: {fmt_price(Decimal(hit['tp1']))} ({TP1_R}R, {TP1_CLOSE_PCT}%)",
        f"TP2: {fmt_price(Decimal(hit['tp2']))} ({TP2_R}R)",
    ]
    if hit["qty"] is None:
        lines.append("ขนาด / leverage / risk: — (size)")
    else:
        lines.append(
            f"qty {fmt_qty(Decimal(hit['qty']))} · leverage {hit['leverage']}× · risk {Decimal(hit['risk_usdt']):.2f} USDT"
        )
    lines.append("การ์ดนี้ยังไม่ส่ง order")
    callback = f"qk:ts:{hit['symbol']}"
    buttons = []
    if len(callback.encode("utf-8")) <= 64:
        buttons.append({"text": "⚡ เปิด Quick", "callback_data": callback})
    buttons.append({"text": "🔄 สแกนใหม่", "callback_data": "qk:scan"})
    return "\n".join(lines), {"inline_keyboard": [buttons]}


def _scan_worker(main_path: Path, *, now_ms: int, send: Callable[..., Any]) -> None:
    """Own the read-only connection and venue client for the entire background scan."""
    try:
        with closing(_readonly(main_path)) as conn:
            if latest_scan(main_path, max_age_ms=MARKET_SCAN_MAX_AGE_MS, now_ms=now_ms) is None:
                send(MARKET_TREND_STALE)
                return
            result = run_scan(conn, futures=build_futures_client(), now_ms=now_ms)
        if result is None:
            send(MARKET_TREND_STALE)
        elif result["status"] != "complete":
            send("กำลังสแกนอยู่" if result["status"] == "running" else "อ่านข้อมูล Quick ไม่ได้")
        else:
            send(render_summary(result))
            for hit in result["hits"][:CARD_CAP]:
                body, markup = render_card(hit)
                send(body, reply_markup=markup)
    except Exception as exc:  # noqa: BLE001 — never expose signed URLs or credentials in logs
        logger.warning("quick scan unavailable (%s)", type(exc).__name__)
        send("อ่านข้อมูล Quick ไม่ได้")
    finally:
        _scan_lock.release()


def send_scan(
    conn: Any, *, now_ms: int, send: Callable[..., Any], answer: Callable[[str | None], None]
) -> dict[str, Any]:
    """Acknowledge immediately; hand only the database path to a single daemon."""
    if not _scan_lock.acquire(blocking=False):
        answer("กำลังสแกนอยู่")
        return {"ok": False, "reason": "running"}
    try:
        answer(None)
        send("กำลังสแกน…")
        main_path = connection_path(conn)
        Thread(
            target=_scan_worker,
            args=(main_path,),
            kwargs={"now_ms": now_ms, "send": send},
            name="jarvise-assist-quick-scan",
            daemon=True,
        ).start()
    except Exception as exc:  # noqa: BLE001 — startup failure must release the reservation
        _scan_lock.release()
        logger.warning("quick scan startup failed (%s)", type(exc).__name__)
        send("อ่านข้อมูล Quick ไม่ได้")
        return {"ok": False, "reason": "unavailable"}
    return {"ok": True, "step": "scanning"}
