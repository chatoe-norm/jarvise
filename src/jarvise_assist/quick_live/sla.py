"""Pure SLA bounds for the Quick protection lane. No I/O.

The page count is ``quick_trades_max_pages`` (the guard lane). The ledger key
``quick_ledger_trade_pages_max`` is not an input.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from jarvise_assist.quick_live.settings_inert import inert_int, parse_stored_inert

_MS = 1000

# Writes of these keys re-check the guard invariants. Other keys do not.
GUARD_WRITE_KEYS: frozenset[str] = frozenset(
    {
        "quick_restore_max_parallel",
        "quick_guard_pass_reserve",
        "quick_guard_parallel",
        "quick_reread_budget_s",
        "quick_guard_symbol_budget_s",
        "quick_trades_max_pages",
        "quick_guard_read_timeout_s",
        "quick_guard_interval_s",
        "quick_guard_interval_max_s",
        "quick_dispatch_horizon_s",
        "quick_write_recv_window_ms",
        "quick_max_clock_skew_ms",
        "quick_fence_margin_ms",
        "quick_max_concurrent",
        "quick_id_resolve_budget_s",
        "quick_guard_grace_s",
        "quick_protect_write_budget_s",
        "quick_verify_reads",
        "quick_verify_gap_ms",
        "quick_sla_detect_s",
        "quick_sla_restore_s",
        "quick_sla_crash_s",
        "quick_guard_lease_s",
        "quick_takeover_budget_s",
        "quick_db_busy_ms",
    }
)


@dataclass(frozen=True)
class SlaInputs:
    """Numbers the §3.5.9 formulas read. Pages are the guard-lane key."""

    interval_s: int
    parallel: int
    symbol_budget_s: int
    read_timeout_s: int
    trades_max_pages: int
    id_resolve_budget_s: int
    db_busy_ms: int
    grace_s: int
    reread_budget_s: int
    protect_write_budget_s: int
    verify_reads: int
    verify_gap_ms: int
    lease_s: int
    takeover_budget_s: int
    horizon_s: int
    sla_detect_s: int
    sla_restore_s: int
    sla_crash_s: int
    max_concurrent: int
    restore_max_parallel: int
    pass_reserve: int
    interval_max_s: int
    write_recv_window_ms: int
    max_clock_skew_ms: int
    fence_margin_ms: int


@dataclass(frozen=True)
class SlaBounds:
    """One N. Seconds are whole seconds, rounded up from the millisecond sum."""

    n: int
    waves: int
    t_detect_s: int
    t_restore_s: int
    t_crash_s: int
    feasible: bool
    gap_pass_ms: int


def _stored_int(overrides: Mapping[str, str], key: str) -> int:
    if key not in overrides:
        return inert_int(key)
    parsed = parse_stored_inert(key, overrides[key])
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


def load_sla_inputs(overrides: Mapping[str, str] | None = None) -> SlaInputs:
    """Merge registry defaults with override text. Unknown keys are ignored."""
    raw = overrides or {}
    return SlaInputs(
        interval_s=_stored_int(raw, "quick_guard_interval_s"),
        parallel=_stored_int(raw, "quick_guard_parallel"),
        symbol_budget_s=_stored_int(raw, "quick_guard_symbol_budget_s"),
        read_timeout_s=_stored_int(raw, "quick_guard_read_timeout_s"),
        trades_max_pages=_stored_int(raw, "quick_trades_max_pages"),
        id_resolve_budget_s=_stored_int(raw, "quick_id_resolve_budget_s"),
        db_busy_ms=_stored_int(raw, "quick_db_busy_ms"),
        grace_s=_stored_int(raw, "quick_guard_grace_s"),
        reread_budget_s=_stored_int(raw, "quick_reread_budget_s"),
        protect_write_budget_s=_stored_int(raw, "quick_protect_write_budget_s"),
        verify_reads=_stored_int(raw, "quick_verify_reads"),
        verify_gap_ms=_stored_int(raw, "quick_verify_gap_ms"),
        lease_s=_stored_int(raw, "quick_guard_lease_s"),
        takeover_budget_s=_stored_int(raw, "quick_takeover_budget_s"),
        horizon_s=_stored_int(raw, "quick_dispatch_horizon_s"),
        sla_detect_s=_stored_int(raw, "quick_sla_detect_s"),
        sla_restore_s=_stored_int(raw, "quick_sla_restore_s"),
        sla_crash_s=_stored_int(raw, "quick_sla_crash_s"),
        max_concurrent=_stored_int(raw, "quick_max_concurrent"),
        restore_max_parallel=_stored_int(raw, "quick_restore_max_parallel"),
        pass_reserve=_stored_int(raw, "quick_guard_pass_reserve"),
        interval_max_s=_stored_int(raw, "quick_guard_interval_max_s"),
        write_recv_window_ms=_stored_int(raw, "quick_write_recv_window_ms"),
        max_clock_skew_ms=_stored_int(raw, "quick_max_clock_skew_ms"),
        fence_margin_ms=_stored_int(raw, "quick_fence_margin_ms"),
    )


def load_sla_inputs_conn(conn: sqlite3.Connection) -> SlaInputs:
    from jarvise_assist.quick_live.repo import inert_overrides

    return load_sla_inputs(inert_overrides(conn))


def _ceil_s(ms: int) -> int:
    return (ms + _MS - 1) // _MS


def sla_bounds(settings: SlaInputs, n: int) -> SlaBounds:
    """``T_detect``, ``T_restore``, and ``T_crash_detect`` for ``n`` symbols.

    ``P`` is ``quick_guard_parallel``. The pass is reads only. ``n`` below 1
    is refused. ``parallel`` below 1 is treated as infeasible.
    """
    if type(n) is not int or n < 1:
        raise ValueError("n")
    if settings.parallel < 1:
        return SlaBounds(
            n,
            0,
            settings.sla_detect_s + 1,
            settings.sla_restore_s + 1,
            settings.sla_crash_s + 1,
            False,
            0,
        )
    waves = (n + settings.parallel - 1) // settings.parallel
    wave_ms = (
        settings.symbol_budget_s * _MS
        + settings.trades_max_pages * settings.read_timeout_s * _MS
        + settings.id_resolve_budget_s * _MS
    )
    pass_ms = waves * wave_ms
    gap_ms = max(settings.interval_s * _MS, pass_ms)
    detect_ms = (
        gap_ms + pass_ms + settings.db_busy_ms + settings.grace_s * _MS + settings.reread_budget_s * _MS
    )
    verify_ms = (
        settings.verify_reads * settings.read_timeout_s * _MS
        + (settings.verify_reads - 1) * settings.verify_gap_ms
    )
    restore_ms = detect_ms + settings.protect_write_budget_s * _MS + verify_ms
    crash_ms = (
        settings.lease_s * _MS + settings.takeover_budget_s * _MS + settings.horizon_s * _MS + detect_ms
    )
    detect_s = _ceil_s(detect_ms)
    restore_s = _ceil_s(restore_ms)
    crash_s = _ceil_s(crash_ms)
    feasible = (
        detect_s <= settings.sla_detect_s
        and restore_s <= settings.sla_restore_s
        and crash_s <= settings.sla_crash_s
    )
    return SlaBounds(n, waves, detect_s, restore_s, crash_s, feasible, gap_ms + pass_ms)


def max_feasible_n(settings: SlaInputs, *, limit: int = 32) -> int:
    """Largest N whose three bounds sit inside the thresholds. ``0`` when N=1 does not."""
    found = 0
    upper = limit if limit > 0 else 0
    for n in range(1, upper + 1):
        if not sla_bounds(settings, n).feasible:
            break
        found = n
    return found


def guard_invariant_reasons(overrides: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Stable reason codes. Empty means the merged settings satisfy the guard rules."""
    settings = load_sla_inputs(overrides)
    reasons: list[str] = []
    if settings.restore_max_parallel + settings.pass_reserve > settings.parallel:
        reasons.append("parallel_reserve")
    if (
        settings.reread_budget_s
        < settings.symbol_budget_s + settings.trades_max_pages * settings.read_timeout_s
    ):
        reasons.append("reread_budget")
    if settings.interval_s > settings.interval_max_s:
        reasons.append("interval_max")
    if settings.symbol_budget_s < settings.read_timeout_s:
        reasons.append("symbol_budget")
    horizon_need = settings.write_recv_window_ms + _MS + settings.max_clock_skew_ms + settings.fence_margin_ms
    if settings.horizon_s * _MS < horizon_need:
        reasons.append("dispatch_horizon")
    if max_feasible_n(settings) < settings.max_concurrent:
        reasons.append("feasibility")
    return tuple(reasons)


def require_guard_invariants(key: str, overrides: Mapping[str, str]) -> None:
    """Raise ``ValueError`` when ``key`` is a guard input and the merge breaks a rule.

    Other keys return without reading the formulas. The message starts with
    ``guard_invariant``. A spread-threshold key runs the spread ceiling check
    first; that message starts with ``spread_invariant``.
    """
    from jarvise_assist.quick_live.quote import require_spread_invariants

    require_spread_invariants(key, overrides)
    if key not in GUARD_WRITE_KEYS:
        return
    reasons = guard_invariant_reasons(overrides)
    if reasons:
        raise ValueError("guard_invariant:" + ",".join(reasons))
