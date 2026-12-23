"""Exit on mixed: cancel our orders, prove the cancels, close only the bot residual."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import PAPER, make_ctx
from tests.quick_live.test_ledger_matrix import _trade
from tests.quick_live.test_pr5_ladder_flow import COVERED, D, _Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE

from jarvise_assist.quick_live.client import PaperAdapter
from jarvise_assist.quick_live.guard_core import REPLACE_STOP, RESUME, GuardAction
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_pending, run_mixed_exit
from jarvise_assist.quick_live.protect_pool import TASK_MIXED_EXIT, TASK_RESTORE, choose_task, run_task
from jarvise_assist.quick_live.protect_settle import run_settle


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _owner_adds(rig: _Rig, qty: str, total: str) -> None:
    _trade(rig.exchange, rig.next_trade, qty, order_id="1002")
    rig.next_trade += 1
    rig.set_position(total)
    cp = take_checkpoint(rig.ctx())
    assert cp.complete, cp.reason
    assert cp.mixed


def _market_closes(rig: _Rig) -> list[dict[str, Any]]:
    return [info for name, info in rig.world.wire if name == "market_order"]


def _our_algo_ids(rig: _Rig) -> set[str]:
    return {
        str(row["clientAlgoId"])
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-")
    }


def _ingest_close_fill(rig: _Rig) -> None:
    """The FakeBinance market close does not move the ledger book; apply that fill."""
    closes = _market_closes(rig)
    if not closes:
        return
    qty = D(str(closes[-1]["qty"]))
    position = D(str(rig.fake.positions[0].position_amt)) if rig.fake.positions else D("0")
    left = position - qty
    attempt = rig.conn.execute(
        "SELECT attempt_id FROM assist_quick_attempt WHERE intent_id=? AND leg='close' ORDER BY created_at_ms DESC",
        (LEDGER_INTENT,),
    ).fetchone()
    order_id = str(8000 + rig.next_trade)
    rig.conn.execute(
        """
        INSERT INTO assist_quick_order_ref (
            venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role, created_at_ms
        ) VALUES (?, ?, ?, 'regular', ?, ?, ?, 'created', 1)
        """,
        (VENUE, rig.fp, SYMBOL, order_id, str(attempt["attempt_id"]), LEDGER_INTENT),
    )
    rig.conn.commit()
    _trade(rig.exchange, rig.next_trade, f"-{qty}", order_id=order_id)
    rig.next_trade += 1
    rig.set_position(str(left))
    rig.exchange.set_position(str(left))
    take_checkpoint(rig.ctx())


def _drive(rig: _Rig, passes: int = 8) -> str:
    status = ""
    for _ in range(passes):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
        if task is None:
            break
        if task.kind != TASK_MIXED_EXIT:
            break
        status = run_task(rig.ctx(), task.kind)
        if _market_closes(rig):
            _ingest_close_fill(rig)
            status = run_mixed_exit(rig.ctx()).status
        if status in {"done", "closed"}:
            break
    return status


@pytest.fixture
def mixed_open(tmp_path: Path) -> Any:
    made = _Rig(tmp_path, "mixed-exit.db")
    try:
        made.start()
        made.world.owner_stop(client="owner-stop", qty="0.5", trigger="80")
        _owner_adds(made, "0.5", "1.5")
        yield made
    finally:
        made.close()


def test_mixed_exit_cancels_our_orders_and_closes_only_the_bot_share(mixed_open: _Rig) -> None:
    rig = mixed_open
    owner_before = [row for row in rig.world.algos if row["clientAlgoId"] == "owner-stop"]
    assert owner_before
    status = _drive(rig)
    assert status in {"done", "closed"}
    assert _our_algo_ids(rig) == set()
    closes = _market_closes(rig)
    assert len(closes) == 1
    assert D(str(closes[0]["qty"])) == D("1")
    assert closes[0].get("reduce_only") is True
    assert D(str(rig.fake.positions[0].position_amt)) == D("0.5")
    assert any(row["clientAlgoId"] == "owner-stop" for row in rig.world.algos)
    assert not any(name == "place_algo_stop" for name, _ in rig.world.wire[3:])
    assert any("มีไม้ของพี่ปนเข้ามา" in text for text in rig.texts)
    assert any("ปิดส่วนของบอทแล้ว เหลือ 0.5" in text for text in rig.texts)
    assert not any("ปิดทั้งหมดรวมของพี่" in text for text in rig.texts)


def test_unproven_cancel_sends_no_close_and_alerts_waiting_once(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    for _ in range(2):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
        assert task is not None and task.kind == TASK_MIXED_EXIT
        assert run_task(rig.ctx(), task.kind) == "waiting"
        assert _market_closes(rig) == []
    assert sum(1 for text in rig.texts if "ยังยืนยันการยกเลิกคำสั่งของบอทไม่ได้" in text) == 1
    rig.world.cancel_is_noop = False
    assert _drive(rig) in {"done", "closed"}
    assert len(_market_closes(rig)) == 1


def test_tp1_fill_during_cancel_window_closes_the_fresh_residual(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
    assert task is not None and task.kind == TASK_MIXED_EXIT
    assert run_task(rig.ctx(), task.kind) == "waiting"
    rig.fire("jv-intent-1-t11", "0.5", "77", "1")
    cp = take_checkpoint(rig.ctx())
    assert cp.bot_qty == D("0.5")
    rig.world.cancel_is_noop = False
    assert _drive(rig) in {"done", "closed"}
    closes = _market_closes(rig)
    assert len(closes) == 1
    assert D(str(closes[0]["qty"])) == D("0.5")
    assert D(str(closes[0]["qty"])) <= D("0.5")


def test_owner_exit_before_close_still_finishes_flat(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
    assert task is not None
    assert run_task(rig.ctx(), task.kind) == "waiting"
    _trade(rig.exchange, rig.next_trade, "-0.5", order_id="1003")
    rig.next_trade += 1
    rig.set_position("1")
    take_checkpoint(rig.ctx())
    rig.world.cancel_is_noop = False
    assert _drive(rig) in {"done", "closed"}
    assert rig.fake.positions == []
    assert rig.state() in {"SETTLING", "SETTLE_PENDING", "FLAT", "CLEANED"}
    run_settle(rig.ctx())


def test_restart_between_cancel_proof_and_close_does_not_duplicate_the_close(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
    assert task is not None
    assert run_task(rig.ctx(), task.kind) == "waiting"
    assert mixed_exit_pending(rig.conn, LEDGER_INTENT)
    rig.world.cancel_is_noop = False
    # A fresh context is the restart: the started event is what resumes the exit.
    assert run_mixed_exit(rig.ctx()).status in {"done", "closed", "waiting"}
    _drive(rig)
    assert len(_market_closes(rig)) == 1


def test_dry_run_mixed_exit_sends_no_writes(mixed_open: _Rig) -> None:
    rig = mixed_open
    sent = list(rig.world.wire)
    ctx = make_ctx(
        rig.conn,
        rig.fp,
        rig.world,
        rig.clock,
        rig.texts,
        route=PAPER,
        writer=PaperAdapter(rig.world),
        intent_id=LEDGER_INTENT,
    )
    result = run_mixed_exit(ctx)
    assert result.status == "dry_run"
    assert rig.world.wire == sent
    assert _market_closes(rig) == []


def test_a_flip_does_not_start_a_mixed_exit(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "mixed-exit-flip.db")
    try:
        made.start()
        _trade(made.exchange, made.next_trade, "-2.5", order_id="1002")
        made.next_trade += 1
        made.set_position("-1.5")
        take_checkpoint(made.ctx())
        mismatch = (
            GuardAction(RESUME, SYMBOL, "covered", LEDGER_INTENT),
            GuardAction("ALERT_ONLY", SYMBOL, "side_mismatch", LEDGER_INTENT),
        )
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, mismatch)
        assert task is None or task.kind != TASK_MIXED_EXIT
        assert run_mixed_exit(made.ctx()).status in {"flip", "held", "nothing"}
        assert _market_closes(made) == []
    finally:
        made.close()


def test_unknown_held_stop_blocks_the_close_until_the_attempt_is_terminal(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = mixed_open
    rig.conn.execute(
        "UPDATE assist_quick_attempt SET state='UNKNOWN_HELD' WHERE intent_id=? AND leg='sl'",
        (LEDGER_INTENT,),
    )
    rig.conn.commit()

    def _no_query(**_kw: Any) -> None:
        raise RuntimeError("query failed")

    monkeypatch.setattr(rig.world, "query_algo_order", _no_query)
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert _market_closes(rig) == []
    monkeypatch.undo()
    rig.conn.execute(
        """
        UPDATE assist_quick_attempt
        SET state='TERMINAL', terminal_outcome='CANCELED'
        WHERE intent_id=? AND leg='sl'
        """,
        (LEDGER_INTENT,),
    )
    rig.conn.commit()
    rig.world.algos = [
        row
        for row in rig.world.algos
        if row["orderType"] != "STOP_MARKET" or row["clientAlgoId"] == "owner-stop"
    ]
    assert _drive(rig) in {"done", "closed"}
    assert len(_market_closes(rig)) == 1


def test_a_tp_accepted_but_not_resting_as_new_blocks_the_close(mixed_open: _Rig) -> None:
    rig = mixed_open
    tp = next(row for row in rig.world.algos if row["clientAlgoId"] == "jv-intent-1-t11")
    tp["algoStatus"] = "TRIGGERING"
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert _market_closes(rig) == []


def test_a_sent_attempt_with_no_live_targets_blocks_the_close(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.algos = [row for row in rig.world.algos if row["clientAlgoId"] == "owner-stop"]
    rig.conn.execute(
        "UPDATE assist_quick_attempt SET state='SENT' WHERE intent_id=? AND leg='tp1'",
        (LEDGER_INTENT,),
    )
    rig.conn.commit()
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert _market_closes(rig) == []


def test_ledger_mixed_but_checkpoint_not_mixed_does_not_starve_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _Rig(tmp_path, "mixed-exit-disagree.db")
    try:
        made.start()
        monkeypatch.setattr(
            "jarvise_assist.quick_live.protect_mixed_exit._ledger_qtys",
            lambda *_a, **_k: (D("1"), D("0.5")),
        )
        restore = (GuardAction(REPLACE_STOP, SYMBOL, "unprotected", LEDGER_INTENT),)
        first = choose_task(made.conn, VENUE, made.fp, SYMBOL, restore)
        assert first is not None and first.kind == TASK_MIXED_EXIT
        assert run_mixed_exit(made.ctx()).status == "nothing"
        second = choose_task(made.conn, VENUE, made.fp, SYMBOL, restore)
        assert second is not None and second.kind == TASK_RESTORE
        _trade(made.exchange, made.next_trade, "0.1", order_id="1009")
        made.next_trade += 1
        made.set_position("1.1")
        take_checkpoint(made.ctx())
        again = choose_task(made.conn, VENUE, made.fp, SYMBOL, restore)
        assert again is not None and again.kind == TASK_MIXED_EXIT
    finally:
        made.close()
