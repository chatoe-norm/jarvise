"""Arm B matches evaluate_cards. B's accepts are a subset of A's."""

from __future__ import annotations

import logging
from dataclasses import replace

import pytest
from tests.jarvise_trader_s4.sim_support import card, settings, spot
from tests.jarvise_trader_s4.test_baseline_v1_golden import (
    FIXTURES,
    OPEN_MS_START,
    _cards,
    _case_paths,
    _load_json,
    _opens,
    _series_rows,
    _settings,
)

from jarvise_trader.coin_trend_gates import (
    FOUR_H_MS,
    OhlcBars,
    TrendCard,
    bar_limit,
    evaluate_cards,
    gate_config,
)
from jarvise_trader.eval.arms import (
    ArmBookView,
    ArmInput,
    decide_a,
    decide_b,
    decide_b_batch,
    point_in_time,
    score_prior,
)
from jarvise_trader.eval.cards import format_stored_number
from jarvise_trader.eval.sim import b_subset_of_a, run_arm, run_pair


def _library() -> dict[str, object]:
    return _load_json(FIXTURES / "series.json")


def _view(rows: list[list[float]], symbol: str, decision_ts: int):
    bars = []
    for index, row in enumerate(rows):
        high, low, close = (float(item) for item in row)
        opened = close
        bars.append(
            spot(
                OPEN_MS_START + index * FOUR_H_MS,
                format_stored_number(opened),
                format_stored_number(high),
                format_stored_number(low),
                format_stored_number(close),
                symbol=symbol,
            )
        )
    return point_in_time(bars, decision_ts=decision_ts)


def _no_gate_exception(caplog: pytest.LogCaptureFixture) -> None:
    assert not any(record.exc_info for record in caplog.records)
    assert "card failed" not in caplog.text
    assert "prior score failed" not in caplog.text


def test_arm_b_matches_evaluate_cards_on_baseline_v1(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    library = _library()
    series = _series_rows(library)
    skipped: list[str] = []
    for path in _case_paths():
        raw = _load_json(path)
        rows = raw["cards"]
        assert isinstance(rows, list)
        if any(not isinstance(item.get("side"), str) for item in rows if isinstance(item, dict)):
            skipped.append(str(raw["id"]))
            continue
        loaded = _settings(raw)
        opens = _opens(raw)
        stamps = [
            OPEN_MS_START + len(series[str(item["series"])]) * FOUR_H_MS
            for item in rows
            if isinstance(item, dict)
        ]
        decision_ts = max(stamps)
        book = ArmBookView(
            tuple((symbol, side, f"open-{index}", None) for index, (symbol, side) in enumerate(opens)),
            decision_ts,
        )
        items: list[ArmInput] = []
        for index, item in enumerate(rows):
            assert isinstance(item, dict)
            name = str(item["series"])
            symbol = str(item["symbol"])
            side = str(item["side"])
            view = _view(series[name], symbol, decision_ts)
            current = card(
                id=f"c{index}",
                symbol=symbol,
                side=side,
                entry=format_stored_number(item["entry"]),
                stop=format_stored_number(item["stop"]),
                leverage=int(item["leverage"]),
                created_at_ms=decision_ts,
                expires_at_ms=decision_ts + 1,
                confidence=format_stored_number(item["confidence"]),
            )
            prior = None
            prior_score = None
            if item.get("prior_stop") is not None:
                prior = card(
                    id=f"c{index}-prior",
                    symbol=symbol,
                    side=side,
                    entry=format_stored_number(item["entry"]),
                    stop=format_stored_number(item["prior_stop"]),
                    leverage=int(
                        item["leverage"] if item.get("prior_leverage") is None else item["prior_leverage"]
                    ),
                    created_at_ms=decision_ts - 1,
                    expires_at_ms=decision_ts,
                    confidence=format_stored_number(item["confidence"]),
                )
                if item.get("prior_score") is not None:
                    prior_score = float(item["prior_score"])
            items.append(ArmInput(view, current, prior, prior_score))
        direct_cards = []
        for trend, item in zip(_cards(raw, library), items, strict=True):
            if item.prior is None:
                direct_cards.append(trend)
                continue
            derived = score_prior(item.view, item.prior, loaded)
            direct_cards.append(replace(trend, prior_score=derived))
        direct = evaluate_cards(tuple(direct_cards), loaded, opens)
        decided = decide_b_batch(items, book, settings=loaded)
        assert len(decided) == len(direct)
        for verdict, decision in zip(direct, decided, strict=True):
            assert decision.gate is not None
            assert decision.accept is verdict.passed
            assert decision.gate.passed is verdict.passed
            assert decision.gate.codes == verdict.codes
            assert decision.gate.gated_leverage == verdict.gated_leverage
            assert round(float(decision.gate.gated_stop), 6) == round(verdict.gated_stop, 6)
            assert round(float(decision.gate.score), 6) == round(verdict.score, 6)
            assert round(float(decision.stop), 6) == round(verdict.gated_stop, 6)
    assert skipped == ["bad_card"]
    _no_gate_exception(caplog)


def test_runner_supplies_the_prior_score_from_the_earlier_card() -> None:
    library = _library()
    rows = _series_rows(library)["up_structure"]
    decision_ts = OPEN_MS_START + len(rows) * FOUR_H_MS
    view = _view(rows, "BTCUSDT", decision_ts)
    early = card(
        id="early",
        entry="200",
        stop="170",
        leverage=4,
        created_at_ms=OPEN_MS_START,
        expires_at_ms=OPEN_MS_START + 1,
    )
    late = card(
        id="late",
        entry="200",
        stop="190",
        leverage=2,
        created_at_ms=decision_ts,
        expires_at_ms=decision_ts + 1,
    )
    result = run_arm("B", [early, late], perp=[], spot=view.bars, funding=(), settings=settings())
    early_row = next(row for row in result.unconstrained if row.card_id == "early")
    chosen = next(row for row in result.unconstrained if row.card_id == "late")
    assert early_row.decision.gate is not None
    assert "insufficient_bars" in early_row.decision.gate.codes
    assert chosen.decision.gate is not None
    assert "reprice_keep_original" in chosen.decision.gate.codes
    assert round(float(chosen.decision.stop), 6) == 170.0


def test_b_accepts_are_a_subset_of_a_and_books_do_not_share_occupancy() -> None:
    library = _library()
    rows = _series_rows(library)["up_structure"]
    decision_ts = OPEN_MS_START + len(rows) * FOUR_H_MS
    view = _view(rows, "BTCUSDT", decision_ts)
    passing = card(
        id="btc",
        entry="200",
        stop="180",
        created_at_ms=decision_ts,
        expires_at_ms=decision_ts + 1,
        confidence="0.8",
    )
    bare = card(id="eth", symbol="ETHUSDT", created_at_ms=decision_ts, expires_at_ms=decision_ts + 1)
    pair = run_pair([passing, bare], perp=[], spot=view.bars, funding=(), settings=settings())
    assert b_subset_of_a(*pair) is True
    accepted_a = {row.card_id for row in pair[0].unconstrained if row.accepted}
    accepted_b = {row.card_id for row in pair[1].unconstrained if row.accepted}
    assert accepted_b <= accepted_a
    assert "btc" in accepted_b
    assert "eth" in accepted_a and "eth" not in accepted_b


def test_unknown_confidence_does_not_change_gate_codes() -> None:
    library = _library()
    rows = _series_rows(library)["up_structure"]
    decision_ts = OPEN_MS_START + len(rows) * FOUR_H_MS
    view = _view(rows, "BTCUSDT", decision_ts)
    known = card(entry="200", stop="180", created_at_ms=decision_ts, confidence="0.8")
    unknown = card(
        id="unk",
        entry="200",
        stop="180",
        created_at_ms=decision_ts,
        confidence="confidence_unknown",
    )
    book = ArmBookView((), decision_ts)
    loaded = settings()
    left = decide_b(view, known, None, book, settings=loaded)
    right = decide_b(view, unknown, None, book, settings=loaded)
    assert left.gate is not None and right.gate is not None
    assert left.gate.codes == right.gate.codes
    assert left.accept is right.accept
    assert "confidence_unknown" in right.reasons
    assert "confidence_unknown" not in left.gate.codes
    accepted = decide_a(point_in_time((), decision_ts=decision_ts), known, None, book, settings=loaded)
    assert accepted.accept is True
    assert accepted.stop == known.stop


def _ohlc(rows: list[tuple[int, float, float, float]]) -> OhlcBars:
    return OhlcBars(
        high=tuple(high for _open, high, _low, _close in rows),
        low=tuple(low for _open, _high, low, _close in rows),
        close=tuple(close for _open, _high, _low, close in rows),
        open_ms=tuple(opened for opened, _high, _low, _close in rows),
    )


def test_run_arm_matches_the_production_window_not_the_full_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Prepended bars change a full-history score and not the last ``bar_limit`` bars."""
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    library = _library()
    rows = _series_rows(library)["up_structure"]
    extra = rows[:40]
    loaded = settings()
    limit = bar_limit(gate_config(loaded))
    start = OPEN_MS_START - len(extra) * FOUR_H_MS
    series: list[tuple[int, float, float, float]] = []
    for index, item in enumerate(extra + rows):
        high, low, close = (float(part) for part in item)
        series.append((start + index * FOUR_H_MS, high, low, close))
    decision = series[-1][0] + FOUR_H_MS
    bars = [
        spot(
            opened,
            format_stored_number(close),
            format_stored_number(high),
            format_stored_number(low),
            format_stored_number(close),
        )
        for opened, high, low, close in series
    ]
    early_ts = series[0][0]
    early = card(
        id="early",
        entry="200",
        stop="170",
        leverage=4,
        created_at_ms=early_ts,
        expires_at_ms=early_ts + 1,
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
    result = run_arm("B", [early, current], perp=[], spot=bars, funding=(), settings=loaded)
    by_id = {row.card_id: row for row in result.unconstrained}
    assert by_id["early"].decision.gate is not None
    assert "insufficient_bars" in by_id["early"].decision.gate.codes
    gate = by_id["late"].decision.gate
    assert gate is not None
    closed = [item for item in series if item[0] + FOUR_H_MS <= decision]
    assert len(closed) > limit

    def _score(chunk: list[tuple[int, float, float, float]], prior: float | None):
        return evaluate_cards(
            (
                TrendCard(
                    "BTCUSDT",
                    "long",
                    200.0,
                    190.0,
                    2,
                    0.8,
                    _ohlc(chunk),
                    prior_stop=170.0,
                    prior_leverage=4,
                    prior_score=prior,
                ),
            ),
            loaded,
        )[0]

    window = _score(closed[-limit:], None)
    whole = _score(closed, None)
    zero = _score(closed[-limit:], 0.0)
    assert gate.score == format_stored_number(window.score)
    assert gate.score != format_stored_number(whole.score)
    assert gate.codes == window.codes
    assert "reprice_keep_original" in gate.codes
    assert "reprice_allowed" in zero.codes
    assert round(float(by_id["late"].decision.stop), 6) == 170.0
    assert round(zero.gated_stop, 6) == 190.0
    _no_gate_exception(caplog)
