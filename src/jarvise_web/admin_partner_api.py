"""Partner ledger for the Ops Admin page.

GET routes are read-only. POST routes compose a partner command and send it
to the owner Telegram chat. Nothing here lives under ``/api/partner``.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_fx as fx
from jarvise_assist import partner_portal as portal
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_thb as thb
from jarvise_assist.futures import build_futures_client
from jarvise_assist.partner_value import AccountValue, AccountValueError
from jarvise_ingest.db import BUSY_TIMEOUT_MS, SCHEMA_VERSION, open_db, schema_version
from jarvise_notify.telegram import edit_message, send_message
from jarvise_web.partner_admin_api import require_owner

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/partner")
_TELEGRAM_DOWN = {"ok": False, "reason": "telegram_unavailable", "message_th": "ส่ง Telegram ไม่ได้"}
# The command already staged a pending request / draft / preview token, and the send may have been
# a timeout that Telegram still delivered. Tell the owner to check before repeating.
_TELEGRAM_DOWN_STAGED = {
    "ok": False,
    "reason": "telegram_unavailable_staged",
    "message_th": "ส่งการ์ดไม่ถึง Telegram — อาจมีรายการค้างอยู่ ตรวจ Telegram หรือรอหมดอายุก่อนสั่งซ้ำ",
}


def _require_auth(request: Request) -> None:
    """Same owner gate as /api/owner/partner: 404 via the tunnel, 503 when auth is unset."""
    require_owner(request)


def _host_matches(source: str, host: str) -> bool:
    try:
        netloc = urlparse(source).netloc.lower()
    except ValueError:  # e.g. "http://[" is never same-origin
        return False
    return bool(netloc) and netloc == host


def _require_write(request: Request) -> None:
    """Owner gate first (404/503/401), then the admin CSRF checks (403)."""
    _require_auth(request)
    if (request.headers.get("x-jarvise-admin") or "").strip() != "1":
        raise HTTPException(status_code=403, detail="csrf")
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        raise HTTPException(status_code=403, detail="csrf")
    host = (request.headers.get("host") or "").strip().lower()
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    source = origin if origin else referer
    if not host or not source or not _host_matches(source, host):
        raise HTTPException(status_code=403, detail="csrf")


def _db_path() -> Path:
    raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
    return Path(raw)


_DB_NOT_READY_TH = "ฐานข้อมูลยังไม่พร้อม — หน้านี้อ่านอย่างเดียว ไม่สร้างหรืออัปเกรดฐานข้อมูล"


def _db_unavailable(reason: str) -> HTTPException:
    return HTTPException(status_code=503, detail={"reason": reason, "message": _DB_NOT_READY_TH})


def _open_read_only() -> sqlite3.Connection:
    """Open the existing ledger for a GET snapshot: mode=ro + query_only, never open_db().

    No file creation, no migrations or repairs. A missing file or a schema other than
    this build's SCHEMA_VERSION is a 503 instead of a silent create/upgrade.
    """
    path = _db_path()
    if not path.is_file():
        logger.warning("admin partner read-only db missing")
        raise _db_unavailable("db_missing")
    uri = "file:" + quote(path.resolve().as_posix()) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0)
    except sqlite3.Error as e:
        logger.warning("admin partner read-only db open failed (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only = ON")
        version = schema_version(conn)
    except sqlite3.Error as e:
        conn.close()
        logger.warning("admin partner read-only db unreadable (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    if version != SCHEMA_VERSION:
        conn.close()
        logger.warning("admin partner db schema %s != %s", version, SCHEMA_VERSION)
        raise _db_unavailable("db_schema_unsupported")
    return conn


def _now_ms() -> int:
    return int(time.time() * 1000)


def _dec(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def _account(conn: Any, *, now_ms: int) -> tuple[AccountValue | AccountValueError, Any, bool]:
    try:
        futures = build_futures_client()
    except Exception:
        logger.warning("admin partner account client unavailable")
        return AccountValueError(reason="no_client"), None, False
    return portal._read_v_cached(conn, futures, now_ms=now_ms), futures, True


def _overview_body(snap: dict[str, Any]) -> dict[str, Any]:
    error_text = None
    if not snap["account_ok"] and isinstance(snap["error_code"], str):
        error_text = pa.thai_reason(snap["error_code"], detail=str(snap["error_detail"] or ""))
    warning = None
    status = snap["unrecorded_status"]
    count = int(snap["unrecorded_count"] or 0)
    if status == "unrecorded" and count > 0:
        warning = f"มีเงินโอนที่ยังไม่บันทึก {count} รายการ — ตัวเลข partner ยังไม่ถูกต้อง"
    elif status == "unknown":
        warning = "กำลังตรวจยอดโอน — ตัวเลข partner อาจยังไม่ถูกต้อง"
    partners = []
    for row in snap["partners"]:
        partners.append(
            {
                "id": row["id"],
                "name": row["name"],
                "state": row["state"],
                "bound": bool(row["bound"]),
                "joined_ms": None if row["joined_ms"] is None else int(row["joined_ms"]),
                "units": _dec(row["units"]),
                "cost": _dec(row["cost"]),
                "share": row["share"],
                "value": _dec(row["value"]),
                "profit": _dec(row["profit"]),
                "fee_if_closed": _dec(row["fee_if_closed"]),
                "fee_bps": int(row["fee_bps"]),
                "fee_source": str(row["fee_source"]),
            }
        )
    return {
        "initialized": bool(snap["initialized"]),
        "account_ok": bool(snap["account_ok"]),
        "error_code": snap["error_code"],
        "error_text": error_text,
        "warning_text": warning,
        "as_of_ms": int(snap["now_ms"]),
        "stamp": snap["stamp"],
        "read_at_ms": snap["read_at_ms"],
        "value": _dec(snap["value"]),
        "wallet": _dec(snap["wallet"]),
        "unrealized": _dec(snap["unrealized"]),
        "open_positions": snap["open_positions"],
        "due": _dec(snap["due"]),
        "units": _dec(snap["units"]),
        "nav": _dec(snap["nav"]),
        "nav_error": snap["nav_error"],
        "show_valuation": bool(snap["show_valuation"]),
        "unrecorded_status": snap["unrecorded_status"],
        "unrecorded_count": count,
        "awaiting_thb": int(snap["awaiting_thb"] or 0),
        "closed_count": int(snap["closed_count"] or 0),
        "pending_count": int(snap["pending_count"] or 0),
        "verify_ok": bool(snap["verify_ok"]),
        "verify_mismatch_count": int(snap["verify_mismatch_count"] or 0),
        "partners": partners,
    }


def _due_body(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out = []
    for row in rows:
        kind = str(row["kind"])
        out.append(
            {
                "section": row["section"],
                "name": row["name"],
                "kind": kind,
                "kind_label": "เศษค้าง" if kind == "carry" else pa.kind_th(kind),
                "amount": _dec(row["amount"]),
                "age_ms": None if row["age_ms"] is None else int(row["age_ms"]),
                "expires_at_ms": None if row["expires_at_ms"] is None else int(row["expires_at_ms"]),
            }
        )
        if row["section"] == "due" and row.get("request_id"):
            out[-1]["request_id"] = str(row["request_id"])
    return {"rows": out}


def _closed_body(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "rows": [
            {
                "id": row["id"],
                "name": row["name"],
                "closed_at_ms": row["closed_at_ms"],
                "cash": _dec(row["cash"]),
                "status": row["status"],
            }
            for row in rows
        ]
    }


@router.get("/overview")
def partner_overview(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    now_ms = _now_ms()
    conn = _open_read_only()
    try:
        av, futures, guard = _account(conn, now_ms=now_ms)
        snap = pa.overview_snapshot(conn, av, now_ms=now_ms, futures=futures, read_guard=guard)
    except sqlite3.Error as e:
        logger.warning("admin partner read-only query failed (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    except Exception:
        logger.warning("admin partner overview read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return _overview_body(snap)


@router.get("/due")
def partner_due(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    now_ms = _now_ms()
    conn = _open_read_only()
    try:
        rows = pa.due_snapshot(conn, now_ms=now_ms)
    except sqlite3.Error as e:
        logger.warning("admin partner read-only query failed (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    except Exception:
        logger.warning("admin partner due read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return _due_body(rows)


@router.get("/closed")
def partner_closed(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    conn = _open_read_only()
    try:
        rows = pa.closed_snapshot(conn)
    except sqlite3.Error as e:
        logger.warning("admin partner read-only query failed (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    except Exception:
        logger.warning("admin partner closed read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return _closed_body(rows)


@router.get("/kyc")
def payout_list(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    conn = _open_read_only()
    try:
        rows = pa.kyc_list_snapshot(conn)
    except sqlite3.Error as e:
        logger.warning("admin partner read-only query failed (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    except Exception:
        logger.warning("admin partner kyc read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return {"rows": rows}


@router.get("/verify")
def partner_verify(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    conn = _open_read_only()
    try:
        body = pa.verify_snapshot(conn)
    except sqlite3.Error as e:
        logger.warning("admin partner read-only query failed (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    except Exception:
        logger.warning("admin partner verify read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return body


def _owner_send(text: str, **kwargs: Any) -> int | None:
    """Owner chat by default. A partner send (chat_id) keeps its chat and protect_content."""
    chat_id = kwargs.get("chat_id")
    return send_message(
        text,
        reply_markup=kwargs.get("reply_markup"),
        chat_id=None if chat_id is None else str(chat_id),
        protect_content=bool(kwargs.get("protect_content", False)),
    )


def _owner_edit(message_id: int, text: str, **kwargs: Any) -> bool:
    reply_markup = kwargs.get("reply_markup")
    return edit_message(message_id, text, reply_markup=reply_markup)


def _public_failure(captured: list[str], result: dict[str, Any]) -> dict[str, Any]:
    message = captured[-1] if captured else pa.thai_reason(str(result.get("reason") or ""))
    if "/start " in message:
        message = "ทำไม่สำเร็จ"
    return {"ok": False, "reason": str(result.get("reason") or "failed"), "message_th": message}


@router.get("/settings")
def partner_settings(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    conn = _open_read_only()
    try:
        body = ps.settings_snapshot(conn)
    except sqlite3.Error as e:
        logger.warning("admin partner read-only query failed (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    except Exception:
        logger.warning("admin partner settings read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return body


@router.get("/commands")
def partner_commands(limit: int = 50, _auth: None = Depends(_require_auth)) -> dict[str, Any]:
    cap = 50 if limit > 50 else limit
    if cap < 1:
        cap = 1
    conn = _open_read_only()
    try:
        rows = pa.list_web_commands(conn, limit=cap, now_ms=_now_ms())
    except sqlite3.Error as e:
        logger.warning("admin partner read-only query failed (%s)", type(e).__name__)
        raise _db_unavailable("db_unreadable") from None
    except Exception:
        logger.warning("admin partner commands read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return {"rows": rows}


@router.post("/command")
async def partner_command(request: Request, _auth: None = Depends(_require_write)) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail=pa.HELP_TEXT) from None
    # DB, Binance and Telegram calls block; keep them off the event loop (public portal, /healthz).
    result: dict[str, Any] = await run_in_threadpool(_run_command, body)
    return result


def _run_command(body: Any) -> dict[str, Any]:
    composed = pa.compose_web_command(body)
    if not composed.get("ok"):
        raise HTTPException(status_code=400, detail=str(composed.get("message_th") or pa.HELP_TEXT))
    cmd = str(composed["cmd"])
    cmd_text = str(composed["cmd_text"])
    partner_name = composed.get("partner_name")
    name = None if partner_name is None else str(partner_name)
    now_ms = _now_ms()
    conn = open_db(_db_path())
    try:
        if cmd in pa.WEB_GATED_CMDS:
            token = pa.new_web_token()
            row_id = pa.record_web_command(
                conn,
                cmd_text=cmd_text,
                cmd=cmd,
                partner_name=name,
                status="pending",
                reason=None,
                now_ms=now_ms,
                token=token,
                expires_ms=now_ms + 600_000,
                decided_ms=None,
            )
            try:
                markup = pa.web_gate_markup(row_id, token)
            except ValueError:
                pa.mark_web_command(conn, row_id, "failed", reason="callback_too_long", now_ms=now_ms)
                logger.info("admin partner command cmd=%s status=failed id=%s", cmd, row_id)
                return {"ok": False, "reason": "callback_too_long", "message_th": "ทำไม่สำเร็จ"}
            sent = _owner_send(pa.web_gate_text(cmd_text), reply_markup=markup)
            if sent is None:
                pa.mark_web_command(conn, row_id, "failed", reason="telegram_unavailable", now_ms=now_ms)
                logger.info("admin partner command cmd=%s status=failed id=%s", cmd, row_id)
                return dict(_TELEGRAM_DOWN)
            logger.info("admin partner command cmd=%s status=pending id=%s", cmd, row_id)
            return {
                "ok": True,
                "status": "awaiting_telegram_confirm",
                "expires_at_ms": now_ms + 600_000,
            }
        captured: list[str] = []
        owner_failed: list[bool] = []

        def _send(text: str, **kwargs: Any) -> int | None:
            sent = _owner_send(text, **kwargs)
            if kwargs.get("chat_id") is None:
                captured.append(str(text))
                if sent is None:
                    owner_failed.append(True)
            return sent

        try:
            futures = build_futures_client()
        except Exception:
            logger.warning("admin partner command client unavailable")
            futures = None
        result = pa.dispatch_admin_command(
            conn,
            cmd_text,
            send=_send,
            edit=_owner_edit,
            futures=futures,
            now_ms=now_ms,
            entered_by="web",
        )
        telegram_down = bool(owner_failed)
        status = "dispatched" if result.get("ok") and not telegram_down else "failed"
        if telegram_down:
            reason: str | None = "telegram_unavailable"
        else:
            reason = None if result.get("ok") else str(result.get("reason") or "failed")
        if reason is not None and not reason.replace("_", "").isalnum():
            reason = "failed"
        row_id = pa.record_web_command(
            conn,
            cmd_text=cmd_text,
            cmd=cmd,
            partner_name=name,
            status=status,
            reason=None if status == "dispatched" else reason,
            now_ms=now_ms,
            token=None,
            expires_ms=now_ms,
            decided_ms=now_ms,
        )
        logger.info("admin partner command cmd=%s status=%s id=%s", cmd, status, row_id)
        if telegram_down:
            # Never claim sent_to_telegram when an owner-chat send failed.
            return dict(_TELEGRAM_DOWN_STAGED if result.get("ok") else _TELEGRAM_DOWN)
        if not result.get("ok"):
            return _public_failure(captured, result)
        return {"ok": True, "status": "sent_to_telegram"}
    finally:
        conn.close()


@router.post("/due/{request_id}/resend")
def partner_due_resend(
    request_id: str,
    _auth: None = Depends(_require_write),
) -> dict[str, Any]:
    conn = open_db(_db_path())
    try:
        match = None
        for row in fx.open_settlements(conn):
            if str(row.get("stage") or "") == "due" and str(row.get("id") or "") == request_id:
                match = row
                break
        if match is None:
            raise HTTPException(status_code=404, detail="not_due")
        sent = _owner_send(thb.due_line(conn, match, _now_ms()), reply_markup=pa._paid_button(request_id))
    except HTTPException:
        raise
    except Exception:
        logger.warning("admin partner due resend failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    if sent is None:
        return dict(_TELEGRAM_DOWN)
    logger.info("admin partner command cmd=due_resend status=sent id=%s", request_id)
    return {"ok": True, "status": "sent_to_telegram"}
