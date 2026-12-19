"""Allowlisted context snapshot: streamed columns, bounded rows, atomic rename."""

from __future__ import annotations

import fcntl
import inspect
import os
import re
import sqlite3
import stat
import threading
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

import pytest

import jarvise.context_snapshot as snapshot_mod
import jarvise_context_mcp.queries as queries_mod
from jarvise.context_snapshot import (
    COLUMN_ALLOWLIST,
    HISTORY_ROWS,
    LEDGER_TABLES,
    PROJECTION_TABLES,
    SCAN_TABLES,
    write_context_snapshot,
)
from jarvise.jobs import JobHandler, run_context_snapshot
from jarvise_assist.market_scan import _SCAN_SCHEMA
from jarvise_assist.quick_scan import _SCHEMA as _QUICK_SCAN_SCHEMA
from jarvise_context_mcp.queries import ContextTools
from jarvise_context_mcp.snapshot_store import SnapshotStore
from jarvise_ingest.db import open_db, record_membership, upsert_order_book

_QUERIES_PATH = Path(__file__).resolve().parents[1] / "src" / "jarvise_context_mcp" / "queries.py"
_SQL_BLOCK = re.compile(r'"""(.*?)"""', re.DOTALL)
_FROM_TABLE = re.compile(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
_IDENT = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")
_SQL_WORDS = frozenset(
    {
        "select",
        "from",
        "where",
        "and",
        "or",
        "order",
        "by",
        "desc",
        "asc",
        "limit",
        "in",
        "is",
        "null",
        "not",
        "as",
        "on",
        "join",
        "group",
        "having",
        "distinct",
        "case",
        "when",
        "then",
        "else",
        "end",
    }
)
_ROW_READS = (
    ("order_book_microstructure", re.compile(r'\bbook\["([A-Za-z_][A-Za-z0-9_]*)"\]')),
    ("market_technicals", re.compile(r'\bcandle\["([A-Za-z_][A-Za-z0-9_]*)"\]')),
    ("analysis_output", re.compile(r'\banalysis\["([A-Za-z_][A-Za-z0-9_]*)"\]')),
)


def _columns_read_by_queries() -> dict[str, set[str]]:
    """Column names queries.py selects or reads off a row, keyed by ledger table."""
    source = _QUERIES_PATH.read_text(encoding="utf-8")
    found: dict[str, set[str]] = {}
    for block in _SQL_BLOCK.findall(source):
        table_match = _FROM_TABLE.search(block)
        if table_match is None:
            continue
        table = table_match.group(1)
        columns = {
            ident for ident in _IDENT.findall(block) if ident.lower() not in _SQL_WORDS and ident != table
        }
        found.setdefault(table, set()).update(columns)
    for table, pattern in _ROW_READS:
        found.setdefault(table, set()).update(pattern.findall(source))
    return found


def _ledger_columns(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    return {
        table: {str(info[1]) for info in conn.execute(f'PRAGMA table_info("{table}")')} for table in tables
    }


def _source(path: Path, *, stamp: int = 1_700_000_000_000) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE universe_membership (symbol TEXT, listed_at INTEGER, delisted_at INTEGER);
        CREATE TABLE market_technicals (
            symbol TEXT, timestamp INTEGER, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL,
            atr_14 REAL, rsi_14 REAL, ema_20 REAL, ema_200 REAL
        );
        CREATE TABLE analysis_output (
            symbol TEXT, timestamp INTEGER, timeframe TEXT,
            regime_state TEXT, action TEXT, confidence_score REAL,
            size_pct_equity REAL, invalidation_price REAL, thesis TEXT
        );
        CREATE TABLE derivatives_analytics (
            symbol TEXT, timestamp INTEGER, ingested_at INTEGER,
            funding_rate REAL, open_interest_usd REAL
        );
        CREATE TABLE macro_onchain_sentiment (
            timestamp INTEGER, btc_dominance_pct REAL,
            global_market_cap_usd REAL, fear_greed_index REAL
        );
        CREATE TABLE order_book_microstructure (
            symbol TEXT, timestamp INTEGER, bid_ask_spread REAL,
            bid_depth_1pct_usd REAL, ask_depth_1pct_usd REAL, order_id TEXT
        );
        CREATE TABLE paper_orders (id TEXT, qty REAL);
        """
    )
    conn.execute(
        "INSERT INTO universe_membership VALUES ('BTCUSDT', 0, NULL)",
    )
    conn.execute(
        "INSERT INTO market_technicals VALUES ('BTCUSDT', ?, '4h', 1, 2, 0.5, 1.5, 10, 1, 50, 1, 2)",
        (stamp,),
    )
    conn.execute(
        """
        INSERT INTO analysis_output VALUES (
            'BTCUSDT', ?, '4h', 'trend_up', 'FLAT', 0.4, 0.424242, 111.5, 'do not copy'
        )
        """,
        (stamp,),
    )
    conn.execute(
        "INSERT INTO derivatives_analytics VALUES ('BTC', ?, ?, 0.0001, 10)",
        (stamp, stamp),
    )
    conn.execute(
        "INSERT INTO macro_onchain_sentiment VALUES (?, 54.0, 1000.0, 40)",
        (stamp,),
    )
    conn.execute(
        "INSERT INTO order_book_microstructure VALUES ('BTCUSDT', ?, 0.02, 777777.5, 777777.5, 'SENTINEL-ORDER-77')",
        (stamp,),
    )
    conn.execute("INSERT INTO paper_orders VALUES ('SENTINEL-ORDER-77', 3)")
    conn.commit()
    conn.close()


def test_snapshot_copies_allowlisted_columns_only(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    live = sqlite3.connect(src)
    live.execute("INSERT INTO paper_orders VALUES (?, 3)", ("NOT-IN-SNAPSHOT-" + ("Z" * 50_000),))
    live.commit()
    live.close()
    dest = tmp_path / "hermes-context"
    result = write_context_snapshot(
        source=src, dest_dir=dest, now_ms=1_700_000_100_000, universe_id="paper_core"
    )
    assert result["ok"] is True
    final = dest / "context.db"
    assert final.is_file()
    assert not (dest / "context.db.tmp").exists()
    assert not (dest / "context.db-wal").exists()
    assert stat_mode(final) == 0o644
    raw = final.read_bytes()
    assert b"NOT-IN-SNAPSHOT-" not in raw
    assert b"SENTINEL-ORDER-77" not in raw
    assert b"do not copy" not in raw
    copied = sqlite3.connect(final)
    names = {row[0] for row in copied.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "paper_orders" not in names
    assert "context_meta" in names
    for table, columns in COLUMN_ALLOWLIST.items():
        found = [row[1] for row in copied.execute(f"PRAGMA table_info({table})")]
        assert found == list(columns)
    regime = copied.execute("SELECT regime_state, action FROM analysis_output").fetchone()
    assert regime == ("trend_up", "FLAT")
    meta = dict(copied.execute("SELECT key, value FROM context_meta"))
    assert meta["snapshot_ts_ms"] == "1700000100000"
    assert meta["schema_version"] == "v1"
    assert meta["universe_id"] == "paper_core"
    copied.close()
    live = sqlite3.connect(src)
    kept = live.execute("SELECT size_pct_equity, thesis FROM analysis_output").fetchone()
    assert kept == (0.424242, "do not copy")
    live.close()


def test_snapshot_keeps_latest_rows_and_skips_a_full_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "jarvise.db"
    _source(src, stamp=1_000)
    live = sqlite3.connect(src)
    for index in range(HISTORY_ROWS + 4):
        live.execute(
            "INSERT INTO market_technicals VALUES ('BTCUSDT', ?, '4h', 1, 2, 0.5, 1.5, 10, 1, 50, 1, 2)",
            (2_000 + index,),
        )
    live.execute(
        "INSERT INTO market_technicals VALUES ('BTCUSDT', 50, '1h', 1, 2, 0.5, 1.5, 10, 1, 50, 1, 2)"
    )
    live.execute(
        "INSERT INTO market_technicals VALUES ('ETHUSDT', 80, '4h', 1, 2, 0.5, 1.5, 10, 1, 50, 1, 2)"
    )
    now = 5_000
    for index in range(HISTORY_ROWS):
        live.execute(
            "INSERT INTO derivatives_analytics VALUES ('BTC', ?, ?, 0.2, 9)",
            (now + 10 + index, now),
        )
    for index in range(HISTORY_ROWS + 2):
        live.execute(
            "INSERT INTO macro_onchain_sentiment VALUES (?, 1, 2, 3)",
            (100 + index,),
        )
    live.execute(
        "INSERT INTO universe_membership VALUES ('FUTURE', ?, NULL)",
        (now + 1,),
    )
    live.commit()
    live.close()

    real_connect = sqlite3.connect

    def guard(database: str, *args: object, **kwargs: object) -> sqlite3.Connection:
        assert database != ":memory:"
        assert "mode=memory" not in str(database)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", guard)
    module_source = inspect.getsource(snapshot_mod)
    assert ".backup(" not in module_source
    assert ":memory:" not in module_source
    dest = tmp_path / "bounded"
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=now)
    assert result["ok"] is True
    seen = sqlite3.connect(dest / "context.db")
    btc_4h = seen.execute(
        "SELECT timestamp FROM market_technicals WHERE symbol='BTCUSDT' AND timeframe='4h' ORDER BY timestamp"
    ).fetchall()
    assert len(btc_4h) == HISTORY_ROWS
    assert btc_4h[0][0] == 2_000 + 4
    assert btc_4h[-1][0] == 2_000 + HISTORY_ROWS + 3
    assert seen.execute(
        "SELECT timestamp FROM market_technicals WHERE symbol='BTCUSDT' AND timeframe='1h'"
    ).fetchone() == (50,)
    assert seen.execute("SELECT timestamp FROM market_technicals WHERE symbol='ETHUSDT'").fetchone() == (80,)
    deriv = seen.execute("SELECT timestamp FROM derivatives_analytics ORDER BY timestamp").fetchall()
    assert deriv == [(1_000,)]
    macros = seen.execute("SELECT timestamp FROM macro_onchain_sentiment ORDER BY timestamp").fetchall()
    assert len(macros) == HISTORY_ROWS
    assert macros[0][0] == 103
    assert macros[-1][0] == 1_000
    symbols = {row[0] for row in seen.execute("SELECT symbol FROM universe_membership")}
    assert "FUTURE" not in symbols
    assert "BTCUSDT" in symbols
    seen.close()


def test_failed_rename_leaves_the_previous_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    first = write_context_snapshot(source=src, dest_dir=dest, now_ms=1)
    assert first["ok"] is True
    real = os.replace

    def boom(src_name: str, dst_name: str) -> None:
        raise OSError("rename refused")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="rename refused"):
        write_context_snapshot(source=src, dest_dir=dest, now_ms=2)
    monkeypatch.setattr(os, "replace", real)
    seen = sqlite3.connect(dest / "context.db")
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "1"
    second = write_context_snapshot(source=src, dest_dir=dest, now_ms=2)
    assert second["ok"] is True
    seen = sqlite3.connect(dest / "context.db")
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "2"
    assert not (dest / "context.db.tmp").exists()


def test_missing_source_does_not_create_a_snapshot(tmp_path: Path) -> None:
    dest = tmp_path / "missing"
    result = write_context_snapshot(source=tmp_path / "nope.db", dest_dir=dest)
    assert result["ok"] is False
    assert result["error"] == "source_missing"
    assert not dest.exists()


def test_jobs_route_calls_the_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    @contextmanager
    def _hold(_name: str):
        yield True

    def _write() -> dict[str, object]:
        seen["called"] = True
        return {"ok": True, "paper_only": True}

    monkeypatch.setattr("jarvise.jobs.single_flight", _hold)
    monkeypatch.setattr("jarvise.context_snapshot.write_context_snapshot", _write)
    code, payload = run_context_snapshot()
    assert code == 0
    assert payload["ok"] is True
    assert seen["called"] is True


def test_real_ledger_columns_reach_market_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "jarvise.db"
    conn = open_db(src)
    try:
        schema = _ledger_columns(conn)
        for table in LEDGER_TABLES:
            columns = COLUMN_ALLOWLIST[table]
            assert table in schema, table
            missing = sorted(column for column in columns if column not in schema[table])
            assert missing == [], (table, missing)
        for table, columns in _columns_read_by_queries().items():
            if table not in LEDGER_TABLES:
                continue
            assert table in schema, table
            missing = sorted(column for column in columns if column not in schema[table])
            assert missing == [], (table, missing)
        stamp = 1_700_000_000_000
        record_membership(
            conn,
            universe_id="paper_core",
            symbol="BTCUSDT",
            asset_class="crypto",
            listed_at=0,
        )
        upsert_order_book(
            conn,
            {
                "symbol": "BTCUSDT",
                "timestamp": stamp,
                "bid_ask_spread": 0.0001,
                "bid_depth_1pct_usd": 100_000.0,
                "ask_depth_1pct_usd": 120_000.0,
            },
        )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    dest = tmp_path / "hermes-context"
    now = stamp + 60_000
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=now, universe_id="paper_core")
    assert result["ok"] is True
    # Book age is measured against the wall clock, so pin it next to the fixture.
    monkeypatch.setattr(queries_mod, "now_ms", lambda: now)
    tools = ContextTools(
        SnapshotStore(dest / "context.db"),
        digest_dir=tmp_path / "digests",
        qdrant_url="http://127.0.0.1:6333",
        qdrant_key="",
        external_db=tmp_path / "external_context.db",
    )
    safety = tools.market_safety_state()
    assert safety["ok"] is True
    row = next(item for item in safety["rows"] if item["symbol"] == "BTCUSDT")
    assert set(row) == {
        "symbol",
        "book_present",
        "spread_wide",
        "book_thin",
        "book_stale",
        "spread_bps",
        "book_age_min",
    }
    assert row["book_present"] is True
    assert row["book_thin"] is False
    assert row["book_stale"] is False
    blob = str(safety)
    assert "100000" not in blob
    assert "120000" not in blob


def test_future_dated_book_is_stale_without_age(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "jarvise.db"
    conn = open_db(src)
    stamp = 1_700_000_000_000
    try:
        record_membership(
            conn,
            universe_id="paper_core",
            symbol="BTCUSDT",
            asset_class="crypto",
            listed_at=0,
        )
        upsert_order_book(
            conn,
            {
                "symbol": "BTCUSDT",
                "timestamp": stamp,
                "bid_ask_spread": 0.0001,
                "bid_depth_1pct_usd": 100_000.0,
                "ask_depth_1pct_usd": 120_000.0,
            },
        )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    dest = tmp_path / "hermes-context"
    result = write_context_snapshot(
        source=src, dest_dir=dest, now_ms=stamp + 60_000, universe_id="paper_core"
    )
    assert result["ok"] is True
    monkeypatch.setattr(queries_mod, "now_ms", lambda: stamp - 60_000)
    tools = ContextTools(
        SnapshotStore(dest / "context.db"),
        digest_dir=tmp_path / "digests",
        qdrant_url="http://127.0.0.1:6333",
        qdrant_key="",
        external_db=tmp_path / "external_context.db",
    )
    safety = tools.market_safety_state()
    assert safety["ok"] is True
    row = next(item for item in safety["rows"] if item["symbol"] == "BTCUSDT")
    assert row["book_stale"] is True
    assert row["book_age_min"] is None


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


_FORBIDDEN_COLUMN = re.compile(
    r"size|stop|order_id|orderid|thesis|qty|leverage|notional|pnl|liquidation",
    re.IGNORECASE,
)
_FORBIDDEN_DIAGNOSTIC = re.compile(
    r"order_id|orderid|thesis|leverage|notional|pnl|liquidation",
    re.IGNORECASE,
)
_DIAGNOSTIC_TABLES = frozenset((*SCAN_TABLES, *PROJECTION_TABLES))
_SELECT_STAR = re.compile(r"\bSELECT\s+\*", re.IGNORECASE)


def test_snapshot_columns_are_a_subset_of_the_allowlist(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=1_700_000_100_000)
    assert result["ok"] is True
    copied = sqlite3.connect(dest / "context.db")
    names = [
        str(row[0])
        for row in copied.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    assert "context_meta" in names
    meta = [str(row[1]) for row in copied.execute("PRAGMA table_info(context_meta)")]
    assert meta == ["key", "value"]
    for table in names:
        found = [str(row[1]) for row in copied.execute(f'PRAGMA table_info("{table}")')]
        if table == "context_meta":
            assert set(found) <= {"key", "value"}
        else:
            assert table in COLUMN_ALLOWLIST
            assert set(found) <= set(COLUMN_ALLOWLIST[table])
            assert found == list(COLUMN_ALLOWLIST[table])
        for column in found:
            pattern = _FORBIDDEN_DIAGNOSTIC if table in _DIAGNOSTIC_TABLES else _FORBIDDEN_COLUMN
            assert pattern.search(column) is None, (table, column)
    copied.close()
    root = Path(__file__).resolve().parents[1]
    for rel in (
        "src/jarvise/context_snapshot.py",
        "src/jarvise_context_mcp/queries.py",
        "src/jarvise_context_mcp/snapshot_store.py",
        "src/jarvise_context_mcp/server.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        assert _SELECT_STAR.search(text) is None, rel
        if rel.startswith("src/jarvise_context_mcp/"):
            assert "context.db.lock" not in text
            assert "fcntl" not in text
    reads = _columns_read_by_queries()
    for table, columns in reads.items():
        assert table in COLUMN_ALLOWLIST, table
        assert columns <= set(COLUMN_ALLOWLIST[table]), (
            table,
            sorted(columns - set(COLUMN_ALLOWLIST[table])),
        )
    scan_src = tmp_path / "assist-scan.db"
    scan = sqlite3.connect(scan_src)
    scan.executescript(_SCAN_SCHEMA + _QUICK_SCAN_SCHEMA)
    scan_schema = _ledger_columns(scan)
    scan.close()
    for table in SCAN_TABLES:
        assert table in scan_schema, table
        missing = sorted(column for column in COLUMN_ALLOWLIST[table] if column not in scan_schema[table])
        assert missing == [], (table, missing)


def test_reader_opens_the_snapshot_without_the_lock_file(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=50)
    assert result["ok"] is True
    lock = dest / "context.db.lock"
    assert lock.is_file()
    lock.chmod(0)
    try:
        store = SnapshotStore(dest / "context.db")
        assert store.meta()["schema_version"] == "v1"
        assert store.snapshot_ts_ms() == 50
    finally:
        lock.chmod(0o600)


def test_overlapping_snapshot_returns_busy_and_leaves_the_publish_intact(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    first = write_context_snapshot(source=src, dest_dir=dest, now_ms=11, universe_id="paper_core")
    assert first["ok"] is True
    published = (dest / "context.db").read_bytes()
    lock_path = dest / "context.db.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        planted = dest / "context.db.tmp"
        planted.write_bytes(b"other-run-tmp")
        second = write_context_snapshot(source=src, dest_dir=dest, now_ms=22)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert second == {"ok": False, "error": "snapshot_busy", "paper_only": True}
    assert planted.read_bytes() == b"other-run-tmp"
    assert (dest / "context.db").read_bytes() == published
    planted.unlink()
    third = write_context_snapshot(source=src, dest_dir=dest, now_ms=33)
    assert third["ok"] is True
    seen = sqlite3.connect(dest / "context.db")
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "33"


def test_threaded_overlap_keeps_the_first_snapshot_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    entered = threading.Event()
    release = threading.Event()
    real_copy = snapshot_mod._copy_table
    calls = {"n": 0}

    def slow_copy(*args: object, **kwargs: object) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert release.wait(5)
        return real_copy(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(snapshot_mod, "_copy_table", slow_copy)
    outcome: list[dict[str, object]] = []

    def _run() -> None:
        outcome.append(write_context_snapshot(source=src, dest_dir=dest, now_ms=70))

    worker = threading.Thread(target=_run)
    worker.start()
    assert entered.wait(5)
    busy = write_context_snapshot(source=src, dest_dir=dest, now_ms=71)
    release.set()
    worker.join(5)
    assert not worker.is_alive()
    assert busy == {"ok": False, "error": "snapshot_busy", "paper_only": True}
    assert outcome[0]["ok"] is True
    assert not (dest / "context.db.tmp").exists()
    seen = sqlite3.connect(dest / "context.db")
    names = {row[0] for row in seen.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "70"
    assert "context_meta" in names
    assert "market_technicals" in names


def test_lock_is_private_and_a_symlink_is_refused(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    old = os.umask(0)
    try:
        first = write_context_snapshot(source=src, dest_dir=dest, now_ms=4)
    finally:
        os.umask(old)
    assert first["ok"] is True
    lock = dest / "context.db.lock"
    mode = stat.S_IMODE(lock.stat().st_mode)
    assert mode == 0o600
    assert mode & 0o077 == 0
    published = (dest / "context.db").read_bytes()
    elsewhere = tmp_path / "not-the-lock"
    elsewhere.write_text("keep", encoding="utf-8")
    lock.unlink()
    lock.symlink_to(elsewhere)
    refused = write_context_snapshot(source=src, dest_dir=dest, now_ms=5)
    assert refused == {"ok": False, "error": "lock_refused", "paper_only": True}
    assert elsewhere.read_text(encoding="utf-8") == "keep"
    assert lock.is_symlink()
    assert (dest / "context.db").read_bytes() == published


def test_unlinked_lock_does_not_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    first = write_context_snapshot(source=src, dest_dir=dest, now_ms=11)
    assert first["ok"] is True
    published = (dest / "context.db").read_bytes()
    lock = dest / "context.db.lock"
    decoy = dest / "keep.txt"
    decoy.write_text("keep", encoding="utf-8")
    real_fsync = snapshot_mod._fsync_file

    def _swap_before_replace(path: Path) -> None:
        real_fsync(path)
        if path.name.startswith("context.db.") and path.name.endswith(".tmp"):
            lock.unlink()
            lock.write_text("other-holder", encoding="utf-8")

    monkeypatch.setattr(snapshot_mod, "_fsync_file", _swap_before_replace)
    second = write_context_snapshot(source=src, dest_dir=dest, now_ms=22)
    assert second == {"ok": False, "error": "snapshot_busy", "paper_only": True}
    assert (dest / "context.db").read_bytes() == published
    assert not (dest / "context.db.tmp").exists()
    assert lock.read_text(encoding="utf-8") == "other-holder"
    assert decoy.read_text(encoding="utf-8") == "keep"
    seen = sqlite3.connect(dest / "context.db")
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "11"


def test_publish_keeps_its_own_temp_when_the_shared_name_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the last lock check, another publisher must not be able to swap the file we rename."""
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    real_replace = os.replace

    def _steal_shared_temp(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        if Path(target).name == "context.db":
            stolen = Path(target).parent / "context.db.tmp"
            stolen.write_bytes(b"INCOMPLETE-NOT-A-DB")
            lock = Path(target).parent / "context.db.lock"
            lock.unlink(missing_ok=True)
            lock.write_text("other-holder", encoding="utf-8")
        real_replace(source, target)

    monkeypatch.setattr(snapshot_mod.os, "replace", _steal_shared_temp)
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=44)
    assert result["ok"] is True
    published = dest / "context.db"
    assert published.read_bytes() != b"INCOMPLETE-NOT-A-DB"
    seen = sqlite3.connect(published)
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "44"
    assert (dest / "context.db.tmp").read_bytes() == b"INCOMPLETE-NOT-A-DB"
    assert list(dest.glob("context.db.*.tmp")) == []


def test_lock_identity_miss_retries_once_then_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    calls = {"n": 0}
    real = snapshot_mod._lock_still_bound

    def _flaky(fd: int, path: Path) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            return False
        return real(fd, path)

    monkeypatch.setattr(snapshot_mod, "_lock_still_bound", _flaky)
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=8)
    assert result["ok"] is True
    assert calls["n"] >= 2
    seen = sqlite3.connect(dest / "context.db")
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "8"


def test_lock_identity_miss_twice_stays_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    monkeypatch.setattr(snapshot_mod, "_lock_still_bound", lambda _fd, _path: False)
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=9)
    assert result == {"ok": False, "error": "snapshot_busy", "paper_only": True}
    assert not (dest / "context.db").exists()
    assert not (dest / "context.db.tmp").exists()


def test_lock_binding_fails_after_unlink(tmp_path: Path) -> None:
    path = tmp_path / "context.db.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert snapshot_mod._lock_still_bound(fd, path) is True
        path.unlink()
        assert snapshot_mod._lock_still_bound(fd, path) is False
        path.write_text("replacement", encoding="utf-8")
        assert snapshot_mod._lock_still_bound(fd, path) is False
        assert path.read_text(encoding="utf-8") == "replacement"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_snapshot_busy_maps_to_the_running_http_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "jarvise.jobs.run_context_snapshot",
        lambda: (3, {"ok": False, "error": "snapshot_busy", "paper_only": True}),
    )

    class _Handler(JobHandler):
        def __init__(self) -> None:
            self.command = "POST"
            self.path = "/jobs/context-snapshot"
            self.headers: dict[str, str] = {}
            self.wfile = BytesIO()
            self._status: int | None = None

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code

        def send_header(self, keyword: str, value: str) -> None:
            return

        def end_headers(self) -> None:
            return

    handler = _Handler()
    monkeypatch.delenv("JARVISE_JOBS_TOKEN", raising=False)
    handler._dispatch()
    assert handler._status == 409
    body = handler.wfile.getvalue()
    assert b"snapshot_busy" in body


def test_snapshot_membership_follows_the_selected_universe_only(tmp_path: Path) -> None:
    """Overlapping universes must not union, and another universe's delist must not drop ours."""
    src = tmp_path / "ledger.db"
    conn = sqlite3.connect(src)
    conn.execute(
        """
        CREATE TABLE universe_membership (
            universe_id TEXT, symbol TEXT, listed_at INTEGER, delisted_at INTEGER
        )
        """
    )
    now = 1_700_000_000_000
    rows: list[tuple[str, str, int, int | None]] = [
        ("paper_core", "AAA", 1_000, None),
        ("paper_core", "CCC", 3_000, None),
    ]
    # Eight newer delisted rows in the other universe would crowd AAA out of the
    # latest-N window if membership were copied before filtering.
    for offset in range(1, HISTORY_ROWS + 1):
        rows.append(("other", "AAA", 1_000 + offset, 1_500))
    rows.extend(
        [
            ("other", "BBB", 2_000, None),
            ("other", "CCC", 3_000, None),
        ]
    )
    conn.executemany("INSERT INTO universe_membership VALUES (?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()

    dest = tmp_path / "snap"
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=now, universe_id="paper_core")
    assert result["ok"] is True
    tools = ContextTools(
        SnapshotStore(dest / "context.db"),
        digest_dir=tmp_path / "digests",
        qdrant_url="http://qdrant.invalid",
        qdrant_key="SYNTHETIC-SECRET-MARKER",
        external_db=tmp_path / "external_context.db",
    )
    active = tools.universe_active()
    symbols = [row["symbol"] for row in active["rows"]]
    assert symbols == ["AAA", "CCC"]
    assert active["universe_id"] == "paper_core"


def test_single_flight_contract_stays_context_snapshot_running(monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise import jobs

    monkeypatch.delenv("REDIS_URL", raising=False)
    lock = jobs._local_lock("context_snapshot")
    assert lock.acquire(blocking=False)
    try:
        code, body = run_context_snapshot()
    finally:
        lock.release()
    assert code == 3
    assert body["skipped"] is True
    assert body["reason"] == "context_snapshot_running"
