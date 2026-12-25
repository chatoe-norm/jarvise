"""Quick alert claim, send, and bounded retry queue.

No order buttons. The one optional markup is the owner's release card
(``owner_actions.release_keyboard``); it records a request and never sends an order.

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
from typing import Any, Protocol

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
    markup: dict[str, Any] | None = None
    # The episode the text was claimed in. A completion text is re-checked against
    # it (``protect_contract.alert_still_true``) before a later flush sends it.
    intent: str = ""
    symbol: str = ""
    generation: int = 0
    boundary_id: int | None = None


def alert_text(kind: str, symbol: str, qty: str | None = None) -> str:
    """Short Thai line. No buttons and no retry wording.

    ``qty`` is for the residual kinds and ``mixed_exit_done``; every other kind ignores it.
    ``released_ack_needed`` reads ``qty`` as the clear-external command.
    """
    name = symbol if symbol not in {"", "-"} else "Quick"
    amount = qty if qty not in {None, ""} else "?"
    lines = {
        # A positive bot residual too small for a stop: the close was refused or not proven.
        "residual_close_refused": (
            f"🚨 Quick {name} เหลือ {amount} ต่ำกว่าขั้นต่ำ วาง stop ไม่ได้ "
            "และบอทปิดส่วนที่เหลือไม่ได้ (ถูกปฏิเสธ) — ไม่มี stop ครอบ ดูเอง"
        ),
        "residual_close_unproven": (
            f"🚨 Quick {name} เหลือ {amount} ต่ำกว่าขั้นต่ำ วาง stop ไม่ได้ "
            "ส่งปิดส่วนที่เหลือแล้วแต่ยืนยันไม่ได้ — ไม่มี stop ครอบ ดูเอง"
        ),
        "residual_close_not_sent": (
            f"🚨 Quick {name} เหลือ {amount} ต่ำกว่าขั้นต่ำ วาง stop ไม่ได้ "
            "และยังไม่ได้ส่งคำสั่งปิดส่วนที่เหลือ — ไม่มี stop ครอบ ดูเอง"
        ),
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
        # PR-4b protective guard. No button text and no retry wording.
        "restore_placed": f"Quick {name} วาง stop ใหม่และตรวจแล้ว",
        "restore_failed": f"Quick {name} วาง stop ใหม่ไม่ผ่าน",
        "owner_cancelled_stop": (f"Quick {name} stop ถูกยกเลิก บอทวางใหม่ให้ — 🔓 ปล่อยไม้นี้ หรือ ปิดไม้ ได้"),
        "replace_exhausted": f"Quick {name} วาง stop ใหม่ไม่สำเร็จครบกำหนด ส่งปิดส่วนของบอทแล้ว แต่ยังยืนยันไม่ได้",
        "unprotected_blocked": f"Quick {name} ไม่มี stop และยังส่งคำสั่งไม่ได้ — ปิดไม้ หรือ 🔓 ปล่อยไม้นี้",
        "close_sent": f"Quick {name} ส่งคำสั่งปิดส่วนของบอทแล้ว",
        "close_failed": f"Quick {name} ปิดส่วนของบอทไม่สำเร็จ",
        "close_mixed": f"Quick {name} มีของพี่ปนอยู่ — ปิดทั้งหมดรวมของพี่ ต้องยืนยันเอง",
        "close_unknown": f"Quick {name} คำสั่งปิดยังไม่ทราบผล",
        "settle_pending": f"Quick {name} settle ยังไม่จบ ถือ stop ไว้",
        "settle_stuck": f"🚨 settle ค้าง Quick {name}",
        "late_fill": f"Quick {name} พบไม้ที่เข้าทีหลัง กำลังจัดการ",
        "released": f"Quick {name} ปล่อยไม้แล้ว บอทไม่จัดการต่อ stop ยังอยู่",
        "detached": f"Quick {name} สถานะกลับด้านหรือเป็นของเจ้าของ บอทหยุดจัดการ",
        "quarantine_hold": f"Quick {name} ที่มาของสถานะไม่ชัด บอทหยุดจัดการ stop เดิมอยู่",
        "dry_run_write": f"Quick {name} โหมดทดลอง ไม่ส่งคำสั่งจริง",
        "legacy_rearmed": f"Quick {name} ติดตั้งไม้เก่าให้บอทเฝ้าแล้ว",
        "sla_no_proof": f"Quick {name} ตรวจไม่ทันงบเวลา ยังไม่นับว่าแก้แล้ว stop เดิมคงอยู่",
        "release_pending": f"Quick {name} ปล่อยไม้ รอยืนยันยกเลิกคำสั่งของบอท stop ยังอยู่",
        "close_pending": f"Quick {name} ส่งคำสั่งปิดแล้ว ยังไม่ยืนยันว่าปิดครบ",
        "replace_exhausted_closed": f"Quick {name} ปิดส่วนของบอทแล้ว ยืนยันจากกระดาน",
        "stale_request": f"Quick {name} คำสั่งปล่อยไม้เก่าแล้ว สถานะเปลี่ยน ไม่ได้ทำ กดจากการ์ดใหม่",
        # PR-5a take-profit ladder. No button text and no retry wording.
        "tp_unknown": f"Quick {name} คำสั่ง TP ยังไม่ทราบผล บอทไม่ส่งซ้ำ stop ยังอยู่",
        "tp2_invalid": f"Quick {name} ค่า TP2 ใช้ไม่ได้ (ต้องเป็น 0 หรือมากกว่า TP1) บอทไม่วาง TP2 ไม้นี้",
        "ladder_resized": f"Quick {name} ปรับ TP/stop ตามจำนวนที่เหลือของบอทแล้ว",
        "stop_oversize": (
            f"Quick {name} stop ของบอทใหญ่กว่าส่วนของบอท และมีของพี่ปนอยู่ — "
            "บอทยังไม่ย่อ stop ให้ (stop เดิมยังครอบส่วนของบอท) ถ้า stop ทำงานจะปิดของพี่ด้วย"
        ),
        "stop_swap_blocked": (
            f"Quick {name} ย่อ stop ไม่ได้ ไม่ได้ส่ง stop ใหม่หรือ stop ใหม่ถูกปฏิเสธ — stop เดิมยังอยู่ ไม่ได้ยกเลิก"
        ),
        "stop_cancel_unproven_mixed": (
            f"Quick {name} 🚨 stop ใหม่ตรวจแล้ว แต่ stop เดิมยังไม่ถูกยกเลิก (ยืนยันไม่ได้) และมีของพี่ปนอยู่ — "
            "ถ้า stop เดิมทำงานจะปิดของพี่ด้วย บอทไม่แตะคำสั่งของพี่ ไม่วาง stop เพิ่ม และจะถามซ้ำทุกรอบ"
        ),
        "stop_swap_unproven": (f"Quick {name} ส่ง stop ใหม่แล้วแต่ยังยืนยันบนกระดานไม่ได้ — stop เดิมยังอยู่ บอทไม่ส่งซ้ำ"),
        # PR-5b break-even, time stop and post-fill check. No button text and no retry wording.
        "be_moved": f"Quick {name} TP1 ติดแล้ว ย้าย stop มาที่จุดเสมอตัว (บวกค่าธรรมเนียม) ยืนยันบนกระดานแล้ว",
        "be_blocked": (
            f"Quick {name} ย้าย stop ไปจุดเสมอตัวไม่ได้ตอนนี้ (ราคาใกล้เกิน หรือคำสั่งถูกปฏิเสธ) — stop เดิมยังอยู่"
        ),
        "be_blocked_mixed": (
            f"Quick {name} TP1 ติดแล้ว แต่มีของพี่ปนอยู่ในโพสิชันเดียวกัน — บอทไม่ย้าย stop ไปจุดเสมอตัว "
            "stop เดิมยังอยู่ แต่ถ้าราคาชน stop อาจปิดของพี่ด้วย"
        ),
        "time_stop_closed": f"⏱ Quick {name} ครบเวลา ยังไม่ถึงกำไรขั้นต่ำ — ปิดส่วนของบอท",
        "time_stop_blocked": (
            f"Quick {name} ครบเวลา time-stop แต่ข้อมูลช่วงแท่งแรก/แท่งเทียนไม่ครบ — บอทไม่ปิด stop ยังอยู่"
        ),
        "postfill_close": f"Quick {name} ความเสี่ยงหลังเข้าไม้ไม่ผ่านเกณฑ์ — ปิดส่วนของบอท",
        "postfill_trim": f"Quick {name} ความเสี่ยงหลังเข้าไม้เกินแผน — ลดขนาดส่วนของบอท",
        "postfill_trim_dust": (f"Quick {name} ความเสี่ยงเกินแผนแต่ขนาดที่ต้องลดต่ำกว่าขั้นต่ำของตลาด — ไม่ลด stop ยังอยู่"),
        "postfill_trim_unknown": f"Quick {name} คำสั่งลดขนาดยังไม่ทราบผล บอทไม่ส่งซ้ำ stop ยังอยู่",
        "postfill_atr_missing": f"Quick {name} ไม่มี ATR ที่ใช้ได้ — ข้ามเงื่อนไข stop ใกล้ราคา ส่วนอื่นยังตรวจ",
        "time_stop_settings": f"Quick {name} ตั้งค่า time-stop ไม่สอดคล้องกัน (แท่ง × ขนาดแท่ง ≠ นาที) — ปิด time-stop ไม้นี้",
        "mixed_exit_started": (
            f"Quick {name} มีไม้ของพี่ปนเข้ามาในเหรียญเดียวกัน — บอทยกเลิกคำสั่งของตัวเอง แล้วจะส่งต่อให้พี่ดูแล"
        ),
        "mixed_exit_released": (
            f"Quick {name} มีไม้ของพี่ปนอยู่ — บอทยกเลิกคำสั่งของตัวเองครบแล้ว และส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด "
            "(ไม่มี stop จากบอท) เช็คยอดในแอป Binance"
        ),
        "released_ack_needed": (f"Quick {name} พี่ปิดไม้แล้ว — ยืนยันการปิดเพื่อคืน slot ด้วยคำสั่ง: {amount}"),
        "released_leftover_orders": (f"Quick {name} ยังมีคำสั่งของบอทค้างอยู่ — ถ้าราคาชน อาจปิดของพี่ บอทกำลังยกเลิกต่อ"),
        "released_leftover_cleared": (f"Quick {name} ยกเลิกคำสั่งที่ค้างของบอทครบแล้ว — ไม่มีคำสั่งของบอทเหลือ"),
        "rearm_refused_mixed": (f"Quick {name} ยังมีไม้ของพี่ปนอยู่ — บอทรับกลับไม่ได้ ปิดส่วนของพี่ก่อนแล้วค่อยสั่งใหม่"),
        "mixed_exit_waiting": (
            f"Quick {name} ยังยืนยันการยกเลิกคำสั่งของบอทไม่ได้ — ยังไม่ปิด ระหว่างนี้ถ้าราคาชนคำสั่งเดิม อาจปิดของพี่ได้"
        ),
        "mixed_exit_done": (
            f"Quick {name} ส่วนของบอทหมดแล้ว และยกเลิกคำสั่งของบอทครบแล้ว — ที่เหลือเป็นของพี่ (ไม่มี stop จากบอท)"
        ),
        "mixed_exit_cleanup_waiting": (
            f"Quick {name} ส่วนของบอทหมดแล้ว แต่ยังยืนยันการยกเลิกคำสั่งของบอทไม่ได้ — ถ้าราคาชน อาจปิดของพี่"
        ),
        "close_waiting_ledger": f"Quick {name} รอข้อมูลการเทรดล่าสุดก่อนปิด — ยังไม่ส่งคำสั่งปิด",
        "ownership_conflict": (
            f"Quick {name} พบคำสั่งที่รหัสตรงกับของบอทแต่เลขคำสั่งไม่ตรง — บอทไม่แตะคำสั่งนั้น ตรวจในแอป Binance"
        ),
    }
    return lines.get(kind, f"Quick {name} แจ้งเตือน")


_EPISODE_KINDS = frozenset(
    {
        "released",
        "mixed_exit_started",
        "mixed_exit_waiting",
        "mixed_exit_released",
        "mixed_exit_done",
        "mixed_exit_cleanup_waiting",
        "released_ack_needed",
        "released_leftover_orders",
        "released_leftover_cleared",
        "rearm_refused_mixed",
        "ownership_conflict",
    }
)


def alert_key(kind: str, symbol: str, intent: str, generation: int) -> str:
    """``kind:symbol:intent:generation``. Refuses the equity-sample prefix."""
    key = f"{kind}:{symbol}:{intent}:{generation}"
    if key.startswith(_EQUITY_PREFIX) or kind.startswith("equity_sample"):
        raise ValueError("alert_key")
    return key


def episode_alert_key(conn: sqlite3.Connection, kind: str, symbol: str, intent: str, generation: int) -> str:
    """Once-key for a mixed-flow alert. Other kinds keep ``alert_key``."""
    key = alert_key(kind, symbol, intent, generation)
    if kind not in _EPISODE_KINDS:
        return key
    return f"{key}:{_rearm_boundary_id(conn, intent)}"


def _rearm_boundary_id(conn: sqlite3.Connection, intent_id: str) -> int:
    """Where the current episode began. The one boundary scan lives in ``protect_contract``."""
    from jarvise_assist.quick_live.protect_contract import episode_start

    return episode_start(conn, intent_id)


def _boundary_now(conn: sqlite3.Connection, kind: str, intent: str) -> int | None:
    from jarvise_assist.quick_live.protect_contract import COMPLETION_KINDS, STATUS_KINDS, boundary_id

    if kind not in COMPLETION_KINDS | STATUS_KINDS or not intent:
        return None
    try:
        return boundary_id(conn, intent)
    except sqlite3.Error:
        return None


def _stale_reason(conn: sqlite3.Connection, kind: str, intent: str, boundary: int | None) -> str | None:
    from jarvise_assist.quick_live.protect_contract import alert_still_true

    return alert_still_true(conn, kind, intent, boundary)


_PAPER_ALERT_PREFIX = "🧪 DRY-RUN (ไม้จำลอง) · "
_BE_MOVED_CLAIM = " ยืนยันบนกระดานแล้ว"


def _paper_alert_body(conn: sqlite3.Connection, intent: str, kind: str, body: str) -> str:
    """Prefix paper alerts. A venue lookup failure still sends the original text."""
    try:
        row = conn.execute("SELECT venue FROM assist_quick_intent WHERE intent_id=?", (intent,)).fetchone()
    except sqlite3.Error:
        return body
    if row is None or str(row["venue"]) != "paper":
        return body
    text = body
    if kind == "be_moved" and text.endswith(_BE_MOVED_CLAIM):
        text = text[: -len(_BE_MOVED_CLAIM)]
    elif kind == "be_moved":
        text = text.replace(_BE_MOVED_CLAIM, "")
    if text.startswith(_PAPER_ALERT_PREFIX):
        return text
    return f"{_PAPER_ALERT_PREFIX}{text}"


def _audit_alert(
    conn: sqlite3.Connection, kind: str, intent: str, symbol: str, reason: str, now_ms: int, *, step: str
) -> None:
    """Keep bookkeeping failures and stale completions visible on the existing event stream."""
    from jarvise_assist.quick_live.repo import append_event_in_tx
    from jarvise_ingest.db import transaction

    try:
        row = conn.execute("SELECT venue FROM assist_quick_intent WHERE intent_id=?", (intent,)).fetchone()
        with transaction(conn):
            append_event_in_tx(
                conn,
                kind="protect_contract",
                now_ms=now_ms,
                venue=None if row is None else str(row["venue"]),
                symbol=symbol,
                intent_id=intent,
                detail={"step": step, "kind": kind, "reason": reason},
            )
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("quick alert audit failed: %s", type(exc).__name__)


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
        markup: dict[str, Any] | None = None,
    ) -> bool:
        """Claim and send, or queue the text when ``defer`` is set.

        ``markup`` is an inline keyboard for the PR-4b owner cards. The read
        pass never sets it.

        A pass queues with ``defer`` and calls ``flush`` after the symbol
        work. False means the claim was not taken, the lane was fenced, the
        send was queued, or the text is waiting for ``flush``.
        """
        if not write_allowed():
            logger.warning("quick alert fenced")
            return False
        key = episode_alert_key(conn, kind, symbol, intent, generation)
        body = text if text is not None else alert_text(kind, symbol)
        body = _paper_alert_body(conn, intent, kind, body)
        with self._lock:
            if self._busy(key):
                return False
        boundary = _boundary_now(conn, kind, intent)
        if self._drop_stale(conn, kind, symbol, intent, generation, boundary, now_ms):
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
                self._enqueue_locked(
                    conn, _Queued(key, body, kind, once, markup, intent, symbol, generation, boundary)
                )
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
        if self._drop_stale(conn, kind, symbol, intent, generation, boundary, now_ms):
            self._release_quiet(conn, key)
            return False
        message_id, fenced = self._deliver_fenced(body, timeout_s, markup)
        if fenced or message_id is None:
            self._release_quiet(conn, key)
            if not fenced:
                with self._lock:
                    if not self._busy(key):
                        self._enqueue_locked(
                            conn, _Queued(key, body, kind, once, markup, intent, symbol, generation, boundary)
                        )
            return False
        _record_delivery(conn, key, now_ms, kind, intent, symbol)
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
            if self._drop_stale(
                conn, item.kind, item.symbol, item.intent, item.generation, item.boundary_id, now_ms
            ):
                self._forget(item.key)
                continue
            try:
                claimed = _claim(conn, item.key, now_ms, item.kind, repeat, once=item.once)
            except sqlite3.Error as exc:
                logger.warning("quick alert claim failed: %s: %s", type(exc).__name__, exc)
                self._requeue(item)
                break
            if not claimed:
                self._forget(item.key)
                continue
            if self._drop_stale(
                conn, item.kind, item.symbol, item.intent, item.generation, item.boundary_id, now_ms
            ):
                self._release_quiet(conn, item.key)
                self._forget(item.key)
                continue
            message_id, fenced = self._deliver_fenced(item.text, timeout_s, item.markup)
            if fenced:
                self._release_quiet(conn, item.key)
                self._requeue(item)
                break
            if message_id is None:
                self._release_quiet(conn, item.key)
                retry.append(item)
                continue
            self._forget(item.key)
            _record_delivery(conn, item.key, now_ms, item.kind, item.intent, item.symbol)
        for item in reversed(retry):
            self._requeue(item)
        with self._lock:
            return len(self._queue)

    def _drop_stale(
        self,
        conn: sqlite3.Connection,
        kind: str,
        symbol: str,
        intent: str,
        generation: int,
        boundary: int | None,
        now_ms: int,
    ) -> bool:
        """True when a completion text is no longer true and was dropped (I6). Never raises.

        A changed episode drops it quietly. Live or unproven orders of ours, or an
        open obligation, also make sure the current-state leftover alert is due once.
        """
        try:
            reason = _stale_reason(conn, kind, intent, boundary)
            if boundary is not None:
                from jarvise_assist.quick_live.protect_contract import token_for

                if token_for(conn, intent).position_gen != generation:
                    reason = "episode"
        except Exception as exc:  # a failed check never sends a stale text
            logger.warning("quick alert revalidation failed: %s", type(exc).__name__)
            reason = "check_failed"
        if reason is None:
            return False
        _audit_alert(conn, kind, intent, symbol, reason, now_ms, step="alert_suppressed")
        if reason in {"evidence", "obligation_open"}:
            self.try_send(
                conn,
                kind="released_leftover_orders",
                symbol=symbol,
                intent=intent,
                generation=generation,
                now_ms=now_ms,
                once=True,
            )
        return True

    def _deliver_fenced(
        self, text: str, timeout_s: float, markup: dict[str, Any] | None = None
    ) -> tuple[int | None, bool]:
        """Send one text if this lane generation is still current.

        ``allow`` is atomic with ``bump`` and ``stop``. A fence that lands
        before this check does not start the send. The send itself is not a
        database write, so an in-flight send does not keep ``bump`` or
        ``stop`` waiting. The queue lock is not held.
        """
        gate = current_write_gate()
        if gate is None:
            return self._deliver(text, timeout_s, markup), False
        if not gate.allow():
            logger.warning("quick alert fenced")
            return None, True
        return self._deliver(text, timeout_s, markup), False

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

    def _deliver(self, text: str, timeout_s: float, markup: dict[str, Any] | None = None) -> int | None:
        """Send one text. The default path gives ``send_message`` an httpx client."""
        if markup is not None:
            if _accepts_timeout(self._send):
                return self._send(text, timeout_s, reply_markup=markup)
            return self._send(text, reply_markup=markup)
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


def _send_plain(text: str, timeout_s: float = 3, reply_markup: dict[str, Any] | None = None) -> int | None:
    """One Telegram send. ``timeout_s`` is the httpx client timeout.

    No token or chat means the same soft-fail as ``send_message``, without
    opening a client. ``reply_markup`` is set only for the PR-4b owner cards.
    """
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        return None
    # Imported here so a DB-only caller of this module does not load the
    # Quick HTTP transport until a plain Telegram send actually needs it.
    from jarvise_assist.quick_live.transport import open_telegram_client

    with open_telegram_client(timeout_s) as client:
        if reply_markup is None:
            return send_message(text, client=client)
        return send_message(text, client=client, reply_markup=reply_markup)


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


def _record_delivery(
    conn: sqlite3.Connection, key: str, now_ms: int, kind: str, intent: str, symbol: str
) -> None:
    """The sender succeeded. Only a committed stamp can suppress the next retry."""
    try:
        _mark_sent(conn, key, now_ms)
    except sqlite3.Error as exc:
        logger.warning("quick alert mark failed: %s", type(exc).__name__)
        try:
            _release(conn, key, claim_ms=now_ms)
        except sqlite3.Error as release_error:
            logger.warning("quick alert release failed: %s", type(release_error).__name__)
        _audit_alert(conn, kind, intent, symbol, type(exc).__name__, now_ms, step="alert_mark_failed")


def _write_state(conn: sqlite3.Connection, sql: str, params: tuple[object, ...]) -> sqlite3.Cursor:
    """Own the write through commit. SQLite ABORT rolls back only the failing statement."""
    try:
        cursor = conn.execute(sql, params)
        conn.commit()
        return cursor
    except sqlite3.Error:
        conn.rollback()
        raise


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
    cursor = _write_state(
        conn,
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
    return cursor.rowcount == 1


def _release(conn: sqlite3.Connection, key: str, *, claim_ms: int | None = None) -> None:
    """Drop a claim. With ``claim_ms``, only that claim token is released.

    Omitting ``claim_ms`` is the guard's unconditional release.
    """
    if claim_ms is None:
        _write_state(
            conn,
            "UPDATE assist_quick_alert_state SET claim_ms=NULL WHERE alert_key=?",
            (key,),
        )
    else:
        _write_state(
            conn,
            """
            UPDATE assist_quick_alert_state
            SET claim_ms=NULL
            WHERE alert_key=? AND claim_ms=?
            """,
            (key, claim_ms),
        )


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
        _write_state(
            conn,
            """
            UPDATE assist_quick_alert_state
            SET claim_ms=NULL, last_sent_ms=?
            WHERE alert_key=?
            """,
            (now_ms, key),
        )
    else:
        _write_state(
            conn,
            """
            UPDATE assist_quick_alert_state
            SET claim_ms=NULL, last_sent_ms=?
            WHERE alert_key=? AND claim_ms=?
            """,
            (now_ms, key, claim_ms),
        )
