"""Partner self-set username. Settings are env, read at call time, then clamped.

The stable identity is ``partner.id``. ``partner.name`` and
``partner_web_account.display_name`` move together. The initial ``line-xxx``
label does not increment ``username_change_count``.

A self-set or admin name must match ``^[A-Za-z0-9]+$`` on the trimmed text.
``name_key`` (NFKC + casefold) is for uniqueness, the reserved list, the
release hold, and the retire suffix. System labels do not use this rule.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Final

from jarvise_assist import partner_store as ps
from jarvise_assist.partner_epoch import (
    RETIRE_SUFFIX_ENV as RETIRE_SUFFIX_ENV,
)
from jarvise_assist.partner_epoch import (
    retire_name_suffix as _epoch_retire_name_suffix,
)
from jarvise_assist.partner_owner_settings import DAY_MS, HOUR_MS, bounded_int_env
from jarvise_ingest.db import transaction

logger = logging.getLogger(__name__)

MIN_LEN_ENV: Final = "JARVISE_PARTNER_USERNAME_MIN_LEN"
MIN_LEN_DEFAULT: Final = 3
MIN_LEN_LO: Final = 1

MAX_LEN_ENV: Final = "JARVISE_PARTNER_USERNAME_MAX_LEN"
MAX_LEN_DEFAULT: Final = 24
# Ceiling matches ``_NAME_RE`` in partner_admin so a saved name still parses as ``p <name>``.
MAX_LEN_HI: Final = 24

CHARSET_ENV: Final = "JARVISE_PARTNER_USERNAME_CHARSET"
# Fixed rule. The env class may only narrow this set. It cannot add symbols or Thai.
DEFAULT_CHARSET: Final = "A-Za-z0-9"
_ASCII_CHARS: Final = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
_FIXED_ASCII_RE: Final = re.compile(r"^[A-Za-z0-9]+$")
_CHARSET_MAX_BODY: Final = 128
INVALID_CHARS_TH: Final = "ใช้ได้เฉพาะตัวอักษรภาษาอังกฤษ (A-Z, a-z) และตัวเลข (0-9) เท่านั้น"

MAX_CHANGES_ENV: Final = "JARVISE_PARTNER_USERNAME_MAX_CHANGES"
MAX_CHANGES_DEFAULT: Final = 1
MAX_CHANGES_LO: Final = 0
MAX_CHANGES_HI: Final = 100

COOLDOWN_HOURS_ENV: Final = "JARVISE_PARTNER_USERNAME_COOLDOWN_HOURS"
COOLDOWN_HOURS_DEFAULT: Final = 720
COOLDOWN_HOURS_LO: Final = 0
COOLDOWN_HOURS_HI: Final = 24 * 365 * 5

ALLOW_PENDING_ENV: Final = "JARVISE_PARTNER_USERNAME_ALLOW_PENDING"

RESERVED_ENV: Final = "JARVISE_PARTNER_USERNAME_RESERVED"
DEFAULT_RESERVED: Final = (
    "admin,jarvise,owner,system,root,support,official,partner,help,api,www,login,default"
)

# Env name is ``partner_epoch.RETIRE_SUFFIX_ENV``. Validation and the fallback live there.
RETIRE_SUFFIX_DEFAULT: Final = "-closed"

RATE_LIMIT_ENV: Final = "JARVISE_PARTNER_USERNAME_RATE_LIMIT"
RATE_LIMIT_DEFAULT: Final = 10
RATE_LIMIT_LO: Final = 1
RATE_LIMIT_HI: Final = 100

RATE_WINDOW_S_ENV: Final = "JARVISE_PARTNER_USERNAME_RATE_WINDOW_S"
RATE_WINDOW_S_DEFAULT: Final = 3600
RATE_WINDOW_S_LO: Final = 1
RATE_WINDOW_S_HI: Final = 7 * 24 * 3600

RELEASE_HOLD_DAYS_ENV: Final = "JARVISE_PARTNER_USERNAME_RELEASE_HOLD_DAYS"
RELEASE_HOLD_DAYS_DEFAULT: Final = 14
RELEASE_HOLD_DAYS_LO: Final = 0
RELEASE_HOLD_DAYS_HI: Final = 3650

_SOURCE_PARTNER: Final = "partner"
_SOURCE_ADMIN: Final = "admin"
_LINE_PREFIX: Final = "line-"
_ID_PREFIX: Final = "pt_"

_charset_warned: str | None = None


class UsernameError(Exception):
    """Stable ``code`` for API clients. ``cooldown_until_ms`` is set for ``cooldown``."""

    def __init__(self, code: str, *, cooldown_until_ms: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.cooldown_until_ms = cooldown_until_ms


@dataclass(frozen=True)
class UsernameSet:
    partner_id: str
    old_name: str
    new_name: str
    change_count: int
    set_at_ms: int | None
    source: str


def _bounded(name: str, *, default: int, lo: int, hi: int) -> int:
    """``bounded_int_env`` rejects a default outside ``[lo, hi]``. Clamp the default first."""
    if hi < lo:
        hi = lo
    clamped_default = min(hi, max(lo, default))
    return bounded_int_env(name, default=clamped_default, lo=lo, hi=hi)


def max_len() -> int:
    return _bounded(MAX_LEN_ENV, default=MAX_LEN_DEFAULT, lo=MIN_LEN_LO, hi=MAX_LEN_HI)


def min_len() -> int:
    return _bounded(MIN_LEN_ENV, default=MIN_LEN_DEFAULT, lo=MIN_LEN_LO, hi=max_len())


def max_changes() -> int:
    return _bounded(
        MAX_CHANGES_ENV,
        default=MAX_CHANGES_DEFAULT,
        lo=MAX_CHANGES_LO,
        hi=MAX_CHANGES_HI,
    )


def cooldown_hours() -> int:
    return _bounded(
        COOLDOWN_HOURS_ENV,
        default=COOLDOWN_HOURS_DEFAULT,
        lo=COOLDOWN_HOURS_LO,
        hi=COOLDOWN_HOURS_HI,
    )


def allow_pending() -> bool:
    raw = (os.environ.get(ALLOW_PENDING_ENV) or "").strip().lower()
    if not raw:
        return True
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return True


def rate_limit() -> int:
    return _bounded(RATE_LIMIT_ENV, default=RATE_LIMIT_DEFAULT, lo=RATE_LIMIT_LO, hi=RATE_LIMIT_HI)


def rate_window_s() -> int:
    return _bounded(
        RATE_WINDOW_S_ENV,
        default=RATE_WINDOW_S_DEFAULT,
        lo=RATE_WINDOW_S_LO,
        hi=RATE_WINDOW_S_HI,
    )


def rate_window_ms() -> int:
    return rate_window_s() * 1000


def release_hold_days() -> int:
    """Days a freed name stays taken. ``0`` turns the hold off."""
    return _bounded(
        RELEASE_HOLD_DAYS_ENV,
        default=RELEASE_HOLD_DAYS_DEFAULT,
        lo=RELEASE_HOLD_DAYS_LO,
        hi=RELEASE_HOLD_DAYS_HI,
    )


def reserved_keys() -> frozenset[str]:
    raw = os.environ.get(RESERVED_ENV)
    if raw is None or not raw.strip():
        raw = DEFAULT_RESERVED
    keys = {ps.name_key(part) for part in raw.split(",")}
    keys.discard("")
    if not keys:
        keys = {ps.name_key(part) for part in DEFAULT_RESERVED.split(",")}
        keys.discard("")
    return frozenset(keys)


def retire_name_suffix() -> str:
    """Suffix of a retired label. Blank or invalid values keep ``-closed``. Read at call time."""
    return _epoch_retire_name_suffix()


def _retire_suffix_key() -> str:
    """``name_key`` of the suffix, so case and NFKC variants match. Empty folds back to the default."""
    key = ps.name_key(retire_name_suffix())
    if key:
        return key
    return ps.name_key(RETIRE_SUFFIX_DEFAULT)


def _charset_compiles(body: str) -> bool:
    if not body or len(body) > _CHARSET_MAX_BODY:
        return False
    if re.search(r"(?<!\\)]", body):
        return False
    try:
        re.compile(f"[{body}]")
    except re.error:
        return False
    return True


def _compress_ascii(chars: set[str]) -> str:
    """Turn a subset of ``A-Za-z0-9`` into a class body such as ``A-Z`` or ``A-Za-z0-9``."""
    ordered = [ch for ch in _ASCII_CHARS if ch in chars]
    if not ordered:
        return ""
    parts: list[str] = []
    start = prev = ordered[0]
    for ch in ordered[1:]:
        if ord(ch) == ord(prev) + 1:
            prev = ch
            continue
        parts.append(start if start == prev else f"{start}-{prev}")
        start = prev = ch
    parts.append(start if start == prev else f"{start}-{prev}")
    return "".join(parts)


def _narrow_to_ascii(body: str) -> str | None:
    """Intersect ``body`` with ``A-Za-z0-9``. ``None`` when the class is unusable or empty."""
    if not _charset_compiles(body):
        return None
    try:
        extra = re.compile(f"[{body}]")
    except re.error:
        return None
    kept = {ch for ch in _ASCII_CHARS if extra.fullmatch(ch)}
    if not kept:
        return None
    return _compress_ascii(kept)


def charset_body() -> str:
    """Effective class body. An unusable env value, or one that shares nothing with ASCII, falls back."""
    global _charset_warned
    raw = (os.environ.get(CHARSET_ENV) or "").strip()
    if not raw:
        return DEFAULT_CHARSET
    narrowed = _narrow_to_ascii(raw)
    if narrowed is not None:
        return narrowed
    if _charset_warned != raw:
        _charset_warned = raw
        logger.warning(
            "%s is not a usable character class; using the default",
            CHARSET_ENV,
        )
    return DEFAULT_CHARSET


def _charset_pattern() -> re.Pattern[str]:
    body = charset_body()
    try:
        return re.compile(f"^(?:[{body}])+$")
    except re.error:
        logger.warning("%s failed to compile; using the default", CHARSET_ENV)
        return re.compile(f"^(?:[{DEFAULT_CHARSET}])+$")


def _same_spelling(left: str, right: str) -> bool:
    """Same letters ignoring ASCII case.

    ``str.casefold`` maps compatibility characters (a ligature, for example)
    onto ASCII. This check must not do that. The charset gate runs on the
    trimmed input itself.
    """
    return left.strip().lower() == right.strip().lower()


def _approval(account: sqlite3.Row) -> str:
    keys = set(account.keys())
    if "approval_status" not in keys:
        return "approved"
    return str(account["approval_status"] or "approved")


def _count_and_set_at(account: sqlite3.Row | None) -> tuple[int, int | None]:
    if account is None:
        return 0, None
    keys = set(account.keys())
    count = int(account["username_change_count"] or 0) if "username_change_count" in keys else 0
    if "username_set_at_ms" not in keys or account["username_set_at_ms"] is None:
        return count, None
    return count, int(account["username_set_at_ms"])


def _load_account(conn: sqlite3.Connection, partner_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM partner_web_account WHERE partner_id = ?",
        (str(partner_id),),
    ).fetchone()


def _self_allowed(partner: sqlite3.Row | None, account: sqlite3.Row | None) -> bool:
    if partner is None or str(partner["status"]) != "active" or account is None:
        return False
    approval = _approval(account)
    if approval == "approved":
        return True
    return approval == "pending" and allow_pending()


def _cooldown_until_ms(count: int, set_at: int | None) -> int | None:
    """Clock for the 2nd+ self change. Unused while the cap is 1 or the count is still 0."""
    if count < 1 or max_changes() <= 1 or set_at is None:
        return None
    return int(set_at) + cooldown_hours() * HOUR_MS


def public_status(conn: sqlite3.Connection, partner: sqlite3.Row, *, now_ms: int) -> dict[str, Any]:
    """Read-only facts for ``/me``. Does not reserve a name or bump the counter."""
    account = _load_account(conn, str(partner["id"]))
    count, set_at = _count_and_set_at(account)
    cap = max_changes()
    until = _cooldown_until_ms(count, set_at)
    in_cooldown = until is not None and int(now_ms) < until
    can_set = _self_allowed(partner, account) and count < cap and not in_cooldown
    return {
        "change_count": count,
        "set_at_ms": set_at,
        "can_set": can_set,
        "remaining": max(0, cap - count),
        "cooldown_until_ms": until,
        "min_len": min_len(),
        "max_len": max_len(),
        "charset_hint": charset_body(),
    }


def _require_shape(trimmed: str, current_name: str) -> str:
    """Return ``name_key`` of an acceptable name.

    The ASCII rule sees ``trimmed`` with no NFKC pass, so fullwidth text is
    ``invalid_chars``. ``line-`` and ``pt_`` are ``reserved`` even though the
    hyphen and underscore also fail the ASCII rule. Resubmitting the current
    spelling, including a system label, is ``unchanged``.
    """
    if not trimmed:
        raise UsernameError("invalid_length")
    if _same_spelling(trimmed, current_name):
        raise UsernameError("unchanged")
    lowered = trimmed.lower()
    if lowered.startswith(_LINE_PREFIX) or lowered.startswith(_ID_PREFIX):
        raise UsernameError("reserved")
    if _FIXED_ASCII_RE.fullmatch(trimmed) is None or _charset_pattern().fullmatch(trimmed) is None:
        raise UsernameError("invalid_chars")
    lo = min_len()
    hi = max_len()
    if not lo <= len(trimmed) <= hi:
        raise UsernameError("invalid_length")
    key = ps.name_key(trimmed)
    suffix_key = _retire_suffix_key()
    if key in reserved_keys() or (bool(suffix_key) and key.endswith(suffix_key)):
        raise UsernameError("reserved")
    return key


def _require_budget(count: int, set_at: int | None, *, now_ms: int) -> None:
    cap = max_changes()
    if count >= cap:
        raise UsernameError("limit_reached")
    until = _cooldown_until_ms(count, set_at)
    if until is not None and int(now_ms) < until:
        raise UsernameError("cooldown", cooldown_until_ms=until)


def _taken(conn: sqlite3.Connection, partner_id: str, key: str) -> bool:
    rows = conn.execute("SELECT id, name FROM partner").fetchall()
    for row in rows:
        if str(row["id"]) == partner_id:
            continue
        if ps.name_key(str(row["name"])) == key:
            return True
    return False


def _username_log_ready(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'partner_username_log'"
    ).fetchone()
    return row is not None


def name_is_held(
    conn: sqlite3.Connection,
    key: str,
    now_ms: int,
    *,
    partner_id: str | None = None,
) -> bool:
    """True when ``key`` is a freed name still inside the release hold.

    Call this in the same transaction as the insert that claims the name.
    ``partner_id`` set: that partner's own log rows do not hold the name, so
    they may take it back. ``None``: any partner's row holds it, which is what
    a new account sees. A row counts while ``at_ms >= now_ms - days``. ``0``
    days disables the hold. A database from before migration 51 has no log, so
    nothing is held.
    """
    if not key:
        return False
    days = release_hold_days()
    if days <= 0 or not _username_log_ready(conn):
        return False
    cutoff = int(now_ms) - days * DAY_MS
    rows = conn.execute(
        """
        SELECT partner_id, old_name
        FROM partner_username_log
        WHERE at_ms >= ?
        """,
        (cutoff,),
    ).fetchall()
    owner = None if partner_id is None else str(partner_id)
    for row in rows:
        if owner is not None and str(row["partner_id"]) == owner:
            continue
        if ps.name_key(str(row["old_name"])) == key:
            return True
    return False


def _held_by_someone_else(conn: sqlite3.Connection, partner_id: str, key: str, *, now_ms: int) -> bool:
    """Rename path. The partner who freed the name may take it back."""
    return name_is_held(conn, key, now_ms, partner_id=partner_id)


def set_username(
    conn: sqlite3.Connection,
    partner_id: str,
    new_name: str,
    *,
    source: str,
    actor: str | None,
    now_ms: int,
) -> UsernameSet:
    """Rename inside one ``BEGIN IMMEDIATE``. Re-checks every rule under the lock.

    ``source='partner'`` spends one self-change. ``source='admin'`` does not.
    """
    if source not in {_SOURCE_PARTNER, _SOURCE_ADMIN}:
        raise UsernameError("not_allowed")
    if not isinstance(new_name, str):
        raise UsernameError("invalid_chars")
    actor_s = None if actor is None else str(actor)[:128]
    pid = str(partner_id)
    with transaction(conn):
        partner = ps.get_partner(conn, pid)
        if partner is None:
            raise UsernameError("not_found" if source == _SOURCE_ADMIN else "not_allowed")
        account = _load_account(conn, pid)
        if str(partner["status"]) != "active" or account is None:
            raise UsernameError("not_allowed")
        if source == _SOURCE_PARTNER and not _self_allowed(partner, account):
            raise UsernameError("not_allowed")
        trimmed = new_name.strip()
        count, set_at = _count_and_set_at(account)
        key = _require_shape(trimmed, str(partner["name"]))
        if source == _SOURCE_PARTNER:
            _require_budget(count, set_at, now_ms=int(now_ms))
        if _taken(conn, pid, key) or _held_by_someone_else(conn, pid, key, now_ms=int(now_ms)):
            raise UsernameError("taken")
        old_name = str(partner["name"])
        try:
            conn.execute(
                "UPDATE partner SET name = ?, updated_at_ms = ? WHERE id = ?",
                (trimmed, int(now_ms), pid),
            )
            conn.execute(
                """
                UPDATE partner_web_account
                SET display_name = ?, updated_at_ms = ?
                WHERE partner_id = ?
                """,
                (trimmed, int(now_ms), pid),
            )
            if source == _SOURCE_PARTNER:
                conn.execute(
                    """
                    UPDATE partner_web_account
                    SET username_change_count = username_change_count + 1,
                        username_set_at_ms = ?
                    WHERE partner_id = ?
                    """,
                    (int(now_ms), pid),
                )
                count = count + 1
                set_at = int(now_ms)
            conn.execute(
                """
                INSERT INTO partner_username_log (
                    partner_id, old_name, new_name, source, actor, at_ms
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pid, old_name, trimmed, source, actor_s, int(now_ms)),
            )
        except sqlite3.IntegrityError as exc:
            if "unique" in str(exc).lower():
                raise UsernameError("taken") from exc
            raise
        kept = ps.get_partner(conn, pid)
        if kept is None or str(kept["id"]) != pid:
            raise UsernameError("not_allowed")
        return UsernameSet(
            partner_id=pid,
            old_name=old_name,
            new_name=trimmed,
            change_count=count,
            set_at_ms=set_at,
            source=source,
        )
