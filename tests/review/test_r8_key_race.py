"""Round 8 (r7 LOW 3): a claim never rests on a key read that overlapped another."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from tests.review.support import NOW_MS, Sink, cards_by_id, enabled_settings, insert_signal, open_review_db

from jarvise_review.job import prepare_review

CARDS = cards_by_id("cards.json")


class _RacingReader:
    """A key read during which another prepare moves the meter (r7 LOW 3)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.calls = 0

    def __call__(self, _timeout: float) -> float:
        self.calls += 1
        if self.calls == 1:
            self.conn.execute(
                """
                INSERT INTO hermes_review_budget_alert (month_key, sent_at_ms, total_usd, delivery, delivery_error)
                VALUES ('meter:openrouter_key', ?, 9.5, 'meter', 'booked_micro:0')
                """,
                (NOW_MS,),
            )
            self.conn.commit()
        return 10.0


def test_r8_a_meter_move_during_the_key_read_skips_the_claim(tmp_path: Path) -> None:
    conn = open_review_db(tmp_path / "review.db")
    try:
        settings = enabled_settings()
        insert_signal(conn, "p1", sent_at_ms=NOW_MS)
        reader = _RacingReader(conn)
        cards: dict[str, Any] = {"p1": CARDS["P1"]}
        first = prepare_review(
            conn, now_ms=NOW_MS, settings=settings, cards=cards, send=Sink(), read_usage=reader
        )
        assert first is None
        assert conn.execute("SELECT COUNT(*) FROM hermes_review").fetchone()[0] == 0
        # The next tick reads again on an unchanged meter and claims.
        again = prepare_review(
            conn, now_ms=NOW_MS, settings=settings, cards=cards, send=Sink(), read_usage=reader
        )
        assert again is not None
        assert reader.calls == 2
    finally:
        conn.close()
