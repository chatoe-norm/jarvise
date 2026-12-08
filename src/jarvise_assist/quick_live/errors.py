"""Quick error table. Pure: no I/O and no retry.

The total write deadline is checked after the response comes back. It is
post-hoc, not a hard cut-off: httpx timeouts are per phase, so a slow reply
can outlast ``quick_write_timeout_s``. The transport then marks that reply
``timeout``. That is UNKNOWN, and a query follows when the call has a query
path. A success that arrives within the deadline is ingested as that body,
including one that is late for ``recvWindow``. Leverage and marginType have
no query path, so a timeout on those stays UNKNOWN_HELD until the next
authoritative read. Nothing here offers a retry.

``write_before_send`` means the bytes were not handed to the socket.
``write_after_send`` means they were. An unlisted code, a 5xx, a timeout, a
connect failure, ``-1006``/``-1007``, HTTP 503, or NOT_FOUND is UNKNOWN only
after the send. Before the send those are ``NOT_SENT``.

On a read, ``-1021``, ``429``/``-1003``, and ``418`` keep their categories so
the caller can resync or record the limit. Every other read error is
``READ_FAIL_CLOSED``. The caller still refuses the read in every category.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Phase = Literal["read", "write_before_send", "write_after_send"]

TERMINAL_REJECT = "TERMINAL_REJECT"
STOP_WOULD_TRIGGER = "STOP_WOULD_TRIGGER"
REDUCE_ONLY_REJECTED = "REDUCE_ONLY_REJECTED"
CANCEL_UNKNOWN = "CANCEL_UNKNOWN"
UNKNOWN = "UNKNOWN"
CLOCK = "CLOCK"
RATE_COOLDOWN = "RATE_COOLDOWN"
BANNED = "BANNED"
READ_FAIL_CLOSED = "READ_FAIL_CLOSED"
NOT_SENT = "NOT_SENT"

CATEGORIES: tuple[str, ...] = (
    TERMINAL_REJECT,
    STOP_WOULD_TRIGGER,
    REDUCE_ONLY_REJECTED,
    CANCEL_UNKNOWN,
    UNKNOWN,
    CLOCK,
    RATE_COOLDOWN,
    BANNED,
    READ_FAIL_CLOSED,
    NOT_SENT,
)

# Binance protocol codes. Not settings. Filter codes force one exchangeInfo
# refresh per TTL window. The fence marks an attempt terminal only for a
# status from a query or a code in ``quick_reject_codes``. ``-2021`` and
# ``-2022`` stay categories for the caller and are not fence-terminal.
FILTER_CODES: frozenset[int] = frozenset({-1013, -1111, -4014, -4131, -4164})
_CANCEL_CODES: frozenset[int] = frozenset({-2011, -2013})
_UNKNOWN_CODES: frozenset[int] = frozenset({-1006, -1007})

# Format limit for a decimal digit string taken from an exchange response.
# 19 is the number of digits in a signed 64-bit integer (2**63 - 1). It is a
# parsing bound so ``int`` is not called on a multi-thousand-digit string.
# It is not a policy number and it does not change any trading limit.
MAX_DIGIT_CHARS = 19
_CLOCK = -1021
_STOP = -2021
_REDUCE = -2022
_TOO_MANY = -1003
_HTTP_BAN = 418
_HTTP_TOO_MANY = 429
_HTTP_OK = 200
_ALGO_OK = 200

_REASONS: dict[str, str] = {
    TERMINAL_REJECT: "คำสั่งถูกปฏิเสธ — ไม่ส่งซ้ำ",
    STOP_WOULD_TRIGGER: "stop จะทำงานทันที — เข้าสู่การปิดไม้",
    REDUCE_ONLY_REJECTED: "reduce-only ถูกปฏิเสธ — อ่านสถานะใหม่ และปิดเฉพาะเมื่อไม่มีไม้",
    CANCEL_UNKNOWN: "ยกเลิกยังไม่ยืนยัน — ต้องตรวจคำสั่งก่อนถือว่าจบ",
    UNKNOWN: "ผลคำสั่งยังไม่ทราบ — จะตรวจด้วยเลขคำสั่ง ไม่ส่งซ้ำ",
    CLOCK: "นาฬิกาไม่ตรงกับตลาด — จะปรับเวลาก่อนตรวจคำสั่ง ไม่ส่งซ้ำ",
    RATE_COOLDOWN: "ถูกจำกัดอัตราคำขอ — หยุดส่งชั่วคราว",
    BANNED: "ถูกแบนชั่วคราว — หยุดส่งทั้งหมด",
    READ_FAIL_CLOSED: "อ่านสถานะจากตลาดไม่ได้ — ไม่ทำคำสั่งต่อ",
    NOT_SENT: "ยังไม่ได้ส่งคำสั่ง",
}


def reason_th(category: str) -> str:
    """Owner text for one category. No category tells the owner to retry."""
    if category not in _REASONS:
        raise ValueError(category)
    return _REASONS[category]


@dataclass(frozen=True)
class ErrorDecision:
    """One classified failure. ``offers_retry`` is always false."""

    category: str
    reason_th: str
    offers_retry: bool
    code: int | None = None
    http_status: int | None = None
    refresh_filters: bool = False
    query_after: bool = False

    def __post_init__(self) -> None:
        if self.category not in _REASONS:
            raise ValueError(self.category)
        if self.offers_retry:
            raise ValueError("offers_retry")
        if self.reason_th != _REASONS[self.category]:
            raise ValueError(self.category)


def _decision(
    category: str,
    *,
    code: int | None,
    http_status: int | None,
    refresh_filters: bool = False,
    query_after: bool = False,
) -> ErrorDecision:
    return ErrorDecision(
        category=category,
        reason_th=reason_th(category),
        offers_retry=False,
        code=code,
        http_status=http_status,
        refresh_filters=refresh_filters,
        query_after=query_after,
    )


def binance_code(body: object) -> int | None:
    """Binance ``code`` when it is an int or an ASCII integer string.

    Booleans and other types are ignored. A non-ASCII digit is not a code,
    and ``int`` is not called on it. A digit string longer than
    ``MAX_DIGIT_CHARS`` is unparsable and returns None.
    """
    if not isinstance(body, dict) or "code" not in body:
        return None
    raw = body.get("code")
    if type(raw) is int:
        return raw
    if type(raw) is not str:
        return None
    text = raw.strip()
    sign = -1 if text.startswith("-") else 1
    digits = text[1:] if sign < 0 else text
    if digits == "" or len(digits) > MAX_DIGIT_CHARS or not digits.isascii() or not digits.isdigit():
        return None
    return sign * int(digits)


def is_success(http_status: int | None, code: int | None) -> bool:
    """True for a 2xx body. A negative Binance code is not success.

    Redirects are not success. The client does not follow them. This function
    does not see the write deadline. A 2xx that the transport has already
    marked past that deadline is not passed here as success. A 2xx inside the
    deadline is ingested as the body it is, even when it is late for
    ``recvWindow``.
    """
    if http_status is None or http_status < _HTTP_OK or http_status >= 300:
        return False
    if code is None or code in {0, _ALGO_OK}:
        return True
    return False


def _ambiguous(
    *,
    http_status: int | None,
    code: int | None,
    transport: str | None,
    not_found: bool,
) -> bool:
    if transport in {"timeout", "connect"}:
        return True
    if not_found or http_status == 404:
        return True
    if http_status is not None and http_status >= 500:
        return True
    if code in _UNKNOWN_CODES:
        return True
    return code is not None


def classify_exchange_error(
    *,
    phase: Phase,
    http_status: int | None = None,
    code: int | None = None,
    transport: str | None = None,
    not_found: bool = False,
    reject_codes: tuple[int, ...] | list[int] = (),
) -> ErrorDecision:
    """Map one failure. Success is not passed here; use ``is_success``."""
    refresh = code in FILTER_CODES
    if code == _CLOCK:
        return _decision(CLOCK, code=code, http_status=http_status, query_after=phase != "read")
    if http_status == _HTTP_BAN:
        return _decision(BANNED, code=code, http_status=http_status)
    if http_status == _HTTP_TOO_MANY or code == _TOO_MANY:
        return _decision(RATE_COOLDOWN, code=code, http_status=http_status)
    if phase == "read":
        return _decision(READ_FAIL_CLOSED, code=code, http_status=http_status, refresh_filters=refresh)
    if code == _STOP:
        return _decision(STOP_WOULD_TRIGGER, code=code, http_status=http_status)
    if code == _REDUCE:
        return _decision(REDUCE_ONLY_REJECTED, code=code, http_status=http_status)
    if code in _CANCEL_CODES:
        return _decision(CANCEL_UNKNOWN, code=code, http_status=http_status, query_after=True)
    if code is not None and code in reject_codes:
        return _decision(
            TERMINAL_REJECT,
            code=code,
            http_status=http_status,
            refresh_filters=refresh,
        )
    sent = phase == "write_after_send"
    if sent and http_status is not None and (http_status < _HTTP_OK or http_status >= 300):
        return _decision(
            UNKNOWN,
            code=code,
            http_status=http_status,
            refresh_filters=refresh,
            query_after=True,
        )
    http_error = http_status is not None and http_status >= 400
    if _ambiguous(http_status=http_status, code=code, transport=transport, not_found=not_found) or (
        sent and http_error
    ):
        if sent:
            return _decision(
                UNKNOWN,
                code=code,
                http_status=http_status,
                refresh_filters=refresh,
                query_after=True,
            )
        return _decision(NOT_SENT, code=code, http_status=http_status, refresh_filters=refresh)
    return _decision(NOT_SENT, code=code, http_status=http_status)
