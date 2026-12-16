"""Round 6: a run settles to its actual cost and releases the rest of its reservation.

About 210 reviewer runs a month (153 Main cards in 30 days at the gate) at about
0.04 USD each must not fill a 45 USD month cap, even though each run reserves the
full per-run worst case while it is open.
"""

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

from jarvise_review import key_usage
from jarvise_review.job import finish_review, prepare_review
from jarvise_review.spend import exposure_usd

CARDS = cards_by_id("cards.json")
RUNS = 210
# 6,000 input and 1,700 output tokens at gpt-6.2-sol list prices (2.5 / 15 per 1M).
USAGE = {"input_tokens": 6000, "output_tokens": 1700}
RUN_COST = 0.0405


class _Meter:
    """The OpenRouter key total: each run bills RUN_COST before finish reads it."""

    def __init__(self) -> None:
        self.total = 10.0

    def __call__(self, _timeout: float) -> float:
        return self.total


def _month(db: Any, settings: Any, meter: Any) -> list[Any]:
    sink = Sink()
    for index in range(RUNS):
        now = NOW_MS + index * 60_000
        signal_id = f"s{index}"
        insert_signal(db, signal_id, sent_at_ms=now)
        prepared = prepare_review(
            db, now_ms=now, settings=settings, cards={signal_id: CARDS["P1"]}, send=sink, read_usage=meter
        )
        assert prepared is not None, f"run {index} was not claimed"
        # While open, the run holds the full reservation.
        assert exposure_usd(db, now) == pytest.approx(index * RUN_COST + 1.0)
        if isinstance(meter, _Meter):
            meter.total += RUN_COST
        finish_review(
            db,
            signed(finish_body(prepared, prepared["bundle"], cost_usd=None, extra={"usage": USAGE})),
            now_ms=now + 1,
            settings=settings,
            send=sink,
            read_usage=meter,
        )
        # Settled: the rest of the reservation is released.
        assert exposure_usd(db, now + 1) == pytest.approx((index + 1) * RUN_COST)
    assert not [text for text in sink.texts if "budget" in text.lower()]
    return db.execute("SELECT cost_usd, reserved_usd, status FROM hermes_review").fetchall()


class _FailingMeter:
    """A configured key whose every read fails: completed runs book their token estimate."""

    def __call__(self, _timeout: float) -> float:
        raise OSError("read failed")


@pytest.mark.parametrize("source", ["openrouter", "tokens"])
def test_210_normal_runs_a_month_stay_far_under_a_45_usd_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    db = open_review_db(tmp_path / "month.db")
    try:
        settings = enabled_settings(LLM_BUDGET_CAP_USD_MO="45", LLM_BUDGET_ALERT_USD_MO="40")
        # tokens: no key-usage reading, so the estimate from the run's own tokens is booked.
        rows = _month(db, settings, _Meter() if source == "openrouter" else _FailingMeter())
        assert len(rows) == RUNS
        assert all(row["status"] == "finished" for row in rows)
        assert all(row["reserved_usd"] == 0 for row in rows)
        assert all(row["cost_usd"] == pytest.approx(RUN_COST) for row in rows)
        total = sum(row["cost_usd"] for row in rows)
        assert total == pytest.approx(RUNS * RUN_COST)  # 8.505 USD
        assert total < 45
    finally:
        db.close()


def test_r7_without_a_key_each_run_books_its_full_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 7 MED 4: no key, no meter, so a run's own token count is not trusted alone."""
    monkeypatch.delenv(key_usage.KEY_ENV, raising=False)
    db = open_review_db(tmp_path / "nokey.db")
    try:
        sink = Sink()
        settings = enabled_settings(LLM_BUDGET_CAP_USD_MO="45", LLM_BUDGET_ALERT_USD_MO="40")
        insert_signal(db, "k1", sent_at_ms=NOW_MS)
        prepared = prepare_review(db, now_ms=NOW_MS, settings=settings, cards={"k1": CARDS["P1"]}, send=sink)
        assert prepared is not None
        finish_review(
            db,
            signed(finish_body(prepared, prepared["bundle"], cost_usd=None, extra={"usage": USAGE})),
            now_ms=NOW_MS + 1,
            settings=settings,
            send=sink,
        )
        assert db.execute("SELECT cost_usd FROM hermes_review").fetchone()[0] == 1.0
    finally:
        db.close()
