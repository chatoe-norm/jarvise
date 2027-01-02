"""Adapter, display, and tap wiring for the Main evaluator headline."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from decimal import Decimal
from io import StringIO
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

from jarvise.jobs import configure_process_logging
from jarvise_assist.execute import PREVIEW_TTL_MS
from jarvise_assist.futures import FuturesPosition, SymbolFilters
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
    def __init__(self, symbol: str, side: str = "long") -> None:
        self.symbol = symbol
        self.side = side


SIGNED_READS = ("balance_rows", "leverage_bracket", "position_risk")
FLAT_SNAPSHOT = {"status": "flat", "positions": [], "truncated": False}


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
        raise_on: str | None = None,
        raise_message: str | None = None,
        key_safe: bool = True,
        balance_payload: object | None = None,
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
        self.raise_on = raise_on
        self.raise_message = raise_message
        self.key_safe = key_safe
        self.balance_payload = balance_payload
        self.calls: list[str] = []

    def _hit(self, name: str) -> None:
        self.calls.append(name)
        if self.raise_on_read or self.raise_on == name:
            raise RuntimeError(self.raise_message or name)

    def assert_key_safe(self) -> dict[str, Any]:
        self._hit("assert_key_safe")
        if not self.key_safe:
            raise RuntimeError("key unsafe")
        return {"ok_for_assist": True}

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

    def balance_rows(self) -> object:
        self._hit("balance_rows")
        if self.balance_payload is not None:
            return self.balance_payload
        return [
            {
                "asset": "USDT",
                "balance": str(self.available),
                "availableBalance": str(self.available),
            }
        ]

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


def _capture_assist_logs() -> tuple[StringIO, tuple[list[logging.Handler], int, bool]]:
    log = logging.getLogger("jarvise_assist")
    saved = (list(log.handlers), log.level, log.propagate)
    log.handlers.clear()
    stream = StringIO()
    configure_process_logging(stream=stream)
    return stream, saved


def _restore_assist_logs(saved: tuple[list[logging.Handler], int, bool]) -> None:
    log = logging.getLogger("jarvise_assist")
    for handler in list(log.handlers):
        log.removeHandler(handler)
        handler.close()
    handlers, level, propagate = saved
    for handler in handlers:
        log.addHandler(handler)
    log.setLevel(level)
    log.propagate = propagate


def _shadow_lines(stream: StringIO) -> list[str]:
    return [line for line in stream.getvalue().splitlines() if "evaluator_shadow " in line]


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
        "quick_snapshot": dict(FLAT_SNAPSHOT),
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
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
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
        "quick_snapshot": dict(FLAT_SNAPSHOT),
        "fixture": fixture,
    }


def test_golden_btcusdt_tap_headline(tmp_path: Path) -> None:
    card = _golden_card()
    fixture = card.pop("fixture")
    as_of = int(fixture["as_of_ms"])
    conn = open_review_db(tmp_path / "golden.db")
    stream, saved = _capture_assist_logs()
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
        text = review_signal_now(
            conn,
            "gold",
            now_ms=as_of,
            settings=reviewer_settings(),
            card=card,
            futures=futures,
        )
        shadow = _shadow_lines(stream)
    finally:
        conn.close()
        _restore_assist_logs(saved)

    lines = text.splitlines()
    assert lines[0].startswith("🔍 รีวิว BTCUSDT SHORT")
    assert "ยังไม่ควรเข้า" in lines[1]
    assert "ตลาดไม่มีเทรนด์ (ADX ต่ำ)" in lines[1]
    assert lines[2] == TRIAL
    assert DETAIL in lines
    assert "คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้" in text
    assert any(line.startswith("❌ ไม่ผ่าน") or line.startswith("✅ ผ่านครบ") or "✗" in line for line in lines)
    assert len(shadow) == 1
    message = shadow[0][shadow[0].index("{") :]
    payload = json.loads(message)
    assert set(payload) == SHADOW_KEYS
    assert payload["surface"] == "tap_signal"
    assert payload["verdict"] == VERDICT_NO_TRADE
    assert REASON_FLAT in payload["reasons"]
    assert futures.calls == [
        "assert_key_safe",
        "mark_price",
        "book_ticker",
        "symbol_filters",
        "balance_rows",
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
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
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


def _inputs_for(
    db: sqlite3.Connection,
    card: dict[str, Any],
    futures: FakeFutures,
) -> Any:
    bundle = build_review_bundle(card, reviewer_settings(), mode="main")
    return build_main_inputs(
        card=card,
        bundle=bundle,
        settings=reviewer_settings(),
        futures=futures,
        sizing={"qty": "1", "leverage": 1, "notional": "100"},
        now_ms=NOW_MS,
        conn=db,
    )


def test_tap_main_open_count_reads_active_universe_not_assist_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tap worker passes conn=None; membership must still come from the DB snapshot."""
    from jarvise_assist.main_universe import clear_main_assist_symbols_cache
    from jarvise_ingest.db import record_membership
    from jarvise_ingest.universe import PAPER_LIQUID

    monkeypatch.setenv("JARVISE_PAPER_UNIVERSE", PAPER_LIQUID)
    clear_main_assist_symbols_cache()
    conn = open_review_db(tmp_path / "tap-universe.db")
    try:
        insert_signal(conn, "card", sent_at_ms=NOW_MS, symbol="SOLUSDT")
        for symbol in ("LTCUSDT", "HYPEUSDT"):
            record_membership(
                conn,
                universe_id=PAPER_LIQUID,
                symbol=symbol,
                asset_class="crypto",
                listed_at=1_609_459_200_000,
            )
        card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
        futures = FakeFutures(
            mark=Decimal(str(card["entry"])),
            positions=[FakePosition("LTCUSDT"), FakePosition("HYPEUSDT")],
        )
        text = review_signal_now(
            conn,
            "card",
            now_ms=NOW_MS,
            settings=reviewer_settings(),
            card=card,
            futures=futures,
        )
        assert "เปิดไม้รวมครบ 2 แล้ว" in text
    finally:
        clear_main_assist_symbols_cache()
        conn.close()


def test_next_4h_close_and_main_open_count(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": {
            "status": "open",
            "truncated": False,
            "positions": [
                {"symbol": "ETHUSDT", "venue": "live", "intent_id": "qi-eth", "state": "OPEN", "side": "long"}
            ],
        },
    }
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("BTCUSDT"), FakePosition("ETHUSDT"), FakePosition("PAXGUSDT")],
    )
    inputs = _inputs_for(db, card, futures)
    assert inputs.next_4h_close_ms == (NOW_MS // H4_MS + 1) * H4_MS
    # Live Quick ETH is counted once. Main keeps BTC; PAXG is outside ASSIST_SYMBOLS.
    assert inputs.open_counts == {"quick": 1, "main": 1}
    last_4h = card["klines"]["symbol_4h"][-1][0] + H4_MS
    assert inputs.last_4h_close_ms == int(last_4h)


def test_position_risk_failure_keeps_verdict(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    futures = FakeFutures(mark=Decimal(str(card["entry"])), raise_on="position_risk")
    inputs = _inputs_for(db, card, futures)
    assert inputs.open_counts["main"] is None
    text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=card,
        futures=FakeFutures(mark=Decimal(str(card["entry"])), raise_on="position_risk"),
    )
    assert MISSING not in text
    assert TRIAL in text
    assert DETAIL in text


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        (None, None),
        ({"status": "unavailable", "positions": [], "truncated": False}, None),
        ({"status": "flat", "positions": [], "truncated": True}, None),
        ({"status": "flat", "positions": "bad", "truncated": False}, None),
        ({"status": "mystery", "positions": [], "truncated": False}, None),
        ({"status": "flat", "positions": [], "truncated": False}, 0),
        (
            {
                "status": "open",
                "truncated": False,
                "positions": [{"symbol": "ETHUSDT", "venue": "live", "intent_id": "qi-1"}],
            },
            None,
        ),
        (
            {
                "status": "open",
                "truncated": False,
                "positions": [
                    {
                        "symbol": "ETHUSDT",
                        "venue": "live",
                        "intent_id": "qi-1",
                        "state": "OPEN",
                        "side": "long",
                    }
                ],
            },
            1,
        ),
    ],
)
def test_quick_snapshot_status_boundaries(
    db: sqlite3.Connection, snapshot: dict[str, Any] | None, expected: int | None
) -> None:
    card = {**CARDS["P1"]}
    if snapshot is None:
        card.pop("quick_snapshot", None)
    else:
        card["quick_snapshot"] = snapshot
    positions = [FakePosition("ETHUSDT")] if expected == 1 else None
    inputs = _inputs_for(
        db,
        card,
        FakeFutures(mark=Decimal(str(card["entry"])), positions=positions),
    )
    assert inputs.open_counts["quick"] is expected


def test_manual_quick_registration_makes_counts_unavailable(db: sqlite3.Connection) -> None:
    db.execute(
        """
        INSERT INTO assist_quick_registration (
            id, symbol, side, planned_entry, planned_stop, qty,
            created_at_ms, expires_at_ms, status, updated_at_ms
        ) VALUES ('reg-eth', 'ETHUSDT', 'long', 1, 0.9, 1, ?, ?, 'open', ?)
        """,
        (NOW_MS, NOW_MS + 60_000, NOW_MS),
    )
    db.commit()
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("ETHUSDT"), FakePosition("BTCUSDT")],
    )
    inputs = _inputs_for(db, card, futures)
    assert inputs.open_counts == {"quick": 1, "main": 1}


def test_paper_quick_does_not_mix_with_live_main(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": {
            "status": "open",
            "truncated": False,
            "positions": [{"symbol": "ETHUSDT", "venue": "paper", "intent_id": "qi-paper"}],
        },
    }
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("ETHUSDT"), FakePosition("BTCUSDT")],
    )
    inputs = _inputs_for(db, card, futures)
    assert inputs.open_counts["quick"] is None
    assert inputs.open_counts["main"] == 2


def test_unsafe_key_skips_signed_account_reads(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    futures = FakeFutures(mark=Decimal(str(card["entry"])), key_safe=False)
    text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=card,
        futures=futures,
    )
    assert MISSING in text
    assert all(name not in futures.calls for name in SIGNED_READS)


@pytest.mark.parametrize(
    "payload",
    [
        [{"asset": "USDT", "balance": "10000"}],
        [{"asset": "USDT", "balance": "10000", "availableBalance": ""}],
        [{"asset": "USDT", "balance": "10000", "availableBalance": "nope"}],
        [{"asset": "USDT", "balance": "10000", "availableBalance": "NaN"}],
        [{"asset": "USDT", "balance": "10000", "availableBalance": "Infinity"}],
        [],
    ],
)
def test_strict_available_balance_fail_closed(db: sqlite3.Connection, payload: object) -> None:
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    futures = FakeFutures(mark=Decimal("112.05"), bid="111.95", ask="112.15", balance_payload=payload)
    inputs = _inputs_for(db, card, futures)
    assert inputs.available_balance is None
    text = review_signal_now(
        db,
        "card",
        now_ms=int(card["as_of_ms"]),
        settings=reviewer_settings(),
        card=card,
        futures=FakeFutures(
            mark=Decimal("112.05"),
            bid="111.95",
            ask="112.15",
            balance_payload=payload,
        ),
    )
    assert "⏳ limit แนะนำ:" not in text
    assert MISSING in text


def _live_quick_snapshot(*positions: dict[str, Any]) -> dict[str, Any]:
    return {"status": "open", "truncated": False, "positions": list(positions)}


def test_unfilled_quick_intent_does_not_trigger_combined_cap(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": _live_quick_snapshot(
            {
                "symbol": "ETHUSDT",
                "venue": "live",
                "intent_id": "qi-eth-claimed",
                "state": "CLAIMED",
            }
        ),
    }
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("BTCUSDT")],
    )
    inputs = _inputs_for(db, card, futures)
    assert inputs.open_counts == {"quick": 0, "main": 1}
    text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=card,
        futures=FakeFutures(
            mark=Decimal(str(card["entry"])),
            positions=[FakePosition("BTCUSDT")],
        ),
    )
    assert "เปิดไม้รวมครบ 2" not in text
    assert TRIAL in text
    assert DETAIL in text

    working = {
        **card,
        "quick_snapshot": _live_quick_snapshot(
            {
                "symbol": "ETHUSDT",
                "venue": "live",
                "intent_id": "qi-eth-limit",
                "state": "WORKING_LIMIT",
            }
        ),
    }
    working_inputs = _inputs_for(
        db,
        working,
        FakeFutures(mark=Decimal(str(card["entry"])), positions=[FakePosition("BTCUSDT")]),
    )
    assert working_inputs.open_counts == {"quick": 0, "main": 1}


def test_duplicate_quick_intents_never_count_two_positions(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": _live_quick_snapshot(
            {
                "symbol": "ETHUSDT",
                "venue": "live",
                "intent_id": "qi-eth-a",
                "state": "OPEN",
            },
            {
                "symbol": "ETHUSDT",
                "venue": "live",
                "intent_id": "qi-eth-b",
                "state": "PROTECTED",
            },
        ),
    }
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("ETHUSDT")],
    )
    inputs = _inputs_for(db, card, futures)
    assert inputs.open_counts["quick"] != 2
    assert inputs.open_counts["quick"] is None
    assert inputs.open_counts["main"] is None


def test_confirmed_main_btc_and_quick_eth_keeps_combined_cap(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": _live_quick_snapshot(
            {
                "symbol": "ETHUSDT",
                "venue": "live",
                "intent_id": "qi-eth-open",
                "state": "OPEN",
                "side": "long",
            }
        ),
    }
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("BTCUSDT"), FakePosition("ETHUSDT")],
    )
    inputs = _inputs_for(db, card, futures)
    assert inputs.open_counts == {"quick": 1, "main": 1}
    text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=card,
        futures=FakeFutures(
            mark=Decimal(str(card["entry"])),
            positions=[FakePosition("BTCUSDT"), FakePosition("ETHUSDT")],
        ),
    )
    assert "เปิดไม้รวมครบ 2" in text
    assert TRIAL in text
    assert DETAIL in text


def _exchange_position(symbol: str, side: str) -> FuturesPosition:
    long_side = side == "long"
    return FuturesPosition(
        symbol=symbol,
        position_side="LONG" if long_side else "SHORT",
        position_amt=Decimal("1") if long_side else Decimal("-1"),
        entry_price=Decimal("1"),
        mark_price=Decimal("1"),
    )


def test_confirmed_quick_paxg_counts_beside_main_btc(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": _live_quick_snapshot(
            {
                "symbol": "PAXGUSDT",
                "venue": "live",
                "intent_id": "qi-paxg",
                "state": "OPEN",
                "side": "long",
            }
        ),
    }
    positions = [_exchange_position("BTCUSDT", "long"), _exchange_position("PAXGUSDT", "long")]
    inputs = _inputs_for(db, card, FakeFutures(mark=Decimal(str(card["entry"])), positions=positions))
    assert inputs.open_counts == {"quick": 1, "main": 1}
    text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=card,
        futures=FakeFutures(mark=Decimal(str(card["entry"])), positions=positions),
    )
    assert "เปิดไม้รวมครบ 2" in text
    assert TRIAL in text
    assert DETAIL in text


def test_unrelated_paxg_stays_out_of_main(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    positions = [_exchange_position("BTCUSDT", "long"), _exchange_position("PAXGUSDT", "long")]
    inputs = _inputs_for(db, card, FakeFutures(mark=Decimal(str(card["entry"])), positions=positions))
    assert inputs.open_counts == {"quick": 0, "main": 1}


def test_quick_side_must_match_live_position(db: sqlite3.Connection) -> None:
    def counts(intent_side: str, *rows: FuturesPosition) -> dict[str, int | None]:
        card = {
            **CARDS["P1"],
            "quick_snapshot": _live_quick_snapshot(
                {
                    "symbol": "ETHUSDT",
                    "venue": "live",
                    "intent_id": "qi-eth",
                    "state": "OPEN",
                    "side": intent_side,
                }
            ),
        }
        return _inputs_for(
            db,
            card,
            FakeFutures(mark=Decimal(str(card["entry"])), positions=list(rows)),
        ).open_counts

    assert counts("long", _exchange_position("ETHUSDT", "long"))["quick"] == 1
    assert counts("short", _exchange_position("ETHUSDT", "short"))["quick"] == 1
    opposite = counts("long", _exchange_position("BTCUSDT", "long"), _exchange_position("ETHUSDT", "short"))
    assert opposite == {"quick": None, "main": None}
    ambiguous = counts(
        "long",
        _exchange_position("ETHUSDT", "long"),
        _exchange_position("ETHUSDT", "short"),
    )
    assert ambiguous == {"quick": None, "main": None}

    card = {
        **CARDS["P1"],
        "quick_snapshot": _live_quick_snapshot(
            {
                "symbol": "ETHUSDT",
                "venue": "live",
                "intent_id": "qi-eth",
                "state": "OPEN",
                "side": "long",
            }
        ),
    }
    text = review_signal_now(
        db,
        "card",
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        card=card,
        futures=FakeFutures(
            mark=Decimal(str(card["entry"])),
            positions=[_exchange_position("ETHUSDT", "short")],
        ),
    )
    assert "เปิดไม้รวมครบ 2" not in text
    assert "รีวิวไม่สำเร็จ" not in text
    assert TRIAL in text
    assert DETAIL in text
    assert "ตัวกรองทดลอง:" in text


def test_unfilled_quick_intent_does_not_exclude_main_same_symbol(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": _live_quick_snapshot(
            {
                "symbol": "ETHUSDT",
                "venue": "live",
                "intent_id": "qi-eth-claimed",
                "state": "CLAIMED",
            }
        ),
    }
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("ETHUSDT")],
    )
    inputs = _inputs_for(db, card, futures)
    assert inputs.open_counts["quick"] == 0
    assert inputs.open_counts["main"] == 1


@pytest.mark.parametrize("surface", ["rv", "ri"])
def test_analyzer_regime_error_keeps_verdict_and_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("no such table: analysis_output")

    monkeypatch.setattr("jarvise_review.evaluator_inputs.load_latest_analysis", boom)
    conn = open_review_db(tmp_path / f"regime-{surface}.db")
    stream, saved = _capture_assist_logs()
    try:
        insert_signal(conn, "card", sent_at_ms=NOW_MS, symbol="SOLUSDT")
        intent_id = insert_exec_intent(
            conn,
            kind="entry",
            symbol="SOLUSDT",
            side="long",
            preview={"entry": "100", "stop": "95", "target": "110", "qty": "1", "leverage": 2},
            created_at_ms=NOW_MS,
            expires_at_ms=NOW_MS + PREVIEW_TTL_MS,
        )
        card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
        futures = FakeFutures(mark=Decimal(str(card["entry"])))
        if surface == "rv":
            text = review_signal_now(
                conn,
                "card",
                now_ms=NOW_MS,
                settings=reviewer_settings(),
                card=card,
                futures=futures,
            )
        else:
            text = review_intent_now(
                conn,
                intent_id,
                now_ms=NOW_MS,
                settings=reviewer_settings(),
                card=card,
                futures=futures,
            )
        shadow = _shadow_lines(stream)
    finally:
        conn.close()
        _restore_assist_logs(saved)

    assert "รีวิวไม่สำเร็จ" not in text
    assert TRIAL in text
    assert DETAIL in text
    assert "ตัวกรองทดลอง:" in text
    assert MISSING not in text
    json_shadow = [line for line in shadow if "evaluator_shadow {" in line]
    assert len(json_shadow) == 1
    payload = json.loads(json_shadow[0][json_shadow[0].index("{") :])
    assert payload["analyzer_regime"] == "unavailable"
    assert payload["verdict"] is not None


def test_exchange_failure_logs_hide_signed_url(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    leak = (
        "GET https://fapi.binance.com/fapi/v2/balance?timestamp=1&signature=deadbeef "
        "X-MBX-APIKEY=secret-key BINANCE_API_KEY=secret-key"
    )
    futures = FakeFutures(raise_on_read=True, raise_message=leak)
    stream, saved = _capture_assist_logs()
    extra = StringIO()
    extra_handler = logging.StreamHandler(extra)
    watched = [
        logging.getLogger("jarvise_review.evaluator_inputs"),
        logging.getLogger("jarvise_review.tap"),
        logging.getLogger(),
    ]
    for log in watched:
        log.addHandler(extra_handler)
    try:
        text = review_signal_now(
            db,
            "card",
            now_ms=NOW_MS,
            settings=reviewer_settings(),
            card=card,
            futures=futures,
        )
        captured = stream.getvalue() + extra.getvalue()
    finally:
        for log in watched:
            log.removeHandler(extra_handler)
        extra_handler.close()
        _restore_assist_logs(saved)
    assert MISSING in text
    assert "signature=deadbeef" not in captured
    assert "secret-key" not in captured
    assert "BINANCE_API_KEY" not in captured
    assert "X-MBX-APIKEY" not in captured
    assert "fapi.binance.com" not in captured


def _tag_symbol(db: sqlite3.Connection, symbol: str) -> None:
    db.execute(
        """
        INSERT INTO assist_quick_registration (
            id, symbol, side, planned_entry, planned_stop, qty,
            created_at_ms, expires_at_ms, status, updated_at_ms
        ) VALUES (?, ?, 'long', 1, 0.9, 1, ?, ?, 'open', ?)
        """,
        (f"reg-{symbol.lower()}", symbol, NOW_MS, NOW_MS + 60_000, NOW_MS),
    )
    db.commit()


def test_flat_book_tagged_symbol_with_one_live_side_counts_as_quick(db: sqlite3.Connection) -> None:
    _tag_symbol(db, "ETHUSDT")
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    futures = FakeFutures(
        mark=Decimal(str(card["entry"])),
        positions=[FakePosition("ETHUSDT"), FakePosition("BTCUSDT")],
    )
    inputs = _inputs_for(db, card, futures)
    assert inputs.open_counts == {"quick": 1, "main": 1}


def test_flat_book_tagged_symbol_without_position_is_unavailable(db: sqlite3.Connection) -> None:
    _tag_symbol(db, "ETHUSDT")
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    inputs = _inputs_for(
        db,
        card,
        FakeFutures(mark=Decimal(str(card["entry"])), positions=[FakePosition("BTCUSDT")]),
    )
    assert inputs.open_counts["quick"] is None


def test_non_assist_symbol_without_quick_intent_stays_skipped(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    positions = [_exchange_position("BTCUSDT", "long"), _exchange_position("PAXGUSDT", "long")]
    inputs = _inputs_for(db, card, FakeFutures(mark=Decimal(str(card["entry"])), positions=positions))
    assert inputs.open_counts == {"quick": 0, "main": 1}


def test_unfilled_paxg_working_limit_counts_once(db: sqlite3.Connection) -> None:
    card = {
        **CARDS["P1"],
        "quick_snapshot": _live_quick_snapshot(
            {
                "symbol": "PAXGUSDT",
                "venue": "live",
                "intent_id": "qi-paxg-limit",
                "state": "WORKING_LIMIT",
                "side": "long",
            }
        ),
    }
    positions = [_exchange_position("BTCUSDT", "long"), _exchange_position("PAXGUSDT", "long")]
    inputs = _inputs_for(db, card, FakeFutures(mark=Decimal(str(card["entry"])), positions=positions))
    assert inputs.open_counts == {"quick": 0, "main": 2}


def test_missing_inputs_are_logged_by_name_only(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "quick_snapshot": dict(FLAT_SNAPSHOT)}
    stream, saved = _capture_assist_logs()
    try:
        review_signal_now(
            db,
            "card",
            now_ms=NOW_MS,
            settings=reviewer_settings(),
            card=card,
            futures=FakeFutures(mark=Decimal("0")),
        )
        shadow = _shadow_lines(stream)
    finally:
        _restore_assist_logs(saved)
    json_shadow = [line for line in shadow if "evaluator_shadow {" in line]
    assert len(json_shadow) == 1
    payload = json.loads(json_shadow[0][json_shadow[0].index("{") :])
    assert payload["reasons"] == ["missing_input"]
    assert payload["missing_inputs"] == ["mark_price"]
    assert all(isinstance(name, str) and name.isidentifier() for name in payload["missing_inputs"])
