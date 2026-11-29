"""Shadow logging, read-only loads, and card invariance."""

from __future__ import annotations

import json
import logging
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
    OhlcBars,
    _as_float,
    _as_int,
    _quick_opens,
    closed_before,
    coin_trend_env,
    load_4h_ohlc,
    shadow_log_scan,
)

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

    assert _quick_opens(_TupleConn()) == (("ETHUSDT", "short"),)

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
    loaded = load_4h_ohlc(conn, "btcusdt", limit=10)
    assert loaded.open_ms == (start, start + FOUR_H_MS)
    assert loaded.close == (1.5, 2.0)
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
        now_ms=start,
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
            "codes",
            "confidence",
            "ema50",
            "ema_slope",
            "gated_leverage",
            "gated_stop",
            "minus_di",
            "passed",
            "plus_di",
            "score",
            "side",
            "sr_level",
            "structure",
            "symbol",
        }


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
