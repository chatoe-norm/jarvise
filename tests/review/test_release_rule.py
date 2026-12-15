"""N1: only a definitive not-started reply refunds. Unsure is spent and not requeued."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tests.review.support import (
    NOW_MS,
    ROOT,
    Sink,
    cards_by_id,
    enabled_settings,
    insert_signal,
    open_review_db,
    signed,
    signed_release,
)

from jarvise_review.job import finish_review, prepare_review, release_expired, release_unstarted
from jarvise_review.spend import exposure_usd

CARDS = cards_by_id("cards.json")
WORKFLOW = ROOT / "infra" / "n8n" / "workflows" / "jarvise-hermes-reviewer.json"
RELEASES = ("POST hermes review release", "POST hermes review release fallback")

# No integer status means no receipt: the claim stays open until it expires (item 2).
UNSIGNED = (
    {"reason": "not_started"},
    {"status_code": None, "error": None},
    {"status_code": None, "error": "transport"},
    {"status_code": True, "error": "busy"},
    {"status_code": "429", "error": "busy"},
)

UNSURE = (
    {"status_code": 500, "error": None},
    {"status_code": 502, "error": "busy"},
    {"status_code": 401, "error": "unauthorized"},
    {"status_code": 401, "error": "ticket"},
    {"status_code": 409, "error": "ticket_used"},
    {"status_code": 413, "error": "body_too_large"},
    {"status_code": 429, "error": "other"},
)


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _row(conn: Any, signal_id: str) -> Any:
    return conn.execute("SELECT * FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()


def _claim(conn: Any, signal_id: str, settings: Any, sink: Sink) -> dict[str, Any]:
    insert_signal(conn, signal_id, sent_at_ms=NOW_MS)
    prepared = prepare_review(
        conn, now_ms=NOW_MS, settings=settings, cards={signal_id: CARDS["P1"]}, send=sink
    )
    assert prepared is not None
    return prepared


@pytest.mark.parametrize("reply", UNSURE)
def test_n1_unsure_release_is_spent_and_not_requeued(db: Any, reply: dict[str, Any]) -> None:
    sink = Sink()
    settings = enabled_settings()
    prepared = _claim(db, "p1", settings, sink)
    body = {"signal_id": "p1", "claim_id": prepared["claim_id"], **reply}
    result = release_unstarted(db, signed_release(body), now_ms=NOW_MS + 1, settings=settings)
    assert result["refunded"] is False
    assert result["spent"] is True
    assert result["retry"] is False
    row = _row(db, "p1")
    assert row["status"] == "finished"
    assert row["verdict"] == "cannot_assess"
    assert row["cost_usd"] == 1.0
    assert row["reserved_usd"] == 0
    assert exposure_usd(db, NOW_MS + 1) == 1.0
    again = prepare_review(db, now_ms=NOW_MS + 2, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert again is None
    assert sink.texts == []
    # A second release of the same claim changes nothing.
    assert (
        release_unstarted(db, signed_release(body), now_ms=NOW_MS + 3, settings=settings)["duplicate"] is True
    )
    assert _row(db, "p1")["cost_usd"] == 1.0


@pytest.mark.parametrize("reply", UNSIGNED)
def test_n1_unsigned_release_is_spent_at_expiry_and_not_requeued(db: Any, reply: dict[str, Any]) -> None:
    sink = Sink()
    settings = enabled_settings()
    prepared = _claim(db, "p1", settings, sink)
    body = {"signal_id": "p1", "claim_id": prepared["claim_id"], **reply}
    result = release_unstarted(db, signed_release(body), now_ms=NOW_MS + 1, settings=settings)
    assert result["refunded"] is False
    assert result["pending"] is True
    assert result["retry"] is False
    assert _row(db, "p1")["status"] == "claimed"
    assert exposure_usd(db, NOW_MS + 1) == 1.0
    release_expired(db, NOW_MS + 600_000, 600_000, settings)
    row = _row(db, "p1")
    assert row["status"] == "finished"
    assert row["verdict"] == "cannot_assess"
    assert row["cost_usd"] == 1.0
    assert (
        prepare_review(db, now_ms=NOW_MS + 600_001, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
        is None
    )
    assert sink.texts == []


def test_n1_busy_429_refunds_and_requeues(db: Any) -> None:
    sink = Sink()
    settings = enabled_settings()
    prepared = _claim(db, "p1", settings, sink)
    body = {"signal_id": "p1", "claim_id": prepared["claim_id"], "status_code": 429, "error": "busy"}
    result = release_unstarted(db, signed_release(body), now_ms=NOW_MS + 1, settings=settings)
    assert result["refunded"] is True
    assert result["retry"] is True
    assert _row(db, "p1")["status"] == "unclaimed"
    assert exposure_usd(db, NOW_MS + 1) == 0


def test_n1_unsure_fallback_release_spends_both_attempts(db: Any) -> None:
    sink = Sink()
    settings = enabled_settings()
    prepared = _claim(db, "p1", settings, sink)
    armed = finish_review(
        db,
        signed(
            {
                "signal_id": "p1",
                "claim_id": prepared["claim_id"],
                "error": "incomplete_run",
                "terminal": True,
                "usage": {"cost_usd": 0.3, "input_tokens": 10, "output_tokens": 10},
                "fallback": False,
            }
        ),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert armed["retry_with"] == "gpt-6.1-sol"
    result = release_unstarted(
        db,
        signed_release(
            {
                "signal_id": "p1",
                "claim_id": prepared["claim_id"],
                "attempt": "fallback",
                "status_code": None,
                "error": None,
            }
        ),
        now_ms=NOW_MS + 2,
        settings=settings,
    )
    assert result["pending"] is True
    release_expired(db, NOW_MS + 1 + 600_000, 600_000, settings)
    row = _row(db, "p1")
    assert row["status"] == "finished"
    # Round 8 MED: the unfinished primary has a positive key delta, so it books
    # its 1 USD reservation, plus the unsure fallback's full reservation.
    assert row["cost_usd"] == 2.0
    assert row["reserved_usd"] == 0
    assert sink.reviews == []


def _nodes() -> dict[str, dict[str, Any]]:
    workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
    return {str(node["name"]): node for node in workflow["nodes"]}


def test_n1_workflow_sends_status_and_error_and_never_claims_not_started() -> None:
    raw = WORKFLOW.read_text(encoding="utf-8")
    assert "not_started" not in raw
    nodes = _nodes()
    for name, attempt in zip(RELEASES, ("primary", "fallback"), strict=True):
        body = str(nodes[name]["parameters"]["jsonBody"])
        assert f"attempt: '{attempt}'" in body
        assert "receipt: ($json.body && $json.body.receipt) || null" in body
        assert "status_code: $json.statusCode || null" in body
        assert "error: ($json.body && $json.body.error) || null" in body
        assert "reason" not in body
    for name in ("Review answered 200", "Fallback answered 200"):
        condition = nodes[name]["parameters"]["conditions"]["conditions"][0]
        assert condition["leftValue"] == "={{ $json.statusCode === 200 }}"


def test_n1_workflow_routes_no_reply_and_non_200_to_release() -> None:
    workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
    links = workflow["connections"]
    for review, gate, finish, release in (
        ("POST hermes review", "Review answered 200", "POST hermes review finish", RELEASES[0]),
        (
            "POST hermes review fallback",
            "Fallback answered 200",
            "POST hermes review finish fallback",
            RELEASES[1],
        ),
    ):
        assert [hop["node"] for hop in links[review]["main"][0]] == [gate]
        assert [hop["node"] for hop in links[review]["main"][1]] == [release]
        assert [hop["node"] for hop in links[gate]["main"][0]] == [finish]
        assert [hop["node"] for hop in links[gate]["main"][1]] == [release]


def test_n1_busy_fallback_ends_the_card_and_keeps_the_primary_cost(db: Any) -> None:
    sink = Sink()
    settings = enabled_settings()
    prepared = _claim(db, "p1", settings, sink)
    armed = finish_review(
        db,
        signed(
            {
                "signal_id": "p1",
                "claim_id": prepared["claim_id"],
                "error": "incomplete_run",
                "terminal": True,
                "usage": {"cost_usd": 0.3, "input_tokens": 10, "output_tokens": 10},
            }
        ),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert armed["retry_with"] == "gpt-6.1-sol"
    busy = {
        "signal_id": "p1",
        "claim_id": prepared["claim_id"],
        "attempt": "fallback",
        "status_code": 429,
        "error": "busy",
    }
    result = release_unstarted(db, signed_release(busy), now_ms=NOW_MS + 2, settings=settings)
    assert result["refunded"] is True
    assert result["retry"] is False
    row = _row(db, "p1")
    assert row["status"] == "released"
    # Round 8 MED: the unfinished primary with a positive key delta books the reservation.
    assert row["cost_usd"] == 1.0
    assert row["reserved_usd"] == 0
    assert exposure_usd(db, NOW_MS + 2) == 1.0
    # No third try: the primary is not claimed again.
    again = prepare_review(db, now_ms=NOW_MS + 3, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert again is None
    assert _row(db, "p1")["claim_attempts"] == 1
    assert sink.reviews == []
