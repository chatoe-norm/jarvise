"""Round-1 book, funding, coverage, and excursion rules."""

from __future__ import annotations

import logging
from decimal import Context, Decimal, localcontext

import pytest
from tests.jarvise_trader_s4.sim_support import card, funding, grid, perp, settings, spot
from tests.jarvise_trader_s4.test_arms_parity import _library, _series_rows, _view
from tests.jarvise_trader_s4.test_baseline_v1_golden import OPEN_MS_START
from tests.jarvise_trader_s4.test_sim_model import STEP, _arm, _one

from jarvise_trader.coin_trend_gates import FOUR_H_MS
from jarvise_trader.eval.arms import ArmBookView, ArmInput, PointInTime, decide_a_batch, point_in_time
from jarvise_trader.eval.sim import (
    Cost,
    SimError,
    a_minus_b,
    book_cumulative_r,
    expectancy,
    ledger,
    mfe_reach_rate,
    report_r,
    run_arm,
    run_pair,
)

ZERO = Cost(Decimal(0), Decimal(0))
FOUR_H = 4 * 3600 * 1000


def _by(result):
    return {row.card_id: row for row in ledger(result)}


def test_funding_row_is_fresh_only_inside_its_own_interval() -> None:
    bars = grid(STEP, at={STEP: ("100", "200", "99", "180")})
    exact = _arm([card()], bars, funds=[funding(STEP, "0.01")]).book[0]
    stale = _arm([card()], bars, funds=[funding(0, "0.01")]).book[0]
    fresh = _arm([card()], bars, funds=[funding(1, "0.01")]).book[0]
    assert exact.funding_unknown is False and exact.funding_r > 0
    assert fresh.funding_unknown is False and fresh.funding_r == exact.funding_r
    assert stale.funding_unknown is True
    assert stale.funding_r == Decimal(0)
    assert stale.r_net == stale.r_ex_funding
    both = grid(STEP * 2, at={STEP * 2: ("100", "200", "90", "150")})
    one = _arm([card()], both, funds=[funding(STEP, "0.01")]).book[0]
    assert one.funding_unknown is True
    assert one.funding_r == exact.funding_r
    assert one.funding_r != exact.funding_r * 2
    assert one.r_ex_funding != one.r_net


def test_a_four_hour_interval_moves_the_settlement_grid() -> None:
    bars = grid(FOUR_H, at={FOUR_H: ("100", "200", "99", "180")})
    funds = [funding(FOUR_H, "0.01")]
    eight = _arm([card()], bars, funds=funds).book[0]
    four = _arm(
        [card()],
        bars,
        funds=funds,
        loaded=settings({"HERMES_SIM_FUNDING_INTERVAL_H": "4"}),
    ).book[0]
    assert eight.funding_r == Decimal(0) and eight.funding_unknown is False
    assert four.funding_unknown is False and four.funding_r > 0


def test_a_reservation_blocks_the_symbol_until_the_cancel_is_known() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    early = card(id="a")
    during = card(id="b", created_at_ms=2)
    for open_px, high in (("100", "101"), ("200", "201")):
        bars = [perp(0, "100", "101", "99", "100"), perp(300_000, open_px, high, "99", open_px)]
        rows = _by(_arm([early, during], bars, loaded=loaded))
        assert rows["b"].status == "skipped_occupied"
    cancel = [perp(0, "100", "101", "99", "100"), perp(300_000, "200", "201", "199", "200")]
    released = _by(_arm([early, card(id="c", created_at_ms=300_000)], cancel, loaded=loaded))
    assert released["a"].status == "missed_chase"
    assert released["c"].occupied_skip is False
    assert released["c"].accepted is True


def test_a_target_gap_exits_at_the_open_for_long_and_short() -> None:
    long = _arm(
        [card()],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "150", "160", "70", "155")],
        cost=ZERO,
    ).book[0]
    assert long.exit_reason == "target_gap"
    assert long.exit_raw == Decimal(150)
    assert long.r_net == Decimal("2.5")
    short = _arm(
        [card(side="short", stop="120")],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "50", "80", "40", "55")],
        cost=ZERO,
    ).book[0]
    assert short.exit_reason == "target_gap"
    assert short.exit_raw == Decimal(50)
    assert short.r_net == Decimal("2.5")
    slipped = _arm(
        [card()],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "150", "160", "70", "155")],
    ).book[0]
    assert slipped.exit_reason == "target_gap"
    assert slipped.exit_fill == Decimal(150) * Decimal("0.9998")


def test_a_future_open_does_not_change_an_earlier_admission() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    rows = _series_rows(_library())["up_structure"]
    decision = OPEN_MS_START + len(rows) * FOUR_H_MS
    view = _view(rows, "BTCUSDT", decision + 300_000)
    entry = decision + 300_000

    def _status(arm: str, open_px: str, high: str):
        bars = [
            perp(decision, "200", "201", "199", "200"),
            perp(entry, open_px, high, "99", open_px),
        ]
        cards = [
            card(id="a", entry="200", stop="180", created_at_ms=decision, confidence="0.8"),
            card(id="b", entry="200", stop="180", created_at_ms=decision + 2, confidence="0.8"),
        ]
        result = run_arm(arm, cards, perp=bars, spot=view.bars, funding=(), settings=loaded)
        return _by(result)

    for arm in ("A", "B"):
        left = _status(arm, "200", "201")
        right = _status(arm, "260", "261")
        assert left["a"].accepted and right["a"].accepted
        assert (
            left["a"].decision.gate is None or left["a"].decision.gate.codes == right["a"].decision.gate.codes
        )
        assert left["b"].status == right["b"].status == "skipped_occupied"


def test_a_wick_is_not_known_until_the_bar_closes() -> None:
    def _rows(low: str):
        bars = [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "101", low, "100")]
        cards = [
            card(id="open", stop="90"),
            card(id="during", created_at_ms=300_001),
            card(id="after", created_at_ms=600_000),
        ]
        return _by(_arm(cards, bars))

    hit = _rows("80")
    miss = _rows("99")
    assert hit["during"].status == miss["during"].status == "skipped_occupied"
    assert hit["open"].exit_reason == "stop" and hit["open"].exit_ms == 600_000
    assert hit["after"].occupied_skip is False
    assert miss["after"].status == "skipped_occupied"


def test_a_hole_is_not_a_win_and_a_missing_entry_bar_is_not_skipped() -> None:
    hole = [perp(0, "100", "101", "99", "100"), perp(600_000, "100", "200", "90", "150")]
    holed_run = _arm([card()], hole, cost=ZERO)
    holed = _one(holed_run)
    assert holed.status == "data_gap" and holed.opened is True and holed.r_net is None
    assert holed.card_id in {row.card_id for row in holed_run.book}
    assert expectancy([holed]) is None
    missing = _one(
        _arm(
            [card(created_at_ms=300_000)],
            [perp(0, "100", "101", "99", "100"), perp(600_000, "100", "101", "99", "100")],
        )
    )
    assert missing.status == "data_gap" and missing.no_entry_bar is False and missing.opened is False
    assert missing.reasons == ("data_gap",)


def test_an_occupied_major_does_not_consume_the_remaining_slot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    rows = _series_rows(_library())["up_structure"]
    decision = OPEN_MS_START + len(rows) * FOUR_H_MS
    spots = []
    for symbol in ("BTCUSDT", "ETHUSDT"):
        spots.extend(_view(rows, symbol, decision + 1).bars)
    loaded = settings({"HERMES_COIN_TREND_MAJORS_MAX_PER_SIDE": "2"})
    cards = [
        card(id="open", entry="200", stop="180", created_at_ms=decision, confidence="0.8"),
        card(id="dup", entry="200", stop="180", created_at_ms=decision + 1, confidence="0.9"),
        card(
            id="eth",
            symbol="ETHUSDT",
            entry="200",
            stop="180",
            created_at_ms=decision + 1,
            confidence="0.6",
        ),
    ]
    result = _arm(cards, [perp(decision, "200", "201", "199", "200")], spot=spots, loaded=loaded, arm="B")
    rows_by_id = _by(result)
    assert rows_by_id["open"].accepted is True
    assert rows_by_id["dup"].status == "skipped_occupied"
    eth = rows_by_id["eth"]
    assert eth.accepted is True and eth.occupied_skip is False
    assert eth.decision.gate is not None
    assert "mutex_ok" in eth.decision.gate.codes
    assert "mutex_majors" not in eth.decision.gate.codes
    assert "card failed" not in caplog.text


def test_excursions_ignore_the_wick_past_the_exit_and_bars_after_it() -> None:
    gap = _arm(
        [card(stop="90")],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "80", "200", "70", "90")],
        cost=ZERO,
    ).book[0]
    assert gap.exit_reason == "stop" and gap.mfe_r == Decimal("0.1") and gap.mae_r == Decimal(2)
    stop = _arm(
        [card(stop="90")],
        [perp(0, "100", "110", "99", "100"), perp(300_000, "100", "180", "80", "90")],
        cost=ZERO,
    ).book[0]
    assert stop.exit_reason == "stop" and stop.mfe_r == Decimal(1) and stop.mae_r == Decimal(1)
    target = _arm(
        [card()],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "180", "90", "140")],
        cost=ZERO,
    ).book[0]
    assert target.exit_reason == "target" and target.mfe_r == Decimal(2) and target.mae_r == Decimal("0.05")
    assert target.reached == (("1", True), ("2", True))


def test_book_helpers_ignore_counterfactuals_rejects_and_censored_rows() -> None:
    good = card(id="good")
    bad = card(id="bad", kind="nope")
    bars = [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "200", "90", "150")]
    pair = run_pair([good, bad], perp=bars, spot=(), funding=(), settings=settings(), cost=ZERO)
    assert [row.card_id for row in pair[0].book] == ["good"]
    assert pair[0].book[0].status == "traded"
    assert pair[1].book == ()
    assert pair[1].counterfactual[0].status == "counterfactual"
    assert [row.card_id for row in a_minus_b(*pair)] == ["good"]
    censored = _arm([card(id="held")], [perp(0, "100", "120", "100", "110")], cost=ZERO).book[0]
    assert censored.status == "censored"
    assert expectancy([censored, pair[0].book[0]]) == Decimal(2)
    assert mfe_reach_rate([censored], Decimal(1)) is None
    assert book_cumulative_r([censored]) == ()
    assert mfe_reach_rate(pair[1].counterfactual, Decimal(1)) is None


def test_direct_point_in_time_rejects_a_future_bar_and_the_batch_rechecks() -> None:
    bar = spot(0, "100", "101", "99", "100")
    with pytest.raises(SimError, match="future_bar"):
        PointInTime(0, (bar,))
    assert PointInTime(FOUR_H_MS, (bar,)).bars == (bar,)
    view = point_in_time((), decision_ts=0)
    object.__setattr__(view, "bars", (bar,))
    with pytest.raises(SimError, match="future_bar"):
        decide_a_batch((ArmInput(view, card(), None),), ArmBookView((), 0), settings=settings())


def test_overlapping_book_decisions_see_only_exits_known_at_that_time(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    cards = [
        card(id="c1"),
        card(id="c2", created_at_ms=300_001),
        card(id="c3", created_at_ms=600_000),
    ]
    bars = [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "200", "90", "150")]
    result = _arm(cards, bars, cost=ZERO)
    rows = _by(result)
    assert [row.card_id for row in result.book] == ["c1"]
    assert rows["c1"].status == "traded" and rows["c1"].exit_ms == 600_000
    assert rows["c2"].status == "skipped_occupied"
    assert rows["c3"].occupied_skip is False
    assert "card failed" not in caplog.text


def test_the_hold_deadline_loses_to_an_open_on_the_stop_or_the_target() -> None:
    loaded = settings({"HERMES_SIM_MAX_HOLD_HOURS": "1"})
    hold = 3_600_000
    long = _arm(
        [card(stop="80")],
        grid(hold, at={hold: ("80", "90", "70", "85")}),
        loaded=loaded,
        cost=ZERO,
    ).book[0]
    short = _arm(
        [card(side="short", stop="120")],
        grid(hold, at={hold: ("120", "130", "110", "125")}),
        loaded=loaded,
        cost=ZERO,
    ).book[0]
    gap = _arm(
        [card()],
        grid(hold, at={hold: ("140", "150", "90", "145")}),
        loaded=loaded,
        cost=ZERO,
    ).book[0]
    assert long.exit_reason == "stop" and long.exit_ms == hold
    assert short.exit_reason == "stop" and short.exit_raw == Decimal(120)
    assert gap.exit_reason == "target_gap" and gap.exit_raw == Decimal(140)


def test_basis_uses_the_spot_close_known_at_the_entry_open() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    row = _one(
        _arm(
            [card()],
            [perp(300_000, "100", "101", "99", "100")],
            spot=(spot(0, "100", "101", "79", "80", interval="5m"),),
            loaded=loaded,
            cost=ZERO,
        )
    )
    assert row.entry_ms == 300_000
    assert row.basis == (Decimal(100) - Decimal(80)) / Decimal(80)


def test_simulator_arithmetic_ignores_the_caller_decimal_context() -> None:
    bars = [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "150", "99", "140")]
    loaded = settings()

    def _net():
        return _arm([card()], bars, loaded=loaded).book[0].r_net

    with localcontext(Context(prec=6)):
        narrow = _net()
        narrow_report = report_r(Decimal("1.23456789"), loaded)
    with localcontext(Context(prec=50)):
        wide = _net()
        wide_report = report_r(Decimal("1.23456789"), loaded)
    assert narrow == wide == Decimal("1.991406433926073926073926074")
    assert narrow_report == wide_report == Decimal("1.234568")


def test_effective_target_is_the_fill_target_including_a_stop_and_a_censor() -> None:
    censored = _arm([card()], [perp(0, "100", "101", "99", "100")], cost=ZERO).book[0]
    stopped = _arm(
        [card(stop="90")],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "101", "90", "100")],
        cost=ZERO,
    ).book[0]
    assert censored.decision.planned_target == "999"
    assert censored.effective_target == Decimal(140)
    assert stopped.exit_reason == "stop"
    assert stopped.effective_target == Decimal(120)
    assert stopped.status == "traded"
    missed = _one(_arm([card()], [perp(0, "200", "201", "199", "200")]))
    invalid = _one(_arm([card(stop="100")], [perp(0, "100", "101", "99", "100")], cost=ZERO))
    assert missed.status == "missed_chase" and missed.effective_target is None
    assert invalid.status == "invalid_entry" and invalid.effective_target is None
