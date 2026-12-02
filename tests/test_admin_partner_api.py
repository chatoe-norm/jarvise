"""Read-only /api/admin/partner. Telegram overview bytes stay the source of truth."""

from __future__ import annotations

import base64
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.test_partner_admin import NOW, FakeValueClient, _do_init

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_kyc as pk
from jarvise_assist import partner_portal as portal
from jarvise_assist import partner_store as ps
from jarvise_assist.partner_value import AccountValue, AccountValueError
from jarvise_ingest.db import open_db
from jarvise_web.app import app

D = Decimal
GOLDEN = "\n".join(
    [
        "พอร์ตร่วม · 15/11 05:14",
        "V 1,000.00 · wallet 1,000.00 · ยังไม่ปิด 0.00",
        "โพซิชันเปิด 0",
        "ค้างจ่าย 0.00",
        "NAV 1.000000 · หน่วยรวม 1,000.0000",
        "· admin · เข้าร่วม 15/11/2023",
        "  หน่วย 1,000.0000 · ส่วนแบ่ง 100.00% · ทุน 1,000.00",
        "  มูลค่า 1,000.00",
        "  ⚪ 0.00 (0.00%)",
        "ปิดแล้ว 0 · ค่าธรรมเนียมถ้าปิดทั้งหมด 0.00",
        "รายการค้าง 0",
        "✅ ตรงกัน",
    ]
)
PATHS = ("/overview", "/due", "/closed", "/kyc", "/verify")
FORM = (
    "ข้อมูลรับเงิน\nชื่อจริง: สมชาย ใจดี\nเบอร์: 081-234-5678\nธนาคาร: กสิกร\nเลขบัญชี: 123-4-56789-0\nชื่อบัญชี: สมชาย ใจดี\n"
)


def _auth_headers() -> dict[str, str]:
    token = base64.b64encode(b"owner:pw").decode()
    return {"Authorization": f"Basic {token}"}


def _value(wallet: str = "1000") -> AccountValue:
    return AccountValue(
        wallet=D(wallet),
        unrealized=D("0"),
        value=D(wallet),
        open_positions=0,
        read_at_ms=NOW + 60_000,
    )


def _seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[sqlite3.Connection, FakeValueClient]:
    path = tmp_path / "admin.db"
    monkeypatch.setenv("JARVISE_DB", str(path))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    conn = open_db(path)
    client = _do_init(conn, monkeypatch, wallet="1000")
    return conn, client


def _patch_read(
    monkeypatch: pytest.MonkeyPatch, client: FakeValueClient, av: AccountValue | AccountValueError
) -> None:
    monkeypatch.setattr("jarvise_web.admin_partner_api.build_futures_client", lambda: client)
    monkeypatch.setattr(portal, "_read_v_cached", lambda *_a, **_k: av)


@pytest.mark.parametrize("path", PATHS)
def test_admin_partner_requires_auth(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    resp = TestClient(app).get(f"/api/admin/partner{path}")
    assert resp.status_code == 401


@pytest.mark.parametrize("path", PATHS)
def test_admin_partner_post_is_not_allowed(path: str) -> None:
    resp = TestClient(app).post(f"/api/admin/partner{path}")
    assert resp.status_code == 405


def test_overview_text_bytes_match_the_seeded_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, client = _seed(tmp_path, monkeypatch)
    now = NOW + 60_000
    av = _value()
    text = pa._overview_text(conn, av, now_ms=now, futures=client)
    snap = pa.overview_snapshot(conn, av, now_ms=now, futures=client)
    assert text == GOLDEN
    assert pa._format_overview(snap) == GOLDEN
    assert pa.fmt_usdt(snap["value"]) in text
    assert pa.fmt_nav(snap["nav"]) in text
    assert pa.fmt_units(snap["units"]) in text
    assert pa.fmt_usdt(snap["due"]) in text
    assert snap["partners"][0]["bound"] is False
    conn.close()


def test_overview_json_matches_telegram_numbers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, client = _seed(tmp_path, monkeypatch)
    av = _value()
    _patch_read(monkeypatch, client, av)
    resp = TestClient(app).get("/api/admin/partner/overview", headers=_auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert pa.fmt_usdt(D(body["value"])) in GOLDEN
    assert pa.fmt_nav(D(body["nav"])) in GOLDEN
    assert pa.fmt_units(D(body["units"])) in GOLDEN
    assert pa.fmt_usdt(D(body["due"])) in GOLDEN
    partner = body["partners"][0]
    assert partner["name"] == "admin"
    assert partner["bound"] is False
    assert pa.fmt_usdt(D(partner["value"])) in GOLDEN
    assert "telegram_user_id" not in resp.text
    assert "view_ok" not in resp.text
    conn.close()


def test_failed_account_read_does_not_invent_usdt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, client = _seed(tmp_path, monkeypatch)
    _patch_read(monkeypatch, client, AccountValueError(reason="no_usdt_row"))
    resp = TestClient(app).get("/api/admin/partner/overview", headers=_auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["account_ok"] is False
    assert body["error_code"] == "no_usdt_row"
    assert body["value"] is None
    assert body["nav"] is None
    assert body["show_valuation"] is False
    assert body["partners"][0]["value"] is None
    assert body["partners"][0]["profit"] is None
    assert body["partners"][0]["fee_if_closed"] is None
    assert body["error_text"] == pa.thai_reason("no_usdt_row")
    conn.close()


def test_due_closed_and_verify_are_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _client = _seed(tmp_path, monkeypatch)
    client = TestClient(app)
    headers = _auth_headers()
    due = client.get("/api/admin/partner/due", headers=headers)
    closed = client.get("/api/admin/partner/closed", headers=headers)
    verify = client.get("/api/admin/partner/verify", headers=headers)
    assert due.status_code == 200
    assert due.json()["rows"] == []
    assert closed.status_code == 200
    assert closed.json()["rows"] == []
    assert verify.status_code == 200
    assert verify.json() == {"ok": True, "codes": []}
    assert "payout_account" not in due.text
    conn.close()


def test_kyc_list_is_masked_and_does_not_purge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "kyc.db"
    monkeypatch.setenv("JARVISE_DB", str(path))
    monkeypatch.setenv("JARVISE_TEST_NO_KYC_SEED", "1")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    conn = open_db(path)
    created = ps.create_partner(conn, name="Bob", is_admin=False, now_ms=NOW)
    assert created["ok"] is True
    saved = pk.admin_set_kyc(conn, str(created["partner_id"]), FORM, "ตั้งครั้งแรก", NOW)
    assert saved["ok"] is True
    carol = ps.create_partner(conn, name="Carol", is_admin=False, now_ms=NOW)
    assert carol["ok"] is True
    staged = pk.stage_draft(conn, str(carol["partner_id"]), FORM, NOW)
    assert staged["ok"] is True
    before = int(conn.execute("SELECT COUNT(*) AS n FROM partner_kyc_draft").fetchone()["n"])
    resp = TestClient(app).get("/api/admin/partner/kyc", headers=_auth_headers())
    after = int(conn.execute("SELECT COUNT(*) AS n FROM partner_kyc_draft").fetchone()["n"])
    assert resp.status_code == 200
    text = resp.text
    assert before == after == 1
    assert "1234567890" not in text
    assert "123-4-56789-0" not in text
    assert "0812345678" not in text
    assert "081-234-5678" not in text
    assert "ใจดี" not in text
    assert "phone_last4" not in text
    assert "kyc_id" not in text
    row = resp.json()["rows"][0]
    assert row["state"] == "saved"
    assert row["account_last4"] is not None
    assert len(row["account_last4"]) == 4
    assert row["bank_code"]
    assert "บันทึกแล้ว" in row["label"]
    conn.close()


def test_mismatch_codes_drop_ids_and_amounts() -> None:
    assert pa._mismatch_code({"folded_units": D("1"), "event_id": "ev_1"}) == "units_fold"
    assert pa._mismatch_code({"expected_status": "closed", "partner_id": "p"}) == "status"
    assert pa._mismatch_code({"payout_micro": 10, "cash_micro": 9, "request_id": "pr"}) == "payout_amount"
    assert (
        pa._mismatch_code({"payout_state": "due", "expected": "none", "request_id": "pr"}) == "payout_state"
    )
    assert pa._mismatch_code({"matching_events": 0, "request_id": "pr"}) == "request_event"
    assert pa._mismatch_code({"invariant": "I2", "event_id": "ev", "actual": 3}) == "I2"
    assert pa._mismatch_code({"invariant": "I6", "partner_id": "p"}) == "I6"


def test_admin_spa_route_is_registered() -> None:
    resp = TestClient(app).get("/admin")
    assert resp.status_code != 404
