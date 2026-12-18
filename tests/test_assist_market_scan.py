from __future__ import annotations

import sqlite3
from contextlib import closing

import httpx
import pytest

from jarvise import jobs
from jarvise_assist import market_scan as scan
from jarvise_ingest.timeframes import INTERVAL_MS

NOW_MS = 1_800_000_000_000


def contract(symbol: str, **fields: str) -> dict[str, str]:
    return {
        "symbol": symbol,
        "baseAsset": symbol.removesuffix("USDT"),
        "contractType": "PERPETUAL",
        "status": "TRADING",
        "quoteAsset": "USDT",
        **fields,
    }


def test_discovery_filters_and_ranks_by_numeric_quote_volume():
    contracts = [
        contract("AAAUSDT"),
        contract("BBBUSDT"),
        contract("CCCUSDT", status="PENDING_TRADING"),
        contract("DDDUSDT", contractType="CURRENT_QUARTER"),
        contract("EEEUSDC", quoteAsset="USDC"),
        *(contract(f"{stable}USDT") for stable in ("USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD")),
    ]
    tickers = [
        {"symbol": row["symbol"], "quoteVolume": str(volume)}
        for row, volume in zip(contracts, [9, 100] + [10000] * (len(contracts) - 2), strict=True)
    ]
    tickers.extend(
        [{"symbol": "ZZZUSDT", "quoteVolume": "10000"}, {"symbol": "AAAUSDT", "quoteVolume": "NaN"}]
    )
    result = scan.build_scan_universe(lambda: {"symbols": contracts}, lambda: tickers, 10)
    assert result == [("BBBUSDT", 100.0), ("AAAUSDT", 9.0)]
    assert scan.build_scan_universe(lambda: {"symbols": contracts}, lambda: tickers, 1) == result[:1]


@pytest.mark.parametrize(
    ("value", "expected"), [("-1", 10), ("15", 15), ("1000", 100), ("bad", 40), ("", 40)]
)
def test_top_n_clamp(monkeypatch, value, expected):
    monkeypatch.setenv("JARVISE_ASSIST_SCAN_TOP_N", value)
    assert scan.configured_top_n() == expected


class FakeMarket:
    def __init__(self, symbols: dict[str, int]):
        self.symbols = symbols
        self.now_ms = NOW_MS
        self.elapsed = 0.0
        self.seconds_per_kline = 0.0
        self.failed: set[str] = set()
        self.delay_bars = 0
        self.klines: list[tuple[str, str, int]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "fapi.binance.com"
        assert "X-MBX-APIKEY" not in request.headers and "Authorization" not in request.headers
        assert "signature" not in request.url.params
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json={"symbols": [contract(symbol) for symbol in self.symbols]})
        if request.url.path == "/fapi/v1/ticker/24hr":
            assert not request.url.params
            return httpx.Response(
                200,
                json=[{"symbol": symbol, "quoteVolume": str(i)} for i, symbol in enumerate(self.symbols)],
            )
        assert request.url.path == "/fapi/v1/klines"
        symbol, frame = request.url.params["symbol"], request.url.params["interval"]
        limit = int(request.url.params["limit"])
        self.klines.append((symbol, frame, limit))
        self.elapsed += self.seconds_per_kline
        if symbol in self.failed:
            return httpx.Response(503)
        step = INTERVAL_MS[frame]
        current = (self.now_ms // step - self.delay_bars) * step
        closed = min(limit - 1, self.symbols[symbol])
        bars = [
            [t, 100 + i / 10, 102 + i / 10, 99 + i / 10, 101 + i / 10, 10, t + step - 1]
            for i, t in enumerate(range(current - closed * step, current + step, step))
        ]
        return httpx.Response(200, json=bars)

    def run(self, path, *, budget=240):
        with httpx.Client(transport=httpx.MockTransport(self)) as client:
            return scan.run_market_scan(
                path,
                top_n=40,
                now_ms=self.now_ms,
                budget_s=budget,
                client=client,
                clock=lambda: self.elapsed,
            )


def test_scan_caches_closed_bars_scores_and_isolates_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVISE_ANALYZE_MTF", "true")
    monkeypatch.setenv("JARVISE_ANALYZE_HTF", "1d")
    main = tmp_path / "ledger.db"
    with closing(sqlite3.connect(main)) as conn:
        conn.executescript(
            "CREATE TABLE universe_membership(symbol TEXT); INSERT INTO universe_membership VALUES ('OWNER');"
        )
    before = main.read_bytes()
    fake = FakeMarket({"SHORTUSDT": 199, "HEALTHYUSDT": 900, "BROKENUSDT": 900})
    fake.failed.add("BROKENUSDT")
    assert fake.run(main)["status"] == "complete"
    snapshot = scan.latest_scan(main, max_age_ms=0, now_ms=NOW_MS)
    assert snapshot is not None
    assert snapshot["age_ms"] == 0
    bad, healthy, short = snapshot["rows"]
    assert bad["skip_reason"] == "fetch_error"
    assert healthy["skip_reason"] is None and healthy["confidence"] is not None
    assert healthy["bars_4h"] >= 220
    assert healthy["analysis_bar_open_ms"] + INTERVAL_MS["4h"] <= NOW_MS
    assert short["bars_4h"] == 199 and short["skip_reason"] == "short_history"
    assert {frame for symbol, frame, _ in fake.klines if symbol == "HEALTHYUSDT"} == {"4h", "1d"}
    assert main.read_bytes() == before
    assert not (tmp_path / "assist-explore.db").exists()
    with closing(sqlite3.connect(scan.market_scan_db_path(main))) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='universe_membership'").fetchone()
    assert scan.latest_scan(main, max_age_ms=1000, now_ms=NOW_MS + 1001) is None


def test_budget_finishes_as_partial_and_keeps_completed_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVISE_ANALYZE_MTF", "false")
    fake = FakeMarket({"AAAUSDT": 800, "BBBUSDT": 800})
    fake.seconds_per_kline = 2
    main = tmp_path / "missing.db"
    result = fake.run(main, budget=2)
    assert result["status"] == "partial"
    assert [symbol for symbol, _, _ in fake.klines] == ["BBBUSDT"]
    assert not main.exists()
    latest = scan.latest_scan(main, max_age_ms=1000, now_ms=NOW_MS + 2000)
    assert latest is not None and latest["status"] == "partial"
    assert [row["symbol"] for row in latest["rows"]] == ["BBBUSDT"]


def test_incremental_refresh_and_newest_finished_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVISE_ANALYZE_MTF", "false")
    fake = FakeMarket({"AAAUSDT": 800})
    main = tmp_path / "ledger.db"
    first = fake.run(main)
    fake.now_ms += INTERVAL_MS["4h"]
    fake.klines.clear()
    second = fake.run(main)
    assert len(fake.klines) == 1 and 2 <= fake.klines[0][2] < 100
    latest = scan.latest_scan(main, max_age_ms=0, now_ms=fake.now_ms)
    assert latest is not None and latest["run_id"] == second["run_id"] != first["run_id"]
    assert (
        latest["rows"][0]["analysis_bar_open_ms"]
        == fake.now_ms // INTERVAL_MS["4h"] * INTERVAL_MS["4h"] - INTERVAL_MS["4h"]
    )


def test_cache_reader_does_not_create_files(tmp_path):
    main = tmp_path / "unknown" / "ledger.db"
    assert scan.latest_scan(main, max_age_ms=1000) is None
    assert not main.parent.exists()


def test_scan_flag_off_skips_job_side_effects(monkeypatch):
    monkeypatch.delenv("JARVISE_ASSIST_MARKET_SCAN", raising=False)
    monkeypatch.setattr(jobs, "_analytics_db_path", lambda: pytest.fail("disabled job accessed DB path"))
    assert jobs.ROUTES[("POST", "/jobs/assist-scan")] == "assist_scan"
    code, payload = jobs.run_assist_scan_job()
    assert code == 0 and payload["status"] == "disabled"


def test_stale_cached_candle_is_not_scored_in_a_new_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVISE_ANALYZE_MTF", "false")
    fake = FakeMarket({"AAAUSDT": 800})
    main = tmp_path / "ledger.db"
    fake.run(main)
    fake.now_ms += 2 * INTERVAL_MS["4h"]
    fake.delay_bars = 2
    fake.run(main)
    latest = scan.latest_scan(main, max_age_ms=0, now_ms=fake.now_ms)
    assert latest is not None
    row = latest["rows"][0]
    assert row["skip_reason"] == "stale_4h"
    assert row["confidence"] is None


def test_cache_refuses_ledger_alias(tmp_path):
    main = tmp_path / "ledger.db"
    main.write_bytes(b"ledger")
    scan.market_scan_db_path(main).hardlink_to(main)
    fake = FakeMarket({"AAAUSDT": 800})
    with pytest.raises(ValueError, match="aliases the main ledger"):
        fake.run(main)
    assert main.read_bytes() == b"ledger"


def test_enabled_job_uses_single_flight_and_configured_top_n(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "on")
    monkeypatch.setenv("JARVISE_ASSIST_SCAN_TOP_N", "400")
    monkeypatch.delenv("REDIS_URL", raising=False)
    path = tmp_path / "ledger.db"
    monkeypatch.setattr(jobs, "_analytics_db_path", lambda: path)

    def run(main_db, *, top_n, now_ms, budget_s):
        assert main_db == path
        assert top_n == 100
        assert now_ms > 0 and 200 <= budget_s <= jobs.JOB_TIMEOUTS_S["assist_scan"]
        return {"ok": True, "status": "complete"}

    monkeypatch.setattr(jobs, "run_market_scan", run)
    with jobs.single_flight("assist_scan"):
        code, payload = jobs.run_assist_scan_job()
        assert code == 3 and payload["reason"] == "assist_scan_running"
    assert jobs.run_assist_scan_job() == (0, {"ok": True, "status": "complete"})
