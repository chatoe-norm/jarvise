"""Owner Command Dashboard partner admin API.

Uses the same approval helper as Telegram ``pa:wa:`` / ``pa:wr:``.
Protected by dashboard Basic Auth (same as other ``/api/*`` owner routes).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from jarvise_assist import partner_kyc as pk
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import open_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/owner/partner", tags=["owner-partner"])
security = HTTPBasic(auto_error=False)


def _db_path() -> Path:
    raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
    return Path(raw)


def require_owner(credentials: HTTPBasicCredentials | None = Depends(security)) -> None:
    """Reuse Command Dashboard Basic Auth without importing the FastAPI app graph."""
    from jarvise_web.app import require_auth

    require_auth(credentials)


class ApprovalBody(BaseModel):
    status: str = Field(..., description="approved or rejected")


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    try:
        if key in row.keys():
            return row[key]
    except Exception:  # noqa: BLE001
        pass
    return default


def _web_accounts(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT partner_id, email, display_name, line_sub, google_sub,
               approval_status, created_at_ms, updated_at_ms, totp_enabled
        FROM partner_web_account
        ORDER BY created_at_ms DESC, partner_id
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        pid = str(row["partner_id"])
        status_raw = str(_row_get(row, "approval_status") or auth.APPROVAL_APPROVED)
        if status_raw not in {
            auth.APPROVAL_PENDING,
            auth.APPROVAL_APPROVED,
            auth.APPROVAL_REJECTED,
        }:
            status_raw = auth.APPROVAL_APPROVED
        partner = ps.get_partner(conn, pid)
        out.append(
            {
                "partner_id": pid,
                "display_name": str(row["display_name"] or ""),
                "email": row["email"],
                "line_sub": _row_get(row, "line_sub"),
                "google_sub": _row_get(row, "google_sub"),
                "approval_status": status_raw,
                "created_at_ms": int(row["created_at_ms"] or 0),
                "updated_at_ms": int(row["updated_at_ms"] or 0),
                "totp_enabled": int(row["totp_enabled"] or 0) == 1,
                "ledger_name": str(partner["name"]) if partner is not None else None,
                "ledger_status": str(partner["status"]) if partner is not None else None,
            }
        )
    return out


def _partners_summary(conn: Any) -> dict[str, Any]:
    partners = ps.list_partners(conn)
    active = [p for p in partners if str(p["status"]) == "active"]
    closed = [p for p in partners if str(p["status"]) == "closed"]
    items: list[dict[str, Any]] = []
    for p in active:
        items.append(
            {
                "partner_id": str(p["id"]),
                "name": str(p["name"]),
                "is_admin": int(p["is_admin"] or 0) == 1,
                "units_e8": int(p["units_e8"] or 0),
                "cost_usdt": format(ps.usdt_from_micro(int(p["cost_micro"] or 0)), "f"),
                "telegram_bound": p["telegram_user_id"] is not None,
            }
        )
    return {
        "active_count": len(active),
        "closed_count": len(closed),
        "active": items,
    }


def _pending_requests(conn: Any, *, now_ms: int) -> list[dict[str, Any]]:
    rows = ps.list_pending_requests(conn, now_ms=now_ms)
    out: list[dict[str, Any]] = []
    for row in rows:
        pid = str(row["partner_id"])
        partner = ps.get_partner(conn, pid)
        out.append(
            {
                "request_id": str(row["id"]),
                "partner_id": pid,
                "partner_name": str(partner["name"]) if partner is not None else pid,
                "kind": str(row["kind"]),
                "created_at_ms": int(row["created_at_ms"] or 0),
                "expires_at_ms": int(row["expires_at_ms"] or 0),
                "confirm_on": "telegram",
            }
        )
    return out


@router.get("")
def owner_partner_overview(_: None = Depends(require_owner)) -> dict[str, Any]:
    now = auth.now_ms()
    conn = open_db(_db_path())
    try:
        verify = ps.verify_ledger(conn)
        return {
            "ok": True,
            "note_th": ("ยืนยันเงินฝาก/ถอน/ปิดพอร์ตยังทำใน Telegram — หน้านี้กับบอทใช้สมุดเดียวกัน"),
            "web_accounts": _web_accounts(conn),
            "portfolio": _partners_summary(conn),
            "pending_requests": _pending_requests(conn, now_ms=now),
            "kyc": pk.list_kyc_status(conn),
            "ledger": {
                "ok": bool(verify.get("ok")),
                "mismatch_count": len(verify.get("mismatches") or []),
            },
            "at_ms": now,
        }
    finally:
        conn.close()


@router.post("/web-accounts/{partner_id}/approval")
def owner_set_web_approval(
    partner_id: str,
    body: ApprovalBody,
    _: None = Depends(require_owner),
) -> dict[str, Any]:
    want = str(body.status or "").strip().lower()
    if want not in {auth.APPROVAL_APPROVED, auth.APPROVAL_REJECTED}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="status must be approved or rejected",
        )
    conn = open_db(_db_path())
    try:
        result = auth.set_approval_status(conn, partner_id, want, now_ms=auth.now_ms())
        if not result.get("ok"):
            reason = str(result.get("reason") or "failed")
            code = status.HTTP_404_NOT_FOUND if reason == "not_found" else status.HTTP_400_BAD_REQUEST
            raise HTTPException(status_code=code, detail=reason)
        return {"ok": True, **result}
    finally:
        conn.close()
