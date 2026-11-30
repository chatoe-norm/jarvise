"""Public klines client. Unauthenticated GET only, closed bars only.

The transport is injected. This module does not open a default HTTP client, so
import and the default tests do not touch the network. Requests are built only
for the sources in ``jarvise_trader.sources``. ``CACHE_LIVE_PRICES`` does not
turn the forming candle into a stored bar: a row is cached only when its
close time is strictly before ``now_ms``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal

from jarvise_trader.filter import FilterError, decimal_text, ohlc_consistent
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import (
    PAGE_LIMIT,
    KlineSource,
    SourceError,
    assert_public_request,
    bars_required,
    closed_window,
    require_bar_times,
    require_closed_bar,
    require_interval,
    require_source,
    require_symbol,
)
from jarvise_trader.store import ClosedBar, TraderStore, TraderStoreError

# One page is 1000 bars. Twenty pages is well above the catalog fetch length.
MAX_PAGES = 20


class KlineError(RuntimeError):
    """Fetch or row rejected. The message does not include the row or the URL."""


def fetch_closed_klines(
    source_id: str,
    symbol: str,
    interval: str,
    *,
    transport: object,
    now_ms: int,
    store: TraderStore | None = None,
    settings: TraderSettings | None = None,
    limit: int | None = None,
    allow_partial: bool = False,
) -> tuple[ClosedBar, ...]:
    """Return closed bars for one declared source.

    A store that already holds every open time in the closed window is returned
    without calling ``transport``. The forming candle is not cached. A result
    shorter than the closed window raises ``incomplete_series`` unless
    ``allow_partial`` is true.
    """
    if not isinstance(allow_partial, bool):
        raise KlineError("bad_setting")
    if not callable(transport):
        raise KlineError("klines transport rejected")
    try:
        source = require_source(source_id)
    except SourceError:
        raise KlineError("undeclared kline source") from None
    try:
        symbol = require_symbol(symbol)
    except SourceError:
        raise KlineError("bad_symbol") from None
    try:
        require_interval(interval)
    except SourceError:
        raise KlineError("undeclared interval") from None
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise KlineError("bad_time")
    resolved = load_trader_settings(None) if settings is None else settings
    if not isinstance(resolved, TraderSettings):
        raise KlineError("settings_type")
    if resolved.CACHE_LIVE_PRICES not in {True, False}:
        raise KlineError("bad_setting")
    try:
        target = bars_required(interval, resolved) if limit is None else _require_limit(limit)
    except SourceError:
        raise KlineError("bad_setting") from None
    expected = closed_window(now_ms, interval, target)
    if expected[0] < 0:
        raise KlineError("bad_time")
    cached: tuple[ClosedBar, ...] | None = None
    if store is not None:
        cached = _cache_hit(store, source_id, symbol, interval, expected, now_ms)
    if cached is not None:
        ordered = cached
    else:
        collected = _fetch_pages(
            source,
            symbol,
            interval,
            transport,
            expected,
            now_ms,
        )
        ordered = tuple(collected[open_time] for open_time in expected if open_time in collected)
    if not allow_partial and not _series_complete(ordered, target):
        raise KlineError("incomplete_series")
    # Live/open prices are not bars. CACHE_LIVE_PRICES true or false does not
    # persist a candle whose close is still at or after now_ms.
    if cached is None and store is not None and ordered:
        store.upsert_klines(ordered, observed_ms=now_ms)
    return ordered


def _series_complete(bars: tuple[ClosedBar, ...], target: int) -> bool:
    """True when the closed window is full.

    The bars are the opens from ``closed_window`` that the fetch actually
    returned, in that order. That window is contiguous, so a result that has
    ``target`` bars cannot hide a gap. Length is the whole check.
    """
    return len(bars) == target


def _require_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise KlineError("bad_limit")
    try:
        closed_window(0, "1m", limit)
    except SourceError:
        raise KlineError("bad_limit") from None
    return limit


def _cache_hit(
    store: TraderStore,
    source_id: str,
    symbol: str,
    interval: str,
    expected: tuple[int, ...],
    now_ms: int,
) -> tuple[ClosedBar, ...] | None:
    try:
        found = store.get_klines(source_id, symbol, interval, start_ms=expected[0], end_ms=expected[-1])
    except (TraderStoreError, ValueError, TypeError):
        return None
    by_open = {bar.open_time: bar for bar in found}
    if any(open_time not in by_open for open_time in expected):
        return None
    bars = tuple(by_open[open_time] for open_time in expected)
    for bar in bars:
        try:
            require_closed_bar(bar.open_time, bar.close_time, interval, now_ms)
        except SourceError:
            return None
    return bars


def _fetch_pages(
    source: KlineSource,
    symbol: str,
    interval: str,
    transport: object,
    expected: tuple[int, ...],
    now_ms: int,
) -> dict[int, ClosedBar]:
    step = require_interval(interval)
    wanted = set(expected)
    collected: dict[int, ClosedBar] = {}
    cursor = expected[0]
    forming = expected[-1] + step
    pages = 0
    while len(collected) < len(expected) and cursor < forming:
        pages += 1
        if pages > MAX_PAGES:
            raise KlineError("too many kline pages")
        ask = min(PAGE_LIMIT, len(expected) - len(collected))
        url, params = _request(source, symbol, interval, ask, cursor)
        rows = _call_transport(transport, url, params)
        if not rows:
            break
        last_open = 0
        for row in rows:
            bar = _parse_row(source.source_id, symbol, interval, row)
            last_open = bar.open_time
            try:
                require_closed_bar(bar.open_time, bar.close_time, interval, now_ms)
            except SourceError as exc:
                if str(exc) == "bar_not_closed":
                    continue
                raise KlineError(str(exc)) from None
            if bar.open_time not in wanted:
                continue
            previous = collected.get(bar.open_time)
            if previous is not None and previous != bar:
                raise KlineError("duplicate_open")
            collected[bar.open_time] = bar
        next_cursor = last_open + step
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if len(rows) < ask:
            break
    return collected


def _request(
    source: KlineSource,
    symbol: str,
    interval: str,
    limit: int,
    start_time: int,
) -> tuple[str, dict[str, str]]:
    params = {
        "symbol": symbol,
        "interval": interval,
        "limit": str(limit),
        "startTime": str(start_time),
    }
    url = source.origin
    assert_public_request(url, params)
    return url, params


def _call_transport(transport: object, url: str, params: Mapping[str, str]) -> list[object]:
    try:
        raw = transport(url, params)  # type: ignore[operator]
    except Exception:
        raise KlineError("klines fetch failed") from None
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise KlineError("malformed kline row")
    return list(raw)


def _parse_row(source_id: str, symbol: str, interval: str, row: object) -> ClosedBar:
    if isinstance(row, (str, bytes)) or not isinstance(row, Sequence) or len(row) < 7:
        raise KlineError("malformed kline row")
    try:
        open_time, close_time = require_bar_times(_ms_field(row[0]), _ms_field(row[6]))
    except SourceError as exc:
        raise KlineError(str(exc)) from None
    try:
        prices = tuple(decimal_text(row[index]) for index in range(1, 6))
    except FilterError:
        raise KlineError("kline price rejected") from None
    if not ohlc_consistent(
        Decimal(prices[0]),
        Decimal(prices[1]),
        Decimal(prices[2]),
        Decimal(prices[3]),
    ):
        raise KlineError("bad_price")
    return ClosedBar(
        source=source_id,
        symbol=symbol,
        interval=interval,
        open_time=open_time,
        close_time=close_time,
        open=prices[0],
        high=prices[1],
        low=prices[2],
        close=prices[3],
        volume=prices[4],
    )


def _ms_field(value: object) -> int:
    if isinstance(value, bool):
        raise SourceError("bad_time")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise SourceError("bad_time")
