"""Allowlisted SQLite snapshot for the Hermes context server.

The online backup API takes a consistent copy of the live ledger into memory.
Only the tables the context tools read are written to ``context.db.tmp``,
fsynced, and renamed onto ``context.db``. The live file is opened read-only
and is never written.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

SNAPSHOT_TABLES: tuple[str, ...] = (
    "universe_membership",
    "market_technicals",
    "analysis_output",
    "derivatives_analytics",
    "macro_onchain_sentiment",
    "order_book_microstructure",
)

# Columns the context tools must not be able to read back out of the snapshot.
_NULL_COLUMNS: dict[str, tuple[str, ...]] = {
    "analysis_output": ("size_pct_equity", "invalidation_price", "thesis"),
}

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _quote(name: str) -> str:
    if not _IDENT.fullmatch(name):
        raise ValueError("bad_identifier")
    return f'"{name}"'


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


def _copy_allowlisted(mem: sqlite3.Connection, slim: sqlite3.Connection) -> list[str]:
    present = {
        str(row[0])
        for row in mem.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    copied: list[str] = []
    for name in SNAPSHOT_TABLES:
        if name not in present:
            continue
        ddl_row = mem.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        if ddl_row is None or not ddl_row[0]:
            continue
        slim.execute(str(ddl_row[0]))
        columns = [str(row[1]) for row in mem.execute(f"PRAGMA table_info({_quote(name)})")]
        if not columns or any(not _IDENT.fullmatch(column) for column in columns):
            raise ValueError("bad_identifier")
        quoted = ", ".join(_quote(column) for column in columns)
        rows = mem.execute(f"SELECT {quoted} FROM {_quote(name)}").fetchall()
        if rows:
            placeholders = ", ".join("?" for _ in columns)
            slim.executemany(
                f"INSERT INTO {_quote(name)} ({quoted}) VALUES ({placeholders})",
                rows,
            )
        for column in _NULL_COLUMNS.get(name, ()):
            if column in columns:
                slim.execute(f"UPDATE {_quote(name)} SET {_quote(column)}=NULL")
        copied.append(name)
    return copied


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
    tmp = out_dir / "context.db.tmp"
    final = out_dir / "context.db"
    if tmp.exists():
        tmp.unlink()

    src = sqlite3.connect(f"file:{src_path.resolve().as_posix()}?mode=ro", uri=True)
    mem = sqlite3.connect(":memory:")
    slim = sqlite3.connect(":memory:")
    try:
        src.execute("PRAGMA query_only=ON")
        src.backup(mem)
        copied = _copy_allowlisted(mem, slim)
        slim.execute("CREATE TABLE context_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        slim.executemany(
            "INSERT INTO context_meta (key, value) VALUES (?, ?)",
            (
                ("snapshot_ts_ms", str(stamp)),
                ("universe_id", universe),
                ("timeframe", tf),
                ("schema_version", "v1"),
            ),
        )
        slim.commit()
        out = sqlite3.connect(tmp)
        try:
            slim.backup(out)
            out.commit()
        finally:
            out.close()
    except sqlite3.Error:
        if tmp.exists():
            tmp.unlink()
        return {"ok": False, "error": "sqlite_error", "paper_only": True}
    finally:
        src.close()
        mem.close()
        slim.close()

    _fsync_file(tmp)
    os.replace(tmp, final)
    _fsync_dir(out_dir)
    os.chmod(final, 0o644)
    return {
        "ok": True,
        "paper_only": True,
        "snapshot_ts_ms": stamp,
        "tables": copied,
        "universe_id": universe,
        "timeframe": tf,
        "path": str(final),
    }
