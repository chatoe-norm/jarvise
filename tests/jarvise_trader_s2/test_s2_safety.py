"""Regressions for the Hermes S2 closed-bar and snapshot safety review."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping

import pytest
from envguard import strip_forbidden_process_env

from jarvise_trader.filter import FilteredMarket, FilterError, assert_no_forbidden, filter_market_payload
from jarvise_trader.klines import fetch_closed_klines
from jarvise_trader.snapshot import build_market_snapshot, persist_market_snapshot
from jarvise_trader.store import ClosedBar, TraderStore, TraderStoreError, open_trader_store

# 2023-11-14T00:00:00Z. Divisible by 1d, so every declared interval lines up.
T0 = 1_699_920_000_000
STEP_4H = 4 * 60 * 60 * 1000


@pytest.fixture(autouse=True)
def _strip_forbidden_env(monkeypatch: pytest.MonkeyPatch) -> None:
    strip_forbidden_process_env(monkeypatch)


def _series_payload(open_time: int, close_time: int, *, as_of: int) -> dict[str, object]:
    return {
        "as_of_ms": as_of,
        "series": [
            {
                "source": "binance_spot",
                "symbol": "BTCUSDT",
                "interval": "4h",
                "bars": [
                    {
                        "open_time": open_time,
                        "close_time": close_time,
                        "open": "100",
                        "high": "101",
                        "low": "99",
                        "close": "100.5",
                        "volume": "1",
                    }
                ],
            }
        ],
    }


def test_filter_rejects_a_short_close_on_a_forming_4h_bar() -> None:
    """Review repro: 4h open t0, close_time t0+1, as_of t0+1h must not pass."""
    as_of = T0 + 60 * 60 * 1000
    with pytest.raises(FilterError, match="bad_close_time"):
        filter_market_payload(_series_payload(T0, T0 + 1, as_of=as_of))


def test_filter_rejects_a_misaligned_open() -> None:
    as_of = T0 + 60 * 60 * 1000
    with pytest.raises(FilterError, match="misaligned_open"):
        filter_market_payload(_series_payload(T0 + 123, T0 + 124, as_of=as_of))


def test_poisoned_cache_row_is_not_served(tmp_path) -> None:
    """A bad row inserted past the checker must not come back with zero fetches."""
    store = open_trader_store(tmp_path / "market.sqlite")
    conn = store._conn
    assert conn is not None
    conn.execute(
        """
        INSERT INTO klines (
            source, symbol, interval, open_time, close_time, open, high, low, close, volume
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("binance_spot", "BTCUSDT", "4h", T0, T0 + 1, "100", "101", "99", "100.5", "1"),
    )
    conn.commit()
    calls: list[tuple[str, dict[str, str]]] = []

    def transport(url: str, params: Mapping[str, str]) -> list[list[object]]:
        calls.append((url, dict(params)))
        return [[T0, "10", "11", "9", "10", "5", T0 + STEP_4H - 1]]

    now_ms = T0 + STEP_4H + 1
    bars = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "4h",
        transport=transport,
        now_ms=now_ms,
        store=store,
        limit=1,
    )
    assert len(calls) == 1
    assert bars[0].open_time == T0
    assert bars[0].close_time == T0 + STEP_4H - 1
    assert bars[0].close != "100.5"
    store.close()


def test_upsert_refuses_a_shaped_forming_bar_and_later_fetch_uses_transport(tmp_path) -> None:
    """A 4h bar with a correct close is still forming at t0+1h and must not be cached."""
    store = open_trader_store(tmp_path / "market.sqlite")
    forming = ClosedBar(
        "binance_spot",
        "BTCUSDT",
        "4h",
        T0,
        T0 + STEP_4H - 1,
        "100",
        "110",
        "90",
        "105",
        "3",
    )
    with pytest.raises(TraderStoreError, match="bar_not_closed"):
        store.upsert_klines([forming], observed_ms=T0 + 60 * 60 * 1000)
    assert store.get_klines("binance_spot", "BTCUSDT", "4h") == ()
    calls: list[int] = []

    def transport(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        calls.append(1)
        return [[T0, "10", "11", "9", "10", "5", T0 + STEP_4H - 1]]

    now_ms = T0 + STEP_4H + 1
    bars = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "4h",
        transport=transport,
        now_ms=now_ms,
        store=store,
        limit=1,
    )
    assert calls == [1]
    assert bars[0].close == "10"
    assert bars[0].close_time == T0 + STEP_4H - 1
    stored = store.get_klines("binance_spot", "BTCUSDT", "4h")
    assert len(stored) == 1
    assert stored[0].close == "10"
    store.close()


def test_atomic_writer_refuses_a_shaped_forming_bar(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    forming = ClosedBar(
        "binance_spot",
        "BTCUSDT",
        "4h",
        T0,
        T0 + STEP_4H - 1,
        "100",
        "110",
        "90",
        "105",
        "3",
    )
    as_of = T0 + 60 * 60 * 1000
    with pytest.raises(TraderStoreError, match="bar_not_closed"):
        store.write_snapshot_and_klines(
            "ab" * 32,
            as_of,
            _empty_snapshot_body(),
            1,
            [forming],
            observed_ms=as_of,
        )
    assert store.get_klines("binance_spot", "BTCUSDT", "4h") == ()
    assert _snapshot_count(store) == 0
    store.close()


def _plant_kline(store: TraderStore, open_time: object, close_time: object, close: str) -> None:
    conn = store._conn
    assert conn is not None
    conn.execute(
        """
        INSERT INTO klines (
            source, symbol, interval, open_time, close_time, open, high, low, close, volume
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("binance_spot", "BTCUSDT", "4h", open_time, close_time, "100", "110", "90", close, "3"),
    )
    conn.commit()


def _fetch_one_4h(store: TraderStore, calls: list[int]) -> tuple[ClosedBar, ...]:
    def transport(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        calls.append(1)
        return [[T0, "10", "11", "9", "10", "5", T0 + STEP_4H - 1]]

    return fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "4h",
        transport=transport,
        now_ms=T0 + STEP_4H + 1,
        store=store,
        limit=1,
    )


def test_malformed_text_timestamp_is_a_cache_miss(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    _plant_kline(store, T0, "not-a-time", "105")
    calls: list[int] = []
    bars = _fetch_one_4h(store, calls)
    assert calls == [1]
    assert bars[0].close == "10"
    assert bars[0].close_time == T0 + STEP_4H - 1
    store.close()


def test_fractional_timestamp_is_a_cache_miss(tmp_path) -> None:
    """A REAL close time must not be truncated into a closed bar and then served."""
    store = open_trader_store(tmp_path / "market.sqlite")
    _plant_kline(store, T0, float(T0 + STEP_4H - 1) + 0.5, "105")
    calls: list[int] = []
    bars = _fetch_one_4h(store, calls)
    assert calls == [1]
    assert bars[0].close == "10"
    store.close()


def test_store_rejects_a_misaligned_or_short_bar(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    short = ClosedBar("binance_spot", "BTCUSDT", "4h", T0, T0 + 1, "100", "101", "99", "100.5", "1")
    with pytest.raises(TraderStoreError, match="bad_close_time"):
        store.upsert_klines([short], observed_ms=T0 + STEP_4H)
    shifted = ClosedBar(
        "binance_spot",
        "BTCUSDT",
        "4h",
        T0 + 123,
        T0 + 123 + STEP_4H - 1,
        "100",
        "101",
        "99",
        "100.5",
        "1",
    )
    with pytest.raises(TraderStoreError, match="misaligned_open"):
        store.upsert_klines([shifted], observed_ms=T0 + STEP_4H)
    assert store.get_klines("binance_spot", "BTCUSDT", "4h") == ()
    store.close()


def test_allowlist_matches_market_snapshot_body() -> None:
    """The store allowlist is the key tree ``MarketSnapshot.body`` produces."""
    from jarvise_trader.snapshot import (
        BAR_BODY_KEYS,
        PIVOT_BODY_KEYS,
        SERIES_BODY_KEYS,
        SNAPSHOT_BODY_KEYS,
        STRUCTURE_BODY_KEYS,
    )

    step = 3_600_000
    bars: list[dict[str, object]] = []
    for index in range(40):
        open_time = T0 + index * step
        price = 100 + (index % 7)
        bars.append(
            {
                "open_time": open_time,
                "close_time": open_time + step - 1,
                "open": str(price),
                "high": str(price + 3),
                "low": str(price - 1),
                "close": str(price + 1),
                "volume": "8",
            }
        )
    market = filter_market_payload(
        {
            "as_of_ms": T0 + 40 * step,
            "series": [
                {
                    "source": "binance_spot",
                    "symbol": "BTCUSDT",
                    "interval": "1h",
                    "bars": bars,
                }
            ],
        }
    )
    body = build_market_snapshot(market).body()
    assert set(body) == SNAPSHOT_BODY_KEYS
    series = body["series"]
    assert isinstance(series, list) and series
    first = series[0]
    assert isinstance(first, dict)
    assert set(first) == SERIES_BODY_KEYS
    stored_bars = first["bars"]
    assert isinstance(stored_bars, list) and stored_bars
    assert isinstance(stored_bars[0], dict)
    assert set(stored_bars[0]) == BAR_BODY_KEYS
    structure = first["structure"]
    assert isinstance(structure, dict)
    assert set(structure) == STRUCTURE_BODY_KEYS
    pivots = [
        structure[key]
        for key in ("last_high", "previous_high", "last_low", "previous_low")
        if isinstance(structure[key], dict)
    ]
    assert pivots
    assert all(set(item) == PIVOT_BODY_KEYS for item in pivots)


def test_persist_rolls_back_when_a_kline_write_fails(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    step = 3_600_000
    built = build_market_snapshot(
        filter_market_payload(
            {
                "as_of_ms": T0 + step,
                "series": [
                    {
                        "source": "binance_spot",
                        "symbol": "BTCUSDT",
                        "interval": "1h",
                        "bars": [
                            {
                                "open_time": T0,
                                "close_time": T0 + step - 1,
                                "open": "10",
                                "high": "11",
                                "low": "9",
                                "close": "10",
                                "volume": "1",
                            }
                        ],
                    }
                ],
            }
        )
    )
    conn = store._conn
    assert conn is not None
    conn.execute(
        """
        CREATE TRIGGER kline_fail BEFORE INSERT ON klines
        BEGIN
            SELECT RAISE(ABORT, 'injected');
        END
        """
    )
    conn.commit()
    with pytest.raises(sqlite3.Error, match="injected"):
        persist_market_snapshot(store, built, stored_ms=1)
    snapshots = conn.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()
    klines = conn.execute("SELECT COUNT(*) FROM klines").fetchone()
    assert snapshots is not None and snapshots[0] == 0
    assert klines is not None and klines[0] == 0
    store.close()


def _empty_snapshot_body() -> dict[str, object]:
    return build_market_snapshot(FilteredMarket(as_of_ms=T0 + STEP_4H, symbols=(), series=())).body()


def _snapshot_count(store: object) -> int:
    conn = store._conn  # type: ignore[attr-defined]
    assert conn is not None
    row = conn.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()
    assert row is not None
    return int(row[0])


def test_account_shaped_snapshot_is_not_stored(tmp_path) -> None:
    """Review repro: futures account names must not be written."""
    store = open_trader_store(tmp_path / "market.sqlite")
    body = {"marginBalance": "5", "entryPrice": "1", "api_key": "x", "username": "u"}
    with pytest.raises(TraderStoreError, match="forbidden_field"):
        store.save_snapshot("ab" * 32, 1, body, 1)
    assert _snapshot_count(store) == 0
    conn = store._conn
    assert conn is not None
    conn.execute(
        "INSERT INTO market_snapshots(snapshot_id, as_of_ms, body, stored_ms) VALUES (?, ?, ?, ?)",
        ("ab" * 32, 1, json.dumps(body), 1),
    )
    conn.commit()
    with pytest.raises(TraderStoreError, match="forbidden_field") as loaded:
        store.load_snapshot("ab" * 32)
    assert "marginBalance" not in str(loaded.value)
    store.close()


def test_snapshot_body_rejects_an_unknown_key(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    snapshot_id = "cd" * 32
    body = _empty_snapshot_body()
    store.save_snapshot(snapshot_id, T0 + STEP_4H, body, 1)
    extra = dict(body)
    extra["color"] = "blue"
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.save_snapshot(snapshot_id, T0 + STEP_4H, extra, 2)
    loaded = store.load_snapshot(snapshot_id)
    assert "color" not in loaded
    assert _snapshot_count(store) == 1
    conn = store._conn
    assert conn is not None
    planted = "ef" * 32
    planted_body = dict(body)
    planted_body["color"] = "blue"
    conn.execute(
        "INSERT INTO market_snapshots(snapshot_id, as_of_ms, body, stored_ms) VALUES (?, ?, ?, ?)",
        (planted, 1, json.dumps(planted_body), 1),
    )
    conn.commit()
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.load_snapshot(planted)
    store.close()


def _one_bar_body() -> dict[str, object]:
    step = 3_600_000
    market = filter_market_payload(
        {
            "as_of_ms": T0 + step,
            "series": [
                {
                    "source": "binance_spot",
                    "symbol": "BTCUSDT",
                    "interval": "1h",
                    "bars": [
                        {
                            "open_time": T0,
                            "close_time": T0 + step - 1,
                            "open": "10",
                            "high": "11",
                            "low": "9",
                            "close": "10",
                            "volume": "1",
                        }
                    ],
                }
            ],
        }
    )
    body = build_market_snapshot(market).body()
    assert isinstance(body, dict)
    return body


def _clone_body(body: dict[str, object]) -> dict[str, object]:
    cloned = json.loads(json.dumps(body))
    assert isinstance(cloned, dict)
    return cloned


def _plant_snapshot(store: TraderStore, snapshot_id: str, body: dict[str, object]) -> None:
    conn = store._conn
    assert conn is not None
    conn.execute(
        "INSERT INTO market_snapshots(snapshot_id, as_of_ms, body, stored_ms) VALUES (?, ?, ?, ?)",
        (snapshot_id, 1, json.dumps(body), 1),
    )
    conn.commit()


def test_nested_unknown_snapshot_keys_are_rejected(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    body = _one_bar_body()
    as_of = int(body["as_of_ms"])  # type: ignore[arg-type]
    store.save_snapshot("aa" * 32, as_of, body, 1)
    series_extra = _clone_body(body)
    series = series_extra["series"]
    assert isinstance(series, list)
    assert isinstance(series[0], dict)
    series[0]["color"] = "x"
    bar_extra = _clone_body(body)
    bars = bar_extra["series"]
    assert isinstance(bars, list) and isinstance(bars[0], dict)
    stored_bars = bars[0]["bars"]
    assert isinstance(stored_bars, list) and isinstance(stored_bars[0], dict)
    stored_bars[0]["color"] = "x"
    structure_extra = _clone_body(body)
    structure_series = structure_extra["series"]
    assert isinstance(structure_series, list) and isinstance(structure_series[0], dict)
    structure = structure_series[0]["structure"]
    assert isinstance(structure, dict)
    structure["color"] = "x"
    cases = (
        ("ab" * 32, series_extra),
        ("ac" * 32, bar_extra),
        ("ad" * 32, structure_extra),
    )
    for snapshot_id, extra in cases:
        with pytest.raises(TraderStoreError, match="snapshot_body"):
            store.save_snapshot(snapshot_id, as_of, extra, 1)
        _plant_snapshot(store, snapshot_id, extra)
        with pytest.raises(TraderStoreError, match="snapshot_body"):
            store.load_snapshot(snapshot_id)
    loaded = store.load_snapshot("aa" * 32)
    assert loaded["kind"] == "trader_market_snapshot"
    store.close()


def test_snapshot_kind_and_version_are_rejected(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    body = _one_bar_body()
    as_of = int(body["as_of_ms"])  # type: ignore[arg-type]
    other = _clone_body(body)
    other["kind"] = "other"
    newer = _clone_body(body)
    newer["version"] = 2
    for snapshot_id, extra in (("ba" * 32, other), ("bb" * 32, newer)):
        with pytest.raises(TraderStoreError, match="snapshot_body"):
            store.save_snapshot(snapshot_id, as_of, extra, 1)
        _plant_snapshot(store, snapshot_id, extra)
        with pytest.raises(TraderStoreError, match="snapshot_body"):
            store.load_snapshot(snapshot_id)
    store.close()


def test_snapshot_body_rejects_a_bar_that_is_still_forming(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    body = _one_bar_body()
    forming = _clone_body(body)
    forming["as_of_ms"] = T0 + 1_000
    snapshot_id = "ca" * 32
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.save_snapshot(snapshot_id, T0 + 1_000, forming, 1)
    assert _snapshot_count(store) == 0
    _plant_snapshot(store, snapshot_id, forming)
    with pytest.raises(TraderStoreError, match="snapshot_body"):
        store.load_snapshot(snapshot_id)
    store.close()


_ADDED_FORBIDDEN = (
    "api_key",
    "secret",
    "signature",
    "listenkey",
    "user_id",
    "username",
    "notional",
    "entryprice",
    "marginbalance",
    "crosswalletbalance",
    "positionside",
)


@pytest.mark.parametrize("name", _ADDED_FORBIDDEN)
def test_each_added_forbidden_name_is_rejected(name: str) -> None:
    variants = (name, name.upper(), name[:1].upper() + name[1:])
    for variant in variants:
        with pytest.raises(FilterError, match="forbidden_field"):
            assert_no_forbidden({variant: "x"})
        with pytest.raises(FilterError, match="forbidden_field"):
            filter_market_payload({"as_of_ms": T0 + STEP_4H, "series": [], variant: "x"})
