"""Read-only Quick book and journal projection. unavailable is not flat."""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

from jarvise.quick_projection import project_journal, project_quick_book
from jarvise_ingest.db import open_db

_SOURCE = Path(__file__).resolve().parents[1] / "src" / "jarvise" / "quick_projection.py"
_FORBIDDEN = {"quick_live", "jarvise_trade", "jarvise_assist"}


def test_projection_module_stays_off_live_and_order_paths() -> None:
    tree = ast.parse(_SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = {node.module.split(".")[0], node.module}
        else:
            continue
        assert names.isdisjoint(_FORBIDDEN)
        assert "quick_live" not in (getattr(node, "module", "") or "")
    text = _SOURCE.read_text(encoding="utf-8")
    assert "build_trade_client" not in text
    assert "import quick_live" not in text
    assert "from jarvise_assist.quick_live" not in text


def test_missing_quick_tables_are_unavailable_not_flat(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "empty.db")
    book = project_quick_book(conn, as_of_ms=10)
    journal = project_journal(conn, as_of_ms=10)
    conn.close()
    assert book["status"] == "unavailable"
    assert book["status"] != "flat"
    assert book["positions"] == []
    assert book["orders"] == []
    assert journal["status"] == "unavailable"


def test_committed_empty_book_is_flat(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        book = project_quick_book(conn, as_of_ms=20)
        journal = project_journal(conn, as_of_ms=20)
    finally:
        conn.close()
    assert book["status"] == "flat"
    assert book["positions"] == []
    assert book["orders"] == []
    assert journal["status"] == "ok"
    assert journal["rows"] == []


def test_mixed_position_reports_recorded_coverage_only(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES ('qi-1', 'paper', 'fp', 'BTCUSDT', 'scan', 'OPEN', 0, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES ('qi-1', 'paper', 'fp', 'BTCUSDT', 'long', '0.01', '10', '20', 1, '1', 1, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_watch_position
            (symbol, position_side, side, entry, qty, last_seen_ms)
            VALUES ('BTCUSDT', 'BOTH', 'long', 100, 0.02, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_exchange_stop
            (symbol, position_side, observed_at_ms, stop_price, covered_qty, position_qty)
            VALUES ('BTCUSDT', 'long', 50, 101, 0.01, 0.02)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, planned_stop, entry_avg, status, updated_at_ms)
            VALUES ('qt-1', 'reg-1', 'BTCUSDT', 'long', 90, 100, 'open', 50)
            """
        )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    assert book["status"] == "open"
    row = book["positions"][0]
    assert row["mixed"] is True
    assert row["recorded_stop"] == 101
    assert row["recorded_covered_qty"] == 0.01
    assert row["recorded_position_qty"] == 0.02
    assert row["be_recorded"] is True
    assert row["coverage_claim"] == "recorded_only"
    assert "guaranteed" not in str(book).lower()


def test_exchange_stop_position_side_case_is_normalized(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES ('qi-2', 'paper', 'fp', 'ETHUSDT', 'scan', 'OPEN', 0, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES ('qi-2', 'paper', 'fp', 'ETHUSDT', 'short', '0.1', '10', '20', 1, '1', 1, 50)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_exchange_stop
            (symbol, position_side, observed_at_ms, stop_price, covered_qty, position_qty)
            VALUES ('ETHUSDT', 'SHORT', 50, 2100, 0.1, 0.1)
            """
        )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    row = book["positions"][0]
    assert row["side"] == "short"
    assert row["recorded_stop"] == 2100
    assert row["recorded_covered_qty"] == 0.1
