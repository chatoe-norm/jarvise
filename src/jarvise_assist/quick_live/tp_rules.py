"""PR-5a TP ladder rules (spec §5.1, §3.5.7, §3.6). Pure maths and two settings reads.

Nothing here places or cancels an order. ``protect_ladder`` does that, and only
through ``send_write``, which needs the PR-4b write route (guard ``on`` plus the
mode gates). With the guard at its default ``alert`` nothing here writes.

``quick_tp2_r`` is ``0`` (TP2 off) or between ``TP2_MIN_R`` and the registry
maximum, and it must sit above ``quick_tp1_r`` whenever it is on. That rule is
enforced on BOTH writes: ``repo.set_inert_override`` / ``clear_inert_override``
for ``quick_tp2_r`` and ``quick_config.set_quick_config`` for ``quick_tp1_r``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from jarvise_assist.quick_live.settings_inert import default_inert_text, parse_stored_inert

TP2_KEY = "quick_tp2_r"
TP1_KEY = "quick_tp1_r"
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


def _stored_text(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM assist_quick_inert_setting WHERE key=?", (key,)).fetchone()
    return None if row is None else str(row[0])


def stored_tp2_r(conn: sqlite3.Connection) -> Decimal:
    """The stored ``quick_tp2_r``, or the registry default. A bad stored value raises ``ValueError``."""
    raw = _stored_text(conn, TP2_KEY)
    if raw is None:
        raw = default_inert_text(TP2_KEY)
    parsed = parse_stored_inert(TP2_KEY, raw)
    if not isinstance(parsed, Decimal):
        raise ValueError(TP2_KEY)
    return parsed


def stored_tp1_r(conn: sqlite3.Connection) -> Decimal:
    """``quick_tp1_r`` as the visible Quick config holds it (defaults and clamps applied)."""
    from jarvise_assist.quick_config import get_quick_config

    return Decimal(str(get_quick_config(conn).values[TP1_KEY]))


@dataclass(frozen=True)
class LadderSettings:
    tp1_r: Decimal
    tp1_close_pct: Decimal
    tp2_r: Decimal
    problem: str | None


def load_ladder_settings(conn: sqlite3.Connection) -> LadderSettings:
    """TP1 distance and share, and TP2 distance. ``problem`` is set when the pair breaks the rule.

    A stored pair can break it only by a path that bypassed both guarded writes
    (a direct database edit, or an old row). The ladder then places no TP2.
    """
    from jarvise_assist.quick_config import get_quick_config

    values = get_quick_config(conn).values
    tp1 = Decimal(str(values[TP1_KEY]))
    pct = Decimal(str(values["quick_tp1_close_pct"]))
    tp2 = stored_tp2_r(conn)
    return LadderSettings(tp1, pct, tp2, tp2_problem(tp1, tp2))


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


def decimal_text(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None
