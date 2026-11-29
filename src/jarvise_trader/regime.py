"""Multi-timeframe regime from a market snapshot.

Labels are ``TREND_UP``, ``TREND_DOWN``, ``RANGE``, ``UNCLEAR``, and
``HIGH_VOL``. Indicator values are the arrays already stored on the series.
This module does not recompute Wilder ATR, ADX, or EMA.

``HIGH_VOL`` combines with a trend: ``label`` stays ``TREND_UP`` or
``TREND_DOWN`` and ``high_vol`` is true when the latest ATR is at least
``HIGH_VOL_X`` times the mean of the previous ``ATR_AVG_WINDOW`` finite ATR
samples. The latest bar is not part of that mean. When ATR is extended and
the directional read is ``RANGE`` or ``UNCLEAR``, ``label`` is ``HIGH_VOL``
and the setup is not tradable.

``1d``, ``4h``, and ``1h`` are always reported. Any other interval present
on the snapshot is reported too. Analysis-time frames prefer
``binance_usdm_perp_trade``, then mark, then spot. Two series with the same
priority are mixed and become ``UNCLEAR`` rather than an average. An
incomplete, stale, or misaligned series is ``UNCLEAR``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from jarvise_trader.filter import FilteredBar
from jarvise_trader.read_settings import catalog_float, catalog_int, require_settings
from jarvise_trader.settings import TraderSettings
from jarvise_trader.snapshot import MarketSnapshot, SeriesSnapshot

REQUIRED_INTERVALS = ("1d", "4h", "1h")
_TF_ORDER = {"1d": 0, "4h": 1, "1h": 2, "15m": 3, "5m": 4, "1m": 5}
_SOURCE_RANK = {
    "binance_usdm_perp_trade": 0,
    "binance_usdm_perp_mark": 1,
    "binance_spot": 2,
    "spot": 3,
}


@dataclass(frozen=True, slots=True)
class TimeframeRegime:
    """One timeframe read. ``tradable`` is true only for a clean trend."""

    symbol: str
    interval: str
    label: str
    direction: str
    high_vol: bool
    incomplete: bool
    stale: bool
    mixed: bool
    tradable: bool
    adx: float | None
    plus_di: float | None
    minus_di: float | None
    ema_slope: float | None
    ema_distance: float | None
    atr: float | None
    atr_pct: float | None
    close: float | None
    source: str | None


def pick_series(
    snapshot: MarketSnapshot,
    symbol: str,
    interval: str,
) -> tuple[SeriesSnapshot | None, bool]:
    """Pick one series. The bool is true when same-priority sources conflict."""
    if not isinstance(snapshot, MarketSnapshot):
        raise TypeError("market_type")
    rows = [item for item in snapshot.series if item.symbol == symbol and item.interval == interval]
    if not rows:
        return None, False

    def rank(item: SeriesSnapshot) -> tuple[int, str]:
        return (_SOURCE_RANK.get(item.source, 50), item.source)

    ordered = sorted(rows, key=rank)
    best = rank(ordered[0])[0]
    tied = [item for item in ordered if rank(item)[0] == best]
    if len(tied) > 1:
        return None, True
    return ordered[0], False


def classify_symbol(
    snapshot: MarketSnapshot,
    symbol: str,
    settings: TraderSettings,
) -> tuple[TimeframeRegime, ...]:
    """Classify required timeframes and any other intervals present."""
    require_settings(settings)
    if not isinstance(snapshot, MarketSnapshot):
        raise TypeError("market_type")
    present = [item.interval for item in snapshot.series if item.symbol == symbol]
    intervals = list(REQUIRED_INTERVALS)
    for interval in present:
        if interval not in intervals:
            intervals.append(interval)
    intervals.sort(key=lambda item: (_TF_ORDER.get(item, 50), item))
    rows: list[TimeframeRegime] = []
    for interval in intervals:
        chosen, mixed = pick_series(snapshot, symbol, interval)
        if mixed:
            rows.append(_blank(symbol, interval, mixed=True, incomplete=True, source=None))
        elif chosen is None:
            rows.append(_blank(symbol, interval, mixed=False, incomplete=True, source=None))
        else:
            rows.append(classify_series(chosen, settings))
    return tuple(rows)


def classify_series(series: SeriesSnapshot, settings: TraderSettings) -> TimeframeRegime:
    """Classify one labeled series from its stored indicator arrays."""
    require_settings(settings)
    if not isinstance(series, SeriesSnapshot):
        raise TypeError("series_type")
    if not series.bars:
        return _blank(
            series.symbol,
            series.interval,
            mixed=False,
            incomplete=True,
            stale=series.stale,
            source=series.source,
        )
    close = bar_close(series.bars[-1])
    if not _aligned(series):
        return _blank(
            series.symbol,
            series.interval,
            mixed=False,
            incomplete=True,
            stale=series.stale,
            source=series.source,
            close=close,
        )
    measured = _measure(series, settings, close)
    usable = series.complete and not series.stale
    if not usable:
        return _row(series, measured, "UNCLEAR", "UNCLEAR", False, not series.complete, series.stale)
    direction = measured["direction"]
    high_vol = bool(measured["high_vol"])
    label = "HIGH_VOL" if high_vol and direction not in {"TREND_UP", "TREND_DOWN"} else direction
    tradable = direction in {"TREND_UP", "TREND_DOWN"}
    return _row(series, measured, str(label), str(direction), high_vol, False, False, tradable)


def bar_close(bar: FilteredBar) -> float | None:
    """Finite non-negative close, or None."""
    try:
        number = float(bar.close)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def bar_ohlc(bar: FilteredBar) -> tuple[float, float, float, float] | None:
    """``(open, high, low, close)`` when the bar is a real OHLC print."""
    try:
        open_ = float(bar.open)
        high = float(bar.high)
        low = float(bar.low)
        close = float(bar.close)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(item) and item >= 0 for item in (open_, high, low, close)):
        return None
    if high < low or high < max(open_, close) or low > min(open_, close):
        return None
    return open_, high, low, close


def _aligned(series: SeriesSnapshot) -> bool:
    count = len(series.bars)
    arrays = (
        series.ema_fast,
        series.ema_mid,
        series.ema_slow,
        series.atr,
        series.plus_di,
        series.minus_di,
        series.adx,
    )
    return all(len(column) == count for column in arrays)


def _finite(value: float | None) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _measure(
    series: SeriesSnapshot,
    settings: TraderSettings,
    close: float | None,
) -> dict[str, float | str | bool | None]:
    adx = _finite(series.adx[-1]) if series.adx else None
    plus_di = _finite(series.plus_di[-1]) if series.plus_di else None
    minus_di = _finite(series.minus_di[-1]) if series.minus_di else None
    ema_fast = _finite(series.ema_fast[-1]) if series.ema_fast else None
    ema_mid = _finite(series.ema_mid[-1]) if series.ema_mid else None
    ema_slow = _finite(series.ema_slow[-1]) if series.ema_slow else None
    atr = _finite(series.atr[-1]) if series.atr else None
    if atr is not None and atr < 0:
        atr = None
    slope = _slope(series.ema_fast, catalog_int(settings, "EMA_SLOPE_BARS"))
    distance = None
    if close is not None and close > 0 and ema_fast is not None:
        distance = (close - ema_fast) / close
    atr_pct = atr / close if atr is not None and close is not None and close > 0 else None
    high_vol = _high_vol(series.atr, atr, catalog_int(settings, "ATR_AVG_WINDOW"), settings)
    direction = _direction(
        adx,
        plus_di,
        minus_di,
        close,
        ema_fast,
        ema_mid,
        ema_slow,
        slope,
        distance,
        settings,
    )
    return {
        "adx": adx,
        "plus_di": plus_di,
        "minus_di": minus_di,
        "ema_slope": slope,
        "ema_distance": distance,
        "atr": atr,
        "atr_pct": atr_pct,
        "close": close,
        "high_vol": high_vol,
        "direction": direction,
    }


def _slope(values: tuple[float | None, ...], bars: int) -> float | None:
    if bars < 1 or len(values) <= bars:
        return None
    last = _finite(values[-1])
    prev = _finite(values[-1 - bars])
    if last is None or prev is None or prev == 0:
        return None
    return (last - prev) / abs(prev)


def _high_vol(
    values: tuple[float | None, ...],
    latest: float | None,
    window: int,
    settings: TraderSettings,
) -> bool:
    if latest is None or window < 1:
        return False
    prior: list[float] = []
    for value in reversed(values[:-1]):
        number = _finite(value)
        if number is None or number < 0:
            continue
        prior.append(number)
        if len(prior) == window:
            break
    if len(prior) < window:
        return False
    baseline = sum(prior) / window
    if baseline <= 0:
        return False
    return latest >= catalog_float(settings, "HIGH_VOL_X") * baseline


def _direction(
    adx: float | None,
    plus_di: float | None,
    minus_di: float | None,
    close: float | None,
    ema_fast: float | None,
    ema_mid: float | None,
    ema_slow: float | None,
    slope: float | None,
    distance: float | None,
    settings: TraderSettings,
) -> str:
    if None in (adx, plus_di, minus_di, close, ema_fast, ema_mid, distance):
        return "UNCLEAR"
    assert adx is not None
    assert plus_di is not None
    assert minus_di is not None
    assert close is not None
    assert ema_fast is not None
    assert ema_mid is not None
    assert distance is not None
    trend = catalog_float(settings, "ADX_TREND")
    range_adx = catalog_float(settings, "ADX_RANGE")
    band = catalog_float(settings, "RANGE_EMA_PCT")
    up = (
        adx >= trend
        and plus_di > minus_di
        and slope is not None
        and slope > 0
        and close > ema_fast > ema_mid
        and (ema_slow is None or close > ema_slow)
    )
    down = (
        adx >= trend
        and minus_di > plus_di
        and slope is not None
        and slope < 0
        and close < ema_fast < ema_mid
        and (ema_slow is None or close < ema_slow)
    )
    if up:
        return "TREND_UP"
    if down:
        return "TREND_DOWN"
    if adx <= range_adx and abs(distance) <= band:
        return "RANGE"
    return "UNCLEAR"


def _blank(
    symbol: str,
    interval: str,
    *,
    mixed: bool,
    incomplete: bool,
    stale: bool = False,
    source: str | None,
    close: float | None = None,
) -> TimeframeRegime:
    return TimeframeRegime(
        symbol=symbol,
        interval=interval,
        label="UNCLEAR",
        direction="UNCLEAR",
        high_vol=False,
        incomplete=incomplete,
        stale=stale,
        mixed=mixed,
        tradable=False,
        adx=None,
        plus_di=None,
        minus_di=None,
        ema_slope=None,
        ema_distance=None,
        atr=None,
        atr_pct=None,
        close=close,
        source=source,
    )


def _row(
    series: SeriesSnapshot,
    measured: dict[str, float | str | bool | None],
    label: str,
    direction: str,
    high_vol: bool,
    incomplete: bool,
    stale: bool,
    tradable: bool = False,
) -> TimeframeRegime:
    def num(key: str) -> float | None:
        value = measured[key]
        return None if value is None else float(value)  # type: ignore[arg-type]

    return TimeframeRegime(
        symbol=series.symbol,
        interval=series.interval,
        label=label,
        direction=direction,
        high_vol=high_vol,
        incomplete=incomplete,
        stale=stale,
        mixed=False,
        tradable=tradable,
        adx=num("adx"),
        plus_di=num("plus_di"),
        minus_di=num("minus_di"),
        ema_slope=num("ema_slope"),
        ema_distance=num("ema_distance"),
        atr=num("atr"),
        atr_pct=num("atr_pct"),
        close=num("close"),
        source=series.source,
    )
