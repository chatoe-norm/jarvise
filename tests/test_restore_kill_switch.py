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
  if [[ "$1" == "ps" ]]; then
    svc="${@: -1}"
    if [[ -f "$state/running_$svc" ]]; then echo "cid_$svc"; fi
    exit 0
  fi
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
if [[ "$1" == "inspect" ]]; then
  id="${@: -1}"
  svc="${id#cid_}"
  if [[ -f "$state/inspect_fail_$svc" ]]; then exit 1; fi
  if [[ -f "$state/live_$svc" ]]; then cat "$state/live_$svc"; printf '\\n'; fi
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
    for tool in ("bash", "sha256sum", "gunzip", "python3", "tar"):
        if shutil.which(tool) is None:
            pytest.skip(f"needs {tool}")
    if sys.platform == "win32":
        pytest.skip("POSIX shell")


def _tar_bytes(tmp_path: Path, name: str) -> bytes:
    src = tmp_path / f"payload-{name}"
    src.mkdir()
    (src / "note.txt").write_text("ok", encoding="utf-8")
    out = tmp_path / f"{name}-payload.tgz"
    subprocess.run(["tar", "czf", str(out), "-C", str(src), "note.txt"], check=True)
    return out.read_bytes()


def _seal(backup: Path, *names: str) -> None:
    with (backup / "SHA256SUMS").open("w", encoding="utf-8") as sums:
        subprocess.run(["sha256sum", *names], cwd=backup, check=True, stdout=sums)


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
    (backup / "qdrant.tgz").write_bytes(_tar_bytes(tmp_path, "qdrant"))
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz")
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
        ("true # comment", "\n"),
        ('"true"  # c', "\n"),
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


@pytest.mark.parametrize("live", ["false", "0", "", "off", "false # live later", "true#comment"])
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
    assert "after every other requested component" in text
    assert "writers stay stopped" in text.lower()


def test_sqlite_only_manifest_refuses_redis_before_wipe(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (backup / "redis.tgz").unlink()
    _seal(backup, "jarvise.db.gz")
    out = _run(backup, env, "--redis")
    assert out.returncode == 2
    assert "missing archive redis.tgz" in out.stderr
    assert not _calls(env)
    out_all = _run(backup, env, "--all")
    assert out_all.returncode == 2
    assert "redis.tgz" in out_all.stderr
    assert not _calls(env)


def test_unlisted_redis_archive_refuses_before_wipe(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    _seal(backup, "jarvise.db.gz")
    out = _run(backup, env, "--redis")
    assert out.returncode == 2
    assert "redis.tgz is not listed in SHA256SUMS" in out.stderr
    assert not _calls(env)


def test_bad_checksum_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (backup / "jarvise.db.gz").write_bytes(b"not-the-checksummed-bytes")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2
    assert "checksum verification failed" in out.stderr
    assert not _calls(env)


def test_verify_only_bad_checksum_does_not_stop_anything(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (backup / "jarvise.db.gz").write_bytes(b"not-the-checksummed-bytes")
    out = _run(backup, env, "--verify")
    assert out.returncode == 1
    assert not _calls(env)


def test_writers_start_only_after_every_requested_restore(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    stage = tmp_path / "stage"
    note = stage / "data" / "openclaw" / "note.txt"
    note.parent.mkdir(parents=True)
    note.write_text("ok", encoding="utf-8")
    subprocess.run(
        ["tar", "czf", str(backup / "openclaw.tgz"), "-C", str(stage), "data/openclaw/note.txt"],
        check=True,
    )
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "openclaw.tgz")
    out = _run(backup, env, "--sqlite", "--redis", "--qdrant", "--openclaw")
    assert out.returncode == 0, out.stderr
    calls = _calls(env)
    order = [
        "stop jobs web n8n",
        "install ",
        "stop redis",
        "redis.tgz",
        "start redis",
        "stop qdrant",
        "qdrant.tgz",
        "start qdrant",
        "stop openclaw",
        "start openclaw",
        "redis-cli SET jarvise:kill_switch 1",
        "start jobs web n8n",
    ]
    indexes = [_index(calls, needle) for needle in order]
    assert indexes == sorted(indexes)
    assert (root / "data" / "openclaw" / "note.txt").read_text(encoding="utf-8") == "ok"
    assert (Path(env["FAKE_STATE"]) / "key_jarvise_kill_switch").read_text(encoding="utf-8") == "1"


def test_later_openclaw_failure_leaves_writers_stopped(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (backup / "openclaw.tgz").write_bytes(gzip.compress(b"not a tar"))
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "openclaw.tgz")
    out = _run(backup, env, "--sqlite", "--openclaw")
    assert out.returncode != 0
    calls = _calls(env)
    assert any("stop jobs web n8n" in c for c in calls)
    assert any("install " in c for c in calls)
    assert not any("start jobs web n8n" in c for c in calls)
    assert not any("SET jarvise:kill_switch" in c for c in calls)


def test_running_writer_live_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live="false")
    state = Path(env["FAKE_STATE"])
    (state / "running_jobs").write_text("", encoding="utf-8")
    (state / "live_jobs").write_text("true", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2, out.stderr
    assert "running jobs" in out.stderr
    calls = _calls(env)
    assert not any("stop jobs" in c or "install " in c for c in calls)


def test_running_writer_unreadable_flag_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live="false")
    state = Path(env["FAKE_STATE"])
    (state / "running_jobs").write_text("", encoding="utf-8")
    (state / "inspect_fail_jobs").write_text("", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2, out.stderr
    assert "could not read JARVISE_LIVE_TRADING" in out.stderr
    calls = _calls(env)
    assert not any("stop jobs" in c or "install " in c for c in calls)


def test_stopped_writer_live_value_does_not_block_restore(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live="false")
    (Path(env["FAKE_STATE"]) / "live_jobs").write_text("true", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 0, out.stderr
