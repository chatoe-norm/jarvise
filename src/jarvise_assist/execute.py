"""Owner-confirm assist execution. Writes only with the trade key when gated on."""

from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import replace as dc_replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from typing import Any, NamedTuple, ParamSpec, TypeVar, cast
from urllib.parse import urlencode

import httpx

from jarvise_assist import ASSIST_TIMEFRAME
from jarvise_assist.exec_outcome import (
    OrderOutcome,
    QueryFillResult,
    QueryResultKind,
    StopVerifyResult,
    classify_order_body,
    executed_qty,
    is_clear_rejection_code,
    verify_our_stop,
)
from jarvise_assist.exec_outcome import (
    query_fill_after_unknown as _query_fill_tri,
)
from jarvise_assist.exit_log import log_card, record_intent_action
from jarvise_assist.futures import (
    FAPI_BASE,
    FuturesPosition,
    SymbolFilters,
    build_futures_client,
    find_protective_stop,
    is_protective_stop,
    order_stop_price,
    order_type,
    protective_stop_coverage,
    protective_stop_covered_qty,
)
from jarvise_assist.keyboard import (
    entry_confirm_keyboard,
    menu_close_refresh_keyboard,
    menu_exit_confirm_keyboard,
    menu_exit_reduce_confirm_keyboard,
    move_stop_keyboard,
    partial_be_keyboard,
    progress_keyboard,
)
from jarvise_assist.main_backup_tp import backup_tp_price
from jarvise_assist.main_universe import (
    MSG_UNIVERSE_UNAVAILABLE,
    covers_main_watch,
    is_main_assist_symbol,
    main_universe_unavailable,
)
from jarvise_assist.messages import (
    _fmt_price_tick,
    fmt_price,
    fmt_price_display,
    fmt_qty,
    format_move_stop_advice,
    format_signal_message,
    progress_alert_after_tap,
)
from jarvise_assist.pause import is_paused
from jarvise_assist.quick_live.main_sweep import (
    QuickSweepReadError,
    quick_sweep_exempt_ids,
    quick_sweep_exemption_on,
    without_exempt_ids,
)
from jarvise_assist.quick_live.sampler import schedule_confirm_sample
from jarvise_assist.quick_tags import MSG_QUICK_OPEN, quick_symbols
from jarvise_assist.shared_admission import (
    AdmissionSnap,
    admission_mode,
    algo_block_reason,
    count_open_algos,
    entry_algo_slots,
    fold_headroom,
    read_entry_headroom,
    release_main_reservation,
    reserve_main_entry,
    window_hold_alert_ms,
)
from jarvise_assist.sizing import (
    MAX_LEVERAGE,
    ExistingIdea,
    SignalCandidate,
    SizedSignal,
    admit_signals,
    analysis_is_fresh,
    assign_shared_leverage,
    below_min_notional,
    cap_requote_qty,
    chase_exceeded,
    floor_to_step,
    passes_signal_floor,
    portfolio_risk_cap_pct,
    real_stop_loss_usdt,
    round_level_to_tick,
    size_signal,
    sized_real_risk_usdt,
)
from jarvise_assist.store import (
    advice_already_sent,
    cancel_exec_intent,
    claim_exec_intent,
    claim_exec_intent_for_recovery,
    decline_exec_intent,
    ensure_settings,
    finish_exec_intent,
    get_exec_intent,
    get_signal,
    get_watch_position,
    insert_exec_intent,
    insert_exec_log,
    latest_seen_idea,
    list_recoverable_exec_intents,
    mark_signal_taken,
    now_ms,
    renew_exec_recovery_lease,
    set_exec_intent_message_id,
    set_exec_intent_ref,
    symbol_has_in_flight_exec,
    update_exec_intent_preview,
)
from jarvise_assist.trail_advice import (
    current_trail_advice,
    trail_candles_since_ms,
    uses_legacy_main_trail,
)
from jarvise_assist.venue_window import (
    VENUE_WINDOW_MSG,
    gate_signed_write,
    restamp_main_row,
    row_in_scope,
    watch_row_id,
)
from jarvise_exchange.binance_spot import (
    BinanceAuth,
    load_private_key_pem,
    sign_payload,
)
from jarvise_ingest.db import load_candles_in_range, load_latest_analysis
from jarvise_ingest.http import ProviderError
from jarvise_risk.caps import kill_switch_state

logger = logging.getLogger(__name__)

DEMO_FAPI_BASE = "https://demo-fapi.binance.com"
SAPI_BASE = "https://api.binance.com"
PREVIEW_TTL_MS = 120_000
MOVE_STOP_TTL_MS = 10 * 60_000
TRADE_KEY_CACHE_MS = 10 * 60_000
CLIENT_ID_MAX = 36
MSG_MOVE_STOP_BUFFER = "stop ใหม่ใกล้ราคาเกินไป — ไม่เลื่อน"
MSG_MOVE_STOP_NO_ADVICE = "ตอนนี้ไม่มี stop แนะนำแล้ว — ไม่เลื่อน"
MSG_MOVE_STOP_UNKNOWN = "ไม่แน่ใจว่าวาง stop ใหม่สำเร็จ — ยังไม่ยกเลิก stop เดิม"
MSG_MOVE_STOP_UNKNOWN_OLD_OK = "ไม่แน่ใจว่าวาง stop ใหม่สำเร็จ — stop เดิมยังอยู่ เช็ก Open Orders"
MSG_MOVE_STOP_KEEP = "เลื่อน stop ไม่ได้ — stop เดิมยังอยู่"
MSG_MOVE_STOP_TWO = "⚠️ ยกเลิก stop เดิมไม่ได้ — ตอนนี้มี 2 stop (ไม่อันตราย, reduce-only) เช็ก Open Orders"

MSG_OFF = "ปิดอยู่"
MSG_EXPIRED = "หมดเวลา — กดเหรียญใหม่"
MSG_MOVE_STOP_EXPIRED = "หมดเวลา — รอคำแนะนำรอบถัดไป หรือดู 📋 ไม้ที่ถืออยู่"
MSG_MARK_PASSED = "ราคาผ่านจุดนี้แล้ว"
MSG_ALREADY_CLOSED = "ไม้นี้ปิดไปแล้ว"
MSG_EXIT_POSITION_CHANGED = "ไม้เปลี่ยนไปจากตอนที่แนะนำ — ไม่ปิด ดู 📋 ไม้ที่ถืออยู่"
MSG_KILL = "kill switch เปิดอยู่ — ไม่ส่งคำสั่ง"
MSG_KEY_REFUSED = "คีย์เทรดไม่ปลอดภัย — ไม่ส่งคำสั่ง"
MSG_NO_TRADE_KEY = "ยังไม่มีคีย์เทรด — ไม่ส่งคำสั่ง"
MSG_TRADE_FILE_MISSING = "หาไฟล์คีย์เทรดไม่เจอ"
MSG_TRADE_REUSES_READ = "คีย์เทรดซ้ำกับคีย์อ่าน — ไม่ส่งคำสั่ง"
MSG_TRADE_PEM_FAILED = "โหลดคีย์เทรดไม่ได้"
MSG_ONE_WAY = "บัญชีต้องเป็น one-way mode"
MSG_MULTI_ASSETS = "บัญชีต้องปิด Multi-Assets (Single-Asset เท่านั้น)"
MSG_ACCOUNT_MODE_UNREADABLE = "อ่านโหมดบัญชีไม่ได้ — ไม่ส่งคำสั่ง"
MSG_MODE_UNREADABLE = "อ่านโหมดบัญชีไม่ได้ — ยังไม่ส่งคำสั่ง"
MSG_PREORDER_MOVE = "อ่าน Binance ไม่ได้ — ยังไม่ได้ส่งคำสั่ง รอคำแนะนำรอบถัดไป หรือดู 📋 ไม้ที่ถืออยู่"
MSG_PREORDER_EXIT = "อ่าน Binance ไม่ได้ — ยังไม่ได้ส่งคำสั่ง ดู 📋 ไม้ที่ถืออยู่"
MSG_MOVE_STOP_OLD_UNREADABLE = "เลื่อน stop ไม่ได้ — ยืนยัน stop เดิมไม่ได้ — เช็กในแอป"
MSG_CANCELLED = "ยกเลิกแล้ว"
OWNER_CLOSING_ORDER_NOTE = "✋ คุณตั้งเอง — จะยังค้างอยู่ ลบในแอป"
OWNER_CLOSING_HEADER = "stop/TP ที่คุณตั้งเอง (บอทจะไม่ยกเลิก):"
# Confirm-card copy when JARVISE_ASSIST_CANCEL_OWNER=on (after-close / leftover lists keep NOTE above).
OWNER_CLOSING_HEADER_WILL_CANCEL = "stop/TP ที่คุณตั้งเอง (หลังปิดหมด บอทจะยกเลิกให้):"
OWNER_CLOSING_ORDER_NOTE_WILL_CANCEL = "✋ คุณตั้งเอง — หลังปิดหมดบอทจะยกเลิก"
MSG_MENU_EXIT_EXPIRED = "หมดเวลา — กด 🔄 อัปเดต หรือเปิด 📋 ไม้ที่ถืออยู่ใหม่"
MSG_MENU_LIVE_ONLY = "ปุ่มปิดไม้ใช้ได้เฉพาะโหมดเงินจริง — ยังไม่ได้ส่งคำสั่ง ปิดในแอป Binance"
MSG_MENU_POSITION_CHANGED = "ไม้เปลี่ยนไป — ไม่ปิด"
MSG_REDUCE_FLAG_OFF = "ปุ่มปิดครึ่งปิดอยู่ — ยังไม่ได้ส่งคำสั่ง"
MSG_PARTIAL_BE_FLAG_OFF = "ปุ่มเลื่อน stop ปิดครึ่งปิดอยู่ — ยังไม่ได้ส่งคำสั่ง"
MSG_REDUCE_DUST = "ปิดครึ่งไม่ได้ — ส่วนที่เหลือจะต่ำกว่าขั้นต่ำ · ยังไม่ได้ส่งคำสั่ง"
MSG_STOP_COVERAGE_READ_FAIL = "อ่าน stop ไม่ได้ — ตรวจในแอป"
MSG_PARTIAL_BE_BUFFER = "🛡 ยังเลื่อนไป BE ไม่ได้ — ราคายังไม่ห่างพอ"
MSG_PARTIAL_BE_NOT_TIGHTER = "🛡 ยังเลื่อนไป BE ไม่ได้ — stop ตอนนี้กระชับกว่า BE แล้ว"
MSG_PARTIAL_BE_NO_STOP = "🛡 ยังเลื่อนไป BE ไม่ได้ — ไม่มี stop ที่ลงทะเบียน"
MSG_PARTIAL_BE_TICK = "🛡 ยังเลื่อนไป BE ไม่ได้ — tick นี้วาง BE ฝั่งกำไรไม่ได้"
MSG_PARTIAL_BE_ORDERS_READ_FAIL = "🛡 ยังเลื่อนไป BE ไม่ได้ — อ่าน stop ไม่ได้"
MSG_REDUCE_FILTERS_READ_FAIL = "✂️ ปิดครึ่งไม่ได้ — อ่านขั้นต่ำของ Binance ไม่ได้"
MSG_STOP_CLOSED = "วาง stop ไม่ได้ — ปิดไม้แล้วเพื่อความปลอดภัย"
MSG_TP_KEEP = "เข้าแล้วและมี stop — วาง TP ไม่ได้ ตั้งเองได้"
MSG_HANDLER_ERROR = "ทำคำสั่งไม่สำเร็จ — ลองใหม่หรือปิดเอง"
MSG_BINANCE_RETRY = "อ่าน Binance ไม่ได้ — ลองใหม่อีกครั้ง"
MSG_BINANCE_NOT_SENT = "อ่าน Binance ไม่ได้ — ยังไม่ได้ส่งคำสั่ง กดเหรียญใหม่เพื่อดู preview ใหม่"
MSG_OUTCOME_UNKNOWN = "ผลคำสั่งยังไม่ทราบ บอทจะตรวจต่อ ดู 📋 ไม้ที่ถืออยู่"
MSG_ORDER_NOT_FOUND = "ไม่พบคำสั่งบน Binance"


def msg_stop_unverifiable(*, symbol: str, qty: Decimal, stop: Decimal) -> str:
    """Filled, but the stop read-back is unreadable after a success response with an algo id."""
    return (
        f"⚠️ {symbol.upper()} qty {fmt_qty(qty)} stop {fmt_price_display(stop)} "
        "เปิดแอปเช็ก stop ตอนนี้ — บอทจะตรวจซ้ำภายใน 5 นาที"
    )


MSG_RECOVER_STALE_UNREADABLE = (
    "⚠️ ตรวจ {symbol} ไม่ได้มา 2 ชม. — เปิดแอปเช็ก position และ stop; บอทจะปลดการกันเหรียญนี้เองเมื่ออ่าน Binance ได้"
)
MSG_RECOVER_SIDE_MISMATCH = "position {symbol} ไม่ตรงกับไม้นี้ — บอทไม่แตะ"
MSG_RECOVER_MOVE_STOP_FAILED = "เลื่อน stop ไม่สำเร็จ — ไม่ได้ยกเลิก stop เดิม"
MSG_CANCEL_OLD_FAILED = "⚠️ ยกเลิก stop/TP เดิมไม่สำเร็จ — ลบในแอป"
MSG_REOPEN_LEFTOVERS = "⚠️ ไม้กลับมาแล้ว — คำสั่งค้างยังอยู่ ลบในแอป"
MSG_RECOVER_LEFTOVER_GIVE_UP = "⚠️ มี stop/TP ค้างอยู่บน {symbol} (บอทหรือคุณตั้งเอง) — ลบในแอปก่อน"
_BANGKOK = timezone(timedelta(hours=7))
_STOP_TAGS = ("slr", "sl0", "sl1")
_FINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED"})
RECOVER_STALE_MS = 10 * 60_000
RECOVER_LEASE_MS = 4 * 60_000
RECOVER_PASS_BUDGET_S = 90.0
RECOVER_MAX_AGE_MS = 2 * 60 * 60_000
RECOVER_NOT_FOUND_SPAN_MS = 15 * 60_000
RECOVER_NOT_FOUND_PASSES = 3


def _bkk_hhmm(created_at_ms: int) -> str:
    return datetime.fromtimestamp(int(created_at_ms) / 1000, tz=_BANGKOK).strftime("%H:%M")


def _order_is_final(order: dict[str, Any] | None) -> bool:
    if not isinstance(order, dict):
        return False
    return str(order.get("status") or "").upper() in _FINAL_ORDER_STATUSES


def msg_recover_true_state(
    *,
    symbol: str,
    created_at_ms: int,
    order_text: str,
    position_text: str,
    stop_verified: bool,
    position_open: bool,
) -> str:
    """One read-only report after 2h. An open position with no proven stop says so."""
    stop_text = "ยืนยันแล้ว" if stop_verified else "ไม่มี"
    if position_open and not stop_verified:
        stop_text = "ไม่มี (position ไม่มี stop)"
    return (
        f"⚠️ {symbol.upper()} คำสั่งเมื่อ {_bkk_hhmm(created_at_ms)}: "
        f"order {order_text}, position {position_text}, stop {stop_text} "
        "— บอทหยุดติดตามแล้ว เช็กในแอป"
    )


def msg_cancel_old_failed(client_ids: list[str]) -> str:
    ids = ", ".join(client_ids)
    return f"{MSG_CANCEL_OLD_FAILED} {ids}"


def msg_reopen_leftovers(client_ids: list[str] | None = None) -> str:
    """Position reappeared during leftover cancel — orders were not (fully) attempted."""
    ids = [c for c in (client_ids or []) if c]
    if ids:
        return f"{MSG_REOPEN_LEFTOVERS} {', '.join(ids)}"
    return MSG_REOPEN_LEFTOVERS


_TRADE_AUTH_REASON_TH: dict[str, str] = {
    "no_key": MSG_NO_TRADE_KEY,
    "no_path": MSG_NO_TRADE_KEY,
    "file_missing": MSG_TRADE_FILE_MISSING,
    "reuses_read_key": MSG_TRADE_REUSES_READ,
    "pem_load_failed": MSG_TRADE_PEM_FAILED,
}

SendFn = Callable[..., Any]
EditFn = Callable[..., Any]
AnswerFn = Callable[..., Any]

_trade_key_ok_until_ms: int = 0
_trade_key_ok: bool = False


def assist_execute_mode() -> str:
    raw = (os.environ.get("JARVISE_ASSIST_EXECUTE") or "off").strip().lower()
    if raw in {"testnet", "live"}:
        return raw
    return "off"


def assist_reduce_enabled() -> bool:
    """JARVISE_ASSIST_REDUCE=on (strip/lower). Still requires EXECUTE=live at the call site."""
    return (os.environ.get("JARVISE_ASSIST_REDUCE") or "off").strip().lower() == "on"


def assist_cancel_owner_enabled() -> bool:
    """JARVISE_ASSIST_CANCEL_OWNER=on (strip/lower). Independent of REDUCE; default off."""
    return (os.environ.get("JARVISE_ASSIST_CANCEL_OWNER") or "off").strip().lower() == "on"


def quick_execute_enabled() -> bool:
    """JARVISE_QUICK_EXECUTE=on and EXECUTE in {testnet, live}. Independent of main enabled (D5)."""
    from jarvise_assist.quick_execute import quick_execute_enabled as _qe

    return _qe()


def execution_buttons_enabled(conn: Any) -> bool:
    if assist_execute_mode() == "off":
        return False
    return bool(ensure_settings(conn).get("enabled"))


def protective_buttons_enabled(_conn: Any) -> bool:
    """Move-stop / exit taps: execute mode only (assistant may be off)."""
    return assist_execute_mode() != "off"


def trade_auth_reason_th(reason: str | None) -> str:
    """Map typed resolve_trade_auth failure reasons to Thai owner copy."""
    if reason is None:
        return MSG_NO_TRADE_KEY
    return _TRADE_AUTH_REASON_TH.get(reason, MSG_NO_TRADE_KEY)


def resolve_trade_auth() -> tuple[BinanceAuth | None, str | None]:
    """Trade key only. Never falls back to the read-only assist key.

    Returns (auth, None) on success, or (None, reason) with one of:
    no_key, no_path, file_missing, reuses_read_key, pem_load_failed.
    """
    api_key = (os.environ.get("BINANCE_TRADE_API_KEY") or "").strip()
    if not api_key:
        return None, "no_key"
    key_path = (os.environ.get("BINANCE_TRADE_PRIVATE_KEY_PATH") or "").strip()
    if not key_path:
        return None, "no_path"
    read_key = (os.environ.get("BINANCE_API_KEY") or "").strip()
    read_path = (os.environ.get("BINANCE_API_PRIVATE_KEY_PATH") or "").strip()
    if (read_key and api_key == read_key) or (read_path and key_path == read_path):
        logger.error("trade key reuses the read-only BINANCE_API_* key; refusing to trade")
        return None, "reuses_read_key"
    path = Path(key_path)
    if not path.is_file():
        logger.error("BINANCE_TRADE_PRIVATE_KEY_PATH file missing (path=%s)", "set")
        return None, "file_missing"
    passphrase = os.environ.get("BINANCE_TRADE_PRIVATE_KEY_PASSPHRASE") or None
    try:
        private_key = load_private_key_pem(path, passphrase=passphrase)
    except Exception:  # noqa: BLE001
        logger.exception("BINANCE_TRADE_PRIVATE_KEY_PATH pem load failed (path=%s)", "set")
        return None, "pem_load_failed"
    return BinanceAuth(api_key=api_key, private_key=private_key), None


def trade_base_url(mode: str | None = None) -> str:
    m = mode if mode is not None else assist_execute_mode()
    if m == "testnet":
        return DEMO_FAPI_BASE
    return FAPI_BASE


def client_order_id(intent_id: str, step: str) -> str:
    """jv- prefix + short intent + step, within Binance 36-char limit."""
    short = intent_id.replace("aei_", "")[:12]
    raw = f"jv-{short}-{step}"
    return raw[:CLIENT_ID_MAX]


class TradeClientError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        binance_code: int | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.binance_code = binance_code
        self.body = body or {}


class VenueWindowRefused(TradeClientError):
    """Signed write refused before any HTTP. Callers treat this as a failed write."""

    def __init__(self, message: str = VENUE_WINDOW_MSG) -> None:
        super().__init__(message)
        self.venue_window_refused = True


class BinanceTradeClient:
    """Signed futures client for assist writes. Separate from the read-only client."""

    def __init__(
        self,
        auth: BinanceAuth,
        *,
        client: httpx.Client | None = None,
        base_url: str | None = None,
        sapi_base: str = SAPI_BASE,
    ) -> None:
        self._auth = auth
        self._client = client
        self._base_url = (base_url or trade_base_url()).rstrip("/")
        self._sapi_base = sapi_base.rstrip("/")
        self._exchange_info: dict[str, Any] | None = None
        self._filters: dict[str, SymbolFilters] = {}

    @property
    def api_key(self) -> str:
        return self._auth.api_key

    @property
    def base_url(self) -> str:
        return self._base_url

    def _sign_params(self, params: dict[str, Any]) -> dict[str, Any]:
        merged = {k: v for k, v in params.items() if v is not None}
        merged["timestamp"] = int(time.time() * 1000)
        query = urlencode(merged)
        # Raw signature: httpx encodes params once. signature_for_query is already
        # percent-encoded for Ed25519 and would be encoded twice (sapi rejects, -1022).
        merged["signature"] = sign_payload(self._auth, query)
        return merged

    def _headers(self) -> dict[str, str]:
        return {"X-MBX-APIKEY": self._auth.api_key}

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        base: str | None = None,
    ) -> tuple[int, dict[str, Any] | list[Any] | Any]:
        refusal = gate_signed_write(method, path, params)
        if refusal is not None:
            raise VenueWindowRefused(refusal)
        root = (base or self._base_url).rstrip("/")
        signed = self._sign_params(dict(params or {}))
        url = f"{root}{path}"
        http = self._client or httpx.Client(timeout=20.0)
        owns = self._client is None
        try:
            resp = http.request(method, url, params=signed, headers=self._headers())
        finally:
            if owns:
                http.close()
        try:
            body: Any = resp.json()
        except Exception:  # noqa: BLE001
            body = {"raw": resp.text[:200]}
        return resp.status_code, body

    def _raise_if_error(
        self,
        status: int,
        body: Any,
        *,
        allow_codes: set[int] | None = None,
    ) -> dict[str, Any] | list[Any] | Any:
        code = None
        if isinstance(body, dict) and "code" in body and body.get("code") not in (None, 0, "0"):
            try:
                code = int(body["code"])
            except Exception:  # noqa: BLE001
                code = None
            # Algo endpoints (e.g. DELETE /fapi/v1/algoOrder) answer success as {"code": 200, "msg": "success"}.
            if code == 200 and status < 400:
                return body
            if allow_codes and code in allow_codes:
                return body
            raise TradeClientError(
                str(body.get("msg") or body.get("code") or "binance error"),
                http_status=status,
                binance_code=code,
                body=body if isinstance(body, dict) else {},
            )
        if status >= 400:
            raise TradeClientError(
                f"http {status}",
                http_status=status,
                binance_code=code,
                body=body if isinstance(body, dict) else {},
            )
        return body

    def signed_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        status, body = self._request("GET", path, params)
        return self._raise_if_error(status, body)

    def signed_post(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        allow_codes: set[int] | None = None,
    ) -> Any:
        status, body = self._request("POST", path, params)
        return self._raise_if_error(status, body, allow_codes=allow_codes)

    def signed_delete(self, path: str, params: dict[str, Any] | None = None) -> Any:
        status, body = self._request("DELETE", path, params)
        return self._raise_if_error(status, body)

    def assert_trade_key_safe(self, *, mode: str | None = None) -> dict[str, Any]:
        """Live: futures on, withdrawals off, IP restricted. Testnet skips sapi."""
        global _trade_key_ok, _trade_key_ok_until_ms
        m = mode if mode is not None else assist_execute_mode()
        if m == "testnet":
            return {"ok": True, "skipped": "testnet"}
        now = now_ms()
        if _trade_key_ok and now < _trade_key_ok_until_ms:
            return {"ok": True, "cached": True}
        status, body = self._request(
            "GET",
            "/sapi/v1/account/apiRestrictions",
            base=self._sapi_base,
        )
        payload = self._raise_if_error(status, body)
        if not isinstance(payload, dict):
            raise TradeClientError("unexpected apiRestrictions")
        reasons: list[str] = []
        if not bool(payload.get("enableFutures")):
            reasons.append("enableFutures=false")
        if bool(payload.get("enableWithdrawals")):
            reasons.append("enableWithdrawals=true")
        if not bool(payload.get("ipRestrict")):
            reasons.append("ipRestrict=false")
        if reasons:
            _trade_key_ok = False
            raise TradeClientError("; ".join(reasons), body=payload)
        _trade_key_ok = True
        _trade_key_ok_until_ms = now + TRADE_KEY_CACHE_MS
        return {"ok": True}

    def assert_account_modes(self) -> None:
        try:
            dual = self.signed_get("/fapi/v1/positionSide/dual")
            multi = self.signed_get("/fapi/v1/multiAssetsMargin")
        except TradeClientError as exc:
            if str(exc) in {MSG_ONE_WAY, MSG_MULTI_ASSETS, MSG_MODE_UNREADABLE}:
                raise
            raise TradeClientError(MSG_MODE_UNREADABLE) from exc
        except Exception as exc:  # noqa: BLE001
            raise TradeClientError(MSG_MODE_UNREADABLE) from exc
        if not isinstance(dual, dict) or type(dual.get("dualSidePosition")) is not bool:
            raise TradeClientError(MSG_MODE_UNREADABLE, body=dual if isinstance(dual, dict) else {})
        if dual["dualSidePosition"] is True:
            raise TradeClientError(MSG_ONE_WAY, body=dual)
        if not isinstance(multi, dict) or type(multi.get("multiAssetsMargin")) is not bool:
            raise TradeClientError(MSG_MODE_UNREADABLE, body=multi if isinstance(multi, dict) else {})
        if multi["multiAssetsMargin"] is True:
            raise TradeClientError(MSG_MULTI_ASSETS, body=multi)

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        payload = self.signed_get("/fapi/v3/balance")
        if not isinstance(payload, list):
            return Decimal("0"), Decimal("0")
        for row in payload:
            if str(row.get("asset") or "") == "USDT":
                balance = Decimal(str(row.get("balance") or "0"))
                raw_avail = row.get("availableBalance")
                available = balance if raw_avail in (None, "") else Decimal(str(raw_avail))
                return balance, available
        return Decimal("0"), Decimal("0")

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        params = {"symbol": symbol} if symbol else None
        payload = self.signed_get("/fapi/v3/positionRisk", params)
        if not isinstance(payload, list):
            raise TradeClientError("unexpected positionRisk")
        out: list[FuturesPosition] = []
        for row in payload:
            amt = Decimal(str(row.get("positionAmt") or "0"))
            if amt == 0:
                continue
            update_raw = row.get("updateTime")
            update_ms = int(update_raw) if update_raw not in (None, "") else None
            out.append(
                FuturesPosition(
                    symbol=str(row.get("symbol") or "").upper(),
                    position_side=str(row.get("positionSide") or "BOTH").upper(),
                    position_amt=amt,
                    entry_price=Decimal(str(row.get("entryPrice") or "0")),
                    mark_price=Decimal(str(row.get("markPrice") or "0")),
                    update_time_ms=update_ms,
                )
            )
        return out

    def mark_price(self, symbol: str) -> Decimal:
        payload = self.signed_get("/fapi/v1/premiumIndex", {"symbol": symbol.upper()})
        if not isinstance(payload, dict):
            raise TradeClientError("unexpected premiumIndex")
        return Decimal(str(payload.get("markPrice") or "0"))

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        sym = symbol.upper()
        cached = self._filters.get(sym)
        if cached is not None:
            return cached
        if self._exchange_info is None:
            info = self.signed_get("/fapi/v1/exchangeInfo")
            if not isinstance(info, dict):
                raise TradeClientError("unexpected exchangeInfo")
            self._exchange_info = info
        row = None
        for item in self._exchange_info.get("symbols") or []:
            if isinstance(item, dict) and str(item.get("symbol") or "").upper() == sym:
                row = item
                break
        if row is None:
            raise TradeClientError(f"exchangeInfo missing {symbol}")
        step = Decimal("1")
        min_qty = Decimal("0")
        min_notional = Decimal("0")
        tick_size = Decimal("0.01")
        for filt in row.get("filters") or []:
            ftype = str(filt.get("filterType") or "")
            if ftype == "LOT_SIZE":
                step = Decimal(str(filt.get("stepSize") or "1"))
                min_qty = Decimal(str(filt.get("minQty") or "0"))
            elif ftype in {"MIN_NOTIONAL", "NOTIONAL"}:
                raw = filt.get("notional")
                if raw is None:
                    raw = filt.get("minNotional")
                min_notional = Decimal(str(raw or "0"))
            elif ftype == "PRICE_FILTER":
                tick_size = Decimal(str(filt.get("tickSize") or "0.01"))
        filters = SymbolFilters(
            step_size=step,
            min_qty=min_qty,
            min_notional=min_notional,
            tick_size=tick_size,
        )
        self._filters[sym] = filters
        return filters

    def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"algoType": "CONDITIONAL"}
        if symbol:
            params["symbol"] = symbol
        payload = self.signed_get("/fapi/v1/openAlgoOrders", params)
        if isinstance(payload, list):
            return list(payload)
        if strict:
            raise TradeClientError("unexpected openAlgoOrders payload", body=payload)
        return []

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        params = {"symbol": symbol} if symbol else None
        payload = self.signed_get("/fapi/v1/openOrders", params)
        if isinstance(payload, list):
            return list(payload)
        if strict:
            raise TradeClientError(
                "unexpected openOrders payload",
                body=payload if isinstance(payload, dict) else {},
            )
        return []

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return [*self.open_orders(symbol=symbol), *self.open_algo_orders(symbol=symbol)]

    def set_isolated(self, symbol: str) -> Any:
        # Binance may return code 200 on success, or -4046 when already isolated.
        return self.signed_post(
            "/fapi/v1/marginType",
            {"symbol": symbol.upper(), "marginType": "ISOLATED"},
            allow_codes={200, -4046},
        )

    def query_order_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        body = self.signed_get(
            "/fapi/v1/order",
            {"symbol": symbol.upper(), "origClientOrderId": client_id},
        )
        if not isinstance(body, dict):
            raise TradeClientError("unexpected order query response")
        return body

    def find_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any] | None:
        for order in self.open_algo_orders(symbol=symbol):
            cid = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
            if cid == client_id:
                return order
        return None

    def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        body = self.signed_get(
            "/fapi/v1/algoOrder",
            {"symbol": symbol.upper(), "clientAlgoId": client_id},
        )
        if not isinstance(body, dict):
            raise TradeClientError("unexpected algoOrder query response")
        return body

    def set_leverage(self, symbol: str, leverage: int) -> Any:
        return self.signed_post(
            "/fapi/v1/leverage",
            {"symbol": symbol.upper(), "leverage": int(leverage)},
        )

    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        reduce_only: bool = False,
        client_id: str,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "type": "MARKET",
            "quantity": format(qty, "f"),
            "newClientOrderId": client_id,
            "newOrderRespType": "RESULT",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        body = self.signed_post("/fapi/v1/order", params)
        if not isinstance(body, dict):
            raise TradeClientError("unexpected order response")
        return body

    def place_algo_stop(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        trigger: Decimal,
        order_type: str,
        client_id: str,
    ) -> dict[str, Any]:
        params = {
            "algoType": "CONDITIONAL",
            "symbol": symbol.upper(),
            "side": side.upper(),
            "positionSide": "BOTH",
            "type": order_type,
            "triggerPrice": format(trigger, "f"),
            "quantity": format(qty, "f"),
            "reduceOnly": "true",
            "workingType": "MARK_PRICE",
            "clientAlgoId": client_id,
        }
        body = self.signed_post("/fapi/v1/algoOrder", params)
        if not isinstance(body, dict):
            raise TradeClientError("unexpected algoOrder response")
        return body

    def cancel_algo(self, *, symbol: str, algo_id: str | int) -> Any:
        return self.signed_delete(
            "/fapi/v1/algoOrder",
            {"symbol": symbol.upper(), "algoId": algo_id},
        )

    def cancel_algo_by_client_id(self, *, symbol: str, client_algo_id: str) -> Any:
        return self.signed_delete(
            "/fapi/v1/algoOrder",
            {"symbol": symbol.upper(), "clientAlgoId": client_algo_id},
        )

    def cancel_order(self, *, symbol: str, order_id: str | int) -> Any:
        """DELETE a regular (non-algo) order. Never send this id to /fapi/v1/algoOrder."""
        return self.signed_delete(
            "/fapi/v1/order",
            {"symbol": symbol.upper(), "orderId": order_id},
        )

    def realized_pnl_for_order(self, *, symbol: str, order_id: Any) -> Decimal:
        trades = self.signed_get(
            "/fapi/v1/userTrades",
            {"symbol": symbol.upper(), "orderId": order_id},
        )
        if not isinstance(trades, list):
            return Decimal("0")
        total = Decimal("0")
        for row in trades:
            total += Decimal(str(row.get("realizedPnl") or "0"))
        return total


def build_trade_client(
    *,
    http_client: httpx.Client | None = None,
    auth: BinanceAuth | None = None,
    base_url: str | None = None,
) -> tuple[BinanceTradeClient | None, str | None]:
    if auth is not None:
        return BinanceTradeClient(auth, client=http_client, base_url=base_url or trade_base_url()), None
    resolved, reason = resolve_trade_auth()
    if resolved is None:
        return None, reason
    return (
        BinanceTradeClient(resolved, client=http_client, base_url=base_url or trade_base_url()),
        None,
    )


def reset_trade_key_cache() -> None:
    global _trade_key_ok, _trade_key_ok_until_ms
    _trade_key_ok = False
    _trade_key_ok_until_ms = 0


def _kill_blocks() -> bool:
    return bool(kill_switch_state(strict=True)["engaged"])


# When True, audit-log write failures warn and continue (entry post-send path, Main and Quick).
_BEST_EFFORT_EXEC_LOG: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_best_effort_exec_log", default=False
)

# Stop client ids attempted in this entry or recovery call. None outside those calls.
# Recorded before the audit insert so a failed write still reaches exact-id lookup.
_ATTEMPTED_STOP_IDS: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "_attempted_stop_ids", default=None
)
_STOP_ATTEMPT_STEPS = frozenset({"stop", "recover_slr"})
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _with_attempted_stops(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Fresh stop-id set for one entry or recovery call. Reset so intents cannot leak."""

    @wraps(fn)
    def _wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        token = _ATTEMPTED_STOP_IDS.set(set())
        try:
            return fn(*args, **kwargs)
        finally:
            _ATTEMPTED_STOP_IDS.reset(token)

    return _wrapped


def _remember_attempted_stop(step: str, client_order_id: str | None) -> None:
    if step not in _STOP_ATTEMPT_STEPS or not client_order_id:
        return
    attempted = _ATTEMPTED_STOP_IDS.get()
    if attempted is None:
        return
    attempted.add(client_order_id)


def _log_write(
    conn: Any,
    *,
    intent_id: str,
    step: str,
    endpoint: str,
    client_order_id: str | None = None,
    http_status: int | None = None,
    binance_code: int | None = None,
    order_or_algo_id: str | None = None,
    created_at_ms: int | None = None,
) -> None:
    _remember_attempted_stop(step, client_order_id)
    try:
        insert_exec_log(
            conn,
            intent_id=intent_id,
            step=step,
            endpoint=endpoint,
            client_order_id=client_order_id,
            http_status=http_status,
            binance_code=binance_code,
            order_or_algo_id=str(order_or_algo_id) if order_or_algo_id is not None else None,
            created_at_ms=created_at_ms,
        )
    except Exception as exc:  # noqa: BLE001 — entry post-send: never abort protection for audit
        if _BEST_EFFORT_EXEC_LOG.get():
            logger.warning(
                "exec log write failed step=%s intent=%s type=%s",
                step,
                intent_id,
                type(exc).__name__,
            )
            return
        raise


def _log_exchange_error(
    conn: Any,
    exc: BaseException,
    *,
    intent_id: str,
    step: str,
    endpoint: str,
    client_order_id: str | None = None,
    order_or_algo_id: str | None = None,
) -> None:
    """Record a venue response. A window refusal never left this process, so it is not an attempt."""
    if getattr(exc, "venue_window_refused", False):
        return
    _log_write(
        conn,
        intent_id=intent_id,
        step=step,
        endpoint=endpoint,
        client_order_id=client_order_id,
        http_status=exc.http_status if isinstance(exc, TradeClientError) else None,
        binance_code=exc.binance_code if isinstance(exc, TradeClientError) else None,
        order_or_algo_id=order_or_algo_id,
    )


class ExecResult(str):
    """Thai reply that also carries the intent status for finish_exec_intent."""

    def __new__(cls, text: str, *, status: str) -> ExecResult:
        obj = str.__new__(cls, text)
        obj.status = status
        obj.venue_window_refused = False
        return obj

    status: str
    venue_window_refused: bool


def _exec_result(text: str, *, status: str) -> ExecResult:
    return ExecResult(text, status=status)


def _window_result(exc: BaseException) -> ExecResult | None:
    """Owner copy for a window refusal. Nothing was sent, so this is a failed write."""
    if getattr(exc, "venue_window_refused", False):
        return _exec_result(VENUE_WINDOW_MSG, status="failed")
    return None


def _is_clear_rejection(exc: BaseException) -> bool:
    """True when Binance returned an allowlisted final rejection (safe as not filled)."""
    if getattr(exc, "venue_window_refused", False):
        return True
    if not isinstance(exc, TradeClientError):
        return False
    return is_clear_rejection_code(exc.binance_code, http_status=exc.http_status)


def _query_fill_after_unknown(
    trade: BinanceTradeClient,
    *,
    symbol: str,
    client_id: str,
    conn: Any,
    intent_id: str,
    step: str,
    sleep: Callable[[float], None] = time.sleep,
) -> QueryFillResult:
    """Tri-state order query after an unknown send. Never collapses not_found into unreadable."""

    def _on_attempt(i: int, exc: Exception | None, order: dict[str, Any] | None) -> None:
        if order is not None:
            _log_write(
                conn,
                intent_id=intent_id,
                step=step,
                endpoint="/fapi/v1/order",
                client_order_id=client_id,
                http_status=200,
                order_or_algo_id=str(order.get("orderId") or ""),
            )
            return
        if isinstance(exc, TradeClientError):
            _log_exchange_error(
                conn,
                exc,
                intent_id=intent_id,
                step=step,
                endpoint="/fapi/v1/order",
                client_order_id=client_id,
            )
        elif exc is not None:
            logger.exception("order query failed for %s", client_id)

    return _query_fill_tri(
        trade,
        symbol=symbol,
        client_id=client_id,
        sleep=sleep,
        on_attempt=_on_attempt,
    )


def _msg_symbol_in_flight(symbol: str) -> str:
    return f"คำสั่ง {symbol.upper()} ยังไม่จบ — ยังไม่เปิดไม้ใหม่ ดู 📋 ไม้ที่ถืออยู่"


def _msg_menu_in_flight(symbol: str) -> str:
    return f"คำสั่ง {symbol.upper()} ยังไม่จบ — ยังไม่ปิดไม้ รอสักครู่แล้วเปิด 📋 ใหม่"


def _preorder_fail_text(prefix: str) -> str:
    """Copy before any order is sent. ey: keeps the entry line. ms:/xx:/xr: never say retry."""
    if prefix == "ms:":
        return MSG_PREORDER_MOVE
    if prefix in {"xx:", "xr:"}:
        return MSG_PREORDER_EXIT
    return MSG_BINANCE_NOT_SENT


def half_close_legs(
    qty: Decimal,
    *,
    step: Decimal,
    min_qty: Decimal,
    min_notional: Decimal,
    mark: Decimal,
    close_pct: Decimal = Decimal("50"),
) -> tuple[Decimal, Decimal, str | None]:
    """Return (close, leave, refuse_reason). refuse_reason is None when both legs are legal.

    ``close_pct`` defaults to 50 (byte-identical to the pre-A1 0.5 share). A 100%
    close leaves qty 0 and skips the leave min-notional check.
    """
    if step <= 0 or qty <= 0:
        return Decimal("0"), Decimal("0"), "ขั้นต่ำ"
    if close_pct <= 0:
        return Decimal("0"), qty, "ปิด"
    share = min(Decimal("100"), close_pct) / Decimal("100")
    close = floor_to_step(qty * share, step)
    leave = qty - close
    if close <= 0:
        return close, leave, "ปิด"
    if below_min_notional(qty=close, notional=close * mark, min_qty=min_qty, min_notional=min_notional):
        return close, leave, "ปิด"
    if leave > 0 and below_min_notional(
        qty=leave, notional=leave * mark, min_qty=min_qty, min_notional=min_notional
    ):
        return close, leave, "เหลือ"
    return close, leave, None


def _half_refuse_note(
    *,
    close: Decimal,
    leave: Decimal,
    failing: str,
    min_qty: Decimal,
    min_notional: Decimal,
) -> str:
    floors: list[str] = []
    if min_qty > 0:
        floors.append(f"ขั้นต่ำ qty {fmt_qty(min_qty)}")
    if min_notional > 0:
        floors.append(f"ขั้นต่ำ {min_notional} USDT")
    floor_s = " · ".join(floors) if floors else "ขั้นต่ำของ Binance"
    leg = "ขาปิด" if failing == "ปิด" else "ส่วนที่เหลือ"
    return f"✂️ ปิดครึ่งไม่ได้ — {leg}ต่ำกว่า{floor_s} (ปิด {fmt_qty(close)} · เหลือ {fmt_qty(leave)})"


def _reduce_coverage_line(
    trade: BinanceTradeClient,
    *,
    symbol: str,
    side: str,
    position_side: str,
    remaining: Decimal,
) -> str:
    from jarvise_assist.menu import _NO_STOP_LINE, _partial_stop_line

    try:
        orders = trade.all_open_orders(symbol=symbol)
        step = trade.symbol_filters(symbol).step_size
        coverage = protective_stop_coverage(
            orders,
            symbol=symbol,
            position_side=position_side,
            trade_side=side,
            position_qty=remaining,
            step_size=step,
        )
    except Exception:  # noqa: BLE001
        return MSG_STOP_COVERAGE_READ_FAIL
    if coverage == "full":
        stop_px = find_protective_stop(orders, symbol=symbol, position_side=position_side, trade_side=side)
        if stop_px is not None:
            return f"stop {fmt_price_display(stop_px)} คุมส่วนที่เหลือ"
        return "stop คุมส่วนที่เหลือ"
    if coverage == "partial":
        covered = protective_stop_covered_qty(
            orders, symbol=symbol, position_side=position_side, trade_side=side
        )
        return _partial_stop_line(covered, remaining)
    return _NO_STOP_LINE


def _quick_be_level(*, side: str, entry: Decimal, tick: Decimal) -> Decimal | None:
    """Profit-side BE (C1). None when post-round guard fails."""
    if side == "long":
        raw = entry * Decimal("1.002")
    else:
        raw = entry * Decimal("0.998")
    be = round_level_to_tick(raw, tick, side=side, kind="stop")
    if side == "long" and be <= entry:
        return None
    if side == "short" and be >= entry:
        return None
    return be


def _cancel_sibling_preview(conn: Any, preview: dict[str, Any] | None) -> None:
    if not isinstance(preview, dict):
        return
    for key in ("reduce_intent_id", "exit_intent_id"):
        sib = preview.get(key)
        if sib:
            cancel_exec_intent(conn, str(sib))


def _maybe_offer_after_reduce(
    conn: Any,
    trade: BinanceTradeClient,
    *,
    intent: dict[str, Any],
    preview: dict[str, Any],
    reduce_intent_id: str,
    result_text: str,
    now_ms_value: int,
    send: Callable[..., Any] | None,
) -> tuple[str, dict[str, Any] | None, Callable[[], None] | None]:
    """After a successful half close: Quick BE keyboard, or main trail advice card.

    Returns (text, markup, deferred). Markup is set only for Quick BE. Main trail
    advice is deferred so the caller can send the reduce result first, then run
    `_send_fresh_move_stop_advice` as its own card.
    """
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    is_quick = preview.get("cohort") == "quick" or symbol in quick_symbols(conn)
    try:
        positions = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        return result_text, None, None
    if not positions or positions[0].side != side:
        return result_text, None, None
    pos = positions[0]
    try:
        filters = trade.symbol_filters(symbol)
        mark = trade.mark_price(symbol)
    except Exception:  # noqa: BLE001
        return result_text, None, None
    tick = filters.tick_size if filters.tick_size > 0 else Decimal("0.01")

    if is_quick:
        be = _quick_be_level(side=side, entry=pos.entry_price, tick=tick)
        if be is None:
            return f"{result_text}\n{MSG_PARTIAL_BE_TICK}", None, None
        if not _move_stop_buffer_ok(side=side, mark=mark, new_stop=be, tick=tick):
            return f"{result_text}\n{MSG_PARTIAL_BE_BUFFER}", None, None
        try:
            orders = trade.all_open_orders(symbol=symbol)
        except Exception:  # noqa: BLE001
            return f"{result_text}\n{MSG_PARTIAL_BE_ORDERS_READ_FAIL}", None, None
        current = find_protective_stop(
            orders, symbol=symbol, position_side=pos.position_side, trade_side=side
        )
        from jarvise_assist.menu import quick_planned_stop

        planned = quick_planned_stop(conn, symbol=symbol, side=side)
        if current is None and planned is None:
            return f"{result_text}\n{MSG_PARTIAL_BE_NO_STOP}", None, None
        compare = current if current is not None else Decimal(str(planned))
        if side == "long" and be <= compare:
            return f"{result_text}\n{MSG_PARTIAL_BE_NOT_TIGHTER}", None, None
        if side == "short" and be >= compare:
            return f"{result_text}\n{MSG_PARTIAL_BE_NOT_TIGHTER}", None, None
        be_s = _fmt_price_tick(be, tick)
        advice = f"{result_text}\n🛡 เลื่อน stop ส่วนที่เหลือ → {be_s}"
        expires = int(now_ms_value) + MOVE_STOP_TTL_MS
        move_id = insert_exec_intent(
            conn,
            kind="move_stop",
            symbol=symbol,
            side=side,
            preview={
                "stop": str(be),
                "qty": str(pos.qty),
                "entry": str(pos.entry_price),
                "tick": str(tick),
                "via": "partial_be",
                "source": "partial_be",
                "reduce_intent_id": reduce_intent_id,
                "cohort": "quick",
                "advice_text": advice,
            },
            created_at_ms=int(now_ms_value),
            expires_at_ms=expires,
        )
        return advice, partial_be_keyboard(move_id, be_stop=be_s), None

    # Main (universe + watch): existing trail advice only.
    if not covers_main_watch(conn, symbol, pos.position_side, now_ms=now_ms_value):
        return result_text, None, None
    watch = get_watch_position(conn, symbol, pos.position_side)
    if watch is None or watch.get("initial_stop") is None:
        return result_text, None, None
    initial_stop = Decimal(str(watch["initial_stop"]))
    entry_time = int(watch.get("entry_time_ms") or now_ms_value)
    candles_1h = load_candles_in_range(
        conn,
        symbol,
        "1h",
        since_ms=trail_candles_since_ms(entry_time_ms=entry_time, now_ms=int(now_ms_value)),
        until_ms=int(now_ms_value),
    )
    try:
        orders = trade.all_open_orders(symbol=symbol)
    except Exception:  # noqa: BLE001
        return result_text, None, None
    protective = find_protective_stop(orders, symbol=symbol, position_side=pos.position_side, trade_side=side)
    advice_pair = current_trail_advice(
        side=side,
        entry=pos.entry_price,
        initial_stop=initial_stop,
        candles_1h=candles_1h,
        entry_time_ms=entry_time,
        now_ms=int(now_ms_value),
        tick=tick,
        symbol=symbol,
        current_stop=protective,
    )
    if advice_pair is None:
        return result_text, None, None
    new_stop, source = advice_pair
    compare = protective if protective is not None else initial_stop
    if side == "long" and new_stop <= compare:
        return result_text, None, None
    if side == "short" and new_stop >= compare:
        return result_text, None, None
    if not _move_stop_buffer_ok(side=side, mark=mark, new_stop=new_stop, tick=tick):
        return result_text, None, None
    entry_ms = int(watch["entry_time_ms"]) if watch.get("entry_time_ms") else None

    def _deferred_main_advice() -> None:
        _send_fresh_move_stop_advice(
            conn,
            symbol=symbol,
            side=side,
            pos=pos,
            new_stop=new_stop,
            source=source,
            initial_stop=initial_stop,
            protective=protective,
            mark=mark,
            tick=tick,
            now_ms_value=int(now_ms_value),
            send=send,
            entry_time_ms=entry_ms,
        )

    return result_text, None, _deferred_main_advice


def _fill_from_position(
    trade: BinanceTradeClient,
    *,
    symbol: str,
) -> tuple[Decimal, Decimal] | None:
    """(qty, entry) when a position exists after an unknown market result."""
    positions = trade.position_risk(symbol=symbol)
    if not positions:
        return None
    pos = positions[0]
    if pos.qty <= 0:
        return None
    return pos.qty, pos.entry_price


def _ensure_mkt_order_id_logged(
    trade: BinanceTradeClient,
    conn: Any,
    *,
    intent_id: str,
    symbol: str,
    client_id: str,
) -> str | None:
    """Resolve ``jv-<intent>-mkt`` orderId and log it (position-fallback attribution).

    Sync tags exec-linked Quick by orderId; fills often lack clientOrderId.
    """
    existing = conn.execute(
        """
        SELECT order_or_algo_id FROM assist_exec_log
        WHERE intent_id=? AND step IN (
            'market', 'market_query', 'recover_market_query',
            'entry_price_query', 'mkt_order_resolve'
        )
          AND order_or_algo_id IS NOT NULL AND TRIM(order_or_algo_id) != ''
        ORDER BY created_at_ms DESC LIMIT 1
        """,
        (str(intent_id),),
    ).fetchone()
    if existing is not None:
        oid = str(existing["order_or_algo_id"] if hasattr(existing, "keys") else existing[0] or "")
        if oid:
            return oid
    try:
        order = trade.query_order_by_client_id(symbol=symbol, client_id=client_id)
    except Exception:  # noqa: BLE001
        logger.warning("mkt order resolve failed intent=%s", intent_id)
        return None
    oid = str(order.get("orderId") or "")
    if not oid:
        return None
    _log_write(
        conn,
        intent_id=intent_id,
        step="mkt_order_resolve",
        endpoint="/fapi/v1/order",
        client_order_id=client_id,
        http_status=200,
        order_or_algo_id=oid,
    )
    return oid


def _emergency_close_step(attempt: int) -> str:
    return "emergency_close" if attempt == 0 else f"emergency_close_{attempt + 1}"


def _emergency_close_query_step(attempt: int) -> str:
    return "emergency_close_query" if attempt == 0 else f"emergency_close_query_{attempt + 1}"


def _position_gone(trade: BinanceTradeClient, *, symbol: str) -> bool | None:
    """True when flat, False when still open, None when the check failed."""
    try:
        return len(trade.position_risk(symbol=symbol)) == 0
    except Exception:  # noqa: BLE001
        logger.exception("position check failed during emergency close for %s", symbol)
        return None


def _position_flat_now(trade: BinanceTradeClient, *, symbol: str) -> bool | None:
    """True when flat, False when open, None when the read failed.

    A failed read must not block the next stop or a reduce-only close.
    """
    try:
        return len(trade.position_risk(symbol=symbol)) == 0
    except Exception:  # noqa: BLE001
        logger.warning("position re-read failed for %s", symbol)
        return None


def _cls_filled(trade: BinanceTradeClient, *, symbol: str, client_id: str) -> bool | None:
    """True when executedQty > 0, False when not filled, None when the check failed."""
    try:
        order = trade.query_order_by_client_id(symbol=symbol, client_id=client_id)
        return Decimal(str(order.get("executedQty") or "0")) > 0
    except TradeClientError as exc:
        if exc.binance_code == -2013:
            return False
        logger.warning("cls query failed for %s: %s", client_id, type(exc).__name__)
        return None
    except Exception:  # noqa: BLE001
        logger.exception("cls query failed for %s", client_id)
        return None


def _emergency_close_verified(
    trade: BinanceTradeClient,
    *,
    conn: Any,
    intent_id: str,
    symbol: str,
    side: str,
    qty: Decimal,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """True only when the close filled or the position is gone. Up to 3 reduceOnly attempts."""
    ccid = client_order_id(intent_id, "cls")
    close_side = _closing_side(side)
    backoffs = (1.0, 2.0)
    for attempt in range(3):
        if attempt > 0:
            sleep(backoffs[attempt - 1])
            gone = _position_gone(trade, symbol=symbol)
            if gone is True:
                return True
            filled = _cls_filled(trade, symbol=symbol, client_id=ccid)
            if filled is True and _position_gone(trade, symbol=symbol) is True:
                return True
            # Unknown (None), still open, or not filled: resend same client id.
        step = _emergency_close_step(attempt)
        query_step = _emergency_close_query_step(attempt)
        try:
            fill = trade.market_order(
                symbol=symbol,
                side=close_side,
                qty=qty,
                reduce_only=True,
                client_id=ccid,
            )
            _log_write(
                conn,
                intent_id=intent_id,
                step=step,
                endpoint="/fapi/v1/order",
                client_order_id=ccid,
                http_status=200,
                order_or_algo_id=str(fill.get("orderId") or ""),
            )
            filled_qty = Decimal(str(fill.get("executedQty") or "0"))
            if filled_qty >= qty or _position_gone(trade, symbol=symbol) is True:
                return True
            if filled_qty > 0:
                # Partial reduce-only fill: do not resend -cls or treat as closed.
                return False
        except Exception as exc:  # noqa: BLE001
            _log_exchange_error(
                conn,
                exc,
                intent_id=intent_id,
                step=step,
                endpoint="/fapi/v1/order",
                client_order_id=ccid,
            )
            if getattr(exc, "venue_window_refused", False):
                raise
            if not _is_clear_rejection(exc):
                recovered = _query_fill_after_unknown(
                    trade,
                    symbol=symbol,
                    client_id=ccid,
                    conn=conn,
                    intent_id=intent_id,
                    step=query_step,
                    sleep=sleep,
                )
                if recovered.kind == QueryResultKind.FOUND and recovered.order is not None:
                    filled_qty = executed_qty(recovered.order)
                    if filled_qty >= qty or _position_gone(trade, symbol=symbol) is True:
                        return True
                    if filled_qty > 0:
                        return False
        # -2022 (reduceOnly, no position) counts as closed only after positionRisk confirms flat.
        if _position_gone(trade, symbol=symbol) is True:
            return True
    return False


def _msg_close_unconfirmed(
    symbol: str,
    side: str,
    *,
    qty: Decimal,
    stop: Decimal,
) -> str:
    side_l = "LONG" if side == "long" else "SHORT"
    return (
        f"🚨 ไม้ {symbol.upper()} {side_l} เปิดอยู่ ยังไม่มี stop และปิดไม่ได้ — เข้า Binance ปิดทันที\n"
        f"qty {qty} · stop {fmt_price_display(stop)}"
    )


def _msg_check_now(symbol: str) -> str:
    return f"⚠️ ไม่แน่ใจผลคำสั่ง — เปิด Binance เช็ค {symbol.upper()} ทันทีว่ามีไม้และ stop ครบไหม"


def _cancel_algo_client_ok(
    trade: BinanceTradeClient,
    *,
    symbol: str,
    client_algo_id: str,
    conn: Any,
    intent_id: str,
    step: str,
) -> bool:
    """True when cancelled or already gone (-2011 / -2013)."""
    try:
        trade.cancel_algo_by_client_id(symbol=symbol, client_algo_id=client_algo_id)
        _log_write(
            conn,
            intent_id=intent_id,
            step=step,
            endpoint="/fapi/v1/algoOrder",
            client_order_id=client_algo_id,
            http_status=200,
        )
        return True
    except TradeClientError as exc:
        _log_exchange_error(
            conn,
            exc,
            intent_id=intent_id,
            step=step,
            endpoint="/fapi/v1/algoOrder",
            client_order_id=client_algo_id,
        )
        if getattr(exc, "venue_window_refused", False):
            return False
        if exc.binance_code in {-2011, -2013}:
            return True
        logger.warning(
            "direct algo cancel failed %s %s: %s",
            symbol,
            client_algo_id,
            type(exc).__name__,
        )
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "direct algo cancel failed %s %s: %s",
            symbol,
            client_algo_id,
            type(exc).__name__,
        )
        return False


def _orphan_cancel_after_close(
    trade: BinanceTradeClient,
    *,
    conn: Any,
    intent_id: str,
    symbol: str,
) -> bool:
    """List-cancel jv- orders, then try sl0/sl1 by clientAlgoId. True when all ok.

    sl0/sl1 use the same ``jv-{12}-slot`` shape as Quick planned ids, so an id
    in the exempt set is not cancelled. The set is read after the exchange
    list and again before the direct cancels. A failed Quick read cancels nothing.
    """
    all_ok = True
    list_failed = False
    read_failed = False
    exempt: frozenset[str] = frozenset()

    def _warn(exc: QuickSweepReadError) -> None:
        logger.warning("orphan list cancel failed %s: %s", symbol, exc.cause_type)

    def _load() -> frozenset[str]:
        nonlocal read_failed
        try:
            return quick_sweep_exempt_ids(conn, symbol=symbol)
        except QuickSweepReadError as exc:
            read_failed = True
            _warn(exc)
            raise

    def _audit_contained() -> None:
        try:
            _log_write(
                conn,
                intent_id=intent_id,
                step="orphan_cancel",
                endpoint="/fapi/v1/openAlgoOrders",
                client_order_id=None,
            )
        except Exception as exc:  # noqa: BLE001 — read-fail audit must not escape
            logger.warning("orphan list cancel failed %s: %s", symbol, type(exc).__name__)

    try:
        active = quick_sweep_exemption_on(conn)
    except QuickSweepReadError as exc:
        read_failed = True
        active = False
        _warn(exc)
    if not read_failed:
        try:
            if active:
                _cancelled, list_ok = cancel_jv_orders_for_symbol(trade, symbol, skip_client_ids=_load)
            else:
                _cancelled, list_ok = cancel_jv_orders_for_symbol(trade, symbol)
            if not read_failed and not list_ok:
                all_ok = False
        except Exception as exc:  # noqa: BLE001
            list_failed = True
            logger.warning("orphan list cancel failed %s: %s", symbol, type(exc).__name__)
    if read_failed:
        _audit_contained()
        return False
    if active:
        try:
            exempt = quick_sweep_exempt_ids(conn, symbol=symbol)
        except QuickSweepReadError as exc:
            _warn(exc)
            _audit_contained()
            return False
    _log_write(
        conn,
        intent_id=intent_id,
        step="orphan_cancel",
        endpoint="/fapi/v1/openAlgoOrders",
        client_order_id=None,
    )
    direct_ok = True
    # Same id shape as a Quick planned stop, so an exempt id is left in place.
    for cid in without_exempt_ids(
        (client_order_id(intent_id, tag) for tag in ("sl0", "sl1")),
        exempt,
    ):
        if not _cancel_algo_client_ok(
            trade,
            symbol=symbol,
            client_algo_id=cid,
            conn=conn,
            intent_id=intent_id,
            step="orphan_cancel",
        ):
            direct_ok = False
            all_ok = False
    # When the list call fails, direct sl0/sl1 cancels are the fallback confirmation.
    if list_failed:
        return direct_ok
    return all_ok


def _orphan_cancel_warning(symbol: str) -> str:
    return f"⚠️ ยกเลิก stop ค้างไม่ได้ — เช็ก Open Orders ของ {symbol.upper()}"


def _safe_find_algo(trade: BinanceTradeClient, *, symbol: str, client_id: str) -> dict[str, Any] | None:
    """Lookup after an unknown result. A failed lookup counts as not found, so the
    caller retries or closes instead of escaping with a filled, unprotected position."""
    try:
        return trade.find_algo_by_client_id(symbol=symbol, client_id=client_id)
    except Exception:  # noqa: BLE001
        logger.exception("algo lookup failed for %s", client_id)
        return None


def _existing_ideas_from_trade(
    conn: Any,
    trade: BinanceTradeClient,
    *,
    balance: Decimal,
    risk_pct: Decimal,
    now_ms_value: int,
    positions: list[FuturesPosition] | None = None,
    on_orders: Callable[[list[dict[str, Any]], bool], None] | None = None,
) -> list[ExistingIdea]:
    """Reuse signals.build_existing_ideas with trade-account positions/orders.

    ``positions`` skips a second ``position_risk`` when the caller already read them.
    Other callers keep the old read. ``on_orders`` sees the same order list, or
    a failure flag when that read raises.
    """
    from jarvise_assist.signals import build_existing_ideas

    if positions is None:
        positions = trade.position_risk()
    try:
        orders = trade.all_open_orders()
        failed = False
    except Exception:  # noqa: BLE001
        orders = []
        failed = True
    if on_orders is not None:
        on_orders(orders, failed)
    return build_existing_ideas(
        conn,
        positions=positions,
        orders=orders,
        balance=balance,
        risk_pct=risk_pct,
        now_ms=now_ms_value,
        include_sent_held=False,
    )


_REASON_TH: dict[str, str] = {
    "flat": "ไม่มีแนวโน้ม",
    "low_confidence": "ความมั่นใจต่ำ",
    "stale_analysis": "ข้อมูลยังไม่อัปเดต",
    "open_position": "ถืออยู่แล้ว",
    "risk_cap": "เต็มเพดานความเสี่ยง",
    "below_min_notional": "ไม้เล็กกว่าขั้นต่ำ",
    "margin_cap": "margin ไม่พอ",
    "size_failed": "คำนวณขนาดไม้ไม่ได้",
    "balance_zero": "ยอด USDT ในบัญชีเป็น 0",
    "same_idea": "ส่งไปแล้วใน 24 ชม.",
    "kill_switch": MSG_KILL,
    "key_refused": MSG_KEY_REFUSED,
    "no_trade_key": MSG_NO_TRADE_KEY,
    "chase": "ราคาวิ่งไปแล้ว",
    "requote_cap_zero": "จำกัดตามไอเดียแรกแล้วขนาดเหลือ 0 — ไม่ส่ง",
    "requote_no_baseline": "ไม่มีขนาดอ้างอิงจากไอเดียแรก",
    "paused": "หยุดชั่วคราวจากแพ้ติดกัน",
    "expired": MSG_EXPIRED,
    "off": MSG_OFF,
    "disabled": MSG_OFF,
    "one_way": MSG_ONE_WAY,
    "multi_assets": MSG_MULTI_ASSETS,
    "zero_fill": "เข้าไม่สำเร็จ (filled 0)",
    "already_closed": MSG_ALREADY_CLOSED,
    "mark_passed": MSG_MARK_PASSED,
    "not_tighter": "ระดับใหม่ไม่กระชับกว่าเดิม",
    "no_position": "ไม่มีไม้นี้แล้ว",
    "wrong_side": "ด้านไม่ตรงกับไม้ที่เปิด",
    "universe": "เหรียญนี้อยู่นอกจักรวาลบอทเข้าไม้",
    "universe_unavailable": MSG_UNIVERSE_UNAVAILABLE,
    "non_jv_order": "มีออเดอร์ที่ไม่ใช่ jv- บนสัญลักษณ์นี้",
    "quick_open": MSG_QUICK_OPEN,
    "open_watch": "มีไม้หลักเฝ้าอยู่บนสัญลักษณ์นี้",
    "in_flight": "มีคำสั่งของบอทค้างบนสัญลักษณ์นี้",
    "same_side_cap": "เต็มเพดานจำนวนไม้ quick ฝั่งเดียวกัน",
    "stop_buffer": "stop ใกล้ราคาเกินไป",
    "stop_wrong_side": "stop อยู่ผิดฝั่ง",
    "fee_r": "ค่าธรรมเนียมเทียบระยะ stop สูงเกินไป",
    "quick_cap": "เต็มเพดานความเสี่ยง quick",
    "portfolio_cap": "เต็มเพดานความเสี่ยงรวม",
    "cfg_changed": "ค่าตั้งเปลี่ยน — กด 🔄 อัปเดตราคา",
    "budget_exceeded": "ความเสี่ยงที่ stop (รวมค่าธรรมเนียม) เกินงบ risk — ไม่ส่ง",
    "algo_cap": "algo order เต็ม",
    "shared_unavailable": "ตรวจทรัพยากรร่วมไม่ได้ — ไม่ส่ง",
}


def _reason_th(reason: str) -> str:
    if reason.startswith("fapi_read_failed:"):
        step = reason.split(":", 1)[1] or "?"
        return f"อ่านบัญชีไม่ได้ ({step})"
    return _REASON_TH.get(reason, reason)


def _positive_fill_price(payload: dict[str, Any] | None) -> Decimal | None:
    """avgPrice/price from a fill or order query; None when missing, bad, or <= 0."""
    if not payload:
        return None
    for key in ("avgPrice", "price"):
        raw = payload.get(key)
        if raw in (None, ""):
            continue
        try:
            price = Decimal(str(raw))
            if price.is_finite() and price > 0:
                return price
        except (InvalidOperation, ValueError):
            continue
    return None


def _closing_side(trade_side: str) -> str:
    return "SELL" if trade_side == "long" else "BUY"


def _opening_side(trade_side: str) -> str:
    return "BUY" if trade_side == "long" else "SELL"


def _preview_from_sized(
    sized: SizedSignal,
    *,
    seen_entry: Decimal | None = None,
    seen_stop: Decimal | None = None,
    seen_signal_id: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "qty": str(sized.qty),
        "stop": str(sized.stop),
        "target": str(sized.target),
        "leverage": int(sized.leverage),
        "entry": str(sized.entry),
        "loss_at_stop": str(sized.loss_at_stop),
        "r_distance": str(sized.r_distance),
        "analysis_id": sized.analysis_id,
        "step_size": str(sized.step_size) if sized.step_size is not None else None,
        "balance_usdt": None if sized.balance_usdt is None else str(sized.balance_usdt),
        "risk_pct": str(sized.risk_pct),
        "budget_usdt": None if sized.budget_usdt is None else str(sized.budget_usdt),
        "reduce_reasons": list(sized.reduce_reasons),
        "requote_anchor_id": sized.requote_anchor_id,
        "requote_anchor_sent_at_ms": sized.requote_anchor_sent_at_ms,
        "requote_first_loss": None if sized.requote_first_loss is None else str(sized.requote_first_loss),
    }
    if seen_entry is not None and seen_stop is not None:
        out["seen_entry"] = str(seen_entry)
        out["seen_stop"] = str(seen_stop)
        # Report link only. Does not mark the signal taken or change same_idea / in-flight.
        if seen_signal_id:
            out["seen_signal_id"] = str(seen_signal_id)
    return out


def _apply_pct_levels(
    *,
    mainnet_entry: Decimal,
    mainnet_stop: Decimal,
    mainnet_target: Decimal,
    testnet_mark: Decimal,
    side: str,
) -> tuple[Decimal, Decimal]:
    """Map mainnet stop/target percentage distances onto the testnet mark."""
    if mainnet_entry <= 0:
        return mainnet_stop, mainnet_target
    stop_pct = (mainnet_stop - mainnet_entry) / mainnet_entry
    target_pct = (mainnet_target - mainnet_entry) / mainnet_entry
    return testnet_mark * (Decimal("1") + stop_pct), testnet_mark * (Decimal("1") + target_pct)


def size_for_execution(
    conn: Any,
    *,
    trade: BinanceTradeClient,
    symbol: str,
    side: str,
    now_ms_value: int,
    read_mark: Decimal | None = None,
) -> tuple[SizedSignal | None, str | None]:
    """Build sized preview for symbol/side. Returns (sized, skip_reason)."""
    settings = ensure_settings(conn)
    if not settings["enabled"]:
        return None, "disabled"
    if is_paused(settings, now_ms=now_ms_value):
        return None, "paused"
    analysis = load_latest_analysis(conn, symbol, ASSIST_TIMEFRAME)
    if analysis is None or not passes_signal_floor(analysis):
        return None, "flat" if analysis is None or str(
            analysis.get("action") or ""
        ).lower() == "flat" else "low_confidence"
    if str(analysis.get("action") or "").lower() != side.lower():
        return None, "flat"
    if not analysis_is_fresh(analysis, now_ms=now_ms_value):
        return None, "stale_analysis"
    mode = assist_execute_mode()

    def _fapi_step(step: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("size_for_execution fapi step=%s type=%s", step, type(exc).__name__)
            raise

    try:
        mark = _fapi_step("mark", lambda: trade.mark_price(symbol))
    except Exception:  # noqa: BLE001
        return None, "fapi_read_failed:mark"
    try:
        filters = _fapi_step("filters", lambda: trade.symbol_filters(symbol))
    except Exception:  # noqa: BLE001
        return None, "fapi_read_failed:filters"
    try:
        positions = _fapi_step("positions", lambda: trade.position_risk())
    except Exception:  # noqa: BLE001
        return None, "fapi_read_failed:positions"
    try:
        balance, available = _fapi_step("balance", lambda: trade.usdt_wallet_and_available())
    except Exception:  # noqa: BLE001
        return None, "fapi_read_failed:balance"
    if balance <= 0:
        return None, "balance_zero"
    if any(p.symbol == symbol.upper() for p in positions):
        return None, "open_position"
    stop = Decimal(str(analysis["invalidation_price"]))
    entry = mark
    # Backup TP is always entry ± 4R. Testnet remaps the mainnet distance.
    mainnet_mark = read_mark if read_mark is not None else mark
    main_target = backup_tp_price(
        side=side,
        entry=mainnet_mark,
        stop=stop,
        tick=filters.tick_size,
    )
    if main_target is None:
        r = abs(mainnet_mark - stop)
        main_target = (
            mainnet_mark + Decimal("4") * r if side.lower() == "long" else mainnet_mark - Decimal("4") * r
        )
    if mode == "testnet" and read_mark is not None and read_mark > 0:
        stop, target_hint = _apply_pct_levels(
            mainnet_entry=mainnet_mark,
            mainnet_stop=stop,
            mainnet_target=main_target,
            testnet_mark=mark,
            side=side,
        )
    else:
        target_hint = None
    stop = round_level_to_tick(stop, filters.tick_size, side=side, kind="stop")
    risk_pct = Decimal(str(settings["risk_pct"]))
    sized = size_signal(
        symbol=symbol,
        side=side,
        entry=entry,
        stop=stop,
        balance=balance,
        risk_pct=risk_pct,
        step_size=filters.step_size,
        analysis_id=str(analysis.get("analysis_id") or "") or None,
    )
    if sized is None:
        return None, "size_failed"
    if target_hint is not None:
        rounded_target = round_level_to_tick(target_hint, filters.tick_size, side=side, kind="target")
    else:
        computed = backup_tp_price(
            side=side,
            entry=sized.entry,
            stop=stop,
            tick=filters.tick_size,
        )
        rounded_target = (
            computed
            if computed is not None
            else round_level_to_tick(sized.target, filters.tick_size, side=side, kind="target")
        )
    sized = dc_replace(sized, stop=stop, target=rounded_target)
    seen = latest_seen_idea(conn, symbol=symbol, side=side, now_ms=now_ms_value)
    if seen is not None:
        seen_entry = Decimal(str(seen["entry"]))
        seen_stop = Decimal(str(seen["stop"]))
        # Seen levels are mainnet. In testnet compare against read_mark; skip if absent.
        if mode == "testnet":
            chase_mark = read_mark if read_mark is not None and read_mark > 0 else None
        else:
            chase_mark = entry
        if chase_mark is not None and chase_exceeded(
            side=side, entry=seen_entry, stop=seen_stop, mark=chase_mark
        ):
            return None, "chase"
        first_qty = Decimal(str(seen["qty"])) if seen.get("qty") is not None else None
        first_loss = Decimal(str(seen["loss_at_stop"])) if seen.get("loss_at_stop") is not None else None
        anchor_ms = seen.get("sent_at_ms") or seen.get("created_at_ms")
        sized, cap_reason = cap_requote_qty(
            sized,
            first_qty=first_qty,
            first_loss=first_loss,
            balance=balance,
            anchor_id=str(seen["id"]) if seen.get("id") else None,
            anchor_sent_at_ms=int(anchor_ms) if anchor_ms else None,
        )
        if sized is None:
            return None, cap_reason
    if below_min_notional(
        qty=sized.qty,
        notional=sized.notional,
        min_qty=filters.min_qty,
        min_notional=filters.min_notional,
    ):
        return None, "below_min_notional"
    existing = _existing_ideas_from_trade(
        conn,
        trade,
        balance=balance,
        risk_pct=risk_pct,
        now_ms_value=now_ms_value,
    )
    cand = SignalCandidate(
        sized=sized, confidence=float(analysis.get("confidence_score") or 0.0), symbol_rank=0
    )
    admitted, rejected = admit_signals(
        existing=existing,
        candidates=[cand],
        balance=balance,
        max_risk_pct=portfolio_risk_cap_pct(risk_pct),
    )
    if rejected:
        return None, "risk_cap"
    admitted, margin_dropped = assign_shared_leverage(admitted, available_balance=available)
    if margin_dropped or not admitted:
        return None, "margin_cap"
    final = admitted[0].sized
    # Preview must match the qty that margin admit kept; leverage comes from final.
    if final.qty < sized.qty:
        if below_min_notional(
            qty=final.qty,
            notional=final.notional,
            min_qty=filters.min_qty,
            min_notional=filters.min_notional,
        ):
            return None, "below_min_notional"
        preview_sized = final
    else:
        preview_sized = sized
    return (
        dc_replace(
            preview_sized,
            stop=sized.stop,
            target=sized.target,
            leverage=final.leverage,
            leverage_capped=final.leverage_capped,
            uncapped_leverage=final.uncapped_leverage,
        ),
        None,
    )


def create_entry_preview(
    conn: Any,
    *,
    symbol: str,
    side: str,
    trade: BinanceTradeClient | None = None,
    read_futures: Any = None,
    now_ms_value: int | None = None,
) -> dict[str, Any]:
    ts = int(now_ms_value if now_ms_value is not None else now_ms())
    if not execution_buttons_enabled(conn):
        return {"ok": False, "reason": "off", "text": MSG_OFF}
    if _kill_blocks():
        return {"ok": False, "reason": "kill_switch", "text": MSG_KILL}
    if symbol_has_in_flight_exec(conn, symbol):
        return {
            "ok": False,
            "reason": "in_flight",
            "text": _msg_symbol_in_flight(symbol),
        }
    auth_reason: str | None = None
    client: BinanceTradeClient | None
    if trade is not None:
        client = trade
    else:
        client, auth_reason = build_trade_client()
    if client is None:
        return {
            "ok": False,
            "reason": auth_reason or "no_key",
            "text": trade_auth_reason_th(auth_reason),
        }
    try:
        try:
            client.assert_trade_key_safe()
            client.assert_account_modes()
        except TradeClientError as exc:
            msg = (
                str(exc)
                if str(exc)
                in {MSG_ONE_WAY, MSG_MULTI_ASSETS, MSG_ACCOUNT_MODE_UNREADABLE, MSG_MODE_UNREADABLE}
                else MSG_KEY_REFUSED
            )
            return {"ok": False, "reason": "key_refused", "text": msg}
        read_mark = None
        if assist_execute_mode() == "testnet" and read_futures is not None:
            try:
                read_mark = read_futures.mark_price(symbol)
            except Exception:  # noqa: BLE001
                read_mark = None
        sized, reason = size_for_execution(
            conn,
            trade=client,
            symbol=symbol,
            side=side,
            now_ms_value=ts,
            read_mark=read_mark,
        )
        if sized is None:
            return {"ok": False, "reason": reason or "flat", "text": _reason_th(reason or "flat")}
        balance, _ = client.usdt_wallet_and_available()
        tick_size: Decimal | None = None
        try:
            tick_size = client.symbol_filters(symbol).tick_size
        except Exception:  # noqa: BLE001
            tick_size = None
    except (httpx.HTTPError, ProviderError) as exc:
        logger.warning("entry preview network error %s", type(exc).__name__)
        return {"ok": False, "reason": "binance_unreachable", "text": MSG_BINANCE_RETRY}
    expires = ts + PREVIEW_TTL_MS
    seen = latest_seen_idea(conn, symbol=symbol, side=side, now_ms=ts)
    seen_entry = Decimal(str(seen["entry"])) if seen is not None else None
    seen_stop = Decimal(str(seen["stop"])) if seen is not None else None
    seen_signal_id = str(seen["id"]) if seen is not None and seen.get("id") else None
    preview = _preview_from_sized(
        sized,
        seen_entry=seen_entry,
        seen_stop=seen_stop,
        seen_signal_id=seen_signal_id,
    )
    if assist_execute_mode() == "testnet" and read_mark is not None and read_mark > 0:
        preview["mainnet_entry"] = str(read_mark)
        preview["testnet_mapped"] = True
    intent_id = insert_exec_intent(
        conn,
        kind="entry",
        symbol=symbol,
        side=side,
        preview=preview,
        created_at_ms=ts,
        expires_at_ms=expires,
    )
    text = format_signal_message(
        sized,
        expires_at_ms=expires,
        balance=balance,
        tick_size=tick_size,
        confirm_within_min=2,
    )
    return {
        "ok": True,
        "intent_id": intent_id,
        "text": text,
        "expires_at_ms": expires,
        "sized": sized,
    }


def _stale_card_levels(
    conn: Any,
    intent: dict[str, Any],
    trade: BinanceTradeClient,
    *,
    now_ms_value: int,
    read_mark: Decimal | None = None,
) -> str | None:
    """After claim, refuse when latest analysis side or (live) tick-rounded stop differs.

    Testnet compares side only — the preview stop is testnet-scaled.
    Uses MSG_EXPIRED copy. A new analysis_id with the same side and stop passes.
    """
    preview = intent["preview"] if isinstance(intent.get("preview"), dict) else {}
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    analysis = load_latest_analysis(conn, symbol, ASSIST_TIMEFRAME)
    if analysis is None:
        return None  # existing guards handle missing analysis
    action = str(analysis.get("action") or "").lower()
    if action != side.lower():
        return "expired"
    mode = assist_execute_mode()
    if mode == "testnet":
        return None
    if analysis.get("invalidation_price") is None:
        return "expired"
    try:
        filters = trade.symbol_filters(symbol)
    except Exception:  # noqa: BLE001
        return None
    stop = Decimal(str(analysis["invalidation_price"]))
    stop = round_level_to_tick(stop, filters.tick_size, side=side, kind="stop")
    preview_stop = round_level_to_tick(
        Decimal(str(preview.get("stop") or "0")),
        filters.tick_size,
        side=side,
        kind="stop",
    )
    if stop != preview_stop:
        return "expired"
    return None


_RECOVERY_RELEASE = frozenset({"done", "failed", "expired", "cancelled", "stale", "not_found", "declined"})


def _release_shared(conn: Any, intent_id: str, reason: str) -> None:
    """Release a Main reservation. A failure stays held and does not change the reply."""
    try:
        release_main_reservation(conn, source_id=intent_id, reason=reason, now_ms=now_ms())
    except Exception as exc:  # noqa: BLE001 — release must not change the owner reply
        logger.warning("shared reservation release failed type=%s", type(exc).__name__)


def _main_entry_intent(intent: dict[str, Any] | None) -> bool:
    if not isinstance(intent, dict) or str(intent.get("kind") or "") != "entry":
        return False
    preview = intent.get("preview")
    return not (isinstance(preview, dict) and preview.get("origin") == "quick")


def _release_after_entry_result(conn: Any, intent_id: str, result: str) -> None:
    try:
        status = result.status if isinstance(result, ExecResult) else ""
        if status in {"unknown", "recovering", "confirmed", "preview"}:
            return
        if status == "done":
            _release_shared(conn, intent_id, "done")
            return
        if status == "failed":
            logged = conn.execute(
                """
                SELECT 1 FROM assist_exec_log
                WHERE intent_id=? AND step IN ('market', 'market_attempt')
                LIMIT 1
                """,
                (intent_id,),
            ).fetchone()
            _release_shared(conn, intent_id, "failed" if logged is not None else "not_sent")
            return
        if status:
            _release_shared(conn, intent_id, status)
    except Exception as exc:  # noqa: BLE001 — release must not change the owner reply
        logger.warning("shared reservation release failed type=%s", type(exc).__name__)


def _confirm_guards_entry(
    conn: Any,
    intent: dict[str, Any],
    trade: BinanceTradeClient,
    *,
    now_ms_value: int,
) -> str | None:
    if intent["expires_at_ms"] < now_ms_value:
        return "expired"
    if not ensure_settings(conn).get("enabled"):
        return "disabled"
    if is_paused(ensure_settings(conn), now_ms=now_ms_value):
        return "paused"
    if _kill_blocks():
        return "kill_switch"
    preview = intent["preview"]
    entry = Decimal(str(preview["entry"]))
    stop = Decimal(str(preview["stop"]))
    preview_qty = Decimal(str(preview["qty"]))
    preview_target = Decimal(str(preview["target"]))
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    if main_universe_unavailable(conn, now_ms=now_ms_value, fresh=True):
        logger.warning("main confirm refused: universe unavailable")
        return "universe_unavailable"
    if not is_main_assist_symbol(conn, symbol, now_ms=now_ms_value, fresh=True):
        return "universe"
    analysis = load_latest_analysis(conn, symbol, ASSIST_TIMEFRAME)
    if analysis is None or not passes_signal_floor(analysis):
        return "low_confidence"
    if str(analysis.get("action") or "").lower() != side:
        return "expired"
    if not analysis_is_fresh(analysis, now_ms=now_ms_value):
        return "stale_analysis"
    exchange_snap_ms = now_ms_value
    try:
        positions = trade.position_risk()
    except Exception as exc:  # noqa: BLE001
        logger.warning("confirm guards positions read failed type=%s", type(exc).__name__)
        return "fapi_read_failed:positions"
    if any(p.symbol == symbol for p in positions):
        return "open_position"
    try:
        mark = trade.mark_price(symbol)
    except Exception as exc:  # noqa: BLE001
        logger.warning("confirm guards mark read failed type=%s", type(exc).__name__)
        return "fapi_read_failed:mark"
    if chase_exceeded(side=side, entry=entry, stop=stop, mark=mark):
        return "chase"
    # Seen levels are mainnet; demo mark cannot be compared in testnet.
    if assist_execute_mode() != "testnet" and "seen_entry" in preview and "seen_stop" in preview:
        seen_entry = Decimal(str(preview["seen_entry"]))
        seen_stop = Decimal(str(preview["seen_stop"]))
        if chase_exceeded(side=side, entry=seen_entry, stop=seen_stop, mark=mark):
            return "chase"
    try:
        balance, available = trade.usdt_wallet_and_available()
    except Exception as exc:  # noqa: BLE001
        logger.warning("confirm guards balance read failed type=%s", type(exc).__name__)
        return "fapi_read_failed:balance"
    try:
        filters = trade.symbol_filters(symbol)
    except Exception as exc:  # noqa: BLE001
        logger.warning("confirm guards filters read failed type=%s", type(exc).__name__)
        return "fapi_read_failed:filters"
    risk_pct = Decimal(str(ensure_settings(conn)["risk_pct"]))
    # Re-size from the live mark; never send more than the preview qty the owner saw.
    resized = size_signal(
        symbol=symbol,
        side=side,
        entry=mark,
        stop=stop,
        balance=balance,
        risk_pct=risk_pct,
        step_size=filters.step_size,
        analysis_id=preview.get("analysis_id"),
    )
    if resized is None:
        return "below_min_notional"
    qty = min(resized.qty, preview_qty)
    if qty <= 0:
        return "below_min_notional"
    if below_min_notional(
        qty=qty,
        notional=qty * mark,
        min_qty=filters.min_qty,
        min_notional=filters.min_notional,
    ):
        return "below_min_notional"
    r_confirm = abs(mark - stop)
    loss_at_stop = qty * r_confirm
    notional = qty * mark
    uncapped = int(math.ceil(float(notional / balance))) if balance > 0 else int(preview["leverage"])
    sized = dc_replace(
        resized,
        entry=mark,
        stop=stop,
        target=preview_target,
        qty=qty,
        notional=notional,
        loss_at_stop=loss_at_stop,
        r_distance=r_confirm,
        leverage=min(uncapped, MAX_LEVERAGE) if uncapped > 0 else 1,
        leverage_capped=uncapped > MAX_LEVERAGE,
        uncapped_leverage=max(1, uncapped),
        step_size=filters.step_size,
        balance_usdt=balance,
        budget_usdt=balance * (risk_pct / Decimal("100")) if balance > 0 else resized.budget_usdt,
    )
    # Defensive: real risk must stay within the planned budget after the min() cap.
    budget = balance * (risk_pct / Decimal("100")) if balance > 0 else Decimal("0")
    if budget > 0 and real_stop_loss_usdt(qty=qty, entry=mark, stop=stop) > budget:
        return "below_min_notional"
    book_orders: list[dict[str, Any]] = []
    orders_failed = False

    def _capture_orders(orders: list[dict[str, Any]], failed: bool) -> None:
        nonlocal orders_failed
        orders_failed = failed
        book_orders.extend(orders)

    mode = admission_mode(conn)
    intent["_admission_mode"] = mode
    book_existing = _existing_ideas_from_trade(
        conn,
        trade,
        balance=balance,
        risk_pct=risk_pct,
        now_ms_value=now_ms_value,
        positions=positions,
        on_orders=_capture_orders if mode == "enforced" else None,
    )
    existing = book_existing
    available_for_margin = available
    shared_head = None
    idea_cap: int | None = None
    if mode == "enforced":
        if orders_failed:
            return "shared_unavailable"
        shared_head = read_entry_headroom(conn, now_ms=now_ms_value)
        if shared_head is None:
            return "shared_unavailable"
        existing, available_for_margin, idea_cap = fold_headroom(
            book_existing,
            available,
            shared_head.risk_usdt,
            shared_head.margin_usdt,
            idea_slots=shared_head.idea_slots,
            slot_risk=shared_head.slot_risk_usdt,
        )
    cand = SignalCandidate(sized=sized, confidence=1.0, symbol_rank=0)
    admitted, rejected = admit_signals(
        existing=existing,
        candidates=[cand],
        balance=balance,
        max_risk_pct=portfolio_risk_cap_pct(risk_pct),
        max_ideas=idea_cap,
    )
    if rejected:
        return "risk_cap"
    admitted, dropped = assign_shared_leverage(admitted, available_balance=available_for_margin)
    if dropped:
        return "margin_cap"
    final = admitted[0].sized
    if shared_head is not None:
        slots = entry_algo_slots()
        block = algo_block_reason(
            conn,
            open_algos=count_open_algos(book_orders),
            inflight_algos=shared_head.algo_slots,
            this_slots=slots,
        )
        if block is not None:
            return block
        leverage = int(final.leverage)
        margin_usdt = final.notional / Decimal(leverage) if leverage > 0 else final.notional
        intent["_admission"] = AdmissionSnap(
            balance=balance,
            available=available,
            risk_pct=risk_pct,
            exchange_risk_usdt=sum((item.risk_usdt for item in book_existing), Decimal("0")),
            exchange_count=len(book_existing),
            open_algo_count=count_open_algos(book_orders),
            pre_leverage=cand,
            final_qty=final.qty,
            risk_usdt=sized_real_risk_usdt(final),
            margin_usdt=margin_usdt,
            leverage=leverage,
            algo_slots=slots,
            symbol=symbol,
            side=side,
            snap_ms=exchange_snap_ms,
        )
    # Persist resized confirm fields before run_entry_sequence reads preview["qty"].
    # Keep card entry for signal-drift analytics; confirm_entry is the live mark used to size.
    updated_preview = {
        **preview,
        "qty": str(final.qty),
        "confirm_entry": str(final.entry),
        "stop": str(stop),
        "target": str(preview_target),
        "notional": str(final.notional),
        "leverage": int(final.leverage),
        "loss_at_stop": str(final.loss_at_stop),
        "r_distance": str(final.r_distance),
    }
    try:
        update_exec_intent_preview(conn, str(intent["id"]), updated_preview)
        intent["preview"] = updated_preview
    except Exception as exc:  # noqa: BLE001 — without persist, orders must not proceed
        logger.warning("update_exec_intent_preview failed type=%s", type(exc).__name__)
        return "below_min_notional"
    # Persist the mark already used for chase. Never changes the return or timing.
    try:
        set_exec_intent_ref(
            conn,
            str(intent["id"]),
            ref_price=str(mark),
            ref_source="confirm_mark",
            ref_at_ms=int(now_ms_value),
        )
    except Exception as exc:  # noqa: BLE001 — ref is best-effort; orders must still proceed
        logger.warning("set_exec_intent_ref failed type=%s", type(exc).__name__)
    return None


def _confirm_guards_quick_entry(
    conn: Any,
    intent: dict[str, Any],
    trade: BinanceTradeClient,
    *,
    now_ms_value: int,
) -> str | None:
    """Fresh post-claim guards for origin=quick. Returns a reason code or None."""
    from jarvise_assist.quick_config import effective_quick_values, get_quick_config
    from jarvise_assist.quick_execute import (
        MSG_CFG_CHANGED,
        any_non_jv_open_order,
        cfg_became_stricter,
        check_quick_and_portfolio_caps,
        pause_blocks_bot,
        quick_chase_exceeded,
        quick_execute_enabled,
        quick_stop_buffer_ok,
        same_side_blocks,
        symbol_busy_for_bot,
        symbol_in_quick_exec_universe,
    )

    # Design: 29.9 s valid / 30 s expired (inclusive at the TTL boundary).
    if int(intent["expires_at_ms"]) <= int(now_ms_value):
        return "expired"
    if not quick_execute_enabled() or assist_execute_mode() == "off":
        return "disabled"
    if _kill_blocks():
        return "kill_switch"
    if pause_blocks_bot(conn, now_ms=now_ms_value):
        return "paused"
    from jarvise_assist.quick_execute import cfg_val

    cfg_view = get_quick_config(conn)
    values = cfg_view.values
    preview_raw = intent.get("preview")
    preview: dict[str, Any] = preview_raw if isinstance(preview_raw, dict) else {}
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    cfg_raw = preview.get("cfg")
    frozen_cfg: dict[str, Any] = cfg_raw if isinstance(cfg_raw, dict) else {}

    if frozen_cfg and cfg_became_stricter(frozen_cfg, values):
        return "cfg_changed"

    universe = str(values.get("quick_exec_universe") or "core_explore")
    if not symbol_in_quick_exec_universe(conn, symbol, universe=universe):
        return "universe"

    busy = symbol_busy_for_bot(conn, symbol, exclude_id=str(intent["id"]))
    # Registration does not exist yet — busy for open Quick/watch/in-flight only.
    if busy in {"open_watch", "in_flight"}:
        return busy
    if busy == "quick_open":
        # Allow if the only open item is ourselves after a prior partial path; else refuse.
        return "quick_open"
    live_cap = int(values["quick_same_side_cap"])
    frozen_cap_raw = frozen_cfg.get("quick_same_side_cap")
    frozen_cap = int(frozen_cap_raw) if frozen_cap_raw is not None else live_cap
    if same_side_blocks(conn, side, cap=min(frozen_cap, live_cap)):
        return "same_side_cap"

    # Strict reads for Quick: never treat a malformed HTTP-200 payload as "no
    # orders" / "no position". position_risk already raises on non-list; wrap it
    # so TradeClientError becomes a refuse reason (not an uncaught handler_error).
    try:
        positions = trade.position_risk()
        if not isinstance(positions, list):
            return "fapi_read_failed:positions"
    except Exception:  # noqa: BLE001
        return "fapi_read_failed:positions"
    if any(str(p.symbol).upper() == symbol.upper() for p in positions):
        return "open_position"
    # Account-wide scope (same as prior all_open_orders() with no symbol).
    # strict=True so non-JSON / non-list HTTP-200 cannot collapse to [].
    try:
        regular = trade.open_orders(strict=True)
        algos = trade.open_algo_orders(strict=True)
    except TypeError:
        # Test doubles that omit the strict= kwarg.
        try:
            regular = trade.open_orders()
            algos = trade.open_algo_orders()
        except Exception:  # noqa: BLE001
            return "fapi_read_failed:orders"
    except Exception:  # noqa: BLE001
        return "fapi_read_failed:orders"
    if not isinstance(regular, list) or not isinstance(algos, list):
        return "fapi_read_failed:orders"
    orders = [*regular, *algos]
    if any_non_jv_open_order(orders, symbol):
        return "non_jv_order"

    entry = Decimal(str(preview["entry"]))
    stop = Decimal(str(preview["stop"]))
    preview_qty = Decimal(str(preview["qty"]))
    risk_pct = Decimal(str(preview.get("risk_pct_used") or cfg_val(frozen_cfg, "risk_used", "0.5")))
    fee_bps = Decimal(str(cfg_val(frozen_cfg, "quick_fee_bps_per_side", values["quick_fee_bps_per_side"])))
    chase_r = Decimal(str(cfg_val(frozen_cfg, "quick_chase_r", values["quick_chase_r"])))
    buf_pct = Decimal(str(cfg_val(frozen_cfg, "quick_stop_buffer_pct", values["quick_stop_buffer_pct"])))
    buf_ticks = int(cfg_val(frozen_cfg, "quick_stop_buffer_ticks", values["quick_stop_buffer_ticks"]))
    max_fee_r = Decimal(str(cfg_val(frozen_cfg, "quick_max_fee_r", values["quick_max_fee_r"])))
    lev_cap = int(effective_quick_values(cfg_view)["lev_used"])
    if frozen_cfg.get("lev_used") is not None:
        lev_cap = min(lev_cap, int(frozen_cfg["lev_used"]))

    try:
        mark = Decimal(str(trade.mark_price(symbol)))
    except Exception:  # noqa: BLE001
        logger.warning("quick confirm mark read failed")
        return "fapi_read_failed:mark"
    if not mark.is_finite() or mark <= 0:
        return "fapi_read_failed:mark"
    # Chase against frozen preview levels BEFORE testnet remaps entry→mark
    # (mapping would make chase always zero). Preview entry is the quote-time
    # reference (mainnet or demo mark frozen at confirm-card).
    if quick_chase_exceeded(side=side, entry=entry, stop=stop, mark=mark, chase_r=chase_r):
        return "chase"
    try:
        filters = trade.symbol_filters(symbol)
    except Exception:  # noqa: BLE001
        logger.warning("quick confirm filters read failed")
        return "fapi_read_failed:filters"
    # Testnet: map mainnet preview levels by % onto the demo mark after chase,
    # then round stop/target to tick in the SAFE direction BEFORE sizing/budget
    # so the persisted preview matches what run_entry_sequence will submit.
    # A preview that already carries testnet_levels was remapped at qk:ex.
    if assist_execute_mode() == "testnet":
        t1_prev = Decimal(str(preview.get("t1") or preview.get("target") or entry))
        if not preview.get("testnet_levels"):
            stop, t1_mapped = _apply_pct_levels(
                mainnet_entry=entry,
                mainnet_stop=stop,
                mainnet_target=t1_prev,
                testnet_mark=mark,
                side=side,
            )
        else:
            t1_mapped = t1_prev
        stop = round_level_to_tick(stop, filters.tick_size, side=side, kind="stop")
        t1_mapped = round_level_to_tick(t1_mapped, filters.tick_size, side=side, kind="target")
        entry = mark
        preview = {
            **preview,
            "entry": str(entry),
            "stop": str(stop),
            "t1": str(t1_mapped),
            "target": str(t1_mapped),
        }

    if not quick_stop_buffer_ok(
        side=side,
        mark=mark,
        stop=stop,
        tick=filters.tick_size,
        buffer_pct=buf_pct,
        buffer_ticks=buf_ticks,
    ):
        return "stop_buffer"
    r_dist = abs(mark - stop)
    if r_dist <= 0:
        return "stop_wrong_side"
    if side == "long" and stop >= mark:
        return "stop_wrong_side"
    if side == "short" and stop <= mark:
        return "stop_wrong_side"
    from jarvise_assist.sizing import round_trip_fee_rate

    fee_r = (round_trip_fee_rate(fee_bps) * mark) / r_dist
    if fee_r > max_fee_r:
        return "fee_r"

    try:
        balance, available = trade.usdt_wallet_and_available()
    except Exception as exc:  # noqa: BLE001
        logger.warning("confirm guards balance read failed type=%s", type(exc).__name__)
        return "fapi_read_failed:balance"
    resized = size_signal(
        symbol=symbol,
        side=side,
        entry=mark,
        stop=stop,
        balance=balance,
        risk_pct=risk_pct,
        step_size=filters.step_size,
        fee_bps_per_side=fee_bps,
    )
    if resized is None:
        return "below_min_notional"
    qty = min(resized.qty, preview_qty)
    if qty <= 0:
        return "below_min_notional"
    if below_min_notional(
        qty=qty,
        notional=qty * mark,
        min_qty=filters.min_qty,
        min_notional=filters.min_notional,
    ):
        return "below_min_notional"

    loss_at_stop = qty * abs(mark - stop)
    budget = balance * (risk_pct / Decimal("100")) if balance > 0 else Decimal("0")
    if budget > 0 and real_stop_loss_usdt(qty=qty, entry=mark, stop=stop, fee_bps_per_side=fee_bps) > budget:
        return "budget_exceeded"

    cap_pct = Decimal(str(cfg_val(frozen_cfg, "quick_risk_cap_pct", values["quick_risk_cap_pct"])))
    # Cap check must not count a registration that does not exist yet.
    cap_hit = check_quick_and_portfolio_caps(
        conn,
        balance=balance,
        new_risk=loss_at_stop,
        positions=positions,
        orders=orders,
        now_ms=now_ms_value,
        cap_pct=cap_pct,
    )
    if cap_hit:
        return cap_hit

    notional = qty * mark
    uncapped = int(math.ceil(float(notional / balance))) if balance > 0 else int(preview.get("leverage") or 1)
    leverage = min(uncapped, lev_cap) if uncapped > 0 else 1
    sized = dc_replace(
        resized,
        entry=mark,
        stop=stop,
        target=Decimal(str(preview.get("t1") or preview.get("target") or mark)),
        qty=qty,
        notional=notional,
        loss_at_stop=loss_at_stop,
        r_distance=abs(mark - stop),
        leverage=leverage,
        leverage_capped=uncapped > lev_cap,
        uncapped_leverage=max(1, uncapped),
        step_size=filters.step_size,
        balance_usdt=balance,
        budget_usdt=budget if budget > 0 else resized.budget_usdt,
    )
    cand = SignalCandidate(sized=sized, confidence=1.0, symbol_rank=0)
    # intentional, owner decision — balance-based leverage, lev_cap enforced separately
    admitted, dropped = assign_shared_leverage([cand], available_balance=available, max_leverage=leverage)
    if dropped or not admitted:
        return "margin_cap"
    final = admitted[0].sized
    # Margin shrink can drop below exchange minimums — refuse before any write.
    if below_min_notional(
        qty=final.qty,
        notional=final.qty * mark,
        min_qty=filters.min_qty,
        min_notional=filters.min_notional,
    ):
        return "below_min_notional"

    t1 = Decimal(str(preview.get("t1") or preview.get("target") or "0"))
    tp1_raw = cfg_val(frozen_cfg, "quick_tp1_close_pct", values["quick_tp1_close_pct"])
    tp1_pct = Decimal(str(tp1_raw))
    close_q, _leave_q, refuse = half_close_legs(
        final.qty,
        step=filters.step_size,
        min_qty=filters.min_qty,
        min_notional=filters.min_notional,
        mark=t1 if t1 > 0 else mark,
        close_pct=tp1_pct,
    )
    tp_half = close_q if refuse is None and tp1_pct > 0 else None

    updated_preview = {
        **preview,
        "qty": str(final.qty),
        "confirm_entry": str(final.entry),
        "entry": str(final.entry),
        "stop": str(stop),
        "t1": str(t1),
        "target": str(t1),
        "tp_half_qty": str(tp_half) if tp_half is not None else None,
        "tp_refuse": refuse,
        "notional": str(final.notional),
        "leverage": int(final.leverage),
        "loss_at_stop": str(final.loss_at_stop),
        "r_distance": str(final.r_distance),
        "risk_pct_used": str(risk_pct),
    }
    try:
        update_exec_intent_preview(conn, str(intent["id"]), updated_preview)
        intent["preview"] = updated_preview
    except Exception as exc:  # noqa: BLE001
        logger.warning("quick update_exec_intent_preview failed type=%s", type(exc).__name__)
        return "below_min_notional"
    try:
        set_exec_intent_ref(
            conn,
            str(intent["id"]),
            ref_price=str(mark),
            ref_source="confirm_mark",
            ref_at_ms=int(now_ms_value),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("quick set_exec_intent_ref failed type=%s", type(exc).__name__)
    # Silence unused import warning path for MSG_CFG_CHANGED (mapped in _reason_th).
    _ = MSG_CFG_CHANGED
    return None


def _placement_log_client_ids(conn: Any, intent_id: str) -> set[str]:
    """Client ids that have a stop or recover_slr placement row."""
    rows = conn.execute(
        """
        SELECT client_order_id FROM assist_exec_log
        WHERE intent_id=? AND step IN ('stop', 'recover_slr')
          AND client_order_id IS NOT NULL
        """,
        (intent_id,),
    ).fetchall()
    out: set[str] = set()
    for row in rows:
        cid = row[0] if not hasattr(row, "keys") else row["client_order_id"]
        if cid:
            out.add(str(cid))
    return out


def _verify_stop_ids(
    trade: BinanceTradeClient,
    *,
    conn: Any,
    symbol: str,
    intent_id: str,
    side: str,
    stop: Decimal,
    position_qty: Decimal,
    tags: tuple[str, ...] = ("sl0", "sl1", "slr"),
) -> tuple[StopVerifyResult, str | None, list[dict[str, Any]] | None]:
    """Return (best_result, verified_tag, open_list). Prefer sl0, then slr, then sl1.

    Fetches openAlgoOrders once. algoOrder GET for tags with a placement log or an
    in-memory attempt from this call (a failed audit write still counts).
    """
    flat = False
    try:
        flat = len(trade.position_risk(symbol=symbol)) == 0
    except Exception:  # noqa: BLE001
        flat = False
    try:
        open_list = trade.open_algo_orders(symbol=symbol, strict=True)
    except Exception:  # noqa: BLE001
        return StopVerifyResult.UNVERIFIABLE, None, None
    remembered = _ATTEMPTED_STOP_IDS.get()
    in_memory = set(remembered) if remembered else set()
    try:
        placed = _placement_log_client_ids(conn, intent_id) | in_memory
    except Exception as exc:  # noqa: BLE001 — audit read must not skip the exact-id lookup
        logger.warning(
            "placement log read failed intent=%s type=%s; querying exact stop ids",
            intent_id,
            type(exc).__name__,
        )
        placed = {client_order_id(intent_id, t) for t in tags} | in_memory
    close_side = _closing_side(side)
    best: StopVerifyResult = StopVerifyResult.NOT_PROTECTED
    verified_tag: str | None = None
    saw_unverifiable = False
    for tag in tags:
        cid = client_order_id(intent_id, tag)
        result = verify_our_stop(
            trade,
            symbol=symbol,
            client_id=cid,
            closing_side=close_side,
            planned_stop=stop,
            position_qty=position_qty,
            position_flat=flat,
            open_list=open_list,
            query_if_missing=cid in placed,
        )
        if result == StopVerifyResult.VERIFIED:
            if verified_tag is None or tag == "sl0":
                verified_tag = tag
                best = StopVerifyResult.VERIFIED
            if tag == "sl0":
                return StopVerifyResult.VERIFIED, "sl0", open_list
        elif result == StopVerifyResult.CLOSED_BY_STOP:
            return StopVerifyResult.CLOSED_BY_STOP, tag, open_list
        elif result == StopVerifyResult.UNVERIFIABLE:
            saw_unverifiable = True
    if best == StopVerifyResult.VERIFIED:
        return best, verified_tag, open_list
    if saw_unverifiable:
        return StopVerifyResult.UNVERIFIABLE, None, open_list
    return StopVerifyResult.NOT_PROTECTED, None, open_list


def _cancel_dup_stops_after_verified(
    trade: BinanceTradeClient,
    *,
    conn: Any,
    intent_id: str,
    symbol: str,
    keep_tag: str,
) -> bool:
    """Cancel other stop tags only when they were logged as placed and are still open."""
    try:
        placed = _placement_log_client_ids(conn, intent_id)
    except Exception as exc:  # noqa: BLE001 — a failed audit read cancels nothing
        logger.warning(
            "dup stop placement log read failed %s type=%s",
            symbol,
            type(exc).__name__,
        )
        return False
    try:
        open_list = trade.open_algo_orders(symbol=symbol, strict=True)
    except Exception:  # noqa: BLE001
        logger.warning("dup stop list failed %s", symbol)
        return False
    open_ids = {str(order.get("clientAlgoId") or order.get("clientOrderId") or "") for order in open_list}
    all_ok = True
    for tag in ("sl0", "sl1", "slr"):
        if tag == keep_tag:
            continue
        cid = client_order_id(intent_id, tag)
        if cid not in placed or cid not in open_ids:
            continue
        if not _cancel_algo_client_ok(
            trade,
            symbol=symbol,
            client_algo_id=cid,
            conn=conn,
            intent_id=intent_id,
            step="dup_stop_cancel",
        ):
            all_ok = False
    return all_ok


def _stop_attempt_tags(
    intent_id: str,
    client_id: str,
    *,
    attempt_sl1_on_unknown: bool,
) -> list[tuple[str, str]]:
    if not attempt_sl1_on_unknown:
        tag = "slr"
        if client_id.endswith("-sl0"):
            tag = "sl0"
        elif client_id.endswith("-sl1"):
            tag = "sl1"
        return [(tag, client_id)]
    return [
        ("sl0", client_order_id(intent_id, "sl0")),
        ("sl1", client_order_id(intent_id, "sl1")),
    ]


def _read_back_stop(
    trade: BinanceTradeClient,
    *,
    symbol: str,
    client_id: str,
    closing_side: str,
    stop: Decimal,
    qty: Decimal,
) -> StopVerifyResult:
    return verify_our_stop(
        trade,
        symbol=symbol,
        client_id=client_id,
        closing_side=closing_side,
        planned_stop=stop,
        position_qty=qty,
        position_flat=False,
    )


def _grace_reread_stop(
    trade: BinanceTradeClient,
    *,
    symbol: str,
    client_id: str,
    closing_side: str,
    stop: Decimal,
    qty: Decimal,
    sleep: Callable[[float], None],
) -> StopVerifyResult:
    """Up to three more reads, one second apart, after a success POST looked unprotected.

    -2011/-2013 stay NOT_PROTECTED. A failed or non-list read is UNVERIFIABLE.
    """
    last = StopVerifyResult.NOT_PROTECTED
    for _ in range(3):
        sleep(1)
        last = _read_back_stop(
            trade,
            symbol=symbol,
            client_id=client_id,
            closing_side=closing_side,
            stop=stop,
            qty=qty,
        )
        if last in {
            StopVerifyResult.VERIFIED,
            StopVerifyResult.CLOSED_BY_STOP,
            StopVerifyResult.UNVERIFIABLE,
        }:
            return last
    return last


def _place_and_verify_stop(
    trade: BinanceTradeClient,
    *,
    conn: Any,
    intent_id: str,
    symbol: str,
    side: str,
    qty: Decimal,
    stop: Decimal,
    client_id: str,
    sleep: Callable[[float], None],
    attempt_sl1_on_unknown: bool = True,
) -> tuple[StopVerifyResult, str | None, str | None]:
    """Place STOP_MARKET and verify. Returns (result, verified_tag, err).

    Emergency close is for the caller, and only when this does not return
    VERIFIED or UNVERIFIABLE. UNVERIFIABLE means a stop POST returned a success
    body with an algo id and a read-back could not be read. A success body with
    an algo id never posts another stop tag. A mark-read failure or ConnectError
    before the POST is not sent: try the next tag. Any other miss tries sl1
    (when enabled), then one final verify.
    """
    close_side = _closing_side(side)
    stop_err: str | None = None
    attempts = _stop_attempt_tags(intent_id, client_id, attempt_sl1_on_unknown=attempt_sl1_on_unknown)
    for index, (tag, scid) in enumerate(attempts):
        if index > 0:
            flat = _position_flat_now(trade, symbol=symbol)
            if flat is True:
                return StopVerifyResult.CLOSED_BY_STOP, None, stop_err
        try:
            mark = trade.mark_price(symbol)
        except Exception as exc:  # noqa: BLE001 — not sent; try the next stop id
            stop_err = type(exc).__name__
            logger.warning("mark read failed before stop %s: %s", scid, stop_err)
            continue
        if (side == "long" and mark <= stop) or (side == "short" and mark >= stop):
            stop_err = "would trigger"
            _log_write(
                conn,
                intent_id=intent_id,
                step="stop",
                endpoint="/fapi/v1/algoOrder",
                client_order_id=scid,
                http_status=400,
                binance_code=-2021,
            )
            continue
        try:
            algo = trade.place_algo_stop(
                symbol=symbol,
                side=close_side,
                qty=qty,
                trigger=stop,
                order_type="STOP_MARKET",
                client_id=scid,
            )
        except httpx.ConnectError as exc:
            stop_err = str(exc)
            _log_write(
                conn,
                intent_id=intent_id,
                step="stop",
                endpoint="/fapi/v1/algoOrder",
                client_order_id=scid,
            )
            vr = _read_back_stop(
                trade,
                symbol=symbol,
                client_id=scid,
                closing_side=close_side,
                stop=stop,
                qty=qty,
            )
            if vr == StopVerifyResult.VERIFIED:
                return vr, tag, None
            if vr == StopVerifyResult.CLOSED_BY_STOP:
                return vr, tag, None
            continue
        except Exception as exc:  # noqa: BLE001
            stop_err = str(exc)
            _log_exchange_error(
                conn,
                exc,
                intent_id=intent_id,
                step="stop",
                endpoint="/fapi/v1/algoOrder",
                client_order_id=scid,
            )
            if getattr(exc, "venue_window_refused", False):
                return StopVerifyResult.NOT_PROTECTED, None, VENUE_WINDOW_MSG
            if _is_clear_rejection(exc):
                continue
            if index == 0 and len(attempts) > 1:
                sleep(1)
            vr = _read_back_stop(
                trade,
                symbol=symbol,
                client_id=scid,
                closing_side=close_side,
                stop=stop,
                qty=qty,
            )
            if vr == StopVerifyResult.VERIFIED:
                return vr, tag, None
            if vr == StopVerifyResult.CLOSED_BY_STOP:
                return vr, tag, None
            continue
        algo_id = str(algo.get("algoId") or "")
        _log_write(
            conn,
            intent_id=intent_id,
            step="stop",
            endpoint="/fapi/v1/algoOrder",
            client_order_id=scid,
            http_status=200,
            order_or_algo_id=algo_id,
        )
        vr = _read_back_stop(
            trade,
            symbol=symbol,
            client_id=scid,
            closing_side=close_side,
            stop=stop,
            qty=qty,
        )
        if vr == StopVerifyResult.VERIFIED:
            return vr, tag, None
        if vr == StopVerifyResult.CLOSED_BY_STOP:
            return vr, tag, None
        if algo_id and vr == StopVerifyResult.UNVERIFIABLE:
            return StopVerifyResult.UNVERIFIABLE, None, stop_err
        if algo_id and vr == StopVerifyResult.NOT_PROTECTED:
            vr = _grace_reread_stop(
                trade,
                symbol=symbol,
                client_id=scid,
                closing_side=close_side,
                stop=stop,
                qty=qty,
                sleep=sleep,
            )
            if vr == StopVerifyResult.VERIFIED:
                return vr, tag, None
            if vr == StopVerifyResult.CLOSED_BY_STOP:
                return vr, tag, None
            if vr == StopVerifyResult.UNVERIFIABLE:
                return StopVerifyResult.UNVERIFIABLE, None, stop_err
        if algo_id:
            # Success with an algo id: never place another tag in this sequence.
            break
    final_vr, final_tag, _open_list = _verify_stop_ids(
        trade,
        conn=conn,
        symbol=symbol,
        intent_id=intent_id,
        side=side,
        stop=stop,
        position_qty=qty,
    )
    if final_vr == StopVerifyResult.VERIFIED and final_tag is not None:
        return final_vr, final_tag, stop_err
    if final_vr == StopVerifyResult.CLOSED_BY_STOP:
        return final_vr, final_tag, stop_err
    return StopVerifyResult.NOT_PROTECTED, None, stop_err


def _emergency_close_reply(
    trade: BinanceTradeClient,
    *,
    conn: Any,
    intent_id: str,
    symbol: str,
    side: str,
    qty: Decimal,
    stop: Decimal,
    stop_err: str | None,
    sleep: Callable[[float], None],
    unresolved_as_unknown: bool = False,
    mkt_client_id: str | None = None,
    keep_unknown_if_not_final: bool = False,
) -> ExecResult:
    try:
        closed = _emergency_close_verified(
            trade,
            conn=conn,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            qty=qty,
            sleep=sleep,
        )
        window_refused = False
    except VenueWindowRefused:
        closed = False
        window_refused = True
    if closed:
        # Quick: resolve market orderId after confirmed flat so sync can tag fills.
        if mkt_client_id:
            _ensure_mkt_order_id_logged(
                trade, conn, intent_id=intent_id, symbol=symbol, client_id=mkt_client_id
            )
        cancel_ok = _orphan_cancel_after_close(trade, conn=conn, intent_id=intent_id, symbol=symbol)
        text = f"{MSG_STOP_CLOSED} ({stop_err or 'stop failed'})"
        if not cancel_ok:
            text = f"{text}\n{_orphan_cancel_warning(symbol)}"
        # Non-terminal Quick entry: keep unknown so recovery watches for late fills.
        # Main callers leave keep_unknown_if_not_final=False → failed (5608315).
        status = "unknown" if keep_unknown_if_not_final else "failed"
        return _exec_result(text, status=status)
    remain_qty = qty
    try:
        still = trade.position_risk(symbol=symbol)
        if still:
            remain_qty = still[0].qty
    except Exception:  # noqa: BLE001
        pass
    # Unresolved close may leave exposure — keep unknown for recovery when requested.
    # A window refusal is not terminal: recovery holds, then places the stop.
    result = _exec_result(
        _msg_close_unconfirmed(symbol, side, qty=remain_qty, stop=stop),
        status="unknown" if unresolved_as_unknown or window_refused else "failed",
    )
    if window_refused:
        result.venue_window_refused = True
    return result


@_with_attempted_stops
def run_entry_sequence(
    conn: Any,
    intent_id: str,
    *,
    trade: BinanceTradeClient,
    sleep: Callable[[float], None] = time.sleep,
    origin: str | None = None,
) -> str:
    intent = get_exec_intent(conn, intent_id)
    if intent is None:
        return _exec_result("ไม่พบคำสั่ง", status="failed")
    preview = intent["preview"]
    if not isinstance(preview, dict):
        preview = {}
    preview_origin = str(preview.get("origin") or "") or None
    origin = origin or preview_origin
    is_quick = origin == "quick"
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    qty = Decimal(str(preview["qty"]))
    stop = Decimal(str(preview["stop"]))
    target = Decimal(str(preview.get("target") or preview.get("t1") or "0"))
    leverage = int(preview["leverage"])
    filters = trade.symbol_filters(symbol)
    stop = round_level_to_tick(stop, filters.tick_size, side=side, kind="stop")
    target = round_level_to_tick(target, filters.tick_size, side=side, kind="target")
    open_side = _opening_side(side)
    close_side = _closing_side(side)

    # Pre-send position baseline. Guard already requires flat; refuse if not.
    try:
        baseline = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        logger.exception("position baseline failed before market")
        return _exec_result(MSG_BINANCE_NOT_SENT, status="failed")
    if baseline:
        return _exec_result(_reason_th("open_position"), status="failed")
    _log_write(
        conn,
        intent_id=intent_id,
        step="position_baseline",
        endpoint="/fapi/v3/positionRisk",
        http_status=200,
    )

    # Clear stale jv- stop/TP before opening (never blocks the entry).
    # The exempt set is read after the exchange list, inside the cancel helper.
    def _load_premarket() -> frozenset[str]:
        try:
            return quick_sweep_exempt_ids(conn, symbol=symbol)
        except QuickSweepReadError as exc:
            logger.warning("pre-market jv- cancel failed %s: %s", symbol, exc.cause_type)
            raise

    try:
        active = quick_sweep_exemption_on(conn)
    except QuickSweepReadError as exc:
        logger.warning("pre-market jv- cancel failed %s: %s", symbol, exc.cause_type)
    else:
        try:
            if active:
                cancel_jv_orders_for_symbol(trade, symbol, skip_client_ids=_load_premarket)
            else:
                cancel_jv_orders_for_symbol(trade, symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("pre-market jv- cancel failed %s: %s", symbol, type(exc).__name__)

    try:
        trade.set_isolated(symbol)
        _log_write(
            conn, intent_id=intent_id, step="marginType", endpoint="/fapi/v1/marginType", http_status=200
        )
    except (httpx.HTTPError, ProviderError) as exc:
        logger.warning("pre-market marginType network error %s", type(exc).__name__)
        return _exec_result(MSG_BINANCE_NOT_SENT, status="failed")
    except TradeClientError as exc:
        _log_exchange_error(
            conn,
            exc,
            intent_id=intent_id,
            step="marginType",
            endpoint="/fapi/v1/marginType",
        )
        refused = _window_result(exc)
        if refused is not None:
            return refused
        if exc.binance_code != -4046:
            return _exec_result(f"ตั้ง isolated ไม่ได้: {_reason_th(str(exc))}", status="failed")

    try:
        trade.set_leverage(symbol, leverage)
        _log_write(conn, intent_id=intent_id, step="leverage", endpoint="/fapi/v1/leverage", http_status=200)
    except (httpx.HTTPError, ProviderError) as exc:
        logger.warning("pre-market leverage network error %s", type(exc).__name__)
        return _exec_result(MSG_BINANCE_NOT_SENT, status="failed")
    except TradeClientError as exc:
        _log_exchange_error(
            conn,
            exc,
            intent_id=intent_id,
            step="leverage",
            endpoint="/fapi/v1/leverage",
        )
        refused = _window_result(exc)
        if refused is not None:
            return refused
        return _exec_result(f"ตั้ง leverage ไม่ได้: {exc}", status="failed")

    cid = client_order_id(intent_id, "mkt")
    fill: dict[str, Any] | None = None
    # Main and Quick: persist attempt evidence BEFORE send. Fail closed if the write
    # fails (nothing reached the exchange). After send, audit writes are best-effort
    # so a DB error cannot abort SL placement or leave an unprotected fill, and the
    # attempt row keeps a later handler error at unknown (recoverable), never
    # failed/not_sent (Astra A01).
    be_token: contextvars.Token[bool] | None = None
    try:
        _log_write(
            conn,
            intent_id=intent_id,
            step="market_attempt",
            endpoint="/fapi/v1/order",
            client_order_id=cid,
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "%s market_attempt log failed intent=%s — not sending",
            "quick" if is_quick else "main",
            intent_id,
        )
        return _exec_result(MSG_BINANCE_NOT_SENT, status="failed")
    be_token = _BEST_EFFORT_EXEC_LOG.set(True)
    try:
        try:
            fill = trade.market_order(symbol=symbol, side=open_side, qty=qty, client_id=cid)
            _log_write(
                conn,
                intent_id=intent_id,
                step="market",
                endpoint="/fapi/v1/order",
                client_order_id=cid,
                http_status=200,
                order_or_algo_id=str(fill.get("orderId") or ""),
            )
            outcome = classify_order_body(fill)
            if outcome == OrderOutcome.NOT_FILLED:
                return _exec_result("เข้าไม้ไม่สำเร็จ", status="failed")
            if outcome == OrderOutcome.UNKNOWN:
                # executedQty 0 / NEW — query before giving up.
                queried = _query_fill_after_unknown(
                    trade,
                    symbol=symbol,
                    client_id=cid,
                    conn=conn,
                    intent_id=intent_id,
                    step="market_query",
                    sleep=sleep,
                )
                if queried.kind == QueryResultKind.FOUND and queried.order is not None:
                    if classify_order_body(queried.order) == OrderOutcome.FILLED:
                        fill = queried.order
                    elif classify_order_body(queried.order) == OrderOutcome.NOT_FILLED:
                        return _exec_result("เข้าไม้ไม่สำเร็จ", status="failed")
                    else:
                        try:
                            pos_fill = _fill_from_position(trade, symbol=symbol)
                        except Exception:  # noqa: BLE001
                            pos_fill = None
                        if pos_fill is None:
                            return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")
                        # Main: base fill dict. Quick: non-final so recovery re-reads.
                        fill = {
                            "executedQty": str(pos_fill[0]),
                            "avgPrice": str(pos_fill[1]),
                            "orderId": "",
                        }
                        if is_quick:
                            fill["status"] = "NEW"
                else:
                    try:
                        pos_fill = _fill_from_position(trade, symbol=symbol)
                    except Exception:  # noqa: BLE001
                        logger.exception("position read failed after unknown market body")
                        return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")
                    if pos_fill is not None:
                        fill = {
                            "executedQty": str(pos_fill[0]),
                            "avgPrice": str(pos_fill[1]),
                            "orderId": "",
                        }
                        if is_quick:
                            fill["status"] = "NEW"
                    else:
                        return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")
        except Exception as exc:  # noqa: BLE001
            _log_exchange_error(
                conn,
                exc,
                intent_id=intent_id,
                step="market",
                endpoint="/fapi/v1/order",
                client_order_id=cid,
            )
            refused = _window_result(exc)
            if refused is not None:
                return refused
            if _is_clear_rejection(exc):
                return _exec_result(f"เข้าไม้ไม่สำเร็จ: {exc}", status="failed")
            recovered = _query_fill_after_unknown(
                trade,
                symbol=symbol,
                client_id=cid,
                conn=conn,
                intent_id=intent_id,
                step="market_query",
                sleep=sleep,
            )
            if recovered.kind == QueryResultKind.FOUND and recovered.order is not None:
                if classify_order_body(recovered.order) == OrderOutcome.FILLED:
                    fill = recovered.order
                elif classify_order_body(recovered.order) == OrderOutcome.NOT_FILLED:
                    return _exec_result("เข้าไม้ไม่สำเร็จ", status="failed")
                else:
                    fill = None
            else:
                fill = None
            if fill is None:
                try:
                    pos_fill = _fill_from_position(trade, symbol=symbol)
                except Exception:  # noqa: BLE001
                    logger.exception("position read failed after unknown market result")
                    return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")
                if pos_fill is not None:
                    # Query unreadable/not_found but position present → continue to stop.
                    fill = {
                        "executedQty": str(pos_fill[0]),
                        "avgPrice": str(pos_fill[1]),
                        "orderId": "",
                    }
                    if is_quick:
                        fill["status"] = "NEW"
                else:
                    # First-burst not_found + flat (or unreadable + flat) → unknown, not failed.
                    return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")

        assert fill is not None
        exec_qty = executed_qty(fill)
        avg = _positive_fill_price(fill)
        if exec_qty <= 0:
            return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")

        # Quick non-terminal partial: protect current position qty; keep unknown for recovery.
        order_final = _order_is_final(fill)
        protect_qty = exec_qty
        if is_quick and not order_final:
            try:
                pos_fill = _fill_from_position(trade, symbol=symbol)
            except Exception:  # noqa: BLE001
                pos_fill = None
            if pos_fill is not None and pos_fill[0] > 0:
                protect_qty = pos_fill[0]

        vr, keep_tag, stop_err = _place_and_verify_stop(
            trade,
            conn=conn,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            qty=protect_qty,
            stop=stop,
            client_id=client_order_id(intent_id, "sl0"),
            sleep=sleep,
            attempt_sl1_on_unknown=True,
        )
        if vr == StopVerifyResult.CLOSED_BY_STOP:
            # Quick: done only with terminal market-order evidence (partial may still grow).
            if is_quick and not order_final:
                return _exec_result(MSG_ALREADY_CLOSED, status="unknown")
            return _exec_result(MSG_ALREADY_CLOSED, status="done")
        if vr == StopVerifyResult.UNVERIFIABLE:
            return _exec_result(
                msg_stop_unverifiable(symbol=symbol, qty=protect_qty, stop=stop),
                status="unknown",
            )
        if vr != StopVerifyResult.VERIFIED:
            if _position_flat_now(trade, symbol=symbol) is True:
                if is_quick and not order_final:
                    return _exec_result(MSG_ALREADY_CLOSED, status="unknown")
                return _exec_result(MSG_ALREADY_CLOSED, status="done")
            return _emergency_close_reply(
                trade,
                conn=conn,
                intent_id=intent_id,
                symbol=symbol,
                side=side,
                qty=protect_qty,
                stop=stop,
                stop_err=stop_err,
                sleep=sleep,
                unresolved_as_unknown=is_quick,
                mkt_client_id=cid if is_quick else None,
                keep_unknown_if_not_final=is_quick and not order_final,
            )
        if _position_flat_now(trade, symbol=symbol) is True:
            if is_quick and not order_final:
                return _exec_result(MSG_ALREADY_CLOSED, status="unknown")
            return _exec_result(MSG_ALREADY_CLOSED, status="done")
        if keep_tag is not None:
            _cancel_dup_stops_after_verified(
                trade, conn=conn, intent_id=intent_id, symbol=symbol, keep_tag=keep_tag
            )
        # Quick attribution only after protective SL — never delay main-path stop placement.
        if is_quick:
            _ensure_mkt_order_id_logged(trade, conn, intent_id=intent_id, symbol=symbol, client_id=cid)

        tp_note = ""
        tp_qty_used: Decimal | None = None
        if is_quick:
            # (a) TP1 share only — never a full-qty TP by default. SL stays on full qty.
            from jarvise_assist.quick_execute import MSG_QUICK_NO_TP1, MSG_QUICK_TP1_OFF
            from jarvise_assist.quick_execute import cfg_val as _cfg_val

            qcfg_raw = preview.get("cfg")
            qcfg: dict[str, Any] = qcfg_raw if isinstance(qcfg_raw, dict) else {}
            tp1_raw = _cfg_val(qcfg, "quick_tp1_close_pct", "50")
            tp1_pct = Decimal(str(tp1_raw))
            t1 = Decimal(str(preview.get("t1") or target))
            # Prefer avg for TP1 distance when known; else preview entry.
            base_px = avg if (avg is not None and avg > 0) else Decimal(str(preview.get("entry") or stop))
            r_dist = abs(base_px - stop)
            tp1_r = Decimal(str(_cfg_val(qcfg, "quick_tp1_r", "1")))
            if side == "long":
                t1 = base_px + tp1_r * r_dist
            else:
                t1 = base_px - tp1_r * r_dist
            t1 = round_level_to_tick(t1, filters.tick_size, side=side, kind="target")
            close_q, _leave, refuse = half_close_legs(
                protect_qty,
                step=filters.step_size,
                min_qty=filters.min_qty,
                min_notional=filters.min_notional,
                mark=t1,
                close_pct=tp1_pct,
            )
            if refuse is None and tp1_pct > 0 and close_q > 0:
                tcid = client_order_id(intent_id, "tp")
                placed = False
                try:
                    algo_tp = trade.place_algo_stop(
                        symbol=symbol,
                        side=close_side,
                        qty=close_q,
                        trigger=t1,
                        order_type="TAKE_PROFIT_MARKET",
                        client_id=tcid,
                    )
                    placed = True
                    _log_write(
                        conn,
                        intent_id=intent_id,
                        step="tp",
                        endpoint="/fapi/v1/algoOrder",
                        client_order_id=tcid,
                        http_status=200,
                        order_or_algo_id=str(algo_tp.get("algoId") or ""),
                    )
                except Exception as exc:  # noqa: BLE001
                    _log_exchange_error(
                        conn,
                        exc,
                        intent_id=intent_id,
                        step="tp",
                        endpoint="/fapi/v1/algoOrder",
                        client_order_id=tcid,
                    )
                    if not _is_clear_rejection(exc):
                        found_tp = _safe_find_algo(trade, symbol=symbol, client_id=tcid)
                        if found_tp is not None:
                            placed = True
                            _log_write(
                                conn,
                                intent_id=intent_id,
                                step="tp",
                                endpoint="/fapi/v1/algoOrder",
                                client_order_id=tcid,
                                http_status=200,
                                order_or_algo_id=str(found_tp.get("algoId") or ""),
                            )
                        else:
                            tp_note = "\n⚠️ วาง TP1 ไม่ได้ — มี SL คุมเต็มจำนวน"
                    else:
                        tp_note = "\n⚠️ วาง TP1 ไม่ได้ — มี SL คุมเต็มจำนวน"
                    # Intent outcome is not "failed" — SL protects.
                if placed:
                    tp_qty_used = close_q
            elif tp1_pct <= 0:
                tp_note = "\n" + MSG_QUICK_TP1_OFF
                t1 = target
            else:
                tp_note = "\n" + MSG_QUICK_NO_TP1
                t1 = target
            target = t1
        else:
            # Main: recover a zero avgPrice after SL verification, then place backup TP.
            if avg is None:
                queried = _query_fill_after_unknown(
                    trade,
                    symbol=symbol,
                    client_id=cid,
                    conn=conn,
                    intent_id=intent_id,
                    step="entry_price_query",
                    sleep=sleep,
                )
                avg = _positive_fill_price(queried.order if queried.kind == QueryResultKind.FOUND else None)
                if avg is not None:
                    logger.info("entry fill price source=order_query intent_id=%s", intent_id)
                else:
                    try:
                        pos_fill = _fill_from_position(trade, symbol=symbol)
                    except Exception:  # noqa: BLE001
                        logger.exception("position read failed while resolving entry price")
                        pos_fill = None
                    if pos_fill is not None and pos_fill[1] > 0:
                        avg = pos_fill[1]
                        logger.info("entry fill price source=position_risk intent_id=%s", intent_id)
                    else:
                        logger.info("entry fill price source=unknown intent_id=%s", intent_id)
            fill_entry = avg if (avg is not None and avg > 0) else Decimal(str(preview.get("entry") or "0"))
            if fill_entry <= 0:
                fill_entry = stop
            mapped = bool(preview.get("testnet_mapped") or preview.get("mainnet_entry"))
            if mapped:
                preview_entry = Decimal(str(preview.get("entry") or fill_entry))
                preview_target = Decimal(str(preview.get("target") or target))
                if preview_entry > 0 and fill_entry > 0:
                    backup = fill_entry * (preview_target / preview_entry)
                else:
                    backup = preview_target
                backup = round_level_to_tick(backup, filters.tick_size, side=side, kind="target")
            else:
                computed = backup_tp_price(
                    side=side,
                    entry=fill_entry,
                    stop=stop,
                    tick=filters.tick_size,
                )
                backup = (
                    computed
                    if computed is not None
                    else round_level_to_tick(target, filters.tick_size, side=side, kind="target")
                )
            target = backup
            target_s = _fmt_price_tick(target, filters.tick_size)
            tcid = client_order_id(intent_id, "tp")
            try:
                algo_tp = trade.place_algo_stop(
                    symbol=symbol,
                    side=close_side,
                    qty=exec_qty,
                    trigger=target,
                    order_type="TAKE_PROFIT_MARKET",
                    client_id=tcid,
                )
                _log_write(
                    conn,
                    intent_id=intent_id,
                    step="tp",
                    endpoint="/fapi/v1/algoOrder",
                    client_order_id=tcid,
                    http_status=200,
                    order_or_algo_id=str(algo_tp.get("algoId") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                _log_exchange_error(
                    conn,
                    exc,
                    intent_id=intent_id,
                    step="tp",
                    endpoint="/fapi/v1/algoOrder",
                    client_order_id=tcid,
                )
                if not _is_clear_rejection(exc):
                    found_tp = _safe_find_algo(trade, symbol=symbol, client_id=tcid)
                    if found_tp is None:
                        tp_note = f"\n{MSG_TP_KEEP}"
                else:
                    tp_note = f"\n{MSG_TP_KEEP}"

        # RESULT can return avgPrice "0.000000". Recover after stop/TP so a slow query
        # cannot leave the position unprotected.
        if avg is None:
            queried = _query_fill_after_unknown(
                trade,
                symbol=symbol,
                client_id=cid,
                conn=conn,
                intent_id=intent_id,
                step="entry_price_query",
                sleep=sleep,
            )
            avg = _positive_fill_price(queried.order if queried.kind == QueryResultKind.FOUND else None)
            if avg is not None:
                logger.info("entry fill price source=order_query intent_id=%s", intent_id)
            else:
                try:
                    pos_fill = _fill_from_position(trade, symbol=symbol)
                except Exception:  # noqa: BLE001
                    logger.exception("position read failed while resolving entry price")
                    pos_fill = None
                if pos_fill is not None and pos_fill[1] > 0:
                    avg = pos_fill[1]
                    logger.info("entry fill price source=position_risk intent_id=%s", intent_id)
                else:
                    logger.info("entry fill price source=unknown intent_id=%s", intent_id)

        # Live-only: link watch / mark signal taken. Testnet must not touch live watch.
        # Never write entry=0 when fill price is still unknown.
        # (b) Quick origin: skip mark_signal_taken and assist_watch_position INSERT.
        if assist_execute_mode() == "live" and not is_quick:
            signal_id = preview.get("signal_id")
            if signal_id:
                try:
                    mark_signal_taken(conn, str(signal_id))
                except Exception:  # noqa: BLE001
                    logger.exception("mark_signal_taken failed")
            if avg is not None and avg > 0:
                try:
                    conn.execute(
                        """
                        INSERT INTO assist_watch_position (
                            symbol, position_side, side, entry, qty, in_universe,
                            signal_id, initial_stop, initial_stop_source, entry_time_ms,
                            no_stop_latched, last_seen_ms, closed_at_ms
                        ) VALUES (?, 'BOTH', ?, ?, ?, 1, ?, ?, 'signal', ?, 0, ?, NULL)
                        ON CONFLICT(symbol, position_side) DO UPDATE SET
                            side=excluded.side,
                            entry=excluded.entry,
                            qty=excluded.qty,
                            signal_id=COALESCE(excluded.signal_id, assist_watch_position.signal_id),
                            initial_stop=excluded.initial_stop,
                            initial_stop_source='signal',
                            entry_time_ms=excluded.entry_time_ms,
                            no_stop_latched=0,
                            last_seen_ms=excluded.last_seen_ms,
                            closed_at_ms=NULL,
                            atr_at_entry=NULL
                        """,
                        (
                            symbol,
                            side,
                            float(avg),
                            float(exec_qty),
                            str(signal_id) if signal_id else None,
                            float(stop),
                            int(now_ms()),
                            int(now_ms()),
                        ),
                    )
                    restamp_main_row(
                        conn,
                        kind="watch_position",
                        row_id=watch_row_id(symbol, "BOTH"),
                        now_ms=int(now_ms()),
                    )
                    conn.commit()
                except Exception:  # noqa: BLE001
                    logger.exception("watch link after entry failed")
            else:
                logger.warning(
                    "skip assist_watch_position insert: entry price unknown intent_id=%s",
                    intent_id,
                )

        side_l = "LONG" if side == "long" else "SHORT"
        stop_s = _fmt_price_tick(stop, filters.tick_size)
        target_s = _fmt_price_tick(target, filters.tick_size)
        # (c) Quick-specific Thai success text.
        if is_quick:
            # Non-terminal partial (or any non-final status with qty): protected but unknown
            # so recovery re-reads final fill / full stop coverage. Main path unchanged.
            done_status = "done" if order_final else "unknown"
            report_qty = protect_qty
            lev = int(preview.get("leverage") or leverage)
            if avg is None or avg <= 0:
                tp_line = f"TP1 {target_s} × {fmt_qty(tp_qty_used)}" if tp_qty_used is not None else "ไม่มี TP1"
                return _exec_result(
                    f"✅ Quick เข้า {symbol} {side_l}\nfill ราคายังไม่ยืนยัน × {report_qty}\n"
                    f"SL {stop_s} · {tp_line} · lev {lev}x{tp_note}",
                    status=done_status,
                )
            loss = abs(avg - stop) * report_qty
            avg_s = _fmt_price_tick(avg, filters.tick_size)
            if tp_qty_used is not None:
                tp_line = f"TP1 {target_s} × {fmt_qty(tp_qty_used)}"
            else:
                tp_line = "ไม่มี TP1"
            return _exec_result(
                (
                    f"✅ Quick เข้า {symbol} {side_l}\n"
                    f"fill {avg_s} × {report_qty}\n"
                    f"SL {stop_s} · {tp_line} · lev {lev}x\n"
                    f"ถ้าชน stop ≈ {loss.quantize(Decimal('0.01'))} USDT"
                    f"{tp_note}"
                ),
                status=done_status,
            )
        if avg is None or avg <= 0:
            return _exec_result(
                f"✅ เข้า {symbol} {side_l}\nfill ราคายังไม่ยืนยัน × {exec_qty}\n"
                f"stop {stop_s} · TP สำรอง {target_s} (ประมาณการ){tp_note}",
                status="done",
            )
        loss = abs(avg - stop) * exec_qty
        avg_s = _fmt_price_tick(avg, filters.tick_size)
        return _exec_result(
            (
                f"✅ เข้า {symbol} {side_l}\n"
                f"fill {avg_s} × {exec_qty}\n"
                f"stop {stop_s} · TP สำรอง {target_s}\n"
                f"ถ้าชน stop ≈ {loss.quantize(Decimal('0.01'))} USDT"
                f"{tp_note}"
            ),
            status="done",
        )

    finally:
        if be_token is not None:
            _BEST_EFFORT_EXEC_LOG.reset(be_token)


def _move_stop_buffer_ok(*, side: str, mark: Decimal, new_stop: Decimal, tick: Decimal) -> bool:
    """True when the new stop is far enough from mark (max(0.1% mark, 2×tick))."""
    min_gap = max(mark * Decimal("0.001"), tick * Decimal("2"))
    if side == "long":
        return mark - new_stop >= min_gap
    return new_stop - mark >= min_gap


def _stop_owner_label(order: dict[str, Any]) -> str:
    cid = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
    return "jv-" if cid.startswith("jv-") else "owner"


def _tick_from_preview(preview: Any) -> Decimal | None:
    """Tick stored on the intent. None for rows written before tick was saved."""
    if not isinstance(preview, dict):
        return None
    raw = preview.get("tick")
    if raw in (None, ""):
        return None
    try:
        tick = Decimal(str(raw))
    except Exception:  # noqa: BLE001 — a bad stored tick falls back to fmt_price
        return None
    return tick if tick > 0 else None


def _fmt_move_stop_price(value: Decimal, tick: Decimal | None) -> str:
    if tick is not None and tick > 0:
        return _fmt_price_tick(value, tick)
    return fmt_price(value)


def _cancel_old_stop_label(order: dict[str, Any], *, tick: Decimal | None = None) -> str:
    px = order_stop_price(order)
    px_s = _fmt_move_stop_price(px, tick) if px is not None else "?"
    return f"{px_s} ({_stop_owner_label(order)})"


def _send_fresh_move_stop_advice(
    conn: Any,
    *,
    symbol: str,
    side: str,
    pos: FuturesPosition,
    new_stop: Decimal,
    source: str,
    initial_stop: Decimal,
    protective: Decimal | None,
    mark: Decimal,
    tick: Decimal,
    now_ms_value: int,
    send: Callable[..., Any] | None,
    entry_time_ms: int | None = None,
) -> str | None:
    """Insert a new move_stop intent and send advice. Returns new intent id or None."""
    expires_at = int(now_ms_value) + MOVE_STOP_TTL_MS
    text = format_move_stop_advice(
        symbol=symbol,
        side=side,
        qty=pos.qty,
        old_stop=protective,
        new_stop=new_stop,
        mark=mark,
        entry=pos.entry_price,
        initial_stop=initial_stop,
        expires_at_ms=expires_at,
        tick=tick,
        source=source,
        legacy=uses_legacy_main_trail(int(entry_time_ms)) if entry_time_ms is not None else False,
    )
    new_id = insert_exec_intent(
        conn,
        kind="move_stop",
        symbol=symbol,
        side=side,
        preview={
            "stop": str(new_stop),
            "qty": str(pos.qty),
            "advice_text": text,
            "source": source,
            "tick": str(tick),
        },
        created_at_ms=int(now_ms_value),
        expires_at_ms=expires_at,
    )
    if send is not None:
        mid = send(
            text,
            reply_markup=move_stop_keyboard(new_id, new_stop=_fmt_price_tick(new_stop, tick)),
        )
        if mid is not None:
            set_exec_intent_message_id(conn, new_id, int(mid))
        if mid:
            # watch imports this module at load. Import here so `import watch` can finish first.
            from jarvise_assist.watch import approx_r_multiple

            r_now = approx_r_multiple(side=side, entry=pos.entry_price, initial_stop=initial_stop, mark=mark)
            log_card(
                conn,
                symbol=symbol,
                position_side=pos.position_side,
                side=side,
                kind="move_stop",
                source=source,
                shown_at_ms=int(now_ms_value),
                mark=mark,
                entry=pos.entry_price,
                initial_stop=initial_stop,
                qty=pos.qty,
                suggested_stop=new_stop,
                r_now=r_now,
                exchange_stop=protective,
                had_button=True,
                delivered=True,
                intent_id=new_id,
                entry_time_ms=entry_time_ms,
                entry_bar=False,
            )
    return new_id


def run_move_stop_sequence(
    conn: Any,
    intent_id: str,
    *,
    trade: BinanceTradeClient,
    send: Callable[..., Any] | None = None,
    now_ms_value: int | None = None,
) -> str:
    """Place a tighter STOP_MARKET (qty+reduceOnly), then cancel old protective stops."""
    intent = get_exec_intent(conn, intent_id)
    if intent is None:
        return "ไม่พบคำสั่ง"
    preview = intent["preview"]
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    button_stop = Decimal(str(preview["stop"]))
    via = str(preview.get("via") or "") if isinstance(preview, dict) else ""
    partial_be = via == "partial_be"
    ts = int(now_ms_value if now_ms_value is not None else now_ms())
    positions = trade.position_risk(symbol=symbol)
    if not positions:
        return MSG_ALREADY_CLOSED
    pos = positions[0]
    if pos.side != side:
        return _reason_th("wrong_side")
    filters = trade.symbol_filters(symbol)
    tick = filters.tick_size if filters.tick_size > 0 else Decimal("0.01")
    button_stop = round_level_to_tick(button_stop, tick, side=side, kind="stop")

    if partial_be:
        # Quick BE: skip watch / advice re-derivation; snapshot qty+entry.
        try:
            preview_qty = Decimal(str(preview["qty"]))
            preview_entry = Decimal(str(preview["entry"]))
        except Exception:  # noqa: BLE001
            return MSG_MENU_POSITION_CHANGED
        if preview_qty != pos.qty or preview_entry != pos.entry_price:
            return MSG_MENU_POSITION_CHANGED
        from jarvise_assist.menu import quick_planned_stop

        planned = quick_planned_stop(conn, symbol=symbol, side=side)
        initial_stop = Decimal(str(planned)) if planned is not None else button_stop
    else:
        watch = get_watch_position(conn, symbol, pos.position_side)
        if watch is None or watch.get("initial_stop") is None:
            return MSG_MOVE_STOP_NO_ADVICE
        initial_stop = Decimal(str(watch["initial_stop"]))
        entry_time = int(watch.get("entry_time_ms") or ts)
        candles_1h = load_candles_in_range(
            conn,
            symbol,
            "1h",
            since_ms=trail_candles_since_ms(entry_time_ms=entry_time, now_ms=ts),
            until_ms=ts,
        )
        try:
            orders = trade.all_open_orders(symbol=symbol)
        except Exception:  # noqa: BLE001
            return MSG_MOVE_STOP_NO_ADVICE
        protective = find_protective_stop(
            orders, symbol=symbol, position_side=pos.position_side, trade_side=side
        )
        advice = current_trail_advice(
            side=side,
            entry=pos.entry_price,
            initial_stop=initial_stop,
            candles_1h=candles_1h,
            entry_time_ms=entry_time,
            now_ms=ts,
            tick=tick,
            symbol=symbol,
            current_stop=protective,
        )
        if advice is None:
            return MSG_MOVE_STOP_NO_ADVICE
        fresh_stop, source = advice
        if abs(fresh_stop - button_stop) > tick:
            compare = protective if protective is not None else initial_stop
            if side == "long" and fresh_stop <= compare:
                return _reason_th("not_tighter")
            if side == "short" and fresh_stop >= compare:
                return _reason_th("not_tighter")
            mark = trade.mark_price(symbol)
            if not _move_stop_buffer_ok(side=side, mark=mark, new_stop=fresh_stop, tick=tick):
                return MSG_MOVE_STOP_BUFFER
            _send_fresh_move_stop_advice(
                conn,
                symbol=symbol,
                side=side,
                pos=pos,
                new_stop=fresh_stop,
                source=source,
                initial_stop=initial_stop,
                protective=protective,
                mark=mark,
                tick=tick,
                now_ms_value=ts,
                send=send,
                entry_time_ms=int(watch["entry_time_ms"]) if watch.get("entry_time_ms") else None,
            )
            return f"stop แนะนำเปลี่ยนเป็น {_fmt_price_tick(fresh_stop, tick)}"

    new_stop = button_stop
    mark = trade.mark_price(symbol)
    if not _move_stop_buffer_ok(side=side, mark=mark, new_stop=new_stop, tick=tick):
        return MSG_MOVE_STOP_BUFFER

    if partial_be:
        orders = trade.all_open_orders(symbol=symbol)
    old_stops = [
        o
        for o in orders
        if is_protective_stop(o, position_side=pos.position_side, trade_side=side)
        and order_stop_price(o) is not None
    ]
    current = find_protective_stop(orders, symbol=symbol, position_side=pos.position_side, trade_side=side)
    compare = current if current is not None else initial_stop
    if side == "long" and new_stop <= compare:
        return _reason_th("not_tighter")
    if side == "short" and new_stop >= compare:
        return _reason_th("not_tighter")

    cid = client_order_id(intent_id, "ms")
    close_side = _closing_side(side)
    placed_ok = False
    clear_reject_code: int | None = None
    try:
        algo = trade.place_algo_stop(
            symbol=symbol,
            side=close_side,
            qty=pos.qty,
            trigger=new_stop,
            order_type="STOP_MARKET",
            client_id=cid,
        )
        _log_write(
            conn,
            intent_id=intent_id,
            step="move_stop_place",
            endpoint="/fapi/v1/algoOrder",
            client_order_id=cid,
            http_status=200,
            order_or_algo_id=str(algo.get("algoId") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        code = exc.binance_code if isinstance(exc, TradeClientError) else None
        _log_exchange_error(
            conn,
            exc,
            intent_id=intent_id,
            step="move_stop_place",
            endpoint="/fapi/v1/algoOrder",
            client_order_id=cid,
        )
        refused = _window_result(exc)
        if refused is not None:
            return refused
        if _is_clear_rejection(exc):
            clear_reject_code = code
        # else fall through to verify

    ms_vr = verify_our_stop(
        trade,
        symbol=symbol,
        client_id=cid,
        closing_side=close_side,
        planned_stop=new_stop,
        position_qty=pos.qty,
        position_flat=False,
    )
    if ms_vr == StopVerifyResult.VERIFIED:
        placed_ok = True
    elif clear_reject_code is not None:
        old_verified = False
        for old in old_stops:
            old_cid = str(old.get("clientAlgoId") or old.get("clientOrderId") or "")
            old_px = order_stop_price(old)
            if not old_cid or old_px is None:
                continue
            if (
                verify_our_stop(
                    trade,
                    symbol=symbol,
                    client_id=old_cid,
                    closing_side=close_side,
                    planned_stop=old_px,
                    position_qty=pos.qty,
                    position_flat=False,
                )
                == StopVerifyResult.VERIFIED
            ):
                old_verified = True
                break
        if old_verified:
            return _exec_result(f"{MSG_MOVE_STOP_KEEP} ({clear_reject_code})", status="failed")
        return _exec_result(MSG_MOVE_STOP_OLD_UNREADABLE, status="failed")
    else:
        # Unknown placement and not verified — do not cancel old stops.
        old_verified = False
        for old in old_stops:
            old_cid = str(old.get("clientAlgoId") or old.get("clientOrderId") or "")
            if not old_cid:
                continue
            old_px = order_stop_price(old)
            if old_px is None:
                continue
            if (
                verify_our_stop(
                    trade,
                    symbol=symbol,
                    client_id=old_cid,
                    closing_side=close_side,
                    planned_stop=old_px,
                    position_qty=pos.qty,
                    position_flat=False,
                )
                == StopVerifyResult.VERIFIED
            ):
                old_verified = True
                break
        if old_verified:
            return _exec_result(MSG_MOVE_STOP_UNKNOWN_OLD_OK, status="unknown")
        return _exec_result(MSG_MOVE_STOP_UNKNOWN, status="unknown")

    if not placed_ok:
        return _exec_result(MSG_MOVE_STOP_UNKNOWN, status="unknown")

    cancelled: list[str] = []
    cancel_failed = False
    for old in old_stops:
        algo_id = old.get("algoId") or old.get("orderId")
        if algo_id is None:
            continue
        label = _cancel_old_stop_label(old, tick=_tick_from_preview(preview))
        try:
            trade.cancel_algo(symbol=symbol, algo_id=algo_id)
            _log_write(
                conn,
                intent_id=intent_id,
                step="move_stop_cancel",
                endpoint="/fapi/v1/algoOrder",
                http_status=200,
                order_or_algo_id=str(algo_id),
            )
            cancelled.append(label)
        except Exception as exc:  # noqa: BLE001
            _log_exchange_error(
                conn,
                exc,
                intent_id=intent_id,
                step="move_stop_cancel",
                endpoint="/fapi/v1/algoOrder",
                order_or_algo_id=str(algo_id),
            )
            if isinstance(exc, TradeClientError) and exc.binance_code in {-2011, -2013}:
                cancelled.append(label)
            else:
                cancel_failed = True
    shown = _fmt_move_stop_price(new_stop, _tick_from_preview(preview))
    head = f"✅ เลื่อน stop {symbol} → {shown} · qty ทั้งไม้ {fmt_qty(pos.qty)}"
    if cancel_failed:
        return _exec_result(f"{head} · {MSG_MOVE_STOP_TWO}", status="done")
    if cancelled:
        return _exec_result(f"{head} · ยกเลิก {', '.join(cancelled)}", status="done")
    return _exec_result(head, status="done")


class ExitCancelResult(NamedTuple):
    """Outcome of jv- (and optional owner) leftover cancel after a verified flat.

    On aborted_reopen, ok is True even if the jv- phase had failures: the close
    stays done with no exit_cancel_pending; those ids remain in failed_ids /
    the reopen warning. Do not flip that to unknown.

    leftover_orders are list-only (missing / post-anchor create time): keep them
    uncancelled and status done when the cancel phase was otherwise ok. Do not
    add exit_cancel_pending for list-only leftovers.
    """

    ok: bool
    failed_ids: list[str]
    aborted_reopen: bool = False
    leftover_orders: tuple[dict[str, Any], ...] = ()


class OwnerCancelResult(NamedTuple):
    """Outcome of cancel_owner_reducing_orders_for_symbol."""

    ok: bool
    aborted_reopen: bool
    read_failed: bool
    cancelled: list[str]
    leftover_orders: list[dict[str, Any]]
    failed_ids: list[str]
    already_gone: list[str]


def _flat_cancel_anchor_ms(conn: Any, intent_id: str) -> int | None:
    """created_at_ms of exit_market / reduce_market for the creation-time rule."""
    row = conn.execute(
        """
        SELECT created_at_ms FROM assist_exec_log
        WHERE intent_id=? AND step IN ('exit_market', 'reduce_market')
        ORDER BY created_at_ms DESC
        LIMIT 1
        """,
        (intent_id,),
    ).fetchone()
    if row is None:
        return None
    raw = row["created_at_ms"] if hasattr(row, "keys") else row[0]
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _owner_order_create_ms(order: dict[str, Any]) -> int | None:
    """Binance create time: `createTime` (algo) then `time` (regular). No updateTime."""
    for key in ("createTime", "time"):
        raw = order.get(key)
        if raw in (None, "", 0, "0"):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _reduce_only_flag(order: dict[str, Any]) -> bool:
    """Parse reduceOnly like closePosition — string \"false\" must be false."""
    raw = order.get("reduceOnly")
    if raw is True:
        return True
    if raw is False:
        return False
    return str(raw or "").lower() in {"true", "1"}


def _cancel_exit_stops_and_tp(
    trade: BinanceTradeClient,
    *,
    conn: Any,
    intent_id: str,
    symbol: str,
    side: str,
    position_side: str,
) -> ExitCancelResult:
    """Cancel jv- stop/TP after a flat exit; optionally owner leftovers when flag on.

    The jv- phase is identical under both flag states (same endpoints / calls).
    Failed client ids are returned. Position reopen during the owner phase is
    aborted_reopen=True with ok=True (close stays done; no exit_cancel_pending),
    even when the jv- phase had failures — those ids stay in failed_ids / warning.
    """
    all_ok = True
    failed_ids: list[str] = []
    try:
        orders = trade.all_open_orders(symbol=symbol)
    except Exception:  # noqa: BLE001
        return ExitCancelResult(ok=False, failed_ids=failed_ids)
    for order in orders:
        cid = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
        if not cid.startswith("jv-"):
            continue
        if not is_protective_stop(order, position_side=position_side, trade_side=side):
            otype = str(order.get("type") or order.get("orderType") or "").upper()
            if otype not in {
                "STOP_MARKET",
                "TAKE_PROFIT_MARKET",
                "STOP",
                "TAKE_PROFIT",
                "TRAILING_STOP_MARKET",
            }:
                continue
            if str(order.get("side") or "").upper() != _closing_side(side):
                continue
        algo_id = order.get("algoId")
        if algo_id is None:
            continue
        try:
            trade.cancel_algo(symbol=symbol, algo_id=algo_id)
            _log_write(
                conn,
                intent_id=intent_id,
                step="exit_cancel",
                endpoint="/fapi/v1/algoOrder",
                http_status=200,
                order_or_algo_id=str(algo_id),
            )
        except TradeClientError as exc:
            _log_exchange_error(
                conn,
                exc,
                intent_id=intent_id,
                step="exit_cancel",
                endpoint="/fapi/v1/algoOrder",
                order_or_algo_id=str(algo_id),
            )
            if exc.binance_code not in {-2011, -2013}:
                all_ok = False
                failed_ids.append(cid)
        except Exception:  # noqa: BLE001
            all_ok = False
            failed_ids.append(cid)

    if not assist_cancel_owner_enabled():
        return ExitCancelResult(ok=all_ok, failed_ids=failed_ids)

    anchor = _flat_cancel_anchor_ms(conn, intent_id)
    if anchor is None:
        return ExitCancelResult(ok=all_ok, failed_ids=failed_ids)

    owner = cancel_owner_reducing_orders_for_symbol(
        trade,
        symbol=symbol,
        side=side,
        position_side=position_side,
        anchor_ms=anchor,
        conn=conn,
        intent_id=intent_id,
    )
    if owner.aborted_reopen:
        leftover_ids = [
            str(o.get("clientAlgoId") or o.get("clientOrderId") or o.get("algoId") or o.get("orderId") or "?")
            for o in owner.leftover_orders
        ]
        return ExitCancelResult(
            ok=True,
            failed_ids=failed_ids + leftover_ids + owner.failed_ids,
            aborted_reopen=True,
            leftover_orders=tuple(owner.leftover_orders),
        )
    if owner.read_failed or not owner.ok:
        return ExitCancelResult(
            ok=False,
            failed_ids=failed_ids + owner.failed_ids,
            aborted_reopen=False,
            leftover_orders=tuple(owner.leftover_orders),
        )
    return ExitCancelResult(
        ok=all_ok,
        failed_ids=failed_ids,
        leftover_orders=tuple(owner.leftover_orders),
    )


def _tick_size_or_none(trade: BinanceTradeClient, symbol: str) -> Decimal | None:
    """Tick for leftover price formatting; None on filters failure (close still done)."""
    try:
        tick = trade.symbol_filters(symbol).tick_size
    except Exception:  # noqa: BLE001 — listing must not fail the close
        return None
    return tick if tick is not None and tick > 0 else None


def _append_exit_retained_leftovers(
    base: str,
    leftover_orders: Sequence[dict[str, Any]],
    *,
    symbol: str,
    tick: Decimal | None = None,
) -> str:
    """Append list-only retained owner leftovers (still open; not a failed DELETE)."""
    if not leftover_orders:
        return base
    lines = [base, f"คำสั่งที่ยังค้างบน {symbol}:"]
    for order in leftover_orders:
        lines.append(_format_owner_order_line(order, tick=tick))
    return "\n".join(lines)


def _finish_flat_exit(
    trade: BinanceTradeClient,
    conn: Any,
    *,
    intent_id: str,
    symbol: str,
    side: str,
    position_side: str,
    avg: Decimal | None,
    pnl: Decimal | None,
    include_pnl: bool,
) -> ExecResult:
    """Cancel stops after a flat exit. A failed cancel stays unknown for recovery."""
    cancel = _cancel_exit_stops_and_tp(
        trade,
        conn=conn,
        intent_id=intent_id,
        symbol=symbol,
        side=side,
        position_side=position_side,
    )
    if include_pnl:
        pnl_bit = " · PnL ไม่ทราบ" if pnl is None else f" · PnL {pnl.quantize(Decimal('0.01'))} USDT"
    else:
        pnl_bit = ""
    if avg is not None and avg > 0:
        text = f"✅ ปิด {symbol} @ {fmt_price_display(avg)}{pnl_bit}"
    elif include_pnl:
        text = f"✅ ปิด {symbol}{pnl_bit}"
    else:
        text = f"✅ ปิด {symbol}"
    if cancel.aborted_reopen:
        warning = msg_reopen_leftovers(cancel.failed_ids)
        return _exec_result(f"{text}\n{warning}", status="done")
    if not cancel.ok:
        warning = msg_cancel_old_failed(cancel.failed_ids) if cancel.failed_ids else MSG_CANCEL_OLD_FAILED
        text = f"{text}\n{warning}"
        _log_write(
            conn,
            intent_id=intent_id,
            step="exit_cancel_pending",
            endpoint="/fapi/v1/algoOrder",
        )
        return _exec_result(text, status="unknown")
    # List-only leftovers (missing create time) stay open; status stays done.
    text = _append_exit_retained_leftovers(
        text,
        cancel.leftover_orders,
        symbol=symbol,
        tick=_tick_size_or_none(trade, symbol) if cancel.leftover_orders else None,
    )
    return _exec_result(text, status="done")


def _open_jv_client_ids(trade: BinanceTradeClient, symbol: str) -> list[str]:
    try:
        orders = trade.all_open_orders(symbol=symbol)
    except Exception:  # noqa: BLE001
        return []
    ids: list[str] = []
    for order in orders:
        cid = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
        if cid.startswith("jv-"):
            ids.append(cid)
    return ids


def _open_leftover_client_ids(trade: BinanceTradeClient, symbol: str) -> list[str]:
    """jv- and owner leftover client/algo/order ids still open on the symbol."""
    try:
        orders = trade.all_open_orders(symbol=symbol)
    except Exception:  # noqa: BLE001
        return []
    ids: list[str] = []
    for order in orders:
        label = str(
            order.get("clientAlgoId")
            or order.get("clientOrderId")
            or order.get("algoId")
            or order.get("orderId")
            or ""
        )
        if label:
            ids.append(label)
    return ids


def run_exit_sequence(
    conn: Any,
    intent_id: str,
    *,
    trade: BinanceTradeClient,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    intent = get_exec_intent(conn, intent_id)
    if intent is None:
        return _exec_result("ไม่พบคำสั่ง", status="failed")
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    positions = trade.position_risk(symbol=symbol)
    if not positions:
        return _exec_result(MSG_ALREADY_CLOSED, status="done")
    pos = positions[0]
    if pos.side != side:
        return _exec_result(_reason_th("wrong_side"), status="failed")
    # Same position only: qty and entry must match the advice preview.
    raw_preview = intent.get("preview")
    preview: dict[str, Any] = raw_preview if isinstance(raw_preview, dict) else {}
    try:
        preview_qty = Decimal(str(preview["qty"]))
        preview_entry = Decimal(str(preview["entry"]))
    except Exception:  # noqa: BLE001 — missing/None/non-numeric counts as mismatch
        return _exec_result(MSG_EXIT_POSITION_CHANGED, status="failed")
    if preview_qty != pos.qty or preview_entry != pos.entry_price:
        return _exec_result(MSG_EXIT_POSITION_CHANGED, status="failed")
    cid = client_order_id(intent_id, "ex")
    fill: dict[str, Any] | None = None
    try:
        fill = trade.market_order(
            symbol=symbol,
            side=_closing_side(side),
            qty=pos.qty,
            reduce_only=True,
            client_id=cid,
        )
        _log_write(
            conn,
            intent_id=intent_id,
            step="exit_market",
            endpoint="/fapi/v1/order",
            client_order_id=cid,
            http_status=200,
            order_or_algo_id=str(fill.get("orderId") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        _log_exchange_error(
            conn,
            exc,
            intent_id=intent_id,
            step="exit_market",
            endpoint="/fapi/v1/order",
            client_order_id=cid,
        )
        refused = _window_result(exc)
        if refused is not None:
            return refused
        if _is_clear_rejection(exc):
            return _exec_result(f"ปิดไม้ไม่สำเร็จ: {exc}", status="failed")
        # Fall through to query + position re-read.

    queried = _query_fill_after_unknown(
        trade,
        symbol=symbol,
        client_id=cid,
        conn=conn,
        intent_id=intent_id,
        step="exit_query",
        sleep=sleep,
    )
    if queried.kind == QueryResultKind.FOUND and queried.order is not None:
        fill = queried.order
    elif fill is None and queried.kind == QueryResultKind.UNREADABLE:
        return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")

    try:
        still = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        logger.exception("position read failed after exit")
        return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")

    avg = _positive_fill_price(fill)
    exec_qty = executed_qty(fill) if fill is not None else Decimal("0")

    if still:
        # Partial / zero / unknown — do NOT cancel. Exit intent ids never match entry stops.
        remaining = still[0].qty
        if exec_qty <= 0 and queried.kind == QueryResultKind.NOT_FOUND:
            if fill is None:
                return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")
            return _exec_result("ปิดไม้ไม่สำเร็จ", status="failed")
        if exec_qty <= 0:
            text = MSG_OUTCOME_UNKNOWN
            return _exec_result(text, status="unknown")
        return _exec_result(
            f"ปิดบางส่วน {symbol} × {exec_qty} · เหลือ {remaining} · เช็ก stop ของส่วนที่เหลือ",
            status="unknown",
        )

    # Flat: cancel stops/TP only after flat is confirmed. Never use entry price as fill.
    pnl: Decimal | None
    pnl_known = False
    if fill is not None and exec_qty > 0:
        pnl = Decimal("0")
        try:
            order_id = fill.get("orderId")
            if order_id not in (None, ""):
                pnl = trade.realized_pnl_for_order(symbol=symbol, order_id=order_id)
                pnl_known = True
        except Exception:  # noqa: BLE001 — any PnL failure still cancels and replies
            pnl = None
            pnl_known = False
    else:
        pnl = None
    return _finish_flat_exit(
        trade,
        conn=conn,
        intent_id=intent_id,
        symbol=symbol,
        side=side,
        position_side=pos.position_side,
        avg=avg if fill is not None and exec_qty > 0 else None,
        pnl=pnl if pnl_known else None,
        include_pnl=fill is not None and exec_qty > 0,
    )


def run_reduce_sequence(
    conn: Any,
    intent_id: str,
    *,
    trade: BinanceTradeClient,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Market reduce-only for half the snapshot qty. Never cancels/resizes SL/TP on success."""
    intent = get_exec_intent(conn, intent_id)
    if intent is None:
        return _exec_result("ไม่พบคำสั่ง", status="failed")
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    raw_preview = intent.get("preview")
    preview: dict[str, Any] = raw_preview if isinstance(raw_preview, dict) else {}
    try:
        preview_qty = Decimal(str(preview["qty"]))
        preview_entry = Decimal(str(preview["entry"]))
        close_qty = Decimal(str(preview["close_qty"]))
    except Exception:  # noqa: BLE001
        return _exec_result(MSG_EXIT_POSITION_CHANGED, status="failed")

    positions = trade.position_risk(symbol=symbol)
    if not positions:
        return _exec_result(MSG_ALREADY_CLOSED, status="done")
    pos = positions[0]
    if pos.side != side:
        return _exec_result(_reason_th("wrong_side"), status="failed")
    if preview_qty != pos.qty or preview_entry != pos.entry_price:
        return _exec_result(MSG_EXIT_POSITION_CHANGED, status="failed")

    filters = trade.symbol_filters(symbol)
    mark = trade.mark_price(symbol)
    close, leave, refuse = half_close_legs(
        pos.qty,
        step=filters.step_size,
        min_qty=filters.min_qty,
        min_notional=filters.min_notional,
        mark=mark,
    )
    if refuse is not None or close != close_qty:
        return _exec_result(MSG_REDUCE_DUST, status="failed")

    cid = client_order_id(intent_id, "rd")
    fill: dict[str, Any] | None = None
    try:
        fill = trade.market_order(
            symbol=symbol,
            side=_closing_side(side),
            qty=close,
            reduce_only=True,
            client_id=cid,
        )
        _log_write(
            conn,
            intent_id=intent_id,
            step="reduce_market",
            endpoint="/fapi/v1/order",
            client_order_id=cid,
            http_status=200,
            order_or_algo_id=str(fill.get("orderId") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        _log_exchange_error(
            conn,
            exc,
            intent_id=intent_id,
            step="reduce_market",
            endpoint="/fapi/v1/order",
            client_order_id=cid,
        )
        refused = _window_result(exc)
        if refused is not None:
            return refused
        if _is_clear_rejection(exc):
            return _exec_result(f"ปิดครึ่งไม่สำเร็จ: {exc}", status="failed")

    queried = _query_fill_after_unknown(
        trade,
        symbol=symbol,
        client_id=cid,
        conn=conn,
        intent_id=intent_id,
        step="reduce_query",
        sleep=sleep,
    )
    if queried.kind == QueryResultKind.FOUND and queried.order is not None:
        fill = queried.order
    elif fill is None and queried.kind == QueryResultKind.UNREADABLE:
        return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")

    try:
        still = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        logger.exception("position read failed after reduce")
        return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")

    avg = _positive_fill_price(fill)
    exec_qty = executed_qty(fill) if fill is not None else Decimal("0")
    step = filters.step_size if filters.step_size > 0 else Decimal("0")

    if not still:
        # Unexpectedly flat — jv cleanup + owner leftover list via finish path.
        pnl: Decimal | None = None
        pnl_known = False
        if fill is not None and exec_qty > 0:
            try:
                order_id = fill.get("orderId")
                if order_id not in (None, ""):
                    pnl = trade.realized_pnl_for_order(symbol=symbol, order_id=order_id)
                    pnl_known = True
            except Exception:  # noqa: BLE001
                pnl = None
                pnl_known = False
        return _finish_flat_exit(
            trade,
            conn=conn,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            position_side=pos.position_side,
            avg=avg if fill is not None and exec_qty > 0 else None,
            pnl=pnl if pnl_known else None,
            include_pnl=fill is not None and exec_qty > 0,
        )

    remaining = still[0].qty
    expected_leave = preview_qty - exec_qty
    leave_ok = abs(remaining - expected_leave) <= step if step > 0 else remaining == expected_leave

    if exec_qty <= 0 and queried.kind == QueryResultKind.NOT_FOUND:
        if fill is None:
            return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")
        # 200 with executedQty 0 but position already shrank → keep locked for recovery.
        if remaining < preview_qty:
            return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")
        return _exec_result("ปิดครึ่งไม่สำเร็จ", status="failed")
    if exec_qty <= 0:
        return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")

    # Found fill in a final-ish state with odd remaining → terminal done + ⚠️ (not unknown).
    if queried.kind == QueryResultKind.FOUND and fill is not None and not leave_ok:
        try:
            cov = _reduce_coverage_line(
                trade,
                symbol=symbol,
                side=side,
                position_side=still[0].position_side,
                remaining=remaining,
            )
            stop_bit = "ยืนยันแล้ว" if "คุมส่วนที่เหลือ" in cov and "⚠️" not in cov else "ยังไม่ยืนยัน"
        except Exception:  # noqa: BLE001
            stop_bit = "ยังไม่ยืนยัน"
        return _exec_result(
            (
                f"⚠️ ปิดบางส่วน {symbol} × {fmt_qty(exec_qty)} · เหลือ {fmt_qty(remaining)}"
                f" (ไม่ตรงที่ตั้งใจ) · stop {stop_bit}"
            ),
            status="done",
        )

    if not leave_ok and queried.kind != QueryResultKind.FOUND:
        return _exec_result(MSG_OUTCOME_UNKNOWN, status="unknown")

    pnl_s = " · PnL ไม่ทราบ"
    try:
        order_id = fill.get("orderId") if fill is not None else None
        if order_id not in (None, ""):
            pnl_v = trade.realized_pnl_for_order(symbol=symbol, order_id=order_id)
            pnl_s = f" · PnL {pnl_v.quantize(Decimal('0.01'))} USDT"
    except Exception:  # noqa: BLE001
        pnl_s = " · PnL ไม่ทราบ"
    avg_s = fmt_price_display(avg) if avg is not None and avg > 0 else "?"
    coverage = _reduce_coverage_line(
        trade,
        symbol=symbol,
        side=side,
        position_side=still[0].position_side,
        remaining=remaining,
    )
    return _exec_result(
        (f"✅ ปิดครึ่ง {symbol} × {fmt_qty(exec_qty)} @ {avg_s}{pnl_s}\nเหลือ {fmt_qty(remaining)} · {coverage}"),
        status="done",
    )


def cancel_jv_orders_for_symbol(
    trade: BinanceTradeClient,
    symbol: str,
    *,
    intent_id: str | None = None,
    skip_client_ids: frozenset[str] | Callable[[], frozenset[str]] | None = None,
) -> tuple[list[str], bool]:
    """Cancel leftover jv- reduce-only algo orders. Never touches non-jv ids.

    When ``intent_id`` is set, only cancels that intent's ``jv-<short>-…`` client
    ids (so a reopened position's new protection is not wiped). ``skip_client_ids``
    is not applied on that path.

    When ``intent_id`` is None, client ids in ``skip_client_ids`` are left in
    place. The value may be a frozenset or a zero-arg callable that returns
    one. The callable runs after ``open_algo_orders`` and before the cancel
    loop. ``None`` and an empty set cancel the same ids. A
    ``QuickSweepReadError`` from the callable cancels nothing and returns
    ``([], False)``. The caller logs that failure with the cause class name.

    Returns (cancelled_algo_ids, all_confirmed). Unknown-order (-2011/-2013) counts
    as confirmed. Any other failure logs the exception class and is not confirmed.
    """

    def _resolve_skip(
        source: frozenset[str] | Callable[[], frozenset[str]] | None,
    ) -> frozenset[str] | None:
        if source is None:
            return None
        if type(source) is frozenset:
            return source
        if not callable(source):
            raise TypeError("skip_client_ids")
        resolved = source()
        if type(resolved) is not frozenset:
            raise TypeError("skip_client_ids")
        return resolved

    cancelled: list[str] = []
    all_ok = True
    prefix: str | None = None
    if intent_id is not None:
        short = str(intent_id).replace("aei_", "")[:12]
        prefix = f"jv-{short}-"
        # A1 intent-scoped cleanup (watch exec-linked Quick close): a malformed
        # HTTP-200 must not look like "no orders" — that would write quick_jv_cleanup
        # and strand reduce-only SL/TP. Main callers (intent_id=None) stay non-strict.
        try:
            algo_orders = trade.open_algo_orders(symbol=symbol, strict=True)
        except Exception as exc:  # noqa: BLE001 — not-confirmed; watch retries
            logger.warning(
                "intent-scoped jv- openAlgoOrders failed %s: %s",
                symbol,
                type(exc).__name__,
            )
            return [], False
        exempt_ids = None
    else:
        algo_orders = trade.open_algo_orders(symbol=symbol)
        try:
            exempt_ids = _resolve_skip(skip_client_ids)
        except QuickSweepReadError:
            return [], False
    for order in algo_orders:
        cid = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
        if prefix is not None:
            if not cid.startswith(prefix):
                continue
        elif not cid.startswith("jv-"):
            continue
        if exempt_ids and cid in exempt_ids:
            continue
        algo_id = order.get("algoId")
        if algo_id is None:
            continue
        try:
            trade.cancel_algo(symbol=symbol, algo_id=algo_id)
            cancelled.append(str(algo_id))
        except TradeClientError as exc:
            if exc.binance_code in {-2011, -2013}:
                continue
            all_ok = False
            logger.warning(
                "orphan cancel failed %s %s: %s",
                symbol,
                algo_id,
                type(exc).__name__,
            )
        except Exception as exc:  # noqa: BLE001
            all_ok = False
            logger.warning(
                "orphan cancel failed %s %s: %s",
                symbol,
                algo_id,
                type(exc).__name__,
            )
    return cancelled, all_ok


def cancel_owner_reducing_orders_for_symbol(
    trade: BinanceTradeClient,
    *,
    symbol: str,
    side: str,
    position_side: str,
    anchor_ms: int,
    conn: Any | None = None,
    intent_id: str | None = None,
) -> OwnerCancelResult:
    """Cancel owner reduce-only / closePosition leftovers after a verified flat.

    Fail-closed: a position re-read that raises aborts with read_failed. Re-read
    before the batch and before each DELETE; abort remaining if not flat.
    Creation-time rule: only cancel when create time <= anchor_ms; missing time
    → list only. Dispatch by list source — never send a regular orderId to algo.
    """
    cancelled: list[str] = []
    leftover: list[dict[str, Any]] = []
    failed_ids: list[str] = []
    already_gone: list[str] = []

    def _label(order: dict[str, Any]) -> str:
        return str(
            order.get("clientAlgoId")
            or order.get("clientOrderId")
            or order.get("algoId")
            or order.get("orderId")
            or "?"
        )

    try:
        positions = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001 — never treat a failed read as flat
        return OwnerCancelResult(
            ok=False,
            aborted_reopen=False,
            read_failed=True,
            cancelled=cancelled,
            leftover_orders=leftover,
            failed_ids=failed_ids,
            already_gone=already_gone,
        )
    if positions:
        return OwnerCancelResult(
            ok=True,
            aborted_reopen=True,
            read_failed=False,
            cancelled=cancelled,
            leftover_orders=leftover,
            failed_ids=failed_ids,
            already_gone=already_gone,
        )

    try:
        regular = trade.open_orders(symbol=symbol, strict=True)
        algos = trade.open_algo_orders(symbol=symbol, strict=True)
    except Exception:  # noqa: BLE001
        return OwnerCancelResult(
            ok=False,
            aborted_reopen=False,
            read_failed=True,
            cancelled=cancelled,
            leftover_orders=leftover,
            failed_ids=failed_ids,
            already_gone=already_gone,
        )

    candidates: list[tuple[str, dict[str, Any]]] = []
    for order in regular:
        if _is_owner_reducing_order(order, position_side=position_side, trade_side=side):
            candidates.append(("regular", order))
    for order in algos:
        if _is_owner_reducing_order(order, position_side=position_side, trade_side=side):
            candidates.append(("algo", order))

    for idx, (source, order) in enumerate(candidates):
        create_ms = _owner_order_create_ms(order)
        if create_ms is None or create_ms > int(anchor_ms):
            leftover.append(order)
            continue
        try:
            still = trade.position_risk(symbol=symbol)
        except Exception:  # noqa: BLE001
            rest = [o for _, o in candidates[idx:]]
            return OwnerCancelResult(
                ok=False,
                aborted_reopen=False,
                read_failed=True,
                cancelled=cancelled,
                leftover_orders=leftover + rest,
                failed_ids=failed_ids,
                already_gone=already_gone,
            )
        if still:
            leftover.extend(o for _, o in candidates[idx:])
            return OwnerCancelResult(
                ok=True,
                aborted_reopen=True,
                read_failed=False,
                cancelled=cancelled,
                leftover_orders=leftover,
                failed_ids=failed_ids,
                already_gone=already_gone,
            )

        label = _label(order)
        # Algo ids and order ids share the numeric space. A separate step keeps
        # quick-owned classification (real_trades._ALGO_STEPS / *_algo) from
        # treating an algoId as a trade orderId.
        step = "exit_cancel_owner_algo" if source == "algo" else "exit_cancel_owner"
        try:
            if source == "algo":
                algo_id = order.get("algoId")
                if algo_id is None:
                    leftover.append(order)
                    continue
                trade.cancel_algo(symbol=symbol, algo_id=algo_id)
                endpoint = "/fapi/v1/algoOrder"
                order_ref = str(algo_id)
            else:
                order_id = order.get("orderId")
                if order_id is None:
                    leftover.append(order)
                    continue
                trade.cancel_order(symbol=symbol, order_id=order_id)
                endpoint = "/fapi/v1/order"
                order_ref = str(order_id)
            cancelled.append(label)
            if conn is not None and intent_id is not None:
                _log_write(
                    conn,
                    intent_id=intent_id,
                    step=step,
                    endpoint=endpoint,
                    http_status=200,
                    order_or_algo_id=order_ref,
                )
        except TradeClientError as exc:
            if conn is not None and intent_id is not None:
                _log_exchange_error(
                    conn,
                    exc,
                    intent_id=intent_id,
                    step=step,
                    endpoint=("/fapi/v1/algoOrder" if source == "algo" else "/fapi/v1/order"),
                    order_or_algo_id=str(
                        order.get("algoId") if source == "algo" else order.get("orderId") or ""
                    ),
                )
            if exc.binance_code in {-2011, -2013}:
                already_gone.append(label)
            else:
                failed_ids.append(label)
                leftover.append(order)
        except Exception:  # noqa: BLE001
            failed_ids.append(label)
            leftover.append(order)

    ok = not failed_ids
    return OwnerCancelResult(
        ok=ok,
        aborted_reopen=False,
        read_failed=False,
        cancelled=cancelled,
        leftover_orders=leftover,
        failed_ids=failed_ids,
        already_gone=already_gone,
    )


def _close_position_flag(order: dict[str, Any]) -> bool:
    raw = order.get("closePosition")
    if raw is True:
        return True
    return str(raw or "").lower() in {"true", "1"}


def _is_owner_reducing_order(
    order: dict[str, Any],
    *,
    position_side: str,
    trade_side: str,
) -> bool:
    cid = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
    if cid.startswith("jv-"):
        return False
    reduce_only = _reduce_only_flag(order) or _close_position_flag(order)
    if not reduce_only:
        return False
    close_side = "SELL" if trade_side == "long" else "BUY"
    if str(order.get("side") or "").upper() != close_side:
        return False
    ops = str(order.get("positionSide") or "BOTH").upper()
    pos_side = position_side.upper()
    if ops in {"LONG", "SHORT"}:
        return ops == pos_side
    return ops in {"BOTH", pos_side}


def _owner_closing_orders(
    orders: list[dict[str, Any]],
    *,
    symbol: str,
    position_side: str,
    trade_side: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for order in orders:
        if str(order.get("symbol") or "").upper() != symbol.upper():
            continue
        if _is_owner_reducing_order(order, position_side=position_side, trade_side=trade_side):
            out.append(order)
    return out


def _order_list_price(order: dict[str, Any]) -> Decimal | None:
    px = order_stop_price(order)
    if px is not None:
        return px
    raw = order.get("price")
    if raw in (None, "", "0", "0.0", "0.00000000"):
        return None
    try:
        dec = Decimal(str(raw))
    except Exception:  # noqa: BLE001
        return None
    return dec if dec > 0 else None


def _format_owner_order_line(
    order: dict[str, Any],
    *,
    tick: Decimal | None,
    note: str = OWNER_CLOSING_ORDER_NOTE,
) -> str:
    otype = order_type(order)
    side = str(order.get("side") or "").upper()
    px = _order_list_price(order)
    px_s = (
        _fmt_price_tick(px, tick)
        if px is not None and tick is not None and tick > 0
        else (fmt_price(px) if px is not None else "?")
    )
    if _close_position_flag(order):
        qty_s = "closePosition"
    else:
        raw_qty = order.get("origQty") or order.get("quantity")
        qty_s = fmt_qty(Decimal(str(raw_qty))) if raw_qty not in (None, "") else "?"
    return f"• {otype} {side} {px_s} · {qty_s} · {note}"


def _exit_advice_active(
    conn: Any,
    *,
    symbol: str,
    position_side: str,
) -> bool:
    watch = get_watch_position(conn, symbol, position_side)
    if watch is None or watch.get("entry_time_ms") is None:
        return False
    since_ms = int(watch["entry_time_ms"])
    return advice_already_sent(
        conn,
        symbol=symbol,
        position_side=position_side,
        kind="exit",
        since_ms=since_ms,
    )


def _format_menu_exit_confirm(
    *,
    pos: FuturesPosition,
    orders: list[dict[str, Any]],
    unrealized_line: str,
    tick: Decimal | None,
    quick_stop_line: str | None = None,
) -> str:
    sym = pos.symbol.upper()
    side_l = "LONG" if pos.side == "long" else "SHORT"
    owner_orders = _owner_closing_orders(
        orders, symbol=sym, position_side=pos.position_side, trade_side=pos.side
    )
    lines = [
        "ยืนยันปิดไม้",
        f"{sym} {side_l}",
        f"qty {fmt_qty(pos.qty)}",
        (
            f"เข้า {_fmt_price_tick(pos.entry_price, tick) if tick else fmt_price_display(pos.entry_price)}"
            f" · mark {_fmt_price_tick(pos.mark_price, tick) if tick else fmt_price_display(pos.mark_price)}"
        ),
    ]
    if quick_stop_line:
        lines.append(quick_stop_line)
    lines.append(unrealized_line)
    if owner_orders:
        lines.append("")
        if assist_cancel_owner_enabled():
            header = OWNER_CLOSING_HEADER_WILL_CANCEL
            note = OWNER_CLOSING_ORDER_NOTE_WILL_CANCEL
        else:
            header = OWNER_CLOSING_HEADER
            note = OWNER_CLOSING_ORDER_NOTE
        lines.append(header)
        for order in owner_orders:
            lines.append(_format_owner_order_line(order, tick=tick, note=note))
    lines.append("💰 เงินจริง")
    return "\n".join(lines)


def _menu_exit_result_text(result_text: str) -> str:
    """Owner-facing close copy for menu paths (stored before finish_exec_intent)."""
    if result_text in {MSG_EXIT_POSITION_CHANGED, _reason_th("wrong_side")}:
        return MSG_MENU_POSITION_CHANGED
    return result_text


def _append_menu_close_owner_orders(
    base: str,
    trade: BinanceTradeClient,
    *,
    symbol: str,
    position_side: str,
    trade_side: str,
    tick: Decimal | None = None,
) -> str:
    try:
        orders = trade.all_open_orders(symbol=symbol)
        owner = _owner_closing_orders(
            orders, symbol=symbol, position_side=position_side, trade_side=trade_side
        )
        if not owner:
            return base
        extra = [_format_owner_order_line(order, tick=tick) for order in owner]
        return "\n".join([base, *extra])
    except Exception:  # noqa: BLE001 — result status unchanged
        return base


def _parse_menu_close_callback(data: str) -> tuple[str, str] | None:
    if not data.startswith("xc:"):
        return None
    payload = data[3:]
    if ":" not in payload:
        return None
    symbol, side_code = payload.rsplit(":", 1)
    if side_code not in {"l", "s"}:
        return None
    side = "long" if side_code == "l" else "short"
    return symbol.upper(), side


def _progress_close_keyboard(conn: Any, move_intent: dict[str, Any]) -> dict[str, Any] | None:
    """Rebuild the progress xx: row when the paired exit intent is still live.

    Live means kind exit, same symbol/side, status preview — exit TTL is ignored
    (xx: has no button expiry). Does not write the exit intent.
    """
    preview = move_intent.get("preview") or {}
    if not isinstance(preview, dict) or preview.get("via") != "progress":
        return None
    exit_id = preview.get("exit_intent_id")
    if not exit_id:
        return None
    exit_intent = get_exec_intent(conn, str(exit_id))
    if exit_intent is None or exit_intent.get("kind") != "exit":
        return None
    if exit_intent.get("symbol") != move_intent.get("symbol"):
        return None
    if exit_intent.get("side") != move_intent.get("side"):
        return None
    if exit_intent.get("status") != "preview":
        return None
    return progress_keyboard(str(exit_id), early=bool(preview.get("early_close", True)))


def handle_exec_callback(
    conn: Any,
    data: str,
    *,
    send: SendFn,
    answer: AnswerFn,
    edit: EditFn,
    trade: BinanceTradeClient | None = None,
    read_futures: Any = None,
    now_ms_value: int | None = None,
    message: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Route xc:/ec:/ey:/en:/mn:/ms:/xx:/xr: callbacks. Caller already enforced owner chat."""
    ts = int(now_ms_value if now_ms_value is not None else now_ms())
    msg = message or {}
    mid = msg.get("message_id")

    if data.startswith("xc:"):
        if assist_execute_mode() != "live":
            answer(MSG_MENU_LIVE_ONLY)
            send(MSG_MENU_LIVE_ONLY)
            return {"ok": False, "reason": "off"}
        parsed = _parse_menu_close_callback(data)
        if parsed is None:
            answer()
            send("ไม่พบคำสั่ง")
            return {"ok": False, "reason": "bad_data"}
        symbol, side = parsed
        if symbol_has_in_flight_exec(conn, symbol):
            answer()
            send(_msg_menu_in_flight(symbol))
            return {"ok": False, "reason": "in_flight"}
        reader = read_futures if read_futures is not None else build_futures_client()
        if reader is None:
            answer()
            send("อ่าน futures ไม่ได้")
            return {"ok": False, "reason": "no_futures"}
        try:
            positions = reader.position_risk(symbol=symbol)
            orders = reader.all_open_orders(symbol=symbol)
        except Exception:  # noqa: BLE001
            answer()
            send("อ่าน futures ไม่ได้")
            return {"ok": False, "reason": "binance"}
        if not positions:
            answer()
            send(MSG_ALREADY_CLOSED)
            return {"ok": False, "reason": "no_position"}
        matched = [p for p in positions if p.side == side]
        if not matched:
            answer()
            send(
                MSG_MENU_POSITION_CHANGED,
                reply_markup=menu_close_refresh_keyboard(symbol, side),
            )
            return {"ok": False, "reason": "wrong_side"}
        pos = matched[0]
        tick: Decimal | None = None
        filters = None
        try:
            filters = reader.symbol_filters(symbol)
            tick = filters.tick_size
        except Exception:  # noqa: BLE001
            tick = None
        from jarvise_assist.menu import (
            compute_position_unrealized,
            quick_planned_stop,
            quick_registered_stop_line,
        )

        unrealized_line, r_at_tap, _risk = compute_position_unrealized(
            conn, pos=pos, orders=orders, now_ms=ts, tick=tick
        )
        mark_at_tap = float(pos.mark_price)
        exit_advice_active = _exit_advice_active(conn, symbol=symbol, position_side=pos.position_side)
        is_quick = symbol in quick_symbols(conn)
        quick_stop_line: str | None = None
        if is_quick:
            q_stop = quick_planned_stop(conn, symbol=symbol, side=side)
            if q_stop is not None:
                quick_stop_line = quick_registered_stop_line(stop=q_stop, tick=tick)
        confirm_text = _format_menu_exit_confirm(
            pos=pos,
            orders=orders,
            unrealized_line=unrealized_line,
            tick=tick,
            quick_stop_line=quick_stop_line,
        )
        half_note: str | None = None
        half_close: Decimal | None = None
        half_leave: Decimal | None = None
        if assist_reduce_enabled():
            if filters is None:
                half_note = MSG_REDUCE_FILTERS_READ_FAIL
                confirm_text = f"{confirm_text}\n{half_note}"
            else:
                close_q, leave_q, refuse = half_close_legs(
                    pos.qty,
                    step=filters.step_size,
                    min_qty=filters.min_qty,
                    min_notional=filters.min_notional,
                    mark=pos.mark_price,
                )
                if refuse is None:
                    half_close, half_leave = close_q, leave_q
                    confirm_text = f"{confirm_text}\n✂️ ปิดครึ่ง: ปิด {fmt_qty(close_q)} · เหลือ {fmt_qty(leave_q)}"
                else:
                    half_note = _half_refuse_note(
                        close=close_q,
                        leave=leave_q,
                        failing=refuse,
                        min_qty=filters.min_qty,
                        min_notional=filters.min_notional,
                    )
                    confirm_text = f"{confirm_text}\n{half_note}"
        else:
            confirm_text = f"{confirm_text}\nปิดครึ่งยังไม่เปิดใช้"
        preview: dict[str, Any] = {
            "qty": str(pos.qty),
            "entry": str(pos.entry_price),
            "position_side": pos.position_side,
            "source": "menu",
            "early_close": False,
            "unrealized_line": unrealized_line,
            "r_at_tap": r_at_tap,
            "mark_at_tap": mark_at_tap,
            "exit_advice_active": exit_advice_active,
            "confirm_text": confirm_text,
        }
        if is_quick:
            preview["cohort"] = "quick"
        intent_id = insert_exec_intent(
            conn,
            kind="exit",
            symbol=symbol,
            side=side,
            preview=preview,
            created_at_ms=ts,
            expires_at_ms=ts + PREVIEW_TTL_MS,
        )
        markup = menu_exit_confirm_keyboard(intent_id)
        if half_close is not None and half_leave is not None:
            reduce_preview: dict[str, Any] = {
                "qty": str(pos.qty),
                "entry": str(pos.entry_price),
                "close_qty": str(half_close),
                "leave_qty": str(half_leave),
                "fraction": "0.5",
                "source": "menu",
                "position_side": pos.position_side,
                "confirm_text": confirm_text,
                "exit_intent_id": intent_id,
            }
            if is_quick:
                reduce_preview["cohort"] = "quick"
            reduce_id = insert_exec_intent(
                conn,
                kind="reduce",
                symbol=symbol,
                side=side,
                preview=reduce_preview,
                created_at_ms=ts,
                expires_at_ms=ts + PREVIEW_TTL_MS,
            )
            preview["reduce_intent_id"] = reduce_id
            conn.execute(
                "UPDATE assist_exec_intent SET preview_json=? WHERE id=?",
                (json.dumps(preview, separators=(",", ":"), default=str), intent_id),
            )
            conn.commit()
            markup = menu_exit_reduce_confirm_keyboard(
                intent_id,
                reduce_id,
                full_qty=fmt_qty(pos.qty),
                leave_qty=fmt_qty(half_leave),
            )
        answer()
        new_mid = send(confirm_text, reply_markup=markup)
        if new_mid is not None:
            set_exec_intent_message_id(conn, intent_id, int(new_mid))
            if half_close is not None and isinstance(preview.get("reduce_intent_id"), str):
                set_exec_intent_message_id(conn, str(preview["reduce_intent_id"]), int(new_mid))
        return {"ok": True, "preview": intent_id}

    if data.startswith(("ec:", "ey:")):
        quick_origin = False
        if data.startswith("ey:"):
            early_ey = get_exec_intent(conn, data[3:])
            early_prev = (early_ey or {}).get("preview") or {}
            quick_origin = isinstance(early_prev, dict) and early_prev.get("origin") == "quick"
        if quick_origin:
            # D5: Quick bot ignores main assistant enabled; needs QUICK_EXECUTE + mode.
            if not quick_execute_enabled() or assist_execute_mode() == "off":
                answer("ปิดอยู่")
                send(MSG_OFF)
                return {"ok": False, "reason": "off"}
        elif not execution_buttons_enabled(conn):
            answer("ปิดอยู่")
            send(MSG_OFF)
            return {"ok": False, "reason": "off"}
    elif data.startswith("ms:"):
        early_ms = get_exec_intent(conn, data[3:])
        early_ms_prev = (early_ms or {}).get("preview") or {}
        partial_be_gate = isinstance(early_ms_prev, dict) and early_ms_prev.get("via") == "partial_be"
        if partial_be_gate:
            if assist_execute_mode() != "live":
                answer(MSG_MENU_LIVE_ONLY)
                send(MSG_MENU_LIVE_ONLY)
                return {"ok": False, "reason": "off"}
            if not assist_reduce_enabled():
                answer(MSG_PARTIAL_BE_FLAG_OFF)
                send(MSG_PARTIAL_BE_FLAG_OFF)
                return {"ok": False, "reason": "reduce_off"}
        elif not protective_buttons_enabled(conn):
            answer("ปิดอยู่")
            send(MSG_OFF)
            return {"ok": False, "reason": "off"}
    elif data.startswith("xr:"):
        if assist_execute_mode() != "live":
            answer(MSG_MENU_LIVE_ONLY)
            send(MSG_MENU_LIVE_ONLY)
            return {"ok": False, "reason": "off"}
        if not assist_reduce_enabled():
            answer(MSG_REDUCE_FLAG_OFF)
            send(MSG_REDUCE_FLAG_OFF)
            return {"ok": False, "reason": "reduce_off"}
    elif data.startswith("xx:"):
        early_intent = get_exec_intent(conn, data[3:])
        early_preview = (early_intent or {}).get("preview") or {}
        menu_xx_gate = isinstance(early_preview, dict) and early_preview.get("source") == "menu"
        if menu_xx_gate:
            if assist_execute_mode() != "live":
                answer(MSG_MENU_LIVE_ONLY)
                send(MSG_MENU_LIVE_ONLY)
                return {"ok": False, "reason": "off"}
        elif not protective_buttons_enabled(conn):
            answer("ปิดอยู่")
            send(MSG_OFF)
            return {"ok": False, "reason": "off"}

    if data.startswith("ec:"):
        answer()
        payload = data[3:]
        # ec:SYMBOL:l|s  or  ec:signal_id
        symbol = ""
        side = ""
        signal_id = None
        if ":" in payload and payload.rsplit(":", 1)[-1] in {"l", "s"}:
            symbol, side_code = payload.rsplit(":", 1)
            side = "long" if side_code == "l" else "short"
        else:
            row = get_signal(conn, payload)
            if row is None:
                send("ไม่พบสัญญาณ")
                return {"ok": False, "reason": "no_signal"}
            symbol = str(row["symbol"])
            side = str(row["side"])
            signal_id = payload
        if main_universe_unavailable(conn, now_ms=ts):
            logger.warning("main ec preview refused: universe unavailable")
            send(MSG_UNIVERSE_UNAVAILABLE)
            return {"ok": False, "reason": "universe_unavailable"}
        if not is_main_assist_symbol(conn, symbol, now_ms=ts):
            send("ไม่อยู่ในจักรวาล")
            return {"ok": False, "reason": "universe"}
        if symbol.upper() in quick_symbols(conn):
            send(MSG_QUICK_OPEN)
            return {"ok": False, "reason": "quick_open"}
        preview = create_entry_preview(
            conn,
            symbol=symbol,
            side=side,
            trade=trade,
            read_futures=read_futures,
            now_ms_value=ts,
        )
        if not preview.get("ok"):
            send(str(preview.get("text") or MSG_OFF))
            return preview
        intent_id = str(preview["intent_id"])
        if signal_id:
            # Attach signal id into preview for taken marking
            intent = get_exec_intent(conn, intent_id)
            if intent is not None:
                p = dict(intent["preview"])
                p["signal_id"] = signal_id
                conn.execute(
                    "UPDATE assist_exec_intent SET preview_json=? WHERE id=?",
                    (json.dumps(p, separators=(",", ":"), default=str), intent_id),
                )
                conn.commit()
        new_mid = send(preview["text"], reply_markup=entry_confirm_keyboard(intent_id))
        if new_mid is not None:
            set_exec_intent_message_id(conn, intent_id, int(new_mid))
        return {"ok": True, "preview": intent_id}

    if data.startswith("en:"):
        answer()
        intent_id = data[3:]
        intent = get_exec_intent(conn, intent_id)
        cancel_exec_intent(conn, intent_id)
        advice_body = None
        if intent is not None:
            preview = intent.get("preview") or {}
            if isinstance(preview, dict):
                advice_body = preview.get("confirm_text") or preview.get("advice_text")
                _cancel_sibling_preview(conn, preview)
        edit_body = str(advice_body) if advice_body else MSG_CANCELLED
        if mid is not None:
            edit(int(mid), edit_body, reply_markup={"inline_keyboard": []})
        else:
            send(MSG_CANCELLED)
        return {"ok": True, "cancelled": intent_id}

    if data.startswith("mn:"):
        intent_id = data[3:]
        intent = get_exec_intent(conn, intent_id)
        declined = decline_exec_intent(conn, intent_id)
        if not declined:
            # Re-read: a claim can land between the first read and this update.
            intent = get_exec_intent(conn, intent_id)
            status = str(intent["status"]) if intent is not None else ""
            if intent is not None and status not in {"expired", "cancelled", "declined"}:
                answer()
                if status in {"confirmed", "recovering"}:
                    send("กำลังทำอยู่")
                    return {"ok": False, "reason": status}
                text = str(intent.get("result_text") or "ทำไปแล้ว")
                send(text)
                return {"ok": True, "replay": True, "text": text}
        if declined:
            record_intent_action(conn, intent or {}, action="ignore", action_at_ms=ts)
        answer("ไม่เลื่อน")
        advice_body = None
        if intent is not None:
            preview = intent.get("preview") or {}
            if isinstance(preview, dict):
                advice_body = preview.get("advice_text")
        if advice_body:
            base = str(advice_body)
        else:
            base = str(msg.get("text") or "")
        if "(ไม่เลื่อน)" in base:
            edit_body = base
        elif base:
            edit_body = f"{base}\n(ไม่เลื่อน)"
        else:
            edit_body = "(ไม่เลื่อน)"
        if mid is not None:
            edit(int(mid), edit_body, reply_markup={"inline_keyboard": []})
        else:
            send(edit_body)
        return {"ok": True, "declined": intent_id}

    if data.startswith("ey:") or data.startswith("ms:") or data.startswith("xx:") or data.startswith("xr:"):
        prefix = data[:3]
        intent_id = data[3:]
        intent = get_exec_intent(conn, intent_id)
        if intent is None:
            answer()
            send("ไม่พบคำสั่ง")
            return {"ok": False}
        if intent["status"] in {
            "done",
            "failed",
            "unknown",
            "recovering",
            "not_found",
            "expired",
            "stale",
        }:
            answer()
            text = str(intent.get("result_text") or "ทำไปแล้ว")
            preview_replay = intent.get("preview") or {}
            menu_exit_replay = (
                prefix == "xx:"
                and isinstance(preview_replay, dict)
                and preview_replay.get("source") == "menu"
            )
            if prefix == "xx:" and not menu_exit_replay and mid is not None:
                edit(
                    int(mid),
                    progress_alert_after_tap(str(msg.get("text") or text)),
                    reply_markup={"inline_keyboard": []},
                )
            send(text)
            return {"ok": True, "replay": True, "text": text}
        if intent["status"] in {"cancelled", "declined"}:
            answer()
            send(MSG_CANCELLED)
            return {"ok": False, "reason": intent["status"]}
        if intent["status"] == "confirmed":
            answer()
            send("กำลังทำอยู่")
            return {"ok": False, "reason": "in_flight"}
        preview_gate = intent.get("preview") or {}
        menu_exit = (
            prefix == "xx:" and isinstance(preview_gate, dict) and preview_gate.get("source") == "menu"
        )
        menu_reduce = prefix == "xr:" and isinstance(preview_gate, dict)
        partial_be_ms = (
            prefix == "ms:" and isinstance(preview_gate, dict) and preview_gate.get("via") == "partial_be"
        )

        def _clear_progress_xx_keyboard() -> None:
            if prefix != "xx:" or menu_exit or mid is None:
                return
            edit(
                int(mid),
                progress_alert_after_tap(str(msg.get("text") or "")),
                reply_markup={"inline_keyboard": []},
            )

        if (menu_exit or menu_reduce) and intent["expires_at_ms"] < ts:
            wrote = finish_exec_intent(
                conn,
                intent_id,
                status="expired",
                result_text=MSG_MENU_EXIT_EXPIRED,
                expect_status="preview",
            )
            answer()
            if not wrote:
                return {"ok": False, "reason": "lost_write"}
            if menu_reduce or menu_exit:
                _cancel_sibling_preview(conn, preview_gate if isinstance(preview_gate, dict) else None)
            confirm_body = preview_gate.get("confirm_text") if isinstance(preview_gate, dict) else None
            edit_body = str(confirm_body) if confirm_body else MSG_MENU_EXIT_EXPIRED
            refresh = menu_close_refresh_keyboard(str(intent["symbol"]), str(intent["side"]))
            if mid is not None:
                edit(int(mid), edit_body, reply_markup=refresh)
            send(MSG_MENU_EXIT_EXPIRED)
            return {"ok": False, "reason": "expired"}
        if (menu_exit or menu_reduce) and symbol_has_in_flight_exec(
            conn, str(intent["symbol"]), exclude_id=intent_id
        ):
            answer()
            send(_msg_menu_in_flight(str(intent["symbol"])))
            return {"ok": False, "reason": "in_flight"}
        if partial_be_ms and symbol_has_in_flight_exec(conn, str(intent["symbol"]), exclude_id=intent_id):
            answer()
            send(_msg_menu_in_flight(str(intent["symbol"])))
            return {"ok": False, "reason": "in_flight"}
        if prefix in {"ey:", "ms:"} and intent["expires_at_ms"] < ts:
            expired_text = MSG_MOVE_STOP_EXPIRED if prefix == "ms:" else MSG_EXPIRED
            wrote = finish_exec_intent(
                conn,
                intent_id,
                status="expired",
                result_text=expired_text,
                expect_status="preview",
            )
            answer()
            if not wrote:
                return {"ok": False, "reason": "lost_write"}
            if prefix == "ms:":
                record_intent_action(conn, intent, action="ignore", action_at_ms=ts)
            advice_body = None
            preview = intent.get("preview") or {}
            if isinstance(preview, dict):
                advice_body = preview.get("advice_text")
            edit_body = str(advice_body) if (prefix == "ms:" and advice_body) else MSG_EXPIRED
            keep: dict[str, Any] | None = None
            if (
                prefix == "ms:"
                and advice_body
                and isinstance(preview, dict)
                and preview.get("via") == "progress"
            ):
                keep = _progress_close_keyboard(conn, intent)
                edit_body = progress_alert_after_tap(edit_body, keep_close_line=keep is not None)
            if mid is not None:
                edit(
                    int(mid),
                    edit_body,
                    reply_markup=keep if keep is not None else {"inline_keyboard": []},
                )
            send(expired_text)
            return {"ok": False, "reason": "expired"}
        if prefix == "ey:" and symbol_has_in_flight_exec(conn, str(intent["symbol"]), exclude_id=intent_id):
            answer()
            text = _msg_symbol_in_flight(str(intent["symbol"]))
            send(text)
            return {"ok": False, "reason": "in_flight"}
        if prefix == "ey:" and str(intent["symbol"]).upper() in quick_symbols(conn):
            answer()
            send(MSG_QUICK_OPEN)
            return {"ok": False, "reason": "quick_open"}
        if not claim_exec_intent(conn, intent_id):
            # Lost race — replay stored or in-flight
            again = get_exec_intent(conn, intent_id)
            answer()
            if again and again.get("result_text"):
                send(str(again["result_text"]))
                return {"ok": True, "replay": True}
            send("กำลังทำอยู่")
            return {"ok": False, "reason": "race"}
        if menu_exit or menu_reduce:
            _cancel_sibling_preview(conn, preview_gate if isinstance(preview_gate, dict) else None)

        answer()
        try:
            auth_reason: str | None = None
            client: BinanceTradeClient | None
            if trade is not None:
                client = trade
            else:
                client, auth_reason = build_trade_client()
            if client is None:
                text = trade_auth_reason_th(auth_reason)
                finish_exec_intent(
                    conn, intent_id, status="failed", result_text=text, expect_status="confirmed"
                )
                _clear_progress_xx_keyboard()
                send(text)
                return {"ok": False, "reason": auth_reason or "no_key"}
            try:
                client.assert_trade_key_safe()
                client.assert_account_modes()
            except TradeClientError as exc:
                text = (
                    str(exc)
                    if str(exc)
                    in {MSG_ONE_WAY, MSG_MULTI_ASSETS, MSG_ACCOUNT_MODE_UNREADABLE, MSG_MODE_UNREADABLE}
                    else MSG_KEY_REFUSED
                )
                finish_exec_intent(
                    conn, intent_id, status="failed", result_text=text, expect_status="confirmed"
                )
                _clear_progress_xx_keyboard()
                send(text)
                return {"ok": False, "reason": "key"}
            except (httpx.HTTPError, ProviderError) as exc:
                logger.warning("exec pre-order network error %s", type(exc).__name__)
                text = _preorder_fail_text(prefix)
                finish_exec_intent(
                    conn, intent_id, status="failed", result_text=text, expect_status="confirmed"
                )
                if mid is not None and prefix == "ey:":
                    edit(int(mid), text, reply_markup={"inline_keyboard": []})
                _clear_progress_xx_keyboard()
                send(text)
                return {"ok": False, "reason": "binance_unreachable"}

            def _strip_ms_buttons(*, position_gone: bool = False) -> None:
                if mid is None or prefix != "ms:":
                    return
                preview = intent.get("preview") or {}
                body = preview.get("advice_text") if isinstance(preview, dict) else None
                keep: dict[str, Any] | None = None
                if body and isinstance(preview, dict) and preview.get("via") == "progress":
                    keep = None if position_gone else _progress_close_keyboard(conn, intent)
                    body = progress_alert_after_tap(str(body), keep_close_line=keep is not None)
                edit(
                    int(mid),
                    str(body) if body else MSG_CANCELLED,
                    reply_markup=keep if keep is not None else {"inline_keyboard": []},
                )

            def _finish_send(result: str, *, markup: dict[str, Any] | None = None) -> dict[str, Any]:
                status = (
                    result.status
                    if isinstance(result, ExecResult)
                    else ("done" if result.startswith("✅") else "failed")
                )
                result_text = str(result)
                if prefix == "xx:" and menu_exit:
                    result_text = _menu_exit_result_text(result_text)
                    # _finish_flat_exit already appends list-only leftovers when
                    # the flag-on cancel phase retained them; skip a second list.
                    if (
                        status == "done"
                        and result_text.startswith("✅")
                        and "คำสั่งที่ยังค้างบน" not in result_text
                        and OWNER_CLOSING_ORDER_NOTE not in result_text
                    ):
                        tick_menu: Decimal | None = None
                        try:
                            tick_menu = client.symbol_filters(str(intent["symbol"])).tick_size
                        except Exception:  # noqa: BLE001
                            tick_menu = None
                        pos_side = (
                            str(preview_gate.get("position_side"))
                            if isinstance(preview_gate, dict) and preview_gate.get("position_side")
                            else "BOTH"
                        )
                        result_text = _append_menu_close_owner_orders(
                            result_text,
                            client,
                            symbol=str(intent["symbol"]),
                            position_side=pos_side,
                            trade_side=str(intent["side"]),
                            tick=tick_menu,
                        )
                if prefix == "xr:":
                    result_text = _menu_exit_result_text(result_text)
                    # _finish_flat_exit already appends list-only leftovers when
                    # the flag-on cancel phase retained them; skip a second list.
                    if (
                        status == "done"
                        and result_text.startswith("✅ ปิด ")
                        and "ปิดครึ่ง" not in result_text
                        and "คำสั่งที่ยังค้างบน" not in result_text
                        and OWNER_CLOSING_ORDER_NOTE not in result_text
                    ):
                        tick_menu = None
                        try:
                            tick_menu = client.symbol_filters(str(intent["symbol"])).tick_size
                        except Exception:  # noqa: BLE001
                            tick_menu = None
                        pos_side = (
                            str(preview_gate.get("position_side"))
                            if isinstance(preview_gate, dict) and preview_gate.get("position_side")
                            else "BOTH"
                        )
                        result_text = _append_menu_close_owner_orders(
                            result_text,
                            client,
                            symbol=str(intent["symbol"]),
                            position_side=pos_side,
                            trade_side=str(intent["side"]),
                            tick=tick_menu,
                        )
                wrote = finish_exec_intent(
                    conn,
                    intent_id,
                    status=status,
                    result_text=result_text,
                    expect_status="confirmed",
                )
                if not wrote:
                    return {"ok": False, "reason": "lost_write", "status": status}
                if prefix == "ms:":
                    position_gone = result_text in {
                        MSG_ALREADY_CLOSED,
                        _reason_th("wrong_side"),
                        MSG_MENU_POSITION_CHANGED,
                    }
                    _strip_ms_buttons(position_gone=position_gone)
                    if markup is not None:
                        send(result_text, reply_markup=markup)
                    else:
                        send(result_text)
                elif prefix == "xx:" and menu_exit:
                    if mid is not None:
                        confirm_body = (
                            preview_gate.get("confirm_text") if isinstance(preview_gate, dict) else None
                        )
                        edit(
                            int(mid),
                            str(confirm_body) if confirm_body else result_text,
                            reply_markup={"inline_keyboard": []},
                        )
                    out_markup: dict[str, Any] | None = None
                    if result_text == MSG_MENU_POSITION_CHANGED:
                        out_markup = menu_close_refresh_keyboard(
                            str(intent["symbol"]),
                            str(intent["side"]),
                        )
                    send(result_text, reply_markup=out_markup)
                elif prefix == "xx:" and not menu_exit and mid is not None:
                    edit(
                        int(mid),
                        progress_alert_after_tap(str(msg.get("text") or result_text)),
                        reply_markup={"inline_keyboard": []},
                    )
                    send(result)
                elif prefix == "xr:":
                    if mid is not None:
                        confirm_body = (
                            preview_gate.get("confirm_text") if isinstance(preview_gate, dict) else None
                        )
                        edit(
                            int(mid),
                            str(confirm_body) if confirm_body else result_text,
                            reply_markup={"inline_keyboard": []},
                        )
                    out_markup = None
                    deferred_advice: Callable[[], None] | None = None
                    if result_text in {MSG_MENU_POSITION_CHANGED, MSG_REDUCE_DUST}:
                        out_markup = menu_close_refresh_keyboard(
                            str(intent["symbol"]),
                            str(intent["side"]),
                        )
                    elif status == "done" and "ปิดครึ่ง" in result_text:
                        try:
                            result_text, out_markup, deferred_advice = _maybe_offer_after_reduce(
                                conn,
                                client,
                                intent=intent,
                                preview=preview_gate if isinstance(preview_gate, dict) else {},
                                reduce_intent_id=intent_id,
                                result_text=result_text,
                                now_ms_value=ts,
                                send=send,
                            )
                        except Exception:  # noqa: BLE001 — intent already done; keep success text
                            logger.exception("post-reduce offer failed intent=%s", intent_id)
                            out_markup = None
                            deferred_advice = None
                    send(result_text, reply_markup=out_markup)
                    if deferred_advice is not None:
                        try:
                            deferred_advice()
                        except Exception:  # noqa: BLE001
                            logger.exception(
                                "post-reduce deferred advice failed intent=%s",
                                intent_id,
                            )
                elif mid is not None and markup is None and prefix == "ey:":
                    edit(int(mid), result, reply_markup={"inline_keyboard": []})
                    # Telegram does not notify on edits — send a new message for non-success.
                    if status != "done":
                        send(result)
                elif markup is not None:
                    send(result, reply_markup=markup)
                else:
                    send(result)
                return {"ok": status == "done", "result": result, "status": status}

            try:
                if prefix == "ey:":
                    preview_ey_raw = intent.get("preview")
                    preview_ey: dict[str, Any] = preview_ey_raw if isinstance(preview_ey_raw, dict) else {}
                    is_quick_ey = preview_ey.get("origin") == "quick"
                    try:
                        if not is_quick_ey:
                            stale = _stale_card_levels(conn, intent, client, now_ms_value=ts)
                            if stale:
                                text = _reason_th(stale)
                                finish_exec_intent(
                                    conn,
                                    intent_id,
                                    status="expired",
                                    result_text=text,
                                    expect_status="confirmed",
                                )
                                if mid is not None:
                                    edit(int(mid), text, reply_markup={"inline_keyboard": []})
                                send(text)
                                return {"ok": False, "reason": stale}
                            guard = _confirm_guards_entry(conn, intent, client, now_ms_value=ts)
                        else:
                            guard = _confirm_guards_quick_entry(conn, intent, client, now_ms_value=ts)
                    except (httpx.HTTPError, ProviderError) as exc:
                        logger.warning("confirm guards network error %s", type(exc).__name__)
                        text = _preorder_fail_text(prefix)
                        finish_exec_intent(
                            conn,
                            intent_id,
                            status="failed",
                            result_text=text,
                            expect_status="confirmed",
                        )
                        if mid is not None:
                            edit(int(mid), text, reply_markup={"inline_keyboard": []})
                        send(text)
                        return {"ok": False, "reason": "binance_unreachable"}
                    if guard:
                        text = _reason_th(guard)
                        status = "expired" if guard in {"expired", "cfg_changed"} else "failed"
                        finish_exec_intent(
                            conn,
                            intent_id,
                            status=status,
                            result_text=text,
                            expect_status="confirmed",
                        )
                        if mid is not None:
                            edit(int(mid), text, reply_markup={"inline_keyboard": []})
                            send(text)
                        else:
                            send(text)
                        return {"ok": False, "reason": guard}
                    if is_quick_ey:
                        schedule_confirm_sample(conn, intent)
                    if is_quick_ey and assist_execute_mode() == "live":
                        # One SQLite transaction: registration + card → registered BEFORE exchange.
                        # Use the final persisted preview (post-guard re-size), not the pre-guard capture.
                        from jarvise_assist.quick import create_quick_registration

                        final_preview_raw = intent.get("preview")
                        final_preview: dict[str, Any] = (
                            final_preview_raw if isinstance(final_preview_raw, dict) else preview_ey
                        )
                        try:
                            if not conn.in_transaction:
                                conn.execute("BEGIN")
                            rid, reg_reason = create_quick_registration(
                                conn,
                                symbol=str(intent["symbol"]),
                                side=str(intent["side"]),
                                planned_entry=float(
                                    final_preview.get("confirm_entry") or final_preview["entry"]
                                ),
                                planned_stop=float(final_preview["stop"]),
                                qty=float(final_preview["qty"]),
                                now_ms=ts,
                                commit=False,
                                exec_intent_id=intent_id,
                            )
                            if rid is None:
                                conn.rollback()
                                text = _reason_th(str(reg_reason or "size_failed"))
                                finish_exec_intent(
                                    conn,
                                    intent_id,
                                    status="failed",
                                    result_text=text,
                                    expect_status="confirmed",
                                )
                                send(text)
                                return {"ok": False, "reason": reg_reason}
                            card_id = final_preview.get("card_id") or preview_ey.get("card_id")
                            if card_id:
                                cur = conn.execute(
                                    """
                                    UPDATE assist_quick_card
                                    SET status='registered', registration_id=?, updated_at_ms=?
                                    WHERE id=? AND status='quoted'
                                    """,
                                    (rid, int(ts), str(card_id)),
                                )
                                if cur.rowcount == 0:
                                    conn.rollback()
                                    text = "การ์ดไม่อยู่ในสถานะ quoted แล้ว — ไม่ส่งคำสั่ง"
                                    finish_exec_intent(
                                        conn,
                                        intent_id,
                                        status="failed",
                                        result_text=text,
                                        expect_status="confirmed",
                                    )
                                    send(text)
                                    return {"ok": False, "reason": "card_not_quoted"}
                            _log_write(
                                conn,
                                intent_id=intent_id,
                                step="quick_registration",
                                endpoint="local",
                                http_status=200,
                                order_or_algo_id=rid,
                            )
                            conn.commit()
                        except Exception:  # noqa: BLE001
                            logger.exception("quick registration before entry failed")
                            try:
                                conn.rollback()
                            except Exception:  # noqa: BLE001
                                pass
                            text = MSG_BINANCE_NOT_SENT
                            finish_exec_intent(
                                conn,
                                intent_id,
                                status="failed",
                                result_text=text,
                                expect_status="confirmed",
                            )
                            send(text)
                            return {"ok": False, "reason": "registration_failed"}
                    if not is_quick_ey:
                        carried = intent.get("_admission_mode")
                        reserved = reserve_main_entry(
                            conn,
                            intent_id=intent_id,
                            snap=intent.get("_admission")
                            if isinstance(intent.get("_admission"), AdmissionSnap)
                            else None,
                            now_ms=ts,
                            mode=carried if isinstance(carried, str) else None,
                        )
                        if not reserved.ok:
                            text = _reason_th(reserved.reason)
                            finish_exec_intent(
                                conn,
                                intent_id,
                                status="failed",
                                result_text=text,
                                expect_status="confirmed",
                            )
                            if mid is not None:
                                edit(int(mid), text, reply_markup={"inline_keyboard": []})
                                send(text)
                            else:
                                send(text)
                            return {"ok": False, "reason": reserved.reason}
                    result = run_entry_sequence(
                        conn,
                        intent_id,
                        trade=client,
                        origin="quick" if is_quick_ey else None,
                    )
                    if is_quick_ey:
                        # Persist outcome first — proven_unfilled reads intent status
                        # (still "confirmed" before _finish_send would refuse expire).
                        out = _finish_send(result)
                        from jarvise_assist.quick_execute import (
                            maybe_expire_quick_registration,
                        )

                        maybe_expire_quick_registration(conn, intent_id, now_ms=ts)
                        return out
                    _release_after_entry_result(conn, intent_id, result)
                    return _finish_send(result)

                if prefix == "ms:":
                    result = run_move_stop_sequence(
                        conn,
                        intent_id,
                        trade=client,
                        send=send,
                        now_ms_value=ts,
                    )
                    return _finish_send(result)

                if prefix == "xr:":
                    result = run_reduce_sequence(conn, intent_id, trade=client)
                    return _finish_send(result)

                result = run_exit_sequence(conn, intent_id, trade=client)
                return _finish_send(result)
            except Exception:  # noqa: BLE001
                logger.exception("exec callback failed after claim intent_id=%s", intent_id)
                # If an order step was already logged, keep unknown — never MSG_HANDLER_ERROR (retry).
                logged = conn.execute(
                    """
                    SELECT 1 FROM assist_exec_log
                    WHERE intent_id=? AND step IN (
                        'market', 'market_attempt', 'stop', 'exit_market', 'reduce_market',
                        'reduce_query', 'move_stop_place', 'tp'
                    )
                    LIMIT 1
                    """,
                    (intent_id,),
                ).fetchone()
                if logged is not None:
                    text = MSG_OUTCOME_UNKNOWN
                    finish_exec_intent(
                        conn,
                        intent_id,
                        status="unknown",
                        result_text=text,
                        expect_status="confirmed",
                    )
                else:
                    text = _preorder_fail_text(prefix)
                    finish_exec_intent(
                        conn,
                        intent_id,
                        status="failed",
                        result_text=text,
                        expect_status="confirmed",
                    )
                    if prefix == "ey:" and _main_entry_intent(intent):
                        _release_shared(conn, intent_id, "not_sent")
                if prefix == "ms:":
                    _strip_ms_buttons()
                _clear_progress_xx_keyboard()
                # Quick ey: after live registration committed, a pre-market audit
                # failure leaves the intent failed with no order — expire the open
                # registration so it does not block the symbol for ~2 h.
                # maybe_expire only acts when quick_entry_proven_unfilled (unknown
                # with market_attempt keeps the registration).
                if prefix == "ey:":
                    preview_fb = intent.get("preview")
                    if isinstance(preview_fb, dict) and preview_fb.get("origin") == "quick":
                        try:
                            from jarvise_assist.quick_execute import (
                                maybe_expire_quick_registration,
                            )

                            maybe_expire_quick_registration(conn, intent_id, now_ms=ts)
                        except Exception:  # noqa: BLE001 — never mask the owner reply
                            logger.exception("quick registration expire after ey handler error failed")
                send(text)
            return {"ok": False, "reason": "handler_error"}
        finally:
            # After the order attempt, success or failure. A log error stays
            # inside record_intent_action and cannot unwind the order.
            record_intent_action(conn, intent, action="tap", action_at_ms=ts)

    return {"ok": False, "unhandled": data}


def _latest_log_ms(conn: Any, intent_id: str, step: str) -> int | None:
    row = conn.execute(
        """
        SELECT MAX(created_at_ms) FROM assist_exec_log
        WHERE intent_id=? AND step=?
        """,
        (intent_id, step),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _mark_recover_found(conn: Any, intent_id: str, *, client_order_id: str | None) -> None:
    """A FOUND order or a non-flat position resets the consecutive not-found count."""
    _log_write(
        conn,
        intent_id=intent_id,
        step="recover_found",
        endpoint="/fapi/v1/order",
        client_order_id=client_order_id,
    )


def _count_recover_not_found(conn: Any, intent_id: str) -> tuple[int, int | None]:
    """Consecutive not-found rows after the latest recover_found marker."""
    found_ms = _latest_log_ms(conn, intent_id, "recover_found") or 0
    rows = conn.execute(
        """
        SELECT created_at_ms FROM assist_exec_log
        WHERE intent_id=? AND step='recover_not_found' AND created_at_ms>?
        ORDER BY created_at_ms ASC
        """,
        (intent_id, found_ms),
    ).fetchall()
    if not rows:
        return 0, None
    first = int(rows[0][0] if not hasattr(rows[0], "keys") else rows[0]["created_at_ms"])
    return len(rows), first


def _has_log_step(conn: Any, intent_id: str, step: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM assist_exec_log WHERE intent_id=? AND step=? LIMIT 1
        """,
        (intent_id, step),
    ).fetchone()
    return row is not None


def _keep_recovering_unknown(conn: Any, intent_id: str, *, text: str | None = None) -> None:
    """Leave the intent unknown so the next pass can claim it. Does not send."""
    prev = get_exec_intent(conn, intent_id)
    prev_text = str(prev.get("result_text") or "") if prev else ""
    finish_exec_intent(
        conn,
        intent_id,
        status="unknown",
        result_text=text if text is not None else (prev_text or MSG_OUTCOME_UNKNOWN),
        expect_status="recovering",
    )


def _open_stop_tags(
    open_list: list[dict[str, Any]] | None,
    intent_id: str,
) -> tuple[set[str], Decimal]:
    """Tags of this intent that are still open, and the largest stop qty among them."""
    tags: set[str] = set()
    best = Decimal("0")
    if not open_list:
        return tags, best
    for tag in _STOP_TAGS:
        cid = client_order_id(intent_id, tag)
        for order in open_list:
            got = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
            if got != cid:
                continue
            tags.add(tag)
            raw = order.get("quantity")
            if raw is None:
                raw = order.get("origQty")
            try:
                qty = Decimal(str(raw or "0"))
            except Exception:  # noqa: BLE001
                qty = Decimal("0")
            if qty > best:
                best = qty
    return tags, best


def _free_stop_tag(open_tags: set[str]) -> str | None:
    for tag in _STOP_TAGS:
        if tag not in open_tags:
            return tag
    return None


def _finish_placed_recovery_stop(
    trade: BinanceTradeClient,
    conn: Any,
    *,
    intent_id: str,
    symbol: str,
    placed_tag: str,
    open_tags: set[str],
    order_final: bool,
    send: Callable[..., Any] | None,
) -> None:
    """Cancel the tags that were open before this place. Done only when the market is final."""
    failed: list[str] = []
    for tag in open_tags:
        if tag == placed_tag:
            continue
        old = client_order_id(intent_id, tag)
        if not _cancel_algo_client_ok(
            trade,
            symbol=symbol,
            client_algo_id=old,
            conn=conn,
            intent_id=intent_id,
            step="dup_stop_cancel",
        ):
            failed.append(old)
    if failed:
        _recovery_notify(
            send,
            conn,
            intent_id,
            status="unknown",
            text=msg_cancel_old_failed(failed),
            expect_status="recovering",
        )
        return
    if not order_final:
        _keep_recovering_unknown(conn, intent_id)
        return
    _recovery_notify(
        send,
        conn,
        intent_id,
        status="done",
        text=f"✅ วาง stop ปกป้อง {symbol} แล้ว",
        expect_status="recovering",
    )


def _recovery_notify(
    send: Callable[..., Any] | None,
    conn: Any,
    intent_id: str,
    *,
    status: str,
    text: str,
    expect_status: str,
) -> None:
    prev = get_exec_intent(conn, intent_id)
    prev_text = str(prev.get("result_text") or "") if prev else ""
    wrote = finish_exec_intent(
        conn,
        intent_id,
        status=status,
        result_text=text,
        expect_status=expect_status,
    )
    if wrote and status in {"failed", "expired", "not_found"}:
        preview = (prev or {}).get("preview") if isinstance((prev or {}).get("preview"), dict) else {}
        if isinstance(preview, dict) and preview.get("origin") == "quick":
            from jarvise_assist.quick_execute import maybe_expire_quick_registration

            maybe_expire_quick_registration(conn, intent_id, now_ms=now_ms())
    if wrote and status in _RECOVERY_RELEASE and _main_entry_intent(prev):
        _release_shared(conn, intent_id, status)
    if wrote and send is not None and text != prev_text:
        send(text)


def _hold_recovery_for_window(
    send: Callable[..., Any] | None,
    conn: Any,
    intent_id: str,
    text: str,
    *,
    now_ms_value: int,
) -> None:
    """Owner alert while the window blocks the stop. The intent stays recoverable.

    The first alert is immediate. A later one reuses the same text and is sent
    once at least the hold-alert interval has passed, measured from the latest
    ``recover_window_alert`` log row. This does not place or cancel an order
    and does not finish the intent.
    """
    latest = _latest_log_ms(conn, intent_id, "recover_window_alert")
    if latest is not None and int(now_ms_value) - latest < window_hold_alert_ms(conn):
        return
    _log_write(
        conn,
        intent_id=intent_id,
        step="recover_window_alert",
        endpoint="local",
        created_at_ms=int(now_ms_value),
    )
    if send is not None:
        send(text)


def _notify_recovery_unless_window(
    send: Callable[..., Any] | None,
    conn: Any,
    intent_id: str,
    reply: ExecResult,
    *,
    now_ms_value: int,
) -> None:
    if getattr(reply, "venue_window_refused", False):
        _hold_recovery_for_window(send, conn, intent_id, str(reply), now_ms_value=now_ms_value)
        return
    _recovery_notify(
        send,
        conn,
        intent_id,
        status=reply.status,
        text=str(reply),
        expect_status="recovering",
    )


@_with_attempted_stops
def _recover_entry_intent(
    conn: Any,
    trade: BinanceTradeClient,
    intent: dict[str, Any],
    *,
    now_ms_value: int,
    send: Callable[..., Any] | None,
    sleep: Callable[[float], None],
) -> None:
    intent_id = str(intent["id"])
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    preview = intent["preview"] if isinstance(intent.get("preview"), dict) else {}
    stop = Decimal(str(preview.get("stop") or "0"))
    try:
        filters = trade.symbol_filters(symbol)
        stop = round_level_to_tick(stop, filters.tick_size, side=side, kind="stop")
    except Exception:  # noqa: BLE001
        pass
    cid = client_order_id(intent_id, "mkt")
    queried = _query_fill_after_unknown(
        trade,
        symbol=symbol,
        client_id=cid,
        conn=conn,
        intent_id=intent_id,
        step="recover_market_query",
        sleep=sleep,
    )
    try:
        positions = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        return  # unreadable → stay recovering/unknown

    flat = len(positions) == 0
    if queried.kind == QueryResultKind.FOUND and queried.order is not None:
        _mark_recover_found(conn, intent_id, client_order_id=cid)
        outcome = classify_order_body(queried.order)
        if outcome == OrderOutcome.NOT_FILLED:
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="failed",
                text="เข้าไม้ไม่สำเร็จ",
                expect_status="recovering",
            )
            return
        if outcome == OrderOutcome.FILLED and flat:
            # classify treats executedQty>0 as FILLED (incl. PARTIALLY_FILLED).
            # Quick: finish done only with terminal market-order evidence.
            is_quick_flat = str(preview.get("origin") or "") == "quick"
            if is_quick_flat and not _order_is_final(queried.order):
                _keep_recovering_unknown(conn, intent_id)
                return
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="done",
                text=MSG_ALREADY_CLOSED,
                expect_status="recovering",
            )
            return
    if queried.kind == QueryResultKind.UNREADABLE and flat:
        return
    if queried.kind == QueryResultKind.NOT_FOUND and flat:
        _log_write(
            conn,
            intent_id=intent_id,
            step="recover_not_found",
            endpoint="/fapi/v1/order",
            client_order_id=cid,
            binance_code=-2013,
        )
        n, first = _count_recover_not_found(conn, intent_id)
        if (
            n >= RECOVER_NOT_FOUND_PASSES
            and first is not None
            and (now_ms_value - first >= RECOVER_NOT_FOUND_SPAN_MS)
        ):
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="not_found",
                text=MSG_ORDER_NOT_FOUND,
                expect_status="recovering",
            )
        return
    if flat:
        return

    _mark_recover_found(conn, intent_id, client_order_id=cid)
    is_quick_recover = str(preview.get("origin") or "") == "quick"
    pos = positions[0]
    if pos.side != side:
        _recovery_notify(
            send,
            conn,
            intent_id,
            status="failed",
            text=MSG_RECOVER_SIDE_MISMATCH.format(symbol=symbol.upper()),
            expect_status="recovering",
        )
        return
    qty = pos.qty
    # Main: keep 5608315 default (True unless FOUND non-final). Quick: require FOUND+terminal.
    if is_quick_recover:
        order_final = (
            queried.kind == QueryResultKind.FOUND
            and queried.order is not None
            and _order_is_final(queried.order)
        )
    else:
        order_final = True
        if queried.kind == QueryResultKind.FOUND and queried.order is not None:
            order_final = _order_is_final(queried.order)
    vr, keep_tag, open_list = _verify_stop_ids(
        trade,
        conn=conn,
        symbol=symbol,
        intent_id=intent_id,
        side=side,
        stop=stop,
        position_qty=qty,
    )
    if vr == StopVerifyResult.CLOSED_BY_STOP:
        if is_quick_recover and not order_final:
            _keep_recovering_unknown(conn, intent_id)
            return
        _recovery_notify(
            send,
            conn,
            intent_id,
            status="done",
            text=MSG_ALREADY_CLOSED,
            expect_status="recovering",
        )
        return
    if vr == StopVerifyResult.VERIFIED and order_final:
        if keep_tag is not None:
            _cancel_dup_stops_after_verified(
                trade, conn=conn, intent_id=intent_id, symbol=symbol, keep_tag=keep_tag
            )
        if is_quick_recover:
            _ensure_mkt_order_id_logged(trade, conn, intent_id=intent_id, symbol=symbol, client_id=cid)
        _recovery_notify(
            send,
            conn,
            intent_id,
            status="done",
            text=f"✅ ยืนยัน stop {symbol} แล้ว",
            expect_status="recovering",
        )
        return
    if vr == StopVerifyResult.VERIFIED and not order_final:
        if is_quick_recover:
            _ensure_mkt_order_id_logged(trade, conn, intent_id=intent_id, symbol=symbol, client_id=cid)
        _keep_recovering_unknown(conn, intent_id)
        return
    if vr == StopVerifyResult.UNVERIFIABLE:
        return

    open_tags, covered = _open_stop_tags(open_list, intent_id)
    free_tag = _free_stop_tag(open_tags)
    if free_tag is None:
        uncovered = qty - covered if qty > covered else qty
        text = f"⚠️ {symbol} stop ไม่ครอบ qty {fmt_qty(uncovered)} — sl0/sl1/slr เปิดครบแล้ว เช็กในแอป"
        if not _has_log_step(conn, intent_id, "recover_tags_full"):
            _log_write(
                conn,
                intent_id=intent_id,
                step="recover_tags_full",
                endpoint="local",
                client_order_id=None,
            )
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="unknown",
                text=text,
                expect_status="recovering",
            )
        else:
            _keep_recovering_unknown(conn, intent_id, text=text)
        return

    # Place on a tag that is not still open. Prefer -slr when it is free.
    slr = client_order_id(intent_id, free_tag)
    try:
        mark = trade.mark_price(symbol)
        if side == "long" and mark <= stop:
            raise TradeClientError("would trigger", binance_code=-2021)
        if side == "short" and mark >= stop:
            raise TradeClientError("would trigger", binance_code=-2021)
        algo = trade.place_algo_stop(
            symbol=symbol,
            side=_closing_side(side),
            qty=qty,
            trigger=stop,
            order_type="STOP_MARKET",
            client_id=slr,
        )
        _log_write(
            conn,
            intent_id=intent_id,
            step="recover_slr",
            endpoint="/fapi/v1/algoOrder",
            client_order_id=slr,
            http_status=200,
            order_or_algo_id=str(algo.get("algoId") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        _log_exchange_error(
            conn,
            exc,
            intent_id=intent_id,
            step="recover_slr",
            endpoint="/fapi/v1/algoOrder",
            client_order_id=slr,
        )
        if getattr(exc, "venue_window_refused", False):
            _hold_recovery_for_window(
                send,
                conn,
                intent_id,
                _msg_close_unconfirmed(symbol, side, qty=qty, stop=stop),
                now_ms_value=now_ms_value,
            )
            return
        vr_err = verify_our_stop(
            trade,
            symbol=symbol,
            client_id=slr,
            closing_side=_closing_side(side),
            planned_stop=stop,
            position_qty=qty,
            position_flat=False,
        )
        if vr_err == StopVerifyResult.VERIFIED:
            if is_quick_recover:
                _ensure_mkt_order_id_logged(trade, conn, intent_id=intent_id, symbol=symbol, client_id=cid)
            _finish_placed_recovery_stop(
                trade,
                conn,
                intent_id=intent_id,
                symbol=symbol,
                placed_tag=free_tag,
                open_tags=open_tags,
                order_final=order_final,
                send=send,
            )
            return
        if vr_err == StopVerifyResult.UNVERIFIABLE:
            return
        reply = _emergency_close_reply(
            trade,
            conn=conn,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            qty=qty,
            stop=stop,
            stop_err=str(exc),
            sleep=sleep,
            unresolved_as_unknown=is_quick_recover,
            mkt_client_id=cid if is_quick_recover else None,
            keep_unknown_if_not_final=is_quick_recover and not order_final,
        )
        _notify_recovery_unless_window(send, conn, intent_id, reply, now_ms_value=now_ms_value)
        return

    vr2 = verify_our_stop(
        trade,
        symbol=symbol,
        client_id=slr,
        closing_side=_closing_side(side),
        planned_stop=stop,
        position_qty=qty,
        position_flat=False,
    )
    if vr2 == StopVerifyResult.VERIFIED:
        if is_quick_recover:
            _ensure_mkt_order_id_logged(trade, conn, intent_id=intent_id, symbol=symbol, client_id=cid)
        _finish_placed_recovery_stop(
            trade,
            conn,
            intent_id=intent_id,
            symbol=symbol,
            placed_tag=free_tag,
            open_tags=open_tags,
            order_final=order_final,
            send=send,
        )
        return
    if vr2 == StopVerifyResult.UNVERIFIABLE:
        return
    reply = _emergency_close_reply(
        trade,
        conn=conn,
        intent_id=intent_id,
        symbol=symbol,
        side=side,
        qty=qty,
        stop=stop,
        stop_err="slr not verified",
        sleep=sleep,
        unresolved_as_unknown=is_quick_recover,
        mkt_client_id=cid if is_quick_recover else None,
        keep_unknown_if_not_final=is_quick_recover and not order_final,
    )
    _notify_recovery_unless_window(send, conn, intent_id, reply, now_ms_value=now_ms_value)


def _recover_move_stop_intent(
    conn: Any,
    trade: BinanceTradeClient,
    intent: dict[str, Any],
    *,
    now_ms_value: int,
    send: Callable[..., Any] | None,
) -> None:
    intent_id = str(intent["id"])
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    preview = intent["preview"] if isinstance(intent.get("preview"), dict) else {}
    new_stop = Decimal(str(preview.get("stop") or "0"))
    try:
        positions = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        return
    if not positions:
        _recovery_notify(
            send,
            conn,
            intent_id,
            status="done",
            text=MSG_ALREADY_CLOSED,
            expect_status="recovering",
        )
        return
    pos = positions[0]
    try:
        filters = trade.symbol_filters(symbol)
        new_stop = round_level_to_tick(new_stop, filters.tick_size, side=side, kind="stop")
    except Exception:  # noqa: BLE001
        pass
    cid = client_order_id(intent_id, "ms")
    vr = verify_our_stop(
        trade,
        symbol=symbol,
        client_id=cid,
        closing_side=_closing_side(side),
        planned_stop=new_stop,
        position_qty=pos.qty,
        position_flat=False,
    )
    if vr == StopVerifyResult.VERIFIED:
        # Cancel old protective stops (same as sync path).
        try:
            orders = trade.all_open_orders(symbol=symbol)
        except Exception:  # noqa: BLE001
            orders = []
        for old in orders:
            old_cid = str(old.get("clientAlgoId") or old.get("clientOrderId") or "")
            if old_cid == cid:
                continue
            if not is_protective_stop(old, position_side=pos.position_side, trade_side=side):
                continue
            algo_id = old.get("algoId") or old.get("orderId")
            if algo_id is None:
                continue
            try:
                trade.cancel_algo(symbol=symbol, algo_id=algo_id)
                _log_write(
                    conn,
                    intent_id=intent_id,
                    step="recover_move_cancel",
                    endpoint="/fapi/v1/algoOrder",
                    http_status=200,
                    order_or_algo_id=str(algo_id),
                )
            except Exception:  # noqa: BLE001
                pass
        _recovery_notify(
            send,
            conn,
            intent_id,
            status="done",
            text=(
                f"✅ เลื่อน stop {symbol} → "
                f"{_fmt_move_stop_price(new_stop, _tick_from_preview(preview))}"
                f" · qty ทั้งไม้ {fmt_qty(pos.qty)}"
            ),
            expect_status="recovering",
        )
        return
    if vr == StopVerifyResult.NOT_PROTECTED:
        _log_write(
            conn,
            intent_id=intent_id,
            step="recover_not_found",
            endpoint="/fapi/v1/algoOrder",
            client_order_id=cid,
        )
        n, first = _count_recover_not_found(conn, intent_id)
        if (
            n >= RECOVER_NOT_FOUND_PASSES
            and first is not None
            and (now_ms_value - first >= RECOVER_NOT_FOUND_SPAN_MS)
        ):
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="failed",
                text=MSG_RECOVER_MOVE_STOP_FAILED,
                expect_status="recovering",
            )


def _recover_exit_intent(
    conn: Any,
    trade: BinanceTradeClient,
    intent: dict[str, Any],
    *,
    now_ms_value: int,
    send: Callable[..., Any] | None,
    sleep: Callable[[float], None],
) -> None:
    intent_id = str(intent["id"])
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    cid = client_order_id(intent_id, "ex")
    queried = _query_fill_after_unknown(
        trade,
        symbol=symbol,
        client_id=cid,
        conn=conn,
        intent_id=intent_id,
        step="recover_exit_query",
        sleep=sleep,
    )
    try:
        positions = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        return
    if _has_log_step(conn, intent_id, "exit_cancel_pending"):
        try:
            pending_positions = trade.position_risk(symbol=symbol)
        except Exception:  # noqa: BLE001
            return
        if pending_positions:
            if not _has_log_step(conn, intent_id, "exit_cancel_gave_up"):
                ids = _open_leftover_client_ids(trade, symbol)
                text = MSG_RECOVER_LEFTOVER_GIVE_UP.format(symbol=symbol)
                if ids:
                    text = f"{text} {', '.join(ids)}"
                _log_write(
                    conn,
                    intent_id=intent_id,
                    step="exit_cancel_gave_up",
                    endpoint="local",
                )
                _recovery_notify(
                    send,
                    conn,
                    intent_id,
                    status="failed",
                    text=text,
                    expect_status="recovering",
                )
            return
        cancel = _cancel_exit_stops_and_tp(
            trade,
            conn=conn,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            position_side="BOTH",
        )
        if cancel.aborted_reopen:
            warning = msg_reopen_leftovers(cancel.failed_ids)
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="done",
                text=f"✅ ปิด {symbol}\n{warning}",
                expect_status="recovering",
            )
        elif cancel.ok:
            text = _append_exit_retained_leftovers(
                f"✅ ปิด {symbol}",
                cancel.leftover_orders,
                symbol=symbol,
                tick=_tick_size_or_none(trade, symbol) if cancel.leftover_orders else None,
            )
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="done",
                text=text,
                expect_status="recovering",
            )
        else:
            warning = msg_cancel_old_failed(cancel.failed_ids) if cancel.failed_ids else MSG_CANCEL_OLD_FAILED
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="unknown",
                text=f"✅ ปิด {symbol}\n{warning}",
                expect_status="recovering",
            )
        return
    if not positions:
        fill = queried.order if queried.kind == QueryResultKind.FOUND else None
        avg = _positive_fill_price(fill)
        pos_side = "BOTH"
        cancel = _cancel_exit_stops_and_tp(
            trade,
            conn=conn,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            position_side=pos_side,
        )
        if avg is not None and avg > 0:
            text = f"✅ ปิด {symbol} @ {fmt_price_display(avg)}"
        else:
            text = f"✅ ปิด {symbol}"
        status = "done"
        if cancel.aborted_reopen:
            warning = msg_reopen_leftovers(cancel.failed_ids)
            text = f"{text}\n{warning}"
        elif not cancel.ok:
            warning = msg_cancel_old_failed(cancel.failed_ids) if cancel.failed_ids else MSG_CANCEL_OLD_FAILED
            text = f"{text}\n{warning}"
            _log_write(
                conn,
                intent_id=intent_id,
                step="exit_cancel_pending",
                endpoint="/fapi/v1/algoOrder",
            )
            status = "unknown"
        else:
            # List-only leftovers stay open; status stays done.
            text = _append_exit_retained_leftovers(
                text,
                cancel.leftover_orders,
                symbol=symbol,
                tick=_tick_size_or_none(trade, symbol) if cancel.leftover_orders else None,
            )
        _recovery_notify(
            send,
            conn,
            intent_id,
            status=status,
            text=text,
            expect_status="recovering",
        )
        return
    # Still open — never cancel stops/TP.
    if queried.kind == QueryResultKind.FOUND and queried.order is not None:
        if classify_order_body(queried.order) == OrderOutcome.NOT_FILLED:
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="failed",
                text="ปิดไม้ไม่สำเร็จ",
                expect_status="recovering",
            )
            return
    if queried.kind == QueryResultKind.NOT_FOUND:
        _log_write(
            conn,
            intent_id=intent_id,
            step="recover_not_found",
            endpoint="/fapi/v1/order",
            client_order_id=cid,
            binance_code=-2013,
        )
        n, first = _count_recover_not_found(conn, intent_id)
        if (
            n >= RECOVER_NOT_FOUND_PASSES
            and first is not None
            and (now_ms_value - first >= RECOVER_NOT_FOUND_SPAN_MS)
        ):
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="failed",
                text=f"⚠️ ปิด {symbol} ไม่สำเร็จ — position และ stop ยังเปิดอยู่",
                expect_status="recovering",
            )
        return
    if (
        queried.kind == QueryResultKind.FOUND
        and queried.order is not None
        and executed_qty(queried.order) > 0
    ):
        pos = positions[0]
        verified = False
        try:
            orders = trade.all_open_orders(symbol=symbol)
            step = trade.symbol_filters(symbol).step_size
            coverage = protective_stop_coverage(
                orders,
                symbol=symbol,
                position_side=pos.position_side,
                trade_side=side,
                position_qty=pos.qty,
                step_size=step,
            )
            verified = coverage == "full"
        except Exception:  # noqa: BLE001
            verified = False
        stop_text = "ยืนยันแล้ว" if verified else "ยังไม่ยืนยัน"
        text = f"⚠️ ปิดบางส่วน {symbol} เหลือ {fmt_qty(pos.qty)} · stop {stop_text}"
        _recovery_notify(
            send,
            conn,
            intent_id,
            status="done" if verified else "unknown",
            text=text,
            expect_status="recovering",
        )
        return
    return


def _recover_reduce_intent(
    conn: Any,
    trade: BinanceTradeClient,
    intent: dict[str, Any],
    *,
    now_ms_value: int,
    send: Callable[..., Any] | None,
    sleep: Callable[[float], None],
) -> None:
    """Read-only recovery for kind=reduce. Never sends a second rd market."""
    intent_id = str(intent["id"])
    symbol = str(intent["symbol"])
    side = str(intent["side"])
    cid = client_order_id(intent_id, "rd")
    queried = _query_fill_after_unknown(
        trade,
        symbol=symbol,
        client_id=cid,
        conn=conn,
        intent_id=intent_id,
        step="recover_reduce_query",
        sleep=sleep,
    )
    try:
        positions = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        return
    if _has_log_step(conn, intent_id, "exit_cancel_pending"):
        if positions:
            if not _has_log_step(conn, intent_id, "exit_cancel_gave_up"):
                ids = _open_leftover_client_ids(trade, symbol)
                text = MSG_RECOVER_LEFTOVER_GIVE_UP.format(symbol=symbol)
                if ids:
                    text = f"{text} {', '.join(ids)}"
                _log_write(conn, intent_id=intent_id, step="exit_cancel_gave_up", endpoint="local")
                _recovery_notify(
                    send,
                    conn,
                    intent_id,
                    status="failed",
                    text=text,
                    expect_status="recovering",
                )
            return
        cancel = _cancel_exit_stops_and_tp(
            trade,
            conn=conn,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            position_side="BOTH",
        )
        if cancel.aborted_reopen:
            warning = msg_reopen_leftovers(cancel.failed_ids)
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="done",
                text=f"✅ ปิด {symbol}\n{warning}",
                expect_status="recovering",
            )
        elif cancel.ok:
            text = _append_exit_retained_leftovers(
                f"✅ ปิด {symbol}",
                cancel.leftover_orders,
                symbol=symbol,
                tick=_tick_size_or_none(trade, symbol) if cancel.leftover_orders else None,
            )
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="done",
                text=text,
                expect_status="recovering",
            )
        else:
            warning = msg_cancel_old_failed(cancel.failed_ids) if cancel.failed_ids else MSG_CANCEL_OLD_FAILED
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="unknown",
                text=f"✅ ปิด {symbol}\n{warning}",
                expect_status="recovering",
            )
        return
    if not positions:
        fill = queried.order if queried.kind == QueryResultKind.FOUND else None
        avg = _positive_fill_price(fill)
        cancel = _cancel_exit_stops_and_tp(
            trade,
            conn=conn,
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            position_side="BOTH",
        )
        if avg is not None and avg > 0:
            text = f"✅ ปิด {symbol} @ {fmt_price_display(avg)}"
        else:
            text = f"✅ ปิด {symbol}"
        status = "done"
        if cancel.aborted_reopen:
            warning = msg_reopen_leftovers(cancel.failed_ids)
            text = f"{text}\n{warning}"
        elif not cancel.ok:
            warning = msg_cancel_old_failed(cancel.failed_ids) if cancel.failed_ids else MSG_CANCEL_OLD_FAILED
            text = f"{text}\n{warning}"
            _log_write(
                conn,
                intent_id=intent_id,
                step="exit_cancel_pending",
                endpoint="/fapi/v1/algoOrder",
            )
            status = "unknown"
        else:
            # List-only leftovers stay open; status stays done. Prefer cancel.leftover_orders
            # (flag-on) so a later all_open_orders raise cannot drop the listing; fall back
            # to the menu helper when empty (flag-off first-flat still lists open owner orders).
            if cancel.leftover_orders:
                text = _append_exit_retained_leftovers(
                    text,
                    cancel.leftover_orders,
                    symbol=symbol,
                    tick=_tick_size_or_none(trade, symbol),
                )
            else:
                text = _append_menu_close_owner_orders(
                    text, trade, symbol=symbol, position_side="BOTH", trade_side=side
                )
        _recovery_notify(
            send,
            conn,
            intent_id,
            status=status,
            text=text,
            expect_status="recovering",
        )
        return
    if queried.kind == QueryResultKind.FOUND and queried.order is not None:
        if classify_order_body(queried.order) == OrderOutcome.NOT_FILLED:
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="failed",
                text="ปิดครึ่งไม่สำเร็จ — ยังไม่ได้ปิด",
                expect_status="recovering",
            )
            return
        exec_qty = executed_qty(queried.order)
        if exec_qty > 0:
            pos = positions[0]
            preview_raw = intent.get("preview")
            preview_d: dict[str, Any] = preview_raw if isinstance(preview_raw, dict) else {}
            try:
                preview_qty = Decimal(str(preview_d["qty"]))
            except Exception:  # noqa: BLE001
                preview_qty = Decimal("0")
            try:
                step = trade.symbol_filters(symbol).step_size
            except Exception:  # noqa: BLE001
                step = Decimal("0")
            expected_leave = preview_qty - exec_qty
            leave_ok = abs(pos.qty - expected_leave) <= step if step > 0 else pos.qty == expected_leave
            odd = pos.side != side or not leave_ok
            if odd:
                try:
                    cov = _reduce_coverage_line(
                        trade,
                        symbol=symbol,
                        side=side,
                        position_side=pos.position_side,
                        remaining=pos.qty,
                    )
                    stop_bit = "ยืนยันแล้ว" if "คุมส่วนที่เหลือ" in cov and "⚠️" not in cov else "ยังไม่ยืนยัน"
                except Exception:  # noqa: BLE001
                    stop_bit = "ยังไม่ยืนยัน"
                text = (
                    f"⚠️ ปิดบางส่วน {symbol} × {fmt_qty(exec_qty)} · เหลือ {fmt_qty(pos.qty)}"
                    f" (ไม่ตรงที่ตั้งใจ) · stop {stop_bit}"
                )
            else:
                avg = _positive_fill_price(queried.order)
                avg_s = fmt_price_display(avg) if avg is not None and avg > 0 else "?"
                coverage = _reduce_coverage_line(
                    trade,
                    symbol=symbol,
                    side=side,
                    position_side=pos.position_side,
                    remaining=pos.qty,
                )
                text = (
                    f"✅ ปิดครึ่ง {symbol} × {fmt_qty(exec_qty)} @ {avg_s} · PnL ไม่ทราบ\n"
                    f"เหลือ {fmt_qty(pos.qty)} · {coverage}"
                )
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="done",
                text=text,
                expect_status="recovering",
            )
            return
    if queried.kind == QueryResultKind.NOT_FOUND:
        _log_write(
            conn,
            intent_id=intent_id,
            step="recover_not_found",
            endpoint="/fapi/v1/order",
            client_order_id=cid,
            binance_code=-2013,
        )
        n, first = _count_recover_not_found(conn, intent_id)
        if (
            n >= RECOVER_NOT_FOUND_PASSES
            and first is not None
            and (now_ms_value - first >= RECOVER_NOT_FOUND_SPAN_MS)
        ):
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="failed",
                text="ปิดครึ่งไม่สำเร็จ — position และ stop ยังเปิดอยู่",
                expect_status="recovering",
            )
        return
    # UNREADABLE — stay recovering
    return


class _LeaseLost(Exception):
    """This pass no longer owns the latest recover_claim."""


class _LeasedTrade:
    """Renew the recovery lease before every exchange call. Stop if the lease was lost."""

    def __init__(self, inner: BinanceTradeClient, conn: Any, intent_id: str, token: int) -> None:
        self._inner = inner
        self._conn = conn
        self._intent_id = intent_id
        self._token = token

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def _call(*args: Any, **kwargs: Any) -> Any:
            if not renew_exec_recovery_lease(
                self._conn,
                self._intent_id,
                self._token,
                now_ms_value=int(time.time() * 1000),
            ):
                raise _LeaseLost()
            return attr(*args, **kwargs)

        return _call


def _is_sqlite_busy(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _aged_read_snapshot(
    trade: BinanceTradeClient,
    _conn: Any,
    intent: dict[str, Any],
) -> dict[str, Any] | None:
    """Read order, position, and every protective stop. None when any read fails. Never sends."""
    intent_id = str(intent["id"])
    symbol = str(intent["symbol"])
    kind = str(intent.get("kind") or "entry")
    if kind == "exit":
        cid = client_order_id(intent_id, "ex")
        query_algo = False
    elif kind == "move_stop":
        cid = client_order_id(intent_id, "ms")
        query_algo = True
    elif kind == "reduce":
        cid = client_order_id(intent_id, "rd")
        query_algo = False
    else:
        cid = client_order_id(intent_id, "mkt")
        query_algo = False
    try:
        if query_algo:
            order: dict[str, Any] | None = trade.query_algo_by_client_id(symbol=symbol, client_id=cid)
        else:
            order = trade.query_order_by_client_id(symbol=symbol, client_id=cid)
    except TradeClientError as exc:
        if exc.binance_code in {-2011, -2013}:
            order = None
        else:
            return None
    except Exception:  # noqa: BLE001
        return None
    try:
        positions = trade.position_risk(symbol=symbol)
    except Exception:  # noqa: BLE001
        return None
    try:
        step = trade.symbol_filters(symbol).step_size
        plain = trade.open_orders(symbol=symbol, strict=True)
        algos = trade.open_algo_orders(symbol=symbol, strict=True)
    except Exception:  # noqa: BLE001
        return None
    flat = len(positions) == 0
    qty = positions[0].qty if positions else Decimal("0")
    stop_verified = False
    if not flat:
        pos = positions[0]
        coverage = protective_stop_coverage(
            [*plain, *algos],
            symbol=symbol,
            position_side=pos.position_side,
            trade_side=pos.side,
            position_qty=pos.qty,
            step_size=step,
        )
        stop_verified = coverage == "full"
    if order is None:
        order_text = "ไม่พบ"
    else:
        filled_qty = executed_qty(order)
        status = str(order.get("status") or order.get("algoStatus") or "").upper()
        if status == "FILLED" or filled_qty > 0:
            shown = filled_qty if filled_qty > 0 else qty
            order_text = f"FILLED {fmt_qty(shown)}"
        else:
            order_text = "ไม่พบ"
    return {
        "order_text": order_text,
        "position_text": "แบน" if flat else fmt_qty(qty),
        "stop_verified": stop_verified,
        "position_open": not flat,
    }


def _recover_aged_readonly(
    conn: Any,
    trade: BinanceTradeClient,
    intent: dict[str, Any],
    *,
    send: Callable[..., Any] | None,
) -> None:
    """Older than 2h: read and report. Never place or cancel."""
    intent_id = str(intent["id"])
    symbol = str(intent.get("symbol") or "").upper()
    created_at = int(intent.get("created_at_ms") or 0)
    snap = _aged_read_snapshot(trade, conn, intent)
    if snap is None:
        text = MSG_RECOVER_STALE_UNREADABLE.format(symbol=symbol)
        if not _has_log_step(conn, intent_id, "recover_stale_unread"):
            _log_write(
                conn,
                intent_id=intent_id,
                step="recover_stale_unread",
                endpoint="local",
            )
            _recovery_notify(
                send,
                conn,
                intent_id,
                status="unknown",
                text=text,
                expect_status="recovering",
            )
        else:
            _keep_recovering_unknown(conn, intent_id, text=text)
        return
    _recovery_notify(
        send,
        conn,
        intent_id,
        status="stale",
        text=msg_recover_true_state(
            symbol=symbol,
            created_at_ms=created_at,
            order_text=str(snap["order_text"]),
            position_text=str(snap["position_text"]),
            stop_verified=bool(snap["stop_verified"]),
            position_open=bool(snap["position_open"]),
        ),
        expect_status="recovering",
    )


def run_exec_recovery(
    conn: Any,
    trade: BinanceTradeClient,
    now_ms_value: int,
    send: Callable[..., Any] | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """One recovery pass for unknown/recovering/stale-confirmed intents.

    Continues the same owner-tapped intent. Never sends a second -mkt entry.
    """
    if assist_execute_mode() == "off":
        return {"ok": True, "skipped": "execute_off"}
    claimed = 0
    started = time.monotonic()
    for intent in list_recoverable_exec_intents(conn):
        if time.monotonic() - started >= RECOVER_PASS_BUDGET_S:
            break
        intent_id = str(intent["id"])
        if not row_in_scope(conn, kind="exec_intent", row_id=intent_id):
            logger.info("venue-window skip recovery intent_id=%s", intent_id)
            continue
        created_at = int(intent.get("created_at_ms") or 0)
        try:
            token = claim_exec_intent_for_recovery(
                conn,
                intent_id,
                now_ms_value=now_ms_value,
                stale_after_ms=RECOVER_STALE_MS,
                lease_ms=RECOVER_LEASE_MS,
            )
        except sqlite3.OperationalError as exc:
            if _is_sqlite_busy(exc):
                logger.warning("recover claim busy intent_id=%s", intent_id)
                continue
            raise
        if token is None:
            continue
        claimed += 1
        leased = cast(BinanceTradeClient, _LeasedTrade(trade, conn, intent_id, token))
        kind = str(intent.get("kind") or "")
        try:
            if created_at > 0 and (now_ms_value - created_at) > RECOVER_MAX_AGE_MS:
                _recover_aged_readonly(conn, leased, intent, send=send)
                continue
            if kind == "entry":
                _recover_entry_intent(conn, leased, intent, now_ms_value=now_ms_value, send=send, sleep=sleep)
            elif kind == "move_stop":
                _recover_move_stop_intent(conn, leased, intent, now_ms_value=now_ms_value, send=send)
            elif kind == "exit":
                _recover_exit_intent(conn, leased, intent, now_ms_value=now_ms_value, send=send, sleep=sleep)
            elif kind == "reduce":
                _recover_reduce_intent(
                    conn, leased, intent, now_ms_value=now_ms_value, send=send, sleep=sleep
                )
            else:
                logger.error("recover: no handler for kind=%s intent_id=%s", kind, intent_id)
                _recovery_notify(
                    send,
                    conn,
                    intent_id,
                    status="failed",
                    text=f"ไม่รองรับการกู้คืน kind={kind}",
                    expect_status="recovering",
                )
        except _LeaseLost:
            logger.warning("recover lease lost intent_id=%s", intent_id)
            continue
        except sqlite3.OperationalError as exc:
            if _is_sqlite_busy(exc):
                logger.warning("recover busy intent_id=%s", intent_id)
                continue
            raise
        except Exception:  # noqa: BLE001
            logger.exception("exec recovery failed intent_id=%s", intent_id)
    return {"ok": True, "claimed": claimed}
