"""PR-5b pure rules (spec §5, §5.1, §4.4, §3.6): grid, offset and risk maths. No I/O, no orders.

* The time-stop grid rule ``candles x tf minutes = minutes`` (``grid_candles``).
  Every write of ``quick_time_stop_minutes`` or ``quick_time_stop_tf`` re-derives
  the candle count (or refuses), and a ``quick_time_stop_candles`` write
  re-derives the minutes (``quick_config``), so any one key can be changed alone.
* ``quick_postfill_close_pct`` stays above ``quick_postfill_trim_pct``.
* The break-even level: break-even plus an offset, never beyond the R cap.
* The trim quantity: the size whose all-in risk at the stop equals the plan.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

TF_MINUTES: dict[str, int] = {"1m": 1, "3m": 3, "5m": 5, "15m": 15}
CANDLES_RANGE = (2, 48)
MINUTES_RANGE = (5, 720)
_BPS = Decimal("10000")
_PCT = Decimal("100")


def grid_candles(tf: str, minutes: int) -> int:
    """Candle count that tiles ``minutes`` with ``tf``. Raises ``ValueError('time_stop_invariant:...')``."""
    step = TF_MINUTES.get(tf)
    if step is None:
        raise ValueError("time_stop_invariant:tf")
    if minutes < MINUTES_RANGE[0] or minutes > MINUTES_RANGE[1]:
        raise ValueError("time_stop_invariant:minutes_range")
    if minutes % step != 0:
        raise ValueError("time_stop_invariant:not_a_whole_number_of_bars")
    candles = minutes // step
    if candles < CANDLES_RANGE[0] or candles > CANDLES_RANGE[1]:
        raise ValueError("time_stop_invariant:candles_range")
    return candles


def postfill_problem(trim_pct: int, close_pct: int) -> str | None:
    """The §5 rule ``quick_postfill_close_pct > quick_postfill_trim_pct``."""
    if close_pct <= trim_pct:
        return "postfill_close_not_above_trim"
    return None


def be_offset(
    *,
    mode: str,
    base: Decimal,
    r_dist: Decimal,
    fee_bps_per_side: Decimal,
    offset_pct: Decimal,
    max_r: Decimal,
) -> Decimal:
    """Price offset above (long) or below (short) the entry. Capped at ``max_r`` x ``r_dist``.

    ``fees``: the round-trip fee estimate, ``2 x fee_bps_per_side`` of the entry price.
    ``pct``: ``offset_pct`` percent of the entry price.
    """
    raw = base * (2 * fee_bps_per_side / _BPS) if mode == "fees" else base * offset_pct / _PCT
    cap = max_r * r_dist
    return min(raw, cap) if raw > cap else raw


def be_level(side: str, base: Decimal, offset: Decimal, tick: Decimal) -> Decimal:
    """Break-even stop level, rounded toward the entry so the cap holds: long down, short up."""
    raw = base + offset if side == "long" else base - offset
    if tick <= 0:
        return raw
    mode = ROUND_FLOOR if side == "long" else ROUND_CEILING
    level = (raw / tick).to_integral_value(rounding=mode) * tick
    # Never worse than break-even itself (rounding must not push the stop to the loss side).
    if side == "long":
        return max(level, _tick_up(base, tick))
    return min(level, _tick_down(base, tick))


def _tick_up(price: Decimal, tick: Decimal) -> Decimal:
    return (price / tick).to_integral_value(rounding=ROUND_CEILING) * tick


def _tick_down(price: Decimal, tick: Decimal) -> Decimal:
    return (price / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


def stop_buffer(mark: Decimal, tick: Decimal, buffer_pct: Decimal, buffer_ticks: int) -> Decimal:
    """``max(pct of mark, ticks x tick)``: how far behind the mark a moved stop must sit."""
    return max(mark * buffer_pct / _PCT, tick * buffer_ticks)


def behind_mark(side: str, level: Decimal, mark: Decimal, buffer: Decimal) -> bool:
    """True when ``level`` sits at least ``buffer`` on the loss side of ``mark``."""
    return level <= mark - buffer if side == "long" else level >= mark + buffer


def tighter(side: str, new: Decimal, old: Decimal) -> bool:
    """Strictly tighter: a long stop higher, a short stop lower."""
    return new > old if side == "long" else new < old


def risk_at_stop(qty: Decimal, entry: Decimal, stop: Decimal, fee_bps_per_side: Decimal) -> Decimal:
    """All-in loss at the stop: price risk plus entry and exit fees on the entry notional."""
    return abs(entry - stop) * qty + qty * entry * (2 * fee_bps_per_side / _BPS)


def plan_qty(planned_risk: Decimal, entry: Decimal, stop: Decimal, fee_bps_per_side: Decimal) -> Decimal:
    """Quantity whose all-in risk at ``stop`` from ``entry`` equals ``planned_risk``."""
    per_unit = abs(entry - stop) + entry * (2 * fee_bps_per_side / _BPS)
    if per_unit <= 0:
        return Decimal("0")
    return planned_risk / per_unit


def wrong_side(side: str, stop: Decimal, mark: Decimal) -> bool:
    """The stop is on the wrong side of the mark (it would fire at once)."""
    return stop >= mark if side == "long" else stop <= mark


def favourable_r(side: str, best: Decimal, base: Decimal, r_dist: Decimal) -> Decimal:
    """Best excursion in R from the actual entry: highest high for a long, lowest low for a short."""
    move = best - base if side == "long" else base - best
    return move / r_dist


def wilder_atr(bars: list[tuple[Decimal, Decimal, Decimal]], period: int) -> Decimal | None:
    """Simple mean of the last ``period`` true ranges. ``bars`` are ``(high, low, close)``, oldest first.

    Needs ``period + 1`` bars (the first supplies the previous close). None otherwise.
    """
    if period < 1 or len(bars) < period + 1:
        return None
    ranges: list[Decimal] = []
    for previous, current in zip(bars[-period - 1 : -1], bars[-period:], strict=True):
        high, low, _close = current
        prev_close = previous[2]
        ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return sum(ranges, Decimal("0")) / Decimal(period)


__all__ = [
    "CANDLES_RANGE",
    "MINUTES_RANGE",
    "TF_MINUTES",
    "be_level",
    "be_offset",
    "behind_mark",
    "favourable_r",
    "grid_candles",
    "plan_qty",
    "postfill_problem",
    "risk_at_stop",
    "stop_buffer",
    "tighter",
    "wilder_atr",
    "wrong_side",
]
