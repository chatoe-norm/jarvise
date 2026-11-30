"""Partner web signup, session isolation, TOTP gate, deposit slip metadata."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
from decimal import Decimal
from pathlib import Path
from typing import Any

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from jarvise_assist import partner_portal as portal
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import SCHEMA_VERSION, open_db, schema_version, transaction
from jarvise_web.app import app

NOW = 1_700_000_000_000


@pytest.fixture(autouse=True)
def _reset_portal_caches() -> None:
    from jarvise_web import partner_portal_api

    portal.reset_value_cache()
    portal.reset_guard_cache()
    partner_portal_api._signup_hits.clear()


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


def test_display_name_from_line_sub() -> None:
    assert auth.display_name_from_line_sub("Udeadbeefcafe12") == "line-efcafe12"
    assert auth.display_name_from_line_sub("!!!") == "line-partner"


def test_line_signup_creates_pending_account(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.setattr(
        auth,
        "verify_line_id_token",
        lambda token: (
            {"sub": "Ulineuser12345678", "email": "", "name": "Ignored"} if token == "good" else None
        ),
    )
    missing = client.post(
        "/api/partner/login",
        json={"line_id_token": "good"},
    )
    assert missing.status_code == 404
    assert missing.json()["reason"] == "not_registered"
    resp = client.post(
        "/api/partner/signup",
        json={
            "line_id_token": "good",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["approval_status"] == auth.APPROVAL_PENDING
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    row = conn.execute(
        "SELECT line_sub, display_name FROM partner_web_account WHERE partner_id = ?",
        (body["partner_id"],),
    ).fetchone()
    assert str(row["line_sub"]) == "Ulineuser12345678"
    assert str(row["display_name"]) == "line-12345678"
    conn.close()
    again = client.post("/api/partner/login", json={"line_id_token": "good"})
    assert again.status_code == 200


def test_line_channel_refuses_email_login(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_LINE_CHANNEL_ID", "1234567890")
    resp = client.post(
        "/api/partner/login",
        json={"email": "som@example.com", "password": "password1234"},
    )
    assert resp.status_code == 400
    assert resp.json()["reason"] == "line_required"


def test_schema_version_includes_partner_web(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "v.db")
    assert SCHEMA_VERSION == 43
    assert schema_version(conn) == SCHEMA_VERSION
    cols = {row[1] for row in conn.execute("PRAGMA table_info(partner_request)").fetchall()}
    assert "deposit_thb_satang" in cols
    assert "slip_relpath" in cols
    web_cols = {row[1] for row in conn.execute("PRAGMA table_info(partner_web_account)").fetchall()}
    assert "approval_status" in web_cols
    assert "line_sub" in web_cols
    conn.close()


def _approve(pid: str) -> None:
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    out = auth.set_approval_status(conn, pid, auth.APPROVAL_APPROVED, now_ms=NOW)
    assert out["ok"] is True
    conn.close()


def test_display_name_from_email() -> None:
    assert auth.display_name_from_email("Somchai.Dev@Example.com") == "somchai.dev"
    assert auth.display_name_from_email("!!!@x.com") == "partner"
    assert len(auth.display_name_from_email("a" * 80 + "@x.com")) == 64


def test_signup_requires_both_checkboxes(client: TestClient) -> None:
    resp = client.post(
        "/api/partner/signup",
        json={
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
            "email": "somchai@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["approval_status"] == auth.APPROVAL_PENDING
    assert auth.SESSION_COOKIE in resp.cookies
    me = client.get("/api/partner/me")
    assert me.status_code == 200
    me_body = me.json()
    assert me_body["approval_status"] == auth.APPROVAL_PENDING
    assert me_body["buttons"] == []
    assert "รอแอดมินอนุมัติ" in me_body["card_text"]
    conn = open_db(tmp_path / "partner-web.db")
    pid = str(body["partner_id"])
    row = ps.get_partner(conn, pid)
    assert row is not None
    assert int(row["cost_micro"]) == 0
    assert int(row["units_e8"]) == 0
    assert int(row["is_admin"]) == 0
    web = conn.execute(
        "SELECT approval_status, display_name FROM partner_web_account WHERE partner_id = ?",
        (pid,),
    ).fetchone()
    assert str(web["approval_status"]) == auth.APPROVAL_PENDING
    assert str(web["display_name"]) == "somchai"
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


def test_pending_blocks_deposit_until_approved(client: TestClient, tmp_path: Path) -> None:
    signup = client.post(
        "/api/partner/signup",
        json={
            "email": "wait@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    assert signup.status_code == 200
    pid = str(signup.json()["partner_id"])
    import jarvise_assist.partner_store as store

    original = store.deposit_kyc_required
    store.deposit_kyc_required = lambda *_a, **_k: False  # type: ignore[assignment]
    try:
        files = {"slip": ("slip.png", b"\x89PNG\r\n\x1a\n" + b"0" * 64, "image/png")}
        blocked = client.post(
            "/api/partner/deposit",
            data={"amount_thb": "3600"},
            files=files,
        )
        assert blocked.status_code == 403
        assert blocked.json()["reason"] == "pending_approval"
        _approve(pid)
        allowed = client.post(
            "/api/partner/deposit",
            data={"amount_thb": "3600"},
            files=files,
        )
    finally:
        store.deposit_kyc_required = original  # type: ignore[assignment]
    assert allowed.status_code == 200
    assert allowed.json()["ok"] is True
    conn = open_db(tmp_path / "partner-web.db")
    web = conn.execute(
        "SELECT approval_status FROM partner_web_account WHERE partner_id = ?",
        (pid,),
    ).fetchone()
    assert str(web["approval_status"]) == auth.APPROVAL_APPROVED
    conn.close()


def test_existing_web_rows_backfill_approved(tmp_path: Path) -> None:
    """Column DEFAULT approved keeps pre-migration accounts usable."""
    db = tmp_path / "backfill.db"
    conn = open_db(db)
    created = ps.create_partner(conn, name="Legacy", now_ms=NOW)
    pid = str(created["partner_id"])
    conn.execute(
        """
        INSERT INTO partner_web_account (
            partner_id, email, password_hash, google_sub, display_name,
            created_at_ms, updated_at_ms, referrer_partner_id, totp_enabled
        ) VALUES (?, ?, ?, NULL, ?, ?, ?, NULL, 0)
        """,
        (pid, "legacy@example.com", "x", "Legacy", NOW, NOW),
    )
    conn.commit()
    # Re-open applies migration 41 DEFAULT without rewriting explicit pending.
    conn.close()
    conn = open_db(db)
    row = conn.execute(
        "SELECT approval_status FROM partner_web_account WHERE partner_id = ?",
        (pid,),
    ).fetchone()
    assert str(row["approval_status"]) == auth.APPROVAL_APPROVED
    assert auth.is_web_approved(conn, pid)
    conn.close()


def test_session_cannot_read_other_partner(client: TestClient, tmp_path: Path) -> None:
    a = client.post(
        "/api/partner/signup",
        json={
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
    assert me_a["card_text"].startswith("a\n")
    assert me_b["card_text"].startswith("b\n")
    assert "\nb\n" not in f"\n{me_a['card_text']}\n"


def test_withdraw_without_totp_refused(client: TestClient, monkeypatch: Any) -> None:
    signup = client.post(
        "/api/partner/signup",
        json={
            "email": "cash@example.com",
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
    # Seed units so rules can proceed far enough to hit TOTP on submit.
    conn = open_db(Path(os.environ["JARVISE_DB"]))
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
            "email": "dep@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    pid = signup.json()["partner_id"]
    _approve(pid)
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
        json=payload,
    )
    assert again.status_code == 400
    assert again.json()["reason"] == "email_taken"


def test_totp_roundtrip() -> None:
    secret = auth.new_totp_secret()
    code = auth.totp_code(secret, for_ms=NOW)
    assert auth.verify_totp(secret, code, for_ms=NOW)


def _signup_auth(client: TestClient, email: str = "secure@example.com") -> str:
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


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class _Authenticator:
    """Software WebAuthn authenticator; no verifier mocks or network calls."""

    def __init__(self, partner_id: str) -> None:
        self.partner_id = partner_id
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = os.urandom(32)

    def response(
        self, options: dict[str, Any], *, register: bool = False, mutation: str = "", counter: int = 1
    ) -> dict[str, Any]:
        challenge = options["publicKey"]["challenge"]
        cd = {
            "type": "webauthn.create" if register else "webauthn.get",
            "challenge": challenge,
            "origin": "https://normfintech.cloud",
            "crossOrigin": False,
        }
        if mutation == "challenge":
            cd["challenge"] = _b64(os.urandom(32))
        if mutation == "origin":
            cd["origin"] = "https://untrusted.example"
        if mutation == "type":
            cd["type"] = "webauthn.get" if register else "webauthn.create"
        if mutation == "cross_origin":
            cd["crossOrigin"] = True
        client_data = json.dumps(cd).encode()
        rp = "wrong.example" if mutation == "rp" else "normfintech.cloud"
        flags = 0x05
        if mutation == "uv":
            flags &= ~0x04
        if mutation == "up":
            flags &= ~0x01
        if register:
            flags |= 0x40
        auth_data = hashlib.sha256(rp.encode()).digest() + bytes([flags]) + struct.pack(">I", counter)
        if register:
            pub = self.key.public_key().public_numbers()
            cose = cbor2.dumps(
                {1: 2, 3: -7, -1: 1, -2: pub.x.to_bytes(32, "big"), -3: pub.y.to_bytes(32, "big")}
            )
            auth_data += bytes(16) + struct.pack(">H", len(self.credential_id)) + self.credential_id + cose
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        if mutation == "signature":
            signature = signature[:-1] + bytes([signature[-1] ^ 1])
        response: dict[str, Any] = {"clientDataJSON": _b64(client_data)}
        if register:
            response["attestationObject"] = _b64(
                cbor2.dumps(
                    {
                        "fmt": "packed",
                        "authData": auth_data,
                        "attStmt": {"alg": -7, "sig": signature},
                    }
                )
            )
        else:
            response.update(
                authenticatorData=_b64(auth_data),
                signature=_b64(signature),
                userHandle=_b64(self.partner_id.encode()),
            )
            if mutation == "user_handle":
                response["userHandle"] = _b64(b"another-partner")
            if mutation == "missing_handle":
                response.pop("userHandle")
        credential = {
            "id": _b64(self.credential_id),
            "rawId": _b64(self.credential_id),
            "type": "public-key",
            "response": response,
        }
        if mutation == "raw_id":
            credential["rawId"] = _b64(b"different-id")
        return {"challenge_id": options["challenge_id"], "credential": credential}


def _register_passkey(client: TestClient, pid: str) -> _Authenticator:
    device = _Authenticator(pid)
    opt = client.post("/api/partner/passkey/register/options", json={}).json()
    assert opt["publicKey"]["user"]["id"] == _b64(pid.encode())
    assert opt["publicKey"]["authenticatorSelection"]["residentKey"] == "required"
    resp = client.post(
        "/api/partner/passkey/register/finish", json=device.response(opt, register=True, counter=0)
    )
    assert resp.status_code == 200, resp.text
    return device


def test_logout_revokes_captured_cookie_and_preserves_other_sessions(client: TestClient) -> None:
    pid = _signup_auth(client)
    captured = client.cookies.get(auth.SESSION_COOKIE)
    other = TestClient(app)
    assert (
        other.post(
            "/api/partner/login", json={"email": "secure@example.com", "password": "password1234"}
        ).status_code
        == 200
    )
    assert client.post("/api/partner/logout").status_code == 200
    assert auth.SESSION_COOKIE not in client.cookies
    replay = TestClient(app)
    assert (
        replay.get("/api/partner/me", headers={"Cookie": f"{auth.SESSION_COOKIE}={captured}"}).status_code
        == 401
    )
    assert other.get("/api/partner/me").status_code == 200
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    assert auth.partner_from_session(conn, str(captured), now_ms=auth.now_ms()) is None
    assert (
        conn.execute("SELECT count(*) FROM partner_web_session WHERE partner_id = ?", (pid,)).fetchone()[0]
        == 1
    )
    conn.close()


def test_totp_enabled_factor_cannot_be_reset(client: TestClient) -> None:
    pid = _signup_auth(client)
    setup = client.post("/api/partner/totp/setup").json()
    assert setup["ok"]
    assert client.post("/api/partner/totp/enable", json={"totp": "bad"}).status_code == 400
    code = auth.totp_code(setup["secret"])
    assert client.post("/api/partner/totp/enable", json={"totp": code}).status_code == 200
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    before = dict(auth.get_web_account(conn, pid))
    conn.close()
    refused = client.post("/api/partner/totp/setup", json={})
    assert refused.status_code == 409
    assert refused.json() == {"ok": False, "reason": "totp_already_enabled"}
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    after = dict(auth.get_web_account(conn, pid))
    assert after == before
    assert auth.verify_totp(auth.decrypt_totp_secret(bytes(after["totp_secret_enc"])), code)
    conn.close()


def test_register_rejects_unverified_key_and_login_id_only(client: TestClient) -> None:
    pid = _signup_auth(client)
    opt = client.post("/api/partner/passkey/register/options", json={}).json()
    legacy = {
        "challenge_id": opt["challenge_id"],
        "credential_id": _b64(b"unverified"),
        "public_key": _b64(b"arbitrary-key"),
    }
    assert client.post("/api/partner/passkey/register/finish", json=legacy).status_code == 400
    device = _register_passkey(client, pid)
    client.post("/api/partner/logout")
    opt = client.post("/api/partner/passkey/login/options", json={"email": "secure@example.com"}).json()
    assert opt["publicKey"]["allowCredentials"] == []
    resp = client.post(
        "/api/partner/passkey/login/finish",
        json={"challenge_id": opt["challenge_id"], "credential_id": _b64(device.credential_id)},
    )
    assert resp.status_code == 401
    assert auth.SESSION_COOKIE not in client.cookies
    assert client.get("/api/partner/me").status_code == 401


@pytest.mark.parametrize(
    "mutation", ["challenge", "origin", "rp", "uv", "up", "type", "cross_origin", "signature", "raw_id"]
)
def test_registration_verifies_ceremony(client: TestClient, mutation: str) -> None:
    pid = _signup_auth(client)
    device = _Authenticator(pid)
    opt = client.post("/api/partner/passkey/register/options", json={}).json()
    payload = device.response(opt, register=True, mutation=mutation)
    assert client.post("/api/partner/passkey/register/finish", json=payload).status_code == 400
    assert (
        client.post("/api/partner/passkey/register/finish", json=payload).json()["reason"] == "bad_challenge"
    )
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    assert conn.execute("SELECT count(*) FROM partner_web_passkey").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize(
    "mutation",
    [
        "challenge",
        "origin",
        "rp",
        "uv",
        "up",
        "type",
        "cross_origin",
        "signature",
        "raw_id",
        "user_handle",
        "missing_handle",
    ],
)
def test_login_verifies_assertion(client: TestClient, mutation: str) -> None:
    device = _register_passkey(client, _signup_auth(client))
    client.post("/api/partner/logout")
    opt = client.post("/api/partner/passkey/login/options", json={}).json()
    resp = client.post("/api/partner/passkey/login/finish", json=device.response(opt, mutation=mutation))
    assert resp.status_code == 401
    assert auth.SESSION_COOKIE not in client.cookies
    assert client.get("/api/partner/me").status_code == 401
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    assert conn.execute("SELECT count(*) FROM partner_web_session").fetchone()[0] == 0
    assert conn.execute("SELECT sign_count FROM partner_web_passkey").fetchone()[0] == 0
    conn.close()


def test_passkey_roundtrip_replay_and_counter(client: TestClient) -> None:
    device = _register_passkey(client, _signup_auth(client))
    client.post("/api/partner/logout")
    opt = client.post("/api/partner/passkey/login/options", json={}).json()
    payload = device.response(opt)
    assert client.post("/api/partner/passkey/login/finish", json=payload).status_code == 200
    assert client.get("/api/partner/me").status_code == 200
    assert client.post("/api/partner/passkey/login/finish", json=payload).status_code == 400
    client.post("/api/partner/logout")
    opt = client.post("/api/partner/passkey/login/options", json={}).json()
    assert (
        client.post("/api/partner/passkey/login/finish", json=device.response(opt, counter=1)).status_code
        == 401
    )
    opt = client.post("/api/partner/passkey/login/options", json={}).json()
    assert (
        client.post("/api/partner/passkey/login/finish", json=device.response(opt, counter=2)).status_code
        == 200
    )


def test_passkey_login_bound_to_browser_and_expires(client: TestClient, monkeypatch: Any) -> None:
    device = _register_passkey(client, _signup_auth(client))
    client.post("/api/partner/logout")
    opt = client.post("/api/partner/passkey/login/options", json={}).json()
    payload = device.response(opt)
    other = TestClient(app)
    assert other.post("/api/partner/passkey/login/finish", json=payload).status_code == 400
    later = auth.now_ms() + auth.CHALLENGE_TTL_MS + 1
    monkeypatch.setattr(auth, "now_ms", lambda: later)
    assert client.post("/api/partner/passkey/login/finish", json=payload).status_code == 400
    assert auth.SESSION_COOKIE not in client.cookies


def test_login_options_do_not_disclose_credentials(client: TestClient) -> None:
    device = _register_passkey(client, _signup_auth(client))
    client.post("/api/partner/logout")
    for email in ("secure@example.com", "unregistered@example.com", ""):
        resp = client.post("/api/partner/passkey/login/options", json={"email": email})
        assert resp.status_code == 200
        assert resp.json()["publicKey"]["allowCredentials"] == []
        assert _b64(device.credential_id) not in resp.text
        assert "HttpOnly" in resp.headers["set-cookie"]
        assert "SameSite=strict" in resp.headers["set-cookie"]


def test_registration_is_account_bound_and_duplicates_refused(client: TestClient) -> None:
    pid = _signup_auth(client)
    device = _Authenticator(pid)
    opt = client.post("/api/partner/passkey/register/options", json={}).json()
    payload = device.response(opt, register=True, counter=0)
    other = TestClient(app)
    _signup_auth(other, "other@example.com")
    assert other.post("/api/partner/passkey/register/finish", json=payload).status_code == 400
    # The consumed challenge cannot be replayed by either account.
    assert client.post("/api/partner/passkey/register/finish", json=payload).status_code == 400
    opt = client.post("/api/partner/passkey/register/options", json={}).json()
    assert (
        client.post(
            "/api/partner/passkey/register/finish", json=device.response(opt, register=True)
        ).status_code
        == 200
    )
    opt = client.post("/api/partner/passkey/register/options", json={}).json()
    assert (
        client.post(
            "/api/partner/passkey/register/finish", json=device.response(opt, register=True)
        ).status_code
        == 409
    )


def test_synced_passkey_zero_counter_is_supported(client: TestClient) -> None:
    device = _register_passkey(client, _signup_auth(client))
    for _ in range(2):
        client.post("/api/partner/logout")
        opt = client.post("/api/partner/passkey/login/options", json={}).json()
        assert (
            client.post("/api/partner/passkey/login/finish", json=device.response(opt, counter=0)).status_code
            == 200
        )


def test_parallel_assertions_cannot_reuse_counter(client: TestClient) -> None:
    from concurrent.futures import ThreadPoolExecutor

    device = _register_passkey(client, _signup_auth(client))
    client.post("/api/partner/logout")
    clients = [TestClient(app), TestClient(app)]
    payloads = [
        device.response(c.post("/api/partner/passkey/login/options", json={}).json()) for c in clients
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(c.post, "/api/partner/passkey/login/finish", json=p)
            for c, p in zip(clients, payloads, strict=True)
        ]
        assert sorted(f.result().status_code for f in futures) == [200, 401]


def test_non_ascii_challenge_is_refused(client: TestClient) -> None:
    client.post("/api/partner/passkey/login/options", json={})
    assert (
        client.post("/api/partner/passkey/login/finish", json={"challenge_id": "invalid-ทดสอบ"}).status_code
        == 400
    )


def test_legacy_auth_state_invalidated_once(client: TestClient) -> None:
    pid = _signup_auth(client)
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    before = dict(auth.get_web_account(conn, pid))
    partner_before = dict(ps.get_partner(conn, pid))
    with transaction(conn):
        conn.execute(
            "INSERT INTO partner_web_passkey (id, partner_id, credential_id, public_key, created_at_ms) VALUES ('legacy', ?, 'unverified', X'0102', ?)",
            (pid, NOW),
        )
    auth.store_challenge(conn, kind="passkey_auth", challenge="legacy", partner_id=None, now_ms=NOW)
    conn.execute("PRAGMA user_version = 41")
    conn.close()
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    for table in ("partner_web_passkey", "partner_web_session", "partner_web_challenge"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert dict(auth.get_web_account(conn, pid)) == before
    assert dict(ps.get_partner(conn, pid)) == partner_before
    conn.close()
    # Ordinary opens must retain verified keys and newly authenticated sessions.
    assert (
        client.post(
            "/api/partner/login", json={"email": "secure@example.com", "password": "password1234"}
        ).status_code
        == 200
    )
    _register_passkey(client, pid)
    assert client.get("/api/partner/me").status_code == 200


def test_admin_telegram_approve_reject_callback(client: TestClient, monkeypatch: Any, tmp_path: Path) -> None:
    from jarvise_assist import partner_admin as admin

    monkeypatch.setenv("TELEGRAM_CHAT_ID", "9001")
    signup = client.post(
        "/api/partner/signup",
        json={
            "email": "tg@example.com",
            "password": "password1234",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": auth.TERMS_VERSION,
            "privacy_version": auth.PRIVACY_VERSION,
        },
    )
    pid = str(signup.json()["partner_id"])
    conn = open_db(tmp_path / "partner-web.db")
    answers: list[str | None] = []
    edits: list[str] = []

    def answer(_cid: str, text: str | None = None) -> None:
        answers.append(text)

    def edit(_mid: int, text: str, reply_markup: Any = None) -> None:
        edits.append(text)

    cb_ok = {
        "id": "cq-wa",
        "data": f"pa:wa:{pid}",
        "from": {"id": 9001},
        "message": {
            "message_id": 11,
            "chat": {"id": 9001, "type": "private"},
            "text": "signup",
        },
    }
    out = admin.handle_partner_callback(
        conn,
        f"pa:wa:{pid}",
        callback=cb_ok,
        answer=answer,
        edit=edit,
        send=lambda *_a, **_k: None,
        now_ms=NOW,
    )
    assert out.get("ok") is True
    assert out.get("approval_status") == auth.APPROVAL_APPROVED
    assert auth.is_web_approved(conn, pid)

    cb_reject = {**cb_ok, "id": "cq-wr", "data": f"pa:wr:{pid}"}
    out2 = admin.handle_partner_callback(
        conn,
        f"pa:wr:{pid}",
        callback=cb_reject,
        answer=answer,
        edit=edit,
        send=lambda *_a, **_k: None,
        now_ms=NOW + 1,
    )
    # Telegram buttons only apply while still pending (compare-and-set).
    assert out2.get("ok") is False
    assert out2.get("reason") == "status_changed"
    assert auth.approval_status(conn, pid) == auth.APPROVAL_APPROVED
    assert answers and answers[-1] == "รายการนี้ตัดสินแล้ว"
    conn.close()
