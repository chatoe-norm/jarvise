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


class ReadFailure(Exception):
    """One GET failed. The message is a kind code, never a URL or a key."""

    def __init__(self, kind: str, used_weight: int | None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.used_weight = used_weight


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

    def mark_key_audited(self) -> None:
        """Open futures reads. The writer calls this only after a passing audit."""
        self._audited = True

    def get(
        self,
        path: str,
        params: Mapping[str, str] | None = None,
        *,
        expect: str,
    ) -> TimedBody:
        if path.startswith("/fapi/") and not self._audited:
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
            raise ReadFailure("rate_limit", used) from None
        if kind != "ok":
            raise ReadFailure("failed", used) from None
        parsed = _parsed(reply.body)
        if parsed is None or not _shape_ok(parsed, expect):
            raise ReadFailure("failed", used) from None
        if isinstance(parsed, list) and len(parsed) > catalog_int(
            self._settings,
            "ACCOUNT_SNAPSHOT_MAX_ROWS",
        ):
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
    """Return ``X-MBX-USED-WEIGHT-1M`` when it is a non-negative integer."""
    found: str | None = None
    for key, value in headers.items():
        if key.lower() == "x-mbx-used-weight-1m":
            found = value
    if found is None:
        return None
    text = found.strip()
    if text.startswith("+") or not text.isdigit():
        return None
    return int(text)


def steady_cycle_weight(settings: TraderSettings) -> int:
    """Weight of one warm data cycle: both order books twice, plus account, positions, config."""
    return (
        2 * catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ORDERS")
        + 2 * catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ALGO_ORDERS")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_ACCOUNT")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_RISK")
        + catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_SYMBOL_CONFIG")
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
    if status != 200 or code == -1021:
        return "failed"
    return "ok"


def _error_code(body: bytes) -> int | None:
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    code = parsed.get("code")
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    return code


def _parsed(body: bytes) -> object | None:
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None


def _shape_ok(parsed: object, expect: str) -> bool:
    if expect == "list":
        return isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed)
    if expect == "dict":
        return isinstance(parsed, dict)
    return False
