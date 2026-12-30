"""Quick dry-run entry: ``qe:`` callbacks and ``q bot`` toggle.

Read-only account GETs and public mainnet prices only. No signed writer, no
``insert_exec_intent``, no ``build_trade_client``, and no ``execute.py`` entry
path. ``listen.py`` calls this module after the owner-chat gate.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import uuid
from collections.abc import Callable
from decimal import ROUND_DOWN, ROUND_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

from jarvise_assist.futures import FAPI_BASE, SymbolFilters
from jarvise_assist.messages import _fmt_price_tick, fmt_qty
from jarvise_assist.quick_card import build_quick_card
from jarvise_assist.quick_config import get_quick_config
from jarvise_assist.quick_execute import (
    build_bot_plan,
    snapshot_cfg,
    symbol_in_quick_exec_universe,
)
from jarvise_assist.quick_live.day_record import planned_day_unit, read_admission_equity
from jarvise_assist.quick_live.ledger import Proposal, admit_quick_entry
from jarvise_assist.quick_live.monitor import parse_guard_mode
from jarvise_assist.quick_live.paper_sim import (
    PAPER_VENUE,
    PaperAdmission,
    PaperAdmissionReader,
    PaperBracket,
    PaperClaim,
    PaperMark,
    PaperQuote,
    arm_paper_account,
    cancel_quick_preview,
    confirmed_preview,
    guard_heartbeat_health,
    margin_insufficient_detail,
    new_preview_id,
    paper_all_in_risk,
    paper_margin,
    quick_bot_enabled_allows,
    store_quick_preview,
)
from jarvise_assist.quick_live.protect_gate import assist_mode_from_env, quick_mode_from_environment
from jarvise_assist.quick_live.quote import BOOK_PATH, PREMIUM_PATH, PRICE_PATH, read_inert
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.venue_window import effective_window_state
from jarvise_ingest.http import get_json
from jarvise_risk import kill_switch_state

logger = logging.getLogger(__name__)

QE_PREFIX = "qe:"
DRY_PREFIX = "🧪 DRY-RUN (ไม้จำลอง)"
BTN_DRYRUN_ENTER = "🧪 DRY-RUN ให้บอทเข้า"
PAPER_OWNER = "paper-owner"
PAPER_LABEL = "paper-owner"
CFG_VERSION = 1
_MARK_TRIES = 5
_MARK_WAIT_S = 1.0

SendFn = Callable[..., Any]
AnswerFn = Callable[[str | None], None]
ClockMs = Callable[[], int]
Sleeper = Callable[[float], None]

_REFUSAL_TH: dict[str, str] = {
    "quick_bot_disabled": "สวิตช์บอทยังปิดอยู่ — ส่ง q bot on ก่อน",
    "paper_mode": "โหมดไม่ใช่ dryrun — ยังเข้าไม้จำลองไม่ได้",
    "paper_route": "เส้นทางกระดาษยังไม่เปิด",
    "guard": "การ์ดเฝ้ายังไม่พร้อม",
    "venue_window": "หน้าต่าง venue ยังไม่ปิด",
    "kill_switch": "คิลสวิตช์เปิดอยู่หรืออ่านไม่ได้",
    "card": "การ์ดนี้ใช้เข้าไม้จำลองไม่ได้",
    "week_loss_pause": "ระบบหลักพักจากขาดทุนรายสัปดาห์",
    "universe": "เหรียญนี้ไม่อยู่ในจักรวาลบอทเข้าไม้",
    "symbol_not_exclusive": "สัญลักษณ์นี้มีสถานะหรือคำสั่งค้างอยู่",
    "equity": "อ่านอิควิตี้ไม่ได้",
    "margin": "อ่านมาร์จิ้นไม่ได้",
    "margin_insufficient": "มาร์จิ้นไม่พอ",
    "not_armed": "บัญชียังไม่พร้อม — ส่ง q bot on",
    "preview_expired": "คำยืนยันหมดอายุแล้ว",
    "preview_cancelled": "ยกเลิกคำยืนยันแล้ว",
    "preview_missing": "ไม่พบคำยืนยันนี้",
    "preview_claimed": "ไม้นี้เปิดแล้ว",
    "preview_incomplete": "ข้อมูลคำยืนยันไม่ครบ",
    "preview_inputs": "ข้อมูลคำยืนยันไม่ครบ",
    "confirmation": "รหัสยืนยันไม่ตรง",
    "confirmation_consumed": "คำยืนยันนี้ใช้ไปแล้ว",
    "paper_mark": "อ่านราคาตลาดไม่ได้",
    "paper_mark_symbol": "ราคาตลาดไม่ตรงเหรียญ",
    "paper_mark_preconfirm": "ราคายังเป็นของก่อนกดยืนยัน",
    "paper_mark_stale": "ราคาตลาดไม่สด",
    "paper_quote_stale": "สมุดคำสั่งไม่สด",
    "paper_quote": "สมุดคำสั่งใช้ไม่ได้",
    "spread": "สเปรดกว้างเกินเกณฑ์",
    "stop_distance": "ระยะ stop ใช้ไม่ได้",
    "spread_stop": "สเปรดกว้างเมื่อเทียบกับ stop",
    "mark_last": "mark กับ last ห่างเกินเกณฑ์",
    "entry_slip": "ราคาเข้าคลาดจากแผนเกินเกณฑ์",
    "chase": "ราคาไล่เกินเกณฑ์",
    "bracket": "อ่านชั้นเลเวอเรจไม่ได้",
    "liquidation": "stop ใกล้ราคา liquidation เกินไป",
    "sla": "การ์ดเฝ้าไม่ผ่านเกณฑ์เวลา",
    "fee": "ค่าธรรมเนียมไม่ตรงค่าที่แช่ไว้",
    "fee_r": "ค่าธรรมเนียมต่อ R สูงเกินเกณฑ์",
    "paper_open_risk": "อ่านความเสี่ยงไม้จำลองที่เปิดอยู่ไม่ได้",
    "size_failed": "คำนวณขนาดไม่ได้",
    "quick_cap": "เกินเพดานความเสี่ยง quick",
    "portfolio_cap": "เกินเพดานความเสี่ยงรวม",
    "amount": "ขนาดหรือความเสี่ยงใช้ไม่ได้",
    "amount_mismatch": "ขนาดไม่ตรงแผน",
    "filters": "ขนาดไม่ผ่านขั้นต่ำของสัญญา",
    "risk_cap": "เกินเพดานความเสี่ยงต่อไม้",
    "leverage": "เลเวอเรจใช้ไม่ได้",
    "fingerprint": "ลายนิ้วมือบัญชีไม่ตรง",
    "preview_mismatch": "คำยืนยันไม่ตรงเหรียญ",
    "era": "รอบกุญแจบัญชีไม่ตรง",
    "cfg": "เวอร์ชันค่าตั้งไม่ตรง",
    "owner": "เจ้าของคำยืนยันไม่ตรง",
    "u": "หน่วยความเสี่ยงใช้ไม่ได้",
    "u_mismatch": "หน่วยความเสี่ยงไม่ตรงวันที่แช่ไว้",
    "risk_cap_u": "เพดานความเสี่ยงใช้ไม่ได้",
    "policy_invalid": "นโยบายความเสี่ยงใช้ไม่ได้ — รัน quick-account policy-check",
    "equity_unavailable": "อ่านอิควิตี้ไม่ได้",
    "unmapped_symbol": "เหรียญนี้ยังไม่ถูกจัดกลุ่มนโยบาย",
    "streak_lock": "ล็อกจากแพ้ติดกัน",
    "max_concurrent": "ครบจำนวนไม้พร้อมกันแล้ว",
    "group_cap": "เกินเพดานกลุ่มเหรียญ",
    "day_cap": "เกินเพดานขาดทุนรายวัน",
    "live_admission_unavailable": "ยังไม่เปิดรับไม้ live",
    "paper_claim_venue": "เส้นทางนี้รับได้เฉพาะไม้จำลอง",
    "clock": "นาฬิกายืนยันใช้ไม่ได้",
    "busy": "สัญลักษณ์นี้กำลังถูกใช้งาน",
    "quote_expired": "การ์ดหมดอายุ — กด 🔄 อัปเดตราคา",
    "size_mode": "เข้าไม้จำลองได้เฉพาะขนาดตาม risk",
    "not_quoted": "การ์ดนี้ยังไม่พร้อมเข้าไม้",
    "registered": "ลงทะเบียนไปแล้ว",
    "double_preview": "มีคำยืนยันของการ์ดนี้อยู่แล้ว",
    "mode_off": "โหมดไม่ใช่ dryrun — ยังเข้าไม้จำลองไม่ได้",
    "toggle_off": "สวิตช์บอทยังปิดอยู่ — ส่ง q bot on ก่อน",
    "read_failed": "อ่านข้อมูลจากตลาดไม่ได้",
    "stale_mark": "ยังไม่มีราคาหลังกดยืนยัน",
}


class FrozenEquity:
    """One wallet snapshot. Later reads return the same figures."""

    def __init__(self, wallet: Decimal, available: Decimal, unrealized: Decimal) -> None:
        self._wallet = wallet
        self._available = available
        self._unrealized = unrealized

    def usdt_wallet(self) -> tuple[Decimal, Decimal]:
        return self._wallet, self._available

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self._wallet, self._available

    def cached_unrealized_usdt(self) -> str:
        return format(self._unrealized, "f")


def dryrun_prefix(text: str) -> str:
    body = text.strip()
    if body.startswith(DRY_PREFIX):
        return body
    return f"{DRY_PREFIX} {body}" if body else DRY_PREFIX


def refusal_text(reason: str, *, detail: str = "") -> str:
    if reason == "margin_insufficient":
        required, available = _margin_amounts(detail)
        return dryrun_prefix(f"มาร์จิ้นไม่พอ ต้องใช้ {required} USDT มี {available} USDT")
    mapped = _REFUSAL_TH.get(reason)
    if mapped is None:
        mapped = f"เข้าไม้จำลองไม่ได้ ({reason})"
    return dryrun_prefix(mapped)


def _margin_amounts(detail: str) -> tuple[str, str]:
    required, sep, available = detail.partition("|")
    if sep == "" or required.strip() == "" or available.strip() == "":
        return "?", "?"
    try:
        required_amt = Decimal(required.strip()).quantize(Decimal("0.01"), rounding=ROUND_UP)
        available_amt = Decimal(available.strip()).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError):
        return "?", "?"
    return f"{required_amt:.2f}", f"{available_amt:.2f}"


def parse_q_bot(text: str) -> str | None:
    parts = (text or "").strip().split()
    if len(parts) < 2 or parts[0].lower() not in {"q", "quick"} or parts[1].lower() != "bot":
        return None
    if len(parts) == 2:
        return "status"
    if len(parts) == 3 and parts[2].lower() in {"on", "off"}:
        return parts[2].lower()
    return "status"


def dryrun_button_visible(conn: sqlite3.Connection, card: dict[str, Any]) -> bool:
    """Show the dry-run button only when mode, toggle, universe, and a plan can size."""
    if quick_mode_from_environment() != "dryrun":
        return False
    if not quick_bot_enabled_allows(conn):
        return False
    if str(card.get("size_mode") or "risk") != "risk":
        return False
    symbol = str(card.get("symbol") or "").upper()
    if not symbol or not symbol_in_quick_exec_universe(conn, symbol):
        return False
    entry = _decimal(card.get("quote_entry") if card.get("quote_entry") is not None else card.get("entry"))
    stop = _decimal(card.get("quote_stop") if card.get("quote_stop") is not None else card.get("stop"))
    if entry is None or stop is None:
        return False
    side = str(card.get("side") or "")
    if side == "long" and not (stop < entry):
        return False
    if side == "short" and not (stop > entry):
        return False
    if side not in {"long", "short"}:
        return False
    return True


def handle_q_bot_text(
    conn: sqlite3.Connection,
    text: str,
    *,
    send: SendFn,
    now_ms: int,
) -> dict[str, Any] | None:
    action = parse_q_bot(text)
    if action is None:
        return None
    if action == "on":
        return _bot_on(conn, send=send, now_ms=now_ms)
    if action == "off":
        return _bot_off(conn, send=send, now_ms=now_ms)
    send(_status_text(conn, now_ms=now_ms))
    return {"ok": True, "q_bot": "status"}


def handle_dryrun_callback(
    conn: sqlite3.Connection,
    data: str,
    *,
    futures: Any,
    send: SendFn,
    answer: AnswerFn,
    now_ms: int,
    clock_ms: ClockMs | None = None,
    sleeper: Sleeper | None = None,
    public_get: Callable[[str, dict[str, str]], Any] | None = None,
) -> dict[str, Any]:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "qe" or parts[1] not in {"p", "y", "n"} or not parts[2]:
        answer("ข้อมูลปุ่มไม่ถูกต้อง")
        send(refusal_text("card"))
        return {"ok": False, "reason": "card"}
    op, token = parts[1], parts[2]
    clock = clock_ms or (lambda: int(time.time() * 1000))
    wait = sleeper or time.sleep
    fetch = public_get or _public_get
    if op == "p":
        answer(None)
        return _preview(conn, token, futures=futures, send=send, now_ms=now_ms, fetch=fetch)
    if op == "n":
        answer(None)
        return _cancel(conn, token, send=send, now_ms=now_ms)
    answer(None)
    confirmed_at_ms = int(clock())
    return _confirm(
        conn,
        token,
        futures=futures,
        send=send,
        now_ms=now_ms,
        confirmed_at_ms=confirmed_at_ms,
        clock=clock,
        wait=wait,
        fetch=fetch,
    )


def _bot_on(conn: sqlite3.Connection, *, send: SendFn, now_ms: int) -> dict[str, Any]:
    mode = quick_mode_from_environment()
    if mode == "testnet" and assist_mode_from_env() == "testnet":
        row = conn.execute(
            "SELECT confirmed_by_owner FROM assist_quick_account WHERE venue=?",
            ("demo",),
        ).fetchone()
        if row is None or int(row["confirmed_by_owner"]) != 1:
            send("🧪 TESTNET บัญชียังไม่พร้อม — ต้องยืนยันบัญชี demo ก่อน")
            return {"ok": False, "reason": "not_armed"}
        result = set_inert_override(conn, "quick_bot_enabled", "on", now_ms, source="telegram")
        if not result.ok:
            send("🧪 TESTNET เปิดสวิตช์บอทไม่สำเร็จ")
            return {"ok": False, "reason": result.reason}
        send("🧪 TESTNET เปิดสวิตช์บอทแล้ว")
        return {"ok": True, "q_bot": "on"}
    if mode != "dryrun":
        send(dryrun_prefix("เปิดสวิตช์ได้เฉพาะโหมด dryrun"))
        return {"ok": False, "reason": "paper_mode"}
    row = conn.execute("SELECT account_fp FROM assist_quick_account WHERE venue=?", (PAPER_VENUE,)).fetchone()
    if row is None:
        try:
            arm_paper_account(conn, label=PAPER_LABEL, now_ms=now_ms)
        except Exception:
            send(dryrun_prefix("เปิดบัญชีไม้จำลองไม่สำเร็จ"))
            return {"ok": False, "reason": "not_armed"}
    result = set_inert_override(conn, "quick_bot_enabled", "on", now_ms, source="telegram")
    if not result.ok:
        send(dryrun_prefix("เปิดสวิตช์บอทไม่สำเร็จ"))
        return {"ok": False, "reason": result.reason}
    send(dryrun_prefix("เปิดสวิตช์บอทแล้ว"))
    return {"ok": True, "q_bot": "on"}


def _bot_off(conn: sqlite3.Connection, *, send: SendFn, now_ms: int) -> dict[str, Any]:
    result = set_inert_override(conn, "quick_bot_enabled", "off", now_ms, source="telegram")
    if not result.ok:
        send(dryrun_prefix("ปิดสวิตช์บอทไม่สำเร็จ"))
        return {"ok": False, "reason": result.reason}
    send(dryrun_prefix("ปิดสวิตช์บอทแล้ว — ไม้จำลองที่เปิดอยู่ยังถูกเฝ้าต่อ"))
    return {"ok": True, "q_bot": "off"}


def _status_text(conn: sqlite3.Connection, *, now_ms: int) -> str:
    if quick_mode_from_environment() == "testnet" and assist_mode_from_env() == "testnet":
        return _testnet_status_text(conn, now_ms=now_ms)
    toggle = "on" if quick_bot_enabled_allows(conn) else "off"
    mode = quick_mode_from_environment()
    guard_mode, healthy = _guard_health(conn, now_ms=now_ms)
    armed = conn.execute(
        "SELECT confirmed_by_owner FROM assist_quick_account WHERE venue=?",
        (PAPER_VENUE,),
    ).fetchone()
    armed_txt = "พร้อม" if armed is not None and int(armed["confirmed_by_owner"]) == 1 else "ยังไม่พร้อม"
    open_n = conn.execute(
        """
        SELECT COUNT(*) AS n FROM assist_quick_intent
        WHERE venue=? AND state NOT IN ('CLEANED', 'FLAT')
        """,
        (PAPER_VENUE,),
    ).fetchone()
    open_txt = str(int(open_n["n"]) if open_n is not None else 0)
    health_txt = "สด" if healthy else "ไม่สด"
    return dryrun_prefix(
        f"สวิตช์ {toggle} · โหมด {mode} · การ์ดเฝ้า {guard_mode or '-'} ({health_txt}) · "
        f"บัญชี {armed_txt} · ไม้เปิด {open_txt}"
    )


def _testnet_status_text(conn: sqlite3.Connection, *, now_ms: int) -> str:
    from jarvise_assist.venue_window import effective_window_state

    toggle = "on" if quick_bot_enabled_allows(conn) else "off"
    guard_mode, healthy = _guard_health(conn, now_ms=now_ms)
    armed = conn.execute(
        "SELECT confirmed_by_owner FROM assist_quick_account WHERE venue=?",
        ("demo",),
    ).fetchone()
    armed_txt = "พร้อม" if armed is not None and int(armed["confirmed_by_owner"]) == 1 else "ยังไม่พร้อม"
    try:
        window = effective_window_state()
    except Exception:
        window = "unreadable"
    open_n = conn.execute(
        """
        SELECT COUNT(*) AS n FROM assist_quick_intent
        WHERE venue=? AND state NOT IN ('CLEANED', 'FLAT')
        """,
        ("demo",),
    ).fetchone()
    open_txt = str(int(open_n["n"]) if open_n is not None else 0)
    health_txt = "สด" if healthy else "ไม่สด"
    return (
        f"🧪 TESTNET สวิตช์ {toggle} · หน้าต่าง {window} · การ์ดเฝ้า {guard_mode or '-'} ({health_txt}) · "
        f"บัญชี demo {armed_txt} · ไม้เปิด {open_txt}"
    )


def _preview(
    conn: sqlite3.Connection,
    card_id: str,
    *,
    futures: Any,
    send: SendFn,
    now_ms: int,
    fetch: Callable[[str, dict[str, str]], Any],
) -> dict[str, Any]:
    blocked = _entry_gate(conn)
    if blocked is not None:
        send(refusal_text(blocked))
        return {"ok": False, "reason": blocked}
    row = _load_card(conn, card_id)
    if row is None:
        send(refusal_text("card"))
        return {"ok": False, "reason": "card"}
    card_reason = _card_reason(row, now_ms=now_ms)
    if card_reason is not None:
        send(refusal_text(card_reason))
        return {"ok": False, "reason": card_reason}
    if _live_preview_for_card(conn, card_id, now_ms=now_ms) is not None:
        send(refusal_text("double_preview"))
        return {"ok": False, "reason": "double_preview"}
    built = _rebuild_and_size(conn, row, futures=futures, now_ms=now_ms, fetch=fetch)
    if isinstance(built, str):
        send(refusal_text(built))
        return {"ok": False, "reason": built}
    preview, admission, quote, bracket, tick, ttl_s = built
    preview_id = new_preview_id()
    confirmation_id = uuid.uuid4().hex[:16]
    refused = store_quick_preview(
        conn,
        preview_id=preview_id,
        preview=preview,
        confirmation_id=confirmation_id,
        expires_at_ms=now_ms + ttl_s * 1000,
        now_ms=now_ms,
        symbol=str(preview["symbol"]),
        admission=admission,
        quote=quote,
        bracket=bracket,
    )
    if refused is not None:
        detail = ""
        if refused == "margin_insufficient":
            detail = margin_insufficient_detail(conn, preview, admission, now_ms=now_ms)
        send(refusal_text(refused, detail=detail))
        return {"ok": False, "reason": refused}
    side_l = "LONG" if preview["side"] == "long" else "SHORT"
    text = dryrun_prefix(
        f"ยืนยันเข้าไม้ · {preview['symbol']} · {side_l}\n"
        f"qty {fmt_qty(Decimal(str(preview['qty'])))} · "
        f"entry {_fmt_price_tick(Decimal(str(preview['entry'])), tick)} · "
        f"stop {_fmt_price_tick(Decimal(str(preview['stop'])), tick)}\n"
        f"leverage {preview['leverage']}x isolated\n"
        f"ยืนยันภายใน {ttl_s} วินาที"
    )
    markup = {
        "inline_keyboard": [
            [
                {"text": "ยืนยัน DRY-RUN", "callback_data": f"qe:y:{preview_id}"},
                {"text": "ยกเลิก", "callback_data": f"qe:n:{preview_id}"},
            ]
        ]
    }
    send(text, reply_markup=markup)
    return {"ok": True, "preview_id": preview_id, "confirmation_id": confirmation_id}


def _confirm(
    conn: sqlite3.Connection,
    preview_id: str,
    *,
    futures: Any,
    send: SendFn,
    now_ms: int,
    confirmed_at_ms: int,
    clock: ClockMs,
    wait: Sleeper,
    fetch: Callable[[str, dict[str, str]], Any],
) -> dict[str, Any]:
    stored = confirmed_preview(conn, preview_id)
    replay = _replay_result(conn, preview_id)
    if replay is not None:
        send(replay)
        return {"ok": True, "replay": True, "preview_id": preview_id}
    blocked = _entry_gate(conn)
    if blocked is not None:
        send(refusal_text(blocked))
        return {"ok": False, "reason": blocked}
    if stored is None:
        send(refusal_text("preview_missing"))
        return {"ok": False, "reason": "preview_missing"}
    preview = stored
    symbol = str(preview.get("symbol") or "").upper()
    reads = _slow_reads(conn, futures, preview, now_ms=now_ms, fetch=fetch)
    if isinstance(reads, str):
        send(refusal_text(reads))
        return {"ok": False, "reason": reads}
    frozen, admission, bracket, account_fp = reads
    equity = read_admission_equity(frozen)
    if equity is None:
        send(refusal_text("equity"))
        return {"ok": False, "reason": "equity"}
    planned = planned_day_unit(conn, venue=PAPER_VENUE, account_fp=account_fp, now_ms=now_ms, equity=equity)
    if planned is None:
        send(refusal_text("policy_invalid"))
        return {"ok": False, "reason": "policy_invalid"}
    unit, _day_start = planned
    mark_quote = _fresh_mark(
        symbol,
        confirmed_at_ms=confirmed_at_ms,
        clock=clock,
        wait=wait,
        fetch=fetch,
        conn=conn,
    )
    if isinstance(mark_quote, str):
        send(refusal_text(mark_quote))
        return {"ok": False, "reason": mark_quote}
    mark, quote = mark_quote
    ks = kill_switch_state(strict=True)
    if not bool(ks.get("known")) or bool(ks.get("engaged")):
        send(refusal_text("kill_switch"))
        return {"ok": False, "reason": "kill_switch"}
    confirmation_id = _stored_confirmation_id(conn, preview_id)
    if confirmation_id is None:
        send(refusal_text("confirmation"))
        return {"ok": False, "reason": "confirmation"}
    risk = Decimal(str(preview["risk"]))
    qty = Decimal(str(preview["qty"]))
    margin = Decimal(str(preview["margin"]))
    proposal = Proposal(
        preview_id,
        format(unit, "f"),
        "10",
        format(risk / unit, "f"),
        format(margin, "f"),
        "1",
        "3",
        format(qty, "f"),
        str(preview["side"]),
    )
    claim = PaperClaim(
        preview_id=preview_id,
        confirmation_id=confirmation_id,
        mark=mark,
        quote=quote,
        bracket=bracket,
        admission=admission,
        mode="dryrun",
        cfg_version=int(preview.get("cfg_version") or CFG_VERSION),
        confirmed_at_ms=confirmed_at_ms,
        clock_ms=clock,
    )
    reader = PaperAdmissionReader(conn, account_fp=account_fp, equity_reader=frozen, clock_ms=clock)
    result = admit_quick_entry(
        conn,
        venue=PAPER_VENUE,
        account_fp=account_fp,
        symbol=symbol,
        holder="paper-entry",
        now_wall_ms=int(clock()),
        now_mono_ms=int(time.monotonic() * 1000),
        proposal=proposal,
        reader=reader,
        paper_claim=claim,
    )
    if not result.ok:
        replay = _replay_result(conn, preview_id)
        if replay is not None:
            send(replay)
            return {"ok": True, "replay": True, "preview_id": preview_id}
        reason = result.reason or "read_failed"
        if reason == "policy_invalid":
            send(refusal_text("policy_invalid"))
        elif reason == "margin_insufficient":
            detail = margin_insufficient_detail(
                conn,
                preview,
                admission,
                now_ms=int(clock()),
                exclude_intent_id=preview_id,
            )
            send(refusal_text(reason, detail=detail))
        else:
            send(refusal_text(reason))
        return {"ok": False, "reason": reason}
    text = _result_text(conn, preview_id, preview)
    send(text)
    return {"ok": True, "preview_id": preview_id, "filled": True}


def _cancel(conn: sqlite3.Connection, preview_id: str, *, send: SendFn, now_ms: int) -> dict[str, Any]:
    stored = confirmed_preview(conn, preview_id)
    symbol = str((stored or {}).get("symbol") or "")
    if not symbol:
        row = conn.execute(
            "SELECT symbol FROM assist_quick_event WHERE intent_id=? AND kind='paper_preview' LIMIT 1",
            (preview_id,),
        ).fetchone()
        symbol = "" if row is None else str(row["symbol"])
    refused = cancel_quick_preview(conn, preview_id=preview_id, now_ms=now_ms, symbol=symbol)
    if refused == "preview_claimed":
        send(dryrun_prefix("ไม้นี้เปิดแล้ว"))
        return {"ok": False, "reason": "preview_claimed"}
    if refused is not None:
        send(refusal_text(refused))
        return {"ok": False, "reason": refused}
    send(dryrun_prefix("ยกเลิกคำยืนยันแล้ว"))
    return {"ok": True, "cancelled": preview_id}


def _entry_gate(conn: sqlite3.Connection) -> str | None:
    if quick_mode_from_environment() != "dryrun":
        return "paper_mode"
    if assist_mode_from_env() == "off":
        return "paper_route"
    if not quick_bot_enabled_allows(conn):
        return "quick_bot_disabled"
    return None


def _card_reason(row: dict[str, Any], *, now_ms: int) -> str | None:
    status = str(row.get("status") or "")
    if status == "registered":
        return "registered"
    if status != "quoted":
        return "not_quoted"
    quoted_at = int(row.get("quoted_at_ms") or 0)
    if quoted_at <= 0 or now_ms - quoted_at > 120_000 or now_ms - quoted_at < -60_000:
        return "quote_expired"
    if str(row.get("size_mode") or "risk") != "risk":
        return "size_mode"
    return None


def _rebuild_and_size(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    *,
    futures: Any,
    now_ms: int,
    fetch: Callable[[str, dict[str, str]], Any],
) -> tuple[dict[str, Any], PaperAdmission, PaperQuote, PaperBracket, Decimal, int] | str:
    if futures is None:
        return "read_failed"
    try:
        quoted_stop = row.get("quote_stop")
        if quoted_stop is None:
            return "not_quoted"
        card = build_quick_card(
            conn,
            futures,
            symbol=str(row.get("symbol") or ""),
            side=str(row["side"]),
            stop=Decimal(str(quoted_stop)),
            now_ms=now_ms,
            allow_offer=True,
        )
    except Exception:
        return "read_failed"
    quoted_ok = bool(card.get("ok"))
    if not quoted_ok and card.get("reason") != "quick_cap":
        return str(card.get("reason") or "read_failed")
    try:
        if quoted_ok:
            entry = Decimal(str(card["entry"]))
            stop = Decimal(str(card["stop"]))
            tick = Decimal(str(card.get("tick") or "0.1"))
            positions = list(card.get("positions") or [])
            orders = list(card.get("orders") or [])
        else:
            entry = Decimal(str(row["quote_entry"]))
            stop = Decimal(str(row["quote_stop"]))
            filters = futures.symbol_filters(str(row["symbol"]).upper())
            tick = Decimal(str(filters.tick_size))
            positions = list(futures.position_risk())
            orders = list(futures.all_open_orders())
        wallet, available = futures.usdt_wallet_and_available()
        wallet = Decimal(str(wallet))
        available = Decimal(str(available))
        filters = futures.symbol_filters(str(row["symbol"]).upper())
    except Exception:
        return "read_failed"
    frozen = _freeze_equity(futures, wallet, available)
    equity = read_admission_equity(frozen)
    if equity is None:
        return "equity"
    account = conn.execute(
        "SELECT account_fp, credential_era, confirmed_by_owner FROM assist_quick_account WHERE venue=?",
        (PAPER_VENUE,),
    ).fetchone()
    if account is None or int(account["confirmed_by_owner"]) != 1:
        return "not_armed"
    account_fp = str(account["account_fp"])
    planned = planned_day_unit(conn, venue=PAPER_VENUE, account_fp=account_fp, now_ms=now_ms, equity=equity)
    balance = equity if planned is None else min(equity, planned[1])
    symbol = str(row["symbol"]).upper()
    side = str(row["side"])
    plan = build_bot_plan(
        conn,
        symbol=symbol,
        side=side,
        entry=entry,
        stop=stop,
        balance=balance,
        available=available,
        step=Decimal(str(filters.step_size)),
        tick=tick,
        min_qty=Decimal(str(filters.min_qty)),
        min_notional=Decimal(str(filters.min_notional)),
        now_ms=now_ms,
        positions=positions,
        orders=orders,
    )
    if plan is None:
        return "size_failed"
    cfg_view = get_quick_config(conn)
    cfg = snapshot_cfg(cfg_view.values)
    fee = Decimal(str(cfg.get("quick_fee_bps_per_side") or cfg_view.values["quick_fee_bps_per_side"]))
    qty = Decimal(str(plan["qty"]))
    plan_entry = Decimal(str(plan["entry"]))
    plan_stop = Decimal(str(plan["stop"]))
    leverage = int(plan["leverage"])
    quote = _quote_from_public(symbol, fetch=fetch, now_ms=now_ms)
    if quote is None:
        return "paper_quote"
    bracket = _bracket_from_client(futures, symbol, leverage=leverage, notional=qty * plan_entry)
    if bracket is None:
        return "bracket"
    admission = _admission_from_reads(
        conn,
        futures,
        row=row,
        frozen=frozen,
        equity=equity,
        available=available,
        filters=filters,
        now_ms=now_ms,
    )
    if isinstance(admission, str):
        return admission
    preview = {
        "owner": PAPER_OWNER,
        "card_id": str(row["id"]),
        "card_revision": int(row.get("updated_at_ms") or 0),
        "origin": "quick",
        "mode": "dryrun",
        "venue": PAPER_VENUE,
        "account_fp": account_fp,
        "credential_era": int(account["credential_era"]),
        "cfg_version": CFG_VERSION,
        "symbol": symbol,
        "side": side,
        "entry_type": "market",
        "qty": format(qty, "f"),
        "entry": format(plan_entry, "f"),
        "stop": format(plan_stop, "f"),
        "leverage": leverage,
        "fee_bps": format(fee, "f"),
        "risk": format(paper_all_in_risk(qty=qty, entry=plan_entry, stop=plan_stop, fee_bps=fee), "f"),
        "margin": format(paper_margin(qty=qty, entry=plan_entry, leverage=leverage), "f"),
        "tp": {"tp1_r": str(cfg.get("quick_tp1_r") or "1"), "tp2_r": "0"},
        "cfg": cfg,
    }
    ttl_s = int(cfg_view.values["quick_confirm_ttl_s"])
    return preview, admission, quote, bracket, tick, ttl_s


def _slow_reads(
    conn: sqlite3.Connection,
    futures: Any,
    preview: dict[str, Any],
    *,
    now_ms: int,
    fetch: Callable[[str, dict[str, str]], Any],
) -> tuple[FrozenEquity, PaperAdmission, PaperBracket, str] | str:
    del fetch
    if futures is None:
        return "read_failed"
    symbol = str(preview.get("symbol") or "").upper()
    try:
        wallet, available = futures.usdt_wallet_and_available()
        wallet = Decimal(str(wallet))
        available = Decimal(str(available))
        positions = list(futures.position_risk())
        orders = list(futures.all_open_orders())
        filters = futures.symbol_filters(symbol)
        leverage = int(preview["leverage"])
        notional = Decimal(str(preview["qty"])) * Decimal(str(preview["entry"]))
        bracket = _bracket_from_client(futures, symbol, leverage=leverage, notional=notional)
    except Exception:
        return "read_failed"
    if bracket is None:
        return "bracket"
    frozen = _freeze_equity(futures, wallet, available, positions=positions)
    equity = read_admission_equity(frozen)
    if equity is None:
        return "equity"
    account = conn.execute(
        "SELECT account_fp, confirmed_by_owner FROM assist_quick_account WHERE venue=?",
        (PAPER_VENUE,),
    ).fetchone()
    if account is None or int(account["confirmed_by_owner"]) != 1:
        return "not_armed"
    card_id = str(preview.get("card_id") or "")
    row = _load_card(conn, card_id)
    if row is None:
        return "card"
    admission = _admission_from_reads(
        conn,
        futures,
        row=row,
        frozen=frozen,
        equity=equity,
        available=available,
        filters=filters,
        now_ms=now_ms,
        positions=positions,
        orders=orders,
    )
    if isinstance(admission, str):
        return admission
    return frozen, admission, bracket, str(account["account_fp"])


def _admission_from_reads(
    conn: sqlite3.Connection,
    futures: Any,
    *,
    row: dict[str, Any],
    frozen: FrozenEquity,
    equity: Decimal,
    available: Decimal,
    filters: SymbolFilters,
    now_ms: int,
    positions: list[Any] | None = None,
    orders: list[Any] | None = None,
) -> PaperAdmission | str:
    del frozen
    try:
        if positions is None:
            positions = list(futures.position_risk())
        if orders is None:
            orders = list(futures.all_open_orders())
    except Exception:
        return "read_failed"
    symbol = str(row.get("symbol") or "").upper()
    pos_amt = Decimal("0")
    for pos in positions:
        if str(getattr(pos, "symbol", "") or "").upper() == symbol:
            pos_amt += Decimal(str(getattr(pos, "position_amt", 0)))
    open_orders = 0
    for order in orders:
        if str(order.get("symbol") or "").upper() == symbol:
            open_orders += 1
    ks = kill_switch_state(strict=True)
    guard_mode, healthy = _guard_health(conn, now_ms=now_ms)
    if parse_guard_mode(os.environ.get("JARVISE_QUICK_GUARD")) != "on":
        healthy = False
    try:
        window = effective_window_state()
    except Exception:
        window = "blocked"
    status = str(row.get("status") or "")
    return PaperAdmission(
        mode="dryrun",
        guard_mode=guard_mode or "off",
        assist_mode=assist_mode_from_env(),
        quick_mode=quick_mode_from_environment(),
        guard_healthy=healthy,
        venue_window=window,
        kill_switch_known=bool(ks.get("known")),
        kill_switch_engaged=bool(ks.get("engaged")),
        card_id=str(row["id"]),
        card_revision=int(row.get("updated_at_ms") or 0),
        card_authorized=status == "quoted",
        owner=PAPER_OWNER,
        equity=equity,
        available=available,
        filters=filters,
        position_amt=pos_amt,
        open_order_count=open_orders,
        main_positions=tuple(positions),
        main_orders=tuple(orders),
    )


def _freeze_equity(
    futures: Any,
    wallet: Decimal,
    available: Decimal,
    *,
    positions: list[Any] | None = None,
) -> FrozenEquity:
    unrealized = Decimal("0")
    rows = positions if positions is not None else list(futures.position_risk())
    for pos in rows:
        raw = getattr(pos, "unrealized_pnl", None)
        if raw is None:
            continue
        unrealized += Decimal(str(raw))
    return FrozenEquity(wallet, available, unrealized)


def _fresh_mark(
    symbol: str,
    *,
    confirmed_at_ms: int,
    clock: ClockMs,
    wait: Sleeper,
    fetch: Callable[[str, dict[str, str]], Any],
    conn: sqlite3.Connection,
) -> tuple[PaperMark, PaperQuote] | str:
    max_age = int(read_inert(conn, "quick_quote_max_age_rest_ms"))
    last_reason = "stale_mark"
    for attempt in range(_MARK_TRIES):
        now = int(clock())
        fetched = _mark_and_quote(symbol, fetch=fetch, now_ms=now)
        if fetched is None:
            last_reason = "paper_mark"
        else:
            mark, quote = fetched
            if mark.source_ts_ms < confirmed_at_ms or mark.observed_ts_ms < confirmed_at_ms:
                last_reason = "paper_mark_preconfirm"
            elif (
                mark.source_ts_ms > now
                or mark.observed_ts_ms > now
                or now - mark.source_ts_ms > max_age
                or now - mark.observed_ts_ms > max_age
            ):
                last_reason = "paper_mark_stale"
            elif quote.age_ms + (now - quote.observed_ts_ms) > max_age:
                last_reason = "paper_quote_stale"
            else:
                return mark, quote
        if attempt + 1 < _MARK_TRIES:
            wait(_MARK_WAIT_S)
    return last_reason


def _mark_and_quote(
    symbol: str,
    *,
    fetch: Callable[[str, dict[str, str]], Any],
    now_ms: int,
) -> tuple[PaperMark, PaperQuote] | None:
    started = time.monotonic()
    try:
        premium = fetch(PREMIUM_PATH, {"symbol": symbol})
        last_body = fetch(PRICE_PATH, {"symbol": symbol})
        book = fetch(BOOK_PATH, {"symbol": symbol})
    except Exception:
        return None
    age_ms = max(0, int((time.monotonic() - started) * 1000))
    if not isinstance(premium, dict) or not isinstance(last_body, dict) or not isinstance(book, dict):
        return None
    mark = _decimal(premium.get("markPrice"))
    last = _decimal(last_body.get("price"))
    bid = _decimal(book.get("bidPrice"))
    ask = _decimal(book.get("askPrice"))
    source = premium.get("time")
    if mark is None or last is None or bid is None or ask is None:
        return None
    if type(source) is bool or source is None:
        return None
    try:
        source_ts = int(source)
    except (TypeError, ValueError):
        return None
    quote_last = _decimal(book.get("askPrice")) or last
    del quote_last
    return (
        PaperMark(symbol, mark, last, source_ts, now_ms),
        PaperQuote(bid, ask, last, age_ms, symbol, now_ms),
    )


def _quote_from_public(
    symbol: str,
    *,
    fetch: Callable[[str, dict[str, str]], Any],
    now_ms: int,
) -> PaperQuote | None:
    fetched = _mark_and_quote(symbol, fetch=fetch, now_ms=now_ms)
    if fetched is None:
        return None
    return fetched[1]


def _bracket_from_client(
    futures: Any, symbol: str, *, leverage: int, notional: Decimal
) -> PaperBracket | None:
    try:
        payload = futures.leverage_bracket(symbol)
    except Exception:
        return None
    rows = payload if isinstance(payload, list) else [payload]
    brackets: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("symbol") or symbol).upper() not in {symbol, ""}:
            continue
        found = row.get("brackets")
        if isinstance(found, list):
            brackets.extend(item for item in found if isinstance(item, dict))
    chosen: dict[str, Any] | None = None
    for item in brackets:
        floor = _decimal(item.get("notionalFloor"), allow_zero=True) or Decimal("0")
        cap = _decimal(item.get("notionalCap"))
        if cap is None:
            continue
        if floor <= notional <= cap:
            chosen = item
            break
    if chosen is None and brackets:
        chosen = brackets[0]
    if chosen is None:
        return None
    mmr = _decimal(chosen.get("maintMarginRatio"), allow_zero=True)
    if mmr is None:
        return None
    return PaperBracket(leverage=leverage, maint_margin_ratio=mmr)


def _guard_health(conn: sqlite3.Connection, *, now_ms: int) -> tuple[str, bool]:
    return guard_heartbeat_health(conn, now_ms=now_ms)


def _live_preview_for_card(conn: sqlite3.Connection, card_id: str, *, now_ms: int) -> str | None:
    rows = conn.execute(
        """
        SELECT intent_id, detail_json FROM assist_quick_event
        WHERE kind='paper_preview' ORDER BY id
        """
    ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"]))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict):
            continue
        intent = str(row["intent_id"])
        step = str(detail.get("step") or "")
        if step == "created":
            latest[intent] = detail
        elif intent in latest and step in {"cancel", "claim", "terminal"}:
            latest[intent]["consumed"] = True
    for intent, detail in latest.items():
        preview = detail.get("preview")
        if not isinstance(preview, dict):
            continue
        if str(preview.get("card_id") or "") != card_id:
            continue
        if detail.get("consumed") is True:
            continue
        expires = detail.get("expires_at_ms")
        if type(expires) is int and now_ms <= expires:
            return intent
    return None


def _stored_confirmation_id(conn: sqlite3.Connection, preview_id: str) -> str | None:
    row = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind='paper_preview' ORDER BY id LIMIT 1
        """,
        (preview_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        detail = json.loads(str(row["detail_json"]))
    except json.JSONDecodeError:
        return None
    if not isinstance(detail, dict):
        return None
    value = detail.get("confirmation_id")
    return str(value) if value else None


def _replay_result(conn: sqlite3.Connection, preview_id: str) -> str | None:
    fill = conn.execute(
        """
        SELECT price, qty_signed FROM assist_quick_fill
        WHERE intent_id=? AND leg='entry' ORDER BY trade_id LIMIT 1
        """,
        (preview_id,),
    ).fetchone()
    if fill is None:
        return None
    preview = confirmed_preview(conn, preview_id) or {}
    return _format_result(
        price=Decimal(str(fill["price"])),
        qty=abs(Decimal(str(fill["qty_signed"]))),
        stop=Decimal(str(preview.get("stop") or "0")),
        leverage=int(preview.get("leverage") or 0),
        symbol=str(preview.get("symbol") or ""),
        side=str(preview.get("side") or ""),
    )


def _result_text(conn: sqlite3.Connection, preview_id: str, preview: dict[str, Any]) -> str:
    replay = _replay_result(conn, preview_id)
    if replay is not None:
        return replay
    return _format_result(
        price=Decimal(str(preview.get("entry") or "0")),
        qty=Decimal(str(preview.get("qty") or "0")),
        stop=Decimal(str(preview.get("stop") or "0")),
        leverage=int(preview.get("leverage") or 0),
        symbol=str(preview.get("symbol") or ""),
        side=str(preview.get("side") or ""),
    )


def _format_result(
    *,
    price: Decimal,
    qty: Decimal,
    stop: Decimal,
    leverage: int,
    symbol: str,
    side: str,
) -> str:
    side_l = "LONG" if side == "long" else "SHORT"
    return dryrun_prefix(
        f"เข้าแล้ว · {symbol} · {side_l} · fill {format(price, 'f')} · "
        f"qty {fmt_qty(qty)} · stop {format(stop, 'f')} · {leverage}x · "
        "กำลังวาง stop โดยการ์ดเฝ้า"
    )


def _load_card(conn: sqlite3.Connection, card_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM assist_quick_card WHERE id=?", (card_id,)).fetchone()
    return dict(row) if row is not None else None


def _public_get(path: str, params: dict[str, str]) -> Any:
    query = urlencode(params)
    url = f"{FAPI_BASE}{path}?{query}"
    return get_json(url, provider="binance_fapi_public_mark")


def _decimal(value: object, *, allow_zero: bool = False) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    if allow_zero:
        return None if number < 0 else number
    if number <= 0:
        return None
    return number
