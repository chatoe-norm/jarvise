"""SQLite rows for Hermes external context.

The published file is a standalone database (``journal_mode=DELETE``). The
context MCP opens it ``mode=ro&immutable=1``. Writers publish through
``publish_external_snapshot`` and never leave a WAL sidecar.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jarvise.hermes_external.constants import DB_ENV, SCHEMA_KIND, SCHEMA_VERSION

_DDL_META = """
CREATE TABLE schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""
_DDL_ROWS = """
CREATE TABLE external_rows (
    kind TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL,
    as_of_ms INTEGER,
    fetched_at_ms INTEGER NOT NULL,
    source TEXT NOT NULL,
    stale INTEGER NOT NULL,
    payload_json TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class ExternalRow:
    kind: str
    source: str
    payload: dict[str, Any]
    as_of_ms: int | None
    fetched_at_ms: int
    stale: bool


def db_path() -> Path:
    raw = (os.environ.get(DB_ENV) or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[3] / "data/hermes-external-context/external_context.db"


def sqlite_uri(path: Path, *, immutable: bool) -> str:
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"file:{path.resolve().as_posix()}?{query}"


@contextmanager
def read_external_db(path: Path) -> Iterator[sqlite3.Connection]:
    """Open the published file read-only. The connection is closed on exit.

    ``immutable=1`` plus ``query_only`` lets the context MCP read the file on
    a read-only mount without creating ``-wal`` or ``-shm``.
    """
    uri = sqlite_uri(path, immutable=True)
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def published_at_ms(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'published_at_ms'").fetchone()
    if row is None:
        return None
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return None


def fetch_row(conn: sqlite3.Connection, kind: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT kind, schema_version, as_of_ms, fetched_at_ms, source, stale, payload_json
        FROM external_rows WHERE kind = ?
        """,
        (kind,),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except json.JSONDecodeError:
        payload = {}
    as_of = row["as_of_ms"]
    return {
        "kind": row["kind"],
        "schema_version": row["schema_version"],
        "as_of_ms": None if as_of is None else int(as_of),
        "fetched_at_ms": int(row["fetched_at_ms"]),
        "source": row["source"],
        "stale": bool(row["stale"]),
        "payload": payload if isinstance(payload, dict) else {},
    }


def dump_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def create_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute(_DDL_META)
    conn.execute(_DDL_ROWS)


def insert_meta(conn: sqlite3.Connection, *, published_at_ms: int) -> None:
    conn.executemany(
        "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
        (
            ("kind", SCHEMA_KIND),
            ("version", SCHEMA_VERSION),
            ("published_at_ms", str(published_at_ms)),
        ),
    )


def insert_row(conn: sqlite3.Connection, row: ExternalRow) -> None:
    conn.execute(
        """
        INSERT INTO external_rows (
            kind, schema_version, as_of_ms, fetched_at_ms, source, stale, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row.kind,
            SCHEMA_VERSION,
            row.as_of_ms,
            row.fetched_at_ms,
            row.source,
            1 if row.stale else 0,
            dump_payload(row.payload),
        ),
    )
