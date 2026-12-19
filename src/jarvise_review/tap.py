"""Read-only, on-demand review of Main signals and entry previews.

Both taps review Main rows only (``assist_signal`` and Main one-tap entry
intents), so they pass ``mode="main"``. Quick cards (``quick_scan_v1``) carry
no review button, and adding one would change those cards; ``mode="quick"``
and the shadow ``gate_check`` stay available on ``build_review_bundle`` until
a Quick review entry point is approved.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from jarvise_review.bundle import build_review_bundle
from jarvise_review.job import card_from_signal
from jarvise_review.message import PASS_LINE_TH, _fmt
from jarvise_trader.settings import TraderSettings, load_trader_settings

REVIEW_TAP_PREFIX = "rv:"
REVIEW_INTENT_PREFIX = "ri:"
_ICT = timezone(timedelta(hours=7))
_LABELS = {
    "adx_min": "แนวโน้มแรงพอ",
    "adx_rising": "ADX กำลังเพิ่ม",
    "di_gap": "ทิศ DI ตรงฝั่ง",
    "structure": "โครงสร้าง swing 4h",
    "not_local_range": "ไม่อยู่ในกรอบแคบ",
    "not_mid_range": "ไม่อยู่กลางกรอบ",
    "opposing_zone_distance": "ห่างแนวฝั่งตรงข้ามพอ",
    "stop_beyond_swing": "stop พ้น swing",
    "reachable_r": "ระยะถึงเป้า (R)",
    "btc_check": "BTC ไม่กดดัน",
    "max_chase": "ราคาไม่หนีจุดเข้า",
    "majors_mutex": "ไม่ชนไม้ major ฝั่งเดียวกัน",
}


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, _ICT).strftime("%H:%M")


def review_signal_now(
    conn: sqlite3.Connection,
    signal_id: str,
    *,
    now_ms: int,
    settings: TraderSettings | None = None,
    card: Mapping[str, Any] | None = None,
) -> str:
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        """SELECT symbol, side, entry, stop, target, sent_at_ms, expires_at_ms
           FROM assist_signal WHERE id = ?""",
        (signal_id,),
    ).fetchone()
    if row is None:
        return "ไม่พบสัญญาณ"
    if row["expires_at_ms"] < now_ms:
        return "การ์ดนี้หมดอายุแล้ว — กด 🔎 coin trend เพื่อคิดราคาใหม่"

    if settings is None:
        settings = load_trader_settings(quiet=True)
    if card is None:
        card = card_from_signal(conn, dict(row), settings, now_ms=now_ms, as_of_ms=now_ms, mode="main")
    bundle = build_review_bundle(card, settings, mode="main")
    previous = conn.execute(
        "SELECT verdict FROM hermes_review WHERE signal_id = ? AND status = 'finished'",
        (signal_id,),
    ).fetchone()
    hermes_line = (
        f"Hermes ตอนส่งการ์ด {_clock(row['sent_at_ms'])}: {previous[0]}" if previous is not None else None
    )
    return _format_review(bundle, now_ms=now_ms, hermes_line=hermes_line)


def review_intent_now(
    conn: sqlite3.Connection,
    intent_id: str,
    *,
    now_ms: int,
    settings: TraderSettings | None = None,
    card: Mapping[str, Any] | None = None,
) -> str:
    from jarvise_assist.store import get_exec_intent

    intent = get_exec_intent(conn, intent_id)
    if intent is None or intent["kind"] != "entry":
        return "ไม่พบไม้นี้"
    if intent["expires_at_ms"] < now_ms:
        return "ตัวอย่างไม้นี้หมดอายุแล้ว — กด 🔎 coin trend เพื่อคิดราคาใหม่"

    if settings is None:
        settings = load_trader_settings(quiet=True)
    if card is None:
        preview = intent["preview"]
        row = {
            "symbol": intent["symbol"],
            "side": intent["side"],
            "entry": preview["entry"],
            "stop": preview["stop"],
            "target": preview["target"],
            "sent_at_ms": intent["created_at_ms"],
        }
        card = card_from_signal(conn, row, settings, now_ms=now_ms, as_of_ms=now_ms, mode="main")
    return _format_review(build_review_bundle(card, settings, mode="main"), now_ms=now_ms)


def _format_review(bundle: Mapping[str, Any], *, now_ms: int, hermes_line: str | None = None) -> str:
    lines = [f"🔍 รีวิว {bundle['symbol']} {bundle['side'].upper()}  · ตรวจตอน {_clock(now_ms)} ICT"]
    verdict = bundle["verdict"]
    checks = bundle["checks"]
    if verdict == "pass":
        lines.append(f"✅ ผ่านครบ {len(checks)} ข้อ")
    elif verdict == "reject":
        failing = bundle["failing"]
        lines.append(f"❌ ไม่ผ่าน {len(failing)} จาก {len(checks)} ข้อ")
        for key in failing:
            check = checks[key]
            value = check["value"]
            display = "—" if isinstance(value, (dict, list)) else _fmt(value)
            lines.append(f"✗ {_LABELS.get(key, key)}: {display} (ต้อง {check['threshold']})")
    else:
        lines.append("⚠️ ประเมินไม่ได้: " + ", ".join(bundle["missing"]))

    if hermes_line is not None:
        lines.append(hermes_line)
    if verdict == "pass":
        lines.append(PASS_LINE_TH)
    lines.append("คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้")
    return "\n".join(lines)
