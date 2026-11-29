"""Position size from a plan and a caller-supplied account.

Quantity is risk budget divided by fee-inclusive stop risk. The budget is
``risk_pct`` of wallet times a quality scale between ``RISK_SCALE_MIN`` and
``RISK_SCALE_MAX``. The scale never exceeds 1, so size is never raised to
meet a target. Leverage is the greatest integer at or below ``MAX_LEVERAGE``
such that ``entry / leverage > LIQ_MULT * stop_distance``. That strict gap
is the liquidation bound: there is no maintenance-margin catalog key, and a
missing margin mode does not widen it. Equality is not enough, so 5× at
exactly ``LIQ_MULT`` times the stop distance is refused. Margin is then
capped by ``MARGIN_BUFFER`` of available balance and ``MARGIN_CAP_PCT`` of
wallet. Quantity is floored with a decimal quantum, never rounded up. An
unsizeable account returns no quantity and no leverage.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from jarvise_trader.account import AccountContext, assess_account
from jarvise_trader.plan import TradePlan, fee_rate_for, fee_share_pct, unit_risk
from jarvise_trader.read_settings import catalog_float, catalog_int, require_settings
from jarvise_trader.settings import TraderSettings


@dataclass(frozen=True, slots=True)
class SizeResult:
    """A sized idea, or a refusal with every quantity field left empty."""

    reason: str
    qty: float | None = None
    leverage: int | None = None
    risk_usdt: float | None = None
    risk_pct: float | None = None
    gross_risk_usdt: float | None = None
    fee_usdt: float | None = None
    budget_usdt: float | None = None
    scale: float | None = None
    margin_usdt: float | None = None


def no_size(reason: str) -> SizeResult:
    """Refusal. Callers must not read a quantity from this object."""
    return SizeResult(reason)


def quality_scale(score: object, settings: TraderSettings) -> float:
    """Map a 0–100 score into ``RISK_SCALE_MIN`` … ``RISK_SCALE_MAX``, capped at 1."""
    require_settings(settings)
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise TypeError("bad_score")
    number = float(score)
    if not math.isfinite(number):
        raise ValueError("bad_score")
    clamped = min(100.0, max(0.0, number))
    low = catalog_float(settings, "RISK_SCALE_MIN")
    high = catalog_float(settings, "RISK_SCALE_MAX")
    if high < low:
        high = low
    scale = low + (high - low) * (clamped / 100.0)
    if scale > 1.0:
        return 1.0
    return scale


def margin_budget_usdt(account: AccountContext, settings: TraderSettings) -> float:
    """USDT margin the book may use: buffer of available, and the wallet cap."""
    require_settings(settings)
    if not isinstance(account, AccountContext):
        raise TypeError("account_type")
    buffer = catalog_float(settings, "MARGIN_BUFFER")
    cap = catalog_float(settings, "MARGIN_CAP_PCT") / 100
    return min(account.available_usdt * buffer, account.wallet_usdt * cap)


def _leverage_within_bound(entry: float, required_distance: float, max_leverage: int) -> int:
    """Greatest integer leverage whose bankruptcy distance clears the bound.

    ``entry / leverage`` must be strictly greater than
    ``LIQ_MULT * stop_distance``. The bound is not loosened when the new
    idea has no margin mode: this library does not store a mode for the
    order it is sizing.
    """
    for candidate in range(max_leverage, 0, -1):
        if entry / candidate > required_distance:
            return candidate
    return 0


def floor_qty(qty: float) -> float:
    """Round quantity down to 1e-8. The result is never above the input."""
    if isinstance(qty, bool) or not isinstance(qty, (int, float)):
        raise TypeError("bad_qty")
    if not math.isfinite(qty) or qty <= 0:
        return 0.0
    quantum = Decimal("0.00000001")
    steps = (Decimal.from_float(qty) / quantum).to_integral_value(rounding=ROUND_DOWN)
    if steps <= 0:
        return 0.0
    return float(steps * quantum)


def size_position(
    plan: TradePlan,
    account: AccountContext | None,
    settings: TraderSettings,
    *,
    score: object,
    now_ms: int,
) -> SizeResult:
    """Size one plan. Fees are inside ``risk_usdt``; gross risk is separate."""
    require_settings(settings)
    if not isinstance(plan, TradePlan):
        raise TypeError("plan_type")
    assessment = assess_account(account, settings, now_ms)
    if not assessment.sizeable or assessment.account is None:
        return no_size("cannot_recommend_size")
    book = assessment.account
    distance = abs(plan.entry - plan.stop)
    if (
        not math.isfinite(plan.entry)
        or not math.isfinite(plan.stop)
        or plan.entry <= 0
        or plan.stop <= 0
        or distance <= 0
    ):
        return no_size("bad_prices")
    rate = fee_rate_for(settings)
    share = fee_share_pct(plan.entry, plan.stop, rate)
    if share > catalog_float(settings, "FEE_MAX_R_PCT"):
        return no_size("fee_max_r")
    scale = quality_scale(score, settings)
    risk_pct = book.risk_pct if book.risk_pct is not None else catalog_float(settings, "RISK_PCT_SOURCE")
    budget = book.wallet_usdt * (risk_pct / 100) * scale
    if budget <= 0 or not math.isfinite(budget):
        return no_size("budget")
    per_unit = unit_risk(plan.entry, plan.stop, rate)
    if per_unit <= 0 or not math.isfinite(per_unit):
        return no_size("bad_prices")
    required = catalog_int(settings, "LIQ_MULT") * distance
    leverage = _leverage_within_bound(plan.entry, required, catalog_int(settings, "MAX_LEVERAGE"))
    if leverage < 1:
        return no_size("liq_distance")
    margin_cap = margin_budget_usdt(book, settings)
    if margin_cap <= 0:
        return no_size("margin")
    raw_qty = budget / per_unit
    max_qty = margin_cap * leverage / plan.entry
    qty = floor_qty(min(raw_qty, max_qty))
    if qty <= 0:
        return no_size("margin" if max_qty < raw_qty else "budget")
    gross = qty * distance
    fee = qty * rate * (plan.entry + plan.stop)
    risk = qty * per_unit
    margin = qty * plan.entry / leverage
    return SizeResult(
        reason="ok",
        qty=qty,
        leverage=int(leverage),
        risk_usdt=risk,
        risk_pct=risk / book.wallet_usdt * 100,
        gross_risk_usdt=gross,
        fee_usdt=fee,
        budget_usdt=budget,
        scale=scale,
        margin_usdt=margin,
    )
