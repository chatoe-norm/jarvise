"""S1 settings catalog: locked defaults, bounds, fallback, and logging."""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

import pytest
from locked_defaults import LOCKED_DEFAULTS, clear_live_env

from jarvise_trader import settings as settings_mod
from jarvise_trader.catalog import SettingSpec
from jarvise_trader.settings import (
    ORDERED_PAIRS,
    TraderSettings,
    load_trader_settings,
    settings_catalog,
)


@pytest.fixture(autouse=True)
def strip_live_and_binance_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)


_S7_KEYS = frozenset(
    {
        "ANALYSIS_PUBLISH_LAG_MS",
        "ASSIST_HOURS",
        "ASSIST_MINUTE",
        "ATR_STOP_MULT",
        "BASE_SIZE_PCT",
        "CHAOTIC_ATR_PCT",
        "CLOSE_EVENT_MERGE_MS",
        "CONF_BASE",
        "CONF_EMA20_PENALTY",
        "CONF_MAX",
        "CONF_MIN",
        "CONF_RSI_BONUS",
        "CONF_RSI_EXTREME",
        "CONF_RSI_LONG_HI",
        "CONF_RSI_LONG_LO",
        "CONF_RSI_LONG_OB",
        "CONF_RSI_LONG_OS",
        "CONF_RSI_PENALTY",
        "CONF_RSI_SHORT_HI",
        "CONF_RSI_SHORT_LO",
        "CONF_RSI_SHORT_OB",
        "CONF_RSI_SHORT_OS",
        "CONFIDENCE_THRESHOLD",
        "DAY_LOSS_CAP_R",
        "DAY_LOSS_DEEPER_R",
        "HTF_ENABLED",
        "HTF_TF",
        "IDEA_LOOKBACK_MS",
        "MAIN_CHASE_R",
        "MAIN_MAX_OPEN_IDEAS",
        "MAIN_PORT_RISK_CEIL_PCT",
        "MAIN_PORT_RISK_MULT",
        "MAX_SIZE_PCT",
        "MORNING_RECHECK",
        "NIGHT_END",
        "NIGHT_HOLD_MAX_MINUTES",
        "NIGHT_START",
        "PAUSE_RESUME_AT",
        "PAUSE_STREAK_N",
        "RANGE_EMA_PCT",
        "SAME_IDEA_MS",
        "TREND_MODEL",
        "WEEK_LOSS_R",
    }
)

_HAND_DEFAULTS: dict[str, object] = {
    "HERMES_TRADER_MODE": "off",
    "LLM_ON": False,
    "TG_ADVICE_ON": False,
    "TG_BUTTONS_ON": False,
    "TG_Q_CMD_ON": False,
    "NEWS_INPUT_ON": False,
    "CHART_IMAGE_ON": False,
    "NIGHT_HOLD_ENABLED": False,
    "NIGHT_HOLD_MAX_MINUTES": 720,
    "AGENT_UNIVERSE": (
        "BTCUSDT",
        "ETHUSDT",
        "SOLUSDT",
        "BNBUSDT",
        "ADAUSDT",
        "DOGEUSDT",
        "XRPUSDT",
    ),
    "AGENT_UNIVERSE_EXTRA": (),
    "MUTEX_GROUP": (
        "BTCUSDT",
        "ETHUSDT",
        "SOLUSDT",
        "BNBUSDT",
        "ADAUSDT",
        "DOGEUSDT",
        "XRPUSDT",
    ),
    "TP_R_LEVELS": (1.0, 2.0),
    "TRADER_ENTRY_MODEL": "anthropic/claude-opus-5.5",
    "TRADER_ENTRY_MODEL_FALLBACK": "google/gemini-4-neon",
    "TRADER_QA_MODEL": "deepseek/deepseek-v4-pro",
    "REVIEW_MODEL": "anthropic/claude-opus-5.5",
    "REVIEW_MODEL_COMPARE": "google/gemini-4-neon",
    "REVIEW_MODEL_FALLBACK": "google/gemini-4-carbon",
    "REVIEW_PROFILE_MODEL": "openai/gpt-6.2-sol",
    "REVIEW_PROFILE_MODEL_FALLBACK": "openai/gpt-6.1-sol",
    "TRADER_REASONING_EFFORT": "high",
    "REVIEW_PROFILE_REASONING_EFFORT": "high",
    "QA_REASONING_EFFORT": "low",
    "REVIEW_REASONING_EFFORT": "high",
    "LLM_BUDGET_CAP_USD_MO": 80,
    "LLM_BUDGET_ALERT_USD_MO": 64,
    "LLM_MAX_USD_PER_DAY": 5.0,
    "LLM_MAX_CALLS_PER_DAY": 100,
    "ENTRY_EXIT_PACKAGE_SOFT_CAP_PER_DAY": 10,
    "RISK_PCT_SOURCE": 1.0,
    "JARVISE_ASSIST_MAX_OPEN_IDEAS": 2,
    "MAX_LEVERAGE": 5,
    "EVAL_CI_LEVEL": 95,
    "CONFIDENCE_THRESHOLD": 0.55,
    "ATR_STOP_MULT": 1.5,
    "PIVOT_N_4H": 2,
    "PIVOT_N_1H": 3,
    "ADX_PERIOD": 14,
    "LLM_MODEL": "role_routed",
    "BINANCE_RO_OWNER": "none",
    "quick_same_side_cap": 2,
    "quick_x4_mode": "warn",
    "HERMES_RUNTIME_MODE": "multiplex_7",
    "DIGEST_SCHEDULE": "4h_close",
}

_ALWAYS_ON_LIMITS = {
    "MEM_LIMIT_JOBS_MIB": 2500,
    "MEM_LIMIT_WEB_MIB": 512,
    "MEM_LIMIT_REDIS_MIB": 256,
    "MEM_LIMIT_QDRANT_MIB": 1024,
    "MEM_LIMIT_N8N_MIB": 768,
    "MEM_LIMIT_HERMES_MIB": 3072,
    "MEM_LIMIT_HERMES_EGRESS_MIB": 128,
    "MEM_LIMIT_RESEARCH_FETCH_MIB": 384,
    "MEM_LIMIT_RESEARCH_EGRESS_MIB": 128,
    "MEM_LIMIT_JARVISE_MCP_MIB": 256,
    "MEM_LIMIT_RESEARCH_DB_MIB": 768,
}

_FORBIDDEN_ENV_PREFIXES = (
    "BINANCE_",
    "JARVISE_ANALYZE_",
    "JARVISE_ASSIST_EXECUTE",
    "JARVISE_LIVE_",
    "JARVISE_QUICK_",
)


def _by_key() -> dict[str, SettingSpec]:
    return {spec.key: spec for spec in settings_catalog()}


@pytest.mark.parametrize("key", list(LOCKED_DEFAULTS))
def test_catalog_default_matches_locked_table(key: str) -> None:
    spec = _by_key()[key]
    assert spec.default == LOCKED_DEFAULTS[key]
    assert spec.key == key
    assert spec.env
    assert spec.unit
    assert spec.type_name


def test_catalog_matches_locked_key_set_and_plan_order() -> None:
    keys = [spec.key for spec in settings_catalog()]
    assert keys == list(LOCKED_DEFAULTS)
    assert len(keys) == len(set(keys)) == 511
    assert "TRADER_ENTRY_ESCALATE_MODEL" not in keys


def test_hand_checked_defaults_match_plan_literals() -> None:
    catalog = _by_key()
    for key, expected in _HAND_DEFAULTS.items():
        assert catalog[key].default == expected
        assert LOCKED_DEFAULTS[key] == expected


def test_bounds_include_the_default_and_enums_allow_it() -> None:
    for spec in settings_catalog():
        if spec.kind in {"int", "float"}:
            assert isinstance(spec.minimum, (int, float))
            assert isinstance(spec.maximum, (int, float))
            assert spec.minimum <= spec.default <= spec.maximum
            if spec.exclusive_minimum:
                assert spec.default > spec.minimum
        elif spec.kind == "enum":
            assert spec.allowed is not None
            assert spec.default in spec.allowed
        elif spec.kind == "csv_symbol":
            assert isinstance(spec.default, tuple)
            assert spec.minimum <= len(spec.default) <= spec.maximum
        elif spec.kind in {"csv_int", "csv_float"}:
            assert isinstance(spec.default, tuple)
            assert spec.minimum <= len(spec.default) <= spec.maximum
            assert spec.item_min is not None and spec.item_max is not None
            assert all(spec.item_min <= item <= spec.item_max for item in spec.default)
        elif spec.kind == "csv_str":
            assert isinstance(spec.default, tuple)
            assert spec.allowed is not None
            assert spec.minimum <= len(spec.default) <= spec.maximum
            assert all(item in spec.allowed for item in spec.default)
        elif spec.kind == "clock":
            assert spec.minimum == "00:00"
            assert spec.maximum == "23:59"
        elif spec.kind in {"model", "token", "hostport"}:
            assert isinstance(spec.default, str)
            assert isinstance(spec.minimum, int)
            assert isinstance(spec.maximum, int)
            if spec.key == "ACCOUNT_SNAPSHOT_API_KEY":
                # Empty means unset. A configured value is still 1–256.
                assert spec.default == ""
                assert spec.minimum == 1
                assert spec.maximum == 256
            else:
                assert spec.minimum <= len(spec.default) <= spec.maximum
        elif spec.kind == "path":
            assert isinstance(spec.default, str)
            if spec.key in {"EVAL_STORE_PATH", "EVAL_INPUT_DIR", "EVAL_REPORT_DIR"}:
                assert spec.default.startswith("./")
                assert ".." not in spec.default.split("/")
                assert not spec.default.endswith("/")
            else:
                assert spec.default.startswith("/")
        elif spec.kind == "symbol_rate_map":
            assert isinstance(spec.default, tuple)
            assert spec.minimum <= len(spec.default) <= spec.maximum
        else:
            assert spec.kind == "bool"
            assert isinstance(spec.default, bool)


def test_env_names_are_unique_and_do_not_alias_live_readers() -> None:
    envs = [spec.env for spec in settings_catalog()]
    assert len(envs) == len(set(envs))
    by_key = _by_key()
    assert by_key["JARVISE_ASSIST_MAX_OPEN_IDEAS"].env == "JARVISE_ASSIST_MAX_OPEN_IDEAS"
    assert by_key["LLM_BUDGET_CAP_USD_MO"].env == "LLM_BUDGET_CAP_USD_MO"
    assert by_key["LLM_BUDGET_ALERT_USD_MO"].env == "LLM_BUDGET_ALERT_USD_MO"
    assert by_key["BINANCE_RO_OWNER"].env == "HERMES_BINANCE_RO_OWNER"
    assert by_key["HERMES_TRADER_MODE"].env == "HERMES_TRADER_MODE"
    for spec in settings_catalog():
        if spec.key in {
            "JARVISE_ASSIST_MAX_OPEN_IDEAS",
            "LLM_BUDGET_CAP_USD_MO",
            "LLM_BUDGET_ALERT_USD_MO",
        }:
            assert spec.env == spec.key
        elif spec.key.startswith("HERMES_"):
            assert spec.env == spec.key
        else:
            assert spec.env == "HERMES_" + spec.key.upper()
        assert not spec.env.startswith(_FORBIDDEN_ENV_PREFIXES)
    assert len(ORDERED_PAIRS) == 16
    assert ("REVIEW_PRECHECK_DRIFT_R", "REVIEW_MAX_MOVE_R") in ORDERED_PAIRS
    assert ("COIN_TREND_ADX_SKIP_BELOW", "COIN_TREND_ADX_TREND_MIN") in ORDERED_PAIRS


def test_s7_notes_and_memory_identity() -> None:
    flagged = {spec.key for spec in settings_catalog() if spec.notes.startswith("Registered for later S7")}
    assert flagged == _S7_KEYS
    for spec in settings_catalog():
        assert "S1" in spec.notes
        if spec.key in _S7_KEYS:
            assert "not consulted by live code in S1" in spec.notes
    by_key = _by_key()
    assert "max_open_ideas" in by_key["JARVISE_ASSIST_MAX_OPEN_IDEAS"].notes
    assert "R8" in by_key["NIGHT_HOLD_ENABLED"].notes
    assert "is_night_hold" in by_key["NIGHT_HOLD_ENABLED"].notes
    assert "1.0" in by_key["RISK_PCT_SOURCE"].notes
    assert by_key["JARVISE_STACK_BUDGET_MIB"].default == 16384 - 1024 - 2048
    assert by_key["HOST_SPARE_MIB"].default == 13312 - 9796
    assert sum(_ALWAYS_ON_LIMITS.values()) == 9796
    for key, value in _ALWAYS_ON_LIMITS.items():
        assert by_key[key].default == value
    assert by_key["MEM_ALWAYS_ON_SUM_MIB"].default == 9796
    for key in (
        "MEM_LIMIT_RESEARCH_GRAPHQL_MIB",
        "MEM_LIMIT_WORKER_MIB",
        "MEM_LIMIT_OBS_MIB",
    ):
        assert by_key[key].default == 0


def test_defaults_ignore_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_LLM_ON", "true")
    monkeypatch.setenv("HERMES_TRADER_MODE", "shadow")
    none_loaded = load_trader_settings(None)
    empty_loaded = load_trader_settings({})
    assert none_loaded == empty_loaded
    assert none_loaded.LLM_ON is False
    assert none_loaded.HERMES_TRADER_MODE == "off"
    assert isinstance(none_loaded, TraderSettings)
    assert len(none_loaded) == 511
    assert list(none_loaded) == [spec.key for spec in settings_catalog()]
    assert none_loaded["LLM_ON"] is False
    assert "LLM_ON" in none_loaded
    assert 1 not in none_loaded
    with pytest.raises(AttributeError):
        _ = none_loaded._nope
    with pytest.raises(AttributeError):
        _ = none_loaded.NOT_A_KEY
    with pytest.raises(KeyError):
        _ = none_loaded["NOT_A_KEY"]


def test_explicit_mapping_changes_resolved_values() -> None:
    loaded = load_trader_settings(
        {
            "HERMES_LLM_ON": " YES ",
            "HERMES_SHADOW_MIN_DAYS": "+21",
            "HERMES_OOM_SCORE_ADJ_N8N": "-400",
            "HERMES_EDGE_MIN_R": "0.2",
            "HERMES_TRADER_MODE": "shadow",
            "HERMES_RUNTIME_MODE": "separate_python",
            "HERMES_QUICK_X4_MODE": "block",
            "HERMES_TRADER_REASONING_EFFORT": "medium",
            "HERMES_PROMPT_CACHE_TTL_TRADER": "24h",
            "HERMES_NIGHT_START": "00:00",
            "HERMES_TRADER_ENTRY_MODEL": "openai/gpt-test",
            "HERMES_SKILL_PROMOTE_PREFIX": "sk-ok",
            "HERMES_EGRESS_ALLOW": "example.com:443",
            "HERMES_ASSIST_HOURS": "0",
            "HERMES_TP_R_LEVELS": "1.5",
            "HERMES_REVIEW_TF_LIST": "1h",
            "HERMES_AGENT_UNIVERSE_EXTRA": "BTCUSDT",
            "HERMES_RISK_PCT_SOURCE": "3",
            "HERMES_MAX_LEVERAGE": "5",
            "HERMES_CONFIDENCE_THRESHOLD": "0.55",
            "HERMES_ATR_STOP_MULT": "1.5",
            "HERMES_QUICK_SAME_SIDE_CAP": "1",
            "HERMES_BINANCE_RO_OWNER": "none",
            "HERMES_DIGEST_SCHEDULE": "4h_close",
            "HERMES_DIGEST_CACHE_SLOTS": "07",
            "HERMES_REVIEW_GATE_MODE": "gate",
            "HERMES_ASSIST_CARDS_MODE": "fallback",
            "HERMES_HTF_ENABLED": "0",
            "IGNORED_OPENROUTER_API_KEY": "supersecretvalue",
        }
    )
    assert loaded.LLM_ON is True
    assert loaded.SHADOW_MIN_DAYS == 21
    assert loaded.OOM_SCORE_ADJ_N8N == -400
    assert loaded.EDGE_MIN_R == 0.2
    assert loaded.HERMES_TRADER_MODE == "shadow"
    assert loaded.HERMES_RUNTIME_MODE == "separate_python"
    assert loaded.quick_x4_mode == "block"
    assert loaded.TRADER_REASONING_EFFORT == "medium"
    assert loaded.PROMPT_CACHE_TTL_TRADER == "24h"
    assert loaded.NIGHT_START == "00:00"
    assert loaded.TRADER_ENTRY_MODEL == "openai/gpt-test"
    assert loaded.SKILL_PROMOTE_PREFIX == "sk-ok"
    assert loaded.HERMES_EGRESS_ALLOW == "example.com:443"
    assert loaded.ASSIST_HOURS == (0,)
    assert loaded.TP_R_LEVELS == (1.5,)
    assert loaded.REVIEW_TF_LIST == ("1h",)
    assert loaded.AGENT_UNIVERSE_EXTRA == ("BTCUSDT",)
    assert loaded.RISK_PCT_SOURCE == 3.0
    assert loaded.MAX_LEVERAGE == 5
    assert loaded.CONFIDENCE_THRESHOLD == 0.55
    assert loaded.ATR_STOP_MULT == 1.5
    assert loaded.quick_same_side_cap == 1
    assert loaded.BINANCE_RO_OWNER == "none"
    assert loaded.DIGEST_SCHEDULE == "4h_close"
    assert loaded.DIGEST_CACHE_SLOTS == ("07",)
    assert loaded.REVIEW_GATE_MODE == "gate"
    assert loaded.ASSIST_CARDS_MODE == "fallback"
    assert loaded.HTF_ENABLED is False
    assert loaded.TG_ADVICE_ON is False


def test_roundtrip_of_every_default_is_accepted() -> None:
    env: dict[str, str] = {}
    for spec in settings_catalog():
        value = spec.default
        if spec.kind == "bool":
            env[spec.env] = "true" if value else "false"
        elif spec.kind in {"int", "float", "enum", "clock", "model", "token", "hostport", "path"}:
            env[spec.env] = str(value)
        elif isinstance(value, tuple) and value:
            env[spec.env] = ",".join(str(item) for item in value)
    loaded = load_trader_settings(env)
    for spec in settings_catalog():
        assert getattr(loaded, spec.key) == spec.default


def test_invalid_values_fall_back_without_raising(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    long_host = ("a" * 80) + ":443"
    cases: tuple[tuple[str, object, str, str, object], ...] = (
        ("HERMES_LLM_ON", "on", "bad_bool", "LLM_ON", False),
        ("HERMES_LLM_ON", 1, "bad_type", "LLM_ON", False),
        ("HERMES_LLM_ON", "   ", "", "LLM_ON", False),
        ("HERMES_SHADOW_MIN_DAYS", "1.5", "bad_int", "SHADOW_MIN_DAYS", 14),
        ("HERMES_SHADOW_MIN_DAYS", "0", "out_of_range", "SHADOW_MIN_DAYS", 14),
        ("HERMES_EDGE_MIN_R", "abc", "bad_float", "EDGE_MIN_R", 0.15),
        ("HERMES_EDGE_MIN_R", "NaN", "non_finite", "EDGE_MIN_R", 0.15),
        ("HERMES_EDGE_MIN_R", "1e309", "non_finite", "EDGE_MIN_R", 0.15),
        ("HERMES_TRADER_MODE", "OFF", "bad_enum", "HERMES_TRADER_MODE", "off"),
        ("HERMES_NIGHT_START", "7:30", "bad_clock", "NIGHT_START", "23:30"),
        ("HERMES_NIGHT_START", "24:00", "bad_clock", "NIGHT_START", "23:30"),
        (
            "HERMES_TRADER_ENTRY_MODEL",
            "has space",
            "bad_token",
            "TRADER_ENTRY_MODEL",
            "anthropic/claude-opus-5.5",
        ),
        ("HERMES_SKILL_PROMOTE_PREFIX", "has space", "bad_token", "SKILL_PROMOTE_PREFIX", "sk:"),
        ("HERMES_EGRESS_ALLOW", "no-port", "bad_token", "HERMES_EGRESS_ALLOW", "openrouter.ai:443"),
        ("HERMES_EGRESS_ALLOW", "EXAMPLE.com:443", "bad_token", "HERMES_EGRESS_ALLOW", "openrouter.ai:443"),
        ("HERMES_EGRESS_ALLOW", long_host, "bad_token", "HERMES_EGRESS_ALLOW", "openrouter.ai:443"),
        (
            "HERMES_EGRESS_ALLOW",
            "example.com:99999",
            "out_of_range",
            "HERMES_EGRESS_ALLOW",
            "openrouter.ai:443",
        ),
        ("HERMES_MAX_LEVERAGE", "6", "out_of_range", "MAX_LEVERAGE", 5),
        ("HERMES_CONFIDENCE_THRESHOLD", "0.54", "out_of_range", "CONFIDENCE_THRESHOLD", 0.55),
        ("HERMES_ATR_STOP_MULT", "1.4", "out_of_range", "ATR_STOP_MULT", 1.5),
        ("HERMES_QUICK_SAME_SIDE_CAP", "6", "out_of_range", "quick_same_side_cap", 2),
        ("HERMES_RISK_PCT_SOURCE", "4", "out_of_range", "RISK_PCT_SOURCE", 1.0),
        ("HERMES_OOM_SCORE_ADJ_N8N", "-1001", "out_of_range", "OOM_SCORE_ADJ_N8N", 0),
        ("HERMES_BINANCE_RO_OWNER", "jobs", "bad_enum", "BINANCE_RO_OWNER", "none"),
        ("HERMES_LLM_MODEL", "anthropic/claude-opus-5.5", "bad_enum", "LLM_MODEL", "role_routed"),
        ("HERMES_DIGEST_SCHEDULE", "daily", "bad_enum", "DIGEST_SCHEDULE", "4h_close"),
        ("HERMES_AGENT_UNIVERSE_EXTRA", "btcusdt", "bad_csv", "AGENT_UNIVERSE_EXTRA", ()),
        ("HERMES_AGENT_UNIVERSE_EXTRA", "BTCUSDT,", "bad_csv", "AGENT_UNIVERSE_EXTRA", ()),
        ("HERMES_AGENT_UNIVERSE_EXTRA", "BTCUSDT,BTCUSDT", "duplicate", "AGENT_UNIVERSE_EXTRA", ()),
        ("HERMES_ASSIST_HOURS", "0,0", "duplicate", "ASSIST_HOURS", (0, 4, 8, 12, 16, 20)),
        ("HERMES_ASSIST_HOURS", "24", "out_of_range", "ASSIST_HOURS", (0, 4, 8, 12, 16, 20)),
        ("HERMES_TP_R_LEVELS", "0", "out_of_range", "TP_R_LEVELS", (1.0, 2.0)),
        ("HERMES_TP_R_LEVELS", "1,", "bad_csv", "TP_R_LEVELS", (1.0, 2.0)),
        ("HERMES_TP_R_LEVELS", "1,1", "duplicate", "TP_R_LEVELS", (1.0, 2.0)),
        ("HERMES_TP_R_LEVELS", "1,2,3,4,5,6,7,8,9,10,11", "bad_csv", "TP_R_LEVELS", (1.0, 2.0)),
        ("HERMES_REVIEW_TF_LIST", "4h,", "bad_csv", "REVIEW_TF_LIST", ("4h", "1h", "15m", "5m")),
        ("HERMES_REVIEW_TF_LIST", "9h", "bad_enum", "REVIEW_TF_LIST", ("4h", "1h", "15m", "5m")),
        ("HERMES_REVIEW_TF_LIST", "4h,4h", "duplicate", "REVIEW_TF_LIST", ("4h", "1h", "15m", "5m")),
        ("HERMES_TRADER_MODE", "!" * 100, "bad_enum", "HERMES_TRADER_MODE", "off"),
    )
    for env_name, raw, reason, key, expected in cases:
        caplog.clear()
        loaded = load_trader_settings({env_name: raw})
        assert getattr(loaded, key) == expected
        warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
        if reason == "":
            assert warnings == []
        else:
            assert len(warnings) == 1
            assert f"reason={reason}" in warnings[0].getMessage()
            assert "supersecret" not in warnings[0].getMessage()
    symbols = ",".join(f"S{index:02d}" for index in range(51))
    loaded = load_trader_settings({"HERMES_AGENT_UNIVERSE": symbols})
    assert loaded.AGENT_UNIVERSE == LOCKED_DEFAULTS["AGENT_UNIVERSE"]


def test_ordered_pair_violation_resets_both_keys(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    loaded = load_trader_settings({"HERMES_EMA_FAST": "100", "HERMES_EMA_MID": "40"})
    assert loaded.EMA_FAST == 20
    assert loaded.EMA_MID == 50
    assert loaded.EMA_SLOW == 200
    assert "pair=EMA_FAST/EMA_MID" in caplog.text
    assert "reason=min_gt_max" in caplog.text
    caplog.clear()
    chained = load_trader_settings(
        {"HERMES_EMA_FAST": "100", "HERMES_EMA_MID": "40", "HERMES_EMA_SLOW": "10"}
    )
    assert (chained.EMA_FAST, chained.EMA_MID, chained.EMA_SLOW) == (20, 50, 200)
    assert "pair=EMA_MID/EMA_SLOW" in caplog.text


def test_ordered_pair_chain_revalidates(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    loaded = load_trader_settings(
        {
            "HERMES_EMA_FAST": "100",
            "HERMES_EMA_MID": "150",
            "HERMES_EMA_SLOW": "25",
        }
    )
    assert (loaded.EMA_FAST, loaded.EMA_MID, loaded.EMA_SLOW) == (20, 50, 200)
    for low_key, high_key in ORDERED_PAIRS:
        assert loaded[low_key] <= loaded[high_key]
    kept = load_trader_settings(
        {
            "HERMES_EMA_FAST": "30",
            "HERMES_EMA_MID": "40",
            "HERMES_EMA_SLOW": "10",
        }
    )
    assert (kept.EMA_FAST, kept.EMA_MID, kept.EMA_SLOW) == (30, 50, 200)
    assert kept.EMA_FAST <= kept.EMA_MID <= kept.EMA_SLOW


def test_review_precheck_drift_cannot_exceed_max_move(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    loaded = load_trader_settings(
        {"HERMES_REVIEW_PRECHECK_DRIFT_R": "0.3", "HERMES_REVIEW_MAX_MOVE_R": "0.1"}
    )
    assert loaded.REVIEW_PRECHECK_DRIFT_R == 0.15
    assert loaded.REVIEW_MAX_MOVE_R == 0.15
    assert loaded.REVIEW_PRECHECK_DRIFT_R <= loaded.REVIEW_MAX_MOVE_R
    assert "pair=REVIEW_PRECHECK_DRIFT_R/REVIEW_MAX_MOVE_R" in caplog.text
    assert "reason=min_gt_max" in caplog.text
    assert "reason=pair_cap" not in caplog.text
    caplog.clear()
    kept = load_trader_settings({"HERMES_REVIEW_PRECHECK_DRIFT_R": "0.1", "HERMES_REVIEW_MAX_MOVE_R": "0.2"})
    assert kept.REVIEW_PRECHECK_DRIFT_R == 0.1
    assert kept.REVIEW_MAX_MOVE_R == 0.2
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []


def test_pair_cap_resets_the_group_and_returns(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pair whose defaults still violate must not hang the loader."""
    monkeypatch.setattr(
        settings_mod,
        "ORDERED_PAIRS",
        (("LOW", "HIGH"), ("KEEP_LO", "KEEP_HI")),
    )
    specs = {
        "LOW": SettingSpec(key="LOW", kind="float", default=2.0, unit="R", minimum=0.0, maximum=5.0),
        "HIGH": SettingSpec(key="HIGH", kind="float", default=1.0, unit="R", minimum=0.0, maximum=5.0),
        "KEEP_LO": SettingSpec(key="KEEP_LO", kind="float", default=0.1, unit="R", minimum=0.0, maximum=5.0),
        "KEEP_HI": SettingSpec(key="KEEP_HI", kind="float", default=0.2, unit="R", minimum=0.0, maximum=5.0),
    }
    resolved: dict[str, object] = {"LOW": 2.0, "HIGH": 1.0, "KEEP_LO": 0.15, "KEEP_HI": 0.2}
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    settings_mod._enforce_pairs(resolved, specs)
    assert resolved == {"LOW": 2.0, "HIGH": 1.0, "KEEP_LO": 0.1, "KEEP_HI": 0.2}
    assert caplog.text.count("reason=min_gt_max") == len(settings_mod.ORDERED_PAIRS) + 2
    assert caplog.text.count("reason=pair_cap") == 1


def test_risk_scale_rejects_zero_and_values_above_one(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    low = _by_key()["RISK_SCALE_MIN"]
    high = _by_key()["RISK_SCALE_MAX"]
    assert low.default == 0.5
    assert high.default == 1.0
    assert low.maximum == 1.0
    assert high.maximum == 1.0
    assert low.minimum == high.minimum
    assert isinstance(low.minimum, float)
    assert 0 < low.minimum <= 0.5
    accepted = load_trader_settings({"HERMES_RISK_SCALE_MIN": "0.5", "HERMES_RISK_SCALE_MAX": "1.0"})
    assert accepted.RISK_SCALE_MIN == 0.5
    assert accepted.RISK_SCALE_MAX == 1.0
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []
    for env_name, key, fallback in (
        ("HERMES_RISK_SCALE_MIN", "RISK_SCALE_MIN", 0.5),
        ("HERMES_RISK_SCALE_MAX", "RISK_SCALE_MAX", 1.0),
    ):
        for raw in ("0", "0.0", "-0.1", "-1", "1.1", "5"):
            caplog.clear()
            loaded = load_trader_settings({env_name: raw})
            assert getattr(loaded, key) == fallback
            warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
            assert len(warnings) == 1
            assert "reason=out_of_range" in warnings[0].getMessage()
    caplog.clear()
    paired = load_trader_settings({"HERMES_RISK_SCALE_MIN": "1.0", "HERMES_RISK_SCALE_MAX": "0.25"})
    assert paired.RISK_SCALE_MIN == 0.5
    assert paired.RISK_SCALE_MAX == 1.0
    assert "pair=RISK_SCALE_MIN/RISK_SCALE_MAX" in caplog.text
    assert "reason=min_gt_max" in caplog.text


_SENTINEL = "sk-test-SENTINEL-DO-NOT-LOG"


def _record_blob(caplog: pytest.LogCaptureFixture) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.args:
            parts.append(repr(record.args))
    return "\n".join(parts)


def test_bad_port_and_oversized_int_do_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    loaded = load_trader_settings({"HERMES_EGRESS_ALLOW": "example.com:²"})
    assert loaded.HERMES_EGRESS_ALLOW == "openrouter.ai:443"
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "reason=bad_token" in warnings[0].getMessage()
    assert "²" not in _record_blob(caplog)
    caplog.clear()
    limit = sys.get_int_max_str_digits()
    assert limit > 0
    huge = "9" * (limit + 50)
    loaded = load_trader_settings({"HERMES_SHADOW_MIN_DAYS": huge})
    assert loaded.SHADOW_MIN_DAYS == 14
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "reason=bad_int" in warnings[0].getMessage()
    assert huge not in _record_blob(caplog)


def test_warnings_omit_rejected_input(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.settings")

    class Secret:
        def __repr__(self) -> str:
            return _SENTINEL

        def __str__(self) -> str:
            return _SENTINEL

    load_trader_settings({"HERMES_LLM_ON": _SENTINEL})
    blob = _record_blob(caplog)
    assert "key=LLM_ON" in blob
    assert "reason=bad_bool" in blob
    assert "fallback=false" in blob
    assert _SENTINEL not in blob
    assert "invalid=" not in blob
    caplog.clear()
    load_trader_settings({"HERMES_EDGE_MIN_R": Secret()})
    blob = _record_blob(caplog)
    assert "key=EDGE_MIN_R" in blob
    assert "reason=bad_type" in blob
    assert "fallback=0.15" in blob
    assert _SENTINEL not in blob
    assert "invalid=" not in blob


def test_load_logs_every_key_and_no_secrets(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="jarvise_trader.settings")
    load_trader_settings(
        {
            "NOT_A_CATALOG_KEY": _SENTINEL,
            "HERMES_LLM_ON": "\nbad value\n",
        }
    )
    info = [
        record
        for record in caplog.records
        if record.name == "jarvise_trader.settings" and record.levelno == logging.INFO
    ]
    logged = [record.getMessage() for record in info]
    assert len(logged) == 511
    keys = {line.split(" ", 3)[2].split("=", 1)[1] for line in logged}
    assert keys == {spec.key for spec in settings_catalog()}
    blob = "\n".join(record.getMessage() for record in caplog.records)
    assert "key=LLM_ON value=false" in blob
    assert "key=AGENT_UNIVERSE_EXTRA value=-" in blob
    assert "unit=bool" in blob
    known_path = "/opt/jarvise/secrets/binance-ed25519-prv.pem"
    assert known_path in blob
    for banned in (
        _SENTINEL,
        "bad value",
        "invalid=",
        "OPENROUTER_API_KEY",
        "PRIVATE_KEY",
        "JARVISE_LIVE",
        "BINANCE_API_KEY",
    ):
        assert banned not in blob
    assert ".pem" not in blob.replace(known_path, "")
    assert "reason=bad_bool" in blob


def test_account_snapshot_api_key_is_redacted(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="jarvise_trader.settings")
    loaded = load_trader_settings({"HERMES_ACCOUNT_SNAPSHOT_API_KEY": "TEST_READ_KEY_ID"})
    assert loaded.ACCOUNT_SNAPSHOT_API_KEY == "TEST_READ_KEY_ID"
    blob = _record_blob(caplog)
    assert "key=ACCOUNT_SNAPSHOT_API_KEY value=<redacted>" in blob
    assert "TEST_READ_KEY_ID" not in blob
    caplog.clear()
    rejected = load_trader_settings({"HERMES_ACCOUNT_SNAPSHOT_API_KEY": "has space"})
    assert rejected.ACCOUNT_SNAPSHOT_API_KEY == ""
    blob = _record_blob(caplog)
    assert "key=ACCOUNT_SNAPSHOT_API_KEY" in blob
    assert "reason=bad_token" in blob
    assert "has space" not in blob
    assert "TEST_READ_KEY_ID" not in blob


def test_parser_guards_for_missing_bounds_and_unknown_kind() -> None:
    missing = SettingSpec(key="MISSING", kind="int", default=1, unit="count", minimum=None)
    with pytest.raises(TypeError, match="missing numeric bounds"):
        settings_mod._numeric_bounds(missing)
    csv_missing = SettingSpec(
        key="CSV",
        kind="csv_int",
        default=(),
        unit="count",
        minimum=1,
        maximum=2,
    )
    with pytest.raises(TypeError, match="missing numeric bounds"):
        settings_mod._numeric_bounds(csv_missing)
    unknown = SettingSpec(key="NOPE", kind="nope", default=0, unit="count")
    parsed = settings_mod._parse(unknown, "1")
    assert isinstance(parsed, settings_mod._Bad)
    assert parsed.reason == "bad_token"


def test_package_source_does_not_touch_live_code() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "jarvise_trader"
    text = "\n".join(path.read_text() for path in sorted(root.glob("*.py")))
    # startup.py is the only module that may name process env, and only to
    # inspect names. The rest of the package stays free of that read.
    startup = (root / "startup.py").read_text(encoding="utf-8")
    others = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(root.glob("*.py")) if path.name != "startup.py"
    )
    assert "os.environ" in startup
    assert "os.environ" not in others
    assert "OPENROUTER_API_KEY" not in others
    assert "JARVISE_LIVE_TRADING" not in text
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")):
            for name in (
                "jarvise_analyze",
                "jarvise_assist",
                "jarvise_ingest",
                "jarvise_paper",
                "jarvise_risk",
                "jarvise_trade",
            ):
                assert re.search(rf"\b{name}\b", stripped) is None
    import jarvise_trader

    assert set(jarvise_trader.__all__) == {
        "ACCOUNT_SNAPSHOT_NAME",
        "ACCOUNT_SNAPSHOT_SCHEMA",
        "ACCOUNT_SNAPSHOT_VERSION",
        "ORDERED_PAIRS",
        "AccountAssessment",
        "AccountContext",
        "AccountLoad",
        "AccountMarker",
        "AccountPosition",
        "AccountSnapshotBuild",
        "AccountSnapshotError",
        "AccountUse",
        "Admission",
        "CorrGroup",
        "DirectionalMovement",
        "FilterError",
        "FilteredMarket",
        "GuardedResult",
        "KlineError",
        "LevelOverlay",
        "MARKER_NAME",
        "ManagementAction",
        "MarketSnapshot",
        "MarketStructure",
        "OpenRiskRow",
        "PendingExposure",
        "PortfolioView",
        "PriceZone",
        "ReturnSeries",
        "SettingSpec",
        "SetupView",
        "SizeResult",
        "SnapshotError",
        "StartupCheckError",
        "StartupCheckResult",
        "SwingPivot",
        "SymbolView",
        "TargetLevel",
        "TimeframeRegime",
        "TradePlan",
        "TraderSettings",
        "TraderStore",
        "TraderStoreError",
        "accept_filtered_snapshot",
        "adx",
        "analyze_market",
        "apply_chase",
        "apply_risk_guard",
        "assess_account",
        "atr",
        "build_account_snapshot",
        "build_market_snapshot",
        "build_unusable_marker",
        "build_portfolio",
        "build_trade_plan",
        "build_zones",
        "check_trader_process_env",
        "clear_account_marker",
        "classify_series",
        "classify_symbol",
        "correlation_groups",
        "default_snapshot_dir",
        "default_store_path",
        "describe_structure",
        "ema",
        "ensure_trader_process_env",
        "entry_allowed",
        "evaluate_setup",
        "fetch_closed_klines",
        "filter_market_payload",
        "load_account_context",
        "load_and_assess",
        "load_trader_settings",
        "market_structure",
        "open_default_store",
        "open_trader_store",
        "pending_risk_usdt",
        "persist_market_snapshot",
        "pick_series",
        "position_risk_usdt",
        "resolve_risk_pct",
        "settings_catalog",
        "size_position",
        "suggest_management",
        "swing_pivots",
        "write_account_marker",
        "write_account_snapshot",
    }


def _night_case(
    case_id: str,
    env: dict[str, str],
    start: str,
    end: str,
    maximum: int,
    enabled: bool,
    reason: str | None = None,
    *,
    max_reset: bool = False,
    forbid: tuple[str, ...] = (),
) -> dict[str, object]:
    return {
        "id": case_id,
        "env": env,
        "start": start,
        "end": end,
        "maximum": maximum,
        "enabled": enabled,
        "reason": reason,
        "max_reset": max_reset,
        "forbid": forbid,
    }


_ON = {"HERMES_NIGHT_HOLD_ENABLED": "true"}

_NIGHT_CASES = [
    _night_case("defaults_on", _ON, "23:30", "07:30", 720, True),
    _night_case("unset_switch", {}, "23:30", "07:30", 720, False),
    _night_case("blank_switch", {"HERMES_NIGHT_HOLD_ENABLED": "   "}, "23:30", "07:30", 720, False),
    _night_case(
        "malformed_switch",
        {"HERMES_NIGHT_HOLD_ENABLED": "maybe"},
        "23:30",
        "07:30",
        720,
        False,
        forbid=("maybe",),
    ),
    _night_case("end_equals_batch", {**_ON, "HERMES_NIGHT_END": "08:20"}, "23:30", "08:20", 720, True),
    _night_case(
        "end_0821",
        {**_ON, "HERMES_NIGHT_END": "08:21"},
        "23:30",
        "07:30",
        720,
        True,
        "end_after_morning_batch",
        forbid=("08:21",),
    ),
    _night_case(
        "end_0900",
        {**_ON, "HERMES_NIGHT_END": "09:00"},
        "23:30",
        "07:30",
        720,
        True,
        "end_after_morning_batch",
        forbid=("09:00",),
    ),
    _night_case(
        "end_1200",
        {**_ON, "HERMES_NIGHT_END": "12:00"},
        "23:30",
        "07:30",
        720,
        True,
        "end_after_morning_batch",
        forbid=("12:00",),
    ),
    _night_case(
        "wrap_0800_0700",
        {**_ON, "HERMES_NIGHT_START": "08:00", "HERMES_NIGHT_END": "07:00"},
        "23:30",
        "07:30",
        720,
        True,
        "window_contains_morning_batch",
        forbid=("08:00", "07:00"),
    ),
    _night_case(
        "wrap_0800_0730",
        {**_ON, "HERMES_NIGHT_START": "08:00", "HERMES_NIGHT_END": "07:30"},
        "23:30",
        "07:30",
        720,
        True,
        "window_contains_morning_batch",
        forbid=("08:00",),
    ),
    _night_case(
        "wrap_0820_0730",
        {**_ON, "HERMES_NIGHT_START": "08:20", "HERMES_NIGHT_END": "07:30"},
        "23:30",
        "07:30",
        720,
        True,
        "window_contains_morning_batch",
        forbid=("08:20",),
    ),
    _night_case(
        "bad_end_then_wrap",
        {**_ON, "HERMES_NIGHT_START": "07:45", "HERMES_NIGHT_END": "7:30"},
        "23:30",
        "07:30",
        720,
        True,
        "window_contains_morning_batch",
        forbid=("07:45", "7:30"),
    ),
    _night_case(
        "wrap_over_default_max",
        {**_ON, "HERMES_NIGHT_START": "08:21", "HERMES_NIGHT_END": "08:20"},
        "23:30",
        "07:30",
        720,
        True,
        "window_too_long",
        forbid=("08:21", "08:20"),
    ),
    _night_case(
        "wrap_0830_0800",
        {**_ON, "HERMES_NIGHT_START": "08:30", "HERMES_NIGHT_END": "08:00"},
        "23:30",
        "07:30",
        720,
        True,
        "window_too_long",
        forbid=("08:30", "08:00"),
    ),
    _night_case(
        "exact_720",
        {**_ON, "HERMES_NIGHT_START": "20:00", "HERMES_NIGHT_END": "08:00"},
        "20:00",
        "08:00",
        720,
        True,
    ),
    _night_case(
        "dur_721",
        {**_ON, "HERMES_NIGHT_START": "19:59", "HERMES_NIGHT_END": "08:00"},
        "23:30",
        "07:30",
        720,
        True,
        "window_too_long",
        forbid=("19:59", "08:00"),
    ),
    _night_case(
        "max_60_short_ok",
        {
            **_ON,
            "HERMES_NIGHT_HOLD_MAX_MINUTES": "60",
            "HERMES_NIGHT_START": "02:00",
            "HERMES_NIGHT_END": "03:00",
        },
        "02:00",
        "03:00",
        60,
        True,
    ),
    _night_case(
        "max_60_one_minute_over",
        {
            **_ON,
            "HERMES_NIGHT_HOLD_MAX_MINUTES": "60",
            "HERMES_NIGHT_START": "02:00",
            "HERMES_NIGHT_END": "03:01",
        },
        "23:30",
        "07:30",
        720,
        True,
        "window_too_long",
        max_reset=True,
        forbid=("02:00", "03:01", "60"),
    ),
    _night_case(
        "max_300_default_window",
        {**_ON, "HERMES_NIGHT_HOLD_MAX_MINUTES": "300"},
        "23:30",
        "07:30",
        720,
        True,
        "window_too_long",
        max_reset=True,
        forbid=("300",),
    ),
    _night_case(
        "max_479_default_window",
        {**_ON, "HERMES_NIGHT_HOLD_MAX_MINUTES": "479"},
        "23:30",
        "07:30",
        720,
        True,
        "window_too_long",
        max_reset=True,
        forbid=("479",),
    ),
    _night_case(
        "max_480_default_window",
        {**_ON, "HERMES_NIGHT_HOLD_MAX_MINUTES": "480"},
        "23:30",
        "07:30",
        480,
        True,
    ),
    _night_case(
        "max_1439_keeps_long_wrap",
        {
            **_ON,
            "HERMES_NIGHT_HOLD_MAX_MINUTES": "1439",
            "HERMES_NIGHT_START": "08:21",
            "HERMES_NIGHT_END": "08:20",
        },
        "08:21",
        "08:20",
        1439,
        True,
    ),
    _night_case(
        "max_59",
        {**_ON, "HERMES_NIGHT_HOLD_MAX_MINUTES": "59"},
        "23:30",
        "07:30",
        720,
        True,
        forbid=("59",),
    ),
    _night_case(
        "max_1440",
        {**_ON, "HERMES_NIGHT_HOLD_MAX_MINUTES": "1440"},
        "23:30",
        "07:30",
        720,
        True,
        forbid=("1440",),
    ),
    _night_case(
        "max_0",
        {**_ON, "HERMES_NIGHT_HOLD_MAX_MINUTES": "0"},
        "23:30",
        "07:30",
        720,
        True,
        forbid=("0",),
    ),
    _night_case(
        "max_abc",
        {**_ON, "HERMES_NIGHT_HOLD_MAX_MINUTES": "abc"},
        "23:30",
        "07:30",
        720,
        True,
        forbid=("abc",),
    ),
    _night_case("max_blank", {**_ON, "HERMES_NIGHT_HOLD_MAX_MINUTES": "   "}, "23:30", "07:30", 720, True),
    _night_case(
        "bad_start_good_end",
        {**_ON, "HERMES_NIGHT_START": "7:30", "HERMES_NIGHT_END": "06:00"},
        "23:30",
        "06:00",
        720,
        True,
        forbid=("7:30",),
    ),
    _night_case(
        "bad_start_end_after_batch",
        {**_ON, "HERMES_NIGHT_START": "7:30", "HERMES_NIGHT_END": "09:00"},
        "23:30",
        "07:30",
        720,
        True,
        "end_after_morning_batch",
        forbid=("7:30", "09:00"),
    ),
    _night_case(
        "bad_end_clock",
        {**_ON, "HERMES_NIGHT_END": "7:30"},
        "23:30",
        "07:30",
        720,
        True,
        forbid=("7:30",),
    ),
    _night_case("whitespace_end", {**_ON, "HERMES_NIGHT_END": " 07:30 "}, "23:30", "07:30", 720, True),
    _night_case(
        "off_stray_end",
        {"HERMES_NIGHT_END": "09:00"},
        "23:30",
        "07:30",
        720,
        False,
        "end_after_morning_batch",
        forbid=("09:00",),
    ),
    _night_case(
        "empty_0700",
        {**_ON, "HERMES_NIGHT_START": "07:00", "HERMES_NIGHT_END": "07:00"},
        "07:00",
        "07:00",
        720,
        True,
    ),
    _night_case(
        "empty_0820",
        {**_ON, "HERMES_NIGHT_START": "08:20", "HERMES_NIGHT_END": "08:20"},
        "08:20",
        "08:20",
        720,
        True,
    ),
    _night_case(
        "empty_0821",
        {**_ON, "HERMES_NIGHT_START": "08:21", "HERMES_NIGHT_END": "08:21"},
        "23:30",
        "07:30",
        720,
        True,
        "end_after_morning_batch",
        forbid=("08:21",),
    ),
    _night_case(
        "empty_1200",
        {**_ON, "HERMES_NIGHT_START": "12:00", "HERMES_NIGHT_END": "12:00"},
        "23:30",
        "07:30",
        720,
        True,
        "end_after_morning_batch",
        forbid=("12:00",),
    ),
]


@pytest.mark.parametrize("case", _NIGHT_CASES, ids=[str(case["id"]) for case in _NIGHT_CASES])
def test_night_window_rules(case: dict[str, object], caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    loaded = load_trader_settings(case["env"], quiet=True)  # type: ignore[arg-type]
    assert loaded.NIGHT_START == case["start"]
    assert loaded.NIGHT_END == case["end"]
    assert loaded.NIGHT_HOLD_MAX_MINUTES == case["maximum"]
    assert loaded.NIGHT_HOLD_ENABLED is case["enabled"]
    pair_lines = [
        record.getMessage()
        for record in caplog.records
        if "pair=NIGHT_START/NIGHT_END" in record.getMessage()
    ]
    reason = case["reason"]
    if reason is None:
        assert pair_lines == []
    else:
        assert len(pair_lines) == 1
        assert f"reason={reason}" in pair_lines[0]
        if case["max_reset"]:
            assert "max=720" in pair_lines[0]
        else:
            assert "max=" not in pair_lines[0]
    visible = caplog.text.replace("23:30", "").replace("07:30", "").replace("720", "")
    for token in case["forbid"]:  # type: ignore[union-attr]
        assert token not in visible
    assert "rejected" not in caplog.text


def test_short_max_warns_on_every_load(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    env = {"HERMES_NIGHT_HOLD_ENABLED": "true", "HERMES_NIGHT_HOLD_MAX_MINUTES": "300"}
    first = load_trader_settings(env, quiet=True)
    second = load_trader_settings(env, quiet=True)
    assert first.NIGHT_HOLD_ENABLED is True
    assert second.NIGHT_HOLD_ENABLED is True
    assert first.NIGHT_HOLD_MAX_MINUTES == second.NIGHT_HOLD_MAX_MINUTES == 720
    lines = [
        record.getMessage()
        for record in caplog.records
        if "pair=NIGHT_START/NIGHT_END" in record.getMessage()
    ]
    assert len(lines) == 2
    assert all("max=720" in line and "reason=window_too_long" in line for line in lines)
    assert "300" not in caplog.text
    assert "rejected" not in caplog.text


def test_night_hold_max_catalog_shape() -> None:
    spec = _by_key()["NIGHT_HOLD_MAX_MINUTES"]
    assert spec.default == 720
    assert spec.minimum == 60
    assert spec.maximum == 1439
    assert spec.unit == "minutes"
    assert spec.env == "HERMES_NIGHT_HOLD_MAX_MINUTES"
    assert spec.notes.startswith("Registered for later S7")
    assert "not consulted by live code in S1" in spec.notes
    assert "480" in spec.notes
    assert "NIGHT_HOLD_MAX_MINUTES" in _S7_KEYS
    notes = _by_key()
    enabled = notes["NIGHT_HOLD_ENABLED"].notes
    assert "S1" in enabled
    assert "R8" in enabled
    assert "is_night_hold" in enabled
    assert "Wired (default off)" in enabled
    assert "MORNING_BATCH_CLOCK" in notes["NIGHT_START"].notes
    assert "keep end <= 08:20" in notes["NIGHT_END"].notes
    assert "Not wired" in notes["MORNING_RECHECK"].notes
    assert "MORNING_BATCH_CLOCK" in notes["MORNING_RECHECK"].notes
    assert notes["NIGHT_HOLD_ENABLED"].default is False


def test_morning_batch_clock_stays_local_and_pairs_unchanged() -> None:
    import jarvise_trader

    assert settings_mod.MORNING_BATCH_CLOCK == "08:20"
    assert "MORNING_BATCH_CLOCK" not in jarvise_trader.__all__
    assert len(ORDERED_PAIRS) == 16
    flat = {key for pair in ORDERED_PAIRS for key in pair}
    assert "NIGHT_START" not in flat
    assert "NIGHT_END" not in flat
    assert "NIGHT_HOLD_ENABLED" not in flat
    assert "NIGHT_HOLD_MAX_MINUTES" not in flat
