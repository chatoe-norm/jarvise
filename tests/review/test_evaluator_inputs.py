"""Adapter, display, and tap wiring for the Main evaluator headline."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.review.support import (
    NOW_MS,
    cards_by_id,
    insert_signal,
    open_review_db,
    reviewer_settings,
)

from jarvise_assist.execute import PREVIEW_TTL_MS
from jarvise_assist.futures import SymbolFilters
from jarvise_assist.store import insert_exec_intent
from jarvise_review.bundle import build_review_bundle
from jarvise_review.evaluator import (
    REASON_FLAT,
    VERDICT_NO_TRADE,
    VERDICT_PASS_A,
    VERDICT_WAIT,
    EvaluatorResult,
)
from jarvise_review.evaluator_inputs import (
    MAIN_DISPLAY_GTD_TTL_MIN,
    build_main_inputs,
    evaluate_main_card,
    format_evaluator_lines,
    maintenance_rate_for_notional,
)
from jarvise_review.structure_gate import H4_MS
from jarvise_review.tap import review_intent_now, review_signal_now

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_FIXTURE = ROOT / "tests" / "review" / "fixtures" / "evaluator_btcusdt_20261220.json"
CARDS = cards_by_id("cards.json")
DETAIL = "— รายละเอียด 12 ข้อ —"
TRIAL = "ตัวกรองทดลอง — ยังไม่ล็อกการเข้าไม้"
MISSING = "🧪 ตัวกรองทดลอง: ประเมินไม่ได้ (อ่านข้อมูลไม่ครบ)"
SHADOW_KEYS = {
    "analyzer_regime",
    "display_reasons",
    "reasons",
    "ref_id",
    "room_state",
    "score_total",
    "side",
    "structure_state",
    "suggested_limit",
    "surface",
    "symbol",
    "verdict",
}


class FakePosition:
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol


class FakeFutures:
    def __init__(
        self,
        *,
        mark: Decimal = Decimal("100"),
        bid: str = "99.9",
        ask: str = "100.1",
        tick: str = "0.1",
        step: str = "0.001",
        min_qty: str = "0.001",
        min_notional: str = "5",
        available: Decimal = Decimal("10000"),
        brackets: list[dict[str, Any]] | None = None,
        positions: list[FakePosition] | None = None,
        raise_on_read: bool = False,
    ) -> None:
        self.mark = mark
        self.bid = bid
        self.ask = ask
        self.filters = SymbolFilters(
            step_size=Decimal(step),
            min_qty=Decimal(min_qty),
            min_notional=Decimal(min_notional),
            tick_size=Decimal(tick),
        )
        self.available = available
        self.brackets = brackets or [
            {
                "symbol": "BTCUSDT",
                "brackets": [
                    {
                        "bracket": 1,
                        "notionalFloor": 0,
                        "notionalCap": 1000000,
                        "maintMarginRatio": 0.004,
                    }
                ],
            }
        ]
        self.positions = positions or []
        self.raise_on_read = raise_on_read
        self.calls: list[str] = []

    def _hit(self, name: str) -> None:
        self.calls.append(name)
        if self.raise_on_read:
            raise RuntimeError(name)

    def mark_price(self, symbol: str) -> Decimal:
        self._hit("mark_price")
        return self.mark

    def book_ticker(self, symbol: str) -> dict[str, str]:
        self._hit("book_ticker")
        return {"bidPrice": self.bid, "askPrice": self.ask}

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        self._hit("symbol_filters")
        return self.filters

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        self._hit("usdt_wallet_and_available")
        return self.available, self.available

    def leverage_bracket(self, symbol: str) -> list[dict[str, Any]]:
        self._hit("leverage_bracket")
        rows = []
        for row in self.brackets:
            copied = dict(row)
            copied["symbol"] = symbol.upper()
            rows.append(copied)
        return rows

    def position_risk(self) -> list[FakePosition]:
        self._hit("position_risk")
        return list(self.positions)


def _brackets(*tiers: tuple[object, object, object]) -> list[dict[str, Any]]:
    return [
        {
            "symbol": "BTCUSDT",
            "brackets": [
                {"notionalFloor": floor, "notionalCap": cap, "maintMarginRatio": rate}
                for floor, cap, rate in tiers
            ],
        }
    ]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_review_db(tmp_path / "eval.db")
    try:
        insert_signal(conn, "card", sent_at_ms=NOW_MS, symbol="SOLUSDT")
        yield conn
    finally:
        conn.close()


def test_bracket_floor_inclusive_cap_exclusive() -> None:
    payload = _brackets((0, 1000, "0.004"), (1000, 5000, "0.01"))
    assert maintenance_rate_for_notional(payload, symbol="BTCUSDT", notional="0") == Decimal("0.004")
    assert maintenance_rate_for_notional(payload, symbol="BTCUSDT", notional="999.9") == Decimal("0.004")
    assert maintenance_rate_for_notional(payload, symbol="BTCUSDT", notional="1000") == Decimal("0.01")
    assert maintenance_rate_for_notional(payload, symbol="BTCUSDT", notional="5000") is None


def test_liq_fee_by_symbol_override_and_default(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": {"positions": []},
    }
    settings = reviewer_settings()
    bundle = build_review_bundle(card, settings, mode="main")
    futures = FakeFutures(mark=Decimal(str(card["entry"])))
    default_inputs = build_main_inputs(
        card=card,
        bundle=bundle,
        settings=settings,
        futures=futures,
        sizing={"qty": "1", "leverage": 1, "notional": "1"},
        now_ms=int(card["as_of_ms"]),
        conn=db,
    )
    assert default_inputs.liq_fee_rate == Decimal("0.0125")
    assert default_inputs.gtd_ttl_min == MAIN_DISPLAY_GTD_TTL_MIN

    override = reviewer_settings(ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL="SOLUSDT=0.02")
    override_inputs = build_main_inputs(
        card=card,
        bundle=bundle,
        settings=override,
        futures=FakeFutures(mark=Decimal(str(card["entry"]))),
        sizing={"qty": "1", "leverage": 1, "notional": "1"},
        now_ms=int(card["as_of_ms"]),
        conn=db,
    )
    assert override_inputs.liq_fee_rate == Decimal("0.02")
    other = build_main_inputs(
        card={**card, "symbol": "BTCUSDT"},
        bundle=bundle,
        settings=override,
        futures=FakeFutures(mark=Decimal(str(card["entry"]))),
        sizing={"qty": "1", "leverage": 1, "notional": "1"},
        now_ms=int(card["as_of_ms"]),
        conn=db,
    )
    assert other.liq_fee_rate == Decimal("0.0125")


def test_no_bracket_match_renders_cannot_evaluate(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": {"positions": []}}
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        brackets=_brackets((0, "0.5", "0.004")),
    )
    text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=card,
        futures=futures,
    )
    assert MISSING in text
    assert TRIAL in text
    assert DETAIL in text
    assert "คุณภาพ " not in text


def test_raising_client_keeps_bundle_lines(db: sqlite3.Connection) -> None:
    card = CARDS["P1"]
    settings = reviewer_settings()
    bundle = build_review_bundle(card, settings, mode="main")
    futures = FakeFutures(raise_on_read=True)
    text = review_signal_now(db, "card", now_ms=NOW_MS, settings=settings, card=card, futures=futures)
    assert MISSING in text
    assert TRIAL in text
    assert DETAIL in text
    if bundle["verdict"] == "pass":
        assert f"✅ ผ่านครบ {len(bundle['checks'])} ข้อ" in text
    elif bundle["verdict"] == "reject":
        assert "❌ ไม่ผ่าน" in text
    else:
        assert "⚠️ ประเมินไม่ได้:" in text
    assert text.endswith("คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้")


def _golden_card() -> dict[str, Any]:
    fixture = json.loads(GOLDEN_FIXTURE.read_text(encoding="utf-8"))
    return {
        "symbol": fixture["symbol"],
        "side": fixture["side"],
        "entry": fixture["entry"],
        "stop": fixture["stop"],
        "tp": fixture["target"],
        "as_of_ms": fixture["as_of_ms"],
        "mode": fixture["mode"],
        "account_snapshot": fixture["account_snapshot"],
        "klines": fixture["klines"],
        "quick_snapshot": {"positions": []},
        "fixture": fixture,
    }


def test_golden_btcusdt_tap_headline(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    card = _golden_card()
    fixture = card.pop("fixture")
    as_of = int(fixture["as_of_ms"])
    conn = open_review_db(tmp_path / "golden.db")
    try:
        conn.execute(
            """
            INSERT INTO assist_signal (
                id, symbol, side, entry, stop, target, qty, notional, leverage,
                loss_at_stop, created_at_ms, expires_at_ms, status, sent_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "gold",
                fixture["symbol"],
                fixture["side"],
                fixture["entry"],
                fixture["stop"],
                fixture["target"],
                float(fixture["qty"]),
                float(fixture["qty"]) * float(fixture["entry"]),
                int(fixture["leverage"]),
                1.0,
                as_of,
                as_of + 60_000,
                "sent",
                as_of,
            ),
        )
        conn.commit()
        futures = FakeFutures(
            mark=Decimal(str(fixture["entry"])),
            bid=str(Decimal(str(fixture["entry"])) - Decimal("0.1")),
            ask=str(Decimal(str(fixture["entry"])) + Decimal("0.1")),
        )
        with caplog.at_level(logging.INFO):
            text = review_signal_now(
                conn,
                "gold",
                now_ms=as_of,
                settings=reviewer_settings(),
                card=card,
                futures=futures,
            )
    finally:
        conn.close()

    lines = text.splitlines()
    assert lines[0].startswith("🔍 รีวิว BTCUSDT SHORT")
    assert "ยังไม่ควรเข้า" in lines[1]
    assert "ตลาดไม่มีเทรนด์ (ADX ต่ำ)" in lines[1]
    assert lines[2] == TRIAL
    assert DETAIL in lines
    assert "คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้" in text
    assert any(line.startswith("❌ ไม่ผ่าน") or line.startswith("✅ ผ่านครบ") or "✗" in line for line in lines)
    shadow = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("evaluator_shadow ")
    ]
    assert len(shadow) == 1
    payload = json.loads(shadow[0].removeprefix("evaluator_shadow "))
    assert set(payload) == SHADOW_KEYS
    assert payload["surface"] == "tap_signal"
    assert payload["verdict"] == VERDICT_NO_TRADE
    assert REASON_FLAT in payload["reasons"]
    assert futures.calls == [
        "mark_price",
        "book_ticker",
        "symbol_filters",
        "usdt_wallet_and_available",
        "leverage_bracket",
        "position_risk",
    ]


def _result(**overrides: object) -> EvaluatorResult:
    values: dict[str, object] = dict(
        mode="main",
        verdict=VERDICT_WAIT,
        reasons=("mark_chase",),
        score={"trend": 20.0, "structure": 20.0, "location": 10.0, "payoff": 10.0, "total": 60.0},
        structure_state="aligned",
        analyzer_regime="trend_up",
        room_state="room_r",
        suggested_limit={
            "entry": Decimal("100.5"),
            "stop": Decimal("95"),
            "target": Decimal("110"),
            "expiry_ms": NOW_MS + 60 * 60_000,
        },
        display_reasons=(),
    )
    values.update(overrides)
    return EvaluatorResult(**values)  # type: ignore[arg-type]


def test_wait_and_pass_format_lines() -> None:
    wait_lines = format_evaluator_lines(_result(), now_ms=NOW_MS)
    assert wait_lines[0].startswith("⏳ ตัวกรองทดลอง: รอราคา limit")
    assert wait_lines[1] == TRIAL
    assert wait_lines[2].startswith("⏳ limit แนะนำ: เข้า ")
    assert "หมดอายุ " in wait_lines[2] and wait_lines[2].endswith(" ICT")
    assert wait_lines[3] == "คุณภาพ 60/100"

    pass_lines = format_evaluator_lines(
        _result(verdict=VERDICT_PASS_A, reasons=(), suggested_limit=None),
        now_ms=NOW_MS,
    )
    assert pass_lines[0] == "✅ ตัวกรองทดลอง: ผ่าน (เกรด A)"
    assert all(not line.startswith("⏳ limit แนะนำ:") for line in pass_lines)


def test_wait_and_pass_tap_lines(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    wait = _result()
    monkeypatch.setattr("jarvise_review.tap.evaluate_main_card", lambda **_kwargs: wait)
    wait_text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=CARDS["P1"],
        futures=FakeFutures(),
    )
    assert "⏳ limit แนะนำ:" in wait_text
    assert "หมดอายุ " in wait_text and " ICT" in wait_text

    passed = _result(verdict=VERDICT_PASS_A, reasons=(), suggested_limit=None)
    monkeypatch.setattr("jarvise_review.tap.evaluate_main_card", lambda **_kwargs: passed)
    pass_text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=CARDS["P1"],
        futures=FakeFutures(),
    )
    assert "✅ ตัวกรองทดลอง: ผ่าน (เกรด A)" in pass_text
    assert "⏳ limit แนะนำ:" not in pass_text


def test_expired_taps_never_read_exchange(db: sqlite3.Connection) -> None:
    futures = FakeFutures()
    text = review_signal_now(db, "card", now_ms=NOW_MS + 60_001, futures=futures)
    assert text == "การ์ดนี้หมดอายุแล้ว — กด 🔎 coin trend เพื่อคิดราคาใหม่"
    assert futures.calls == []

    intent_id = insert_exec_intent(
        db,
        kind="entry",
        symbol="SOLUSDT",
        side="long",
        preview={"entry": "100", "stop": "95", "target": "110", "qty": "1", "leverage": 2},
        created_at_ms=NOW_MS,
        expires_at_ms=NOW_MS + PREVIEW_TTL_MS,
    )
    expired = review_intent_now(
        db,
        intent_id,
        now_ms=NOW_MS + PREVIEW_TTL_MS + 1,
        futures=futures,
    )
    assert expired == "ตัวอย่างไม้นี้หมดอายุแล้ว — กด 🔎 coin trend เพื่อคิดราคาใหม่"
    assert futures.calls == []


def test_evaluate_main_card_never_raises(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": {"positions": []}}
    bundle = build_review_bundle(card, reviewer_settings(), mode="main")
    assert (
        evaluate_main_card(
            card=card,
            bundle=bundle,
            settings=reviewer_settings(),
            futures=FakeFutures(raise_on_read=True),
            sizing={"qty": "1", "leverage": 1, "notional": "1"},
            now_ms=NOW_MS,
            conn=db,
        )
        is None
    )


def test_next_4h_close_and_main_open_count(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": {"positions": [{"symbol": "ETHUSDT"}]}}
    bundle = build_review_bundle(CARDS["P1"], reviewer_settings(), mode="main")
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("BTCUSDT"), FakePosition("ETHUSDT"), FakePosition("PAXGUSDT")],
    )
    inputs = build_main_inputs(
        card=card,
        bundle=bundle,
        settings=reviewer_settings(),
        futures=futures,
        sizing={"qty": "1", "leverage": 1, "notional": "100"},
        now_ms=NOW_MS,
        conn=db,
    )
    assert inputs.next_4h_close_ms == (NOW_MS // H4_MS + 1) * H4_MS
    # Snapshot counts Quick rows. Main count follows admission: ASSIST_SYMBOLS minus quick_symbols(conn).
    assert inputs.open_counts == {"quick": 1, "main": 2}
    last_4h = card["klines"]["symbol_4h"][-1][0] + H4_MS
    assert inputs.last_4h_close_ms == int(last_4h)
