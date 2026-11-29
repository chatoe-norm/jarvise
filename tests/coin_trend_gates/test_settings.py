"""Catalog defaults, env override, the ADX pair rule, and bad-value fallback."""

from __future__ import annotations

import logging

import pytest
from tests.jarvise_trader_s1.locked_defaults import LOCKED_DEFAULTS, clear_live_env

from jarvise_trader.catalog import env_name_for
from jarvise_trader.settings import load_trader_settings


@pytest.fixture(autouse=True)
def _strip_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)


def test_coin_trend_defaults_match_the_locked_catalog() -> None:
    settings = load_trader_settings(None)
    assert settings["COIN_TREND_GATES_MODE"] == "shadow"
    assert settings["COIN_TREND_ADX_PERIOD"] == 14
    assert settings["COIN_TREND_ADX_TREND_MIN"] == pytest.approx(25)
    assert settings["COIN_TREND_ADX_SKIP_BELOW"] == pytest.approx(20)
    assert settings["COIN_TREND_REQUIRE_DI_ALIGN"] is True
    assert settings["COIN_TREND_PIVOT_N"] == 2
    assert settings["COIN_TREND_REQUIRE_STRUCTURE"] is True
    assert settings["COIN_TREND_ATR_PERIOD"] == 14
    assert settings["COIN_TREND_EMA_PERIOD"] == 50
    assert settings["COIN_TREND_EMA_SLOPE_LAG"] == 3
    assert settings["COIN_TREND_SR_BUFFER_ATR"] == pytest.approx(0.5)
    assert settings["COIN_TREND_SR_LOOKBACK_BARS"] == 60
    assert settings["COIN_TREND_SR_MIN_TOUCHES"] == 2
    assert settings["COIN_TREND_MAJORS"] == (
        "BTCUSDT",
        "ETHUSDT",
        "BNBUSDT",
        "SOLUSDT",
        "ADAUSDT",
        "DOGEUSDT",
        "XRPUSDT",
    )
    assert settings["COIN_TREND_MAJORS_MAX_PER_SIDE"] == 1
    assert settings["COIN_TREND_SCORE_W_ADX"] == pytest.approx(40)
    assert settings["COIN_TREND_SCORE_W_DI"] == pytest.approx(20)
    assert settings["COIN_TREND_SCORE_W_STRUCTURE"] == pytest.approx(25)
    assert settings["COIN_TREND_SCORE_W_SR"] == pytest.approx(15)
    assert settings["COIN_TREND_REPRICE_MIN_SCORE_GAIN"] == pytest.approx(10)
    assert settings["COIN_TREND_ATR_AVG_WINDOW"] == 50
    assert settings["COIN_TREND_RISK_CAP_PCT"] == pytest.approx(6)
    assert settings["COIN_TREND_STRUCT_STOP_ATR_MULT"] == pytest.approx(0.75)
    assert settings["COIN_TREND_STRUCT_PIVOT_N_1H"] == 3
    assert settings["COIN_TREND_TARGET_ROOM_MIN_TOUCHES"] == 2
    assert settings["COIN_TREND_TARGET_ROOM_R"] == pytest.approx(2)
    assert settings["COIN_TREND_EMA_FAST_PERIOD"] == 20
    for key, value in LOCKED_DEFAULTS.items():
        if key.startswith("COIN_TREND_"):
            assert settings[key] == value
    assert env_name_for("COIN_TREND_GATES_MODE") == "HERMES_COIN_TREND_GATES_MODE"


def test_env_override_and_process_env_is_ignored_when_unpassed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMES_COIN_TREND_ADX_TREND_MIN", "40")
    untouched = load_trader_settings(None)
    assert untouched["COIN_TREND_ADX_TREND_MIN"] == pytest.approx(25)
    overridden = load_trader_settings({"HERMES_COIN_TREND_ADX_TREND_MIN": "30"})
    assert overridden["COIN_TREND_ADX_TREND_MIN"] == pytest.approx(30)
    assert overridden["COIN_TREND_ADX_SKIP_BELOW"] == pytest.approx(20)
    disabled = load_trader_settings({"HERMES_COIN_TREND_REQUIRE_DI_ALIGN": "false"})
    assert disabled["COIN_TREND_REQUIRE_DI_ALIGN"] is False
    ema = load_trader_settings({"HERMES_COIN_TREND_EMA_PERIOD": "20", "HERMES_COIN_TREND_EMA_SLOPE_LAG": "5"})
    assert ema["COIN_TREND_EMA_PERIOD"] == 20
    assert ema["COIN_TREND_EMA_SLOPE_LAG"] == 5


def test_skip_above_trend_resets_both_keys(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    settings = load_trader_settings(
        {
            "HERMES_COIN_TREND_ADX_SKIP_BELOW": "30",
            "HERMES_COIN_TREND_ADX_TREND_MIN": "25",
        }
    )
    assert settings["COIN_TREND_ADX_SKIP_BELOW"] == pytest.approx(20)
    assert settings["COIN_TREND_ADX_TREND_MIN"] == pytest.approx(25)
    assert any("COIN_TREND_ADX_SKIP_BELOW/COIN_TREND_ADX_TREND_MIN" in rec.message for rec in caplog.records)


def test_bad_mode_and_bad_period_fall_back(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    settings = load_trader_settings(
        {
            "HERMES_COIN_TREND_GATES_MODE": "enforce",
            "HERMES_COIN_TREND_ADX_PERIOD": "0",
        }
    )
    assert settings["COIN_TREND_GATES_MODE"] == "shadow"
    assert settings["COIN_TREND_ADX_PERIOD"] == 14
    reasons = {rec.message for rec in caplog.records}
    assert any("COIN_TREND_GATES_MODE" in message and "bad_enum" in message for message in reasons)
    assert any("COIN_TREND_ADX_PERIOD" in message for message in reasons)
    caplog.clear()
    upper = load_trader_settings({"HERMES_COIN_TREND_GATES_MODE": "SHADOW"})
    assert upper["COIN_TREND_GATES_MODE"] == "shadow"
    assert any("bad_enum" in rec.message for rec in caplog.records)


def test_log_field_bounds_fall_back_and_a_valid_override_sticks(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    fallen = load_trader_settings(
        {
            "HERMES_COIN_TREND_ATR_AVG_WINDOW": "0",
            "HERMES_COIN_TREND_RISK_CAP_PCT": "100.1",
            "HERMES_COIN_TREND_STRUCT_STOP_ATR_MULT": "-1",
            "HERMES_COIN_TREND_STRUCT_PIVOT_N_1H": "51",
            "HERMES_COIN_TREND_TARGET_ROOM_MIN_TOUCHES": "0",
            "HERMES_COIN_TREND_TARGET_ROOM_R": "21",
            "HERMES_COIN_TREND_EMA_FAST_PERIOD": "nope",
        }
    )
    assert fallen["COIN_TREND_ATR_AVG_WINDOW"] == 50
    assert fallen["COIN_TREND_RISK_CAP_PCT"] == pytest.approx(6)
    assert fallen["COIN_TREND_STRUCT_STOP_ATR_MULT"] == pytest.approx(0.75)
    assert fallen["COIN_TREND_STRUCT_PIVOT_N_1H"] == 3
    assert fallen["COIN_TREND_TARGET_ROOM_MIN_TOUCHES"] == 2
    assert fallen["COIN_TREND_TARGET_ROOM_R"] == pytest.approx(2)
    assert fallen["COIN_TREND_EMA_FAST_PERIOD"] == 20
    messages = [record.message for record in caplog.records]
    assert any("COIN_TREND_ATR_AVG_WINDOW" in message and "fallback=50" in message for message in messages)
    assert any("COIN_TREND_EMA_FAST_PERIOD" in message and "bad_int" in message for message in messages)
    assert all("nope" not in message for message in messages)
    kept = load_trader_settings(
        {
            "HERMES_COIN_TREND_ATR_AVG_WINDOW": "10",
            "HERMES_COIN_TREND_RISK_CAP_PCT": "4.5",
            "HERMES_COIN_TREND_STRUCT_STOP_ATR_MULT": "1",
            "HERMES_COIN_TREND_STRUCT_PIVOT_N_1H": "5",
            "HERMES_COIN_TREND_TARGET_ROOM_MIN_TOUCHES": "3",
            "HERMES_COIN_TREND_TARGET_ROOM_R": "1.5",
            "HERMES_COIN_TREND_EMA_FAST_PERIOD": "12",
        }
    )
    assert kept["COIN_TREND_ATR_AVG_WINDOW"] == 10
    assert kept["COIN_TREND_RISK_CAP_PCT"] == pytest.approx(4.5)
    assert kept["COIN_TREND_STRUCT_STOP_ATR_MULT"] == pytest.approx(1)
    assert kept["COIN_TREND_STRUCT_PIVOT_N_1H"] == 5
    assert kept["COIN_TREND_TARGET_ROOM_MIN_TOUCHES"] == 3
    assert kept["COIN_TREND_TARGET_ROOM_R"] == pytest.approx(1.5)
    assert kept["COIN_TREND_EMA_FAST_PERIOD"] == 12


def test_quiet_load_skips_the_catalog_dump(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="jarvise_trader.settings")
    loaded = load_trader_settings({"HERMES_COIN_TREND_EMA_PERIOD": "not-a-period"}, quiet=True)
    assert loaded["COIN_TREND_EMA_PERIOD"] == 50
    assert not any(record.levelno == logging.INFO for record in caplog.records)
    warnings = [record.message for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "COIN_TREND_EMA_PERIOD" in warnings[0]
    assert "bad_int" in warnings[0]
    assert "fallback=50" in warnings[0]
    assert "not-a-period" not in warnings[0]
