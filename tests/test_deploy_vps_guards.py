"""vps-deploy.sh guards: host lock, live flags off, checked writer stop."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
FLAGS = (
    "JARVISE_LIVE_TRADING",
    "JARVISE_QUICK_EXECUTE",
    "JARVISE_ASSIST_EXECUTE",
    "JARVISE_ASSIST_REDUCE",
    "JARVISE_ASSIST_CANCEL_OWNER",
)


def _block(name: str) -> str:
    text = DEPLOY.read_text(encoding="utf-8")
    match = re.search(rf"# >>> {name}\n(.*?)# <<< {name}\n", text, re.S)
    assert match is not None, name
    return match.group(1)


def _bash() -> str:
    bash = shutil.which("bash")
    if sys.platform == "win32" or bash is None:
        pytest.skip("POSIX bash")
    return bash


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in FLAGS}


def _live(
    tmp_path: Path, dotenv: str, extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    (tmp_path / ".env").write_text(dotenv, encoding="utf-8")
    env = _clean_env()
    env.update(extra or {})
    script = "set -euo pipefail\n" + _block("live-flags") + "\nlive_flags_on .env\n"
    return subprocess.run(
        [_bash(), "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize(
    ("dotenv", "extra", "names"),
    (
        ("JARVISE_LIVE_TRADING=false\nJARVISE_ASSIST_EXECUTE=off\n", {}, []),
        ("", {}, []),
        ("JARVISE_ASSIST_EXECUTE=testnet\nJARVISE_QUICK_EXECUTE=off\n", {}, []),
        ("JARVISE_LIVE_TRADING=true\n", {}, ["JARVISE_LIVE_TRADING"]),
        ("JARVISE_LIVE_TRADING=1\n", {}, ["JARVISE_LIVE_TRADING"]),
        ("JARVISE_LIVE_TRADING= 'Yes'\r\n", {}, ["JARVISE_LIVE_TRADING"]),
        ("export JARVISE_LIVE_TRADING=on\n", {}, ["JARVISE_LIVE_TRADING"]),
        ("JARVISE_LIVE_TRADING=false\nJARVISE_LIVE_TRADING=true\n", {}, ["JARVISE_LIVE_TRADING"]),
        ("JARVISE_LIVE_TRADING=false\n", {"JARVISE_LIVE_TRADING": "true"}, ["JARVISE_LIVE_TRADING"]),
        ("JARVISE_LIVE_TRADING=true\n", {"JARVISE_LIVE_TRADING": "false"}, []),
        ("JARVISE_ASSIST_EXECUTE=live\n", {}, ["JARVISE_ASSIST_EXECUTE"]),
        (
            "JARVISE_QUICK_EXECUTE=on\nJARVISE_ASSIST_REDUCE=on\nJARVISE_ASSIST_CANCEL_OWNER=on\n",
            {},
            ["JARVISE_QUICK_EXECUTE", "JARVISE_ASSIST_REDUCE", "JARVISE_ASSIST_CANCEL_OWNER"],
        ),
    ),
)
def test_live_flags_resolve_like_compose(
    tmp_path: Path, dotenv: str, extra: dict[str, str], names: list[str]
) -> None:
    proc = _live(tmp_path, dotenv, extra)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == names
    # Names only: every output line is a flag name, and nothing goes to stderr.
    assert all(line in FLAGS for line in proc.stdout.splitlines())
    assert proc.stderr == ""


def test_live_flags_abort_before_any_build_or_container_change() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    check = text.index('live_on="$(live_flags_on .env')
    assert 'die "live trading flags must be off for this deploy' in text
    assert check < text.index("git fetch origin main")
    assert check < text.index('"${COMPOSE[@]}" build')
    assert "WARNING: JARVISE_LIVE_TRADING=true" not in text


FAKE = r"""#!/bin/bash
state="${FAKE_STATE:?}"
printf '%s\n' "$*" >> "$state/log"
args=" $* "
svc="${@: -1}"
case "$args" in
  *" ps -q --status running "*)
    if [[ -f "$state/ps-fails" ]]; then exit 1; fi
    if [[ -f "$state/up-$svc" ]]; then echo "id-$svc"; fi
    exit 0 ;;
  *" stop "*)
    shift 2
    rc=0
    for s in "$@"; do
      if [[ -f "$state/stuck-$s" ]]; then rc=1; else rm -f "$state/up-$s"; fi
    done
    exit "$rc" ;;
  *" start "*)
    touch "$state/up-$svc"
    exit 0 ;;
esac
exit 97
"""


def _stop(
    tmp_path: Path, up: list[str], stuck: list[str] | None = None, ps_fails: bool = False
) -> tuple[subprocess.CompletedProcess[str], Path]:
    state = tmp_path / "state"
    state.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text(FAKE, encoding="utf-8")
    (bindir / "docker").chmod(0o755)
    for svc in up:
        (state / f"up-{svc}").touch()
    for svc in stuck or []:
        (state / f"stuck-{svc}").touch()
    if ps_fails:
        (state / "ps-fails").touch()
    env = _clean_env()
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_STATE"] = str(state)
    script = "set -euo pipefail\nCOMPOSE=(docker compose)\n" + _block("stop-writers") + "\nstop_writers\n"
    proc = subprocess.run(
        [_bash(), "-c", script], env=env, capture_output=True, text=True, timeout=10, check=False
    )
    return proc, state


def test_stop_writers_stops_running_ones(tmp_path: Path) -> None:
    proc, state = _stop(tmp_path, ["jobs", "web"])
    assert proc.returncode == 0, proc.stderr
    assert not (state / "up-jobs").exists()
    assert not (state / "up-web").exists()


def test_partial_stop_restarts_the_stopped_writer_and_fails(tmp_path: Path) -> None:
    proc, state = _stop(tmp_path, ["jobs", "web"], stuck=["web"])
    assert proc.returncode == 1
    assert "writers still running after stop: web" in proc.stderr
    assert (state / "up-jobs").exists()
    assert "compose start jobs" in (state / "log").read_text(encoding="utf-8")


def test_unreadable_writer_state_fails_closed(tmp_path: Path) -> None:
    proc, state = _stop(tmp_path, ["jobs"], ps_fails=True)
    assert proc.returncode == 1
    assert "compose stop" not in (state / "log").read_text(encoding="utf-8")


def test_stop_is_checked_before_ownership_changes() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "stop jobs web >/dev/null 2>&1 || true" not in text
    assert text.index("stop_writers || exit 1") < text.index(
        "find data -mindepth 1 -maxdepth 1 ! -name hermes -exec chown"
    )


def test_host_lock_is_taken_before_fetch_and_blocks_a_second_deploy(tmp_path: Path) -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert text.index("acquire_deploy_lock /var/lock/jarvise-deploy.lock") < text.index(
        "git fetch origin main"
    )
    if shutil.which("flock") is None:
        pytest.skip("flock(1) not installed")
    lock = tmp_path / "deploy.lock"
    script = (
        "set -euo pipefail\n"
        + _block("deploy-lock")
        + f"\nacquire_deploy_lock '{lock}' 0\n"
        + f"if ( acquire_deploy_lock '{lock}' 0 ); then echo second-got-it; else echo second-refused; fi\n"
    )
    proc = subprocess.run([_bash(), "-c", script], capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "second-refused" in proc.stdout
    assert "another deploy holds" in proc.stderr
