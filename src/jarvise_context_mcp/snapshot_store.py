"""Read-only opener for context.db. Reopens when the file mtime changes."""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from jarvise_context_mcp.constants import STALE_AFTER_MS


def ms_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_ms() -> int:
    return int(time.time() * 1000)


class SnapshotStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._mtime_ns: int | None = None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
        self._conn = None
        self._mtime_ns = None

    def connection(self) -> sqlite3.Connection | None:
        if not self.path.is_file():
            self.close()
            return None
        mtime = self.path.stat().st_mtime_ns
        if self._conn is not None and self._mtime_ns == mtime:
            return self._conn
        self.close()
        uri = f"file:{self.path.resolve().as_posix()}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        self._conn = conn
        self._mtime_ns = mtime
        return conn

    def meta(self) -> dict[str, str]:
        conn = self.connection()
        if conn is None:
            return {}
        try:
            rows = conn.execute("SELECT key, value FROM context_meta").fetchall()
        except sqlite3.Error:
            return {}
        return {str(row["key"]): str(row["value"]) for row in rows}

    def snapshot_ts_ms(self) -> int | None:
        raw = self.meta().get("snapshot_ts_ms", "")
        try:
            return int(raw)
        except ValueError:
            return None

    def stale(self, moment_ms: int | None = None) -> bool:
        stamp = self.snapshot_ts_ms()
        if stamp is None:
            return True
        moment = now_ms() if moment_ms is None else moment_ms
        return moment - stamp > STALE_AFTER_MS
