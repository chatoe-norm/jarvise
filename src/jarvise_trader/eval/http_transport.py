"""Stdlib GET transport for public klines.

The callable matches ``fetch_closed_klines``: ``transport(url, params)``
returns the JSON array of rows. Construction requires ``EVAL_FETCH_ON``.
The default opener does not follow redirects: its redirect handler returns
``None``, and urllib then raises ``HTTPError``. It installs
``ProxyHandler({})``, so environment and system proxies are not discovered
and no ``Proxy-Authorization`` header is added. An injected opener is used
as given. This module does not read the process environment. It adds no
auth header. Tests inject an opener and do not open a socket.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Protocol

from jarvise_trader.eval.bounds import catalog_int_bounds
from jarvise_trader.settings import TraderSettings
from jarvise_trader.sources import SourceError, assert_public_request


class TransportError(RuntimeError):
    """The public GET was refused or the body was not a kline array."""


class _Response(Protocol):
    def read(self) -> bytes: ...

    def __enter__(self) -> _Response: ...

    def __exit__(self, *_args: object) -> object: ...


class _Opener(Protocol):
    def __call__(self, request: urllib.request.Request, timeout: int) -> _Response: ...


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Return ``None`` for every redirect so urllib raises ``HTTPError``."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        del req, fp, code, msg, headers, newurl
        return None


def public_opener() -> urllib.request.OpenerDirector:
    """Stdlib opener with no proxy discovery and no redirect following."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects)


def _open_public(request: urllib.request.Request, timeout: int) -> _Response:
    return public_opener().open(request, timeout=timeout)


class PublicKlineTransport:
    """Unauthenticated GET. ``opener`` defaults to ``public_opener``."""

    def __init__(self, settings: TraderSettings, opener: _Opener | None = None) -> None:
        if not isinstance(settings, TraderSettings):
            raise TransportError("settings_type")
        if settings.EVAL_FETCH_ON is not True:
            raise TransportError("fetch_off")
        timeout = settings.EVAL_HTTP_TIMEOUT_S
        lower, upper = catalog_int_bounds("EVAL_HTTP_TIMEOUT_S")
        if type(timeout) is not int or timeout < lower or timeout > upper:
            raise TransportError("bad_timeout")
        self._timeout = timeout
        self._opener = opener

    def __call__(self, url: str, params: Mapping[str, str]) -> list[object]:
        try:
            assert_public_request(url, params)
        except SourceError as exc:
            raise TransportError(str(exc)) from None
        query = urllib.parse.urlencode([(key, params[key]) for key in params])
        request = urllib.request.Request(url + "?" + query, method="GET")
        try:
            body = self._read(request)
        except TransportError:
            raise
        except Exception:
            raise TransportError("kline_http_failed") from None
        if not isinstance(body, bytes):
            raise TransportError("malformed kline row")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise TransportError("malformed kline row") from None
        if isinstance(payload, (str, bytes)) or not isinstance(payload, list):
            raise TransportError("malformed kline row")
        return list(payload)

    def _read(self, request: urllib.request.Request) -> bytes:
        opener = _open_public if self._opener is None else self._opener
        with opener(request, timeout=self._timeout) as response:
            body = response.read()
        if not isinstance(body, bytes):
            raise TransportError("malformed kline row")
        return body
