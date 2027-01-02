"""Read-only futures position watch: no-stop, trail, and exit advice."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from jarvise_analyze.engine import ATR_STOP_MULT
from jarvise_assist import ASSIST_TIMEFRAME
from jarvise_assist.execute import (
    MOVE_STOP_TTL_MS,
    OWNER_CLOSING_ORDER_NOTE,
    PREVIEW_TTL_MS,
    RECOVER_MAX_AGE_MS,
    _format_owner_order_line,
    _move_stop_buffer_ok,
    _owner_closing_orders,
    assist_cancel_owner_enabled,
    assist_execute_mode,
    build_trade_client,
    cancel_jv_orders_for_symbol,
    cancel_owner_reducing_orders_for_symbol,
)
from jarvise_assist.exit_log import (
    ENTRY_MATCH_MS,
    log_card,
    note_atr_at_entry,
    note_early_exit_ignores,
    note_exchange_stop,
    record_response,
    sweep_expired_move_ignores,
)
from jarvise_assist.futures import (
    BinanceFuturesClient,
    FuturesKeyUnsafeError,
    FuturesPermissionError,
    FuturesPosition,
    build_futures_client,
    find_protective_stop,
    protective_stop_coverage,
    protective_stop_covered_qty,
)
from jarvise_assist.journal import journal_on_close
from jarvise_assist.keyboard import exit_confirm_keyboard, move_stop_keyboard, progress_keyboard
from jarvise_assist.main_universe import (
    covers_main_watch,
    main_universe_unavailable,
    main_watch_unknown,
)
from jarvise_assist.messages import (
    _fmt_price_tick,
    _lock_at_stop,
    approx_r_after_fees,
    format_exit_advice,
    format_move_stop_advice,
    format_no_stop_warning,
    format_partial_stop_warning,
    format_progress_alert,
    stop_gap_r,
)
from jarvise_assist.pause import evaluate_day_loss_pause, evaluate_pause, maybe_auto_resume
from jarvise_assist.quick import sync_quick_trades
from jarvise_assist.quick_live.main_sweep import (
    QuickSweepReadError,
    quick_sweep_exempt_ids,
    quick_sweep_exemption_on,
)
from jarvise_assist.quick_tags import quick_symbols
from jarvise_assist.real_trades import refresh_incomplete_income
from jarvise_assist.signals import (
    _alert_key_unsafe,
    _alert_permission,
    _handle_futures_down,
    _handle_futures_ok,
    _strip_secrets,
    is_night_hold,
)
from jarvise_assist.sizing import analysis_is_fresh
from jarvise_assist.store import (
    advice_already_sent,
    ensure_settings,
    find_linkable_signal,
    get_watch_position,
    insert_exec_intent,
    insert_exec_log,
    insert_watch_advice,
    latest_no_stop_reason,
    list_held_watch_advice,
    mark_signal_taken,
    mark_watch_advice_dropped,
    mark_watch_advice_sent,
    mark_watch_positions_closed,
    now_ms,
    reset_watch_position,
    set_exec_intent_message_id,
    set_watch_no_stop_latched,
    symbol_has_in_flight_exec,
    upsert_watch_position,
)
from jarvise_assist.trail_advice import (
    ONE_H_MS,
    candle_extremes_after_entry,
    current_trail_advice,
    entry_bar_15m_label,
    loss_side_risk,
    post_entry_extremes,
    trail_candles_since_ms,
    uses_legacy_main_trail,
)
from jarvise_assist.venue_window import row_in_scope, watch_row_id
from jarvise_ingest.db import load_candles_in_range, load_latest_analysis
from jarvise_notify.telegram import send_message

logger = logging.getLogger(__name__)

FOUR_H_MS = 4 * 3_600_000
MOVE_STOP_REFRESH_MS = FOUR_H_MS
PROGRESS_R_LEVELS = (Decimal("0.5"), Decimal("1"), Decimal("1.5"))
SendFn = Callable[..., Any]


def _default_send(text: str, *, reply_markup: dict[str, Any] | None = None) -> int | None:
    """Telegram send that keeps inline buttons (exit / move-stop).

    Returns ``message_id`` on success so watch cards can persist it. Callers that
    only check truthiness still treat a positive id as sent and ``None`` as fail.
    """
    return send_message(text, reply_markup=reply_markup)


def _watch_leftover_notice(
    *,
    symbol: str,
    cancelled: list[str],
    already_gone: list[str],
    leftover_orders: list[dict[str, Any]],
    failed_ids: list[str],
    jv_cancelled: list[str] | None = None,
    read_failed: bool = False,
    jv_failed: bool = False,
) -> str | None:
    """Itemised leftover-cancel notice. None when nothing happened."""
    jv = jv_cancelled or []
    if not (cancelled or already_gone or leftover_orders or failed_ids or jv or read_failed or jv_failed):
        return None
    lines = [f"🧹 หลังปิด {symbol.upper()}"]
    if jv or cancelled or already_gone:
        bits: list[str] = []
        if jv:
            bits.append(f"jv- ยกเลิก {', '.join(jv)}")
        if cancelled:
            bits.append(f"ยกเลิก {', '.join(cancelled)}")
        if already_gone:
            bits.append(f"หายไปแล้ว {', '.join(already_gone)}")
        lines.append(" · ".join(bits))
    if read_failed:
        lines.append("อ่านคำสั่งค้างไม่ได้ — ตรวจในแอป")
    if jv_failed:
        lines.append("⚠️ ยกเลิก jv- ไม่สำเร็จ — ลบในแอป")
    if failed_ids:
        lines.append(f"⚠️ ยกเลิกไม่สำเร็จ {', '.join(failed_ids)} — ลบในแอป")
    if leftover_orders:
        lines.append(f"คำสั่งที่ยังค้างบน {symbol.upper()}:")
        for order in leftover_orders:
            lines.append(_format_owner_order_line(order, tick=None, note=OWNER_CLOSING_ORDER_NOTE))
    return "\n".join(lines)


def _cleanup_flat_symbol_leftovers(
    conn: Any,
    trade: Any,
    *,
    symbol: str,
    side: str | None,
    position_side: str,
    anchor_ms: int | None,
    also_cancel_jv: bool,
    send: SendFn,
) -> dict[str, Any]:
    """One-shot leftover cleanup on a watch/Quick close tick. Never raises."""
    out: dict[str, Any] = {"symbol": symbol, "skipped": False}
    try:
        if symbol_has_in_flight_exec(conn, symbol):
            out["skipped"] = True
            out["reason"] = "in_flight"
            return out
        jv_ids: list[str] = []
        read_failed = False
        jv_failed = False
        if also_cancel_jv:
            # Flat check before jv- DELETE (Quick closes come from fills, not
            # this tick's open_keys). quick_sweep exempt ids are read after the list.
            try:
                still_open = trade.position_risk(symbol=symbol)
            except Exception:  # noqa: BLE001 — never treat a failed read as flat
                logger.exception("watch jv- flat check failed for %s", symbol)
                read_failed = True
                still_open = None
            if still_open is None:
                pass  # read failed — skip jv-
            elif still_open:
                logger.info("watch jv- skip %s: position still open", symbol)
            else:
                # Exempt ids are read after the exchange list, inside the cancel helper.
                def _load_flat() -> frozenset[str]:
                    try:
                        return quick_sweep_exempt_ids(conn, symbol=symbol)
                    except QuickSweepReadError as exc:
                        logger.warning("watch jv- cancel failed for %s: %s", symbol, exc.cause_type)
                        raise

                try:
                    active = quick_sweep_exemption_on(conn)
                except QuickSweepReadError as exc:
                    logger.warning("watch jv- cancel failed for %s: %s", symbol, exc.cause_type)
                    jv_ids = []
                    jv_failed = True
                else:
                    try:
                        if active:
                            jv_ids, jv_ok = cancel_jv_orders_for_symbol(
                                trade, symbol, skip_client_ids=_load_flat
                            )
                        else:
                            jv_ids, jv_ok = cancel_jv_orders_for_symbol(trade, symbol)
                        if not jv_ok:
                            jv_failed = True
                    except Exception:  # noqa: BLE001
                        logger.exception("watch jv- cancel failed for %s", symbol)
                        jv_ids = []
                        jv_failed = True
        owner_cancelled: list[str] = []
        already_gone: list[str] = []
        leftover: list[dict[str, Any]] = []
        failed: list[str] = []
        if assist_cancel_owner_enabled() and side and anchor_ms is not None:
            try:
                owner = cancel_owner_reducing_orders_for_symbol(
                    trade,
                    symbol=symbol,
                    side=side,
                    position_side=position_side,
                    anchor_ms=int(anchor_ms),
                )
                owner_cancelled = list(owner.cancelled)
                already_gone = list(owner.already_gone)
                leftover = list(owner.leftover_orders)
                failed = list(owner.failed_ids)
                if owner.read_failed:
                    read_failed = True
            except Exception:  # noqa: BLE001
                logger.exception("watch owner cancel failed for %s", symbol)
                failed = ["owner_cancel"]
                read_failed = True
        elif assist_cancel_owner_enabled() and (not side or anchor_ms is None):
            try:
                orders = [
                    *trade.open_orders(symbol=symbol, strict=True),
                    *trade.open_algo_orders(symbol=symbol, strict=True),
                ]
                if side:
                    leftover = _owner_closing_orders(
                        orders, symbol=symbol, position_side=position_side, trade_side=side
                    )
                else:
                    leftover = [
                        o
                        for o in orders
                        if not str(o.get("clientAlgoId") or o.get("clientOrderId") or "").startswith("jv-")
                    ]
            except Exception:  # noqa: BLE001
                logger.exception("watch leftover list failed for %s", symbol)
                read_failed = True
        notice = _watch_leftover_notice(
            symbol=symbol,
            cancelled=owner_cancelled,
            already_gone=already_gone,
            leftover_orders=leftover,
            failed_ids=failed,
            jv_cancelled=jv_ids if also_cancel_jv else None,
            read_failed=read_failed,
            jv_failed=jv_failed,
        )
        if notice is not None:
            try:
                send(notice)
            except Exception:  # noqa: BLE001
                logger.exception("watch leftover notice failed for %s", symbol)
            out["notice"] = True
        out["jv_cancelled"] = jv_ids
        out["owner_cancelled"] = owner_cancelled
        out["read_failed"] = read_failed
        out["jv_failed"] = jv_failed
        return out
    except Exception:  # noqa: BLE001 — must not raise out of run_assist_watch
        logger.exception("watch leftover cleanup failed for %s", symbol)
        out["error"] = True
        if not out.get("notice"):
            warn = _watch_leftover_notice(
                symbol=symbol,
                cancelled=[],
                already_gone=[],
                leftover_orders=[],
                failed_ids=[],
                read_failed=True,
            )
            if warn is not None:
                try:
                    send(warn)
                    out["notice"] = True
                except Exception:  # noqa: BLE001
                    logger.exception("watch leftover error notice failed for %s", symbol)
        return out


def _log_decision(**fields: Any) -> None:
    """One JSON observability line per universe position (or watch_only when off)."""
    logger.info("assist_watch_decision %s", json.dumps(fields, sort_keys=True, default=str))


def _emit_status_to_decision(status: str) -> str:
    if status == "skipped":
        return "skipped_dedupe"
    if status == "failed":
        return "send_failed"
    return status


def _threshold_price(*, side: str, entry: Decimal, risk: Decimal, milestone: str) -> float | None:
    if risk <= 0:
        return None
    r_mult = Decimal("1") if milestone == "trail" else Decimal("0.5")
    if side == "long":
        return float(entry + r_mult * risk)
    return float(entry - r_mult * risk)


def _newest_move_stop_card_for_level(
    conn: Any,
    *,
    symbol: str,
    level: Decimal,
    since_ms: int | None,
) -> tuple[str, int, int] | None:
    """Newest move-stop intent for this level: status, created_at_ms, expires_at_ms."""
    sql = """
        SELECT expires_at_ms, status, preview_json, created_at_ms
        FROM assist_exec_intent
        WHERE kind='move_stop' AND symbol=?
    """
    params: list[Any] = [symbol.upper()]
    if since_ms is not None:
        sql += " AND created_at_ms >= ?"
        params.append(int(since_ms))
    sql += " ORDER BY created_at_ms DESC LIMIT 8"
    rows = conn.execute(sql, params).fetchall()
    for row in rows:
        preview_raw = row[2] if not hasattr(row, "keys") else row["preview_json"]
        expires = int(row[0] if not hasattr(row, "keys") else row["expires_at_ms"])
        status = str(row[1] if not hasattr(row, "keys") else row["status"])
        created = int(row[3] if not hasattr(row, "keys") else row["created_at_ms"])
        try:
            preview = json.loads(str(preview_raw or "{}"))
        except Exception:  # noqa: BLE001
            preview = {}
        try:
            stop = Decimal(str(preview.get("stop")))
        except Exception:  # noqa: BLE001
            continue
        if stop == level:
            return status, created, expires
    return None


def _move_stop_card_expired(
    conn: Any,
    *,
    symbol: str,
    level: Decimal,
    since_ms: int | None,
    now_ms: int,
) -> bool:
    """True when the last card for this level is past TTL and the stop has not moved."""
    card = _newest_move_stop_card_for_level(conn, symbol=symbol, level=level, since_ms=since_ms)
    if card is None:
        return False
    matched_status, _created, matched_expiry = card
    if matched_status in {"preview"} and int(now_ms) < matched_expiry:
        return False
    if matched_status in {"preview", "expired"} and int(now_ms) >= matched_expiry:
        return True
    if matched_status == "expired":
        return True
    return False


def _move_stop_repeat_allowed(
    conn: Any,
    *,
    symbol: str,
    side: str,
    level: Decimal,
    since_ms: int | None,
    now_ms: int,
    mark: Decimal,
    tick: Decimal,
) -> bool:
    """True when an expired same-level card may be offered again.

    A late tap (intent status expired) skips the refresh wait. An untapped
    preview waits MOVE_STOP_REFRESH_MS from the newest card. Both paths still
    require the tap-path mark buffer.
    """
    if not _move_stop_card_expired(conn, symbol=symbol, level=level, since_ms=since_ms, now_ms=now_ms):
        return False
    if not _move_stop_buffer_ok(side=side, mark=mark, new_stop=level, tick=tick):
        return False
    card = _newest_move_stop_card_for_level(conn, symbol=symbol, level=level, since_ms=since_ms)
    if card is None:
        return False
    status, created_at_ms, _expires = card
    if status == "expired":
        return True
    return int(now_ms) - int(created_at_ms) >= MOVE_STOP_REFRESH_MS


def _move_stop_level_declined(
    conn: Any,
    *,
    symbol: str,
    level: Decimal,
    since_ms: int | None,
) -> bool:
    """True when the owner declined this same move-stop level for the position."""
    sql = """
        SELECT status, preview_json
        FROM assist_exec_intent
        WHERE kind='move_stop' AND symbol=?
    """
    params: list[Any] = [symbol.upper()]
    if since_ms is not None:
        sql += " AND created_at_ms >= ?"
        params.append(int(since_ms))
    sql += " ORDER BY created_at_ms DESC LIMIT 8"
    rows = conn.execute(sql, params).fetchall()
    for row in rows:
        preview_raw = row[1] if not hasattr(row, "keys") else row["preview_json"]
        status = str(row[0] if not hasattr(row, "keys") else row["status"])
        try:
            preview = json.loads(str(preview_raw or "{}"))
        except Exception:  # noqa: BLE001
            preview = {}
        try:
            stop = Decimal(str(preview.get("stop")))
        except Exception:  # noqa: BLE001
            continue
        if stop == level:
            return status == "declined"
    return False


def _last_closed_bar_ts(candles: list[dict[str, Any]], *, now_ms: int) -> int | None:
    last: int | None = None
    for row in candles:
        ts = int(row["timestamp"])
        if ts + ONE_H_MS <= int(now_ms):
            last = ts if last is None else max(last, ts)
    return last


# Re-export for callers/tests that imported from watch.
__all__ = (
    "ONE_H_MS",
    "approx_r_multiple",
    "candle_extremes_after_entry",
    "current_trail_advice",
    "flush_held_watch_advice",
    "initial_atr_stop",
    "loss_side_risk",
    "run_assist_watch",
)


def approx_r_multiple(
    *,
    side: str,
    entry: Decimal,
    initial_stop: Decimal,
    mark: Decimal,
) -> Decimal:
    risk = loss_side_risk(side=side, entry=entry, stop=initial_stop)
    if risk <= 0:
        return Decimal("0")
    if side == "long":
        return (mark - entry) / risk
    return (entry - mark) / risk


def initial_atr_stop(*, side: str, entry: Decimal, atr: Decimal) -> Decimal:
    dist = Decimal(str(ATR_STOP_MULT)) * atr
    if side == "long":
        return entry - dist
    return entry + dist


def _telegram_mid(result: Any) -> int | None:
    """Telegram sendMessage returns message_id; tests often return True."""
    return result if type(result) is int else None


def _emit_advice(
    conn: Any,
    *,
    symbol: str,
    position_side: str,
    kind: str,
    reason: str | None,
    level: float | None,
    approx_r: float | None,
    text: str,
    night: bool,
    now_ms: int,
    send: SendFn,
    hold_ok: bool,
    since_ms: int | None = None,
    reply_markup: dict[str, Any] | None = None,
    intent_ids: tuple[str, ...] = (),
    allow_repeat: bool = False,
) -> str:
    """Send or hold; return status sent/held/skipped."""
    if not allow_repeat and advice_already_sent(
        conn,
        symbol=symbol,
        position_side=position_side,
        kind=kind,
        reason=reason,
        level=level,
        since_ms=since_ms,
    ):
        return "skipped"
    if night and hold_ok:
        insert_watch_advice(
            conn,
            symbol=symbol,
            position_side=position_side,
            kind=kind,
            reason=reason,
            level=level,
            approx_r=approx_r,
            status="held",
            created_at_ms=now_ms,
        )
        return "held"
    sent_result: Any = None
    try:
        sent_result = send(text, reply_markup=reply_markup) if reply_markup is not None else send(text)
        sent_ok = bool(sent_result)
    except TypeError:
        if reply_markup is not None:
            logger.warning(
                "assist watch: send() rejected reply_markup; %s %s sent without buttons", symbol, kind
            )
        sent_result = send(text)
        sent_ok = bool(sent_result)
    if sent_ok:
        mid = _telegram_mid(sent_result)
        if mid is not None:
            for intent_id in intent_ids:
                set_exec_intent_message_id(conn, intent_id, mid)
        insert_watch_advice(
            conn,
            symbol=symbol,
            position_side=position_side,
            kind=kind,
            reason=reason,
            level=level,
            approx_r=approx_r,
            status="sent",
            created_at_ms=now_ms,
            sent_at_ms=now_ms,
        )
        return "sent"
    if hold_ok:
        # Soft-fail: hold move/exit for morning retry.
        insert_watch_advice(
            conn,
            symbol=symbol,
            position_side=position_side,
            kind=kind,
            reason=reason,
            level=level,
            approx_r=approx_r,
            status="held",
            created_at_ms=now_ms,
        )
        return "held"
    # no_stop: do not latch or store on failed send; retry next poll.
    return "failed"


def _entry_shifted(existing: dict[str, Any], pos: FuturesPosition) -> bool:
    """True when Binance entryPrice moved more than 0.05% (add or reopen)."""
    raw = existing.get("entry")
    if raw is None:
        return False
    stored = Decimal(str(raw))
    if stored <= 0:
        return False
    return abs(pos.entry_price - stored) / stored > Decimal("0.0005")


def _ensure_watch_row(
    conn: Any,
    pos: FuturesPosition,
    *,
    now_ms: int,
    in_universe: bool,
) -> dict[str, Any]:
    existing = get_watch_position(conn, pos.symbol, pos.position_side)
    if existing is not None and (
        existing.get("closed_at_ms") is not None or str(existing.get("side") or "") != pos.side
    ):
        # Closed row or side flip: never reuse the old stop, entry time, signal
        # link or no-stop latch. Same-side open entry shift (>0.05%) is an add —
        # keep initial_stop / R anchor and only refresh entry/qty below.
        reset_watch_position(conn, pos.symbol, pos.position_side)
        existing = None
    entry_time = pos.update_time_ms
    if entry_time is None:
        entry_time = int(existing["entry_time_ms"]) if existing and existing.get("entry_time_ms") else now_ms
    row = {
        "symbol": pos.symbol,
        "position_side": pos.position_side,
        "side": pos.side,
        "entry": float(pos.entry_price),
        "qty": float(pos.qty),
        "in_universe": 1 if in_universe else 0,
        "signal_id": existing.get("signal_id") if existing else None,
        "initial_stop": existing.get("initial_stop") if existing else None,
        "initial_stop_source": existing.get("initial_stop_source") if existing else None,
        "entry_time_ms": int(existing["entry_time_ms"])
        if existing and existing.get("entry_time_ms")
        else entry_time,
        "no_stop_latched": int(existing["no_stop_latched"]) if existing else 0,
        "last_seen_ms": int(now_ms),
        "closed_at_ms": None,
    }
    upsert_watch_position(conn, row)
    stored = get_watch_position(conn, pos.symbol, pos.position_side)
    assert stored is not None
    return stored


def _latest_atr(conn: Any, symbol: str, now_ms: int) -> Decimal | None:
    """Newest stored ATR on the assist timeframe, including a non-positive value.

    The loop stops at the newest non-null ``atr_14``. A zero does not walk back
    to an older bar. The caller still refuses to freeze a stop when it is <= 0.
    """
    since = int(now_ms) - 30 * 24 * 3_600_000
    candles = load_candles_in_range(conn, symbol, ASSIST_TIMEFRAME, since_ms=since, until_ms=int(now_ms))
    for row in reversed(candles):
        if row.get("atr_14") is not None:
            return Decimal(str(row["atr_14"]))
    return None


def _link_or_freeze_stop(
    conn: Any,
    pos: FuturesPosition,
    stored: dict[str, Any],
    *,
    now_ms: int,
) -> dict[str, Any]:
    # Snapshot ATR once, only for an entry still inside the match window.
    # A position already open at deploy stays NULL. Does not change the stop.
    if stored.get("atr_at_entry") is None:
        entry_ms = stored.get("entry_time_ms")
        fresh = entry_ms is not None and int(now_ms) - int(entry_ms) <= ENTRY_MATCH_MS
        if fresh:
            atr_snap = _latest_atr(conn, pos.symbol, now_ms)
            if atr_snap is not None and atr_snap > 0:
                note_atr_at_entry(conn, symbol=pos.symbol, position_side=pos.position_side, atr=atr_snap)
                stored["atr_at_entry"] = float(atr_snap)
    if stored.get("initial_stop") is not None:
        return stored
    linked = find_linkable_signal(conn, symbol=pos.symbol, side=pos.side, now_ms=now_ms)
    if linked is not None:
        mark_signal_taken(conn, str(linked["id"]))
        conn.execute(
            """
            UPDATE assist_watch_position
            SET signal_id=?, initial_stop=?, initial_stop_source='signal'
            WHERE symbol=? AND position_side=?
            """,
            (
                str(linked["id"]),
                float(linked["stop"]),
                pos.symbol,
                pos.position_side,
            ),
        )
        conn.commit()
        refreshed = get_watch_position(conn, pos.symbol, pos.position_side)
        assert refreshed is not None
        return refreshed

    atr = _latest_atr(conn, pos.symbol, now_ms)
    if atr is None or atr <= 0:
        return stored
    stop = initial_atr_stop(side=pos.side, entry=pos.entry_price, atr=atr)
    conn.execute(
        """
        UPDATE assist_watch_position
        SET initial_stop=?, initial_stop_source='atr'
        WHERE symbol=? AND position_side=?
        """,
        (float(stop), pos.symbol, pos.position_side),
    )
    conn.commit()
    refreshed = get_watch_position(conn, pos.symbol, pos.position_side)
    assert refreshed is not None
    return refreshed


def _exit_reason(
    conn: Any,
    *,
    symbol: str,
    side: str,
    entry: Decimal,
    initial_stop: Decimal,
    mark: Decimal,
    now_ms: int,
) -> str | None:
    analysis = load_latest_analysis(conn, symbol, ASSIST_TIMEFRAME)
    if not analysis_is_fresh(analysis, now_ms=now_ms):
        return None
    action = str((analysis or {}).get("action") or "").lower()
    if action == "flat":
        return "flat"
    if action in {"long", "short"} and action != side:
        return "opposite"
    return None


def _process_universe_position(
    conn: Any,
    client: BinanceFuturesClient,
    pos: FuturesPosition,
    *,
    orders: list[dict[str, Any]],
    night: bool,
    now_ms: int,
    send: SendFn,
    actions: list[dict[str, Any]],
    coverage_out: dict[str, str] | None = None,
    ticks_out: dict[str, Decimal] | None = None,
) -> None:
    stored = _ensure_watch_row(conn, pos, now_ms=now_ms, in_universe=True)
    stored = _link_or_freeze_stop(conn, pos, stored, now_ms=now_ms)
    initial_stop = stored.get("initial_stop")
    if initial_stop is None:
        actions.append({"symbol": pos.symbol, "action": "no_initial_stop"})
        _log_decision(
            symbol=pos.symbol,
            side=pos.side,
            entry_time_ms=stored.get("entry_time_ms"),
            milestone="none",
            best_extreme=None,
            last_closed_bar_ts=None,
            threshold_price=None,
            suggested=None,
            compare_stop=None,
            compare_source=None,
            mark=None,
            r_now=None,
            progress_sent=[],
            decision="no_initial_stop",
            reason="no_initial_stop",
        )
        return
    stop_dec = Decimal(str(initial_stop))
    since = int(stored["entry_time_ms"]) if stored.get("entry_time_ms") else None
    try:
        step = client.step_size(pos.symbol)
    except Exception:  # noqa: BLE001
        step = Decimal("0")
    try:
        tick = client.symbol_filters(pos.symbol).tick_size
        warn_tick: Decimal | None = tick
        if ticks_out is not None:
            ticks_out[pos.symbol] = tick
    except Exception:  # noqa: BLE001
        tick = Decimal("0.01")
        warn_tick = None
    coverage = protective_stop_coverage(
        orders,
        symbol=pos.symbol,
        position_side=pos.position_side,
        trade_side=pos.side,
        position_qty=pos.qty,
        step_size=step,
    )
    if coverage_out is not None:
        coverage_out[pos.symbol] = coverage
    protective = find_protective_stop(
        orders,
        symbol=pos.symbol,
        position_side=pos.position_side,
        trade_side=pos.side,
    )
    note_exchange_stop(
        conn,
        symbol=pos.symbol,
        position_side=pos.position_side,
        observed_at_ms=now_ms,
        stop_price=protective,
        position_qty=pos.qty,
        orders=orders,
        trade_side=pos.side,
    )
    if coverage in {"none", "partial"}:
        no_stop_reason = "partial" if coverage == "partial" else "missing"
        # One latch bit for both reasons: clear when coverage flips so the
        # other warning can fire once (partial → missing or the reverse).
        if stored.get("no_stop_latched"):
            prior = latest_no_stop_reason(conn, pos.symbol, pos.position_side)
            if prior is not None and prior != no_stop_reason:
                set_watch_no_stop_latched(conn, pos.symbol, pos.position_side, latched=False)
                stored["no_stop_latched"] = 0
        if not stored.get("no_stop_latched"):
            if coverage == "partial":
                covered = protective_stop_covered_qty(
                    orders,
                    symbol=pos.symbol,
                    position_side=pos.position_side,
                    trade_side=pos.side,
                )
                text = format_partial_stop_warning(
                    symbol=pos.symbol,
                    side=pos.side,
                    covered=covered,
                    position_qty=pos.qty,
                    stop=stop_dec,
                    tick=warn_tick,
                )
            else:
                text = format_no_stop_warning(
                    symbol=pos.symbol,
                    side=pos.side,
                    stop=stop_dec,
                    tick=warn_tick,
                )
            # Never hold no-stop overnight.
            status = _emit_advice(
                conn,
                symbol=pos.symbol,
                position_side=pos.position_side,
                kind="no_stop",
                reason=no_stop_reason,
                level=float(stop_dec),
                approx_r=None,
                text=text,
                night=False,
                now_ms=now_ms,
                send=send,
                hold_ok=False,
                since_ms=since,
            )
            if status == "sent":
                set_watch_no_stop_latched(conn, pos.symbol, pos.position_side, latched=True)
            actions.append(
                {
                    "symbol": pos.symbol,
                    "action": "no_stop",
                    "status": status,
                    "reason": no_stop_reason,
                }
            )
    elif stored.get("no_stop_latched"):
        set_watch_no_stop_latched(conn, pos.symbol, pos.position_side, latched=False)

    # Compare trail advice to the resting stop order, else the frozen initial stop.
    compare_stop = protective if protective is not None else stop_dec
    compare_source = "exchange" if protective is not None else "initial"

    mark = pos.mark_price if pos.mark_price > 0 else client.mark_price(pos.symbol)
    entry_time = int(stored.get("entry_time_ms") or now_ms)
    legacy_trail = uses_legacy_main_trail(entry_time)
    candles_1h = load_candles_in_range(
        conn,
        pos.symbol,
        "1h",
        since_ms=trail_candles_since_ms(entry_time_ms=entry_time, now_ms=int(now_ms)),
        until_ms=int(now_ms),
    )
    # Trail first so progress can offer a pending move-stop when advice was deduped.
    trail = current_trail_advice(
        side=pos.side,
        entry=pos.entry_price,
        initial_stop=stop_dec,
        candles_1h=candles_1h,
        entry_time_ms=entry_time,
        now_ms=now_ms,
        tick=tick,
        symbol=pos.symbol,
        current_stop=compare_stop,
    )
    pending_move = False
    move_deduped = False
    exit_active = False
    suggested_pending: Decimal | None = None
    source_pending: str | None = None
    if trail is not None:
        suggested_pending, source_pending = trail
        pending_move = (
            suggested_pending > compare_stop if pos.side == "long" else suggested_pending < compare_stop
        )
        if pending_move and since is not None:
            move_deduped = advice_already_sent(
                conn,
                symbol=pos.symbol,
                position_side=pos.position_side,
                kind="move_stop",
                reason=source_pending,
                level=float(suggested_pending),
                since_ms=since,
            )
            if suggested_pending is not None and _move_stop_level_declined(
                conn,
                symbol=pos.symbol,
                level=suggested_pending,
                since_ms=since,
            ):
                pending_move = False
                move_deduped = False
    if since is not None:
        exit_active = advice_already_sent(
            conn,
            symbol=pos.symbol,
            position_side=pos.position_side,
            kind="exit",
            since_ms=since,
        )
    progress_sent: list[float] = []
    if not night and since is not None:
        r_now = approx_r_multiple(side=pos.side, entry=pos.entry_price, initial_stop=stop_dec, mark=mark)
        pending = [
            level
            for level in PROGRESS_R_LEVELS
            if r_now >= level
            and not advice_already_sent(
                conn,
                symbol=pos.symbol,
                position_side=pos.position_side,
                kind="progress",
                reason=f"r{level}",
                level=float(level),
                since_ms=since,
            )
        ]
        if pending:
            top_level = pending[-1]
            stop_r = approx_r_multiple(
                side=pos.side, entry=pos.entry_price, initial_stop=stop_dec, mark=compare_stop
            )
            reply_markup = None
            move_expires: int | None = None
            pending_lock_r: Decimal | None = None
            pending_after_fees: Decimal | None = None
            pending_gap_r: Decimal | None = None
            if pending_move and suggested_pending is not None:
                _, pending_lock_r = _lock_at_stop(
                    side=pos.side,
                    qty=pos.qty,
                    entry=pos.entry_price,
                    initial_stop=stop_dec,
                    new_stop=suggested_pending,
                )
                pending_after_fees = approx_r_after_fees(
                    side=pos.side,
                    qty=pos.qty,
                    entry=pos.entry_price,
                    initial_stop=stop_dec,
                    new_stop=suggested_pending,
                )
                pending_gap_r = stop_gap_r(
                    side=pos.side,
                    entry=pos.entry_price,
                    initial_stop=stop_dec,
                    mark=mark,
                    new_stop=suggested_pending,
                )
            exit_id: str | None = None
            move_intent_id: str | None = None
            early_offer = False
            if assist_execute_mode() == "live":
                early_offer = not exit_active
                exit_id = insert_exec_intent(
                    conn,
                    kind="exit",
                    symbol=pos.symbol,
                    side=pos.side,
                    preview={
                        "qty": str(pos.qty),
                        "entry": str(pos.entry_price),
                        "source": "progress",
                        "level": str(top_level),
                        "early_close": not exit_active,
                    },
                    created_at_ms=now_ms,
                    expires_at_ms=now_ms + PREVIEW_TTL_MS,
                )
                if (
                    pending_move
                    and move_deduped
                    and suggested_pending is not None
                    and source_pending is not None
                ):
                    move_expires = now_ms + MOVE_STOP_TTL_MS
                    text = format_progress_alert(
                        symbol=pos.symbol,
                        side=pos.side,
                        level=top_level,
                        r_now=r_now,
                        mark=mark,
                        entry=pos.entry_price,
                        stop=compare_stop,
                        stop_r=stop_r,
                        tick=tick,
                        with_button=True,
                        pending_stop=suggested_pending,
                        pending_source=source_pending,
                        pending_lock_r=pending_lock_r,
                        pending_after_fees=pending_after_fees,
                        pending_gap_r=pending_gap_r,
                        move_button=True,
                        move_expires_at_ms=move_expires,
                        early_close=not exit_active,
                        legacy=legacy_trail,
                    )
                    move_intent_id = insert_exec_intent(
                        conn,
                        kind="move_stop",
                        symbol=pos.symbol,
                        side=pos.side,
                        preview={
                            "stop": str(suggested_pending),
                            "qty": str(pos.qty),
                            "advice_text": text,
                            "source": source_pending,
                            "tick": str(tick),
                            "via": "progress",
                            "level": str(top_level),
                            "exit_intent_id": exit_id,
                            "early_close": not exit_active,
                        },
                        created_at_ms=now_ms,
                        expires_at_ms=move_expires,
                    )
                    reply_markup = progress_keyboard(
                        exit_id,
                        move_intent_id=move_intent_id,
                        new_stop=_fmt_price_tick(suggested_pending, tick),
                        early=not exit_active,
                    )
                else:
                    text = format_progress_alert(
                        symbol=pos.symbol,
                        side=pos.side,
                        level=top_level,
                        r_now=r_now,
                        mark=mark,
                        entry=pos.entry_price,
                        stop=compare_stop,
                        stop_r=stop_r,
                        tick=tick,
                        with_button=True,
                        early_close=not exit_active,
                        legacy=legacy_trail,
                    )
                    reply_markup = progress_keyboard(exit_id, early=not exit_active)
            else:
                # off / testnet: text-only pending reminder, never intents or markup.
                text = format_progress_alert(
                    symbol=pos.symbol,
                    side=pos.side,
                    level=top_level,
                    r_now=r_now,
                    mark=mark,
                    entry=pos.entry_price,
                    stop=compare_stop,
                    stop_r=stop_r,
                    tick=tick,
                    with_button=False,
                    pending_stop=suggested_pending if pending_move else None,
                    pending_source=source_pending if pending_move else None,
                    pending_lock_r=pending_lock_r if pending_move else None,
                    pending_after_fees=pending_after_fees if pending_move else None,
                    pending_gap_r=pending_gap_r if pending_move else None,
                    move_button=False,
                    legacy=legacy_trail,
                )
            status = _emit_advice(
                conn,
                symbol=pos.symbol,
                position_side=pos.position_side,
                kind="progress",
                reason=f"r{top_level}",
                level=float(top_level),
                approx_r=float(r_now),
                text=text,
                night=False,
                now_ms=now_ms,
                send=send,
                hold_ok=False,
                since_ms=since,
                reply_markup=reply_markup,
                intent_ids=tuple(i for i in (exit_id, move_intent_id) if i),
            )
            if status == "sent":
                log_card(
                    conn,
                    symbol=pos.symbol,
                    position_side=pos.position_side,
                    side=pos.side,
                    kind="progress",
                    source=f"r{top_level}",
                    shown_at_ms=now_ms,
                    mark=mark,
                    entry=pos.entry_price,
                    initial_stop=stop_dec,
                    qty=pos.qty,
                    suggested_stop=suggested_pending if pending_move else None,
                    r_now=r_now,
                    exchange_stop=protective,
                    had_button=reply_markup is not None,
                    delivered=True,
                    intent_id=exit_id,
                    entry_time_ms=entry_time,
                    candles_1h=candles_1h,
                )
                if early_offer and exit_id is not None:
                    log_card(
                        conn,
                        symbol=pos.symbol,
                        position_side=pos.position_side,
                        side=pos.side,
                        kind="early_exit_offer",
                        source="progress",
                        shown_at_ms=now_ms,
                        mark=mark,
                        entry=pos.entry_price,
                        initial_stop=stop_dec,
                        qty=pos.qty,
                        r_now=r_now,
                        exchange_stop=protective,
                        had_button=True,
                        delivered=True,
                        intent_id=exit_id,
                        entry_time_ms=entry_time,
                        candles_1h=candles_1h,
                    )
                if move_intent_id is not None and suggested_pending is not None:
                    log_card(
                        conn,
                        symbol=pos.symbol,
                        position_side=pos.position_side,
                        side=pos.side,
                        kind="move_stop",
                        source=source_pending,
                        shown_at_ms=now_ms,
                        mark=mark,
                        entry=pos.entry_price,
                        initial_stop=stop_dec,
                        qty=pos.qty,
                        suggested_stop=suggested_pending,
                        r_now=r_now,
                        exchange_stop=protective,
                        had_button=True,
                        delivered=True,
                        intent_id=move_intent_id,
                        entry_time_ms=entry_time,
                        candles_1h=candles_1h,
                    )
                progress_sent = [float(level) for level in pending]
                for level in pending:
                    if level == top_level:
                        continue
                    insert_watch_advice(
                        conn,
                        symbol=pos.symbol,
                        position_side=pos.position_side,
                        kind="progress",
                        reason=f"r{level}",
                        level=float(level),
                        approx_r=float(r_now),
                        status="sent",
                        created_at_ms=now_ms,
                        sent_at_ms=now_ms,
                    )
            actions.append(
                {"symbol": pos.symbol, "action": "progress", "level": float(top_level), "status": status}
            )
    move_decision: str | None = None
    move_reason: str | None = None
    suggested_d: Decimal | None = None
    milestone = "none"
    if trail is not None:
        suggested_d, _source = trail
        milestone = str(_source)
        tighter = suggested_d > compare_stop if pos.side == "long" else suggested_d < compare_stop
        if tighter and _move_stop_level_declined(
            conn,
            symbol=pos.symbol,
            level=suggested_d,
            since_ms=since,
        ):
            tighter = False
            move_decision = "declined"
            move_reason = "declined"
        if tighter:
            expires_at = now_ms + MOVE_STOP_TTL_MS
            text = format_move_stop_advice(
                symbol=pos.symbol,
                side=pos.side,
                qty=pos.qty,
                old_stop=protective,
                new_stop=suggested_d,
                mark=mark,
                entry=pos.entry_price,
                initial_stop=stop_dec,
                expires_at_ms=expires_at,
                tick=tick,
                source=_source,
                legacy=legacy_trail,
            )
            move_markup = None
            intent_id: str | None = None
            already = advice_already_sent(
                conn,
                symbol=pos.symbol,
                position_side=pos.position_side,
                kind="move_stop",
                reason=_source,
                level=float(suggested_d),
                since_ms=since,
            )
            live_card = assist_execute_mode() == "live" and not night
            declined_level = _move_stop_level_declined(
                conn,
                symbol=pos.symbol,
                level=suggested_d,
                since_ms=since,
            )
            resend = (
                live_card
                and already
                and not declined_level
                and _move_stop_repeat_allowed(
                    conn,
                    symbol=pos.symbol,
                    side=pos.side,
                    level=suggested_d,
                    since_ms=since,
                    now_ms=now_ms,
                    mark=mark,
                    tick=tick,
                )
            )
            # Buttons/intents only in live daytime sends that will not dedupe-skip.
            if live_card and (not already or resend):
                intent_id = insert_exec_intent(
                    conn,
                    kind="move_stop",
                    symbol=pos.symbol,
                    side=pos.side,
                    preview={
                        "stop": str(suggested_d),
                        "qty": str(pos.qty),
                        "advice_text": text,
                        "source": _source,
                        "tick": str(tick),
                    },
                    created_at_ms=now_ms,
                    expires_at_ms=expires_at,
                )
                move_markup = move_stop_keyboard(intent_id, new_stop=_fmt_price_tick(suggested_d, tick))
            status = _emit_advice(
                conn,
                symbol=pos.symbol,
                position_side=pos.position_side,
                kind="move_stop",
                reason=_source,
                level=float(suggested_d),
                approx_r=None,
                text=text,
                night=night,
                now_ms=now_ms,
                send=send,
                hold_ok=True,
                since_ms=since,
                reply_markup=move_markup,
                intent_ids=(intent_id,) if intent_id else (),
                allow_repeat=resend,
            )
            if status in {"sent", "held"}:
                log_card(
                    conn,
                    symbol=pos.symbol,
                    position_side=pos.position_side,
                    side=pos.side,
                    kind="move_stop",
                    source=_source,
                    shown_at_ms=now_ms,
                    mark=mark,
                    entry=pos.entry_price,
                    initial_stop=stop_dec,
                    qty=pos.qty,
                    suggested_stop=suggested_d,
                    r_now=approx_r_multiple(
                        side=pos.side, entry=pos.entry_price, initial_stop=stop_dec, mark=mark
                    ),
                    exchange_stop=protective,
                    had_button=move_markup is not None,
                    delivered=status == "sent",
                    intent_id=intent_id,
                    entry_time_ms=entry_time,
                    candles_1h=candles_1h,
                )
            actions.append(
                {
                    "symbol": pos.symbol,
                    "action": "move_stop",
                    "level": float(suggested_d),
                    "status": status,
                }
            )
            move_decision = _emit_status_to_decision(status)
            move_reason = str(_source)
        elif move_decision != "declined":
            move_decision = "not_tighter"
            move_reason = "not_tighter"
    else:
        move_decision = "not_reached"
        move_reason = "not_reached"

    reason = _exit_reason(
        conn,
        symbol=pos.symbol,
        side=pos.side,
        entry=pos.entry_price,
        initial_stop=stop_dec,
        mark=mark,
        now_ms=now_ms,
    )
    if reason is not None:
        r_mult = approx_r_multiple(side=pos.side, entry=pos.entry_price, initial_stop=stop_dec, mark=mark)
        text = format_exit_advice(symbol=pos.symbol, side=pos.side, reason=reason, approx_r=r_mult)
        exit_markup = None
        exit_intent_id: str | None = None
        if (
            assist_execute_mode() == "live"
            and not night
            and not advice_already_sent(
                conn,
                symbol=pos.symbol,
                position_side=pos.position_side,
                kind="exit",
                reason=reason,
                level=None,
                since_ms=since,
            )
        ):
            exit_intent_id = insert_exec_intent(
                conn,
                kind="exit",
                symbol=pos.symbol,
                side=pos.side,
                preview={"qty": str(pos.qty), "entry": str(pos.entry_price)},
                created_at_ms=now_ms,
                expires_at_ms=now_ms + PREVIEW_TTL_MS,
            )
            exit_markup = exit_confirm_keyboard(exit_intent_id)
        status = _emit_advice(
            conn,
            symbol=pos.symbol,
            position_side=pos.position_side,
            kind="exit",
            reason=reason,
            level=None,
            approx_r=float(r_mult),
            text=text,
            night=night,
            now_ms=now_ms,
            send=send,
            hold_ok=True,
            since_ms=since,
            reply_markup=exit_markup,
            intent_ids=(exit_intent_id,) if exit_intent_id else (),
        )
        if status in {"sent", "held"}:
            log_card(
                conn,
                symbol=pos.symbol,
                position_side=pos.position_side,
                side=pos.side,
                kind="exit",
                source=reason,
                shown_at_ms=now_ms,
                mark=mark,
                entry=pos.entry_price,
                initial_stop=stop_dec,
                qty=pos.qty,
                r_now=r_mult,
                exchange_stop=protective,
                had_button=exit_markup is not None,
                delivered=status == "sent",
                intent_id=exit_intent_id,
                entry_time_ms=entry_time,
                candles_1h=candles_1h,
            )
        actions.append({"symbol": pos.symbol, "action": "exit", "reason": reason, "status": status})

    best_low, best_high = post_entry_extremes(
        candles_1h,
        symbol=pos.symbol,
        entry_time_ms=entry_time,
        now_ms=now_ms,
    )
    best_extreme = best_high if pos.side == "long" else best_low
    risk = loss_side_risk(side=pos.side, entry=pos.entry_price, stop=stop_dec)
    r_now_val = approx_r_multiple(side=pos.side, entry=pos.entry_price, initial_stop=stop_dec, mark=mark)
    _log_decision(
        symbol=pos.symbol,
        side=pos.side,
        entry_time_ms=entry_time,
        milestone=milestone,
        best_extreme=best_extreme,
        last_closed_bar_ts=_last_closed_bar_ts(candles_1h, now_ms=now_ms),
        threshold_price=_threshold_price(
            side=pos.side, entry=pos.entry_price, risk=risk, milestone=milestone
        ),
        suggested=float(suggested_d) if suggested_d is not None else None,
        compare_stop=float(compare_stop),
        compare_source=compare_source,
        mark=float(mark),
        r_now=float(r_now_val),
        progress_sent=progress_sent,
        decision=move_decision,
        reason=move_reason,
        entry_bar_15m=entry_bar_15m_label(symbol=pos.symbol, entry_time_ms=entry_time, now_ms=now_ms),
    )


def flush_held_watch_advice(
    conn: Any,
    *,
    futures: BinanceFuturesClient,
    now_ms_value: int,
    send: SendFn,
) -> dict[str, Any]:
    """Morning re-check: drop stale held move/exit, send what still applies."""
    held = list_held_watch_advice(conn)
    if not held:
        return {"sent": [], "dropped": []}
    quick = quick_symbols(conn)
    positions = {(p.symbol, p.position_side): p for p in futures.position_risk()}
    try:
        orders = futures.all_open_orders()
    except AttributeError:
        orders = [*futures.open_orders(), *futures.open_algo_orders()]
    sent: list[str] = []
    dropped: list[str] = []
    for row in held:
        if str(row["symbol"]).upper() in quick:
            mark_watch_advice_dropped(conn, str(row["id"]))
            dropped.append(str(row["id"]))
            continue
        key = (str(row["symbol"]).upper(), str(row["position_side"]).upper())
        pos = positions.get(key)
        kind = str(row["kind"])
        if pos is None:
            mark_watch_advice_dropped(conn, str(row["id"]))
            dropped.append(str(row["id"]))
            continue
        if kind == "no_stop":
            # Should not be held; drop leftovers.
            mark_watch_advice_dropped(conn, str(row["id"]))
            dropped.append(str(row["id"]))
            continue
        stored = get_watch_position(conn, pos.symbol, pos.position_side)
        if stored is None or stored.get("initial_stop") is None:
            mark_watch_advice_dropped(conn, str(row["id"]))
            dropped.append(str(row["id"]))
            continue
        stop_dec = Decimal(str(stored["initial_stop"]))
        mark = pos.mark_price if pos.mark_price > 0 else futures.mark_price(pos.symbol)
        if kind == "exit":
            reason = _exit_reason(
                conn,
                symbol=pos.symbol,
                side=pos.side,
                entry=pos.entry_price,
                initial_stop=stop_dec,
                mark=mark,
                now_ms=now_ms_value,
            )
            if reason is None or reason != str(row.get("reason") or ""):
                mark_watch_advice_dropped(conn, str(row["id"]))
                dropped.append(str(row["id"]))
                continue
            r_mult = approx_r_multiple(side=pos.side, entry=pos.entry_price, initial_stop=stop_dec, mark=mark)
            text = format_exit_advice(symbol=pos.symbol, side=pos.side, reason=reason, approx_r=r_mult)
            exit_markup = None
            intent_id: str | None = None
            if assist_execute_mode() == "live":
                # Intent from the current position (not the held row); xx: matches qty+entry.
                intent_id = insert_exec_intent(
                    conn,
                    kind="exit",
                    symbol=pos.symbol,
                    side=pos.side,
                    preview={"qty": str(pos.qty), "entry": str(pos.entry_price)},
                    created_at_ms=now_ms_value,
                    expires_at_ms=now_ms_value + PREVIEW_TTL_MS,
                )
                exit_markup = exit_confirm_keyboard(intent_id)
            sent_result = send(text, reply_markup=exit_markup) if exit_markup is not None else send(text)
            sent_ok = bool(sent_result)
            if sent_ok:
                mark_watch_advice_sent(conn, str(row["id"]), sent_at_ms=now_ms_value)
                sent.append(str(row["id"]))
                if intent_id is not None:
                    mid = _telegram_mid(sent_result)
                    if mid is not None:
                        set_exec_intent_message_id(conn, intent_id, mid)
                log_card(
                    conn,
                    symbol=pos.symbol,
                    position_side=pos.position_side,
                    side=pos.side,
                    kind="exit",
                    source=reason,
                    shown_at_ms=now_ms_value,
                    mark=mark,
                    entry=pos.entry_price,
                    initial_stop=stop_dec,
                    qty=pos.qty,
                    r_now=r_mult,
                    had_button=exit_markup is not None,
                    delivered=True,
                    intent_id=intent_id if exit_markup is not None else None,
                    entry_time_ms=int(stored["entry_time_ms"]) if stored.get("entry_time_ms") else None,
                    entry_bar=False,
                )
            continue
        if kind == "move_stop":
            protective = find_protective_stop(
                orders,
                symbol=pos.symbol,
                position_side=pos.position_side,
                trade_side=pos.side,
            )
            level = row.get("level")
            if level is None:
                mark_watch_advice_dropped(conn, str(row["id"]))
                dropped.append(str(row["id"]))
                continue
            compare_stop = protective if protective is not None else stop_dec
            suggested = Decimal(str(level))
            still_tighter = suggested > compare_stop if pos.side == "long" else suggested < compare_stop
            if not still_tighter:
                mark_watch_advice_dropped(conn, str(row["id"]))
                dropped.append(str(row["id"]))
                continue
            try:
                tick = futures.symbol_filters(pos.symbol).tick_size
            except Exception:  # noqa: BLE001
                tick = Decimal("0.01")
            text = format_move_stop_advice(
                symbol=pos.symbol,
                side=pos.side,
                qty=pos.qty,
                old_stop=protective,
                new_stop=suggested,
                mark=mark,
                entry=pos.entry_price,
                initial_stop=stop_dec,
                expires_at_ms=now_ms_value + MOVE_STOP_TTL_MS,
                tick=tick,
                source=str(row.get("reason") or "") or None,
                with_button=False,
                legacy=uses_legacy_main_trail(
                    int(stored["entry_time_ms"]) if stored.get("entry_time_ms") else now_ms_value
                ),
            )
            if send(text):
                mark_watch_advice_sent(conn, str(row["id"]), sent_at_ms=now_ms_value)
                sent.append(str(row["id"]))
                # No 🛡 button on the 08:20 card. Record that the stop was left for the app.
                card_id = log_card(
                    conn,
                    symbol=pos.symbol,
                    position_side=pos.position_side,
                    side=pos.side,
                    kind="morning_move",
                    source=str(row.get("reason") or "") or None,
                    shown_at_ms=now_ms_value,
                    mark=mark,
                    entry=pos.entry_price,
                    initial_stop=stop_dec,
                    qty=pos.qty,
                    suggested_stop=suggested,
                    r_now=approx_r_multiple(
                        side=pos.side, entry=pos.entry_price, initial_stop=stop_dec, mark=mark
                    ),
                    exchange_stop=protective,
                    had_button=False,
                    delivered=True,
                    advice_id=str(row["id"]),
                    entry_time_ms=int(stored["entry_time_ms"]) if stored.get("entry_time_ms") else None,
                    entry_bar=False,
                )
                # The stop was not moved. Latency stays NULL: this is not a tap.
                record_response(
                    conn,
                    symbol=pos.symbol,
                    kind="move_stop",
                    action="manual",
                    action_at_ms=now_ms_value,
                    card_id=card_id,
                )
    return {"sent": sent, "dropped": dropped}


# assist_exec_log step marking that intent-scoped jv- leftover cleanup ran.
# SCHEMA_VERSION 39 — no new table/column; derive pending from closed trades
# lacking this step.
QUICK_JV_CLEANUP_STEP = "quick_jv_cleanup"


def _pending_exec_linked_quick_cleanup(conn: Any, *, now_ms_value: int) -> list[dict[str, Any]]:
    """Closed exec-linked Quick trades whose jv- cleanup has not been marked yet.

    Bound by RECOVER_MAX_AGE_MS from closed_at_ms so retries are not unbounded.
    """
    rows = conn.execute(
        """
        SELECT t.symbol AS symbol,
               t.closed_at_ms AS closed_at_ms,
               t.id AS trade_id,
               r.exec_intent_id AS exec_intent_id,
               r.id AS registration_id
        FROM assist_quick_trade t
        JOIN assist_quick_registration r ON r.id = t.registration_id
        WHERE t.status = 'closed'
          AND r.exec_intent_id IS NOT NULL
          AND TRIM(r.exec_intent_id) != ''
          AND NOT EXISTS (
            SELECT 1 FROM assist_exec_log
            WHERE intent_id = r.exec_intent_id AND step = ?
          )
        """,
        (QUICK_JV_CLEANUP_STEP,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        closed_raw = row["closed_at_ms"] if hasattr(row, "keys") else row[1]
        try:
            closed_at = int(closed_raw) if closed_raw is not None else None
        except (TypeError, ValueError):
            closed_at = None
        if closed_at is None:
            continue
        if int(now_ms_value) - closed_at > RECOVER_MAX_AGE_MS:
            continue
        eid = str(row["exec_intent_id"] if hasattr(row, "keys") else row[3] or "")
        if not eid:
            continue
        out.append(
            {
                "symbol": str(row["symbol"] if hasattr(row, "keys") else row[0] or "").upper(),
                "side": None,
                "closed_at_ms": closed_at,
                "trade_id": str(row["trade_id"] if hasattr(row, "keys") else row[2] or ""),
                "exec_linked": True,
                "exec_intent_id": eid,
                "registration_id": str(row["registration_id"] if hasattr(row, "keys") else row[4] or ""),
            }
        )
    return out


def _cleanup_exec_linked_quick_jv(
    conn: Any,
    *,
    positions: list[FuturesPosition],
    quick_info: dict[str, Any],
    now_ms: int,
) -> list[dict[str, str]]:
    """Cancel leftover jv- orders after an exec-linked Quick close.

    Runs whether JARVISE_ASSIST_CANCEL_OWNER is on or off. Owner orders are
    untouched. No-op when no registration is exec-linked (flag-off parity).

    Re-reads live positions immediately before cancel (snapshot from before sync
    can miss a reopen). Cancels only the closed intent's ``jv-<intent>-…`` ids.
    A later finished intent on the symbol is not a skip: its orders use another
    prefix. An open position or an in-flight intent still refuses the cancel.

    Retries deferred cleanups: when a Quick trade closed while its entry intent
    was still in flight/unknown, this pass merges DB-pending closed trades
    (no ``quick_jv_cleanup`` log step, within RECOVER_MAX_AGE_MS).
    """
    del positions  # always re-read live; do not trust the pre-sync snapshot
    closed = list(quick_info.get("closed") or [])
    # Merge this-pass closes with pending retries (dedupe by exec_intent_id).
    seen_intents: set[str] = set()
    exec_closed: list[dict[str, Any]] = []
    for r in closed:
        if not r.get("exec_linked"):
            continue
        eid = str(r.get("exec_intent_id") or "")
        if not eid or eid in seen_intents:
            continue
        # Skip if already marked cleaned (this-pass close after a prior retry).
        if conn.execute(
            "SELECT 1 FROM assist_exec_log WHERE intent_id=? AND step=? LIMIT 1",
            (eid, QUICK_JV_CLEANUP_STEP),
        ).fetchone():
            continue
        if not row_in_scope(conn, kind="exec_intent", row_id=eid):
            logger.info("venue-window skip watch cleanup intent_id=%s", eid)
            continue
        seen_intents.add(eid)
        exec_closed.append(r)
    for r in _pending_exec_linked_quick_cleanup(conn, now_ms_value=int(now_ms)):
        eid = str(r.get("exec_intent_id") or "")
        if not eid or eid in seen_intents:
            continue
        if not row_in_scope(conn, kind="exec_intent", row_id=eid):
            logger.info("venue-window skip watch cleanup intent_id=%s", eid)
            continue
        seen_intents.add(eid)
        exec_closed.append(r)
    if not exec_closed:
        return []
    if assist_execute_mode() != "live":
        return []
    trade, _auth = build_trade_client()
    if trade is None:
        return []
    cancelled: list[dict[str, str]] = []
    for qrow in exec_closed:
        qsym = str(qrow.get("symbol") or "").upper()
        if not qsym:
            continue
        intent_id = qrow.get("exec_intent_id")
        if not intent_id:
            continue
        if symbol_has_in_flight_exec(conn, qsym):
            continue
        try:
            live = trade.position_risk()
        except Exception:  # noqa: BLE001
            logger.exception("exec-linked quick jv- position re-read failed for %s", qsym)
            continue
        if any(str(p.symbol).upper() == qsym for p in live):
            continue
        try:
            ids, cancel_ok = cancel_jv_orders_for_symbol(trade, qsym, intent_id=str(intent_id))
        except Exception:  # noqa: BLE001
            logger.exception("exec-linked quick jv- cancel failed for %s", qsym)
            continue
        # Only mark complete when every cancel was confirmed; failed attempts retry
        # on a later pass (bounded by RECOVER_MAX_AGE_MS). Zero ids + ok still marks.
        if cancel_ok:
            insert_exec_log(
                conn,
                intent_id=str(intent_id),
                step=QUICK_JV_CLEANUP_STEP,
                endpoint="local",
                client_order_id=None,
                http_status=200,
                created_at_ms=int(now_ms),
            )
        for algo_id in ids:
            cancelled.append({"symbol": qsym, "algo_id": str(algo_id)})
    return cancelled


def run_assist_watch(
    conn: Any,
    *,
    futures: BinanceFuturesClient | None = None,
    now_ms_value: int | None = None,
    send: SendFn | None = None,
) -> dict[str, Any]:
    """Poll open futures positions and emit no-stop / move / exit advice."""
    ts = int(now_ms_value if now_ms_value is not None else now_ms())
    send_fn = send or _default_send
    watched: dict[str, Any] = {
        "ready": False,
        "positions": (),
        "orders": (),
        "coverage": {},
        "ticks": {},
    }
    try:
        return _run_assist_watch_body(
            conn,
            futures=futures,
            now_ms_value=ts,
            send=send_fn,
            watched=watched,
        )
    finally:
        try:
            from jarvise_assist.account_shadow import observe_account_shadow

            raw_fetched = watched.get("fetched_ms")
            raw_positions_fetched = watched.get("positions_fetched_ms")
            observe_account_shadow(
                conn,
                now_ms=ts,
                fetched_ms=(
                    raw_fetched
                    if isinstance(raw_fetched, int) and not isinstance(raw_fetched, bool)
                    else None
                ),
                positions_fetched_ms=(
                    raw_positions_fetched
                    if isinstance(raw_positions_fetched, int) and not isinstance(raw_positions_fetched, bool)
                    else None
                ),
                positions=watched["positions"],
                orders=watched["orders"],
                coverage_by_symbol=watched["coverage"],
                watch_ready=bool(watched["ready"]),
                send=send_fn,
                tick_size_by_symbol=watched["ticks"],
                snapshot_now_ms=lambda: int(time.time() * 1000),
            )
        except Exception:
            logger.warning("account_shadow reason=shadow_failed")


def _run_assist_watch_body(
    conn: Any,
    *,
    futures: BinanceFuturesClient | None = None,
    now_ms_value: int | None = None,
    send: SendFn | None = None,
    watched: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Watch body. The shadow pass runs after this returns."""
    ts = int(now_ms_value if now_ms_value is not None else now_ms())
    send_fn = send or _default_send
    settings = ensure_settings(conn)
    assist_enabled = bool(settings["enabled"])
    # Off = no new signals / no pause auto-resume; protective watch still runs.
    if assist_enabled:
        try:
            maybe_auto_resume(conn, now_ms=ts, send=send_fn)
        except Exception:  # noqa: BLE001 — resume must not skip protective watch
            logger.exception("assist maybe_auto_resume failed")
    else:
        _log_decision(decision="watch_only", reason="assist_disabled")

    client = futures if futures is not None else build_futures_client()

    if client is None:
        return _strip_secrets(
            {
                "ok": False,
                "error": "no_binance_auth",
                "paper_only": True,
                "at_ms": ts,
                "assist_enabled": assist_enabled,
            }
        )

    try:
        client.assert_key_safe()
    except FuturesKeyUnsafeError as exc:
        return _strip_secrets(_alert_key_unsafe(conn, send=send_fn, detail=str(exc), now=ts))

    try:
        client.usdt_wallet_balance()
        positions = client.position_risk()
        if watched is not None:
            watched["positions_fetched_ms"] = now_ms()
        try:
            orders = client.all_open_orders()
        except AttributeError:
            orders = [*client.open_orders(), *client.open_algo_orders()]
        if watched is not None:
            watched["fetched_ms"] = now_ms()
        recovered = _handle_futures_ok(conn, send=send_fn)
    except FuturesPermissionError as exc:
        return _strip_secrets(_alert_permission(conn, send=send_fn, detail=str(exc), now=ts))
    except Exception as exc:  # noqa: BLE001
        return _strip_secrets(_handle_futures_down(conn, now=ts, send=send_fn, error=type(exc).__name__))

    if watched is not None:
        watched["ready"] = True
        watched["positions"] = tuple(positions)
        watched["orders"] = tuple(orders)

    quick_info: dict[str, Any] = {}
    try:
        quick_info = sync_quick_trades(conn, client, now_ms=ts, send=send_fn) or {}
    except Exception:  # noqa: BLE001 — quick sync must not stop advice, journal, or pauses
        logger.exception("assist quick sync failed")
    # A1: jv- leftover cleanup for exec-linked Quick closes (independent of CANCEL_OWNER).
    try:
        _cleanup_exec_linked_quick_jv(
            conn,
            positions=positions,
            quick_info=quick_info,
            now_ms=ts,
        )
    except Exception:  # noqa: BLE001
        logger.exception("exec-linked quick jv- cleanup failed")
    quick = quick_symbols(conn)

    # Pause may engage here; watch still emits advice for open positions.
    # While the assistant is off, skip pause evaluators (owner chose off to stop new signals).
    pause_info: dict[str, Any] = {}
    if assist_enabled:
        pause_info = evaluate_pause(conn, futures=client, now_ms=ts, send=send_fn)

    night = is_night_hold(now_ms=ts)
    actions: list[dict[str, Any]] = []
    open_keys: set[tuple[str, str]] = set()
    for pos in positions:
        open_keys.add((pos.symbol, pos.position_side))
        if pos.symbol in quick:
            actions.append({"symbol": pos.symbol, "action": "quick_skip"})
            continue
        if not covers_main_watch(conn, pos.symbol, pos.position_side, now_ms=ts):
            if main_watch_unknown(conn, pos.symbol, pos.position_side, now_ms=ts):
                actions.append({"symbol": pos.symbol, "action": "universe_unknown"})
                continue
            # Unavailable must not persist a new in_universe=0 row.
            if not main_universe_unavailable(conn, now_ms=ts):
                _ensure_watch_row(conn, pos, now_ms=ts, in_universe=False)
            actions.append({"symbol": pos.symbol, "action": "outside_universe"})
            continue
        _process_universe_position(
            conn,
            client,
            pos,
            orders=orders,
            night=night,
            now_ms=ts,
            send=send_fn,
            actions=actions,
            coverage_out=None if watched is None else watched["coverage"],
            ticks_out=None if watched is None else watched["ticks"],
        )
    closed = mark_watch_positions_closed(conn, open_keys=open_keys, now_ms=ts)
    orphan_cancelled: list[dict[str, str]] = []
    if assist_execute_mode() == "live":
        # Flag-off identity: only build the trade client when there are watch
        # closes (jv- orphan path) or flag-on Quick closes that need cleanup.
        need_trade = bool(closed) or (assist_cancel_owner_enabled() and bool(quick_info.get("closed")))
        trade = None
        if need_trade:
            trade, _auth_reason = build_trade_client()
        if trade is not None:

            def _orphan_source(symbol: str) -> Callable[[], frozenset[str]]:
                def _load() -> frozenset[str]:
                    try:
                        return quick_sweep_exempt_ids(conn, symbol=symbol)
                    except QuickSweepReadError as exc:
                        logger.warning("orphan jv- cancel failed for %s: %s", symbol, exc.cause_type)
                        raise

                return _load

            for sym, ps in closed:
                if not row_in_scope(conn, kind="watch_position", row_id=watch_row_id(sym, ps)):
                    logger.info("venue-window skip watch cleanup %s %s", sym, ps)
                    continue
                ids: list[str] = []
                try:
                    active = quick_sweep_exemption_on(conn)
                except QuickSweepReadError as exc:
                    logger.warning("orphan jv- cancel failed for %s: %s", sym, exc.cause_type)
                else:
                    try:
                        if active:
                            ids, _ok = cancel_jv_orders_for_symbol(
                                trade, sym, skip_client_ids=_orphan_source(sym)
                            )
                        else:
                            ids, _ok = cancel_jv_orders_for_symbol(trade, sym)
                    except Exception:  # noqa: BLE001
                        logger.exception("orphan jv- cancel failed for %s", sym)
                        ids = []
                for algo_id in ids:
                    orphan_cancelled.append({"symbol": sym, "algo_id": algo_id})
                if assist_cancel_owner_enabled():
                    # Lookups stay inside try so a DB lock cannot escape
                    # run_assist_watch (journal_on_close must still run).
                    try:
                        if symbol_has_in_flight_exec(conn, sym):
                            continue
                        watch_row = get_watch_position(conn, sym, ps)
                        side = str(watch_row["side"]) if watch_row and watch_row.get("side") else None
                        anchor_ms = (
                            int(watch_row["last_seen_ms"])
                            if watch_row and watch_row.get("last_seen_ms") is not None
                            else None
                        )
                        _cleanup_flat_symbol_leftovers(
                            conn,
                            trade,
                            symbol=sym,
                            side=side,
                            position_side=ps,
                            anchor_ms=anchor_ms,
                            also_cancel_jv=False,
                            send=send_fn,
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("watch owner leftover cleanup failed for %s", sym)
                        try:
                            warn = _watch_leftover_notice(
                                symbol=sym,
                                cancelled=[],
                                already_gone=[],
                                leftover_orders=[],
                                failed_ids=[],
                                read_failed=True,
                            )
                            if warn is not None:
                                send_fn(warn)
                        except Exception:  # noqa: BLE001
                            logger.exception("watch lookup error notice failed for %s", sym)
            if assist_cancel_owner_enabled():
                open_syms = {s for s, _ in open_keys}
                for qrow in quick_info.get("closed") or []:
                    try:
                        qsym = str(qrow.get("symbol") or "").upper()
                        qside = str(qrow.get("side") or "") or None
                        q_anchor = qrow.get("closed_at_ms")
                        if not qsym:
                            continue
                        if not row_in_scope(conn, kind="watch_position", row_id=watch_row_id(qsym, "BOTH")):
                            logger.info("venue-window skip watch cleanup %s BOTH", qsym)
                            continue
                        if qsym in open_syms:
                            logger.info(
                                "quick leftover skip %s: still in this tick's open_keys",
                                qsym,
                            )
                            continue
                        q_result = _cleanup_flat_symbol_leftovers(
                            conn,
                            trade,
                            symbol=qsym,
                            side=qside,
                            position_side="BOTH",
                            anchor_ms=int(q_anchor) if q_anchor is not None else None,
                            also_cancel_jv=True,
                            send=send_fn,
                        )
                        for algo_id in q_result.get("jv_cancelled") or []:
                            orphan_cancelled.append({"symbol": qsym, "algo_id": str(algo_id)})
                    except Exception:  # noqa: BLE001
                        logger.exception("quick leftover cleanup failed")
                        try:
                            qsym = str(qrow.get("symbol") or "").upper()
                            if qsym:
                                warn = _watch_leftover_notice(
                                    symbol=qsym,
                                    cancelled=[],
                                    already_gone=[],
                                    leftover_orders=[],
                                    failed_ids=[],
                                    read_failed=True,
                                )
                                if warn is not None:
                                    send_fn(warn)
                        except Exception:  # noqa: BLE001
                            logger.exception("quick leftover error notice failed")
        elif need_trade:
            # Missing trade client: never cancel. Flag-on only: warn for watch
            # closes and for Quick closes not in open_syms (flag-off stays silent).
            open_syms = {s for s, _ in open_keys}
            warn_syms: list[str] = []
            if assist_cancel_owner_enabled():
                warn_syms = [sym for sym, _ps in closed]
                for qrow in quick_info.get("closed") or []:
                    qsym = str(qrow.get("symbol") or "").upper()
                    if qsym and qsym not in open_syms and qsym not in warn_syms:
                        warn_syms.append(qsym)
            for wsym in warn_syms:
                try:
                    warn = _watch_leftover_notice(
                        symbol=wsym,
                        cancelled=[],
                        already_gone=[],
                        leftover_orders=[],
                        failed_ids=[],
                        read_failed=True,
                    )
                    if warn is not None:
                        send_fn(warn)
                except Exception:  # noqa: BLE001
                    logger.exception("watch missing-client notice failed for %s", wsym)
    try:
        journal_on_close(conn, closed, futures=client, now_ms_value=ts)
    except Exception:  # noqa: BLE001 — a journal failure must not stop advice or orphan cancel
        logger.exception("assist journal failed")
    try:
        refresh_incomplete_income(conn, client, now_ms=ts)
    except Exception:  # noqa: BLE001 — income refresh must not stop advice, journal, or pauses
        logger.exception("assist income refresh failed")
    # Same poll as the close: local rows only, no extra Binance read.
    if assist_enabled:
        day_pause = evaluate_day_loss_pause(conn, now_ms=ts, send=send_fn)
        if day_pause.get("reason") in {"day_loss", "day_loss_deeper"}:
            pause_info = day_pause
    try:
        sweep_expired_move_ignores(conn, now_ms=ts)
    except Exception:  # noqa: BLE001 — an ignore sweep must not stop the watch result
        logger.exception("assist exit ignore sweep failed")
    try:
        note_early_exit_ignores(conn, closed, now_ms=ts)
    except Exception:  # noqa: BLE001 — an ignore note must not stop the watch result
        logger.exception("assist early-exit ignore note failed")
    result: dict[str, Any] = {
        "ok": True,
        "paper_only": True,
        "at_ms": ts,
        "night_hold": night,
        "actions": actions,
        "closed": [{"symbol": s, "position_side": p} for s, p in closed],
        "orphan_cancelled": orphan_cancelled,
        "futures_recovered": recovered,
        "pause": pause_info,
        "assist_enabled": assist_enabled,
    }
    if quick_info:
        result["quick"] = quick_info
    return _strip_secrets(result)
