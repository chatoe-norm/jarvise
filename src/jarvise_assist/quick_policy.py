"""Pure Quick admission invariants for read-only review.

This module does not import ``quick_live``. The formulas match
``quick_live.policy.validate_invariants``.
"""

from __future__ import annotations

from decimal import Context, Decimal, localcontext

POLICY_DECIMAL_PREC = 28
_POLICY_MONEY = Context(prec=POLICY_DECIMAL_PREC)
_ONE = Decimal(1)
_TWO = Decimal(2)
_EIGHT = Decimal(8)
_HUNDRED = Decimal(100)
_BPS = Decimal(10000)
_CAP_BELOW_CONCURRENT = "cap_below_concurrent"
_CAP_MARGIN = "cap_margin"
_RISK_PCT = "risk_pct_frozen"
_FEE_BPS = "fee_bps_per_side"


def review_cap_u(
    *,
    day_loss_cap_r: Decimal,
    day_loss_cap_pct: Decimal,
    risk_pct: Decimal,
) -> Decimal | None:
    """Minimum enabled day-cap leg in U. ``None`` means both legs are off."""
    with localcontext(_POLICY_MONEY):
        if risk_pct <= 0:
            raise ValueError(_RISK_PCT)
        legs: list[Decimal] = []
        if day_loss_cap_r > 0:
            legs.append(day_loss_cap_r)
        if day_loss_cap_pct > 0:
            legs.append(day_loss_cap_pct / risk_pct)
        if not legs:
            return None
        return min(legs)


def review_cost_margin_c(
    *,
    cost_notional_per_u: Decimal,
    funding_horizon_h: int,
    funding_est_bps_per_8h: Decimal,
    fee_bps_per_side: Decimal,
) -> Decimal:
    """Settings-time cost allowance in U."""
    with localcontext(_POLICY_MONEY):
        if fee_bps_per_side < 0:
            raise ValueError(_FEE_BPS)
        funding = funding_est_bps_per_8h * Decimal(funding_horizon_h) / _EIGHT
        return cost_notional_per_u * (_TWO * fee_bps_per_side + funding) / _BPS


def review_policy_invariants(
    *,
    day_loss_cap_r: Decimal,
    day_loss_cap_pct: Decimal,
    cap_tol_pct: Decimal,
    max_concurrent: int,
    cost_notional_per_u: Decimal,
    funding_horizon_h: int,
    funding_est_bps_per_8h: Decimal,
    risk_pct: Decimal,
    fee_bps_per_side: Decimal,
) -> tuple[str, ...]:
    """Empty means the stored policy may admit a new Quick."""
    with localcontext(_POLICY_MONEY):
        if risk_pct <= 0:
            return (_RISK_PCT,)
        if fee_bps_per_side < 0:
            return (_FEE_BPS,)
        limit = review_cap_u(
            day_loss_cap_r=day_loss_cap_r,
            day_loss_cap_pct=day_loss_cap_pct,
            risk_pct=risk_pct,
        )
        if limit is None:
            return ()
        reasons: list[str] = []
        concurrent = Decimal(max_concurrent)
        if limit < concurrent:
            reasons.append(_CAP_BELOW_CONCURRENT)
        left = limit * (_ONE + cap_tol_pct / _HUNDRED)
        right = concurrent * (
            _ONE
            + review_cost_margin_c(
                cost_notional_per_u=cost_notional_per_u,
                funding_horizon_h=funding_horizon_h,
                funding_est_bps_per_8h=funding_est_bps_per_8h,
                fee_bps_per_side=fee_bps_per_side,
            )
        )
        if left < right:
            reasons.append(_CAP_MARGIN)
        return tuple(reasons)


def expected_payable_funding(
    *,
    notional: Decimal,
    funding_est_bps_per_8h: Decimal,
    funding_horizon_h: int,
) -> Decimal:
    """Expected funding cost. A receipt is not a credit."""
    with localcontext(_POLICY_MONEY):
        if notional <= 0 or funding_est_bps_per_8h <= 0 or funding_horizon_h <= 0:
            return Decimal("0")
        return notional * funding_est_bps_per_8h / _BPS * Decimal(funding_horizon_h) / _EIGHT
