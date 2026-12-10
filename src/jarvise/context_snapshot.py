"""Allowlisted SQLite snapshot for the Hermes context server.

The live ledger is opened read-only. One ``BEGIN`` keeps a consistent read
snapshot. Each allowlisted table is created on ``context.db.tmp`` (a file on
disk, not memory) with an explicit column list. Rows stream with
``fetchmany`` straight into that file. Only the latest ``HISTORY_ROWS`` per
natural key are kept. The temp file is fsynced and renamed onto ``context.db``.
The live file is never written, and ``Connection.backup`` is not used.
"""

from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Tools read one latest row. Eight keeps a short history without the rest of the ledger.
HISTORY_ROWS = 8
_BATCH = 256

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TYPE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class _TableSpec:
    name: str
    columns: tuple[str, ...]
    partition: tuple[str, ...]
    order: tuple[str, ...]
    # When set, keep rows at or before the snapshot clock. That matches the tools
    # that filter on snapshot time (universe membership and derivatives).
    stamp_column: str | None = None


_TABLES: tuple[_TableSpec, ...] = (
    _TableSpec(
        "universe_membership",
        ("symbol", "listed_at", "delisted_at"),
        ("symbol",),
        ("listed_at",),
        "listed_at",
    ),
    _TableSpec(
        "market_technicals",
        (
            "symbol",
            "timestamp",
            "timeframe",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "atr_14",
            "rsi_14",
            "ema_20",
            "ema_200",
        ),
        ("symbol", "timeframe"),
        ("timestamp",),
    ),
    _TableSpec(
        "analysis_output",
        ("symbol", "timestamp", "timeframe", "regime_state", "action", "confidence_score"),
        ("symbol", "timeframe"),
        ("timestamp",),
    ),
    _TableSpec(
        "derivatives_analytics",
        ("symbol", "timestamp", "ingested_at", "funding_rate", "open_interest_usd"),
        ("symbol",),
        ("timestamp", "ingested_at"),
        "timestamp",
    ),
    _TableSpec(
        "macro_onchain_sentiment",
        ("timestamp", "btc_dominance_pct", "global_market_cap_usd", "fear_greed_index"),
        (),
        ("timestamp",),
    ),
    _TableSpec(
        "order_book_microstructure",
        ("symbol", "timestamp", "bid_ask_spread", "bid_depth_1pct_usd", "ask_depth_1pct_usd"),
        ("symbol",),
        ("timestamp",),
    ),
)

SNAPSHOT_TABLES: tuple[str, ...] = tuple(spec.name for spec in _TABLES)
COLUMN_ALLOWLIST: dict[str, tuple[str, ...]] = {spec.name: spec.columns for spec in _TABLES}


def _quote(name: str) -> str:
    if not _IDENT.fullmatch(name):
        raise ValueError("bad_identifier")
    return f'"{name}"'


def _type_name(raw: str) -> str:
    token = raw.split()[0] if raw else ""
    if _TYPE.fullmatch(token):
        return token
    return "BLOB"


def default_source() -> Path:
    raw = (os.environ.get("JARVISE_DB") or "").strip()
    return Path(raw) if raw else Path("data/analytics/jarvise.db")


def default_dest_dir() -> Path:
    raw = (os.environ.get("JARVISE_CONTEXT_SNAPSHOT_DIR") or "").strip()
    if raw:
        return Path(raw)
    root = (os.environ.get("JARVISE_ROOT") or "").strip()
    base = Path(root) if root else Path(".")
    return base / "data" / "hermes-context"


def _fsync_file(path: Path) -> None:
    with path.open("rb+") as handle:
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _column_types(conn: sqlite3.Connection, name: str) -> dict[str, str]:
    types: dict[str, str] = {}
    for row in conn.execute(f"PRAGMA table_info({_quote(name)})"):
        types[str(row[1])] = _type_name(str(row[2] or ""))
    return types


def _ranked_sql(spec: _TableSpec, columns: list[str]) -> str:
    quoted = ", ".join(_quote(column) for column in columns)
    partition = ""
    if spec.partition:
        partition = "PARTITION BY " + ", ".join(_quote(column) for column in spec.partition)
    order = "ORDER BY " + ", ".join(f"{_quote(column)} DESC" for column in spec.order)
    where = ""
    if spec.stamp_column:
        where = f"WHERE {_quote(spec.stamp_column)} <= ?"
    return (
        f"SELECT {quoted} FROM ("
        f"SELECT {quoted}, ROW_NUMBER() OVER ({partition} {order}) AS _rn "
        f"FROM {_quote(spec.name)} {where}"
        f") WHERE _rn <= ?"
    )


def _copy_table(
    src: sqlite3.Connection,
    dest: sqlite3.Connection,
    spec: _TableSpec,
    stamp: int,
) -> bool:
    if not _table_exists(src, spec.name):
        return False
    types = _column_types(src, spec.name)
    required = set(spec.partition) | set(spec.order)
    if spec.stamp_column:
        required.add(spec.stamp_column)
    if not required <= set(types):
        return False
    columns = [column for column in spec.columns if column in types]
    if not columns:
        return False
    defs = ", ".join(f"{_quote(column)} {types[column]}" for column in columns)
    dest.execute(f"CREATE TABLE {_quote(spec.name)} ({defs})")
    params: tuple[int, ...] = (stamp, HISTORY_ROWS) if spec.stamp_column else (HISTORY_ROWS,)
    cursor = src.execute(_ranked_sql(spec, columns), params)
    quoted = ", ".join(_quote(column) for column in columns)
    placeholders = ", ".join("?" for _ in columns)
    insert = f"INSERT INTO {_quote(spec.name)} ({quoted}) VALUES ({placeholders})"
    while True:
        batch = cursor.fetchmany(_BATCH)
        if not batch:
            break
        dest.executemany(insert, batch)
    return True


def _rollback(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def write_context_snapshot(
    *,
    source: Path | None = None,
    dest_dir: Path | None = None,
    universe_id: str | None = None,
    timeframe: str | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Write ``context.db`` beside the live ledger. Returns a small status dict."""
    src_path = source if source is not None else default_source()
    out_dir = dest_dir if dest_dir is not None else default_dest_dir()
    universe = (
        universe_id if universe_id is not None else os.environ.get("JARVISE_PAPER_UNIVERSE") or ""
    ).strip()
    universe = universe or "paper_core"
    tf = (timeframe if timeframe is not None else os.environ.get("JARVISE_PAPER_TIMEFRAME") or "").strip()
    tf = tf or "4h"
    stamp = int(now_ms if now_ms is not None else time.time() * 1000)
    if not src_path.is_file():
        return {"ok": False, "error": "source_missing", "paper_only": True}

    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir / ".context-snapshot.lock"
    tmp = out_dir / "context.db.tmp"
    final = out_dir / "context.db"
    if tmp.exists():
        tmp.unlink()

    src: sqlite3.Connection | None = None
    dest: sqlite3.Connection | None = None
    copied: list[str] = []
    try:
        with lock_path.open("w", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            if tmp.exists():
                tmp.unlink()
            return _write_context_snapshot_locked(
                src_path=src_path,
                tmp=tmp,
                final=final,
                out_dir=out_dir,
                stamp=stamp,
                universe=universe,
                tf=tf,
                copied_out=copied,
            )
    except OSError:
        return {"ok": False, "error": "snapshot_lock_failed", "paper_only": True}


def _write_context_snapshot_locked(
    *,
    src_path: Path,
    tmp: Path,
    final: Path,
    out_dir: Path,
    stamp: int,
    universe: str,
    tf: str,
    copied_out: list[str],
) -> dict[str, Any]:
    src: sqlite3.Connection | None = None
    dest: sqlite3.Connection | None = None
    try:
        src = sqlite3.connect(
            f"file:{src_path.resolve().as_posix()}?mode=ro",
            uri=True,
            isolation_level=None,
        )
        src.execute("PRAGMA query_only=ON")
        src.execute("BEGIN")
        src.execute("SELECT 1")
        dest = sqlite3.connect(tmp)
        dest.execute("PRAGMA journal_mode=DELETE").fetchone()
        dest.execute("PRAGMA synchronous=FULL")
        for spec in _TABLES:
            if _copy_table(src, dest, spec, stamp):
                copied_out.append(spec.name)
        dest.execute("CREATE TABLE context_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        dest.executemany(
            "INSERT INTO context_meta (key, value) VALUES (?, ?)",
            (
                ("snapshot_ts_ms", str(stamp)),
                ("universe_id", universe),
                ("timeframe", tf),
                ("schema_version", "v1"),
            ),
        )
        dest.commit()
    except sqlite3.Error:
        if dest is not None:
            dest.close()
            dest = None
        if tmp.exists():
            tmp.unlink()
        return {"ok": False, "error": "sqlite_error", "paper_only": True}
    finally:
        _rollback(src)
        if src is not None:
            src.close()
        if dest is not None:
            dest.close()

    _fsync_file(tmp)
    os.replace(tmp, final)
    _fsync_dir(out_dir)
    os.chmod(final, 0o644)
    return {
        "ok": True,
        "paper_only": True,
        "snapshot_ts_ms": stamp,
        "tables": copied_out,
        "universe_id": universe,
        "timeframe": tf,
        "path": str(final),
    }
