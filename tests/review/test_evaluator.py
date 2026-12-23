"""Synthetic cases for the pure trading-model evaluator."""

from __future__ import annotations

import ast
import json
import math
from decimal import Decimal
from pathlib import Path

import pytest
from tests.review.support import reviewer_settings

from jarvise_assist.sizing import round_to_tick
from jarvise_review.bundle import build_review_bundle
from jarvise_review.evaluator import (
    REASON_BELOW_MIN_NOTIONAL,
    REASON_COMBINED_OPEN_CAP,
    REASON_FLAT,
    REASON_LIQ_BUFFER,
    REASON_MARGIN_CAP,
    REASON_MARK_CHASE,
    REASON_MISSING_INPUT,
    REASON_NO_STRUCTURAL_ANCHOR,
    REASON_REACHABLE_R,
    REASON_STALE_1H,
    REASON_STALE_4H,
    REASON_STRUCTURE_COUNTER,
    STRUCTURE_ALIGNED,
    STRUCTURE_COUNTER,
    STRUCTURE_MIXED,
    VERDICT_NO_TRADE,
    VERDICT_PASS_A,
    VERDICT_PASS_B,
    VERDICT_WAIT,
    EvaluatorInputs,
    _ceil_to_tick,
    evaluate,
)
from jarvise_review.evaluator_params import evaluator_thresholds
from jarvise_review.structure_gate import H1_MS, H4_MS, reachable_r_from_limit, swings, wilder_atr
from jarvise_trader.settings import load_trader_settings

ROOT = Path(__file__).resolve().parents[2]
EVALUATOR = ROOT / "src" / "jarvise_review" / "evaluator.py"
GOLDEN_FIXTURE = ROOT / "tests" / "review" / "fixtures" / "evaluator_btcusdt_20261220.json"
NOW_MS = 1_798_000_000_000
OPTION_B = {"sl", "tp1", "tp2", "size", "leverage", "margin", "margin_mode", "tif"}


def _thresholds():
    return evaluator_thresholds(reviewer_settings())


def _bar(open_ms: int, high: float, low: float, close: float) -> list[float]:
    return [float(open_ms), close, high, low, close, 1.0]


def _base_rows(n: int = 130) -> list[list[float]]:
    rows: list[list[float]] = []
    price = 100.0
    for i in range(n):
        price += 0.35
        close = price
        rows.append(_bar(NOW_MS - (n - i) * H4_MS, close + 0.8, close - 0.8, close))
    return rows


def _stamp_low(rows: list[list[float]], index: int, low: float) -> None:
    rows[index][3] = low
    rows[index][4] = low + 1.5
    rows[index][1] = low + 1.2
    rows[index][2] = max(rows[index][2], low + 2.0)


def _stamp_high(rows: list[list[float]], index: int, high: float) -> None:
    rows[index][2] = high
    rows[index][4] = high - 1.5
    rows[index][1] = high - 1.2
    rows[index][3] = min(rows[index][3], high - 2.2)


def _pass_long_4h() -> list[list[float]]:
    rows = _base_rows()
    _stamp_low(rows, 100, 120.0)
    _stamp_high(rows, 106, 150.0)
    _stamp_low(rows, 112, 128.0)
    _stamp_high(rows, 118, 158.0)
    for i in range(121, 130):
        close = 160.0 + (i - 121) * 0.4
        rows[i][4] = close
        rows[i][1] = close - 0.2
        rows[i][2] = close + 0.3
        rows[i][3] = close - 0.5
    return rows


def _wait_long_4h() -> list[list[float]]:
    rows = _pass_long_4h()
    _stamp_low(rows, 90, 110.0)
    _stamp_high(rows, 124, 175.0)
    for i in range(127, 130):
        rows[i][4] = 132.0
        rows[i][1] = 132.0
        rows[i][2] = 132.4
        rows[i][3] = 131.6
    return rows


def _flat_rows(
    n: int = 130,
    *,
    high: float,
    low: float,
    close: float,
) -> list[list[float]]:
    rows: list[list[float]] = []
    for i in range(n):
        rows.append(_bar(NOW_MS - (n - i) * H4_MS, high, low, close))
    return rows


def _set_high(rows: list[list[float]], index: int, high: float) -> None:
    rows[index][2] = high
    rows[index][1] = min(rows[index][1], high)
    rows[index][4] = min(rows[index][4], high)


def _set_low(rows: list[list[float]], index: int, low: float) -> None:
    rows[index][3] = low
    rows[index][1] = max(rows[index][1], low)
    rows[index][4] = max(rows[index][4], low)


def _claude_repro_4h() -> list[list[float]]:
    rows = _flat_rows(high=101.2, low=100.9, close=101.0)
    _set_low(rows, 100, 98.95)
    _set_high(rows, 106, 105.05)
    _set_low(rows, 112, 100.75)
    _set_high(rows, 118, 110.05)
    return rows


def _payoff_edge_4h(edge: float) -> list[list[float]]:
    rows = _flat_rows(high=100.0, low=99.6, close=99.8)
    _set_low(rows, 100, 98.8)
    _set_low(rows, 112, 99.4)
    _set_high(rows, 118, edge)
    return rows


def _claude_repro_inputs(**overrides: object) -> EvaluatorInputs:
    values: dict[str, object] = dict(
        symbol_4h=_claude_repro_4h(),
        bundle=_bundle(
            entry=100.0,
            stop=99.0,
            target=102.0,
            adx=30.0,
            range_low=99.5,
            range_high=110.0,
        ),
        mark_price=Decimal("101"),
        best_bid=Decimal("100.90"),
        best_ask=Decimal("101.10"),
        tick=Decimal("0.01"),
        atr_1h=1.0,
        atr_4h=1.5,
        stop_distance=Decimal("1"),
        fallback_target=Decimal("102"),
        sizing={"qty": Decimal("1"), "leverage": 2, "entry": Decimal("100"), "stop": Decimal("99")},
    )
    values.update(overrides)
    return _inputs(**values)


def _counter_short_4h() -> list[list[float]]:
    return _pass_long_4h()


def _equal_swing_4h() -> list[list[float]]:
    rows = _pass_long_4h()
    highs, lows = swings(rows, 2)
    rows[highs[-1][0]][2] = highs[-2][1]
    rows[lows[-1][0]][3] = lows[-2][1]
    return rows


def _bundle(
    *,
    side: str = "long",
    entry: float = 162.0,
    stop: float = 126.0,
    target: float = 234.0,
    adx: float = 30.0,
    delta3: float = 2.0,
    range_low: float = 128.0,
    range_high: float = 158.0,
    mutex_pass: bool = True,
    local_pass: bool = True,
    btc_pass: bool = True,
) -> dict[str, object]:
    return {
        "symbol": "BTCUSDT",
        "side": side,
        "entry": entry,
        "stop": stop,
        "target": target,
        "computed": {
            "adx_4h": adx,
            "adx_delta3": delta3,
            "plus_di": 30.0 if side == "long" else 10.0,
            "minus_di": 10.0 if side == "long" else 30.0,
            "di_gap": 20.0,
            "atr_1h": 2.0,
            "range_low": range_low,
            "range_high": range_high,
            "reachable_r": 2.0,
            "reachable_tp": target,
        },
        "checks": {
            "majors_mutex": {"pass": mutex_pass},
            "not_local_range": {"pass": local_pass},
            "btc_check": {"pass": btc_pass},
        },
    }


def _inputs(**overrides: object) -> EvaluatorInputs:
    rows = overrides.pop("symbol_4h", _pass_long_4h())
    bundle = overrides.pop("bundle", _bundle())
    base: dict[str, object] = dict(
        mode="main",
        bundle=bundle,
        analyzer_regime="trend_up",
        mark_price=Decimal("162.0"),
        best_bid=Decimal("161.5"),
        best_ask=Decimal("162.5"),
        tick=Decimal("0.1"),
        step=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("5"),
        sizing={"qty": Decimal("1"), "leverage": 2, "entry": Decimal("162"), "stop": Decimal("126")},
        available_balance=Decimal("10000"),
        max_leverage=Decimal("5"),
        maintenance_rate=Decimal("0.004"),
        liq_fee_rate=Decimal("0.004"),
        quick_refusal_codes=(),
        open_counts={"main": 0, "quick": 0, "combined": 0},
        now_ms=NOW_MS,
        symbol_4h=rows,
        atr_1h=2.0,
        atr_4h=4.0,
        last_4h_close_ms=NOW_MS,
        last_1h_close_ms=NOW_MS,
        thresholds=_thresholds(),
        gtd_ttl_min=15,
        next_4h_close_ms=NOW_MS + H4_MS,
        stop_distance=Decimal("36"),
        fallback_target=Decimal("234"),
    )
    base.update(overrides)
    return EvaluatorInputs(**base)  # type: ignore[arg-type]


def _wait_inputs(**overrides: object) -> EvaluatorInputs:
    values: dict[str, object] = dict(
        symbol_4h=_wait_long_4h(),
        bundle=_bundle(entry=132.0, stop=108.0, target=150.0, range_low=110.0, range_high=140.0),
        mark_price=Decimal("132.0"),
        best_bid=Decimal("100.0"),
        best_ask=Decimal("133.0"),
        stop_distance=Decimal("24"),
        fallback_target=Decimal("150"),
        atr_4h=20.0,
        sizing={"qty": Decimal("1"), "leverage": 2, "entry": Decimal("132"), "stop": Decimal("108")},
    )
    values.update(overrides)
    return _inputs(**values)


def test_purity_import_scan_and_repeatable_output(monkeypatch: pytest.MonkeyPatch) -> None:
    source = EVALUATOR.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
            imported.add(node.module)
    assert "sqlite3" not in imported
    assert "requests" not in imported
    assert "httpx" not in imported
    assert "jarvise_assist.quick_review_service" not in imported
    assert "jarvise_assist.quick_live" not in imported
    assert "jarvise_trader.settings" not in imported

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("evaluate must not load settings")

    monkeypatch.setattr("jarvise_trader.settings.load_trader_settings", _boom)
    first = evaluate(_inputs())
    second = evaluate(_inputs())
    assert first == second
    assert first.verdict == VERDICT_PASS_A


def test_invalid_mode_and_missing_input_fail_closed() -> None:
    bad_mode = evaluate(_inputs(mode="paper"))
    assert bad_mode.verdict == VERDICT_NO_TRADE
    assert bad_mode.reasons == (REASON_MISSING_INPUT,)
    missing = evaluate(EvaluatorInputs(mode="main"))
    assert missing.verdict == VERDICT_NO_TRADE
    assert missing.reasons == (REASON_MISSING_INPUT,)
    logged = evaluate(_inputs(analyzer_regime=None))
    assert logged.analyzer_regime == "unavailable"
    assert logged.verdict == VERDICT_PASS_A


def test_flat_boundary() -> None:
    flat = evaluate(_inputs(bundle=_bundle(adx=20.0)))
    assert flat.verdict == VERDICT_NO_TRADE
    assert flat.reasons[0] == REASON_FLAT
    above = evaluate(_inputs(bundle=_bundle(adx=20.01)))
    assert REASON_FLAT not in above.reasons
    assert above.verdict == VERDICT_PASS_B


def test_structure_states_including_equal_swings() -> None:
    aligned = evaluate(_inputs())
    assert aligned.structure_state == STRUCTURE_ALIGNED
    counter = evaluate(
        _inputs(
            bundle=_bundle(side="short", entry=162.0, stop=180.0, target=126.0),
            symbol_4h=_counter_short_4h(),
            mark_price=Decimal("162"),
            stop_distance=Decimal("18"),
            fallback_target=Decimal("126"),
        )
    )
    assert counter.structure_state == STRUCTURE_COUNTER
    assert counter.reasons[0] == REASON_STRUCTURE_COUNTER
    mixed = evaluate(_inputs(symbol_4h=_equal_swing_4h()))
    assert mixed.structure_state == STRUCTURE_MIXED
    few = evaluate(_inputs(symbol_4h=_pass_long_4h()[:10]))
    assert few.structure_state == STRUCTURE_MIXED


def test_liquidation_directional_gap_beats_absolute_distance() -> None:
    # Distance to liquidation is 8; stop is 10 below liquidation, so abs gap > buffer.
    result = evaluate(
        _inputs(
            bundle=_bundle(entry=100.0, stop=70.0, target=160.0),
            mark_price=Decimal("100"),
            stop_distance=Decimal("30"),
            sizing={"qty": Decimal("1"), "leverage": 10, "entry": Decimal("100"), "stop": Decimal("70")},
            maintenance_rate=Decimal("0.01"),
            liq_fee_rate=Decimal("0.01"),
            fallback_target=Decimal("160"),
        )
    )
    assert result.verdict == VERDICT_NO_TRADE
    assert REASON_LIQ_BUFFER in result.reasons


def test_wait_from_reachable_r_emits_suggested_limit() -> None:
    result = evaluate(_wait_inputs())
    assert result.verdict == VERDICT_WAIT
    assert result.reasons[0] == REASON_REACHABLE_R
    assert result.suggested_limit is not None
    assert set(result.suggested_limit) & OPTION_B == set()
    assert "entry" in result.suggested_limit
    expiry = int(result.suggested_limit["expiry_ms"])
    assert expiry == min(NOW_MS + 15 * 60_000, NOW_MS + H4_MS)
    reach = reachable_r_from_limit(
        side="long",
        limit=float(result.suggested_limit["entry"]),
        stop=float(result.suggested_limit["stop"]),
        symbol_4h=_wait_long_4h(),
        swing_k=2,
        zone_lookback_4h=120,
        atr_1h=2.0,
        tp_before_edge_atr=0.25,
        fallback_target=float(result.suggested_limit["target"]),
    )
    assert reach is not None and reach >= 1.5


def test_not_local_range_only_is_not_wait() -> None:
    result = evaluate(_inputs(bundle=_bundle(local_pass=False)))
    assert result.verdict == VERDICT_PASS_A
    assert result.suggested_limit is None
    assert result.score["location"] == 11.25


def test_mid_range_candidate_is_rejected() -> None:
    # Candidate near 128 sits inside a 100-160 range mid band, so WAIT cannot emit it.
    result = evaluate(
        _wait_inputs(bundle=_bundle(entry=132.0, stop=108.0, target=150.0, range_low=90.0, range_high=130.0))
    )
    assert result.suggested_limit is None
    assert result.verdict == VERDICT_NO_TRADE


def test_anchor_beyond_pullback_cap() -> None:
    result = evaluate(_wait_inputs(atr_4h=0.01))
    assert result.verdict == VERDICT_NO_TRADE
    assert REASON_NO_STRUCTURAL_ANCHOR in result.reasons


def test_recheck_r_exactly_r_min_passes() -> None:
    result = evaluate(_wait_inputs())
    assert result.verdict == VERDICT_WAIT
    assert result.suggested_limit is not None
    reach = reachable_r_from_limit(
        side="long",
        limit=float(result.suggested_limit["entry"]),
        stop=float(result.suggested_limit["stop"]),
        symbol_4h=_wait_long_4h(),
        atr_1h=2.0,
        fallback_target=float(result.suggested_limit["target"]),
    )
    assert reach is not None and reach >= 1.5


def test_rounding_long_floor_short_ceil_on_tick_unchanged() -> None:
    tick = Decimal("0.1")
    assert round_to_tick(Decimal("10.19"), tick) == Decimal("10.1")
    assert _ceil_to_tick(Decimal("10.11"), tick) == Decimal("10.2")
    assert _ceil_to_tick(Decimal("10.1"), tick) == Decimal("10.1")
    assert round_to_tick(Decimal("10.1"), tick) == Decimal("10.1")
    rows = _wait_long_4h()
    _stamp_low(rows, 90, 110.04)
    result = evaluate(_wait_inputs(symbol_4h=rows))
    if result.suggested_limit is not None:
        entry = Decimal(str(result.suggested_limit["entry"]))
        assert entry == round_to_tick(entry, tick)


def test_margin_equality_and_one_tick_over() -> None:
    wait = evaluate(_wait_inputs())
    assert wait.suggested_limit is not None
    entry = Decimal(str(wait.suggested_limit["entry"]))
    qty = Decimal(str(wait.suggested_limit["qty"]))
    notional = qty * entry
    available = notional / (Decimal("0.95") * Decimal("5"))
    equal = evaluate(_wait_inputs(available_balance=available, max_leverage=Decimal("5")))
    assert equal.verdict == VERDICT_WAIT
    over = evaluate(
        _wait_inputs(
            available_balance=available - Decimal("0.0001"),
            max_leverage=Decimal("5"),
        )
    )
    assert over.verdict == VERDICT_NO_TRADE
    assert REASON_MARGIN_CAP in over.reasons


def test_grades_a_and_b() -> None:
    assert evaluate(_inputs()).verdict == VERDICT_PASS_A
    mixed = evaluate(_inputs(symbol_4h=_equal_swing_4h()))
    assert mixed.verdict != VERDICT_PASS_A
    falling = evaluate(_inputs(bundle=_bundle(delta3=-0.1)))
    assert falling.verdict == VERDICT_PASS_B
    low_adx = evaluate(_inputs(bundle=_bundle(adx=22.0)))
    assert low_adx.verdict == VERDICT_PASS_B


def test_reason_order_and_cap() -> None:
    result = evaluate(
        _inputs(
            bundle=_bundle(adx=10.0),
            last_4h_close_ms=NOW_MS - 2 * H4_MS,
            last_1h_close_ms=NOW_MS - 2 * H1_MS,
            symbol_4h=_counter_short_4h(),
        )
    )
    # LONG card on HH+HL is aligned, so the third hard reason is FLAT after the two stale closes.
    assert result.verdict == VERDICT_NO_TRADE
    assert result.reasons == (REASON_STALE_4H, REASON_STALE_1H, REASON_FLAT)


def test_main_ignores_quick_refusals_and_quick_honours_margin_hard_block() -> None:
    main = evaluate(_inputs(quick_refusal_codes=("margin_hard_block",)))
    assert main.verdict == VERDICT_PASS_A
    assert "quick_refusal:margin_hard_block" not in main.reasons
    quick = evaluate(_inputs(mode="quick", quick_refusal_codes=("margin_hard_block",)))
    assert quick.verdict == VERDICT_NO_TRADE
    assert quick.reasons[0] == "quick_refusal:margin_hard_block"


def test_open_air_full_payoff_points() -> None:
    result = evaluate(_inputs())
    assert result.room_state == "open_air"
    assert result.score["payoff"] == 15.0


def test_evaluator_thresholds_reads_new_pullback_defaults() -> None:
    loaded = evaluator_thresholds(reviewer_settings())
    assert loaded.max_pullback_atr4h_main == 2.0
    assert loaded.max_pullback_atr1h_quick == 1.5
    assert loaded.adx_range == 20
    assert loaded.range_pos_decimals == 6
    assert load_trader_settings(quiet=True)["REVIEWER_MAX_PULLBACK_ATR4H_MAIN"] == 2.0
    assert REASON_MARK_CHASE == "mark_chase"


def test_golden_btcusdt_20261220_no_trade() -> None:
    fixture = json.loads(GOLDEN_FIXTURE.read_text(encoding="utf-8"))
    symbol_4h = fixture["klines"]["symbol_4h"]
    symbol_1h = fixture["klines"]["symbol_1h"]
    assert len(symbol_4h) == 300
    assert len(symbol_1h) == 200
    assert fixture["as_of_ms"] == 1797779555203
    assert fixture["source_id"] == "aei_20911b529d7b45a3"
    assert fixture["db_sha256"] == ("2abfcb5fbefd13621d75765e2bf8e2e49ab027c3119d66d738b0405b6c67f4f7")

    card = {
        "symbol": fixture["symbol"],
        "side": fixture["side"],
        "entry": fixture["entry"],
        "stop": fixture["stop"],
        "tp": fixture["target"],
        "as_of_ms": fixture["as_of_ms"],
        "mode": fixture["mode"],
        "account_snapshot": fixture["account_snapshot"],
        "klines": fixture["klines"],
    }
    bundle = build_review_bundle(card, reviewer_settings(), mode="main")
    computed = bundle["computed"]
    adx_4h = computed["adx_4h"]
    adx_delta3 = computed["adx_delta3"]
    reachable_r = computed["reachable_r"]
    assert adx_4h == pytest.approx(15.955108, abs=1e-6)
    assert adx_delta3 == pytest.approx(-3.701617, abs=1e-6)
    assert reachable_r == pytest.approx(-0.055311, abs=1e-6)
    highs, lows = swings(symbol_4h, 2)
    assert highs[-1][1] > highs[-2][1]
    assert lows[-1][1] > lows[-2][1]
    assert math.trunc(adx_4h * 100) / 100 == 15.95
    assert math.trunc(adx_delta3 * 100) / 100 == -3.70
    assert math.trunc(reachable_r * 1000) / 1000 == -0.055

    as_of_ms = int(fixture["as_of_ms"])
    entry = Decimal(str(fixture["entry"]))
    stop = Decimal(str(fixture["stop"]))
    target = Decimal(str(fixture["target"]))
    last_4h_close_ms = int(symbol_4h[-1][0] + H4_MS)
    last_1h_close_ms = int(symbol_1h[-1][0] + H1_MS)
    atr_4h = wilder_atr(symbol_4h, 14)
    atr_1h = wilder_atr(symbol_1h, 14)
    assert atr_4h is not None
    assert atr_1h is not None
    result = evaluate(
        EvaluatorInputs(
            mode="main",
            bundle=bundle,
            analyzer_regime=str(fixture["analyzer_regime"]),
            mark_price=entry,
            best_bid=entry - Decimal("0.1"),
            best_ask=entry + Decimal("0.1"),
            tick=Decimal("0.1"),
            step=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5"),
            sizing={
                "qty": Decimal(str(fixture["qty"])),
                "leverage": fixture["leverage"],
                "entry": entry,
                "stop": stop,
            },
            available_balance=Decimal("10000"),
            max_leverage=Decimal("5"),
            maintenance_rate=Decimal("0.004"),
            liq_fee_rate=Decimal("0.004"),
            quick_refusal_codes=(),
            open_counts={"main": 0, "quick": 0, "combined": 0},
            now_ms=as_of_ms,
            symbol_4h=symbol_4h,
            atr_1h=atr_1h,
            atr_4h=atr_4h,
            last_4h_close_ms=last_4h_close_ms,
            last_1h_close_ms=last_1h_close_ms,
            thresholds=_thresholds(),
            gtd_ttl_min=15,
            next_4h_close_ms=last_4h_close_ms + H4_MS,
            stop_distance=abs(stop - entry),
            fallback_target=target,
        )
    )
    assert result.verdict == VERDICT_NO_TRADE
    assert result.reasons[0] == REASON_FLAT
    assert result.reasons[1] == REASON_STRUCTURE_COUNTER
    assert result.suggested_limit is None
    assert result.analyzer_regime == "trend_down"


def test_nan_adx_is_flat_without_exception() -> None:
    result = evaluate(_inputs(bundle=_bundle(adx=float("nan"))))
    assert result.verdict == VERDICT_NO_TRADE
    assert REASON_FLAT in result.reasons


def test_nonfinite_mark_and_atr_are_missing_input() -> None:
    nan_mark = evaluate(_inputs(mark_price=float("nan")))
    assert nan_mark.verdict == VERDICT_NO_TRADE
    assert nan_mark.reasons == (REASON_MISSING_INPUT,)
    inf_atr = evaluate(_inputs(atr_1h=float("inf")))
    assert inf_atr.verdict == VERDICT_NO_TRADE
    assert inf_atr.reasons == (REASON_MISSING_INPUT,)


def test_claude_repro_suggests_near_mark_anchor_for_both_atr_caps() -> None:
    for atr_4h in (1.5, 0.5):
        result = evaluate(_claude_repro_inputs(atr_4h=atr_4h))
        assert result.verdict == VERDICT_WAIT
        assert result.suggested_limit is not None
        assert Decimal(str(result.suggested_limit["entry"])) == Decimal("100.75")


def test_mark_side_anchors_outside_window() -> None:
    # Wider risk drops the edge-based window bound below both mark-side lows.
    result = evaluate(
        _claude_repro_inputs(
            bundle=_bundle(
                entry=100.0,
                stop=96.0,
                target=102.0,
                adx=30.0,
                range_low=99.5,
                range_high=110.0,
            ),
            stop_distance=Decimal("4"),
            sizing={"qty": Decimal("1"), "leverage": 2, "entry": Decimal("100"), "stop": Decimal("96")},
        )
    )
    assert result.verdict == VERDICT_NO_TRADE
    assert REASON_NO_STRUCTURAL_ANCHOR in result.reasons


def test_lot_and_crossing_failure_is_not_below_min_notional() -> None:
    result = evaluate(
        _wait_inputs(
            best_ask=Decimal("100.0"),
            sizing={
                "qty": Decimal("0.001"),
                "leverage": 2,
                "entry": Decimal("132"),
                "stop": Decimal("108"),
            },
        )
    )
    assert result.verdict == VERDICT_NO_TRADE
    assert REASON_BELOW_MIN_NOTIONAL not in result.reasons
    assert result.suggested_limit is None


def test_quick_without_available_balance_is_evaluated() -> None:
    result = evaluate(_inputs(mode="quick", available_balance=None, max_leverage=None))
    assert result.reasons != (REASON_MISSING_INPUT,)
    assert result.verdict != VERDICT_NO_TRADE or REASON_MISSING_INPUT not in result.reasons


def test_payoff_scale_uses_two_point_five_r() -> None:
    two = evaluate(
        _inputs(
            symbol_4h=_payoff_edge_4h(102.25),
            bundle=_bundle(entry=100.0, stop=99.0, target=102.0, range_low=98.0, range_high=110.0),
            mark_price=Decimal("100"),
            best_bid=Decimal("99.9"),
            best_ask=Decimal("100.1"),
            atr_1h=1.0,
            stop_distance=Decimal("1"),
            fallback_target=Decimal("102"),
            sizing={"qty": Decimal("1"), "leverage": 2, "entry": Decimal("100"), "stop": Decimal("99")},
        )
    )
    full = evaluate(
        _inputs(
            symbol_4h=_payoff_edge_4h(102.75),
            bundle=_bundle(entry=100.0, stop=99.0, target=102.5, range_low=98.0, range_high=110.0),
            mark_price=Decimal("100"),
            best_bid=Decimal("99.9"),
            best_ask=Decimal("100.1"),
            atr_1h=1.0,
            stop_distance=Decimal("1"),
            fallback_target=Decimal("102.5"),
            sizing={"qty": Decimal("1"), "leverage": 2, "entry": Decimal("100"), "stop": Decimal("99")},
        )
    )
    assert two.score["payoff"] < 15.0
    assert two.score["payoff"] == pytest.approx(12.0)
    assert full.score["payoff"] == 15.0


def test_combined_open_cap_at_two() -> None:
    at_cap = evaluate(_inputs(open_counts={"main": 1, "quick": 1, "combined": 2}))
    under = evaluate(_inputs(open_counts={"main": 1, "quick": 0, "combined": 1}))
    assert at_cap.display_reasons == (REASON_COMBINED_OPEN_CAP,)
    assert under.display_reasons == ()


def test_nonpositive_mark_and_bid_are_missing_input() -> None:
    # origin/main treated mark 0, mark -1, and best_bid 0 as PASS_A.
    for mark in (Decimal("0"), Decimal("-1")):
        result = evaluate(_inputs(mark_price=mark))
        assert result.verdict == VERDICT_NO_TRADE
        assert result.reasons == (REASON_MISSING_INPUT,)
    bid = evaluate(_inputs(best_bid=Decimal("0")))
    assert bid.verdict == VERDICT_NO_TRADE
    assert bid.reasons == (REASON_MISSING_INPUT,)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda row: row.__setitem__(2, float("nan")),
        lambda row: row.__setitem__(3, float("inf")),
        lambda row: row.__setitem__(4, 0.0),
        lambda row: (row.__setitem__(2, 90.0), row.__setitem__(3, 100.0)),
    ],
)
def test_bad_4h_row_is_missing_input(mutate: object) -> None:
    rows = [list(row) for row in _pass_long_4h()]
    mutate(rows[10])  # type: ignore[operator]
    result = evaluate(_inputs(symbol_4h=rows))
    assert result.verdict == VERDICT_NO_TRADE
    assert result.reasons == (REASON_MISSING_INPUT,)


def _wait_long_with_late_high(near_high: float | None) -> list[list[float]]:
    rows = _wait_long_4h()
    for i in range(119, 127):
        rows[i][1] = 119.0
        rows[i][2] = 119.4
        rows[i][3] = 118.6
        rows[i][4] = 119.0
    if near_high is not None:
        _stamp_high(rows, 122, near_high)
    return rows


def test_long_anchor_drops_when_swing_high_sits_between_anchor_and_entry() -> None:
    kept = evaluate(_wait_inputs(symbol_4h=_wait_long_with_late_high(None)))
    assert kept.suggested_limit is not None
    assert Decimal(str(kept.suggested_limit["entry"])) == Decimal("110")
    dropped = evaluate(_wait_inputs(symbol_4h=_wait_long_with_late_high(125.0)))
    assert dropped.suggested_limit is None
    assert REASON_NO_STRUCTURAL_ANCHOR in dropped.reasons


def test_long_anchor_stays_when_nearer_edge_is_far_enough() -> None:
    kept = evaluate(_wait_inputs(symbol_4h=_wait_long_with_late_high(160.0)))
    assert kept.suggested_limit is not None
    assert Decimal(str(kept.suggested_limit["entry"])) == Decimal("110")


def _wait_short_4h() -> list[list[float]]:
    rows = _base_rows()
    _stamp_high(rows, 100, 150.0)
    _stamp_low(rows, 106, 110.0)
    _stamp_high(rows, 112, 142.0)
    _stamp_low(rows, 118, 102.0)
    for i in range(121, 130):
        close = 100.0 - (i - 121) * 0.4
        rows[i][4] = close
        rows[i][1] = close + 0.2
        rows[i][2] = close + 0.5
        rows[i][3] = close - 0.3
    _stamp_high(rows, 90, 160.0)
    _stamp_low(rows, 124, 85.0)
    for i in range(127, 130):
        rows[i][4] = 128.0
        rows[i][1] = 128.0
        rows[i][2] = 128.4
        rows[i][3] = 127.6
    return rows


def _wait_short_inputs(**overrides: object) -> EvaluatorInputs:
    values: dict[str, object] = dict(
        symbol_4h=_wait_short_4h(),
        bundle=_bundle(
            side="short",
            entry=128.0,
            stop=152.0,
            target=110.0,
            range_low=100.0,
            range_high=150.0,
        ),
        analyzer_regime="trend_down",
        mark_price=Decimal("128.0"),
        best_bid=Decimal("127.0"),
        best_ask=Decimal("160.0"),
        stop_distance=Decimal("24"),
        fallback_target=Decimal("110"),
        atr_4h=20.0,
        sizing={"qty": Decimal("1"), "leverage": 2, "entry": Decimal("128"), "stop": Decimal("152")},
    )
    values.update(overrides)
    return _inputs(**values)


def test_short_anchor_drops_when_swing_low_sits_between_anchor_and_entry() -> None:
    kept = evaluate(_wait_short_inputs())
    rows = _wait_short_4h()
    _stamp_low(rows, 115, 135.0)
    dropped = evaluate(_wait_short_inputs(symbol_4h=rows))
    assert kept.suggested_limit is not None
    assert dropped.suggested_limit is None
    assert REASON_NO_STRUCTURAL_ANCHOR in dropped.reasons


def test_short_anchor_stays_when_nearer_edge_is_far_enough() -> None:
    kept = evaluate(_wait_short_inputs())
    rows = _wait_short_4h()
    _stamp_low(rows, 115, 112.0)
    nearer = evaluate(_wait_short_inputs(symbol_4h=rows))
    assert kept.suggested_limit is not None
    assert nearer.suggested_limit is not None
    assert Decimal(str(nearer.suggested_limit["entry"])) == Decimal(str(kept.suggested_limit["entry"]))
