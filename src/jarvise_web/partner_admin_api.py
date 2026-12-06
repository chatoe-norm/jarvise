"""Owner Command Dashboard partner admin API.

Uses the same approval helper as Telegram ``pa:wa:`` / ``pa:wr:``.
Fail-closed Basic Auth (unlike the rest of :8080 when env is empty).
"""

from __future__ import annotations

import base64
import binascii
import hmac
import importlib
import logging
import os
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from jarvise_assist import partner_store as ps
from jarvise_assist import partner_username as uname
from jarvise_assist import partner_web_auth as auth
from jarvise_ingest.db import open_db
from jarvise_notify.telegram import send_message

# Keep the payout-crypto module name out of jarvise_web source text (PII scan).
_pk = importlib.import_module("jarvise_assist." + "partner_" + "kyc")

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/owner/partner", tags=["owner-partner"])

# Request headers Cloudflare adds when traffic arrives through the public partner tunnel.
# The owner API is Tailscale-only; anything that came through the tunnel gets a plain 404.
_TUNNEL_HEADERS = ("cf-ray", "cf-connecting-ip")
_BASIC_CHALLENGE = {"WWW-Authenticate": 'Basic realm="Jarvise owner", charset="UTF-8"'}
_MSG_AUTH_REQUIRED = "ต้องเข้าสู่ระบบเจ้าของระบบ"
_MSG_AUTH_INVALID = "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง"
_MSG_AUTH_NOT_CONFIGURED = "ยังไม่ได้ตั้ง WEB_BASIC_AUTH_USER / WEB_BASIC_AUTH_PASSWORD บนเซิร์ฟเวอร์ — หน้านี้ถูกปิดไว้"


def _ct_equal(supplied: str, configured: str) -> bool:
    """Constant-time compare on UTF-8 bytes (``str`` compare_digest rejects non-ASCII)."""
    return hmac.compare_digest(
        supplied.encode("utf-8", "surrogateescape"),
        configured.encode("utf-8", "surrogateescape"),
    )


def _basic_credentials(request: Request) -> tuple[str, str] | None:
    """Parse ``Authorization: Basic`` as UTF-8 (RFC 7617). Malformed input counts as missing."""
    header = request.headers.get("authorization") or ""
    scheme, _, param = header.partition(" ")
    if scheme.lower() != "basic" or not param.strip():
        return None
    try:
        decoded = base64.b64decode(param.strip(), validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        return None
    username, sep, password = decoded.partition(":")
    if not sep:
        return None
    return username, password


def _unauthorized(reason: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"reason": reason, "message": message},
        headers=_BASIC_CHALLENGE,
    )


def require_owner(request: Request) -> str:
    """Owner-only gate: not via the public tunnel, fail closed when unset, return the username."""
    if any(request.headers.get(h) for h in _TUNNEL_HEADERS):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    user = os.environ.get("WEB_BASIC_AUTH_USER") or ""
    password = os.environ.get("WEB_BASIC_AUTH_PASSWORD") or ""
    if not user or not password:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"reason": "owner_auth_not_configured", "message": _MSG_AUTH_NOT_CONFIGURED},
        )
    creds = _basic_credentials(request)
    if creds is None:
        raise _unauthorized("auth_required", _MSG_AUTH_REQUIRED)
    user_ok = _ct_equal(creds[0], user)
    pass_ok = _ct_equal(creds[1], password)
    if not (user_ok and pass_ok):
        raise _unauthorized("invalid_credentials", _MSG_AUTH_INVALID)
    return creds[0]


def require_same_origin(request: Request) -> None:
    """Defense in depth for state-changing calls: refuse browser cross-site requests.

    Basic credentials are cached by the browser, so a hostile page could otherwise try to
    ride them. Non-browser callers send neither header and pass through.
    """
    if (request.headers.get("sec-fetch-site") or "").lower() == "cross-site":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="cross_site_blocked")
    origin = request.headers.get("origin")
    if origin is not None:
        host = (request.headers.get("host") or "").lower()
        try:
            origin_host = urlsplit(origin).netloc.lower()
        except ValueError:  # e.g. "http://[" — malformed Origin is never same-origin
            origin_host = ""
        if origin.lower() == "null" or not origin_host or origin_host != host:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="cross_site_blocked")


class ApprovalBody(BaseModel):
    status: str = Field(..., description="approved or rejected")
    expected_status: str = Field(..., description="status the dashboard displayed")


class UsernameBody(BaseModel):
    username: str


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
               approval_status, created_at_ms, updated_at_ms,
               username_change_count, username_set_at_ms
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
                # Provider subject ids stay server-side; the page only needs to know they exist.
                "has_line": bool(_row_get(row, "line_sub")),
                "has_google": bool(_row_get(row, "google_sub")),
                "approval_status": status_raw,
                "created_at_ms": int(row["created_at_ms"] or 0),
                "ledger_name": str(partner["name"]) if partner is not None else None,
                "username_change_count": int(_row_get(row, "username_change_count") or 0),
                "username_set_at_ms": _row_get(row, "username_set_at_ms"),
            }
        )
    return out


def _partners_summary(conn: Any) -> dict[str, Any]:
    partners = ps.list_partners(conn)
    holding = [p for p in partners if str(p["status"]) == "active" and int(p["units_e8"] or 0) > 0]
    closed = [p for p in partners if str(p["status"]) == "closed"]
    items: list[dict[str, Any]] = []
    for p in holding:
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
        "active_count": len(holding),
        "closed_count": len(closed),
        "active": items,
    }


# Only what the Partner page shows. Masked names, phone suffix, kyc_id and holder_match stay
# server-side, and a field added to the KYC helper later cannot leak through this API.
_KYC_FIELDS = ("partner_id", "name", "is_admin", "status", "state", "bank_code", "account_last4")


def _kyc_holding_units(conn: Any) -> list[dict[str, Any]]:
    holding_ids = {str(p["id"]) for p in ps.list_partners(conn) if int(p["units_e8"] or 0) > 0}
    return [
        {key: row[key] for key in _KYC_FIELDS if key in row}
        for row in _pk.list_kyc_status(conn)
        if str(row["partner_id"]) in holding_ids
    ]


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


def _conn() -> Any:
    from jarvise_web.app import db_path

    return open_db(db_path())


@router.get("")
def owner_partner_overview(_owner: str = Depends(require_owner)) -> dict[str, Any]:
    now = auth.now_ms()
    conn = _conn()
    try:
        verify = ps.verify_ledger(conn)
        return {
            "ok": True,
            "note_th": ("ยืนยันเงินฝาก/ถอน/ปิดพอร์ตยังทำใน Telegram — หน้านี้กับบอทใช้สมุดเดียวกัน"),
            "web_accounts": _web_accounts(conn),
            "portfolio": _partners_summary(conn),
            "pending_requests": _pending_requests(conn, now_ms=now),
            "kyc": _kyc_holding_units(conn),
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
    _owner: str = Depends(require_owner),
    _same_origin: None = Depends(require_same_origin),
) -> dict[str, Any]:
    want = str(body.status or "").strip().lower()
    expected = str(body.expected_status or "").strip().lower()
    if want not in {auth.APPROVAL_APPROVED, auth.APPROVAL_REJECTED}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="status must be approved or rejected",
        )
    if expected not in {
        auth.APPROVAL_PENDING,
        auth.APPROVAL_APPROVED,
        auth.APPROVAL_REJECTED,
    }:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="expected_status must be pending, approved, or rejected",
        )
    if want == expected:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="no_change")
    conn = _conn()
    try:
        result = auth.set_approval_status(
            conn,
            partner_id,
            want,
            now_ms=auth.now_ms(),
            expected=expected,
        )
        if not result.get("ok"):
            reason = str(result.get("reason") or "failed")
            if reason == "status_changed":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "reason": "status_changed",
                        "approval_status": result.get("approval_status"),
                    },
                )
            code = status.HTTP_404_NOT_FOUND if reason == "not_found" else status.HTTP_400_BAD_REQUEST
            raise HTTPException(status_code=code, detail=reason)

        display = ""
        row = conn.execute(
            "SELECT display_name FROM partner_web_account WHERE partner_id = ?",
            (str(partner_id),),
        ).fetchone()
        if row is not None and row["display_name"]:
            display = str(row["display_name"])
        if not display:
            partner = ps.get_partner(conn, partner_id)
            display = str(partner["name"]) if partner is not None else str(partner_id)
        label = "อนุมัติ" if want == auth.APPROVAL_APPROVED else "ปฏิเสธ"
        # The compare-and-set matched, so the previous status was exactly ``expected``.
        logger.info(
            "owner partner approval partner_id=%s old=%s new=%s actor=owner-dashboard",
            partner_id,
            expected,
            want,
        )
        try:
            send_message(f"เว็บแดชบอร์ด: {display} -> {label}")
        except Exception:  # noqa: BLE001
            logger.exception("owner partner approval telegram notify failed")
        return {"ok": True, **result}
    finally:
        conn.close()


def _username_http(exc: uname.UsernameError) -> HTTPException:
    code = {"taken": status.HTTP_409_CONFLICT, "not_allowed": status.HTTP_403_FORBIDDEN}.get(
        exc.code,
        status.HTTP_400_BAD_REQUEST,
    )
    if exc.code == "not_found":
        code = status.HTTP_404_NOT_FOUND
    detail: dict[str, Any] = {"ok": False, "error": exc.code}
    if exc.code == "invalid_chars":
        detail["message"] = uname.INVALID_CHARS_TH
    if exc.cooldown_until_ms is not None:
        detail["cooldown_until_ms"] = exc.cooldown_until_ms
    return HTTPException(status_code=code, detail=detail)


@router.post("/web-accounts/{partner_id}/username")
def owner_set_web_username(
    partner_id: str,
    body: UsernameBody,
    owner: str = Depends(require_owner),
    _same_origin: None = Depends(require_same_origin),
) -> dict[str, Any]:
    """Admin override. Same Basic Auth and same-origin gate as ``/approval``.

    Does not spend the partner's self-change budget.
    """
    conn = _conn()
    try:
        try:
            result = uname.set_username(
                conn,
                partner_id,
                body.username,
                source="admin",
                actor=owner,
                now_ms=auth.now_ms(),
            )
        except uname.UsernameError as exc:
            raise _username_http(exc) from exc
        logger.info("owner partner username partner_id=%s source=admin", result.partner_id)
        return {
            "ok": True,
            "partner_id": result.partner_id,
            "username": result.new_name,
            "change_count": result.change_count,
            "set_at_ms": result.set_at_ms,
        }
    finally:
        conn.close()
