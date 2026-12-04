"""Default admin share, per-partner override, and portal limits. A tap confirms the write."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.test_admin_partner_api import _auth_headers
from tests.test_partner_admin import (
    NOW,
    _answer_capture,
    _edit_capture,
    _owner_cb,
    _owner_msg,
    _send_capture,
)

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_ledger as pl
from jarvise_assist import partner_rules
from jarvise_assist import partner_store as ps
from jarvise_assist.partner_audit import GuardResult
from jarvise_assist.partner_value import AccountValue
from jarvise_ingest.db import SCHEMA_VERSION, _migrate_partner_fee_settings, open_db
from jarvise_web.app import app

D = Decimal
pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _env(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setenv("JARVISE_DB", str(path))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    monkeypatch.setenv("JARVISE_TEST_NO_KYC_SEED", "1")


def _headers() -> dict[str, str]:
    headers = _auth_headers()
    headers["X-Jarvise-Admin"] = "1"
    headers["Origin"] = "http://testserver"
    headers["Content-Type"] = "application/json"
    return headers


def _value(amount: str) -> AccountValue:
    return AccountValue(
        wallet=D(amount),
        unrealized=D("0"),
        value=D(amount),
        open_positions=0,
        read_at_ms=NOW,
    )


def _patch_reads(monkeypatch: pytest.MonkeyPatch, amount: str, *, block: bool = False) -> None:
    monkeypatch.setattr(pa, "_read_v", lambda *_a, **_k: _value(amount))

    def _guard(*_a: Any, **_k: Any) -> tuple[GuardResult, str]:
        status = "no_client" if block else "ok"
        return GuardResult(status=status, checked_at_ms=NOW, findings=[], warn=False, error=None), ""

    monkeypatch.setattr(pa, "_transfer_guard", _guard)


def _seed(conn: sqlite3.Connection, *, names: list[tuple[str, str, str]]) -> None:
    """Admin plus partners. Each tuple is name, units, cost. NAV is 1 when value equals total units."""
    ps.create_partner(conn, name="Admin", is_admin=True, now_ms=NOW)
    for index, (name, units, cost) in enumerate(names):
        created = ps.create_partner(conn, name=name, now_ms=NOW + index + 1)
        assert created["ok"]
        conn.execute(
            """
            UPDATE partner
            SET units_e8 = ?, cost_micro = ?, telegram_user_id = ?
            WHERE id = ?
            """,
            (
                ps.units_to_e8(D(units)),
                ps.usdt_to_micro(D(cost)),
                str(100 + index),
                created["partner_id"],
            ),
        )
    conn.commit()


def _tap(
    conn: sqlite3.Connection,
    sent: list[dict[str, Any]],
    send: Any,
    *,
    now_ms: int = NOW,
) -> dict[str, Any]:
    data = sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert len(data.encode("utf-8")) <= 64
    return pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=send,
        answer=_answer_capture()[1],
        edit=_edit_capture()[1],
        futures=object(),
        now_ms=now_ms,
    )


def _partner_notices(sent: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in sent if item.get("chat_id") is not None]


def test_schema_is_46() -> None:
    assert SCHEMA_VERSION == 46


def test_override_beats_default_and_backfill_copies_only_a_custom_rate(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "backfill.db")
    ps.create_partner(conn, name="Admin", is_admin=True, now_ms=NOW)
    custom = ps.create_partner(conn, name="Custom", now_ms=NOW + 1)
    standard = ps.create_partner(conn, name="Standard", now_ms=NOW + 2)
    conn.execute(
        "UPDATE partner SET fee_rate_bps = 4000, fee_rate_override_bps = NULL WHERE id = ?",
        (custom["partner_id"],),
    )
    conn.execute("DELETE FROM partner_settings WHERE key = ?", ("_fee_override_backfilled",))
    conn.commit()
    _migrate_partner_fee_settings(conn)
    conn.commit()
    custom_row = ps.get_partner(conn, str(custom["partner_id"]))
    standard_row = ps.get_partner(conn, str(standard["partner_id"]))
    admin = ps.admin_partner(conn)
    assert custom_row is not None and standard_row is not None and admin is not None
    assert int(custom_row["fee_rate_override_bps"]) == 4000
    assert standard_row["fee_rate_override_bps"] is None
    assert admin["fee_rate_override_bps"] is None
    conn.execute("UPDATE partner_settings SET value = '3000' WHERE key = 'fee_default_bps'")
    conn.commit()
    assert ps.effective_fee_bps(conn, custom_row) == 4000
    fresh = ps.get_partner(conn, str(standard_row["id"]))
    assert fresh is not None
    assert ps.effective_fee_bps(conn, fresh) == 3000
    assert ps.effective_fee_bps(conn, admin) == 0
    conn.close()


def test_fee_change_settles_profit_at_the_old_rate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "settle.db")
    _seed(conn, names=[("Bob", "200", "100")])
    _patch_reads(monkeypatch, "200")
    before_units = ps.total_units(conn)
    sent, send = _send_capture()
    preview = pa.dispatch_admin_command(conn, "p fee Bob 30", send=send, futures=object(), now_ms=NOW)
    assert preview["ok"] is True
    assert "50%" in sent[-1]["text"] and "30%" in sent[-1]["text"]
    assert ps.fee_default_bps(conn) == 5000
    assert _tap(conn, sent, send)["ok"] is True
    row = ps.get_partner(conn, str(ps.list_partners(conn)[1]["id"]))
    assert row is not None
    assert ps.effective_fee_bps(conn, row) == 3000
    assert ps.usdt_from_micro(int(row["cost_micro"])) == D("150")
    event = conn.execute(
        """
        SELECT fee_micro, note FROM partner_event
        WHERE partner_id = ? AND kind = 'convert'
        """,
        (row["id"],),
    ).fetchone()
    assert event is not None
    assert ps.usdt_from_micro(int(event["fee_micro"])) == D("50")
    assert event["note"] == ps.FEE_CHANGE_NOTE
    assert ps.total_units(conn) == before_units
    assert ps.payouts_due_total(conn) == D("0")
    later = pl.value_of(
        units=ps.units_from_e8(int(row["units_e8"])),
        cost=ps.usdt_from_micro(int(row["cost_micro"])),
        fee_rate=ps.fee_rate_from_bps(ps.effective_fee_bps(conn, row)),
        nav=D("1.10"),
    )
    assert later.profit == D("15.000000")
    assert later.fee == D("4.500000")
    notices = _partner_notices(sent)
    assert len(notices) == 1
    assert notices[0]["chat_id"] == "100"
    assert "เปลี่ยนจาก 50% เป็น 30%" in notices[0]["text"]
    assert "ตัดรอบที่ 50%" in notices[0]["text"]
    conn.close()


def test_default_change_skips_an_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "skip.db")
    _seed(conn, names=[("Bob", "200", "100"), ("Cara", "10", "10")])
    cara = [row for row in ps.list_partners(conn) if row["name"] == "Cara"][0]
    conn.execute(
        "UPDATE partner SET fee_rate_override_bps = 4000 WHERE id = ?",
        (cara["id"],),
    )
    conn.commit()
    _patch_reads(monkeypatch, "410")
    sent, send = _send_capture()
    assert pa.dispatch_admin_command(conn, "p fee default 30", send=send, futures=object(), now_ms=NOW)["ok"]
    assert "Cara" not in sent[-1]["text"]
    assert _tap(conn, sent, send)["ok"] is True
    bob = [row for row in ps.list_partners(conn) if row["name"] == "Bob"][0]
    cara = [row for row in ps.list_partners(conn) if row["name"] == "Cara"][0]
    assert ps.effective_fee_bps(conn, bob) == 3000
    assert ps.effective_fee_bps(conn, cara) == 4000
    assert [item["chat_id"] for item in _partner_notices(sent)] == ["100"]
    conn.close()


def test_fee_notice_only_for_active_and_settle_text_only_when_converted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "notice.db")
    _seed(conn, names=[("Closed", "10", "10"), ("Loss", "100", "200"), ("Gain", "200", "100")])
    closed = [row for row in ps.list_partners(conn) if row["name"] == "Closed"][0]
    conn.execute("UPDATE partner SET status = 'closed' WHERE id = ?", (closed["id"],))
    conn.commit()
    chats = {
        str(row["name"]): str(row["telegram_user_id"])
        for row in ps.list_partners(conn)
        if int(row["is_admin"] or 0) == 0
    }
    _patch_reads(monkeypatch, "300")
    sent, send = _send_capture()
    assert pa.dispatch_admin_command(conn, "p fee default 30", send=send, futures=object(), now_ms=NOW)["ok"]
    assert _tap(conn, sent, send)["ok"] is True
    notices = _partner_notices(sent)
    by_chat = {str(item["chat_id"]): str(item["text"]) for item in notices}
    assert chats["Closed"] not in by_chat
    short = "ส่วนแบ่งแอดมินเปลี่ยนจาก 50% เป็น 30% ตั้งแต่วันนี้"
    assert by_chat[chats["Loss"]] == short
    assert "ตัดรอบ" not in by_chat[chats["Loss"]]
    gain = [text for chat, text in by_chat.items() if chat == chats["Gain"]]
    assert gain == [f"{short} · กำไรก่อนหน้านี้ตัดรอบที่ 50% แล้ว"]
    conn.close()


def test_guard_block_and_flat_profit_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "guard.db")
    _seed(conn, names=[("Bob", "100", "100")])
    _patch_reads(monkeypatch, "100", block=True)
    sent, send = _send_capture()
    pa.dispatch_admin_command(conn, "p fee Bob 30", send=send, futures=object(), now_ms=NOW)
    blocked = _tap(conn, sent, send)
    assert blocked["ok"] is False
    assert blocked["reason"] == "unrecorded_transfer"
    row = [item for item in ps.list_partners(conn) if item["name"] == "Bob"][0]
    assert row["fee_rate_override_bps"] is None
    assert conn.execute("SELECT COUNT(*) AS n FROM partner_event").fetchone()["n"] == 0
    pending = conn.execute("SELECT status FROM partner_web_commands WHERE cmd = 'fee'").fetchone()
    assert pending["status"] == "pending"

    _patch_reads(monkeypatch, "100", block=False)
    sent2, send2 = _send_capture()
    pa.dispatch_admin_command(conn, "p fee Bob 30", send=send2, futures=object(), now_ms=NOW + 1)
    assert _tap(conn, sent2, send2, now_ms=NOW + 1)["ok"] is True
    row = [item for item in ps.list_partners(conn) if item["name"] == "Bob"][0]
    assert int(row["fee_rate_override_bps"]) == 3000
    assert ps.usdt_from_micro(int(row["cost_micro"])) == D("100")
    assert conn.execute("SELECT COUNT(*) AS n FROM partner_event WHERE kind = 'convert'").fetchone()["n"] == 0

    conn2 = open_db(tmp_path / "rollback.db")
    _seed(conn2, names=[("Bob", "200", "100"), ("Cara", "200", "100")])
    _patch_reads(monkeypatch, "400")
    real = ps._apply_convert_tx
    calls = {"n": 0}

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] >= 2:
            return {"ok": False, "reason": "boom"}
        return real(*args, **kwargs)

    monkeypatch.setattr(ps, "_apply_convert_tx", _boom)
    sent3, send3 = _send_capture()
    pa.dispatch_admin_command(conn2, "p fee default 30", send=send3, futures=object(), now_ms=NOW)
    failed = _tap(conn2, sent3, send3)
    assert failed["ok"] is False
    assert ps.fee_default_bps(conn2) == 5000
    assert conn2.execute("SELECT COUNT(*) AS n FROM partner_event").fetchone()["n"] == 0
    assert conn2.execute("SELECT COUNT(*) AS n FROM partner_settings_log").fetchone()["n"] == 0
    bob = [item for item in ps.list_partners(conn2) if item["name"] == "Bob"][0]
    assert ps.usdt_from_micro(int(bob["cost_micro"])) == D("100")
    still = conn2.execute(
        "SELECT status FROM partner_web_commands WHERE cmd = 'fee' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert still["status"] == "pending"
    conn.close()
    conn2.close()


def test_limits_come_from_settings_and_admin_cv_ignores_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "limits.db")
    assert pa.parse_partner_command("p limits convert 0") == {"error": "usage"}
    assert pa.parse_partner_command("p limits deposit 5") == {"error": "usage"}
    assert pa.parse_partner_command("p fee default 91") == {"error": "usage"}
    _seed(conn, names=[("Bob", "200", "100")])
    conn.execute("UPDATE partner_settings SET value = '1000' WHERE key = 'min_convert_share_usdt'")
    conn.commit()
    row = [item for item in ps.list_partners(conn) if item["name"] == "Bob"][0]
    blocked = partner_rules.block(conn, row, "convert", nav=D("1"), now_ms=NOW)
    assert blocked is not None and blocked.code == "convert_min"
    assert "1000" in blocked.toast
    assert ps.apply_deposit(conn, str(row["id"]), D("1"), D("201"), NOW)["ok"]
    _patch_reads(monkeypatch, "201")
    sent, send = _send_capture()
    result = pa.dispatch_admin_command(conn, "p cv Bob", send=send, futures=object(), now_ms=NOW)
    assert result["ok"] is True
    data = sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert data.startswith("pa:ry:")
    conn.close()


def test_typed_command_text_is_unchanged() -> None:
    assert pa.parse_partner_command("p add Bob") == {"cmd": "add", "name": "Bob"}
    dep = pa.parse_partner_command("p dep Bob 100")
    assert dep is not None and dep["cmd"] == "dep" and dep["name"] == "Bob"
    assert pa.parse_partner_command("p cv Bob") == {"cmd": "cv", "name": "Bob"}


def test_two_line_p_limits_gets_one_line_reply_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "one_line.db")
    _seed(conn, names=[("Bob", "100", "100")])
    text = "p limits convert 25\np limits withdraw 30"
    sent, send = _send_capture()
    out = pa.handle_partner_text(
        conn,
        text,
        message=_owner_msg(text=text),
        send=send,
        futures=object(),
        now_ms=NOW,
    )
    assert out == {"ok": False, "reason": "one_line"}
    assert sent == [{"text": pa._ONE_LINE_MSG, "reply_markup": None, "message_id": 1}]
    assert conn.execute("SELECT COUNT(*) AS n FROM partner_web_commands").fetchone()["n"] == 0
    assert ps.min_convert_share_usdt(conn) == D("20")
    conn.close()


def test_web_post_waits_for_the_tap_and_settings_get_does_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "web.db"
    _env(monkeypatch, path)
    conn = open_db(path)
    _seed(conn, names=[("Bob", "200", "100")])
    _patch_reads(monkeypatch, "200")
    monkeypatch.setattr("jarvise_web.admin_partner_api.build_futures_client", lambda: object())
    sent: list[dict[str, Any]] = []

    def _send(text: str, **kwargs: Any) -> int:
        sent.append(
            {"text": text, "reply_markup": kwargs.get("reply_markup"), "chat_id": kwargs.get("chat_id")}
        )
        return len(sent)

    monkeypatch.setattr("jarvise_web.admin_partner_api.send_message", _send)
    before_settings = conn.execute(
        "SELECT key, value, updated_ms FROM partner_settings ORDER BY key"
    ).fetchall()
    before_events = conn.execute("SELECT COUNT(*) AS n FROM partner_event").fetchone()["n"]
    client = TestClient(app)
    posted = client.post(
        "/api/admin/partner/command",
        headers=_headers(),
        json={"cmd": "fee", "mode": "partner", "name": "Bob", "percent": "30"},
    )
    assert posted.status_code == 200
    assert posted.json()["status"] == "sent_to_telegram"
    after = conn.execute("SELECT key, value, updated_ms FROM partner_settings ORDER BY key").fetchall()
    assert [tuple(row) for row in after] == [tuple(row) for row in before_settings]
    assert conn.execute("SELECT COUNT(*) AS n FROM partner_event").fetchone()["n"] == before_events
    got = client.get("/api/admin/partner/settings", headers=_auth_headers())
    assert got.status_code == 200
    body = got.json()
    assert body["settings"]["fee_default_bps"] == 5000
    assert "telegram" not in str(body).lower()
    still = conn.execute("SELECT key, value, updated_ms FROM partner_settings ORDER BY key").fetchall()
    assert [tuple(row) for row in still] == [tuple(row) for row in before_settings]
    conn.close()
