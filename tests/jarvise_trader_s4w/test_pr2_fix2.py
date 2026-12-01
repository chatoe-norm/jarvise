"""Regression tests for S4w PR-2 fix round 2.

Changed behaviour is driven through ``WriterService.cycle``, ``run``,
``next_wait_ms``, settings validation, or the read client. Those assertions
failed on ``6ab439e``. Three locks already passed there: absent extra flags,
read-only flags, and a 429 on the key audit.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from tests.jarvise_trader_s4w.test_pr2_fix1 import _PERMISSIONS, _perm
from tests.jarvise_trader_s4w.test_pr2_writer import (
    FIXTURES,
    Clock,
    Router,
    Scripted,
    _document,
    _service,
    _status,
)

from jarvise_trader.account_snapshot import ACCOUNT_SNAPSHOT_NAME, MARKER_NAME
from jarvise_trader.settings import load_trader_settings, settings_catalog

_ORDERS = "/fapi/v1/openOrders"
_ALGOS = "/fapi/v1/openAlgoOrders"
_TIME = "/fapi/v1/time"
_RESTRICTIONS = "/sapi/v1/account/apiRestrictions"
_EXTRA_TRADING = (
    "enableMargin",
    "enableVanillaOptions",
    "enableFixApiTrade",
    "enablePortfolioMarginTrading",
)
_GOOD = (FIXTURES / "sapi_v1_apiRestrictions.read_only.json").read_bytes()


class _MaxJitter:
    def randrange(self, start: int, stop: int) -> int:
        del start
        return stop - 1


def _entry(flags: dict[str, object] | None) -> bytes:
    row: dict[str, object] = {
        "symbol": "BTCUSDT",
        "type": "LIMIT",
        "side": "BUY",
        "positionSide": "BOTH",
        "price": "90",
        "origQty": "0.01",
        "executedQty": "0",
        "status": "NEW",
        "orderId": 1002,
    }
    if flags is not None:
        row.update(flags)
    return json.dumps([row]).encode("ascii")


def _algo_entry() -> bytes:
    row = {
        "algoId": 9,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "positionSide": "BOTH",
        "orderType": "LIMIT",
        "algoStatus": "NEW",
        "price": "90",
        "quantity": "0.01",
    }
    return json.dumps([row]).encode("ascii")


def _no_futures(router: Router) -> None:
    assert not any(path.startswith("/fapi/") for path in router.calls)


@pytest.mark.parametrize("flag", _EXTRA_TRADING)
def test_extra_trading_flag_true_stops_the_key(tmp_path: Path, flag: str) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm({**_PERMISSIONS, flag: True}))]
    service, logs, _sleeps, clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    assert (tmp_path / MARKER_NAME).is_file()
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()
    calls = len(router.calls)
    clock.now += 86_400_000
    service.cycle()
    assert len(router.calls) == calls
    assert logs == ["key_unsafe"]


def test_extra_trading_flag_non_bool_stops_the_key(tmp_path: Path) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm({**_PERMISSIONS, "enableFixApiTrade": "false"}))]
    service, logs, _sleeps, clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    calls = len(router.calls)
    clock.now += 86_400_000
    service.cycle()
    assert len(router.calls) == calls


def test_absent_extra_flags_still_publish(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert not (tmp_path / MARKER_NAME).exists()


def test_read_only_flags_true_still_publish(tmp_path: Path) -> None:
    body = {
        **_PERMISSIONS,
        "ipRestrict": True,
        "enableFixReadOnly": True,
        "enableMargin": False,
        "createTime": 1700001,
    }
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm(body))]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]


def test_max_jitter_budget_sleep_marks_rate_limited_before_it_stales(tmp_path: Path) -> None:
    router = Router()
    clock = Clock()
    service, logs, sleeps, _clock = _service(
        tmp_path,
        router,
        clock,
        ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M=400,
        ACCOUNT_SNAPSHOT_MAX_AGE_S=60,
        ACCOUNT_SNAPSHOT_JITTER_MS=30000,
    )
    service._rng = _MaxJitter()
    service.cycle()
    assert logs == ["ok"]
    calls = len(router.calls)
    oldest = _document(tmp_path)["as_of_ms"]
    assert isinstance(oldest, int)
    service.run(max_cycles=1)
    assert sleeps == []
    assert logs[-1] == "rate_limited"
    assert (tmp_path / MARKER_NAME).is_file()
    assert _status(tmp_path)["last_reason"] == "rate_limited"
    assert len(router.calls) == calls
    wait = service.next_wait_ms()
    assert wait == 90_000
    assert clock.now - oldest + wait > 60_000


@pytest.mark.parametrize(
    ("body", "source"),
    [
        (_entry(None), _ORDERS),
        (_entry({"reduceOnly": "false", "closePosition": "false"}), _ORDERS),
        (_algo_entry(), _ALGOS),
    ],
)
def test_second_read_entry_from_slow_switches_to_fast(
    tmp_path: Path,
    body: bytes,
    source: str,
) -> None:
    """The entry is only in the second read, so ``pending_orders`` stays empty.

    Dropping the second-read check leaves the next wait at 60s.
    """
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert service.next_wait_ms() == 60_000
    router.queue[source] = [Scripted(body=b"[]"), Scripted(body=body)]
    service.cycle()
    document = _document(tmp_path)
    assert document["pending_orders"] == []
    assert "orders_changed" in document["incomplete_reasons"]
    assert service.next_wait_ms() == 30_000


def test_key_stop_marker_error_stays_inside_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm({**_PERMISSIONS, "enableFutures": True}))]
    service, logs, _sleeps, _clock = _service(tmp_path, router)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("marker-secret")

    monkeypatch.setattr("jarvise_trader_writer.service.write_account_marker", _boom)
    service.run(max_cycles=2)
    text = " ".join(logs)
    captured = capsys.readouterr()
    assert "RuntimeError" in text
    assert "marker-secret" not in text
    assert "marker-secret" not in captured.out
    assert "marker-secret" not in captured.err


def test_rate_limit_marker_error_stays_inside_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    router = Router()
    router.queue[_ORDERS] = [Scripted(status=429, body=b"{}")]
    service, logs, _sleeps, _clock = _service(tmp_path, router)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("marker-secret")

    monkeypatch.setattr("jarvise_trader_writer.service.write_account_marker", _boom)
    service.run(max_cycles=2)
    text = " ".join(logs)
    captured = capsys.readouterr()
    assert "RuntimeError" in text
    assert "marker-secret" not in text
    assert "marker-secret" not in captured.out
    assert "marker-secret" not in captured.err
    assert _ORDERS in router.calls


def test_directory_prep_error_stays_inside_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("dir-secret")

    monkeypatch.setattr("jarvise_trader_writer.service.default_snapshot_dir", _boom)
    service.run(max_cycles=2)
    text = " ".join(logs)
    captured = capsys.readouterr()
    assert "RuntimeError" in text
    assert "dir-secret" not in text
    assert "dir-secret" not in captured.out
    assert "dir-secret" not in captured.err
    assert router.calls == []


def test_restrictions_500_then_good_publishes(tmp_path: Path) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [
        Scripted(status=500, body=b"{}"),
        Scripted(body=_GOOD),
    ]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=45,
    )
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    assert (tmp_path / MARKER_NAME).is_file()
    assert service.next_wait_ms() == 45_000
    calls = len(router.calls)
    service.cycle()
    assert logs == ["key_unsafe"]
    assert len(router.calls) == calls
    clock.now += service.next_wait_ms()
    service.cycle()
    assert logs[-1] == "ok"
    assert not (tmp_path / MARKER_NAME).exists()


def test_restrictions_timeout_then_good_publishes(tmp_path: Path) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [
        Scripted(error=TimeoutError()),
        Scripted(body=_GOOD),
    ]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=45,
    )
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    clock.now += service.next_wait_ms()
    service.cycle()
    assert logs[-1] == "ok"


@pytest.mark.parametrize(
    "body",
    [
        b'{"code":-1121,"msg":"Invalid symbol."}',
        (
            b'{"enableReading":true,"enableWithdrawals":false,'
            b'"enableInternalTransfer":false,"permitsUniversalTransfer":false,'
            b'"enableSpotAndMarginTrading":false,"enableFutures":true,"enableFutures":false}'
        ),
        b'{"code":-1022,"msg":"not-json',
    ],
)
def test_unparsed_restrictions_body_retries(tmp_path: Path, body: bytes) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=body), Scripted(body=_GOOD)]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=45,
    )
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    assert "Invalid symbol." not in " ".join(logs)
    clock.now += service.next_wait_ms()
    service.cycle()
    assert logs[-1] == "ok"


def test_restrictions_timestamp_error_then_skew_is_clock_skew(tmp_path: Path) -> None:
    router = Router()
    router.server_delta = 60_000
    router.queue[_RESTRICTIONS] = [Scripted(status=400, body=b'{"code":-1021,"msg":"outside-recvWindow"}')]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=45,
    )
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    assert "outside-recvWindow" not in " ".join(logs)
    assert service.next_wait_ms() == 45_000
    clock.now += service.next_wait_ms()
    service.cycle()
    assert logs[-1] == "clock_skew"
    assert _TIME in router.calls
    assert _ORDERS not in router.calls
    assert "outside-recvWindow" not in " ".join(logs)


def test_restrictions_timestamp_error_then_good_clock_publishes(tmp_path: Path) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [
        Scripted(status=400, body=b'{"code":-1021,"msg":"outside-recvWindow"}'),
        Scripted(body=_GOOD),
    ]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=45,
    )
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    clock.now += service.next_wait_ms()
    service.cycle()
    assert logs[-1] == "ok"
    assert "outside-recvWindow" not in " ".join(logs)


def test_unsafe_parsed_flag_does_not_retry(tmp_path: Path) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm({**_PERMISSIONS, "enableMargin": True}))]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=45,
    )
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    calls = len(router.calls)
    clock.now += 86_400_000
    service.cycle()
    assert len(router.calls) == calls
    assert logs == ["key_unsafe"]


def test_restrictions_rate_limit_stays_on_the_ban_backoff(tmp_path: Path) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(status=429, body=b"{}", retry_after="1200")]
    service, logs, _sleeps, _clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=45,
    )
    service.cycle()
    assert logs[-1] == "rate_limited"
    _no_futures(router)
    assert service.next_wait_ms() == 1_200_000


def test_key_retry_doubles_then_stops_at_the_cap(tmp_path: Path) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [
        Scripted(status=500, body=b"{}"),
        Scripted(status=500, body=b"{}"),
        Scripted(body=_GOOD),
    ]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=45,
        ACCOUNT_SNAPSHOT_KEY_RETRY_MAX_S=50,
    )
    service.cycle()
    assert service.next_wait_ms() == 45_000
    clock.now += service.next_wait_ms()
    service.cycle()
    assert logs[-1] == "key_unsafe"
    assert service.next_wait_ms() == 50_000
    clock.now += service.next_wait_ms()
    service.cycle()
    assert logs[-1] == "ok"


@pytest.mark.parametrize("raw", ["120", "259199"])
def test_ban_cap_rejects_a_short_maximum(
    raw: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    loaded = load_trader_settings({"HERMES_ACCOUNT_SNAPSHOT_BAN_MAX_S": raw})
    assert loaded.ACCOUNT_SNAPSHOT_BAN_MAX_S == 259200
    warnings = [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name == "jarvise_trader.settings"
    ]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "reason=out_of_range" in message
    assert raw not in message
    spec = next(item for item in settings_catalog() if item.key == "ACCOUNT_SNAPSHOT_BAN_MAX_S")
    assert spec.default == 259200
    assert spec.minimum == 259200
    assert spec.maximum == 604800


def test_ban_cap_honours_retry_after_up_to_seven_days(tmp_path: Path) -> None:
    loaded = load_trader_settings({"HERMES_ACCOUNT_SNAPSHOT_BAN_MAX_S": "604800"})
    assert loaded.ACCOUNT_SNAPSHOT_BAN_MAX_S == 604800
    router = Router()
    router.queue[_ORDERS] = [Scripted(status=429, body=b"{}", retry_after="604800")]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_BAN_MAX_S=604800,
    )
    service.cycle()
    assert logs[-1] == "rate_limited"
    assert service.next_wait_ms() == 604_800_000
    clock.now += service.next_wait_ms()
    router.queue[_ORDERS] = [Scripted(status=418, body=b"{}", retry_after="604801")]
    service.cycle()
    assert logs[-1] == "rate_limited"
    assert service.next_wait_ms() == 604_800_000
