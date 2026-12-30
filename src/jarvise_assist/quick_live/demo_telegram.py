"""Owner Telegram tap for one demo Quick market entry.

``qt:`` preview, confirm, and cancel. Dry-run ``qe:`` stays separate. Confirm
calls ``run_demo_market_entry`` once. A second confirm sends nothing.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from jarvise_assist.messages import fmt_qty
from jarvise_assist.quick_config import get_quick_config
from jarvise_assist.quick_execute import snapshot_cfg, symbol_in_quick_exec_universe
from jarvise_assist.quick_live.demo_entry import (
    preview_demo_market_entry,
    run_demo_market_entry,
    store_demo_preview,
)
from jarvise_assist.quick_live.entry import (
    _card_reason,
    _live_preview_for_card,
    _load_card,
)
from jarvise_assist.quick_live.guard import default_reader_factory
from jarvise_assist.quick_live.paper_sim import (
    _preview_state,
    confirmed_preview,
    new_preview_id,
    quick_bot_enabled_allows,
)
from jarvise_assist.quick_live.protect_gate import assist_mode_from_env, quick_mode_from_environment
from jarvise_assist.quick_live.protect_pool import default_writer_factory
from jarvise_assist.venue_window import effective_window_state

TESTNET_PREFIX = "🧪 TESTNET"
_UNKNOWN_TEXT = "ยังไม่ทราบผล — บอทกำลังเช็ค (ไม่ต้องกดซ้ำ)"

SendFn = Callable[..., Any]
AnswerFn = Callable[[str | None], None]

_REFUSAL_TH: dict[str, str] = {
    "assist_mode": "โหมดผู้ช่วยไม่ใช่ testnet",
    "quick_mode": "โหมดบอทไม่ใช่ testnet",
    "guard": "การ์ดเฝ้ายังไม่พร้อม",
    "venue_window": "หน้าต่างยังไม่ถูกบล็อก",
    "demo_host": "โฮสต์ไม่ใช่เดโม",
    "not_armed": "บัญชีเดโมยังไม่พร้อม",
    "fingerprint": "ลายนิ้วมือบัญชีไม่ตรง",
    "quick_bot_disabled": "สวิตช์บอทยังปิดอยู่ — ส่ง q bot on ก่อน",
    "kill_switch": "คิลสวิตช์เปิดอยู่หรืออ่านไม่ได้",
    "week_loss_pause": "ระบบหลักพักจากขาดทุนรายสัปดาห์",
    "universe": "เหรียญนี้ไม่อยู่ในจักรวาลบอทเข้าไม้",
    "preview_levels": "ราคาเข้าหรือ stop ใช้ไม่ได้",
    "read_failed": "อ่านข้อมูลจากตลาดไม่ได้",
    "equity": "อ่านอิควิตี้ไม่ได้",
    "size": "คำนวณขนาดไม่ได้",
    "quote": "สมุดคำสั่งใช้ไม่ได้",
    "spread": "สเปรดกว้างเกินเกณฑ์",
    "stop_distance": "ระยะ stop ใช้ไม่ได้",
    "spread_stop": "สเปรดกว้างเมื่อเทียบกับ stop",
    "mark_last": "mark กับ last ห่างเกินเกณฑ์",
    "entry_slip": "ราคาเข้าคลาดจากแผนเกินเกณฑ์",
    "chase": "ราคาไล่เกินเกณฑ์",
    "leverage": "เลเวอเรจใช้ไม่ได้",
    "bracket": "อ่านชั้นเลเวอเรจไม่ได้",
    "liquidation": "stop ใกล้ราคา liquidation เกินไป",
    "symbol_not_exclusive": "สัญลักษณ์นี้มีสถานะหรือคำสั่งค้างอยู่",
    "policy_invalid": "นโยบายความเสี่ยงใช้ไม่ได้",
    "admit": "รับไม้ไม่ได้",
    "db_failed": "บันทึกสถานะไม่สำเร็จ",
    "preview_missing": "ไม่พบคำยืนยันนี้",
    "preview_expired": "คำยืนยันหมดอายุแล้ว",
    "preview_cancelled": "ยกเลิกคำยืนยันแล้ว",
    "confirmation": "รหัสยืนยันไม่ตรง",
    "already_sent": "กดไปแล้ว",
    "live_refused": "เส้นทางนี้ไม่รับไม้ live",
    "venue": "เส้นทางนี้รับได้เฉพาะไม้เดโม",
    "entry": "คำสั่งเข้าไม่สำเร็จ",
    "margin": "ตั้งมาร์จิ้นไม่สำเร็จ — ยังไม่ส่งคำสั่งเข้า",
    "card": "การ์ดนี้ใช้เข้าไม้เดโมไม่ได้",
    "quote_expired": "การ์ดหมดอายุ — กด 🔄 อัปเดตราคา",
    "size_mode": "เข้าไม้เดโมได้เฉพาะขนาดตาม risk",
    "not_quoted": "การ์ดนี้ยังไม่พร้อมเข้าไม้",
    "registered": "ลงทะเบียนไปแล้ว",
    "double_preview": "มีคำยืนยันของการ์ดนี้อยู่แล้ว",
    "reader_unavailable": "อ่านบัญชีเดโมไม่ได้",
    "writer_unavailable": "ส่งคำสั่งเดโมไม่ได้",
    "credential_mismatch": "ลายนิ้วมือกุญแจไม่ตรงบัญชี",
    "busy": "สัญลักษณ์นี้กำลังถูกใช้งาน",
    "max_concurrent": "ครบจำนวนไม้พร้อมกันแล้ว",
    "hedge_mode": "บัญชีอยู่ในโหมด hedge — ยังเข้าไม้เดโมไม่ได้",
    "margin_insufficient": "มาร์จิ้นไม่พอ",
    "risk_cap": "เกินเพดานความเสี่ยงต่อไม้",
    "account_cap": "เกินเพดานบัญชี",
    "day_cap": "เกินเพดานขาดทุนรายวัน",
    "duplicate": "มีคำสั่งซ้ำบนสัญลักษณ์นี้",
    "rotation_pending": "รอบกุญแจบัญชียังไม่ยืนยัน",
    "keys": "กุญแจบัญชีไม่ตรง",
    "credential_era": "รอบกุญแจบัญชีไม่ตรง",
    "entry_rejected": "ตลาดปฏิเสธคำสั่ง — ยังไม่เปิดสถานะ",
}


_STATE_TH = {
    "CLAIMED": "รับคำยืนยันแล้ว",
    "OPEN": "เปิดอยู่",
    "PROTECTED": "มี stop แล้ว",
    "ENTRY_ATTEMPTED": "ส่งคำสั่งเข้าแล้ว",
    "CLEANED": "ปิดแล้ว",
    "FLAT": "ไม่มีสถานะ",
}


def testnet_prefix(text: str) -> str:
    body = text.strip()
    if body.startswith(TESTNET_PREFIX):
        return body
    return f"{TESTNET_PREFIX} {body}" if body else TESTNET_PREFIX


def demo_refusal_text(reason: str) -> str:
    mapped = _REFUSAL_TH.get(reason)
    if mapped is None:
        mapped = f"เข้าไม้เดโมไม่ได้ ({reason})"
    return testnet_prefix(mapped)


def testnet_button_visible(conn: sqlite3.Connection, card: dict[str, Any]) -> bool:
    if assist_mode_from_env() != "testnet" or quick_mode_from_environment() != "testnet":
        return False
    try:
        if effective_window_state() != "blocked":
            return False
    except Exception:
        return False
    if not quick_bot_enabled_allows(conn):
        return False
    row = conn.execute("SELECT confirmed_by_owner FROM assist_quick_account WHERE venue='demo'").fetchone()
    if row is None or int(row["confirmed_by_owner"]) != 1:
        return False
    if str(card.get("size_mode") or "risk") != "risk":
        return False
    symbol = str(card.get("symbol") or "").upper()
    if not symbol or not symbol_in_quick_exec_universe(conn, symbol):
        return False
    entry = card.get("quote_entry") if card.get("quote_entry") is not None else card.get("entry")
    stop = card.get("quote_stop") if card.get("quote_stop") is not None else card.get("stop")
    try:
        entry_d = Decimal(str(entry))
        stop_d = Decimal(str(stop))
    except Exception:
        return False
    side = str(card.get("side") or "")
    if side == "long":
        return stop_d < entry_d
    if side == "short":
        return stop_d > entry_d
    return False


def handle_demo_callback(
    conn: sqlite3.Connection,
    data: str,
    *,
    send: SendFn,
    answer: AnswerFn,
    now_ms: int,
    reader_factory: Callable[..., tuple[Any, str | None]] | None = None,
    writer_factory: Callable[..., tuple[Any, str | None]] | None = None,
) -> dict[str, Any]:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "qt" or parts[1] not in {"p", "y", "n"} or not parts[2]:
        answer("ข้อมูลปุ่มไม่ถูกต้อง")
        send(demo_refusal_text("card"))
        return {"ok": False, "reason": "card"}
    if assist_mode_from_env() != "testnet" or quick_mode_from_environment() != "testnet":
        answer(None)
        send(demo_refusal_text("quick_mode" if quick_mode_from_environment() != "testnet" else "assist_mode"))
        return {"ok": False, "reason": "quick_mode"}
    op, token = parts[1], parts[2]
    answer(None)
    readers = reader_factory or default_reader_factory
    writers = writer_factory or default_writer_factory
    if op == "p":
        return _preview(conn, token, send=send, now_ms=now_ms, readers=readers, writers=writers)
    if op == "n":
        return _cancel(conn, token, send=send, now_ms=now_ms)
    return _confirm(conn, token, send=send, now_ms=now_ms, readers=readers, writers=writers)


def _preview(
    conn: sqlite3.Connection,
    card_id: str,
    *,
    send: SendFn,
    now_ms: int,
    readers: Callable[..., tuple[Any, str | None]],
    writers: Callable[..., tuple[Any, str | None]],
) -> dict[str, Any]:
    row = _load_card(conn, card_id)
    if row is None:
        send(demo_refusal_text("card"))
        return {"ok": False, "reason": "card"}
    card_reason = _card_reason(row, now_ms=now_ms)
    if card_reason is not None:
        send(demo_refusal_text(card_reason))
        return {"ok": False, "reason": card_reason}
    if _live_preview_for_card(conn, card_id, now_ms=now_ms) is not None:
        send(demo_refusal_text("double_preview"))
        return {"ok": False, "reason": "double_preview"}
    account = conn.execute(
        """
        SELECT account_fp, credential_era, confirmed_by_owner
        FROM assist_quick_account WHERE venue='demo'
        """
    ).fetchone()
    if account is None or int(account["confirmed_by_owner"]) != 1:
        send(demo_refusal_text("not_armed"))
        return {"ok": False, "reason": "not_armed"}
    account_fp = str(account["account_fp"])
    cfg_view = get_quick_config(conn)
    cfg = snapshot_cfg(cfg_view.values)
    mark = row.get("quote_entry") if row.get("quote_entry") is not None else row.get("entry")
    stop = row.get("quote_stop") if row.get("quote_stop") is not None else row.get("stop")
    preview = {
        "owner": "demo-owner",
        "card_id": str(row["id"]),
        "card_revision": int(row.get("updated_at_ms") or 0),
        "origin": "quick",
        "mode": "testnet",
        "venue": "demo",
        "account_fp": account_fp,
        "credential_era": int(account["credential_era"]),
        "cfg_version": 1,
        "symbol": str(row.get("symbol") or "").upper(),
        "side": str(row.get("side") or ""),
        "entry_type": "market",
        "mainnet_mark": str(mark),
        "entry": str(mark),
        "stop": str(stop),
        "target": str(row.get("quote_target") or row.get("target") or ""),
        "leverage": int(cfg.get("lev_used") or cfg.get("quick_max_leverage") or 5),
        "fee_bps": str(cfg.get("quick_fee_bps_per_side") or "6"),
        "cfg": cfg,
    }
    reader = writer = None
    try:
        reader, reader_reason = readers("demo", conn, account_fp)
        if reader is None:
            send(demo_refusal_text(reader_reason or "reader_unavailable"))
            return {"ok": False, "reason": reader_reason or "reader_unavailable"}
        writer, writer_reason = writers("demo", conn, account_fp)
        if writer is None:
            send(demo_refusal_text(writer_reason or "writer_unavailable"))
            return {"ok": False, "reason": writer_reason or "writer_unavailable"}
        sized = preview_demo_market_entry(conn, preview, reader=reader, writer=writer, now_ms=now_ms)
    finally:
        _close(reader)
        _close(writer)
    if not sized.get("ok"):
        reason = str(sized.get("reason") or "read_failed")
        send(demo_refusal_text(reason))
        return {"ok": False, "reason": reason}
    preview["qty"] = sized["qty"]
    preview["leverage"] = sized["leverage"]
    preview_id = new_preview_id()
    confirmation_id = uuid.uuid4().hex[:16]
    ttl_s = int(cfg_view.values["quick_confirm_ttl_s"])
    store_demo_preview(
        conn,
        preview_id=preview_id,
        preview=preview,
        confirmation_id=confirmation_id,
        now_ms=now_ms,
        ttl_s=ttl_s,
    )
    side_l = "LONG" if preview["side"] == "long" else "SHORT"
    text = testnet_prefix(
        f"ยืนยันเข้าไม้ · {preview['symbol']} · {side_l}\n"
        f"qty {fmt_qty(Decimal(str(sized['qty'])))} · "
        f"entry {sized['entry']} · stop {sized['stop']}\n"
        f"leverage {sized['leverage']}x isolated · เสี่ยง {sized['risk']} USDT\n"
        f"ยืนยันภายใน {ttl_s} วินาที"
    )
    markup = {
        "inline_keyboard": [
            [
                {"text": "ยืนยัน TESTNET", "callback_data": f"qt:y:{preview_id}"},
                {"text": "ยกเลิก", "callback_data": f"qt:n:{preview_id}"},
            ]
        ]
    }
    send(text, reply_markup=markup)
    return {"ok": True, "preview_id": preview_id, "confirmation_id": confirmation_id}


def _confirm(
    conn: sqlite3.Connection,
    preview_id: str,
    *,
    send: SendFn,
    now_ms: int,
    readers: Callable[..., tuple[Any, str | None]],
    writers: Callable[..., tuple[Any, str | None]],
) -> dict[str, Any]:
    state = _preview_state(conn, preview_id)
    if state == "cancelled":
        send(demo_refusal_text("preview_cancelled"))
        return {"ok": False, "reason": "preview_cancelled"}
    if state in {"claimed", "terminal"} or _entry_attempt(conn, preview_id):
        send(testnet_prefix(f"{_replay_text(conn, preview_id)} · กดไปแล้ว"))
        return {"ok": True, "replay": True, "preview_id": preview_id}
    stored = confirmed_preview(conn, preview_id)
    if not isinstance(stored, dict):
        send(demo_refusal_text("preview_missing"))
        return {"ok": False, "reason": "preview_missing"}
    confirmation_id = _confirmation_id(conn, preview_id)
    if confirmation_id is None:
        send(demo_refusal_text("confirmation"))
        return {"ok": False, "reason": "confirmation"}
    _append_demo_step(conn, preview_id, str(stored.get("symbol") or ""), now_ms, "claim")
    account_fp = str(stored.get("account_fp") or "")
    reader = writer = None
    result: dict[str, Any]
    try:
        reader, reader_reason = readers("demo", conn, account_fp)
        if reader is None:
            result = {"ok": False, "reason": reader_reason or "reader_unavailable"}
        else:
            writer, writer_reason = writers("demo", conn, account_fp)
            if writer is None:
                result = {"ok": False, "reason": writer_reason or "writer_unavailable"}
            else:
                try:
                    result = run_demo_market_entry(
                        conn,
                        preview_id,
                        confirmation_id=confirmation_id,
                        reader=reader,
                        writer=writer,
                        now_ms=now_ms,
                    )
                except Exception:
                    result = {"ok": False, "reason": "unknown", "preview_id": preview_id}
    finally:
        _close(reader)
        _close(writer)
    _append_demo_step(conn, preview_id, str(stored.get("symbol") or ""), now_ms, "terminal")
    send(_result_text(conn, preview_id, result))
    return result


def _cancel(conn: sqlite3.Connection, preview_id: str, *, send: SendFn, now_ms: int) -> dict[str, Any]:
    state = _preview_state(conn, preview_id)
    if state == "cancelled":
        send(demo_refusal_text("preview_cancelled"))
        return {"ok": False, "reason": "preview_cancelled"}
    if _entry_attempt(conn, preview_id):
        send(testnet_prefix("ไม้นี้เปิดแล้ว"))
        return {"ok": False, "reason": "preview_claimed"}
    if state in {"claimed", "terminal"}:
        send(testnet_prefix("ยังไม่เปิดสถานะ"))
        return {"ok": False, "reason": "preview_claimed"}
    stored = confirmed_preview(conn, preview_id)
    if not isinstance(stored, dict):
        send(demo_refusal_text("preview_missing"))
        return {"ok": False, "reason": "preview_missing"}
    _append_demo_step(conn, preview_id, str(stored.get("symbol") or ""), now_ms, "cancel")
    send(testnet_prefix("ยกเลิกคำยืนยันแล้ว"))
    return {"ok": True, "cancelled": preview_id}


def _result_text(conn: sqlite3.Connection, preview_id: str, result: dict[str, Any]) -> str:
    sent = _entry_attempt(conn, preview_id)
    if result.get("ok") is True:
        return testnet_prefix(f"เข้าแล้ว · qty {result.get('qty')} · stop {result.get('stop')} · SL ✅ ยืนยันแล้ว")
    reason = str(result.get("reason") or "")
    if reason == "entry_rejected":
        return testnet_prefix("ตลาดปฏิเสธคำสั่ง — ยังไม่เปิดสถานะ")
    if sent and (reason == "unknown" or reason == ""):
        return testnet_prefix(_UNKNOWN_TEXT)
    if sent and reason == "stop_failed":
        return testnet_prefix("เข้าแล้ว · SL ❌ การ์ดเฝ้ากำลังจัดการ")
    if sent and reason == "handoff":
        return testnet_prefix("เข้าแล้ว · การ์ดเฝ้ายังไม่ยืนยัน")
    if sent:
        return testnet_prefix(_UNKNOWN_TEXT)
    if reason == "unknown":
        return testnet_prefix("ยังไม่ส่งคำสั่งเข้า")
    return demo_refusal_text(reason or "read_failed")


def _replay_text(conn: sqlite3.Connection, preview_id: str) -> str:
    if not _entry_attempt(conn, preview_id):
        if _preview_state(conn, preview_id) == "claimed":
            return "กำลังดำเนินการ"
        return "ยังไม่ส่งคำสั่งเข้า — กดการ์ดใหม่"
    intent = conn.execute("SELECT state FROM assist_quick_intent WHERE intent_id=?", (preview_id,)).fetchone()
    if intent is None:
        return "ยังไม่ทราบผล"
    state = str(intent["state"])
    entry = conn.execute(
        """
        SELECT state, terminal_outcome FROM assist_quick_attempt
        WHERE intent_id=? AND leg='entry' ORDER BY created_at_ms DESC LIMIT 1
        """,
        (preview_id,),
    ).fetchone()
    rejected = entry is not None and str(entry["terminal_outcome"] or "") == "REJECTED"
    if state == "CLEANED" and (entry is None or rejected):
        return "ยังไม่เปิดสถานะ"
    mapped = _STATE_TH.get(state)
    if mapped is None:
        return "ยังไม่ทราบผล"
    return mapped


def _entry_attempt(conn: sqlite3.Connection, preview_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM assist_quick_attempt WHERE intent_id=? AND leg='entry' LIMIT 1",
        (preview_id,),
    ).fetchone()
    return row is not None


def _confirmation_id(conn: sqlite3.Connection, preview_id: str) -> str | None:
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
    return value if isinstance(value, str) and value else None


def _append_demo_step(conn: sqlite3.Connection, preview_id: str, symbol: str, now_ms: int, step: str) -> None:
    payload = json.dumps({"step": step}, sort_keys=True, separators=(",", ":"))
    conn.execute(
        """
        INSERT INTO assist_quick_event (
            intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
        ) VALUES (?, NULL, 'demo', ?, 'paper_preview', NULL, ?, ?)
        """,
        (preview_id, symbol.upper(), payload, now_ms),
    )
    conn.commit()


def _close(obj: Any) -> None:
    if obj is None:
        return
    closer = getattr(obj, "close", None) or getattr(obj, "dispose", None)
    if callable(closer):
        closer()
