"""Snapshot and MCP expose scan, Quick book, and journal without write paths."""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

from jarvise.context_snapshot import write_context_snapshot
from jarvise_assist.market_scan import _SCAN_SCHEMA
from jarvise_assist.quick_scan import _SCHEMA as _QUICK_SCAN_SCHEMA
from jarvise_context_mcp.queries import ContextTools
from jarvise_context_mcp.snapshot_store import SnapshotStore
from jarvise_ingest.db import open_db

_QUERIES = Path(__file__).resolve().parents[1] / "src" / "jarvise_context_mcp" / "queries.py"
_SNAPSHOT = Path(__file__).resolve().parents[1] / "src" / "jarvise" / "context_snapshot.py"


def _tools(db: Path) -> ContextTools:
    return ContextTools(
        SnapshotStore(db),
        digest_dir=db.parent / "digests",
        qdrant_url="http://qdrant:6333",
        qdrant_key="",
        external_db=db.parent / "external_context.db",
    )


def _ledger(path: Path) -> None:
    conn = open_db(path)
    conn.close()


def test_missing_scan_db_is_unavailable(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    _ledger(src)
    dest = tmp_path / "snap"
    result = write_context_snapshot(source=src, dest_dir=dest, now_ms=1_700_000_000_000)
    assert result["ok"] is True
    tools = _tools(dest / "context.db")
    scan = tools.scan_snapshot()
    book = tools.quick_book()
    journal = tools.journal_summary()
    assert scan["status"] == "unavailable"
    assert scan["status"] != "flat"
    assert book["status"] == "flat"
    assert journal["status"] == "ok"
    assert scan["as_of"] is not None
    assert "data_age_ms" in scan


def test_scan_rows_and_quick_hits_are_copied(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    _ledger(src)
    scan = sqlite3.connect(tmp_path / "assist-scan.db")
    scan.executescript(_SCAN_SCHEMA + _QUICK_SCAN_SCHEMA)
    scan.execute(
        "INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status) VALUES (1, 10, 20, 5, 'complete')"
    )
    scan.execute(
        """
        INSERT INTO scan_row(
            run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime,
            confidence, analysis_bar_open_ms, skip_reason
        ) VALUES (1, 1, 'BTCUSDT', 9, 200, 'long', 'trend_up', 0.8, 20, NULL)
        """
    )
    scan.execute(
        """
        INSERT INTO quick_scan_run(run_id, started_ms, finished_ms, status, candidates, misses_json)
        VALUES (1, 10, 20, 'complete', 1, '{}')
        """
    )
    scan.execute(
        """
        INSERT INTO quick_scan_hit(
            run_id, symbol, cohort, source_4h_ms, side, confidence, bar_open_ms, close, ema20,
            atr14, rsi14, tick_size, stop_far_pct, best_bid, best_ask, mark_price,
            "limit", stop, tp1, tp2, qty, leverage, risk_usdt, reason
        ) VALUES (
            1, 'BTCUSDT', 'quick_scan_v1', 20, 'long', 0.8, 20, '100', '99',
            '1', '50', '0.1', '2', '99', '101', '100',
            '99.5', '98', '101', '102.5', '0.01', 3, '10', NULL
        )
        """
    )
    scan.commit()
    scan.close()
    dest = tmp_path / "snap"
    assert write_context_snapshot(source=src, dest_dir=dest, now_ms=30)["ok"] is True
    copied = sqlite3.connect(dest / "context.db")
    hit = copied.execute('SELECT symbol, cohort, "limit", stop, tp1, tp2 FROM quick_scan_hit').fetchone()
    names = {row[1] for row in copied.execute("PRAGMA table_info(quick_scan_hit)")}
    copied.close()
    assert hit == ("BTCUSDT", "quick_scan_v1", "99.5", "98", "101", "102.5")
    assert "qty" not in names
    assert "leverage" not in names
    payload = _tools(dest / "context.db").scan_snapshot()
    assert payload["status"] == "ok"
    assert payload["rows"][0]["symbol"] == "BTCUSDT"
    assert payload["quick_hits"][0]["limit"] == "99.5"


def test_mcp_quick_book_unavailable_is_not_flat(tmp_path: Path) -> None:
    src = tmp_path / "bare.db"
    conn = sqlite3.connect(src)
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
            regime_state TEXT, action TEXT, confidence_score REAL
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
            bid_depth_1pct_usd REAL, ask_depth_1pct_usd REAL
        );
        """
    )
    conn.commit()
    conn.close()
    dest = tmp_path / "snap"
    assert write_context_snapshot(source=src, dest_dir=dest, now_ms=40)["ok"] is True
    book = _tools(dest / "context.db").quick_book()
    journal = _tools(dest / "context.db").journal_summary()
    assert book["status"] == "unavailable"
    assert book["status"] != "flat"
    assert journal["status"] == "unavailable"


def test_snapshot_and_mcp_have_no_write_or_order_paths() -> None:
    for path in (_QUERIES, _SNAPSHOT):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            module = ""
            if isinstance(node, ast.ImportFrom) and node.module:
                module = node.module
            elif isinstance(node, ast.Import):
                module = ",".join(alias.name for alias in node.names)
            assert "quick_live" not in module
            assert "jarvise_trade" not in module
        lowered = text.lower()
        assert "insert into assist_" not in lowered
        assert "build_trade_client" not in lowered
        assert "reconcile" not in lowered
