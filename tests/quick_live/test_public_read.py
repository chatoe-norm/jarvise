"""Unsigned public reads. No socket."""

from __future__ import annotations

from urllib.parse import parse_qsl

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import Clock, connect

from jarvise_assist.quick_live.errors import READ_FAIL_CLOSED
from jarvise_assist.quick_live.transport import (
    _PUBLIC_READ_PATHS,
    DEMO_FAPI_BASE,
    QuickReadError,
    QuickTransport,
)
from jarvise_exchange.binance_spot import BinanceAuth

pytestmark = pytest.mark.usefixtures("_no_socket")

_SEEN: list[str] = []


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _note(request: httpx.Request) -> None:
    assert request.method == "GET"
    _SEEN.append(request.url.path)


def _timeout_of(request: httpx.Request) -> float | None:
    raw = request.extensions.get("timeout")
    if raw is None:
        return None
    read = getattr(raw, "read", None)
    if read is not None:
        return float(read)
    if isinstance(raw, dict) and raw.get("read") is not None:
        return float(raw["read"])
    return None


def _transport(
    tmp_path,
    handler,
    *,
    conn=None,
) -> QuickTransport:
    clock = Clock(1_700_000_000_000, 0)
    return QuickTransport(
        base_url=DEMO_FAPI_BASE,
        client=httpx.Client(transport=httpx.MockTransport(handler), trust_env=False),
        venue="demo",
        conn=connect(tmp_path) if conn is None else conn,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )


def test_public_allow_list_is_exact() -> None:
    assert _PUBLIC_READ_PATHS == {
        "/fapi/v1/klines",
        "/fapi/v1/ticker/bookTicker",
        "/fapi/v1/ticker/price",
        "/fapi/v1/premiumIndex",
        "/fapi/v1/time",
        "/fapi/v1/exchangeInfo",
    }


def test_public_read_is_unsigned_and_sorted(tmp_path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        _note(request)
        seen.append(request)
        return httpx.Response(200, json={"price": "1"})

    transport = _transport(tmp_path, handler)
    body = transport.public_read(
        "/fapi/v1/ticker/price",
        (("symbol", "BTCUSDT"), ("b", "2"), ("a", "1")),
    )
    assert body == {"price": "1"}
    request = seen[0]
    assert request.url.path == "/fapi/v1/ticker/price"
    assert "x-mbx-apikey" not in {key.lower() for key in request.headers}
    raw = request.url.query
    query = raw.decode() if isinstance(raw, bytes) else str(raw)
    assert "signature" not in query
    assert "timestamp" not in query
    assert parse_qsl(query) == [("a", "1"), ("b", "2"), ("symbol", "BTCUSDT")]


def test_public_read_refuses_other_paths_before_io(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        _note(request)
        raise AssertionError("io")

    transport = _transport(tmp_path, handler, conn=None)
    before = len(_SEEN)
    with pytest.raises(QuickReadError) as raised:
        transport.public_read("/fapi/v1/order")
    assert raised.value.category == READ_FAIL_CLOSED
    assert len(_SEEN) == before


def test_public_read_forwards_timeout_and_429_holds(tmp_path) -> None:
    calls: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        _note(request)
        calls.append(_timeout_of(request))
        if len(calls) == 1:
            return httpx.Response(
                429,
                json={"code": -1003, "msg": "Too many requests"},
                headers={"Retry-After": "2", "X-MBX-USED-WEIGHT-1M": "8"},
            )
        return httpx.Response(200, json={"price": "1"})

    transport = _transport(tmp_path, handler)
    with pytest.raises(QuickReadError):
        transport.public_read("/fapi/v1/ticker/price", timeout_s=4)
    assert calls == [4.0]
    with pytest.raises(QuickReadError):
        transport.public_read("/fapi/v1/ticker/price", timeout_s=4)
    assert calls == [4.0]


def test_signed_read_timeout_overrides_one_call(tmp_path) -> None:
    seen: list[tuple[str, float | None, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        _note(request)
        raw = request.url.query
        query = raw.decode() if isinstance(raw, bytes) else str(raw)
        seen.append((request.url.path, _timeout_of(request), query))
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        return httpx.Response(200, json=[])

    transport = _transport(tmp_path, handler)
    auth = BinanceAuth(api_key="read-key", hmac_secret="read-secret")
    assert transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")], timeout_s=4) == []
    by_path = {path: (timeout, query) for path, timeout, query in seen}
    assert by_path["/fapi/v1/time"][0] == 10.0
    assert by_path["/fapi/v3/positionRisk"][0] == 4.0
    assert "signature=" in by_path["/fapi/v3/positionRisk"][1]
    assert "timestamp=" in by_path["/fapi/v3/positionRisk"][1]


def test_public_read_garbled_weight_header_fails_closed(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        _note(request)
        return httpx.Response(
            200,
            json={"price": "1"},
            headers=[(b"X-MBX-USED-WEIGHT-1M", b"\xc2\xb2")],
        )

    transport = _transport(tmp_path, handler)
    with pytest.raises(QuickReadError) as raised:
        transport.public_read("/fapi/v1/ticker/price")
    assert raised.value.category == READ_FAIL_CLOSED


def test_every_recorded_public_request_was_get() -> None:
    assert _SEEN
    assert all(path.startswith("/fapi/") for path in _SEEN)
