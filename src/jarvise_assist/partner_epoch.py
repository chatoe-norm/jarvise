"""Epoch floor and partner-reset settings. No ledger writes.

Readers call ``event_floor_rowid`` / ``epoch_start_ms``. Both tolerate a missing
or empty ``partner_epoch`` table so a partial deploy does not crash them.
Do not import ``partner_store`` from this module.
"""

from __future__ import annotations

import os
import re
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from jarvise_assist.partner_owner_settings import bounded_int_env

# Character class of ``partner_admin._NAME_RE``. Length is a separate setting.
RETIRE_NAME_CHARSET = re.compile(r"^[A-Za-z0-9_.\-\u0E00-\u0E7F]+$")

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})

NAV_SEED_ENV = "JARVISE_PARTNER_RESET_NAV_SEED"
TOLERANCE_ENV = "JARVISE_PARTNER_RESET_TOLERANCE_USDT"
BACKUP_MAX_AGE_ENV = "JARVISE_PARTNER_RESET_BACKUP_MAX_AGE_MIN"
MIN_INTERVAL_ENV = "JARVISE_PARTNER_RESET_MIN_INTERVAL_HOURS"
REQUIRE_FLAT_ENV = "JARVISE_PARTNER_RESET_REQUIRE_FLAT"
RESTART_JOIN_ENV = "JARVISE_PARTNER_RESET_RESTART_JOIN_CLOCK"
ALLOW_NO_KYC_ENV = "JARVISE_PARTNER_RESET_ALLOW_NO_KYC"
BACKUP_DIR_ENV = "JARVISE_PARTNER_RESET_BACKUP_DIR"
REASON_MIN_ENV = "JARVISE_PARTNER_RESET_REASON_MIN_CHARS"
RETIRE_SUFFIX_ENV = "JARVISE_PARTNER_RETIRE_NAME_SUFFIX"
RETIRE_MAX_LEN_ENV = "JARVISE_PARTNER_RETIRE_NAME_MAX_LEN"

_NAV_DEFAULT = Decimal("1.00")
_NAV_LO = Decimal("0.01")
_NAV_HI = Decimal("100")
_TOL_DEFAULT = Decimal("1.00")
_TOL_LO = Decimal("0")
_TOL_HI = Decimal("50")
_SUFFIX_DEFAULT = "-closed"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _cell(row: sqlite3.Row | tuple[Any, ...], index: int) -> Any:
    return row[index]


def _rowid_of_event(conn: sqlite3.Connection, event_id: str) -> int | None:
    try:
        row = conn.execute(
            "SELECT rowid FROM partner_event WHERE id = ? -- partner-event: all-history",
            (event_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return int(_cell(row, 0))


def _resolve_floor(conn: sqlite3.Connection, event_id: Any, stored_rowid: int) -> int:
    """Current rowid of ``event_id`` when that id is stored, else the stored rowid."""
    if event_id is not None and str(event_id) != "":
        found = _rowid_of_event(conn, str(event_id))
        if found is not None:
            return found
    return int(stored_rowid)


def _latest_cut(conn: sqlite3.Connection) -> tuple[Any, int, int] | None:
    """Latest epoch as ``(event id or None, stored rowid, restart flag)``."""
    if not _table_exists(conn, "partner_epoch"):
        return None
    try:
        row = conn.execute(
            """
            SELECT cutover_event_id, cutover_event_rowid, restart_join_clock
            FROM partner_epoch
            ORDER BY epoch_id DESC
            LIMIT 1
            """
        ).fetchone()
    except sqlite3.OperationalError:
        try:
            row = conn.execute(
                """
                SELECT cutover_event_rowid, restart_join_clock
                FROM partner_epoch
                ORDER BY epoch_id DESC
                LIMIT 1
                """
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        return None, int(_cell(row, 0)), int(_cell(row, 1))
    if row is None:
        return None
    return _cell(row, 0), int(_cell(row, 1)), int(_cell(row, 2))


def event_floor_rowid(conn: sqlite3.Connection) -> int:
    """Rowid of the latest epoch's cutover event, or 0 when there is no epoch.

    When ``cutover_event_id`` is stored, the floor is that event's current rowid
    so a VACUUM that renumbers implicit rowids still lands on the same event.
    A missing id, or an id that no longer resolves, uses ``cutover_event_rowid``.
    """
    cut = _latest_cut(conn)
    if cut is None:
        return 0
    return _resolve_floor(conn, cut[0], cut[1])


def epoch_start_ms(conn: sqlite3.Connection) -> int | None:
    """Latest epoch's ``cutover_at_ms``, or None when there is no epoch."""
    if not _table_exists(conn, "partner_epoch"):
        return None
    try:
        row = conn.execute(
            """
            SELECT cutover_at_ms
            FROM partner_epoch
            ORDER BY epoch_id DESC
            LIMIT 1
            """
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return int(_cell(row, 0))


def latest_epoch_id(conn: sqlite3.Connection) -> int | None:
    """Latest ``partner_epoch.epoch_id``, or None when there is no epoch.

    None is an identity. A stored command captures it before any external read
    and requires the same value inside the write. The first reset changes None
    to an id, and a later reset changes the id.
    """
    if not _table_exists(conn, "partner_epoch"):
        return None
    try:
        row = conn.execute(
            """
            SELECT epoch_id
            FROM partner_epoch
            ORDER BY epoch_id DESC
            LIMIT 1
            """
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return int(_cell(row, 0))


def join_event_floor(conn: sqlite3.Connection) -> int | None:
    """Rowid floor for join-date reads when the epoch restarts the close clock.

    None keeps the all-history SQL (no epoch, or ``restart_join_clock`` is off).
    The rowid is resolved the same way as ``event_floor_rowid``.
    """
    cut = _latest_cut(conn)
    if cut is None or int(cut[2]) != 1:
        return None
    return _resolve_floor(conn, cut[0], cut[1])


_ID_SQL = {
    "seed_event_id": ("SELECT seed_event_id FROM partner_epoch_partner WHERE seed_event_id IS NOT NULL"),
    "retire_event_id": (
        "SELECT retire_event_id FROM partner_epoch_partner WHERE retire_event_id IS NOT NULL"
    ),
}


def _id_set(conn: sqlite3.Connection, column: str) -> set[str]:
    sql = _ID_SQL.get(column)
    if sql is None or not _table_exists(conn, "partner_epoch_partner"):
        return set()
    try:
        rows = conn.execute(sql).fetchall()
    except sqlite3.OperationalError:
        return set()
    return {str(_cell(row, 0)) for row in rows}


def seed_event_ids(conn: sqlite3.Connection) -> set[str]:
    """Event ids of epoch seed deposits. Empty when the table or column is absent."""
    return _id_set(conn, "seed_event_id")


def retire_event_ids(conn: sqlite3.Connection) -> set[str]:
    """Event ids of epoch retire closes. Empty when the table or column is absent."""
    return _id_set(conn, "retire_event_id")


def transfer_before_epoch(conn: sqlite3.Connection, t_ms: int) -> bool:
    """True when ``t_ms`` is strictly before the active cutover."""
    start = epoch_start_ms(conn)
    if start is None:
        return False
    return int(t_ms) < int(start)


def command_before_cutover(conn: sqlite3.Connection, created_ms: int) -> bool:
    """True when a stored command was created strictly before the latest cutover.

    No epoch is False, so a caller that always checks this stays on the
    pre-epoch path. A command created at the cutover millisecond is not stale.
    """
    start = epoch_start_ms(conn)
    if start is None:
        return False
    return int(created_ms) < int(start)


def bounded_decimal_env(name: str, *, default: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    """Decimal env setting: unset/invalid -> ``default``; else clamped to ``[lo, hi]``."""
    if not lo <= default <= hi:
        raise ValueError("default outside bounds")
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return default
    if not value.is_finite():
        return default
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value


def bounded_bool_env(name: str, *, default: bool) -> bool:
    """Bool env setting: unset/invalid -> ``default``. Accepts 1/0, true/false, yes/no, on/off."""
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


class NavSeedError(ValueError):
    """``JARVISE_PARTNER_RESET_NAV_SEED`` is unparsable or outside 0.01–100.

    This setting is not clamped. A typo must not change every partner's units.
    """


def nav_seed() -> Decimal:
    """NAV used to turn a seed amount into units. Unset uses 1.00.

    An unparsable value, a non-finite value, or a value outside 0.01–100 raises
    ``NavSeedError``. Other reset settings still clamp.
    """
    raw = (os.environ.get(NAV_SEED_ENV) or "").strip()
    if not raw:
        return _NAV_DEFAULT
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise NavSeedError(NAV_SEED_ENV) from exc
    if not value.is_finite() or value < _NAV_LO or value > _NAV_HI:
        raise NavSeedError(NAV_SEED_ENV)
    return value


def tolerance_usdt() -> Decimal:
    return bounded_decimal_env(TOLERANCE_ENV, default=_TOL_DEFAULT, lo=_TOL_LO, hi=_TOL_HI)


def backup_max_age_min() -> int:
    return bounded_int_env(BACKUP_MAX_AGE_ENV, default=30, lo=1, hi=1440)


def min_interval_hours() -> int:
    return bounded_int_env(MIN_INTERVAL_ENV, default=24, lo=1, hi=720)


def require_flat() -> bool:
    return bounded_bool_env(REQUIRE_FLAT_ENV, default=True)


def restart_join_clock() -> bool:
    return bounded_bool_env(RESTART_JOIN_ENV, default=True)


def allow_no_kyc_default() -> bool:
    return bounded_bool_env(ALLOW_NO_KYC_ENV, default=False)


def reason_min_chars() -> int:
    return bounded_int_env(REASON_MIN_ENV, default=10, lo=1, hi=200)


def retire_name_max_len() -> int:
    return bounded_int_env(RETIRE_MAX_LEN_ENV, default=24, lo=8, hi=64)


def retire_name_suffix() -> str:
    """Suffix for a retired partner name. Invalid values fall back to ``-closed``."""
    raw = (os.environ.get(RETIRE_SUFFIX_ENV) or "").strip()
    if not raw:
        return _SUFFIX_DEFAULT
    if RETIRE_NAME_CHARSET.fullmatch(raw) and 1 <= len(raw) <= 32:
        return raw
    return _SUFFIX_DEFAULT


def backup_dir_for(db_path: Path) -> Path:
    """Backup directory. An absolute env path wins; otherwise ``<db dir>/backups``."""
    raw = (os.environ.get(BACKUP_DIR_ENV) or "").strip()
    if raw:
        path = Path(raw)
        if path.is_absolute():
            return path
    return (db_path.parent / "backups").resolve()


def settings_snapshot(*, allow_no_kyc: bool) -> dict[str, object]:
    """Values used for one reset. Read at call time. ``allow_no_kyc`` is the effective flag."""
    return {
        "nav_seed": format(nav_seed(), "f"),
        "tolerance_usdt": format(tolerance_usdt(), "f"),
        "backup_max_age_min": backup_max_age_min(),
        "min_interval_hours": min_interval_hours(),
        "require_flat": require_flat(),
        "restart_join_clock": restart_join_clock(),
        "allow_no_kyc": bool(allow_no_kyc),
        "reason_min_chars": reason_min_chars(),
        "retire_suffix": retire_name_suffix(),
        "retire_name_max_len": retire_name_max_len(),
    }
