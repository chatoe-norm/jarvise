"""Shared Risk Guard for every trader exit, including deterministic C0.

Final prices come from the analytics plan. An optional level overlay is
compared with ``LLM_PRICE_TOL_PCT`` and then discarded: within tolerance the
result is labeled ``overlay_within_tolerance``; anything else, including no
overlay, is labeled ``no_ai_opinion``. Quantity and leverage are recalculated
here and then clipped by the portfolio, side, correlation, mutex, and margin
caps. They are never raised. Returned ``solo_size`` is the approved quantity
or empty; the caller's pre-admission size is not exported. Correlation
returns are taken from the snapshot on every call, including a direct
call that omits ``returns``. An override is kept only when it matches the
snapshot book. Management actions are the typed actions from ``suggest_management``
whenever an account is present, including when it is not sizeable.
Directional actions require a market check of ``ok`` and a usable 4h
regime. A reduce that comes from the 1h trend also requires that 1h regime
to be usable: stale, incomplete, or mixed 1h can only suppress that reduce.
Coverage labels for the other fresh positions are on
``GuardedResult.coverage``, not on a hold action. A position whose own
mark is stale is omitted. The 1h ATR is passed only when that market
check is ``ok`` and the 1h regime is usable. Tick sizes are passed for
those same fresh symbols. ``gated_coverage_inputs`` is the shared source
for this path and for ``load_and_assess`` callers.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from jarvise_trader.account import (
    AccountAssessment,
    AccountContext,
    assess_account,
    committed_initial_margin,
    resolve_risk_pct,
)
from jarvise_trader.plan import TradePlan
from jarvise_trader.portfolio import (
    CoverageNote,
    ManagementAction,
    PortfolioView,
    _merge_returns,
    build_portfolio,
    correlation_groups,
    coverage_notes,
    suggest_management,
)
from jarvise_trader.read_settings import (
    catalog_float,
    catalog_int,
    catalog_str,
    catalog_strings,
    require_settings,
)
from jarvise_trader.regime import TimeframeRegime, pick_series
from jarvise_trader.settings import TraderSettings
from jarvise_trader.setup import SetupView, entry_allowed
from jarvise_trader.size import SizeResult, floor_qty, no_size, size_position
from jarvise_trader.snapshot import MarketSnapshot, SeriesSnapshot
from jarvise_trader.sources import INTERVAL_MS, SourceError, require_symbol
from jarvise_trader.zones import PriceZone


@dataclass(frozen=True, slots=True)
class LevelOverlay:
    """Proposed prices. The guard never adopts them as levels."""

    symbol: str
    entry: float
    stop: float
    targets: tuple[float, ...]

    def __post_init__(self) -> None:
        try:
            symbol = require_symbol(self.symbol)
        except SourceError as exc:
            raise ValueError("bad_symbol") from exc
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "entry", _positive(self.entry, "entry"))
        object.__setattr__(self, "stop", _positive(self.stop, "stop"))
        if isinstance(self.targets, (str, bytes)) or not isinstance(self.targets, tuple):
            raise TypeError("targets")
        prices = tuple(_positive(item, "target") for item in self.targets)
        object.__setattr__(self, "targets", prices)


@dataclass(frozen=True, slots=True)
class SymbolView:
    """Layer B picture for one symbol, before portfolio admission."""

    symbol: str
    regimes: tuple[TimeframeRegime, ...]
    zones: tuple[PriceZone, ...]
    setup: SetupView
    plan: TradePlan | None
    solo_size: SizeResult


@dataclass(frozen=True, slots=True)
class Admission:
    """Guarded decision. ``qty`` is set only when ``admitted`` is true."""

    symbol: str
    admitted: bool
    reason: str
    qty: float | None
    leverage: int | None
    risk_usdt: float | None
    risk_pct: float | None
    gross_risk_usdt: float | None
    fee_usdt: float | None
    entry: float | None
    stop: float | None
    targets: tuple[float, ...]
    side: str | None
    scaled: bool


@dataclass(frozen=True, slots=True)
class GuardedResult:
    """C0 result, or a B result after a failed or absent overlay."""

    snapshot_id: str
    as_of_ms: int
    ai_opinion: bool
    opinion_label: str
    size_status: str
    symbols: tuple[SymbolView, ...]
    admissions: tuple[Admission, ...]
    portfolio: PortfolioView
    management: tuple[ManagementAction, ...]
    warnings: tuple[str, ...]
    coverage: tuple[CoverageNote, ...] = ()


def apply_risk_guard(
    snapshot: MarketSnapshot,
    views: Sequence[SymbolView],
    settings: TraderSettings,
    account: AccountContext | None,
    *,
    overlay: Sequence[LevelOverlay] | None = None,
    returns: Mapping[str, object] | None = None,
    now_ms: int,
    tick_size_by_symbol: Mapping[str, Decimal | float] | None = None,
) -> GuardedResult:
    """Recalculate size and admission. Prices in the result are the plan's.

    ``returns`` is an optional override. Snapshot history is always the
    starting book, including when ``returns`` is omitted.
    """
    require_settings(settings)
    if not isinstance(snapshot, MarketSnapshot):
        raise TypeError("market_type")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("bad_time")
    symbols = _views(views)
    overlays = _overlays(overlay)
    assessment = assess_account(account, settings, now_ms)
    market_reasons = {view.symbol: _market_reason(snapshot, view, settings, now_ms) for view in symbols}
    risk_pct = resolve_risk_pct(account, settings)
    book = _merge_returns(snapshot, settings, returns)
    portfolio = build_portfolio(
        account,
        settings,
        returns=book,
        risk_pct=risk_pct,
        stale_symbols=assessment.stale_symbols,
        unknown_risk=assessment.unknown_risk,
    )
    opinion_label, ai_opinion, overlay_warnings = _opinion(symbols, overlays, settings)
    admissions = _admit(
        symbols,
        settings,
        account,
        portfolio,
        book,
        assessment.sizeable,
        now_ms,
        market_reasons,
    )
    blocked = tuple(symbol for symbol, reason in market_reasons.items() if reason != "ok")
    atrs, ticks = gated_coverage_inputs(
        snapshot,
        symbols,
        settings,
        now_ms,
        tick_size_by_symbol,
    )
    if account is not None:
        management = suggest_management(
            account.positions,
            {view.symbol: view.regimes for view in symbols},
            settings,
            stale_symbols=tuple(assessment.stale_symbols),
            blocked_symbols=blocked,
            atr_1h_by_symbol=atrs,
            tick_size_by_symbol=ticks,
        )
        coverage = coverage_notes(
            account.positions,
            settings,
            atrs,
            stale_symbols=assessment.stale_symbols,
            tick_size_by_symbol=ticks,
        )
    else:
        management = ()
        coverage = ()
    return GuardedResult(
        snapshot_id=snapshot.snapshot_id,
        as_of_ms=snapshot.as_of_ms,
        ai_opinion=ai_opinion,
        opinion_label=opinion_label,
        size_status=_size_status(assessment.sizeable, symbols, market_reasons),
        symbols=_sanitize(symbols, admissions),
        admissions=admissions,
        portfolio=portfolio,
        management=management,
        warnings=_warnings(assessment, portfolio, overlay_warnings, market_reasons),
        coverage=coverage,
    )


def gated_coverage_inputs(
    snapshot: MarketSnapshot | None,
    views: Sequence[SymbolView],
    settings: TraderSettings,
    now_ms: int,
    tick_size_by_symbol: Mapping[str, Decimal | float] | None = None,
) -> tuple[dict[str, float], dict[str, Decimal | float]]:
    """ATR and tick sizes for one coverage pass.

    ATR is included only when the symbol's market check is ``ok`` and its
    1h regime is usable with a positive finite ATR. A supplied tick is
    included only for a symbol whose market check is ``ok``. A stale,
    incomplete, or ambiguous market contributes neither, so both callers
    stay on the same label. ``snapshot is None`` withholds both. The watch
    passes candles, ATR, and tick sizes it already has; a frame it did not
    keep is read from ``market_technicals`` inside the shadow pass.
    """
    require_settings(settings)
    if snapshot is None:
        return {}, {}
    if not isinstance(snapshot, MarketSnapshot):
        raise TypeError("market_type")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("bad_time")
    symbols = _views(views)
    market_reasons = {view.symbol: _market_reason(snapshot, view, settings, now_ms) for view in symbols}
    atrs = _atr_1h(symbols, market_reasons)
    supplied = {} if tick_size_by_symbol is None else tick_size_by_symbol
    ticks: dict[str, Decimal | float] = {}
    for view in symbols:
        if market_reasons.get(view.symbol) != "ok":
            continue
        tick = supplied.get(view.symbol)
        if tick is None:
            continue
        ticks[view.symbol] = tick
    return atrs, ticks


def _atr_1h(symbols: Sequence[SymbolView], market_reasons: Mapping[str, str]) -> dict[str, float]:
    """1h ATR only when the market check is ok and the 1h regime is usable."""
    found: dict[str, float] = {}
    for view in symbols:
        if market_reasons.get(view.symbol) != "ok":
            continue
        for regime in view.regimes:
            if regime.interval != "1h" or regime.incomplete or regime.stale or regime.mixed:
                continue
            atr = regime.atr
            if isinstance(atr, bool) or not isinstance(atr, (int, float)):
                continue
            if not math.isfinite(float(atr)) or float(atr) <= 0:
                continue
            found[view.symbol] = float(atr)
    return found


def _views(views: Sequence[SymbolView]) -> tuple[SymbolView, ...]:
    if isinstance(views, (str, bytes)) or not isinstance(views, Sequence):
        raise TypeError("views_type")
    seen: set[str] = set()
    ordered: list[SymbolView] = []
    for item in views:
        if not isinstance(item, SymbolView):
            raise TypeError("view_type")
        if item.symbol in seen:
            raise ValueError("duplicate_symbol")
        seen.add(item.symbol)
        ordered.append(item)
    ordered.sort(key=lambda item: item.symbol)
    return tuple(ordered)


def _overlays(overlay: Sequence[LevelOverlay] | None) -> tuple[LevelOverlay, ...]:
    if overlay is None:
        return ()
    if isinstance(overlay, (str, bytes)) or not isinstance(overlay, Sequence):
        raise TypeError("overlay_type")
    seen: set[str] = set()
    rows: list[LevelOverlay] = []
    for item in overlay:
        if not isinstance(item, LevelOverlay):
            raise TypeError("overlay_type")
        if item.symbol in seen:
            raise ValueError("overlay_duplicate")
        seen.add(item.symbol)
        rows.append(item)
    return tuple(rows)


def _opinion(
    views: Sequence[SymbolView],
    overlays: Sequence[LevelOverlay],
    settings: TraderSettings,
) -> tuple[str, bool, tuple[str, ...]]:
    if not overlays:
        return "no_ai_opinion", False, ()
    plans = {view.symbol: view.plan for view in views}
    tolerance = catalog_float(settings, "LLM_PRICE_TOL_PCT")
    notes: list[str] = []
    checked = 0
    for item in overlays:
        plan = plans.get(item.symbol)
        if plan is None:
            notes.append("overlay_ignored")
            continue
        checked += 1
        if not _within(plan, item, tolerance):
            notes.append("overlay_replaced")
    if notes or checked == 0:
        return "no_ai_opinion", False, tuple(sorted(set(notes)))
    return "overlay_within_tolerance", True, ()


def _within(plan: TradePlan, overlay: LevelOverlay, tolerance_pct: float) -> bool:
    reference = [plan.entry, plan.stop, *[level.price for level in plan.targets]]
    proposed = [overlay.entry, overlay.stop, *overlay.targets]
    if len(reference) != len(proposed):
        return False
    return all(
        _close_enough(left, right, tolerance_pct) for left, right in zip(reference, proposed, strict=True)
    )


def _close_enough(reference: float, proposed: float, tolerance_pct: float) -> bool:
    scale = abs(reference) if reference != 0 else 1.0
    return abs(proposed - reference) / scale * 100 <= tolerance_pct + 1e-12


def _admit(
    views: Sequence[SymbolView],
    settings: TraderSettings,
    account: AccountContext | None,
    portfolio: PortfolioView,
    returns: Mapping[str, Sequence[object]],
    sizeable: bool,
    now_ms: int,
    market_reasons: Mapping[str, str],
) -> tuple[Admission, ...]:
    universe = frozenset(catalog_strings(settings, "AGENT_UNIVERSE")) | frozenset(
        catalog_strings(settings, "AGENT_UNIVERSE_EXTRA")
    )
    mutex_names = frozenset(catalog_strings(settings, "MUTEX_GROUP"))
    mutex_max = catalog_int(settings, "MUTEX_MAX_PER_SIDE")
    side_cap = catalog_float(settings, "MAIN_SIDE_RISK_CAP_PCT")
    corr_cap = catalog_float(settings, "CORR_GROUP_RISK_CAP_PCT")
    reserved = {row.symbol for row in portfolio.rows if row.pending}
    groups = correlation_groups(
        sorted({view.symbol for view in views} | set(returns) | reserved),
        returns,
        lookback=catalog_int(settings, "CORR_LOOKBACK_BARS"),
        min_abs=catalog_float(settings, "CORR_MIN_ABS"),
    )
    open_symbols = {row.symbol for row in portfolio.rows}
    open_pct: dict[str, float] = {}
    pending_pct: dict[str, float] = {}
    if portfolio.wallet_usdt:
        for row in portfolio.rows:
            if row.risk_usdt is None:
                continue
            share = row.risk_usdt / portfolio.wallet_usdt * 100
            open_pct[row.symbol] = open_pct.get(row.symbol, 0.0) + share
            if row.pending:
                pending_pct[row.symbol] = pending_pct.get(row.symbol, 0.0) + share
    counts = {"long": len(portfolio.mutex_long), "short": len(portfolio.mutex_short)}
    port_used = portfolio.open_risk_pct or 0.0
    side_used = {
        "long": portfolio.long_risk_pct or 0.0,
        "short": portfolio.short_risk_pct or 0.0,
    }
    admitted_pct: dict[str, float] = {}
    remaining = _remaining_margin(account, settings)
    decisions: dict[str, Admission] = {}
    for view in sorted(views, key=lambda item: (-item.setup.score, item.symbol)):
        blocked = _blocked(
            view,
            universe,
            sizeable,
            open_symbols,
            _failure(market_reasons.get(view.symbol, "ok")),
        )
        if blocked is not None:
            decisions[view.symbol] = _refuse(view, blocked)
            continue
        assert view.plan is not None
        side = view.plan.side
        if side not in {"long", "short"}:
            decisions[view.symbol] = _refuse(view, "no_plan")
            continue
        if view.symbol in mutex_names and counts[side] >= mutex_max:
            decisions[view.symbol] = _refuse(view, "mutex")
            continue
        solo = size_position(
            view.plan,
            account,
            settings,
            score=view.setup.score,
            now_ms=now_ms,
        )
        if solo.reason != "ok" or solo.qty is None or solo.risk_pct is None or solo.leverage is None:
            decisions[view.symbol] = _refuse(view, solo.reason)
            continue
        port_room = portfolio.ceiling_pct - port_used
        side_room = side_cap - side_used[side]
        corr_room = corr_cap - _group_used(view.symbol, groups, open_pct, admitted_pct, pending_pct)
        allowed = min(solo.risk_pct, port_room, side_room, corr_room)
        risk_qty = (
            solo.qty if allowed >= solo.risk_pct - 1e-12 else floor_qty(solo.qty * allowed / solo.risk_pct)
        )
        room_qty = remaining * solo.leverage / view.plan.entry
        if room_qty <= 1e-12:
            decisions[view.symbol] = _refuse(view, "margin")
            continue
        qty = floor_qty(min(risk_qty, room_qty))
        if qty <= 0:
            decisions[view.symbol] = _refuse(
                view, _zero_reason(port_room, side_room, corr_room, room_qty, risk_qty)
            )
            continue
        ratio = qty / solo.qty
        risk_usdt = (solo.risk_usdt or 0.0) * ratio
        risk_out = solo.risk_pct * ratio
        margin = (solo.margin_usdt or 0.0) * ratio
        decisions[view.symbol] = Admission(
            symbol=view.symbol,
            admitted=True,
            reason="admitted",
            qty=qty,
            leverage=solo.leverage,
            risk_usdt=risk_usdt,
            risk_pct=risk_out,
            gross_risk_usdt=None if solo.gross_risk_usdt is None else solo.gross_risk_usdt * ratio,
            fee_usdt=None if solo.fee_usdt is None else solo.fee_usdt * ratio,
            entry=view.plan.entry,
            stop=view.plan.stop,
            targets=tuple(level.price for level in view.plan.targets),
            side=side,
            scaled=qty < solo.qty - 1e-12,
        )
        port_used += risk_out
        side_used[side] += risk_out
        admitted_pct[view.symbol] = risk_out
        remaining -= margin
        if view.symbol in mutex_names:
            counts[side] += 1
    return tuple(decisions[view.symbol] for view in views)


def _blocked(
    view: SymbolView,
    universe: frozenset[str],
    sizeable: bool,
    open_symbols: set[str],
    market_reason: str | None,
) -> str | None:
    if view.plan is None:
        return "no_plan"
    if view.setup.chase:
        return "chase"
    if view.setup.state == "NO_SETUP":
        return "no_setup"
    if not entry_allowed(view.setup):
        return "not_triggered"
    if view.symbol not in universe:
        return "not_in_universe"
    if market_reason is not None:
        return market_reason
    if not sizeable:
        return "cannot_recommend_size"
    if view.symbol in open_symbols:
        return "already_open"
    return None


def _zero_reason(
    port_room: float,
    side_room: float,
    corr_room: float,
    room_qty: float,
    risk_qty: float,
) -> str:
    if room_qty + 1e-12 < risk_qty:
        return "margin"
    if port_room <= side_room and port_room <= corr_room:
        return "risk_cap"
    if side_room <= corr_room:
        return "side_cap"
    return "corr_cap"


def _group_used(
    symbol: str,
    groups: Sequence[tuple[str, ...]],
    open_pct: Mapping[str, float],
    admitted_pct: Mapping[str, float],
    pending_pct: Mapping[str, float],
) -> float:
    """Correlation room already used by siblings and by pending exposure.

    Pending stop-risk inside the candidate's group is in ``open_pct``.
    Pending stop-risk outside that group is still reserved, so a missing
    correlation does not free the cap.
    """
    members = next((group for group in groups if symbol in group), (symbol,))
    member_set = set(members)
    used = 0.0
    for name in members:
        if name == symbol:
            continue
        used += open_pct.get(name, 0.0)
        used += admitted_pct.get(name, 0.0)
    for name, share in pending_pct.items():
        if name in member_set:
            continue
        used += share
    return used


def _pending_wallet_margin(account: AccountContext) -> float | None:
    """Verified pending margin for the wallet cap, or None when it is unknown.

    Every supplied ``reserved_margin_usdt`` counts, including reduce-only.
    A risk-increasing order without that figure is unknown and sizing must
    refuse. A reduce-only order without it does not reserve room and does
    not refuse. The sum is not subtracted from ``available_usdt``;
    callers already net committed margin out of available balance.
    """
    total = 0.0
    for order in account.pending_orders:
        if order.reserved_margin_usdt is None:
            if order.reduce_only:
                continue
            return None
        total += order.reserved_margin_usdt
    return total


def _open_wallet_margin(account: AccountContext) -> float | None:
    """Verified initial margin of open positions, or None when any is unknown.

    Isolated and cross both count. The figure is ``committed_initial_margin``:
    one number per position, not isolated margin plus the formula. The sum
    is not subtracted from ``available_usdt``.
    """
    total = 0.0
    for position in account.positions:
        margin = committed_initial_margin(position)
        if margin is None:
            return None
        total += margin
    return total


def _remaining_margin(account: AccountContext | None, settings: TraderSettings) -> float:
    """Margin still available for a new idea.

    ``available_usdt`` is already net of committed margin. Verified
    open-position initial margin and verified pending margin are subtracted
    only from the wallet cap (``MARGIN_CAP_PCT``). Buffered available
    balance then caps that room. Unknown initial margin on any open
    position, or a risk-increasing pending order with no reserved margin,
    refuses sizing.
    """
    if account is None:
        return 0.0
    buffer = catalog_float(settings, "MARGIN_BUFFER")
    cap = catalog_float(settings, "MARGIN_CAP_PCT") / 100
    available_room = account.available_usdt * buffer
    pending = _pending_wallet_margin(account)
    if pending is None:
        return 0.0
    held = _open_wallet_margin(account)
    if held is None:
        return 0.0
    used = pending + held
    wallet_room = account.wallet_usdt * cap - used
    return min(available_room, wallet_room)


def _failure(reason: str) -> str | None:
    if reason == "ok":
        return None
    return reason


def _size_status(
    sizeable: bool,
    views: Sequence[SymbolView],
    market_reasons: Mapping[str, str],
) -> str:
    """Account or every armable setup is blocked when the book cannot be sized."""
    if not sizeable:
        return "cannot_recommend_size"
    watched = [
        view for view in views if entry_allowed(view.setup) or view.setup.state in {"ARMED", "TRIGGERED"}
    ]
    if watched and all(market_reasons.get(view.symbol, "ok") != "ok" for view in watched):
        return "cannot_recommend_size"
    return "ok"


def _sanitize(views: Sequence[SymbolView], admissions: Sequence[Admission]) -> tuple[SymbolView, ...]:
    """Drop any quantity the admission did not approve."""
    by_symbol = {row.symbol: row for row in admissions}
    return tuple(replace(view, solo_size=_approved_size(by_symbol[view.symbol])) for view in views)


def _approved_size(decision: Admission) -> SizeResult:
    if (
        not decision.admitted
        or decision.qty is None
        or decision.leverage is None
        or decision.entry is None
        or decision.leverage < 1
    ):
        return no_size(decision.reason)
    return SizeResult(
        reason="ok",
        qty=decision.qty,
        leverage=decision.leverage,
        risk_usdt=decision.risk_usdt,
        risk_pct=decision.risk_pct,
        gross_risk_usdt=decision.gross_risk_usdt,
        fee_usdt=decision.fee_usdt,
        margin_usdt=decision.qty * decision.entry / decision.leverage,
    )


def _market_reason(
    snapshot: MarketSnapshot,
    view: SymbolView,
    settings: TraderSettings,
    now_ms: int,
) -> str:
    """Why this symbol cannot be sized, or ``ok``.

    Regime frames are always required. Trigger and invalidation frames are
    required when the setup is in a state that can arm or trigger. Freshness
    is recomputed from the last close versus ``now_ms`` and
    ``DATA_STALE_BARS``; a stored ``stale=False`` flag is not enough.
    """
    intervals = ["1d", "4h", "1h"]
    if view.setup.state in {"WATCH", "ARMED", "TRIGGERED"} or entry_allowed(view.setup):
        for key in ("TRG_TF", "INV_TF"):
            interval = catalog_str(settings, key)
            if interval not in intervals:
                intervals.append(interval)
    for interval in intervals:
        reason = _frame_reason(snapshot, view.symbol, interval, settings, now_ms)
        if reason is not None:
            return reason
    return "ok"


def _frame_reason(
    snapshot: MarketSnapshot,
    symbol: str,
    interval: str,
    settings: TraderSettings,
    now_ms: int,
) -> str | None:
    chosen, mixed = pick_series(snapshot, symbol, interval)
    if mixed:
        return "market_ambiguous"
    if chosen is None or not chosen.complete or not chosen.bars:
        return "market_incomplete"
    if _series_stale(chosen, settings, now_ms):
        return "market_stale"
    return None


def _series_stale(series: SeriesSnapshot, settings: TraderSettings, now_ms: int) -> bool:
    if series.stale or not series.bars:
        return True
    step = INTERVAL_MS[series.interval]
    last = series.bars[-1].close_time
    if now_ms < last:
        return True
    return now_ms - last > catalog_int(settings, "DATA_STALE_BARS") * step


def _refuse(view: SymbolView, reason: str) -> Admission:
    plan = view.plan
    return Admission(
        symbol=view.symbol,
        admitted=False,
        reason=reason,
        qty=None,
        leverage=None,
        risk_usdt=None,
        risk_pct=None,
        gross_risk_usdt=None,
        fee_usdt=None,
        entry=None if plan is None else plan.entry,
        stop=None if plan is None else plan.stop,
        targets=() if plan is None else tuple(level.price for level in plan.targets),
        side=None if plan is None else plan.side,
        scaled=False,
    )


def _warnings(
    assessment: AccountAssessment,
    portfolio: PortfolioView,
    overlay_notes: Sequence[str],
    market_reasons: Mapping[str, str],
) -> tuple[str, ...]:
    notes = list(overlay_notes)
    notes.extend(reason for reason in market_reasons.values() if reason != "ok")
    if assessment.reason == "missing_account":
        notes.append("missing_account")
    account = assessment.account
    if account is not None and not account.complete:
        notes.append("incomplete")
    if assessment.snapshot_stale:
        notes.append("snapshot_stale")
    if assessment.equity_stale:
        notes.append("equity_stale")
    if assessment.stale_symbols:
        notes.append("position_stale")
    if assessment.unknown_risk:
        notes.append("unknown_risk")
    if account is not None and account.pause_active is True:
        notes.append("pause_active")
    if account is not None and account.x4_mode == "warn":
        notes.append("x4_warn")
    if account is not None and account.x4_mode == "block":
        notes.append("x4_block")
    if portfolio.mutex_exceeded:
        notes.append("mutex_exceeded")
    if portfolio.over_ceiling:
        notes.append("over_ceiling")
    return tuple(sorted(set(notes)))


def _positive(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(name)
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(name)
    return number
