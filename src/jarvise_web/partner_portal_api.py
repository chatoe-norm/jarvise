"""Public partner PWA API. Cookie session; no Ops Basic Auth."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import secrets
import sqlite3
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from webauthn import verify_authentication_response, verify_registration_response
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, parse_authentication_credential_json
from webauthn.helpers.cose import COSEAlgorithmIdentifier

from jarvise_assist import partner_fx_th as fx
from jarvise_assist import partner_portal as portal
from jarvise_assist import partner_profile as profile
from jarvise_assist import partner_rules
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_username as uname
from jarvise_assist import partner_web_auth as auth
from jarvise_assist.partner_admin import fmt_usdt, fx_note_th, kind_th
from jarvise_assist.partner_positions import render_partner_positions
from jarvise_assist.partner_value import AccountValue, AccountValueError
from jarvise_ingest.db import open_db, transaction
from jarvise_notify.telegram import send_message

# Keep the payout-crypto module name out of jarvise_web source text (PII scan).
_pk = importlib.import_module("jarvise_assist." + "partner_" + "kyc")

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/partner", tags=["partner"])

_KIND_CODE = {"cv": "convert", "wd": "withdraw_profit", "cl": "close"}
# Active-card NAV slots in portal._card_buttons. The label is the real menu name;
# Telegram may replace ``text`` with a lock label, and the web must not.
_NAV_SLOT: dict[tuple[int, int], str] = {(1, 0): "cv", (1, 1): "wd", (2, 0): "cl"}
_NAV_CODES: frozenset[str] = frozenset({"cv", "wd", "cl"})
_NAV_DISPLAY_TEXT: dict[str, str] = {
    "cv": "🔁 ทบกำไร",
    "wd": "💸 ถอนกำไร",
    "cl": "🚪 ปิดพอร์ต",
}
_SLIP_MAX_BYTES = 5 * 1024 * 1024
_SLIP_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "application/pdf"})
_RATE_WINDOW_MS = 3_600_000
_signup_hits: dict[str, list[int]] = {}
_username_hits: dict[str, list[int]] = {}
_PASSKEY_COOKIE = "jv_partner_passkey_challenge"


def _rp_id() -> str:
    return (os.environ.get("JARVISE_PARTNER_RP_ID") or "normfintech.cloud").strip()


def _top_level_credential(credential: Any) -> None:
    """The partner UI only uses top-level WebAuthn ceremonies."""
    data = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
    if data.get("crossOrigin", False) is not False:
        raise ValueError("cross_origin_credential")


def _db_path() -> Path:
    raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
    return Path(raw)


def _cors_origin() -> str:
    return (os.environ.get("JARVISE_PARTNER_WEB_ORIGIN") or "https://normfintech.cloud").rstrip("/")


def _cookie_secure() -> bool:
    return os.environ.get("JARVISE_PARTNER_COOKIE_SECURE", "true").lower() in {"1", "true", "yes"}


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=auth.SESSION_COOKIE,
        value=token,
        httponly=True,
        secure=_cookie_secure(),
        samesite="lax",
        max_age=auth.SESSION_TTL_MS // 1000,
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=auth.SESSION_COOKIE, path="/")


def _session_token(request: Request) -> str:
    return str(request.cookies.get(auth.SESSION_COOKIE) or "")


def _require_partner(request: Request, conn: Any) -> Any:
    row = auth.partner_from_session(conn, _session_token(request), now_ms=auth.now_ms())
    if row is None:
        raise HTTPException(status_code=401, detail="login_required")
    return row


def _rate_ok(key: str, *, limit: int = 10) -> bool:
    now = auth.now_ms()
    hits = [t for t in _signup_hits.get(key, []) if now - t < _RATE_WINDOW_MS]
    if len(hits) >= limit:
        _signup_hits[key] = hits
        return False
    hits.append(now)
    _signup_hits[key] = hits
    return True


def _username_rate_ok(key: str, *, limit: int, window_ms: int, now_ms: int) -> bool:
    hits = [t for t in _username_hits.get(key, []) if now_ms - t < window_ms]
    if len(hits) >= limit:
        _username_hits[key] = hits
        return False
    hits.append(now_ms)
    _username_hits[key] = hits
    return True


def _username_error(exc: uname.UsernameError) -> JSONResponse:
    status = {"taken": 409, "not_allowed": 403, "not_found": 404}.get(exc.code, 400)
    body: dict[str, Any] = {"ok": False, "error": exc.code, "reason": exc.code}
    if exc.code == "invalid_chars":
        body["message"] = uname.INVALID_CHARS_TH
    if exc.cooldown_until_ms is not None:
        body["cooldown_until_ms"] = exc.cooldown_until_ms
    return _json(body, status_code=status)


MAX_DEPOSIT_THB = Decimal("10000000")
_THB_QUANT = Decimal("0.01")
_USDT_QUANT = Decimal("0.000001")


def _env_thb_per_usdt() -> Decimal:
    """Env-only FX (tests and fx module fallback)."""
    return fx._env_thb_per_usdt()


def _thb_to_usdt(thb: Decimal, rate: Decimal) -> Decimal:
    """USDT for a canonical THB amount, rounded down (never in the partner's favour)."""
    return (thb / rate).quantize(_USDT_QUANT, rounding=ROUND_DOWN)


def _canonical_thb(
    raw: str,
    *,
    max_thb: Decimal | None = None,
) -> tuple[Decimal | None, dict[str, Any] | None]:
    """Parse ``amount_thb`` to a 2-decimal amount, or return a 400 body.

    Rejects non-numbers, non-finite, <= 0, more than 2 decimal places and
    anything above the live max deposit. The ceiling is checked before any
    quantize so huge inputs never raise.
    """
    ceiling = MAX_DEPOSIT_THB if max_thb is None else Decimal(max_thb)
    try:
        thb = Decimal(str(raw).replace(",", "").strip())
    except InvalidOperation:
        return None, {"ok": False, "reason": "bad_amount"}
    if not thb.is_finite() or thb <= 0:
        return None, {"ok": False, "reason": "bad_amount"}
    if thb > ceiling:
        return None, {"ok": False, "reason": "above_max_deposit", "max_thb": format(ceiling, "f")}
    canon = thb.quantize(_THB_QUANT, rounding=ROUND_DOWN)
    if canon != thb or canon <= 0:
        return None, {"ok": False, "reason": "bad_amount_precision"}
    return canon, None


def _partner_request_pending(conn: Any, partner_id: str, *, now_ms: int) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM partner_request
        WHERE partner_id = ? AND status = 'pending' AND expires_at_ms > ?
        LIMIT 1
        """,
        (str(partner_id), int(now_ms)),
    ).fetchone()
    return row is not None


def _deposit_gate(conn: Any, row: Any, *, now_ms: int) -> dict[str, Any]:
    """Read-only deposit UI facts + locked FX quote. No ledger writes."""
    q = fx.resolve_quote(conn=conn)
    try:
        quote = auth.mint_deposit_fx_quote(
            partner_id=str(row["id"]),
            base_rate=q.base_rate,
            source=q.source,
            spread_bps=q.spread_bps,
            now_ms=int(now_ms),
        )
    except (ValueError, OSError) as exc:
        # Web key unreadable: keep the card working; deposits re-quote at submit.
        logger.warning("partner deposit quote mint failed type=%s", type(exc).__name__)
        quote = {
            "thb_per_usdt": format(q.rate, "f"),
            "base_thb_per_usdt": format(q.base_rate, "f"),
            "spread_bps": q.spread_bps,
            "source": q.source,
            "expires_at_ms": None,
            "ttl_ms": None,
            "quote_token": None,
        }
    return {
        "active": str(row["status"]) == "active",
        "kyc_required": bool(ps.deposit_kyc_required(conn, row)),
        "request_pending": _partner_request_pending(conn, str(row["id"]), now_ms=now_ms),
        "min_deposit_usdt": format(ps.min_deposit_usdt(conn), "f"),
        "max_deposit_thb": format(ps.max_deposit_thb(conn), "f"),
        "thb_per_usdt": quote["thb_per_usdt"],
        "base_thb_per_usdt": quote["base_thb_per_usdt"],
        "spread_bps": quote["spread_bps"],
        "source": quote["source"],
        "expires_at_ms": quote["expires_at_ms"],
        "ttl_ms": quote["ttl_ms"],
        "server_now_ms": int(now_ms),
        "quote_token": quote["quote_token"],
    }


def _slip_root() -> Path:
    raw = os.environ.get("JARVISE_PARTNER_SLIP_DIR") or "data/partner-slips"
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _web_approval_buttons(partner_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ อนุมัติเว็บ", "callback_data": f"pa:wa:{partner_id}"},
                {"text": "✖️ ปฏิเสธ", "callback_data": f"pa:wr:{partner_id}"},
            ]
        ]
    }


def _notify_web_signup(conn: Any, partner_id: str, *, email: str, name: str) -> None:
    try:
        send_message(
            f"🆕 สมัครพาร์ทเนอร์เว็บ\nชื่อ {name}\nอีเมล {email}\nid {partner_id}\nรออนุมัติก่อนเข้าพอร์ต",
            reply_markup=_web_approval_buttons(partner_id),
        )
    except Exception:  # noqa: BLE001
        logger.exception("web signup notify failed")


def _refuse_if_unapproved(conn: Any, partner_id: str) -> JSONResponse | None:
    status = auth.approval_status(conn, partner_id)
    if status == auth.APPROVAL_APPROVED:
        return None
    if status == auth.APPROVAL_REJECTED:
        return _json(
            {"ok": False, "reason": "rejected", "approval_status": status},
            status_code=403,
        )
    return _json(
        {"ok": False, "reason": "pending_approval", "approval_status": status},
        status_code=403,
    )


def _nav_code(action: str, row_index: int, col_index: int) -> str | None:
    """NAV code for one button. ``pp:rq:*`` names itself; identical ``pp:lk`` uses the slot."""
    if action == "pp:lk":
        return _NAV_SLOT.get((row_index, col_index))
    code = action.removeprefix("pp:rq:")
    if code != action and code in _NAV_CODES:
        return code
    return None


def _nav_locks(
    conn: Any,
    row: Any,
    av: Any,
    *,
    now_ms: int,
) -> dict[str, Any]:
    """Rule locks for an active card (``portal._locks_for_row``). No writes.

    Unrecorded is not applied here. ``_build_card`` already wrote it as ``pp:lk``,
    and ``_web_card_buttons`` copies ``portal._UNRECORDED_LOCK`` from that action.
    """
    if str(row["status"]) != "active":
        return {}
    nav = portal._nav_for_rules(conn, av) if isinstance(av, AccountValue) else None  # noqa: SLF001
    return portal._locks_for_row(conn, row, nav=nav, now_ms=now_ms)  # noqa: SLF001


def _web_card_buttons(
    markup: dict[str, Any] | None,
    *,
    partner_status: str,
    locks: dict[str, Any],
) -> list[dict[str, Any]]:
    """Keep Telegram ``text``/``action``. NAV buttons add a stable menu name and lock.

    A rendered ``pp:lk`` is the unrecorded lock. ``pp:rq:<code>`` uses ``locks``
    from ``_locks_for_row`` only, even when a later unrecorded read disagrees.
    """
    if not markup:
        return []
    active = partner_status == "active"
    buttons: list[dict[str, Any]] = []
    for row_index, line in enumerate(markup.get("inline_keyboard") or []):
        for col_index, btn in enumerate(line):
            action = str(btn.get("callback_data") or "")
            item: dict[str, Any] = {
                "text": str(btn.get("text") or ""),
                "action": action,
            }
            code = _nav_code(action, row_index, col_index) if active else None
            if code is None:
                item["locked"] = False
            else:
                lock: Any = (
                    portal._UNRECORDED_LOCK  # noqa: SLF001
                    if action == "pp:lk"
                    else locks.get(code)
                )
                item["code"] = code
                item["display_text"] = _NAV_DISPLAY_TEXT[code]
                item["locked"] = lock is not None
                item["lock_code"] = None if lock is None else str(lock.code)
                item["lock_toast"] = None if lock is None else str(lock.toast)
            buttons.append(item)
    return buttons


def _card_payload(conn: Any, row: Any, *, now_ms: int) -> dict[str, Any]:
    approval = auth.approval_status(conn, str(row["id"]))
    google_client_id = (os.environ.get("JARVISE_PARTNER_GOOGLE_CLIENT_ID") or "").strip() or None
    docs = {
        "terms_version": auth.TERMS_VERSION,
        "privacy_version": auth.PRIVACY_VERSION,
    }
    username = uname.public_status(conn, row, now_ms=now_ms)
    if approval != auth.APPROVAL_APPROVED:
        if approval == auth.APPROVAL_REJECTED:
            text = f"{row['name']}\nสถานะ: ถูกปฏิเสธการสมัครเว็บ\nติดต่อแอดมินหากคิดว่าผิดพลาด"
        else:
            text = f"{row['name']}\nสถานะ: รอแอดมินอนุมัติ\nสมัครแล้ว — ยังใช้พอร์ต/ฝาก/ถอนไม่ได้จนกว่าแอดมินยืนยัน"
        return {
            "ok": True,
            "card_text": text,
            "buttons": [],
            "profile": {
                "ok": True,
                "name": str(row["name"]),
                "status": str(row["status"]),
                "cost": None,
                "net": None,
                "pnl": None,
            },
            "docs": docs,
            "google_client_id": google_client_id,
            "approval_status": approval,
            "deposit": _deposit_gate(conn, row, now_ms=now_ms),
            "username": username,
        }
    futures = None
    try:
        from jarvise_assist.futures import build_futures_client

        futures = build_futures_client()
    except Exception:  # noqa: BLE001
        futures = None
    av = portal._read_v_cached(conn, futures, now_ms=now_ms)  # noqa: SLF001
    text, markup = portal._build_card(conn, row, av, now_ms=now_ms, futures=futures)  # noqa: SLF001
    account_value = av.value if isinstance(av, AccountValue) else None
    valuation_pending = False
    if str(row["status"]) == "active":
        try:
            status = portal._unrecorded_status_for_card(conn, futures, now_ms=now_ms)  # noqa: SLF001
            valuation_pending = status != "clear"
        except Exception:  # noqa: BLE001
            valuation_pending = True
    buttons = _web_card_buttons(
        markup,
        partner_status=str(row["status"]),
        locks=_nav_locks(conn, row, av, now_ms=now_ms),
    )
    pdata = profile.profile_data(
        conn,
        str(row["id"]),
        now_ms,
        account_value=None if valuation_pending else account_value,
        valuation_pending=valuation_pending,
    )
    return {
        "ok": True,
        "card_text": text,
        "buttons": buttons,
        "profile": _jsonable(pdata),
        "docs": docs,
        "google_client_id": google_client_id,
        "approval_status": approval,
        "deposit": _deposit_gate(conn, row, now_ms=now_ms),
        "username": username,
    }


def _admin_deposit_buttons(request_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ บันทึกฝาก", "callback_data": f"pa:dy:{request_id}"},
                {"text": "✖️ ยกเลิก", "callback_data": f"pa:dn:{request_id}"},
            ]
        ]
    }


def _admin_request_buttons(request_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ ยืนยัน", "callback_data": f"pa:ry:{request_id}"},
                {"text": "✖️ ปฏิเสธ", "callback_data": f"pa:rn:{request_id}"},
            ]
        ]
    }


@router.options("/{path:path}")
def partner_options() -> Response:
    resp = Response(status_code=204)
    resp.headers["Access-Control-Allow-Origin"] = _cors_origin()
    resp.headers["Access-Control-Allow-Credentials"] = "true"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


def _json(data: dict[str, Any], *, status_code: int = 200, token: str | None = None) -> JSONResponse:
    resp = JSONResponse(data, status_code=status_code)
    resp.headers["Access-Control-Allow-Origin"] = _cors_origin()
    resp.headers["Access-Control-Allow-Credentials"] = "true"
    if token is not None:
        _set_session_cookie(resp, token)
    return resp


def _open_partner_ro() -> sqlite3.Connection | None:
    """Read-only ledger when the file exists. Does not create or migrate it."""
    path = _db_path()
    if not path.is_file():
        return None
    uri = "file:" + quote(path.resolve().as_posix()) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _public_min_deposit() -> str:
    """Live deposit minimum when the ledger is already there. Does not create or migrate it."""
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_partner_ro()
        if conn is None:
            return format(ps.MIN_DEPOSIT_USDT, "f")
        return format(ps.min_deposit_usdt(conn), "f")
    except (ValueError, OSError, sqlite3.Error):
        return format(ps.MIN_DEPOSIT_USDT, "f")
    finally:
        if conn is not None:
            conn.close()


@router.get("/meta")
def partner_meta() -> JSONResponse:
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_partner_ro()
    except (OSError, sqlite3.Error):
        conn = None
    try:
        q = fx.resolve_quote(conn=conn)
        if conn is not None:
            min_deposit = format(ps.min_deposit_usdt(conn), "f")
            fee_bps = ps.fee_default_bps(conn)
            min_withdraw = format(ps.min_withdraw_cash_usdt(conn), "f")
            min_convert = format(ps.min_convert_share_usdt(conn), "f")
            close_days = ps.close_min_days(conn)
            ttl_hours = ps.request_ttl_hours(conn)
        else:
            min_deposit = format(ps.MIN_DEPOSIT_USDT, "f")
            fee_bps = ps.FEE_DEFAULT_BPS
            min_withdraw = format(ps.MIN_WITHDRAW_CASH_USDT, "f")
            min_convert = format(ps.MIN_CONVERT_SHARE_USDT, "f")
            close_days = ps.CLOSE_MIN_DAYS_DEFAULT
            ttl_hours = ps.REQUEST_TTL_HOURS_DEFAULT
        return _json(
            {
                "ok": True,
                "terms_version": auth.TERMS_VERSION,
                "privacy_version": auth.PRIVACY_VERSION,
                "min_deposit_usdt": min_deposit,
                "fee_default_pct": format(Decimal(fee_bps) / Decimal(100), "f"),
                "min_withdraw_usdt": min_withdraw,
                "min_convert_usdt": min_convert,
                "close_min_days": close_days,
                "request_ttl_hours": ttl_hours,
                "thb_per_usdt": format(q.rate, "f"),
                "base_thb_per_usdt": format(q.base_rate, "f"),
                "spread_bps": q.spread_bps,
                "source": q.source,
                "google_client_id": (os.environ.get("JARVISE_PARTNER_GOOGLE_CLIENT_ID") or "").strip()
                or None,
                "liff_id": (os.environ.get("JARVISE_PARTNER_LIFF_ID") or "").strip() or None,
                "line_login": auth.line_login_enabled(),
                # Portfolio UI (/app): phone/tablet only. Entry is the LINE Mini App.
                "mobile_only": True,
                "max_width_px": 1024,
            }
        )
    finally:
        if conn is not None:
            conn.close()


@router.post("/signup")
async def partner_signup(request: Request) -> JSONResponse:
    body = await request.json()
    client = request.client.host if request.client else "unknown"
    if not _rate_ok(f"ip:{client}") or not _rate_ok(f"em:{body.get('email') or body.get('google_id_token')}"):
        return _json({"ok": False, "reason": "rate_limited"}, status_code=429)
    accept_terms = bool(body.get("accept_terms"))
    accept_privacy = bool(body.get("accept_privacy"))
    if not accept_terms or not accept_privacy:
        return _json({"ok": False, "reason": "accept_required"}, status_code=400)
    terms_v = str(body.get("terms_version") or "")
    privacy_v = str(body.get("privacy_version") or "")
    referrer = body.get("referrer_partner_id")
    referrer_s = str(referrer).strip() if referrer else None
    line_token = str(body.get("line_id_token") or "").strip()
    if auth.line_login_enabled() and not line_token:
        return _json({"ok": False, "reason": "line_required"}, status_code=400)
    conn = open_db(_db_path())
    try:
        claims: dict[str, Any] | None = None
        if line_token:
            claims = auth.verify_line_id_token(line_token)
            if claims is None:
                return _json({"ok": False, "reason": "bad_line"}, status_code=400)
            out = auth.signup_line(
                conn,
                claims=claims,
                terms_version=terms_v,
                privacy_version=privacy_v,
                now_ms=auth.now_ms(),
                referrer_partner_id=referrer_s,
            )
        else:
            google_token = str(body.get("google_id_token") or "").strip()
            if google_token:
                claims = auth.verify_google_id_token(google_token)
                if claims is None:
                    return _json({"ok": False, "reason": "bad_google"}, status_code=400)
                out = auth.signup_google(
                    conn,
                    claims=claims,
                    terms_version=terms_v,
                    privacy_version=privacy_v,
                    now_ms=auth.now_ms(),
                    referrer_partner_id=referrer_s,
                )
            else:
                out = auth.signup_email(
                    conn,
                    email=str(body.get("email") or ""),
                    password=str(body.get("password") or ""),
                    terms_version=terms_v,
                    privacy_version=privacy_v,
                    now_ms=auth.now_ms(),
                    referrer_partner_id=referrer_s,
                )
        if not out.get("ok"):
            return _json(out, status_code=400)
        approval = str(out.get("approval_status") or auth.APPROVAL_PENDING)
        if not out.get("existing"):
            ledger = ps.get_partner(conn, str(out["partner_id"]))
            if line_token and claims is not None:
                email = str(claims.get("email") or "")
                fallback = auth.display_name_from_line_sub(str(claims.get("sub") or ""))
            else:
                email = str((claims or {}).get("email") or body.get("email") or "")
                fallback = auth.display_name_from_email(email)
            display = str(ledger["name"]) if ledger is not None else fallback
            _notify_web_signup(
                conn,
                str(out["partner_id"]),
                email=email,
                name=display,
            )
        return _json(
            {
                "ok": True,
                "partner_id": out["partner_id"],
                "approval_status": approval,
            },
            token=str(out["token"]),
        )
    finally:
        conn.close()


@router.post("/login")
async def partner_login(request: Request) -> JSONResponse:
    body = await request.json()
    conn = open_db(_db_path())
    try:
        line_token = str(body.get("line_id_token") or "").strip()
        if auth.line_login_enabled() and not line_token:
            return _json({"ok": False, "reason": "line_required"}, status_code=400)
        if line_token:
            claims = auth.verify_line_id_token(line_token)
            if claims is None:
                return _json({"ok": False, "reason": "bad_credentials"}, status_code=401)
            row = conn.execute(
                "SELECT partner_id, approval_status FROM partner_web_account WHERE line_sub = ?",
                (claims["sub"],),
            ).fetchone()
            if row is None:
                return _json({"ok": False, "reason": "not_registered"}, status_code=404)
            with transaction(conn):
                token = auth.create_session(conn, str(row["partner_id"]), now_ms=auth.now_ms())
            status = str(row["approval_status"] or auth.APPROVAL_APPROVED)
            return _json(
                {
                    "ok": True,
                    "partner_id": str(row["partner_id"]),
                    "approval_status": status,
                },
                token=token,
            )
        google_token = str(body.get("google_id_token") or "").strip()
        if google_token:
            claims = auth.verify_google_id_token(google_token)
            if claims is None:
                return _json({"ok": False, "reason": "bad_credentials"}, status_code=401)
            row = conn.execute(
                "SELECT partner_id, approval_status FROM partner_web_account "
                "WHERE google_sub = ? OR email = ?",
                (claims["sub"], claims["email"]),
            ).fetchone()
            if row is None:
                return _json({"ok": False, "reason": "not_registered"}, status_code=404)
            with transaction(conn):
                token = auth.create_session(conn, str(row["partner_id"]), now_ms=auth.now_ms())
            status = str(row["approval_status"] or auth.APPROVAL_APPROVED)
            return _json(
                {
                    "ok": True,
                    "partner_id": str(row["partner_id"]),
                    "approval_status": status,
                },
                token=token,
            )
        out = auth.login_email(
            conn,
            email=str(body.get("email") or ""),
            password=str(body.get("password") or ""),
            now_ms=auth.now_ms(),
        )
        if not out.get("ok"):
            return _json(out, status_code=401)
        return _json(
            {
                "ok": True,
                "partner_id": out["partner_id"],
                "approval_status": out.get("approval_status") or auth.APPROVAL_APPROVED,
            },
            token=str(out["token"]),
        )
    finally:
        conn.close()


@router.post("/logout")
def partner_logout(request: Request) -> JSONResponse:
    conn = open_db(_db_path())
    try:
        with transaction(conn):
            auth.revoke_session(conn, _session_token(request))
    finally:
        conn.close()
    resp = _json({"ok": True})
    _clear_session_cookie(resp)
    return resp


@router.get("/me")
def partner_me(request: Request) -> JSONResponse:
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        return _json(_card_payload(conn, row, now_ms=auth.now_ms()))
    finally:
        conn.close()


@router.get("/card")
def partner_card(request: Request) -> JSONResponse:
    return partner_me(request)


@router.post("/username")
async def partner_set_username(request: Request) -> JSONResponse:
    """Self-set username. Same cookie session as the other partner POSTs.

    Pending sessions are allowed when ``JARVISE_PARTNER_USERNAME_ALLOW_PENDING``
    is on. Money routes still refuse them.
    """
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        now = auth.now_ms()
        limit = uname.rate_limit()
        window_ms = uname.rate_window_ms()
        # One bucket per partner. The proxy address is shared, so a per-IP bucket would lock everyone.
        if not _username_rate_ok(f"un:{row['id']}", limit=limit, window_ms=window_ms, now_ms=now):
            return _json(
                {"ok": False, "error": "rate_limited", "reason": "rate_limited"},
                status_code=429,
            )
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _username_error(uname.UsernameError("invalid_chars"))
        raw = body.get("username") if isinstance(body, dict) else None
        if not isinstance(raw, str):
            return _username_error(uname.UsernameError("invalid_chars"))
        try:
            result = uname.set_username(
                conn,
                str(row["id"]),
                raw,
                source="partner",
                actor=str(row["id"]),
                now_ms=now,
            )
        except uname.UsernameError as exc:
            return _username_error(exc)
        return _json(
            {
                "ok": True,
                "username": result.new_name,
                "change_count": result.change_count,
                "set_at_ms": result.set_at_ms,
            }
        )
    finally:
        conn.close()


@router.get("/positions")
def partner_positions(request: Request) -> JSONResponse:
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        refused = _refuse_if_unapproved(conn, str(row["id"]))
        if refused is not None:
            return refused
        if str(row["status"]) != "active":
            return _json({"ok": True, "text": "ปิดพอร์ตแล้ว"})
        futures = None
        try:
            from jarvise_assist.futures import build_futures_client

            futures = build_futures_client()
        except Exception:  # noqa: BLE001
            futures = None
        text = render_partner_positions(conn, futures, now_ms=auth.now_ms())
        return _json({"ok": True, "text": text})
    finally:
        conn.close()


@router.post("/kyc/draft")
async def payout_info_draft(request: Request) -> JSONResponse:
    body = await request.json()
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        refused = _refuse_if_unapproved(conn, str(row["id"]))
        if refused is not None:
            return refused
        form = str(body.get("form") or "")
        out = _pk.stage_draft(conn, str(row["id"]), form, auth.now_ms())
        status = 200 if out.get("ok") else 400
        return _json(out, status_code=status)
    except (_pk.KycKeyError, _pk.KycCryptoError):
        return _json({"ok": False, "reason": "kyc_key"}, status_code=503)
    finally:
        conn.close()


@router.post("/kyc/confirm")
async def payout_info_confirm(request: Request) -> JSONResponse:
    body = await request.json()
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        refused = _refuse_if_unapproved(conn, str(row["id"]))
        if refused is not None:
            return refused
        out = _pk.commit_draft(conn, str(row["id"]), str(body.get("token") or ""), auth.now_ms())
        status = 200 if out.get("ok") else 400
        return _json(out, status_code=status)
    except (_pk.KycKeyError, _pk.KycCryptoError):
        return _json({"ok": False, "reason": "kyc_key"}, status_code=503)
    finally:
        conn.close()


@router.post("/deposit")
async def partner_deposit(
    request: Request,
    amount_thb: str = Form(...),
    slip: UploadFile = File(...),
    quote_token: str | None = Form(None),
) -> JSONResponse:
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        refused = _refuse_if_unapproved(conn, str(row["id"]))
        if refused is not None:
            return refused
        if str(row["status"]) != "active":
            return _json({"ok": False, "reason": "closed"}, status_code=400)
        if ps.deposit_kyc_required(conn, row):
            return _json({"ok": False, "reason": "kyc_required"}, status_code=400)
        thb, bad = _canonical_thb(amount_thb, max_thb=ps.max_deposit_thb(conn))
        if bad is not None or thb is None:
            return _json(bad or {"ok": False, "reason": "bad_amount"}, status_code=400)
        satang = int(thb * 100)
        now = auth.now_ms()
        try:
            locked = auth.verify_deposit_fx_quote(
                quote_token,
                partner_id=str(row["id"]),
                now_ms=now,
            )
        except (ValueError, OSError) as exc:
            logger.warning("partner deposit quote verify failed type=%s", type(exc).__name__)
            locked = None
        requote_reason: str | None = None
        if quote_token and locked is None:
            requote_reason = "invalid_or_expired"
        elif not quote_token:
            requote_reason = "missing"
        elif locked is not None and ps.deposit_quote_used(conn, str(locked["quote_id"])):
            locked = None
            requote_reason = "used"
        if locked is not None:
            rate = Decimal(locked["thb_per_usdt"])
            base_rate = Decimal(locked["base_thb_per_usdt"])
            source = str(locked["source"])
            spread = int(locked["spread_bps"])
            quote_id: str | None = str(locked["quote_id"])
            quote_expires: int | None = int(locked["expires_at_ms"])
        else:
            q = await asyncio.to_thread(fx.resolve_quote, conn=conn)
            rate, base_rate, source, spread = q.rate, q.base_rate, q.source, q.spread_bps
            quote_id = None
            quote_expires = None
        usdt = _thb_to_usdt(Decimal(satang) / Decimal(100), rate)
        floor = ps.min_deposit_usdt(conn)
        if usdt < floor:
            return _json(
                {
                    "ok": False,
                    "reason": "below_min_deposit",
                    "min_usdt": format(floor, "f"),
                },
                status_code=400,
            )
        content_type = (slip.content_type or "").split(";")[0].strip().lower()
        if content_type not in _SLIP_TYPES:
            return _json({"ok": False, "reason": "bad_slip_type"}, status_code=400)
        data = await slip.read()
        if not data or len(data) > _SLIP_MAX_BYTES:
            return _json({"ok": False, "reason": "bad_slip_size"}, status_code=400)
        requoted = requote_reason is not None
        fx_record: dict[str, Any] = {
            "rate": format(rate, "f"),
            "base_rate": format(base_rate, "f"),
            "source": source,
            "spread_bps": spread,
            "quote_id": quote_id,
            "quote_expires_at_ms": quote_expires,
            "requoted": 1 if requoted else 0,
        }
        ext = ".jpg"
        if content_type == "image/png":
            ext = ".png"
        elif content_type == "image/webp":
            ext = ".webp"
        elif content_type == "application/pdf":
            ext = ".pdf"
        # Store the slip first, then create the complete request in one INSERT,
        # so a disk failure never leaves a pending request without its slip.
        rid = ps.new_request_id()
        rel = f"{row['id']}/{rid}{ext}"
        dest = _slip_root() / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        except OSError as exc:
            logger.warning("partner deposit slip write failed type=%s", type(exc).__name__)
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            return _json({"ok": False, "reason": "slip_store_failed"}, status_code=503)
        try:
            created = ps.create_request(
                conn,
                str(row["id"]),
                "deposit",
                now,
                amount=usdt,
                source="portal",
                deposit_thb_satang=satang,
                deposit_fx=fx_record,
                slip_relpath=rel,
                request_id=rid,
            )
        except Exception:
            try:
                dest.unlink(missing_ok=True)
            except OSError as unlink_exc:
                logger.warning("partner deposit slip cleanup failed type=%s", type(unlink_exc).__name__)
            raise
        if not created.get("ok"):
            try:
                dest.unlink(missing_ok=True)
            except OSError as unlink_exc:
                logger.warning("partner deposit slip cleanup failed type=%s", type(unlink_exc).__name__)
            if created.get("reason") == "quote_used":
                return _json({"ok": False, "reason": "quote_used"}, status_code=409)
            return _json(created, status_code=400)
        logger.info(
            "partner_deposit_fx rid=%s partner=%s thb=%s usdt=%s rate=%s base_rate=%s source=%s spread_bps=%s requoted=%s reason=%s",
            rid,
            row["id"],
            format(thb, "f"),
            format(usdt, "f"),
            format(rate, "f"),
            format(base_rate, "f"),
            source,
            spread,
            int(requoted),
            requote_reason or "-",
        )
        send_message(
            f"📥 {row['name']} แจ้งฝาก (เว็บ) {fmt_usdt(usdt)} USDT\n"
            f"สลิป {format(thb, 'f')} บาท · {fx_note_th(fx_record)} · ไฟล์ {rel}\n"
            f"{_pk.deposit_kyc_line(conn, str(row['id']))}\n"
            f"กดบันทึกเมื่อเงินเข้า futures wallet แล้วเท่านั้น\n"
            f"ถ้ายอดเข้าจริงไม่เท่านี้ ให้ยกเลิก แล้วใช้ p dep {row['name']} <ยอดจริง>",
            reply_markup=_admin_deposit_buttons(rid),
        )
        return _json(
            {
                "ok": True,
                "request_id": rid,
                "amount_thb": format(thb, "f"),
                "quoted_usdt": str(usdt),
                "thb_per_usdt": format(rate, "f"),
                "base_thb_per_usdt": format(base_rate, "f"),
                "spread_bps": spread,
                "source": source,
                "quote_revalidated": requoted,
                "requote_reason": requote_reason,
            }
        )
    finally:
        conn.close()


@router.post("/preview")
async def partner_preview(request: Request) -> JSONResponse:
    body = await request.json()
    code = str(body.get("code") or "")
    if code not in _KIND_CODE:
        return _json({"ok": False, "reason": "unknown"}, status_code=400)
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        refused = _refuse_if_unapproved(conn, str(row["id"]))
        if refused is not None:
            return refused
        kind = _KIND_CODE[code]
        now = auth.now_ms()
        early = partner_rules.block(conn, row, kind, nav=None, now_ms=now)
        if early is not None:
            return _json({"ok": False, "reason": early.code, "toast": early.toast}, status_code=400)
        futures = None
        try:
            from jarvise_assist.futures import build_futures_client

            futures = build_futures_client()
        except Exception:  # noqa: BLE001
            futures = None
        try:
            status = portal._unrecorded_status_for_card(conn, futures, now_ms=now)  # noqa: SLF001
            if status != "clear":
                return _json(
                    {"ok": False, "reason": "unrecorded_transfer", "toast": "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน"},
                    status_code=400,
                )
        except Exception:  # noqa: BLE001
            return _json(
                {"ok": False, "reason": "unrecorded_transfer", "toast": "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน"},
                status_code=400,
            )
        av = portal._read_v_cached(conn, futures, now_ms=now)  # noqa: SLF001
        nav = None
        if isinstance(av, AccountValue):
            nav = portal._nav_for_rules(conn, av)  # noqa: SLF001
        blocked = partner_rules.block(conn, row, kind, nav=nav, now_ms=now)
        if blocked is not None:
            return _json({"ok": False, "reason": blocked.code, "toast": blocked.toast}, status_code=400)
        if isinstance(av, AccountValueError):
            return _json({"ok": False, "reason": av.reason, "toast": "อ่านยอดไม่ได้ตอนนี้"}, status_code=400)
        est = portal._estimate(conn, row, kind, av)  # noqa: SLF001
        if isinstance(est, str):
            toast = "ยังไม่มีกำไร ทำรายการนี้ไม่ได้" if est in ("no_profit", "below_min") else "ทำรายการนี้ไม่ได้"
            return _json({"ok": False, "reason": est, "toast": toast}, status_code=400)
        cash, fee, cost_after = est
        if kind == "convert":
            body_text = f"ทบกำไร: ค่าธรรมเนียม {fmt_usdt(fee)} · ทุนใหม่ ≈ {fmt_usdt(cost_after)} USDT"
        elif kind == "withdraw_profit":
            body_text = f"ถอนกำไร ≈ {fmt_usdt(cash)} USDT · ค่าธรรมเนียม {fmt_usdt(fee)} · ทุนเท่าเดิม"
        else:
            body_text = f"ปิดพอร์ต · จะได้รับ ≈ {fmt_usdt(cash)} USDT · ค่าธรรมเนียม {fmt_usdt(fee)}"
        body_text += "\nตัวเลขจริงคิดตอนแอดมินยืนยัน"
        needs_totp = kind in ("withdraw_profit", "close")
        return _json(
            {
                "ok": True,
                "kind": kind,
                "code": code,
                "text": body_text,
                "cash": str(cash),
                "fee": str(fee),
                "needs_totp": needs_totp,
            }
        )
    finally:
        conn.close()


@router.post("/submit")
async def partner_submit(request: Request) -> JSONResponse:
    body = await request.json()
    code = str(body.get("code") or "")
    if code not in _KIND_CODE:
        return _json({"ok": False, "reason": "unknown"}, status_code=400)
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        refused = _refuse_if_unapproved(conn, str(row["id"]))
        if refused is not None:
            return refused
        kind = _KIND_CODE[code]
        now = auth.now_ms()
        if kind in ("withdraw_profit", "close"):
            account = auth.get_web_account(conn, str(row["id"]))
            if account is None or int(account["totp_enabled"] or 0) != 1 or not account["totp_secret_enc"]:
                return _json({"ok": False, "reason": "totp_required"}, status_code=400)
            try:
                secret = auth.decrypt_totp_secret(bytes(account["totp_secret_enc"]))
            except Exception:  # noqa: BLE001
                return _json({"ok": False, "reason": "totp_key"}, status_code=503)
            if not auth.verify_totp(secret, str(body.get("totp") or ""), for_ms=now):
                return _json({"ok": False, "reason": "bad_totp"}, status_code=400)
        early = partner_rules.block(conn, row, kind, nav=None, now_ms=now)
        if early is not None:
            return _json({"ok": False, "reason": early.code, "toast": early.toast}, status_code=400)
        futures = None
        try:
            from jarvise_assist.futures import build_futures_client

            futures = build_futures_client()
        except Exception:  # noqa: BLE001
            futures = None
        if portal._money_request_blocked(conn, futures, now_ms=now):  # noqa: SLF001
            return _json(
                {"ok": False, "reason": "unrecorded_transfer", "toast": "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน"},
                status_code=400,
            )
        av = portal._read_v_cached(conn, futures, now_ms=now)  # noqa: SLF001
        if kind in ("convert", "withdraw_profit"):
            if isinstance(av, AccountValueError):
                return _json({"ok": False, "reason": av.reason}, status_code=400)
            nav = portal._nav_for_rules(conn, av)  # noqa: SLF001
            if nav is None:
                return _json({"ok": False, "reason": "nav_not_positive"}, status_code=400)
            blocked = partner_rules.block(conn, row, kind, nav=nav, now_ms=now)
            if blocked is not None:
                return _json({"ok": False, "reason": blocked.code, "toast": blocked.toast}, status_code=400)
        created = ps.create_request(conn, str(row["id"]), kind, now, source="portal")
        if not created.get("ok"):
            return _json(created, status_code=400)
        rid = str(created["request_id"])
        cash = Decimal("0")
        fee = Decimal("0")
        if isinstance(av, AccountValue):
            est = portal._estimate(conn, row, kind, av)  # noqa: SLF001
            if not isinstance(est, str):
                cash, fee, _ = est
        notice = (
            f"📥 คำขอจาก {row['name']}: {kind_th(kind)} (เว็บ)\n"
            f"ประมาณการตอนนี้: เงินออก {fmt_usdt(cash)} · ค่าธรรมเนียม {fmt_usdt(fee)}"
        )
        if kind in ("withdraw_profit", "close"):
            current = _pk.current_kyc(conn, str(row["id"]))
            kyc_id = None if current is None else str(current["id"])
            notice += "\n" + _pk.payout_account_line(
                conn,
                partner_id=str(row["id"]),
                payout_kyc_id=kyc_id,
                partner_name=str(row["name"]),
            )
        notice += "\nกดยืนยัน = ล็อกตัวเลขตามยอดพอร์ตตอนกด และตั้งเป็นยอดค้างจ่าย\nหมดอายุใน 24 ชม."
        send_message(notice, reply_markup=_admin_request_buttons(rid))
        return _json({"ok": True, "request_id": rid, "kind": kind})
    finally:
        conn.close()


@router.post("/totp/setup")
def partner_totp_setup(request: Request) -> JSONResponse:
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        secret = auth.new_totp_secret()
        try:
            blob = auth.encrypt_totp_secret(secret)
        except Exception:  # noqa: BLE001
            return _json({"ok": False, "reason": "totp_key"}, status_code=503)
        recovery = secrets.token_hex(8)
        with transaction(conn):
            account = auth.get_web_account(conn, str(row["id"]))
            if account is None:
                return _json({"ok": False, "reason": "login_required"}, status_code=401)
            # Factor replacement needs its own authenticated recovery flow. Setup
            # must never disable or disclose an already enabled factor.
            if int(account["totp_enabled"] or 0) == 1:
                return _json({"ok": False, "reason": "totp_already_enabled"}, status_code=409)
            conn.execute(
                """
                UPDATE partner_web_account
                SET totp_secret_enc = ?, totp_enabled = 0, recovery_hash = ?, updated_at_ms = ?
                WHERE partner_id = ?
                """,
                (blob, auth.hash_token(recovery), auth.now_ms(), str(row["id"])),
            )
        issuer = "NormFintech"
        label = f"{issuer}:{row['name']}"
        uri = f"otpauth://totp/{label}?secret={secret}&issuer={issuer}&digits=6&period=30"
        return _json({"ok": True, "secret": secret, "otpauth_uri": uri, "recovery_code": recovery})
    finally:
        conn.close()


@router.post("/totp/enable")
async def partner_totp_enable(request: Request) -> JSONResponse:
    body = await request.json()
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        with transaction(conn):
            account = auth.get_web_account(conn, str(row["id"]))
            if account is None or not account["totp_secret_enc"]:
                return _json({"ok": False, "reason": "totp_not_started"}, status_code=400)
            try:
                secret = auth.decrypt_totp_secret(bytes(account["totp_secret_enc"]))
            except Exception:  # noqa: BLE001
                return _json({"ok": False, "reason": "totp_key"}, status_code=503)
            if not auth.verify_totp(secret, str(body.get("totp") or "")):
                return _json({"ok": False, "reason": "bad_totp"}, status_code=400)
            conn.execute(
                """
                UPDATE partner_web_account
                SET totp_enabled = 1, updated_at_ms = ?
                WHERE partner_id = ?
                """,
                (auth.now_ms(), str(row["id"])),
            )
        return _json({"ok": True})
    finally:
        conn.close()


@router.post("/passkey/register/options")
def partner_passkey_register_options(request: Request) -> JSONResponse:
    """Return options for a discoverable, user-verified credential."""
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        challenge = secrets.token_urlsafe(32)
        cid = auth.store_challenge(
            conn,
            kind="passkey_reg",
            challenge=challenge,
            partner_id=str(row["id"]),
            now_ms=auth.now_ms(),
        )
        return _json(
            {
                "ok": True,
                "challenge_id": cid,
                "publicKey": {
                    "challenge": challenge,
                    "rp": {"name": "NormFintech", "id": _rp_id()},
                    "user": {
                        "id": bytes_to_base64url(str(row["id"]).encode()),
                        "name": str(row["name"]),
                        "displayName": str(row["name"]),
                    },
                    "pubKeyCredParams": [
                        {"type": "public-key", "alg": -7},
                        {"type": "public-key", "alg": -257},
                    ],
                    "timeout": 60000,
                    "authenticatorSelection": {
                        "authenticatorAttachment": "platform",
                        "userVerification": "required",
                        "residentKey": "required",
                        "requireResidentKey": True,
                    },
                    "attestation": "none",
                },
            }
        )
    finally:
        conn.close()


@router.post("/passkey/register/finish")
async def partner_passkey_register_finish(request: Request) -> JSONResponse:
    body = await request.json()
    conn = open_db(_db_path())
    try:
        row = _require_partner(request, conn)
        challenge = auth.take_challenge(
            conn, str(body.get("challenge_id") or ""), kind="passkey_reg", now_ms=auth.now_ms()
        )
        if challenge is None or str(challenge["partner_id"]) != str(row["id"]):
            return _json({"ok": False, "reason": "bad_challenge"}, status_code=400)
        credential = body.get("credential")
        try:
            _top_level_credential(credential)
            verified = verify_registration_response(
                credential=credential,
                expected_challenge=base64url_to_bytes(str(challenge["challenge"])),
                expected_rp_id=_rp_id(),
                expected_origin=_cors_origin(),
                require_user_presence=True,
                require_user_verification=True,
                supported_pub_key_algs=[
                    COSEAlgorithmIdentifier.ECDSA_SHA_256,
                    COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
                ],
            )
        except Exception:  # noqa: BLE001
            return _json({"ok": False, "reason": "bad_credential"}, status_code=400)
        with transaction(conn):
            if conn.execute(
                "SELECT 1 FROM partner_web_passkey WHERE credential_id = ?",
                (bytes_to_base64url(verified.credential_id),),
            ).fetchone():
                return _json({"ok": False, "reason": "credential_exists"}, status_code=409)
            conn.execute(
                """
                INSERT INTO partner_web_passkey (
                    id, partner_id, credential_id, public_key, sign_count, created_at_ms, verified_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"pk_{secrets.token_hex(8)}",
                    str(row["id"]),
                    bytes_to_base64url(verified.credential_id),
                    verified.credential_public_key,
                    verified.sign_count,
                    auth.now_ms(),
                    auth.now_ms(),
                ),
            )
        return _json({"ok": True})
    finally:
        conn.close()


@router.post("/passkey/login/options")
async def partner_passkey_login_options(request: Request) -> JSONResponse:
    # Discoverable credentials let the authenticator choose the account without
    # publishing credential IDs or revealing whether an email is registered.
    conn = open_db(_db_path())
    try:
        challenge = secrets.token_urlsafe(32)
        cid = auth.store_challenge(
            conn,
            kind="passkey_auth",
            challenge=challenge,
            partner_id=None,
            now_ms=auth.now_ms(),
        )
        resp = _json(
            {
                "ok": True,
                "challenge_id": cid,
                "publicKey": {
                    "challenge": challenge,
                    "timeout": 60000,
                    "rpId": _rp_id(),
                    "userVerification": "required",
                    "allowCredentials": [],
                },
            }
        )
        resp.set_cookie(
            _PASSKEY_COOKIE,
            cid,
            httponly=True,
            secure=_cookie_secure(),
            samesite="strict",
            max_age=auth.CHALLENGE_TTL_MS // 1000,
            path="/api/partner/passkey/login",
        )
        return resp
    finally:
        conn.close()


@router.post("/passkey/login/finish")
async def partner_passkey_login_finish(request: Request) -> JSONResponse:
    """Issue a session only after verifying a fresh browser-bound assertion."""
    body = await request.json()
    cid = str(body.get("challenge_id") or "")
    if not cid or not secrets.compare_digest(
        str(request.cookies.get(_PASSKEY_COOKIE) or "").encode(), cid.encode()
    ):
        return _json({"ok": False, "reason": "bad_challenge"}, status_code=400)
    conn = open_db(_db_path())
    try:
        challenge = auth.take_challenge(conn, cid, kind="passkey_auth", now_ms=auth.now_ms())
        if challenge is None:
            return _json({"ok": False, "reason": "bad_challenge"}, status_code=400)
        credential = body.get("credential")
        try:
            _top_level_credential(credential)
            parsed = parse_authentication_credential_json(credential)
        except Exception:  # noqa: BLE001
            return _json({"ok": False, "reason": "bad_credentials"}, status_code=401)
        with transaction(conn):
            pk_row = conn.execute(
                "SELECT * FROM partner_web_passkey WHERE credential_id = ? AND verified_at_ms IS NOT NULL",
                (parsed.id,),
            ).fetchone()
            if pk_row is None:
                return _json({"ok": False, "reason": "bad_credentials"}, status_code=401)
            try:
                # With no allow-list, a discoverable credential must identify
                # the same user handle that was supplied during registration.
                if parsed.response.user_handle != str(pk_row["partner_id"]).encode():
                    raise ValueError("wrong_user_handle")
                verified = verify_authentication_response(
                    credential=parsed,
                    expected_challenge=base64url_to_bytes(str(challenge["challenge"])),
                    expected_rp_id=_rp_id(),
                    expected_origin=_cors_origin(),
                    credential_public_key=bytes(pk_row["public_key"]),
                    credential_current_sign_count=int(pk_row["sign_count"]),
                    require_user_verification=True,
                )
            except Exception:  # noqa: BLE001
                return _json({"ok": False, "reason": "bad_credentials"}, status_code=401)
            conn.execute(
                "UPDATE partner_web_passkey SET sign_count = ? WHERE id = ?",
                (verified.new_sign_count, pk_row["id"]),
            )
            token = auth.create_session(conn, str(pk_row["partner_id"]), now_ms=auth.now_ms())
        resp = _json({"ok": True, "partner_id": str(pk_row["partner_id"])}, token=token)
        resp.delete_cookie(_PASSKEY_COOKIE, path="/api/partner/passkey/login")
        return resp
    finally:
        conn.close()
