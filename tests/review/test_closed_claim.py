"""Item 2: a claim closed without a signed result cannot lose a later run's real cost.

Codex probe (round 4): a no-reply release closed the claim, the unused ticket
was redeemed before it expired, the stubbed run cost 1.75 USD, the signed
finish was treated as a duplicate and the ledger kept 1 USD.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.review.support import (
    NOW_MS,
    Sink,
    cards_by_id,
    enabled_settings,
    finish_body,
    insert_signal,
    open_review_db,
    signed,
    signed_release,
)

from jarvise_review.job import finish_review, prepare_review, release_expired, release_unstarted
from jarvise_review.spend import exposure_usd

CARDS = cards_by_id("cards.json")
TTL_MS = 600 * 1000


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _row(conn: Any) -> Any:
    return conn.execute("SELECT * FROM hermes_review WHERE signal_id = 'p1'").fetchone()


def _claim(conn: Any, sink: Sink) -> dict[str, Any]:
    insert_signal(conn, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        conn, now_ms=NOW_MS, settings=enabled_settings(), cards={"p1": CARDS["P1"]}, send=sink
    )
    assert prepared is not None
    return prepared


def _no_reply(prepared: dict[str, Any], attempt: str = "primary") -> dict[str, Any]:
    return signed_release(
        {
            "signal_id": "p1",
            "claim_id": prepared["claim_id"],
            "attempt": attempt,
            "status_code": None,
            "error": None,
        }
    )


def _finish(conn: Any, prepared: dict[str, Any], sink: Sink, now_ms: int, cost: float) -> dict[str, Any]:
    body = signed(finish_body(prepared, prepared["bundle"], cost_usd=cost))
    return finish_review(conn, body, now_ms=now_ms, settings=enabled_settings(), send=sink)


def test_item2_unsigned_release_keeps_the_reservation_open(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    result = release_unstarted(db, _no_reply(prepared), now_ms=NOW_MS + 1, settings=enabled_settings())
    assert result["pending"] is True
    assert result["spent"] is False
    assert result["retry"] is False
    row = _row(db)
    assert row["status"] == "claimed"
    assert row["reserved_usd"] == 1.0
    assert exposure_usd(db, NOW_MS + 1) == 1.0


def test_item2_probe_run_after_a_no_reply_release_books_1_75(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    release_unstarted(db, _no_reply(prepared), now_ms=NOW_MS + 1, settings=enabled_settings())
    result = _finish(db, prepared, sink, NOW_MS + 2, 1.75)
    assert result.get("duplicate") is not True
    assert _row(db)["cost_usd"] == 1.75
    assert exposure_usd(db, NOW_MS + 2) == 1.75
    assert sum(text.startswith("LLM cost overrun") for text in sink.texts) == 1


def test_item2_late_signed_finish_after_expiry_reconciles_upward_once(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    release_expired(db, NOW_MS + TTL_MS, TTL_MS, enabled_settings())
    assert _row(db)["status"] == "finished"
    assert _row(db)["cost_usd"] == 1.0
    result = _finish(db, prepared, sink, NOW_MS + TTL_MS + 5, 1.75)
    assert result["reconciled"] is True
    assert result["cost_usd"] == 1.75
    assert _row(db)["cost_usd"] == 1.75
    assert exposure_usd(db, NOW_MS + TTL_MS + 5) == 1.75
    assert sum(text.startswith("LLM cost overrun") for text in sink.texts) == 1
    # A replay books nothing more and sends nothing more.
    again = _finish(db, prepared, sink, NOW_MS + TTL_MS + 6, 1.75)
    assert again.get("reconciled") is not True
    assert _row(db)["cost_usd"] == 1.75
    assert sum(text.startswith("LLM cost overrun") for text in sink.texts) == 1


def test_item2_late_cheaper_result_never_lowers_the_provisional_cost(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    release_expired(db, NOW_MS + TTL_MS, TTL_MS, enabled_settings())
    result = _finish(db, prepared, sink, NOW_MS + TTL_MS + 5, 0.2)
    assert result["reconciled"] is True
    assert _row(db)["cost_usd"] == 1.0
    assert sink.reviews == []


def test_item2_late_receipt_for_another_attempt_changes_nothing(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    release_expired(db, NOW_MS + TTL_MS, TTL_MS, enabled_settings())
    before = tuple(_row(db))
    body = signed(finish_body(prepared, prepared["bundle"], cost_usd=3.0, fallback=True))
    result = finish_review(db, body, now_ms=NOW_MS + TTL_MS + 5, settings=enabled_settings(), send=sink)
    assert result["duplicate"] is True
    assert tuple(_row(db)) == before


def test_item2_signed_result_close_is_not_reconciled_again(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    _finish(db, prepared, sink, NOW_MS + 1, 0.2)
    booked = _row(db)["cost_usd"]
    result = _finish(db, prepared, sink, NOW_MS + 2, 5.0)
    assert result["duplicate"] is True
    assert result.get("reconciled") is not True
    assert _row(db)["cost_usd"] == booked


def _release_with(prepared: dict[str, Any], status: int, reply: dict[str, Any]) -> dict[str, Any]:
    from tests.review.support import _receipt_for

    receipt = _receipt_for("p1", prepared["claim_id"], "primary", status, reply)
    return {"signal_id": "p1", "claim_id": prepared["claim_id"], "attempt": "primary", "receipt": receipt}


USAGE = {"input_tokens": 1000, "output_tokens": 1000}


def test_r6_a_non_200_receipt_does_not_burn_the_late_reconcile(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    release_expired(db, NOW_MS + TTL_MS, TTL_MS, enabled_settings())
    five = _release_with(prepared, 500, {"error": "provider_error", "cost_usd": 3.0, "usage": USAGE})
    result = release_unstarted(db, five, now_ms=NOW_MS + TTL_MS + 1, settings=enabled_settings(), send=sink)
    assert result.get("reconciled") is not True
    assert str(_row(db)["delivery"]).startswith("provisional:")
    assert _row(db)["cost_usd"] == 1.0
    # A signed 200 with no usage cannot burn it either.
    empty = _release_with(prepared, 200, {"error": "unknown_run", "usage": {}})
    release_unstarted(db, empty, now_ms=NOW_MS + TTL_MS + 2, settings=enabled_settings(), send=sink)
    assert str(_row(db)["delivery"]).startswith("provisional:")
    # The real 200 still books.
    late = _finish(db, prepared, sink, NOW_MS + TTL_MS + 3, 1.75)
    assert late["reconciled"] is True
    assert _row(db)["cost_usd"] == 1.75


def test_r6_low7_release_path_late_reconcile_sends_the_overrun(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    release_expired(db, NOW_MS + TTL_MS, TTL_MS, enabled_settings())
    real = _release_with(prepared, 200, {"error": None, "cost_usd": 1.75, "usage": USAGE, "terminal": True})
    result = release_unstarted(db, real, now_ms=NOW_MS + TTL_MS + 1, settings=enabled_settings(), send=sink)
    assert result["reconciled"] is True
    assert _row(db)["cost_usd"] == 1.75
    assert sum(text.startswith("LLM cost overrun") for text in sink.texts) == 1


def test_r6_low7_token_only_breach_after_cleanup_alerts(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    release_expired(db, NOW_MS + TTL_MS, TTL_MS, enabled_settings())
    body = signed(
        finish_body(prepared, prepared["bundle"], error="cost_cap", cost_usd=0.3, extra={"usage": USAGE})
    )
    result = finish_review(db, body, now_ms=NOW_MS + TTL_MS + 5, settings=enabled_settings(), send=sink)
    assert result["reconciled"] is True
    assert _row(db)["cost_usd"] == 1.0
    assert sum(text.startswith("LLM token cap hit") for text in sink.texts) == 1


@pytest.mark.parametrize("off", [{"REVIEWER_ENABLED": "0"}, {"key": ""}])
def test_r6_drain_expires_claims_with_prepare_off_and_admits_none(
    db: Any, monkeypatch: pytest.MonkeyPatch, off: dict[str, str]
) -> None:
    sink = Sink()
    _claim(db, sink)
    insert_signal(db, "p2", sent_at_ms=NOW_MS + 1)
    if "key" in off:
        monkeypatch.setenv("JARVISE_HERMES_REVIEW_TICKET_KEY", "")
        settings = enabled_settings()
    else:
        settings = enabled_settings(**off)
    # Before the TTL the claim stays open.
    assert (
        prepare_review(db, now_ms=NOW_MS + 2, settings=settings, cards={"p2": CARDS["P1"]}, send=sink) is None
    )
    assert _row(db)["status"] == "claimed"
    drained = prepare_review(
        db, now_ms=NOW_MS + TTL_MS, settings=settings, cards={"p2": CARDS["P1"]}, send=sink
    )
    assert drained is None
    assert _row(db)["status"] == "finished"
    assert db.execute("SELECT COUNT(*) FROM hermes_review WHERE status = 'claimed'").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM hermes_review WHERE signal_id = 'p2'").fetchone()[0] == 0
