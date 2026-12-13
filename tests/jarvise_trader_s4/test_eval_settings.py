"""Bounds for the E1 catalog keys. Out of range falls back; it is not clamped."""

from __future__ import annotations

import logging
from dataclasses import replace

import pytest

from jarvise_trader.catalog import settings_catalog
from jarvise_trader.settings import load_trader_settings
from jarvise_trader.sources import DECLARED_SOURCES, MAX_BARS

NEW_ORDER = (
    "EVAL_WINDOW_START_MS",
    "EVAL_WINDOW_END_MS",
    "EVAL_SENS_FEE_BPS",
    "EVAL_SENS_SLIP_BPS",
    "EVAL_CARD_KINDS",
    "EVAL_COHORT",
    "EVAL_DECISION_STEP_MIN",
    "EVAL_ENTRY_MODEL",
    "EVAL_EXIT_MODEL",
    "SIM_STOP_FIRST_AMBIGUOUS",
    "SIM_MAX_HOLD_HOURS",
    "SIM_FUNDING_MODE",
    "SIM_FUNDING_INTERVAL_H",
    "EVAL_PRICE_SOURCE_SIM",
    "EVAL_PRICE_SOURCE_GATES",
    "EVAL_SYNTH_WALLET_USDT",
    "EVAL_EVENT_WINDOW_MIN",
    "EVAL_BOOTSTRAP_BLOCK_LEN",
    "EVAL_SEED",
    "EVAL_DATA_MIN_COVERAGE_PCT",
    "EVAL_REPORT_DECIMALS",
    "EVAL_FETCH_ON",
    "EVAL_STORE_PATH",
    "EVAL_INPUT_DIR",
    "EVAL_REPORT_DIR",
    "EVAL_PARITY_MIN_PCT",
    "EVAL_FETCH_CHUNK_BARS",
    "EVAL_FETCH_PAUSE_MS",
    "EVAL_HTTP_TIMEOUT_S",
)

_INT_LOW = "-4242424242"
_INT_HIGH = "999999999999999999999"
_FLOAT_LOW = "-77.125"
_FLOAT_HIGH = "1234567890123.125"


def _spec(key: str):
    return next(item for item in settings_catalog() if item.key == key)


def _load(env: dict[str, str]):
    return load_trader_settings(env)


def test_new_keys_append_after_the_previous_catalog() -> None:
    keys = [item.key for item in settings_catalog()]
    reviewer_at = keys.index("REVIEWER_ENABLED")
    assert keys[reviewer_at - len(NEW_ORDER) : reviewer_at] == list(NEW_ORDER)
    assert "EVAL_LOOKBACK_DAYS" not in keys
    assert len(keys) == 559


def test_fetch_chunk_and_price_sources_match_declared_facts() -> None:
    chunk = _spec("EVAL_FETCH_CHUNK_BARS")
    assert chunk.maximum == MAX_BARS == 10_000
    sim = _spec("EVAL_PRICE_SOURCE_SIM")
    assert sim.allowed == tuple(DECLARED_SOURCES)
    gates = _spec("EVAL_PRICE_SOURCE_GATES")
    assert gates.allowed == ("db_spot", "binance_spot")
    assert gates.default == "db_spot"


@pytest.mark.parametrize("key", NEW_ORDER)
def test_new_key_bounds_fall_back(key: str, caplog: pytest.LogCaptureFixture) -> None:
    spec = _spec(key)
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    assert spec.env == "HERMES_" + key
    assert getattr(_load({}), key) == spec.default
    caplog.clear()
    if spec.kind in {"int", "float"}:
        assert spec.minimum is not None and spec.maximum is not None
        low = _load({spec.env: str(spec.minimum)})
        high = _load({spec.env: str(spec.maximum)})
        assert getattr(low, key) == spec.minimum
        assert getattr(high, key) == spec.maximum
        sentinel = _INT_HIGH if spec.kind == "int" else _FLOAT_HIGH
        below = _INT_LOW if spec.kind == "int" else _FLOAT_LOW
        caplog.clear()
        above_loaded = _load({spec.env: sentinel})
        assert getattr(above_loaded, key) == spec.default
        assert "out_of_range" in caplog.text
        assert sentinel not in caplog.text
        caplog.clear()
        below_loaded = _load({spec.env: below})
        assert getattr(below_loaded, key) == spec.default
        assert "out_of_range" in caplog.text
        assert below not in caplog.text
        if spec.default != spec.maximum:
            assert getattr(above_loaded, key) != spec.maximum
    elif spec.kind == "bool":
        assert getattr(_load({spec.env: "true"}), key) is True
        assert getattr(_load({spec.env: "false"}), key) is False
        caplog.clear()
        assert getattr(_load({spec.env: "not-a-bool-zz"}), key) is spec.default
        assert "bad_bool" in caplog.text
        assert "not-a-bool-zz" not in caplog.text
    elif spec.kind == "enum":
        assert spec.allowed is not None
        for value in spec.allowed:
            assert getattr(_load({spec.env: value}), key) == value
        caplog.clear()
        assert getattr(_load({spec.env: "not-an-enum-zz"}), key) == spec.default
        assert "bad_enum" in caplog.text
        assert "not-an-enum-zz" not in caplog.text
    elif spec.kind == "csv_str":
        assert getattr(_load({spec.env: "sent"}), key) == ("sent",)
        assert getattr(_load({spec.env: "blocked"}), key) == ("blocked",)
        assert getattr(_load({spec.env: "blocked,sent"}), key) == ("blocked", "sent")
        caplog.clear()
        assert getattr(_load({spec.env: "sent,sent"}), key) == spec.default
        assert "duplicate" in caplog.text
        caplog.clear()
        assert getattr(_load({spec.env: "not-a-kind-zz"}), key) == spec.default
        assert "bad_enum" in caplog.text
        assert "not-a-kind-zz" not in caplog.text
    elif spec.kind == "token":
        assert getattr(_load({spec.env: "core7_4h_v3"}), key) == "core7_4h_v3"
        assert getattr(_load({spec.env: "A" * 64}), key) == "A" * 64
        caplog.clear()
        rejected = "A" * 65
        assert getattr(_load({spec.env: rejected}), key) == spec.default
        assert "bad_token" in caplog.text
        assert rejected not in caplog.text
        caplog.clear()
        assert getattr(_load({spec.env: "bad cohort zz"}), key) == spec.default
        assert "bad cohort zz" not in caplog.text
    elif spec.kind == "path":
        assert spec.default.startswith("./data/hermes/")
        absolute = "/tmp/hermes-eval-zz.sqlite"
        assert getattr(_load({spec.env: absolute}), key) == absolute
        caplog.clear()
        relative = "./not-the-plan-default-zz"
        assert getattr(_load({spec.env: relative}), key) == spec.default
        assert "bad_path" in caplog.text
        assert relative not in caplog.text
    else:
        raise AssertionError(spec.kind)


def test_decision_step_and_timeout_read_catalog_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_trader.eval.bounds import catalog_int_bounds
    from jarvise_trader.eval.history import EvalConfigError, require_decision_step
    from jarvise_trader.eval.http_transport import PublicKlineTransport, TransportError

    step = _spec("EVAL_DECISION_STEP_MIN")
    timeout = _spec("EVAL_HTTP_TIMEOUT_S")
    assert catalog_int_bounds(step.key) == (step.minimum, step.maximum)
    assert catalog_int_bounds(timeout.key) == (timeout.minimum, timeout.maximum)
    assert require_decision_step(step.minimum, "5m") == step.minimum
    assert require_decision_step(step.maximum, "5m") == step.maximum
    patched = []
    for spec in settings_catalog():
        if spec.key == "EVAL_DECISION_STEP_MIN":
            patched.append(replace(spec, minimum=15, maximum=15))
        elif spec.key == "EVAL_HTTP_TIMEOUT_S":
            patched.append(replace(spec, minimum=7, maximum=7))
        else:
            patched.append(spec)
    monkeypatch.setattr("jarvise_trader.eval.bounds.settings_catalog", lambda: tuple(patched))
    assert catalog_int_bounds("EVAL_DECISION_STEP_MIN") == (15, 15)
    assert require_decision_step(15, "5m") == 15
    with pytest.raises(EvalConfigError, match="decision_step_bounds"):
        require_decision_step(30, "5m")
    opened = {"n": 0}

    def opener(_request: object, _timeout: int) -> object:
        opened["n"] += 1
        raise AssertionError("opened")

    with pytest.raises(TransportError, match="bad_timeout"):
        PublicKlineTransport(_load({"HERMES_EVAL_FETCH_ON": "true"}), opener=opener)  # type: ignore[arg-type]
    assert opened["n"] == 0
    PublicKlineTransport(
        _load({"HERMES_EVAL_FETCH_ON": "true", "HERMES_EVAL_HTTP_TIMEOUT_S": "7"}),
        opener=opener,  # type: ignore[arg-type]
    )
    assert opened["n"] == 0
