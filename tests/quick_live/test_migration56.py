"""Migration 56: bot-Quick day record and streak lock. Additive and idempotent."""

from __future__ import annotations

import inspect
from pathlib import Path

from jarvise_ingest.db import (
    _ASSIST_QUICK_POLICY_SQL,
    MIGRATIONS,
    SCHEMA_VERSION,
    _migrate_assist_quick_policy,
    migrate,
    open_db,
    schema_version,
)

_TABLES = ("assist_quick_day_record", "assist_quick_streak_lock")


def test_migration_56_sql_is_create_if_not_exists_only() -> None:
    source = inspect.getsource(_migrate_assist_quick_policy)
    blob = "\n".join(_ASSIST_QUICK_POLICY_SQL).upper()
    assert ".executescript(" not in source
    assert "ALTER " not in blob
    assert "INSERT " not in blob
    assert "DELETE " not in blob
    assert len(_ASSIST_QUICK_POLICY_SQL) == 2
    for statement in _ASSIST_QUICK_POLICY_SQL:
        assert "IF NOT EXISTS" in statement
    policy = next(row for row in MIGRATIONS if row[0] == 56)
    assert policy[1] == "assist_quick_policy"
    assert policy[3] is True
    assert MIGRATIONS[-1][0] == 58
    assert MIGRATIONS[-1][1] == "assist_quick_setup_legs"
    assert MIGRATIONS[-1][3] is True
    assert SCHEMA_VERSION == 58


def test_fresh_db_is_56_and_rerun_writes_nothing(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "fresh.db")
    try:
        assert schema_version(conn) == 58
        for name in _TABLES:
            assert conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0
        changes = conn.total_changes
        _migrate_assist_quick_policy(conn)
        conn.commit()
        assert conn.total_changes == changes
        assert migrate(conn) == []
    finally:
        conn.close()


def test_upgrade_from_55_opens_and_keeps_old_rows(tmp_path: Path) -> None:
    path = tmp_path / "from55.db"
    conn = open_db(path)
    try:
        conn.execute("UPDATE assist_quick_settings SET risk_pct=0.5 WHERE id=1")
        conn.commit()
        for name in _TABLES:
            conn.execute(f"DROP TABLE {name}")
        conn.execute("PRAGMA user_version = 55")
        conn.commit()
    finally:
        conn.close()
    again = open_db(path)
    try:
        assert schema_version(again) == 58
        risk = again.execute("SELECT risk_pct FROM assist_quick_settings WHERE id=1").fetchone()
        assert risk is not None and float(risk[0]) == 0.5
        for name in _TABLES:
            assert again.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0
        assert migrate(again) == []
    finally:
        again.close()
