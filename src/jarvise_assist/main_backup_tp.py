"""Main backup take-profit: nearest unbroken opposite 4h swing, else 4R.

Set once at a new Main entry. Quick keeps its own TP ladder. Closed 4h bars
only. A swing is a fractal 2/2. Unbroken means no later closed 4h bar traded
through the level (high above a swing high, low below a swing low).
"""

from __future__ import annotations

import logging
from dataclasses import replace
from decimal import Decimal
from typing import Any

from jarvise_assist.sizing import SizedSignal, round_level_to_tick
from jarvise_ingest.db import load_recent_ohlcv
from jarvise_ingest.timeframes import INTERVAL_MS
from jarvise_trader.structure import swing_pivots

logger = logging.getLogger(__name__)

FOUR_H_MS = INTERVAL_MS["4h"]
BACKUP_TP_R = Decimal("4")
SWING_N = 2
FOUR_H_LOOKBACK = 120


def closed_bars(
    rows: list[dict[str, Any]],
    *,
    now_ms: int,
    bar_ms: int,
) -> list[dict[str, Any]]:
    """Keep bars whose close time is at or before ``now_ms``."""
    closed: list[dict[str, Any]] = []
    for row in rows:
        try:
            ts = int(row["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        if ts + int(bar_ms) <= int(now_ms):
            closed.append(row)
    return closed


def load_closed_4h(conn: Any, symbol: str, *, now_ms: int) -> list[dict[str, Any]]:
    """Closed 4h bars already stored for ``symbol``, oldest first."""
    rows = load_recent_ohlcv(conn, symbol, "4h", limit=FOUR_H_LOOKBACK)
    return closed_bars(rows, now_ms=now_ms, bar_ms=FOUR_H_MS)


def _ohlc_lists(rows: list[dict[str, Any]]) -> tuple[list[float], list[float]] | None:
    highs: list[float] = []
    lows: list[float] = []
    for row in rows:
        try:
            highs.append(float(row["high"]))
            lows.append(float(row["low"]))
        except (KeyError, TypeError, ValueError):
            return None
    return highs, lows


def _later_broke_high(rows: list[dict[str, Any]], index: int, level: float) -> bool:
    for row in rows[index + 1 :]:
        try:
            if float(row["high"]) > level:
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def _later_broke_low(rows: list[dict[str, Any]], index: int, level: float) -> bool:
    for row in rows[index + 1 :]:
        try:
            if float(row["low"]) < level:
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def nearest_unbroken_opposite_swing(
    *,
    side: str,
    entry: Decimal,
    candles_4h: list[dict[str, Any]],
) -> Decimal | None:
    """Nearest unbroken opposite 4h swing beyond ``entry``, or None."""
    parsed = _ohlc_lists(candles_4h)
    if parsed is None or len(candles_4h) < 2 * SWING_N + 1:
        return None
    highs, lows = parsed
    pivots = swing_pivots(highs, lows, SWING_N)
    entry_f = float(entry)
    side_l = side.lower()
    if side_l == "long":
        candidates: list[float] = []
        for pivot in pivots:
            if pivot.kind != "high" or pivot.price <= entry_f:
                continue
            if _later_broke_high(candles_4h, pivot.index, pivot.price):
                continue
            candidates.append(pivot.price)
        if not candidates:
            return None
        return Decimal(str(min(candidates)))
    if side_l == "short":
        candidates = []
        for pivot in pivots:
            if pivot.kind != "low" or pivot.price >= entry_f:
                continue
            if _later_broke_low(candles_4h, pivot.index, pivot.price):
                continue
            candidates.append(pivot.price)
        if not candidates:
            return None
        return Decimal(str(max(candidates)))
    return None


def fallback_four_r(*, side: str, entry: Decimal, stop: Decimal) -> Decimal | None:
    """Entry ± 4R using the initial stop distance. None when R is unknown."""
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    if side.lower() == "long":
        return entry + BACKUP_TP_R * risk
    if side.lower() == "short":
        return entry - BACKUP_TP_R * risk
    return None


def backup_tp_price(
    *,
    side: str,
    entry: Decimal,
    stop: Decimal,
    candles_4h: list[dict[str, Any]],
    tick: Decimal,
) -> Decimal | None:
    """Tick-rounded backup TP: unbroken opposite 4h swing, else 4R."""
    swing = nearest_unbroken_opposite_swing(side=side, entry=entry, candles_4h=candles_4h)
    raw = swing if swing is not None else fallback_four_r(side=side, entry=entry, stop=stop)
    if raw is None:
        return None
    rounded = round_level_to_tick(raw, tick, side=side, kind="target")
    if side.lower() == "long" and rounded <= entry:
        raw = fallback_four_r(side=side, entry=entry, stop=stop)
        if raw is None:
            return None
        rounded = round_level_to_tick(raw, tick, side=side, kind="target")
        if rounded <= entry:
            return None
    if side.lower() == "short" and rounded >= entry:
        raw = fallback_four_r(side=side, entry=entry, stop=stop)
        if raw is None:
            return None
        rounded = round_level_to_tick(raw, tick, side=side, kind="target")
        if rounded >= entry:
            return None
    return rounded


def backup_tp_from_db(
    conn: Any,
    *,
    symbol: str,
    side: str,
    entry: Decimal,
    stop: Decimal,
    tick: Decimal,
    now_ms: int,
) -> Decimal | None:
    """Load closed 4h bars and return the Main backup TP, or None."""
    try:
        candles = load_closed_4h(conn, symbol, now_ms=now_ms)
    except Exception:  # noqa: BLE001
        logger.warning("assist main backup TP: 4h bars unreadable symbol=%s", symbol.upper())
        candles = []
    return backup_tp_price(
        side=side,
        entry=entry,
        stop=stop,
        candles_4h=candles,
        tick=tick,
    )


def with_main_backup_tp(
    conn: Any,
    sized: SizedSignal,
    *,
    now_ms: int,
    tick: Decimal,
) -> SizedSignal:
    """Replace the 2R reference target with the Main backup TP."""
    tp = backup_tp_from_db(
        conn,
        symbol=sized.symbol,
        side=sized.side,
        entry=sized.entry,
        stop=sized.stop,
        tick=tick,
        now_ms=now_ms,
    )
    if tp is None:
        return sized
    return replace(sized, target=tp)
