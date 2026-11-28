"""Partner web signup, session isolation, TOTP gate, deposit slip metadata."""

from __future__ import annotations

import base64
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import partner_portal as portal
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import SCHEMA_VERSION, open_db, schema_version
from jarvise_web.app import app

NOW = 1_700_000_000_000


@pytest.fixture(autouse=True)
def _reset_portal_caches() -> None:
    portal.reset_value_cache()
    portal.reset_guard_cache()


@pytest.fixture()
def web_key(monkeypatch: Any, tmp_path: Path) -> None:
    key = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("JARVISE_PARTNER_WEB_KEY", key)
    monkeypatch.setenv("JARVISE_PARTNER_COOKIE_SECURE", "false")
    monkeypatch.setenv("JARVISE_PARTNER_WEB_ORIGIN", "https://normfintech.cloud")
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "partner-web.db"))
    monkeypatch.setenv("JARVISE_PARTNER_SLIP_DIR", str(tmp_path / "slips"))
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "36")


@pytest.fixture()
def client(web_key: None, tmp_path: Path) -> TestClient:
    open_db(tmp_path / "partner-web.db").close()
    return TestClient(app)


def test_schema_version_includes_partner_web(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "v.db")
    assert SCHEMA_VERSION == 40
    assert schema_version(conn) == 40
    cols = {
        row[1]
        for row in conn.execute("PRAGMA table_info(partner_request)").fetchall()
    }
    assert "deposit_thb_satang" in cols
    assert "slip_relpath" in cols
    conn.close()


def test_signup_requires_both_checkboxes(client: TestClient) -> None:
    resp = client.post(
        "/api/partner/signup",
        json={
            "name": "Som",
            "email": "som@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": False,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert resp.status_code == 400
    assert resp.json()["reason"] == "accept_required"


def test_signup_creates_zero_balance_and_session(client: TestClient, tmp_path: Path) -> None:
    resp = client.post(
        "/api/partner/signup",
        json={
            "name": "Somchai",
            "email": "somchai@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert auth.SESSION_COOKIE in resp.cookies
    me = client.get("/api/partner/me")
    assert me.status_code == 200
    body = me.json()
    # Fresh partner: empty portfolio, or fail-closed "กำลังตรวจยอด" when futures unread.
    assert "ทุน 0.00 USDT" in body["card_text"] or "ยังไม่มีเงินในพอร์ต" in body["card_text"]
    conn = open_db(tmp_path / "partner-web.db")
    pid = str(resp.json()["partner_id"])
    row = ps.get_partner(conn, pid)
    assert row is not None
    assert int(row["cost_micro"]) == 0
    assert int(row["units_e8"]) == 0
    assert int(row["is_admin"]) == 0
    accepts = conn.execute(
        "SELECT doc_kind, doc_version FROM partner_web_acceptance WHERE partner_id = ?",
        (pid,),
    ).fetchall()
    kinds = {str(a["doc_kind"]): str(a["doc_version"]) for a in accepts}
    assert kinds["terms"] == auth.TERMS_VERSION
    assert kinds["privacy"] == auth.PRIVACY_VERSION
    assert "referrer_partner_id" in {
        r[1] for r in conn.execute("PRAGMA table_info(partner_web_account)").fetchall()
    }
    conn.close()


def test_session_cannot_read_other_partner(client: TestClient, tmp_path: Path) -> None:
    a = client.post(
        "/api/partner/signup",
        json={
            "name": "Alpha",
            "email": "a@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert a.status_code == 200
    client_b = TestClient(app)
    b = client_b.post(
        "/api/partner/signup",
        json={
            "name": "Beta",
            "email": "b@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert b.status_code == 200
    me_a = client.get("/api/partner/me").json()
    me_b = client_b.get("/api/partner/me").json()
    assert a.json()["partner_id"] != b.json()["partner_id"]
    assert "Alpha" in me_a["card_text"]
    assert "Beta" in me_b["card_text"]
    assert "Beta" not in me_a["card_text"]


def test_withdraw_without_totp_refused(client: TestClient, monkeypatch: Any) -> None:
    signup = client.post(
        "/api/partner/signup",
        json={
            "name": "Cash",
            "email": "cash@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert signup.status_code == 200
    # Seed units so rules can proceed far enough to hit TOTP on submit.
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    pid = signup.json()["partner_id"]
    admin = ps.create_partner(conn, name="adminweb", is_admin=True, now_ms=NOW)["partner_id"]
    assert ps.apply_deposit(conn, str(admin), Decimal("900"), Decimal("900"), NOW)["ok"]
    assert ps.apply_deposit(conn, pid, Decimal("100"), Decimal("1000"), NOW + 1)["ok"]
    conn.close()

    resp = client.post("/api/partner/submit", json={"code": "wd"})
    assert resp.status_code == 400
    assert resp.json()["reason"] == "totp_required"


def test_deposit_slip_does_not_book_until_admin(client: TestClient, tmp_path: Path) -> None:
    signup = client.post(
        "/api/partner/signup",
        json={
            "name": "Dep",
            "email": "dep@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    pid = signup.json()["partner_id"]
    # KYC required before first deposit for non-legacy — stage+commit needs key.
    # Skip KYC path by marking joined via a tiny admin workaround: create KYC-exempt
    # by using deposit after mocking deposit_kyc_required.
    import jarvise_assist.partner_store as store

    original = store.deposit_kyc_required
    store.deposit_kyc_required = lambda *_a, **_k: False  # type: ignore[assignment]
    try:
        files = {"slip": ("slip.png", b"\x89PNG\r\n\x1a\n" + b"0" * 64, "image/png")}
        resp = client.post(
            "/api/partner/deposit",
            data={"amount_thb": "3600"},
            files=files,
        )
    finally:
        store.deposit_kyc_required = original  # type: ignore[assignment]
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert Decimal(body["quoted_usdt"]) == Decimal("100.000000")
    conn = open_db(tmp_path / "partner-web.db")
    row = ps.get_partner(conn, pid)
    assert int(row["cost_micro"]) == 0
    req = conn.execute(
        "SELECT deposit_thb_satang, slip_relpath, status FROM partner_request WHERE id = ?",
        (body["request_id"],),
    ).fetchone()
    assert req is not None
    assert int(req["deposit_thb_satang"]) == 360_000
    assert req["slip_relpath"]
    assert str(req["status"]) == "pending"
    assert (tmp_path / "slips" / str(req["slip_relpath"])).is_file()
    conn.close()


def test_duplicate_email_rejected(client: TestClient) -> None:
    payload = {
        "name": "One",
        "email": "dup@example.com",
        "password": "password1234",
        "accept_terms": True,
        "accept_privacy": True,
        "terms_version": auth.TERMS_VERSION,
        "privacy_version": auth.PRIVACY_VERSION,
    }
    assert client.post("/api/partner/signup", json=payload).status_code == 200
    again = client.post(
        "/api/partner/signup",
        json={**payload, "name": "Two"},
    )
    assert again.status_code == 400
    assert again.json()["reason"] == "email_taken"


def test_totp_roundtrip() -> None:
    secret = auth.new_totp_secret()
    code = auth.totp_code(secret, for_ms=NOW)
    assert auth.verify_totp(secret, code, for_ms=NOW)
