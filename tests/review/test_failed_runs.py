"""N4/N1: a refused or unfinished run keeps its billable usage, and only a run
Hermes reported finished can arm the fallback."""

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
from tests.review.test_hermes_ingest_review import _settings, _ticket

from jarvise_intel.review import MAX_OUTPUT_CHARS, handle_review
from jarvise_review.job import finish_review, prepare_review

CARDS = cards_by_id("cards.json")
BUNDLE = {"a": 1}
CLOCK = 1_700_000_000_000
SESSION = "api-66d96d7b503c4bb4"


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


def _opener(
    status: str, usage: dict[str, Any], output: str = '{"verdict":"pass"}', model: str = "gpt-6.2-sol"
):
    def opener(request: Any, _timeout: float) -> _Resp:
        if "/api/sessions/" in request.full_url:
            return _Resp({"session": {"estimated_cost_usd": 1.75, "actual_cost_usd": None}})
        if request.get_method() == "POST":
            return _Resp({"run_id": "run-f", "status": status})
        return _Resp(
            {
                "run_id": "run-f",
                "session_id": SESSION,
                "status": status,
                "output": output,
                "usage": usage,
                "runtime": {"provider": "openrouter", "model": model},
            }
        )

    return opener


def _run(opener: Any, *, max_tokens: int = 66_666) -> dict[str, Any]:
    clock = {"t": 0.0}

    def monotonic() -> float:
        clock["t"] += 1.0
        return clock["t"]

    code, body = handle_review(
        _settings(REVIEWER_TIMEOUT_S="5"),
        {"bundle": BUNDLE, "ticket": _ticket(bundle=BUNDLE, max_tokens=max_tokens)},
        open_url=opener,
        now_ms=CLOCK,
        sleep=lambda _s: None,
        monotonic=monotonic,
    )
    assert code == 200
    return body


def test_a_failed_run_carries_its_usage_and_session_cost() -> None:
    body = _run(_opener("failed", {"input_tokens": 50_000, "output_tokens": 10_000}))
    assert body["error"] == "incomplete_run"
    assert body["run_id"] == "run-f"
    assert body["usage"]["input_tokens"] == 50_000
    assert body["usage"]["estimated_cost_usd"] == 1.75
    assert body["terminal"] is True


def test_a_model_mismatch_carries_its_usage() -> None:
    body = _run(_opener("completed", {"input_tokens": 2508, "output_tokens": 74}, model="other-model"))
    assert body["error"] == "model_mismatch"
    assert body["usage"]["input_tokens"] == 2508
    assert body["terminal"] is True


def test_a_run_still_going_at_the_deadline_is_not_terminal() -> None:
    body = _run(_opener("running", {"input_tokens": 1000, "output_tokens": 10}))
    assert body["error"] == "unknown_run"
    assert body["usage"]["input_tokens"] == 1000
    assert "terminal" not in body


def test_a_failed_run_past_the_token_cap_is_cost_cap() -> None:
    body = _run(_opener("failed", {"input_tokens": 60_000, "output_tokens": 6_667}))
    assert body["error"] == "cost_cap"
    assert body["usage"]["output_tokens"] == 6_667


def test_an_output_too_long_for_a_verdict_is_refused_with_usage() -> None:
    body = _run(
        _opener(
            "completed", {"input_tokens": 2508, "output_tokens": 9000}, output="x" * (MAX_OUTPUT_CHARS + 1)
        )
    )
    assert body["error"] == "output_too_large"
    assert body["raw"] is None
    assert body["usage"]["output_tokens"] == 9000
    assert len(body["receipt"]) < 16_384


def test_item4_emoji_output_under_the_char_cap_fits_the_jobs_body_limit() -> None:
    from jarvise_intel.receipt import read_receipt

    emoji = "\N{GRINNING FACE}" * MAX_OUTPUT_CHARS
    body = _run(_opener("completed", {"input_tokens": 2508, "output_tokens": 9000}, output=emoji))
    relayed = json.dumps({"signal_id": "s" * 64, "claim_id": "c" * 64, "receipt": body["receipt"]})
    assert len(body["receipt"].encode("utf-8")) <= 48 * 1024
    assert len(relayed.encode("utf-8")) <= 65_536
    payload = read_receipt(body["receipt"], "review-ticket-key-test")
    assert payload is not None
    reply = payload["reply"]
    assert reply["error"] == "output_too_large"
    assert reply["raw"] is None
    assert reply["usage"]["output_tokens"] == 9000
    assert reply["terminal"] is True


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def test_jobs_books_a_failed_runs_real_cost_and_alerts(db: Any) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    settings = enabled_settings()
    prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert prepared is not None
    failed = _run(_opener("failed", {"input_tokens": 50_000, "output_tokens": 10_000}))
    reply = {key: value for key, value in failed.items() if key != "receipt"}
    result = finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"], cost_usd=None, raw=None, extra=reply)),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert result["retry_with"] is None
    row = db.execute("SELECT * FROM hermes_review WHERE signal_id = 'p1'").fetchone()
    assert row["status"] == "finished"
    assert row["cost_usd"] == 1.75
    assert any(text.startswith("LLM cost overrun") for text in sink.texts)


NOT_RETRYABLE = (
    "ticket_store",
    "bundle_size",
    "ticket_key",
    "model",
    "disabled",
    "profile_or_key",
    "token_reuse",
    "unknown_run",
    "transport",
    "auth_error",
    "provider_error",
    "malformed_response",
    "timeout",
)


PRE_HERMES = ("profile_or_key", "token_reuse", "model", "bundle_size")


@pytest.mark.parametrize("error", NOT_RETRYABLE)
def test_no_fallback_for_an_error_that_is_not_retryable(db: Any, error: str) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    settings = enabled_settings()
    prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert prepared is not None
    # Even a reply that claims terminal does not make these retryable.
    result = finish_review(
        db,
        signed(
            finish_body(prepared, prepared["bundle"], error=error, cost_usd=None, extra={"terminal": True})
        ),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert result["retry_with"] is None
    row = db.execute("SELECT * FROM hermes_review WHERE signal_id = 'p1'").fetchone()
    assert row["retry_count"] == 0
    if error in PRE_HERMES:
        # Decision c: a signed pre-Hermes refusal is refunded and the card released.
        assert row["status"] == "released"
        assert row["cost_usd"] == 0
    else:
        assert row["status"] == "finished"
        # One reservation, spent. Not two.
        assert row["cost_usd"] == 1.0
    assert sink.reviews == []


def test_no_fallback_for_a_retryable_error_hermes_did_not_report_finished(db: Any) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    settings = enabled_settings()
    prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert prepared is not None
    result = finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"], error="incomplete_run", cost_usd=None)),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert result["retry_with"] is None
    assert db.execute("SELECT retry_count FROM hermes_review").fetchone()[0] == 0


@pytest.mark.parametrize(
    "error", ["incomplete_run", "provider_mismatch", "model_mismatch", "output_too_large"]
)
def test_a_finished_primary_with_a_retryable_error_arms_one_fallback(db: Any, error: str) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    settings = enabled_settings()
    prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert prepared is not None
    result = finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"], error=error, extra={"terminal": True})),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    assert result["retry_with"] == "gpt-6.1-sol"


def test_r6_low6_a_still_large_compacted_receipt_is_compacted_again() -> None:
    from jarvise_intel.receipt import read_receipt

    usage: dict[str, Any] = {f"extra_numeric_usage_field_{i:05d}": i for i in range(4000)}
    usage.update({"input_tokens": 2508, "output_tokens": 9000})
    body = _run(_opener("completed", usage, output="x" * (MAX_OUTPUT_CHARS + 1)))
    assert len(body["receipt"].encode("utf-8")) <= 48 * 1024
    payload = read_receipt(body["receipt"], "review-ticket-key-test")
    assert payload is not None
    reply = payload["reply"]
    assert reply["error"] == "output_too_large"
    assert (reply["usage"]["input_tokens"], reply["usage"]["output_tokens"]) == (2508, 9000)
    assert not [key for key in reply["usage"] if key.startswith("extra_")]


def test_r6_low6_jobs_body_limit_cannot_drop_below_a_full_callback() -> None:
    from jarvise_review.settings_view import review_int
    from jarvise_trader.catalog import settings_catalog

    spec = {item.key: item for item in settings_catalog()}["REVIEWER_JOBS_MAX_BODY_BYTES"]
    assert spec.minimum >= 48 * 1024 + 1024
    assert (
        review_int(enabled_settings(REVIEWER_JOBS_MAX_BODY_BYTES="1024"), "REVIEWER_JOBS_MAX_BODY_BYTES")
        >= 65536
    )
