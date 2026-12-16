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


@pytest.mark.parametrize("error", ["profile_or_key", "token_reuse", "model", "bundle_size"])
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


def test_decision_c_alerts_once_per_error_per_month(db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # The key does not move: no run started, so the meter books nothing either.
    monkeypatch.setattr("jarvise_review.key_usage.read_key_usage", lambda *_a, **_k: 10.0)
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


def test_r6_ticket_store_stays_spent_and_alerts_once(db: Any) -> None:
    """HIGH: a ticket-store failure may follow a started run, so nothing is refunded."""
    sink = Sink()
    prepared = _claim(db, "p1", sink, NOW_MS)
    result = finish_review(
        db, _refusal(prepared, "ticket_store"), now_ms=NOW_MS + 1, settings=enabled_settings(), send=sink
    )
    assert result.get("refunded") is not True
    row = _row(db, "p1")
    assert row["status"] == "finished"
    assert row["cost_usd"] == 1.0
    assert row["reserved_usd"] == 0
    assert exposure_usd(db, NOW_MS + 1) == 1.0
    alerts = [t for t in sink.texts if t.startswith("LLM reviewer setup alert")]
    assert len(alerts) == 1 and "kept as spent" in alerts[0]
    second = _claim(db, "p2", sink, NOW_MS + 2)
    finish_review(
        db, _refusal(second, "ticket_store"), now_ms=NOW_MS + 3, settings=enabled_settings(), send=sink
    )
    assert _row(db, "p2")["cost_usd"] == 1.0
    assert len([t for t in sink.texts if t.startswith("LLM reviewer setup alert")]) == 1


class _FailOnce(Sink):
    """Telegram refuses the first message (no message id), then delivers."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def __call__(self, text: str) -> Any:
        self.calls += 1
        if self.calls == 1:
            self.texts.append(text)
            return None
        return super().__call__(text)


@pytest.mark.parametrize("error", ["model", "ticket_store"])
def test_r6_low8_a_failed_setup_alert_is_retried_by_the_next_card(db: Any, error: str) -> None:
    sink = _FailOnce()
    first = _claim(db, "p1", sink, NOW_MS)
    finish_review(db, _refusal(first, error), now_ms=NOW_MS + 1, settings=enabled_settings(), send=sink)
    mark = db.execute(
        "SELECT delivery FROM hermes_review_budget_alert WHERE month_key LIKE 'refusal:%'"
    ).fetchone()
    assert mark["delivery"] == "failed"
    second = _claim(db, "p2", sink, NOW_MS + 2)
    finish_review(db, _refusal(second, error), now_ms=NOW_MS + 3, settings=enabled_settings(), send=sink)
    mark = db.execute(
        "SELECT delivery FROM hermes_review_budget_alert WHERE month_key LIKE 'refusal:%'"
    ).fetchone()
    assert mark["delivery"] == "delivered"
    assert len([t for t in sink.texts if t.startswith("LLM reviewer setup alert")]) == 2
    third = _claim(db, "p3", sink, NOW_MS + 4)
    finish_review(db, _refusal(third, error), now_ms=NOW_MS + 5, settings=enabled_settings(), send=sink)
    assert len([t for t in sink.texts if t.startswith("LLM reviewer setup alert")]) == 2
