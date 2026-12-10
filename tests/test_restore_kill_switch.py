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
  if [[ "$1" == "-p" || "$1" == "--project-name" ]]; then shift 2; fi
  if [[ "$1" == "--profile" ]]; then shift 2; fi
  if [[ "$1" == "ps" ]]; then
    if [[ -f "$state/ps_fail" ]]; then exit 1; fi
    svc="${@: -1}"
    if [[ "$svc" == "hermes-ingest" && -f "$state/ps_fail_hermes_ingest" ]]; then
      echo "Cannot connect to the Docker daemon" >&2
      exit 1
    fi
    if [[ -f "$state/ps_$svc" ]]; then cat "$state/ps_$svc"; exit 0; fi
    all=0
    for a in "$@"; do
      [[ "$a" == "-a" || "$a" == "--all" ]] && all=1
    done
    if [[ -f "$state/running_$svc" ]]; then echo "cid_$svc"; exit 0; fi
    # compose ps without -a lists running containers only.
    if [[ "$all" -eq 1 && -f "$state/stopped_$svc" ]]; then echo "cid_$svc"; exit 0; fi
    exit 0
  fi
  # Stopping redis loses its keys (the restored volume replaces them), so an engage
  # that ran before the Redis restore would not survive.
  if [[ "$1" == "stop" && " $* " == *" redis "* ]]; then rm -f "$state"/key_*; exit 0; fi
  if [[ "$1" == "stop" && " $* " == *" hermes-ingest "* ]]; then
    if [[ -f "$state/hermes_ingest_absent" ]]; then
      echo "no such service: hermes-ingest" >&2
      exit 1
    fi
    if [[ -f "$state/stop_fail_hermes_ingest" ]]; then
      echo "Cannot connect to the Docker daemon" >&2
      exit 1
    fi
    exit 0
  fi
  if [[ "$1" == "exec" ]]; then
    # Record stdin so a test can prove redis-cli was not given the script's stdin.
    cat >> "$state/redis_stdin" || true
    [[ -f "$state/redis_down" ]] && exit 1
    shift 3  # exec -T redis
    [[ "$1" == "redis-cli" ]] || exit 9
    shift
    case "$1" in
      PING)
        if [[ -f "$state/redis_hang" ]]; then python3 -c 'import time; time.sleep(30)'; fi
        if [[ -f "$state/ping_fail" ]]; then echo PONG; exit 1; fi
        echo PONG
        ;;
      SET)
        if [[ -f "$state/set_bad_reply" ]]; then echo ERR; exit 0; fi
        [[ -f "$state/set_fails" ]] && exit 1
        printf '%s' "$3" > "$state/key_$(printf '%s' "$2" | tr ':' '_')"
        echo OK
        ;;
      GET)
        if [[ -f "$state/get_fail_status" ]]; then echo 1; exit 1; fi
        [[ -f "$state/get_wrong" ]] && { echo 0; exit 0; }
        f="$state/key_$(printf '%s' "$2" | tr ':' '_')"
        [[ -f "$f" ]] && cat "$f"
        echo
        ;;
    esac
    exit 0
  fi
  exit 0
fi
if [[ "$1" == "run" ]]; then
  [[ -f "$state/run_fails" ]] && exit 1
  exit 0
fi
if [[ "$1" == "ps" ]]; then
  # hermes-ingest confirmation: both compose labels, -a so one-offs are included.
  # A name filter is refused. Another project's label does not match.
  if [[ -f "$state/lookup_fail_hermes" || -f "$state/ps_fail_hermes_ingest" ]]; then
    echo "Cannot connect to the Docker daemon" >&2
    exit 1
  fi
  joined=" $* "
  if [[ "$joined" == *" name="* || "$joined" == *" --filter name"* || "$joined" == *"--filter=name"* ]]; then
    echo "name filter refused" >&2
    exit 1
  fi
  if [[ "$joined" != *" -a "* && "$joined" != *" -a" ]]; then
    echo "lookup must list stopped containers" >&2
    exit 1
  fi
  if [[ "$joined" != *"label=com.docker.compose.project=jarvise"* \
    || "$joined" != *"label=com.docker.compose.service=hermes-ingest"* ]]; then
    echo "lookup requires the jarvise project label and the hermes-ingest service label" >&2
    exit 1
  fi
  if [[ -f "$state/ps_hermes_ids" ]]; then
    cat "$state/ps_hermes_ids"
    exit 0
  fi
  if [[ -f "$state/ps_hermes-ingest" ]]; then
    cat "$state/ps_hermes-ingest"
    exit 0
  fi
  exit 0
fi
if [[ "$1" == "inspect" ]]; then
  id="${@: -1}"
  svc="${id#cid_}"
  if [[ "$*" == *".State.Running"* ]]; then
    if [[ -f "$state/inspect_fail_$svc" ]]; then exit 1; fi
    if [[ -f "$state/running_state_$svc" ]]; then
      cat "$state/running_state_$svc"
      printf '\\n'
      exit 0
    fi
    echo "missing running state" >&2
    exit 1
  fi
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
    for tool in ("bash", "sha256sum", "gunzip", "python3", "tar", "timeout"):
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
    (backup / "redis.tgz").write_bytes(_tar_bytes(tmp_path, "redis"))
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
    return _run_with_stdin(backup, env, None, *flags)


def _run_with_stdin(
    backup: Path, env: dict[str, str], stdin: str | None, *flags: str
) -> subprocess.CompletedProcess[str]:
    # None closes stdin. A string is a pipe with that payload, then EOF.
    if stdin is None:
        return subprocess.run(
            ["bash", str(RESTORE), "--from", str(backup), *flags],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
    return subprocess.run(
        ["bash", str(RESTORE), "--from", str(backup), *flags],
        env=env,
        input=stdin,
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


def _hermes_lookup(calls: list[str]) -> str:
    """The confirmation lookup: both compose labels, no name glob."""
    line = calls[_index(calls, "label=com.docker.compose.project=jarvise")]
    assert "label=com.docker.compose.service=hermes-ingest" in line
    assert " ps " in line
    assert "-a" in line
    assert "name=" not in line
    assert "*" not in line
    return line


def _bind_scratch(tmp_path: Path, env: dict[str, str]) -> Path:
    scratch = tmp_path / "restore-tmp"
    scratch.mkdir()
    env["TMPDIR"] = str(scratch)
    return scratch


def _assert_archive_refused(tmp_path: Path, payload: bytes, name: str, *flags: str) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    scratch = _bind_scratch(tmp_path, env)
    (backup / name).write_bytes(payload)
    seal = ["jarvise.db.gz", "redis.tgz", "qdrant.tgz"]
    if name not in seal:
        seal.append(name)
    _seal(backup, *seal)
    out = _run(backup, env, *flags)
    assert out.returncode == 2, out.stderr
    assert f"{name} is not a valid tar archive" in out.stderr
    assert not any("stop" in c or "install " in c for c in _calls(env))
    assert list(scratch.iterdir()) == []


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
        stdin=subprocess.DEVNULL,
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
    assert "stopped or absent is skipped" not in text
    assert "A service with no container is skipped" in text
    assert "only when the restore includes SQLite" in text
    assert "can omit that archive" in text
    assert "redis.tgz extra.bak" in text
    assert "restore aborted after the writers were stopped" in text
    assert "exits 0 and prints `OK`" in text
    assert "hermes-ingest could not be confirmed stopped" in text
    assert "best-effort stops `hermes-ingest`" not in text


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
    note = stage / "data" / "hermes" / "digests" / "note.txt"
    note.parent.mkdir(parents=True)
    note.write_text("ok", encoding="utf-8")
    subprocess.run(
        ["tar", "czf", str(backup / "hermes-digests.tgz"), "-C", str(stage), "data/hermes/digests/note.txt"],
        check=True,
    )
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    out = _run(backup, env, "--sqlite", "--redis", "--qdrant", "--hermes-digests")
    assert out.returncode == 0, out.stderr
    calls = _calls(env)
    order = [
        "stop jobs web n8n",
        "stop hermes-ingest",
        "install ",
        "stop redis",
        "redis.tgz",
        "start redis",
        "stop qdrant",
        "qdrant.tgz",
        "start qdrant",
        "redis-cli SET jarvise:kill_switch 1",
        "start jobs web n8n",
    ]
    indexes = [_index(calls, needle) for needle in order]
    assert indexes == sorted(indexes)
    assert not any("start hermes-ingest" in call for call in calls)
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr
    assert not any("openclaw" in call for call in calls)
    assert (root / "data" / "hermes" / "digests" / "note.txt").read_text(encoding="utf-8") == "ok"
    assert (Path(env["FAKE_STATE"]) / "key_jarvise_kill_switch").read_text(encoding="utf-8") == "1"


def test_corrupt_hermes_archive_refuses_before_stop(tmp_path: Path) -> None:
    _assert_archive_refused(
        tmp_path, gzip.compress(b"not a tar"), "hermes-digests.tgz", "--sqlite", "--hermes-digests"
    )


@pytest.mark.parametrize(
    ("flags", "name"),
    [
        (("--redis",), "redis.tgz"),
        (("--qdrant",), "qdrant.tgz"),
    ],
)
def test_gzip_junk_archive_refuses_before_stop(tmp_path: Path, flags: tuple[str, ...], name: str) -> None:
    _assert_archive_refused(tmp_path, gzip.compress(b"not a tar"), name, *flags)


@pytest.mark.parametrize(
    ("flags", "name"),
    [
        (("--redis",), "redis.tgz"),
        (("--qdrant",), "qdrant.tgz"),
        (("--sqlite", "--hermes-digests"), "hermes-digests.tgz"),
    ],
)
def test_truncated_archive_refuses_before_stop(tmp_path: Path, flags: tuple[str, ...], name: str) -> None:
    _need_tools()
    raw = _tar_bytes(tmp_path, "trunc")
    assert len(raw) > 1
    _assert_archive_refused(tmp_path, raw[: len(raw) // 2], name, *flags)


def test_empty_hermes_archive_refuses_before_stop(tmp_path: Path) -> None:
    # backup.sh never writes a zero-member tar. `.` from `tar -C dir .` is a member;
    # GNU tar's empty file list is a valid tar with no members and is refused.
    _need_tools()
    empty = tmp_path / "empty.tgz"
    subprocess.run(["tar", "czf", str(empty), "-T", os.devnull], check=True)
    listed = subprocess.run(["tar", "tzf", str(empty)], check=True, capture_output=True)
    assert listed.stdout == b""
    _assert_archive_refused(
        tmp_path, empty.read_bytes(), "hermes-digests.tgz", "--sqlite", "--hermes-digests"
    )


def test_valid_hermes_archive_restores_without_starting_a_container(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    scratch = _bind_scratch(tmp_path, env)
    stage = tmp_path / "stage"
    note = stage / "data" / "hermes" / "digests" / "note.txt"
    note.parent.mkdir(parents=True)
    note.write_text("kept", encoding="utf-8")
    subprocess.run(
        ["tar", "czf", str(backup / "hermes-digests.tgz"), "-C", str(stage), "data/hermes/digests/note.txt"],
        check=True,
    )
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 0, out.stderr
    assert "not a valid tar archive" not in out.stderr
    assert (root / "data" / "hermes" / "digests" / "note.txt").read_text(encoding="utf-8") == "kept"
    calls = _calls(env)
    assert any("stop hermes-ingest" in call for call in calls)
    assert not any("start " in call for call in calls)
    assert not any(needle in call for call in calls for needle in ("stop jobs", "stop redis", "stop qdrant"))
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr
    assert "start hermes-ingest" in out.stderr
    assert list(scratch.iterdir()) == []


def test_all_does_not_require_openclaw_tgz(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    stage = tmp_path / "stage"
    note = stage / "data" / "hermes" / "adapter" / "state.json"
    note.parent.mkdir(parents=True)
    note.write_text("{}", encoding="utf-8")
    subprocess.run(
        [
            "tar",
            "czf",
            str(backup / "hermes-digests.tgz"),
            "-C",
            str(stage),
            "data/hermes/adapter/state.json",
        ],
        check=True,
    )
    assert not (backup / "openclaw.tgz").exists()
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    out = _run(backup, env, "--all")
    assert out.returncode == 0, out.stderr
    assert (root / "data" / "hermes" / "adapter" / "state.json").read_text(encoding="utf-8") == "{}"
    calls = _calls(env)
    assert any("stop hermes-ingest" in call for call in calls)
    assert not any("start hermes-ingest" in call for call in calls)
    assert not any("openclaw" in call for call in calls)
    assert "skipping legacy openclaw files" in out.stdout
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr
    assert (Path(env["FAKE_STATE"]) / "key_jarvise_kill_switch").read_text(encoding="utf-8") == "1"


def test_all_skips_unlisted_hermes_and_openclaw(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    out = _run(backup, env, "--all")
    assert out.returncode == 0, out.stderr
    assert "skipping hermes digests" in out.stdout
    assert "skipping legacy openclaw files" in out.stdout
    assert "skipping tactics" in out.stdout
    calls = _calls(env)
    assert not any("hermes-ingest" in call for call in calls)
    assert "hermes-ingest stays stopped" not in out.stderr
    assert (Path(env["FAKE_STATE"]) / "key_jarvise_kill_switch").read_text(encoding="utf-8") == "1"


def _add_archive(backup: Path, tmp_path: Path, archive: str, rel: str, text: str) -> None:
    stage = tmp_path / f"stage-{archive}"
    target = stage / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    subprocess.run(["tar", "czf", str(backup / archive), "-C", str(stage), rel], check=True)


def _install_tar_logger(env: dict[str, str]) -> None:
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    real = shutil.which("tar")
    assert real is not None
    wrapper = bin_dir / "tar"
    wrapper.write_text(
        f'#!/bin/bash\nprintf \'tar %s\\n\' "$*" >> "${{FAKE_LOG:?}}"\nexec {real} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)


def test_all_requires_listed_hermes_and_openclaw_files(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    _add_archive(backup, tmp_path, "hermes-digests.tgz", "data/hermes/digests/note.txt", "ok")
    _add_archive(backup, tmp_path, "openclaw.tgz", "data/openclaw/note.txt", "legacy")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz", "openclaw.tgz")
    (backup / "hermes-digests.tgz").unlink()
    out = _run(backup, env, "--all")
    assert out.returncode == 2
    assert "missing archive hermes-digests.tgz" in out.stderr
    assert not _calls(env)
    _add_archive(backup, tmp_path, "hermes-digests.tgz", "data/hermes/digests/note.txt", "ok")
    (backup / "openclaw.tgz").unlink()
    out_openclaw = _run(backup, env, "--all")
    assert out_openclaw.returncode == 2
    assert "missing archive openclaw.tgz" in out_openclaw.stderr
    assert not _calls(env)


def test_all_verifies_listed_optional_checksums(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    _add_archive(backup, tmp_path, "hermes-digests.tgz", "data/hermes/digests/note.txt", "ok")
    _add_archive(backup, tmp_path, "tactics.tgz", "data/openclaw/exports/tactics/note.md", "lesson")
    _seal(
        backup,
        "jarvise.db.gz",
        "redis.tgz",
        "qdrant.tgz",
        "hermes-digests.tgz",
        "tactics.tgz",
    )
    (backup / "tactics.tgz").write_bytes(b"not-the-checksummed-bytes")
    out = _run(backup, env, "--all")
    assert out.returncode == 2
    assert "checksum verification failed" in out.stderr
    assert not _calls(env)


def test_explicit_optional_flags_stay_strict(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    for flag, name in (
        ("--hermes-digests", "hermes-digests.tgz"),
        ("--openclaw", "openclaw.tgz"),
        ("--tactics", "tactics.tgz"),
    ):
        out = _run(backup, env, flag)
        assert out.returncode == 2, flag
        assert f"missing archive {name}" in out.stderr
        assert not _calls(env)


def test_all_restores_listed_openclaw_and_tactics_without_containers(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _add_archive(backup, tmp_path, "openclaw.tgz", "data/openclaw/note.txt", "legacy")
    _add_archive(backup, tmp_path, "tactics.tgz", "data/openclaw/exports/tactics/note.md", "lesson")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "openclaw.tgz", "tactics.tgz")
    out = _run(backup, env, "--all")
    assert out.returncode == 0, out.stderr
    assert (root / "data" / "openclaw" / "note.txt").read_text(encoding="utf-8") == "legacy"
    tactics = root / "data" / "openclaw" / "exports" / "tactics" / "note.md"
    assert tactics.read_text(encoding="utf-8") == "lesson"
    assert "skipping hermes digests" in out.stdout
    calls = _calls(env)
    assert any("start jobs web n8n" in call for call in calls)
    assert not any("hermes-ingest" in call or "openclaw" in call for call in calls)


def test_tactics_flag_is_files_only(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _add_archive(backup, tmp_path, "tactics.tgz", "data/openclaw/exports/tactics/note.md", "lesson")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "tactics.tgz")
    out = _run(backup, env, "--tactics")
    assert out.returncode == 0, out.stderr
    found = root / "data" / "openclaw" / "exports" / "tactics" / "note.md"
    assert found.read_text(encoding="utf-8") == "lesson"
    assert _calls(env) == []
    assert "not starting a container" in out.stdout


def test_hermes_ingest_stop_happens_before_live_extract(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _install_tar_logger(env)
    _add_archive(backup, tmp_path, "hermes-digests.tgz", "data/hermes/digests/note.txt", "ok")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 0, out.stderr
    calls = _calls(env)
    stop_at = _index(calls, "stop hermes-ingest")
    live = _index(calls, f"xzf {backup / 'hermes-digests.tgz'} -C {root}")
    assert stop_at < live
    preflight = [
        i
        for i, call in enumerate(calls)
        if call.startswith("tar ") and "hermes-digests.tgz" in call and f"-C {root}" not in call
    ]
    assert preflight and preflight[0] < stop_at
    assert not any("start hermes-ingest" in call for call in calls)
    assert (root / "data" / "hermes" / "digests" / "note.txt").read_text(encoding="utf-8") == "ok"


def test_restore_failure_does_not_start_hermes_ingest(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    _add_archive(backup, tmp_path, "hermes-digests.tgz", "data/hermes/digests/note.txt", "ok")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    (Path(env["FAKE_STATE"]) / "run_fails").write_text("", encoding="utf-8")
    out = _run(backup, env, "--redis", "--hermes-digests")
    assert out.returncode != 0
    calls = _calls(env)
    assert any("stop hermes-ingest" in call for call in calls)
    assert not any("start hermes-ingest" in call for call in calls)
    assert not any("start jobs web n8n" in call for call in calls)
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr
    assert "restore aborted after the writers were stopped" in out.stderr


def test_kill_switch_failure_does_not_start_hermes_ingest(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    _add_archive(backup, tmp_path, "hermes-digests.tgz", "data/hermes/digests/note.txt", "ok")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    (Path(env["FAKE_STATE"]) / "set_fails").write_text("", encoding="utf-8")
    out = _run(backup, env, "--sqlite", "--hermes-digests")
    assert out.returncode == 3, out.stderr
    calls = _calls(env)
    assert any("stop hermes-ingest" in call for call in calls)
    assert not any("start hermes-ingest" in call for call in calls)
    assert not any("start jobs web n8n" in call for call in calls)
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr


def _seed_live_hermes(root: Path) -> None:
    digest = root / "data" / "hermes" / "digests" / "note.txt"
    adapter = root / "data" / "hermes" / "adapter" / "state.json"
    digest.parent.mkdir(parents=True)
    adapter.parent.mkdir(parents=True)
    digest.write_text("live-digest", encoding="utf-8")
    adapter.write_text("live-adapter", encoding="utf-8")


def _add_hermes_pair(backup: Path, tmp_path: Path, digest: str, adapter: str) -> None:
    stage = tmp_path / "stage-hermes-pair"
    note = stage / "data" / "hermes" / "digests" / "note.txt"
    state = stage / "data" / "hermes" / "adapter" / "state.json"
    note.parent.mkdir(parents=True)
    state.parent.mkdir(parents=True)
    note.write_text(digest, encoding="utf-8")
    state.write_text(adapter, encoding="utf-8")
    subprocess.run(
        [
            "tar",
            "czf",
            str(backup / "hermes-digests.tgz"),
            "-C",
            str(stage),
            "data/hermes/digests/note.txt",
            "data/hermes/adapter/state.json",
        ],
        check=True,
    )


def _assert_live_hermes(root: Path, digest: str, adapter: str) -> None:
    assert (root / "data" / "hermes" / "digests" / "note.txt").read_text(encoding="utf-8") == digest
    assert (root / "data" / "hermes" / "adapter" / "state.json").read_text(encoding="utf-8") == adapter


def test_hermes_empty_lookup_after_failed_stop_proceeds(tmp_path: Path) -> None:
    """A failed stop is not absence. An empty successful lookup is."""
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _install_tar_logger(env)
    _seed_live_hermes(root)
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    (Path(env["FAKE_STATE"]) / "stop_fail_hermes_ingest").write_text("", encoding="utf-8")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 0, out.stderr
    _assert_live_hermes(root, "from-backup-digest", "from-backup-adapter")
    calls = _calls(env)
    stop_at = _index(calls, "stop hermes-ingest")
    lookup_at = calls.index(_hermes_lookup(calls))
    live = _index(calls, f"xzf {backup / 'hermes-digests.tgz'} -C {root}")
    assert stop_at < lookup_at < live
    assert "-p jarvise" in calls[stop_at]
    assert not any("start hermes-ingest" in call for call in calls)
    assert "hermes-ingest is absent" in out.stdout
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr


def test_hermes_stop_ok_replaces_files_after_ps_is_empty(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _install_tar_logger(env)
    _seed_live_hermes(root)
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 0, out.stderr
    _assert_live_hermes(root, "from-backup-digest", "from-backup-adapter")
    calls = _calls(env)
    stop_at = _index(calls, "stop hermes-ingest")
    lookup_at = calls.index(_hermes_lookup(calls))
    live = _index(calls, f"xzf {backup / 'hermes-digests.tgz'} -C {root}")
    assert stop_at < lookup_at < live
    assert "-p jarvise" in calls[stop_at]
    assert not any("start hermes-ingest" in call for call in calls)
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr


def test_hermes_absent_service_still_restores(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _seed_live_hermes(root)
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    (Path(env["FAKE_STATE"]) / "hermes_ingest_absent").write_text("", encoding="utf-8")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 0, out.stderr
    _assert_live_hermes(root, "from-backup-digest", "from-backup-adapter")
    calls = _calls(env)
    stop_at = _index(calls, "stop hermes-ingest")
    lookup_at = calls.index(_hermes_lookup(calls))
    assert stop_at < lookup_at
    assert not any("start hermes-ingest" in call for call in calls)
    assert "hermes-ingest is absent" in out.stdout
    assert "hermes-ingest could not be confirmed stopped" not in out.stderr
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr


def test_hermes_docker_error_after_stop_aborts_without_replacing_files(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _install_tar_logger(env)
    _seed_live_hermes(root)
    db = root / "data" / "analytics" / "jarvise.db"
    db.write_bytes(b"live-sqlite-bytes")
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    (Path(env["FAKE_STATE"]) / "ps_fail_hermes_ingest").write_text("", encoding="utf-8")
    out = _run(backup, env, "--sqlite", "--hermes-digests")
    assert out.returncode == 2, out.stderr
    _assert_live_hermes(root, "live-digest", "live-adapter")
    assert db.read_bytes() == b"live-sqlite-bytes"
    calls = _calls(env)
    stop_at = _index(calls, "stop hermes-ingest")
    lookup_at = calls.index(_hermes_lookup(calls))
    assert stop_at < lookup_at
    assert not any("start " in call for call in calls)
    assert not any(f"-C {root}" in call for call in calls)
    assert "hermes-ingest could not be confirmed stopped" in out.stderr
    assert "restore aborted after the writers were stopped" in out.stderr
    assert not (Path(env["FAKE_STATE"]) / "key_jarvise_kill_switch").exists()


def test_hermes_inspect_not_running_allows_restore(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _seed_live_hermes(root)
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    state = Path(env["FAKE_STATE"])
    (state / "ps_hermes-ingest").write_text("cid_hermes-ingest\n", encoding="utf-8")
    (state / "running_state_hermes-ingest").write_text("false", encoding="utf-8")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 0, out.stderr
    _assert_live_hermes(root, "from-backup-digest", "from-backup-adapter")
    calls = _calls(env)
    assert any("State.Running" in call for call in calls)
    assert not any("start hermes-ingest" in call for call in calls)


def test_hermes_still_running_aborts_without_replacing_files(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _install_tar_logger(env)
    _seed_live_hermes(root)
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    state = Path(env["FAKE_STATE"])
    (state / "ps_hermes-ingest").write_text("cid_hermes-ingest\n", encoding="utf-8")
    (state / "running_state_hermes-ingest").write_text("true", encoding="utf-8")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 2, out.stderr
    _assert_live_hermes(root, "live-digest", "live-adapter")
    calls = _calls(env)
    assert not any(f"-C {root}" in call for call in calls)
    assert "hermes-ingest could not be confirmed stopped" in out.stderr
    assert "stop or remove container cid_hermes-ingest" in out.stderr
    assert not any("start hermes-ingest" in call for call in calls)
    assert not any(call.startswith("docker stop") for call in calls)


def test_hermes_one_off_running_aborts_without_replacing_files(tmp_path: Path) -> None:
    """A stopped service container plus a running one-off still aborts. No extra stop."""
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _seed_live_hermes(root)
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    state = Path(env["FAKE_STATE"])
    (state / "hermes_ingest_absent").write_text("", encoding="utf-8")
    (state / "ps_hermes_ids").write_text("cid_service\ncid_oneoff\n", encoding="utf-8")
    (state / "running_state_service").write_text("false", encoding="utf-8")
    (state / "running_state_oneoff").write_text("true", encoding="utf-8")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 2, out.stderr
    _assert_live_hermes(root, "live-digest", "live-adapter")
    calls = _calls(env)
    _hermes_lookup(calls)
    assert "stop or remove container cid_oneoff" in out.stderr
    assert "hermes-ingest is absent" not in out.stdout
    assert not any("start hermes-ingest" in call for call in calls)
    assert not any(call.startswith("docker stop") or " stop cid_" in call for call in calls)
    inspected = [call for call in calls if "State.Running" in call]
    assert any("cid_service" in call for call in inspected)
    assert any("cid_oneoff" in call for call in inspected)


def test_hermes_all_label_matches_stopped_proceeds(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _seed_live_hermes(root)
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    state = Path(env["FAKE_STATE"])
    (state / "ps_hermes_ids").write_text("cid_service\ncid_oneoff\n", encoding="utf-8")
    (state / "running_state_service").write_text("false", encoding="utf-8")
    (state / "running_state_oneoff").write_text("false", encoding="utf-8")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 0, out.stderr
    _assert_live_hermes(root, "from-backup-digest", "from-backup-adapter")
    calls = _calls(env)
    _hermes_lookup(calls)
    inspected = [call for call in calls if "State.Running" in call]
    assert any("cid_service" in call for call in inspected)
    assert any("cid_oneoff" in call for call in inspected)
    assert not any("start hermes-ingest" in call for call in calls)
    assert "hermes-ingest is absent" not in out.stdout
    assert "hermes-ingest stays stopped; start it by name after review:" in out.stderr


def test_hermes_inspect_error_aborts_without_replacing_files(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    _seed_live_hermes(root)
    _add_hermes_pair(backup, tmp_path, "from-backup-digest", "from-backup-adapter")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "hermes-digests.tgz")
    state = Path(env["FAKE_STATE"])
    (state / "ps_hermes_ids").write_text("cid_main\n", encoding="utf-8")
    (state / "inspect_fail_main").write_text("", encoding="utf-8")
    out = _run(backup, env, "--hermes-digests")
    assert out.returncode == 2, out.stderr
    _assert_live_hermes(root, "live-digest", "live-adapter")
    calls = _calls(env)
    _hermes_lookup(calls)
    assert "hermes-ingest could not be confirmed stopped" in out.stderr
    assert "hermes-ingest is absent" not in out.stdout
    assert not any("start hermes-ingest" in call for call in calls)


def test_backup_script_lists_tactics_before_checksum() -> None:
    text = (ROOT / "infra" / "backup" / "backup.sh").read_text(encoding="utf-8")
    tactics = text.index("data/openclaw/exports/tactics")
    checksum = text.index("sha256sum -- * > SHA256SUMS")
    assert tactics < checksum
    assert "tactics.tgz" in text
    assert "--exclude='data/hermes/gateway'" in text


def test_legacy_openclaw_restore_is_files_only(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    stage = tmp_path / "stage"
    note = stage / "data" / "openclaw" / "note.txt"
    note.parent.mkdir(parents=True)
    note.write_text("legacy", encoding="utf-8")
    subprocess.run(
        ["tar", "czf", str(backup / "openclaw.tgz"), "-C", str(stage), "data/openclaw/note.txt"],
        check=True,
    )
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz", "openclaw.tgz")
    out = _run(backup, env, "--openclaw")
    assert out.returncode == 0, out.stderr
    assert (root / "data" / "openclaw" / "note.txt").read_text(encoding="utf-8") == "legacy"
    calls = _calls(env)
    assert calls == []
    assert "start openclaw" not in out.stdout
    assert "stop openclaw" not in out.stdout


def test_redis_dot_member_archive_is_accepted(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    scratch = _bind_scratch(tmp_path, env)
    vol = tmp_path / "empty-redis"
    vol.mkdir()
    subprocess.run(["tar", "czf", str(backup / "redis.tgz"), "-C", str(vol), "."], check=True)
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz")
    out = _run(backup, env, "--redis")
    assert out.returncode == 0, out.stderr
    assert "not a valid tar archive" not in out.stderr
    assert any("stop jobs web n8n" in c for c in _calls(env))
    assert list(scratch.iterdir()) == []


def test_inherited_temp_dirs_are_not_deleted(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    keep = tmp_path / "keep"
    keep.mkdir()
    marker = keep / "marker"
    marker.write_text("keep", encoding="utf-8")
    env["TMP"] = str(keep)
    env["TAR_TMP"] = str(keep)
    out = _run(backup, env, "--verify")
    assert out.returncode == 0, out.stderr
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8") == "keep"


def test_running_writer_live_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live="false")
    state = Path(env["FAKE_STATE"])
    (state / "running_jobs").write_text("", encoding="utf-8")
    (state / "live_jobs").write_text("true", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2, out.stderr
    assert "a jobs container" in out.stderr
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


def test_stopped_writer_live_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live="false")
    state = Path(env["FAKE_STATE"])
    (state / "stopped_jobs").write_text("", encoding="utf-8")
    (state / "live_jobs").write_text("true", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2, out.stderr
    assert "a jobs container" in out.stderr
    calls = _calls(env)
    assert not any("stop jobs" in c or "install " in c for c in calls)


def test_second_writer_container_live_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live="false")
    state = Path(env["FAKE_STATE"])
    (state / "ps_jobs").write_text("cid_jobs_a\ncid_jobs_b\n", encoding="utf-8")
    (state / "live_jobs_a").write_text("false", encoding="utf-8")
    (state / "live_jobs_b").write_text("true", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2, out.stderr
    assert "a jobs container" in out.stderr
    calls = _calls(env)
    assert not any("stop jobs" in c or "install " in c for c in calls)


def test_writer_list_failure_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path, live="false")
    (Path(env["FAKE_STATE"]) / "ps_fail").write_text("", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 2, out.stderr
    assert "could not list jobs containers" in out.stderr
    calls = _calls(env)
    assert not any("stop jobs" in c or "install " in c for c in calls)


def test_malformed_checksum_line_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    good = subprocess.run(
        ["sha256sum", "jarvise.db.gz", "redis.tgz", "qdrant.tgz"],
        cwd=backup,
        check=True,
        capture_output=True,
        text=True,
    )
    # A real redis.tgz record is present. The extra line is not a checksum record,
    # and sha256sum --strict must still refuse before anything stops.
    (backup / "SHA256SUMS").write_text(good.stdout + "not-a-hash  redis.tgz\n", encoding="utf-8")
    out = _run(backup, env, "--redis")
    assert out.returncode == 2
    assert "checksum verification failed" in out.stderr
    assert not _calls(env)


def test_non_tar_redis_archive_refuses_before_stop(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (backup / "redis.tgz").write_bytes(b"x")
    _seal(backup, "jarvise.db.gz", "redis.tgz", "qdrant.tgz")
    out = _run(backup, env, "--redis")
    assert out.returncode == 2
    assert "redis.tgz is not a valid tar archive" in out.stderr
    assert not any("stop" in c or "volume" in c or " run " in c for c in _calls(env))


def test_relative_from_mounts_the_absolute_backup_path(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    rel = os.path.relpath(backup, tmp_path)
    out = subprocess.run(
        ["bash", str(RESTORE), "--from", rel, "--redis"],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    assert any(f"-v {backup}:/backup:ro" in c for c in _calls(env))


def test_env_get_duplicate_key_last_value_wins(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    (root / ".env").write_text(
        "JARVISE_UID=1\nJARVISE_GID=2\nJARVISE_LIVE_TRADING=true\n"
        "JARVISE_UID=4242\nJARVISE_GID=4343\nJARVISE_LIVE_TRADING=false\n",
        encoding="utf-8",
    )
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 0, out.stderr
    install = next(c for c in _calls(env) if c.startswith("install "))
    assert "-o 4242 -g 4343" in install


def test_pre_restore_copy_includes_wal_and_shm(tmp_path: Path) -> None:
    _need_tools()
    root, backup, env = _setup(tmp_path)
    analytics = root / "data" / "analytics"
    db = analytics / "jarvise.db"
    db.write_bytes(b"old-db")
    wal = Path(str(db) + "-wal")
    shm = Path(str(db) + "-shm")
    wal.write_bytes(b"old-wal")
    shm.write_bytes(b"old-shm")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 0, out.stderr
    db_copies = list(analytics.glob("jarvise.db.pre-restore.*"))
    wal_copies = list(analytics.glob("jarvise.db-wal.pre-restore.*"))
    shm_copies = list(analytics.glob("jarvise.db-shm.pre-restore.*"))
    assert len(db_copies) == 1
    assert len(wal_copies) == 1
    assert len(shm_copies) == 1
    suffix = db_copies[0].name.removeprefix("jarvise.db")
    assert wal_copies[0].name == f"jarvise.db-wal{suffix}"
    assert shm_copies[0].name == f"jarvise.db-shm{suffix}"
    assert wal_copies[0].read_bytes() == b"old-wal"
    assert shm_copies[0].read_bytes() == b"old-shm"
    assert not wal.exists()
    assert not shm.exists()


def test_hung_redis_cli_exits_3_without_starting_writers(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (Path(env["FAKE_STATE"]) / "redis_hang").write_text("", encoding="utf-8")
    env["RESTORE_REDIS_CALL_TIMEOUT_S"] = "0.3"
    env["RESTORE_REDIS_PING_ATTEMPTS"] = "1"
    script = 'sleep() { :; }; export -f sleep; exec bash "$0" "$@"'
    out = subprocess.run(
        ["bash", "-c", script, str(RESTORE), "--from", str(backup), "--sqlite"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert out.returncode == 3, out.stderr
    assert not any("start jobs web n8n" in c for c in _calls(env))


def test_redis_cli_ignores_script_stdin(tmp_path: Path) -> None:
    """A pipe on stdin must not reach redis-cli (GNU timeout would SIGTTIN on a TTY)."""
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    out = _run_with_stdin(backup, env, "stdin payload that redis-cli must not see\n", "--sqlite")
    assert out.returncode == 0, out.stderr
    calls = _calls(env)
    assert any("redis-cli" in c for c in calls)
    dumped = Path(env["FAKE_STATE"]) / "redis_stdin"
    assert dumped.is_file()
    assert dumped.read_bytes() == b""
    assert "restore aborted" not in out.stderr


def test_spaced_checksum_name_does_not_list_redis(tmp_path: Path) -> None:
    """A valid checksum for `redis.tgz extra.bak` does not satisfy redis.tgz."""
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    spaced = backup / "redis.tgz extra.bak"
    spaced.write_bytes((backup / "redis.tgz").read_bytes())
    summed = subprocess.run(
        ["sha256sum", "jarvise.db.gz", "redis.tgz extra.bak"],
        cwd=backup,
        check=True,
        capture_output=True,
        text=True,
    )
    (backup / "SHA256SUMS").write_text(summed.stdout, encoding="utf-8")
    out = _run(backup, env, "--redis")
    assert out.returncode == 2
    assert "redis.tgz is not listed in SHA256SUMS" in out.stderr
    assert not any("stop" in c or " run " in c for c in _calls(env))


def test_leading_space_checksum_name_does_not_list_redis(tmp_path: Path) -> None:
    """A valid checksum record for ` redis.tgz` (leading space) is not redis.tgz."""
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (backup / " redis.tgz").write_bytes((backup / "redis.tgz").read_bytes())
    summed = subprocess.run(
        ["sha256sum", "jarvise.db.gz", " redis.tgz"],
        cwd=backup,
        check=True,
        capture_output=True,
        text=True,
    )
    (backup / "SHA256SUMS").write_text(summed.stdout, encoding="utf-8")
    out = _run(backup, env, "--redis")
    assert out.returncode == 2
    assert "redis.tgz is not listed in SHA256SUMS" in out.stderr
    assert not any("stop" in c or " run " in c for c in _calls(env))


@pytest.mark.parametrize("flags", [["--verify"], ["--redis"]])
def test_inherited_tmp_is_never_deleted(tmp_path: Path, flags: list[str]) -> None:
    """cleanup must not rm -rf a TMP the caller exported (early exit, no gz temp dir)."""
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (backup / "jarvise.db.gz").unlink()
    (backup / "SHA256SUMS").write_text("", encoding="utf-8")
    sentinel = tmp_path / "caller-tmp"
    sentinel.mkdir()
    (sentinel / "keep.txt").write_text("keep", encoding="utf-8")
    _run(backup, {**env, "TMP": str(sentinel)}, *flags)
    assert (sentinel / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_binary_checksum_marker_still_lists_redis(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    jar = subprocess.run(
        ["sha256sum", "jarvise.db.gz"],
        cwd=backup,
        check=True,
        capture_output=True,
        text=True,
    )
    red = subprocess.run(
        ["sha256sum", "redis.tgz"],
        cwd=backup,
        check=True,
        capture_output=True,
        text=True,
    )
    digest = red.stdout.split()[0]
    (backup / "SHA256SUMS").write_text(jar.stdout + f"{digest} *redis.tgz\n", encoding="utf-8")
    out = _run(backup, env, "--redis")
    assert out.returncode == 0, out.stderr


def test_ping_prints_pong_but_fails_keeps_writers_stopped(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (Path(env["FAKE_STATE"]) / "ping_fail").write_text("", encoding="utf-8")
    env["RESTORE_REDIS_PING_ATTEMPTS"] = "1"
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 3, out.stderr
    assert not any("start jobs web n8n" in c for c in _calls(env))
    assert not any("redis-cli SET" in c for c in _calls(env))


def test_get_prints_one_but_fails_keeps_writers_stopped(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (Path(env["FAKE_STATE"]) / "get_fail_status").write_text("", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 3, out.stderr
    assert not any("start jobs web n8n" in c for c in _calls(env))


def test_set_error_reply_keeps_writers_stopped(tmp_path: Path) -> None:
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (Path(env["FAKE_STATE"]) / "set_bad_reply").write_text("", encoding="utf-8")
    out = _run(backup, env, "--sqlite")
    assert out.returncode == 3, out.stderr
    assert not any("start jobs web n8n" in c for c in _calls(env))
    assert not (Path(env["FAKE_STATE"]) / "key_jarvise_kill_switch").exists()


def test_restore_failure_after_writers_stop_prints_abort(tmp_path: Path) -> None:
    """A valid archive whose docker run fails after the stop must not start writers."""
    _need_tools()
    _root, backup, env = _setup(tmp_path)
    (Path(env["FAKE_STATE"]) / "run_fails").write_text("", encoding="utf-8")
    out = _run(backup, env, "--redis")
    assert out.returncode != 0
    assert (
        "restore aborted after the writers were stopped; do NOT start jobs web n8n "
        "until jarvise:kill_switch=1 is set (see docs/ops/disaster-recovery.md)"
    ) in out.stderr
    calls = _calls(env)
    assert any("stop jobs web n8n" in c for c in calls)
    assert any(" run " in c for c in calls)
    assert not any("start jobs web n8n" in c for c in calls)
