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
# their added and removed lines must equal EXPECTED_SWEEP_LINES (spec §13d M-1).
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


def changed_sweep_lines(diff_text: str) -> list[str]:
    """Sorted added and removed line bodies from a unified diff.

    Headers (``diff --git``, ``index``, ``--- a/``, ``+++ b/``, ``@@``) and
    context lines are ignored. Each item is the ``+`` or ``-`` marker plus
    the whitespace-stripped line text. Duplicate lines stay, so this is a
    multiset.
    """
    found: list[str] = []
    for raw in diff_text.splitlines():
        if raw.startswith("@@") or raw.startswith(("+++ ", "--- ", "diff ", "index ")):
            continue
        if raw[:1] in "+-":
            found.append(raw[0] + raw[1:].strip())
    return sorted(found)


EXPECTED_SWEEP_LINES: tuple[str, ...] = (
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    "+",
    '+"""',
    '+"""List-cancel jv- orders, then try sl0/sl1 by clientAlgoId. True when all ok.',
    "+# Exempt ids are read after the exchange list, inside the cancel helper.",
    "+# Same id shape as a Quick planned stop, so an exempt id is left in place.",
    "+# The exempt set is read after the exchange list, inside the cancel helper.",
    "+# this tick's open_keys). quick_sweep exempt ids are read after the list.",
    '+(client_order_id(intent_id, tag) for tag in ("sl0", "sl1")),',
    "+)",
    "+)",
    "+)",
    "+)",
    "+)",
    "+) -> frozenset[str] | None:",
    "+):",
    "+QuickSweepReadError,",
    "+QuickSweepReadError,",
    "+When ``intent_id`` is None, client ids in ``skip_client_ids`` are left in",
    "+_audit_contained()",
    "+_audit_contained()",
    "+_cancelled, list_ok = cancel_jv_orders_for_symbol(trade, symbol)",
    "+_cancelled, list_ok = cancel_jv_orders_for_symbol(trade, symbol, skip_client_ids=_load)",
    "+_log_write(",
    "+_warn(exc)",
    "+_warn(exc)",
    "+_warn(exc)",
    "+``([], False)``. The caller logs that failure with the cause class name.",
    "+``QuickSweepReadError`` from the callable cancels nothing and returns",
    "+active = False",
    "+active = quick_sweep_exemption_on(conn)",
    "+active = quick_sweep_exemption_on(conn)",
    "+active = quick_sweep_exemption_on(conn)",
    "+active = quick_sweep_exemption_on(conn)",
    "+all_ok = False",
    "+cancel_jv_orders_for_symbol(trade, symbol)",
    "+cancel_jv_orders_for_symbol(trade, symbol, skip_client_ids=_load_premarket)",
    "+client_order_id=None,",
    "+conn,",
    "+continue",
    "+def _audit_contained() -> None:",
    "+def _load() -> frozenset[str]:",
    "+def _load() -> frozenset[str]:",
    "+def _load_flat() -> frozenset[str]:",
    "+def _load_premarket() -> frozenset[str]:",
    "+def _orphan_source(symbol: str) -> Callable[[], frozenset[str]]:",
    "+def _resolve_skip(",
    "+def _warn(exc: QuickSweepReadError) -> None:",
    "+else:",
    "+else:",
    "+else:",
    "+else:",
    "+else:",
    "+else:",
    "+else:",
    '+endpoint="/fapi/v1/openAlgoOrders",',
    "+except Exception as exc:  # noqa: BLE001",
    "+except Exception as exc:  # noqa: BLE001",
    "+except Exception as exc:  # noqa: BLE001 — read-fail audit must not escape",
    "+except Exception:  # noqa: BLE001",
    "+except Exception:  # noqa: BLE001",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError as exc:",
    "+except QuickSweepReadError:",
    "+exempt = quick_sweep_exempt_ids(conn, symbol=symbol)",
    "+exempt,",
    "+exempt: frozenset[str] = frozenset()",
    "+exempt_ids = None",
    "+exempt_ids = _resolve_skip(skip_client_ids)",
    "+for cid in without_exempt_ids(",
    "+from jarvise_assist.quick_live.main_sweep import (",
    "+from jarvise_assist.quick_live.main_sweep import (",
    "+ids (so a reopened position's new protection is not wiped). ``skip_client_ids``",
    "+ids = []",
    "+ids, _ok = cancel_jv_orders_for_symbol(",
    "+ids, _ok = cancel_jv_orders_for_symbol(trade, sym)",
    "+ids: list[str] = []",
    "+if active:",
    "+if active:",
    "+if active:",
    "+if active:",
    "+if active:",
    "+if exempt_ids and cid in exempt_ids:",
    "+if not callable(source):",
    "+if not jv_ok:",
    "+if not read_failed and not list_ok:",
    "+if not read_failed:",
    "+if read_failed:",
    "+if source is None:",
    "+if type(resolved) is not frozenset:",
    "+if type(source) is frozenset:",
    "+in the exempt set is not cancelled. The set is read after the exchange",
    "+intent_id=intent_id,",
    "+is not applied on that path.",
    "+jv_failed = True",
    "+jv_failed = True",
    "+jv_ids = []",
    "+jv_ids, jv_ok = cancel_jv_orders_for_symbol(",
    "+jv_ids, jv_ok = cancel_jv_orders_for_symbol(trade, symbol)",
    "+list and again before the direct cancels. A failed Quick read cancels nothing.",
    "+list_failed = True",
    '+logger.exception("orphan jv- cancel failed for %s", sym)',
    '+logger.exception("watch jv- cancel failed for %s", symbol)',
    '+logger.warning("orphan jv- cancel failed for %s: %s", sym, exc.cause_type)',
    '+logger.warning("orphan jv- cancel failed for %s: %s", symbol, exc.cause_type)',
    '+logger.warning("orphan list cancel failed %s: %s", symbol, exc.cause_type)',
    '+logger.warning("orphan list cancel failed %s: %s", symbol, type(exc).__name__)',
    '+logger.warning("orphan list cancel failed %s: %s", symbol, type(exc).__name__)',
    '+logger.warning("pre-market jv- cancel failed %s: %s", symbol, exc.cause_type)',
    '+logger.warning("pre-market jv- cancel failed %s: %s", symbol, exc.cause_type)',
    '+logger.warning("pre-market jv- cancel failed %s: %s", symbol, type(exc).__name__)',
    '+logger.warning("watch jv- cancel failed for %s: %s", symbol, exc.cause_type)',
    '+logger.warning("watch jv- cancel failed for %s: %s", symbol, exc.cause_type)',
    "+loop. ``None`` and an empty set cancel the same ids. A",
    "+nonlocal read_failed",
    "+one. The callable runs after ``open_algo_orders`` and before the cancel",
    "+place. The value may be a frozenset or a zero-arg callable that returns",
    "+quick_sweep_exempt_ids,",
    "+quick_sweep_exempt_ids,",
    "+quick_sweep_exemption_on,",
    "+quick_sweep_exemption_on,",
    "+raise",
    "+raise",
    "+raise",
    "+raise",
    '+raise TypeError("skip_client_ids")',
    '+raise TypeError("skip_client_ids")',
    "+read_failed = False",
    "+read_failed = True",
    "+read_failed = True",
    "+resolved = source()",
    "+return False",
    "+return False",
    "+return None",
    "+return [], False",
    "+return _load",
    "+return quick_sweep_exempt_ids(conn, symbol=symbol)",
    "+return quick_sweep_exempt_ids(conn, symbol=symbol)",
    "+return quick_sweep_exempt_ids(conn, symbol=symbol)",
    "+return quick_sweep_exempt_ids(conn, symbol=symbol)",
    "+return resolved",
    "+return source",
    "+skip_client_ids: frozenset[str] | Callable[[], frozenset[str]] | None = None,",
    "+sl0/sl1 use the same ``jv-{12}-slot`` shape as Quick planned ids, so an id",
    "+source: frozenset[str] | Callable[[], frozenset[str]] | None,",
    '+step="orphan_cancel",',
    "+trade, sym, skip_client_ids=_orphan_source(sym)",
    "+trade, symbol, skip_client_ids=_load_flat",
    "+try:",
    "+try:",
    "+try:",
    "+try:",
    "+try:",
    "+try:",
    "+try:",
    "+try:",
    "+try:",
    "+try:",
    "+try:",
    "+without_exempt_ids,",
    '-"""List-cancel jv- orders, then always try sl0/sl1 by clientAlgoId. True when all ok."""',
    "-# this tick's open_keys). Keep cancel_jv_orders_for_symbol unchanged.",
    "-_cancelled, list_ok = cancel_jv_orders_for_symbol(trade, symbol)",
    "-all_ok = False",
    "-cancel_jv_orders_for_symbol(trade, symbol)",
    "-cid = client_order_id(intent_id, tag)",
    "-except Exception as exc:  # noqa: BLE001",
    "-except Exception as exc:  # noqa: BLE001",
    "-except Exception:  # noqa: BLE001",
    "-except Exception:  # noqa: BLE001",
    '-for tag in ("sl0", "sl1"):',
    "-ids (so a reopened position's new protection is not wiped).",
    "-ids = []",
    "-ids, _ok = cancel_jv_orders_for_symbol(trade, sym)",
    "-if not jv_ok:",
    "-if not list_ok:",
    "-jv_failed = True",
    "-jv_ids, jv_ok = cancel_jv_orders_for_symbol(trade, symbol)",
    "-list_failed = True",
    '-logger.exception("orphan jv- cancel failed for %s", sym)',
    '-logger.exception("watch jv- cancel failed for %s", symbol)',
    '-logger.warning("orphan list cancel failed %s: %s", symbol, type(exc).__name__)',
    '-logger.warning("pre-market jv- cancel failed %s: %s", symbol, type(exc).__name__)',
)


def _snapshot_diff(extra: tuple[str, ...] = ()) -> str:
    """Diff text whose changed lines are the snapshot, plus ``extra`` raw lines."""
    parts = [
        "diff --git a/src/jarvise_assist/execute.py b/src/jarvise_assist/execute.py",
        "--- a/src/jarvise_assist/execute.py",
        "+++ b/src/jarvise_assist/execute.py",
        "@@ -1 +1 @@ def cancel_jv_orders_for_symbol(",
    ]
    for item in EXPECTED_SWEEP_LINES:
        parts.append(item[0] + item[1:])
    if extra:
        parts.append("@@ -238 +238 @@ def _cleanup_flat_symbol_leftovers(")
        parts.extend(extra)
    return "\n".join(parts) + "\n"


def test_sweep_files_match_exemption_snapshot() -> None:
    """execute.py and watch.py differ from origin/main only by these lines."""
    ref = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/main"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if ref.returncode != 0:
        pytest.skip("origin/main ref is not available in this checkout")
    diff = subprocess.run(
        ["git", "diff", "-U0", "origin/main", "--", *SWEEP_LOCKED],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert changed_sweep_lines(diff.stdout) == list(EXPECTED_SWEEP_LINES)


def test_diff_headers_and_context_are_not_changed_lines() -> None:
    text = (
        "diff --git a/x b/x\n"
        "index 111..222 100644\n"
        "--- a/x\n"
        "+++ b/x\n"
        "@@ -1 +1 @@ def cancel_jv_orders_for_symbol(\n"
        " context\n"
        "+added\n"
        "-removed\n"
    )
    assert changed_sweep_lines(text) == ["+added", "-removed"]


def test_snapshot_diff_matches_expected_lines() -> None:
    assert changed_sweep_lines(_snapshot_diff()) == list(EXPECTED_SWEEP_LINES)


def test_unrelated_exempt_edit_is_rejected() -> None:
    diff = _snapshot_diff(("+                qty = qty * 100  # exempt",))
    got = changed_sweep_lines(diff)
    assert "+qty = qty * 100  # exempt" in got
    assert got != list(EXPECTED_SWEEP_LINES)


def test_disabling_owner_read_failed_is_rejected() -> None:
    diff = _snapshot_diff(
        (
            "-                if owner.read_failed:",
            "-                    read_failed = True",
            "+                if False:",
        )
    )
    got = changed_sweep_lines(diff)
    assert "-if owner.read_failed:" in got
    assert "-read_failed = True" in got
    assert "+if False:" in got
    assert got != list(EXPECTED_SWEEP_LINES)


def test_added_line_outside_snapshot_is_rejected() -> None:
    diff = _snapshot_diff(("+    outside_snapshot = 1",))
    got = changed_sweep_lines(diff)
    assert "+outside_snapshot = 1" in got
    assert got != list(EXPECTED_SWEEP_LINES)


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
