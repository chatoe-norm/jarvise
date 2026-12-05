"""Fenced dispatch order, outcomes, one-shot PLANNED rows, and adoption."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from tests.quick_live.support import Clock, arm, attempt, connect, identity

from jarvise_assist.quick_live.fence import (
    DISPATCH_ORDER,
    CloseDupInputs,
    DispatchOrderError,
    OutcomeView,
    load_fence_settings,
    note_dispatch_step,
)
from jarvise_assist.quick_live.repo import (
    adopt_late_order,
    consume_planned,
    ingest_outcome,
    leg_send_allowed,
    record_attempt,
    run_fenced_dispatch,
    stamp_intent,
)


def _close(**overrides: bool) -> CloseDupInputs:
    base = CloseDupInputs(
        checkpoint_complete=True,
        owner_qty_zero=True,
        mixed=False,
        generation_unchanged=True,
        residual_unchanged=True,
        position_open=True,
    )
    if not overrides:
        return base
    return replace(base, **overrides)


def _send(
    conn: sqlite3.Connection,
    fp: str,
    clock: Clock,
    spec,
    view: OutcomeView | BaseException,
    **kwargs: object,
):
    def sender(body: bytes) -> OutcomeView:
        if isinstance(view, BaseException):
            raise view
        assert body.startswith(b"signed:")
        return view

    return run_fenced_dispatch(
        conn,
        spec,
        build=lambda: b"body",
        signer=lambda body: b"signed:" + body,
        sender=sender,
        signed_ts_ms=clock.wall,
        recv_window_ms=5000,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
        **kwargs,
    )


def _ready(tmp_path: Path):
    conn = connect(tmp_path)
    fp = arm(conn).account_fp or ""
    clock = Clock(1_000_000, 5_000_000)
    from jarvise_assist.quick_live.repo import acquire_symbol_lease

    grant = acquire_symbol_lease(
        conn, "live", fp, "BTCUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
    )
    assert grant.ok and grant.expires_mono_ms is not None
    return conn, fp, clock, grant


def test_dispatch_order_stores_signed_hash_not_unsigned(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        seen: list[str] = []

        def build() -> bytes:
            seen.append("build")
            return b"body"

        def signer(body: bytes) -> bytes:
            seen.append("sign")
            assert body == b"body"
            return b"signed:" + body

        def sender(body: bytes) -> OutcomeView:
            seen.append("send")
            assert body == b"signed:body"
            return OutcomeView(status="FILLED")

        def persisted() -> None:
            seen.append("persisted")

        result = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp),
            build=build,
            signer=signer,
            sender=sender,
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
            on_persisted=persisted,
        )
        assert result.trace == DISPATCH_ORDER
        assert result.sent is True and result.state == "TERMINAL"
        assert seen == ["build", "sign", "persisted", "send"]
        stored = conn.execute(
            "SELECT dispatch_payload_hash, state FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
        ).fetchone()
        assert stored["dispatch_payload_hash"] == hashlib.sha256(b"signed:body").hexdigest()
        assert stored["dispatch_payload_hash"] != hashlib.sha256(b"body").hexdigest()
        assert stored["state"] == "TERMINAL"
    finally:
        conn.close()


def test_swapped_send_before_persist_sends_nothing() -> None:
    sent: list[bytes] = []
    trace: list[str] = []
    note_dispatch_step(trace, "build")
    note_dispatch_step(trace, "sign")
    with pytest.raises(DispatchOrderError):
        note_dispatch_step(trace, "send")
        sent.append(b"swapped")
    assert sent == []
    assert trace == ["build", "sign"]


def test_persist_failure_sends_nothing(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        conn.execute(
            """
            CREATE TEMP TRIGGER abort_attempt_insert
            BEFORE INSERT ON assist_quick_attempt
            BEGIN SELECT RAISE(ABORT, 'persist down'); END
            """
        )
        calls: list[bytes] = []
        result = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda body: calls.append(body) or OutcomeView(status="FILLED"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        assert result.sent is False and result.reason == "persist_failed"
        assert calls == []
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_attempt").fetchone()[0] == 0
    finally:
        conn.close()


def test_margin_uses_dispatch_valid_not_fence_margin(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        settings = replace(load_fence_settings(), fence_margin_ms=4000)
        assert grant.expires_mono_ms is not None

        def jump(delta: int):
            def _jump() -> None:
                clock.mono = grant.expires_mono_ms - delta

            return _jump

        allowed = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, attempt_id="edge", client_order_id="cid-edge"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda _body: OutcomeView(status="FILLED"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
            on_persisted=jump(3000),
            settings=settings,
        )
        assert allowed.sent is True
        clock.mono = 5_000_000
        refused = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, attempt_id="short", client_order_id="cid-short"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda _body: OutcomeView(status="FILLED"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
            on_persisted=jump(2999),
            settings=settings,
        )
        assert refused.sent is False and refused.reason == "fence"
        state = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='short'").fetchone()
        assert state["state"] == "ABORTED"
        details = [
            str(row["detail_json"])
            for row in conn.execute("SELECT detail_json FROM assist_quick_event WHERE kind='refusal'")
        ]
        assert any('"fence_margin_ms":4000' in item for item in details)
    finally:
        conn.close()


def test_not_found_stays_unknown_and_late_fill_is_ingested(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        result = _send(conn, fp, clock, attempt(account_fp=fp), OutcomeView(not_found=True))
        assert result.state == "UNKNOWN_HELD"
        for _ in range(4):
            assert (
                ingest_outcome(conn, "attempt-1", OutcomeView(not_found=True), now_ms=clock.wall + 1)
                == "UNKNOWN_HELD"
            )
        row = conn.execute(
            "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
        ).fetchone()
        assert row["state"] == "UNKNOWN_HELD" and row["terminal_outcome"] is None
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_event WHERE kind='unknown'").fetchone()[0] == 1
        assert (
            ingest_outcome(conn, "attempt-1", OutcomeView(status="FILLED"), now_ms=clock.wall + 2, late=True)
            == "TERMINAL"
        )
        done = conn.execute(
            "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
        ).fetchone()
        assert done["state"] == "TERMINAL" and done["terminal_outcome"] == "FILLED"
    finally:
        conn.close()


def test_accepted_blocks_replacement_and_stale_attempt_is_not_resigned(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        signs: list[bytes] = []

        def signer(body: bytes) -> bytes:
            signs.append(body)
            return b"signed:" + body

        first = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp),
            build=lambda: b"body",
            signer=signer,
            sender=lambda _body: OutcomeView(status="PARTIALLY_FILLED"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        assert first.state == "ACCEPTED_NOT_TERMINAL"
        second = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, attempt_id="attempt-2", client_order_id="cid-2"),
            build=lambda: b"body",
            signer=signer,
            sender=lambda _body: OutcomeView(status="NEW"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        assert second.sent is False and second.reason == "not_terminal"
        assert len(signs) == 1
        again = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp),
            build=lambda: b"body-2",
            signer=signer,
            sender=lambda _body: OutcomeView(status="NEW"),
            signed_ts_ms=clock.wall + 1,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        assert again.reason == "stale_attempt" and again.sent is False
        assert len(signs) == 1
        stored = conn.execute(
            "SELECT dispatch_payload_hash FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
        ).fetchone()
        assert stored["dispatch_payload_hash"] == hashlib.sha256(b"signed:body").hexdigest()
    finally:
        conn.close()


def test_protective_and_close_duplicate_bounds(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        sent: list[str] = []

        def one(spec, close=None) -> None:
            result = run_fenced_dispatch(
                conn,
                spec,
                build=lambda: b"body",
                signer=lambda body: b"signed:" + body,
                sender=lambda _body: sent.append(spec.attempt_id) or OutcomeView(not_found=True),
                signed_ts_ms=clock.wall,
                recv_window_ms=5000,
                wall_ms=clock.wall_ms,
                mono_ms=clock.mono_ms,
                close=close,
            )
            if not result.sent:
                assert result.reason in {"protective_dup_max", "close_dup_max", "mixed"}

        for index in (1, 2, 3):
            one(
                attempt(
                    account_fp=fp,
                    attempt_id=f"sl-{index}",
                    intent_id="intent-sl",
                    leg="sl",
                    client_order_id=f"cid-sl-{index}",
                )
            )
        assert sent == ["sl-1", "sl-2"]
        good = _close()
        for index in (1, 2, 3):
            one(
                attempt(
                    account_fp=fp,
                    attempt_id=f"c-{index}",
                    intent_id="intent-c",
                    leg="close",
                    client_order_id=f"cid-c-{index}",
                ),
                good,
            )
        assert sent == ["sl-1", "sl-2", "c-1", "c-2"]
        mixed = run_fenced_dispatch(
            conn,
            attempt(
                account_fp=fp,
                attempt_id="c-mixed",
                intent_id="intent-c",
                leg="close",
                client_order_id="cid-c-mixed",
            ),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda _body: sent.append("mixed") or OutcomeView(not_found=True),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
            close=_close(mixed=True),
        )
        assert mixed.sent is False and mixed.reason == "mixed"
        assert "mixed" not in sent
        decision = leg_send_allowed(conn, venue="live", account_fp=fp, symbol="BTCUSDT", leg="tp1")
        assert decision.allowed
    finally:
        conn.close()


def test_planned_one_shot_and_flip_failure_sends_nothing(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        result = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, intent_id="intent-plan"),
            OutcomeView(status="FILLED"),
            with_planned=True,
        )
        assert result.sent is True
        slots = conn.execute(
            """
            SELECT planned_slot, planned_used, state, leg
            FROM assist_quick_attempt
            WHERE intent_id='intent-plan' AND planned_slot IS NOT NULL
            ORDER BY planned_slot
            """
        ).fetchall()
        assert [(row["planned_slot"], row["planned_used"], row["state"]) for row in slots] == [
            ("c0", 0, "PLANNED"),
            ("sl0", 0, "PLANNED"),
            ("sl1", 0, "PLANNED"),
        ]
        assert {row["leg"] for row in slots} == {"close", "sl"}
        assert stamp_intent(conn, identity(fp, intent_id="intent-plan"), clock.wall).ok
        sent: list[str] = []
        first = consume_planned(conn, "intent-plan:sl0", clock.wall + 1)
        if first.send:
            sent.append("sl0")
        assert first.send is True and first.reason == "ok"
        second = consume_planned(conn, "intent-plan:sl0", clock.wall + 2)
        if second.send:
            sent.append("sl0-again")
        assert second.send is False and second.reason == "not_unused"
        assert sent == ["sl0"]
        used = conn.execute(
            "SELECT planned_used FROM assist_quick_attempt WHERE attempt_id='intent-plan:sl0'"
        ).fetchone()
        assert int(used["planned_used"]) == 1
        degraded = conn.execute(
            "SELECT audit_degraded FROM assist_quick_identity WHERE intent_id='intent-plan'"
        ).fetchone()
        assert int(degraded["audit_degraded"]) == 1

        conn.execute(
            """
            CREATE TEMP TRIGGER abort_planned_flip
            BEFORE UPDATE OF planned_used ON assist_quick_attempt
            WHEN NEW.planned_used = 1
            BEGIN SELECT RAISE(ABORT, 'flip boom'); END
            """
        )
        failed = consume_planned(conn, "intent-plan:sl1", clock.wall + 3)
        if failed.send:
            sent.append("sl1")
        assert failed.send is False and failed.reason == "flip_failed"
        assert sent == ["sl0"]
        still = conn.execute(
            "SELECT planned_used FROM assist_quick_attempt WHERE attempt_id='intent-plan:sl1'"
        ).fetchone()
        assert int(still["planned_used"]) == 0
    finally:
        conn.close()


def test_direct_record_failure_does_not_leave_a_sendable_row(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        conn.execute(
            """
            CREATE TEMP TRIGGER abort_attempt_insert
            BEFORE INSERT ON assist_quick_attempt
            BEGIN SELECT RAISE(ABORT, 'persist down'); END
            """
        )
        recorded = record_attempt(
            conn,
            attempt(account_fp=fp),
            signed=b"signed:body",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert recorded.ok is False and recorded.reason == "persist_failed"
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_attempt").fetchone()[0] == 0
    finally:
        conn.close()


def test_late_materialisation_adopts_once_with_algo_prefix(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, client_order_id="cid-late"),
            OutcomeView(not_found=True),
        )
        attached = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="99",
            algo=False,
            intent_id="intent-1",
            leg="entry",
            now_ms=clock.wall + 5,
            client_order_id="cid-late",
        )
        assert attached.ok and attached.created is False and attached.exchange_order_id == "99"
        row = conn.execute(
            "SELECT state, exchange_order_id FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
        ).fetchone()
        assert row["state"] == "ACCEPTED_NOT_TERMINAL" and row["exchange_order_id"] == "99"
        conflict = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="100",
            algo=False,
            intent_id="intent-1",
            leg="entry",
            now_ms=clock.wall + 6,
            client_order_id="cid-late",
        )
        assert conflict.ok is False and conflict.reason == "conflict"
        created = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="12345",
            algo=True,
            intent_id="intent-1",
            leg="sl",
            now_ms=clock.wall + 7,
        )
        assert created.created is True and created.exchange_order_id == "algo:12345"
        again = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="algo:12345",
            algo=False,
            intent_id="intent-1",
            leg="sl",
            now_ms=clock.wall + 8,
        )
        assert again.created is False and again.attempt_id == created.attempt_id
        assert (
            conn.execute(
                """
            SELECT COUNT(*) FROM assist_quick_attempt
            WHERE exchange_order_id='algo:12345'
            """
            ).fetchone()[0]
            == 1
        )
        kinds = {str(item["kind"]) for item in conn.execute("SELECT kind FROM assist_quick_event").fetchall()}
        assert "adopt" in kinds and "unknown" in kinds
    finally:
        conn.close()
