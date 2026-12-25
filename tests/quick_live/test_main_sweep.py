"""PR-2e: read-only Quick ids that Main jv- sweeps skip."""

from __future__ import annotations

import ast
import re
import sqlite3
from pathlib import Path

import pytest

from jarvise_assist.quick_live import main_sweep
from jarvise_assist.quick_live.main_sweep import (
    _ATTEMPT_STATES,
    _EXEMPT_STATES,
    _OUTCOMES,
    QuickSweepReadError,
    quick_sweep_exempt_ids,
    quick_sweep_exemption_on,
    without_exempt_ids,
)
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.settings_inert import canonical_inert_text, inert_by_name, inert_text
from jarvise_ingest.db import open_db

_NOW = 1_700_000_000_000


def _attempt(conn: sqlite3.Connection, **overrides: object) -> None:
    row: dict[str, object] = {
        "attempt_id": "att-1",
        "intent_id": "intent-1",
        "venue": "demo",
        "account_fp": "fp",
        "symbol": "DOGEUSDT",
        "leg": "sl",
        "client_order_id": "jv-quicklive000-sl0",
        "state": "ACCEPTED_NOT_TERMINAL",
        "created_at_ms": 1,
        "updated_at_ms": 1,
    }
    row.update(overrides)
    cols = list(row)
    conn.execute(
        f"INSERT INTO assist_quick_attempt ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        tuple(row[col] for col in cols),
    )


def _ref(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    attempt_id: str,
    exchange_id: str = "55",
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_order_ref (
            venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id,
            role, parent_exchange_id, created_at_ms
        ) VALUES ('demo', 'fp', ?, 'algo', ?, ?, 'intent-1', 'created', NULL, 1)
        """,
        (symbol, exchange_id, attempt_id),
    )


def test_setting_defaults_and_validation() -> None:
    entry = inert_by_name("qswex")
    assert entry is not None
    assert entry.key == "quick_main_sweep_exempt"
    assert entry.default == "on"
    assert inert_text(entry.key) == "on"
    assert canonical_inert_text(entry.key, "off") == "off"
    assert canonical_inert_text(entry.key, "on") == "on"
    with pytest.raises(ValueError):
        canonical_inert_text(entry.key, "ON")
    with pytest.raises(ValueError):
        canonical_inert_text(entry.key, "maybe")


def test_default_on_exempts_non_terminal_and_not_terminal(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "ids.db")
    try:
        _attempt(conn, attempt_id="live", client_order_id="jv-quicklive000-sl0")
        _attempt(
            conn,
            attempt_id="planned",
            client_order_id="jv-planned00000-sl1",
            state="PLANNED",
            planned_slot="sl1",
            planned_used=0,
        )
        _attempt(
            conn,
            attempt_id="aborted",
            client_order_id="jv-aborted00000-sl0",
            state="ABORTED",
            leg="entry",
        )
        _attempt(
            conn,
            attempt_id="written",
            client_order_id="jv-written00000-sl0",
            state="WRITTEN_OFF",
        )
        _attempt(
            conn,
            attempt_id="done",
            client_order_id="jv-terminal0000-sl0",
            state="TERMINAL",
            terminal_outcome="CANCELED",
        )
        _attempt(
            conn,
            attempt_id="other",
            symbol="ETHUSDT",
            client_order_id="jv-ethonly00000-sl0",
        )
        _attempt(
            conn,
            attempt_id="cancel-1",
            leg="cancel",
            state="SENT",
            client_order_id="jv-cancelown000-c0",
            target_client_order_id="jv-canceltarget-sl0",
        )
        conn.commit()
        before = conn.total_changes
        ids = quick_sweep_exempt_ids(conn, symbol="dogeusdt")
        assert conn.total_changes == before
        assert conn.in_transaction is False
        assert _EXEMPT_STATES == _ATTEMPT_STATES - {"TERMINAL", "ABORTED"}
        assert "ABORTED" not in _EXEMPT_STATES
        assert "WRITTEN_OFF" in _EXEMPT_STATES
        assert "PLANNED" in _EXEMPT_STATES
        assert ids == frozenset(
            {
                "jv-quicklive000-sl0",
                "jv-planned00000-sl1",
                "jv-written00000-sl0",
                "jv-cancelown000-c0",
                "jv-canceltarget-sl0",
            }
        )
        assert "jv-aborted00000-sl0" not in ids
        assert "jv-terminal0000-sl0" not in ids
        assert "jv-ethonly00000-sl0" not in ids
    finally:
        conn.close()


def test_order_ref_contributes_attempt_ids_for_its_symbol(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "ref.db")
    try:
        _attempt(
            conn,
            attempt_id="eth-live",
            symbol="ETHUSDT",
            client_order_id="jv-ethlive00000-sl0",
            state="SENT",
        )
        _attempt(
            conn,
            attempt_id="eth-done",
            symbol="ETHUSDT",
            client_order_id="jv-ethdone00000-sl0",
            state="TERMINAL",
            terminal_outcome="FILLED",
        )
        _ref(conn, symbol="DOGEUSDT", attempt_id="eth-live", exchange_id="71")
        _ref(conn, symbol="DOGEUSDT", attempt_id="eth-done", exchange_id="72")
        conn.commit()
        assert quick_sweep_exempt_ids(conn, symbol="DOGEUSDT") == frozenset({"jv-ethlive00000-sl0"})
    finally:
        conn.close()


def test_orphan_order_ref_is_bad_data(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "orphan.db")
    try:
        _ref(conn, symbol="DOGEUSDT", attempt_id="missing", exchange_id="9")
        conn.commit()
        with pytest.raises(QuickSweepReadError) as exc:
            quick_sweep_exempt_ids(conn, symbol="DOGEUSDT")
        assert exc.value.cause_type == "ValueError"
        assert str(exc.value) == "ValueError"
    finally:
        conn.close()


def test_setting_off_skips_attempt_and_ref_reads(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "off.db")
    try:
        _attempt(conn)
        conn.commit()
        assert set_inert_override(conn, "qswex", "off", _NOW).ok is True

        class _Spy:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner
                self.sqls: list[str] = []

            def execute(self, sql: str, params: object = ()) -> sqlite3.Cursor:
                self.sqls.append(str(sql))
                return self._inner.execute(sql, params)

        spy = _Spy(conn)
        assert quick_sweep_exempt_ids(spy, symbol="DOGEUSDT") == frozenset()  # type: ignore[arg-type]
        joined = "\n".join(spy.sqls)
        assert "assist_quick_inert_setting" in joined
        assert "assist_quick_attempt" not in joined
        assert "assist_quick_order_ref" not in joined
    finally:
        conn.close()


def test_missing_table_and_bad_client_id_fail_closed(tmp_path: Path) -> None:
    missing = open_db(tmp_path / "missing.db")
    try:
        missing.execute("DROP TABLE assist_quick_attempt")
        missing.commit()
        with pytest.raises(QuickSweepReadError) as exc:
            quick_sweep_exempt_ids(missing, symbol="DOGEUSDT")
        assert exc.value.cause_type == "OperationalError"
        assert "no such table" not in str(exc.value)
    finally:
        missing.close()

    bad = open_db(tmp_path / "bad.db")
    try:
        _attempt(bad, client_order_id="")
        bad.commit()
        with pytest.raises(QuickSweepReadError) as exc:
            quick_sweep_exempt_ids(bad, symbol="DOGEUSDT")
        assert exc.value.cause_type == "ValueError"
        assert "jv-" not in str(exc.value)
    finally:
        bad.close()


def test_bad_client_id_on_terminal_or_aborted_does_not_fail_closed(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "bad-terminal.db")
    try:
        _attempt(
            conn,
            attempt_id="bad-term",
            client_order_id="",
            state="TERMINAL",
            terminal_outcome="CANCELED",
        )
        _attempt(
            conn,
            attempt_id="bad-abort",
            client_order_id=" ",
            state="ABORTED",
            leg="entry",
        )
        _attempt(conn, attempt_id="live", client_order_id="jv-quicklive000-sl0")
        conn.commit()
        assert quick_sweep_exempt_ids(conn, symbol="DOGEUSDT") == frozenset({"jv-quicklive000-sl0"})
    finally:
        conn.close()


def test_state_and_outcome_sets_match_schema(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "schema.db")
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'assist_quick_attempt'"
        ).fetchone()
        assert row is not None
        sql = str(row[0])
        assert _in_list(sql, "state") == _ATTEMPT_STATES
        assert _in_list(sql, "terminal_outcome") == _OUTCOMES
    finally:
        conn.close()


def test_symbol_predicate_is_equality_on_the_column() -> None:
    assert "UPPER(" not in main_sweep._ATTEMPT_SQL
    assert "WHERE symbol = ?" in main_sweep._ATTEMPT_SQL
    assert "UPPER(" not in main_sweep._REF_SQL
    assert "WHERE r.symbol = ?" in main_sweep._REF_SQL


def test_main_sweep_imports_are_stdlib_and_settings_inert() -> None:
    path = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live" / "main_sweep.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.append(node.module or "")
    allowed = {
        "__future__",
        "sqlite3",
        "collections.abc",
        "contextlib",
        "jarvise_assist.quick_live.settings_inert",
    }
    assert set(modules) <= allowed
    assert modules
    joined = "\n".join(modules)
    assert "repo" not in joined
    assert "ledger" not in joined


def test_exemption_on_is_one_setting_read(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "on.db")
    try:
        assert quick_sweep_exemption_on(conn) is True
        assert set_inert_override(conn, "qswex", "off", _NOW).ok is True

        class _Spy:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner
                self.sqls: list[str] = []

            def execute(self, sql: str, params: object = ()) -> sqlite3.Cursor:
                self.sqls.append(str(sql))
                return self._inner.execute(sql, params)

        spy = _Spy(conn)
        assert quick_sweep_exemption_on(spy) is False  # type: ignore[arg-type]
        joined = "\n".join(spy.sqls)
        assert joined.count("assist_quick_inert_setting") == 1
        assert "assist_quick_attempt" not in joined
        assert "assist_quick_order_ref" not in joined
    finally:
        conn.close()


def _in_list(sql: str, column: str) -> frozenset[str]:
    match = re.search(rf"\b{column}\b\s+TEXT\b.*?\)", sql, re.DOTALL)
    assert match is not None, column
    found = re.findall(r"'([A-Z_]+)'", match.group(0))
    assert found, column
    return frozenset(found)


def test_without_exempt_ids_keeps_order_and_empty_is_identity() -> None:
    ids = ("jv-main-sl0", "jv-quick-sl0", "jv-main-sl1")
    assert without_exempt_ids(ids, frozenset()) == ids
    assert without_exempt_ids(ids, frozenset({"jv-quick-sl0"})) == ("jv-main-sl0", "jv-main-sl1")


def test_paper_rows_do_not_change_main_exempt_ids(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "paper-sweep.db")
    try:
        _attempt(conn, attempt_id="live", client_order_id="jv-quicklive000-sl0")
        conn.commit()
        before = quick_sweep_exempt_ids(conn, symbol="DOGEUSDT")
        _attempt(
            conn,
            attempt_id="paper-planned",
            venue="paper",
            client_order_id="jv-paperplan000-sl0",
            state="PLANNED",
            planned_slot="sl0",
        )
        conn.execute(
            """
            INSERT INTO assist_quick_order_ref (
                venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id,
                role, parent_exchange_id, created_at_ms
            ) VALUES ('paper', 'fp', 'DOGEUSDT', 'algo', '88', 'paper-planned', 'intent-1',
                      'created', NULL, 1)
            """
        )
        conn.commit()
        assert quick_sweep_exempt_ids(conn, symbol="DOGEUSDT") == before
        assert "jv-paperplan000-sl0" not in before
    finally:
        conn.close()


def test_malformed_paper_refs_do_not_raise(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "paper-bad-ref.db")
    try:
        _attempt(conn, attempt_id="live", client_order_id="jv-quicklive000-sl0")
        conn.execute(
            """
            INSERT INTO assist_quick_order_ref (
                venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id,
                role, parent_exchange_id, created_at_ms
            ) VALUES ('paper', 'fp', 'DOGEUSDT', 'algo', '77', 'missing-paper', 'intent-p',
                      'created', NULL, 1)
            """
        )
        conn.commit()
        ids = quick_sweep_exempt_ids(conn, symbol="DOGEUSDT")
        assert ids == frozenset({"jv-quicklive000-sl0"})
    finally:
        conn.close()
