"""Quick 4h structure gate runs in shadow and stays inside the scan budget."""

from __future__ import annotations

import inspect
import sqlite3
import time
from pathlib import Path

import pytest

from jarvise_assist import market_scan, quick_scan
from jarvise_assist.quick_scan import (
    COHORT,
    SHADOW_BARS,
    SHADOW_BARS_1H,
    SHADOW_VERSION,
    _write_shadow,
    render_card,
    run_scan,
    shadow_diagnostics,
)
from jarvise_ingest.db import MARKET_TECHNICALS_SCHEMA, connect, open_db
from jarvise_review.settings_view import review_int
from jarvise_review.structure_gate import reachable_r_from_limit, shadow_structure_gate

H4 = 14_400_000
H1 = 3_600_000
NOW = 1_700_000_000_000


def _trend(n: int, start: float, step_ms: int, drift: float) -> list[list[float]]:
    rows = []
    price = start
    for i in range(n):
        open_ = price
        close = price + drift
        high = max(open_, close) + 0.4
        low = min(open_, close) - 0.4
        rows.append([float(NOW - (n - i) * step_ms), open_, high, low, close, 10.0])
        price = close
    return rows


def test_reachable_r_uses_tick_rounded_limit_and_records_both_flags() -> None:
    bars = _trend(40, 100.0, H4, 1.0)
    reach = reachable_r_from_limit(
        side="long",
        limit=130.0,
        stop=128.0,
        symbol_4h=bars,
        fallback_target=133.0,
    )
    assert reach is not None
    gate = shadow_structure_gate(
        side="long",
        limit=130.0,
        stop=128.0,
        tp2=133.0,
        symbol_4h=bars,
        btc_4h=bars,
        symbol_1h=_trend(40, 100.0, H1, 0.2),
    )
    assert gate["reachable_r"] is not None
    assert gate["pass_1r"] is (gate["reachable_r"] >= 1.0)
    assert gate["pass_1_5r"] is (gate["reachable_r"] >= 1.5)
    assert "adx_4h" in gate and "di_gap" in gate
    assert gate["btc_filter"] in {"aligned", "against", "unavailable", "n/a"}


def test_missing_4h_bars_are_unavailable() -> None:
    gate = shadow_structure_gate(
        side="long",
        limit=100.0,
        stop=98.0,
        tp2=104.0,
        symbol_4h=[],
        btc_4h=None,
    )
    assert gate["status"] == "unavailable"
    assert gate["unavailable"] is True


def test_shadow_batch_read_stays_inside_budget(tmp_path: Path) -> None:
    cache = connect(tmp_path / "main.db")
    cache.executescript(MARKET_TECHNICALS_SCHEMA)
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    for symbol in symbols:
        for row in _trend(80, 100.0, H4, 0.8):
            cache.execute(
                """
                INSERT INTO market_technicals(
                    symbol, timestamp, timeframe, open, high, low, close, volume,
                    atr_14, rsi_14, ema_20, ema_200
                ) VALUES (?, ?, '4h', ?, ?, ?, ?, ?, 1, 50, 100, 99)
                """,
                (symbol, int(row[0]), row[1], row[2], row[3], row[4], row[5]),
            )
        for row in _trend(80, 100.0, H1, 0.2):
            cache.execute(
                """
                INSERT INTO market_technicals(
                    symbol, timestamp, timeframe, open, high, low, close, volume,
                    atr_14, rsi_14, ema_20, ema_200
                ) VALUES (?, ?, '1h', ?, ?, ?, ?, ?, 1, 50, 100, 99)
                """,
                (symbol, int(row[0]), row[1], row[2], row[3], row[4], row[5]),
            )
    cache.commit()
    hits = [
        {
            "symbol": "ETHUSDT",
            "side": "long",
            "limit": "150",
            "stop": "147",
            "tp1": "153",
            "tp2": "156",
            "confidence": 0.8,
            "rsi14": "50",
            "qty": None,
        }
    ]
    started = time.monotonic()
    rows = shadow_diagnostics(cache, hits, NOW)
    elapsed = time.monotonic() - started
    cache.close()
    assert elapsed < 20
    assert rows[0]["version"] == SHADOW_VERSION
    assert rows[0]["reachable_r"] is not None
    text, markup = render_card(
        {
            "symbol": "ETHUSDT",
            "side": "long",
            "limit": "150",
            "stop": "147",
            "tp1": "153",
            "tp2": "156",
            "confidence": 0.8,
            "rsi14": "50",
            "qty": None,
        }
    )
    assert "การ์ดนี้ยังไม่ส่ง order" in text
    assert COHORT == "quick_scan_v1"
    assert markup["inline_keyboard"][0][0]["callback_data"] == "qk:ts:ETHUSDT"


def test_shadow_windows_match_reviewer_defaults() -> None:
    lookback = inspect.signature(reachable_r_from_limit).parameters["zone_lookback_4h"].default
    assert lookback == review_int(None, "REVIEWER_ZONE_LOOKBACK_4H")
    assert SHADOW_BARS == review_int(None, "REVIEWER_HISTORY_BARS_4H")
    assert SHADOW_BARS_1H == review_int(None, "REVIEWER_HISTORY_BARS_1H")


def test_reachable_r_sees_swing_older_than_24_bars() -> None:
    bars = [[float(i * H4), 100.0, 101.0, 99.0, 100.0, 1.0] for i in range(80)]
    bars[20] = [float(20 * H4), 100.0, 110.0, 99.0, 100.0, 1.0]
    reach = reachable_r_from_limit(side="long", limit=100.0, stop=98.0, symbol_4h=bars, atr_1h=0.0)
    assert reach == 5.0


def test_shadow_write_error_keeps_v1_rows(tmp_path: Path) -> None:
    cache = connect(tmp_path / "scan.db")
    cache.execute("CREATE TABLE quick_scan_hit (run_id INTEGER, symbol TEXT)")
    cache.execute("INSERT INTO quick_scan_hit VALUES (1, 'ETHUSDT')")
    row = shadow_structure_gate(side="long", limit=100.0, stop=98.0, tp2=104.0, symbol_4h=[], btc_4h=None)
    _write_shadow(cache, 1, [{"symbol": "ETHUSDT", "version": SHADOW_VERSION, **row}])
    cache.commit()
    rows = cache.execute("SELECT symbol FROM quick_scan_hit").fetchall()
    cache.close()
    assert [row[0] for row in rows] == ["ETHUSDT"]


def _insert_bars(
    conn: sqlite3.Connection,
    symbol: str,
    rows: list[list[float]],
    timeframe: str,
) -> None:
    for row in rows:
        conn.execute(
            """
            INSERT INTO market_technicals(
                symbol, timestamp, timeframe, open, high, low, close, volume,
                atr_14, rsi_14, ema_20, ema_200
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 50, 100, 99)
            """,
            (symbol, int(row[0]), timeframe, row[1], row[2], row[3], row[4], row[5]),
        )


def _swing_high_bars() -> list[list[float]]:
    rows = [[float(i * H4), 100.0, 101.0, 99.0, 100.0, 1.0] for i in range(40)]
    rows[20] = [float(20 * H4), 100.0, 103.0, 99.0, 100.0, 1.0]
    return rows


def test_missing_atr_does_not_pass_the_boundary_fixture() -> None:
    bars = _swing_high_bars()
    reach = reachable_r_from_limit(
        side="long",
        limit=100.0,
        stop=98.0,
        symbol_4h=bars,
        atr_1h=None,
        fallback_target=104.0,
    )
    assert reach is None
    gate = shadow_structure_gate(
        side="long",
        limit=100.0,
        stop=98.0,
        tp2=104.0,
        symbol_4h=bars,
        btc_4h=_trend(40, 100.0, H4, 1.0),
        symbol_1h=None,
    )
    assert gate["unavailable"] is True
    assert gate["pass_1_5r"] is False
    assert gate["pass_1r"] is False
    assert gate["would_drop"] is False


def test_missing_btc_1h_and_gapped_bars_are_unavailable() -> None:
    bars = _trend(40, 100.0, H4, 1.0)
    hour = _trend(40, 100.0, H1, 0.2)
    missing_btc = shadow_structure_gate(
        side="long", limit=130.0, stop=128.0, tp2=133.0, symbol_4h=bars, btc_4h=None, symbol_1h=hour
    )
    missing_atr = shadow_structure_gate(
        side="long", limit=130.0, stop=128.0, tp2=133.0, symbol_4h=bars, btc_4h=bars, symbol_1h=None
    )
    for gate in (missing_btc, missing_atr):
        assert gate["status"] == "unavailable"
        assert gate["unavailable"] is True
        assert gate["pass_1r"] is False
        assert gate["pass_1_5r"] is False
        assert gate["would_drop"] is False


def test_gapped_and_stale_shadow_series_are_unavailable(tmp_path: Path) -> None:
    main = connect(tmp_path / "main.db")
    main.executescript(MARKET_TECHNICALS_SCHEMA)
    bars = _trend(40, 100.0, H4, 1.0)
    gapped = list(bars)
    del gapped[10]
    stale = [[row[0] - 3 * H4, row[1], row[2], row[3], row[4], row[5]] for row in bars]
    hour = _trend(40, 100.0, H1, 0.2)
    _insert_bars(main, "ETHUSDT", gapped, "4h")
    _insert_bars(main, "ETHUSDT", hour, "1h")
    _insert_bars(main, "BTCUSDT", bars, "4h")
    main.commit()
    hit = {
        "symbol": "ETHUSDT",
        "side": "long",
        "limit": "130",
        "stop": "128",
        "tp2": "133",
        "source_4h_ms": int(NOW - H4),
    }
    gap_row = shadow_diagnostics(main, [hit], NOW)[0]
    main.execute("DELETE FROM market_technicals WHERE symbol='ETHUSDT' AND timeframe='4h'")
    _insert_bars(main, "ETHUSDT", stale, "4h")
    main.commit()
    stale_row = shadow_diagnostics(main, [hit], NOW)[0]
    main.close()
    for row in (gap_row, stale_row):
        assert row["status"] == "unavailable"
        assert row["unavailable"] is True
        assert row["pass_1_5r"] is False
        assert row["would_drop"] is False


def test_market_only_shadow_reads_scan_cache_not_stale_main(tmp_path: Path) -> None:
    main = connect(tmp_path / "main.db")
    cache = connect(tmp_path / "assist-scan.db")
    main.executescript(MARKET_TECHNICALS_SCHEMA)
    cache.executescript(MARKET_TECHNICALS_SCHEMA)
    source = int(NOW - H4)
    scan_4h = _trend(300, 100.0, H4, 0.4)
    stale_main = _trend(300, 40.0, H4, -0.2)
    stale_main = [[row[0] - 3 * H4, row[1], row[2], row[3], row[4], row[5]] for row in stale_main]
    _insert_bars(cache, "AAAUSDT", scan_4h, "4h")
    _insert_bars(cache, "AAAUSDT", _trend(200, 100.0, H1, 0.1), "1h")
    _insert_bars(main, "AAAUSDT", stale_main, "4h")
    _insert_bars(main, "AAAUSDT", _trend(200, 40.0, H1, -0.1), "1h")
    _insert_bars(main, "BTCUSDT", _trend(300, 200.0, H4, 0.5), "4h")
    main.commit()
    cache.commit()
    seen: list[str] = []
    cache.set_trace_callback(seen.append)
    hits = [
        {
            "symbol": "AAAUSDT",
            "side": "long",
            "limit": "150",
            "stop": "147",
            "tp2": "156",
            "source_4h_ms": source,
        }
    ]
    rows = shadow_diagnostics(main, hits, NOW, cache_conn=cache)
    cache.set_trace_callback(None)
    main_only = shadow_diagnostics(main, hits, NOW)[0]
    expected = shadow_structure_gate(
        side="long",
        limit=150.0,
        stop=147.0,
        tp2=156.0,
        symbol_4h=scan_4h,
        btc_4h=_trend(300, 200.0, H4, 0.5),
        symbol_1h=_trend(200, 100.0, H1, 0.1),
    )
    main.close()
    cache.close()
    assert rows[0]["status"] == "ok"
    assert rows[0]["reachable_r"] == expected["reachable_r"]
    assert main_only["status"] == "unavailable"
    history = [sql for sql in seen if "market_technicals" in sql.lower() and "AAAUSDT" in sql]
    assert history
    assert all("limit" in sql.lower() for sql in history)


def _deny_shadow_create(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = quick_scan.connect

    def wrapped(path: Path) -> sqlite3.Connection:
        conn = real_connect(path)

        def authorizer(
            action: int, arg1: str | None, arg2: str | None, dbname: str | None, trigger: str | None
        ) -> int:
            del arg2, dbname, trigger
            if action == sqlite3.SQLITE_CREATE_TABLE and arg1 == "quick_scan_shadow":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorizer)
        return conn

    monkeypatch.setattr(quick_scan, "connect", wrapped)


def test_shadow_schema_denial_keeps_warm_and_cold_v1_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.test_assist_market_trend import NOW as SCAN_NOW
    from tests.test_assist_market_trend import _cache
    from tests.test_assist_quick_coin_picker import _seed_analysis
    from tests.test_assist_quick_scan import _Futures, _Public

    monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "on")
    monkeypatch.setenv("JARVISE_QUICK_SCAN", "on")
    conn = open_db(tmp_path / "jarvise.db")
    try:
        _cache(
            tmp_path, [("AAAUSDT", 0.9, 10_000_000, "long", None), ("BTCUSDT", 0.8, 9_000_000, "long", None)]
        )
        _seed_analysis(conn, "BTCUSDT", action="long", now_ms=SCAN_NOW)
        public = _Public()
        fake = _Futures()
        baseline = run_scan(conn, futures=fake, now_ms=SCAN_NOW, get=public)
        assert baseline is not None and baseline["status"] == "complete"
        warm_hits = [(hit["symbol"], hit["limit"], hit["stop"], hit["tp2"]) for hit in baseline["hits"]]

        _deny_shadow_create(monkeypatch)
        with caplog.at_level("WARNING"):
            warm = run_scan(conn, futures=None, now_ms=SCAN_NOW + 60_000, get=_Public())
        assert warm is not None and warm["status"] == "complete"
        assert [(hit["symbol"], hit["limit"], hit["stop"], hit["tp2"]) for hit in warm["hits"]] == warm_hits
        assert any("shadow" in record.message for record in caplog.records)
        assert all(len(record.message) < 200 for record in caplog.records if "shadow" in record.message)

        cold_dir = tmp_path / "cold"
        cold_dir.mkdir()
        cold = open_db(cold_dir / "jarvise.db")
        try:
            _cache(
                cold_dir,
                [("AAAUSDT", 0.9, 10_000_000, "long", None), ("BTCUSDT", 0.8, 9_000_000, "long", None)],
            )
            _seed_analysis(cold, "BTCUSDT", action="long", now_ms=SCAN_NOW)
            fresh = run_scan(cold, futures=_Futures(), now_ms=SCAN_NOW, get=_Public())
        finally:
            cold.close()
        assert fresh is not None and fresh["status"] == "complete"
        assert [(hit["symbol"], hit["limit"], hit["stop"], hit["tp2"]) for hit in fresh["hits"]] == warm_hits
        cache = sqlite3.connect(market_scan.market_scan_db_path(cold_dir / "jarvise.db"))
        try:
            status = cache.execute(
                "SELECT status FROM quick_scan_run ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
            hits = cache.execute("SELECT COUNT(*) FROM quick_scan_hit").fetchone()
        finally:
            cache.close()
        assert status == ("complete",)
        assert hits is not None and hits[0] == len(warm_hits)
    finally:
        conn.close()


def test_shadow_sql_does_not_fetch_network() -> None:
    source = Path(__file__).resolve().parents[1] / "src" / "jarvise_assist" / "quick_scan.py"
    text = source.read_text(encoding="utf-8")
    start = text.index("def shadow_diagnostics")
    end = text.index("def _cached")
    body = text[start:end]
    assert "httpx" not in body
    assert "/fapi/" not in body
    assert "BTCUSDT" in body
