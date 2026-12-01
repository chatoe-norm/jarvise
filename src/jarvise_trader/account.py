"""Caller-supplied account and risk context. No I/O.

The market snapshot never carries balances, positions, or stops. This object
is a separate input. A stale or incomplete context is still valid:
``assess_account`` marks it unsizeable and the Risk Guard then refuses
quantity, leverage, and management actions. ``complete=True`` does not
skip the protective-risk check: an uncovered stop, a missing stop, a
supplied risk figure with no stop, or a position missing leverage, margin
mode, or liquidation price is unknown risk.

``orders_complete`` is separate. It means the caller has verified the
outstanding-order inventory. Pending entries live on ``pending_orders``,
not on ``has_resting_entry`` (that flag is a resting entry order on an open
position). A missing or incomplete inventory is unknown risk.

A covered stop has a fee-inclusive floor from its own fields. A supplied
``stop_risk_usdt`` may raise that floor and must not lower it.

Committed initial margin is ``qty * entry / leverage`` for every open
position whose leverage and margin mode are known. Isolated mode reserves
the larger of that figure and ``isolated_margin``; the two are not added.
Cross mode reserves the formula only. A missing leverage, mode, or isolated
figure, or a non-finite result, is unknown risk. The Risk Guard subtracts
that verified figure from the wallet cap only and does not subtract it from
``available_usdt`` again.

``maintenance_margin_rate``, ``liquidation_fee_rate``, and
``new_margin_mode`` are the context sizing needs for a liquidation-distance
bound. They are not catalog keys. Missing context refuses sizing.

``risk_pct`` is an optional owner override. The catalog default stays
``RISK_PCT_SOURCE`` (1.0). A production 3.0 is used only when the caller
puts that number here. Pause and X4 fields are status the caller already
computed. This module does not hard-block either one.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from jarvise_trader.read_settings import catalog_float, catalog_int, require_settings
from jarvise_trader.sources import SourceError, require_symbol

_SIDES = frozenset({"long", "short"})
_MARGIN_MODES = frozenset({"isolated", "cross"})
_X4_MODES = frozenset({"warn", "block"})


def _finite(value: object, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(name)
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(name)
    if positive and number <= 0:
        raise ValueError(name)
    if number < 0:
        raise ValueError(name)
    return number


def _optional_finite(value: object, name: str, *, positive: bool = False) -> float | None:
    if value is None:
        return None
    return _finite(value, name, positive=positive)


def _millis(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError(name)
    return value


def _exact_price(value: object, name: str) -> Decimal | None:
    """Keep a snapshot price exact. Floats are not accepted on this field."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise TypeError(name)
    if not value.is_finite() or value <= 0:
        raise ValueError(name)
    return value


def _flag(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(name)
    return value


@dataclass(frozen=True, slots=True)
class AccountPosition:
    """One open position the caller already knows about."""

    symbol: str
    side: str
    qty: float
    entry: float
    last_seen_ms: int
    stop: float | None = None
    stop_covered: bool = False
    leverage: int | None = None
    margin_mode: str | None = None
    isolated_margin: float | None = None
    liquidation_price: float | None = None
    mark: float | None = None
    has_resting_entry: bool = False
    stop_risk_usdt: float | None = None
    liq_fee_rate: float | None = None
    stop_exact: Decimal | None = None
    liquidation_exact: Decimal | None = None
    mark_exact: Decimal | None = None

    def __post_init__(self) -> None:
        if self.side not in _SIDES:
            raise ValueError("bad_side")
        try:
            symbol = require_symbol(self.symbol)
        except SourceError as exc:
            raise ValueError("bad_symbol") from exc
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "qty", _finite(self.qty, "qty", positive=True))
        object.__setattr__(self, "entry", _finite(self.entry, "entry", positive=True))
        object.__setattr__(self, "last_seen_ms", _millis(self.last_seen_ms, "last_seen_ms"))
        object.__setattr__(self, "stop", _optional_finite(self.stop, "stop", positive=True))
        object.__setattr__(self, "stop_covered", _flag(self.stop_covered, "stop_covered"))
        if self.leverage is not None and (
            isinstance(self.leverage, bool) or not isinstance(self.leverage, int)
        ):
            raise TypeError("leverage")
        if self.leverage is not None and not 1 <= self.leverage <= 125:
            raise ValueError("leverage")
        if self.margin_mode is not None and self.margin_mode not in _MARGIN_MODES:
            raise ValueError("margin_mode")
        object.__setattr__(
            self,
            "isolated_margin",
            _optional_finite(self.isolated_margin, "isolated_margin"),
        )
        object.__setattr__(
            self,
            "liquidation_price",
            _optional_finite(self.liquidation_price, "liquidation_price", positive=True),
        )
        object.__setattr__(self, "mark", _optional_finite(self.mark, "mark", positive=True))
        object.__setattr__(self, "has_resting_entry", _flag(self.has_resting_entry, "has_resting_entry"))
        object.__setattr__(
            self,
            "stop_risk_usdt",
            _optional_finite(self.stop_risk_usdt, "stop_risk_usdt"),
        )
        rate = _optional_finite(self.liq_fee_rate, "liq_fee_rate", positive=True)
        if rate is not None and rate > 1:
            raise ValueError("liq_fee_rate")
        object.__setattr__(self, "liq_fee_rate", rate)
        object.__setattr__(self, "stop_exact", _exact_price(self.stop_exact, "stop_exact"))
        object.__setattr__(
            self,
            "liquidation_exact",
            _exact_price(self.liquidation_exact, "liquidation_exact"),
        )
        object.__setattr__(self, "mark_exact", _exact_price(self.mark_exact, "mark_exact"))


@dataclass(frozen=True, slots=True)
class PendingExposure:
    """One verified outstanding order that is not an open position.

    ``reduce_only`` orders do not add stop-risk or a mutex slot. Any other
    order is risk-increasing and needs a covered stop before it can reserve
    capacity. Callers already reduce ``available_usdt`` by committed margin.
    The Risk Guard subtracts verified ``reserved_margin_usdt`` from the
    wallet cap only, and does not subtract it from available balance again.
    A risk-increasing order with no reserved margin is not sized.
    """

    symbol: str
    side: str
    qty: float
    entry: float
    last_seen_ms: int
    stop: float | None = None
    stop_covered: bool = False
    stop_risk_usdt: float | None = None
    reduce_only: bool = False
    reserved_margin_usdt: float | None = None

    def __post_init__(self) -> None:
        if self.side not in _SIDES:
            raise ValueError("bad_side")
        try:
            symbol = require_symbol(self.symbol)
        except SourceError as exc:
            raise ValueError("bad_symbol") from exc
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "qty", _finite(self.qty, "qty", positive=True))
        object.__setattr__(self, "entry", _finite(self.entry, "entry", positive=True))
        object.__setattr__(self, "last_seen_ms", _millis(self.last_seen_ms, "last_seen_ms"))
        object.__setattr__(self, "stop", _optional_finite(self.stop, "stop", positive=True))
        object.__setattr__(self, "stop_covered", _flag(self.stop_covered, "stop_covered"))
        object.__setattr__(self, "reduce_only", _flag(self.reduce_only, "reduce_only"))
        object.__setattr__(
            self,
            "stop_risk_usdt",
            _optional_finite(self.stop_risk_usdt, "stop_risk_usdt"),
        )
        object.__setattr__(
            self,
            "reserved_margin_usdt",
            _optional_finite(self.reserved_margin_usdt, "reserved_margin_usdt"),
        )


@dataclass(frozen=True, slots=True)
class AccountContext:
    """Frozen account picture. ``complete=False`` is allowed."""

    wallet_usdt: float
    available_usdt: float
    as_of_ms: int
    equity_as_of_ms: int
    positions: tuple[AccountPosition, ...]
    complete: bool
    risk_pct: float | None = None
    pause_active: bool | None = None
    pause_reason: str | None = None
    x4_mode: str | None = None
    x4_remaining: int | None = None
    pending_orders: tuple[PendingExposure, ...] = ()
    orders_complete: bool = False
    maintenance_margin_rate: float | None = None
    liquidation_fee_rate: float | None = None
    new_margin_mode: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "wallet_usdt", _finite(self.wallet_usdt, "wallet_usdt"))
        object.__setattr__(self, "available_usdt", _finite(self.available_usdt, "available_usdt"))
        object.__setattr__(self, "as_of_ms", _millis(self.as_of_ms, "as_of_ms"))
        object.__setattr__(self, "equity_as_of_ms", _millis(self.equity_as_of_ms, "equity_as_of_ms"))
        if isinstance(self.positions, (str, bytes)) or not isinstance(self.positions, Sequence):
            raise TypeError("positions")
        positions: list[AccountPosition] = []
        seen: set[str] = set()
        for position in self.positions:
            if not isinstance(position, AccountPosition):
                raise TypeError("position_type")
            if position.symbol in seen:
                raise ValueError("duplicate_symbol")
            seen.add(position.symbol)
            positions.append(position)
        object.__setattr__(self, "positions", tuple(positions))
        object.__setattr__(self, "complete", _flag(self.complete, "complete"))
        if self.risk_pct is not None:
            number = _finite(self.risk_pct, "risk_pct", positive=True)
            if number > 100:
                raise ValueError("risk_pct")
            object.__setattr__(self, "risk_pct", number)
        if self.pause_active is not None:
            object.__setattr__(self, "pause_active", _flag(self.pause_active, "pause_active"))
        if self.pause_reason is not None:
            if not isinstance(self.pause_reason, str) or not self.pause_reason.isascii():
                raise ValueError("pause_reason")
            if not 1 <= len(self.pause_reason) <= 64 or not self.pause_reason.replace("_", "").isalnum():
                raise ValueError("pause_reason")
        if self.x4_mode is not None and self.x4_mode not in _X4_MODES:
            raise ValueError("x4_mode")
        if self.x4_remaining is not None:
            object.__setattr__(self, "x4_remaining", _millis(self.x4_remaining, "x4_remaining"))
        if isinstance(self.pending_orders, (str, bytes)) or not isinstance(self.pending_orders, Sequence):
            raise TypeError("pending_orders")
        pending: list[PendingExposure] = []
        for order in self.pending_orders:
            if not isinstance(order, PendingExposure):
                raise TypeError("pending_type")
            pending.append(order)
        object.__setattr__(self, "pending_orders", tuple(pending))
        object.__setattr__(self, "orders_complete", _flag(self.orders_complete, "orders_complete"))
        if self.maintenance_margin_rate is not None:
            rate = _finite(self.maintenance_margin_rate, "maintenance_margin_rate", positive=True)
            if rate > 1:
                raise ValueError("maintenance_margin_rate")
            object.__setattr__(self, "maintenance_margin_rate", rate)
        if self.liquidation_fee_rate is not None:
            fee_rate = _finite(self.liquidation_fee_rate, "liquidation_fee_rate")
            if fee_rate > 1:
                raise ValueError("liquidation_fee_rate")
            object.__setattr__(self, "liquidation_fee_rate", fee_rate)
        if self.new_margin_mode is not None and self.new_margin_mode not in _MARGIN_MODES:
            raise ValueError("new_margin_mode")


@dataclass(frozen=True, slots=True)
class AccountAssessment:
    """Freshness verdict. Unsizeable contexts still keep the original object."""

    account: AccountContext | None
    snapshot_stale: bool
    equity_stale: bool
    stale_symbols: tuple[str, ...]
    unknown_risk: bool
    sizeable: bool
    reason: str


def resolve_risk_pct(account: AccountContext | None, settings: object) -> float:
    """Caller override when present, otherwise ``RISK_PCT_SOURCE``."""
    if account is not None and account.risk_pct is not None:
        return account.risk_pct
    return catalog_float(settings, "RISK_PCT_SOURCE")


def assess_account(
    account: AccountContext | None,
    settings: object,
    now_ms: int,
) -> AccountAssessment:
    """Mark stale, incomplete, and unknown-risk books as unsizeable.

    Age uses ``now_ms`` from the caller. There is no wall-clock read.
    A timestamp in the future is stale. The snapshot age limit is
    ``ACCOUNT_SNAPSHOT_MAX_AGE_S``. Equity uses ``EQUITY_STALE_MIN``.
    A position whose ``last_seen_ms`` is older than ``POS_STALE_MIN`` makes
    the whole book unsizeable.
    """
    require_settings(settings)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("bad_time")
    if account is None:
        return AccountAssessment(None, False, False, (), False, False, "missing_account")
    if not isinstance(account, AccountContext):
        raise TypeError("account_type")
    max_age_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_AGE_S") * 1000
    equity_ms = catalog_int(settings, "EQUITY_STALE_MIN") * 60_000
    pos_ms = catalog_int(settings, "POS_STALE_MIN") * 60_000
    snapshot_stale = now_ms < account.as_of_ms or now_ms - account.as_of_ms > max_age_ms
    equity_stale = now_ms < account.equity_as_of_ms or now_ms - account.equity_as_of_ms > equity_ms
    stale_names = [
        position.symbol
        for position in account.positions
        if now_ms < position.last_seen_ms or now_ms - position.last_seen_ms > pos_ms
    ]
    stale_names.extend(
        order.symbol
        for order in account.pending_orders
        if now_ms < order.last_seen_ms or now_ms - order.last_seen_ms > pos_ms
    )
    stale = tuple(stale_names)
    unknown = _unknown_book(account)
    reason = "ok"
    if not account.complete:
        reason = "incomplete"
    elif snapshot_stale:
        reason = "snapshot_stale"
    elif equity_stale:
        reason = "equity_stale"
    elif stale:
        reason = "position_stale"
    elif unknown:
        reason = "unknown_risk"
    sizeable = reason == "ok"
    return AccountAssessment(
        account,
        snapshot_stale,
        equity_stale,
        stale,
        unknown,
        sizeable,
        reason,
    )


def committed_initial_margin(position: AccountPosition) -> float | None:
    """Verified initial margin, or None when it cannot be established.

    The formula is ``qty * entry / leverage`` for isolated and cross.
    Isolated reserves the larger of that formula and ``isolated_margin``.
    Those two figures are not added: a locked isolated balance above the
    formula stays reserved, and a formula above a smaller isolated figure
    stays reserved. Cross reserves the formula only. A supplied
    ``isolated_margin`` on a cross position is not a second commitment.
    Missing leverage, margin mode, or isolated margin, and a non-finite
    formula, are unknown.
    """
    if not isinstance(position, AccountPosition):
        raise TypeError("position_type")
    if position.leverage is None or position.margin_mode is None:
        return None
    initial = position.qty * position.entry / position.leverage
    if not math.isfinite(initial):
        return None
    if position.margin_mode == "isolated":
        if position.isolated_margin is None:
            return None
        return max(position.isolated_margin, initial)
    return initial


def _unknown_book(account: AccountContext) -> bool:
    """True when wallet, positions, or pending orders cannot support a new size.

    ``AccountContext.complete`` is not consulted. A caller flag does not
    verify stops, leverage, margin mode, liquidation, or initial margin.
    Every open position needs a verified committed initial margin.
    ``orders_complete`` is required: an unverified outstanding-order
    inventory is unknown. A risk-increasing pending order without a covered
    stop is unknown. Reduce-only orders do not add risk.
    """
    if account.wallet_usdt <= 0 or not account.orders_complete:
        return True
    for position in account.positions:
        if position_risk_usdt(position, fee_bps=0) is None:
            return True
        if position.liquidation_price is None:
            return True
        if committed_initial_margin(position) is None:
            return True
    for order in account.pending_orders:
        if order.reduce_only:
            continue
        if pending_risk_usdt(order, fee_bps=0) is None:
            return True
    return False


def position_risk_usdt(position: AccountPosition, *, fee_bps: int) -> float | None:
    """Stop risk in USDT, or None when the stop is not verified.

    The floor is stop distance times quantity plus both-side fees. A
    supplied ``stop_risk_usdt`` is used only when it is at least that floor.
    A lower figure, including zero, does not hide the exposure. The F4
    23.95 value matches this floor at 6 bps. A figure with no covered stop
    is unknown.
    """
    if not isinstance(position, AccountPosition):
        raise TypeError("position_type")
    _checked_fee(fee_bps)
    return _risk_from_stop(
        qty=position.qty,
        entry=position.entry,
        stop=position.stop,
        stop_covered=position.stop_covered,
        stop_risk_usdt=position.stop_risk_usdt,
        fee_bps=fee_bps,
    )


def pending_risk_usdt(order: PendingExposure, *, fee_bps: int) -> float | None:
    """Stop risk of a risk-increasing pending order, or None when unverified."""
    if not isinstance(order, PendingExposure):
        raise TypeError("pending_type")
    _checked_fee(fee_bps)
    if order.reduce_only:
        return 0.0
    return _risk_from_stop(
        qty=order.qty,
        entry=order.entry,
        stop=order.stop,
        stop_covered=order.stop_covered,
        stop_risk_usdt=order.stop_risk_usdt,
        fee_bps=fee_bps,
    )


def _checked_fee(fee_bps: int) -> None:
    if isinstance(fee_bps, bool) or not isinstance(fee_bps, int) or fee_bps < 0:
        raise ValueError("bad_fee")


def _fee_floor(qty: float, entry: float, stop: float, fee_bps: int) -> Decimal:
    """Fee-inclusive stop risk. Both sides use ``fee_bps`` per side."""
    quantity = Decimal(str(qty))
    px_entry = Decimal(str(entry))
    px_stop = Decimal(str(stop))
    distance = abs(px_entry - px_stop)
    fee = quantity * (Decimal(fee_bps) / Decimal(10_000)) * (px_entry + px_stop)
    return distance * quantity + fee


def _risk_from_stop(
    *,
    qty: float,
    entry: float,
    stop: float | None,
    stop_covered: bool,
    stop_risk_usdt: float | None,
    fee_bps: int,
) -> float | None:
    if not stop_covered or stop is None:
        return None
    floor = _fee_floor(qty, entry, stop, fee_bps)
    if stop_risk_usdt is None or Decimal(str(stop_risk_usdt)) < floor:
        return float(floor)
    return float(stop_risk_usdt)
