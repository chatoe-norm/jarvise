"""Migration 50: lease no-delete trigger and inert override table."""

from __future__ import annotations

import inspect
import re
import sqlite3
from pathlib import Path

import pytest
from tests.quick_live.support import arm, connect

from jarvise_assist.quick_live.repo import acquire_symbol_lease
from jarvise_ingest.db import (
    _ASSIST_QUICK_LIVE_LEDGER_SQL,
    _migrate_assist_quick_live_ledger,
    open_db,
)

# Same REPLACE shape as the attempt-table pin, aimed at the lease table.
_REPLACE_LEASE = re.compile(
    r"""(?:INSERT\s+OR\s+)?REPLACE\s+INTO\s+(?:["'`\[]\s*assist_quick_lease\b|assist_quick_lease\b|["'`]\s*\|\||\{|%s|\?|\|\|)""",
    re.IGNORECASE,
)


def test_migration_50_sql_is_create_if_not_exists_only() -> None:
    source = inspect.getsource(_migrate_assist_quick_live_ledger)
    blob = "\n".join(_ASSIST_QUICK_LIVE_LEDGER_SQL)
    upper = blob.upper()
    assert ".executescript(" not in source
    assert "ALTER " not in upper
    assert "INSERT " not in upper
    assert "DELETE FROM" not in upper
    assert "BEFORE DELETE" in upper
    assert len(_ASSIST_QUICK_LIVE_LEDGER_SQL) == 2
    for statement in _ASSIST_QUICK_LIVE_LEDGER_SQL:
        assert "IF NOT EXISTS" in statement


def test_fresh_db_is_50_and_rerun_writes_nothing(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()
        assert version is not None and int(version[0]) == 50
        armed = arm(conn)
        grant = acquire_symbol_lease(
            conn,
            "live",
            armed.account_fp or "",
            "BTCUSDT",
            "entry-1",
            1_000,
            1_000,
            purpose="entry",
        )
        assert grant.ok and grant.epoch == 1
        master = _master(conn)
        changes = conn.total_changes
        _migrate_assist_quick_live_ledger(conn)
        conn.commit()
        assert conn.total_changes == changes
        assert _master(conn) == master
        _migrate_assist_quick_live_ledger(conn)
        conn.commit()
        assert conn.total_changes == changes
        row = conn.execute("SELECT epoch, holder_id FROM assist_quick_lease").fetchone()
        assert row is not None and int(row["epoch"]) == 1 and row["holder_id"] == "entry-1"
    finally:
        conn.close()


def test_upgrade_from_49_keeps_lease_rows(tmp_path: Path) -> None:
    path = tmp_path / "from49.db"
    conn = connect(tmp_path, "from49.db")
    try:
        armed = arm(conn)
        acquire_symbol_lease(
            conn, "live", armed.account_fp or "", "ETHUSDT", "holder", 10, 10, purpose="entry"
        )
        conn.execute("DROP TRIGGER IF EXISTS assist_quick_lease_no_delete")
        conn.execute("DROP TABLE IF EXISTS assist_quick_inert_setting")
        conn.execute("PRAGMA user_version = 49")
        conn.commit()
    finally:
        conn.close()
    again = open_db(path)
    try:
        version = again.execute("PRAGMA user_version").fetchone()
        assert version is not None and int(version[0]) == 50
        row = again.execute("SELECT epoch, holder_id FROM assist_quick_lease").fetchone()
        assert row is not None and int(row["epoch"]) == 1 and row["holder_id"] == "holder"
        assert again.execute("SELECT COUNT(*) FROM assist_quick_inert_setting").fetchone()[0] == 0
        trigger = again.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'assist_quick_lease_no_delete'"
        ).fetchone()
        assert trigger is not None and "lease rows are never deleted" in str(trigger["sql"])
    finally:
        again.close()


def test_lease_delete_rejected_and_replace_needs_recursive_triggers(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        conn.execute(
            """
            INSERT INTO assist_quick_lease (
                venue, account_fp, symbol, holder_id, epoch, expires_at_ms,
                expires_mono_ms, acquired_at_ms, renewed_at_ms
            ) VALUES ('live', 'fp', 'BTCUSDT', 'h', 1, 10, 10, 1, 1)
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="lease rows are never deleted"):
            conn.execute("DELETE FROM assist_quick_lease")
        kept = conn.execute("SELECT epoch FROM assist_quick_lease").fetchone()
        assert kept is not None and int(kept["epoch"]) == 1

        # Default recursive_triggers=OFF: INSERT OR REPLACE deletes without firing
        # BEFORE DELETE. Repo code must not use that statement (grep below).
        conn.execute(
            """
            INSERT OR REPLACE INTO assist_quick_lease (
                venue, account_fp, symbol, holder_id, epoch, expires_at_ms,
                expires_mono_ms, acquired_at_ms, renewed_at_ms
            ) VALUES ('live', 'fp', 'BTCUSDT', 'h2', 2, 20, 20, 2, 2)
            """
        )
        replaced = conn.execute("SELECT holder_id, epoch FROM assist_quick_lease").fetchone()
        assert replaced is not None
        assert replaced["holder_id"] == "h2" and int(replaced["epoch"]) == 2

        conn.execute("PRAGMA recursive_triggers = ON")
        with pytest.raises(sqlite3.IntegrityError, match="lease rows are never deleted"):
            conn.execute(
                """
                INSERT OR REPLACE INTO assist_quick_lease (
                    venue, account_fp, symbol, holder_id, epoch, expires_at_ms,
                    expires_mono_ms, acquired_at_ms, renewed_at_ms
                ) VALUES ('live', 'fp', 'BTCUSDT', 'h3', 3, 30, 30, 3, 3)
                """
            )
        still = conn.execute("SELECT holder_id, epoch FROM assist_quick_lease").fetchone()
        assert still is not None
        assert still["holder_id"] == "h2" and int(still["epoch"]) == 2
    finally:
        conn.close()

    root = Path(__file__).resolve().parents[2] / "src"
    for path in root.rglob("*.py"):
        assert _REPLACE_LEASE.search(path.read_text(encoding="utf-8")) is None, path


def _master(conn: sqlite3.Connection) -> list[tuple[str, str, str | None]]:
    rows = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    return [
        (str(row["type"]), str(row["name"]), None if row["sql"] is None else str(row["sql"])) for row in rows
    ]
