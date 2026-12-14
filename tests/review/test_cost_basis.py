"""N4: booked cost is max(reported dollars, token estimate). Unknown spends the reservation."""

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

from jarvise_review.job import finish_review, prepare_review
from jarvise_review.spend import settle_cost

CARDS = cards_by_id("cards.json")
PRIMARY = "gpt-6.2-sol"


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def test_n4_provider_cost_beats_a_lower_token_estimate() -> None:
    # 1000 in x 2.5 + 1000 out x 15 per 1M = 0.0175. OpenRouter usage.cost says 1.20.
    body = {"usage": {"input_tokens": 1000, "output_tokens": 1000, "cost": 1.20}}
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (1.2, "reported")
    flat = {"cost_usd": 1.20, "usage": {"input_tokens": 1000, "output_tokens": 1000}}
    assert settle_cost(flat, 1.0, PRIMARY, enabled_settings()) == (1.2, "reported")


def test_n4_token_estimate_beats_a_lower_reported_cost() -> None:
    body = {"usage": {"input_tokens": 100_000, "output_tokens": 0, "cost": 0.01}}
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (0.25, "tokens")


def test_n4_hermes_session_estimate_counts_and_a_null_actual_is_ignored() -> None:
    body = {
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 0,
            "estimated_cost_usd": 0.3,
            "actual_cost_usd": None,
        }
    }
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (0.3, "reported")


def test_n4_tokens_past_the_split_use_the_higher_price() -> None:
    settings = enabled_settings()
    unsplit = {"usage": {"total_tokens": 1000}}
    assert settle_cost(unsplit, 1.0, PRIMARY, settings) == (0.015, "tokens")
    extra = {"usage": {"input_tokens": 1000, "output_tokens": 0, "total_tokens": 2000}}
    assert settle_cost(extra, 1.0, PRIMARY, settings) == (0.0175, "tokens")


def test_n4_prompt_and_completion_token_names_are_priced() -> None:
    # 1000 in x 2.5 + 1000 out x 15 per 1M = 0.0175, the same as input/output names.
    body = {"usage": {"prompt_tokens": 1000, "completion_tokens": 1000}}
    assert settle_cost(body, 1.0, PRIMARY, enabled_settings()) == (0.0175, "tokens")


def test_n4_no_cost_and_no_tokens_spends_the_reservation() -> None:
    settings = enabled_settings()
    assert settle_cost({}, 1.0, PRIMARY, settings) == (1.0, "reservation")
    zero = {"cost_usd": 0, "usage": {"input_tokens": 0, "output_tokens": 0, "cost": 0}}
    assert settle_cost(zero, 1.0, PRIMARY, settings) == (1.0, "reservation")
    bad = {"usage": {"cost": float("nan"), "estimated_cost_usd": -1, "input_tokens": True}}
    assert settle_cost(bad, 1.0, PRIMARY, settings) == (1.0, "reservation")


def test_n4_finish_books_the_higher_provider_cost(db: Any) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    settings = enabled_settings()
    prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert prepared is not None
    finish_review(
        db,
        signed(
            finish_body(
                prepared,
                prepared["bundle"],
                cost_usd=None,
                extra={"usage": {"input_tokens": 1000, "output_tokens": 1000, "cost": 0.6}},
            )
        ),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    row = db.execute("SELECT cost_usd, reserved_usd FROM hermes_review WHERE signal_id = 'p1'").fetchone()
    assert row["cost_usd"] == 0.6
    assert row["reserved_usd"] == 0


class _Resp:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def _session_opener(session: dict[str, Any] | None, paths: list[str]):
    def opener(request: Any, _timeout: float) -> _Resp:
        paths.append(request.full_url)
        if request.get_method() == "POST":
            return _Resp({"run_id": "run-1"})
        if "/api/sessions/" in request.full_url:
            if session is None:
                raise OSError("session down")
            return _Resp({"object": "hermes.session", "session": session})
        return _Resp(
            {
                "run_id": "run-1",
                "session_id": "api-66d96d7b503c4bb4",
                "status": "completed",
                "output": '{"verdict":"pass"}',
                "usage": {"input_tokens": 2508, "output_tokens": 74, "total_tokens": 2582},
                "runtime": {"provider": "openrouter", "model": PRIMARY},
            }
        )

    return opener


def test_n4_ingest_attaches_the_hermes_session_estimate() -> None:
    from tests.review.test_hermes_ingest_review import _review, _settings

    paths: list[str] = []
    session = {"id": "api-66d96d7b503c4bb4", "estimated_cost_usd": 0.00237435, "actual_cost_usd": None}
    code, body = _review(_settings(), {"bundle": {"a": 1}}, open_url=_session_opener(session, paths))
    assert code == 200
    assert body["ok"] is True
    assert body["usage"]["estimated_cost_usd"] == 0.00237435
    assert "actual_cost_usd" not in body["usage"]
    assert any(path.endswith("/p/reviewer/api/sessions/api-66d96d7b503c4bb4") for path in paths)


def test_n4_ingest_session_failure_keeps_the_token_usage() -> None:
    from tests.review.test_hermes_ingest_review import _review, _settings

    code, body = _review(_settings(), {"bundle": {"a": 1}}, open_url=_session_opener(None, []))
    assert code == 200
    assert body["ok"] is True
    assert body["usage"] == {"input_tokens": 2508, "output_tokens": 74, "total_tokens": 2582}


def test_n4_ingest_session_read_that_breaks_mid_body_keeps_the_reply() -> None:
    import http.client

    from tests.review.test_hermes_ingest_review import _review, _settings

    inner = _session_opener({"estimated_cost_usd": 0.3}, [])

    class _Broken(_Resp):
        def read(self) -> bytes:
            raise http.client.IncompleteRead(b"")

    def opener(request: Any, timeout: float) -> _Resp:
        if "/api/sessions/" in request.full_url:
            return _Broken({})
        return inner(request, timeout)

    code, body = _review(_settings(), {"bundle": {"a": 1}}, open_url=opener)
    assert code == 200
    assert body["ok"] is True
    assert body["usage"] == {"input_tokens": 2508, "output_tokens": 74, "total_tokens": 2582}


def test_n4_a_provider_prefixed_runtime_model_keeps_the_token_estimate(db: Any) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    settings = enabled_settings()
    prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"p1": CARDS["P1"]}, send=sink)
    assert prepared is not None
    finish_review(
        db,
        signed(
            finish_body(
                prepared,
                prepared["bundle"],
                model="openrouter/gpt-6.2-sol",
                cost_usd=None,
                extra={"usage": {"input_tokens": 50_000, "output_tokens": 0}},
            )
        ),
        now_ms=NOW_MS + 1,
        settings=settings,
        send=sink,
    )
    # 50,000 x 2.5 per 1M. Not the 0.001 key-usage stub.
    assert db.execute("SELECT cost_usd FROM hermes_review").fetchone()[0] == 0.125


def test_n4_ingest_names_the_ticket_model_for_a_prefixed_runtime() -> None:
    from tests.review.test_hermes_ingest_review import _opener, _review, _settings

    code, body = _review(_settings(), {"bundle": {"a": 1}}, open_url=_opener("openrouter/gpt-6.2-sol", []))
    assert code == 200
    assert body["ok"] is True
    assert body["model"] == PRIMARY
