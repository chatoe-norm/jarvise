"""SLA pins and guard-write invariants. No socket."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect

from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.sla import load_sla_inputs, max_feasible_n, sla_bounds

pytestmark = pytest.mark.usefixtures("_no_socket")

_WALL = 1_000_000


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def test_default_bounds_match_the_table() -> None:
    settings = load_sla_inputs()
    for n in (2, 4):
        bounds = sla_bounds(settings, n)
        assert (bounds.t_detect_s, bounds.t_restore_s, bounds.t_crash_s) == (40, 54, 65)
        assert bounds.feasible is True
    five = sla_bounds(settings, 5)
    assert (five.t_detect_s, five.t_restore_s, five.t_crash_s) == (62, 76, 87)
    assert five.feasible is False
    assert max_feasible_n(settings) == 4


def test_default_guard_rejects_a_fifth_concurrent_symbol() -> None:
    from jarvise_assist.quick_live.sla import require_guard_invariants

    require_guard_invariants("quick_max_concurrent", {"quick_max_concurrent": "4"})
    with pytest.raises(ValueError, match="guard_invariant:feasibility"):
        require_guard_invariants("quick_max_concurrent", {"quick_max_concurrent": "5"})


def test_ledger_page_key_is_not_an_sla_input() -> None:
    base = sla_bounds(load_sla_inputs(), 2)
    changed = sla_bounds(load_sla_inputs({"quick_ledger_trade_pages_max": "50"}), 2)
    assert (changed.t_detect_s, changed.t_restore_s, changed.t_crash_s) == (
        base.t_detect_s,
        base.t_restore_s,
        base.t_crash_s,
    )
    source = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live" / "sla.py"
    text = source.read_text(encoding="utf-8")
    assert '_stored_int(raw, "quick_ledger_trade_pages_max")' not in text
    assert "quick_trades_max_pages" in text


def test_parallel_reserve_refuses_the_write(tmp_path: Path) -> None:
    conn = connect(tmp_path, "parallel.db")
    try:
        with pytest.raises(ValueError, match="guard_invariant:parallel_reserve"):
            set_inert_override(conn, "quick_guard_parallel", 1, _WALL)
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key='quick_guard_parallel'"
        ).fetchone()
        assert row is None
    finally:
        conn.close()


def test_reread_interval_budget_horizon_and_feasibility(tmp_path: Path) -> None:
    conn = connect(tmp_path, "invariants.db")
    try:
        with pytest.raises(ValueError, match="guard_invariant:reread_budget"):
            set_inert_override(conn, "quick_reread_budget_s", 9, _WALL)
        assert set_inert_override(conn, "quick_guard_interval_max_s", 10, _WALL).ok
        with pytest.raises(ValueError, match="guard_invariant:interval_max"):
            set_inert_override(conn, "quick_guard_interval_s", 11, _WALL)
        with pytest.raises(ValueError, match="guard_invariant:symbol_budget"):
            set_inert_override(conn, "quick_guard_symbol_budget_s", 2, _WALL)
        with pytest.raises(ValueError, match="guard_invariant:dispatch_horizon"):
            set_inert_override(conn, "quick_dispatch_horizon_s", 2, _WALL)
        with pytest.raises(ValueError, match="guard_invariant:feasibility"):
            set_inert_override(conn, "quick_sla_detect_s", 10, _WALL)
        assert set_inert_override(conn, "quick_ledger_trade_pages_max", 50, _WALL).ok
        stored = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key='quick_guard_symbol_budget_s'"
        ).fetchone()
        assert stored is None
    finally:
        conn.close()


def test_existing_extreme_writes_still_store(tmp_path: Path) -> None:
    conn = connect(tmp_path, "extremes.db")
    try:
        assert set_inert_override(conn, "quick_fence_margin_ms", 1000, _WALL).ok
        assert set_inert_override(conn, "quick_db_busy_ms", 4000, _WALL).ok
        with pytest.raises(ValueError, match="lease invariant"):
            set_inert_override(conn, "quick_takeover_budget_s", 15, _WALL)
    finally:
        conn.close()


def test_lease_that_makes_the_current_n_infeasible_is_refused(tmp_path: Path) -> None:
    conn = connect(tmp_path, "lease.db")
    try:
        with pytest.raises(ValueError, match="guard_invariant:feasibility"):
            set_inert_override(conn, "quick_guard_lease_s", 120, _WALL)
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key='quick_guard_lease_s'"
        ).fetchone()
        assert row is None
    finally:
        conn.close()


def test_restart_cap_cannot_sit_below_the_base(tmp_path: Path) -> None:
    conn = connect(tmp_path, "backoff.db")
    try:
        assert set_inert_override(conn, "quick_monitor_restart_backoff_s", 20, _WALL).ok
        with pytest.raises(ValueError, match="guard_invariant:restart_backoff"):
            set_inert_override(conn, "quick_monitor_restart_backoff_max_s", 10, _WALL)
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key='quick_monitor_restart_backoff_max_s'"
        ).fetchone()
        assert row is None
    finally:
        conn.close()
