"""Pure trading-model evaluator. Display and shadow only; no admission effect.

The caller resolves catalog numbers and passes plain data. This module does
not read settings, the clock, or any store.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any

from jarvise_assist.sizing import (
    TARGET_R,
    below_min_notional,
    floor_to_step,
    round_level_to_tick,
    round_to_tick,
)
from jarvise_review.bundle import close_is_stale, in_mid_range, range_position_pct
from jarvise_review.evaluator_params import EvaluatorThresholds
from jarvise_review.structure_gate import H1_MS, H4_MS, reachable_r_from_limit, swings

REASON_STALE_4H = "stale_4h"
REASON_STALE_1H = "stale_1h"
REASON_FLAT = "flat"
REASON_STRUCTURE_COUNTER = "structure_counter"
REASON_STOP_INSIDE_SWING = "stop_inside_swing"
REASON_LIQ_BUFFER = "liq_buffer"
REASON_MAIN_SIZING_FAILED = "main_sizing_failed"
REASON_MAJORS_MUTEX = "majors_mutex"
REASON_ORDER_INFEASIBLE = "order_infeasible"
REASON_MISSING_INPUT = "missing_input"
REASON_REACHABLE_R = "reachable_r"
REASON_OPPOSING_ZONE = "opposing_zone"
REASON_MARK_CHASE = "mark_chase"
REASON_MID_RANGE = "mid_range"
REASON_NO_FEASIBLE_LIMIT_WINDOW = "no_feasible_limit_window"
REASON_NO_STRUCTURAL_ANCHOR = "no_structural_anchor_in_window"
REASON_MARGIN_CAP = "margin_cap_exceeded_at_max_lev"
REASON_BELOW_MIN_NOTIONAL = "below_min_notional"
REASON_COMBINED_OPEN_CAP = "combined_open_cap"

VERDICT_PASS_A = "PASS_A"
VERDICT_PASS_B = "PASS_B"
VERDICT_WAIT = "WAIT"
VERDICT_NO_TRADE = "NO_TRADE"

STRUCTURE_ALIGNED = "aligned"
STRUCTURE_MIXED = "mixed"
STRUCTURE_COUNTER = "counter"

ROOM_R = "room_r"
ROOM_OPEN_AIR = "open_air"
ROOM_UNAVAILABLE = "unavailable"

_MAIN_AVAILABLE_FACTOR = Decimal("0.95")
_COMBINED_OPEN_CAP = 2
_GTD_TTL_MIN = 11
_GTD_TTL_MAX = 60
_STOP_EPS = 1e-12
_OPTION_B_FIELDS = frozenset(
    {"entry", "sl", "tp1", "tp2", "size", "leverage", "margin", "margin_mode", "tif"}
)
_PAYOFF_FULL_R = 2.5


def quick_refusal_reason(code: str) -> str:
    return f"quick_refusal:{code}"


@dataclass(frozen=True)
class EvaluatorInputs:
    mode: str | None = None
    bundle: Mapping[str, Any] | None = None
    analyzer_regime: str | None = None
    mark_price: Decimal | float | int | None = None
    best_bid: Decimal | float | int | None = None
    best_ask: Decimal | float | int | None = None
    tick: Decimal | float | int | None = None
    step: Decimal | float | int | None = None
    min_qty: Decimal | float | int | None = None
    min_notional: Decimal | float | int | None = None
    sizing: Mapping[str, Any] | None = None
    available_balance: Decimal | float | int | None = None
    max_leverage: Decimal | float | int | None = None
    maintenance_rate: Decimal | float | int | None = None
    liq_fee_rate: Decimal | float | int | None = None
    quick_refusal_codes: Sequence[str] | None = None
    """Block-severity codes only; the caller filters out warn codes."""
    open_counts: Mapping[str, Any] | None = None
    now_ms: int | None = None
    symbol_4h: Sequence[Sequence[float]] | None = None
    atr_1h: float | None = None
    atr_4h: float | None = None
    last_4h_close_ms: int | None = None
    last_1h_close_ms: int | None = None
    thresholds: EvaluatorThresholds | None = None
    gtd_ttl_min: int | None = None
    next_4h_close_ms: int | None = None
    stop_distance: Decimal | float | int | None = None
    fallback_target: Decimal | float | int | None = None


@dataclass(frozen=True)
class EvaluatorResult:
    mode: str | None
    verdict: str
    reasons: tuple[str, ...]
    score: Mapping[str, float]
    structure_state: str | None
    analyzer_regime: str
    room_state: str
    suggested_limit: Mapping[str, Any] | None
    display_reasons: tuple[str, ...] = ()
    missing_inputs: tuple[str, ...] = ()


def evaluate(inputs: EvaluatorInputs) -> EvaluatorResult:
    """Score one mode-scoped card. Missing required input fails closed."""
    regime = inputs.analyzer_regime if inputs.analyzer_regime else "unavailable"
    mode = inputs.mode if inputs.mode in {"main", "quick"} else None
    if mode is None:
        return _closed(mode, regime, (REASON_MISSING_INPUT,), missing_inputs=("mode",))
    missing = _missing_required(inputs, mode)
    if missing:
        return _closed(mode, regime, (REASON_MISSING_INPUT,), missing_inputs=missing)

    assert inputs.bundle is not None
    assert inputs.thresholds is not None
    assert inputs.symbol_4h is not None
    assert inputs.sizing is not None
    assert inputs.now_ms is not None
    thresholds = inputs.thresholds
    bundle = inputs.bundle
    raw_computed = bundle.get("computed")
    raw_checks = bundle.get("checks")
    computed: Mapping[str, Any] = raw_computed if isinstance(raw_computed, Mapping) else {}
    checks: Mapping[str, Any] = raw_checks if isinstance(raw_checks, Mapping) else {}
    side = str(bundle.get("side") or "")
    if side not in {"long", "short"}:
        return _closed(mode, regime, (REASON_MISSING_INPUT,), missing_inputs=("bundle",))

    entry = _dec(bundle.get("entry"))
    stop = _dec(bundle.get("stop"))
    target = _dec(bundle.get("target", bundle.get("tp")))
    mark = _dec(inputs.mark_price)
    stop_distance = _dec(inputs.stop_distance)
    if entry is None or stop is None or target is None or mark is None or stop_distance is None:
        names = tuple(
            name
            for name, value in (
                ("bundle", entry),
                ("bundle", stop),
                ("bundle", target),
                ("mark_price", mark),
                ("stop_distance", stop_distance),
            )
            if value is None
        )
        return _closed(
            mode,
            regime,
            (REASON_MISSING_INPUT,),
            missing_inputs=tuple(sorted(set(names))),
        )
    if stop_distance <= 0:
        return _closed(mode, regime, (REASON_MISSING_INPUT,), missing_inputs=("stop_distance",))

    structure = _structure_state(side, inputs.symbol_4h, thresholds.swing_fractal_k)
    room_state, room_r = _room(side, float(entry), float(stop), inputs, thresholds)
    score = _score(
        side=side,
        structure=structure,
        bundle=bundle,
        computed=computed,
        checks=checks,
        inputs=inputs,
        thresholds=thresholds,
        room_state=room_state,
        room_r=room_r,
        mark=mark,
        entry=entry,
        stop_distance=stop_distance,
    )
    display = _display_reasons(inputs.open_counts)

    hard = _tier1(
        mode=mode,
        side=side,
        entry=entry,
        stop=stop,
        inputs=inputs,
        thresholds=thresholds,
        computed=computed,
        checks=checks,
        structure=structure,
    )
    if hard:
        return EvaluatorResult(
            mode=mode,
            verdict=VERDICT_NO_TRADE,
            reasons=tuple(hard[:3]),
            score=score,
            structure_state=structure,
            analyzer_regime=regime,
            room_state=room_state,
            suggested_limit=None,
            display_reasons=display,
        )

    location = _location(
        side=side,
        entry=entry,
        stop=stop,
        mark=mark,
        stop_distance=stop_distance,
        inputs=inputs,
        thresholds=thresholds,
        computed=computed,
        mode=mode,
    )
    if location:
        suggested, limit_reason = _suggested_limit(
            mode=mode,
            side=side,
            mark=mark,
            stop_distance=stop_distance,
            inputs=inputs,
            thresholds=thresholds,
            computed=computed,
            target=target,
        )
        if suggested is not None:
            return EvaluatorResult(
                mode=mode,
                verdict=VERDICT_WAIT,
                reasons=tuple(location[:3]),
                score=score,
                structure_state=structure,
                analyzer_regime=regime,
                room_state=room_state,
                suggested_limit=suggested,
                display_reasons=display,
            )
        reasons = list(location)
        if limit_reason is not None:
            reasons.append(limit_reason)
        return EvaluatorResult(
            mode=mode,
            verdict=VERDICT_NO_TRADE,
            reasons=tuple(reasons[:3]),
            score=score,
            structure_state=structure,
            analyzer_regime=regime,
            room_state=room_state,
            suggested_limit=None,
            display_reasons=display,
        )

    adx = _float(computed.get("adx_4h"))
    delta3 = _float(computed.get("adx_delta3"))
    grade = VERDICT_PASS_B
    if (
        structure == STRUCTURE_ALIGNED
        and adx is not None
        and adx >= thresholds.adx_min
        and delta3 is not None
        and delta3 >= 0
    ):
        grade = VERDICT_PASS_A
    return EvaluatorResult(
        mode=mode,
        verdict=grade,
        reasons=(),
        score=score,
        structure_state=structure,
        analyzer_regime=regime,
        room_state=room_state,
        suggested_limit=None,
        display_reasons=display,
    )


def _closed(
    mode: str | None,
    regime: str,
    reasons: tuple[str, ...],
    *,
    missing_inputs: tuple[str, ...] = (),
) -> EvaluatorResult:
    return EvaluatorResult(
        mode=mode,
        verdict=VERDICT_NO_TRADE,
        reasons=reasons,
        score={"trend": 0.0, "structure": 0.0, "location": 0.0, "payoff": 0.0, "total": 0.0},
        structure_state=None,
        analyzer_regime=regime,
        room_state=ROOM_UNAVAILABLE,
        suggested_limit=None,
        missing_inputs=missing_inputs,
    )


def _nonfinite_number(value: object) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        return not value.is_finite()
    if isinstance(value, int):
        return False
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, str) and value != "":
        try:
            number = Decimal(value)
        except InvalidOperation:
            return False
        return not number.is_finite()
    return False


_POSITIVE_FIELDS = (
    "mark_price",
    "best_bid",
    "best_ask",
    "tick",
    "step",
    "atr_1h",
    "atr_4h",
    "stop_distance",
    "fallback_target",
)


def _nonpositive_number(value: object) -> bool:
    number = _dec(value)
    return number is not None and number <= 0


def _kline_rows_ok(rows: object) -> bool:
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        return False
    for row in rows:
        if isinstance(row, (str, bytes)) or not isinstance(row, Sequence) or len(row) < 5:
            return False
        prices: list[float] = []
        for index in (1, 2, 3, 4):
            raw = row[index]
            if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal)):
                return False
            number = float(raw)
            if not math.isfinite(number) or number <= 0:
                return False
            prices.append(number)
        if prices[1] < prices[2]:
            return False
    return True


def _missing_required(inputs: EvaluatorInputs, mode: str) -> tuple[str, ...]:
    required: list[tuple[str, object]] = [
        ("bundle", inputs.bundle),
        ("mark_price", inputs.mark_price),
        ("best_bid", inputs.best_bid),
        ("best_ask", inputs.best_ask),
        ("tick", inputs.tick),
        ("step", inputs.step),
        ("min_qty", inputs.min_qty),
        ("min_notional", inputs.min_notional),
        ("sizing", inputs.sizing),
        ("maintenance_rate", inputs.maintenance_rate),
        ("liq_fee_rate", inputs.liq_fee_rate),
        ("quick_refusal_codes", inputs.quick_refusal_codes),
        ("open_counts", inputs.open_counts),
        ("now_ms", inputs.now_ms),
        ("symbol_4h", inputs.symbol_4h),
        ("atr_1h", inputs.atr_1h),
        ("atr_4h", inputs.atr_4h),
        ("last_4h_close_ms", inputs.last_4h_close_ms),
        ("last_1h_close_ms", inputs.last_1h_close_ms),
        ("thresholds", inputs.thresholds),
        ("gtd_ttl_min", inputs.gtd_ttl_min),
        ("next_4h_close_ms", inputs.next_4h_close_ms),
        ("stop_distance", inputs.stop_distance),
        ("fallback_target", inputs.fallback_target),
    ]
    numeric: list[tuple[str, object]] = [
        ("mark_price", inputs.mark_price),
        ("best_bid", inputs.best_bid),
        ("best_ask", inputs.best_ask),
        ("tick", inputs.tick),
        ("step", inputs.step),
        ("min_qty", inputs.min_qty),
        ("min_notional", inputs.min_notional),
        ("maintenance_rate", inputs.maintenance_rate),
        ("liq_fee_rate", inputs.liq_fee_rate),
        ("atr_1h", inputs.atr_1h),
        ("atr_4h", inputs.atr_4h),
        ("stop_distance", inputs.stop_distance),
        ("fallback_target", inputs.fallback_target),
    ]
    if mode == "main":
        required.extend(
            (("available_balance", inputs.available_balance), ("max_leverage", inputs.max_leverage))
        )
        numeric.extend(
            (("available_balance", inputs.available_balance), ("max_leverage", inputs.max_leverage))
        )
    missing: set[str] = {name for name, value in required if value is None}
    missing.update(name for name, value in numeric if value is not None and _nonfinite_number(value))
    for name in _POSITIVE_FIELDS:
        value = getattr(inputs, name)
        if value is not None and _nonpositive_number(value):
            missing.add(name)
    if inputs.symbol_4h is not None and not _kline_rows_ok(inputs.symbol_4h):
        missing.add("symbol_4h")
    if inputs.bundle is not None and (
        not isinstance(inputs.bundle, Mapping) or not inputs.bundle.get("computed")
    ):
        missing.add("bundle")
    if inputs.gtd_ttl_min is not None and not (_GTD_TTL_MIN <= int(inputs.gtd_ttl_min) <= _GTD_TTL_MAX):
        missing.add("gtd_ttl_min")
    return tuple(sorted(missing))


def _dec(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, str) and value != "":
        try:
            number = Decimal(value)
        except InvalidOperation:
            return None
        return number if number.is_finite() else None
    return None


def _float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _ceil_to_tick(price: Decimal, tick: Decimal) -> Decimal:
    """Ceil to tick. An on-tick price stays unchanged, matching stop/target ceil."""
    if tick <= 0:
        return price
    floored_steps = (price / tick).to_integral_value(rounding=ROUND_DOWN)
    floored = floored_steps * tick
    if floored == price:
        return price
    return (floored_steps + Decimal("1")) * tick


def _structure_state(side: str, rows: Sequence[Sequence[float]], swing_k: int) -> str:
    highs, lows = swings(rows, swing_k)
    if len(highs) < 2 or len(lows) < 2:
        return STRUCTURE_MIXED
    higher_high = highs[-1][1] > highs[-2][1]
    higher_low = lows[-1][1] > lows[-2][1]
    lower_high = (not higher_high) and highs[-1][1] < highs[-2][1]
    lower_low = (not higher_low) and lows[-1][1] < lows[-2][1]
    if side == "short":
        if lower_high and lower_low:
            return STRUCTURE_ALIGNED
        if higher_high and higher_low:
            return STRUCTURE_COUNTER
        return STRUCTURE_MIXED
    if higher_high and higher_low:
        return STRUCTURE_ALIGNED
    if lower_high and lower_low:
        return STRUCTURE_COUNTER
    return STRUCTURE_MIXED


def _swing_extreme(side: str, rows: Sequence[Sequence[float]], swing_k: int) -> float | None:
    highs, lows = swings(rows, swing_k)
    if side == "short":
        if not highs:
            return None
        return max([highs[-1][1]] + [row[2] for row in rows[-swing_k:]])
    if not lows:
        return None
    return min([lows[-1][1]] + [row[3] for row in rows[-swing_k:]])


def _opposing_edge(
    side: str,
    price: float,
    rows: Sequence[Sequence[float]],
    swing_k: int,
    lookback: int,
) -> float | None:
    highs, lows = swings(rows, swing_k)
    last_i = len(rows) - 1
    start = last_i - lookback
    if side == "short":
        candidates = [level for i, level in lows if i >= start and level < price]
        return max(candidates) if candidates else None
    candidates = [level for i, level in highs if i >= start and level > price]
    return min(candidates) if candidates else None


def _stop_beyond_ok(
    side: str,
    stop: float,
    rows: Sequence[Sequence[float]],
    thresholds: EvaluatorThresholds,
    atr_1h: float,
) -> bool:
    extreme = _swing_extreme(side, rows, thresholds.swing_fractal_k)
    if extreme is None:
        return False
    beyond = (stop - extreme) if side == "short" else (extreme - stop)
    return beyond >= thresholds.stop_buffer_atr * atr_1h - _STOP_EPS


def _r_min(mode: str, thresholds: EvaluatorThresholds) -> float:
    return thresholds.min_r_quick if mode == "quick" else thresholds.min_r_main


def _tier1(
    *,
    mode: str,
    side: str,
    entry: Decimal,
    stop: Decimal,
    inputs: EvaluatorInputs,
    thresholds: EvaluatorThresholds,
    computed: Mapping[str, Any],
    checks: Mapping[str, Any],
    structure: str,
) -> list[str]:
    reasons: list[str] = []
    assert inputs.now_ms is not None
    assert inputs.last_4h_close_ms is not None
    assert inputs.last_1h_close_ms is not None
    if close_is_stale(inputs.now_ms, inputs.last_4h_close_ms, H4_MS, thresholds.max_stale_bars):
        reasons.append(REASON_STALE_4H)
    if close_is_stale(inputs.now_ms, inputs.last_1h_close_ms, H1_MS, thresholds.max_stale_bars):
        reasons.append(REASON_STALE_1H)
    adx = _float(computed.get("adx_4h"))
    if adx is None or adx <= float(thresholds.adx_range):
        reasons.append(REASON_FLAT)
    if structure == STRUCTURE_COUNTER:
        reasons.append(REASON_STRUCTURE_COUNTER)
    atr_1h = float(inputs.atr_1h or 0.0)
    if not _stop_beyond_ok(side, float(stop), inputs.symbol_4h or (), thresholds, atr_1h):
        reasons.append(REASON_STOP_INSIDE_SWING)
    if not _liq_ok(side, entry, stop, inputs, thresholds):
        reasons.append(REASON_LIQ_BUFFER)
    reasons.extend(_mode_caps(mode, inputs, checks))
    if not _order_ok(entry, inputs):
        reasons.append(REASON_ORDER_INFEASIBLE)
    return reasons


def _mode_caps(mode: str, inputs: EvaluatorInputs, checks: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    sizing = inputs.sizing or {}
    qty = _dec(sizing.get("qty"))
    leverage = sizing.get("leverage")
    if mode == "main":
        if qty is None or qty <= 0 or leverage is None:
            reasons.append(REASON_MAIN_SIZING_FAILED)
        mutex = checks.get("majors_mutex")
        if isinstance(mutex, Mapping) and mutex.get("pass") is False:
            reasons.append(REASON_MAJORS_MUTEX)
        return reasons
    for code in inputs.quick_refusal_codes or ():
        if isinstance(code, str) and code:
            reasons.append(quick_refusal_reason(code))
    return reasons


def _order_ok(entry: Decimal, inputs: EvaluatorInputs) -> bool:
    sizing = inputs.sizing or {}
    qty = _dec(sizing.get("qty"))
    step = _dec(inputs.step)
    min_qty = _dec(inputs.min_qty)
    min_notional = _dec(inputs.min_notional)
    if qty is None or step is None or min_qty is None or min_notional is None or entry <= 0:
        return False
    floored = floor_to_step(qty, step)
    return not below_min_notional(
        qty=floored, notional=floored * entry, min_qty=min_qty, min_notional=min_notional
    )


def _liq_ok(
    side: str,
    entry: Decimal,
    stop: Decimal,
    inputs: EvaluatorInputs,
    thresholds: EvaluatorThresholds,
) -> bool:
    sizing = inputs.sizing or {}
    leverage = _dec(sizing.get("leverage"))
    maintenance = _dec(inputs.maintenance_rate)
    fee = _dec(inputs.liq_fee_rate)
    atr_1h = _dec(inputs.atr_1h)
    tick = _dec(inputs.tick)
    if leverage is None or leverage <= 0 or maintenance is None or fee is None:
        return False
    if atr_1h is None or atr_1h <= 0 or entry <= 0:
        return False
    distance = entry / leverage - entry * maintenance - entry * fee
    if distance <= 0:
        return False
    liquidation = entry - distance if side == "long" else entry + distance
    gap = (stop - liquidation) if side == "long" else (liquidation - stop)
    if gap <= 0:
        return False
    buffer = max(
        liquidation * Decimal(str(thresholds.stop_liq_buffer_pct)) / Decimal(100),
        Decimal(str(thresholds.stop_liq_buffer_atr_mult)) * atr_1h,
    )
    if tick is not None and tick > 0:
        if gap <= Decimal(thresholds.stop_liq_min_ticks) * tick:
            return False
    elif buffer == 0:
        return False
    return gap >= buffer


def _location(
    *,
    side: str,
    entry: Decimal,
    stop: Decimal,
    mark: Decimal,
    stop_distance: Decimal,
    inputs: EvaluatorInputs,
    thresholds: EvaluatorThresholds,
    computed: Mapping[str, Any],
    mode: str,
) -> list[str]:
    reasons: list[str] = []
    reach = _reachable(side, float(entry), float(stop), inputs, thresholds, inputs.fallback_target)
    if reach is None or reach < _r_min(mode, thresholds):
        reasons.append(REASON_REACHABLE_R)
    atr_1h = float(inputs.atr_1h or 0.0)
    edge = _opposing_edge(
        side,
        float(entry),
        inputs.symbol_4h or (),
        thresholds.swing_fractal_k,
        thresholds.zone_lookback_4h,
    )
    if edge is not None and abs(float(entry) - edge) < thresholds.opposing_zone_atr * atr_1h:
        reasons.append(REASON_OPPOSING_ZONE)
    risk = float(stop_distance)
    chase = ((float(mark) - float(entry)) if side == "long" else (float(entry) - float(mark))) / risk
    if chase > thresholds.max_chase_r:
        reasons.append(REASON_MARK_CHASE)
    low = _float(computed.get("range_low"))
    high = _float(computed.get("range_high"))
    position = None
    if low is not None and high is not None:
        position = range_position_pct(float(entry), low, high, thresholds.range_pos_decimals)
    if position is None or in_mid_range(
        position, thresholds.mid_range_pct_low, thresholds.mid_range_pct_high
    ):
        reasons.append(REASON_MID_RANGE)
    return reasons


def _reachable(
    side: str,
    entry: float,
    stop: float,
    inputs: EvaluatorInputs,
    thresholds: EvaluatorThresholds,
    fallback: object,
) -> float | None:
    parsed = _dec(fallback)
    fallback_f = None if parsed is None else float(parsed)
    return reachable_r_from_limit(
        side=side,
        limit=entry,
        stop=stop,
        symbol_4h=inputs.symbol_4h or (),
        swing_k=thresholds.swing_fractal_k,
        zone_lookback_4h=thresholds.zone_lookback_4h,
        atr_1h=None if inputs.atr_1h is None else float(inputs.atr_1h),
        tp_before_edge_atr=thresholds.tp_before_edge_atr,
        fallback_target=fallback_f,
    )


def _suggested_limit(
    *,
    mode: str,
    side: str,
    mark: Decimal,
    stop_distance: Decimal,
    inputs: EvaluatorInputs,
    thresholds: EvaluatorThresholds,
    computed: Mapping[str, Any],
    target: Decimal,
) -> tuple[dict[str, Any] | None, str | None]:
    rows = inputs.symbol_4h or ()
    risk = float(stop_distance)
    r_min = _r_min(mode, thresholds)
    highs, lows = swings(rows, thresholds.swing_fractal_k)
    last_i = len(rows) - 1
    start = last_i - thresholds.zone_lookback_4h
    mark_f = float(mark)
    atr_1h = float(inputs.atr_1h or 0.0)
    buffer = thresholds.tp_before_edge_atr * atr_1h
    if side == "long":
        anchors = [(i, price) for i, price in lows if i >= start and price <= mark_f]
    else:
        anchors = [(i, price) for i, price in highs if i >= start and price >= mark_f]
    in_window: list[tuple[int, float]] = []
    for index, price in anchors:
        edge_p = _opposing_edge(side, price, rows, thresholds.swing_fractal_k, thresholds.zone_lookback_4h)
        if edge_p is None:
            in_window.append((index, price))
            continue
        if side == "long" and price <= (edge_p - buffer) - r_min * risk:
            in_window.append((index, price))
        elif side == "short" and price >= (edge_p + buffer) + r_min * risk:
            in_window.append((index, price))
    if not anchors:
        return None, REASON_NO_STRUCTURAL_ANCHOR
    if not in_window:
        return None, REASON_NO_STRUCTURAL_ANCHOR

    cap = (
        thresholds.max_pullback_atr4h_main * float(inputs.atr_4h or 0.0)
        if mode == "main"
        else thresholds.max_pullback_atr1h_quick * float(inputs.atr_1h or 0.0)
    )
    pulled = [(i, price) for i, price in in_window if abs(mark_f - price) <= cap]
    if not pulled:
        return None, REASON_NO_STRUCTURAL_ANCHOR

    passing: list[tuple[Decimal, float, int, dict[str, Any]]] = []
    saw_margin = False
    saw_lot = False
    saw_other = False
    tick = _dec(inputs.tick) or Decimal(0)
    for index, anchor in pulled:
        candidate = _recheck_candidate(
            mode=mode,
            side=side,
            anchor=anchor,
            stop_distance=stop_distance,
            inputs=inputs,
            thresholds=thresholds,
            computed=computed,
            tick=tick,
        )
        if candidate is None:
            saw_other = True
            continue
        status, payload = candidate
        if status == "pass" and payload is not None:
            entry = Decimal(str(payload["entry"]))
            passing.append((abs(entry - mark), abs(mark_f - anchor), index, payload))
        elif status == "margin":
            saw_margin = True
        elif status == "lot":
            saw_lot = True
        else:
            saw_other = True
    if passing:
        passing.sort(key=lambda row: (row[0], row[1], row[2]))
        chosen = dict(passing[0][3])
        for banned in _OPTION_B_FIELDS:
            if banned != "entry":
                chosen.pop(banned, None)
        return chosen, None
    if saw_margin and not saw_other and not saw_lot:
        return None, REASON_MARGIN_CAP
    if saw_lot and not saw_other and not saw_margin:
        return None, REASON_BELOW_MIN_NOTIONAL
    if saw_margin and not saw_other:
        return None, REASON_MARGIN_CAP
    return None, REASON_NO_FEASIBLE_LIMIT_WINDOW


def _recheck_candidate(
    *,
    mode: str,
    side: str,
    anchor: float,
    stop_distance: Decimal,
    inputs: EvaluatorInputs,
    thresholds: EvaluatorThresholds,
    computed: Mapping[str, Any],
    tick: Decimal,
) -> tuple[str, dict[str, Any] | None] | None:
    raw = Decimal(str(anchor))
    entry = round_to_tick(raw, tick) if side == "long" else _ceil_to_tick(raw, tick)
    tp_r = TARGET_R if mode == "main" else _quick_tp_r(inputs)
    if side == "long":
        stop_raw = entry - stop_distance
        target_raw = entry + tp_r * stop_distance
    else:
        stop_raw = entry + stop_distance
        target_raw = entry - tp_r * stop_distance
    stop = round_level_to_tick(stop_raw, tick, side=side, kind="stop")
    target = round_level_to_tick(target_raw, tick, side=side, kind="target")
    reach = reachable_r_from_limit(
        side=side,
        limit=float(entry),
        stop=float(stop),
        symbol_4h=inputs.symbol_4h or (),
        swing_k=thresholds.swing_fractal_k,
        zone_lookback_4h=thresholds.zone_lookback_4h,
        atr_1h=None if inputs.atr_1h is None else float(inputs.atr_1h),
        tp_before_edge_atr=thresholds.tp_before_edge_atr,
        fallback_target=float(target),
    )
    if reach is None or reach < _r_min(mode, thresholds):
        return "other", None
    atr_1h = float(inputs.atr_1h or 0.0)
    edge = _opposing_edge(
        side, float(entry), inputs.symbol_4h or (), thresholds.swing_fractal_k, thresholds.zone_lookback_4h
    )
    if edge is not None and abs(float(entry) - edge) < thresholds.opposing_zone_atr * atr_1h:
        return "other", None
    low = _float(computed.get("range_low"))
    high = _float(computed.get("range_high"))
    position = (
        None
        if low is None or high is None
        else range_position_pct(float(entry), low, high, thresholds.range_pos_decimals)
    )
    if position is None or in_mid_range(
        position, thresholds.mid_range_pct_low, thresholds.mid_range_pct_high
    ):
        return "other", None
    if not _stop_beyond_ok(side, float(stop), inputs.symbol_4h or (), thresholds, atr_1h):
        return "other", None
    if not _liq_ok(side, entry, stop, inputs, thresholds):
        return "other", None
    bid = _dec(inputs.best_bid)
    ask = _dec(inputs.best_ask)
    if bid is None or ask is None:
        return "other", None
    crossing = entry >= ask if side == "long" else entry <= bid
    if crossing:
        return "other", None
    sizing = inputs.sizing or {}
    qty = _dec(sizing.get("qty"))
    step = _dec(inputs.step)
    min_qty = _dec(inputs.min_qty)
    min_notional = _dec(inputs.min_notional)
    if qty is None or step is None or min_qty is None or min_notional is None:
        return "lot", None
    floored = floor_to_step(qty, step)
    if below_min_notional(qty=floored, notional=floored * entry, min_qty=min_qty, min_notional=min_notional):
        return "lot", None
    if mode == "quick":
        if inputs.quick_refusal_codes:
            return "other", None
    else:
        available = _dec(inputs.available_balance)
        max_lev = _dec(inputs.max_leverage)
        if available is None or max_lev is None:
            return "margin", None
        notional = floored * entry
        if notional > available * _MAIN_AVAILABLE_FACTOR * max_lev:
            return "margin", None
    assert inputs.now_ms is not None
    assert inputs.gtd_ttl_min is not None
    assert inputs.next_4h_close_ms is not None
    expiry = min(int(inputs.now_ms) + int(inputs.gtd_ttl_min) * 60_000, int(inputs.next_4h_close_ms))
    payload = {
        "entry": entry,
        "stop": stop,
        "target": target,
        "qty": floored,
        "expiry_ms": expiry,
        "limit_invalidation_price": stop,
    }
    return "pass", payload


def _quick_tp_r(inputs: EvaluatorInputs) -> Decimal:
    bundle = inputs.bundle or {}
    entry = _dec(bundle.get("entry"))
    target = _dec(inputs.fallback_target)
    risk = _dec(inputs.stop_distance)
    if entry is None or target is None or risk is None or risk <= 0:
        return TARGET_R
    return abs(target - entry) / risk


def _room(
    side: str,
    entry: float,
    stop: float,
    inputs: EvaluatorInputs,
    thresholds: EvaluatorThresholds,
) -> tuple[str, float | None]:
    rows = inputs.symbol_4h or ()
    atr_1h = inputs.atr_1h
    if atr_1h is None or len(rows) < thresholds.min_bars_4h:
        return ROOM_UNAVAILABLE, None
    risk = (stop - entry) if side == "short" else (entry - stop)
    if risk <= 0:
        return ROOM_UNAVAILABLE, None
    edge = _opposing_edge(side, entry, rows, thresholds.swing_fractal_k, thresholds.zone_lookback_4h)
    if edge is None:
        return ROOM_OPEN_AIR, None
    buffer = thresholds.tp_before_edge_atr * float(atr_1h)
    reward = (entry - (edge + buffer)) if side == "short" else ((edge - buffer) - entry)
    return ROOM_R, reward / risk


def _score(
    *,
    side: str,
    structure: str,
    bundle: Mapping[str, Any],
    computed: Mapping[str, Any],
    checks: Mapping[str, Any],
    inputs: EvaluatorInputs,
    thresholds: EvaluatorThresholds,
    room_state: str,
    room_r: float | None,
    mark: Decimal,
    entry: Decimal,
    stop_distance: Decimal,
) -> dict[str, float]:
    adx = _float(computed.get("adx_4h"))
    delta3 = _float(computed.get("adx_delta3"))
    di_gap = _float(computed.get("di_gap"))
    plus_di = _float(computed.get("plus_di"))
    minus_di = _float(computed.get("minus_di"))
    adx_points = 0.0
    if adx is not None and adx > float(thresholds.adx_range):
        if adx >= thresholds.adx_min:
            adx_points = 10.0
        else:
            span = thresholds.adx_min - float(thresholds.adx_range)
            adx_points = 0.0 if span <= 0 else 10.0 * (adx - float(thresholds.adx_range)) / span
    rising_points = 0.0
    if delta3 is not None and delta3 >= thresholds.adx_rising_min_delta:
        rising_points = 8.0
    di_points = 0.0
    if plus_di is not None and minus_di is not None and di_gap is not None:
        dominant_ok = (minus_di > plus_di) if side == "short" else (plus_di > minus_di)
        if dominant_ok and di_gap >= thresholds.di_gap_min:
            di_points = 7.0
    btc_points = 10.0
    btc = checks.get("btc_check")
    if isinstance(btc, Mapping) and btc.get("pass") is False:
        btc_points = 0.0
    trend = adx_points + rising_points + di_points + btc_points

    if structure == STRUCTURE_ALIGNED:
        struct_points = 25.0
    elif structure == STRUCTURE_MIXED:
        struct_points = 12.0
    else:
        struct_points = 0.0
    stop = _dec(bundle.get("stop"))
    if stop is not None and _stop_beyond_ok(
        side, float(stop), inputs.symbol_4h or (), thresholds, float(inputs.atr_1h or 0.0)
    ):
        struct_points += 10.0
    structure_score = struct_points

    loc = 0.0
    risk = float(stop_distance)
    chase = ((float(mark) - float(entry)) if side == "long" else (float(entry) - float(mark))) / risk
    if chase <= thresholds.max_chase_r:
        loc += 3.75
    atr_1h = float(inputs.atr_1h or 0.0)
    edge = _opposing_edge(
        side, float(entry), inputs.symbol_4h or (), thresholds.swing_fractal_k, thresholds.zone_lookback_4h
    )
    if edge is None or abs(float(entry) - edge) >= thresholds.opposing_zone_atr * atr_1h:
        loc += 3.75
    local = checks.get("not_local_range")
    if isinstance(local, Mapping) and local.get("pass") is True:
        loc += 3.75
    low = _float(computed.get("range_low"))
    high = _float(computed.get("range_high"))
    position = (
        None
        if low is None or high is None
        else range_position_pct(float(entry), low, high, thresholds.range_pos_decimals)
    )
    if position is not None and not in_mid_range(
        position, thresholds.mid_range_pct_low, thresholds.mid_range_pct_high
    ):
        loc += 3.75

    if room_state == ROOM_OPEN_AIR:
        payoff = 15.0
    elif room_state == ROOM_R and room_r is not None:
        payoff = max(0.0, min(15.0, 15.0 * room_r / _PAYOFF_FULL_R))
    else:
        payoff = 0.0
    total = trend + structure_score + loc + payoff
    return {
        "trend": trend,
        "structure": structure_score,
        "location": loc,
        "payoff": payoff,
        "total": total,
    }


def _display_reasons(open_counts: Mapping[str, Any] | None) -> tuple[str, ...]:
    if not isinstance(open_counts, Mapping):
        return ()
    combined = open_counts.get("combined")
    if combined is None:
        main = open_counts.get("main", 0)
        quick = open_counts.get("quick", 0)
        if isinstance(main, bool) or isinstance(quick, bool):
            return ()
        if not isinstance(main, (int, float)) or not isinstance(quick, (int, float)):
            return ()
        combined = int(main) + int(quick)
    if isinstance(combined, bool) or not isinstance(combined, (int, float)):
        return ()
    if int(combined) >= _COMBINED_OPEN_CAP:
        return (REASON_COMBINED_OPEN_CAP,)
    return ()
