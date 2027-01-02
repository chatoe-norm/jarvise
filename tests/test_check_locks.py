"""requirements/*.in pins must be present in the matching lock and satisfy the specifier."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("check_locks", ROOT / "scripts" / "check_locks.py")
assert SPEC is not None and SPEC.loader is not None
check_locks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_locks)


def _write_pair(tmp_path: Path, in_text: str, lock_text: str) -> tuple[Path, Path]:
    in_path = tmp_path / "sample.in"
    lock_path = tmp_path / "sample.lock"
    in_path.write_text(in_text, encoding="utf-8")
    lock_path.write_text(lock_text, encoding="utf-8")
    return in_path, lock_path


def test_matching_pair_passes(tmp_path: Path) -> None:
    in_path, lock_path = _write_pair(
        tmp_path,
        "fastapi==0.166.0\npydantic>=2.14.4\n",
        "fastapi==0.166.0 \\\n    --hash=sha256:abc\npydantic==2.14.4 \\\n    --hash=sha256:def\n",
    )
    assert check_locks.check_pair(in_path, lock_path) == []
    assert check_locks.main(["--in", str(in_path), "--lock", str(lock_path)]) == 0


def test_wrong_exact_pin_fails(tmp_path: Path) -> None:
    in_path, lock_path = _write_pair(
        tmp_path,
        "fastapi==0.166.0\n",
        "fastapi==0.163.2 \\\n    --hash=sha256:abc\n",
    )
    mismatches = check_locks.check_pair(in_path, lock_path)
    assert len(mismatches) == 1
    assert "fastapi" in mismatches[0]
    assert check_locks.main(["--in", str(in_path), "--lock", str(lock_path)]) == 1


def test_too_low_minimum_fails(tmp_path: Path) -> None:
    in_path, lock_path = _write_pair(
        tmp_path,
        "pydantic>=2.14.4\n",
        "pydantic==2.14.1 \\\n    --hash=sha256:abc\n",
    )
    mismatches = check_locks.check_pair(in_path, lock_path)
    assert len(mismatches) == 1
    assert "pydantic" in mismatches[0]
    assert check_locks.main(["--in", str(in_path), "--lock", str(lock_path)]) == 1


def test_missing_package_fails(tmp_path: Path) -> None:
    in_path, lock_path = _write_pair(
        tmp_path,
        "redis==8.2.0\n",
        "fastapi==0.166.0 \\\n    --hash=sha256:abc\n",
    )
    mismatches = check_locks.check_pair(in_path, lock_path)
    assert len(mismatches) == 1
    assert "redis" in mismatches[0]
    assert "missing" in mismatches[0]
    assert check_locks.main(["--in", str(in_path), "--lock", str(lock_path)]) == 1


def test_local_version_cpu_matches(tmp_path: Path) -> None:
    in_path, lock_path = _write_pair(
        tmp_path,
        "torch==2.14.1+cpu\n",
        "torch==2.14.1+cpu \\\n    --hash=sha256:abc\n",
    )
    assert check_locks.check_pair(in_path, lock_path) == []


def test_extras_match_lock_name_without_extras(tmp_path: Path) -> None:
    in_path, lock_path = _write_pair(
        tmp_path,
        "uvicorn[standard]==0.56.0\n",
        "uvicorn==0.56.0 \\\n    --hash=sha256:abc\n",
    )
    assert check_locks.check_pair(in_path, lock_path) == []


def test_repo_locks_satisfy_in_files() -> None:
    assert check_locks.check_pairs(check_locks.DEFAULT_PAIRS) == []
    assert check_locks.main([]) == 0
