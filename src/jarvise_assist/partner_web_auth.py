"""Partner web login helpers. No ledger writes except account/session rows."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import struct
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from jarvise_assist import partner_fx_th as fx
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_username as uname
from jarvise_ingest.db import transaction

logger = logging.getLogger(__name__)

SESSION_COOKIE = "jv_partner_session"
SESSION_TTL_MS = 7 * 86_400_000
CHALLENGE_TTL_MS = 5 * 60 * 1000
MIN_PASSWORD_LEN = 10
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TERMS_VERSION = "2026-11-28"
PRIVACY_VERSION = "2026-11-28"
# Same cap ``display_name_from_email`` and ``display_name_from_line_sub`` already use.
_LABEL_MAX = 64
APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"
APPROVAL_REJECTED = "rejected"
_APPROVAL_VALUES = frozenset({APPROVAL_PENDING, APPROVAL_APPROVED, APPROVAL_REJECTED})
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_TOTP_INFO = b"jarvise-partner-totp-v1"
_DEPOSIT_FX_QUOTE_INFO = b"jarvise-partner-deposit-fx-quote-v1"
DEPOSIT_FX_QUOTE_TTL_MS = 10 * 60 * 1000
_DEFAULT_KEY_PATH = "/opt/jarvise/secrets/partner_web.key"


def now_ms() -> int:
    return int(time.time() * 1000)


def display_name_from_email(email: str) -> str:
    """System account label — partners do not choose a display name."""
    local = normalize_email(email).split("@", 1)[0]
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "", local).strip("._-")
    if not cleaned:
        cleaned = "partner"
    return cleaned[:_LABEL_MAX]


def _master_key() -> bytes:
    fallback = (os.environ.get("JARVISE_PARTNER_WEB_KEY") or "").strip()
    if fallback:
        key = base64.b64decode(fallback, validate=True)
        if len(key) != 32:
            raise ValueError("bad_web_key")
        return key
    raw_path = os.environ.get("JARVISE_PARTNER_WEB_KEY_PATH") or _DEFAULT_KEY_PATH
    text = Path(raw_path).read_text(encoding="utf-8").strip()
    key = base64.b64decode(text, validate=True)
    if len(key) != 32:
        raise ValueError("bad_web_key")
    return key


def _derive(info: bytes) -> bytes:
    return HKDF(algorithm=SHA256(), length=32, salt=None, info=info).derive(_master_key())


_QUOTE_VERSION = "v2"
_QUOTE_MAX_LEN = 512
_QUOTE_SIG_LEN = 32
_B64URL_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def _b64url_decode_strict(part: str) -> bytes | None:
    if not part or any(ch not in _B64URL_CHARS for ch in part):
        return None
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (ValueError, binascii.Error):
        return None


def mint_deposit_fx_quote(
    *,
    partner_id: str,
    base_rate: Decimal,
    source: str,
    spread_bps: int,
    now_ms: int,
    ttl_ms: int = DEPOSIT_FX_QUOTE_TTL_MS,
    quote_id: str | None = None,
) -> dict[str, Any]:
    """HMAC quote token for Mini App QR / deposit. Rates are THB per 1 USDT.

    The token carries the pre-spread base rate and the spread, so the server
    recomputes the final rate the same way on submit. ``quote_id`` makes each
    token single-use once a deposit request stores it.
    """
    if source not in fx.RATE_SOURCES:
        raise ValueError("bad_source")
    if not fx.rate_in_bounds(base_rate) or not fx.spread_in_bounds(spread_bps):
        raise ValueError("bad_rate")
    qid = quote_id or secrets.token_hex(12)
    expires_at_ms = int(now_ms) + int(ttl_ms)
    base_s = format(base_rate, "f")
    payload = f"{_QUOTE_VERSION}|{partner_id}|{base_s}|{source}|{int(spread_bps)}|{expires_at_ms}|{qid}"
    key = _derive(_DEPOSIT_FX_QUOTE_INFO)
    sig = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).digest()
    token = (
        base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
        + "."
        + base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    )
    rate = fx.apply_spread(base_rate, int(spread_bps))
    return {
        "quote_token": token,
        "quote_id": qid,
        "thb_per_usdt": format(rate, "f"),
        "base_thb_per_usdt": base_s,
        "spread_bps": int(spread_bps),
        "source": source,
        "expires_at_ms": expires_at_ms,
        "ttl_ms": int(ttl_ms),
    }


def verify_deposit_fx_quote(
    token: str | None,
    *,
    partner_id: str,
    now_ms: int,
) -> dict[str, Any] | None:
    """Return locked quote fields or None when missing/expired/tampered/wrong partner/out of bounds."""
    raw = (token or "").strip()
    if not raw or len(raw) > _QUOTE_MAX_LEN or raw.count(".") != 1:
        return None
    payload_b64, sig_b64 = raw.split(".", 1)
    payload_b = _b64url_decode_strict(payload_b64)
    sig = _b64url_decode_strict(sig_b64)
    if payload_b is None or sig is None or len(sig) != _QUOTE_SIG_LEN:
        return None
    key = _derive(_DEPOSIT_FX_QUOTE_INFO)
    expect = hmac.new(key, payload_b, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        payload = payload_b.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parts = payload.split("|")
    if len(parts) != 7 or parts[0] != _QUOTE_VERSION:
        return None
    _v, pid, base_s, source, bps_s, exp_s, qid = parts
    if pid != str(partner_id) or not qid:
        return None
    try:
        expires_at_ms = int(exp_s)
        bps = int(bps_s)
        base_rate = Decimal(base_s)
    except (ValueError, InvalidOperation):
        return None
    if source not in fx.RATE_SOURCES:
        return None
    if not fx.rate_in_bounds(base_rate) or not fx.spread_in_bounds(bps):
        return None
    if int(now_ms) >= expires_at_ms:
        return None
    return {
        "quote_id": qid,
        "base_thb_per_usdt": base_rate,
        "thb_per_usdt": fx.apply_spread(base_rate, bps),
        "spread_bps": bps,
        "source": source,
        "expires_at_ms": expires_at_ms,
    }


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    salt_b = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt_b,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return "scrypt$" + base64.b64encode(salt_b).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt_b64, hash_b64 = stored.split("$", 2)
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    salt = base64.b64decode(salt_b64)
    expect = base64.b64decode(hash_b64)
    got = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return hmac.compare_digest(got, expect)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_email(email: str) -> str:
    return str(email).strip().casefold()


def valid_email(email: str) -> bool:
    return bool(EMAIL_RE.match(normalize_email(email)))


def encrypt_totp_secret(secret: str) -> bytes:
    key = _derive(_TOTP_INFO)
    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, secret.encode("utf-8"), b"totp")
    return nonce + ct


def decrypt_totp_secret(blob: bytes) -> str:
    key = _derive(_TOTP_INFO)
    nonce, ct = blob[:12], blob[12:]
    return AESGCM(key).decrypt(nonce, ct, b"totp").decode("utf-8")


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def totp_code(secret: str, *, for_ms: int | None = None) -> str:
    """RFC 6238 TOTP, 30s step, 6 digits. Secret is base32 without padding."""
    padded = secret.upper() + "=" * ((8 - len(secret) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    counter = int((for_ms if for_ms is not None else now_ms()) / 1000) // 30
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{code % 1_000_000:06d}"


def verify_totp(secret: str, code: str, *, for_ms: int | None = None) -> bool:
    raw = str(code).strip()
    if not raw.isdigit() or len(raw) != 6:
        return False
    ts = for_ms if for_ms is not None else now_ms()
    for skew in (-1, 0, 1):
        if hmac.compare_digest(totp_code(secret, for_ms=ts + skew * 30_000), raw):
            return True
    return False


def verify_google_id_token(id_token: str) -> dict[str, Any] | None:
    """Verify a Google ID token via tokeninfo. Returns claims or None."""
    client_id = (os.environ.get("JARVISE_PARTNER_GOOGLE_CLIENT_ID") or "").strip()
    if not client_id or not id_token:
        return None
    try:
        resp = httpx.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": id_token},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:  # noqa: BLE001
        logger.warning("google tokeninfo failed")
        return None
    if str(data.get("aud") or "") != client_id:
        return None
    if str(data.get("iss") or "") not in (
        "accounts.google.com",
        "https://accounts.google.com",
    ):
        return None
    email = normalize_email(str(data.get("email") or ""))
    sub = str(data.get("sub") or "")
    if not email or not sub or str(data.get("email_verified") or "").lower() not in ("true", "1"):
        return None
    return {
        "sub": sub,
        "email": email,
        "name": str(data.get("name") or email.split("@", 1)[0]),
    }


def line_login_enabled() -> bool:
    return bool((os.environ.get("JARVISE_PARTNER_LINE_CHANNEL_ID") or "").strip())


def display_name_from_line_sub(sub: str) -> str:
    """System account label. Partners do not type a name; LINE profile name is not used."""
    tail = re.sub(r"[^A-Za-z0-9]", "", sub).lower()
    label = tail[-8:] if tail else "partner"
    return f"line-{label}"[:_LABEL_MAX]


def verify_line_id_token(id_token: str) -> dict[str, Any] | None:
    """Verify a LINE ID token. Returns claims or None. Never logs the token."""
    channel_id = (os.environ.get("JARVISE_PARTNER_LINE_CHANNEL_ID") or "").strip()
    if not channel_id or not id_token:
        return None
    try:
        resp = httpx.post(
            "https://api.line.me/oauth2/v2.1/verify",
            data={"id_token": id_token, "client_id": channel_id},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:  # noqa: BLE001
        logger.warning("line id token verify failed")
        return None
    if str(data.get("aud") or "") != channel_id:
        return None
    if str(data.get("iss") or "") != "https://access.line.me":
        return None
    sub = str(data.get("sub") or "").strip()
    if not sub:
        return None
    try:
        exp = int(data.get("exp") or 0)
    except (TypeError, ValueError):
        exp = 0
    if exp and exp < int(time.time()):
        return None
    email_raw = str(data.get("email") or "").strip()
    email = normalize_email(email_raw) if email_raw else ""
    return {
        "sub": sub,
        "email": email,
        "name": str(data.get("name") or ""),
    }


def record_acceptance(
    conn: sqlite3.Connection,
    partner_id: str,
    *,
    terms_version: str,
    privacy_version: str,
    now_ms: int,
) -> None:
    for kind, version in (("terms", terms_version), ("privacy", privacy_version)):
        conn.execute(
            """
            INSERT INTO partner_web_acceptance (id, partner_id, doc_kind, doc_version, accepted_at_ms)
            VALUES (?, ?, ?, ?, ?)
            """,
            (f"wa_{secrets.token_hex(8)}", partner_id, kind, version, int(now_ms)),
        )


def create_session(conn: sqlite3.Connection, partner_id: str, *, now_ms: int) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute(
        """
        INSERT INTO partner_web_session (id, partner_id, token_hash, expires_at_ms, created_at_ms)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            f"ws_{secrets.token_hex(8)}",
            partner_id,
            hash_token(token),
            int(now_ms) + SESSION_TTL_MS,
            int(now_ms),
        ),
    )
    return token


def partner_from_session(conn: sqlite3.Connection, token: str, *, now_ms: int) -> sqlite3.Row | None:
    if not token:
        return None
    row = conn.execute(
        """
        SELECT s.partner_id, s.expires_at_ms, p.*
        FROM partner_web_session s
        JOIN partner p ON p.id = s.partner_id
        WHERE s.token_hash = ?
        """,
        (hash_token(token),),
    ).fetchone()
    if row is None or int(row["expires_at_ms"]) <= int(now_ms):
        return None
    return ps.get_partner(conn, str(row["partner_id"]))


def revoke_session(conn: sqlite3.Connection, token: str) -> None:
    if not token:
        return
    conn.execute("DELETE FROM partner_web_session WHERE token_hash = ?", (hash_token(token),))


def get_web_account(conn: sqlite3.Connection, partner_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM partner_web_account WHERE partner_id = ?",
        (str(partner_id),),
    ).fetchone()


def approval_status(conn: sqlite3.Connection, partner_id: str) -> str:
    row = get_web_account(conn, partner_id)
    if row is None:
        return APPROVAL_REJECTED
    raw = str(row["approval_status"] if "approval_status" in row.keys() else APPROVAL_APPROVED)
    return raw if raw in _APPROVAL_VALUES else APPROVAL_APPROVED


def is_web_approved(conn: sqlite3.Connection, partner_id: str) -> bool:
    return approval_status(conn, partner_id) == APPROVAL_APPROVED


def set_approval_status(
    conn: sqlite3.Connection,
    partner_id: str,
    status: str,
    *,
    now_ms: int,
    expected: str | None = None,
) -> dict[str, Any]:
    if status not in _APPROVAL_VALUES:
        return {"ok": False, "reason": "bad_status"}
    if expected is not None and expected not in _APPROVAL_VALUES:
        return {"ok": False, "reason": "bad_status"}
    with transaction(conn):
        if expected is None:
            cur = conn.execute(
                """
                UPDATE partner_web_account
                SET approval_status = ?, updated_at_ms = ?
                WHERE partner_id = ?
                """,
                (status, int(now_ms), str(partner_id)),
            )
            if int(cur.rowcount or 0) != 1:
                return {"ok": False, "reason": "not_found"}
        else:
            cur = conn.execute(
                """
                UPDATE partner_web_account
                SET approval_status = ?, updated_at_ms = ?
                WHERE partner_id = ? AND approval_status = ?
                """,
                (status, int(now_ms), str(partner_id), expected),
            )
            if int(cur.rowcount or 0) != 1:
                row = conn.execute(
                    "SELECT approval_status FROM partner_web_account WHERE partner_id = ?",
                    (str(partner_id),),
                ).fetchone()
                if row is None:
                    return {"ok": False, "reason": "not_found"}
                return {
                    "ok": False,
                    "reason": "status_changed",
                    "approval_status": str(row["approval_status"]),
                }
    return {"ok": True, "partner_id": str(partner_id), "approval_status": status}


def _claim_system_label(conn: sqlite3.Connection, display: str, *, now_ms: int) -> dict[str, Any]:
    """Insert the partner row for a system label.

    ``create_partner`` returns ``duplicate_name`` when that label is already a
    partner name or is still inside the release hold. Both collisions use the
    next free ``{stem}-2``, ``{stem}-3``, ... label. The number of alternates
    follows the username max-length setting, so there is no separate retry
    cap. The caller stores the chosen label as ``display_name``. Signup does
    not ask the person to pick a name.
    """
    label = display
    made = ps.create_partner(conn, name=label, now_ms=now_ms)
    n = 2
    while not made.get("ok") and str(made.get("reason") or "") == "duplicate_name" and n <= uname.max_len():
        suffix = f"-{n}"
        stem = display[: max(1, _LABEL_MAX - len(suffix))].rstrip("._-") or "p"
        label = f"{stem}{suffix}"
        made = ps.create_partner(conn, name=label, now_ms=now_ms)
        n += 1
    if made.get("ok"):
        return {**made, "name": label}
    return made


def signup_email(
    conn: sqlite3.Connection,
    *,
    email: str,
    password: str,
    terms_version: str,
    privacy_version: str,
    now_ms: int,
    referrer_partner_id: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    em = normalize_email(email)
    if not valid_email(em):
        return {"ok": False, "reason": "bad_email"}
    if len(password) < MIN_PASSWORD_LEN:
        return {"ok": False, "reason": "bad_password"}
    if terms_version != TERMS_VERSION or privacy_version != PRIVACY_VERSION:
        return {"ok": False, "reason": "stale_docs"}
    # Client-supplied name is ignored; account label is always derived.
    _ = name
    display = display_name_from_email(em)
    with transaction(conn):
        taken = conn.execute(
            "SELECT 1 FROM partner_web_account WHERE email = ?",
            (em,),
        ).fetchone()
        if taken is not None:
            return {"ok": False, "reason": "email_taken"}
        made = _claim_system_label(conn, display, now_ms=now_ms)
        if not made.get("ok"):
            return {"ok": False, "reason": str(made.get("reason") or "create_failed")}
        display = str(made["name"])
        pid = str(made["partner_id"])
        ref = str(referrer_partner_id) if referrer_partner_id else None
        if ref is not None and ps.get_partner(conn, ref) is None:
            ref = None
        conn.execute(
            """
            INSERT INTO partner_web_account (
                partner_id, email, password_hash, google_sub, display_name,
                referrer_partner_id, totp_enabled, approval_status,
                created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, NULL, ?, ?, 0, ?, ?, ?)
            """,
            (
                pid,
                em,
                hash_password(password),
                display,
                ref,
                APPROVAL_PENDING,
                int(now_ms),
                int(now_ms),
            ),
        )
        record_acceptance(
            conn,
            pid,
            terms_version=terms_version,
            privacy_version=privacy_version,
            now_ms=now_ms,
        )
        token = create_session(conn, pid, now_ms=now_ms)
        return {
            "ok": True,
            "partner_id": pid,
            "token": token,
            "approval_status": APPROVAL_PENDING,
        }


def signup_google(
    conn: sqlite3.Connection,
    *,
    claims: dict[str, Any],
    terms_version: str,
    privacy_version: str,
    now_ms: int,
    referrer_partner_id: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    if terms_version != TERMS_VERSION or privacy_version != PRIVACY_VERSION:
        return {"ok": False, "reason": "stale_docs"}
    sub = str(claims["sub"])
    email = normalize_email(str(claims["email"]))
    # Client/Google profile name is ignored; account label is always derived.
    _ = name
    display = display_name_from_email(email)
    with transaction(conn):
        existing = conn.execute(
            "SELECT partner_id, approval_status FROM partner_web_account WHERE google_sub = ? OR email = ?",
            (sub, email),
        ).fetchone()
        if existing is not None:
            pid = str(existing["partner_id"])
            token = create_session(conn, pid, now_ms=now_ms)
            status = str(existing["approval_status"] or APPROVAL_APPROVED)
            return {
                "ok": True,
                "partner_id": pid,
                "token": token,
                "existing": True,
                "approval_status": status if status in _APPROVAL_VALUES else APPROVAL_APPROVED,
            }
        made = _claim_system_label(conn, display, now_ms=now_ms)
        if not made.get("ok"):
            return {"ok": False, "reason": str(made.get("reason") or "create_failed")}
        display = str(made["name"])
        pid = str(made["partner_id"])
        ref = str(referrer_partner_id) if referrer_partner_id else None
        if ref is not None and ps.get_partner(conn, ref) is None:
            ref = None
        conn.execute(
            """
            INSERT INTO partner_web_account (
                partner_id, email, password_hash, google_sub, display_name,
                referrer_partner_id, totp_enabled, approval_status,
                created_at_ms, updated_at_ms
            ) VALUES (?, ?, NULL, ?, ?, ?, 0, ?, ?, ?)
            """,
            (pid, email, sub, display, ref, APPROVAL_PENDING, int(now_ms), int(now_ms)),
        )
        record_acceptance(
            conn,
            pid,
            terms_version=terms_version,
            privacy_version=privacy_version,
            now_ms=now_ms,
        )
        token = create_session(conn, pid, now_ms=now_ms)
        return {
            "ok": True,
            "partner_id": pid,
            "token": token,
            "existing": False,
            "approval_status": APPROVAL_PENDING,
        }


def signup_line(
    conn: sqlite3.Connection,
    *,
    claims: dict[str, Any],
    terms_version: str,
    privacy_version: str,
    now_ms: int,
    referrer_partner_id: str | None = None,
) -> dict[str, Any]:
    if terms_version != TERMS_VERSION or privacy_version != PRIVACY_VERSION:
        return {"ok": False, "reason": "stale_docs"}
    sub = str(claims["sub"]).strip()
    if not sub:
        return {"ok": False, "reason": "bad_line"}
    email = normalize_email(str(claims.get("email") or ""))
    email_s = email if email and valid_email(email) else None
    display = display_name_from_line_sub(sub)
    with transaction(conn):
        existing = conn.execute(
            "SELECT partner_id, approval_status FROM partner_web_account WHERE line_sub = ?",
            (sub,),
        ).fetchone()
        if existing is None and email_s:
            existing = conn.execute(
                "SELECT partner_id, approval_status FROM partner_web_account WHERE email = ?",
                (email_s,),
            ).fetchone()
        if existing is not None:
            pid = str(existing["partner_id"])
            conn.execute(
                """
                UPDATE partner_web_account
                SET line_sub = ?, updated_at_ms = ?
                WHERE partner_id = ? AND (line_sub IS NULL OR line_sub = ?)
                """,
                (sub, int(now_ms), pid, sub),
            )
            token = create_session(conn, pid, now_ms=now_ms)
            status = str(existing["approval_status"] or APPROVAL_APPROVED)
            return {
                "ok": True,
                "partner_id": pid,
                "token": token,
                "existing": True,
                "approval_status": status if status in _APPROVAL_VALUES else APPROVAL_APPROVED,
            }
        made = _claim_system_label(conn, display, now_ms=now_ms)
        if not made.get("ok"):
            return {"ok": False, "reason": str(made.get("reason") or "create_failed")}
        display = str(made["name"])
        pid = str(made["partner_id"])
        ref = str(referrer_partner_id) if referrer_partner_id else None
        if ref is not None and ps.get_partner(conn, ref) is None:
            ref = None
        conn.execute(
            """
            INSERT INTO partner_web_account (
                partner_id, email, password_hash, google_sub, line_sub, display_name,
                referrer_partner_id, totp_enabled, approval_status,
                created_at_ms, updated_at_ms
            ) VALUES (?, ?, NULL, NULL, ?, ?, ?, 0, ?, ?, ?)
            """,
            (pid, email_s, sub, display, ref, APPROVAL_PENDING, int(now_ms), int(now_ms)),
        )
        record_acceptance(
            conn,
            pid,
            terms_version=terms_version,
            privacy_version=privacy_version,
            now_ms=now_ms,
        )
        token = create_session(conn, pid, now_ms=now_ms)
        return {
            "ok": True,
            "partner_id": pid,
            "token": token,
            "existing": False,
            "approval_status": APPROVAL_PENDING,
        }


def login_email(
    conn: sqlite3.Connection,
    *,
    email: str,
    password: str,
    now_ms: int,
) -> dict[str, Any]:
    em = normalize_email(email)
    row = conn.execute(
        "SELECT * FROM partner_web_account WHERE email = ?",
        (em,),
    ).fetchone()
    if row is None or not row["password_hash"]:
        return {"ok": False, "reason": "bad_credentials"}
    if not verify_password(password, str(row["password_hash"])):
        return {"ok": False, "reason": "bad_credentials"}
    with transaction(conn):
        token = create_session(conn, str(row["partner_id"]), now_ms=now_ms)
    status = str(row["approval_status"] if "approval_status" in row.keys() else APPROVAL_APPROVED)
    return {
        "ok": True,
        "partner_id": str(row["partner_id"]),
        "token": token,
        "approval_status": status if status in _APPROVAL_VALUES else APPROVAL_APPROVED,
    }


def store_challenge(
    conn: sqlite3.Connection,
    *,
    kind: str,
    challenge: str,
    partner_id: str | None,
    now_ms: int,
) -> str:
    cid = f"wc_{secrets.token_hex(8)}"
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO partner_web_challenge (id, partner_id, kind, challenge, expires_at_ms)
            VALUES (?, ?, ?, ?, ?)
            """,
            (cid, partner_id, kind, challenge, int(now_ms) + CHALLENGE_TTL_MS),
        )
    return cid


def take_challenge(
    conn: sqlite3.Connection, challenge_id: str, *, kind: str, now_ms: int
) -> sqlite3.Row | None:
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM partner_web_challenge WHERE id = ? AND kind = ?",
            (challenge_id, kind),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM partner_web_challenge WHERE id = ?", (challenge_id,))
        if int(row["expires_at_ms"]) <= int(now_ms):
            return None
        return row
