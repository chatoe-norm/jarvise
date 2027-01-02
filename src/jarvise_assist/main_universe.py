"""Active Main assist symbols from the paper universe, with a short cache."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_ingest.db import universe_as_of

logger = logging.getLogger(__name__)

_CACHE_TTL_MS = 5_000
_STATUS_OK = "ok"
_STATUS_EMPTY = "empty"
_STATUS_FAILED = "failed"
_cache: dict[str, tuple[int, tuple[str, ...], str]] = {}

MSG_UNIVERSE_UNAVAILABLE = "อ่านรายชื่อเหรียญไม่ได้ ลองใหม่"


def main_universe_id() -> str:
    """Same universe name as ``jarvise universe show`` and jobs."""
    raw = (os.environ.get("JARVISE_PAPER_UNIVERSE") or "paper_core").strip()
    return raw or "paper_core"


def clear_main_assist_symbols_cache() -> None:
    _cache.clear()


def _db_cache_key(conn: Any) -> str:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:  # noqa: BLE001
        db_key = f"id:{id(conn)}"
    else:
        db_key = f"id:{id(conn)}"
        for row in rows:
            name = row[1] if not isinstance(row, sqlite3.Row) else row["name"]
            path = row[2] if not isinstance(row, sqlite3.Row) else row["file"]
            if str(name) == "main":
                db_key = str(path) if path else f"id:{id(conn)}"
                break
    return f"{db_key}|{main_universe_id()}"


def _unique(symbols: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in symbols:
        sym = str(raw).upper().strip()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        out.append(sym)
    return tuple(out)


def _load_main_universe(
    conn: Any, *, now_ms: int | None = None, fresh: bool = False
) -> tuple[tuple[str, ...], str]:
    """Return ``(symbols, status)``. Status is ``ok``, ``empty``, or ``failed``."""
    stamp = int(time.time() * 1000) if now_ms is None else int(now_ms)
    key = _db_cache_key(conn)
    cached = _cache.get(key)
    wall = int(time.time() * 1000)
    if not fresh and cached is not None and wall - cached[0] < _CACHE_TTL_MS:
        return cached[1], cached[2]
    try:
        rows = universe_as_of(conn, main_universe_id(), stamp)
    except Exception as exc:  # noqa: BLE001
        logger.warning("main assist universe unavailable: read failed (%s)", type(exc).__name__)
        _cache[key] = (wall, (), _STATUS_FAILED)
        return (), _STATUS_FAILED
    symbols = tuple(str(sym).upper() for sym in rows if str(sym).strip())
    if not symbols:
        logger.warning("main assist universe unavailable: empty active list")
        _cache[key] = (wall, (), _STATUS_EMPTY)
        return (), _STATUS_EMPTY
    _cache[key] = (wall, symbols, _STATUS_OK)
    return symbols, _STATUS_OK


def main_assist_symbols(conn: Any, *, now_ms: int | None = None, fresh: bool = False) -> tuple[str, ...]:
    """Active Main universe symbols. Empty when the list cannot be read or is empty."""
    symbols, status = _load_main_universe(conn, now_ms=now_ms, fresh=fresh)
    if status != _STATUS_OK:
        return ()
    return symbols


def main_universe_read_ok(conn: Any, *, now_ms: int | None = None, fresh: bool = False) -> bool:
    """True only when the active universe was read successfully and was non-empty."""
    _symbols, status = _load_main_universe(conn, now_ms=now_ms, fresh=fresh)
    return status == _STATUS_OK


def main_universe_unavailable(conn: Any, *, now_ms: int | None = None, fresh: bool = False) -> bool:
    """True when the universe read failed or the active list is empty."""
    return not main_universe_read_ok(conn, now_ms=now_ms, fresh=fresh)


def main_universe_read_failed(conn: Any, *, now_ms: int | None = None, fresh: bool = False) -> bool:
    """True when the universe query raised. Empty lists are unavailable, not this flag."""
    _symbols, status = _load_main_universe(conn, now_ms=now_ms, fresh=fresh)
    return status == _STATUS_FAILED


def is_main_assist_symbol(conn: Any, symbol: str, *, now_ms: int | None = None, fresh: bool = False) -> bool:
    return str(symbol).upper() in main_assist_symbols(conn, now_ms=now_ms, fresh=fresh)


def _open_watch_row(conn: Any, symbol: str, position_side: str) -> dict[str, Any] | None:
    from jarvise_assist.store import get_watch_position

    row = get_watch_position(conn, str(symbol).upper(), position_side)
    if row is None or row.get("closed_at_ms") is not None:
        return None
    return row


def covers_main_watch(
    conn: Any,
    symbol: str,
    position_side: str,
    *,
    now_ms: int | None = None,
) -> bool:
    """True for an active Main coin, or an open Main watch row after delist.

    Unavailable universe does not invent membership. An open ``in_universe=1``
    row stays covered. An open ``in_universe=0`` row stays outside. No row
    while unavailable is unknown, not covered.
    """
    if is_main_assist_symbol(conn, symbol, now_ms=now_ms):
        return True
    row = _open_watch_row(conn, symbol, position_side)
    if row is not None and int(row.get("in_universe") or 0) == 1:
        return True
    return False


def main_watch_unknown(
    conn: Any,
    symbol: str,
    position_side: str,
    *,
    now_ms: int | None = None,
) -> bool:
    """True when the universe is unavailable and this position has no open watch row."""
    if not main_universe_unavailable(conn, now_ms=now_ms):
        return False
    return _open_watch_row(conn, symbol, position_side) is None


def counts_toward_main_cap(
    conn: Any,
    symbol: str,
    position_side: str,
    *,
    now_ms: int | None = None,
) -> bool:
    """Covered Main positions and unknown positions both occupy the 2-open cap."""
    return covers_main_watch(conn, symbol, position_side, now_ms=now_ms) or main_watch_unknown(
        conn, symbol, position_side, now_ms=now_ms
    )


def open_watch_keys(conn: Any, *, in_universe: int) -> frozenset[tuple[str, str]]:
    """Open watch ``(symbol, position_side)`` rows with the given membership flag."""
    try:
        rows = conn.execute(
            """
            SELECT symbol, position_side FROM assist_watch_position
            WHERE closed_at_ms IS NULL AND in_universe=?
            """,
            (int(in_universe),),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return frozenset()
    keys: set[tuple[str, str]] = set()
    for row in rows:
        symbol = row[0] if not isinstance(row, sqlite3.Row) else row["symbol"]
        side = row[1] if not isinstance(row, sqlite3.Row) else row["position_side"]
        keys.add((str(symbol).upper(), str(side or "BOTH")))
    return frozenset(keys)


def _query_symbols(conn: Any, sql: str, params: tuple[Any, ...]) -> tuple[str, ...]:
    try:
        rows = conn.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001
        return ()
    out: list[str] = []
    for row in rows:
        raw = row[0] if not isinstance(row, sqlite3.Row) else row["symbol"]
        out.append(str(raw))
    return _unique(out)


def main_watch_symbols(
    conn: Any,
    *,
    since_ms: int | None = None,
    include_closed: bool = False,
) -> tuple[str, ...]:
    """Main watch symbols that are open, or closed at/after ``since_ms``."""
    if include_closed and since_ms is None:
        return _query_symbols(
            conn,
            """
            SELECT DISTINCT symbol FROM assist_watch_position
            WHERE in_universe=1
            """,
            (),
        )
    if since_ms is None:
        return _query_symbols(
            conn,
            """
            SELECT DISTINCT symbol FROM assist_watch_position
            WHERE in_universe=1 AND closed_at_ms IS NULL
            """,
            (),
        )
    return _query_symbols(
        conn,
        """
        SELECT DISTINCT symbol FROM assist_watch_position
        WHERE in_universe=1
          AND (closed_at_ms IS NULL OR closed_at_ms >= ?)
        """,
        (int(since_ms),),
    )


def main_membership_symbols(conn: Any) -> tuple[str, ...]:
    """Every symbol ever listed in the Main paper universe, including delisted."""
    return _query_symbols(
        conn,
        """
        SELECT DISTINCT symbol FROM universe_membership
        WHERE universe_id=?
        """,
        (main_universe_id(),),
    )


def main_trade_sync_symbols(
    conn: Any,
    *,
    now_ms: int | None = None,
    since_ms: int | None = None,
) -> tuple[str, ...]:
    """Active Main coins, open/recent Main watches, plus Quick's ASSIST_SYMBOLS."""
    return _unique(
        [
            *main_assist_symbols(conn, now_ms=now_ms),
            *main_watch_symbols(conn, since_ms=since_ms),
            *ASSIST_SYMBOLS,
        ]
    )


def main_linked_symbols(conn: Any, *, now_ms: int | None = None) -> tuple[str, ...]:
    """Main-linked coins for pause/history: membership is not limited to the active list."""
    return _unique(
        [
            *main_assist_symbols(conn, now_ms=now_ms),
            *main_membership_symbols(conn),
            *main_watch_symbols(conn, include_closed=True),
            *ASSIST_SYMBOLS,
        ]
    )
