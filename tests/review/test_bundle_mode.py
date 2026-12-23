"""Main vs Quick review rules are selected by explicit mode."""

from __future__ import annotations

from tests.review.support import cards_by_id, reviewer_settings

from jarvise_review.bundle import build_review_bundle

CARDS = cards_by_id("cards.json")


def test_default_mode_keeps_main_contract() -> None:
    built = build_review_bundle(CARDS["P1"], reviewer_settings())
    assert built["verdict"] == "pass"
    assert built["mode"] == "main"
    assert built["rules"]["trend_tf"] == "4h"
    assert built["rules"]["move_sl_to_be_at_r"] == 0.5
    assert built["rules"]["partial_closes"] is False
    assert "checks" in built
    assert built["gate_check"] == built["checks"]
    assert built["quick_snapshot"]["status"] == "unavailable"
    assert built["journal"] == []
    assert built["journal_status"] == "unavailable"


def test_unavailable_journal_is_distinct_from_empty_journal() -> None:
    missing = dict(CARDS["P1"], journal=[], journal_status="unavailable")
    empty = dict(CARDS["P1"], journal=[], journal_status="ok")
    assert build_review_bundle(missing, reviewer_settings())["journal_status"] == "unavailable"
    built = build_review_bundle(empty, reviewer_settings())
    assert built["journal"] == []
    assert built["journal_status"] == "ok"


def test_quick_mode_uses_quick_rules_and_min_r() -> None:
    card = dict(CARDS["P1"])
    card["mode"] = "quick"
    card["quick_snapshot"] = {"status": "flat", "positions": [], "orders": []}
    card["journal"] = [{"symbol": "BTCUSDT", "grade": "pass"}]
    card["gate_check"] = {"shadow": True}
    built = build_review_bundle(card, reviewer_settings(), mode="quick")
    assert built["mode"] == "quick"
    assert built["rules"]["entry"] == "15m_pullback_limit"
    assert built["rules"]["tp1_r"] == 1.0
    assert built["rules"]["tp1_close_pct"] == 50
    assert built["rules"]["tp2_r"] == 2.0
    assert built["checks"]["reachable_r"]["threshold"] == ">= 1.2"
    assert built["quick_snapshot"]["status"] == "flat"
    assert built["journal"][0]["grade"] == "pass"
    assert built["gate_check"] == {"shadow": True}
    main = build_review_bundle(CARDS["P1"], reviewer_settings(), mode="main")
    assert main["checks"]["reachable_r"]["threshold"] != built["checks"]["reachable_r"]["threshold"]
