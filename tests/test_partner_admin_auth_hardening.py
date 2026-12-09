"""Post-merge hardening for /api/admin/partner (#440) and web partner commands (#441)."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.test_admin_partner_api import PATHS, _auth_headers, _seed, _value
from tests.test_admin_partner_api import _patch_read as _patch_admin_read
from tests.test_partner_admin import (
    NOW,
    FakeValueClient,
    _answer_capture,
    _confirm_dep,
    _edit_capture,
    _owner_cb,
    _owner_msg,
    _patch_read,
    _send_capture,
)
from tests.test_partner_web_commands import _capture_telegram, _headers, _partners, _ready

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_fx_th as fx
from jarvise_assist import partner_store as ps
from jarvise_web import admin_partner_api as api
from jarvise_web.app import app

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

GET_ROUTES = tuple(f"/api/admin/partner{p}" for p in PATHS) + ("/api/admin/partner/commands",)
POST_ROUTES = (
    "/api/admin/partner/command",
    "/api/admin/partner/due/pr_0123456789abcdef/resend",
)
REASON = "ปรับตามยอดจริง"


def _call(http: TestClient, route: str, headers: dict[str, str]) -> Any:
    if route in POST_ROUTES:
        return http.post(route, json={"cmd": "init"}, headers=headers)
    return http.get(route, headers=headers)


def _post_headers() -> dict[str, str]:
    return _headers()


# ---- owner gate: 503 when Basic Auth is unset, 404 through the tunnel ----------------


@pytest.mark.parametrize("route", GET_ROUTES + POST_ROUTES)
def test_admin_routes_fail_closed_when_basic_auth_unset(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    sent = _capture_telegram(monkeypatch)
    resp = _call(TestClient(app), route, _post_headers())
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "owner_auth_not_configured"
    assert sent == []


@pytest.mark.parametrize("route", GET_ROUTES + POST_ROUTES)
def test_admin_routes_fail_closed_when_one_credential_is_empty(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "")
    resp = _call(TestClient(app), route, _post_headers())
    assert resp.status_code == 503


@pytest.mark.parametrize("header", ("cf-ray", "cf-connecting-ip"))
@pytest.mark.parametrize("route", GET_ROUTES + POST_ROUTES)
def test_admin_routes_404_through_the_tunnel(
    monkeypatch: pytest.MonkeyPatch, route: str, header: str
) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    sent = _capture_telegram(monkeypatch)
    headers = _post_headers()
    headers[header] = "8f00000000000000-SIN"
    resp = _call(TestClient(app), route, headers)
    assert resp.status_code == 404
    assert sent == []


def test_admin_html_shell_keeps_require_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """The /admin page itself stays on app.require_auth and fails closed with that detail."""
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_DEV_OPEN", raising=False)
    resp = TestClient(app).get("/admin")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


@pytest.mark.parametrize("origin", ("http://[", "null", ""))
def test_malformed_origin_is_a_403_not_a_500(monkeypatch: pytest.MonkeyPatch, origin: str) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    sent = _capture_telegram(monkeypatch)
    headers = _post_headers()
    headers["Origin"] = origin
    resp = TestClient(app, raise_server_exceptions=False).post(
        "/api/admin/partner/command", json={"cmd": "init"}, headers=headers
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "csrf"
    assert sent == []


# ---- public partner host guard (JARVISE_PARTNER_PUBLIC_HOST) ------------------------


def test_public_host_guard_is_a_noop_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVISE_PARTNER_PUBLIC_HOST", raising=False)
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    http = TestClient(app)
    host = {"Host": "partner-api.normfintech.cloud"}
    assert http.get("/api/admin/partner/overview", headers=host).status_code == 401
    assert http.get("/healthz", headers=host).status_code != 404
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", "   ")
    assert http.get("/api/admin/partner/overview", headers=host).status_code == 401


@pytest.mark.parametrize(
    "path",
    ("/api/admin/partner/overview", "/admin", "/healthz", "/api/owner/partner", "/api/partnerx"),
)
@pytest.mark.parametrize(
    "host",
    ("partner-api.normfintech.cloud", "Partner-API.normfintech.cloud:443", "partner-api.normfintech.cloud."),
)
def test_public_host_guard_404s_everything_but_the_partner_api(
    monkeypatch: pytest.MonkeyPatch, path: str, host: str
) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", "partner-api.normfintech.cloud")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    resp = TestClient(app).get(path, headers={"Host": host, **_auth_headers()})
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}


def test_public_host_guard_lets_the_partner_api_and_other_hosts_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", "partner-api.normfintech.cloud")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    http = TestClient(app)
    public = {"Host": "partner-api.normfintech.cloud"}
    # Partner routes are routed normally (whatever they answer, it is not the guard's 404 body).
    meta = http.get("/api/partner/meta", headers=public)
    assert meta.json() != {"detail": "Not Found"}
    # The Tailscale / localhost host is untouched.
    assert (
        http.get("/api/admin/partner/overview", headers={"Host": "jarvise.tailnet.ts.net"}).status_code == 401
    )


# ---- Telegram callback: non-owner tap and forged token -------------------------------


def _gated_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "Nina"
) -> tuple[sqlite3.Connection, Any, str]:
    conn, client = _ready(tmp_path, monkeypatch)
    sent = _capture_telegram(monkeypatch)
    resp = TestClient(app).post(
        "/api/admin/partner/command", json={"cmd": "add", "name": name}, headers=_headers()
    )
    assert resp.status_code == 200, resp.text
    data = sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    return conn, client, data


def _tap(
    conn: sqlite3.Connection, client: Any, data: str, **cb: Any
) -> tuple[dict[str, Any], list[Any], list[Any]]:
    edited, edit = _edit_capture()
    answers, answer = _answer_capture()
    out = pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data, **cb),
        send=_send_capture()[1],
        answer=answer,
        edit=edit,
        futures=client,
        now_ms=NOW + 30_000,
    )
    return out, edited, answers


@pytest.mark.parametrize(
    "cb",
    (
        {"from_id": 777},
        {"chat_id": 777, "from_id": 777},
        {"chat_type": "group"},
    ),
)
def test_non_owner_tap_is_refused_and_row_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cb: dict[str, Any]
) -> None:
    conn, client, data = _gated_add(tmp_path, monkeypatch)
    before = _partners(conn)
    out, _edited, _answers = _tap(conn, client, data, **cb)
    assert out.get("ok") is False
    assert _partners(conn) == before
    assert conn.execute("SELECT status FROM partner_web_commands").fetchone()["status"] == "pending"
    conn.close()


def test_forged_token_and_mismatched_id_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, client, data = _gated_add(tmp_path, monkeypatch)
    _, _, row_id, token = data.split(":")
    before = _partners(conn)
    forged = f"pa:wy:{row_id}:{'0' * 32}"
    wrong_id = f"pa:wy:{int(row_id) + 1}:{token}"
    for bad in (forged, wrong_id):
        out, _edited, answers = _tap(conn, client, bad)
        assert out == {"ok": False, "reason": "bad_token"}
        assert answers[-1][1] == pa._GATE_BAD_MSG
    assert _partners(conn) == before
    assert conn.execute("SELECT status FROM partner_web_commands").fetchone()["status"] == "pending"
    # The real token still works once.
    out, _edited, _answers = _tap(conn, client, data)
    assert out.get("ok") is True
    assert _partners(conn) == before + 1
    conn.close()


def test_tap_refuses_a_stored_command_that_no_longer_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, client, data = _gated_add(tmp_path, monkeypatch)
    conn.execute("UPDATE partner_web_commands SET cmd_text = 'p kyc'")
    conn.commit()
    called: list[str] = []
    monkeypatch.setattr(pa, "dispatch_admin_command", lambda *a, **k: called.append("x") or {"ok": True})
    out, edited, answers = _tap(conn, client, data)
    assert out == {"ok": False, "reason": "bad_cmd"}
    assert called == []
    assert answers[-1][1] == pa._GATE_BAD_MSG
    assert edited[-1]["text"] == pa._GATE_BAD_MSG
    row = conn.execute("SELECT status, reason FROM partner_web_commands").fetchone()
    assert (row["status"], row["reason"]) == ("failed", "bad_cmd")
    conn.close()


def test_gate_card_shows_the_owner_text_not_the_partner_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, client = _ready(tmp_path, monkeypatch)
    bob = str(conn.execute("SELECT id FROM partner WHERE name = 'Bob'").fetchone()["id"])
    v = FakeValueClient(wallet="1600")
    _patch_read(monkeypatch, v)
    sent_d, send_d = _send_capture()
    pa.handle_partner_text(
        conn,
        "p dep Bob 600",
        message=_owner_msg(text="p dep Bob 600"),
        send=send_d,
        futures=v,
        now_ms=NOW + 30,
    )
    if sent_d and sent_d[0].get("reply_markup"):
        rid = sent_d[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[-1]
        _confirm_dep(conn, rid, v, monkeypatch, now_ms=NOW + 31)
    inv = ps.create_invite(conn, bob, now_ms=NOW + 32)
    ps.bind_invite(conn, inv["code"], "501", admin_chat_id="42", now_ms=NOW + 33)
    sent = _capture_telegram(monkeypatch)
    resp = TestClient(app).post(
        "/api/admin/partner/command",
        json={"cmd": "cost", "name": "Bob", "new_cost": "550", "reason": REASON},
        headers=_headers(),
    )
    assert resp.status_code == 200, resp.text
    data = sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    calls: list[dict[str, Any]] = []

    def send(text: str, **kwargs: Any) -> int:
        calls.append({"text": text, **kwargs})
        return len(calls)

    edited, edit = _edit_capture()
    out = pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data, mid=9),
        send=send,
        answer=_answer_capture()[1],
        edit=edit,
        futures=v,
        now_ms=NOW + 40_000,
    )
    assert out.get("ok") is True
    partner_texts = [c["text"] for c in calls if c.get("chat_id") is not None]
    assert partner_texts, calls
    assert edited[-1]["message_id"] == 9
    assert edited[-1]["text"] not in partner_texts
    conn.close()


# ---- ungated path: Telegram down, partner sends, thread pool -------------------------


def test_ungated_command_reports_telegram_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "down.db"
    from tests.test_partner_web_commands import _env

    _env(monkeypatch, path)
    from jarvise_ingest.db import open_db

    conn = open_db(path)
    client = FakeValueClient(wallet="1000")
    _patch_read(monkeypatch, client)
    monkeypatch.setattr("jarvise_web.admin_partner_api.build_futures_client", lambda: client)
    monkeypatch.setattr("jarvise_web.admin_partner_api.send_message", lambda *_a, **_k: None)
    resp = TestClient(app).post("/api/admin/partner/command", json={"cmd": "init"}, headers=_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["reason"] == "telegram_unavailable_staged"
    assert "status" not in body
    row = conn.execute("SELECT status, reason FROM partner_web_commands").fetchone()
    assert (row["status"], row["reason"]) == ("failed", "telegram_unavailable")
    conn.close()


def test_owner_send_keeps_partner_chat_and_protect_content(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def fake(text: str, **kwargs: Any) -> int:
        calls.append({"text": text, **kwargs})
        return 1

    monkeypatch.setattr("jarvise_web.admin_partner_api.send_message", fake)
    api._owner_send("owner line", reply_markup=None)
    api._owner_send("partner line", reply_markup=None, chat_id="501", protect_content=True)
    assert calls[0]["chat_id"] is None and calls[0]["protect_content"] is False
    assert calls[1]["chat_id"] == "501" and calls[1]["protect_content"] is True


def test_command_post_runs_off_the_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _client = _ready(tmp_path, monkeypatch)
    _capture_telegram(monkeypatch)
    seen: list[Any] = []
    real = api.run_in_threadpool

    async def spy(func: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(func)
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(api, "run_in_threadpool", spy)
    resp = TestClient(app).post(
        "/api/admin/partner/command", json={"cmd": "add", "name": "Ola"}, headers=_headers()
    )
    assert resp.status_code == 200
    assert seen == [api._run_command]
    conn.close()


# ---- compose: trailing newline and free-text cap -------------------------------------


@pytest.mark.parametrize(
    "body",
    (
        {"cmd": "add", "name": "Bob\n"},
        {"cmd": "dep", "name": "Bob\n", "amount": "1"},
        {"cmd": "owner", "side": "dep", "amount": "50", "tran_id": "T1\n"},
    ),
)
def test_compose_rejects_a_trailing_newline(body: dict[str, Any]) -> None:
    assert pa.compose_web_command(body)["ok"] is False


@pytest.mark.parametrize(
    "body",
    (
        {"cmd": "cost", "name": "Bob", "new_cost": "10", "reason": "ก" * 201},
        {"cmd": "carry", "name": "Bob", "amount": "1", "rate": "33", "reason": "ก" * 201},
        {"cmd": "fix", "target": "#abc123", "net": "30", "reason": "ก" * 201},
        {
            "cmd": "paid",
            "target": "Bob",
            "sold": "1",
            "rate": "33",
            "trade": "1",
            "net": "30",
            "note": "ก" * 201,
        },
    ),
)
def test_compose_caps_free_text_at_200(body: dict[str, Any]) -> None:
    out = pa.compose_web_command(body)
    assert out == {"ok": False, "message_th": pa._WEB_TEXT_LONG_MSG}
    ok = dict(body)
    key = "note" if "note" in body else "reason"
    ok[key] = "ก" * 200
    assert pa.compose_web_command(ok)["ok"] is True


# ---- second overview golden (bound partner, profit, unrecorded guard) ---------------
# Pinned from the Telegram `p` text on main 6cee727; the web snapshot must format to the same bytes.


GOLDEN_UNRECORDED = "\n".join(
    [
        "พอร์ตร่วม · 15/11 05:14",
        "V 2,000.00 · wallet 2,000.00 · ยังไม่ปิด 0.00",
        "โพซิชันเปิด 0",
        "ค้างจ่าย 0.00",
        "NAV 1.250000 · หน่วยรวม 1,600.0000",
        "⚠️ มีเงินโอนที่ยังไม่บันทึก 2 รายการ — ตัวเลข partner ยังไม่ถูกต้อง",
        "· admin · เข้าร่วม 15/11/2023",
        "  หน่วย 1,000.0000 · ส่วนแบ่ง 62.50% · ทุน 1,000.00",
        "· B · TG ✅ · เข้าร่วม 15/11/2023",
        "  หน่วย 600.0000 · ส่วนแบ่ง 37.50% · ทุน 600.00",
        "ปิดแล้ว 0",
        "รายการค้าง 0",
        "✅ ตรงกัน",
    ]
)
GOLDEN_CLEAR = "\n".join(
    [
        "พอร์ตร่วม · 15/11 05:14",
        "V 2,000.00 · wallet 2,000.00 · ยังไม่ปิด 0.00",
        "โพซิชันเปิด 0",
        "ค้างจ่าย 0.00",
        "NAV 1.250000 · หน่วยรวม 1,600.0000",
        "· admin · เข้าร่วม 15/11/2023",
        "  หน่วย 1,000.0000 · ส่วนแบ่ง 62.50% · ทุน 1,000.00",
        "  กำไรก่อนหัก 1,250.00 / ค่าธรรมเนียม 0.00 / สุทธิ 1,250.00",
        "  🟢 +250.00 (+25.00%)",
        "· B · TG ✅ · เข้าร่วม 15/11/2023",
        "  หน่วย 600.0000 · ส่วนแบ่ง 37.50% · ทุน 600.00",
        "  กำไรก่อนหัก 750.00 / ค่าธรรมเนียม 75.00 / สุทธิ 675.00",
        "  🟢 +75.00 (+12.50%)",
        "ปิดแล้ว 0 · ค่าธรรมเนียมถ้าปิดทั้งหมด 75.00",
        "รายการค้าง 0",
        "✅ ตรงกัน",
    ]
)


def test_overview_second_golden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _client = _seed(tmp_path, monkeypatch)
    add_client = FakeValueClient(wallet="1000")
    _patch_read(monkeypatch, add_client)
    sent, send = _send_capture()
    pa.handle_partner_text(
        conn, "p add B", message=_owner_msg(text="p add B"), send=send, futures=add_client, now_ms=NOW + 1
    )
    monkeypatch.setenv("JARVISE_TEST_NO_KYC_SEED", "1")
    from jarvise_assist.partner_audit import GuardResult

    monkeypatch.setattr(
        pa,
        "_transfer_guard",
        lambda conn, client, *, now_ms, req: (
            GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False, error=None),
            "",
        ),
    )
    dep_client = FakeValueClient(wallet="1600")
    _patch_read(monkeypatch, dep_client)
    sent_d, send_d = _send_capture()
    pa.handle_partner_text(
        conn,
        "p dep B 600",
        message=_owner_msg(text="p dep B 600"),
        send=send_d,
        futures=dep_client,
        now_ms=NOW + 2,
    )
    rid = sent_d[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[-1]
    _confirm_dep(conn, rid, dep_client, monkeypatch, now_ms=NOW + 3)
    assert conn.execute("SELECT units_e8 FROM partner WHERE name='B'").fetchone()["units_e8"] > 0
    b_id = str(conn.execute("SELECT id FROM partner WHERE name='B'").fetchone()["id"])
    inv = ps.create_invite(conn, b_id, now_ms=NOW + 4)
    ps.bind_invite(conn, inv["code"], "501", admin_chat_id="42", now_ms=NOW + 5)
    ov = FakeValueClient(wallet="2000")
    av = _value("2000")
    now = NOW + 60_000
    texts = {}
    for status, count in (("unrecorded", 2), ("clear", 0)):
        monkeypatch.setattr(pa, "_open_unrecorded_overview", lambda *_a, _s=status, _c=count, **_k: (_s, _c))
        text = pa._overview_text(conn, av, now_ms=now, futures=ov)
        snap = pa.overview_snapshot(conn, av, now_ms=now, futures=ov)
        assert pa._format_overview(snap) == text
        bound = {row["name"]: row["bound"] for row in snap["partners"]}
        assert bound["B"] is True
        texts[status] = text
    assert texts["unrecorded"] == GOLDEN_UNRECORDED
    assert texts["clear"] == GOLDEN_CLEAR
    conn.close()


# ---- GET snapshots open the ledger read-only (mode=ro + query_only, never open_db) ----

_READ_ACTIONS = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION}


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("route", GET_ROUTES)
def test_get_snapshots_use_a_write_rejecting_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    conn, client = _seed(tmp_path, monkeypatch)
    _patch_admin_read(monkeypatch, client, _value())
    conn.close()

    def _no_open_db(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("GET must not call open_db")

    monkeypatch.setattr(api, "open_db", _no_open_db)
    real = api._open_read_only
    writes: list[int] = []
    opened: list[sqlite3.Connection] = []

    def spy() -> sqlite3.Connection:
        ro = real()
        assert ro.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("CREATE TABLE probe_write (a INTEGER)")
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("UPDATE partner SET name = name")

        def auth(action: int, arg1: Any, arg2: Any, *_rest: Any) -> int:
            # Allowlist: plain reads, functions, and argument-less PRAGMA reads only.
            if action in _READ_ACTIONS:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA and arg2 is None:
                return sqlite3.SQLITE_OK
            writes.append(action)
            return sqlite3.SQLITE_OK

        ro.set_authorizer(auth)
        opened.append(ro)
        return ro

    monkeypatch.setattr(api, "_open_read_only", spy)
    resp = TestClient(app).get(route, headers=_auth_headers())
    assert resp.status_code == 200, resp.text
    assert opened, "GET did not use the read-only opener"
    assert writes == []


@pytest.mark.parametrize("route", GET_ROUTES)
def test_get_snapshots_refuse_a_missing_db_without_creating_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    missing = tmp_path / "nope" / "jarvise.db"
    monkeypatch.setenv("JARVISE_DB", str(missing))
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    resp = TestClient(app).get(route, headers=_auth_headers())
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "db_missing"
    assert not missing.exists()
    assert not missing.parent.exists()


@pytest.mark.parametrize("delta", (-1, 1))
@pytest.mark.parametrize("route", GET_ROUTES)
def test_get_snapshots_refuse_an_unsupported_schema_without_migrating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, delta: int
) -> None:
    conn, client = _seed(tmp_path, monkeypatch)
    _patch_admin_read(monkeypatch, client, _value())
    from jarvise_ingest.db import SCHEMA_VERSION

    old = SCHEMA_VERSION + delta
    conn.execute(f"PRAGMA user_version = {old}")
    conn.commit()
    conn.close()
    db = tmp_path / "admin.db"
    before = _file_digest(db)
    resp = TestClient(app).get(route, headers=_auth_headers())
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "db_schema_unsupported"
    check = sqlite3.connect(db)
    assert check.execute("PRAGMA user_version").fetchone()[0] == old
    check.close()
    assert _file_digest(db) == before


def test_post_command_keeps_the_write_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """POST routes still open the ledger with open_db (unchanged write path)."""
    conn, _client = _ready(tmp_path, monkeypatch)
    _capture_telegram(monkeypatch)
    calls: list[Any] = []
    real = api.open_db

    def spy(path: Any) -> Any:
        calls.append(path)
        return real(path)

    monkeypatch.setattr(api, "open_db", spy)
    resp = TestClient(app).post(
        "/api/admin/partner/command", json={"cmd": "add", "name": "Pia"}, headers=_headers()
    )
    assert resp.status_code == 200, resp.text
    assert calls
    conn.close()


def test_public_host_guard_handles_ipv6_and_ignores_forwarded_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    http = TestClient(app)
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", "[2001:db8::1]")
    assert http.get("/api/admin/partner/overview", headers={"Host": "[2001:db8::1]:8080"}).status_code == 404
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", "partner-api.normfintech.cloud")
    spoof = {"Host": "jarvise.tailnet.ts.net", "X-Forwarded-Host": "partner-api.normfintech.cloud"}
    assert http.get("/api/admin/partner/overview", headers=spoof).status_code == 401


def test_public_host_guard_keeps_partner_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", "partner-api.normfintech.cloud")
    resp = TestClient(app).options(
        "/api/partner/me",
        headers={
            "Host": "partner-api.normfintech.cloud",
            "Origin": "https://normfintech.cloud",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.status_code != 404


def test_compose_error_inside_the_worker_thread_is_a_400(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _client = _ready(tmp_path, monkeypatch)
    sent = _capture_telegram(monkeypatch)
    resp = TestClient(app).post("/api/admin/partner/command", json={"cmd": "kyc"}, headers=_headers())
    assert resp.status_code == 400
    assert resp.json()["detail"] == pa.HELP_TEXT
    assert sent == []
    conn.close()


def test_staged_command_with_telegram_down_says_a_request_may_remain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _client = _ready(tmp_path, monkeypatch)
    monkeypatch.setattr("jarvise_web.admin_partner_api.send_message", lambda *_a, **_k: None)
    resp = TestClient(app).post(
        "/api/admin/partner/command", json={"cmd": "cv", "name": "Bob"}, headers=_headers()
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["reason"] == "telegram_unavailable_staged", body
    assert "อาจมีรายการค้างอยู่" in body["message_th"]
    row = conn.execute("SELECT status, reason FROM partner_web_commands").fetchone()
    assert (row["status"], row["reason"]) == ("failed", "telegram_unavailable")
    # cv staged its pending request before the card failed; it is still there to inspect.
    pending = conn.execute("SELECT COUNT(*) AS n FROM partner_request WHERE status = 'pending'").fetchone()
    assert int(pending["n"]) == 1
    conn.close()


@pytest.mark.parametrize("route", GET_ROUTES)
def test_get_snapshot_sqlite_error_is_a_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    conn, client = _seed(tmp_path, monkeypatch)
    _patch_admin_read(monkeypatch, client, _value())
    conn.close()

    def boom(*_a: Any, **_k: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    for name in (
        "overview_snapshot",
        "due_snapshot",
        "closed_snapshot",
        "kyc_list_snapshot",
        "verify_snapshot",
    ):
        monkeypatch.setattr(pa, name, boom)
    monkeypatch.setattr(pa, "list_web_commands", boom)
    resp = TestClient(app).get(route, headers=_auth_headers())
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "db_unreadable"


def test_get_snapshot_refuses_a_file_that_is_not_a_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "odd name #1.db"
    bad.write_bytes(b"not a sqlite file at all" * 10)
    monkeypatch.setenv("JARVISE_DB", str(bad))
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    resp = TestClient(app).get("/api/admin/partner/closed", headers=_auth_headers())
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "db_unreadable"


@pytest.mark.parametrize(
    "value",
    (
        "https://partner-api.normfintech.cloud",
        "https://partner-api.normfintech.cloud/",
        "PARTNER-API.normfintech.cloud",
    ),
)
def test_public_host_setting_tolerates_a_pasted_url(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", value)

    def _no_fx_network() -> Any:
        raise RuntimeError("fx fetch disabled")

    monkeypatch.setattr(fx, "_fetch_binance_th_ask", _no_fx_network)
    http = TestClient(app)
    public = {"Host": "partner-api.normfintech.cloud"}
    resp = http.get("/healthz", headers=public)
    assert resp.status_code == 404
    # Partner routes still pass the guard with the pasted value.
    assert http.get("/api/partner/meta", headers=public).json() != {"detail": "Not Found"}
