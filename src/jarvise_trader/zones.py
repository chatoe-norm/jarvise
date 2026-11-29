"""Support, resistance, pullback, and retest zones from structure plus ATR.

Swing pivots come from ``jarvise_trader.structure``. ATR is the value already
stored on the series. Support and resistance cluster prices that sit within
``ZONE_CLUSTER_GAP_ATR`` and keep clusters with at least ``ZONE_MIN_TOUCHES``.
A downtrend pullback requires a lower high. An uptrend pullback requires a
higher low. A retest is the broken swing: HH for a long, LL for a short.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from jarvise_trader.read_settings import catalog_float, catalog_int, require_settings
from jarvise_trader.regime import bar_ohlc
from jarvise_trader.settings import TraderSettings
from jarvise_trader.snapshot import SeriesSnapshot
from jarvise_trader.sources import SourceError, pivot_n_for
from jarvise_trader.structure import SwingPivot, describe_structure, swing_pivots

_KINDS = frozenset({"support", "resistance", "pullback", "retest"})


@dataclass(frozen=True, slots=True)
class PriceZone:
    """A price band. ``low == high`` is a single printed level."""

    kind: str
    low: float
    high: float
    touches: int
    timeframe: str

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError("bad_zone")
        if isinstance(self.low, bool) or isinstance(self.high, bool):
            raise TypeError("bad_zone")
        if not isinstance(self.low, (int, float)) or not isinstance(self.high, (int, float)):
            raise TypeError("bad_zone")
        low = float(self.low)
        high = float(self.high)
        if not math.isfinite(low) or not math.isfinite(high) or low <= 0 or high < low:
            raise ValueError("bad_zone")
        if isinstance(self.touches, bool) or not isinstance(self.touches, int) or self.touches < 1:
            raise ValueError("bad_zone")
        if not isinstance(self.timeframe, str) or self.timeframe == "":
            raise ValueError("bad_zone")
        object.__setattr__(self, "low", low)
        object.__setattr__(self, "high", high)


def build_zones(
    higher: SeriesSnapshot | None,
    lower: SeriesSnapshot | None,
    settings: TraderSettings,
    *,
    bias: str,
) -> tuple[PriceZone, ...]:
    """Build zones from the 4h series and optional 1h series.

    ``bias`` is the 4h direction (``TREND_UP`` / ``TREND_DOWN``). Other
    labels still produce support and resistance, without pullback or retest.
    """
    require_settings(settings)
    zones: list[PriceZone] = []
    for series in (higher, lower):
        zones.extend(_sr_zones(series, settings))
    if higher is not None and bias in {"TREND_UP", "TREND_DOWN"}:
        zones.extend(_structure_zones(higher, settings, bias))
    zones.sort(key=lambda zone: (zone.kind, zone.low, zone.high, zone.timeframe))
    return tuple(zones)


def _sr_zones(series: SeriesSnapshot | None, settings: TraderSettings) -> list[PriceZone]:
    parsed = _pivots(series, settings)
    if parsed is None:
        return []
    _highs, _lows, pivots, atr, interval = parsed
    gap = catalog_float(settings, "ZONE_CLUSTER_GAP_ATR")
    minimum = catalog_int(settings, "ZONE_MIN_TOUCHES")
    zones: list[PriceZone] = []
    for kind, prices in (
        ("resistance", [pivot.price for pivot in pivots if pivot.kind == "high"]),
        ("support", [pivot.price for pivot in pivots if pivot.kind == "low"]),
    ):
        for low, high, touches in _cluster(prices, atr, gap):
            if touches < minimum or low <= 0:
                continue
            zones.append(PriceZone(kind, low, high, touches, interval))
    return zones


def _structure_zones(
    series: SeriesSnapshot,
    settings: TraderSettings,
    bias: str,
) -> list[PriceZone]:
    parsed = _pivots(series, settings)
    if parsed is None:
        return []
    _highs, _lows, pivots, atr, interval = parsed
    structure = describe_structure(pivots)
    half = catalog_float(settings, "ARM_ATR") * atr
    zones: list[PriceZone] = []
    if bias == "TREND_DOWN" and structure.high_structure == "LH" and structure.last_high is not None:
        _append_band(zones, "pullback", structure.last_high.price, half, interval)
    if bias == "TREND_UP" and structure.low_structure == "HL" and structure.last_low is not None:
        _append_band(zones, "pullback", structure.last_low.price, half, interval)
    if bias == "TREND_DOWN" and structure.low_structure == "LL" and structure.previous_low is not None:
        _append_band(zones, "retest", structure.previous_low.price, half, interval)
    if bias == "TREND_UP" and structure.high_structure == "HH" and structure.previous_high is not None:
        _append_band(zones, "retest", structure.previous_high.price, half, interval)
    return zones


def series_atr(series: SeriesSnapshot | None) -> float | None:
    """Last stored ATR when it is a positive finite number."""
    if series is None:
        return None
    return _last_atr(series)


def _append_band(
    zones: list[PriceZone],
    kind: str,
    center: float,
    half: float,
    interval: str,
) -> None:
    low = center - half
    high = center + half
    if not math.isfinite(low) or not math.isfinite(high) or low <= 0 or high < low:
        return
    zones.append(PriceZone(kind, low, high, 1, interval))


def _pivots(
    series: SeriesSnapshot | None,
    settings: TraderSettings,
) -> tuple[list[float], list[float], list[SwingPivot], float, str] | None:
    if series is None or not series.bars:
        return None
    atr = _last_atr(series)
    if atr is None or atr <= 0:
        return None
    try:
        width = pivot_n_for(series.interval, settings)
    except SourceError:
        return None
    highs: list[float] = []
    lows: list[float] = []
    for bar in series.bars:
        ohlc = bar_ohlc(bar)
        if ohlc is None:
            return None
        _open, high, low, _close = ohlc
        highs.append(high)
        lows.append(low)
    pivots = swing_pivots(highs, lows, width)
    return highs, lows, list(pivots), atr, series.interval


def _last_atr(series: SeriesSnapshot) -> float | None:
    if not series.atr:
        return None
    value = series.atr[-1]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _cluster(prices: list[float], atr: float, gap_mult: float) -> list[tuple[float, float, int]]:
    if not prices or atr <= 0:
        return []
    ordered = sorted(prices)
    limit = gap_mult * atr
    groups: list[list[float]] = [[ordered[0]]]
    for price in ordered[1:]:
        if price - groups[-1][-1] <= limit:
            groups[-1].append(price)
        else:
            groups.append([price])
    return [(min(group), max(group), len(group)) for group in groups]
