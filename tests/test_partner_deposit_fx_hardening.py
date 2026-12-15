"""PR #434 fix round: bounded FX, owner spread, single-use quotes, canonical THB, durable FX record."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.test_partner_deposit_rate import _deposit, _mock_ask, _mock_fail, _signup_approved

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_fx_th as fx
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import SCHEMA_VERSION, connect, migrate, open_db, schema_version, transaction
from jarvise_web import partner_portal_api as portal_api
from jarvise_web.app import app

D = Decimal
_FX_COLS = (
    "deposit_fx_rate",
    "deposit_fx_base_rate",
    "deposit_fx_source",
    "deposit_fx_spread_bps",
    "deposit_fx_quote_id",
    "deposit_fx_quote_expires_at_ms",
    "deposit_fx_requoted",
)


@pytest.fixture()
def web_key(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_WEB_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("JARVISE_PARTNER_COOKIE_SECURE", "false")
    monkeypatch.setenv("JARVISE_PARTNER_WEB_ORIGIN", "https://normfintech.cloud")
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "partner-rate.db"))
    monkeypatch.setenv("JARVISE_PARTNER_SLIP_DIR", str(tmp_path / "slips"))
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "36")


@pytest.fixture()
def client(web_key: None, tmp_path: Path) -> TestClient:
    open_db(tmp_path / "partner-rate.db").close()
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_signup_rate_limit() -> None:
    portal_api._signup_hits.clear()


# ---------------------------------------------------------------- env rate and spread


@pytest.mark.parametrize(
    "raw", ["3.6", "500", "0.0001", "19.99", "80.01", "abc", "NaN", "Infinity", "-36", "0"]
)
def test_env_rate_outside_band_falls_back_to_36(monkeypatch: Any, raw: str) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", raw)
    assert fx._env_thb_per_usdt() == D("36")


@pytest.mark.parametrize("raw", ["20", "33.94", "80"])
def test_env_rate_inside_band_is_kept(monkeypatch: Any, raw: str) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", raw)
    assert fx._env_thb_per_usdt() == D(raw)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (None, 0),
        ("", 0),
        ("0", 0),
        ("30", 30),
        ("500", 500),
        ("501", 500),
        ("100000", 500),
        ("-1", 0),
        ("abc", 0),
        ("12.5", 0),
    ],
)
def test_spread_bps_is_bounded(monkeypatch: Any, raw: str | None, want: int) -> None:
    if raw is None:
        monkeypatch.delenv("JARVISE_PARTNER_FX_SPREAD_BPS", raising=False)
    else:
        monkeypatch.setenv("JARVISE_PARTNER_FX_SPREAD_BPS", raw)
    assert fx.spread_bps() == want


def test_spread_raises_rate_so_partner_gets_fewer_usdt() -> None:
    assert fx.apply_spread(D("33.94"), 0) == D("33.94")
    assert fx.apply_spread(D("33.94"), 30) == D("34.04182000")
    assert fx.apply_spread(D("36"), 500) == D("37.80000000")
    # Rounded up, never down.
    assert fx.apply_spread(D("33.33333333"), 1) == D("33.33666667")
    thb = D("3600.00")
    assert portal_api._thb_to_usdt(thb, fx.apply_spread(D("36"), 100)) < portal_api._thb_to_usdt(thb, D("36"))


def test_resolve_quote_applies_env_spread(monkeypatch: Any) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_FX_SPREAD_BPS", "100")
    _mock_ask(monkeypatch, "36.00")
    q = fx.resolve_quote(now=1.0)
    assert (q.base_rate, q.source, q.spread_bps, q.rate) == (D("36.00"), "binance_th", 100, D("36.36000000"))


# ---------------------------------------------------------------- real response parsing


def _transport(monkeypatch: Any, handler: Any) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    real_client = httpx.Client

    def factory(*args: Any, **kwargs: Any) -> httpx.Client:
        seen["timeout"] = kwargs.get("timeout")

        def wrapped(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url.copy_with(query=None))
            seen["params"] = dict(request.url.params)
            return handler(request)  # type: ignore[no-any-return]

        return real_client(*args, transport=httpx.MockTransport(wrapped), **kwargs)

    monkeypatch.setattr(fx.httpx, "Client", factory)
    return seen


def test_fetch_parses_real_binance_th_body(monkeypatch: Any) -> None:
    body = {
        "symbol": "USDTTHB",
        "bidPrice": "33.93000000",
        "bidQty": "548523.00000000",
        "askPrice": "33.94000000",
        "askQty": "420922.00000000",
    }
    seen = _transport(monkeypatch, lambda _r: httpx.Response(200, json=body))
    assert fx._fetch_binance_th_ask() == D("33.94")
    assert seen["url"] == "https://api.binance.th/api/v1/ticker/bookTicker"
    assert seen["params"] == {"symbol": "USDTTHB"}
    assert seen["timeout"] == 3.0


@pytest.mark.parametrize(
    ("status", "payload", "reason"),
    [
        (200, {"symbol": "BTCUSDT", "askPrice": "33.94"}, "wrong_symbol"),
        (200, {"askPrice": "33.94"}, "wrong_symbol"),
        (200, {"symbol": "USDTTHB"}, "bad_ask"),
        (200, {"symbol": "USDTTHB", "askPrice": "NaN"}, "bad_ask"),
        (200, {"symbol": "USDTTHB", "askPrice": "8.5"}, "bad_ask"),
        (200, [{"symbol": "USDTTHB", "askPrice": "33.94"}], "bad_json"),
    ],
)
def test_fetch_rejects_bad_bodies(monkeypatch: Any, status: int, payload: Any, reason: str) -> None:
    _transport(monkeypatch, lambda _r: httpx.Response(status, json=payload))
    with pytest.raises(ValueError, match=reason):
        fx._fetch_binance_th_ask()
    fx.clear_fx_cache()
    rate, source = fx.resolve_thb_per_usdt(now=5.0)
    assert (rate, source) == (D("36"), "env")


def test_fetch_http_error_and_non_json_fall_back(monkeypatch: Any) -> None:
    _transport(monkeypatch, lambda _r: httpx.Response(500, text="oops"))
    assert fx.resolve_thb_per_usdt(now=1.0) == (D("36"), "env")
    fx.clear_fx_cache()
    _transport(monkeypatch, lambda _r: httpx.Response(200, text="<html>no</html>"))
    assert fx.resolve_thb_per_usdt(now=1.0) == (D("36"), "env")


def test_fetch_failure_logs_warning(monkeypatch: Any, caplog: Any) -> None:
    _mock_fail(monkeypatch, httpx.ConnectError("down"))
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.partner_fx_th"):
        fx.resolve_thb_per_usdt(now=1.0)
    assert any(r.levelno == logging.WARNING and "fetch failed" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- cache


def test_failure_never_keeps_last_known_market_rate(monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "34.00")
    assert fx.resolve_thb_per_usdt(now=0.0) == (D("34.00"), "binance_th")
    _mock_fail(monkeypatch, httpx.TimeoutException("t"))
    assert fx.resolve_thb_per_usdt(now=fx.CACHE_OK_S + 1) == (D("36"), "env")


def test_cache_windows_ok_30s_fail_15s(monkeypatch: Any) -> None:
    calls = {"n": 0}
    answers = [D("34.00"), D("35.00")]

    def fetch() -> Decimal:
        calls["n"] += 1
        return answers[min(calls["n"] - 1, len(answers) - 1)]

    monkeypatch.setattr(fx, "_fetch_binance_th_ask", fetch)
    assert fx.CACHE_OK_S == 30.0 and fx.CACHE_FAIL_S == 15.0
    assert fx.resolve_thb_per_usdt(now=100.0)[0] == D("34.00")
    assert fx.resolve_thb_per_usdt(now=129.9)[0] == D("34.00")
    assert calls["n"] == 1
    assert fx.resolve_thb_per_usdt(now=130.0)[0] == D("35.00")
    assert calls["n"] == 2
    fx.clear_fx_cache()
    _mock_fail(monkeypatch, RuntimeError("x"))
    assert fx.resolve_thb_per_usdt(now=200.0)[1] == "env"
    _mock_ask(monkeypatch, "33.00")
    assert fx.resolve_thb_per_usdt(now=214.9)[1] == "env"
    assert fx.resolve_thb_per_usdt(now=215.0) == (D("33.00"), "binance_th")


def test_concurrent_cold_cache_fetches_once(monkeypatch: Any) -> None:
    calls = {"n": 0}
    lock = threading.Lock()

    def slow() -> Decimal:
        with lock:
            calls["n"] += 1
        time.sleep(0.2)
        return D("34.00")

    monkeypatch.setattr(fx, "_fetch_binance_th_ask", slow)
    out: list[tuple[Decimal, str]] = []
    threads = [
        threading.Thread(target=lambda: out.append(fx.resolve_thb_per_usdt(now=50.0))) for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls["n"] == 1
    assert out == [(D("34.00"), "binance_th")] * 8


# ---------------------------------------------------------------- quote token


def _sign(payload: str) -> str:
    key = auth._derive(auth._DEPOSIT_FX_QUOTE_INFO)
    sig = hmac.new(key, payload.encode(), hashlib.sha256).digest()
    enc = base64.urlsafe_b64encode
    return enc(payload.encode()).decode().rstrip("=") + "." + enc(sig).decode().rstrip("=")


def test_quote_ttl_is_ten_minutes(web_key: None) -> None:
    assert auth.DEPOSIT_FX_QUOTE_TTL_MS == 600_000
    q = auth.mint_deposit_fx_quote(
        partner_id="p1", base_rate=D("33.94"), source="binance_th", spread_bps=0, now_ms=1_000
    )
    assert q["expires_at_ms"] == 601_000 and q["ttl_ms"] == 600_000
    assert auth.verify_deposit_fx_quote(q["quote_token"], partner_id="p1", now_ms=600_999) is not None
    assert auth.verify_deposit_fx_quote(q["quote_token"], partner_id="p1", now_ms=601_000) is None


def test_quote_round_trip_carries_spread(web_key: None) -> None:
    q = auth.mint_deposit_fx_quote(partner_id="p1", base_rate=D("36"), source="env", spread_bps=100, now_ms=0)
    got = auth.verify_deposit_fx_quote(q["quote_token"], partner_id="p1", now_ms=1)
    assert got is not None
    assert got["thb_per_usdt"] == D("36.36000000") and got["base_thb_per_usdt"] == D("36")
    assert got["spread_bps"] == 100 and got["source"] == "env" and got["quote_id"] == q["quote_id"]
    assert q["thb_per_usdt"] == "36.36000000"


def test_mint_refuses_unknown_source_and_out_of_band(web_key: None) -> None:
    with pytest.raises(ValueError):
        auth.mint_deposit_fx_quote(partner_id="p", base_rate=D("36"), source="evil", spread_bps=0, now_ms=0)
    with pytest.raises(ValueError):
        auth.mint_deposit_fx_quote(partner_id="p", base_rate=D("5"), source="env", spread_bps=0, now_ms=0)
    with pytest.raises(ValueError):
        auth.mint_deposit_fx_quote(partner_id="p", base_rate=D("36"), source="env", spread_bps=501, now_ms=0)


@pytest.mark.parametrize(
    "payload",
    [
        "v2|p1|36|evil|0|9999999999999|q1",  # source not whitelisted
        "v2|p1|5|env|0|9999999999999|q1",  # base rate below band
        "v2|p1|81|env|0|9999999999999|q1",  # base rate above band
        "v2|p1|0|env|0|9999999999999|q1",
        "v2|p1|-36|env|0|9999999999999|q1",
        "v2|p1|NaN|env|0|9999999999999|q1",
        "v2|p1|36|env|900|9999999999999|q1",  # spread above 500
        "v2|p1|36|env|-5|9999999999999|q1",
        "v2|p1|36|env|0|9999999999999|",  # empty quote id
        "v1|p1|36|env|0|9999999999999|q1",
        "p1|36|env|9999999999999",  # old v1 layout
    ],
)
def test_signed_but_invalid_payload_is_refused(web_key: None, payload: str) -> None:
    assert auth.verify_deposit_fx_quote(_sign(payload), partner_id="p1", now_ms=0) is None


def test_signed_valid_payload_is_accepted(web_key: None) -> None:
    assert (
        auth.verify_deposit_fx_quote(_sign("v2|p1|36|env|0|9999999999999|q1"), partner_id="p1", now_ms=0)
        is not None
    )


def test_token_encoding_is_strict(web_key: None) -> None:
    tok = auth.mint_deposit_fx_quote(
        partner_id="p1", base_rate=D("36"), source="env", spread_bps=0, now_ms=0
    )["quote_token"]
    assert auth.verify_deposit_fx_quote(tok, partner_id="p1", now_ms=1) is not None
    for bad in (tok + "!!!!", tok + "=", tok + ".x", "x" * 600, tok[: tok.index(".") + 10]):
        assert auth.verify_deposit_fx_quote(bad, partner_id="p1", now_ms=1) is None


# ---------------------------------------------------------------- deposit endpoint


def _db() -> Any:
    return open_db(Path(os.environ["JARVISE_DB"]))


def _cancel_pending(pid: str) -> None:
    conn = _db()
    with transaction(conn):
        conn.execute(
            "UPDATE partner_request SET status = 'cancelled' WHERE partner_id = ? AND status = 'pending'",
            (pid,),
        )
    conn.close()


def _gate(client: TestClient) -> dict[str, Any]:
    return dict(client.get("/api/partner/me").json()["deposit"])


@pytest.mark.parametrize("raw", ["1800.004", "0.001", "100.123", "1E-3"])
def test_more_than_two_decimals_is_400(client: TestClient, monkeypatch: Any, raw: str) -> None:
    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, "prec@example.com")
    resp = _deposit(client, amount_thb=raw)
    assert resp.status_code == 400
    assert resp.json()["reason"] == "bad_amount_precision"


@pytest.mark.parametrize(
    "raw", ["10000000.01", "1E+30", "1E+22", "1e15", "99999999999999999999999999999999999"]
)
def test_above_ceiling_is_400_not_500(client: TestClient, monkeypatch: Any, raw: str) -> None:
    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, "ceil@example.com")
    resp = _deposit(client, amount_thb=raw)
    assert resp.status_code == 400
    assert resp.json()["reason"] == "above_max_deposit"
    assert resp.json()["max_thb"] == "10000000"


def test_trailing_zero_decimals_and_ceiling_are_accepted(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "36.00")
    pid = _signup_approved(client, "ok@example.com")
    # 3600 THB @ 36 = 100 USDT (min deposit)
    resp = _deposit(client, amount_thb="3,600.000")
    assert resp.status_code == 200, resp.json()
    assert resp.json()["amount_thb"] == "3600.00"
    _cancel_pending(pid)
    resp = _deposit(client, amount_thb="10000000")
    assert resp.status_code == 200, resp.json()


def test_usdt_rounds_down_from_canonical_thb(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, "down@example.com")
    # 3600.01 THB @ 36 → USDT rounds down to 100.000277
    resp = _deposit(client, amount_thb="3600.01")
    assert resp.status_code == 200
    assert resp.json()["quoted_usdt"] == "100.000277"
    conn = _db()
    row = conn.execute("SELECT * FROM partner_request WHERE id = ?", (resp.json()["request_id"],)).fetchone()
    conn.close()
    assert int(row["deposit_thb_satang"]) == 360001
    assert int(row["quote_gross_micro"]) == 100_000_277


def test_locked_quote_is_stored_with_the_request(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "33.94")
    _signup_approved(client, "store@example.com")
    gate = _gate(client)
    assert gate["ttl_ms"] == 600_000
    assert gate["expires_at_ms"] == gate["server_now_ms"] + gate["ttl_ms"]
    assert gate["spread_bps"] == 0 and gate["base_thb_per_usdt"] == "33.94"
    resp = _deposit(client, amount_thb="3394", extra={"quote_token": gate["quote_token"]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["quote_revalidated"] is False and body["requote_reason"] is None
    conn = _db()
    row = conn.execute("SELECT * FROM partner_request WHERE id = ?", (body["request_id"],)).fetchone()
    conn.close()
    assert row["deposit_fx_rate"] == "33.94000000"
    assert row["deposit_fx_base_rate"] == "33.94"
    assert row["deposit_fx_source"] == "binance_th"
    assert row["deposit_fx_spread_bps"] == 0
    assert row["deposit_fx_quote_id"]
    assert row["deposit_fx_quote_expires_at_ms"] == gate["expires_at_ms"]
    assert row["deposit_fx_requoted"] == 0
    assert row["slip_relpath"]


def test_spread_end_to_end_quote_telegram_and_log(client: TestClient, monkeypatch: Any, caplog: Any) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_FX_SPREAD_BPS", "100")
    conn = _db()
    conn.execute("UPDATE partner_settings SET value = '100' WHERE key = 'fx_spread_bps'")
    conn.commit()
    conn.close()
    _mock_ask(monkeypatch, "36.00")
    sent: list[str] = []
    monkeypatch.setattr(portal_api, "send_message", lambda text, **_k: sent.append(text))
    _signup_approved(client, "spread@example.com")
    meta = client.get("/api/partner/meta").json()
    assert meta["thb_per_usdt"] == "36.36000000" and meta["spread_bps"] == 100
    gate = _gate(client)
    assert gate["thb_per_usdt"] == "36.36000000"
    with caplog.at_level(logging.INFO, logger="jarvise_web.partner_portal_api"):
        resp = _deposit(client, amount_thb="3636", extra={"quote_token": gate["quote_token"]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["quoted_usdt"] == "100.000000"
    assert body["spread_bps"] == 100 and body["base_thb_per_usdt"] == "36.00"
    deposit_msgs = [m for m in sent if "แจ้งฝาก" in m]
    assert deposit_msgs and "สเปรด 100 bps" in deposit_msgs[-1] and "36.36000000" in deposit_msgs[-1]
    logs = [r.getMessage() for r in caplog.records if "partner_deposit_fx" in r.getMessage()]
    assert (
        logs and "spread_bps=100" in logs[-1] and "requoted=0" in logs[-1] and "source=binance_th" in logs[-1]
    )


def test_token_cannot_be_reused_after_cancel(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "34.00")
    pid = _signup_approved(client, "reuse@example.com")
    token = _gate(client)["quote_token"]
    # 3500 THB clears min at both 34 (~102.94 USDT) and requote 35 (100 USDT)
    first = _deposit(client, amount_thb="3500", extra={"quote_token": token})
    assert first.status_code == 200 and first.json()["quote_revalidated"] is False
    _cancel_pending(pid)
    fx.clear_fx_cache()
    _mock_ask(monkeypatch, "35.00")
    second = _deposit(client, amount_thb="3500", extra={"quote_token": token})
    assert second.status_code == 200
    body = second.json()
    assert body["quote_revalidated"] is True and body["requote_reason"] == "used"
    assert body["thb_per_usdt"] == "35.00000000"
    conn = _db()
    row = conn.execute("SELECT * FROM partner_request WHERE id = ?", (body["request_id"],)).fetchone()
    conn.close()
    assert row["deposit_fx_quote_id"] is None and row["deposit_fx_requoted"] == 1


@pytest.mark.parametrize(
    ("extra", "reason"), [(None, "missing"), ({"quote_token": "garbage.token"}, "invalid_or_expired")]
)
def test_requote_reason_is_reported(client: TestClient, monkeypatch: Any, extra: Any, reason: str) -> None:
    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, f"rq-{reason}@example.com")
    resp = _deposit(client, amount_thb="3600", extra=extra)
    assert resp.status_code == 200
    assert resp.json()["quote_revalidated"] is True and resp.json()["requote_reason"] == reason


def test_store_refuses_a_stored_quote_id(tmp_path: Path, web_key: None, monkeypatch: Any) -> None:
    conn = open_db(tmp_path / "q.db")
    pid = str(ps.create_partner(conn, name="qq", is_admin=False, now_ms=1)["partner_id"])
    monkeypatch.setattr(ps, "deposit_kyc_required", lambda *_a, **_k: False)
    try:
        fxr = {
            "rate": "36",
            "base_rate": "36",
            "source": "env",
            "spread_bps": 0,
            "quote_id": "q-1",
            "requoted": 0,
        }
        a = ps.create_request(conn, pid, "deposit", 10, amount=D("100"), source="portal", deposit_fx=fxr)
        assert a["ok"] is True
        with transaction(conn):
            conn.execute("UPDATE partner_request SET status = 'cancelled'")
        b = ps.create_request(conn, pid, "deposit", 20, amount=D("100"), source="portal", deposit_fx=fxr)
        assert b == {"ok": False, "reason": "quote_used"}
        assert ps.deposit_quote_used(conn, "q-1") is True
        bad = ps.create_request(
            conn, pid, "deposit", 30, amount=D("100"), source="portal", deposit_fx={"nope": 1}
        )
        assert bad == {"ok": False, "reason": "bad_args"}
    finally:
        conn.close()


def test_send_pending_renders_the_stored_fx_record(tmp_path: Path, web_key: None, monkeypatch: Any) -> None:
    conn = open_db(tmp_path / "s.db")
    pid = str(ps.create_partner(conn, name="pend", is_admin=False, now_ms=1)["partner_id"])
    monkeypatch.setattr(ps, "deposit_kyc_required", lambda *_a, **_k: False)
    try:
        fxr = {"rate": "37.80000000", "base_rate": "36", "source": "env", "spread_bps": 500, "requoted": 1}
        req = ps.create_request(
            conn,
            pid,
            "deposit",
            10,
            amount=D("100"),
            source="portal",
            deposit_thb_satang=378_000,
            deposit_fx=fxr,
        )
        row = conn.execute("SELECT * FROM partner_request WHERE id = ?", (req["request_id"],)).fetchone()
        sent: list[str] = []
        pa._send_pending(conn, row, send=lambda text, **_k: sent.append(text))
        assert "3780.00 บาท" in sent[0]
        assert "เรท 37.80000000 บาท/USDT · แหล่ง env (ตลาด 36 + สเปรด 500 bps)" in sent[0]
        assert "ใช้เรทจาก .env" in sent[0] and "ใช้แล้ว" in sent[0]
    finally:
        conn.close()


# ---------------------------------------------------------------- migration 44


def _cols(conn: Any, table: str) -> list[str]:
    return [str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})")]


def _kyc_schema(conn: Any) -> list[tuple[str, str]]:
    return [
        (str(r[0]), str(r[1]))
        for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE name LIKE 'partner_kyc%' ORDER BY name"
        )
    ]


def test_fresh_db_is_schema_44_with_fx_columns(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "fresh.db")
    assert SCHEMA_VERSION == 56 and schema_version(conn) == SCHEMA_VERSION
    cols = _cols(conn, "partner_request")
    for name in _FX_COLS:
        assert name in cols
    idx = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'ux_partner_request_fx_quote'").fetchone()
    assert idx is not None and "WHERE deposit_fx_quote_id IS NOT NULL" in str(idx[0])
    conn.close()


def test_upgrade_43_to_44_is_additive_and_leaves_kyc_alone(tmp_path: Path, monkeypatch: Any) -> None:
    path = tmp_path / "up.db"
    conn = open_db(path)
    conn.execute("DROP INDEX ux_partner_request_fx_quote")
    for name in _FX_COLS:
        conn.execute(f"ALTER TABLE partner_request DROP COLUMN {name}")
    conn.execute("PRAGMA user_version = 43")
    conn.commit()
    assert not set(_FX_COLS) & set(_cols(conn, "partner_request"))
    pid = str(ps.create_partner(conn, name="legacy", is_admin=False, now_ms=1)["partner_id"])
    with monkeypatch.context() as m:
        m.setattr(ps, "deposit_kyc_required", lambda *_a, **_k: False)
        # Old-shape writes (no FX kwargs) work on a schema-43 table.
        made = ps.create_request(conn, pid, "deposit", 10, amount=D("100"), source="portal")
        assert made["ok"] is True
    with transaction(conn):
        conn.execute("UPDATE partner_request SET deposit_thb_satang = 360000, slip_relpath = 'a/b.png'")
    before_cols = _cols(conn, "partner_request")
    before_rows = [tuple(r) for r in conn.execute(f"SELECT {', '.join(before_cols)} FROM partner_request")]
    before_kyc = _kyc_schema(conn)
    before_partner = [tuple(r) for r in conn.execute("SELECT * FROM partner ORDER BY id")]
    conn.close()

    conn = open_db(path)
    assert schema_version(conn) == SCHEMA_VERSION
    assert [
        tuple(r) for r in conn.execute(f"SELECT {', '.join(before_cols)} FROM partner_request")
    ] == before_rows
    for name in _FX_COLS:
        assert (
            conn.execute(f"SELECT COUNT(*) FROM partner_request WHERE {name} IS NOT NULL").fetchone()[0] == 0
        )
    assert _kyc_schema(conn) == before_kyc
    assert [tuple(r) for r in conn.execute("SELECT * FROM partner ORDER BY id")] == before_partner
    conn.close()

    # Repair re-run on an up-to-date database writes nothing.
    raw = connect(path)
    start = raw.total_changes
    assert migrate(raw) == []
    assert raw.total_changes == start
    raw.close()


# ---------------------------------------------------------------- fix round 2


def test_env_rate_with_more_than_8_decimals_rounds_up(monkeypatch: Any) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "33.123456781")
    assert fx._env_thb_per_usdt() == D("33.12345679")


def test_unique_index_rejects_a_raw_duplicate_quote_id(tmp_path: Path) -> None:
    import sqlite3

    conn = open_db(tmp_path / "u.db")
    pid = str(ps.create_partner(conn, name="uu", is_admin=False, now_ms=1)["partner_id"])
    sql = (
        "INSERT INTO partner_request (id, partner_id, kind, status, payout_state, created_at_ms, expires_at_ms, "
        "source, deposit_fx_quote_id) VALUES (?, ?, 'deposit', 'cancelled', 'none', 1, 2, 'portal', ?)"
    )
    conn.execute(sql, ("pr_a", pid, None))
    conn.execute(sql, ("pr_b", pid, None))
    conn.execute(sql, ("pr_c", pid, "q-dup"))
    with pytest.raises(sqlite3.IntegrityError, match="deposit_fx_quote_id"):
        conn.execute(sql, ("pr_d", pid, "q-dup"))
    conn.close()


def _kyc_off(monkeypatch: Any) -> None:
    monkeypatch.setattr(ps, "deposit_kyc_required", lambda *_a, **_k: False)


def test_integrity_error_on_quote_id_maps_to_quote_used(tmp_path: Path, monkeypatch: Any) -> None:
    conn = open_db(tmp_path / "ie.db")
    pid = str(ps.create_partner(conn, name="ie", is_admin=False, now_ms=1)["partner_id"])
    _kyc_off(monkeypatch)
    fxr = {
        "rate": "36",
        "base_rate": "36",
        "source": "env",
        "spread_bps": 0,
        "quote_id": "q-ie",
        "requoted": 0,
    }
    assert ps.create_request(conn, pid, "deposit", 10, amount=D("100"), source="portal", deposit_fx=fxr)["ok"]
    with transaction(conn):
        conn.execute("UPDATE partner_request SET status = 'cancelled'")
    # Skip the pre-check so only the unique index can stop the second use.
    monkeypatch.setattr(ps, "deposit_quote_used", lambda *_a, **_k: False)
    out = ps.create_request(conn, pid, "deposit", 20, amount=D("100"), source="portal", deposit_fx=fxr)
    assert out == {"ok": False, "reason": "quote_used"}
    assert conn.execute("SELECT COUNT(*) FROM partner_request").fetchone()[0] == 1
    conn.close()


def test_concurrent_requests_with_one_quote_id_only_one_wins(tmp_path: Path, monkeypatch: Any) -> None:
    path = tmp_path / "cc.db"
    conn = open_db(path)
    pids = [
        str(ps.create_partner(conn, name=f"c{i}", is_admin=False, now_ms=1)["partner_id"]) for i in range(2)
    ]
    conn.close()
    _kyc_off(monkeypatch)
    fxr = {
        "rate": "36",
        "base_rate": "36",
        "source": "env",
        "spread_bps": 0,
        "quote_id": "q-race",
        "requoted": 0,
    }
    barrier = threading.Barrier(2)
    results: list[dict[str, Any]] = []

    def run(pid: str) -> None:
        c = open_db(path)
        try:
            barrier.wait()
            results.append(
                ps.create_request(c, pid, "deposit", 10, amount=D("100"), source="portal", deposit_fx=fxr)
            )
        finally:
            c.close()

    threads = [threading.Thread(target=run, args=(p,)) for p in pids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(bool(r.get("ok")) for r in results) == [False, True]
    assert [r for r in results if not r.get("ok")] == [{"ok": False, "reason": "quote_used"}]


def _slip_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


def test_endpoint_maps_store_quote_used_to_409_and_removes_the_slip(
    client: TestClient, monkeypatch: Any
) -> None:
    _mock_ask(monkeypatch, "36.00")
    pid = _signup_approved(client, "race409@example.com")
    token = _gate(client)["quote_token"]
    assert _deposit(client, amount_thb="3600", extra={"quote_token": token}).status_code == 200
    _cancel_pending(pid)
    root = Path(os.environ["JARVISE_PARTNER_SLIP_DIR"])
    before = _slip_files(root)
    # Simulate the race: the endpoint pre-check and the store pre-check both miss.
    monkeypatch.setattr(ps, "deposit_quote_used", lambda *_a, **_k: False)
    resp = _deposit(client, amount_thb="3600", extra={"quote_token": token})
    assert resp.status_code == 409 and resp.json()["reason"] == "quote_used"
    assert _slip_files(root) == before


def test_slip_write_failure_creates_no_request_and_keeps_the_quote(
    client: TestClient, monkeypatch: Any, tmp_path: Path
) -> None:
    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, "slipfail@example.com")
    token = _gate(client)["quote_token"]
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    with monkeypatch.context() as m:
        m.setattr(portal_api, "_slip_root", lambda: blocker)
        resp = _deposit(client, amount_thb="3600", extra={"quote_token": token})
    assert resp.status_code == 503 and resp.json()["reason"] == "slip_store_failed"
    conn = _db()
    assert conn.execute("SELECT COUNT(*) FROM partner_request").fetchone()[0] == 0
    conn.close()
    retry = _deposit(client, amount_thb="3600", extra={"quote_token": token})
    assert retry.status_code == 200 and retry.json()["quote_revalidated"] is False


def test_refused_request_leaves_no_orphan_slip(client: TestClient, monkeypatch: Any) -> None:
    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, "orphan@example.com")
    assert _deposit(client, amount_thb="3600").status_code == 200
    root = Path(os.environ["JARVISE_PARTNER_SLIP_DIR"])
    before = _slip_files(root)
    assert len(before) == 1
    second = _deposit(client, amount_thb="3600")
    assert second.status_code == 400 and second.json()["reason"] == "request_pending"
    assert _slip_files(root) == before


def test_unreadable_web_key_keeps_card_and_deposit_working(
    client: TestClient, monkeypatch: Any, tmp_path: Path
) -> None:
    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, "nokey@example.com")
    token = _gate(client)["quote_token"]

    def broken() -> bytes:
        raise ValueError("bad_web_key")

    monkeypatch.setattr(auth, "_master_key", broken)
    me = client.get("/api/partner/me")
    assert me.status_code == 200
    gate = me.json()["deposit"]
    assert gate["quote_token"] is None and gate["thb_per_usdt"] == "36.00000000"
    resp = _deposit(client, amount_thb="3600", extra={"quote_token": token})
    assert resp.status_code == 200
    assert resp.json()["quote_revalidated"] is True and resp.json()["requote_reason"] == "invalid_or_expired"


def test_create_request_error_removes_the_slip_and_writes_nothing(
    client: TestClient, monkeypatch: Any
) -> None:
    import sqlite3

    _mock_ask(monkeypatch, "36.00")
    _signup_approved(client, "boom@example.com")
    root = Path(os.environ["JARVISE_PARTNER_SLIP_DIR"])
    before = _slip_files(root)

    def boom(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(ps, "create_request", boom)
    with pytest.raises(sqlite3.OperationalError):
        _deposit(client, amount_thb="3600")
    assert _slip_files(root) == before
    conn = _db()
    assert conn.execute("SELECT COUNT(*) FROM partner_request").fetchone()[0] == 0
    conn.close()
