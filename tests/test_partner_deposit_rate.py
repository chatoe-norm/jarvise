"""Partner deposit quote uses partner-entered THB/USDT within bounds."""

from __future__ import annotations

import base64
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import open_db
from jarvise_web.app import app


@pytest.fixture()
def web_key(monkeypatch: Any, tmp_path: Path) -> None:
    key = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("JARVISE_PARTNER_WEB_KEY", key)
    monkeypatch.setenv("JARVISE_PARTNER_COOKIE_SECURE", "false")
    monkeypatch.setenv("JARVISE_PARTNER_WEB_ORIGIN", "https://normfintech.cloud")
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "partner-rate.db"))
    monkeypatch.setenv("JARVISE_PARTNER_SLIP_DIR", str(tmp_path / "slips"))
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "36")


@pytest.fixture()
def client(web_key: None, tmp_path: Path) -> TestClient:
    open_db(tmp_path / "partner-rate.db").close()
    return TestClient(app)


def _approve(pid: str) -> None:
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    assert auth.set_approval_status(conn, pid, auth.APPROVAL_APPROVED, now_ms=auth.now_ms())["ok"]
    conn.close()


def _signup_approved(client: TestClient, email: str) -> str:
    signup = client.post(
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
    assert signup.status_code == 200
    pid = str(signup.json()["partner_id"])
    _approve(pid)
    return pid


def _deposit(
    client: TestClient,
    *,
    amount_thb: str,
    thb_per_usdt: str | None = None,
) -> Any:
    original = ps.deposit_kyc_required
    ps.deposit_kyc_required = lambda *_a, **_k: False  # type: ignore[assignment]
    try:
        data: dict[str, str] = {"amount_thb": amount_thb}
        if thb_per_usdt is not None:
            data["thb_per_usdt"] = thb_per_usdt
        files = {"slip": ("slip.png", b"\x89PNG\r\n\x1a\n" + b"0" * 64, "image/png")}
        return client.post("/api/partner/deposit", data=data, files=files)
    finally:
        ps.deposit_kyc_required = original  # type: ignore[assignment]


def test_meta_exposes_thb_per_usdt(client: TestClient) -> None:
    resp = client.get("/api/partner/meta")
    assert resp.status_code == 200
    body = resp.json()
    assert Decimal(body["thb_per_usdt"]) == Decimal("36")


def test_deposit_rate_36_quotes_100_usdt(client: TestClient) -> None:
    _signup_approved(client, "rate36@example.com")
    resp = _deposit(client, amount_thb="3600", thb_per_usdt="36")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert Decimal(body["quoted_usdt"]) == Decimal("100.000000")
    assert Decimal(body["thb_per_usdt"]) == Decimal("36")


def test_deposit_bad_rate_rejected(client: TestClient) -> None:
    _signup_approved(client, "badrate@example.com")
    for bad in ("0", "500", "-1", "abc"):
        resp = _deposit(client, amount_thb="3600", thb_per_usdt=bad)
        assert resp.status_code == 400, bad
        assert resp.json()["reason"] == "bad_rate"
