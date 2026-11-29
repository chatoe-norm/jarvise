"""Regressions for the Hermes S2 closed-bar and snapshot safety review."""

from __future__ import annotations

from collections.abc import Mapping

import pytest
from envguard import strip_forbidden_process_env

from jarvise_trader.filter import FilterError, filter_market_payload
from jarvise_trader.klines import fetch_closed_klines
from jarvise_trader.store import ClosedBar, TraderStoreError, open_trader_store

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


def test_store_rejects_a_misaligned_or_short_bar(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    short = ClosedBar("binance_spot", "BTCUSDT", "4h", T0, T0 + 1, "100", "101", "99", "100.5", "1")
    with pytest.raises(TraderStoreError, match="bad_close_time"):
        store.upsert_klines([short])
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
        store.upsert_klines([shifted])
    assert store.get_klines("binance_spot", "BTCUSDT", "4h") == ()
    store.close()
