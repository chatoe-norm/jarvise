"""Frozen snapshot builders for S3. No network and no ledger."""

from __future__ import annotations

from decimal import Decimal
from types import MappingProxyType

from jarvise_trader.filter import FilteredBar
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.snapshot import MarketSnapshot, SeriesSnapshot
from jarvise_trader.structure import MarketStructure

AS_OF = 1_700_000_000_000
EMPTY_STRUCTURE = MarketStructure(None, None, None, None, None, None)


def patched_settings(**overrides: object) -> TraderSettings:
    """Catalog defaults with explicit test overrides. Does not read the environment."""
    base = load_trader_settings(None)
    values = dict(base._values)
    values.update(overrides)
    return TraderSettings(_values=MappingProxyType(values))


def bar(
    index: int,
    open_: float,
    high: float,
    low: float,
    close: float,
) -> FilteredBar:
    start = index * 3_600_000
    return FilteredBar(
        open_time=start,
        close_time=start + 3_600_000,
        open=Decimal(str(open_)),
        high=Decimal(str(high)),
        low=Decimal(str(low)),
        close=Decimal(str(close)),
        volume=Decimal("1"),
    )


def _column(length: int, last: float, *, slope_from: float | None = None) -> tuple[float, ...]:
    values = [last] * length
    if slope_from is not None and length > 3:
        values[-1 - 3] = slope_from
        values[-1] = last
    return tuple(values)


def down_indicators(length: int, *, atr_last: float = 1.0) -> dict[str, tuple[float, ...]]:
    """Stored arrays for a clean 4h/1h/1d downtrend. Slope uses the catalog window of 3."""
    return {
        "ema_fast": _column(length, 102.0, slope_from=110.0),
        "ema_mid": _column(length, 108.0),
        "ema_slow": _column(length, 120.0),
        "atr": _column(length, atr_last),
        "plus_di": _column(length, 10.0),
        "minus_di": _column(length, 28.0),
        "adx": _column(length, 30.0),
    }


def up_indicators(length: int) -> dict[str, tuple[float, ...]]:
    return {
        "ema_fast": _column(length, 98.0, slope_from=90.0),
        "ema_mid": _column(length, 92.0),
        "ema_slow": _column(length, 80.0),
        "atr": _column(length, 1.0),
        "plus_di": _column(length, 28.0),
        "minus_di": _column(length, 10.0),
        "adx": _column(length, 30.0),
    }


def _anchor_bars(bars: tuple[FilteredBar, ...]) -> tuple[FilteredBar, ...]:
    """Shift a series so the last close is ``AS_OF``. Spacing is unchanged."""
    if not bars or any(not isinstance(item, FilteredBar) for item in bars):
        return bars
    shift = AS_OF - bars[-1].close_time
    if shift == 0:
        return bars
    return tuple(
        FilteredBar(
            open_time=item.open_time + shift,
            close_time=item.close_time + shift,
            open=item.open,
            high=item.high,
            low=item.low,
            close=item.close,
            volume=item.volume,
        )
        for item in bars
    )


def series(
    symbol: str,
    interval: str,
    bars: tuple[FilteredBar, ...],
    *,
    indicators: dict[str, tuple[float | None, ...]] | None = None,
    complete: bool = True,
    stale: bool = False,
    source: str = "binance_usdm_perp_trade",
    price_kind: str = "trade",
    anchor: bool = True,
) -> SeriesSnapshot:
    if anchor:
        bars = _anchor_bars(bars)
    count = len(bars)
    blank: tuple[float | None, ...] = tuple(None for _ in range(count))
    fields = indicators or {}
    return SeriesSnapshot(
        source=source,
        venue="binance",
        price_kind=price_kind,
        symbol=symbol,
        interval=interval,
        bars=bars,
        complete=complete,
        stale=stale,
        min_bars=1,
        ema_fast=fields.get("ema_fast", blank),
        ema_mid=fields.get("ema_mid", blank),
        ema_slow=fields.get("ema_slow", blank),
        atr=fields.get("atr", blank),
        plus_di=fields.get("plus_di", blank),
        minus_di=fields.get("minus_di", blank),
        adx=fields.get("adx", blank),
        structure=EMPTY_STRUCTURE,
    )


def flat_bars(count: int, close: float = 100.0) -> tuple[FilteredBar, ...]:
    return tuple(bar(index, close, close + 1, close - 1, close) for index in range(count))


def short_swing_bars(*, atr_note: float = 1.0) -> tuple[FilteredBar, ...]:
    """Twelve 4h bars with two nearby swing highs and no swing lows.

    Highs at index 2 (100) and index 7 (100.2) confirm under ``PIVOT_N_4H`` 2
    and cluster into one resistance band when ATR is 1. The last close is 100.10.
    """
    del atr_note
    bars: list[FilteredBar] = []
    for index in range(12):
        high = 99.0
        if index == 2:
            high = 100.0
        elif index == 7:
            high = 100.2
        elif index == 11:
            high = 100.15
        low = 90.0 + index * 0.1
        close = 100.10 if index == 11 else low
        bars.append(bar(index, close, high, low, close))
    return tuple(bars)


def trigger_short_bar() -> FilteredBar:
    """5m rejection: 50% upper wick, close back through the 100.1 midpoint."""
    return bar(0, 100, 101, 99, 100)


def invalidation_hold_bar() -> FilteredBar:
    """15m close still inside the resistance band."""
    return bar(0, 100.05, 100.10, 100.00, 100.05)


def short_symbol_series(symbol: str, *, atr_last: float = 1.0) -> tuple[SeriesSnapshot, ...]:
    higher = short_swing_bars()
    return (
        series(symbol, "1d", flat_bars(4), indicators=down_indicators(4, atr_last=atr_last)),
        series(symbol, "4h", higher, indicators=down_indicators(12, atr_last=atr_last)),
        series(symbol, "1h", flat_bars(4), indicators=down_indicators(4, atr_last=atr_last)),
        series(symbol, "15m", (invalidation_hold_bar(),)),
        series(symbol, "5m", (trigger_short_bar(),)),
    )


def short_market(*symbols: str, atr_last: float = 1.0) -> MarketSnapshot:
    rows: list[SeriesSnapshot] = []
    for symbol in symbols:
        rows.extend(short_symbol_series(symbol, atr_last=atr_last))
    return MarketSnapshot(
        snapshot_id="s3-short",
        as_of_ms=AS_OF,
        symbols=tuple(symbols),
        series=tuple(rows),
    )
