"""Migration 49 is additive, idempotent, and does not rewrite existing rows."""

from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path

import pytest
from tests.quick_live.support import Clock, arm, connect

from jarvise_assist.quick_live.repo import acquire_symbol_lease
from jarvise_ingest.db import (
    _ASSIST_QUICK_LIVE_LEASE_SQL,
    SCHEMA_VERSION,
    _migrate_assist_quick_live_lease,
    open_db,
)


def test_migration_49_sql_is_create_if_not_exists_only() -> None:
    source = inspect.getsource(_migrate_assist_quick_live_lease)
    blob = "\n".join(_ASSIST_QUICK_LIVE_LEASE_SQL).upper()
    assert ".executescript(" not in source
    assert "ALTER " not in blob
    assert "INSERT " not in blob
    assert "DELETE " not in blob
    assert len(_ASSIST_QUICK_LIVE_LEASE_SQL) == 4
    for statement in _ASSIST_QUICK_LIVE_LEASE_SQL:
        assert "IF NOT EXISTS" in statement


def test_migration_49_rerun_does_not_write(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        armed = arm(conn)
        assert armed.ok
        clock = Clock(1_000_000, 50_000)
        grant = acquire_symbol_lease(
            conn,
            "live",
            armed.account_fp or "",
            "BTCUSDT",
            "entry-1",
            clock.wall,
            clock.mono,
            purpose="entry",
        )
        assert grant.ok and grant.epoch == 1
        master_before = _master(conn)
        changes = conn.total_changes
        _migrate_assist_quick_live_lease(conn)
        conn.commit()
        assert conn.total_changes == changes
        assert _master(conn) == master_before
        row = conn.execute(
            "SELECT epoch, holder_id FROM assist_quick_lease WHERE symbol='BTCUSDT'"
        ).fetchone()
        assert row is not None
        assert int(row["epoch"]) == 1 and row["holder_id"] == "entry-1"
        _migrate_assist_quick_live_lease(conn)
        conn.commit()
        assert conn.total_changes == changes
    finally:
        conn.close()


def test_epoch_update_cannot_decrease(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        armed = arm(conn)
        acquire_symbol_lease(conn, "live", armed.account_fp or "", "ETHUSDT", "h", 10, 10, purpose="entry")
        with pytest.raises(sqlite3.Error, match="lease epoch never decreases"):
            conn.execute(
                """
                UPDATE assist_quick_lease
                SET epoch = epoch - 1
                WHERE symbol='ETHUSDT'
                """
            )
        conn.rollback()
        epoch = conn.execute("SELECT epoch FROM assist_quick_lease WHERE symbol='ETHUSDT'").fetchone()
        assert epoch is not None and int(epoch["epoch"]) == 1
    finally:
        conn.close()


def test_upgrade_from_48_is_additive(tmp_path: Path) -> None:
    path = tmp_path / "from48.db"
    conn = open_db(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen,
                position_gen, client_order_id, state, planned_used, created_at_ms,
                updated_at_ms
            ) VALUES (
                'keep-1', 'intent-keep', 'live', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                'BTCUSDT', 'entry', 0, 0, 'cid-keep', 'ABORTED', 0, 1, 1
            )
            """
        )
        conn.execute("DROP TABLE assist_quick_lease")
        conn.execute("DROP TABLE assist_quick_intent")
        conn.execute("DROP TRIGGER IF EXISTS assist_quick_lease_epoch_monotonic")
        conn.execute("PRAGMA user_version = 48")
        conn.commit()
    finally:
        conn.close()
    again = open_db(path)
    try:
        version = again.execute("PRAGMA user_version").fetchone()
        assert version is not None and int(version[0]) == SCHEMA_VERSION
        kept = again.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='keep-1'").fetchone()
        assert kept is not None and kept["state"] == "ABORTED"
        assert again.execute("SELECT COUNT(*) FROM assist_quick_lease").fetchone()[0] == 0
        assert again.execute("SELECT COUNT(*) FROM assist_quick_intent").fetchone()[0] == 0
    finally:
        again.close()


def _master(conn: sqlite3.Connection) -> list[tuple[str, str, str | None]]:
    rows = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    return [
        (str(row["type"]), str(row["name"]), None if row["sql"] is None else str(row["sql"])) for row in rows
    ]
