"""Round 9 (r8 MED 2): an unfinished run relabelled cost_cap keeps the 1 USD floor."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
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
)
from tests.review.test_failed_runs import _opener, _run

from jarvise_review.job import finish_review, prepare_review
from jarvise_review.spend import settle_cost

CARDS = cards_by_id("cards.json")
# Codex's r8 mock: 80,000 in at 2.5 + 12,627 out at 15 per 1M = 0.389405 USD.
USAGE = {"input_tokens": 80_000, "output_tokens": 12_627}
ESTIMATE = 0.389405


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


@pytest.mark.parametrize(("status", "category"), [("failed", "incomplete_run"), ("running", "unknown_run")])
def test_r9_ingest_keeps_the_unfinished_category_on_a_cost_cap(status: str, category: str) -> None:
    body = _run(_opener(status, dict(USAGE)), max_tokens=50_000)
    assert body["error"] == "cost_cap"
    assert body["unfinished"] == category


def test_r9_a_completed_run_past_the_cap_has_no_unfinished_category() -> None:
    body = _run(_opener("completed", dict(USAGE)), max_tokens=50_000)
    assert body["error"] == "cost_cap"
    assert "unfinished" not in body


def _book(db: sqlite3.Connection, extra: dict[str, Any]) -> float:
    sink = Sink()
    insert_signal(db, "u1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=enabled_settings(),
        cards={"u1": CARDS["P1"]},
        send=sink,
        read_usage=lambda _t: 5.0,
    )
    assert prepared is not None
    done = finish_review(
        db,
        signed(
            finish_body(
                prepared,
                prepared["bundle"],
                error="cost_cap",
                cost_usd=None,
                extra={"usage": dict(USAGE), "terminal": True, **extra},
            )
        ),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
        read_usage=lambda _t: 5.02,
    )
    assert done["retry_with"] is None
    cost = db.execute("SELECT cost_usd FROM hermes_review WHERE signal_id = 'u1'").fetchone()[0]
    return float(cost)


@pytest.mark.parametrize("category", ["incomplete_run", "unknown_run"])
def test_r9_an_unfinished_run_relabelled_cost_cap_books_the_floor(
    db: sqlite3.Connection, category: str
) -> None:
    # r8 booked 0.389405 here and released the rest of the 1 USD reservation.
    assert _book(db, {"unfinished": category}) == 1.0


def test_r9_a_finished_run_past_the_cap_books_its_real_cost(db: sqlite3.Connection) -> None:
    assert _book(db, {}) == ESTIMATE


def test_r9_cost_cap_alone_is_not_unfinished() -> None:
    usage = {**USAGE, "openrouter_key_status": "ok", "openrouter_key_delta_usd": 0.02}
    settings = enabled_settings()
    finished = {"error": "cost_cap", "terminal": True, "usage": usage}
    assert settle_cost(finished, 1.0, "gpt-6.2-sol", settings) == (ESTIMATE, "tokens")
    # A refused category in the field (not an unfinished one) changes nothing.
    refused = {**finished, "unfinished": "output_too_large"}
    assert settle_cost(refused, 1.0, "gpt-6.2-sol", settings) == (ESTIMATE, "tokens")
    unfinished = {**finished, "unfinished": "incomplete_run"}
    assert settle_cost(unfinished, 1.0, "gpt-6.2-sol", settings) == (1.0, "reservation")


def test_r9_an_accounting_only_receipt_keeps_the_unfinished_category() -> None:
    from jarvise_intel.review import _accounting_only

    reply = {
        "ok": False,
        "error": "cost_cap",
        "unfinished": "incomplete_run",
        "usage": dict(USAGE),
        "raw": None,
    }
    kept = _accounting_only(reply, 200)
    assert (kept["error"], kept["unfinished"]) == ("cost_cap", "incomplete_run")
