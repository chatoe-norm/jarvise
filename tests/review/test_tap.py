from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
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
from tests.review.test_evaluator_inputs import DETAIL, TRIAL, FakeFutures

from jarvise_assist.execute import PREVIEW_TTL_MS
from jarvise_assist.store import insert_exec_intent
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
    monkeypatch.setattr(tap, "build_futures_client", lambda: FakeFutures())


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
        "reachable_r": "ระยะถึงเป้า (R)",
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


def test_cannot_assess_never_says_pass(db: sqlite3.Connection) -> None:
    card = {**CARDS["P1"], "klines": {}}
    text = tap.review_signal_now(db, "card", now_ms=NOW_MS, card=card)
    assert "⚠️ ประเมินไม่ได้: " + ", ".join(build_review_bundle(card)["missing"]) in text
    detail = text.split(DETAIL, 1)[1]
    assert "✅" not in detail and PASS_LINE_TH not in text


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
