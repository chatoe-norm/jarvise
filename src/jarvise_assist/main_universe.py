"""Active Main assist symbols from the paper universe, with a short cache."""

from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_ingest.db import universe_as_of
from jarvise_ingest.universe import PAPER_LIQUID

logger = logging.getLogger(__name__)

MAIN_UNIVERSE_ID = PAPER_LIQUID
_CACHE_TTL_MS = 5_000
_cache: dict[str, tuple[int, tuple[str, ...]]] = {}


def clear_main_assist_symbols_cache() -> None:
    _cache.clear()


def _db_cache_key(conn: Any) -> str:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:  # noqa: BLE001
        return f"id:{id(conn)}"
    for row in rows:
        name = row[1] if not isinstance(row, sqlite3.Row) else row["name"]
        path = row[2] if not isinstance(row, sqlite3.Row) else row["file"]
        if str(name) == "main":
            return str(path) if path else f"id:{id(conn)}"
    return f"id:{id(conn)}"


def _fallback(reason: str) -> tuple[str, ...]:
    logger.warning("main assist universe fallback: %s", reason)
    return ASSIST_SYMBOLS


def main_assist_symbols(conn: Any, *, now_ms: int | None = None) -> tuple[str, ...]:
    """Active Main universe symbols. Falls back to ``ASSIST_SYMBOLS`` if unread or empty."""
    stamp = int(time.time() * 1000) if now_ms is None else int(now_ms)
    key = _db_cache_key(conn)
    cached = _cache.get(key)
    wall = int(time.time() * 1000)
    if cached is not None and wall - cached[0] < _CACHE_TTL_MS:
        return cached[1]
    try:
        rows = universe_as_of(conn, MAIN_UNIVERSE_ID, stamp)
    except Exception as exc:  # noqa: BLE001
        symbols = _fallback(f"read failed ({type(exc).__name__})")
        _cache[key] = (wall, symbols)
        return symbols
    symbols = tuple(str(sym).upper() for sym in rows if str(sym).strip())
    if not symbols:
        symbols = _fallback("empty active list")
    _cache[key] = (wall, symbols)
    return symbols


def is_main_assist_symbol(conn: Any, symbol: str, *, now_ms: int | None = None) -> bool:
    return str(symbol).upper() in main_assist_symbols(conn, now_ms=now_ms)


def covers_main_watch(
    conn: Any,
    symbol: str,
    position_side: str,
    *,
    now_ms: int | None = None,
) -> bool:
    """True for an active Main coin, or an open Main watch row after delist."""
    if is_main_assist_symbol(conn, symbol, now_ms=now_ms):
        return True
    from jarvise_assist.store import get_watch_position

    row = get_watch_position(conn, str(symbol).upper(), position_side)
    if row is None or row.get("closed_at_ms") is not None:
        return False
    return int(row.get("in_universe") or 0) == 1
