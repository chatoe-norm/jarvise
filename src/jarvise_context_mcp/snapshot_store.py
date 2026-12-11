"""Read-only opener for context.db.

Each read opens its own immutable connection and closes it. The file is
small and ``immutable=1`` makes that cheap, and connections are not shared
across calls.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from jarvise_context_mcp.constants import STALE_AFTER_MS


def ms_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def now_ms() -> int:
    return int(time.time() * 1000)


class SnapshotStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def close(self) -> None:
        """Nothing is retained. Callers close the connection they opened."""

    def _open(self) -> sqlite3.Connection | None:
        if not self.path.is_file():
            return None
        uri = f"file:{self.path.resolve().as_posix()}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection | None]:
        conn = self._open()
        try:
            yield conn
        finally:
            if conn is not None:
                conn.close()

    def connection(self) -> sqlite3.Connection | None:
        """A new read-only connection. The caller closes it."""
        return self._open()

    def meta(self) -> dict[str, str]:
        with self.session() as conn:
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
