"""PR-7a pure risk policy. No database and no network."""

from __future__ import annotations

import ast
import logging
from collections import namedtuple
from dataclasses import fields, replace
from datetime import UTC, datetime
from decimal import Context, Decimal, DefaultContext, InvalidOperation, localcontext
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from jarvise_assist.quick_live import policy as policy_module
from jarvise_assist.quick_live.policy import (
    POLICY_DECIMAL_PREC,
    REFUSAL_ORDER,
    UNMAPPED_SYMBOL_ACTION,
    PolicyDecision,
    PolicyInput,
    PolicySettings,
    cap_u,
    classify_trade,
    concurrency_blocks,
    consecutive_losses,
    cost_margin_c,
    day_cap_blocks,
    day_cap_blocks_usdt,
    day_window,
    evaluate,
    group_blocks,
    load_policy_settings,
    max_consecutive_losses,
    streak_locked,
    validate_invariants,
)
from jarvise_assist.quick_live.settings_inert import INVARIANT_KEYS, POLICY_KEYS

_BANGKOK = ZoneInfo("Asia/Bangkok")
_MIN_R = Decimal("0.1")
_RISK = Decimal("0.5")
_FEE = Decimal(6)


def _bkk(year: int, month: int, day: int, hour: int, minute: int, second: int = 0, millis: int = 0) -> int:
    moment = datetime(year, month, day, hour, minute, second, millis * 1000, tzinfo=_BANGKOK)
    return int(moment.timestamp() * 1000)


def _settings(**overrides: str):
    return load_policy_settings(overrides or None)


def _input(**kwargs: object) -> PolicyInput:
    now = _bkk(2026, 12, 8, 12, 0)
    data: dict[str, object] = {
        "settings": _settings(),
        "risk_pct_frozen": _RISK,
        "fee_bps_per_side": _FEE,
        "same_side_cap": 2,
        "now_ms": now,
        "symbol": "BTCUSDT",
        "side": "long",
        "proposed_u": Decimal(1),
        "gross_loss_u": Decimal(0),
        "open_exposure_u": Decimal(0),
        "held_slots": 0,
        "open_positions": (),
        "closed_trades": (),
        "reenable_baseline_ms": 0,
    }
    data.update(kwargs)
    return PolicyInput(**data)  # type: ignore[arg-type]


def _import_roots() -> set[str]:
    path = policy_module.__file__
    assert path is not None
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            roots.add(node.module.split(".", 1)[0])
    return roots


def test_policy_module_imports_no_io() -> None:
    banned = {"sqlite3", "os", "socket", "requests", "httpx", "urllib", "jarvise_ingest"}
    assert _import_roots().isdisjoint(banned)
    doc = " ".join((policy_module.__doc__ or "").split())
    assert "does not read a database" in doc or "Nothing here reads a database" in doc
    assert "Hand Quick" in doc
    assert "PR-7b" in doc
    assert "Any exception means refuse" in doc
    assert "POLICY_DECIMAL_PREC" in doc
    assert "type name" in doc
    assert "must persist the lock" in doc
    assert "one ledger read" in doc
    assert "separate check" in doc
    assert "reenable_baseline_ms" in doc
    assert UNMAPPED_SYMBOL_ACTION == "refuse"
    assert REFUSAL_ORDER == (
        "policy_invalid",
        "unmapped_symbol",
        "streak_lock",
        "max_concurrent",
        "group_cap",
        "day_cap",
    )


def test_invariant_keys_match_the_write_check() -> None:
    """The write refusal and validate_invariants read the same key set."""
    from jarvise_assist.quick_live.repo import _require_policy_invariants
    from jarvise_assist.quick_live.settings_inert import INVARIANT_KEY_SET

    assert set(INVARIANT_KEYS) == INVARIANT_KEY_SET
    assert INVARIANT_KEY_SET == {
        "quick_day_loss_cap_r",
        "quick_day_loss_cap_pct",
        "quick_cap_tol_pct",
        "quick_max_concurrent",
        "quick_cost_notional_per_u",
        "quick_funding_horizon_h",
        "quick_funding_est_bps_per_8h",
    }
    assert "INVARIANT_KEY_SET" in inspect_source(_require_policy_invariants)


def inspect_source(fn: object) -> str:
    import inspect

    return inspect.getsource(fn)


def test_fee_30_margin_fails_when_fee_6_passes() -> None:
    """At fee 6 bps and the default tolerance a percent of 2 passes. Fee 30 does not."""
    settings = _settings(quick_day_loss_cap_pct="2")
    risk = Decimal(1)
    assert validate_invariants(settings, risk, Decimal(6)) == ()
    assert validate_invariants(settings, risk, Decimal(30)) == ("cap_margin",)


def test_cost_margin_at_defaults_is_the_spec_figure() -> None:
    settings = _settings()
    assert cost_margin_c(settings, _FEE) == Decimal("0.013")
    # Worked example (realised -10, signed fee -1, net -11) is a ledger segment.
    # c tracks the fee setting, not that USDT commission.
    assert cost_margin_c(settings, Decimal(7)) == Decimal("0.015")
    room = Decimal(2) * Decimal("1.02")
    assert day_cap_blocks(Decimal(0), Decimal(0), room, Decimal(2), Decimal(2)) is False
    unit = Decimal("0.70")
    tie = day_cap_blocks_usdt(
        Decimal("3.989"),
        Decimal(0),
        Decimal("0.13"),
        unit,
        Decimal(200),
        Decimal(0),
        Decimal(2),
        Decimal(2),
    )
    over = day_cap_blocks_usdt(
        Decimal("3.990"),
        Decimal(0),
        Decimal("0.13"),
        unit,
        Decimal(200),
        Decimal(0),
        Decimal(2),
        Decimal(2),
    )
    assert tie is False
    assert over is True


def test_defaults_pass_both_invariants() -> None:
    settings = _settings()
    assert cap_u(settings, _RISK) == Decimal(2)
    assert validate_invariants(settings, _RISK, _FEE) == ()
    limit = cap_u(settings, _RISK)
    assert limit is not None
    left = limit * Decimal("1.02")
    right = Decimal(2) * (Decimal(1) + Decimal("0.013"))
    assert left == Decimal("2.04")
    assert right == Decimal("2.026")
    assert left >= right


@pytest.mark.parametrize(
    ("overrides", "risk", "expected"),
    [
        ({"quick_day_loss_cap_pct": "0"}, _RISK, Decimal(2)),
        ({"quick_day_loss_cap_r": "0"}, _RISK, Decimal(2)),
        ({}, _RISK, Decimal(2)),
        ({"quick_day_loss_cap_r": "1"}, _RISK, Decimal(1)),
        ({"quick_day_loss_cap_pct": "0.5"}, _RISK, Decimal(1)),
        ({"quick_day_loss_cap_r": "4", "quick_day_loss_cap_pct": "1.0"}, Decimal(1), Decimal(1)),
    ],
)
def test_cap_matrix_enabled_legs(overrides: dict[str, str], risk: Decimal, expected: Decimal) -> None:
    assert cap_u(_settings(**overrides), risk) == expected


def test_both_legs_off_has_no_cap_and_never_blocks() -> None:
    settings = _settings(quick_day_loss_cap_r="0", quick_day_loss_cap_pct="0")
    assert cap_u(settings, _RISK) is None
    assert day_cap_blocks(Decimal(100), Decimal(100), Decimal(100), None, Decimal(2)) is False
    assert validate_invariants(settings, _RISK, _FEE) == ()


def test_tolerance_tie_is_admitted_and_just_over_is_refused() -> None:
    cap = Decimal(2)
    tol = Decimal(2)
    room = cap * (Decimal(1) + tol / Decimal(100))
    assert room == Decimal("2.04")
    assert day_cap_blocks(Decimal(0), Decimal(0), room, cap, tol) is False
    assert day_cap_blocks(Decimal(1), Decimal(1), Decimal("0.04"), cap, tol) is False
    assert day_cap_blocks(Decimal(0), Decimal(0), room + Decimal("0.0000001"), cap, tol) is True
    assert day_cap_blocks(Decimal("2.04"), Decimal(0), Decimal(0), cap, tol) is False
    assert day_cap_blocks(Decimal("2.05"), Decimal(0), Decimal(0), cap, tol) is True


@pytest.mark.parametrize(
    ("gross", "exposure", "proposed", "cap", "tol"),
    [
        (Decimal("-0.1"), Decimal(0), Decimal(0), Decimal(2), Decimal(2)),
        (Decimal(0), Decimal("-1"), Decimal(0), None, Decimal(0)),
        (Decimal(0), Decimal(0), Decimal("-1"), Decimal(2), Decimal(2)),
        (Decimal(0), Decimal(0), Decimal(0), Decimal("-1"), Decimal(0)),
        (Decimal(0), Decimal(0), Decimal(0), Decimal(2), Decimal("-1")),
    ],
)
def test_day_cap_rejects_negative_inputs(
    gross: Decimal,
    exposure: Decimal,
    proposed: Decimal,
    cap: Decimal | None,
    tol: Decimal,
) -> None:
    with pytest.raises(ValueError):
        day_cap_blocks(gross, exposure, proposed, cap, tol)


@pytest.mark.parametrize(
    ("overrides", "reasons"),
    [
        ({"quick_cap_tol_pct": "0"}, ("cap_margin",)),
        ({"quick_max_concurrent": "5"}, ("cap_below_concurrent", "cap_margin")),
        (
            {
                "quick_day_loss_cap_pct": "0",
                "quick_day_loss_cap_r": "1.99",
                "quick_cap_tol_pct": "10",
            },
            ("cap_below_concurrent",),
        ),
    ],
)
def test_invariants_reject_violating_combos(overrides: dict[str, str], reasons: tuple[str, ...]) -> None:
    assert validate_invariants(_settings(**overrides), _RISK, _FEE) == reasons


@pytest.mark.parametrize("risk", [Decimal(0), Decimal("-0.1")])
def test_non_positive_risk_is_invalid(risk: Decimal) -> None:
    settings = _settings()
    with pytest.raises(ValueError, match="risk_pct_frozen"):
        cap_u(settings, risk)
    assert validate_invariants(settings, risk, _FEE) == ("risk_pct_frozen",)
    off = _settings(quick_day_loss_cap_r="0", quick_day_loss_cap_pct="0")
    with pytest.raises(ValueError, match="risk_pct_frozen"):
        cap_u(off, risk)


@pytest.mark.parametrize(
    ("when", "reset", "day_id", "start_clock"),
    [
        ((2026, 12, 8, 23, 59), "00:00", "2026-12-08", (2026, 12, 8, 0, 0)),
        ((2026, 12, 8, 0, 0), "00:00", "2026-12-08", (2026, 12, 8, 0, 0)),
        ((2026, 12, 8, 0, 1), "00:00", "2026-12-08", (2026, 12, 8, 0, 0)),
        ((2026, 12, 9, 0, 0), "00:00", "2026-12-09", (2026, 12, 9, 0, 0)),
        ((2026, 12, 8, 7, 29), "07:30", "2026-12-07", (2026, 12, 7, 7, 30)),
        ((2026, 12, 8, 7, 30), "07:30", "2026-12-08", (2026, 12, 8, 7, 30)),
        ((2026, 12, 8, 23, 59), "07:30", "2026-12-08", (2026, 12, 8, 7, 30)),
    ],
)
def test_day_window_around_the_reset(
    when: tuple[int, int, int, int, int],
    reset: str,
    day_id: str,
    start_clock: tuple[int, int, int, int, int],
) -> None:
    now = _bkk(*when)
    got_id, start, end = day_window(now, reset)
    assert got_id == day_id
    assert start == _bkk(*start_clock)
    assert start <= now < end
    assert end - start == 24 * 60 * 60 * 1000
    again_id, again_start, _again_end = day_window(end, reset)
    assert again_start == end
    assert again_id != day_id
    still_id, _still_start, _still_end = day_window(end - 1, reset)
    assert still_id == day_id


def test_day_window_millisecond_before_0730() -> None:
    almost = _bkk(2026, 12, 8, 7, 29, 59, 999)
    day_id, start, end = day_window(almost, "07:30")
    assert day_id == "2026-12-07"
    assert start == _bkk(2026, 12, 7, 7, 30)
    assert almost < end
    on_reset = _bkk(2026, 12, 8, 7, 30)
    assert day_window(on_reset, "07:30")[0] == "2026-12-08"
    assert datetime.fromtimestamp(start / 1000, tz=UTC).astimezone(_BANGKOK).hour == 7


@pytest.mark.parametrize(
    ("net", "band", "kind"),
    [
        (Decimal("-0.1"), _MIN_R, "loss"),
        (Decimal("-1"), _MIN_R, "loss"),
        (Decimal("-0.099"), _MIN_R, "flat"),
        (Decimal(0), _MIN_R, "flat"),
        (Decimal("0.099"), _MIN_R, "flat"),
        (Decimal("0.1"), _MIN_R, "win"),
        (Decimal(0), Decimal(0), "flat"),
        (Decimal("-0.01"), Decimal(0), "loss"),
        (Decimal("0.01"), Decimal(0), "win"),
    ],
)
def test_classify_trade(net: Decimal, band: Decimal, kind: str) -> None:
    assert classify_trade(net, band) == kind


@pytest.mark.parametrize(
    ("trades", "day_start", "baseline", "expected"),
    [
        (((10, Decimal("-0.1")), (11, Decimal("-0.1"))), 0, 0, 2),
        (((10, Decimal("-0.1")), (11, Decimal("0.1")), (12, Decimal("-0.1"))), 0, 0, 1),
        (((10, Decimal("-0.1")), (11, Decimal(0)), (12, Decimal("-0.1"))), 0, 0, 2),
        (((10, Decimal("-0.1")), (20, Decimal("-0.1"))), 15, 0, 1),
        (((10, Decimal("-0.1")), (20, Decimal("-0.1"))), 0, 15, 1),
        (((100, Decimal("-0.1")),), 100, 0, 1),
        (((99, Decimal("-0.1")),), 100, 0, 0),
        (((2, Decimal("-0.1")), (1, Decimal("0.1"))), 0, 0, 1),
    ],
)
def test_consecutive_losses(
    trades: tuple[tuple[int, Decimal], ...],
    day_start: int,
    baseline: int,
    expected: int,
) -> None:
    assert (
        consecutive_losses(trades, day_start_ms=day_start, reenable_baseline_ms=baseline, min_r=_MIN_R)
        == expected
    )


@pytest.mark.parametrize(
    ("count", "limit", "locked"),
    [(2, 2, True), (1, 2, False), (0, 2, False), (5, 0, False), (0, 0, False)],
)
def test_streak_locked(count: int, limit: int, locked: bool) -> None:
    assert streak_locked(count, limit) is locked


def test_streak_off_does_not_block_evaluate() -> None:
    now = _bkk(2026, 12, 8, 12, 0)
    _day_id, start, _end = day_window(now, "00:00")
    decision = evaluate(
        _input(
            settings=_settings(quick_max_consec_losses="0"),
            now_ms=now,
            closed_trades=((start, Decimal("-1")), (start + 1, Decimal("-1")), (start + 2, Decimal("-1"))),
        )
    )
    assert decision.ok is True
    assert decision.reason == ""


@pytest.mark.parametrize(
    ("held", "limit", "blocked"),
    [(0, 2, False), (1, 2, False), (2, 2, True), (3, 2, True)],
)
def test_concurrency(held: int, limit: int, blocked: bool) -> None:
    assert concurrency_blocks(held, limit) is blocked


def test_group_cap_same_side_smaller_wins_and_paxg_is_independent() -> None:
    groups = _settings().corr_groups
    assert group_blocks((("BTCUSDT", "long"),), "ETHUSDT", "long", 1, 2, groups) is True
    assert group_blocks((("BTCUSDT", "long"),), "ETHUSDT", "short", 1, 2, groups) is False
    assert group_blocks((("BTCUSDT", "long"),), "PAXGUSDT", "long", 1, 2, groups) is False
    assert group_blocks((("BTCUSDT", "long"),), "ETHUSDT", "long", 3, 1, groups) is True
    assert group_blocks((("BTCUSDT", "long"),), "ETHUSDT", "long", 3, 2, groups) is False
    assert (
        group_blocks(
            (("BTCUSDT", "long"), ("ETHUSDT", "long")),
            "SOLUSDT",
            "long",
            3,
            2,
            groups,
        )
        is True
    )
    assert group_blocks((("SUIUSDT", "long"),), "ETHUSDT", "long", 1, 2, groups) is False
    assert group_blocks((), "SUIUSDT", "long", 1, 2, groups) is False


def test_clean_entry_is_admitted() -> None:
    decision = evaluate(_input())
    assert decision == PolicyDecision(True, "")


def test_paxg_is_admitted_beside_a_crypto_long() -> None:
    decision = evaluate(_input(symbol="PAXGUSDT", open_positions=(("BTCUSDT", "long"),)))
    assert decision.ok is True


def test_unmapped_symbol_is_refused() -> None:
    decision = evaluate(_input(symbol="SUIUSDT"))
    assert decision == PolicyDecision(False, "unmapped_symbol")


def test_refusal_order() -> None:
    now = _bkk(2026, 12, 8, 12, 0)
    _day_id, start, _end = day_window(now, "00:00")
    losses = ((start, Decimal("-1")), (start + 1, Decimal("-1")))
    crowded = _input(
        settings=_settings(quick_cap_tol_pct="0"),
        now_ms=now,
        symbol="SUIUSDT",
        held_slots=2,
        open_positions=(("ETHUSDT", "long"),),
        closed_trades=losses,
        gross_loss_u=Decimal(10),
        proposed_u=Decimal(10),
    )
    assert evaluate(crowded).reason == "policy_invalid"
    mapped = _input(
        now_ms=now,
        symbol="SUIUSDT",
        held_slots=2,
        open_positions=(("ETHUSDT", "long"),),
        closed_trades=losses,
        gross_loss_u=Decimal(10),
    )
    assert evaluate(mapped).reason == "unmapped_symbol"
    streak = _input(
        now_ms=now,
        symbol="BTCUSDT",
        held_slots=2,
        open_positions=(("ETHUSDT", "long"),),
        closed_trades=losses,
        gross_loss_u=Decimal(10),
    )
    assert evaluate(streak).reason == "streak_lock"
    slots = _input(
        now_ms=now,
        held_slots=2,
        open_positions=(("ETHUSDT", "long"),),
        gross_loss_u=Decimal(10),
    )
    assert evaluate(slots).reason == "max_concurrent"
    group = _input(
        now_ms=now,
        open_positions=(("ETHUSDT", "long"),),
        gross_loss_u=Decimal(10),
    )
    assert evaluate(group).reason == "group_cap"
    day = _input(now_ms=now, gross_loss_u=Decimal("2.03"), proposed_u=Decimal("0.02"))
    assert evaluate(day).reason == "day_cap"
    tie = _input(now_ms=now, gross_loss_u=Decimal("2.03"), proposed_u=Decimal("0.01"))
    assert evaluate(tie).ok is True


def test_a_later_win_does_not_clear_a_loss_latch() -> None:
    now = _bkk(2026, 12, 8, 12, 0)
    _day_id, start, _end = day_window(now, "00:00")
    trades = (
        (start, Decimal("-1")),
        (start + 1, Decimal("-1")),
        (start + 2, Decimal("1")),
    )
    decision = evaluate(_input(now_ms=now, closed_trades=trades))
    assert decision.reason == "streak_lock"
    kwargs = {"day_start_ms": start, "reenable_baseline_ms": 0, "min_r": _MIN_R}
    assert max_consecutive_losses(trades, **kwargs) == 2
    assert consecutive_losses(trades, **kwargs) == 0


def test_loss_win_loss_does_not_latch() -> None:
    now = _bkk(2026, 12, 8, 12, 0)
    _day_id, start, _end = day_window(now, "00:00")
    trades = (
        (start, Decimal("-1")),
        (start + 1, Decimal("1")),
        (start + 2, Decimal("-1")),
    )
    assert evaluate(_input(now_ms=now, closed_trades=trades)).ok is True
    assert max_consecutive_losses(trades, day_start_ms=start, reenable_baseline_ms=0, min_r=_MIN_R) == 1


def test_a_flat_trade_neither_latches_nor_clears() -> None:
    now = _bkk(2026, 12, 8, 12, 0)
    _day_id, start, _end = day_window(now, "00:00")
    flat = evaluate(_input(now_ms=now, closed_trades=((start, Decimal(0)),)))
    assert flat.ok is True
    assert (
        max_consecutive_losses(
            ((start, Decimal(0)),), day_start_ms=start, reenable_baseline_ms=0, min_r=_MIN_R
        )
        == 0
    )
    forgiven = ((start - 1, Decimal("-1")), (start - 1, Decimal("-1")))
    assert max_consecutive_losses(forgiven, day_start_ms=start, reenable_baseline_ms=start, min_r=_MIN_R) == 0
    counted = ((start, Decimal("-1")),)
    assert max_consecutive_losses(counted, day_start_ms=0, reenable_baseline_ms=start, min_r=_MIN_R) == 1
    latched = evaluate(
        _input(
            now_ms=now,
            closed_trades=(
                (start, Decimal("-1")),
                (start + 1, Decimal(0)),
                (start + 2, Decimal("-1")),
            ),
        )
    )
    assert latched.reason == "streak_lock"


def test_losses_before_the_day_start_do_not_lock() -> None:
    now = _bkk(2026, 12, 8, 12, 0)
    _day_id, start, _end = day_window(now, "00:00")
    decision = evaluate(
        _input(
            now_ms=now,
            closed_trades=((start - 1, Decimal("-1")), (start - 2, Decimal("-1"))),
        )
    )
    assert decision.ok is True
    locked = evaluate(
        _input(
            now_ms=now,
            closed_trades=((start, Decimal("-1")), (start + 1, Decimal("-1"))),
        )
    )
    assert locked.reason == "streak_lock"


def test_tied_closed_ms_counts_the_loss_after_a_win() -> None:
    kwargs = {"day_start_ms": 0, "reenable_baseline_ms": 0, "min_r": _MIN_R}
    loss_then_win = ((1000, Decimal("-1")), (1000, Decimal("1")))
    win_then_loss = ((1000, Decimal("1")), (1000, Decimal("-1")))
    assert consecutive_losses(loss_then_win, **kwargs) == 1
    assert consecutive_losses(win_then_loss, **kwargs) == 1
    flat_then_loss = ((1000, Decimal(0)), (1000, Decimal("-1")))
    loss_then_flat = ((1000, Decimal("-1")), (1000, Decimal(0)))
    assert consecutive_losses(flat_then_loss, **kwargs) == 1
    assert consecutive_losses(loss_then_flat, **kwargs) == 1
    mixed = ((1000, Decimal("-1")), (1000, Decimal("1")), (1000, Decimal("-0.5")))
    assert consecutive_losses(mixed, **kwargs) == consecutive_losses(tuple(reversed(mixed)), **kwargs) == 2


def test_loss_exactly_at_reenable_baseline_counts() -> None:
    trade = ((100, Decimal("-0.1")),)
    assert consecutive_losses(trade, day_start_ms=0, reenable_baseline_ms=100, min_r=_MIN_R) == 1
    assert consecutive_losses(trade, day_start_ms=100, reenable_baseline_ms=100, min_r=_MIN_R) == 1
    earlier = ((99, Decimal("-0.1")),)
    assert consecutive_losses(earlier, day_start_ms=0, reenable_baseline_ms=100, min_r=_MIN_R) == 0
    doc = consecutive_losses.__doc__ or ""
    assert "exactly at" in doc
    assert "reenable_baseline_ms" in doc


def test_hand_built_settings_reject_out_of_range_values() -> None:
    base = load_policy_settings(None)
    with pytest.raises(ValueError, match="^quick_day_loss_cap_r$"):
        PolicySettings(
            day_loss_cap_r=Decimal("-5"),
            day_loss_cap_pct=Decimal("-1"),
            cap_tol_pct=base.cap_tol_pct,
            day_reset_time=base.day_reset_time,
            max_consec_losses=base.max_consec_losses,
            streak_min_r=base.streak_min_r,
            max_concurrent=base.max_concurrent,
            corr_groups=base.corr_groups,
            group_same_dir_cap=base.group_same_dir_cap,
            cost_notional_per_u=base.cost_notional_per_u,
            funding_horizon_h=base.funding_horizon_h,
            funding_est_bps_per_8h=base.funding_est_bps_per_8h,
        )
    with pytest.raises(ValueError, match="^quick_max_concurrent$"):
        replace(base, max_concurrent=0)
    with pytest.raises(ValueError, match="^quick_cap_tol_pct$"):
        replace(base, cap_tol_pct=Decimal("-1"))
    with pytest.raises(ValueError, match="^quick_funding_horizon_h$"):
        replace(base, funding_horizon_h=-1)
    with pytest.raises(ValueError, match="^quick_day_loss_cap_r$"):
        replace(base, day_loss_cap_r=Decimal("11"))


def test_evaluate_refuses_non_positive_or_non_finite_money() -> None:
    assert evaluate(_input(proposed_u=Decimal(0))).reason == "policy_invalid"
    assert evaluate(_input(proposed_u=Decimal("-1"))).reason == "policy_invalid"
    assert evaluate(_input(gross_loss_u=Decimal("-0.1"))).reason == "policy_invalid"
    assert evaluate(_input(open_exposure_u=Decimal("-1"))).reason == "policy_invalid"
    assert evaluate(_input(proposed_u=Decimal("NaN"))).reason == "policy_invalid"
    assert evaluate(_input(proposed_u=Decimal("Infinity"))).reason == "policy_invalid"
    assert evaluate(_input(open_exposure_u=Decimal("NaN"))).reason == "policy_invalid"
    assert evaluate(_input(risk_pct_frozen=Decimal("-1"))).reason == "policy_invalid"
    assert evaluate(_input(fee_bps_per_side=Decimal("Infinity"))).reason == "policy_invalid"
    assert evaluate(_input(symbol="SUIUSDT", proposed_u=Decimal(0))).reason == "policy_invalid"


def test_evaluate_never_raises_on_bad_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    assert evaluate(_input(proposed_u=Decimal("NaN"))) == PolicyDecision(False, "policy_invalid", "money")
    assert evaluate(_input(side="up")) == PolicyDecision(False, "policy_invalid", "money")
    assert evaluate(_input(held_slots=-1)).detail.startswith("exc:")
    assert evaluate(_input(now_ms=10**20)).detail.startswith("exc:")
    assert evaluate(_input(now_ms=253402300799000)).detail.startswith("exc:")

    def _boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise InvalidOperation

    monkeypatch.setattr(policy_module, "validate_invariants", _boom)
    assert evaluate(_input()) == PolicyDecision(False, "policy_invalid", "exc:InvalidOperation")


def test_evaluate_logs_the_exception_type_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise ValueError("wallet-9.99")

    monkeypatch.setattr(policy_module, "validate_invariants", _boom)
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.policy"):
        decision = evaluate(_input())
    assert decision == PolicyDecision(False, "policy_invalid", "exc:ValueError")
    assert [record.message for record in caplog.records] == ["quick_policy_refused exc=ValueError"]
    assert all(record.exc_info is None for record in caplog.records)
    assert "wallet-9.99" not in caplog.text
    assert "BTCUSDT" not in caplog.text


def test_ambient_precision_does_not_change_a_cap_decision() -> None:
    assert POLICY_DECIMAL_PREC == DefaultContext.prec
    pct_only = _settings(quick_day_loss_cap_r="0")
    with localcontext(Context(prec=POLICY_DECIMAL_PREC)):
        expected = Decimal(1) / Decimal("0.3")
    wide = _settings(quick_funding_est_bps_per_8h="50", quick_funding_horizon_h="24")
    with localcontext(Context(prec=2)):
        assert cap_u(pct_only, Decimal("0.3")) == expected
        assert cost_margin_c(wide, _FEE) == Decimal("0.162")
        assert day_cap_blocks(Decimal(0), Decimal(0), Decimal("2.04"), Decimal(2), Decimal(2)) is False
        decision = evaluate(_input(proposed_u=Decimal("2.04")))
    assert decision == PolicyDecision(True, "")


def test_evaluate_rejects_a_bad_side_before_later_reasons(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.policy"):
        unmapped = evaluate(_input(side="up", symbol="SUIUSDT"))
        full = evaluate(_input(side="LONG", held_slots=2))
    assert unmapped.reason == "policy_invalid"
    assert full.reason == "policy_invalid"
    assert caplog.records == []


def test_negative_reenable_baseline_is_policy_invalid() -> None:
    assert evaluate(_input(reenable_baseline_ms=-5)).reason == "policy_invalid"
    assert evaluate(_input(reenable_baseline_ms=-1, symbol="SUIUSDT")).reason == "policy_invalid"
    assert evaluate(_input(reenable_baseline_ms=0)).ok is True


def test_future_reenable_baseline_is_policy_invalid() -> None:
    now = _bkk(2026, 12, 8, 12, 0)
    losses = ((now - 2, Decimal("-1")), (now - 1, Decimal("-1")))
    assert evaluate(_input(now_ms=now, closed_trades=losses)).reason == "streak_lock"
    future = evaluate(
        _input(now_ms=now, closed_trades=losses, reenable_baseline_ms=now + 1, symbol="SUIUSDT")
    )
    assert future.reason == "policy_invalid"
    far = evaluate(_input(now_ms=now, closed_trades=losses, reenable_baseline_ms=10**15))
    assert far.reason == "policy_invalid"
    at_now = evaluate(_input(now_ms=now, closed_trades=losses, reenable_baseline_ms=now))
    assert at_now.ok is True
    closed_at_now = ((now, Decimal("-1")), (now, Decimal("-1")))
    locked = evaluate(_input(now_ms=now, closed_trades=closed_at_now, reenable_baseline_ms=now))
    assert locked.reason == "streak_lock"


def test_evaluate_refuses_when_the_policy_log_raises() -> None:
    class _Raise(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            raise RuntimeError("log down")

    log = logging.getLogger("jarvise_assist.quick_live.policy")
    filt = _Raise()
    log.addFilter(filt)
    try:
        decision = evaluate(_input(held_slots=-1))
        assert decision.reason == "policy_invalid"
        assert decision.detail.startswith("exc:")
    finally:
        log.removeFilter(filt)


def test_consecutive_losses_accepts_a_two_item_sequence() -> None:
    row = namedtuple("Row", "closed_ms net_r")
    kwargs = {"day_start_ms": 0, "reenable_baseline_ms": 0, "min_r": _MIN_R}
    trades = [
        (1, Decimal("-1")),
        [2, Decimal("-1")],
        row(3, Decimal("-1")),
    ]
    assert consecutive_losses(trades, **kwargs) == 3
    with pytest.raises(ValueError, match="^trade_row$"):
        consecutive_losses(((1, Decimal("-1"), Decimal(0)),), **kwargs)
    with pytest.raises(ValueError, match="^trade_row$"):
        consecutive_losses((("no",),), **kwargs)
    with pytest.raises(ValueError, match="^trade_row$"):
        consecutive_losses(("ab",), **kwargs)
    with pytest.raises(ValueError, match="^trade_row$"):
        consecutive_losses((b"ab",), **kwargs)
    with pytest.raises(ValueError, match="^net_r$"):
        consecutive_losses(([1, "nope"],), **kwargs)
    with pytest.raises(ValueError, match="^net_r$"):
        consecutive_losses((row(1, Decimal("NaN")),), **kwargs)


def test_consecutive_losses_checks_every_net_r_before_sorting() -> None:
    kwargs = {"day_start_ms": 100, "reenable_baseline_ms": 0, "min_r": _MIN_R}
    text = cast(tuple[tuple[int, Decimal], ...], ((1, "nope"),))
    with pytest.raises(ValueError, match="^net_r$"):
        consecutive_losses(text, **kwargs)
    with pytest.raises(ValueError, match="^net_r$"):
        consecutive_losses(((1, Decimal("NaN")),), **kwargs)
    with pytest.raises(ValueError, match="^net_r$"):
        consecutive_losses(((1, Decimal("Infinity")),), **kwargs)
    with pytest.raises(ValueError, match="^net_r$"):
        consecutive_losses(((50, Decimal("-0.2")), (1, Decimal("sNaN"))), **kwargs)


_SETTINGS_KEYS = {
    "day_loss_cap_r": "quick_day_loss_cap_r",
    "day_loss_cap_pct": "quick_day_loss_cap_pct",
    "cap_tol_pct": "quick_cap_tol_pct",
    "day_reset_time": "quick_day_reset_time",
    "max_consec_losses": "quick_max_consec_losses",
    "streak_min_r": "quick_streak_min_r",
    "max_concurrent": "quick_max_concurrent",
    "corr_groups": "quick_corr_groups",
    "group_same_dir_cap": "quick_group_same_dir_cap",
    "cost_notional_per_u": "quick_cost_notional_per_u",
    "funding_horizon_h": "quick_funding_horizon_h",
    "funding_est_bps_per_8h": "quick_funding_est_bps_per_8h",
}
_RISK_GRID = (Decimal("0.5"), Decimal("1"), Decimal("2"))
_FEE_GRID = (Decimal("2"), Decimal("6"), Decimal("20"))
_NON_INVARIANT_ENDS: dict[str, tuple[str, ...]] = {
    "quick_day_reset_time": ("00:00", "23:59"),
    "quick_max_consec_losses": ("0", "20"),
    "quick_streak_min_r": ("0", "1"),
    "quick_corr_groups": (
        "crypto=ADAUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT",
        "crypto=BTCUSDT;gold=PAXGUSDT",
    ),
    "quick_group_same_dir_cap": ("1", "3"),
}
_INVARIANT_FLIPS: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "quick_day_loss_cap_r": (
        {"quick_day_loss_cap_pct": "0", "quick_day_loss_cap_r": "2"},
        {"quick_day_loss_cap_pct": "0", "quick_day_loss_cap_r": "1"},
    ),
    "quick_day_loss_cap_pct": (
        {"quick_day_loss_cap_r": "0", "quick_day_loss_cap_pct": "1"},
        {"quick_day_loss_cap_r": "0", "quick_day_loss_cap_pct": "0.5"},
    ),
    "quick_cap_tol_pct": (
        {"quick_cap_tol_pct": "2"},
        {"quick_cap_tol_pct": "0"},
    ),
    "quick_max_concurrent": (
        {"quick_max_concurrent": "2"},
        {"quick_max_concurrent": "5"},
    ),
    "quick_cost_notional_per_u": (
        {"quick_cost_notional_per_u": "10"},
        {"quick_cost_notional_per_u": "100"},
    ),
    "quick_funding_horizon_h": (
        {"quick_funding_est_bps_per_8h": "50", "quick_funding_horizon_h": "0"},
        {"quick_funding_est_bps_per_8h": "50", "quick_funding_horizon_h": "24"},
    ),
    "quick_funding_est_bps_per_8h": (
        {"quick_funding_est_bps_per_8h": "1"},
        {"quick_funding_est_bps_per_8h": "50"},
    ),
}


def _settings_fields_read() -> set[str]:
    path = policy_module.__file__
    assert path is not None
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    names = {"cap_u", "cost_margin_c", "validate_invariants"}
    defined = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert names <= defined
    found: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name not in names:
            continue
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Attribute)
                and isinstance(child.value, ast.Name)
                and child.value.id == "settings"
            ):
                found.add(child.attr)
    return found


def _invariant_grid(settings: PolicySettings) -> list[tuple[str, ...]]:
    return [validate_invariants(settings, risk, fee) for risk in _RISK_GRID for fee in _FEE_GRID]


def test_cap_fields_are_the_invariant_keys() -> None:
    assert {item.name for item in fields(PolicySettings)} == set(_SETTINGS_KEYS)
    assert set(_SETTINGS_KEYS.values()) == set(POLICY_KEYS)
    assert {_SETTINGS_KEYS[name] for name in _settings_fields_read()} == set(INVARIANT_KEYS)


def test_only_invariant_keys_change_validate_invariants() -> None:
    assert set(_NON_INVARIANT_ENDS) == set(POLICY_KEYS) - set(INVARIANT_KEYS)
    assert set(_INVARIANT_FLIPS) == set(INVARIANT_KEYS)
    base = _invariant_grid(load_policy_settings(None))
    for key, ends in _NON_INVARIANT_ENDS.items():
        assert len(set(ends)) >= 2
        for end in ends:
            assert _invariant_grid(load_policy_settings({key: end})) == base
    for key, (quiet, loud) in _INVARIANT_FLIPS.items():
        assert set(quiet) - {key} == set(loud) - {key}
        left = validate_invariants(load_policy_settings(quiet), _RISK, _FEE)
        right = validate_invariants(load_policy_settings(loud), _RISK, _FEE)
        assert left != right
