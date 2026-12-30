"""PR-1 migration 48: schema, constraints, and idempotent upgrade."""

from __future__ import annotations

import inspect
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from jarvise_ingest.db import (
    _ASSIST_QUICK_LIVE_FOUNDATIONS_SQL,
    MIGRATIONS,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    _migrate_assist_quick_live_foundations,
    connect,
    migrate,
    open_db,
    schema_version,
)
from jarvise_ingest.retention import PRUNABLE_TABLES, prune

NEW_TABLES = (
    "assist_quick_identity",
    "assist_quick_account",
    "assist_quick_attempt",
    "assist_quick_event",
    "assist_quick_heartbeat",
    "assist_quick_rate_state",
    "assist_quick_ledger_entry",
    "assist_quick_ledger_watermark",
    "assist_quick_inert_setting",
)

# name, type, notnull, default, pk position
_COLUMNS: dict[str, list[tuple[str, str, int, str | None, int]]] = {
    "assist_quick_identity": [
        ("intent_id", "TEXT", 1, None, 1),
        ("venue", "TEXT", 1, None, 0),
        ("account_fp", "TEXT", 1, None, 0),
        ("trade_key_fp", "TEXT", 1, None, 0),
        ("read_key_fp", "TEXT", 1, None, 0),
        ("trade_key_id", "TEXT", 1, None, 0),
        ("read_key_id", "TEXT", 1, None, 0),
        ("credential_era", "INTEGER", 1, None, 0),
        ("origin", "TEXT", 1, None, 0),
        ("cfg_version", "INTEGER", 1, None, 0),
        ("position_gen", "INTEGER", 1, "0", 0),
        ("audit_degraded", "INTEGER", 1, "0", 0),
        ("symbol", "TEXT", 1, None, 0),
        ("stamped_at_ms", "INTEGER", 1, None, 0),
    ],
    "assist_quick_account": [
        ("venue", "TEXT", 1, None, 1),
        ("account_fp", "TEXT", 1, None, 0),
        ("fp_source", "TEXT", 1, None, 0),
        ("fp_scheme", "TEXT", 1, None, 0),
        ("trade_key_fp", "TEXT", 1, None, 0),
        ("read_key_fp", "TEXT", 1, None, 0),
        ("credential_era", "INTEGER", 1, "0", 0),
        ("rotation_pending", "INTEGER", 1, "0", 0),
        ("confirmed_by_owner", "INTEGER", 1, "0", 0),
        ("confirmed_at_ms", "INTEGER", 0, None, 0),
        ("updated_at_ms", "INTEGER", 1, None, 0),
    ],
    "assist_quick_attempt": [
        ("attempt_id", "TEXT", 1, None, 1),
        ("intent_id", "TEXT", 1, None, 0),
        ("venue", "TEXT", 1, None, 0),
        ("account_fp", "TEXT", 1, None, 0),
        ("symbol", "TEXT", 1, None, 0),
        ("leg", "TEXT", 1, None, 0),
        ("leg_gen", "INTEGER", 1, "0", 0),
        ("position_gen", "INTEGER", 1, "0", 0),
        ("epoch", "INTEGER", 0, None, 0),
        ("client_order_id", "TEXT", 1, None, 0),
        ("state", "TEXT", 1, None, 0),
        ("terminal_outcome", "TEXT", 0, None, 0),
        ("planned_slot", "TEXT", 0, None, 0),
        ("planned_used", "INTEGER", 1, "0", 0),
        ("dispatch_signed_ts_ms", "INTEGER", 0, None, 0),
        ("dispatch_recv_window_ms", "INTEGER", 0, None, 0),
        ("dispatch_payload_hash", "TEXT", 0, None, 0),
        ("dispatch_lease_expires_mono_ms", "INTEGER", 0, None, 0),
        ("dispatch_lease_expires_wall_ms", "INTEGER", 0, None, 0),
        ("exchange_order_id", "TEXT", 0, None, 0),
        ("target_client_order_id", "TEXT", 0, None, 0),
        ("target_exchange_order_id", "TEXT", 0, None, 0),
        ("created_at_ms", "INTEGER", 1, None, 0),
        ("updated_at_ms", "INTEGER", 1, None, 0),
    ],
    "assist_quick_event": [
        ("id", "INTEGER", 0, None, 1),
        ("intent_id", "TEXT", 0, None, 0),
        ("attempt_id", "TEXT", 0, None, 0),
        ("venue", "TEXT", 0, None, 0),
        ("symbol", "TEXT", 0, None, 0),
        ("kind", "TEXT", 1, None, 0),
        ("epoch", "INTEGER", 0, None, 0),
        ("detail_json", "TEXT", 0, None, 0),
        ("created_at_ms", "INTEGER", 1, None, 0),
    ],
    "assist_quick_heartbeat": [
        ("worker", "TEXT", 1, None, 1),
        ("last_ok_ms", "INTEGER", 1, None, 0),
        ("quick_mode", "TEXT", 0, None, 0),
        ("guard_mode", "TEXT", 0, None, 0),
        ("updated_at_ms", "INTEGER", 1, None, 0),
    ],
    "assist_quick_rate_state": [
        ("venue", "TEXT", 1, None, 1),
        ("scope", "TEXT", 1, None, 2),
        ("scope_id", "TEXT", 1, None, 3),
        ("kind", "TEXT", 1, None, 4),
        ("interval_s", "INTEGER", 1, None, 5),
        ("used", "INTEGER", 1, "0", 0),
        ("limit_value", "INTEGER", 0, None, 0),
        ("window_start_ms", "INTEGER", 0, None, 0),
        ("cooldown_until_ms", "INTEGER", 0, None, 0),
        ("ban_until_ms", "INTEGER", 0, None, 0),
        ("updated_at_ms", "INTEGER", 1, None, 0),
    ],
    "assist_quick_ledger_entry": [
        ("id", "INTEGER", 0, None, 1),
        ("venue", "TEXT", 1, None, 0),
        ("account_fp", "TEXT", 1, None, 0),
        ("symbol", "TEXT", 1, None, 0),
        ("resource", "TEXT", 1, None, 0),
        ("source", "TEXT", 1, None, 0),
        ("source_id", "TEXT", 1, None, 0),
        ("entry_kind", "TEXT", 1, None, 0),
        ("amount", "TEXT", 1, None, 0),
        ("state", "TEXT", 1, None, 0),
        ("exchange_event_ts_ms", "INTEGER", 0, None, 0),
        ("created_at_ms", "INTEGER", 1, None, 0),
        ("updated_at_ms", "INTEGER", 1, None, 0),
    ],
    "assist_quick_ledger_watermark": [
        ("venue", "TEXT", 1, None, 1),
        ("account_fp", "TEXT", 1, None, 2),
        ("symbol", "TEXT", 1, None, 3),
        ("stream", "TEXT", 1, None, 4),
        ("server_ts", "INTEGER", 0, None, 0),
        ("last_trade_id", "INTEGER", 0, None, 0),
        ("applied_trade_id", "INTEGER", 0, None, 0),
        ("updated_at_ms", "INTEGER", 1, None, 0),
    ],
}

_CHECKS: dict[str, tuple[str, ...]] = {
    "assist_quick_identity": (
        "CHECK (venue IN ('demo','live','paper'))",
        "CHECK (credential_era >= 0)",
        "CHECK (position_gen >= 0)",
        "CHECK (audit_degraded IN (0,1))",
    ),
    "assist_quick_account": (
        "CHECK (venue IN ('demo','live','paper'))",
        "CHECK (fp_source IN ('uid','label'))",
        "CHECK (credential_era >= 0)",
        "CHECK (rotation_pending IN (0,1))",
        "CHECK (confirmed_by_owner IN (0,1))",
    ),
    "assist_quick_attempt": (
        "CHECK (leg IN ('entry','sl','tp1','tp2','close','limit','cancel','trim','margin','leverage'))",
        "CHECK (state IN ( 'PLANNED','RECORDED','SENT','ACCEPTED_NOT_TERMINAL',"
        " 'TERMINAL','UNKNOWN_HELD','ABORTED','WRITTEN_OFF'))",
        "CHECK (terminal_outcome IN ('FILLED','CANCELED','EXPIRED','REJECTED') OR terminal_outcome IS NULL)",
        "CHECK (planned_slot IN ('sl0','sl1','c0') OR planned_slot IS NULL)",
        "CHECK (planned_used IN (0,1))",
        "CHECK (leg = 'cancel' OR (target_client_order_id IS NULL AND target_exchange_order_id IS NULL))",
        "CHECK (leg <> 'cancel' OR target_client_order_id IS NOT NULL OR target_exchange_order_id IS NOT NULL)",
        "CHECK (leg <> 'cancel' OR exchange_order_id IS NULL)",
        "CHECK (state <> 'PLANNED' OR planned_slot IS NOT NULL)",
        "CHECK (planned_used = 0 OR planned_slot IS NOT NULL)",
        "CHECK ((state = 'TERMINAL') = (terminal_outcome IS NOT NULL))",
        "UNIQUE (venue, account_fp, client_order_id)",
    ),
    "assist_quick_event": ("CHECK (venue IN ('demo','live','paper') OR venue IS NULL)",),
    "assist_quick_rate_state": (
        "CHECK (venue IN ('demo','live','paper'))",
        "CHECK (scope IN ('ip','account'))",
        "CHECK (interval_s > 0)",
        "PRIMARY KEY (venue, scope, scope_id, kind, interval_s)",
    ),
    "assist_quick_ledger_entry": (
        "CHECK (resource IN ('risk','margin','slot','algo_slot'))",
        "CHECK (source IN ('intent','trade','snapshot','income'))",
        "CHECK (entry_kind IN ('reservation','exposure','realised'))",
        "CHECK (state IN ('open','consumed','released'))",
        "UNIQUE (venue, account_fp, symbol, resource, source, source_id, entry_kind)",
        "CHECK (entry_kind <> 'realised' OR exchange_event_ts_ms IS NOT NULL)",
    ),
    "assist_quick_ledger_watermark": (
        "CHECK (venue IN ('demo','live','paper'))",
        "CHECK (stream IN ('positions','open_orders','algo_orders','trades','income'))",
        "PRIMARY KEY (venue, account_fp, symbol, stream)",
    ),
}

_INDEXES: dict[str, tuple[str, tuple[str, ...], int, int]] = {
    "idx_assist_quick_identity_acct_symbol": (
        "assist_quick_identity",
        ("venue", "account_fp", "symbol"),
        0,
        0,
    ),
    "uq_assist_quick_attempt_planned_slot": (
        "assist_quick_attempt",
        ("intent_id", "planned_slot"),
        1,
        0,
    ),
    "uq_assist_quick_attempt_exchange_order": (
        "assist_quick_attempt",
        ("venue", "account_fp", "symbol", "exchange_order_id"),
        1,
        1,
    ),
    "idx_assist_quick_attempt_intent": ("assist_quick_attempt", ("intent_id",), 0, 0),
    "idx_assist_quick_attempt_symbol_state": (
        "assist_quick_attempt",
        ("venue", "account_fp", "symbol", "state"),
        0,
        0,
    ),
    "idx_assist_quick_event_intent": ("assist_quick_event", ("intent_id", "id"), 0, 0),
    "idx_assist_quick_ledger_symbol": (
        "assist_quick_ledger_entry",
        ("venue", "account_fp", "symbol", "resource"),
        0,
        0,
    ),
}

_TEXT_PKS = (
    ("assist_quick_identity", "intent_id"),
    ("assist_quick_account", "venue"),
    ("assist_quick_attempt", "attempt_id"),
    ("assist_quick_heartbeat", "worker"),
)

# Flag REPLACE INTO assist_quick_attempt, including a quoted, backticked, or
# bracketed name, any case, and newlines between the keywords. Also flag a
# dynamic target in that position (`{`, `%s`, `?`, or `||`), because a helper
# could resolve it to this table. REPLACE INTO of any other literal table is
# not a hit: the placeholder has to sit where the table name goes, not in VALUES.
_REPLACE_ATTEMPT = re.compile(
    r"""(?:INSERT\s+OR\s+)?REPLACE\s+INTO\s+(?:["'`\[]\s*assist_quick_attempt\b|assist_quick_attempt\b|["'`]\s*\|\||\{|%s|\?|\|\|)""",
    re.IGNORECASE,
)


def _norm(sql: str) -> str:
    return " ".join(sql.split())


def _table_sql(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
    assert row is not None and row["sql"], name
    return _norm(str(row["sql"]))


def _columns(conn: sqlite3.Connection, table: str) -> list[tuple[Any, ...]]:
    quoted = '"' + table.replace('"', '""') + '"'
    return [
        (row["name"], row["type"], row["notnull"], row["dflt_value"], row["pk"])
        for row in conn.execute(f"PRAGMA table_info({quoted})")
    ]


def _index_map(conn: sqlite3.Connection, table: str) -> dict[str, tuple[Any, ...]]:
    quoted = '"' + table.replace('"', '""') + '"'
    found: dict[str, tuple[Any, ...]] = {}
    for row in conn.execute(f"PRAGMA index_list({quoted})"):
        cols = tuple(col[2] for col in conn.execute(f'PRAGMA index_info("{row[1]}")'))
        # seq, name, unique, origin, partial
        found[str(row[1])] = (row[2], row[4], cols)
    return found


def _insert_attempt(conn: sqlite3.Connection, **overrides: Any) -> None:
    row: dict[str, Any] = {
        "attempt_id": "a1",
        "intent_id": "i1",
        "venue": "live",
        "account_fp": "fp",
        "symbol": "BTCUSDT",
        "leg": "entry",
        "client_order_id": "cid-1",
        "state": "RECORDED",
        "created_at_ms": 1,
        "updated_at_ms": 1,
    }
    row.update(overrides)
    cols = list(row)
    placeholders = ", ".join("?" for _ in cols)
    conn.execute(
        f"INSERT INTO assist_quick_attempt ({', '.join(cols)}) VALUES ({placeholders})",
        tuple(row[col] for col in cols),
    )


def _replace_attempt(conn: sqlite3.Connection, **overrides: Any) -> None:
    row: dict[str, Any] = {
        "attempt_id": "a1",
        "intent_id": "i1",
        "venue": "live",
        "account_fp": "fp",
        "symbol": "BTCUSDT",
        "leg": "entry",
        "client_order_id": "cid-1",
        "state": "RECORDED",
        "created_at_ms": 1,
        "updated_at_ms": 1,
    }
    row.update(overrides)
    cols = list(row)
    placeholders = ", ".join("?" for _ in cols)
    conn.execute(
        f"INSERT OR REPLACE INTO assist_quick_attempt ({', '.join(cols)}) VALUES ({placeholders})",
        tuple(row[col] for col in cols),
    )


def _insert_ledger(conn: sqlite3.Connection, **overrides: Any) -> None:
    row: dict[str, Any] = {
        "venue": "live",
        "account_fp": "fp",
        "symbol": "BTCUSDT",
        "resource": "risk",
        "source": "trade",
        "source_id": "trade-1",
        "entry_kind": "exposure",
        "amount": "1",
        "state": "open",
        "exchange_event_ts_ms": None,
        "created_at_ms": 1,
        "updated_at_ms": 1,
    }
    row.update(overrides)
    cols = list(row)
    placeholders = ", ".join("?" for _ in cols)
    conn.execute(
        f"INSERT INTO assist_quick_ledger_entry ({', '.join(cols)}) VALUES ({placeholders})",
        tuple(row[col] for col in cols),
    )


def _master(conn: sqlite3.Connection) -> dict[str, tuple[Any, ...]]:
    rows = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
    return {str(row["name"]): (row["type"], row["tbl_name"], row["sql"]) for row in rows}


def _apply_through(conn: sqlite3.Connection, stop_before: int) -> None:
    conn.executescript(SCHEMA_SQL)
    for version, _name, fn, _repair in MIGRATIONS:
        if version >= stop_before:
            break
        fn(conn)
        conn.execute(f"PRAGMA user_version = {int(version)}")
    conn.commit()


def test_fresh_migration_is_52_and_idempotent(tmp_path: Path) -> None:
    assert MIGRATIONS[-11][0] == 48
    assert MIGRATIONS[-11][1] == "assist_quick_live_foundations"
    assert MIGRATIONS[-10][0] == 49
    assert MIGRATIONS[-10][1] == "assist_quick_live_lease"
    assert MIGRATIONS[-9][0] == 50
    assert MIGRATIONS[-9][1] == "partner_ledger_epoch"
    assert MIGRATIONS[-8][0] == 51
    assert MIGRATIONS[-8][1] == "partner_username"
    assert MIGRATIONS[-7][0] == 52
    assert MIGRATIONS[-7][1] == "assist_quick_live_ledger"
    assert MIGRATIONS[-7][3] is True
    assert MIGRATIONS[-6][0] == 53
    assert MIGRATIONS[-6][1] == "assist_venue_window"
    assert MIGRATIONS[-6][3] is True
    assert MIGRATIONS[-5][0] == 54
    assert MIGRATIONS[-5][1] == "assist_shared_reservation"
    assert MIGRATIONS[-5][3] is True
    assert MIGRATIONS[-4][0] == 55
    assert MIGRATIONS[-4][1] == "assist_quick_monitor"
    assert MIGRATIONS[-4][3] is True
    assert MIGRATIONS[-3][0] == 56
    assert MIGRATIONS[-3][1] == "assist_quick_policy"
    assert MIGRATIONS[-3][3] is True
    assert MIGRATIONS[-2][0] == 57
    assert MIGRATIONS[-2][1] == "hermes_review"
    assert MIGRATIONS[-2][3] is True
    assert MIGRATIONS[-1][0] == 58
    assert MIGRATIONS[-1][1] == "assist_quick_setup_legs"
    assert MIGRATIONS[-1][3] is True
    assert SCHEMA_VERSION == MIGRATIONS[-1][0] == 58
    source = inspect.getsource(_migrate_assist_quick_live_foundations)
    assert ".executescript(" not in source
    blob = "\n".join(_ASSIST_QUICK_LIVE_FOUNDATIONS_SQL)
    assert "ALTER TABLE" not in blob.upper()
    assert "INSERT INTO" not in blob.upper()
    assert "DELETE FROM" not in blob.upper()
    assert len(_ASSIST_QUICK_LIVE_FOUNDATIONS_SQL) == 19
    for statement in _ASSIST_QUICK_LIVE_FOUNDATIONS_SQL:
        assert "IF NOT EXISTS" in statement

    conn = open_db(tmp_path / "fresh.db")
    try:
        assert schema_version(conn) == 58
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in NEW_TABLES:
            assert table in names
            count = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
            assert count is not None and count[0] == 0
        assert migrate(conn) == []
        assert schema_version(conn) == 58
    finally:
        conn.close()


def test_upgrade_from_47_leaves_existing_objects(tmp_path: Path) -> None:
    conn = connect(tmp_path / "from47.db")
    try:
        _apply_through(conn, 48)
        assert schema_version(conn) == 47
        before = _master(conn)
        for table in NEW_TABLES:
            assert table not in before
        before_info = {name: _columns(conn, name) for name, spec in before.items() if spec[0] == "table"}
        applied = migrate(conn)
        assert applied == [
            "48:assist_quick_live_foundations",
            "49:assist_quick_live_lease",
            "50:partner_ledger_epoch",
            "51:partner_username",
            "52:assist_quick_live_ledger",
            "53:assist_venue_window",
            "54:assist_shared_reservation",
            "55:assist_quick_monitor",
            "56:assist_quick_policy",
            "57:hermes_review",
            "58:assist_quick_setup_legs",
        ]
        assert schema_version(conn) == 58
        after = _master(conn)
        for name, spec in before.items():
            if name == "partner_web_account":
                continue
            assert after[name] == spec, name
        for name, info in before_info.items():
            if name == "partner_web_account":
                continue
            assert _columns(conn, name) == info, name
        web_cols = {col[0] for col in _columns(conn, "partner_web_account")}
        assert {"username_change_count", "username_set_at_ms"} <= web_cols
        assert "partner_username_log" in after
        assert migrate(conn) == []
    finally:
        conn.close()


def test_schema_introspection_matches_addendum(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "schema.db")
    try:
        for table, expected in _COLUMNS.items():
            assert _columns(conn, table) == expected
        for table, column in _TEXT_PKS:
            match = [col for col in _columns(conn, table) if col[0] == column]
            assert match == [(column, "TEXT", 1, None, 1)]
        for table, fragments in _CHECKS.items():
            sql = _table_sql(conn, table)
            for fragment in fragments:
                assert _norm(fragment) in sql, (table, fragment)
        for name, (table, cols, unique, partial) in _INDEXES.items():
            found = _index_map(conn, table)
            assert name in found, name
            got_unique, got_partial, got_cols = found[name]
            assert got_unique == unique and got_partial == partial and got_cols == cols
        exchange_sql = _table_sql(conn, "uq_assist_quick_attempt_exchange_order")
        assert "WHERE exchange_order_id IS NOT NULL" in exchange_sql
        attempt_indexes = _index_map(conn, "assist_quick_attempt")
        unique_client = [
            cols
            for _name, (unique, _partial, cols) in attempt_indexes.items()
            if unique == 1 and cols == ("venue", "account_fp", "client_order_id")
        ]
        assert unique_client == [("venue", "account_fp", "client_order_id")]
        triggers = {
            str(row["name"]): _norm(str(row["sql"]))
            for row in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
            if str(row["name"]).startswith("assist_quick_")
        }
        assert "dispatch record is immutable" in triggers["assist_quick_attempt_dispatch_immutable"]
        assert "attempts are never deleted" in triggers["assist_quick_attempt_no_delete"]
        assert "append-only" in triggers["assist_quick_event_no_update"]
        assert "append-only" in triggers["assist_quick_event_no_delete"]
        assert "BEFORE DELETE" in triggers["assist_quick_attempt_no_delete"]
    finally:
        conn.close()


def test_null_text_primary_keys_rejected(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "nullpk.db")
    try:
        with pytest.raises(sqlite3.IntegrityError, match=r"assist_quick_identity\.intent_id"):
            conn.execute(
                """
                INSERT INTO assist_quick_identity (
                    intent_id, venue, account_fp, trade_key_fp, read_key_fp,
                    trade_key_id, read_key_id, credential_era, origin, cfg_version,
                    symbol, stamped_at_ms
                ) VALUES (NULL, 'live', 'a', 'b', 'c', 'd', 'e', 0, 'quick', 1, 'BTCUSDT', 1)
                """
            )
        with pytest.raises(sqlite3.IntegrityError, match=r"assist_quick_attempt\.attempt_id"):
            _insert_attempt(conn, attempt_id=None)
        with pytest.raises(sqlite3.IntegrityError, match=r"assist_quick_heartbeat\.worker"):
            conn.execute(
                """
                INSERT INTO assist_quick_heartbeat (worker, last_ok_ms, updated_at_ms)
                VALUES (NULL, 1, 1)
                """
            )
        with pytest.raises(sqlite3.IntegrityError, match=r"assist_quick_account\.venue"):
            conn.execute(
                """
                INSERT INTO assist_quick_account (
                    venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp, updated_at_ms
                ) VALUES (NULL, 'a', 'label', 'jvq-acctfp-v1', 't', 'r', 1)
                """
            )
    finally:
        conn.close()


def test_events_append_only_and_prune_ignores_them(tmp_path: Path) -> None:
    assert "assist_quick_event" not in PRUNABLE_TABLES
    conn = open_db(tmp_path / "events.db")
    try:
        conn.execute("INSERT INTO assist_quick_event (kind, created_at_ms) VALUES ('note', 1)")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE assist_quick_event SET kind = 'changed'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM assist_quick_event")
        result = prune(conn, older_than_ms=1, now_ms=10**15)
        assert "assist_quick_event" not in result
        count = conn.execute("SELECT COUNT(*) FROM assist_quick_event").fetchone()
        assert count is not None and count[0] == 1
    finally:
        conn.close()


def test_dispatch_record_sets_once_then_rejects_change(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "dispatch.db")
    try:
        _insert_attempt(conn, attempt_id="once", client_order_id="once")
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET dispatch_signed_ts_ms = 10,
                dispatch_recv_window_ms = 20,
                dispatch_payload_hash = 'abc',
                dispatch_lease_expires_mono_ms = 30,
                dispatch_lease_expires_wall_ms = 40
            WHERE attempt_id = 'once'
            """
        )
        changes = (
            ("dispatch_signed_ts_ms", 11),
            ("dispatch_recv_window_ms", 21),
            ("dispatch_payload_hash", "zzz"),
            ("dispatch_lease_expires_mono_ms", 31),
            ("dispatch_lease_expires_wall_ms", 41),
        )
        for column, value in changes:
            with pytest.raises(sqlite3.IntegrityError, match="dispatch record is immutable"):
                conn.execute(
                    f"UPDATE assist_quick_attempt SET {column} = ? WHERE attempt_id = 'once'",
                    (value,),
                )
            with pytest.raises(sqlite3.IntegrityError, match="dispatch record is immutable"):
                conn.execute(f"UPDATE assist_quick_attempt SET {column} = NULL WHERE attempt_id = 'once'")
        conn.execute("UPDATE assist_quick_attempt SET state = 'SENT' WHERE attempt_id = 'once'")
        _insert_attempt(conn, attempt_id="second", client_order_id="second")
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET dispatch_signed_ts_ms = 1
            WHERE attempt_id = 'second'
            """
        )
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET dispatch_payload_hash = 'hash'
            WHERE attempt_id = 'second'
            """
        )
        row = conn.execute(
            """
            SELECT dispatch_signed_ts_ms, dispatch_payload_hash
            FROM assist_quick_attempt WHERE attempt_id = 'second'
            """
        ).fetchone()
        assert row is not None
        assert row["dispatch_signed_ts_ms"] == 1
        assert row["dispatch_payload_hash"] == "hash"
    finally:
        conn.close()


def test_attempt_delete_rejected_and_replace_needs_recursive_triggers(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "nodelete.db")
    try:
        assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        _insert_attempt(conn, attempt_id="keep", client_order_id="keep", created_at_ms=1)
        with pytest.raises(sqlite3.IntegrityError, match="attempts are never deleted"):
            conn.execute("DELETE FROM assist_quick_attempt WHERE attempt_id = 'keep'")
        kept = conn.execute(
            "SELECT created_at_ms FROM assist_quick_attempt WHERE attempt_id = 'keep'"
        ).fetchone()
        assert kept is not None and kept["created_at_ms"] == 1

        # Default PRAGMA recursive_triggers=OFF: INSERT OR REPLACE deletes the row
        # without firing BEFORE DELETE. The replacement is visible. Repo code must
        # not use that statement (grep below).
        _replace_attempt(conn, attempt_id="keep", client_order_id="keep", created_at_ms=9)
        replaced = conn.execute(
            "SELECT created_at_ms FROM assist_quick_attempt WHERE attempt_id = 'keep'"
        ).fetchone()
        assert replaced is not None and replaced["created_at_ms"] == 9

        conn.execute("PRAGMA recursive_triggers = ON")
        with pytest.raises(sqlite3.IntegrityError, match="attempts are never deleted"):
            _replace_attempt(conn, attempt_id="keep", client_order_id="keep", created_at_ms=8)
        still = conn.execute(
            "SELECT created_at_ms FROM assist_quick_attempt WHERE attempt_id = 'keep'"
        ).fetchone()
        assert still is not None and still["created_at_ms"] == 9
    finally:
        conn.close()

    root = Path(__file__).resolve().parents[2] / "src"
    for path in root.rglob("*.py"):
        # The pattern itself allows whitespace and newlines; do not pre-squash.
        assert _REPLACE_ATTEMPT.search(path.read_text(encoding="utf-8")) is None, path


def test_replace_attempt_pattern_samples() -> None:
    positive = (
        "REPLACE INTO assist_quick_attempt",
        "insert or replace into assist_quick_attempt (attempt_id) values ('a')",
        "INSERT\nOR\nREPLACE\nINTO\nassist_quick_attempt",
        'INSERT OR REPLACE INTO "assist_quick_attempt"',
        "REPLACE INTO `assist_quick_attempt`",
        "REPLACE INTO [assist_quick_attempt]",
        "REPLACE INTO {table}",
        'sql = f"INSERT OR REPLACE INTO {name} VALUES (?)"',
        "REPLACE INTO %s",
        "REPLACE INTO ?",
        'sql = "REPLACE INTO " || table_name',
        "REPLACE INTO ' || table_name",
        "RePlAcE iNtO ASSIST_QUICK_ATTEMPT",
    )
    negative = (
        "INSERT INTO assist_quick_attempt",
        "INSERT OR IGNORE INTO assist_quick_attempt",
        "INSERT OR REPLACE INTO assist_quick_settings (id, risk_pct) VALUES (?, ?)",
        "REPLACE INTO assist_quick_account",
        "REPLACE INTO assist_quick_attempt_log",
        'REPLACE INTO "assist_quick_attempt_log"',
        "INSERT OR REPLACE / REPLACE on this table",
        "UPDATE assist_quick_attempt SET state = 'SENT'",
        "SELECT * FROM assist_quick_attempt",
        'conn.execute("INSERT INTO assist_quick_attempt VALUES (?)")',
        "",
    )
    for sample in positive:
        assert _REPLACE_ATTEMPT.search(sample), sample
    for sample in negative:
        assert _REPLACE_ATTEMPT.search(sample) is None, sample


def test_ledger_unique_exposure_and_realised(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "ledger.db")
    try:
        _insert_ledger(conn, entry_kind="exposure", state="open", exchange_event_ts_ms=None)
        _insert_ledger(
            conn,
            entry_kind="realised",
            state="consumed",
            amount="-11",
            exchange_event_ts_ms=1_700_000_000_000,
        )
        _insert_ledger(
            conn,
            symbol="",
            source="income",
            source_id="tran-9",
            entry_kind="realised",
            state="consumed",
            amount="-0.01",
            exchange_event_ts_ms=1_700_000_111_000,
        )
        rows = conn.execute(
            """
            SELECT source, source_id, entry_kind, state, exchange_event_ts_ms
            FROM assist_quick_ledger_entry
            ORDER BY id
            """
        ).fetchall()
        assert len(rows) == 3
        assert rows[0]["entry_kind"] == "exposure" and rows[0]["state"] == "open"
        assert rows[1]["entry_kind"] == "realised" and rows[1]["state"] == "consumed"
        assert rows[1]["exchange_event_ts_ms"] == 1_700_000_000_000
        assert rows[2]["source"] == "income" and rows[2]["state"] == "consumed"
        assert rows[2]["exchange_event_ts_ms"] == 1_700_000_111_000
        with pytest.raises(sqlite3.IntegrityError, match="exchange_event_ts_ms"):
            _insert_ledger(
                conn,
                source_id="trade-2",
                entry_kind="realised",
                state="consumed",
                exchange_event_ts_ms=None,
            )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            _insert_ledger(
                conn,
                entry_kind="realised",
                state="consumed",
                amount="-11",
                exchange_event_ts_ms=1_700_000_000_001,
            )
    finally:
        conn.close()


def test_attempt_uniques_and_cancel_targets(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "attempts.db")
    try:
        _insert_attempt(
            conn,
            attempt_id="create",
            client_order_id="create-cid",
            exchange_order_id="X",
            state="ACCEPTED_NOT_TERMINAL",
        )
        _insert_attempt(
            conn,
            attempt_id="cancel-1",
            client_order_id="cancel-cid-1",
            leg="cancel",
            target_exchange_order_id="X",
        )
        _insert_attempt(
            conn,
            attempt_id="cancel-2",
            client_order_id="cancel-cid-2",
            leg="cancel",
            target_exchange_order_id="X",
        )
        held = conn.execute(
            """
            SELECT attempt_id, exchange_order_id, target_exchange_order_id
            FROM assist_quick_attempt
            WHERE leg = 'cancel'
            ORDER BY attempt_id
            """
        ).fetchall()
        assert [row["attempt_id"] for row in held] == ["cancel-1", "cancel-2"]
        assert all(row["exchange_order_id"] is None for row in held)
        assert all(row["target_exchange_order_id"] == "X" for row in held)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            _insert_attempt(conn, attempt_id="dup-cid", client_order_id="create-cid")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            _insert_attempt(
                conn,
                attempt_id="dup-x",
                client_order_id="other-cid",
                exchange_order_id="X",
            )
        _insert_attempt(
            conn,
            attempt_id="other-symbol",
            client_order_id="other-symbol",
            symbol="ETHUSDT",
            exchange_order_id="X",
        )
        _insert_attempt(
            conn,
            attempt_id="null-x-1",
            client_order_id="null-x-1",
            exchange_order_id=None,
        )
        _insert_attempt(
            conn,
            attempt_id="null-x-2",
            client_order_id="null-x-2",
            exchange_order_id=None,
        )
        _insert_attempt(
            conn,
            attempt_id="slot-0",
            intent_id="planned",
            client_order_id="slot-0",
            state="PLANNED",
            planned_slot="sl0",
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            _insert_attempt(
                conn,
                attempt_id="slot-0b",
                intent_id="planned",
                client_order_id="slot-0b",
                state="PLANNED",
                planned_slot="sl0",
            )
        _insert_attempt(
            conn,
            attempt_id="slot-1",
            intent_id="planned",
            client_order_id="slot-1",
            state="PLANNED",
            planned_slot="sl1",
        )
        with pytest.raises(sqlite3.IntegrityError, match="target_client_order_id IS NOT NULL"):
            _insert_attempt(conn, attempt_id="bare-cancel", client_order_id="bare-cancel", leg="cancel")
        with pytest.raises(sqlite3.IntegrityError, match="target_client_order_id IS NULL"):
            _insert_attempt(
                conn,
                attempt_id="entry-target",
                client_order_id="entry-target",
                leg="entry",
                target_exchange_order_id="Z",
            )
        with pytest.raises(sqlite3.IntegrityError, match="exchange_order_id IS NULL"):
            _insert_attempt(
                conn,
                attempt_id="cancel-own",
                client_order_id="cancel-own",
                leg="cancel",
                exchange_order_id="Y",
                target_exchange_order_id="X",
            )
        with pytest.raises(sqlite3.IntegrityError, match="exchange_order_id IS NULL"):
            _insert_attempt(
                conn,
                attempt_id="cancel-collide",
                client_order_id="cancel-collide",
                leg="cancel",
                exchange_order_id="X",
                target_exchange_order_id="X",
            )
    finally:
        conn.close()


def test_watermark_and_rate_primary_keys(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "keys.db")
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_ledger_watermark (
                venue, account_fp, symbol, stream, updated_at_ms
            ) VALUES ('live', 'fp', 'BTCUSDT', 'positions', 1)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_ledger_watermark (
                venue, account_fp, symbol, stream, updated_at_ms
            ) VALUES ('live', 'fp', 'BTCUSDT', 'trades', 1)
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            conn.execute(
                """
                INSERT INTO assist_quick_ledger_watermark (
                    venue, account_fp, symbol, stream, updated_at_ms
                ) VALUES ('live', 'fp', 'BTCUSDT', 'positions', 2)
                """
            )
        conn.execute(
            """
            INSERT INTO assist_quick_rate_state (
                venue, scope, scope_id, kind, interval_s, updated_at_ms
            ) VALUES ('live', 'account', 'fp', 'ip_weight', 10, 1)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_rate_state (
                venue, scope, scope_id, kind, interval_s, updated_at_ms
            ) VALUES ('live', 'account', 'fp', 'ip_weight', 60, 1)
            """
        )
        conn.execute(
            """
            INSERT INTO assist_quick_rate_state (
                venue, scope, scope_id, kind, interval_s, updated_at_ms
            ) VALUES ('live', 'ip', '203.0.113.5', 'ip_weight', 10, 1)
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            conn.execute(
                """
                INSERT INTO assist_quick_rate_state (
                    venue, scope, scope_id, kind, interval_s, updated_at_ms
                ) VALUES ('live', 'account', 'fp', 'ip_weight', 10, 2)
                """
            )
    finally:
        conn.close()


def _expect_check(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = (), *, match: str) -> None:
    with pytest.raises(sqlite3.IntegrityError, match=match):
        conn.execute(sql, params)


def test_check_constraints_reject_invalid_rows(tmp_path: Path) -> None:
    """Negative insert and update for CHECKs that the schema text test only names."""
    conn = open_db(tmp_path / "checks.db")
    try:
        _insert_attempt(conn, attempt_id="rec", client_order_id="rec", state="RECORDED")
        _insert_attempt(
            conn,
            attempt_id="term",
            client_order_id="term",
            state="TERMINAL",
            terminal_outcome="FILLED",
        )
        _insert_attempt(
            conn,
            attempt_id="plan",
            client_order_id="plan",
            intent_id="plan-intent",
            state="PLANNED",
            planned_slot="sl0",
        )

        with pytest.raises(sqlite3.IntegrityError, match="TERMINAL"):
            _insert_attempt(conn, attempt_id="term-bare", client_order_id="term-bare", state="TERMINAL")
        with pytest.raises(sqlite3.IntegrityError, match="TERMINAL"):
            _insert_attempt(
                conn,
                attempt_id="rec-out",
                client_order_id="rec-out",
                state="RECORDED",
                terminal_outcome="FILLED",
            )
        _expect_check(
            conn,
            "UPDATE assist_quick_attempt SET state = 'TERMINAL' WHERE attempt_id = 'rec'",
            match="TERMINAL",
        )
        _expect_check(
            conn,
            "UPDATE assist_quick_attempt SET terminal_outcome = 'CANCELED' WHERE attempt_id = 'rec'",
            match="TERMINAL",
        )
        _expect_check(
            conn,
            "UPDATE assist_quick_attempt SET terminal_outcome = NULL WHERE attempt_id = 'term'",
            match="TERMINAL",
        )
        _expect_check(
            conn,
            """
            UPDATE assist_quick_attempt
            SET state = 'RECORDED', terminal_outcome = 'FILLED'
            WHERE attempt_id = 'term'
            """,
            match="TERMINAL",
        )

        with pytest.raises(sqlite3.IntegrityError, match="planned_slot"):
            _insert_attempt(
                conn,
                attempt_id="plan-bad",
                client_order_id="plan-bad",
                intent_id="plan-bad",
                state="PLANNED",
            )
        _expect_check(
            conn,
            "UPDATE assist_quick_attempt SET state = 'PLANNED' WHERE attempt_id = 'rec'",
            match="planned_slot",
        )
        _expect_check(
            conn,
            "UPDATE assist_quick_attempt SET planned_slot = NULL WHERE attempt_id = 'plan'",
            match="planned_slot",
        )

        with pytest.raises(sqlite3.IntegrityError, match="planned_used"):
            _insert_attempt(
                conn,
                attempt_id="used-bad",
                client_order_id="used-bad",
                planned_used=1,
            )
        _expect_check(
            conn,
            "UPDATE assist_quick_attempt SET planned_used = 1 WHERE attempt_id = 'rec'",
            match="planned_used",
        )

        conn.execute(
            """
            INSERT INTO assist_quick_identity (
                intent_id, venue, account_fp, trade_key_fp, read_key_fp,
                trade_key_id, read_key_id, credential_era, origin, cfg_version,
                symbol, stamped_at_ms
            ) VALUES ('id1', 'live', 'a', 'b', 'c', 'd', 'e', 0, 'quick', 1, 'BTCUSDT', 1)
            """
        )
        _expect_check(
            conn,
            """
            INSERT INTO assist_quick_identity (
                intent_id, venue, account_fp, trade_key_fp, read_key_fp,
                trade_key_id, read_key_id, credential_era, origin, cfg_version,
                symbol, stamped_at_ms
            ) VALUES ('id-bad', 'spot', 'a', 'b', 'c', 'd', 'e', 0, 'quick', 1, 'BTCUSDT', 1)
            """,
            match="venue",
        )
        _expect_check(
            conn,
            "UPDATE assist_quick_identity SET venue = 'spot' WHERE intent_id = 'id1'",
            match="venue",
        )

        conn.execute(
            """
            INSERT INTO assist_quick_account (
                venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp, updated_at_ms
            ) VALUES ('paper', 'a', 'label', 'jvq-acctfp-v1', 't', 'r', 1)
            """
        )
        _expect_check(
            conn,
            """
            INSERT INTO assist_quick_account (
                venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp, updated_at_ms
            ) VALUES ('spot', 'a', 'label', 'jvq-acctfp-v1', 't', 'r', 1)
            """,
            match="venue",
        )
        _expect_check(
            conn,
            "UPDATE assist_quick_account SET venue = 'spot' WHERE venue = 'paper'",
            match="venue",
        )

        with pytest.raises(sqlite3.IntegrityError, match="venue"):
            _insert_attempt(conn, attempt_id="ven", client_order_id="ven", venue="spot")
        _expect_check(
            conn,
            "UPDATE assist_quick_attempt SET venue = 'spot' WHERE attempt_id = 'rec'",
            match="venue",
        )

        conn.execute("INSERT INTO assist_quick_event (kind, created_at_ms) VALUES ('note', 1)")
        _expect_check(
            conn,
            "INSERT INTO assist_quick_event (kind, venue, created_at_ms) VALUES ('note', 'spot', 1)",
            match="venue",
        )

        conn.execute(
            """
            INSERT INTO assist_quick_rate_state (
                venue, scope, scope_id, kind, interval_s, updated_at_ms
            ) VALUES ('demo', 'ip', 'edge', 'ip_weight', 10, 1)
            """
        )
        _expect_check(
            conn,
            """
            INSERT INTO assist_quick_rate_state (
                venue, scope, scope_id, kind, interval_s, updated_at_ms
            ) VALUES ('spot', 'ip', 'edge', 'ip_weight', 10, 1)
            """,
            match="venue",
        )
        _expect_check(
            conn,
            """
            UPDATE assist_quick_rate_state
            SET venue = 'spot'
            WHERE venue = 'demo' AND scope = 'ip' AND scope_id = 'edge'
            """,
            match="venue",
        )
        for bad_interval in (0, -1):
            _expect_check(
                conn,
                """
                INSERT INTO assist_quick_rate_state (
                    venue, scope, scope_id, kind, interval_s, updated_at_ms
                ) VALUES ('live', 'ip', 'edge', 'ip_weight', ?, 1)
                """,
                (bad_interval,),
                match="interval_s",
            )
            _expect_check(
                conn,
                """
                UPDATE assist_quick_rate_state
                SET interval_s = ?
                WHERE venue = 'demo' AND scope = 'ip' AND scope_id = 'edge'
                """,
                (bad_interval,),
                match="interval_s",
            )

        _insert_ledger(conn, source_id="venue-ok")
        with pytest.raises(sqlite3.IntegrityError, match="venue"):
            _insert_ledger(conn, source_id="venue-bad", venue="spot")
        _expect_check(
            conn,
            "UPDATE assist_quick_ledger_entry SET venue = 'spot' WHERE source_id = 'venue-ok'",
            match="venue",
        )

        conn.execute(
            """
            INSERT INTO assist_quick_ledger_watermark (
                venue, account_fp, symbol, stream, updated_at_ms
            ) VALUES ('live', 'fp', 'BTCUSDT', 'positions', 1)
            """
        )
        _expect_check(
            conn,
            """
            INSERT INTO assist_quick_ledger_watermark (
                venue, account_fp, symbol, stream, updated_at_ms
            ) VALUES ('spot', 'fp', 'BTCUSDT', 'positions', 1)
            """,
            match="venue",
        )
        _expect_check(
            conn,
            """
            UPDATE assist_quick_ledger_watermark
            SET venue = 'spot'
            WHERE venue = 'live' AND account_fp = 'fp' AND symbol = 'BTCUSDT' AND stream = 'positions'
            """,
            match="venue",
        )
    finally:
        conn.close()
