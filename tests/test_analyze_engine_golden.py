"""Full-dict equivalence against the frozen e9b5d70 analyzer. Synthetic candles only."""

from __future__ import annotations

import inspect

import pytest
from tests.fixtures import analyze_engine_legacy as legacy
from tests.fixtures import analyze_explain_legacy as legacy_explain

from jarvise_analyze.engine import analyze_mtf, analyze_snapshot
from jarvise_analyze.explain import confidence_breakdown
from jarvise_analyze.settings import ANALYZER_ENV_NAMES, AnalyzerSettings

RSI_VALUES: tuple[float | None, ...] = (
    24.999,
    25.0,
    29.999,
    30.0,
    30.001,
    45.0,
    55.0,
    55.001,
    70.0,
    70.001,
    75.0,
    75.001,
    None,
)


@pytest.fixture(autouse=True)
def _clear_analyzer_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ANALYZER_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _candle(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "symbol": "BTCUSDT",
        "timeframe": "4h",
        "timestamp": 1_700_000_000_000,
        "close": 100.0,
        "atr_14": 1.0,
        "rsi_14": 50.0,
        "ema_20": 110.0,
        "ema_200": 90.0,
    }
    base.update(overrides)
    return base


def _stacked(side: str, rsi: float | None, relation: str) -> dict[str, object]:
    if side == "long":
        ema200, ema20 = 80.0, 100.0
    else:
        ema200, ema20 = 100.0, 80.0
    if relation == "above":
        close = ema20 + 5.0
    elif relation == "below":
        close = ema20 - 5.0
    else:
        close = ema20
    return _candle(close=close, ema_20=ema20, ema_200=ema200, rsi_14=rsi, atr_14=1.0)


def _gap_candle(factor: float, *, bullish: bool) -> dict[str, object]:
    close = 100.0
    dist = 0.015 * close * factor
    ema200 = 40.0
    ema20 = ema200 + dist if bullish else ema200 - dist
    return _candle(close=close, ema_20=ema20, ema_200=ema200, rsi_14=50.0, atr_14=1.0)


def _atr_candle(factor: float, *, bullish: bool, rsi: float) -> dict[str, object]:
    close = 100.0
    atr = 0.05 * close * factor
    if bullish:
        ema20, ema200 = 120.0, 80.0
    else:
        ema20, ema200 = 80.0, 120.0
    return _candle(close=close, ema_20=ema20, ema_200=ema200, rsi_14=rsi, atr_14=atr)


def _without(key: str) -> dict[str, object]:
    candle = _candle()
    del candle[key]
    return candle


def snapshot_cases() -> list[dict[str, object]]:
    cases: list[dict[str, object]] = []
    for side in ("long", "short"):
        for rsi in RSI_VALUES:
            for relation in ("above", "below", "equal"):
                cases.append(_stacked(side, rsi, relation))
    for factor in (1.0, 1.0 - 1e-9, 1.0 + 1e-9):
        for bullish in (True, False):
            cases.append(_gap_candle(factor, bullish=bullish))
    for factor in (1.0, 1.0 - 1e-9, 1.0 + 1e-9):
        cases.append(_atr_candle(factor, bullish=True, rsi=20.0))
        cases.append(_atr_candle(factor, bullish=True, rsi=29.999))
        cases.append(_atr_candle(factor, bullish=True, rsi=30.0))
        cases.append(_atr_candle(factor, bullish=True, rsi=50.0))
        cases.append(_atr_candle(factor, bullish=False, rsi=80.0))
        cases.append(_atr_candle(factor, bullish=False, rsi=70.001))
        cases.append(_atr_candle(factor, bullish=False, rsi=70.0))
        cases.append(_atr_candle(factor, bullish=False, rsi=50.0))
    cases.extend(
        [
            _candle(close=100.0, ema_20=100.0, ema_200=100.0, rsi_14=50.0, atr_14=1.0),
            _candle(close=100.0, ema_20=100.0, ema_200=100.0, rsi_14=10.0, atr_14=8.0),
            _candle(close=50.0, ema_20=50.0, ema_200=50.0, rsi_14=90.0, atr_14=0.1),
            _candle(close=None),
            _candle(atr_14=None),
            _candle(ema_20=None),
            _candle(ema_200=None),
            _candle(rsi_14=None),
            _candle(close=float("nan")),
            _candle(close=float("inf")),
            _candle(close=float("-inf")),
            _candle(atr_14=float("nan")),
            _candle(atr_14=float("inf")),
            _candle(ema_20=float("nan")),
            _candle(ema_200=float("nan")),
            _candle(rsi_14=float("nan")),
            _candle(rsi_14=float("inf")),
            _candle(close=0.0),
            _candle(close=-1.0),
            _candle(atr_14=0.0),
            _candle(atr_14=-1.0),
            _candle(ema_20=-5.0, ema_200=-10.0, close=100.0),
            _without("close"),
            _without("atr_14"),
            _without("ema_20"),
            _without("ema_200"),
            _without("rsi_14"),
        ]
    )
    return cases


def _long() -> dict[str, object]:
    return _stacked("long", 55.0, "above")


def _short() -> dict[str, object]:
    return _stacked("short", 40.0, "below")


def _as_htf(candle: dict[str, object]) -> dict[str, object]:
    out = dict(candle)
    out["timeframe"] = "1d"
    out["timestamp"] = 1_699_000_000_000
    return out


def _range() -> dict[str, object]:
    return _candle(close=100.0, ema_20=100.1, ema_200=99.9, atr_14=1.0, rsi_14=50.0)


def _chaotic() -> dict[str, object]:
    return _candle(close=100.0, ema_20=120.0, ema_200=80.0, atr_14=8.0, rsi_14=20.0)


def test_snapshot_grid_matches_legacy() -> None:
    cases = snapshot_cases()
    assert len(cases) > 100
    for candle in cases:
        assert analyze_snapshot(candle) == legacy.analyze_snapshot(candle), candle


def test_explain_ladder_matches_engine_on_the_same_grid() -> None:
    for candle in snapshot_cases():
        snap = analyze_snapshot(candle)
        ladder = confidence_breakdown(candle)
        assert ladder["total"] == snap["confidence_score"], candle
        assert ladder["regime"] == snap["regime_state"]


def test_gap_and_atr_boundaries_hit_both_sides() -> None:
    exact = legacy.analyze_snapshot(_gap_candle(1.0, bullish=True))
    under = legacy.analyze_snapshot(_gap_candle(1.0 - 1e-9, bullish=True))
    over = legacy.analyze_snapshot(_gap_candle(1.0 + 1e-9, bullish=True))
    assert exact["regime_state"] == "trend_up"
    assert under["regime_state"] == "range"
    assert over["regime_state"] == "trend_up"
    for factor in (1.0, 1.0 - 1e-9, 1.0 + 1e-9):
        candle = _gap_candle(factor, bullish=True)
        assert analyze_snapshot(candle) == legacy.analyze_snapshot(candle)

    chaotic = legacy.analyze_snapshot(_atr_candle(1.0, bullish=True, rsi=29.999))
    at_rsi = legacy.analyze_snapshot(_atr_candle(1.0, bullish=True, rsi=30.0))
    under_atr = legacy.analyze_snapshot(_atr_candle(1.0 - 1e-9, bullish=True, rsi=29.999))
    assert chaotic["regime_state"] == "chaotic"
    assert at_rsi["regime_state"] == "trend_up"
    assert under_atr["regime_state"] == "trend_up"
    assert analyze_snapshot(_atr_candle(1.0 + 1e-9, bullish=True, rsi=29.999))["regime_state"] == "chaotic"


def test_equal_emas_are_range_even_with_high_atr() -> None:
    calm = _candle(close=100.0, ema_20=100.0, ema_200=100.0, rsi_14=50.0, atr_14=1.0)
    violent = _candle(close=100.0, ema_20=100.0, ema_200=100.0, rsi_14=10.0, atr_14=8.0)
    assert legacy.analyze_snapshot(calm)["regime_state"] == "range"
    assert legacy.analyze_snapshot(calm)["confidence_score"] == 0.4
    assert legacy.analyze_snapshot(violent)["regime_state"] == "range"
    assert analyze_snapshot(calm) == legacy.analyze_snapshot(calm)
    assert analyze_snapshot(violent) == legacy.analyze_snapshot(violent)


def test_confidence_threshold_boundaries_match_legacy() -> None:
    # Default adjustments land on 0.60 and 0.50. 0.55 itself is not a produced score.
    at_60 = _stacked("long", 40.0, "equal")
    at_50 = _stacked("long", 80.0, "above")
    assert legacy.analyze_snapshot(at_60)["confidence_score"] == 0.6
    assert legacy.analyze_snapshot(at_50)["confidence_score"] == 0.5
    thresholds = (
        0.6,
        0.6 + 1e-9,
        0.6 - 1e-9,
        0.5,
        0.5 + 1e-9,
        0.5 - 1e-9,
        0.55,
        0.55 + 1e-9,
        0.55 - 1e-9,
    )
    for candle in (at_60, at_50):
        for threshold in thresholds:
            assert analyze_snapshot(candle, confidence_threshold=threshold) == legacy.analyze_snapshot(
                candle, confidence_threshold=threshold
            ), (candle, threshold)
    assert legacy.analyze_snapshot(at_60, confidence_threshold=0.6)["action"] == "long"
    assert legacy.analyze_snapshot(at_60, confidence_threshold=0.6 + 1e-9)["action"] == "flat"
    assert legacy.analyze_snapshot(at_50, confidence_threshold=0.5)["action"] == "long"
    assert legacy.analyze_snapshot(at_50, confidence_threshold=0.55)["action"] == "flat"


def test_missing_identity_raises_the_same_way() -> None:
    for raw in ({"timestamp": 1}, {"symbol": "BTCUSDT"}):
        with pytest.raises(KeyError):
            analyze_snapshot(raw)
        with pytest.raises(KeyError):
            legacy.analyze_snapshot(raw)


def test_mtf_cases_match_legacy() -> None:
    long_c = _long()
    short_c = _short()
    htf_long = _as_htf(long_c)
    htf_short = _as_htf(short_c)
    htf_range = _as_htf(_range())
    htf_chaotic = _as_htf(_chaotic())
    low_conf = _stacked("long", 10.0, "below")

    missing = legacy.analyze_mtf(long_c, None)
    assert missing["mtf_reason"] == "htf_missing"
    assert missing["action"] == "flat"
    assert "htf_regime" not in missing

    chaotic = legacy.analyze_mtf(long_c, htf_chaotic)
    assert chaotic["mtf_reason"] == "htf_conflict"
    assert chaotic["action"] == "flat"

    ranged = legacy.analyze_mtf(long_c, htf_range)
    assert ranged["mtf_reason"] == "htf_range"

    conflict = legacy.analyze_mtf(long_c, htf_short)
    assert conflict["mtf_reason"] == "htf_conflict"
    reverse = legacy.analyze_mtf(short_c, htf_long)
    assert reverse["mtf_reason"] == "htf_conflict"

    confirm = legacy.analyze_mtf(long_c, htf_long)
    assert confirm["mtf_reason"] == "htf_confirm"
    assert confirm["action"] == "long"
    assert confirm["htf_regime"] == "trend_up"
    assert confirm["htf_timeframe"] == "1d"

    ltf_flat = legacy.analyze_mtf(_range(), htf_long)
    assert ltf_flat["action"] == "flat"
    assert "mtf_reason" not in ltf_flat
    assert ltf_flat["thesis"].endswith("HTF=trend_up.")
    assert "htf_regime" in ltf_flat

    low = legacy.analyze_mtf(low_conf, htf_long)
    assert low["action"] == "flat"
    assert "mtf_reason" not in low

    pairs: tuple[tuple[dict[str, object], dict[str, object] | None], ...] = (
        (long_c, None),
        (long_c, htf_chaotic),
        (long_c, htf_range),
        (long_c, htf_short),
        (short_c, htf_long),
        (long_c, htf_long),
        (_range(), htf_long),
        (low_conf, htf_long),
        (low_conf, None),
        (_range(), htf_chaotic),
    )
    for ltf, htf in pairs:
        assert analyze_mtf(ltf, htf) == legacy.analyze_mtf(ltf, htf)

    for threshold in (0.55, 0.55 + 1e-9, 0.55 - 1e-9, 0.75, 0.75 + 1e-9, 0.9):
        assert analyze_mtf(long_c, htf_long, confidence_threshold=threshold) == legacy.analyze_mtf(
            long_c, htf_long, confidence_threshold=threshold
        )
    forced = legacy.analyze_mtf(long_c, htf_long, confidence_threshold=0.9)
    assert forced["action"] == "flat"
    assert "mtf_reason" not in forced
    assert forced["thesis"].endswith("HTF=trend_up.")


def _same_shape(left: object, right: object) -> None:
    assert type(left) is type(right)
    if isinstance(left, dict) and isinstance(right, dict):
        assert list(left) == list(right)
        for key in left:
            _same_shape(left[key], right[key])
        return
    if isinstance(left, list) and isinstance(right, list):
        assert len(left) == len(right)
        for item, other in zip(left, right, strict=True):
            _same_shape(item, other)
        return
    assert left == right


def test_explain_dict_matches_legacy_on_the_golden_grid() -> None:
    source = inspect.getsource(legacy_explain)
    assert "from tests.fixtures.analyze_engine_legacy import (" in source
    assert "from jarvise_analyze.engine import" not in source
    # snapshot_cases already includes the RSI, EMA-gap, and ATR% boundary points.
    cases = snapshot_cases()
    assert len(cases) > 100
    for candle in cases:
        _same_shape(confidence_breakdown(candle), legacy_explain.confidence_breakdown(candle))


def _matches_legacy(new: object, old: object) -> None:
    new_error: TypeError | None = None
    old_error: TypeError | None = None
    new_value: object = None
    old_value: object = None
    assert callable(new) and callable(old)
    try:
        new_value = new()
    except TypeError as exc:
        new_error = exc
    try:
        old_value = old()
    except TypeError as exc:
        old_error = exc
    if new_error is not None or old_error is not None:
        assert new_error is not None and old_error is not None
        assert type(new_error) is type(old_error)
        assert str(new_error) == str(old_error)
        assert ">=" in str(new_error)
        return
    assert new_value == old_value


def test_explicit_none_matches_legacy_engine() -> None:
    long_c = _stacked("long", 55.0, "above")
    short_c = _stacked("short", 40.0, "below")
    flat_c = _range()
    chaotic = _chaotic()
    missing = _candle(close=None)
    htf_long = _as_htf(long_c)
    htf_flat = _as_htf(flat_c)

    for candle in (flat_c, chaotic, missing):
        _matches_legacy(
            lambda c=candle: analyze_snapshot(c, confidence_threshold=None),
            lambda c=candle: legacy.analyze_snapshot(c, confidence_threshold=None),
        )
    for candle in (long_c, short_c):
        _matches_legacy(
            lambda c=candle: analyze_snapshot(c, confidence_threshold=None),
            lambda c=candle: legacy.analyze_snapshot(c, confidence_threshold=None),
        )

    pairs: tuple[tuple[dict[str, object], dict[str, object] | None], ...] = (
        (flat_c, None),
        (missing, None),
        (long_c, None),
        (short_c, None),
        (flat_c, htf_flat),
        (missing, htf_flat),
        (flat_c, htf_long),
        (missing, htf_long),
        (long_c, htf_long),
        (long_c, htf_flat),
        (short_c, htf_long),
    )
    for ltf, htf in pairs:
        _matches_legacy(
            lambda left=ltf, right=htf: analyze_mtf(left, right, confidence_threshold=None),
            lambda left=ltf, right=htf: legacy.analyze_mtf(left, right, confidence_threshold=None),
        )

    strict = AnalyzerSettings(confidence_threshold=0.99)
    _matches_legacy(
        lambda: analyze_snapshot(long_c, confidence_threshold=None, settings=strict),
        lambda: legacy.analyze_snapshot(long_c, confidence_threshold=None),
    )
    assert analyze_snapshot(long_c, settings=strict)["action"] == "flat"
    assert analyze_snapshot(long_c)["action"] == "long"


def test_explain_explicit_none_is_not_replaced() -> None:
    candle = _stacked("long", 55.0, "above")
    omitted = confidence_breakdown(candle)
    explicit = confidence_breakdown(candle, confidence_threshold=None)
    assert omitted["gates"]["flat_below"] == 0.55
    assert explicit["gates"]["flat_below"] is None
    assert explicit["total"] == omitted["total"]
    flat = confidence_breakdown(_range(), confidence_threshold=None)
    assert flat["gates"]["flat_below"] is None
