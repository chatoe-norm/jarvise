"""Pure coverage and reconcile decisions. No socket and no database."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.quick_live.http_guard import install_socket_guard

from jarvise_assist.quick_live.guard_core import (
    ALERT_ONLY,
    CLOSE,
    QUERY,
    REPLACE_STOP,
    RESUME,
    SETTLE,
    AttemptView,
    GuardAction,
    GuardCoreSettings,
    GuardSnapshot,
    StopView,
    WorkingView,
    decide,
)

pytestmark = pytest.mark.usefixtures("_no_socket")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _settings(**overrides: object) -> GuardCoreSettings:
    values: dict[str, object] = {
        "accept_owner_stop": True,
        "accept_owner_trigger": frozenset({"mark", "last"}),
        "accept_price_protect": False,
        "last_price_max_age_ms": 3000,
        "grace_s": 5,
    }
    values.update(overrides)
    return GuardCoreSettings(
        accept_owner_stop=bool(values["accept_owner_stop"]),
        accept_owner_trigger=values["accept_owner_trigger"],  # type: ignore[arg-type]
        accept_price_protect=bool(values["accept_price_protect"]),
        last_price_max_age_ms=int(values["last_price_max_age_ms"]),  # type: ignore[arg-type]
        grace_s=int(values["grace_s"]),  # type: ignore[arg-type]
    )


def _stop(**overrides: object) -> StopView:
    values: dict[str, object] = {
        "order_id": "jv-stop-1",
        "order_type": "STOP_MARKET",
        "side": "SELL",
        "reduce_only": True,
        "close_position": False,
        "qty": Decimal("1"),
        "trigger": Decimal("90"),
        "working_type": "MARK_PRICE",
        "price_protect": False,
        "owner": False,
    }
    values.update(overrides)
    return StopView(
        order_id=str(values["order_id"]),
        order_type=str(values["order_type"]),
        side=str(values["side"]),
        reduce_only=bool(values["reduce_only"]),
        close_position=bool(values["close_position"]),
        qty=values["qty"],  # type: ignore[arg-type]
        trigger=values["trigger"],  # type: ignore[arg-type]
        working_type=str(values["working_type"]),
        price_protect=bool(values["price_protect"]),
        owner=bool(values["owner"]),
    )


def _snap(**overrides: object) -> GuardSnapshot:
    values: dict[str, object] = {
        "symbol": "BTCUSDT",
        "phase": "OPEN",
        "side": "long",
        "bot_qty": Decimal("1"),
        "exchange_qty": Decimal("1"),
        "mark": Decimal("100"),
        "last": Decimal("100"),
        "last_age_ms": 0,
        "entry": Decimal("100"),
        "intent_id": "intent-1",
        "generation": 2,
        "armed": True,
        "registered": True,
        "exchange_known": True,
        "checkpoint_complete": True,
        "stops": (),
        "working": (),
        "attempts": (),
        "pending": False,
        "conflict": False,
    }
    values.update(overrides)
    return GuardSnapshot(
        symbol=str(values["symbol"]),
        phase=str(values["phase"]),
        side=str(values["side"]),
        bot_qty=values["bot_qty"],  # type: ignore[arg-type]
        exchange_qty=values["exchange_qty"],  # type: ignore[arg-type]
        mark=values["mark"],  # type: ignore[arg-type]
        last=values["last"],  # type: ignore[arg-type]
        last_age_ms=values["last_age_ms"],  # type: ignore[arg-type]
        entry=values["entry"],  # type: ignore[arg-type]
        intent_id=values["intent_id"],  # type: ignore[arg-type]
        generation=int(values["generation"]),  # type: ignore[arg-type]
        armed=bool(values["armed"]),
        registered=bool(values["registered"]),
        exchange_known=bool(values["exchange_known"]),
        checkpoint_complete=bool(values["checkpoint_complete"]),
        stops=values["stops"],  # type: ignore[arg-type]
        working=values["working"],  # type: ignore[arg-type]
        attempts=values["attempts"],  # type: ignore[arg-type]
        pending=bool(values["pending"]),
        conflict=bool(values["conflict"]),
    )


def _kinds(actions: tuple[GuardAction, ...]) -> list[str]:
    return [item.kind for item in actions]


def test_reduce_only_stop_market_covers() -> None:
    actions = decide(_snap(stops=(_stop(),)), _settings())
    assert _kinds(actions) == [RESUME]
    assert actions[0].reason == "covered"


def test_owner_close_position_covers_any_bot_qty() -> None:
    stop = _stop(order_id="owner-1", owner=True, reduce_only=False, close_position=True, qty=None)
    actions = decide(_snap(bot_qty=Decimal("9"), stops=(stop,)), _settings())
    assert _kinds(actions) == [RESUME]


def test_our_close_position_without_reduce_only_is_not_coverage() -> None:
    stop = _stop(reduce_only=False, close_position=True, qty=None)
    actions = decide(_snap(stops=(stop,)), _settings())
    assert REPLACE_STOP in _kinds(actions)


def test_owner_contract_uses_fresh_last_and_stale_last_does_not_count() -> None:
    stop = _stop(
        order_id="owner-1",
        owner=True,
        working_type="CONTRACT_PRICE",
        trigger=Decimal("90"),
    )
    fresh = decide(_snap(last=Decimal("100"), last_age_ms=0, stops=(stop,)), _settings())
    assert _kinds(fresh) == [RESUME]
    stale = decide(_snap(last=Decimal("100"), last_age_ms=4000, stops=(stop,)), _settings())
    assert REPLACE_STOP in _kinds(stale)
    assert any(item.reason == "stale_last" for item in stale)
    missing = decide(_snap(last=None, last_age_ms=None, stops=(stop,)), _settings())
    assert REPLACE_STOP in _kinds(missing)
    assert any(item.reason == "stale_last" for item in missing)


def test_stop_limit_never_covers() -> None:
    actions = decide(_snap(stops=(_stop(order_type="STOP"),)), _settings())
    assert REPLACE_STOP in _kinds(actions)
    assert any(item.reason == "stop_limit" for item in actions)
    assert RESUME not in _kinds(actions)


def test_price_protect_counts_only_when_accepted() -> None:
    stop = _stop(price_protect=True)
    refused = decide(_snap(stops=(stop,)), _settings())
    assert REPLACE_STOP in _kinds(refused)
    assert any(item.reason == "price_protect" for item in refused)
    accepted = decide(_snap(stops=(stop,)), _settings(accept_price_protect=True))
    assert _kinds(accepted) == [RESUME]


def test_be_plus_stop_is_valid_and_a_crossed_trigger_would_close() -> None:
    held = _stop(trigger=Decimal("105"))
    profit = decide(
        _snap(entry=Decimal("100"), mark=Decimal("110"), stops=(held,)),
        _settings(),
    )
    assert _kinds(profit) == [RESUME]
    crossed = _stop(trigger=Decimal("110"))
    closing = decide(_snap(mark=Decimal("110"), stops=(crossed,)), _settings())
    assert _kinds(closing) == [CLOSE]
    assert closing[0].reason == "crossed"


def test_short_qty_or_wrong_side_would_replace() -> None:
    short = decide(_snap(stops=(_stop(qty=Decimal("0.2")),)), _settings())
    assert short[0].kind == REPLACE_STOP
    assert short[0].reason == "would re-place after 5s"
    wrong = decide(_snap(stops=(_stop(side="BUY"),)), _settings())
    assert wrong[0].kind == REPLACE_STOP


def test_flat_book_settles_and_a_live_working_order_resumes() -> None:
    flat = decide(_snap(exchange_qty=Decimal("0"), stops=()), _settings())
    assert _kinds(flat) == [SETTLE]
    assert flat[0].reason == "book_flat"
    working = decide(
        _snap(phase="WORKING", exchange_qty=Decimal("0"), working=(WorkingView("lim-1", False),)),
        _settings(),
    )
    assert _kinds(working) == [RESUME]
    assert working[0].reason == "working_order"


def test_expired_order_queries_until_a_terminal_status() -> None:
    pending = decide(
        _snap(
            exchange_qty=Decimal("0"),
            working=(WorkingView("lim-1", True, "NEW", "0"),),
        ),
        _settings(),
    )
    assert _kinds(pending) == [QUERY]
    assert pending[0].reason == "expiry_not_proof"
    filled = decide(
        _snap(
            exchange_qty=Decimal("0"),
            working=(WorkingView("lim-1", True, "FILLED", "0.01"),),
        ),
        _settings(),
    )
    assert filled[0].kind == SETTLE
    assert filled[0].reason == "would mark TERMINAL (FILLED, 0.01)"


def test_unarmed_position_is_only_an_alert() -> None:
    actions = decide(
        _snap(armed=False, exchange_qty=Decimal("2"), stops=(_stop(),)),
        _settings(),
    )
    assert _kinds(actions) == [ALERT_ONLY]
    assert actions[0].reason == "unarmed"


def test_settle_pending_re_queries() -> None:
    flat = decide(_snap(phase="SETTLE_PENDING", exchange_qty=Decimal("0")), _settings())
    assert _kinds(flat) == [QUERY]
    assert flat[0].reason == "re-query"
    naked = decide(_snap(phase="SETTLE_PENDING", exchange_qty=Decimal("1"), stops=()), _settings())
    assert naked[0].kind == QUERY and naked[0].reason == "re-query"
    assert any(item.kind == REPLACE_STOP for item in naked)
    assert RESUME not in _kinds(naked)


def test_hold_phases_settle_flat_and_quarantine_an_open_position() -> None:
    flat = decide(_snap(phase="RELEASED_OPEN", exchange_qty=Decimal("0")), _settings())
    assert flat[0].kind == SETTLE and flat[0].reason == "released_flat"
    detached = decide(_snap(phase="DETACHED", exchange_qty=Decimal("0")), _settings())
    assert detached[0].reason == "released_flat"
    held = decide(_snap(phase="QUARANTINED", exchange_qty=Decimal("1"), stops=(_stop(),)), _settings())
    assert held[0].reason == "quarantine"
    assert any(item.reason == "covered" for item in held)
    naked = decide(_snap(phase="QUARANTINED", exchange_qty=Decimal("1"), stops=()), _settings())
    assert naked[0].reason == "quarantine"
    assert any(item.kind == REPLACE_STOP for item in naked)


def test_attempt_query_reports_terminal_and_leaves_a_new_order_as_query() -> None:
    terminal = decide(
        _snap(
            attempts=(AttemptView("a1", "ACCEPTED_NOT_TERMINAL", "FILLED", "0.01"),),
            stops=(_stop(),),
        ),
        _settings(),
    )
    assert terminal[0].kind == QUERY
    assert terminal[0].reason == "would mark TERMINAL (FILLED, 0.01)"
    fresh = decide(
        _snap(attempts=(AttemptView("a1", "UNKNOWN_HELD", "NEW", None),), stops=(_stop(),)),
        _settings(),
    )
    assert fresh[0].reason == "query"
    assert "would mark TERMINAL" not in fresh[0].reason


def test_incomplete_checkpoint_does_not_replace_or_close() -> None:
    actions = decide(_snap(checkpoint_complete=False, stops=()), _settings())
    assert [item.reason for item in actions] == ["incomplete_checkpoint", "unprotected"]
    assert _kinds(actions) == [ALERT_ONLY, ALERT_ONLY]
    assert REPLACE_STOP not in _kinds(actions)
    assert CLOSE not in _kinds(actions)


def test_expired_open_position_keeps_the_expiry_and_is_unprotected() -> None:
    actions = decide(
        _snap(
            side="long",
            exchange_qty=Decimal("1"),
            stops=(),
            working=(WorkingView("entry-1", True, "EXPIRED", "0.5"),),
        ),
        _settings(),
    )
    assert any(
        item.kind == SETTLE and item.reason == "would mark TERMINAL (EXPIRED, 0.5)" for item in actions
    )
    assert any(item.kind == REPLACE_STOP for item in actions)


def test_missing_mark_or_working_type_is_not_coverage() -> None:
    missing_type = decide(_snap(stops=(_stop(working_type=""),)), _settings())
    assert REPLACE_STOP in _kinds(missing_type)
    missing_mark = decide(_snap(mark=None, stops=(_stop(),)), _settings())
    assert REPLACE_STOP in _kinds(missing_mark)


def test_paper_snapshot_does_not_read_the_book() -> None:
    actions = decide(_snap(exchange_known=False, exchange_qty=None), _settings())
    assert _kinds(actions) == [ALERT_ONLY]
    assert actions[0].reason == "paper_no_exchange"


def test_open_exchange_without_bot_qty_does_not_replace() -> None:
    actions = decide(_snap(bot_qty=Decimal("0"), stops=()), _settings())
    assert _kinds(actions) == [ALERT_ONLY]
    assert actions[0].reason == "no_bot_qty"


def test_exchange_qty_above_bot_qty_is_incomplete() -> None:
    actions = decide(
        _snap(
            bot_qty=Decimal("1"),
            exchange_qty=Decimal("2"),
            stops=(_stop(qty=Decimal("1")),),
        ),
        _settings(),
    )
    reasons = [item.reason for item in actions]
    assert reasons == ["incomplete_checkpoint", "unprotected"]
    assert RESUME not in _kinds(actions)


def test_reduce_only_short_of_exchange_qty_is_unprotected_while_blocked() -> None:
    five = decide(
        _snap(
            bot_qty=Decimal("5"),
            exchange_qty=Decimal("8"),
            checkpoint_complete=False,
            stops=(_stop(qty=Decimal("5")),),
        ),
        _settings(),
    )
    one = decide(
        _snap(
            bot_qty=Decimal("1"),
            exchange_qty=Decimal("3"),
            checkpoint_complete=False,
            stops=(_stop(qty=Decimal("1")),),
        ),
        _settings(),
    )
    for actions in (five, one):
        assert [item.reason for item in actions] == ["incomplete_checkpoint", "unprotected"]
        assert RESUME not in _kinds(actions)


def test_largest_covering_stop_qty_decides_the_naked_excess() -> None:
    short = decide(
        _snap(
            bot_qty=Decimal("1"),
            exchange_qty=Decimal("8"),
            checkpoint_complete=False,
            stops=(_stop(order_id="a", qty=Decimal("3")), _stop(order_id="b", qty=Decimal("6"))),
        ),
        _settings(),
    )
    assert [item.reason for item in short] == ["incomplete_checkpoint", "unprotected"]
    full = decide(
        _snap(
            bot_qty=Decimal("1"),
            exchange_qty=Decimal("8"),
            checkpoint_complete=False,
            stops=(_stop(order_id="a", qty=Decimal("3")), _stop(order_id="b", qty=Decimal("8"))),
        ),
        _settings(),
    )
    assert [item.reason for item in full] == ["incomplete_checkpoint"]


def test_reduce_only_stop_at_exchange_qty_stays_checkpoint_only() -> None:
    matched = decide(
        _snap(
            bot_qty=Decimal("5"),
            exchange_qty=Decimal("5"),
            checkpoint_complete=False,
            stops=(_stop(qty=Decimal("5")),),
        ),
        _settings(),
    )
    wider = decide(
        _snap(
            bot_qty=Decimal("5"),
            exchange_qty=Decimal("8"),
            checkpoint_complete=False,
            stops=(_stop(qty=Decimal("8")),),
        ),
        _settings(),
    )
    for actions in (matched, wider):
        assert [item.reason for item in actions] == ["incomplete_checkpoint"]
        assert "unprotected" not in [item.reason for item in actions]


def test_pending_or_conflict_is_incomplete() -> None:
    pending = decide(_snap(pending=True, stops=(_stop(),)), _settings())
    conflict = decide(_snap(conflict=True, stops=(_stop(),)), _settings())
    for actions in (pending, conflict):
        assert "incomplete_checkpoint" in [item.reason for item in actions]
        assert RESUME not in _kinds(actions)


def test_owner_close_position_without_bot_qty_is_not_resume() -> None:
    actions = decide(
        _snap(
            bot_qty=Decimal("0"),
            exchange_qty=Decimal("1"),
            stops=(_stop(order_id="owner-1", owner=True, reduce_only=False, close_position=True, qty=None),),
        ),
        _settings(),
    )
    reasons = [item.reason for item in actions]
    assert RESUME not in _kinds(actions)
    assert "covered" not in reasons
    assert "unprotected" not in reasons
    assert "incomplete_checkpoint" in reasons


def test_reduce_only_stop_does_not_cover_without_bot_qty() -> None:
    actions = decide(
        _snap(bot_qty=Decimal("0"), exchange_qty=Decimal("1"), stops=(_stop(qty=Decimal("1")),)),
        _settings(),
    )
    assert RESUME not in _kinds(actions)
    assert any(item.reason == "no_bot_qty" for item in actions)


def test_owner_stop_off_and_trigger_source_off_do_not_cover() -> None:
    stop = _stop(order_id="owner-1", owner=True)
    refused = decide(_snap(stops=(stop,)), _settings(accept_owner_stop=False))
    assert any(item.reason == "owner_stop" for item in refused)
    assert REPLACE_STOP in _kinds(refused)
    mark_only = decide(
        _snap(stops=(_stop(order_id="owner-1", owner=True, working_type="CONTRACT_PRICE"),)),
        _settings(accept_owner_trigger=frozenset({"mark"})),
    )
    assert REPLACE_STOP in _kinds(mark_only)
