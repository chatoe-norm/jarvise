"""Pure Quick TP ladder maths. No database, no orders, no ``quick_live`` import.

Live ladder code re-exports these helpers so preview and execution share one
rounding and residual-qty rule. ``quick_tp2_r`` of ``0`` means TP2 is off.
"""

from __future__ import annotations

from decimal import Decimal

# Spec §5.1 hard bound: TP2 is off (0) or at least this many R.
TP2_MIN_R = Decimal("0.5")

PROBLEM_RANGE = "tp2_out_of_range"
PROBLEM_NOT_ABOVE_TP1 = "tp2_not_above_tp1"


def tp2_problem(tp1_r: Decimal, tp2_r: Decimal) -> str | None:
    """Why ``tp2_r`` cannot stand next to ``tp1_r``, or None. ``0`` means off and is always fine."""
    if tp2_r == 0:
        return None
    if tp2_r < TP2_MIN_R:
        return PROBLEM_RANGE
    if tp2_r <= tp1_r:
        return PROBLEM_NOT_ABOVE_TP1
    return None


def tp2_price(side: str, base: Decimal, r_dist: Decimal, tp2_r: Decimal) -> Decimal:
    """Raw TP2 level: ``base`` moved ``tp2_r`` times the frozen risk distance in profit direction."""
    move = tp2_r * r_dist
    return base + move if side == "long" else base - move


def on_profit_side(side: str, trigger: Decimal, mark: Decimal) -> bool:
    """True when ``trigger`` is still ahead of ``mark`` (a take profit that would not fire at once)."""
    return trigger > mark if side == "long" else trigger < mark


def tp2_qty(target_qty: Decimal, tp1_live_qty: Decimal, step: Decimal) -> Decimal:
    """Quantity for TP2: the bot residual minus the TP1 quantity still resting, floored to the lot step.

    The sum of resting take profits never exceeds ``target_qty``.
    """
    room = target_qty - tp1_live_qty
    if room <= 0:
        return Decimal("0")
    if step <= 0:
        return room
    return (room / step).to_integral_value(rounding="ROUND_DOWN") * step
