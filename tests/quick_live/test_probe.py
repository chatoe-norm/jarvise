"""Demo probe refusals and one opt-in order. MockTransport only."""

from __future__ import annotations

import base64
import hashlib
import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import arm, connect
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.execute import DEMO_FAPI_BASE
from jarvise_assist.quick_live.client import algo_stop_pairs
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
                {"filterType": "PERCENT_PRICE", "multiplierUp": "1.1500", "multiplierDown": "0.8500"},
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
        evidence=bool(kwargs.get("evidence", False)),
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


# Not a real passphrase. Encryption password for the throwaway PEM only.
_TEST_PEM_PASSPHRASE = b"probe-pem-passphrase"
_TRADE_API = "probe-trade-api"
_READ_API = "probe-read-api"
_HMAC_SECRET = "probe-hmac-secret"
_KEY_SIDES = ("read", "trade")
_BINANCE_ENV = (
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "BINANCE_API_PRIVATE_KEY_PATH",
    "BINANCE_API_PRIVATE_KEY_PASSPHRASE",
    "BINANCE_TRADE_API_KEY",
    "BINANCE_TRADE_API_SECRET",
    "BINANCE_TRADE_PRIVATE_KEY_PATH",
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _reset_binance(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _BINANCE_ENV:
        monkeypatch.delenv(name, raising=False)


def _credential_names(side: str) -> tuple[str, str, str]:
    if side == "trade":
        return ("BINANCE_TRADE_API_KEY", "BINANCE_TRADE_API_SECRET", "BINANCE_TRADE_PRIVATE_KEY_PATH")
    if side == "read":
        return ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCE_API_PRIVATE_KEY_PATH")
    raise AssertionError(side)


def _use_hmac(monkeypatch: pytest.MonkeyPatch, side: str, api_key: str, secret: str) -> None:
    key_name, secret_name, pem_name = _credential_names(side)
    monkeypatch.setenv(key_name, api_key)
    monkeypatch.setenv(secret_name, secret)
    monkeypatch.delenv(pem_name, raising=False)


def _use_pem(monkeypatch: pytest.MonkeyPatch, side: str, api_key: str, pem: str) -> None:
    key_name, secret_name, pem_name = _credential_names(side)
    monkeypatch.setenv(key_name, api_key)
    monkeypatch.setenv(pem_name, pem)
    monkeypatch.delenv(secret_name, raising=False)


def _demo_db(tmp_path: Path) -> Path:
    conn = connect(tmp_path)
    try:
        arm(
            conn,
            venue="demo",
            label="demo-book",
            trade_key_fp=key_fingerprint("demo", _TRADE_API),
            read_key_fp=key_fingerprint("demo", _READ_API),
        )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return tmp_path / "quick.db"


def _stub_open(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    opened = {"n": 0}

    def _open(_settings: object) -> httpx.Client:
        opened["n"] += 1
        return httpx.Client(
            transport=httpx.MockTransport(_reads),
            trust_env=False,
            follow_redirects=False,
        )

    monkeypatch.setattr("jarvise_assist.quick_live.probe.open_quick_client", _open)
    return opened


def _probe_args(db: Path) -> list[str]:
    return ["assist", "quick-demo-probe", "--symbol", "BTCUSDT", "--db", str(db)]


def _visible(result: object) -> str:
    stdout = getattr(result, "stdout", "") or ""
    stderr = getattr(result, "stderr", "") or ""
    return stdout + stderr


def _arm_one_bad_pem(monkeypatch: pytest.MonkeyPatch, side: str, pem: Path) -> None:
    _reset_binance(monkeypatch)
    if side == "trade":
        _use_pem(monkeypatch, "trade", _TRADE_API, str(pem))
        _use_hmac(monkeypatch, "read", _READ_API, _HMAC_SECRET)
        return
    _use_hmac(monkeypatch, "trade", _TRADE_API, _HMAC_SECRET)
    _use_pem(monkeypatch, "read", _READ_API, str(pem))


def _assert_keys_json(
    result: object, db: Path, digest: str, opened: dict[str, int], banned: tuple[str, ...]
) -> None:
    exception = getattr(result, "exception", None)
    assert exception is None or isinstance(exception, SystemExit)
    assert getattr(result, "exit_code", None) == 2
    body = json.loads(getattr(result, "stdout", ""))
    assert body["ok"] is False
    assert body["reason"] == "keys"
    assert body["reason_th"] == "ยังไม่มีคีย์ — ไม่ได้ส่งคำสั่ง"
    assert body["writes"] == 0
    assert body["symbol"] == "BTCUSDT"
    assert opened["n"] == 0
    assert _sha(db) == digest
    visible = _visible(result)
    for token in banned:
        assert token not in visible


def _expect_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    side: str,
    pem: Path,
    passphrase: str | None = None,
    extra_banned: tuple[str, ...] = (),
) -> None:
    db = _demo_db(tmp_path)
    digest = _sha(db)
    _arm_one_bad_pem(monkeypatch, side, pem)
    if passphrase is None:
        monkeypatch.delenv("BINANCE_API_PRIVATE_KEY_PASSPHRASE", raising=False)
    else:
        monkeypatch.setenv("BINANCE_API_PRIVATE_KEY_PASSPHRASE", passphrase)
    opened = _stub_open(monkeypatch)
    result = CliRunner().invoke(app, _probe_args(db))
    banned = (
        "Traceback",
        "TypeError",
        "ValueError",
        "UnsupportedAlgorithm",
        "OSError",
        "FileNotFoundError",
        "IsADirectoryError",
        "MalformedFraming",
        "cryptography",
        "Password was not given",
        "Incorrect password",
        "Unsupported private key",
        "PRIVATE KEY",
        "No such file",
        "Is a directory",
        str(pem),
        _TRADE_API,
        _READ_API,
        _HMAC_SECRET,
        _TEST_PEM_PASSPHRASE.decode("ascii"),
        *extra_banned,
    )
    if passphrase is not None:
        banned = (*banned, passphrase)
    _assert_keys_json(result, db, digest, opened, banned)


def _write_unencrypted_pkcs8(path: Path, key: PrivateKeyTypes) -> None:
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )


def _write_encrypted_ed25519_pem(path: Path) -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.BestAvailableEncryption(_TEST_PEM_PASSPHRASE),
        )
    )


def _write_unsupported_algorithm_pem(path: Path) -> None:
    """PKCS#8 with OID 1.2.3.4.5. This backend raises UnsupportedAlgorithm."""
    der = bytes.fromhex("3011020100300606042a030405040401020304")
    body = base64.encodebytes(der)
    path.write_bytes(b"-----BEGIN PRIVATE KEY-----\n" + body + b"-----END PRIVATE KEY-----\n")


@pytest.mark.parametrize("side", _KEY_SIDES)
@pytest.mark.parametrize("wrong_passphrase", [None, "probe-wrong-passphrase"])
def test_cli_encrypted_pem_is_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    side: str,
    wrong_passphrase: str | None,
) -> None:
    pem = tmp_path / "encrypted.pem"
    _write_encrypted_ed25519_pem(pem)
    with pytest.raises(TypeError):
        serialization.load_pem_private_key(pem.read_bytes(), password=None)
    _expect_keys(tmp_path, monkeypatch, side=side, pem=pem, passphrase=wrong_passphrase)


@pytest.mark.parametrize("side", _KEY_SIDES)
def test_cli_missing_pem_is_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str) -> None:
    pem = tmp_path / "missing.pem"
    assert not pem.exists()
    with pytest.raises(OSError):
        pem.read_bytes()
    _expect_keys(tmp_path, monkeypatch, side=side, pem=pem)


@pytest.mark.parametrize("side", _KEY_SIDES)
def test_cli_malformed_pem_is_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str) -> None:
    pem = tmp_path / "bad.pem"
    pem.write_text("not-a-private-key\n", encoding="utf-8")
    with pytest.raises(ValueError):
        serialization.load_pem_private_key(pem.read_bytes(), password=None)
    _expect_keys(tmp_path, monkeypatch, side=side, pem=pem, extra_banned=("not-a-private-key",))


@pytest.mark.parametrize("side", _KEY_SIDES)
def test_cli_unsupported_algorithm_pem_is_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    pem = tmp_path / "unsupported.pem"
    _write_unsupported_algorithm_pem(pem)
    with pytest.raises(UnsupportedAlgorithm):
        serialization.load_pem_private_key(pem.read_bytes(), password=None)
    _expect_keys(
        tmp_path,
        monkeypatch,
        side=side,
        pem=pem,
        extra_banned=("1.2.3.4.5", "Unknown key type"),
    )


@pytest.mark.parametrize("side", _KEY_SIDES)
def test_cli_pem_directory_is_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str) -> None:
    pem = tmp_path / "pem-dir"
    pem.mkdir()
    with pytest.raises(OSError):
        pem.read_bytes()
    _expect_keys(tmp_path, monkeypatch, side=side, pem=pem)


def _throwaway_unsupported_key(kind: str) -> PrivateKeyTypes:
    if kind == "ec":
        return ec.generate_private_key(ec.SECP256R1())
    if kind == "dsa":
        return dsa.generate_private_key(key_size=2048)
    if kind == "ed448":
        return ed448.Ed448PrivateKey.generate()
    raise AssertionError(kind)


@pytest.mark.parametrize("side", _KEY_SIDES)
@pytest.mark.parametrize(
    ("kind", "loaded_name"),
    [("ec", "ECPrivateKey"), ("dsa", "DSAPrivateKey"), ("ed448", "Ed448PrivateKey")],
)
def test_cli_unsupported_signing_key_is_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    side: str,
    kind: str,
    loaded_name: str,
) -> None:
    pem = tmp_path / f"{kind}.pem"
    _write_unencrypted_pkcs8(pem, _throwaway_unsupported_key(kind))
    loaded = serialization.load_pem_private_key(pem.read_bytes(), password=None)
    assert type(loaded).__name__ == loaded_name
    _expect_keys(tmp_path, monkeypatch, side=side, pem=pem, extra_banned=(loaded_name,))


def test_cli_missing_credentials_stay_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _demo_db(tmp_path)
    digest = _sha(db)
    _reset_binance(monkeypatch)
    opened = _stub_open(monkeypatch)
    result = CliRunner().invoke(app, _probe_args(db))
    _assert_keys_json(result, db, digest, opened, ("Traceback", _TRADE_API, _READ_API, _HMAC_SECRET))


def _assert_not_keys(
    result: object, db: Path, digest: str, opened: dict[str, int], banned: tuple[str, ...]
) -> None:
    exception = getattr(result, "exception", None)
    assert exception is None or isinstance(exception, SystemExit)
    assert getattr(result, "exit_code", None) == 0
    body = json.loads(getattr(result, "stdout", ""))
    assert body["ok"] is True
    assert body.get("reason") != "keys"
    assert body["writes"] == 0
    assert body["trade_key_match"] is True
    assert body["read_key_match"] is True
    assert opened["n"] == 1
    assert _sha(db) == digest
    visible = _visible(result)
    assert "Traceback" not in visible
    assert "signature=" not in visible
    for token in banned:
        assert token not in visible


def test_cli_ed25519_pem_is_not_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trade_pem = tmp_path / "trade-ed25519.pem"
    read_pem = tmp_path / "read-ed25519.pem"
    _write_unencrypted_pkcs8(trade_pem, ed25519.Ed25519PrivateKey.generate())
    _write_unencrypted_pkcs8(read_pem, ed25519.Ed25519PrivateKey.generate())
    db = _demo_db(tmp_path)
    digest = _sha(db)
    _reset_binance(monkeypatch)
    _use_pem(monkeypatch, "trade", _TRADE_API, str(trade_pem))
    _use_pem(monkeypatch, "read", _READ_API, str(read_pem))
    opened = _stub_open(monkeypatch)
    result = CliRunner().invoke(app, _probe_args(db))
    _assert_not_keys(
        result,
        db,
        digest,
        opened,
        (str(trade_pem), str(read_pem), _TRADE_API, _READ_API, _HMAC_SECRET, "PRIVATE KEY"),
    )


def test_cli_hmac_secret_is_not_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _demo_db(tmp_path)
    digest = _sha(db)
    _reset_binance(monkeypatch)
    _use_hmac(monkeypatch, "trade", _TRADE_API, _HMAC_SECRET)
    _use_hmac(monkeypatch, "read", _READ_API, _HMAC_SECRET + "-read")
    opened = _stub_open(monkeypatch)
    result = CliRunner().invoke(app, _probe_args(db))
    _assert_not_keys(
        result,
        db,
        digest,
        opened,
        (_TRADE_API, _READ_API, _HMAC_SECRET, "PRIVATE KEY"),
    )


_SERVER_MS = 1_700_000_000_000


def _params(request: httpx.Request) -> dict[str, str]:
    return {key: value for key, value in request.url.params.multi_items()}


def _evidence_handler(
    request: httpx.Request,
    *,
    d2: str = "accept",
    d3_short: str = "reject",
    d4: str = "band",
    cleanup_fail: bool = False,
    writes: list[tuple[str, str, str]] | None = None,
    d1_lookup: str = "found",
    d1_fail_http: int = 400,
    d1_fail_code: int = -2013,
    d1_delete: str = "accept",
    d1_after: str = "canceled",
    state: dict[str, object] | None = None,
) -> httpx.Response:
    path = request.url.path
    query = _params(request)
    if state is not None:
        if request.method == "POST" and path == "/fapi/v1/algoOrder":
            posts = int(state.get("algo_posts", 0)) + 1
            state["algo_posts"] = posts
            if posts == 2:
                state["d1_cid"] = query.get("clientAlgoId", "")
        if request.method == "DELETE" and path == "/fapi/v1/algoOrder":
            state["algo_deletes"] = int(state.get("algo_deletes", 0)) + 1
    if path == "/fapi/v1/time":
        return httpx.Response(200, json={"serverTime": _SERVER_MS})
    if path == "/fapi/v1/exchangeInfo":
        return httpx.Response(200, json=_INFO)
    if path == "/fapi/v1/premiumIndex":
        return httpx.Response(200, json={"markPrice": "100", "symbol": "BTCUSDT"})
    if path == "/fapi/v3/balance":
        return httpx.Response(200, json=[{"asset": "USDT", "balance": "10", "availableBalance": "8"}])
    if path == "/fapi/v3/positionRisk":
        if cleanup_fail and writes is not None and any(item[0] == "DELETE" for item in writes):
            return httpx.Response(500, json={"code": -1000, "msg": "read failed"})
        return httpx.Response(200, json=[{"symbol": "BTCUSDT", "positionAmt": "0", "positionSide": "BOTH"}])
    if request.method == "GET" and path in {"/fapi/v1/openOrders", "/fapi/v1/openAlgoOrders"}:
        return httpx.Response(200, json=[])
    if request.method == "GET" and path == "/fapi/v1/algoOrder":
        cid = query.get("clientAlgoId", "")
        lookup = (
            d1_lookup != "found"
            and state is not None
            and state.get("algo_posts", 0) >= 2
            and state.get("algo_deletes", 0) == 0
        )
        if lookup:
            seen = int(state.get("d1_gets", 0)) + 1
            state["d1_gets"] = seen
            if d1_lookup == "mismatch":
                return httpx.Response(
                    200, json={"algoId": 11, "clientAlgoId": "other-cid", "algoStatus": "NEW"}
                )
            miss = d1_lookup == "miss" or (d1_lookup == "miss_once" and seen == 1) or d1_lookup == "fail"
            if miss:
                status = 400 if d1_lookup != "fail" else d1_fail_http
                code = -2013 if d1_lookup != "fail" else d1_fail_code
                return httpx.Response(status, json={"code": code, "msg": "Order does not exist."})
        if (
            state is not None
            and int(state.get("algo_deletes", 0)) >= 1
            and isinstance(state.get("d1_cid"), str)
            and cid == state["d1_cid"]
        ):
            seen_after = int(state.get("d1_after_gets", 0)) + 1
            state["d1_after_gets"] = seen_after
            if d1_after == "mismatch":
                return httpx.Response(
                    200,
                    json={
                        "algoId": 11,
                        "clientAlgoId": "other-cid",
                        "algoStatus": "CANCELED",
                        "symbol": "BTCUSDT",
                    },
                )
            if d1_after == "miss":
                return httpx.Response(400, json={"code": -2013, "msg": "Order does not exist."})
            status_after = "NEW"
            if d1_after == "canceled" or (d1_after == "new_then_canceled" and seen_after > 1):
                status_after = "CANCELED"
            return httpx.Response(
                200,
                json={
                    "algoId": 11,
                    "clientAlgoId": cid,
                    "algoStatus": status_after,
                    "symbol": "BTCUSDT",
                },
            )
        if state is not None and int(state.get("algo_deletes", 0)) >= 1:
            return httpx.Response(
                200,
                json={"algoId": 11, "clientAlgoId": cid, "algoStatus": "NEW", "symbol": "BTCUSDT"},
            )
        return httpx.Response(200, json={"algoId": 11, "clientAlgoId": cid, "algoStatus": "NEW"})
    if request.method == "GET" and path == "/fapi/v1/order":
        return httpx.Response(400, json={"code": -2013, "msg": "Order does not exist."})
    stamp = int(query.get("timestamp") or "0")
    stale = stamp < _SERVER_MS - 3_000
    cid = query.get("newClientOrderId") or query.get("clientAlgoId") or query.get("origClientOrderId") or ""
    if writes is not None and request.method in {"POST", "DELETE"}:
        writes.append((request.method, path, cid))
    if request.method == "DELETE":
        if (
            path == "/fapi/v1/algoOrder"
            and d1_delete != "accept"
            and state is not None
            and int(state.get("algo_posts", 0)) >= 2
            and int(state.get("d1_deletes", 0)) == 0
        ):
            state["d1_deletes"] = 1
            if d1_delete == "timeout":
                raise httpx.ReadTimeout("d1")
            code = -2011 if d1_delete == "2011" else -1021
            return httpx.Response(400, json={"code": code, "msg": "Cancel rejected."})
        if path == "/fapi/v1/algoOrder" and state is not None and int(state.get("algo_posts", 0)) >= 2:
            state["d1_deletes"] = int(state.get("d1_deletes", 0)) + 1
            return httpx.Response(
                200, json={"algoId": 11, "clientAlgoId": cid, "code": "200", "msg": "success"}
            )
        return httpx.Response(200, json={"status": "CANCELED", "clientOrderId": cid, "clientAlgoId": cid})
    if request.method != "POST":
        return httpx.Response(200, json=[])
    if stale:
        return httpx.Response(
            400, json={"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}
        )
    if path == "/fapi/v1/algoOrder":
        if d2 == "timeout":
            raise httpx.TimeoutException("d2")
        if d2 == "reject":
            return httpx.Response(400, json={"code": -2021, "msg": "Order would immediately trigger."})
        return httpx.Response(200, json={"algoId": 11, "clientAlgoId": cid, "algoStatus": "NEW"})
    tif = query.get("timeInForce", "")
    if tif == "GTD":
        lead = int(query.get("goodTillDate") or "0") - _SERVER_MS
        if lead <= 600_000:
            if d3_short == "accept":
                return httpx.Response(200, json={"orderId": 21, "clientOrderId": cid, "status": "NEW"})
            if d3_short == "timeout":
                raise httpx.TimeoutException("d3")
            if d3_short == "503":
                return httpx.Response(503, json={"code": -1001, "msg": "Internal error."})
            if d3_short == "margin":
                return httpx.Response(400, json={"code": -2019, "msg": "Margin is insufficient."})
            return httpx.Response(400, json={"code": -5040, "msg": "goodTillDate"})
        return httpx.Response(200, json={"orderId": 22, "clientOrderId": cid, "status": "NEW"})
    price = Decimal(query.get("price") or "0")
    if tif == "GTX" and price > Decimal("100"):
        if d4 == "post":
            return httpx.Response(400, json={"code": -5022, "msg": "Post Only order will be rejected."})
        return httpx.Response(
            400, json={"code": -4016, "msg": "Price is higher than mark price multiplier cap."}
        )
    return httpx.Response(200, json={"orderId": 9, "clientOrderId": cid, "status": "NEW"})


def _blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvise_assist.quick_live.probe_evidence.effective_window_state", lambda: "blocked")
    monkeypatch.setattr("jarvise_assist.venue_window.effective_window_state", lambda: "blocked")


def test_evidence_refusals_send_no_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    writes: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes)

    live, seen = _run(
        conn, handler, base_url="https://fapi.binance.com", evidence=True, confirm="quick-demo-probe:BTCUSDT"
    )
    assert live["reason"] == "live_host"
    assert writes == []
    mismatch, _seen = _run(
        conn, handler, trade_auth=_auth("other-trade-key"), evidence=True, confirm="quick-demo-probe:BTCUSDT"
    )
    assert mismatch["reason"] == "fingerprint"
    missing, _seen = _run(conn, handler, evidence=True, confirm=None)
    assert missing["reason"] == "confirm"
    closed, _seen = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    assert closed["reason"] == "window"
    assert writes == []

    def open_pos(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v3/positionRisk":
            return httpx.Response(
                200, json=[{"symbol": "BTCUSDT", "positionAmt": "1", "positionSide": "BOTH"}]
            )
        return handler(request)

    _blocked(monkeypatch)
    busy, _seen = _run(conn, open_pos, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    assert busy["reason"] == "not_flat"
    assert writes == []
    assert seen == []


def _record_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(
        "jarvise_assist.quick_live.probe_evidence._sleep",
        lambda seconds: sleeps.append(seconds),
    )
    return sleeps


def _d1_rows(payload: dict[str, object], method: str) -> list[dict[str, object]]:
    requests = payload["requests"]
    assert isinstance(requests, list)
    return [
        row
        for row in requests
        if isinstance(row, dict) and row.get("check") == "D-1" and row.get("method") == method
    ]


def _d1_after_gets(payload: dict[str, object]) -> list[dict[str, object]]:
    requests = payload["requests"]
    assert isinstance(requests, list)
    seen_delete = False
    rows: list[dict[str, object]] = []
    for row in requests:
        if not isinstance(row, dict) or row.get("check") != "D-1":
            continue
        if row.get("method") == "DELETE":
            seen_delete = True
            continue
        if seen_delete and row.get("method") == "GET":
            rows.append(row)
    return rows


def _assert_d1_cleanup(payload: dict[str, object]) -> None:
    cleanup = payload["cleanup"]
    assert isinstance(cleanup, dict)
    assert cleanup["ok"] is True
    assert len(_d1_rows(payload, "DELETE")) == 1


def test_evidence_happy_path_order_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, state=state)

    payload, calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    assert payload["ok"] is True, payload
    assert payload["checks"] == {"D-5": "pass", "D-1": "pass", "D-2": "pass", "D-3": "pass", "D-4": "pass"}
    assert sleeps == []
    deletes = _d1_rows(payload, "DELETE")
    assert len(deletes) == 1
    delete_body = deletes[0].get("body")
    assert isinstance(delete_body, dict)
    assert delete_body.get("code") == "200"
    assert delete_body.get("msg") == "success"
    assert len(_d1_rows(payload, "GET")) == 2
    posts = [(method, path) for method, path, _cid in writes if method == "POST"]
    assert posts == [
        ("POST", "/fapi/v1/order"),
        ("POST", "/fapi/v1/algoOrder"),
        ("POST", "/fapi/v1/algoOrder"),
        ("POST", "/fapi/v1/order"),
        ("POST", "/fapi/v1/order"),
        ("POST", "/fapi/v1/order"),
    ]
    cleanup = payload["cleanup"]
    assert isinstance(cleanup, dict)
    assert cleanup["ok"] is True
    assert cleanup["positions"] == 0
    assert cleanup["open_orders"] == 0
    assert cleanup["open_algo_orders"] == 0
    text = json.dumps(payload)
    assert TRADE_KEY not in text
    assert READ_KEY not in text
    assert SECRET not in text
    assert "signature=" not in text
    d5 = [row for row in payload["requests"] if isinstance(row, dict) and row.get("check") == "D-5"]
    assert [row["code"] for row in d5] == [-1021, -1021]
    d5_posts = [request for request in calls if request.method == "POST"][:2]
    after_first = calls.index(d5_posts[0])
    between = calls[after_first + 1 : calls.index(d5_posts[1])]
    assert all(request.method != "GET" or request.url.path == "/fapi/v1/time" for request in between)


def test_evidence_reject_and_inconclusive_verdicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    writes: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, d2="reject", d3_short="accept", d4="post", writes=writes)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-2"] == "fail"
    assert checks["D-1"] == "inconclusive"
    assert checks["D-3"] == "fail"
    assert checks["D-4"] == "inconclusive"
    deletes = [item for item in writes if item[0] == "DELETE"]
    assert deletes
    cleanup = payload["cleanup"]
    assert isinstance(cleanup, dict) and cleanup["ok"] is True


@pytest.mark.parametrize("d3_short", ["timeout", "503", "margin"])
def test_evidence_d3_short_unknown_is_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, d3_short: str
) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, d3_short=d3_short, writes=writes, state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-3"] == "inconclusive"
    requests = payload["requests"]
    assert isinstance(requests, list)
    d3_posts = [
        row
        for row in requests
        if isinstance(row, dict) and row.get("check") == "D-3" and row.get("method") == "POST"
    ]
    assert len(d3_posts) == 2
    short_cid = d3_posts[0]["client_id"]
    assert isinstance(short_cid, str)
    assert [item for item in writes if item[0] == "POST" and item[2] == short_cid] == [
        ("POST", "/fapi/v1/order", short_cid)
    ]
    deletes = [item for item in writes if item[0] == "DELETE"]
    assert deletes
    cleanup = payload["cleanup"]
    assert isinstance(cleanup, dict) and cleanup["ok"] is True


def test_evidence_d2_timeout_does_not_resend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, d2="timeout", writes=writes, state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    algo_posts = [item for item in writes if item[0] == "POST" and item[1] == "/fapi/v1/algoOrder"]
    assert len(algo_posts) == 2
    cleanup = payload["cleanup"]
    assert isinstance(cleanup, dict)
    assert payload["ok"] is True
    assert cleanup["ok"] is True


def test_evidence_d1_reread_after_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_lookup="miss_once", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks == {"D-5": "pass", "D-1": "pass", "D-2": "pass", "D-3": "pass", "D-4": "pass"}
    gets = _d1_rows(payload, "GET")
    assert [(row["http_status"], row["code"], row.get("category")) for row in gets] == [
        (400, -2013, "READ_FAIL_CLOSED"),
        (200, None, None),
        (200, None, None),
    ]
    assert sleeps == [1.0]
    algo_posts = [item for item in writes if item[0] == "POST" and item[1] == "/fapi/v1/algoOrder"]
    assert len(algo_posts) == 2
    _assert_d1_cleanup(payload)


def test_evidence_d1_not_found_exhausts_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_lookup="miss", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "fail"
    assert len(_d1_rows(payload, "GET")) == 3
    assert sleeps == [1.0, 1.0]
    _assert_d1_cleanup(payload)


@pytest.mark.parametrize(
    ("http_status", "code", "category"), [(500, -1000, "READ_FAIL_CLOSED"), (400, -1021, "CLOCK")]
)
def test_evidence_d1_other_read_error_does_not_reread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    http_status: int,
    code: int,
    category: str,
) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(
            request,
            writes=writes,
            d1_lookup="fail",
            d1_fail_http=http_status,
            d1_fail_code=code,
            state=state,
        )

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "fail"
    gets = _d1_rows(payload, "GET")
    assert len(gets) == 1
    assert gets[0]["http_status"] == http_status
    assert gets[0]["code"] == code
    assert gets[0].get("category") == category
    assert sleeps == []
    _assert_d1_cleanup(payload)


def test_evidence_d1_mismatched_client_algo_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_lookup="mismatch", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "fail"
    gets = _d1_rows(payload, "GET")
    assert len(gets) == 1
    assert gets[0]["http_status"] == 200
    assert sleeps == []
    _assert_d1_cleanup(payload)
    requests = payload["requests"]
    assert isinstance(requests, list)
    write_rows = [
        row for row in requests if isinstance(row, dict) and row.get("method") in {"POST", "DELETE"}
    ]
    assert write_rows
    assert all("category" in row for row in write_rows)


def test_evidence_d1_post_cancel_canceled_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_after="canceled", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "pass"
    deletes = _d1_rows(payload, "DELETE")
    assert len(deletes) == 1
    delete_body = deletes[0].get("body")
    assert isinstance(delete_body, dict)
    assert delete_body.get("algoId") == 11
    assert delete_body.get("code") == "200"
    assert delete_body.get("msg") == "success"
    assert "status" not in delete_body
    assert "algoStatus" not in delete_body
    after = _d1_after_gets(payload)
    assert len(after) == 1
    assert after[0]["http_status"] == 200
    body = after[0]["body"]
    assert isinstance(body, dict)
    assert body.get("algoStatus") == "CANCELED"
    assert body.get("symbol") == "BTCUSDT"
    assert sleeps == []
    _assert_d1_cleanup(payload)


def test_evidence_d1_post_cancel_new_then_canceled_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_after="new_then_canceled", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "pass"
    after = _d1_after_gets(payload)
    statuses = []
    for row in after:
        body = row.get("body")
        statuses.append(body.get("algoStatus") if isinstance(body, dict) else None)
    assert statuses == ["NEW", "CANCELED"]
    assert sleeps == [1.0]
    _assert_d1_cleanup(payload)


def test_evidence_d1_post_cancel_new_exhausts_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_after="new", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "fail"
    deletes = _d1_rows(payload, "DELETE")
    assert len(deletes) == 1
    delete_body = deletes[0].get("body")
    assert isinstance(delete_body, dict)
    assert delete_body.get("code") == "200"
    assert delete_body.get("msg") == "success"
    after = _d1_after_gets(payload)
    assert len(after) == 3
    statuses = []
    for row in after:
        body = row.get("body")
        statuses.append(body.get("algoStatus") if isinstance(body, dict) else None)
        assert isinstance(body, dict)
        assert body.get("symbol") == "BTCUSDT"
    assert statuses == ["NEW", "NEW", "NEW"]
    assert sleeps == [1.0, 1.0]
    _assert_d1_cleanup(payload)


def test_evidence_d1_post_cancel_not_found_exhausts_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_after="miss", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "fail"
    after = _d1_after_gets(payload)
    assert [(row["http_status"], row["code"]) for row in after] == [(400, -2013), (400, -2013), (400, -2013)]
    assert sleeps == [1.0, 1.0]
    _assert_d1_cleanup(payload)


def test_evidence_d1_post_cancel_mismatched_client_algo_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    sleeps = _record_sleeps(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_after="mismatch", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "fail"
    after = _d1_after_gets(payload)
    assert len(after) == 1
    body = after[0]["body"]
    assert isinstance(body, dict)
    assert body.get("clientAlgoId") == "other-cid"
    assert sleeps == []
    _assert_d1_cleanup(payload)


@pytest.mark.parametrize("d1_delete", ["2011", "1021", "timeout"])
def test_evidence_d1_failed_delete_follow_up_new_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, d1_delete: str
) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, writes=writes, d1_delete=d1_delete, d1_after="new", state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "fail"
    _assert_d1_cleanup(payload)


@pytest.mark.parametrize("d1_delete", ["2011", "1021", "timeout"])
def test_evidence_d1_failed_delete_keeps_original_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, d1_delete: str
) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(
            request, writes=writes, d1_delete=d1_delete, d1_after="canceled", state=state
        )

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    checks = payload["checks"]
    assert isinstance(checks, dict)
    assert checks["D-1"] == "fail"
    deletes = _d1_rows(payload, "DELETE")
    assert len(deletes) == 1
    assert _d1_after_gets(payload) == []
    if d1_delete == "timeout":
        assert deletes[0]["http_status"] is None
        assert deletes[0]["category"] == "UNKNOWN"
    else:
        assert deletes[0]["code"] == (-2011 if d1_delete == "2011" else -1021)
    _assert_d1_cleanup(payload)


def test_evidence_cleanup_read_fail_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    _blocked(monkeypatch)
    writes: list[tuple[str, str, str]] = []
    state: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        return _evidence_handler(request, cleanup_fail=True, writes=writes, state=state)

    payload, _calls = _run(conn, handler, evidence=True, confirm="quick-demo-probe:BTCUSDT")
    assert payload["ok"] is False
    assert "เว็บเดโม" in str(payload.get("reason_th"))


def test_algo_stop_pairs_match_adapter_fields() -> None:
    assert algo_stop_pairs(
        symbol="btcusdt",
        side="sell",
        qty=Decimal("0.001"),
        trigger=Decimal("80.0"),
        order_type="STOP_MARKET",
        client_id="qdpBTCUSDTa1",
    ) == [
        ("algoType", "CONDITIONAL"),
        ("symbol", "BTCUSDT"),
        ("side", "SELL"),
        ("positionSide", "BOTH"),
        ("type", "STOP_MARKET"),
        ("triggerPrice", "80"),
        ("quantity", "0.001"),
        ("reduceOnly", "true"),
        ("workingType", "MARK_PRICE"),
        ("clientAlgoId", "qdpBTCUSDTa1"),
    ]
