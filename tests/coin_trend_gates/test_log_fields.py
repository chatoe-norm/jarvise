"""Log-only coin-trend fields. They do not change passed or codes."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
from tests.jarvise_trader_s1.locked_defaults import clear_live_env
from tests.test_assist import FakeFutures, _ms_bangkok, _seed_analysis

from jarvise_assist.signals import run_assist_morning, scan_signal_candidates
from jarvise_assist.sizing import SizedSignal
from jarvise_assist.store import insert_signal, write_settings
from jarvise_ingest.db import open_db, upsert_market_technicals
from jarvise_trader.coin_trend_gates import (
    FOUR_H_MS,
    ONE_H_MS,
    OhlcBars,
    OpenBook,
    TrendCard,
    _mutex_opens,
    _structure_fields,
    _zone_edge,
    bar_limit,
    blank_metrics,
    evaluate_cards,
    gate_config,
    load_1h_ohlc,
    load_4h_ohlc,
    metric_bar_limit,
    read_open_book,
    shadow_log_scan,
    shadow_metrics,
    structure_label,
)
from jarvise_trader.indicators import atr, ema
from jarvise_trader.settings import load_trader_settings


@pytest.fixture(autouse=True)
def _strip_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)


def _config(**overrides: object):
    config = gate_config(load_trader_settings(None, quiet=True))
    if not overrides:
        return config
    return replace(config, **overrides)  # type: ignore[arg-type]


def _bars(high: list[float], low: list[float], close: list[float]) -> OhlcBars:
    return OhlcBars(tuple(high), tuple(low), tuple(close))


def _card(
    bars: OhlcBars,
    *,
    side: str = "long",
    entry: float = 100.0,
    stop: float = 90.0,
    loss: Decimal | None = Decimal("6"),
    symbol: str = "BTCUSDT",
) -> TrendCard:
    return TrendCard(
        symbol=symbol,
        side=side,
        entry=entry,
        stop=stop,
        leverage=2,
        confidence=0.8,
        bars=bars,
        loss_at_stop=loss,
    )


def _flat(n: int, *, high: float = 11.0, low: float = 9.0, close: float = 10.0) -> OhlcBars:
    return _bars([high] * n, [low] * n, [close] * n)


def _metrics(
    bars: OhlcBars,
    *,
    bars_1h: OhlcBars | None = None,
    book: OpenBook | None = None,
    balance: Decimal | float | None = Decimal("100"),
    **overrides: object,
):
    config = _config(**overrides)
    card = overrides.pop("card", None)
    if card is None:
        card = _card(bars, loss=Decimal("6"))
    return shadow_metrics(
        card,
        config,
        bars_1h=OhlcBars((), (), ()) if bars_1h is None else bars_1h,
        book=book if book is not None else OpenBook(frozenset(), Decimal(0), True),
        balance=balance,
    )


def _peaks(level_a: float, level_b: float | None = None) -> OhlcBars:
    high = [10.0] * 16
    high[4] = level_a
    if level_b is not None:
        high[10] = level_b
    low = [8.0] * 16
    close = [9.0] * 16
    return _bars(high, low, close)


def _troughs(level_a: float, level_b: float | None = None) -> OhlcBars:
    low = [90.0] * 16
    low[4] = level_a
    if level_b is not None:
        low[10] = level_b
    high = [92.0] * 16
    close = [91.0] * 16
    return _bars(high, low, close)


def _level(lo: float, hi: float):
    from jarvise_trader.coin_trend_gates import _Level

    return _Level(lo=lo, hi=hi, last_index=0)


def test_atr_ratio_mean_hole_and_zero() -> None:
    steady = _metrics(_flat(8), atr_period=1, atr_avg_window=3, ema_fast_period=2)
    assert steady.atr_ratio == pytest.approx(1.0)
    assert "atr_ratio" not in dict(steady.null_reasons)

    wide = [11.0] * 8
    wide[-1] = 20.0
    rising = _metrics(_bars(wide, [9.0] * 8, [10.0] * 8), atr_period=1, atr_avg_window=3, ema_fast_period=2)
    assert rising.atr_ratio is not None and rising.atr_ratio > 1

    short = _metrics(_flat(4), atr_period=14, atr_avg_window=3, ema_fast_period=2)
    assert short.atr_ratio is None
    assert dict(short.null_reasons)["atr_ratio"] == "insufficient_bars"

    zero = _metrics(_flat(8, high=10, low=10, close=10), atr_period=1, atr_avg_window=3, ema_fast_period=2)
    assert zero.atr_ratio is None
    assert dict(zero.null_reasons)["atr_ratio"] == "atr_avg_zero"
    assert dict(zero.null_reasons)["ema20_dist_atr"] == "atr_zero"

    broken = _metrics(OhlcBars((1.0, 2.0, 3.0), (1.0,), (1.0, 2.0, 3.0)), atr_period=1, atr_avg_window=1)
    assert broken.atr_ratio is None
    assert dict(broken.null_reasons)["atr_ratio"] == "insufficient_bars"


def test_ema_distance_is_signed_and_uses_the_last_bar() -> None:
    close = [float(index) for index in range(1, 9)]
    bars = _bars([value + 1 for value in close], [value - 1 for value in close], close)
    metrics = _metrics(bars, atr_period=1, atr_avg_window=3, ema_fast_period=3)
    last_ema = ema(close, 3)[-1]
    last_atr = atr(bars.high, bars.low, bars.close, 1)[-1]
    assert last_ema is not None and last_atr is not None
    assert metrics.ema20_dist_atr == pytest.approx((close[-1] - last_ema) / last_atr)
    assert metrics.ema20_dist_atr is not None and metrics.ema20_dist_atr > 0

    dropped = close[:-1] + [close[-2] - 5]
    down = _metrics(
        _bars([value + 1 for value in dropped], [value - 1 for value in dropped], dropped),
        atr_period=1,
        atr_avg_window=3,
        ema_fast_period=3,
    )
    assert down.ema20_dist_atr is not None and down.ema20_dist_atr < 0

    missing = _metrics(_flat(4), ema_fast_period=20, atr_period=1, atr_avg_window=2)
    assert missing.ema20_dist_atr is None
    assert dict(missing.null_reasons)["ema20_dist_atr"] == "insufficient_bars"
    bad_period = _metrics(_flat(8), ema_fast_period=0, atr_period=1, atr_avg_window=3)
    assert dict(bad_period.null_reasons)["ema20_dist_atr"] == "insufficient_bars"


def _swing_lows(last: float) -> OhlcBars:
    low = [5.0, 5.0, 1.0, 5.0, 5.0, last, 5.0, 5.0]
    high = [value + 2 for value in low]
    close = [value + 1 for value in low]
    return _bars(high, low, close)


def test_structure_stop_uses_the_last_1h_swing_and_nulls_the_bad_cases() -> None:
    bars = _swing_lows(4.0)
    last_atr = atr(bars.high, bars.low, bars.close, 1)[-1]
    assert last_atr is not None
    metrics = shadow_metrics(
        _card(_flat(8), entry=100, stop=90),
        _config(
            atr_period=1, struct_pivot_n_1h=1, struct_stop_atr_mult=0.75, ema_fast_period=2, atr_avg_window=3
        ),
        bars_1h=bars,
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    expected = 4.0 - 0.75 * last_atr
    assert metrics.structure_stop == pytest.approx(expected)
    assert metrics.structure_stop_r == pytest.approx(abs(100 - expected) / 10)
    assert metrics.structure_stop_pct == pytest.approx((expected - 100) / 100 * 100)
    assert "structure_stop" not in dict(metrics.null_reasons)

    wrong = shadow_metrics(
        _card(_flat(8), entry=1, stop=0.5),
        _config(atr_period=1, struct_pivot_n_1h=1, ema_fast_period=2, atr_avg_window=3),
        bars_1h=bars,
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert wrong.structure_stop is None
    assert dict(wrong.null_reasons)["structure_stop"] == "stop_wrong_side"
    assert dict(wrong.null_reasons)["structure_stop_r"] == "stop_wrong_side"

    empty = _metrics(_flat(8), atr_period=1, atr_avg_window=3, ema_fast_period=2)
    assert dict(empty.null_reasons)["structure_stop"] == "no_1h_bars"

    short = shadow_metrics(
        _card(_flat(8)),
        _config(atr_period=1, struct_pivot_n_1h=3, ema_fast_period=2, atr_avg_window=3),
        bars_1h=_flat(4),
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert dict(short.null_reasons)["structure_stop"] == "insufficient_bars"

    bad_side = shadow_metrics(
        _card(_flat(8), side="flat"),
        _config(atr_period=1, struct_pivot_n_1h=1, ema_fast_period=2, atr_avg_window=3),
        bars_1h=bars,
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert dict(bad_side.null_reasons)["structure_stop"] == "bad_side"
    assert dict(bad_side.null_reasons)["target_blocked"] == "bad_side"

    zero_r = shadow_metrics(
        _card(_flat(8), entry=100, stop=100),
        _config(atr_period=1, struct_pivot_n_1h=1, ema_fast_period=2, atr_avg_window=3),
        bars_1h=bars,
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert zero_r.structure_stop is not None
    assert zero_r.structure_stop_r is None
    assert dict(zero_r.null_reasons)["structure_stop_r"] == "zero_r"
    assert dict(zero_r.null_reasons)["target_blocked"] == "zero_r"
    assert "structure_stop" not in dict(zero_r.null_reasons)

    negative = _swing_lows(0.0)
    at_zero = shadow_metrics(
        _card(_flat(8), entry=0, stop=1),
        _config(atr_period=1, struct_pivot_n_1h=1, ema_fast_period=2, atr_avg_window=3),
        bars_1h=negative,
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert at_zero.structure_stop is not None and at_zero.structure_stop < 0
    assert at_zero.structure_stop_pct is None
    assert dict(at_zero.null_reasons)["structure_stop_pct"] == "bad_entry"
    assert at_zero.structure_stop_r is not None

    broken = shadow_metrics(
        _card(_flat(8)),
        _config(atr_period=0, struct_pivot_n_1h=1, ema_fast_period=2, atr_avg_window=3),
        bars_1h=_flat(6),
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert dict(broken.null_reasons)["structure_stop"] == "insufficient_bars"


def test_target_blocked_is_exclusive_at_2r_and_needs_two_touches() -> None:
    """Exactly entry ± 2R does not block. A level strictly inside does.

    ``target_blocked`` true means a level is in the way. The logged price is
    the near edge (the side first touched from entry).
    """
    common = dict(
        atr_period=1, atr_avg_window=3, ema_fast_period=2, pivot_n=2, sr_buffer_atr=0.0, sr_lookback=60
    )
    book = OpenBook(frozenset(), Decimal(0), True)
    config = _config(**common)

    def run(
        level_a: float, level_b: float | None, *, side: str = "long", entry: float = 100, stop: float = 90
    ):
        return shadow_metrics(
            _card(_peaks(level_a, level_b), side=side, entry=entry, stop=stop),
            config,
            bars_1h=OhlcBars((), (), ()),
            book=book,
            balance=Decimal("100"),
        )

    at_far = run(120, 120)
    assert at_far.target_blocked is False
    assert at_far.target_blocked_level is None
    assert "target_blocked" not in dict(at_far.null_reasons)

    inside = run(119, 119)
    assert inside.target_blocked is True
    assert inside.target_blocked_level == pytest.approx(119)

    at_entry = run(100, 100)
    assert at_entry.target_blocked is False

    beyond = run(121, 121)
    assert beyond.target_blocked is False

    one_touch = run(110, None)
    assert one_touch.target_blocked is False

    nearer = shadow_metrics(
        _card(_peaks(115, 105), entry=100, stop=90),
        _config(**common, target_room_min_touches=1),
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert nearer.target_blocked is True
    assert nearer.target_blocked_level == pytest.approx(105)

    def run_short(level_a: float, level_b: float):
        return shadow_metrics(
            _card(_troughs(level_a, level_b), side="short", entry=100, stop=110),
            config,
            bars_1h=OhlcBars((), (), ()),
            book=book,
            balance=Decimal("100"),
        )

    short = run_short(81, 81)
    assert short.target_blocked is True
    assert short.target_blocked_level == pytest.approx(81)
    exact_short = run_short(80, 80)
    assert exact_short.target_blocked is False

    no_room = shadow_metrics(
        _card(_peaks(110, 110)),
        _config(**common, target_room_r=0),
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert no_room.target_blocked is False

    no_atr = shadow_metrics(
        _card(_flat(4)),
        _config(atr_period=14, pivot_n=2),
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert no_atr.target_blocked is None
    assert dict(no_atr.null_reasons)["target_blocked"] == "insufficient_bars"
    assert dict(no_atr.null_reasons)["target_blocked_level"] == "insufficient_bars"

    bad_pivot = shadow_metrics(
        _card(_flat(8)),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2, pivot_n=0),
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert dict(bad_pivot.null_reasons)["target_blocked"] == "insufficient_bars"
    assert dict(bad_pivot.null_reasons)["nearest_sr"] == "insufficient_bars"


def test_nearest_sr_picks_the_closer_level_and_breaks_ties() -> None:
    low = [99.0] * 12
    high = [101.0] * 12
    low[3] = 90.0
    high[8] = 110.0
    close = [100.0] * 12
    bars = _bars(high, low, close)
    config = _config(
        atr_period=1, atr_avg_window=3, ema_fast_period=2, pivot_n=1, sr_buffer_atr=0.0, sr_lookback=60
    )
    book = OpenBook(frozenset(), Decimal(0), True)
    tied = shadow_metrics(
        _card(bars, entry=100, stop=90),
        config,
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert tied.nearest_sr is not None
    assert tied.nearest_sr.side == "support"
    assert tied.nearest_sr.price == pytest.approx(90)
    assert tied.nearest_sr.dist_pct == pytest.approx(10)
    last_atr = atr(bars.high, bars.low, bars.close, 1)[-1]
    assert last_atr is not None
    assert tied.nearest_sr.dist_atr == pytest.approx(10 / last_atr)

    low[3] = 70.0
    high[8] = 105.0
    nearer = shadow_metrics(
        _card(_bars(high, low, close), entry=100, stop=90),
        config,
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert nearer.nearest_sr is not None
    assert nearer.nearest_sr.side == "resistance"
    assert nearer.nearest_sr.price == pytest.approx(105)

    zone_high = [90.0] * 12
    zone_high[3] = 95.0
    zone_high[8] = 105.0
    inside = shadow_metrics(
        _card(_bars(zone_high, [88.0] * 12, [89.0] * 12), entry=100, stop=90),
        _config(
            atr_period=1,
            atr_avg_window=3,
            ema_fast_period=2,
            pivot_n=1,
            sr_buffer_atr=20.0,
            sr_lookback=60,
            sr_min_touches=2,
        ),
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert inside.nearest_sr is not None
    assert inside.nearest_sr.dist_atr == pytest.approx(0)
    assert inside.nearest_sr.dist_pct == pytest.approx(0)
    assert inside.nearest_sr.side == "resistance"

    none = _metrics(_flat(8), atr_period=1, atr_avg_window=3, ema_fast_period=2, pivot_n=2)
    assert none.nearest_sr is None
    assert dict(none.null_reasons)["nearest_sr"] == "no_sr_level"

    zero = _metrics(_flat(8, high=10, low=10, close=10), atr_period=1, atr_avg_window=3, ema_fast_period=2)
    assert dict(zero.null_reasons)["nearest_sr"] == "atr_zero"

    at_zero = shadow_metrics(
        _card(bars, entry=0, stop=-1),
        config,
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert at_zero.nearest_sr is None
    assert dict(at_zero.null_reasons)["nearest_sr"] == "bad_entry"

    assert _zone_edge(_level(90, 90), 100) == 90
    assert _zone_edge(_level(110, 110), 100) == 110
    assert _zone_edge(_level(105, 115), 110) == 105
    assert _zone_edge(_level(105, 115), 112) == 115

    empty = shadow_metrics(
        _card(OhlcBars((), (), ())),
        _config(),
        bars_1h=OhlcBars((), (), ()),
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    reasons = dict(empty.null_reasons)
    assert reasons["atr_ratio"] == "insufficient_bars"
    assert reasons["ema20_dist_atr"] == "insufficient_bars"
    assert reasons["target_blocked"] == "insufficient_bars"
    assert reasons["nearest_sr"] == "insufficient_bars"
    assert reasons["structure_stop"] == "no_1h_bars"


def test_account_fields_and_the_cap_boundary() -> None:
    book = OpenBook(frozenset({"ETHUSDT"}), Decimal("10"), True)
    over = shadow_metrics(
        _card(_flat(8), loss=Decimal("6"), symbol="BTCUSDT"),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2, risk_cap_pct=6),
        bars_1h=OhlcBars((), (), ()),
        book=book,
        balance=Decimal("100"),
    )
    assert over.symbol_open is False
    assert over.risk_cap is not None
    assert over.risk_cap.open_risk_pct == pytest.approx(10)
    assert over.risk_cap.card_risk_pct == pytest.approx(6)
    assert over.risk_cap.total_pct == pytest.approx(16)
    assert over.risk_cap.cap_pct == pytest.approx(6)
    assert over.risk_cap.over_cap is True

    exact = shadow_metrics(
        _card(_flat(8), loss=Decimal("6"), symbol="ethusdt"),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2, risk_cap_pct=6),
        bars_1h=OhlcBars((), (), ()),
        book=OpenBook(frozenset({"ETHUSDT"}), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert exact.symbol_open is True
    assert exact.risk_cap is not None
    assert exact.risk_cap.total_pct == pytest.approx(6)
    assert exact.risk_cap.over_cap is False

    missing_book = shadow_metrics(
        _card(_flat(8)),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2),
        bars_1h=OhlcBars((), (), ()),
        book=None,
        balance=Decimal("100"),
    )
    assert missing_book.symbol_open is None
    assert missing_book.risk_cap is None
    assert dict(missing_book.null_reasons)["symbol_open"] == "account_data_unavailable"
    assert dict(missing_book.null_reasons)["risk_cap"] == "account_data_unavailable"

    no_balance = shadow_metrics(
        _card(_flat(8)),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2),
        bars_1h=OhlcBars((), (), ()),
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=None,
    )
    assert no_balance.symbol_open is False
    assert dict(no_balance.null_reasons)["risk_cap"] == "account_data_unavailable"

    no_loss = shadow_metrics(
        _card(_flat(8), loss=None),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2),
        bars_1h=OhlcBars((), (), ()),
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert dict(no_loss.null_reasons)["risk_cap"] == "card_risk_missing"

    unknown = shadow_metrics(
        _card(_flat(8)),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2),
        bars_1h=OhlcBars((), (), ()),
        book=OpenBook(frozenset({"BTCUSDT"}), Decimal(0), False),
        balance=Decimal("100"),
    )
    assert unknown.symbol_open is True
    assert dict(unknown.null_reasons)["risk_cap"] == "account_data_unavailable"

    bad_cap = shadow_metrics(
        _card(_flat(8)),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2, risk_cap_pct=float("nan")),
        bars_1h=OhlcBars((), (), ()),
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("100"),
    )
    assert dict(bad_cap.null_reasons)["risk_cap"] == "account_data_unavailable"

    nan_balance = shadow_metrics(
        _card(_flat(8)),
        _config(atr_period=1, atr_avg_window=3, ema_fast_period=2),
        bars_1h=OhlcBars((), (), ()),
        book=OpenBook(frozenset(), Decimal(0), True),
        balance=Decimal("NaN"),
    )
    assert dict(nan_balance.null_reasons)["risk_cap"] == "account_data_unavailable"


class _Rows:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def fetchall(self) -> list[object]:
        return list(self._rows)


class _BookConn:
    def __init__(self, tables: dict[str, list[object]]) -> None:
        self.tables = tables

    def execute(self, sql: str, _params: object = None) -> _Rows:
        if "assist_quick_trade" in sql:
            return _Rows(self.tables.get("quick", []))
        if "assist_real_trade" in sql:
            return _Rows(self.tables.get("real", []))
        if "assist_signal" in sql:
            return _Rows(self.tables.get("signal", []))
        raise AssertionError(sql)


def test_open_book_reads_local_rows_without_double_counting(tmp_path) -> None:
    existing = [
        SimpleNamespace(symbol="  btcusdt ", risk_usdt=Decimal("10")),
        SimpleNamespace(symbol=None, risk_usdt=Decimal("99")),
        SimpleNamespace(symbol="SOLUSDT", risk_usdt=Decimal("-1")),
    ]
    quick = [{"symbol": "BTCUSDT", "risk_usdt": 99}, {"symbol": "ETHUSDT", "risk_usdt": 5}, ("tuple",)]
    real = [{"symbol": "XRPUSDT", "loss_at_stop": 7}, {"symbol": "", "loss_at_stop": 3}]
    signals = [{"symbol": "ADAUSDT"}]
    book = read_open_book(
        _BookConn({"quick": quick, "real": real, "signal": signals}),
        existing,
        now_ms=1,
    )
    assert book is not None
    assert book.risk_known is False
    assert "BTCUSDT" in book.symbols
    assert "ETHUSDT" in book.symbols
    assert "ADAUSDT" in book.symbols
    assert "XRPUSDT" in book.symbols

    known = read_open_book(
        _BookConn(
            {
                "quick": [{"symbol": "ETHUSDT", "risk_usdt": 5}, {"symbol": "BTCUSDT", "risk_usdt": 99}],
                "real": [{"symbol": "XRPUSDT", "loss_at_stop": 7}],
                "signal": [{"symbol": "ADAUSDT", "side": "long", "loss_at_stop": 4}],
            }
        ),
        [SimpleNamespace(symbol="BTCUSDT", risk_usdt=Decimal("10"))],
        now_ms=1,
    )
    assert known is not None and known.risk_known is True
    assert known.open_risk_usdt == Decimal("26")
    assert "ADAUSDT" in known.symbols

    null_risk = read_open_book(
        _BookConn({"quick": [{"symbol": "ETHUSDT", "risk_usdt": None}], "real": [], "signal": []}),
        [],
        now_ms=1,
    )
    assert null_risk is not None and null_risk.risk_known is False
    assert "ETHUSDT" in null_risk.symbols

    class _Down:
        def execute(self, _sql: str, _params: object = None) -> _Rows:
            raise sqlite3.OperationalError("down")

    assert read_open_book(_Down(), [], now_ms=1) is None

    conn = open_db(tmp_path / "book.db")
    conn.execute(
        """
        INSERT INTO assist_quick_trade (id, registration_id, symbol, side, status, risk_usdt)
        VALUES ('q1', 'r1', 'ethusdt', 'LONG', 'open', 4)
        """
    )
    conn.execute(
        """
        INSERT INTO assist_real_trade (symbol, side, entry_order_id, status, updated_at_ms, loss_at_stop)
        VALUES ('XRPUSDT', 'short', 'ord-1', 'open', 1, 3)
        """
    )
    now = 1_700_000_000_000
    insert_signal(
        conn,
        SizedSignal(
            symbol="ADAUSDT",
            side="long",
            entry=Decimal("1"),
            stop=Decimal("0.9"),
            target=Decimal("1.2"),
            qty=Decimal("1"),
            notional=Decimal("1"),
            leverage=2,
            loss_at_stop=Decimal("50"),
            risk_pct=Decimal("1"),
            r_distance=Decimal("0.1"),
            leverage_capped=False,
            uncapped_leverage=2,
            analysis_id="ada",
        ),
        status="held",
        created_at_ms=now,
        expires_at_ms=now + 60_000,
        sent_at_ms=now,
    )
    insert_signal(
        conn,
        SizedSignal(
            symbol="DOGEUSDT",
            side="long",
            entry=Decimal("1"),
            stop=Decimal("0.9"),
            target=Decimal("1.2"),
            qty=Decimal("1"),
            notional=Decimal("1"),
            leverage=2,
            loss_at_stop=Decimal("50"),
            risk_pct=Decimal("1"),
            r_distance=Decimal("0.1"),
            leverage_capped=False,
            uncapped_leverage=2,
            analysis_id="doge",
        ),
        status="sent",
        created_at_ms=now - 10,
        expires_at_ms=now,
        sent_at_ms=now - 10,
    )
    conn.commit()
    stored = read_open_book(conn, [SimpleNamespace(symbol="BTCUSDT", risk_usdt=Decimal("1"))], now_ms=now)
    assert stored is not None and stored.risk_known is True
    assert stored.open_risk_usdt == Decimal("58")
    assert "ADAUSDT" in stored.symbols
    assert "DOGEUSDT" not in stored.symbols
    assert "ETHUSDT" in stored.symbols
    conn.close()


def test_1h_loader_keeps_closed_bars_only(tmp_path) -> None:
    now = 1_700_000_000_000
    conn = open_db(tmp_path / "hour.db")
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "BTCUSDT",
                "timestamp": now - 2 * ONE_H_MS,
                "timeframe": "1h",
                "open": 1,
                "high": 3,
                "low": 1,
                "close": 2,
                "volume": 1,
            },
            {
                "symbol": "BTCUSDT",
                "timestamp": now - ONE_H_MS,
                "timeframe": "1h",
                "open": 2,
                "high": 4,
                "low": 2,
                "close": 3,
                "volume": 1,
            },
            {
                "symbol": "BTCUSDT",
                "timestamp": now - ONE_H_MS + 1_000,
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
        INSERT INTO market_technicals (symbol, timestamp, timeframe, open, high, low, close, volume)
        VALUES
            ('BTCUSDT', ?, '1h', 1, 1, 2, 1, 1),
            ('BTCUSDT', ?, '1h', 1, NULL, 1, 1, 1)
        """,
        (now - 3 * ONE_H_MS, now - 4 * ONE_H_MS),
    )
    conn.commit()
    loaded = load_1h_ohlc(conn, "btcusdt", limit=10, now_ms=now)
    assert loaded.close == (2.0, 3.0)
    assert loaded.open_ms[-1] == now - ONE_H_MS
    conn.close()

    class _Boom:
        def execute(self, _sql: str, _params: object = None) -> None:
            raise sqlite3.OperationalError("missing")

    assert load_1h_ohlc(_Boom(), "BTCUSDT", limit=10, now_ms=now).close == ()


def test_log_fields_do_not_change_gate_codes() -> None:
    card = _card(_flat(30), entry=10, stop=9)
    base = evaluate_cards([card], load_trader_settings(None, quiet=True))[0]
    other = evaluate_cards(
        [card],
        load_trader_settings(
            {
                "HERMES_COIN_TREND_RISK_CAP_PCT": "1",
                "HERMES_COIN_TREND_ATR_AVG_WINDOW": "10",
                "HERMES_COIN_TREND_TARGET_ROOM_R": "1",
                "HERMES_COIN_TREND_EMA_FAST_PERIOD": "8",
            },
            quiet=True,
        ),
    )[0]
    assert base.codes == other.codes
    assert base.passed == other.passed
    assert base.adx == other.adx
    assert base.plus_di == other.plus_di
    assert base.minus_di == other.minus_di


def test_a_log_field_crash_still_logs_the_verdict(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("log fields")

    monkeypatch.setattr("jarvise_trader.coin_trend_gates.shadow_metrics", explode)
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")

    class _Conn:
        def execute(self, sql: str, _params: object = None) -> _Rows:
            if "market_technicals" in sql:
                return _Rows([])
            raise sqlite3.OperationalError(sql)

    shadow_log_scan(
        _Conn(),
        candidates=[
            SimpleNamespace(sized=None),
            SimpleNamespace(
                sized=SimpleNamespace(
                    symbol="BTCUSDT",
                    side="long",
                    entry=Decimal("100"),
                    stop=Decimal("90"),
                    leverage=2,
                ),
                confidence=0.8,
            ),
        ],
        existing=[],
        now_ms=1,
        env={},
    )
    import json

    lines = [
        json.loads(record.message.removeprefix("coin_trend_gates "))
        for record in caplog.records
        if record.message.startswith("coin_trend_gates {")
    ]
    assert len(lines) == 2
    line = lines[1]
    assert "insufficient_bars" in line["codes"]
    assert line["passed"] is False
    assert line["adx"] is None
    assert line["plus_di"] is None
    assert line["minus_di"] is None
    assert set(line["null_reasons"].values()) == {"compute_failed"}
    assert set(lines[0]["null_reasons"].values()) == {"compute_failed"}
    assert blank_metrics().atr_ratio is None


_GATE_KEYS = (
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
)


def _lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return [
        json.loads(record.message.removeprefix("coin_trend_gates "))
        for record in caplog.records
        if record.message.startswith("coin_trend_gates {")
    ]


def _closed_rows(
    symbol: str,
    timeframe: str,
    bar_ms: int,
    count: int,
    now: int,
    *,
    high: list[float],
    low: list[float],
    close: list[float],
) -> list[dict[str, object]]:
    last_open = now - bar_ms
    start = last_open - (count - 1) * bar_ms
    rows: list[dict[str, object]] = []
    for index in range(count):
        rows.append(
            {
                "symbol": symbol,
                "timestamp": start + index * bar_ms,
                "timeframe": timeframe,
                "open": close[index],
                "high": high[index],
                "low": low[index],
                "close": close[index],
                "volume": 1.0,
            }
        )
    return rows


def _flat_rows(symbol: str, timeframe: str, bar_ms: int, count: int, now: int) -> list[dict[str, object]]:
    return _closed_rows(
        symbol,
        timeframe,
        bar_ms,
        count,
        now,
        high=[11.0] * count,
        low=[9.0] * count,
        close=[10.0] * count,
    )


def _hour_swing_rows(symbol: str, now: int, count: int = 40) -> list[dict[str, object]]:
    low = [5.0] * count
    low[20] = 1.0
    high = [value + 2.0 for value in low]
    close = [value + 1.0 for value in low]
    return _closed_rows(symbol, "1h", ONE_H_MS, count, now, high=high, low=low, close=close)


def _park(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    side: str,
    loss: str,
    now: int,
    status: str,
) -> None:
    insert_signal(
        conn,
        SizedSignal(
            symbol=symbol,
            side=side,
            entry=Decimal("100"),
            stop=Decimal("90"),
            target=Decimal("120"),
            qty=Decimal("1"),
            notional=Decimal("100"),
            leverage=2,
            loss_at_stop=Decimal(loss),
            risk_pct=Decimal("1"),
            r_distance=Decimal("10"),
            leverage_capped=False,
            uncapped_leverage=2,
            analysis_id=symbol.lower(),
        ),
        status=status,
        created_at_ms=now - 60_000,
        expires_at_ms=now + 3_600_000,
        sent_at_ms=now - 60_000,
    )


def _null_price(conn: sqlite3.Connection, symbol: str, timeframe: str, timestamp: int) -> None:
    conn.execute(
        """
        UPDATE market_technicals
        SET high=NULL
        WHERE symbol=? AND timeframe=? AND timestamp=?
        """,
        (symbol, timeframe, timestamp),
    )
    conn.commit()


def test_sent_held_risk_is_counted_unless_the_card_replaces_it(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """$4 still open plus a $3 card on a $100 wallet is 7 percent, over a 6 percent cap."""
    now = 1_700_000_000_000
    conn = open_db(tmp_path / "risk.db")
    _park(conn, symbol="ETHUSDT", side="long", loss="4", now=now, status="sent")
    _park(conn, symbol="BTCUSDT", side="LONG", loss="9", now=now, status="held")
    conn.commit()
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(
        conn,
        candidates=[
            SimpleNamespace(
                sized=SimpleNamespace(
                    symbol="BTCUSDT",
                    side="long",
                    entry=Decimal("100"),
                    stop=Decimal("90"),
                    leverage=2,
                    loss_at_stop=Decimal("3"),
                ),
                confidence=0.8,
            )
        ],
        existing=[],
        now_ms=now,
        env={},
        balance=Decimal("100"),
    )
    line = _lines(caplog)[0]
    assert line["symbol_open"] is True
    risk = line["risk_cap"]
    assert isinstance(risk, dict)
    assert risk["open_risk_pct"] == 4
    assert risk["card_risk_pct"] == 3
    assert risk["total_pct"] == 7
    assert risk["cap_pct"] == 6
    assert risk["over_cap"] is True

    deduped = read_open_book(
        conn,
        [SimpleNamespace(symbol="ETHUSDT", side="long", risk_usdt=Decimal("4"))],
        now_ms=now,
    )
    assert deduped is not None and deduped.risk_known is True
    # Existing already holds ETH's 4. The ETH signal is not added again. BTC's 9 is.
    assert deduped.open_risk_usdt == Decimal("13")

    replaced = read_open_book(conn, [], now_ms=now, replacing=("btcusdt", "Long"))
    assert replaced is not None and replaced.risk_known is True
    assert replaced.open_risk_usdt == Decimal("4")
    assert "BTCUSDT" in replaced.symbols

    blank = read_open_book(
        _BookConn(
            {
                "quick": [],
                "real": [],
                "signal": [
                    {"symbol": "  ", "side": "long", "loss_at_stop": 5},
                    ("tuple",),
                    {"symbol": "XRPUSDT", "side": None, "loss_at_stop": -2},
                    {"symbol": "SOLUSDT", "side": "short", "loss_at_stop": None},
                ],
            }
        ),
        [],
        now_ms=now,
    )
    assert blank is not None and blank.risk_known is False
    assert blank.open_risk_usdt == Decimal("0")
    assert "XRPUSDT" in blank.symbols
    assert "SOLUSDT" in blank.symbols
    conn.close()


def test_morning_and_on_demand_count_sent_risk_that_existing_omits(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "shadow")
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    morning = _ms_bangkok(2026, 10, 27, 8, 0)
    morning_conn = open_db(tmp_path / "morning.db")
    _seed_analysis(
        morning_conn,
        symbol="BTCUSDT",
        action="long",
        confidence=0.8,
        invalidation=90.0,
        ts=morning - 60_000,
    )
    _park(morning_conn, symbol="BTCUSDT", side="long", loss="9", now=morning, status="held")
    _park(morning_conn, symbol="ETHUSDT", side="long", loss="4", now=morning, status="sent")
    morning_conn.commit()
    payload = run_assist_morning(
        morning_conn,
        futures=FakeFutures(
            balance=Decimal("100"),
            marks={"BTCUSDT": Decimal("100")},
            steps={"BTCUSDT": Decimal("0.001")},
        ),
        now_ms_value=morning,
        send=lambda _text: True,
    )
    assert payload["ok"] is True
    morning_line = next(line for line in _lines(caplog) if line["symbol"] == "BTCUSDT")
    morning_risk = morning_line["risk_cap"]
    assert isinstance(morning_risk, dict)
    assert morning_risk["open_risk_pct"] == 4
    morning_conn.close()

    caplog.clear()
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    demand_conn = open_db(tmp_path / "demand.db")
    _seed_analysis(
        demand_conn,
        symbol="BTCUSDT",
        action="long",
        confidence=0.8,
        invalidation=90.0,
        ts=now - 60_000,
    )
    _park(demand_conn, symbol="BTCUSDT", side="long", loss="9", now=now, status="sent")
    _park(demand_conn, symbol="ETHUSDT", side="long", loss="4", now=now, status="sent")
    demand_conn.commit()
    scan = scan_signal_candidates(
        demand_conn,
        futures=FakeFutures(
            balance=Decimal("100"),
            marks={"BTCUSDT": Decimal("100")},
            steps={"BTCUSDT": Decimal("0.001")},
        ),
        now_ms=now,
        persist=False,
        on_demand=True,
    )
    assert [idea.symbol for idea in scan["existing"]] == []
    demand_line = next(line for line in _lines(caplog) if line["symbol"] == "BTCUSDT")
    demand_risk = demand_line["risk_cap"]
    assert isinstance(demand_risk, dict)
    assert demand_risk["open_risk_pct"] == 4
    demand_conn.close()


def test_log_settings_do_not_change_the_gate_series(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A longer ATR window would see HH+HL. The gates still see the last 150 bars."""
    now = 1_700_000_000_000
    count = 400
    high = [8.0] * count
    low = [7.0] * count
    high[104], high[112] = 10.0, 14.0
    low[108], low[116] = 4.0, 6.0
    close = [(bar_high + bar_low) / 2 for bar_high, bar_low in zip(high, low, strict=True)]
    conn = open_db(tmp_path / "window.db")
    upsert_market_technicals(
        conn,
        _closed_rows("SOLUSDT", "4h", FOUR_H_MS, count, now, high=high, low=low, close=close),
    )
    conn.commit()
    short = load_4h_ohlc(conn, "SOLUSDT", limit=150, now_ms=now)
    long = load_4h_ohlc(conn, "SOLUSDT", limit=314, now_ms=now)
    assert structure_label(short.high, short.low, 2) == "missing"
    assert structure_label(long.high, long.low, 2) == "HH+HL"
    base = gate_config(load_trader_settings(None, quiet=True))
    wide = gate_config(
        load_trader_settings(
            {
                "HERMES_COIN_TREND_ATR_AVG_WINDOW": "300",
                "HERMES_COIN_TREND_EMA_FAST_PERIOD": "200",
            },
            quiet=True,
        )
    )
    assert bar_limit(base) == bar_limit(wide) == 150
    assert metric_bar_limit(base) == 150
    assert metric_bar_limit(wide) == 314
    candidate = SimpleNamespace(
        sized=SimpleNamespace(
            symbol="SOLUSDT",
            side="long",
            entry=Decimal("8"),
            stop=Decimal("7"),
            leverage=2,
            loss_at_stop=Decimal("1"),
        ),
        confidence=0.8,
    )
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(conn, candidates=[candidate], existing=[], now_ms=now, env={}, balance=Decimal("100"))
    narrow_line = _lines(caplog)[0]
    caplog.clear()
    shadow_log_scan(
        conn,
        candidates=[candidate],
        existing=[],
        now_ms=now,
        env={
            "HERMES_COIN_TREND_ATR_AVG_WINDOW": "300",
            "HERMES_COIN_TREND_EMA_FAST_PERIOD": "200",
        },
        balance=Decimal("100"),
    )
    wide_line = _lines(caplog)[0]
    assert {key: narrow_line[key] for key in _GATE_KEYS} == {key: wide_line[key] for key in _GATE_KEYS}
    assert narrow_line["structure"] == "missing"
    assert narrow_line["passed"] == wide_line["passed"]
    assert narrow_line["codes"] == wide_line["codes"]
    assert narrow_line["score"] == wide_line["score"]
    conn.close()


def test_invalid_latest_and_interior_bars_do_not_become_metrics(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = 1_800_000_000_000
    count = 60
    conn = open_db(tmp_path / "holes.db")
    symbols = ("GOODUSDT", "BAD4USDT", "HOLE4USDT", "BAD1USDT", "HOLE1USDT")
    rows: list[dict[str, object]] = []
    for symbol in symbols:
        rows.extend(_flat_rows(symbol, "4h", FOUR_H_MS, count, now))
        rows.extend(_hour_swing_rows(symbol, now))
    upsert_market_technicals(conn, rows)
    conn.commit()

    def opened(bar_ms: int, series: int, index: int) -> int:
        last_open = now - bar_ms
        start = last_open - (series - 1) * bar_ms
        return start + index * bar_ms

    _null_price(conn, "BAD4USDT", "4h", opened(FOUR_H_MS, count, count - 1))
    _null_price(conn, "HOLE4USDT", "4h", opened(FOUR_H_MS, count, 30))
    _null_price(conn, "BAD1USDT", "1h", opened(ONE_H_MS, 40, 39))
    _null_price(conn, "HOLE1USDT", "1h", opened(ONE_H_MS, 40, 10))

    def candidate(symbol: str) -> SimpleNamespace:
        return SimpleNamespace(
            sized=SimpleNamespace(
                symbol=symbol,
                side="long",
                entry=Decimal("100"),
                stop=Decimal("90"),
                leverage=2,
                loss_at_stop=Decimal("1"),
            ),
            confidence=0.8,
        )

    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(
        conn,
        candidates=[candidate(symbol) for symbol in symbols],
        existing=[],
        now_ms=now,
        env={},
        balance=Decimal("100"),
    )
    by_symbol = {str(line["symbol"]): line for line in _lines(caplog)}
    good = by_symbol["GOODUSDT"]
    assert good["adx"] is not None
    assert "insufficient_bars" not in good["codes"]
    reasons = good["null_reasons"]
    assert isinstance(reasons, dict)
    assert reasons.get("atr_ratio") != "bad_bar"
    assert reasons.get("structure_stop") != "bad_bar"
    assert good["structure_stop"] is not None

    bad4 = by_symbol["BAD4USDT"]
    assert bad4["adx"] is None
    assert "insufficient_bars" in bad4["codes"]
    assert bad4["passed"] is False
    bad4_reasons = bad4["null_reasons"]
    assert isinstance(bad4_reasons, dict)
    assert bad4_reasons["atr_ratio"] == "bad_bar"
    assert bad4_reasons["ema20_dist_atr"] == "bad_bar"
    assert bad4_reasons["nearest_sr"] == "bad_bar"
    assert bad4_reasons["target_blocked"] == "bad_bar"
    assert bad4_reasons.get("structure_stop") != "bad_bar"
    assert bad4["structure_stop"] == good["structure_stop"]

    hole4 = by_symbol["HOLE4USDT"]
    compressed = load_4h_ohlc(conn, "HOLE4USDT", limit=200, now_ms=now)
    expected = evaluate_cards(
        [
            TrendCard(
                symbol="HOLE4USDT",
                side="long",
                entry=100.0,
                stop=90.0,
                leverage=2,
                confidence=0.8,
                bars=compressed,
            )
        ],
        load_trader_settings(None, quiet=True),
    )[0]
    assert list(expected.codes) == hole4["codes"]
    assert expected.passed is hole4["passed"]
    assert expected.structure == hole4["structure"]
    assert hole4["adx"] is not None
    hole4_reasons = hole4["null_reasons"]
    assert isinstance(hole4_reasons, dict)
    assert hole4_reasons["atr_ratio"] == "bad_bar"
    assert hole4_reasons["ema20_dist_atr"] == "bad_bar"
    assert compressed.open_ms[-1] == opened(FOUR_H_MS, count, count - 1)

    for symbol in ("BAD1USDT", "HOLE1USDT"):
        line = by_symbol[symbol]
        assert line["adx"] is not None
        assert "insufficient_bars" not in line["codes"]
        line_reasons = line["null_reasons"]
        assert isinstance(line_reasons, dict)
        assert line_reasons["structure_stop"] == "bad_bar"
        assert line_reasons["structure_stop_r"] == "bad_bar"
        assert line_reasons["structure_stop_pct"] == "bad_bar"
        assert line["structure_stop"] is None
        assert line_reasons.get("atr_ratio") != "bad_bar"
    conn.close()


def _passing_long_rows(symbol: str, now: int) -> list[dict[str, object]]:
    count = 40
    high = [8.0] * count
    low = [7.0] * count
    high[4], high[12] = 10.0, 14.0
    low[8], low[16] = 4.0, 6.0
    close = [(bar_high + bar_low) / 2 for bar_high, bar_low in zip(high, low, strict=True)]
    return _closed_rows(symbol, "4h", FOUR_H_MS, count, now, high=high, low=low, close=close)


def _passing_short_rows(symbol: str, now: int) -> list[dict[str, object]]:
    """Mirror of the passing long swings, so DI favors short and structure is LH+LL."""
    count = 40
    src_high = [8.0] * count
    src_low = [7.0] * count
    src_high[4], src_high[12] = 10.0, 14.0
    src_low[8], src_low[16] = 4.0, 6.0
    center = 30.0
    high = [center - value for value in src_low]
    low = [center - value for value in src_high]
    close = [(bar_high + bar_low) / 2 for bar_high, bar_low in zip(high, low, strict=True)]
    return _closed_rows(symbol, "4h", FOUR_H_MS, count, now, high=high, low=low, close=close)


def _park_eth_both(conn: sqlite3.Connection, now: int, *, loss: str = "2") -> None:
    """Long first, then short. Symbol-only dedup keeps whichever row it sees first."""
    _park(conn, symbol="ETHUSDT", side="long", loss=loss, now=now, status="sent")
    _park(conn, symbol="ETHUSDT", side="short", loss=loss, now=now, status="sent")


def _btc_short_candidate(loss: str = "3") -> SimpleNamespace:
    return SimpleNamespace(
        sized=SimpleNamespace(
            symbol="BTCUSDT",
            side="short",
            entry=Decimal("100"),
            stop=Decimal("110"),
            leverage=2,
            loss_at_stop=Decimal(loss),
        ),
        confidence=0.8,
    )


def _btc_futures() -> FakeFutures:
    return FakeFutures(
        balance=Decimal("1000"),
        marks={"BTCUSDT": Decimal("100")},
        steps={"BTCUSDT": Decimal("0.001")},
    )


def _seed_passing_btc(conn: sqlite3.Connection, now: int, *, held: bool) -> None:
    upsert_market_technicals(conn, _passing_long_rows("BTCUSDT", now))
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="long",
        confidence=0.8,
        invalidation=90.0,
        ts=now - 60_000,
    )
    if held:
        _park(conn, symbol="BTCUSDT", side="long", loss="3", now=now, status="held")
    conn.commit()


def test_morning_and_on_demand_count_outstanding_sent_cards_in_mutex(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpired ETH long sent card fills the one long slot. BTC would otherwise pass."""
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "shadow")
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    morning = _ms_bangkok(2026, 10, 27, 8, 0)
    morning_conn = open_db(tmp_path / "mutex-morning.db")
    _seed_passing_btc(morning_conn, morning, held=True)
    _park(morning_conn, symbol="ETHUSDT", side="long", loss="4", now=morning, status="sent")
    morning_conn.commit()
    payload = run_assist_morning(
        morning_conn,
        futures=_btc_futures(),
        now_ms_value=morning,
        send=lambda _text: True,
    )
    assert payload["ok"] is True
    morning_line = next(line for line in _lines(caplog) if line["symbol"] == "BTCUSDT")
    assert "insufficient_bars" not in morning_line["codes"]
    assert "mutex_majors" in morning_line["codes"]
    assert morning_line["passed"] is False
    morning_conn.close()

    caplog.clear()
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    demand_conn = open_db(tmp_path / "mutex-demand.db")
    _seed_passing_btc(demand_conn, now, held=False)
    _park(demand_conn, symbol="ETHUSDT", side="long", loss="4", now=now, status="sent")
    demand_conn.commit()
    scan = scan_signal_candidates(
        demand_conn,
        futures=_btc_futures(),
        now_ms=now,
        persist=False,
        on_demand=True,
    )
    assert [idea.symbol for idea in scan["existing"]] == []
    demand_line = next(line for line in _lines(caplog) if line["symbol"] == "BTCUSDT")
    assert "insufficient_bars" not in demand_line["codes"]
    assert "mutex_majors" in demand_line["codes"]
    assert demand_line["passed"] is False
    demand_conn.close()


def test_reissue_does_not_mutex_block_its_own_sent_card(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "shadow")
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    conn = open_db(tmp_path / "mutex-replace.db")
    _seed_passing_btc(conn, now, held=False)
    _park(conn, symbol="BTCUSDT", side="long", loss="9", now=now, status="sent")
    conn.commit()
    scan = scan_signal_candidates(
        conn,
        futures=_btc_futures(),
        now_ms=now,
        persist=False,
        on_demand=True,
    )
    assert [idea.symbol for idea in scan["existing"]] == []
    line = next(item for item in _lines(caplog) if item["symbol"] == "BTCUSDT")
    assert "mutex_majors" not in line["codes"]
    assert "mutex_ok" in line["codes"]
    assert line["passed"] is True
    conn.close()


def test_normal_scan_does_not_double_count_a_sent_idea_already_in_existing(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "shadow")
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    now = _ms_bangkok(2026, 11, 17, 16, 0)
    conn = open_db(tmp_path / "mutex-once.db")
    _seed_passing_btc(conn, now, held=False)
    _park(conn, symbol="ETHUSDT", side="long", loss="4", now=now, status="sent")
    conn.commit()
    from jarvise_trader import coin_trend_gates as gates

    captured: list[tuple[tuple[str, str], ...]] = []
    real_eval = gates.evaluate_cards

    def wrapped(cards: object, settings: object, opens: object = ()) -> object:
        first = cards[0]  # type: ignore[index]
        if getattr(first, "confidence", None) != 0.0:
            captured.append(tuple(opens))  # type: ignore[arg-type]
        return real_eval(cards, settings, opens)  # type: ignore[arg-type]

    monkeypatch.setattr(gates, "evaluate_cards", wrapped)
    scan = scan_signal_candidates(
        conn,
        futures=_btc_futures(),
        now_ms=now,
        persist=False,
        on_demand=False,
    )
    assert [idea.symbol for idea in scan["existing"]] == ["ETHUSDT"]
    assert captured
    assert captured[-1].count(("ETHUSDT", "long")) == 1
    line = next(item for item in _lines(caplog) if item["symbol"] == "BTCUSDT")
    assert "mutex_majors" in line["codes"]
    assert line["passed"] is False
    conn.close()


def test_opposite_sides_are_separate_mutex_slots(tmp_path, caplog: pytest.LogCaptureFixture) -> None:
    """ETH long and ETH short both occupy. A symbol-only slot would free the BTC short."""
    now = 1_700_000_000_000
    conn = open_db(tmp_path / "both-sides.db")
    upsert_market_technicals(conn, _passing_short_rows("BTCUSDT", now))
    _park_eth_both(conn, now)
    conn.commit()
    opens = _mutex_opens(conn, [], now_ms=now, replacing=set())
    assert ("ETHUSDT", "long") in opens
    assert ("ETHUSDT", "short") in opens
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(
        conn,
        candidates=[_btc_short_candidate()],
        existing=[],
        now_ms=now,
        env={},
        balance=Decimal("100"),
    )
    line = _lines(caplog)[0]
    assert "insufficient_bars" not in line["codes"]
    assert "di_against" not in line["codes"]
    assert "mutex_majors" in line["codes"]
    assert line["passed"] is False
    conn.close()


def test_opposite_sides_sum_separate_risk(tmp_path, caplog: pytest.LogCaptureFixture) -> None:
    """$2 long plus $2 short plus a $3 card on $100 is 7 percent, over a 6 percent cap."""
    now = 1_700_000_000_000
    conn = open_db(tmp_path / "both-risk.db")
    _park_eth_both(conn, now)
    conn.commit()
    book = read_open_book(conn, [], now_ms=now)
    assert book is not None and book.risk_known is True
    assert book.open_risk_usdt == Decimal("4")
    upsert_market_technicals(conn, _passing_short_rows("BTCUSDT", now))
    conn.commit()
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(
        conn,
        candidates=[_btc_short_candidate("3")],
        existing=[],
        now_ms=now,
        env={},
        balance=Decimal("100"),
    )
    risk = _lines(caplog)[0]["risk_cap"]
    assert isinstance(risk, dict)
    assert risk["open_risk_pct"] == 4
    assert risk["card_risk_pct"] == 3
    assert risk["total_pct"] == 7
    assert risk["cap_pct"] == 6
    assert risk["over_cap"] is True
    conn.close()


def test_same_pair_counts_once_in_mutex_and_risk(tmp_path) -> None:
    """Existing, quick, real, and sent ETH long are one slot and the first dollars."""
    now = 1_700_000_000_000
    conn = open_db(tmp_path / "same-pair.db")
    _park(conn, symbol="ETHUSDT", side="long", loss="5", now=now, status="sent")
    conn.execute(
        """
        INSERT INTO assist_quick_trade (id, registration_id, symbol, side, status, risk_usdt)
        VALUES ('q-eth', 'r-eth', 'ethusdt', 'LONG', 'open', 7)
        """
    )
    conn.execute(
        """
        INSERT INTO assist_real_trade (symbol, side, entry_order_id, status, updated_at_ms, loss_at_stop)
        VALUES ('ETHUSDT', 'long', 'ord-eth', 'open', 1, 9)
        """
    )
    conn.commit()
    existing = [SimpleNamespace(symbol="ethusdt", side="LONG", risk_usdt=Decimal("2"))]
    opens = _mutex_opens(conn, existing, now_ms=now, replacing=set())
    assert opens.count(("ETHUSDT", "long")) == 1
    assert ("ETHUSDT", "short") not in opens
    book = read_open_book(conn, existing, now_ms=now)
    assert book is not None and book.risk_known is True
    assert book.open_risk_usdt == Decimal("2")
    conn.close()


def test_replacing_one_side_keeps_the_other(tmp_path, caplog: pytest.LogCaptureFixture) -> None:
    """Re-issuing ETH long drops that pair only. ETH short still occupies and still costs."""
    now = 1_700_000_000_000
    conn = open_db(tmp_path / "replace-side.db")
    upsert_market_technicals(conn, _passing_long_rows("ETHUSDT", now))
    upsert_market_technicals(conn, _passing_short_rows("BTCUSDT", now))
    _park(conn, symbol="ETHUSDT", side="long", loss="2", now=now, status="sent")
    _park(conn, symbol="ETHUSDT", side="short", loss="2", now=now, status="sent")
    conn.commit()
    opens = _mutex_opens(conn, [], now_ms=now, replacing={("ETHUSDT", "long")})
    assert ("ETHUSDT", "long") not in opens
    assert opens.count(("ETHUSDT", "short")) == 1
    book = read_open_book(conn, [], now_ms=now, replacing=("ethusdt", "Long"))
    assert book is not None and book.risk_known is True
    assert book.open_risk_usdt == Decimal("2")
    assert "ETHUSDT" in book.symbols
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(
        conn,
        candidates=[
            SimpleNamespace(
                sized=SimpleNamespace(
                    symbol="ETHUSDT",
                    side="long",
                    entry=Decimal("100"),
                    stop=Decimal("90"),
                    leverage=2,
                    loss_at_stop=Decimal("1"),
                ),
                confidence=0.8,
            ),
            _btc_short_candidate("3"),
        ],
        existing=[],
        now_ms=now,
        env={},
        balance=Decimal("100"),
    )
    lines = {str(line["symbol"]): line for line in _lines(caplog)}
    eth = lines["ETHUSDT"]
    assert "mutex_majors" not in eth["codes"]
    assert "mutex_ok" in eth["codes"]
    eth_risk = eth["risk_cap"]
    assert isinstance(eth_risk, dict)
    assert eth_risk["open_risk_pct"] == 2
    btc = lines["BTCUSDT"]
    assert "mutex_majors" in btc["codes"]
    assert btc["passed"] is False
    btc_risk = btc["risk_cap"]
    assert isinstance(btc_risk, dict)
    assert btc_risk["open_risk_pct"] == 4
    assert btc_risk["card_risk_pct"] == 3
    assert btc_risk["total_pct"] == 7
    assert btc_risk["over_cap"] is True
    conn.close()


def test_unknown_side_counts_fail_closed(tmp_path) -> None:
    """A side that is not long or short still costs dollars and fills both slots."""
    now = 1_700_000_000_000
    conn = open_db(tmp_path / "unknown-side.db")
    conn.execute(
        """
        INSERT INTO assist_quick_trade (id, registration_id, symbol, side, status, risk_usdt)
        VALUES ('q-flat', 'r-flat', 'ETHUSDT', 'flat', 'open', 3)
        """
    )
    conn.commit()
    existing = [SimpleNamespace(symbol="ETHUSDT", side="long", risk_usdt=Decimal("2"))]
    opens = _mutex_opens(conn, existing, now_ms=now, replacing=set())
    assert ("ETHUSDT", "long") in opens
    assert ("ETHUSDT", "short") in opens
    book = read_open_book(conn, existing, now_ms=now)
    assert book is not None and book.risk_known is True
    assert book.open_risk_usdt == Decimal("5")
    conn.close()


def _seed_passing_btc_short(conn: sqlite3.Connection, now: int, *, held: bool) -> None:
    upsert_market_technicals(conn, _passing_short_rows("BTCUSDT", now))
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="short",
        confidence=0.8,
        invalidation=110.0,
        ts=now - 60_000,
    )
    if held:
        _park(conn, symbol="BTCUSDT", side="short", loss="3", now=now, status="held")
        # The parked helper stores a long stop. A short re-issue must keep a stop above entry.
        conn.execute(
            "UPDATE assist_signal SET stop=110 WHERE symbol='BTCUSDT' AND side='short' AND status='held'"
        )
    conn.commit()


def _btc_short_futures() -> FakeFutures:
    return FakeFutures(
        balance=Decimal("100"),
        marks={"BTCUSDT": Decimal("100")},
        steps={"BTCUSDT": Decimal("0.001")},
    )


def test_morning_and_on_demand_count_opposite_sent_sides(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both ETH sides count on the morning re-issue and on an on-demand scan."""
    monkeypatch.setenv("HERMES_COIN_TREND_GATES_MODE", "shadow")
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    morning = _ms_bangkok(2026, 10, 27, 8, 0)
    morning_conn = open_db(tmp_path / "both-morning.db")
    write_settings(morning_conn, risk_pct=3)
    _seed_passing_btc_short(morning_conn, morning, held=True)
    _park_eth_both(morning_conn, morning)
    morning_conn.commit()
    payload = run_assist_morning(
        morning_conn,
        futures=_btc_short_futures(),
        now_ms_value=morning,
        send=lambda _text: True,
    )
    assert payload["ok"] is True
    morning_line = next(line for line in _lines(caplog) if line["symbol"] == "BTCUSDT")
    assert "insufficient_bars" not in morning_line["codes"]
    assert "di_against" not in morning_line["codes"]
    assert "mutex_majors" in morning_line["codes"]
    assert morning_line["passed"] is False
    morning_risk = morning_line["risk_cap"]
    assert isinstance(morning_risk, dict)
    assert morning_risk["open_risk_pct"] == 4
    assert morning_risk["cap_pct"] == 6
    assert morning_risk["over_cap"] is True
    morning_conn.close()

    caplog.clear()
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    demand_conn = open_db(tmp_path / "both-demand.db")
    write_settings(demand_conn, risk_pct=3)
    _seed_passing_btc_short(demand_conn, now, held=False)
    _park_eth_both(demand_conn, now)
    demand_conn.commit()
    scan = scan_signal_candidates(
        demand_conn,
        futures=_btc_short_futures(),
        now_ms=now,
        persist=False,
        on_demand=True,
    )
    assert [idea.symbol for idea in scan["existing"]] == []
    demand_line = next(line for line in _lines(caplog) if line["symbol"] == "BTCUSDT")
    assert "insufficient_bars" not in demand_line["codes"]
    assert "di_against" not in demand_line["codes"]
    assert "mutex_majors" in demand_line["codes"]
    assert demand_line["passed"] is False
    demand_risk = demand_line["risk_cap"]
    assert isinstance(demand_risk, dict)
    assert demand_risk["open_risk_pct"] == 4
    assert demand_risk["cap_pct"] == 6
    assert demand_risk["over_cap"] is True
    demand_conn.close()


def test_structure_stop_log_ignores_forming_and_future_hour_bars(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A still-forming 1h bar and a future bar must not move the logged structure stop.

    The low at index 38 is not a confirmed pivot on closed bars (pivot width 3).
    Including those two bars confirms it and changes the stop. The log path loads
    1h bars with ``bar_ms=ONE_H_MS``; a large negative ``bar_ms`` would include them.
    """
    now = 1_800_000_000_000
    count = 40
    low = [5.0] * count
    low[20] = 1.0
    low[38] = 0.25
    high = [value + 2.0 for value in low]
    close = [value + 1.0 for value in low]
    rows = _closed_rows("BTCUSDT", "1h", ONE_H_MS, count, now, high=high, low=low, close=close)
    forming = now
    future = now + ONE_H_MS
    for open_ms in (forming, future):
        rows.append(
            {
                "symbol": "BTCUSDT",
                "timestamp": open_ms,
                "timeframe": "1h",
                "open": 6.0,
                "high": 7.0,
                "low": 5.0,
                "close": 6.0,
                "volume": 1.0,
            }
        )
    conn = open_db(tmp_path / "forming-hour.db")
    upsert_market_technicals(conn, rows)
    conn.commit()
    caplog.set_level(logging.INFO, logger="jarvise_trader.coin_trend_gates")
    shadow_log_scan(
        conn,
        candidates=[
            SimpleNamespace(
                sized=SimpleNamespace(
                    symbol="BTCUSDT",
                    side="long",
                    entry=Decimal("100"),
                    stop=Decimal("90"),
                    leverage=2,
                    loss_at_stop=Decimal("1"),
                ),
                confidence=0.8,
            )
        ],
        existing=[],
        now_ms=now,
        env={},
        balance=Decimal("100"),
    )
    line = _lines(caplog)[0]
    config = gate_config(load_trader_settings(None, quiet=True))
    closed = load_1h_ohlc(conn, "BTCUSDT", limit=150, now_ms=now)
    polluted = load_1h_ohlc(conn, "BTCUSDT", limit=150, now_ms=future + ONE_H_MS)
    assert forming not in closed.open_ms
    assert future not in closed.open_ms
    assert polluted.open_ms[-1] == future

    def stop_of(bars: OhlcBars) -> float | None:
        value, _r, _pct, _reasons = _structure_fields(
            bars,
            side="long",
            entry=100.0,
            card_stop=90.0,
            atr_period=config.atr_period,
            pivot_n=config.struct_pivot_n_1h,
            mult=config.struct_stop_atr_mult,
        )
        return value

    expected = stop_of(closed)
    changed = stop_of(polluted)
    assert expected is not None and changed is not None
    assert changed != pytest.approx(expected)
    assert line["structure_stop"] == pytest.approx(expected)
    assert line["structure_stop"] != pytest.approx(changed)
    conn.close()
