"""Shadow logging, read-only loads, and card invariance."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.jarvise_trader_s1.locked_defaults import clear_live_env
from tests.test_assist import FakeFutures, _ms_bangkok, _seed_analysis

from jarvise_assist.signals import run_assist_morning, run_assist_signals
from jarvise_assist.sizing import SizedSignal
from jarvise_assist.store import insert_signal
from jarvise_ingest.db import open_db, upsert_market_technicals
from jarvise_trader.coin_trend_gates import (
    FOUR_H_MS,
    MarkedBars,
    OhlcBars,
    _as_float,
    _as_int,
    _marked_closed_before,
    _marked_from_rows,
    _mutex_opens,
    _prior_gate_bars,
    _quick_opens,
    bar_limit,
    closed_before,
    coin_trend_env,
    gate_config,
    load_4h_ohlc,
    shadow_log_scan,
)
from jarvise_trader.indicators import atr
from jarvise_trader.settings import load_trader_settings

_SIGNAL_SQL = """
SELECT symbol, side, entry, stop, target, qty, notional, leverage, status
FROM assist_signal
ORDER BY created_at_ms, symbol, side, status
"""


@pytest.fixture(autouse=True)
def _strip_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)


class _Cursor:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def fetchall(self) -> list[object]:
        return list(self._rows)

    def fetchone(self) -> object:
        return self._rows[0] if self._rows else None


class _Conn:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, sql: str, _params: object = None) -> _Cursor:
        self.calls += 1
        if "assist_quick_trade" in sql:
            raise sqlite3.OperationalError("quick")
        if "assist_signal" in sql:
            raise sqlite3.OperationalError("prior")
        if "market_technicals" in sql:
            return _Cursor([])
        raise AssertionError(sql)


def _candidate(
    *,
    symbol: str = "BTCUSDT",
    side: str = "long",
    entry: object = Decimal("100"),
    stop: object = Decimal("90"),
    leverage: object = 5,
    confidence: float = 0.8,
) -> SimpleNamespace:
    sized = SimpleNamespace(symbol=symbol, side=side, entry=entry, stop=stop, leverage=leverage)
    return SimpleNamespace(sized=sized, confidence=confidence)


def _gate_lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for record in caplog.records:
        if record.name != "jarvise_trader.coin_trend_gates":
            continue
        if not record.message.startswith("coin_trend_gates {"):
            continue
        found.append(json.loads(record.message.removeprefix("coin_trend_gates ")))
    return found


def _swing_rows(symbol: str, *, start_ms: int) -> list[dict[str, object]]:
    high = [8.0] * 40
    low = [7.0] * 40
    high[4], high[12] = 10.0, 14.0
    low[8], low[16] = 4.0, 6.0
    rows: list[dict[str, object]] = []
    for index, (bar_high, bar_low) in enumerate(zip(high, low, strict=True)):
        close = (bar_high + bar_low) / 2
        rows.append(
            {
                "symbol": symbol,
                "timestamp": start_ms + index * FOUR_H_MS,
                "timeframe": "4h",
                "open": close,
                "high": bar_high,
                "low": bar_low,
                "close": close,
                "volume": 1.0,
            }
        )
    return rows


def _stored_signal(*, leverage: int, stop: str, created_at_ms: int) -> SizedSignal:
    return SizedSignal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("8"),
        stop=Decimal(stop),
        target=Decimal("12"),
        qty=Decimal("1"),
        notional=Decimal("8"),
        leverage=leverage,
        loss_at_stop=Decimal("2"),
        risk_pct=Decimal("1"),
        r_distance=Decimal("2"),
        leverage_capped=False,
        uncapped_leverage=leverage,
        analysis_id="prior",
    )


def test_off_and_empty_do_not_query() -> None:
    conn = _Conn()
    shadow_log_scan(
        conn,
        candidates=[_candidate()],
        existing=[],
        now_ms=1,
        env={"HERMES_COIN_TREND_GATES_MODE": "off"},
    )
    shadow_log_scan(conn, candidates=[], existing=[], now_ms=1, env={})
    assert conn.calls == 0


def test_decimal_card_logs_without_a_prior(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    shadow_log_scan(
        _Conn(),
        candidates=[
            _candidate(),
            _candidate(symbol="", leverage=1.5),
            SimpleNamespace(sized=None, confidence=0.1),
            object(),
        ],
        existing=[SimpleNamespace(symbol="ETHUSDT", side="long"), SimpleNamespace(symbol=None, side="long")],
        now_ms=1,
        env={},
    )
    lines = _gate_lines(caplog)
    assert len(lines) == 4
    good = next(line for line in lines if line["symbol"] == "BTCUSDT")
    assert good["gated_stop"] == pytest.approx(90)
    assert good["gated_leverage"] == 5
    assert "insufficient_bars" in good["codes"]
    assert "balance" not in good
    assert "TEST_KEY" not in json.dumps(good)
    assert any(line["codes"] == ["bad_card"] for line in lines)
    assert any("quick read failed" in rec.message for rec in caplog.records)
    assert any("prior read failed" in rec.message for rec in caplog.records)


def test_gate_exception_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("evaluate")

    monkeypatch.setattr("jarvise_trader.coin_trend_gates.evaluate_cards", explode)
    shadow_log_scan(_Conn(), candidates=[_candidate()], existing=[], now_ms=1, env={})


def test_quick_opens_and_ohlc_filters(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "bars.db")
    conn.execute(
        """
        INSERT INTO assist_quick_trade (id, registration_id, symbol, side, status)
        VALUES ('q1', 'r1', 'btcusdt', 'LONG', 'open')
        """
    )
    conn.commit()
    assert _quick_opens(conn) == (("BTCUSDT", "long"),)

    class _TupleConn:
        def execute(self, _sql: str, _params: object = None) -> _Cursor:
            return _Cursor([("ethusdt", "SHORT"), ("only",)])

    # A symbol with no readable side is unknown. It is kept so mutex and risk still count it.
    assert _quick_opens(_TupleConn()) == (("ETHUSDT", "short"), ("ONLY", ""))

    start = 1_700_000_000_000
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "BTCUSDT",
                "timestamp": start + FOUR_H_MS,
                "timeframe": "4h",
                "open": 2,
                "high": 3,
                "low": 1,
                "close": 2,
                "volume": 1,
            },
            {
                "symbol": "BTCUSDT",
                "timestamp": start,
                "timeframe": "4h",
                "open": 1,
                "high": 2,
                "low": 1,
                "close": 1.5,
                "volume": 1,
            },
            {
                "symbol": "BTCUSDT",
                "timestamp": start,
                "timeframe": "1h",
                "open": 9,
                "high": 9,
                "low": 8,
                "close": 9,
                "volume": 1,
            },
        ],
    )
    conn.execute(
        """
        INSERT INTO market_technicals
            (symbol, timestamp, timeframe, open, high, low, close, volume)
        VALUES
            ('BTCUSDT', ?, '4h', 1, 1, 2, 1, 1),
            ('BTCUSDT', ?, '4h', 1, NULL, 1, 1, 1)
        """,
        (start + 2 * FOUR_H_MS, start + 3 * FOUR_H_MS),
    )
    conn.execute(
        """
        INSERT INTO market_technicals
            (symbol, timestamp, timeframe, open, high, low, close, volume)
        VALUES ('BTCUSDT', ?, '4h', ?, ?, ?, ?, 1)
        """,
        (start + 4 * FOUR_H_MS, 1.5, float("nan"), 1.0, 1.5),
    )
    conn.commit()
    loaded = load_4h_ohlc(conn, "btcusdt", limit=10, now_ms=start + 10 * FOUR_H_MS)
    # The newest closed row is invalid, so the gate series is empty.
    assert loaded.close == ()
    assert loaded.open_ms == ()
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "ETHUSDT",
                "timestamp": start,
                "timeframe": "4h",
                "open": 1,
                "high": 2,
                "low": 1,
                "close": 3,
                "volume": 1,
            },
            {
                "symbol": "ETHUSDT",
                "timestamp": start + 2 * FOUR_H_MS,
                "timeframe": "4h",
                "open": 1,
                "high": 2,
                "low": 1,
                "close": 4,
                "volume": 1,
            },
        ],
    )
    conn.execute(
        """
        INSERT INTO market_technicals
            (symbol, timestamp, timeframe, open, high, low, close, volume)
        VALUES ('ETHUSDT', ?, '4h', 1, NULL, 1, 1, 1)
        """,
        (start + FOUR_H_MS,),
    )
    conn.commit()
    interior = load_4h_ohlc(conn, "ETHUSDT", limit=10, now_ms=start + 10 * FOUR_H_MS)
    assert interior.open_ms == (start, start + 2 * FOUR_H_MS)
    assert interior.close == (3.0, 4.0)
    assert _marked_from_rows(({"timestamp": "nope", "high": 1, "low": 1, "close": 1},)).close == ()
    assert _as_float(Decimal("1.25")) == pytest.approx(1.25)
    assert _as_float(True) is None
    assert _as_float(float("nan")) is None
    assert _as_int(True) is None
    assert _as_int(1.5) is None
    assert _as_int(4) == 4
    assert _as_int("4") is None
    assert _as_int(Decimal(4)) is None
    empty = closed_before(OhlcBars((1.0,), (1.0,), (1.0,), ()), 10)
    assert empty.close == ()
    mismatch = closed_before(OhlcBars((1.0,), (1.0,), (1.0,), (1, 2)), 10)
    assert mismatch.close == ()
    kept = closed_before(
        OhlcBars((1.0, 2.0), (1.0, 1.0), (1.0, 2.0), (0, FOUR_H_MS)),
        FOUR_H_MS,
    )
    assert kept.close == (1.0,)
    assert coin_trend_env({"HERMES_COIN_TREND_GATES_MODE": "off", "OTHER": "x"}) == {
        "HERMES_COIN_TREND_GATES_MODE": "off"
    }
    conn.close()


def test_loaded_swings_rank_and_keep_the_prior_stop(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = open_db(tmp_path / "swing.db")
    start = 1_700_000_000_000
    upsert_market_technicals(conn, _swing_rows("BTCUSDT", start_ms=start))
    upsert_market_technicals(conn, _swing_rows("ETHUSDT", start_ms=start))
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(
        conn,
        candidates=[
            _candidate(symbol="ETHUSDT", entry=8.0, stop=5.0, leverage=2, confidence=0.9),
            _candidate(symbol="BTCUSDT", entry=8.0, stop=5.0, leverage=2, confidence=0.6),
        ],
        existing=[],
        now_ms=start + 40 * FOUR_H_MS,
        env={},
    )
    ranked = {str(line["symbol"]): line for line in _gate_lines(caplog)}
    assert ranked["ETHUSDT"]["passed"] is True
    assert "mutex_ok" in ranked["ETHUSDT"]["codes"]
    assert ranked["BTCUSDT"]["passed"] is False
    assert "mutex_majors" in ranked["BTCUSDT"]["codes"]

    caplog.clear()
    created = start + 40 * FOUR_H_MS
    insert_signal(
        conn,
        _stored_signal(leverage=2, stop="6", created_at_ms=created),
        status="sent",
        created_at_ms=created,
        expires_at_ms=created + 1,
        sent_at_ms=created,
    )
    shadow_log_scan(
        conn,
        candidates=[_candidate(entry=8.0, stop=1.0, leverage=5, confidence=0.8)],
        existing=[SimpleNamespace(symbol="ETHUSDT", side="long")],
        now_ms=created,
        env={},
    )
    logged = _gate_lines(caplog)[0]
    assert logged["gated_stop"] == pytest.approx(6)
    assert logged["gated_leverage"] == 2
    assert "reprice_keep_original" in logged["codes"]
    assert "mutex_majors" in logged["codes"]

    from jarvise_trader import coin_trend_gates as gates

    real_eval = gates.evaluate_cards

    def wrapped(cards: object, settings: object, opens: object = ()) -> object:
        first = cards[0]  # type: ignore[index]
        if getattr(first, "confidence", None) == 0.0:
            raise RuntimeError("prior score")
        return real_eval(cards, settings, opens)  # type: ignore[arg-type]

    monkeypatch.setattr(gates, "evaluate_cards", wrapped)
    caplog.clear()
    shadow_log_scan(
        conn,
        candidates=[_candidate(entry=8.0, stop=1.0, leverage=5, confidence=0.8)],
        existing=[],
        now_ms=created,
        env={},
    )
    assert any("prior score failed" in rec.message for rec in caplog.records)
    again = _gate_lines(caplog)[0]
    assert again["gated_leverage"] == 2
    assert "reprice_keep_original" in again["codes"]
    conn.close()


class _NameRow:
    def __init__(self, values: dict[str, object], order: tuple[str, ...]) -> None:
        self._values = values
        self._order = order

    def __getitem__(self, key: object) -> object:
        if isinstance(key, int):
            return self._values[self._order[key]]
        return self._values[str(key)]


class _PriorConn:
    def __init__(self, row: _NameRow) -> None:
        self._row = row

    def execute(self, sql: str, _params: object = None) -> _Cursor:
        if "assist_signal" in sql:
            return _Cursor([self._row])
        if "assist_quick_trade" in sql or "market_technicals" in sql:
            return _Cursor([])
        raise AssertionError(sql)


def test_prior_holes_do_not_invent_a_score(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    order = ("entry", "stop", "leverage", "created_at_ms")
    shadow_log_scan(
        _PriorConn(_NameRow({"entry": 8.0, "stop": 6.0, "leverage": None, "created_at_ms": 1}, order)),
        candidates=[_candidate(entry=8.0, stop=1.0, leverage=5)],
        existing=[],
        now_ms=1,
        env={},
    )
    missing_leverage = _gate_lines(caplog)[0]
    assert "reprice_keep_original" not in missing_leverage["codes"]
    assert missing_leverage["gated_leverage"] == 5

    caplog.clear()
    shadow_log_scan(
        _PriorConn(_NameRow({"entry": None, "stop": 6.0, "leverage": 2, "created_at_ms": 1}, order)),
        candidates=[_candidate(entry=8.0, stop=1.0, leverage=5)],
        existing=[],
        now_ms=1,
        env={},
    )
    missing_entry = _gate_lines(caplog)[0]
    assert "reprice_keep_original" in missing_entry["codes"]
    assert missing_entry["gated_leverage"] == 2

    conn = open_db(tmp_path / "short.db")
    start = 1_700_000_000_000
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "BTCUSDT",
                "timestamp": start + index * FOUR_H_MS,
                "timeframe": "4h",
                "open": 1.5,
                "high": 2.0,
                "low": 1.0,
                "close": 1.5,
                "volume": 1.0,
            }
            for index in range(10)
        ],
    )
    created = start + 10 * FOUR_H_MS
    insert_signal(
        conn,
        _stored_signal(leverage=2, stop="6", created_at_ms=created),
        status="sent",
        created_at_ms=created,
        expires_at_ms=created + 1,
        sent_at_ms=created,
    )
    caplog.clear()
    shadow_log_scan(
        conn,
        candidates=[_candidate(entry=8.0, stop=1.0, leverage=5)],
        existing=[],
        now_ms=created,
        env={},
    )
    thin = _gate_lines(caplog)[0]
    assert "insufficient_bars" in thin["codes"]
    assert "reprice_keep_original" in thin["codes"]
    assert thin["gated_leverage"] == 2
    conn.close()


def test_invalid_bar_at_the_prior_cutoff_keeps_the_original_stop(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Codex r5: a null bar at the prior cutoff must not be scored as the older bar.

    Default settings. The prior card is stop 6 / leverage 2. The new card proposes
    7 / 1. Scoring the bar before the hole used to log prior_score 15, current
    score 53.882854, and reprice_allowed. The hole stays a bad bar for the log.
    """
    now = 1_800_000_000_000
    count = 100
    high = [8.0] * count
    low = [7.0] * count
    high[64], high[72] = 10.0, 14.0
    low[68], low[76] = 4.0, 6.0
    close = [(bar_high + bar_low) / 2 for bar_high, bar_low in zip(high, low, strict=True)]
    conn = open_db(tmp_path / "prior-hole.db")
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "BTCUSDT",
                "timestamp": now - (count - index) * FOUR_H_MS,
                "timeframe": "4h",
                "open": bar_close,
                "high": bar_high,
                "low": bar_low,
                "close": bar_close,
                "volume": 1.0,
            }
            for index, (bar_high, bar_low, bar_close) in enumerate(zip(high, low, close, strict=True))
        ],
    )
    prior_closed = now - 49 * FOUR_H_MS
    conn.execute(
        """
        UPDATE market_technicals
        SET high=NULL
        WHERE symbol='BTCUSDT' AND timeframe='4h' AND timestamp=?
        """,
        (prior_closed - FOUR_H_MS,),
    )
    insert_signal(
        conn,
        _stored_signal(leverage=2, stop="6", created_at_ms=prior_closed),
        status="sent",
        created_at_ms=prior_closed,
        expires_at_ms=prior_closed + 1,
        sent_at_ms=prior_closed,
    )
    conn.commit()
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(
        conn,
        candidates=[_candidate(entry=Decimal("8"), stop=Decimal("7"), leverage=1, confidence=0.8)],
        existing=[],
        now_ms=now,
        env={},
        balance=Decimal("100"),
    )
    logged = _gate_lines(caplog)[0]
    assert logged["score"] == pytest.approx(53.882854)
    assert logged["gated_stop"] == pytest.approx(6)
    assert logged["gated_leverage"] == 2
    assert "reprice_keep_original" in logged["codes"]
    assert "reprice_allowed" not in logged["codes"]
    reasons = logged["null_reasons"]
    assert isinstance(reasons, dict)
    assert reasons["atr_ratio"] == "bad_bar"
    assert _marked_closed_before(MarkedBars((1.0,), (1.0,), (1.0,), ()), 10).close == ()
    assert _marked_closed_before(MarkedBars((1.0,), (1.0,), (1.0,), (1, 2)), 10).close == ()
    assert _prior_gate_bars(MarkedBars((), (), (), ()), 1, 150).close == ()
    conn.close()


def test_mutex_occupancy_counts_each_pair_once(tmp_path: Path) -> None:
    """One (symbol, side) across quick, real, and sent/held. The other side still counts."""
    now = 1_700_000_000_000
    conn = open_db(tmp_path / "mutex-slots.db")
    conn.execute(
        """
        INSERT INTO assist_quick_trade (id, registration_id, symbol, side, status)
        VALUES
            ('q-sol', 'r-sol', 'solusdt', 'LONG', 'open'),
            ('q-bnb', 'r-bnb', 'bnbusdt', 'LONG', 'open')
        """
    )
    conn.execute(
        """
        INSERT INTO assist_real_trade (symbol, side, entry_order_id, status, updated_at_ms, loss_at_stop)
        VALUES
            ('SOLUSDT', 'short', 'ord-sol', 'open', 1, 1),
            ('ADAUSDT', 'short', 'ord-ada', 'open', 1, 1)
        """
    )
    for symbol, side, status, expires in (
        ("BNBUSDT", "short", "sent", now + 60_000),
        ("ETHUSDT", "long", "sent", now + 60_000),
        ("BTCUSDT", "long", "held", now + 60_000),
        ("XRPUSDT", "long", "sent", now),
        ("DOGEUSDT", "long", "taken", now + 60_000),
        (" ", "flat", "sent", now + 60_000),
    ):
        signal_id = insert_signal(
            conn,
            _stored_signal(leverage=2, stop="6", created_at_ms=now - 1_000),
            status=status,
            created_at_ms=now - 1_000,
            expires_at_ms=expires,
            sent_at_ms=now - 1_000,
        )
        conn.execute(
            "UPDATE assist_signal SET symbol=?, side=? WHERE id=?",
            (symbol, side, signal_id),
        )
    conn.commit()
    opens = _mutex_opens(
        conn,
        [
            SimpleNamespace(symbol="SOLUSDT", side="long"),
            SimpleNamespace(symbol="SOLUSDT", side="long"),
            SimpleNamespace(symbol="", side="long"),
            SimpleNamespace(symbol="DOGEUSDT", side=""),
        ],
        now_ms=now,
        replacing={("BTCUSDT", "long")},
    )
    assert opens.count(("SOLUSDT", "long")) == 1
    assert ("SOLUSDT", "short") in opens
    assert ("BNBUSDT", "long") in opens
    assert ("BNBUSDT", "short") in opens
    assert ("ADAUSDT", "short") in opens
    assert ("ETHUSDT", "long") in opens
    assert ("BTCUSDT", "long") not in opens
    assert ("XRPUSDT", "long") not in opens
    # Existing DOGE has no long/short side. Unknown still counts: both slots.
    assert ("DOGEUSDT", "long") in opens
    assert ("DOGEUSDT", "short") in opens
    assert all(symbol.strip() for symbol, _side in opens)
    conn.close()


def _signal_rows(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [tuple(row) for row in conn.execute(_SIGNAL_SQL)]


def _drive_day(path: Path) -> tuple[list[str], list[tuple[object, ...]], list[tuple[object, object]]]:
    conn = open_db(path)
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    _seed_analysis(conn, symbol="BTCUSDT", action="long", confidence=0.7, invalidation=90.0, ts=day - 60_000)
    fake = FakeFutures(marks={"BTCUSDT": Decimal("100")}, steps={"BTCUSDT": Decimal("0.001")})
    sent: list[str] = []
    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=sent.append)
    created = [(item["symbol"], item["status"]) for item in payload["created"]]
    skipped = [(item.get("symbol"), item.get("reason")) for item in payload["skipped"]]
    assert payload["ok"] is True
    assert sent
    rows = _signal_rows(conn)
    conn.close()
    return sent, rows, created + skipped


def _drive_morning(path: Path) -> tuple[list[str], list[tuple[object, ...]]]:
    """Night scan must hold, so the morning job still has a row to release."""
    key = "HERMES_NIGHT_HOLD_ENABLED"
    previous = os.environ.get(key)
    os.environ[key] = "true"
    try:
        return _drive_morning_held(path)
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


def _drive_morning_held(path: Path) -> tuple[list[str], list[tuple[object, ...]]]:
    conn = open_db(path)
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=night - 60_000,
    )
    fake = FakeFutures(
        balance=Decimal("1000"),
        marks={"DOGEUSDT": Decimal("0.0800")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    run_assist_signals(conn, futures=fake, now_ms_value=night, send=lambda _text: True)
    morning = _ms_bangkok(2026, 10, 27, 8, 0)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0830,
        ts=morning - 60_000,
    )
    fake.marks["DOGEUSDT"] = Decimal("0.0795")
    sent: list[str] = []
    payload = run_assist_morning(conn, futures=fake, now_ms_value=morning, send=sent.append)
    assert payload["ok"] is True
    assert sent
    rows = _signal_rows(conn)
    conn.close()
    return sent, rows


def test_shadow_matches_off_for_signals_and_morning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "off")
    off_day = _drive_day(tmp_path / "off-day.db")
    off_morning = _drive_morning(tmp_path / "off-morning.db")
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    caplog.clear()
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "shadow")
    shadow_day = _drive_day(tmp_path / "shadow-day.db")
    shadow_morning = _drive_morning(tmp_path / "shadow-morning.db")
    assert shadow_day == off_day
    assert shadow_morning == off_morning
    lines = _gate_lines(caplog)
    assert lines
    blob = json.dumps(lines)
    assert "TEST_KEY" not in blob
    assert "balance" not in blob
    for line in lines:
        assert set(line) == {
            "adx",
            "atr",
            "atr_ratio",
            "codes",
            "confidence",
            "ema20_dist_atr",
            "ema50",
            "ema_slope",
            "gated_leverage",
            "gated_stop",
            "minus_di",
            "nearest_sr",
            "null_reasons",
            "passed",
            "plus_di",
            "risk_cap",
            "score",
            "side",
            "sr_level",
            "structure",
            "structure_stop",
            "structure_stop_pct",
            "structure_stop_r",
            "symbol",
            "symbol_open",
            "target_blocked",
            "target_blocked_level",
        }
        assert "plus_di" in line and "minus_di" in line and "passed" in line and "codes" in line


def test_hook_exception_does_not_change_the_card(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "off")
    baseline_day = _drive_day(tmp_path / "base-day.db")
    baseline_morning = _drive_morning(tmp_path / "base-morning.db")

    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("shadow down")

    monkeypatch.setattr("jarvise_trader.coin_trend_gates.shadow_log_scan", explode)
    caplog.set_level(logging.ERROR, logger="jarvise_assist.signals")
    broken_day = _drive_day(tmp_path / "boom-day.db")
    broken_morning = _drive_morning(tmp_path / "boom-morning.db")
    assert broken_day == baseline_day
    assert broken_morning == baseline_morning
    assert sum("coin_trend_gates shadow failed" in rec.message for rec in caplog.records) >= 2


def _trader_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name.startswith("jarvise_trader.")]


def test_off_is_silent_and_shadow_logs_one_line_per_card(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    conn = open_db(tmp_path / "lines.db")
    cards = [_candidate(), _candidate(symbol="ETHUSDT")]
    shadow_log_scan(
        conn,
        candidates=cards,
        existing=[],
        now_ms=1,
        env={"HERMES_COIN_TREND_GATES_MODE": "off"},
    )
    assert _trader_records(caplog) == []
    caplog.clear()
    shadow_log_scan(conn, candidates=cards, existing=[], now_ms=1, env={})
    records = _trader_records(caplog)
    assert len(records) == len(cards)
    assert all(
        record.levelno == logging.INFO and record.message.startswith("coin_trend_gates {")
        for record in records
    )
    conn.close()


def test_bad_setting_warns_without_dumping_the_catalog(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    shadow_log_scan(
        _Conn(),
        candidates=[_candidate()],
        existing=[],
        now_ms=1,
        env={
            "HERMES_COIN_TREND_GATES_MODE": "off",
            "HERMES_COIN_TREND_EMA_PERIOD": "not-a-period",
        },
    )
    assert not any(record.levelno == logging.INFO for record in _trader_records(caplog))
    warnings = [record for record in _trader_records(caplog) if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].message
    assert "COIN_TREND_EMA_PERIOD" in message
    assert "bad_int" in message
    assert "fallback=50" in message
    assert "not-a-period" not in message


def test_closed_bar_filter_runs_before_limit_and_covers_atr_warmup(tmp_path: Path) -> None:
    settings = load_trader_settings({"HERMES_COIN_TREND_ATR_PERIOD": "500"}, quiet=True)
    limit = bar_limit(gate_config(settings))
    assert limit == 501
    now = 1_700_000_000_000
    closed = 570
    rows: list[dict[str, object]] = []
    for index in range(closed):
        open_ms = now - (closed - index) * FOUR_H_MS
        rows.append(
            {
                "symbol": "BTCUSDT",
                "timestamp": open_ms,
                "timeframe": "4h",
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1.0,
            }
        )
    forming = now - FOUR_H_MS + 60_000
    future = now + FOUR_H_MS
    for open_ms in (forming, future):
        rows.append(
            {
                "symbol": "BTCUSDT",
                "timestamp": open_ms,
                "timeframe": "4h",
                "open": 50.0,
                "high": 51.0,
                "low": 49.0,
                "close": 50.0,
                "volume": 1.0,
            }
        )
    conn = open_db(tmp_path / "atr.db")
    upsert_market_technicals(conn, rows)
    loaded = load_4h_ohlc(conn, "BTCUSDT", limit=limit, now_ms=now)
    assert len(loaded.close) == limit
    assert loaded.open_ms[0] == now - limit * FOUR_H_MS
    assert loaded.open_ms[-1] == now - FOUR_H_MS
    assert forming not in loaded.open_ms
    assert future not in loaded.open_ms
    assert all(open_ms + FOUR_H_MS <= now for open_ms in loaded.open_ms)
    assert atr(loaded.high, loaded.low, loaded.close, 500)[-1] is not None
    newest_two = load_4h_ohlc(conn, "BTCUSDT", limit=2, now_ms=now)
    assert newest_two.open_ms == (now - 2 * FOUR_H_MS, now - FOUR_H_MS)
    conn.close()


_SIZING_SQL = """
SELECT symbol, side, entry, stop, target, qty, notional, leverage, loss_at_stop,
       risk_pct, budget_usdt, leverage_capped, uncapped_leverage, reduce_reasons,
       status, telegram_message_id, analysis_id
FROM assist_signal
ORDER BY created_at_ms, symbol, side, status
"""


def _up_swings(n: int = 40) -> tuple[list[float], list[float], list[float]]:
    high = [8.0] * n
    low = [7.0] * n
    high[4], high[12] = 10.0, 14.0
    low[8], low[16] = 4.0, 6.0
    close = [(bar_high + bar_low) / 2 for bar_high, bar_low in zip(high, low, strict=True)]
    return high, low, close


def _flat_ohlc(n: int = 40) -> tuple[list[float], list[float], list[float]]:
    return [101.0] * n, [99.0] * n, [100.0] * n


def _ohlc_rows(
    symbol: str,
    bars: tuple[list[float], list[float], list[float]],
    *,
    last_close_ms: int,
) -> tuple[list[dict[str, object]], int]:
    high, low, close = bars
    last_open = last_close_ms - FOUR_H_MS
    start = last_open - (len(close) - 1) * FOUR_H_MS
    rows: list[dict[str, object]] = []
    for index, (bar_high, bar_low, bar_close) in enumerate(zip(high, low, close, strict=True)):
        rows.append(
            {
                "symbol": symbol,
                "timestamp": start + index * FOUR_H_MS,
                "timeframe": "4h",
                "open": bar_close,
                "high": bar_high,
                "low": bar_low,
                "close": bar_close,
                "volume": 1.0,
            }
        )
    return rows, start


class _Capture:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def __call__(self, text: str, reply_markup: object = None) -> int:
        self.calls.append((text, reply_markup))
        return 8000 + len(self.calls)


def _seed_competition(conn: sqlite3.Connection, day: int) -> None:
    plans = (
        ("ETHUSDT", _up_swings(), 0.95),
        ("BTCUSDT", _up_swings(), 0.90),
        ("ADAUSDT", _flat_ohlc(), 0.70),
    )
    btc_start = 0
    for symbol, bars, confidence in plans:
        rows, start = _ohlc_rows(symbol, bars, last_close_ms=day)
        upsert_market_technicals(conn, rows)
        _seed_analysis(
            conn,
            symbol=symbol,
            action="long",
            confidence=confidence,
            invalidation=99.0,
            ts=day - 60_000,
        )
        if symbol == "BTCUSDT":
            btc_start = start
    created = btc_start - FOUR_H_MS
    insert_signal(
        conn,
        _stored_signal(leverage=3, stop="90", created_at_ms=created),
        status="sent",
        created_at_ms=created,
        expires_at_ms=created + 1,
        sent_at_ms=created,
    )


def _competition_futures() -> FakeFutures:
    symbols = ("ETHUSDT", "BTCUSDT", "ADAUSDT")
    return FakeFutures(
        balance=Decimal("10000"),
        available=Decimal("10000"),
        marks={symbol: Decimal("100") for symbol in symbols},
        steps={symbol: Decimal("0.001") for symbol in symbols},
        ticks={symbol: Decimal("0.01") for symbol in symbols},
    )


def _sizing_rows(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [tuple(row) for row in conn.execute(_SIZING_SQL)]


def _send_view(
    calls: list[tuple[str, object]],
    created: list[dict[str, object]],
) -> tuple[tuple[str, ...], tuple[tuple[tuple[str, bool], ...], ...]]:
    texts: list[str] = []
    markups: list[tuple[tuple[str, bool], ...]] = []
    for (text, markup), item in zip(calls, created, strict=True):
        texts.append(text)
        assert isinstance(markup, dict)
        buttons = tuple(
            (str(button["text"]), button["callback_data"] == item["id"])
            for row in markup["inline_keyboard"]
            for button in row
        )
        markups.append(buttons)
    return tuple(texts), tuple(markups)


def _drive_competition(
    path: Path,
) -> tuple[list[tuple[str, object]], dict[str, object], list[tuple[object, ...]]]:
    conn = open_db(path)
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    _seed_competition(conn, day)
    sender = _Capture()
    payload = run_assist_signals(conn, futures=_competition_futures(), now_ms_value=day, send=sender)
    rows = _sizing_rows(conn)
    conn.close()
    return sender.calls, payload, rows


def test_full_gates_do_not_change_a_successful_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "off")
    off_calls, off_payload, off_rows = _drive_competition(tmp_path / "off.db")
    assert _gate_lines(caplog) == []
    assert not any(record.levelno == logging.INFO for record in _trader_records(caplog))

    caplog.clear()
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "shadow")
    shadow_calls, shadow_payload, shadow_rows = _drive_competition(tmp_path / "shadow.db")
    off_created = off_payload["created"]
    shadow_created = shadow_payload["created"]
    assert isinstance(off_created, list)
    assert isinstance(shadow_created, list)
    assert _send_view(off_calls, off_created) == _send_view(shadow_calls, shadow_created)
    assert off_rows == shadow_rows
    assert off_payload["skipped"] == shadow_payload["skipped"]
    assert [text.split("\n", 1)[0] for text, _markup in shadow_calls] == [
        "🔺 ETHUSDT · LONG (4h)",
        "🔺 BTCUSDT · LONG (4h)",
    ]
    sent = [row for row in off_rows if row[15] is not None]
    assert {row[0] for row in sent} == {"ETHUSDT", "BTCUSDT"}
    assert {row[7] for row in sent} == {2}
    assert {row[12] for row in sent} == {1}
    assert {row[3] for row in sent} == {99.0}
    lines = {str(line["symbol"]): line for line in _gate_lines(caplog)}
    assert set(lines) == {"ETHUSDT", "BTCUSDT", "ADAUSDT"}
    assert lines["ETHUSDT"]["passed"] is True
    assert "mutex_ok" in lines["ETHUSDT"]["codes"]
    assert "insufficient_bars" not in lines["ETHUSDT"]["codes"]
    assert lines["BTCUSDT"]["passed"] is False
    assert "mutex_majors" in lines["BTCUSDT"]["codes"]
    assert "reprice_keep_original" in lines["BTCUSDT"]["codes"]
    assert lines["ADAUSDT"]["passed"] is False
    assert "adx_skip" in lines["ADAUSDT"]["codes"]
    assert "insufficient_bars" not in lines["ADAUSDT"]["codes"]
    for line in lines.values():
        assert line["null_reasons"]["structure_stop"] == "no_1h_bars"  # type: ignore[index]
        assert line["null_reasons"]["atr_ratio"] == "insufficient_bars"  # type: ignore[index]
        assert isinstance(line["symbol_open"], bool)
        assert isinstance(line["risk_cap"], dict)
        assert line["risk_cap"]["cap_pct"] == 6  # type: ignore[index]
        assert line["risk_cap"]["over_cap"] is False  # type: ignore[index]
        assert "balance" not in json.dumps(line)

    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("gates down")

    monkeypatch.setattr("jarvise_trader.coin_trend_gates.evaluate_cards", explode)
    caplog.clear()
    caplog.set_level(logging.ERROR, logger="jarvise_trader.coin_trend_gates")
    broken_calls, broken_payload, broken_rows = _drive_competition(tmp_path / "boom.db")
    broken_created = broken_payload["created"]
    assert isinstance(broken_created, list)
    assert _send_view(off_calls, off_created) == _send_view(broken_calls, broken_created)
    assert off_rows == broken_rows
    assert off_payload["skipped"] == broken_payload["skipped"]
    assert any("coin_trend_gates shadow failed" in record.message for record in caplog.records)
