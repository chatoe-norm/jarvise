"""No-deploy windows are Asia/Bangkok clocks, waited out before a restart."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WINDOW = ROOT / "infra" / "deploy" / "deploy-window.sh"
HERMES = ROOT / "infra" / "deploy" / "hermes-redeploy.sh"
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"

BKK = timezone(timedelta(hours=7))

SETTINGS = (
    "DEPLOY_WINDOW_UTC_OFFSET_S",
    "DEPLOY_WINDOW_UTC_OFFSET_S_MAX",
    "DEPLOY_WINDOW_MORNING_START_MIN",
    "DEPLOY_WINDOW_MORNING_START_MIN_MAX",
    "DEPLOY_WINDOW_MORNING_END_MIN",
    "DEPLOY_WINDOW_MORNING_END_MIN_MAX",
    "DEPLOY_WINDOW_SCAN_HOUR_STEP",
    "DEPLOY_WINDOW_SCAN_HOUR_STEP_MAX",
    "DEPLOY_WINDOW_SCAN_START_MIN",
    "DEPLOY_WINDOW_SCAN_START_MIN_MAX",
    "DEPLOY_WINDOW_SCAN_END_MIN",
    "DEPLOY_WINDOW_SCAN_END_MIN_MAX",
    "DEPLOY_WINDOW_MAX_WAIT_S",
    "DEPLOY_WINDOW_MAX_WAIT_S_MAX",
    "DEPLOY_WINDOW_POLL_S",
    "DEPLOY_WINDOW_POLL_S_MAX",
)

BOUNDS = (
    ("DEPLOY_WINDOW_UTC_OFFSET_S", "DEPLOY_WINDOW_UTC_OFFSET_S_MAX", "50400"),
    ("DEPLOY_WINDOW_MORNING_START_MIN", "DEPLOY_WINDOW_MORNING_START_MIN_MAX", "1439"),
    ("DEPLOY_WINDOW_MORNING_END_MIN", "DEPLOY_WINDOW_MORNING_END_MIN_MAX", "1439"),
    ("DEPLOY_WINDOW_SCAN_HOUR_STEP", "DEPLOY_WINDOW_SCAN_HOUR_STEP_MAX", "24"),
    ("DEPLOY_WINDOW_SCAN_START_MIN", "DEPLOY_WINDOW_SCAN_START_MIN_MAX", "59"),
    ("DEPLOY_WINDOW_SCAN_END_MIN", "DEPLOY_WINDOW_SCAN_END_MIN_MAX", "59"),
    ("DEPLOY_WINDOW_MAX_WAIT_S", "DEPLOY_WINDOW_MAX_WAIT_S_MAX", "3600"),
    ("DEPLOY_WINDOW_POLL_S", "DEPLOY_WINDOW_POLL_S_MAX", "600"),
)

INVALID_VALUES = ("0", "-1", "abc", "", "08", " 5", "1e3")
TWENTY_DIGITS = "9" * 20

# (label, hour, minute, second, extra env, seconds a shimmed sleep must record)
BOUNDARIES = (
    ("08:12:59 outside morning", 8, 12, 59, {"DEPLOY_WINDOW_SCAN_HOUR_STEP": "5"}, 0),
    ("08:13:00 morning start", 8, 13, 0, {"DEPLOY_WINDOW_SCAN_HOUR_STEP": "5"}, 540),
    ("08:21:59 still morning", 8, 21, 59, {"DEPLOY_WINDOW_SCAN_HOUR_STEP": "5"}, 1),
    ("08:22:00 morning clear", 8, 22, 0, {"DEPLOY_WINDOW_SCAN_HOUR_STEP": "5"}, 0),
    ("00:17:59 outside scan", 0, 17, 59, {}, 0),
    ("00:18:00 scan start", 0, 18, 0, {}, 540),
    ("00:26:59 still scan", 0, 26, 59, {}, 1),
    ("00:27:00 scan clear", 0, 27, 0, {}, 0),
    ("04:25 scan", 4, 25, 0, {}, 120),
    ("12:25 scan", 12, 25, 0, {}, 120),
    ("16:25 scan", 16, 25, 0, {}, 120),
    ("20:25 scan", 20, 25, 0, {}, 120),
    ("01:25 not a scan hour", 1, 25, 0, {}, 0),
    ("02:25 not a scan hour", 2, 25, 0, {}, 0),
    ("06:25 not a scan hour", 6, 25, 0, {}, 0),
    ("08:25 scan under defaults", 8, 25, 0, {}, 120),
    ("08:13 chains through the 08:26 scan", 8, 13, 0, {}, 840),
    ("08:22 still inside the 08 scan", 8, 22, 0, {}, 300),
)


def _need_bash() -> None:
    if sys.platform == "win32" or shutil.which("bash") is None:
        pytest.skip("POSIX bash")


def _bkk(hour: int, minute: int, second: int, *, day: int = 15) -> int:
    return int(datetime(2026, 6, day, hour, minute, second, tzinfo=BKK).timestamp())


def _install(tmp_path: Path) -> tuple[Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    log = tmp_path / "sleep.log"
    (bindir / "sleep").write_text(
        '#!/bin/bash\nprintf \'%s\\n\' "$1" >> "${SLEEP_LOG:?}"\n',
        encoding="utf-8",
    )
    (bindir / "sleep").chmod(0o755)
    (bindir / "date").write_text(
        "#!/bin/bash\necho 'date must not run' >&2\nexit 99\n",
        encoding="utf-8",
    )
    (bindir / "date").chmod(0o755)
    return bindir, log


def _slept(log: Path) -> int:
    if not log.exists():
        return 0
    text = log.read_text(encoding="utf-8").strip()
    if not text:
        return 0
    return sum(int(line) for line in text.splitlines())


def _run(
    tmp_path: Path,
    *args: str,
    epoch: int | None = None,
    extra: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], int, list[str]]:
    _need_bash()
    bindir, log = _install(tmp_path)
    env = {key: value for key, value in os.environ.items() if not key.startswith("DEPLOY_WINDOW_")}
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["SLEEP_LOG"] = str(log)
    if epoch is not None:
        env["DEPLOY_WINDOW_NOW_EPOCH"] = str(epoch)
    if extra:
        env.update(extra)
    bash = shutil.which("bash")
    assert bash is not None
    proc = subprocess.run(
        [bash, str(WINDOW), *args],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    lines: list[str] = []
    if log.exists():
        lines = [line for line in log.read_text(encoding="utf-8").splitlines() if line]
    return proc, _slept(log), lines


@pytest.mark.parametrize(("label", "hour", "minute", "second", "extra", "wait"), BOUNDARIES)
def test_window_boundaries(
    tmp_path: Path,
    label: str,
    hour: int,
    minute: int,
    second: int,
    extra: dict[str, str],
    wait: int,
) -> None:
    proc, slept, _lines = _run(tmp_path, epoch=_bkk(hour, minute, second), extra=extra)
    assert proc.returncode == 0, (label, proc.stdout, proc.stderr)
    assert slept == wait, label
    if wait == 0:
        assert proc.stdout == ""
        assert "::notice::" not in proc.stdout
    else:
        assert "::notice::" in proc.stdout
        assert "::error::" not in proc.stdout


def test_bangkok_midnight_is_not_utc_midnight(tmp_path: Path) -> None:
    utc = int(datetime(2026, 6, 15, 0, 18, 0, tzinfo=UTC).timestamp())
    outside, outside_slept, _lines = _run(tmp_path, epoch=utc)
    assert outside.returncode == 0, outside.stderr
    assert outside_slept == 0
    bangkok = _bkk(0, 18, 0)
    blocked, blocked_slept, _lines = _run(tmp_path / "bkk", epoch=bangkok)
    assert blocked.returncode == 0, blocked.stderr
    assert blocked_slept == 540
    shifted, shifted_slept, _lines = _run(
        tmp_path / "shift",
        epoch=bangkok,
        extra={"DEPLOY_WINDOW_UTC_OFFSET_S": "3600"},
    )
    assert shifted.returncode == 0, shifted.stderr
    assert shifted_slept == 0


def test_max_wait_equal_to_the_gap_is_allowed_and_one_more_second_stops(
    tmp_path: Path,
) -> None:
    epoch = _bkk(8, 13, 0)
    allowed, allowed_slept, _lines = _run(
        tmp_path / "ok",
        epoch=epoch,
        extra={"DEPLOY_WINDOW_MAX_WAIT_S": "840"},
    )
    assert allowed.returncode == 0, allowed.stdout
    assert allowed_slept == 840
    refused, refused_slept, refused_lines = _run(
        tmp_path / "no",
        epoch=epoch,
        extra={"DEPLOY_WINDOW_MAX_WAIT_S": "839"},
    )
    assert refused.returncode == 1
    assert refused_slept == 0
    assert refused_lines == []
    assert "::error::" in refused.stdout
    assert "DEPLOY_WINDOW_MAX_WAIT_S" in refused.stdout
    assert "not deploying" in refused.stdout


def test_poll_longer_than_the_remainder_sleeps_once(tmp_path: Path) -> None:
    proc, slept, lines = _run(
        tmp_path,
        epoch=_bkk(0, 26, 0),
        extra={"DEPLOY_WINDOW_POLL_S": "1000", "DEPLOY_WINDOW_POLL_S_MAX": "1000"},
    )
    assert proc.returncode == 0, proc.stderr
    assert lines == ["60"]
    assert slept == 60


def test_check_settings_inside_a_window_does_not_sleep(tmp_path: Path) -> None:
    proc, slept, lines = _run(tmp_path, "--check-settings", epoch=_bkk(8, 13, 0))
    assert proc.returncode == 0, proc.stderr
    assert slept == 0
    assert lines == []
    assert proc.stdout == ""


def test_now_epoch_does_not_call_date(tmp_path: Path) -> None:
    proc, slept, _lines = _run(tmp_path, epoch=_bkk(3, 0, 0))
    assert proc.returncode == 0, proc.stderr
    assert slept == 0
    assert "date must not run" not in proc.stderr


def _code(path: Path) -> str:
    lines: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        if " #" in line:
            line = line.split(" # ", 1)[0]
        lines.append(line)
    return "\n".join(lines)


def test_scripts_do_not_call_date_d() -> None:
    for path in (WINDOW, HERMES, DEPLOY):
        code = _code(path)
        assert "date -d" not in code
        assert "date --date" not in code
    window = WINDOW.read_text(encoding="utf-8")
    assert 'sleep "$chunk"' in window
    assert "There is no off switch." in window


def test_usage_is_exit_2(tmp_path: Path) -> None:
    extra, _slept, _lines = _run(tmp_path / "extra", "--check-settings", "more")
    unknown, _slept, _lines = _run(tmp_path / "unknown", "--off")
    assert extra.returncode == 2
    assert unknown.returncode == 2
    assert "usage:" in extra.stderr
    assert "invalid " not in extra.stderr


@pytest.mark.parametrize("name", SETTINGS)
@pytest.mark.parametrize("value", INVALID_VALUES)
def test_invalid_setting_exits_3(tmp_path: Path, name: str, value: str) -> None:
    proc, slept, _lines = _run(tmp_path, "--check-settings", extra={name: value})
    assert proc.returncode == 3
    assert f"invalid {name}:" in proc.stderr
    assert slept == 0


@pytest.mark.parametrize("name", SETTINGS)
def test_shell_metacharacter_setting_is_not_evaluated(tmp_path: Path, name: str) -> None:
    marker = tmp_path / "marker"
    proc, _slept, _lines = _run(
        tmp_path,
        "--check-settings",
        extra={name: "a[$(touch marker)]"},
    )
    assert proc.returncode == 3
    assert name in proc.stderr
    assert not marker.exists()


@pytest.mark.parametrize(("name", "max_name", "default_max"), BOUNDS)
def test_value_above_default_bound_is_invalid(
    tmp_path: Path, name: str, max_name: str, default_max: str
) -> None:
    over = str(int(default_max) + 1)
    proc, _slept, _lines = _run(tmp_path, "--check-settings", extra={name: over})
    assert proc.returncode == 3
    assert f"invalid {name}:" in proc.stderr
    assert max_name in proc.stderr


@pytest.mark.parametrize(("name", "max_name", "default_max"), BOUNDS)
def test_adjusted_bound_rejects_a_lower_ceiling(
    tmp_path: Path, name: str, max_name: str, default_max: str
) -> None:
    assert int(default_max) > 20
    proc, _slept, _lines = _run(
        tmp_path,
        "--check-settings",
        extra={name: "20", max_name: "10"},
    )
    assert proc.returncode == 3
    assert f"invalid {name}:" in proc.stderr


@pytest.mark.parametrize(("name", "max_name", "default_max"), BOUNDS)
def test_value_equal_to_its_bound_is_valid(
    tmp_path: Path, name: str, max_name: str, default_max: str
) -> None:
    extra = {name: default_max, max_name: default_max}
    if name == "DEPLOY_WINDOW_MORNING_START_MIN":
        extra["DEPLOY_WINDOW_MORNING_END_MIN"] = default_max
        extra["DEPLOY_WINDOW_MORNING_END_MIN_MAX"] = default_max
    if name == "DEPLOY_WINDOW_SCAN_START_MIN":
        extra["DEPLOY_WINDOW_SCAN_END_MIN"] = default_max
        extra["DEPLOY_WINDOW_SCAN_END_MIN_MAX"] = default_max
    proc, _slept, _lines = _run(tmp_path, "--check-settings", extra=extra)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("name", SETTINGS)
def test_twenty_digit_setting_is_invalid(tmp_path: Path, name: str) -> None:
    proc, _slept, _lines = _run(tmp_path, "--check-settings", extra={name: TWENTY_DIGITS})
    assert proc.returncode == 3
    assert name in proc.stderr
    assert "exceeds 18 digits" in proc.stderr


def test_end_before_start_names_the_end_variable(tmp_path: Path) -> None:
    proc, _slept, _lines = _run(
        tmp_path,
        "--check-settings",
        extra={"DEPLOY_WINDOW_MORNING_END_MIN": "400"},
    )
    assert proc.returncode == 3
    assert "invalid DEPLOY_WINDOW_MORNING_END_MIN:" in proc.stderr
    assert "DEPLOY_WINDOW_MORNING_START_MIN" in proc.stderr
    scan, _slept, _lines = _run(
        tmp_path / "scan",
        "--check-settings",
        extra={"DEPLOY_WINDOW_SCAN_END_MIN": "10"},
    )
    assert scan.returncode == 3
    assert "invalid DEPLOY_WINDOW_SCAN_END_MIN:" in scan.stderr


def test_bad_now_epoch_names_the_variable(tmp_path: Path) -> None:
    proc, _slept, _lines = _run(
        tmp_path,
        "--check-settings",
        extra={"DEPLOY_WINDOW_NOW_EPOCH": "abc"},
    )
    assert proc.returncode == 3
    assert "DEPLOY_WINDOW_NOW_EPOCH" in proc.stderr


def test_helper_documents_settings() -> None:
    header = WINDOW.read_text(encoding="utf-8").split("set -euo pipefail", 1)[0]
    for name in SETTINGS:
        assert name in header
    assert "25200" in header
    assert "493" in header
    assert "501" in header
    assert "1800" in header
    assert "DEPLOY_WINDOW_NOW_EPOCH" in header
    assert "--check-settings" in header
    assert "exit 1" in header
    assert "exit 3" in header


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bit")
def test_helper_is_executable() -> None:
    assert WINDOW.is_file()
    assert WINDOW.stat().st_mode & stat.S_IXUSR


def test_need_refuses_a_start_seconds_before_the_boundary(tmp_path: Path) -> None:
    # 08:12:55 is outside every window, but a 300s restart would run into
    # 08:13 (morning) and the chained 08:18 slot, so it waits until 08:27.
    proc, slept, _lines = _run(tmp_path, "--need", "300", epoch=_bkk(8, 12, 55))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert slept == 845
    plain, plain_slept, _ = _run(tmp_path / "plain", epoch=_bkk(8, 12, 55))
    assert plain.returncode == 0 and plain_slept == 0


def test_need_with_a_clear_slot_does_not_wait(tmp_path: Path) -> None:
    proc, slept, _lines = _run(tmp_path, "--need", "600", epoch=_bkk(3, 0, 0))
    assert proc.returncode == 0, proc.stderr
    assert slept == 0


def test_need_waiting_past_the_budget_is_refused(tmp_path: Path) -> None:
    proc, slept, _lines = _run(
        tmp_path, "--need", "300", epoch=_bkk(8, 12, 55), extra={"DEPLOY_WINDOW_MAX_WAIT_S": "600"}
    )
    assert proc.returncode == 1
    assert slept == 0
    assert "DEPLOY_WINDOW_MAX_WAIT_S" in proc.stdout


@pytest.mark.parametrize("value", ("0", "-1", "abc", "", "7201", "99999"))
def test_need_invalid_exits_3(tmp_path: Path, value: str) -> None:
    proc, slept, _lines = _run(tmp_path, "--need", value, epoch=_bkk(3, 0, 0))
    assert proc.returncode == 3
    assert "invalid --need" in proc.stderr
    assert slept == 0


def test_clock_stepping_back_during_the_wait_keeps_waiting(tmp_path: Path) -> None:
    _need_bash()
    bindir, log = _install(tmp_path)
    # Real clock reads: 08:26:00 (start and first check), then 08:26:30 after a 60s sleep (stepped back
    # 30s), then 08:27:00. Computing now as start + slept would stop at 08:27:00
    # after one sleep while ICT is still 08:26:30.
    clock = tmp_path / "clock"
    clock.write_text(
        f"{_bkk(8, 26, 0)}\n{_bkk(8, 26, 0)}\n{_bkk(8, 26, 30)}\n{_bkk(8, 27, 0)}\n", encoding="utf-8"
    )
    (bindir / "date").write_text(
        "#!/bin/bash\n"
        'n=$(cat "$CLOCK.n" 2>/dev/null || echo 1)\n'
        'sed -n "${n}p" "$CLOCK"\n'
        'echo $((n + 1)) > "$CLOCK.n"\n',
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("DEPLOY_WINDOW_")}
    env.update(PATH=f"{bindir}{os.pathsep}{env.get('PATH', '')}", SLEEP_LOG=str(log), CLOCK=str(clock))
    env["DEPLOY_WINDOW_POLL_S"] = "60"
    bash = shutil.which("bash")
    assert bash is not None
    proc = subprocess.run(
        [bash, str(WINDOW)], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=20, check=False
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _slept(log) == 90


def test_vps_deploy_pins_the_ict_table() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    unset = text.index("for _var in ${!DEPLOY_WINDOW_@}; do")
    assert unset < text.index("cd /opt/jarvise")
    assert 'bash infra/deploy/deploy-window.sh --need "$paper_need_s"' in text


def test_default_max_wait_covers_the_paper_reserve_at_the_morning_boundary(
    tmp_path: Path,
) -> None:
    # vps-deploy.sh reserves 840s; at 07:59:00 ICT the slot starts only after the
    # 08:13-08:21 window and the 08:18-08:26 scan window, so the wait is longer than
    # the old 1500s default and must still fit the 1800s default.
    proc, slept, _lines = _run(tmp_path, "--need", "840", epoch=_bkk(7, 59, 0))
    assert proc.returncode == 0, proc.stdout
    assert 1500 < slept <= 1800, slept
