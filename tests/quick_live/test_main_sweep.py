"""PR-2e: read-only Quick ids that Main jv- sweeps skip."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from jarvise_assist.quick_live.main_sweep import (
    QuickSweepReadError,
    quick_sweep_exempt_ids,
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
        assert ids == frozenset(
            {
                "jv-quicklive000-sl0",
                "jv-planned00000-sl1",
                "jv-aborted00000-sl0",
                "jv-written00000-sl0",
                "jv-cancelown000-c0",
                "jv-canceltarget-sl0",
            }
        )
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


def test_without_exempt_ids_keeps_order_and_empty_is_identity() -> None:
    ids = ("jv-main-sl0", "jv-quick-sl0", "jv-main-sl1")
    assert without_exempt_ids(ids, frozenset()) == ids
    assert without_exempt_ids(ids, frozenset({"jv-quick-sl0"})) == ("jv-main-sl0", "jv-main-sl1")
