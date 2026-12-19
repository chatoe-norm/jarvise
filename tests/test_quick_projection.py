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
        _preview(conn, intent_id="qi-1", symbol="BTCUSDT", side="long", stop=90)
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    assert book["status"] == "open"
    row = book["positions"][0]
    assert row["mixed"] is None
    assert row["mixed"] is not True
    assert row["mixed"] is not False
    assert row["planned_stop"] == 90
    assert row["recorded_stop"] is None
    assert row["recorded_covered_qty"] is None
    assert row["recorded_position_qty"] is None
    assert row["be_recorded"] is None
    assert row["stop_status"] == "unknown"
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
    assert row["recorded_stop"] is None
    assert row["recorded_covered_qty"] is None
    assert row["stop_status"] == "unknown"


def _open_intent(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    venue: str,
    symbol: str,
    side: str,
    updated_at_ms: int = 50,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_intent
        (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
        VALUES (?, ?, 'fp-secret', ?, 'scan', 'OPEN', 0, ?)
        """,
        (intent_id, venue, symbol, updated_at_ms),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent_plan
        (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
         planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
        VALUES (?, ?, 'fp-secret', ?, ?, '0.01', '10', '20', 1, '1', 1, ?)
        """,
        (intent_id, venue, symbol, side, updated_at_ms),
    )


def _preview(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    symbol: str,
    side: str,
    preview_json: str | None = None,
    stop: object = 90,
) -> None:
    payload = preview_json if preview_json is not None else f'{{"stop": {stop}}}'
    conn.execute(
        """
        INSERT INTO assist_exec_intent
        (id, kind, symbol, side, preview_json, created_at_ms, expires_at_ms, status)
        VALUES (?, 'quick', ?, ?, ?, 50, 90, 'confirmed')
        """,
        (intent_id, symbol, side, payload),
    )


def _attempt(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    intent_id: str,
    venue: str,
    symbol: str,
    state: str,
    planned_slot: str | None,
    planned_used: int = 0,
    updated_at_ms: int = 50,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_attempt
        (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
         planned_slot, planned_used, created_at_ms, updated_at_ms)
        VALUES (?, ?, ?, 'fp-secret', ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            attempt_id,
            intent_id,
            venue,
            symbol,
            "close" if planned_slot == "c0" else "sl",
            f"cid-{attempt_id}",
            state,
            planned_slot,
            planned_used,
            updated_at_ms,
            updated_at_ms,
        ),
    )


def test_planned_stop_is_not_reported_as_an_observed_stop(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-plan", venue="paper", symbol="BTCUSDT", side="long")
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, planned_stop, entry_avg, status, updated_at_ms)
            VALUES ('qt-plan', 'reg-plan', 'BTCUSDT', 'long', 80, 100, 'open', 50)
            """
        )
        _preview(conn, intent_id="qi-plan", symbol="BTCUSDT", side="long", stop=90)
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    row = book["positions"][0]
    assert row["planned_stop"] == 90
    assert row["recorded_stop"] is None
    assert row["recorded_stop"] != row["planned_stop"]
    assert row["be_recorded"] is None
    assert row["stop_status"] == "unknown"
    assert "fp-secret" not in str(book)
    assert "account_fp" not in row


def test_stale_exchange_stop_from_a_prior_position_is_not_used(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-new", venue="paper", symbol="ETHUSDT", side="long", updated_at_ms=80)
        conn.execute(
            """
            INSERT INTO assist_exchange_stop
            (symbol, position_side, observed_at_ms, stop_price, covered_qty, position_qty)
            VALUES ('ETHUSDT', 'LONG', 10, 1500, 1, 1)
            """
        )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=90)
    finally:
        conn.close()
    row = book["positions"][0]
    assert row["recorded_stop"] is None
    assert row["recorded_covered_qty"] is None
    assert row["be_recorded"] is None
    assert row["stop_status"] == "unknown"


def test_paper_and_live_same_symbol_stay_isolated(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-paper", venue="paper", symbol="BTCUSDT", side="long")
        _open_intent(conn, intent_id="qi-live", venue="live", symbol="BTCUSDT", side="short")
        conn.execute(
            """
            INSERT INTO assist_exchange_stop
            (symbol, position_side, observed_at_ms, stop_price, covered_qty, position_qty)
            VALUES ('BTCUSDT', 'BOTH', 50, 101, 0.02, 0.02)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, planned_stop, entry_avg, status, updated_at_ms)
            VALUES ('qt-paper', 'reg-paper', 'BTCUSDT', 'long', 90, 100, 'open', 50)
            """
        )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    by_id = {row["intent_id"]: row for row in book["positions"]}
    assert set(by_id) == {"qi-paper", "qi-live"}
    assert by_id["qi-paper"]["venue"] == "paper"
    assert by_id["qi-live"]["venue"] == "live"
    assert by_id["qi-paper"]["recorded_stop"] is None
    assert by_id["qi-live"]["recorded_stop"] is None
    assert by_id["qi-paper"]["planned_stop"] is None
    assert by_id["qi-live"]["planned_stop"] is None
    assert "fp-secret" not in str(book)


def test_missing_attempt_table_is_unavailable_not_flat(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        conn.execute("DROP TABLE assist_quick_attempt")
        conn.commit()
        book = project_quick_book(conn, as_of_ms=20)
    finally:
        conn.close()
    assert book["status"] == "unavailable"
    assert book["status"] != "flat"
    assert book["positions"] == []
    assert book["orders"] == []


def test_unrelated_manual_trade_stop_does_not_leak_into_paper_intent(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-paper", venue="paper", symbol="BTCUSDT", side="long")
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, planned_stop, entry_avg, status, updated_at_ms)
            VALUES ('qt-manual', 'reg-manual', 'BTCUSDT', 'long', 77, 100, 'open', 50)
            """
        )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    row = book["positions"][0]
    assert row["planned_stop"] is None
    assert row["recorded_stop"] is None
    assert row["be_recorded"] is None
    assert row["stop_status"] == "unknown"


def test_planned_stop_follows_exact_intent_preview(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-a", venue="paper", symbol="BTCUSDT", side="long")
        _open_intent(conn, intent_id="qi-b", venue="paper", symbol="ETHUSDT", side="short")
        _preview(conn, intent_id="qi-a", symbol="BTCUSDT", side="long", stop=91)
        _preview(conn, intent_id="qi-b", symbol="ETHUSDT", side="short", stop=2100)
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    by_id = {row["intent_id"]: row for row in book["positions"]}
    assert by_id["qi-a"]["planned_stop"] == 91
    assert by_id["qi-b"]["planned_stop"] == 2100
    assert by_id["qi-a"]["recorded_stop"] is None
    assert by_id["qi-b"]["be_recorded"] is None


def test_malformed_preview_stop_is_none(tmp_path: Path) -> None:
    cases = (
        ("qi-bad-json", "{"),
        ("qi-array", "[90]"),
        ("qi-zero", '{"stop": 0}'),
        ("qi-neg", '{"stop": -1}'),
        ("qi-nan", '{"stop": "NaN"}'),
        ("qi-missing", '{"limit": 100}'),
    )
    conn = open_db(tmp_path / "jarvise.db")
    try:
        for intent_id, preview in cases:
            symbol = f"{intent_id.replace('-', '')}USDT"
            _open_intent(conn, intent_id=intent_id, venue="paper", symbol=symbol, side="long")
            _preview(conn, intent_id=intent_id, symbol=symbol, side="long", preview_json=preview)
        _open_intent(conn, intent_id="qi-absent", venue="paper", symbol="ABSENTUSDT", side="long")
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    by_id = {row["intent_id"]: row for row in book["positions"]}
    for intent_id, _preview_json in cases:
        assert by_id[intent_id]["planned_stop"] is None
        assert by_id[intent_id]["recorded_stop"] is None
        assert by_id[intent_id]["be_recorded"] is None
    assert by_id["qi-absent"]["planned_stop"] is None


def test_flat_intent_with_unused_fallback_slots_is_flat(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES ('qi-flat', 'paper', 'fp-secret', 'BTCUSDT', 'scan', 'FLAT', 1, 50)
            """
        )
        for slot in ("sl0", "sl1", "c0"):
            _attempt(
                conn,
                attempt_id=f"qa-{slot}",
                intent_id="qi-flat",
                venue="paper",
                symbol="BTCUSDT",
                state="PLANNED",
                planned_slot=slot,
                planned_used=0,
            )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    assert book["status"] == "flat"
    assert book["positions"] == []
    assert book["orders"] == []
    assert "fp-secret" not in str(book)


def test_used_planned_fallback_and_unknown_held_are_kept(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-used", venue="paper", symbol="BTCUSDT", side="long")
        _attempt(
            conn,
            attempt_id="qa-used",
            intent_id="qi-used",
            venue="paper",
            symbol="BTCUSDT",
            state="PLANNED",
            planned_slot="sl0",
            planned_used=1,
        )
        _attempt(
            conn,
            attempt_id="qa-held",
            intent_id="qi-used",
            venue="live",
            symbol="BTCUSDT",
            state="UNKNOWN_HELD",
            planned_slot=None,
        )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    by_id = {row["attempt_id"]: row for row in book["orders"]}
    assert set(by_id) == {"qa-used", "qa-held"}
    assert by_id["qa-used"]["venue"] == "paper"
    assert by_id["qa-held"]["venue"] == "live"
    assert by_id["qa-held"]["state"] == "UNKNOWN_HELD"
    assert "account_fp" not in by_id["qa-used"]
    assert "fp-secret" not in str(book)


def test_paper_intent_with_unrelated_live_watch_is_not_proven_mixed(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-paper", venue="paper", symbol="BTCUSDT", side="long")
        conn.execute(
            """
            INSERT INTO assist_watch_position
            (symbol, position_side, side, entry, qty, last_seen_ms)
            VALUES ('BTCUSDT', 'BOTH', 'long', 100, 0.05, 50)
            """
        )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    row = book["positions"][0]
    assert row["venue"] == "paper"
    assert row["mixed"] is None
    assert row["mixed"] is not True
    assert row["mixed"] is not False


def test_intent_without_watch_evidence_is_not_proven_exclusive(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-solo", venue="paper", symbol="ETHUSDT", side="short")
        conn.commit()
        book = project_quick_book(conn, as_of_ms=60)
    finally:
        conn.close()
    row = book["positions"][0]
    assert row["mixed"] is None
    assert row["mixed"] is not True
    assert row["mixed"] is not False


def test_twenty_six_working_attempts_are_truncated_before_the_row_cap(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _open_intent(conn, intent_id="qi-cap", venue="paper", symbol="BTCUSDT", side="long")
        for index in range(26):
            _attempt(
                conn,
                attempt_id=f"qa-{index:02d}",
                intent_id="qi-cap",
                venue="paper",
                symbol="BTCUSDT",
                state="SENT",
                planned_slot=None,
                updated_at_ms=50 + index,
            )
        conn.commit()
        book = project_quick_book(conn, as_of_ms=80)
    finally:
        conn.close()
    assert len(book["orders"]) == 25
    assert book["truncated"] is True
    assert book["status"] == "open"
