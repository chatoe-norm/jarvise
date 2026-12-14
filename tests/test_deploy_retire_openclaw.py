"""Deploy removes only this project's retired openclaw container and network."""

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
_BLOCK = re.compile(r"# >>> retire-openclaw\n(.*?)# <<< retire-openclaw\n", re.S)

FAKE_DOCKER = """\
#!/bin/bash
printf '%s\\n' "$*" >> "${FAKE_LOG:?}"
joined="$*"
if [[ "$joined" == *learningyard* || "$joined" == *'*'* ]]; then
  echo "refusing broad match" >&2
  exit 9
fi
if [[ "$1" == "ps" ]]; then
  if [[ -f "${FAKE_STATE}/ps_fail" ]]; then exit 1; fi
  [[ "$joined" == *"com.docker.compose.project=jarvise"* ]] || exit 0
  [[ "$joined" == *"com.docker.compose.service=openclaw"* ]] || exit 0
  if [[ -f "${FAKE_STATE}/container_id" ]]; then cat "${FAKE_STATE}/container_id"; fi
  exit 0
fi
if [[ "$1" == "network" && "$2" == "ls" ]]; then
  if [[ -f "${FAKE_STATE}/network_ls_fail" ]]; then exit 1; fi
  [[ "$joined" == *"com.docker.compose.project=jarvise"* ]] || exit 0
  [[ "$joined" == *"com.docker.compose.network=openclaw_net"* ]] || exit 0
  if [[ -f "${FAKE_STATE}/network_id" ]]; then cat "${FAKE_STATE}/network_id"; fi
  exit 0
fi
if [[ "$1" == "network" && "$2" == "rm" ]]; then
  if [[ -f "${FAKE_STATE}/network_rm_fail" ]]; then exit 1; fi
  exit 0
fi
if [[ "$1" == "rm" ]]; then
  if [[ -f "${FAKE_STATE}/rm_fail" ]]; then exit 1; fi
  exit 0
fi
exit 0
"""


def _need_tools() -> None:
    if sys.platform == "win32" or shutil.which("bash") is None:
        pytest.skip("POSIX bash")


def _text() -> str:
    return DEPLOY.read_text(encoding="utf-8")


def _block() -> str:
    match = _BLOCK.search(_text())
    assert match is not None
    return match.group(1)


def test_retire_openclaw_is_label_scoped_and_after_up() -> None:
    text = _text()
    block = _block()
    assert "com.docker.compose.project=jarvise" in block
    assert "com.docker.compose.service=openclaw" in block
    assert "com.docker.compose.network=openclaw_net" in block
    assert "docker rm -f" in block
    assert "docker network rm" in block
    assert "volume" not in block
    assert "data/openclaw" not in block
    assert "learningyard" not in text.lower()
    assert "*openclaw*" not in text
    assert "openclaw*" not in text
    assert "name=openclaw" not in text
    assert "--filter name=" not in text
    up_at = text.index("python3 infra/deploy/paper_deploy.py span")
    call_at = text.index("\nretire_openclaw_service || true")
    assert up_at < call_at
    assert "retire_openclaw_service || true" in text


def _run(tmp_path: Path, state_files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    _need_tools()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    for name, body in state_files.items():
        (state / name).write_text(body, encoding="utf-8")
    log = tmp_path / "calls.log"
    script = "set -euo pipefail\n" + _block() + "\nretire_openclaw_service\n"
    return subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
            "FAKE_LOG": str(log),
            "FAKE_STATE": str(state),
            "HOME": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_retire_openclaw_removes_only_returned_ids(tmp_path: Path) -> None:
    out = _run(tmp_path, {"container_id": "cid-openclaw\n", "network_id": "net-openclaw\n"})
    assert out.returncode == 0, out.stderr
    log = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert "com.docker.compose.project=jarvise" in log
    assert "com.docker.compose.service=openclaw" in log
    assert "com.docker.compose.network=openclaw_net" in log
    assert "rm -f cid-openclaw" in log
    assert "network rm net-openclaw" in log
    assert "learningyard" not in log
    assert "*" not in log


def test_retire_openclaw_is_idempotent_when_absent(tmp_path: Path) -> None:
    first = _run(tmp_path, {"container_id": "cid-openclaw\n", "network_id": "net-openclaw\n"})
    assert first.returncode == 0, first.stderr
    second = _run(tmp_path / "again", {})
    assert second.returncode == 0, second.stderr
    log = (tmp_path / "again" / "calls.log").read_text(encoding="utf-8")
    assert "rm -f" not in log
    assert "network rm" not in log


def test_retire_openclaw_survives_a_docker_ps_failure(tmp_path: Path) -> None:
    out = _run(tmp_path, {"ps_fail": "1"})
    assert out.returncode == 0, out.stderr
    assert "::warning::OpenClaw cleanup pending: container lookup failed" in out.stderr
    assert "network lookup failed" not in out.stderr


def test_retire_openclaw_warns_when_removal_fails(tmp_path: Path) -> None:
    out = _run(
        tmp_path,
        {
            "container_id": "cid-openclaw\n",
            "network_id": "net-openclaw\n",
            "rm_fail": "1",
            "network_rm_fail": "1",
        },
    )
    assert out.returncode == 0, out.stderr
    assert "::warning::OpenClaw cleanup pending: container removal failed for cid-openclaw" in out.stderr
    assert "::warning::OpenClaw cleanup pending: network removal failed for net-openclaw" in out.stderr


def test_retire_openclaw_warns_when_network_lookup_fails(tmp_path: Path) -> None:
    out = _run(tmp_path, {"network_ls_fail": "1"})
    assert out.returncode == 0, out.stderr
    assert "::warning::OpenClaw cleanup pending: network lookup failed" in out.stderr
    assert "container lookup failed" not in out.stderr
