"""N-bar swing pivots and a pure HH / HL / LH / LL label.

A swing high at index ``i`` exists when ``high[i]`` is strictly greater than
the ``n`` highs on each side. A swing low is the strict minimum on ``low``.
The pivot is returned only after the right-hand ``n`` bars exist.
``confirmed_at`` is ``i + n``, the bar that completes that window. Bars after
``confirmed_at`` are not part of the test. Equal neighboring highs are not a
swing high.

``describe_structure`` labels the last two confirmed swings of each kind.
A higher high is ``HH``, a lower high is ``LH``, a higher low is ``HL``, and
a lower low is ``LL``. Equal prices are unlabeled. This module does not
decide entries, exits, or mutex.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from jarvise_trader.series import as_price_pair, require_same_length, require_window

StructureLabel = Literal["HH", "LH", "HL", "LL"]


@dataclass(frozen=True, slots=True)
class SwingPivot:
    """One confirmed swing. ``confirmed_at`` is the right-window bar."""

    kind: Literal["high", "low"]
    index: int
    confirmed_at: int
    price: float

    def __post_init__(self) -> None:
        if self.kind not in {"high", "low"}:
            raise ValueError("kind must be high or low")
        if isinstance(self.index, bool) or not isinstance(self.index, int):
            raise TypeError("index must be an int")
        if isinstance(self.confirmed_at, bool) or not isinstance(self.confirmed_at, int):
            raise TypeError("confirmed_at must be an int")
        if self.confirmed_at < self.index:
            raise ValueError("confirmed_at must be >= index")
        if isinstance(self.price, bool) or not isinstance(self.price, (int, float)):
            raise TypeError("price must be a real number")
        if not math.isfinite(float(self.price)):
            raise ValueError("price must be finite")
        object.__setattr__(self, "price", float(self.price))


@dataclass(frozen=True, slots=True)
class MarketStructure:
    """Last two confirmed swings and the HH/LH and HL/LL labels."""

    last_high: SwingPivot | None
    previous_high: SwingPivot | None
    last_low: SwingPivot | None
    previous_low: SwingPivot | None
    high_structure: Literal["HH", "LH"] | None
    low_structure: Literal["HL", "LL"] | None


def swing_pivots(
    high: Sequence[object],
    low: Sequence[object],
    n: object,
) -> list[SwingPivot]:
    """Confirmed n-bar swings. Invalid prices yield an empty list."""
    window = require_window(n, "n")
    count = require_same_length((high, low))
    parsed = as_price_pair(high, low)
    if parsed is None:
        return []
    highs, lows = parsed
    found: list[SwingPivot] = []
    for index in range(window, count - window):
        left = slice(index - window, index)
        right = slice(index + 1, index + window + 1)
        if all(highs[index] > value for value in highs[left]) and all(
            highs[index] > value for value in highs[right]
        ):
            found.append(SwingPivot("high", index, index + window, highs[index]))
        if all(lows[index] < value for value in lows[left]) and all(
            lows[index] < value for value in lows[right]
        ):
            found.append(SwingPivot("low", index, index + window, lows[index]))
    return found


def _tail(points: Sequence[SwingPivot]) -> tuple[SwingPivot | None, SwingPivot | None]:
    if not points:
        return None, None
    if len(points) == 1:
        return points[0], None
    return points[-1], points[-2]


def _label(
    points: Sequence[SwingPivot],
    higher: Literal["HH", "HL"],
    lower: Literal["LH", "LL"],
) -> Literal["HH", "LH", "HL", "LL"] | None:
    if len(points) < 2:
        return None
    last = points[-1].price
    previous = points[-2].price
    if last > previous:
        return higher
    if last < previous:
        return lower
    return None


def describe_structure(pivots: Sequence[SwingPivot]) -> MarketStructure:
    """Label the last two confirmed highs and lows. Order is by pivot index."""
    ordered = sorted(pivots, key=lambda pivot: (pivot.index, pivot.confirmed_at))
    highs = [pivot for pivot in ordered if pivot.kind == "high"]
    lows = [pivot for pivot in ordered if pivot.kind == "low"]
    last_high, previous_high = _tail(highs)
    last_low, previous_low = _tail(lows)
    return MarketStructure(
        last_high=last_high,
        previous_high=previous_high,
        last_low=last_low,
        previous_low=previous_low,
        high_structure=_label(highs, "HH", "LH"),  # type: ignore[arg-type]
        low_structure=_label(lows, "HL", "LL"),  # type: ignore[arg-type]
    )


def market_structure(
    high: Sequence[object],
    low: Sequence[object],
    n: object,
) -> MarketStructure:
    """Swing pivots for ``n``, then the structure label."""
    return describe_structure(swing_pivots(high, low, n))
