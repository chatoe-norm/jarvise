"""Separate Hermes SQLite store. Never jarvise.db."""

from __future__ import annotations

import json
import os
import sqlite3
from decimal import Decimal
from pathlib import Path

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


def _foreign_with_marker(path: object, kind: str | None) -> bytes:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    if kind is not None:
        conn.execute("INSERT INTO schema_meta (key, value) VALUES ('kind', ?)", (kind,))
    conn.execute("PRAGMA user_version = 42")
    conn.commit()
    conn.close()
    return Path(path).read_bytes()  # type: ignore[arg-type]


def test_other_kind_and_missing_kind_are_refused(tmp_path) -> None:
    from jarvise_trader.store import _require_trader_marker

    other = tmp_path / "other.sqlite"
    other_bytes = _foreign_with_marker(other, "other")
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        _require_trader_marker(other)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(other)
    assert other.read_bytes() == other_bytes
    missing = tmp_path / "missing.sqlite"
    missing_bytes = _foreign_with_marker(missing, None)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        _require_trader_marker(missing)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(missing)
    assert missing.read_bytes() == missing_bytes
    for path in (other, missing):
        check = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            version = check.execute("PRAGMA user_version").fetchone()
            names = [row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        finally:
            check.close()
        assert version is not None and version[0] == 42
        assert set(names) == {"notes", "schema_meta"}


def test_ensure_schema_refuses_a_different_kind_without_writing(tmp_path) -> None:
    path = tmp_path / "market.sqlite"
    store = open_trader_store(path)
    conn = store._conn
    assert conn is not None
    conn.execute("DROP TABLE klines")
    conn.execute("UPDATE schema_meta SET value = 'other' WHERE key = 'kind'")
    conn.execute("PRAGMA user_version = 42")
    conn.commit()
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        store.ensure_schema()
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    kind = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
    version = conn.execute("PRAGMA user_version").fetchone()
    assert "klines" not in names
    assert kind is not None and kind[0] == "other"
    assert version is not None and version[0] == 42
    store.close()


def test_ensure_schema_refuses_schema_meta_without_a_kind_row(tmp_path) -> None:
    path = tmp_path / "market.sqlite"
    store = open_trader_store(path)
    conn = store._conn
    assert conn is not None
    conn.execute("DROP TABLE klines")
    conn.execute("DELETE FROM schema_meta WHERE key = 'kind'")
    conn.execute("PRAGMA user_version = 42")
    conn.commit()
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        store.ensure_schema()
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    kind = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
    version = conn.execute("PRAGMA user_version").fetchone()
    assert "klines" not in names
    assert kind is None
    assert version is not None and version[0] == 42
    store.close()


def test_swapped_file_between_probe_and_open_is_not_written(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "market.sqlite"
    ready = open_trader_store(path)
    ready.close()
    foreign = tmp_path / "foreign.sqlite"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    conn.execute("PRAGMA user_version = 42")
    conn.commit()
    conn.close()
    foreign_bytes = foreign.read_bytes()

    def swap(target: object) -> None:
        os.replace(foreign, target)

    monkeypatch.setattr("jarvise_trader.store._before_writable_open", swap)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert path.read_bytes() == foreign_bytes
    check = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        version = check.execute("PRAGMA user_version").fetchone()
        names = [row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    finally:
        check.close()
    assert version is not None and version[0] == 42
    assert names == ["notes"]


def test_foreign_wal_sidecars_stay_unchanged(tmp_path) -> None:
    path = tmp_path / "other.sqlite"
    held = sqlite3.connect(path)
    mode = held.execute("PRAGMA journal_mode=WAL").fetchone()
    assert mode is not None and mode[0] == "wal"
    held.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    held.execute("INSERT INTO notes (id) VALUES (1)")
    held.execute("PRAGMA user_version = 42")
    held.commit()

    def snapshot() -> dict[str, bytes]:
        return {item.name: item.read_bytes() for item in tmp_path.iterdir()}

    before = snapshot()
    assert any(name.startswith("other.sqlite-") for name in before)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert snapshot() == before
    version = held.execute("PRAGMA user_version").fetchone()
    assert version is not None and version[0] == 42
    held.close()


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


def _hide_nofollow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)


def test_store_opens_when_o_nofollow_is_missing(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _hide_nofollow(monkeypatch)
    path = tmp_path / "market.sqlite"
    store = open_trader_store(path)
    assert store.upsert_klines([_bar()], observed_ms=OBSERVED_MS) == 1
    store.close()
    again = open_trader_store(path)
    assert again.get_klines("binance_spot", "BTCUSDT", "1h")[0].close == "10"
    again.close()


def test_missing_o_nofollow_refuses_a_symlink(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tmp_path / "market.sqlite"
    ready = open_trader_store(real)
    ready.close()
    before = real.read_bytes()
    link = tmp_path / "alias.sqlite"
    link.symlink_to(real)
    _hide_nofollow(monkeypatch)
    with pytest.raises(TraderStoreError, match="unable to open trader store"):
        open_trader_store(link)
    assert link.is_symlink()
    assert real.read_bytes() == before


def test_missing_o_nofollow_refuses_a_tilde_symlink(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``~/alias.sqlite`` is expanded before the fallback link check.

    Without ``O_NOFOLLOW``, lstat of the literal ``~/...`` path does not see
    the symlink. Expanding first makes that lstat refuse it.
    """
    real = tmp_path / "market.sqlite"
    ready = open_trader_store(real)
    ready.close()
    before = real.read_bytes()
    home = tmp_path / "home"
    home.mkdir()
    link = home / "alias.sqlite"
    link.symlink_to(real)
    monkeypatch.setenv("HOME", os.fspath(home))
    _hide_nofollow(monkeypatch)
    with pytest.raises(TraderStoreError, match="unable to open trader store"):
        open_trader_store("~/alias.sqlite")
    assert link.is_symlink()
    assert real.read_bytes() == before


def test_posix_symlink_to_a_store_still_opens(tmp_path) -> None:
    if not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("this platform has no O_NOFOLLOW")
    real = tmp_path / "market.sqlite"
    ready = open_trader_store(real)
    ready.close()
    link = tmp_path / "alias.sqlite"
    link.symlink_to(real)
    again = open_trader_store(link)
    assert again.path == real.resolve()
    assert again.table_names() == ("klines", "market_snapshots", "schema_meta")
    again.close()


def test_missing_o_nofollow_refuses_a_reparse_point(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "market.sqlite"
    ready = open_trader_store(path)
    ready.close()
    before = path.read_bytes()
    _hide_nofollow(monkeypatch)
    real_lstat = os.lstat

    class _Reparse:
        def __init__(self, info: os.stat_result) -> None:
            self._info = info

        def __getattr__(self, name: str) -> object:
            if name == "st_file_attributes":
                return 0x400
            return getattr(self._info, name)

    def lstat(target: object, *args: object, **kwargs: object) -> object:
        info = real_lstat(target, *args, **kwargs)  # type: ignore[arg-type]
        if Path(target) == path:
            return _Reparse(info)
        return info

    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(TraderStoreError, match="unable to open trader store"):
        open_trader_store(path)
    assert path.read_bytes() == before


def _snapshot_dir(directory: Path) -> dict[str, bytes]:
    return {item.name: item.read_bytes() for item in directory.iterdir()}


def _header_user_version(path: Path) -> int:
    data = path.read_bytes()
    return int.from_bytes(data[60:64], "big")


def _write_notes_db(path: Path, *, wal: bool) -> None:
    conn = sqlite3.connect(path)
    if wal:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
        assert mode is not None and mode[0] == "wal"
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO notes (id) VALUES (1)")
    conn.execute("PRAGMA user_version = 42")
    conn.commit()
    if not wal:
        conn.close()
        return
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    saved = {path.name: path.read_bytes()}
    for suffix in ("-wal", "-shm"):
        side = Path(str(path) + suffix)
        assert side.is_file()
        saved[side.name] = side.read_bytes()
    conn.close()
    for name, data in saved.items():
        (path.parent / name).write_bytes(data)
    assert _header_user_version(path) == 42
    assert path.read_bytes()[18] == 2 and path.read_bytes()[19] == 2


def _install_connect_swap(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    foreign: Path,
) -> dict[str, bytes]:
    """Swap ``foreign`` in during ``sqlite3.connect``, then put the paths back.

    The returned mapping is filled with every name and its bytes in the
    directory immediately before that swap. It is empty until connect runs.
    Callers compare the directory to this mapping after the open is refused.
    Nothing here rewrites file bytes, so a SQLite write during the pinning
    read stays visible.
    """
    import jarvise_trader.store as store_module

    real = sqlite3.connect
    before: dict[str, bytes] = {}

    def connect(target: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        if kwargs.get("uri") or str(target).startswith("file:"):
            return real(target, *args, **kwargs)  # type: ignore[arg-type]
        target_path = Path(str(target))
        if target_path.name != path.name:
            return real(target, *args, **kwargs)  # type: ignore[arg-type]
        before.clear()
        before.update(_snapshot_dir(target_path.parent))
        held = target_path.with_name(target_path.name + ".swap-held")
        os.replace(target_path, held)
        os.replace(foreign, target_path)
        moved: list[str] = []
        for suffix in ("-wal", "-shm", "-journal"):
            source = Path(str(foreign) + suffix)
            if source.exists():
                os.replace(source, Path(str(target_path) + suffix))
                moved.append(suffix)
        conn = real(os.fspath(target_path))
        conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        os.replace(target_path, foreign)
        os.replace(held, target_path)
        for suffix in moved:
            source = Path(str(target_path) + suffix)
            if source.exists():
                os.replace(source, Path(str(foreign) + suffix))
        return conn

    monkeypatch.setattr(store_module.sqlite3, "connect", connect)
    return before


def _wal_index_checksum(header: bytes) -> tuple[int, int]:
    """Native checksum of the first 40 bytes of a WAL-index header."""
    total_a = 0
    total_b = 0
    for offset in range(0, 40, 8):
        first = int.from_bytes(header[offset : offset + 4], "little")
        second = int.from_bytes(header[offset + 4 : offset + 8], "little")
        total_a = (total_a + first + total_b) & 0xFFFFFFFF
        total_b = (total_b + second + total_a) & 0xFFFFFFFF
    return total_a, total_b


def _shm_after_pinning_read(before: bytes) -> bytes:
    """WAL-index bytes after the pinning read on this checkpointed fixture.

    The read-write connect rewrites the index during ``SELECT name FROM
    sqlite_master``. Each 48-byte header copy changes only ``iChange`` (u32 at
    +8, from 2 to 0) and ``aCksum`` (u32 pair at +40), recomputed over the
    first 40 bytes the way SQLite's ``walChecksumBytes`` does. ``nBackfill``
    (u32 at offset 96) goes from 4 to 0. Every other byte stays put.

    Closing a fully checkpointed WAL database would then delete ``-wal`` and
    ``-shm``. This harness renames those files back onto the foreign names
    before ``conn.close()``, so that unlink misses them and the rewritten
    index remains. The main database file and the ``-wal`` file do not change.
    """
    assert len(before) == 32768
    out = bytearray(before)
    for header_at in (0, 48):
        change_at = header_at + 8
        assert int.from_bytes(out[change_at : change_at + 4], "little") == 2
        out[change_at : change_at + 4] = b"\x00\x00\x00\x00"
        first, second = _wal_index_checksum(bytes(out[header_at : header_at + 40]))
        out[header_at + 40 : header_at + 44] = first.to_bytes(4, "little")
        out[header_at + 44 : header_at + 48] = second.to_bytes(4, "little")
    assert int.from_bytes(out[96:100], "little") == 4
    out[96:100] = b"\x00\x00\x00\x00"
    return bytes(out)


def _assert_directory_before_restore(directory: Path, before: dict[str, bytes]) -> None:
    """The refused open must not add a file or rewrite anything but the WAL index."""
    after = _snapshot_dir(directory)
    assert set(after) == set(before)
    for name in sorted(before):
        current = after[name]
        prior = before[name]
        if name.endswith("-shm"):
            assert current == _shm_after_pinning_read(prior)
            assert current != prior
            continue
        assert current == prior


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("wal", [False, True])
def test_swap_during_connect_refuses_a_foreign_database(
    tmp_path, monkeypatch: pytest.MonkeyPatch, existing: bool, wal: bool
) -> None:
    path = tmp_path / "market.sqlite"
    if existing:
        ready = open_trader_store(path)
        ready.close()
    foreign = tmp_path / "foreign.sqlite"
    _write_notes_db(foreign, wal=wal)

    def schema_must_not_run(self: TraderStore) -> None:
        del self
        raise AssertionError("ensure_schema ran")

    monkeypatch.setattr(TraderStore, "ensure_schema", schema_must_not_run)
    before_swap = _install_connect_swap(monkeypatch, path, foreign)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert before_swap
    _assert_directory_before_restore(tmp_path, before_swap)
    check = sqlite3.connect(f"{foreign.as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        version = check.execute("PRAGMA user_version").fetchone()
        names = [row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    finally:
        check.close()
    assert version is not None and version[0] == 42
    assert names == ["notes"]


@pytest.mark.parametrize("existing", [False, True])
def test_swap_during_connect_refuses_a_versioned_empty_database(
    tmp_path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    path = tmp_path / "market.sqlite"
    if existing:
        ready = open_trader_store(path)
        ready.close()
    foreign = tmp_path / "foreign.sqlite"
    conn = sqlite3.connect(foreign)
    conn.execute("PRAGMA user_version = 42")
    conn.commit()
    conn.close()
    assert _header_user_version(foreign) == 42
    before_swap = _install_connect_swap(monkeypatch, path, foreign)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert before_swap
    _assert_directory_before_restore(tmp_path, before_swap)
    assert _header_user_version(foreign) == 42


def test_swap_during_connect_refuses_extra_pages(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "market.sqlite"
    foreign = tmp_path / "foreign.sqlite"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE gone (blob BLOB)")
    conn.execute("INSERT INTO gone VALUES (zeroblob(80000))")
    conn.execute("DROP TABLE gone")
    conn.commit()
    pages = conn.execute("PRAGMA page_count").fetchone()
    version = conn.execute("PRAGMA user_version").fetchone()
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    conn.close()
    assert pages is not None and pages[0] > 1
    assert version is not None and version[0] == 0
    assert names == []
    before_swap = _install_connect_swap(monkeypatch, path, foreign)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert before_swap
    _assert_directory_before_restore(tmp_path, before_swap)


def test_zero_byte_file_is_initialized(tmp_path) -> None:
    path = tmp_path / "market.sqlite"
    path.write_bytes(b"")
    store = open_trader_store(path)
    assert store.table_names() == ("klines", "market_snapshots", "schema_meta")
    assert store._conn is not None
    marker = store._conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
    assert marker is not None and marker[0] == "hermes_trader_market"
    store.close()


def test_wal_header_without_sidecars_is_refused(tmp_path) -> None:
    path = tmp_path / "market.sqlite"
    ready = open_trader_store(path)
    ready.close()
    conn = sqlite3.connect(path)
    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    assert mode is not None and mode[0] == "wal"
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(path) + suffix)
        if side.exists():
            side.unlink()
    data = path.read_bytes()
    assert data[18] == 2 or data[19] == 2
    listing = _snapshot_dir(tmp_path)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert _snapshot_dir(tmp_path) == listing


@pytest.mark.parametrize("suffix", ["-journal", "-wal"])
def test_stray_sidecar_next_to_a_marked_store_is_refused(tmp_path, suffix: str) -> None:
    path = tmp_path / "market.sqlite"
    ready = open_trader_store(path)
    ready.close()
    before = path.read_bytes()
    side = Path(str(path) + suffix)
    side.write_bytes(b"stray")
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert path.read_bytes() == before
    assert side.read_bytes() == b"stray"


def test_marker_probe_uses_an_immutable_uri(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "market.sqlite"
    ready = open_trader_store(path)
    ready.close()
    seen: list[str] = []
    real_connect = sqlite3.connect

    def connect(target: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        seen.append(str(target))
        return real_connect(target, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("jarvise_trader.store.sqlite3.connect", connect)
    open_trader_store(path)
    probes = [item for item in seen if "mode=ro" in item]
    assert probes
    assert all("immutable=1" in item for item in probes)


def test_same_identity_requires_the_inode(tmp_path) -> None:
    from jarvise_trader.store import _same_identity

    first = tmp_path / "a.sqlite"
    second = tmp_path / "b.sqlite"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    assert _same_identity(first.lstat(), first.lstat())
    assert not _same_identity(first.lstat(), second.lstat())


def test_marked_replacement_before_open_is_refused(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "market.sqlite"
    ready = open_trader_store(path)
    ready.close()
    other = tmp_path / "other.sqlite"
    other_store = open_trader_store(other)
    other_store.close()
    other_bytes = other.read_bytes()

    def swap(target: Path) -> None:
        os.replace(other, Path(target))

    monkeypatch.setattr("jarvise_trader.store._before_writable_open", swap)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert path.read_bytes() == other_bytes
    check = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        version = check.execute("PRAGMA user_version").fetchone()
        kind = check.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
    finally:
        check.close()
    assert version is not None and version[0] == 1
    assert kind is not None and kind[0] == "hermes_trader_market"


def test_marked_replacement_after_fd_open_is_refused(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "market.sqlite"
    ready = open_trader_store(path)
    ready.close()
    other = tmp_path / "other.sqlite"
    other_store = open_trader_store(other)
    other_store.close()
    other_bytes = other.read_bytes()

    def swap(target: Path) -> None:
        os.replace(other, Path(target))

    monkeypatch.setattr("jarvise_trader.store._before_verified_connect", swap)
    with pytest.raises(TraderStoreError, match="refusing_foreign_store"):
        open_trader_store(path)
    assert path.read_bytes() == other_bytes


def test_file_appearing_before_exclusive_create_is_not_reused(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "market.sqlite"

    def plant(target: Path) -> None:
        Path(target).write_bytes(b"")

    monkeypatch.setattr("jarvise_trader.store._before_exclusive_create", plant)
    with pytest.raises(TraderStoreError, match="unable to open trader store"):
        open_trader_store(path)
    assert path.read_bytes() == b""
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(path) + suffix).exists()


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
