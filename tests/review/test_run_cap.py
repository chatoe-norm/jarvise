"""N3: a per-run cap enforced by Jarvise. Hermes v0.23.4 /v1/runs takes no cap field."""

from __future__ import annotations

import json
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
from tests.review.test_hermes_ingest_review import TICKET_KEY, _settings, _ticket
from tests.review.test_spend_guard import _seed_finished

from jarvise_intel.review import handle_review
from jarvise_intel.ticket import verify_ticket
from jarvise_review.job import finish_review, prepare_review
from jarvise_review.spend import BASELINE_TOKENS, exposure_usd, run_token_cap

CARDS = cards_by_id("cards.json")
PRIMARY = "gpt-6.2-sol"
BUNDLE = {"a": 1}


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _row(conn: Any, signal_id: str) -> Any:
    return conn.execute("SELECT * FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()


def test_n3_cap_is_sized_for_the_baseline() -> None:
    settings = enabled_settings()
    # gpt-6.2-sol: 2.5 in / 15 out per 1M. 1 USD at the higher price is 66,666 tokens.
    assert run_token_cap(PRIMARY, 1.0, settings) == 66_666
    assert run_token_cap(PRIMARY, 1.0, settings) >= BASELINE_TOKENS
    # The 2,582-token PONG baseline costs 0.03873 USD at the higher price.
    assert run_token_cap(PRIMARY, 0.03873, settings) == BASELINE_TOKENS
    assert run_token_cap(PRIMARY, 0.0387, settings) is None
    assert run_token_cap("unpriced-model", 1.0, settings) is None
    assert run_token_cap(PRIMARY, 0.0, settings) is None


def test_n3_prepare_refuses_when_the_cap_cannot_hold_the_baseline(db: Any) -> None:
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    for settings in (
        enabled_settings(REVIEWER_MAX_COST_PER_RUN_USD="0.01"),
        enabled_settings(REVIEWER_MODEL="unpriced-model"),
    ):
        assert (
            prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=Sink())
            is None
        )
    assert _row(db, "p1") is None
    assert exposure_usd(db, NOW_MS) == 0


def test_n3_ticket_carries_the_cap(db: Any) -> None:
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        db, now_ms=NOW_MS, settings=enabled_settings(), cards={"p1": CARDS["P1"]}, send=Sink()
    )
    assert prepared is not None
    payload = verify_ticket(prepared["ticket"], TICKET_KEY, now_ms=NOW_MS)
    assert payload is not None
    assert payload["max_tokens"] == 66_666
    assert _row(db, "p1")["reserved_usd"] == 1.0


def test_n3_probe_50_75_is_terminal_and_sends_no_review(db: Any) -> None:
    """The gap-list probe: 49 spent, reserve 1, the run reports 1.75."""
    sink = Sink()
    _seed_finished(db, "spent", 49, NOW_MS)
    settings = enabled_settings(REVIEWER_MAX_COST_PER_RUN_USD="1", LLM_BUDGET_CAP_USD_MO="50")
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert prepared is not None
    done = finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"], cost_usd=1.75)),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert done["verdict"] == "cannot_assess"
    assert done["error"] == "cost_cap"
    assert done["retry_with"] is None
    assert sink.reviews == []
    assert sum(text.startswith("LLM cost overrun") for text in sink.texts) == 1
    row = _row(db, "p1")
    assert row["status"] == "finished"
    assert row["cost_usd"] == 1.75
    assert row["reserved_usd"] == 0
    # The real cost is booked, so the month is closed to any further run.
    insert_signal(db, "p2", sent_at_ms=NOW_MS + 2)
    assert (
        prepare_review(db, now_ms=NOW_MS + 2, settings=settings, cards={"p2": CARDS["P1"]}, send=sink) is None
    )
    assert _row(db, "p2") is None


def test_n3_ingest_cost_cap_is_terminal_with_no_fallback(db: Any) -> None:
    sink = Sink()
    settings = enabled_settings()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert prepared is not None
    done = finish_review(
        db,
        signed(
            finish_body(
                prepared,
                prepared["bundle"],
                error="cost_cap",
                cost_usd=None,
                extra={"raw": None, "usage": {"input_tokens": 70_000, "output_tokens": 0}},
            )
        ),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert done["verdict"] == "cannot_assess"
    assert done["retry_with"] is None
    assert "ticket" not in done
    assert sink.reviews == []
    assert _row(db, "p1")["cost_usd"] == 0.175
    assert _row(db, "p1")["retry_count"] == 0
    # 0.175 USD is under the reservation, but the token cap was breached: one alert.
    assert [text for text in sink.texts if text.startswith("LLM token cap hit")] == [
        "LLM token cap hit: run used 70000 tokens, past its signed cap. "
        "Booked 0.175000 USD of a 1.000000 USD reservation; the output was dropped."
    ]
    assert _row(db, "p1")["overrun_delivery"] == "delivered"


class _Resp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = 200

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def _opener(usage: dict[str, Any], posts: list[dict[str, Any]]):
    def opener(request: Any, _timeout: float) -> _Resp:
        if request.get_method() == "POST":
            posts.append(json.loads(request.data.decode("utf-8")))
            return _Resp({"run_id": "run-cap"})
        return _Resp(
            {
                "run_id": "run-cap",
                "status": "completed",
                "output": '{"verdict":"pass"}',
                "usage": usage,
                "runtime": {"provider": "openrouter", "model": PRIMARY},
            }
        )

    return opener


def _review(usage: dict[str, Any], max_tokens: int, posts: list[dict[str, Any]]) -> dict[str, Any]:
    ticket = _ticket(bundle=BUNDLE, max_tokens=max_tokens)
    code, body = handle_review(
        _settings(),
        {"bundle": BUNDLE, "ticket": ticket},
        open_url=_opener(usage, posts),
        now_ms=1_700_000_000_000,
    )
    assert code == 200
    return body


def test_n3_ingest_drops_a_run_past_the_ticket_cap() -> None:
    posts: list[dict[str, Any]] = []
    over = _review({"input_tokens": 60_000, "output_tokens": 6_667}, 66_666, posts)
    assert over["verdict"] == "cannot_assess"
    assert over["error"] == "cost_cap"
    assert over["raw"] is None
    assert over["run_id"] == "run-cap"
    assert over["usage"]["input_tokens"] == 60_000
    total_only = _review({"input_tokens": 10, "output_tokens": 10, "total_tokens": 70_000}, 66_666, posts)
    assert total_only["error"] == "cost_cap"


def test_n3_ingest_cap_reads_prompt_and_completion_token_names() -> None:
    posts: list[dict[str, Any]] = []
    over = _review({"prompt_tokens": 60_000, "completion_tokens": 6_667}, 66_666, posts)
    assert over["error"] == "cost_cap"
    assert over["raw"] is None


def test_n3_baseline_run_at_the_cap_passes_and_sends_no_cap_field() -> None:
    posts: list[dict[str, Any]] = []
    usage = {"input_tokens": 2508, "output_tokens": 74, "total_tokens": 2582}
    body = _review(usage, BASELINE_TOKENS, posts)
    assert body["ok"] is True
    assert body["raw"] == '{"verdict":"pass"}'
    assert set(posts[0]) == {"input", "instructions", "provider", "model"}


def _insert_review(conn: Any, signal_id: str, **values: Any) -> None:
    row = {
        "signal_id": signal_id,
        "claim_id": f"c-{signal_id}",
        "status": "finished",
        "cost_usd": 0.0,
        "reserved_usd": 0.0,
        "created_at_ms": NOW_MS,
        "claimed_at_ms": NOW_MS,
        "finished_at_ms": NOW_MS,
        "retry_count": 0,
    }
    row.update(values)
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO hermes_review ({names}) VALUES ({marks})", tuple(row.values()))
    conn.commit()


def test_n3_utc_month_rollover_keeps_an_open_primary_in_the_new_month(db: Any) -> None:
    from datetime import UTC, datetime

    nov_30 = int(datetime(2026, 11, 30, 23, 59, tzinfo=UTC).timestamp() * 1000)
    dec_1 = int(datetime(2026, 12, 1, 0, 1, tzinfo=UTC).timestamp() * 1000)
    # 48 USD booked in December so far.
    for index in range(48):
        _insert_review(db, f"d{index}", cost_usd=1.0, created_at_ms=dec_1, finished_at_ms=dec_1)
    # Primary settled at 1.00 on 30 Nov; its 1.00 fallback is still open on 1 Dec.
    _insert_review(
        db,
        "nov",
        status="claimed",
        cost_usd=1.0,
        reserved_usd=1.0,
        retry_count=1,
        created_at_ms=nov_30,
        claimed_at_ms=dec_1,
        finished_at_ms=None,
    )
    assert exposure_usd(db, dec_1) == 50.0
    insert_signal(db, "p1", sent_at_ms=dec_1)
    settings = enabled_settings(REVIEWER_START_AT_MS=str(dec_1 - 1))
    prepared = prepare_review(db, now_ms=dec_1 + 1, settings=settings, cards={"p1": CARDS["P1"]}, send=Sink())
    # Admitting it would book 48 + 1 + 0.75 + 1 = 50.75 in December.
    assert prepared is None
    assert _row(db, "p1") is None
