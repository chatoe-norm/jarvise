"""Quick 4h structure gate runs in shadow and stays inside the scan budget."""

from __future__ import annotations

import inspect
import time
from pathlib import Path

from jarvise_assist.quick_scan import (
    COHORT,
    SHADOW_BARS,
    SHADOW_BARS_1H,
    SHADOW_VERSION,
    _write_shadow,
    render_card,
    shadow_diagnostics,
)
from jarvise_ingest.db import MARKET_TECHNICALS_SCHEMA, connect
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
    reach = reachable_r_from_limit(side="long", limit=100.0, stop=98.0, symbol_4h=bars)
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


def test_shadow_sql_does_not_fetch_network() -> None:
    source = Path(__file__).resolve().parents[1] / "src" / "jarvise_assist" / "quick_scan.py"
    text = source.read_text(encoding="utf-8")
    start = text.index("def shadow_diagnostics")
    end = text.index("def _cached")
    body = text[start:end]
    assert "httpx" not in body
    assert "/fapi/" not in body
    assert "BTCUSDT" in body
