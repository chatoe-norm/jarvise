"""Every partner_event read is marked, and reset settings stay bounded."""

from __future__ import annotations

import re
import subprocess
from decimal import Decimal
from pathlib import Path

from jarvise_assist import partner_epoch as pe

ROOT = Path(__file__).resolve().parents[2]
MARKERS = ("partner-event: floor", "partner-event: all-history", "partner-event: one-off")
QUERY = re.compile(r"(FROM|JOIN)\s+partner_event\b|\bpartner_event\s+e\b")
LOCKED = (
    "src/jarvise_assist/execute.py",
    "src/jarvise_assist/watch.py",
    "src/jarvise_assist/store.py",
    "src/jarvise_assist/quick_execute.py",
    "src/jarvise_risk",
    "src/jarvise_trade",
)


def test_partner_event_reads_are_marked() -> None:
    missing: list[str] = []
    for path in (ROOT / "src").rglob("*.py"):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if not QUERY.search(line):
                continue
            window = "\n".join(lines[max(0, index - 15) : index + 1])
            if not any(marker in window for marker in MARKERS):
                missing.append(f"{path.relative_to(ROOT)}:{index + 1}:{line.strip()}")
    assert missing == []


def test_locked_trading_files_are_unchanged() -> None:
    diff = subprocess.run(
        ["git", "diff", "--name-only", "origin/main", "--", *LOCKED],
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
    monkeypatch.setenv(pe.NAV_SEED_ENV, "999")
    assert pe.nav_seed() == Decimal("100")
    monkeypatch.setenv(pe.NAV_SEED_ENV, "nope")
    assert pe.nav_seed() == Decimal("1.00")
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
