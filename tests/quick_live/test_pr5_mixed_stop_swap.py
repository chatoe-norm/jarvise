"""Mixed position (bot + owner on one venue position): stop replacement for resize and break-even.

Binance keeps one position per symbol (one-way mode). A ``reduceOnly`` stop is capped at the
whole position, not at the bot's share, so every pair of our stops that rests at once can close
up to their sum. Owner quantity is safe only while the bot's resting stops add up to at most
the bot residual. These tests pin what the bot guarantees on such a position and the one case
the venue cannot isolate (the oversized stop left behind by a TP1 fill).
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_ledger_matrix import _trade
from tests.quick_live.test_pr5_ladder_flow import COVERED, D, _Rig, _steps
from tests.quick_live.test_pr5_stop_swap_fence import _proof
from tests.quick_live.test_pr5b_manage import _MRig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE, WALL

from jarvise_assist.quick_live import protect_manage as pm
from jarvise_assist.quick_live.fence import StopSwapProof, decide_stop_swap, stop_swap_problem
from jarvise_assist.quick_live.guard_core import QUERY, GuardAction
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_ladder import run_ladder
from jarvise_assist.quick_live.protect_pool import TASK_LADDER, choose_task, run_task
from jarvise_assist.quick_live.protect_settle import run_settle
from jarvise_assist.quick_live.repo import set_inert_override

ACC = "ACCEPTED_NOT_TERMINAL"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _stops_sent(rig: _Rig) -> int:
    return sum(
        1
        for name, info in rig.world.wire
        if name == "place_algo_stop" and info["order_type"] == "STOP_MARKET"
    )


def _our_stops(rig: _Rig) -> list[dict[str, Any]]:
    return [
        row
        for row in rig.world.algos
        if row["orderType"] == "STOP_MARKET" and str(row["clientAlgoId"]).startswith("jv-")
    ]


def _owner_adds(rig: _Rig, qty: str, total: str) -> None:
    _trade(rig.exchange, rig.next_trade, qty, order_id="1002")
    rig.next_trade += 1
    rig.set_position(total)
    cp = take_checkpoint(rig.ctx())
    assert cp.complete, cp.reason
    assert cp.mixed


def _trigger_all(rig: _Rig, *, child: int = 88) -> Decimal:
    """Price runs through every resting stop of ours before another guard pass. Returns the position.

    Each stop is ``reduceOnly``: the venue fills at most what is left of the whole position, and it
    cannot tell the bot's share from the owner's.
    """
    position = D(str(rig.fake.positions[0].position_amt)) if rig.fake.positions else D("0")
    stops = sorted(_our_stops(rig), key=lambda row: D(str(row["triggerPrice"])), reverse=True)
    for row in stops:
        fill = min(D(str(row["quantity"])), position)
        row.update({"symbol": SYMBOL, "actualOrderId": str(child), "algoStatus": "TRIGGERED"})
        if fill > 0:
            _trade(rig.exchange, rig.next_trade, f"-{fill}", order_id=str(child))
            rig.next_trade += 1
            position -= fill
        child += 1
    rig.set_position(str(position))
    take_checkpoint(rig.ctx())
    for row in stops:
        rig.world.algos.remove(row)
        rig.world.query_status[str(row["clientAlgoId"])] = "FINISHED"
    return position


# --- the fence ------------------------------------------------------------------------------------


def test_the_fence_refuses_a_same_size_stop_move_on_a_mixed_position() -> None:
    """A move (break-even) keeps the size: old + new would rest at twice the bot residual."""
    move = _proof(
        prior_qty=D("0.5"),
        qty=D("0.5"),
        bot_qty=D("0.5"),
        exchange_qty=D("0.5"),
        owner_qty=D("0"),
        trigger=D("100.1"),
    )
    assert stop_swap_problem(move) is None  # bot-only: reduceOnly caps both stops at the bot residual
    mixed = dataclasses.replace(move, exchange_qty=D("1"), owner_qty=D("0.5"))
    assert stop_swap_problem(mixed) == "mixed_move"
    assert decide_stop_swap([ACC], leg="sl", proof=mixed).reason == "swap_mixed_move"
    # A move of a stop larger than the residual is a resize first, and is still refused as a move.
    assert stop_swap_problem(dataclasses.replace(mixed, prior_qty=D("1"), qty=D("1"))) is not None


def test_stop_swap_proof_requires_owner_qty() -> None:
    with pytest.raises(TypeError):
        StopSwapProof(
            prior_attempt_id="a-old",
            prior_client_id="jv-intent-1-sl1",
            position_side="long",
            prior_qty=D("1"),
            prior_trigger=D("95"),
            qty=D("0.6"),
            trigger=D("95"),
            bot_qty=D("0.6"),
            exchange_qty=D("0.6"),
            generation=0,
            trade_version=12,
            checkpoint_complete=True,
        )


def test_the_fence_refuses_a_negative_or_inconsistent_owner_qty() -> None:
    resize = _proof(prior_qty=D("1"), qty=D("0.5"), bot_qty=D("0.5"), exchange_qty=D("1"), owner_qty=D("0.5"))
    assert stop_swap_problem(dataclasses.replace(resize, owner_qty=D("-0.1"))) == "owner_mismatch"
    assert stop_swap_problem(dataclasses.replace(resize, owner_qty=D("0"))) == "owner_mismatch"
    mixed = dataclasses.replace(
        resize, prior_qty=D("0.5"), qty=D("0.5"), trigger=D("100.1"), owner_qty=D("0.5")
    )
    assert stop_swap_problem(mixed) == "mixed_move"


def test_the_fence_still_allows_the_shrinking_resize_on_a_mixed_position() -> None:
    """Shrinking the oversized stop is the only way the owner's exposure can end."""
    resize = _proof(prior_qty=D("1"), qty=D("0.5"), bot_qty=D("0.5"), exchange_qty=D("1"), owner_qty=D("0.5"))
    assert stop_swap_problem(resize) is None
    assert stop_swap_problem(dataclasses.replace(resize, checkpoint_complete=False)) == "checkpoint"


# --- resize after TP1 on a mixed position (the venue constraint) --------------------------------------


@pytest.fixture
def mixed_after_tp1(tmp_path: Path) -> Any:
    """Bot enters 1, owner adds 0.5, TP1 fills 0.5: bot 0.5 and owner 0.5 under one stop of 1."""
    made = _Rig(tmp_path, "mixed-after-tp1.db")
    try:
        made.start()
        _owner_adds(made, "0.5", "1.5")
        made.fire("jv-intent-1-t11", "0.5", "77", "1")
        cp = take_checkpoint(made.ctx())
        assert (cp.bot_qty, cp.owner_qty) == (D("0.5"), D("0.5"))
        assert made.resting("STOP_MARKET") == {(D("95"), D("1"))}
        yield made
    finally:
        made.close()


def test_resize_with_a_lost_cancel_adds_no_stop_no_close_and_never_looks_safe(mixed_after_tp1: _Rig) -> None:
    rig = mixed_after_tp1
    rig.world.cancel_is_noop = True  # the venue acknowledges the cancel and the old stop keeps resting
    for _ in range(3):
        assert run_ladder(rig.ctx()).status == "waiting"
        assert rig.resting("STOP_MARKET") == {(D("95"), D("1")), (D("95"), D("0.5"))}
        assert rig.state() == "OPEN"
    assert _stops_sent(rig) == 2  # the original and one right-sized stop; never a third
    assert "market_order" not in rig.world.wire_names()
    assert _steps(rig.conn).count("stop_owner_exposed") == 3
    position = _trigger_all(rig)
    assert "market_order" not in rig.world.wire_names()
    assert rig.state() not in {"FLAT", "CLEANED"}
    # The venue arithmetic: a stop of 1 on a position of 1 closes all of it, the owner's 0.5 too.
    assert position == D("0")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Venue constraint, owner decision open (docs/ops/quick-live.md 'Mixed positions'): "
        "after TP1 on a shared position the old stop already outsizes the bot residual, and "
        "nothing the bot may send can stop a resting reduceOnly stop from closing owner qty."
    ),
)
def test_resize_with_a_lost_cancel_keeps_the_owner_quantity(mixed_after_tp1: _Rig) -> None:
    rig = mixed_after_tp1
    rig.world.cancel_is_noop = True
    run_ladder(rig.ctx())
    assert _trigger_all(rig) == D("0.5")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Venue constraint, owner decision open (docs/ops/quick-live.md 'Mixed positions'): "
        "after TP2 fills the whole bot residual, our stop still rests on owner-only quantity "
        "until its cancel is proven, and a trigger then closes owner quantity."
    ),
)
def test_tp2_fill_then_stop_trigger_keeps_the_owner_quantity(tmp_path: Path) -> None:
    """After TP1 the shrink succeeds; TP2 then fills the bot residual before the stop cancel is proven."""
    made = _Rig(tmp_path, "mixed-tp2-stop.db")
    try:
        made.start()
        _owner_adds(made, "0.5", "1.5")
        made.fire("jv-intent-1-t11", "0.5", "77", "1")
        assert run_ladder(made.ctx()).status == "done"
        cp = take_checkpoint(made.ctx())
        assert (cp.bot_qty, cp.owner_qty) == (D("0.5"), D("0.5"))
        assert made.resting("STOP_MARKET") == {(D("95"), D("0.5"))}
        made.fire("jv-intent-1-t21", "0.5", "78", "0.5")
        cp = take_checkpoint(made.ctx())
        assert (cp.bot_qty, cp.owner_qty) == (D("0"), D("0.5"))
        assert made.resting("STOP_MARKET") == {(D("95"), D("0.5"))}
        assert _trigger_all(made) == D("0.5")
    finally:
        made.close()


def test_scheduler_records_owner_exposure_and_dedupes_the_unproven_cancel_alert(
    mixed_after_tp1: _Rig,
) -> None:
    """Three failed old-stop cancels through choose_task, not _cancel_old_stop directly."""
    rig = mixed_after_tp1
    rig.world.cancel_is_noop = True
    terminal = (
        *COVERED,
        GuardAction(QUERY, SYMBOL, "would mark TERMINAL (CANCELED, 0)", LEDGER_INTENT),
    )
    ran = 0
    for _ in range(6):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
        if task is None:
            task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, terminal)
        if task is None:
            continue
        assert task.kind == TASK_LADDER
        assert run_task(rig.ctx(), task.kind) == "waiting"
        ran += 1
        if ran == 3:
            break
    assert ran == 3
    assert _steps(rig.conn).count("stop_owner_exposed") == 3
    assert sum(1 for text in rig.texts if "stop เดิมยังไม่ถูกยกเลิก" in text) == 1


def test_a_lost_swap_answer_on_a_mixed_position_cancels_nothing_and_sends_nothing_again(
    mixed_after_tp1: _Rig,
) -> None:
    rig = mixed_after_tp1
    rig.world.script = ["lost"]
    for _ in range(3):
        rig.clock.sleep(10)
        assert run_ladder(rig.ctx()).status in {"waiting", "incomplete"}
    assert _stops_sent(rig) == 2
    assert "cancel_algo" not in rig.world.wire_names()
    assert D("1") in {qty for _level, qty in rig.resting("STOP_MARKET")}
    assert "market_order" not in rig.world.wire_names()


def test_an_incomplete_checkpoint_on_a_mixed_position_sends_no_replacement(mixed_after_tp1: _Rig) -> None:
    rig = mixed_after_tp1
    rig.world.algos_mode = "error"
    sent = list(rig.world.wire)
    for _ in range(3):
        assert run_ladder(rig.ctx()).status != "done"
    assert rig.world.wire == sent
    rig.world.algos_mode = "ok"
    assert rig.resting("STOP_MARKET") == {(D("95"), D("1"))}


# --- break-even on a mixed position -------------------------------------------------------------------


@pytest.fixture
def mixed_be(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Bot 0.5 and owner 0.5, one accepted bot stop of 0.5, TP1 attributed, break-even eligible."""
    made = _MRig(tmp_path, monkeypatch, "mixed-be.db", owner_add="0.5")
    try:
        made.start()
        assert made.manage().status == "done"
        made.set_mark("105")
        made.fire("jv-intent-1-t11", "0.5", "77", "1")
        for _ in range(3):
            run_ladder(made.ctx())
        cp = take_checkpoint(made.ctx())
        assert (cp.bot_qty, cp.owner_qty) == (D("0.5"), D("0.5"))
        assert made.resting("STOP_MARKET") == {(D("95"), D("0.5"))}
        assert pm.tp1_consumed(made.conn, VENUE, made.fp, SYMBOL, LEDGER_INTENT)
        yield made
    finally:
        made.close()


def _manage_until_quiet(rig: _MRig, passes: int = 4) -> None:
    for _ in range(passes):
        rig.manage()
        rig.clock.sleep(120)


def test_break_even_on_a_mixed_position_never_rests_a_second_stop(mixed_be: _MRig) -> None:
    rig = mixed_be
    stops_before = _stops_sent(rig)
    rig.world.cancel_is_noop = True  # any old-stop cancel would be acknowledged and not happen
    _manage_until_quiet(rig)
    assert rig.done("be") is None
    assert _stops_sent(rig) == stops_before  # no break-even stop next to the old one
    assert rig.resting("STOP_MARKET") == {(D("95"), D("0.5"))}
    assert any(text for text in rig.texts if "ปนอยู่" in text and "เสมอตัว" in text)
    # Restart: a fresh process looks again before any trigger; still one stop, nothing sent.
    _manage_until_quiet(rig)
    assert _stops_sent(rig) == stops_before
    # Price runs through the break-even level and the original stop before another guard pass.
    rig.set_mark("94")
    position = _trigger_all(rig)
    assert position == D("0.5")
    cp = take_checkpoint(rig.ctx())
    assert cp.complete, cp.reason
    assert (cp.bot_qty, cp.owner_qty) == (D("0"), D("0.5"))
    # TP2 of ours still rests and its cancel is not proven: the trade is not FLAT yet.
    assert run_settle(rig.ctx()).status == "pending"
    assert rig.state() not in {"FLAT", "CLEANED"}
    rig.world.cancel_is_noop = False
    run_settle(rig.ctx())
    assert rig.state() == "CLEANED"
    assert _our_stops(rig) == []
    assert "market_order" not in rig.world.wire_names()
    assert D(str(rig.fake.positions[0].position_amt)) == D("0.5")
    assert _stops_sent(rig) == stops_before


def test_break_even_on_a_mixed_position_with_an_incomplete_checkpoint_sends_nothing(mixed_be: _MRig) -> None:
    rig = mixed_be
    rig.world.algos_mode = "error"
    sent = list(rig.world.wire)
    _manage_until_quiet(rig)
    assert rig.world.wire == sent


def test_break_even_still_moves_once_the_owner_quantity_is_gone(mixed_be: _MRig) -> None:
    rig = mixed_be
    _manage_until_quiet(rig, passes=2)
    assert rig.done("be") is None
    _trade(rig.exchange, rig.next_trade, "-0.5", order_id="1003")  # the owner sells their 0.5
    rig.next_trade += 1
    rig.set_position("0.5")
    cp = take_checkpoint(rig.ctx())
    assert (cp.bot_qty, cp.owner_qty, cp.mixed) == (D("0.5"), D("0"), False)
    rig.clock.sleep(600)
    _manage_until_quiet(rig)
    assert rig.done("be") is not None
    assert rig.resting("STOP_MARKET") == {(D("100.1"), D("0.5"))}


def test_break_even_on_a_pro_rata_oversize_stop_does_not_claim_the_owner_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pro_rata leaves bot 0.4995 and owner 0.4995; a stop of 1 cannot shrink at step 0.001."""
    made = _MRig(tmp_path, monkeypatch, "mixed-be-prorata.db", owner_add="0.5")
    try:
        set_inert_override(made.conn, "quick_reduction_alloc", "pro_rata", WALL)
        made.start()
        assert made.manage().status == "done"
        made.set_mark("105")
        made.fire("jv-intent-1-t11", "0.5", "77", "1")
        _trade(made.exchange, made.next_trade, "-0.001", order_id="1004")
        made.next_trade += 1
        made.set_position("0.999")
        cp = take_checkpoint(made.ctx())
        assert cp.complete, cp.reason
        assert (cp.bot_qty, cp.owner_qty) == (D("0.4995"), D("0.4995"))
        assert made.resting("STOP_MARKET") == {(D("95"), D("1"))}
        texts_before = list(made.texts)
        _manage_until_quiet(made)
        new_texts = made.texts[len(texts_before) :]
        mixed_copy = "บอทไม่ย้าย stop ไปจุดเสมอตัว"
        assert not any(mixed_copy in text and "ปนอยู่" in text for text in new_texts)
        assert not any("ครอบเฉพาะส่วนของบอท" in text for text in made.texts)
        assert made.resting("STOP_MARKET") == {(D("95"), D("1"))}
    finally:
        made.close()
