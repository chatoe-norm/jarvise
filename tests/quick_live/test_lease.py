"""Symbol lease, busy check, stamp, and crash recovery. No network."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from tests.quick_live.support import (
    LIVE_MAIN_FP,
    NEW_READ_FP,
    NEW_TRADE_FP,
    READ_FP,
    TRADE_FP,
    Clock,
    arm,
    attempt,
    connect,
    identity,
)

from jarvise_assist.quick_live.fence import OutcomeView, lease_invariant_holds, load_fence_settings
from jarvise_assist.quick_live.repo import (
    LeaseResult,
    acquire_symbol_lease,
    confirm_rotation,
    quick_symbol_busy,
    record_attempt,
    release_lease,
    renew_lease,
    run_fenced_dispatch,
    set_account_label,
    set_intent_state,
    stamp_intent,
    transfer_lease_to_guard,
    verify_stamp,
)
from jarvise_assist.quick_live.settings_inert import inert_int
from jarvise_ingest.db import open_db


def _grant(conn: sqlite3.Connection, fp: str, holder: str = "entry-1", *, purpose: str = "entry"):
    clock = Clock(1_000_000, 5_000_000)
    return clock, acquire_symbol_lease(
        conn, "live", fp, "BTCUSDT", holder, clock.wall, clock.mono, purpose=purpose
    )


def test_acquire_renew_release_and_epoch_survives_release(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        clock, grant = _grant(conn, fp)
        assert grant.ok and grant.epoch == 1 and grant.reason == "acquire"
        renewed = renew_lease(conn, "live", fp, "BTCUSDT", "entry-1", 1, clock.wall + 100, clock.mono + 100)
        assert renewed.ok and renewed.epoch == 1
        assert renewed.expires_at_ms == clock.wall + 100 + 15_000
        stale = renew_lease(conn, "live", fp, "BTCUSDT", "other", 1, clock.wall + 200, clock.mono)
        assert stale.ok is False and stale.reason == "not_holder"
        wrong_epoch = renew_lease(conn, "live", fp, "BTCUSDT", "entry-1", 9, clock.wall + 200, clock.mono)
        assert wrong_epoch.ok is False and wrong_epoch.reason == "stale_epoch"
        released = release_lease(conn, "live", fp, "BTCUSDT", "entry-1", 1, clock.wall + 300)
        assert released.ok and released.epoch == 1
        row = conn.execute("SELECT epoch, holder_id FROM assist_quick_lease").fetchone()
        assert row is not None and int(row["epoch"]) == 1 and row["holder_id"] is None
        again = acquire_symbol_lease(
            conn, "live", fp, "BTCUSDT", "entry-2", clock.wall + 400, clock.mono, purpose="entry"
        )
        assert again.ok and again.epoch == 2 and again.reason == "acquire"
        kinds = {str(item["kind"]) for item in conn.execute("SELECT kind FROM assist_quick_event").fetchall()}
        assert {"acquire", "renew", "release", "refusal"} <= kinds
    finally:
        conn.close()


def test_other_holder_refused_until_expiry_then_takeover_bumps_epoch(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        clock, grant = _grant(conn, fp)
        assert grant.expires_at_ms is not None
        blocked = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "btcusdt",
            "entry-2",
            grant.expires_at_ms - 1,
            clock.mono,
            purpose="entry",
        )
        assert blocked.ok is False and blocked.reason == "held"
        assert conn.execute("SELECT epoch FROM assist_quick_lease").fetchone()["epoch"] == 1
        taken = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "guard-1",
            grant.expires_at_ms + inert_int("quick_fence_margin_ms"),
            clock.mono + 1,
            purpose="guard",
        )
        assert taken.ok and taken.epoch == 2 and taken.reason == "takeover"
        detail = conn.execute("SELECT detail_json FROM assist_quick_event WHERE kind='takeover'").fetchone()
        assert detail is not None
        assert json.loads(detail["detail_json"])["takeover_budget_s"] == 2
        old = renew_lease(conn, "live", fp, "BTCUSDT", "entry-1", 1, grant.expires_at_ms + 1, 1)
        assert old.ok is False and old.reason == "stale_epoch"
    finally:
        conn.close()


def test_handoff_bumps_epoch_in_one_step(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        clock, grant = _grant(conn, fp)
        handoff = transfer_lease_to_guard(
            conn, "live", fp, "BTCUSDT", "entry-1", 1, "guard-1", clock.wall + 50, clock.mono + 50
        )
        assert handoff.ok and handoff.epoch == 2 and handoff.reason == "handoff"
        row = conn.execute("SELECT holder_id, epoch FROM assist_quick_lease").fetchone()
        assert row["holder_id"] == "guard-1" and int(row["epoch"]) == 2
        refused = record_attempt(
            conn,
            attempt(account_fp=fp, attempt_id="old-1", holder="entry-1", epoch=1),
            signed=b"signed-old",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall + 50,
            now_mono_ms=clock.mono + 50,
        )
        assert refused.ok is False and refused.reason == "stale_epoch"
        stored = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='old-1'").fetchone()
        assert stored["state"] == "ABORTED"
    finally:
        conn.close()


def test_one_quick_per_symbol_including_flat_unknown_and_main_ignored(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        assert fp != LIVE_MAIN_FP
        conn.execute(
            """
            INSERT INTO assist_exec_intent (
                id, kind, symbol, side, preview_json, created_at_ms, expires_at_ms, status
            ) VALUES ('main-1', 'entry', 'BTCUSDT', 'long', '{}', 1, 2, 'confirmed')
            """
        )
        conn.commit()
        before = conn.execute("SELECT COUNT(*) FROM assist_exec_intent").fetchone()[0]
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is False
        set_intent_state(
            conn,
            intent_id="intent-busy",
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            state="WORKING_LIMIT",
            position_flat=False,
            now_ms=10,
        )
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
        busy = acquire_symbol_lease(conn, "live", fp, "BTCUSDT", "entry-1", 20, 20, purpose="entry")
        assert busy.ok is False and busy.reason == "busy"
        set_intent_state(
            conn,
            intent_id="intent-busy",
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            state="FLAT",
            position_flat=True,
            now_ms=30,
        )
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is False
        clock, grant = _grant(conn, fp)
        assert grant.ok
        run_fenced_dispatch(
            conn,
            attempt(account_fp=fp),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda _body: OutcomeView(not_found=True),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        release_lease(conn, "live", fp, "BTCUSDT", "entry-1", 1, clock.wall + 1)
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
        refused = acquire_symbol_lease(
            conn, "live", fp, "BTCUSDT", "entry-2", clock.wall + 2, clock.mono, purpose="entry"
        )
        assert refused.ok is False and refused.reason == "busy"
        assert conn.execute("SELECT COUNT(*) FROM assist_exec_intent").fetchone()[0] == before
        stamped = stamp_intent(conn, identity(fp), clock.wall + 3)
        assert stamped.ok
        origin = conn.execute("SELECT origin FROM assist_quick_identity").fetchone()
        assert origin["origin"] == "quick"
        assert conn.execute("SELECT COUNT(*) FROM assist_exec_intent").fetchone()[0] == before
    finally:
        conn.close()


def test_accepted_not_terminal_blocks_entry_while_flat(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        clock, grant = _grant(conn, fp)
        assert grant.ok
        sent = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, attempt_id="acc-1", client_order_id="cid-acc"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda _body: OutcomeView(status="NEW"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        assert sent.state == "ACCEPTED_NOT_TERMINAL"
        set_intent_state(
            conn,
            intent_id="intent-1",
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            state="FLAT",
            position_flat=True,
            now_ms=clock.wall,
        )
        release_lease(conn, "live", fp, "BTCUSDT", "entry-1", 1, clock.wall + 1)
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
        refused = acquire_symbol_lease(
            conn, "live", fp, "BTCUSDT", "entry-2", clock.wall + 2, clock.mono, purpose="entry"
        )
        assert refused.reason == "busy"
    finally:
        conn.close()


def test_stamp_refuses_until_armed_and_verify_ignores_key_fingerprints(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        bare = stamp_intent(conn, identity("a" * 32), 1)
        assert bare.ok is False and bare.reason == "not_armed"
        fp = arm(conn, label="Main").account_fp
        assert fp == LIVE_MAIN_FP
        blob = "|".join(
            "" if value is None else str(value)
            for value in conn.execute("SELECT * FROM assist_quick_account").fetchone()
        )
        assert "Main" not in blob
        stamped = stamp_intent(conn, identity(fp or ""), 2)
        assert stamped.ok
        good = verify_stamp(
            identity(fp or "", trade_key_fp="c" * 32, read_key_fp="d" * 32),
            venue="live",
            account_fp=fp or "",
            trade_key_id="trade-a",
            read_key_id="read-a",
            credential_era=0,
            cfg_version=3,
        )
        assert good.ok
        assert (
            verify_stamp(
                identity(fp or ""),
                venue="demo",
                account_fp=fp or "",
                trade_key_id="trade-a",
                read_key_id="read-a",
                credential_era=0,
                cfg_version=3,
            ).reason
            == "venue"
        )
        assert (
            verify_stamp(
                identity(fp or ""),
                venue="live",
                account_fp="b" * 32,
                trade_key_id="trade-a",
                read_key_id="read-a",
                credential_era=0,
                cfg_version=3,
            ).reason
            == "fingerprint"
        )
        assert (
            verify_stamp(
                identity(fp or ""),
                venue="live",
                account_fp=fp or "",
                trade_key_id="other",
                read_key_id="read-a",
                credential_era=0,
                cfg_version=3,
            ).reason
            == "key_id"
        )
        assert (
            verify_stamp(
                identity(fp or ""),
                venue="live",
                account_fp=fp or "",
                trade_key_id="trade-a",
                read_key_id="read-a",
                credential_era=1,
                cfg_version=3,
            ).reason
            == "credential_era"
        )
        assert (
            verify_stamp(
                identity(fp or ""),
                venue="live",
                account_fp=fp or "",
                trade_key_id="trade-a",
                read_key_id="read-a",
                credential_era=0,
                cfg_version=4,
            ).reason
            == "cfg_version"
        )
    finally:
        conn.close()


def test_restart_keeps_lease_until_expiry_and_takeover_inherits_unknown(tmp_path: Path) -> None:
    path = tmp_path / "crash.db"
    conn = open_db(path)
    fp = arm(conn).account_fp or ""
    clock, grant = _grant(conn, fp)
    assert grant.expires_at_ms is not None
    calls: list[bytes] = []

    def sender(body: bytes) -> OutcomeView:
        calls.append(body)
        raise TimeoutError

    first = run_fenced_dispatch(
        conn,
        attempt(account_fp=fp),
        build=lambda: b"body",
        signer=lambda body: b"signed:" + body,
        sender=sender,
        signed_ts_ms=clock.wall,
        recv_window_ms=5000,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    assert first.sent is True and first.state == "UNKNOWN_HELD"
    conn.close()

    again = open_db(path)
    try:
        row = again.execute("SELECT epoch, holder_id, expires_at_ms FROM assist_quick_lease").fetchone()
        assert int(row["epoch"]) == 1
        assert row["holder_id"] == "entry-1"
        assert int(row["expires_at_ms"]) == grant.expires_at_ms
        held = acquire_symbol_lease(
            again,
            "live",
            fp,
            "BTCUSDT",
            "guard-1",
            grant.expires_at_ms - 1,
            1,
            purpose="guard",
        )
        assert held.ok is False and held.reason == "held"
        taken = acquire_symbol_lease(
            again,
            "live",
            fp,
            "BTCUSDT",
            "guard-1",
            grant.expires_at_ms + inert_int("quick_fence_margin_ms"),
            1,
            purpose="guard",
        )
        assert taken.ok and taken.epoch == 2
        assert taken.inherited_attempt_ids == ("attempt-1",)
        assert taken.inherited_legs == ("entry",)
        resent = run_fenced_dispatch(
            again,
            attempt(
                account_fp=fp,
                attempt_id="attempt-2",
                client_order_id="cid-2",
                holder="guard-1",
                epoch=2,
            ),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=sender,
            signed_ts_ms=grant.expires_at_ms,
            recv_window_ms=5000,
            wall_ms=lambda: grant.expires_at_ms or 0,
            mono_ms=lambda: 1,
        )
        assert resent.sent is False and resent.reason == "no_duplicate"
        assert calls == [b"signed:body"]
    finally:
        again.close()


class _SendCrash(BaseException):
    """Process death after the signed bytes were handed to the sender."""


def test_crash_after_send_before_ingest_is_inherited(tmp_path: Path) -> None:
    path = tmp_path / "crash-recorded.db"
    conn = open_db(path)
    fp = arm(conn).account_fp or ""
    clock, grant = _grant(conn, fp)
    assert grant.expires_at_ms is not None
    calls: list[bytes] = []

    def sender(body: bytes) -> OutcomeView:
        calls.append(body)
        raise _SendCrash()

    with pytest.raises(_SendCrash):
        run_fenced_dispatch(
            conn,
            attempt(account_fp=fp),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=sender,
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
    assert calls == [b"signed:body"]
    conn.close()

    again = open_db(path)
    try:
        stored = again.execute(
            "SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
        ).fetchone()
        assert stored["state"] == "RECORDED"
        assert quick_symbol_busy(again, "live", fp, "BTCUSDT") is True
        taken = acquire_symbol_lease(
            again,
            "live",
            fp,
            "BTCUSDT",
            "guard-1",
            grant.expires_at_ms + inert_int("quick_fence_margin_ms"),
            1,
            purpose="guard",
        )
        assert taken.ok and taken.epoch == 2
        assert taken.inherited_attempt_ids == ("attempt-1",)
        assert taken.inherited_legs == ("entry",)
        promoted = again.execute(
            "SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
        ).fetchone()
        assert promoted["state"] == "UNKNOWN_HELD"
        assert quick_symbol_busy(again, "live", fp, "BTCUSDT") is True
        unknown = again.execute(
            """
            SELECT detail_json FROM assist_quick_event
            WHERE kind='unknown' AND attempt_id='attempt-1'
            """
        ).fetchone()
        assert unknown is not None
        resent = run_fenced_dispatch(
            again,
            attempt(
                account_fp=fp,
                attempt_id="attempt-2",
                client_order_id="cid-2",
                holder="guard-1",
                epoch=2,
            ),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=sender,
            signed_ts_ms=grant.expires_at_ms,
            recv_window_ms=5000,
            wall_ms=lambda: (taken.expires_at_ms or 0) - 1,
            mono_ms=lambda: 1,
        )
        assert resent.sent is False
        assert calls == [b"signed:body"]
    finally:
        again.close()


def test_handoff_promotes_sent_attempts_from_the_older_epoch(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        clock, grant = _grant(conn, fp)
        assert grant.ok
        recorded = record_attempt(
            conn,
            attempt(account_fp=fp),
            signed=b"signed:body",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert recorded.ok
        conn.execute("UPDATE assist_quick_attempt SET state='SENT' WHERE attempt_id='attempt-1'")
        conn.commit()
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
        handoff = transfer_lease_to_guard(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "entry-1",
            1,
            "guard-1",
            clock.wall + 20,
            clock.mono + 20,
        )
        assert handoff.ok and handoff.epoch == 2
        assert handoff.inherited_attempt_ids == ("attempt-1",)
        assert handoff.inherited_legs == ("entry",)
        row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-1'").fetchone()
        assert row["state"] == "UNKNOWN_HELD"
        event = conn.execute(
            "SELECT kind FROM assist_quick_event WHERE attempt_id='attempt-1' AND kind='unknown'"
        ).fetchone()
        assert event is not None
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
    finally:
        conn.close()


def test_same_holder_reacquire_bumps_epoch_and_resets_monotonic_expiry(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        clock, grant = _grant(conn, fp)
        assert grant.ok and grant.epoch == 1
        assert grant.expires_mono_ms == clock.mono + 15_000
        restart_mono = 80
        again = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "entry-1",
            clock.wall + 10,
            restart_mono,
            purpose="entry",
        )
        assert again.ok and again.epoch == 2
        assert again.expires_mono_ms == restart_mono + 15_000
        assert again.expires_at_ms == clock.wall + 10 + 15_000
        stale = record_attempt(
            conn,
            attempt(account_fp=fp, attempt_id="old-epoch", client_order_id="cid-old", epoch=1),
            signed=b"signed:old",
            signed_ts_ms=clock.wall + 10,
            recv_window_ms=5000,
            now_wall_ms=clock.wall + 10,
            now_mono_ms=restart_mono,
        )
        assert stale.ok is False and stale.reason == "stale_epoch"
    finally:
        conn.close()


def test_any_non_flat_intent_occupies_the_symbol(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        for state in ("OPEN", "PROTECTED", "CLAIMED", "ENTRY_ATTEMPTED"):
            set_intent_state(
                conn,
                intent_id="intent-open",
                venue="live",
                account_fp=fp,
                symbol="BTCUSDT",
                state=state,
                position_flat=False,
                now_ms=10,
            )
            assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is True
            refused = acquire_symbol_lease(conn, "live", fp, "BTCUSDT", "entry-1", 20, 20, purpose="entry")
            assert refused.ok is False and refused.reason == "busy"
            set_intent_state(
                conn,
                intent_id="intent-open",
                venue="live",
                account_fp=fp,
                symbol="BTCUSDT",
                state="FLAT",
                position_flat=True,
                now_ms=30,
            )
            assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is False
    finally:
        conn.close()


def test_lease_invariant_fails_closed(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        bad = replace(
            load_fence_settings(),
            guard_lease_ms=10_000,
            dispatch_valid_ms=10_000,
            lease_renew_s=60,
        )
        assert lease_invariant_holds(bad) is False
        with pytest.raises(ValueError, match="lease invariant"):
            acquire_symbol_lease(conn, "live", fp, "BTCUSDT", "entry-1", 1, 1, settings=bad)
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_lease").fetchone()[0] == 0
    finally:
        conn.close()


def test_confirm_rotation_requires_pending_flag(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        refused = confirm_rotation(conn, "live", NEW_TRADE_FP, NEW_READ_FP, 5_000)
        assert refused.ok is False and refused.reason == "not_pending"
        row = conn.execute(
            "SELECT credential_era, trade_key_fp, rotation_pending FROM assist_quick_account"
        ).fetchone()
        assert int(row["credential_era"]) == 0
        assert row["trade_key_fp"] == TRADE_FP
        assert int(row["rotation_pending"]) == 0
        assert fp
    finally:
        conn.close()


def test_same_holder_entry_reacquire_refuses_while_the_symbol_is_busy(tmp_path: Path) -> None:
    """A restarted entry worker resumes on the guard path, not a fresh entry acquire."""
    conn = connect(tmp_path)
    try:
        fp = arm(conn).account_fp or ""
        clock, grant = _grant(conn, fp)
        assert grant.ok and grant.epoch == 1
        set_intent_state(
            conn,
            intent_id="intent-open",
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            state="OPEN",
            position_flat=False,
            now_ms=clock.wall,
        )
        refused = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "entry-1",
            clock.wall + 10,
            clock.mono + 10,
            purpose="entry",
        )
        assert refused.ok is False and refused.reason == "busy"
        held = conn.execute(
            "SELECT epoch, holder_id FROM assist_quick_lease WHERE symbol='BTCUSDT'"
        ).fetchone()
        assert int(held["epoch"]) == 1 and held["holder_id"] == "entry-1"
        resumed = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "entry-1",
            clock.wall + 11,
            clock.mono + 11,
            purpose="guard",
        )
        assert resumed.ok and resumed.reason == "reacquire" and resumed.epoch == 2

        eth = acquire_symbol_lease(
            conn, "live", fp, "ETHUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
        )
        assert eth.ok and eth.epoch == 1
        unknown = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, attempt_id="eth-1", client_order_id="cid-eth", symbol="ETHUSDT"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda _body: OutcomeView(not_found=True),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        assert unknown.state == "UNKNOWN_HELD"
        again = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "ETHUSDT",
            "entry-1",
            clock.wall + 5,
            clock.mono + 5,
            purpose="entry",
        )
        assert again.ok is False and again.reason == "busy"
        eth_epoch = conn.execute("SELECT epoch FROM assist_quick_lease WHERE symbol='ETHUSDT'").fetchone()
        assert int(eth_epoch["epoch"]) == 1
        assert quick_symbol_busy(conn, "live", fp, "ETHUSDT") is True
    finally:
        conn.close()


def test_relabel_with_different_keys_reports_keys_unchanged(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        created = arm(conn)
        assert created.reason == "created"
        changed = set_account_label(
            conn,
            venue="live",
            label="123456",
            trade_key_fp=NEW_TRADE_FP,
            read_key_fp=NEW_READ_FP,
            now_ms=2_000,
        )
        assert changed.ok is True and changed.reason == "already_set_keys_unchanged"
        row = conn.execute(
            "SELECT trade_key_fp, read_key_fp, credential_era FROM assist_quick_account"
        ).fetchone()
        assert row["trade_key_fp"] == TRADE_FP
        assert row["read_key_fp"] == READ_FP
        assert int(row["credential_era"]) == 0
        same = set_account_label(
            conn,
            venue="live",
            label="123456",
            trade_key_fp=TRADE_FP,
            read_key_fp=READ_FP,
            now_ms=3_000,
        )
        assert same.ok is True and same.reason == "already"
    finally:
        conn.close()


def test_begin_immediate_serialises_two_acquires_of_one_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "two.db"
    setup = open_db(path)
    fp = arm(setup).account_fp or ""
    setup.close()
    entered = threading.Event()
    release = threading.Event()
    ready_b = threading.Event()
    go_b = threading.Event()
    done_a = threading.Event()
    done_b = threading.Event()
    box: dict[str, LeaseResult] = {}
    errors: dict[str, BaseException] = {}
    state = {"held": False}

    from jarvise_assist.quick_live import repo as quick_repo

    real_event = quick_repo._event

    def hold_first_acquire(conn: sqlite3.Connection, **kwargs: object) -> None:
        hold = False
        if kwargs.get("kind") == "acquire" and not state["held"]:
            state["held"] = True
            hold = True
        real_event(conn, **kwargs)  # type: ignore[arg-type]
        if hold:
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(quick_repo, "_event", hold_first_acquire)

    def run_b() -> None:
        other = open_db(path)
        ready_b.set()
        assert go_b.wait(5)
        try:
            box["b"] = acquire_symbol_lease(
                other, "live", fp, "BTCUSDT", "entry-b", 1_000_000, 5_000_000, purpose="entry"
            )
        except BaseException as exc:
            errors["b"] = exc
        finally:
            other.close()
            done_b.set()

    def run_a() -> None:
        first = open_db(path)
        try:
            box["a"] = acquire_symbol_lease(
                first, "live", fp, "BTCUSDT", "entry-a", 1_000_000, 5_000_000, purpose="entry"
            )
        except BaseException as exc:
            errors["a"] = exc
        finally:
            first.close()
            done_a.set()

    worker_b = threading.Thread(target=run_b)
    worker_a = threading.Thread(target=run_a)
    worker_b.start()
    try:
        assert ready_b.wait(5)
        worker_a.start()
        assert entered.wait(5)
        go_b.set()
        assert done_b.wait(0.4) is False
        release.set()
        assert done_a.wait(5)
        assert done_b.wait(5)
    finally:
        release.set()
        go_b.set()
        worker_a.join(timeout=5)
        worker_b.join(timeout=5)

    assert errors == {}
    first_result = box["a"]
    second_result = box["b"]
    assert first_result.ok is True and first_result.reason == "acquire" and first_result.epoch == 1
    assert second_result.ok is False and second_result.reason == "held"
    check = open_db(path)
    try:
        rows = check.execute("SELECT holder_id, epoch FROM assist_quick_lease").fetchall()
        assert len(rows) == 1
        assert rows[0]["holder_id"] == "entry-a" and int(rows[0]["epoch"]) == 1
    finally:
        check.close()
