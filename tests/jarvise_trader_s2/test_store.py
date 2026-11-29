"""Separate Hermes SQLite store. Never jarvise.db."""

from __future__ import annotations

import json
import os
import sqlite3
from decimal import Decimal

import pytest
from envguard import strip_forbidden_process_env

from jarvise_trader.filter import FilteredMarket
from jarvise_trader.snapshot import build_market_snapshot
from jarvise_trader.store import (
    ClosedBar,
    TraderStore,
    TraderStoreError,
    default_store_path,
    open_default_store,
    open_trader_store,
)

SECRET = "super-secret-value-do-not-echo"
# Past every 1h bar this file writes.
OBSERVED_MS = 1_700_010_000_000


@pytest.fixture(autouse=True)
def _strip_forbidden_env(monkeypatch: pytest.MonkeyPatch) -> None:
    strip_forbidden_process_env(monkeypatch)


def _bar(
    *,
    source: str = "binance_spot",
    symbol: str = "BTCUSDT",
    interval: str = "1h",
    open_time: int = 1_699_920_000_000,
    open_price: str = "10",
    close: str = "10",
    high: str = "12",
    low: str = "9",
) -> ClosedBar:
    return ClosedBar(
        source=source,
        symbol=symbol,
        interval=interval,
        open_time=open_time,
        close_time=open_time + 3_599_999,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume="5",
    )


def test_default_store_path_and_open(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert default_store_path().as_posix() == "data/hermes/market.sqlite"
    with open_default_store() as store:
        assert store.path == (tmp_path / "data" / "hermes" / "market.sqlite").resolve()
        assert store.table_names() == ("klines", "market_snapshots", "schema_meta")
        version = store._conn.execute("PRAGMA user_version").fetchone()[0]  # type: ignore[union-attr]
        assert version == 1
    with pytest.raises(TraderStoreError, match="closed"):
        store.table_names()
    store.close()


def test_refuses_jarvise_db_before_create(tmp_path) -> None:
    target = tmp_path / "nested" / "jarvise.db"
    with pytest.raises(TraderStoreError, match="refusing_jarvise_name"):
        open_trader_store(target)
    assert not target.exists()
    assert not target.parent.exists()
    mixed = tmp_path / "Jarvise.DB"
    with pytest.raises(TraderStoreError, match="refusing_jarvise_name"):
        open_trader_store(str(mixed))
    assert not mixed.exists()


def test_refuses_symlink_to_jarvise_db(tmp_path) -> None:
    real = tmp_path / "jarvise.db"
    real.write_text(SECRET, encoding="utf-8")
    link = tmp_path / "market.sqlite"
    link.symlink_to(real)
    with pytest.raises(TraderStoreError, match="refusing_jarvise_name") as exc:
        open_trader_store(link)
    assert SECRET not in str(exc.value)


def test_db_suffix_and_jarvise_name_are_refused(tmp_path) -> None:
    suffix = tmp_path / "nested" / "market.db"
    with pytest.raises(TraderStoreError, match="refusing_db_suffix"):
        open_trader_store(suffix)
    assert not suffix.exists()
    assert not suffix.parent.exists()
    named = tmp_path / "jarvise-ledger.sqlite"
    with pytest.raises(TraderStoreError, match="refusing_jarvise_name"):
        open_trader_store(named)
    assert not named.exists()
    mixed = tmp_path / "CopyOfJarvise.sqlite"
    with pytest.raises(TraderStoreError, match="refusing_jarvise_name"):
        open_trader_store(str(mixed))
    assert not mixed.exists()


def test_resolved_name_is_refused_for_a_symlink(tmp_path) -> None:
    real = tmp_path / "ledger.db"
    real.write_bytes(b"keep")
    before = real.read_bytes()
    link = tmp_path / "market.sqlite"
    link.symlink_to(real)
    with pytest.raises(TraderStoreError, match="refusing_db_suffix"):
        open_trader_store(link)
    assert real.read_bytes() == before
    other = tmp_path / "safe.sqlite"
    other.write_bytes(b"keep")
    alias = tmp_path / "jarvise-link.sqlite"
    alias.symlink_to(other)
    with pytest.raises(TraderStoreError, match="refusing_jarvise_name"):
        open_trader_store(alias)
    assert other.read_bytes() == b"keep"


def test_foreign_sqlite_user_version_stays_untouched(tmp_path) -> None:
    path = tmp_path / "other.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    conn.execute("PRAGMA user_version = 42")
    conn.commit()
    conn.close()
    before = path.read_bytes()
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert path.read_bytes() == before
    check = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        version = check.execute("PRAGMA user_version").fetchone()
        assert version is not None
        assert version[0] == 42
        names = [row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    finally:
        check.close()
    assert names == ["notes"]


def test_hard_link_is_refused_without_writing(tmp_path) -> None:
    path = tmp_path / "market.sqlite"
    path.write_bytes(b"linked")
    alias = tmp_path / "alias.sqlite"
    os.link(path, alias)
    before = path.read_bytes()
    with pytest.raises(TraderStoreError, match="refusing_hard_link"):
        open_trader_store(alias)
    assert path.read_bytes() == before
    assert alias.stat().st_nlink > 1


def test_reopen_does_not_reset_user_version(tmp_path) -> None:
    path = tmp_path / "market.sqlite"
    store = open_trader_store(path)
    assert store._conn is not None
    marker = store._conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
    assert marker is not None and marker[0] == "hermes_trader_market"
    store._conn.execute("PRAGMA user_version = 7")
    store._conn.commit()
    store.close()
    again = open_trader_store(path)
    assert again._conn is not None
    version = again._conn.execute("PRAGMA user_version").fetchone()
    assert version is not None and version[0] == 7
    again.close()


def test_directory_path_is_rejected(tmp_path) -> None:
    folder = tmp_path / "market.sqlite"
    folder.mkdir()
    with pytest.raises(TraderStoreError, match="unable to open trader store") as exc:
        open_trader_store(folder)
    assert SECRET not in str(exc.value)
    assert "market.sqlite" not in str(exc.value)


def test_schema_failure_closes_the_connection(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: TraderStore) -> None:
        raise RuntimeError("schema")

    monkeypatch.setattr(TraderStore, "ensure_schema", boom)
    with pytest.raises(RuntimeError, match="schema"):
        open_trader_store(tmp_path / "market.sqlite")


def test_kline_upsert_is_idempotent_and_text(tmp_path) -> None:
    path = tmp_path / "a" / "market.sqlite"
    store = open_trader_store(path)
    first = _bar(close="10.2300")
    assert store.upsert_klines([first], observed_ms=OBSERVED_MS) == 1
    assert store.get_klines("binance_spot", "BTCUSDT", "1h")[0].close == "10.23"
    assert store.upsert_klines([_bar(close="11")], observed_ms=OBSERVED_MS) == 1
    rows = store.get_klines("binance_spot", "BTCUSDT", "1h")
    assert len(rows) == 1
    assert rows[0].close == "11"
    assert rows[0].open == "10"
    typeof = store._conn.execute("SELECT typeof(open) FROM klines").fetchone()[0]  # type: ignore[union-attr]
    assert typeof == "text"
    store.close()
    again = open_trader_store(path)
    assert again.get_klines("binance_spot", "BTCUSDT", "1h")[0].close == "11"
    again.close()


def test_upsert_rolls_back_the_batch(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    bad = _bar(open_time=1_700_003_600_000, symbol="nope")
    with pytest.raises(TraderStoreError, match="bad_bar") as exc:
        store.upsert_klines([_bar(), bad], observed_ms=OBSERVED_MS)
    assert SECRET not in str(exc.value)
    assert store.get_klines("binance_spot", "BTCUSDT", "1h") == ()
    with pytest.raises(TraderStoreError, match="bad_price"):
        store.upsert_klines([_bar(high="1", low="2")], observed_ms=OBSERVED_MS)
    with pytest.raises(TraderStoreError, match="bad_price") as outside_open:
        store.upsert_klines([_bar(open_price="50")], observed_ms=OBSERVED_MS)
    assert "50" not in str(outside_open.value)
    with pytest.raises(TraderStoreError, match="bad_price") as outside_close:
        store.upsert_klines([_bar(close="50")], observed_ms=OBSERVED_MS)
    assert "50" not in str(outside_close.value)
    assert store.upsert_klines((), observed_ms=OBSERVED_MS) == 0
    with pytest.raises(TraderStoreError, match="bars_type") as kind:
        store.upsert_klines(SECRET, observed_ms=OBSERVED_MS)  # type: ignore[arg-type]
    assert SECRET not in str(kind.value)
    with pytest.raises(TraderStoreError, match="bad_bar"):
        store.upsert_klines([object()], observed_ms=OBSERVED_MS)  # type: ignore[list-item]
    with pytest.raises(TraderStoreError, match="undeclared_source") as source:
        store.upsert_klines([_bar(source=SECRET)], observed_ms=OBSERVED_MS)
    assert SECRET not in str(source.value)
    with pytest.raises(TraderStoreError, match="undeclared_interval"):
        store.upsert_klines([_bar(interval="3m")], observed_ms=OBSERVED_MS)
    spot = _bar(source="spot")
    assert store.upsert_klines([spot], observed_ms=OBSERVED_MS) == 1
    store.close()


def test_get_klines_filters_by_source_and_time(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    first = 1_699_920_000_000
    step = 3_600_000
    bars = [
        _bar(open_time=first),
        _bar(open_time=first + step, close="11"),
        _bar(open_time=first + 2 * step, source="binance_usdm_perp_trade"),
    ]
    store.upsert_klines(bars, observed_ms=OBSERVED_MS)
    assert len(store.get_klines("binance_spot", "BTCUSDT", "1h")) == 2
    middle = store.get_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        start_ms=first + step,
        end_ms=first + step,
    )
    assert [bar.close for bar in middle] == ["11"]
    assert store.get_klines("binance_spot", "BTCUSDT", "1h", start_ms=first + 3 * step) == ()
    store.close()


def _real_snapshot_body() -> dict[str, object]:
    return build_market_snapshot(FilteredMarket(as_of_ms=1_699_920_000_000, symbols=(), series=())).body()


def test_snapshot_round_trip_and_forbidden_fields(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    snapshot_id = "ab" * 32
    body = _real_snapshot_body()
    store.save_snapshot(snapshot_id, 10, body, 11)
    assert store.load_snapshot(snapshot_id)["kind"] == "trader_market_snapshot"
    assert store.load_snapshot(snapshot_id)["symbols"] == []
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.save_snapshot(snapshot_id, 12, {**body, "open": "11"}, 13)
    assert store.load_snapshot(snapshot_id)["symbols"] == []
    with pytest.raises(TraderStoreError, match="forbidden_field") as forbidden:
        store.save_snapshot(snapshot_id, 1, {"partner_kyc": [{"email": SECRET}]}, 1)
    assert SECRET not in str(forbidden.value)
    assert store.load_snapshot(snapshot_id)["symbols"] == []
    with pytest.raises(TraderStoreError, match="forbidden_field"):
        store.save_snapshot("cd" * 32, 1, {"nested": {"positions": []}}, 1)
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.save_snapshot("cd" * 32, 1, {"n": Decimal("1")}, 1)
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.save_snapshot("cd" * 32, 1, {"n": float("nan")}, 1)
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.save_snapshot("cd" * 32, 1, ["nope"], 1)  # type: ignore[arg-type]
    with pytest.raises(TraderStoreError, match="snapshot_id") as bad_id:
        store.save_snapshot(SECRET, 1, body, 1)
    assert SECRET not in str(bad_id.value)
    with pytest.raises(TraderStoreError, match="bad_time"):
        store.save_snapshot(snapshot_id, True, body, 1)  # type: ignore[arg-type]
    with pytest.raises(TraderStoreError, match="bad_time"):
        store.save_snapshot(snapshot_id, 1, body, False)  # type: ignore[arg-type]
    with pytest.raises(TraderStoreError, match="snapshot_not_found"):
        store.load_snapshot("ef" * 32)
    with pytest.raises(TraderStoreError, match="snapshot_id"):
        store.load_snapshot(SECRET)
    assert "partner" not in store.table_names()
    store.close()


def test_load_rejects_corrupt_or_forbidden_rows(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    conn = store._conn
    assert conn is not None
    corrupt = "11" * 32
    forbidden = "22" * 32
    listing = "33" * 32
    conn.execute(
        "INSERT INTO market_snapshots VALUES (?, ?, ?, ?)",
        (corrupt, 1, SECRET, 1),
    )
    conn.execute(
        "INSERT INTO market_snapshots VALUES (?, ?, ?, ?)",
        (forbidden, 1, json.dumps({"email": SECRET}), 1),
    )
    conn.execute(
        "INSERT INTO market_snapshots VALUES (?, ?, ?, ?)",
        (listing, 1, "[1]", 1),
    )
    conn.commit()
    with pytest.raises(TraderStoreError, match="snapshot_body") as bad:
        store.load_snapshot(corrupt)
    assert SECRET not in str(bad.value)
    with pytest.raises(TraderStoreError, match="forbidden_field") as leaked:
        store.load_snapshot(forbidden)
    assert SECRET not in str(leaked.value)
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.load_snapshot(listing)
    store.close()
