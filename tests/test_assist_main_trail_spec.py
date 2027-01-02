"""Main exit spec: backup TP, BE at +0.5R, 1h swing trail, no partials."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures, _ms_bangkok, _seed_analysis, _seed_candle
from tests.test_assist_quick_execute_a1 import RecordingTrade, _seed_settings

from jarvise_assist.execute import MOVE_STOP_TTL_MS, run_entry_sequence
from jarvise_assist.futures import FuturesPosition
from jarvise_assist.main_backup_tp import backup_tp_price, nearest_unbroken_opposite_swing
from jarvise_assist.store import claim_exec_intent, insert_exec_intent, upsert_watch_position
from jarvise_assist.trail_advice import current_trail_advice
from jarvise_assist.watch import run_assist_watch
from jarvise_ingest.db import open_db, upsert_market_technicals

TICK = Decimal("0.01")
FOUR_H = 14_400_000
ONE_H = 3_600_000


def _bar(
    ts: int, *, high: float, low: float, close: float | None = None, atr: float | None = 1.0
) -> dict[str, Any]:
    mid = close if close is not None else (high + low) / 2
    row: dict[str, Any] = {
        "timestamp": ts,
        "open": mid,
        "high": high,
        "low": low,
        "close": mid,
    }
    if atr is not None:
        row["atr_14"] = atr
    return row


def _swing_high_series(*, broken: bool) -> list[dict[str, Any]]:
    """Confirmed 4h swing highs at 110 (later broken or not) and 108."""
    start = 1_700_000_000_000
    # Swing high 110 at index 2; later swing high 108. A non-pivot wick can break 110.
    highs = [101, 102, 110, 104, 103, 105, 103, 108, 106, 105, 104]
    if broken:
        highs[4] = 111
    rows = []
    for i, high in enumerate(highs):
        rows.append(_bar(start + i * FOUR_H, high=high, low=high - 4, close=high - 1, atr=None))
    return rows


def _swing_low_series(*, broken: bool) -> list[dict[str, Any]]:
    start = 1_700_000_000_000
    lows = [99, 98, 90, 96, 97, 95, 97, 92, 94, 95, 96]
    if broken:
        lows[4] = 89
    rows = []
    for i, low in enumerate(lows):
        rows.append(_bar(start + i * FOUR_H, high=low + 4, low=low, close=low + 1, atr=None))
    return rows


def test_backup_tp_long_uses_nearest_unbroken_4h_swing_high() -> None:
    candles = _swing_high_series(broken=True)
    swing = nearest_unbroken_opposite_swing(side="long", entry=Decimal("100"), candles_4h=candles)
    assert swing == Decimal("108")
    tp = backup_tp_price(
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        candles_4h=candles,
        tick=TICK,
    )
    assert tp == Decimal("108")


def test_backup_tp_short_uses_nearest_unbroken_4h_swing_low() -> None:
    candles = _swing_low_series(broken=True)
    swing = nearest_unbroken_opposite_swing(side="short", entry=Decimal("100"), candles_4h=candles)
    assert swing == Decimal("92")
    tp = backup_tp_price(
        side="short",
        entry=Decimal("100"),
        stop=Decimal("101"),
        candles_4h=candles,
        tick=TICK,
    )
    assert tp == Decimal("92")


def test_backup_tp_falls_back_to_4r_when_no_unbroken_swing() -> None:
    long_tp = backup_tp_price(
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        candles_4h=[],
        tick=TICK,
    )
    short_tp = backup_tp_price(
        side="short",
        entry=Decimal("100"),
        stop=Decimal("101"),
        candles_4h=[],
        tick=TICK,
    )
    assert long_tp == Decimal("104")
    assert short_tp == Decimal("96")


def _trail_1h_long(*, swing_low: float = 101.0, atr: float = 2.0) -> tuple[list[dict[str, Any]], int, int]:
    start = 1_700_000_000_000
    # 20 bars so ATR can exist; swing low at index 15, confirmed by 16 and 17.
    rows: list[dict[str, Any]] = []
    for i in range(20):
        low = 103.0
        high = 106.0
        if i == 15:
            low = swing_low
        if i in {13, 14, 16, 17}:
            low = swing_low + 1.5
        rows.append(_bar(start + i * ONE_H, high=high, low=low, close=104.0, atr=atr))
    entry_ms = start + 10 * ONE_H
    now_ms = start + 20 * ONE_H
    return rows, entry_ms, now_ms


def test_trail_uses_confirmed_1h_swing_minus_quarter_atr_and_never_loosens() -> None:
    candles, entry_ms, now_ms = _trail_1h_long(swing_low=101.0, atr=2.0)
    # SL already at entry so trail may start. 101 - 0.25*2 = 100.5
    out = current_trail_advice(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("97"),
        candles_1h=candles,
        entry_time_ms=entry_ms,
        now_ms=now_ms,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("100.20"),
    )
    assert out == (Decimal("100.50"), "trail")
    looser = current_trail_advice(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("97"),
        candles_1h=candles,
        entry_time_ms=entry_ms,
        now_ms=now_ms,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("100.80"),
    )
    # Candidate stays 100.50; callers refuse a loosen versus the resting 100.80.
    assert looser == (Decimal("100.50"), "trail")
    assert looser[0] < Decimal("100.80")


def test_trail_short_uses_swing_high_plus_quarter_atr() -> None:
    start = 1_700_000_000_000
    rows: list[dict[str, Any]] = []
    for i in range(20):
        high = 97.0
        low = 94.0
        if i == 15:
            high = 99.0
        if i in {13, 14, 16, 17}:
            high = 97.5
        rows.append(_bar(start + i * ONE_H, high=high, low=low, close=96.0, atr=2.0))
    out = current_trail_advice(
        side="short",
        entry=Decimal("100"),
        initial_stop=Decimal("103"),
        candles_1h=rows,
        entry_time_ms=start + 10 * ONE_H,
        now_ms=start + 20 * ONE_H,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("99.80"),
    )
    # 99 + 0.25*2 = 99.5
    assert out == (Decimal("99.50"), "trail")


def test_trail_waits_until_stop_is_at_entry() -> None:
    candles, entry_ms, now_ms = _trail_1h_long()
    # Price ran, but resting stop is still the initial stop: BE first, not swing trail.
    out = current_trail_advice(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("97"),
        candles_1h=candles,
        entry_time_ms=entry_ms,
        now_ms=now_ms,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("97"),
    )
    assert out is not None
    assert out[1] == "breakeven"


def test_missing_1h_bars_skip_trail_without_crash() -> None:
    out = current_trail_advice(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("97"),
        candles_1h=[],
        entry_time_ms=1_700_000_000_000,
        now_ms=1_700_000_000_000 + 5 * ONE_H,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("100.20"),
    )
    assert out is None


def _seed_4h(conn: Any, symbol: str, rows: list[dict[str, Any]]) -> None:
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": symbol,
                "timestamp": row["timestamp"],
                "timeframe": "4h",
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "volume": 1.0,
            }
            for row in rows
        ],
    )


def test_main_entry_places_full_qty_backup_tp_and_keeps_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "main-tp.db")
    _seed_settings(conn)
    candles = _swing_high_series(broken=True)
    now = candles[-1]["timestamp"] + FOUR_H
    monkeypatch.setattr("jarvise_assist.execute.now_ms", lambda: now)
    monkeypatch.setattr("jarvise_assist.main_backup_tp.load_closed_4h", lambda *_a, **_k: candles)
    _seed_4h(conn, "BTCUSDT", candles)
    preview = {
        "qty": "0.1",
        "entry": "100",
        "stop": "99",
        "target": "102",
        "leverage": 3,
        "loss_at_stop": "0.1",
    }
    iid = insert_exec_intent(
        conn,
        kind="entry",
        symbol="BTCUSDT",
        side="long",
        preview=preview,
        created_at_ms=now,
        expires_at_ms=now + 120_000,
    )
    claim_exec_intent(conn, iid)
    trade = RecordingTrade(mark=Decimal("100"), fill_qty=Decimal("0.1"), fill_avg=Decimal("100"))
    result = run_entry_sequence(conn, iid, trade=trade, sleep=lambda _s: None)
    stops = [c for c in trade.calls if c[0] == "place_algo_stop" and c[1]["order_type"] == "STOP_MARKET"]
    tps = [c for c in trade.calls if c[0] == "place_algo_stop" and c[1]["order_type"] == "TAKE_PROFIT_MARKET"]
    assert stops
    assert stops[0][1]["qty"] == Decimal("0.1")
    assert len(tps) == 1
    assert tps[0][1]["qty"] == Decimal("0.1")
    assert tps[0][1]["trigger"] == Decimal("108")
    assert "TP สำรอง" in str(result)
    conn.close()


def test_quick_still_places_its_own_tp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "testnet")
    conn = open_db(tmp_path / "quick-tp.db")
    _seed_settings(conn)
    ts = 1_700_000_100_000
    preview = {
        "origin": "quick",
        "qty": "0.1",
        "entry": "100",
        "stop": "99",
        "target": "102",
        "t1": "101",
        "leverage": 3,
        "loss_at_stop": "0.1",
        "cfg": {"quick_tp1_close_pct": "50", "quick_tp1_r": "1"},
    }
    iid = insert_exec_intent(
        conn,
        kind="entry",
        symbol="BTCUSDT",
        side="long",
        preview=preview,
        created_at_ms=ts,
        expires_at_ms=ts + 30_000,
    )
    claim_exec_intent(conn, iid)
    trade = RecordingTrade(mark=Decimal("100"), fill_qty=Decimal("0.1"), fill_avg=Decimal("100"))
    run_entry_sequence(conn, iid, trade=trade, origin="quick", sleep=lambda _s: None)
    tps = [c for c in trade.calls if c[0] == "place_algo_stop" and c[1]["order_type"] == "TAKE_PROFIT_MARKET"]
    assert tps
    assert tps[0][1]["qty"] < Decimal("0.1")
    conn.close()


def test_main_backup_tp_is_full_qty_not_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "main-full-tp.db")
    _seed_settings(conn)
    candles = _swing_high_series(broken=True)
    now = candles[-1]["timestamp"] + FOUR_H
    monkeypatch.setattr("jarvise_assist.execute.now_ms", lambda: now)
    monkeypatch.setattr("jarvise_assist.main_backup_tp.load_closed_4h", lambda *_a, **_k: candles)
    preview = {
        "qty": "0.1",
        "entry": "100",
        "stop": "99",
        "target": "102",
        "leverage": 3,
        "loss_at_stop": "0.1",
    }
    iid = insert_exec_intent(
        conn,
        kind="entry",
        symbol="BTCUSDT",
        side="long",
        preview=preview,
        created_at_ms=now,
        expires_at_ms=now + 120_000,
    )
    claim_exec_intent(conn, iid)
    trade = RecordingTrade(mark=Decimal("100"), fill_qty=Decimal("0.1"), fill_avg=Decimal("100"))
    run_entry_sequence(conn, iid, trade=trade, sleep=lambda _s: None)
    tps = [c for c in trade.calls if c[0] == "place_algo_stop" and c[1]["order_type"] == "TAKE_PROFIT_MARKET"]
    assert len(tps) == 1
    assert tps[0][1]["qty"] == Decimal("0.1")
    conn.close()


def test_watch_with_backup_tp_still_advises_breakeven_at_half_r(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "watch-tp.db")
    day = _ms_bangkok(2026, 10, 27, 14, 0)
    entry_ts = day - 2 * ONE_H
    _seed_candle(
        conn,
        symbol="BTCUSDT",
        ts=entry_ts,
        open_=100,
        high=106,
        low=99,
        close=105,
        atr=6.67,
        timeframe="1h",
    )
    upsert_watch_position(
        conn,
        {
            "symbol": "BTCUSDT",
            "position_side": "BOTH",
            "side": "long",
            "entry": 100.0,
            "qty": 0.1,
            "in_universe": 1,
            "signal_id": None,
            "initial_stop": 90.0,
            "initial_stop_source": "signal",
            "entry_time_ms": entry_ts,
            "no_stop_latched": 0,
            "last_seen_ms": entry_ts,
            "closed_at_ms": None,
        },
    )
    pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("105"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "90",
            },
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "TAKE_PROFIT_MARKET",
                "reduceOnly": True,
                "stopPrice": "108",
            },
        ],
        marks={"BTCUSDT": Decimal("105")},
    )
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert any("→" in text and "stop" in text for text in sent)
    conn.close()


def test_open_at_deploy_position_is_not_given_a_new_tp(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "deploy.db")
    day = _ms_bangkok(2026, 10, 27, 14, 0)
    entry_ts = day - 2 * ONE_H
    upsert_watch_position(
        conn,
        {
            "symbol": "BTCUSDT",
            "position_side": "BOTH",
            "side": "long",
            "entry": 100.0,
            "qty": 0.1,
            "in_universe": 1,
            "signal_id": None,
            "initial_stop": 90.0,
            "initial_stop_source": "signal",
            "entry_time_ms": entry_ts,
            "no_stop_latched": 0,
            "last_seen_ms": entry_ts,
            "closed_at_ms": None,
        },
    )
    orders = [
        {
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_MARKET",
            "reduceOnly": True,
            "stopPrice": "90",
        }
    ]
    pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("101"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=orders,
        marks={"BTCUSDT": Decimal("101")},
    )
    before = [dict(o) for o in fake.orders]
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    assert fake.orders == before
    assert not any(str(o.get("type")) == "TAKE_PROFIT_MARKET" for o in fake.orders)
    conn.close()


def test_flat_4h_exit_advice_still_covers_main() -> None:
    from jarvise_assist.messages import format_exit_advice

    text = format_exit_advice(symbol="BTCUSDT", side="long", reason="flat", approx_r=Decimal("0.4"))
    assert "สัญญาณ 4h เป็น FLAT" in text
    assert "ออกตอนนี้" in text


def test_expired_move_stop_card_is_resent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "resend.db")
    day = _ms_bangkok(2026, 10, 27, 14, 0)
    entry_ts = day - 2 * ONE_H
    _seed_candle(
        conn,
        symbol="BTCUSDT",
        ts=entry_ts,
        open_=100,
        high=106,
        low=99,
        close=105,
        atr=6.67,
        timeframe="1h",
    )
    _seed_analysis(conn, symbol="BTCUSDT", action="long", confidence=0.8, invalidation=90.0, ts=entry_ts)
    upsert_watch_position(
        conn,
        {
            "symbol": "BTCUSDT",
            "position_side": "BOTH",
            "side": "long",
            "entry": 100.0,
            "qty": 0.1,
            "in_universe": 1,
            "signal_id": None,
            "initial_stop": 90.0,
            "initial_stop_source": "signal",
            "entry_time_ms": entry_ts,
            "no_stop_latched": 0,
            "last_seen_ms": entry_ts,
            "closed_at_ms": None,
        },
    )
    pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("105"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "90",
            }
        ],
        marks={"BTCUSDT": Decimal("105")},
    )
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    first = len(sent)
    run_assist_watch(
        conn,
        futures=fake,
        now_ms_value=day + MOVE_STOP_TTL_MS + 1,
        send=lambda t: sent.append(t) or True,
    )
    assert len(sent) > first
    conn.close()
