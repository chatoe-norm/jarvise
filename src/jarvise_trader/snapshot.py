"""Build a frozen market snapshot from an already-filtered payload.

Indicators and structure come from the S1 functions. A short series is marked
incomplete and is not padded. A gap drops every bar before the last break;
indicators use only the contiguous run that ends at the latest bar, and that
run must meet ``bars_required`` before the series is complete. This module
does not open ``jarvise.db``, does not size a position, and does not recommend
quantity or leverage.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from jarvise_trader.filter import FilteredBar, FilteredMarket, FilteredSeries, decimal_text
from jarvise_trader.indicators import adx, atr, ema
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import (
    SourceError,
    bars_required,
    label_for,
    pivot_n_for,
    require_closed_bar,
    require_interval,
    require_symbol,
)
from jarvise_trader.store import ClosedBar, TraderStore
from jarvise_trader.structure import MarketStructure, SwingPivot, describe_structure, swing_pivots


class SnapshotError(ValueError):
    """Snapshot input rejected. The message is a reason code."""


@dataclass(frozen=True, slots=True)
class SeriesSnapshot:
    """One labeled series plus S1 indicators.

    ``complete`` is true when the contiguous bars after the last gap are at
    least ``bars_required``. ``bars`` is that run, not the gapped prefix.
    """

    source: str
    venue: str
    price_kind: str
    symbol: str
    interval: str
    bars: tuple[FilteredBar, ...]
    complete: bool
    stale: bool
    min_bars: int
    ema_fast: tuple[float | None, ...]
    ema_mid: tuple[float | None, ...]
    ema_slow: tuple[float | None, ...]
    atr: tuple[float | None, ...]
    plus_di: tuple[float | None, ...]
    minus_di: tuple[float | None, ...]
    adx: tuple[float | None, ...]
    structure: MarketStructure


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    """Frozen filtered snapshot. There is no quantity, leverage, or account field."""

    snapshot_id: str
    as_of_ms: int
    symbols: tuple[str, ...]
    series: tuple[SeriesSnapshot, ...]

    def body(self) -> dict[str, object]:
        """JSON-ready document. Prices and indicator numbers are text or null."""
        content = _content(self)
        return {"snapshot_id": self.snapshot_id, **content}


def build_market_snapshot(
    market: FilteredMarket,
    *,
    settings: TraderSettings | None = None,
    klines: Sequence[FilteredSeries] = (),
    now_ms: int | None = None,
) -> MarketSnapshot:
    """Combine accepted series with already-fetched klines and compute S1 fields.

    ``now_ms`` defaults to the payload ``as_of_ms``. There is no wall-clock read.
    """
    if not isinstance(market, FilteredMarket):
        raise SnapshotError("market_type")
    resolved = load_trader_settings(None) if settings is None else settings
    if not isinstance(resolved, TraderSettings):
        raise SnapshotError("settings_type")
    if isinstance(klines, (str, bytes)) or not isinstance(klines, Sequence):
        raise SnapshotError("klines_type")
    extra: list[FilteredSeries] = []
    for item in klines:
        if not isinstance(item, FilteredSeries):
            raise SnapshotError("klines_type")
        extra.append(item)
    as_of = market.as_of_ms if now_ms is None else _now(now_ms)
    merged = _merge((*market.series, *extra), as_of)
    views = tuple(_view(series, resolved, as_of) for series in merged)
    symbols = tuple(sorted({view.symbol for view in views}))
    snapshot = MarketSnapshot(
        snapshot_id="",
        as_of_ms=as_of,
        symbols=symbols,
        series=views,
    )
    content = _content(snapshot)
    digest = hashlib.sha256(
        json.dumps(
            content,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    ).hexdigest()
    return MarketSnapshot(
        snapshot_id=digest,
        as_of_ms=as_of,
        symbols=symbols,
        series=views,
    )


def series_from_bars(bars: Sequence[ClosedBar]) -> FilteredSeries:
    """Label a closed kline result as one series. Mixed keys are rejected."""
    if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence) or not bars:
        raise SnapshotError("empty_klines")
    first = bars[0]
    if not isinstance(first, ClosedBar):
        raise SnapshotError("klines_type")
    converted: list[FilteredBar] = []
    for bar in bars:
        if not isinstance(bar, ClosedBar):
            raise SnapshotError("klines_type")
        if (bar.source, bar.symbol, bar.interval) != (first.source, first.symbol, first.interval):
            raise SnapshotError("mixed_series")
        converted.append(_filtered_from_closed(bar))
    try:
        venue, price_kind = label_for(first.source)
    except SourceError:
        raise SnapshotError("undeclared_source") from None
    ordered = tuple(sorted(converted, key=lambda item: item.open_time))
    return FilteredSeries(first.source, venue, price_kind, first.symbol, first.interval, ordered)


def persist_market_snapshot(store: TraderStore, snapshot: MarketSnapshot, *, stored_ms: int) -> str:
    """Write the snapshot document and its closed bars into the trader store."""
    if not isinstance(snapshot, MarketSnapshot):
        raise SnapshotError("market_type")
    store.save_snapshot(snapshot.snapshot_id, snapshot.as_of_ms, snapshot.body(), stored_ms)
    for series in snapshot.series:
        store.upsert_klines(tuple(_closed_from_filtered(series, bar) for bar in series.bars))
    return snapshot.snapshot_id


def _now(now_ms: object) -> int:
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise SnapshotError("bad_time")
    return now_ms


def _merge(series_list: Sequence[FilteredSeries], as_of: int) -> tuple[FilteredSeries, ...]:
    grouped: dict[tuple[str, str, str], dict[int, FilteredBar]] = {}
    meta: dict[tuple[str, str, str], tuple[str, str]] = {}
    for series in series_list:
        _require_declared_series(series)
        key = (series.source, series.symbol, series.interval)
        meta[key] = (series.venue, series.price_kind)
        bucket = grouped.setdefault(key, {})
        for bar in series.bars:
            try:
                require_closed_bar(bar.open_time, bar.close_time, series.interval, as_of)
            except SourceError as exc:
                raise SnapshotError(str(exc)) from None
            previous = bucket.get(bar.open_time)
            if previous is not None and previous != bar:
                raise SnapshotError("bar_conflict")
            bucket[bar.open_time] = bar
    merged: list[FilteredSeries] = []
    for key in sorted(grouped):
        source, symbol, interval = key
        venue, price_kind = meta[key]
        ordered = tuple(grouped[key][open_time] for open_time in sorted(grouped[key]))
        merged.append(FilteredSeries(source, venue, price_kind, symbol, interval, ordered))
    return tuple(merged)


def _require_declared_series(series: FilteredSeries) -> None:
    """Reject a series whose label is not the canonical one for its source."""
    try:
        venue, price_kind = label_for(series.source)
    except SourceError:
        raise SnapshotError("undeclared_source") from None
    if (series.venue, series.price_kind) != (venue, price_kind):
        raise SnapshotError("source_conflict")
    try:
        require_symbol(series.symbol)
    except SourceError:
        raise SnapshotError("bad_symbol") from None
    try:
        require_interval(series.interval)
    except SourceError:
        raise SnapshotError("bad_setting") from None


def _contiguous_suffix(bars: tuple[FilteredBar, ...], step: int) -> tuple[FilteredBar, ...]:
    """Return the run that ends at the last bar and has no missing interval."""
    start = 0
    for index in range(1, len(bars)):
        if bars[index].open_time - bars[index - 1].open_time != step:
            start = index
    return bars[start:]


def _view(series: FilteredSeries, settings: TraderSettings, as_of: int) -> SeriesSnapshot:
    try:
        minimum = bars_required(series.interval, settings)
        stale_bars = _catalog_int(settings.DATA_STALE_BARS)
        width = pivot_n_for(series.interval, settings)
        step = require_interval(series.interval)
    except SourceError:
        raise SnapshotError("bad_setting") from None
    usable = _contiguous_suffix(series.bars, step)
    count = len(usable)
    last_close = usable[-1].close_time if usable else None
    stale = last_close is None or as_of - last_close > stale_bars * step
    highs = [_float_price(bar.high) for bar in usable]
    lows = [_float_price(bar.low) for bar in usable]
    closes = [_float_price(bar.close) for bar in usable]
    movement = adx(highs, lows, closes, _catalog_int(settings.ADX_PERIOD))
    pivots = swing_pivots(highs, lows, width)
    return SeriesSnapshot(
        source=series.source,
        venue=series.venue,
        price_kind=series.price_kind,
        symbol=series.symbol,
        interval=series.interval,
        bars=usable,
        complete=count >= minimum,
        stale=stale,
        min_bars=minimum,
        ema_fast=tuple(ema(closes, _catalog_int(settings.EMA_FAST))),
        ema_mid=tuple(ema(closes, _catalog_int(settings.EMA_MID))),
        ema_slow=tuple(ema(closes, _catalog_int(settings.EMA_SLOW))),
        atr=tuple(atr(highs, lows, closes, _catalog_int(settings.ATR_PERIOD))),
        plus_di=tuple(movement.plus_di),
        minus_di=tuple(movement.minus_di),
        adx=tuple(movement.adx),
        structure=describe_structure(pivots),
    )


def _catalog_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SnapshotError("bad_setting")
    return value


def _float_price(value: Decimal) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise SnapshotError("bad_price")
    return number


def _content(snapshot: MarketSnapshot) -> dict[str, object]:
    return {
        "kind": "trader_market_snapshot",
        "version": 1,
        "as_of_ms": snapshot.as_of_ms,
        "symbols": list(snapshot.symbols),
        "series": [_series_body(series) for series in snapshot.series],
    }


def _series_body(series: SeriesSnapshot) -> dict[str, object]:
    return {
        "source": series.source,
        "venue": series.venue,
        "price_kind": series.price_kind,
        "symbol": series.symbol,
        "interval": series.interval,
        "complete": series.complete,
        "stale": series.stale,
        "min_bars": series.min_bars,
        "bar_count": len(series.bars),
        "bars": [_bar_body(bar) for bar in series.bars],
        "ema_fast": _numbers(series.ema_fast),
        "ema_mid": _numbers(series.ema_mid),
        "ema_slow": _numbers(series.ema_slow),
        "atr": _numbers(series.atr),
        "plus_di": _numbers(series.plus_di),
        "minus_di": _numbers(series.minus_di),
        "adx": _numbers(series.adx),
        "structure": _structure_body(series.structure),
    }


def _bar_body(bar: FilteredBar) -> dict[str, object]:
    return {
        "open_time": bar.open_time,
        "close_time": bar.close_time,
        "open": decimal_text(bar.open),
        "high": decimal_text(bar.high),
        "low": decimal_text(bar.low),
        "close": decimal_text(bar.close),
        "volume": decimal_text(bar.volume),
    }


def _numbers(values: tuple[float | None, ...]) -> list[str | None]:
    return [None if value is None else format(value, ".12g") for value in values]


def _structure_body(structure: MarketStructure) -> dict[str, object]:
    return {
        "high_structure": structure.high_structure,
        "low_structure": structure.low_structure,
        "last_high": _pivot_body(structure.last_high),
        "previous_high": _pivot_body(structure.previous_high),
        "last_low": _pivot_body(structure.last_low),
        "previous_low": _pivot_body(structure.previous_low),
    }


def _pivot_body(pivot: SwingPivot | None) -> dict[str, object] | None:
    if pivot is None:
        return None
    return {
        "kind": pivot.kind,
        "index": pivot.index,
        "confirmed_at": pivot.confirmed_at,
        "price": format(pivot.price, ".12g"),
    }


def _filtered_from_closed(bar: ClosedBar) -> FilteredBar:
    return FilteredBar(
        open_time=bar.open_time,
        close_time=bar.close_time,
        open=Decimal(bar.open),
        high=Decimal(bar.high),
        low=Decimal(bar.low),
        close=Decimal(bar.close),
        volume=Decimal(bar.volume),
    )


def _closed_from_filtered(series: SeriesSnapshot, bar: FilteredBar) -> ClosedBar:
    return ClosedBar(
        source=series.source,
        symbol=series.symbol,
        interval=series.interval,
        open_time=bar.open_time,
        close_time=bar.close_time,
        open=decimal_text(bar.open),
        high=decimal_text(bar.high),
        low=decimal_text(bar.low),
        close=decimal_text(bar.close),
        volume=decimal_text(bar.volume),
    )
