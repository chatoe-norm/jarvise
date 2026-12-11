"""Every partner_event read is marked, and reset settings stay bounded."""

from __future__ import annotations

import ast
import re
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from jarvise_assist import partner_epoch as pe

ROOT = Path(__file__).resolve().parents[2]
MARKERS = ("partner-event: floor", "partner-event: all-history", "partner-event: one-off")
QUERY = re.compile(r"(FROM|JOIN)\s+partner_event\b|\bpartner_event\s+e\b")
# PR-2e (spec §13d M-1) edits the unscoped jv- sweeps in execute.py and
# watch.py. That behaviour is pinned in tests/test_assist_sweep_exempt.py.
# PR-2c (spec §13d M-2) tags new Main rows in store.py and refuses spot
# signing in jarvise_trade/auth.py unless the venue window is closed.
# Those two paths are the only approved edits inside the locked trees.
LOCKED = (
    "src/jarvise_assist/store.py",
    "src/jarvise_assist/quick_execute.py",
    "src/jarvise_risk",
    "src/jarvise_trade",
)


def test_partner_event_reads_are_marked() -> None:
    """The marker sits on the query's own SQL string, not on an earlier comment."""
    missing: list[str] = []
    for path in (ROOT / "src").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        tree = ast.parse(text)
        covered: set[int] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if QUERY.search(node.value) is None:
                continue
            start = node.lineno - 1
            end = node.end_lineno or node.lineno
            segment = "\n".join(lines[start:end])
            if not any(marker in segment for marker in MARKERS):
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
                continue
            covered.update(range(start, end))
        for index, line in enumerate(lines):
            if index in covered or QUERY.search(line) is None:
                continue
            if any(marker in line for marker in MARKERS):
                continue
            missing.append(f"{path.relative_to(ROOT)}:{index + 1}:{line.strip()}")
    assert missing == []


def test_locked_trading_files_are_unchanged() -> None:
    """Diff locked files against the merge-base with origin/main.

    A PR branch that is behind main must not be flagged for changes that
    landed on main later. On pull_request CI the checkout is the merge
    commit, so that merge-base is the main tip GitHub merged. Skip only
    when the origin/main ref is missing. When that ref exists, a failed
    or empty merge-base fails this test. This test never fetches and
    never uses the network.
    """
    ref = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/main"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if ref.returncode != 0:
        pytest.skip("origin/main ref is not available in this checkout")
    try:
        base = subprocess.run(
            ["git", "merge-base", "HEAD", "origin/main"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        pytest.fail(f"git merge-base HEAD origin/main failed: {exc}")
    merge_base = base.stdout.strip()
    if base.returncode != 0 or not merge_base:
        pytest.fail(f"git merge-base HEAD origin/main failed: {base.stderr.strip()}")
    diff = subprocess.run(
        [
            "git",
            "diff",
            "--name-only",
            merge_base,
            "--",
            *LOCKED,
            ":(exclude)src/jarvise_trade/auth.py",
            ":(exclude)src/jarvise_assist/store.py",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert diff.stdout.strip() == ""


def test_settings_defaults_and_bounds(monkeypatch) -> None:
    for name in (
        pe.NAV_SEED_ENV,
        pe.TOLERANCE_ENV,
        pe.BACKUP_MAX_AGE_ENV,
        pe.MIN_INTERVAL_ENV,
        pe.REQUIRE_FLAT_ENV,
        pe.RESTART_JOIN_ENV,
        pe.ALLOW_NO_KYC_ENV,
        pe.BACKUP_DIR_ENV,
        pe.REASON_MIN_ENV,
        pe.RETIRE_SUFFIX_ENV,
        pe.RETIRE_MAX_LEN_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    assert pe.nav_seed() == Decimal("1.00")
    assert pe.tolerance_usdt() == Decimal("1.00")
    assert pe.backup_max_age_min() == 30
    assert pe.min_interval_hours() == 24
    assert pe.require_flat() is True
    assert pe.restart_join_clock() is True
    assert pe.allow_no_kyc_default() is False
    assert pe.reason_min_chars() == 10
    assert pe.retire_name_suffix() == "-closed"
    assert pe.retire_name_max_len() == 24
    monkeypatch.setenv(pe.NAV_SEED_ENV, "2.5")
    assert pe.nav_seed() == Decimal("2.5")
    monkeypatch.setenv(pe.NAV_SEED_ENV, "0.01")
    assert pe.nav_seed() == Decimal("0.01")
    monkeypatch.setenv(pe.NAV_SEED_ENV, "100")
    assert pe.nav_seed() == Decimal("100")
    for bad in ("999", "0.001", "nope", "NaN", "Infinity"):
        monkeypatch.setenv(pe.NAV_SEED_ENV, bad)
        with pytest.raises(pe.NavSeedError):
            pe.nav_seed()
    monkeypatch.delenv(pe.NAV_SEED_ENV, raising=False)
    monkeypatch.setenv(pe.TOLERANCE_ENV, "-3")
    assert pe.tolerance_usdt() == Decimal("0")
    monkeypatch.setenv(pe.RETIRE_MAX_LEN_ENV, "3")
    assert pe.retire_name_max_len() == 8
    monkeypatch.setenv(pe.RETIRE_SUFFIX_ENV, "bad suffix")
    assert pe.retire_name_suffix() == "-closed"
    monkeypatch.setenv(pe.REQUIRE_FLAT_ENV, "off")
    assert pe.require_flat() is False
    monkeypatch.setenv(pe.BACKUP_DIR_ENV, "/tmp/jarvise-reset-backups")
    assert pe.backup_dir_for(Path("/var/db/ledger.db")) == Path("/tmp/jarvise-reset-backups")
    snap = pe.settings_snapshot(allow_no_kyc=False)
    assert snap["nav_seed"] == "1.00"
    assert snap["allow_no_kyc"] is False
