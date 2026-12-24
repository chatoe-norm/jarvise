"""A filled runner cannot finish while any owned order still needs terminal proof."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_protect import Rig

from jarvise_assist.quick_live.protect_contract import Op
from jarvise_assist.quick_live.protect_core import leg_ids, send_write, take_checkpoint
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.protect_settle import run_settle


def test_flat_runner_waits_for_terminal_proof_of_the_remaining_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_socket_guard(monkeypatch)
    rig = Rig(tmp_path, monkeypatch)
    try:
        assert restore_stop(rig.ctx).status == "placed"
        attempt_id, client_id = leg_ids(rig.ctx.intent_id, "t2", 1)
        result = send_write(
            rig.ctx,
            op=Op.PLACE_TP,
            cp=take_checkpoint(rig.ctx),
            qty=Decimal("0.5"),
            target=None,
            leg="tp2",
            leg_gen=1,
            attempt_id=attempt_id,
            client_id=client_id,
            call=lambda writer, dispatch: writer.place_algo_stop(
                symbol=rig.ctx.symbol,
                side="SELL",
                qty=Decimal("0.5"),
                trigger=Decimal("110"),
                order_type="TAKE_PROFIT_MARKET",
                client_id=client_id,
                dispatch=dispatch,
            ),
        )
        assert result.sent
        # The venue shows the TP2 fill and a flat position. Cancellation is
        # acknowledged for the sibling stop, but read-back still shows it open.
        rig.world.owner_cancel(client_id)
        rig.world.query_status[client_id] = "FILLED"
        rig.world.position = Decimal("0")
        rig.book.bot_qty = Decimal("0")
        rig.world.owner_stop(client="owner-stop")
        rig.world.cancel_is_noop = True
        assert run_settle(rig.ctx).status == "pending"
        assert rig.state() == "SETTLE_PENDING"

        rig.world.cancel_is_noop = False
        assert run_settle(rig.ctx).status in {"flat", "cleaned"}
        assert rig.state() in {"FLAT", "CLEANED"}
        assert [row["clientAlgoId"] for row in rig.world.algos] == ["owner-stop"]
        assert "market_order" not in rig.world.wire_names()
    finally:
        rig.close()


def _flat(rig: Rig) -> None:
    """The venue and the ledger both show no bot quantity (the exit is not in doubt)."""
    rig.world.position = Decimal("0")
    rig.book.bot_qty = Decimal("0")


def _send_reduce(rig: Rig, leg: str) -> str:
    """A reduce-only market order through the real gate, as ``leg``. Returns its client id."""
    attempt_id, client_id = leg_ids(rig.ctx.intent_id, "t" if leg == "trim" else "c", 1)
    sent = send_write(
        rig.ctx,
        op=Op.TRIM if leg == "trim" else Op.CLOSE,
        cp=take_checkpoint(rig.ctx),
        qty=Decimal("0.5"),
        target=None,
        leg=leg,
        leg_gen=1,
        attempt_id=attempt_id,
        client_id=client_id,
        call=lambda writer, dispatch: writer.market_order(
            symbol=rig.ctx.symbol,
            side="SELL",
            qty=Decimal("0.5"),
            reduce_only=True,
            client_id=client_id,
            dispatch=dispatch,
        ),
    )
    assert sent.sent, sent.reason
    return client_id


def _attempt_state(rig: Rig, leg: str) -> str:
    row = rig.conn.execute("SELECT state FROM assist_quick_attempt WHERE leg=?", (leg,)).fetchone()
    return str(row["state"])


@pytest.mark.parametrize(
    ("leg", "outcome", "held"),
    [
        ("close", "accept_lost", "UNKNOWN_HELD"),
        ("trim", "accept_lost", "UNKNOWN_HELD"),
        ("close", "rest", "ACCEPTED_NOT_TERMINAL"),
        ("trim", "rest", "ACCEPTED_NOT_TERMINAL"),
    ],
)
def test_zero_residual_waits_for_a_close_or_trim_that_is_not_proven_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leg: str, outcome: str, held: str
) -> None:
    install_socket_guard(monkeypatch)
    rig = Rig(tmp_path, monkeypatch)
    try:
        assert restore_stop(rig.ctx).status == "placed"
        rig.world.script = [outcome]
        client_id = _send_reduce(rig, leg)
        assert _attempt_state(rig, leg) == held
        _flat(rig)
        # The position read says nothing is left, but the order itself has no final answer.
        for _ in range(2):
            assert run_settle(rig.ctx).status == "pending"
            assert rig.state() == "SETTLE_PENDING"
        # The venue answers: the order is finished. Only now may the trade complete.
        rig.world.orders[:] = [row for row in rig.world.orders if row["clientOrderId"] != client_id]
        rig.world.query_status[client_id] = "FILLED"
        assert run_settle(rig.ctx).status in {"flat", "cleaned"}
        assert rig.state() in {"FLAT", "CLEANED"}
        assert _attempt_state(rig, leg) == "TERMINAL"
    finally:
        rig.close()


def test_zero_residual_waits_for_a_cancel_whose_answer_was_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_socket_guard(monkeypatch)
    rig = Rig(tmp_path, monkeypatch)
    try:
        assert restore_stop(rig.ctx).status == "placed"
        _flat(rig)
        # The cancel is not applied and its answer is lost: the stop still rests.
        rig.world.script = ["lost"]
        assert run_settle(rig.ctx).status == "pending"
        assert rig.state() == "SETTLE_PENDING"
        assert rig.world.algos
        # The stop was sighted after the lost cancel: that cancel was ineffective, so it
        # is settled (TERMINAL/REJECTED) by its target and frees the target (I4, P1-5).
        assert _attempt_state(rig, "cancel") == "TERMINAL"
        assert run_settle(rig.ctx).status in {"flat", "cleaned"}
        assert rig.world.algos == []
        assert rig.world.wire_names().count("cancel_algo") == 2
    finally:
        rig.close()
