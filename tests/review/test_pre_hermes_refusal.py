"""Decision c: a signed pre-Hermes refusal refunds, ends the card, and alerts once."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.review.support import (
    NOW_MS,
    Sink,
    cards_by_id,
    enabled_settings,
    insert_signal,
    open_review_db,
    signed,
)

from jarvise_review.job import finish_review, prepare_review
from jarvise_review.spend import exposure_usd

CARDS = cards_by_id("cards.json")


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _row(conn: Any, signal_id: str) -> Any:
    return conn.execute("SELECT * FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()


def _claim(conn: Any, signal_id: str, sink: Sink, now_ms: int) -> dict[str, Any]:
    insert_signal(conn, signal_id, sent_at_ms=now_ms)
    prepared = prepare_review(
        conn, now_ms=now_ms, settings=enabled_settings(), cards={signal_id: CARDS["P1"]}, send=sink
    )
    assert prepared is not None
    return prepared


def _refusal(prepared: dict[str, Any], error: str, fallback: bool = False) -> dict[str, Any]:
    return signed(
        {
            "signal_id": prepared["signal_id"],
            "claim_id": prepared["claim_id"],
            "ok": False,
            "verdict": "cannot_assess",
            "raw": None,
            "run_id": None,
            "model": None,
            "usage": {},
            "error": error,
            "fallback": fallback,
        }
    )


@pytest.mark.parametrize("error", ["profile_or_key", "token_reuse", "model", "ticket_store", "bundle_size"])
def test_decision_c_pre_hermes_refusal_refunds_and_ends_the_card(db: Any, error: str) -> None:
    sink = Sink()
    prepared = _claim(db, "p1", sink, NOW_MS)
    result = finish_review(
        db, _refusal(prepared, error), now_ms=NOW_MS + 1, settings=enabled_settings(), send=sink
    )
    assert result["refunded"] is True
    row = _row(db, "p1")
    assert row["status"] == "released"
    assert row["reserved_usd"] == 0
    assert row["cost_usd"] == 0
    assert exposure_usd(db, NOW_MS + 1) == 0
    assert [t for t in sink.texts if t.startswith("LLM reviewer setup alert")] != []
    again = prepare_review(
        db, now_ms=NOW_MS + 2, settings=enabled_settings(), cards={"p1": CARDS["P1"]}, send=sink
    )
    assert again is None


def test_decision_c_alerts_once_per_error_per_month(db: Any) -> None:
    sink = Sink()
    for n, signal_id in enumerate(("p1", "p2", "p3")):
        now = NOW_MS + n * 120_000
        prepared = _claim(db, signal_id, sink, now)
        finish_review(
            db, _refusal(prepared, "profile_or_key"), now_ms=now + 1, settings=enabled_settings(), send=sink
        )
        assert _row(db, signal_id)["cost_usd"] == 0
    assert sum(t.startswith("LLM reviewer setup alert") for t in sink.texts) == 1
    assert exposure_usd(db, NOW_MS + 360_000) == 0


def test_decision_c_other_errors_still_spend_the_reservation(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, "p1", sink, NOW_MS)
    finish_review(
        db, _refusal(prepared, "transport"), now_ms=NOW_MS + 1, settings=enabled_settings(), send=sink
    )
    row = _row(db, "p1")
    assert row["status"] == "finished"
    assert row["cost_usd"] == 1.0
    assert not any(t.startswith("LLM reviewer setup alert") for t in sink.texts)
