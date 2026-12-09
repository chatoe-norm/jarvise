"""Ops web composes partner commands. Telegram still confirms every ledger write."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.test_admin_partner_api import FORM, _auth_headers
from tests.test_partner_admin import NOW, _answer_capture, _do_init, _edit_capture, _owner_cb, _send_capture

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_fx as fx
from jarvise_assist import partner_kyc as pk
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_thb as thb
from jarvise_ingest.db import open_db
from jarvise_web.app import app

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _headers(origin: str = "http://testserver") -> dict[str, str]:
    headers = _auth_headers()
    headers["X-Jarvise-Admin"] = "1"
    headers["Origin"] = origin
    headers["Content-Type"] = "application/json"
    return headers


def _env(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setenv("JARVISE_DB", str(path))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    monkeypatch.setenv("JARVISE_TEST_NO_KYC_SEED", "1")


def _capture_telegram(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    def send(text: str, **kwargs: Any) -> int:
        sent.append({"text": text, "reply_markup": kwargs.get("reply_markup")})
        return len(sent)

    monkeypatch.setattr("jarvise_web.admin_partner_api.send_message", send)
    return sent


def _events(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM partner_event").fetchone()["n"])


def _partners(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM partner").fetchone()["n"])


def _ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[sqlite3.Connection, Any]:
    path = tmp_path / "web.db"
    _env(monkeypatch, path)
    conn = open_db(path)
    client = _do_init(conn, monkeypatch)
    sent, send = _send_capture()
    pa.handle_partner_text(
        conn,
        "p add Bob",
        message={"chat": {"id": 42, "type": "private"}, "from": {"id": 42}},
        send=send,
        futures=client,
        now_ms=NOW + 20,
    )
    assert sent and "เพิ่ม Bob" in sent[0]["text"]
    monkeypatch.setattr("jarvise_web.admin_partner_api.build_futures_client", lambda: client)
    return conn, client


def test_compose_canonical_text() -> None:
    reason = "ปรับตามยอดจริง"
    cases: list[tuple[dict[str, Any], str]] = [
        ({"cmd": "init"}, "p init"),
        ({"cmd": "add", "name": "Bob"}, "p add Bob"),
        ({"cmd": "dep", "name": "Bob", "amount": "100"}, "p dep Bob 100"),
        ({"cmd": "cost", "name": "Bob", "new_cost": "10", "reason": reason}, f"p cost Bob 10 {reason}"),
        ({"cmd": "invite", "name": "Bob"}, "p invite Bob"),
        ({"cmd": "unbind", "name": "Bob"}, "p unbind Bob"),
        ({"cmd": "cv", "name": "Bob"}, "p cv Bob"),
        ({"cmd": "wd", "name": "Bob"}, "p wd Bob"),
        ({"cmd": "close", "name": "Bob"}, "p close Bob"),
        (
            {"cmd": "paid", "target": "Bob", "sold": "1", "rate": "33", "trade": "1", "net": "30"},
            "p paid Bob sold=1 rate=33 trade=1 net=30",
        ),
        (
            {"cmd": "fix", "target": "#abc123", "reason": reason, "net": "30"},
            f"p fix #abc123 net=30\n{reason}",
        ),
        (
            {"cmd": "carry", "name": "Bob", "amount": "1", "rate": "33", "reason": reason},
            f"p carry Bob settle 1 33\n{reason}",
        ),
        ({"cmd": "owner", "side": "dep", "amount": "50", "tran_id": "T1"}, "p owner dep 50 T1"),
    ]
    for body, text in cases:
        out = pa.compose_web_command(body)
        assert out["ok"] is True, body
        assert out["cmd_text"] == text


def test_invalid_command_uses_telegram_thai() -> None:
    assert pa.compose_web_command({"cmd": "kyc", "name": "Bob"})["message_th"] == pa.HELP_TEXT
    assert pa.compose_web_command({"cmd": "help"})["message_th"] == pa.HELP_TEXT
    short = pa.compose_web_command({"cmd": "cost", "name": "Bob", "new_cost": "1", "reason": "สั้น"})
    assert short["message_th"] == pa.thai_reason("reason_short")
    bad_paid = pa.compose_web_command(
        {"cmd": "paid", "target": "Bob", "sold": "1.1234567", "rate": "33", "trade": "1", "net": "30"}
    )
    assert bad_paid["message_th"] == thb._DECIMALS
    assert pa.compose_web_command({"cmd": "add", "name": "bad name"})["message_th"] == pa.HELP_TEXT


@pytest.mark.parametrize(
    "path",
    (
        "/api/admin/partner/command",
        "/api/admin/partner/commands",
        "/api/admin/partner/due/pr_0123456789abcdef/resend",
    ),
)
def test_write_routes_require_auth(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    client = TestClient(app)
    if path.endswith("/commands"):
        resp = client.get(path)
    else:
        resp = client.post(path, json={"cmd": "init"})
    assert resp.status_code == 401


def test_csrf_rejects_missing_header_and_foreign_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch, tmp_path / "csrf.db")
    client = TestClient(app)
    auth = _auth_headers()
    auth["Content-Type"] = "application/json"
    auth["Origin"] = "http://testserver"
    missing = client.post("/api/admin/partner/command", json={"cmd": "init"}, headers=auth)
    assert missing.status_code == 403
    foreign = _headers("http://evil.example")
    blocked = client.post("/api/admin/partner/command", json={"cmd": "init"}, headers=foreign)
    assert blocked.status_code == 403


def test_http_rejects_kyc_help_and_bad_input_without_telegram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _client = _ready(tmp_path, monkeypatch)
    sent = _capture_telegram(monkeypatch)
    before = _events(conn)
    http = TestClient(app)
    for body in ({"cmd": "kyc", "name": "Bob"}, {"cmd": "help"}, {"cmd": "add", "name": "nope name"}):
        resp = http.post("/api/admin/partner/command", json=body, headers=_headers())
        assert resp.status_code == 400
        assert resp.json()["detail"] == pa.HELP_TEXT
    short = http.post(
        "/api/admin/partner/command",
        json={"cmd": "cost", "name": "Bob", "new_cost": "1", "reason": "สั้น"},
        headers=_headers(),
    )
    assert short.status_code == 400
    assert short.json()["detail"] == pa.thai_reason("reason_short")
    decimals = http.post(
        "/api/admin/partner/command",
        json={"cmd": "paid", "target": "Bob", "sold": "1.1234567", "rate": "33", "trade": "1", "net": "1"},
        headers=_headers(),
    )
    assert decimals.status_code == 400
    assert decimals.json()["detail"] == thb._DECIMALS
    assert sent == []
    assert _events(conn) == before
    conn.close()


def test_gated_post_is_pending_until_one_telegram_tap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, client = _ready(tmp_path, monkeypatch)
    sent = _capture_telegram(monkeypatch)

    def _forbid(label: str) -> Any:
        def _no(*_a: Any, **_k: Any) -> Any:
            raise AssertionError(label)

        return _no

    monkeypatch.setattr(pa.ps, "create_partner", _forbid("create_partner"))
    monkeypatch.setattr(pa.ps, "apply_adjust_cost", _forbid("apply_adjust_cost"))
    monkeypatch.setattr(pa.ps, "create_invite", _forbid("create_invite"))
    monkeypatch.setattr(pa.ps, "unbind_partner", _forbid("unbind_partner"))
    http = TestClient(app)
    reason = "ปรับตามยอดจริง"
    bodies = [
        {"cmd": "add", "name": "Carol"},
        {"cmd": "cost", "name": "Bob", "new_cost": "10", "reason": reason},
        {"cmd": "invite", "name": "Bob"},
        {"cmd": "unbind", "name": "Bob"},
    ]
    expected = [
        "p add Carol",
        f"p cost Bob 10 {reason}",
        "p invite Bob",
        "p unbind Bob",
    ]
    for body, _text in zip(bodies, expected, strict=True):
        resp = http.post("/api/admin/partner/command", json=body, headers=_headers())
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["status"] == "awaiting_telegram_confirm"
        assert "message" not in payload
        assert "/start " not in resp.text
    assert len(sent) == 4
    assert sent[0]["text"] == "🖥 คำสั่งจากเว็บ: p add Carol"
    markup = sent[0]["reply_markup"]["inline_keyboard"][0]
    assert markup[0]["callback_data"].startswith("pa:wy:")
    assert markup[1]["callback_data"].startswith("pa:wn:")
    assert len(markup[0]["callback_data"]) <= 64
    stored = conn.execute(
        "SELECT cmd_text, status, token_hash FROM partner_web_commands ORDER BY id"
    ).fetchall()
    assert [row["cmd_text"] for row in stored] == expected
    assert {row["status"] for row in stored} == {"pending"}
    assert all(row["token_hash"] and "pa:" not in row["token_hash"] for row in stored)
    assert _partners(conn) == 2
    listed = http.get("/api/admin/partner/commands", headers=_auth_headers())
    assert listed.status_code == 200
    blob = listed.text
    assert "token_hash" not in blob and "cmd_text" not in blob and "pa:wy:" not in blob
    conn.close()
    del client


def test_cost_gate_confirms_once_and_cancel_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, client = _ready(tmp_path, monkeypatch)
    sent = _capture_telegram(monkeypatch)
    http = TestClient(app)
    reason = "ปรับตามยอดจริง"
    first = http.post(
        "/api/admin/partner/command",
        json={"cmd": "cost", "name": "Bob", "new_cost": "12", "reason": reason},
        headers=_headers(),
    )
    assert first.status_code == 200
    data = sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    cancel_body = {
        "cmd": "cost",
        "name": "Bob",
        "new_cost": "13",
        "reason": reason,
    }
    second = http.post("/api/admin/partner/command", json=cancel_body, headers=_headers())
    assert second.status_code == 200
    cancel_data = sent[1]["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
    events_before = _events(conn)
    edited, edit = _edit_capture()
    pa.handle_partner_callback(
        conn,
        cancel_data,
        callback=_owner_cb(data=cancel_data),
        send=_send_capture()[1],
        answer=_answer_capture()[1],
        edit=edit,
        futures=client,
        now_ms=NOW + 50_000,
    )
    assert edited[0]["text"] == "ยกเลิกแล้ว"
    assert _events(conn) == events_before
    cancelled = conn.execute("SELECT status FROM partner_web_commands WHERE cmd_text LIKE '%13%'").fetchone()
    assert cancelled["status"] == "cancelled"

    _edited2, edit2 = _edit_capture()
    answers2, answer2 = _answer_capture()
    out = pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data, mid=9),
        send=_send_capture()[1],
        answer=answer2,
        edit=edit2,
        futures=client,
        now_ms=NOW + 60_000,
    )
    assert out.get("ok") is True
    assert _events(conn) == events_before + 1
    kind = conn.execute("SELECT kind, actor FROM partner_event ORDER BY created_at_ms DESC").fetchone()
    assert kind["kind"] == "adjust_cost"
    assert kind["actor"] == "admin"
    confirmed = conn.execute("SELECT status FROM partner_web_commands WHERE cmd_text LIKE '%12%'").fetchone()
    assert confirmed["status"] == "confirmed"
    again_events = _events(conn)
    pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data, mid=9),
        send=_send_capture()[1],
        answer=_answer_capture()[1],
        edit=_edit_capture()[1],
        futures=client,
        now_ms=NOW + 70_000,
    )
    assert _events(conn) == again_events
    assert answers2
    conn.close()


def test_expired_gate_does_not_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, client = _ready(tmp_path, monkeypatch)
    sent = _capture_telegram(monkeypatch)
    resp = TestClient(app).post(
        "/api/admin/partner/command",
        json={"cmd": "add", "name": "Nina"},
        headers=_headers(),
    )
    assert resp.status_code == 200
    data = sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    conn.execute("UPDATE partner_web_commands SET expires_ms = 1")
    conn.commit()
    before = _partners(conn)
    edited, edit = _edit_capture()
    pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=_send_capture()[1],
        answer=_answer_capture()[1],
        edit=edit,
        futures=client,
        now_ms=NOW,
    )
    assert edited[0]["text"] == pa._GATE_EXPIRED_MSG
    assert _partners(conn) == before
    assert conn.execute("SELECT status FROM partner_web_commands").fetchone()["status"] == "expired"
    conn.close()


def test_own_confirm_post_does_not_commit_an_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "own.db"
    _env(monkeypatch, path)
    from jarvise_ingest.db import open_db

    conn = open_db(path)
    client = _do_init(conn, monkeypatch)
    monkeypatch.setattr("jarvise_web.admin_partner_api.build_futures_client", lambda: client)
    sent = _capture_telegram(monkeypatch)
    before = _events(conn)
    resp = TestClient(app).post("/api/admin/partner/command", json={"cmd": "init"}, headers=_headers())
    assert resp.status_code == 200
    assert resp.json() == {"ok": False, "reason": "already_init", "message_th": "ตั้งต้นไปแล้ว"}
    assert _events(conn) == before
    row = conn.execute("SELECT status, token_hash, cmd FROM partner_web_commands").fetchone()
    assert row["status"] == "failed" and row["cmd"] == "init" and row["token_hash"] is None

    fresh = tmp_path / "fresh.db"
    _env(monkeypatch, fresh)
    fresh_conn = open_db(fresh)
    monkeypatch.setattr("jarvise_web.admin_partner_api.build_futures_client", lambda: client)
    sent.clear()
    resp2 = TestClient(app).post("/api/admin/partner/command", json={"cmd": "init"}, headers=_headers())
    assert resp2.json()["status"] == "sent_to_telegram"
    assert "text" not in resp2.json()
    assert _events(fresh_conn) == 0
    assert "pa:iy" in str(sent[-1]["reply_markup"])
    fresh_conn.close()
    conn.close()


def test_dep_post_leaves_events_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _client = _ready(tmp_path, monkeypatch)
    bob = conn.execute("SELECT id FROM partner WHERE name = 'Bob'").fetchone()
    assert pk.admin_set_kyc(conn, str(bob["id"]), FORM, "ตั้งครั้งแรก", NOW)["ok"] is True
    _capture_telegram(monkeypatch)
    before = _events(conn)
    resp = TestClient(app).post(
        "/api/admin/partner/command",
        json={"cmd": "dep", "name": "Bob", "amount": "100"},
        headers=_headers(),
    )
    assert resp.status_code == 200
    assert _events(conn) == before
    pending = conn.execute(
        "SELECT status FROM partner_request WHERE kind = 'deposit' AND status = 'pending'"
    ).fetchall()
    assert len(pending) <= 1
    stored = conn.execute("SELECT cmd_text, status FROM partner_web_commands").fetchone()
    assert stored["cmd_text"] == "p dep Bob 100"
    conn.close()


def test_web_draft_entered_by_reaches_the_existing_tap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _client = _ready(tmp_path, monkeypatch)
    bob = conn.execute("SELECT id FROM partner WHERE name = 'Bob'").fetchone()
    created = ps.create_request(conn, str(bob["id"]), "withdraw_profit", NOW + 30, source="admin")
    assert created["ok"] is True
    rid = str(created["request_id"])
    staged = fx.stage_fx_draft(
        conn,
        request_id=rid,
        mode="paid",
        payload={"op": "paid"},
        created_by="web",
        now_ms=NOW + 40,
    )
    assert staged["ok"] is True
    seen: dict[str, str] = {}

    def _confirm(*_a: Any, **kwargs: Any) -> dict[str, Any]:
        seen["entered_by"] = str(kwargs["entered_by"])
        return {"ok": True, "cmd": "paid"}

    monkeypatch.setattr(pa.thb, "confirm_callback", _confirm)
    data = f"pa:fy:{rid}:{staged['token']}"
    pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=_send_capture()[1],
        answer=_answer_capture()[1],
        edit=_edit_capture()[1],
        futures=None,
        now_ms=NOW + 50,
    )
    assert seen["entered_by"] == "web"
    assert pa._fx_callback_entered_by(conn, data) == "web"
    conn.execute("UPDATE partner_payout_fx_draft SET created_by = 'admin' WHERE request_id = ?", (rid,))
    conn.commit()
    assert pa._fx_callback_entered_by(conn, data) == "admin"
    conn.close()


def test_resend_sends_the_paid_button_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _client = _ready(tmp_path, monkeypatch)
    bob = conn.execute("SELECT id FROM partner WHERE name = 'Bob'").fetchone()
    rid = "pr_" + "ab" * 8
    conn.execute(
        """
        INSERT INTO partner_request (
            id, partner_id, kind, status, payout_state, payout_micro,
            created_at_ms, expires_at_ms, decided_at_ms
        ) VALUES (?, ?, 'withdraw_profit', 'confirmed', 'due', 1000000, ?, ?, ?)
        """,
        (rid, str(bob["id"]), NOW, NOW + 1, NOW),
    )
    conn.commit()
    before = conn.execute(
        "SELECT payout_micro, status, payout_state FROM partner_request WHERE id = ?", (rid,)
    ).fetchone()
    sent = _capture_telegram(monkeypatch)
    missing = TestClient(app).post(
        "/api/admin/partner/due/pr_0000000000000000/resend",
        json={},
        headers=_headers(),
    )
    assert missing.status_code == 404
    resp = TestClient(app).post(f"/api/admin/partner/due/{rid}/resend", json={}, headers=_headers())
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "status": "sent_to_telegram"}
    assert "USDT" not in resp.text
    assert sent[-1]["reply_markup"] == pa._paid_button(rid)
    after = conn.execute(
        "SELECT payout_micro, status, payout_state FROM partner_request WHERE id = ?", (rid,)
    ).fetchone()
    assert tuple(after) == tuple(before)
    conn.close()


def test_stale_pending_lists_as_expired_without_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "web.db"
    _env(monkeypatch, path)
    conn = open_db(path)
    now = int(time.time() * 1000)
    conn.executemany(
        """
        INSERT INTO partner_web_commands (
            token_hash, cmd_text, cmd, partner_name, status,
            created_ms, expires_ms
        ) VALUES (?, ?, 'add', ?, 'pending', ?, ?)
        """,
        (
            ("a" * 64, "p add Old", "Old", now - 700_000, now - 1),
            ("b" * 64, "p add New", "New", now, now + 600_000),
        ),
    )
    conn.commit()
    before = conn.execute(
        "SELECT id, status, decided_ms, expires_ms FROM partner_web_commands ORDER BY id"
    ).fetchall()
    listed = TestClient(app).get("/api/admin/partner/commands", headers=_auth_headers())
    assert listed.status_code == 200
    by_name = {row["partner_name"]: row["status"] for row in listed.json()["rows"]}
    assert by_name == {"Old": "expired", "New": "pending"}
    after = conn.execute(
        "SELECT id, status, decided_ms, expires_ms FROM partner_web_commands ORDER BY id"
    ).fetchall()
    assert [tuple(row) for row in after] == [tuple(row) for row in before]
    assert all(row["status"] == "pending" for row in after)
    conn.close()


def test_routes_stay_off_the_partner_prefix() -> None:
    from jarvise_web.admin_partner_api import router as admin_router
    from jarvise_web.partner_portal_api import router as partner_router

    partner_paths = {getattr(route, "path", "") for route in partner_router.routes}
    assert not any(
        path.endswith("/command") or path.endswith("/resend") or path == "/commands" for path in partner_paths
    )
    admin_paths = {getattr(route, "path", "") for route in admin_router.routes}
    assert "/api/admin/partner/command" in admin_paths
    assert "/api/admin/partner/commands" in admin_paths
    client = TestClient(app)
    blocked = client.post("/api/partner/command")
    assert blocked.status_code in {404, 405}
    assert client.post("/api/admin/partner/command").status_code not in {404, 405}
