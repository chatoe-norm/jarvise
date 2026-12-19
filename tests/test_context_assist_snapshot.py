"""Snapshot and MCP expose scan, Quick book, and journal without write paths."""

from __future__ import annotations

import ast
import sqlite3
import time
from pathlib import Path

from jarvise.context_snapshot import write_context_snapshot
from jarvise.quick_projection import project_quick_book
from jarvise_assist.market_scan import _SCAN_SCHEMA
from jarvise_assist.quick_scan import _SCHEMA as _QUICK_SCAN_SCHEMA
from jarvise_context_mcp.constants import MAX_CHARS
from jarvise_context_mcp.guard import compact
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


def _publish_scan(tmp_path: Path, scan_sql: str, *, now_ms: int) -> Path:
    src = tmp_path / "jarvise.db"
    _ledger(src)
    scan = sqlite3.connect(tmp_path / "assist-scan.db")
    scan.executescript(_SCAN_SCHEMA + _QUICK_SCAN_SCHEMA)
    scan.executescript(scan_sql)
    scan.commit()
    scan.close()
    dest = tmp_path / "snap"
    assert write_context_snapshot(source=src, dest_dir=dest, now_ms=now_ms)["ok"] is True
    return dest / "context.db"


def test_scan_ranks_keep_numeric_order(tmp_path: Path) -> None:
    rows = []
    for rank, symbol in ((1, "AAAUSDT"), (2, "BBBUSDT"), (10, "JJJUSDT"), (40, "ZZZUSDT")):
        rows.append(
            "INSERT INTO scan_row(run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime,"
            f" confidence, analysis_bar_open_ms, skip_reason) VALUES (1, {rank}, '{symbol}', 9, 200,"
            " 'long', 'trend_up', 0.8, 20, NULL);"
        )
    db = _publish_scan(
        tmp_path,
        "INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status)"
        " VALUES (1, 10, 20, 40, 'complete');" + "".join(rows),
        now_ms=30,
    )
    copied = sqlite3.connect(db)
    stored = [row[0] for row in copied.execute("SELECT rank_by_volume FROM scan_row ORDER BY rank_by_volume")]
    types = {row[1]: row[2] for row in copied.execute("PRAGMA table_info(scan_row)")}
    copied.close()
    payload = _tools(db).scan_snapshot()
    assert types["rank_by_volume"].upper() == "INTEGER"
    assert stored == [1, 2, 10, 40]
    assert [row["rank_by_volume"] for row in payload["rows"]] == [1, 2, 10, 40]


def test_fresh_market_scan_does_not_hide_a_stale_quick_scan(tmp_path: Path) -> None:
    now = 1_700_000_000_000
    db = _publish_scan(
        tmp_path,
        f"""
        INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status)
        VALUES (1, {now - 1000}, {now - 500}, 5, 'complete');
        INSERT INTO scan_row(run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime,
            confidence, analysis_bar_open_ms, skip_reason)
        VALUES (1, 1, 'BTCUSDT', 9, 200, 'long', 'trend_up', 0.8, 20, NULL);
        INSERT INTO quick_scan_run(run_id, started_ms, finished_ms, status, candidates, misses_json)
        VALUES (1, {now - 8_000_000}, {now - 7_200_000}, 'complete', 0, '{{}}');
        """,
        now_ms=now,
    )
    payload = _tools(db).scan_snapshot()
    assert payload["status"] in {"ok", "complete"}
    assert payload["quick_status"] in {"stale", "unavailable"}
    assert payload["quick_status"] != payload["status"]


def test_failed_latest_runs_are_not_successful(tmp_path: Path) -> None:
    db = _publish_scan(
        tmp_path,
        """
        INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status)
        VALUES (1, 10, 20, 5, 'complete');
        INSERT INTO scan_row(run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime,
            confidence, analysis_bar_open_ms, skip_reason)
        VALUES (1, 1, 'BTCUSDT', 9, 200, 'long', 'trend_up', 0.8, 20, NULL);
        INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status)
        VALUES (2, 30, 40, 5, 'failed');
        INSERT INTO quick_scan_run(run_id, started_ms, finished_ms, status, candidates, misses_json)
        VALUES (1, 10, 20, 'complete', 1, '{}');
        INSERT INTO quick_scan_run(run_id, started_ms, finished_ms, status, candidates, misses_json)
        VALUES (2, 30, 40, 'failed', 0, '{}');
        """,
        now_ms=50,
    )
    payload = _tools(db).scan_snapshot()
    assert payload["status"] not in {"ok", "complete", "partial"}
    assert payload["quick_status"] not in {"ok", "complete"}
    assert payload["rows"] == []
    assert payload["quick_hits"] == []


def test_successful_zero_hit_quick_scan_is_not_unavailable(tmp_path: Path) -> None:
    now = int(time.time() * 1000)
    db = _publish_scan(
        tmp_path,
        f"""
        INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status)
        VALUES (1, {now - 1000}, {now - 500}, 5, 'complete');
        INSERT INTO quick_scan_run(run_id, started_ms, finished_ms, status, candidates, misses_json)
        VALUES (1, {now - 1000}, {now - 500}, 'complete', 3, '{{}}');
        """,
        now_ms=now,
    )
    payload = _tools(db).scan_snapshot()
    assert payload["quick_status"] in {"ok", "complete"}
    assert payload["quick_hits"] == []
    assert payload["quick_status"] != "unavailable"


def test_oversized_scan_and_book_responses_are_truncated(tmp_path: Path) -> None:
    hits = []
    for index in range(25):
        hits.append(
            "INSERT INTO quick_scan_hit(run_id, symbol, cohort, source_4h_ms, side, confidence, bar_open_ms,"
            " close, ema20, atr14, rsi14, tick_size, stop_far_pct, best_bid, best_ask, mark_price,"
            ' "limit", stop, tp1, tp2, qty, leverage, risk_usdt, reason) VALUES ('
            f"1, 'S{index:02d}USDT', 'quick_scan_v1', 20, 'long', 0.8, 20, '100', '99',"
            " '1', '50', '0.1', '2', '99', '101', '100',"
            f" '99.5', '98', '101', '102.5', '0.01', 3, '10', '{'r' * 400}');"
        )
    db = _publish_scan(
        tmp_path,
        "INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status) VALUES (1, 10, 20, 5, 'complete');"
        "INSERT INTO quick_scan_run(run_id, started_ms, finished_ms, status, candidates, misses_json)"
        " VALUES (1, 10, 20, 'complete', 25, '{}');" + "".join(hits),
        now_ms=30,
    )
    scan = _tools(db).scan_snapshot()
    assert len(compact(scan)) <= MAX_CHARS
    assert scan["truncated"] is True

    src = tmp_path / "jarvise.db"
    conn = open_db(src)
    try:
        for index in range(25):
            conn.execute(
                """
                INSERT INTO assist_quick_intent
                (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
                VALUES (?, 'paper', 'fp', ?, 'scan', 'OPEN', 0, ?)
                """,
                (f"qi-{index}", f"S{index:02d}USDT", 100 + index),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_intent_plan
                (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
                 planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
                VALUES (?, 'paper', 'fp', ?, 'long', '0.01', '10', '20', 1, '1', 1, ?)
                """,
                (f"qi-{index}", f"S{index:02d}USDT", 100 + index),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_attempt
                (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
                 planned_slot, created_at_ms, updated_at_ms)
                VALUES (?, ?, 'paper', 'fp', ?, 'sl', ?, 'SENT', 'sl0', ?, ?)
                """,
                (
                    f"qa-{index}",
                    f"qi-{index}",
                    f"S{index:02d}USDT",
                    f"cid-{index}-{'x' * 80}",
                    100 + index,
                    100 + index,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    dest = tmp_path / "book"
    assert write_context_snapshot(source=src, dest_dir=dest, now_ms=40)["ok"] is True
    book = _tools(dest / "context.db").quick_book()
    assert len(compact(book)) <= MAX_CHARS
    assert book.get("truncated") is True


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


def test_quick_book_order_keeps_venue_and_hides_account_fp(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    conn = open_db(src)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES ('qi-venue', 'paper', 'fp-secret', 'BTCUSDT', 'scan', 'OPEN', 0, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES ('qi-venue', 'paper', 'fp-secret', 'BTCUSDT', 'long', '0.01', '10', '20', 1, '1', 1, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_attempt
            (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
             planned_slot, created_at_ms, updated_at_ms)
            VALUES ('qa-venue', 'qi-venue', 'paper', 'fp-secret', 'BTCUSDT', 'sl', 'cid-venue', 'SENT',
                    'sl0', 50, 50)
            """
        )
        conn.commit()
    finally:
        conn.close()
    dest = tmp_path / "snap"
    assert write_context_snapshot(source=src, dest_dir=dest, now_ms=60)["ok"] is True
    copied = sqlite3.connect(dest / "context.db")
    names = {row[1] for row in copied.execute("PRAGMA table_info(quick_book_order)")}
    stored = copied.execute("SELECT venue FROM quick_book_order").fetchone()
    copied.close()
    book = _tools(dest / "context.db").quick_book()
    assert "venue" in names
    assert stored == ("paper",)
    assert book["orders"][0]["venue"] == "paper"
    assert "account_fp" not in book["orders"][0]
    assert "fp-secret" not in str(book)
    assert book["rows"][0]["mixed"] is None
    assert book["rows"][0]["mixed"] is not True
    assert book["rows"][0]["mixed"] is not False


def test_unknown_mixed_survives_snapshot_and_mcp(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    conn = open_db(src)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES ('qi-mix', 'paper', 'fp-secret', 'BTCUSDT', 'scan', 'OPEN', 0, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES ('qi-mix', 'paper', 'fp-secret', 'BTCUSDT', 'long', '0.01', '10', '20', 1, '1', 1, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_watch_position
            (symbol, position_side, side, entry, qty, last_seen_ms)
            VALUES ('BTCUSDT', 'BOTH', 'long', 100, 0.05, 50)
            """
        )
        conn.commit()
    finally:
        conn.close()
    dest = tmp_path / "snap"
    assert write_context_snapshot(source=src, dest_dir=dest, now_ms=60)["ok"] is True
    copied = sqlite3.connect(dest / "context.db")
    stored = copied.execute("SELECT mixed FROM quick_book_position").fetchone()
    copied.close()
    book = _tools(dest / "context.db").quick_book()
    assert stored == ("",)
    assert book["rows"][0]["mixed"] is None
    assert book["rows"][0]["mixed"] is not True
    assert book["rows"][0]["mixed"] is not False
    assert "fp-secret" not in str(book)


def test_twenty_six_working_attempts_stay_truncated_through_snapshot_and_mcp(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    conn = open_db(src)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES ('qi-cap', 'paper', 'fp', 'BTCUSDT', 'scan', 'OPEN', 0, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES ('qi-cap', 'paper', 'fp', 'BTCUSDT', 'long', '0.01', '10', '20', 1, '1', 1, 50)
            """
        )
        for index in range(26):
            conn.execute(
                """
                INSERT INTO assist_quick_attempt
                (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
                 planned_slot, created_at_ms, updated_at_ms)
                VALUES (?, 'qi-cap', 'paper', 'fp', 'BTCUSDT', 'sl', ?, 'SENT', NULL, ?, ?)
                """,
                (f"qa-{index:02d}", f"cid-{index:02d}", 50 + index, 50 + index),
            )
        conn.commit()
        projected = project_quick_book(conn, as_of_ms=80)
    finally:
        conn.close()
    dest = tmp_path / "snap"
    assert write_context_snapshot(source=src, dest_dir=dest, now_ms=80)["ok"] is True
    copied = sqlite3.connect(dest / "context.db")
    stored_orders = copied.execute("SELECT COUNT(*) FROM quick_book_order").fetchone()[0]
    stored_truncated = copied.execute("SELECT truncated FROM quick_book_status").fetchone()
    copied.close()
    book = _tools(dest / "context.db").quick_book()
    assert len(projected["orders"]) == 25
    assert projected["truncated"] is True
    assert stored_orders == 25
    assert stored_truncated == ("True",)
    assert len(book["orders"]) == 25
    assert book["truncated"] is True
    assert len(compact(book)) <= MAX_CHARS


def test_six_minute_old_quick_scan_is_stale_while_market_stays_fresh(tmp_path: Path) -> None:
    now = int(time.time() * 1000)
    db = _publish_scan(
        tmp_path,
        f"""
        INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status)
        VALUES (1, {now - 1000}, {now - 500}, 5, 'complete');
        INSERT INTO scan_row(run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime,
            confidence, analysis_bar_open_ms, skip_reason)
        VALUES (1, 1, 'BTCUSDT', 9, 200, 'long', 'trend_up', 0.8, 20, NULL);
        INSERT INTO quick_scan_run(run_id, started_ms, finished_ms, status, candidates, misses_json)
        VALUES (1, {now - 7 * 60_000}, {now - 6 * 60_000}, 'complete', 0, '{{}}');
        """,
        now_ms=now,
    )
    payload = _tools(db).scan_snapshot()
    assert payload["status"] in {"ok", "complete"}
    assert payload["quick_status"] == "stale"
    assert payload["rows"][0]["symbol"] == "BTCUSDT"


def test_older_valid_market_scan_stays_ok_when_quick_is_fresh(tmp_path: Path) -> None:
    now = int(time.time() * 1000)
    db = _publish_scan(
        tmp_path,
        f"""
        INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status)
        VALUES (1, {now - 51 * 60_000}, {now - 50 * 60_000}, 5, 'complete');
        INSERT INTO scan_row(run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime,
            confidence, analysis_bar_open_ms, skip_reason)
        VALUES (1, 1, 'BTCUSDT', 9, 200, 'long', 'trend_up', 0.8, 20, NULL);
        INSERT INTO quick_scan_run(run_id, started_ms, finished_ms, status, candidates, misses_json)
        VALUES (1, {now - 1000}, {now - 500}, 'complete', 0, '{{}}');
        """,
        now_ms=now,
    )
    payload = _tools(db).scan_snapshot()
    assert payload["status"] in {"ok", "complete"}
    assert payload["quick_status"] in {"ok", "complete"}
    assert payload["stale"] is False
    assert payload["rows"][0]["symbol"] == "BTCUSDT"


def test_sql_row_limit_reports_truncation(tmp_path: Path) -> None:
    rows = []
    for rank in range(1, 27):
        rows.append(
            "INSERT INTO scan_row(run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime,"
            f" confidence, analysis_bar_open_ms, skip_reason) VALUES (1, {rank}, 'S{rank:02d}USDT', 9, 200,"
            " 'long', 'trend_up', 0.8, 20, NULL);"
        )
    db = _publish_scan(
        tmp_path,
        "INSERT INTO scan_run(run_id, started_ms, finished_ms, top_n, status)"
        " VALUES (1, 10, 20, 40, 'complete');" + "".join(rows),
        now_ms=30,
    )
    payload = _tools(db).scan_snapshot()
    assert len(payload["rows"]) == 25
    assert payload["truncated"] is True
    assert payload["rows_returned"] == 25


def test_fit_budget_counts_rows_returned_inside_max_chars() -> None:
    from jarvise_context_mcp.guard import fit_budget

    payload = {"tool": "scan_snapshot", "rows": [{"symbol": "BTCUSDT", "pad": ""}]}
    fitted = fit_budget(dict(payload))
    overhead = len(compact(fitted)) - len(compact(payload))
    target = MAX_CHARS
    pad = target - len(compact(payload)) - overhead
    payload["rows"][0]["pad"] = "x" * max(pad, 0)
    exact = fit_budget(
        {"tool": "scan_snapshot", "rows": [{"symbol": "BTCUSDT", "pad": payload["rows"][0]["pad"]}]}
    )
    assert "rows_returned" in exact
    assert len(compact(exact)) <= MAX_CHARS
    if len(compact(exact)) == MAX_CHARS:
        assert exact.get("truncated") is not True

    over = {
        "tool": "scan_snapshot",
        "rows": [
            {"symbol": "BTCUSDT", "pad": "x" * (len(payload["rows"][0]["pad"]) + 1)},
            {"symbol": "ETHUSDT", "pad": "y"},
        ],
    }
    trimmed = fit_budget(over)
    assert len(compact(trimmed)) <= MAX_CHARS
    assert trimmed["rows_returned"] == len(trimmed["rows"])
    assert trimmed.get("truncated") is True
