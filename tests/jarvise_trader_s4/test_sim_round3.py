"""Round-3 cutoff, grid, wick, arm-input, ranking, and funding regressions."""

from __future__ import annotations

import logging
from dataclasses import replace
from decimal import Decimal

import pytest
from tests.jarvise_trader_s4.sim_support import card, funding, grid, perp, settings, spot
from tests.jarvise_trader_s4.test_arms_parity import _library, _no_gate_exception, _series_rows
from tests.jarvise_trader_s4.test_baseline_v1_golden import OPEN_MS_START
from tests.jarvise_trader_s4.test_sim_round1 import _by
from tests.jarvise_trader_s4.test_sim_round2 import _passing_spots

from jarvise_trader.coin_trend_gates import FOUR_H_MS, bar_limit, gate_config
from jarvise_trader.eval.arms import (
    ArmBookView,
    ArmInput,
    SimError,
    decide_b,
    decide_b_batch,
    point_in_time,
)
from jarvise_trader.eval.cards import format_stored_number
from jarvise_trader.eval.sim import ledger, run_arm

EIGHT_H = 8 * 3_600_000
STEP = 300_000


def _flat(open_time: int, symbol: str = "BTCUSDT"):
    return perp(open_time, "100", "101", "99", "100", symbol=symbol)


def _passing(origin: int, **overrides: object):
    fields: dict[str, object] = {
        "entry": "200",
        "stop": "180",
        "created_at_ms": origin,
        "expires_at_ms": origin + 1,
        "confidence": "0.8",
    }
    fields.update(overrides)
    return card(**fields)


def _prefix_runs(origin: int, spots: list, second: object):
    """Codex offsets from the first card: bar 0, card 300002, bar 600000, pin 600000."""
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    cards = [_passing(origin, id="btc"), second]
    short = [_flat(origin)]
    longer = [_flat(origin), _flat(origin + 600_000)]
    pinned = origin + 600_000
    runs = {}
    for name, bars, end in (
        ("short", short, None),
        ("long", longer, None),
        ("pin_short", short, pinned),
        ("pin_long", longer, pinned),
    ):
        runs[name] = {
            arm: run_arm(
                arm,
                cards,
                perp=bars,
                spot=spots,
                funding=(),
                settings=loaded,
                data_end_ms=end,
            )
            for arm in ("A", "B")
        }
    return runs


def test_inferred_end_does_not_free_a_same_symbol_reservation() -> None:
    """A bar appended at +600000 must not change the card at +300002."""
    origin, spots = _passing_spots("BTCUSDT")
    second = _passing(origin + 300_002, id="next")
    runs = _prefix_runs(origin, spots, second)
    statuses = {
        name: {arm: _by(arms[arm])["next"].status for arm in ("A", "B")} for name, arms in runs.items()
    }
    assert statuses["short"] == statuses["long"] == {"A": "skipped_occupied", "B": "skipped_occupied"}
    assert statuses["pin_short"] == statuses["pin_long"] == statuses["short"]
    short_btc = _by(runs["short"]["A"])["btc"]
    long_btc = _by(runs["long"]["A"])["btc"]
    assert short_btc.status == "censored" and short_btc.reasons == ("end_of_data",)
    assert short_btc.opened is False
    assert long_btc.status == "data_gap" and long_btc.opened is False and long_btc.r_net is None


def test_inferred_end_does_not_free_the_majors_slot() -> None:
    origin, spots = _passing_spots("BTCUSDT", "ETHUSDT")
    second = _passing(origin + 300_002, id="eth", symbol="ETHUSDT")
    runs = _prefix_runs(origin, spots, second)
    marks = {}
    for name, arms in runs.items():
        row = _by(arms["B"])["eth"]
        assert row.decision.gate is not None
        marks[name] = (row.accepted, "mutex_majors" in row.decision.gate.codes)
    assert marks["short"] == marks["long"] == marks["pin_short"] == marks["pin_long"]
    assert marks["short"] == (False, True)


def test_off_grid_perp_opens_are_rejected() -> None:
    """E1 store style: SimError, not a silent drop. The 150000 open never releases."""
    bars = [_flat(0), perp(150_000, "100", "250", "90", "200"), _flat(600_000)]
    with pytest.raises(SimError, match="misaligned_open"):
        run_arm(
            "A",
            [card(id="during", created_at_ms=400_000)],
            perp=bars,
            spot=(),
            funding=(),
            settings=settings(),
        )


def test_a_pinned_cutoff_ignores_a_wick_until_the_bar_closes() -> None:
    bar = perp(0, "100", "200", "99", "100")
    loaded = settings()

    def _book(end: int):
        return run_arm(
            "A",
            [card()],
            perp=[bar],
            spot=(),
            funding=(),
            settings=loaded,
            data_end_ms=end,
        ).book[0]

    early = _book(1)
    assert early.status == "censored" and early.opened is True
    assert early.r_net is None and early.exit_reason is None and early.mfe_r == Decimal(0)
    closed = _book(STEP)
    assert closed.status == "traded" and closed.exit_reason == "target"
    assert closed.r_net is not None and closed.exit_ms == STEP
    almost = _book(STEP - 1)
    assert almost.status == "censored" and almost.r_net is None and almost.mfe_r == Decimal(0)
    # The next bar has not closed, but its open is through the target.
    gap = run_arm(
        "A",
        [card()],
        perp=[perp(0, "100", "101", "99", "100"), perp(STEP, "150", "160", "70", "155")],
        spot=(),
        funding=(),
        settings=loaded,
        data_end_ms=STEP + 1,
    ).book[0]
    assert gap.exit_reason == "target_gap" and gap.exit_ms == STEP and gap.r_net is not None


def test_caller_prior_score_cannot_move_the_stop(caplog: pytest.LogCaptureFixture) -> None:
    """Derived prior score keeps stop 180. prior_score=0.0 must not move it to 190."""
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    library = _series_rows(_library())
    older = library["flat_low_adx"]
    newer = library["up_structure"]
    loaded = settings()
    limit = bar_limit(gate_config(loaded))
    assert len(older) == limit and len(newer) == limit
    spots = []
    for index, item in enumerate(older + newer):
        high, low, close = (float(part) for part in item)
        opened = OPEN_MS_START + index * FOUR_H_MS
        spots.append(
            spot(
                opened,
                format_stored_number(close),
                format_stored_number(high),
                format_stored_number(low),
                format_stored_number(close),
            )
        )
    prior_ts = OPEN_MS_START + limit * FOUR_H_MS
    decision = OPEN_MS_START + (len(older) + len(newer)) * FOUR_H_MS
    view = point_in_time(spots, decision_ts=decision)
    early = card(
        id="early",
        entry="200",
        stop="180",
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
    book = ArmBookView((), decision)
    plain = decide_b(view, current, early, book, settings=loaded)
    forced = decide_b(view, current, early, book, settings=loaded, prior_score=0.0)
    supplied = decide_b_batch((ArmInput(view, current, early, 0.0),), book, settings=loaded)[0]
    assert plain.gate is not None and "reprice_keep_original" in plain.gate.codes
    assert round(float(plain.stop), 6) == 180.0
    assert forced.stop == plain.stop == supplied.stop
    _no_gate_exception(caplog)


def test_direct_arm_rejects_non_int_times_and_settles_exits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    origin, spots = _passing_spots("BTCUSDT", "ETHUSDT")
    loaded = settings()
    view = point_in_time(spots, decision_ts=origin)
    current = _passing(origin, id="btc")
    empty = ArmBookView((), origin)
    held = ArmBookView((("ETHUSDT", "long", "eth", None),), origin)
    exact = ArmBookView((("ETHUSDT", "long", "eth", origin),), origin)
    earlier = ArmBookView((("ETHUSDT", "long", "eth", origin - 1),), origin)
    future = ArmBookView((("ETHUSDT", "long", "eth", origin + 1),), origin)
    blocked = decide_b(view, current, None, held, settings=loaded)
    settled = decide_b(view, current, None, exact, settings=loaded)
    before = decide_b(view, current, None, earlier, settings=loaded)
    still = decide_b(view, current, None, future, settings=loaded)
    assert blocked.gate is not None and "mutex_majors" in blocked.gate.codes
    assert blocked.accept is False
    assert settled.accept is True and settled.gate is not None
    assert "mutex_majors" not in settled.gate.codes
    assert before.accept is True and before.gate is not None
    assert "mutex_majors" not in before.gate.codes
    assert still.gate is not None and "mutex_majors" in still.gate.codes
    with pytest.raises(SimError, match="bad_time"):
        decide_b(view, replace(current, created_at_ms=float(origin)), None, empty, settings=loaded)
    with pytest.raises(SimError, match="bad_time"):
        decide_b(view, replace(current, expires_at_ms=True), None, empty, settings=loaded)
    with pytest.raises(SimError, match="book_ts"):
        decide_b(view, current, None, ArmBookView((), float(origin)), settings=loaded)
    with pytest.raises(SimError, match="bad_time"):
        decide_b(
            view,
            current,
            None,
            ArmBookView((("ETHUSDT", "long", "eth", float(origin)),), origin),
            settings=loaded,
        )
    with pytest.raises(SimError, match="bad_time"):
        decide_b(
            view,
            current,
            None,
            ArmBookView((("ETHUSDT", "long", "eth", True),), origin),
            settings=loaded,
        )
    bad_open = replace(view.bars[0], open_time=float(view.bars[0].open_time))
    with pytest.raises(SimError, match="bad_time"):
        point_in_time((bad_open, *view.bars[1:]), decision_ts=origin)
    _no_gate_exception(caplog)


def test_higher_numeric_confidence_wins_the_symbol() -> None:
    low = card(id="a", confidence="0.2")
    high = card(id="b", confidence="0.9")
    bars = [_flat(0)]
    loaded = settings()
    for arm in ("A", "B"):
        result = run_arm(arm, [low, high], perp=bars, spot=(), funding=(), settings=loaded)
        dupes = [row.card_id for row in ledger(result) if row.status == "skipped_duplicate_symbol"]
        assert dupes == ["a"]


def test_higher_score_beats_the_higher_confidence_side() -> None:
    origin, spots = _passing_spots("BTCUSDT")
    loaded = settings(
        {
            "HERMES_COIN_TREND_REQUIRE_STRUCTURE": "false",
            "HERMES_COIN_TREND_REQUIRE_DI_ALIGN": "false",
        }
    )
    short = _passing(origin, id="a", side="short", stop="220", confidence="0.9")
    long = _passing(origin, id="b", side="long", stop="180", confidence="0.2")
    for arm in ("A", "B"):
        result = run_arm(
            arm,
            [short, long],
            perp=[perp(origin, "200", "201", "199", "200")],
            spot=spots,
            funding=(),
            settings=loaded,
        )
        assert {row.card_id for row in result.book} == {"b"}
        dupes = [row.card_id for row in ledger(result) if row.status == "skipped_duplicate_symbol"]
        assert dupes == ["a"]


def test_incomplete_trades_flag_a_missing_observed_settlement() -> None:
    loaded = settings()
    held = grid(EIGHT_H)
    censored = run_arm("A", [card(stop="50")], perp=held, spot=(), funding=(), settings=loaded).book[0]
    assert censored.status == "censored" and censored.opened is True
    assert censored.funding_unknown is True and censored.r_net is None
    fresh = run_arm(
        "A",
        [card(stop="50")],
        perp=held,
        spot=(),
        funding=[funding(EIGHT_H, "0.01")],
        settings=loaded,
    ).book[0]
    assert fresh.status == "censored" and fresh.funding_unknown is False and fresh.r_net is None
    gapped = run_arm(
        "A",
        [card(stop="50")],
        perp=[*held, _flat(EIGHT_H + 2 * STEP)],
        spot=(),
        funding=(),
        settings=loaded,
    ).book[0]
    assert gapped.status == "data_gap" and gapped.opened is True
    assert gapped.funding_unknown is True and gapped.r_net is None
    before = run_arm(
        "A",
        [card(stop="50")],
        perp=[_flat(0), _flat(3 * STEP)],
        spot=(),
        funding=(),
        settings=loaded,
    ).book[0]
    assert before.status == "data_gap" and before.funding_unknown is False and before.r_net is None
    # The settlement sits between the hole and the revealing bar. It was not seen.
    hidden = run_arm(
        "A",
        [card(stop="50")],
        perp=[_flat(0), _flat(EIGHT_H + STEP)],
        spot=(),
        funding=(),
        settings=loaded,
    ).book[0]
    assert hidden.status == "data_gap" and hidden.opened is True
    assert hidden.funding_unknown is False and hidden.r_net is None


def test_a_cutoff_inside_an_open_bar_includes_that_settlement() -> None:
    """4h bars, 1h funding. The 5h settlement is inside the bar that has not closed."""
    four_h = 4 * 3_600_000
    five_h = 5 * 3_600_000
    loaded = settings({"HERMES_SIM_TF": "4h", "HERMES_SIM_FUNDING_INTERVAL_H": "1"})
    bars = [
        perp(0, "100", "101", "99", "100", interval="4h"),
        perp(four_h, "100", "101", "99", "100", interval="4h"),
    ]
    covered = [funding(hour * 3_600_000, "0.01") for hour in range(1, 5)]
    missing_five = run_arm(
        "A",
        [card(stop="50")],
        perp=bars,
        spot=(),
        funding=covered,
        settings=loaded,
        data_end_ms=five_h,
    ).book[0]
    assert missing_five.status == "censored" and missing_five.opened is True
    assert missing_five.funding_unknown is True and missing_five.r_net is None
    reached = run_arm(
        "A",
        [card(stop="50")],
        perp=bars,
        spot=(),
        funding=[*covered, funding(five_h, "0.01")],
        settings=loaded,
        data_end_ms=five_h,
    ).book[0]
    assert reached.funding_unknown is False and reached.r_net is None
    earlier = run_arm(
        "A",
        [card(stop="50")],
        perp=bars,
        spot=(),
        funding=covered,
        settings=loaded,
        data_end_ms=four_h + 1,
    ).book[0]
    assert earlier.status == "censored" and earlier.funding_unknown is False


def test_funding_off_does_not_flag_an_incomplete_trade() -> None:
    loaded = settings({"HERMES_SIM_FUNDING_MODE": "off"})
    row = run_arm("A", [card(stop="50")], perp=grid(EIGHT_H), spot=(), funding=(), settings=loaded).book[0]
    assert row.status == "censored" and row.funding_unknown is False and row.r_net is None


def test_epoch_prefix_keeps_the_same_symbol_closed() -> None:
    """Codex clocks, unshifted: 5m, 60s, cards at 0 and 300002, bars at 0 and 600000."""
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    cards = [card(id="btc"), card(id="next", created_at_ms=300_002, expires_at_ms=300_003)]
    short_bars = [perp(0, "100", "101", "99", "100")]
    long_bars = [*short_bars, perp(600_000, "100", "101", "99", "100")]

    def status(bars: list, end: int | None) -> str:
        result = run_arm("A", cards, perp=bars, spot=(), funding=(), settings=loaded, data_end_ms=end)
        return _by(result)["next"].status

    assert status(short_bars, None) == status(long_bars, None) == "skipped_occupied"
    assert status(short_bars, 600_000) == status(long_bars, 600_000) == "skipped_occupied"


def test_a_pinned_entry_cutoff_releases_the_slot() -> None:
    """An explicit cutoff at the entry grid frees the slot. An inferred one does not."""
    origin, spots = _passing_spots("BTCUSDT", "ETHUSDT")
    loaded = settings({"HERMES_SIM_DECISION_LATENCY_S": "60"})
    pin = origin + STEP
    btc = _passing(origin, id="btc")
    nxt = _passing(origin + 300_002, id="next")
    eth = _passing(origin + 300_002, id="eth", symbol="ETHUSDT")

    def run(arm: str, cards: list, end: int | None):
        return run_arm(arm, cards, perp=[], spot=spots, funding=(), settings=loaded, data_end_ms=end)

    for arm in ("A", "B"):
        inferred = _by(run(arm, [btc, nxt], None))["next"]
        pinned = _by(run(arm, [btc, nxt], pin))["next"]
        assert inferred.status == "skipped_occupied"
        assert pinned.status == "censored" and pinned.reasons == ("end_of_data",)
    held = _by(run("B", [btc, eth], None))["eth"]
    freed = _by(run("B", [btc, eth], pin))["eth"]
    assert held.accepted is False and held.decision.gate is not None
    assert "mutex_majors" in held.decision.gate.codes
    assert freed.accepted is True and freed.decision.gate is not None
    assert "mutex_majors" not in freed.decision.gate.codes


def test_a_bar_that_opens_at_the_cutoff_cannot_exit() -> None:
    row = run_arm(
        "A",
        [card()],
        perp=[perp(0, "100", "101", "99", "100"), perp(STEP, "100", "200", "99", "100")],
        spot=(),
        funding=(),
        settings=settings(),
        data_end_ms=STEP,
    ).book[0]
    assert row.status == "censored"
    # The closed bar's high is 101. The cutoff bar's high is 200 and must not count.
    assert row.exit_reason is None and row.r_net is None and row.mfe_r < Decimal(1)
