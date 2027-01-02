#!/usr/bin/env python3
"""Fail if a requirements/*.in pin is missing from its lock or does not satisfy the specifier.

Reads files only. Does not use the network.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[1]
LOCK_PIN = re.compile(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==([^\s\\;]+)", re.M)
DEFAULT_PAIRS = (
    (ROOT / "requirements" / "web.in", ROOT / "requirements" / "web.lock"),
    (ROOT / "requirements" / "worker.in", ROOT / "requirements" / "worker.lock"),
)


def parse_in(path: Path) -> list[Requirement]:
    requirements: list[Requirement] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            requirements.append(Requirement(line))
        except InvalidRequirement as exc:
            raise ValueError(f"{path}: line {line_no}: invalid requirement {line!r}") from exc
    return requirements


def parse_lock(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for name, version in LOCK_PIN.findall(path.read_text(encoding="utf-8")):
        pins[canonicalize_name(name)] = version
    return pins


def check_pair(in_path: Path, lock_path: Path) -> list[str]:
    lock = parse_lock(lock_path)
    mismatches: list[str] = []
    for req in parse_in(in_path):
        locked = lock.get(canonicalize_name(req.name))
        label = f"{in_path.name}: {req}"
        if locked is None:
            mismatches.append(f"{label} missing from {lock_path.name}")
            continue
        try:
            version = Version(locked)
        except InvalidVersion:
            mismatches.append(f"{label} lock pin {req.name}=={locked} is not a valid version")
            continue
        if req.specifier and not req.specifier.contains(version, prereleases=True):
            mismatches.append(f"{label} not satisfied by {lock_path.name} pin {req.name}=={locked}")
    return mismatches


def check_pairs(pairs: tuple[tuple[Path, Path], ...] | list[tuple[Path, Path]]) -> list[str]:
    mismatches: list[str] = []
    for in_path, lock_path in pairs:
        mismatches.extend(check_pair(in_path, lock_path))
    return mismatches


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--in", dest="in_path", type=Path, help="single requirements .in file")
    parser.add_argument("--lock", dest="lock_path", type=Path, help="matching lock file")
    args = parser.parse_args(argv)
    if (args.in_path is None) != (args.lock_path is None):
        parser.error("--in and --lock must be used together")
    pairs = [(args.in_path, args.lock_path)] if args.in_path is not None else list(DEFAULT_PAIRS)
    mismatches = check_pairs(pairs)
    if mismatches:
        for item in mismatches:
            print(item, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
