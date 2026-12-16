"""N4: the booked cost is max(OpenRouter key-usage delta, Hermes estimate, token estimate).

The key endpoint reply is the official docs example in
tests/fixtures/reviewer/openrouter_key_response.json. No test calls OpenRouter.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.review.support import (
    FIXTURES,
    NOW_MS,
    Sink,
    cards_by_id,
    enabled_settings,
    finish_body,
    insert_signal,
    open_review_db,
    signed,
)

from jarvise_review import key_usage
from jarvise_review.job import finish_review, prepare_review, release_expired
from jarvise_review.key_usage import STATUS_FIELD, observe_run, read_key_usage
from jarvise_review.spend import exposure_usd, settle_cost

CARDS = cards_by_id("cards.json")
PRIMARY = "gpt-6.2-sol"
FALLBACK = "gpt-6.1-sol"
DOCS = json.loads((FIXTURES / "openrouter_key_response.json").read_text(encoding="utf-8"))
DOCS_USAGE = DOCS["response"]["data"]["usage"]
# 1000 in x 2.5 + 1000 out x 15 per 1M.
TOKENS = {"input_tokens": 1000, "output_tokens": 1000}
TOKEN_ESTIMATE = 0.0175


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Any]:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


class _Resp:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def _key_reply(usage: float) -> dict[str, Any]:
    reply = copy.deepcopy(DOCS["response"])
    reply["data"]["usage"] = usage
    return reply


class _Reader:
    """A key reader that returns scripted values, then the last one. None is a failed read."""

    def __init__(self, *values: float | None) -> None:
        self.values = list(values)
        self.calls = 0

    def __call__(self, _timeout: float) -> float | None:
        self.calls += 1
        value = self.values[min(self.calls, len(self.values)) - 1]
        if value is None:
            return None
        return value


def _run(
    db: sqlite3.Connection,
    before: float | None,
    after: float | None | list[float | None],
    usage: dict[str, Any],
    *,
    cost_usd: float | None = None,
    signal_id: str = "p1",
    sleeps: list[float] | None = None,
) -> tuple[dict[str, Any], sqlite3.Row, _Reader]:
    sink = Sink()
    insert_signal(db, signal_id, sent_at_ms=NOW_MS)
    prepared = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=enabled_settings(),
        cards={signal_id: CARDS["P1"]},
        send=sink,
        read_usage=_Reader(before),
    )
    assert prepared is not None
    later = _Reader(*(after if isinstance(after, list) else [after]))
    clock = {"t": 0.0}
    log = sleeps if sleeps is not None else []

    def sleep(seconds: float) -> None:
        log.append(seconds)
        clock["t"] += seconds

    done = finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"], cost_usd=cost_usd, extra={"usage": usage})),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
        read_usage=later,
        sleep=sleep,
        monotonic=lambda: clock["t"],
    )
    row = db.execute("SELECT * FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()
    return done, row, later


def test_fixture_is_the_docs_example() -> None:
    assert DOCS["_source"].startswith("https://openrouter.ai/docs/")
    assert DOCS_USAGE == 25.5


def test_read_key_usage_parses_the_docs_reply() -> None:
    seen: list[Any] = []

    def opener(request: Any, timeout: float) -> _Resp:
        seen.append((request.full_url, request.get_method(), request.get_header("Authorization"), timeout))
        return _Resp(DOCS["response"])

    assert read_key_usage("k-test", 2.0, opener) == 25.5
    assert seen == [("https://openrouter.ai/api/v1/key", "GET", "Bearer k-test", 2.0)]


@pytest.mark.parametrize(
    "reply",
    [
        _Resp({"data": {"usage": None}}),
        _Resp({"data": {"usage": -1.0}}),
        _Resp({"data": {"usage": True}}),
        _Resp({"data": {"usage": "25.5"}}),
        _Resp({"error": {"code": 401}}),
        _Resp([]),
        _Resp(b"not json"),
        _Resp(DOCS["response"], status=500),
    ],
)
def test_read_key_usage_refuses_a_bad_reply(reply: _Resp) -> None:
    assert read_key_usage("k-test", 2.0, lambda _r, _t: reply) is None


def test_read_key_usage_failure_and_empty_key_are_none() -> None:
    def down(_request: Any, _timeout: float) -> _Resp:
        raise OSError("down")

    assert read_key_usage("k-test", 2.0, down) is None
    assert read_key_usage("", 2.0, lambda _r, _t: _Resp(DOCS["response"])) is None


def test_delta_wins_over_the_estimates(db: sqlite3.Connection) -> None:
    done, row, _ = _run(
        db,
        DOCS_USAGE,
        DOCS_USAGE + 0.4,
        {**TOKENS, "estimated_cost_usd": 0.01},
    )
    assert row["cost_usd"] == 0.4
    assert row["reserved_usd"] == 0
    assert done["cost_usd"] == 0.4


def test_the_delta_is_never_rounded_down() -> None:
    seen = observe_run(25.5, _Reader(25.5 + 0.0000004), 10)
    assert seen[key_usage.DELTA_FIELD] == 0.000001
    seen = observe_run(25.5, _Reader(25.5 + 0.0000014), 10)
    assert seen[key_usage.DELTA_FIELD] == 0.000002


def test_estimate_wins_over_a_smaller_delta(db: sqlite3.Connection) -> None:
    _done, row, _ = _run(db, DOCS_USAGE, DOCS_USAGE + 0.001, TOKENS)
    assert row["cost_usd"] == TOKEN_ESTIMATE
    _done, row, _ = _run(
        db,
        DOCS_USAGE,
        DOCS_USAGE + 0.001,
        {**TOKENS, "estimated_cost_usd": 0.3},
        signal_id="p2",
    )
    assert row["cost_usd"] == 0.3


def test_a_delta_past_the_reservation_is_booked_in_full(db: sqlite3.Connection) -> None:
    _done, row, _ = _run(db, DOCS_USAGE, DOCS_USAGE + 1.75, TOKENS)
    assert row["cost_usd"] == 1.75


def test_after_read_failure_books_the_actual_token_cost(db: sqlite3.Connection) -> None:
    # Round 6: no real cost, so the estimate from the run's own tokens (and the
    # reported cost) is booked and the rest of the 1 USD reservation is released.
    done, row, _ = _run(db, DOCS_USAGE, None, TOKENS, cost_usd=0.2)
    assert row["cost_usd"] == 0.2
    assert done["cost_usd"] == 0.2


def test_before_read_failure_books_the_actual_token_cost(db: sqlite3.Connection) -> None:
    _done, row, later = _run(db, None, DOCS_USAGE + 0.4, TOKENS, cost_usd=0.2)
    assert row["key_usage_before_usd"] is None
    assert row["cost_usd"] == 0.2
    assert later.calls == 0


def test_r7_missing_key_books_the_full_reservation(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 7 MED 4: no key means no meter, so nothing can correct a token count later."""
    monkeypatch.delenv(key_usage.KEY_ENV)
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        db, now_ms=NOW_MS, settings=enabled_settings(), cards={"p1": CARDS["P1"]}, send=sink
    )
    assert prepared is not None
    stored = db.execute("SELECT key_usage_before_usd FROM hermes_review").fetchone()
    assert stored["key_usage_before_usd"] is None
    finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"], cost_usd=0.2, extra={"usage": TOKENS})),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert db.execute("SELECT cost_usd FROM hermes_review").fetchone()["cost_usd"] == 1.0


def test_blank_key_is_a_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(key_usage.KEY_ENV, "   ")
    assert key_usage.default_reader() is None


def test_negative_delta_books_the_actual_token_cost(db: sqlite3.Connection) -> None:
    _done, row, _ = _run(db, DOCS_USAGE, DOCS_USAGE - 0.5, TOKENS)
    assert row["cost_usd"] == TOKEN_ESTIMATE


def test_flat_usage_with_tokens_books_the_token_cost_after_a_bounded_wait(db: sqlite3.Connection) -> None:
    sleeps: list[float] = []
    _done, row, later = _run(db, DOCS_USAGE, DOCS_USAGE, TOKENS, cost_usd=0.2, sleeps=sleeps)
    assert row["cost_usd"] == 0.2
    assert sum(sleeps) <= key_usage.POLL_DEADLINE_S
    assert later.calls == len(sleeps) + 1
    assert later.calls > 1


def test_lag_poll_waits_for_the_usage_to_move(db: sqlite3.Connection) -> None:
    sleeps: list[float] = []
    _done, row, later = _run(
        db,
        DOCS_USAGE,
        [DOCS_USAGE, DOCS_USAGE, DOCS_USAGE, DOCS_USAGE + 0.5],
        TOKENS,
        sleeps=sleeps,
    )
    assert row["cost_usd"] == 0.5
    assert later.calls == 4
    assert sleeps == [key_usage.POLL_INTERVAL_S] * 3


def test_item3_a_run_with_no_tokens_is_read_and_books_at_least_the_reservation(
    db: sqlite3.Connection,
) -> None:
    _done, row, later = _run(db, DOCS_USAGE, DOCS_USAGE + 0.4, {}, cost_usd=0.2)
    assert later.calls >= 1
    assert row["cost_usd"] == 1.0


def test_item3_a_no_token_delta_past_the_reservation_is_booked(db: sqlite3.Connection) -> None:
    _done, row, later = _run(db, DOCS_USAGE, DOCS_USAGE + 1.6, {}, cost_usd=None)
    assert later.calls >= 1
    assert row["cost_usd"] == 1.6


def test_a_caller_cannot_supply_its_own_delta(db: sqlite3.Connection) -> None:
    forged = {**TOKENS, STATUS_FIELD: "ok", key_usage.DELTA_FIELD: 5.0}
    _done, row, _ = _run(db, DOCS_USAGE, None, forged)
    # The forged delta is dropped; the failed read leaves the token estimate.
    assert row["cost_usd"] == TOKEN_ESTIMATE


def test_fallback_attempt_starts_at_the_last_key_reading(db: sqlite3.Connection) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=enabled_settings(),
        cards={"p1": CARDS["P1"]},
        send=sink,
        read_usage=_Reader(30.0),
    )
    assert prepared is not None
    first = finish_review(
        db,
        signed(
            finish_body(
                prepared,
                prepared["bundle"],
                error="incomplete_run",
                extra={"usage": TOKENS, "terminal": True},
            )
        ),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
        read_usage=_Reader(30.5),
    )
    assert first["retry_with"] == FALLBACK
    row = db.execute("SELECT cost_usd, key_usage_before_usd FROM hermes_review").fetchone()
    # Round 8 MED: the unfinished run's 0.5 USD delta books the 1 USD reservation.
    assert row["cost_usd"] == 1.0
    assert row["key_usage_before_usd"] == 30.5
    finish_review(
        db,
        signed(
            finish_body(prepared, prepared["bundle"], model=FALLBACK, fallback=True, extra={"usage": TOKENS})
        ),
        now_ms=NOW_MS + 2,
        settings=enabled_settings(),
        send=sink,
        read_usage=_Reader(30.75),
    )
    row = db.execute("SELECT cost_usd FROM hermes_review").fetchone()
    assert row["cost_usd"] == 1.25  # 1.0 booked for the unfinished primary + 0.25


def test_fallback_after_a_failed_read_has_no_start_and_books_the_unfinished_attempt_spent(
    db: sqlite3.Connection,
) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=enabled_settings(),
        cards={"p1": CARDS["P1"]},
        send=sink,
        read_usage=_Reader(30.0),
    )
    assert prepared is not None
    finish_review(
        db,
        signed(
            finish_body(
                prepared,
                prepared["bundle"],
                error="incomplete_run",
                extra={"usage": TOKENS, "terminal": True},
            )
        ),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
        read_usage=_Reader(None),
    )
    row = db.execute("SELECT cost_usd, key_usage_before_usd FROM hermes_review").fetchone()
    assert row["key_usage_before_usd"] is None
    # Round 7 MED 4: an unfinished attempt with no trusted delta books the full reservation.
    assert row["cost_usd"] == 1.0
    finish_review(
        db,
        signed(
            finish_body(prepared, prepared["bundle"], model=FALLBACK, fallback=True, extra={"usage": TOKENS})
        ),
        now_ms=NOW_MS + 2,
        settings=enabled_settings(),
        send=sink,
        read_usage=_Reader(31.0),
    )
    # The completed fallback books its own actual cost (0.2 USD reported), not a reservation.
    cost = db.execute("SELECT cost_usd FROM hermes_review").fetchone()["cost_usd"]
    assert cost == pytest.approx(1.2)


def test_settle_cost_basis_for_each_source() -> None:
    settings = enabled_settings()
    ok = {STATUS_FIELD: "ok", key_usage.DELTA_FIELD: 0.4}
    assert settle_cost({"usage": {**TOKENS, **ok}}, 1.0, PRIMARY, settings) == (0.4, "openrouter")
    low = {STATUS_FIELD: "ok", key_usage.DELTA_FIELD: 0.001}
    assert settle_cost({"usage": {**TOKENS, **low}}, 1.0, PRIMARY, settings) == (TOKEN_ESTIMATE, "tokens")
    done = {"ok": True, "terminal": True}
    for status in ("no_key", "no_before", "read_failed", "negative", "no_movement"):
        # Round 7 MED 4: only a completed run on a configured key settles below the reservation.
        floor = (1.0, "reservation") if status == "no_key" else None
        body = {**done, "usage": {**TOKENS, STATUS_FIELD: status, "estimated_cost_usd": 0.3}}
        assert settle_cost(body, 1.0, PRIMARY, settings) == (floor or (0.3, "reported"))
        low = {**done, "usage": {**TOKENS, STATUS_FIELD: status}}
        assert settle_cost(low, 1.0, PRIMARY, settings) == (floor or (TOKEN_ESTIMATE, "tokens"))
        unfinished = {"error": "incomplete_run", "terminal": True, "usage": {**TOKENS, STATUS_FIELD: status}}
        assert settle_cost(unfinished, 1.0, PRIMARY, settings) == (1.0, "reservation")
        # No tokens at all: the reservation is the only bound.
        blind = {"usage": {STATUS_FIELD: status, "estimated_cost_usd": 0.3}}
        assert settle_cost(blind, 1.0, PRIMARY, settings) == (1.0, "reservation")
    spent = {"usage": {**TOKENS, STATUS_FIELD: "negative", "cost": 1.5}}
    assert settle_cost(spent, 1.0, PRIMARY, settings) == (1.5, "reported")


def test_observe_run_status_for_each_outcome() -> None:
    def never(_seconds: float) -> None:
        raise AssertionError("slept")

    assert observe_run(1.0, None, 10) == {STATUS_FIELD: "no_key"}
    assert observe_run(None, _Reader(2.0), 10) == {STATUS_FIELD: "no_before"}
    assert observe_run(1.0, _Reader(2.0), 0, sleep=never) == {
        STATUS_FIELD: "no_tokens",
        key_usage.DELTA_FIELD: 1.0,
        key_usage.AFTER_FIELD: 2.0,
    }
    assert observe_run(1.0, _Reader(None), 10, sleep=never)[STATUS_FIELD] == "read_failed"
    assert observe_run(1.0, _Reader(0.5), 10, sleep=never)[STATUS_FIELD] == "negative"
    moved = observe_run(1.0, _Reader(1.25), 10, sleep=never)
    assert moved[STATUS_FIELD] == "ok"
    assert moved[key_usage.DELTA_FIELD] == 0.25
    assert moved[key_usage.AFTER_FIELD] == 1.25


def test_a_raising_reader_is_a_failed_read() -> None:
    def boom(_timeout: float) -> float:
        raise RuntimeError("boom")

    assert key_usage.safe_read(boom) is None
    assert observe_run(1.0, boom, 10)[STATUS_FIELD] == "read_failed"


def test_redirect_is_not_followed() -> None:
    handler = key_usage._NoRedirect()
    assert handler.redirect_request() is None


def test_compose_gives_jobs_the_key_name_with_an_empty_default() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / "docker-compose.yml").read_text(encoding="utf-8")
    line = "JARVISE_REVIEWER_OPENROUTER_KEY=" + "$" + "{JARVISE_REVIEWER_OPENROUTER_KEY:-}"
    assert text.count(line) == 1
    jobs = text.split("\n  jobs:\n", 1)[1].split("\n  account-snapshot:\n", 1)[0]
    assert line in jobs
    example = (root / ".env.example").read_text(encoding="utf-8")
    assert "JARVISE_REVIEWER_OPENROUTER_KEY=\n" in example


def test_item3_concurrency_is_pinned_to_one() -> None:
    from jarvise_intel.review_settings import load_review_settings

    for raw in ("1", "2", "32", "0", ""):
        assert load_review_settings({"REVIEWER_MAX_CONCURRENCY": raw}).max_concurrency == 1


def test_claude_low_key_delta_overcount_books_but_keeps_a_valid_review(db: sqlite3.Connection) -> None:
    done, row, _later = _run(db, DOCS_USAGE, DOCS_USAGE + 1.5, dict(TOKENS), cost_usd=0.2)
    assert row["status"] == "finished"
    assert row["verdict"] != "cannot_assess"
    assert done.get("verdict") == row["verdict"]
    assert row["cost_usd"] == 1.5


def _cycle(
    db: sqlite3.Connection, signal_id: str, now: int, meter: list[float], billed_after_read: float
) -> Any:
    """One serialized run: before-read, a 0.04 USD run read at finish, then late billing."""
    sink = Sink()
    insert_signal(db, signal_id, sent_at_ms=now)
    prepared = prepare_review(
        db,
        now_ms=now,
        settings=enabled_settings(),
        cards={signal_id: CARDS["P1"]},
        send=sink,
        read_usage=lambda _t: meter[0],
    )
    assert prepared is not None
    meter[0] += 0.04
    finish_review(
        db,
        signed(finish_body(prepared, prepared["bundle"], cost_usd=None, extra={"usage": TOKENS})),
        now_ms=now + 1,
        settings=enabled_settings(),
        send=sink,
        read_usage=lambda _t: meter[0],
    )
    meter[0] += billed_after_read
    return db.execute("SELECT cost_usd FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()[0]


def test_r6_billing_after_the_after_read_is_booked_at_the_next_claim(db: sqlite3.Connection) -> None:
    meter = [10.0]
    assert _cycle(db, "a1", NOW_MS, meter, 0.03) == pytest.approx(0.04)
    # 0.03 USD landed after a1's after-read. Nobody booked it; the next claim does.
    second = _cycle(db, "a2", NOW_MS + 60_000, meter, 0.0)
    assert second == pytest.approx(0.04 + 0.03)
    total = db.execute("SELECT SUM(cost_usd) FROM hermes_review").fetchone()[0]
    assert total == pytest.approx(meter[0] - 10.0)
    assert exposure_usd(db, NOW_MS + 120_000) == pytest.approx(0.11)
    # A third run with no late billing books only itself.
    assert _cycle(db, "a3", NOW_MS + 120_000, meter, 0.0) == pytest.approx(0.04)


def test_r6_a_provisional_overbooking_is_not_booked_twice(db: sqlite3.Connection) -> None:
    """An expired claim booked its 1 USD reservation; its real 0.04 USD bill adds nothing later."""
    meter = [10.0]
    sink = Sink()
    insert_signal(db, "e1", sent_at_ms=NOW_MS)
    prepared = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=enabled_settings(),
        cards={"e1": CARDS["P1"]},
        send=sink,
        read_usage=lambda _t: meter[0],
    )
    assert prepared is not None
    meter[0] += 0.04
    release_expired(db, NOW_MS + 600_000, 600_000, enabled_settings())
    assert _cycle(db, "e2", NOW_MS + 700_000, meter, 0.0) == pytest.approx(0.04)
    assert db.execute("SELECT SUM(cost_usd) FROM hermes_review").fetchone()[0] == pytest.approx(1.04)


def test_r6_a_second_claim_waits_for_the_open_one(db: sqlite3.Connection) -> None:
    sink = Sink()
    insert_signal(db, "w1", sent_at_ms=NOW_MS)
    insert_signal(db, "w2", sent_at_ms=NOW_MS + 1)
    cards = {"w1": CARDS["P1"], "w2": CARDS["P1"]}
    first = prepare_review(db, now_ms=NOW_MS, settings=enabled_settings(), cards=cards, send=sink)
    assert first is not None
    assert prepare_review(db, now_ms=NOW_MS + 2, settings=enabled_settings(), cards=cards, send=sink) is None
    finish_review(
        db,
        signed(finish_body(first, first["bundle"], cost_usd=0.04, extra={"usage": TOKENS})),
        now_ms=NOW_MS + 3,
        settings=enabled_settings(),
        send=sink,
    )
    assert (
        prepare_review(db, now_ms=NOW_MS + 4, settings=enabled_settings(), cards=cards, send=sink) is not None
    )
