"""Telegram read-only Quick review and Option B 9-field preview. No orders."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock, Thread
from typing import Any

import httpx

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.explore import connection_path, explore_db_path
from jarvise_assist.futures import build_futures_client
from jarvise_assist.market_scan import MARKET_SCAN_MAX_AGE_MS, latest_scan, market_scan_db_path
from jarvise_assist.quick_review_service import review_symbol
from jarvise_assist.store import list_explore_symbols
from jarvise_ingest.http import DEFAULT_TIMEOUT_S

logger = logging.getLogger(__name__)

SendFn = Callable[..., Any]
AnswerFn = Callable[[str | None], None]

QP_PREFIX = "qp:"
PREVIEW_TIMEOUT_S = 20.0
PREVIEW_WORKERS = 2
# get_json failures feed the shared Redis circuit breaker used by watch.py, so
# display-only preview must not use a shorter HTTP timeout. PREVIEW_TIMEOUT_S
# protects UX and worker slots stay bounded.
_LIST_CAP = 90
_ATR_STOP_MULT = Decimal("1.5")
_SYMBOL_RE = re.compile(r"^[A-Z0-9]+USDT$")
_PREVIEW_FIELDS = ("entry", "sl", "tp1", "tp2", "size", "leverage", "margin", "margin_mode", "tif")
_FIELD_LABELS = {
    "entry": "entry",
    "sl": "sl",
    "tp1": "tp1",
    "tp2": "tp2",
    "size": "size",
    "leverage": "leverage",
    "margin": "margin",
    "margin_mode": "margin_mode",
    "tif": "tif",
}
_READONLY_NOTE = "QM-5 เป็นพรีวิวอ่านอย่างเดียว · ไม่ส่งคำสั่ง · execution ปิด"
_FAIL_CLOSED = "อ่านพรีวิว Quick ไม่ได้"
_preview_slots = Lock()
_preview_active = 0


def _cb(data: str) -> str:
    if len(data.encode("utf-8")) > 64:
        raise ValueError("callback_data exceeds 64 bytes")
    return data


def _open_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _close_client(client: Any) -> None:
    if client is None:
        return
    closer = getattr(client, "close", None)
    if callable(closer):
        closer()
        return
    http = getattr(client, "_client", None)
    http_close = getattr(http, "close", None)
    if callable(http_close):
        http_close()


def _close_http(http: httpx.Client | None) -> None:
    if http is None:
        return
    http.close()


def _release_preview_slot() -> None:
    global _preview_active
    with _preview_slots:
        _preview_active = max(0, _preview_active - 1)


def _tag_live_reader(client: Any) -> Any:
    """Mark a module-built mainnet client so paper/demo ledgers fail closed."""
    if client is not None:
        client.venue = "live"
    return client


def _unavailable_review() -> dict[str, Any]:
    return {
        "decision": "unavailable",
        "reasons": [
            {
                "code": "account_unavailable",
                "severity": "block",
                "text_th": "อ่านบัญชีไม่สำเร็จ",
            }
        ],
        "freshness": {"account": "unavailable", "candles": "unavailable"},
        "preview": None,
    }


def _display(value: Any, *, field: str, preview_present: bool) -> str:
    if field == "tif" and value is None:
        return "MARKET" if preview_present else "—"
    if value is None:
        return "—"
    if isinstance(value, float):
        return "—"
    return str(value)


def render_preview_message(
    *,
    symbol: str,
    side: str,
    review: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Render review + Option B fields. Never adds a submit button."""
    preview_raw = review.get("preview")
    preview = preview_raw if isinstance(preview_raw, dict) else None
    source = preview if preview is not None else {}
    decision = str(review.get("decision") or source.get("decision") or "unavailable")
    freshness_raw = review.get("freshness")
    freshness = freshness_raw if isinstance(freshness_raw, dict) else {}
    reasons = list(review.get("reasons") or source.get("reasons") or [])
    blocks = [row for row in reasons if isinstance(row, dict) and row.get("severity") == "block"]
    warnings = [row for row in reasons if isinstance(row, dict) and row.get("severity") == "warn"]
    if not blocks:
        blocks = [row for row in (source.get("blocks") or []) if isinstance(row, dict)]
    if not warnings:
        warnings = [row for row in (source.get("warnings") or []) if isinstance(row, dict)]
    side_th = "LONG" if side == "long" else "SHORT"
    lines = [
        f"👁 พรีวิว Quick · {symbol} · {side_th}",
        f"ผล: {decision}",
        (
            "ความสด: บัญชี {account} · แท่ง {candles}".format(
                account=freshness.get("account") or "—",
                candles=freshness.get("candles") or "—",
            )
        ),
        _READONLY_NOTE,
    ]
    if blocks:
        lines.append("")
        lines.append("บล็อก")
        for row in blocks:
            lines.append(f"• {row.get('text_th') or row.get('code')} ({row.get('code')})")
    if warnings:
        lines.append("")
        lines.append("คำเตือน")
        for row in warnings:
            lines.append(f"• {row.get('text_th') or row.get('code')} ({row.get('code')})")
    lines.extend(["", "Option B"])
    preview_present = preview is not None
    for index, field in enumerate(_PREVIEW_FIELDS, start=1):
        lines.append(
            f"{index}. {_FIELD_LABELS[field]}: {_display(source.get(field), field=field, preview_present=preview_present)}"
        )
    if source.get("sl") is not None:
        lines.append("SL เป็นค่าที่ระบบสมมติจาก mark ตาม 1.5×ATR 4h · ขนาดคำนวณจากระยะนี้")
    other = "short" if side == "long" else "long"
    other_label = "🔴 SHORT" if other == "short" else "🟢 LONG"
    markup = {
        "inline_keyboard": [
            [
                {"text": other_label, "callback_data": _cb(f"qp:p:{symbol}:{other}")},
                {"text": "🔄 รีเฟรช", "callback_data": _cb(f"qp:r:{symbol}:{side}")},
            ],
            [{"text": "เลือกเหรียญอื่น", "callback_data": _cb("qp:")}],
        ]
    }
    return "\n".join(lines), markup


def _symbol_keyboard(symbols: list[str]) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    row: list[dict[str, str]] = []
    for symbol in symbols:
        row.append({"text": symbol.replace("USDT", ""), "callback_data": _cb(f"qp:s:{symbol}")})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return {"inline_keyboard": rows or [[{"text": "ไม่มีเหรียญ", "callback_data": _cb("qp:")}]]}


def _side_keyboard(symbol: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "🟢 LONG", "callback_data": _cb(f"qp:p:{symbol}:long")},
                {"text": "🔴 SHORT", "callback_data": _cb(f"qp:p:{symbol}:short")},
            ],
            [{"text": "เลือกเหรียญอื่น", "callback_data": _cb("qp:")}],
        ]
    }


def list_preview_symbols(main_path: Path, *, now_ms: int) -> list[str]:
    symbols: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        if len(symbols) >= _LIST_CAP:
            return
        symbol = str(raw or "").strip().upper()
        if _SYMBOL_RE.fullmatch(symbol) and symbol not in seen:
            seen.add(symbol)
            symbols.append(symbol)

    for symbol in ASSIST_SYMBOLS:
        add(symbol)
    conn = _open_ro(main_path)
    try:
        if conn is not None:
            try:
                for symbol in list_explore_symbols(conn):
                    add(symbol)
            except sqlite3.Error:
                pass
    finally:
        if conn is not None:
            conn.close()
    scan = latest_scan(main_path, max_age_ms=MARKET_SCAN_MAX_AGE_MS, now_ms=now_ms)
    if isinstance(scan, dict):
        for row in scan.get("rows") or []:
            if isinstance(row, dict):
                add(str(row.get("symbol") or ""))
    return symbols


def _atr_db_path(main_path: Path, main_conn: sqlite3.Connection, symbol: str) -> Path:
    if symbol in ASSIST_SYMBOLS:
        return main_path
    try:
        members = set(list_explore_symbols(main_conn))
    except sqlite3.Error:
        members = set()
    if symbol in members:
        return explore_db_path(main_path)
    return market_scan_db_path(main_path)


def _suggested_stop(conn: sqlite3.Connection, symbol: str, side: str, mark: Decimal) -> str | None:
    try:
        row = conn.execute(
            """
            SELECT atr_14 FROM market_technicals
            WHERE symbol=? AND timeframe='4h' AND atr_14 IS NOT NULL
            ORDER BY timestamp DESC LIMIT 1
            """,
            (symbol,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    try:
        atr = Decimal(str(row[0]))
    except (InvalidOperation, ValueError):
        return None
    if not atr.is_finite() or atr <= 0 or mark <= 0:
        return None
    delta = atr * _ATR_STOP_MULT
    stop = mark - delta if side == "long" else mark + delta
    if stop <= 0:
        return None
    return format(stop, "f")


def _resolve_suggested_stop(
    main_path: Path,
    main_conn: sqlite3.Connection,
    symbol: str,
    side: str,
    mark: Decimal,
) -> str | None:
    atr_path = _atr_db_path(main_path, main_conn, symbol)
    atr_conn = main_conn if atr_path.resolve() == main_path.resolve() else _open_ro(atr_path)
    if atr_conn is None:
        return None
    try:
        return _suggested_stop(atr_conn, symbol, side, mark)
    finally:
        if atr_conn is not main_conn:
            atr_conn.close()


def run_preview(
    main_path: Path,
    symbol: str,
    side: str,
    *,
    now_ms: int,
    reader: Any | None = None,
) -> dict[str, Any]:
    """Read-only review. Owns its SQLite connection and futures client."""
    if not main_path.is_file():
        return _unavailable_review()
    own_reader = reader is None
    client = reader
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_ro(main_path)
        if conn is None:
            return _unavailable_review()
        if client is None:
            client = _tag_live_reader(build_futures_client())
        if client is None:
            return _unavailable_review()
        client.assert_key_safe()
        mark = Decimal(str(client.mark_price(symbol)))
        stop = _resolve_suggested_stop(main_path, conn, symbol, side, mark)
        return review_symbol(
            main_path,
            symbol,
            side=side,
            stop=stop,
            reader=client,
            now_ms=now_ms,
        )
    finally:
        if conn is not None:
            conn.close()
        if own_reader:
            _close_client(client)


def _preview_worker(
    main_path: Path,
    symbol: str,
    side: str,
    *,
    now_ms: int,
    send: SendFn,
) -> None:
    started = time.monotonic()
    box: dict[str, Any] = {}

    def _run() -> None:
        http: httpx.Client | None = None
        client: Any = None
        try:
            http = httpx.Client(timeout=DEFAULT_TIMEOUT_S)
            client = _tag_live_reader(build_futures_client(client=http))
            box["review"] = run_preview(main_path, symbol, side, now_ms=now_ms, reader=client)
        except Exception as exc:  # noqa: BLE001 — never expose signed URLs or credentials
            logger.warning("quick preview unavailable (%s)", type(exc).__name__)
            box["error"] = type(exc).__name__
        finally:
            _close_client(client)
            _close_http(http)
            _release_preview_slot()

    worker_started = False
    try:
        worker = Thread(target=_run, name="jarvise-assist-quick-preview-run", daemon=True)
        worker.start()
        worker_started = True
        worker.join(PREVIEW_TIMEOUT_S)
        if worker.is_alive() or time.monotonic() - started > PREVIEW_TIMEOUT_S:
            send(_FAIL_CLOSED)
            return
        if "error" in box or "review" not in box:
            send(_FAIL_CLOSED)
            return
        text, markup = render_preview_message(symbol=symbol, side=side, review=box["review"])
        send(text, reply_markup=markup)
    except Exception as exc:  # noqa: BLE001
        logger.warning("quick preview send failed (%s)", type(exc).__name__)
        send(_FAIL_CLOSED)
        if not worker_started:
            _release_preview_slot()


def _list_worker(main_path: Path, *, now_ms: int, send: SendFn) -> None:
    try:
        symbols = list_preview_symbols(main_path, now_ms=now_ms)
        send("เลือกเหรียญสำหรับพรีวิว Quick อ่านอย่างเดียว", reply_markup=_symbol_keyboard(symbols))
    except Exception as exc:  # noqa: BLE001
        logger.warning("quick preview list unavailable (%s)", type(exc).__name__)
        send(_FAIL_CLOSED)


def handle_quick_preview_callback(
    conn: Any,
    data: str,
    *,
    send: SendFn,
    answer: AnswerFn,
    now_ms: int,
) -> dict[str, Any]:
    """Acknowledge immediately. Preview work never blocks the listener."""
    parts = (data or "").split(":")
    if not parts or parts[0] != "qp":
        answer(None)
        return {"ok": False, "reason": "bad_callback"}
    try:
        main_path = connection_path(conn)
    except RuntimeError:
        answer(None)
        send(_FAIL_CLOSED)
        return {"ok": False, "reason": "no_db"}

    op = parts[1] if len(parts) > 1 else ""
    if op in {"", "m"}:
        answer(None)
        try:
            Thread(
                target=_list_worker,
                args=(main_path,),
                kwargs={"now_ms": now_ms, "send": send},
                name="jarvise-assist-quick-preview-list",
                daemon=True,
            ).start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("quick preview list start failed (%s)", type(exc).__name__)
            send(_FAIL_CLOSED)
            return {"ok": False, "reason": "unavailable"}
        return {"ok": True, "step": "list"}

    if op == "s" and len(parts) == 3 and _SYMBOL_RE.fullmatch(parts[2]):
        answer(None)
        send(f"{parts[2]} · เลือกฝั่งสำหรับพรีวิวอ่านอย่างเดียว", reply_markup=_side_keyboard(parts[2]))
        return {"ok": True, "step": "side", "symbol": parts[2]}

    preview_ok = (
        op in {"p", "r"}
        and len(parts) == 4
        and _SYMBOL_RE.fullmatch(parts[2])
        and parts[3] in {"long", "short"}
    )
    if preview_ok:
        global _preview_active
        with _preview_slots:
            if _preview_active >= PREVIEW_WORKERS:
                answer("กำลังทำพรีวิวอยู่")
                return {"ok": False, "reason": "busy"}
            _preview_active += 1
        answer(None)
        send("กำลังทำพรีวิว Quick…")
        try:
            Thread(
                target=_preview_worker,
                args=(main_path, parts[2], parts[3]),
                kwargs={"now_ms": now_ms, "send": send},
                name="jarvise-assist-quick-preview",
                daemon=True,
            ).start()
        except Exception as exc:  # noqa: BLE001
            _release_preview_slot()
            logger.warning("quick preview start failed (%s)", type(exc).__name__)
            send(_FAIL_CLOSED)
            return {"ok": False, "reason": "unavailable"}
        return {"ok": True, "step": "preview", "symbol": parts[2], "side": parts[3]}

    answer(None)
    send("คำสั่งไม่รู้จัก")
    return {"ok": False, "reason": "bad_callback"}
