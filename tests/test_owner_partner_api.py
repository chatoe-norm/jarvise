"""Owner Command Dashboard partner admin API."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import partner_admin as admin
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import open_db
from jarvise_web import partner_portal_api
from jarvise_web.app import app

OWNER_USER = "owner"
OWNER_PASS = "secret"


@pytest.fixture(autouse=True)
def _clear_signup_hits() -> None:
    partner_portal_api._signup_hits.clear()


@pytest.fixture()
def web_key(monkeypatch: Any, tmp_path: Path) -> None:
    key = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("JARVISE_PARTNER_WEB_KEY", key)
    monkeypatch.setenv("JARVISE_PARTNER_COOKIE_SECURE", "false")
    monkeypatch.setenv("JARVISE_PARTNER_WEB_ORIGIN", "https://normfintech.cloud")
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "owner-partner.db"))
    monkeypatch.setenv("JARVISE_PARTNER_SLIP_DIR", str(tmp_path / "slips"))
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "36")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", OWNER_USER)
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", OWNER_PASS)


@pytest.fixture()
def client(web_key: None, tmp_path: Path) -> TestClient:
    open_db(tmp_path / "owner-partner.db").close()
    return TestClient(app)


def _auth_headers(user: str = OWNER_USER, password: str = OWNER_PASS) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _signup(client: TestClient, email: str = "owner-dash@example.com") -> str:
    resp = client.post(
        "/api/partner/signup",
        json={
            "email": email,
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert resp.status_code == 200
    return str(resp.json()["partner_id"])


def test_owner_partner_overview_lists_pending(client: TestClient) -> None:
    pid = _signup(client)
    resp = client.get("/api/owner/partner", headers=_auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert any(
        row["partner_id"] == pid and row["approval_status"] == "pending" for row in body["web_accounts"]
    )
    assert "portfolio" in body
    assert "pending_requests" in body
    assert "kyc" in body
    assert "note_th" in body


def test_owner_partner_approve_updates_status(client: TestClient, tmp_path: Path) -> None:
    pid = _signup(client, email="approve-me@example.com")
    headers = _auth_headers()
    bad = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        headers=headers,
        json={"status": "maybe", "expected_status": "pending"},
    )
    assert bad.status_code == 400

    ok = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        headers=headers,
        json={"status": "approved", "expected_status": "pending"},
    )
    assert ok.status_code == 200
    assert ok.json()["approval_status"] == auth.APPROVAL_APPROVED

    conn = open_db(tmp_path / "owner-partner.db")
    assert auth.approval_status(conn, pid) == auth.APPROVAL_APPROVED
    conn.close()

    overview = client.get("/api/owner/partner", headers=headers).json()
    row = next(r for r in overview["web_accounts"] if r["partner_id"] == pid)
    assert row["approval_status"] == "approved"

    rejected = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        headers=headers,
        json={"status": "rejected", "expected_status": "approved"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["approval_status"] == auth.APPROVAL_REJECTED


def test_owner_auth_unset_returns_503(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    resp = client.get("/api/owner/partner")
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "owner_auth_not_configured"


def test_owner_auth_either_empty_returns_503(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "")
    resp = client.get("/api/owner/partner", headers=_auth_headers())
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "owner_auth_not_configured"


def test_owner_partner_bad_credentials_401(client: TestClient) -> None:
    anon = client.get("/api/owner/partner")
    assert anon.status_code == 401

    bad = client.get("/api/owner/partner", headers=_auth_headers("owner", "wrong"))
    assert bad.status_code == 401

    ok = client.get("/api/owner/partner", headers=_auth_headers())
    assert ok.status_code == 200
    assert ok.json()["ok"] is True


def test_owner_partner_unknown_id_404(client: TestClient) -> None:
    resp = client.post(
        "/api/owner/partner/web-accounts/no-such-partner/approval",
        headers=_auth_headers(),
        json={"status": "approved", "expected_status": "pending"},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "not_found"


def test_owner_partner_expected_status_mismatch_409(client: TestClient) -> None:
    pid = _signup(client, email="conflict@example.com")
    headers = _auth_headers()
    first = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        headers=headers,
        json={"status": "rejected", "expected_status": "pending"},
    )
    assert first.status_code == 200

    conflict = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        headers=headers,
        json={"status": "approved", "expected_status": "pending"},
    )
    assert conflict.status_code == 409
    detail = conflict.json()["detail"]
    assert detail["reason"] == "status_changed"
    assert detail["approval_status"] == auth.APPROVAL_REJECTED


def test_owner_partner_rejected_to_approved(client: TestClient, tmp_path: Path) -> None:
    pid = _signup(client, email="reapprove@example.com")
    headers = _auth_headers()
    reject = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        headers=headers,
        json={"status": "rejected", "expected_status": "pending"},
    )
    assert reject.status_code == 200

    approve = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        headers=headers,
        json={"status": "approved", "expected_status": "rejected"},
    )
    assert approve.status_code == 200
    assert approve.json()["approval_status"] == auth.APPROVAL_APPROVED

    conn = open_db(tmp_path / "owner-partner.db")
    assert auth.approval_status(conn, pid) == auth.APPROVAL_APPROVED
    conn.close()


def test_telegram_callback_after_dashboard_reject_does_not_approve(
    client: TestClient,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "9001")
    pid = _signup(client, email="tg-race@example.com")
    headers = _auth_headers()
    rejected = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        headers=headers,
        json={"status": "rejected", "expected_status": "pending"},
    )
    assert rejected.status_code == 200

    conn = open_db(tmp_path / "owner-partner.db")
    answers: list[str | None] = []
    edits: list[Any] = []

    def answer(_cid: str, text: str | None = None) -> None:
        answers.append(text)

    def edit(_mid: int, text: str, reply_markup: Any = None) -> None:
        edits.append({"text": text, "reply_markup": reply_markup})

    cb = {
        "id": "cq-wa-late",
        "data": f"pa:wa:{pid}",
        "from": {"id": 9001},
        "message": {
            "message_id": 22,
            "chat": {"id": 9001, "type": "private"},
            "text": "signup",
        },
    }
    out = admin.handle_partner_callback(
        conn,
        f"pa:wa:{pid}",
        callback=cb,
        answer=answer,
        edit=edit,
        send=lambda *_a, **_k: None,
        now_ms=auth.now_ms(),
    )
    assert out.get("ok") is False
    assert out.get("reason") == "status_changed"
    assert auth.approval_status(conn, pid) == auth.APPROVAL_REJECTED
    assert answers and answers[-1] == "รายการนี้ตัดสินแล้ว"
    assert edits and edits[-1]["reply_markup"] == {"inline_keyboard": []}
    conn.close()


def test_zero_unit_and_rejected_signups_not_in_holding_counts(
    client: TestClient,
    tmp_path: Path,
) -> None:
    zero_pid = _signup(client, email="zero@example.com")
    rejected_pid = _signup(client, email="rej@example.com")
    headers = _auth_headers()
    assert (
        client.post(
            f"/api/owner/partner/web-accounts/{rejected_pid}/approval",
            headers=headers,
            json={"status": "rejected", "expected_status": "pending"},
        ).status_code
        == 200
    )

    conn = open_db(tmp_path / "owner-partner.db")
    holding = ps.create_partner(conn, name="Holder", now_ms=auth.now_ms())
    hold_pid = str(holding["partner_id"])
    conn.execute(
        "UPDATE partner SET units_e8 = ? WHERE id = ?",
        (100_000_000, hold_pid),
    )
    conn.commit()
    conn.close()

    body = client.get("/api/owner/partner", headers=headers).json()
    assert body["portfolio"]["active_count"] == 1
    assert [p["partner_id"] for p in body["portfolio"]["active"]] == [hold_pid]
    kyc_ids = {row["partner_id"] for row in body["kyc"]}
    assert hold_pid in kyc_ids
    assert zero_pid not in kyc_ids
    assert rejected_pid not in kyc_ids
    assert zero_pid not in {p["partner_id"] for p in body["portfolio"]["active"]}


def test_get_partner_spa_shell(client: TestClient, monkeypatch: Any, tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>Jarvise</title>", encoding="utf-8")
    (dist / "assets").mkdir()
    monkeypatch.setenv("JARVISE_WEB_DIST", str(dist))
    # SPA shell uses global require_auth (open when unset is fine for this path).
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    resp = client.get("/partner")
    assert resp.status_code == 200
    assert "Jarvise" in resp.text
