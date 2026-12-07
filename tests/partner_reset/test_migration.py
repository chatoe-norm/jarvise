"""Migration 50: additive epoch tables. The version number is the MIGRATIONS pin."""

from __future__ import annotations

import inspect
import sqlite3

import pytest

from jarvise_assist import partner_store as ps
from jarvise_ingest.db import (
    _PARTNER_LEDGER_EPOCH_SQL,
    MIGRATIONS,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    _migrate_partner_ledger_epoch,
    connect,
    migrate,
    open_db,
    schema_version,
)

TABLES = ("partner_epoch", "partner_epoch_partner", "partner_epoch_request")
TRIGGERS = (
    "partner_epoch_no_update",
    "partner_epoch_no_delete",
    "partner_epoch_partner_no_update",
    "partner_epoch_partner_no_delete",
    "partner_epoch_request_no_update",
    "partner_epoch_request_no_delete",
)


def _step(version: int) -> tuple[int, str, object, bool]:
    found = [row for row in MIGRATIONS if row[0] == version]
    assert len(found) == 1, version
    return found[0]


def test_epoch_migration_is_head_and_idempotent(tmp_path) -> None:
    version, name, _fn, repair = _step(50)
    assert version == 50
    assert name == "partner_ledger_epoch"
    assert repair is True
    username = _step(51)
    assert username[1] == "partner_username"
    source = inspect.getsource(_migrate_partner_ledger_epoch)
    assert ".executescript(" not in source
    blob = "\n".join(_PARTNER_LEDGER_EPOCH_SQL)
    upper = blob.upper()
    assert "ALTER " not in upper
    assert "INSERT INTO" not in upper
    assert "DELETE FROM" not in upper
    for statement in _PARTNER_LEDGER_EPOCH_SQL:
        head = statement.strip().upper()
        assert head.startswith("CREATE ")

    conn = open_db(tmp_path / "fresh.db")
    try:
        assert schema_version(conn) == SCHEMA_VERSION
        assert SCHEMA_VERSION >= 51
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        for table in TABLES:
            assert table in names
            count = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
            assert count is not None and int(count[0]) == 0
        epoch_cols = {row[1] for row in conn.execute("PRAGMA table_info(partner_epoch)")}
        assert "cutover_event_id" in epoch_cols
        assert "cutover_event_rowid" in epoch_cols
        for trigger in TRIGGERS:
            assert trigger in names
        assert migrate(conn) == []
    finally:
        conn.close()


def test_upgrade_from_49_keeps_rows_and_rejects_mutation(tmp_path) -> None:
    path = tmp_path / "from49.db"
    conn = connect(path)
    try:
        conn.executescript(SCHEMA_SQL)
        epoch = _step(50)
        username = _step(51)
        for version, _name, fn, _repair in MIGRATIONS:
            if version >= epoch[0]:
                break
            fn(conn)
            conn.execute(f"PRAGMA user_version = {int(version)}")
        conn.commit()
        assert schema_version(conn) == 49
        created = ps.create_partner(conn, name="Keep", is_admin=True, now_ms=1)
        assert created["ok"]
        partner_id = str(created["partner_id"])
        applied = migrate(conn)
        assert applied[:2] == [
            f"{epoch[0]}:{epoch[1]}",
            f"{username[0]}:{username[1]}",
        ]
        assert applied == [f"{v}:{n}" for v, n, _fn, _r in MIGRATIONS if v >= epoch[0]]
        assert schema_version(conn) == SCHEMA_VERSION
        assert SCHEMA_VERSION >= username[0]
        kept = ps.get_partner(conn, partner_id)
        assert kept is not None and str(kept["name"]) == "Keep"
        assert migrate(conn) == []

        decision = conn.execute("SELECT MAX(id) FROM owner_decision_log").fetchone()
        conn.execute(
            """
            INSERT INTO owner_decision_log (at_ms, kind, reason, actor, payload_json)
            VALUES (1, 'partner_ledger_reset', 'upgrade check', 'owner', '{}')
            """
        )
        log_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        del decision
        conn.execute(
            """
            INSERT INTO partner_epoch (
                reset_id, cutover_event_rowid, cutover_at_ms, applied_at_ms, nav_seed,
                account_value_micro, seed_total_units_e8, restart_join_clock, inputs_digest,
                settings_json, backup_path, backup_sha256, decision_log_id, note
            ) VALUES ('up', 0, 1, 1, '1', 1, 0, 1, 'd', '{}', 'b', 's', ?, 'note')
            """,
            (log_id,),
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE partner_epoch SET note = 'x' WHERE reset_id = 'up'")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("DELETE FROM partner_epoch WHERE reset_id = 'up'")
        _migrate_partner_ledger_epoch(conn)
        still = conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()
        assert still is not None and int(still[0]) == 1
    finally:
        conn.close()
