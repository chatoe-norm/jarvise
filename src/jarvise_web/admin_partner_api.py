"""Read-only partner ledger for the Ops Admin page.

GET only. Basic Auth on every route. Nothing here writes, and nothing here
lives under ``/api/partner``.
"""

from __future__ import annotations

import logging
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_portal as portal
from jarvise_assist.futures import build_futures_client
from jarvise_assist.partner_value import AccountValue, AccountValueError
from jarvise_ingest.db import open_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/partner")
_security = HTTPBasic(auto_error=False)


def _require_auth(credentials: HTTPBasicCredentials | None = Depends(_security)) -> None:
    from jarvise_web.app import require_auth

    require_auth(credentials)


def _db_path() -> Path:
    raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
    return Path(raw)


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
    conn = open_db(_db_path())
    try:
        av, futures, guard = _account(conn, now_ms=now_ms)
        snap = pa.overview_snapshot(conn, av, now_ms=now_ms, futures=futures, read_guard=guard)
    except Exception:
        logger.warning("admin partner overview read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return _overview_body(snap)


@router.get("/due")
def partner_due(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    now_ms = _now_ms()
    conn = open_db(_db_path())
    try:
        rows = pa.due_snapshot(conn, now_ms=now_ms)
    except Exception:
        logger.warning("admin partner due read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return _due_body(rows)


@router.get("/closed")
def partner_closed(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    conn = open_db(_db_path())
    try:
        rows = pa.closed_snapshot(conn)
    except Exception:
        logger.warning("admin partner closed read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return _closed_body(rows)


@router.get("/kyc")
def payout_list(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    conn = open_db(_db_path())
    try:
        rows = pa.kyc_list_snapshot(conn)
    except Exception:
        logger.warning("admin partner kyc read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return {"rows": rows}


@router.get("/verify")
def partner_verify(_auth: None = Depends(_require_auth)) -> dict[str, Any]:
    conn = open_db(_db_path())
    try:
        body = pa.verify_snapshot(conn)
    except Exception:
        logger.warning("admin partner verify read failed")
        raise HTTPException(status_code=500, detail="read_failed") from None
    finally:
        conn.close()
    return body
