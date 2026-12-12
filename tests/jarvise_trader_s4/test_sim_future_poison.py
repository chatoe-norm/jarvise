"""R6. Bars, cards, and outcomes after t do not change a decision before t."""

from __future__ import annotations

import ast
import inspect
import json
import logging
from pathlib import Path

import pytest
from tests.jarvise_trader_s4.sim_support import card, perp, settings, spot
from tests.jarvise_trader_s4.test_arms_parity import _library, _series_rows, _view
from tests.jarvise_trader_s4.test_baseline_v1_golden import OPEN_MS_START

from jarvise_trader.coin_trend_gates import FOUR_H_MS
from jarvise_trader.eval.outcomes import OUTCOMES_FILE, parse_outcomes_document, validate_outcomes_file
from jarvise_trader.eval.sim import TradeRecord, ledger, run_arm, run_pair

ROOT = Path(__file__).resolve().parents[2]
EVAL = ROOT / "src" / "jarvise_trader" / "eval"
DECISION = 14_400_000
EXIT_OPEN = DECISION + 300_000
T = EXIT_OPEN + 300_000
_BANNED = frozenset({"gross_r", "pnl_usdt", "sent_at_ms"})


def _bars(poison: bool) -> list[object]:
    future = ("102", "104", "101", "103") if poison else ("100", "101", "99", "100")
    return [
        perp(DECISION, "100", "101", "99", "100"),
        perp(EXIT_OPEN, "100", "150", "99", "140"),
        perp(T, *future),
    ]


def _cards(future_stop: str) -> list[object]:
    return [
        card(id="early", created_at_ms=DECISION),
        card(id="future", created_at_ms=T, stop=future_stop),
    ]


def _closed_spot() -> object:
    return spot(0, "100", "112", "99", "110")


def _forming() -> tuple[object, object]:
    return (
        spot(DECISION, "100", "120", "90", "95"),
        spot(DECISION, "40", "80", "40", "70", interval="1h"),
    )


def _early(rows: tuple[TradeRecord, ...]) -> tuple[TradeRecord, ...]:
    return tuple(row for row in rows if row.created_at_ms < T)


def _tally(rows: tuple[TradeRecord, ...]) -> tuple[int, int, int]:
    return (
        sum(not row.accepted for row in rows),
        sum(row.invalid_entry for row in rows),
        sum(row.missed_chase for row in rows),
    )


def _run(cards: list[object], bars: list[object], spot_rows: tuple[object, ...]) -> tuple[TradeRecord, ...]:
    result = run_arm("B", cards, perp=bars, spot=spot_rows, funding=(), settings=settings())
    return _early(result.unconstrained) + _early(result.book)


def _outcome_document(gross_r: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "rows": [
            {
                "id": "early",
                "status": "closed",
                "sent_at_ms": 1,
                "exit_at_ms": 2,
                "exit_px": "100",
                "exit_reason": "target",
                "gross_r": gross_r,
            }
        ],
    }


def test_future_rows_do_not_change_decisions_before_t(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    original = _run(_cards("50"), _bars(False), (_closed_spot(),))
    poisoned_bars = _run(_cards("50"), _bars(True), (_closed_spot(),))
    poisoned_cards = _run(_cards("10"), _bars(False), (_closed_spot(),))
    forming = _run(_cards("50"), _bars(False), (_closed_spot(), *_forming()))
    first = _outcome_document("1")
    second = _outcome_document("9")
    assert parse_outcomes_document(first)[0].gross_r == "1"
    assert parse_outcomes_document(second)[0].gross_r == "9"
    (tmp_path / OUTCOMES_FILE).write_text(json.dumps(second), encoding="ascii")
    assert validate_outcomes_file(tmp_path)[0].gross_r == "9"
    parameters = set(inspect.signature(run_arm).parameters) | set(inspect.signature(run_pair).parameters)
    assert "outcome" not in parameters and "outcomes" not in parameters
    after_outcomes = _run(_cards("50"), _bars(False), (_closed_spot(),))
    assert poisoned_bars == original
    assert poisoned_cards == original
    assert after_outcomes == original
    assert forming == original
    assert _tally(original) == _tally(poisoned_bars) == _tally(poisoned_cards) == _tally(forming)
    assert original and original[0].card_id == "early"
    assert not any(record.exc_info for record in caplog.records)
    assert "card failed" not in caplog.text
    assert "prior score failed" not in caplog.text


def test_book_ledger_ignores_bars_and_cards_after_t(caplog: pytest.LogCaptureFixture) -> None:
    """Passing, overlapping cards. Both arms. Skipped rows stay in the comparison."""
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.coin_trend_gates")
    rows = _series_rows(_library())["up_structure"]
    decision = OPEN_MS_START + len(rows) * FOUR_H_MS
    spots = []
    for symbol in ("BTCUSDT", "ETHUSDT"):
        spots.extend(_view(rows, symbol, decision + 1).bars)
    exit_open = decision + 300_000
    later = exit_open + 300_000
    cards = [
        card(id="btc", entry="200", stop="180", created_at_ms=decision, confidence="0.8"),
        card(id="btc-dup", entry="200", stop="180", created_at_ms=decision, confidence="0.7"),
        card(id="btc-during", entry="200", stop="180", created_at_ms=decision + 1, confidence="0.8"),
        card(
            id="eth",
            symbol="ETHUSDT",
            entry="200",
            stop="180",
            created_at_ms=decision + 1,
            confidence="0.6",
        ),
        card(id="future", created_at_ms=later, stop="50"),
    ]
    poisoned_cards = [
        *cards[:-1],
        card(id="future", created_at_ms=later, stop="10"),
    ]
    base = [
        perp(decision, "200", "201", "199", "200"),
        perp(exit_open, "250", "260", "249", "255"),
    ]
    poisoned_bars = [*base, perp(later, "400", "410", "390", "405")]
    clean_bars = [*base, perp(later, "200", "201", "199", "200")]

    def _prefix(
        arm_cards: list[object], bars: list[object]
    ) -> tuple[tuple[TradeRecord, ...], tuple[TradeRecord, ...]]:
        pair = run_pair(arm_cards, perp=bars, spot=spots, funding=(), settings=settings())
        return (
            tuple(row for row in ledger(pair[0]) if row.created_at_ms < later),
            tuple(row for row in ledger(pair[1]) if row.created_at_ms < later),
        )

    original = _prefix(cards, clean_bars)
    assert _prefix(cards, poisoned_bars) == original
    assert _prefix(poisoned_cards, clean_bars) == original
    arm_a, arm_b = original
    assert (
        {row.card_id for row in arm_a}
        == {row.card_id for row in arm_b}
        == {
            "btc",
            "btc-dup",
            "btc-during",
            "eth",
        }
    )
    assert any(row.status == "skipped_duplicate_symbol" for row in arm_b)
    assert any(row.status == "skipped_occupied" for row in arm_a)
    assert any(row.card_id == "btc" and row.opened for row in arm_b)
    assert not any(record.exc_info for record in caplog.records)


def test_sim_and_arms_do_not_swallow_exceptions_or_read_outcomes() -> None:
    for name in ("sim.py", "arms.py"):
        tree = ast.parse((EVAL / name).read_text(encoding="utf-8"))
        assert not any(isinstance(node, ast.ExceptHandler) for node in ast.walk(tree))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in _BANNED
            if isinstance(node, ast.Attribute):
                assert node.attr not in _BANNED
