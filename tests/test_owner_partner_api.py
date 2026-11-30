"""Owner Command Dashboard partner admin API."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import open_db
from jarvise_web.app import app


@pytest.fixture()
def web_key(monkeypatch: Any, tmp_path: Path) -> None:
    key = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("JARVISE_PARTNER_WEB_KEY", key)
    monkeypatch.setenv("JARVISE_PARTNER_COOKIE_SECURE", "false")
    monkeypatch.setenv("JARVISE_PARTNER_WEB_ORIGIN", "https://normfintech.cloud")
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "owner-partner.db"))
    monkeypatch.setenv("JARVISE_PARTNER_SLIP_DIR", str(tmp_path / "slips"))
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "36")
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)


@pytest.fixture()
def client(web_key: None, tmp_path: Path) -> TestClient:
    open_db(tmp_path / "owner-partner.db").close()
    return TestClient(app)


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
    resp = client.get("/api/owner/partner")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert any(
        row["partner_id"] == pid and row["approval_status"] == "pending"
        for row in body["web_accounts"]
    )
    assert "portfolio" in body
    assert "pending_requests" in body
    assert "kyc" in body
    assert "note_th" in body


def test_owner_partner_approve_updates_status(client: TestClient, tmp_path: Path) -> None:
    pid = _signup(client, email="approve-me@example.com")
    bad = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        json={"status": "maybe"},
    )
    assert bad.status_code == 400

    ok = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        json={"status": "approved"},
    )
    assert ok.status_code == 200
    assert ok.json()["approval_status"] == auth.APPROVAL_APPROVED

    conn = open_db(tmp_path / "owner-partner.db")
    assert auth.approval_status(conn, pid) == auth.APPROVAL_APPROVED
    conn.close()

    overview = client.get("/api/owner/partner").json()
    row = next(r for r in overview["web_accounts"] if r["partner_id"] == pid)
    assert row["approval_status"] == "approved"

    rejected = client.post(
        f"/api/owner/partner/web-accounts/{pid}/approval",
        json={"status": "rejected"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["approval_status"] == auth.APPROVAL_REJECTED


def test_owner_partner_requires_basic_auth(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "secret")

    anon = client.get("/api/owner/partner")
    assert anon.status_code == 401

    token = base64.b64encode(b"owner:secret").decode()
    authed = client.get(
        "/api/owner/partner",
        headers={"Authorization": f"Basic {token}"},
    )
    assert authed.status_code == 200
    assert authed.json()["ok"] is True
