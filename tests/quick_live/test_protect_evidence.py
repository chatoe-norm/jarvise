"""PR-4b late-fill proof, evidence classes (detach, quarantine) and strict order reads.

FakeBinance only: the ``World`` fake venue, a temporary SQLite file, no socket.
The ledger is the patched ``Book`` plus real ``assist_quick_fill`` rows where a
test needs attributed fills (the late-fill proof reads those rows).
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import (
    INTENT,
    SYMBOL,
    VENUE,
    attempts,
    event_steps,
    make_ctx,
)
from tests.quick_live.test_protect import Rig, _own_tp, _resting_entry

from jarvise_assist.quick_live.alerts import alert_text
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_core import sync_attempts, take_checkpoint
from jarvise_assist.quick_live.protect_gate import ROUTE_NONE, WriteRoute
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.protect_settle import (
    evidence_class,
    run_evidence,
    run_settle,
)


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = Rig(tmp_path, monkeypatch)
    yield made
    made.close()


def _rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, **kwargs: str) -> Rig:
    return Rig(tmp_path, monkeypatch, name=f"{name}.db", **kwargs)


def _set(rig: Rig, key: str, value: str) -> None:
    rig.conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES (?, ?, 'test', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (key, value),
    )
    rig.conn.commit()
    # Settings are read when a context is built, so build a new one.
    rig.ctx = make_ctx(rig.conn, rig.fp, rig.world, rig.clock, rig.texts)


def _add_fill(rig: Rig, trade_id: int, qty: str, leg: str = "entry") -> None:
    rig.conn.execute(
        """
        INSERT INTO assist_quick_fill (
            venue, account_fp, symbol, trade_id, order_id, qty_signed, event_ts_ms,
            intent_id, leg, first_seen_at_ms
        ) VALUES (?, ?, ?, ?, 'o', ?, 1, ?, ?, 1)
        """,
        (VENUE, rig.fp, SYMBOL, trade_id, qty, INTENT, leg),
    )
    rig.conn.commit()


def _watermark(rig: Rig, last_trade_id: int) -> None:
    rig.conn.execute(
        """
        INSERT INTO assist_quick_ledger_watermark (
            venue, account_fp, symbol, stream, last_trade_id, updated_at_ms
        ) VALUES (?, ?, ?, 'trades', ?, 1)
        ON CONFLICT(venue, account_fp, symbol, stream) DO UPDATE SET last_trade_id=excluded.last_trade_id
        """,
        (VENUE, rig.fp, SYMBOL, last_trade_id),
    )
    rig.conn.commit()


def _on_first_gap(rig: Rig, action: Callable[[], None]) -> None:
    """Run ``action`` the first time the task waits between its two evidence reads."""
    calls: list[float] = []

    def sleep(seconds: float) -> None:
        if not calls:
            action()
        calls.append(seconds)
        rig.clock.sleep(seconds)

    rig.ctx.sleep = sleep


def _settle_steps(rig: Rig) -> list[str]:
    return event_steps(rig.conn, "protect_settle")


def _during(rig: Rig, operation: Callable[[], object]) -> tuple[object, list[str]]:
    """Run one operation and return its result and ONLY the writes it dispatched.

    The seed (a placed stop, a resting entry order) is on the wire before the
    operation, so every assertion on dispatches uses this, never the whole log.
    """
    mark = len(rig.world.wire)
    result = operation()
    return result, rig.world.wire_names()[mark:]


# --- late fill: only a proven late entry fill takes the late-fill action ------


def test_a_partial_reduction_that_is_still_protected_returns_to_open_and_is_not_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "partial")
    try:
        # The entry was fully ingested before this settle began (watermark 30).
        _add_fill(made, 20, "1")
        _watermark(made, 30)
        assert restore_stop(made.ctx).status == "placed"
        client = _resting_entry(made)
        made.world.executed[client] = "1"
        result, sent = _during(made, lambda: run_settle(made.ctx))
        assert result.status == "open"  # type: ignore[attr-defined]
        assert made.state() == "OPEN"
        # The default action is ``close``: it must not run for an ordinary residual.
        # Only the cancel of our own resting entry goes out: no close, no new stop.
        assert sent == ["cancel_order"]
        assert "late_fill" not in _settle_steps(made)
        assert len(made.world.algos) == 1
    finally:
        made.close()


def test_an_uncovered_residual_that_is_not_a_late_fill_gets_its_stop_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "uncovered")
    try:
        _add_fill(made, 20, "1")
        _watermark(made, 30)
        result, sent = _during(made, lambda: run_settle(made.ctx))
        assert (result.status, result.detail) == ("restoring", "placed")  # type: ignore[attr-defined]
        assert sent == ["place_algo_stop"]
        assert made.state() == "OPEN"
        assert "late_fill" not in _settle_steps(made)
    finally:
        made.close()


def test_a_late_entry_fill_proven_by_executed_qty_takes_the_late_fill_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "late_close")
    try:
        client = _resting_entry(made)
        made.world.executed[client] = "1"  # the venue filled it; the ledger has no fill yet
        result, sent = _during(made, lambda: run_settle(made.ctx))
        assert result.status == "late_closed"  # type: ignore[attr-defined]
        # During the settle: our entry's cancel, then the one reduce-only close.
        assert sent == ["cancel_order", "market_order"]
        assert made.world.wire[-1][1]["reduce_only"] is True
        assert made.world.position == 0
        assert "late_fill" in _settle_steps(made)
        assert alert_text("late_fill", SYMBOL) in made.texts
    finally:
        made.close()


def test_protect_keeps_a_late_fill_pending_until_the_ledger_holds_it_then_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "late_protect")
    try:
        _set(made, "quick_late_fill_action", "protect")
        assert restore_stop(made.ctx).status == "placed"
        client = _resting_entry(made)
        made.world.executed[client] = "1"
        first, sent_first = _during(made, lambda: run_settle(made.ctx))
        assert (first.status, first.detail) == ("pending", "entry_unaccounted")  # type: ignore[attr-defined]
        assert made.state() == "SETTLE_PENDING"
        assert len(made.world.algos) == 1
        assert sent_first == ["cancel_order"]  # our own entry only; no close, no new stop
        # The fill reaches the ledger after the settle began: now it is accounted.
        _add_fill(made, 20, "1")
        second, sent_second = _during(made, lambda: run_settle(made.ctx))
        assert second.status == "open"  # type: ignore[attr-defined]
        assert made.state() == "OPEN"
        assert sent_second == []  # the entry is already terminal and the stop covers it
        assert "late_fill" in _settle_steps(made)
    finally:
        made.close()


def test_a_late_fill_after_the_stop_fired_is_closed_even_under_protect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "late_after_sl")
    try:
        _set(made, "quick_late_fill_action", "protect")
        _add_fill(made, 19, "-0.4", leg="sl")
        _watermark(made, 19)
        client = _resting_entry(made)
        made.world.executed[client] = "1"
        result, sent = _during(made, lambda: run_settle(made.ctx))
        assert result.status == "late_closed"  # type: ignore[attr-defined]
        assert sent == ["cancel_order", "market_order"]
    finally:
        made.close()


def test_an_entry_remainder_that_cannot_be_asked_keeps_the_settle_pending_with_its_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "unknown_entry")
    try:
        assert restore_stop(made.ctx).status == "placed"
        client = _resting_entry(made)
        # The entry is terminal by query, so only the final quantity is unknown.
        made.world.orders.clear()
        made.world.query_status[client] = "CANCELED"
        sync_attempts(made.ctx, ("entry",))
        made.world.query_fails = True
        result, sent = _during(made, lambda: run_settle(made.ctx))
        assert (result.status, result.detail) == ("pending", "entry_unknown")  # type: ignore[attr-defined]
        assert made.state() == "SETTLE_PENDING"
        assert sent == []
        assert len(made.world.algos) == 1
    finally:
        made.close()


def test_a_sign_flip_is_handled_before_any_late_fill_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "flip_settle")
    try:
        assert restore_stop(made.ctx).status == "placed"
        client = _resting_entry(made)
        made.world.executed[client] = "1"
        made.world.position = Decimal("-1")
        result, sent = _during(made, lambda: run_settle(made.ctx))
        assert result.status == "detached"  # type: ignore[attr-defined]
        assert made.state() == "DETACHED"
        # Only our own entry is cancelled. The owner's opposite position is never closed.
        assert sent == ["cancel_order"]
        assert "late_fill" not in _settle_steps(made)
        assert len(made.world.algos) == 1
    finally:
        made.close()


@pytest.mark.parametrize("scenario", ["flip", "unconfirmed_flip", "ambiguous", "unknown_remainder"])
def test_no_close_goes_out_on_unproven_or_opposite_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    made = _rig(tmp_path, monkeypatch, f"noclose_{scenario}")
    try:
        assert restore_stop(made.ctx).status == "placed"
        if scenario == "flip":
            made.world.position = Decimal("-1")
        elif scenario == "unconfirmed_flip":
            made.world.position = Decimal("-1")
            _on_first_gap(made, lambda: setattr(made.world, "position", Decimal("1")))
        elif scenario == "ambiguous":
            made.book.bot_qty = Decimal("2")
        else:
            client = _resting_entry(made)
            made.world.orders.clear()
            made.world.query_status[client] = "CANCELED"
            sync_attempts(made.ctx, ("entry",))
            made.world.query_fails = True
        operations = [lambda: run_settle(made.ctx)]
        if scenario in {"flip", "ambiguous"}:
            # A confirmed class holds the intent, so a later close request is held too.
            operations.append(lambda: close_bot(made.ctx, "guard"))
        for operation in operations:
            _result, sent = _during(made, operation)
            assert "market_order" not in sent, scenario
            assert "place_algo_stop" not in sent, scenario
        assert len(made.world.algos) == 1
    finally:
        made.close()


def test_an_unconfirmed_flip_during_settle_changes_nothing_and_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "flip_unconfirmed_settle")
    try:
        assert restore_stop(made.ctx).status == "placed"
        made.world.position = Decimal("-1")
        _on_first_gap(made, lambda: setattr(made.world, "position", Decimal("1")))
        result, sent = _during(made, lambda: run_settle(made.ctx))
        assert (result.status, result.detail) == ("pending", "evidence_unconfirmed")  # type: ignore[attr-defined]
        assert made.state() == "SETTLE_PENDING"
        assert sent == []
        assert "evidence_unconfirmed" in event_steps(made.conn, "protect_hold")
    finally:
        made.close()


# --- evidence classes -------------------------------------------------------


def test_one_signed_position_is_a_claim_two_consistent_reads_are_evidence(rig: Rig) -> None:
    rig.world.position = Decimal("-1")
    first = take_checkpoint(rig.ctx)
    assert evidence_class(first) == "flip"
    # No state change from the claim alone.
    assert rig.state() == "OPEN"
    result = run_evidence(rig.ctx)
    assert result.status == "detached"
    steps = event_steps(rig.conn, "protect_hold")
    assert steps.index("evidence_confirmed") < steps.index("detached")


def test_a_confirmed_flip_detaches_and_keeps_the_stop(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    rig.world.position = Decimal("-1")
    wire_before = list(rig.world.wire)
    result = run_evidence(rig.ctx)
    assert result.status == "detached"
    assert rig.state() == "DETACHED"
    assert rig.world.wire == wire_before
    assert len(rig.world.algos) == 1
    assert alert_text("detached", SYMBOL) in rig.texts


def test_an_unconfirmed_flip_writes_nothing_and_changes_no_state(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    rig.world.position = Decimal("-1")
    _on_first_gap(rig, lambda: setattr(rig.world, "position", Decimal("1")))
    wire_before = list(rig.world.wire)
    result = run_evidence(rig.ctx)
    assert (result.status, result.detail) == ("unconfirmed", "flip")
    assert rig.state() == "OPEN"
    assert rig.world.wire == wire_before
    assert event_steps(rig.conn, "protect_hold")[-1] == "evidence_unconfirmed"


def test_a_flip_that_changes_the_ledger_between_reads_is_not_confirmed(rig: Rig) -> None:
    rig.world.position = Decimal("-1")
    _on_first_gap(rig, lambda: setattr(rig.book, "bot_qty", Decimal("0.5")))
    result = run_evidence(rig.ctx)
    assert result.status == "unconfirmed"
    assert rig.state() == "OPEN"


def test_a_restore_never_places_a_stop_for_a_confirmed_flip(rig: Rig) -> None:
    rig.world.position = Decimal("-1")
    result = restore_stop(rig.ctx)
    assert (result.status, result.detail) == ("flip", "detached")
    assert rig.world.wire == []
    assert rig.state() == "DETACHED"


def test_a_restore_blocks_and_writes_nothing_on_an_unconfirmed_flip(rig: Rig) -> None:
    rig.world.position = Decimal("-1")
    _on_first_gap(rig, lambda: setattr(rig.world, "position", Decimal("1")))
    result = restore_stop(rig.ctx)
    assert (result.status, result.detail) == ("incomplete", "evidence_unconfirmed")
    assert rig.world.wire == []
    assert rig.state() == "OPEN"
    assert alert_text("unprotected_blocked", SYMBOL) in rig.texts


def test_a_healthy_position_has_no_evidence_class_and_the_task_writes_nothing(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    wire_before = list(rig.world.wire)
    result = run_evidence(rig.ctx)
    assert result.status == "none"
    assert rig.world.wire == wire_before
    assert rig.state() == "OPEN"


def test_the_evidence_task_refuses_a_state_it_does_not_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch, name="held.db", state="DETACHED")
    try:
        made.world.position = Decimal("-1")
        assert run_evidence(made.ctx).status == "refused"
        assert made.world.wire == []
    finally:
        made.close()


@pytest.mark.parametrize("cause", ["bot_above_position", "conflict"])
def test_a_confirmed_ambiguity_quarantines_and_keeps_the_stop(rig: Rig, cause: str) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    if cause == "bot_above_position":
        rig.book.bot_qty = Decimal("2")
    else:
        rig.book.conflict = True
    first = take_checkpoint(rig.ctx)
    assert not first.complete and evidence_class(first) == "ambiguous"
    wire_before = list(rig.world.wire)
    result = run_evidence(rig.ctx)
    assert result.status == "quarantined"
    assert rig.state() == "QUARANTINED"
    assert rig.world.wire == wire_before
    assert len(rig.world.algos) == 1
    assert alert_text("quarantine_hold", SYMBOL) in rig.texts


@pytest.mark.parametrize("cause", ["bot_above_position", "conflict"])
def test_an_unconfirmed_ambiguity_blocks_nothing_and_changes_no_state(rig: Rig, cause: str) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    if cause == "bot_above_position":
        rig.book.bot_qty = Decimal("2")
        _on_first_gap(rig, lambda: setattr(rig.book, "bot_qty", Decimal("1")))
    else:
        rig.book.conflict = True
        _on_first_gap(rig, lambda: setattr(rig.book, "conflict", False))
    result = run_evidence(rig.ctx)
    assert result.status == "unconfirmed"
    assert rig.state() == "OPEN"


@pytest.mark.parametrize("cause", ["pending", "read_failed", "ledger_stale", "newer_trade"])
def test_a_wait_is_not_a_contradiction(rig: Rig, cause: str) -> None:
    if cause == "pending":
        rig.book.pending = True
    elif cause == "read_failed":
        rig.world.read_fails = True
    elif cause == "ledger_stale":
        rig.book.ingest_ok = False
    else:
        rig.world.fresh_trades = [{"id": 9, "qty": "0.1"}]
    assert evidence_class(take_checkpoint(rig.ctx)) is None
    assert run_evidence(rig.ctx).status == "none"
    assert rig.state() == "OPEN"


def test_quarantine_cancels_only_our_own_orders_and_only_with_a_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "quarantine_cancel")
    try:
        assert restore_stop(made.ctx).status == "placed"
        tp = _own_tp(made)
        made.world.orders.append(
            {"clientOrderId": "jv-zzzzzz-x9", "orderId": "9", "type": "LIMIT", "side": "BUY"}
        )
        made.book.bot_qty = Decimal("2")
        result = run_evidence(made.ctx)
        assert result.status == "quarantined"
        assert made.world.wire_names()[-1] == "cancel_algo"
        remaining = [row["clientAlgoId"] for row in made.world.algos]
        assert tp not in remaining
        assert any(item.endswith("-sl2") for item in remaining)
        assert [row["clientOrderId"] for row in made.world.orders] == ["jv-zzzzzz-x9"]
    finally:
        made.close()


def test_quarantine_with_no_route_cancels_nothing_but_still_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _rig(tmp_path, monkeypatch, "quarantine_noroute")
    try:
        assert restore_stop(made.ctx).status == "placed"
        _own_tp(made)
        made.ctx = make_ctx(
            made.conn, made.fp, made.world, made.clock, made.texts, route=WriteRoute(ROUTE_NONE, "assist_off")
        )
        made.book.bot_qty = Decimal("2")
        wire_before = list(made.world.wire)
        result = run_evidence(made.ctx)
        assert result.status == "quarantined"
        assert made.state() == "QUARANTINED"
        assert made.world.wire == wire_before
        # The open TP is on record, so the open count is not hidden.
        assert event_steps(made.conn, "protect_hold")[-1] == "quarantine"
    finally:
        made.close()


# --- strict reads -------------------------------------------------------------


@pytest.mark.parametrize(
    ("orders_mode", "algos_mode"),
    [("error", "ok"), ("malformed", "ok"), ("ok", "error"), ("ok", "malformed")],
)
def test_a_failed_or_malformed_order_read_is_never_an_authoritative_empty_book(
    rig: Rig, orders_mode: str, algos_mode: str
) -> None:
    rig.world.orders_mode = orders_mode
    rig.world.algos_mode = algos_mode
    cp = take_checkpoint(rig.ctx)
    assert not cp.complete and cp.reason == "read_failed"
    result = restore_stop(rig.ctx)
    assert (result.status, result.detail) == ("incomplete", "read_failed")
    assert rig.world.wire == []
    assert attempts(rig.conn, "sl") == []
    # The fault clears: the same reads now give a complete checkpoint.
    rig.world.orders_mode = "ok"
    rig.world.algos_mode = "ok"
    assert take_checkpoint(rig.ctx).complete


# --- owner-only position under an open intent, and unexplained positions -----


def test_an_owner_only_position_is_a_class_only_for_the_evidence_task(rig: Rig) -> None:
    rig.book.bot_qty = Decimal("0")
    cp = take_checkpoint(rig.ctx)
    assert cp.complete and cp.exchange_qty == Decimal("1")
    # Settle, restore and close never ask for the class, so they are not redirected.
    assert evidence_class(cp) is None
    assert evidence_class(cp, owner_only=True) == "owner_only"


def test_a_confirmed_owner_only_position_detaches_and_never_closes_it(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    rig.book.bot_qty = Decimal("0")
    result, sent = _during(rig, lambda: run_evidence(rig.ctx))
    assert result.status == "detached"  # type: ignore[attr-defined]
    assert rig.state() == "DETACHED"
    assert "market_order" not in sent
    assert set(sent) <= {"cancel_algo", "cancel_order"}
    steps = event_steps(rig.conn, "protect_hold")
    assert steps.index("evidence_confirmed") < steps.index("detached")


def test_an_owner_only_position_seen_once_changes_nothing_and_sends_nothing(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    rig.book.bot_qty = Decimal("0")
    _on_first_gap(rig, lambda: setattr(rig.book, "bot_qty", Decimal("1")))
    result, sent = _during(rig, lambda: run_evidence(rig.ctx))
    assert (result.status, result.detail) == ("unconfirmed", "owner_only")  # type: ignore[attr-defined]
    assert rig.state() == "OPEN"
    assert sent == []
    assert len(rig.world.algos) == 1


def test_an_owner_only_position_whose_size_moves_between_reads_is_not_confirmed(rig: Rig) -> None:
    rig.book.bot_qty = Decimal("0")
    _on_first_gap(rig, lambda: setattr(rig.world, "position", Decimal("2")))
    result, sent = _during(rig, lambda: run_evidence(rig.ctx))
    assert result.status == "unconfirmed"  # type: ignore[attr-defined]
    assert rig.state() == "OPEN"
    assert sent == []


def test_a_flat_venue_with_no_bot_quantity_has_no_class_and_sends_nothing(rig: Rig) -> None:
    rig.book.bot_qty = Decimal("0")
    rig.world.position = Decimal("0")
    result, sent = _during(rig, lambda: run_evidence(rig.ctx))
    assert result.status == "none"  # type: ignore[attr-defined]
    assert rig.state() == "OPEN"
    assert sent == []


def _unexplained(rig: Rig) -> None:
    rig.book.ingest_ok = False
    rig.book.ingest_reason = "position_mismatch"


def test_trades_that_do_not_explain_the_position_are_an_ambiguity(rig: Rig) -> None:
    _unexplained(rig)
    cp = take_checkpoint(rig.ctx)
    assert not cp.complete and cp.reason == "ledger_position_mismatch"
    assert evidence_class(cp) == "ambiguous"


def test_unexplained_trades_confirmed_twice_quarantine_and_keep_the_stop(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    _unexplained(rig)
    result, sent = _during(rig, lambda: run_evidence(rig.ctx))
    assert result.status == "quarantined"  # type: ignore[attr-defined]
    assert rig.state() == "QUARANTINED"
    assert "market_order" not in sent and "cancel_algo" not in sent
    assert len(rig.world.algos) == 1


def test_unexplained_trades_seen_once_are_not_acted_on(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    _unexplained(rig)
    _on_first_gap(rig, lambda: setattr(rig.book, "ingest_ok", True))
    result, sent = _during(rig, lambda: run_evidence(rig.ctx))
    assert result.status == "unconfirmed"  # type: ignore[attr-defined]
    assert rig.state() == "OPEN"
    assert sent == []


def test_checkpoint_order_reads_are_asked_strictly_and_an_empty_list_is_authoritative(rig: Rig) -> None:
    cp = take_checkpoint(rig.ctx)
    assert cp.complete and cp.stops == ()
    assert rig.world.strict_seen == [True, True]


def test_an_unreadable_book_after_a_stop_write_is_unverified_not_failed(rig: Rig) -> None:
    rig.world.algos_mode_after_write = "error"
    result = restore_stop(rig.ctx)
    assert (result.status, result.detail) == ("unverified", "read_error")
    steps = event_steps(rig.conn, "protect_restore")
    assert "verify_unreadable" in steps and "fail" not in steps
    # The attempt row keeps the possible placement: it is not failed or released.
    assert attempts(rig.conn, "sl") == [(f"{INTENT}:sl2", "ACCEPTED_NOT_TERMINAL")]
    # Once the book can be read the stop is seen and nothing is sent twice.
    rig.world.algos_mode = "ok"
    again = restore_stop(rig.ctx)
    assert again.status == "covered"
    assert rig.world.wire_names() == ["place_algo_stop"]
    result = restore_stop(rig.ctx)
