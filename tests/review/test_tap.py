from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from tests.review.support import (
    NOW_MS,
    cards_by_id,
    insert_signal,
    open_review_db,
    reviewer_settings,
    signal_bytes,
)
from tests.review.test_evaluator_inputs import DETAIL, MISSING, TRIAL, FakeFutures

from jarvise_assist.execute import PREVIEW_TTL_MS
from jarvise_assist.listen import process_update
from jarvise_assist.store import insert_exec_intent
from jarvise_ingest.http import DEFAULT_TIMEOUT_S
from jarvise_review import tap
from jarvise_review.bundle import build_review_bundle
from jarvise_review.job import card_from_signal
from jarvise_review.message import PASS_LINE_TH

CARDS = cards_by_id("cards.json")


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_review_db(tmp_path / "tap.db")
    try:
        insert_signal(conn, "card", sent_at_ms=NOW_MS, symbol="SOLUSDT")
        yield conn
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _no_network_futures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tap, "build_futures_client", lambda **_kwargs: FakeFutures())


def test_worker_httpx_timeout_matches_default(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def factory(**kwargs: Any) -> FakeFutures:
        captured["client"] = kwargs.get("client")
        return FakeFutures()

    monkeypatch.setattr(tap, "build_futures_client", factory)
    tap.review_signal_now(db, "card", now_ms=NOW_MS, card=CARDS["P1"])
    client = captured["client"]
    assert client is not None
    assert client.timeout.read == DEFAULT_TIMEOUT_S


def test_pass_card_lists_no_failures(db: sqlite3.Connection) -> None:
    text = tap.review_signal_now(db, "card", now_ms=NOW_MS, card=CARDS["P1"])
    assert text.startswith("🔍 รีวิว SOLUSDT LONG  · ตรวจตอน 07:00 ICT\n")
    assert TRIAL in text
    assert DETAIL in text
    assert "✅ ผ่านครบ" in text
    assert PASS_LINE_TH in text
    assert "✗" not in text


def test_reject_card_lists_each_failing_check_with_threshold(db: sqlite3.Connection) -> None:
    card = CARDS["R1"]
    settings = reviewer_settings()
    bundle = build_review_bundle(card, settings)
    text = tap.review_signal_now(db, "card", now_ms=NOW_MS, settings=settings, card=card)
    labels = {
        "adx_rising": "ADX กำลังเพิ่ม",
        "not_mid_range": "ไม่อยู่กลางกรอบ",
        "opposing_zone_distance": "ห่างแนวฝั่งตรงข้ามพอ",
        "reachable_r": "ที่ว่างก่อนชนแนว (R)",
        "btc_check": "BTC ไม่กดดัน",
    }
    failures = [line for line in text.splitlines() if line.startswith("✗")]
    assert "❌ ไม่ผ่าน 5 จาก" in text
    for line, key in zip(failures, bundle["failing"], strict=True):
        assert line.startswith(f"✗ {labels[key]}: ")
        assert line.endswith(f"(ต้อง {bundle['checks'][key]['threshold']})")
    assert TRIAL in text
    assert DETAIL in text
    assert text.endswith("คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้")
    assert PASS_LINE_TH not in text
    assert "✗ ที่ว่างก่อนชนแนว (R): -0.05 ชิดแนวแล้ว · แนว 0.04769 (ต้อง >= 1.5)" in text


def test_r2_reachable_r_line_shows_room_and_edge(db: sqlite3.Connection) -> None:
    card = CARDS["R2"]
    settings = reviewer_settings()
    text = tap.review_signal_now(db, "card", now_ms=NOW_MS, settings=settings, card=card)
    assert "✗ ที่ว่างก่อนชนแนว (R): 1.30 · แนว 444.54 (ต้อง >= 1.5)" in text


def test_display_room_floors_and_formats_edge() -> None:
    assert tap._display_room(1.4967, None) == "1.49"
    assert tap._display_room(None, None) == "n/a"
    assert tap._display_room(0.004, 100.0) == "0.00 · แนว 100"


def test_cannot_assess_never_says_pass(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "klines": {}}
    text = tap.review_signal_now(db, "card", now_ms=NOW_MS, card=card)
    assert "⚠️ ประเมินไม่ได้: " + ", ".join(build_review_bundle(card)["missing"]) in text
    assert "✅" not in text and PASS_LINE_TH not in text


def test_expired_signal_short_circuits(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tap, "build_review_bundle", Mock(side_effect=AssertionError))
    text = tap.review_signal_now(db, "card", now_ms=NOW_MS + 60_001)
    assert text == "การ์ดนี้หมดอายุแล้ว — กด 🔎 coin trend เพื่อคิดราคาใหม่"


def test_unknown_signal(db: sqlite3.Connection) -> None:
    assert tap.review_signal_now(db, "unknown", now_ms=NOW_MS) == "ไม่พบสัญญาณ"


def test_hermes_line_only_when_finished(db: sqlite3.Connection) -> None:
    def review() -> str:
        return tap.review_signal_now(db, "card", now_ms=NOW_MS + 60_000, card=CARDS["P1"])

    assert "Hermes" not in review()
    db.execute(
        """INSERT INTO hermes_review (signal_id, claim_id, status, created_at_ms, claimed_at_ms)
           VALUES ('card', 'test', 'claimed', ?, ?)""",
        (NOW_MS, NOW_MS),
    )
    assert "Hermes" not in review()
    db.execute("UPDATE hermes_review SET status='finished', verdict='reject' WHERE signal_id='card'")
    assert "Hermes ตอนส่งการ์ด 07:00: reject" in review()


def test_tap_writes_nothing(db: sqlite3.Connection) -> None:
    signals = signal_bytes(db)
    reviews = db.execute("SELECT * FROM hermes_review").fetchall()
    changes = db.total_changes
    db.execute("PRAGMA query_only = ON")
    assert "⚠️ ประเมินไม่ได้" in tap.review_signal_now(db, "card", now_ms=NOW_MS)
    assert signal_bytes(db) == signals
    assert db.execute("SELECT * FROM hermes_review").fetchall() == reviews
    assert db.total_changes == changes


def test_card_from_signal_as_of_override(db: sqlite3.Connection) -> None:
    row = dict(db.execute("SELECT * FROM assist_signal WHERE id='card'").fetchone())
    settings = reviewer_settings()
    now = NOW_MS + 30_000
    assert card_from_signal(db, row, settings, now_ms=now)["as_of_ms"] == NOW_MS
    assert card_from_signal(db, row, settings, now_ms=now, as_of_ms=now)["as_of_ms"] == now


@pytest.fixture
def intent_db(db: sqlite3.Connection) -> tuple[sqlite3.Connection, dict[str, str]]:
    intents = {
        kind: insert_exec_intent(
            db,
            kind=kind,
            symbol="SOLUSDT",
            side="long",
            preview={"entry": "100", "stop": "95", "target": "110"} if kind == "entry" else {},
            created_at_ms=NOW_MS,
            expires_at_ms=NOW_MS + PREVIEW_TTL_MS,
        )
        for kind in ("entry", "exit")
    }
    db.execute("PRAGMA query_only = ON")
    db.set_authorizer(
        lambda action, table, *_: (
            sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ and table == "hermes_review"
            else sqlite3.SQLITE_OK
        )
    )
    return db, intents


@pytest.mark.parametrize(
    ("card_id", "verdict"),
    [("P1", "✅ ผ่านครบ"), ("R1", "❌ ไม่ผ่าน"), (None, "⚠️ ประเมินไม่ได้")],
)
def test_review_intent_verdict(
    intent_db: tuple[sqlite3.Connection, dict[str, str]], card_id: str | None, verdict: str
) -> None:
    conn, intents = intent_db
    changes = conn.total_changes
    text = tap.review_intent_now(
        conn,
        intents["entry"],
        now_ms=NOW_MS + PREVIEW_TTL_MS,
        settings=reviewer_settings(),
        card=CARDS[card_id] if card_id else None,
    )
    symbol, side = ("DOGEUSDT", "SHORT") if card_id == "R1" else ("SOLUSDT", "LONG")
    assert text.startswith(f"🔍 รีวิว {symbol} {side}  · ตรวจตอน 07:02 ICT\n")
    assert TRIAL in text
    assert DETAIL in text
    assert verdict in text
    assert (PASS_LINE_TH in text) == (card_id == "P1")
    assert text.endswith("คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้")
    assert conn.total_changes == changes


def test_review_intent_builds_card_from_frozen_levels_at_tap_time(
    intent_db: tuple[sqlite3.Connection, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, intents = intent_db
    settings = reviewer_settings()
    now = NOW_MS + 30_000
    builder = Mock(return_value=CARDS["P1"])
    monkeypatch.setattr(tap, "card_from_signal", builder)
    changes = conn.total_changes

    tap.review_intent_now(conn, intents["entry"], now_ms=now, settings=settings)

    builder.assert_called_once_with(
        conn,
        {
            "symbol": "SOLUSDT",
            "side": "long",
            "entry": "100",
            "stop": "95",
            "target": "110",
            "sent_at_ms": NOW_MS,
        },
        settings,
        now_ms=now,
        as_of_ms=now,
        mode="main",
    )
    assert conn.total_changes == changes


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("missing", "ไม่พบไม้นี้"),
        ("exit", "ไม่พบไม้นี้"),
        ("entry", "ตัวอย่างไม้นี้หมดอายุแล้ว — กด 🔎 coin trend เพื่อคิดราคาใหม่"),
    ],
)
def test_review_intent_short_circuits(
    intent_db: tuple[sqlite3.Connection, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    expected: str,
) -> None:
    conn, intents = intent_db
    builder = Mock(side_effect=AssertionError)
    monkeypatch.setattr(tap, "card_from_signal", builder)
    changes = conn.total_changes
    now = NOW_MS + (PREVIEW_TTL_MS + 1 if kind == "entry" else 0)
    assert tap.review_intent_now(conn, intents.get(kind, kind), now_ms=now) == expected
    builder.assert_not_called()
    assert conn.total_changes == changes


def test_card_from_signal_keeps_unknown_mixed_and_source_truncation(db: sqlite3.Connection) -> None:
    db.execute(
        """
        INSERT INTO assist_quick_intent
        (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
        VALUES ('qi-review', 'paper', 'fp', 'SOLUSDT', 'scan', 'OPEN', 0, ?)
        """,
        (NOW_MS,),
    )
    db.execute(
        """
        INSERT INTO assist_quick_intent_plan
        (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
         planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
        VALUES ('qi-review', 'paper', 'fp', 'SOLUSDT', 'long', '0.01', '10', '20', 1, '1', 1, ?)
        """,
        (NOW_MS,),
    )
    db.execute(
        """
        INSERT INTO assist_watch_position
        (symbol, position_side, side, entry, qty, last_seen_ms)
        VALUES ('SOLUSDT', 'BOTH', 'long', 1, 0.05, ?)
        """,
        (NOW_MS,),
    )
    for index in range(26):
        db.execute(
            """
            INSERT INTO assist_quick_attempt
            (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
             planned_slot, created_at_ms, updated_at_ms)
            VALUES (?, 'qi-review', 'paper', 'fp', 'SOLUSDT', 'sl', ?, 'SENT', NULL, ?, ?)
            """,
            (f"qa-{index:02d}", f"cid-{index:02d}", NOW_MS + index, NOW_MS + index),
        )
    db.commit()
    row = dict(db.execute("SELECT * FROM assist_signal WHERE id='card'").fetchone())
    card = card_from_signal(db, row, reviewer_settings(), now_ms=NOW_MS)
    position = card["quick_snapshot"]["positions"][0]
    assert position["mixed"] is None
    assert position["mixed"] is not True
    assert position["mixed"] is not False
    assert len(card["quick_snapshot"]["orders"]) == 25
    assert card["quick_snapshot"]["truncated"] is True


def _callback(data: str, *, chat: int = 42) -> dict[str, Any]:
    return {
        "update_id": 1,
        "callback_query": {
            "id": "cq1",
            "data": data,
            "message": {"message_id": 7, "chat": {"id": chat}, "text": "advice body"},
        },
    }


class BlockingFutures(FakeFutures):
    def __init__(self, gate: threading.Event) -> None:
        super().__init__(mark=Decimal("111.61"), bid="111.51", ask="111.71")
        self.gate = gate

    def _block(self, name: str) -> None:
        self.calls.append(name)
        self.gate.wait()

    def assert_key_safe(self) -> dict[str, Any]:
        self._block("assert_key_safe")
        return {"ok_for_assist": True}

    def mark_price(self, symbol: str) -> Decimal:
        self._block("mark_price")
        return self.mark


def test_end_to_end_wait_and_pass_a(tmp_path: Path) -> None:
    card = CARDS["P1"]
    as_of = int(card["as_of_ms"])
    conn = open_review_db(tmp_path / "e2e.db")
    try:
        insert_signal(
            conn,
            "p1",
            sent_at_ms=as_of,
            symbol="SOLUSDT",
            entry=float(card["entry"]),
            stop=float(card["stop"]),
            target=float(card["tp"]),
        )
        wait_text = tap.review_signal_now(
            conn,
            "p1",
            now_ms=as_of,
            settings=reviewer_settings(),
            card=card,
            futures=FakeFutures(mark=Decimal("112.05"), bid="111.95", ask="112.15"),
        )
        pass_text = tap.review_signal_now(
            conn,
            "p1",
            now_ms=as_of,
            settings=reviewer_settings(),
            card=card,
            futures=FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
        )
    finally:
        conn.close()
    assert "รอราคา limit" in wait_text
    assert "ราคาวิ่งหนีจุดเข้า" in wait_text
    assert "⏳ limit แนะนำ: เข้า 111.1 · SL 110.3 · TP 112.6" in wait_text
    assert "ผ่าน (เกรด A)" in pass_text
    assert "⏳ limit แนะนำ:" not in pass_text


@pytest.mark.parametrize("prefix", ["rv", "ri"])
def test_listener_returns_while_exchange_read_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    gate = threading.Event()
    blocked = BlockingFutures(gate)
    monkeypatch.setattr(tap, "build_futures_client", lambda **_kwargs: blocked)
    real_prefetch = tap.prefetch_sqlite_facts

    def delayed_prefetch(conn: sqlite3.Connection, symbol: str) -> dict[str, Any]:
        time.sleep(0.3)
        return real_prefetch(conn, symbol)

    monkeypatch.setattr(tap, "prefetch_sqlite_facts", delayed_prefetch)
    assert tap._TAP_BUDGET_S <= 4.0
    conn = open_review_db(tmp_path / f"{prefix}.db")
    conn.close()
    conn = sqlite3.connect(tmp_path / f"{prefix}.db", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    worker: threading.Thread | None = None
    try:
        insert_signal(conn, "card", sent_at_ms=NOW_MS, symbol="SOLUSDT")
        intent_id = insert_exec_intent(
            conn,
            kind="entry",
            symbol="SOLUSDT",
            side="long",
            preview={"entry": "111.61", "stop": "110.87", "target": "114.09", "qty": "1", "leverage": 2},
            created_at_ms=NOW_MS,
            expires_at_ms=NOW_MS + PREVIEW_TTL_MS,
        )
        data = "rv:card" if prefix == "rv" else f"ri:{intent_id}"
        send, answer = Mock(), Mock()
        holder: dict[str, Any] = {}

        def _run() -> None:
            holder["result"] = process_update(
                conn,
                _callback(data),
                send=send,
                answer=answer,
                now_ms_value=NOW_MS,
            )

        worker = threading.Thread(target=_run)
        started = time.monotonic()
        worker.start()
        worker.join(2.0)
        elapsed = time.monotonic() - started
        assert worker.is_alive() is False
        assert elapsed < 2.0
        assert holder["result"]["ok"] is True
        sent = send.call_args[0][0]
        assert MISSING in sent
        assert DETAIL in sent
        exec_handler = Mock(return_value={"ok": True, "exit": True})
        monkeypatch.setattr("jarvise_assist.listen.handle_exec_callback", exec_handler)
        xx = process_update(
            conn,
            _callback("xx:intent"),
            send=Mock(),
            answer=Mock(),
            now_ms_value=NOW_MS,
            futures=FakeFutures(),
        )
        assert xx == {"ok": True, "exit": True}
        exec_handler.assert_called_once()
        assert gate.is_set() is False
    finally:
        gate.set()
        if worker is not None:
            worker.join(5.0)
        conn.close()


def test_expired_listener_taps_make_zero_exchange_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    futures = FakeFutures()
    monkeypatch.setattr(tap, "build_futures_client", lambda **_kwargs: futures)
    conn = open_review_db(tmp_path / "expired.db")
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
        send = Mock()
        process_update(
            conn,
            _callback("rv:card"),
            send=send,
            answer=Mock(),
            now_ms_value=NOW_MS + 60_001,
        )
        process_update(
            conn,
            _callback(f"ri:{intent_id}"),
            send=send,
            answer=Mock(),
            now_ms_value=NOW_MS + PREVIEW_TTL_MS + 1,
        )
        assert futures.calls == []
    finally:
        conn.close()


def test_close_error_still_releases_tap_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    class BoomClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def close(self) -> None:
            raise RuntimeError("close failed")

    monkeypatch.setattr(tap.httpx, "Client", BoomClient)
    assert tap._TAP_SLOTS.acquire(blocking=False)
    tap._evaluate_in_worker(
        card=CARDS["P1"],
        bundle=build_review_bundle(CARDS["P1"], reviewer_settings(), mode="main"),
        settings=reviewer_settings(),
        futures=None,
        sizing={"qty": "1", "leverage": 1, "notional": "100"},
        now_ms=NOW_MS,
        sqlite_facts={"analyzer_regime": None, "quick_symbols": frozenset()},
    )
    held = 0
    try:
        for _ in range(tap._MAX_TAP_WORKERS):
            assert tap._TAP_SLOTS.acquire(blocking=False)
            held += 1
        for _ in range(held):
            tap._TAP_SLOTS.release()
        held = 0
        acquired = 0
        for _ in range(8):
            assert tap._TAP_SLOTS.acquire(blocking=False)
            acquired += 1
            tap._TAP_SLOTS.release()
        assert acquired == 8
    finally:
        for _ in range(held):
            tap._TAP_SLOTS.release()


def test_reject_dict_value_prints_scalar_fields() -> None:
    text = tap._format_review(
        {
            "symbol": "SOLUSDT",
            "side": "long",
            "verdict": "reject",
            "failing": ["stop_beyond_swing"],
            "checks": {
                "stop_beyond_swing": {
                    "value": {
                        "swing_extreme": 61.58,
                        "stop": 60.11,
                        "beyond": -1.47,
                        "atr_mult": -1.2,
                        "unused": None,
                    },
                    "threshold": ">= 0.5*ATR1h beyond swing extreme",
                }
            },
            "missing": [],
        },
        now_ms=NOW_MS,
    )
    assert "swing_extreme 61.58, stop 60.11, beyond -1.47, atr_mult -1.2" in text
    assert "✗ stop พ้น swing: —" not in text
