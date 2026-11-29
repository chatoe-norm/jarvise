"""Finite-number checks for pure indicator inputs. No I/O."""

from __future__ import annotations

from collections.abc import Sequence


def require_window(value: object, name: str) -> int:
    """Return ``value`` when it is an int >= 1."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int >= 1")
    if value < 1:
        raise ValueError(f"{name} must be an int >= 1")
    return value


def require_same_length(columns: Sequence[Sequence[object]]) -> int:
    """Return the shared length, or raise when the columns differ."""
    lengths = {len(column) for column in columns}
    if len(lengths) != 1:
        raise ValueError("series lengths must match")
    return lengths.pop()


def as_floats(values: Sequence[object], *, allow_negative: bool) -> list[float] | None:
    """Copy ``values`` to floats, or return None if any sample is unusable.

    Non-finite numbers, bools, non-numeric samples, and integers that overflow
    ``float`` are unusable. Negative numbers are unusable unless
    ``allow_negative`` is true. Zero is allowed.
    """
    parsed: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            number = float(value)
        except OverflowError:
            return None
        if number != number or number in {float("inf"), float("-inf")}:
            return None
        if number < 0 and not allow_negative:
            return None
        parsed.append(number)
    return parsed


def as_price_pair(
    high: Sequence[object],
    low: Sequence[object],
) -> tuple[list[float], list[float]] | None:
    """Parse a high/low pair. None when a price is invalid or high < low."""
    highs = as_floats(high, allow_negative=False)
    lows = as_floats(low, allow_negative=False)
    if highs is None or lows is None:
        return None
    if any(bar_high < bar_low for bar_high, bar_low in zip(highs, lows, strict=True)):
        return None
    return highs, lows


def as_ohlc(
    high: Sequence[object],
    low: Sequence[object],
    close: Sequence[object],
) -> tuple[list[float], list[float], list[float]] | None:
    """Parse high/low/close. None when any price is invalid or high < low."""
    pair = as_price_pair(high, low)
    closes = as_floats(close, allow_negative=False)
    if pair is None or closes is None:
        return None
    return pair[0], pair[1], closes
