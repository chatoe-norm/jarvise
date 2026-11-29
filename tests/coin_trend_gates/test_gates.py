"""Unit tests for the five shadow gates. Candle series are frozen fixtures."""

from __future__ import annotations

from dataclasses import replace

import pytest
from tests.jarvise_trader_s1.locked_defaults import clear_live_env

from jarvise_trader.coin_trend_gates import (
    ADX_GRAY,
    ADX_SKIP,
    BAD_CARD,
    BAD_SIDE,
    DI_AGAINST,
    INSUFFICIENT,
    LONG_AT_RESISTANCE,
    MUTEX_MAJORS,
    MUTEX_OK,
    REPRICE_ALLOWED,
    REPRICE_KEEP,
    REPRICE_LEVERAGE_CAPPED,
    REPRICE_STOP_INVALID,
    SHORT_AT_SUPPORT,
    SR_BREAK_RETEST_OK,
    SR_OK,
    SR_UNAVAILABLE,
    STRUCTURE_AGAINST,
    STRUCTURE_MISSING,
    GateConfig,
    OhlcBars,
    TrendCard,
    _finite_at_end,
    _MutexRow,
    adx_band,
    apply_mutex,
    bar_limit,
    cluster_prices,
    decide_reprice,
    evaluate_cards,
    gate_config,
    gate_score,
    hour_bar_limit,
    latest_finite,
    metric_bar_limit,
    regime_codes,
    sr_verdict,
    structure_codes,
    structure_label,
)
from jarvise_trader.indicators import DirectionalMovement, adx, atr
from jarvise_trader.settings import load_trader_settings


@pytest.fixture(autouse=True)
def _strip_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)


def _settings(**overrides: str):
    env = {f"HERMES_{key}": value for key, value in overrides.items()}
    return load_trader_settings(env)


def _config(**overrides: str) -> GateConfig:
    return gate_config(_settings(**overrides))


def _bars(high: list[float], low: list[float], close: list[float]) -> OhlcBars:
    return OhlcBars(tuple(high), tuple(low), tuple(close))


def _card(
    high: list[float],
    low: list[float],
    close: list[float],
    *,
    symbol: str = "BTCUSDT",
    side: str = "long",
    entry: float = 8.0,
    stop: float = 5.0,
    leverage: int = 2,
    confidence: float = 0.8,
    prior_stop: float | None = None,
    prior_leverage: int | None = None,
    prior_score: float | None = None,
) -> TrendCard:
    return TrendCard(
        symbol=symbol,
        side=side,
        entry=entry,
        stop=stop,
        leverage=leverage,
        confidence=confidence,
        bars=_bars(high, low, close),
        prior_stop=prior_stop,
        prior_leverage=prior_leverage,
        prior_score=prior_score,
    )


def _trend(step: int, n: int = 60) -> tuple[list[float], list[float], list[float]]:
    high: list[float] = []
    low: list[float] = []
    close: list[float] = []
    for index in range(n):
        base = 100 + step * index
        high.append(base + 2)
        low.append(float(base))
        close.append(base + 1)
    return high, low, close


def _flat(n: int, *, high: float = 101.0, low: float = 99.0, close: float = 100.0):
    return [high] * n, [low] * n, [close] * n


def _swings(kind: str, n: int = 40) -> tuple[list[float], list[float], list[float]]:
    high = [8.0] * n
    low = [7.0] * n
    if kind == "up":
        high[4], high[12] = 10.0, 14.0
        low[8], low[16] = 4.0, 6.0
    else:
        high[4], high[12] = 14.0, 10.0
        low[8], low[16] = 6.0, 4.0
    close = [(bar_high + bar_low) / 2 for bar_high, bar_low in zip(high, low, strict=True)]
    return high, low, close


def _support(n: int = 40) -> tuple[list[float], list[float], list[float]]:
    high = [102.0] * n
    low = [100.0] * n
    close = [101.0] * n
    low[12] = 90.0
    return high, low, close


def _after_break_up(retest: str) -> tuple[list[float], list[float], list[float]]:
    """Resistance at 110, then a close above it. Retest tags 110 and closes back above."""
    high = [100.0] * 30
    low = [98.0] * 30
    close = [99.0] * 30
    high[10] = 110.0
    for index in range(16, 30):
        high[index], low[index], close[index] = 130.0, 128.0, 129.0
    if retest == "hold":
        high[22], low[22], close[22] = 130.0, 110.0, 129.0
    elif retest == "reclaim":
        high[22], low[22], close[22] = 112.0, 108.0, 109.0
        for index in range(23, 30):
            high[index], low[index], close[index] = 100.0, 98.0, 99.0
    elif retest == "relock":
        high[22], low[22], close[22] = 130.0, 110.0, 129.0
        for index in range(23, 30):
            high[index], low[index], close[index] = 100.0, 98.0, 99.0
    elif retest == "again":
        high[22], low[22], close[22] = 130.0, 110.0, 129.0
        high[23], low[23], close[23] = 100.0, 98.0, 99.0
        high[24], low[24], close[24] = 116.0, 111.0, 112.0
        high[26], low[26], close[26] = 116.0, 110.0, 112.0
    return high, low, close


def _after_break(retest: str) -> tuple[list[float], list[float], list[float]]:
    """Support at 90, then a close below it. Retest touches 90; reclaim closes back above."""
    high, low, close = _support(30)
    for index in range(16, 30):
        high[index], low[index], close[index] = 80.0, 78.0, 79.0
    if retest == "hold":
        high[22], low[22], close[22] = 90.0, 78.0, 79.0
    elif retest == "reclaim":
        high[22], low[22], close[22] = 96.0, 94.0, 95.0
        for index in range(23, 30):
            high[index], low[index], close[index] = 102.0, 100.0, 101.0
    elif retest == "relock":
        high[22], low[22], close[22] = 90.0, 78.0, 79.0
        for index in range(23, 30):
            high[index], low[index], close[index] = 102.0, 100.0, 101.0
    elif retest == "again":
        high[22], low[22], close[22] = 90.0, 78.0, 79.0
        high[23], low[23], close[23] = 102.0, 100.0, 101.0
        high[24], low[24], close[24] = 89.0, 86.0, 88.0
        high[26], low[26], close[26] = 91.0, 87.0, 88.0
    return high, low, close


def _one(card: TrendCard, **overrides: str):
    return evaluate_cards((card,), _settings(**overrides), ())[0]


def test_adx_band_boundaries() -> None:
    assert adx_band(19.99, skip_below=20, trend_min=25) == "skip"
    assert adx_band(20, skip_below=20, trend_min=25) == "gray"
    assert adx_band(24.99, skip_below=20, trend_min=25) == "gray"
    assert adx_band(25, skip_below=20, trend_min=25) == "trend"
    assert adx_band(25.01, skip_below=20, trend_min=25) == "trend"
    assert adx_band(None, skip_below=20, trend_min=25) == "missing"
    assert adx_band(True, skip_below=20, trend_min=25) == "missing"  # type: ignore[arg-type]
    assert adx_band(float("nan"), skip_below=20, trend_min=25) == "missing"


def test_regime_codes_use_those_boundaries() -> None:
    config = _config()
    assert regime_codes(25, 30, 10, "long", config) == ()
    assert regime_codes(25, 10, 30, "short", config) == ()
    assert regime_codes(20, 10, 30, "long", config) == (ADX_GRAY, DI_AGAINST)
    assert ADX_GRAY in regime_codes(20, 40, 10, "long", _config(COIN_TREND_REQUIRE_DI_ALIGN="false"))
    assert DI_AGAINST not in regime_codes(20, 10, 40, "long", _config(COIN_TREND_REQUIRE_DI_ALIGN="false"))
    assert regime_codes(19.99, 10, 40, "long", config) == (ADX_SKIP, DI_AGAINST)
    assert regime_codes(25, 10, 10, "long", config) == (DI_AGAINST,)
    assert regime_codes(25, None, 10, "short", config) == (DI_AGAINST,)
    assert regime_codes(25, 10, 1, "flat", config) == (DI_AGAINST,)
    assert regime_codes(None, 10, 1, "long", config) == (INSUFFICIENT,)


def test_flat_candles_skip_and_rising_candles_are_a_trend() -> None:
    flat = _one(_card(*_flat(40), entry=100, stop=98))
    assert flat.adx == pytest.approx(0.0)
    assert ADX_SKIP in flat.codes
    assert flat.ema50 is None
    assert flat.passed is False

    rising = _one(
        _card(*_trend(1, 60), entry=150, stop=140),
        COIN_TREND_REQUIRE_STRUCTURE="false",
    )
    assert rising.adx == pytest.approx(100.0)
    assert rising.plus_di is not None and rising.minus_di is not None
    assert rising.plus_di > rising.minus_di
    assert ADX_SKIP not in rising.codes
    assert ADX_GRAY not in rising.codes
    assert DI_AGAINST not in rising.codes
    assert rising.ema_slope == "up"
    assert rising.passed is True
    assert rising.codes == (SR_OK, MUTEX_OK)

    falling = _one(
        _card(*_trend(-1, 60), symbol="ETHUSDT", side="short", entry=50, stop=60),
        COIN_TREND_REQUIRE_STRUCTURE="false",
    )
    assert falling.adx == pytest.approx(100.0)
    assert falling.minus_di is not None and falling.plus_di is not None
    assert falling.minus_di > falling.plus_di
    assert falling.ema_slope == "down"
    assert falling.passed is True

    against = _one(
        _card(*_trend(-1, 60), side="long", entry=50, stop=40),
        COIN_TREND_REQUIRE_STRUCTURE="false",
    )
    assert DI_AGAINST in against.codes
    assert against.passed is False
    ignored = _one(
        _card(*_trend(-1, 60), side="long", entry=50, stop=40),
        COIN_TREND_REQUIRE_STRUCTURE="false",
        COIN_TREND_REQUIRE_DI_ALIGN="false",
    )
    assert DI_AGAINST not in ignored.codes
    assert ignored.passed is True


def test_ema_slope_flat_and_warmup() -> None:
    warmed = _one(_card(*_flat(50), entry=100, stop=98))
    assert warmed.ema50 == pytest.approx(100.0)
    assert warmed.ema_slope is None
    flat = _one(_card(*_flat(60), entry=100, stop=98))
    assert flat.ema_slope == "flat"


def test_structure_labels_and_side_rules() -> None:
    up_high, up_low, _up_close = _swings("up")
    down_high, down_low, _down_close = _swings("down")
    assert structure_label(up_high, up_low, 2) == "HH+HL"
    assert structure_label(down_high, down_low, 2) == "LH+LL"
    mixed_high = [8.0] * 40
    mixed_low = [7.0] * 40
    mixed_high[4], mixed_high[12] = 10.0, 14.0
    mixed_low[8], mixed_low[16] = 6.0, 4.0
    assert structure_label(mixed_high, mixed_low, 2) == "mixed"
    assert structure_label(up_high[:8], up_low[:8], 2) == "missing"
    assert structure_label(up_high, up_low, 0) == "missing"
    assert structure_codes("HH+HL", "long", required=True) == ()
    assert structure_codes("LH+LL", "short", required=True) == ()
    assert structure_codes("LH+LL", "long", required=True) == (STRUCTURE_AGAINST,)
    assert structure_codes("missing", "short", required=True) == (STRUCTURE_MISSING,)
    assert structure_codes("mixed", "long", required=True) == (STRUCTURE_AGAINST,)
    assert structure_codes("LH+LL", "long", required=False) == ()
    assert structure_codes("HH+HL", "flat", required=True) == (STRUCTURE_AGAINST,)

    long_up = _one(_card(*_swings("up"), entry=8, stop=5))
    assert long_up.structure == "HH+HL"
    assert long_up.passed is True
    assert STRUCTURE_AGAINST not in long_up.codes
    assert SR_OK in long_up.codes

    long_down = _one(_card(*_swings("down"), entry=8, stop=5))
    assert long_down.structure == "LH+LL"
    assert STRUCTURE_AGAINST in long_down.codes
    assert DI_AGAINST not in long_down.codes
    assert long_down.passed is False
    waived = _one(
        _card(*_swings("down"), entry=8, stop=5),
        COIN_TREND_REQUIRE_STRUCTURE="false",
    )
    assert STRUCTURE_AGAINST not in waived.codes


def test_support_buffer_edge_and_break_retest() -> None:
    high, low, close = _support()
    atr_now = latest_finite(atr(high, low, close, 14))
    assert atr_now is not None
    buffer = 0.5 * atr_now
    on_level = _one(_card(high, low, close, side="short", entry=90, stop=95))
    on_edge = _one(_card(high, low, close, side="short", entry=90 + buffer, stop=95))
    outside = _one(_card(high, low, close, side="short", entry=90 + buffer + 0.05, stop=95))
    below = _one(_card(high, low, close, side="short", entry=89.5, stop=95))
    assert on_level.sr_level == pytest.approx(90)
    assert SHORT_AT_SUPPORT in on_level.codes
    assert SHORT_AT_SUPPORT in on_edge.codes
    assert SR_OK in outside.codes
    assert SHORT_AT_SUPPORT not in outside.codes
    assert SR_OK in below.codes
    assert _one(_card(high, low, close, side="long", entry=90, stop=80)).codes
    assert SHORT_AT_SUPPORT not in _one(_card(high, low, close, side="long", entry=90, stop=80)).codes

    blocked = _one(_card(*_after_break("none"), side="short", entry=90, stop=95))
    unlocked = _one(_card(*_after_break("hold"), side="short", entry=90, stop=95))
    reclaimed = _one(_card(*_after_break("reclaim"), side="short", entry=90, stop=95))
    assert SHORT_AT_SUPPORT in blocked.codes
    assert SR_BREAK_RETEST_OK in unlocked.codes
    assert SHORT_AT_SUPPORT not in unlocked.codes
    assert SHORT_AT_SUPPORT in reclaimed.codes
    relocked = _one(_card(*_after_break("relock"), side="short", entry=90, stop=95))
    again = _one(_card(*_after_break("again"), side="short", entry=90, stop=95))
    assert SHORT_AT_SUPPORT in relocked.codes
    assert SR_BREAK_RETEST_OK not in relocked.codes
    assert SR_BREAK_RETEST_OK in again.codes

    resistance_high = [100.0] * 40
    resistance_low = [98.0] * 40
    resistance_close = [99.0] * 40
    resistance_high[10] = 110.0
    res_atr = latest_finite(atr(resistance_high, resistance_low, resistance_close, 14))
    assert res_atr is not None
    res_buffer = 0.5 * res_atr
    at_res = _one(_card(resistance_high, resistance_low, resistance_close, side="long", entry=110, stop=100))
    at_edge = _one(
        _card(
            resistance_high,
            resistance_low,
            resistance_close,
            side="long",
            entry=110 - res_buffer,
            stop=100,
        )
    )
    under = _one(
        _card(
            resistance_high,
            resistance_low,
            resistance_close,
            side="long",
            entry=110 - res_buffer - 0.05,
            stop=100,
        )
    )
    assert LONG_AT_RESISTANCE in at_res.codes
    assert LONG_AT_RESISTANCE in at_edge.codes
    assert SR_OK in under.codes
    short_there = _one(
        _card(resistance_high, resistance_low, resistance_close, side="short", entry=110, stop=112)
    )
    assert LONG_AT_RESISTANCE not in short_there.codes
    assert SHORT_AT_SUPPORT not in short_there.codes
    blocked_long = _one(_card(*_after_break_up("none"), side="long", entry=110, stop=100))
    unlocked_long = _one(_card(*_after_break_up("hold"), side="long", entry=110, stop=100))
    reclaimed_long = _one(_card(*_after_break_up("reclaim"), side="long", entry=110, stop=100))
    assert LONG_AT_RESISTANCE in blocked_long.codes
    assert SR_BREAK_RETEST_OK in unlocked_long.codes
    assert LONG_AT_RESISTANCE in reclaimed_long.codes
    relocked_long = _one(_card(*_after_break_up("relock"), side="long", entry=110, stop=100))
    again_long = _one(_card(*_after_break_up("again"), side="long", entry=110, stop=100))
    assert LONG_AT_RESISTANCE in relocked_long.codes
    assert SR_BREAK_RETEST_OK not in relocked_long.codes
    assert SR_BREAK_RETEST_OK in again_long.codes


def _reclaim_then_touch(direction: str) -> tuple[list[float], list[float], list[float]]:
    """Break, reclaim, then one bar that would retest the cancelled break.

    Nothing follows that bar, so a new break has no retest of its own.
    """
    count = 19
    if direction == "down":
        high = [102.0] * count
        low = [100.0] * count
        close = [101.0] * count
        low[12] = 90.0
        high[16], low[16], close[16] = 89.0, 86.0, 88.0
        high[17], low[17], close[17] = 96.0, 94.0, 95.0
        high[18], low[18], close[18] = 92.0, 87.0, 88.0
        return high, low, close
    high = [100.0] * count
    low = [98.0] * count
    close = [99.0] * count
    high[12] = 110.0
    high[16], low[16], close[16] = 114.0, 111.0, 112.0
    high[17], low[17], close[17] = 109.0, 107.0, 108.0
    high[18], low[18], close[18] = 113.0, 109.0, 112.0
    return high, low, close


def test_reclaim_before_the_touch_keeps_the_level_locked() -> None:
    """Removing the reclaim ``break`` would treat the last bar as the old retest."""
    down = sr_verdict(
        side="short",
        entry=90,
        high=_reclaim_then_touch("down")[0],
        low=_reclaim_then_touch("down")[1],
        close=_reclaim_then_touch("down")[2],
        config=_config(),
    )
    up = sr_verdict(
        side="long",
        entry=110,
        high=_reclaim_then_touch("up")[0],
        low=_reclaim_then_touch("up")[1],
        close=_reclaim_then_touch("up")[2],
        config=_config(),
    )
    assert down[0] == SHORT_AT_SUPPORT
    assert up[0] == LONG_AT_RESISTANCE


def test_single_swing_counts_when_min_touches_is_high() -> None:
    high, low, close = _support()
    code, level = sr_verdict(
        side="short",
        entry=90,
        high=high,
        low=low,
        close=close,
        config=_config(COIN_TREND_SR_MIN_TOUCHES="5"),
    )
    assert code == SHORT_AT_SUPPORT
    assert level == pytest.approx(90)
    empty, empty_level = sr_verdict(
        side="long",
        entry=1,
        high=(),
        low=(),
        close=(),
        config=_config(),
    )
    assert empty == SR_UNAVAILABLE
    assert empty_level is None
    broken = replace(_config(), pivot_n=0)
    assert sr_verdict(side="short", entry=90, high=high, low=low, close=close, config=broken)[0] == (
        SR_UNAVAILABLE
    )
    assert (
        sr_verdict(
            side="flat",
            entry=90,
            high=high,
            low=low,
            close=close,
            config=_config(),
        )[0]
        == SR_UNAVAILABLE
    )


def test_cluster_merges_two_touches_and_keeps_singles() -> None:
    merged = cluster_prices(((1, 100.0), (4, 100.2)), gap=0.5, min_touches=2)
    assert len(merged) == 1
    assert merged[0].lo == pytest.approx(100.0)
    assert merged[0].hi == pytest.approx(100.2)
    split = cluster_prices(((1, 100.0), (4, 100.2)), gap=0.5, min_touches=3)
    assert [level.lo for level in split] == pytest.approx([100.0, 100.2])
    assert cluster_prices((), gap=0.5, min_touches=2) == ()
    assert cluster_prices(((1, 10.0),), gap=-1, min_touches=2) == ()
    assert cluster_prices(((1, 10.0),), gap=1, min_touches=0) == ()
    apart = cluster_prices(((1, 10.0), (2, 20.0)), gap=0.5, min_touches=2)
    assert len(apart) == 2


def test_score_weights_and_the_ten_point_adx_step() -> None:
    config = _config()
    low = gate_score(
        adx_value=25,
        plus_di=None,
        minus_di=None,
        side="long",
        structure="missing",
        sr_code=SHORT_AT_SUPPORT,
        config=config,
    )
    high = gate_score(
        adx_value=50,
        plus_di=None,
        minus_di=None,
        side="long",
        structure="missing",
        sr_code=SHORT_AT_SUPPORT,
        config=config,
    )
    assert low == pytest.approx(10)
    assert high - low == pytest.approx(config.reprice_min_gain)
    full = gate_score(
        adx_value=25,
        plus_di=80,
        minus_di=30,
        side="long",
        structure="HH+HL",
        sr_code=SR_OK,
        config=config,
    )
    # 10 ADX + 10 DI spread + 25 structure + 15 S/R
    assert full == pytest.approx(60)
    capped = gate_score(
        adx_value=150,
        plus_di=200,
        minus_di=0,
        side="long",
        structure="HH+HL",
        sr_code=SR_BREAK_RETEST_OK,
        config=config,
    )
    assert capped == pytest.approx(40 + 20 + 25 + 15)


def test_mutex_keeps_the_top_score_then_confidence_then_symbol() -> None:
    def row(symbol: str, side: str, score: float, confidence: float, eligible: bool = True) -> _MutexRow:
        return _MutexRow(symbol, side, score, confidence, eligible)

    scores = apply_mutex(
        (
            row("ADAUSDT", "long", 10, 0.5),
            row("ETHUSDT", "long", 30, 0.4),
            row("BTCUSDT", "short", 30, 0.4),
            row("XRPUSDT", "long", 30, 0.4),
        ),
        (),
        majors=_config().majors,
        max_per_side=1,
    )
    assert scores[1] == MUTEX_OK
    assert scores[0] == MUTEX_MAJORS
    assert scores[2] == MUTEX_OK
    assert scores[3] == MUTEX_MAJORS

    tie = apply_mutex(
        (row("ETHUSDT", "long", 20, 0.9), row("BTCUSDT", "long", 20, 0.6)),
        (),
        majors=("BTCUSDT", "ETHUSDT"),
        max_per_side=1,
    )
    assert tie == (MUTEX_OK, MUTEX_MAJORS)
    names = apply_mutex(
        (row("ETHUSDT", "short", 20, 0.5), row("ADAUSDT", "short", 20, 0.5)),
        (),
        majors=("ADAUSDT", "ETHUSDT"),
        max_per_side=1,
    )
    assert names[1] == MUTEX_OK
    assert names[0] == MUTEX_MAJORS

    blocked = apply_mutex(
        (row("ETHUSDT", "long", 50, 0.9), row("BTCUSDT", "long", 10, 0.2)),
        (("BTCUSDT", "long"), ("btcusdt", "LONG")),
        majors=("BTCUSDT", "ETHUSDT"),
        max_per_side=1,
    )
    assert blocked == (MUTEX_MAJORS, MUTEX_MAJORS)
    room = apply_mutex(
        (row("ETHUSDT", "long", 10, 0.5),),
        (("BTCUSDT", "long"), ("BTCUSDT", "long")),
        majors=("BTCUSDT", "ETHUSDT"),
        max_per_side=2,
    )
    assert room == (MUTEX_OK,)
    outsider = apply_mutex(
        (row("SUIUSDT", "long", 99, 0.99), row("ETHUSDT", "long", 1, 0.1, False)),
        (("SUIUSDT", "long"),),
        majors=("ETHUSDT",),
        max_per_side=1,
    )
    assert outsider == ("", "")


def test_two_passing_longs_keep_the_higher_confidence() -> None:
    high, low, close = _swings("up")
    first = _card(high, low, close, symbol="ETHUSDT", entry=8, confidence=0.9)
    second = _card(high, low, close, symbol="BTCUSDT", entry=8, confidence=0.6)
    verdicts = evaluate_cards((first, second), _settings(), ())
    by_symbol = {item.symbol: item for item in verdicts}
    assert by_symbol["ETHUSDT"].passed is True
    assert MUTEX_OK in by_symbol["ETHUSDT"].codes
    assert by_symbol["BTCUSDT"].passed is False
    assert MUTEX_MAJORS in by_symbol["BTCUSDT"].codes
    crowded = evaluate_cards((first,), _settings(), (("BTCUSDT", "long"),))[0]
    assert MUTEX_MAJORS in crowded.codes
    assert crowded.passed is False


def test_reprice_never_raises_leverage_or_widens_the_stop() -> None:
    assert decide_reprice(
        entry=100,
        stop=95,
        leverage=4,
        score=50,
        prior_stop=None,
        prior_leverage=None,
        prior_score=None,
        min_gain=10,
        side="long",
    ) == ("", 95, 4)
    assert decide_reprice(
        entry=100,
        stop=95,
        leverage=2,
        score=49,
        prior_stop=90,
        prior_leverage=4,
        prior_score=40,
        min_gain=10,
        side="long",
    ) == (REPRICE_KEEP, 90, 4)
    assert decide_reprice(
        entry=100,
        stop=95,
        leverage=2,
        score=50,
        prior_stop=90,
        prior_leverage=4,
        prior_score=40,
        min_gain=10,
        side="long",
    ) == (REPRICE_ALLOWED, 95, 2)
    assert decide_reprice(
        entry=100,
        stop=80,
        leverage=2,
        score=50,
        prior_stop=90,
        prior_leverage=4,
        prior_score=40,
        min_gain=10,
        side="long",
    ) == (REPRICE_ALLOWED, 90, 2)
    assert decide_reprice(
        entry=100,
        stop=95,
        leverage=5,
        score=50,
        prior_stop=90,
        prior_leverage=2,
        prior_score=40,
        min_gain=10,
        side="long",
    ) == (REPRICE_LEVERAGE_CAPPED, 95, 2)
    assert decide_reprice(
        entry=100,
        stop=80,
        leverage=5,
        score=80,
        prior_stop=90,
        prior_leverage=2,
        prior_score=None,
        min_gain=10,
        side="long",
    ) == (REPRICE_KEEP, 90, 2)
    short = decide_reprice(
        entry=100,
        stop=105,
        leverage=3,
        score=20,
        prior_stop=110,
        prior_leverage=3,
        prior_score=10,
        min_gain=10,
        side="short",
    )
    assert short == (REPRICE_ALLOWED, 105, 3)
    wider_short = decide_reprice(
        entry=100,
        stop=120,
        leverage=3,
        score=20,
        prior_stop=110,
        prior_leverage=3,
        prior_score=10,
        min_gain=10,
        side="short",
    )
    assert wider_short == (REPRICE_ALLOWED, 110, 3)
    crossed_long = decide_reprice(
        entry=8,
        stop=5,
        leverage=5,
        score=50,
        prior_stop=9,
        prior_leverage=2,
        prior_score=0,
        min_gain=10,
        side="long",
    )
    assert crossed_long == (REPRICE_STOP_INVALID, 9, 2)
    crossed_short = decide_reprice(
        entry=8,
        stop=10,
        leverage=4,
        score=5,
        prior_stop=7,
        prior_leverage=3,
        prior_score=0,
        min_gain=10,
        side="short",
    )
    assert crossed_short == (REPRICE_STOP_INVALID, 7, 3)
    naked = decide_reprice(
        entry=8,
        stop=9,
        leverage=2,
        score=1,
        prior_stop=None,
        prior_leverage=None,
        prior_score=None,
        min_gain=10,
        side="long",
    )
    assert naked == (REPRICE_STOP_INVALID, 9, 2)

    kept = _one(
        _card(
            *_swings("up"),
            entry=8,
            stop=1,
            leverage=5,
            prior_stop=6,
            prior_leverage=2,
            prior_score=1000,
        )
    )
    assert REPRICE_KEEP in kept.codes
    assert kept.gated_stop == pytest.approx(6)
    assert kept.gated_leverage == 2
    capped = _one(
        _card(
            *_swings("up"),
            entry=8,
            stop=7,
            leverage=5,
            prior_stop=6,
            prior_leverage=2,
            prior_score=-100,
        )
    )
    assert REPRICE_LEVERAGE_CAPPED in capped.codes
    assert capped.gated_leverage == 2
    assert capped.gated_stop == pytest.approx(7)
    allowed = _one(
        _card(
            *_swings("up"),
            entry=8,
            stop=1,
            leverage=1,
            prior_stop=6,
            prior_leverage=4,
            prior_score=-100,
        )
    )
    assert REPRICE_ALLOWED in allowed.codes
    assert allowed.gated_leverage == 1
    assert allowed.gated_stop == pytest.approx(6)
    invalid = _one(
        _card(
            *_swings("up"),
            entry=8,
            stop=5,
            leverage=5,
            prior_stop=9,
            prior_leverage=2,
            prior_score=-100,
        )
    )
    assert REPRICE_STOP_INVALID in invalid.codes
    assert invalid.passed is False
    assert MUTEX_OK not in invalid.codes
    assert invalid.gated_stop == pytest.approx(9)
    assert invalid.gated_leverage == 2


def test_ema_slope_needs_a_lag_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvise_trader.coin_trend_gates.ema", lambda *_args, **_kwargs: [1.0])
    verdict = _one(_card(*_flat(3), entry=1, stop=0.5))
    assert verdict.ema50 == pytest.approx(1)
    assert verdict.ema_slope is None


def test_ema_read_failure_does_not_block(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_args: object, **_kwargs: object) -> list[float | None]:
        raise ValueError("ema")

    monkeypatch.setattr("jarvise_trader.coin_trend_gates.ema", explode)
    verdict = _one(_card(*_swings("up"), entry=8, stop=5))
    assert verdict.ema50 is None
    assert verdict.ema_slope is None
    assert verdict.passed is True


def test_bad_side_short_history_and_card_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = _one(_card(*_flat(10), side="flat", entry=1, stop=2))
    assert bad.codes[0] == BAD_SIDE
    assert bad.passed is False
    short = _one(_card(*_flat(10), entry=100, stop=98))
    assert short.codes == (INSUFFICIENT,)
    mismatched = _card([1.0, 2.0, 3.0], [1.0, 1.0], [1.0, 1.0, 1.0], entry=2, stop=1)
    assert INSUFFICIENT in _one(mismatched).codes

    def explode(*_args: object, **_kwargs: object) -> list[float | None]:
        raise RuntimeError("ema down")

    monkeypatch.setattr("jarvise_trader.coin_trend_gates.ema", explode)
    broken = _one(_card(*_swings("up"), entry=8, stop=5))
    assert broken.codes == (BAD_CARD,)
    assert broken.passed is False


def _hhhl_then_zero_range() -> tuple[list[float], list[float], list[float]]:
    """HH+HL, then a rise whose ADX(1) is 100, then a zero-range close.

    The last bar sits on the previous close, so S1 leaves ADX and both DI
    undefined there. The bar before that is ADX 100 and +DI 50.
    """
    high, low, close = _swings("up")
    start = close[-1]
    for step in range(1, 30):
        base = start + step
        high.append(base + 2.0)
        low.append(base)
        close.append(base + 1.0)
    previous = close[-1]
    high.append(previous)
    low.append(previous)
    close.append(previous)
    return high, low, close


def test_bar_limit_and_latest_finite() -> None:
    assert bar_limit(_config()) == 150
    assert bar_limit(replace(_config(), sr_lookback=5000)) == 5000
    assert bar_limit(replace(_config(), sr_lookback=10, adx_period=14, pivot_n=2)) == 150
    assert bar_limit(replace(_config(), atr_period=500)) == 501
    assert bar_limit(replace(_config(), atr_avg_window=400)) == 150
    assert bar_limit(replace(_config(), ema_fast_period=450)) == 150
    assert metric_bar_limit(_config()) == 150
    assert metric_bar_limit(replace(_config(), atr_avg_window=400)) == 414
    assert metric_bar_limit(replace(_config(), ema_fast_period=450)) == 450
    assert metric_bar_limit(replace(_config(), atr_period=500, atr_avg_window=5000)) == 5000
    assert hour_bar_limit(_config()) == 150
    assert hour_bar_limit(replace(_config(), atr_period=500)) == 501
    assert bar_limit(replace(_config(), ema_period=400, ema_slope_lag=200, atr_period=14)) == 600
    assert bar_limit(replace(_config(), atr_period=500, sr_lookback=5000)) == 5000
    assert latest_finite([None, True, float("nan"), 1.5]) == pytest.approx(1.5)  # type: ignore[list-item]
    assert latest_finite([None, float("inf")]) is None
    assert latest_finite([100.0, None]) == pytest.approx(100.0)
    assert _finite_at_end([100.0, None]) is None
    assert _finite_at_end([]) is None
    assert _finite_at_end([None, True]) is None  # type: ignore[list-item]
    assert _finite_at_end(["no"]) is None  # type: ignore[list-item]
    assert _finite_at_end([1.0, float("nan")]) is None
    assert _finite_at_end([1.0, float("inf")]) is None
    assert _finite_at_end([None, 1.5]) == pytest.approx(1.5)


def test_missing_latest_adx_does_not_reuse_an_older_trend() -> None:
    """Restoring ``latest_finite`` in ``_adx_read`` would pass this card."""
    high, low, close = _hhhl_then_zero_range()
    movement = adx(high, low, close, 1)
    assert movement.adx[-1] is None
    assert movement.plus_di[-1] is None
    assert movement.minus_di[-1] is None
    assert movement.adx[-2] == pytest.approx(100.0)
    assert movement.plus_di[-2] == pytest.approx(50.0)
    assert movement.minus_di[-2] == pytest.approx(0.0)
    assert latest_finite(movement.adx) == pytest.approx(100.0)
    assert latest_finite(movement.plus_di) == pytest.approx(50.0)
    assert structure_label(high, low, 2) == "HH+HL"
    entry = close[-1]
    verdict = _one(
        _card(high, low, close, entry=entry, stop=entry - 10),
        COIN_TREND_ADX_PERIOD="1",
    )
    assert verdict.passed is False
    assert verdict.codes == (INSUFFICIENT,)
    assert verdict.adx is None
    assert verdict.plus_di is None
    assert verdict.minus_di is None
    assert SR_OK not in verdict.codes
    assert MUTEX_OK not in verdict.codes


def test_missing_latest_di_does_not_reuse_an_older_direction(monkeypatch: pytest.MonkeyPatch) -> None:
    """A present ADX with no current DI is ``di_against``, not the prior pair."""
    high, low, close = _swings("up")
    movement = adx(high, low, close, 14)
    plus = list(movement.plus_di)
    minus = list(movement.minus_di)
    plus[-1] = None
    minus[-1] = None
    assert movement.adx[-1] is not None and movement.adx[-1] >= 25
    assert latest_finite(plus) is not None and latest_finite(minus) is not None
    assert latest_finite(plus) > latest_finite(minus)

    def stale(*_args: object, **_kwargs: object) -> DirectionalMovement:
        return DirectionalMovement(plus, minus, list(movement.dx), list(movement.adx))

    monkeypatch.setattr("jarvise_trader.coin_trend_gates.adx", stale)
    verdict = _one(_card(high, low, close, entry=8, stop=5))
    assert verdict.adx == pytest.approx(movement.adx[-1])
    assert verdict.plus_di is None
    assert verdict.minus_di is None
    assert DI_AGAINST in verdict.codes
    assert INSUFFICIENT not in verdict.codes
    assert verdict.passed is False


def test_missing_latest_atr_does_not_size_the_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    """An undefined last ATR blocks. The previous ATR must not open ``sr_ok``."""
    high, low, close = _swings("up")
    holed = list(atr(high, low, close, 14))
    assert holed[-1] is not None
    holed[-1] = None
    assert latest_finite(holed) is not None

    def stale(*_args: object, **_kwargs: object) -> list[float | None]:
        return list(holed)

    monkeypatch.setattr("jarvise_trader.coin_trend_gates.atr", stale)
    verdict = _one(_card(high, low, close, entry=8, stop=5))
    assert verdict.atr is None
    assert verdict.codes == (SR_UNAVAILABLE,)
    assert verdict.passed is False
    assert MUTEX_OK not in verdict.codes
