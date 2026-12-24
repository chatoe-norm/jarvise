"""PR-A: rejected placements, algo children, query identity, and the release alert."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_mixed_exit import _market_closes, _our_algo_ids, _owner_adds
from tests.quick_live.test_pr5_ladder_flow import D, _Rig
from tests.quick_live.test_protect import Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE
from tests.quick_live.test_protect_owner import TASK_OWNER, _request

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live.alerts import alert_text
from jarvise_assist.quick_live.protect_core import sync_attempts, take_checkpoint
from jarvise_assist.quick_live.protect_mixed_exit import run_mixed_exit
from jarvise_assist.quick_live.protect_pool import choose_task, run_task
from jarvise_assist.quick_live.protect_restore import restore_stop

SL = "jv-intent-1-sl2"
TP1 = "jv-intent-1-t11"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path) -> Any:
    made = _Rig(tmp_path, "ownership-proof.db")
    try:
        made.start()
        yield made
    finally:
        made.close()


def test_rejected_attempt_without_exchange_id_does_not_own_or_cancel(rig: _Rig) -> None:
    client = "jv-intent-1-sl8"
    live = {
        "symbol": SYMBOL,
        "clientAlgoId": client,
        "algoId": "8080",
        "algoStatus": "NEW",
        "orderType": "STOP_MARKET",
        "quantity": "1",
        "triggerPrice": "90",
    }
    rig.conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, terminal_outcome, created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, ?, 'sl', 8, 0, ?, 'TERMINAL', 'REJECTED', 1, 1)
        """,
        (f"{LEDGER_INTENT}:sl8", LEDGER_INTENT, VENUE, rig.fp, SYMBOL, client),
    )
    rig.conn.commit()
    rig.world.algos.append(live)
    owned = contract.ctx_owned(rig.ctx())
    assert all(order.client_id != client and order.bare_id != "8080" for order in owned)
    match = contract.match_row(owned, live, algo=True)
    assert match.order is None and not match.conflict
    before = list(rig.world.wire)
    _owner_adds(rig, "0.5", "1.5")
    run_mixed_exit(rig.ctx())
    assert live in rig.world.algos
    assert not any(
        name.startswith("cancel_") and "8080" in str(info) for name, info in rig.world.wire[len(before) :]
    )


def test_duplicate_client_id_is_a_conflict() -> None:
    first = contract.OwnedOrder("algo", None, SL, "sl", "a1", "SENT", 1, SYMBOL)
    second = contract.OwnedOrder("algo", None, SL, "tp1", "a2", "SENT", 2, SYMBOL)
    row = {"symbol": SYMBOL, "clientAlgoId": SL, "algoId": "3011", "algoStatus": "NEW"}
    match = contract.match_row([first, second], row, algo=True)
    assert match.order is None and match.conflict


def test_exact_query_child_blocks_cleaned_until_the_child_is_proven(rig: _Rig) -> None:
    parent = rig.algo(TP1)
    parent_id = str(parent["algoId"])
    child_id = "8801"
    parent.update({"symbol": SYMBOL, "actualOrderId": child_id, "algoStatus": "FINISHED"})
    rig.world.query_status[TP1] = "FINISHED"
    rig.world.algos.remove(parent)
    rig.world.orders.append(
        {
            "symbol": SYMBOL,
            "clientOrderId": "child-8801",
            "orderId": child_id,
            "status": "NEW",
            "origQty": "0.5",
            "executedQty": "0",
        }
    )
    ctx = rig.ctx()
    order = next(item for item in contract.ctx_owned(ctx) if item.leg == "tp1")
    real = rig.world.query_algo_order

    def parent_answer(**kw: Any) -> dict[str, Any] | None:
        if str(kw.get("algo_id") or "") == parent_id:
            return {
                "symbol": SYMBOL,
                "algoId": parent_id,
                "clientAlgoId": TP1,
                "algoStatus": "FINISHED",
                "actualOrderId": child_id,
            }
        return real(**kw)

    rig.world.query_algo_order = parent_answer  # type: ignore[method-assign]
    contract.query_owned(ctx, order)
    rig.world.query_algo_order = real  # type: ignore[method-assign]
    child = next((item for item in contract.ctx_owned(ctx) if item.bare_id == child_id), None)
    assert child is not None and child.leg == "algo_child"
    snap = contract.snapshot(ctx)
    assert snap is not None
    assert not contract.all_owned_proven(ctx, snap, prove=True)
    assert rig.state() not in {"CLEANED", "RELEASED_OPEN"}
    assert any(str(row.get("orderId")) == child_id for row in rig.world.orders)
    assert _market_closes(rig) == []


FALLBACK = "jv-intent-1-sl9"


def _unknown_without_exchange_id(rig: _Rig, client: str) -> None:
    rig.conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, ?, 'sl', 9, 0, ?, 'UNKNOWN_HELD', 1, 1)
        """,
        (f"{LEDGER_INTENT}:sl9", LEDGER_INTENT, VENUE, rig.fp, SYMBOL, client),
    )
    rig.conn.commit()


def test_malformed_fallback_query_does_not_resolve(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _unknown_without_exchange_id(rig, FALLBACK)
    ctx = rig.ctx()

    monkeypatch.setattr(rig.world, "query_algo_order", lambda **_kw: {"algoStatus": "REJECTED"})
    assert sync_attempts(ctx, ("sl",)) == []
    row = rig.conn.execute(
        "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE client_order_id=?",
        (FALLBACK,),
    ).fetchone()
    assert str(row["state"]) == "UNKNOWN_HELD"
    assert row["terminal_outcome"] is None

    monkeypatch.setattr(
        rig.world,
        "query_algo_order",
        lambda **_kw: {
            "symbol": SYMBOL,
            "clientAlgoId": "jv-other-sl9",
            "algoId": "3011",
            "algoStatus": "REJECTED",
        },
    )
    assert sync_attempts(ctx, ("sl",)) == []
    row = rig.conn.execute(
        "SELECT state FROM assist_quick_attempt WHERE client_order_id=?",
        (FALLBACK,),
    ).fetchone()
    assert str(row["state"]) == "UNKNOWN_HELD"


def test_complete_fallback_query_still_resolves(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _unknown_without_exchange_id(rig, FALLBACK)
    monkeypatch.setattr(
        rig.world,
        "query_algo_order",
        lambda **_kw: {
            "symbol": SYMBOL,
            "clientAlgoId": FALLBACK,
            "algoId": "3011",
            "algoStatus": "REJECTED",
        },
    )
    moved = sync_attempts(rig.ctx(), ("sl",))
    assert moved and moved[0][2] == "REJECTED"
    row = rig.conn.execute(
        "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE client_order_id=?",
        (FALLBACK,),
    ).fetchone()
    assert str(row["state"]) == "TERMINAL"
    assert str(row["terminal_outcome"]) == "REJECTED"


def test_ordinary_release_sends_the_released_alert_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch, name="ordinary-release.db")
    try:
        assert restore_stop(made.ctx).status == "placed"
        _request(made)
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, ())
        assert task is not None and task.kind == TASK_OWNER
        assert run_task(made.ctx, task.kind) == "released"
        text = alert_text("released", SYMBOL)
        assert made.texts.count(text) == 1
        assert made.state() == "RELEASED_OPEN"
        assert len(made.world.algos) == 1
    finally:
        made.close()


def test_mixed_release_with_a_resting_bot_order_suppresses_the_alert(rig: _Rig) -> None:
    _owner_adds(rig, "0.5", "1.5")
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert alert_text("mixed_exit_released", SYMBOL) not in rig.texts
    assert _our_algo_ids(rig)
    assert take_checkpoint(rig.ctx()).mixed
    assert D(str(rig.fake.positions[0].position_amt)) == D("1.5")
