"""Analyzer settings: defaults, env precedence, and live wiring. Synthetic candles only."""

from __future__ import annotations

import logging
import math
from dataclasses import fields

import pytest
from tests.fixtures import analyze_engine_legacy as legacy

import jarvise_analyze.engine as engine
import jarvise_analyze.settings as settings_mod
from jarvise_analyze.engine import analyze_mtf, analyze_snapshot, htf_timeframe, mtf_enabled
from jarvise_analyze.explain import confidence_breakdown
from jarvise_analyze.settings import (
    ANALYZER_ENV_NAMES,
    DEFAULT_ANALYZER_SETTINGS,
    FLOAT_ENV_SPECS,
    AnalyzerSettings,
    _FloatEnv,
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


def _alternate(spec: _FloatEnv) -> float:
    default = float(getattr(DEFAULT_ANALYZER_SETTINGS, spec.field))
    up = math.nextafter(default, spec.hi + 1.0)
    if spec.lo <= up <= spec.hi and up != default:
        return up
    down = math.nextafter(default, spec.lo - 1.0)
    if spec.lo <= down <= spec.hi and down != default:
        return down
    raise AssertionError(spec.field)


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


@pytest.mark.parametrize("spec", FLOAT_ENV_SPECS, ids=lambda spec: spec.field)
def test_each_local_env_override_is_wired(spec: _FloatEnv) -> None:
    candidate = _alternate(spec)
    text = repr(candidate)
    loaded = load_analyzer_settings({spec.env_name: text})
    expect = DEFAULT_ANALYZER_SETTINGS
    assert getattr(loaded, spec.field) == float(text)
    for item in fields(expect):
        if item.name == spec.field:
            continue
        assert getattr(loaded, item.name) == getattr(expect, item.name)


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
