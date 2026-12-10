"""Hermes external context DB, fetch, and MCP tools."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from jarvise.hermes_external.constants import ROW_KIND_COINGECKO, ROW_KIND_SESSION, SCHEMA_KIND
from jarvise.hermes_external.db import fetch_row, open_db
from jarvise.hermes_external.fetch import run_hermes_external_fetch_body
from jarvise.hermes_external.session_clock import build_session_clock_payload
from jarvise_context_mcp.queries import ContextTools
from jarvise_context_mcp.snapshot_store import SnapshotStore


def test_external_db_schema(tmp_path: Path) -> None:
    db = tmp_path / "external_context.db"
    with open_db(db, write=True) as conn:
        kind = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
        assert kind is not None
        assert kind["value"] == SCHEMA_KIND
        session = build_session_clock_payload()
        from jarvise.hermes_external.db import upsert_row

        upsert_row(conn, kind=ROW_KIND_SESSION, source="session_clock", payload=session)
        row = fetch_row(conn, ROW_KIND_SESSION)
        assert row is not None
        assert row["payload"]["timezone"] == "Asia/Bangkok"
        assert row["schema_version"] == "v1"


def test_fetch_skips_missing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DB", str(db))
    monkeypatch.delenv("JARVISE_COINGECKO_API_KEY", raising=False)
    monkeypatch.delenv("JARVISE_FRED_API_KEY", raising=False)
    monkeypatch.delenv("JARVISE_ALPHAVANTAGE_API_KEY", raising=False)
    out = run_hermes_external_fetch_body()
    assert out["ok"] is True
    assert out["rows"][ROW_KIND_SESSION] == "ok"
    assert out["rows"][ROW_KIND_COINGECKO] == "skipped"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM external_rows").fetchone()[0] == 1


def test_context_mcp_reads_external_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DB", str(db))
    run_hermes_external_fetch_body()
    snap = tmp_path / "context.db"
    sqlite3.connect(snap).close()
    tools = ContextTools(
        SnapshotStore(snap),
        digest_dir=tmp_path / "digests",
        qdrant_url="http://127.0.0.1:6333",
        qdrant_key="",
        external_db=db,
    )
    clock = tools.session_clock_info()
    assert clock["ok"] is True
    assert clock["rows"][0]["payload"]["no_overnight_window"]["start"] == "23:30"
    macro = tools.external_macro_snapshot()
    assert macro["ok"] is True
    assert macro["rows"] == []


def test_coingecko_fetch_when_key_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DB", str(db))
    monkeypatch.setenv("JARVISE_COINGECKO_API_KEY", "demo")
    fake = {"data": {"total_market_cap": {"usd": 1.0}, "market_cap_percentage": {"btc": 50.0}}}
    with patch("jarvise.hermes_external.fetch.httpx.get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = fake
        out = run_hermes_external_fetch_body()
    assert out["rows"][ROW_KIND_COINGECKO] == "ok"
    with open_db(db, write=False) as conn:
        row = fetch_row(conn, ROW_KIND_COINGECKO)
    assert row is not None
    assert row["payload"]["btc_dominance_pct"] == 50.0
