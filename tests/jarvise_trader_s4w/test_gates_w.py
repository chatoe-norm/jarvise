"""Public-cycle regressions for the S4w PR-3 hard gates."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from tests.jarvise_trader_s4w.test_pr2_fix1 import _PERMISSIONS, _assert_budget, _perm
from tests.jarvise_trader_s4w.test_pr2_fix2 import _GOOD
from tests.jarvise_trader_s4w.test_pr2_writer import (
    START,
    Clock,
    Frozen,
    Router,
    Scripted,
    _service,
    _status,
)

from jarvise_trader.account_snapshot import MARKER_NAME, MARKER_REASONS, load_account_context
from jarvise_trader_writer.service import _max_sequential_reads

_RESTRICTIONS = "/sapi/v1/account/apiRestrictions"
_TIME = "/fapi/v1/time"
_ACCOUNT = "/fapi/v3/account"
_ORDERS = "/fapi/v1/openOrders"
_FIVE_HOURS_MS = 5 * 3_600_000
_NEG_1021 = b'{"code":-1021,"msg":"outside-recvWindow"}'


def _no_futures(router: Router) -> None:
    assert not any(path.startswith("/fapi/") for path in router.calls)


def _marker_reason(folder: Path) -> str:
    payload = json.loads((folder / MARKER_NAME).read_text(encoding="utf-8"))
    reason = payload["reason"]
    assert isinstance(reason, str)
    return reason


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("enableFooTrading", True),
        ("permitsUniversalTransfer", True),
        ("enableFooTrading", "false"),
    ],
)
def test_unknown_enable_or_permits_value_is_key_unsafe(
    tmp_path: Path,
    flag: str,
    value: object,
) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm({**_PERMISSIONS, flag: value}))]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    assert _marker_reason(tmp_path) == "key_unsafe"
    assert _status(tmp_path)["last_reason"] == "key_unsafe"


@pytest.mark.parametrize("place", ["parent", "grandparent"])
def test_symlinked_ancestor_writes_nothing_and_makes_no_request(tmp_path: Path, place: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    if place == "parent":
        real = tmp_path / "real"
        real.mkdir()
        link = real / "parent"
        link.symlink_to(outside, target_is_directory=True)
        folder = link / "book"
    else:
        link = tmp_path / "grand"
        link.symlink_to(outside, target_is_directory=True)
        folder = link / "parent" / "book"
    router = Router()
    service, logs, _sleeps, _clock = _service(folder, router)
    service.cycle()
    assert logs == ["writer_failed"]
    assert router.calls == []
    assert list(outside.iterdir()) == []
    assert not (outside / "writer_status.json").exists()
    assert not (outside / "parent" / "book" / "writer_status.json").exists()


def test_nested_missing_directory_is_created_and_status_written(tmp_path: Path) -> None:
    folder = tmp_path / "a" / "b" / "c"
    router = Router()
    service, logs, _sleeps, _clock = _service(folder, router)
    service.cycle()
    assert logs == ["ok"]
    assert router.calls
    status = folder / "writer_status.json"
    assert status.is_file()
    assert not status.is_symlink()
    assert _status(folder)["last_reason"] == "ok"
    assert stat.S_IMODE(folder.stat().st_mode) == 0o750
    assert stat.S_IMODE(status.stat().st_mode) == 0o640
    assert os.listdir(tmp_path / "a" / "b") == ["c"]


def test_forced_time_after_a_warm_clock_stays_inside_the_budget(tmp_path: Path) -> None:
    """Budget 354, audit 300s, clock 3600s, mode 86400s, key retry 1s.

    A warm cycle plus the failed audit fills 177. The retry must count the
    forced ``/time`` read once, or the rolling minute reaches 355.
    """
    router = Router()
    clock = Clock()
    router.queue[_RESTRICTIONS] = [
        Scripted(body=_GOOD),
        Scripted(status=400, body=_NEG_1021),
        Scripted(body=_GOOD),
    ]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        clock,
        ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M=354,
        ACCOUNT_SNAPSHOT_KEY_AUDIT_S=300,
        ACCOUNT_SNAPSHOT_CLOCK_CHECK_S=3600,
        ACCOUNT_SNAPSHOT_MODE_REFRESH_S=86400,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=1,
    )
    service.cycle()
    assert logs == ["ok"]
    clock.now += 250_000
    service.cycle()
    assert logs[-1] == "ok"
    clock.now += 50_000
    service.cycle()
    assert logs[-1] == "key_unsafe"
    for _step in range(6):
        if logs[-1] == "ok":
            break
        clock.now += service.next_wait_ms()
        service.cycle()
    assert logs[-1] == "ok"
    assert router.calls.count(_TIME) >= 2
    _assert_budget(router, 354)


def test_repeated_skew_after_timestamp_error_stays_clock_skew(tmp_path: Path) -> None:
    router = Router()
    clock = Clock()
    router.server_delta = 60_000
    router.queue[_RESTRICTIONS] = [Scripted(status=400, body=_NEG_1021)]
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        clock,
        ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S=1,
    )
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    for _step in range(3):
        before = len(router.calls)
        clock.now += service.next_wait_ms()
        service.cycle()
        assert logs[-1] == "clock_skew"
        assert _status(tmp_path)["last_reason"] == "clock_skew"
        assert _marker_reason(tmp_path) == "clock_skew"
        assert router.calls[before:] == [_TIME]
    router.server_delta = 0
    router.queue[_RESTRICTIONS] = [Scripted(body=_GOOD)]
    clock.now += service.next_wait_ms()
    service.cycle()
    assert logs[-1] == "ok"
    assert not (tmp_path / MARKER_NAME).exists()


def test_max_age_shorter_than_a_slow_cycle_does_not_start(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_MAX_AGE_S=1,
    )
    service.run(max_cycles=4)
    assert logs == ["config_invalid"]
    assert router.calls == []
    assert _marker_reason(tmp_path) == "writer_failed"
    assert _marker_reason(tmp_path) in MARKER_REASONS
    assert _status(tmp_path)["last_reason"] == "writer_failed"
    loaded = load_account_context(tmp_path, service._settings, clock.now + 1_000)
    assert loaded.context is None
    assert loaded.reason == "writer_failed"


def test_default_age_limit_still_publishes(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert len(router.calls) == _max_sequential_reads()
    assert not (tmp_path / MARKER_NAME).exists()


@pytest.mark.parametrize("kind", ["ban", "key"])
def test_wall_jump_back_does_not_stretch_backoff_or_key_retry(tmp_path: Path, kind: str) -> None:
    wall = Frozen(START)
    mono = Frozen(START)
    router = Router()
    if kind == "ban":
        router.queue[_ORDERS] = [Scripted(status=429, body=b"{}")]
    else:
        router.queue[_RESTRICTIONS] = [Scripted(status=500, body=b"{}")]
    service, _logs, _sleeps, _clock = _service(tmp_path, router, wall, monotonic=mono)
    service.cycle()
    wait = service.next_wait_ms()
    assert wait == 30_000
    calls = len(router.calls)
    wall.now -= _FIVE_HOURS_MS
    service.cycle()
    assert service.next_wait_ms() == wait
    assert len(router.calls) == calls


@pytest.mark.parametrize("delta", [6_000, -6_000])
def test_wall_step_past_the_threshold_rereads_audit_and_time(tmp_path: Path, delta: int) -> None:
    wall = Frozen(START)
    mono = Frozen(START)
    router = Router()
    service, _logs, _sleeps, _clock = _service(tmp_path, router, wall, monotonic=mono)
    service.cycle()
    wall.now += 10
    mono.now += 10
    before = len(router.calls)
    service.cycle()
    quiet = router.calls[before:]
    assert _RESTRICTIONS not in quiet
    assert _TIME not in quiet
    wall.now += delta
    mono.now += 10
    before = len(router.calls)
    service.cycle()
    fresh = router.calls[before:]
    assert _RESTRICTIONS in fresh
    assert _TIME in fresh


@pytest.mark.parametrize("delta", [4_000, 5_000])
def test_wall_step_within_the_threshold_forces_nothing(tmp_path: Path, delta: int) -> None:
    wall = Frozen(START)
    mono = Frozen(START)
    router = Router()
    service, _logs, _sleeps, _clock = _service(tmp_path, router, wall, monotonic=mono)
    service.cycle()
    wall.now += delta
    before = len(router.calls)
    service.cycle()
    fresh = router.calls[before:]
    assert _RESTRICTIONS not in fresh
    assert _TIME not in fresh


def test_false_invented_flag_and_unknown_metadata_still_publish(tmp_path: Path) -> None:
    body = {
        **_PERMISSIONS,
        "enableFooTrading": False,
        "vendorExtension": 1,
        "tradingAuthorityExpirationTime": None,
    }
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm(body))]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert not (tmp_path / MARKER_NAME).exists()
    assert _ACCOUNT in router.calls
