"""Firecrawl search caps and monthly credit budget for Hermes egress.

Usage is tracked in a separate SQLite file under ``data/hermes-external``; it never
touches the analytics ledger.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_USAGE_DB = Path("data/hermes-external/usage.sqlite")
DEFAULT_MONTHLY_CREDITS = 1000
DEFAULT_MAX_SEARCHES_PER_RUN = 2
DEFAULT_CREDIT_WARN_REMAINING = 100
DEFAULT_CREDITS_PER_SEARCH = 1
DEFAULT_SANITIZE_MAX_CHARS = 4000

_ENV_MONTHLY = "JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS"
_ENV_MAX_PER_RUN = "JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN"
_ENV_WARN = "JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING"
_ENV_USAGE_DB = "JARVISE_HERMES_FIRECRAWL_USAGE_DB"

_SCHEMA_KIND = "hermes_firecrawl_usage"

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

_ALERT_LOW = "low"
_ALERT_OK = "ok"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def usage_db_path() -> Path:
    raw = (os.environ.get(_ENV_USAGE_DB) or "").strip()
    if raw:
        return Path(raw)
    return _repo_root() / DEFAULT_USAGE_DB


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def monthly_credit_budget() -> int:
    return _int_env(_ENV_MONTHLY, DEFAULT_MONTHLY_CREDITS)


def max_searches_per_run() -> int:
    return _int_env(_ENV_MAX_PER_RUN, DEFAULT_MAX_SEARCHES_PER_RUN)


def credit_warn_remaining() -> int:
    return _int_env(_ENV_WARN, DEFAULT_CREDIT_WARN_REMAINING)


def _month_key(now_ms: int | None = None) -> str:
    stamp = (now_ms if now_ms is not None else int(time.time() * 1000)) / 1000.0
    return time.strftime("%Y-%m", time.gmtime(stamp))


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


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
    conn.commit()


def sanitize_untrusted_text(text: str, *, max_chars: int = DEFAULT_SANITIZE_MAX_CHARS) -> str:
    """Strip secret-like patterns and cap length before model-facing use."""
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[redacted]", cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1] + "…"
    return cleaned


def check_credit_budget(*, db_path: Path | None = None, now_ms: int | None = None) -> dict[str, Any]:
    """Return remaining credits for the current UTC month."""
    path = db_path or usage_db_path()
    budget = monthly_credit_budget()
    month = _month_key(now_ms)
    used = 0
    try:
        with _connect(path) as conn:
            _ensure_schema(conn)
            row = conn.execute(
                "SELECT credits_used FROM monthly_usage WHERE month_key = ?", (month,)
            ).fetchone()
            if row is not None:
                used = int(row["credits_used"])
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl usage unread type=%s", type(exc).__name__)
        return {
            "month": month,
            "budget": budget,
            "used": None,
            "remaining": None,
            "low": False,
            "blocked": True,
            "error": type(exc).__name__,
        }
    remaining = max(budget - used, 0)
    warn = credit_warn_remaining()
    low = remaining <= warn
    blocked = remaining <= 0
    return {
        "month": month,
        "budget": budget,
        "used": used,
        "remaining": remaining,
        "low": low,
        "blocked": blocked,
        "warn_threshold": warn,
        "error": None,
    }


def searches_allowed(
    run_key: str,
    *,
    credits: int = DEFAULT_CREDITS_PER_SEARCH,
    db_path: Path | None = None,
) -> bool:
    """True when the run is under the per-round cap and monthly budget has headroom."""
    key = (run_key or "").strip() or "default"
    cost = max(int(credits), 0)
    budget = check_credit_budget(db_path=db_path)
    remaining = budget.get("remaining")
    if budget.get("blocked") or remaining is None:
        return False
    if remaining < cost:
        return False
    cap = max_searches_per_run()
    path = db_path or usage_db_path()
    try:
        with _connect(path) as conn:
            _ensure_schema(conn)
            row = conn.execute("SELECT search_count FROM run_searches WHERE run_key = ?", (key,)).fetchone()
            count = int(row["search_count"]) if row is not None else 0
    except (OSError, sqlite3.Error):
        return False
    return count < cap


def record_search(
    run_key: str,
    *,
    credits: int = DEFAULT_CREDITS_PER_SEARCH,
    db_path: Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Account one search against the run cap and monthly budget."""
    key = (run_key or "").strip() or "default"
    cost = max(int(credits), 0)
    stamp = now_ms if now_ms is not None else int(time.time() * 1000)
    month = _month_key(stamp)
    path = db_path or usage_db_path()
    if not searches_allowed(key, credits=cost, db_path=path):
        return {"ok": False, "reason": "cap_or_budget", "run_key": key}
    try:
        with _connect(path) as conn:
            _ensure_schema(conn)
            conn.execute(
                """
                INSERT INTO monthly_usage(month_key, credits_used) VALUES (?, ?)
                ON CONFLICT(month_key) DO UPDATE SET credits_used = credits_used + excluded.credits_used
                """,
                (month, cost),
            )
            conn.execute(
                """
                INSERT INTO run_searches(run_key, search_count, updated_ms) VALUES (?, 1, ?)
                ON CONFLICT(run_key) DO UPDATE SET
                    search_count = search_count + 1,
                    updated_ms = excluded.updated_ms
                """,
                (key, stamp),
            )
            conn.commit()
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl usage write failed type=%s", type(exc).__name__)
        return {"ok": False, "reason": "write_failed", "run_key": key}
    return {"ok": True, "run_key": key, "credits": cost, **check_credit_budget(db_path=path, now_ms=stamp)}


def firecrawl_api_key_configured() -> bool:
    key = (os.environ.get("JARVISE_FIRECRAWL_API_KEY") or os.environ.get("FIRECRAWL_API_KEY") or "").strip()
    return bool(key)


def firecrawl_edge_alerted(
    *,
    low: bool,
    remaining: int | None,
    set_alert_state: Any,
    get_alert_state: Any,
) -> str | None:
    """Return ``low`` or ``ok`` when a Telegram edge alert should fire."""
    prev = (get_alert_state() or "").strip()
    if low:
        if prev == _ALERT_LOW:
            return None
        set_alert_state(_ALERT_LOW)
        return _ALERT_LOW
    if prev == _ALERT_LOW:
        set_alert_state(_ALERT_OK)
        return _ALERT_OK
    return None


def _alert_state_conn(conn: sqlite3.Connection, month: str) -> tuple[Any, Any]:
    key = f"credit_alert:{month}"

    def get_alert_state() -> str | None:
        row = conn.execute("SELECT value FROM alert_state WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_alert_state(value: str) -> None:
        conn.execute(
            "INSERT INTO alert_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()

    return get_alert_state, set_alert_state


def monitor_firecrawl_credits(*, db_path: Path | None = None) -> dict[str, Any]:
    """Credit check for the monitor job. Does not call Firecrawl HTTP."""
    if not firecrawl_api_key_configured():
        return {"ok": True, "disabled": True, "reason": "no_key"}
    path = db_path or usage_db_path()
    status = check_credit_budget(db_path=path)
    status["ok"] = True
    status["disabled"] = False
    alert: str | None = None
    try:
        with _connect(path) as conn:
            _ensure_schema(conn)
            get_alert_state, set_alert_state = _alert_state_conn(conn, str(status["month"]))
            alert = firecrawl_edge_alerted(
                low=bool(status.get("low")),
                remaining=status.get("remaining"),
                set_alert_state=set_alert_state,
                get_alert_state=get_alert_state,
            )
    except (OSError, sqlite3.Error) as exc:
        logger.warning("firecrawl alert state unread type=%s", type(exc).__name__)
    status["alert"] = alert
    return status
