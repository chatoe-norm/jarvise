"""fix-ownership.sh: ids as arguments, and no chown/chmod through a symlink."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "infra" / "deploy" / "fix-ownership.sh"


def _run(cwd: Path, *ids: str) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed")
    return subprocess.run([bash, str(SCRIPT), *ids], cwd=cwd, capture_output=True, text=True, timeout=60)


def _me() -> tuple[str, str, str, str]:
    return (str(os.getuid()), str(os.getgid()), str(os.getuid()), str(os.getgid()))


def test_symlinked_external_context_is_refused_before_any_change(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir(mode=0o777)
    victim.chmod(0o777)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "hermes-external-context").symlink_to(victim)
    done = _run(tmp_path, *_me())
    assert done.returncode == 1 and "symlink" in done.stderr
    assert victim.stat().st_mode & 0o777 == 0o777  # not chmod 0750
    assert not (tmp_path / "data" / "analytics").exists()  # refused before the first mkdir/chown


def test_a_normal_run_sets_the_context_dir_mode(tmp_path: Path) -> None:
    done = _run(tmp_path, *_me())
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "data" / "hermes-external-context").stat().st_mode & 0o777 == 0o750


@pytest.mark.parametrize("ids", [(), ("1", "2", "3"), ("1", "2", "3", "x"), ("1", "2", "3", "4; id")])
def test_ids_must_be_four_numbers(tmp_path: Path, ids: tuple[str, ...]) -> None:
    done = _run(tmp_path, *ids)
    assert done.returncode == 2
    assert not (tmp_path / "data").exists()
