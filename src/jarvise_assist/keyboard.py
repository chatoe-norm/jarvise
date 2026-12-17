"""Telegram reply / inline keyboard builders for the trade assistant."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from jarvise_assist.quick_tags import MSG_QUICK_OPEN
from jarvise_review.tap import REVIEW_INTENT_PREFIX, REVIEW_TAP_PREFIX

BTN_POSITIONS = "📋 ไม้ที่ถืออยู่"
BTN_ANYTHING = "🔎 coin trend"
BTN_WEEKLY = "📊 ผลสัปดาห์นี้"
BTN_RISK_PREFIX = "⚙️ ความเสี่ยงต่อไม้"
BTN_TOGGLE = "ผู้ช่วย"
BTN_QUICK = "⚡ Quick"
LEGACY_BTN_ANYTHING = "🔎 ตอนนี้มีเหรียญไหนน่าเข้า"
LEGACY_BTN_RISK_PREFIX = "⚙️ ตั้งความเสี่ยงต่อไม้"
LEGACY_BTN_TOGGLE = "⏸ หยุด / ▶️ เปิด ผู้ช่วย"
LEGACY_BTN_EXPLORE = "🧪 เหรียญทดลอง"
EXPLORE_RM_PREFIX = "explore:rm:"
ASSIST_TOGGLE_PREFIX = "at:"

RISK_CHOICE_PCTS: tuple[float, ...] = (0.5, 1.0, 2.0, 3.0)


def toggle_confirm_keyboard(action: str, ts_s: int) -> dict[str, Any]:
    """Inline ✅/✖️ for assist on/off confirm. action is on|onp|off."""
    return {
        "inline_keyboard": [
            [
                {"text": "✅ ยืนยัน", "callback_data": f"at:{action}:{ts_s}"},
                {"text": "✖️ ยกเลิก", "callback_data": f"at:no:{ts_s}"},
            ]
        ]
    }


def risk_button_label(risk_pct: float) -> str:
    pct = f"{risk_pct:g}" if float(risk_pct) == int(risk_pct) else f"{risk_pct:.1f}"
    return f"{BTN_RISK_PREFIX} (🟢 {pct}%)"


def reply_keyboard(risk_pct: float, *, enabled: bool) -> dict[str, Any]:
    toggle_btn: dict[str, str] = {"text": BTN_TOGGLE}
    if enabled:
        toggle_btn = {"text": BTN_TOGGLE, "style": "success"}
    return {
        "keyboard": [
            [{"text": BTN_POSITIONS}, {"text": BTN_ANYTHING}],
            [{"text": BTN_WEEKLY}, {"text": risk_button_label(risk_pct)}],
            [{"text": BTN_QUICK}, toggle_btn],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def reply_keyboard_for(settings: Mapping[str, Any]) -> dict[str, Any]:
    return reply_keyboard(float(settings["risk_pct"]), enabled=bool(settings["enabled"]))


def explore_remove_keyboard(symbols: list[str]) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": f"ลบ {symbol}", "callback_data": f"{EXPLORE_RM_PREFIX}{symbol}"}] for symbol in symbols
        ]
    }


def skip_inline_keyboard(signal_id: str, *, entry: bool = False, quick_block: bool = False) -> dict[str, Any]:
    row = [{"text": "🔍 รีวิว", "callback_data": f"{REVIEW_TAP_PREFIX}{signal_id}"}]
    if entry:
        label = MSG_QUICK_OPEN if quick_block else "เข้าไม้"
        row.append({"text": label, "callback_data": f"ec:{signal_id}"})
    row.append({"text": "⏭ ข้าม", "callback_data": signal_id})
    return {"inline_keyboard": [row]}


def coin_entry_keyboard(symbol: str, side: str) -> dict[str, Any]:
    side_code = "l" if side.lower() == "long" else "s"
    label = f"{symbol.upper()} {'LONG' if side_code == 'l' else 'SHORT'}"
    return {"inline_keyboard": [[{"text": label, "callback_data": f"ec:{symbol.upper()}:{side_code}"}]]}


def anything_now_keyboard(ideas: list[tuple[str, str]]) -> dict[str, Any]:
    """One button per admitted (symbol, side)."""
    rows = []
    for symbol, side in ideas:
        side_code = "l" if side.lower() == "long" else "s"
        label = f"{symbol.upper()} {'LONG' if side_code == 'l' else 'SHORT'}"
        rows.append([{"text": label, "callback_data": f"ec:{symbol.upper()}:{side_code}"}])
    return {"inline_keyboard": rows}


def entry_confirm_keyboard(intent_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "🔍 รีวิว", "callback_data": f"{REVIEW_INTENT_PREFIX}{intent_id}"},
                {"text": "✅ ยืนยันเข้าไม้", "callback_data": f"ey:{intent_id}"},
                {"text": "✖️ ยกเลิก", "callback_data": f"en:{intent_id}"},
            ]
        ]
    }


def move_stop_keyboard(intent_id: str, *, new_stop: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": f"✅ เลื่อน → {new_stop}", "callback_data": f"ms:{intent_id}"},
                {"text": "❌ ไม่เลื่อน", "callback_data": f"mn:{intent_id}"},
            ]
        ]
    }


def exit_confirm_keyboard(intent_id: str) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "✅ ปิดไม้", "callback_data": f"xx:{intent_id}"}]]}


def menu_exit_confirm_keyboard(intent_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ ยืนยันปิดไม้", "callback_data": f"xx:{intent_id}"},
                {"text": "↩️ ยังไม่ปิด", "callback_data": f"en:{intent_id}"},
            ]
        ]
    }


def menu_exit_reduce_confirm_keyboard(
    exit_intent_id: str,
    reduce_intent_id: str,
    *,
    full_qty: str,
    leave_qty: str,
) -> dict[str, Any]:
    """Confirm card when REDUCE is on and a half close is legal (B2)."""
    return {
        "inline_keyboard": [
            [{"text": f"✅ ปิดหมด {full_qty}", "callback_data": f"xx:{exit_intent_id}"}],
            [
                {
                    "text": f"✂️ ปิดครึ่ง · เหลือ {leave_qty}",
                    "callback_data": f"xr:{reduce_intent_id}",
                }
            ],
            [{"text": "↩️ ยังไม่ปิด", "callback_data": f"en:{exit_intent_id}"}],
        ]
    }


def partial_be_keyboard(intent_id: str, *, be_stop: str) -> dict[str, Any]:
    """Manual Quick BE after a successful half close (Q3=b)."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": f"🛡 เลื่อน stop ส่วนที่เหลือ → {be_stop}",
                    "callback_data": f"ms:{intent_id}",
                },
                {"text": "❌ ไม่เลื่อน", "callback_data": f"mn:{intent_id}"},
            ]
        ]
    }


def menu_close_refresh_keyboard(symbol: str, side: str) -> dict[str, Any]:
    side_code = "l" if side.lower() == "long" else "s"
    return {"inline_keyboard": [[{"text": "🔄 อัปเดต", "callback_data": f"xc:{symbol.upper()}:{side_code}"}]]}


def progress_keyboard(
    exit_intent_id: str,
    *,
    move_intent_id: str | None = None,
    new_stop: str | None = None,
    early: bool = True,
) -> dict[str, Any]:
    """Progress-alert buttons: optional pending move-stop, then early/plan close."""
    rows: list[list[dict[str, str]]] = []
    if move_intent_id is not None and new_stop is not None:
        rows.append(
            [
                {
                    "text": f"🛡 เลื่อน stop → {new_stop}",
                    "callback_data": f"ms:{move_intent_id}",
                }
            ]
        )
    close_label = "⚠️ ปิดก่อนแผน" if early else "✅ ปิดไม้"
    rows.append([{"text": close_label, "callback_data": f"xx:{exit_intent_id}"}])
    return {"inline_keyboard": rows}


def _risk_choice_label(pct: float, balance: Decimal | None) -> str:
    pct_s = f"{pct:g}"
    if balance is None or balance <= 0:
        return f"{pct_s}%"
    usdt = (balance * Decimal(str(pct)) / Decimal("100")).quantize(Decimal("0.01"))
    return f"{pct_s}% · {usdt} USDT"


def risk_choice_keyboard(*, balance: Decimal | None = None) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": _risk_choice_label(pct, balance),
                    "callback_data": f"risk:{pct:g}",
                }
                for pct in RISK_CHOICE_PCTS
            ],
            [{"text": "อื่นๆ", "callback_data": "risk:other"}],
        ]
    }


def risk_confirm_keyboard(pct: float, ts_s: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "Yes", "callback_data": f"risk_yes:{pct:g}:{ts_s}"},
                {"text": "No", "callback_data": "risk_no"},
            ]
        ]
    }
