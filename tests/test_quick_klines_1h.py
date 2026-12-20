"""On-demand closed 1h klines loader. Injected get. No network."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from jarvise_assist import quick_klines_1h
from jarvise_assist.quick_klines_1h import load_1h_klines, load_1h_klines_batch
from jarvise_assist.quick_scan import SHADOW_BARS_1H
from jarvise_ingest.db import MARKET_TECHNICALS_SCHEMA, connect
from jarvise_ingest.timeframes import INTERVAL_MS

H1 = INTERVAL_MS["1h"]
NOW = 1_700_000_000_000
FORMING = NOW // H1 * H1
LATEST_CLOSED = FORMING - H1


def _bar(open_ms: int, price: float = 100.0) -> list[float]:
    return [float(open_ms), price, price + 1.0, price - 1.0, price + 0.5, 10.0]


def _closed_bars(n: int = 8, *, end_open: int = LATEST_CLOSED, price: float = 100.0) -> list[list[float]]:
    start = end_open - (n - 1) * H1
    return [_bar(start + i * H1, price + i) for i in range(n)]


def _kline_row(bar: list[float], *, close_ms: int | None = None) -> list[object]:
    open_ms = int(bar[0])
    close_time = open_ms + H1 - 1 if close_ms is None else close_ms
    return [open_ms, str(bar[1]), str(bar[2]), str(bar[3]), str(bar[4]), str(bar[5]), close_time]


def _http_rows(bars: list[list[float]], *, forming: bool = True) -> list[list[object]]:
    rows = [_kline_row(bar) for bar in bars]
    if forming:
        forming_bar = _bar(FORMING, 999.0)
        rows.append(_kline_row(forming_bar, close_ms=FORMING + H1 - 1))
    return rows


class _Get:
    def __init__(self, payload: object | None = None, error: BaseException | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, dict[str, object], float]] = []

    def __call__(self, path: str, params: dict[str, object], timeout: float) -> object:
        self.calls.append((path, params, timeout))
        if self.error is not None:
            raise self.error
        return self.payload


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    quick_klines_1h._clear_cache()


def _insert_bars(conn: sqlite3.Connection, symbol: str, bars: list[list[float]]) -> None:
    for bar in bars:
        conn.execute(
            """
            INSERT INTO market_technicals(
                symbol, timestamp, timeframe, open, high, low, close, volume,
                atr_14, rsi_14, ema_20, ema_200
            ) VALUES (?, ?, '1h', ?, ?, ?, ?, ?, 1, 50, 100, 99)
            """,
            (symbol, int(bar[0]), bar[1], bar[2], bar[3], bar[4], bar[5]),
        )
    conn.commit()


def test_http_load_returns_closed_bars_and_excludes_forming() -> None:
    bars = _closed_bars()
    get = _Get(_http_rows(bars, forming=True))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=len(bars))
    assert result.ok is True
    assert result.reason is None
    assert result.source == "http"
    assert result.latest_closed_open_ms == LATEST_CLOSED
    assert [int(row[0]) for row in result.bars] == [int(row[0]) for row in bars]
    assert all(int(row[0]) != FORMING for row in result.bars)
    assert get.calls[0][0] == "/fapi/v1/klines"
    assert get.calls[0][1]["interval"] == "1h"
    assert get.calls[0][1]["endTime"] == FORMING - 1
    assert get.calls[0][1]["limit"] == len(bars)


def test_cache_hit_in_same_closed_hour_makes_no_extra_get() -> None:
    bars = _closed_bars()
    get = _Get(_http_rows(bars))
    first = load_1h_klines("ethusdt", now_ms=NOW, get=get, limit=len(bars))
    second = load_1h_klines("ETHUSDT", now_ms=NOW + 60_000, get=get, limit=len(bars))
    assert first.ok is True
    assert second.ok is True
    assert second.source == "cache"
    assert second.bars == first.bars
    assert len(get.calls) == 1


def test_next_closed_hour_misses_cache_and_refetches() -> None:
    first_bars = _closed_bars()
    next_now = NOW + H1
    next_forming = next_now // H1 * H1
    next_latest = next_forming - H1
    next_bars = _closed_bars(end_open=next_latest)
    payloads = [_http_rows(first_bars), [_kline_row(bar) for bar in next_bars]]

    class SeqGet:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, path: str, params: dict[str, object], timeout: float) -> object:
            payload = payloads[self.calls]
            self.calls += 1
            return payload

    get = SeqGet()
    first = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=len(first_bars))
    second = load_1h_klines("BTCUSDT", now_ms=next_now, get=get, limit=len(next_bars))
    assert first.latest_closed_open_ms == LATEST_CLOSED
    assert second.ok is True
    assert second.source == "http"
    assert second.latest_closed_open_ms == next_latest
    assert get.calls == 2


def test_stale_series_fails_closed() -> None:
    stale_end = LATEST_CLOSED - 3 * H1
    bars = _closed_bars(end_open=stale_end)
    get = _Get(_http_rows(bars, forming=False))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=len(bars))
    assert result.ok is False
    assert result.reason == "stale_or_gapped"
    assert result.bars == []
    assert result.source is None


def test_gapped_series_fails_closed() -> None:
    bars = _closed_bars(6)
    del bars[3]
    get = _Get(_http_rows(bars, forming=False))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=6)
    assert result.ok is False
    assert result.reason == "stale_or_gapped"
    assert result.bars == []


def test_empty_decode_is_missing() -> None:
    get = _Get([])
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get)
    assert result.ok is False
    assert result.reason == "missing"
    assert result.bars == []


def test_zero_ohlc_is_not_a_successful_book() -> None:
    bars = _closed_bars()
    bars[-1][4] = 0.0
    get = _Get(_http_rows(bars, forming=False))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=len(bars))
    assert result.ok is False
    assert result.bars == []
    assert result.reason == "stale_or_gapped"


def test_invalid_symbol_does_not_fetch() -> None:
    get = _Get(_http_rows(_closed_bars()))
    blank = load_1h_klines("  ", now_ms=NOW, get=get)
    junk = load_1h_klines("not a symbol", now_ms=NOW, get=get)
    assert blank.ok is False and blank.reason == "invalid_symbol"
    assert junk.ok is False and junk.reason == "invalid_symbol"
    assert get.calls == []


def test_batch_isolates_fetch_error_and_keeps_healthy_bars() -> None:
    bars = _closed_bars()
    healthy = _http_rows(bars)

    def get(path: str, params: dict[str, object], timeout: float) -> object:
        if params["symbol"] == "ETHUSDT":
            raise RuntimeError("boom")
        return healthy

    results = {
        row.symbol: row
        for row in load_1h_klines_batch(["BTCUSDT", "ETHUSDT"], now_ms=NOW, get=get, limit=len(bars))
    }
    assert results["BTCUSDT"].ok is True
    assert results["BTCUSDT"].bars
    assert results["ETHUSDT"].ok is False
    assert results["ETHUSDT"].reason == "fetch_error"


def test_batch_isolates_rate_limit_and_keeps_healthy_bars() -> None:
    bars = _closed_bars()
    healthy = _http_rows(bars)
    request = httpx.Request("GET", "https://fapi.binance.com/fapi/v1/klines")
    healthy_done = threading.Event()

    def get(path: str, params: dict[str, object], timeout: float) -> object:
        if params["symbol"] == "SOLUSDT":
            assert healthy_done.wait(2)
            response = httpx.Response(429, request=request)
            raise httpx.HTTPStatusError("rate", request=request, response=response)
        payload = healthy
        healthy_done.set()
        return payload

    results = {
        row.symbol: row
        for row in load_1h_klines_batch(["BTCUSDT", "SOLUSDT"], now_ms=NOW, get=get, limit=len(bars))
    }
    assert results["BTCUSDT"].ok is True
    assert results["BTCUSDT"].bars
    assert results["SOLUSDT"].ok is False
    assert results["SOLUSDT"].reason == "rate_limit"


def test_batch_budget_miss_leaves_healthy_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(quick_klines_1h, "REFRESH_BUDGET_S", 0.05)
    bars = _closed_bars()
    healthy = _http_rows(bars)

    def get(path: str, params: dict[str, object], timeout: float) -> object:
        if params["symbol"] == "ETHUSDT":
            time.sleep(0.2)
        return healthy

    results = {
        row.symbol: row
        for row in load_1h_klines_batch(["BTCUSDT", "ETHUSDT"], now_ms=NOW, get=get, limit=len(bars))
    }
    assert results["BTCUSDT"].ok is True
    assert results["ETHUSDT"].ok is False
    assert results["ETHUSDT"].reason == "budget"


def test_fresh_sqlite_skips_http(tmp_path: Path) -> None:
    conn = connect(tmp_path / "klines.db")
    conn.executescript(MARKET_TECHNICALS_SCHEMA)
    bars = _closed_bars()
    _insert_bars(conn, "BTCUSDT", bars)
    get = _Get(_http_rows(bars))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, conn=conn, limit=len(bars))
    conn.close()
    assert result.ok is True
    assert result.source == "sqlite"
    assert [int(row[0]) for row in result.bars] == [int(row[0]) for row in bars]
    assert get.calls == []


def test_missing_sqlite_falls_back_to_http(tmp_path: Path) -> None:
    conn = connect(tmp_path / "empty.db")
    conn.executescript(MARKET_TECHNICALS_SCHEMA)
    bars = _closed_bars()
    get = _Get(_http_rows(bars))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, conn=conn, limit=len(bars))
    conn.close()
    assert result.ok is True
    assert result.source == "http"
    assert len(get.calls) == 1


def test_stale_sqlite_falls_back_to_http(tmp_path: Path) -> None:
    conn = connect(tmp_path / "stale.db")
    conn.executescript(MARKET_TECHNICALS_SCHEMA)
    _insert_bars(conn, "BTCUSDT", _closed_bars(end_open=LATEST_CLOSED - 3 * H1))
    bars = _closed_bars()
    get = _Get(_http_rows(bars))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, conn=conn, limit=len(bars))
    conn.close()
    assert result.ok is True
    assert result.source == "http"
    assert len(get.calls) == 1


def test_sqlite_error_falls_back_to_http() -> None:
    class Boom:
        def execute(self, *args: object, **kwargs: object) -> object:
            raise sqlite3.Error("nope")

    bars = _closed_bars()
    get = _Get(_http_rows(bars))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, conn=Boom(), limit=len(bars))  # type: ignore[arg-type]
    assert result.ok is True
    assert result.source == "http"
    assert len(get.calls) == 1


def test_default_limit_matches_shadow_bars() -> None:
    assert SHADOW_BARS_1H == 200
    get = _Get(_http_rows(_closed_bars(SHADOW_BARS_1H)))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get)
    assert result.ok is True
    assert get.calls[0][1]["limit"] == SHADOW_BARS_1H


def test_module_source_has_no_quick_live() -> None:
    source = Path(quick_klines_1h.__file__).read_text(encoding="utf-8")
    assert "quick_live" not in source


def test_cache_short_limit_then_long_limit_refetches() -> None:
    calls: list[int] = []

    def get(path: str, params: dict[str, object], timeout: float) -> object:
        limit = int(params["limit"])
        calls.append(limit)
        return _http_rows(_closed_bars(limit))

    first = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=50)
    second = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=200)
    assert first.ok is True
    assert len(first.bars) == 50
    assert second.ok is True
    assert len(second.bars) == 200
    assert calls == [50, 200]


def test_cache_long_limit_then_short_limit_returns_newest() -> None:
    bars = _closed_bars(200)
    get = _Get(_http_rows(bars))
    first = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=200)
    second = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=50)
    assert first.ok is True
    assert len(first.bars) == 200
    assert second.ok is True
    assert second.source == "cache"
    assert len(second.bars) == 50
    assert [int(row[0]) for row in second.bars] == [int(row[0]) for row in bars[-50:]]
    assert len(get.calls) == 1


def test_short_sqlite_falls_back_to_http(tmp_path: Path) -> None:
    conn = connect(tmp_path / "short.db")
    conn.executescript(MARKET_TECHNICALS_SCHEMA)
    _insert_bars(conn, "BTCUSDT", _closed_bars(40))
    bars = _closed_bars(200)
    get = _Get(_http_rows(bars))
    result = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, conn=conn, limit=200)
    conn.close()
    assert result.ok is True
    assert result.source == "http"
    assert len(result.bars) == 200
    assert len(get.calls) == 1


def test_http_short_series_is_insufficient_bars() -> None:
    get = _Get(_http_rows(_closed_bars(40)))
    first = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=200)
    second = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=200)
    assert first.ok is False
    assert first.reason == "insufficient_bars"
    assert first.bars == []
    assert first.source is None
    assert second.reason == "insufficient_bars"
    assert len(get.calls) == 2


def test_batch_duplicate_symbols_fetch_once() -> None:
    bars = _closed_bars()
    get = _Get(_http_rows(bars))
    results = load_1h_klines_batch(["BTCUSDT", "btcusdt", "BTCUSDT"], now_ms=NOW, get=get, limit=len(bars))
    assert len(results) == 3
    assert all(row.ok is True for row in results)
    assert all(row.symbol == "BTCUSDT" for row in results)
    assert all(len(row.bars) == len(bars) for row in results)
    assert results[0].bars == results[1].bars == results[2].bars
    assert len(get.calls) == 1


def test_non_positive_limit_fails_closed() -> None:
    get = _Get(_http_rows(_closed_bars()))
    zero = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=0)
    negative = load_1h_klines("BTCUSDT", now_ms=NOW, get=get, limit=-1)
    assert zero.ok is False and zero.reason == "invalid_limit" and zero.bars == []
    assert negative.ok is False and negative.reason == "invalid_limit" and negative.bars == []
    assert get.calls == []
