"""Astra A04: a restore engages the kill switch before any writer starts again."""

from __future__ import annotations

import gzip
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "infra" / "backup" / "restore.sh"
DR = ROOT / "docs" / "ops" / "disaster-recovery.md"

FAKE_DOCKER = """\
#!/bin/bash
# Test double for docker. Logs every call; emulates redis-cli against a state dir.
set -uo pipefail
log="${FAKE_LOG:?}"; state="${FAKE_STATE:?}"
printf 'docker %s\\n' "$*" >> "$log"
if [[ "$1" == "volume" ]]; then
  for a in "$@"; do
    case "$a" in *volume=jarvise_redis) echo jarvise_redis;; *volume=jarvise_qdrant) echo jarvise_qdrant;; esac
  done
  exit 0
fi
if [[ "$1" == "compose" ]]; then
  shift
  while [[ "$1" == "-f" ]]; do shift 2; done
  # Stopping redis loses its keys (the restored volume replaces them), so an engage
  # that ran before the Redis restore would not survive.
  if [[ "$1" == "stop" && " $* " == *" redis "* ]]; then rm -f "$state"/key_*; exit 0; fi
  if [[ "$1" == "exec" ]]; then
    [[ -f "$state/redis_down" ]] && exit 1
    shift 3  # exec -T redis
    [[ "$1" == "redis-cli" ]] || exit 9
    shift
    case "$1" in
      PING) echo PONG ;;
      SET) [[ -f "$state/set_fails" ]] && exit 1; printf '%s' "$3" > "$state/key_$(printf '%s' "$2" | tr ':' '_')"; echo OK ;;
      GET) [[ -f "$state/get_wrong" ]] && { echo 0; exit 0; }; f="$state/key_$(printf '%s' "$2" | tr ':' '_')"; [[ -f "$f" ]] && cat "$f"; echo ;;
    esac
    exit 0
  fi
  exit 0
fi
exit 0
"""

FAKE_INSTALL = """\
#!/bin/bash
# Test double for install: log the arguments, then copy SRC to DST.
printf 'install %s\\n' "$*" >> "${FAKE_LOG:?}"
src="${@: -2:1}"; dst="${@: -1}"
cp "$src" "$dst"
"""


def _need_tools() -> None:
    for tool in ("bash", "sha256sum", "gunzip", "python3"):
        if shutil.which(tool) is None:
            pytest.skip(f"needs {tool}")
    if sys.platform == "win32":
        pytest.skip("POSIX shell")


def _setup(tmp_path: Path, *, live: str = "false", eol: str = "\n") -> tuple[Path, Path, dict[str, str]]:
    root = tmp_path / "jarvise"
    (root / "data" / "analytics").mkdir(parents=True)
    lines = ["JARVISE_UID=4242", "JARVISE_GID=4343", f"JARVISE_LIVE_TRADING={live}"]
    (root / ".env").write_bytes(eol.join([*lines, ""]).encode())
    backup = tmp_path / "backups" / "2026-12-08"
    backup.mkdir(parents=True)
    db = tmp_path / "src.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
    (backup / "jarvise.db.gz").write_bytes(gzip.compress(db.read_bytes()))
    (backup / "redis.tgz").write_bytes(b"x")
    subprocess.run("sha256sum jarvise.db.gz redis.tgz > SHA256SUMS", shell=True, cwd=backup, check=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", FAKE_DOCKER), ("install", FAKE_INSTALL)):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "JARVISE_ROOT": str(root),
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "FAKE_STATE": str(state),
        "HOME": str(tmp_path),
    }
    return root, backup, env


def _run(backup: Path, env: dict[str, str], *flags: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(RESTORE), "--from", str(backup), *flags],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _calls(env: dict[str, str]) -> list[str]:
    path = Path(env["FAKE_LOG"])
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _index(calls: list[str], needle: str) -> int:
    for i, call in enumerate(calls):
        if needle in call:
            return i
    raise AssertionError(f"{needle!r} not in {calls}")


def test_sqlite_restore_engages_before_writers_start(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 0, out.stderr
    calls = _calls(env)
    stop = _index(calls, "stop jobs web n8n")
    install = _index(calls, "install ")
    engage = _index(calls, "redis-cli SET jarvise:kill_switch 1")
    start = _index(calls, "start jobs web n8n")
    assert stop < install < engage < start
    assert "-o 4242 -g 4343 -m 0644" in calls[install]
    state = Path(env["FAKE_STATE"])
    assert (state / "key_jarvise_kill_switch").read_text(encoding="utf-8") == "1"
    assert "restore from 2026-12-08" in (state / "key_jarvise_kill_switch_reason").read_text(encoding="utf-8")
    assert (root / "data" / "analytics" / "jarvise.db").exists()
    assert "ENGAGED" in out.stdout


def test_redis_restore_engages_after_the_volume_returns(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    out = _run(backup, env, "--sqlite", "--redis")
    assert out.returncode == 0, out.stderr
    calls = _calls(env)
    redis_start = _index(calls, "start redis")
    engage = _index(calls, "redis-cli SET jarvise:kill_switch 1")
    writers = _index(calls, "start jobs web n8n")
    assert _index(calls, "stop jobs web n8n") < _index(calls, "stop redis") < redis_start < engage < writers
    # Outcome, not just order: the fake drops keys on `stop redis`, so the switch is set afterwards.
    assert (Path(env["FAKE_STATE"]) / "key_jarvise_kill_switch").read_text(encoding="utf-8") == "1"


def test_engage_failure_keeps_writers_stopped(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (Path(env["FAKE_STATE"]) / "set_fails").write_text("", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 3
    assert "stay stopped" in out.stderr
    calls = _calls(env)
    assert any("stop jobs web n8n" in c for c in calls)
    assert not any("start jobs web n8n" in c for c in calls)


@pytest.mark.parametrize(
    ("live", "eol"),
    [
        ("TRUE", "\n"),
        ("1", "\n"),
        ("yes", "\n"),
        ("on", "\n"),
        ('"true"', "\n"),
        ("'1'", "\n"),
        ("true", "\r\n"),
        (" true ", "\n"),
    ],
)
def test_live_trading_on_refuses_before_touching_anything(tmp_path: Path, live: str, eol: str) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live=live, eol=eol)
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2
    assert "JARVISE_LIVE_TRADING=true" in out.stderr
    calls = _calls(env)
    assert not any(" stop " in f" {c} " or "install" in c or "redis-cli" in c for c in calls)


@pytest.mark.parametrize("live", ["false", "0", "", "off"])
def test_live_trading_off_values_proceed(tmp_path: Path, live: str) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live=live, eol="\r\n")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 0, out.stderr


def test_qdrant_only_restore_is_allowed_with_live_on(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live="true")
    out = _run(backup, env, "--qdrant")
    assert out.returncode == 0, out.stderr
    assert not any("redis-cli" in c or "jobs web n8n" in c for c in _calls(env))


def test_redis_never_answering_keeps_writers_stopped(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (Path(env["FAKE_STATE"]) / "redis_down").write_text("", encoding="utf-8")
    # Stub sleep so the 30 PING retries do not take 30 s.
    script = 'sleep() { :; }; export -f sleep; exec bash "$0" "$@"'
    out = subprocess.run(
        ["bash", "-c", script, str(RESTORE), "--from", str(backup), "--sqlite"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 3
    assert not any("start jobs web n8n" in c for c in _calls(env))


def test_readback_mismatch_keeps_writers_stopped(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (Path(env["FAKE_STATE"]) / "get_wrong").write_text("", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 3
    assert not any("start jobs web n8n" in c for c in _calls(env))


def test_verify_only_and_qdrant_only_do_not_touch_the_switch(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    assert _run(backup, env, "--verify").returncode == 0
    assert not any("redis-cli" in c for c in _calls(env))
    out = _run(backup, env, "--qdrant")
    assert out.returncode == 0, out.stderr
    calls = _calls(env)
    assert not any("redis-cli" in c or "jobs web n8n" in c for c in calls)


def test_non_numeric_uid_is_refused_before_anything_stops(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    (root / ".env").write_text("JARVISE_UID=x\n", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2
    calls = _calls(env)
    assert not any("install" in c or "stop" in c or "redis-cli" in c for c in calls)


def test_dr_doc_matches_the_script() -> None:
    text = DR.read_text(encoding="utf-8")
    assert "restored from Redis" not in text
    assert "engages the kill switch" in text
    assert "JARVISE_LIVE_TRADING=true" in text
    assert "--qdrant" in text
