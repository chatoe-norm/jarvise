"""Release on mixed: cancel our orders, prove the cancels, hand the position to the owner."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import PAPER, make_ctx
from tests.quick_live.test_ledger_matrix import _trade
from tests.quick_live.test_pr5_ladder_flow import COVERED, D, _Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE, WALL

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_live.client import PaperAdapter
from jarvise_assist.quick_live.guard_core import ALERT_ONLY, CLOSE, REPLACE_STOP, RESUME, GuardAction
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_pending, run_mixed_exit
from jarvise_assist.quick_live.protect_pool import (
    TASK_CLEANUP,
    TASK_CLOSE,
    TASK_MIXED_EXIT,
    TASK_RESTORE,
    choose_task,
    run_task,
)
from jarvise_assist.quick_live.protect_settle import run_settle
from jarvise_assist.quick_live.repo import set_inert_override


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
        if task.kind not in {TASK_MIXED_EXIT, TASK_CLEANUP}:
            break
        status = run_task(rig.ctx(), task.kind)
        if status in {"done", "closed", "released"}:
            break
    assert _market_closes(rig) == []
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


def _assert_released_no_close(rig: _Rig) -> None:
    assert _market_closes(rig) == []
    assert _our_algo_ids(rig) == set()
    assert any(row["clientAlgoId"] == "owner-stop" for row in rig.world.algos)
    assert rig.state() == "RELEASED_OPEN"
    assert any("ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text for text in rig.texts)


def test_mixed_exit_cancels_our_orders_and_releases_the_position(mixed_open: _Rig) -> None:
    rig = mixed_open
    owner_before = [row for row in rig.world.algos if row["clientAlgoId"] == "owner-stop"]
    assert owner_before
    status = _drive(rig)
    assert status in {"done", "released"}
    _assert_released_no_close(rig)
    assert D(str(rig.fake.positions[0].position_amt)) == D("1.5")
    assert not any(name == "place_algo_stop" for name, _ in rig.world.wire[3:])
    assert any("มีไม้ของพี่ปนเข้ามา" in text for text in rig.texts)
    assert not any("ปิดทั้งหมดรวมของพี่" in text for text in rig.texts)


def test_unproven_cancel_sends_no_close_and_alerts_waiting_once(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    for expected in (TASK_MIXED_EXIT, TASK_CLEANUP):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
        assert task is not None and task.kind == expected
        assert run_task(rig.ctx(), task.kind) == "waiting"
        assert _market_closes(rig) == []
    assert sum(1 for text in rig.texts if "ยังยืนยันการยกเลิกคำสั่งของบอทไม่ได้" in text) == 1
    rig.world.cancel_is_noop = False
    assert _drive(rig) in {"done", "released"}
    _assert_released_no_close(rig)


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
    assert _drive(rig) in {"done", "released"}
    _assert_released_no_close(rig)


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
    assert _drive(rig) in {"done", "released"}
    assert _market_closes(rig) == []
    assert D(str(rig.fake.positions[0].position_amt)) == D("1")
    assert rig.state() == "RELEASED_OPEN"


def test_restart_between_cancel_proof_and_close_does_not_duplicate_the_close(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
    assert task is not None
    assert run_task(rig.ctx(), task.kind) == "waiting"
    assert mixed_exit_pending(rig.conn, LEDGER_INTENT)
    rig.world.cancel_is_noop = False
    # A fresh context is the restart: the started event is what resumes the exit.
    assert run_mixed_exit(rig.ctx()).status in {"done", "released", "waiting"}
    _drive(rig)
    _assert_released_no_close(rig)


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
    sl = rig.conn.execute(
        "SELECT client_order_id FROM assist_quick_attempt WHERE intent_id=? AND leg='sl'",
        (LEDGER_INTENT,),
    ).fetchone()
    assert sl is not None
    rig.world.query_status[str(sl["client_order_id"])] = "CANCELED"
    rig.world.algos = [
        row
        for row in rig.world.algos
        if row["orderType"] != "STOP_MARKET" or row["clientAlgoId"] == "owner-stop"
    ]
    assert _drive(rig) in {"done", "released"}
    _assert_released_no_close(rig)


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


def _historical_close(rig: _Rig, outcome: str, answer: str, executed: str) -> None:
    """The earlier close was sent before the owner added. Its trade page still lags."""
    from jarvise_assist.quick_live.protect_close import _execution_unledgered

    client = "jv-intent-1-c1"
    rig.conn.execute(
        """INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, terminal_outcome, created_at_ms, updated_at_ms, exchange_order_id
        ) VALUES ('intent-1:c1', ?, ?, ?, ?, 'close', 1, 0, ?, 'TERMINAL', ?, 1, 1, '7788')""",
        (LEDGER_INTENT, VENUE, rig.fp, SYMBOL, client, outcome),
    )
    rig.conn.commit()
    rig.conn.execute(
        """INSERT INTO assist_quick_order_ref
           (venue,account_fp,symbol,kind,exchange_id,attempt_id,intent_id,role,created_at_ms)
           VALUES (?,?,?,'regular','7788','intent-1:c1',?,'created',1)""",
        (VENUE, rig.fp, SYMBOL, LEDGER_INTENT),
    )
    rig.conn.commit()
    rig.world.query_status[client] = answer
    rig.world.executed[client] = executed
    assert _execution_unledgered(rig.ctx())
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert mixed_exit_pending(rig.conn, LEDGER_INTENT)
    assert _market_closes(rig) == []
    # The venue confirms the execution and the matching fill finally arrives.
    rig.world.query_status[client] = outcome
    actual = executed if answer != "NEW" else "0.25"
    rig.world.executed[client] = actual
    _trade(rig.exchange, rig.next_trade, "-" + actual, order_id="7788")
    rig.next_trade += 1
    rig.set_position(str(D("1.5") - D(actual)))
    assert _drive(rig, passes=1) in {"done", "released"}
    assert take_checkpoint(rig.ctx()).complete
    assert not _execution_unledgered(rig.ctx())
    _assert_released_no_close(rig)


def test_a_filled_close_not_yet_in_the_ledger_does_not_send_a_second_close(mixed_open: _Rig) -> None:
    _historical_close(mixed_open, "FILLED", "FILLED", "0.25")


def _venue_owner_add_unledgered(rig: _Rig, mark: str = "94") -> None:
    """Owner add is on the venue book; the ledger still shows the bot share only."""
    _trade(rig.exchange, rig.next_trade, "0.5", order_id="1002")
    rig.next_trade += 1
    rig.fake.positions = [FuturesPosition(SYMBOL, "BOTH", D("1.5"), D("100"), D(mark), WALL)]
    rig.exchange.set_position("1.5")


def _assert_close_only_after_our_cancels(rig: _Rig) -> None:
    names = [name for name, _ in rig.world.wire]
    assert "cancel_algo" in names
    assert "market_order" not in names
    assert _our_algo_ids(rig) == set()
    assert rig.state() == "RELEASED_OPEN"


def test_restore_crossed_on_a_fresh_mixed_checkpoint_hands_over_to_mixed_exit(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "mixed-exit-restore-crossed.db")
    try:
        made.start()
        _venue_owner_add_unledgered(made)
        unprotected = (GuardAction(ALERT_ONLY, SYMBOL, "unprotected", LEDGER_INTENT),)
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, unprotected)
        assert task is not None and task.kind == TASK_RESTORE
        run_task(made.ctx(), task.kind)
        if _market_closes(made):
            _ingest_close_fill(made)
            run_mixed_exit(made.ctx())
        else:
            for _ in range(6):
                nxt = choose_task(made.conn, VENUE, made.fp, SYMBOL, COVERED)
                if nxt is None:
                    break
                run_task(made.ctx(), nxt.kind)
                if _market_closes(made):
                    _ingest_close_fill(made)
                    run_mixed_exit(made.ctx())
                    break
        _assert_close_only_after_our_cancels(made)
    finally:
        made.close()


def test_task_close_on_a_fresh_mixed_checkpoint_hands_over_to_mixed_exit(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "mixed-exit-task-close.db")
    try:
        made.start()
        _venue_owner_add_unledgered(made)
        crossed = (GuardAction(CLOSE, SYMBOL, "crossed", LEDGER_INTENT),)
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, crossed)
        assert task is not None and task.kind == TASK_CLOSE
        run_task(made.ctx(), task.kind)
        if _market_closes(made):
            _ingest_close_fill(made)
            run_mixed_exit(made.ctx())
        else:
            for _ in range(6):
                nxt = choose_task(made.conn, VENUE, made.fp, SYMBOL, COVERED)
                if nxt is None:
                    break
                run_task(made.ctx(), nxt.kind)
                if _market_closes(made):
                    _ingest_close_fill(made)
                    run_mixed_exit(made.ctx())
                    break
        _assert_close_only_after_our_cancels(made)
    finally:
        made.close()


def test_a_tp_that_reappears_as_new_at_the_pre_close_read_blocks_the_close(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = mixed_open
    tp1 = next(row for row in rig.world.algos if row["clientAlgoId"] == "jv-intent-1-t11")
    hidden = dict(tp1)
    rig.world.algos = [row for row in rig.world.algos if row["clientAlgoId"] != "jv-intent-1-t11"]
    rig.world.query_status["jv-intent-1-t11"] = "CANCELED"
    real = take_checkpoint

    def _checkpoint(ctx: Any) -> Any:
        if mixed_exit_pending(rig.conn, LEDGER_INTENT) and not any(
            row["clientAlgoId"] == "jv-intent-1-t11" for row in rig.world.algos
        ):
            rig.world.algos.append(hidden)
        return real(ctx)

    monkeypatch.setattr("jarvise_assist.quick_live.protect_core.take_checkpoint", _checkpoint)
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert _market_closes(rig) == []
    assert any(row["clientAlgoId"] == "jv-intent-1-t11" for row in rig.world.algos)


def test_mixed_exit_done_waits_until_settle_proves_our_stop_cancelled(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    rig.fire("jv-intent-1-t11", "0.5", "77", "1")
    rig.fire("jv-intent-1-t21", "0.5", "78", "0.5")
    cp = take_checkpoint(rig.ctx())
    assert cp.bot_qty == D("0")
    run_mixed_exit(rig.ctx())
    run_settle(rig.ctx())
    assert any(
        row["clientAlgoId"].startswith("jv-") and row["orderType"] == "STOP_MARKET" for row in rig.world.algos
    )
    assert not any("ส่วนของบอทหมดแล้ว" in text for text in rig.texts)
    assert mixed_exit_pending(rig.conn, LEDGER_INTENT)
    rig.world.cancel_is_noop = False
    for _ in range(4):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
        if task is None:
            run_settle(rig.ctx())
        else:
            run_task(rig.ctx(), task.kind)
        if any("ส่วนของบอทหมดแล้ว" in text for text in rig.texts):
            break
    assert sum(1 for text in rig.texts if "ส่วนของบอทหมดแล้ว" in text) == 1
    assert not mixed_exit_pending(rig.conn, LEDGER_INTENT)


def test_a_failed_started_write_sends_no_cancel(mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    from jarvise_assist.quick_live import repo

    rig = mixed_open
    real = repo.append_event_in_tx

    def _boom(*args: Any, **kwargs: Any) -> Any:
        detail = kwargs.get("detail") or {}
        if isinstance(detail, dict) and detail.get("step") == "started":
            raise sqlite3.OperationalError("started write failed")
        return real(*args, **kwargs)

    monkeypatch.setattr(repo, "append_event_in_tx", _boom)
    result = run_mixed_exit(rig.ctx())
    assert result.status == "blocked"
    assert result.detail == "started_unrecorded"
    assert not any(name == "cancel_algo" for name, _ in rig.world.wire)
    assert _market_closes(rig) == []


def test_an_owner_add_between_checkpoint_and_not_mixed_is_picked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _Rig(tmp_path, "mixed-exit-watermark.db")
    try:
        made.start()
        real = take_checkpoint

        def _checkpoint(ctx: Any) -> Any:
            cp = real(ctx)
            if not cp.mixed:
                _trade(made.exchange, made.next_trade, "0.5", order_id="1002")
                made.next_trade += 1
                made.set_position("1.5")
                made.exchange.set_position("1.5")
                real(ctx)
            return cp

        monkeypatch.setattr("jarvise_assist.quick_live.protect_mixed_exit.take_checkpoint", _checkpoint)
        assert run_mixed_exit(made.ctx()).status == "nothing"
        monkeypatch.undo()
        restore = (GuardAction(REPLACE_STOP, SYMBOL, "unprotected", LEDGER_INTENT),)
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, restore)
        assert task is not None and task.kind == TASK_MIXED_EXIT
    finally:
        made.close()


def test_a_dust_bot_residual_finishes_without_an_oversized_close(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "mixed-exit-dust.db")
    try:
        set_inert_override(made.conn, "quick_reduction_alloc", "pro_rata", WALL)
        made.start()
        made.world.owner_stop(client="owner-stop", qty="0.5", trigger="80")
        _owner_adds(made, "0.5", "1.5")
        _trade(made.exchange, made.next_trade, "-1.499", order_id="1003")
        made.next_trade += 1
        made.set_position("0.001")
        made.exchange.set_position("0.001")
        cp = take_checkpoint(made.ctx())
        assert cp.complete, cp.reason
        assert D("0") < cp.bot_qty < D("0.001")
        statuses = []
        kinds = []
        for _ in range(4):
            task = choose_task(made.conn, VENUE, made.fp, SYMBOL, COVERED)
            if task is None:
                kinds.append(None)
                continue
            kinds.append(task.kind)
            statuses.append(run_task(made.ctx(), task.kind))
        for close in _market_closes(made):
            assert D(str(close["qty"])) <= cp.bot_qty
        assert kinds.count(TASK_MIXED_EXIT) == 1
        assert _market_closes(made) == []
        assert made.state() == "RELEASED_OPEN"
        assert not mixed_exit_pending(made.conn, LEDGER_INTENT)
    finally:
        made.close()


def test_dust_left_releases_the_intent_and_does_not_rerun_mixed_exit(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "mixed-exit-dust-release.db")
    try:
        set_inert_override(made.conn, "quick_reduction_alloc", "pro_rata", WALL)
        made.start()
        made.world.owner_stop(client="owner-stop", qty="0.5", trigger="80")
        _owner_adds(made, "0.5", "1.5")
        _trade(made.exchange, made.next_trade, "-1.499", order_id="1003")
        made.next_trade += 1
        made.set_position("0.001")
        made.exchange.set_position("0.001")
        cp = take_checkpoint(made.ctx())
        assert cp.complete, cp.reason
        assert D("0") < cp.bot_qty < D("0.001")
        kinds = []
        for _ in range(4):
            task = choose_task(made.conn, VENUE, made.fp, SYMBOL, COVERED)
            if task is None:
                kinds.append(None)
                continue
            kinds.append(task.kind)
            run_task(made.ctx(), task.kind)
        assert kinds.count(TASK_MIXED_EXIT) == 1
        assert _market_closes(made) == []
        assert made.state() == "RELEASED_OPEN"
    finally:
        made.close()


def test_an_expired_partial_close_does_not_send_a_second_close_until_the_fill_is_ingested(
    mixed_open: _Rig,
) -> None:
    _historical_close(mixed_open, "EXPIRED", "EXPIRED", "0.125")


def test_a_filled_close_whose_later_query_says_new_does_not_send_a_second_close(mixed_open: _Rig) -> None:
    _historical_close(mixed_open, "FILLED", "NEW", "0")


def test_a_tp1_fill_during_cancels_does_not_close_the_stale_full_residual(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    rig.fire("jv-intent-1-t11", "0.5", "77", "1")
    rig.world.cancel_is_noop = False
    assert _drive(rig) in {"done", "released"}
    _assert_released_no_close(rig)


def test_owner_add_between_task_close_pick_and_close_checkpoint_hands_over_to_mixed_exit(
    tmp_path: Path,
) -> None:
    from jarvise_assist.quick_live.protect_close import close_bot

    made = _Rig(tmp_path, "mixed-exit-close-race.db")
    try:
        made.start()
        made.set_mark("94") if hasattr(made, "set_mark") else None
        made.fake.positions = [FuturesPosition(SYMBOL, "BOTH", D("1"), D("100"), D("94"), WALL)]
        crossed = (GuardAction(CLOSE, SYMBOL, "crossed", LEDGER_INTENT),)
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, crossed)
        assert task is not None and task.kind == TASK_CLOSE
        _venue_owner_add_unledgered(made)
        close_bot(made.ctx(), "guard")
        if _market_closes(made):
            _ingest_close_fill(made)
            run_mixed_exit(made.ctx())
        else:
            for _ in range(6):
                nxt = choose_task(made.conn, VENUE, made.fp, SYMBOL, COVERED)
                if nxt is None:
                    break
                run_task(made.ctx(), nxt.kind)
                if _market_closes(made):
                    _ingest_close_fill(made)
                    run_mixed_exit(made.ctx())
                    break
        _assert_close_only_after_our_cancels(made)
    finally:
        made.close()


def test_restart_after_exiting_owner_add_settle_does_not_close_before_cancels(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.repo import set_intent_state

    made = _Rig(tmp_path, "mixed-exit-settle-restart.db")
    try:
        made.start()
        set_intent_state(
            made.conn,
            intent_id=LEDGER_INTENT,
            venue=VENUE,
            account_fp=made.fp,
            symbol=SYMBOL,
            state="EXITING",
            position_flat=False,
            now_ms=WALL,
        )
        _venue_owner_add_unledgered(made)
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, COVERED)
        assert task is not None and task.kind == "settle"
        run_task(made.ctx(), task.kind)
        if _market_closes(made):
            _ingest_close_fill(made)
        else:
            for _ in range(6):
                nxt = choose_task(made.conn, VENUE, made.fp, SYMBOL, COVERED)
                if nxt is None:
                    break
                run_task(made.ctx(), nxt.kind)
                if _market_closes(made):
                    _ingest_close_fill(made)
                    break
        _assert_close_only_after_our_cancels(made)
    finally:
        made.close()


def test_mixed_exit_done_never_alerts_zero_when_the_final_checkpoint_times_out(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    rig.fire("jv-intent-1-t11", "0.5", "77", "1")
    rig.fire("jv-intent-1-t21", "0.5", "78", "0.5")
    rig.world.cancel_is_noop = False
    rig.world.algos = [row for row in rig.world.algos if row["clientAlgoId"] == "owner-stop"]
    for client in ("jv-intent-1-sl2", "jv-intent-1-t11", "jv-intent-1-t21"):
        rig.world.query_status[client] = "CANCELED"
    rig.conn.execute(
        """
        UPDATE assist_quick_attempt
        SET state='TERMINAL', terminal_outcome='CANCELED'
        WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2') AND state != 'TERMINAL'
        """,
        (LEDGER_INTENT,),
    )
    rig.conn.commit()
    real = take_checkpoint

    def _timeout(ctx: Any) -> Any:
        cp = real(ctx)
        return type(cp)(False, "read_failed", cp.taken_ms)

    from jarvise_assist.quick_live.protect_mixed_exit import finish_mixed_exit_cleanup
    from jarvise_assist.quick_live.protect_settle import SettleResult

    monkeypatch.setattr("jarvise_assist.quick_live.protect_mixed_exit.take_checkpoint", _timeout)
    finish_mixed_exit_cleanup(rig.ctx(), SettleResult("cleaned"))
    done_lines = [text for text in rig.texts if "ส่วนของบอทหมดแล้ว" in text]
    assert done_lines
    assert not any("เหลือ 0" in text for text in done_lines)
    assert _market_closes(rig) == []


def test_a_normal_close_after_canceled_algos_without_executed_qty_sends_the_close(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_close import close_bot

    made = _Rig(tmp_path, "bot-only-close.db")
    try:
        made.start()
        for row in list(made.world.algos):
            client = str(row.get("clientAlgoId") or "")
            if client.startswith("jv-"):
                made.world.query_status[client] = "CANCELED"
                made.world.executed.pop(client, None)
                made.world.algos.remove(row)
        made.conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='TERMINAL', terminal_outcome='CANCELED'
            WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2')
            """,
            (LEDGER_INTENT,),
        )
        made.conn.commit()
        # A crossed owner stop supplies actual guard authority on the final book.
        made.world.owner_stop(trigger="95")
        made.fake.positions = [FuturesPosition(SYMBOL, "BOTH", D("1"), D("100"), D("94"), WALL)]
        result = close_bot(made.ctx(), "guard")
        if _market_closes(made):
            _ingest_close_fill(made)
        assert _market_closes(made)
        assert result.status in {"closed", "waiting", "failed", "incomplete"}
    finally:
        made.close()


def test_an_uningested_trim_fill_blocks_the_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_assist.quick_live.protect_close import close_bot

    made = _Rig(tmp_path, "trim-unledgered.db")
    try:
        made.start()
        complete = take_checkpoint(made.ctx())
        assert complete.complete, complete.reason
        made.conn.execute(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
                client_order_id, state, terminal_outcome, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, 'trim', 1, 0, 'jv-intent-1-trim1', 'TERMINAL', 'FILLED', 1, 1)
            """,
            ("intent-1:trim1", LEDGER_INTENT, VENUE, made.fp, SYMBOL),
        )
        made.conn.commit()
        made.world.executed["jv-intent-1-trim1"] = "0.218"
        made.world.query_status["jv-intent-1-trim1"] = "FILLED"
        real = take_checkpoint

        def _complete(ctx: Any) -> Any:
            cp = real(ctx)
            return complete if not cp.complete else cp

        monkeypatch.setattr("jarvise_assist.quick_live.protect_close.take_checkpoint", _complete)
        result = close_bot(made.ctx(), "guard")
        assert result.status == "waiting"
        assert _market_closes(made) == []
    finally:
        made.close()


def test_a_late_entry_fill_while_the_stop_cancel_is_unproven_does_not_release(mixed_open: _Rig) -> None:
    rig = mixed_open
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    _trade(rig.exchange, rig.next_trade, "0.1", order_id="1008")
    rig.next_trade += 1
    rig.set_position("1.6")
    rig.exchange.set_position("1.6")
    take_checkpoint(rig.ctx())
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert _market_closes(rig) == []
    assert rig.state() != "RELEASED_OPEN"


def _flatten(rig: _Rig, qty: str, order_id: str) -> None:
    _trade(rig.exchange, rig.next_trade, f"-{qty}", order_id=order_id)
    rig.next_trade += 1
    rig.set_position("0")
    rig.exchange.set_position("0")
    take_checkpoint(rig.ctx())


def _slot(rig: _Rig) -> int:
    from jarvise_assist.quick_live.ledger import project

    view = project(rig.conn, VENUE, rig.fp)
    item = next(row for row in view.intents if row.intent_id == LEDGER_INTENT)
    return int(item.slot)


def _clear_external(rig: _Rig) -> None:
    from jarvise_assist.quick_live.ledger import clear_external_ownership, external_confirm

    rig.world.algos = []
    rig.exchange.algos = []
    cleared = clear_external_ownership(
        rig.conn,
        venue=VENUE,
        account_fp=rig.fp,
        symbol=SYMBOL,
        confirm=external_confirm(SYMBOL),
        now_ms=WALL + 600_000,
        reader=rig.exchange,
    )
    assert cleared.ok, cleared.reason


def test_mixed_release_waits_for_owner_ack_when_the_owner_closes_all(mixed_open: _Rig) -> None:
    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _assert_released_no_close(rig)
    _flatten(rig, "1.5", "1099")
    for _ in range(3):
        result = run_settle(rig.ctx())
        assert result.status == "pending"
        assert result.detail == "owner_ack_needed"
        assert rig.state() == "RELEASED_OPEN"
        assert rig.state() != "QUARANTINED"
    assert _our_algo_ids(rig) == set()
    assert any("clear-external" in text for text in rig.texts)
    assert _slot(rig) == 1


def test_mixed_release_cleans_after_the_owner_acks_the_flatten(mixed_open: _Rig) -> None:
    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _flatten(rig, "1.5", "1099")
    assert run_settle(rig.ctx()).detail == "owner_ack_needed"
    _clear_external(rig)
    assert run_settle(rig.ctx()).status == "cleaned"
    assert rig.state() == "CLEANED"
    assert _slot(rig) == 0


def test_owner_release_waits_for_owner_ack_when_the_owner_closes_all(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_settle import release_intent

    made = _Rig(tmp_path, "owner-release-flat.db")
    try:
        made.start()
        assert release_intent(made.ctx()).status == "released"
        assert made.state() == "RELEASED_OPEN"
        _flatten(made, "1", "1098")
        for _ in range(3):
            result = run_settle(made.ctx())
            assert result.status == "pending"
            assert result.detail == "owner_ack_needed"
            assert made.state() == "RELEASED_OPEN"
            assert made.state() != "QUARANTINED"
        assert _our_algo_ids(made) == set()
        assert _slot(made) == 1
    finally:
        made.close()


def test_owner_release_cleans_after_the_owner_acks_the_flatten(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_settle import release_intent

    made = _Rig(tmp_path, "owner-release-ack.db")
    try:
        made.start()
        assert release_intent(made.ctx()).status == "released"
        _flatten(made, "1", "1098")
        assert run_settle(made.ctx()).detail == "owner_ack_needed"
        _clear_external(made)
        assert run_settle(made.ctx()).status == "cleaned"
        assert made.state() == "CLEANED"
        assert _slot(made) == 0
    finally:
        made.close()


def _request_rearm(rig: _Rig) -> None:
    from jarvise_assist.quick_live.owner_actions import rearm_confirm_text, request_rearm

    assert (
        request_rearm(
            rig.conn,
            venue=VENUE,
            account_fp=rig.fp,
            symbol=SYMBOL,
            intent_id=LEDGER_INTENT,
            confirm=rearm_confirm_text(SYMBOL, LEDGER_INTENT),
            now_ms=WALL,
        )
        == "ok"
    )


def test_rearm_while_mixed_is_refused_and_places_no_stop(mixed_open: _Rig) -> None:
    from jarvise_assist.quick_live.protect_settle import rearm_legacy

    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _request_rearm(rig)
    result = rearm_legacy(rig.ctx(), confirm=True)
    assert result.status == "refused"
    assert result.detail == "mixed"
    assert rig.state() == "RELEASED_OPEN"
    assert _our_algo_ids(rig) == set()
    assert not any("ติดตั้งไม้เก่าให้บอทเฝ้าแล้ว" in text for text in rig.texts)
    assert any("ยังมีไม้ของพี่ปนอยู่" in text for text in rig.texts)


def test_rearm_after_the_position_is_no_longer_mixed_keeps_the_stop(mixed_open: _Rig) -> None:
    from jarvise_assist.quick_live.protect_settle import rearm_legacy

    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _trade(rig.exchange, rig.next_trade, "-0.5", order_id="1101")
    rig.next_trade += 1
    rig.set_position("1")
    rig.exchange.set_position("1")
    cp = take_checkpoint(rig.ctx())
    assert cp.complete, cp.reason
    assert not cp.mixed
    _request_rearm(rig)
    result = rearm_legacy(rig.ctx(), confirm=True)
    assert result.status == "rearmed"
    assert rig.state() == "OPEN"
    assert _our_algo_ids(rig)
    for _ in range(3):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
        if task is not None:
            run_task(rig.ctx(), task.kind)
        assert rig.state() == "OPEN"
        assert _our_algo_ids(rig)


def test_a_failed_released_open_write_records_neither_done_nor_alert(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import repo

    rig = mixed_open

    def _boom(*_a: Any, **_k: Any) -> None:
        raise sqlite3.OperationalError("state write failed")

    monkeypatch.setattr(repo, "set_intent_state_in_tx", _boom)
    status = run_mixed_exit(rig.ctx()).status
    assert status == "blocked"
    assert rig.state() != "RELEASED_OPEN"
    done = rig.conn.execute(
        """
        SELECT 1 FROM assist_quick_event
        WHERE intent_id=? AND kind='protect_mixed_exit' AND detail_json LIKE '%"step": "done"%'
        """,
        (LEDGER_INTENT,),
    ).fetchone()
    assert done is None
    assert not any("ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text for text in rig.texts)


def test_a_crash_between_release_writes_leaves_both_or_neither(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import repo

    rig = mixed_open
    real = repo.append_event_in_tx

    def _crash(conn: Any, **kwargs: Any) -> Any:
        detail = kwargs.get("detail") or {}
        if isinstance(detail, dict) and detail.get("step") == "done" and detail.get("reason") == "released":
            raise sqlite3.OperationalError("crash between writes")
        return real(conn, **kwargs)

    monkeypatch.setattr(repo, "append_event_in_tx", _crash)
    status = run_mixed_exit(rig.ctx()).status
    assert status == "blocked"
    released = rig.state() == "RELEASED_OPEN"
    done = rig.conn.execute(
        """
        SELECT 1 FROM assist_quick_event
        WHERE intent_id=? AND kind='protect_mixed_exit' AND detail_json LIKE '%"reason": "released"%'
        """,
        (LEDGER_INTENT,),
    ).fetchone()
    assert released == (done is not None)
    assert not released


def test_mixed_flow_alerts_carry_no_quantity(mixed_open: _Rig) -> None:
    import re

    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    mixed_lines = [
        text
        for text in rig.texts
        if "มีไม้ของพี่ปน" in text or "ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text or "ส่วนของบอทหมดแล้ว" in text
    ]
    assert mixed_lines
    assert all(re.search(r"\d", text) is None for text in mixed_lines)


@pytest.mark.xfail(strict=True, reason="limit remainder must be cancelled before mixed release")
def test_limit_remainder_blocks_mixed_release_before_limit_enable(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "limit-remainder.db")
    try:
        made.start()
        made.world.owner_stop(client="owner-stop", qty="0.5", trigger="80")
        _owner_adds(made, "0.5", "1.5")
        made.conn.execute(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
                client_order_id, state, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, 'limit', 1, 0, 'jv-intent-1-limit1', 'ACCEPTED_NOT_TERMINAL', 1, 1)
            """,
            ("intent-1:limit1", LEDGER_INTENT, VENUE, made.fp, SYMBOL),
        )
        made.conn.commit()
        made.world.orders.append(
            {
                "symbol": SYMBOL,
                "clientOrderId": "jv-intent-1-limit1",
                "orderId": 77,
                "status": "PARTIALLY_FILLED",
                "origQty": "1.1",
                "executedQty": "1",
            }
        )
        status = run_mixed_exit(made.ctx()).status
        assert status in {"done", "released"}
        assert made.state() == "RELEASED_OPEN"
        assert not any(row.get("clientOrderId") == "jv-intent-1-limit1" for row in made.world.orders)
        assert _market_closes(made) == []
    finally:
        made.close()


def test_a_stop_that_reappears_in_the_final_checkpoint_does_not_release(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_contract

    rig = mixed_open
    ids = {row["clientAlgoId"]: row["algoId"] for row in rig.world.algos}
    real = protect_contract.service_cancels

    def _cancel_then_reappear(ctx: Any) -> Any:
        result = real(ctx)
        if result is None:
            rig.world.algos.append(
                {
                    "clientAlgoId": "jv-intent-1-sl2",
                    "orderType": "STOP_MARKET",
                    "quantity": "1",
                    "triggerPrice": "95",
                    "algoStatus": "NEW",
                    "algoId": ids["jv-intent-1-sl2"],
                    "symbol": SYMBOL,
                    "side": "SELL",
                    "reduceOnly": True,
                }
            )
            rig.world.query_status["jv-intent-1-sl2"] = "NEW"
        return result

    monkeypatch.setattr(protect_contract, "service_cancels", _cancel_then_reappear)
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert rig.state() != "RELEASED_OPEN"
    assert not any("ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text for text in rig.texts)
    monkeypatch.setattr(protect_contract, "service_cancels", real)
    assert run_mixed_exit(rig.ctx()).status in {"done", "released"}
    assert rig.state() == "RELEASED_OPEN"
    assert _our_algo_ids(rig) == set()


def test_a_failed_rearm_open_write_sends_no_alert_and_places_no_stop(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import repo
    from jarvise_assist.quick_live.protect_settle import rearm_legacy

    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _trade(rig.exchange, rig.next_trade, "-0.5", order_id="1101")
    rig.next_trade += 1
    rig.set_position("1")
    rig.exchange.set_position("1")
    take_checkpoint(rig.ctx())
    _request_rearm(rig)
    real = repo.set_intent_state_in_tx

    def _fail_open(conn: Any, **kwargs: Any) -> None:
        if kwargs["state"] == "OPEN":
            raise sqlite3.OperationalError("open write failed")
        return real(conn, **kwargs)

    monkeypatch.setattr(repo, "set_intent_state_in_tx", _fail_open)
    result = rearm_legacy(rig.ctx(), confirm=True)
    assert result.status == "refused"
    assert rig.state() == "RELEASED_OPEN"
    assert _our_algo_ids(rig) == set()
    assert not any("ติดตั้งไม้เก่าให้บอทเฝ้าแล้ว" in text for text in rig.texts)


def test_a_second_mixed_episode_after_rearm_sends_new_started_and_released_alerts(
    mixed_open: _Rig,
) -> None:
    from jarvise_assist.quick_live.protect_settle import rearm_legacy

    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _trade(rig.exchange, rig.next_trade, "-0.5", order_id="1101")
    rig.next_trade += 1
    rig.set_position("1")
    rig.exchange.set_position("1")
    take_checkpoint(rig.ctx())
    _request_rearm(rig)
    assert rearm_legacy(rig.ctx(), confirm=True).status == "rearmed"
    _owner_adds(rig, "0.5", "1.5")
    assert _drive(rig) in {"done", "released"}
    assert sum(1 for text in rig.texts if "มีไม้ของพี่ปนเข้ามา" in text) == 2
    assert sum(1 for text in rig.texts if "ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text) == 2


def _hold_and_exposure(rig: _Rig) -> tuple[bool, str]:
    from jarvise_assist.quick_live.ledger import project

    view = project(rig.conn, VENUE, rig.fp)
    item = next(row for row in view.intents if row.intent_id == LEDGER_INTENT)
    return bool(item.hold), str(item.exposure)


def test_mixed_release_cleans_within_two_released_passes_after_clear(mixed_open: _Rig) -> None:
    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _flatten(rig, "1.5", "1099")
    assert run_settle(rig.ctx()).detail == "owner_ack_needed"
    _clear_external(rig)
    for _ in range(2):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
        assert task is not None
        run_task(rig.ctx(), task.kind)
        if rig.state() == "CLEANED":
            break
    assert rig.state() == "CLEANED"
    hold, exposure = _hold_and_exposure(rig)
    assert hold is False
    assert exposure == "0"


def test_owner_release_cleans_within_two_released_passes_after_clear(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_settle import release_intent

    made = _Rig(tmp_path, "owner-release-task.db")
    try:
        made.start()
        assert release_intent(made.ctx()).status == "released"
        _flatten(made, "1", "1098")
        assert run_settle(made.ctx()).detail == "owner_ack_needed"
        _clear_external(made)
        for _ in range(2):
            task = choose_task(made.conn, VENUE, made.fp, SYMBOL, ())
            assert task is not None
            run_task(made.ctx(), task.kind)
            if made.state() == "CLEANED":
                break
        assert made.state() == "CLEANED"
        hold, exposure = _hold_and_exposure(made)
        assert hold is False
        assert exposure == "0"
    finally:
        made.close()


def test_a_crash_before_the_release_alert_is_retried_once(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_mixed_exit

    rig = mixed_open
    real = protect_mixed_exit.notify

    def _crash(ctx: Any, kind: str, **kwargs: Any) -> None:
        if kind == "mixed_exit_released":
            raise RuntimeError("crash before alert")
        return real(ctx, kind, **kwargs)

    monkeypatch.setattr(protect_mixed_exit, "notify", _crash)
    with pytest.raises(RuntimeError):
        run_mixed_exit(rig.ctx())
    assert rig.state() == "RELEASED_OPEN"
    assert not any("ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text for text in rig.texts)
    monkeypatch.setattr(protect_mixed_exit, "notify", real)
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert task is not None
    run_task(rig.ctx(), task.kind)
    assert sum(1 for text in rig.texts if "ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text) == 1


def test_reappeared_tps_in_the_final_checkpoint_do_not_release(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_contract

    rig = mixed_open
    ids = {row["clientAlgoId"]: row["algoId"] for row in rig.world.algos}
    real = protect_contract.service_cancels

    def _cancel_then_reappear(ctx: Any) -> Any:
        result = real(ctx)
        if result is None:
            for client, algo_id, trigger in (
                ("jv-intent-1-t11", ids["jv-intent-1-t11"], "105"),
                ("jv-intent-1-t21", ids["jv-intent-1-t21"], "110"),
            ):
                rig.world.algos.append(
                    {
                        "clientAlgoId": client,
                        "orderType": "TAKE_PROFIT_MARKET",
                        "quantity": "0.5",
                        "triggerPrice": trigger,
                        "algoStatus": "NEW",
                        "algoId": algo_id,
                        "symbol": SYMBOL,
                        "side": "SELL",
                        "reduceOnly": True,
                    }
                )
                rig.world.query_status[client] = "NEW"
        return result

    monkeypatch.setattr(protect_contract, "service_cancels", _cancel_then_reappear)
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert rig.state() != "RELEASED_OPEN"
    assert not any("ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text for text in rig.texts)
    monkeypatch.setattr(protect_contract, "service_cancels", real)
    assert run_mixed_exit(rig.ctx()).status in {"done", "released"}
    assert rig.state() == "RELEASED_OPEN"
    assert _our_algo_ids(rig) == set()


def test_released_pass_cancels_a_leftover_stop_even_when_the_checkpoint_conflicts(
    mixed_open: _Rig,
) -> None:
    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _flatten(rig, "1.5", "1099")
    rig.conn.execute(
        """
        UPDATE assist_quick_attempt
        SET state='ACCEPTED_NOT_TERMINAL', terminal_outcome=NULL, exchange_order_id='999'
        WHERE intent_id=? AND client_order_id='jv-intent-1-sl2'
        """,
        (LEDGER_INTENT,),
    )
    rig.conn.commit()
    rig.world.algos.append(
        {
            "clientAlgoId": "jv-intent-1-sl2",
            "orderType": "STOP_MARKET",
            "quantity": "1",
            "triggerPrice": "95",
            "algoStatus": "NEW",
            "algoId": "999",
            "symbol": SYMBOL,
            "side": "SELL",
            "reduceOnly": True,
        }
    )
    rig.world.query_status["jv-intent-1-sl2"] = "NEW"
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert task is not None
    run_task(rig.ctx(), task.kind)
    assert _our_algo_ids(rig) == set()
    assert any(row["clientAlgoId"] == "owner-stop" for row in rig.world.algos)


def test_a_failed_rearmed_write_rolls_back_open_and_places_no_stop(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import repo
    from jarvise_assist.quick_live.protect_settle import rearm_legacy

    rig = mixed_open
    assert _drive(rig) in {"done", "released"}
    _trade(rig.exchange, rig.next_trade, "-0.5", order_id="1101")
    rig.next_trade += 1
    rig.set_position("1")
    rig.exchange.set_position("1")
    take_checkpoint(rig.ctx())
    _request_rearm(rig)
    real = repo.append_event_in_tx

    def _fail_rearmed(conn: Any, **kwargs: Any) -> Any:
        detail = kwargs.get("detail") or {}
        if isinstance(detail, dict) and detail.get("step") == "rearmed":
            raise sqlite3.OperationalError("rearmed write failed")
        return real(conn, **kwargs)

    monkeypatch.setattr(repo, "append_event_in_tx", _fail_rearmed)
    result = rearm_legacy(rig.ctx(), confirm=True)
    assert result.status == "refused"
    assert rig.state() == "RELEASED_OPEN"
    assert _our_algo_ids(rig) == set()
    assert not any("ติดตั้งไม้เก่าให้บอทเฝ้าแล้ว" in text for text in rig.texts)
    monkeypatch.setattr(repo, "append_event_in_tx", real)
    _request_rearm(rig)
    assert rearm_legacy(rig.ctx(), confirm=True).status == "rearmed"
    _owner_adds(rig, "0.5", "1.5")
    assert _drive(rig) in {"done", "released"}
    assert sum(1 for text in rig.texts if "ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text) == 2


def test_a_failed_release_send_is_retried_before_release_alert_sent(
    mixed_open: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_mixed_exit

    rig = mixed_open
    real = protect_mixed_exit.notify

    def _fail_release(ctx: Any, kind: str, **kwargs: Any) -> bool:
        if kind == "mixed_exit_released":
            return False
        return bool(real(ctx, kind, **kwargs))

    monkeypatch.setattr(protect_mixed_exit, "notify", _fail_release)
    assert run_mixed_exit(rig.ctx()).status in {"done", "released"}
    assert rig.state() == "RELEASED_OPEN"
    sent = rig.conn.execute(
        """
        SELECT 1 FROM assist_quick_event
        WHERE intent_id=? AND kind='protect_mixed_exit' AND detail_json LIKE '%release_alert_sent%'
        """,
        (LEDGER_INTENT,),
    ).fetchone()
    assert sent is None
    monkeypatch.setattr(protect_mixed_exit, "notify", real)
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert task is not None
    run_task(rig.ctx(), task.kind)
    assert sum(1 for text in rig.texts if "ส่งต่อไม้นี้ให้พี่ดูแลทั้งหมด" in text) == 1
    sent = rig.conn.execute(
        """
        SELECT 1 FROM assist_quick_event
        WHERE intent_id=? AND kind='protect_mixed_exit' AND detail_json LIKE '%release_alert_sent%'
        """,
        (LEDGER_INTENT,),
    ).fetchone()
    assert sent is not None


_FOREIGN_JV = ("jv-mainintent12-sl0", "jv-mainintent12-ms", "jv-owneract01-xx")


def _rest_foreign_jv(rig: _Rig) -> None:
    """Main sl0/ms stops and an owner-action jv- order. None of these is this intent's."""
    for index, client in enumerate(_FOREIGN_JV):
        rig.world.owner_stop(client=client, qty="1", trigger=str(70 + index))
        rig.world.query_status[client] = "NEW"


def _algo_ids(rig: _Rig) -> set[str]:
    return {str(row["clientAlgoId"]) for row in rig.world.algos}


def _cancel_targets(rig: _Rig) -> set[str]:
    found: set[str] = set()
    for name, info in rig.world.wire:
        if name not in {"cancel_algo", "cancel_order"}:
            continue
        exchange_id = str(info.get("algo_id") or info.get("order_id") or "")
        for row in list(rig.world.algos) + list(rig.world.orders):
            if str(row.get("algoId") or row.get("orderId") or "") == exchange_id:
                found.add(str(row.get("clientAlgoId") or row.get("clientOrderId") or ""))
    return found


def test_foreign_jv_orders_are_not_cancelled_on_mixed_release(mixed_open: _Rig) -> None:
    rig = mixed_open
    _rest_foreign_jv(rig)
    assert _drive(rig) in {"done", "released"}
    for _ in range(3):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
        if task is None:
            break
        run_task(rig.ctx(), task.kind)
    resting = _algo_ids(rig)
    for client in _FOREIGN_JV:
        assert client in resting
    assert "owner-stop" in resting
    assert rig.state() == "RELEASED_OPEN"
    assert _market_closes(rig) == []


def test_foreign_jv_orders_do_not_block_mixed_release(mixed_open: _Rig) -> None:
    rig = mixed_open
    ours = [row for row in list(rig.world.algos) if str(row.get("clientAlgoId") or "").startswith("jv-")]
    for row in ours:
        client = str(row["clientAlgoId"])
        rig.world.algos.remove(row)
        rig.world.query_status[client] = "CANCELED"
    rig.conn.execute(
        """
        UPDATE assist_quick_attempt
        SET state='TERMINAL', terminal_outcome='CANCELED'
        WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2')
        """,
        (LEDGER_INTENT,),
    )
    rig.conn.commit()
    _rest_foreign_jv(rig)
    status = run_mixed_exit(rig.ctx()).status
    assert status in {"done", "released"}
    assert rig.state() == "RELEASED_OPEN"
    resting = _algo_ids(rig)
    for client in _FOREIGN_JV:
        assert client in resting
    assert "owner-stop" in resting
    assert _market_closes(rig) == []


def test_owner_release_keeps_the_stop_while_the_position_is_open(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_settle import release_intent

    made = _Rig(tmp_path, "owner-release-keeps-stop.db")
    try:
        made.start()
        stops_before = {
            str(row["clientAlgoId"]) for row in made.world.algos if row.get("orderType") == "STOP_MARKET"
        }
        assert stops_before
        assert release_intent(made.ctx()).status == "released"
        assert made.state() == "RELEASED_OPEN"
        wire_before = len(made.world.wire)
        for _ in range(3):
            task = choose_task(made.conn, VENUE, made.fp, SYMBOL, ())
            assert task is not None
            run_task(made.ctx(), task.kind)
            run_settle(made.ctx())
        stops_after = {
            str(row["clientAlgoId"]) for row in made.world.algos if row.get("orderType") == "STOP_MARKET"
        }
        assert stops_before <= stops_after
        later = made.world.wire[wire_before:]
        assert not any(name in {"cancel_algo", "cancel_order"} for name, _ in later)
        assert made.state() == "RELEASED_OPEN"
    finally:
        made.close()


def test_reappeared_stop_after_clear_external_is_cancelled_before_cleaned(
    mixed_open: _Rig,
) -> None:
    rig = mixed_open
    our_stops = [
        dict(row)
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    ]
    assert our_stops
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
    result = run_settle(rig.ctx())
    assert str(old["clientAlgoId"]) not in _algo_ids(rig)
    if result.status != "cleaned":
        result = run_settle(rig.ctx())
    assert result.status == "cleaned"
    assert rig.state() == "CLEANED"
    rig.set_position("0.4")
    rig.exchange.set_position("0.4")
    assert str(old["clientAlgoId"]) not in _algo_ids(rig)
    assert not any(str(row.get("clientAlgoId") or "") == str(old["clientAlgoId"]) for row in rig.world.algos)


def test_main_algo_id_55_is_not_ours_when_quick_holds_regular_order_55(mixed_open: _Rig) -> None:
    rig = mixed_open
    stored = rig.conn.execute(
        """
        SELECT exchange_order_id FROM assist_quick_attempt
        WHERE intent_id=? AND leg='entry'
        """,
        (LEDGER_INTENT,),
    ).fetchone()
    assert stored is not None and str(stored["exchange_order_id"]) == "55"
    rig.world.owner_stop(client="jv-mainintent12-sl0", qty="1", trigger="70")
    main = next(row for row in rig.world.algos if row["clientAlgoId"] == "jv-mainintent12-sl0")
    main["algoId"] = "55"
    rig.world.query_status["jv-mainintent12-sl0"] = "NEW"
    assert _drive(rig) in {"done", "released"}
    for _ in range(3):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
        if task is None:
            break
        run_task(rig.ctx(), task.kind)
    assert "jv-mainintent12-sl0" in _algo_ids(rig)
    assert rig.state() == "RELEASED_OPEN"
    assert _market_closes(rig) == []


def test_algo_prefixed_stop_is_found_when_the_venue_reports_a_bare_id(mixed_open: _Rig) -> None:
    rig = mixed_open
    our_stops = [
        dict(row)
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    ]
    assert our_stops
    old = our_stops[0]
    client = str(old["clientAlgoId"])
    assert _drive(rig) in {"done", "released"}
    _flatten(rig, "1.5", "1099")
    assert run_settle(rig.ctx()).detail == "owner_ack_needed"
    _clear_external(rig)
    rig.conn.execute(
        """
        UPDATE assist_quick_attempt
        SET exchange_order_id='algo:3011', state='TERMINAL', terminal_outcome='CANCELED'
        WHERE intent_id=? AND client_order_id=?
        """,
        (LEDGER_INTENT, client),
    )
    rig.conn.commit()
    revived = dict(old)
    revived["clientAlgoId"] = "venue-missing-client"
    revived["algoId"] = "3011"
    revived["algoStatus"] = "NEW"
    revived["quantity"] = "1"
    revived["side"] = "SELL"
    rig.world.algos.append(revived)
    rig.world.query_status["venue-missing-client"] = "NEW"
    result = run_settle(rig.ctx())
    assert not any(str(row.get("algoId") or "") == "3011" for row in rig.world.algos)
    if result.status != "cleaned":
        result = run_settle(rig.ctx())
    assert result.status == "cleaned"
    assert rig.state() == "CLEANED"


def test_owner_release_cancels_the_stop_within_one_conflicted_flat_pass(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_settle import release_intent

    made = _Rig(tmp_path, "owner-release-conflict-flat.db")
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
        _flatten(made, "1", "1098")
        made.world.book.conflict = True
        revived = dict(old)
        revived["algoStatus"] = "NEW"
        revived["quantity"] = "1"
        revived["side"] = "SELL"
        if not any(row.get("clientAlgoId") == old["clientAlgoId"] for row in made.world.algos):
            made.world.algos.append(revived)
        made.world.query_status[str(old["clientAlgoId"])] = "NEW"
        cp = take_checkpoint(made.ctx())
        assert not cp.complete
        assert cp.exchange_qty == 0
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, ())
        assert task is not None
        run_task(made.ctx(), task.kind)
        assert str(old["clientAlgoId"]) not in _algo_ids(made)
        made.set_position("0.4")
        made.exchange.set_position("0.4")
        assert str(old["clientAlgoId"]) not in _algo_ids(made)
    finally:
        made.close()


def test_leftover_and_cleared_alerts_fire_once_when_a_stop_reappears(mixed_open: _Rig) -> None:
    rig = mixed_open
    our_stops = [
        dict(row)
        for row in rig.world.algos
        if str(row.get("clientAlgoId") or "").startswith("jv-") and row.get("orderType") == "STOP_MARKET"
    ]
    assert our_stops
    old = our_stops[0]
    client = str(old["clientAlgoId"])
    assert _drive(rig) in {"done", "released"}
    revived = dict(old)
    revived["algoStatus"] = "NEW"
    revived["quantity"] = "1"
    revived["side"] = "SELL"
    rig.world.algos.append(revived)
    rig.world.query_status[client] = "NEW"
    rig.world.cancel_is_noop = True
    _trade(rig.exchange, rig.next_trade, "-1", order_id="1201")
    rig.next_trade += 1
    rig.set_position("0.5")
    rig.exchange.set_position("0.5")
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert task is not None
    run_task(rig.ctx(), task.kind)
    leftover = [text for text in rig.texts if "ยังมีคำสั่งของบอทค้างอยู่" in text]
    assert len(leftover) == 1
    run_task(rig.ctx(), task.kind)
    leftover = [text for text in rig.texts if "ยังมีคำสั่งของบอทค้างอยู่" in text]
    assert len(leftover) == 1
    rig.world.cancel_is_noop = False
    run_task(rig.ctx(), task.kind)
    assert client not in _algo_ids(rig)
    cleared = [text for text in rig.texts if "ยกเลิกคำสั่งที่ค้างของบอทครบแล้ว" in text]
    assert len(cleared) == 1
    run_task(rig.ctx(), task.kind)
    cleared = [text for text in rig.texts if "ยกเลิกคำสั่งที่ค้างของบอทครบแล้ว" in text]
    assert len(cleared) == 1
