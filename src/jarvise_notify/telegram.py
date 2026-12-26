"""Telegram Bot API alerts (soft-fail)."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import httpx

from jarvise_notify.quiet import pending_alert_allowed

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"
DIGEST_CAP = 20
_SEND_FAIL_DESC_MAX = 200
_CARD_HEADER_RE = re.compile(r"^[🔺🔻] (?P<symbol>[A-Z0-9]+) · (?:LONG|SHORT) \(4h\)")
_REVIEW_HEADER_RE = re.compile(r"^🔍 รีวิว (?P<symbol>[A-Z0-9]+) (?:LONG|SHORT)  · ตรวจตอน ")
_BINANCE_FUTURES_URL = "https://www.binance.com/en/futures/{symbol}"


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _header_symbol_text_link(text: str) -> list[dict[str, Any]]:
    """Return one text_link entity per card or review header symbol, in order."""
    entities: list[dict[str, Any]] = []
    offset = 0
    for line in text.split("\n"):
        match = _CARD_HEADER_RE.match(line) or _REVIEW_HEADER_RE.match(line)
        if match is not None:
            symbol = match.group("symbol")
            prefix = line[: match.start("symbol")]
            entities.append(
                {
                    "type": "text_link",
                    "offset": offset + _utf16_len(prefix),
                    "length": _utf16_len(symbol),
                    "url": _BINANCE_FUTURES_URL.format(symbol=symbol),
                }
            )
        offset += _utf16_len(line) + 1
    return entities


def _log_send_http_failure(resp: httpx.Response) -> None:
    """Log a non-200 sendMessage result. Never logs URL, token, chat_id, or raw body."""
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        logger.warning("telegram send failed: status=%s", resp.status_code)
        return
    if not isinstance(payload, dict):
        logger.warning("telegram send failed: status=%s", resp.status_code)
        return
    description = payload.get("description")
    if description is not None:
        description = str(description)[:_SEND_FAIL_DESC_MAX]
    logger.warning(
        "telegram send failed: status=%s error_code=%s description=%s",
        resp.status_code,
        payload.get("error_code"),
        description,
    )


def notify_configured() -> bool:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    return bool(token and chat)


def send_message(
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    client: httpx.Client | None = None,
    chat_id: str | None = None,
    protect_content: bool = False,
) -> int | None:
    """POST sendMessage. Returns message_id on success, None on soft-fail."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (chat_id or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        return None
    url = f"{TELEGRAM_API}/bot{token}/sendMessage"
    body: dict[str, Any] = {
        "chat_id": chat,
        "text": text,
        "disable_web_page_preview": True,
    }
    entities = _header_symbol_text_link(text)
    if entities:
        body["entities"] = entities
    if protect_content:
        body["protect_content"] = True
    if reply_markup is not None:
        body["reply_markup"] = reply_markup
    own = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(url, json=body)
        if resp.status_code != 200:
            _log_send_http_failure(resp)
            return None
        data = resp.json()
        if not data.get("ok"):
            return None
        result = data.get("result") or {}
        mid = result.get("message_id")
        return int(mid) if mid is not None else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram send soft-fail: %s", type(exc).__name__)
        return None
    finally:
        if own:
            http.close()


def send_telegram_message(
    text: str,
    *,
    client: httpx.Client | None = None,
) -> bool:
    """POST sendMessage. Returns True on success. Soft-fail otherwise."""
    return send_message(text, client=client) is not None


def edit_message(
    message_id: int,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    client: httpx.Client | None = None,
    chat_id: str | None = None,
) -> bool:
    """POST editMessageText. Soft-fail."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (chat_id or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        return False
    url = f"{TELEGRAM_API}/bot{token}/editMessageText"
    body: dict[str, Any] = {
        "chat_id": chat,
        "message_id": int(message_id),
        "text": text,
        "disable_web_page_preview": True,
    }
    entities = _header_symbol_text_link(text)
    if entities:
        body["entities"] = entities
    if reply_markup is not None:
        body["reply_markup"] = reply_markup
    own = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(url, json=body)
        payload = resp.json() or {}
        if resp.status_code == 400:
            desc = str(payload.get("description") or "").lower()
            if "message is not modified" in desc:
                return True
        return resp.status_code == 200 and bool(payload.get("ok"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram edit soft-fail: %s", type(exc).__name__)
        return False
    finally:
        if own:
            http.close()


def delete_message(
    chat_id: str,
    message_id: int,
    *,
    client: httpx.Client | None = None,
) -> bool:
    """POST deleteMessage. Soft-fail. Does not log the message text."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = str(chat_id or "").strip()
    if not token or not chat:
        return False
    url = f"{TELEGRAM_API}/bot{token}/deleteMessage"
    body = {"chat_id": chat, "message_id": int(message_id)}
    own = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(url, json=body)
        return resp.status_code == 200 and bool((resp.json() or {}).get("ok"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram delete soft-fail: %s", type(exc).__name__)
        return False
    finally:
        if own:
            http.close()


def answer_callback(
    callback_query_id: str,
    *,
    text: str | None = None,
    client: httpx.Client | None = None,
) -> bool:
    """POST answerCallbackQuery. Soft-fail."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token or not callback_query_id:
        return False
    url = f"{TELEGRAM_API}/bot{token}/answerCallbackQuery"
    body: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text is not None:
        body["text"] = text
    own = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(url, json=body)
        return resp.status_code == 200 and bool((resp.json() or {}).get("ok"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram answerCallback soft-fail: %s", type(exc).__name__)
        return False
    finally:
        if own:
            http.close()


def get_updates(
    *,
    offset: int | None = None,
    timeout: int = 25,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]] | None:
    """Long-poll getUpdates. Returns update list, or None on transport/API failure."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        return None
    url = f"{TELEGRAM_API}/bot{token}/getUpdates"
    params: dict[str, Any] = {"timeout": int(timeout)}
    if offset is not None:
        params["offset"] = int(offset)
    own = client is None
    # Client timeout must exceed the long-poll timeout.
    http = client or httpx.Client(timeout=float(timeout) + 10.0)
    try:
        resp = http.get(url, params=params)
        if resp.status_code == 429:
            logger.warning("telegram getUpdates rate-limited")
            return None
        if resp.status_code != 200:
            logger.warning("telegram getUpdates failed: status=%s", resp.status_code)
            return None
        data = resp.json()
        if not data.get("ok"):
            return None
        result = data.get("result")
        return list(result) if isinstance(result, list) else []
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram getUpdates soft-fail: %s", type(exc).__name__)
        return None
    finally:
        if own:
            http.close()


def format_enqueue_message(row: dict[str, Any]) -> str:
    size = row.get("size_pct_equity")
    size_s = f"{size}%" if size is not None else "—"
    return (
        "Jarvise pending approval\n"
        f"{row.get('symbol')} {row.get('timeframe')} · {row.get('action')} · size {size_s}\n"
        f"id={row.get('id')} expires_at_ms={row.get('expires_at_ms')}\n"
        "Approve/Reject on /analytics or: jarvise paper approve <id>"
    )


def format_digest_message(rows: list[dict[str, Any]], *, total: int) -> str:
    lines = [f"Jarvise pending digest ({total})"]
    for row in rows[:DIGEST_CAP]:
        size = row.get("size_pct_equity")
        size_s = f"{size}%" if size is not None else "—"
        lines.append(
            f"- {row.get('symbol')} {row.get('timeframe')} {row.get('action')} "
            f"size={size_s} id={row.get('id')}"
        )
    if total > DIGEST_CAP:
        lines.append(f"… +{total - DIGEST_CAP} more")
    lines.append("Approve on /analytics")
    return "\n".join(lines)


def notify_pending_enqueue(
    row: dict[str, Any],
    *,
    open_symbols: set[str] | None = None,
    client: httpx.Client | None = None,
) -> bool:
    """Soft-fail notify for one newly enqueued approval."""
    if not pending_alert_allowed(row, open_symbols=open_symbols or set()):
        return False
    if not notify_configured():
        return False
    try:
        return send_telegram_message(format_enqueue_message(row), client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify enqueue soft-fail: %s", type(exc).__name__)
        return False


def notify_pending_digest(
    rows: list[dict[str, Any]],
    *,
    open_symbols: set[str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send digest if rows non-empty. Soft-fail. Returns status dict."""
    allowed = [row for row in rows if pending_alert_allowed(row, open_symbols=open_symbols or set())]
    if not rows:
        return {"ok": True, "sent": False, "reason": "empty", "count": 0}
    if not allowed:
        return {"ok": True, "sent": False, "reason": "quiet_mode", "count": 0}
    if not notify_configured():
        return {"ok": True, "sent": False, "reason": "not_configured", "count": len(allowed)}
    text = format_digest_message(allowed, total=len(allowed))
    sent = send_telegram_message(text, client=client)
    return {
        "ok": True,
        "sent": sent,
        "reason": None if sent else "send_failed",
        "count": len(allowed),
    }


def format_ingest_health_message(payload: dict[str, Any]) -> str:
    lines = [f"Jarvise ingest health ({payload.get('timeframe')})"]
    for sym, info in (payload.get("symbols") or {}).items():
        lines.append(
            f"- {sym}: rows={info.get('rows')} ema200_ready={info.get('ema200_ready')} "
            f"age_min={info.get('newest_age_min')} gaps={info.get('gaps')}"
        )
    for alert in (payload.get("alerts") or [])[:DIGEST_CAP]:
        lines.append(f"! {alert}")
    hint = payload.get("backfill_hint")
    if hint:
        lines.append("One-shot backfill (VPS worker):")
        lines.append(str(hint))
    return "\n".join(lines)


def notify_ingest_health(
    payload: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> bool:
    """Alert only when there are alerts. Soft-fail."""
    if not payload.get("alerts") or not notify_configured():
        return False
    return send_telegram_message(format_ingest_health_message(payload), client=client)


def format_auto_decide_message(payload: dict[str, Any]) -> str:
    if payload.get("skipped") and payload.get("reason") == "live_trading_enabled":
        return (
            "Jarvise auto-decide REFUSED: JARVISE_LIVE_TRADING=true.\n"
            "Auto path is paper-only; queue left for the owner."
        )
    if payload.get("error"):
        return f"Jarvise paper auto-decide CRASHED: {payload['error']}\nQueue untouched beyond what the payload lists; check Ops."
    approved = payload.get("approved") or []
    rejected = payload.get("rejected") or []
    deferred = payload.get("deferred") or []
    failed = payload.get("apply_failed") or []
    lines = [
        f"Jarvise paper auto-decide ({payload.get('model')})",
        f"approved={len(approved)} rejected={len(rejected)} deferred={len(deferred)} failed={len(failed)}",
    ]
    for d in deferred[:DIGEST_CAP]:
        lines.append(f"- DEFER {d.get('symbol')} id={d.get('id')}: {d.get('reason')}")
    for f in failed[:DIGEST_CAP]:
        lines.append(f"- FAILED {f.get('symbol')} id={f.get('id')}: {f.get('error')}")
    lines.append("Decide on Home (:8080) or: jarvise paper approve|reject <id>")
    return "\n".join(lines)


def format_kill_switch_message(reason: str, *, engaged: bool, error: str | None = None) -> str:
    if engaged:
        return (
            "Jarvise KILL-SWITCH ENGAGED\n"
            f"reason: {reason}\n"
            "Paper enqueue/approve and jobs are blocked until you clear it on Ops (:8080/ops) "
            "after a written review."
        )
    return (
        "Jarvise KILL-SWITCH ENGAGE FAILED\n"
        f"reason: {reason}\n"
        f"error: {error or 'unknown'}\n"
        "Redis is unset or unreachable. Services fail closed, but check Redis now."
    )


def notify_kill_switch(
    reason: str,
    *,
    engaged: bool,
    error: str | None = None,
    client: httpx.Client | None = None,
) -> bool:
    """Alert on every kill-switch engage attempt (success or failure). Soft-fail."""
    if not notify_configured():
        return False
    try:
        return send_telegram_message(
            format_kill_switch_message(reason, engaged=engaged, error=error), client=client
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify kill-switch soft-fail: %s", type(exc).__name__)
        return False


def notify_risk_halt(reason: str, *, client: httpx.Client | None = None) -> bool:
    """Critical. Quiet mode does not suppress a risk-monitor halt."""
    if not notify_configured():
        return False
    text = f"Jarvise RISK MONITOR HALT\nreason: {reason}\npending cancelled; no new entries until cleared"
    try:
        return send_telegram_message(text, client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify risk-halt soft-fail: %s", type(exc).__name__)
        return False


def _hours_text(hours: float | None) -> str:
    if hours is None:
        return "—"
    text = f"{float(hours):.1f}"
    if text.endswith(".0"):
        return text[:-2]
    return text


def _usd_text(amount: float) -> str:
    text = f"{float(amount):.2f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def format_digest_stale_message(*, hours: float | None, filename: str | None) -> str:
    hint = "เช็ก key OpenRouter ของ Hermes และ log ของ hermes-ingest กับ hermes"
    if not filename:
        return f"⚠️ Hermes ไม่ได้เขียนข่าวมา (ไม่มีไฟล์) — {hint}"
    return f"⚠️ Hermes ไม่ได้เขียนข่าวมา {_hours_text(hours)} ชม. (ล่าสุด {filename}) — {hint}"


def format_digest_recovered_message(filename: str) -> str:
    return f"✅ Hermes เขียนข่าวได้แล้ว ({filename})"


def notify_digest_freshness(
    *,
    stale: bool,
    hours: float | None,
    filename: str | None,
    client: httpx.Client | None = None,
) -> bool:
    """Digest freshness edge alert. Quiet mode does not suppress."""
    if not notify_configured():
        return False
    if stale:
        text = format_digest_stale_message(hours=hours, filename=filename)
    else:
        text = format_digest_recovered_message(filename or "ไม่มีไฟล์")
    try:
        return send_telegram_message(text, client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify digest freshness soft-fail: %s", type(exc).__name__)
        return False


def format_openrouter_credit_message(
    *,
    kind: str,
    remaining: float | None = None,
    status: str | None = None,
) -> str:
    if kind == "low":
        shown = "—" if remaining is None else _usd_text(remaining)
        return (
            f"⚠️ เครดิต OpenRouter เหลือ {shown} USD — เติมก่อนหมด "
            "(shadow veto ใช้ key นี้; Hermes ใช้ key OpenRouter ของตัวเอง)"
        )
    if kind == "ok":
        shown = "—" if remaining is None else _usd_text(remaining)
        return f"✅ เครดิต OpenRouter เหลือ {shown} USD"
    return f"อ่านสถานะ OpenRouter ไม่ได้: {status or 'unknown'}"


def notify_openrouter_credit(
    *,
    kind: str,
    remaining: float | None = None,
    status: str | None = None,
    client: httpx.Client | None = None,
) -> bool:
    """OpenRouter credit edge alert. Quiet mode does not suppress."""
    if not notify_configured():
        return False
    text = format_openrouter_credit_message(kind=kind, remaining=remaining, status=status)
    try:
        return send_telegram_message(text, client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify openrouter credit soft-fail: %s", type(exc).__name__)
        return False


def format_firecrawl_credit_message(*, kind: str, remaining: int | float | None = None) -> str:
    shown = "—" if remaining is None else str(int(remaining))
    if kind == "low":
        return f"⚠️ เครดิต Firecrawl (Hermes) เหลือ {shown} ในงบเดือนนี้ — ลดการค้นหาหรือเพิ่มงบ"
    if kind == "ok":
        return f"✅ เครดิต Firecrawl (Hermes) กลับมาเหนือเกณฑ์เตือน — เหลือ {shown}"
    return "อ่านงบ Firecrawl (Hermes) ไม่ได้"


def notify_firecrawl_credit(
    *,
    kind: str,
    remaining: int | float | None = None,
    client: httpx.Client | None = None,
) -> bool:
    """Hermes Firecrawl monthly budget edge alert. Quiet mode does not suppress."""
    if not notify_configured():
        return False
    text = format_firecrawl_credit_message(kind=kind, remaining=remaining)
    try:
        return send_telegram_message(text, client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify firecrawl credit soft-fail: %s", type(exc).__name__)
        return False


def notify_disk_space(
    *,
    low: bool,
    free_pct: float | None,
    free_bytes: int | None,
    client: httpx.Client | None = None,
) -> bool:
    """Disk free-space edge alert. Quiet mode does not suppress."""
    if not notify_configured():
        return False
    free_gb = None if free_bytes is None else round(free_bytes / (1024.0**3), 2)
    if low:
        text = (
            "Jarvise DISK LOW\n"
            f"free_pct={free_pct} free_gb={free_gb}\n"
            "Ingest and Deploy can fail when the host fills. Free space before the next bake."
        )
    else:
        text = (
            "Jarvise DISK OK again\n"
            f"free_pct={free_pct} free_gb={free_gb}\n"
            "Free space is back above the alert threshold."
        )
    try:
        return send_telegram_message(text, client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify disk space soft-fail: %s", type(exc).__name__)
        return False


def notify_risk_candle_stale(
    stale: list[dict[str, Any]],
    *,
    client: httpx.Client | None = None,
) -> bool:
    """Open-position candles are stale; risk monitor skipped MTM/stops. Quiet mode does not suppress."""
    if not notify_configured():
        return False
    lines = [
        "Jarvise RISK MONITOR: candle data stale",
        "Skipped MTM, profit lock, and stop evaluation until candles refresh.",
    ]
    for row in stale[:8]:
        sym = row.get("symbol")
        age = row.get("age_ms")
        thr = row.get("threshold_ms")
        age_h = None if age is None else round(float(age) / 3_600_000.0, 2)
        thr_h = None if thr is None else round(float(thr) / 3_600_000.0, 2)
        lines.append(f"- {sym}: age_h={age_h} threshold_h={thr_h}")
    try:
        return send_telegram_message("\n".join(lines), client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify risk candle stale soft-fail: %s", type(exc).__name__)
        return False


def notify_risk_candle_fresh(*, client: httpx.Client | None = None) -> bool:
    """Candles for open positions are fresh again after a stale skip. Quiet mode does not suppress."""
    if not notify_configured():
        return False
    text = "Jarvise RISK MONITOR: candle data fresh again\nResuming MTM, profit lock, and stop evaluation."
    try:
        return send_telegram_message(text, client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify risk candle fresh soft-fail: %s", type(exc).__name__)
        return False


def format_live_flatten_message(result: dict[str, Any]) -> str:
    lines = [f"Jarvise LIVE FLATTEN (kill-switch: {result.get('reason') or 'engaged'})"]
    for symbol in result.get("unprotected") or []:
        lines.append(
            f"!! UNPROTECTED {symbol}: sell failed and the stop could not be re-placed. "
            "Close it on Binance now."
        )
    for sold in result.get("sold") or []:
        lines.append(f"- SOLD {sold.get('symbol')} qty={sold.get('qty')} ({sold.get('status')})")
    cancelled = result.get("cancelled") or []
    if cancelled:
        lines.append(f"- stops cancelled: {len(cancelled)}")
    for stop in result.get("stop_replaced") or []:
        lines.append(f"- stop re-placed {stop.get('symbol')} ({stop.get('status')})")
    for dust in result.get("dust") or []:
        lines.append(f"- DUST {dust.get('symbol')}: {dust.get('reason')}")
    for err in (result.get("errors") or [])[:DIGEST_CAP]:
        lines.append(f"! {err}")
    lines.append("Ledger: Ops (:8080/ops). Clear the kill-switch only after a written review.")
    return "\n".join(lines)


def notify_live_flatten(
    result: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> bool:
    """Alert when a live flatten cancelled, sold, flagged dust, or errored. Soft-fail."""
    acted = any(result.get(key) for key in ("cancelled", "sold", "dust", "errors", "unprotected"))
    if not acted or not notify_configured():
        return False
    try:
        return send_telegram_message(format_live_flatten_message(result), client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify live flatten soft-fail: %s", type(exc).__name__)
        return False


def format_job_failure_message(job: str, error: str) -> str:
    return (
        f"Jarvise job FAILED: {job}\n"
        f"{error}\n"
        "Check Ops (:8080/ops) and `docker compose logs jobs`. Schedules keep running; "
        "the next trigger retries."
    )


def notify_job_failure(
    job: str,
    error: str,
    *,
    client: httpx.Client | None = None,
) -> bool:
    """Alert when a scheduled job times out or crashes. Soft-fail."""
    if not notify_configured():
        return False
    try:
        return send_telegram_message(format_job_failure_message(job, error), client=client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify job failure soft-fail: %s", type(exc).__name__)
        return False


def notify_auto_decide(
    payload: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> bool:
    """One message per run when something needs the owner (defer / failure / live refusal)."""
    refused = bool(payload.get("skipped")) and payload.get("reason") == "live_trading_enabled"
    needs_owner = (
        refused
        or bool(payload.get("error"))
        or bool(payload.get("deferred"))
        or bool(payload.get("apply_failed"))
    )
    if not needs_owner or not notify_configured():
        return False
    return send_telegram_message(format_auto_decide_message(payload), client=client)
