"""PR-7a pure risk policy. No database and no network."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from jarvise_assist.quick_live import policy as policy_module
from jarvise_assist.quick_live.policy import (
    REFUSAL_ORDER,
    UNMAPPED_SYMBOL_ACTION,
    PolicyDecision,
    PolicyInput,
    cap_u,
    classify_trade,
    concurrency_blocks,
    consecutive_losses,
    cost_margin_c,
    day_cap_blocks,
    day_window,
    evaluate,
    group_blocks,
    load_policy_settings,
    streak_locked,
    validate_invariants,
)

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


def test_policy_module_does_not_touch_io() -> None:
    text = Path(policy_module.__file__ or "").read_text(encoding="utf-8")
    for banned in ("sqlite3", "httpx", "urllib", "socket", "requests", "time.time", "datetime.now", ".env"):
        assert banned not in text
    doc = policy_module.__doc__ or ""
    assert "Not wired" in doc
    assert "Hand Quick" in doc
    assert "PR-7b" in doc
    assert UNMAPPED_SYMBOL_ACTION == "refuse"
    assert REFUSAL_ORDER == (
        "policy_invalid",
        "unmapped_symbol",
        "streak_lock",
        "max_concurrent",
        "group_cap",
        "day_cap",
    )


def test_cost_margin_at_defaults_is_the_spec_figure() -> None:
    settings = _settings()
    assert cost_margin_c(settings, _FEE) == Decimal("0.013")
    # Worked example (realised -10, signed fee -1, net -11) is a ledger segment.
    # c tracks the fee setting, not that USDT commission.
    assert cost_margin_c(settings, Decimal(7)) == Decimal("0.015")
    room = Decimal(2) * Decimal("1.02")
    assert day_cap_blocks(Decimal(0), Decimal(0), room, Decimal(2), Decimal(2)) is False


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
    day = _input(now_ms=now, gross_loss_u=Decimal("2.05"), proposed_u=Decimal(0))
    assert evaluate(day).reason == "day_cap"
    tie = _input(now_ms=now, gross_loss_u=Decimal("2.04"), proposed_u=Decimal(0))
    assert evaluate(tie).ok is True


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
