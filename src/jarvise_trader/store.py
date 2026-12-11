"""SQLite store for Hermes trader klines and market snapshots.

The default file is ``./data/hermes/market.sqlite``. A file name that
contains ``jarvise`` or ends in ``.db`` is refused, on the given path and
on the resolved path. An existing non-empty file must already be a trader
store, and a hard link is refused. The open binds SQLite by reading that
connection before any write. Pathname identity is defence in depth. This
module does not attach another database and does not create partner or
account tables.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Self

from jarvise_trader.filter import FilterError, assert_no_forbidden, decimal_text, ohlc_consistent
from jarvise_trader.sources import (
    ALLOWED_STORE_SOURCES,
    INTERVAL_MS,
    SourceError,
    require_closed_bar,
    require_symbol,
)

DEFAULT_STORE_DIR = Path("data/hermes")
DEFAULT_STORE_NAME = "market.sqlite"
_SNAPSHOT_ID = re.compile(r"[a-f0-9]{64}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS klines (
    source TEXT NOT NULL,
    symbol TEXT NOT NULL,
    interval TEXT NOT NULL,
    open_time INTEGER NOT NULL,
    close_time INTEGER NOT NULL,
    open TEXT NOT NULL,
    high TEXT NOT NULL,
    low TEXT NOT NULL,
    close TEXT NOT NULL,
    volume TEXT NOT NULL,
    PRIMARY KEY (source, symbol, interval, open_time)
);
CREATE TABLE IF NOT EXISTS market_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    as_of_ms INTEGER NOT NULL,
    body TEXT NOT NULL,
    stored_ms INTEGER NOT NULL
);
"""
_UPSERT_KLINE = """
INSERT INTO klines (
    source, symbol, interval, open_time, close_time, open, high, low, close, volume
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(source, symbol, interval, open_time) DO UPDATE SET
    close_time = excluded.close_time,
    open = excluded.open,
    high = excluded.high,
    low = excluded.low,
    close = excluded.close,
    volume = excluded.volume
"""
_INSERT_KLINE = """
INSERT INTO klines (
    source, symbol, interval, open_time, close_time, open, high, low, close, volume
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_UPSERT_SNAPSHOT = """
INSERT INTO market_snapshots(snapshot_id, as_of_ms, body, stored_ms)
VALUES (?, ?, ?, ?)
ON CONFLICT(snapshot_id) DO UPDATE SET
    as_of_ms = excluded.as_of_ms,
    body = excluded.body,
    stored_ms = excluded.stored_ms
"""


class TraderStoreError(ValueError):
    """Store refused a path or a write. The message does not include row values."""


@dataclass(frozen=True, slots=True)
class ClosedBar:
    """One cached closed kline. Prices are decimal text, not floats."""

    source: str
    symbol: str
    interval: str
    open_time: int
    close_time: int
    open: str
    high: str
    low: str
    close: str
    volume: str


def default_store_path() -> Path:
    """Return ``data/hermes/market.sqlite`` relative to the process cwd."""
    return DEFAULT_STORE_DIR / DEFAULT_STORE_NAME


def open_default_store() -> TraderStore:
    """Create the default store directory and open ``market.sqlite``."""
    return open_trader_store(default_store_path())


def open_trader_store(path: str | Path) -> TraderStore:
    """Open a trader SQLite file. Foreign and linked files are not written."""
    given = Path(path).expanduser()
    _refuse_store_name(given)
    if _optional_flag("O_NOFOLLOW") == 0:
        _refuse_link(given)
    resolved = given.resolve()
    _refuse_store_name(resolved)
    if _optional_flag("O_NOFOLLOW") == 0:
        _refuse_link(resolved)
    if resolved.exists():
        return _open_existing(resolved)
    return _create_new(resolved)


def _before_writable_open(path: Path) -> None:
    """Test hook between the marker probe and the writable open."""
    del path


def _before_exclusive_create(path: Path) -> None:
    """Test hook after the exists-check and before the exclusive create."""
    del path


def _before_verified_connect(path: Path) -> None:
    """Test hook after the descriptor check and before SQLite connects."""
    del path


def _create_new(resolved: Path) -> TraderStore:
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        _before_exclusive_create(resolved)
        _refuse_link(resolved)
        fd = os.open(resolved, _open_mode(create=True), 0o644)
    except OSError:
        raise TraderStoreError("unable to open trader store") from None
    try:
        created = os.fstat(fd)
        try:
            after = os.lstat(resolved)
        except OSError:
            raise TraderStoreError("unable to open trader store") from None
        if _is_link_or_reparse(created) or _is_link_or_reparse(after):
            raise TraderStoreError("unable to open trader store")
        if not _same_identity(created, after):
            raise TraderStoreError("unable to open trader store")
        conn = _connect_verified(resolved, created, fresh=True)
    finally:
        os.close(fd)
    return _finish_open(conn, resolved)


def _open_existing(resolved: Path) -> TraderStore:
    if not resolved.is_file():
        raise TraderStoreError("unable to open trader store")
    try:
        before = os.lstat(resolved)
    except OSError:
        raise TraderStoreError("unable to open trader store") from None
    if _is_link_or_reparse(before) or not stat.S_ISREG(before.st_mode):
        raise TraderStoreError("unable to open trader store")
    if before.st_nlink > 1:
        raise TraderStoreError("refusing_hard_link")
    fresh = before.st_size == 0
    if not fresh:
        _require_trader_marker(resolved)
    _before_writable_open(resolved)
    try:
        fd = os.open(resolved, _open_mode(create=False))
    except OSError:
        raise TraderStoreError("refusing_foreign_store") from None
    try:
        opened = os.fstat(fd)
        try:
            after = os.lstat(resolved)
        except OSError:
            raise TraderStoreError("refusing_foreign_store") from None
        if _is_link_or_reparse(opened) or _is_link_or_reparse(after):
            raise TraderStoreError("refusing_foreign_store")
        if not _same_identity(before, opened):
            raise TraderStoreError("refusing_foreign_store")
        if not _same_identity(opened, after):
            raise TraderStoreError("refusing_foreign_store")
        conn = _connect_verified(resolved, opened, fresh=fresh)
    finally:
        os.close(fd)
    return _finish_open(conn, resolved)


def _sqlite_connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(os.fspath(path))


def _connect_verified(path: Path, opened: os.stat_result, *, fresh: bool) -> sqlite3.Connection:
    """Return the connection bound to the file opened at ``path``.

    The binding control is this connection's content, read here before any
    write. An existing database must already have ``schema_meta.kind =
    hermes_trader_market``. A file this open just created must be empty: no
    user objects, ``PRAGMA user_version`` 0, and ``PRAGMA page_count`` 0 or
    1. Otherwise the connection is closed and the open is refused. The
    pathname identity stat below is defence in depth. A swap during
    ``sqlite3.connect`` that is restored before that stat can pass the stat
    while this connection still holds the other database.
    """
    _before_verified_connect(path)
    try:
        conn = _sqlite_connect(path)
    except sqlite3.Error:
        raise TraderStoreError("unable to open trader store") from None
    try:
        _assert_bound_content(conn, fresh=fresh)
        current = os.lstat(path)
    except TraderStoreError:
        conn.close()
        raise
    except OSError:
        conn.close()
        raise TraderStoreError("refusing_foreign_store") from None
    if _is_link_or_reparse(current):
        conn.close()
        raise TraderStoreError("refusing_foreign_store")
    if not _same_identity(opened, current):
        conn.close()
        raise TraderStoreError("refusing_foreign_store")
    return conn


def _finish_open(conn: sqlite3.Connection, path: Path) -> TraderStore:
    conn.row_factory = sqlite3.Row
    store = TraderStore(conn, path)
    try:
        store.ensure_schema()
    except Exception:
        conn.close()
        raise
    return store


def _same_identity(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        stat.S_ISREG(after.st_mode)
        and after.st_dev == before.st_dev
        and after.st_ino == before.st_ino
        and after.st_nlink == before.st_nlink
        and after.st_nlink <= 1
    )


def _optional_flag(name: str) -> int:
    flag = getattr(os, name, 0)
    if type(flag) is not int:
        return 0
    return flag


def _open_mode(*, create: bool) -> int:
    flags = os.O_RDWR | _optional_flag("O_NOFOLLOW") | _optional_flag("O_BINARY")
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    return flags


_REPARSE_POINT = 0x400


def _is_link_or_reparse(info: os.stat_result) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    if type(attributes) is not int:
        return False
    marker = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", _REPARSE_POINT)
    if type(marker) is not int:
        marker = _REPARSE_POINT
    return (attributes & marker) != 0


def _refuse_link(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        raise TraderStoreError("unable to open trader store") from None
    if _is_link_or_reparse(info):
        raise TraderStoreError("unable to open trader store")


def _assert_bound_content(conn: sqlite3.Connection, *, fresh: bool) -> None:
    if fresh:
        if _has_user_objects(conn):
            raise TraderStoreError("refusing_foreign_store")
        version = _read_pragma(conn, "user_version")
        pages = _read_pragma(conn, "page_count")
        if version != 0 or pages not in (0, 1):
            raise TraderStoreError("refusing_foreign_store")
        return
    row = _kind_row(conn)
    if row is None or row[0] != "hermes_trader_market":
        raise TraderStoreError("refusing_foreign_store")


def _read_pragma(conn: sqlite3.Connection, name: str) -> int:
    if name == "user_version":
        statement = "PRAGMA user_version"
    elif name == "page_count":
        statement = "PRAGMA page_count"
    else:
        raise TraderStoreError("refusing_foreign_store")
    try:
        row = conn.execute(statement).fetchone()
    except sqlite3.Error:
        raise TraderStoreError("refusing_foreign_store") from None
    if row is None or type(row[0]) is not int:
        raise TraderStoreError("refusing_foreign_store")
    return row[0]


class TraderStore:
    """Kline cache and snapshot documents. Use as a context manager."""

    def __init__(self, conn: sqlite3.Connection, path: Path) -> None:
        self._conn: sqlite3.Connection | None = conn
        self.path = path

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            conn.close()

    def ensure_schema(self) -> None:
        conn = self._require_open()
        if _has_user_objects(conn):
            row = _kind_row(conn)
            if row is None or row[0] != "hermes_trader_market":
                raise TraderStoreError("refusing_foreign_store")
        conn.executescript(_SCHEMA)
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
        if row is None or row[0] != "hermes_trader_market":
            # Unreachable after the pre-DDL check: executescript does not insert a foreign kind.
            if row is not None:
                raise TraderStoreError("refusing_foreign_store")
            conn.execute("INSERT INTO schema_meta(key, value) VALUES('kind', 'hermes_trader_market')")
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES('version', '1') ON CONFLICT(key) DO NOTHING"
            )
            conn.execute("PRAGMA user_version = 1")
        conn.commit()

    def table_names(self) -> tuple[str, ...]:
        conn = self._require_open()
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return tuple(str(row["name"]) for row in rows)

    def upsert_klines(self, bars: Sequence[ClosedBar], *, observed_ms: int) -> int:
        """Insert or replace bars already closed at ``observed_ms``.

        A forming bar, or any bad bar, rolls the whole batch back.
        ``observed_ms`` is required and has no default.
        """
        self._require_open()
        observed = _require_observed_ms(observed_ms)
        if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
            raise TraderStoreError("bars_type")
        conn = self._require_open()
        count = 0
        with conn:
            for bar in bars:
                conn.execute(_UPSERT_KLINE, _checked_row(bar, observed))
                count += 1
        return count

    def insert_or_ignore_klines(self, bars: Sequence[ClosedBar], *, observed_ms: int) -> int:
        """Insert closed bars. An identical row is a no-op. A different row aborts the batch.

        Validation matches ``upsert_klines`` (``_checked_row``). The conflict
        error names source, symbol, interval, and open_time. Prices are not
        included. The transaction rolls back, so earlier rows in the same
        batch are not kept. This method does not replace an existing row.
        """
        self._require_open()
        observed = _require_observed_ms(observed_ms)
        if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
            raise TraderStoreError("bars_type")
        checked = tuple(_checked_row(bar, observed) for bar in bars)
        conn = self._require_open()
        inserted = 0
        with conn:
            for row in checked:
                existing = conn.execute(
                    """
                    SELECT source, symbol, interval, open_time, close_time, open, high, low, close, volume
                    FROM klines
                    WHERE source = ? AND symbol = ? AND interval = ? AND open_time = ?
                    """,
                    row[:4],
                ).fetchone()
                if existing is None:
                    conn.execute(_INSERT_KLINE, row)
                    inserted += 1
                    continue
                current = (
                    existing["source"],
                    existing["symbol"],
                    existing["interval"],
                    existing["open_time"],
                    existing["close_time"],
                    existing["open"],
                    existing["high"],
                    existing["low"],
                    existing["close"],
                    existing["volume"],
                )
                if current != row:
                    raise TraderStoreError(
                        f"kline_conflict source={row[0]} symbol={row[1]} interval={row[2]} open_time={row[3]}"
                    )
        return inserted

    def get_klines(
        self,
        source: str,
        symbol: str,
        interval: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> tuple[ClosedBar, ...]:
        """Return cached bars for one series, ordered by open time."""
        conn = self._require_open()
        rows = conn.execute(
            """
            SELECT source, symbol, interval, open_time, close_time, open, high, low, close, volume
            FROM klines
            WHERE source = ? AND symbol = ? AND interval = ?
              AND (? IS NULL OR open_time >= ?)
              AND (? IS NULL OR open_time <= ?)
            ORDER BY open_time ASC
            """,
            (source, symbol, interval, start_ms, start_ms, end_ms, end_ms),
        ).fetchall()
        return tuple(_bar_from_row(row) for row in rows)

    def save_snapshot(
        self,
        snapshot_id: str,
        as_of_ms: int,
        body: Mapping[str, object],
        stored_ms: int,
    ) -> None:
        """Upsert a snapshot document. Forbidden fields are not written."""
        text = _snapshot_text(snapshot_id, as_of_ms, body, stored_ms)
        conn = self._require_open()
        with conn:
            conn.execute(_UPSERT_SNAPSHOT, (snapshot_id, as_of_ms, text, stored_ms))

    def write_snapshot_and_klines(
        self,
        snapshot_id: str,
        as_of_ms: int,
        body: Mapping[str, object],
        stored_ms: int,
        bars: Sequence[ClosedBar],
        *,
        observed_ms: int,
    ) -> None:
        """Write one snapshot and its klines in a single transaction.

        Each bar must already be closed at ``observed_ms``. Callers pass the
        snapshot ``as_of_ms``. The keyword is required and has no default.
        """
        text = _snapshot_text(snapshot_id, as_of_ms, body, stored_ms)
        observed = _require_observed_ms(observed_ms)
        if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
            raise TraderStoreError("bars_type")
        checked = tuple(_checked_row(bar, observed) for bar in bars)
        conn = self._require_open()
        with conn:
            conn.execute(_UPSERT_SNAPSHOT, (snapshot_id, as_of_ms, text, stored_ms))
            for row in checked:
                conn.execute(_UPSERT_KLINE, row)

    def load_snapshot(self, snapshot_id: str) -> dict[str, object]:
        """Return a stored snapshot body. Missing and forbidden rows are errors."""
        conn = self._require_open()
        if _SNAPSHOT_ID.fullmatch(snapshot_id) is None:
            raise TraderStoreError("snapshot_id")
        row = conn.execute(
            "SELECT body FROM market_snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        if row is None:
            raise TraderStoreError("snapshot_not_found")
        try:
            parsed = json.loads(str(row["body"]))
        except json.JSONDecodeError:
            raise TraderStoreError("snapshot_body") from None
        if not isinstance(parsed, dict):
            raise TraderStoreError("snapshot_body")
        try:
            assert_no_forbidden(parsed)
        except FilterError:
            raise TraderStoreError("forbidden_field") from None
        _require_snapshot_body(parsed)
        return parsed

    def _require_open(self) -> sqlite3.Connection:
        if self._conn is None:
            raise TraderStoreError("closed")
        return self._conn


def _snapshot_text(
    snapshot_id: str,
    as_of_ms: int,
    body: Mapping[str, object],
    stored_ms: int,
) -> str:
    if _SNAPSHOT_ID.fullmatch(snapshot_id) is None:
        raise TraderStoreError("snapshot_id")
    if isinstance(as_of_ms, bool) or not isinstance(as_of_ms, int):
        raise TraderStoreError("bad_time")
    if isinstance(stored_ms, bool) or not isinstance(stored_ms, int):
        raise TraderStoreError("bad_time")
    if not isinstance(body, Mapping):
        raise TraderStoreError("snapshot_body")
    try:
        assert_no_forbidden(body)
    except FilterError:
        raise TraderStoreError("forbidden_field") from None
    _require_snapshot_body(body)
    try:
        return json.dumps(
            body,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError):
        raise TraderStoreError("snapshot_body") from None


def _require_snapshot_body(body: object) -> None:
    """Closed allowlist from ``snapshot.py``. Imported lazily to avoid a cycle."""
    from jarvise_trader.snapshot import SnapshotError, assert_snapshot_body

    try:
        assert_snapshot_body(body)
    except SnapshotError:
        raise TraderStoreError("snapshot_body") from None


def _refuse_store_name(path: Path) -> None:
    name = path.name.lower()
    if "jarvise" in name:
        raise TraderStoreError("refusing_jarvise_name")
    if name.endswith(".db"):
        raise TraderStoreError("refusing_db_suffix")


_SQLITE_MAGIC = b"SQLite format 3\x00"


def _require_trader_marker(path: Path) -> None:
    """Refuse a foreign file without creating SQLite sidecars.

    WAL databases and files that already have a journal sidecar are refused
    from the header and directory listing. Anything else is read with
    ``immutable=1``, which does not create ``-wal``, ``-shm``, or ``-journal``.
    """
    try:
        with path.open("rb") as handle:
            header = handle.read(100)
    except OSError:
        raise TraderStoreError("refusing_foreign_store") from None
    if len(header) < 100 or not header.startswith(_SQLITE_MAGIC):
        raise TraderStoreError("refusing_foreign_store")
    # File-format write/read version 2 is WAL. Opening it can create sidecars.
    if header[18] == 2 or header[19] == 2:
        raise TraderStoreError("refusing_foreign_store")
    text = os.fspath(path)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.exists(text + suffix):
            raise TraderStoreError("refusing_foreign_store")
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        raise TraderStoreError("refusing_foreign_store") from None
    try:
        try:
            row = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
        except sqlite3.Error:
            raise TraderStoreError("refusing_foreign_store") from None
        if row is None or row[0] != "hermes_trader_market":
            raise TraderStoreError("refusing_foreign_store")
    finally:
        conn.close()


def _has_user_objects(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%'
              AND type IN ('table', 'index', 'view', 'trigger')
            LIMIT 1
            """
        ).fetchone()
    except sqlite3.Error:
        raise TraderStoreError("refusing_foreign_store") from None
    return row is not None


def _kind_row(conn: sqlite3.Connection) -> sqlite3.Row | tuple[object, ...] | None:
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
        ).fetchone()
    except sqlite3.Error:
        raise TraderStoreError("refusing_foreign_store") from None
    if found is None:
        return None
    try:
        return conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
    except sqlite3.Error:
        raise TraderStoreError("refusing_foreign_store") from None


def _require_observed_ms(observed_ms: object) -> int:
    if type(observed_ms) is not int or observed_ms < 0:
        raise TraderStoreError("bad_time")
    return observed_ms


def _checked_row(bar: object, observed_ms: int) -> tuple[object, ...]:
    if not isinstance(bar, ClosedBar):
        raise TraderStoreError("bad_bar")
    if bar.source not in ALLOWED_STORE_SOURCES:
        raise TraderStoreError("undeclared_source")
    if bar.interval not in INTERVAL_MS:
        raise TraderStoreError("undeclared_interval")
    try:
        symbol = require_symbol(bar.symbol)
        open_time, close_time = require_closed_bar(
            bar.open_time,
            bar.close_time,
            bar.interval,
            observed_ms,
        )
        open_text = decimal_text(bar.open)
        high_text = decimal_text(bar.high)
        low_text = decimal_text(bar.low)
        close_text = decimal_text(bar.close)
        volume_text = decimal_text(bar.volume)
    except SourceError as exc:
        code = str(exc)
        if code in {"misaligned_open", "bad_close_time", "bar_not_closed"}:
            raise TraderStoreError(code) from None
        raise TraderStoreError("bad_bar") from None
    except FilterError:
        raise TraderStoreError("bad_bar") from None
    if not ohlc_consistent(
        Decimal(open_text),
        Decimal(high_text),
        Decimal(low_text),
        Decimal(close_text),
    ):
        raise TraderStoreError("bad_price")
    return (
        bar.source,
        symbol,
        bar.interval,
        open_time,
        close_time,
        open_text,
        high_text,
        low_text,
        close_text,
        volume_text,
    )


def _exact_ms(value: object) -> int:
    """Accept only a Python int. Bools, floats, and text are not timestamps."""
    if type(value) is not int:
        raise TraderStoreError("bad_time")
    return value


def _bar_from_row(row: sqlite3.Row) -> ClosedBar:
    return ClosedBar(
        source=str(row["source"]),
        symbol=str(row["symbol"]),
        interval=str(row["interval"]),
        open_time=_exact_ms(row["open_time"]),
        close_time=_exact_ms(row["close_time"]),
        open=str(row["open"]),
        high=str(row["high"]),
        low=str(row["low"]),
        close=str(row["close"]),
        volume=str(row["volume"]),
    )
