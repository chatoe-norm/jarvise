"""Allowlisted context snapshot: streamed columns, bounded rows, atomic rename."""

from __future__ import annotations

import inspect
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

import jarvise.context_snapshot as snapshot_mod
from jarvise.context_snapshot import COLUMN_ALLOWLIST, HISTORY_ROWS, write_context_snapshot
from jarvise.jobs import run_context_snapshot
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


def test_real_ledger_columns_reach_market_safety(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    conn = open_db(src)
    try:
        schema = _ledger_columns(conn)
        for table, columns in COLUMN_ALLOWLIST.items():
            assert table in schema, table
            missing = sorted(column for column in columns if column not in schema[table])
            assert missing == [], (table, missing)
        for table, columns in _columns_read_by_queries().items():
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


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777
