"""Position sizing for trade-assistant signals. Pure helpers; one warning on re-quote."""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal

from jarvise_analyze.engine import CONFIDENCE_THRESHOLD
from jarvise_assist.cap_env import parse_positive_int_setting

logger = logging.getLogger(__name__)

MAX_LEVERAGE = 5
_REASON_ORDER = ("step", "leverage_cap", "margin_cap", "requote_cap")
CHASE_R = Decimal("0.3")
TARGET_R = Decimal("2")
MAX_OPEN_IDEAS = 2
PORTFOLIO_RISK_MULTIPLIER = Decimal("2")
PORTFOLIO_RISK_CAP_CEILING_PCT = Decimal("6")
IDEA_LOOKBACK_MS = 4 * 3_600_000
BANGKOK = timezone(timedelta(hours=7), name="Asia/Bangkok")
# Assist cron: 25 0,4,8,12,16,20 Asia/Bangkok
ASSIST_HOURS = (0, 4, 8, 12, 16, 20)
ASSIST_MINUTE = 25
SAME_IDEA_MS = 24 * 3_600_000
FOUR_H_MS = 4 * 3_600_000
# Paper-run (00/04/08/... Bangkok) writes the analysis for a 4h bar one hour after
# the bar closes. Allow 10 more minutes for the run to finish. The assist jobs run
# later than this (signal :25, morning 08:20), so they still require the newest bar.
ANALYSIS_PUBLISH_LAG_MS = 70 * 60_000
# Round-trip fee for main assist sizing (same default as Quick). Conservative vs
# track.py VIP0 5 bps — slightly smaller size is preferred over understating risk.
ASSIST_FEE_BPS_PER_SIDE = Decimal("6")


def max_open_ideas(env: Mapping[str, str] | None = None) -> int:
    """Main open-idea cap. Reads ``JARVISE_ASSIST_MAX_OPEN_IDEAS`` at call time.

    Blank or unset keeps ``MAX_OPEN_IDEAS``. Invalid values warn once and fall
    back to that constant. Callers that pass an explicit int still override this.
    """
    if env is None:
        raw = os.environ.get("JARVISE_ASSIST_MAX_OPEN_IDEAS")
    else:
        raw = env.get("JARVISE_ASSIST_MAX_OPEN_IDEAS")
    return parse_positive_int_setting(
        "JARVISE_ASSIST_MAX_OPEN_IDEAS",
        raw,
        default=MAX_OPEN_IDEAS,
    )


def round_trip_fee_rate(fee_bps_per_side: Decimal = ASSIST_FEE_BPS_PER_SIDE) -> Decimal:
    """Two-sided fee rate: ``2 * bps / 10000``."""
    return Decimal("2") * fee_bps_per_side / Decimal("10000")


def round_trip_fee_usdt(
    *,
    notional: Decimal,
    fee_bps_per_side: Decimal = ASSIST_FEE_BPS_PER_SIDE,
) -> Decimal:
    """Round-trip fee in USDT for a given notional."""
    return notional * round_trip_fee_rate(fee_bps_per_side)


def real_stop_loss_usdt(
    *,
    qty: Decimal,
    entry: Decimal,
    stop: Decimal,
    fee_bps_per_side: Decimal = ASSIST_FEE_BPS_PER_SIDE,
) -> Decimal:
    """Cash loss at stop including round-trip fees: price risk + fee_rt × qty × entry."""
    return abs(entry - stop) * qty + round_trip_fee_usdt(
        notional=qty * entry,
        fee_bps_per_side=fee_bps_per_side,
    )


def sized_real_risk_usdt(
    sized: SizedSignal,
    *,
    fee_bps_per_side: Decimal = ASSIST_FEE_BPS_PER_SIDE,
) -> Decimal:
    """Portfolio-admission risk for a sized idea (price risk + fees)."""
    return real_stop_loss_usdt(
        qty=sized.qty,
        entry=sized.entry,
        stop=sized.stop,
        fee_bps_per_side=fee_bps_per_side,
    )


@dataclass(frozen=True)
class ExistingIdea:
    symbol: str
    side: str
    risk_usdt: Decimal


@dataclass(frozen=True)
class SignalCandidate:
    sized: SizedSignal
    confidence: float
    symbol_rank: int


@dataclass(frozen=True)
class SizedSignal:
    symbol: str
    side: str
    entry: Decimal
    stop: Decimal
    target: Decimal
    qty: Decimal
    notional: Decimal
    leverage: int
    loss_at_stop: Decimal
    risk_pct: Decimal
    r_distance: Decimal
    leverage_capped: bool
    uncapped_leverage: int
    analysis_id: str | None
    step_size: Decimal | None = None
    balance_usdt: Decimal | None = None
    budget_usdt: Decimal | None = None
    reduce_reasons: tuple[str, ...] = ()
    requote_anchor_id: str | None = None
    requote_anchor_sent_at_ms: int | None = None
    requote_first_loss: Decimal | None = None


def _with_reason(reasons: tuple[str, ...], reason: str) -> tuple[str, ...]:
    present = set(reasons)
    present.add(reason)
    return tuple(code for code in _REASON_ORDER if code in present)


def floor_to_step(qty: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("step size must be positive")
    steps = (qty / step).to_integral_value(rounding=ROUND_DOWN)
    return steps * step


def round_to_tick(price: Decimal, tick: Decimal) -> Decimal:
    if tick <= 0:
        return price
    steps = (price / tick).to_integral_value(rounding=ROUND_DOWN)
    return steps * tick


def round_level_to_tick(
    price: Decimal,
    tick: Decimal,
    *,
    side: str,
    kind: Literal["stop", "target"],
) -> Decimal:
    """Round stop/TP so the fill stays on the safe side of the intended level.

    Stop: long floors, short ceils. Target: long ceils, short floors.
    A price already on a tick multiple is left unchanged when ceiling.
    """
    if tick <= 0:
        return price
    floored_steps = (price / tick).to_integral_value(rounding=ROUND_DOWN)
    floored = floored_steps * tick
    side_l = side.lower()
    use_floor = (kind == "stop" and side_l == "long") or (kind == "target" and side_l == "short")
    if use_floor:
        return floored
    # Ceil: leave exact multiples; otherwise step up.
    if floored == price:
        return price
    return (floored_steps + Decimal("1")) * tick


def cap_requote_qty(
    sized: SizedSignal,
    *,
    first_qty: Decimal | None,
    first_loss: Decimal | None,
    balance: Decimal,
    anchor_id: str | None = None,
    anchor_sent_at_ms: int | None = None,
) -> tuple[SizedSignal | None, str | None]:
    """Cap a re-quote so loss stays at or under the first sent idea.

    When first_loss is positive, qty may grow as the stop distance shrinks and
    shrinks when the stop widens, keeping loss_at_stop <= first_loss. When
    first_loss is missing, fall back to the first sent qty. Never raises qty
    above the freshly sized trade. Entry, stop, and target stay put.

    Returns (None, reason) when the floored cap is zero (requote_cap_zero) or
    neither baseline is usable (requote_no_baseline).
    """
    step = sized.step_size if sized.step_size is not None and sized.step_size > 0 else Decimal("1")
    r = abs(sized.entry - sized.stop)
    loss_ok = first_loss is not None and first_loss.is_finite() and first_loss > 0
    qty_ok = first_qty is not None and first_qty.is_finite() and first_qty > 0
    if not loss_ok and not qty_ok:
        logger.warning("requote_no_baseline symbol=%s", sized.symbol)
        return None, "requote_no_baseline"
    cap: Decimal | None = None
    if loss_ok and r > 0:
        assert first_loss is not None
        cap = floor_to_step(first_loss / r, step)
    elif qty_ok:
        assert first_qty is not None
        cap = floor_to_step(first_qty, step)
    if cap is not None and cap <= 0:
        return None, "requote_cap_zero"
    if cap is None or sized.qty <= cap:
        return sized, None
    qty = cap
    notional = qty * sized.entry
    loss = qty * r
    if balance > 0:
        uncapped = int(math.ceil(float(notional / balance)))
    else:
        uncapped = sized.uncapped_leverage
    leverage_capped = uncapped > MAX_LEVERAGE
    leverage = MAX_LEVERAGE if leverage_capped else max(1, uncapped)
    reasons = _with_reason(sized.reduce_reasons, "requote_cap")
    stored_loss = first_loss if loss_ok else None
    return (
        replace(
            sized,
            qty=qty,
            notional=notional,
            loss_at_stop=loss,
            leverage=leverage,
            leverage_capped=leverage_capped,
            uncapped_leverage=uncapped,
            reduce_reasons=reasons,
            requote_anchor_id=anchor_id,
            requote_anchor_sent_at_ms=anchor_sent_at_ms,
            requote_first_loss=stored_loss,
        ),
        None,
    )


def passes_signal_floor(analysis: dict[str, Any]) -> bool:
    """Same effective gate as stored analyzer rows for the approval queue (0.55)."""
    action = str(analysis.get("action") or "").lower()
    if action not in {"long", "short"}:
        return False
    conf = float(analysis.get("confidence_score") or 0.0)
    if conf < CONFIDENCE_THRESHOLD:
        return False
    if analysis.get("invalidation_price") is None:
        return False
    return True


def size_signal(
    *,
    symbol: str,
    side: str,
    entry: Decimal,
    stop: Decimal,
    balance: Decimal,
    risk_pct: Decimal,
    step_size: Decimal,
    analysis_id: str | None = None,
    fee_bps_per_side: Decimal = ASSIST_FEE_BPS_PER_SIDE,
) -> SizedSignal | None:
    """Return sized levels, or None when stop is invalid / qty rounds to zero.

    Sizes against price risk plus round-trip fees so real stop-out cash loss
    stays at or under ``balance * risk_pct / 100``. ``loss_at_stop`` stays
    price risk only (``qty * r``) for requote caps.
    """
    side_l = side.lower()
    if side_l not in {"long", "short"}:
        return None
    if entry <= 0 or balance <= 0 or risk_pct <= 0:
        return None
    if side_l == "long" and stop >= entry:
        return None
    if side_l == "short" and stop <= entry:
        return None
    r = abs(entry - stop)
    if r == 0:
        return None
    risk_usdt = balance * (risk_pct / Decimal("100"))
    fee_rt = round_trip_fee_rate(fee_bps_per_side)
    denom = r + fee_rt * entry
    if denom <= 0:
        return None
    raw_qty = risk_usdt / denom
    qty = floor_to_step(raw_qty, step_size)
    if qty <= 0:
        return None
    reasons: tuple[str, ...] = ()
    if qty < raw_qty:
        reasons = _with_reason(reasons, "step")
    notional = qty * entry
    uncapped = int(math.ceil(float(notional / balance)))
    leverage_capped = uncapped > MAX_LEVERAGE
    if leverage_capped:
        pre_cap_qty = qty
        max_notional = balance * Decimal(MAX_LEVERAGE)
        qty = floor_to_step(max_notional / entry, step_size)
        if qty <= 0:
            return None
        if qty < pre_cap_qty:
            reasons = _with_reason(reasons, "leverage_cap")
        notional = qty * entry
        leverage = MAX_LEVERAGE
    else:
        leverage = max(1, uncapped)
    # After step / 5x cap, step down until real risk fits the budget.
    while (
        qty > 0
        and real_stop_loss_usdt(
            qty=qty,
            entry=entry,
            stop=stop,
            fee_bps_per_side=fee_bps_per_side,
        )
        > risk_usdt
    ):
        qty = floor_to_step(qty - step_size, step_size)
        if qty <= 0:
            return None
        reasons = _with_reason(reasons, "step")
        notional = qty * entry
    loss = qty * r
    if side_l == "long":
        target = entry + TARGET_R * r
    else:
        target = entry - TARGET_R * r
    return SizedSignal(
        symbol=symbol.upper(),
        side=side_l,
        entry=entry,
        stop=stop,
        target=target,
        qty=qty,
        notional=notional,
        leverage=leverage,
        loss_at_stop=loss,
        risk_pct=risk_pct,
        r_distance=r,
        leverage_capped=leverage_capped,
        uncapped_leverage=uncapped,
        analysis_id=analysis_id,
        step_size=step_size,
        balance_usdt=balance,
        budget_usdt=risk_usdt,
        reduce_reasons=reasons,
    )


def chase_exceeded(*, side: str, entry: Decimal, stop: Decimal, mark: Decimal) -> bool:
    """True when mark has moved more than 0.3R from entry toward the target."""
    r = abs(entry - stop)
    if r == 0:
        return True
    limit = CHASE_R * r
    side_l = side.lower()
    if side_l == "long":
        return mark > entry + limit
    if side_l == "short":
        return mark < entry - limit
    return True


def next_4h_close_ms(now_ms: int) -> int:
    """Next UTC 4h boundary (00/04/08/12/16/20). Kept for tests; assist uses next_assist_run_ms."""
    four_h = 4 * 3_600_000
    bucket = (int(now_ms) // four_h) * four_h
    nxt = bucket + four_h
    if nxt <= int(now_ms):
        nxt += four_h
    return nxt


def next_assist_run_ms(now_ms: int) -> int:
    """Next Asia/Bangkok assist slot at :25 on hours 0/4/8/12/16/20, strictly after now."""
    local = datetime.fromtimestamp(int(now_ms) / 1000.0, tz=BANGKOK)
    for day_offset in (0, 1):
        day = (local + timedelta(days=day_offset)).date()
        for hour in ASSIST_HOURS:
            candidate = datetime(
                day.year,
                day.month,
                day.day,
                hour,
                ASSIST_MINUTE,
                tzinfo=BANGKOK,
            )
            cand_ms = int(candidate.timestamp() * 1000)
            if cand_ms > int(now_ms):
                return cand_ms
    # Fallback: first slot two days out (should be unreachable).
    day = (local + timedelta(days=2)).date()
    candidate = datetime(day.year, day.month, day.day, ASSIST_HOURS[0], ASSIST_MINUTE, tzinfo=BANGKOK)
    return int(candidate.timestamp() * 1000)


def expected_analysis_bar_ms(now_ms: int) -> int:
    """Open time of the newest 4h bar whose analysis should exist by now_ms."""
    published = int(now_ms) - ANALYSIS_PUBLISH_LAG_MS
    return (published // FOUR_H_MS) * FOUR_H_MS - FOUR_H_MS


def analysis_is_fresh(analysis: dict[str, Any] | None, *, now_ms: int) -> bool:
    """True when the analysis is for the newest bar paper-run should have written.

    A fixed age limit failed here: analysis for bar T is written at T+5h and
    replaced at T+9h, so an 8.5h limit went stale every cycle before paper-run.
    """
    if analysis is None:
        return False
    raw = analysis.get("timestamp")
    if raw is None:
        return False
    ts = int(raw)
    if ts > int(now_ms):
        return False
    return ts >= expected_analysis_bar_ms(now_ms)


def below_min_notional(
    *,
    qty: Decimal,
    notional: Decimal,
    min_qty: Decimal,
    min_notional: Decimal,
) -> bool:
    """True when the sized trade is below exchange lot or notional floors."""
    if min_qty > 0 and qty < min_qty:
        return True
    if min_notional > 0 and notional < min_notional:
        return True
    return False


def position_risk_usdt(
    *,
    entry: Decimal,
    qty: Decimal,
    stop: Decimal | None,
    balance: Decimal,
    risk_pct: Decimal,
    fee_bps_per_side: Decimal = ASSIST_FEE_BPS_PER_SIDE,
) -> Decimal:
    """USDT at risk for an open idea (price risk + fees). Falls back to risk_pct of balance."""
    if stop is not None and entry > 0 and qty > 0:
        r = abs(entry - stop)
        if r > 0:
            return real_stop_loss_usdt(
                qty=qty,
                entry=entry,
                stop=stop,
                fee_bps_per_side=fee_bps_per_side,
            )
    if balance > 0 and risk_pct > 0:
        return balance * (risk_pct / Decimal("100"))
    return Decimal("0")


def portfolio_risk_cap_pct(risk_pct: Decimal) -> Decimal:
    """Portfolio risk-at-stop cap %: 2× risk_pct, ceiling 6%."""
    if risk_pct <= 0:
        return Decimal("0")
    return min(risk_pct * PORTFOLIO_RISK_MULTIPLIER, PORTFOLIO_RISK_CAP_CEILING_PCT)


def admit_signals(
    *,
    existing: list[ExistingIdea],
    candidates: list[SignalCandidate],
    balance: Decimal,
    max_ideas: int | None = None,
    max_risk_pct: Decimal,
) -> tuple[list[SignalCandidate], list[SignalCandidate]]:
    """Admit by confidence desc (symbol_rank asc tie-break) under max_risk_pct of balance.

    Candidate risk is price risk plus round-trip fees. Once one candidate fails a
    slot or risk budget, every lower-ranked candidate is rejected — a smaller
    later idea is not backfilled.

    Omitted ``max_ideas`` resolves through ``max_open_ideas()`` at call time.
    An explicit int is kept as given.
    """
    idea_cap = max_open_ideas() if max_ideas is None else max_ideas
    budget = balance * (max_risk_pct / Decimal("100")) if balance > 0 else Decimal("0")
    used = sum((e.risk_usdt for e in existing), Decimal("0"))
    slots = len(existing)
    ordered = sorted(candidates, key=lambda c: (-c.confidence, c.symbol_rank, c.sized.symbol))
    admitted: list[SignalCandidate] = []
    rejected: list[SignalCandidate] = []
    blocked = False
    for cand in ordered:
        if blocked:
            rejected.append(cand)
            continue
        next_used = used + sized_real_risk_usdt(cand.sized)
        if slots + 1 > idea_cap or next_used > budget:
            rejected.append(cand)
            blocked = True
            continue
        admitted.append(cand)
        used = next_used
        slots += 1
    return admitted, rejected


def shared_leverage_needed(
    *,
    total_notional: Decimal,
    available_balance: Decimal,
) -> int:
    """Leverage so batch margin fits availableBalance with a 5% buffer."""
    if available_balance <= 0:
        return MAX_LEVERAGE + 1
    denom = available_balance * Decimal("0.95")
    if denom <= 0:
        return MAX_LEVERAGE + 1
    if total_notional <= 0:
        return 1
    return max(1, int(math.ceil(float(total_notional / denom))))


def _shrink_for_max_leverage(
    sized: SizedSignal,
    *,
    available_balance: Decimal,
    uncapped: int,
    max_leverage: int = MAX_LEVERAGE,
) -> SizedSignal | None:
    """Cap notional so 5x margin + opening fee fit available × 0.95.

    Matches ``shared_leverage_needed``'s 5% buffer and reserves one-side
    ``ASSIST_FEE_BPS_PER_SIDE`` (6 bps) for the entry taker. Returns None when
    no margin is left, the capped size rounds to zero lots, or the shrunk
    notional still needs L > max_leverage vs the buffer.
    """
    if available_balance <= 0 or sized.entry <= 0:
        return None
    usable = available_balance * Decimal("0.95")
    open_fee_rate = ASSIST_FEE_BPS_PER_SIDE / Decimal("10000")
    denom = (Decimal("1") / Decimal(max_leverage)) + open_fee_rate
    if usable <= 0 or denom <= 0:
        return None
    max_notional = usable / denom
    if sized.notional <= max_notional:
        if (
            shared_leverage_needed(
                total_notional=sized.notional,
                available_balance=available_balance,
            )
            > max_leverage
        ):
            return None
        return replace(
            sized,
            leverage=max_leverage,
            leverage_capped=True,
            uncapped_leverage=max(sized.uncapped_leverage, uncapped),
        )
    qty = max_notional / sized.entry
    if sized.step_size is not None and sized.step_size > 0:
        # Binance rejects a quantity that is not a whole number of lots.
        qty = floor_to_step(qty, sized.step_size)
    if qty <= 0:
        return None
    notional = qty * sized.entry
    if (
        shared_leverage_needed(
            total_notional=notional,
            available_balance=available_balance,
        )
        > max_leverage
    ):
        return None
    loss = qty * sized.r_distance
    reasons = sized.reduce_reasons
    if qty < sized.qty:
        reasons = _with_reason(reasons, "margin_cap")
    return replace(
        sized,
        qty=qty,
        notional=notional,
        leverage=max_leverage,
        loss_at_stop=loss,
        leverage_capped=True,
        uncapped_leverage=max(sized.uncapped_leverage, uncapped),
        reduce_reasons=reasons,
    )


def assign_shared_leverage(
    admitted: list[SignalCandidate],
    *,
    available_balance: Decimal,
    max_leverage: int = MAX_LEVERAGE,
) -> tuple[list[SignalCandidate], list[SignalCandidate]]:
    """Assign one shared L after risk admission. Drop lowest-confidence on margin_cap.

    ``L = max(1, ceil(sum(notional) / (availableBalance * 0.95)))``.
    When ``L > max_leverage``, drop the lowest-confidence idea and recompute.
    A lone survivor that still needs more than ``max_leverage`` is shrunk with
    the ``leverage_capped`` rule (notional fits available×0.95 at max L plus
    a one-side opening-fee reserve).
    """
    survivors = list(admitted)
    dropped: list[SignalCandidate] = []
    while survivors:
        total = sum((c.sized.notional for c in survivors), Decimal("0"))
        leverage = shared_leverage_needed(
            total_notional=total,
            available_balance=available_balance,
        )
        if leverage <= max_leverage:
            return (
                [
                    SignalCandidate(
                        sized=replace(c.sized, leverage=leverage),
                        confidence=c.confidence,
                        symbol_rank=c.symbol_rank,
                    )
                    for c in survivors
                ],
                dropped,
            )
        if len(survivors) == 1:
            only = survivors[0]
            shrunk = _shrink_for_max_leverage(
                only.sized,
                available_balance=available_balance,
                uncapped=leverage,
                max_leverage=max_leverage,
            )
            if shrunk is None:
                dropped.append(only)
                return [], dropped
            return (
                [
                    SignalCandidate(
                        sized=shrunk,
                        confidence=only.confidence,
                        symbol_rank=only.symbol_rank,
                    )
                ],
                dropped,
            )
        # Drop lowest confidence; higher symbol_rank (worse) loses ties.
        victim = min(
            survivors,
            key=lambda c: (c.confidence, -c.symbol_rank, c.sized.symbol),
        )
        survivors = [c for c in survivors if c is not victim]
        dropped.append(victim)
    return [], dropped
