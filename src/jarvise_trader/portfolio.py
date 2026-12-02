"""Portfolio risk, correlation groups, and typed management actions.

Management text is one of hold, tighten stop, reduce, or early close. The
text matches the action. Nothing here emits an execute or cancel command.
Snapshot correlation uses one timeframe for every symbol, ``1h`` when any
usable 1h series exists, otherwise ``4h``. Returns are paired on bar close
time. A symbol with only the other timeframe, a gap, or fewer than three
shared observations does not join a group. Float samples are tail-aligned
only with other float samples. A float override does not replace a
snapshot series. A pair joins a group when the absolute Pearson
correlation over ``CORR_LOOKBACK_BARS`` is at least ``CORR_MIN_ABS``.

Risk-increasing pending orders are reserved like open positions: stop-risk,
side, and mutex. Reduce-only orders are not. This module does not apply
``reserved_margin_usdt`` or open-position initial margin. The Risk Guard
subtracts both verified figures from wallet-cap room only.
``available_usdt`` stays net of committed margin.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from jarvise_trader.account import (
    AccountContext,
    AccountPosition,
    pending_risk_usdt,
    position_risk_usdt,
)
from jarvise_trader.read_settings import catalog_float, catalog_int, catalog_strings, require_settings
from jarvise_trader.regime import TimeframeRegime, bar_close, pick_series
from jarvise_trader.settings import TraderSettings
from jarvise_trader.snapshot import MarketSnapshot
from jarvise_trader.sources import INTERVAL_MS, SourceError, require_symbol

_ACTIONS = frozenset({"hold", "tighten_stop", "reduce", "early_close"})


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


@dataclass(frozen=True, slots=True)
class OpenRiskRow:
    """One open position as the portfolio sees it."""

    symbol: str
    side: str
    risk_usdt: float | None
    notional_usdt: float
    stop_covered: bool
    stale: bool
    liquidation_price: float | None
    margin_mode: str | None
    leverage: int | None
    pending: bool = False


@dataclass(frozen=True, slots=True)
class CorrGroup:
    """Symbols whose closed returns clear ``CORR_MIN_ABS``."""

    symbols: tuple[str, ...]
    risk_usdt: float
    risk_pct: float | None


@dataclass(frozen=True, slots=True)
class PortfolioView:
    """Open risk and the caps the guard will enforce. It does not close positions."""

    wallet_usdt: float | None
    open_risk_usdt: float
    open_risk_pct: float | None
    long_risk_usdt: float
    short_risk_usdt: float
    long_risk_pct: float | None
    short_risk_pct: float | None
    rows: tuple[OpenRiskRow, ...]
    mutex_long: tuple[str, ...]
    mutex_short: tuple[str, ...]
    mutex_exceeded: bool
    groups: tuple[CorrGroup, ...]
    net_notional_usdt: float
    net_vs_btc_usdt: float | None
    ceiling_pct: float
    over_ceiling: bool
    unknown_risk: bool
    pause_active: bool | None
    x4_mode: str | None
    x4_remaining: int | None


@dataclass(frozen=True, slots=True)
class CoverageNote:
    """Stop label for one fresh position. This is not a management action.

    Directional advice stays on ``ManagementAction``. A market check that is
    not ``ok``, or a missing 4h regime, still produces one of these notes.
    """

    symbol: str
    label: str
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ManagementAction:
    """Typed advice. ``text`` is produced only by ``suggest_management``."""

    symbol: str
    action: str
    text: str
    stop: float | None = None
    reduce_pct: int | None = None
    coverage: str = "uncovered"
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.action not in _ACTIONS:
            raise ValueError("bad_action")
        if self.coverage not in {"covered", "thin", "uncovered"}:
            raise ValueError("bad_coverage")


def pearson(left: Sequence[float], right: Sequence[float]) -> float | None:
    """Pearson correlation of already aligned samples. None when it is undefined.

    The overlapping tail is the whole input when both sequences were built
    from the same timestamps. Do not pass mixed timeframes here.
    """
    count = min(len(left), len(right))
    if count < 3:
        return None
    xs = left[-count:]
    ys = right[-count:]
    mean_x = sum(xs) / count
    mean_y = sum(ys) / count
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    var_x = math.sqrt(sum((x - mean_x) ** 2 for x in xs))
    var_y = math.sqrt(sum((y - mean_y) ** 2 for y in ys))
    if var_x == 0 or var_y == 0:
        return None
    value = cov / (var_x * var_y)
    return max(-1.0, min(1.0, value))


def closes_to_returns(closes: Sequence[float], lookback: int) -> tuple[float, ...]:
    """Simple returns from the last ``lookback`` steps. Empty when a close is unusable."""
    if isinstance(lookback, bool) or not isinstance(lookback, int) or lookback < 2:
        return ()
    if len(closes) < 3:
        return ()
    window = list(closes[-(lookback + 1) :])
    returns: list[float] = []
    for prev, close in zip(window, window[1:], strict=False):
        if prev <= 0 or not math.isfinite(prev) or not math.isfinite(close):
            return ()
        returns.append(close / prev - 1.0)
    return tuple(returns)


def correlation_groups(
    symbols: Sequence[str],
    returns: Mapping[str, Sequence[object]],
    *,
    lookback: int,
    min_abs: float,
) -> tuple[tuple[str, ...], ...]:
    """Union-find groups with at least two symbols. Members are sorted.

    Float series are tail-aligned with each other. ``(close_time, return)``
    pairs are aligned on ``close_time``. Do not pass one float series and
    one timestamped series and expect them to correlate. A pair with fewer
    than three shared observations does not join.
    """
    names = tuple(sorted({symbol for symbol in symbols if symbol in returns}))
    parent = {symbol: symbol for symbol in names}

    def find(symbol: str) -> str:
        while parent[symbol] != symbol:
            parent[symbol] = parent[parent[symbol]]
            symbol = parent[symbol]
        return symbol

    def unite(left: str, right: str) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    observed = {symbol: _observations(returns[symbol]) for symbol in names}
    for index, left in enumerate(names):
        for right in names[index + 1 :]:
            corr = _aligned_corr(observed[left], observed[right], lookback)
            if corr is not None and abs(corr) >= min_abs:
                unite(left, right)
    buckets: dict[str, list[str]] = {}
    for symbol in names:
        buckets.setdefault(find(symbol), []).append(symbol)
    groups = [tuple(sorted(members)) for members in buckets.values() if len(members) >= 2]
    groups.sort(key=lambda item: item[0])
    return tuple(groups)


def returns_from_snapshot(
    snapshot: MarketSnapshot,
    settings: TraderSettings,
) -> dict[str, tuple[tuple[int, float], ...]]:
    """Closed returns keyed by symbol, stamped with the later bar's close time.

    Every symbol uses the same timeframe. ``1h`` wins when any symbol has a
    usable 1h series; otherwise ``4h``. A series that is mixed, incomplete,
    stale, gapped, or not on that timeframe is omitted. Fewer than three
    returns is omitted. That is fail-closed: those symbols do not form a
    correlation group.
    """
    require_settings(settings)
    if not isinstance(snapshot, MarketSnapshot):
        raise TypeError("market_type")
    lookback = catalog_int(settings, "CORR_LOOKBACK_BARS")
    interval = _corr_interval(snapshot)
    if interval is None:
        return {}
    found: dict[str, tuple[tuple[int, float], ...]] = {}
    symbols = sorted({series.symbol for series in snapshot.series})
    for symbol in symbols:
        parsed = _symbol_returns(snapshot, symbol, interval, lookback)
        if len(parsed) >= 3:
            found[symbol] = parsed
    return found


def build_portfolio(
    account: AccountContext | None,
    settings: TraderSettings,
    *,
    returns: Mapping[str, Sequence[object]],
    risk_pct: float,
    stale_symbols: Sequence[str] = (),
    unknown_risk: bool = False,
) -> PortfolioView:
    """Aggregate open stop-risk, mutex, correlation, and net exposure versus BTC."""
    require_settings(settings)
    if not math.isfinite(risk_pct) or risk_pct <= 0:
        raise ValueError("bad_risk_pct")
    fee_bps = catalog_int(settings, "ASSIST_FEE_BPS_PER_SIDE")
    stale = frozenset(stale_symbols)
    positions = () if account is None else account.positions
    pending_orders = () if account is None else account.pending_orders
    rows: list[OpenRiskRow] = []
    known: list[float] = []
    missing = False
    for position in positions:
        risk = position_risk_usdt(position, fee_bps=fee_bps)
        if risk is None:
            missing = True
        else:
            known.append(risk)
        price = position.mark if position.mark is not None else position.entry
        rows.append(
            OpenRiskRow(
                symbol=position.symbol,
                side=position.side,
                risk_usdt=risk,
                notional_usdt=position.qty * price,
                stop_covered=position.stop_covered,
                stale=position.symbol in stale,
                liquidation_price=position.liquidation_price,
                margin_mode=position.margin_mode,
                leverage=position.leverage,
            )
        )
    for order in pending_orders:
        if order.reduce_only:
            continue
        risk = pending_risk_usdt(order, fee_bps=fee_bps)
        if risk is None:
            missing = True
        else:
            known.append(risk)
        rows.append(
            OpenRiskRow(
                symbol=order.symbol,
                side=order.side,
                risk_usdt=risk,
                notional_usdt=order.qty * order.entry,
                stop_covered=order.stop_covered,
                stale=order.symbol in stale,
                liquidation_price=None,
                margin_mode=None,
                leverage=None,
                pending=True,
            )
        )
    wallet = None if account is None else account.wallet_usdt
    open_usdt = _money(known)
    long_usdt = _money(row.risk_usdt for row in rows if row.side == "long" and row.risk_usdt is not None)
    short_usdt = _money(row.risk_usdt for row in rows if row.side == "short" and row.risk_usdt is not None)
    show_pct = wallet is not None and wallet > 0 and not missing and not unknown_risk
    mutex = frozenset(catalog_strings(settings, "MUTEX_GROUP"))
    limit = catalog_int(settings, "MUTEX_MAX_PER_SIDE")
    mutex_long = tuple(sorted({row.symbol for row in rows if row.side == "long" and row.symbol in mutex}))
    mutex_short = tuple(sorted({row.symbol for row in rows if row.side == "short" and row.symbol in mutex}))
    lookback = catalog_int(settings, "CORR_LOOKBACK_BARS")
    min_abs = catalog_float(settings, "CORR_MIN_ABS")
    symbols = sorted({row.symbol for row in rows} | set(returns))
    groups = _risk_groups(
        correlation_groups(symbols, returns, lookback=lookback, min_abs=min_abs),
        rows,
        wallet if show_pct else None,
    )
    net = 0.0
    for row in rows:
        sign = 1.0 if row.side == "long" else -1.0
        net += sign * row.notional_usdt
    ceiling = portfolio_ceiling(risk_pct, settings)
    open_pct = _pct(open_usdt, wallet) if show_pct else None
    over = open_pct is not None and open_pct > ceiling
    return PortfolioView(
        wallet_usdt=wallet,
        open_risk_usdt=open_usdt,
        open_risk_pct=open_pct,
        long_risk_usdt=long_usdt,
        short_risk_usdt=short_usdt,
        long_risk_pct=_pct(long_usdt, wallet) if show_pct else None,
        short_risk_pct=_pct(short_usdt, wallet) if show_pct else None,
        rows=tuple(rows),
        mutex_long=mutex_long,
        mutex_short=mutex_short,
        mutex_exceeded=len(mutex_long) > limit or len(mutex_short) > limit,
        groups=groups,
        net_notional_usdt=net,
        net_vs_btc_usdt=_net_vs_btc(rows, returns, lookback),
        ceiling_pct=ceiling,
        over_ceiling=over,
        unknown_risk=unknown_risk or missing or account is None,
        pause_active=None if account is None else account.pause_active,
        x4_mode=None if account is None else account.x4_mode,
        x4_remaining=None if account is None else account.x4_remaining,
    )


def portfolio_ceiling(risk_pct: float, settings: TraderSettings) -> float:
    """``min(MAIN_PORT_RISK_MULT * risk_pct, MAIN_PORT_RISK_CEIL_PCT)``."""
    multiple = catalog_float(settings, "MAIN_PORT_RISK_MULT") * risk_pct
    ceil_pct = catalog_float(settings, "MAIN_PORT_RISK_CEIL_PCT")
    return min(multiple, ceil_pct)


def suggest_management(
    positions: Sequence[AccountPosition],
    regimes: Mapping[str, Sequence[TimeframeRegime]],
    settings: TraderSettings,
    *,
    stale_symbols: Sequence[str] = (),
    blocked_symbols: Sequence[str] = (),
    atr_1h_by_symbol: Mapping[str, float] | None = None,
    tick_size_by_symbol: Mapping[str, Decimal | float] | None = None,
) -> tuple[ManagementAction, ...]:
    """One action per fresh position that has a usable 4h regime.

    Priority is early close (4h flipped), reduce (4h high vol, or a usable 1h
    flipped), tighten stop (at least 1R in favor, never wider), then hold.
    A stale, incomplete, or mixed 1h regime cannot create a reduce. When that
    1h flip is suppressed, the action stays hold and does not fall through to
    tighten. A 4h early close or 4h high-vol reduce is unchanged. A resting
    entry on that symbol produces hold. A protective stop does not. Coverage
    warnings stay on the action either way. A stale position is omitted.
    ``blocked_symbols`` and a missing or unusable 4h regime get no directional
    action. Their coverage labels are ``coverage_notes``.
    """
    require_settings(settings)
    stale = frozenset(stale_symbols)
    blocked = frozenset(blocked_symbols)
    atrs = {} if atr_1h_by_symbol is None else atr_1h_by_symbol
    ticks = {} if tick_size_by_symbol is None else tick_size_by_symbol
    reduce_pct = catalog_int(settings, "MANAGE_REDUCE_PCT")
    actions: list[ManagementAction] = []
    for position in sorted(positions, key=lambda item: item.symbol):
        if position.symbol in stale or position.symbol in blocked:
            continue
        four, one = _frames(regimes.get(position.symbol, ()))
        if four is None or not _usable(four):
            continue
        actions.append(
            _advice(
                position,
                four,
                one,
                reduce_pct,
                settings,
                atrs.get(position.symbol),
                ticks.get(position.symbol),
            )
        )
    return tuple(actions)


def coverage_notes(
    positions: Sequence[AccountPosition],
    settings: TraderSettings,
    atr_1h_by_symbol: Mapping[str, float] | None = None,
    *,
    stale_symbols: Sequence[str] = (),
    tick_size_by_symbol: Mapping[str, Decimal | float] | None = None,
) -> tuple[CoverageNote, ...]:
    """Label every fresh position, including ones with no usable 4h regime."""
    require_settings(settings)
    stale = frozenset(stale_symbols)
    atrs = {} if atr_1h_by_symbol is None else atr_1h_by_symbol
    ticks = {} if tick_size_by_symbol is None else tick_size_by_symbol
    notes: list[CoverageNote] = []
    for position in sorted(positions, key=lambda item: item.symbol):
        if position.symbol in stale:
            continue
        label = coverage_label(
            position,
            settings,
            atrs.get(position.symbol),
            tick_size=ticks.get(position.symbol),
        )
        warnings = () if label == "covered" else (label,)
        notes.append(CoverageNote(position.symbol, label, warnings))
    return tuple(notes)


def coverage_label(
    position: AccountPosition,
    settings: TraderSettings,
    atr_1h: float | None,
    *,
    tick_size: Decimal | float | None = None,
) -> str:
    """Label one stop against liquidation. Missing proof is ``thin`` or ``uncovered``.

    Exact snapshot prices are compared as ``Decimal``. A float on
    ``AccountPosition`` is used only when the exact field is absent.
    ATR at or below zero is unknown, so the label is ``thin``. When the tick
    size is known, ``covered`` also requires a distance strictly more than
    ``STOP_LIQ_MIN_TICKS`` ticks. Both buffers at zero with an unknown tick
    stay ``thin``.
    """
    require_settings(settings)
    stop = _decimal_price(position.stop_exact, position.stop)
    if stop is None or not position.stop_covered:
        return "uncovered"
    mark = _decimal_price(position.mark_exact, position.mark)
    if mark is not None:
        through = stop >= mark if position.side == "long" else stop <= mark
        if through:
            return "uncovered"
    liquidation = _decimal_price(position.liquidation_exact, position.liquidation_price)
    if liquidation is not None:
        beyond = stop <= liquidation if position.side == "long" else stop >= liquidation
        if beyond:
            return "uncovered"
    if liquidation is None or isinstance(atr_1h, bool) or not isinstance(atr_1h, (int, float)):
        return "thin"
    if not math.isfinite(float(atr_1h)) or float(atr_1h) <= 0:
        return "thin"
    percent = catalog_float(settings, "STOP_LIQ_BUFFER_PCT")
    multiple = catalog_float(settings, "STOP_LIQ_BUFFER_ATR_MULT")
    min_ticks = catalog_int(settings, "STOP_LIQ_MIN_TICKS")
    return _coverage_gap(
        liquidation,
        stop,
        Decimal(str(float(atr_1h))),
        Decimal(str(percent)),
        Decimal(str(multiple)),
        _tick_size(tick_size),
        min_ticks,
    )


def _decimal_price(exact: Decimal | None, fallback: float | None) -> Decimal | None:
    """Prefer the snapshot decimal. Otherwise format the float that was stored."""
    if exact is not None:
        return exact
    if fallback is None:
        return None
    return Decimal(str(fallback))


def _tick_size(value: Decimal | float | None) -> Decimal | None:
    """A positive tick, or None when the caller does not know one."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, (int, float)) and math.isfinite(float(value)):
        number = Decimal(str(value))
    else:
        return None
    if not number.is_finite() or number <= 0:
        return None
    return number


def _coverage_gap(
    liquidation: Decimal,
    stop: Decimal,
    atr_1h: Decimal,
    percent: Decimal,
    multiple: Decimal,
    tick: Decimal | None,
    min_ticks: int,
) -> str:
    """Compare stop and liquidation with private exact arithmetic.

    The caller's decimal context, including a precision of 2 or enabled
    rounding traps, does not change the label and does not escape.
    """
    from jarvise_trader.account_snapshot import SnapshotNumberError, _exact_apply

    hundred = Decimal(100)
    tick_count = Decimal(min_ticks)
    numbers = [liquidation, stop, atr_1h, percent, multiple, hundred, tick_count]
    if tick is not None:
        numbers.append(tick)

    def _run() -> str:
        percent_gap = liquidation * percent / hundred
        atr_gap = multiple * atr_1h
        buffer = percent_gap if percent_gap >= atr_gap else atr_gap
        distance = abs(stop - liquidation)
        if distance <= 0:
            return "thin"
        if tick is None:
            if buffer == 0:
                return "thin"
            return "covered" if distance >= buffer else "thin"
        floor = tick_count * tick
        if distance <= floor:
            return "thin"
        if distance >= buffer:
            return "covered"
        return "thin"

    try:
        return _exact_apply(tuple(numbers), 28, _run)
    except SnapshotNumberError:
        return "thin"


def _advice(
    position: AccountPosition,
    four: TimeframeRegime,
    one: TimeframeRegime | None,
    reduce_pct: int,
    settings: TraderSettings,
    atr_1h: float | None,
    tick_size: Decimal | float | None = None,
) -> ManagementAction:
    label = coverage_label(position, settings, atr_1h, tick_size=tick_size)
    warnings = () if label == "covered" else (label,)
    if position.has_resting_entry:
        return _action(position.symbol, "hold", coverage=label, warnings=warnings)
    if _opposes(four.direction, position.side):
        return _action(position.symbol, "early_close", coverage=label, warnings=warnings)
    if _agrees(four.direction, position.side) and four.high_vol:
        return _action(position.symbol, "reduce", reduce_pct=reduce_pct, coverage=label, warnings=warnings)
    if _agrees(four.direction, position.side) and one is not None and _opposes(one.direction, position.side):
        if _usable(one):
            return _action(
                position.symbol, "reduce", reduce_pct=reduce_pct, coverage=label, warnings=warnings
            )
        return _action(position.symbol, "hold", coverage=label, warnings=warnings)
    tighter = _tighter_stop(position)
    if _agrees(four.direction, position.side) and tighter is not None:
        return _action(position.symbol, "tighten_stop", stop=tighter, coverage=label, warnings=warnings)
    return _action(position.symbol, "hold", coverage=label, warnings=warnings)


def _action(
    symbol: str,
    kind: str,
    *,
    stop: float | None = None,
    reduce_pct: int | None = None,
    coverage: str = "uncovered",
    warnings: tuple[str, ...] = (),
) -> ManagementAction:
    if kind == "hold":
        text = f"hold {symbol}"
    elif kind == "tighten_stop":
        text = f"tighten stop {symbol} to {stop:.8f}"
    elif kind == "reduce":
        text = f"reduce {symbol} by {reduce_pct} percent"
    else:
        text = f"early close {symbol}"
    return ManagementAction(symbol, kind, text, stop, reduce_pct, coverage, warnings)


def _tighter_stop(position: AccountPosition) -> float | None:
    if position.mark is None or position.stop is None or not position.stop_covered:
        return None
    risk = abs(position.entry - position.stop)
    if risk <= 0:
        return None
    if position.side == "long":
        if (position.mark - position.entry) / risk < 1:
            return None
        if position.entry > position.stop and position.entry < position.mark:
            return position.entry
        return None
    if (position.entry - position.mark) / risk < 1:
        return None
    if position.entry < position.stop and position.entry > position.mark:
        return position.entry
    return None


def _frames(
    regimes: Sequence[TimeframeRegime],
) -> tuple[TimeframeRegime | None, TimeframeRegime | None]:
    four = None
    one = None
    for item in regimes:
        if item.interval == "4h":
            four = item
        elif item.interval == "1h":
            one = item
    return four, one


def _usable(item: TimeframeRegime) -> bool:
    return not item.incomplete and not item.stale and not item.mixed


def _opposes(direction: str, side: str) -> bool:
    return (side == "long" and direction == "TREND_DOWN") or (side == "short" and direction == "TREND_UP")


def _agrees(direction: str, side: str) -> bool:
    return (side == "long" and direction == "TREND_UP") or (side == "short" and direction == "TREND_DOWN")


def _observations(series: Sequence[object]) -> tuple[tuple[int, float], ...]:
    """Normalize returns to ``(time, value)``.

    Float samples use synthetic times that line up on the tail, so two
    caller series of equal length still correlate as before. Timestamped
    pairs keep their close times.
    """
    rows = tuple(series)
    if rows and isinstance(rows[0], tuple):
        points: list[tuple[int, float]] = []
        for item in rows:
            if not isinstance(item, tuple) or len(item) != 2:
                return ()
            stamp, value = item
            if isinstance(stamp, bool) or not isinstance(stamp, int):
                return ()
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return ()
            number = float(value)
            if not math.isfinite(number):
                return ()
            points.append((stamp, number))
        return tuple(points)
    values: list[float] = []
    for item in rows:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return ()
        number = float(item)
        if not math.isfinite(number):
            return ()
        values.append(number)
    count = len(values)
    return tuple((index - count + 1, value) for index, value in enumerate(values))


def _aligned_corr(
    left: Sequence[tuple[int, float]],
    right: Sequence[tuple[int, float]],
    lookback: int,
) -> float | None:
    """Pearson on the shared timestamps, newest ``lookback`` only."""
    right_at = {stamp: value for stamp, value in right}
    left_at: dict[int, float] = {}
    for stamp, value in left:
        left_at[stamp] = value
    common = [stamp for stamp in left_at if stamp in right_at]
    if len(common) > lookback:
        common = common[-lookback:]
    if len(common) < 3:
        return None
    return pearson(
        [left_at[stamp] for stamp in common],
        [right_at[stamp] for stamp in common],
    )


def _corr_interval(snapshot: MarketSnapshot) -> str | None:
    """One timeframe for the whole book. ``1h`` if any symbol can use it."""
    for interval in ("1h", "4h"):
        for series in snapshot.series:
            if series.interval == interval and _corr_usable(snapshot, series.symbol, interval):
                return interval
    return None


def _corr_usable(snapshot: MarketSnapshot, symbol: str, interval: str) -> bool:
    chosen, mixed = pick_series(snapshot, symbol, interval)
    return bool(
        chosen is not None and not mixed and chosen.complete and not chosen.stale and len(chosen.bars) >= 4
    )


def _symbol_returns(
    snapshot: MarketSnapshot,
    symbol: str,
    interval: str,
    lookback: int,
) -> tuple[tuple[int, float], ...]:
    chosen, mixed = pick_series(snapshot, symbol, interval)
    if chosen is None or mixed or not chosen.complete or chosen.stale:
        return ()
    step = INTERVAL_MS[interval]
    closes: list[tuple[int, float]] = []
    for bar in chosen.bars:
        close = bar_close(bar)
        if close is None or close <= 0:
            return ()
        closes.append((bar.close_time, close))
    parsed: list[tuple[int, float]] = []
    for (prev_time, prev), (time, close) in zip(closes, closes[1:], strict=False):
        if time - prev_time != step:
            return ()
        parsed.append((time, close / prev - 1.0))
    if len(parsed) < 3:
        return ()
    return tuple(parsed[-lookback:])


def _risk_groups(
    groups: Sequence[tuple[str, ...]],
    rows: Sequence[OpenRiskRow],
    wallet: float | None,
) -> tuple[CorrGroup, ...]:
    """Sum stop-risk by symbol, then by correlation group.

    One symbol may have an open position and more than one pending row.
    Keeping only the last row under-reports the group.
    """
    totals: dict[str, float] = {}
    for row in rows:
        if row.risk_usdt is None:
            continue
        previous = totals.get(row.symbol)
        totals[row.symbol] = row.risk_usdt if previous is None else _money((previous, row.risk_usdt))
    built: list[CorrGroup] = []
    for members in groups:
        values = [totals[symbol] for symbol in members if symbol in totals]
        amount = _money(values)
        built.append(CorrGroup(members, amount, _pct(amount, wallet)))
    return tuple(built)


def _net_vs_btc(
    rows: Sequence[OpenRiskRow],
    returns: Mapping[str, Sequence[object]],
    lookback: int,
) -> float | None:
    btc = _observations(returns.get("BTCUSDT", ()))
    total = 0.0
    seen = False
    for row in rows:
        signed = row.notional_usdt if row.side == "long" else -row.notional_usdt
        if row.symbol == "BTCUSDT":
            total += signed
            seen = True
            continue
        corr = _aligned_corr(btc, _observations(returns.get(row.symbol, ())), lookback)
        if corr is None:
            continue
        total += signed * corr
        seen = True
    if not seen:
        return None
    return total


def _money(values: Iterable[object]) -> float:
    total = Decimal("0")
    for value in values:
        total += Decimal(str(value))
    return float(total)


def _pct(amount: float, wallet: float | None) -> float | None:
    if wallet is None or wallet <= 0:
        return None
    return float(Decimal(str(amount)) / Decimal(str(wallet)) * Decimal(100))


def _merge_returns(
    snapshot: MarketSnapshot,
    settings: TraderSettings,
    override: Mapping[str, object] | None,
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
    override: Mapping[str, object],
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
