"""Round 7 MED 4: settle never books an unfinished or partial run below its reservation."""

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

from jarvise_review.job import finish_review, prepare_review
from jarvise_review.key_usage import STATUS_FIELD
from jarvise_review.spend import settle_cost

CARDS = cards_by_id("cards.json")
PRIMARY = "gpt-6.2-sol"
PARTIAL = {"input_tokens": 1060, "output_tokens": 0}
DONE = {"ok": True, "terminal": True}


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Any]:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


@pytest.mark.parametrize(
    "error", ["unknown_run", "incomplete_run", "transport", "output_too_large", "cost_cap"]
)
@pytest.mark.parametrize("status", ["no_key", "no_before", "read_failed", "negative", "no_movement"])
def test_r7_a_partial_or_refused_run_without_a_trusted_delta_books_the_reservation(
    error: str, status: str
) -> None:
    body = {"ok": False, "error": error, "terminal": True, "usage": {**PARTIAL, STATUS_FIELD: status}}
    # r6 booked 1060 x 2.5 / 1M = 0.00265 USD here.
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (1.0, "reservation")


def test_r7_a_completed_run_with_no_output_tokens_is_not_trusted_alone() -> None:
    body = {**DONE, "usage": {**PARTIAL, STATUS_FIELD: "read_failed"}}
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (1.0, "reservation")


def test_r7_a_zero_price_estimate_counts_as_no_estimate() -> None:
    settings = enabled_settings(
        REVIEWER_PRICE_GPT62_INPUT_PER_MTOK_USD="0", REVIEWER_PRICE_GPT62_OUTPUT_PER_MTOK_USD="0"
    )
    body = {**DONE, "usage": {"input_tokens": 6000, "output_tokens": 1700, STATUS_FIELD: "read_failed"}}
    assert settle_cost(body, 1.0, PRIMARY, settings) == (1.0, "reservation")


def test_r7_a_completed_run_on_a_configured_key_still_settles_to_its_tokens() -> None:
    body = {**DONE, "usage": {"input_tokens": 6000, "output_tokens": 1700, STATUS_FIELD: "no_movement"}}
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (0.0405, "tokens")


def test_r7_a_trusted_delta_still_settles_a_refused_run_to_the_delta() -> None:
    # A refused result (not an unfinished run) keeps the round-7 rule.
    body = {
        "error": "output_too_large",
        "usage": {**PARTIAL, STATUS_FIELD: "ok", "openrouter_key_delta_usd": 0.02},
    }
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (0.02, "openrouter")


@pytest.mark.parametrize("error", ["unknown_run", "incomplete_run", "transport", "timeout"])
@pytest.mark.parametrize(("delta", "want"), [(0.02, (1.0, "reservation")), (1.4, (1.4, "openrouter"))])
def test_r8_an_unfinished_run_with_a_positive_delta_books_at_least_the_reservation(
    error: str, delta: float, want: tuple[float, str]
) -> None:
    body = {
        "ok": False,
        "error": error,
        "terminal": True,
        "usage": {**PARTIAL, STATUS_FIELD: "ok", "openrouter_key_delta_usd": delta},
    }
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == want


def test_r8_an_unfinished_run_with_a_large_token_estimate_books_the_estimate() -> None:
    body = {
        "error": "incomplete_run",
        "usage": {
            "input_tokens": 300_000,
            "output_tokens": 50_000,
            STATUS_FIELD: "ok",
            "openrouter_key_delta_usd": 0.02,
        },
    }
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (1.5, "tokens")


def test_r7_end_to_end_a_signed_unknown_run_with_a_flat_key_books_the_reservation(
    db: sqlite3.Connection,
) -> None:
    sink = Sink()
    clock = [0.0]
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
    finish_review(
        db,
        signed(
            finish_body(
                prepared,
                prepared["bundle"],
                error="unknown_run",
                cost_usd=None,
                extra={"usage": dict(PARTIAL)},
            )
        ),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
        read_usage=lambda _t: 5.0,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )
    cost = db.execute("SELECT cost_usd FROM hermes_review WHERE signal_id = 'u1'").fetchone()[0]
    assert cost >= 1.0
