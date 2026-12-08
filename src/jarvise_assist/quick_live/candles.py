"""Closed-candle reader for Quick (spec §3.5.11). Library only, no consumer yet.

Public USD-M futures klines (``GET /fapi/v1/klines``) through the transport's
``public_read`` on whatever venue transport the caller passes. Supported
intervals are ``1m 3m 5m 15m 1h 4h``. Only closed bars count: close time at or
before server now minus ``quick_candle_close_grace_s``. A missing bar inside
the series, or a newest closed bar older than ``quick_candle_max_age_mult``
intervals, makes the read ``stale``: no bar is guessed or filled. A
malformed reply is ``error``. The time stop, MFE and post-fill ATR (PR-5)
are the future consumers.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol

from jarvise_assist.quick_live.quote import read_inert

KLINES_PATH = "/fapi/v1/klines"
INTERVAL_MS: dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
}
_SYMBOL_RE = re.compile(r"^[A-Z0-9]+USDT$")
_MS = 1000

CandleStatus = Literal["ok", "stale", "error"]


class PublicReader(Protocol):
    def public_read(
        self,
        path: str,
        pairs: Any = (),
        *,
        timeout_s: int | None = None,
    ) -> Any: ...


@dataclass(frozen=True)
class Bar:
    open_ms: int
    close_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class CandleSettings:
    close_grace_s: int
    max_age_mult: int
    read_limit: int


@dataclass(frozen=True)
class CandleRead:
    """``ok`` bars are closed and contiguous. ``stale`` and ``error`` must not be used."""

    status: CandleStatus
    bars: tuple[Bar, ...]
    reason: str


def load_candle_settings(conn: sqlite3.Connection) -> CandleSettings:
    return CandleSettings(
        close_grace_s=int(read_inert(conn, "quick_candle_close_grace_s")),
        max_age_mult=int(read_inert(conn, "quick_candle_max_age_mult")),
        read_limit=int(read_inert(conn, "quick_candle_read_limit")),
    )


def read_closed_candles(
    reader: PublicReader,
    symbol: str,
    interval: str,
    *,
    server_now_ms: int,
    settings: CandleSettings,
) -> CandleRead:
    """One klines GET, then ``closed_candles``. A read failure is ``error``."""
    _require_interval(interval)
    if _SYMBOL_RE.fullmatch(symbol) is None:
        raise ValueError("symbol")
    from jarvise_assist.quick_live.transport import QuickReadError

    try:
        body = reader.public_read(
            KLINES_PATH,
            [("interval", interval), ("limit", str(settings.read_limit)), ("symbol", symbol)],
        )
    except QuickReadError as exc:
        return CandleRead("error", (), f"read:{exc.category or 'failed'}")
    return closed_candles(body, interval, server_now_ms=server_now_ms, settings=settings)


def closed_candles(
    body: Any,
    interval: str,
    *,
    server_now_ms: int,
    settings: CandleSettings,
) -> CandleRead:
    """Pure: parse, keep closed bars, then the gap and freshness checks."""
    step = _require_interval(interval)
    if not isinstance(body, list):
        return CandleRead("error", (), "malformed")
    bars: list[Bar] = []
    for row in body:
        bar = _bar(row, step)
        if bar is None:
            return CandleRead("error", (), "malformed")
        if bars and bar.open_ms <= bars[-1].open_ms:
            return CandleRead("error", (), "order")
        bars.append(bar)
    cutoff = server_now_ms - settings.close_grace_s * _MS
    closed = tuple(bar for bar in bars if bar.close_ms <= cutoff)
    if not closed:
        return CandleRead("stale", (), "no_closed_bar")
    for previous, current in zip(closed, closed[1:], strict=False):
        if current.open_ms - previous.open_ms != step:
            return CandleRead("stale", closed, "gap")
    newest = closed[-1]
    if server_now_ms - newest.close_ms > settings.max_age_mult * step:
        return CandleRead("stale", closed, "old")
    return CandleRead("ok", closed, "ok")


def _require_interval(interval: str) -> int:
    step = INTERVAL_MS.get(interval)
    if step is None:
        raise ValueError("interval")
    return step


def _bar(row: Any, step: int) -> Bar | None:
    if not isinstance(row, list) or len(row) < 7:
        return None
    open_ms, close_ms = row[0], row[6]
    if type(open_ms) is not int or type(close_ms) is not int:
        return None
    if open_ms < 0 or close_ms != open_ms + step - 1:
        return None
    prices: list[Decimal] = []
    for index, raw in enumerate(row[1:6]):
        if type(raw) is not str:
            return None
        try:
            value = Decimal(raw)
        except InvalidOperation:
            return None
        # OHLC must be positive; volume may be zero.
        if not value.is_finite() or value < 0 or (index < 4 and value == 0):
            return None
        prices.append(value)
    open_p, high, low, close, volume = prices
    if high < low or not low <= open_p <= high or not low <= close <= high:
        return None
    return Bar(open_ms, close_ms, open_p, high, low, close, volume)
