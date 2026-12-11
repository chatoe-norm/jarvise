"""Public kline GET. Tests inject an opener and do not open a socket."""

from __future__ import annotations

import pytest

from jarvise_trader.eval.http_transport import PublicKlineTransport, TransportError
from jarvise_trader.settings import load_trader_settings
from jarvise_trader.sources import DECLARED_SOURCES


class _Body:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _Body:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _Opener:
    def __init__(self, payload: bytes = b"[]") -> None:
        self.payload = payload
        self.calls: list[tuple[object, int]] = []

    def __call__(self, request: object, timeout: int) -> _Body:
        self.calls.append((request, timeout))
        return _Body(self.payload)


def _on(**extra: str):
    env = {"HERMES_EVAL_FETCH_ON": "true", "HERMES_EVAL_HTTP_TIMEOUT_S": "7"}
    env.update(extra)
    return load_trader_settings(env)


def test_fetch_off_refuses_before_any_open() -> None:
    opener = _Opener()
    with pytest.raises(TransportError, match="fetch_off"):
        PublicKlineTransport(load_trader_settings(None), opener=opener)
    assert opener.calls == []


def test_request_is_a_public_get_without_auth() -> None:
    opener = _Opener()
    transport = PublicKlineTransport(_on(), opener=opener)
    params = {"symbol": "BTCUSDT", "interval": "1h", "limit": "2", "startTime": "1000"}
    assert transport(DECLARED_SOURCES["binance_spot"].origin, params) == []
    assert len(opener.calls) == 1
    request, timeout = opener.calls[0]
    assert timeout == 7
    assert request.get_method() == "GET"  # type: ignore[attr-defined]
    url = request.full_url  # type: ignore[attr-defined]
    assert url.startswith(DECLARED_SOURCES["binance_spot"].origin + "?")
    assert "symbol=BTCUSDT" in url
    assert "interval=1h" in url
    assert "limit=2" in url
    assert "startTime=1000" in url
    header_names = [name.lower() for name, _value in request.header_items()]  # type: ignore[attr-defined]
    assert "authorization" not in header_names
    assert request.data is None  # type: ignore[attr-defined]


def test_bad_host_and_http_errors_do_not_leak() -> None:
    opener = _Opener()
    transport = PublicKlineTransport(_on(), opener=opener)
    with pytest.raises(TransportError, match="undeclared klines host or path"):
        transport("https://evil.example/api/v3/klines", {"symbol": "BTCUSDT", "interval": "1h", "limit": "1"})
    assert opener.calls == []

    def explode(_request: object, _timeout: int) -> _Body:
        raise OSError("https://secret.example/do-not-print")

    failing = PublicKlineTransport(_on(), opener=explode)
    with pytest.raises(TransportError, match="kline_http_failed") as caught:
        failing(
            DECLARED_SOURCES["binance_spot"].origin, {"symbol": "BTCUSDT", "interval": "1h", "limit": "1"}
        )
    assert "secret.example" not in str(caught.value)
    object_body = PublicKlineTransport(_on(), opener=_Opener(b'{"a": 1}'))
    with pytest.raises(TransportError, match="malformed kline row"):
        object_body(
            DECLARED_SOURCES["binance_spot"].origin,
            {"symbol": "BTCUSDT", "interval": "1h", "limit": "1"},
        )
