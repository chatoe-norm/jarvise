"""Publish ``external_context.db`` as one non-WAL file.

Same lock as the context snapshot: an exclusive non-blocking flock on the
destination directory, plus an ``O_NOFOLLOW`` lock file. The database is
written inside a private ``0o700`` directory in that folder, committed in
``journal_mode=DELETE``, fsynced, and renamed onto the published name. SQLite
opens only a path inside that private directory, so a symlink planted on the
temp name cannot redirect the write. A second publisher gets ``snapshot_busy``
and does not touch the in-flight temp directory. The context MCP never opens
the lock; its mount is read-only.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from jarvise.hermes_external.constants import SCHEMA_KIND, SCHEMA_VERSION
from jarvise.hermes_external.db import (
    ExternalRow,
    create_schema,
    insert_meta,
    insert_row,
    sqlite_uri,
)

logger = logging.getLogger(__name__)

_LOCK_NAME = "external_context.db.lock"
_PRIVATE_PREFIX = ".tmp-publish-"
_PRIVATE_DB_NAME = "external_context.db"
_LEDGER_NAME = "jarvise.db"
_CONTAINER_LEDGER = Path("/app/data/analytics/jarvise.db")
_SQLITE_HEADER = b"SQLite format 3\x00"


class _PublishBusy(Exception):
    """Another publisher holds the snapshot lock."""


class _LockRefused(Exception):
    """The lock path is a symlink or cannot be opened without following one."""


class _IdentityMismatch(Exception):
    """The existing file is not this external store."""


def publish_external_snapshot(
    path: Path,
    updates: Sequence[ExternalRow],
    *,
    now_ms: int,
) -> dict[str, Any]:
    """Atomically replace ``path`` with a DELETE-journal database.

    Prior rows are copied from the current file when it is this store. ``updates``
    replace rows of the same kind. Kinds that are not in ``updates`` stay.
    An existing file that is not this store, and any trading-ledger path, is
    left untouched. A symlinked destination directory is refused before any open.
    """
    if os.path.islink(path.parent):
        logger.warning("external snapshot reason=lock_refused")
        return {"ok": False, "error": "lock_refused"}
    try:
        refusal = _refuse_destination(path)
    except OSError:
        return _io_result(False)
    if refusal is not None:
        if refusal == "sqlite_error":
            logger.warning("external snapshot reason=sqlite_error type=sqlite3.Error")
        else:
            logger.warning("external snapshot reason=%s", refusal)
        return {"ok": False, "error": refusal}
    out_dir = path.parent
    if os.path.islink(out_dir):
        logger.warning("external snapshot reason=lock_refused")
        return {"ok": False, "error": "lock_refused"}
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return _io_result(False)
    if os.path.islink(out_dir):
        logger.warning("external snapshot reason=lock_refused")
        return {"ok": False, "error": "lock_refused"}
    final = path
    lock_path = out_dir / _LOCK_NAME
    try:
        with _snapshot_lock(out_dir, lock_path) as (still_held, dir_fd):
            return _publish(final, out_dir, dir_fd, updates, now_ms, still_held)
    except _PublishBusy:
        return {"ok": False, "error": "snapshot_busy"}
    except _LockRefused:
        return {"ok": False, "error": "lock_refused"}
    except OSError:
        return _io_result(False)


def _publish(
    final: Path,
    out_dir: Path,
    dir_fd: int,
    updates: Sequence[ExternalRow],
    now_ms: int,
    still_held: Callable[[], bool],
) -> dict[str, Any]:
    if not still_held():
        return {"ok": False, "error": "snapshot_busy"}
    try:
        prior_kind, prior_rows = _read_prior(final)
    except _IdentityMismatch:
        logger.warning("external snapshot reason=identity_mismatch")
        return {"ok": False, "error": "identity_mismatch"}
    except sqlite3.Error:
        logger.warning("external snapshot reason=sqlite_error type=sqlite3.Error")
        return {"ok": False, "error": "sqlite_error"}
    except OSError:
        return _io_result(False)
    if prior_kind is not None and prior_kind != SCHEMA_KIND:
        logger.warning("external snapshot reason=identity_mismatch")
        return {"ok": False, "error": "identity_mismatch"}
    if not still_held():
        return {"ok": False, "error": "snapshot_busy"}

    private: Path | None = None
    published = False
    try:
        private = _make_private_dir(out_dir, dir_fd)
        tmp, identity = _create_private_db(private)
        merged = _merge(prior_rows, updates)
        try:
            _write_temp(tmp, merged, now_ms)
        except sqlite3.Error:
            logger.warning("external snapshot reason=sqlite_error type=sqlite3.Error")
            return {"ok": False, "error": "sqlite_error"}
        _fsync_file(tmp)
        if os.path.islink(out_dir) or os.path.islink(private) or os.path.islink(tmp):
            logger.warning("external snapshot reason=lock_refused")
            return {"ok": False, "error": "lock_refused"}
        if not _temp_still_ours(tmp, identity) or not still_held():
            return {"ok": False, "error": "snapshot_busy"}
        os.replace(tmp, final)
        published = True
        _fsync_dir(out_dir)
        os.chmod(final, 0o644)
        _unlink_sidecars(final)
        return {"ok": True, "published_at_ms": now_ms, "path": str(final)}
    except _LockRefused:
        logger.warning("external snapshot reason=lock_refused")
        return {"ok": False, "error": "lock_refused"}
    except OSError:
        return _io_result(published)
    finally:
        if private is not None:
            _remove_private(private)


def _io_result(after_replace: bool) -> dict[str, Any]:
    """Credential-free I/O failure. The exception text is not logged."""
    reason = "io_error_after_replace" if after_replace else "io_error_before_replace"
    logger.warning("external snapshot reason=%s type=OSError", reason)
    return {"ok": False, "error": reason}


def _merge(prior: Sequence[ExternalRow], updates: Sequence[ExternalRow]) -> list[ExternalRow]:
    by_kind = {row.kind: row for row in prior}
    for row in updates:
        by_kind[row.kind] = row
    return list(by_kind.values())


def _write_temp(path: Path, rows: Sequence[ExternalRow], now_ms: int) -> None:
    """Open SQLite only on a regular file inside the private publish directory."""
    if not _inside_private_dir(path):
        raise _LockRefused
    conn = sqlite3.connect(path)
    try:
        create_schema(conn)
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).lower() != "delete":
            raise sqlite3.DatabaseError("journal mode")
        insert_meta(conn, published_at_ms=now_ms)
        for row in rows:
            insert_row(conn, row)
        conn.commit()
    finally:
        conn.close()


def _refuse_destination(path: Path) -> str | None:
    """Return a reason code when ``path`` must not be replaced. Does not write."""
    if _is_ledger_destination(path):
        return "ledger_refused"
    if not path.exists():
        return None
    try:
        _read_prior(path)
    except _IdentityMismatch:
        return "identity_mismatch"
    except sqlite3.Error:
        return "sqlite_error"
    return None


def _is_ledger_destination(path: Path) -> bool:
    names = {path.name}
    try:
        names.add(Path(os.path.realpath(path)).name)
    except OSError:
        pass
    if _LEDGER_NAME in names:
        return True
    try:
        destination = os.path.realpath(path)
    except OSError:
        return False
    for candidate in _ledger_candidates():
        try:
            if os.path.realpath(candidate) == destination:
                return True
        except OSError:
            continue
    return False


def _ledger_candidates() -> tuple[Path, ...]:
    found = [_CONTAINER_LEDGER]
    raw = (os.environ.get("JARVISE_DB") or "").strip()
    if raw:
        found.append(Path(raw))
    try:
        from jarvise.charts import analytics_db_path
    except ImportError:
        found.append(Path(__file__).resolve().parents[3] / "data" / "analytics" / _LEDGER_NAME)
    else:
        found.append(analytics_db_path())
    return tuple(found)


def _sqlite_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(16) == _SQLITE_HEADER
    except OSError:
        return False


def _read_prior(path: Path) -> tuple[str | None, list[ExternalRow]]:
    if not path.exists():
        return None, []
    if not path.is_file() or not _sqlite_file(path):
        raise _IdentityMismatch
    conn = _open_prior(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        if not _table_exists(conn, "schema_meta"):
            raise _IdentityMismatch
        kind_row = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
        version_row = conn.execute("SELECT value FROM schema_meta WHERE key = 'version'").fetchone()
        kind = None if kind_row is None else str(kind_row["value"])
        version = None if version_row is None else str(version_row["value"])
        if kind != SCHEMA_KIND or version != SCHEMA_VERSION:
            raise _IdentityMismatch
        if not _table_exists(conn, "external_rows"):
            return kind, []
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(external_rows)")}
        fetched_column = "fetched_at_ms" if "fetched_at_ms" in columns else "ingested_at_ms"
        if fetched_column not in columns:
            return kind, []
        rows: list[ExternalRow] = []
        selected = conn.execute("SELECT * FROM external_rows")
        for item in selected:
            payload = _payload(item["payload_json"])
            as_of = item["as_of_ms"] if "as_of_ms" in columns else None
            rows.append(
                ExternalRow(
                    kind=str(item["kind"]),
                    source=str(item["source"]),
                    payload=payload,
                    as_of_ms=None if as_of is None else int(as_of),
                    fetched_at_ms=int(item[fetched_column]),
                    stale=bool(item["stale"]),
                )
            )
        return kind, rows
    finally:
        conn.close()


def _open_prior(path: Path) -> sqlite3.Connection:
    """Read-only immutable open. A failure must not create a writable fallback."""
    return sqlite3.connect(sqlite_uri(path, immutable=True), uri=True)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _payload(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _unlink_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            sidecar.unlink()
        except OSError:
            pass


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


def _descriptor_still_bound(fd: int, path: Path) -> bool:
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


def _temp_still_ours(path: Path, identity: os.stat_result) -> bool:
    try:
        current = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    if stat.S_ISLNK(current.st_mode):
        return False
    return current.st_ino == identity.st_ino and current.st_dev == identity.st_dev


def _acquire_dir_lock(out_dir: Path) -> int:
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
            raise _PublishBusy from None
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise _PublishBusy from None
            raise
        if not _descriptor_still_bound(fd, out_dir):
            raise _PublishBusy
        return fd
    except Exception:  # noqa: BLE001 — release the directory lock, then re-raise
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
        raise


def _make_private_dir(out_dir: Path, dir_fd: int) -> Path:
    """Create the per-run directory. A symlink destination is refused."""
    if os.path.islink(out_dir):
        raise _LockRefused
    try:
        held = os.fstat(dir_fd)
    except OSError:
        raise
    if not stat.S_ISDIR(held.st_mode):
        raise _LockRefused
    private = Path(tempfile.mkdtemp(dir=out_dir, prefix=_PRIVATE_PREFIX))
    try:
        if os.path.islink(private):
            raise _LockRefused
        os.chmod(private, 0o700, follow_symlinks=False)
        mode = stat.S_IMODE(os.lstat(private).st_mode) & 0o777
        if os.path.islink(private) or mode != 0o700:
            raise OSError(errno.EPERM, "private dir mode")
    except Exception:  # noqa: BLE001 — drop the private dir, then re-raise
        _remove_private(private)
        raise
    return private


def _create_private_db(private: Path) -> tuple[Path, os.stat_result]:
    """Create the database file without following a symlink at that name."""
    if os.path.islink(private):
        raise _LockRefused
    path = private / _PRIVATE_DB_NAME
    if os.path.islink(path):
        raise _LockRefused
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o644)
    except OSError as exc:
        if exc.errno in (errno.EEXIST, errno.ELOOP):
            raise _LockRefused from None
        raise
    try:
        identity = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    os.close(fd)
    if not _inside_private_dir(path) or not _temp_still_ours(path, identity):
        raise _LockRefused
    return path, identity


def _inside_private_dir(path: Path) -> bool:
    """True when ``path`` is a regular file whose parent is our private directory."""
    parent = path.parent
    if os.path.islink(path) or os.path.islink(parent):
        return False
    if not parent.name.startswith(_PRIVATE_PREFIX):
        return False
    try:
        parent_stat = os.lstat(parent)
        file_stat = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(parent_stat.st_mode) or not stat.S_ISREG(file_stat.st_mode):
        return False
    try:
        if os.path.realpath(parent) != os.path.realpath(path.parent):
            return False
        if os.path.dirname(os.path.realpath(path)) != os.path.realpath(parent):
            return False
    except OSError:
        return False
    return True


def _remove_private(path: Path) -> None:
    """Drop the private directory. A symlink is unlinked and not followed."""
    try:
        if os.path.islink(path):
            path.unlink()
            return
        shutil.rmtree(path)
    except OSError:
        return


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
            raise _PublishBusy from None
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise _PublishBusy from None
            raise
        if not _descriptor_still_bound(fd, lock_path):
            raise _PublishBusy
        return fd
    except Exception:  # noqa: BLE001 — release the lock file, then re-raise
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
        raise


@contextlib.contextmanager
def _snapshot_lock(out_dir: Path, lock_path: Path) -> Iterator[tuple[Callable[[], bool], int]]:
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
            except _PublishBusy as exc:
                error = exc
                fd = None
        if fd is None:
            if isinstance(error, _LockRefused):
                raise error
            raise _PublishBusy from error
        held_fd = fd
        try:

            def still_held() -> bool:
                return _descriptor_still_bound(dir_fd, out_dir) and _descriptor_still_bound(
                    held_fd, lock_path
                )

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
