"""PR-2a leftovers folded into PR-2b: lease margin, overrides, and planned rows."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from tests.quick_live.support import Clock, arm, attempt, connect
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.execute import CLIENT_ID_MAX as MAIN_CLIENT_ID_MAX
from jarvise_assist.execute import client_order_id
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.repo import (
    CLIENT_ID_MAX,
    acquire_symbol_lease,
    acquire_symbol_lease_in_tx,
    adopt_late_order,
    consume_planned,
    planned_client_id,
    quick_symbol_busy,
    quick_symbol_busy_in_tx,
    record_attempt,
    release_lease,
    run_fenced_dispatch,
    set_inert_override,
)
from jarvise_assist.quick_live.settings_inert import inert_int

runner = CliRunner()


def _ready(tmp_path: Path):
    conn = connect(tmp_path)
    fp = arm(conn).account_fp or ""
    clock = Clock(1_000_000, 5_000_000)
    grant = acquire_symbol_lease(
        conn, "live", fp, "BTCUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
    )
    assert grant.ok and grant.expires_at_ms is not None
    return conn, fp, clock, grant


def _events(conn: sqlite3.Connection, kind: str, symbol: str | None = None) -> list[dict[str, object]]:
    if symbol is None:
        rows = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind=? ORDER BY id",
            (kind,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind=? AND symbol=? ORDER BY id",
            (kind, symbol),
        ).fetchall()
    return [json.loads(str(row["detail_json"])) for row in rows]


def test_in_tx_acquire_and_busy_check_do_not_commit(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="open transaction"):
            acquire_symbol_lease_in_tx(
                conn, "live", fp, "ETHUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
            )
        with pytest.raises(RuntimeError, match="open transaction"):
            quick_symbol_busy_in_tx(conn, "live", fp, "BTCUSDT")

        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE assist_quick_lease SET renewed_at_ms=? WHERE symbol='BTCUSDT'",
            (clock.wall + 1,),
        )
        confirmed = acquire_symbol_lease_in_tx(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "entry-1",
            clock.wall,
            clock.mono,
            purpose="guard",
            confirm_if_held=True,
        )
        assert confirmed.ok and confirmed.reason == "confirmed" and confirmed.epoch == grant.epoch
        made = acquire_symbol_lease_in_tx(
            conn, "live", fp, "ETHUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
        )
        assert made.ok and made.reason == "acquire"
        conn.execute(
            """
            INSERT INTO assist_quick_intent (
                intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms
            ) VALUES ('intent-busy', 'live', ?, 'SOLUSDT', 'quick', 'OPEN', 0, ?)
            """,
            (fp, clock.wall),
        )
        assert quick_symbol_busy_in_tx(conn, "live", fp, "SOLUSDT") is True
        assert conn.in_transaction
        conn.rollback()

        renewed = conn.execute(
            "SELECT renewed_at_ms, epoch FROM assist_quick_lease WHERE symbol='BTCUSDT'"
        ).fetchone()
        assert int(renewed["renewed_at_ms"]) == clock.wall
        assert int(renewed["epoch"]) == grant.epoch
        assert (
            conn.execute("SELECT COUNT(*) FROM assist_quick_lease WHERE symbol='ETHUSDT'").fetchone()[0] == 0
        )
        assert quick_symbol_busy(conn, "live", fp, "SOLUSDT") is False
    finally:
        conn.close()


def test_different_holder_waits_out_the_fence_margin(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        margin = inert_int("quick_fence_margin_ms")
        expires = grant.expires_at_ms or 0
        blocked = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "guard-1",
            expires + margin - 1,
            clock.mono,
            purpose="guard",
        )
        assert blocked.ok is False and blocked.reason == "takeover_margin"
        assert conn.execute("SELECT epoch FROM assist_quick_lease").fetchone()["epoch"] == 1
        assert _events(conn, "refusal", "BTCUSDT")[-1]["reason"] == "takeover_margin"
        taken = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "guard-1",
            expires + margin,
            clock.mono,
            purpose="guard",
        )
        assert taken.ok and taken.reason == "takeover" and taken.epoch == 2
        assert _events(conn, "alert", "BTCUSDT") == []
    finally:
        conn.close()


def test_same_holder_is_not_held_back_by_the_takeover_margin(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        again = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "entry-1",
            grant.expires_at_ms or 0,
            clock.mono,
            purpose="guard",
        )
        assert again.ok and again.reason == "takeover" and again.epoch == 2
        assert _events(conn, "refusal", "BTCUSDT") == []
    finally:
        conn.close()


def test_takeover_after_the_budget_still_grants_and_alerts(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        budget_ms = inert_int("quick_takeover_budget_s") * 1000
        expires = grant.expires_at_ms or 0
        on_budget = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "BTCUSDT",
            "guard-1",
            expires + budget_ms,
            clock.mono,
            purpose="guard",
        )
        assert on_budget.ok and on_budget.reason == "takeover"
        assert _events(conn, "alert", "BTCUSDT") == []

        eth = acquire_symbol_lease(
            conn, "live", fp, "ETHUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
        )
        assert eth.ok and eth.expires_at_ms is not None
        late = acquire_symbol_lease(
            conn,
            "live",
            fp,
            "ETHUSDT",
            "guard-1",
            eth.expires_at_ms + budget_ms + 1,
            clock.mono,
            purpose="guard",
        )
        assert late.ok and late.reason == "takeover"
        assert _events(conn, "alert", "ETHUSDT")[-1]["reason"] == "takeover_late"
    finally:
        conn.close()


def test_override_changes_margin_and_a_bad_value_fails_closed(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        with pytest.raises(ValueError):
            set_inert_override(conn, "quick_takeover_budget_s", 15, clock.wall)
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_inert_setting").fetchone()[0] == 0
        stored = set_inert_override(conn, "qfmargin", "1000", clock.wall)
        assert stored.ok and stored.value == "1000"
        detail = _events(conn, "setting")[-1]
        assert detail["action"] == "set" and detail["key"] == "quick_fence_margin_ms"
        assert detail["value"] == "1000"
        expires = grant.expires_at_ms or 0
        early = acquire_symbol_lease(
            conn, "live", fp, "BTCUSDT", "guard-1", expires + 500, clock.mono, purpose="guard"
        )
        assert early.reason == "takeover_margin"
        taken = acquire_symbol_lease(
            conn, "live", fp, "BTCUSDT", "guard-1", expires + 1000, clock.mono, purpose="guard"
        )
        assert taken.ok and taken.reason == "takeover"
    finally:
        conn.close()

    broken = connect(tmp_path, "bad.db")
    try:
        arm(broken)
        broken.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES ('quick_fence_margin_ms', 'nope', 'cli', 1)
            """
        )
        broken.commit()
        with pytest.raises(ValueError):
            acquire_symbol_lease(broken, "live", "fp-unused", "BTCUSDT", "entry-1", 1, 1, purpose="entry")
        assert broken.execute("SELECT COUNT(*) FROM assist_quick_lease").fetchone()[0] == 0
    finally:
        broken.close()


def test_setting_cli_shows_and_writes_key_and_value_only(tmp_path: Path) -> None:
    db = tmp_path / "settings.db"
    connect(tmp_path, "settings.db").close()
    shown = runner.invoke(app, ["assist", "quick-account", "setting", "show", "--db", str(db)])
    assert shown.exit_code == 0
    payload = json.loads(shown.stdout)
    rows = {item["key"]: item["value"] for item in payload["settings"]}
    assert rows["quick_fence_margin_ms"] == "500"
    assert rows["quick_ledger_snapshot_max_age_s"] == "10"
    assert set(payload) == {"settings"}
    for item in payload["settings"]:
        assert set(item) == {"key", "value"}

    one = runner.invoke(app, ["assist", "quick-account", "setting", "show", "qfmargin", "--db", str(db)])
    assert one.exit_code == 0
    assert json.loads(one.stdout) == {"key": "quick_fence_margin_ms", "value": "500"}

    preview = runner.invoke(
        app,
        ["assist", "quick-account", "setting", "set", "qfmargin", "1000", "--db", str(db)],
    )
    assert preview.exit_code == 2
    assert json.loads(preview.stdout)["reason"] == "confirm_with_yes"
    conn = connect(tmp_path, "settings.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_inert_setting").fetchone()[0] == 0
    finally:
        conn.close()

    wrote = runner.invoke(
        app,
        ["assist", "quick-account", "setting", "set", "qfmargin", "1000", "--yes", "--db", str(db)],
    )
    assert wrote.exit_code == 0
    assert json.loads(wrote.stdout) == {"key": "quick_fence_margin_ms", "value": "1000"}
    assert "source" not in wrote.stdout

    refused = runner.invoke(
        app,
        ["assist", "quick-account", "setting", "set", "qfmargin", "nope", "--yes", "--db", str(db)],
    )
    assert refused.exit_code == 2
    assert "nope" not in refused.stdout

    cleared = runner.invoke(
        app,
        ["assist", "quick-account", "setting", "clear", "qfmargin", "--yes", "--db", str(db)],
    )
    assert cleared.exit_code == 0
    assert json.loads(cleared.stdout) == {"key": "quick_fence_margin_ms", "value": "500"}
    again = runner.invoke(app, ["assist", "quick-account", "setting", "show", "qfmargin", "--db", str(db)])
    assert json.loads(again.stdout)["value"] == "500"


def test_aborted_entry_aborts_unused_planned_rows(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        margin = inert_int("quick_fence_margin_ms")
        calls: list[bytes] = []

        def on_persisted() -> None:
            taken = acquire_symbol_lease(
                conn,
                "live",
                fp,
                "BTCUSDT",
                "guard-1",
                (grant.expires_at_ms or 0) + margin,
                clock.mono,
                purpose="guard",
            )
            assert taken.ok and taken.reason == "takeover"

        result = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, intent_id="intent-1"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda body: calls.append(body) or OutcomeView(status="NEW"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
            with_planned=True,
            on_persisted=on_persisted,
        )
        assert result.sent is False and calls == []
        states = {
            str(row["attempt_id"]): str(row["state"])
            for row in conn.execute("SELECT attempt_id, state FROM assist_quick_attempt")
        }
        assert states["attempt-1"] == "ABORTED"
        assert states["intent-1:sl0"] == "ABORTED"
        assert states["intent-1:sl1"] == "ABORTED"
        assert states["intent-1:c0"] == "ABORTED"
        refused = consume_planned(conn, "intent-1:sl0", clock.wall + 1)
        assert refused.send is False and refused.reason == "entry_aborted"
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is False

        release_lease(conn, "live", fp, "BTCUSDT", "guard-1", 2, clock.wall)
        fresh = acquire_symbol_lease(
            conn, "live", fp, "BTCUSDT", "entry-2", clock.wall, clock.mono, purpose="entry"
        )
        assert fresh.ok and fresh.epoch is not None
        before = conn.execute("SELECT COUNT(*) FROM assist_quick_attempt").fetchone()[0]
        blocked = record_attempt(
            conn,
            attempt(
                account_fp=fp,
                attempt_id="attempt-2",
                intent_id="intent-1",
                client_order_id="cid-2",
                holder="entry-2",
                epoch=fresh.epoch,
            ),
            signed=b"signed:body",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
            with_planned=True,
        )
        assert blocked.ok is False and blocked.reason == "planned_slot"
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_attempt").fetchone()[0] == before
        opened = record_attempt(
            conn,
            attempt(
                account_fp=fp,
                attempt_id="attempt-3",
                intent_id="intent-2",
                client_order_id="cid-3",
                holder="entry-2",
                epoch=fresh.epoch,
            ),
            signed=b"signed:body",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
            with_planned=True,
        )
        assert opened.ok
        planned = conn.execute(
            """
            SELECT state FROM assist_quick_attempt
            WHERE intent_id='intent-2' AND planned_slot IS NOT NULL
            """
        ).fetchall()
        assert [str(row["state"]) for row in planned] == ["PLANNED", "PLANNED", "PLANNED"]
    finally:
        conn.close()


def test_an_older_aborted_entry_does_not_block_a_later_one(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        aborted = record_attempt(
            conn,
            attempt(account_fp=fp, holder="nobody"),
            signed=b"signed:no",
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            now_wall_ms=clock.wall,
            now_mono_ms=clock.mono,
        )
        assert aborted.ok is False and aborted.reason != "planned_slot"
        sent = run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, attempt_id="attempt-2", client_order_id="cid-2"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda _body: OutcomeView(status="FILLED"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
            with_planned=True,
        )
        assert sent.sent is True
        flipped = consume_planned(conn, "intent-1:sl0", clock.wall + 1)
        assert flipped.send is True and flipped.reason == "ok"
    finally:
        conn.close()


def test_adopt_uses_exchange_status_and_alerts_on_unknown_orders(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:
        created = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="900",
            algo=False,
            intent_id="intent-new",
            leg="entry",
            now_ms=clock.wall,
            status="FILLED",
        )
        assert created.created is True
        filled = conn.execute(
            "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE exchange_order_id='900'"
        ).fetchone()
        assert filled["state"] == "TERMINAL" and filled["terminal_outcome"] == "FILLED"
        alert = _events(conn, "alert", "BTCUSDT")[-1]
        assert alert["status"] == "FILLED"
        assert alert["before"] is None
        assert alert["after"] == "TERMINAL"
        assert alert["exchange_order_id"] == "900"
        assert quick_symbol_busy(conn, "live", fp, "BTCUSDT") is False

        unknown = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="ETHUSDT",
            exchange_order_id="901",
            algo=False,
            intent_id="intent-unk",
            leg="sl",
            now_ms=clock.wall,
        )
        assert unknown.created is True
        held = conn.execute("SELECT state FROM assist_quick_attempt WHERE exchange_order_id='901'").fetchone()
        assert held["state"] == "UNKNOWN_HELD"
        assert quick_symbol_busy(conn, "live", fp, "ETHUSDT") is True
        assert _events(conn, "alert", "ETHUSDT")[-1]["before"] is None

        run_fenced_dispatch(
            conn,
            attempt(account_fp=fp, intent_id="intent-plan", client_order_id="cid-plan"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=lambda _body: OutcomeView(status="FILLED"),
            signed_ts_ms=clock.wall,
            recv_window_ms=5000,
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
            with_planned=True,
        )
        attached = adopt_late_order(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            exchange_order_id="902",
            algo=False,
            intent_id="intent-plan",
            leg="sl",
            now_ms=clock.wall + 1,
            client_order_id=planned_client_id("intent-plan", "sl0"),
            status="CANCELED",
        )
        assert attached.ok and attached.attempt_id == "intent-plan:sl0"
        canceled = conn.execute(
            """
            SELECT state, terminal_outcome FROM assist_quick_attempt
            WHERE attempt_id='intent-plan:sl0'
            """
        ).fetchone()
        assert canceled["state"] == "TERMINAL" and canceled["terminal_outcome"] == "CANCELED"
        adopted = _events(conn, "alert", "BTCUSDT")[-1]
        assert adopted["before"] == "PLANNED" and adopted["after"] == "TERMINAL"
        assert adopted["status"] == "CANCELED"
    finally:
        conn.close()


def test_planned_client_id_matches_main() -> None:
    assert CLIENT_ID_MAX == MAIN_CLIENT_ID_MAX == 36
    samples = ("aei_abcdefghijklmnopqr", "intent-1", "x" * 40)
    slots = ("sl0", "sl1", "c0", "slot-name-that-is-quite-long")
    for intent_id in samples:
        for slot in slots:
            got = planned_client_id(intent_id, slot)
            assert got == client_order_id(intent_id, slot)
            assert len(got) <= CLIENT_ID_MAX
            assert got.startswith("jv-")


def test_sender_exception_propagates_when_ingest_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    try:

        def boom(*_args: object, **_kwargs: object) -> str:
            raise sqlite3.OperationalError("ingest down")

        monkeypatch.setattr("jarvise_assist.quick_live.repo.ingest_outcome", boom)

        def sender(_body: bytes) -> OutcomeView:
            raise RuntimeError("socket blew up")

        with pytest.raises(RuntimeError, match="socket blew up"):
            run_fenced_dispatch(
                conn,
                attempt(account_fp=fp, attempt_id="boom-2", client_order_id="cid-boom-2"),
                build=lambda: b"body",
                signer=lambda body: b"signed:" + body,
                sender=sender,
                signed_ts_ms=clock.wall,
                recv_window_ms=5000,
                wall_ms=clock.wall_ms,
                mono_ms=clock.mono_ms,
            )
        row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='boom-2'").fetchone()
        assert row["state"] == "RECORDED"
    finally:
        conn.close()
