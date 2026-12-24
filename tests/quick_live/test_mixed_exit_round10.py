"""Round 10 races. Real ledger and dispatch fence, isolated SQLite, scripted World only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_ledger_matrix import _trade
from tests.quick_live.test_mixed_exit import (
    _clear_external,
    _flatten,
    _market_closes,
    _our_algo_ids,
    _owner_adds,
    _request_rearm,
)
from tests.quick_live.test_pr5_ladder_flow import COVERED, D, _Rig
from tests.quick_live.test_pr5b_manage import _MRig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE, WALL

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live.alerts import Alerter, alert_text
from jarvise_assist.quick_live.armed import armed_rows
from jarvise_assist.quick_live.guard_core import CLOSE, decide
from jarvise_assist.quick_live.owner_actions import pending_owner_request, record_request
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_ladder import run_ladder
from jarvise_assist.quick_live.protect_mixed_exit import run_mixed_exit, run_released
from jarvise_assist.quick_live.protect_pool import TASK_CLEANUP, TASK_CLOSE, TASK_OWNER, choose_task, run_task
from jarvise_assist.quick_live.protect_settle import rearm_legacy, release_intent, run_owner_request

SL = "jv-intent-1-sl2"
TP1 = "jv-intent-1-t11"
TP2 = "jv-intent-1-t21"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


@pytest.fixture
def rig() -> Iterator[_Rig]:
    made = _Rig(Path(), ":memory:")
    try:
        made.start()
        yield made
    finally:
        made.close()


def _events(rig: _Rig, kind: str) -> list[dict[str, Any]]:
    rows = rig.conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id",
        (LEDGER_INTENT, kind),
    )
    return [json.loads(row[0]) for row in rows]


def _cleanup(rig: _Rig) -> str:
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
    assert task and task.kind == TASK_CLEANUP and task.token == contract.current_token(rig.ctx())
    return run_task(rig.ctx(), task.kind)


def _remove_owner(rig: _Rig) -> None:
    _trade(rig.exchange, rig.next_trade, "-0.5", order_id="1101")
    rig.next_trade += 1
    rig.set_position("1")
    rig.exchange.set_position("1")
    assert contract.classify(take_checkpoint(rig.ctx())) is contract.Ownership.BOT_ONLY


def _zero_residual(rig: _Rig) -> None:
    _owner_adds(rig, "0.5", "1.5")
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    rig.fire(TP1, "0.5", "77", "1")
    rig.fire(TP2, "0.5", "78", "0.5")
    assert take_checkpoint(rig.ctx()).bot_qty == 0
    assert _our_algo_ids(rig) == {SL}


def _deletes(rig: _Rig) -> list[str]:
    return [
        str(info.get("algo_id", info.get("order_id")))
        for name, info in rig.world.wire
        if name.startswith("cancel_")
    ]


@pytest.mark.parametrize("trim", [False, True])
def test_p1_01_close_and_trim_fills_during_filters(monkeypatch: pytest.MonkeyPatch, trim: bool) -> None:
    made = _MRig(Path(), monkeypatch, ":memory:", planned_risk="4.0")
    try:
        made.start()
        if not trim:
            made.set_mark("94")
            assert any(a.kind == CLOSE for a in decide(take_checkpoint(made.ctx()).snap, made.ctx().core))
        real = made.world.symbol_filters
        calls = []

        def filters(symbol: str) -> Any:
            calls.append(symbol)
            made.fire(TP1, "0.5", "77", "0.5")
            _owner_adds(made, "0.5", "1")
            return real(symbol)

        monkeypatch.setattr(made.world, "symbol_filters", filters)
        if trim:
            made.manage()
        else:
            close_bot(made.ctx(), "guard")
        assert calls == [SYMBOL]
        cp = take_checkpoint(made.ctx())
        assert (cp.bot_qty, cp.owner_qty) == (D("0.5"), D("0.5"))
        assert any(e["step"] == "started" for e in _events(made, contract.MIXED_EVENT))
        assert made.market_orders() == []
        assert _our_algo_ids(made) == set()
    finally:
        made.close()


def test_p1_02_owner_release_becomes_mixed_before_checkpoint(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_settle

    cp = take_checkpoint(rig.ctx())
    record_request(
        rig.conn,
        step="release_requested",
        venue=VENUE,
        symbol=SYMBOL,
        intent_id=LEDGER_INTENT,
        generation=cp.generation,
        version=cp.trade_version,
        now_ms=WALL,
        proof="test",
    )
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
    assert task and task.kind == TASK_OWNER

    def during_request(ctx: Any) -> Any:
        monkeypatch.setattr(protect_settle, "take_checkpoint", take_checkpoint)
        rig.fire(TP1, "0.5", "77", "0.5")
        _owner_adds(rig, "0.5", "1")
        return take_checkpoint(ctx)

    monkeypatch.setattr(protect_settle, "take_checkpoint", during_request)
    assert run_owner_request(rig.ctx()).detail == "superseded_mixed"
    assert pending_owner_request(rig.conn, LEDGER_INTENT) is None
    assert any(e["step"] == "started" for e in _events(rig, contract.MIXED_EVENT))
    for _ in range(2):
        run_released(rig.ctx())
        assert contract.retention_valid(rig.conn, LEDGER_INTENT) is None
        assert not _our_algo_ids(rig)
    assert not _market_closes(rig)


@pytest.mark.parametrize("zero", [False, True])
def test_p1_03_none_query_never_proves(rig: _Rig, monkeypatch: pytest.MonkeyPatch, zero: bool) -> None:
    target = SL if zero else TP1
    key = rig.algo(target)["algoId"]
    if zero:
        _zero_residual(rig)
    else:
        _owner_adds(rig, "0.5", "1.5")
        old = rig.algo(TP1)
        rig.world.owner_cancel(TP1)
        order = next(o for o in contract.ctx_owned(rig.ctx()) if o.leg == "tp1")
        assert contract.prove_terminal(rig.ctx(), order)
        rig.world.algos.append(old)
    rig.world.cancel_is_noop = True
    before = len(_deletes(rig))
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert key in _deletes(rig)[before:]
    real = rig.world.query_algo_order
    asked = []

    def missing(**kw: Any) -> Any:
        if kw.get("algo_id") == key:
            asked.append(key)
            return None
        return real(**kw)

    monkeypatch.setattr(rig.world, "query_algo_order", missing)
    monkeypatch.setattr(rig.world, "open_algo_orders", lambda **kw: [])
    for _ in range(2):
        assert _cleanup(rig) == "waiting"
    assert asked and target in _our_algo_ids(rig)
    assert rig.state() not in {"RELEASED_OPEN", "CLEANED"}
    assert not any(e["step"] == "done" for e in _events(rig, contract.MIXED_EVENT))
    assert all(alert_text(kind, SYMBOL) not in rig.texts for kind in contract.COMPLETION_KINDS)


def test_p1_04_algo_child(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _owner_adds(rig, "0.5", "1.5")
    rig.fire(TP1, "0.3", "77", "1.2")
    child = {
        "orderId": "77",
        "clientOrderId": "child-77",
        "status": "PARTIALLY_FILLED",
        "executedQty": "0.3",
        "origQty": "0.5",
        "symbol": SYMBOL,
        "side": "SELL",
        "reduceOnly": True,
    }
    rig.world.orders.append(child)
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert "77" in _deletes(rig)
    real = rig.world.query_order
    ids = []

    def query(**kw: Any) -> Any:
        ids.append(kw.get("order_id"))
        return real(**kw)

    with monkeypatch.context() as m:
        m.setattr(rig.world, "query_order", query)
        m.setattr(rig.world, "open_orders", lambda **kw: [])
        assert _cleanup(rig) == "waiting"
        assert "77" in ids
        assert rig.state() != "RELEASED_OPEN"
    rig.world.cancel_is_noop = False
    assert _cleanup(rig) == "released"
    _flatten(rig, "1.2", "1099")
    _clear_external(rig)
    rig.world.orders.append(child)
    take_checkpoint(rig.ctx())
    before = _deletes(rig).count("77")
    _cleanup(rig)
    assert _deletes(rig).count("77") == before + 1
    assert not rig.world.orders and rig.world.query_status["child-77"] == "CANCELED"
    assert not contract.open_evidence(rig.conn, LEDGER_INTENT, keep_retained=False)


@pytest.mark.parametrize("released", [False, True])
def test_p1_05_uncertain_cancel_scoped_per_target(rig: _Rig, released: bool) -> None:
    _owner_adds(rig, "0.5", "1.5")
    orders = [dict(row) for row in rig.world.algos]
    if released:
        assert run_mixed_exit(rig.ctx()).status == "done"
        rig.world.algos.extend(orders)
    start = len(_deletes(rig))
    rig.world.script = ["accept_lost" if released else "lost"]
    if released:
        run_released(rig.ctx())
    else:
        assert run_mixed_exit(rig.ctx()).status == "waiting"
    first = _deletes(rig)[start:]
    assert len(first) == len(set(first)) == 3
    for _ in range(2):
        if contract.obligation_open(rig.conn, LEDGER_INTENT):
            _cleanup(rig)
    assert _deletes(rig)[start:].count(first[0]) == (1 if released else 2)
    assert not _our_algo_ids(rig)
    assert rig.state() == "RELEASED_OPEN"
    assert not rig.conn.execute(
        "SELECT 1 FROM assist_quick_attempt WHERE leg='cancel' AND state!='TERMINAL'"
    ).fetchone()
    if not released:
        assert any(e["step"] == "cancel_ineffective" for e in _events(rig, contract.CONTRACT_EVENT))


def test_p1_06_zero_residual_pending_stays_armed(rig: _Rig) -> None:
    _zero_residual(rig)
    # The attempt becomes terminal, then the very same stop reappears.
    # The ledger can now finish its loss window even though cleanup still owes proof.
    old = rig.algo(SL)
    rig.world.owner_cancel(SL)
    assert contract.prove_terminal(rig.ctx(), next(o for o in contract.ctx_owned(rig.ctx()) if o.leg == "sl"))
    rig.world.algos.append(old)
    assert _cleanup(rig) == "waiting"
    take_checkpoint(rig.ctx())
    rig.clock.wall = WALL + 301_000
    take_checkpoint(rig.ctx())
    assert any("losses_complete" in str(e) for e in _events(rig, "generation_flat"))
    assert rig.state() == "OPEN"
    assert SYMBOL in armed_rows(rig.conn, VENUE, rig.fp, now_ms=rig.clock.wall)
    assert _cleanup(rig) == "waiting"
    rig.world.cancel_is_noop = False
    assert _cleanup(rig) == "cleaned"
    assert rig.state() == "CLEANED"
    assert not contract.obligation_open(rig.conn, LEDGER_INTENT)


def test_p1_07_flat_obligation_persists(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    key = rig.algo(SL)["algoId"]
    assert release_intent(rig.ctx()).status == "released"
    _request_rearm(rig)
    rig.world.cancel_is_noop = True
    rig.set_position("0")

    def timeout(**kw: Any) -> None:
        raise TimeoutError

    with monkeypatch.context() as m:
        m.setattr(rig.world, "user_trades", timeout)
        cp = take_checkpoint(rig.ctx())
        assert not cp.complete and cp.exchange_qty == 0
        assert contract.obligation_open(rig.conn, LEDGER_INTENT)
        assert rearm_legacy(rig.ctx(), confirm=True).detail == "cleanup_pending"
        assert _cleanup(rig) == "waiting"
        assert pending_owner_request(rig.conn, LEDGER_INTENT)
    assert _deletes(rig).count(key) == 1
    rig.set_position("0.4")
    assert _cleanup(rig) == "waiting"
    assert _deletes(rig).count(key) == 2
    rig.world.cancel_is_noop = False
    _cleanup(rig)
    assert _deletes(rig).count(key) == 3
    assert not _our_algo_ids(rig)
    assert contract.retention_valid(rig.conn, LEDGER_INTENT) is None


def test_p1_08_rearm_requires_leftovers_proven(rig: _Rig) -> None:
    tp = dict(rig.algo(TP1))
    _owner_adds(rig, "0.5", "1.5")
    assert run_mixed_exit(rig.ctx()).status == "done"
    _remove_owner(rig)
    rig.world.algos.append(tp)
    rig.world.cancel_is_noop = True
    _request_rearm(rig)
    assert run_owner_request(rig.ctx()).detail == "cleanup_pending"
    assert pending_owner_request(rig.conn, LEDGER_INTENT)
    assert rig.state() == "RELEASED_OPEN"
    assert _our_algo_ids(rig) == {TP1}
    rig.world.cancel_is_noop = False
    _cleanup(rig)
    assert run_owner_request(rig.ctx()).status == "rearmed"
    assert run_ladder(rig.ctx()).status == "done"
    total = sum(D(row["quantity"]) for row in rig.world.algos if row["orderType"] == "TAKE_PROFIT_MARKET")
    assert 0 < total <= take_checkpoint(rig.ctx()).bot_qty
    assert TP1 not in _our_algo_ids(rig)


def test_p1_09_stale_close_across_release_and_rearm(monkeypatch: pytest.MonkeyPatch) -> None:
    made = _MRig(Path(), monkeypatch, ":memory:")
    try:
        made.start()
        made.set_mark("94")
        actions = decide(take_checkpoint(made.ctx()).snap, made.ctx().core)
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, actions)
        assert task and task.kind == TASK_CLOSE and task.token
        made.set_mark("100")
        _owner_adds(made, "0.5", "1.5")
        assert run_mixed_exit(made.ctx()).status == "done"
        _remove_owner(made)
        _request_rearm(made)
        assert rearm_legacy(made.ctx(), confirm=True).status == "rearmed"
        ctx = made.ctx()
        ctx.bound = task.token
        before = list(made.world.wire)
        assert run_task(ctx, task.kind) == "stale_task"
        assert made.world.wire == before
        assert _our_algo_ids(made) == {"jv-intent-1-sl3"}
        assert not made.market_orders()
    finally:
        made.close()


def test_p1_10_cancel_attempt_never_owns(rig: _Rig) -> None:
    _owner_adds(rig, "0.5", "1.5")
    assert run_mixed_exit(rig.ctx()).status == "done"
    client = "jv-intent-1-x1"
    assert rig.conn.execute(
        "SELECT 1 FROM assist_quick_attempt WHERE client_order_id=? AND leg='cancel'", (client,)
    ).fetchone()
    foreign = {
        "orderId": "99999",
        "clientOrderId": client,
        "status": "NEW",
        "symbol": SYMBOL,
        "side": "BUY",
        "type": "LIMIT",
    }
    rig.world.orders.append(foreign)
    run_released(rig.ctx())
    assert "99999" not in _deletes(rig)
    assert foreign in rig.world.orders


@pytest.mark.parametrize("rearm", [False, True])
def test_p1_11_queued_alerts_revalidated(rig: _Rig, rearm: bool) -> None:
    old = dict(rig.algo(SL))
    _owner_adds(rig, "0.5", "1.5")
    delivered: list[str] = []
    failed: list[str] = []
    text = alert_text("mixed_exit_released", SYMBOL)

    def send(body: str, **kw: Any) -> int | None:
        if body == text and not failed:
            failed.append(body)
            return None
        delivered.append(body)
        return 1

    ctx = rig.ctx()
    ctx.alerts = Alerter(send)
    assert run_mixed_exit(ctx).status == "done"
    assert failed == [text]
    if rearm:
        _remove_owner(rig)
        _request_rearm(rig)
        assert rearm_legacy(rig.ctx(), confirm=True).status == "rearmed"
    else:
        rig.world.algos.append(old)
        rig.world.cancel_is_noop = True
        assert run_released(rig.ctx()) == "waiting"
    assert ctx.alerts.flush(rig.conn, WALL + 1000) == 0
    assert text not in delivered
    assert any(
        e["step"] == "alert_suppressed" and e["kind"] == "mixed_exit_released"
        for e in _events(rig, contract.CONTRACT_EVENT)
    )
