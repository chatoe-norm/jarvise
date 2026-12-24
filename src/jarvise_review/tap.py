"""Read-only, on-demand review of Main signals and entry previews.

Both taps review Main rows only (``assist_signal`` and Main one-tap entry
intents), so they pass ``mode="main"``. Quick cards (``quick_scan_v1``) carry
no review button, and adding one would change those cards; ``mode="quick"``
and the shadow ``gate_check`` stay available on ``build_review_bundle`` until
a Quick review entry point is approved.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal
from typing import Any

import httpx

from jarvise_assist.futures import build_futures_client
from jarvise_ingest.http import DEFAULT_TIMEOUT_S
from jarvise_review.bundle import build_review_bundle
from jarvise_review.evaluator_inputs import (
    evaluate_main_card,
    format_evaluator_lines,
    log_shadow,
    logger,
    prefetch_sqlite_facts,
)
from jarvise_review.job import card_from_signal
from jarvise_review.message import PASS_LINE_TH, _fmt
from jarvise_trader.settings import TraderSettings, load_trader_settings

REVIEW_TAP_PREFIX = "rv:"
REVIEW_INTENT_PREFIX = "ri:"
_ICT = timezone(timedelta(hours=7))
_TAP_BUDGET_S = 1.8
_MAX_TAP_WORKERS = 2
# Same timeout as every other caller, because get_json failures feed the shared
# circuit breaker; the listener is protected by _TAP_BUDGET_S, not by the HTTP timeout.
_TAP_POOL = ThreadPoolExecutor(max_workers=_MAX_TAP_WORKERS, thread_name_prefix="jarvise-eval-tap")
_TAP_SLOTS = threading.BoundedSemaphore(_MAX_TAP_WORKERS)
_LABELS = {
    "adx_min": "แนวโน้มแรงพอ",
    "adx_rising": "ADX กำลังเพิ่ม",
    "di_gap": "ทิศ DI ตรงฝั่ง",
    "structure": "โครงสร้าง swing 4h",
    "not_local_range": "ไม่อยู่ในกรอบแคบ",
    "not_mid_range": "ไม่อยู่กลางกรอบ",
    "opposing_zone_distance": "ห่างแนวฝั่งตรงข้ามพอ",
    "stop_beyond_swing": "stop พ้น swing",
    "reachable_r": "ที่ว่างก่อนชนแนว (R)",
    "btc_check": "BTC ไม่กดดัน",
    "max_chase": "ราคาไม่หนีจุดเข้า",
    "majors_mutex": "ไม่ชนไม้ major ฝั่งเดียวกัน",
}


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, _ICT).strftime("%H:%M")


def _signal_sizing(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"qty": row["qty"], "leverage": row["leverage"], "notional": row["notional"]}


def _intent_sizing(preview: Mapping[str, Any]) -> dict[str, Any]:
    qty = preview.get("qty", preview.get("size"))
    return {"qty": qty, "leverage": preview.get("leverage"), "notional": preview.get("notional")}


def _evaluate_in_worker(
    *,
    card: Mapping[str, Any],
    bundle: Mapping[str, Any],
    settings: TraderSettings,
    futures: Any | None,
    sizing: Mapping[str, Any],
    now_ms: int,
    sqlite_facts: Mapping[str, Any],
) -> Any:
    owned_http: httpx.Client | None = None
    client = futures
    try:
        if client is None:
            owned_http = httpx.Client(timeout=DEFAULT_TIMEOUT_S)
            client = build_futures_client(client=owned_http)
        return evaluate_main_card(
            card=card,
            bundle=bundle,
            settings=settings,
            futures=client,
            sizing=sizing,
            now_ms=now_ms,
            conn=None,
            sqlite_facts=sqlite_facts,
        )
    except Exception as exc:  # noqa: BLE001 — never leak signed URLs or credentials
        logger.warning("evaluator tap worker failed (%s)", type(exc).__name__)
        return None
    finally:
        try:
            if owned_http is not None:
                owned_http.close()
        except Exception as exc:  # noqa: BLE001 — never leak signed URLs or credentials
            logger.warning("evaluator tap worker cleanup failed (%s)", type(exc).__name__)
        finally:
            _TAP_SLOTS.release()


def _evaluate_with_budget(
    *,
    card: Mapping[str, Any],
    bundle: Mapping[str, Any],
    settings: TraderSettings,
    futures: Any | None,
    sizing: Mapping[str, Any],
    now_ms: int,
    sqlite_facts: Mapping[str, Any],
    deadline: float,
) -> Any:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        logger.warning("evaluator tap timed out")
        return None
    if not _TAP_SLOTS.acquire(blocking=False):
        logger.warning("evaluator tap worker busy")
        return None
    try:
        future = _TAP_POOL.submit(
            _evaluate_in_worker,
            card=card,
            bundle=bundle,
            settings=settings,
            futures=futures,
            sizing=sizing,
            now_ms=now_ms,
            sqlite_facts=sqlite_facts,
        )
    except Exception as exc:  # noqa: BLE001
        _TAP_SLOTS.release()
        logger.warning("evaluator tap submit failed (%s)", type(exc).__name__)
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        logger.warning("evaluator tap timed out")
        return None
    try:
        return future.result(timeout=remaining)
    except FuturesTimeout:
        logger.warning("evaluator tap timed out")
        return None


def _evaluator_block(
    *,
    conn: sqlite3.Connection,
    card: Mapping[str, Any],
    bundle: Mapping[str, Any],
    settings: TraderSettings,
    futures: Any | None,
    sizing: Mapping[str, Any],
    now_ms: int,
    surface: str,
    ref_id: str,
    symbol: str,
    side: str,
    deadline: float,
) -> list[str]:
    sqlite_facts = prefetch_sqlite_facts(conn, symbol)
    result = _evaluate_with_budget(
        card=card,
        bundle=bundle,
        settings=settings,
        futures=futures,
        sizing=sizing,
        now_ms=now_ms,
        sqlite_facts=sqlite_facts,
        deadline=deadline,
    )
    log_shadow(surface=surface, ref_id=ref_id, symbol=symbol, side=side, result=result)
    return format_evaluator_lines(result, now_ms=now_ms)


def review_signal_now(
    conn: sqlite3.Connection,
    signal_id: str,
    *,
    now_ms: int,
    settings: TraderSettings | None = None,
    card: Mapping[str, Any] | None = None,
    futures: Any | None = None,
) -> str:
    deadline = time.monotonic() + _TAP_BUDGET_S
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        """SELECT symbol, side, entry, stop, target, qty, notional, leverage,
                  sent_at_ms, expires_at_ms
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
    evaluator_lines = _evaluator_block(
        conn=conn,
        card=card,
        bundle=bundle,
        settings=settings,
        futures=futures,
        sizing=_signal_sizing(row),
        now_ms=now_ms,
        surface="tap_signal",
        ref_id=signal_id,
        symbol=str(row["symbol"]),
        side=str(row["side"]),
        deadline=deadline,
    )
    return _format_review(bundle, now_ms=now_ms, hermes_line=hermes_line, evaluator_lines=evaluator_lines)


def review_intent_now(
    conn: sqlite3.Connection,
    intent_id: str,
    *,
    now_ms: int,
    settings: TraderSettings | None = None,
    card: Mapping[str, Any] | None = None,
    futures: Any | None = None,
) -> str:
    deadline = time.monotonic() + _TAP_BUDGET_S
    from jarvise_assist.store import get_exec_intent

    intent = get_exec_intent(conn, intent_id)
    if intent is None or intent["kind"] != "entry":
        return "ไม่พบไม้นี้"
    if intent["expires_at_ms"] < now_ms:
        return "ตัวอย่างไม้นี้หมดอายุแล้ว — กด 🔎 coin trend เพื่อคิดราคาใหม่"

    if settings is None:
        settings = load_trader_settings(quiet=True)
    preview = intent["preview"]
    if card is None:
        row = {
            "symbol": intent["symbol"],
            "side": intent["side"],
            "entry": preview["entry"],
            "stop": preview["stop"],
            "target": preview["target"],
            "sent_at_ms": intent["created_at_ms"],
        }
        card = card_from_signal(conn, row, settings, now_ms=now_ms, as_of_ms=now_ms, mode="main")
    bundle = build_review_bundle(card, settings, mode="main")
    evaluator_lines = _evaluator_block(
        conn=conn,
        card=card,
        bundle=bundle,
        settings=settings,
        futures=futures,
        sizing=_intent_sizing(preview if isinstance(preview, Mapping) else {}),
        now_ms=now_ms,
        surface="tap_intent",
        ref_id=intent_id,
        symbol=str(intent["symbol"]),
        side=str(intent["side"]),
        deadline=deadline,
    )
    return _format_review(bundle, now_ms=now_ms, evaluator_lines=evaluator_lines)


def _display_check_value(value: object) -> str:
    if isinstance(value, dict):
        parts = [
            f"{key} {_fmt(item)}"
            for key, item in value.items()
            if item is not None and not isinstance(item, (dict, list, tuple))
        ]
        return ", ".join(parts) if parts else "—"
    if isinstance(value, list):
        return "—"
    return _fmt(value)


def _display_room(value: object, edge: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _fmt(value)
    floored = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
    text = f"{floored:.2f}"
    if value <= 0:
        text += " ชิดแนวแล้ว"
    if edge is not None:
        text += f" · แนว {_fmt(edge)}"
    return text


def _format_review(
    bundle: Mapping[str, Any],
    *,
    now_ms: int,
    hermes_line: str | None = None,
    evaluator_lines: list[str] | None = None,
) -> str:
    lines = [f"🔍 รีวิว {bundle['symbol']} {bundle['side'].upper()}  · ตรวจตอน {_clock(now_ms)} ICT"]
    if evaluator_lines:
        lines.extend(evaluator_lines)
        lines.append("— รายละเอียด 12 ข้อ —")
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
            if key == "reachable_r":
                display = _display_room(value, bundle["computed"].get("opposing_edge"))
            else:
                display = _display_check_value(value)
            lines.append(f"✗ {_LABELS.get(key, key)}: {display} (ต้อง {check['threshold']})")
    else:
        lines.append("⚠️ ประเมินไม่ได้: " + ", ".join(bundle["missing"]))

    if hermes_line is not None:
        lines.append(hermes_line)
    if verdict == "pass":
        lines.append(PASS_LINE_TH)
    lines.append("คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้")
    return "\n".join(lines)
