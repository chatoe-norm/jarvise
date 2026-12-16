"""Finish and release settle only from a signed hermes-ingest receipt bound to the open attempt."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.review.conftest import TICKET_KEY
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
from tests.review.test_hermes_ingest_review import _opener, _settings, _ticket

from jarvise_intel.receipt import issue_receipt, read_receipt
from jarvise_intel.review import handle_review
from jarvise_intel.ticket import attempt_id_for
from jarvise_review.job import finish_review, prepare_review, release_unstarted
from jarvise_review.spend import exposure_usd

CARDS = cards_by_id("cards.json")
FALLBACK = "gpt-6.1-sol"


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _row(conn: Any, signal_id: str) -> Any:
    return conn.execute("SELECT * FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()


def _claim(conn: Any, sink: Sink) -> dict[str, Any]:
    insert_signal(conn, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        conn, now_ms=NOW_MS, settings=enabled_settings(), cards={"p1": CARDS["P1"]}, send=sink
    )
    assert prepared is not None
    return prepared


def _arm(conn: Any, prepared: dict[str, Any], sink: Sink) -> None:
    armed = finish_review(
        conn,
        signed(finish_body(prepared, prepared["bundle"], raw="not json", extra={"terminal": True})),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert armed["retry_with"] == FALLBACK


def test_finish_without_a_receipt_is_rejected_and_changes_nothing(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    before = tuple(_row(db, "p1"))
    result = finish_review(
        db,
        finish_body(prepared, prepared["bundle"]),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert result["rejected"] is True
    assert result["reason"] == "bad_receipt"
    assert tuple(_row(db, "p1")) == before
    assert sink.texts == []


def test_a_receipt_signed_with_another_key_or_for_another_claim_is_rejected(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    claim_id = prepared["claim_id"]
    ticket = {"attempt": "primary", "attempt_id": attempt_id_for(claim_id, "primary"), "claim_id": claim_id}
    forged = issue_receipt("another-key-1234567890", {**ticket, "signal_id": "p1"}, 200, {"raw": "{}"})
    other = issue_receipt(TICKET_KEY, {**ticket, "signal_id": "p2"}, 200, {"raw": "{}"})
    for receipt in (forged, other, "garbage", None):
        body = {"signal_id": "p1", "claim_id": claim_id, "receipt": receipt}
        result = finish_review(db, body, now_ms=NOW_MS + 1, settings=enabled_settings(), send=sink)
        assert result["reason"] == "bad_receipt"
    assert _row(db, "p1")["status"] == "claimed"
    assert sink.texts == []


def test_relayed_model_usage_and_output_are_ignored(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    body = signed(
        finish_body(
            prepared,
            prepared["bundle"],
            cost_usd=None,
            extra={"usage": {"input_tokens": 1000, "output_tokens": 1000, "cost": 0.6}},
        )
    )
    # n8n or anything on the path rewrites the visible fields. Only the receipt counts.
    body.update({"model": "evil", "raw": "{}", "usage": {"cost": 0.0}, "error": "busy", "fallback": True})
    result = finish_review(db, body, now_ms=NOW_MS + 1, settings=enabled_settings(), send=sink)
    assert result["verdict"] == "pass"
    assert result["fallback_used"] is False
    assert _row(db, "p1")["cost_usd"] == 0.6


def test_a_late_primary_cost_cap_cannot_close_the_armed_fallback(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    _arm(db, prepared, sink)
    armed = tuple(_row(db, "p1"))
    late = finish_review(
        db,
        signed(
            finish_body(
                prepared,
                prepared["bundle"],
                raw=None,
                error="cost_cap",
                extra={"usage": {"input_tokens": 70_000, "output_tokens": 0}},
            )
        ),
        now_ms=NOW_MS + 2,
        settings=enabled_settings(),
        send=sink,
    )
    assert late["reason"] == "stale_attempt"
    assert tuple(_row(db, "p1")) == armed
    assert _row(db, "p1")["status"] == "claimed"
    assert _row(db, "p1")["reserved_usd"] == 1.0


def test_a_stale_primary_busy_release_cannot_refund_the_open_fallback(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    _arm(db, prepared, sink)
    armed = tuple(_row(db, "p1"))
    body = {"signal_id": "p1", "claim_id": prepared["claim_id"], "status_code": 429, "error": "busy"}
    result = release_unstarted(db, signed_release(body), now_ms=NOW_MS + 2, settings=enabled_settings())
    assert result["reason"] == "stale_attempt"
    assert tuple(_row(db, "p1")) == armed


def test_a_relayed_busy_without_a_receipt_refunds_nothing(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    body = {
        "signal_id": "p1",
        "claim_id": prepared["claim_id"],
        "attempt": "primary",
        "status_code": 429,
        "error": "busy",
    }
    result = release_unstarted(db, body, now_ms=NOW_MS + 1, settings=enabled_settings())
    assert result["refunded"] is False
    # Item 2: unsigned, so the reservation stays open until the claim expires.
    assert result["pending"] is True
    assert _row(db, "p1")["status"] == "claimed"
    assert _row(db, "p1")["reserved_usd"] == 1.0


def test_a_release_with_no_attempt_and_no_receipt_is_rejected(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    body = {"signal_id": "p1", "claim_id": prepared["claim_id"], "status_code": None, "error": None}
    result = release_unstarted(db, body, now_ms=NOW_MS + 1, settings=enabled_settings())
    assert result["reason"] == "unknown_attempt"
    assert _row(db, "p1")["status"] == "claimed"


def test_a_missing_stored_bundle_keeps_the_reservation(db: Any) -> None:
    sink = Sink()
    prepared = _claim(db, sink)
    db.execute("UPDATE hermes_review SET bundle_json = NULL WHERE signal_id = 'p1'")
    db.commit()
    result = finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"])),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert result["verdict"] == "cannot_assess"
    row = _row(db, "p1")
    assert row["status"] == "finished"
    assert row["cost_usd"] == 1.0
    assert exposure_usd(db, NOW_MS + 1) == 1.0


def test_ingest_signs_every_reply_to_a_verified_ticket() -> None:
    calls: list[Any] = []
    bundle = {"a": 1}
    ticket = _ticket(bundle=bundle)
    settings = _settings()
    code, body = handle_review(
        settings,
        {"bundle": bundle, "ticket": ticket},
        open_url=_opener("gpt-6.2-sol", calls),
        now_ms=1_700_000_000_000,
    )
    assert code == 200
    receipt = read_receipt(body["receipt"], TICKET_KEY)
    assert receipt is not None
    assert receipt["attempt"] == "primary"
    assert receipt["status_code"] == 200
    assert receipt["reply"]["raw"] == body["raw"]
    assert receipt["reply"]["usage"] == body["usage"]
    replay_code, replay = handle_review(
        settings,
        {"bundle": bundle, "ticket": ticket},
        open_url=_opener("gpt-6.2-sol", calls),
        now_ms=1_700_000_000_000,
    )
    assert replay_code == 409
    signed_replay = read_receipt(replay["receipt"], TICKET_KEY)
    assert signed_replay is not None and signed_replay["status_code"] == 409
    bad_code, bad = handle_review(settings, {"bundle": bundle, "ticket": "x.y"}, now_ms=1_700_000_000_000)
    assert bad_code == 401
    assert "receipt" not in bad


@pytest.mark.parametrize(
    "signature", ["\u00e9" * 64, "A" * 64, "0" * 63, "0" * 65, "g" * 64, "0" * 64 + "\n"]
)
def test_item7_a_malformed_signature_is_refused_without_raising(signature: str) -> None:
    from jarvise_intel.receipt import read_receipt

    assert read_receipt("eyJhIjoxfQ." + signature, "review-ticket-key-test") is None


@pytest.mark.parametrize("attempt_id", ["", "0" * 64, "other-claim", None])
def test_r6_a_signed_receipt_with_a_foreign_attempt_id_is_refused(attempt_id: Any) -> None:
    """Kills the receipt.py attempt_id mutant: the signature alone is not enough."""
    claim_id = "c" * 32
    good = {
        "attempt": "primary",
        "attempt_id": attempt_id_for(claim_id, "primary"),
        "claim_id": claim_id,
        "signal_id": "s1",
    }
    assert read_receipt(issue_receipt(TICKET_KEY, good, 200, {"error": None}), TICKET_KEY) is not None
    forged = {
        **good,
        "attempt_id": attempt_id_for("other-claim", "primary") if attempt_id == "other-claim" else attempt_id,
    }
    assert read_receipt(issue_receipt(TICKET_KEY, forged, 200, {"error": None}), TICKET_KEY) is None
    # The fallback's id does not stand in for the primary's.
    swapped = {**good, "attempt_id": attempt_id_for(claim_id, "fallback")}
    assert read_receipt(issue_receipt(TICKET_KEY, swapped, 200, {"error": None}), TICKET_KEY) is None
