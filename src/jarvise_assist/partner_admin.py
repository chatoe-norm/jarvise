"""Admin-only Telegram commands for the partner unit/NAV ledger (P2/P3).

Owner private chat only. Decimal only. Partner notifications go through send_to_partner.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvise_assist import partner_fx as fx
from jarvise_assist import partner_kyc as pk
from jarvise_assist import partner_ledger as pl
from jarvise_assist import partner_rules
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_thb as thb
from jarvise_assist.futures import build_futures_client
from jarvise_assist.partner_owner_settings import HOUR_MS, owner_tx_max_age_hours
from jarvise_assist.partner_value import (
    AccountValue,
    AccountValueError,
    read_account_value,
)
from jarvise_ingest.db import transaction

if TYPE_CHECKING:
    from jarvise_assist.partner_audit import GuardResult

logger = logging.getLogger(__name__)

# Connection for this call stack only. The on/off flag is still read from SQLite
# at each send; this does not cache the flag.
_PARTNER_DB: contextvars.ContextVar[sqlite3.Connection | None] = contextvars.ContextVar(
    "jarvise_partner_db", default=None
)

BANGKOK = timezone(timedelta(hours=7), name="Asia/Bangkok")

_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-\u0E00-\u0E7F]{1,24}$")
_AMOUNT_RE = re.compile(r"^(?:[0-9]{1,9}(?:\.[0-9]{1,6})?|[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,6})?)$")
_CMD_RE = re.compile(r"^\s*p(\s|$)", re.IGNORECASE)
_REQ_ID_RE = re.compile(r"^pr_[0-9a-f]{16}$")
_GUARD_FORCE_RE = re.compile(r"^(pr_[0-9a-f]{16}):([0-9]{10})$")
# Confirm binds to a single-use preview token (fits Telegram's 64-byte limit).
_OWNER_CONFIRM_RE = re.compile(r"^pa:oy:([0-9a-f]{32})$")
_OWNER_CANCEL_RE = re.compile(r"^pa:on:([0-9a-f]{32})$")
_WEB_CONFIRM_RE = re.compile(r"^pa:wy:([0-9]+):([0-9a-f]{32})$")
_WEB_CANCEL_RE = re.compile(r"^pa:wn:([0-9]+):([0-9a-f]{32})$")
_FEE_CONFIRM_RE = re.compile(r"^pa:sy:([0-9]+):([0-9a-f]{32})$")
_FEE_CANCEL_RE = re.compile(r"^pa:sn:([0-9]+):([0-9a-f]{32})$")
_LIMIT_CONFIRM_RE = re.compile(r"^pa:ly:([0-9]+):([0-9a-f]{32})$")
_LIMIT_CANCEL_RE = re.compile(r"^pa:ln:([0-9]+):([0-9a-f]{32})$")
_WEB_GATE_MS = 600_000
WEB_GATED_CMDS = frozenset({"add", "cost", "invite", "unbind"})


class _EpochNotCaptured:
    """The caller did not read the epoch yet. Dispatch reads it before any external work."""


_EPOCH_NOT_CAPTURED = _EpochNotCaptured()
WEB_OWN_CMDS = frozenset(
    {"init", "dep", "cv", "wd", "close", "paid", "fix", "carry", "owner", "fee", "limits"}
)
_WEB_REJECTED_CMDS = frozenset({"kyc", "help", "overview", "due", "closed"})
_GATE_EXPIRED_MSG = "คำสั่งจากเว็บหมดอายุแล้ว — ส่งใหม่จากหน้าแอดมิน"
_GATE_CLOSED_MSG = "คำสั่งนี้ปิดไปแล้ว"
_GATE_BAD_MSG = "ปุ่มไม่ถูกต้อง"
# Free text from the web (cost/carry/fix reason, paid note); matches partner_thb.parse_paid_command.
_WEB_TEXT_MAX = 200
_WEB_TEXT_LONG_MSG = f"ข้อความยาวเกิน {_WEB_TEXT_MAX} ตัวอักษร"
_TRAN_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
_OWNER_STALE_MSG = "การ์ดหมดอายุแล้ว — พิมพ์คำสั่งใหม่"
_GUARD_OVERRIDE_S = 900
_GUARD_FUTURE_S = 60
_GUARD_MARKER = "\n\n⚠️ ตรวจยอดโอน"
_OWNER_TX_MAX_INCOME = Decimal("1")
_OWNER_HIST_CMD = "jarvise assist partner-record-owner-tx"
_OWNER_HIST_HINT = f"ใช้คำสั่งบันทึกย้อนหลัง {_OWNER_HIST_CMD} (บน VPS) แทน"
_OWNER_MULTI_MSG = f"มีเงินโอนอื่นที่ยังไม่บันทึก — {_OWNER_HIST_HINT}"
_OWNER_OPEN_POS_MSG = f"มีโพซิชันเปิดอยู่ — uPnL อาจเพี้ยน · {_OWNER_HIST_HINT}"
_OWNER_V_FAIL_MSG = f"อ่านยอดพอร์ตไม่ได้ — {_OWNER_HIST_HINT}"
_OWNER_AMOUNT_MAX_MSG = "จำนวนใหญ่เกินที่ปุ่มยืนยันรองรับ — แบ่งรายการหรือใช้เครื่องมือย้อนหลัง"
_OWNER_MAX_MICRO = 999_999_999_999
_UNRECORDED_MSG = "มีเงินโอนเข้า/ออกที่ยังไม่บันทึก — บันทึกด้วย p owner ก่อน"
_DEPOSIT_BLOCK_MSG = "ยกเลิกแล้วพิมพ์ p dep <ชื่อ> <ยอดจริง> ใหม่ — ยังไม่เห็นเงินเข้าหรือยอดไม่ตรง"

_CENT = Decimal("0.01")
_NAV_Q = Decimal("0.000001")
_UNIT_Q = Decimal("0.0001")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_NAV_WARN = Decimal("0.10")
_MAX_PARTNERS_SHOWN = 40

HELP_TEXT = (
    "คำสั่งพอร์ตร่วม (แอดมินเท่านั้น)\n"
    "p — สรุปพอร์ต\n"
    "p help — รายการคำสั่ง\n"
    "p init — ตั้งต้นครั้งแรก\n"
    "p add <ชื่อ> — เพิ่มพาร์ทเนอร์ (ใช้ส่วนแบ่งค่าเริ่มต้น)\n"
    "p fee — ดูส่วนแบ่งแอดมิน\n"
    "p fee default <เปอร์เซ็นต์> — เปลี่ยนค่าเริ่มต้น (ยืนยันก่อน)\n"
    "p fee <ชื่อ> <เปอร์เซ็นต์|default> — กำหนดส่วนแบ่งรายคน (ยืนยันก่อน)\n"
    "p limits — ดูเงื่อนไขพอร์ต\n"
    "p limits <convert|withdraw|deposit|close|request|invite|maxthb|spread|telegram> "
    "<ค่า|on|off> — เปลี่ยนเงื่อนไข (ยืนยันก่อน)\n"
    "p dep <ชื่อ> <จำนวน> — บันทึกฝาก (ยืนยันก่อน)\n"
    "p cost <ชื่อ> <ทุนใหม่> <เหตุผล> — ปรับทุน (เหตุผลอย่างน้อย 10 ตัวอักษร)\n"
    "p invite <ชื่อ> — ออกลิงก์เชิญผูก Telegram\n"
    "p unbind <ชื่อ> — ยกเลิกการผูก Telegram\n"
    "p cv <ชื่อ> — สร้างคำขอทบกำไร\n"
    "p wd <ชื่อ> — สร้างคำขอถอนกำไร\n"
    "p close <ชื่อ> — สร้างคำขอปิดพอร์ต\n"
    "p closed — พาร์ทเนอร์ที่ปิดแล้ว\n"
    "p due — รายการค้างจ่ายและคำขอค้าง\n"
    "p paid <เป้าหมาย> sold= rate= trade= net= — บันทึกโอนเงินบาท (ยืนยันก่อน)\n"
    "p fix <#รหัส> — แก้ไขรายการเงินบาทที่บันทึกแล้ว (ยืนยันก่อน)\n"
    "p kyc — สถานะข้อมูลรับเงิน\n"
    "p kyc <ชื่อ> — ดูข้อมูลรับเงินเต็ม\n"
    "p kyc <ชื่อ> set <เหตุผล> — แก้ข้อมูลรับเงิน (บรรทัดถัดไปเป็นฟอร์ม)\n"
    "p owner dep <จำนวน> [tranId] — บันทึก owner_deposit (จับคู่โอนเข้า Binance)\n"
    "p owner wd <จำนวน> [tranId] — บันทึก owner_redeem (จับคู่โอนออก Binance)\n"
    "ห้ามบันทึกเงินเข้า/ออกของเจ้าของด้วยคำสั่งฝากหรือถอนของแอดมิน"
)

_GATE_MSG = "คำสั่งพอร์ตร่วมใช้ได้เฉพาะแชทส่วนตัวกับบอท"
_FAIL_MSG = "ทำไม่สำเร็จ — ยังไม่บันทึกอะไร"
TELEGRAM_PARTNER_OFF_MSG = (
    "สร้างบัญชีพาร์ทเนอร์ผ่าน LINE MiniApp เท่านั้น\nCreate partner accounts in the LINE MiniApp only."
)
_ONE_LINE_MSG = "ส่งทีละคำสั่ง (1 บรรทัดต่อข้อความ)"

_STORE_TH: dict[str, str] = {
    "not_found": "ไม่พบพาร์ทเนอร์",
    "closed": "พาร์ทเนอร์ปิดแล้ว",
    "duplicate_name": "มีชื่อนี้แล้ว — ใช้ชื่อใหม่",
    "bad_name": "ชื่อว่างไม่ได้",
    "nav_not_positive": "ยอดพอร์ตน้อยกว่าเงินฝาก — เงินเข้า futures wallet แล้วหรือยัง",
    "amount_not_positive": "จำนวนต้องมากกว่าศูนย์",
    "below_min_deposit": "ต่ำกว่ายอดฝากขั้นต่ำ",
    "request_pending": "มีรายการค้างอยู่",
    "request_not_pending": "รายการนี้ปิดไปแล้ว",
    "reason_short": "เหตุผลสั้นเกินไป (อย่างน้อย 10 ตัวอักษร)",
    "cost_negative": "ทุนติดลบไม่ได้",
    "bad_number": "ตัวเลขไม่ถูกต้อง",
    "bad_amount": f"จำนวนไม่ถูกต้อง — ต้องมากกว่าศูนย์และทศนิยมไม่เกิน {ps.OWNER_AMOUNT_DECIMALS} ตำแหน่ง",
    "bad_args": "อาร์กิวเมนต์ไม่ครบ",
    "no_admin": "ยังไม่มีแอดมิน",
    "deposit_pending": "มีรายการฝากค้างอยู่",
    "ledger_unverified": "สมุดไม่ตรงกับประวัติ — ยังไม่บันทึก",
    "integrity_error": "บันทึกไม่สำเร็จ — สมุดไม่เปลี่ยน",
    "first_deposit_must_equal_value": "ฝากครั้งแรกต้องเท่ากับยอดพอร์ต",
    "amount_too_large": _OWNER_AMOUNT_MAX_MSG,
    "admin_has_partners": "ปิดแอดมินไม่ได้ ขณะที่ยังมีพาร์ทเนอร์ถือหน่วย",
    "no_profit": "ยังไม่มีกำไร",
    "below_min": "กำไรน้อยเกินไป",
    "not_due": "รายการนี้ปิดไปแล้ว",
    "payout_due": "มียอดค้างจ่าย — โอน USDT ออกแล้วกด 📤 ก่อน (p due)",
    "kyc_required": "ยังไม่มีข้อมูลรับเงิน",
    "kyc_locked": "บันทึกข้อมูลรับเงินแล้ว แก้ไขเองไม่ได้",
    "kyc_draft_expired": "ฟอร์มหมดอายุ — ให้ส่งใหม่",
    "kyc_invalid": "ข้อมูลรับเงินไม่ครบหรือไม่ถูกต้อง",
    "kyc_key": "ยังไม่ได้ตั้งคีย์ข้อมูลรับเงิน",
    "admin_exempt": "แอดมินไม่ต้องกรอก",
    "stale_epoch": "คำสั่งนี้สร้างก่อนรีเซ็ตบัญชี — ส่งใหม่",
    "command_cancelled": "คำสั่งนี้สร้างก่อนรีเซ็ตบัญชี — ส่งใหม่",
}

_VALUE_TH: dict[str, str] = {
    "no_client": "อ่านยอดไม่ได้ — ไม่มีคีย์อ่าน",
    "read_failed": "อ่านยอดไม่สำเร็จ",
    "bad_payload": "ข้อมูลจากตลาดไม่ถูกต้อง",
    "no_usdt_row": "ไม่พบยอด USDT ใน futures wallet",
    "non_usdt_asset": "มีสินทรัพย์อื่นในวอลเล็ต",
    "non_usdt_position": "มีโพซิชันที่ไม่ใช่ USDT",
    "wallet_moving": "ยอดวอลเล็ตเปลี่ยนระหว่างอ่าน — ลองใหม่",
    "value_not_positive": "ยอดพอร์ตต้องมากกว่าศูนย์",
}


def fmt_usdt(value: Decimal) -> str:
    q = Decimal(value).quantize(_CENT, rounding=ROUND_DOWN)
    if q == 0:
        return "0.00"
    sign = "-" if q < 0 else ""
    body = f"{abs(q):,.2f}"
    return f"{sign}{body}"


def fmt_signed_usdt(value: Decimal) -> str:
    q = Decimal(value).quantize(_CENT, rounding=ROUND_DOWN)
    if q == 0:
        return "0.00"
    if q > 0:
        return f"+{q:,.2f}"
    return f"{q:,.2f}"


def fmt_pct(numer: Decimal, denom: Decimal) -> str:
    if Decimal(denom) == 0:
        return "—"
    pct = (Decimal(numer) / Decimal(denom) * Decimal("100")).quantize(_CENT, rounding=ROUND_DOWN)
    if pct == 0:
        return "0.00%"
    if pct > 0:
        return f"{pct:.2f}%"
    return f"{pct:.2f}%"


def fmt_nav(value: Decimal) -> str:
    q = Decimal(value).quantize(_NAV_Q, rounding=ROUND_DOWN)
    return f"{q:.6f}"


def fmt_units(value: Decimal) -> str:
    q = Decimal(value).quantize(_UNIT_Q, rounding=ROUND_DOWN)
    return f"{q:,.4f}"


def thai_reason(code: str, *, detail: str = "") -> str:
    if code in _STORE_TH:
        return _STORE_TH[code]
    if code in _VALUE_TH:
        base = _VALUE_TH[code]
        if detail and code in ("non_usdt_asset", "non_usdt_position"):
            return f"{base} ({detail})"
        return base
    return f"ทำไม่ได้ ({code})"


def parse_amount(raw: str, *, allow_zero: bool) -> Decimal | None:
    if not _AMOUNT_RE.match(raw):
        return None
    cleaned = raw.replace(",", "")
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    if allow_zero:
        if value < 0:
            return None
    elif value <= 0:
        return None
    return value


@contextmanager
def bind_partner_conn(conn: sqlite3.Connection) -> Iterator[None]:
    """Expose ``conn`` to ``send_to_partner`` for the current call stack."""
    token = _PARTNER_DB.set(conn)
    try:
        yield
    finally:
        _PARTNER_DB.reset(token)


def _partner_channel_on(conn: sqlite3.Connection) -> bool:
    """Today's behaviour when the switch cannot be read. Never raises."""
    try:
        return ps.get_telegram_partner_enabled(conn)
    except Exception:  # noqa: BLE001
        logger.warning("partner telegram switch unreadable; keeping partner routes")
        return True


class PartnerSendSkipped:
    """Partner Telegram is off. Falsy, so it is not a successful send, and not a failure."""

    skipped = True

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "PartnerSendSkipped()"


PARTNER_SEND_SKIPPED = PartnerSendSkipped()


def partner_send_skipped(result: Any) -> bool:
    return bool(getattr(result, "skipped", False))


def partner_send_failed(result: Any) -> bool:
    """A real send failure. A skipped (channel off) result is not a failure."""
    return not partner_send_skipped(result) and not result


def partner_send_ok(result: Any) -> bool:
    """True only when a partner message was actually handed to Telegram."""
    return bool(result) and not partner_send_skipped(result)


def kind_th(kind: str) -> str:
    return {
        "deposit": "ฝาก",
        "convert": "ทบกำไร",
        "withdraw_profit": "ถอนกำไร",
        "close": "ปิดพอร์ต",
    }.get(kind, kind)


def send_to_partner(
    send: Any,
    row: sqlite3.Row | dict[str, Any],
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    conn: sqlite3.Connection | None = None,
) -> bool | PartnerSendSkipped:
    """Send to a bound non-admin partner. All callback_data must start with pp:.

    When partner Telegram is off, return ``PARTNER_SEND_SKIPPED`` without calling
    ``send``. If ``send`` itself returns that sentinel, return it unchanged so a
    nested call is not reported as a successful send. The log line has no chat
    id and no message body.
    """
    try:
        tg = row["telegram_user_id"] if not isinstance(row, dict) else row.get("telegram_user_id")
        is_admin = int(row["is_admin"] if not isinstance(row, dict) else row.get("is_admin") or 0)
        if tg is None or is_admin == 1:
            return False
        owner = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
        if str(tg) == owner:
            return False
        if reply_markup is not None:
            for row_btns in reply_markup.get("inline_keyboard") or []:
                for btn in row_btns:
                    data = str(btn.get("callback_data") or "")
                    if not data.startswith("pp:"):
                        return False
        db = conn if conn is not None else _PARTNER_DB.get()
        if db is not None and not _partner_channel_on(db):
            logger.info("partner telegram notice skipped")
            return PARTNER_SEND_SKIPPED
        result = send(text, reply_markup=reply_markup, chat_id=str(tg), protect_content=True)
        if partner_send_skipped(result):
            return PARTNER_SEND_SKIPPED
        return result is not None and result is not False
    except Exception as exc:  # noqa: BLE001
        logger.warning("partner send failed: %s", type(exc).__name__)
        return False


def _parse_kyc_command(parts: list[str], rest: str) -> dict[str, Any]:
    """First line only. The form is the remaining lines and is not split()."""
    if len(parts) == 2:
        return {"cmd": "kyc_list"}
    if len(parts) == 3 and _NAME_RE.match(parts[2]):
        return {"cmd": "kyc_show", "name": parts[2]}
    if len(parts) >= 5 and parts[3].lower() == "set" and _NAME_RE.match(parts[2]):
        return {"cmd": "kyc_set", "name": parts[2], "reason": " ".join(parts[4:]), "form": rest}
    return {"error": "usage"}


def parse_partner_command(text: str) -> dict[str, Any] | None:
    raw = text or ""
    if not _CMD_RE.match(raw):
        return None
    first, _, rest = raw.partition("\n")
    first_parts = first.strip().split()
    if len(first_parts) >= 2 and first_parts[1].lower() == "kyc":
        return _parse_kyc_command(first_parts, rest)
    if len(first_parts) >= 2 and first_parts[1].lower() in ("paid", "fix", "carry"):
        return {"cmd": first_parts[1].lower(), "raw": raw}
    parts = raw.strip().split()
    if not parts:
        return None
    if len(parts) == 1:
        return {"cmd": "overview"}
    head = parts[1].lower()
    if head == "help" and len(parts) == 2:
        return {"cmd": "help"}
    if head == "init" and len(parts) == 2:
        return {"cmd": "init"}
    if head == "add":
        if len(parts) != 3 or not _NAME_RE.match(parts[2]):
            return {"error": "usage"}
        return {"cmd": "add", "name": parts[2]}
    if head == "dep":
        if len(parts) != 4 or not _NAME_RE.match(parts[2]):
            return {"error": "usage"}
        amount = parse_amount(parts[3], allow_zero=False)
        if amount is None:
            return {"error": "usage"}
        return {"cmd": "dep", "name": parts[2], "amount": amount}
    if head == "cost":
        if len(parts) < 5 or not _NAME_RE.match(parts[2]):
            return {"error": "usage"}
        new_cost = parse_amount(parts[3], allow_zero=True)
        if new_cost is None:
            return {"error": "usage"}
        reason = " ".join(parts[4:])
        return {"cmd": "cost", "name": parts[2], "new_cost": new_cost, "reason": reason}
    if head == "invite":
        if len(parts) != 3 or not _NAME_RE.match(parts[2]):
            return {"error": "usage"}
        return {"cmd": "invite", "name": parts[2]}
    if head == "unbind":
        if len(parts) != 3 or not _NAME_RE.match(parts[2]):
            return {"error": "usage"}
        return {"cmd": "unbind", "name": parts[2]}
    if head == "cv":
        if len(parts) != 3 or not _NAME_RE.match(parts[2]):
            return {"error": "usage"}
        return {"cmd": "cv", "name": parts[2]}
    if head == "wd":
        if len(parts) != 3 or not _NAME_RE.match(parts[2]):
            return {"error": "usage"}
        return {"cmd": "wd", "name": parts[2]}
    if head == "close":
        if len(parts) != 3 or not _NAME_RE.match(parts[2]):
            return {"error": "usage"}
        return {"cmd": "close", "name": parts[2]}
    if head == "closed" and len(parts) == 2:
        return {"cmd": "closed"}
    if head == "due" and len(parts) == 2:
        return {"cmd": "due"}
    if head == "owner":
        if len(parts) not in (4, 5):
            return {"error": "usage"}
        side = parts[2].lower()
        if side not in ("dep", "wd"):
            return {"error": "usage"}
        amount = parse_amount(parts[3], allow_zero=False)
        if amount is None:
            return {"error": "usage"}
        tran_id: str | None = None
        if len(parts) == 5:
            if not _TRAN_ID_RE.match(parts[4]):
                return {"error": "usage"}
            tran_id = parts[4]
        return {"cmd": "owner", "side": side, "amount": amount, "tran_id": tran_id}
    if head == "fee":
        if len(parts) == 2:
            return {"cmd": "fee", "mode": "show"}
        if len(parts) == 4 and parts[2].lower() == "default":
            bps = ps.canonical_fee_percent(parts[3])
            if bps is None:
                return {"error": "usage"}
            return {"cmd": "fee", "mode": "default", "bps": bps}
        if len(parts) == 4 and _NAME_RE.match(parts[2]):
            if parts[3].lower() == "default":
                return {"cmd": "fee", "mode": "partner", "name": parts[2], "bps": None}
            bps = ps.canonical_fee_percent(parts[3])
            if bps is None:
                return {"error": "usage"}
            return {"cmd": "fee", "mode": "partner", "name": parts[2], "bps": bps}
        return {"error": "usage"}
    if head == "limits":
        if len(parts) == 2:
            return {"cmd": "limits", "mode": "show"}
        if len(parts) == 4 and parts[2].lower() in ps.LIMIT_KINDS:
            canonical = ps.canonical_limit_value(parts[2].lower(), parts[3])
            if canonical is None:
                return {"error": "usage"}
            return {"cmd": "limits", "mode": "set", "kind": parts[2].lower(), "value": canonical}
        return {"error": "usage"}
    return {"error": "usage"}


def is_admin_private(chat: dict[str, Any] | None, from_user: dict[str, Any] | None) -> bool:
    expected = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not expected or not isinstance(chat, dict) or not isinstance(from_user, dict):
        return False
    return (
        str(chat.get("id")) == expected
        and str(chat.get("type") or "") == "private"
        and str(from_user.get("id")) == expected
    )


def _has_events(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM partner_event LIMIT 1 -- partner-event: all-history").fetchone()
    return row is not None


def _find_partner_by_name(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    key = ps.name_key(name)
    if not key:
        return None
    for row in ps.list_partners(conn):
        if ps.name_key(str(row["name"])) == key:
            return row
    return None


def _name_taken_text(name: str, *, closed: bool) -> str:
    if closed:
        return f"{name} ปิดแล้ว — ใช้ชื่อนี้ซ้ำไม่ได้\nเปิดบัญชีใหม่ด้วยชื่อใหม่ (p add <ชื่อใหม่>)"
    return f"มีชื่อ {name} อยู่แล้ว — ใช้ชื่อใหม่"


def _pending_request(conn: sqlite3.Connection, partner_id: str, *, now_ms: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM partner_request
        WHERE partner_id = ? AND status = 'pending' AND expires_at_ms > ?
        ORDER BY created_at_ms DESC LIMIT 1
        """,
        (partner_id, int(now_ms)),
    ).fetchone()


def _latest_nav(conn: sqlite3.Connection) -> tuple[Decimal, int] | None:
    from jarvise_assist.partner_epoch import event_floor_rowid

    row = conn.execute(
        """
        SELECT nav, COALESCE(effective_at_ms, created_at_ms) AS t
        FROM partner_event -- partner-event: floor
        WHERE rowid > ?
        ORDER BY t DESC, rowid DESC
        LIMIT 1
        """,
        (event_floor_rowid(conn),),
    ).fetchone()
    if row is None:
        return None
    try:
        return Decimal(str(row["nav"])), int(row["t"])
    except (InvalidOperation, ValueError, TypeError):
        return None


def _deposit_buttons(request_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ บันทึกฝาก", "callback_data": f"pa:dy:{request_id}"},
                {"text": "✖️ ยกเลิก", "callback_data": f"pa:dn:{request_id}"},
            ]
        ]
    }


def _request_buttons(request_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ ยืนยัน", "callback_data": f"pa:ry:{request_id}"},
                {"text": "✖️ ปฏิเสธ", "callback_data": f"pa:rn:{request_id}"},
            ]
        ]
    }


def _guard_deposit_buttons(rid: str, ts_s: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "⚠️ ยืนยันทั้งที่มีเตือน", "callback_data": f"pa:df:{rid}:{ts_s}"}],
            [{"text": "✖️ ยกเลิก", "callback_data": f"pa:dn:{rid}"}],
        ]
    }


def _guard_request_buttons(rid: str, ts_s: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "⚠️ ยืนยันทั้งที่มีเตือน", "callback_data": f"pa:rf:{rid}:{ts_s}"}],
            [{"text": "✖️ ปฏิเสธ", "callback_data": f"pa:rn:{rid}"}],
        ]
    }


def _paid_button(request_id: str) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "📤 USDT ออกจากพอร์ตแล้ว", "callback_data": f"pa:pd:{request_id}"}]]}


def _admin_guard_seen() -> None:
    """Admin guard evaluations never store the display cache — only invalidate."""
    from jarvise_assist import partner_unrecorded as pu

    pu.invalidate_display_cache()


def _transfer_guard(
    conn: sqlite3.Connection,
    client: Any,
    *,
    now_ms: int,
    req: sqlite3.Row | dict[str, Any],
) -> tuple[GuardResult, str]:
    """Run confirm-time transfer guard. Lazy-imports partner_audit (never at module load).

    Always invalidates the portal display cache (never stores): deposit-context
    results are hypothetical and must not unlock a cached clear/unrecorded.
    """
    from jarvise_assist.partner_audit import GuardResult as _GuardResult
    from jarvise_assist.partner_audit import format_guard_th, guard_check, load_state

    try:
        deposit_request_id: str | None = None
        deposit_amount: Decimal | None = None
        deposit_partner: str | None = None
        if str(req["kind"]) == "deposit":
            deposit_request_id = str(req["id"])
            deposit_amount = ps.usdt_from_micro(int(req["quote_gross_micro"] or 0))
            partner = ps.get_partner(conn, str(req["partner_id"]))
            deposit_partner = str(partner["name"]) if partner is not None else "?"
        result = guard_check(
            conn,
            client,
            now_ms=int(now_ms),
            deposit_request_id=deposit_request_id,
            deposit_amount=deposit_amount,
            deposit_partner=deposit_partner,
        )
        _admin_guard_seen()
        last_ok_ms: int | None = None
        if result.status != "ok":
            row = conn.execute("PRAGMA database_list").fetchone()
            db_file = ""
            if row is not None:
                db_file = str(row["file"] if hasattr(row, "keys") else row[2] or "")
            if db_file:
                state = load_state(Path(db_file).with_name("partner_audit_state.json"))
                lok = state.get("last_ok_ms")
                last_ok_ms = int(lok) if lok is not None else None
        return result, format_guard_th(result, last_ok_ms=last_ok_ms)
    except Exception as exc:  # noqa: BLE001
        logger.warning("partner transfer guard error type=%s", type(exc).__name__)
        _admin_guard_seen()
        err = _GuardResult(
            status="error",
            checked_at_ms=int(now_ms),
            findings=[],
            warn=True,
            error=type(exc).__name__,
        )
        return err, format_guard_th(err, last_ok_ms=None)


def _should_run_guard(*, force: bool, ts_s: int | None, now_ms: int) -> bool:
    if not force:
        return True
    if ts_s is None:
        return True
    now_s = int(now_ms) // 1000
    if int(ts_s) > now_s + _GUARD_FUTURE_S:
        return True
    if now_s - int(ts_s) > _GUARD_OVERRIDE_S:
        return True
    return False


def _merge_guard_text(orig: str, guard_text: str) -> str:
    base = orig
    idx = base.find(_GUARD_MARKER)
    if idx >= 0:
        base = base[:idx]
    return base + "\n\n" + guard_text


def _guard_ok_suffix(result: GuardResult) -> str:
    if result.status == "not_init":
        return ""
    info_n = sum(1 for f in result.findings if f.code in ("near_amount", "non_usdt"))
    line = "\n✅ ตรวจยอดโอนแล้ว ไม่พบรายการค้าง"
    if info_n:
        line += f" (มีหมายเหตุ {info_n} — ดู partner-audit)"
    return line


def _blocks_on_unrecorded(result: GuardResult) -> bool:
    """cv/wd/close confirm: require status ok; never force on unknown/fetch failure."""
    if result.status != "ok":
        return True
    return any(f.code in ("transfer_in_unrecorded", "transfer_out_unrecorded") for f in result.findings)


def _blocks_on_deposit(result: GuardResult) -> str | None:
    """Deposit confirm hard-block reason, or None when confirm may proceed/force.

    Always refuse on fetch failure and on leftover / this-deposit findings.
    Returns a short reason code for the callback result.
    """
    if result.status != "ok":
        return "unrecorded_transfer"
    codes = {str(f.code) for f in result.findings}
    if codes & {"transfer_in_unrecorded", "transfer_out_unrecorded"}:
        return "unrecorded_transfer"
    if codes & {"this_deposit_not_seen", "this_deposit_amount_diff"}:
        return "deposit_not_matched"
    return None


def _open_unrecorded_overview(conn: sqlite3.Connection, futures: Any, *, now_ms: int) -> tuple[str, int]:
    """Return (status, count). Live clear overrides a stale state-file list.

    When live guard succeeds, count is from transfer_in/out_unrecorded findings
    (not the state-file hint). Fetch failure / unknown stays unknown with 0.

    Invalidates the portal display cache on every evaluation (never stores),
    including a raising guard stub.
    """
    from jarvise_assist.partner_audit import guard_check

    client = _resolve_client(futures)
    try:
        if client is None:
            live = "unknown"
            live_count = 0
        else:
            result = guard_check(conn, client, now_ms=int(now_ms))
            if str(result.status) != "ok":
                live = "unknown"
                live_count = 0
            else:
                live_count = sum(
                    1
                    for f in result.findings
                    if str(f.code) in ("transfer_in_unrecorded", "transfer_out_unrecorded")
                )
                live = "unrecorded" if live_count else "clear"
    except Exception:
        _admin_guard_seen()
        raise
    _admin_guard_seen()
    if live == "clear":
        return "clear", 0
    if live == "unrecorded":
        return "unrecorded", live_count
    return "unknown", 0


def _settled_view(conn: sqlite3.Connection, rid: str) -> tuple[str, dict[str, Any]]:
    """Render admin message text from the DB row (never from callback message.text)."""
    empty: dict[str, Any] = {"inline_keyboard": []}
    req = ps.get_request(conn, rid)
    if req is None:
        return "รายการนี้ปิดไปแล้ว", empty
    partner = ps.get_partner(conn, str(req["partner_id"]))
    pname = str(partner["name"]) if partner is not None else "?"
    status = str(req["status"])
    kind = str(req["kind"])
    payout_state = str(req["payout_state"] or "none")

    if status == "rejected":
        if kind == "deposit":
            return "ยกเลิกแล้ว", empty
        return "ปฏิเสธแล้ว", empty
    if status == "cancelled":
        return "ยกเลิกอัตโนมัติ — ไม่มีกำไรแล้ว ณ ตอนยืนยัน", empty
    if status == "confirmed":
        if payout_state == "due":
            x = ps.usdt_from_micro(int(req["payout_micro"] or 0))
            body = (
                f"✅ ยืนยันแล้ว · ค้างจ่าย {fmt_usdt(x)} USDT ให้ {pname}\nโอน USDT ออกจาก futures wallet แล้วกด 📤"
            )
            body += "\n" + pk.payout_account_line(
                conn,
                partner_id=str(req["partner_id"]),
                payout_kyc_id=req["payout_kyc_id"],
                partner_name=pname,
            )
            return body, _paid_button(rid)
        if payout_state == "paid":
            x = ps.usdt_from_micro(int(req["payout_micro"] or 0))
            is_admin = partner is not None and int(partner["is_admin"] or 0) == 1
            recorded = fx.current_fx(conn, rid)
            paid_at = req["paid_at_ms"]
            cash_out = str(kind) in ("withdraw_profit", "close") and int(req["payout_micro"] or 0) > 0
            if not is_admin and recorded is not None:
                return (
                    f"💸 บันทึกโอนเงินบาทแล้ว · {pname} · "
                    f"{thb.fmt_thb(int(recorded['net_satang']))} บาท (#{thb.short_id(rid)})"
                ), empty
            if not is_admin and fx.unsellable(conn, req):
                return f"💸 โอนแล้ว {fmt_usdt(x)} USDT ให้ {pname}", empty
            if (
                not is_admin
                and cash_out
                and paid_at is not None
                and int(paid_at) >= int(fx.THB_FLOW_SINCE_MS)
            ):
                return (
                    f"📤 USDT ออกจากพอร์ตแล้ว · {pname} · {fmt_usdt(x)} USDT · "
                    f"รอบันทึกเงินบาท (p paid #{thb.short_id(rid)} …)"
                ), empty
            return f"💸 โอนแล้ว {fmt_usdt(x)} USDT ให้ {pname}", empty
        if kind == "deposit":
            x = ps.usdt_from_micro(int(req["quote_gross_micro"] or 0))
            return f"✅ บันทึกฝากแล้ว · {pname} {fmt_usdt(x)} USDT", empty
        if kind == "convert":
            return f"✅ ทบกำไร {pname} แล้ว", empty
        return f"✅ ยืนยันแล้ว · ปิด {pname} แล้ว (ไม่มีเงินออก)", empty
    return "รายการนี้ปิดไปแล้ว", empty


def _init_buttons() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ ตั้งต้น", "callback_data": "pa:iy"},
                {"text": "✖️ ยกเลิก", "callback_data": "pa:in"},
            ]
        ]
    }


def _resolve_client(futures: Any) -> Any:
    if futures is not None:
        return futures
    return build_futures_client()


def _read_v(futures: Any, *, now_ms: int) -> AccountValue | AccountValueError:
    return read_account_value(_resolve_client(futures), now_ms=now_ms)


def _bangkok_stamp(now_ms: int) -> str:
    dt = datetime.fromtimestamp(now_ms / 1000, tz=BANGKOK)
    return dt.strftime("%d/%m %H:%M")


def _state_emoji(state: str) -> str:
    if state == "up":
        return "🟢"
    if state == "down":
        return "🔴"
    return "⚪"


def _fee_if_closed(view: dict[str, Any]) -> Decimal:
    if not view.get("ok"):
        return _ZERO
    profit = Decimal(view.get("profit") or 0)
    if profit <= 0:
        return _ZERO
    return Decimal(view.get("fee") or 0)


def overview_snapshot(
    conn: sqlite3.Connection,
    av: AccountValue | AccountValueError,
    *,
    now_ms: int,
    futures: Any = None,
    read_guard: bool = True,
) -> dict[str, Any]:
    """Numbers behind ``p``. ``read_guard`` false skips the live transfer check.

    The Telegram formatter still prints only the first 40 active partners.
    This dict keeps every active partner. A failed account read or a transfer
    gate that is not ``clear`` leaves partner value, profit, and fee empty.
    """
    if isinstance(av, AccountValue):
        account_ok = True
        error_code: str | None = None
        error_detail = ""
        value: Decimal | None = av.value
        wallet: Decimal | None = av.wallet
        unrealized: Decimal | None = av.unrealized
        open_positions: int | None = av.open_positions
        read_at_ms: int | None = av.read_at_ms
    else:
        account_ok = False
        error_code = av.reason
        error_detail = av.detail
        value = None
        wallet = None
        unrealized = None
        open_positions = None
        read_at_ms = None
    snap: dict[str, Any] = {
        "now_ms": int(now_ms),
        "stamp": _bangkok_stamp(now_ms),
        "initialized": _has_events(conn),
        "account_ok": account_ok,
        "error_code": error_code,
        "error_detail": error_detail,
        "value": value,
        "wallet": wallet,
        "unrealized": unrealized,
        "open_positions": open_positions,
        "read_at_ms": read_at_ms,
        "show_valuation": False,
        "unrecorded_status": None,
        "unrecorded_count": 0,
        "due": None,
        "units": None,
        "nav": None,
        "nav_error": None,
        "awaiting_thb": 0,
        "closed_count": 0,
        "pending_count": 0,
        "verify_ok": True,
        "verify_mismatch_count": 0,
        "partners": [],
    }
    if not snap["initialized"]:
        return snap

    if read_guard:
        status, unrecorded_n = _open_unrecorded_overview(conn, futures, now_ms=now_ms)
    else:
        status, unrecorded_n = "unknown", 0
    snap["unrecorded_status"] = status
    snap["unrecorded_count"] = int(unrecorded_n)
    snap["show_valuation"] = status == "clear" and account_ok

    due = ps.payouts_due_total(conn)
    u_total = ps.total_units(conn)
    snap["due"] = due
    snap["units"] = u_total
    if account_ok and value is not None:
        pool = value - due
        nav = pl.nav(pool, u_total)
        if isinstance(nav, pl.Refusal):
            snap["nav_error"] = nav.reason
        else:
            snap["nav"] = nav

    snap["awaiting_thb"] = len(fx.awaiting_thb(conn))
    all_partners = list(ps.list_partners(conn))
    active = [p for p in all_partners if str(p["status"]) == "active"]
    snap["closed_count"] = sum(1 for p in all_partners if str(p["status"]) == "closed")
    account_for_view = value if value is not None else _ZERO
    rows: list[dict[str, Any]] = []
    for p in active:
        pid = str(p["id"])
        units = ps.units_from_e8(int(p["units_e8"]))
        cost = ps.usdt_from_micro(int(p["cost_micro"]))
        row: dict[str, Any] = {
            "id": pid,
            "name": str(p["name"]),
            "state": None,
            "bound": p["telegram_user_id"] is not None,
            "joined_ms": partner_rules.joined_at_ms(conn, pid),
            "units": units,
            "cost": cost,
            "share": fmt_pct(units, u_total) if u_total > 0 else "—",
            "value": None,
            "profit": None,
            "fee_if_closed": None,
            "fee_bps": ps.effective_fee_bps(conn, p),
            "fee_source": (
                "admin"
                if int(p["is_admin"] or 0) == 1
                else "override"
                if ps.fee_is_override(p)
                else "default"
            ),
            "gross": None,
            "fee": None,
            "net": None,
            "view_ok": False,
        }
        if snap["show_valuation"]:
            view = ps.view_partner(conn, pid, account_for_view)
            if view.get("ok"):
                profit = Decimal(view["profit"])
                row["view_ok"] = True
                row["state"] = str(view["state"])
                row["value"] = Decimal(view["gross"])
                row["profit"] = profit
                row["fee_if_closed"] = _fee_if_closed(view)
                row["gross"] = Decimal(view["gross"])
                row["fee"] = Decimal(view["fee"])
                row["net"] = Decimal(view["net"])
        rows.append(row)
    snap["partners"] = rows
    pending_n = int(
        conn.execute(
            """
            SELECT COUNT(*) AS n FROM partner_request
            WHERE status = 'pending' AND expires_at_ms > ?
            """,
            (int(now_ms),),
        ).fetchone()["n"]
    )
    snap["pending_count"] = pending_n
    verify = ps.verify_ledger(conn)
    snap["verify_ok"] = bool(verify.get("ok"))
    snap["verify_mismatch_count"] = len(verify.get("mismatches") or [])
    return snap


def _overview_text(
    conn: sqlite3.Connection,
    av: AccountValue | AccountValueError,
    *,
    now_ms: int,
    futures: Any = None,
) -> str:
    return _format_overview(overview_snapshot(conn, av, now_ms=now_ms, futures=futures))


def _format_overview(snap: dict[str, Any]) -> str:
    lines: list[str] = [f"พอร์ตร่วม · {snap['stamp']}"]
    if not snap["initialized"]:
        lines.append("ยังไม่ได้ตั้งต้น")
        if snap["account_ok"]:
            lines.append(f"V {fmt_usdt(snap['value'])} USDT")
        elif isinstance(snap["error_code"], str):
            lines.append(thai_reason(snap["error_code"], detail=str(snap["error_detail"] or "")))
        lines.append("พิมพ์ p init")
        return "\n".join(lines)

    if not snap["account_ok"]:
        code = snap["error_code"]
        if isinstance(code, str):
            lines.append(thai_reason(code, detail=str(snap["error_detail"] or "")))
    else:
        lines.append(
            f"V {fmt_usdt(snap['value'])} · wallet {fmt_usdt(snap['wallet'])} · "
            f"ยังไม่ปิด {fmt_signed_usdt(snap['unrealized'])}"
        )
        lines.append(f"โพซิชันเปิด {snap['open_positions']}")
        due = snap["due"]
        lines.append(f"ค้างจ่าย {fmt_usdt(due)}")
        if due > 0:
            lines.append(f"⚠️ ค้างจ่าย {fmt_usdt(due)} — ถ้าโอน USDT ออกแล้วให้กด 📤 (p due)")
        if snap["nav_error"] is not None:
            lines.append(thai_reason(str(snap["nav_error"])))
        elif snap["nav"] is not None:
            lines.append(f"NAV {fmt_nav(snap['nav'])} · หน่วยรวม {fmt_units(snap['units'])}")

    status = snap["unrecorded_status"]
    unrecorded_n = int(snap["unrecorded_count"] or 0)
    if status == "unrecorded" and unrecorded_n > 0:
        lines.append(f"⚠️ มีเงินโอนที่ยังไม่บันทึก {unrecorded_n} รายการ — ตัวเลข partner ยังไม่ถูกต้อง")
    elif status == "unknown":
        lines.append("⚠️ กำลังตรวจยอดโอน — ตัวเลข partner อาจยังไม่ถูกต้อง")

    if snap["awaiting_thb"]:
        lines.append(f"รอบันทึกเงินบาท {snap['awaiting_thb']} รายการ (p due)")

    partners = list(snap["partners"])
    shown = partners[:_MAX_PARTNERS_SHOWN]
    total_fee = _ZERO
    for p in shown:
        name_line = f"· {p['name']}"
        if p["bound"]:
            name_line += " · TG ✅"
        joined = p["joined_ms"]
        if joined is not None:
            name_line += f" · เข้าร่วม {partner_rules.fmt_date(int(joined))}"
        block = [
            name_line,
            f"  หน่วย {fmt_units(p['units'])} · ส่วนแบ่ง {p['share']} · ทุน {fmt_usdt(p['cost'])}",
        ]
        if snap["show_valuation"] and p["view_ok"]:
            fee = p["fee_if_closed"] if isinstance(p["fee_if_closed"], Decimal) else _ZERO
            total_fee += fee
            profit = p["profit"] if isinstance(p["profit"], Decimal) else _ZERO
            if profit > 0:
                block.append(
                    "  กำไรก่อนหัก "
                    f"{fmt_usdt(p['gross'])} / ค่าธรรมเนียม {fmt_usdt(p['fee'])} / สุทธิ {fmt_usdt(p['net'])}"
                )
            else:
                block.append(f"  มูลค่า {fmt_usdt(p['gross'])}")
            pnl = Decimal(p["net"]) - Decimal(p["cost"])
            pct = fmt_pct(pnl, Decimal(p["cost"]))
            if pct != "—" and pnl > 0 and not pct.startswith("+"):
                pct = f"+{pct}"
            block.append(f"  {_state_emoji(str(p['state']))} {fmt_signed_usdt(pnl)} ({pct})")
        lines.extend(block)

    if len(partners) > _MAX_PARTNERS_SHOWN:
        lines.append(f"แสดง {_MAX_PARTNERS_SHOWN} จาก {len(partners)}")
    if snap["show_valuation"]:
        lines.append(f"ปิดแล้ว {snap['closed_count']} · ค่าธรรมเนียมถ้าปิดทั้งหมด {fmt_usdt(total_fee)}")
    else:
        lines.append(f"ปิดแล้ว {snap['closed_count']}")
    lines.append(f"รายการค้าง {snap['pending_count']}")
    if snap["verify_ok"]:
        lines.append("✅ ตรงกัน")
    else:
        lines.append(f"⚠️ ไม่ตรง {snap['verify_mismatch_count']} รายการ")
    return "\n".join(lines)


def due_snapshot(conn: sqlite3.Connection, *, now_ms: int) -> list[dict[str, Any]]:
    """Rows behind ``p due``, without buttons or the payout-account line."""
    settlements = fx.open_settlements(conn)
    rows: list[dict[str, Any]] = []
    for row in settlements:
        stage = str(row.get("stage") or "")
        name = str(row.get("partner_name") or "?")
        if stage == "due":
            decided = int(row.get("decided_at_ms") or row.get("created_at_ms") or now_ms)
            rows.append(
                {
                    "section": "due",
                    "request_id": str(row.get("id") or ""),
                    "name": name,
                    "kind": str(row.get("kind") or ""),
                    "amount": ps.usdt_from_micro(int(row.get("payout_micro") or 0)),
                    "age_ms": max(0, int(now_ms) - decided),
                    "expires_at_ms": None,
                }
            )
        elif stage == "awaiting_thb":
            paid = row.get("paid_at_ms")
            stamp = int(paid) if paid is not None else int(now_ms)
            rows.append(
                {
                    "section": "awaiting",
                    "name": name,
                    "kind": str(row.get("kind") or ""),
                    "amount": ps.usdt_from_micro(int(row.get("payout_micro") or 0)),
                    "age_ms": max(0, int(now_ms) - stamp),
                    "expires_at_ms": None,
                }
            )
        elif stage == "carry_closed":
            rows.append(
                {
                    "section": "carry",
                    "name": name,
                    "kind": "carry",
                    "amount": ps.usdt_from_micro(int(row.get("carry_micro") or 0)),
                    "age_ms": None,
                    "expires_at_ms": None,
                }
            )
    for req in ps.list_pending_requests(conn, now_ms=now_ms):
        partner = ps.get_partner(conn, str(req["partner_id"]))
        kind = str(req["kind"])
        amount = None
        if kind == "deposit":
            amount = ps.usdt_from_micro(int(req["quote_gross_micro"] or 0))
        created = int(req["created_at_ms"])
        rows.append(
            {
                "section": "pending",
                "name": str(partner["name"]) if partner is not None else "?",
                "kind": kind,
                "amount": amount,
                "age_ms": max(0, int(now_ms) - created),
                "expires_at_ms": int(req["expires_at_ms"]),
            }
        )
    return rows


def _mismatch_code(row: dict[str, Any]) -> str:
    """Short kind only. Never an id, a name, or an amount."""
    inv = row.get("invariant")
    if inv in {"I2", "I3", "I5", "I6"}:
        return str(inv)
    if "folded_units" in row:
        return "units_fold"
    if "expected_status" in row:
        return "status"
    if "payout_micro" in row or "cash_micro" in row:
        return "payout_amount"
    if "payout_state" in row:
        return "payout_state"
    if "matching_events" in row or "unexpected_events" in row or "event_id" in row:
        return "request_event"
    return "ledger"


def verify_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    result = ps.verify_ledger(conn)
    mismatches = result.get("mismatches") or []
    return {"ok": bool(result.get("ok")), "codes": [_mismatch_code(row) for row in mismatches]}


def kyc_list_snapshot(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Masked payout list. Does not reveal plaintext and does not purge drafts."""
    out: list[dict[str, Any]] = []
    for item in pk.list_kyc_status(conn):
        name = str(item["name"])
        if item["is_admin"]:
            out.append(_kyc_public(name, is_admin=True, state="admin", label=f"{name} · แอดมินไม่ต้องกรอก"))
            continue
        if item["state"] == "none":
            out.append(_kyc_public(name, is_admin=False, state="none", label=f"{name} · ยังไม่กรอก"))
            continue
        matches = bool(item.get("holder_matches"))
        flag = "" if matches else " ⚠️ ชื่อบัญชีไม่ตรง"
        bank = item.get("bank_code")
        last4 = item.get("account_last4")
        out.append(
            _kyc_public(
                name,
                is_admin=False,
                state="saved",
                label=f"{name} · บันทึกแล้ว · {bank} ••••{last4}{flag}",
                bank_code=None if bank is None else str(bank),
                account_last4=None if last4 is None else str(last4),
                holder_matches=matches,
                real_name_mask=None if item.get("real_name_mask") is None else str(item["real_name_mask"]),
                holder_name_mask=None
                if item.get("holder_name_mask") is None
                else str(item["holder_name_mask"]),
            )
        )
    return out


def _kyc_public(
    name: str,
    *,
    is_admin: bool,
    state: str,
    label: str,
    bank_code: str | None = None,
    account_last4: str | None = None,
    holder_matches: bool | None = None,
    real_name_mask: str | None = None,
    holder_name_mask: str | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "is_admin": is_admin,
        "state": state,
        "label": label,
        "bank_code": bank_code,
        "account_last4": account_last4,
        "holder_matches": holder_matches,
        "real_name_mask": real_name_mask,
        "holder_name_mask": holder_name_mask,
    }


def _owner_event_id(tran_id: str) -> str:
    return f"pe_owner_tran{tran_id}"


def _owner_buttons(token: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ ยืนยัน", "callback_data": f"pa:oy:{token}"},
                {"text": "❌ ยกเลิก", "callback_data": f"pa:on:{token}"},
            ]
        ]
    }


def _owner_note(tran_id: str) -> str:
    return f"owner tx via p owner; Binance TRANSFER tranId {tran_id}"


def _owner_already_recorded(conn: sqlite3.Connection, *, side: str, tran_id: str) -> bool:
    eid = _owner_event_id(tran_id)
    if (
        conn.execute(
            "SELECT 1 AS n FROM partner_event WHERE id = ? -- partner-event: all-history",
            (eid,),
        ).fetchone()
        is not None
    ):
        return True
    kind = "owner_deposit" if side == "dep" else "owner_redeem"
    rows = conn.execute(
        """
        SELECT note FROM partner_event -- partner-event: all-history
        WHERE kind = ? AND note IS NOT NULL
        """,
        (kind,),
    ).fetchall()
    return any(ps._note_has_exact_tran_id(str(row["note"]), tran_id) for row in rows)


def _owner_match_amount(wanted: Decimal, found: Decimal) -> bool:
    from jarvise_assist.partner_audit import EXACT_TOL, _near_tol

    diff = abs(Decimal(wanted) - Decimal(found))
    if diff <= EXACT_TOL:
        return True
    return diff <= _near_tol(Decimal(wanted))


def _owner_unrecorded_matches(
    findings: list[Any],
    *,
    side: str,
    amount: Decimal,
    tran_id: str | None,
) -> list[Any]:
    code = "transfer_in_unrecorded" if side == "dep" else "transfer_out_unrecorded"
    out: list[Any] = []
    for f in findings:
        if str(f.code) != code:
            continue
        fp = str(f.fingerprint or "")
        tid = fp.rsplit(":", 1)[-1] if fp else ""
        if tran_id is not None and tid != tran_id:
            continue
        if not _owner_match_amount(amount, Decimal(f.amount)):
            continue
        out.append(f)
    return out


def _owner_other_unrecorded(findings: list[Any], selected: Any) -> bool:
    """True when another in/out unrecorded finding exists besides the selected one."""
    sel_fp = str(getattr(selected, "fingerprint", "") or "")
    for f in findings:
        if str(f.code) not in ("transfer_in_unrecorded", "transfer_out_unrecorded"):
            continue
        if sel_fp and str(f.fingerprint or "") == sel_fp:
            continue
        return True
    return False


def _owner_safety_refuse(
    conn: sqlite3.Connection,
    client: Any,
    *,
    finding: Any,
    findings: list[Any],
    now_ms: int,
) -> str | None:
    """Return a Thai refuse message, or None when live booking is safe."""
    from jarvise_assist.real_trades import IncomeIncompleteError, fetch_all_income

    if _owner_other_unrecorded(findings, finding):
        return _OWNER_MULTI_MSG
    av = _read_v(client, now_ms=now_ms)
    if not isinstance(av, AccountValue):
        return _OWNER_V_FAIL_MSG
    if int(av.open_positions) > 0:
        return _OWNER_OPEN_POS_MSG
    t_ms = int(finding.time_ms)
    max_age_h = owner_tx_max_age_hours()
    if int(now_ms) - t_ms > max_age_h * HOUR_MS:
        return f"เงินโอนเก่าเกิน {max_age_h} ชม. — {_OWNER_HIST_HINT}"
    # Live check: default owner_events_after (created_at_ms), not the historical effective-time rule.
    late = ps.owner_events_after(conn, t_ms)
    if late == "events_after_effective":
        return f"มีรายการ partner หลังเงินโอนแล้ว — {_OWNER_HIST_HINT}"
    if late == "requests_after_effective":
        return f"มีคำขอที่ยืนยันหลังเงินโอนแล้ว — {_OWNER_HIST_HINT}"
    try:
        rows = fetch_all_income(client, start_ms=t_ms + 1, end_ms=int(now_ms))
    except IncomeIncompleteError:
        return f"อ่านรายได้หลังเงินโอนไม่ครบ — {_OWNER_HIST_HINT}"
    except Exception:  # noqa: BLE001
        return f"อ่านรายได้หลังเงินโอนไม่สำเร็จ — {_OWNER_HIST_HINT}"
    income_sum = Decimal("0")
    for row in rows:
        itype = str(row.get("incomeType") or "")
        if itype == "TRANSFER" or itype.endswith("TRANSFER"):
            continue
        try:
            income_sum += Decimal(str(row.get("income") or "0"))
        except (InvalidOperation, ValueError):
            return f"อ่านรายได้หลังเงินโอนไม่สำเร็จ — {_OWNER_HIST_HINT}"
    if abs(income_sum) > _OWNER_TX_MAX_INCOME:
        return f"มียอดเทรดหลังเงินโอนเกิน 1 USDT — {_OWNER_HIST_HINT}"
    return None


def _handle_owner_tx(
    conn: sqlite3.Connection,
    *,
    side: str,
    amount: Decimal,
    tran_id: str | None,
    send: Any,
    futures: Any,
    now_ms: int,
) -> dict[str, Any]:
    from jarvise_assist.partner_audit import guard_check
    from jarvise_assist.partner_ledger import plan_owner_deposit, plan_owner_redeem

    client = _resolve_client(futures)
    amount_micro = ps.usdt_to_micro(Decimal(amount))
    if amount_micro > _OWNER_MAX_MICRO:
        send(_OWNER_AMOUNT_MAX_MSG)
        return {"ok": False, "reason": "amount_too_large"}
    if tran_id and _owner_already_recorded(conn, side=side, tran_id=tran_id):
        send("บันทึก tranId นี้แล้ว")
        return {"ok": True, "cmd": "owner", "reason": "already_recorded"}
    try:
        guard = guard_check(conn, client, now_ms=int(now_ms))
    except Exception:
        _admin_guard_seen()
        raise
    _admin_guard_seen()
    if guard.status != "ok":
        send("อ่านรายการโอนไม่ได้ตอนนี้ — ลองใหม่")
        return {"ok": False, "reason": guard.status}
    matches = _owner_unrecorded_matches(guard.findings, side=side, amount=amount, tran_id=tran_id)
    if not matches:
        send("ไม่พบเงินโอนที่ยังไม่บันทึก")
        return {"ok": False, "reason": "no_match"}
    if len(matches) > 1:
        lines = ["พบหลายรายการ — ระบุ tranId:"]
        for f in matches[:8]:
            fp = str(f.fingerprint or "")
            tid = fp.rsplit(":", 1)[-1]
            lines.append(f"• {tid} · {_bangkok_stamp(int(f.time_ms))} · {fmt_usdt(Decimal(f.amount))}")
        lines.append(f"เช่น p owner {side} {fmt_usdt(amount).replace(',', '')} <tranId>")
        send("\n".join(lines))
        return {"ok": False, "reason": "ambiguous"}
    finding = matches[0]
    fp = str(finding.fingerprint or "")
    tid = fp.rsplit(":", 1)[-1]
    # Same normalize + check as confirm/booking so preview cannot pass what confirm refuses.
    amount_q = ps.normalize_owner_amount(Decimal(finding.amount))
    if ps.owner_amount_refusal(amount_q) is not None:
        send(thai_reason("bad_amount"))
        return {"ok": False, "reason": "bad_amount"}
    if ps.usdt_to_micro(amount_q) > _OWNER_MAX_MICRO:
        send(_OWNER_AMOUNT_MAX_MSG)
        return {"ok": False, "reason": "amount_too_large"}
    if _owner_already_recorded(conn, side=side, tran_id=tid):
        send("บันทึก tranId นี้แล้ว")
        return {"ok": True, "cmd": "owner", "reason": "already_recorded"}
    refuse = _owner_safety_refuse(conn, client, finding=finding, findings=list(guard.findings), now_ms=now_ms)
    if refuse is not None:
        send(refuse)
        return {"ok": False, "reason": "unsafe"}
    av = _read_v(client, now_ms=now_ms)
    if isinstance(av, AccountValueError):
        send(thai_reason(av.reason, detail=av.detail))
        return {"ok": False, "reason": av.reason}
    if int(av.open_positions) > 0:
        send(_OWNER_OPEN_POS_MSG)
        return {"ok": False, "reason": "unsafe"}
    if not ps.verify_ledger(conn)["ok"]:
        send(thai_reason("ledger_unverified"))
        return {"ok": False, "reason": "ledger_unverified"}
    if ps.payouts_due_total(conn) < 0:
        send(_FAIL_MSG)
        return {"ok": False, "reason": "bad_due"}
    # Preview uses live V (transfer already reflected).
    due = ps.payouts_due_total(conn)
    u_before = ps.total_units(conn)
    admin = ps.admin_partner(conn)
    if admin is None:
        send(thai_reason("no_admin"))
        return {"ok": False, "reason": "no_admin"}
    admin_units = ps.units_from_e8(int(admin["units_e8"]))
    admin_cost = ps.usdt_from_micro(int(admin["cost_micro"]))
    if side == "dep":
        nav_pre = pl.nav(av.value - amount_q - due, u_before)
        if isinstance(nav_pre, pl.Refusal):
            send(thai_reason(nav_pre.reason))
            return {"ok": False, "reason": nav_pre.reason}
        plan_d = plan_owner_deposit(amount_q, nav_pre, admin_units, admin_cost)
        if isinstance(plan_d, pl.Refusal):
            send(thai_reason(plan_d.reason))
            return {"ok": False, "reason": plan_d.reason}
        units_line = f"หน่วยเพิ่ม {fmt_units(plan_d.units_issued)}"
        cost_after = plan_d.cost_after
        kind_label = "เงินเข้าเจ้าของ"
    else:
        nav_pre = pl.nav(av.value + amount_q - due, u_before)
        if isinstance(nav_pre, pl.Refusal):
            send(thai_reason(nav_pre.reason))
            return {"ok": False, "reason": nav_pre.reason}
        plan_r = plan_owner_redeem(amount_q, nav_pre, admin_units, admin_cost)
        if isinstance(plan_r, pl.Refusal):
            send(thai_reason(plan_r.reason))
            return {"ok": False, "reason": plan_r.reason}
        units_line = f"หน่วยลด {fmt_units(plan_r.burned_units)}"
        cost_after = plan_r.cost_after
        kind_label = "เงินออกเจ้าของ"
    text = (
        f"{kind_label}\n"
        f"tranId {tid} · {_bangkok_stamp(int(finding.time_ms))}\n"
        f"จำนวน {fmt_usdt(amount_q)} USDT\n"
        f"V ตอนนี้ {fmt_usdt(av.value)} · NAV ก่อน {fmt_nav(nav_pre)}\n"
        f"{units_line} · ทุนหลัง {fmt_usdt(cost_after)}"
    )
    from jarvise_assist.partner_json_store import issue_owner_preview, owner_preview_path_for

    preview_path = owner_preview_path_for(conn)
    if preview_path is None:
        send(_FAIL_MSG)
        return {"ok": False, "reason": "no_db"}
    token = issue_owner_preview(
        preview_path,
        side=side,
        tran_id=tid,
        amount_micro=ps.usdt_to_micro(amount_q),
        issued_at_ms=int(now_ms),
    )
    send(text, reply_markup=_owner_buttons(token))
    return {"ok": True, "cmd": "owner", "tran_id": tid, "side": side, "token": token}


def _handle_overview(conn: sqlite3.Connection, *, send: Any, futures: Any, now_ms: int) -> dict[str, Any]:
    av = _read_v(futures, now_ms=now_ms)
    send(_overview_text(conn, av, now_ms=now_ms, futures=futures))
    return {"ok": True, "cmd": "overview"}


def _handle_help(*, send: Any) -> dict[str, Any]:
    send(HELP_TEXT)
    return {"ok": True, "cmd": "help"}


def _handle_init(conn: sqlite3.Connection, *, send: Any, futures: Any, now_ms: int) -> dict[str, Any]:
    if _has_events(conn):
        send("ตั้งต้นไปแล้ว")
        return {"ok": False, "reason": "already_init"}
    av = _read_v(futures, now_ms=now_ms)
    if isinstance(av, AccountValueError):
        send(thai_reason(av.reason, detail=av.detail))
        return {"ok": False, "reason": av.reason}
    text = (
        f"ตั้งต้นพอร์ตร่วม\n"
        f"V {fmt_usdt(av.value)} · wallet {fmt_usdt(av.wallet)} · "
        f"ยังไม่ปิด {fmt_signed_usdt(av.unrealized)}\n"
        f"แอดมินถือ 100% · NAV 1.000000\n"
        f"จากนี้ทุกการโอนเข้าหรือออกจาก futures wallet ต้องบันทึก"
    )
    send(text, reply_markup=_init_buttons())
    return {"ok": True, "cmd": "init", "preview": True}


def _handle_add(
    conn: sqlite3.Connection,
    name: str,
    *,
    send: Any,
    now_ms: int,
    command_id: int | None = None,
    command_created_ms: int | None = None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    if not _has_events(conn):
        send("ยังไม่ได้ตั้งต้น\nพิมพ์ p init")
        return {"ok": False, "reason": "not_init"}
    existing = _find_partner_by_name(conn, name)
    if existing is not None:
        send(_name_taken_text(str(existing["name"]), closed=str(existing["status"]) == "closed"))
        return {"ok": False, "reason": "duplicate_name"}
    # Local import: partner_username imports this module at load time.
    # Telegram-off is refused in the dispatcher before this function runs.
    from jarvise_assist.partner_username import name_is_held

    if name_is_held(conn, ps.name_key(name), int(now_ms)):
        send(_name_taken_text(name, closed=False))
        return {"ok": False, "reason": "duplicate_name"}
    try:
        created = ps.create_partner(
            conn,
            name=name,
            now_ms=now_ms,
            command_id=command_id,
            command_created_ms=command_created_ms,
            expected_epoch_id=expected_epoch_id,
        )
    except sqlite3.IntegrityError:
        again = _find_partner_by_name(conn, name)
        label = str(again["name"]) if again is not None else name
        closed = again is not None and str(again["status"]) == "closed"
        send(_name_taken_text(label, closed=closed))
        return {"ok": False, "reason": "duplicate_name"}
    if not created.get("ok"):
        again = _find_partner_by_name(conn, name)
        closed = again is not None and str(again["status"]) == "closed"
        reason = str(created.get("reason") or "duplicate_name")
        label = str(again["name"]) if again is not None else name
        send(_name_taken_text(label, closed=closed) if reason == "duplicate_name" else thai_reason(reason))
        return {"ok": False, "reason": reason}
    added = ps.get_partner(conn, str(created["partner_id"]))
    shown = ps.fee_default_bps(conn) if added is None else ps.effective_fee_bps(conn, added)
    send(f"เพิ่ม {name} แล้ว · ค่าธรรมเนียม {ps.bps_percent_text(shown)}% · ยังไม่มีเงิน")
    return {"ok": True, "cmd": "add", "name": name}


def _kyc_set_hint(name: str) -> str:
    return f"ให้พาร์ทเนอร์ส่งข้อมูลรับเงิน หรือ p kyc {name} set <เหตุผล>\nแล้วขึ้นบรรทัดใหม่ใส่ฟอร์ม"


def _handle_dep(
    conn: sqlite3.Connection,
    name: str,
    amount: Decimal,
    *,
    send: Any,
    futures: Any,
    now_ms: int,
) -> dict[str, Any]:
    if not _has_events(conn):
        send("ยังไม่ได้ตั้งต้น\nพิมพ์ p init")
        return {"ok": False, "reason": "not_init"}
    row = _find_partner_by_name(conn, name)
    if row is None:
        send(thai_reason("not_found"))
        return {"ok": False, "reason": "not_found"}
    if str(row["status"]) != "active":
        send(thai_reason("closed"))
        return {"ok": False, "reason": "closed"}
    partner_id = str(row["id"])
    if ps.deposit_kyc_required(conn, row):
        stored = str(row["name"])
        send("ยังไม่มีข้อมูลรับเงิน\n" + _kyc_set_hint(stored))
        return {"ok": False, "reason": "kyc_required"}
    pending = _pending_request(conn, partner_id, now_ms=now_ms)
    if pending is not None:
        pend_kind = str(pending["kind"])
        if pend_kind != "deposit":
            send(
                f"{name} มีคำขอ{kind_th(pend_kind)}ค้างอยู่ — ตัดสินอันนั้นก่อน",
                reply_markup=_request_buttons(str(pending["id"])),
            )
            return {"ok": False, "reason": "request_pending"}
        amt = ps.usdt_from_micro(int(pending["quote_gross_micro"] or 0))
        send(
            f"มีรายการฝากค้างอยู่ {fmt_usdt(amt)} — ยืนยันหรือยกเลิกอันเดิมก่อน",
            reply_markup=_deposit_buttons(str(pending["id"])),
        )
        return {"ok": False, "reason": "request_pending"}

    av = _read_v(futures, now_ms=now_ms)
    if isinstance(av, AccountValueError):
        send(thai_reason(av.reason, detail=av.detail))
        return {"ok": False, "reason": av.reason}

    due = ps.payouts_due_total(conn)
    u_total = ps.total_units(conn)
    cost = ps.usdt_from_micro(int(row["cost_micro"]))
    units = ps.units_from_e8(int(row["units_e8"]))
    plan = pl.plan_deposit(
        amount=amount,
        account_value_incl=av.value - due,
        total_units=u_total,
        cost=cost,
        units=units,
    )
    if isinstance(plan, pl.Refusal):
        send(thai_reason(plan.reason))
        return {"ok": False, "reason": plan.reason}

    created = ps.create_request(conn, partner_id, "deposit", now_ms, amount=amount, source="admin")
    if not created.get("ok"):
        reason = str(created.get("reason") or "")
        if reason == "request_pending":
            pending2 = _pending_request(conn, partner_id, now_ms=now_ms)
            if pending2 is not None:
                amt = ps.usdt_from_micro(int(pending2["quote_gross_micro"] or 0))
                send(
                    f"มีรายการฝากค้างอยู่ {fmt_usdt(amt)} — ยืนยันหรือยกเลิกอันเดิมก่อน",
                    reply_markup=_deposit_buttons(str(pending2["id"])),
                )
                return {"ok": False, "reason": "request_pending"}
        if reason == "below_min_deposit":
            send(f"ฝากขั้นต่ำ {ps.min_deposit_usdt(conn)} USDT")
        else:
            send(thai_reason(reason))
        return {"ok": False, "reason": reason}

    rid = str(created["request_id"])
    lines = [
        f"ฝาก {fmt_usdt(amount)} · ต้องเข้า futures wallet แล้ว",
        f"V {fmt_usdt(av.value)} · NAV ก่อนฝาก {fmt_nav(plan.nav_pre)}",
        f"หน่วยโดยประมาณ {fmt_units(plan.units_issued)} · ทุนหลัง {fmt_usdt(plan.cost_after)}",
        pk.deposit_kyc_line(conn, partner_id),
        f"ตัวเลขจริงคิดใหม่ตอนกดยืนยัน · หมดอายุใน {ps.request_ttl_hours(conn)} ชม.",
    ]
    last = _latest_nav(conn)
    if last is not None and plan.nav_pre > 0 and last[0] > 0:
        ratio = abs(plan.nav_pre / last[0] - _ONE)
        if ratio > _NAV_WARN:
            lines.append(f"⚠️ NAV ก่อนฝากห่างจากครั้งล่าสุด {fmt_nav(last[0])} ({_bangkok_stamp(last[1])})")
    send("\n".join(lines), reply_markup=_deposit_buttons(rid))
    return {"ok": True, "cmd": "dep", "request_id": rid}


def _handle_cost(
    conn: sqlite3.Connection,
    name: str,
    new_cost: Decimal,
    reason: str,
    *,
    send: Any,
    futures: Any,
    now_ms: int,
    command_id: int | None = None,
    command_created_ms: int | None = None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    if not _has_events(conn):
        send("ยังไม่ได้ตั้งต้น\nพิมพ์ p init")
        return {"ok": False, "reason": "not_init"}
    if len(reason.strip()) < 10:
        send(thai_reason("reason_short"))
        return {"ok": False, "reason": "reason_short"}
    row = _find_partner_by_name(conn, name)
    if row is None:
        send(thai_reason("not_found"))
        return {"ok": False, "reason": "not_found"}
    if str(row["status"]) != "active":
        send(thai_reason("closed"))
        return {"ok": False, "reason": "closed"}
    old_cost = ps.usdt_from_micro(int(row["cost_micro"]))
    if old_cost == new_cost:
        send("ทุนเท่าเดิม ไม่บันทึก")
        return {"ok": False, "reason": "unchanged"}

    av = _read_v(futures, now_ms=now_ms)
    if isinstance(av, AccountValueError):
        send(thai_reason(av.reason, detail=av.detail))
        return {"ok": False, "reason": av.reason}

    fee_before = _fee_if_closed(ps.view_partner(conn, str(row["id"]), av.value))
    result = ps.apply_adjust_cost(
        conn,
        str(row["id"]),
        new_cost,
        reason.strip(),
        av.value,
        now_ms,
        command_id=command_id,
        command_created_ms=command_created_ms,
        expected_epoch_id=expected_epoch_id,
    )
    if not result.get("ok"):
        send(thai_reason(str(result.get("reason") or "")))
        return {"ok": False, "reason": result.get("reason")}
    view_after = ps.view_partner(conn, str(row["id"]), av.value)
    fee_after = _fee_if_closed(view_after)
    new_c = Decimal(result["cost_after"])
    send(
        f"ปรับทุน {name}\n"
        f"ทุน {fmt_usdt(old_cost)} → {fmt_usdt(new_c)}\n"
        f"ค่าธรรมเนียมถ้าปิดตอนนี้ {fmt_usdt(fee_before)} → {fmt_usdt(fee_after)}"
    )
    refreshed = ps.get_partner(conn, str(row["id"]))
    if refreshed is not None and refreshed["telegram_user_id"] is not None:
        send_to_partner(
            send,
            refreshed,
            f"แอดมินปรับทุนของคุณ {fmt_usdt(old_cost)} → {fmt_usdt(new_c)} USDT\nเหตุผล: {reason.strip()}",
        )
    return {"ok": True, "cmd": "cost"}


def _handle_invite(
    conn: sqlite3.Connection,
    name: str,
    *,
    send: Any,
    now_ms: int,
    command_id: int | None = None,
    command_created_ms: int | None = None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    if not _has_events(conn):
        send("ยังไม่ได้ตั้งต้น\nพิมพ์ p init")
        return {"ok": False, "reason": "not_init"}
    row = _find_partner_by_name(conn, name)
    if row is None:
        send(thai_reason("not_found"))
        return {"ok": False, "reason": "not_found"}
    if str(row["status"]) == "closed":
        # Never reopen. A new account is p add with a new name; a due payout stays due.
        stored = str(row["name"])
        open_rows = _due_for(conn, str(row["id"]))
        if open_rows:
            if any(item.get("stage") == "due" for item in open_rows):
                send(
                    f"{stored} ปิดแล้วและยังรอโอน — ออกลิงก์ให้บัญชีเดิมไม่ได้\n"
                    f"โอนให้ครบก่อน แล้วเปิดบัญชีใหม่ด้วยชื่อใหม่ (p add <ชื่อใหม่>)"
                )
            else:
                send(
                    f"{stored} ปิดแล้วและยังรอบันทึกเงินบาท — ออกลิงก์ให้บัญชีเดิมไม่ได้\n"
                    f"บันทึกให้ครบก่อน แล้วเปิดบัญชีใหม่ด้วยชื่อใหม่ (p add <ชื่อใหม่>)"
                )
            return {"ok": False, "reason": "payout_due"}
        send(f"{stored} ปิดแล้ว — ออกลิงก์ให้บัญชีเดิมไม่ได้\nเปิดบัญชีใหม่ด้วยชื่อใหม่ (p add <ชื่อใหม่>)")
        return {"ok": False, "reason": "closed"}
    if int(row["is_admin"]) == 1:
        send("แอดมินไม่ใช้ลิงก์เชิญ")
        return {"ok": False, "reason": "admin_no_invite"}
    if row["telegram_user_id"] is not None:
        send(f"{name} ผูกอยู่แล้ว — พิมพ์ p unbind {name} ก่อน")
        return {"ok": False, "reason": "already_bound"}
    out = ps.create_invite(
        conn,
        str(row["id"]),
        now_ms=now_ms,
        command_id=command_id,
        command_created_ms=command_created_ms,
        expected_epoch_id=expected_epoch_id,
    )
    if not out.get("ok"):
        send(thai_reason(str(out.get("reason") or "")))
        return {"ok": False, "reason": out.get("reason")}
    expires_stamp = _bangkok_stamp(int(out["expires_at_ms"]))
    send(
        f"เชิญ {name}\n"
        f"ให้ {name} เปิดแชทส่วนตัวกับบอทนี้ แล้วพิมพ์\n"
        f"/start {out['code']}\n"
        f"ใช้ได้ครั้งเดียว · หมดอายุ {expires_stamp}\n"
        f"อย่าส่งต่อให้คนอื่น"
    )
    return {"ok": True, "cmd": "invite"}


def _due_for(conn: sqlite3.Connection, partner_id: str) -> list[dict[str, Any]]:
    """Due USDT, awaiting THB, and leftover carry. Read-only."""
    return fx.open_settlements(conn, str(partner_id))


def _warn_send_fail(name: str) -> str:
    return f"⚠️ แจ้งพาร์ทเนอร์ไม่สำเร็จ — ยังไม่ตัดการผูก (p unbind {name})"


def _warn_send_fail_due() -> str:
    return "⚠️ แจ้งพาร์ทเนอร์ไม่สำเร็จ — ยังไม่ตัดการผูก"


def _warn_still_due() -> str:
    return "⚠️ ยังมียอดค้างจ่าย — ยังไม่ตัดการผูก (โอนให้ครบก่อน)"


def _close_fact_lines(conn: sqlite3.Connection, partner_id: str) -> list[str]:
    """Join date, close date, and close amount. Empty when the partner is missing."""
    summary = ps.close_summary(conn, partner_id)
    if not summary.get("ok"):
        return []
    joined = summary.get("joined_at_ms")
    closed = summary.get("closed_at_ms")
    cash = summary.get("close_cash")
    if not isinstance(cash, Decimal):
        cash = _ZERO
    return [
        "เข้าร่วม " + (partner_rules.fmt_date(int(joined)) if joined is not None else "—"),
        "ปิดเมื่อ " + (partner_rules.fmt_date(int(closed)) if closed is not None else "—"),
        f"ยอดปิด {fmt_usdt(cash)} USDT",
    ]


def _closing_note(conn: sqlite3.Connection, partner_id: str, *, cash: Decimal, fee: Decimal) -> str:
    """Partner-facing close summary. Does not read the futures wallet."""
    lines = ["✅ แอดมินยืนยันปิดพอร์ต", *_close_fact_lines(conn, partner_id)]
    if fee > 0:
        lines.append(f"ค่าธรรมเนียม {fmt_usdt(fee)} USDT")
    if cash <= 0:
        lines.append("ไม่มีเงินออก")
    summary = ps.close_summary(conn, partner_id)
    if summary.get("ok"):
        for due in summary.get("dues") or []:
            lines.append(f"รอโอน {fmt_usdt(Decimal(due['cash']))} USDT")
    snap = conn.execute(
        """
        SELECT payout_kyc_id FROM partner_request
        WHERE partner_id = ? AND kind = 'close' AND status = 'confirmed'
        ORDER BY decided_at_ms DESC, id DESC
        LIMIT 1
        """,
        (partner_id,),
    ).fetchone()
    kyc_id = None if snap is None else snap["payout_kyc_id"]
    account = pk.partner_payout_line(conn, payout_kyc_id=kyc_id, cash=cash)
    if account:
        lines.append(account)
    return "\n".join(lines)


def _release_closed_binding(
    conn: sqlite3.Connection,
    partner: sqlite3.Row,
    *,
    send: Any,
    note: str,
    now_ms: int,
) -> list[str]:
    """Send ``note`` first. Unbind only when that send returned True and nothing is due.

    A partner with no Telegram id, and the admin row, are left as they are: no send
    and no warning. Active partners are notified and left bound.
    """
    tg = partner["telegram_user_id"]
    if tg is None or int(partner["is_admin"] or 0) == 1:
        return []
    sent = send_to_partner(send, partner, note, conn=conn)
    if str(partner["status"]) != "closed":
        return []
    name = str(partner["name"])
    dues = _due_for(conn, str(partner["id"]))
    # A skipped send is not delivery, so the bind stays. It is also not a failure.
    if partner_send_ok(sent) and not dues:
        ps.unbind_partner(conn, str(partner["id"]), now_ms=now_ms)
        return []
    warnings: list[str] = []
    if partner_send_failed(sent):
        warnings.append(_warn_send_fail_due() if dues else _warn_send_fail(name))
    if dues:
        warnings.append(_warn_still_due())
    return warnings


def _append_warnings(body: str, warnings: list[str]) -> str:
    if not warnings:
        return body
    return body + "\n" + "\n".join(warnings)


def _handle_unbind(
    conn: sqlite3.Connection,
    name: str,
    *,
    send: Any,
    now_ms: int,
    command_id: int | None = None,
    command_created_ms: int | None = None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    row = _find_partner_by_name(conn, name)
    if row is None:
        send(thai_reason("not_found"))
        return {"ok": False, "reason": "not_found"}
    if str(row["status"]) == "closed":
        open_rows = fx.open_settlements(conn, str(row["id"]))
        if any(item.get("stage") == "due" for item in open_rows):
            send(f"{name} ปิดแล้วและยังมียอดรอโอน — ยกเลิกการผูกไม่ได้")
            return {"ok": False, "reason": "payout_due"}
        if any(item.get("stage") == "awaiting_thb" for item in open_rows):
            send(f"{name} ปิดแล้วและยังรอบันทึกเงินบาท — ยกเลิกการผูกไม่ได้")
            return {"ok": False, "reason": "payout_due"}
        if any(item.get("stage") == "carry_closed" for item in open_rows):
            send(f"{name} ปิดแล้วและยังมีเศษค้าง — ใช้ p carry ก่อน")
            return {"ok": False, "reason": "payout_due"}
    unbound = ps.unbind_partner(
        conn,
        str(row["id"]),
        now_ms=now_ms,
        command_id=command_id,
        command_created_ms=command_created_ms,
        expected_epoch_id=expected_epoch_id,
    )
    if not unbound.get("ok"):
        reason = str(unbound.get("reason") or "")
        send(thai_reason(reason))
        return {"ok": False, "reason": reason}
    send(f"ยกเลิกการผูก {name} แล้ว")
    return {"ok": True, "cmd": "unbind"}


def _admin_request_message(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    kind: str,
    *,
    send: Any,
    futures: Any,
    now_ms: int,
) -> dict[str, Any]:
    av = _read_v(futures, now_ms=now_ms)
    if isinstance(av, AccountValueError):
        send(thai_reason(av.reason, detail=av.detail))
        return {"ok": False, "reason": av.reason}
    created = ps.create_request(conn, str(row["id"]), kind, now_ms, source="admin")
    if not created.get("ok"):
        reason = str(created.get("reason") or "")
        if reason == "below_min_deposit":
            send(f"ฝากขั้นต่ำ {ps.min_deposit_usdt(conn)} USDT")
        else:
            send(thai_reason(reason))
        return {"ok": False, "reason": created.get("reason")}
    rid = str(created["request_id"])
    due = ps.payouts_due_total(conn)
    u_total = ps.total_units(conn)
    n = pl.nav(av.value - due, u_total)
    cash = _ZERO
    fee = _ZERO
    if not isinstance(n, pl.Refusal):
        units = ps.units_from_e8(int(row["units_e8"]))
        cost = ps.usdt_from_micro(int(row["cost_micro"]))
        fee_rate = ps.fee_rate_from_bps(ps.effective_fee_bps(conn, row))
        if kind == "convert":
            cv = pl.plan_convert(units=units, cost=cost, fee_rate=fee_rate, nav=n)
            if not isinstance(cv, pl.Refusal):
                fee = cv.fee
        elif kind == "withdraw_profit":
            wd = pl.plan_withdraw_profit(units=units, cost=cost, fee_rate=fee_rate, nav=n)
            if not isinstance(wd, pl.Refusal):
                cash, fee = wd.cash, wd.fee
        elif kind == "close":
            cl = pl.plan_close(units=units, cost=cost, fee_rate=fee_rate, nav=n)
            if not isinstance(cl, pl.Refusal):
                cash, fee = cl.cash, cl.fee
    notice = (
        f"📥 คำขอจาก {row['name']}: {kind_th(kind)}\n"
        f"ประมาณการตอนนี้: เงินออก {fmt_usdt(cash)} · ค่าธรรมเนียม {fmt_usdt(fee)}"
    )
    if kind in ("withdraw_profit", "close"):
        current = pk.current_kyc(conn, str(row["id"]))
        notice += "\n" + pk.payout_account_line(
            conn,
            partner_id=str(row["id"]),
            payout_kyc_id=None if current is None else str(current["id"]),
            partner_name=str(row["name"]),
        )
    notice += (
        f"\nกดยืนยัน = ล็อกตัวเลขตามยอดพอร์ตตอนกด และตั้งเป็นยอดค้างจ่าย\nหมดอายุใน {ps.request_ttl_hours(conn)} ชม."
    )
    send(notice, reply_markup=_request_buttons(rid))
    return {"ok": True, "cmd": kind, "request_id": rid}


def _handle_cv_wd_close(
    conn: sqlite3.Connection,
    name: str,
    kind: str,
    *,
    send: Any,
    futures: Any,
    now_ms: int,
) -> dict[str, Any]:
    if not _has_events(conn):
        send("ยังไม่ได้ตั้งต้น\nพิมพ์ p init")
        return {"ok": False, "reason": "not_init"}
    row = _find_partner_by_name(conn, name)
    if row is None:
        send(thai_reason("not_found"))
        return {"ok": False, "reason": "not_found"}
    if str(row["status"]) != "active":
        send(thai_reason("closed"))
        return {"ok": False, "reason": "closed"}
    if kind == "close" and int(row["is_admin"]) == 1:
        other = conn.execute(
            """
            SELECT 1 FROM partner
            WHERE id != ? AND status = 'active' AND units_e8 > 0
            LIMIT 1
            """,
            (str(row["id"]),),
        ).fetchone()
        if other is not None:
            send("ปิดแอดมินไม่ได้ ขณะที่ยังมีพาร์ทเนอร์ถือหน่วย")
            return {"ok": False, "reason": "admin_has_partners"}
    return _admin_request_message(conn, row, kind, send=send, futures=futures, now_ms=now_ms)


def _handle_due(conn: sqlite3.Connection, *, send: Any, now_ms: int) -> dict[str, Any]:
    msgs = 0
    remaining = 0
    settlements = fx.open_settlements(conn)
    due_rows = [row for row in settlements if row.get("stage") == "due"]
    awaiting = [row for row in settlements if row.get("stage") == "awaiting_thb"]
    closed_carry = [row for row in settlements if row.get("stage") == "carry_closed"]
    pending_rows = ps.list_pending_requests(conn, now_ms=now_ms)
    units: list[tuple[str, Any]] = [("due", row) for row in due_rows]
    if awaiting:
        units.append(("awaiting", awaiting))
    if closed_carry:
        units.append(("carry", closed_carry))
    units.extend(("pending", row) for row in pending_rows)
    if not units:
        send("ไม่มีรายการค้าง")
        return {"ok": True, "cmd": "due", "n": 0}
    shown = units[:10]
    remaining = len(units) - len(shown)
    for kind, item in shown:
        if kind == "due":
            send(thb.due_line(conn, item, now_ms), reply_markup=_paid_button(str(item["id"])))
        elif kind == "awaiting":
            send(_awaiting_due_text(conn, item, now_ms))
        elif kind == "carry":
            lines = [
                f"เศษค้าง (ปิดแล้ว): {row['partner_name']} {fmt_usdt(ps.usdt_from_micro(int(row['carry_micro'])))} USDT"
                for row in item
            ]
            send("\n".join(lines))
        else:
            _send_pending(conn, item, send=send)
        msgs += 1
    if remaining > 0:
        send(f"อีก {remaining} รายการ")
    return {"ok": True, "cmd": "due", "n": msgs}


def _awaiting_due_text(conn: sqlite3.Connection, rows: list[dict[str, Any]], now_ms: int) -> str:
    header = f"รอบันทึกเงินบาท ({len(rows)})"
    footer = "บันทึก: p paid #รหัส sold= rate= trade= net="
    bits: list[str] = []
    seen: set[str] = set()
    for row in rows:
        bit = (
            f"· #{thb.short_id(str(row['id']))} · {row.get('partner_name') or '?'} · "
            f"{kind_th(str(row['kind']))} {fmt_usdt(ps.usdt_from_micro(int(row['payout_micro'])))} USDT · "
            f"USDT ออก {_bangkok_stamp(int(row.get('paid_at_ms') or now_ms))}"
        )
        pid = str(row["partner_id"])
        if pid not in seen:
            carry = fx.carry_balance(conn, pid)
            if carry > 0:
                bit += f" · เศษยกมา {fmt_usdt(ps.usdt_from_micro(carry))}"
            seen.add(pid)
        bits.append(bit)

    def pack(shown: list[str], omitted: int) -> str:
        lines = [header, *shown]
        if omitted:
            lines.append(f"… อีก {omitted} รายการ")
        lines.append(footer)
        return "\n".join(lines)

    if len(pack(bits, 0)) <= 3500:
        return pack(bits, 0)
    shown: list[str] = []
    for index, bit in enumerate(bits):
        trial = pack(shown + [bit], len(bits) - index - 1)
        if len(trial) > 3500:
            break
        shown.append(bit)
    return pack(shown, len(bits) - len(shown))


def fx_note_th(record: dict[str, Any]) -> str:
    """Thai FX line for a deposit: final rate, source, spread and warnings."""
    rate = str(record.get("rate") or "?")
    source = str(record.get("source") or "?")
    note = f"เรท {rate} บาท/USDT · แหล่ง {source}"
    try:
        bps = int(record.get("spread_bps") or 0)
    except (TypeError, ValueError):
        bps = 0
    if bps > 0:
        note += f" (ตลาด {record.get('base_rate') or '?'} + สเปรด {bps} bps)"
    if source == "env":
        note += "\n⚠️ ใช้เรทจาก .env (ตลาดไม่พร้อม)"
    if int(record.get("requoted") or 0):
        note += "\n⚠️ quote หมดอายุ/ไม่ตรง/ใช้แล้ว — ใช้เรทปัจจุบัน"
    return note


def _stored_fx_record(req: sqlite3.Row | dict[str, Any]) -> dict[str, Any] | None:
    """FX fields stored on the request (migration 44), or None for older rows."""
    try:
        rate = req["deposit_fx_rate"]
    except (KeyError, IndexError):
        return None
    if rate is None:
        return None
    return {
        "rate": rate,
        "base_rate": req["deposit_fx_base_rate"],
        "source": req["deposit_fx_source"],
        "spread_bps": req["deposit_fx_spread_bps"],
        "requoted": req["deposit_fx_requoted"],
    }


def _send_pending(conn: sqlite3.Connection, req: sqlite3.Row, *, send: Any) -> None:
    partner = ps.get_partner(conn, str(req["partner_id"]))
    pname = str(partner["name"]) if partner is not None else "?"
    kind = str(req["kind"])
    if kind == "deposit":
        amt = ps.usdt_from_micro(int(req["quote_gross_micro"] or 0))
        thb_part = ""
        try:
            satang = req["deposit_thb_satang"]
        except (KeyError, IndexError):
            satang = None
        if satang is not None:
            thb = (Decimal(int(satang)) / Decimal(100)).quantize(Decimal("0.01"))
            thb_part = f" · {format(thb, 'f')} บาท"
            record = _stored_fx_record(req)
            if record is not None:
                thb_part += f" · {fx_note_th(record)}"
            elif amt > 0:
                eff = (thb / amt).quantize(Decimal("0.0001"))
                thb_part += f" · เรท {format(eff, 'f')} บาท/USDT"
        send(
            f"{pname} · ฝาก · {fmt_usdt(amt)} USDT{thb_part} · ค้างยืนยัน",
            reply_markup=_deposit_buttons(str(req["id"])),
        )
        return
    send(
        f"{pname} · {kind_th(kind)} · ค้างยืนยัน",
        reply_markup=_request_buttons(str(req["id"])),
    )


def _closed_sort_key(summary: dict[str, Any]) -> tuple[int, str]:
    raw = summary.get("closed_at_ms")
    stamp = int(raw) if raw is not None else -1
    return (-stamp, str(summary.get("name") or ""))


def _fmt_bkk_date(ms: Any) -> str:
    if ms is None:
        return "—"
    return partner_rules.fmt_date(int(ms))


_CLOSED_TEXT_MAX = 4096


def _closed_status(summary: dict[str, Any]) -> str:
    """Label for the close payout only. A paid profit withdrawal does not count."""
    state = summary.get("close_payout_state")
    cash = summary.get("close_cash")
    if not isinstance(cash, Decimal):
        cash = _ZERO
    if state == "paid":
        if summary.get("close_awaiting_thb"):
            return "USDT ออกแล้ว · รอบันทึกเงินบาท"
        return "โอนแล้ว"
    if state == "due":
        return f"รอโอน {fmt_usdt(cash)} USDT"
    return "ไม่มีเงินออก"


def _closed_partner_line(summary: dict[str, Any]) -> str:
    name = str(summary.get("name") or "")
    cash = summary.get("close_cash")
    if not isinstance(cash, Decimal):
        cash = _ZERO
    closed = _fmt_bkk_date(summary.get("closed_at_ms"))
    return f"· {name} · ปิด {closed} · {fmt_usdt(cash)} USDT · {_closed_status(summary)}"


def _render_closed(summaries: list[dict[str, Any]]) -> tuple[str, int]:
    """Newest first, at most 40 rows, and never longer than a Telegram message."""
    total = len(summaries)
    header = f"พาร์ทเนอร์ที่ปิดแล้ว ({total})"
    lines = [_closed_partner_line(summary) for summary in summaries]
    shown = min(_MAX_PARTNERS_SHOWN, len(lines))
    while True:
        extra = total - shown
        parts = [header, *lines[:shown]]
        if extra > 0:
            parts.append(f"อีก {extra} คน")
        text = "\n".join(parts)
        if len(text) <= _CLOSED_TEXT_MAX or shown == 0:
            return text, shown
        shown -= 1


def _closed_summaries(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for row in ps.list_partners(conn):
        if str(row["status"]) != "closed":
            continue
        summary = ps.close_summary(conn, str(row["id"]))
        if summary.get("ok"):
            summary["close_awaiting_thb"] = _close_awaiting_thb(conn, str(row["id"]))
            summaries.append(summary)
    summaries.sort(key=_closed_sort_key)
    return summaries


def closed_snapshot(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Newest first. Same fields as the Telegram closed line, for every partner."""
    out: list[dict[str, Any]] = []
    for summary in _closed_summaries(conn):
        cash = summary.get("close_cash")
        if not isinstance(cash, Decimal):
            cash = _ZERO
        closed_at = summary.get("closed_at_ms")
        out.append(
            {
                "id": str(summary.get("partner_id") or ""),
                "name": str(summary.get("name") or ""),
                "closed_at_ms": None if closed_at is None else int(closed_at),
                "cash": cash,
                "status": _closed_status(summary),
            }
        )
    return out


def _handle_closed(conn: sqlite3.Connection, *, send: Any) -> dict[str, Any]:
    summaries = _closed_summaries(conn)
    if not summaries:
        send("ยังไม่มีพาร์ทเนอร์ที่ปิด")
        return {"ok": True, "cmd": "closed", "n": 0}
    text, shown = _render_closed(summaries)
    send(text)
    return {"ok": True, "cmd": "closed", "n": shown}


def _close_awaiting_thb(conn: sqlite3.Connection, partner_id: str) -> bool:
    row = conn.execute(
        """
        SELECT id, paid_at_ms, payout_micro FROM partner_request
        WHERE partner_id = ? AND kind = 'close' AND status = 'confirmed'
        ORDER BY decided_at_ms DESC, id DESC
        LIMIT 1
        """,
        (str(partner_id),),
    ).fetchone()
    if row is None or int(row["payout_micro"] or 0) <= 0:
        return False
    paid_at = row["paid_at_ms"]
    if paid_at is None or int(paid_at) < int(fx.THB_FLOW_SINCE_MS):
        return False
    return fx.current_fx(conn, str(row["id"])) is None


def _show_admin(
    body: str,
    warnings: list[str],
    *,
    mid: Any,
    edit: Any,
    send: Any,
) -> None:
    """Edit the admin card. If that fails and there are warnings, send them as a new message."""
    edited = False
    if mid is not None:
        edited = bool(edit(int(mid), body, reply_markup={"inline_keyboard": []}))
    if warnings and not edited:
        send(body)


def _masked_kyc_bits(result: dict[str, Any]) -> str:
    account = pk.mask_account(str(result["bank_code"]), str(result["account_last4"]))
    return f"{result['real_name_mask']} · {account} ({result['holder_name_mask']})"


def _handle_kyc_list(conn: sqlite3.Connection, *, send: Any, now_ms: int) -> dict[str, Any]:
    pk.purge_expired_drafts(conn, now_ms)
    rows = kyc_list_snapshot(conn)
    if not rows:
        send("ยังไม่มีพาร์ทเนอร์")
        return {"ok": True, "cmd": "kyc_list", "n": 0}
    lines = ["ข้อมูลรับเงิน", *[str(row["label"]) for row in rows]]
    send("\n".join(lines))
    return {"ok": True, "cmd": "kyc_list", "n": len(rows)}


def _handle_kyc_show(conn: sqlite3.Connection, name: str, *, send: Any) -> dict[str, Any]:
    row = _find_partner_by_name(conn, name)
    if row is None:
        send(thai_reason("not_found"))
        return {"ok": False, "reason": "not_found"}
    if int(row["is_admin"] or 0) == 1:
        send("แอดมินไม่ต้องกรอก")
        return {"ok": False, "reason": "admin_exempt"}
    try:
        revealed = pk.reveal_current(conn, str(row["id"]))
    except pk.KycKeyError:
        logger.warning("partner kyc key unavailable partner_id=%s", row["id"])
        send(thai_reason("kyc_key"))
        return {"ok": False, "reason": "kyc_key"}
    except pk.KycCryptoError:
        logger.warning("partner kyc decrypt failed partner_id=%s", row["id"])
        send("อ่านข้อมูลรับเงินไม่ได้ตอนนี้")
        return {"ok": False, "reason": "kyc_crypto"}
    if not revealed.get("ok"):
        send(f"{row['name']} · ยังไม่กรอก")
        return {"ok": True, "cmd": "kyc_show", "state": "none"}
    lines = [f"ข้อมูลรับเงินของ {row['name']}"]
    for ver in revealed["versions"]:
        lines.append(
            f"v{ver['version']} · {ver['source']} · {partner_rules.fmt_date(int(ver['created_at_ms']))}"
        )
        lines.append(f"ชื่อจริง: {ver['real_name']}")
        lines.append(f"เบอร์: {ver['phone']}")
        lines.append(f"ธนาคาร: {ver['bank_code']}")
        lines.append(f"เลขบัญชี: {ver['account_no']}")
        lines.append(f"ชื่อบัญชี: {ver['holder_name']}")
        if not ver["holder_matches"]:
            lines.append("⚠️ ชื่อบัญชีไม่ตรงกับชื่อจริง")
        if ver["account_length_warn"]:
            lines.append("⚠️ จำนวนหลักบัญชีไม่ตรงกับธนาคารนี้")
        if ver["change_reason"]:
            lines.append(f"เหตุผล: {ver['change_reason']}")
    send("\n".join(lines))
    return {"ok": True, "cmd": "kyc_show", "state": "saved"}


def _handle_kyc_set(
    conn: sqlite3.Connection,
    name: str,
    reason: str,
    form: str,
    *,
    send: Any,
    now_ms: int,
) -> dict[str, Any]:
    row = _find_partner_by_name(conn, name)
    if row is None:
        send(thai_reason("not_found"))
        return {"ok": False, "reason": "not_found"}
    if int(row["is_admin"] or 0) == 1:
        send("แอดมินไม่ต้องกรอก")
        return {"ok": False, "reason": "admin_exempt"}
    try:
        result = pk.admin_set_kyc(conn, str(row["id"]), form, reason, now_ms)
    except pk.KycKeyError:
        logger.warning("partner kyc key unavailable partner_id=%s", row["id"])
        send(thai_reason("kyc_key"))
        return {"ok": False, "reason": "kyc_key"}
    if not result.get("ok"):
        code = str(result.get("reason") or "")
        if code == "kyc_invalid":
            send("\n".join(str(err) for err in (result.get("errors") or [])))
        else:
            send(thai_reason(code))
        return {"ok": False, "reason": code}
    bits = _masked_kyc_bits(result)
    lines = [f"บันทึกข้อมูลรับเงิน {row['name']} เวอร์ชัน {result['version']} แล้ว", bits]
    if not result.get("holder_matches"):
        lines.append("⚠️ ชื่อบัญชีไม่ตรงกับชื่อจริง")
    if result.get("account_length_warn"):
        lines.append("⚠️ จำนวนหลักบัญชีไม่ตรงกับธนาคารนี้")
    send("\n".join(lines))
    send_to_partner(
        send,
        row,
        f"แอดมินแก้ไขข้อมูลรับเงินของคุณแล้ว: {bits} — ถ้าไม่ได้ขอ ติดต่อแอดมินทันที",
    )
    return {"ok": True, "cmd": "kyc_set", "kyc_id": result.get("kyc_id"), "version": result.get("version")}


def _sha256_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_web_token() -> str:
    """32 hex chars. The plain value is only for the Telegram button."""
    return secrets.token_hex(16)


def web_gate_text(cmd_text: str) -> str:
    return f"🖥 คำสั่งจากเว็บ: {cmd_text}"


def web_gate_markup(row_id: int, token: str) -> dict[str, Any]:
    yes = f"pa:wy:{int(row_id)}:{token}"
    no = f"pa:wn:{int(row_id)}:{token}"
    if len(yes.encode("utf-8")) > 64 or len(no.encode("utf-8")) > 64:
        raise ValueError("callback_too_long")
    return {
        "inline_keyboard": [
            [
                {"text": "✅ ทำต่อ", "callback_data": yes},
                {"text": "✖️ ยกเลิก", "callback_data": no},
            ]
        ]
    }


def _amount_canonical(raw: Any, *, allow_zero: bool) -> str | None:
    if not isinstance(raw, str):
        return None
    value = parse_amount(raw.strip(), allow_zero=allow_zero)
    if value is None:
        return None
    canonical = format(value, "f")
    if parse_amount(canonical, allow_zero=allow_zero) != value:
        return None
    return canonical


def _web_name(raw: Any) -> str | None:
    if not isinstance(raw, str) or not _NAME_RE.fullmatch(raw):
        return None
    return raw


def _one_line(raw: Any) -> str | None:
    if not isinstance(raw, str) or "\n" in raw or "\r" in raw:
        return None
    return raw.strip()


def _key_token(raw: Any) -> str | None:
    text = _one_line(raw)
    if text is None or not text or any(ch.isspace() for ch in text) or "=" in text:
        return None
    return text


def _compose_fail(message_th: str) -> dict[str, Any]:
    return {"ok": False, "message_th": message_th}


def _paid_line(body: dict[str, Any], *, fix: bool) -> dict[str, Any]:
    target = _one_line(body.get("target"))
    if target is None or not target or any(ch.isspace() for ch in target):
        return _compose_fail(thb._FIX_USAGE if fix else thb._PAID_USAGE)
    keys = ("sold", "rate", "trade", "net") if not fix else ()
    optional: tuple[str, ...] = ("chain", "wd", "bank", "slip", "sale")
    if fix:
        optional = ("sold", "rate", "trade", "net", "chain", "wd", "bank", "slip", "sale")
    bits = [f"p fix {target}" if fix else f"p paid {target}"]
    if not fix:
        for key in keys:
            token = _key_token(body.get(key))
            if token is None:
                return _compose_fail(thb._PAID_USAGE)
            bits.append(f"{key}={token}")
    for key in optional:
        if key not in body or body.get(key) in (None, ""):
            continue
        token = _key_token(body.get(key))
        if token is None:
            return _compose_fail(thb._FIX_USAGE if fix else thb._PAID_USAGE)
        bits.append(f"{key}={token}")
    text = " ".join(bits)
    note_key = "reason" if fix else "note"
    if note_key in body and body.get(note_key) not in (None, ""):
        note = body.get(note_key)
        if not isinstance(note, str) or "\r" in note:
            return _compose_fail(thb._FIX_USAGE if fix else thb._PAID_USAGE)
        if len(note.strip()) > _WEB_TEXT_MAX:
            return _compose_fail(_WEB_TEXT_LONG_MSG)
        text = text + "\n" + note.strip()
    if fix and len(text.partition("\n")[2].strip()) < 10:
        return _compose_fail(thb._REASON_NEED)
    parsed = parse_partner_command(text)
    if not isinstance(parsed, dict) or parsed.get("cmd") != ("fix" if fix else "paid"):
        return _compose_fail(thb._FIX_USAGE if fix else thb._PAID_USAGE)
    if fix:
        first = text.split("\n", 1)[0]
        pairs = thb._fix_pairs(first.split()[3:])
        if pairs is None:
            return _compose_fail(thb._FIX_USAGE)
        return {"ok": True, "cmd": "fix", "cmd_text": text, "partner_name": target}
    paid = thb.parse_paid_command(text)
    if paid == "usage":
        return _compose_fail(thb._PAID_USAGE)
    if paid == "decimals" or not isinstance(paid, dict):
        return _compose_fail(thb._DECIMALS)
    return {"ok": True, "cmd": "paid", "cmd_text": text, "partner_name": target}


def compose_web_command(body: Any) -> dict[str, Any]:
    """Build one canonical ``p`` line from an allowlisted body. Never accepts raw text."""
    if not isinstance(body, dict):
        return _compose_fail(HELP_TEXT)
    raw_cmd = body.get("cmd")
    if not isinstance(raw_cmd, str):
        return _compose_fail(HELP_TEXT)
    cmd = raw_cmd.strip().lower()
    if cmd in _WEB_REJECTED_CMDS or cmd.startswith("kyc"):
        return _compose_fail(HELP_TEXT)
    if cmd == "init":
        text = "p init"
        partner_name = None
    elif cmd in {"add", "invite", "unbind", "cv", "wd", "close"}:
        name = _web_name(body.get("name"))
        if name is None:
            return _compose_fail(HELP_TEXT)
        text = f"p {cmd} {name}"
        partner_name = name
    elif cmd == "dep":
        name = _web_name(body.get("name"))
        amount = _amount_canonical(body.get("amount"), allow_zero=False)
        if name is None or amount is None:
            return _compose_fail(HELP_TEXT)
        text = f"p dep {name} {amount}"
        partner_name = name
    elif cmd == "cost":
        name = _web_name(body.get("name"))
        new_cost = _amount_canonical(body.get("new_cost"), allow_zero=True)
        reason = _one_line(body.get("reason"))
        if name is None or new_cost is None or reason is None or not reason:
            return _compose_fail(HELP_TEXT)
        if len(reason) < 10:
            return _compose_fail(thai_reason("reason_short"))
        if len(reason) > _WEB_TEXT_MAX:
            return _compose_fail(_WEB_TEXT_LONG_MSG)
        text = f"p cost {name} {new_cost} {reason}"
        partner_name = name
    elif cmd == "carry":
        name = _web_name(body.get("name"))
        amount = _key_token(body.get("amount"))
        rate = _key_token(body.get("rate"))
        reason = body.get("reason")
        if name is None or amount is None or rate is None or not isinstance(reason, str):
            return _compose_fail(thb._CARRY_USAGE)
        if len(reason.strip()) < 10 or "\r" in reason:
            return _compose_fail(thb._REASON_NEED)
        if len(reason.strip()) > _WEB_TEXT_MAX:
            return _compose_fail(_WEB_TEXT_LONG_MSG)
        text = f"p carry {name} settle {amount} {rate}\n{reason.strip()}"
        first = text.split("\n", 1)[0].split()
        if len(first) != 6 or first[3].lower() != "settle":
            return _compose_fail(thb._CARRY_USAGE)
        if thb._money(amount, "usdt") is None or thb._money(rate, "rate") is None:
            return _compose_fail(thb._DECIMALS)
        partner_name = name
    elif cmd == "owner":
        side = body.get("side")
        amount = _amount_canonical(body.get("amount"), allow_zero=False)
        if side not in ("dep", "wd") or amount is None:
            return _compose_fail(HELP_TEXT)
        tran = body.get("tran_id")
        if tran in (None, ""):
            text = f"p owner {side} {amount}"
        else:
            if not isinstance(tran, str) or not _TRAN_ID_RE.fullmatch(tran):
                return _compose_fail(HELP_TEXT)
            text = f"p owner {side} {amount} {tran}"
        partner_name = None
    elif cmd == "fee":
        mode = body.get("mode")
        if mode == "default":
            percent = body.get("percent")
            if not isinstance(percent, str):
                return _compose_fail(HELP_TEXT)
            text = f"p fee default {percent.strip()}"
            partner_name = None
        elif mode == "partner":
            name = _web_name(body.get("name"))
            percent = body.get("percent")
            if name is None or not isinstance(percent, str):
                return _compose_fail(HELP_TEXT)
            text = f"p fee {name} {percent.strip()}"
            partner_name = name
        else:
            return _compose_fail(HELP_TEXT)
    elif cmd == "limits":
        kind = body.get("kind")
        value = body.get("value")
        if not isinstance(kind, str) or kind not in ps.LIMIT_KINDS or not isinstance(value, str):
            return _compose_fail(HELP_TEXT)
        text = f"p limits {kind} {value.strip()}"
        partner_name = None
    elif cmd == "paid":
        return _paid_line(body, fix=False)
    elif cmd == "fix":
        return _paid_line(body, fix=True)
    else:
        return _compose_fail(HELP_TEXT)
    parsed = parse_partner_command(text)
    if not isinstance(parsed, dict) or parsed.get("error") or parsed.get("cmd") != cmd:
        usage = thb._CARRY_USAGE if cmd == "carry" else HELP_TEXT
        return _compose_fail(usage)
    return {"ok": True, "cmd": cmd, "cmd_text": text, "partner_name": partner_name}


def record_web_command(
    conn: sqlite3.Connection,
    *,
    cmd_text: str,
    cmd: str,
    partner_name: str | None,
    status: str,
    reason: str | None,
    now_ms: int,
    token: str | None,
    expires_ms: int,
    decided_ms: int | None,
) -> int:
    digest = None if token is None else _sha256_token(token)
    with transaction(conn):
        cur = conn.execute(
            """
            INSERT INTO partner_web_commands (
                token_hash, cmd_text, cmd, partner_name, status, reason,
                created_ms, expires_ms, decided_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                digest,
                cmd_text,
                cmd,
                partner_name,
                status,
                reason,
                int(now_ms),
                int(expires_ms),
                decided_ms,
            ),
        )
        return int(cur.lastrowid or 0)


def mark_web_command(
    conn: sqlite3.Connection,
    row_id: int,
    status: str,
    *,
    reason: str | None,
    now_ms: int,
) -> None:
    with transaction(conn):
        conn.execute(
            """
            UPDATE partner_web_commands
            SET status = ?, reason = ?, decided_ms = ?
            WHERE id = ?
            """,
            (status, reason, int(now_ms), int(row_id)),
        )


def list_web_commands(conn: sqlite3.Connection, *, limit: int, now_ms: int) -> list[dict[str, Any]]:
    """Read the audit list. A pending row past ``expires_ms`` is reported expired.

    This does not write. A late tap still records ``expired`` in
    ``_handle_web_gate_callback``.
    """
    cap = max(1, min(int(limit), 50))
    clock = int(now_ms)
    rows = conn.execute(
        """
        SELECT id, cmd, partner_name, status, reason, created_ms, expires_ms, decided_ms
        FROM partner_web_commands
        ORDER BY created_ms DESC, id DESC
        LIMIT ?
        """,
        (cap,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        status = str(row["status"])
        if status == "pending" and int(row["expires_ms"]) <= clock:
            status = "expired"
        out.append(
            {
                "id": int(row["id"]),
                "cmd": str(row["cmd"]),
                "partner_name": None if row["partner_name"] is None else str(row["partner_name"]),
                "status": status,
                "reason": None if row["reason"] is None else str(row["reason"]),
                "created_ms": int(row["created_ms"]),
                "expires_ms": int(row["expires_ms"]),
                "decided_ms": None if row["decided_ms"] is None else int(row["decided_ms"]),
            }
        )
    return out


def _reason_code(result: dict[str, Any]) -> str:
    raw = str(result.get("reason") or "failed")
    if re.fullmatch(r"[a-z0-9_]{1,40}", raw):
        return raw
    return "failed"


def _command_before_cutover(conn: sqlite3.Connection, created_ms: int) -> bool:
    """Stored command created before the latest epoch. No epoch is never stale."""
    from jarvise_assist.partner_epoch import command_before_cutover

    return command_before_cutover(conn, int(created_ms))


def _latest_epoch_id(conn: sqlite3.Connection) -> int | None:
    """Epoch id to capture before a stored command does any external read.

    None means there was no epoch. A reset that commits later changes it.
    """
    from jarvise_assist.partner_epoch import latest_epoch_id

    return latest_epoch_id(conn)


def _mark_stale_claim(
    conn: sqlite3.Connection, row_id: int, now_ms: int, *, reason: str = "stale_epoch"
) -> None:
    """Mark a claimed web command failed only while it is still ``confirmed``.

    A row that is already ``cancelled`` keeps that status and its reason.
    """
    with transaction(conn):
        conn.execute(
            """
            UPDATE partner_web_commands
            SET status = 'failed', reason = ?, decided_ms = ?
            WHERE id = ? AND status = 'confirmed'
            """,
            (reason, int(now_ms), int(row_id)),
        )


def _refuse_stale_command(answer: Any, edit: Any, mid: Any) -> dict[str, Any]:
    text = thai_reason("stale_epoch")
    answer(text)
    if mid is not None:
        edit(int(mid), text, reply_markup={"inline_keyboard": []})
    return {"ok": False, "reason": "stale_epoch"}


def _web_gate_cmd_ok(row: sqlite3.Row) -> bool:
    """A tap may only run a gated command whose stored text still parses to the stored cmd."""
    cmd = str(row["cmd"] or "")
    if cmd not in WEB_GATED_CMDS:
        return False
    parsed = parse_partner_command(str(row["cmd_text"] or ""))
    return isinstance(parsed, dict) and not parsed.get("error") and parsed.get("cmd") == cmd


def _handle_web_gate_callback(
    conn: sqlite3.Connection,
    data: str,
    *,
    send: Any,
    edit: Any,
    answer: Any,
    futures: Any,
    now_ms: int,
    mid: Any,
) -> dict[str, Any]:
    confirm = _WEB_CONFIRM_RE.match(data)
    cancel = _WEB_CANCEL_RE.match(data)
    if confirm is None and cancel is None:
        answer(_GATE_BAD_MSG)
        return {"ok": False, "reason": "bad_token"}
    match = confirm if confirm is not None else cancel
    assert match is not None
    row_id = int(match.group(1))
    digest = _sha256_token(match.group(2))
    row = conn.execute("SELECT * FROM partner_web_commands WHERE id = ?", (row_id,)).fetchone()
    stored = "" if row is None or row["token_hash"] is None else str(row["token_hash"])
    if row is None or len(stored) != len(digest) or not hmac.compare_digest(stored, digest):
        answer(_GATE_BAD_MSG)
        return {"ok": False, "reason": "bad_token"}
    assert row is not None
    status = str(row["status"])
    if status != "pending":
        answer(_GATE_CLOSED_MSG)
        return {"ok": False, "reason": "closed"}
    if int(row["expires_ms"]) <= int(now_ms):
        with transaction(conn):
            conn.execute(
                """
                UPDATE partner_web_commands
                SET status = 'expired', decided_ms = ?
                WHERE id = ? AND status = 'pending'
                """,
                (int(now_ms), row_id),
            )
        answer()
        if mid is not None:
            edit(int(mid), _GATE_EXPIRED_MSG, reply_markup={"inline_keyboard": []})
        return {"ok": False, "reason": "expired"}
    want = "confirmed" if confirm is not None else "cancelled"
    if want == "confirmed" and not _web_gate_cmd_ok(row):
        with transaction(conn):
            refused = conn.execute(
                """
                UPDATE partner_web_commands
                SET status = 'failed', reason = 'bad_cmd', decided_ms = ?
                WHERE id = ? AND status = 'pending'
                """,
                (int(now_ms), row_id),
            )
            refused_now = int(refused.rowcount) == 1
        if not refused_now:
            answer(_GATE_CLOSED_MSG)
            return {"ok": False, "reason": "closed"}
        answer(_GATE_BAD_MSG)
        if mid is not None:
            edit(int(mid), _GATE_BAD_MSG, reply_markup={"inline_keyboard": []})
        logger.warning("partner web gate refused a stored command id=%s", row_id)
        return {"ok": False, "reason": "bad_cmd"}
    expected_epoch_id: int | None = None
    if confirm is not None:
        # Before the claim and before the handler's account read.
        expected_epoch_id = _latest_epoch_id(conn)
        if _command_before_cutover(conn, int(row["created_ms"])):
            return _refuse_stale_command(answer, edit, mid)
    with transaction(conn):
        cur = conn.execute(
            """
            UPDATE partner_web_commands
            SET status = ?, decided_ms = ?
            WHERE id = ? AND status = 'pending' AND expires_ms > ? AND token_hash = ?
            """,
            (want, int(now_ms), row_id, int(now_ms), digest),
        )
        claimed = int(cur.rowcount) == 1
    if not claimed:
        answer(_GATE_CLOSED_MSG)
        return {"ok": False, "reason": "closed"}
    if want == "cancelled":
        answer()
        if mid is not None:
            edit(int(mid), "ยกเลิกแล้ว", reply_markup={"inline_keyboard": []})
        return {"ok": True, "cmd": "web_cancel"}
    captured: list[str] = []

    def _send(text: str, **kwargs: Any) -> Any:
        # Only owner-chat text may become the card body; partner messages carry chat_id.
        if kwargs.get("chat_id") is None:
            captured.append(str(text))
        return send(text, **kwargs)

    result = dispatch_admin_command(
        conn,
        str(row["cmd_text"]),
        send=_send,
        edit=edit,
        futures=futures,
        now_ms=int(now_ms),
        entered_by="web",
        command_created_ms=int(row["created_ms"]),
        command_id=row_id,
        expected_epoch_id=expected_epoch_id,
    )
    if not result.get("ok"):
        reason = str(result.get("reason") or "")
        if reason in ("stale_epoch", "command_cancelled"):
            _mark_stale_claim(conn, row_id, int(now_ms), reason=reason)
        else:
            mark_web_command(conn, row_id, "failed", reason=_reason_code(result), now_ms=int(now_ms))
    answer()
    body = captured[-1] if captured else ("✅ ทำแล้ว" if result.get("ok") else _FAIL_MSG)
    if mid is not None:
        edit(int(mid), body, reply_markup={"inline_keyboard": []})
    outcome = "confirmed" if result.get("ok") else "failed"
    logger.info("partner web gate cmd=%s status=%s id=%s", row["cmd"], outcome, row_id)
    return result


def _fx_callback_entered_by(conn: sqlite3.Connection, data: str) -> str:
    """Keep typed drafts as admin. A web-composed draft stores created_by web."""
    if not data.startswith(("pa:fy:", "pa:fn:", "pa:fs:", "pa:fc:")):
        return "admin"
    rest = data.split(":", 2)[2]
    rid = rest.split(":", 1)[0]
    if not rid:
        return "admin"
    row = fx.fx_draft_row(conn, rid)
    if row is not None and str(row.get("created_by") or "") == "web":
        return "web"
    return "admin"


def handle_partner_text(
    conn: sqlite3.Connection,
    text: str,
    *,
    message: dict[str, Any],
    send: Any,
    futures: Any = None,
    now_ms: int,
    edit: Any = None,
) -> dict[str, Any]:
    """Owner private chat only. Routing lives in ``dispatch_admin_command``."""
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    from_user = message.get("from") if isinstance(message.get("from"), dict) else {}
    if not is_admin_private(chat, from_user):
        send(_GATE_MSG)
        return {"ok": False, "refused": "not_private"}
    return dispatch_admin_command(
        conn,
        text,
        send=send,
        edit=edit,
        futures=futures,
        now_ms=now_ms,
    )


def _allows_multiline_p(first_line: str) -> bool:
    """Commands that already take a body after the first line (KYC form, paid/fix/carry note)."""
    parts = first_line.strip().split()
    if len(parts) < 2 or parts[0].lower() != "p":
        return False
    head = parts[1].lower()
    if head in ("paid", "fix", "carry"):
        return True
    return len(parts) >= 5 and head == "kyc" and parts[3].lower() == "set" and bool(_NAME_RE.match(parts[2]))


def dispatch_admin_command(
    conn: sqlite3.Connection,
    text: str,
    *,
    send: Any,
    edit: Any = None,
    futures: Any = None,
    now_ms: int,
    entered_by: str = "admin",
    command_created_ms: int | None = None,
    command_id: int | None = None,
    expected_epoch_id: int | None | _EpochNotCaptured = _EPOCH_NOT_CAPTURED,
) -> dict[str, Any]:
    """Route one admin ``p`` command. Typed Telegram leaves ``entered_by`` as ``admin``.

    ``command_created_ms`` and ``command_id`` are set together only for a stored
    web command. The gate passes the epoch id it captured before the claim.
    Omitting it captures the id here, still before any external read. The
    mutation requires that id, the cutover, and the claimed row inside its own
    immediate transaction. Typed owner chat passes neither id, so it is
    unchanged. With no epoch the captured id is None and stays a no-op until a
    reset inserts one.
    """
    with bind_partner_conn(conn):
        return _dispatch_admin_command(
            conn,
            text,
            send=send,
            edit=edit,
            futures=futures,
            now_ms=now_ms,
            entered_by=entered_by,
            command_created_ms=command_created_ms,
            command_id=command_id,
            expected_epoch_id=expected_epoch_id,
        )


def _stored_command_kwargs(
    command_id: int | None,
    command_created_ms: int | None,
    expected_epoch_id: int | None,
) -> dict[str, int | None]:
    """Pass a stored claim into a mutation only when the gate supplied its row id.

    A creation time without a row id is the dispatch-level stale check. The
    mutation must not treat that pair as a stored command. ``expected_epoch_id``
    may be None: that is the captured identity when there was no epoch.
    """
    if command_id is None:
        return {"command_id": None, "command_created_ms": None}
    return {
        "command_id": int(command_id),
        "command_created_ms": command_created_ms,
        "expected_epoch_id": expected_epoch_id,
    }


def _dispatch_admin_command(
    conn: sqlite3.Connection,
    text: str,
    *,
    send: Any,
    edit: Any = None,
    futures: Any = None,
    now_ms: int,
    entered_by: str = "admin",
    command_created_ms: int | None = None,
    command_id: int | None = None,
    expected_epoch_id: int | None | _EpochNotCaptured = _EPOCH_NOT_CAPTURED,
) -> dict[str, Any]:
    try:
        # Capture before the cutover read's callers do any external work. A
        # value passed in was captured even earlier, before the claim.
        epoch_for_write: int | None = None
        if command_id is not None:
            if isinstance(expected_epoch_id, _EpochNotCaptured):
                epoch_for_write = _latest_epoch_id(conn)
            else:
                epoch_for_write = expected_epoch_id
        if command_created_ms is not None and _command_before_cutover(conn, int(command_created_ms)):
            return {"ok": False, "reason": "stale_epoch"}
        raw = text or ""
        if _CMD_RE.match(raw):
            non_empty = [line for line in raw.splitlines() if line.strip()]
            if len(non_empty) > 1 and not _allows_multiline_p(non_empty[0]):
                send(_ONE_LINE_MSG)
                return {"ok": False, "reason": "one_line"}
        parsed = parse_partner_command(text)
        if parsed is None:
            return {"ok": False, "reason": "not_partner"}
        if parsed.get("error") == "usage":
            send(HELP_TEXT)
            return {"ok": False, "reason": "usage"}
        cmd = str(parsed.get("cmd") or "")
        if cmd in ("add", "invite") and not _partner_channel_on(conn):
            send(TELEGRAM_PARTNER_OFF_MSG)
            return {"ok": False, "reason": "telegram_partner_off"}
        if cmd == "overview":
            return _handle_overview(conn, send=send, futures=futures, now_ms=now_ms)
        if cmd == "help":
            return _handle_help(send=send)
        if cmd == "init":
            return _handle_init(conn, send=send, futures=futures, now_ms=now_ms)
        if cmd == "add":
            return _handle_add(
                conn,
                str(parsed["name"]),
                send=send,
                now_ms=now_ms,
                **_stored_command_kwargs(command_id, command_created_ms, epoch_for_write),
            )
        if cmd == "dep":
            return _handle_dep(
                conn,
                str(parsed["name"]),
                Decimal(parsed["amount"]),
                send=send,
                futures=futures,
                now_ms=now_ms,
            )
        if cmd == "cost":
            return _handle_cost(
                conn,
                str(parsed["name"]),
                Decimal(parsed["new_cost"]),
                str(parsed["reason"]),
                send=send,
                futures=futures,
                now_ms=now_ms,
                **_stored_command_kwargs(command_id, command_created_ms, epoch_for_write),
            )
        if cmd == "invite":
            return _handle_invite(
                conn,
                str(parsed["name"]),
                send=send,
                now_ms=now_ms,
                **_stored_command_kwargs(command_id, command_created_ms, epoch_for_write),
            )
        if cmd == "unbind":
            return _handle_unbind(
                conn,
                str(parsed["name"]),
                send=send,
                now_ms=now_ms,
                **_stored_command_kwargs(command_id, command_created_ms, epoch_for_write),
            )
        if cmd == "cv":
            return _handle_cv_wd_close(
                conn, str(parsed["name"]), "convert", send=send, futures=futures, now_ms=now_ms
            )
        if cmd == "wd":
            return _handle_cv_wd_close(
                conn,
                str(parsed["name"]),
                "withdraw_profit",
                send=send,
                futures=futures,
                now_ms=now_ms,
            )
        if cmd == "close":
            return _handle_cv_wd_close(
                conn, str(parsed["name"]), "close", send=send, futures=futures, now_ms=now_ms
            )
        if cmd == "closed":
            return _handle_closed(conn, send=send)
        if cmd == "due":
            return _handle_due(conn, send=send, now_ms=now_ms)
        if cmd == "paid":
            return thb.handle_paid_text(
                conn,
                str(parsed.get("raw") or ""),
                send=send,
                edit=edit or (lambda *_a, **_k: False),
                entered_by=entered_by,
                now_ms=now_ms,
            )
        if cmd == "fix":
            return thb.handle_fix_text(
                conn,
                str(parsed.get("raw") or ""),
                send=send,
                edit=edit or (lambda *_a, **_k: False),
                entered_by=entered_by,
                now_ms=now_ms,
            )
        if cmd == "carry":
            return thb.handle_carry_text(
                conn,
                str(parsed.get("raw") or ""),
                send=send,
                edit=edit or (lambda *_a, **_k: False),
                entered_by=entered_by,
                now_ms=now_ms,
            )
        if cmd == "fee":
            return _handle_fee(
                conn,
                parsed,
                send=send,
                futures=futures,
                now_ms=now_ms,
                entered_by=entered_by,
            )
        if cmd == "limits":
            return _handle_limits(
                conn,
                parsed,
                send=send,
                now_ms=now_ms,
                entered_by=entered_by,
            )
        if cmd == "kyc_list":
            return _handle_kyc_list(conn, send=send, now_ms=now_ms)
        if cmd == "kyc_show":
            return _handle_kyc_show(conn, str(parsed["name"]), send=send)
        if cmd == "kyc_set":
            return _handle_kyc_set(
                conn,
                str(parsed["name"]),
                str(parsed["reason"]),
                str(parsed.get("form") or ""),
                send=send,
                now_ms=now_ms,
            )
        if cmd == "owner":
            return _handle_owner_tx(
                conn,
                side=str(parsed["side"]),
                amount=Decimal(parsed["amount"]),
                tran_id=parsed.get("tran_id"),
                send=send,
                futures=futures,
                now_ms=now_ms,
            )
        send(HELP_TEXT)
        return {"ok": False, "reason": "usage"}
    except Exception:  # noqa: BLE001
        logger.exception("partner_admin text failed")
        try:
            send(_FAIL_MSG)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "reason": "exception"}


# Keys mirror partner_web_auth.APPROVAL_* (that module is imported lazily inside the handler).
_APPROVAL_STATUS_TH = {
    "pending": "รออนุมัติ",
    "approved": "อนุมัติแล้ว",
    "rejected": "ปฏิเสธแล้ว",
}


_LIMIT_LABELS = {
    "convert": "ทบกำไรขั้นต่ำ (ส่วนแบ่งหลังหักค่าธรรมเนียม)",
    "withdraw": "ถอนกำไรขั้นต่ำ",
    "deposit": "ฝากขั้นต่ำ",
    "close": "ปิดพอร์ตได้หลัง",
    "request": "คำขอหมดอายุ",
    "invite": "ลิงก์เชิญหมดอายุ",
    "maxthb": "ฝากสูงสุด",
    "spread": "สเปรดเรทฝาก",
    "telegram": "ช่อง Telegram พาร์ทเนอร์",
}
_PREVIEW_LIMIT = 3500


def _split_preview(header: str, lines: list[str]) -> list[str]:
    chunks: list[str] = []
    current = header
    for line in lines:
        nxt = line if not current else f"{current}\n{line}"
        if len(nxt) > _PREVIEW_LIMIT and current:
            chunks.append(current)
            current = line
        else:
            current = nxt
    if current:
        chunks.append(current)
    return chunks or [header]


def _setting_markup(yes_prefix: str, no_prefix: str, row_id: int, token: str) -> dict[str, Any]:
    yes = f"{yes_prefix}:{int(row_id)}:{token}"
    no = f"{no_prefix}:{int(row_id)}:{token}"
    if len(yes.encode("utf-8")) > 64 or len(no.encode("utf-8")) > 64:
        raise ValueError("callback_too_long")
    return {
        "inline_keyboard": [
            [
                {"text": "✅ ยืนยัน", "callback_data": yes},
                {"text": "✖️ ยกเลิก", "callback_data": no},
            ]
        ]
    }


def _send_setting_preview(
    conn: sqlite3.Connection,
    *,
    cmd: str,
    cmd_text: str,
    partner_name: str | None,
    messages: list[str],
    yes_prefix: str,
    no_prefix: str,
    now_ms: int,
    entered_by: str,
    send: Any,
) -> dict[str, Any]:
    source = "web" if entered_by == "web" else "admin"
    token = new_web_token()
    row_id = record_web_command(
        conn,
        cmd_text=cmd_text,
        cmd=cmd,
        partner_name=partner_name,
        status="pending",
        reason=source,
        now_ms=now_ms,
        token=token,
        expires_ms=int(now_ms) + _WEB_GATE_MS,
        decided_ms=None,
    )
    try:
        markup = _setting_markup(yes_prefix, no_prefix, row_id, token)
    except ValueError:
        mark_web_command(conn, row_id, "failed", reason="callback_too_long", now_ms=now_ms)
        send(_FAIL_MSG)
        return {"ok": False, "reason": "callback_too_long"}
    body = messages or ["ยืนยันการเปลี่ยนแปลง"]
    for text in body[:-1]:
        if send(text) is None:
            mark_web_command(conn, row_id, "failed", reason="telegram_unavailable", now_ms=now_ms)
            return {"ok": False, "reason": "telegram_unavailable"}
    if send(body[-1], reply_markup=markup) is None:
        mark_web_command(conn, row_id, "failed", reason="telegram_unavailable", now_ms=now_ms)
        return {"ok": False, "reason": "telegram_unavailable"}
    return {"ok": True, "cmd": cmd, "status": "awaiting_telegram_confirm"}


def _fee_preview_line(item: dict[str, Any]) -> str:
    old_t = ps.bps_percent_text(int(item["old_bps"]))
    new_t = ps.bps_percent_text(int(item["new_bps"]))
    name = str(item["name"])
    change = f"{old_t}% → {new_t}%"
    if str(item["status"]) != "active":
        return f"{name} · ปิดแล้ว · {change} · ไม่ตัดรอบ"
    if int(item["old_bps"]) == int(item["new_bps"]):
        return f"{name} · {change} · อัตราเท่าเดิม"
    if not item.get("settle"):
        profit = item.get("profit")
        shown = "—" if profit is None else fmt_usdt(Decimal(profit))
        return f"{name} · {change} · กำไร {shown} · ไม่ตัดรอบ"
    return (
        f"{name} · {change} · กำไร {fmt_usdt(Decimal(item['profit']))}"
        f" · ค่าธรรมเนียม {fmt_usdt(Decimal(item['fee']))}"
        f" (หน่วย {fmt_units(Decimal(item['fee_units']))})"
        f" · ทุนใหม่ {fmt_usdt(Decimal(item['cost_after']))}"
    )


def _handle_fee(
    conn: sqlite3.Connection,
    parsed: dict[str, Any],
    *,
    send: Any,
    futures: Any,
    now_ms: int,
    entered_by: str,
) -> dict[str, Any]:
    if parsed.get("mode") == "show":
        try:
            default_bps = ps.fee_default_bps(conn)
        except ValueError:
            send("ตั้งค่าส่วนแบ่งใช้ไม่ได้")
            return {"ok": False, "reason": "bad_fee"}
        lines = [f"ส่วนแบ่งแอดมินค่าเริ่มต้น {ps.bps_percent_text(default_bps)}%"]
        for row in ps.list_partners(conn):
            if int(row["is_admin"] or 0) == 1:
                continue
            bps = ps.effective_fee_bps(conn, row)
            label = "กำหนดเอง" if ps.fee_is_override(row) else "ค่าเริ่มต้น"
            lines.append(f"{row['name']} · {ps.bps_percent_text(bps)}% · {label}")
        send("\n".join(lines))
        return {"ok": True, "cmd": "fee"}
    client = _resolve_client(futures)
    av = _read_v(client, now_ms=now_ms)
    if isinstance(av, AccountValueError):
        send(thai_reason(av.reason, detail=av.detail))
        return {"ok": False, "reason": av.reason}
    partner_id: str | None = None
    stored_name: str | None = None
    if parsed.get("mode") == "partner":
        found = _find_partner_by_name(conn, str(parsed["name"]))
        if found is None:
            send(thai_reason("not_found"))
            return {"ok": False, "reason": "not_found"}
        partner_id = str(found["id"])
        stored_name = str(found["name"])
    described = ps.describe_fee_change(
        conn,
        mode=str(parsed["mode"]),
        partner_id=partner_id,
        new_bps=parsed.get("bps"),
        account_value=av.value,
    )
    if not described.get("ok"):
        send(thai_reason(str(described.get("reason") or "")))
        return {"ok": False, "reason": described.get("reason")}
    if parsed["mode"] == "default":
        cmd_text = f"p fee default {ps.bps_percent_text(int(parsed['bps']))}"
        header = f"เปลี่ยนส่วนแบ่งค่าเริ่มต้นเป็น {ps.bps_percent_text(int(parsed['bps']))}%"
    elif parsed.get("bps") is None:
        cmd_text = f"p fee {stored_name} default"
        header = f"ให้ {stored_name} ใช้ส่วนแบ่งค่าเริ่มต้น"
    else:
        cmd_text = f"p fee {stored_name} {ps.bps_percent_text(int(parsed['bps']))}"
        header = f"กำหนดส่วนแบ่ง {stored_name} เป็น {ps.bps_percent_text(int(parsed['bps']))}%"
    detail = [_fee_preview_line(item) for item in described["lines"]]
    if not detail:
        detail = ["ไม่มีพาร์ทเนอร์ที่ใช้อัตราค่าเริ่มต้น"]
    messages = _split_preview(header + "\nกดยืนยันภายใน 10 นาที · ตัวเลขคำนวณใหม่ตอนกด", detail)
    return _send_setting_preview(
        conn,
        cmd="fee",
        cmd_text=cmd_text,
        partner_name=stored_name,
        messages=messages,
        yes_prefix="pa:sy",
        no_prefix="pa:sn",
        now_ms=now_ms,
        entered_by=entered_by,
        send=send,
    )


def _limit_current(conn: sqlite3.Connection, kind: str) -> str:
    if kind == "convert":
        return format(ps.min_convert_share_usdt(conn), "f")
    if kind == "withdraw":
        return format(ps.min_withdraw_cash_usdt(conn), "f")
    if kind == "deposit":
        return format(ps.min_deposit_usdt(conn), "f")
    if kind == "close":
        return str(ps.close_min_days(conn))
    if kind == "request":
        return str(ps.request_ttl_hours(conn))
    if kind == "invite":
        return str(ps.invite_ttl_hours(conn))
    if kind == "maxthb":
        return format(ps.max_deposit_thb(conn), "f")
    if kind == "telegram":
        return "1" if ps.get_telegram_partner_enabled(conn) else "0"
    return str(ps.fx_spread_bps(conn))


def _limit_unit(kind: str) -> str:
    if kind == "close":
        return "วัน"
    if kind in ("request", "invite"):
        return "ชม."
    if kind == "maxthb":
        return "THB"
    if kind == "spread":
        return "bps"
    if kind == "telegram":
        return ""
    return "USDT"


def _handle_limits(
    conn: sqlite3.Connection,
    parsed: dict[str, Any],
    *,
    send: Any,
    now_ms: int,
    entered_by: str,
) -> dict[str, Any]:
    try:
        if parsed.get("mode") == "show":
            send(
                "\n".join(
                    [
                        f"ทบกำไรขั้นต่ำ {ps.min_convert_share_usdt(conn)} USDT (ส่วนแบ่งหลังหักค่าธรรมเนียม)",
                        f"ถอนกำไรขั้นต่ำ {ps.min_withdraw_cash_usdt(conn)} USDT",
                        f"ฝากขั้นต่ำ {ps.min_deposit_usdt(conn)} USDT",
                        f"ปิดพอร์ตได้หลัง {ps.close_min_days(conn)} วัน",
                        f"คำขอหมดอายุ {ps.request_ttl_hours(conn)} ชม.",
                        f"ลิงก์เชิญหมดอายุ {ps.invite_ttl_hours(conn)} ชม.",
                        f"ฝากสูงสุด {ps.max_deposit_thb(conn)} THB",
                        f"สเปรดเรทฝาก {ps.fx_spread_bps(conn)} bps",
                        "ช่อง Telegram พาร์ทเนอร์ " + ("เปิด" if ps.get_telegram_partner_enabled(conn) else "ปิด"),
                    ]
                )
            )
            return {"ok": True, "cmd": "limits"}
        kind = str(parsed["kind"])
        new_value = str(parsed["value"])
        old_value = _limit_current(conn, kind)
        unit = _limit_unit(kind)
        label = _LIMIT_LABELS[kind]
        if kind == "telegram":
            shown = {"1": "เปิด", "0": "ปิด"}
            text = (
                f"{label}: {shown.get(old_value, old_value)} → {shown.get(new_value, new_value)}\n"
                "กดยืนยันภายใน 10 นาที"
            )
        else:
            text = f"{label}: {old_value} → {new_value} {unit}\nกดยืนยันภายใน 10 นาที"
        return _send_setting_preview(
            conn,
            cmd="limits",
            cmd_text=f"p limits {kind} {new_value}",
            partner_name=None,
            messages=[text],
            yes_prefix="pa:ly",
            no_prefix="pa:ln",
            now_ms=now_ms,
            entered_by=entered_by,
            send=send,
        )
    except ValueError:
        send("ตั้งค่าพอร์ตใช้ไม่ได้")
        return {"ok": False, "reason": "bad_limit"}


def _expire_setting_row(conn: sqlite3.Connection, row_id: int, now_ms: int) -> None:
    with transaction(conn):
        conn.execute(
            """
            UPDATE partner_web_commands
            SET status = 'expired', decided_ms = ?
            WHERE id = ? AND status = 'pending'
            """,
            (int(now_ms), int(row_id)),
        )


def _cancel_setting_row(conn: sqlite3.Connection, row_id: int, token_hash: str, now_ms: int) -> bool:
    with transaction(conn):
        cur = conn.execute(
            """
            UPDATE partner_web_commands
            SET status = 'cancelled', decided_ms = ?
            WHERE id = ? AND status = 'pending' AND expires_ms > ? AND token_hash = ?
            """,
            (int(now_ms), int(row_id), int(now_ms), token_hash),
        )
        return int(cur.rowcount) == 1


def _notify_fee_change(conn: sqlite3.Connection, send: Any, notices: list[dict[str, Any]]) -> None:
    for item in notices:
        row = ps.get_partner(conn, str(item["id"]))
        if row is None:
            continue
        old_t = ps.bps_percent_text(int(item["old_bps"]))
        new_t = ps.bps_percent_text(int(item["new_bps"]))
        text = f"ส่วนแบ่งแอดมินเปลี่ยนจาก {old_t}% เป็น {new_t}% ตั้งแต่วันนี้"
        if item.get("settled"):
            text = f"{text} · กำไรก่อนหน้านี้ตัดรอบที่ {old_t}% แล้ว"
        send_to_partner(send, row, text)


def _handle_setting_callback(
    conn: sqlite3.Connection,
    data: str,
    *,
    send: Any,
    edit: Any,
    answer: Any,
    futures: Any,
    now_ms: int,
    mid: Any,
    card_text: str,
) -> dict[str, Any]:
    fee_yes = _FEE_CONFIRM_RE.match(data)
    fee_no = _FEE_CANCEL_RE.match(data)
    limit_yes = _LIMIT_CONFIRM_RE.match(data)
    limit_no = _LIMIT_CANCEL_RE.match(data)
    match = fee_yes or fee_no or limit_yes or limit_no
    if match is None:
        answer(_GATE_BAD_MSG)
        return {"ok": False, "reason": "bad_token"}
    want = "fee" if fee_yes is not None or fee_no is not None else "limits"
    confirming = fee_yes is not None or limit_yes is not None
    row_id = int(match.group(1))
    digest = _sha256_token(match.group(2))
    row = conn.execute("SELECT * FROM partner_web_commands WHERE id = ?", (row_id,)).fetchone()
    stored = "" if row is None or row["token_hash"] is None else str(row["token_hash"])
    if row is None or len(stored) != len(digest) or not hmac.compare_digest(stored, digest):
        answer(_GATE_BAD_MSG)
        return {"ok": False, "reason": "bad_token"}
    if str(row["cmd"]) != want:
        answer(_GATE_BAD_MSG)
        return {"ok": False, "reason": "bad_token"}
    if str(row["status"]) != "pending":
        answer(_GATE_CLOSED_MSG)
        return {"ok": False, "reason": "closed"}
    if int(row["expires_ms"]) <= int(now_ms):
        _expire_setting_row(conn, row_id, now_ms)
        answer("รายการหมดอายุแล้ว — ส่งคำสั่งใหม่")
        if mid is not None:
            edit(int(mid), card_text, reply_markup={"inline_keyboard": []})
        return {"ok": False, "reason": "expired"}
    if not confirming:
        if not _cancel_setting_row(conn, row_id, digest, now_ms):
            answer(_GATE_CLOSED_MSG)
            return {"ok": False, "reason": "closed"}
        answer()
        if mid is not None:
            edit(int(mid), "ยกเลิกแล้ว", reply_markup={"inline_keyboard": []})
        return {"ok": True, "cmd": f"{want}_cancel"}
    # Before the fee path's transfer guard and account read, and before the limit claim.
    expected_epoch_id = _latest_epoch_id(conn)
    if _command_before_cutover(conn, int(row["created_ms"])):
        return _refuse_stale_command(answer, edit, mid)
    parsed = parse_partner_command(str(row["cmd_text"] or ""))
    if not isinstance(parsed, dict) or parsed.get("error") or parsed.get("cmd") != want:
        answer(_GATE_BAD_MSG)
        return {"ok": False, "reason": "bad_token"}
    if want == "limits":
        result = ps.commit_limit_change(
            conn,
            row_id=row_id,
            token_hash=digest,
            now_ms=now_ms,
            kind=str(parsed["kind"]),
            new_value=str(parsed["value"]),
            expected_epoch_id=expected_epoch_id,
        )
        if not result.get("ok"):
            reason = str(result.get("reason") or "")
            if reason == "closed":
                answer(_GATE_CLOSED_MSG)
            elif reason == "stale_epoch":
                answer(thai_reason("stale_epoch"))
            else:
                answer("ทำไม่สำเร็จ — ยังไม่บันทึกอะไร")
            return result
        answer()
        if mid is not None:
            edit(
                int(mid),
                f"บันทึกแล้ว {result['old_value']} → {result['new_value']}",
                reply_markup={"inline_keyboard": []},
            )
        return {"ok": True, "cmd": "limits"}
    due_total = ps.payouts_due_total(conn)
    if due_total > 0:
        answer(f"มียอดค้างจ่าย {fmt_usdt(due_total)} — โอน USDT ออกแล้วกด 📤 ก่อน (p due)")
        return {"ok": False, "reason": "payout_due"}
    client = _resolve_client(futures)
    guard_result, guard_text = _transfer_guard(conn, client, now_ms=now_ms, req={"kind": "convert"})
    if _blocks_on_unrecorded(guard_result):
        answer(_UNRECORDED_MSG)
        text = _merge_guard_text(card_text, guard_text)
        kept = _setting_markup("pa:sy", "pa:sn", row_id, match.group(2))
        edited_ok = False
        if mid is not None:
            edited_ok = bool(edit(int(mid), text, reply_markup=kept))
        if mid is None or not edited_ok:
            send(text, reply_markup=kept)
        return {"ok": False, "reason": "unrecorded_transfer"}
    av = _read_v(client, now_ms=now_ms)
    if isinstance(av, AccountValueError):
        answer(thai_reason(av.reason, detail=av.detail))
        return {"ok": False, "reason": av.reason}
    partner_id: str | None = None
    if parsed.get("mode") == "partner":
        found = _find_partner_by_name(conn, str(parsed["name"]))
        if found is None:
            answer(thai_reason("not_found"))
            return {"ok": False, "reason": "not_found"}
        partner_id = str(found["id"])
    result = ps.commit_fee_change(
        conn,
        row_id=row_id,
        token_hash=digest,
        account_value=av.value,
        now_ms=now_ms,
        mode=str(parsed["mode"]),
        partner_id=partner_id,
        new_bps=parsed.get("bps"),
        expected_epoch_id=expected_epoch_id,
    )
    if not result.get("ok"):
        if result.get("reason") == "closed":
            answer(_GATE_CLOSED_MSG)
        else:
            answer(thai_reason(str(result.get("reason") or "")))
        return result
    _notify_fee_change(conn, send, list(result.get("notices") or []))
    answer()
    if mid is not None:
        edit(int(mid), "บันทึกส่วนแบ่งแล้ว", reply_markup={"inline_keyboard": []})
    return {"ok": True, "cmd": "fee"}


def handle_partner_callback(
    conn: sqlite3.Connection,
    data: str,
    *,
    callback: dict[str, Any],
    send: Any,
    answer: Any,
    edit: Any,
    futures: Any = None,
    now_ms: int,
) -> dict[str, Any]:
    with bind_partner_conn(conn):
        return _handle_partner_callback(
            conn,
            data,
            callback=callback,
            send=send,
            answer=answer,
            edit=edit,
            futures=futures,
            now_ms=now_ms,
        )


def _handle_partner_callback(
    conn: sqlite3.Connection,
    data: str,
    *,
    callback: dict[str, Any],
    send: Any,
    answer: Any,
    edit: Any,
    futures: Any = None,
    now_ms: int,
) -> dict[str, Any]:
    answered = False

    def _answer(text: str | None = None) -> None:
        nonlocal answered
        if not answered:
            answer(str(callback.get("id") or ""), text=text)
            answered = True

    try:
        raw_msg = callback.get("message")
        msg: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else {}
        raw_chat = msg.get("chat")
        chat: dict[str, Any] = raw_chat if isinstance(raw_chat, dict) else {}
        raw_from = callback.get("from")
        from_user: dict[str, Any] = raw_from if isinstance(raw_from, dict) else {}
        if not is_admin_private(chat, from_user):
            _answer(_GATE_MSG)
            return {"ok": False, "refused": "not_private"}

        mid = msg.get("message_id")
        if data.startswith(("pa:sy:", "pa:sn:", "pa:ly:", "pa:ln:")):
            return _handle_setting_callback(
                conn,
                data,
                send=send,
                edit=edit,
                answer=_answer,
                futures=futures,
                now_ms=int(now_ms),
                mid=mid,
                card_text=str(msg.get("text") or ""),
            )
        if data.startswith("pa:wy:") or data.startswith("pa:wn:"):
            return _handle_web_gate_callback(
                conn,
                data,
                send=send,
                edit=edit,
                answer=_answer,
                futures=futures,
                now_ms=int(now_ms),
                mid=mid,
            )
        if data.startswith("pa:wa:") or data.startswith("pa:wr:"):
            from jarvise_assist import partner_web_auth as web_auth

            pid = data.split(":", 2)[-1].strip()
            want = web_auth.APPROVAL_APPROVED if data.startswith("pa:wa:") else web_auth.APPROVAL_REJECTED
            result = web_auth.set_approval_status(
                conn,
                pid,
                want,
                now_ms=int(now_ms),
                expected=web_auth.APPROVAL_PENDING,
            )
            if not result.get("ok"):
                reason = result.get("reason")
                if reason == "status_changed":
                    _answer("รายการนี้ตัดสินแล้ว")
                    if mid is not None:
                        partner = ps.get_partner(conn, pid)
                        name = str(partner["name"]) if partner is not None else pid
                        current_raw = str(result.get("approval_status") or "")
                        current = _APPROVAL_STATUS_TH.get(current_raw, current_raw)
                        edit(
                            int(mid),
                            f"รายการนี้ตัดสินแล้ว\n{name}\nid {pid}\nสถานะ {current}",
                            reply_markup={"inline_keyboard": []},
                        )
                    return {
                        "ok": False,
                        "reason": "status_changed",
                        "approval_status": result.get("approval_status"),
                    }
                _answer("ไม่พบบัญชีเว็บ")
                return {"ok": False, "reason": reason}
            partner = ps.get_partner(conn, pid)
            name = str(partner["name"]) if partner is not None else pid
            label = "อนุมัติแล้ว" if want == web_auth.APPROVAL_APPROVED else "ปฏิเสธแล้ว"
            _answer(label)
            if mid is not None:
                edit(
                    int(mid),
                    f"{'✅' if want == web_auth.APPROVAL_APPROVED else '✖️'} {label}\n{name}\nid {pid}",
                    reply_markup={"inline_keyboard": []},
                )
            return {"ok": True, "cmd": "web_approval", "approval_status": want}

        # Reject legacy pa:oy:d:tran:ts:micro / pa:on:d:tran shapes (no booking).
        if data.startswith("pa:oy:") and _OWNER_CONFIRM_RE.match(data) is None:
            _answer(_OWNER_STALE_MSG)
            return {"ok": False, "reason": "stale_confirm"}
        if data.startswith("pa:on:") and _OWNER_CANCEL_RE.match(data) is None:
            _answer(_OWNER_STALE_MSG)
            return {"ok": False, "reason": "stale_confirm"}
        owner_cancel = _OWNER_CANCEL_RE.match(data)
        if owner_cancel is not None:
            from jarvise_assist.partner_json_store import owner_preview_path_for, revoke_owner_preview

            preview_path = owner_preview_path_for(conn)
            if preview_path is not None:
                revoke_owner_preview(preview_path, owner_cancel.group(1), now_ms=int(now_ms))
            _answer()
            if mid is not None:
                edit(int(mid), "ยกเลิกแล้ว", reply_markup={"inline_keyboard": []})
            return {"ok": True, "cmd": "owner_cancel"}
        owner_confirm = _OWNER_CONFIRM_RE.match(data)
        if owner_confirm is not None:
            from jarvise_assist.partner_json_store import (
                consume_owner_preview,
                owner_preview_path_for,
                restore_owner_preview,
            )

            preview_path = owner_preview_path_for(conn)
            token = owner_confirm.group(1)
            preview = (
                consume_owner_preview(preview_path, token, now_ms=int(now_ms))
                if preview_path is not None
                else None
            )
            if preview is None:
                # Missing/expired, or forged old-style pa:oy:d:tran:ts:micro (no match).
                _answer(_OWNER_STALE_MSG)
                return {"ok": False, "reason": "stale_confirm"}
            side = str(preview["side"])
            tran_id = str(preview["tran_id"])
            preview_micro = int(preview["amount_micro"])

            def _restore() -> None:
                if preview_path is not None:
                    restore_owner_preview(preview_path, preview, now_ms=int(now_ms))

            if preview.get("replay") or _owner_already_recorded(conn, side=side, tran_id=tran_id):
                if _owner_already_recorded(conn, side=side, tran_id=tran_id):
                    _answer("บันทึกแล้ว")
                    if mid is not None:
                        edit(int(mid), "บันทึกแล้ว", reply_markup={"inline_keyboard": []})
                    return {"ok": True, "cmd": "owner_confirm", "reason": "already_recorded"}
                _answer(_OWNER_STALE_MSG)
                return {"ok": False, "reason": "stale_confirm"}
            from jarvise_assist.partner_audit import guard_check

            client = _resolve_client(futures)
            try:
                guard = guard_check(conn, client, now_ms=int(now_ms))
            except Exception:
                _admin_guard_seen()
                _restore()
                raise
            _admin_guard_seen()
            if guard.status != "ok":
                _restore()
                _answer("อ่านรายการโอนไม่ได้ตอนนี้")
                return {"ok": False, "reason": guard.status}
            code = "transfer_in_unrecorded" if side == "dep" else "transfer_out_unrecorded"
            finding = None
            for f in guard.findings:
                if str(f.code) != code:
                    continue
                fp = str(f.fingerprint or "")
                if fp.rsplit(":", 1)[-1] == tran_id:
                    finding = f
                    break
            if finding is None:
                _restore()
                _answer("ไม่พบเงินโอนที่ยังไม่บันทึก")
                return {"ok": False, "reason": "no_match"}
            amount = ps.normalize_owner_amount(Decimal(finding.amount))
            if ps.owner_amount_refusal(amount) is not None:
                _restore()
                _answer(thai_reason("bad_amount"))
                return {"ok": False, "reason": "bad_amount"}
            if ps.usdt_to_micro(amount) != preview_micro:
                _restore()
                _answer("จำนวนไม่ตรงกับที่ตรวจแล้ว — พิมพ์คำสั่งใหม่")
                return {"ok": False, "reason": "amount_mismatch"}
            refuse = _owner_safety_refuse(
                conn,
                client,
                finding=finding,
                findings=list(guard.findings),
                now_ms=now_ms,
            )
            if refuse is not None:
                _restore()
                _answer(refuse)
                return {"ok": False, "reason": "unsafe"}
            av = _read_v(client, now_ms=now_ms)
            if isinstance(av, AccountValueError):
                _restore()
                _answer(thai_reason(av.reason, detail=av.detail))
                return {"ok": False, "reason": av.reason}
            if int(av.open_positions) > 0:
                _restore()
                _answer(_OWNER_OPEN_POS_MSG)
                return {"ok": False, "reason": "unsafe"}
            note = _owner_note(tran_id)
            eid = _owner_event_id(tran_id)
            if side == "dep":
                result = ps.apply_owner_deposit(
                    conn,
                    amount=amount,
                    account_value=av.value,
                    now_ms=now_ms,
                    effective_at_ms=int(finding.time_ms),
                    note=note,
                    event_id=eid,
                )
            else:
                result = ps.apply_owner_redeem(
                    conn,
                    amount=amount,
                    account_value=av.value,
                    now_ms=now_ms,
                    effective_at_ms=int(finding.time_ms),
                    note=note,
                    event_id=eid,
                )
            if result.get("reason") == "already_recorded":
                # Do not restore — booking already exists for this tranId.
                _answer("บันทึกแล้ว")
                if mid is not None:
                    edit(int(mid), "บันทึกแล้ว", reply_markup={"inline_keyboard": []})
                return {"ok": True, "cmd": "owner_confirm", "reason": "already_recorded"}
            if not result.get("ok"):
                _restore()
                reason = str(result.get("reason") or "")
                _answer(thai_reason(reason))
                return {"ok": False, "reason": reason}
            from jarvise_assist import partner_unrecorded as pu

            pu.remove_booked_tran(conn, tran_id)
            _answer()
            if side == "dep":
                body = (
                    f"✅ บันทึกเงินเข้าเจ้าของแล้ว\n"
                    f"tranId {tran_id} · {fmt_usdt(amount)} USDT\n"
                    f"หน่วยเพิ่ม {fmt_units(Decimal(result.get('units_issued') or 0))} · "
                    f"ทุนหลัง {fmt_usdt(Decimal(result.get('cost_after') or 0))}"
                )
            else:
                body = (
                    f"✅ บันทึกเงินออกเจ้าของแล้ว\n"
                    f"tranId {tran_id} · {fmt_usdt(amount)} USDT\n"
                    f"หน่วยลด {fmt_units(Decimal(result.get('burned_units') or 0))} · "
                    f"ทุนหลัง {fmt_usdt(Decimal(result.get('cost_after') or 0))}"
                )
            if mid is not None:
                edit(int(mid), body, reply_markup={"inline_keyboard": []})
            return {"ok": True, "cmd": "owner_confirm", "tran_id": tran_id, "side": side}

        if data == "pa:in":
            _answer()
            if mid is not None:
                edit(int(mid), "ยกเลิกแล้ว", reply_markup={"inline_keyboard": []})
            return {"ok": True, "cmd": "init_cancel"}

        if data == "pa:iy":
            if _has_events(conn):
                _answer("ตั้งต้นไปแล้ว")
                if mid is not None:
                    edit(int(mid), str(msg.get("text") or "ตั้งต้นไปแล้ว"), reply_markup={"inline_keyboard": []})
                return {"ok": False, "reason": "already_init"}
            av = _read_v(futures, now_ms=now_ms)
            if isinstance(av, AccountValueError):
                _answer(thai_reason(av.reason, detail=av.detail))
                return {"ok": False, "reason": av.reason}
            admin = ps.admin_partner(conn)
            if admin is not None and ps.units_from_e8(int(admin["units_e8"])) == 0:
                admin_id = str(admin["id"])
            else:
                created = ps.create_partner(conn, name="admin", is_admin=True, now_ms=now_ms)
                if not created.get("ok"):
                    reason = str(created.get("reason") or "")
                    _answer(thai_reason(reason))
                    return {"ok": False, "reason": reason}
                admin_id = str(created["partner_id"])
            result = ps.apply_deposit(conn, admin_id, av.value, av.value, now_ms)
            if not result.get("ok"):
                _answer(thai_reason(str(result.get("reason") or "")))
                return {"ok": False, "reason": result.get("reason")}
            _answer()
            body = (
                f"✅ ตั้งต้นแล้ว\n"
                f"หน่วย {fmt_units(Decimal(result.get('units_issued') or av.value))} · "
                f"ทุน {fmt_usdt(Decimal(result.get('cost_after') or av.value))}\n"
                f"NAV 1.000000"
            )
            if mid is not None:
                edit(int(mid), body, reply_markup={"inline_keyboard": []})
            return {"ok": True, "cmd": "init"}

        if data.startswith("pa:dn:"):
            rid = data[len("pa:dn:") :]
            if not _REQ_ID_RE.match(rid):
                _answer("รายการนี้ปิดไปแล้ว")
                return {"ok": False, "reason": "bad_id"}
            req = conn.execute("SELECT * FROM partner_request WHERE id = ?", (rid,)).fetchone()
            if req is None:
                _answer("รายการนี้ปิดไปแล้ว")
                return {"ok": False, "reason": "request_not_pending"}
            status = str(req["status"])
            expired = status == "expired" or (status == "pending" and int(req["expires_at_ms"]) <= now_ms)
            if expired:
                _answer("รายการหมดอายุแล้ว — ส่ง p dep ใหม่")
                if mid is not None:
                    edit(int(mid), str(msg.get("text") or ""), reply_markup={"inline_keyboard": []})
                return {"ok": False, "reason": "expired"}
            if status != "pending":
                _answer("รายการนี้ปิดไปแล้ว")
                if mid is not None:
                    body, markup = _settled_view(conn, rid)
                    edit(int(mid), body, reply_markup=markup)
                return {"ok": False, "reason": "request_not_pending"}
            if str(req["kind"]) != "deposit":
                _answer("ไม่ใช่รายการฝาก")
                return {"ok": False, "reason": "not_deposit"}
            amount = ps.usdt_from_micro(int(req["quote_gross_micro"] or 0))
            partner = ps.get_partner(conn, str(req["partner_id"]))
            rejected = ps.reject_request(conn, rid, now_ms)
            if rejected.get("ok"):
                _answer()
                if mid is not None:
                    edit(int(mid), "ยกเลิกแล้ว", reply_markup={"inline_keyboard": []})
                if partner is not None:
                    send_to_partner(
                        send,
                        partner,
                        f"✖️ แอดมินยกเลิกรายการฝาก {fmt_usdt(amount)} USDT",
                    )
                return {"ok": True, "cmd": "dep_cancel"}
            _answer("รายการนี้ปิดไปแล้ว")
            if mid is not None:
                body, markup = _settled_view(conn, rid)
                edit(int(mid), body, reply_markup=markup)
            return {"ok": False, "reason": "request_not_pending"}

        if data.startswith("pa:dy:") or data.startswith("pa:df:"):
            force = data.startswith("pa:df:")
            ts_s: int | None = None
            if force:
                m = _GUARD_FORCE_RE.match(data[len("pa:df:") :])
                if m is None:
                    _answer("รายการนี้ปิดไปแล้ว")
                    return {"ok": False, "reason": "bad_id"}
                rid = m.group(1)
                ts_s = int(m.group(2))
            else:
                rid = data[len("pa:dy:") :]
                if not _REQ_ID_RE.match(rid):
                    _answer("รายการนี้ปิดไปแล้ว")
                    return {"ok": False, "reason": "bad_id"}
            req = conn.execute("SELECT * FROM partner_request WHERE id = ?", (rid,)).fetchone()
            if req is None:
                _answer("รายการนี้ปิดไปแล้ว")
                return {"ok": False, "reason": "request_not_pending"}
            status = str(req["status"])
            expired = status == "expired" or (status == "pending" and int(req["expires_at_ms"]) <= now_ms)
            if expired:
                _answer("รายการหมดอายุแล้ว — ส่ง p dep ใหม่")
                if mid is not None:
                    edit(int(mid), str(msg.get("text") or ""), reply_markup={"inline_keyboard": []})
                return {"ok": False, "reason": "expired"}
            if status != "pending":
                _answer("รายการนี้ปิดไปแล้ว")
                if mid is not None:
                    body, markup = _settled_view(conn, rid)
                    edit(int(mid), body, reply_markup=markup)
                return {"ok": False, "reason": "request_not_pending"}
            if str(req["kind"]) != "deposit":
                _answer("ไม่ใช่รายการฝาก")
                return {"ok": False, "reason": "not_deposit"}
            dep_partner = ps.get_partner(conn, str(req["partner_id"]))
            if dep_partner is not None and ps.deposit_kyc_required(conn, dep_partner):
                _answer("ยังไม่มีข้อมูลรับเงิน")
                send(_kyc_set_hint(str(dep_partner["name"])))
                return {"ok": False, "reason": "kyc_required"}
            due_total = ps.payouts_due_total(conn)
            if due_total > 0:
                _answer(f"มียอดค้างจ่าย {fmt_usdt(due_total)} — โอน USDT ออกแล้วกด 📤 ก่อน (p due)")
                return {"ok": False, "reason": "payout_due"}

            client = _resolve_client(futures)
            guard_suffix = ""
            # Always run the guard for deposit so unrecorded / this_deposit_* /
            # fetch failures cannot be force-confirmed (including forged pa:df:).
            guard_result, guard_text = _transfer_guard(conn, client, now_ms=now_ms, req=req)
            block_reason = _blocks_on_deposit(guard_result)
            if block_reason is not None:
                refuse_msg = _UNRECORDED_MSG if block_reason == "unrecorded_transfer" else _DEPOSIT_BLOCK_MSG
                _answer(refuse_msg)
                text = _merge_guard_text(str(msg.get("text") or ""), guard_text)
                dep_refuse: dict[str, Any] = {
                    "inline_keyboard": [[{"text": "✖️ ยกเลิก", "callback_data": f"pa:dn:{rid}"}]]
                }
                edited_ok = False
                if mid is not None:
                    edited_ok = bool(edit(int(mid), text, reply_markup=dep_refuse))
                if mid is None or not edited_ok:
                    send(text, reply_markup=dep_refuse)
                return {"ok": False, "reason": block_reason}
            if _should_run_guard(force=force, ts_s=ts_s, now_ms=now_ms):
                if guard_result.warn:
                    _answer("มีเรื่องยอดโอน — อ่านบนการ์ดก่อนยืนยัน")
                    text = _merge_guard_text(str(msg.get("text") or ""), guard_text)
                    buttons = _guard_deposit_buttons(rid, int(now_ms) // 1000)
                    edited_ok = False
                    if mid is not None:
                        edited_ok = bool(edit(int(mid), text, reply_markup=buttons))
                    if mid is None or not edited_ok:
                        send(text, reply_markup=buttons)
                    return {"ok": False, "reason": "guard_warn"}
                guard_suffix = _guard_ok_suffix(guard_result)
            else:
                guard_suffix = "\n⚠️ ยืนยันทั้งที่มีคำเตือนยอดโอน"
                logger.info("partner guard force-confirm id=%s kind=deposit", rid)

            av = _read_v(client, now_ms=now_ms)
            if isinstance(av, AccountValueError):
                _answer(thai_reason(av.reason, detail=av.detail))
                return {"ok": False, "reason": av.reason}
            amount = ps.usdt_from_micro(int(req["quote_gross_micro"] or 0))
            result = ps.confirm_request(conn, rid, av.value, now_ms, amount_received=amount)
            if result.get("ok"):
                _answer()
                body = (
                    f"✅ บันทึกฝากแล้ว\n"
                    f"จำนวน {fmt_usdt(amount)} · หน่วย {fmt_units(Decimal(result.get('units_issued') or 0))}\n"
                    f"NAV ก่อนฝาก {fmt_nav(Decimal(result.get('nav_pre') or 0))} · "
                    f"ทุนหลัง {fmt_usdt(Decimal(result.get('cost_after') or 0))}"
                )
                body += guard_suffix
                if mid is not None:
                    edit(int(mid), body, reply_markup={"inline_keyboard": []})
                partner = ps.get_partner(conn, str(req["partner_id"]))
                if partner is not None:
                    send_to_partner(
                        send,
                        partner,
                        f"✅ บันทึกเงินฝาก {fmt_usdt(amount)} USDT แล้ว · "
                        f"ทุนรวม {fmt_usdt(Decimal(result.get('cost_after') or 0))} USDT",
                    )
                return {"ok": True, "cmd": "dep_confirm"}
            reason = str(result.get("reason") or "")
            if reason == "request_not_pending":
                _answer("รายการนี้ปิดไปแล้ว")
                if mid is not None:
                    body, markup = _settled_view(conn, rid)
                    edit(int(mid), body, reply_markup=markup)
                return {"ok": False, "reason": reason}
            _answer(thai_reason(reason))
            return {"ok": False, "reason": reason}

        if data.startswith("pa:ry:") or data.startswith("pa:rf:"):
            force = data.startswith("pa:rf:")
            force_ts: int | None = None
            if force:
                m = _GUARD_FORCE_RE.match(data[len("pa:rf:") :])
                if m is None:
                    _answer("รายการนี้ปิดไปแล้ว")
                    return {"ok": False, "reason": "bad_id"}
                rid = m.group(1)
                force_ts = int(m.group(2))
            else:
                rid = data[len("pa:ry:") :]
                if not _REQ_ID_RE.match(rid):
                    _answer("รายการนี้ปิดไปแล้ว")
                    return {"ok": False, "reason": "bad_id"}
            req = conn.execute("SELECT * FROM partner_request WHERE id = ?", (rid,)).fetchone()
            if req is None:
                _answer("รายการนี้ปิดไปแล้ว")
                return {"ok": False, "reason": "request_not_pending"}
            kind = str(req["kind"])
            if kind not in ("convert", "withdraw_profit", "close"):
                _answer("ไม่ใช่คำขอนี้")
                return {"ok": False, "reason": "not_this_kind"}
            status = str(req["status"])
            expired = status == "expired" or (status == "pending" and int(req["expires_at_ms"]) <= now_ms)
            if expired:
                _answer("รายการหมดอายุแล้ว")
                if mid is not None:
                    edit(int(mid), str(msg.get("text") or ""), reply_markup={"inline_keyboard": []})
                return {"ok": False, "reason": "expired"}
            if status != "pending":
                _answer("รายการนี้ปิดไปแล้ว")
                if mid is not None:
                    body, markup = _settled_view(conn, rid)
                    edit(int(mid), body, reply_markup=markup)
                return {"ok": False, "reason": "request_not_pending"}
            due_total = ps.payouts_due_total(conn)
            if due_total > 0:
                _answer(f"มียอดค้างจ่าย {fmt_usdt(due_total)} — โอน USDT ออกแล้วกด 📤 ก่อน (p due)")
                return {"ok": False, "reason": "payout_due"}

            client = _resolve_client(futures)
            guard_suffix = ""
            # Always run the guard for cv/wd/close so unrecorded transfers and
            # fetch failures cannot be force-confirmed (including forged pa:rf:).
            guard_result, guard_text = _transfer_guard(conn, client, now_ms=now_ms, req=req)
            if _blocks_on_unrecorded(guard_result):
                _answer(_UNRECORDED_MSG)
                text = _merge_guard_text(str(msg.get("text") or ""), guard_text)
                # No force button — owner must book with p owner first.
                refuse_markup: dict[str, Any] = {
                    "inline_keyboard": [[{"text": "✖️ ปฏิเสธ", "callback_data": f"pa:rn:{rid}"}]]
                }
                edited_ok = False
                if mid is not None:
                    edited_ok = bool(edit(int(mid), text, reply_markup=refuse_markup))
                if mid is None or not edited_ok:
                    send(text, reply_markup=refuse_markup)
                return {"ok": False, "reason": "unrecorded_transfer"}
            if _should_run_guard(force=force, ts_s=force_ts, now_ms=now_ms):
                if guard_result.warn:
                    _answer("มีเรื่องยอดโอน — อ่านบนการ์ดก่อนยืนยัน")
                    text = _merge_guard_text(str(msg.get("text") or ""), guard_text)
                    warn_markup = _guard_request_buttons(rid, int(now_ms) // 1000)
                    edited_ok = False
                    if mid is not None:
                        edited_ok = bool(edit(int(mid), text, reply_markup=warn_markup))
                    if mid is None or not edited_ok:
                        send(text, reply_markup=warn_markup)
                    return {"ok": False, "reason": "guard_warn"}
                guard_suffix = _guard_ok_suffix(guard_result)
            else:
                guard_suffix = "\n⚠️ ยืนยันทั้งที่มีคำเตือนยอดโอน"
                logger.info("partner guard force-confirm id=%s kind=%s", rid, kind)

            av = _read_v(client, now_ms=now_ms)
            if isinstance(av, AccountValueError):
                _answer(thai_reason(av.reason, detail=av.detail))
                return {"ok": False, "reason": av.reason}
            result = ps.confirm_request(conn, rid, av.value, now_ms)
            partner = ps.get_partner(conn, str(req["partner_id"]))
            pname = str(partner["name"]) if partner is not None else "?"
            if result.get("ok"):
                fee = Decimal(result.get("fee") or 0)
                cash = Decimal(result.get("cash") or 0)
                cost_after = Decimal(result.get("cost_after") or 0)
                _answer()
                if kind == "convert":
                    body = (
                        f"✅ ทบกำไร {pname} แล้ว · ค่าธรรมเนียม {fmt_usdt(fee)} · ทุนใหม่ {fmt_usdt(cost_after)}"
                    )
                    body += guard_suffix
                    if mid is not None:
                        edit(int(mid), body, reply_markup={"inline_keyboard": []})
                    if partner is not None:
                        send_to_partner(
                            send,
                            partner,
                            f"✅ ทบกำไรแล้ว · ค่าธรรมเนียม {fmt_usdt(fee)} · ทุนใหม่ {fmt_usdt(cost_after)} USDT",
                        )
                elif cash > 0:
                    saved = conn.execute(
                        "SELECT payout_kyc_id FROM partner_request WHERE id = ?",
                        (rid,),
                    ).fetchone()
                    kyc_id = None if saved is None else saved["payout_kyc_id"]
                    account = pk.payout_account_line(
                        conn,
                        partner_id=str(req["partner_id"]),
                        payout_kyc_id=kyc_id,
                        partner_name=pname,
                    )
                    body = (
                        f"✅ ยืนยันแล้ว · ค้างจ่าย {fmt_usdt(cash)} USDT ให้ {pname}\n"
                        f"โอน USDT ออกจาก futures wallet แล้วกด 📤\n"
                        f"{account}"
                    )
                    body += guard_suffix
                    if mid is not None:
                        edit(int(mid), body, reply_markup=_paid_button(rid))
                    if partner is not None:
                        if kind == "withdraw_profit":
                            send_to_partner(
                                send,
                                partner,
                                f"✅ แอดมินยืนยันถอนกำไร {fmt_usdt(cash)} USDT "
                                f"(ค่าธรรมเนียม {fmt_usdt(fee)}) · รอโอน",
                            )
                        else:
                            send_to_partner(
                                send,
                                partner,
                                _closing_note(conn, str(partner["id"]), cash=cash, fee=fee),
                            )
                else:
                    # close with cash 0: tell the partner first, then unbind only
                    # when that send succeeded and this partner has nothing due.
                    body = f"✅ ยืนยันแล้ว · ปิด {pname} แล้ว (ไม่มีเงินออก)"
                    body += guard_suffix
                    warnings = []
                    if partner is not None:
                        note = _closing_note(conn, str(partner["id"]), cash=cash, fee=fee)
                        if not _due_for(conn, str(partner["id"])):
                            note += "\nปิดพอร์ตเรียบร้อย บอทจะไม่แสดงยอดอีก"
                        warnings = _release_closed_binding(conn, partner, send=send, note=note, now_ms=now_ms)
                        body = _append_warnings(body, warnings)
                    _show_admin(body, warnings, mid=mid, edit=edit, send=send)
                return {"ok": True, "cmd": "confirm", "kind": kind}
            reason = str(result.get("reason") or "")
            if reason in ("no_profit", "below_min"):
                _answer()
                if mid is not None:
                    edit(
                        int(mid),
                        "ยกเลิกอัตโนมัติ — ไม่มีกำไรแล้ว ณ ตอนยืนยัน",
                        reply_markup={"inline_keyboard": []},
                    )
                if partner is not None:
                    send_to_partner(
                        send,
                        partner,
                        f"คำขอ{kind_th(kind)}ถูกยกเลิก — ไม่มีกำไร ณ ตอนแอดมินยืนยัน",
                    )
                return {"ok": False, "reason": reason}
            if reason == "deposit_pending":
                _answer("มีรายการฝากค้างอยู่ — บันทึกหรือยกเลิกก่อน")
                return {"ok": False, "reason": reason}
            if reason == "request_not_pending":
                _answer("รายการนี้ปิดไปแล้ว")
                if mid is not None:
                    body, markup = _settled_view(conn, rid)
                    edit(int(mid), body, reply_markup=markup)
                return {"ok": False, "reason": reason}
            _answer(thai_reason(reason))
            return {"ok": False, "reason": reason}

        if data.startswith("pa:rn:"):
            rid = data[len("pa:rn:") :]
            if not _REQ_ID_RE.match(rid):
                _answer("รายการนี้ปิดไปแล้ว")
                return {"ok": False, "reason": "bad_id"}
            req = conn.execute("SELECT * FROM partner_request WHERE id = ?", (rid,)).fetchone()
            if req is None:
                _answer("รายการนี้ปิดไปแล้ว")
                return {"ok": False, "reason": "request_not_pending"}
            kind = str(req["kind"])
            if kind not in ("convert", "withdraw_profit", "close"):
                _answer("ไม่ใช่คำขอนี้")
                return {"ok": False, "reason": "not_this_kind"}
            partner = ps.get_partner(conn, str(req["partner_id"]))
            rejected = ps.reject_request(conn, rid, now_ms)
            if rejected.get("ok"):
                _answer()
                if mid is not None:
                    edit(int(mid), "ปฏิเสธแล้ว", reply_markup={"inline_keyboard": []})
                if partner is not None:
                    send_to_partner(send, partner, f"✖️ แอดมินปฏิเสธคำขอ{kind_th(kind)}")
                return {"ok": True, "cmd": "reject"}
            _answer("รายการนี้ปิดไปแล้ว")
            if mid is not None:
                body, markup = _settled_view(conn, rid)
                edit(int(mid), body, reply_markup=markup)
            return {"ok": False, "reason": "request_not_pending"}

        if data.startswith("pa:pd:"):
            rid = data[len("pa:pd:") :]
            if not _REQ_ID_RE.match(rid):
                _answer("รายการนี้ปิดไปแล้ว")
                return {"ok": False, "reason": "bad_id"}
            req = conn.execute("SELECT * FROM partner_request WHERE id = ?", (rid,)).fetchone()
            paid = ps.mark_paid(conn, rid, now_ms)
            if paid.get("ok"):
                partner = ps.get_partner(conn, str(req["partner_id"])) if req is not None else None
                _answer()
                note = thb.step1_partner(conn, rid)
                card_warnings: list[str] = []
                if partner is not None and thb.step1_releases(conn, rid):
                    facts = _close_fact_lines(conn, str(partner["id"]))
                    if facts:
                        note += "\n" + "\n".join(facts)
                    note += "\nปิดพอร์ตเรียบร้อย บอทจะไม่แสดงยอดอีก"
                    release_warnings = _release_closed_binding(
                        conn, partner, send=send, note=note, now_ms=now_ms
                    )
                    card_warnings.extend(release_warnings)
                elif partner is not None:
                    sent = send_to_partner(send, partner, note, conn=conn)
                    if partner_send_failed(sent) and partner["telegram_user_id"] is not None:
                        card_warnings.append("⚠️ แจ้งพาร์ทเนอร์ไม่สำเร็จ")
                body = thb.step1_admin(conn, rid)
                if card_warnings:
                    body += "\n" + "\n".join(card_warnings)
                _show_admin(body, card_warnings, mid=mid, edit=edit, send=send)
                return {"ok": True, "cmd": "paid"}
            _answer("รายการนี้ปิดไปแล้ว")
            if mid is not None:
                body, markup = _settled_view(conn, rid)
                edit(int(mid), body, reply_markup=markup)
            return {"ok": False, "reason": "not_due"}

        if data.startswith(("pa:fy:", "pa:fn:", "pa:fs:", "pa:fc:")):
            return thb.confirm_callback(
                conn,
                data,
                now_ms=now_ms,
                entered_by=_fx_callback_entered_by(conn, data),
                answer=_answer,
                edit=edit,
                send=send,
                notify=lambda partner, text: send_to_partner(send, partner, text, conn=conn),
                release=_release_closed_binding,
                close_facts=_close_fact_lines,
                mid=mid,
            )

        _answer()
        return {"ok": False, "reason": "unknown"}
    except Exception:  # noqa: BLE001
        logger.exception("partner_admin callback failed")
        try:
            _answer(_FAIL_MSG)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "reason": "exception"}
