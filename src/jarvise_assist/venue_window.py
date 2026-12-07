"""Main venue-window gate. Neutral: no quick_live imports.

The DB row is authoritative. Effective state is max(DB, Redis) with
``closed < freeze_new < blocked``. A missing DB row is closed. Redis with
``REDIS_URL`` unset, a failed GET, or an unknown value is ``freeze_new``.
A readable Redis with no key is closed. An unreadable DB or an unknown DB
value is ``blocked``.

Signed GET reads are never gated. Classification is from the request:
HTTP DELETE is protective; ``reduceOnly`` or ``closePosition`` true is
protective; everything else is risk-adding.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

VENUE_WINDOW_MSG = "ปิดชั่วคราว (หน้าต่าง testnet)"
REDIS_KEY = "jarvise:venue_window"
CONFIRM_PREFIX = "venue-window:"
PROBE_NAME = "quick-demo-probe"

READ_TIMEOUT_ENV = "JARVISE_VENUE_WINDOW_READ_TIMEOUT_S"
READ_TIMEOUT_DEFAULT_S = 3.0
READ_TIMEOUT_MIN_S = 0.2
READ_TIMEOUT_MAX_S = 30.0

_RANK: dict[str, int] = {"closed": 0, "freeze_new": 1, "blocked": 2}
_TRUE = frozenset({"true", "1"})


@dataclass(frozen=True)
class WindowRead:
    """One store's view. ``kind`` is ok, missing, unreadable, unknown, unset, or error."""

    kind: str
    state: str | None = None
    set_at_ms: int | None = None
    set_by: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class BlockedWrite:
    """Allow-list input for an effective ``blocked`` window. Pure data, no I/O."""

    origin: str | None = None
    venue: str | None = None
    trade_key_fp: str | None = None
    read_key_fp: str | None = None
    expected_trade_fp: str | None = None
    expected_read_fp: str | None = None
    probe: str | None = None


@dataclass(frozen=True)
class SetOutcome:
    ok: bool
    wrote: bool
    redis: str
    message: str


def read_timeout_s() -> float:
    """Redis socket timeout and SQLite busy wait. Out of range uses the default."""
    raw = (os.environ.get(READ_TIMEOUT_ENV) or "").strip()
    if not raw:
        return READ_TIMEOUT_DEFAULT_S
    try:
        value = float(raw)
    except ValueError:
        logger.warning("venue-window read timeout invalid; using default")
        return READ_TIMEOUT_DEFAULT_S
    if value < READ_TIMEOUT_MIN_S or value > READ_TIMEOUT_MAX_S:
        logger.warning("venue-window read timeout out of range; using default")
        return READ_TIMEOUT_DEFAULT_S
    return value


def db_path() -> Path:
    raw = (os.environ.get("JARVISE_DB") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[2] / "data" / "analytics" / "jarvise.db"


def db_contribution(view: WindowRead) -> str:
    if view.kind == "missing":
        return "closed"
    if view.kind == "ok" and view.state in _RANK:
        return str(view.state)
    return "blocked"


def redis_contribution(view: WindowRead) -> str:
    if view.kind == "missing":
        return "closed"
    if view.kind == "ok" and view.state in _RANK:
        return str(view.state)
    return "freeze_new"


def combine_states(db_state: str, redis_state: str) -> str:
    if _RANK[db_state] >= _RANK[redis_state]:
        return db_state
    return redis_state


def _redis_client(url: str) -> Any:
    import redis

    timeout = read_timeout_s()
    return redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=timeout,
        socket_timeout=timeout,
    )


def read_redis_mirror() -> WindowRead:
    """Redis side of the window. Never logs the URL or the stored value's secrets."""
    url = (os.environ.get("REDIS_URL") or "").strip()
    if not url:
        return WindowRead(kind="unset")
    try:
        raw = _redis_client(url).get(REDIS_KEY)
    except Exception as exc:  # noqa: BLE001 — fail toward freeze_new
        logger.warning("venue-window redis read failed: %s", type(exc).__name__)
        return WindowRead(kind="error")
    if raw is None:
        return WindowRead(kind="missing")
    state = str(raw).strip()
    if state not in _RANK:
        return WindowRead(kind="unknown")
    return WindowRead(kind="ok", state=state)


def read_db_window() -> WindowRead:
    """DB side. A missing file or a missing table is a missing row (closed)."""
    path = db_path()
    if not path.is_file():
        return WindowRead(kind="missing")
    timeout = read_timeout_s()
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    except sqlite3.Error as exc:
        logger.warning("venue-window db open failed: %s", type(exc).__name__)
        return WindowRead(kind="unreadable")
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        try:
            row = conn.execute(
                "SELECT state, set_at_ms, set_by, reason FROM assist_venue_window WHERE id = 1"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return WindowRead(kind="missing")
            logger.warning("venue-window db read failed: %s", type(exc).__name__)
            return WindowRead(kind="unreadable")
        except sqlite3.Error as exc:
            logger.warning("venue-window db read failed: %s", type(exc).__name__)
            return WindowRead(kind="unreadable")
    finally:
        conn.close()
    if row is None:
        return WindowRead(kind="missing")
    state = str(row[0] or "")
    if state not in _RANK:
        return WindowRead(kind="unknown", state=state or None)
    set_at = int(row[1]) if row[1] is not None else None
    set_by = str(row[2]) if row[2] is not None else None
    reason = str(row[3]) if row[3] is not None else None
    return WindowRead(kind="ok", state=state, set_at_ms=set_at, set_by=set_by, reason=reason)


def effective_window_state() -> str:
    return combine_states(db_contribution(read_db_window()), redis_contribution(read_redis_mirror()))


def _flag_true(value: object) -> bool:
    if value is True:
        return True
    if isinstance(value, str) and value.strip().lower() in _TRUE:
        return True
    return False


def classify_signed_write(method: str, params: Mapping[str, Any] | None = None) -> str | None:
    """``None`` for a signed read (not gated). Otherwise ``protective`` or ``risk_adding``."""
    verb = method.upper()
    if verb in {"GET", "HEAD"}:
        return None
    if verb == "DELETE":
        return "protective"
    data = params or {}
    if _flag_true(data.get("reduceOnly")) or _flag_true(data.get("closePosition")):
        return "protective"
    return "risk_adding"


def probe_allow() -> BlockedWrite:
    """Stub for the future ``quick-demo-probe`` CLI. Nothing calls this from a transport."""
    return BlockedWrite(probe=PROBE_NAME)


def blocked_write_allowed(write: BlockedWrite) -> bool:
    """True only for the blocked-window allow-list. No I/O and no env reads."""
    if write.probe == PROBE_NAME:
        return True
    if write.origin != "quick" or write.venue != "demo":
        return False
    trade = write.trade_key_fp or ""
    read = write.read_key_fp or ""
    expected_trade = write.expected_trade_fp or ""
    expected_read = write.expected_read_fp or ""
    if not trade or not read or not expected_trade or not expected_read:
        return False
    return trade == expected_trade and read == expected_read


def gate_signed_write(
    method: str,
    params: Mapping[str, Any] | None = None,
    *,
    allow: BlockedWrite | None = None,
) -> str | None:
    """None when the signed call may proceed. Otherwise the Thai refusal.

    ``allow`` is the blocked-window allow-list. The shared futures client does
    not pass one: Quick has no signed transport on this client yet.
    """
    kind = classify_signed_write(method, params)
    if kind is None:
        return None
    state = effective_window_state()
    if state == "closed":
        return None
    if state == "freeze_new" and kind == "protective":
        return None
    if state == "blocked" and allow is not None and blocked_write_allowed(allow):
        return None
    return VENUE_WINDOW_MSG


def acting_venue() -> str:
    """Venue of the Main trade client. ``testnet`` is demo; live and off are live."""
    raw = (os.environ.get("JARVISE_ASSIST_EXECUTE") or "off").strip().lower()
    if raw == "testnet":
        return "demo"
    return "live"


def credential_era(conn: sqlite3.Connection, venue: str) -> int:
    """Read-only era for ``venue``. No row or a missing table is 0. No quick_live import."""
    try:
        row = conn.execute(
            "SELECT credential_era FROM assist_quick_account WHERE venue = ?",
            (venue,),
        ).fetchone()
    except sqlite3.OperationalError:
        return 0
    if row is None:
        return 0
    return int(row[0])


def watch_row_id(symbol: str, position_side: str) -> str:
    return f"{symbol.upper()}|{position_side.upper()}"


def tag_main_row(conn: sqlite3.Connection, *, kind: str, row_id: str, now_ms: int) -> None:
    """Stamp a new Main row once. An existing tag is left as it was at creation."""
    existing = conn.execute(
        "SELECT 1 FROM assist_main_venue_tag WHERE row_kind = ? AND row_id = ?",
        (kind, row_id),
    ).fetchone()
    if existing is not None:
        return
    venue = acting_venue()
    era = credential_era(conn, venue)
    conn.execute(
        """
        INSERT INTO assist_main_venue_tag (row_kind, row_id, venue, credential_era, created_at_ms)
        VALUES (?, ?, ?, ?, ?)
        """,
        (kind, row_id, venue, era, int(now_ms)),
    )


def row_in_scope(conn: sqlite3.Connection, *, kind: str, row_id: str) -> bool:
    """Whether recovery or watch cleanup may act on this row.

    Untagged rows stay on today's path (both live and testnet) so a closed
    window does not change Main. A tag must match the acting venue and that
    venue's current credential era; anything else is skipped.
    """
    try:
        row = conn.execute(
            "SELECT venue, credential_era FROM assist_main_venue_tag WHERE row_kind = ? AND row_id = ?",
            (kind, row_id),
        ).fetchone()
    except sqlite3.OperationalError:
        return True
    if row is None:
        return True
    venue = acting_venue()
    return str(row[0]) == venue and int(row[1]) == credential_era(conn, venue)


def write_redis_mirror(state: str) -> tuple[bool, str]:
    """One SET. No retry. ``(False, unset|failed)`` when the mirror was not written."""
    if state not in _RANK:
        return False, "failed"
    url = (os.environ.get("REDIS_URL") or "").strip()
    if not url:
        return False, "unset"
    try:
        _redis_client(url).set(REDIS_KEY, state)
    except Exception as exc:  # noqa: BLE001
        logger.warning("venue-window redis write failed: %s", type(exc).__name__)
        return False, "failed"
    return True, "ok"


def set_window_state(
    conn: sqlite3.Connection,
    *,
    state: str,
    confirm: str,
    reason: str,
    now_ms: int,
    set_by: str = "cli",
) -> SetOutcome:
    """Write the DB row and audit row in one transaction, then the Redis mirror once."""
    from jarvise_ingest.db import transaction

    if state not in _RANK:
        return SetOutcome(False, False, "skipped", "unknown state")
    if confirm != f"{CONFIRM_PREFIX}{state}":
        return SetOutcome(False, False, "skipped", "confirm refused")
    text = reason.strip()
    if not text:
        return SetOutcome(False, False, "skipped", "reason required")
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO assist_venue_window (id, state, set_at_ms, set_by, reason)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                state = excluded.state,
                set_at_ms = excluded.set_at_ms,
                set_by = excluded.set_by,
                reason = excluded.reason
            """,
            (state, int(now_ms), set_by, text),
        )
        conn.execute(
            """
            INSERT INTO assist_venue_window_audit (state, set_at_ms, set_by, reason)
            VALUES (?, ?, ?, ?)
            """,
            (state, int(now_ms), set_by, text),
        )
    wrote, redis_kind = write_redis_mirror(state)
    if wrote:
        return SetOutcome(True, True, "ok", "set")
    return SetOutcome(False, True, redis_kind, "redis write failed")


def format_show(db: WindowRead, redis: WindowRead) -> str:
    """Read-only lines. No env values and no Redis error text."""
    db_label = db.state if db.kind == "ok" and db.state else db_contribution(db)
    if db.kind == "unreadable":
        db_label = "unreadable"
    elif db.kind == "unknown":
        db_label = "unknown"
    redis_label = {
        "ok": redis.state or "unknown",
        "missing": "missing",
        "unset": "unset",
        "error": "unreadable",
        "unknown": "unknown",
        "unreadable": "unreadable",
    }.get(redis.kind, "unreadable")
    effective = combine_states(db_contribution(db), redis_contribution(redis))
    lines = [
        f"db: {db_label}",
        f"redis: {redis_label}",
        f"effective: {effective}",
    ]
    if db.kind == "ok":
        lines.append(f"set_at_ms: {db.set_at_ms}")
        lines.append(f"set_by: {db.set_by}")
        lines.append(f"reason: {db.reason}")
    return "\n".join(lines)


def show_window() -> str:
    return format_show(read_db_window(), read_redis_mirror())
