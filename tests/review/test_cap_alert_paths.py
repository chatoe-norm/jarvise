"""F9: the token-only cap alert also fires for an expired claim and a missing bundle."""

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
)

from jarvise_review.job import finish_review, prepare_review

CARDS = cards_by_id("cards.json")
TTL_MS = 600 * 1000


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _claimed(conn: Any, sink: Sink) -> dict[str, Any]:
    insert_signal(conn, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        conn, now_ms=NOW_MS, settings=enabled_settings(), cards={"p1": CARDS["P1"]}, send=sink
    )
    assert prepared is not None
    return prepared


def _cap_breach(prepared: dict[str, Any]) -> dict[str, Any]:
    usage = {"input_tokens": 60_000, "output_tokens": 7_000}
    return signed(
        finish_body(
            prepared,
            prepared["bundle"],
            error="cost_cap",
            cost_usd=None,
            raw=None,
            extra={"usage": usage, "terminal": True},
        )
    )


def test_f9_expired_claim_past_the_token_cap_alerts(db: Any) -> None:
    sink = Sink()
    prepared = _claimed(db, sink)
    finish_review(db, _cap_breach(prepared), now_ms=NOW_MS + TTL_MS, settings=enabled_settings(), send=sink)
    assert sum(t.startswith("LLM token cap hit") for t in sink.texts) == 1


def test_f9_missing_bundle_past_the_token_cap_alerts(db: Any) -> None:
    sink = Sink()
    prepared = _claimed(db, sink)
    db.execute("UPDATE hermes_review SET bundle_json = NULL WHERE signal_id = 'p1'")
    db.commit()
    finish_review(db, _cap_breach(prepared), now_ms=NOW_MS + 1, settings=enabled_settings(), send=sink)
    assert sum(t.startswith("LLM token cap hit") for t in sink.texts) == 1
