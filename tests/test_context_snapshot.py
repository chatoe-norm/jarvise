"""Allowlisted context snapshot: online backup, null sizes, atomic rename."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from jarvise.context_snapshot import write_context_snapshot
from jarvise.jobs import run_context_snapshot


def _source(path: Path, *, stamp: int = 1_700_000_000_000) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE universe_membership (symbol TEXT, listed_at INTEGER, delisted_at INTEGER);
        CREATE TABLE market_technicals (
            symbol TEXT, timestamp INTEGER, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL,
            atr_14 REAL, rsi_14 REAL, ema_20 REAL, ema_200 REAL
        );
        CREATE TABLE analysis_output (
            symbol TEXT, timestamp INTEGER, timeframe TEXT,
            regime_state TEXT, action TEXT, confidence_score REAL,
            size_pct_equity REAL, invalidation_price REAL, thesis TEXT
        );
        CREATE TABLE derivatives_analytics (
            symbol TEXT, timestamp INTEGER, ingested_at INTEGER,
            funding_rate REAL, open_interest_usd REAL
        );
        CREATE TABLE macro_onchain_sentiment (
            timestamp INTEGER, btc_dominance_pct REAL,
            global_market_cap_usd REAL, fear_greed_index REAL
        );
        CREATE TABLE order_book_microstructure (
            symbol TEXT, timestamp INTEGER, bid_ask_spread REAL,
            bid_depth_usd REAL, ask_depth_usd REAL, order_id TEXT
        );
        CREATE TABLE paper_orders (id TEXT, qty REAL);
        """
    )
    conn.execute(
        "INSERT INTO universe_membership VALUES ('BTCUSDT', 0, NULL)",
    )
    conn.execute(
        "INSERT INTO market_technicals VALUES ('BTCUSDT', ?, '4h', 1, 2, 0.5, 1.5, 10, 1, 50, 1, 2)",
        (stamp,),
    )
    conn.execute(
        """
        INSERT INTO analysis_output VALUES (
            'BTCUSDT', ?, '4h', 'trend_up', 'FLAT', 0.4, 0.424242, 111.5, 'do not copy'
        )
        """,
        (stamp,),
    )
    conn.execute(
        "INSERT INTO derivatives_analytics VALUES ('BTC', ?, ?, 0.0001, 10)",
        (stamp, stamp),
    )
    conn.execute(
        "INSERT INTO macro_onchain_sentiment VALUES (?, 54.0, 1000.0, 40)",
        (stamp,),
    )
    conn.execute(
        "INSERT INTO order_book_microstructure VALUES ('BTCUSDT', ?, 0.02, 777777.5, 777777.5, 'SENTINEL-ORDER-77')",
        (stamp,),
    )
    conn.execute("INSERT INTO paper_orders VALUES ('SENTINEL-ORDER-77', 3)")
    conn.commit()
    conn.close()


def test_snapshot_copies_allowlist_and_nulls_sizes(tmp_path: Path) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    result = write_context_snapshot(
        source=src, dest_dir=dest, now_ms=1_700_000_100_000, universe_id="paper_core"
    )
    assert result["ok"] is True
    final = dest / "context.db"
    assert final.is_file()
    assert not (dest / "context.db.tmp").exists()
    assert stat_mode(final) == 0o644
    copied = sqlite3.connect(final)
    names = {row[0] for row in copied.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "paper_orders" not in names
    assert "context_meta" in names
    size = copied.execute(
        "SELECT size_pct_equity, invalidation_price, thesis FROM analysis_output"
    ).fetchone()
    assert size == (None, None, None)
    meta = dict(copied.execute("SELECT key, value FROM context_meta"))
    assert meta["snapshot_ts_ms"] == "1700000100000"
    assert meta["schema_version"] == "v1"
    assert meta["universe_id"] == "paper_core"
    copied.close()
    live = sqlite3.connect(src)
    kept = live.execute("SELECT size_pct_equity FROM analysis_output").fetchone()
    assert kept == (0.424242,)
    live.close()


def test_failed_rename_leaves_the_previous_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "jarvise.db"
    _source(src)
    dest = tmp_path / "hermes-context"
    first = write_context_snapshot(source=src, dest_dir=dest, now_ms=1)
    assert first["ok"] is True
    real = os.replace

    def boom(src_name: str, dst_name: str) -> None:
        raise OSError("rename refused")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="rename refused"):
        write_context_snapshot(source=src, dest_dir=dest, now_ms=2)
    monkeypatch.setattr(os, "replace", real)
    seen = sqlite3.connect(dest / "context.db")
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "1"
    second = write_context_snapshot(source=src, dest_dir=dest, now_ms=2)
    assert second["ok"] is True
    seen = sqlite3.connect(dest / "context.db")
    stamp = seen.execute("SELECT value FROM context_meta WHERE key='snapshot_ts_ms'").fetchone()[0]
    seen.close()
    assert stamp == "2"
    assert not (dest / "context.db.tmp").exists()


def test_missing_source_does_not_create_a_snapshot(tmp_path: Path) -> None:
    dest = tmp_path / "missing"
    result = write_context_snapshot(source=tmp_path / "nope.db", dest_dir=dest)
    assert result["ok"] is False
    assert result["error"] == "source_missing"
    assert not dest.exists()


def test_jobs_route_calls_the_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    @contextmanager
    def _hold(_name: str):
        yield True

    def _write() -> dict[str, object]:
        seen["called"] = True
        return {"ok": True, "paper_only": True}

    monkeypatch.setattr("jarvise.jobs.single_flight", _hold)
    monkeypatch.setattr("jarvise.context_snapshot.write_context_snapshot", _write)
    code, payload = run_context_snapshot()
    assert code == 0
    assert payload["ok"] is True
    assert seen["called"] is True


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777
