"""Round 7 MED 2: late billing counts in the month-cap check before a claim."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.review.support import NOW_MS, Sink, cards_by_id, enabled_settings, insert_signal, open_review_db

from jarvise_review.job import prepare_review
from jarvise_review.spend import exposure_usd

CARDS = cards_by_id("cards.json")
SPENT = 43.84
KEY_BASE = 10.0


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Any]:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _spent_month(db: sqlite3.Connection) -> None:
    """43.84 USD booked this month, and the meter at that moment (key total 10 USD)."""
    insert_signal(db, "old", sent_at_ms=NOW_MS - 3_600_000)
    db.execute(
        """
        INSERT INTO hermes_review (
            signal_id, claim_id, status, verdict, reserved_usd, cost_usd, created_at_ms,
            claimed_at_ms, finished_at_ms, retry_count, fallback_used, cross_check, claim_attempts
        ) VALUES ('old', 'c-old', 'finished', 'pass', 0, ?, ?, ?, ?, 0, 0, 0, 1)
        """,
        (SPENT, NOW_MS - 3_600_000, NOW_MS - 3_600_000, NOW_MS - 3_500_000),
    )
    db.execute(
        """
        INSERT INTO hermes_review_budget_alert (month_key, sent_at_ms, total_usd, delivery, delivery_error)
        VALUES ('meter:openrouter_key', ?, ?, 'meter', ?)
        """,
        (NOW_MS - 3_600_000, KEY_BASE, "booked_micro:" + str(int(SPENT * 1_000_000))),
    )
    db.commit()


def _prepare(
    db: sqlite3.Connection, key_total: float, reads: list[float], sink: Sink, now: int = NOW_MS
) -> Any:
    if db.execute("SELECT 1 FROM assist_signal WHERE id = 'new'").fetchone() is None:
        insert_signal(db, "new", sent_at_ms=NOW_MS)

    def read(_timeout: float) -> float:
        reads.append(key_total)
        return key_total

    return prepare_review(
        db,
        now_ms=now,
        settings=enabled_settings(LLM_BUDGET_CAP_USD_MO="45"),
        cards={"new": CARDS["P1"]},
        send=sink,
        read_usage=read,
    )


def test_r7_late_billing_that_would_pass_the_cap_refuses_the_claim(db: sqlite3.Connection) -> None:
    _spent_month(db)
    reads: list[float] = []
    sink = Sink()
    # 0.40 USD billed after the last after-read: 43.84 + 0.40 + 1.00 reserve = 45.24 > 45.
    assert _prepare(db, KEY_BASE + 0.40, reads, sink) is None
    assert reads == [KEY_BASE + 0.40]
    assert db.execute("SELECT COUNT(*) FROM hermes_review WHERE status = 'claimed'").fetchone()[0] == 0
    assert exposure_usd(db, NOW_MS) == pytest.approx(SPENT)
    # The refused claim left the meter alone, so the gap still counts next tick.
    meter = db.execute(
        "SELECT total_usd FROM hermes_review_budget_alert WHERE month_key = 'meter:openrouter_key'"
    ).fetchone()
    assert meter[0] == pytest.approx(KEY_BASE)
    assert _prepare(db, KEY_BASE + 0.40, reads, sink, NOW_MS + 60_000) is None


def test_r7_late_billing_under_the_cap_is_booked_on_the_claim(db: sqlite3.Connection) -> None:
    _spent_month(db)
    reads: list[float] = []
    prepared = _prepare(db, KEY_BASE + 0.10, reads, Sink())
    assert prepared is not None and "ticket" in prepared
    row = db.execute(
        "SELECT cost_usd, reserved_usd, key_usage_before_usd FROM hermes_review WHERE signal_id = 'new'"
    ).fetchone()
    assert (row[0], row[1], row[2]) == (
        pytest.approx(0.10),
        pytest.approx(1.0),
        pytest.approx(KEY_BASE + 0.10),
    )
    assert exposure_usd(db, NOW_MS) == pytest.approx(SPENT + 0.10 + 1.0)


def test_r7_an_idle_tick_reads_no_key_usage(db: sqlite3.Connection) -> None:
    reads: list[float] = []

    def read(_timeout: float) -> float:
        reads.append(1.0)
        return 1.0

    assert (
        prepare_review(db, now_ms=NOW_MS, settings=enabled_settings(), cards={}, send=Sink(), read_usage=read)
        is None
    )
    assert reads == []


def test_r7_low12_a_worst_case_refusal_still_drains_and_alerts_once(db: sqlite3.Connection) -> None:
    sink = Sink()
    insert_signal(db, "open", sent_at_ms=NOW_MS)
    first = prepare_review(
        db, now_ms=NOW_MS, settings=enabled_settings(), cards={"open": CARDS["P1"]}, send=sink
    )
    assert first is not None
    pricey = enabled_settings(REVIEWER_PRICE_GPT62_OUTPUT_PER_MTOK_USD="20")
    later = NOW_MS + 601_000
    assert prepare_review(db, now_ms=later, settings=pricey, cards={}, send=sink) is None
    # The open claim expired spent even though nothing new may be claimed.
    assert db.execute("SELECT status FROM hermes_review WHERE signal_id = 'open'").fetchone()[0] == "finished"
    assert [text for text in sink.texts if "worst case" in text] != []
    assert prepare_review(db, now_ms=later + 60_000, settings=pricey, cards={}, send=sink) is None
    assert len([text for text in sink.texts if "worst case" in text]) == 1
    assert (
        db.execute(
            "SELECT COUNT(*) FROM hermes_review_budget_alert WHERE month_key LIKE 'refusal:worst_case:%'"
        ).fetchone()[0]
        == 1
    )
