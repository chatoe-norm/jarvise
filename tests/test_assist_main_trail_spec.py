"""Main exit spec: backup TP, BE at +0.5R, 1h swing trail, no partials."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures, _ms_bangkok, _seed_analysis, _seed_candle
from tests.test_assist_quick_execute_a1 import RecordingTrade, _seed_settings

from jarvise_assist.execute import MOVE_STOP_TTL_MS, run_entry_sequence
from jarvise_assist.futures import FuturesPosition
from jarvise_assist.main_backup_tp import backup_tp_price, with_main_backup_tp
from jarvise_assist.messages import format_signal_message
from jarvise_assist.sizing import size_signal
from jarvise_assist.store import claim_exec_intent, insert_exec_intent, upsert_watch_position
from jarvise_assist.trail_advice import MAIN_TRAIL_SPEC_MS, current_trail_advice
from jarvise_assist.watch import MOVE_STOP_REFRESH_MS, run_assist_watch
from jarvise_ingest.db import open_db, upsert_market_technicals

TICK = Decimal("0.01")
FOUR_H = 14_400_000
ONE_H = 3_600_000
FIVE_MIN = 300_000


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


def test_backup_tp_long_is_exactly_4r_even_with_near_4h_swing() -> None:
    candles = _swing_high_series(broken=True)
    assert any(row["high"] == 108 for row in candles)
    tp = backup_tp_price(
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        tick=TICK,
    )
    assert tp == Decimal("104")
    assert tp != Decimal("108")


def test_backup_tp_short_is_exactly_4r_even_with_near_4h_swing() -> None:
    candles = _swing_low_series(broken=True)
    assert any(row["low"] == 92 for row in candles)
    tp = backup_tp_price(
        side="short",
        entry=Decimal("100"),
        stop=Decimal("101"),
        tick=TICK,
    )
    assert tp == Decimal("96")
    assert tp != Decimal("92")


def test_backup_tp_is_4r_when_no_swing_is_needed() -> None:
    long_tp = backup_tp_price(
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        tick=TICK,
    )
    short_tp = backup_tp_price(
        side="short",
        entry=Decimal("100"),
        stop=Decimal("101"),
        tick=TICK,
    )
    assert long_tp == Decimal("104")
    assert short_tp == Decimal("96")


def _trail_1h_long(*, swing_low: float = 101.0, atr: float = 2.0) -> tuple[list[dict[str, Any]], int, int]:
    start = NEW_ENTRY_MS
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
    start = NEW_ENTRY_MS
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
        entry_time_ms=NEW_ENTRY_MS,
        now_ms=NEW_ENTRY_MS + 5 * ONE_H,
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
    assert tps[0][1]["trigger"] == Decimal("104")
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
    assert len(sent) == first
    run_assist_watch(
        conn,
        futures=fake,
        now_ms_value=day + MOVE_STOP_REFRESH_MS,
        send=lambda t: sent.append(t) or True,
    )
    assert len(sent) > first
    conn.close()


# --- Review fixes for PR #598 -------------------------------------------------

NEW_ENTRY_MS = MAIN_TRAIL_SPEC_MS + ONE_H
LEGACY_ENTRY_MS = MAIN_TRAIL_SPEC_MS - ONE_H


def _watch_long(
    conn: Any,
    *,
    entry_ts: int,
    mark: str,
    stop: str,
    high: float,
    low: float = 99.0,
) -> tuple[Any, list[dict[str, Any]]]:
    from jarvise_assist.futures import FuturesPosition

    _seed_candle(
        conn,
        symbol="BTCUSDT",
        ts=entry_ts,
        open_=100,
        high=high,
        low=low,
        close=high - 1,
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
        mark_price=Decimal(mark),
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
                "stopPrice": stop,
            }
        ],
        marks={"BTCUSDT": Decimal(mark)},
    )
    sent: list[dict[str, Any]] = []

    def capture(text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        sent.append({"text": text, "reply_markup": reply_markup})
        return True

    return fake, sent, capture  # type: ignore[return-value]


def _watch_short(
    conn: Any,
    *,
    entry_ts: int,
    mark: str,
    stop: str,
    low: float,
    high: float = 101.0,
) -> tuple[Any, list[dict[str, Any]]]:
    _seed_candle(
        conn,
        symbol="BTCUSDT",
        ts=entry_ts,
        open_=100,
        high=high,
        low=low,
        close=low + 1,
        atr=6.67,
        timeframe="1h",
    )
    upsert_watch_position(
        conn,
        {
            "symbol": "BTCUSDT",
            "position_side": "BOTH",
            "side": "short",
            "entry": 100.0,
            "qty": 0.1,
            "in_universe": 1,
            "signal_id": None,
            "initial_stop": 110.0,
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
        position_amt=Decimal("-0.1"),
        entry_price=Decimal("100"),
        mark_price=Decimal(mark),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "BTCUSDT",
                "side": "BUY",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": stop,
            }
        ],
        marks={"BTCUSDT": Decimal(mark)},
    )
    sent: list[dict[str, Any]] = []

    def capture(text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        sent.append({"text": text, "reply_markup": reply_markup})
        return True

    return fake, sent, capture  # type: ignore[return-value]


def _set_watch_mark(fake: Any, mark: str) -> None:
    price = Decimal(mark)
    fake.marks["BTCUSDT"] = price
    fake.positions[0] = replace(fake.positions[0], mark_price=price)


def _move_stop_card_count(conn: Any) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM assist_exec_intent WHERE kind='move_stop'").fetchone()[0])


def _has_move_stop_button(sent: list[dict[str, Any]]) -> bool:
    return any(row["reply_markup"] and "ms:" in str(row["reply_markup"]) for row in sent)


def test_plus_2r_alone_gives_no_exit_advice_flat_still_does(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "no-2r.db")
    day = NEW_ENTRY_MS + 4 * ONE_H
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="120", stop="90", high=121)
    _seed_analysis(conn, symbol="BTCUSDT", action="long", confidence=0.8, invalidation=90.0, ts=day - 60_000)
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    texts = [row["text"] for row in sent]
    assert not any("ราคาถึงเป้า 2R" in text for text in texts)
    conn.close()

    conn = open_db(tmp_path / "flat-still.db")
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    _seed_analysis(conn, symbol="BTCUSDT", action="flat", confidence=0.9, invalidation=None, ts=day - 60_000)
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    assert any("FLAT" in row["text"] and "ออกตอนนี้" in row["text"] for row in sent)
    conn.close()

    conn = open_db(tmp_path / "opposite-still.db")
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    _seed_analysis(
        conn, symbol="BTCUSDT", action="short", confidence=0.9, invalidation=110.0, ts=day - 60_000
    )
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    assert any("กลับด้าน" in row["text"] and "ออกตอนนี้" in row["text"] for row in sent)
    conn.close()


def test_legacy_open_position_keeps_old_trail_new_entry_uses_swing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.menu import render_open_positions_message
    from jarvise_assist.trail_advice import current_trail_advice as trail_fn

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    # +1.1R wick: legacy trail = best_high - 1R = 101; new policy offers BE 100.20 first.
    candles = [
        {
            "timestamp": LEGACY_ENTRY_MS,
            "open": 100.0,
            "high": 111.0,
            "low": 99.0,
            "close": 110.0,
        }
    ]
    legacy = trail_fn(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("90"),
        candles_1h=candles,
        entry_time_ms=LEGACY_ENTRY_MS,
        now_ms=LEGACY_ENTRY_MS + 2 * ONE_H,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("90"),
    )
    fresh = trail_fn(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("90"),
        candles_1h=[{**candles[0], "timestamp": NEW_ENTRY_MS}],
        entry_time_ms=NEW_ENTRY_MS,
        now_ms=NEW_ENTRY_MS + 2 * ONE_H,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("90"),
    )
    assert legacy is not None and legacy[0] == Decimal("101")
    assert fresh == (Decimal("100.20"), "breakeven")
    assert LEGACY_ENTRY_MS < MAIN_TRAIL_SPEC_MS <= NEW_ENTRY_MS

    conn = open_db(tmp_path / "legacy-watch.db")
    fake, sent, capture = _watch_long(conn, entry_ts=LEGACY_ENTRY_MS, mark="111", stop="90", high=111)
    run_assist_watch(conn, futures=fake, now_ms_value=LEGACY_ENTRY_MS + 2 * ONE_H, send=capture)
    assert any("101" in row["text"] for row in sent)
    menu = render_open_positions_message(conn, futures=fake, now_ms=LEGACY_ENTRY_MS + 2 * ONE_H)
    menu_text = menu[0] if isinstance(menu, tuple) else str(menu)
    assert "101" in menu_text
    tap_legacy = trail_fn(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("90"),
        candles_1h=candles,
        entry_time_ms=LEGACY_ENTRY_MS,
        now_ms=LEGACY_ENTRY_MS + 2 * ONE_H,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("90"),
    )
    assert tap_legacy is not None and tap_legacy[0] == Decimal("101")
    conn.close()

    conn = open_db(tmp_path / "new-watch.db")
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="111", stop="90", high=111)
    run_assist_watch(conn, futures=fake, now_ms_value=NEW_ENTRY_MS + 2 * ONE_H, send=capture)
    joined = "\n".join(row["text"] for row in sent)
    assert "100.20" in joined or "100.2" in joined
    assert "→ 101" not in joined
    menu = render_open_positions_message(conn, futures=fake, now_ms=NEW_ENTRY_MS + 2 * ONE_H)
    menu_text = menu[0] if isinstance(menu, tuple) else str(menu)
    assert "100.20" in menu_text or "100.2" in menu_text
    tap_fresh = trail_fn(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("90"),
        candles_1h=[{**candles[0], "timestamp": NEW_ENTRY_MS}],
        entry_time_ms=NEW_ENTRY_MS,
        now_ms=NEW_ENTRY_MS + 2 * ONE_H,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("90"),
    )
    assert tap_fresh == (Decimal("100.20"), "breakeven")
    conn.close()


def test_late_ms_tap_then_next_poll_reoffers_button(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_assist.execute import handle_exec_callback
    from jarvise_assist.store import get_exec_intent

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "late-ms.db")
    day = NEW_ENTRY_MS + 4 * ONE_H
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    first_buttons = [
        row["reply_markup"] for row in sent if row["reply_markup"] and "ms:" in str(row["reply_markup"])
    ]
    assert first_buttons
    intent_id = conn.execute(
        "SELECT id FROM assist_exec_intent WHERE kind='move_stop' ORDER BY created_at_ms DESC LIMIT 1"
    ).fetchone()[0]
    handle_exec_callback(
        conn,
        f"ms:{intent_id}",
        send=lambda *_a, **_k: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        now_ms_value=day + MOVE_STOP_TTL_MS + 1,
        message={"message_id": 1},
    )
    row = get_exec_intent(conn, str(intent_id))
    assert row is not None and row["status"] == "expired"
    sent.clear()
    run_assist_watch(
        conn,
        futures=fake,
        now_ms_value=day + MOVE_STOP_TTL_MS + 2,
        send=capture,
    )
    assert _has_move_stop_button(sent)
    assert _move_stop_card_count(conn) == 2
    sent.clear()
    run_assist_watch(
        conn,
        futures=fake,
        now_ms_value=day + MOVE_STOP_TTL_MS + FIVE_MIN,
        send=capture,
    )
    assert not _has_move_stop_button(sent)
    assert _move_stop_card_count(conn) == 2
    conn.close()


def test_declined_ms_is_not_reoffered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_assist.execute import handle_exec_callback

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "decline-ms.db")
    day = NEW_ENTRY_MS + 4 * ONE_H
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    intent_id = conn.execute(
        "SELECT id FROM assist_exec_intent WHERE kind='move_stop' ORDER BY created_at_ms DESC LIMIT 1"
    ).fetchone()[0]
    handle_exec_callback(
        conn,
        f"mn:{intent_id}",
        send=lambda *_a, **_k: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        now_ms_value=day + 1,
        message={"message_id": 1},
    )
    sent.clear()
    run_assist_watch(conn, futures=fake, now_ms_value=day + MOVE_STOP_TTL_MS + 2, send=capture)
    assert not any(row["reply_markup"] and "ms:" in str(row["reply_markup"]) for row in sent)
    sent.clear()
    run_assist_watch(conn, futures=fake, now_ms_value=day + MOVE_STOP_REFRESH_MS, send=capture)
    assert not any(row["reply_markup"] and "ms:" in str(row["reply_markup"]) for row in sent)
    conn.close()


def test_untapped_move_stop_refresh_at_most_two_cards_in_eight_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "refresh-8h.db")
    day = NEW_ENTRY_MS + 4 * ONE_H
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    for step in range(8 * 12):
        run_assist_watch(conn, futures=fake, now_ms_value=day + step * FIVE_MIN, send=capture)
    assert _move_stop_card_count(conn) == 2
    conn.close()


def test_move_stop_does_not_repeat_while_mark_is_beyond_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    day = NEW_ENTRY_MS + 4 * ONE_H

    conn = open_db(tmp_path / "beyond-long.db")
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    assert _move_stop_card_count(conn) == 1
    _set_watch_mark(fake, "99")
    sent.clear()
    run_assist_watch(conn, futures=fake, now_ms_value=day + MOVE_STOP_REFRESH_MS, send=capture)
    assert _move_stop_card_count(conn) == 1
    assert not _has_move_stop_button(sent)
    _set_watch_mark(fake, "105")
    sent.clear()
    run_assist_watch(
        conn,
        futures=fake,
        now_ms_value=day + MOVE_STOP_REFRESH_MS + FIVE_MIN,
        send=capture,
    )
    assert _move_stop_card_count(conn) == 2
    assert _has_move_stop_button(sent)
    conn.close()

    conn = open_db(tmp_path / "beyond-short.db")
    fake, sent, capture = _watch_short(conn, entry_ts=NEW_ENTRY_MS, mark="95", stop="110", low=94)
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    assert _move_stop_card_count(conn) == 1
    _set_watch_mark(fake, "101")
    sent.clear()
    run_assist_watch(conn, futures=fake, now_ms_value=day + MOVE_STOP_REFRESH_MS, send=capture)
    assert _move_stop_card_count(conn) == 1
    assert not _has_move_stop_button(sent)
    _set_watch_mark(fake, "95")
    sent.clear()
    run_assist_watch(
        conn,
        futures=fake,
        now_ms_value=day + MOVE_STOP_REFRESH_MS + FIVE_MIN,
        send=capture,
    )
    assert _move_stop_card_count(conn) == 2
    assert _has_move_stop_button(sent)
    conn.close()


def test_tighter_move_stop_level_is_sent_inside_refresh_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "tighter-refresh.db")
    candles, entry_ms, now_ms = _trail_1h_long(swing_low=101.0, atr=2.0)
    for row in candles:
        _seed_candle(
            conn,
            symbol="BTCUSDT",
            ts=int(row["timestamp"]),
            open_=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            atr=float(row["atr_14"]),
            timeframe="1h",
        )
    fake, sent, capture = _watch_long(conn, entry_ts=entry_ms, mark="105", stop="90", high=106)
    first_ms = now_ms
    run_assist_watch(conn, futures=fake, now_ms_value=first_ms, send=capture)
    assert _move_stop_card_count(conn) == 1
    fake.orders[0]["stopPrice"] = "100.20"
    sent.clear()
    run_assist_watch(conn, futures=fake, now_ms_value=first_ms + FIVE_MIN, send=capture)
    assert FIVE_MIN < MOVE_STOP_REFRESH_MS
    assert _move_stop_card_count(conn) == 2
    stops = [
        json.loads(str(row[0]))["stop"]
        for row in conn.execute(
            "SELECT preview_json FROM assist_exec_intent WHERE kind='move_stop' ORDER BY created_at_ms"
        ).fetchall()
    ]
    assert Decimal(str(stops[0])) == Decimal("100.20")
    assert Decimal(str(stops[1])) > Decimal("100.20")
    assert _has_move_stop_button(sent)
    conn.close()


def test_off_mode_does_not_repeat_text_only_move_advice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "off")
    conn = open_db(tmp_path / "off-repeat.db")
    day = NEW_ENTRY_MS + 4 * ONE_H
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    first = [row["text"] for row in sent if "stop" in row["text"]]
    assert first
    sent.clear()
    run_assist_watch(conn, futures=fake, now_ms_value=day + MOVE_STOP_TTL_MS + 1, send=capture)
    assert not any("stop" in row["text"] and "→" in row["text"] for row in sent)
    conn.close()


def test_night_hold_does_not_duplicate_held_move_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "night-held.db")
    night = _ms_bangkok(2027, 1, 2, 23, 45)
    entry_ts = night - 2 * ONE_H
    fake, sent, capture = _watch_long(conn, entry_ts=entry_ts, mark="105", stop="90", high=106)
    run_assist_watch(conn, futures=fake, now_ms_value=night, send=capture)
    held1 = conn.execute(
        "SELECT COUNT(*) FROM assist_watch_advice WHERE kind='move_stop' AND status='held'"
    ).fetchone()[0]
    run_assist_watch(conn, futures=fake, now_ms_value=night + MOVE_STOP_TTL_MS + 1, send=capture)
    held2 = conn.execute(
        "SELECT COUNT(*) FROM assist_watch_advice WHERE kind='move_stop' AND status='held'"
    ).fetchone()[0]
    assert held1 >= 1
    assert held2 == held1
    conn.close()


def test_zero_avg_price_recovers_fill_before_main_backup_tp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_assist_execute import (
        RecordingTransport,
        _base_entry_handlers,
        _client,
        _entry_intent,
        _flat_then_open,
        _open_pos,
        _verified_stop,
    )

    from jarvise_assist.execute import client_order_id, run_entry_sequence

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "avg0-tp.db")
    intent_id = _entry_intent(conn, qty="759")
    handlers = _base_entry_handlers(intent_id=intent_id)
    handlers[("GET", "/fapi/v3/positionRisk")] = _flat_then_open(
        [_open_pos(amt="-759", entry="0.07526", mark="0.075")]
    )
    handlers[("GET", "/fapi/v1/openAlgoOrders")] = (
        200,
        [_verified_stop(client_id=client_order_id(intent_id, "sl0"), qty="759")],
    )
    handlers[("POST", "/fapi/v1/order")] = (
        200,
        {"orderId": 1, "executedQty": "759", "avgPrice": "0.000000", "status": "FILLED"},
    )
    handlers[("GET", "/fapi/v1/order")] = (
        200,
        {"orderId": 1, "executedQty": "759", "avgPrice": "0.07526", "status": "FILLED"},
    )
    handlers[("GET", "/fapi/v1/premiumIndex")] = (200, {"markPrice": "0.075"})
    transport = RecordingTransport(handlers)
    result = run_entry_sequence(conn, intent_id, trade=_client(transport), sleep=lambda _s: None)
    assert "fill 0.07526" in result
    algo_posts = [c for c in transport.calls if c[0] == "POST" and c[1] == "/fapi/v1/algoOrder"]
    tp = next(c for c in algo_posts if c[2].get("type") == "TAKE_PROFIT_MARKET")
    assert Decimal(str(tp[2].get("triggerPrice"))) == Decimal("0.04430")
    methods_paths = [(m, p) for m, p, _ in transport.calls]
    sl_i = methods_paths.index(("POST", "/fapi/v1/algoOrder"))
    get_order_i = methods_paths.index(("GET", "/fapi/v1/order"))
    tp_i = max(i for i, mp in enumerate(methods_paths) if mp == ("POST", "/fapi/v1/algoOrder"))
    assert sl_i < get_order_i < tp_i
    conn.close()


def test_move_stop_recompute_does_not_send_widening_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_assist_execute import (
        RecordingTransport,
        _client,
        _move_stop_handlers,
        _seed_move_stop_watch,
        _seed_short_swing_trail,
    )

    from jarvise_assist.execute import client_order_id, handle_exec_callback

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "widen.db")
    ts = MAIN_TRAIL_SPEC_MS + 4 * ONE_H
    entry_ts = MAIN_TRAIL_SPEC_MS + 2 * ONE_H
    _seed_move_stop_watch(conn, entry_ts=entry_ts)
    _seed_short_swing_trail(conn, last_ts=entry_ts)
    intent_id = insert_exec_intent(
        conn,
        kind="move_stop",
        symbol="DOGEUSDT",
        side="short",
        preview={"stop": "0.07600", "qty": "100", "advice_text": "old"},
        created_at_ms=ts,
        expires_at_ms=ts + MOVE_STOP_TTL_MS,
    )
    old = {
        "symbol": "DOGEUSDT",
        "type": "STOP_MARKET",
        "side": "BUY",
        "positionSide": "BOTH",
        "reduceOnly": True,
        "triggerPrice": "0.07700",
        "quantity": "100",
        "algoId": 99,
        "clientAlgoId": "jv-old-sl",
        "algoStatus": "NEW",
        "workingType": "MARK_PRICE",
    }
    handlers = _move_stop_handlers(ms_client_id=client_order_id(intent_id, "ms"), mark="0.075", old=old)
    sent: list[str] = []
    handle_exec_callback(
        conn,
        f"ms:{intent_id}",
        send=lambda t, **_k: sent.append(t) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=_client(RecordingTransport(handlers)),
        now_ms_value=ts,
        message={"message_id": 1},
    )
    assert not any("0.07750" in t or "0.0775" in t for t in sent)
    conn.close()


def test_testnet_execution_keeps_preview_mapped_backup_tp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "map-tp.db")
    _seed_settings(conn)
    candles = _swing_high_series(broken=True)
    now = candles[-1]["timestamp"] + FOUR_H
    monkeypatch.setattr("jarvise_assist.execute.now_ms", lambda: now)
    _seed_4h(conn, "BTCUSDT", candles)
    preview = {
        "qty": "0.1",
        "entry": "100",
        "stop": "99",
        "target": "104",
        "leverage": 3,
        "loss_at_stop": "0.1",
        "mainnet_entry": "105",
        "mainnet_stop": "103.95",
        "mainnet_target": "109.20",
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
    assert tps[0][1]["trigger"] == Decimal("104")
    conn.close()


def test_virtual_track_keeps_2r_when_signal_target_is_backup(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from jarvise_assist.sizing import size_signal
    from jarvise_assist.store import insert_signal
    from jarvise_assist.track import resolve_open_tracks
    from jarvise_ingest.db import upsert_market_technicals

    conn = open_db(tmp_path / "track-iso.db")
    sent_at = NEW_ENTRY_MS
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        balance=Decimal("1000"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    sized = replace(sized, target=Decimal("140"))
    sid = insert_signal(
        conn, sized, status="sent", created_at_ms=sent_at, expires_at_ms=sent_at + 1, sent_at_ms=sent_at
    )
    upsert_market_technicals(
        conn,
        [
            {
                "timestamp": sent_at + ONE_H,
                "symbol": "BTCUSDT",
                "timeframe": "1h",
                "open": 100.0,
                "high": 121.0,
                "low": 99.0,
                "close": 119.0,
                "volume": 1.0,
            }
        ],
    )
    resolve_open_tracks(conn, now_ms=sent_at + 3 * ONE_H)
    row = conn.execute("SELECT exit_reason, exit_px FROM assist_track WHERE signal_id=?", (sid,)).fetchone()
    assert row is not None
    assert row[0] == "target_2r"
    assert float(row[1]) == 120.0
    conn.close()


def test_trail_copy_describes_confirmed_1h_swing_after_be() -> None:
    from jarvise_assist.messages import (
        PROGRESS_RULE_LINE,
        format_move_stop_advice,
        format_progress_alert,
        progress_rule_line,
        wick_rule_line,
    )

    trail = wick_rule_line(source="trail")
    assert "swing" in trail.lower() or "สวิง" in trail
    assert "0.25" in trail
    assert "+1R" not in trail
    text = format_move_stop_advice(
        symbol="ADAUSDT",
        side="short",
        qty=Decimal("10"),
        old_stop=None,
        new_stop=Decimal("0.48"),
        mark=Decimal("0.45"),
        entry=Decimal("0.50"),
        initial_stop=Decimal("0.55"),
        expires_at_ms=1_762_000_000_000,
        source="trail",
    )
    assert "0.25" in text
    assert "+1R" not in text
    assert "0.25" in PROGRESS_RULE_LINE
    assert "+1R" not in PROGRESS_RULE_LINE
    alert = format_progress_alert(
        symbol="ADAUSDT",
        side="short",
        level=Decimal("1"),
        r_now=Decimal("1"),
        mark=Decimal("0.45"),
        entry=Decimal("0.50"),
        stop=Decimal("0.55"),
        stop_r=Decimal("-1"),
        tick=Decimal("0.01"),
        with_button=False,
    )
    assert progress_rule_line(legacy=False) in alert
    assert "trail เมื่อไส้แตะ +1R" not in alert


def test_legacy_cards_describe_the_old_plus_1r_trail() -> None:
    from jarvise_assist.messages import format_move_stop_advice, format_progress_alert, progress_rule_line

    text = format_move_stop_advice(
        symbol="ADAUSDT",
        side="short",
        qty=Decimal("10"),
        old_stop=None,
        new_stop=Decimal("0.48"),
        mark=Decimal("0.45"),
        entry=Decimal("0.50"),
        initial_stop=Decimal("0.55"),
        expires_at_ms=1_762_000_000_000,
        source="trail",
        legacy=True,
    )
    assert "+1R" in text
    assert "0.25" not in text
    alert = format_progress_alert(
        symbol="ADAUSDT",
        side="short",
        level=Decimal("1"),
        r_now=Decimal("1"),
        mark=Decimal("0.45"),
        entry=Decimal("0.50"),
        stop=Decimal("0.55"),
        stop_r=Decimal("-1"),
        tick=Decimal("0.01"),
        with_button=False,
        legacy=True,
    )
    assert progress_rule_line(legacy=True) in alert
    assert "+1R" in alert
    assert "0.25" not in alert


def test_near_4h_swing_does_not_pull_backup_tp_inside_4r() -> None:
    start = 1_700_000_000_000
    highs = [100.2, 100.4, 101.2, 100.5, 100.3, 100.4, 100.2]
    rows = [_bar(start + i * FOUR_H, high=h, low=h - 2, close=h - 0.5, atr=None) for i, h in enumerate(highs)]
    assert any(row["high"] == 101.2 for row in rows)
    long_tp = backup_tp_price(
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        tick=TICK,
    )
    short_tp = backup_tp_price(
        side="short",
        entry=Decimal("100"),
        stop=Decimal("101"),
        tick=TICK,
    )
    assert long_tp == Decimal("104")
    assert short_tp == Decimal("96")


def test_trail_requires_fractal_2_2_not_1_1() -> None:
    start = NEW_ENTRY_MS
    rows: list[dict[str, Any]] = []
    for i in range(20):
        low = 103.0
        high = 106.0
        if i == 12:
            low = 101.0  # confirmed 2/2
        if i in {10, 11, 13, 14}:
            low = 102.5
        if i == 16:
            low = 101.4  # 1/1 only: neighbors 15/17 are higher, but bar 18 is 101.2
        if i == 15:
            low = 102.0
        if i == 17:
            low = 102.0
        if i == 18:
            low = 101.2
        rows.append(_bar(start + i * ONE_H, high=high, low=low, close=104.0, atr=2.0))
    out = current_trail_advice(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("97"),
        candles_1h=rows,
        entry_time_ms=start + 8 * ONE_H,
        now_ms=start + 20 * ONE_H,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("100.20"),
    )
    # 2/2 latest swing is 101.0 → 100.50. A 1/1 rule would trail from 101.4 → 100.90.
    assert out == (Decimal("100.50"), "trail")


def test_trail_ignores_unfinished_confirmation_bar() -> None:
    candles, entry_ms, _now = _trail_1h_long(swing_low=101.0, atr=2.0)
    start = candles[0]["timestamp"]
    # Swing at index 15 needs bars 16 and 17. During bar 17 the swing is not confirmed.
    now_ms = start + 17 * ONE_H + 1_800_000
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
    assert out is None


def test_trail_tick_rounds_long_stop_down() -> None:
    candles, entry_ms, now_ms = _trail_1h_long(swing_low=101.003, atr=2.0)
    # 101.003 - 0.25*2 = 100.503 → long stop floors to 100.50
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
    assert out[0] != Decimal("100.503")


def test_preview_signal_card_and_order_agree_on_4r(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    conn = open_db(tmp_path / "agree-4r.db")
    sized = with_main_backup_tp(conn, sized, now_ms=NEW_ENTRY_MS, tick=TICK)
    assert sized.target == Decimal("104")
    card = format_signal_message(
        sized,
        expires_at_ms=NEW_ENTRY_MS + 120_000,
        balance=Decimal("1000"),
        tick_size=TICK,
    )
    assert "TP สำรอง · 104" in card or "TP สำรอง · 104.00" in card

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    _seed_settings(conn)
    preview = {
        "qty": str(sized.qty),
        "entry": "100",
        "stop": "99",
        "target": str(sized.target),
        "leverage": 3,
        "loss_at_stop": str(sized.loss_at_stop),
    }
    iid = insert_exec_intent(
        conn,
        kind="entry",
        symbol="BTCUSDT",
        side="long",
        preview=preview,
        created_at_ms=NEW_ENTRY_MS,
        expires_at_ms=NEW_ENTRY_MS + 120_000,
    )
    claim_exec_intent(conn, iid)
    trade = RecordingTrade(mark=Decimal("100"), fill_qty=sized.qty, fill_avg=Decimal("100"))
    run_entry_sequence(conn, iid, trade=trade, sleep=lambda _s: None)
    tps = [c for c in trade.calls if c[0] == "place_algo_stop" and c[1]["order_type"] == "TAKE_PROFIT_MARKET"]
    assert len(tps) == 1
    assert tps[0][1]["trigger"] == sized.target
    conn.close()


def test_unknown_fill_places_stop_then_one_estimated_tp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_assist_execute import (
        RecordingTransport,
        _base_entry_handlers,
        _client,
        _entry_intent,
        _flat_then_open,
        _open_pos,
        _verified_stop,
    )

    from jarvise_assist.execute import client_order_id

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "unknown-fill-tp.db")
    intent_id = _entry_intent(conn, qty="759")
    handlers = _base_entry_handlers(intent_id=intent_id)
    handlers[("GET", "/fapi/v3/positionRisk")] = _flat_then_open(
        [_open_pos(amt="-759", entry="0", mark="0.075")]
    )
    handlers[("GET", "/fapi/v1/openAlgoOrders")] = (
        200,
        [_verified_stop(client_id=client_order_id(intent_id, "sl0"), qty="759")],
    )
    handlers[("POST", "/fapi/v1/order")] = (
        200,
        {"orderId": 1, "executedQty": "759", "avgPrice": "0.000000", "status": "FILLED"},
    )
    handlers[("GET", "/fapi/v1/order")] = (
        200,
        {"orderId": 1, "executedQty": "759", "avgPrice": "0", "status": "FILLED"},
    )
    handlers[("GET", "/fapi/v1/premiumIndex")] = (200, {"markPrice": "0.075"})
    transport = RecordingTransport(handlers)
    result = run_entry_sequence(conn, intent_id, trade=_client(transport), sleep=lambda _s: None)
    assert "ประมาณการ" in result
    algo_posts = [c for c in transport.calls if c[0] == "POST" and c[1] == "/fapi/v1/algoOrder"]
    types = [c[2].get("type") for c in algo_posts]
    assert types[0] == "STOP_MARKET"
    assert types.count("TAKE_PROFIT_MARKET") == 1
    tp = next(c for c in algo_posts if c[2].get("type") == "TAKE_PROFIT_MARKET")
    # Preview entry 0.08, stop 0.083 → short 4R = 0.068
    assert Decimal(str(tp[2].get("triggerPrice"))) == Decimal("0.068")
    methods_paths = [(m, p) for m, p, _ in transport.calls]
    sl_i = methods_paths.index(("POST", "/fapi/v1/algoOrder"))
    tp_i = max(i for i, mp in enumerate(methods_paths) if mp == ("POST", "/fapi/v1/algoOrder"))
    assert sl_i < tp_i
    conn.close()


def test_declined_be_is_not_reoffered_on_progress_or_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.execute import handle_exec_callback

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "decline-progress.db")
    day = NEW_ENTRY_MS + 4 * ONE_H
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=capture)
    intent_id = conn.execute(
        "SELECT id FROM assist_exec_intent WHERE kind='move_stop' ORDER BY created_at_ms DESC LIMIT 1"
    ).fetchone()[0]
    handle_exec_callback(
        conn,
        f"mn:{intent_id}",
        send=lambda *_a, **_k: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        now_ms_value=day + 1,
        message={"message_id": 1},
    )
    sent.clear()
    fake_progress, sent_progress, capture_progress = _watch_long(
        conn, entry_ts=NEW_ENTRY_MS, mark="110", stop="90", high=111
    )
    run_assist_watch(conn, futures=fake_progress, now_ms_value=day + 2, send=capture_progress)
    progress = [row for row in sent_progress if "ถึง +1R" in row["text"] or "ถึง +1.0R" in row["text"]]
    assert progress
    assert not any(row["reply_markup"] and "ms:" in str(row["reply_markup"]) for row in sent_progress)
    sent_progress.clear()
    run_assist_watch(
        conn,
        futures=fake_progress,
        now_ms_value=day + MOVE_STOP_TTL_MS + 2,
        send=capture_progress,
    )
    assert not any(row["reply_markup"] and "ms:" in str(row["reply_markup"]) for row in sent_progress)

    candles, entry_ms, now_ms = _trail_1h_long(swing_low=101.0, atr=2.0)
    tighter = current_trail_advice(
        side="long",
        entry=Decimal("100"),
        initial_stop=Decimal("90"),
        candles_1h=candles,
        entry_time_ms=NEW_ENTRY_MS,
        now_ms=now_ms,
        tick=TICK,
        symbol="BTCUSDT",
        current_stop=Decimal("100.20"),
    )
    assert tighter is not None and tighter[0] > Decimal("100.20")
    conn.close()


def test_watch_cards_use_legacy_or_new_rule_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "legacy-card.db")
    fake, sent, capture = _watch_long(conn, entry_ts=LEGACY_ENTRY_MS, mark="111", stop="90", high=111)
    run_assist_watch(conn, futures=fake, now_ms_value=LEGACY_ENTRY_MS + 2 * ONE_H, send=capture)
    joined = "\n".join(row["text"] for row in sent)
    assert "+1R" in joined
    assert "0.25" not in joined
    conn.close()

    conn = open_db(tmp_path / "new-card.db")
    fake, sent, capture = _watch_long(conn, entry_ts=NEW_ENTRY_MS, mark="105", stop="90", high=106)
    run_assist_watch(conn, futures=fake, now_ms_value=NEW_ENTRY_MS + 2 * ONE_H, send=capture)
    joined = "\n".join(row["text"] for row in sent)
    assert "+0.5R" in joined
    conn.close()
