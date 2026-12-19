"""Allowlisted SQLite snapshot for the Hermes context server.

The live ledger is opened read-only. One ``BEGIN`` keeps a consistent read
snapshot. Each allowlisted table is created on that publisher's own temp
file in the destination directory (a file on disk, not memory) with an
explicit column list. Rows stream with ``fetchmany`` straight into that file.
Only the latest ``HISTORY_ROWS`` per natural key are kept. The temp file is
fsynced and renamed onto ``context.db``. The live file is never written, and
``Connection.backup`` is not used.

An exclusive non-blocking flock on the destination directory covers the whole
publish, so replacing ``context.db.lock`` cannot hand the lock to another
writer. The lock file is still opened ``O_NOFOLLOW`` and refused when it is a
symlink. Each publisher creates its temp with ``O_CREAT|O_EXCL`` under a
unique name and is the only writer that renames or removes that name. A
second writer fails with ``snapshot_busy`` and does not touch the in-flight
temp file. The context MCP server never opens the lock; the directory is
mounted read-only into that container.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jarvise.quick_projection import project_journal, project_quick_book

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

_SCAN_TABLES: tuple[_TableSpec, ...] = (
    _TableSpec(
        "scan_run",
        ("run_id", "started_ms", "finished_ms", "top_n", "status"),
        (),
        ("run_id",),
    ),
    _TableSpec(
        "scan_row",
        (
            "run_id",
            "rank_by_volume",
            "symbol",
            "quote_volume",
            "bars_4h",
            "action",
            "regime",
            "confidence",
            "analysis_bar_open_ms",
            "skip_reason",
        ),
        ("run_id",),
        ("rank_by_volume",),
    ),
    _TableSpec(
        "quick_scan_run",
        ("run_id", "started_ms", "finished_ms", "status", "candidates", "misses_json"),
        (),
        ("run_id",),
    ),
    _TableSpec(
        "quick_scan_hit",
        (
            "run_id",
            "symbol",
            "cohort",
            "source_4h_ms",
            "side",
            "confidence",
            "bar_open_ms",
            "close",
            "ema20",
            "atr14",
            "rsi14",
            "tick_size",
            "limit",
            "stop",
            "tp1",
            "tp2",
            "reason",
        ),
        ("run_id",),
        ("symbol",),
    ),
)
_PROJECTION_TABLES: dict[str, tuple[str, ...]] = {
    "quick_book_status": ("status", "as_of_ms", "reason", "truncated"),
    "quick_book_position": (
        "intent_id",
        "venue",
        "symbol",
        "side",
        "state",
        "planned_qty",
        "updated_at_ms",
        "mixed",
        "planned_stop",
        "recorded_stop",
        "recorded_covered_qty",
        "recorded_position_qty",
        "stop_status",
        "be_recorded",
        "coverage_claim",
    ),
    "quick_book_order": (
        "attempt_id",
        "intent_id",
        "venue",
        "symbol",
        "leg",
        "state",
        "planned_slot",
        "updated_at_ms",
    ),
    "journal_status": ("status", "as_of_ms", "reason"),
    "journal_summary": (
        "symbol",
        "side",
        "grade",
        "mistake_tags",
        "net_r_real",
        "status",
        "as_of_ms",
    ),
    "scan_status": ("status", "as_of_ms", "reason"),
    "quick_scan_status": ("status", "as_of_ms", "reason"),
}
LEDGER_TABLES: tuple[str, ...] = tuple(spec.name for spec in _TABLES)
SCAN_TABLES: tuple[str, ...] = tuple(spec.name for spec in _SCAN_TABLES)
PROJECTION_TABLES: tuple[str, ...] = tuple(_PROJECTION_TABLES)
SNAPSHOT_TABLES: tuple[str, ...] = LEDGER_TABLES + SCAN_TABLES + PROJECTION_TABLES
COLUMN_ALLOWLIST: dict[str, tuple[str, ...]] = {
    **{spec.name: spec.columns for spec in _TABLES},
    **{spec.name: spec.columns for spec in _SCAN_TABLES},
    **_PROJECTION_TABLES,
}
_LOCK_NAME = "context.db.lock"
# Random suffix on each publisher's temp name. Uniqueness, not a size limit.
_TEMP_TOKEN_BYTES = 8


class _SnapshotBusy(Exception):
    """Another publisher holds the snapshot lock."""


class _LockRefused(Exception):
    """The lock path is a symlink or cannot be opened without following one."""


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


def _ranked_sql(spec: _TableSpec, columns: list[str], *, universe_filter: bool) -> str:
    quoted = ", ".join(_quote(column) for column in columns)
    partition = ""
    if spec.partition:
        partition = "PARTITION BY " + ", ".join(_quote(column) for column in spec.partition)
    order = "ORDER BY " + ", ".join(f"{_quote(column)} DESC" for column in spec.order)
    where_parts: list[str] = []
    # Filter before the latest-N window so another universe cannot crowd this one out.
    if universe_filter:
        where_parts.append(f"{_quote('universe_id')} = ?")
    if spec.stamp_column:
        where_parts.append(f"{_quote(spec.stamp_column)} <= ?")
    where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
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
    universe: str,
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
    # Smaller change than keeping universe_id on the snapshot: drop other universes
    # before ranking. Tables without that column (older fixtures) copy as before.
    universe_filter = spec.name == "universe_membership" and "universe_id" in types
    defs = ", ".join(f"{_quote(column)} {types[column]}" for column in columns)
    dest.execute(f"CREATE TABLE {_quote(spec.name)} ({defs})")
    params: list[str | int] = []
    if universe_filter:
        params.append(universe)
    if spec.stamp_column:
        params.append(stamp)
    params.append(HISTORY_ROWS)
    cursor = src.execute(_ranked_sql(spec, columns, universe_filter=universe_filter), tuple(params))
    quoted = ", ".join(_quote(column) for column in columns)
    placeholders = ", ".join("?" for _ in columns)
    insert = f"INSERT INTO {_quote(spec.name)} ({quoted}) VALUES ({placeholders})"
    while True:
        batch = cursor.fetchmany(_BATCH)
        if not batch:
            break
        dest.executemany(insert, batch)
    return True


def _descriptor_still_bound(fd: int, path: Path) -> bool:
    """True when ``fd`` still refers to the directory entry at ``path``."""
    try:
        held = os.fstat(fd)
    except OSError:
        return False
    if held.st_nlink < 1:
        return False
    try:
        current = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    if stat.S_ISLNK(current.st_mode):
        return False
    return held.st_ino == current.st_ino and held.st_dev == current.st_dev


def _lock_still_bound(fd: int, path: Path) -> bool:
    """Lock-file binding. Tests patch this; the directory lock uses the helper above."""
    return _descriptor_still_bound(fd, path)


def _acquire_dir_lock(out_dir: Path) -> int:
    """Flock the destination directory itself. Its inode stays put if a child is replaced."""
    flags = os.O_RDONLY | os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(out_dir, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _LockRefused from None
        raise
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _SnapshotBusy from None
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise _SnapshotBusy from None
            raise
        if not _descriptor_still_bound(fd, out_dir):
            raise _SnapshotBusy
        return fd
    except Exception:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
        raise


def _exclusive_temp(dir_fd: int, out_dir: Path) -> tuple[Path, os.stat_result]:
    """Create this publisher's temp in ``dir_fd``. Only this publisher may rename or remove it."""
    name = f"context.db.{os.getpid()}.{secrets.token_hex(_TEMP_TOKEN_BYTES)}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o644, dir_fd=dir_fd)
    try:
        identity = os.fstat(fd)
    finally:
        os.close(fd)
    return out_dir / name, identity


def _drop_own_temp(path: Path, identity: os.stat_result) -> None:
    _unlink_if_same(path, identity)
    journal = Path(f"{path}-journal")
    try:
        journal.unlink()
    except OSError:
        pass


def _acquire_lock(lock_path: Path) -> int:
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _LockRefused from None
        raise
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _SnapshotBusy from None
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise _SnapshotBusy from None
            raise
        if not _lock_still_bound(fd, lock_path):
            raise _SnapshotBusy
        return fd
    except Exception:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
        raise


@contextlib.contextmanager
def _snapshot_lock(out_dir: Path, lock_path: Path) -> Iterator[tuple[Callable[[], bool], int]]:
    """Hold the directory flock and the lock-file flock for the whole publish.

    The directory inode does not change when ``context.db.lock`` is replaced,
    so that replacement cannot admit another publisher. The lock file is still
    created ``O_CREAT|O_RDWR|O_NOFOLLOW`` and forced to mode ``0600``. A
    symlink is refused. If the lock file is replaced or unlinked between open
    and flock, the descriptor is released and the acquire is tried once more;
    a second miss is ``snapshot_busy``. The yielded callable re-checks both
    bindings. Both descriptors are closed on every path.
    """
    dir_fd = _acquire_dir_lock(out_dir)
    fd: int | None = None
    error: Exception | None = None
    try:
        for _attempt in (0, 1):
            try:
                fd = _acquire_lock(lock_path)
                error = None
                break
            except _LockRefused as exc:
                error = exc
                fd = None
                break
            except _SnapshotBusy as exc:
                error = exc
                fd = None
        if fd is None:
            if isinstance(error, _LockRefused):
                raise error
            raise _SnapshotBusy from error
        held_fd = fd
        try:

            def still_held() -> bool:
                return _descriptor_still_bound(dir_fd, out_dir) and _lock_still_bound(held_fd, lock_path)

            yield still_held, dir_fd
        finally:
            try:
                fcntl.flock(held_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(held_fd)
    finally:
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(dir_fd)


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
    final = out_dir / "context.db"
    lock_path = out_dir / _LOCK_NAME

    try:
        with _snapshot_lock(out_dir, lock_path) as (still_held, dir_fd):
            return _publish_snapshot(src_path, out_dir, dir_fd, final, universe, tf, stamp, still_held)
    except _SnapshotBusy:
        return {"ok": False, "error": "snapshot_busy", "paper_only": True}
    except _LockRefused:
        return {"ok": False, "error": "lock_refused", "paper_only": True}


def _unlink_if_same(path: Path, identity: os.stat_result) -> None:
    """Remove ``path`` only when it is still the file ``identity`` names."""
    try:
        current = os.stat(path, follow_symlinks=False)
    except OSError:
        return
    if stat.S_ISLNK(current.st_mode):
        return
    if current.st_ino != identity.st_ino or current.st_dev != identity.st_dev:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _publish_snapshot(
    src_path: Path,
    out_dir: Path,
    dir_fd: int,
    final: Path,
    universe: str,
    tf: str,
    stamp: int,
    still_held: Callable[[], bool],
) -> dict[str, Any]:
    """Build this publisher's temp and rename it onto ``context.db``. Caller holds the lock."""
    if not still_held():
        return {"ok": False, "error": "snapshot_busy", "paper_only": True}
    tmp, identity = _exclusive_temp(dir_fd, out_dir)
    published = False
    try:
        src: sqlite3.Connection | None = None
        dest: sqlite3.Connection | None = None
        copied: list[str] = []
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
                if _copy_table(src, dest, spec, stamp, universe):
                    copied.append(spec.name)
            copied.extend(_publish_assist_context(src, dest, src_path, stamp))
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
            return {"ok": False, "error": "sqlite_error", "paper_only": True}
        finally:
            _rollback(src)
            if src is not None:
                src.close()
            if dest is not None:
                dest.close()

        _fsync_file(tmp)
        try:
            current = os.stat(tmp, follow_symlinks=False)
        except OSError:
            return {"ok": False, "error": "snapshot_busy", "paper_only": True}
        if (
            stat.S_ISLNK(current.st_mode)
            or current.st_ino != identity.st_ino
            or current.st_dev != identity.st_dev
        ):
            return {"ok": False, "error": "snapshot_busy", "paper_only": True}
        if not still_held():
            return {"ok": False, "error": "snapshot_busy", "paper_only": True}
        os.replace(tmp, final)
        published = True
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
    finally:
        if not published:
            _drop_own_temp(tmp, identity)


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        f"file:{path.resolve().as_posix()}?mode=ro",
        uri=True,
        isolation_level=None,
    )
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_table(
    dest: sqlite3.Connection,
    table: str,
    columns: tuple[str, ...],
    types: dict[str, str] | None = None,
) -> None:
    exists = dest.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if exists is not None:
        return
    declared = types or {}
    defs = ", ".join(f"{_quote(col)} {declared.get(col, 'TEXT')}" for col in columns)
    dest.execute(f"CREATE TABLE {_quote(table)} ({defs})")


def _write_status(
    dest: sqlite3.Connection,
    table: str,
    status: str,
    as_of_ms: int,
    reason: str | None,
    *,
    truncated: bool | None = None,
) -> None:
    columns = _PROJECTION_TABLES[table]
    dest.execute(f"CREATE TABLE {_quote(table)} ({', '.join(f'{_quote(col)} TEXT' for col in columns)})")
    values: dict[str, str] = {"status": status, "as_of_ms": str(as_of_ms), "reason": reason or ""}
    if "truncated" in columns:
        values["truncated"] = "True" if truncated else "False"
    dest.execute(
        f"INSERT INTO {_quote(table)} ({', '.join(_quote(col) for col in columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})",
        tuple(values[col] for col in columns),
    )


def _write_rows(dest: sqlite3.Connection, table: str, rows: list[dict[str, Any]]) -> None:
    columns = _PROJECTION_TABLES[table]
    dest.execute(f"CREATE TABLE {_quote(table)} ({', '.join(f'{_quote(col)} TEXT' for col in columns)})")
    if not rows:
        return
    placeholders = ", ".join("?" for _ in columns)
    dest.executemany(
        f"INSERT INTO {_quote(table)} ({', '.join(_quote(col) for col in columns)}) VALUES ({placeholders})",
        [tuple("" if row.get(col) is None else str(row.get(col)) for col in columns) for row in rows],
    )


def _copy_latest_run(
    scan: sqlite3.Connection,
    dest: sqlite3.Connection,
    run_table: str,
    row_table: str,
    run_columns: tuple[str, ...],
    row_columns: tuple[str, ...],
    success: frozenset[str],
) -> list[str]:
    run_types = _column_types(scan, run_table) if _table_exists(scan, run_table) else {}
    row_types = _column_types(scan, row_table) if _table_exists(scan, row_table) else {}
    _ensure_table(dest, run_table, run_columns, run_types)
    _ensure_table(dest, row_table, row_columns, row_types)
    copied = [run_table, row_table]
    if not _table_exists(scan, run_table):
        return copied
    types = run_types
    cols = [column for column in run_columns if column in types]
    if "run_id" not in cols or "status" not in cols:
        return copied
    run = scan.execute(
        f"SELECT {', '.join(_quote(c) for c in cols)} FROM {_quote(run_table)} "
        "ORDER BY COALESCE(finished_ms, started_ms) DESC, run_id DESC LIMIT 1"
    ).fetchone()
    if run is None or str(run["status"]) not in success:
        return copied
    dest.execute(
        f"INSERT INTO {_quote(run_table)} ({', '.join(_quote(c) for c in run_columns)}) "
        f"VALUES ({', '.join('?' for _ in run_columns)})",
        tuple(run[c] if c in cols else None for c in run_columns),
    )
    if not _table_exists(scan, row_table):
        return copied
    row_types = _column_types(scan, row_table)
    row_cols = [column for column in row_columns if column in row_types]
    if "run_id" not in row_cols:
        return copied
    quoted = ", ".join(_quote(c) for c in row_cols)
    rows = scan.execute(
        f"SELECT {quoted} FROM {_quote(row_table)} WHERE run_id=?",
        (run["run_id"],),
    )
    dest.executemany(
        f"INSERT INTO {_quote(row_table)} ({', '.join(_quote(c) for c in row_columns)}) "
        f"VALUES ({', '.join('?' for _ in row_columns)})",
        [tuple(item[c] if c in row_cols else None for c in row_columns) for item in rows],
    )
    return copied


def _copy_scan_tables(scan: sqlite3.Connection, dest: sqlite3.Connection, stamp: int) -> list[str]:
    del stamp
    copied = _copy_latest_run(
        scan,
        dest,
        "scan_run",
        "scan_row",
        _SCAN_TABLES[0].columns,
        _SCAN_TABLES[1].columns,
        frozenset({"complete", "partial"}),
    )
    copied.extend(
        _copy_latest_run(
            scan,
            dest,
            "quick_scan_run",
            "quick_scan_hit",
            _SCAN_TABLES[2].columns,
            _SCAN_TABLES[3].columns,
            frozenset({"complete"}),
        )
    )
    return copied


def _run_status(
    scan: sqlite3.Connection, table: str, success: frozenset[str], stamp: int
) -> tuple[str, int, str | None]:
    if not _table_exists(scan, table):
        return "unavailable", stamp, "scan_tables_missing"
    row = scan.execute(
        f"SELECT status, finished_ms, started_ms FROM {_quote(table)} "
        "ORDER BY COALESCE(finished_ms, started_ms) DESC, run_id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return "unavailable", stamp, "never_run"
    status = str(row["status"])
    finished = row["finished_ms"]
    as_of = int(finished) if isinstance(finished, int) else stamp
    if status == "failed":
        return "failed", as_of, "latest_run_failed"
    if status not in success or not isinstance(finished, int):
        return "unavailable", as_of, "latest_run_unfinished"
    return "ok", as_of, None


def _publish_assist_context(
    ledger: sqlite3.Connection,
    dest: sqlite3.Connection,
    src_path: Path,
    stamp: int,
) -> list[str]:
    """Copy scan cache rows and write Quick/journal projections. Sources stay read-only."""
    copied: list[str] = []
    scan_path = src_path.parent / "assist-scan.db"
    scan_status = "unavailable"
    scan_reason: str | None = "scan_db_missing"
    scan_as_of = stamp
    quick_status = "unavailable"
    quick_reason: str | None = "scan_db_missing"
    quick_as_of = stamp
    if not scan_path.is_file():
        for spec in _SCAN_TABLES:
            _ensure_table(dest, spec.name, spec.columns)
            copied.append(spec.name)
    else:
        scan: sqlite3.Connection | None = None
        try:
            scan = _open_ro(scan_path)
            scan.execute("BEGIN")
            copied.extend(_copy_scan_tables(scan, dest, stamp))
            scan_status, scan_as_of, scan_reason = _run_status(
                scan, "scan_run", frozenset({"complete", "partial"}), stamp
            )
            quick_status, quick_as_of, quick_reason = _run_status(
                scan, "quick_scan_run", frozenset({"complete"}), stamp
            )
        except sqlite3.Error:
            scan_status = "unavailable"
            scan_reason = "scan_db_unreadable"
            quick_status = "unavailable"
            quick_reason = "scan_db_unreadable"
            for spec in _SCAN_TABLES:
                _ensure_table(dest, spec.name, spec.columns)
                if spec.name not in copied:
                    copied.append(spec.name)
        finally:
            if scan is not None:
                _rollback(scan)
                scan.close()
    _write_status(dest, "scan_status", scan_status, scan_as_of, scan_reason)
    copied.append("scan_status")
    _write_status(dest, "quick_scan_status", quick_status, quick_as_of, quick_reason)
    copied.append("quick_scan_status")

    book = project_quick_book(ledger, as_of_ms=stamp)
    _write_status(
        dest,
        "quick_book_status",
        str(book["status"]),
        int(book["as_of_ms"]),
        book.get("reason"),
        truncated=bool(book.get("truncated")),
    )
    _write_rows(dest, "quick_book_position", list(book["positions"]))
    _write_rows(dest, "quick_book_order", list(book["orders"]))
    copied.extend(["quick_book_status", "quick_book_position", "quick_book_order"])

    journal = project_journal(ledger, as_of_ms=stamp)
    _write_status(
        dest, "journal_status", str(journal["status"]), int(journal["as_of_ms"]), journal.get("reason")
    )
    _write_rows(dest, "journal_summary", list(journal["rows"]))
    copied.extend(["journal_status", "journal_summary"])
    return copied
