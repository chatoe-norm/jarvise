"""deploy_lock.py: one host lock, re-entered only through the inherited descriptor."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCK_PY = ROOT / "infra" / "deploy" / "deploy_lock.py"
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
HERMES = ROOT / "infra" / "deploy" / "hermes-redeploy.sh"
_BLOCK = re.compile(r"# >>> deploy-lock\n(.*?)# <<< deploy-lock\n", re.S)


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("JARVISE_DEPLOY_LOCK")}


def _lock(*args: str, env: dict[str, str] | None = None, **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LOCK_PY), *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        env=env or _env(),
        **kw,
    )


def _hold(lock: Path, seconds: float = 4.0) -> subprocess.Popen[str]:
    ready = lock.parent / "held"
    proc = subprocess.Popen(
        [
            sys.executable, str(LOCK_PY), "exec", "--file", str(lock), "--wait", "5", "--",
            "sh", "-c", f"touch '{ready}'; sleep {seconds}",
        ],
        env=_env(),
        text=True,
    )  # fmt: skip
    deadline = time.monotonic() + 5
    while not ready.exists():
        assert time.monotonic() < deadline, "holder never got the lock"
        time.sleep(0.05)
    return proc


def test_second_fresh_acquire_times_out(tmp_path: Path) -> None:
    lock = tmp_path / "deploy.lock"
    holder = _hold(lock)
    try:
        proc = _lock("exec", "--file", str(lock), "--wait", "0.5", "--", "true")
    finally:
        holder.wait(timeout=10)
    assert proc.returncode == 2
    assert "another deploy holds" in proc.stderr


def test_lock_is_free_again_after_the_holder_exits(tmp_path: Path) -> None:
    lock = tmp_path / "deploy.lock"
    _hold(lock, 0.2).wait(timeout=10)
    assert _lock("exec", "--file", str(lock), "--wait", "1", "--", "true").returncode == 0


def test_nested_exec_re_enters_through_the_inherited_descriptor(tmp_path: Path) -> None:
    lock = tmp_path / "deploy.lock"
    inner = [
        sys.executable,
        str(LOCK_PY),
        "exec",
        "--file",
        str(lock),
        "--wait",
        "0.5",
        "--",
        "echo",
        "inner-ran",
    ]
    proc = _lock("exec", "--file", str(lock), "--wait", "1", "--", *inner)
    assert proc.returncode == 0, proc.stderr
    assert "inner-ran" in proc.stdout
    check = [sys.executable, str(LOCK_PY), "check", "--file", str(lock)]
    assert _lock("exec", "--file", str(lock), "--wait", "1", "--", *check).returncode == 0


def test_check_without_an_inherited_descriptor_fails(tmp_path: Path) -> None:
    assert _lock("check", "--file", str(tmp_path / "deploy.lock")).returncode == 1


def test_unrelated_descriptor_does_not_bypass_contention(tmp_path: Path) -> None:
    lock = tmp_path / "deploy.lock"
    other = tmp_path / "other"
    other.write_text("", encoding="utf-8")
    holder = _hold(lock)
    try:
        for target in (other, lock):  # another file, and a fresh open of the lock file itself
            fd = os.open(target, os.O_RDWR)
            try:
                env = _env()
                env["JARVISE_DEPLOY_LOCK_FD"] = str(fd)
                proc = _lock(
                    "exec", "--file", str(lock), "--wait", "0.5", "--", "true", env=env, pass_fds=(fd,)
                )
                chk = _lock("check", "--file", str(lock), env=env, pass_fds=(fd,))
            finally:
                os.close(fd)
            assert proc.returncode == 2, target
            assert "another deploy holds" in proc.stderr
            assert chk.returncode == 1, target
        env = _env()
        env["JARVISE_DEPLOY_LOCK_FD"] = "999"  # not open at all
        assert _lock("check", "--file", str(lock), env=env).returncode == 1
    finally:
        holder.wait(timeout=10)


def test_symlinked_lock_file_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.write_text("", encoding="utf-8")
    link = tmp_path / "deploy.lock"
    link.symlink_to(real)
    proc = _lock("exec", "--file", str(link), "--wait", "0.2", "--", "true")
    assert proc.returncode == 2


def _script_with_block(tmp_path: Path, source: Path, name: str, lock: Path) -> Path:
    match = _BLOCK.search(source.read_text(encoding="utf-8"))
    assert match is not None
    block = match.group(1)
    block = re.sub(r"/var/lock/jarvise-deploy\.lock", str(lock), block)
    block = block.replace("--wait 600", "--wait 1")
    d = tmp_path / "deploy"
    d.mkdir(exist_ok=True)
    shutil.copy(LOCK_PY, d / "deploy_lock.py")
    script = d / name
    script.write_text(
        "#!/bin/bash\nset -euo pipefail\n" + block + 'echo "body $1"; sleep "${HOLD_S:-0}"\n',
        encoding="utf-8",
    )
    return script


def _hermes_entry(tmp_path: Path, lock: Path) -> Path:
    d = tmp_path / "deploy"
    d.mkdir(exist_ok=True)
    shutil.copy(LOCK_PY, d / "deploy_lock.py")
    text = HERMES.read_text(encoding="utf-8").replace("/var/lock/jarvise-deploy.lock", str(lock))
    text = text.replace("--wait 600", "--wait 1")
    (d / "hermes-redeploy.sh").write_text(text, encoding="utf-8")
    (d / "deploy-run.sh").write_text('echo "body $1"; sleep "${HOLD_S:-0}"\n', encoding="utf-8")
    return d / "hermes-redeploy.sh"


@pytest.mark.parametrize("name", ["vps-deploy.sh", "hermes-redeploy.sh"])
def test_entry_points_take_the_lock_and_a_second_run_waits(tmp_path: Path, name: str) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed")
    lock = tmp_path / "deploy.lock"
    if name == "vps-deploy.sh":
        script = _script_with_block(tmp_path, DEPLOY, name, lock)
        args = (["one"], ["two"], ["three"])
    else:
        script = _hermes_entry(tmp_path, lock)
        args = ([], [], [])
    env = _env()
    first = subprocess.Popen(
        [bash, str(script), *args[0]], env={**env, "HOLD_S": "3"}, stdout=subprocess.PIPE, text=True
    )
    assert first.stdout is not None
    assert first.stdout.readline().strip().startswith("body")
    second = subprocess.run(
        [bash, str(script), *args[1]], env=env, capture_output=True, text=True, timeout=10
    )
    first.wait(timeout=10)
    assert second.returncode == 2
    assert "body" not in second.stdout
    assert "another deploy holds" in second.stderr
    stray = subprocess.run(
        [bash, str(script), *args[2]],
        env={**env, "JARVISE_DEPLOY_LOCK_FD": "0"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert stray.returncode == 0 and "body" in stray.stdout


def test_vps_deploy_locks_before_fetch_and_pins_the_lock_file() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert text.index("# >>> deploy-lock") < text.index("git fetch origin main")
    assert "deploy_lock_file=/var/lock/jarvise-deploy.lock" in text
    for path in (DEPLOY, HERMES, DEPLOY.parent / "deploy-run.sh"):
        assert "JARVISE_DEPLOY_LOCK_FILE" not in path.read_text(encoding="utf-8"), (
            path.name
        )  # no override at all
    assert "flock -w" not in text
