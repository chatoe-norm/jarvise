"""Read-only on-demand closed 1h klines for Quick Menu. No orders."""

from __future__ import annotations

import re
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import Any

from jarvise_assist.quick_scan import (
    MAX_WORKERS,
    REFRESH_BUDGET_S,
    SHADOW_BARS_1H,
    Get,
    _bounded_reads,
    _closed_tail,
    _public_get,
    _series_problem,
)
from jarvise_ingest.providers.binance_klines import decode_closed_klines
from jarvise_ingest.timeframes import INTERVAL_MS

_TIMEFRAME = "1h"
_STEP = INTERVAL_MS[_TIMEFRAME]
_CACHE_MAX = 64
_SYMBOL_RE = re.compile(r"^[A-Z0-9]+USDT$")
_cache_lock = Lock()
_cache: OrderedDict[tuple[str, int], list[list[float]]] = OrderedDict()

__all__ = [
    "Klines1h",
    "MAX_WORKERS",
    "REFRESH_BUDGET_S",
    "SHADOW_BARS_1H",
    "load_1h_klines",
    "load_1h_klines_batch",
]


@dataclass(frozen=True)
class Klines1h:
    symbol: str
    ok: bool
    bars: list[list[float]]
    reason: str | None
    source: str | None
    latest_closed_open_ms: int


def _clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def latest_closed_1h_open_ms(now_ms: int) -> int:
    return (now_ms // _STEP) * _STEP - _STEP


def _normalize_symbol(raw: str) -> str | None:
    text = (raw or "").strip().upper()
    if not text or _SYMBOL_RE.fullmatch(text) is None:
        return None
    return text


def _copy_bars(bars: list[list[float]]) -> list[list[float]]:
    return [list(row) for row in bars]


def _closed_only(bars: list[list[float]], now_ms: int) -> list[list[float]]:
    return [row for row in bars if int(row[0]) + _STEP <= now_ms]


def _zero_ohlc(bars: list[list[float]]) -> bool:
    return any(row[1] <= 0 or row[2] <= 0 or row[3] <= 0 or row[4] <= 0 for row in bars)


def _fail_reason(bars: list[list[float]], now_ms: int) -> str | None:
    closed = _closed_only(bars, now_ms)
    if not closed:
        return "missing"
    if _series_problem(closed, _TIMEFRAME, now_ms, None) or _zero_ohlc(closed):
        return "stale_or_gapped"
    return None


def _http_reason(bars: list[list[float]], now_ms: int, limit: int) -> str | None:
    reason = _fail_reason(bars, now_ms)
    if reason is not None:
        return reason
    if len(_closed_only(bars, now_ms)) < limit:
        return "insufficient_bars"
    return None


def _newest(bars: list[list[float]], limit: int) -> list[list[float]]:
    return bars[-limit:]


def _ok(symbol: str, bars: list[list[float]], source: str, latest: int, now_ms: int, limit: int) -> Klines1h:
    closed = _newest(_closed_only(bars, now_ms), limit)
    return Klines1h(symbol, True, _copy_bars(closed), None, source, latest)


def _fail(symbol: str, reason: str, latest: int) -> Klines1h:
    return Klines1h(symbol, False, [], reason, None, latest)


def _clone(result: Klines1h) -> Klines1h:
    return Klines1h(
        result.symbol,
        result.ok,
        _copy_bars(result.bars),
        result.reason,
        result.source,
        result.latest_closed_open_ms,
    )


def _cache_get(symbol: str, latest: int, now_ms: int, limit: int) -> list[list[float]] | None:
    with _cache_lock:
        stored = _cache.get((symbol, latest))
        copied = None if stored is None else _copy_bars(stored)
    if copied is None or _fail_reason(copied, now_ms) is not None or len(copied) < limit:
        return None
    return _newest(copied, limit)


def _cache_put(symbol: str, latest: int, bars: list[list[float]]) -> None:
    stored = _copy_bars(bars)
    key = (symbol, latest)
    with _cache_lock:
        existing = _cache.get(key)
        if existing is not None and len(existing) > len(stored):
            _cache.move_to_end(key)
            return
        _cache[key] = stored
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)


def _sqlite_bars(
    conn: sqlite3.Connection | Any | None,
    symbol: str,
    now_ms: int,
    limit: int,
) -> list[list[float]] | None:
    if conn is None:
        return None
    try:
        bars = _closed_tail(conn, symbol, _TIMEFRAME, now_ms, limit)
    except Exception:  # noqa: BLE001 — SQLite errors are treated as missing, then HTTP
        return None
    closed = _closed_only(bars, now_ms)
    if len(closed) != limit or _fail_reason(closed, now_ms) is not None:
        return None
    return closed


def _decode_http(symbol: str, rows: Any, now_ms: int, limit: int) -> list[list[float]]:
    decoded = decode_closed_klines(symbol, _TIMEFRAME, list(rows), now_ms=now_ms)
    bars = [
        [
            float(candle["timestamp"]),
            float(candle["open"]),
            float(candle["high"]),
            float(candle["low"]),
            float(candle["close"]),
            float(candle["volume"]),
        ]
        for candle in decoded
    ]
    closed = _closed_only(bars, now_ms)
    if limit > 0:
        return closed[-limit:]
    return closed


def load_1h_klines(
    symbol: str,
    *,
    now_ms: int,
    get: Get = _public_get,
    conn: sqlite3.Connection | None = None,
    limit: int = SHADOW_BARS_1H,
) -> Klines1h:
    return load_1h_klines_batch([symbol], now_ms=now_ms, get=get, conn=conn, limit=limit)[0]


def load_1h_klines_batch(
    symbols: list[str],
    *,
    now_ms: int,
    get: Get = _public_get,
    conn: sqlite3.Connection | None = None,
    limit: int = SHADOW_BARS_1H,
) -> list[Klines1h]:
    latest = latest_closed_1h_open_ms(now_ms)
    if limit < 1:
        return [_fail(raw, "invalid_limit", latest) for raw in symbols]

    forming = latest + _STEP
    out: list[Klines1h | None] = [None] * len(symbols)
    pending: dict[str, list[int]] = {}

    for index, raw in enumerate(symbols):
        symbol = _normalize_symbol(raw)
        if symbol is None:
            out[index] = _fail(raw, "invalid_symbol", latest)
            continue
        cached = _cache_get(symbol, latest, now_ms, limit)
        if cached is not None:
            out[index] = _ok(symbol, cached, "cache", latest, now_ms, limit)
            continue
        sqlite_bars = _sqlite_bars(conn, symbol, now_ms, limit)
        if sqlite_bars is not None:
            _cache_put(symbol, latest, sqlite_bars)
            out[index] = _ok(symbol, sqlite_bars, "sqlite", latest, now_ms, limit)
            continue
        pending.setdefault(symbol, []).append(index)

    if pending:
        deadline = time.monotonic() + REFRESH_BUDGET_S

        def read(symbol: str, timeout: float) -> Any:
            return get(
                "/fapi/v1/klines",
                {
                    "symbol": symbol,
                    "interval": _TIMEFRAME,
                    "limit": limit,
                    "endTime": forming - 1,
                },
                timeout,
            )

        def consume(symbol: str, rows: Any) -> list[list[float]]:
            return _decode_http(symbol, rows, now_ms, limit)

        fetched, misses = _bounded_reads(
            list(pending),
            read,
            deadline=deadline,
            consume=consume,
        )
        for symbol, indexes in pending.items():
            if symbol in fetched:
                bars = fetched[symbol]
                reason = _http_reason(bars, now_ms, limit)
                if reason is not None:
                    result = _fail(symbol, reason, latest)
                else:
                    closed = _newest(_closed_only(bars, now_ms), limit)
                    _cache_put(symbol, latest, closed)
                    result = _ok(symbol, closed, "http", latest, now_ms, limit)
            else:
                reason = misses.get(symbol, "budget")
                if reason not in {"budget", "rate_limit", "fetch_error"}:
                    reason = "fetch_error"
                result = _fail(symbol, reason, latest)
            for index in indexes:
                out[index] = _clone(result)

    return [row if row is not None else _fail(symbols[i], "fetch_error", latest) for i, row in enumerate(out)]
