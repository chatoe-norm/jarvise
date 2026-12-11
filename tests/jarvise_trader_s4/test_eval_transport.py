"""Public kline GET. Tests inject an opener and do not open a socket."""

from __future__ import annotations

import urllib.error
import urllib.request

import pytest

from jarvise_trader.eval.http_transport import PublicKlineTransport, TransportError, public_opener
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
    assert "proxy-authorization" not in header_names
    assert request.data is None  # type: ignore[attr-defined]


def test_bad_host_and_http_errors_do_not_leak() -> None:
    opener = _Opener()
    transport = PublicKlineTransport(_on(), opener=opener)
    with pytest.raises(TransportError, match="undeclared klines host or path"):
        transport("https://evil.example/api/v3/klines", {"symbol": "BTCUSDT", "interval": "1h", "limit": "1"})
    assert opener.calls == []

    calls = {"n": 0}

    def explode(_request: object, timeout: int) -> _Body:
        calls["n"] += 1
        assert timeout == 7
        raise OSError("https://secret.example/do-not-print")

    failing = PublicKlineTransport(_on(), opener=explode)
    with pytest.raises(TransportError, match="kline_http_failed") as caught:
        failing(
            DECLARED_SOURCES["binance_spot"].origin, {"symbol": "BTCUSDT", "interval": "1h", "limit": "1"}
        )
    assert calls["n"] == 1
    assert "secret.example" not in str(caught.value)

    def http_fail(_request: object, timeout: int) -> _Body:
        calls["n"] += 1
        assert timeout == 7
        raise urllib.error.HTTPError("https://secret.example/do-not-print", 302, "Found", hdrs=None, fp=None)

    http_failing = PublicKlineTransport(_on(), opener=http_fail)
    with pytest.raises(TransportError, match="kline_http_failed") as http_caught:
        http_failing(
            DECLARED_SOURCES["binance_spot"].origin, {"symbol": "BTCUSDT", "interval": "1h", "limit": "1"}
        )
    assert calls["n"] == 2
    assert "secret.example" not in str(http_caught.value)
    opener = public_opener()
    redirectors = [
        handler for handler in opener.handlers if isinstance(handler, urllib.request.HTTPRedirectHandler)
    ]
    assert len(redirectors) == 1
    handler = redirectors[0]
    assert type(handler) is not urllib.request.HTTPRedirectHandler
    request = urllib.request.Request("https://api.binance.com/api/v3/klines", method="GET")
    for newurl in (
        "https://192.168.0.1/api/v3/klines",
        "http://api.binance.com/api/v3/klines",
        "https://api.binance.com/api/v3/not-klines",
    ):
        assert handler.redirect_request(request, None, 302, "Found", {}, newurl) is None
    object_body = PublicKlineTransport(_on(), opener=_Opener(b'{"a": 1}'))
    with pytest.raises(TransportError, match="malformed kline row"):
        object_body(
            DECLARED_SOURCES["binance_spot"].origin,
            {"symbol": "BTCUSDT", "interval": "1h", "limit": "1"},
        )


def test_public_opener_ignores_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy_url = "http://user:proxy-secret@127.0.0.1:9"
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy_url)
    calls = {"n": 0}

    def discovered() -> dict[str, str]:
        calls["n"] += 1
        return {"http": proxy_url, "https": proxy_url}

    # ProxyHandler() with no argument calls getproxies(). An empty mapping does not.
    monkeypatch.setattr(urllib.request, "getproxies", discovered)
    opener = public_opener()
    assert calls["n"] == 0
    # add_handler drops a ProxyHandler that has no protocol_open method, so an
    # empty mapping installs no proxy route and is not kept on the opener.
    installed = [item for item in opener.handlers if isinstance(item, urllib.request.ProxyHandler)]
    assert installed == []
    routed = [item for items in opener.handle_open.values() for item in items]
    assert not any(isinstance(item, urllib.request.ProxyHandler) for item in routed)
    assert "proxy-secret" not in repr(opener.handlers)
    direct = urllib.request.ProxyHandler({})
    assert direct.proxies == {}
    assert not hasattr(direct, "http_open")
    assert not hasattr(direct, "https_open")
