"""Main venue-window gate. Neutral: no quick_live imports.

The DB row is authoritative. Effective state is max(DB, Redis) with
``closed < freeze_new < blocked``. A present window table with no row is
closed. A missing DB file or a missing window table is blocked, the same
as an unreadable DB or an unknown DB value. Redis with ``REDIS_URL`` unset,
a failed GET, or an unknown value is ``freeze_new``. A readable Redis with
no key is closed.

Signed GET reads are never gated. A write is protective only on a futures
cancel (DELETE of order, algoOrder, batchOrders, or allOpenOrders) or a
POST to a futures order or algoOrder endpoint whose ``reduceOnly`` or
``closePosition`` is bool True or the exact string ``true``. A
batchOrders POST is protective only when every member is. Anything else,
including leverage, margin, position mode, spot, and unknown paths, is
risk-adding.
"""

from __future__ import annotations

import json
import logging
import math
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
_FUTURES_ORDER_POST = frozenset({"/fapi/v1/order", "/fapi/v1/algoOrder"})
_FUTURES_BATCH_POST = "/fapi/v1/batchOrders"
_FUTURES_CANCEL_DELETE = frozenset(
    {
        "/fapi/v1/order",
        "/fapi/v1/algoOrder",
        "/fapi/v1/batchOrders",
        "/fapi/v1/allOpenOrders",
    }
)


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
    if not math.isfinite(value) or value < READ_TIMEOUT_MIN_S or value > READ_TIMEOUT_MAX_S:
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
    """DB side.

    No row in a present table is missing (closed). A missing file, a missing
    table, or any read error is unreadable (blocked). The error text is not logged.
    """
    try:
        return _read_db_window()
    except Exception as exc:  # noqa: BLE001 — fail closed; never escape the signed-write path
        logger.warning("venue-window db read failed: %s", type(exc).__name__)
        return WindowRead(kind="unreadable")


def _read_db_window() -> WindowRead:
    path = db_path()
    if not path.is_file():
        return WindowRead(kind="unreadable")
    timeout = read_timeout_s()
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        row = conn.execute(
            "SELECT state, set_at_ms, set_by, reason FROM assist_venue_window WHERE id = 1"
        ).fetchone()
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
    """Bool True, or the exact Binance string ``true``. ``True``, `` true ``, and ``1`` are not."""
    if value is True:
        return True
    return value == "true"


def _request_path(path: str) -> str:
    raw = path.split("?", 1)[0].strip()
    if not raw.startswith("/"):
        raw = f"/{raw}" if raw else "/"
    if len(raw) > 1:
        raw = raw.rstrip("/")
    return raw


def _order_protective(params: Mapping[str, Any]) -> bool:
    return _flag_true(params.get("reduceOnly")) or _flag_true(params.get("closePosition"))


def _batch_members(params: Mapping[str, Any]) -> list[Any] | None:
    """Parsed batchOrders list, or None when the batch is missing or malformed."""
    raw = params.get("batchOrders")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
    elif isinstance(raw, list):
        parsed = raw
    else:
        return None
    if not isinstance(parsed, list) or not parsed:
        return None
    return parsed


def _batch_protective(params: Mapping[str, Any]) -> bool:
    """True only when every member is a protective order. An outer flag is ignored."""
    members = _batch_members(params)
    if members is None:
        return False
    for item in members:
        if not isinstance(item, Mapping) or not _order_protective(item):
            return False
    return True


def classify_signed_write(
    method: str,
    path: str,
    params: Mapping[str, Any] | None = None,
) -> str | None:
    """``None`` for a signed read (not gated). Otherwise ``protective`` or ``risk_adding``.

    Protection is decided from the futures endpoint, not from a flag on an
    unrelated call. Leverage, margin, position mode, spot, and unknown paths
    are risk-adding even when they carry ``reduceOnly`` or ``closePosition``.
    """
    verb = method.upper()
    if verb in {"GET", "HEAD"}:
        return None
    endpoint = _request_path(path)
    data = params or {}
    if verb == "DELETE":
        if endpoint in _FUTURES_CANCEL_DELETE:
            return "protective"
        return "risk_adding"
    if verb == "POST" and endpoint == _FUTURES_BATCH_POST:
        if _batch_protective(data):
            return "protective"
        return "risk_adding"
    if verb == "POST" and endpoint in _FUTURES_ORDER_POST and _order_protective(data):
        return "protective"
    return "risk_adding"


def probe_allow() -> BlockedWrite:
    """Allow-list token for the owner-run demo probe.

    The blocked window accepts this token without a venue check. The probe
    command itself refuses every host other than the demo base URL.
    """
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
    path: str,
    params: Mapping[str, Any] | None = None,
    *,
    allow: BlockedWrite | None = None,
) -> str | None:
    """None when the signed call may proceed. Otherwise the Thai refusal.

    ``allow`` is the blocked-window allow-list. ``BinanceTradeClient`` does not
    pass one. The Quick transport passes its own allow.
    """
    kind = classify_signed_write(method, path, params)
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
    """Read-only era for ``venue``. No row is 0. A read error propagates.

    Callers that decide recovery scope must treat a raised error as out of
    scope. This function does not turn a failure into era 0.
    """
    row = conn.execute(
        "SELECT credential_era FROM assist_quick_account WHERE venue = ?",
        (venue,),
    ).fetchone()
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def watch_row_id(symbol: str, position_side: str) -> str:
    return f"{symbol.upper()}|{position_side.upper()}"


def _insert_main_tag(
    conn: sqlite3.Connection,
    *,
    kind: str,
    row_id: str,
    now_ms: int,
    ignore: bool,
) -> None:
    venue = acting_venue()
    era = credential_era(conn, venue)
    sql = (
        """
        INSERT OR IGNORE INTO assist_main_venue_tag (
            row_kind, row_id, venue, credential_era, created_at_ms
        ) VALUES (?, ?, ?, ?, ?)
        """
        if ignore
        else """
        INSERT INTO assist_main_venue_tag (
            row_kind, row_id, venue, credential_era, created_at_ms
        ) VALUES (?, ?, ?, ?, ?)
        """
    )
    conn.execute(sql, (kind, row_id, venue, era, int(now_ms)))


def tag_main_row(conn: sqlite3.Connection, *, kind: str, row_id: str, now_ms: int) -> None:
    """Stamp a new Main row once. An existing tag is left as it was at creation."""
    existing = conn.execute(
        "SELECT 1 FROM assist_main_venue_tag WHERE row_kind = ? AND row_id = ?",
        (kind, row_id),
    ).fetchone()
    if existing is not None:
        return
    _insert_main_tag(conn, kind=kind, row_id=row_id, now_ms=now_ms, ignore=True)


def restamp_main_row(conn: sqlite3.Connection, *, kind: str, row_id: str, now_ms: int) -> None:
    """Replace the tag for a new generation. The caller owns the transaction."""
    conn.execute(
        "DELETE FROM assist_main_venue_tag WHERE row_kind = ? AND row_id = ?",
        (kind, row_id),
    )
    _insert_main_tag(conn, kind=kind, row_id=row_id, now_ms=now_ms, ignore=False)


def row_in_scope(conn: sqlite3.Connection, *, kind: str, row_id: str) -> bool:
    """Whether recovery or watch cleanup may act on this row.

    An untagged row is legacy live: in scope only while the acting venue is
    live, with no era check. A tag must match the acting venue and that
    venue's current credential era. A tag-table or era read error is out of
    scope (the class name is logged, nothing else).
    """
    try:
        row = conn.execute(
            "SELECT venue, credential_era FROM assist_main_venue_tag WHERE row_kind = ? AND row_id = ?",
            (kind, row_id),
        ).fetchone()
    except Exception as exc:  # noqa: BLE001 — missing table or a broken read refuses the row
        logger.warning("venue-window tag read failed: %s", type(exc).__name__)
        return False
    if row is None:
        return acting_venue() == "live"
    venue = acting_venue()
    if str(row[0]) != venue:
        return False
    try:
        era = credential_era(conn, venue)
        stamped = int(row[1])
    except Exception as exc:  # noqa: BLE001 — never treat a failed era read as era 0
        logger.warning("venue-window era read failed: %s", type(exc).__name__)
        return False
    return stamped == era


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


def window_set_rejection(state: str, confirm: str, reason: str) -> str | None:
    """Why ``set`` must not open the database, or None when the arguments are valid."""
    if state not in _RANK:
        return "unknown state"
    if confirm != f"{CONFIRM_PREFIX}{state}":
        return "confirm refused"
    if not reason.strip():
        return "reason required"
    return None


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

    rejection = window_set_rejection(state, confirm, reason)
    if rejection is not None:
        return SetOutcome(False, False, "skipped", rejection)
    text = reason.strip()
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


def window_labels(db: WindowRead, redis: WindowRead) -> tuple[str, str, str]:
    """DB label, Redis label, and effective state. Shared by show and set."""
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
    return str(db_label), redis_label, effective


def format_show(db: WindowRead, redis: WindowRead) -> str:
    """Read-only lines. No env values and no Redis error text."""
    db_label, redis_label, effective = window_labels(db, redis)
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
