"""Demo probe refusals and one opt-in order. MockTransport only."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import arm, connect
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.execute import DEMO_FAPI_BASE
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.probe import probe_limit_price, run_quick_demo_probe
from jarvise_assist.quick_live.repo import signed_payload_hash
from jarvise_exchange.binance_spot import BinanceAuth

pytestmark = pytest.mark.usefixtures("_no_socket")

TRADE_KEY = "trade-key-demo"
READ_KEY = "read-key-demo"
SECRET = "super-secret-value"
_INFO = {
    "rateLimits": [
        {"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 2400},
    ],
    "symbols": [
        {
            "symbol": "BTCUSDT",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        }
    ],
}


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _auth(key: str) -> BinanceAuth:
    return BinanceAuth(api_key=key, hmac_secret=SECRET)


def _armed(tmp_path: Path):
    conn = connect(tmp_path)
    arm(
        conn,
        venue="demo",
        label="demo-book",
        trade_key_fp=key_fingerprint("demo", TRADE_KEY),
        read_key_fp=key_fingerprint("demo", READ_KEY),
    )
    return conn


def _client(handler: object) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)  # type: ignore[arg-type]


def _run(conn, handler: object, **kwargs: object) -> tuple[dict[str, object], list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)  # type: ignore[operator]

    payload = run_quick_demo_probe(
        base_url=str(kwargs.get("base_url", DEMO_FAPI_BASE)),
        venue=str(kwargs.get("venue", "demo")),
        symbol=str(kwargs.get("symbol", "BTCUSDT")),
        order=bool(kwargs.get("order", False)),
        confirm=kwargs.get("confirm") if isinstance(kwargs.get("confirm"), str) else None,
        conn=conn,
        trade_auth=kwargs.get("trade_auth", _auth(TRADE_KEY)),  # type: ignore[arg-type]
        read_auth=kwargs.get("read_auth", _auth(READ_KEY)),  # type: ignore[arg-type]
        client=_client(wrapped),
        persist=kwargs.get("persist"),  # type: ignore[arg-type]
    )
    return payload, seen


def _reads(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/fapi/v1/time":
        return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
    if path == "/fapi/v1/exchangeInfo":
        return httpx.Response(200, json=_INFO)
    if path == "/fapi/v1/premiumIndex":
        return httpx.Response(200, json={"markPrice": "100", "symbol": "BTCUSDT"})
    if path == "/fapi/v3/balance":
        return httpx.Response(200, json=[{"asset": "USDT", "balance": "10", "availableBalance": "8"}])
    if path == "/fapi/v3/positionRisk":
        return httpx.Response(200, json=[{"symbol": "BTCUSDT", "positionAmt": "0", "positionSide": "BOTH"}])
    if request.method == "POST":
        return httpx.Response(200, json={"orderId": 9, "status": "NEW"})
    if request.method == "DELETE":
        return httpx.Response(200, json={"orderId": 9, "status": "CANCELED"})
    return httpx.Response(200, json=[])


def test_price_is_below_the_mark_on_the_tick() -> None:
    assert probe_limit_price(Decimal("100"), 20, Decimal("0.1")) == Decimal("80.0")
    assert probe_limit_price(Decimal("100"), 20, Decimal("0.3")) == Decimal("79.8")


def test_live_host_and_bad_venue_send_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    gates = {"n": 0}

    def gate(*_args: object, **_kwargs: object) -> None:
        gates["n"] += 1

    monkeypatch.setattr("jarvise_assist.quick_live.probe.gate_signed_write", gate)

    def explode(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("socket")

    live, seen = _run(conn, explode, base_url="https://fapi.binance.com")
    assert live["reason"] == "live_host"
    assert seen == []
    assert gates["n"] == 0
    slash, _seen = _run(conn, explode, base_url=DEMO_FAPI_BASE + "/")
    assert slash["reason"] == "live_host"
    other, _seen = _run(conn, explode, venue="live")
    assert other["reason"] == "venue"
    assert DEMO_FAPI_BASE == "https://demo-fapi.binance.com"


def test_fingerprint_confirm_and_readonly(tmp_path: Path) -> None:
    conn = _armed(tmp_path)

    def explode(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("socket")

    mismatch, seen = _run(conn, explode, trade_auth=_auth("other-trade-key"))
    assert mismatch["reason"] == "fingerprint"
    assert mismatch["trade_key_match"] is False
    assert seen == []
    missing, _seen = _run(conn, explode, order=True, confirm=None)
    assert missing["reason"] == "confirm"
    wrong, _seen = _run(conn, explode, order=True, confirm="quick-demo-probe:ETHUSDT")
    assert wrong["reason"] == "confirm"
    payload, calls = _run(conn, _reads)
    assert payload["ok"] is True
    assert payload["writes"] == 0
    assert calls
    assert {request.method for request in calls} == {"GET"}
    text = json.dumps(payload)
    assert TRADE_KEY not in text
    assert READ_KEY not in text
    assert SECRET not in text
    assert "signature=" not in text


def test_order_is_one_limit_then_cancel_and_persist_failure_sends_nothing(tmp_path: Path) -> None:
    conn = _armed(tmp_path)
    payload, calls = _run(conn, _reads, order=True, confirm="quick-demo-probe:BTCUSDT")
    assert payload["ok"] is True
    assert payload["writes"] == 2
    methods = [request.method for request in calls]
    assert methods.count("POST") == 1
    assert methods.count("DELETE") == 1
    post = next(request for request in calls if request.method == "POST")
    wire = post.url.raw_path.split(b"?", 1)[1]
    order = payload["probe_order"]
    assert isinstance(order, dict)
    assert order["payload_hash"] == signed_payload_hash(wire)
    assert b"timeInForce=GTX" in wire
    assert b"price=80" in wire
    assert b"signature=" not in json.dumps(payload).encode()
    text = json.dumps(payload)
    assert SECRET not in text
    assert TRADE_KEY not in text

    def refuse(_record: object) -> bool:
        return False

    def explode(_request: httpx.Request) -> httpx.Response:
        if _request.method in {"POST", "DELETE"}:
            raise AssertionError("write")
        return _reads(_request)

    failed, failed_calls = _run(
        conn,
        explode,
        order=True,
        confirm="quick-demo-probe:BTCUSDT",
        persist=refuse,
    )
    assert failed["ok"] is False
    assert failed["writes"] == 0
    assert not any(request.method == "POST" for request in failed_calls)


def test_cli_refuses_a_live_host_before_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BINANCE_TRADE_PRIVATE_KEY_PATH", str(tmp_path / "nope.pem"))

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("pem")

    monkeypatch.setattr("jarvise_exchange.binance_spot.load_private_key_pem", boom)
    result = CliRunner().invoke(
        app,
        [
            "assist",
            "quick-demo-probe",
            "--symbol",
            "BTCUSDT",
            "--base-url",
            "https://fapi.binance.com",
            "--db",
            str(tmp_path / "probe.db"),
        ],
    )
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert body["reason"] == "live_host"
    assert "signature=" not in result.stdout
    help_result = CliRunner().invoke(app, ["assist", "quick-demo-probe", "--help"])
    assert help_result.exit_code == 0
    assert "confirm" in help_result.stdout.lower() or "Confirm" in help_result.stdout
