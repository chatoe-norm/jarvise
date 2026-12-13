"""Prepare and finish: claims, retries, and a single owner message."""

from __future__ import annotations

import sqlite3
import threading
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
    model_raw,
    open_review_db,
    reviewer_settings,
    signal_bytes,
)

from jarvise_review.bundle import build_review_bundle
from jarvise_review.job import finish_review, prepare_review

CARDS = cards_by_id("cards.json")
PRIMARY = "gpt-6.2-sol"
FALLBACK = "gpt-6.1-sol"


@pytest.fixture
def db(tmp_path: Path) -> Any:
    conn = open_review_db(tmp_path / "review.db")
    try:
        yield conn
    finally:
        conn.close()


def _prepare(
    conn: Any,
    signal_id: str,
    card: dict[str, Any],
    sink: Sink,
    **settings: str,
) -> dict[str, Any] | None:
    insert_signal(conn, signal_id, sent_at_ms=NOW_MS)
    return prepare_review(
        conn,
        now_ms=NOW_MS,
        settings=enabled_settings(**settings),
        cards={signal_id: card},
        send=sink,
    )


def _row(conn: Any, signal_id: str) -> sqlite3.Row:
    found = conn.execute("SELECT * FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()
    assert found is not None
    return found


def test_c4_disabled_reviewer_is_a_noop(db: Any) -> None:
    sink = Sink()
    before = signal_bytes(db)
    insert_signal(db, "sent-1", sent_at_ms=NOW_MS)
    out = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        cards={"sent-1": CARDS["P1"]},
        send=sink,
    )
    assert out is None
    assert sink.texts == []
    assert db.execute("SELECT COUNT(*) FROM hermes_review").fetchone()[0] == 0
    assert signal_bytes(db)[0][0] == "sent-1"
    assert before == []


def test_c4_jobs_route_prepare_is_a_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise.jobs import run_hermes_review_prepare

    path = tmp_path / "jobs.db"
    conn = open_review_db(path)
    insert_signal(conn, "sent-1", sent_at_ms=NOW_MS)
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(path))
    monkeypatch.setenv("HERMES_REVIEWER_ENABLED", "0")
    code, payload = run_hermes_review_prepare()
    assert code == 0
    assert payload == {"ok": True, "review": None}


def test_prepare_stores_one_claim_and_finish_sends_once(db: Any) -> None:
    sink = Sink()
    before = signal_bytes(db)
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    after_insert = signal_bytes(db)
    prepared = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=enabled_settings(),
        cards={"p1": CARDS["P1"]},
        send=sink,
    )
    assert prepared is not None
    assert set(prepared) >= {"signal_id", "claim_id", "bundle", "model"}
    assert prepared["model"] == PRIMARY
    assert prepared["bundle"]["verdict"] == "pass"
    stored = _row(db, "p1")
    assert stored["status"] == "claimed"
    assert stored["reserved_usd"] == 1.0
    assert signal_bytes(db) == after_insert
    after_prepare = signal_bytes(db)
    assert before == []
    done = finish_review(
        db,
        finish_body(prepared, prepared["bundle"]),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert done["sent"] is True
    assert done["verdict"] == "pass"
    assert len(sink.reviews) == 1
    assert "adx=" in sink.reviews[0] and "di_gap=" in sink.reviews[0]
    assert "r=" in sink.reviews[0] and "btc=" in sink.reviews[0]
    assert "ผ่าน gate ไม่ได้แปลว่าจะได้กำไร" in sink.reviews[0]
    assert signal_bytes(db) == after_prepare


def test_b6_timeout_error_and_invalid_json(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    bundle = prepared["bundle"]
    retry = finish_review(
        db,
        finish_body(prepared, bundle, raw="not-json", cost_usd=None),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert retry["retry_with"] == FALLBACK
    assert retry["sent"] is False
    assert sink.reviews == []
    refused = finish_review(
        db,
        finish_body(prepared, bundle, error="timeout", fallback=True, model=FALLBACK),
        now_ms=NOW_MS + 2,
        settings=enabled_settings(),
        send=sink,
    )
    assert refused["verdict"] == "cannot_assess"
    assert refused["sent"] is False
    assert sink.reviews == []
    closed = _row(db, "p1")
    assert closed["status"] == "released"
    assert closed["reserved_usd"] == 0
    assert closed["cost_usd"] == 0

    sink_json = Sink()
    again = _prepare(db, "p2", CARDS["P1"], sink_json)
    assert again is not None
    finish_review(
        db,
        finish_body(again, again["bundle"], raw="nope"),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink_json,
    )
    invalid = finish_review(
        db,
        finish_body(again, again["bundle"], raw="{", fallback=True, model=FALLBACK),
        now_ms=NOW_MS + 2,
        settings=enabled_settings(),
        send=sink_json,
    )
    assert invalid["verdict"] == "cannot_assess"
    assert invalid["sent"] is True
    assert len(sink_json.reviews) == 1

    sink_error = Sink()
    errored = _prepare(db, "p3", CARDS["P1"], sink_error)
    assert errored is not None
    finish_review(
        db,
        finish_body(errored, errored["bundle"], error="error"),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink_error,
    )
    closed_error = finish_review(
        db,
        finish_body(errored, errored["bundle"], error="error", fallback=True, model=FALLBACK),
        now_ms=NOW_MS + 2,
        settings=enabled_settings(),
        send=sink_error,
    )
    assert closed_error["verdict"] == "cannot_assess"
    assert closed_error["sent"] is False
    assert sink_error.reviews == []


def test_b7_cross_check_flag_uses_the_stored_bundle(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "r1", CARDS["R1"], sink)
    assert prepared is not None
    done = finish_review(
        db,
        finish_body(
            prepared,
            prepared["bundle"],
            verdict="pass",
            extra={"bundle": {"verdict": "pass"}, "verdict": "pass"},
        ),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert done["verdict"] == "cannot_assess"
    assert done["flag"] is True
    assert done["cross_check"] is True
    assert len(sink.reviews) == 1
    assert "cross-check" in sink.reviews[0]
    assert _row(db, "r1")["cross_check"] == 1


def test_d3_one_fallback_then_stop(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    bundle = prepared["bundle"]
    first = finish_review(
        db,
        finish_body(prepared, bundle, error="timeout"),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert first["retry_with"] == FALLBACK
    assert first["sent"] is False
    passed = finish_review(
        db,
        finish_body(prepared, bundle, model=FALLBACK, fallback=True),
        now_ms=NOW_MS + 2,
        settings=enabled_settings(),
        send=sink,
    )
    assert passed["verdict"] == "pass"
    assert passed["fallback_used"] is True
    assert len(sink.reviews) == 1
    assert "fallback" in sink.reviews[0]
    third = finish_review(
        db,
        finish_body(prepared, bundle, model=FALLBACK, fallback=True),
        now_ms=NOW_MS + 3,
        settings=enabled_settings(),
        send=sink,
    )
    assert third["sent"] is False
    assert third.get("retry_with") is None
    assert len(sink.reviews) == 1

    sink_fail = Sink()
    other = _prepare(db, "p2", CARDS["P1"], sink_fail)
    assert other is not None
    finish_review(
        db,
        finish_body(other, other["bundle"], error="hermes_down"),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink_fail,
    )
    failed = finish_review(
        db,
        finish_body(other, other["bundle"], error="hermes_down", model=FALLBACK, fallback=True),
        now_ms=NOW_MS + 2,
        settings=enabled_settings(),
        send=sink_fail,
    )
    assert failed["verdict"] == "cannot_assess"
    assert failed["sent"] is False
    extra = finish_review(
        db,
        finish_body(other, other["bundle"], error="hermes_down", model=FALLBACK, fallback=True),
        now_ms=NOW_MS + 3,
        settings=enabled_settings(),
        send=sink_fail,
    )
    assert extra["sent"] is False
    assert extra.get("retry_with") is None
    assert sink_fail.reviews == []


def test_d5_and_f4_finish_twice_sends_one_message(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    body = finish_body(prepared, prepared["bundle"])
    settings = enabled_settings()
    first = finish_review(db, body, now_ms=NOW_MS + 1, settings=settings, send=sink)
    second = finish_review(db, body, now_ms=NOW_MS + 2, settings=settings, send=sink)
    assert first["sent"] is True
    assert second["sent"] is False
    assert second["duplicate"] is True
    assert len(sink.reviews) == 1


def test_d6_concurrent_prepare_and_finish(tmp_path: Path) -> None:
    path = tmp_path / "race.db"
    setup = open_review_db(path)
    insert_signal(setup, "same", sent_at_ms=NOW_MS)
    setup.close()
    settings = enabled_settings()
    card = CARDS["P1"]
    barrier = threading.Barrier(2)
    found: list[dict[str, Any] | None] = []
    errors: list[BaseException] = []

    def claim() -> None:
        conn = open_review_db(path)
        try:
            barrier.wait(timeout=5)
            found.append(
                prepare_review(
                    conn,
                    now_ms=NOW_MS,
                    settings=settings,
                    cards={"same": card},
                    send=Sink(),
                )
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    claimed = [item for item in found if item is not None]
    assert len(claimed) == 1
    check = open_review_db(path)
    try:
        rows = check.execute("SELECT reserved_usd, status FROM hermes_review").fetchall()
        assert len(rows) == 1
        assert rows[0]["status"] == "claimed"
        assert rows[0]["reserved_usd"] == 1.0
        prepared = claimed[0]
        sink = Sink()
        finish_barrier = threading.Barrier(2)

        def settle() -> None:
            conn = open_review_db(path)
            try:
                finish_barrier.wait(timeout=5)
                finish_review(
                    conn,
                    finish_body(prepared, prepared["bundle"]),
                    now_ms=NOW_MS + 5,
                    settings=settings,
                    send=sink,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                conn.close()

        finishers = [threading.Thread(target=settle) for _ in range(2)]
        for thread in finishers:
            thread.start()
        for thread in finishers:
            thread.join(timeout=30)
        assert errors == []
        assert len(sink.reviews) == 1
        sent = check.execute("SELECT sent_message_id, status FROM hermes_review").fetchone()
        assert sent["status"] == "finished"
        assert sent["sent_message_id"] == 1
    finally:
        check.close()


def test_f1_finish_ignores_a_tampered_bundle_copy(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "r1", CARDS["R1"], sink)
    assert prepared is not None
    stored = build_review_bundle(CARDS["R1"], reviewer_settings())
    assert stored["verdict"] == "reject"
    done = finish_review(
        db,
        finish_body(
            prepared,
            stored,
            verdict="reject",
            extra={"bundle": {"verdict": "pass", "failing": []}, "verdict": "pass"},
        ),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert done["verdict"] == "reject"
    assert done["cross_check"] is False
    assert "rules:" in sink.reviews[0]


def test_f2_second_prepare_does_not_reserve_again(db: Any) -> None:
    sink = Sink()
    insert_signal(db, "p1", sent_at_ms=NOW_MS)
    settings = enabled_settings()
    first = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=settings,
        cards={"p1": CARDS["P1"]},
        send=sink,
    )
    second = prepare_review(
        db,
        now_ms=NOW_MS + 1,
        settings=settings,
        cards={"p1": CARDS["P1"]},
        send=sink,
    )
    assert first is not None
    assert second is None
    reserved = db.execute("SELECT SUM(reserved_usd) FROM hermes_review").fetchone()[0]
    assert reserved == 1.0
    assert db.execute("SELECT COUNT(*) FROM hermes_review").fetchone()[0] == 1


def test_f3_expired_claim_refunds_and_sends_nothing(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    ttl_ms = 600 * 1000
    done = finish_review(
        db,
        finish_body(prepared, prepared["bundle"]),
        now_ms=NOW_MS + ttl_ms,
        settings=enabled_settings(),
        send=sink,
    )
    assert done["verdict"] == "cannot_assess"
    assert done["expired"] is True
    assert done["sent"] is False
    assert sink.reviews == []
    row = _row(db, "p1")
    assert row["status"] == "released"
    assert row["reserved_usd"] == 0
    assert row["cost_usd"] == 0


def test_f6_primary_retry_is_once_and_the_second_primary_is_refused(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    settings = enabled_settings()
    body = finish_body(prepared, prepared["bundle"], error="timeout")
    first = finish_review(db, body, now_ms=NOW_MS + 1, settings=settings, send=sink)
    assert first["retry_with"] == FALLBACK
    second = finish_review(db, body, now_ms=NOW_MS + 2, settings=settings, send=sink)
    assert second["refused"] is True
    assert second["reason"] == "no_third_try"
    assert second["sent"] is False
    assert sink.reviews == []
    early = finish_review(
        db,
        finish_body(prepared, prepared["bundle"], model=FALLBACK, fallback=True),
        now_ms=NOW_MS + 3,
        settings=enabled_settings(),
        send=Sink(),
    )
    # The retry was armed, so the fallback model is accepted on this next finish.
    assert early["verdict"] == "pass"
    assert early["fallback_used"] is True


def test_f6_fallback_before_retry_is_armed_is_refused(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    refused = finish_review(
        db,
        finish_body(prepared, prepared["bundle"], model=FALLBACK, fallback=True),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert refused["refused"] is True
    assert refused["reason"] == "fallback_not_armed"
    assert sink.reviews == []
    assert _row(db, "p1")["status"] == "claimed"


def test_f7_unknown_signal_or_claim_sends_nothing(db: Any) -> None:
    sink = Sink()
    missing = finish_review(
        db,
        {"signal_id": "nope", "claim_id": "nope", "raw": "{}", "model": PRIMARY},
        now_ms=NOW_MS,
        settings=enabled_settings(),
        send=sink,
    )
    assert missing["ok"] is False
    assert missing["rejected"] is True
    assert missing["sent"] is False
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    mismatch = finish_review(
        db,
        finish_body(prepared, prepared["bundle"]) | {"claim_id": "other-claim"},
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert mismatch["rejected"] is True
    assert sink.reviews == []
    assert _row(db, "p1")["status"] == "claimed"


def test_wrong_model_is_cannot_assess_and_is_not_retried(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    done = finish_review(
        db,
        finish_body(prepared, prepared["bundle"], model="gpt-6.0-sol"),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert done["verdict"] == "cannot_assess"
    assert done["retry_with"] is None
    assert done["sent"] is True
    assert _row(db, "p1")["status"] == "finished"
    assert len(sink.reviews) == 1


def test_loader_without_candles_cannot_assess_and_leaves_the_signal(db: Any) -> None:
    sink = Sink()
    insert_signal(db, "bare", sent_at_ms=NOW_MS, symbol="ETHUSDT")
    before = signal_bytes(db)
    prepared = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=enabled_settings(),
        send=sink,
    )
    assert prepared is not None
    assert prepared["bundle"]["verdict"] == "cannot_assess"
    assert signal_bytes(db) == before


def test_d2_records_the_settled_cost(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink)
    assert prepared is not None
    finish_review(
        db,
        finish_body(prepared, prepared["bundle"], cost_usd=0.25),
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    row = _row(db, "p1")
    assert row["cost_usd"] == 0.25
    assert row["reserved_usd"] == 0
    assert row["status"] == "finished"
    assert row["run_id"] == "run-1"


def test_usage_cost_and_clamp_to_the_reservation(db: Any) -> None:
    sink = Sink()
    prepared = _prepare(db, "p1", CARDS["P1"], sink, REVIEWER_MAX_COST_PER_RUN_USD="1")
    assert prepared is not None
    finish_review(
        db,
        {
            "signal_id": "p1",
            "claim_id": prepared["claim_id"],
            "raw": model_raw(prepared["bundle"]),
            "model": PRIMARY,
            "run_id": "run-9",
            "usage": {"cost_usd": 4.5},
        },
        now_ms=NOW_MS + 1,
        settings=enabled_settings(),
        send=sink,
    )
    assert _row(db, "p1")["cost_usd"] == 1.0


def test_c3_cap_timeout_and_hermes_down_do_not_edit_or_message_the_main_card(db: Any) -> None:
    sink = Sink()
    insert_signal(db, "capped", sent_at_ms=NOW_MS)
    before = signal_bytes(db)
    blocked = prepare_review(
        db,
        now_ms=NOW_MS,
        settings=enabled_settings(LLM_BUDGET_CAP_USD_MO="0", LLM_BUDGET_ALERT_USD_MO="0"),
        cards={"capped": CARDS["P1"]},
        send=sink,
    )
    assert blocked is None
    assert sink.reviews == []
    assert signal_bytes(db) == before

    for error in ("timeout", "error", "hermes_down"):
        tag = f"live-{error}"
        prepared = _prepare(db, tag, CARDS["P1"], sink)
        assert prepared is not None
        snap = signal_bytes(db)
        finish_review(
            db,
            finish_body(prepared, prepared["bundle"], error=error),
            now_ms=NOW_MS + 1,
            settings=enabled_settings(),
            send=sink,
        )
        finish_review(
            db,
            finish_body(prepared, prepared["bundle"], error=error, model=FALLBACK, fallback=True),
            now_ms=NOW_MS + 2,
            settings=enabled_settings(),
            send=sink,
        )
        assert signal_bytes(db) == snap
    assert sink.reviews == []
