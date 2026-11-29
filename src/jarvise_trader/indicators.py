"""Pure EMA, Wilder ATR, and Wilder ADX / +DI / −DI.

No I/O. A non-finite sample, a bool, or a non-numeric sample makes the whole
result None (never a NaN number). OHLC prices below zero, or a bar with
high < low, are invalid and also all None. Zero prices are allowed. EMA is a
generic smoother and may be negative.

EMA
    Multiplier ``2 / (period + 1)``. The seed is the SMA of the first
    ``period`` samples, written at index ``period - 1``. Earlier outputs are
    None. ``period == 1`` reproduces the input.

ATR
    True range needs a previous close, so index 0 is always None. True range
    is ``max(high-low, abs(high-prev_close), abs(low-prev_close))``. The seed
    is the SMA of the first ``period`` true ranges, so the first ATR is at
    index ``period``. Later bars use Wilder's RMA:
    ``(prev * (period - 1) + tr) / period``.

    Compared with ``jarvise_ingest.indicators.atr``, which treats bar 0 true
    range as high-low and seeds at index ``period - 1``. This module waits
    for a previous close. S1 does not change ingest.

ADX
    +DM / −DM follow Welles Wilder: the larger positive move wins, and equal
    moves are both zero. +DI / −DI / DX start at index ``period`` (the same
    seed bar as ATR). ADX is a Wilder RMA of DX, so the first ADX is the SMA
    of the first ``period`` DX values, at index ``2 * period - 1``.

    When smoothed true range is 0, +DI / −DI / DX / ADX stay None (the ratio
    is undefined). When both DI are 0 and true range is positive, DX is 0
    and ADX can be 0.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from jarvise_trader.series import as_floats, as_ohlc, require_same_length, require_window


def ema(values: Sequence[object], period: object) -> list[float | None]:
    """Standard EMA. None until the SMA seed, then ``2/(period+1)`` smoothing."""
    window = require_window(period, "period")
    count = len(values)
    parsed = as_floats(values, allow_negative=True)
    if parsed is None:
        return [None] * count
    out: list[float | None] = [None] * count
    if count < window:
        return out
    multiplier = 2.0 / (window + 1)
    seed = sum(parsed[:window]) / window
    out[window - 1] = seed
    prev = seed
    for index in range(window, count):
        prev = (parsed[index] - prev) * multiplier + prev
        out[index] = prev
    return out


def _wilder_rma(samples: Sequence[float | None], period: int) -> list[float | None]:
    """Wilder RMA. None samples reset the seed. The seed is an SMA."""
    out: list[float | None] = [None] * len(samples)
    window: list[float] = []
    prev: float | None = None
    for index, sample in enumerate(samples):
        if sample is None:
            window = []
            prev = None
            continue
        if prev is None:
            window.append(sample)
            if len(window) == period:
                prev = sum(window) / period
                out[index] = prev
                window = []
            continue
        prev = (prev * (period - 1) + sample) / period
        out[index] = prev
    return out


def _true_ranges(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
) -> list[float | None]:
    count = len(closes)
    ranges: list[float | None] = [None] * count
    for index in range(1, count):
        ranges[index] = max(
            highs[index] - lows[index],
            abs(highs[index] - closes[index - 1]),
            abs(lows[index] - closes[index - 1]),
        )
    return ranges


def atr(
    high: Sequence[object],
    low: Sequence[object],
    close: Sequence[object],
    period: object = 14,
) -> list[float | None]:
    """Wilder ATR. None through index ``period - 1``; first value at ``period``."""
    window = require_window(period, "period")
    count = require_same_length((high, low, close))
    parsed = as_ohlc(high, low, close)
    if parsed is None:
        return [None] * count
    highs, lows, closes = parsed
    return _wilder_rma(_true_ranges(highs, lows, closes), window)


def _directional_moves(
    highs: Sequence[float],
    lows: Sequence[float],
) -> tuple[list[float | None], list[float | None]]:
    count = len(highs)
    plus: list[float | None] = [None] * count
    minus: list[float | None] = [None] * count
    for index in range(1, count):
        up = highs[index] - highs[index - 1]
        down = lows[index - 1] - lows[index]
        plus[index] = up if up > down and up > 0 else 0.0
        minus[index] = down if down > up and down > 0 else 0.0
    return plus, minus


@dataclass(frozen=True, slots=True)
class DirectionalMovement:
    """Wilder +DI, −DI, DX, and ADX. None until that series is defined."""

    plus_di: list[float | None]
    minus_di: list[float | None]
    dx: list[float | None]
    adx: list[float | None]


def _blank_movement(count: int) -> DirectionalMovement:
    return DirectionalMovement(
        [None] * count,
        [None] * count,
        [None] * count,
        [None] * count,
    )


def adx(
    high: Sequence[object],
    low: Sequence[object],
    close: Sequence[object],
    period: object = 14,
) -> DirectionalMovement:
    """Wilder +DI, −DI, DX, and ADX. First ADX is at index ``2*period-1``."""
    window = require_window(period, "period")
    count = require_same_length((high, low, close))
    parsed = as_ohlc(high, low, close)
    if parsed is None:
        return _blank_movement(count)
    highs, lows, closes = parsed
    tr_smooth = _wilder_rma(_true_ranges(highs, lows, closes), window)
    plus_raw, minus_raw = _directional_moves(highs, lows)
    plus_smooth = _wilder_rma(plus_raw, window)
    minus_smooth = _wilder_rma(minus_raw, window)
    plus_di: list[float | None] = [None] * count
    minus_di: list[float | None] = [None] * count
    dx: list[float | None] = [None] * count
    for index, (plus, minus, tr_value) in enumerate(zip(plus_smooth, minus_smooth, tr_smooth, strict=True)):
        if plus is None or minus is None or tr_value is None or tr_value == 0:
            continue
        plus_value = 100.0 * plus / tr_value
        minus_value = 100.0 * minus / tr_value
        plus_di[index] = plus_value
        minus_di[index] = minus_value
        total = plus_value + minus_value
        dx[index] = 0.0 if total == 0 else 100.0 * abs(plus_value - minus_value) / total
    return DirectionalMovement(plus_di, minus_di, dx, _wilder_rma(dx, window))
