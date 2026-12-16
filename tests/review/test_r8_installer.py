"""Round 8 (r7 LOW 6): a restart with the same profile keeps the served inode."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
PROFILE = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"
INSTALLER = ROOT / "infra" / "docker" / "install_hermes_reviewer_profile.py"


def _installer() -> Any:
    spec = importlib.util.spec_from_file_location("install_hermes_reviewer_profile", INSTALLER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_r8_a_restart_with_the_same_profile_keeps_the_inode(tmp_path: Path) -> None:
    install = _installer().install_reviewer_profile
    source = PROFILE.parent
    dest = install(tmp_path / "home", source)
    inode = (dest / "config.yaml").stat().st_ino
    install(tmp_path / "home", source)
    assert (dest / "config.yaml").stat().st_ino == inode
    changed = tmp_path / "changed"
    changed.mkdir()
    for name in ("config.yaml", "SOUL.md"):
        (changed / name).write_bytes((source / name).read_bytes())
    (changed / "config.yaml").write_bytes((source / "config.yaml").read_bytes() + b"\n# changed\n")
    install(tmp_path / "home", changed)
    assert (dest / "config.yaml").stat().st_ino != inode
    assert (dest / "config.yaml").read_bytes().endswith(b"# changed\n")
