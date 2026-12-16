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


def test_pass_card_lists_no_failures(db: sqlite3.Connection) -> None:
    text = tap.review_signal_now(db, "card", now_ms=NOW_MS, card=CARDS["P1"])
    assert text.startswith("🔍 รีวิว SOLUSDT LONG  · ตรวจตอน 07:00 ICT\n✅ ผ่านครบ")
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
    assert text.endswith("คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้")
    assert PASS_LINE_TH not in text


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
