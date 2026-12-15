"""Partner deposit quote uses Binance TH ask with env fallback and locked tokens."""

from __future__ import annotations

import base64
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_fx_th as fx
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import open_db, transaction
from jarvise_web.app import app


@pytest.fixture(autouse=True)
def _clear_fx_cache() -> None:
    fx.clear_fx_cache()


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


def _mock_ask(monkeypatch: Any, ask: str, *, symbol: str = "USDTTHB") -> None:
    def _fetch() -> Decimal:
        if symbol != "USDTTHB":
            raise ValueError("wrong_symbol")
        rate = fx._valid_market_rate(ask)
        if rate is None:
            raise ValueError("bad_ask")
        return rate

    monkeypatch.setattr(fx, "_fetch_binance_th_ask", _fetch)


def _mock_fail(monkeypatch: Any, exc: BaseException) -> None:
    def _fetch() -> Decimal:
        raise exc

    monkeypatch.setattr(fx, "_fetch_binance_th_ask", _fetch)


def _deposit(
    client: TestClient,
    *,
    amount_thb: str,
    extra: dict[str, str] | None = None,
) -> Any:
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


def test_fetch_reads_ask_from_json(monkeypatch: Any, web_key: None) -> None:
    class _Client:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def get(self, *_a: Any, **_k: Any) -> Any:
            class _Resp:
                def raise_for_status(self) -> None:
                    return None

                def json(self) -> dict[str, str]:
                    return {"symbol": "USDTTHB", "askPrice": "33.99000000"}

            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)
    assert fx._fetch_binance_th_ask() == Decimal("33.99000000")


def test_resolve_uses_ask_price(monkeypatch: Any, web_key: None) -> None:
    _mock_ask(monkeypatch, "33.99000000")
    rate, source = fx.resolve_thb_per_usdt(now=1.0)
    assert source == fx.SOURCE_BINANCE_TH
    assert rate == Decimal("33.99000000")


def test_resolve_timeout_falls_back_env(monkeypatch: Any, web_key: None) -> None:
    _mock_fail(monkeypatch, httpx.TimeoutException("t"))
    rate, source = fx.resolve_thb_per_usdt(now=1.0)
    assert source == fx.SOURCE_ENV
    assert rate == Decimal("36")


def test_resolve_bad_json_wrong_symbol_nan_oor(monkeypatch: Any, web_key: None) -> None:
    for ask, symbol in (
        ("not-a-number", "USDTTHB"),
        ("33.99", "BTCUSDT"),
        ("NaN", "USDTTHB"),
        ("19.99", "USDTTHB"),
        ("80.01", "USDTTHB"),
    ):
        fx.clear_fx_cache()
        _mock_ask(monkeypatch, ask, symbol=symbol)
        rate, source = fx.resolve_thb_per_usdt(now=10.0)
        assert source == fx.SOURCE_ENV, (ask, symbol)
        assert rate == Decimal("36")


def test_resolve_cache_ok_and_fail(monkeypatch: Any, web_key: None) -> None:
    calls = {"n": 0}

    def _fetch() -> Decimal:
        calls["n"] += 1
        return Decimal("34.00")

    monkeypatch.setattr(fx, "_fetch_binance_th_ask", _fetch)
    r1, s1 = fx.resolve_thb_per_usdt(now=100.0)
    r2, s2 = fx.resolve_thb_per_usdt(now=120.0)
    assert (r1, s1) == (r2, s2) == (Decimal("34.00"), fx.SOURCE_BINANCE_TH)
    assert calls["n"] == 1
    fx.clear_fx_cache()
    _mock_fail(monkeypatch, RuntimeError("x"))
    e1, es1 = fx.resolve_thb_per_usdt(now=200.0)
    e2, es2 = fx.resolve_thb_per_usdt(now=210.0)
    assert (e1, es1) == (e2, es2) == (Decimal("36"), fx.SOURCE_ENV)


def test_meta_exposes_thb_per_usdt_and_source(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "33.50")
    resp = client.get("/api/partner/meta")
    assert resp.status_code == 200
    body = resp.json()
    assert Decimal(body["thb_per_usdt"]) == Decimal("33.50")
    assert body["source"] == "binance_th"


def test_meta_exposes_live_condition_defaults(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "33.50")
    resp = client.get("/api/partner/meta")
    assert resp.status_code == 200
    body = resp.json()
    assert body["min_deposit_usdt"] == "100"
    assert body["fee_default_pct"] == "50"
    assert body["min_withdraw_usdt"] == "10"
    assert body["min_convert_usdt"] == "10"
    assert body["close_min_days"] == 30
    assert body["request_ttl_hours"] == ps.REQUEST_TTL_HOURS_DEFAULT


def test_meta_nan_env_rate_falls_back_to_36(client: TestClient, monkeypatch: Any) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "NaN")
    _mock_fail(monkeypatch, httpx.TimeoutException("t"))
    resp = client.get("/api/partner/meta")
    assert resp.status_code == 200
    assert Decimal(resp.json()["thb_per_usdt"]) == Decimal("36")
    assert resp.json()["source"] == "env"


def test_client_sent_rate_ignored(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "36.00")
    pid = _signup_approved(client, "ignore-rate@example.com")
    me = client.get("/api/partner/me").json()
    token = str(me["deposit"]["quote_token"])
    resp = _deposit(
        client,
        amount_thb="3600",
        extra={"thb_per_usdt": "20", "quote_token": token},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert Decimal(body["quoted_usdt"]) == Decimal("100.000000")
    assert Decimal(body["thb_per_usdt"]) == Decimal("36.00")
    assert body.get("quote_revalidated") is False
    _ = pid


def test_valid_token_keeps_rate_after_market_moves(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "40.00")
    _signup_approved(client, "lock@example.com")
    me = client.get("/api/partner/me").json()
    token = str(me["deposit"]["quote_token"])
    assert Decimal(me["deposit"]["thb_per_usdt"]) == Decimal("40.00")
    fx.clear_fx_cache()
    _mock_ask(monkeypatch, "50.00")
    resp = _deposit(client, amount_thb="4000", extra={"quote_token": token})
    assert resp.status_code == 200
    body = resp.json()
    assert Decimal(body["thb_per_usdt"]) == Decimal("40.00")
    assert Decimal(body["quoted_usdt"]) == Decimal("100.000000")
    assert body["quote_revalidated"] is False


def test_expired_tampered_other_partner_tokens_requote(
    client: TestClient,
    monkeypatch: Any,
) -> None:
    _mock_ask(monkeypatch, "36.00")
    pid = _signup_approved(client, "a@example.com")
    me_a = client.get("/api/partner/me").json()
    token_a = str(me_a["deposit"]["quote_token"])
    other = _signup_approved(client, "b@example.com")
    # Session is B after second signup; return to A for deposits.
    login = client.post(
        "/api/partner/login",
        json={"email": "a@example.com", "password": "password1234"},
    )
    assert login.status_code == 200
    expired = auth.mint_deposit_fx_quote(
        partner_id=pid,
        base_rate=Decimal("36"),
        source="binance_th",
        spread_bps=0,
        now_ms=auth.now_ms() - auth.DEPOSIT_FX_QUOTE_TTL_MS - 1,
    )["quote_token"]
    tampered = token_a[:-4] + ("AAAA" if not token_a.endswith("AAAA") else "BBBB")
    other_tok = auth.mint_deposit_fx_quote(
        partner_id=other,
        base_rate=Decimal("36"),
        source="binance_th",
        spread_bps=0,
        now_ms=auth.now_ms(),
    )["quote_token"]
    conn = open_db(Path(os.environ["JARVISE_DB"]))
    for bad in (expired, tampered, other_tok, ""):
        # Clear prior pending deposit so the next POST is not blocked.
        with transaction(conn):
            conn.execute(
                "UPDATE partner_request SET status = 'cancelled' WHERE partner_id = ? AND status = 'pending'",
                (pid,),
            )
        fx.clear_fx_cache()
        _mock_ask(monkeypatch, "45.00")
        resp = _deposit(client, amount_thb="4500", extra={"quote_token": bad} if bad else None)
        assert resp.status_code == 200, (bad, resp.json())
        body = resp.json()
        assert Decimal(body["thb_per_usdt"]) == Decimal("45.00")
        assert body["quote_revalidated"] is True
    conn.close()


def test_amount_thb_nan_and_infinity_bad_amount(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, "bad-amt@example.com")
    for bad in ("NaN", "Infinity", "-Infinity", "sNaN"):
        resp = _deposit(client, amount_thb=bad)
        assert resp.status_code == 400, bad
        assert resp.json()["reason"] == "bad_amount"


def test_send_pending_deposit_includes_thb_and_effective_rate(tmp_path: Path, web_key: None) -> None:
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
        assert req["ok"] is True
        rid = str(req["request_id"])
        with transaction(conn):
            conn.execute(
                "UPDATE partner_request SET deposit_thb_satang = ? WHERE id = ?",
                (360_000, rid),
            )
        row = conn.execute("SELECT * FROM partner_request WHERE id = ?", (rid,)).fetchone()
        sent: list[str] = []

        def send(text: str, **_k: Any) -> None:
            sent.append(text)

        pa._send_pending(conn, row, send=send)
        assert sent
        assert "3600.00 บาท" in sent[0]
        assert "เรท 36.0000 บาท/USDT" in sent[0]
    finally:
        ps.deposit_kyc_required = original  # type: ignore[assignment]
        conn.close()
