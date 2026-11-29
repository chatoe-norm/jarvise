"""Caller-supplied account and risk context. No I/O.

The market snapshot never carries balances, positions, or stops. This object
is a separate input. A stale or incomplete context is still valid:
``assess_account`` marks it unsizeable and the Risk Guard then refuses
quantity, leverage, and management actions. ``complete=True`` does not
skip the protective-risk check: an uncovered stop, a missing stop, a
zero risk figure with no stop, or a position missing leverage, margin
mode, or liquidation price is unknown risk.

``risk_pct`` is an optional owner override. The catalog default stays
``RISK_PCT_SOURCE`` (1.0). A production 3.0 is used only when the caller
puts that number here. Pause and X4 fields are status the caller already
computed. This module does not hard-block either one.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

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
    has_open_orders: bool = False
    stop_risk_usdt: float | None = None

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
        object.__setattr__(self, "has_open_orders", _flag(self.has_open_orders, "has_open_orders"))
        object.__setattr__(
            self,
            "stop_risk_usdt",
            _optional_finite(self.stop_risk_usdt, "stop_risk_usdt"),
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

    def __post_init__(self) -> None:
        object.__setattr__(self, "wallet_usdt", _finite(self.wallet_usdt, "wallet_usdt"))
        object.__setattr__(self, "available_usdt", _finite(self.available_usdt, "available_usdt"))
        object.__setattr__(self, "as_of_ms", _millis(self.as_of_ms, "as_of_ms"))
        object.__setattr__(self, "equity_as_of_ms", _millis(self.equity_as_of_ms, "equity_as_of_ms"))
        if isinstance(self.positions, (str, bytes)) or not isinstance(self.positions, Sequence):
            raise TypeError("positions")
        positions: list[AccountPosition] = []
        seen: set[str] = set()
        for item in self.positions:
            if not isinstance(item, AccountPosition):
                raise TypeError("position_type")
            if item.symbol in seen:
                raise ValueError("duplicate_symbol")
            seen.add(item.symbol)
            positions.append(item)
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
    stale = tuple(
        position.symbol
        for position in account.positions
        if now_ms < position.last_seen_ms or now_ms - position.last_seen_ms > pos_ms
    )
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


def _unknown_book(account: AccountContext) -> bool:
    """True when wallet or any open position cannot support a new size.

    ``AccountContext.complete`` is not consulted. A caller flag does not
    verify stops, leverage, margin mode, or liquidation. Isolated margin
    still has to be present when the mode is isolated.
    """
    if account.wallet_usdt <= 0:
        return True
    for position in account.positions:
        if position_risk_usdt(position, fee_bps=0) is None:
            return True
        if position.leverage is None or position.margin_mode is None:
            return True
        if position.liquidation_price is None:
            return True
        if position.margin_mode == "isolated" and position.isolated_margin is None:
            return True
    return False


def _stop_verified(position: AccountPosition) -> bool:
    """A real covered stop. A risk figure alone is not coverage."""
    return position.stop_covered and position.stop is not None


def position_risk_usdt(position: AccountPosition, *, fee_bps: int) -> float | None:
    """Stop risk in USDT, or None when the stop is not verified.

    A caller-supplied ``stop_risk_usdt`` is the figure only after a real
    covered stop is present (the F4 fixture uses this so 23.95 + 23.95 stays
    47.90). ``stop_risk_usdt=0`` with no stop, or any figure with
    ``stop_covered`` false, is unknown. Otherwise risk is stop distance times
    quantity plus both-side fees.
    """
    if not isinstance(position, AccountPosition):
        raise TypeError("position_type")
    if isinstance(fee_bps, bool) or not isinstance(fee_bps, int) or fee_bps < 0:
        raise ValueError("bad_fee")
    if not _stop_verified(position):
        return None
    if position.stop_risk_usdt is not None:
        return position.stop_risk_usdt
    assert position.stop is not None
    distance = abs(position.entry - position.stop)
    fee = position.qty * (fee_bps / 10_000) * (position.entry + position.stop)
    return distance * position.qty + fee
