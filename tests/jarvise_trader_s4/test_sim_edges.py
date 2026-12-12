"""Edges that distinguish near-miss mutants from the real fill rules."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest
from tests.jarvise_trader_s4.sim_support import card, funding, grid, perp, settings, spot
from tests.jarvise_trader_s4.test_baseline_v1_golden import FIXTURES, OPEN_MS_START, _load_json, _series_rows

from jarvise_trader.coin_trend_gates import FOUR_H_MS
from jarvise_trader.eval.arms import Decision
from jarvise_trader.eval.cards import format_stored_number
from jarvise_trader.eval.sim import (
    ArmBook,
    ArmResult,
    Cost,
    SimBar,
    SimError,
    TradeRecord,
    _Config,
    _Exit,
    _Path,
    _Planned,
    _Px,
    _Reservation,
    book_cumulative_r,
    entry_deadline_ms,
    expectancy,
    ledger,
    quantize_r,
    run_arm,
    run_pair,
    select_entry_bar,
)

ZERO = Cost(Decimal(0), Decimal(0))
STEP = 8 * 3600 * 1000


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


def test_another_symbol_is_not_occupied_and_basis_ignores_it() -> None:
    btc = card(id="btc", symbol="BTCUSDT", stop="50")
    eth = card(id="eth", symbol="ETHUSDT", stop="50")
    bars = [
        perp(0, "100", "101", "99", "100", symbol="BTCUSDT"),
        perp(0, "100", "101", "99", "100", symbol="ETHUSDT"),
    ]
    rows = _arm([btc, eth], bars).book
    assert [row.opened for row in rows] == [True, True]
    assert [row.occupied_skip for row in rows] == [False, False]
    decision = FOUR_H_MS * 2
    priced = [
        perp(decision, "100", "101", "99", "100"),
        perp(decision + 300_000, "100", "200", "90", "150"),
    ]
    spots = (
        spot(0, "100", "112", "99", "110"),
        spot(FOUR_H_MS, "100", "320", "90", "300", symbol="AAUSDT"),
        spot(FOUR_H_MS, "100", "320", "90", "300", symbol="ZZUSDT"),
    )
    row = _arm([card(created_at_ms=decision)], priced, spot=spots, cost=ZERO).book[0]
    assert row.basis == (Decimal(100) - Decimal(110)) / Decimal(110)
    assert row.r_net == Decimal(2)


def test_deadline_and_quantize_reject_the_boundary_values() -> None:
    with pytest.raises(SimError, match="bad_time"):
        entry_deadline_ms(0, -1)
    with pytest.raises(SimError, match="bad_time"):
        entry_deadline_ms(0.0, 0)  # type: ignore[arg-type]
    assert quantize_r(Decimal("1.4"), 0) == Decimal("1")
    with pytest.raises(SimError, match="decimals"):
        quantize_r(Decimal(1), -1)


def test_book_pnl_ignores_a_priced_reject() -> None:
    pair = run_pair(
        [card()],
        perp=[perp(0, "100", "101", "99", "100"), perp(300_000, "100", "200", "90", "150")],
        spot=(),
        funding=(),
        settings=settings(),
        cost=ZERO,
    )
    assert pair[1].book == ()
    assert pair[1].counterfactual[0].status == "counterfactual"
    assert pair[1].counterfactual[0].r_net == Decimal(2)
    assert pair[1].counterfactual[0].in_primary is False
    assert book_cumulative_r(pair[1].book) == ()
    assert book_cumulative_r(pair[1].counterfactual) == ()


def test_flat_side_and_small_risk_do_not_invent_a_chase() -> None:
    flat = ledger(_arm([card(side="flat")], [perp(0, "100", "101", "99", "100")]))[0]
    assert flat.fill is None
    assert flat.opened is False
    assert flat.reached == (("1", False), ("2", False))
    assert flat.leverage == 2
    small = _arm(
        [card(entry="100", stop="99.5")],
        [perp(0, "100.1", "100.2", "100", "100.1")],
        cost=ZERO,
    ).book[0]
    assert small.chase_r == Decimal("0.2")
    assert small.missed_chase is False


def test_mfe_stops_at_the_exit_bar_and_an_exact_high_is_a_target() -> None:
    bars = [
        perp(0, "100", "101", "99", "100"),
        perp(300_000, "100", "140", "90", "140"),
        perp(600_000, "100", "200", "90", "180"),
    ]
    row = _arm([card()], bars, cost=ZERO).book[0]
    assert row.exit_reason == "target"
    assert row.mfe_r == Decimal(2)
    assert row.reached == (("1", True), ("2", True))
    exact = _arm(
        [card(id="one", symbol="BTCUSDT")],
        [perp(0, "100", "120", "100", "110", symbol="BTCUSDT")],
        cost=ZERO,
    ).book[0]
    assert exact.mfe_r == Decimal(1)
    assert exact.mae_r == Decimal(0)
    assert exact.reached == (("1", True), ("2", False))
    short = _arm(
        [card(side="short", stop="120", target="1")],
        [perp(0, "100", "100", "90", "100")],
        cost=ZERO,
    ).book[0]
    assert short.mae_r == Decimal(0)


def test_two_funding_payments_and_a_mark_fallback() -> None:
    bars = grid(STEP * 2, at={STEP * 2: ("100", "200", "90", "150")})
    paid = _arm(
        [card()],
        bars,
        funds=[
            funding(STEP, "0.01"),
            funding(STEP * 2, "0.01"),
            funding(0, "0.5", symbol="AAUSDT"),
            funding(0, "0.5", symbol="ZZUSDT"),
        ],
    ).book[0]
    risk = paid.fill - paid.stop
    assert paid.funding_r == Decimal("0.01") * Decimal(100) * 2 / risk
    lonely = _arm(
        [card()],
        grid(
            STEP,
            at={
                STEP - 300_000: ("100", "101", "99", "100.02"),
                STEP: ("150", "160", "140", "155"),
            },
        ),
        funds=[funding(STEP, "0.01")],
    ).book[0]
    assert lonely.funding_unknown is False
    assert lonely.funding_r == Decimal("0.01") * lonely.fill / (lonely.fill - lonely.stop)


def test_prices_of_one_are_legal_and_a_flat_bar_is_legal() -> None:
    assert _arm([card(entry="1", stop="0.5")], [perp(0, "1", "1.1", "1", "1")]).book[0].censored is True
    assert _arm([card(stop="50")], [perp(0, "100", "100", "100", "100")]).book[0].censored is True
    with pytest.raises(SimError, match="bad_price"):
        _arm([card()], [perp(0, "100", "101", "-1", "100")])
    with pytest.raises(SimError, match="bad_time"):
        _arm([card()], [perp(-1, "100", "101", "99", "100")])


def test_a_short_stop_on_the_fill_or_below_it_is_invalid() -> None:
    equal = _arm(
        [card(side="short", entry="100", stop="100", target="1")],
        [perp(0, "100", "101", "99", "100")],
        cost=ZERO,
    )
    assert ledger(equal)[0].invalid_entry is True
    below = _arm(
        [card(side="short", entry="100", stop="90", target="1")],
        [perp(0, "100", "101", "99", "100")],
        cost=ZERO,
    )
    assert ledger(below)[0].invalid_entry is True


def test_same_timestamp_majors_share_one_gate_batch() -> None:
    library = _load_json(FIXTURES / "series.json")
    rows = _series_rows(library)["up_structure"]
    decision_ts = OPEN_MS_START + len(rows) * FOUR_H_MS
    spots = []
    for symbol in ("BTCUSDT", "ETHUSDT"):
        for index, item in enumerate(rows):
            high, low, close = (float(part) for part in item)
            spots.append(
                spot(
                    OPEN_MS_START + index * FOUR_H_MS,
                    format_stored_number(close),
                    format_stored_number(high),
                    format_stored_number(low),
                    format_stored_number(close),
                    symbol=symbol,
                )
            )
    cards = [
        card(
            id=symbol,
            symbol=symbol,
            entry="200",
            stop="180",
            created_at_ms=decision_ts,
            expires_at_ms=decision_ts + 1,
            confidence="0.8",
        )
        for symbol in ("ETHUSDT", "BTCUSDT")
    ]
    accepted = [row.card_id for row in _arm(cards, [], spot=spots, arm="B").unconstrained if row.accepted]
    assert len(accepted) == 1


_DECISION = Decision("c", True, (), "100", "80", "140", 2, None)


def _reject_mutation(cls: type, obj: object, field: str, value: object) -> None:
    assert isinstance(getattr(cls, "__slots__", None), tuple)
    with pytest.raises(FrozenInstanceError):
        setattr(obj, field, value)


def test_records_are_frozen_and_slotted() -> None:
    _reject_mutation(SimBar, perp(0, "100", "101", "99", "100"), "open", "2")
    _reject_mutation(Cost, ZERO, "fee_bps", Decimal(1))
    bare = TradeRecord("c", "BTCUSDT", "long", 0, _DECISION, False)
    assert bare.leverage == 0
    _reject_mutation(TradeRecord, bare, "opened", True)
    _reject_mutation(ArmResult, ArmResult("A", (), (), "s", "g"), "arm", "B")
    _reject_mutation(
        _Config,
        _Config(
            "5m",
            300_000,
            0,
            Decimal(2),
            (Decimal(1),),
            Decimal("0.25"),
            True,
            1,
            "off",
            "s",
            "g",
            28_800_000,
        ),
        "latency_s",
        1,
    )
    _reject_mutation(_Px, _Px(0, Decimal(1), Decimal(1), Decimal(1), Decimal(1)), "open_time", 1)
    _reject_mutation(_Exit, _Exit("stop", Decimal(1), 0, 0), "index", 1)
    _reject_mutation(_Path, _Path("censored"), "kind", "gap")
    _reject_mutation(_Planned, _Planned(bare, None, False), "hold", True)
    _reject_mutation(_Reservation, _Reservation(card(), _DECISION, 0, 0), "entry_ms", 1)


def test_book_view_orders_symbol_then_side_then_id() -> None:
    book = ArmBook()
    for symbol, side, cid in (
        ("BTCUSDT", "long", "z"),
        ("BTCUSDT", "long", "b"),
        ("BTCUSDT", "short", "a"),
        ("ETHUSDT", "long", "m"),
    ):
        book.add(card(id=cid, symbol=symbol, side=side))
    assert all(row[3] is None for row in book.view(0).opens)
    assert [row[:3] for row in book.view(0).opens] == [
        ("BTCUSDT", "long", "b"),
        ("BTCUSDT", "long", "z"),
        ("BTCUSDT", "short", "a"),
        ("ETHUSDT", "long", "m"),
    ]


def test_visible_results_kill_comparisons_that_are_not_the_same_value() -> None:
    later = select_entry_bar((perp(300_000, "100", "101", "99", "100"),), deadline_ms=1)
    assert later is not None and later.open_time == 300_000
    held = card(id="btc", stop="90")
    other = card(id="eth", symbol="ETHUSDT", stop="90")
    bars = [
        perp(0, "100", "101", "99", "100"),
        perp(300_000, "100", "101", "80", "100"),
        perp(0, "100", "101", "99", "100", symbol="ETHUSDT"),
        perp(300_000, "100", "101", "99", "100", symbol="ETHUSDT"),
        perp(600_000, "100", "101", "99", "100", symbol="ETHUSDT"),
        perp(900_000, "100", "101", "80", "100", symbol="ETHUSDT"),
    ]
    follow = [
        card(id="btc-next", created_at_ms=600_000),
        card(id="eth-during", symbol="ETHUSDT", created_at_ms=600_000),
        card(id="eth-next", symbol="ETHUSDT", created_at_ms=1_200_000),
    ]
    booked = _arm([held, other, *follow], bars, cost=ZERO)
    rows = {row.card_id: row for row in ledger(booked)}
    assert rows["btc"].exit_ms == 600_000 and rows["eth"].exit_ms == 1_200_000
    assert rows["btc-next"].occupied_skip is False
    assert rows["eth-during"].status == "skipped_occupied"
    assert rows["eth-next"].occupied_skip is False
    assert len(ledger(booked)) == len({row.card_id for row in ledger(booked)}) == 5
    same_time = _arm([card(id="b"), card(id="a")], [perp(0, "100", "101", "99", "100")], cost=ZERO)
    assert [row.card_id for row in same_time.book] == ["a"]
    assert [row.card_id for row in same_time.skipped] == ["b"]
    good = card(id="good")
    bad = card(id="bad", kind="nope")
    priced = [
        perp(0, "100", "101", "99", "100"),
        perp(300_000, "100", "200", "90", "150"),
    ]
    pair = run_pair([good, bad], perp=priced, spot=(), funding=(), settings=settings(), cost=ZERO)
    assert [row.card_id for row in pair[1].counterfactual] == ["good"]
    assert [row.card_id for row in pair[1].skipped] == ["bad"]
    assert pair[1].skipped[0].in_primary is False
    assert expectancy(pair[1].counterfactual) is None
    assert len(ledger(pair[1])) == 2
    missing = _arm([card(id="none")], [])
    assert missing.book == ()
    assert ledger(missing)[0].status == "censored"
    assert ledger(missing)[0].reasons == ("end_of_data",)
    assert ledger(missing)[0].in_primary is False
    quote_bars = [
        perp(0, "100.1", "100.2", "100", "100.1"),
        perp(300_000, "100", "101", "99", "100"),
    ]
    quoted = {
        row.card_id: row
        for row in ledger(
            _arm(
                [
                    card(id="a", stop="50"),
                    card(id="future", created_at_ms=1, entry="100", stop="99.5"),
                    card(id="same", entry="100", stop="99.5"),
                    card(id="zero", entry="100", stop="100"),
                    card(id="flat", side="flat"),
                ],
                quote_bars,
                cost=ZERO,
            )
        )
    }
    assert quoted["future"].chase_r == Decimal(0)
    assert quoted["same"].chase_r == Decimal("0.2")
    assert quoted["zero"].chase_r is None
    assert quoted["flat"].fill is None and quoted["flat"].chase_r is None
    touched = _arm(
        [card()],
        [
            perp(0, "100", "101", "99", "100"),
            perp(300_000, "100", "140", "90", "140"),
            perp(600_000, "100", "200", "90", "180"),
        ],
        cost=ZERO,
    ).book[0]
    assert touched.exit_reason == "target" and touched.exit_ms == 600_000
    short_gap = _arm(
        [card(side="short", stop="120")],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "60", "70", "50", "65")],
        cost=ZERO,
    ).book[0]
    assert short_gap.exit_reason == "target_gap" and short_gap.exit_raw == Decimal(60)
    short_wick = _arm(
        [card(side="short", stop="110")],
        [perp(0, "100", "101", "99", "100"), perp(300_000, "100", "115", "99", "100")],
        cost=ZERO,
    ).book[0]
    assert short_wick.exit_reason == "stop" and short_wick.exit_raw == Decimal(110)
    short_held = _arm(
        [card(side="short", stop="120")],
        [perp(0, "100", "100", "90", "100")],
        cost=ZERO,
    ).book[0]
    assert short_held.mfe_r == Decimal("0.5") and short_held.mae_r == Decimal(0)
    window = grid(STEP * 2, at={STEP * 2: ("100", "200", "99", "180")})
    before = _arm([card()], window, funds=[funding(STEP - 1, "0.01")]).book[0]
    assert before.funding_unknown is True
    other_coin = _arm(
        [card()],
        grid(STEP, at={STEP: ("100", "200", "99", "180")}),
        funds=[funding(STEP, "0.01", symbol="ADAUSDT")],
    ).book[0]
    later_coin = _arm(
        [card()],
        grid(STEP, at={STEP: ("100", "200", "99", "180")}),
        funds=[funding(STEP, "0.01", symbol="ETHUSDT")],
    ).book[0]
    assert other_coin.funding_unknown is True and other_coin.funding_r == Decimal(0)
    assert later_coin.funding_unknown is True and later_coin.funding_r == Decimal(0)
    one_hour = _arm(
        [card()],
        [perp(0, "100", "101", "99", "100")],
        loaded=settings({"HERMES_SIM_FUNDING_INTERVAL_H": "1"}),
    )
    assert ledger(one_hour)[0].censored is True
    with pytest.raises(SimError, match="bad_price"):
        _arm([card()], [perp(0, "nope", "101", "99", "100")])


def test_a_drop_keeps_other_ids_and_an_empty_book_does_not_reserve() -> None:
    held = card(id="z", stop="90")
    other = card(id="m", symbol="ETHUSDT", stop="50")
    bars = [
        perp(0, "100", "101", "99", "100"),
        perp(300_000, "100", "101", "80", "100"),
        perp(0, "100", "101", "99", "100", symbol="ETHUSDT"),
        perp(300_000, "100", "101", "99", "100", symbol="ETHUSDT"),
    ]
    rows = {
        row.card_id: row
        for row in ledger(
            _arm(
                [held, other, card(id="m2", symbol="ETHUSDT", created_at_ms=600_000)],
                bars,
                cost=ZERO,
            )
        )
    }
    assert rows["z"].exit_ms == 600_000
    assert rows["m2"].status == "skipped_occupied"
    empty = {row.card_id: row for row in ledger(_arm([card(id="a"), card(id="b")], []))}
    assert empty["a"].status == "censored" and empty["a"].reasons == ("end_of_data",)
    assert empty["b"].status == "skipped_duplicate_symbol"
    entered = ledger(
        _arm(
            [card(created_at_ms=400_000)],
            [perp(0, "100", "101", "99", "100"), perp(600_000, "100", "101", "99", "100")],
            cost=ZERO,
        )
    )[0]
    assert entered.opened is True and entered.entry_ms == 600_000


def test_unknown_arm_interval_and_source_are_rejected() -> None:
    with pytest.raises(SimError, match="arm"):
        run_arm("9", [], perp=[], spot=[], funding=[], settings=settings())
    with pytest.raises(SimError, match="arm"):
        run_arm("A1", [], perp=[], spot=[], funding=[], settings=settings())
    with pytest.raises(SimError, match="interval"):
        _arm([card()], [perp(0, "100", "101", "99", "100", interval="8h")])
    with pytest.raises(SimError, match="price_source"):
        _arm([card()], [perp(0, "100", "101", "99", "100", source="z_venue")])
