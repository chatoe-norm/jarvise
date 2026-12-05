"""Partner Telegram can be turned off without a migration. Default stays on."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tests.test_partner_admin import (
    NOW,
    FakeValueClient,
    _answer_capture,
    _confirm_dep,
    _do_init,
    _edit_capture,
    _owner_cb,
    _owner_msg,
    _patch_read,
    _send_capture,
)
from tests.test_partner_thb import (
    RECORDED_AT,
    RID,
    TG,
    _bind,
    _cb,
    _msg,
    _paid_cmd,
    _paid_request,
    _partner,
)

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_fx as fx
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_thb as thb
from jarvise_assist import partner_web_auth as auth
from jarvise_assist.listen import process_update
from jarvise_assist.partner_admin import (
    HELP_TEXT,
    PARTNER_SEND_SKIPPED,
    TELEGRAM_PARTNER_OFF_MSG,
    handle_partner_callback,
    parse_partner_command,
    partner_send_failed,
    partner_send_ok,
    send_to_partner,
)
from jarvise_ingest.db import open_db

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _off(conn: sqlite3.Connection, value: str = "0") -> None:
    conn.execute(
        """
        INSERT INTO partner_settings (key, value, updated_ms, updated_by)
        VALUES (?, ?, 0, 'test')
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (ps.TELEGRAM_PARTNER_KEY, value),
    )
    conn.commit()


def _tap(conn: sqlite3.Connection, sent: list[dict[str, Any]], send: Any) -> dict[str, Any]:
    data = sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert len(data.encode("utf-8")) <= 64
    return handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=send,
        answer=_answer_capture()[1],
        edit=_edit_capture()[1],
        futures=object(),
        now_ms=NOW,
    )


def _partner_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM partner").fetchone()["n"])


def _log_count(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) AS n FROM partner_settings_log WHERE key = ?",
            (ps.TELEGRAM_PARTNER_KEY,),
        ).fetchone()["n"]
    )


def test_missing_or_invalid_row_stays_enabled(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    conn = open_db(tmp_path / "missing.db")
    caplog.set_level(logging.DEBUG, logger="jarvise_assist.partner_store")
    caplog.clear()
    assert ps.get_telegram_partner_enabled(conn) is True
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)
    assert any(
        record.levelno == logging.DEBUG and ps.TELEGRAM_PARTNER_KEY in record.getMessage()
        for record in caplog.records
    )
    assert ps.settings_snapshot(conn)["settings"]["telegram_partner_enabled"] is True
    conn.execute(
        """
        INSERT INTO partner_settings (key, value, updated_ms, updated_by)
        VALUES (?, 'nope', 0, 'test')
        """,
        (ps.TELEGRAM_PARTNER_KEY,),
    )
    conn.commit()
    caplog.clear()
    assert ps.get_telegram_partner_enabled(conn) is True
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert warnings
    assert ps.TELEGRAM_PARTNER_KEY in warnings[0].getMessage()
    assert "missing or invalid" in warnings[0].getMessage()
    conn.close()


def test_limits_telegram_confirm_stores_canonical_and_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "limits.db")
    assert "telegram" in HELP_TEXT
    assert "on|off" in HELP_TEXT
    assert parse_partner_command("p limits spread 10") == {
        "cmd": "limits",
        "mode": "set",
        "kind": "spread",
        "value": "10",
    }
    assert parse_partner_command("p limits telegram maybe") == {"error": "usage"}
    assert parse_partner_command("p limits telegram OFF")["value"] == "0"
    assert ps.canonical_limit_value("telegram", "YES") == "1"
    assert ps.canonical_limit_value("telegram", "false") == "0"
    assert ps.canonical_limit_value("telegram", "2") is None

    composed = pa.compose_web_command({"cmd": "limits", "kind": "telegram", "value": "off"})
    assert composed["ok"] is True
    assert composed["cmd_text"] == "p limits telegram off"
    assert parse_partner_command(composed["cmd_text"])["value"] == "0"

    sent, send = _send_capture()
    shown = pa.dispatch_admin_command(conn, "p limits", send=send, futures=object(), now_ms=NOW)
    assert shown["ok"] is True
    assert "ช่อง Telegram พาร์ทเนอร์ เปิด" in sent[-1]["text"]
    assert ps.get_telegram_partner_enabled(conn) is True
    assert _log_count(conn) == 0

    preview = pa.dispatch_admin_command(
        conn, "p limits telegram off", send=send, futures=object(), now_ms=NOW
    )
    assert preview["ok"] is True
    assert "เปิด → ปิด" in sent[-1]["text"]
    assert ps.get_telegram_partner_enabled(conn) is True
    assert _log_count(conn) == 0

    saved = _tap(conn, sent, send)
    assert saved["ok"] is True
    stored = conn.execute(
        "SELECT value FROM partner_settings WHERE key = ?",
        (ps.TELEGRAM_PARTNER_KEY,),
    ).fetchone()
    assert stored["value"] == "0"
    assert ps.get_telegram_partner_enabled(conn) is False
    assert ps.settings_snapshot(conn)["settings"]["telegram_partner_enabled"] is False
    log = conn.execute(
        """
        SELECT old_value, new_value, source FROM partner_settings_log
        WHERE key = ? ORDER BY id DESC LIMIT 1
        """,
        (ps.TELEGRAM_PARTNER_KEY,),
    ).fetchone()
    assert log["old_value"] == "1"
    assert log["new_value"] == "0"
    assert log["source"] == "admin"

    before = _log_count(conn)
    rejected = pa.dispatch_admin_command(
        conn, "p limits telegram maybe", send=send, futures=object(), now_ms=NOW
    )
    assert rejected["reason"] == "usage"
    assert _log_count(conn) == before
    assert ps.get_telegram_partner_enabled(conn) is False

    again = pa.dispatch_admin_command(conn, "p limits telegram YES", send=send, futures=object(), now_ms=NOW)
    assert again["ok"] is True
    assert _tap(conn, sent, send)["ok"] is True
    assert (
        conn.execute(
            "SELECT value FROM partner_settings WHERE key = ?",
            (ps.TELEGRAM_PARTNER_KEY,),
        ).fetchone()["value"]
        == "1"
    )
    assert ps.get_telegram_partner_enabled(conn) is True
    conn.close()


def test_send_skipped_is_not_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "send.db")
    row = {"telegram_user_id": "501", "is_admin": 0}
    calls: list[str] = []

    def send(text: str, **kwargs: Any) -> int:
        calls.append(str(kwargs.get("chat_id")))
        return 9

    caplog.set_level(logging.INFO)
    assert send_to_partner(send, row, "SECRET-PARTNER-BODY", conn=conn) is True
    assert calls == ["501"]
    _off(conn)
    caplog.clear()
    calls.clear()
    skipped = send_to_partner(send, row, "SECRET-PARTNER-BODY", conn=conn)
    assert skipped is PARTNER_SEND_SKIPPED
    assert partner_send_failed(skipped) is False
    assert partner_send_failed(False) is True
    assert calls == []
    assert "partner telegram notice skipped" in caplog.text
    assert "501" not in caplog.text
    assert "SECRET-PARTNER-BODY" not in caplog.text
    conn.close()


def test_wrapped_skip_is_not_a_send_and_does_not_unbind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inner sentinel stays skipped when the switch flips between the two reads."""
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "wrap.db")
    made = ps.create_partner(conn, name="Nok", now_ms=NOW)
    pid = str(made["partner_id"])
    conn.execute(
        "UPDATE partner SET telegram_user_id = ?, status = 'closed' WHERE id = ?",
        ("501", pid),
    )
    conn.commit()
    calls: list[str] = []

    def send(text: str, **kwargs: Any) -> Any:
        calls.append(str(kwargs.get("chat_id")))
        return PARTNER_SEND_SKIPPED

    outer = send_to_partner(send, {"telegram_user_id": "501", "is_admin": 0}, "note", conn=conn)
    assert calls == ["501"]
    assert outer is PARTNER_SEND_SKIPPED
    assert partner_send_ok(outer) is False
    assert partner_send_failed(outer) is False

    warnings = pa._release_closed_binding(
        conn,
        ps.get_partner(conn, pid),
        send=send,
        note="ปิดแล้ว",
        now_ms=NOW + 1,
    )
    assert warnings == []
    assert ps.get_partner(conn, pid)["telegram_user_id"] == "501"
    conn.close()


def test_add_invite_and_bind_refuse_when_off_unbind_still_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "add.db")
    sent, send = _send_capture()
    _off(conn)
    added = pa.dispatch_admin_command(conn, "p add Nok", send=send, futures=object(), now_ms=NOW)
    assert added == {"ok": False, "reason": "telegram_partner_off"}
    assert TELEGRAM_PARTNER_OFF_MSG in sent[-1]["text"]
    assert _partner_count(conn) == 0

    conn.execute("DELETE FROM partner_settings WHERE key = ?", (ps.TELEGRAM_PARTNER_KEY,))
    conn.commit()
    made = ps.create_partner(conn, name="Nok", now_ms=NOW)
    assert made["ok"] is True
    pid = str(made["partner_id"])
    _off(conn)
    invited = pa.dispatch_admin_command(conn, "p invite Nok", send=send, futures=object(), now_ms=NOW + 1)
    assert invited["reason"] == "telegram_partner_off"
    assert ps.get_partner(conn, pid)["invite_hash"] is None
    conn.execute("DELETE FROM partner_settings WHERE key = ?", (ps.TELEGRAM_PARTNER_KEY,))
    conn.commit()
    issued = ps.create_invite(conn, pid, now_ms=NOW + 2)
    assert issued["ok"] is True
    code = str(issued["code"])
    before = ps.get_partner(conn, pid)
    _off(conn)
    bound = ps.bind_invite(conn, code, "501", admin_chat_id="42", now_ms=NOW + 3)
    assert bound == {"ok": False, "reason": "telegram_partner_off"}
    after = ps.get_partner(conn, pid)
    assert after["telegram_user_id"] is None
    assert after["invite_hash"] == before["invite_hash"]

    conn.execute(
        "UPDATE partner SET telegram_user_id = ? WHERE id = ?",
        ("501", pid),
    )
    conn.commit()
    unbound = pa.dispatch_admin_command(conn, "p unbind Nok", send=send, futures=object(), now_ms=NOW + 4)
    assert unbound["ok"] is True
    assert "ยกเลิกการผูก" in sent[-1]["text"]
    assert ps.get_partner(conn, pid)["telegram_user_id"] is None
    closed = pa.dispatch_admin_command(conn, "p closed", send=send, futures=object(), now_ms=NOW + 5)
    assert closed["ok"] is True
    assert "ยังไม่มีพาร์ทเนอร์ที่ปิด" in sent[-1]["text"]
    conn.close()


def test_web_gate_add_refuses_when_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "web.db")
    _off(conn)
    token = pa.new_web_token()
    row_id = pa.record_web_command(
        conn,
        cmd_text="p add Nok",
        cmd="add",
        partner_name="Nok",
        status="pending",
        reason=None,
        now_ms=NOW,
        token=token,
        expires_ms=NOW + 600_000,
        decided_ms=None,
    )
    data = f"pa:wy:{row_id}:{token}"
    assert len(data.encode("utf-8")) <= 64
    sent, send = _send_capture()
    edited, edit = _edit_capture()
    out = handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=send,
        answer=_answer_capture()[1],
        edit=edit,
        futures=object(),
        now_ms=NOW + 1,
    )
    assert out["reason"] == "telegram_partner_off"
    assert _partner_count(conn) == 0
    assert "LINE MiniApp" in edited[-1]["text"]
    conn.close()


def test_listen_ignores_partner_chats_and_keeps_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "listen.db")
    _off(conn)
    portal_hits: list[str] = []

    def fake_text(*_a: Any, **_k: Any) -> dict[str, Any]:
        portal_hits.append("text")
        return {"ok": True}

    def fake_cb(*_a: Any, **_k: Any) -> dict[str, Any]:
        portal_hits.append("cb")
        return {"ok": True}

    monkeypatch.setattr("jarvise_assist.listen.handle_portal_text", fake_text)
    monkeypatch.setattr("jarvise_assist.listen.handle_portal_callback", fake_cb)
    sent, send = _send_capture()
    answers: list[Any] = []

    def answer(cq_id: str, text: str | None = None) -> bool:
        answers.append((cq_id, text))
        return True

    text_out = process_update(
        conn,
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "chat": {"id": 501, "type": "private"},
                "from": {"id": 501},
                "text": "p",
            },
        },
        send=send,
        answer=answer,
    )
    cb_out = process_update(
        conn,
        {
            "update_id": 2,
            "callback_query": {
                "id": "cq-pp",
                "data": "pp:v",
                "from": {"id": 501},
                "message": {
                    "message_id": 2,
                    "chat": {"id": 501, "type": "private"},
                    "text": "card",
                },
            },
        },
        send=send,
        answer=answer,
    )
    assert text_out == {"ignored": "partner_telegram_off"}
    assert cb_out == {"ignored": "partner_telegram_off"}
    assert portal_hits == []
    assert sent == []
    assert answers == []

    help_out = process_update(
        conn,
        {
            "update_id": 3,
            "message": {
                "message_id": 3,
                "chat": {"id": 42, "type": "private"},
                "from": {"id": 42},
                "text": "p help",
            },
        },
        send=send,
        answer=answer,
    )
    assert help_out["cmd"] == "help"
    assert sent[-1]["text"] == HELP_TEXT

    owner_pp = process_update(
        conn,
        {
            "update_id": 4,
            "callback_query": {
                "id": "cq-own",
                "data": "pp:v",
                "from": {"id": 42},
                "message": {
                    "message_id": 4,
                    "chat": {"id": 42, "type": "private"},
                    "text": "card",
                },
            },
        },
        send=send,
        answer=answer,
    )
    assert owner_pp == {"ignored": "partner_prefix"}
    assert answers[-1][0] == "cq-own"
    conn.close()


def test_db_error_keeps_partner_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "err.db")

    def boom(_conn: Any) -> bool:
        raise sqlite3.OperationalError("disk")

    monkeypatch.setattr(ps, "get_telegram_partner_enabled", boom)
    hits: list[str] = []

    def fake_text(*_a: Any, **_k: Any) -> dict[str, Any]:
        hits.append("text")
        return {"ok": True, "portal": True}

    monkeypatch.setattr("jarvise_assist.listen.handle_portal_text", fake_text)
    caplog.set_level(logging.WARNING)
    out = process_update(
        conn,
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "chat": {"id": 501, "type": "private"},
                "from": {"id": 501},
                "text": "p",
            },
        },
        send=_send_capture()[1],
    )
    assert hits == ["text"]
    assert out.get("portal") is True
    assert "unreadable" in caplog.text
    conn.close()


def test_owner_web_approval_still_works_when_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "wa.db")
    made = auth.signup_email(
        conn,
        email="line-off@example.com",
        password="password1234",
        terms_version=auth.TERMS_VERSION,
        privacy_version=auth.PRIVACY_VERSION,
        now_ms=NOW,
    )
    assert made["ok"] is True
    pid = str(made["partner_id"])
    _off(conn)
    data = f"pa:wa:{pid}"
    assert len(data.encode("utf-8")) <= 64
    out = process_update(
        conn,
        {
            "update_id": 1,
            "callback_query": {
                "id": "cq-wa",
                "data": data,
                "from": {"id": 42},
                "message": {
                    "message_id": 8,
                    "chat": {"id": 42, "type": "private"},
                    "text": "signup",
                },
            },
        },
        send=_send_capture()[1],
        answer=_answer_capture()[1],
        edit=_edit_capture()[1],
    )
    assert out.get("ok") is True
    assert out.get("approval_status") == auth.APPROVAL_APPROVED
    other = auth.signup_email(
        conn,
        email="line-off-2@example.com",
        password="password1234",
        terms_version=auth.TERMS_VERSION,
        privacy_version=auth.PRIVACY_VERSION,
        now_ms=NOW + 1,
    )
    assert other["ok"] is True
    reject = f"pa:wr:{other['partner_id']}"
    out2 = process_update(
        conn,
        {
            "update_id": 2,
            "callback_query": {
                "id": "cq-wr",
                "data": reject,
                "from": {"id": 42},
                "message": {
                    "message_id": 9,
                    "chat": {"id": 42, "type": "private"},
                    "text": "signup",
                },
            },
        },
        send=_send_capture()[1],
        answer=_answer_capture()[1],
        edit=_edit_capture()[1],
    )
    assert out2.get("ok") is True
    assert auth.approval_status(conn, str(other["partner_id"])) == auth.APPROVAL_REJECTED
    conn.close()


def test_release_and_paid_step_do_not_warn_when_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "rel.db")
    made = ps.create_partner(conn, name="Nok", now_ms=NOW)
    pid = str(made["partner_id"])
    conn.execute(
        "UPDATE partner SET telegram_user_id = ?, status = 'closed' WHERE id = ?",
        ("501", pid),
    )
    conn.commit()
    _off(conn)
    calls: list[Any] = []
    warnings = pa._release_closed_binding(
        conn,
        ps.get_partner(conn, pid),
        send=lambda *_a, **_k: calls.append(1),
        note="ปิดแล้ว",
        now_ms=NOW + 1,
    )
    assert calls == []
    assert warnings == []
    assert ps.get_partner(conn, pid)["telegram_user_id"] == "501"

    rid = "pr_0123456789abcdef"
    conn.execute(
        """
        INSERT INTO partner_request (
            id, partner_id, kind, status, payout_state, payout_micro,
            created_at_ms, expires_at_ms, decided_at_ms, source
        ) VALUES (?, ?, 'withdraw_profit', 'confirmed', 'due', ?, ?, ?, ?, 'admin')
        """,
        (rid, pid, 1_000_000, NOW, NOW + 1, NOW),
    )
    conn.execute("UPDATE partner SET status = 'active' WHERE id = ?", (pid,))
    conn.commit()
    sent, send = _send_capture()
    edited, edit = _edit_capture()
    data = f"pa:pd:{rid}"
    out = handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=send,
        answer=_answer_capture()[1],
        edit=edit,
        futures=object(),
        now_ms=NOW + 2,
    )
    assert out["ok"] is True
    state = conn.execute("SELECT payout_state FROM partner_request WHERE id = ?", (rid,)).fetchone()
    assert state["payout_state"] == "paid"
    blob = "\n".join(item["text"] for item in sent + edited)
    assert "แจ้งพาร์ทเนอร์ไม่สำเร็จ" not in blob
    assert all(item.get("chat_id") is None for item in sent)
    conn.close()


def test_cost_when_off_records_without_a_partner_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "cost.db")
    _do_init(conn, monkeypatch)
    client = FakeValueClient(wallet="1000")
    _patch_read(monkeypatch, client)
    sent, send = _send_capture()
    pa.handle_partner_text(
        conn, "p add B", message=_owner_msg(text="p add B"), send=send, futures=client, now_ms=NOW + 1
    )
    client_v = FakeValueClient(wallet="1600")
    _patch_read(monkeypatch, client_v)
    sent_b, send_b = _send_capture()
    pa.handle_partner_text(
        conn,
        "p dep B 600",
        message=_owner_msg(text="p dep B 600"),
        send=send_b,
        futures=client_v,
        now_ms=NOW + 2,
    )
    rid = sent_b[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[-1]
    _confirm_dep(conn, rid, client_v, monkeypatch, now_ms=NOW + 3)
    b_id = str(conn.execute("SELECT id FROM partner WHERE name='B'").fetchone()["id"])
    issued = ps.create_invite(conn, b_id, now_ms=NOW + 4)
    assert ps.bind_invite(conn, issued["code"], "501", admin_chat_id="42", now_ms=NOW + 5)["ok"]
    _off(conn)
    calls: list[dict[str, Any]] = []

    def send2(text: str, **kwargs: Any) -> int:
        calls.append({"text": text, **kwargs})
        return len(calls)

    out = pa.handle_partner_text(
        conn,
        "p cost B 550 adjust down",
        message=_owner_msg(text="p cost B 550 adjust down"),
        send=send2,
        futures=client_v,
        now_ms=NOW + 6,
    )
    assert out["ok"] is True
    assert not any(item.get("chat_id") == "501" for item in calls)
    assert all("แจ้งพาร์ทเนอร์ไม่สำเร็จ" not in item["text"] for item in calls)
    assert ps.verify_ledger(conn)["ok"] is True
    conn.close()


def test_thb_notice_noop_does_not_stick_the_payout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "thb.db")
    assert "ชำระเศษ" in thb.carry_notice_from_db(conn, "pt_missing")
    _off(conn)
    caplog.set_level(logging.INFO)
    assert thb.carry_notice_from_db(conn, "pt_missing") == ""
    assert thb.partner_notice(conn, RID) == ""
    assert thb.correction_notice(conn, RID, {}) == ""
    assert "partner telegram notice skipped" in caplog.text
    assert "pt_missing" not in caplog.text
    assert RID not in caplog.text

    conn.execute("DELETE FROM partner_settings WHERE key = ?", (ps.TELEGRAM_PARTNER_KEY,))
    conn.commit()
    pid = _partner(conn)
    _bind(conn, pid)
    _paid_request(conn, pid)
    sent, send = _send_capture()
    preview = pa.handle_partner_text(conn, _paid_cmd(), message=_msg("x"), send=send, now_ms=RECORDED_AT)
    _off(conn)
    edited, edit = _edit_capture()
    saved = handle_partner_callback(
        conn,
        f"pa:fy:{RID}:{preview['token']}",
        callback=_cb(f"pa:fy:{RID}:{preview['token']}"),
        send=send,
        answer=lambda *_a, **_k: None,
        edit=edit,
        now_ms=RECORDED_AT,
    )
    assert saved["notified"] is False
    assert fx.current_fx(conn, RID) is not None
    card = edited[-1]["text"]
    assert "ข้ามแจ้ง Telegram" in card
    assert "แจ้งพาร์ทเนอร์ไม่สำเร็จ" not in card
    assert "แจ้งพาร์ทเนอร์แล้ว" not in card
    buttons = edited[-1]["reply_markup"]["inline_keyboard"]
    assert buttons == []
    assert all(item.get("chat_id") != TG for item in sent)
    conn.close()
