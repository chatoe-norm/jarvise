"""Pure fencing rules. Each assertion fails if the bound or the outcome map moves."""

from __future__ import annotations

import pytest

from jarvise_assist.quick_live.fence import (
    DISPATCH_ORDER,
    CloseDupInputs,
    DispatchOrderError,
    OutcomeView,
    classify_outcome,
    decide_leg_send,
    dispatch_margin_ok,
    lease_invariant_holds,
    load_fence_settings,
    note_dispatch_step,
    renew_is_due,
    store_exchange_id,
    unknown_attention,
)
from jarvise_assist.quick_live.settings_inert import (
    DEFAULT_REJECT_CODES,
    inert_default,
    inert_int,
    parse_inert_int,
    parse_reject_codes,
)

_INT_SETTINGS = {
    "quick_guard_lease_s": (15, 10, 120),
    "quick_lease_renew_s": (5, 2, 60),
    "quick_dispatch_valid_ms": (3000, 500, 10000),
    "quick_fence_margin_ms": (500, 100, 5000),
    "quick_takeover_budget_s": (2, 1, 30),
    "quick_protective_dup_max": (1, 0, 3),
    "quick_close_dup_max": (1, 0, 2),
    "quick_unknown_poll_s": (5, 1, 60),
    "quick_unknown_alert_s": (60, 10, 900),
    "quick_db_busy_ms": (3000, 500, 15000),
}


def test_inert_defaults_ranges_and_reject_codes() -> None:
    for key, (default, low, high) in _INT_SETTINGS.items():
        assert inert_int(key) == default
        assert parse_inert_int(key, low) == low
        assert parse_inert_int(key, high) == high
        with pytest.raises(ValueError):
            parse_inert_int(key, low - 1)
        with pytest.raises(ValueError):
            parse_inert_int(key, high + 1)
        with pytest.raises(ValueError):
            parse_inert_int(key, True)
    assert parse_reject_codes(inert_default("quick_reject_codes")) == DEFAULT_REJECT_CODES
    with pytest.raises(ValueError):
        parse_reject_codes(())
    with pytest.raises(ValueError):
        parse_reject_codes((1,))
    with pytest.raises(ValueError):
        parse_reject_codes((-1111, -1111))
    settings = load_fence_settings()
    assert lease_invariant_holds(settings)
    assert settings.reject_codes == DEFAULT_REJECT_CODES


def test_renew_and_unknown_timing_use_the_settings() -> None:
    settings = load_fence_settings()
    assert renew_is_due(0, 4_999, settings.lease_renew_s) is False
    assert renew_is_due(0, 5_000, settings.lease_renew_s) is True
    assert unknown_attention(4_999, settings)["poll_due"] is False
    assert unknown_attention(5_000, settings)["poll_due"] is True
    assert unknown_attention(59_999, settings)["alert_due"] is False
    assert unknown_attention(60_000, settings)["alert_due"] is True


def test_dispatch_margin_is_valid_ms_not_plus_fence_margin() -> None:
    assert dispatch_margin_ok(3000, 3000) is True
    assert dispatch_margin_ok(2999, 3000) is False


def test_swapped_dispatch_step_raises() -> None:
    trace: list[str] = []
    note_dispatch_step(trace, "build")
    note_dispatch_step(trace, "sign")
    with pytest.raises(DispatchOrderError) as caught:
        note_dispatch_step(trace, "send")
    assert caught.value.trace == ("build", "sign", "send")
    assert DISPATCH_ORDER == ("build", "sign", "persist", "recheck", "send")


@pytest.mark.parametrize(
    ("view", "state", "outcome"),
    [
        (OutcomeView(status="NEW"), "ACCEPTED_NOT_TERMINAL", None),
        (OutcomeView(status="PARTIALLY_FILLED"), "ACCEPTED_NOT_TERMINAL", None),
        (OutcomeView(status="FILLED"), "TERMINAL", "FILLED"),
        (OutcomeView(status="CANCELED"), "TERMINAL", "CANCELED"),
        (OutcomeView(status="EXPIRED"), "TERMINAL", "EXPIRED"),
        (OutcomeView(status="REJECTED"), "TERMINAL", "REJECTED"),
        (OutcomeView(code=-1111), "TERMINAL", "REJECTED"),
        (OutcomeView(code=-2019), "TERMINAL", "REJECTED"),
        (OutcomeView(code=-1006), "UNKNOWN_HELD", None),
        (OutcomeView(code=-1007), "UNKNOWN_HELD", None),
        (OutcomeView(http_status=503), "UNKNOWN_HELD", None),
        (OutcomeView(http_status=500), "UNKNOWN_HELD", None),
        (OutcomeView(transport="timeout"), "UNKNOWN_HELD", None),
        (OutcomeView(transport="lost"), "UNKNOWN_HELD", None),
        (OutcomeView(not_found=True), "UNKNOWN_HELD", None),
        (OutcomeView(not_found=True, status="FILLED"), "UNKNOWN_HELD", None),
        (OutcomeView(status="FILLED", transport="timeout"), "UNKNOWN_HELD", None),
    ],
)
def test_classify_outcome(view: OutcomeView, state: str, outcome: str | None) -> None:
    got = classify_outcome(view, DEFAULT_REJECT_CODES)
    assert got.state == state
    assert got.terminal_outcome == outcome


def test_not_found_repeatedly_stays_unknown() -> None:
    for _ in range(5):
        got = classify_outcome(OutcomeView(not_found=True), DEFAULT_REJECT_CODES)
        assert got.state == "UNKNOWN_HELD"
        assert got.terminal_outcome is None


def _close(**overrides: bool) -> CloseDupInputs:
    base = {
        "checkpoint_complete": True,
        "owner_qty_zero": True,
        "mixed": False,
        "generation_unchanged": True,
        "residual_unchanged": True,
        "position_open": True,
    }
    base.update(overrides)
    return CloseDupInputs(**base)


def test_replacement_and_duplicate_bounds() -> None:
    assert decide_leg_send([], leg="entry", close=None, protective_dup_max=1, close_dup_max=1).allowed
    assert decide_leg_send(
        ["TERMINAL"], leg="entry", close=None, protective_dup_max=1, close_dup_max=1
    ).allowed
    blocked = decide_leg_send(
        ["ACCEPTED_NOT_TERMINAL"], leg="entry", close=None, protective_dup_max=1, close_dup_max=1
    )
    assert blocked.allowed is False and blocked.reason == "not_terminal"
    unknown_entry = decide_leg_send(
        ["UNKNOWN_HELD"], leg="entry", close=None, protective_dup_max=1, close_dup_max=1
    )
    assert unknown_entry.allowed is False and unknown_entry.reason == "no_duplicate"
    unknown_tp = decide_leg_send(
        ["UNKNOWN_HELD"], leg="tp1", close=None, protective_dup_max=1, close_dup_max=1
    )
    assert unknown_tp.allowed is False
    one_stop = decide_leg_send(["UNKNOWN_HELD"], leg="sl", close=None, protective_dup_max=1, close_dup_max=1)
    assert one_stop.allowed is True and one_stop.reason == "protective_dup"
    two_stops = decide_leg_send(
        ["UNKNOWN_HELD", "UNKNOWN_HELD"], leg="sl", close=None, protective_dup_max=1, close_dup_max=1
    )
    assert two_stops.allowed is False and two_stops.reason == "protective_dup_max"
    zero_dup = decide_leg_send(["UNKNOWN_HELD"], leg="sl", close=None, protective_dup_max=0, close_dup_max=1)
    assert zero_dup.allowed is False
    close_ok = decide_leg_send(
        ["UNKNOWN_HELD"], leg="close", close=_close(), protective_dup_max=1, close_dup_max=1
    )
    assert close_ok.allowed is True and close_ok.reason == "close_dup"
    mixed = decide_leg_send(
        ["UNKNOWN_HELD"],
        leg="close",
        close=_close(mixed=True, owner_qty_zero=True),
        protective_dup_max=1,
        close_dup_max=1,
    )
    assert mixed.allowed is False and mixed.reason == "mixed"
    incomplete = decide_leg_send(
        ["UNKNOWN_HELD"],
        leg="close",
        close=_close(checkpoint_complete=False),
        protective_dup_max=1,
        close_dup_max=1,
    )
    assert incomplete.allowed is False and incomplete.reason == "checkpoint"
    closed_flat = decide_leg_send(
        ["UNKNOWN_HELD"],
        leg="close",
        close=_close(position_open=False),
        protective_dup_max=1,
        close_dup_max=1,
    )
    assert closed_flat.allowed is False and closed_flat.reason == "position"
    moved = decide_leg_send(
        ["UNKNOWN_HELD"],
        leg="close",
        close=_close(generation_unchanged=False),
        protective_dup_max=1,
        close_dup_max=1,
    )
    assert moved.reason == "generation"
    residual = decide_leg_send(
        ["UNKNOWN_HELD"],
        leg="close",
        close=_close(residual_unchanged=False),
        protective_dup_max=1,
        close_dup_max=1,
    )
    assert residual.reason == "residual"
    second_close = decide_leg_send(
        ["UNKNOWN_HELD", "UNKNOWN_HELD"],
        leg="close",
        close=_close(),
        protective_dup_max=1,
        close_dup_max=1,
    )
    assert second_close.allowed is False and second_close.reason == "close_dup_max"


def test_entry_and_limit_share_one_family() -> None:
    from jarvise_assist.quick_live.fence import ENTRY_LEGS, family_legs

    assert family_legs("entry") == family_legs("limit") == ENTRY_LEGS
    unknown = decide_leg_send(
        ["UNKNOWN_HELD"], leg="limit", close=None, protective_dup_max=1, close_dup_max=1
    )
    assert unknown.allowed is False and unknown.reason == "no_duplicate"
    accepted = decide_leg_send(
        ["ACCEPTED_NOT_TERMINAL"], leg="entry", close=None, protective_dup_max=1, close_dup_max=1
    )
    assert accepted.allowed is False and accepted.reason == "not_terminal"


def test_store_exchange_id_prefix() -> None:
    assert store_exchange_id("12345", algo=False) == "12345"
    assert store_exchange_id("12345", algo=True) == "algo:12345"
    assert store_exchange_id("algo:12345", algo=False) == "algo:12345"
    with pytest.raises(ValueError):
        store_exchange_id("not-an-id", algo=False)
    with pytest.raises(ValueError):
        store_exchange_id("algo:", algo=True)
