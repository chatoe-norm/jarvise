"""Point-in-time bars, coverage, and the chunked public-kline fetch.

``known_at`` is the one closed-bar predicate:

    open_time + interval_ms <= decision_ts

``coin_trend_gates.closed_before`` keeps a 4h bar when
``open_ms + FOUR_H_MS <= created_at_ms``. That is this predicate with the
4h length.

``sources.closed_window`` returns the last ``count`` opens whose Binance
close time (``open + interval - 1``) is strictly before ``now_ms``. The bar
that contains ``now_ms`` is the forming bar. When ``now_ms`` is on a
boundary, that boundary is the forming open, so the previous bar is included.
That previous bar closes at ``now_ms``, which is ``open + interval <= now_ms``.
The two checks select the same bars.

The loader does not read the wall clock. Coverage never inserts a bar for a
missing open. It accepts only ``ClosedBar`` and ``SpotBar``. A ``SpotBar``
has no source field; it counts only when the requested source is the
``EVAL_PRICE_SOURCE_GATES`` catalog default. The fetcher writes with
``insert_or_ignore_klines`` and then reads the cache back.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from jarvise_trader.eval.bounds import catalog_default, catalog_int_bounds
from jarvise_trader.eval.cards import EvalCard, FundingRow, SpotBar
from jarvise_trader.klines import fetch_closed_klines
from jarvise_trader.settings import TraderSettings
from jarvise_trader.sources import (
    MAX_BARS,
    SourceError,
    closed_window,
    require_closed_bar,
    require_interval,
    require_source,
    require_symbol,
)
from jarvise_trader.store import ClosedBar, TraderStore, open_trader_store

# UTC day length. The lookback count is RANK_BACKTEST_LOOKBACK_DAYS.
DAY_MS = 86_400_000


class EvalConfigError(ValueError):
    """A resolved setting cannot be used. The message is a code."""


class EvalDataError(ValueError):
    """A point-in-time read failed closed. The message is a code."""


@dataclass(frozen=True, slots=True)
class SpanExclusion:
    """One source, symbol, interval, and window that is left out of the run."""

    source: str
    symbol: str
    interval: str
    start_ms: int
    end_ms: int
    present: int
    expected: int
    reason: str
    gap_opens: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class FetchResult:
    """Windows that were planned, how many missed the cache, and the cache read-back."""

    windows: tuple[tuple[int, int], ...]
    fetched_windows: int
    bars: tuple[ClosedBar, ...]


@dataclass(frozen=True, slots=True)
class PointInTime:
    """Bars, prior card, and funding visible at one decision time.

    Outcome rows are not an input.
    """

    bars: tuple[SpotBar, ...]
    prior: EvalCard | None
    funding: FundingRow | None


def known_at(open_time: int, interval_ms: int, decision_ts: int) -> bool:
    """True when the bar's close instant is at or before ``decision_ts``."""
    if type(open_time) is not int or type(interval_ms) is not int or type(decision_ts) is not int:
        raise EvalDataError("bad_time")
    if open_time < 0 or interval_ms <= 0 or decision_ts < 0:
        raise EvalDataError("bad_time")
    return open_time + interval_ms <= decision_ts


def expected_opens(start_ms: int, end_ms: int, interval_ms: int) -> tuple[int, ...]:
    """Aligned opens in ``[start_ms, end_ms)`` whose close instant is ``<= end_ms``.

    ``end_ms`` is exclusive as a close boundary: a bar that closes at
    ``end_ms`` is included, and the bar that opens at ``end_ms`` is not.
    """
    if type(start_ms) is not int or type(end_ms) is not int or type(interval_ms) is not int:
        raise EvalDataError("bad_time")
    if interval_ms <= 0 or start_ms < 0 or end_ms < 0:
        raise EvalDataError("bad_time")
    if start_ms >= end_ms:
        return ()
    if start_ms % interval_ms == 0:
        first = start_ms
    else:
        first = start_ms + (interval_ms - start_ms % interval_ms)
    boundary = end_ms - (end_ms % interval_ms)
    if first >= boundary:
        return ()
    count = (boundary - first) // interval_ms
    return tuple(first + index * interval_ms for index in range(count))


def resolve_eval_window(settings: TraderSettings, *, lock_date_ms: int | None) -> tuple[int, int]:
    """Return ``[start, end)``. Both catalog bounds of 0 need ``lock_date_ms``.

    The lock date is not read from the clock. One zero bound and one positive
    bound is ``window_incomplete``. ``start >= end`` is ``window_order``.
    """
    if not isinstance(settings, TraderSettings):
        raise EvalConfigError("settings_type")
    start = settings.EVAL_WINDOW_START_MS
    end = settings.EVAL_WINDOW_END_MS
    if type(start) is not int or type(end) is not int:
        raise EvalConfigError("window_type")
    if start == 0 and end == 0:
        if type(lock_date_ms) is not int or lock_date_ms < 0:
            raise EvalConfigError("window_lock_required")
        days = settings.RANK_BACKTEST_LOOKBACK_DAYS
        if type(days) is not int or days < 1:
            raise EvalConfigError("lookback")
        span = days * DAY_MS
        if lock_date_ms < span:
            raise EvalConfigError("window_lock_before_lookback")
        return lock_date_ms - span, lock_date_ms
    if start == 0 or end == 0:
        raise EvalConfigError("window_incomplete")
    if start >= end:
        raise EvalConfigError("window_order")
    return start, end


def require_decision_step(step_min: object, sim_tf: object) -> int:
    """Require ``step_min`` to be a positive multiple of ``sim_tf``."""
    if type(step_min) is not int or not isinstance(sim_tf, str):
        raise EvalConfigError("decision_step")
    try:
        step_ms = require_interval(sim_tf)
    except SourceError:
        raise EvalConfigError("sim_tf") from None
    interval_min = step_ms // 60_000
    if interval_min < 1 or step_min % interval_min != 0:
        raise EvalConfigError("decision_step_not_multiple")
    lower, upper = catalog_int_bounds("EVAL_DECISION_STEP_MIN")
    if step_min < lower or step_min > upper:
        raise EvalConfigError("decision_step_bounds")
    return step_min


def require_chunk_bars(chunk: object) -> int:
    """Require a chunk in ``1 .. sources.MAX_BARS``."""
    if type(chunk) is not int or chunk < 1 or chunk > MAX_BARS:
        raise EvalConfigError("chunk_bounds")
    return chunk


def plan_fetch_windows(
    start_ms: int,
    end_ms: int,
    interval: str,
    chunk_bars: int,
) -> tuple[tuple[int, int], ...]:
    """Return ``(now_ms, limit)`` pairs, newest window first.

    Each ``limit`` is at most ``chunk_bars`` and at most ``MAX_BARS``.
    ``closed_window(now_ms, interval, limit)`` is that chunk. The union is
    ``expected_opens(start_ms, end_ms, interval_ms)``.
    """
    step = require_interval(interval)
    chunk = require_chunk_bars(chunk_bars)
    remaining = expected_opens(start_ms, end_ms, step)
    windows: list[tuple[int, int]] = []
    while remaining:
        size = min(chunk, len(remaining))
        take = remaining[-size:]
        windows.append((take[-1] + step, size))
        remaining = remaining[:-size]
    return tuple(windows)


def prior_card(
    cards: Sequence[EvalCard],
    *,
    symbol: str,
    side: str,
    decision_ts: int,
) -> EvalCard | None:
    """Latest same symbol and side with ``created_at_ms`` strictly before ``decision_ts``.

    A tie on ``created_at_ms`` keeps the greater id.
    """
    if type(decision_ts) is not int or decision_ts < 0:
        raise EvalDataError("bad_time")
    chosen: EvalCard | None = None
    for card in cards:
        if not isinstance(card, EvalCard):
            raise EvalDataError("card_type")
        if card.symbol != symbol or card.side != side or card.created_at_ms >= decision_ts:
            continue
        if chosen is None or (card.created_at_ms, card.id) > (chosen.created_at_ms, chosen.id):
            chosen = card
    return chosen


def funding_at(
    rows: Sequence[FundingRow],
    *,
    symbol: str,
    decision_ts: int,
) -> FundingRow | None:
    """Latest rate with ``at_ms <= decision_ts``. A conflicting tie raises."""
    if type(decision_ts) is not int or decision_ts < 0:
        raise EvalDataError("bad_time")
    chosen: FundingRow | None = None
    for row in rows:
        if not isinstance(row, FundingRow):
            raise EvalDataError("funding_type")
        if row.symbol != symbol or row.at_ms > decision_ts:
            continue
        if chosen is not None and row.at_ms == chosen.at_ms and row.rate != chosen.rate:
            raise EvalDataError(f"funding_conflict symbol={symbol} at_ms={row.at_ms}")
        if chosen is None or row.at_ms > chosen.at_ms:
            chosen = row
    return chosen


def select_known_spot(bars: Sequence[SpotBar], *, decision_ts: int) -> tuple[SpotBar, ...]:
    """Spot bars whose close instant is at or before ``decision_ts``."""
    if type(decision_ts) is not int:
        raise EvalDataError("bad_time")
    chosen: list[SpotBar] = []
    for bar in bars:
        if not isinstance(bar, SpotBar):
            raise EvalDataError("bar_type")
        try:
            step = require_interval(bar.interval)
        except SourceError:
            raise EvalDataError("undeclared_interval") from None
        if known_at(bar.open_time, step, decision_ts):
            chosen.append(bar)
    chosen.sort(key=lambda item: (item.interval, item.symbol, item.open_time))
    return tuple(chosen)


def select_known_cached(bars: Sequence[ClosedBar], *, decision_ts: int) -> tuple[ClosedBar, ...]:
    """Cached bars whose close instant is at or before ``decision_ts``."""
    if type(decision_ts) is not int:
        raise EvalDataError("bad_time")
    chosen: list[ClosedBar] = []
    for bar in bars:
        if not isinstance(bar, ClosedBar):
            raise EvalDataError("bar_type")
        try:
            step = require_interval(bar.interval)
        except SourceError:
            raise EvalDataError("undeclared_interval") from None
        if known_at(bar.open_time, step, decision_ts):
            chosen.append(bar)
    chosen.sort(key=lambda item: (item.source, item.interval, item.symbol, item.open_time))
    return tuple(chosen)


def point_in_time(
    *,
    cards: Sequence[EvalCard],
    bars: Sequence[SpotBar],
    funding: Sequence[FundingRow],
    symbol: str,
    side: str,
    decision_ts: int,
) -> PointInTime:
    """Decision view. Outcome rows are not accepted and cannot change this."""
    symbol_bars = tuple(bar for bar in bars if isinstance(bar, SpotBar) and bar.symbol == symbol)
    if len(symbol_bars) != len([bar for bar in bars if getattr(bar, "symbol", None) == symbol]):
        raise EvalDataError("bar_type")
    for bar in bars:
        if not isinstance(bar, SpotBar):
            raise EvalDataError("bar_type")
    return PointInTime(
        bars=select_known_spot(symbol_bars, decision_ts=decision_ts),
        prior=prior_card(cards, symbol=symbol, side=side, decision_ts=decision_ts),
        funding=funding_at(funding, symbol=symbol, decision_ts=decision_ts),
    )


def assess_coverage(
    bars: Sequence[object],
    *,
    source: str,
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    min_pct: float,
) -> tuple[tuple[object, ...], SpanExclusion | None]:
    """Return the real bars when the span passes, or an empty tuple and the exclusion.

    An interior gap excludes the span even when the percentage would pass.
    Missing opens are reported and not filled. ``bars`` is not modified.
    Only a ``ClosedBar`` or a ``SpotBar`` is accepted. A ``ClosedBar`` must
    name this source, symbol, and interval. A ``SpotBar`` counts only for the
    ledger spot source. Anything else raises ``bar_type``. A known bar for
    another series raises ``series_mismatch`` and is not counted. No bars
    for this series is ``no_bars``, which is an exclusion. Two different
    bars with one ``open_time`` raise ``duplicate_open``. Identical copies
    collapse.
    """
    if isinstance(min_pct, bool) or not isinstance(min_pct, (int, float)):
        raise EvalDataError("coverage_pct")
    try:
        step = require_interval(interval)
    except SourceError:
        raise EvalDataError("undeclared_interval") from None
    expected = expected_opens(start_ms, end_ms, step)
    if not expected:
        return (), _exclusion(source, symbol, interval, start_ms, end_ms, 0, 0, "empty_window", ())
    spot_source = _ledger_spot_source()
    matched: list[object] = []
    for bar in bars:
        if not _same_series(bar, source, symbol, interval, spot_source):
            raise EvalDataError("series_mismatch")
        matched.append(bar)
    if not matched:
        return (), _exclusion(
            source, symbol, interval, start_ms, end_ms, 0, len(expected), "no_bars", expected
        )
    by_open: dict[int, object] = {}
    for bar in matched:
        open_time = _open_time_of(bar)
        previous = by_open.get(open_time)
        if previous is None:
            by_open[open_time] = bar
            continue
        if _bar_signature(previous) != _bar_signature(bar):
            raise EvalDataError("duplicate_open")
    missing = tuple(open_time for open_time in expected if open_time not in by_open)
    interior = _interior_gaps(expected, set(by_open))
    present = len(expected) - len(missing)
    if interior:
        return (), _exclusion(
            source, symbol, interval, start_ms, end_ms, present, len(expected), "interior_gap", interior
        )
    if not _pct_ok(present, len(expected), float(min_pct)):
        return (), _exclusion(
            source, symbol, interval, start_ms, end_ms, present, len(expected), "below_coverage", missing
        )
    return tuple(by_open[open_time] for open_time in expected if open_time in by_open), None


def open_eval_store(settings: TraderSettings) -> TraderStore:
    """Open ``EVAL_STORE_PATH``. The store still refuses a jarvise name or a ``.db`` suffix."""
    if not isinstance(settings, TraderSettings):
        raise EvalConfigError("settings_type")
    path = settings.EVAL_STORE_PATH
    if not isinstance(path, str) or path.strip() == "":
        raise EvalConfigError("store_path")
    return open_trader_store(path)


def fetch_cached_klines(
    source_id: str,
    symbol: str,
    interval: str,
    *,
    start_ms: int,
    end_ms: int,
    transport: object,
    store: TraderStore,
    settings: TraderSettings,
    sleep: Callable[[int], None] | None = None,
) -> FetchResult:
    """Fill missing chunks from an injected transport, then read the cache.

    Refuses a Binance or bot-token name, refuses ``EVAL_FETCH_ON`` false, and
    refuses a missing transport. A chunk already in the cache does not call
    the transport. Writes go through ``insert_or_ignore_klines``.
    """
    from jarvise_trader.startup import ensure_trader_process_env

    ensure_trader_process_env()
    if not isinstance(settings, TraderSettings):
        raise EvalConfigError("settings_type")
    if settings.EVAL_FETCH_ON is not True:
        raise EvalConfigError("fetch_off")
    if not callable(transport):
        raise EvalConfigError("transport_required")
    if not isinstance(store, TraderStore):
        raise EvalConfigError("store_type")
    chunk = require_chunk_bars(settings.EVAL_FETCH_CHUNK_BARS)
    pause = settings.EVAL_FETCH_PAUSE_MS
    if type(pause) is not int or pause < 0:
        raise EvalConfigError("pause")
    try:
        require_source(source_id)
        require_symbol(symbol)
        step = require_interval(interval)
    except SourceError as exc:
        raise EvalConfigError(str(exc)) from None
    if type(start_ms) is not int or type(end_ms) is not int or start_ms < 0 or start_ms >= end_ms:
        raise EvalConfigError("fetch_window")
    windows = plan_fetch_windows(start_ms, end_ms, interval, chunk)
    sleeper = _sleep_ms if sleep is None else sleep
    fetched = 0
    for index, (now_ms, limit) in enumerate(windows):
        expected = closed_window(now_ms, interval, limit)
        if _cache_complete(store, source_id, symbol, interval, expected, now_ms):
            continue
        fetched += 1
        loaded = fetch_closed_klines(
            source_id,
            symbol,
            interval,
            transport=transport,
            now_ms=now_ms,
            store=None,
            settings=settings,
            limit=limit,
            allow_partial=True,
        )
        store.insert_or_ignore_klines(loaded, observed_ms=now_ms)
        if pause > 0 and index < len(windows) - 1:
            sleeper(pause)
    opens = expected_opens(start_ms, end_ms, step)
    if not opens:
        read_back: tuple[ClosedBar, ...] = ()
    else:
        wanted = set(opens)
        read_back = tuple(
            bar
            for bar in store.get_klines(source_id, symbol, interval, start_ms=opens[0], end_ms=opens[-1])
            if bar.open_time in wanted
        )
    return FetchResult(windows=windows, fetched_windows=fetched, bars=read_back)


def _sleep_ms(pause_ms: int) -> None:
    time.sleep(pause_ms / 1000)


def _cache_complete(
    store: TraderStore,
    source_id: str,
    symbol: str,
    interval: str,
    expected: tuple[int, ...],
    now_ms: int,
) -> bool:
    if not expected:
        return True
    found = store.get_klines(source_id, symbol, interval, start_ms=expected[0], end_ms=expected[-1])
    by_open = {bar.open_time: bar for bar in found}
    if any(open_time not in by_open for open_time in expected):
        return False
    for open_time in expected:
        bar = by_open[open_time]
        try:
            require_closed_bar(bar.open_time, bar.close_time, interval, now_ms)
        except SourceError:
            return False
    return True


def _ledger_spot_source() -> str:
    """Source a ``SpotBar`` belongs to: the gates catalog default, by type."""
    default = catalog_default("EVAL_PRICE_SOURCE_GATES")
    if not isinstance(default, str) or default == "":
        raise EvalDataError("bar_type")
    return default


def _same_series(bar: object, source: str, symbol: str, interval: str, spot_source: str) -> bool:
    """True when ``bar`` is exactly this series.

    ``ClosedBar`` must name ``source``, ``symbol``, and ``interval``.
    ``SpotBar`` has no source field and counts only for ``spot_source``.
    A subclass, dict, tuple, or other object raises ``bar_type``.
    """
    if type(bar) is ClosedBar:
        return bar.source == source and bar.symbol == symbol and bar.interval == interval
    if type(bar) is SpotBar:
        return source == spot_source and bar.symbol == symbol and bar.interval == interval
    raise EvalDataError("bar_type")


def _bar_signature(bar: object) -> tuple[tuple[str, object], ...]:
    fields = getattr(bar, "__dataclass_fields__", None)
    if isinstance(fields, dict):
        return tuple((name, getattr(bar, name)) for name in fields)
    data = getattr(bar, "__dict__", None)
    if isinstance(data, dict):
        return tuple(sorted((str(key), value) for key, value in data.items()))
    slots = getattr(type(bar), "__slots__", None)
    if isinstance(slots, tuple) and slots:
        return tuple((name, getattr(bar, name, None)) for name in slots if isinstance(name, str))
    raise EvalDataError("bar_type")


def _open_time_of(bar: object) -> int:
    open_time = getattr(bar, "open_time", None)
    if type(open_time) is not int:
        raise EvalDataError("bad_time")
    return open_time


def _interior_gaps(expected: tuple[int, ...], present: set[int]) -> tuple[int, ...]:
    seen = False
    pending: list[int] = []
    gaps: list[int] = []
    for open_time in expected:
        if open_time in present:
            if seen:
                gaps.extend(pending)
            pending = []
            seen = True
        elif seen:
            pending.append(open_time)
    return tuple(gaps)


def _pct_ok(present: int, expected: int, min_pct: float) -> bool:
    if expected <= 0:
        return False
    ratio = (Decimal(present) * Decimal(100)) / Decimal(expected)
    return ratio >= Decimal(str(min_pct))


def _exclusion(
    source: str,
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    present: int,
    expected: int,
    reason: str,
    gap_opens: tuple[int, ...],
) -> SpanExclusion:
    return SpanExclusion(
        source=source,
        symbol=symbol,
        interval=interval,
        start_ms=start_ms,
        end_ms=end_ms,
        present=present,
        expected=expected,
        reason=reason,
        gap_opens=gap_opens,
    )
