"""Signed GET client for the account-snapshot writer.

Every call is one GET. The client does not retry, and it does not log the
URL, the signature, or the key header.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

import httpx

from jarvise_assist.futures import FAPI_BASE
from jarvise_exchange.binance_spot import BINANCE_BASE, BinanceAuth, signature_for_query
from jarvise_trader.read_settings import catalog_int
from jarvise_trader.settings import TraderSettings

MS_PER_S = 1000
# Non-tunable format bound. Used-weight and Retry-After are short decimal
# integers. Eleven characters cannot be a real weight, and a longer Retry-After
# is not a ban the catalog cap would not already cover. This also rejects
# non-ASCII digits such as a superscript.
_HEADER_DECIMAL_MAX_LEN = 10
_WIDE_PATHS = frozenset({"/fapi/v1/symbolConfig", "/fapi/v1/leverageBracket"})

_WEIGHT_KEYS = {
    "/fapi/v1/openOrders": "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ORDERS",
    "/fapi/v1/openAlgoOrders": "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ALGO_ORDERS",
    "/fapi/v3/account": "ACCOUNT_SNAPSHOT_WEIGHT_ACCOUNT",
    "/fapi/v3/positionRisk": "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_RISK",
    "/fapi/v1/symbolConfig": "ACCOUNT_SNAPSHOT_WEIGHT_SYMBOL_CONFIG",
    "/fapi/v1/leverageBracket": "ACCOUNT_SNAPSHOT_WEIGHT_LEVERAGE_BRACKET",
    "/fapi/v1/multiAssetsMargin": "ACCOUNT_SNAPSHOT_WEIGHT_MULTI_ASSETS",
    "/fapi/v1/positionSide/dual": "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_MODE",
    "/fapi/v1/time": "ACCOUNT_SNAPSHOT_WEIGHT_SERVER_TIME",
    "/sapi/v1/account/apiRestrictions": "ACCOUNT_SNAPSHOT_WEIGHT_API_RESTRICTIONS",
}


@dataclass(frozen=True, slots=True)
class HttpReply:
    status: int
    headers: Mapping[str, str]
    body: bytes


class GetTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> HttpReply: ...


@dataclass(frozen=True, slots=True)
class TimedBody:
    body: object
    send_ms: int
    recv_ms: int
    used_weight: int | None


class _DuplicateKey(ValueError):
    """A JSON object repeated a member name."""


class ReadFailure(Exception):
    """One GET failed. The message is a kind code, never a URL or a key."""

    def __init__(
        self,
        kind: str,
        used_weight: int | None,
        retry_after_s: int | None = None,
        code: int | None = None,
    ) -> None:
        super().__init__(kind)
        self.kind = kind
        self.used_weight = used_weight
        self.retry_after_s = retry_after_s
        self.code = code


class HttpxGetTransport:
    """Production transport. A method other than GET is refused."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client if client is not None else httpx.Client()

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> HttpReply:
        if method != "GET":
            raise RuntimeError("get_only")
        try:
            response = self._client.request(
                method,
                url,
                headers=dict(headers),
                timeout=timeout_s,
            )
        except httpx.TimeoutException:
            raise TimeoutError from None
        except httpx.HTTPError:
            raise ConnectionError from None
        return HttpReply(response.status_code, dict(response.headers), response.content)


class SnapshotReader:
    """One signed GET at a time. Futures paths stay closed until the key is marked."""

    def __init__(
        self,
        *,
        auth: BinanceAuth | None,
        settings: TraderSettings,
        clock: Callable[[], int],
        transport: GetTransport,
        on_send: Callable[[int, int], None],
    ) -> None:
        self.auth = auth
        self._settings = settings
        self._clock = clock
        self._transport = transport
        self._on_send = on_send
        self._audited = False
        self._time_before_audit = False

    def mark_key_audited(self) -> None:
        """Open futures reads. The writer calls this only after a passing audit."""
        self._audited = True

    def allow_time_before_audit(self, allowed: bool) -> None:
        """Let ``GET /fapi/v1/time`` run before the key audit. Other futures paths stay closed."""
        self._time_before_audit = allowed

    def get(
        self,
        path: str,
        params: Mapping[str, str] | None = None,
        *,
        expect: str,
    ) -> TimedBody:
        clock_open = path == "/fapi/v1/time" and self._time_before_audit
        if path.startswith("/fapi/") and not self._audited and not clock_open:
            raise ReadFailure("unaudited", None)
        if self.auth is None:
            raise ReadFailure("failed", None)
        send_ms = self._clock()
        weight = catalog_int(self._settings, _WEIGHT_KEYS[path])
        self._on_send(send_ms, weight)
        query = self._query(params or {}, send_ms)
        url = self._base(path) + path + "?" + query
        timeout_s = catalog_int(self._settings, "ACCOUNT_SNAPSHOT_HTTP_TIMEOUT_MS") / MS_PER_S
        try:
            reply = self._transport.request("GET", url, self._headers(), timeout_s)
        except TimeoutError:
            raise ReadFailure("failed", None) from None
        except OSError:
            raise ReadFailure("failed", None) from None
        recv_ms = self._clock()
        used = header_weight(reply.headers)
        kind = _kind(reply.status, reply.body)
        if kind == "rate_limit":
            raise ReadFailure("rate_limit", used, retry_after_seconds(reply.headers)) from None
        if kind != "ok":
            raise ReadFailure("failed", used, code=_error_code(reply.body)) from None
        depth = catalog_int(self._settings, "ACCOUNT_SNAPSHOT_MAX_DEPTH")
        parsed = _parsed(reply.body, depth)
        if parsed is None or not _shape_ok(parsed, expect):
            raise ReadFailure("failed", used) from None
        cap_key = "ACCOUNT_SNAPSHOT_MAX_CONFIG_ROWS" if path in _WIDE_PATHS else "ACCOUNT_SNAPSHOT_MAX_ROWS"
        if isinstance(parsed, list) and len(parsed) > catalog_int(self._settings, cap_key):
            raise ReadFailure("failed", used) from None
        return TimedBody(parsed, send_ms, recv_ms, used)

    def _query(self, params: Mapping[str, str], send_ms: int) -> str:
        items = [(key, value) for key, value in params.items()]
        window = catalog_int(self._settings, "ACCOUNT_SNAPSHOT_RECV_WINDOW_MS")
        items.append(("recvWindow", str(window)))
        items.append(("timestamp", str(send_ms)))
        signed = urlencode(items)
        assert self.auth is not None
        return signed + "&signature=" + signature_for_query(self.auth, signed)

    def _headers(self) -> dict[str, str]:
        assert self.auth is not None
        return {"X-MBX-APIKEY": self.auth.api_key}

    def _base(self, path: str) -> str:
        if path.startswith("/sapi/"):
            return BINANCE_BASE
        return FAPI_BASE


def header_weight(headers: Mapping[str, str]) -> int | None:
    """Return ``X-MBX-USED-WEIGHT-1M`` when it is a short decimal integer."""
    return _decimal_header(_header(headers, "x-mbx-used-weight-1m"))


def retry_after_seconds(headers: Mapping[str, str]) -> int | None:
    """Return a ``Retry-After`` delay in seconds. Invalid values are ignored."""
    return _decimal_header(_header(headers, "retry-after"))


def steady_cycle_weight(settings: TraderSettings) -> int:
    """Weight of one warm data cycle, including leverage brackets."""
    return (
        2 * catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ORDERS")
        + 2 * catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ALGO_ORDERS")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_ACCOUNT")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_RISK")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_SYMBOL_CONFIG")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_LEVERAGE_BRACKET")
    )


def assist_watch_poll_weight(settings: TraderSettings) -> int:
    """Unconditional ``assist_watch`` poll weight.

    ``run_watch`` calls ``assert_key_safe`` (apiRestrictions), ``usdt_wallet_balance``
    (``/fapi/v3/balance``), ``position_risk`` with no symbol, and ``all_open_orders``
    (openOrders plus openAlgoOrders, no symbol). Quick sync is extra and not included.
    """
    return (
        catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_API_RESTRICTIONS")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_BALANCE")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_RISK")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ORDERS")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ALGO_ORDERS")
    )


def _kind(status: int, body: bytes) -> str:
    code = _error_code(body)
    if status in {418, 429} or code == -1003:
        return "rate_limit"
    if status != 200 or code == -1021 or _is_error_object(body):
        return "failed"
    return "ok"


def _error_code(body: bytes) -> int | None:
    parsed = _read_json(body)
    if not isinstance(parsed, dict):
        return None
    code = parsed.get("code")
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    return code


def _is_error_object(body: bytes) -> bool:
    """True for a Binance ``{"code": <int>, "msg": <str>}`` body, including HTTP 200."""
    parsed = _read_json(body)
    if not isinstance(parsed, dict):
        return False
    code = parsed.get("code")
    if isinstance(code, bool) or not isinstance(code, int):
        return False
    return isinstance(parsed.get("msg"), str)


def _parsed(body: bytes, max_depth: int) -> object | None:
    try:
        text = body.decode("utf-8")
    except UnicodeError:
        return None
    if _nesting_exceeds(text, max_depth):
        return None
    try:
        return _loads(text)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None


def _read_json(body: bytes) -> object | None:
    try:
        return _loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None


def _loads(text: str) -> object:
    return json.loads(text, object_pairs_hook=_pairs, parse_constant=_reject_constant)


def _reject_constant(_value: str) -> object:
    raise ValueError


def _pairs(items: list[tuple[str, object]]) -> dict[str, object]:
    found: dict[str, object] = {}
    for key, value in items:
        if key in found:
            raise _DuplicateKey
        found[key] = value
    return found


def _header(headers: Mapping[str, str], name: str) -> str | None:
    found: str | None = None
    for key, value in headers.items():
        if key.lower() == name:
            found = value
    return found


def _decimal_header(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if len(text) > _HEADER_DECIMAL_MAX_LEN or not text.isascii() or not text.isdecimal():
        return None
    return int(text)


def _nesting_exceeds(text: str, limit: int) -> bool:
    """True when bracket nesting exceeds ``limit``. Strings are not counted."""
    depth = 0
    in_string = False
    escape = False
    for ch in text:
        if in_string:
            if escape:
                escape = False
                continue
            if ch == "\\":
                escape = True
                continue
            if ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch in "{[":
            depth += 1
            if depth > limit:
                return True
            continue
        if ch in "}]" and depth > 0:
            depth -= 1
    return False


def _shape_ok(parsed: object, expect: str) -> bool:
    if expect == "list":
        return isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed)
    if expect == "dict":
        return isinstance(parsed, dict)
    return False
