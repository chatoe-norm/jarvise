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
    OutcomeView,
    load_fence_settings,
)
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    LeaseResult,
    acquire_symbol_lease,
    adopt_late_order,
    consume_planned,
    ingest_outcome,
    is_quick_client_id,
    leg_send_allowed,
    planned_client_id,
    quick_symbol_busy,
    record_attempt,
    release_lease,
    run_fenced_dispatch,
    stamp_intent,
)
from jarvise_assist.quick_live.settings_inert import inert_int
from jarvise_ingest.db import open_db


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


def test_quick_client_id_is_committed_before_send(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    client_id = planned_client_id("intent-1", "mkt")
    spec = attempt(account_fp=fp, client_order_id=client_id)
    try:

        def sender(_body: bytes) -> OutcomeView:
            other = open_db(tmp_path / "quick.db")
            try:
                row = other.execute(
                    """
                    SELECT client_order_id, exchange_order_id
                    FROM assist_quick_attempt WHERE attempt_id=?
                    """,
                    (spec.attempt_id,),
                ).fetchone()
                assert row is not None
                assert row["client_order_id"] == client_id
                assert is_quick_client_id(str(row["client_order_id"]))
                assert row["exchange_order_id"] is None
            finally:
                other.close()
            return OutcomeView(status="FILLED")

        result = run_fenced_dispatch(
            conn,
            spec,
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=sender,
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        assert result.sent is True
    finally:
        conn.close()


def test_swapped_persist_and_recheck_does_not_send(tmp_path: Path) -> None:
    """Persist then recheck. Swapping those two steps inside run_fenced_dispatch fails this.

    The first monotonic sample is inside the dispatch window and the second is not.
    Persist keeps the first and records the attempt. Recheck sees the second and
    aborts with ``fence``. A swapped recheck would pass, and persist would then
    refuse with ``margin``.
    """
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        assert grant.expires_mono_ms is not None
        sent: list[bytes] = []
        samples = 0

        def mono_ms() -> int:
            nonlocal samples
            samples += 1
            if samples == 1:
                return clock.mono
            return grant.expires_mono_ms or 0

        result = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, attempt_id="order-1", client_order_id="cid-order"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda body: sent.append(body) or OutcomeView(status="FILLED"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=mono_ms,
        )
        assert result.sent is False and result.reason == "fence"
        assert result.trace == ("build", "sign", "persist", "recheck")
        assert sent == []
        assert samples == 2
        stored = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='order-1'").fetchone()
        assert stored["state"] == "ABORTED"
    finally:
        conn.close()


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
        consumed = conn.execute(
            "SELECT state, planned_used FROM assist_quick_attempt WHERE attempt_id='intent-plan:sl0'"
        ).fetchone()
        assert consumed["state"] == "RECORDED" and int(consumed["planned_used"]) == 1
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
        failed = consume_planned(conn, "intent-plan:c0", clock.wall + 3)
        if failed.send:
            sent.append("sl1")
        assert failed.send is False and failed.reason == "flip_failed"
        assert sent == ["sl0"]
        still = conn.execute(
            "SELECT planned_used FROM assist_quick_attempt WHERE attempt_id='intent-plan:c0'"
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


def test_dispatch_clocks_are_sampled_inside_the_transaction(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        sent = False
        mono_inside: list[bool] = []
        wall_inside: list[bool] = []

        def wall_ms() -> int:
            if not sent:
                wall_inside.append(conn.in_transaction)
            return clock.wall

        def mono_ms() -> int:
            if not sent:
                mono_inside.append(conn.in_transaction)
            return clock.mono

        def sender(body: bytes) -> OutcomeView:
            nonlocal sent
            sent = True
            assert body == b"signed:body"
            return OutcomeView(status="FILLED")

        result = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, attempt_id="clk-1", client_order_id="cid-clk"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=sender,
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=wall_ms,
            mono_ms=mono_ms,
        )
        assert result.sent is True
        assert mono_inside == [True, True]
        assert wall_inside == [True, True]
    finally:
        conn.close()


def test_consumed_planned_outcome_occupies_the_symbol(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        recorded = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, intent_id="intent-fb", client_order_id="cid-fb"),
            OutcomeView(status="FILLED"),
            with_planned=True,
        )
        assert recorded.sent is True
        assert stamp_intent(conn, identity(fp, intent_id="intent-fb"), clock.wall).ok
        flipped = consume_planned(conn, "intent-fb:sl0", clock.wall + 1)
        assert flipped.send is True and flipped.reason == "ok"
        row = conn.execute(
            "SELECT state, planned_used FROM assist_quick_attempt WHERE attempt_id='intent-fb:sl0'"
        ).fetchone()
        assert row["state"] == "RECORDED" and int(row["planned_used"]) == 1
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
        state = ingest_outcome(
            conn,
            "intent-fb:sl0",
            OutcomeView(transport="timeout"),
            now_ms=clock.wall + 2,
        )
        assert state == "UNKNOWN_HELD"
        held = conn.execute(
            "SELECT state FROM assist_quick_attempt WHERE attempt_id='intent-fb:sl0'"
        ).fetchone()
        assert held["state"] == "UNKNOWN_HELD"
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
    finally:
        conn.close()


def test_attach_promotes_a_consumed_planned_row(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        recorded = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, intent_id="intent-ad", client_order_id="cid-ad"),
            OutcomeView(status="FILLED"),
            with_planned=True,
        )
        assert recorded.sent is True
        assert stamp_intent(conn, identity(fp, intent_id="intent-ad"), clock.wall).ok
        flipped = consume_planned(conn, "intent-ad:sl0", clock.wall + 1)
        assert flipped.send is True
        client = conn.execute(
            "SELECT client_order_id FROM assist_quick_attempt WHERE attempt_id='intent-ad:sl0'"
        ).fetchone()
        attached = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="78",
            algo=False,
            intent_id="intent-ad",
            leg="sl",
            now_ms=clock.wall + 2,
            client_order_id=str(client["client_order_id"]),
        )
        assert attached.ok and attached.attempt_id == "intent-ad:sl0"
        adopted = conn.execute(
            "SELECT state, exchange_order_id FROM assist_quick_attempt WHERE attempt_id='intent-ad:sl0'"
        ).fetchone()
        assert adopted["state"] == "ACCEPTED_NOT_TERMINAL" and adopted["exchange_order_id"] == "78"
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
    finally:
        conn.close()


def test_second_planned_consume_past_protective_dup_max_is_refused(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        entry = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, intent_id="intent-dup", client_order_id="cid-entry"),
            OutcomeView(status="FILLED"),
            with_planned=True,
        )
        assert entry.sent is True
        assert stamp_intent(conn, identity(fp, intent_id="intent-dup"), clock.wall).ok
        for index in (1, 2):
            sent = _send(
                conn,
                fp,
                clock,
                attempt(
                    account_fp=fp,
                    attempt_id=f"sl-live-{index}",
                    intent_id="intent-dup",
                    leg="sl",
                    client_order_id=f"cid-sl-live-{index}",
                ),
                OutcomeView(not_found=True),
            )
            assert sent.state == "UNKNOWN_HELD"
        refused = consume_planned(conn, "intent-dup:sl0", clock.wall + 1)
        assert refused.send is False and refused.reason == "protective_dup_max"
        untouched = conn.execute(
            "SELECT state, planned_used FROM assist_quick_attempt WHERE attempt_id='intent-dup:sl0'"
        ).fetchone()
        assert untouched["state"] == "PLANNED" and int(untouched["planned_used"]) == 0
    finally:
        conn.close()


def test_missing_identity_does_not_undo_a_planned_consume(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        recorded = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, intent_id="intent-gap", client_order_id="cid-gap"),
            OutcomeView(status="FILLED"),
            with_planned=True,
        )
        assert recorded.sent is True
        release = conn.execute("SELECT COUNT(*) FROM assist_quick_identity").fetchone()[0]
        assert release == 0
        flipped = consume_planned(conn, "intent-gap:sl0", clock.wall + 1)
        assert flipped.send is True and flipped.reason == "ok"
        row = conn.execute(
            "SELECT state, planned_used FROM assist_quick_attempt WHERE attempt_id='intent-gap:sl0'"
        ).fetchone()
        assert row["state"] == "RECORDED" and int(row["planned_used"]) == 1
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_identity").fetchone()[0] == 0
        events = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE attempt_id='intent-gap:sl0'"
        ).fetchall()
        assert any(
            item["detail_json"] is not None and "audit_degraded" in item["detail_json"] for item in events
        )
    finally:
        conn.close()


def test_consume_planned_does_not_require_the_lease(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        recorded = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, intent_id="intent-free", client_order_id="cid-free"),
            OutcomeView(status="FILLED"),
            with_planned=True,
        )
        assert recorded.sent is True
        assert stamp_intent(conn, identity(fp, intent_id="intent-free"), clock.wall).ok
        assert grant.epoch is not None
        released = release_lease(conn, "live", fp, "BTCUSDT", "entry-1", grant.epoch, clock.wall + 1)
        assert released.ok
        flipped = consume_planned(conn, "intent-free:sl0", clock.wall + 2)
        assert flipped.send is True
        row = conn.execute(
            "SELECT state, planned_used FROM assist_quick_attempt WHERE attempt_id='intent-free:sl0'"
        ).fetchone()
        assert row["state"] == "RECORDED" and int(row["planned_used"]) == 1
    finally:
        conn.close()


def test_accepted_attempt_is_not_downgraded_by_a_later_timeout(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        sent = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, attempt_id="keep-1", client_order_id="cid-keep"),
            OutcomeView(status="NEW"),
        )
        assert sent.state == "ACCEPTED_NOT_TERMINAL"
        before = conn.execute("SELECT COUNT(*) FROM assist_quick_event WHERE kind='unknown'").fetchone()[0]
        later = ingest_outcome(
            conn,
            "keep-1",
            OutcomeView(transport="timeout"),
            now_ms=clock.wall + 5,
        )
        assert later == "ACCEPTED_NOT_TERMINAL"
        row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='keep-1'").fetchone()
        assert row["state"] == "ACCEPTED_NOT_TERMINAL"
        after = conn.execute("SELECT COUNT(*) FROM assist_quick_event WHERE kind='unknown'").fetchone()[0]
        assert after == before
        assert (
            ingest_outcome(conn, "keep-1", OutcomeView(status="FILLED"), now_ms=clock.wall + 6) == "TERMINAL"
        )
    finally:
        conn.close()


def test_sender_exception_is_recorded_unknown_then_reraised(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        calls: list[bytes] = []

        def sender(body: bytes) -> OutcomeView:
            calls.append(body)
            raise RuntimeError("socket blew up")

        with pytest.raises(RuntimeError, match="socket blew up"):
            run_fenced_dispatch(
                conn,
                attempt(account_fp=fp, attempt_id="boom-1", client_order_id="cid-boom"),
                build=lambda: b"body",
                signer=lambda body: b"signed:" + body,
                sender=sender,
                signed_ts_ms=clock.wall,
                recv_window_ms=5000,
                wall_ms=clock.wall_ms,
                mono_ms=clock.mono_ms,
            )
        assert calls == [b"signed:body"]
        row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='boom-1'").fetchone()
        assert row["state"] == "UNKNOWN_HELD"
    finally:
        conn.close()


def test_adopting_an_aborted_attempt_occupies_the_symbol(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        aborted = record_attempt(
            conn,
            attempt(account_fp=fp, attempt_id="ab-1", client_order_id="cid-ab", holder="nobody", epoch=1),
            signed=b"signed:ab",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert aborted.ok is False
        stored = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='ab-1'").fetchone()
        assert stored["state"] == "ABORTED"
        blind = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="502",
            algo=False,
            intent_id="intent-1",
            leg="entry",
            now_ms=clock.wall + 1,
            client_order_id="cid-ab",
        )
        assert blind.ok and blind.attempt_id == "ab-1"
        blind_row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='ab-1'").fetchone()
        assert blind_row["state"] == "UNKNOWN_HELD"
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
        alerts = conn.execute(
            "SELECT kind FROM assist_quick_event WHERE attempt_id='ab-1' AND kind='alert'"
        ).fetchall()
        assert alerts

        unknown = record_attempt(
            conn,
            attempt(
                account_fp=fp,
                attempt_id="ab-2",
                client_order_id="cid-ab-2",
                holder="nobody",
                epoch=1,
                leg="sl",
            ),
            signed=b"signed:ab2",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert unknown.ok is False
        known = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="501",
            algo=False,
            intent_id="intent-1",
            leg="sl",
            now_ms=clock.wall + 2,
            client_order_id="cid-ab-2",
            status="NEW",
        )
        assert known.ok and known.attempt_id == "ab-2"
        known_row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='ab-2'").fetchone()
        assert known_row["state"] == "ACCEPTED_NOT_TERMINAL"
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
    finally:
        conn.close()


def test_unknown_or_accepted_entry_blocks_the_other_entry_leg(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        market = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, attempt_id="mkt-1", client_order_id="cid-mkt"),
            OutcomeView(not_found=True),
        )
        assert market.state == "UNKNOWN_HELD"
        blocked = leg_send_allowed(conn, venue="live", account_fp=fp, symbol="BTCUSDT", leg="limit")
        assert blocked.allowed is False and blocked.reason == "no_duplicate"
        refused = record_attempt(
            conn,
            attempt(
                account_fp=fp,
                attempt_id="lim-btc",
                client_order_id="cid-lim-btc",
                leg="limit",
            ),
            signed=b"signed:limit",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert refused.ok is False and refused.reason == "no_duplicate"
        assert (
            conn.execute("SELECT COUNT(*) FROM assist_quick_attempt WHERE attempt_id='lim-btc'").fetchone()[0]
            == 0
        )

        eth = acquire_symbol_lease(
            conn, "live", fp, "ETHUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
        )
        assert eth.ok
        limit = _send(
            conn,
            fp,
            clock,
            attempt(
                account_fp=fp,
                attempt_id="lim-eth",
                intent_id="intent-lim",
                leg="limit",
                client_order_id="cid-lim-eth",
                symbol="ETHUSDT",
            ),
            OutcomeView(status="NEW"),
        )
        assert limit.state == "ACCEPTED_NOT_TERMINAL"
        blocked_entry = leg_send_allowed(conn, venue="live", account_fp=fp, symbol="ETHUSDT", leg="entry")
        assert blocked_entry.allowed is False and blocked_entry.reason == "not_terminal"

        sol = acquire_symbol_lease(
            conn, "live", fp, "SOLUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
        )
        assert sol.ok
        filled = _send(
            conn,
            fp,
            clock,
            attempt(
                account_fp=fp,
                attempt_id="mkt-sol",
                intent_id="intent-sol",
                client_order_id="cid-sol",
                symbol="SOLUSDT",
            ),
            OutcomeView(status="FILLED"),
        )
        assert filled.state == "TERMINAL"
        allowed = leg_send_allowed(conn, venue="live", account_fp=fp, symbol="SOLUSDT", leg="limit")
        assert allowed.allowed is True
    finally:
        conn.close()


def test_cancel_records_with_a_target_and_rejects_without_one(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        missing = record_attempt(
            conn,
            attempt(account_fp=fp, attempt_id="can-none", client_order_id="cid-can-none", leg="cancel"),
            signed=b"signed:cancel",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert missing.ok is False and missing.reason == "cancel_target"
        assert (
            conn.execute("SELECT COUNT(*) FROM assist_quick_attempt WHERE attempt_id='can-none'").fetchone()[
                0
            ]
            == 0
        )
        recorded = record_attempt(
            conn,
            AttemptSpec(
                attempt_id="can-1",
                intent_id="intent-can",
                venue="live",
                account_fp=fp,
                symbol="BTCUSDT",
                leg="cancel",
                leg_gen=0,
                position_gen=0,
                client_order_id="cid-can-1",
                holder="entry-1",
                epoch=1,
                target_exchange_order_id="4242",
            ),
            signed=b"signed:cancel-1",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert recorded.ok is True and recorded.reason == "recorded"
        row = conn.execute(
            """
            SELECT state, exchange_order_id, target_client_order_id, target_exchange_order_id
            FROM assist_quick_attempt WHERE attempt_id='can-1'
            """
        ).fetchone()
        assert row["state"] == "RECORDED"
        assert row["exchange_order_id"] is None
        assert row["target_client_order_id"] is None
        assert row["target_exchange_order_id"] == "4242"

        eth = acquire_symbol_lease(
            conn, "live", fp, "ETHUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
        )
        assert eth.ok
        by_client = record_attempt(
            conn,
            AttemptSpec(
                attempt_id="can-2",
                intent_id="intent-can-2",
                venue="live",
                account_fp=fp,
                symbol="ETHUSDT",
                leg="cancel",
                leg_gen=0,
                position_gen=0,
                client_order_id="cid-can-2",
                holder="entry-1",
                epoch=1,
                target_client_order_id="cid-target",
            ),
            signed=b"signed:cancel-2",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert by_client.ok is True
        client_row = conn.execute(
            """
            SELECT exchange_order_id, target_client_order_id, target_exchange_order_id
            FROM assist_quick_attempt WHERE attempt_id='can-2'
            """
        ).fetchone()
        assert client_row["exchange_order_id"] is None
        assert client_row["target_client_order_id"] == "cid-target"
        assert client_row["target_exchange_order_id"] is None

        adopted = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="77",
            algo=False,
            intent_id="intent-can",
            leg="cancel",
            now_ms=clock.wall + 1,
        )
        assert adopted.ok is True and adopted.created is True
        adopted_row = conn.execute(
            """
            SELECT exchange_order_id, target_exchange_order_id, state
            FROM assist_quick_attempt WHERE attempt_id=?
            """,
            (adopted.attempt_id,),
        ).fetchone()
        assert adopted_row["exchange_order_id"] is None
        assert adopted_row["target_exchange_order_id"] == "77"
        again = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="77",
            algo=False,
            intent_id="intent-can",
            leg="cancel",
            now_ms=clock.wall + 2,
        )
        assert again.created is False and again.attempt_id == adopted.attempt_id
    finally:
        conn.close()


def test_takeover_between_persist_and_recheck_aborts_the_unsent_attempt(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        assert grant.expires_at_ms is not None
        calls: list[bytes] = []
        taken: list[LeaseResult] = []
        promoted: list[str] = []

        def on_persisted() -> None:
            result = acquire_symbol_lease(
                conn,
                "live",
                fp,
                "BTCUSDT",
                "guard-1",
                grant.expires_at_ms + inert_int("quick_fence_margin_ms"),
                clock.mono,
                purpose="guard",
            )
            taken.append(result)
            row = conn.execute(
                "SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
            ).fetchone()
            promoted.append(str(row["state"]))

        result = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda body: calls.append(body) or OutcomeView(status="NEW"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
            on_persisted=on_persisted,
        )
        lease = taken[0]
        assert lease.ok is True and lease.reason == "takeover"
        assert lease.epoch is not None
        assert promoted == ["UNKNOWN_HELD"]
        assert result.sent is False and result.reason == "fence"
        assert calls == []
        final = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-1'").fetchone()
        assert final["state"] == "ABORTED"
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is False
        released = release_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "guard-1",
            lease.epoch,
            grant.expires_at_ms,
        )
        assert released.ok
        fresh = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "entry-2",
            grant.expires_at_ms,
            clock.mono,
            purpose="entry",
        )
        assert fresh.ok is True and fresh.reason == "acquire"
    finally:
        conn.close()


def test_unused_planned_row_adopted_from_the_exchange_cannot_be_consumed(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        recorded = _send(
            conn,
            fp,
            clock,
            attempt(account_fp=fp, intent_id="intent-late", client_order_id="cid-late"),
            OutcomeView(status="FILLED"),
            with_planned=True,
        )
        assert recorded.sent is True
        sl0 = planned_client_id("intent-late", "sl0")
        unknown = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="55",
            algo=False,
            intent_id="intent-late",
            leg="sl",
            now_ms=clock.wall + 1,
            client_order_id=sl0,
        )
        assert unknown.ok and unknown.attempt_id == "intent-late:sl0"
        row = conn.execute(
            "SELECT state, planned_used, exchange_order_id FROM assist_quick_attempt WHERE attempt_id='intent-late:sl0'"
        ).fetchone()
        assert row["state"] == "UNKNOWN_HELD" and int(row["planned_used"]) == 1
        assert row["exchange_order_id"] == "55"
        consumed = consume_planned(conn, "intent-late:sl0", clock.wall + 2)
        assert consumed.send is False and consumed.reason == "not_unused"

        sl1 = planned_client_id("intent-late", "sl1")
        accepted = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="56",
            algo=False,
            intent_id="intent-late",
            leg="sl",
            now_ms=clock.wall + 3,
            client_order_id=sl1,
            status="NEW",
        )
        assert accepted.ok and accepted.attempt_id == "intent-late:sl1"
        other = conn.execute(
            "SELECT state, planned_used FROM assist_quick_attempt WHERE attempt_id='intent-late:sl1'"
        ).fetchone()
        assert other["state"] == "ACCEPTED_NOT_TERMINAL" and int(other["planned_used"]) == 1
        again = consume_planned(conn, "intent-late:sl1", clock.wall + 4)
        assert again.send is False and again.reason == "not_unused"
    finally:
        conn.close()
