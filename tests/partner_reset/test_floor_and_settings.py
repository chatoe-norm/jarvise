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
# Frozen against origin/main. execute.py and watch.py stay in SWEEP_LOCKED:
# the only allowed diff is the Main jv- sweep exemption (spec §13d M-1).
LOCKED = (
    "src/jarvise_assist/store.py",
    "src/jarvise_assist/quick_execute.py",
    "src/jarvise_risk",
    "src/jarvise_trade",
)
SWEEP_LOCKED = (
    "src/jarvise_assist/execute.py",
    "src/jarvise_assist/watch.py",
)
_SWEEP_CONTEXT = re.compile(
    r"def _orphan_cancel_after_close\(|"
    r"def cancel_jv_orders_for_symbol\(|"
    r"def run_entry_sequence\(|"
    r"def _cleanup_flat_symbol_leftovers\(|"
    r"def _run_assist_watch_body\(|"
    r"from jarvise_assist\.pause import is_paused|"
    r"from jarvise_assist\.quick import sync_quick_trades|"
    r"from jarvise_assist\.quick_live\.main_sweep import"
)
_SWEEP_MARK = re.compile(
    r"quick_sweep_|QuickSweepReadError|skip_client_ids|without_exempt_ids|"
    r"quick_live\.main_sweep|read_failed|exempt"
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
    ref = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/main"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if ref.returncode != 0:
        pytest.skip("origin/main ref is not available in this checkout")
    diff = subprocess.run(
        ["git", "diff", "--name-only", "origin/main", "--", *LOCKED],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert diff.stdout.strip() == ""


def _diff_hunks(paths: tuple[str, ...]) -> list[list[str]]:
    diff = subprocess.run(
        ["git", "diff", "-U0", "origin/main", "--", *paths],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    hunks: list[list[str]] = []
    current: list[str] = []
    for line in diff.stdout.splitlines():
        if line.startswith("@@"):
            if current:
                hunks.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        hunks.append(current)
    return hunks


def test_sweep_files_change_only_on_exemption_hunks() -> None:
    """execute.py and watch.py stay locked except the sweep-exemption diff."""
    ref = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/main"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if ref.returncode != 0:
        pytest.skip("origin/main ref is not available in this checkout")
    bad: list[str] = []
    for hunk in _diff_hunks(SWEEP_LOCKED):
        header = hunk[0]
        changed = [
            line[1:]
            for line in hunk[1:]
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        ]
        if not changed:
            continue
        blob = "\n".join(changed)
        if _SWEEP_CONTEXT.search(header) and _SWEEP_MARK.search(blob):
            continue
        bad.append(header + "\n" + blob)
    assert bad == []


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
