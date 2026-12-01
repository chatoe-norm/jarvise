"""Regression tests for S4w PR-2 fix round 1.

Each test drives ``WriterService.cycle`` or the read client. The behaviour
assertions fail on ``903464b``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import _settings
from tests.jarvise_trader_s4w.conftest import reject_binance_env
from tests.jarvise_trader_s4w.test_pr2_writer import (
    FIXTURES,
    START,
    Clock,
    Router,
    Scripted,
    _document,
    _service,
    _status,
)

from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_trader.account_snapshot import ACCOUNT_SNAPSHOT_NAME, MARKER_NAME
from jarvise_trader.read_settings import catalog_int
from jarvise_trader.settings import load_trader_settings, settings_catalog
from jarvise_trader_writer.account_snapshot import build_service, main, quiet_auth
from jarvise_trader_writer.read_client import steady_cycle_weight
from jarvise_trader_writer.service import WriterService

_DUAL = "/fapi/v1/positionSide/dual"
_MULTI = "/fapi/v1/multiAssetsMargin"
_ORDERS = "/fapi/v1/openOrders"
_ACCOUNT = "/fapi/v3/account"
_POSITIONS = "/fapi/v3/positionRisk"
_CONFIG = "/fapi/v1/symbolConfig"
_BRACKETS = "/fapi/v1/leverageBracket"
_RESTRICTIONS = "/sapi/v1/account/apiRestrictions"

_PATH_WEIGHT = {
    _RESTRICTIONS: "ACCOUNT_SNAPSHOT_WEIGHT_API_RESTRICTIONS",
    "/fapi/v1/time": "ACCOUNT_SNAPSHOT_WEIGHT_SERVER_TIME",
    _MULTI: "ACCOUNT_SNAPSHOT_WEIGHT_MULTI_ASSETS",
    _DUAL: "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_MODE",
    _BRACKETS: "ACCOUNT_SNAPSHOT_WEIGHT_LEVERAGE_BRACKET",
    _ORDERS: "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ORDERS",
    "/fapi/v1/openAlgoOrders": "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ALGO_ORDERS",
    _ACCOUNT: "ACCOUNT_SNAPSHOT_WEIGHT_ACCOUNT",
    _POSITIONS: "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_RISK",
    _CONFIG: "ACCOUNT_SNAPSHOT_WEIGHT_SYMBOL_CONFIG",
}

_PERMISSIONS = {
    "enableReading": True,
    "enableWithdrawals": False,
    "enableInternalTransfer": False,
    "permitsUniversalTransfer": False,
    "enableSpotAndMarginTrading": False,
    "enableFutures": False,
}


def _entry() -> bytes:
    return (FIXTURES / "fapi_v1_openOrders.entry.json").read_bytes()


def _stop() -> bytes:
    return (FIXTURES / "fapi_v1_openOrders.stop.json").read_bytes()


def _position() -> bytes:
    return (FIXTURES / "fapi_v3_positionRisk.one.json").read_bytes()


def _perm(body: dict[str, object]) -> bytes:
    return json.dumps(body).encode("ascii")


def _window_weights(router: Router) -> list[tuple[int, int]]:
    settings = _settings()
    weights = {path: catalog_int(settings, key) for path, key in _PATH_WEIGHT.items()}
    found: list[tuple[int, int]] = []
    for url, path in zip(router.urls, router.calls, strict=True):
        stamp = int(parse_qs(urlsplit(url).query)["timestamp"][0])
        found.append((stamp, weights[path]))
    return found


def _assert_budget(router: Router, budget: int) -> None:
    window = catalog_int(_settings(), "ACCOUNT_SNAPSHOT_WEIGHT_WINDOW_MS")
    stamps = _window_weights(router)
    for stamp, _weight in stamps:
        total = sum(weight for when, weight in stamps if stamp - window < when <= stamp)
        assert total <= budget


def _wide(count: int) -> tuple[bytes, bytes]:
    bracket = json.loads((FIXTURES / "fapi_v1_leverageBracket.one.json").read_text(encoding="utf-8"))
    configs: list[dict[str, object]] = [{"symbol": "BTCUSDT", "leverage": "5", "marginType": "isolated"}]
    brackets: list[dict[str, object]] = [bracket[0]]
    for index in range(count - 1):
        symbol = f"BAD {index}"
        configs.append({"symbol": symbol, "leverage": "x"})
        brackets.append({"symbol": symbol, "brackets": "no"})
    return (
        json.dumps(configs).encode("ascii"),
        json.dumps(brackets).encode("ascii"),
    )


@pytest.mark.parametrize(
    "script",
    [
        Scripted(status=500, body=b"{}"),
        Scripted(body=b"{}"),
        Scripted(body=b'{"dualSidePosition":"false"}'),
        Scripted(body=b'{"dualSidePosition":0}'),
    ],
)
def test_dual_failure_at_startup_does_not_publish(tmp_path: Path, script: Scripted) -> None:
    router = Router()
    router.queue[_DUAL] = [script]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["writer_failed"]
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()
    assert (tmp_path / MARKER_NAME).is_file()
    assert _MULTI in router.calls
    assert _DUAL in router.calls
    assert _ORDERS not in router.calls


def test_expired_dual_cache_does_not_publish(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    snapshot = (tmp_path / ACCOUNT_SNAPSHOT_NAME).read_bytes()
    assert service._dual is not None
    orders = router.calls.count(_ORDERS)
    clock.now = service._dual.at_ms + 600_000
    router.queue[_DUAL] = [Scripted(body=b"{}")]
    service.cycle()
    assert (tmp_path / ACCOUNT_SNAPSHOT_NAME).read_bytes() == snapshot
    assert (tmp_path / MARKER_NAME).is_file()
    assert _status(tmp_path)["last_reason"] == "writer_failed"
    assert logs[-1] == "writer_failed"
    assert router.calls.count(_MULTI) >= 2
    assert router.calls.count(_DUAL) >= 2
    assert router.calls.count(_ORDERS) == orders


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        _perm({key: value for key, value in _PERMISSIONS.items() if key != "enableFutures"}),
        _perm({**_PERMISSIONS, "enableReading": "false"}),
        b'{"code":-1121,"msg":"Invalid symbol."}',
        (
            b'{"enableReading":true,"enableWithdrawals":false,'
            b'"enableInternalTransfer":false,"permitsUniversalTransfer":false,'
            b'"enableSpotAndMarginTrading":false,"enableFutures":true,"enableFutures":false}'
        ),
    ],
)
def test_restrictions_body_must_be_exact_bools(tmp_path: Path, body: bytes) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=body)]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["key_unsafe"]
    assert service._stopped is True
    assert not any(path.startswith("/fapi/") for path in router.calls)
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


def test_futures_error_object_on_http_200_is_a_failed_section(tmp_path: Path) -> None:
    router = Router()
    router.queue[_ACCOUNT] = [Scripted(body=b'{"code":-1000,"msg":"error"}')]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["writer_failed"]
    assert _ACCOUNT in router.calls
    assert _POSITIONS not in router.calls
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


def test_string_success_code_is_not_an_error_object(tmp_path: Path) -> None:
    router = Router()
    router.queue[_ACCOUNT] = [
        Scripted(
            body=(
                b'{"code":"200","msg":"success","totalWalletBalance":"1000",'
                b'"totalUnrealizedProfit":"0","availableBalance":"1000","note":"a\\"b"}'
            )
        )
    ]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]


def test_reverse_orders_changed_stays_fast(tmp_path: Path) -> None:
    router = Router()
    entry = _entry()
    router.bodies[_ORDERS] = entry
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert service._cadence == "fast"
    previous = dict(service._previous or {})
    router.queue[_ORDERS] = [Scripted(body=b"[]"), Scripted(body=entry)]
    service.cycle()
    assert "orders_changed" in _document(tmp_path)["incomplete_reasons"]
    assert service._cadence == "fast"
    assert service.next_wait_ms() == 30_000
    assert service._previous == previous


def test_incomplete_cycle_does_not_move_fill_quantities(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert service._cadence == "slow"
    assert service._previous == {}
    fast_until = service._fast_until
    router.bodies[_POSITIONS] = _position()
    router.queue[_ORDERS] = [Scripted(body=_stop()), Scripted(body=b"[]")]
    service.cycle()
    document = _document(tmp_path)
    assert document["complete"] is False
    assert "orders_changed" in document["incomplete_reasons"]
    assert service._cadence == "slow"
    assert service._previous == {}
    assert service._fast_until == fast_until


def test_brackets_are_fetched_inside_every_data_window(tmp_path: Path) -> None:
    router = Router()
    router.bodies[_ORDERS] = _entry()
    service, logs, _sleeps, clock = _service(tmp_path, router)
    service.cycle()
    calls = list(router.calls)
    config_at = calls.index(_CONFIG)
    bracket_at = calls.index(_BRACKETS)
    assert config_at < bracket_at < calls.index(_ORDERS, config_at)
    assert _document(tmp_path)["maintenance_margin_rate"] == "0.004"
    assert steady_cycle_weight(_settings()) == 176
    before = router.calls.count(_BRACKETS)
    clock.now += 6_000
    service.cycle()
    assert router.calls.count(_BRACKETS) == before + 1
    assert _document(tmp_path)["maintenance_margin_rate"] == "0.004"
    assert logs == ["ok", "ok"]


def test_fast_mode_default_budget_waits_across_a_mode_refresh(tmp_path: Path) -> None:
    budget = catalog_int(_settings(), "ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M")
    assert budget == 400
    router = Router()
    clock = Clock()
    router.bodies[_ORDERS] = _entry()
    service, logs, _sleeps, _clock = _service(
        tmp_path,
        router,
        clock,
        ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M=budget,
        ACCOUNT_SNAPSHOT_JITTER_MS=0,
    )

    def _sleep(seconds: float) -> None:
        clock.now += int(round(seconds * 1000))

    service._sleep = _sleep
    service.run(max_cycles=25)
    assert "rate_limited" not in logs
    assert not (tmp_path / MARKER_NAME).exists()
    assert service._cadence == "fast"
    assert clock.now - START >= 600_000
    assert router.calls.count(_DUAL) >= 2
    assert router.calls.count(_MULTI) >= 2
    _assert_budget(router, budget)


def test_budget_wait_past_max_age_is_rate_limited(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M=400,
        ACCOUNT_SNAPSHOT_MAX_AGE_S=1,
    )
    service.cycle()
    assert logs == ["ok"]
    calls = len(router.calls)
    service.cycle()
    assert logs[-1] == "rate_limited"
    assert (tmp_path / MARKER_NAME).is_file()
    assert len(router.calls) == calls


def test_planned_weight_above_the_budget_is_rate_limited(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M=50,
    )
    service.cycle()
    assert logs == ["rate_limited"]
    assert router.calls == []
    assert (tmp_path / MARKER_NAME).is_file()


def test_more_than_500_config_and_bracket_rows_still_publish(tmp_path: Path) -> None:
    configs, brackets = _wide(501)
    router = Router()
    router.bodies[_CONFIG] = configs
    router.bodies[_BRACKETS] = brackets
    router.bodies[_ORDERS] = _entry()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert _document(tmp_path)["maintenance_margin_rate"] == "0.004"


def test_config_rows_over_the_raw_cap_fail(tmp_path: Path) -> None:
    configs, _brackets = _wide(1001)
    router = Router()
    router.bodies[_CONFIG] = configs
    service, logs, _sleeps, _clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_MAX_CONFIG_ROWS=1000,
    )
    service.cycle()
    assert logs == ["writer_failed"]
    assert _CONFIG in router.calls
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


@pytest.mark.parametrize(
    ("header", "delay_s"),
    [
        ("1200", 1200),
        (None, 30),
        ("nope", 30),
        ("-5", 30),
        ("999999", 259200),
        ("1" * 11, 30),
    ],
)
def test_retry_after_sets_backoff(tmp_path: Path, header: str | None, delay_s: int) -> None:
    router = Router()
    script = Scripted(status=429, body=b"{}")
    if header is not None:
        script = Scripted(status=429, body=b"{}", retry_after=header)
    router.queue[_ORDERS] = [script]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs[-1] == "rate_limited"
    assert (tmp_path / MARKER_NAME).is_file()
    assert service._backoff_until - service._cycle_now == delay_s * 1000


def test_weight_window_below_one_minute_is_rejected(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    loaded = load_trader_settings({"HERMES_ACCOUNT_SNAPSHOT_WEIGHT_WINDOW_MS": "59999"})
    assert loaded.ACCOUNT_SNAPSHOT_WEIGHT_WINDOW_MS == 60000
    warnings = [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name == "jarvise_trader.settings"
    ]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "reason=out_of_range" in message
    assert "59999" not in message
    spec = next(item for item in settings_catalog() if item.key == "ACCOUNT_SNAPSHOT_WEIGHT_WINDOW_MS")
    assert spec.minimum == 60000
    assert spec.default == 60000


def test_duplicate_position_amt_is_a_failed_section(tmp_path: Path) -> None:
    router = Router()
    router.queue[_POSITIONS] = [Scripted(body=b'[{"symbol":"BTCUSDT","positionAmt":"1","positionAmt":"0"}]')]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["writer_failed"]
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_nan_constant_is_a_failed_section(tmp_path: Path, constant: str) -> None:
    body = f'[{{"symbol":"BTCUSDT","positionAmt":"0","markPrice":{constant}}}]'.encode("ascii")
    router = Router()
    router.queue[_POSITIONS] = [Scripted(body=body)]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["writer_failed"]
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


def test_invalid_utf8_is_a_failed_section(tmp_path: Path) -> None:
    router = Router()
    router.queue[_POSITIONS] = [Scripted(body=b"\xff")]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["writer_failed"]
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


def test_deep_json_is_a_failed_section(tmp_path: Path) -> None:
    nested = '{"a":' * 8 + "1" + "}" * 8
    body = ('[{"symbol":"BTCUSDT","positionAmt":"0","extra":' + nested + "}]").encode("ascii")
    router = Router()
    router.queue[_POSITIONS] = [Scripted(body=body)]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["writer_failed"]
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


@pytest.mark.parametrize("header", ["²", "9" * 11])
def test_superscript_weight_header_is_not_a_weight(tmp_path: Path, header: str) -> None:
    router = Router()
    router.header = header
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert _status(tmp_path)["used_weight_1m"] is None


def test_unexpected_exception_writes_marker_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jarvise_trader.account_source import build_account_snapshot

    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    calls = {"n": 0}

    def _boom(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("secret-body")
        return build_account_snapshot(*args, **kwargs)

    monkeypatch.setattr("jarvise_trader_writer.service.build_account_snapshot", _boom)
    service.cycle()
    text = " ".join(logs)
    assert "RuntimeError" in text
    assert "secret-body" not in text
    assert logs[-1] == "writer_failed"
    marker = (tmp_path / MARKER_NAME).read_text(encoding="utf-8")
    status = json.dumps(_status(tmp_path))
    assert "secret-body" not in marker
    assert "secret-body" not in status
    assert "RuntimeError" not in marker
    service.cycle()
    assert logs[-1] == "ok"


def test_cycle_logs_only_the_type_when_the_marker_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jarvise_trader.account_snapshot import write_account_marker
    from jarvise_trader.account_source import build_account_snapshot

    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    state = {"build": 0, "marker": 0}

    def _boom(*args: object, **kwargs: object) -> object:
        state["build"] += 1
        if state["build"] == 1:
            raise RuntimeError("secret-body")
        return build_account_snapshot(*args, **kwargs)

    def _marker(*args: object, **kwargs: object) -> object:
        state["marker"] += 1
        if state["marker"] == 1:
            raise RuntimeError("marker-secret")
        return write_account_marker(*args, **kwargs)

    monkeypatch.setattr("jarvise_trader_writer.service.build_account_snapshot", _boom)
    monkeypatch.setattr("jarvise_trader_writer.service.write_account_marker", _marker)
    service.cycle()
    text = " ".join(logs)
    assert "secret-body" not in text
    assert "marker-secret" not in text
    assert text.count("RuntimeError") >= 2
    service.cycle()
    assert logs[-1] == "ok"


def test_binance_env_guard_rejects_a_dummy_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BINANCE_DUMMY_FOR_TEST", "not-a-secret")
    with pytest.raises(pytest.UsageError) as caught:
        reject_binance_env()
    message = str(caught.value)
    assert "BINANCE_DUMMY_FOR_TEST" in message
    assert "not-a-secret" not in message


def test_build_service_does_not_resolve_when_auth_is_injected(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _explode() -> BinanceAuth:
        raise FileNotFoundError("hidden-path")

    assert quiet_auth(_explode) is None

    def _forbidden() -> BinanceAuth:
        raise AssertionError("resolve_binance_auth")

    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_WRITER_ON", "false")
    monkeypatch.setattr(
        "jarvise_trader_writer.account_snapshot.resolve_binance_auth",
        _forbidden,
    )
    service = build_service(auth=None)
    service.run(max_cycles=1)
    assert "disabled" in capsys.readouterr().err
    monkeypatch.setattr(WriterService, "run", lambda self, **_kwargs: None)
    main()


def test_module_main_guard_does_not_resolve_a_real_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_WRITER_ON", "false")
    monkeypatch.setattr(WriterService, "run", lambda self, **_kwargs: None)
    monkeypatch.setattr(
        "jarvise_exchange.binance_spot.resolve_binance_auth",
        lambda: None,
    )
    import runpy
    import sys

    sys.modules.pop("jarvise_trader_writer.account_snapshot", None)
    runpy.run_module("jarvise_trader_writer.account_snapshot", run_name="__main__")
