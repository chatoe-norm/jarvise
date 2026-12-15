"""deploy_window.py: Bangkok no-deploy windows, the admitted span, and the deploy-window.sh shim."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra" / "deploy"))

import deploy_window as dw  # noqa: E402

SHIM = ROOT / "infra" / "deploy" / "deploy-window.sh"
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
BKK = timezone(timedelta(hours=7))


def _bkk(hour: int, minute: int, second: int = 0, *, day: int = 15) -> int:
    return int(datetime(2026, 12, day, hour, minute, second, tzinfo=BKK).timestamp())


@pytest.mark.parametrize(
    ("at", "need", "clear"),
    [
        (_bkk(8, 12, 59), 1, _bkk(8, 12, 59)),
        (_bkk(8, 13), 1, _bkk(8, 27)),
        (_bkk(8, 21, 59), 1, _bkk(8, 27)),
        (_bkk(8, 22), 1, _bkk(8, 27)),  # still inside the 08:18-08:26 scan slot
        (_bkk(8, 27), 1, _bkk(8, 27)),
        (_bkk(12, 17, 59), 1, _bkk(12, 17, 59)),
        (_bkk(12, 18), 1, _bkk(12, 27)),
        (_bkk(12, 26, 59), 1, _bkk(12, 27)),
        (_bkk(12, 27), 1, _bkk(12, 27)),
        (_bkk(13, 18), 1, _bkk(13, 18)),  # not a scan hour
        (_bkk(0, 18), 1, _bkk(0, 27)),
        (_bkk(8, 12, 55), 300, _bkk(8, 27)),  # need lookahead
        (_bkk(12, 0), 1080, _bkk(12, 0)),  # ends exactly at 12:18:00
        (_bkk(12, 0), 1081, _bkk(12, 27)),
        (_bkk(7, 59), 870, _bkk(8, 27)),  # paper span crosses 08:13
        (_bkk(23, 59), 1200, _bkk(0, 27, day=16)),  # across ICT midnight
    ],
)
def test_next_clear_table(at: int, need: int, clear: int) -> None:
    assert dw.next_clear(at, need) == clear


def test_bangkok_midnight_is_not_utc_midnight() -> None:
    utc_0018 = int(datetime(2026, 12, 15, 0, 18, tzinfo=UTC).timestamp())
    assert not dw.is_blackout(utc_0018)  # 07:18 ICT
    assert dw.is_blackout(utc_0018 - 7 * 3600)  # 00:18 ICT


class FakeClock:
    def __init__(self, wall: float) -> None:
        self.wall = wall
        self.mono_t = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.wall

    def mono(self) -> float:
        return self.mono_t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.wall += s
        self.mono_t += s


def _wait(fc: FakeClock, need: float, **kw) -> float:
    return dw.wait(need, clock=fc.clock, mono=fc.mono, sleep=fc.sleep, log=lambda m: None, **kw)


def test_clear_slot_returns_the_span_end_without_sleeping() -> None:
    fc = FakeClock(_bkk(3, 0))
    assert _wait(fc, 870) == 1000.0 + 870
    assert fc.slept == []


def test_wait_sleeps_until_the_overlap_clears_then_admits() -> None:
    fc = FakeClock(_bkk(8, 22))
    end = _wait(fc, 600)
    assert fc.wall == _bkk(8, 27)
    assert end == fc.mono_t + 600
    assert all(s <= dw.POLL_S for s in fc.slept)


def test_wait_longer_than_max_wait_is_refused_without_sleeping() -> None:
    fc = FakeClock(_bkk(8, 13))
    with pytest.raises(dw.WindowError):
        _wait(fc, 60, max_wait=14 * 60 - 1)
    assert fc.slept == []
    fc = FakeClock(_bkk(8, 13))
    _wait(fc, 60, max_wait=14 * 60)  # equal to the gap is allowed


def test_wait_past_the_run_deadline_is_refused() -> None:
    fc = FakeClock(_bkk(8, 20))
    with pytest.raises(dw.WindowError):
        _wait(fc, 600, deadline=fc.mono_t + 7 * 60 + 599)
    fc = FakeClock(_bkk(3, 0))
    with pytest.raises(dw.WindowError):
        _wait(fc, 600, deadline=fc.mono_t + 599)


def test_wall_clock_stepping_back_keeps_waiting() -> None:
    fc = FakeClock(_bkk(12, 26, 50))
    steps = iter([-60])

    def sleep(s: float) -> None:
        fc.sleep(s)
        fc.wall += next(steps, 0)

    dw.wait(30, clock=fc.clock, mono=fc.mono, sleep=sleep, log=lambda m: None)
    assert dw.next_clear(fc.wall, 30) == int(fc.wall)
    assert sum(fc.slept) > 10


@pytest.mark.parametrize("need", [0, -1, 7201])
def test_need_out_of_range_is_refused(need: int) -> None:
    with pytest.raises(dw.WindowError):
        _wait(FakeClock(_bkk(3, 0)), need)


def _shim(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed")
    base = {k: v for k, v in os.environ.items() if not k.startswith("DEPLOY_WINDOW_")}
    base.update(env)
    return subprocess.run([bash, str(SHIM), *args], env=base, capture_output=True, text=True, timeout=20)


def test_shim_check_settings_inside_a_window_does_not_sleep() -> None:
    proc = _shim("--check-settings", DEPLOY_WINDOW_NOW_EPOCH=str(_bkk(8, 15)))
    assert proc.returncode == 0, proc.stderr


def test_shim_clear_slot_and_refused_wait() -> None:
    assert _shim("--need", "300", DEPLOY_WINDOW_NOW_EPOCH=str(_bkk(3, 0))).returncode == 0
    proc = _shim("--need", "300", DEPLOY_WINDOW_NOW_EPOCH=str(_bkk(8, 13)), DEPLOY_WINDOW_MAX_WAIT_S="60")
    assert proc.returncode == 1
    assert "::error::" in proc.stderr


@pytest.mark.parametrize(
    ("args", "env", "code"),
    [
        (("--bogus",), {}, 2),
        (("--need",), {}, 2),
        (("--need", "0"), {}, 3),
        (("--need", "7201"), {}, 3),
        (("--check-settings",), {"DEPLOY_WINDOW_MAX_WAIT_S": ""}, 3),
        (("--check-settings",), {"DEPLOY_WINDOW_MAX_WAIT_S": "3601"}, 3),
        (("--check-settings",), {"DEPLOY_WINDOW_MAX_WAIT_S": "$(id)"}, 3),
    ],
)
def test_shim_usage_and_invalid_settings(args: tuple[str, ...], env: dict[str, str], code: int) -> None:
    assert _shim(*args, **env).returncode == code


def test_shim_and_helpers_are_executable() -> None:
    for name in ("deploy-window.sh", "deploy_window.py"):
        assert os.access(ROOT / "infra" / "deploy" / name, os.X_OK), name


def test_vps_deploy_pins_the_ict_table() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "for _var in ${!DEPLOY_WINDOW_@}; do" in text
    assert "date -d" not in text and "date --date" not in text
