"""Shared closed-1h trail advice for assist watch, menu, and move-stop tap."""

from __future__ import annotations

import logging
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Literal

import httpx

from jarvise_assist.main_backup_tp import closed_bars
from jarvise_assist.sizing import round_level_to_tick
from jarvise_ingest.indicators import atr as wilder_atr
from jarvise_paper.profit_lock import DEFAULT_BREAKEVEN_R, DEFAULT_FEE_BPS, trail_stop_with_source
from jarvise_trader.structure import swing_pivots

ONE_H_MS = 3_600_000
FIFTEEN_M_MS = 900_000
TRAIL_1H_LOOKBACK_BARS = 80
SWING_N = 2
TRAIL_ATR_MULT = Decimal("0.25")
ATR_PERIOD = 14
# Positions opened before this instant keep the previous +0.5R / +1R wick trail.
MAIN_TRAIL_SPEC_MS = 1_798_848_000_000  # 2027-01-02 00:00:00 UTC
_ENTRY_BAR_CACHE_MAX = 256
_ENTRY_BAR_FAIL_COOLDOWN_MS = 120_000
_ENTRY_BAR_FETCH_TIMEOUT_S = 5.0
TrailSource = Literal["breakeven", "trail"]
EntryBarTag = Literal["aligned", "open", "used", "empty"]

logger = logging.getLogger(__name__)

_ENTRY_BAR_CACHE: dict[tuple[str, int], tuple[float | None, float | None]] = {}
_ENTRY_BAR_FAIL_MEMO: dict[tuple[str, int], int] = {}


def fetch_entry_bar_15m(symbol: str, start_ms: int, until_ms: int) -> list[dict]:
    """Public GET 15m klines for the post-fill slice of the entry hour. No API key."""
    try:
        from jarvise_ingest.providers.binance_klines import fetch_klines_range

        with httpx.Client(timeout=_ENTRY_BAR_FETCH_TIMEOUT_S) as client:
            return fetch_klines_range(
                symbol,
                "15m",
                start_ms,
                until_ms=until_ms,
                page_limit=4,
                max_pages=1,
                client=client,
            )
    except Exception:
        logger.warning("assist trail_advice: entry-bar 15m fetch failed")
        return []


_ENTRY_BAR_FETCH: Callable[[str, int, int], list[dict]] = fetch_entry_bar_15m


def _remember_entry_bar_failure(cache_key: tuple[str, int], now_ms: int) -> None:
    if len(_ENTRY_BAR_FAIL_MEMO) >= _ENTRY_BAR_CACHE_MAX:
        _ENTRY_BAR_FAIL_MEMO.clear()
    _ENTRY_BAR_FAIL_MEMO[cache_key] = int(now_ms) + _ENTRY_BAR_FAIL_COOLDOWN_MS


def candle_extremes_after_entry(
    candles: list[dict[str, Any]],
    *,
    entry_time_ms: int,
    now_ms: int,
    bar_ms: int = ONE_H_MS,
) -> tuple[float | None, float | None]:
    """Best high/low of bars opened at or after entry and closed by now.

    Bars that opened before entry are excluded so pre-entry extremes cannot
    trip breakeven / 1R trail advice (same leak class as replay PR #179).
    """
    best_high: float | None = None
    best_low: float | None = None
    for row in candles:
        ts = int(row["timestamp"])
        close_ms = ts + int(bar_ms)
        if ts < int(entry_time_ms) or close_ms > int(now_ms):
            continue
        high = row.get("high")
        low = row.get("low")
        if high is not None:
            h = float(high)
            best_high = h if best_high is None else max(best_high, h)
        if low is not None:
            lo = float(low)
            best_low = lo if best_low is None else min(best_low, lo)
    return best_low, best_high


def entry_bar_extremes(
    *,
    symbol: str,
    entry_time_ms: int,
    now_ms: int,
    fetch: Callable[[str, int, int], list[dict]] | None = None,
) -> tuple[float | None, float | None]:
    """Low/high from closed 15m bars after the fill inside the entry hour.

    The 1h bar that contains the fill opens on the hour and is dropped by
    ``candle_extremes_after_entry`` unless the fill is exactly on the hour.
    Once that hour has closed, this fetches the public 15m slice from the
    first 15m open at or after the fill through the hour close.
    """
    bar_open = int(entry_time_ms) - int(entry_time_ms) % ONE_H_MS
    if int(entry_time_ms) == bar_open:
        return None, None
    bar_close = bar_open + ONE_H_MS
    if bar_close > int(now_ms):
        return None, None
    rem = int(entry_time_ms) % FIFTEEN_M_MS
    start = int(entry_time_ms) if rem == 0 else int(entry_time_ms) + (FIFTEEN_M_MS - rem)
    if start >= bar_close:
        return None, None

    cache_key = (symbol.upper(), int(entry_time_ms))
    cached = _ENTRY_BAR_CACHE.get(cache_key)
    if cached is not None:
        return cached
    retry_after = _ENTRY_BAR_FAIL_MEMO.get(cache_key)
    if retry_after is not None and int(now_ms) < retry_after:
        return None, None

    fetcher = fetch if fetch is not None else _ENTRY_BAR_FETCH
    try:
        rows = fetcher(symbol, start, bar_close)
    except Exception:
        logger.warning("assist trail_advice: entry-bar 15m fetch failed")
        _remember_entry_bar_failure(cache_key, now_ms)
        return None, None
    best_low: float | None = None
    best_high: float | None = None
    for row in rows:
        ts = int(row["timestamp"])
        if ts < int(entry_time_ms) or ts + FIFTEEN_M_MS > bar_close:
            continue
        high = row.get("high")
        low = row.get("low")
        if high is not None:
            h = float(high)
            best_high = h if best_high is None else max(best_high, h)
        if low is not None:
            lo = float(low)
            best_low = lo if best_low is None else min(best_low, lo)
    if best_low is None and best_high is None:
        _remember_entry_bar_failure(cache_key, now_ms)
        return None, None
    _ENTRY_BAR_FAIL_MEMO.pop(cache_key, None)
    if len(_ENTRY_BAR_CACHE) >= _ENTRY_BAR_CACHE_MAX:
        _ENTRY_BAR_CACHE.clear()
    _ENTRY_BAR_CACHE[cache_key] = (best_low, best_high)
    return best_low, best_high


def entry_bar_15m_label(
    *,
    symbol: str,
    entry_time_ms: int,
    now_ms: int,
) -> EntryBarTag:
    """Observability tag for the entry-hour 15m path (no secrets)."""
    bar_open = int(entry_time_ms) - int(entry_time_ms) % ONE_H_MS
    if int(entry_time_ms) == bar_open:
        return "aligned"
    if bar_open + ONE_H_MS > int(now_ms):
        return "open"
    if (symbol.upper(), int(entry_time_ms)) in _ENTRY_BAR_CACHE:
        return "used"
    return "empty"


def post_entry_extremes(
    candles_1h: list[dict[str, Any]],
    *,
    symbol: str,
    entry_time_ms: int,
    now_ms: int,
    fetch: Callable[[str, int, int], list[dict]] | None = None,
) -> tuple[float | None, float | None]:
    """Combine closed 1h post-entry extremes with the entry-hour 15m slice."""
    c_low, c_high = candle_extremes_after_entry(
        candles_1h,
        entry_time_ms=entry_time_ms,
        now_ms=now_ms,
        bar_ms=ONE_H_MS,
    )
    e_low, e_high = entry_bar_extremes(
        symbol=symbol,
        entry_time_ms=entry_time_ms,
        now_ms=now_ms,
        fetch=fetch,
    )
    best_low: float | None = None
    best_high: float | None = None
    for lo in (c_low, e_low):
        if lo is not None:
            best_low = lo if best_low is None else min(best_low, lo)
    for hi in (c_high, e_high):
        if hi is not None:
            best_high = hi if best_high is None else max(best_high, hi)
    return best_low, best_high


def loss_side_risk(*, side: str, entry: Decimal, stop: Decimal) -> Decimal:
    """Cash distance from entry to stop on the loss side; <= 0 means R is unknown.

    Long: entry − stop. Short: stop − entry. When the stop sits on the profit
    side of entry (e.g. after a same-side add past a kept initial_stop), callers
    must not invent R, 2R, progress, trail, or break-even advice.
    """
    if side == "long":
        return entry - stop
    return stop - entry


def trail_1h_since_ms(*, now_ms: int) -> int:
    """Open-time lower bound so ATR(14) and fractal 2/2 have history."""
    return int(now_ms) - TRAIL_1H_LOOKBACK_BARS * ONE_H_MS


def uses_legacy_main_trail(entry_time_ms: int) -> bool:
    """True when the position was already open before the Main trail spec."""
    return int(entry_time_ms) < MAIN_TRAIL_SPEC_MS


def trail_candles_since_ms(*, entry_time_ms: int, now_ms: int) -> int:
    """Legacy positions keep the entry-hour window; new entries load trail history."""
    if uses_legacy_main_trail(entry_time_ms):
        return int(entry_time_ms)
    return trail_1h_since_ms(now_ms=now_ms)


def _closed_1h(candles_1h: list[dict[str, Any]], *, now_ms: int) -> list[dict[str, Any]]:
    return closed_bars(candles_1h, now_ms=now_ms, bar_ms=ONE_H_MS)


def _favorable_travel(
    *,
    side: str,
    entry: Decimal,
    best_low: float | None,
    best_high: float | None,
) -> Decimal | None:
    if side == "long":
        if best_high is None:
            return None
        return Decimal(str(best_high)) - entry
    if best_low is None:
        return None
    return entry - Decimal(str(best_low))


def _breakeven_stop(*, side: str, entry: Decimal) -> Decimal:
    fee_mult = Decimal(str(DEFAULT_FEE_BPS)) / Decimal("10000")
    if side == "long":
        return entry * (Decimal("1") + fee_mult)
    return entry * (Decimal("1") - fee_mult)


def _stop_at_or_beyond_entry(*, side: str, entry: Decimal, current_stop: Decimal) -> bool:
    if side == "long":
        return current_stop >= entry
    return current_stop <= entry


def _latest_atr_1h(closed: list[dict[str, Any]]) -> Decimal | None:
    if not closed:
        return None
    stored = closed[-1].get("atr_14")
    if stored is not None:
        try:
            value = Decimal(str(stored))
        except Exception:  # noqa: BLE001
            value = Decimal("0")
        if value > 0:
            return value
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    for row in closed:
        try:
            highs.append(float(row["high"]))
            lows.append(float(row["low"]))
            closes.append(float(row["close"]))
        except (KeyError, TypeError, ValueError):
            return None
    series = wilder_atr(highs, lows, closes, ATR_PERIOD)
    last = series[-1] if series else None
    if last is None or last <= 0:
        return None
    return Decimal(str(last))


def _latest_confirmed_swing(
    closed: list[dict[str, Any]],
    *,
    kind: str,
) -> Decimal | None:
    if len(closed) < 2 * SWING_N + 1:
        return None
    highs: list[float] = []
    lows: list[float] = []
    for row in closed:
        try:
            highs.append(float(row["high"]))
            lows.append(float(row["low"]))
        except (KeyError, TypeError, ValueError):
            return None
    pivots = [pivot for pivot in swing_pivots(highs, lows, SWING_N) if pivot.kind == kind]
    if not pivots:
        return None
    return Decimal(str(pivots[-1].price))


def _swing_trail_stop(
    *,
    side: str,
    closed: list[dict[str, Any]],
    tick: Decimal,
    symbol: str,
) -> Decimal | None:
    if not closed:
        logger.info("assist trail_advice: skip trail; no closed 1h bars symbol=%s", symbol.upper())
        return None
    atr = _latest_atr_1h(closed)
    if atr is None:
        logger.info("assist trail_advice: skip trail; ATR(1h) unavailable symbol=%s", symbol.upper())
        return None
    if side == "long":
        swing = _latest_confirmed_swing(closed, kind="low")
        if swing is None:
            return None
        raw = swing - TRAIL_ATR_MULT * atr
    else:
        swing = _latest_confirmed_swing(closed, kind="high")
        if swing is None:
            return None
        raw = swing + TRAIL_ATR_MULT * atr
    return round_level_to_tick(raw, tick, side=side, kind="stop")


def current_trail_advice(
    *,
    side: str,
    entry: Decimal,
    initial_stop: Decimal,
    candles_1h: list[dict[str, Any]],
    entry_time_ms: int,
    now_ms: int,
    tick: Decimal,
    symbol: str,
    entry_bar_fetch: Callable[[str, int, int], list[dict]] | None = None,
    current_stop: Decimal | None = None,
) -> tuple[Decimal, TrailSource] | None:
    """Rounded breakeven or 1h swing-trail advice, or None.

    Break-even stays at +0.5R with the existing 20 bps fee buffer. Swing trail
    starts only after the resting stop is at entry, uses the latest confirmed
    1h fractal 2/2, and never loosens.
    """
    if loss_side_risk(side=side, entry=entry, stop=initial_stop) <= 0:
        return None
    best_low, best_high = post_entry_extremes(
        candles_1h,
        symbol=symbol,
        entry_time_ms=entry_time_ms,
        now_ms=now_ms,
        fetch=entry_bar_fetch,
    )
    if uses_legacy_main_trail(entry_time_ms):
        trail_pos = {
            "side": side,
            "entry_price": float(entry),
            "initial_stop_price": float(initial_stop),
            "stop_price": float(initial_stop),
        }
        legacy = trail_stop_with_source(trail_pos, best_low=best_low, best_high=best_high)
        if legacy is None:
            return None
        suggested, source = legacy
        if source not in {"breakeven", "trail"}:
            return None
        rounded = round_level_to_tick(Decimal(str(suggested)), tick, side=side, kind="stop")
        return rounded, source  # type: ignore[return-value]

    live_stop = current_stop if current_stop is not None else initial_stop
    risk = loss_side_risk(side=side, entry=entry, stop=initial_stop)
    favorable = _favorable_travel(side=side, entry=entry, best_low=best_low, best_high=best_high)

    if not _stop_at_or_beyond_entry(side=side, entry=entry, current_stop=live_stop):
        if favorable is None or favorable < Decimal(str(DEFAULT_BREAKEVEN_R)) * risk:
            return None
        rounded_be = round_level_to_tick(
            _breakeven_stop(side=side, entry=entry), tick, side=side, kind="stop"
        )
        return rounded_be, "breakeven"

    closed = _closed_1h(candles_1h, now_ms=now_ms)
    trail = _swing_trail_stop(side=side, closed=closed, tick=tick, symbol=symbol)
    if trail is None:
        return None
    return trail, "trail"
