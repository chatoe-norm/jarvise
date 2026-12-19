"""A filled runner cannot finish while any owned order still needs terminal proof."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_protect import Rig

from jarvise_assist.quick_live.protect_core import leg_ids, send_write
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
            leg="tp2",
            leg_gen=1,
            attempt_id=attempt_id,
            client_id=client_id,
            op=lambda writer, dispatch: writer.place_algo_stop(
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
