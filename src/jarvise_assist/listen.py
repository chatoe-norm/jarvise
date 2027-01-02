"""Telegram long-poll listener for the trade assistant.

Runs as a daemon thread started from ``jarvise.jobs.main`` inside the existing
``jobs`` container. That process already has ``TELEGRAM_*``, the SQLite bind, and
no public HTTPS. A second compose service would be a second writer on the same
DB. The HTTP server stays on ``ThreadingHTTPServer``; this thread never takes a
job lock. Exceptions are caught inside the loop so the jobs process never exits.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from jarvise_assist.execute import MSG_OUTCOME_UNKNOWN, handle_exec_callback
from jarvise_assist.explore import remove_explore_symbol, submit_explore_symbol
from jarvise_assist.futures import build_futures_client, build_quick_card_client, public_exchange_symbol
from jarvise_assist.journal import handle_journal_callback, store_journal_note
from jarvise_assist.keyboard import ASSIST_TOGGLE_PREFIX, EXPLORE_RM_PREFIX, reply_keyboard_for
from jarvise_assist.menu import (
    handle_menu_text,
    handle_risk_callback,
    handle_risk_number,
    handle_toggle_confirm_callback,
    match_menu_label,
)
from jarvise_assist.partner_admin import (
    _partner_channel_on,
    bind_partner_conn,
    handle_partner_callback,
    handle_partner_text,
    parse_partner_command,
)
from jarvise_assist.partner_portal import handle_portal_callback, handle_portal_text
from jarvise_assist.quick import handle_quick_callback, handle_quick_setting_text, parse_quick_setting_command
from jarvise_assist.quick_card import (
    QUICK_REGISTER_PREFIX,
    handle_quick_register_callback,
    handle_quick_text,
    parse_quick_command,
)
from jarvise_assist.quick_config_ui import (
    handle_awaiting_quick_input,
    handle_quick_config_callback,
    handle_quick_config_text,
    parse_quick_config_command,
)
from jarvise_assist.quick_live.demo_telegram import handle_demo_callback
from jarvise_assist.quick_live.entry import handle_dryrun_callback, handle_q_bot_text
from jarvise_assist.quick_live.owner_actions import handle_owner_callback
from jarvise_assist.quick_live.protect_gate import assist_mode_from_env, quick_mode_from_environment
from jarvise_assist.quick_m1a1 import (
    handle_quick_draft_text,
    handle_quick_trade_callback,
    has_active_quick_draft,
)
from jarvise_assist.quick_preview_tg import handle_quick_preview_callback
from jarvise_assist.store import (
    clear_awaiting_quick_input,
    ensure_settings,
    get_edge,
    get_signal,
    get_telegram_state,
    mark_signal_skipped,
    now_ms,
    write_edge,
    write_telegram_state,
)
from jarvise_ingest.db import open_db
from jarvise_ingest.http import DEFAULT_TIMEOUT_S
from jarvise_ingest.providers.binance_klines import fetch_klines
from jarvise_notify.telegram import (
    answer_callback,
    delete_message,
    edit_message,
    get_updates,
    notify_configured,
    send_message,
)
from jarvise_review.tap import REVIEW_INTENT_PREFIX, REVIEW_TAP_PREFIX, review_intent_now, review_signal_now

logger = logging.getLogger(__name__)

LISTENER_DOWN_ALERT_MS = 30 * 60 * 1000
BACKOFF_SLEEP_S = (5, 15, 60)
POLL_TIMEOUT_S = 25

_listener_started = False
_listener_lock = threading.Lock()


def owner_chat_id() -> str:
    return (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()


def process_update(
    conn: Any,
    update: dict[str, Any],
    *,
    send: Callable[..., Any] | None = None,
    answer: Callable[..., Any] | None = None,
    edit: Callable[..., Any] | None = None,
    futures: Any = None,
    now_ms_value: int | None = None,
    explore_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    explore_fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
    delete: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Handle one Telegram update. Ignores foreign chats with no reply."""
    with bind_partner_conn(conn):
        return _process_update(
            conn,
            update,
            send=send,
            answer=answer,
            edit=edit,
            futures=futures,
            now_ms_value=now_ms_value,
            explore_lookup=explore_lookup,
            explore_fetch=explore_fetch,
            delete=delete,
        )


def _process_update(
    conn: Any,
    update: dict[str, Any],
    *,
    send: Callable[..., Any] | None = None,
    answer: Callable[..., Any] | None = None,
    edit: Callable[..., Any] | None = None,
    futures: Any = None,
    now_ms_value: int | None = None,
    explore_lookup: Callable[[str], dict[str, Any] | None] | None = None,
    explore_fetch: Callable[[str, str, int], list[dict[str, Any]]] | None = None,
    delete: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    ts = int(now_ms_value if now_ms_value is not None else now_ms())
    send_fn = send or send_message
    answer_fn = answer or answer_callback
    edit_fn = edit or edit_message
    delete_fn = delete or delete_message
    expected = owner_chat_id()
    if not expected:
        return {"ignored": "no_owner_chat"}

    callback = update.get("callback_query")
    if isinstance(callback, dict):
        msg = callback.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        data = str(callback.get("data") or "")
        cq_id = str(callback.get("id") or "")
        if str(chat) != expected:
            if data.startswith("pp:"):
                if not _partner_channel_on(conn):
                    return {"ignored": "partner_telegram_off"}
                return handle_portal_callback(
                    conn,
                    data,
                    callback=callback,
                    send=send_fn,
                    answer=answer_fn,
                    edit=edit_fn,
                    futures=futures,
                    now_ms=ts,
                    delete=delete_fn,
                )
            return {"ignored": "foreign_chat"}
        if data.startswith("pa:"):
            return handle_partner_callback(
                conn,
                data,
                callback=callback,
                send=send_fn,
                answer=answer_fn,
                edit=edit_fn,
                futures=futures,
                now_ms=ts,
            )
        if data.startswith("pp:"):
            answer_fn(cq_id)
            return {"ignored": "partner_prefix"}
        if data.startswith(ASSIST_TOGGLE_PREFIX):
            return handle_toggle_confirm_callback(
                conn,
                data,
                send=send_fn,
                answer=lambda text=None: answer_fn(cq_id, text=text),
                edit=edit_fn,
                message=msg if isinstance(msg, dict) else {},
                now_ms=ts,
            )
        if data.startswith("risk:") or data.startswith("risk_yes:") or data == "risk_no":
            answer_fn(cq_id)
            return handle_risk_callback(conn, data, send=send_fn, now_ms=ts)
        if data.startswith("qs:"):
            answer_fn(cq_id)
            return handle_quick_callback(conn, data, send=send_fn, now_ms=ts)
        if data.startswith("qc:"):
            answer_fn(cq_id)
            return handle_quick_config_callback(conn, data, send=send_fn, now_ms=ts)
        if data.startswith("qg:"):
            # Owner release of a protected Quick trade. The owner-chat gate above
            # has already run; the handler records a request and touches no venue.
            answer_fn(cq_id)
            return handle_owner_callback(conn, data, send=send_fn, now_ms=ts)
        if data.startswith("qt:"):
            # Demo Quick entry. Owner-chat gate above has already run.
            def _qt_answer(text: str | None = None) -> None:
                answer_fn(cq_id, text=text)

            return handle_demo_callback(
                conn,
                data,
                send=send_fn,
                answer=_qt_answer,
                now_ms=ts,
            )
        if data.startswith("qe:"):
            # Quick dry-run entry. Owner-chat gate above has already run.
            qe_client = futures if futures is not None else build_futures_client()

            def _qe_answer(text: str | None = None) -> None:
                answer_fn(cq_id, text=text)

            return handle_dryrun_callback(
                conn,
                data,
                futures=qe_client,
                send=send_fn,
                answer=_qe_answer,
                now_ms=ts,
            )
        if data.startswith("qp:"):

            def _qp_answer(text: str | None = None) -> None:
                answer_fn(cq_id, text=text)

            return handle_quick_preview_callback(
                conn,
                data,
                send=send_fn,
                answer=_qp_answer,
                now_ms=ts,
            )
        if data.startswith("qk:"):

            def _qk_answer(text: str | None = None) -> None:
                answer_fn(cq_id, text=text)

            qk_parts = data.split(":")
            qk_op = qk_parts[1] if len(qk_parts) > 1 else ""
            client: Any = None
            if qk_op in {"sl", "rf", "rg", "cs", "ea", "ex", "ts"}:
                client = futures if futures is not None else _quick_card_futures()
            ea_lookup = None
            if qk_op == "ea":
                ea_lookup = explore_lookup or _explore_lookup(client)
            elif qk_op == "ts":
                ea_lookup = explore_lookup or _quick_symbol_lookup(client)
            return handle_quick_trade_callback(
                conn,
                data,
                futures=client,
                send=send_fn,
                answer=_qk_answer,
                edit=edit_fn,
                message=msg if isinstance(msg, dict) else {},
                now_ms=ts,
                explore_lookup=ea_lookup,
                explore_fetch=explore_fetch if qk_op == "ea" else None,
            )
        if data.startswith(QUICK_REGISTER_PREFIX):
            answer_fn(cq_id)
            return handle_quick_register_callback(
                conn,
                data,
                send=send_fn,
                futures=futures if futures is not None else _quick_card_futures(),
                now_ms=ts,
            )
        if data.startswith(EXPLORE_RM_PREFIX):
            answer_fn(cq_id)
            result = remove_explore_symbol(conn, data.removeprefix(EXPLORE_RM_PREFIX))
            send_fn(result["text"], reply_markup=result.get("reply_markup"))
            return result
        if data.startswith(("jp:", "jf:", "jt:", "jd:")):
            result = handle_journal_callback(
                conn,
                data,
                edit=edit_fn,
                now_ms_value=ts,
                message=msg if isinstance(msg, dict) else {},
            )
            answer_fn(cq_id, text=result.get("toast"))
            return result
        if data.startswith(REVIEW_TAP_PREFIX):
            signal_id = data.removeprefix(REVIEW_TAP_PREFIX)
            answer_fn(cq_id, text="กำลังตรวจ…")
            try:
                review_text = review_signal_now(conn, signal_id, now_ms=ts)
            except Exception:
                logger.exception("assist signal review failed")
                review_text = "รีวิวไม่สำเร็จ ลองใหม่อีกครั้ง"
            send_fn(review_text)
            return {"ok": True, "review_tap": signal_id}
        if data.startswith(REVIEW_INTENT_PREFIX):
            intent_id = data.removeprefix(REVIEW_INTENT_PREFIX)
            answer_fn(cq_id, text="กำลังตรวจ…")
            try:
                review_text = review_intent_now(conn, intent_id, now_ms=ts)
            except Exception:
                logger.exception("assist entry preview review failed")
                review_text = "รีวิวไม่สำเร็จ ลองใหม่อีกครั้ง"
            send_fn(review_text)
            return {"ok": True, "review_intent_tap": intent_id}
        if data.startswith(("xc:", "ec:", "ey:", "en:", "ms:", "mn:", "xx:", "xr:")):

            def _answer(text: str | None = None) -> None:
                answer_fn(cq_id, text=text)

            return handle_exec_callback(
                conn,
                data,
                send=send_fn,
                answer=_answer,
                edit=edit_fn,
                read_futures=futures if futures is not None else build_futures_client(),
                now_ms_value=ts,
                message=msg if isinstance(msg, dict) else {},
            )
        row = get_signal(conn, data) if data else None
        if row is not None:
            signal_id = data
            changed = mark_signal_skipped(conn, signal_id)
            answer_fn(cq_id, text="ข้ามแล้ว" if changed else None)
            if changed:
                mid = row.get("telegram_message_id") or (msg.get("message_id"))
                base = str(msg.get("text") or "") or _signal_text_fallback(row)
                if "(ข้ามแล้ว)" not in base:
                    base = base + "\n(ข้ามแล้ว)"
                if mid is not None:
                    edit_fn(int(mid), base, reply_markup={"inline_keyboard": []})
            return {"ok": True, "skip": signal_id, "changed": changed}
        answer_fn(cq_id)
        return {"ok": True, "unhandled_callback": data}

    message = update.get("message")
    if not isinstance(message, dict):
        return {"ignored": "no_message"}
    chat = (message.get("chat") or {}).get("id")
    if str(chat) != expected:
        if not _partner_channel_on(conn):
            return {"ignored": "partner_telegram_off"}
        return handle_portal_text(
            conn,
            message,
            send=send_fn,
            futures=futures,
            now_ms=ts,
            delete=delete_fn,
        )
    text = str(message.get("text") or "")
    menu_command = re.fullmatch(r"/(menu|start)(?:@[A-Za-z0-9_]+)?", text)
    if menu_command is not None:
        markup = reply_keyboard_for(ensure_settings(conn))
        if send_fn("เมนูผู้ช่วยพร้อมใช้", reply_markup=markup) is not None:
            logger.info(
                "assist reply keyboard resent command=/%s rows=%d", menu_command[1], len(markup["keyboard"])
            )
        return {"handled": True, "kind": "menu_refresh"}

    reply = message.get("reply_to_message")
    if isinstance(reply, dict) and reply.get("message_id") is not None:
        noted = store_journal_note(
            conn,
            message_id=int(reply["message_id"]),
            text=text,
            now_ms_value=ts,
        )
        if noted:
            send_fn("บันทึกโน้ตแล้ว")
            return {"ok": True, "journal_note": True}
    if parse_partner_command(text) is not None:
        return handle_partner_text(
            conn,
            text,
            message=message,
            send=send_fn,
            edit=edit_fn,
            futures=futures,
            now_ms=ts,
        )
    # Order: menu labels (later) → q … commands → awaiting_quick_input → draft → explore.
    # Menu labels clear awaiting_quick_input inside handle_menu_text.
    risk_num = handle_risk_number(conn, text, send=send_fn, now_ms=ts)
    if risk_num.get("handled"):
        return risk_num
    qc_parsed = parse_quick_config_command(text)
    if qc_parsed is not None:
        return handle_quick_config_text(conn, qc_parsed, send=send_fn, now_ms=ts)
    qs_parsed = parse_quick_setting_command(text)
    if qs_parsed is not None:
        return handle_quick_setting_text(conn, qs_parsed, send=send_fn, now_ms=ts)
    q_bot = handle_q_bot_text(conn, text, send=send_fn, now_ms=ts)
    if q_bot is not None:
        return q_bot
    if parse_quick_command(text) is not None:
        # Clear a pending typed-symbol await in listen (not inside the card builder).
        if ensure_settings(conn).get("awaiting_quick_input") == "symbol":
            clear_awaiting_quick_input(conn)
        client = futures if futures is not None else _quick_card_futures()
        quick_out = handle_quick_text(conn, text, futures=client, send=send_fn, now_ms=ts)
        if quick_out is not None:
            return quick_out
    if match_menu_label(text) is None and ensure_settings(conn).get("awaiting_quick_input"):
        pending = ensure_settings(conn).get("awaiting_quick_input")
        lookup = None
        fut_for_await: Any = futures
        if pending == "symbol":
            # Quick typed-symbol: let lookup errors propagate so validate_quick_symbol
            # can return lookup_error (not "coin not found"). Explore keep swallowing.
            lookup = explore_lookup or _quick_symbol_lookup(futures)
            if fut_for_await is None:
                fut_for_await = _quick_card_futures()
        awaiting_out = handle_awaiting_quick_input(
            conn,
            text,
            send=send_fn,
            now_ms=ts,
            lookup=lookup,
            futures=fut_for_await,
        )
        if awaiting_out is not None:
            return awaiting_out
    settings_row = ensure_settings(conn)
    if (
        match_menu_label(text) is None
        and not settings_row.get("awaiting_explore")
        and settings_row.get("awaiting_risk") is None
        and settings_row.get("awaiting_quick_input") is None
        and has_active_quick_draft(conn, now_ms=ts)
    ):
        client = futures if futures is not None else _quick_card_futures()
        draft_out = handle_quick_draft_text(conn, text, futures=client, send=send_fn, edit=edit_fn, now_ms=ts)
        if draft_out is not None:
            return draft_out
    if ensure_settings(conn).get("awaiting_explore") and match_menu_label(text) is None:
        lookup = explore_lookup or _explore_lookup(futures)
        fetch = explore_fetch or fetch_klines
        result = submit_explore_symbol(
            conn,
            text,
            lookup=lookup,
            fetch=fetch,
            now_ms_value=ts,
        )
        send_fn(result["text"], reply_markup=result.get("reply_markup"))
        return result
    if futures is None and match_menu_label(text) == "anything":
        http = httpx.Client(timeout=DEFAULT_TIMEOUT_S)
        try:
            client = build_futures_client(client=http)
            return handle_menu_text(conn, text, futures=client, now_ms=ts, send=send_fn)
        finally:
            try:
                http.close()
            except Exception as exc:  # noqa: BLE001 — never leak signed URLs or credentials
                logger.warning("assist coin-trend scan http cleanup failed (%s)", type(exc).__name__)
    client = futures if futures is not None else build_futures_client()
    return handle_menu_text(conn, text, futures=client, now_ms=ts, send=send_fn)


def _explore_lookup(futures: Any) -> Callable[[str], dict[str, Any] | None]:
    client = futures if futures is not None else build_futures_client()

    def lookup(symbol: str) -> dict[str, Any] | None:
        try:
            if client is None:
                return public_exchange_symbol(symbol)
            row = client.exchange_symbol(symbol)
        except Exception:  # noqa: BLE001 — a bad lookup is a Thai rejection, not a listener crash
            logger.warning("assist explore exchangeInfo lookup failed for %s", symbol)
            return None
        return row if isinstance(row, dict) else None

    return lookup


def _quick_card_futures() -> Any:
    """Quick card client. Testnet uses mainnet public data and demo signed GETs."""
    if assist_mode_from_env() == "testnet" and quick_mode_from_environment() == "testnet":
        return build_quick_card_client()
    return build_futures_client()


def _quick_symbol_lookup(futures: Any) -> Callable[[str], dict[str, Any] | None]:
    """Lookup for typed Quick symbols. Exceptions propagate to validate_quick_symbol."""
    client = futures if futures is not None else _quick_card_futures()

    def lookup(symbol: str) -> dict[str, Any] | None:
        if client is None:
            return public_exchange_symbol(symbol)
        row = client.exchange_symbol(symbol)
        return row if isinstance(row, dict) else None

    return lookup


def _signal_text_fallback(row: dict[str, Any]) -> str:
    side = str(row.get("side") or "").lower()
    emoji = "🔺" if side == "long" else "🔻"
    label = "LONG" if side == "long" else "SHORT"
    return f"{emoji} {row.get('symbol')} · {label} (4h)\nเข้า: {row.get('entry')}\nStop: {row.get('stop')}"


def poll_once(
    conn: Any,
    *,
    get_updates_fn: Callable[..., list[dict[str, Any]] | None] | None = None,
    process_fn: Callable[..., dict[str, Any]] | None = None,
    answer_fn: Callable[..., Any] | None = None,
    send_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """One getUpdates cycle. Persists offset. Returns status for edge handling."""
    state = get_telegram_state(conn)
    offset = None if state["last_update_id"] is None else int(state["last_update_id"]) + 1
    fetch = get_updates_fn or get_updates
    updates = fetch(offset=offset, timeout=POLL_TIMEOUT_S)
    if updates is None:
        return {"ok": False, "error": "transport"}
    max_id = state["last_update_id"]
    handler = process_fn or process_update
    answer = answer_fn or answer_callback
    send = send_fn or send_message
    for upd in updates:
        uid = upd.get("update_id")
        if uid is not None:
            max_id = int(uid) if max_id is None else max(int(max_id), int(uid))
        try:
            handler(conn, upd)
        except Exception:  # noqa: BLE001
            callback = upd.get("callback_query") if isinstance(upd, dict) else None
            if isinstance(callback, dict):
                prefix = str(callback.get("data") or "")[:3]
                logger.exception("assist listener update failed prefix=%s", prefix)
            else:
                logger.exception("assist listener update failed")
            if isinstance(callback, dict):
                cq_id = str(callback.get("id") or "")
                prefix = str(callback.get("data") or "")[:3]
                # Money taps may already have submitted. Retry copy is unsafe.
                money_callback = prefix in {"ey:", "xx:", "xr:", "ms:"}
                answer_text = MSG_OUTCOME_UNKNOWN if money_callback else "ทำไม่สำเร็จ ลองใหม่"
                owner_text = (
                    MSG_OUTCOME_UNKNOWN if money_callback else "ปุ่มนี้ทำงานไม่สำเร็จ ลองกดใหม่ หรือเปิดการ์ดใหม่"
                )
                try:
                    answer(cq_id, text=answer_text)
                except Exception:  # noqa: BLE001
                    logger.exception("assist listener callback answer failed")
                msg = callback.get("message") or {}
                chat = (msg.get("chat") or {}).get("id") if isinstance(msg, dict) else None
                if str(chat) == owner_chat_id():
                    try:
                        send(owner_text)
                    except Exception:  # noqa: BLE001
                        logger.exception("assist listener callback failure notice failed")
    if max_id is not None and max_id != state["last_update_id"]:
        write_telegram_state(conn, last_update_id=max_id)
    return {"ok": True, "n": len(updates), "last_update_id": max_id}


def _ensure_keyboard(conn: Any) -> None:
    state = get_telegram_state(conn)
    if state["keyboard_sent"]:
        return
    settings = ensure_settings(conn)
    mid = send_message("เมนูผู้ช่วยพร้อมใช้", reply_markup=reply_keyboard_for(settings))
    if mid is not None:
        write_telegram_state(conn, keyboard_sent=True)


def _note_listener_failure(conn: Any, *, now: int, send: Callable[..., Any]) -> None:
    edge = get_edge(conn)
    since = edge["listener_down_since_ms"]
    if since is None:
        write_edge(conn, listener_down_since_ms=now, listener_down_alerted=False)
        return
    if not edge["listener_down_alerted"] and (now - int(since)) >= LISTENER_DOWN_ALERT_MS:
        if send("Jarvise trade assist: Telegram listener หยุดเกิน 30 นาที"):
            write_edge(conn, listener_down_alerted=True)


def _note_listener_ok(conn: Any, *, send: Callable[..., Any]) -> None:
    edge = get_edge(conn)
    if edge["listener_down_alerted"]:
        send("Jarvise trade assist: Telegram listener กลับมาแล้ว")
    if edge["listener_down_since_ms"] is not None or edge["listener_down_alerted"]:
        write_edge(conn, listener_down_since_ms=None, listener_down_alerted=False)


def _default_db_path() -> Path:
    raw = (os.environ.get("JARVISE_DB") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[2] / "data" / "analytics" / "jarvise.db"


def listener_loop(
    *,
    db_path: Path | str | None = None,
    stop_event: threading.Event | None = None,
    get_updates_fn: Callable[..., list[dict[str, Any]] | None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Blocking poll loop. Never raises out; sleeps on backoff."""
    path = Path(db_path) if db_path is not None else _default_db_path()
    fail_streak = 0
    recovery_once = False
    while stop_event is None or not stop_event.is_set():
        try:
            if not notify_configured():
                sleep_fn(60)
                continue
            if not path.exists():
                sleep_fn(30)
                continue
            conn = open_db(path)
            try:
                if not recovery_once:
                    recovery_once = True
                    try:
                        from jarvise_assist.execute import (
                            assist_execute_mode,
                            build_trade_client,
                            run_exec_recovery,
                        )

                        if assist_execute_mode() in {"testnet", "live"}:
                            trade, _reason = build_trade_client()
                            if trade is not None:
                                run_exec_recovery(conn, trade, now_ms(), send=send_message)
                    except Exception:  # noqa: BLE001
                        logger.exception("assist exec recovery on listener start failed")
                _ensure_keyboard(conn)
                result = poll_once(conn, get_updates_fn=get_updates_fn)
                now = now_ms()
                if result.get("ok"):
                    _note_listener_ok(conn, send=send_message)
                    fail_streak = 0
                else:
                    _note_listener_failure(conn, now=now, send=send_message)
                    fail_streak += 1
                    sleep_fn(BACKOFF_SLEEP_S[min(fail_streak - 1, len(BACKOFF_SLEEP_S) - 1)])
                    continue
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            logger.exception("assist listener loop error")
            fail_streak += 1
            sleep_fn(BACKOFF_SLEEP_S[min(fail_streak - 1, len(BACKOFF_SLEEP_S) - 1)])


def start_listener_thread(*, db_path: Path | str | None = None) -> threading.Thread | None:
    """Start the daemon once. Returns the thread, or None if already started or chat id unset."""
    global _listener_started
    if not owner_chat_id():
        logger.warning("assist telegram listener not started: TELEGRAM_CHAT_ID is empty")
        return None
    with _listener_lock:
        if _listener_started:
            return None
        _listener_started = True
    thread = threading.Thread(
        target=listener_loop,
        kwargs={"db_path": db_path},
        name="jarvise-assist-listen",
        daemon=True,
    )
    thread.start()
    logger.info("assist telegram listener thread started")
    return thread
