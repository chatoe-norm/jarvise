"""C0 entry: deterministic analytics, then the shared Risk Guard.

``analyze_market`` does not read the process environment, open a store, or
use the network. Account context is optional and separate from the market
snapshot. With no level overlay this is the deterministic path: the guard
still runs, and the result is labeled ``no_ai_opinion``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from jarvise_trader.account import AccountContext
from jarvise_trader.plan import TradePlan, build_trade_plan
from jarvise_trader.portfolio import _corr_interval, returns_from_snapshot
from jarvise_trader.read_settings import catalog_str, require_settings
from jarvise_trader.regime import bar_close, classify_symbol, pick_series
from jarvise_trader.risk_guard import GuardedResult, LevelOverlay, SymbolView, apply_risk_guard
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.setup import SetupView, apply_chase, entry_allowed, evaluate_setup
from jarvise_trader.size import SizeResult, no_size, size_position
from jarvise_trader.snapshot import MarketSnapshot, SeriesSnapshot
from jarvise_trader.sources import INTERVAL_MS, SourceError, require_symbol
from jarvise_trader.zones import build_zones


@dataclass(frozen=True, slots=True)
class ReturnSeries:
    """Closed simple returns for one symbol on one declared timeframe.

    ``points`` are ``(close_time_ms, simple_return)``. A float sequence is
    not this type: it has no timeframe and no close times.
    """

    interval: str
    points: tuple[tuple[int, float], ...]

    def __post_init__(self) -> None:
        if self.interval not in INTERVAL_MS:
            raise ValueError("bad_interval")
        if isinstance(self.points, (str, bytes)) or not isinstance(self.points, Sequence):
            raise TypeError("points")
        cleaned: list[tuple[int, float]] = []
        for item in self.points:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ValueError("bad_point")
            stamp, value = item
            if isinstance(stamp, bool) or not isinstance(stamp, int):
                raise ValueError("bad_point")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("bad_point")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("bad_point")
            cleaned.append((stamp, number))
        object.__setattr__(self, "points", tuple(cleaned))


def analyze_market(
    snapshot: MarketSnapshot,
    *,
    settings: TraderSettings | None = None,
    account: AccountContext | None = None,
    overlay: Sequence[LevelOverlay] | None = None,
    returns: Mapping[str, Sequence[float] | ReturnSeries] | None = None,
    now_ms: int | None = None,
) -> GuardedResult:
    """Run layer B and the Risk Guard for one universe snapshot."""
    if not isinstance(snapshot, MarketSnapshot):
        raise TypeError("market_type")
    loaded = load_trader_settings(None) if settings is None else require_settings(settings)
    if now_ms is None:
        now = snapshot.as_of_ms
    elif isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("bad_time")
    else:
        now = now_ms
    names = set(snapshot.symbols)
    names.update(series.symbol for series in snapshot.series)
    views = tuple(_symbol_view(snapshot, symbol, loaded, account, now) for symbol in sorted(names))
    merged = _merge_returns(snapshot, loaded, returns)
    return apply_risk_guard(
        snapshot,
        views,
        loaded,
        account,
        overlay=overlay,
        returns=merged,
        now_ms=now,
    )


def _symbol_view(
    snapshot: MarketSnapshot,
    symbol: str,
    settings: TraderSettings,
    account: AccountContext | None,
    now_ms: int,
) -> SymbolView:
    regimes = classify_symbol(snapshot, symbol, settings)
    higher, _higher_mixed = pick_series(snapshot, symbol, "4h")
    lower, _lower_mixed = pick_series(snapshot, symbol, "1h")
    trigger, _trigger_mixed = pick_series(snapshot, symbol, catalog_str(settings, "TRG_TF"))
    invalidation, _invalid_mixed = pick_series(snapshot, symbol, catalog_str(settings, "INV_TF"))
    four = next((item for item in regimes if item.interval == "4h"), None)
    bias = four.direction if four is not None and four.tradable else "UNCLEAR"
    zones = build_zones(higher, lower, settings, bias=bias)
    setup = evaluate_setup(
        symbol=symbol,
        bias=bias,
        zones=zones,
        higher=higher,
        trigger=trigger,
        invalidation=invalidation,
        regimes=regimes,
        settings=settings,
    )
    plan = None
    if setup.side is not None and setup.zone is not None and higher is not None:
        plan = build_trade_plan(
            symbol=symbol,
            side=setup.side,
            zone=setup.zone,
            higher=higher,
            lower=lower,
            zones=zones,
            settings=settings,
        )
    mark = _mark(snapshot, symbol, trigger, higher, settings)
    if plan is not None and mark is not None:
        setup = apply_chase(
            setup,
            entry=plan.entry,
            stop=plan.stop,
            mark=mark,
            settings=settings,
        )
    return SymbolView(
        symbol=symbol,
        regimes=regimes,
        zones=zones,
        setup=setup,
        plan=plan,
        solo_size=_solo(plan, setup, account, settings, now_ms),
    )


def _solo(
    plan: TradePlan | None,
    setup: SetupView,
    account: AccountContext | None,
    settings: TraderSettings,
    now_ms: int,
) -> SizeResult:
    if plan is None:
        return no_size("no_plan")
    if setup.chase:
        return no_size("chase")
    if not entry_allowed(setup):
        if setup.state == "NO_SETUP":
            return no_size("no_setup")
        return no_size("not_triggered")
    return size_position(plan, account, settings, score=setup.score, now_ms=now_ms)


def _mark(
    snapshot: MarketSnapshot,
    symbol: str,
    trigger: SeriesSnapshot | None,
    higher: SeriesSnapshot | None,
    settings: TraderSettings,
) -> float | None:
    interval = catalog_str(settings, "TRG_TF")
    marks = [
        series
        for series in snapshot.series
        if series.symbol == symbol
        and series.interval == interval
        and series.price_kind == "mark"
        and series.complete
        and not series.stale
        and series.bars
    ]
    preferred = [series for series in marks if series.source == "binance_usdm_perp_mark"]
    chosen = preferred[0] if len(preferred) == 1 else None
    if chosen is None and len(marks) == 1:
        chosen = marks[0]
    if chosen is not None:
        close = bar_close(chosen.bars[-1])
        if close is not None:
            return close
    if trigger is not None and trigger.complete and not trigger.stale and trigger.bars:
        close = bar_close(trigger.bars[-1])
        if close is not None:
            return close
    if higher is not None and higher.bars:
        close = bar_close(higher.bars[-1])
        if close is not None:
            return close
    return None


def _merge_returns(
    snapshot: MarketSnapshot,
    settings: TraderSettings,
    override: Mapping[str, Sequence[float] | ReturnSeries] | None,
) -> dict[str, Sequence[object]]:
    """Snapshot returns, plus overrides that keep the same timeframe and times.

    A float series does not replace a snapshot series and is not mixed into
    a book that already has close times. A ``ReturnSeries`` replaces a
    snapshot series only when its interval matches the book and its close
    times cover the snapshot times. Anything else leaves the snapshot series
    in place.
    """
    merged: dict[str, Sequence[object]] = {}
    stamped = returns_from_snapshot(snapshot, settings)
    for symbol, points in stamped.items():
        merged[symbol] = points
    if override is None:
        return merged
    if not isinstance(override, Mapping):
        raise TypeError("returns_type")
    interval = _book_interval(snapshot, stamped, override)
    for key, value in override.items():
        if not isinstance(key, str):
            continue
        try:
            symbol = require_symbol(key)
        except SourceError:
            continue
        if isinstance(value, ReturnSeries):
            if interval is None or value.interval != interval:
                continue
            current = stamped.get(symbol)
            if current is not None and not _covers(current, value.points):
                continue
            merged[symbol] = value.points
            continue
        cleaned = _clean_returns(value)
        if cleaned is None:
            continue
        if symbol in stamped or stamped:
            continue
        merged[symbol] = cleaned
    return merged


def _book_interval(
    snapshot: MarketSnapshot,
    stamped: Mapping[str, Sequence[tuple[int, float]]],
    override: Mapping[str, Sequence[float] | ReturnSeries],
) -> str | None:
    """The one timeframe a timestamped override is allowed to use."""
    if stamped:
        return _corr_interval(snapshot)
    declared = [value.interval for value in override.values() if isinstance(value, ReturnSeries)]
    if len(set(declared)) == 1:
        return declared[0]
    return None


def _covers(current: Sequence[tuple[int, float]], new: Sequence[tuple[int, float]]) -> bool:
    """True when ``new`` still contains every snapshot close time."""
    old = {stamp for stamp, _value in current}
    if len(old) < 3:
        return False
    fresh = {stamp for stamp, _value in new}
    return old <= fresh


def _clean_returns(value: object) -> tuple[float, ...] | None:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return None
    cleaned: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        number = float(item)
        if not math.isfinite(number):
            return None
        cleaned.append(number)
    return tuple(cleaned)
