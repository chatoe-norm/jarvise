#!/usr/bin/env python3
"""Copy the reviewer profile into HERMES_HOME. Never reads or writes .env."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

_FILES = ("config.yaml", "SOUL.md")


def install_reviewer_profile(home: Path, source: Path) -> Path:
    """Install ``config.yaml`` and ``SOUL.md`` under ``home/profiles/reviewer``.

    An existing ``.env`` in the destination is left byte-for-byte. A symlink
    at a destination file is refused. The source ``.env`` is not copied.
    """
    source_dir = source.resolve()
    dest = home / "profiles" / "reviewer"
    dest.mkdir(parents=True, exist_ok=True)
    for name in _FILES:
        src = source_dir / name
        if not src.is_file() or src.is_symlink():
            raise FileNotFoundError(name)
        target = dest / name
        if target.is_symlink():
            raise OSError(f"refusing symlink: {name}")
        data = src.read_bytes()
        if target.is_file() and target.read_bytes() == data:
            # r7 LOW 6: a hermes restart with the same bytes keeps the inode,
            # so hermes-ingest's single-file bind of the served profile stays live.
            continue
        temporary = dest / f".{name}.tmp"
        temporary.write_bytes(data)
        os.replace(temporary, target)
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description="Install the Hermes reviewer profile")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--source", required=True, type=Path)
    args = parser.parse_args()
    install_reviewer_profile(args.home, args.source)


if __name__ == "__main__":
    main()
