"""Round-4: a stored command cannot cross a reset that commits after it was created.

The cutover time can sit before ``created_ms`` when the reset is backdated, or
when the default cutover is taken before the wallet read. The write must also
see the epoch id captured before that read.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.partner_reset.support import NOW, FakeFutures, add_partner, fresh, run_apply
from tests.partner_reset.test_round2 import COST_TEXT, HOUR, TOKEN, _adjust_n, _cost, _record
from tests.test_partner_admin import (
    FakeValueClient,
    _answer_capture,
    _edit_capture,
    _owner_cb,
    _owner_msg,
    _send_capture,
)

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_store as ps
from jarvise_assist.partner_audit import GuardResult
from jarvise_assist.partner_epoch import latest_epoch_id

THAI = "คำสั่งนี้สร้างก่อนรีเซ็ตบัญชี — ส่งใหม่"
CUTOVER_BACK = NOW + 3_000
CREATED = NOW + 4_000
RESET_AT = NOW + 5_000
TAP_AT = NOW + 4_500
AFTER = RESET_AT + 1_000
FEE_TEXT = "p fee default 15"
LIMIT_TEXT = "p limits deposit 20"


@pytest.fixture
def env_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")


def _ready(tmp_path: Path) -> tuple[sqlite3.Connection, Path, str]:
    conn, path = fresh(tmp_path)
    admin = add_partner(conn, "Admin", admin=True)
    booked = ps.apply_deposit(conn, admin, Decimal("1000"), Decimal("1000"), NOW - HOUR)
    assert booked["ok"], booked
    return conn, path, admin


def _apply(
    conn: sqlite3.Connection,
    path: Path,
    *,
    reset_id: str,
    now_ms: int,
    cutover_at_ms: int | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if cutover_at_ms is not None:
        kwargs["cutover_at_ms"] = cutover_at_ms
    return run_apply(
        conn,
        path,
        FakeFutures("1000"),
        reset_id=reset_id,
        seeds=["Admin=1000"],
        now_ms=now_ms,
        cancel_pending=True,
        **kwargs,
    )


def _arm_read(
    monkeypatch: pytest.MonkeyPatch,
    conn: sqlite3.Connection,
    path: Path,
    *,
    reset_id: str,
    reset_at: int,
    cutover_at_ms: int | None,
) -> dict[str, Any]:
    state: dict[str, Any] = {}
    real = pa._read_v

    def _read(futures: object, *, now_ms: int) -> object:
        if state.get("inside"):
            return real(futures, now_ms=now_ms)
        if "reset" not in state:
            state["inside"] = True
            state["reset"] = _apply(
                conn, path, reset_id=reset_id, now_ms=reset_at, cutover_at_ms=cutover_at_ms
            )
            state["inside"] = False
        return real(futures, now_ms=now_ms)

    monkeypatch.setattr(pa, "_read_v", _read)
    return state


def _tap(
    conn: sqlite3.Connection,
    data: str,
    *,
    futures: object,
    now_ms: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[Any]]:
    sent, send = _send_capture()
    answers, answer = _answer_capture()
    out = pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=send,
        answer=answer,
        edit=_edit_capture()[1],
        futures=futures,
        now_ms=now_ms,
    )
    return out, sent, answers


def _cutover(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT cutover_at_ms, epoch_id FROM partner_epoch").fetchone()
    assert row is not None
    return int(row["cutover_at_ms"])


def _setting_logs(conn: sqlite3.Connection, key: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM partner_settings_log WHERE key = ?",
        (key,),
    ).fetchone()
    assert row is not None
    return int(row["n"])


def test_backdated_cutover_cost_callback_refuses_and_a_later_command_works(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path, admin = _ready(tmp_path)
    try:
        assert latest_epoch_id(conn) is None
        cost_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=CREATED)
        conn.commit()
        state = _arm_read(
            monkeypatch, conn, path, reset_id="back", reset_at=RESET_AT, cutover_at_ms=CUTOVER_BACK
        )
        out, sent, _answers = _tap(
            conn,
            f"pa:wy:{cost_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=TAP_AT,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert _cutover(conn) == CUTOVER_BACK
        assert CUTOVER_BACK < CREATED < RESET_AT
        assert out["ok"] is False
        assert out["reason"] == "stale_epoch"
        assert _cost(conn, admin) == Decimal("1000")
        assert _adjust_n(conn) == 0
        failed = conn.execute(
            "SELECT status, reason, created_ms FROM partner_web_commands WHERE id = ?",
            (cost_id,),
        ).fetchone()
        assert failed is not None
        assert int(failed["created_ms"]) == CREATED
        assert failed["status"] == "failed"
        assert failed["reason"] == "stale_epoch"
        assert any(THAI in str(item["text"]) for item in sent)

        fresh_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=AFTER, token="d" * 32)
        conn.commit()
        again, _sent, _answers = _tap(
            conn,
            f"pa:wy:{fresh_id}:{'d' * 32}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=AFTER + 1_000,
        )
        assert again["ok"] is True, again
        assert _cost(conn, admin) == Decimal("900")
        typed = pa.handle_partner_text(
            conn,
            "p cost Admin 800 reason long enough",
            message=_owner_msg(text="p cost Admin 800 reason long enough"),
            send=_send_capture()[1],
            futures=FakeValueClient(wallet="1000"),
            now_ms=AFTER + 2_000,
        )
        assert typed["ok"] is True, typed
        assert _cost(conn, admin) == Decimal("800")
    finally:
        conn.close()


def test_default_cutover_taken_before_the_read_still_refuses(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path, admin = _ready(tmp_path)
    try:
        cost_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=CREATED)
        conn.commit()
        state = _arm_read(
            monkeypatch, conn, path, reset_id="deflt", reset_at=CUTOVER_BACK, cutover_at_ms=None
        )
        out, _sent, _answers = _tap(
            conn,
            f"pa:wy:{cost_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=TAP_AT,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert _cutover(conn) == CUTOVER_BACK
        assert _cutover(conn) < CREATED
        assert out["reason"] == "stale_epoch"
        assert _cost(conn, admin) == Decimal("1000")
        assert _adjust_n(conn) == 0
        later = _record(conn, cmd="cost", text=COST_TEXT, created_ms=CREATED + 5_000, token="e" * 32)
        conn.commit()
        done, _sent, _answers = _tap(
            conn,
            f"pa:wy:{later}:{'e' * 32}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=CREATED + 6_000,
        )
        assert done["ok"] is True, done
        assert _cost(conn, admin) == Decimal("900")
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("cmd", "text", "setup"),
    [
        ("add", "p add Newbie", "add"),
        ("invite", "p invite Guest", "guest"),
        ("unbind", "p unbind Guest", "bound"),
    ],
)
def test_backdated_cutover_refuses_add_invite_and_unbind(
    tmp_path: Path,
    env_chat: None,
    monkeypatch: pytest.MonkeyPatch,
    cmd: str,
    text: str,
    setup: str,
) -> None:
    del env_chat
    conn, path, _admin = _ready(tmp_path)
    try:
        guest = ""
        if setup in ("guest", "bound"):
            guest = add_partner(conn, "Guest", now_ms=NOW - HOUR + 1)
        if setup == "bound":
            conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("555", guest))
        row_id = _record(conn, cmd=cmd, text=text, created_ms=CREATED)
        conn.commit()
        fn = {"add": "create_partner", "invite": "create_invite", "unbind": "unbind_partner"}[cmd]
        real = getattr(ps, fn)
        state: dict[str, Any] = {}

        def _wrapped(*args: object, **kwargs: object) -> object:
            if "reset" not in state:
                state["reset"] = _apply(
                    conn, path, reset_id=f"x{cmd}", now_ms=RESET_AT, cutover_at_ms=CUTOVER_BACK
                )
            return real(*args, **kwargs)

        monkeypatch.setattr(ps, fn, _wrapped)
        out, _sent, _answers = _tap(
            conn,
            f"pa:wy:{row_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=TAP_AT,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert _cutover(conn) < CREATED < RESET_AT
        assert out["reason"] == "stale_epoch"
        if cmd == "add":
            assert conn.execute("SELECT 1 FROM partner WHERE name = 'Newbie'").fetchone() is None
        elif cmd == "invite":
            row = conn.execute("SELECT invite_hash FROM partner WHERE id = ?", (guest,)).fetchone()
            assert row is not None and row["invite_hash"] is None
        else:
            row = conn.execute(
                "SELECT telegram_user_id FROM partner WHERE id = ?",
                (guest,),
            ).fetchone()
            assert row is not None and row["telegram_user_id"] == "555"

        again_id = _record(conn, cmd=cmd, text=text, created_ms=AFTER, token="d" * 32)
        conn.commit()
        again, _sent, _answers = _tap(
            conn,
            f"pa:wy:{again_id}:{'d' * 32}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=AFTER + 1_000,
        )
        assert again["ok"] is True, again
        if cmd == "add":
            assert conn.execute("SELECT 1 FROM partner WHERE name = 'Newbie'").fetchone() is not None
        elif cmd == "invite":
            row = conn.execute("SELECT invite_hash FROM partner WHERE id = ?", (guest,)).fetchone()
            assert row is not None and row["invite_hash"] is not None
        else:
            row = conn.execute(
                "SELECT telegram_user_id FROM partner WHERE id = ?",
                (guest,),
            ).fetchone()
            assert row is not None and row["telegram_user_id"] is None
    finally:
        conn.close()


def test_backdated_fee_confirm_refuses_and_a_later_confirm_works(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path, _admin = _ready(tmp_path)
    try:
        fee_id = _record(conn, cmd="fee", text=FEE_TEXT, created_ms=CREATED, token="b" * 32)
        conn.commit()
        logs = _setting_logs(conn, "fee_default_bps")
        monkeypatch.setattr(
            pa,
            "_transfer_guard",
            lambda *_a, **_k: (GuardResult(status="ok", checked_at_ms=0, findings=[], warn=False), ""),
        )
        state = _arm_read(
            monkeypatch, conn, path, reset_id="fee1", reset_at=RESET_AT, cutover_at_ms=CUTOVER_BACK
        )
        out, _sent, answers = _tap(
            conn,
            f"pa:sy:{fee_id}:{'b' * 32}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=TAP_AT,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert CUTOVER_BACK < CREATED < RESET_AT
        assert out["reason"] == "stale_epoch"
        assert ps.fee_default_bps(conn) == 5000
        assert _setting_logs(conn, "fee_default_bps") == logs
        kept = conn.execute(
            "SELECT status, reason FROM partner_web_commands WHERE id = ?",
            (fee_id,),
        ).fetchone()
        assert kept is not None
        assert kept["status"] == "cancelled"
        assert kept["reason"] == "epoch_reset:fee1"
        assert any(THAI in str(item[1]) for item in answers)

        fresh_id = _record(conn, cmd="fee", text=FEE_TEXT, created_ms=AFTER, token="c" * 32)
        conn.commit()
        again, _sent, _answers = _tap(
            conn,
            f"pa:sy:{fresh_id}:{'c' * 32}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=AFTER + 1_000,
        )
        assert again["ok"] is True, again
        assert ps.fee_default_bps(conn) == 1500
        assert _setting_logs(conn, "fee_default_bps") == logs + 1
    finally:
        conn.close()


def test_backdated_limit_confirm_refuses_and_a_later_confirm_works(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path, _admin = _ready(tmp_path)
    try:
        limit_id = _record(conn, cmd="limits", text=LIMIT_TEXT, created_ms=CREATED, token="f" * 32)
        conn.commit()
        logs = _setting_logs(conn, "min_deposit_usdt")
        assert ps.min_deposit_usdt(conn) == Decimal("100")
        real = ps.commit_limit_change
        state: dict[str, Any] = {}

        def _wrapped(*args: object, **kwargs: object) -> object:
            if "reset" not in state:
                state["reset"] = _apply(
                    conn, path, reset_id="lim1", now_ms=RESET_AT, cutover_at_ms=CUTOVER_BACK
                )
            return real(*args, **kwargs)

        monkeypatch.setattr(ps, "commit_limit_change", _wrapped)
        out, _sent, answers = _tap(
            conn,
            f"pa:ly:{limit_id}:{'f' * 32}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=TAP_AT,
        )
        assert state["reset"]["ok"] is True, state["reset"]
        assert CUTOVER_BACK < CREATED < RESET_AT
        assert out["reason"] == "stale_epoch"
        assert ps.min_deposit_usdt(conn) == Decimal("100")
        assert _setting_logs(conn, "min_deposit_usdt") == logs
        kept = conn.execute(
            "SELECT status, reason FROM partner_web_commands WHERE id = ?",
            (limit_id,),
        ).fetchone()
        assert kept is not None
        assert kept["status"] == "cancelled"
        assert any(THAI in str(item[1]) for item in answers)

        fresh_id = _record(conn, cmd="limits", text=LIMIT_TEXT, created_ms=AFTER, token="1" * 32)
        conn.commit()
        again, _sent, _answers = _tap(
            conn,
            f"pa:ly:{fresh_id}:{'1' * 32}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=AFTER + 1_000,
        )
        assert again["ok"] is True, again
        assert ps.min_deposit_usdt(conn) == Decimal("20")
        assert _setting_logs(conn, "min_deposit_usdt") == logs + 1
    finally:
        conn.close()
