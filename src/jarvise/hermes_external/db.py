"""SQLite store for Hermes external context rows."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from jarvise.hermes_external.constants import SCHEMA_KIND, SCHEMA_VERSION

_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS external_rows (
    kind TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL,
    as_of_ms INTEGER NOT NULL,
    ingested_at_ms INTEGER NOT NULL,
    source TEXT NOT NULL,
    stale INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
"""


def db_path() -> Path:
    raw = (os.environ.get("JARVISE_HERMES_EXTERNAL_DB") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[3] / "data/hermes-external/external_context.db"


def open_db(path: Path | None = None, *, write: bool = False) -> sqlite3.Connection:
    target = (path or db_path()).resolve()
    if write:
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(target)
    else:
        uri = f"file:{target.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    if write:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_DDL)
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
        if row is None:
            conn.execute("INSERT INTO schema_meta(key, value) VALUES ('kind', ?)", (SCHEMA_KIND,))
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES ('version', ?) ON CONFLICT(key) DO NOTHING",
                (SCHEMA_VERSION,),
            )
        elif row["value"] != SCHEMA_KIND:
            raise RuntimeError("external context sqlite kind mismatch")
        conn.commit()
    return conn


def upsert_row(
    conn: sqlite3.Connection,
    *,
    kind: str,
    source: str,
    payload: dict[str, Any],
    as_of_ms: int | None = None,
    stale: bool = False,
) -> None:
    stamp = int(time.time() * 1000)
    event = as_of_ms if as_of_ms is not None else stamp
    conn.execute(
        """
        INSERT INTO external_rows(kind, schema_version, as_of_ms, ingested_at_ms, source, stale, payload_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(kind) DO UPDATE SET
            schema_version = excluded.schema_version,
            as_of_ms = excluded.as_of_ms,
            ingested_at_ms = excluded.ingested_at_ms,
            source = excluded.source,
            stale = excluded.stale,
            payload_json = excluded.payload_json
        """,
        (
            kind,
            SCHEMA_VERSION,
            event,
            stamp,
            source,
            1 if stale else 0,
            json.dumps(payload, separators=(",", ":"), sort_keys=True),
        ),
    )
    conn.commit()


def fetch_row(conn: sqlite3.Connection, kind: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT kind, schema_version, as_of_ms, ingested_at_ms, source, stale, payload_json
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
    return {
        "kind": row["kind"],
        "schema_version": row["schema_version"],
        "as_of_ms": int(row["as_of_ms"]),
        "ingested_at_ms": int(row["ingested_at_ms"]),
        "source": row["source"],
        "stale": bool(row["stale"]),
        "payload": payload if isinstance(payload, dict) else {},
    }
