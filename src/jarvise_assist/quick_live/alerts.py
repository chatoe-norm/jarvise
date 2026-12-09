"""Quick alert claim, send, and bounded retry queue. No order buttons.

The claim lives in ``assist_quick_alert_state``. Keys never use the
``equity_sample:`` prefix. A Telegram soft-fail releases the claim and keeps
the text in memory until it sends or the queue drops it.
"""

from __future__ import annotations

import inspect
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Protocol

from jarvise_assist.quick_live.settings_inert import inert_int, parse_stored_inert
from jarvise_notify.telegram import send_message

logger = logging.getLogger(__name__)

_EQUITY_PREFIX = "equity_sample:"
_MS_PER_MIN = 60_000

SendFn = Callable[..., int | None]


class WritePermit(Protocol):
    """One lane generation. A database write calls these around its own SQL.

    ``begin_write`` is true only for the current generation. The caller holds
    that permit until ``end_write``. ``bump`` waits until every begun write
    has ended, then later permits fail. A Telegram send is not a write: it
    calls ``allow`` and does not take the permit.
    """

    def allow(self) -> bool: ...

    def begin_write(self) -> bool: ...

    def end_write(self) -> None: ...


_WRITE_GATE: ContextVar[WritePermit | None] = ContextVar("quick_lane_write_gate", default=None)


def current_write_gate() -> WritePermit | None:
    return _WRITE_GATE.get()


def write_allowed() -> bool:
    """False after this lane's generation was replaced or stopped."""
    gate = current_write_gate()
    return gate is None or gate.allow()


def push_write_gate(gate: WritePermit | None) -> Token[WritePermit | None]:
    return _WRITE_GATE.set(gate)


def pop_write_gate(token: Token[WritePermit | None]) -> None:
    _WRITE_GATE.reset(token)


@dataclass(frozen=True)
class _Queued:
    key: str
    text: str
    kind: str
    once: bool = False


def alert_text(kind: str, symbol: str) -> str:
    """Short Thai line. No buttons and no retry wording."""
    name = symbol if symbol not in {"", "-"} else "Quick"
    lines = {
        "unprotected": f"Quick {name} ไม่มี stop ครอบ",
        "owner_stop": f"Quick {name} stop ของพี่ไม่ครอบ",
        "stop_limit": f"Quick {name} stop แบบ limit ไม่นับเป็น coverage",
        "price_protect": f"Quick {name} stop ติด priceProtect ไม่นับ",
        "stale_last": f"Quick {name} ราคาล่าสุดไม่สด stop ของพี่ไม่นับ",
        "unarmed": f"Quick {name} มีสถานะแต่ไม่มีแถวที่เฝ้า",
        "book_flat": f"Quick {name} กระดานว่าง",
        "expired": f"Quick {name} ออเดอร์หมดอายุ กำลังเช็ค",
        "unknown": f"Quick {name} ยังไม่ทราบผลคำสั่ง",
        "quarantine": f"Quick {name} ถูกกักกัน",
        "reader_failing": "Quick อ่านกระดานไม่สำเร็จ",
        "rate_ban": "Quick ถูกจำกัดเรต",
        "settings": "Quick อ่านค่าตั้งไม่ได้",
        "credential_mismatch": "Quick กุญแจอ่านไม่ตรงบัญชี",
        "reader_unavailable": "Quick อ่านกระดานไม่ได้",
        "lane_crash": "Quick เธรดเฝ้าล้มซ้ำ",
        "sla_breach": f"Quick {name} ตรวจช้ากว่ากำหนด",
        "incomplete_checkpoint": f"Quick {name} อ่านเทรดไม่ครบ",
        "paper_no_exchange": f"Quick {name} กระดาษ ไม่ได้อ่านกระดาน",
        "read_failed": f"Quick {name} อ่านไม่ทันงบ",
        "no_bot_qty": f"Quick {name} ไม่มีปริมาณของบอท",
        "crossed": f"Quick {name} ราคาทะลุ stop แล้ว",
    }
    return lines.get(kind, f"Quick {name} แจ้งเตือน")


def alert_key(kind: str, symbol: str, intent: str, generation: int) -> str:
    """``kind:symbol:intent:generation``. Refuses the equity-sample prefix."""
    key = f"{kind}:{symbol}:{intent}:{generation}"
    if key.startswith(_EQUITY_PREFIX) or kind.startswith("equity_sample"):
        raise ValueError("alert_key")
    return key


def _repeat_ms(conn: sqlite3.Connection) -> int:
    return _positive(conn, "quick_alert_repeat_min") * _MS_PER_MIN


def _queue_max(conn: sqlite3.Connection) -> int:
    return _positive(conn, "quick_alert_queue_max")


def _positive(conn: sqlite3.Connection, key: str) -> int:
    row = conn.execute(
        "SELECT value FROM assist_quick_inert_setting WHERE key=?",
        (key,),
    ).fetchone()
    if row is None:
        return inert_int(key)
    parsed = parse_stored_inert(key, str(row["value"]))
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


class Alerter:
    """Shared alert queue. It does not own a SQLite connection.

    The guard lane, the feed lane, and the supervisor may all call this.
    Each caller passes a connection created on the calling thread and uses it
    only on that thread. ``_lock`` covers the in-memory queue and the in-flight
    set only. The network send runs outside that lock. The lane checks
    ``allow`` immediately before the send and does not hold a write permit
    across it, so ``bump`` and ``stop`` do not wait on the network.
    """

    def __init__(self, send: SendFn | None = None) -> None:
        self._send = send if send is not None else _send_plain
        self._lock = threading.Lock()
        self._queue: deque[_Queued] = deque()
        self._queued: set[str] = set()
        self._inflight: set[str] = set()
        self.dropped = 0

    def try_send(
        self,
        conn: sqlite3.Connection,
        *,
        kind: str,
        symbol: str,
        intent: str,
        generation: int,
        now_ms: int,
        text: str | None = None,
        defer: bool = False,
        once: bool = False,
    ) -> bool:
        """Claim and send, or queue the text when ``defer`` is set.

        A pass queues with ``defer`` and calls ``flush`` after the symbol
        work. False means the claim was not taken, the lane was fenced, the
        send was queued, or the text is waiting for ``flush``.
        """
        if not write_allowed():
            logger.warning("quick alert fenced")
            return False
        key = alert_key(kind, symbol, intent, generation)
        body = text if text is not None else alert_text(kind, symbol)
        with self._lock:
            if self._busy(key):
                return False
        try:
            repeat = _repeat_ms(conn)
        except (ValueError, TypeError, sqlite3.Error) as exc:
            logger.warning("quick alert setting failed: %s: %s", type(exc).__name__, exc)
            return False
        if defer:
            try:
                due = _due(conn, key, now_ms, repeat, once)
            except sqlite3.Error as exc:
                logger.warning("quick alert claim failed: %s: %s", type(exc).__name__, exc)
                return False
            if not due or not write_allowed():
                return False
            with self._lock:
                if self._busy(key):
                    return False
                self._enqueue_locked(conn, _Queued(key, body, kind, once))
            return False
        try:
            claimed = _claim(conn, key, now_ms, kind, repeat, once=once)
        except sqlite3.Error as exc:
            logger.warning("quick alert claim failed: %s: %s", type(exc).__name__, exc)
            return False
        if not claimed:
            return False
        try:
            timeout_s = _send_timeout_s(conn)
        except (ValueError, TypeError, sqlite3.Error):
            timeout_s = float(inert_int("quick_alert_send_timeout_s"))
        message_id, fenced = self._deliver_fenced(body, timeout_s)
        if fenced or message_id is None:
            self._release_quiet(conn, key)
            if not fenced:
                with self._lock:
                    if not self._busy(key):
                        self._enqueue_locked(conn, _Queued(key, body, kind, once))
            return False
        try:
            _mark_sent(conn, key, now_ms)
        except sqlite3.Error as exc:
            logger.warning("quick alert mark failed: %s: %s", type(exc).__name__, exc)
        return True

    def flush(self, conn: sqlite3.Connection, now_ms: int) -> int:
        """Send at most one pass's worth of queued texts.

        A key stays queued until its send returns a message id. The number of
        attempts and the time spent are capped by the flush settings. The send
        itself is outside ``_lock``. Returns how many texts are still queued.
        """
        if not write_allowed():
            logger.warning("quick alert fenced")
            with self._lock:
                return len(self._queue)
        try:
            limit = _flush_max(conn)
            timeout_s = _send_timeout_s(conn)
            repeat = _repeat_ms(conn)
        except (ValueError, TypeError, sqlite3.Error) as exc:
            logger.warning("quick alert setting failed: %s: %s", type(exc).__name__, exc)
            limit = inert_int("quick_alert_flush_max")
            timeout_s = float(inert_int("quick_alert_send_timeout_s"))
            repeat = inert_int("quick_alert_repeat_min") * _MS_PER_MIN
        started = time.monotonic()
        budget = limit * timeout_s
        attempts = 0
        # Soft-fails stay in flight until this flush ends, so the loop does not
        # retry the same text. They go back on the queue afterwards.
        retry: list[_Queued] = []
        while attempts < limit and (time.monotonic() - started) < budget:
            if not write_allowed():
                break
            item = self._pop_queued()
            if item is None:
                break
            attempts += 1
            try:
                claimed = _claim(conn, item.key, now_ms, item.kind, repeat, once=item.once)
            except sqlite3.Error as exc:
                logger.warning("quick alert claim failed: %s: %s", type(exc).__name__, exc)
                self._requeue(item)
                break
            if not claimed:
                self._forget(item.key)
                continue
            message_id, fenced = self._deliver_fenced(item.text, timeout_s)
            if fenced:
                self._release_quiet(conn, item.key)
                self._requeue(item)
                break
            if message_id is None:
                self._release_quiet(conn, item.key)
                retry.append(item)
                continue
            self._forget(item.key)
            try:
                _mark_sent(conn, item.key, now_ms)
            except sqlite3.Error as exc:
                logger.warning("quick alert mark failed: %s: %s", type(exc).__name__, exc)
        for item in reversed(retry):
            self._requeue(item)
        with self._lock:
            return len(self._queue)

    def _deliver_fenced(self, text: str, timeout_s: float) -> tuple[int | None, bool]:
        """Send one text if this lane generation is still current.

        ``allow`` is atomic with ``bump`` and ``stop``. A fence that lands
        before this check does not start the send. The send itself is not a
        database write, so an in-flight send does not keep ``bump`` or
        ``stop`` waiting. The queue lock is not held.
        """
        gate = current_write_gate()
        if gate is None:
            return self._deliver(text, timeout_s), False
        if not gate.allow():
            logger.warning("quick alert fenced")
            return None, True
        return self._deliver(text, timeout_s), False

    def _busy(self, key: str) -> bool:
        """Caller holds ``_lock``."""
        return key in self._queued or key in self._inflight

    def _pop_queued(self) -> _Queued | None:
        with self._lock:
            if not self._queue:
                return None
            item = self._queue.popleft()
            self._inflight.add(item.key)
            return item

    def _requeue(self, item: _Queued) -> None:
        with self._lock:
            self._inflight.discard(item.key)
            self._queue.appendleft(item)
            self._queued.add(item.key)

    def _forget(self, key: str) -> None:
        with self._lock:
            self._queued.discard(key)
            self._inflight.discard(key)

    def _release_quiet(self, conn: sqlite3.Connection, key: str) -> None:
        try:
            _release(conn, key)
        except sqlite3.Error as exc:
            logger.warning("quick alert release failed: %s: %s", type(exc).__name__, exc)

    def _deliver(self, text: str, timeout_s: float) -> int | None:
        """Send one text. The default path gives ``send_message`` an httpx client."""
        if _accepts_timeout(self._send):
            return self._send(text, timeout_s)
        return self._send(text)

    def _enqueue(self, conn: sqlite3.Connection, item: _Queued) -> None:
        with self._lock:
            self._enqueue_locked(conn, item)

    def _enqueue_locked(self, conn: sqlite3.Connection, item: _Queued) -> None:
        """Caller holds ``_lock``. Drops the oldest text when the queue is over the cap."""
        try:
            limit = _queue_max(conn)
        except (ValueError, TypeError, sqlite3.Error):
            limit = inert_int("quick_alert_queue_max")
        self._queue.append(item)
        self._queued.add(item.key)
        while len(self._queue) > limit:
            dropped = self._queue.popleft()
            self._queued.discard(dropped.key)
            self._inflight.discard(dropped.key)
            self.dropped += 1


def _send_plain(text: str, timeout_s: float = 3) -> int | None:
    """One Telegram send. ``timeout_s`` is the httpx client timeout.

    No token or chat means the same soft-fail as ``send_message``, without
    opening a client.
    """
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        return None
    # Imported here so a DB-only caller of this module does not load the
    # Quick HTTP transport until a plain Telegram send actually needs it.
    from jarvise_assist.quick_live.transport import open_telegram_client

    with open_telegram_client(timeout_s) as client:
        return send_message(text, client=client)


def _accepts_timeout(send: SendFn) -> bool:
    try:
        signature = inspect.signature(send)
    except (TypeError, ValueError):
        return False
    params = list(signature.parameters.values())
    if any(item.kind == inspect.Parameter.VAR_POSITIONAL for item in params):
        return True
    positional = [
        item
        for item in params
        if item.kind in {inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD}
    ]
    return len(positional) >= 2


def _flush_max(conn: sqlite3.Connection) -> int:
    return _positive(conn, "quick_alert_flush_max")


def _send_timeout_s(conn: sqlite3.Connection) -> float:
    return float(_positive(conn, "quick_alert_send_timeout_s"))


def _due(conn: sqlite3.Connection, key: str, now_ms: int, repeat_ms: int, once: bool) -> bool:
    """False when this key was sent inside the repeat window, or ever when ``once``."""
    row = conn.execute(
        "SELECT last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
        (key,),
    ).fetchone()
    if row is None or row["last_sent_ms"] is None:
        return True
    if once:
        return False
    return (now_ms - int(row["last_sent_ms"])) >= repeat_ms


def _claim(
    conn: sqlite3.Connection,
    key: str,
    now_ms: int,
    kind: str,
    repeat_ms: int,
    *,
    once: bool = False,
    claim_lease_ms: int | None = None,
) -> bool:
    """Claim ``key`` until ``claim_lease_ms`` elapses.

    Callers that omit ``claim_lease_ms`` keep the guard's lease, which is
    ``repeat_ms``. A shorter lease does not change that default.
    """
    lease_ms = repeat_ms if claim_lease_ms is None else claim_lease_ms
    sent_clause = (
        "assist_quick_alert_state.last_sent_ms IS NULL"
        if once
        else """(
                assist_quick_alert_state.last_sent_ms IS NULL
                OR (? - assist_quick_alert_state.last_sent_ms) >= ?
              )"""
    )
    params: tuple[object, ...] = (key, now_ms, kind, now_ms, lease_ms)
    if not once:
        params = params + (now_ms, repeat_ms)
    cursor = conn.execute(
        f"""
        INSERT INTO assist_quick_alert_state (
            alert_key, claim_ms, last_sent_ms, last_kind, detail_json
        ) VALUES (?, ?, NULL, ?, NULL)
        ON CONFLICT(alert_key) DO UPDATE SET
            claim_ms=excluded.claim_ms,
            last_kind=excluded.last_kind
        WHERE (
                assist_quick_alert_state.claim_ms IS NULL
                OR (? - assist_quick_alert_state.claim_ms) >= ?
              )
          AND {sent_clause}
        """,
        params,
    )
    conn.commit()
    return cursor.rowcount == 1


def _release(conn: sqlite3.Connection, key: str, *, claim_ms: int | None = None) -> None:
    """Drop a claim. With ``claim_ms``, only that claim token is released.

    Omitting ``claim_ms`` is the guard's unconditional release.
    """
    if claim_ms is None:
        conn.execute(
            "UPDATE assist_quick_alert_state SET claim_ms=NULL WHERE alert_key=?",
            (key,),
        )
    else:
        conn.execute(
            """
            UPDATE assist_quick_alert_state
            SET claim_ms=NULL
            WHERE alert_key=? AND claim_ms=?
            """,
            (key, claim_ms),
        )
    conn.commit()


def _mark_sent(
    conn: sqlite3.Connection,
    key: str,
    now_ms: int,
    *,
    claim_ms: int | None = None,
) -> None:
    """Record a send. With ``claim_ms``, a newer claim is left untouched.

    Omitting ``claim_ms`` is the guard's unconditional mark.
    """
    if claim_ms is None:
        conn.execute(
            """
            UPDATE assist_quick_alert_state
            SET claim_ms=NULL, last_sent_ms=?
            WHERE alert_key=?
            """,
            (now_ms, key),
        )
    else:
        conn.execute(
            """
            UPDATE assist_quick_alert_state
            SET claim_ms=NULL, last_sent_ms=?
            WHERE alert_key=? AND claim_ms=?
            """,
            (now_ms, key, claim_ms),
        )
    conn.commit()
