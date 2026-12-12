"""Firecrawl credit budget for the Hermes proxy.

Usage lives in ``data/hermes-external/usage.sqlite``. It never touches the
analytics ledger. The proxy reserves the conservative cost in one
``BEGIN IMMEDIATE`` transaction before it calls Firecrawl, voids that
reservation when the upstream call fails before billing, and reconciles a
reported ``creditsUsed`` onto the same row after a success.

An empty run key is not stored and is not a per-run cap. Hermes does not send
a run key, so proxy traffic is limited by the monthly budget only. The per-run
cap applies only when a caller passes a non-empty run key.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_USAGE_DB = Path("data/hermes-external/usage.sqlite")
DEFAULT_MONTHLY_CREDITS = 1000
DEFAULT_MAX_SEARCHES_PER_RUN = 2
DEFAULT_CREDIT_WARN_REMAINING = 100
# Firecrawl bills search at 2 credits per 10 results. One omitted or small
# limit is one block. Scrape stays 1 credit per page before extras.
DEFAULT_CREDITS_PER_SEARCH = 2
DEFAULT_CREDITS_PER_SCRAPE = 1
DEFAULT_SANITIZE_MAX_CHARS = 4000
DEFAULT_SQLITE_TIMEOUT_S = 5
DEFAULT_SEARCH_BLOCK_SIZE = 10
DEFAULT_SEARCH_DEFAULT_LIMIT = 10
DEFAULT_MAX_SEARCH_LIMIT = 100
DEFAULT_CREDITS_JSON = 4
DEFAULT_CREDITS_SCREENSHOT = 1
DEFAULT_CREDITS_STEALTH = 4
DEFAULT_CREDITS_PER_ACTION = 1
DEFAULT_CREDITS_CHANGE_TRACKING = 1
DEFAULT_MAX_REPORTED_CREDITS = 1_000_000
# SQLite INTEGER is signed 64-bit. A larger stored credit cannot be written.
_SQLITE_INT_MAX = 2**63 - 1

_ENV_MONTHLY = "JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS"
_ENV_MAX_PER_RUN = "JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN"
_ENV_WARN = "JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING"
_ENV_CREDITS_SEARCH = "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH"
_ENV_CREDITS_SCRAPE = "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE"
_ENV_SQLITE_TIMEOUT = "JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S"
_ENV_BLOCK_SIZE = "JARVISE_HERMES_FIRECRAWL_SEARCH_BLOCK_SIZE"
_ENV_DEFAULT_LIMIT = "JARVISE_HERMES_FIRECRAWL_SEARCH_DEFAULT_LIMIT"
_ENV_MAX_LIMIT = "JARVISE_HERMES_FIRECRAWL_MAX_SEARCH_LIMIT"
_ENV_CREDITS_JSON = "JARVISE_HERMES_FIRECRAWL_CREDITS_JSON"
_ENV_CREDITS_SCREENSHOT = "JARVISE_HERMES_FIRECRAWL_CREDITS_SCREENSHOT"
_ENV_CREDITS_STEALTH = "JARVISE_HERMES_FIRECRAWL_CREDITS_STEALTH"
_ENV_CREDITS_ACTION = "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_ACTION"
_ENV_CREDITS_CHANGE = "JARVISE_HERMES_FIRECRAWL_CREDITS_CHANGE_TRACKING"
_ENV_MAX_REPORTED = "JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS"
_ENV_USAGE_DB = "JARVISE_HERMES_FIRECRAWL_USAGE_DB"
_ENV_KEYS = "JARVISE_FIRECRAWL_API_KEYS"
_ENV_KEY = "JARVISE_FIRECRAWL_API_KEY"

_SCHEMA_KIND = "hermes_firecrawl_usage"
_ALERT_LOW = "low"
_ALERT_OK = "ok"
_RUN_KEY_MAX = 128

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(sk-[A-Za-z0-9_-]{8,})\b"),
    re.compile(r"(?i)\b(Bearer\s+[A-Za-z0-9._~+/=-]{8,})\b"),
    re.compile(r"(?i)\b(api[_-]?key\s*[:=]\s*\S{8,})"),
    re.compile(r"(?i)\b(x-api-key\s*[:=]\s*\S{8,})"),
    re.compile(r"(?i)\b(password\s*[:=]\s*\S{4,})"),
    re.compile(r"(?i)\b(secret\s*[:=]\s*\S{8,})"),
    re.compile(r"(?i)\b(token\s*[:=]\s*\S{8,})"),
    re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----"),
)


class FirecrawlStorageError(sqlite3.OperationalError):
    """Bad storage setting. ``reason`` is a fixed code, not a message body."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SettleOutcome(str, Enum):
    """Result of writing a reported usage figure onto a reservation."""

    SETTLED = "settled"
    NOT_RESERVED = "not_reserved"
    FAILED = "failed"
    OVERFLOW = "overflow"


@dataclass(frozen=True)
class CostRates:
    """Per-unit credits. ``error`` set means fail closed: do not price a body."""

    block_size: int
    default_limit: int
    max_limit: int
    json_extra: int
    screenshot_extra: int
    stealth_extra: int
    action_extra: int
    change_tracking_extra: int
    max_reported: int
    error: str | None
    error_setting: str | None


@dataclass(frozen=True)
class CreditSettings:
    """Budget numbers. ``error`` set means fail closed: do not use the ints."""

    monthly: int
    per_run: int
    warn: int
    credits_search: int
    credits_scrape: int
    error: str | None
    error_setting: str | None


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def usage_db_path() -> Path:
    raw = (os.environ.get(_ENV_USAGE_DB) or "").strip()
    if raw:
        return Path(raw)
    return _repo_root() / DEFAULT_USAGE_DB


def _parse_cap(name: str, default: int) -> tuple[int, str | None]:
    """Empty uses the default. ``0`` is kept. Non-numeric and negative block."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default, None
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("firecrawl setting blocked name=%s reason=non_numeric", name)
        return default, "non_numeric"
    if value < 0:
        logger.warning("firecrawl setting blocked name=%s reason=negative", name)
        return default, "negative"
    return value, None


def load_credit_settings() -> CreditSettings:
    pairs = (
        (_ENV_MONTHLY, DEFAULT_MONTHLY_CREDITS),
        (_ENV_MAX_PER_RUN, DEFAULT_MAX_SEARCHES_PER_RUN),
        (_ENV_WARN, DEFAULT_CREDIT_WARN_REMAINING),
        (_ENV_CREDITS_SEARCH, DEFAULT_CREDITS_PER_SEARCH),
        (_ENV_CREDITS_SCRAPE, DEFAULT_CREDITS_PER_SCRAPE),
    )
    values: list[int] = []
    for name, default in pairs:
        value, reason = _parse_cap(name, default)
        if reason is not None:
            return CreditSettings(
                monthly=DEFAULT_MONTHLY_CREDITS,
                per_run=DEFAULT_MAX_SEARCHES_PER_RUN,
                warn=DEFAULT_CREDIT_WARN_REMAINING,
                credits_search=DEFAULT_CREDITS_PER_SEARCH,
                credits_scrape=DEFAULT_CREDITS_PER_SCRAPE,
                error=reason,
                error_setting=name,
            )
        values.append(value)
    monthly, per_run, warn, credits_search, credits_scrape = values
    return CreditSettings(
        monthly=monthly,
        per_run=per_run,
        warn=warn,
        credits_search=credits_search,
        credits_scrape=credits_scrape,
        error=None,
        error_setting=None,
    )


def _parse_positive(name: str, default: int) -> tuple[int, str | None]:
    """Empty uses the default. ``0`` and negative block."""
    value, reason = _parse_cap(name, default)
    if reason is not None:
        return default, reason
    if value <= 0:
        logger.warning("firecrawl setting blocked name=%s reason=non_positive", name)
        return default, "non_positive"
    return value, None


def _cost_error(reason: str, setting: str) -> CostRates:
    return CostRates(
        block_size=DEFAULT_SEARCH_BLOCK_SIZE,
        default_limit=DEFAULT_SEARCH_DEFAULT_LIMIT,
        max_limit=DEFAULT_MAX_SEARCH_LIMIT,
        json_extra=DEFAULT_CREDITS_JSON,
        screenshot_extra=DEFAULT_CREDITS_SCREENSHOT,
        stealth_extra=DEFAULT_CREDITS_STEALTH,
        action_extra=DEFAULT_CREDITS_PER_ACTION,
        change_tracking_extra=DEFAULT_CREDITS_CHANGE_TRACKING,
        max_reported=DEFAULT_MAX_REPORTED_CREDITS,
        error=reason,
        error_setting=setting,
    )


def load_cost_rates() -> CostRates:
    """Unit prices for one Firecrawl call. Extras may be ``0`` (that option is free)."""
    positive = (
        (_ENV_BLOCK_SIZE, DEFAULT_SEARCH_BLOCK_SIZE),
        (_ENV_DEFAULT_LIMIT, DEFAULT_SEARCH_DEFAULT_LIMIT),
        (_ENV_MAX_LIMIT, DEFAULT_MAX_SEARCH_LIMIT),
        (_ENV_MAX_REPORTED, DEFAULT_MAX_REPORTED_CREDITS),
    )
    sized: list[int] = []
    for name, default in positive:
        value, reason = _parse_positive(name, default)
        if reason is not None:
            return _cost_error(reason, name)
        sized.append(value)
    extras = (
        (_ENV_CREDITS_JSON, DEFAULT_CREDITS_JSON),
        (_ENV_CREDITS_SCREENSHOT, DEFAULT_CREDITS_SCREENSHOT),
        (_ENV_CREDITS_STEALTH, DEFAULT_CREDITS_STEALTH),
        (_ENV_CREDITS_ACTION, DEFAULT_CREDITS_PER_ACTION),
        (_ENV_CREDITS_CHANGE, DEFAULT_CREDITS_CHANGE_TRACKING),
    )
    extra_values: list[int] = []
    for name, default in extras:
        value, reason = _parse_cap(name, default)
        if reason is not None:
            return _cost_error(reason, name)
        extra_values.append(value)
    block_size, default_limit, max_limit, max_reported = sized
    if max_reported > _SQLITE_INT_MAX:
        logger.warning("firecrawl setting blocked name=%s reason=integer_range", _ENV_MAX_REPORTED)
        return _cost_error("integer_range", _ENV_MAX_REPORTED)
    if default_limit > max_limit:
        logger.warning("firecrawl setting blocked name=%s reason=limit_range", _ENV_DEFAULT_LIMIT)
        return _cost_error("limit_range", _ENV_DEFAULT_LIMIT)
    json_extra, screenshot_extra, stealth_extra, action_extra, change_extra = extra_values
    return CostRates(
        block_size=block_size,
        default_limit=default_limit,
        max_limit=max_limit,
        json_extra=json_extra,
        screenshot_extra=screenshot_extra,
        stealth_extra=stealth_extra,
        action_extra=action_extra,
        change_tracking_extra=change_extra,
        max_reported=max_reported,
        error=None,
        error_setting=None,
    )


def sqlite_timeout_s() -> tuple[int, str | None]:
    """Lock wait in seconds. The same value is the busy_timeout in milliseconds."""
    return _parse_positive(_ENV_SQLITE_TIMEOUT, DEFAULT_SQLITE_TIMEOUT_S)


def monthly_credit_budget() -> int:
    settings = load_credit_settings()
    if settings.error is not None:
        return 0
    return settings.monthly


def max_searches_per_run() -> int:
    settings = load_credit_settings()
    if settings.error is not None:
        return 0
    return settings.per_run


def credit_warn_remaining() -> int:
    settings = load_credit_settings()
    if settings.error is not None:
        return 0
    return settings.warn


def _month_key(now_ms: int) -> str:
    stamp = now_ms / 1000.0
    return time.strftime("%Y-%m", time.gmtime(stamp))


def usage_month_key(now_ms: int) -> str:
    """UTC month ``YYYY-MM`` for ``now_ms`` milliseconds."""
    return _month_key(now_ms)


def _normalize_lock_wait(wait_s: float) -> tuple[float, int]:
    """Seconds for ``sqlite3.connect`` and milliseconds for ``busy_timeout``.

    The millisecond value is truncated, so the wait stays inside ``wait_s``.
    """
    if wait_s <= 0:
        return 0.0, 0
    if wait_s > 86400:
        wait_s = 86400.0
    return wait_s, int(wait_s * 1000)


def _apply_busy_timeout(conn: sqlite3.Connection, wait_s: float) -> None:
    _wait_s, busy_ms = _normalize_lock_wait(wait_s)
    conn.execute(f"PRAGMA busy_timeout={busy_ms}")


def _connect(path: Path, *, timeout_s: float | None = None) -> sqlite3.Connection:
    """Open the usage database.

    ``timeout_s`` overrides the configured lock wait for this connection,
    including later ``BEGIN IMMEDIATE`` statements. Reconciliation passes the
    time left in its budget. ``None`` keeps
    ``JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S``.
    """
    if timeout_s is None:
        seconds, reason = sqlite_timeout_s()
        if reason is not None:
            raise FirecrawlStorageError(reason)
        wait_s = float(seconds)
    else:
        wait_s = timeout_s
    wait_s, _busy_ms = _normalize_lock_wait(wait_s)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=wait_s, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        _apply_busy_timeout(conn, wait_s)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        return


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS monthly_usage (
            month_key TEXT PRIMARY KEY,
            credits_used INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS run_searches (
            run_key TEXT PRIMARY KEY,
            search_count INTEGER NOT NULL DEFAULT 0,
            updated_ms INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alert_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reservations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month_key TEXT NOT NULL,
            run_key TEXT,
            credits INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_ms INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS key_cooldown (
            fingerprint TEXT PRIMARY KEY,
            cooldown_until_ms INTEGER NOT NULL
        );
        """
    )
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
    if row is None:
        conn.execute("INSERT INTO schema_meta(key, value) VALUES ('kind', ?)", (_SCHEMA_KIND,))
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES ('version', '1') ON CONFLICT(key) DO NOTHING"
        )
    elif row["value"] != _SCHEMA_KIND:
        raise RuntimeError("usage sqlite kind mismatch")


def sanitize_untrusted_text(text: str, *, max_chars: int = DEFAULT_SANITIZE_MAX_CHARS) -> str:
    """Strip secret-like patterns and cap length before model-facing use."""
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[redacted]", cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1] + "…"
    return cleaned


def hermes_key_pool() -> list[str]:
    """Hermes pool only. The RAG ``FIRECRAWL_API_KEY`` is not a member."""
    seen: set[str] = set()
    keys: list[str] = []
    raw = os.environ.get(_ENV_KEYS) or ""
    for part in raw.split(","):
        item = part.strip()
        if not item or item in seen:
            continue
        seen.add(item)
        keys.append(item)
    if not keys:
        single = (os.environ.get(_ENV_KEY) or "").strip()
        if single:
            keys.append(single)
    return keys


def firecrawl_api_key_configured() -> bool:
    return bool(hermes_key_pool())


def key_fingerprint(key: str) -> str:
    """Short hash for cooldown rows. Not reversible to the key in this table."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _normalize_run_key(run_key: str | None) -> tuple[str | None, str | None]:
    key = (run_key or "").strip()
    if not key:
        return None, None
    if len(key) > _RUN_KEY_MAX:
        return None, "run_key_rejected"
    return key, None


def check_credit_budget(*, db_path: Path | None = None, now_ms: int | None = None) -> dict[str, Any]:
    """Remaining credits for the UTC month of ``now_ms`` (wall clock when omitted)."""
    settings = load_credit_settings()
    stamp = now_ms if now_ms is not None else int(time.time() * 1000)
    try:
        month = _month_key(stamp)
    except (OverflowError, OSError, ValueError):
        return {
            "month": None,
            "budget": None,
            "used": None,
            "remaining": None,
            "low": False,
            "blocked": True,
            "error": "bad_clock",
        }
    if settings.error is not None:
        return {
            "month": month,
            "budget": None,
            "used": None,
            "remaining": None,
            "low": False,
            "blocked": True,
            "error": settings.error,
            "setting": settings.error_setting,
        }
    path = db_path or usage_db_path()
    used = 0
    try:
        conn = _connect(path)
        try:
            _ensure_schema(conn)
            row = conn.execute(
                "SELECT credits_used FROM monthly_usage WHERE month_key = ?", (month,)
            ).fetchone()
            if row is not None:
                used = int(row["credits_used"])
        finally:
            conn.close()
    except FirecrawlStorageError as exc:
        logger.warning("firecrawl usage unread reason=%s", exc.reason)
        return {
            "month": month,
            "budget": settings.monthly,
            "used": None,
            "remaining": None,
            "low": False,
            "blocked": True,
            "error": exc.reason,
            "setting": _ENV_SQLITE_TIMEOUT,
        }
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl usage unread type=%s", type(exc).__name__)
        return {
            "month": month,
            "budget": settings.monthly,
            "used": None,
            "remaining": None,
            "low": False,
            "blocked": True,
            "error": type(exc).__name__,
        }
    remaining = max(settings.monthly - used, 0)
    low = remaining <= settings.warn
    blocked = remaining <= 0 or settings.monthly <= 0
    return {
        "month": month,
        "budget": settings.monthly,
        "used": used,
        "remaining": remaining,
        "low": low,
        "blocked": blocked,
        "warn_threshold": settings.warn,
        "error": None,
    }


def searches_allowed(
    run_key: str,
    *,
    credits: int | None = None,
    db_path: Path | None = None,
    now_ms: int | None = None,
) -> bool:
    """Read-only preview. The proxy gates on ``reserve_usage``, not this."""
    settings = load_credit_settings()
    if settings.error is not None or settings.monthly <= 0:
        return False
    cost = settings.credits_search if credits is None else int(credits)
    if cost <= 0:
        return False
    budget = check_credit_budget(db_path=db_path, now_ms=now_ms)
    remaining = budget.get("remaining")
    if budget.get("blocked") or remaining is None or not isinstance(remaining, int):
        return False
    if remaining < cost:
        return False
    key, rejected = _normalize_run_key(run_key)
    if rejected is not None:
        return False
    if not key:
        return True
    if settings.per_run <= 0:
        return False
    path = db_path or usage_db_path()
    try:
        conn = _connect(path)
        try:
            _ensure_schema(conn)
            row = conn.execute("SELECT search_count FROM run_searches WHERE run_key = ?", (key,)).fetchone()
            count = int(row["search_count"]) if row is not None else 0
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False
    return count < settings.per_run


def _sqlite_sum_fits(used: int, add: int) -> bool:
    """True when ``used + add`` is still a SQLite INTEGER.

    ``add`` is a positive credit delta. The check runs before the SQL addition
    so SQLite is not asked to store a value past ``2**63 - 1``.
    """
    if add <= 0 or add > _SQLITE_INT_MAX:
        return False
    if used < 0 or used > _SQLITE_INT_MAX:
        return False
    return used <= _SQLITE_INT_MAX - add


def reserve_usage(
    run_key: str | None,
    *,
    credits: int,
    db_path: Path | None = None,
    now_ms: int | None = None,
    pending_owed: int = 0,
    lock_wait_s: float | None = None,
) -> dict[str, Any]:
    """Check the month of ``now_ms`` and insert one reservation in one transaction.

    ``pending_owed`` is the known increase for this month that is not in
    ``monthly_usage`` yet. The caller computes it under the pending-map lock
    and holds that lock for this whole call, so a settlement cannot commit the
    same increase before this decision. ``lock_wait_s`` is the time left on
    that caller's deadline and bounds this connection and ``BEGIN IMMEDIATE``.
    ``None`` keeps the configured timeout. The reserved credit is already in the
    month total; only the extra is added here. A total that would pass SQLite's
    signed 64-bit integer is refused with ``monthly_cap`` and is not written.
    """
    settings = load_credit_settings()
    if settings.error is not None:
        return {"ok": False, "reason": settings.error, "setting": settings.error_setting}
    _seconds, timeout_reason = sqlite_timeout_s()
    if timeout_reason is not None:
        return {"ok": False, "reason": timeout_reason, "setting": _ENV_SQLITE_TIMEOUT}
    cost = int(credits)
    if cost <= 0 or settings.monthly <= 0:
        return {"ok": False, "reason": "hard_stop"}
    key, rejected = _normalize_run_key(run_key)
    if rejected is not None:
        return {"ok": False, "reason": rejected}
    if key and settings.per_run <= 0:
        return {"ok": False, "reason": "hard_stop"}
    stamp = now_ms if now_ms is not None else int(time.time() * 1000)
    try:
        month = _month_key(stamp)
    except (OverflowError, OSError, ValueError):
        return {"ok": False, "reason": "bad_clock"}
    path = db_path or usage_db_path()
    started = time.monotonic()
    try:
        if lock_wait_s is None:
            conn = _connect(path)
        else:
            conn = _connect(path, timeout_s=0.0 if lock_wait_s < 0 else lock_wait_s)
    except FirecrawlStorageError as exc:
        logger.warning("firecrawl usage open blocked reason=%s", exc.reason)
        return {"ok": False, "reason": exc.reason, "setting": _ENV_SQLITE_TIMEOUT}
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl usage open failed type=%s", type(exc).__name__)
        return {"ok": False, "reason": "write_failed"}
    try:
        _ensure_schema(conn)
        if lock_wait_s is not None:
            left = lock_wait_s - (time.monotonic() - started)
            _apply_busy_timeout(conn, 0.0 if left < 0 else left)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT credits_used FROM monthly_usage WHERE month_key = ?", (month,)).fetchone()
        used = int(row["credits_used"]) if row is not None else 0
        owed = pending_owed if pending_owed > 0 else 0
        if not _sqlite_sum_fits(used, cost) or used + owed + cost > settings.monthly:
            _rollback(conn)
            return {"ok": False, "reason": "monthly_cap", "month": month}
        if key:
            run_row = conn.execute(
                "SELECT search_count FROM run_searches WHERE run_key = ?", (key,)
            ).fetchone()
            count = int(run_row["search_count"]) if run_row is not None else 0
            if count + 1 > settings.per_run:
                _rollback(conn)
                return {"ok": False, "reason": "run_cap", "month": month}
        cur = conn.execute(
            """
            INSERT INTO reservations(month_key, run_key, credits, status, created_ms)
            VALUES (?, ?, ?, 'reserved', ?)
            """,
            (month, key, cost, stamp),
        )
        reservation_id = cur.lastrowid
        if reservation_id is None:
            _rollback(conn)
            return {"ok": False, "reason": "write_failed"}
        conn.execute(
            """
            INSERT INTO monthly_usage(month_key, credits_used) VALUES (?, ?)
            ON CONFLICT(month_key) DO UPDATE SET credits_used = credits_used + excluded.credits_used
            """,
            (month, cost),
        )
        if key:
            conn.execute(
                """
                INSERT INTO run_searches(run_key, search_count, updated_ms) VALUES (?, 1, ?)
                ON CONFLICT(run_key) DO UPDATE SET
                    search_count = search_count + 1,
                    updated_ms = excluded.updated_ms
                """,
                (key, stamp),
            )
        conn.execute("COMMIT")
    except (OSError, sqlite3.Error) as exc:
        _rollback(conn)
        logger.warning("firecrawl usage reserve failed type=%s", type(exc).__name__)
        return {"ok": False, "reason": "write_failed"}
    finally:
        conn.close()
    return {
        "ok": True,
        "reservation_id": int(reservation_id),
        "credits": cost,
        "month": month,
        "run_key": key,
    }


def finalize_reservation(reservation_id: int, *, db_path: Path | None = None) -> bool:
    """Mark a reserved row billed. A voided row stays void."""
    path = db_path or usage_db_path()
    try:
        conn = _connect(path)
    except OSError as exc:
        logger.warning("firecrawl usage open failed type=%s", type(exc).__name__)
        return False
    try:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE reservations SET status = 'billed' WHERE id = ? AND status = 'reserved'",
            (reservation_id,),
        )
        conn.execute("COMMIT")
        return cur.rowcount == 1
    except (OSError, sqlite3.Error) as exc:
        _rollback(conn)
        logger.warning("firecrawl usage finalize failed type=%s", type(exc).__name__)
        return False
    finally:
        conn.close()


def settle_reservation(
    reservation_id: int,
    *,
    reported: int | None,
    max_reported: int,
    db_path: Path | None = None,
) -> bool:
    """Bill ``reported`` credits when Firecrawl sends a usage figure.

    A missing or negative report keeps the reservation. A report above
    ``max_reported`` is charged at that cap. The run counter is unchanged.
    False means the row was not newly billed.
    """
    return (
        settle_reservation_outcome(
            reservation_id,
            reported=reported,
            max_reported=max_reported,
            db_path=db_path,
        )
        is SettleOutcome.SETTLED
    )


def settle_reservation_outcome(
    reservation_id: int,
    *,
    reported: int | None,
    max_reported: int,
    db_path: Path | None = None,
    lock_wait_s: float | None = None,
) -> SettleOutcome:
    """Bill ``reported`` credits, or keep the reserved amount when it is missing.

    ``SETTLED`` wrote this bill. ``NOT_RESERVED`` means the row was already
    billed or void, and this call did not charge again. ``FAILED`` is a
    storage error. ``OVERFLOW`` means the billed total would not fit in a
    SQLite integer (``used + delta`` past ``2**63 - 1``, or a final amount
    past that limit). The row stays ``reserved`` and this call does not
    retry. ``OSError`` and ``sqlite3.Error`` from open or schema setup
    return ``FAILED`` and are not raised.

    ``lock_wait_s`` bounds sqlite lock waits for this call, including connect
    and ``BEGIN IMMEDIATE``. Reconciliation passes the time left in its
    budget. The request path passes the time left on its SQLite-timeout
    deadline. ``None`` keeps the configured timeout.
    """
    path = db_path or usage_db_path()
    started = time.monotonic()
    try:
        if lock_wait_s is None:
            conn = _connect(path)
        else:
            conn = _connect(path, timeout_s=lock_wait_s)
    except FirecrawlStorageError as exc:
        logger.warning("firecrawl usage settle blocked reason=%s", exc.reason)
        return SettleOutcome.FAILED
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl usage open failed type=%s", type(exc).__name__)
        return SettleOutcome.FAILED

    def tighten() -> None:
        if lock_wait_s is None:
            return
        left = lock_wait_s - (time.monotonic() - started)
        _apply_busy_timeout(conn, left)

    over_reserved = 0
    over_reported = 0
    outcome = SettleOutcome.FAILED
    try:
        tighten()
        _ensure_schema(conn)
        tighten()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT month_key, credits, status FROM reservations WHERE id = ?",
            (reservation_id,),
        ).fetchone()
        if row is None or row["status"] != "reserved":
            _rollback(conn)
            outcome = SettleOutcome.NOT_RESERVED
        else:
            reserved_credits = int(row["credits"])
            final = reserved_credits
            if reported is not None and reported >= 0:
                final = reported if reported <= max_reported else max_reported
                if final < reserved_credits and reported > max_reported:
                    final = reserved_credits
            overflow = final > _SQLITE_INT_MAX
            delta = 0
            if not overflow:
                delta = final - reserved_credits
                if delta > 0:
                    usage = conn.execute(
                        "SELECT credits_used FROM monthly_usage WHERE month_key = ?",
                        (row["month_key"],),
                    ).fetchone()
                    used_now = int(usage["credits_used"]) if usage is not None else 0
                    if not _sqlite_sum_fits(used_now, delta):
                        overflow = True
            if overflow:
                _rollback(conn)
                logger.warning("firecrawl credit reconcile reason=usage_overflow")
                outcome = SettleOutcome.OVERFLOW
            else:
                if delta > 0:
                    conn.execute(
                        """
                        INSERT INTO monthly_usage(month_key, credits_used) VALUES (?, ?)
                        ON CONFLICT(month_key) DO UPDATE SET
                            credits_used = credits_used + excluded.credits_used
                        """,
                        (row["month_key"], delta),
                    )
                    over_reserved = reserved_credits
                    over_reported = final
                elif delta < 0:
                    refund = -delta
                    conn.execute(
                        """
                        UPDATE monthly_usage
                        SET credits_used = CASE
                            WHEN credits_used > ? THEN credits_used - ?
                            ELSE 0
                        END
                        WHERE month_key = ?
                        """,
                        (refund, refund, row["month_key"]),
                    )
                updated = conn.execute(
                    """
                    UPDATE reservations
                    SET status = 'billed', credits = ?
                    WHERE id = ? AND status = 'reserved'
                    """,
                    (final, reservation_id),
                )
                if updated.rowcount != 1:
                    _rollback(conn)
                    outcome = SettleOutcome.NOT_RESERVED
                else:
                    conn.execute("COMMIT")
                    outcome = SettleOutcome.SETTLED
    except (OSError, sqlite3.Error, OverflowError) as exc:
        _rollback(conn)
        logger.warning("firecrawl usage settle failed type=%s", type(exc).__name__)
        outcome = SettleOutcome.FAILED
    finally:
        conn.close()
    if outcome is SettleOutcome.SETTLED and over_reported > over_reserved:
        logger.warning(
            "firecrawl credit reconcile reason=reported_over_reserved reserved=%s reported=%s",
            over_reserved,
            over_reported,
        )
    return outcome


def void_reservation(reservation_id: int, *, db_path: Path | None = None) -> bool:
    """Return a reserved credit when the upstream call was not billed."""
    path = db_path or usage_db_path()
    try:
        conn = _connect(path)
    except OSError as exc:
        logger.warning("firecrawl usage open failed type=%s", type(exc).__name__)
        return False
    try:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT month_key, run_key, credits, status FROM reservations WHERE id = ?",
            (reservation_id,),
        ).fetchone()
        if row is None or row["status"] != "reserved":
            _rollback(conn)
            return False
        conn.execute(
            "UPDATE reservations SET status = 'void' WHERE id = ? AND status = 'reserved'",
            (reservation_id,),
        )
        conn.execute(
            """
            UPDATE monthly_usage
            SET credits_used = CASE
                WHEN credits_used > ? THEN credits_used - ?
                ELSE 0
            END
            WHERE month_key = ?
            """,
            (int(row["credits"]), int(row["credits"]), row["month_key"]),
        )
        run_key = row["run_key"]
        if run_key:
            conn.execute(
                """
                UPDATE run_searches
                SET search_count = CASE
                    WHEN search_count > 1 THEN search_count - 1
                    ELSE 0
                END
                WHERE run_key = ?
                """,
                (run_key,),
            )
        conn.execute("COMMIT")
        return True
    except (OSError, sqlite3.Error) as exc:
        _rollback(conn)
        logger.warning("firecrawl usage void failed type=%s", type(exc).__name__)
        return False
    finally:
        conn.close()


def record_search(
    run_key: str,
    *,
    credits: int | None = None,
    db_path: Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Reserve and bill one search. Direct callers have no upstream call to void.

    An omitted ``credits`` uses ``JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH``.
    """
    path = db_path or usage_db_path()
    amount = credits
    if amount is None:
        settings = load_credit_settings()
        if settings.error is not None:
            return {"ok": False, "reason": settings.error, "setting": settings.error_setting}
        amount = settings.credits_search
    reserved = reserve_usage(run_key, credits=amount, db_path=path, now_ms=now_ms)
    if not reserved.get("ok"):
        return reserved
    reservation_id = reserved.get("reservation_id")
    if not isinstance(reservation_id, int) or not finalize_reservation(reservation_id, db_path=path):
        if isinstance(reservation_id, int):
            void_reservation(reservation_id, db_path=path)
        return {"ok": False, "reason": "write_failed", "run_key": reserved.get("run_key")}
    stamp = now_ms if now_ms is not None else int(time.time() * 1000)
    return {
        "ok": True,
        "run_key": reserved.get("run_key"),
        "credits": reserved.get("credits"),
        **check_credit_budget(db_path=path, now_ms=stamp),
    }


def keys_not_cooling(
    keys: list[str],
    *,
    db_path: Path | None = None,
    now_ms: int,
) -> list[str]:
    """Keys whose cooldown has expired. The raw key is not read back from sqlite."""
    if not keys:
        return []
    path = db_path or usage_db_path()
    fingerprints = {key_fingerprint(key): key for key in keys}
    cooling: set[str] = set()
    try:
        conn = _connect(path)
        try:
            _ensure_schema(conn)
            rows = conn.execute("SELECT fingerprint, cooldown_until_ms FROM key_cooldown").fetchall()
            for row in rows:
                fingerprint = str(row["fingerprint"])
                if fingerprint in fingerprints and int(row["cooldown_until_ms"]) > now_ms:
                    cooling.add(fingerprint)
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl cooldown unread type=%s", type(exc).__name__)
        return []
    return [key for key in keys if key_fingerprint(key) not in cooling]


def mark_key_cooling(
    key: str,
    *,
    cooldown_s: int,
    db_path: Path | None = None,
    now_ms: int,
) -> bool:
    """Remember a quota failure by fingerprint. The key itself is not stored."""
    if cooldown_s < 0:
        return False
    path = db_path or usage_db_path()
    fingerprint = key_fingerprint(key)
    until = now_ms + (cooldown_s * 1000)
    try:
        conn = _connect(path)
    except OSError as exc:
        logger.warning("firecrawl cooldown write failed type=%s", type(exc).__name__)
        return False
    try:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO key_cooldown(fingerprint, cooldown_until_ms) VALUES (?, ?)
            ON CONFLICT(fingerprint) DO UPDATE SET cooldown_until_ms = excluded.cooldown_until_ms
            """,
            (fingerprint, until),
        )
        conn.execute("COMMIT")
        return True
    except (OSError, sqlite3.Error) as exc:
        _rollback(conn)
        logger.warning("firecrawl cooldown write failed type=%s", type(exc).__name__)
        return False
    finally:
        conn.close()


def firecrawl_edge_alerted(*, low: bool, remaining: int | None, prev: str | None) -> str | None:
    """Edge to send. Does not write. ``None`` remaining is not a recovery."""
    if remaining is None:
        return None
    previous = (prev or "").strip()
    if low:
        if previous == _ALERT_LOW:
            return None
        return _ALERT_LOW
    if previous == _ALERT_LOW:
        return _ALERT_OK
    return None


def read_alert_state(month: str, *, db_path: Path | None = None) -> tuple[str | None, str | None]:
    """Return ``(value, error)``. ``error`` set means the row was not read."""
    path = db_path or usage_db_path()
    key = f"credit_alert:{month}"
    try:
        conn = _connect(path)
        try:
            _ensure_schema(conn)
            row = conn.execute("SELECT value FROM alert_state WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl alert state unread type=%s", type(exc).__name__)
        return None, type(exc).__name__
    if row is None:
        return None, None
    return str(row["value"]), None


def acknowledge_firecrawl_alert(month: str, value: str, *, db_path: Path | None = None) -> bool:
    """Persist ``low`` or ``ok`` after Telegram has already returned True."""
    if value not in {_ALERT_LOW, _ALERT_OK}:
        return False
    path = db_path or usage_db_path()
    key = f"credit_alert:{month}"
    try:
        conn = _connect(path)
        try:
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO alert_state(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl alert write failed type=%s", type(exc).__name__)
        return False
    return True


def monitor_firecrawl_credits(*, db_path: Path | None = None, now_ms: int | None = None) -> dict[str, Any]:
    """Credit check for the monitor job. Does not call Firecrawl and does not latch alerts."""
    if not firecrawl_api_key_configured():
        return {"ok": True, "disabled": True, "reason": "no_key"}
    path = db_path or usage_db_path()
    status = check_credit_budget(db_path=path, now_ms=now_ms)
    status["disabled"] = False
    if status.get("error") or status.get("remaining") is None:
        status["ok"] = False
        status["alert"] = None
        return status
    month = status.get("month")
    if not isinstance(month, str):
        status["ok"] = False
        status["alert"] = None
        status["error"] = status.get("error") or "bad_clock"
        return status
    prev, alert_error = read_alert_state(month, db_path=path)
    if alert_error is not None:
        status["ok"] = False
        status["alert"] = None
        status["error"] = alert_error
        return status
    remaining = status.get("remaining")
    status["alert"] = firecrawl_edge_alerted(
        low=bool(status.get("low")),
        remaining=remaining if isinstance(remaining, int) else None,
        prev=prev,
    )
    status["ok"] = True
    return status
