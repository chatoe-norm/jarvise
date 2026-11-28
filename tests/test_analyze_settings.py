"""Analyzer settings: defaults, env precedence, and live wiring. Synthetic candles only."""

from __future__ import annotations

import logging
import math
from dataclasses import fields
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml
from tests.fixtures import analyze_engine_legacy as legacy

import jarvise_analyze.engine as engine
import jarvise_analyze.settings as settings_mod
from jarvise_analyze.engine import analyze_mtf, analyze_snapshot, htf_timeframe, mtf_enabled
from jarvise_analyze.explain import confidence_breakdown
from jarvise_analyze.settings import (
    ANALYZER_ENV_NAMES,
    DEFAULT_ANALYZER_SETTINGS,
    FLOAT_ENV_SPECS,
    HTF_ENV,
    MTF_ENV,
    UNWIRED_ENV_NAMES,
    AnalyzerSettings,
    load_analyzer_settings,
)

_DEFAULTS: tuple[tuple[str, str | None, object], ...] = (
    ("confidence_threshold", "CONFIDENCE_THRESHOLD", 0.55),
    ("atr_stop_mult", "ATR_STOP_MULT", 1.5),
    ("range_ema_pct", "RANGE_EMA_PCT", 0.015),
    ("chaotic_atr_pct", "CHAOTIC_ATR_PCT", 0.05),
    ("htf_enabled", None, True),
    ("htf_tf", "DEFAULT_HTF", "1d"),
    ("conf_base", None, 0.6),
    ("conf_rsi_bonus", None, 0.15),
    ("conf_rsi_penalty", None, 0.35),
    ("conf_rsi_extreme", None, 0.1),
    ("conf_ema20_penalty", None, 0.1),
    ("conf_min", None, 0.05),
    ("conf_max", None, 0.95),
    ("conf_rsi_long_lo", None, 45.0),
    ("conf_rsi_long_hi", None, 70.0),
    ("conf_rsi_short_lo", None, 30.0),
    ("conf_rsi_short_hi", None, 55.0),
    ("conf_rsi_long_os", None, 30.0),
    ("conf_rsi_short_ob", None, 70.0),
    ("conf_rsi_long_ob", None, 75.0),
    ("conf_rsi_short_os", None, 25.0),
    ("conf_rsi_conflict_long", None, 30.0),
    ("conf_rsi_conflict_short", None, 70.0),
    ("conf_insufficient", None, 0.1),
    ("conf_chaotic", None, 0.25),
    ("conf_range", None, 0.4),
    ("conf_no_stack", None, 0.35),
    ("base_size_pct", "BASE_SIZE_PCT", 1.5),
    ("max_size_pct", "MAX_SIZE_PCT", 2.0),
)

_MTF_CASES: tuple[tuple[str | None, bool], ...] = (
    (None, True),
    ("", True),
    (" ", False),
    ("true", True),
    ("TRUE", True),
    (" on ", True),
    ("1", True),
    ("yes", True),
    ("false", False),
    ("0", False),
    ("off", False),
    ("garbage", False),
)

_HTF_CASES: tuple[tuple[str | None, str], ...] = (
    (None, "1d"),
    ("", "1d"),
    (" ", "1d"),
    ("4h", "4h"),
    (" 1d ", "1d"),
)


@pytest.fixture(autouse=True)
def _isolate_analyzer_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ANALYZER_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    settings_mod._WARNED.clear()


def _trend(**overrides: object) -> dict[str, object]:
    candle: dict[str, object] = {
        "symbol": "BTCUSDT",
        "timeframe": "4h",
        "timestamp": 1_700_000_000_000,
        "close": 110.0,
        "atr_14": 1.0,
        "rsi_14": 55.0,
        "ema_20": 100.0,
        "ema_200": 80.0,
    }
    candle.update(overrides)
    return candle


def _bar(**overrides: object) -> dict[str, object]:
    candle: dict[str, object] = {
        "symbol": "BTCUSDT",
        "timeframe": "4h",
        "timestamp": 1_700_000_000_000,
        "close": 100.0,
        "atr_14": 1.0,
        "rsi_14": 40.0,
        "ema_20": 100.0,
        "ema_200": 80.0,
    }
    candle.update(overrides)
    return candle


class _Consumer(NamedTuple):
    field: str
    raw: str
    candle: dict[str, object]
    regime: str
    confidence: float
    steps_change: bool


def _short(**overrides: object) -> dict[str, object]:
    candle = _bar(close=80.0, ema_20=80.0, ema_200=100.0, rsi_14=40.0, atr_14=1.0)
    candle.update(overrides)
    return candle


# One crafted candle per env-capable float. conf_no_stack is covered separately:
# with a positive range gap it never runs for finite EMAs.
_CONSUMER_CASES: tuple[_Consumer, ...] = (
    _Consumer("range_ema_pct", "0.25", _bar(ema_20=110.0, ema_200=90.0, rsi_14=55.0), "range", 0.4, True),
    _Consumer(
        "chaotic_atr_pct",
        "0.1",
        _bar(ema_20=120.0, ema_200=80.0, atr_14=6.0, rsi_14=20.0),
        "trend_up",
        0.15,
        True,
    ),
    _Consumer("conf_base", "0.8", _bar(), "trend_up", 0.8, True),
    _Consumer("conf_rsi_bonus", "0.05", _bar(rsi_14=55.0), "trend_up", 0.65, True),
    _Consumer("conf_rsi_penalty", "0.1", _bar(rsi_14=20.0), "trend_up", 0.5, True),
    _Consumer("conf_rsi_extreme", "0.2", _bar(rsi_14=80.0), "trend_up", 0.4, True),
    _Consumer("conf_ema20_penalty", "0.2", _bar(close=90.0, rsi_14=40.0), "trend_up", 0.4, True),
    _Consumer("conf_min", "0.4", _bar(rsi_14=20.0), "trend_up", 0.4, False),
    _Consumer("conf_max", "0.7", _bar(close=110.0, rsi_14=55.0), "trend_up", 0.7, False),
    _Consumer("conf_rsi_long_lo", "40", _bar(rsi_14=40.0), "trend_up", 0.75, True),
    _Consumer("conf_rsi_long_hi", "72", _bar(rsi_14=72.0), "trend_up", 0.75, True),
    _Consumer("conf_rsi_short_lo", "28", _short(rsi_14=28.0), "trend_down", 0.75, True),
    _Consumer("conf_rsi_short_hi", "60", _short(rsi_14=60.0), "trend_down", 0.75, True),
    _Consumer("conf_rsi_long_os", "35", _bar(rsi_14=32.0), "trend_up", 0.25, True),
    _Consumer("conf_rsi_short_ob", "65", _short(rsi_14=68.0), "trend_down", 0.25, True),
    _Consumer("conf_rsi_long_ob", "70", _bar(rsi_14=72.0), "trend_up", 0.5, True),
    _Consumer("conf_rsi_short_os", "30", _short(rsi_14=28.0), "trend_down", 0.5, True),
    _Consumer(
        "conf_rsi_conflict_long",
        "40",
        _bar(ema_20=120.0, ema_200=80.0, atr_14=6.0, rsi_14=35.0),
        "chaotic",
        0.25,
        True,
    ),
    _Consumer(
        "conf_rsi_conflict_short",
        "60",
        _short(ema_200=120.0, atr_14=6.0, rsi_14=65.0),
        "chaotic",
        0.25,
        True,
    ),
    _Consumer("conf_insufficient", "0.2", _bar(close=None), "chaotic", 0.2, True),
    _Consumer(
        "conf_chaotic",
        "0.5",
        _bar(ema_20=120.0, ema_200=80.0, atr_14=8.0, rsi_14=20.0),
        "chaotic",
        0.5,
        True,
    ),
    _Consumer(
        "conf_range",
        "0.2",
        _bar(ema_20=100.5, ema_200=99.5, rsi_14=50.0),
        "range",
        0.2,
        True,
    ),
)


@pytest.mark.parametrize(("field", "legacy_name", "expected"), _DEFAULTS)
def test_default_equals_legacy_literal(field: str, legacy_name: str | None, expected: object) -> None:
    assert getattr(DEFAULT_ANALYZER_SETTINGS, field) == expected
    if legacy_name is not None:
        assert getattr(legacy, legacy_name) == expected


def test_empty_settings_matches_default_instance() -> None:
    assert AnalyzerSettings() == DEFAULT_ANALYZER_SETTINGS
    assert load_analyzer_settings({}) == DEFAULT_ANALYZER_SETTINGS


@pytest.mark.parametrize(
    ("alias", "field"),
    [
        ("CONFIDENCE_THRESHOLD", "confidence_threshold"),
        ("ATR_STOP_MULT", "atr_stop_mult"),
        ("RANGE_EMA_PCT", "range_ema_pct"),
        ("CHAOTIC_ATR_PCT", "chaotic_atr_pct"),
        ("MAX_SIZE_PCT", "max_size_pct"),
        ("BASE_SIZE_PCT", "base_size_pct"),
        ("DEFAULT_HTF", "htf_tf"),
    ],
)
def test_engine_alias_matches_default(alias: str, field: str) -> None:
    assert getattr(engine, alias) == getattr(DEFAULT_ANALYZER_SETTINGS, field)


def test_aliases_ignore_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ANALYZE_RANGE_EMA_PCT", "0.5")
    monkeypatch.setenv("JARVISE_ANALYZE_ATR_STOP_MULT", "9")
    monkeypatch.setenv("JARVISE_ANALYZE_CONFIDENCE_THRESHOLD", "0.99")
    monkeypatch.setenv("JARVISE_ANALYZE_BASE_SIZE_PCT", "0.01")
    monkeypatch.setenv("JARVISE_ANALYZE_MAX_SIZE_PCT", "0.01")
    assert engine.RANGE_EMA_PCT == 0.015
    assert engine.ATR_STOP_MULT == 1.5
    assert engine.CONFIDENCE_THRESHOLD == 0.55
    assert engine.BASE_SIZE_PCT == 1.5
    assert engine.MAX_SIZE_PCT == 2.0


def test_cross_layer_env_does_not_change_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ANALYZE_ATR_STOP_MULT", "9")
    monkeypatch.setenv("JARVISE_ANALYZE_CONFIDENCE_THRESHOLD", "0.99")
    monkeypatch.setenv("JARVISE_ANALYZE_BASE_SIZE_PCT", "0.01")
    monkeypatch.setenv("JARVISE_ANALYZE_MAX_SIZE_PCT", "0.01")
    candle = _trend()
    assert analyze_snapshot(candle) == legacy.analyze_snapshot(candle)


def test_consumer_cases_cover_every_float_env() -> None:
    covered = {case.field for case in _CONSUMER_CASES}
    assert covered | {"conf_no_stack"} == {spec.field for spec in FLOAT_ENV_SPECS}


@pytest.mark.parametrize("case", _CONSUMER_CASES, ids=lambda case: case.field)
def test_env_override_changes_snapshot_and_ladder(
    case: _Consumer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = next(item for item in FLOAT_ENV_SPECS if item.field == case.field)
    monkeypatch.setenv(spec.env_name, case.raw)
    loaded = load_analyzer_settings()
    assert getattr(loaded, spec.field) == float(case.raw)
    for item in fields(DEFAULT_ANALYZER_SETTINGS):
        if item.name == spec.field:
            continue
        assert getattr(loaded, item.name) == getattr(DEFAULT_ANALYZER_SETTINGS, item.name)

    baseline = analyze_snapshot(case.candle, settings=DEFAULT_ANALYZER_SETTINGS)
    snap = analyze_snapshot(case.candle)
    ladder = confidence_breakdown(case.candle)
    base_ladder = confidence_breakdown(case.candle, settings=DEFAULT_ANALYZER_SETTINGS)
    assert baseline["regime_state"] != case.regime or baseline["confidence_score"] != case.confidence
    assert snap["regime_state"] == case.regime
    assert snap["confidence_score"] == case.confidence
    assert ladder["total"] == snap["confidence_score"]
    assert ladder["regime"] == snap["regime_state"]
    if case.steps_change:
        assert ladder["steps"] != base_ladder["steps"]
    else:
        # conf_min / conf_max clamp the published total. The raw step deltas stay.
        assert ladder["steps"] == base_ladder["steps"]
        assert ladder["total"] != base_ladder["total"]


def test_conf_no_stack_is_unreachable_for_finite_emas(monkeypatch: pytest.MonkeyPatch) -> None:
    # The else branch needs ema20 == ema200. That gap is 0, and a positive
    # RANGE_EMA_PCT takes the range branch first. Non-finite EMAs are
    # insufficient data and never reach it either. The override is still stored.
    monkeypatch.setenv("JARVISE_ANALYZE_CONF_NO_STACK", "0.99")
    loaded = load_analyzer_settings()
    assert loaded.conf_no_stack == 0.99
    assert loaded.range_ema_pct > 0
    candles = (
        _bar(),
        _short(),
        _bar(ema_20=100.5, ema_200=99.5, rsi_14=50.0),
        _bar(ema_20=100.0, ema_200=100.0, rsi_14=50.0),
        _bar(ema_20=120.0, ema_200=80.0, atr_14=8.0, rsi_14=20.0),
        _bar(close=None),
        _bar(ema_20=float("nan")),
        _bar(ema_200=float("inf")),
    )
    for candle in candles:
        snap = analyze_snapshot(candle)
        assert snap == analyze_snapshot(candle, settings=DEFAULT_ANALYZER_SETTINGS)
        ladder = confidence_breakdown(candle)
        assert ladder["total"] == snap["confidence_score"]
        assert ladder == confidence_breakdown(candle, settings=DEFAULT_ANALYZER_SETTINGS)

    equal = _bar(ema_20=100.0, ema_200=100.0, rsi_14=50.0)
    nudged = AnalyzerSettings(conf_no_stack=0.01)
    via_settings = analyze_snapshot(equal, settings=nudged)
    assert (
        abs(float(equal["ema_20"]) - float(equal["ema_200"])) / float(equal["close"]) < nudged.range_ema_pct
    )
    assert via_settings["regime_state"] == "range"
    assert via_settings["confidence_score"] == DEFAULT_ANALYZER_SETTINGS.conf_range
    ranged = AnalyzerSettings(conf_range=0.2)
    assert analyze_snapshot(equal, settings=ranged)["confidence_score"] == 0.2
    assert confidence_breakdown(equal, settings=ranged)["total"] == 0.2


def test_conf_no_stack_applies_when_range_ema_pct_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    # Zero is an accepted override. Equal EMAs have gap 0, and 0 < 0 is false,
    # so the range branch is skipped and the else branch publishes CONF_NO_STACK.
    # ATR stays at 1% of price, under the 5% chaotic threshold.
    monkeypatch.setenv("JARVISE_ANALYZE_RANGE_EMA_PCT", "0")
    monkeypatch.setenv("JARVISE_ANALYZE_CONF_NO_STACK", "0.99")
    loaded = load_analyzer_settings()
    assert loaded.range_ema_pct == 0.0
    assert loaded.conf_no_stack == 0.99
    assert loaded.conf_range == DEFAULT_ANALYZER_SETTINGS.conf_range

    equal = _bar(ema_20=100.0, ema_200=100.0, rsi_14=50.0)
    snap = analyze_snapshot(equal)
    ladder = confidence_breakdown(equal)
    assert snap["regime_state"] == "range"
    assert snap["confidence_score"] == loaded.conf_no_stack
    assert ladder["total"] == snap["confidence_score"]
    assert ladder["total"] != loaded.conf_range

    default_snap = analyze_snapshot(equal, settings=DEFAULT_ANALYZER_SETTINGS)
    assert default_snap["regime_state"] == "range"
    assert default_snap["confidence_score"] == DEFAULT_ANALYZER_SETTINGS.conf_range

    zero_gap = AnalyzerSettings(range_ema_pct=0.0)
    via_settings = analyze_snapshot(equal, settings=zero_gap)
    via_ladder = confidence_breakdown(equal, settings=zero_gap)
    assert via_settings["regime_state"] == "range"
    assert via_settings["confidence_score"] == DEFAULT_ANALYZER_SETTINGS.conf_no_stack
    assert via_ladder["total"] == via_settings["confidence_score"]


@pytest.mark.parametrize(
    "raw",
    ["nope", "nan", "NaN", "inf", "+inf", "-inf", "-0.01", "1.5"],
)
def test_invalid_env_falls_back(
    raw: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_mod._WARNED.clear()
    monkeypatch.setenv("JARVISE_ANALYZE_CONF_BASE", raw)
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        loaded = load_analyzer_settings()
        candle = _trend(rsi_14=40.0)
        snap = analyze_snapshot(candle)
    assert loaded.conf_base == 0.6
    assert any("JARVISE_ANALYZE_CONF_BASE" in rec.getMessage() for rec in caplog.records)
    assert snap == legacy.analyze_snapshot(candle)
    assert math.isfinite(snap["confidence_score"])


def test_blank_env_is_unset_without_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        blank = load_analyzer_settings({"JARVISE_ANALYZE_CONF_BASE": "   "})
        missing = load_analyzer_settings({})
    assert blank.conf_base == missing.conf_base == 0.6
    assert caplog.records == []


def test_zero_is_a_real_override() -> None:
    loaded = load_analyzer_settings({"JARVISE_ANALYZE_CONF_BASE": "0"})
    assert loaded.conf_base == 0.0


def test_scientific_notation_is_accepted() -> None:
    loaded = load_analyzer_settings({"JARVISE_ANALYZE_RANGE_EMA_PCT": "1e-2"})
    assert loaded.range_ema_pct == pytest.approx(0.01)


def test_invalid_warning_is_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        load_analyzer_settings({"JARVISE_ANALYZE_CONF_BASE": "nope"})
        load_analyzer_settings({"JARVISE_ANALYZE_CONF_BASE": "nope"})
    hits = [rec for rec in caplog.records if "JARVISE_ANALYZE_CONF_BASE" in rec.getMessage()]
    assert len(hits) == 1


def test_non_string_env_falls_back() -> None:
    loaded = load_analyzer_settings({"JARVISE_ANALYZE_CONF_BASE": 0.2})  # type: ignore[dict-item]
    assert loaded.conf_base == 0.6


def test_conf_min_above_max_uses_defaults(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        loaded = load_analyzer_settings(
            {
                "JARVISE_ANALYZE_CONF_MIN": "0.9",
                "JARVISE_ANALYZE_CONF_MAX": "0.2",
            }
        )
    assert loaded.conf_min == 0.05
    assert loaded.conf_max == 0.95
    assert any("CONF_MIN" in rec.getMessage() for rec in caplog.records)


def test_rsi_band_lo_above_hi_uses_defaults() -> None:
    loaded = load_analyzer_settings(
        {
            "JARVISE_ANALYZE_CONF_RSI_LONG_LO": "80",
            "JARVISE_ANALYZE_CONF_RSI_LONG_HI": "40",
        }
    )
    assert loaded.conf_rsi_long_lo == 45.0
    assert loaded.conf_rsi_long_hi == 70.0
    short = load_analyzer_settings({"JARVISE_ANALYZE_CONF_RSI_SHORT_LO": "90"})
    assert short.conf_rsi_short_lo == 30.0
    assert short.conf_rsi_short_hi == 55.0


def test_unwired_env_names_do_not_change_settings() -> None:
    loaded = load_analyzer_settings(
        {
            "JARVISE_ANALYZE_CONFIDENCE_THRESHOLD": "0.99",
            "JARVISE_ANALYZE_ATR_STOP_MULT": "9",
            "JARVISE_ANALYZE_BASE_SIZE_PCT": "0.01",
            "JARVISE_ANALYZE_MAX_SIZE_PCT": "0.01",
        }
    )
    assert loaded.confidence_threshold == 0.55
    assert loaded.atr_stop_mult == 1.5
    assert loaded.base_size_pct == 1.5
    assert loaded.max_size_pct == 2.0


@pytest.mark.parametrize(("raw", "expected"), _MTF_CASES)
def test_mtf_env_matches_legacy(
    monkeypatch: pytest.MonkeyPatch,
    raw: str | None,
    expected: bool,
) -> None:
    if raw is None:
        monkeypatch.delenv("JARVISE_ANALYZE_MTF", raising=False)
    else:
        monkeypatch.setenv("JARVISE_ANALYZE_MTF", raw)
    assert mtf_enabled() is expected
    assert mtf_enabled() is legacy.mtf_enabled()
    assert load_analyzer_settings().htf_enabled is expected


@pytest.mark.parametrize(("raw", "expected"), _HTF_CASES)
def test_htf_env_matches_legacy(
    monkeypatch: pytest.MonkeyPatch,
    raw: str | None,
    expected: str,
) -> None:
    if raw is None:
        monkeypatch.delenv("JARVISE_ANALYZE_HTF", raising=False)
    else:
        monkeypatch.setenv("JARVISE_ANALYZE_HTF", raw)
    assert htf_timeframe() == expected
    assert htf_timeframe() == legacy.htf_timeframe()
    assert load_analyzer_settings().htf_tf == expected


def test_explicit_settings_beat_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ANALYZE_RANGE_EMA_PCT", "0.5")
    candle = _trend()
    from_env = analyze_snapshot(candle)
    from_default = analyze_snapshot(candle, settings=DEFAULT_ANALYZER_SETTINGS)
    assert from_env["regime_state"] == "range"
    assert from_default["regime_state"] == "trend_up"
    assert from_default == legacy.analyze_snapshot(candle)


def test_confidence_kwarg_beats_settings() -> None:
    candle = _trend()
    strict = AnalyzerSettings(confidence_threshold=0.99)
    blocked = analyze_snapshot(candle, settings=strict)
    allowed = analyze_snapshot(candle, settings=strict, confidence_threshold=0.5)
    assert blocked["action"] == "flat"
    assert allowed["action"] == "long"
    assert allowed["confidence_score"] == blocked["confidence_score"]


def test_raising_range_ema_pct_turns_trend_into_range() -> None:
    # Gap is 2/100 = 0.02, above the 0.015 default and below 0.03.
    candle = _trend(close=100.0, ema_20=102.0, ema_200=100.0, rsi_14=55.0, atr_14=1.0)
    assert analyze_snapshot(candle)["regime_state"] == "trend_up"
    widened = AnalyzerSettings(range_ema_pct=0.03)
    changed = analyze_snapshot(candle, settings=widened)
    ladder = confidence_breakdown(candle, settings=widened)
    assert changed["regime_state"] == "range"
    assert changed["action"] == "flat"
    assert ladder["regime"] == "range"
    assert ladder["total"] == changed["confidence_score"]


def test_conflict_threshold_is_separate_from_confidence_band() -> None:
    borderline = _trend(close=100.0, ema_20=120.0, ema_200=80.0, atr_14=5.0, rsi_14=31.0)
    assert analyze_snapshot(borderline)["regime_state"] == "trend_up"
    wider_conflict = AnalyzerSettings(conf_rsi_conflict_long=40.0)
    assert analyze_snapshot(borderline, settings=wider_conflict)["regime_state"] == "chaotic"
    quiet = _trend(close=100.0, ema_20=120.0, ema_200=80.0, atr_14=1.0, rsi_14=31.0)
    assert (
        analyze_snapshot(quiet, settings=wider_conflict)["confidence_score"]
        == analyze_snapshot(quiet)["confidence_score"]
    )


def test_conf_base_changes_score_and_ladder() -> None:
    candle = _trend(rsi_14=40.0, close=100.0, ema_20=100.0)
    assert analyze_snapshot(candle)["confidence_score"] == 0.6
    bumped = AnalyzerSettings(conf_base=0.8)
    snap = analyze_snapshot(candle, settings=bumped)
    assert snap["confidence_score"] == 0.8
    assert confidence_breakdown(candle, settings=bumped)["total"] == 0.8


def test_analyze_mtf_ignores_htf_enabled_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ANALYZE_MTF", "false")
    assert mtf_enabled() is False
    ltf = _trend()
    htf = _trend(timeframe="1d", timestamp=1_699_000_000_000)
    out = analyze_mtf(ltf, htf, settings=AnalyzerSettings(htf_enabled=False))
    assert out["mtf_reason"] == "htf_confirm"
    assert out["action"] == "long"


def test_default_ladder_labels_stay_literal() -> None:
    candle = {
        "symbol": "ETHUSDT",
        "timeframe": "4h",
        "timestamp": 1_700_000_000_000,
        "close": 2687.0,
        "atr_14": 40.0,
        "rsi_14": 49.0,
        "ema_20": 2700.0,
        "ema_200": 2560.0,
    }
    labels = [step["label"] for step in confidence_breakdown(candle)["steps"]]
    assert labels == [
        "ฐาน trend_up",
        "RSI 49 อยู่ในโซน 45–70 (+0.15)",
        "ราคาปิดต่ำกว่า EMA20 (−0.10)",
    ]


def test_explain_threshold_kwarg_wins() -> None:
    ladder = confidence_breakdown(_trend(), confidence_threshold=0.42)
    assert ladder["gates"]["flat_below"] == 0.42
    assert ladder["gates"]["doctrine_free_approve"] == 0.70


def test_analyze_cli_confidence_default_and_help() -> None:
    from jarvise_analyze.cli import build_parser

    parser = build_parser()
    action = next(item for item in parser._actions if "--confidence-threshold" in item.option_strings)
    assert action.default == 0.55
    assert action.help == "FLAT below this confidence (default: 0.55)"


def test_compose_blank_values_stay_at_code_defaults(caplog: pytest.LogCaptureFixture) -> None:
    blank = {spec.env_name: "" for spec in FLOAT_ENV_SPECS}
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        assert load_analyzer_settings(blank) == DEFAULT_ANALYZER_SETTINGS
    assert caplog.records == []


def test_defaults_pass_rsi_group_validation(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        built = AnalyzerSettings()
    assert caplog.records == []
    assert (
        built.conf_rsi_long_os <= built.conf_rsi_long_lo <= built.conf_rsi_long_hi <= built.conf_rsi_long_ob
    )
    assert (
        built.conf_rsi_short_os
        <= built.conf_rsi_short_lo
        <= built.conf_rsi_short_hi
        <= built.conf_rsi_short_ob
    )
    assert built == DEFAULT_ANALYZER_SETTINGS


def test_invalid_rsi_side_restores_the_whole_group(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        long_env = load_analyzer_settings(
            {
                "JARVISE_ANALYZE_CONF_RSI_LONG_OS": "80",
                "JARVISE_ANALYZE_CONF_RSI_LONG_OB": "20",
            }
        )
        long_again = load_analyzer_settings(
            {
                "JARVISE_ANALYZE_CONF_RSI_LONG_OS": "80",
                "JARVISE_ANALYZE_CONF_RSI_LONG_OB": "20",
            }
        )
    assert long_env == long_again
    assert long_env.conf_rsi_long_os == 30.0
    assert long_env.conf_rsi_long_lo == 45.0
    assert long_env.conf_rsi_long_hi == 70.0
    assert long_env.conf_rsi_long_ob == 75.0
    assert long_env.conf_rsi_short_os == 25.0
    assert long_env.conf_rsi_short_lo == 30.0
    assert long_env.conf_rsi_short_hi == 55.0
    assert long_env.conf_rsi_short_ob == 70.0
    assert long_env.conf_rsi_long_os <= long_env.conf_rsi_long_lo
    assert long_env.conf_rsi_long_hi <= long_env.conf_rsi_long_ob
    for item in fields(long_env):
        value = getattr(long_env, item.name)
        if isinstance(value, float):
            assert math.isfinite(value)
    assert len([rec for rec in caplog.records if "CONF_RSI_LONG" in rec.getMessage()]) == 1

    short_env = load_analyzer_settings(
        {
            "JARVISE_ANALYZE_CONF_RSI_SHORT_OS": "80",
            "JARVISE_ANALYZE_CONF_RSI_SHORT_OB": "20",
        }
    )
    assert short_env.conf_rsi_short_os == 25.0
    assert short_env.conf_rsi_short_lo == 30.0
    assert short_env.conf_rsi_short_hi == 55.0
    assert short_env.conf_rsi_short_ob == 70.0
    assert short_env.conf_rsi_long_os == 30.0
    assert short_env.conf_rsi_long_ob == 75.0

    # A valid OS/OB on the same side is not kept when the side chain is broken.
    mixed = load_analyzer_settings(
        {
            "JARVISE_ANALYZE_CONF_RSI_LONG_OS": "20",
            "JARVISE_ANALYZE_CONF_RSI_LONG_LO": "80",
            "JARVISE_ANALYZE_CONF_RSI_LONG_HI": "40",
            "JARVISE_ANALYZE_CONF_RSI_LONG_OB": "90",
        }
    )
    assert mixed.conf_rsi_long_os == 30.0
    assert mixed.conf_rsi_long_lo == 45.0
    assert mixed.conf_rsi_long_hi == 70.0
    assert mixed.conf_rsi_long_ob == 75.0


def test_rsi_equal_bounds_are_accepted(caplog: pytest.LogCaptureFixture) -> None:
    raw = {
        "JARVISE_ANALYZE_CONF_RSI_LONG_OS": "40",
        "JARVISE_ANALYZE_CONF_RSI_LONG_LO": "40",
        "JARVISE_ANALYZE_CONF_RSI_LONG_HI": "40",
        "JARVISE_ANALYZE_CONF_RSI_LONG_OB": "40",
        "JARVISE_ANALYZE_CONF_RSI_SHORT_OS": "33",
        "JARVISE_ANALYZE_CONF_RSI_SHORT_LO": "33",
        "JARVISE_ANALYZE_CONF_RSI_SHORT_HI": "33",
        "JARVISE_ANALYZE_CONF_RSI_SHORT_OB": "33",
    }
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        loaded = load_analyzer_settings(raw)
        built = AnalyzerSettings(
            conf_rsi_long_os=40.0,
            conf_rsi_long_lo=40.0,
            conf_rsi_long_hi=40.0,
            conf_rsi_long_ob=40.0,
            conf_rsi_short_os=33.0,
            conf_rsi_short_lo=33.0,
            conf_rsi_short_hi=33.0,
            conf_rsi_short_ob=33.0,
        )
    assert caplog.records == []
    assert loaded.conf_rsi_long_os == loaded.conf_rsi_long_ob == 40.0
    assert loaded.conf_rsi_short_os == loaded.conf_rsi_short_ob == 33.0
    assert built == loaded


def test_invalid_side_keeps_the_other_sides_overrides(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        loaded = load_analyzer_settings(
            {
                "JARVISE_ANALYZE_CONF_RSI_LONG_OS": "80",
                "JARVISE_ANALYZE_CONF_RSI_LONG_OB": "20",
                "JARVISE_ANALYZE_CONF_RSI_SHORT_LO": "40",
                "JARVISE_ANALYZE_CONF_RSI_SHORT_HI": "50",
            }
        )
        built = AnalyzerSettings(
            conf_rsi_long_os=80.0,
            conf_rsi_long_ob=20.0,
            conf_rsi_short_lo=40.0,
            conf_rsi_short_hi=50.0,
        )
    assert loaded.conf_rsi_long_os == 30.0
    assert loaded.conf_rsi_long_lo == 45.0
    assert loaded.conf_rsi_long_hi == 70.0
    assert loaded.conf_rsi_long_ob == 75.0
    assert loaded.conf_rsi_short_os == 25.0
    assert loaded.conf_rsi_short_lo == 40.0
    assert loaded.conf_rsi_short_hi == 50.0
    assert loaded.conf_rsi_short_ob == 70.0
    assert built == loaded
    assert any("CONF_RSI_LONG" in rec.getMessage() for rec in caplog.records)


def test_conflict_rsi_stays_inside_zero_to_one_hundred(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="jarvise_analyze.settings"):
        edges = load_analyzer_settings(
            {
                "JARVISE_ANALYZE_CONF_RSI_CONFLICT_LONG": "0",
                "JARVISE_ANALYZE_CONF_RSI_CONFLICT_SHORT": "100",
            }
        )
        rejected = load_analyzer_settings({"JARVISE_ANALYZE_CONF_RSI_CONFLICT_LONG": "101"})
        high = AnalyzerSettings(conf_rsi_conflict_long=101.0)
        low = AnalyzerSettings(conf_rsi_conflict_short=-0.1)
        missing = AnalyzerSettings(conf_rsi_conflict_long=float("nan"))
    assert edges.conf_rsi_conflict_long == 0.0
    assert edges.conf_rsi_conflict_short == 100.0
    assert rejected.conf_rsi_conflict_long == 30.0
    assert high.conf_rsi_conflict_long == 30.0
    assert low.conf_rsi_conflict_short == 70.0
    assert missing.conf_rsi_conflict_long == 30.0
    assert math.isfinite(high.conf_rsi_conflict_long)
    assert math.isfinite(missing.conf_rsi_conflict_long)


def test_non_finite_rsi_group_restores_defaults() -> None:
    built = AnalyzerSettings(conf_rsi_long_os=float("nan"), conf_rsi_long_ob=20.0)
    assert built.conf_rsi_long_os == 30.0
    assert built.conf_rsi_long_lo == 45.0
    assert built.conf_rsi_long_hi == 70.0
    assert built.conf_rsi_long_ob == 75.0
    assert (
        built.conf_rsi_long_os <= built.conf_rsi_long_lo <= built.conf_rsi_long_hi <= built.conf_rsi_long_ob
    )
    clamped = AnalyzerSettings(conf_min=float("nan"), conf_max=0.2)
    assert clamped.conf_min == 0.05
    assert clamped.conf_max == 0.95
    assert math.isfinite(clamped.conf_min) and math.isfinite(clamped.conf_max)


def test_compose_forwards_analyzer_local_env_only() -> None:
    root = Path(__file__).resolve().parents[1]
    doc = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    capable = [spec.env_name for spec in FLOAT_ENV_SPECS] + [MTF_ENV, HTF_ENV]
    for service in ("jobs", "web"):
        env = _compose_env(doc, service)
        for name in capable:
            assert name in env, f"{service} is missing {name}"
        for spec in FLOAT_ENV_SPECS:
            assert env[spec.env_name] == f"${{{spec.env_name}:-}}"
        assert env[MTF_ENV] == "${JARVISE_ANALYZE_MTF:-true}"
        assert env[HTF_ENV] == "${JARVISE_ANALYZE_HTF:-1d}"
        for name in UNWIRED_ENV_NAMES:
            assert name not in env
    for service, body in doc["services"].items():
        if service in {"jobs", "web"}:
            continue
        env = body.get("environment") or []
        text = "\n".join(env) if isinstance(env, list) else str(env)
        for spec in FLOAT_ENV_SPECS:
            assert spec.env_name not in text, service
        for name in UNWIRED_ENV_NAMES:
            assert name not in text, service
    assert "JARVISE_ANALYZE_" not in (root / "docker-compose.prod.yml").read_text(encoding="utf-8")
    for path in (root / "infra").rglob("*"):
        if path.suffix not in {".yml", ".yaml"}:
            continue
        assert "JARVISE_ANALYZE_" not in path.read_text(encoding="utf-8"), path


def _compose_env(doc: dict[str, object], service: str) -> dict[str, str]:
    services = doc["services"]
    assert isinstance(services, dict)
    body = services[service]
    assert isinstance(body, dict)
    raw = body["environment"]
    assert isinstance(raw, list)
    parsed: dict[str, str] = {}
    for item in raw:
        assert isinstance(item, str)
        key, sep, value = item.partition("=")
        assert sep == "="
        parsed[key] = value
    return parsed
