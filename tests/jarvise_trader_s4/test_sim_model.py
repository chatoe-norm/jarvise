"""Boundaries for the fill model: entry, chase, funding, book, and helpers."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.jarvise_trader_s4.sim_support import card, funding, grid, perp, settings, spot

from jarvise_trader.coin_trend_gates import FOUR_H_MS, OhlcBars, closed_before
from jarvise_trader.eval.arms import point_in_time
from jarvise_trader.eval.history import known_at
from jarvise_trader.eval.sim import (
    Cost,
    SimError,
    a_minus_b,
    b_subset_of_a,
    book_cumulative_r,
    chase_skip_rate,
    entry_deadline_ms,
    expectancy,
    ledger,
    mfe_reach_rate,
    occupied_skip_count,
    report_r,
    run_arm,
    run_pair,
    select_entry_bar,
    sensitivity_cost,
)

ZERO = Cost(Decimal(0), Decimal(0))
SLIP0 = Cost(Decimal(6), Decimal(0))
STEP = 8 * 3600 * 1000


def _one(result, card_id="c1"):
    rows = [row for row in ledger(result) if row.card_id == card_id]
    assert len(rows) == 1, card_id
    return rows[0]


def _arm(cards, bars, **kwargs):
    return run_arm(
        kwargs.pop("arm", "A"),
        cards,
        perp=bars,
        spot=kwargs.pop("spot", ()),
        funding=kwargs.pop("funds", ()),
        settings=kwargs.pop("loaded", settings()),
        cost=kwargs.pop("cost", None),
    )


def test_entry_bar_includes_the_deadline_and_excludes_one_ms_earlier() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    assert entry_deadline_ms(0, 60) == 60_000
    early = perp(59_999, "90", "91", "89", "90")
    exact = perp(60_000, "100", "101", "99", "100")
    later = perp(90_000, "130", "131", "129", "130")
    picked = select_entry_bar((later, early, exact), deadline_ms=60_000)
    assert picked is not None and picked.open_time == 60_000
    assert select_entry_bar((early,), deadline_ms=60_000) is None
    # Deadline 60_000 → the epoch grid open at 300_000.
    grid_bar = perp(300_000, "100", "101", "99", "100")
    target = perp(600_000, "100", "200", "90", "150")
    row = _arm([card()], [grid_bar, target], loaded=loaded).book[0]
    assert row.entry_ms == 300_000
    assert row.fill == Decimal("100") * Decimal("1.0002")
    missed = _one(_arm([card()], [perp(0, "100", "101", "99", "100"), target], loaded=loaded))
    assert missed.status == "data_gap" and missed.opened is False and missed.entry_ms is None
    ended = _one(_arm([card()], [perp(0, "100", "101", "99", "100")], loaded=loaded))
    assert ended.status == "censored" and ended.reasons == ("end_of_data",)
    assert ended.no_entry_bar is True


def test_closed_bar_predicate_matches_known_at_and_closed_before() -> None:
    decision = FOUR_H_MS
    exact = spot(0, "100", "112", "99", "110")
    late = spot(1, "100", "112", "99", "110")
    view = point_in_time((late, exact), decision_ts=decision)
    assert [bar.open_time for bar in view.bars] == [0]
    assert known_at(0, FOUR_H_MS, decision) is True
    assert known_at(1, FOUR_H_MS, decision) is False
    closed = closed_before(OhlcBars((112, 112), (99, 99), (110, 110), (0, 1)), decision)
    assert closed.open_ms == (0,)


def test_chase_equal_to_the_limit_is_not_a_miss() -> None:
    def row(open_px: str):
        return _one(_arm([card(stop="80")], [perp(0, open_px, "106", "99", open_px)], cost=SLIP0))

    assert row("105").chase_r == Decimal("0.25")
    assert row("105").missed_chase is False
    assert row("105.001").missed_chase is True
    assert row("102").missed_chase is False
    assert row("102").chase_r == Decimal("0.1")


def test_chase_skip_rate_uses_the_callers_threshold() -> None:
    cards = [
        card(id="at", symbol="BTCUSDT", stop="80"),
        card(id="over", symbol="ETHUSDT", stop="80"),
        card(id="under", symbol="SOLUSDT", stop="80"),
    ]
    bars = [
        perp(0, "105", "106", "100", "105", symbol="BTCUSDT"),
        perp(0, "110", "111", "100", "110", symbol="ETHUSDT"),
        perp(0, "102", "103", "100", "102", symbol="SOLUSDT"),
    ]
    rows = _arm(cards, bars, cost=SLIP0).unconstrained
    assert chase_skip_rate(rows, Decimal("0.25")) == Decimal(1) / Decimal(3)
    assert chase_skip_rate(rows, Decimal("0.5")) == Decimal(0)
    by_id = {row.card_id: row for row in rows}
    assert by_id["over"].missed_chase is True
    assert by_id["at"].missed_chase is False
    assert chase_skip_rate((), Decimal("0.25")) is None


def test_zero_cost_target_is_exactly_two_r_long_and_short() -> None:
    long = _arm(
        [card()],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "200", "90", "150")],
        cost=ZERO,
    ).book[0]
    assert long.r_net == Decimal(2)
    short = _arm(
        [card(side="short", stop="120", target="1")],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "110", "60", "80")],
        cost=ZERO,
    ).book[0]
    assert short.r_net == Decimal(2)
    assert short.exit_reason == "target"


def test_mfe_reach_rate_at_one_and_one_point_five() -> None:
    cards = [card(id="one", symbol="BTCUSDT"), card(id="onefive", symbol="ETHUSDT")]
    bars = [
        perp(0, "100", "120", "100", "100", symbol="BTCUSDT"),
        perp(300_000, "100", "100", "80", "90", symbol="BTCUSDT"),
        perp(0, "100", "130", "100", "100", symbol="ETHUSDT"),
        perp(300_000, "100", "100", "80", "90", symbol="ETHUSDT"),
    ]
    rows = _arm(cards, bars, cost=ZERO).unconstrained
    assert {row.mfe_r for row in rows} == {Decimal("1"), Decimal("1.5")}
    assert mfe_reach_rate(rows, Decimal("1.0")) == Decimal(1)
    assert mfe_reach_rate(rows, Decimal("1.5")) == Decimal("0.5")
    assert mfe_reach_rate((), Decimal("1")) is None


def test_stop_first_false_exits_at_the_computed_target() -> None:
    loaded = settings({"HERMES_SIM_STOP_FIRST_AMBIGUOUS": "false"})
    bars = [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "130", "90", "110")]
    taken = _arm([card(stop="90", target="110")], bars, loaded=loaded, cost=ZERO).book[0]
    assert taken.exit_raw == Decimal(120)
    assert taken.r_net == Decimal(2)
    stopped = _arm([card(stop="90", target="110")], bars, cost=ZERO).book[0]
    assert stopped.exit_raw == Decimal(90)
    assert stopped.r_net == Decimal(-1)


def test_time_stop_uses_the_open_even_when_the_bar_hits_the_target() -> None:
    loaded = settings({"HERMES_SIM_MAX_HOLD_HOURS": "1"})
    hold = 3_600_000
    bars = grid(hold, at={hold: ("110", "500", "108", "400")})
    row = _arm([card(stop="50")], bars, loaded=loaded, cost=ZERO).book[0]
    assert row.exit_reason == "time_stop"
    assert row.exit_raw == Decimal(110)
    assert row.mfe_r == Decimal("0.2")
    early = [bar for bar in bars if bar.open_time < hold]
    censored = _arm([card(stop="50")], early, loaded=loaded).book[0]
    assert censored.censored is True
    assert censored.exit_reason is None
    later = perp(hold + 300_000, "111", "112", "108", "111")
    after = _one(
        _arm([card(stop="50")], [perp(0, "100", "101", "99", "100"), later], loaded=loaded, cost=ZERO)
    )
    assert after.status == "data_gap"
    assert after.exit_reason is None
    assert after.r_net is None


def test_wick_stop_fills_at_the_stop_and_a_short_gap_fills_at_the_open() -> None:
    wick = _arm(
        [card(stop="90")],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "101", "90", "100")],
    ).book[0]
    assert wick.exit_reason == "stop"
    assert wick.exit_raw == Decimal(90)
    gap = _arm(
        [card(side="short", stop="120", target="1")],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "130", "135", "125", "132")],
    ).book[0]
    assert gap.exit_raw == Decimal(130)


def test_planned_risk_of_zero_does_not_divide_and_an_equal_stop_is_invalid() -> None:
    slipped = _arm([card(entry="100", stop="100")], [perp(0, "100", "100.03", "100", "100.01")]).book[0]
    assert slipped.chase_r is None
    assert slipped.invalid_entry is False
    assert slipped.opened is True
    flat = _one(_arm([card(entry="100", stop="100")], [perp(0, "100", "101", "99", "100")], cost=ZERO))
    assert flat.chase_r is None
    assert flat.invalid_entry is True


def test_funding_rate_is_the_latest_row_at_or_before_the_payment() -> None:
    bars = grid(
        STEP,
        at={
            STEP - 300_000: ("100", "112", "99", "111"),
            STEP: ("100", "200", "99", "180"),
        },
    )
    paid = _arm([card()], bars, funds=[funding(STEP, "0.01")]).book[0]
    risk = paid.fill - paid.stop
    assert paid.funding_unknown is False
    assert paid.funding_r == Decimal("0.01") * Decimal(111) / risk
    earlier = _arm([card()], bars, funds=[funding(STEP - 1, "0.01")]).book[0]
    assert earlier.funding_r == paid.funding_r
    assert earlier.funding_unknown is False
    late = _arm([card()], bars, funds=[funding(STEP + 1, "0.01")]).book[0]
    assert late.funding_unknown is True
    assert late.funding_r == Decimal(0)
    assert late.r_net == late.r_ex_funding
    newest = _arm(
        [card()],
        bars,
        funds=[funding(STEP - 1000, "0.02"), funding(STEP - 1, "0.01")],
    ).book[0]
    assert newest.funding_r == paid.funding_r


def test_funding_sign_entry_boundary_conflict_and_off_mode() -> None:
    bars = grid(STEP, at={STEP: ("100", "200", "99", "180")})
    long = _arm([card()], bars, funds=[funding(STEP, "0.01")]).book[0]
    short = _arm(
        [card(side="short", stop="120", target="1")],
        grid(STEP, at={STEP: ("100", "110", "40", "80")}),
        funds=[funding(STEP, "0.01")],
    ).book[0]
    assert long.funding_r > 0
    assert short.funding_r < 0
    assert long.r_net == long.r_ex_funding - long.funding_r
    on_clock = _arm(
        [card(created_at_ms=STEP)],
        [perp(STEP, "100", "101", "99", "100"), perp(STEP + 300_000, "100", "200", "90", "150")],
    ).book[0]
    assert on_clock.funding_unknown is False
    assert on_clock.funding_r == Decimal(0)
    quiet = _arm([card()], bars, loaded=settings({"HERMES_SIM_FUNDING_MODE": "off"})).book[0]
    assert quiet.funding_unknown is False
    assert quiet.funding_r == Decimal(0)
    same = _arm([card()], bars, funds=[funding(STEP, "0.01"), funding(STEP, "0.01")]).book[0]
    assert same.funding_r == long.funding_r
    with pytest.raises(SimError, match="funding_conflict"):
        _arm([card()], bars, funds=[funding(STEP, "0.01"), funding(STEP, "0.02")])


def test_book_settles_an_exit_before_a_same_timestamp_entry() -> None:
    first = card(id="c1", stop="90")
    second = card(id="c2", entry="80", stop="70", created_at_ms=300_000)
    bars = [
        perp(0, "100", "101", "99", "100"),
        perp(300_000, "80", "85", "75", "82"),
    ]
    freed = {row.card_id: row for row in ledger(_arm([first, second], bars))}
    assert freed["c1"].exit_ms == 300_000
    assert freed["c2"].occupied_skip is False
    assert freed["c2"].opened is True
    blocked = card(id="c2", entry="80", stop="70", created_at_ms=299_999)
    held = {row.card_id: row for row in ledger(_arm([first, blocked], bars))}
    assert held["c2"].occupied_skip is True


def test_invalid_and_missed_entries_do_not_occupy_the_symbol() -> None:
    later = card(id="c2", created_at_ms=300_000)
    bars = [
        perp(0, "100", "101", "99", "100"),
        perp(300_000, "100", "101", "99", "100"),
        perp(600_000, "100", "200", "90", "150"),
    ]
    invalid = {row.card_id: row for row in ledger(_arm([card(id="c1", stop="110"), later], bars))}
    assert invalid["c1"].invalid_entry is True
    assert invalid["c2"].occupied_skip is False
    assert invalid["c2"].in_primary is True
    missed = {
        row.card_id: row
        for row in ledger(
            _arm(
                [card(id="c1", stop="80"), later],
                [perp(0, "110", "111", "109", "110"), *bars[1:]],
                cost=SLIP0,
            )
        )
    }
    assert missed["c1"].missed_chase is True
    assert missed["c2"].occupied_skip is False


def test_same_timestamp_tie_break_is_card_id_and_shuffle_is_stable() -> None:
    first = card(id="b")
    second = card(id="a")
    rows = ledger(_arm([first, second], [perp(0, "100", "101", "99", "100")]))
    by_id = {row.card_id: row for row in rows}
    assert by_id["a"].censored is True
    assert by_id["b"].status == "skipped_duplicate_symbol"
    assert by_id["b"].occupied_skip is False
    btc = card(id="btc", symbol="BTCUSDT")
    eth = card(id="eth", symbol="ETHUSDT")
    bars = [
        perp(0, "100", "200", "90", "150", symbol="BTCUSDT"),
        perp(0, "100", "200", "90", "150", symbol="ETHUSDT"),
    ]
    forward = _arm([btc, eth], bars, cost=ZERO).book
    backward = _arm([eth, btc], bars, cost=ZERO).book
    assert sorted(forward, key=lambda row: row.card_id) == sorted(backward, key=lambda row: row.card_id)


def test_unconstrained_expectancy_and_book_pnl_use_different_ledgers() -> None:
    btc = card(id="z", symbol="BTCUSDT")
    eth = card(id="a", symbol="ETHUSDT", stop="80")
    bars = [
        perp(0, "100", "101", "99", "100", symbol="BTCUSDT"),
        perp(300_000, "100", "200", "90", "150", symbol="BTCUSDT"),
        perp(0, "100", "101", "99", "100", symbol="ETHUSDT"),
        perp(300_000, "100", "101", "99", "100", symbol="ETHUSDT"),
        perp(600_000, "100", "101", "70", "90", symbol="ETHUSDT"),
    ]
    result = _arm([eth, btc], bars, cost=ZERO)
    assert book_cumulative_r(result.book) == (Decimal(2), Decimal(1))
    held = card(id="c1", stop="50")
    nxt = card(id="c2", created_at_ms=600_000, entry="102", stop="90")
    book = _arm(
        [held, nxt],
        [
            perp(0, "100", "101", "99", "100"),
            perp(300_000, "100", "101", "99", "100"),
            perp(600_000, "102", "103", "101", "102"),
        ],
    )
    assert occupied_skip_count(ledger(book)) == 1
    assert occupied_skip_count(book.book) == 0
    assert occupied_skip_count(book.unconstrained) == 0
    pair = run_pair(
        [card()],
        perp=[perp(0, "100", "101", "99", "100"), perp(300_000, "100", "200", "90", "150")],
        spot=(),
        funding=(),
        settings=settings(),
        cost=ZERO,
    )
    assert b_subset_of_a(*pair) is True
    only_a = a_minus_b(*pair)
    assert len(only_a) == 1 and only_a[0].in_primary is True
    assert expectancy(only_a) == Decimal(2)
    assert expectancy(pair[1].book) is None
    assert expectancy(()) is None


def test_basis_follows_the_latest_closed_spot_and_not_the_fill() -> None:
    decision = FOUR_H_MS
    bars = [perp(decision, "100", "101", "99", "100"), perp(decision + 300_000, "100", "200", "90", "150")]
    closed = spot(0, "100", "112", "99", "110")
    earlier = spot(0, "40", "55", "40", "50", interval="1h")
    # The 1h bar at open 0 closes at 3_600_000, before the 4h close.
    row = _arm([card(created_at_ms=decision)], bars, spot=(earlier, closed), cost=ZERO).book[0]
    assert row.basis == (Decimal(100) - Decimal(110)) / Decimal(110)
    assert row.r_net == Decimal(2)
    forming = (
        closed,
        earlier,
        spot(decision, "100", "120", "90", "95"),
        spot(decision, "40", "80", "40", "70", interval="1h"),
    )
    again = _arm([card(created_at_ms=decision)], bars, spot=forming, cost=ZERO).book[0]
    assert again.basis == row.basis
    assert again.r_net == row.r_net
    moved = spot(0, "100", "130", "99", "120")
    other = _arm([card(created_at_ms=decision)], bars, spot=(moved,), cost=ZERO).book[0]
    assert other.basis == (Decimal(100) - Decimal(120)) / Decimal(120)
    assert other.r_net == row.r_net


def test_native_models_bad_prices_and_duplicate_bars_fail_closed() -> None:
    bars = [perp(0, "100", "101", "99", "100")]
    with pytest.raises(SimError, match="native_entry"):
        _arm([card()], bars, loaded=settings({"HERMES_EVAL_ENTRY_MODEL": "native"}))
    with pytest.raises(SimError, match="native_exit"):
        _arm([card()], bars, loaded=settings({"HERMES_EVAL_EXIT_MODEL": "native"}))
    with pytest.raises(SimError, match="c0_later"):
        _arm([card()], bars, arm="C0")
    with pytest.raises(SimError, match="arm"):
        _arm([card()], bars, arm="Z")
    with pytest.raises(SimError, match="bad_price"):
        _arm([card()], [perp(0, "100", "101", "0", "100")])
    with pytest.raises(SimError, match="bad_ohlc"):
        _arm([card()], [perp(0, "100", "90", "80", "85")])
    with pytest.raises(SimError, match="price_source"):
        _arm([card()], [perp(0, "100", "101", "99", "100", source="binance_spot")])
    with pytest.raises(SimError, match="interval"):
        _arm([card()], [perp(0, "100", "101", "99", "100", interval="1h")])
    with pytest.raises(SimError, match="duplicate_bar"):
        _arm([card()], [perp(0, "100", "101", "99", "100"), perp(0, "100", "103", "99", "102")])
    with pytest.raises(SimError, match="duplicate_id"):
        _arm([card(id="c1"), card(id="c1", created_at_ms=1)], bars)
    assert (
        _arm([card()], [perp(0, "100", "101", "99", "100"), perp(0, "100", "101", "99", "100")])
        .book[0]
        .censored
    )


def test_sensitivity_cost_is_separate_from_the_decision_cell() -> None:
    bars = [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "200", "90", "150")]
    loaded = settings()
    primary = _arm([card()], bars, loaded=loaded).book[0]
    softer = _arm([card()], bars, loaded=loaded, cost=sensitivity_cost(loaded)).book[0]
    assert softer.r_net > primary.r_net
    assert report_r(Decimal("1.23456789"), loaded) == Decimal("1.234568")
