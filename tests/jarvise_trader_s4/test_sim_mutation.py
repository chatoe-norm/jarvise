"""Behaviors the round-2 review showed a one-character edit can flip."""

from __future__ import annotations

from decimal import Decimal
from types import MappingProxyType

import pytest
from tests.jarvise_trader_s4.sim_support import card, funding, perp, settings
from tests.jarvise_trader_s4.test_sim_round1 import _by
from tests.jarvise_trader_s4.test_sim_round2 import ZERO, _passing_spots

from jarvise_trader.eval.arms import Decision, SimError
from jarvise_trader.eval.sim import (
    _chase,
    _Config,
    _economics,
    _effective,
    _entry_fill,
    _exit_excursions,
    _exit_fill,
    _full_excursions,
    _funding_price,
    _gapped,
    _payments,
    _protects,
    _Px,
    _range_r,
    _rate_at,
    _through_target,
    _wick_stop,
    _wick_target,
    grid_open_at_or_after,
    run_arm,
)
from jarvise_trader.settings import TraderSettings

HOUR = 3_600_000
FOUR_H = 14_400_000
STEP = 300_000


def _replace(loaded: TraderSettings, **overrides: object) -> TraderSettings:
    values = dict(loaded._values)
    values.update(overrides)
    return TraderSettings(_values=MappingProxyType(values))


def _config() -> _Config:
    return _Config(
        interval="5m",
        interval_ms=STEP,
        latency_s=0,
        target_r=Decimal(2),
        tp_levels=(Decimal(1), Decimal(2)),
        chase_r=Decimal("0.25"),
        stop_first=True,
        max_hold_ms=96 * HOUR,
        funding_mode="from_export",
        sim_source="binance_usdm_perp_trade",
        gate_source="binance_spot",
        funding_interval_ms=HOUR,
    )


def _bar(open_px: str, high: str, low: str, close: str, open_time: int = 0) -> _Px:
    return _Px(open_time, Decimal(open_px), Decimal(high), Decimal(low), Decimal(close))


def test_unknown_confidence_still_ranks() -> None:
    row = run_arm(
        "A",
        [card(confidence="confidence_unknown")],
        perp=[perp(0, "100", "101", "99", "100")],
        spot=(),
        funding=(),
        settings=settings(),
    ).book[0]
    assert row.accepted is True


def test_a_not_entered_gap_stays_out_of_the_book() -> None:
    result = run_arm(
        "A",
        [card(id="lead")],
        perp=[perp(STEP, "200", "201", "199", "200"), perp(STEP * 2, "200", "201", "199", "200")],
        spot=(),
        funding=(),
        settings=settings(),
    )
    row = _by(result)["lead"]
    assert result.book == ()
    assert row.status == "data_gap" and row.opened is False and row.in_primary is False


def test_inferred_end_of_data_keeps_the_slot_closed() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    result = run_arm(
        "A",
        [card(id="a"), card(id="b", created_at_ms=STEP)],
        perp=(),
        spot=(),
        funding=(),
        settings=loaded,
    )
    rows = _by(result)
    assert result.book == ()
    assert rows["a"].status == "censored" and rows["a"].censored is True
    assert rows["a"].opened is False and rows["a"].no_entry_bar is True
    assert rows["a"].reasons == ("end_of_data",)
    assert rows["b"].status == "skipped_occupied"


def test_a_kind_reject_is_skipped() -> None:
    result = run_arm(
        "A",
        [card(id="bad", kind="nope")],
        perp=[perp(0, "100", "101", "99", "100")],
        spot=(),
        funding=(),
        settings=settings(),
    )
    assert result.book == () and result.counterfactual == ()
    row = _by(result)["bad"]
    assert row.status == "rejected" and row.in_primary is False


def test_a_duplicate_symbol_is_not_an_open_trade() -> None:
    result = run_arm(
        "A",
        [card(id="a"), card(id="b")],
        perp=[perp(0, "100", "101", "99", "100")],
        spot=(),
        funding=(),
        settings=settings(),
    )
    duplicate = _by(result)["b"]
    assert duplicate.status == "skipped_duplicate_symbol" and duplicate.opened is False


def test_a_failed_gate_does_not_outrank_a_pass() -> None:
    decision, spots = _passing_spots("BTCUSDT")
    result = run_arm(
        "A",
        [
            card(id="bad", entry="200", stop="250", created_at_ms=decision, confidence="0.9"),
            card(id="good", entry="200", stop="180", created_at_ms=decision, confidence="0.5"),
        ],
        perp=[perp(decision, "200", "201", "199", "200")],
        spot=spots,
        funding=(),
        settings=settings(),
    )
    assert {row.card_id for row in result.book} == {"good"}


def test_a_missing_entry_stays_blocked_until_the_later_bar() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    rows = _by(
        run_arm(
            "A",
            [card(id="open"), card(id="during", created_at_ms=STEP)],
            perp=[perp(0, "100", "101", "99", "100"), perp(STEP * 2, "100", "101", "99", "100")],
            spot=(),
            funding=(),
            settings=loaded,
        )
    )
    assert rows["during"].status == "skipped_occupied"


def test_an_off_grid_open_is_rejected() -> None:
    with pytest.raises(SimError, match="misaligned_open"):
        run_arm(
            "A",
            [card(stop="50")],
            perp=[perp(0, "100", "101", "99", "100"), perp(100_000, "250", "260", "240", "255")],
            spot=(),
            funding=(),
            settings=settings(),
        )


def test_a_cutoff_past_the_last_bar_is_a_gap() -> None:
    rows = _by(
        run_arm(
            "A",
            [card(id="open", stop="50"), card(id="later", created_at_ms=STEP * 2)],
            perp=[perp(0, "100", "101", "99", "100")],
            spot=(),
            funding=(),
            settings=settings(),
            data_end_ms=STEP * 2,
        )
    )
    assert rows["open"].status == "data_gap" and rows["open"].opened is True
    assert rows["later"].occupied_skip is False


def test_a_cutoff_inside_the_next_bar_keeps_the_slot() -> None:
    result = run_arm(
        "A",
        [card(id="open", stop="50"), card(id="later", created_at_ms=1000)],
        perp=[perp(0, "100", "101", "99", "100")],
        spot=(),
        funding=(),
        settings=settings(),
        data_end_ms=1000,
    )
    rows = _by(result)
    assert rows["open"].status == "censored" and rows["open"].opened is True
    assert rows["later"].status == "skipped_occupied"


def test_bars_at_or_after_the_cutoff_are_not_on_the_path() -> None:
    loaded = settings()
    exact = run_arm(
        "A",
        [card(stop="50")],
        perp=[perp(0, "100", "101", "99", "100"), perp(STEP, "250", "260", "240", "255")],
        spot=(),
        funding=(),
        settings=loaded,
        data_end_ms=STEP,
    ).book[0]
    later = run_arm(
        "A",
        [card(stop="50")],
        perp=[perp(0, "100", "101", "99", "100"), perp(STEP * 2, "250", "260", "240", "255")],
        spot=(),
        funding=(),
        settings=loaded,
        data_end_ms=STEP,
    ).book[0]
    assert exact.status == "censored" and exact.exit_reason != "target_gap"
    assert later.status == "censored"


def test_an_explicit_cutoff_without_bars_is_a_gap() -> None:
    row = _by(
        run_arm(
            "A",
            [card()],
            perp=(),
            spot=(),
            funding=(),
            settings=settings(),
            data_end_ms=STEP * 2,
        )
    )["c1"]
    assert row.status == "data_gap" and row.opened is False


def test_data_end_rejects_a_negative_and_keeps_zero() -> None:
    loaded = settings()
    with pytest.raises(SimError, match="bad_time"):
        run_arm("A", [card()], perp=(), spot=(), funding=(), settings=loaded, data_end_ms=-1)
    row = _by(run_arm("A", [card()], perp=(), spot=(), funding=(), settings=loaded, data_end_ms=0))["c1"]
    assert row.status == "censored" and row.reasons == ("end_of_data",)


def test_funding_inside_an_open_bar_uses_the_fill() -> None:
    loaded = settings({"HERMES_SIM_TF": "4h", "HERMES_SIM_FUNDING_INTERVAL_H": "1"})
    row = run_arm(
        "A",
        [card(stop="50")],
        perp=[
            perp(0, "100", "101", "99", "100", interval="4h"),
            perp(FOUR_H, "250", "260", "240", "255", interval="4h"),
        ],
        spot=(),
        funding=[funding(HOUR, "0.01")],
        settings=loaded,
        cost=ZERO,
    ).book[0]
    assert row.exit_reason == "target_gap"
    assert row.funding_r == Decimal("0.02")
    assert row.funding_unknown is True


def test_grid_open_rejects_a_bad_clock_and_keeps_a_one_millisecond_step() -> None:
    with pytest.raises(SimError, match="bad_time"):
        grid_open_at_or_after(1.5, STEP)  # type: ignore[arg-type]
    with pytest.raises(SimError, match="bad_time"):
        grid_open_at_or_after(-1, STEP)
    with pytest.raises(SimError, match="bad_time"):
        grid_open_at_or_after(0, 0)
    with pytest.raises(SimError, match="bad_time"):
        grid_open_at_or_after(0, -1)
    assert grid_open_at_or_after(0, 1) == 0


def test_malformed_settings_are_rejected() -> None:
    loaded = settings()
    bad = (
        {"SIM_TF": 5},
        {"EVAL_PRICE_SOURCE_SIM": 1},
        {"SIM_DECISION_LATENCY_S": 0.0},
        {"SIM_FUNDING_INTERVAL_H": 1.5},
        {"SIM_FUNDING_INTERVAL_H": 0},
        {"SIM_FUNDING_INTERVAL_H": -1},
        {"TARGET_R": "2"},
        {"TP_R_LEVELS": [1.0]},
        {"TP_R_LEVELS": ("1",)},
        {"TP_R_LEVELS": (-1.0,)},
        {"TP_R_LEVELS": (0.0,)},
    )
    for overrides in bad:
        with pytest.raises(SimError, match="setting_type"):
            run_arm(
                "A",
                [card()],
                perp=(),
                spot=(),
                funding=(),
                settings=_replace(loaded, **overrides),
            )


def test_a_side_other_than_long_uses_the_short_prices() -> None:
    slip = Decimal(2)
    opened = Decimal(100)
    assert _entry_fill(opened, "flat", slip) == Decimal("99.98")
    assert _exit_fill(opened, "flat", slip) == Decimal("100.02")
    assert _chase("flat", Decimal(110), opened, Decimal(10)) == Decimal(-1)
    assert _protects("flat", opened, Decimal(90)) is False
    assert _gapped("flat", opened, Decimal(90)) is True
    assert _effective("flat", opened, Decimal(10), Decimal(2)) == Decimal(80)
    assert _through_target("flat", opened, Decimal(90)) is False
    wide = _bar("100", "130", "95", "100")
    assert _wick_stop("flat", _bar("110", "120", "90", "110"), Decimal(100)) is False
    assert _wick_target("flat", _bar("90", "110", "80", "90"), Decimal(100)) is False
    assert _full_excursions("flat", opened, Decimal(10), (wide,)) == (Decimal("0.5"), Decimal(3))
    assert _exit_excursions("flat", opened, Decimal(10), (wide,), wide, "time", Decimal(100)) == (
        Decimal("0.5"),
        Decimal(3),
    )
    assert _range_r("flat", opened, Decimal(10), (Decimal(110),), (Decimal(90),)) == (
        Decimal(0),
        Decimal(0),
    )
    cost, unknown = _funding_price(
        "BTCUSDT",
        "flat",
        0,
        HOUR,
        opened,
        (),
        (funding(HOUR, "0.01"),),
        _config(),
    )
    assert cost == Decimal(-1) and unknown is False
    decision = Decision("c1", True, (), "100", "80", "999", 2, None)
    planned = _economics(card(side="flat"), decision, (), (), (), _config(), ZERO, 0)
    assert planned.hold is False and planned.record.status == "rejected"


def test_a_wick_needs_the_open_strictly_beyond_the_level() -> None:
    long_touch = _bar("100", "110", "90", "100")
    long_through = _bar("90", "110", "80", "100")
    short_touch = _bar("100", "110", "90", "100")
    short_through = _bar("110", "120", "100", "110")
    assert _wick_stop("long", long_touch, Decimal(100)) is False
    assert _wick_stop("long", long_through, Decimal(100)) is False
    assert _wick_stop("short", short_touch, Decimal(100)) is False
    assert _wick_stop("short", short_through, Decimal(100)) is False
    assert _wick_target("long", long_touch, Decimal(100)) is False
    assert _wick_target("long", _bar("110", "120", "100", "110"), Decimal(100)) is False
    assert _wick_target("short", short_touch, Decimal(100)) is False
    assert _wick_target("short", long_through, Decimal(100)) is False


def test_an_open_exit_does_not_add_the_raw_price_twice() -> None:
    bar = _bar("100", "110", "90", "100")
    exit_bar = _bar("100", "110", "90", "105", STEP)
    fill = Decimal(100)
    risk = Decimal(10)
    low_raw = _exit_excursions("long", fill, risk, (bar,), exit_bar, "open", Decimal(1))
    high_raw = _exit_excursions("long", fill, risk, (bar,), exit_bar, "open", Decimal(1000))
    assert low_raw == (Decimal(1), Decimal(1))
    assert high_raw == (Decimal(1), Decimal(1))


def test_an_empty_excursion_is_zero() -> None:
    fill = Decimal(100)
    risk = Decimal(10)
    assert _range_r("long", fill, risk, (), ()) == (Decimal(0), Decimal(0))
    assert _range_r("long", fill, risk, (), (Decimal(1),)) == (Decimal(0), Decimal(0))


def test_payment_bounds_reject_an_empty_or_non_positive_interval() -> None:
    assert _payments(0, 10, 0) == ()
    assert _payments(0, 10, 1) == (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)
    assert _payments(5, 5, 0) == ()


def test_the_latest_funding_rate_in_the_window_wins() -> None:
    assert _rate_at(
        (funding(100, "0.02"), funding(50, "0.01")),
        "BTCUSDT",
        100,
        100,
    ) == Decimal("0.02")
    with pytest.raises(SimError, match="funding_conflict"):
        _rate_at((funding(100, "0.02"), funding(100, "0.01")), "BTCUSDT", 100, 100)
