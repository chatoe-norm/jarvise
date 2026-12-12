"""Round-2 book cutoff, prior window, holes, mutex, and arm-boundary checks."""

from __future__ import annotations

import logging
from decimal import Context, Decimal, localcontext

import pytest
from tests.jarvise_trader_s4.sim_support import card, perp, settings, spot
from tests.jarvise_trader_s4.test_arms_parity import _library, _no_gate_exception, _series_rows, _view
from tests.jarvise_trader_s4.test_baseline_v1_golden import OPEN_MS_START
from tests.jarvise_trader_s4.test_sim_model import _one
from tests.jarvise_trader_s4.test_sim_round1 import _by

from jarvise_trader.coin_trend_gates import (
    FOUR_H_MS,
    MarkedBars,
    OhlcBars,
    TrendCard,
    _prior_gate_bars,
    bar_limit,
    evaluate_cards,
    gate_config,
)
from jarvise_trader.eval.arms import (
    ArmBookView,
    PointInTime,
    SimError,
    decide_b,
)
from jarvise_trader.eval.cards import format_stored_number
from jarvise_trader.eval.sim import Cost, ledger, run_arm, run_pair

ZERO = Cost(Decimal(0), Decimal(0))
_ADMISSION = frozenset({"skipped_occupied", "skipped_duplicate_symbol", "rejected"})
STEP = 300_000


def _decision(result, cutoff: int):
    """Admission of every card decided before ``cutoff``.

    A card that was accepted keeps its decision. Its later fill can still
    change when the entry bar itself is the bar appended after ``cutoff``.
    """
    found = []
    for row in ledger(result):
        if row.created_at_ms >= cutoff:
            continue
        marker = row.status if row.status in _ADMISSION else row.decision
        found.append((row.card_id, row.accepted, row.occupied_skip, marker))
    return tuple(found)


def _passing_spots(*symbols: str):
    rows = _series_rows(_library())["up_structure"]
    decision = OPEN_MS_START + len(rows) * FOUR_H_MS
    bars = []
    for symbol in symbols:
        bars.extend(_view(rows, symbol, decision).bars)
    return decision, bars


def test_prefix_admission_ignores_a_later_entry_bar() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    cards = [card(id="a"), card(id="b", created_at_ms=2)]
    short = [perp(0, "100", "101", "99", "100")]
    longer = [*short, perp(STEP, "100", "101", "99", "100")]
    for arm in ("A", "B"):
        left = run_arm(arm, cards, perp=short, spot=(), funding=(), settings=loaded)
        right = run_arm(arm, cards, perp=longer, spot=(), funding=(), settings=loaded)
        assert _decision(left, STEP) == _decision(right, STEP)
    reserved = _by(run_arm("A", cards, perp=short, spot=(), funding=(), settings=loaded))
    assert reserved["b"].status == "skipped_occupied"
    ended = reserved
    assert ended["a"].status == "censored" and ended["a"].reasons == ("end_of_data",)
    assert ended["a"].no_entry_bar is True


def test_appending_the_entry_bar_does_not_flip_the_eth_mutex(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    decision, spots = _passing_spots("BTCUSDT", "ETHUSDT")
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    cards = [
        card(id="btc", entry="200", stop="180", created_at_ms=decision, confidence="0.8"),
        card(
            id="eth",
            symbol="ETHUSDT",
            entry="200",
            stop="180",
            created_at_ms=decision + 2,
            confidence="0.8",
        ),
    ]
    entry = decision + STEP
    short = [perp(decision, "200", "201", "199", "200")]
    longer = [*short, perp(entry, "200", "201", "199", "200")]
    for arm in ("A", "B"):
        left = run_arm(arm, cards, perp=short, spot=spots, funding=(), settings=loaded)
        right = run_arm(arm, cards, perp=longer, spot=spots, funding=(), settings=loaded)
        assert _decision(left, entry) == _decision(right, entry)
        assert _by(left)["btc"].accepted is True and _by(right)["btc"].accepted is True
    eth = _by(run_arm("B", cards, perp=short, spot=spots, funding=(), settings=loaded))["eth"]
    other = _by(run_arm("B", cards, perp=longer, spot=spots, funding=(), settings=loaded))["eth"]
    assert eth.accepted is False and other.accepted is False
    assert eth.decision.gate is not None and other.decision.gate is not None
    assert "mutex_majors" in eth.decision.gate.codes
    assert "mutex_majors" in other.decision.gate.codes
    _no_gate_exception(caplog)


def test_appending_a_bar_after_a_hole_does_not_free_the_slot_early() -> None:
    """D4. The missing 300000 open is not a release, in either prefix."""
    cards = [
        card(id="open", stop="50"),
        card(id="hole", created_at_ms=STEP),
        card(id="after", created_at_ms=STEP * 2),
    ]
    short = [perp(0, "100", "101", "99", "100")]
    longer = [*short, perp(STEP * 2, "100", "101", "99", "100")]
    left = run_arm("A", cards, perp=short, spot=(), funding=(), settings=settings())
    right = run_arm("A", cards, perp=longer, spot=(), funding=(), settings=settings())
    assert _decision(left, STEP * 2) == _decision(right, STEP * 2)
    assert _by(left)["hole"].status == _by(right)["hole"].status == "skipped_occupied"
    opened = _by(right)["open"]
    assert opened.status == "data_gap" and opened.opened is True and opened.r_net is None
    assert opened.card_id in {row.card_id for row in right.book}
    assert _by(right)["after"].occupied_skip is False and _by(right)["after"].accepted is True
    assert _by(left)["open"].status == "censored" and _by(left)["open"].opened is True
    assert _by(left)["after"].status == "skipped_occupied"


def test_pinned_cutoff_makes_later_bars_invisible() -> None:
    decision, spots = _passing_spots("BTCUSDT", "ETHUSDT")
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    cards = [
        card(id="btc", entry="200", stop="180", created_at_ms=decision, confidence="0.8"),
        card(
            id="eth",
            symbol="ETHUSDT",
            entry="200",
            stop="180",
            created_at_ms=decision + 2,
            confidence="0.8",
        ),
    ]
    end = decision + STEP
    short = [perp(decision, "200", "201", "199", "200")]
    longer = [
        *short,
        perp(end, "250", "260", "190", "255"),
        perp(end + STEP, "300", "310", "290", "305"),
    ]
    for bars in (short, longer):
        pair = run_pair(cards, perp=bars, spot=spots, funding=(), settings=loaded, data_end_ms=end)
        assert ledger(pair[0]) == ledger(
            run_pair(cards, perp=short, spot=spots, funding=(), settings=loaded, data_end_ms=end)[0]
        )
        assert ledger(pair[1]) == ledger(
            run_pair(cards, perp=short, spot=spots, funding=(), settings=loaded, data_end_ms=end)[1]
        )


def test_prior_score_uses_the_current_window_cut_at_the_prior(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """150 newer bars empty the production cut. The prior's own window would reprice."""
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    library = _series_rows(_library())
    older = library["flat_low_adx"]
    newer = library["up_structure"]
    loaded = settings()
    limit = bar_limit(gate_config(loaded))
    assert len(older) == limit and len(newer) == limit
    start = OPEN_MS_START
    series = older + newer
    spots = []
    marked_rows: list[tuple[int, float, float, float]] = []
    for index, item in enumerate(series):
        high, low, close = (float(part) for part in item)
        opened = start + index * FOUR_H_MS
        marked_rows.append((opened, high, low, close))
        spots.append(
            spot(
                opened,
                format_stored_number(close),
                format_stored_number(high),
                format_stored_number(low),
                format_stored_number(close),
            )
        )
    prior_ts = start + limit * FOUR_H_MS
    decision = start + len(series) * FOUR_H_MS
    early = card(
        id="early",
        entry="200",
        stop="170",
        leverage=4,
        created_at_ms=prior_ts,
        expires_at_ms=prior_ts + 1,
    )
    current = card(
        id="late",
        entry="200",
        stop="190",
        leverage=2,
        created_at_ms=decision,
        expires_at_ms=decision + 1,
        confidence="0.8",
    )
    result = run_arm("B", [early, current], perp=[], spot=spots, funding=(), settings=loaded)
    gate = _by(result)["late"].decision.gate
    assert gate is not None
    marked = MarkedBars(
        high=tuple(high for _opened, high, _low, _close in marked_rows),
        low=tuple(low for _opened, _high, low, _close in marked_rows),
        close=tuple(close for _opened, _high, _low, close in marked_rows),
        open_ms=tuple(opened for opened, _high, _low, _close in marked_rows),
    )
    sliced = _prior_gate_bars(marked, prior_ts, limit)
    assert sliced is not None and sliced.close == ()
    window = OhlcBars(
        high=tuple(high for _opened, high, _low, _close in marked_rows[-limit:]),
        low=tuple(low for _opened, _high, low, _close in marked_rows[-limit:]),
        close=tuple(close for _opened, _high, _low, close in marked_rows[-limit:]),
        open_ms=tuple(opened for opened, _high, _low, _close in marked_rows[-limit:]),
    )
    production = evaluate_cards(
        (
            TrendCard(
                "BTCUSDT",
                "long",
                200.0,
                190.0,
                2,
                0.8,
                window,
                prior_stop=170.0,
                prior_leverage=4,
                prior_score=None,
            ),
        ),
        loaded,
    )[0]
    own_bars = OhlcBars(
        high=tuple(high for _opened, high, _low, _close in marked_rows[:limit]),
        low=tuple(low for _opened, _high, low, _close in marked_rows[:limit]),
        close=tuple(close for _opened, _high, _low, close in marked_rows[:limit]),
        open_ms=tuple(opened for opened, _high, _low, _close in marked_rows[:limit]),
    )
    own = evaluate_cards(
        (TrendCard("BTCUSDT", "long", 200.0, 170.0, 4, 0.0, own_bars),),
        loaded,
    )[0]
    cached = evaluate_cards(
        (
            TrendCard(
                "BTCUSDT",
                "long",
                200.0,
                190.0,
                2,
                0.8,
                window,
                prior_stop=170.0,
                prior_leverage=4,
                prior_score=own.score,
            ),
        ),
        loaded,
    )[0]
    assert own.adx is not None and "insufficient_bars" not in own.codes
    assert "reprice_allowed" in cached.codes
    assert cached.gated_stop == 190.0 and cached.gated_leverage == 2
    assert gate.codes == production.codes
    assert "reprice_keep_original" in gate.codes
    assert round(float(gate.gated_stop), 6) == 170.0
    assert gate.gated_leverage == 4
    assert _by(result)["late"].decision.stop == gate.gated_stop
    assert _by(result)["late"].decision.leverage == 4
    _no_gate_exception(caplog)


def test_a_missing_first_grid_open_is_a_gap() -> None:
    """Leading hole. The interior-hole case is test_a_hole_is_not_a_win_and_a_missing_entry_bar_is_not_skipped."""
    juicy = perp(STEP, "100", "200", "90", "150")
    later = perp(STEP * 2, "100", "101", "99", "100")
    row = _one(
        run_arm("A", [card(id="lead")], perp=[juicy, later], spot=(), funding=(), settings=settings()),
        "lead",
    )
    assert row.status == "data_gap" and row.opened is False and row.entry_ms is None
    assert row.r_net is None and row.no_entry_bar is False
    held = run_arm(
        "A",
        [card(id="lead"), card(id="during", created_at_ms=1), card(id="reveal", created_at_ms=STEP)],
        perp=[juicy, later],
        spot=(),
        funding=(),
        settings=settings(),
    )
    rows = _by(held)
    assert rows["during"].status == "skipped_occupied"
    assert rows["reveal"].accepted is True and rows["reveal"].occupied_skip is False


def test_a_hole_before_eligibility_does_not_reject_the_grid_open() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "400"})
    row = _one(
        run_arm(
            "A",
            [card(created_at_ms=0)],
            perp=[perp(0, "100", "101", "99", "100"), perp(STEP * 2, "100", "101", "99", "100")],
            spot=(),
            funding=(),
            settings=loaded,
            cost=ZERO,
        )
    )
    assert row.opened is True and row.entry_ms == STEP * 2
    assert row.status != "data_gap"


def test_duplicate_majors_do_not_consume_two_slots(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    decision, spots = _passing_spots("BTCUSDT", "ETHUSDT")
    loaded = settings({"HERMES_COIN_TREND_MAJORS_MAX_PER_SIDE": "2"})
    cards = [
        card(id="btc-b", entry="200", stop="180", created_at_ms=decision, confidence="0.8"),
        card(id="btc-a", entry="200", stop="180", created_at_ms=decision, confidence="0.8"),
        card(
            id="eth",
            symbol="ETHUSDT",
            entry="200",
            stop="180",
            created_at_ms=decision,
            confidence="0.8",
        ),
    ]
    result = run_arm(
        "B",
        cards,
        perp=[
            perp(decision, "200", "201", "199", "200"),
            perp(decision, "200", "201", "199", "200", symbol="ETHUSDT"),
        ],
        spot=spots,
        funding=(),
        settings=loaded,
    )
    rows = _by(result)
    assert {row.card_id for row in result.book} == {"btc-a", "eth"}
    assert rows["btc-b"].status == "skipped_duplicate_symbol"
    assert rows["btc-b"].occupied_skip is False
    assert rows["btc-b"].decision.gate is not None and rows["btc-b"].decision.gate.passed is True
    assert rows["eth"].accepted is True and rows["eth"].occupied_skip is False
    assert rows["eth"].decision.gate is not None
    assert "mutex_ok" in rows["eth"].decision.gate.codes
    _no_gate_exception(caplog)


def test_direct_arm_rejects_a_mismatched_view_prior_and_book(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    rows = _series_rows(_library())["up_structure"]
    decision = OPEN_MS_START + len(rows) * FOUR_H_MS
    early_ts = OPEN_MS_START + 10 * FOUR_H_MS
    view = _view(rows, "BTCUSDT", decision)
    loaded = settings()
    current = card(id="now", entry="200", stop="180", created_at_ms=decision, confidence="0.8")
    book = ArmBookView((), decision)
    assert decide_b(view, current, None, book, settings=loaded).accept is True
    early = card(id="early", entry="200", stop="180", created_at_ms=early_ts, confidence="0.8")
    with pytest.raises(SimError, match="decision_ts"):
        decide_b(view, early, None, ArmBookView((), early_ts), settings=loaded)
    later = card(id="later", entry="200", stop="180", created_at_ms=decision, confidence="0.8")
    with pytest.raises(SimError, match="prior_card"):
        decide_b(view, current, later, book, settings=loaded)
    other = card(
        id="eth",
        symbol="ETHUSDT",
        entry="200",
        stop="180",
        created_at_ms=decision - 1,
        confidence="0.8",
    )
    with pytest.raises(SimError, match="prior_card"):
        decide_b(view, current, other, book, settings=loaded)
    short = card(
        id="short",
        side="short",
        entry="200",
        stop="220",
        created_at_ms=decision - 1,
        confidence="0.8",
    )
    with pytest.raises(SimError, match="prior_card"):
        decide_b(view, current, short, book, settings=loaded)
    with pytest.raises(SimError, match="book_ts"):
        decide_b(view, current, None, ArmBookView((), decision - 1), settings=loaded)
    _no_gate_exception(caplog)


def test_point_in_time_stores_bars_as_a_tuple() -> None:
    opened = OPEN_MS_START
    bar = spot(opened, "100", "101", "99", "100")
    rows = [bar]
    view = PointInTime(opened + FOUR_H_MS, rows)
    rows.append(spot(opened + FOUR_H_MS, "110", "111", "109", "110"))
    assert type(view.bars) is tuple
    assert view.bars == (bar,)


def test_an_immediate_stop_frees_the_slot_for_a_same_time_card() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    rows = _by(
        run_arm(
            "A",
            [
                card(id="a", entry="100.02", stop="100.01"),
                card(id="b", created_at_ms=STEP),
            ],
            perp=[perp(STEP, "100", "101", "99", "100")],
            spot=(),
            funding=(),
            settings=loaded,
        )
    )
    assert rows["a"].opened is True
    assert rows["a"].exit_reason == "stop" and rows["a"].exit_ms == STEP
    assert rows["b"].occupied_skip is False and rows["b"].accepted is True


def test_a_four_hour_bar_after_a_one_hour_hold_is_a_time_stop() -> None:
    loaded = settings({"HERMES_SIM_TF": "4h", "HERMES_SIM_MAX_HOLD_HOURS": "1"})
    step = 4 * 60 * 60 * 1000
    row = run_arm(
        "A",
        [card(stop="50")],
        perp=[
            perp(0, "100", "101", "99", "100", interval="4h"),
            perp(step, "110", "112", "108", "111", interval="4h"),
        ],
        spot=(),
        funding=(),
        settings=loaded,
    ).book[0]
    assert row.exit_reason == "time_stop"
    assert row.status == "traded" and row.censored is False


def test_a_bar_that_opens_on_the_hold_deadline_is_a_time_stop() -> None:
    loaded = settings({"HERMES_SIM_MAX_HOLD_HOURS": "1"})
    deadline = 60 * 60 * 1000
    bars = [perp(opened, "100", "101", "99", "100") for opened in range(0, deadline + STEP, STEP)]
    row = run_arm("A", [card(stop="50")], perp=bars, spot=(), funding=(), settings=loaded).book[0]
    assert row.exit_reason == "time_stop" and row.exit_ms == deadline


def test_a_stop_touched_by_the_open_exits_at_the_open() -> None:
    row = run_arm(
        "A",
        [card(entry="100.02", stop="100")],
        perp=[perp(0, "100", "101", "100", "100")],
        spot=(),
        funding=(),
        settings=settings(),
    ).book[0]
    assert row.exit_reason == "stop" and row.exit_ms == 0 and row.exit_raw == Decimal(100)


def test_direct_decide_b_ignores_the_caller_decimal_context() -> None:
    rows = _series_rows(_library())["up_structure"]
    decision = OPEN_MS_START + len(rows) * FOUR_H_MS
    view = _view(rows, "BTCUSDT", decision)
    current = card(entry="200", stop="180", created_at_ms=decision, confidence="0.8")
    book = ArmBookView((), decision)
    loaded = settings()

    def score() -> str:
        gate = decide_b(view, current, None, book, settings=loaded).gate
        assert gate is not None
        return gate.score

    with localcontext(Context(prec=6)):
        narrow = score()
    with localcontext(Context(prec=50)):
        wide = score()
    assert narrow == wide
    assert narrow != "64.8533"
    assert narrow.startswith("64.8533")


def test_chase_r_is_attached_when_the_entry_open_is_observable() -> None:
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    bars = [perp(STEP, "130.1", "131", "129", "130"), perp(STEP * 2, "130", "131", "129", "130")]
    held = run_arm(
        "A",
        [card(id="held", entry="100", stop="80"), card(id="busy", created_at_ms=2, entry="100", stop="50")],
        perp=bars,
        spot=(),
        funding=(),
        settings=loaded,
        cost=ZERO,
    )
    busy = _by(held)["busy"]
    free_busy = next(row for row in held.unconstrained if row.card_id == "busy")
    assert busy.status == "skipped_occupied" and busy.occupied_skip is True
    assert busy.card_id not in {row.card_id for row in held.book}
    assert free_busy.chase_r == busy.chase_r == Decimal("0.602")
    copied = run_arm(
        "A",
        [card(id="a", entry="100", stop="50"), card(id="dup", entry="100", stop="50")],
        perp=bars,
        spot=(),
        funding=(),
        settings=loaded,
        cost=ZERO,
    )
    duplicate = _by(copied)["dup"]
    free_dup = next(row for row in copied.unconstrained if row.card_id == "dup")
    assert duplicate.status == "skipped_duplicate_symbol"
    assert duplicate.card_id not in {row.card_id for row in copied.book}
    assert free_dup.chase_r == duplicate.chase_r == Decimal("0.602")
