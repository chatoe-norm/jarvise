"""Quick alert claim, send, and bounded retry queue. No order buttons.

The claim lives in ``assist_quick_alert_state``. Keys never use the
``equity_sample:`` prefix. A Telegram soft-fail releases the claim and keeps
the text in memory until it sends or the queue drops it.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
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

SendFn = Callable[[str], int | None]


class WritePermit(Protocol):
    """One lane generation. A write calls these around its own SQL or send.

    ``begin_write`` is true only for the current generation. The caller holds
    that permit until ``end_write``. ``bump`` waits until every begun write
    has ended, then later permits fail.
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
        "book_flat": f"Quick {name} บัญชีเปิดแต่กระดานว่าง",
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
    only on that thread. ``_lock`` is the queue's serialized boundary: it
    covers the in-memory queue together with the claim and the send that
    follow, so two lanes cannot deliver one key at once. The lock is not a
    connection. A replaced or stopped lane is refused by ``write_allowed``
    before the claim or the send.
    """

    def __init__(self, send: SendFn | None = None) -> None:
        self._send = send if send is not None else _send_plain
        self._lock = threading.Lock()
        self._queue: deque[_Queued] = deque()
        self._queued: set[str] = set()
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
    ) -> bool:
        """Claim, send, and release the claim when Telegram returns None.

        False means the claim was not taken, the lane was fenced, or the send was queued.
        """
        if not write_allowed():
            logger.warning("quick alert fenced")
            return False
        key = alert_key(kind, symbol, intent, generation)
        with self._lock:
            if key in self._queued:
                return False
            try:
                repeat = _repeat_ms(conn)
            except (ValueError, TypeError, sqlite3.Error):
                logger.warning("quick alert setting failed")
                return False
            try:
                claimed = _claim(conn, key, now_ms, kind, repeat)
            except sqlite3.Error:
                logger.warning("quick alert claim failed")
                return False
            if not claimed:
                return False
            if not write_allowed():
                logger.warning("quick alert fenced")
                try:
                    _release(conn, key)
                except sqlite3.Error:
                    logger.warning("quick alert release failed")
                return False
            body = text if text is not None else alert_text(kind, symbol)
            message_id = self._send(body)
            if message_id is None:
                _release(conn, key)
                self._enqueue_locked(conn, _Queued(key, body, kind))
                return False
            _mark_sent(conn, key, now_ms)
            return True

    def flush(self, conn: sqlite3.Connection, now_ms: int) -> int:
        """Send queued texts. A failure goes back on the queue. Returns how many left."""
        if not write_allowed():
            logger.warning("quick alert fenced")
            with self._lock:
                return len(self._queue)
        with self._lock:
            pending = list(self._queue)
            self._queue.clear()
            for item in pending:
                if not write_allowed():
                    self._queue.append(item)
                    continue
                message_id = self._send(item.text)
                if message_id is None:
                    self._queue.append(item)
                    continue
                self._queued.discard(item.key)
                _mark_sent(conn, item.key, now_ms)
            return len(self._queue)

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
            self.dropped += 1


def _send_plain(text: str) -> int | None:
    return send_message(text)


def _claim(conn: sqlite3.Connection, key: str, now_ms: int, kind: str, repeat_ms: int) -> bool:
    cursor = conn.execute(
        """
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
          AND (
                assist_quick_alert_state.last_sent_ms IS NULL
                OR (? - assist_quick_alert_state.last_sent_ms) >= ?
              )
        """,
        (key, now_ms, kind, now_ms, repeat_ms, now_ms, repeat_ms),
    )
    conn.commit()
    return cursor.rowcount == 1


def _release(conn: sqlite3.Connection, key: str) -> None:
    conn.execute(
        "UPDATE assist_quick_alert_state SET claim_ms=NULL WHERE alert_key=?",
        (key,),
    )
    conn.commit()


def _mark_sent(conn: sqlite3.Connection, key: str, now_ms: int) -> None:
    conn.execute(
        """
        UPDATE assist_quick_alert_state
        SET claim_ms=NULL, last_sent_ms=?
        WHERE alert_key=?
        """,
        (now_ms, key),
    )
    conn.commit()
