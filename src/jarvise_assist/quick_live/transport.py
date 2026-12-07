"""Quick HTTP transport. Own signer, own client, own clock.

Signs with the public ``sign_payload`` path (``signature_for_query``). Does not
import the Main trade client or any private helper from ``execute``.

A signed write builds the query once. Those bytes are the bytes that are
hashed and the bytes on the wire. Nothing re-encodes them and nothing signs
them again. A response that arrives after ``recvWindow`` is still that
response: a late success is ingested as success.

``/fapi/v1/time`` and ``/fapi/v1/exchangeInfo`` are unsigned. Signed calls use
``recvWindow`` from settings. The monotonic clock decides whether an estimate
is stale and whether a lease still has time. Wall time is only the timestamp
math.

No network call runs inside a ledger ``BEGIN IMMEDIATE``.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

import httpx

from jarvise_assist.quick_live.errors import (
    BANNED,
    CLOCK,
    RATE_COOLDOWN,
    READ_FAIL_CLOSED,
    Phase,
    binance_code,
    classify_exchange_error,
    is_success,
    reason_th,
)
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.ledger import (
    AlertHook,
    RateWindow,
    assert_no_ledger_io,
    rate_block_reason,
    record_rate_observation,
)
from jarvise_assist.quick_live.transport_settings import TransportSettings, resolve_transport_settings
from jarvise_assist.venue_window import BlockedWrite, gate_signed_write
from jarvise_exchange.binance_spot import BinanceAuth, signature_for_query

# Unit conversions, not policy thresholds.
_MS_PER_S = 1000
_S_PER_MIN = 60
_S_PER_HOUR = 3600
_S_PER_DAY = 86400
_HEADER_UNIT_S = {"S": 1, "M": _S_PER_MIN, "H": _S_PER_HOUR, "D": _S_PER_DAY}
_INFO_UNIT_S = {"SECOND": 1, "MINUTE": _S_PER_MIN, "HOUR": _S_PER_HOUR, "DAY": _S_PER_DAY}
_HEADER_INTERVAL = re.compile(r"^(\d+)([SMHD])$")
_TOO_MANY = -1003
_HTTP_BAN = 418
_HTTP_TOO_MANY = 429
_WEIGHT = "REQUEST_WEIGHT"
_ORDERS = "ORDERS"

NO_CLOCK_ENTRY = "ยังไม่มีเวลาตลาด — ไม่เปิดไม้ใหม่"
NO_CLOCK_SEND = "ยังไม่มีเวลาตลาด — ไม่ส่งคำสั่ง"
SKEW_ENTRY = "นาฬิกาคลาดเกินเกณฑ์ — ไม่เปิดไม้ใหม่"
SYMBOL_REQUIRED = "ต้องระบุสัญลักษณ์ — ไม่ได้อ่านทั้งบัญชี"

# Same fallback ``SymbolFilters`` uses when PRICE_FILTER is absent.
_DEFAULT_TICK = Decimal("0.01")
_DEFAULT_STEP = Decimal("1")


class QuickTransportError(Exception):
    """A Quick transport refusal or exchange failure. ``sent`` is the socket fact."""

    def __init__(
        self,
        reason: str,
        *,
        sent: bool,
        reason_th: str | None = None,
        category: str | None = None,
    ) -> None:
        self.reason = reason
        self.sent = sent
        self.reason_th = reason if reason_th is None else reason_th
        self.category = category
        super().__init__(self.reason_th)


class QuickReadError(QuickTransportError):
    """A read failed closed. Nothing was treated as a successful snapshot."""

    def __init__(self, reason_th: str, *, category: str = READ_FAIL_CLOSED) -> None:
        super().__init__(category, sent=False, reason_th=reason_th, category=category)


@dataclass(frozen=True)
class ClockEstimate:
    """One in-process offset. Not stored. ``synced_mono_ms`` ages it."""

    offset_ms: int
    uncertainty_ms: int
    rtt_ms: int
    server_ms: int
    synced_mono_ms: int


@dataclass(frozen=True)
class RateLimit:
    """One exchangeInfo limit. ``kind`` is ``REQUEST_WEIGHT`` or ``ORDERS``."""

    kind: str
    interval_s: int
    limit_value: int


@dataclass(frozen=True)
class SymbolLimits:
    """Filters for one symbol. Percent bands are ``None`` when the filter is absent."""

    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    percent_up: Decimal | None = None
    percent_down: Decimal | None = None
    percent_bid_up: Decimal | None = None
    percent_bid_down: Decimal | None = None
    percent_ask_up: Decimal | None = None
    percent_ask_down: Decimal | None = None


@dataclass(frozen=True)
class _Snapshot:
    limits: tuple[RateLimit, ...]
    symbols: dict[str, SymbolLimits]


@dataclass(frozen=True)
class HttpResult:
    handed_off: bool
    http_status: int | None = None
    body: Any = None
    code: int | None = None
    transport: str | None = None


@dataclass(frozen=True)
class SignedDelivery:
    """Result of handing already-signed bytes to the socket, or refusing first."""

    handed_off: bool
    view: OutcomeView
    body: Any = None
    decision_category: str | None = None
    reason_th: str | None = None
    refused: str | None = None


def clock_offset(
    server_ms: int,
    t_send_wall: int,
    t_recv_wall: int,
    t_send_mono: int,
    t_recv_mono: int,
) -> ClockEstimate:
    """Offset from the midpoint of the wall samples. Uncertainty is half the monotonic RTT."""
    mid = (t_send_wall + t_recv_wall) // 2
    rtt = t_recv_mono - t_send_mono
    if rtt < 0:
        rtt = 0
    return ClockEstimate(
        offset_ms=server_ms - mid,
        uncertainty_ms=rtt // 2,
        rtt_ms=rtt,
        server_ms=server_ms,
        synced_mono_ms=t_recv_mono,
    )


def entry_clock_ok(estimate: ClockEstimate | None, settings: TransportSettings) -> bool | str:
    """True when a new entry may be signed. Otherwise the Thai refusal.

    Equal to ``quick_max_clock_skew_ms`` is allowed. Larger is refused.
    Deadlines are not decided here; they use the monotonic clock.
    """
    if estimate is None:
        return NO_CLOCK_ENTRY
    skew = abs(estimate.offset_ms) + estimate.uncertainty_ms
    if skew > settings.max_clock_skew_ms:
        return SKEW_ENTRY
    return True


def plain_decimal(value: Decimal) -> str:
    """Decimal text without an exponent and without trailing zeros."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def sign_form(
    auth: BinanceAuth,
    pairs: list[tuple[str, str]],
    *,
    timestamp_ms: int,
    recv_window_ms: int,
) -> bytes:
    """Sign one form and return the exact query bytes, including the signature.

    Asymmetric signatures are quoted once, inside ``signature_for_query``,
    before these bytes exist. The caller sends this buffer unchanged.
    """
    items = [(key, value) for key, value in pairs]
    items.append(("timestamp", str(timestamp_ms)))
    items.append(("recvWindow", str(recv_window_ms)))
    unsigned = urlencode(items)
    signature = signature_for_query(auth, unsigned)
    return f"{unsigned}&signature={signature}".encode("ascii")


def _decimal(raw: object, fallback: Decimal | None = None) -> Decimal | None:
    if raw is None or raw == "":
        return fallback
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return fallback
    if not number.is_finite():
        return fallback
    return number


def _interval_from_header(suffix: str) -> int | None:
    match = _HEADER_INTERVAL.fullmatch(suffix)
    if match is None:
        return None
    count = int(match.group(1))
    if count <= 0:
        return None
    return count * _HEADER_UNIT_S[match.group(2)]


def _header_int(raw: str) -> int | None:
    text = raw.strip()
    if not text.isdigit():
        return None
    return int(text)


def _retry_after(raw: str | None) -> int | None:
    """Integer seconds. An HTTP-date is ignored so the ledger backoff applies."""
    if raw is None:
        return None
    text = raw.strip()
    if not text.isdigit():
        return None
    return int(text)


def _info_interval_s(row: Mapping[str, Any]) -> int | None:
    unit = str(row.get("interval") or "").upper()
    if unit not in _INFO_UNIT_S:
        return None
    raw = row.get("intervalNum")
    if type(raw) is bool or not isinstance(raw, (int, str)):
        return None
    if type(raw) is str and not raw.strip().isdigit():
        return None
    count = int(raw)
    if count <= 0:
        return None
    return count * _INFO_UNIT_S[unit]


def _parse_symbol(row: Mapping[str, Any]) -> SymbolLimits:
    tick = _DEFAULT_TICK
    step = _DEFAULT_STEP
    min_qty = Decimal("0")
    min_notional = Decimal("0")
    percent_up = None
    percent_down = None
    bid_up = None
    bid_down = None
    ask_up = None
    ask_down = None
    for filt in row.get("filters") or []:
        if not isinstance(filt, Mapping):
            continue
        kind = str(filt.get("filterType") or "")
        if kind == "LOT_SIZE":
            parsed_step = _decimal(filt.get("stepSize"))
            parsed_min = _decimal(filt.get("minQty"))
            if parsed_step is not None:
                step = parsed_step
            if parsed_min is not None:
                min_qty = parsed_min
        elif kind in {"MIN_NOTIONAL", "NOTIONAL"}:
            raw = filt.get("notional")
            if raw is None:
                raw = filt.get("minNotional")
            parsed = _decimal(raw)
            if parsed is not None:
                min_notional = parsed
        elif kind == "PRICE_FILTER":
            parsed = _decimal(filt.get("tickSize"))
            if parsed is not None:
                tick = parsed
        elif kind == "PERCENT_PRICE":
            percent_up = _decimal(filt.get("multiplierUp"))
            percent_down = _decimal(filt.get("multiplierDown"))
        elif kind == "PERCENT_PRICE_BY_SIDE":
            bid_up = _decimal(filt.get("bidMultiplierUp"))
            bid_down = _decimal(filt.get("bidMultiplierDown"))
            ask_up = _decimal(filt.get("askMultiplierUp"))
            ask_down = _decimal(filt.get("askMultiplierDown"))
    return SymbolLimits(
        tick_size=tick,
        step_size=step,
        min_qty=min_qty,
        min_notional=min_notional,
        percent_up=percent_up,
        percent_down=percent_down,
        percent_bid_up=bid_up,
        percent_bid_down=bid_down,
        percent_ask_up=ask_up,
        percent_ask_down=ask_down,
    )


def parse_exchange_info(body: Mapping[str, Any]) -> _Snapshot:
    """Parse rate limits and per-symbol filters. Unknown rows are skipped."""
    limits: list[RateLimit] = []
    for row in body.get("rateLimits") or []:
        if not isinstance(row, Mapping):
            continue
        kind = str(row.get("rateLimitType") or "")
        if kind not in {_WEIGHT, _ORDERS}:
            continue
        interval = _info_interval_s(row)
        raw_limit = row.get("limit")
        if interval is None or type(raw_limit) is bool or type(raw_limit) is not int or raw_limit <= 0:
            continue
        limits.append(RateLimit(kind=kind, interval_s=interval, limit_value=raw_limit))
    symbols: dict[str, SymbolLimits] = {}
    for row in body.get("symbols") or []:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("symbol") or "").upper()
        if name == "":
            continue
        symbols[name] = _parse_symbol(row)
    return _Snapshot(limits=tuple(limits), symbols=symbols)


def _match_limit(limits: tuple[RateLimit, ...], header_kind: str, interval_s: int) -> int | None:
    want = _WEIGHT if header_kind == "ip_weight" else _ORDERS
    for item in limits:
        if item.kind == want and item.interval_s == interval_s:
            return item.limit_value
    return None


def windows_from_headers(
    headers: Mapping[str, str],
    *,
    limits: tuple[RateLimit, ...],
    account_fp: str,
) -> tuple[RateWindow, ...]:
    """Build rate windows from ``X-MBX-USED-WEIGHT-*`` and ``X-MBX-ORDER-COUNT-*``.

    A missing cached limit uses the header used count when that count is
    positive, so a 429 still has a window to attach. No policy limit is invented.
    """
    found: list[RateWindow] = []
    for key, value in headers.items():
        name = key.upper()
        if name.startswith("X-MBX-USED-WEIGHT-"):
            suffix = name.removeprefix("X-MBX-USED-WEIGHT-")
            scope, scope_id, kind = "ip", "quick", "ip_weight"
        elif name.startswith("X-MBX-ORDER-COUNT-"):
            suffix = name.removeprefix("X-MBX-ORDER-COUNT-")
            scope, scope_id, kind = "account", account_fp or "quick", "account_orders"
        else:
            continue
        interval = _interval_from_header(suffix)
        used = _header_int(value)
        if interval is None or used is None:
            continue
        limit_value = _match_limit(limits, kind, interval)
        if limit_value is None and used > 0:
            limit_value = used
        if limit_value is None or limit_value <= 0:
            continue
        found.append(RateWindow(scope, scope_id, kind, interval, limit_value, used, cost=0))
    return tuple(found)


def _rate_category(token: str) -> tuple[str, str]:
    if token == "rate_ban":
        return BANNED, reason_th(BANNED)
    if token == "rate_cooldown":
        return RATE_COOLDOWN, reason_th(RATE_COOLDOWN)
    return READ_FAIL_CLOSED, reason_th(READ_FAIL_CLOSED)


def success_view(method: str, path: str, body: Any, http_status: int | None) -> OutcomeView:
    """Map an accepted body to a fence view.

    A resting order or algo without ``status`` stays ``NEW``. Leverage and
    margin have no order lifecycle, so an accepted call is terminal.
    A cancel without ``status`` is ``CANCELED``.
    """
    status = None
    if isinstance(body, dict):
        raw = body.get("status")
        if type(raw) is str and raw.strip() != "":
            status = raw.strip().upper()
    if status is not None:
        return OutcomeView(status=status, http_status=http_status)
    if method.upper() == "DELETE":
        return OutcomeView(status="CANCELED", http_status=http_status)
    if path in {"/fapi/v1/leverage", "/fapi/v1/marginType"}:
        return OutcomeView(status="FILLED", http_status=http_status)
    return OutcomeView(status="NEW", http_status=http_status)


def _outcome_view(method: str, path: str, result: HttpResult, category: str | None) -> OutcomeView:
    if category is None:
        return success_view(method, path, result.body, result.http_status)
    if category in {"TERMINAL_REJECT", "STOP_WOULD_TRIGGER", "REDUCE_ONLY_REJECTED"}:
        return OutcomeView(status="REJECTED", code=result.code, http_status=result.http_status)
    if result.transport == "timeout":
        return OutcomeView(transport="timeout", code=result.code, http_status=result.http_status)
    if result.transport == "connect":
        return OutcomeView(transport="lost", code=result.code, http_status=result.http_status)
    if result.http_status == 404:
        return OutcomeView(not_found=True, code=result.code, http_status=result.http_status)
    return OutcomeView(code=result.code, http_status=result.http_status)


def _json_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def open_quick_client(settings: TransportSettings) -> httpx.Client:
    """Owner-run client. Does not inherit ``HTTP(S)_PROXY`` and does not follow redirects."""
    return httpx.Client(
        timeout=float(settings.http_timeout_s),
        trust_env=False,
        follow_redirects=False,
    )


class QuickTransport:
    """One venue's clock and exchangeInfo cache. The offset is not shared across venues."""

    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.Client,
        venue: str,
        conn: sqlite3.Connection | None = None,
        account_fp: str = "quick",
        settings: TransportSettings | None = None,
        wall_ms: Callable[[], int] | None = None,
        mono_ms: Callable[[], int] | None = None,
        alert: AlertHook | None = None,
    ) -> None:
        self.base_url = base_url
        self.venue = venue
        self.account_fp = account_fp
        self._client = client
        self._conn = conn
        self.settings = settings if settings is not None else resolve_transport_settings(conn)
        self._wall = wall_ms if wall_ms is not None else _wall_clock
        self._mono = mono_ms if mono_ms is not None else _mono_clock
        self._alert = alert
        self._estimate: ClockEstimate | None = None
        self._info: _Snapshot | None = None
        self._info_mono: int | None = None
        self._force_used = False

    def wall_ms(self) -> int:
        return self._wall()

    def mono_ms(self) -> int:
        return self._mono()

    @property
    def estimate(self) -> ClockEstimate | None:
        return self._estimate

    def rate_refusal(self) -> str | None:
        """``rate_ban``, ``rate_cooldown``, or ``rate_state``. None when a send may proceed."""
        if self._conn is None:
            return "rate_state"
        try:
            reason = rate_block_reason(self._conn, self.venue, self.wall_ms())
        except sqlite3.Error:
            return "rate_state"
        return reason

    def ensure_clock(self, *, force: bool = False) -> ClockEstimate | None:
        """Return the estimate, refreshing it when it is missing, stale, or forced.

        Age is monotonic. A failed refresh does not keep a stale estimate and
        does not sign with the local clock alone.
        """
        now = self.mono_ms()
        ttl = self.settings.time_sync_min * _S_PER_MIN * _MS_PER_S
        if not force and self._estimate is not None and now - self._estimate.synced_mono_ms < ttl:
            return self._estimate
        fetched = self._fetch_time()
        if fetched is None:
            if force or self._estimate is None:
                self._estimate = None
            return None
        self._estimate = fetched
        return fetched

    def ensure_exchange_info(self, *, force: bool = False) -> _Snapshot:
        """Refresh rate limits and filters together.

        A forced refresh while the cache is still inside its TTL runs at most
        once. The next force waits until the TTL passes or the cache is stale.
        """
        now = self.mono_ms()
        ttl = self.settings.ratelimit_refresh_min * _S_PER_MIN * _MS_PER_S
        fresh = self._info is not None and self._info_mono is not None and now - self._info_mono < ttl
        if fresh and not (force and not self._force_used):
            assert self._info is not None
            return self._info
        if fresh and force:
            self._force_used = True
        body = self._public_json("/fapi/v1/exchangeInfo")
        if not isinstance(body, dict):
            if self._info is None:
                raise QuickReadError(reason_th(READ_FAIL_CLOSED))
            return self._info
        self._info = parse_exchange_info(body)
        self._info_mono = self.mono_ms()
        if not (fresh and force):
            self._force_used = False
        return self._info

    def symbol_limits(self, symbol: str) -> SymbolLimits:
        snapshot = self.ensure_exchange_info()
        found = snapshot.symbols.get(symbol.upper())
        if found is None:
            raise QuickReadError(reason_th(READ_FAIL_CLOSED))
        return found

    def rate_limits(self) -> tuple[RateLimit, ...]:
        return self.ensure_exchange_info().limits

    def signed_read(self, auth: BinanceAuth, path: str, pairs: list[tuple[str, str]]) -> Any:
        """Symbol-scoped read. ``recvWindow`` is ``quick_recv_window_ms``.

        ``-1021`` resyncs and then raises. The read is not sent again.
        """
        estimate = self.ensure_clock()
        if estimate is None:
            raise QuickReadError(NO_CLOCK_SEND, category=CLOCK)
        blocked = self._rate_error()
        if blocked is not None:
            raise blocked
        signed = sign_form(
            auth,
            pairs,
            timestamp_ms=self.wall_ms() + estimate.offset_ms,
            recv_window_ms=self.settings.recv_window_ms,
        )
        result = self._request(
            "GET",
            path,
            query=signed,
            timeout_s=self.settings.http_timeout_s,
            headers=_api_headers(auth),
        )
        decision = self._decision(result, phase="read")
        if decision is None:
            return result.body
        if decision.category == CLOCK:
            self.ensure_clock(force=True)
        raise QuickReadError(decision.reason_th, category=decision.category)

    def deliver_signed(
        self,
        *,
        method: str,
        path: str,
        signed: bytes,
        auth: BinanceAuth,
        gate_params: Mapping[str, Any],
        allow: BlockedWrite,
        read_auth: BinanceAuth | None = None,
        query_path: str | None = None,
        query_pairs: list[tuple[str, str]] | None = None,
    ) -> SignedDelivery:
        """Send ``signed`` verbatim. Refuse on rate or the venue window before the socket.

        ``-1021`` resyncs before the follow-up query. The write is not signed
        or sent again. Other post-send unknowns query once when a query path
        was provided.
        """
        blocked = self.rate_refusal()
        if blocked is not None:
            category, text = _rate_category(blocked)
            return SignedDelivery(
                False,
                OutcomeView(),
                decision_category=category,
                reason_th=text,
                refused=blocked,
            )
        refusal = gate_signed_write(method, path, gate_params, allow=allow)
        if refusal is not None:
            return SignedDelivery(
                False,
                OutcomeView(),
                decision_category="venue_window",
                reason_th=refusal,
                refused=refusal,
            )
        result = self._request(
            method,
            path,
            query=signed,
            timeout_s=self.settings.write_timeout_s,
            headers=_api_headers(auth),
        )
        decision = self._decision(result, phase="write_after_send")
        if decision is not None and decision.refresh_filters:
            self._refresh_filters()
        if decision is not None and decision.category == CLOCK:
            self.ensure_clock(force=True)
        if (
            decision is not None
            and decision.query_after
            and query_path is not None
            and query_pairs is not None
            and read_auth is not None
        ):
            queried = self._query(read_auth, query_path, query_pairs)
            if queried is not None and self._decision(queried, phase="read") is None:
                return SignedDelivery(
                    True,
                    success_view("GET", query_path, queried.body, queried.http_status),
                    body=queried.body,
                    decision_category=None,
                )
            if queried is not None:
                result = queried
        decided = None if decision is None else decision.category
        decided_text = None if decision is None else decision.reason_th
        return SignedDelivery(
            True,
            _outcome_view(method, path, result, decided),
            body=result.body,
            decision_category=decided,
            reason_th=decided_text,
        )

    def _refresh_filters(self) -> None:
        try:
            self.ensure_exchange_info(force=True)
        except QuickReadError:
            return

    def _query(self, auth: BinanceAuth, path: str, pairs: list[tuple[str, str]]) -> HttpResult | None:
        estimate = self._estimate
        if estimate is None:
            return None
        blocked = self.rate_refusal()
        if blocked is not None:
            return None
        signed = sign_form(
            auth,
            pairs,
            timestamp_ms=self.wall_ms() + estimate.offset_ms,
            recv_window_ms=self.settings.recv_window_ms,
        )
        return self._request(
            "GET",
            path,
            query=signed,
            timeout_s=self.settings.http_timeout_s,
            headers=_api_headers(auth),
        )

    def _fetch_time(self) -> ClockEstimate | None:
        if self.rate_refusal() is not None:
            return None
        t_send_wall = self.wall_ms()
        t_send_mono = self.mono_ms()
        result = self._request(
            "GET",
            "/fapi/v1/time",
            query=None,
            timeout_s=self.settings.http_timeout_s,
            headers=None,
        )
        t_recv_wall = self.wall_ms()
        t_recv_mono = self.mono_ms()
        if self._decision(result, phase="read") is not None or not isinstance(result.body, dict):
            return None
        server = result.body.get("serverTime")
        if type(server) is not int:
            return None
        return clock_offset(server, t_send_wall, t_recv_wall, t_send_mono, t_recv_mono)

    def _public_json(self, path: str) -> Any:
        blocked = self._rate_error()
        if blocked is not None:
            raise blocked
        result = self._request(
            "GET",
            path,
            query=None,
            timeout_s=self.settings.http_timeout_s,
            headers=None,
        )
        decision = self._decision(result, phase="read")
        if decision is not None:
            raise QuickReadError(decision.reason_th, category=decision.category)
        return result.body

    def _rate_error(self) -> QuickReadError | None:
        token = self.rate_refusal()
        if token is None:
            return None
        category, text = _rate_category(token)
        return QuickReadError(text, category=category)

    def _decision(self, result: HttpResult, *, phase: Phase) -> Any:
        if result.transport is None and is_success(result.http_status, result.code):
            return None
        return classify_exchange_error(
            phase=phase,
            http_status=result.http_status,
            code=result.code,
            transport=result.transport,
            not_found=result.http_status == 404,
            reject_codes=self.settings.reject_codes,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: bytes | None,
        timeout_s: int,
        headers: dict[str, str] | None,
    ) -> HttpResult:
        assert_no_ledger_io("quick_transport_send")
        url = _join(self.base_url, path, query)
        try:
            response = self._client.request(method, url, headers=headers, timeout=float(timeout_s))
        except httpx.TimeoutException:
            return HttpResult(handed_off=True, transport="timeout")
        except httpx.RequestError:
            return HttpResult(handed_off=True, transport="connect")
        body = _json_body(response)
        self._observe(response, body)
        return HttpResult(
            handed_off=True,
            http_status=response.status_code,
            body=body,
            code=binance_code(body),
        )

    def _observe(self, response: httpx.Response, body: Any) -> None:
        if self._conn is None:
            return
        code = binance_code(body)
        limited = response.status_code in {_HTTP_BAN, _HTTP_TOO_MANY} or code == _TOO_MANY
        limits = () if self._info is None else self._info.limits
        windows = windows_from_headers(response.headers, limits=limits, account_fp=self.account_fp)
        if not windows and not limited:
            return
        record_rate_observation(
            self._conn,
            venue=self.venue,
            now_ms=self.wall_ms(),
            windows=windows,
            http_status=response.status_code,
            code=code,
            retry_after_s=_retry_after(response.headers.get("Retry-After")),
            alert=self._alert,
        )


def _join(base_url: str, path: str, query: bytes | None) -> str:
    root = base_url.rstrip("/")
    if query is None:
        return f"{root}{path}"
    return f"{root}{path}?{query.decode('ascii')}"


def _api_headers(auth: BinanceAuth) -> dict[str, str]:
    return {"X-MBX-APIKEY": auth.api_key}


def _wall_clock() -> int:
    return int(time.time() * _MS_PER_S)


def _mono_clock() -> int:
    return int(time.monotonic() * _MS_PER_S)
