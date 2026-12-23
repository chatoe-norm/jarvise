"""Codex round 9: mixed-release races, leftover proof, and cleanup tracking."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_ledger_matrix import _trade
from tests.quick_live.test_mixed_exit import (
    _algo_ids,
    _clear_external,
    _drive,
    _flatten,
    _market_closes,
    _our_algo_ids,
    _owner_adds,
    _request_rearm,
)
from tests.quick_live.test_pr5_ladder_flow import COVERED, D, _Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE, WALL

from jarvise_assist.quick_live.armed import armed_rows
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_manage import run_manage
from jarvise_assist.quick_live.protect_mixed_exit import run_mixed_exit, run_released
from jarvise_assist.quick_live.protect_pool import TASK_OWNER, TASK_RELEASED, choose_task, run_task
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.protect_settle import release_intent, run_settle


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


@pytest.fixture
def mixed_open(tmp_path: Path) -> Any:
    made = _Rig(tmp_path, "mixed-exit-r9.db")
    try:
        made.start()
        made.world.owner_stop(client="owner-stop", qty="0.5", trigger="80")
        _owner_adds(made, "0.5", "1.5")
        yield made
    finally:
        made.close()


def _stop_clients(rig: _Rig) -> set[str]:
    return {
        str(row["clientAlgoId"])
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    }


def _place_count(rig: _Rig) -> int:
    return sum(1 for name, _ in rig.world.wire if name == "place_algo_stop")


def test_p1_1_close_rereads_qty_after_execution_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_close

    made = _Rig(tmp_path, "r9-p1-1.db")
    try:
        made.start()
        real = protect_close._execution_unledgered

        def _inject(ctx: Any) -> bool:
            made.fire("jv-intent-1-t11", "0.5", "77", "0.5")
            _owner_adds(made, "0.5", "1.0")
            return bool(real(ctx))

        monkeypatch.setattr(protect_close, "_execution_unledgered", _inject)
        close_bot(made.ctx(), "guard")
        closes = _market_closes(made)
        assert all(D(str(item["qty"])) < D("1") for item in closes)
        assert not any(D(str(item["qty"])) == D("1") for item in closes)
        cp = take_checkpoint(made.ctx())
        assert cp.bot_qty == D("0.5")
        assert cp.owner_qty == D("0.5")
    finally:
        made.close()


def test_p1_2_break_even_does_not_resize_a_mixed_stop(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_ladder import _filters, _resize_stop

    made = _Rig(tmp_path, "r9-p1-2.db")
    try:
        made.start()
        made.fire("jv-intent-1-t11", "0.5", "77", "0.5")
        _trade(made.exchange, made.next_trade, "2", order_id="1002")
        made.next_trade += 1
        made.set_position("2.5")
        made.exchange.set_position("2.5")
        cp = take_checkpoint(made.ctx())
        assert cp.complete, cp.reason
        assert cp.mixed
        assert cp.bot_qty == D("0.5")
        filters = _filters(made.ctx())
        assert filters is not None
        before = _place_count(made)
        stops_before = _stop_clients(made)
        _resize_stop(made.ctx(), cp, filters)
        run_manage(made.ctx())
        assert _place_count(made) == before
        assert "jv-intent-1-sl3" not in _algo_ids(made)
        assert "jv-intent-1-sl3" not in _stop_clients(made)
        assert "sl2" in "".join(stops_before)
    finally:
        made.close()


def test_p1_3_reappeared_tp_needs_fresh_query_before_release(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = mixed_open
    tp1 = dict(next(row for row in rig.world.algos if row["clientAlgoId"] == "jv-intent-1-t11"))
    rig.world.algos = [row for row in rig.world.algos if row.get("clientAlgoId") == "owner-stop"]
    rig.conn.execute(
        """
        UPDATE assist_quick_attempt
        SET state='TERMINAL', terminal_outcome='CANCELED'
        WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2')
        """,
        (LEDGER_INTENT,),
    )
    rig.conn.commit()
    for client in ("jv-intent-1-sl2", "jv-intent-1-t11", "jv-intent-1-t21"):
        rig.world.query_status[client] = "CANCELED"
    tp1["algoStatus"] = "NEW"
    rig.world.algos.append(tp1)
    rig.world.query_status["jv-intent-1-t11"] = "NEW"
    queries_before = sum(1 for name, _ in rig.world.read_log if name == "query_algo_order")
    real_open = rig.world.open_algo_orders

    def _open(**kwargs: Any) -> list[dict[str, Any]]:
        rows = real_open(**kwargs)
        return [row for row in rows if row.get("clientAlgoId") != "jv-intent-1-t11"]

    monkeypatch.setattr(rig.world, "open_algo_orders", _open)
    status = run_mixed_exit(rig.ctx()).status
    queries_after = sum(1 for name, _ in rig.world.read_log if name == "query_algo_order")
    assert queries_after > queries_before
    assert status == "waiting"
    assert rig.state() != "RELEASED_OPEN"
    assert not any("ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text for text in rig.texts)


def test_p1_4_partial_algo_child_blocks_release_and_is_cancelled(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.fire("jv-intent-1-t11", "0.2", "77", "1.3")
    child = rig.conn.execute(
        """
        SELECT exchange_id FROM assist_quick_order_ref
        WHERE intent_id=? AND role='algo_child' AND exchange_id='77'
        """,
        (LEDGER_INTENT,),
    ).fetchone()
    assert child is not None
    rig.world.orders.append(
        {
            "clientOrderId": "child-77",
            "orderId": "77",
            "status": "PARTIALLY_FILLED",
            "executedQty": "0.2",
            "origQty": "0.5",
            "symbol": SYMBOL,
            "side": "SELL",
            "type": "MARKET",
            "reduceOnly": True,
        }
    )
    rig.world.query_status["child-77"] = "PARTIALLY_FILLED"
    status = run_mixed_exit(rig.ctx()).status
    child_live = any(str(row.get("orderId")) == "77" for row in rig.world.orders)
    if child_live:
        assert status == "waiting"
        assert rig.state() != "RELEASED_OPEN"
    for _ in range(4):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
        if task is None:
            break
        run_task(rig.ctx(), task.kind)
    assert not any(str(row.get("orderId")) == "77" for row in rig.world.orders)
    assert not (
        rig.state() == "RELEASED_OPEN" and any(str(row.get("orderId")) == "77" for row in rig.world.orders)
    )


def test_p1_5_cleaned_requires_fresh_venue_proof(mixed_open: _Rig) -> None:
    rig = mixed_open
    our_stops = [
        dict(row)
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    ]
    assert our_stops
    old = our_stops[0]
    rig.fire("jv-intent-1-t11", "0.5", "77", "1.0")
    rig.fire("jv-intent-1-t21", "0.5", "78", "0.5")
    rig.conn.execute(
        """
        UPDATE assist_quick_attempt
        SET state='TERMINAL', terminal_outcome='CANCELED'
        WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2')
        """,
        (LEDGER_INTENT,),
    )
    rig.conn.commit()
    revived = dict(old)
    revived["algoStatus"] = "NEW"
    revived["quantity"] = "1"
    revived["side"] = "SELL"
    if not any(row.get("clientAlgoId") == old["clientAlgoId"] for row in rig.world.algos):
        rig.world.algos.append(revived)
    rig.world.query_status[str(old["clientAlgoId"])] = "NEW"
    rig.world.cancel_is_noop = True
    run_settle(rig.ctx())
    assert rig.state() != "CLEANED"
    assert str(old["clientAlgoId"]) in _algo_ids(rig)


def test_p1_5_released_alert_read_cannot_clean_a_live_stop(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_mixed_exit

    rig = mixed_open
    our_stops = [
        dict(row)
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    ]
    old = our_stops[0]
    assert _drive(rig) in {"done", "released"}
    _flatten(rig, "1.5", "1099")
    assert run_settle(rig.ctx()).detail == "owner_ack_needed"
    _clear_external(rig)
    real = protect_mixed_exit._alert_released_leftovers

    def _reappear(ctx: Any) -> None:
        revived = dict(old)
        revived["algoStatus"] = "NEW"
        revived["quantity"] = "1"
        revived["side"] = "SELL"
        if not any(row.get("clientAlgoId") == old["clientAlgoId"] for row in rig.world.algos):
            rig.world.algos.append(revived)
        rig.world.query_status[str(old["clientAlgoId"])] = "NEW"
        real(ctx)

    monkeypatch.setattr(protect_mixed_exit, "_alert_released_leftovers", _reappear)
    rig.world.cancel_is_noop = True
    run_settle(rig.ctx())
    assert str(old["clientAlgoId"]) in _algo_ids(rig)
    assert rig.state() != "CLEANED"


def test_p1_6_cleanup_runs_when_release_alert_write_fails(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_mixed_exit

    rig = mixed_open
    our_stops = [
        dict(row)
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    ]
    old = our_stops[0]
    real_notify = protect_mixed_exit.notify

    def _fail_release(ctx: Any, kind: str, **kwargs: Any) -> bool:
        if kind == "mixed_exit_released":
            return False
        return bool(real_notify(ctx, kind, **kwargs))

    monkeypatch.setattr(protect_mixed_exit, "notify", _fail_release)
    assert run_mixed_exit(rig.ctx()).status in {"done", "released"}
    monkeypatch.setattr(protect_mixed_exit, "notify", real_notify)
    revived = dict(old)
    revived["algoStatus"] = "NEW"
    revived["quantity"] = "1"
    revived["side"] = "SELL"
    rig.world.algos.append(revived)
    rig.world.query_status[str(old["clientAlgoId"])] = "NEW"
    real_emit = protect_mixed_exit.emit_raising

    def _boom(ctx: Any, kind: str, step: str, **detail: Any) -> None:
        if step == "release_alert_sent":
            raise sqlite3.OperationalError("release_alert_sent write failed")
        return real_emit(ctx, kind, step, **detail)

    monkeypatch.setattr(protect_mixed_exit, "emit_raising", _boom)
    run_released(rig.ctx())
    assert str(old["clientAlgoId"]) not in _our_algo_ids(rig)


def test_p1_6_refused_rearm_still_cancels_released_leftovers(mixed_open: _Rig) -> None:
    rig = mixed_open
    our_stops = [
        dict(row)
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    ]
    old = our_stops[0]
    assert _drive(rig) in {"done", "released"}
    revived = dict(old)
    revived["algoStatus"] = "NEW"
    revived["quantity"] = "1"
    revived["side"] = "SELL"
    rig.world.algos.append(revived)
    rig.world.query_status[str(old["clientAlgoId"])] = "NEW"
    _request_rearm(rig)
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert task is not None
    run_task(rig.ctx(), task.kind)
    assert str(old["clientAlgoId"]) not in _our_algo_ids(rig)
    assert rig.state() == "RELEASED_OPEN"


def test_p1_7_stale_restore_cannot_place_after_release(mixed_open: _Rig) -> None:
    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    assert rig.state() == "RELEASED_OPEN"
    before = _place_count(rig)
    restore_stop(rig.ctx())
    assert _place_count(rig) == before
    assert rig.state() == "RELEASED_OPEN"
    assert _our_algo_ids(rig) == set()


def test_p1_7_stale_close_cannot_overwrite_released_open(mixed_open: _Rig) -> None:
    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _trade(rig.exchange, rig.next_trade, "-0.5", order_id="1101")
    rig.next_trade += 1
    rig.set_position("1")
    rig.exchange.set_position("1")
    take_checkpoint(rig.ctx())
    close_bot(rig.ctx(), "guard")
    assert rig.state() == "RELEASED_OPEN"
    assert _market_closes(rig) == []


def test_p1_8_released_cleanup_stays_armed_after_losses_complete(mixed_open: _Rig) -> None:
    rig = mixed_open
    our_stops = [
        dict(row)
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    ]
    old = our_stops[0]
    assert _drive(rig) in {"done", "released"}
    _flatten(rig, "1.5", "1099")
    assert run_settle(rig.ctx()).detail == "owner_ack_needed"
    _clear_external(rig)
    revived = dict(old)
    revived["algoStatus"] = "NEW"
    revived["quantity"] = "1"
    revived["side"] = "SELL"
    rig.world.algos.append(revived)
    rig.world.query_status[str(old["clientAlgoId"])] = "NEW"
    rig.world.cancel_is_noop = True
    take_checkpoint(rig.ctx())
    rig.clock.wall = WALL + 301_000
    take_checkpoint(rig.ctx())
    ops = [
        str(row[0])
        for row in rig.conn.execute("SELECT detail_json FROM assist_quick_event WHERE kind='generation_flat'")
    ]
    assert any("losses_complete" in item for item in ops)
    assert rig.state() == "RELEASED_OPEN"
    armed = armed_rows(rig.conn, VENUE, rig.fp, now_ms=rig.clock.wall)
    assert SYMBOL in armed
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert task is not None
    assert task.kind in {TASK_RELEASED, TASK_OWNER}


def test_p1_9_lost_cancel_reconciles_against_the_target_order(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.script = ["accept_lost"]
    first = run_mixed_exit(rig.ctx())
    deletes = sum(1 for name, _ in rig.world.wire if name in {"cancel_algo", "cancel_order"})
    assert deletes >= 1
    for _ in range(3):
        run_mixed_exit(rig.ctx())
    later = sum(1 for name, _ in rig.world.wire if name in {"cancel_algo", "cancel_order"})
    assert later > deletes or _our_algo_ids(rig) == set()
    assert first.status in {"waiting", "done", "released"}
    if _our_algo_ids(rig) == set():
        assert rig.state() == "RELEASED_OPEN"
    held = rig.conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE intent_id=? AND leg='cancel' AND state='UNKNOWN_HELD'
        """,
        (LEDGER_INTENT,),
    ).fetchone()
    if held is not None:
        assert later > 1


def test_p1_10_ordinary_release_cancels_stop_when_flat_trade_lags(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "r9-p1-10.db")
    try:
        made.start()
        stops = [
            dict(row)
            for row in made.world.algos
            if row.get("orderType") == "STOP_MARKET" and str(row.get("clientAlgoId") or "").startswith("jv-")
        ]
        assert stops
        old = stops[0]
        assert release_intent(made.ctx()).status == "released"
        made.set_position("0")
        made.exchange.set_position("0")
        cp = take_checkpoint(made.ctx())
        assert not cp.complete
        assert "mismatch" in cp.reason
        assert cp.exchange_qty == 0
        run_released(made.ctx())
        run_settle(made.ctx())
        assert str(old["clientAlgoId"]) not in _algo_ids(made)
        made.set_position("0.4")
        made.exchange.set_position("0.4")
        assert str(old["clientAlgoId"]) not in _algo_ids(made)
        assert made.state() != "CLEANED"
    finally:
        made.close()
