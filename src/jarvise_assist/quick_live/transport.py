"""Quick HTTP transport. Own signer, own client, own clock.

Signs with the public ``sign_payload`` path (``signature_for_query``). Does not
import the Main trade client or any private helper from ``execute``.

A signed write builds the query once. Those bytes are the bytes that are
hashed and the bytes on the wire. Nothing re-encodes them and nothing signs
them again.

The total write deadline (``quick_write_timeout_s``) is checked after the
response, on the monotonic clock. It is post-hoc, not a hard cut-off of the
socket: httpx timeouts are per phase, so a slow reply can outlast the
deadline. A reply that arrives past the deadline is ``timeout``, which is
UNKNOWN, then one query by client id when that call has a query path. A
success inside the deadline is ingested normally, including one that is late
for ``recvWindow``. Leverage and marginType have no query path, so a timeout
on those stays UNKNOWN_HELD until the next authoritative read.

``/fapi/v1/time`` and ``/fapi/v1/exchangeInfo`` are unsigned. Signed calls use
``recvWindow`` from settings. The monotonic clock decides whether an estimate
is stale and whether a lease still has time. Wall time is only the timestamp
math.

No network call runs inside a ledger ``BEGIN IMMEDIATE``.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

import httpx

from jarvise_assist import venue_window
from jarvise_assist.quick_live.errors import (
    BANNED,
    CLOCK,
    MAX_DIGIT_CHARS,
    RATE_COOLDOWN,
    READ_FAIL_CLOSED,
    UNKNOWN,
    Phase,
    binance_code,
    classify_exchange_error,
    is_success,
    reason_th,
)
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.ledger import (
    AlertHook,
    LedgerResult,
    RateWindow,
    assert_no_ledger_io,
    exchange_limit_until_ms,
    rate_block_reason,
    record_rate_observation,
)
from jarvise_assist.quick_live.order_answer import validated_lookup
from jarvise_assist.quick_live.settings_inert import inert_int
from jarvise_assist.quick_live.transport_settings import TransportSettings, resolve_transport_settings
from jarvise_assist.venue_window import PROBE_NAME, BlockedWrite, gate_signed_write
from jarvise_exchange.binance_spot import BinanceAuth, signature_for_query

logger = logging.getLogger(__name__)

# Unit conversions, not policy thresholds.
_MS_PER_S = 1000
_S_PER_MIN = 60
_S_PER_HOUR = 3600
_S_PER_DAY = 86400
_HEADER_UNIT_S = {"S": 1, "M": _S_PER_MIN, "H": _S_PER_HOUR, "D": _S_PER_DAY}
_INFO_UNIT_S = {"SECOND": 1, "MINUTE": _S_PER_MIN, "HOUR": _S_PER_HOUR, "DAY": _S_PER_DAY}
_HEADER_INTERVAL = re.compile(r"^([0-9]+)([SMHD])$")
_TOO_MANY = -1003
_HTTP_BAN = 418
_HTTP_TOO_MANY = 429
_WEIGHT = "REQUEST_WEIGHT"
_ORDERS = "ORDERS"

NO_CLOCK_ENTRY = "ยังไม่มีเวลาตลาด — ไม่เปิดไม้ใหม่"
NO_CLOCK_SEND = "ยังไม่มีเวลาตลาด — ไม่ส่งคำสั่ง"
SKEW_ENTRY = "นาฬิกาคลาดเกินเกณฑ์ — ไม่เปิดไม้ใหม่"
SYMBOL_REQUIRED = "ต้องระบุสัญลักษณ์ — ไม่ได้อ่านทั้งบัญชี"
PROBE_ALLOW_REFUSED = "โพรบใช้ได้เฉพาะเดโม — ไม่ส่งคำสั่ง"
ALLOW_VENUE_REFUSED = "บัญชีของคำสั่งไม่ตรงกับช่องทาง — ไม่ส่งคำสั่ง"
STALE_EXINFO_ALERT = "ข้อมูลสัญญาเก่า — ใช้ค่าที่จำไว้เพื่อปกป้องหรือปิดไม้"
STALE_CLOCK_ALERT = "เวลาตลาดเก่า — ใช้ค่าที่จำไว้เพื่อปกป้องหรือปิดไม้"

# Demo and live futures hosts. The same literals as ``execute.DEMO_FAPI_BASE``
# and ``futures.FAPI_BASE`` (what ``trade_base_url`` returns). The transport
# does not import the Main trade client.
DEMO_FAPI_BASE = "https://demo-fapi.binance.com"
LIVE_FAPI_BASE = "https://fapi.binance.com"
# SQLite stores a signed 64-bit integer. A larger header is not a rate window.
_HEADER_INT_MAX = 2**63 - 1
_IP_SCOPE_ID = "quick"
_LIFECYCLE_PATHS = frozenset({"/fapi/v1/leverage", "/fapi/v1/marginType"})
_PUBLIC_READ_PATHS = frozenset(
    {
        "/fapi/v1/klines",
        "/fapi/v1/ticker/bookTicker",
        "/fapi/v1/ticker/price",
        "/fapi/v1/premiumIndex",
        "/fapi/v1/time",
        "/fapi/v1/exchangeInfo",
    }
)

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
    """A read failed closed. Nothing was treated as a successful snapshot.

    ``code`` and ``http_status`` are set when the exchange body had them.
    Both default to ``None``, so existing callers are unchanged. A query
    treats ``-2011``, ``-2013``, and HTTP 404 as not found.
    """

    def __init__(
        self,
        reason_th: str,
        *,
        category: str = READ_FAIL_CLOSED,
        code: int | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(category, sent=False, reason_th=reason_th, category=category)
        self.code = code
        self.http_status = http_status


@dataclass(frozen=True)
class ClockEstimate:
    """One in-process offset. Not stored. ``synced_mono_ms`` ages it.

    ``synced_wall_ms`` is the wall clock at the sample. The signed timestamp
    walks forward on the monotonic clock from that pair, so a later wall step
    does not move it.
    """

    offset_ms: int
    uncertainty_ms: int
    rtt_ms: int
    server_ms: int
    synced_mono_ms: int
    synced_wall_ms: int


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
class PreparedWrite:
    """The network inputs captured before this close or trim's sizing checkpoint."""

    clock: ClockEstimate
    info: _Snapshot
    mirror: str

    def window_refusal(self, allow: BlockedWrite) -> str | None:
        # Only for a checked reduce-only market order. The authoritative DB is
        # still checked at both write gates. Redis was read before the checkpoint.
        state = venue_window.combine_states(
            venue_window.db_contribution(venue_window.read_db_window()), self.mirror
        )
        if state == "blocked" and not venue_window.blocked_write_allowed(allow):
            return venue_window.VENUE_WINDOW_MSG
        return None


@dataclass(frozen=True)
class HttpResult:
    handed_off: bool
    http_status: int | None = None
    body: Any = None
    code: int | None = None
    transport: str | None = None
    headers_unparsed: bool = False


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
        synced_wall_ms=t_recv_wall,
    )


def _mono_elapsed(estimate: ClockEstimate, mono_now: int) -> int:
    elapsed = mono_now - estimate.synced_mono_ms
    if elapsed < 0:
        return 0
    return elapsed


def signing_timestamp_ms(estimate: ClockEstimate, mono_now: int) -> int:
    """Exchange timestamp anchored to the sync sample, not the current wall clock."""
    return estimate.synced_wall_ms + _mono_elapsed(estimate, mono_now) + estimate.offset_ms


def wall_step_ms(estimate: ClockEstimate, *, wall_now: int, mono_now: int) -> int:
    """How far the wall clock has moved from the monotonic elapsed since sync."""
    expected = estimate.synced_wall_ms + _mono_elapsed(estimate, mono_now)
    return abs(wall_now - expected)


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
    digits = match.group(1)
    if len(digits) > MAX_DIGIT_CHARS:
        return None
    count = int(digits)
    if count <= 0:
        return None
    return count * _HEADER_UNIT_S[match.group(2)]


def _header_int(raw: str) -> int | None:
    """A non-negative ASCII header integer that fits in SQLite.

    Anything else is ignored. A non-ASCII digit raises ``ValueError`` and
    ``int`` is not called on it. A digit string longer than
    ``MAX_DIGIT_CHARS`` is unparsable and returns None. That constant is a
    parsing bound, the same width as a signed 64-bit integer, not a policy.
    """
    text = raw.strip()
    if not text.isascii():
        if any(ch.isdigit() for ch in text):
            raise ValueError("non-ascii digits")
        return None
    if not text.isdigit() or len(text) > MAX_DIGIT_CHARS:
        return None
    value = int(text)
    if value > _HEADER_INT_MAX:
        return None
    return value


def _retry_after(raw: str | None) -> int | None:
    """Integer seconds. An HTTP-date or an out-of-range value is ignored."""
    if raw is None:
        return None
    return _header_int(raw)


def _info_interval_s(row: Mapping[str, Any]) -> int | None:
    unit = str(row.get("interval") or "").upper()
    if unit not in _INFO_UNIT_S:
        return None
    raw = row.get("intervalNum")
    if type(raw) is str:
        text = raw.strip()
        if not text.isascii() or not text.isdigit() or len(text) > MAX_DIGIT_CHARS:
            return None
        count = int(text)
    elif type(raw) is int:
        count = raw
    else:
        return None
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

    A header whose exchange limit is not cached yet is skipped. No limit is
    invented from the used count. A garbled or oversized used count is ignored
    for the window. A cooldown or ban with no header window is recorded
    separately and does not use this function.
    """
    found: list[RateWindow] = []
    for key, value in headers.items():
        name = key.upper()
        if name.startswith("X-MBX-USED-WEIGHT-"):
            suffix = name.removeprefix("X-MBX-USED-WEIGHT-")
            scope, scope_id, kind = "ip", _IP_SCOPE_ID, "ip_weight"
        elif name.startswith("X-MBX-ORDER-COUNT-"):
            suffix = name.removeprefix("X-MBX-ORDER-COUNT-")
            scope, scope_id, kind = "account", account_fp or _IP_SCOPE_ID, "account_orders"
        else:
            continue
        interval = _interval_from_header(suffix)
        used = _header_int(value)
        if interval is None or used is None:
            continue
        limit_value = _match_limit(limits, kind, interval)
        if limit_value is None or limit_value <= 0:
            continue
        found.append(RateWindow(scope, scope_id, kind, interval, limit_value, used, cost=0))
    return tuple(found)


def checked_allow(
    allow: BlockedWrite,
    *,
    base_url: str,
    venue: str,
    trade_key: str | None,
    read_key: str | None,
) -> BlockedWrite | str:
    """Refuse a probe allow off the demo host, and a venue that is not ours.

    Trade and read fingerprints are taken from this transport's keys. The
    caller's copies are not trusted. A refusal is Thai text.
    """
    if allow.venue is not None and allow.venue != venue:
        return ALLOW_VENUE_REFUSED
    if allow.probe == PROBE_NAME and (base_url != DEMO_FAPI_BASE or venue != "demo"):
        return PROBE_ALLOW_REFUSED
    trade_fp = allow.trade_key_fp
    read_fp = allow.read_key_fp
    if trade_key is not None:
        trade_fp = key_fingerprint(venue, trade_key)
    if read_key is not None:
        read_fp = key_fingerprint(venue, read_key)
    return BlockedWrite(
        origin=allow.origin,
        venue=allow.venue,
        trade_key_fp=trade_fp,
        read_key_fp=read_fp,
        expected_trade_fp=allow.expected_trade_fp,
        expected_read_fp=allow.expected_read_fp,
        probe=allow.probe,
    )


def _rate_category(token: str) -> tuple[str, str]:
    if token == "rate_ban":
        return BANNED, reason_th(BANNED)
    if token == "rate_cooldown":
        return RATE_COOLDOWN, reason_th(RATE_COOLDOWN)
    return READ_FAIL_CLOSED, reason_th(READ_FAIL_CLOSED)


def _explicit_status(body: Mapping[str, Any]) -> str | None:
    """``status`` when that key is present, otherwise ``algoStatus``.

    A present ``status`` wins even when it is empty, matching the ledger. An
    algo order often has only ``algoStatus``.
    """
    raw = body.get("status") if "status" in body else body.get("algoStatus")
    if type(raw) is str and raw.strip() != "":
        return raw.strip().upper()
    return None


def _id_echo(body: Mapping[str, Any]) -> bool:
    """True when the body echoes a positive ``orderId`` or ``algoId``."""
    for key in ("orderId", "algoId"):
        raw = body.get(key)
        if type(raw) is int and raw > 0:
            return True
        if type(raw) is str:
            text = raw.strip()
            if len(text) > MAX_DIGIT_CHARS or not text.isascii() or not text.isdigit():
                continue
            if int(text) > 0:
                return True
    return False


def success_view(method: str, path: str, body: Any, http_status: int | None) -> OutcomeView:
    """Map an accepted body to a fence view.

    A body that is not a dict is not an acknowledgement. The caller queries
    by client id and the fence keeps the attempt unknown. ``status`` is used
    when present, otherwise ``algoStatus``. ``NEW`` needs an echoed id or an
    explicit status. A cancel needs a status or an id echo. Leverage and
    margin are accepted only when the body is a dict.
    """
    if not isinstance(body, dict):
        return OutcomeView(transport="lost", http_status=http_status)
    status = _explicit_status(body)
    if status is not None:
        return OutcomeView(status=status, http_status=http_status)
    if path in _LIFECYCLE_PATHS:
        return OutcomeView(status="FILLED", http_status=http_status)
    if method.upper() == "DELETE":
        if _id_echo(body):
            return OutcomeView(status="CANCELED", http_status=http_status)
        return OutcomeView(transport="lost", http_status=http_status)
    if _id_echo(body):
        return OutcomeView(status="NEW", http_status=http_status)
    return OutcomeView(transport="lost", http_status=http_status)


def _outcome_view(method: str, path: str, result: HttpResult, category: str | None) -> OutcomeView:
    if category is None:
        return success_view(method, path, result.body, result.http_status)
    if category == "TERMINAL_REJECT":
        return OutcomeView(status="REJECTED", code=result.code, http_status=result.http_status)
    if category in {"STOP_WOULD_TRIGGER", "REDUCE_ONLY_REJECTED"}:
        return OutcomeView(code=result.code, http_status=result.http_status)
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


def require_venue_host(venue: str, base_url: str) -> None:
    """Refuse a venue that is not bound to its Binance USDⓈ-M host.

    ``demo`` is only ``DEMO_FAPI_BASE``. ``live`` is only ``LIVE_FAPI_BASE``.
    The demo host, any other host, and any other venue are refused.
    """
    if venue == "demo" and base_url == DEMO_FAPI_BASE:
        return
    if venue == "live" and base_url == LIVE_FAPI_BASE:
        return
    raise ValueError("venue host")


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
        require_venue_host(venue, base_url)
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
        self._last_clock: ClockEstimate | None = None
        self._info: _Snapshot | None = None
        self._info_mono: int | None = None
        self._info_fail_mono: int | None = None
        self._force_used = False
        self._local_hold: tuple[str, int] | None = None
        self._stale_alert_at: dict[tuple[str, str], int] = {}

    def wall_ms(self) -> int:
        return self._wall()

    def mono_ms(self) -> int:
        return self._mono()

    @property
    def estimate(self) -> ClockEstimate | None:
        return self._estimate

    def rate_refusal(self) -> str | None:
        """``rate_ban``, ``rate_cooldown``, or ``rate_state``. None when a send may proceed."""
        local = self._local_refusal()
        if local is not None:
            return local
        if self._conn is None:
            return "rate_state"
        try:
            reason = rate_block_reason(self._conn, self.venue, self.wall_ms())
        except sqlite3.Error:
            return "rate_state"
        return reason

    def rate_error(self) -> QuickReadError | None:
        """Rate refusal for one read, or None when the read may proceed.

        ``QuickLedgerReader.server_time_ms`` uses this. It is the same check
        that runs before a public or signed read.
        """
        return self._rate_error()

    def timestamp_ms(self, estimate: ClockEstimate) -> int:
        """Signed timestamp for ``estimate`` at the current monotonic time."""
        return signing_timestamp_ms(estimate, self.mono_ms())

    def _clock_ttl_ms(self) -> int:
        return self.settings.time_sync_min * _S_PER_MIN * _MS_PER_S

    def _clock_within_ttl(self, estimate: ClockEstimate) -> bool:
        return self.mono_ms() - estimate.synced_mono_ms < self._clock_ttl_ms()

    def _clock_stepped(self, estimate: ClockEstimate) -> bool:
        step = wall_step_ms(estimate, wall_now=self.wall_ms(), mono_now=self.mono_ms())
        return step > self.settings.max_clock_skew_ms

    def prepared_clock(self, prepared: PreparedWrite | None) -> ClockEstimate | None:
        """Cache-only dispatch check. A replacement sample belongs to a different preparation."""
        if (
            prepared is None
            or prepared.clock is not self._estimate
            or prepared.info is not self._info
            or not self._info_fresh(self.mono_ms())
            or not self._clock_within_ttl(prepared.clock)
            or self._clock_stepped(prepared.clock)
        ):
            return None
        return prepared.clock

    def ensure_clock(self, *, force: bool = False, allow_stale: bool = False) -> ClockEstimate | None:
        """Return the estimate, refreshing it when it is missing, stale, stepped, or forced.

        Age is monotonic. A failed refresh past the TTL drops the fresh estimate
        so an entry cannot sign with it. A protective leg may still use the last
        sample while it is inside ``quick_protect_stale_clock_max_min``. A wall
        step larger than ``quick_max_clock_skew_ms`` forces a resync.
        """
        now_fresh = (
            self._estimate is not None
            and self._clock_within_ttl(self._estimate)
            and not self._clock_stepped(self._estimate)
        )
        if not force and now_fresh:
            return self._estimate
        if self.rate_refusal() is not None:
            if now_fresh and self._estimate is not None:
                return self._estimate
            if allow_stale:
                return self._stale_clock()
            return None
        fetched = self._fetch_time()
        if fetched is None:
            if self._estimate is not None:
                self._last_clock = self._estimate
            self._estimate = None
            if allow_stale:
                return self._stale_clock()
            return None
        self._estimate = fetched
        self._last_clock = fetched
        return fetched

    def _stale_clock(self) -> ClockEstimate | None:
        stale = self._last_clock
        if stale is None:
            return None
        max_ms = self.settings.protect_stale_clock_max_min * _S_PER_MIN * _MS_PER_S
        if self.mono_ms() - stale.synced_mono_ms > max_ms:
            return None
        self._alert_protect(STALE_CLOCK_ALERT, "clock")
        return stale

    def _info_fresh(self, now: int) -> bool:
        ttl = self.settings.ratelimit_refresh_min * _S_PER_MIN * _MS_PER_S
        return self._info is not None and self._info_mono is not None and now - self._info_mono < ttl

    def ensure_exchange_info(self, *, force: bool = False, allow_stale: bool = False) -> _Snapshot:
        """Refresh rate limits and filters together.

        A forced refresh while the cache is still inside its TTL runs at most
        once. The next force waits until the TTL passes or the cache is stale.
        After the TTL, a failed body, a non-dict body, or a dict without a
        non-empty ``symbols`` list is not treated as fresh and does not
        replace a previous good cache. That failure starts
        ``quick_exchange_info_fail_backoff_s``. Until it ends, no caller
        fetches again. A strict caller fails closed. A protective caller may
        keep the previous cache inside ``quick_protect_stale_exinfo_max_min``.
        """
        now = self.mono_ms()
        fresh = self._info_fresh(now)
        if fresh and not (force and not self._force_used):
            assert self._info is not None
            return self._info
        if self._info_fail_blocked(now):
            if fresh and self._info is not None:
                return self._info
            return self._info_after_failure(fresh=False, allow_stale=allow_stale)
        if self.rate_refusal() is not None:
            return self._info_after_failure(fresh=fresh, allow_stale=allow_stale)
        if fresh and force:
            self._force_used = True
        try:
            body = self._public_json("/fapi/v1/exchangeInfo")
        except QuickReadError:
            return self._failed_info(fresh=fresh, allow_stale=allow_stale)
        if not isinstance(body, dict):
            return self._failed_info(fresh=fresh, allow_stale=allow_stale)
        symbols = body.get("symbols")
        parsed = parse_exchange_info(body)
        if not isinstance(symbols, list) or not symbols or not parsed.symbols:
            return self._failed_info(fresh=fresh, allow_stale=allow_stale)
        self._info = parsed
        self._info_mono = self.mono_ms()
        self._info_fail_mono = None
        if not (fresh and force):
            self._force_used = False
        return self._info

    def _info_fail_blocked(self, now: int) -> bool:
        failed = self._info_fail_mono
        if failed is None:
            return False
        window_ms = self.settings.exchange_info_fail_backoff_s * _MS_PER_S
        return now - failed < window_ms

    def _failed_info(self, *, fresh: bool, allow_stale: bool) -> _Snapshot:
        self._info_fail_mono = self.mono_ms()
        return self._info_after_failure(fresh=fresh, allow_stale=allow_stale)

    def _info_after_failure(self, *, fresh: bool, allow_stale: bool) -> _Snapshot:
        if fresh and self._info is not None:
            return self._info
        if allow_stale and self._info is not None and self._info_mono is not None:
            max_ms = self.settings.protect_stale_exinfo_max_min * _S_PER_MIN * _MS_PER_S
            if self.mono_ms() - self._info_mono <= max_ms:
                self._alert_protect(STALE_EXINFO_ALERT, "exchangeInfo")
                return self._info
        raise QuickReadError(reason_th(READ_FAIL_CLOSED))

    def _alert_protect(self, text: str, op: str) -> None:
        """Alert at most once per ``quick_protect_stale_alert_min`` for this venue and kind."""
        key = (self.venue, op)
        now = self.mono_ms()
        window_ms = self.settings.protect_stale_alert_min * _S_PER_MIN * _MS_PER_S
        last = self._stale_alert_at.get(key)
        if last is not None and now - last < window_ms:
            return
        self._stale_alert_at[key] = now
        logger.warning("%s", text)
        self._notify_alert("protect_stale", {"op": op, "reason": text})

    def symbol_limits(self, symbol: str, *, allow_stale: bool = False) -> SymbolLimits:
        snapshot = self.ensure_exchange_info(allow_stale=allow_stale)
        found = snapshot.symbols.get(symbol.upper())
        if found is None:
            raise QuickReadError(reason_th(READ_FAIL_CLOSED))
        return found

    def rate_limits(self) -> tuple[RateLimit, ...]:
        return self.ensure_exchange_info().limits

    def signed_read(
        self,
        auth: BinanceAuth,
        path: str,
        pairs: list[tuple[str, str]],
        *,
        allow_stale: bool = False,
        timeout_s: int | None = None,
    ) -> Any:
        """Symbol-scoped read. ``recvWindow`` is ``quick_recv_window_ms``.

        ``-1021`` resyncs and then raises. The read is not sent again.
        ``allow_stale`` may use the protective clock bound. The default is strict.
        ``timeout_s`` overrides ``quick_http_timeout_s`` for this read only.
        ``None`` keeps that setting.
        """
        estimate = self.ensure_clock(allow_stale=allow_stale)
        if estimate is None:
            raise QuickReadError(NO_CLOCK_SEND, category=CLOCK)
        blocked = self._rate_error()
        if blocked is not None:
            raise blocked
        signed = sign_form(
            auth,
            pairs,
            timestamp_ms=self.timestamp_ms(estimate),
            recv_window_ms=self.settings.recv_window_ms,
        )
        chosen = self.settings.http_timeout_s if timeout_s is None else timeout_s
        result = self._request(
            "GET",
            path,
            query=signed,
            timeout_s=chosen,
            headers=_api_headers(auth),
        )
        if not result.handed_off:
            blocked = self._rate_error()
            if blocked is not None:
                raise blocked
            raise QuickReadError(reason_th(READ_FAIL_CLOSED))
        decision = self._decision(result, phase="read")
        if decision is None:
            if result.headers_unparsed:
                raise QuickReadError(reason_th(READ_FAIL_CLOSED))
            return result.body
        if decision.category == CLOCK:
            self.ensure_clock(force=True)
        raise QuickReadError(
            decision.reason_th,
            category=decision.category,
            code=result.code,
            http_status=result.http_status,
        )

    def public_read(
        self,
        path: str,
        pairs: Sequence[tuple[str, str]] = (),
        *,
        timeout_s: int | None = None,
    ) -> Any:
        """Unsigned GET. Any path outside the public allow-list raises before I/O.

        No API key, signature, or timestamp. Query pairs are encoded in sorted
        order. Rate observation, the local hold, ``headers_unparsed``, and the
        read decision match ``_public_json``. ``timeout_s`` overrides
        ``quick_http_timeout_s`` for this read only.
        """
        if path not in _PUBLIC_READ_PATHS:
            raise QuickReadError(reason_th(READ_FAIL_CLOSED))
        query: bytes | None = None
        if pairs:
            ordered = sorted((key, value) for key, value in pairs)
            query = urlencode(ordered).encode("ascii")
        chosen = self.settings.http_timeout_s if timeout_s is None else timeout_s
        blocked = self._rate_error()
        if blocked is not None:
            raise blocked
        result = self._request("GET", path, query=query, timeout_s=chosen, headers=None)
        decision = self._decision(result, phase="read")
        if decision is None and result.headers_unparsed:
            raise QuickReadError(reason_th(READ_FAIL_CLOSED))
        if decision is not None:
            raise QuickReadError(
                decision.reason_th,
                category=decision.category,
                code=result.code,
                http_status=result.http_status,
            )
        return result.body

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
        prepared: PreparedWrite | None = None,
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
        checked = checked_allow(
            allow,
            base_url=self.base_url,
            venue=self.venue,
            trade_key=auth.api_key,
            read_key=None if read_auth is None else read_auth.api_key,
        )
        if isinstance(checked, str):
            return SignedDelivery(
                False,
                OutcomeView(),
                decision_category="venue_window",
                reason_th=checked,
                refused=checked,
            )
        if prepared is not None:
            if self.prepared_clock(prepared) is None:
                return SignedDelivery(
                    False, OutcomeView(), decision_category=CLOCK, refused="clock", reason_th=reason_th(CLOCK)
                )
            refusal = (
                prepared.window_refusal(checked)
                if venue_window.classify_signed_write(method, path, gate_params) == "protective"
                else venue_window.VENUE_WINDOW_MSG
            )
        else:
            refusal = gate_signed_write(method, path, gate_params, allow=checked)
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
            total_ms=self.settings.write_timeout_s * _MS_PER_S,
        )
        if not result.handed_off:
            token = self.rate_refusal() or "rate_state"
            category, text = _rate_category(token)
            return SignedDelivery(
                False,
                OutcomeView(),
                decision_category=category,
                reason_th=text,
                refused=token,
            )
        if method.upper() == "POST" and path == "/fapi/v1/marginType" and result.code == -4046:
            # Already isolated. This code is success only on the margin-type path.
            return SignedDelivery(
                True,
                OutcomeView(status="FILLED", code=-4046, http_status=result.http_status),
                body=result.body,
                decision_category=None,
            )
        decision = self._decision(result, phase="write_after_send")
        if decision is not None and decision.refresh_filters:
            self._refresh_filters()
        if decision is not None and decision.category == CLOCK:
            self.ensure_clock(force=True)
        lost_body = (
            decision is None
            and success_view(method, path, result.body, result.http_status).transport == "lost"
        )
        wants_query = lost_body or (decision is not None and decision.query_after)
        if wants_query and query_path is not None and query_pairs is not None and read_auth is not None:
            queried = self._query(read_auth, query_path, query_pairs)
            if queried is not None and self._decision(queried, phase="read") is None:
                answer = validated_lookup(queried.body, query_pairs)
                if answer is not None:
                    viewed = success_view("GET", query_path, answer, queried.http_status)
                    return SignedDelivery(True, viewed, body=answer, decision_category=None)
            if lost_body:
                return SignedDelivery(
                    True,
                    OutcomeView(transport="lost", http_status=result.http_status, code=result.code),
                    body=result.body,
                    decision_category=UNKNOWN,
                    reason_th=reason_th(UNKNOWN),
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
        if estimate is None or not self._clock_within_ttl(estimate) or self._clock_stepped(estimate):
            return None
        blocked = self.rate_refusal()
        if blocked is not None:
            return None
        signed = sign_form(
            auth,
            pairs,
            timestamp_ms=self.timestamp_ms(estimate),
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
        if decision is None and result.headers_unparsed:
            raise QuickReadError(reason_th(READ_FAIL_CLOSED))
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
        total_ms: int | None = None,
    ) -> HttpResult:
        assert_no_ledger_io("quick_transport_send", self._conn)
        if self.rate_refusal() is not None:
            return HttpResult(handed_off=False)
        url = _join(self.base_url, path, query)
        started = self.mono_ms()
        try:
            response = self._client.request(method, url, headers=headers, timeout=_phase_timeout(timeout_s))
        except httpx.TimeoutException:
            return HttpResult(handed_off=True, transport="timeout")
        except httpx.RequestError:
            return HttpResult(handed_off=True, transport="connect")
        body = _json_body(response)
        unparsed = self._observe(response, body)
        over = total_ms is not None and self.mono_ms() - started > total_ms
        return HttpResult(
            handed_off=True,
            http_status=response.status_code,
            body=body,
            code=binance_code(body),
            transport="timeout" if over else None,
            headers_unparsed=unparsed,
        )

    def _fallback_weight_window(self) -> RateWindow:
        """1-minute IP weight window used when a limit reply has no header window."""
        limit: int | None = None
        if self._info is not None:
            for item in self._info.limits:
                if item.kind == _WEIGHT and item.interval_s == _S_PER_MIN:
                    limit = item.limit_value
                    break
        return RateWindow("ip", _IP_SCOPE_ID, "ip_weight", _S_PER_MIN, limit, 0)

    def _arm_local_hold(self, *, banned: bool, retry_after_s: int | None, window: RateWindow) -> None:
        try:
            until = exchange_limit_until_ms(
                self._conn,
                venue=self.venue,
                now_ms=self.wall_ms(),
                window=window,
                ban=banned,
                retry_after_s=retry_after_s,
            )
        except (sqlite3.Error, ValueError, ArithmeticError):
            seconds = inert_int("quick_ban_default_s" if banned else "quick_backoff_s")
            until = self.wall_ms() + seconds * _MS_PER_S
        kind = "rate_ban" if banned else "rate_cooldown"
        current = self._local_hold
        if current is not None and self.wall_ms() < current[1]:
            if current[0] == "rate_ban":
                kind = "rate_ban"
            if current[1] > until:
                until = current[1]
        self._local_hold = (kind, until)

    def _local_refusal(self) -> str | None:
        hold = self._local_hold
        if hold is None:
            return None
        if self.wall_ms() >= hold[1]:
            self._local_hold = None
            return None
        return hold[0]

    def _notify_alert(self, kind: str, payload: dict[str, str]) -> None:
        """Run the owner hook. A raising hook is logged by class name and ignored."""
        if self._alert is None:
            return
        try:
            self._alert(kind, payload)
        except Exception as exc:
            logger.warning("%s", type(exc).__name__)

    def _observe(self, response: httpx.Response, body: Any) -> bool:
        """Record rate headers. Returns True when a header could not be parsed.

        A non-ASCII digit in a header raises before ``int`` and is caught
        here. On 418, 429, or a parsed ``-1003`` the local hold is still
        armed and this returns False. Any other parse failure returns True
        and does not raise. ``signed_read`` and ``_public_json`` turn that
        into ``QuickReadError``. A write, a follow-up query, and ``/time``
        keep the body. A failed record of a normal reply returns False, does
        not escape, and does not arm a hold.
        """
        status = response.status_code
        banned = status == _HTTP_BAN
        status_limited = banned or status == _HTTP_TOO_MANY
        code: int | None = None
        windows: tuple[RateWindow, ...] = ()
        retry_after_s: int | None = None
        limited = status_limited
        parsed = False
        result = LedgerResult(True, "empty")
        try:
            code = binance_code(body)
            limited = status_limited or code == _TOO_MANY
            limits = () if self._info is None else self._info.limits
            windows = windows_from_headers(response.headers, limits=limits, account_fp=self.account_fp)
            if limited and not windows:
                windows = (self._fallback_weight_window(),)
            retry_after_s = _retry_after(response.headers.get("Retry-After"))
            parsed = True
            if self._conn is None:
                if limited:
                    self._arm_local_hold(banned=banned, retry_after_s=retry_after_s, window=windows[0])
                return False
            if not windows and not limited:
                return False
            result = record_rate_observation(
                self._conn,
                venue=self.venue,
                now_ms=self.wall_ms(),
                windows=windows,
                http_status=status,
                code=code,
                retry_after_s=retry_after_s,
                alert=self._notify_alert,
            )
        except (sqlite3.Error, ValueError, ArithmeticError):
            limited = status_limited or code == _TOO_MANY
            if limited:
                if not windows:
                    windows = (self._fallback_weight_window(),)
                self._arm_local_hold(banned=banned, retry_after_s=retry_after_s, window=windows[0])
                return False
            if not parsed:
                return True
            return False
        if not limited:
            return False
        if result.ok:
            self._local_hold = None
            return False
        self._arm_local_hold(banned=banned, retry_after_s=retry_after_s, window=windows[0])
        return False


def _phase_timeout(seconds: int) -> httpx.Timeout:
    """One budget on every httpx phase.

    Writes also check the monotonic total after the response. That check is
    post-hoc: a slow phase can finish after ``quick_write_timeout_s``.
    """
    value = float(seconds)
    return httpx.Timeout(connect=value, read=value, write=value, pool=value)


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


def open_telegram_client(timeout_s: float) -> httpx.Client:
    """One client for a Telegram send. The caller closes it."""
    return httpx.Client(timeout=timeout_s)
