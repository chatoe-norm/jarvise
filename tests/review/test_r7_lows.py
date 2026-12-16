"""Round 7 cheap LOWs: fallback arming (8), the expiry millisecond (10), and the
requested-model identity check (gateway.py survivor)."""

from __future__ import annotations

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

from jarvise_intel.gateway import GatewayConfig, GatewayError, assert_runtime_identity
from jarvise_intel.ticket import issue_ticket, verify_ticket
from jarvise_review.job import finish_review, prepare_review

KEY = "k" * 32
CARDS = cards_by_id("cards.json")
FALLBACK = "gpt-6.1-sol"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Any]:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _prepare(conn: Any, sink: Sink) -> dict[str, Any]:
    insert_signal(conn, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        conn, now_ms=NOW_MS, settings=enabled_settings(), cards={"p1": CARDS["P1"]}, send=sink
    )
    assert prepared is not None
    return prepared


@pytest.mark.parametrize(("price", "armed"), [("10", True), ("40", False)])
def test_low8_fallback_arming_checks_the_worst_case(db: Any, price: str, armed: bool) -> None:
    sink = Sink()
    prepared = _prepare(db, sink)
    settings = enabled_settings(REVIEWER_PRICE_GPT61_OUTPUT_PER_MTOK_USD=price)
    result = finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"], error="incomplete_run", extra={"terminal": True})),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert (result.get("retry_with") == FALLBACK) is armed


def _ticket(now_ms: int) -> str:
    return issue_ticket(
        key=KEY,
        signal_id="s",
        claim_id="c",
        attempt="primary",
        model="gpt-6.2-sol",
        now_ms=now_ms,
        ttl_s=600,
        bundle_sha256="0" * 64,
        max_tokens=16384,
    )


def test_low10_the_ticket_dies_when_jobs_expires_the_claim() -> None:
    token = _ticket(NOW_MS)
    assert verify_ticket(token, KEY, now_ms=NOW_MS + 600_000 - 1) is not None
    assert verify_ticket(token, KEY, now_ms=NOW_MS + 600_000) is None


_CFG = GatewayConfig(
    base_url="http://127.0.0.1:1", api_key="x", provider="reviewer-openrouter", model="gpt-6.2-sol"
)


def test_requested_identity_is_checked_even_when_the_runtime_matches() -> None:
    runtime = {"provider": "reviewer-openrouter", "model": "gpt-6.2-sol"}
    assert_runtime_identity(_CFG, {**runtime, "requested": {"model": "GPT-6.2-sol"}})
    with pytest.raises(GatewayError) as model_err:
        assert_runtime_identity(_CFG, {**runtime, "requested": {"model": "gpt-6.1-sol"}})
    assert model_err.value.category == "model_mismatch"
    with pytest.raises(GatewayError) as provider_err:
        assert_runtime_identity(_CFG, {**runtime, "requested": {"provider": "openai"}})
    assert provider_err.value.category == "provider_mismatch"
