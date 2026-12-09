"""Round-3: re-check a stored command inside the write, and print retire targets."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.partner_reset.support import NOW, FakeFutures, add_partner, fresh, prod_shaped, run_apply
from tests.partner_reset.test_round2 import COST_TEXT, HOUR, TOKEN, _adjust_n, _cost, _record, _tap
from tests.test_partner_admin import (
    FakeValueClient,
    _answer_capture,
    _edit_capture,
    _owner_cb,
    _owner_msg,
    _send_capture,
)
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_store as ps
from jarvise_assist.partner_epoch import latest_epoch_id
from jarvise_assist.partner_reset import preview_reset

THAI = "คำสั่งนี้สร้างก่อนรีเซ็ตบัญชี — ส่งใหม่"
RACE_AT = NOW + HOUR // 2
runner = CliRunner()


@pytest.fixture
def env_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")


def _ready(tmp_path: Path) -> tuple[sqlite3.Connection, Path, str]:
    conn, path = fresh(tmp_path)
    admin = add_partner(conn, "Admin", admin=True)
    booked = ps.apply_deposit(conn, admin, Decimal("1000"), Decimal("1000"), NOW - HOUR)
    assert booked["ok"], booked
    return conn, path, admin


def _race_reset(conn: sqlite3.Connection, path: Path) -> dict[str, Any]:
    return run_apply(
        conn,
        path,
        FakeFutures("1000"),
        reset_id="race",
        seeds=["Admin=1000"],
        now_ms=RACE_AT,
        cutover_at_ms=RACE_AT,
        cancel_pending=True,
    )


def _command_row(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT status, reason FROM partner_web_commands WHERE id = ?",
        (row_id,),
    ).fetchone()
    assert row is not None
    return row


def _tap_sent(
    conn: sqlite3.Connection,
    data: str,
    *,
    futures: object,
    now_ms: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    sent, send = _send_capture()
    out = pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=send,
        answer=_answer_capture()[1],
        edit=_edit_capture()[1],
        futures=futures,
        now_ms=now_ms,
    )
    return out, sent


def test_thai_store_reasons() -> None:
    assert pa.thai_reason("stale_epoch") == THAI
    assert pa.thai_reason("command_cancelled") == THAI


def test_reset_during_cost_read_refuses_and_keeps_the_seed(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path, admin = _ready(tmp_path)
    try:
        cost_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=NOW)
        conn.commit()
        state: dict[str, Any] = {}
        real_read = pa._read_v

        def _read(futures: object, *, now_ms: int) -> object:
            # The reset's own account read uses this same function. Skip it.
            if state.get("inside"):
                return real_read(futures, now_ms=now_ms)
            if "reset" not in state:
                state["inside"] = True
                state["reset"] = _race_reset(conn, path)
                state["inside"] = False
            return real_read(futures, now_ms=now_ms)

        monkeypatch.setattr(pa, "_read_v", _read)
        out, sent = _tap_sent(
            conn,
            f"pa:wy:{cost_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 1000,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert out["ok"] is False
        assert out["reason"] == "stale_epoch"
        assert _cost(conn, admin) == Decimal("1000")
        assert _adjust_n(conn) == 0
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 1
        failed = _command_row(conn, cost_id)
        assert failed["status"] == "failed"
        assert failed["reason"] == "stale_epoch"
        assert any(THAI in str(item["text"]) for item in sent)

        fresh_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=RACE_AT, token="d" * 32)
        conn.commit()
        again = _tap(
            conn,
            f"pa:wy:{fresh_id}:{'d' * 32}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=RACE_AT + 1000,
        )
        assert again["ok"] is True, again
        assert _cost(conn, admin) == Decimal("900")
        typed = pa.handle_partner_text(
            conn,
            "p cost Admin 800 reason long enough",
            message=_owner_msg(text="p cost Admin 800 reason long enough"),
            send=_send_capture()[1],
            futures=FakeValueClient(wallet="1000"),
            now_ms=RACE_AT + 2000,
        )
        assert typed["ok"] is True, typed
        assert _cost(conn, admin) == Decimal("800")
    finally:
        conn.close()


def test_cancelled_claim_refuses_before_the_cost_write(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, _path, admin = _ready(tmp_path)
    try:
        cost_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=NOW)
        conn.commit()
        real_read = pa._read_v

        def _read(futures: object, *, now_ms: int) -> object:
            conn.execute(
                """
                UPDATE partner_web_commands
                SET status = 'cancelled', reason = 'kept'
                WHERE id = ?
                """,
                (cost_id,),
            )
            conn.commit()
            return real_read(futures, now_ms=now_ms)

        monkeypatch.setattr(pa, "_read_v", _read)
        out, sent = _tap_sent(
            conn,
            f"pa:wy:{cost_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 1000,
        )
        assert out["reason"] == "command_cancelled"
        assert _cost(conn, admin) == Decimal("1000")
        assert _adjust_n(conn) == 0
        kept = _command_row(conn, cost_id)
        assert kept["status"] == "cancelled"
        assert kept["reason"] == "kept"
        assert any(THAI in str(item["text"]) for item in sent)
    finally:
        conn.close()


def _patch_reset(
    monkeypatch: pytest.MonkeyPatch, conn: sqlite3.Connection, path: Path, fn_name: str
) -> dict[str, Any]:
    real = getattr(ps, fn_name)
    state: dict[str, Any] = {}

    def _wrapped(*args: object, **kwargs: object) -> object:
        if "reset" not in state:
            state["reset"] = _race_reset(conn, path)
        return real(*args, **kwargs)

    monkeypatch.setattr(ps, fn_name, _wrapped)
    return state


def test_reset_before_add_writes_no_partner(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path, _admin = _ready(tmp_path)
    try:
        add_id = _record(conn, cmd="add", text="p add Newbie", created_ms=NOW)
        conn.commit()
        state = _patch_reset(monkeypatch, conn, path, "create_partner")
        out = _tap(
            conn,
            f"pa:wy:{add_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 1000,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert out["reason"] == "stale_epoch"
        assert conn.execute("SELECT 1 FROM partner WHERE name = 'Newbie'").fetchone() is None
        assert _command_row(conn, add_id)["reason"] == "stale_epoch"
    finally:
        conn.close()


def test_reset_before_invite_writes_no_code(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path, _admin = _ready(tmp_path)
    try:
        guest = add_partner(conn, "Guest", now_ms=NOW - HOUR + 1)
        invite_id = _record(conn, cmd="invite", text="p invite Guest", created_ms=NOW)
        conn.commit()
        state = _patch_reset(monkeypatch, conn, path, "create_invite")
        out = _tap(
            conn,
            f"pa:wy:{invite_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 1000,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert out["reason"] == "stale_epoch"
        row = conn.execute("SELECT invite_hash, status FROM partner WHERE id = ?", (guest,)).fetchone()
        assert row is not None
        assert row["invite_hash"] is None
        assert row["status"] == "active"
    finally:
        conn.close()


def test_reset_before_unbind_keeps_the_binding(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path, _admin = _ready(tmp_path)
    try:
        guest = add_partner(conn, "Guest", now_ms=NOW - HOUR + 1)
        conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("555", guest))
        unbind_id = _record(conn, cmd="unbind", text="p unbind Guest", created_ms=NOW)
        conn.commit()
        state = _patch_reset(monkeypatch, conn, path, "unbind_partner")
        out = _tap(
            conn,
            f"pa:wy:{unbind_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 1000,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert out["reason"] == "stale_epoch"
        row = conn.execute(
            "SELECT telegram_user_id FROM partner WHERE id = ?",
            (guest,),
        ).fetchone()
        assert row is not None
        assert row["telegram_user_id"] == "555"
    finally:
        conn.close()


def test_fresher_stamp_cannot_carry_an_older_command(tmp_path: Path) -> None:
    conn, path, admin = _ready(tmp_path)
    try:
        done = _race_reset(conn, path)
        assert done["ok"] is True, done
        cost_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=NOW, status="confirmed")
        conn.commit()
        refused = ps.apply_adjust_cost(
            conn,
            admin,
            Decimal("900"),
            "reason long enough",
            Decimal("1000"),
            RACE_AT + 1000,
            command_id=cost_id,
            command_created_ms=RACE_AT,
            expected_epoch_id=latest_epoch_id(conn),
        )
        assert refused["reason"] == "stale_epoch"
        assert _cost(conn, admin) == Decimal("1000")
        assert _adjust_n(conn) == 0
        assert _command_row(conn, cost_id)["status"] == "confirmed"
    finally:
        conn.close()


def test_confirmed_web_command_is_not_cancelled_or_blocking(tmp_path: Path) -> None:
    conn, path, admin = _ready(tmp_path)
    try:
        confirmed_id = _record(
            conn, cmd="cost", text=COST_TEXT, created_ms=NOW - 2000, status="confirmed", token="h" * 32
        )
        conn.commit()
        client = FakeFutures("1000")
        alone = preview_reset(
            conn,
            reset_id="hist",
            seeds=["Admin=1000"],
            reason="owner approved fresh start",
            now_ms=NOW,
            client=client,
            cutover_at_ms=NOW,
        )
        assert alone["ok"] is True, alone
        assert alone["cancel_web_commands"] == []
        pending_id = _record(conn, cmd="add", text="p add Newbie", created_ms=NOW - 1000, token="i" * 32)
        conn.commit()
        blocked = preview_reset(
            conn,
            reset_id="hist",
            seeds=["Admin=1000"],
            reason="owner approved fresh start",
            now_ms=NOW,
            client=client,
            cutover_at_ms=NOW,
        )
        assert blocked["reason"] == "web_commands_pending"
        assert blocked["web_commands"] == [
            {"id": pending_id, "cmd": "add", "status": "pending", "created_ms": NOW - 1000}
        ]
        listed = preview_reset(
            conn,
            reset_id="hist",
            seeds=["Admin=1000"],
            reason="owner approved fresh start",
            now_ms=NOW,
            client=client,
            cutover_at_ms=NOW,
            cancel_pending=True,
        )
        assert listed["ok"] is True, listed
        assert listed["cancel_web_commands"] == [
            {"id": pending_id, "cmd": "add", "status": "pending", "created_ms": NOW - 1000}
        ]
        applied = run_apply(
            conn,
            path,
            client,
            reset_id="hist",
            seeds=["Admin=1000"],
            now_ms=NOW,
            cutover_at_ms=NOW,
            cancel_pending=True,
        )
        assert applied["ok"] is True, applied
        pending = _command_row(conn, pending_id)
        assert pending["status"] == "cancelled"
        assert pending["reason"] == "epoch_reset:hist"
        kept = _command_row(conn, confirmed_id)
        assert kept["status"] == "confirmed"
        assert kept["reason"] is None
        assert _cost(conn, admin) == Decimal("1000")
    finally:
        conn.close()


def test_dry_run_text_lists_each_retire_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, path = fresh(tmp_path)
    ids = prod_shaped(conn)
    conn.close()
    monkeypatch.setattr("jarvise_assist.futures.build_futures_client", lambda **_kwargs: FakeFutures("1000"))
    args = [
        "assist",
        "partner-reset",
        "--db",
        str(path),
        "--reset-id",
        "names",
        "--seed",
        f"{ids['admin']}=1000",
        "--retire-default",
    ]
    text = runner.invoke(app, args)
    assert text.exit_code == 0, text.output
    body = runner.invoke(app, [*args, "--json"])
    assert body.exit_code == 0, body.output
    payload = json.loads(body.stdout)
    lines = text.stdout.splitlines()
    assert lines[0] == payload["confirm_phrase"]
    assert lines[1] == f"nav_seed={payload['nav_seed']}"
    retire_lines = [line for line in lines if line.startswith("retire ")]
    assert retire_lines == [
        f"retire {item['partner_id']} {item['name']} {item['retired_name']}" for item in payload["retires"]
    ]
    assert len(retire_lines) == 6
    assert all(item["partner_id"] != ids["admin"] for item in payload["retires"])
    assert {item["name"] for item in payload["retires"]} == {
        "ToTo",
        "LineA",
        "LineB",
        "Trisanu",
        "BaiToey",
        "Chanatest",
    }
