"""Firecrawl credit budget for the Hermes proxy.

Usage lives in ``data/hermes-external/usage.sqlite``. It never touches the
analytics ledger. The proxy reserves a credit in one ``BEGIN IMMEDIATE``
transaction before it calls Firecrawl, and voids that reservation when the
upstream call fails before billing.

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
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_USAGE_DB = Path("data/hermes-external/usage.sqlite")
DEFAULT_MONTHLY_CREDITS = 1000
DEFAULT_MAX_SEARCHES_PER_RUN = 2
DEFAULT_CREDIT_WARN_REMAINING = 100
DEFAULT_CREDITS_PER_SEARCH = 1
DEFAULT_CREDITS_PER_SCRAPE = 1
DEFAULT_SANITIZE_MAX_CHARS = 4000

_ENV_MONTHLY = "JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS"
_ENV_MAX_PER_RUN = "JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN"
_ENV_WARN = "JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING"
_ENV_CREDITS_SEARCH = "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH"
_ENV_CREDITS_SCRAPE = "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE"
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


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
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
    credits: int = DEFAULT_CREDITS_PER_SEARCH,
    db_path: Path | None = None,
    now_ms: int | None = None,
) -> bool:
    """Read-only preview. The proxy gates on ``reserve_usage``, not this."""
    settings = load_credit_settings()
    if settings.error is not None or settings.monthly <= 0:
        return False
    cost = int(credits)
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


def reserve_usage(
    run_key: str | None,
    *,
    credits: int,
    db_path: Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Check the month of ``now_ms`` and insert one reservation in one transaction."""
    settings = load_credit_settings()
    if settings.error is not None:
        return {"ok": False, "reason": settings.error, "setting": settings.error_setting}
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
    try:
        conn = _connect(path)
    except OSError as exc:
        logger.warning("firecrawl usage open failed type=%s", type(exc).__name__)
        return {"ok": False, "reason": "write_failed"}
    try:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT credits_used FROM monthly_usage WHERE month_key = ?", (month,)).fetchone()
        used = int(row["credits_used"]) if row is not None else 0
        if used + cost > settings.monthly:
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
    credits: int = DEFAULT_CREDITS_PER_SEARCH,
    db_path: Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Reserve and bill one search. Direct callers have no upstream call to void."""
    path = db_path or usage_db_path()
    reserved = reserve_usage(run_key, credits=credits, db_path=path, now_ms=now_ms)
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
