"""Owner Command Dashboard partner admin API."""

from __future__ import annotations

import base64
import logging
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import partner_admin as admin
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import open_db
from jarvise_web import partner_admin_api, partner_portal_api
from jarvise_web.app import app

OWNER_USER = "owner"
OWNER_PASS = "secret"


@pytest.fixture(autouse=True)
def _clear_signup_hits() -> None:
    partner_portal_api._signup_hits.clear()


@pytest.fixture(autouse=True)
def telegram_sent(monkeypatch: Any) -> list[str]:
    """Never reach Telegram, even when TELEGRAM_BOT_TOKEN is set in the developer's shell."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    sent: list[str] = []  # notices sent by the owner API only
    portal_sent: list[str] = []  # signup/deposit notices from the public partner portal

    def fake_send(text: str, **_kwargs: Any) -> int:
        sent.append(text)
        return 1

    def fake_portal_send(text: str, **_kwargs: Any) -> int:
        portal_sent.append(text)
        return 1

    # Patch the source and every module that imported the name.
    monkeypatch.setattr("jarvise_notify.telegram.send_message", fake_portal_send)
    monkeypatch.setattr(partner_admin_api, "send_message", fake_send)
    monkeypatch.setattr(partner_portal_api, "send_message", fake_portal_send)
    return sent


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


def _approval_url(pid: str) -> str:
    return f"/api/owner/partner/web-accounts/{pid}/approval"


def _db_status(tmp_path: Path, pid: str) -> str:
    conn = open_db(tmp_path / "owner-partner.db")
    try:
        return auth.approval_status(conn, pid)
    finally:
        conn.close()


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
    assert "สถานะ ปฏิเสธแล้ว" in edits[-1]["text"]
    assert "rejected" not in edits[-1]["text"]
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
    # SPA shell uses global require_auth. The dev opt-out opens that gate only.
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    resp = client.get("/partner")
    assert resp.status_code == 200
    assert "Jarvise" in resp.text


# --- review-fix coverage -------------------------------------------------------------------


def test_auth_failures_have_thai_message_and_basic_challenge(client: TestClient) -> None:
    anon = client.get("/api/owner/partner")
    assert anon.status_code == 401
    assert anon.headers["www-authenticate"].startswith("Basic ")
    assert 'charset="UTF-8"' in anon.headers["www-authenticate"]
    assert anon.json()["detail"]["reason"] == "auth_required"
    assert anon.json()["detail"]["message"] == "ต้องเข้าสู่ระบบเจ้าของระบบ"

    bad = client.get("/api/owner/partner", headers=_auth_headers("owner", "wrong"))
    assert bad.status_code == 401
    assert bad.headers["www-authenticate"].startswith("Basic ")
    assert bad.json()["detail"]["reason"] == "invalid_credentials"
    assert bad.json()["detail"]["message"] == "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง"
    assert "wrong" not in bad.text and OWNER_PASS not in bad.text


def test_auth_unset_503_has_thai_message(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    resp = client.get("/api/owner/partner", headers=_auth_headers())
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["reason"] == "owner_auth_not_configured"
    assert "WEB_BASIC_AUTH_USER" in detail["message"]
    assert "www-authenticate" not in resp.headers


@pytest.mark.parametrize(
    "header",
    [
        "Basic !!!not-base64!!!",
        "Basic " + base64.b64encode(b"no-colon-here").decode(),
        "Basic " + base64.b64encode(b"owner:\xff\xfe").decode(),
        "Basic ",
        "Bearer abc",
        "basic",
    ],
)
def test_malformed_basic_header_is_401_not_500(client: TestClient, header: str) -> None:
    resp = client.get("/api/owner/partner", headers={"Authorization": header})
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"].startswith("Basic ")


def test_partner_session_cookie_does_not_open_owner_api(client: TestClient) -> None:
    _signup(client, email="cookie-only@example.com")
    login = client.post(
        "/api/partner/login",
        json={"email": "cookie-only@example.com", "password": "password1234"},
    )
    # Whatever the portal does with the login, a partner cookie must not satisfy owner auth.
    assert login.status_code in {200, 401, 403}
    client.cookies.set("jv_partner_session", "anything")
    assert client.get("/api/owner/partner").status_code == 401


def test_non_ascii_configured_credentials_work_and_never_500(client: TestClient, monkeypatch: Any) -> None:
    user, password = "เจ้าของ", "รหัสลับ🔐ü"
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", user)
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", password)
    ok = client.get("/api/owner/partner", headers=_auth_headers(user, password))
    assert ok.status_code == 200
    for u, p in [(user, "x"), ("x", password), (user, password + "!"), ("owner", "secret")]:
        resp = client.get("/api/owner/partner", headers=_auth_headers(u, p))
        assert resp.status_code == 401
    # Legacy dashboard gate must also reject (not crash) on a non-ASCII configured secret.
    legacy = client.get("/partner", headers=_auth_headers("owner", "secret"))
    assert legacy.status_code == 401


def test_non_ascii_env_with_lone_surrogate_does_not_crash(client: TestClient, monkeypatch: Any) -> None:
    # os.environ can carry undecodable bytes as lone surrogates on POSIX.
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw\udcff")
    resp = client.get("/api/owner/partner", headers=_auth_headers("owner", "pw"))
    assert resp.status_code == 401


@pytest.mark.parametrize("header", ["cf-ray", "cf-connecting-ip"])
def test_requests_through_cloudflare_tunnel_get_404(
    client: TestClient, tmp_path: Path, header: str, telegram_sent: list[str]
) -> None:
    pid = _signup(client, email=f"tunnel-{header}@example.com")
    headers = {**_auth_headers(), header: "1.2.3.4"}
    assert client.get("/api/owner/partner", headers=headers).status_code == 404
    resp = client.post(
        _approval_url(pid),
        headers=headers,
        json={"status": "approved", "expected_status": "pending"},
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}
    assert _db_status(tmp_path, pid) == auth.APPROVAL_PENDING
    assert telegram_sent == []


def test_tunnel_header_is_404_even_when_auth_unset(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    resp = client.get("/api/owner/partner", headers={"cf-ray": "abc"})
    assert resp.status_code == 404  # does not reveal the 503 "not configured" state


def test_overview_is_trimmed_to_fields_the_page_uses(
    client: TestClient, tmp_path: Path, monkeypatch: Any
) -> None:
    pid = _signup(client, email="trim@example.com")
    conn = open_db(tmp_path / "owner-partner.db")
    conn.execute(
        "UPDATE partner_web_account SET line_sub = ?, google_sub = ? WHERE partner_id = ?",
        ("U-line-secret-subject", "google-secret-subject", pid),
    )
    conn.commit()
    holding = ps.create_partner(conn, name="Holder", now_ms=auth.now_ms())
    hold_pid = str(holding["partner_id"])
    conn.execute("UPDATE partner SET units_e8 = ? WHERE id = ?", (100_000_000, hold_pid))
    conn.commit()
    conn.close()

    def fake_kyc(_conn: Any) -> list[dict[str, Any]]:
        return [
            {
                "partner_id": hold_pid,
                "name": "Holder",
                "is_admin": False,
                "status": "active",
                "state": "saved",
                "kyc_id": "kyc_secret_id",
                "bank_code": "KBANK",
                "account_last4": "1234",
                "holder_matches": True,
                "real_name_mask": "ส*** ม***",
                "holder_name_mask": "ส*** ม***",
                "phone_last4": "9876",
                "future_field": "must-not-leak",
            }
        ]

    monkeypatch.setattr(partner_admin_api._pk, "list_kyc_status", fake_kyc)
    resp = client.get("/api/owner/partner", headers=_auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    row = next(r for r in body["web_accounts"] if r["partner_id"] == pid)
    assert set(row) == {
        "partner_id",
        "display_name",
        "email",
        "has_line",
        "has_google",
        "approval_status",
        "created_at_ms",
        "ledger_name",
        "username_change_count",
        "username_set_at_ms",
    }
    assert row["has_line"] is True and row["has_google"] is True
    assert body["kyc"] == [
        {
            "partner_id": hold_pid,
            "name": "Holder",
            "is_admin": False,
            "status": "active",
            "state": "saved",
            "bank_code": "KBANK",
            "account_last4": "1234",
        }
    ]
    for leaked in (
        "U-line-secret-subject",
        "google-secret-subject",
        "kyc_secret_id",
        "9876",
        "must-not-leak",
        "real_name_mask",
        "line_sub",
        "google_sub",
        "totp_enabled",
    ):
        assert leaked not in resp.text


def test_csrf_simple_post_bodies_rejected(
    client: TestClient, tmp_path: Path, telegram_sent: list[str]
) -> None:
    pid = _signup(client, email="csrf@example.com")
    payload = '{"status":"approved","expected_status":"pending"}'
    for content_type in ("text/plain", "application/x-www-form-urlencoded", None):
        headers = dict(_auth_headers())
        if content_type:
            headers["content-type"] = content_type
        resp = client.post(_approval_url(pid), headers=headers, content=payload)
        assert resp.status_code == 422, content_type
        assert _db_status(tmp_path, pid) == auth.APPROVAL_PENDING
    assert telegram_sent == []


@pytest.mark.parametrize(
    "extra",
    [
        {"sec-fetch-site": "cross-site"},
        {"origin": "https://evil.example"},
        {"origin": "http://testserver.evil.example"},
        {"origin": "null"},
    ],
)
def test_csrf_cross_site_post_blocked_even_with_valid_auth(
    client: TestClient, tmp_path: Path, extra: dict[str, str], telegram_sent: list[str]
) -> None:
    pid = _signup(client, email="csrf-x@example.com")
    resp = client.post(
        _approval_url(pid),
        headers={**_auth_headers(), **extra},
        json={"status": "approved", "expected_status": "pending"},
    )
    assert resp.status_code == 403
    assert _db_status(tmp_path, pid) == auth.APPROVAL_PENDING
    assert telegram_sent == []


@pytest.mark.parametrize(
    ("host", "origin"),
    [
        ("testserver", "http://testserver"),
        ("100.64.0.1:8080", "http://100.64.0.1:8080"),
        ("[fd7a::1]:8080", "http://[fd7a::1]:8080"),
        ("jarvise:8080", "http://jarvise:8080"),
        ("jarvise.tail1234.ts.net:8080", "http://JARVISE.tail1234.ts.net:8080"),
        ("localhost:5173", "http://localhost:5173"),
    ],
)
def test_same_origin_post_allowed(client: TestClient, tmp_path: Path, host: str, origin: str) -> None:
    pid = _signup(client, email="same-origin@example.com")
    resp = client.post(
        _approval_url(pid),
        headers={**_auth_headers(), "host": host, "origin": origin, "sec-fetch-site": "same-origin"},
        json={"status": "approved", "expected_status": "pending"},
    )
    assert resp.status_code == 200
    assert _db_status(tmp_path, pid) == auth.APPROVAL_APPROVED


@pytest.mark.parametrize("origin", ["http://[", "", "http:///", "://bad"])
def test_malformed_origin_is_403_not_500(client: TestClient, tmp_path: Path, origin: str) -> None:
    pid = _signup(client, email="bad-origin@example.com")
    resp = client.post(
        _approval_url(pid),
        headers={**_auth_headers(), "origin": origin},
        json={"status": "approved", "expected_status": "pending"},
    )
    assert resp.status_code == 403
    assert _db_status(tmp_path, pid) == auth.APPROVAL_PENDING


def test_assets_gate_non_ascii_credentials_never_raise() -> None:
    from jarvise_web.app import _basic_header_ok

    def header(raw: str) -> str:
        return "Basic " + base64.b64encode(raw.encode()).decode()

    user, password = "เจ้าของ", "รหัสลับ🔐"
    assert _basic_header_ok(header(f"{user}:{password}"), user, password) is True
    assert _basic_header_ok(header(f"{user}:wrong"), user, password) is False
    assert _basic_header_ok(header(f"wrong:{password}"), user, password) is False
    assert _basic_header_ok(header("owner:secret"), user, password) is False
    assert _basic_header_ok("Basic !!!", user, password) is False
    assert _basic_header_ok(None, user, password) is False


def test_unauthenticated_post_never_changes_anything(
    client: TestClient, tmp_path: Path, telegram_sent: list[str]
) -> None:
    pid = _signup(client, email="noauth-post@example.com")
    resp = client.post(_approval_url(pid), json={"status": "approved", "expected_status": "pending"})
    assert resp.status_code == 401
    assert _db_status(tmp_path, pid) == auth.APPROVAL_PENDING
    assert telegram_sent == []


def test_audit_log_records_status_after_compare_and_set(
    client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch: Any
) -> None:
    user, password = "uniq-user-7731", "uniq-pass-9954"
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", user)
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", password)
    pid = _signup(client, email="audit@example.com")
    with caplog.at_level(logging.DEBUG):
        ok = client.post(
            _approval_url(pid),
            headers=_auth_headers(user, password),
            json={"status": "approved", "expected_status": "pending"},
        )
    assert ok.status_code == 200
    lines = [r.getMessage() for r in caplog.records if "owner partner approval" in r.getMessage()]
    assert lines == [
        f"owner partner approval partner_id={pid} old=pending new=approved actor=owner-dashboard"
    ]
    assert user not in caplog.text and password not in caplog.text


def test_audit_log_not_written_and_no_notice_when_race_lost(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: Any,
    tmp_path: Path,
    telegram_sent: list[str],
) -> None:
    pid = _signup(client, email="audit-race@example.com")
    real = auth.set_approval_status

    def racing(conn: Any, partner_id: str, want: str, **kwargs: Any) -> dict[str, Any]:
        # Another writer (e.g. the Telegram button) wins between the page load and our CAS.
        other = open_db(tmp_path / "owner-partner.db")
        assert real(other, partner_id, auth.APPROVAL_REJECTED, now_ms=auth.now_ms())["ok"]
        other.close()
        return real(conn, partner_id, want, **kwargs)

    monkeypatch.setattr(auth, "set_approval_status", racing)
    with caplog.at_level(logging.INFO, logger="jarvise_web.partner_admin_api"):
        resp = client.post(
            _approval_url(pid),
            headers=_auth_headers(),
            json={"status": "approved", "expected_status": "pending"},
        )
    assert resp.status_code == 409
    assert resp.json()["detail"]["approval_status"] == auth.APPROVAL_REJECTED
    assert not [r for r in caplog.records if "owner partner approval" in r.getMessage()]
    assert _db_status(tmp_path, pid) == auth.APPROVAL_REJECTED
    assert telegram_sent == []


def test_noop_same_status_is_400_without_notice(
    client: TestClient, tmp_path: Path, telegram_sent: list[str]
) -> None:
    pid = _signup(client, email="noop@example.com")
    headers = _auth_headers()
    assert (
        client.post(
            _approval_url(pid), headers=headers, json={"status": "approved", "expected_status": "pending"}
        ).status_code
        == 200
    )
    assert len(telegram_sent) == 1
    again = client.post(
        _approval_url(pid), headers=headers, json={"status": "approved", "expected_status": "approved"}
    )
    assert again.status_code == 400
    assert again.json()["detail"] == "no_change"
    assert len(telegram_sent) == 1


def test_telegram_notice_only_on_success(client: TestClient, telegram_sent: list[str]) -> None:
    pid = _signup(client, email="notice@example.com")
    headers = _auth_headers()
    before = len(telegram_sent)
    client.post(_approval_url(pid), headers=headers, json={"status": "maybe", "expected_status": "pending"})
    client.post(
        _approval_url("nope"), headers=headers, json={"status": "approved", "expected_status": "pending"}
    )
    client.post(
        _approval_url(pid), headers=headers, json={"status": "approved", "expected_status": "approved"}
    )
    assert len(telegram_sent) == before
    assert (
        client.post(
            _approval_url(pid), headers=headers, json={"status": "approved", "expected_status": "pending"}
        ).status_code
        == 200
    )
    assert len(telegram_sent) == before + 1
    assert telegram_sent[-1].startswith("เว็บแดชบอร์ด:")
    # Lost race → 409 → no extra notice.
    client.post(
        _approval_url(pid), headers=headers, json={"status": "rejected", "expected_status": "pending"}
    )
    assert len(telegram_sent) == before + 1
