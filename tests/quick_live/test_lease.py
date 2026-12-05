"""Symbol lease, busy check, stamp, and crash recovery. No network."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from tests.quick_live.support import LIVE_MAIN_FP, Clock, arm, attempt, connect, identity

from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.repo import (
    acquire_symbol_lease,
    record_attempt,
    release_lease,
    renew_lease,
    run_fenced_dispatch,
    set_intent_state,
    stamp_intent,
    symbol_busy_for_bot,
    transfer_lease_to_guard,
    verify_stamp,
)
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
            grant.expires_at_ms,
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
        assert symbol_busy_for_bot(conn, "live", fp, "BTCUSDT") is False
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
        assert symbol_busy_for_bot(conn, "live", fp, "BTCUSDT") is True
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
        assert symbol_busy_for_bot(conn, "live", fp, "BTCUSDT") is False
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
        assert symbol_busy_for_bot(conn, "live", fp, "BTCUSDT") is True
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
        assert symbol_busy_for_bot(conn, "live", fp, "BTCUSDT") is True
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
            grant.expires_at_ms,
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
