"""Month budget: reserve, alert, settle, and a hard cap under parallel claims."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
from jarvise_review.spend import exposure_usd, reservation_allowed

CARDS = cards_by_id("cards.json")


def _seed_finished(conn: Any, signal_id: str, cost: float, finished_at_ms: int) -> None:
    conn.execute(
        """
        INSERT INTO hermes_review (
            signal_id, claim_id, status, cost_usd, reserved_usd,
            created_at_ms, claimed_at_ms, finished_at_ms,
            retry_count, fallback_used, cross_check
        ) VALUES (?, ?, 'finished', ?, 0, ?, ?, ?, 0, 0, 0)
        """,
        (signal_id, f"claim-{signal_id}", cost, finished_at_ms, finished_at_ms, finished_at_ms),
    )
    conn.commit()


def test_reservation_lands_on_the_cap_and_refuses_past_it() -> None:
    assert reservation_allowed(40, 10, 50) is True
    assert reservation_allowed(50, 1, 50) is False
    assert reservation_allowed(49, 1, 50) is True
    assert reservation_allowed(0, 10, 50) is True
    # Six micro-dollar reservations of 10 must not admit a sixth against a cap of 50.
    exposure = 0.0
    admitted = 0
    for _ in range(6):
        if reservation_allowed(exposure, 10, 50):
            exposure += 10
            admitted += 1
    assert admitted == 5
    assert exposure == 50


def test_d1_alert_at_40_and_no_run_at_the_cap(tmp_path: Path) -> None:
    conn = open_review_db(tmp_path / "cap.db")
    try:
        _seed_finished(conn, "spent", 50, NOW_MS)
        insert_signal(conn, "next", sent_at_ms=NOW_MS)
        sink = Sink()
        blocked = prepare_review(
            conn,
            now_ms=NOW_MS,
            settings=enabled_settings(),
            cards={"next": CARDS["P1"]},
            send=sink,
        )
        assert blocked is None
        assert conn.execute("SELECT COUNT(*) FROM hermes_review WHERE signal_id = 'next'").fetchone()[0] == 0
        assert len(sink.texts) == 1
        assert sink.texts[0].startswith("LLM budget alert")
        again = prepare_review(
            conn,
            now_ms=NOW_MS + 1,
            settings=enabled_settings(),
            cards={"next": CARDS["P1"]},
            send=sink,
        )
        assert again is None
        assert len(sink.texts) == 1

        fresh = open_review_db(tmp_path / "alert.db")
        try:
            _seed_finished(fresh, "spent", 39, NOW_MS)
            insert_signal(fresh, "next", sent_at_ms=NOW_MS)
            alert_sink = Sink()
            claimed = prepare_review(
                fresh,
                now_ms=NOW_MS,
                settings=enabled_settings(REVIEWER_MAX_COST_PER_RUN_USD="1"),
                cards={"next": CARDS["P1"]},
                send=alert_sink,
            )
            assert claimed is not None
            assert len(alert_sink.texts) == 1
            assert alert_sink.texts[0].startswith("LLM budget alert")
            assert exposure_usd(fresh, NOW_MS) == 40
        finally:
            fresh.close()
    finally:
        conn.close()


def test_d1_last_month_spend_does_not_count(tmp_path: Path) -> None:
    conn = open_review_db(tmp_path / "month.db")
    try:
        november = int(datetime(2026, 11, 15, tzinfo=UTC).timestamp() * 1000)
        _seed_finished(conn, "old", 50, november)
        insert_signal(conn, "next", sent_at_ms=NOW_MS)
        sink = Sink()
        claimed = prepare_review(
            conn,
            now_ms=NOW_MS,
            settings=enabled_settings(),
            cards={"next": CARDS["P1"]},
            send=sink,
        )
        assert claimed is not None
        assert sink.texts == []
    finally:
        conn.close()


def test_d2_settle_frees_the_reservation(tmp_path: Path) -> None:
    conn = open_review_db(tmp_path / "settle.db")
    try:
        insert_signal(conn, "p1", sent_at_ms=NOW_MS)
        sink = Sink()
        settings = enabled_settings(REVIEWER_MAX_COST_PER_RUN_USD="10", LLM_BUDGET_CAP_USD_MO="50")
        prepared = prepare_review(
            conn,
            now_ms=NOW_MS,
            settings=settings,
            cards={"p1": CARDS["P1"]},
            send=sink,
        )
        assert prepared is not None
        assert exposure_usd(conn, NOW_MS) == 10
        finish_review(
            conn,
            signed(
                finish_body(
                    prepared,
                    prepared["bundle"],
                    cost_usd=0.4,
                    extra={"usage": {"input_tokens": 10, "output_tokens": 10}},
                )
            ),
            now_ms=NOW_MS + 1,
            settings=settings,
            send=sink,
        )
        assert exposure_usd(conn, NOW_MS) == 0.4
        row = conn.execute("SELECT cost_usd, reserved_usd, status FROM hermes_review").fetchone()
        assert row["cost_usd"] == 0.4
        assert row["reserved_usd"] == 0
        assert row["status"] == "finished"
    finally:
        conn.close()


def test_d7_parallel_claims_cannot_pass_the_cap(tmp_path: Path) -> None:
    path = tmp_path / "parallel.db"
    conn = open_review_db(path)
    try:
        for index in range(6):
            insert_signal(conn, f"s{index}", sent_at_ms=NOW_MS + index)
    finally:
        conn.close()
    settings = enabled_settings(
        REVIEWER_MAX_COST_PER_RUN_USD="10",
        LLM_BUDGET_CAP_USD_MO="50",
        LLM_BUDGET_ALERT_USD_MO="40",
    )
    cards = {f"s{index}": CARDS["P1"] for index in range(6)}
    barrier = threading.Barrier(6)
    results: list[dict[str, Any] | None] = []
    alerts: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def claim() -> None:
        own = open_review_db(path)
        sink = Sink()
        try:
            barrier.wait(timeout=5)
            out = prepare_review(own, now_ms=NOW_MS, settings=settings, cards=cards, send=sink)
            with lock:
                results.append(out)
                alerts.extend(sink.texts)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            own.close()

    threads = [threading.Thread(target=claim) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    # Round 6: claims are serialized (one key-usage window at a time), so one wins.
    assert sum(item is not None for item in results) == 1
    check = open_review_db(path)
    try:
        claimed = check.execute(
            "SELECT COALESCE(SUM(reserved_usd), 0) FROM hermes_review WHERE status = 'claimed'"
        ).fetchone()
        assert claimed is not None
        assert claimed[0] == 10
        assert len(check.execute("SELECT signal_id FROM hermes_review").fetchall()) == 1
        assert alerts == []
    finally:
        check.close()
