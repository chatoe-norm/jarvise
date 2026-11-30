"""Partner deposit quote uses the server FX rate only."""

from __future__ import annotations

import base64
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import open_db, transaction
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


def _deposit(client: TestClient, *, amount_thb: str, extra: dict[str, str] | None = None) -> Any:
    original = ps.deposit_kyc_required
    ps.deposit_kyc_required = lambda *_a, **_k: False  # type: ignore[assignment]
    try:
        data: dict[str, str] = {"amount_thb": amount_thb}
        if extra:
            data.update(extra)
        files = {"slip": ("slip.png", b"\x89PNG\r\n\x1a\n" + b"0" * 64, "image/png")}
        return client.post("/api/partner/deposit", data=data, files=files)
    finally:
        ps.deposit_kyc_required = original  # type: ignore[assignment]


def test_meta_exposes_thb_per_usdt(client: TestClient) -> None:
    resp = client.get("/api/partner/meta")
    assert resp.status_code == 200
    body = resp.json()
    assert Decimal(body["thb_per_usdt"]) == Decimal("36")


def test_meta_nan_env_rate_falls_back_to_36(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "NaN")
    resp = client.get("/api/partner/meta")
    assert resp.status_code == 200
    assert Decimal(resp.json()["thb_per_usdt"]) == Decimal("36")


def test_client_sent_rate_ignored_uses_server_36(client: TestClient) -> None:
    _signup_approved(client, "ignore-rate@example.com")
    resp = _deposit(client, amount_thb="3600", extra={"thb_per_usdt": "20"})
    assert resp.status_code == 200
    body = resp.json()
    assert Decimal(body["quoted_usdt"]) == Decimal("100.000000")
    assert Decimal(body["thb_per_usdt"]) == Decimal("36")


def test_amount_thb_nan_and_infinity_bad_amount(client: TestClient) -> None:
    _signup_approved(client, "bad-amt@example.com")
    for bad in ("NaN", "Infinity", "-Infinity", "sNaN"):
        resp = _deposit(client, amount_thb=bad)
        assert resp.status_code == 400, bad
        assert resp.json()["reason"] == "bad_amount"


def test_send_pending_deposit_includes_thb(tmp_path: Path, web_key: None) -> None:
    conn = open_db(tmp_path / "partner-rate.db")
    created = ps.create_partner(conn, name="deppend", is_admin=False, now_ms=1_700_000_000_000)
    pid = str(created["partner_id"])
    original = ps.deposit_kyc_required
    ps.deposit_kyc_required = lambda *_a, **_k: False  # type: ignore[assignment]
    try:
        req = ps.create_request(
            conn,
            pid,
            "deposit",
            1_700_000_000_100,
            amount=Decimal("100"),
            source="portal",
        )
    finally:
        ps.deposit_kyc_required = original  # type: ignore[assignment]
    assert req["ok"] is True
    rid = str(req["request_id"])
    with transaction(conn):
        conn.execute(
            "UPDATE partner_request SET deposit_thb_satang = ? WHERE id = ?",
            (360_000, rid),
        )
    row = conn.execute("SELECT * FROM partner_request WHERE id = ?", (rid,)).fetchone()
    assert row is not None
    messages: list[str] = []

    def send(text: str, reply_markup: Any = None) -> None:
        messages.append(text)

    pa._send_pending(conn, row, send=send)  # noqa: SLF001
    assert messages
    assert "100.00 USDT" in messages[0] or "100 USDT" in messages[0]
    assert "3600.00 บาท" in messages[0] or "3600 บาท" in messages[0]
    assert "ค้างยืนยัน" in messages[0]
    conn.close()
