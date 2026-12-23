"""PR-5a §3.6 stop swap: the fence proof, the record-attempt boundary and the payload boundary.

The generic fence still refuses a second accepted ``sl`` attempt (spec §8d). The
swap is a separate, narrow proof for one named known resting stop. These tests
pin both halves: the swap is allowed only on the exact proof, and every generic
or mixed unsafe state stays refused.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_pr5_ladder_flow import D, _Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE

from jarvise_assist.quick_live.fence import (
    StopSwapProof,
    decide_leg_send,
    decide_stop_swap,
    stop_swap_problem,
    swap_pairs_problem,
)
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.repo import _swap_refusal

ACC = "ACCEPTED_NOT_TERMINAL"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _proof(**over: Any) -> StopSwapProof:
    base = StopSwapProof(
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
        owner_qty=D("0"),
    )
    return dataclasses.replace(base, **over)


def _generic(states: list[str]) -> bool:
    return decide_leg_send(states, leg="sl", close=None, protective_dup_max=0, close_dup_max=1).allowed


def test_the_generic_fence_still_refuses_a_second_accepted_stop() -> None:
    assert not _generic([ACC])
    assert not _generic([ACC, "UNKNOWN_HELD"])
    assert not _generic(["UNKNOWN_HELD"])


def test_a_known_accepted_prior_may_be_swapped_once() -> None:
    assert decide_stop_swap([ACC], leg="sl", proof=_proof()).allowed
    # Already-finished stops do not count against the swap.
    assert decide_stop_swap(["TERMINAL", ACC, "ABORTED"], leg="sl", proof=_proof()).allowed


@pytest.mark.parametrize(
    ("states", "reason"),
    [
        ([], "swap_accepted_count"),  # no known resting stop to swap
        ([ACC, ACC], "swap_accepted_count"),  # a third overlapping stop
        ([ACC, "UNKNOWN_HELD"], "swap_unresolved"),
        ([ACC, "SENT"], "swap_unresolved"),
        ([ACC, "RECORDED"], "swap_unresolved"),
        (["UNKNOWN_HELD"], "swap_unresolved"),
    ],
)
def test_the_swap_refuses_unresolved_or_overlapping_stops(states: list[str], reason: str) -> None:
    decision = decide_stop_swap(states, leg="sl", proof=_proof())
    assert not decision.allowed and decision.reason == reason


def test_the_swap_needs_a_proof_and_the_stop_leg() -> None:
    assert decide_stop_swap([ACC], leg="sl", proof=None).reason == "swap_inputs"
    for leg in ("tp1", "tp2", "close", "entry", "trim", "cancel"):
        assert decide_stop_swap([ACC], leg=leg, proof=_proof()).reason == "swap_leg"


@pytest.mark.parametrize(
    ("over", "problem"),
    [
        ({"checkpoint_complete": False}, "checkpoint"),
        ({"position_side": "flat"}, "side"),
        ({"prior_attempt_id": ""}, "prior"),
        ({"prior_client_id": ""}, "prior"),
        ({"qty": D("0")}, "qty"),
        ({"bot_qty": D("0"), "qty": D("0.1")}, "qty"),
        ({"bot_qty": D("0.7"), "exchange_qty": D("0.6")}, "over_position"),
        ({"qty": D("0.7")}, "over_bot"),  # larger than the fresh bot residual
        ({"qty": D("0.6"), "bot_qty": D("0.6"), "prior_qty": D("0.5")}, "grows"),
        ({"trigger": D("94")}, "looser"),  # a long stop that moves down
        ({"qty": D("1"), "bot_qty": D("1"), "exchange_qty": D("1")}, "no_change"),
    ],
)
def test_a_proof_that_is_not_a_safe_swap_is_refused(over: dict[str, Any], problem: str) -> None:
    assert stop_swap_problem(_proof(**over)) == problem
    assert decide_stop_swap([ACC], leg="sl", proof=_proof(**over)).reason == f"swap_{problem}"


def test_a_tighter_trigger_and_the_short_side_follow_the_closing_direction() -> None:
    assert stop_swap_problem(_proof(trigger=D("96"))) is None
    short = {"position_side": "short", "prior_trigger": D("105"), "trigger": D("105")}
    assert stop_swap_problem(_proof(**short)) is None
    assert stop_swap_problem(_proof(**{**short, "trigger": D("106")})) == "looser"
    assert stop_swap_problem(_proof(**{**short, "trigger": D("104")})) is None


def _pairs(**over: str) -> list[tuple[str, str]]:
    base = {
        "type": "STOP_MARKET",
        "side": "SELL",
        "reduceOnly": "true",
        "workingType": "MARK_PRICE",
        "quantity": "0.6",
        "triggerPrice": "95",
        "symbol": "BTCUSDT",
    }
    base.update(over)
    return [(key, value) for key, value in base.items() if value != ""]


def test_the_payload_must_match_the_proof_exactly() -> None:
    proof = _proof()
    assert swap_pairs_problem(proof, _pairs()) is None
    assert swap_pairs_problem(proof, _pairs(type="TAKE_PROFIT_MARKET")) == "type"
    assert swap_pairs_problem(proof, _pairs(type="STOP")) == "type"
    assert swap_pairs_problem(proof, _pairs(side="BUY")) == "side"
    assert swap_pairs_problem(proof, _pairs(reduceOnly="")) == "reduce_only"
    assert swap_pairs_problem(proof, _pairs(reduceOnly="false")) == "reduce_only"
    assert swap_pairs_problem(proof, _pairs(workingType="CONTRACT_PRICE")) == "working_type"
    assert swap_pairs_problem(proof, _pairs(quantity="0.7")) == "qty"
    assert swap_pairs_problem(proof, _pairs(quantity="x")) == "number"
    assert swap_pairs_problem(proof, _pairs(triggerPrice="94")) == "trigger"
    assert swap_pairs_problem(proof, [*_pairs(), ("closePosition", "true")]) == "close_position"
    assert swap_pairs_problem(proof, [*_pairs(), ("quantity", "0.6")]) == "duplicate_param"
    short = _proof(position_side="short", prior_trigger=D("105"), trigger=D("105"))
    assert swap_pairs_problem(short, _pairs(side="SELL", triggerPrice="105")) == "side"
    assert swap_pairs_problem(short, _pairs(side="BUY", triggerPrice="105")) is None


# --- the record-attempt transaction boundary ------------------------------------------------


@pytest.fixture
def swap_rig(tmp_path: Path) -> Any:
    made = _Rig(tmp_path, "swap-fence.db")
    try:
        made.start()
        yield made
    finally:
        made.close()


def _prior(rig: _Rig) -> Any:
    return rig.conn.execute(
        "SELECT attempt_id, client_order_id, position_gen FROM assist_quick_attempt WHERE leg='sl'"
    ).fetchone()


def _live_proof(rig: _Rig) -> tuple[StopSwapProof, SimpleNamespace]:
    cp = take_checkpoint(rig.ctx())
    assert cp.complete, cp.reason
    prior = _prior(rig)
    proof = StopSwapProof(
        prior_attempt_id=str(prior["attempt_id"]),
        prior_client_id=str(prior["client_order_id"]),
        position_side=cp.side,
        prior_qty=D("1"),
        prior_trigger=D("95"),
        qty=D("0.6"),
        trigger=D("95"),
        bot_qty=D("0.6"),
        exchange_qty=D("0.6"),
        generation=cp.generation,
        trade_version=cp.trade_version,
        checkpoint_complete=True,
        owner_qty=D("0"),
    )
    spec = SimpleNamespace(
        leg="sl",
        client_order_id="jv-intent-1-sl9",
        intent_id=LEDGER_INTENT,
        venue=VENUE,
        account_fp=rig.fp,
        symbol=SYMBOL,
        position_gen=cp.generation,
    )
    return proof, spec


def test_the_record_boundary_accepts_the_proof_that_matches_the_stored_state(swap_rig: _Rig) -> None:
    proof, spec = _live_proof(swap_rig)
    assert _swap_refusal(swap_rig.conn, spec, proof) is None  # type: ignore[arg-type]


def test_the_record_boundary_refuses_a_stale_or_foreign_proof(swap_rig: _Rig) -> None:
    proof, spec = _live_proof(swap_rig)

    def refusal(p: StopSwapProof = proof, s: SimpleNamespace = spec) -> str | None:
        return _swap_refusal(swap_rig.conn, s, p)  # type: ignore[arg-type]

    assert refusal(dataclasses.replace(proof, prior_attempt_id="nope")) == "swap_prior_missing"
    assert refusal(dataclasses.replace(proof, prior_client_id="other")) == "swap_prior_identity"
    assert refusal(s=SimpleNamespace(**{**vars(spec), "symbol": "ETHUSDT"})) == "swap_prior_identity"
    assert refusal(s=SimpleNamespace(**{**vars(spec), "intent_id": "intent-2"})) == "swap_prior_identity"
    assert refusal(s=SimpleNamespace(**{**vars(spec), "leg": "tp1"})) == "swap_leg"
    assert (
        refusal(s=SimpleNamespace(**{**vars(spec), "client_order_id": proof.prior_client_id})) == "swap_leg"
    )
    assert refusal(dataclasses.replace(proof, generation=proof.generation + 1)) == "swap_generation"
    stale = None if proof.trade_version is None else proof.trade_version - 1
    assert refusal(dataclasses.replace(proof, trade_version=stale)) == "swap_watermark"


@pytest.mark.parametrize("state", ["UNKNOWN_HELD", "SENT", "RECORDED", "ABORTED"])
def test_the_record_boundary_refuses_a_prior_that_is_not_known_accepted(swap_rig: _Rig, state: str) -> None:
    proof, spec = _live_proof(swap_rig)
    swap_rig.conn.execute(
        "UPDATE assist_quick_attempt SET state=? WHERE attempt_id=?", (state, proof.prior_attempt_id)
    )
    assert _swap_refusal(swap_rig.conn, spec, proof) == "swap_prior_state"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "state", ["EXITING", "SETTLING", "SETTLE_PENDING", "QUARANTINED", "DETACHED", "RELEASED_OPEN"]
)
def test_the_record_boundary_refuses_a_swap_on_a_held_or_settling_intent(swap_rig: _Rig, state: str) -> None:
    proof, spec = _live_proof(swap_rig)
    swap_rig.conn.execute("UPDATE assist_quick_intent SET state=? WHERE intent_id=?", (state, LEDGER_INTENT))
    assert _swap_refusal(swap_rig.conn, spec, proof) == "swap_intent_state"  # type: ignore[arg-type]


def test_an_unresolved_cancel_or_close_blocks_the_swap_at_the_boundary(swap_rig: _Rig) -> None:
    proof, spec = _live_proof(swap_rig)
    prior = _prior(swap_rig)
    columns = swap_rig.conn.execute(
        "SELECT * FROM assist_quick_attempt WHERE attempt_id=?", (prior["attempt_id"],)
    )
    row = dict(columns.fetchone())
    row.update(
        attempt_id="a-cancel",
        client_order_id="jv-intent-1-x1",
        leg="cancel",
        state="SENT",
        target_client_order_id=prior["client_order_id"],
        exchange_order_id=None,
    )
    marks = ",".join("?" for _ in row)
    swap_rig.conn.execute(
        f"INSERT INTO assist_quick_attempt ({','.join(row)}) VALUES ({marks})", tuple(row.values())
    )
    assert _swap_refusal(swap_rig.conn, spec, proof) == "swap_busy"  # type: ignore[arg-type]


def test_the_ladder_sends_no_swap_for_a_stop_that_is_neither_proven_nor_resting(swap_rig: _Rig) -> None:
    """The owner sold part and our stop is gone from the book with an unproven answer: no swap.

    A swap needs a known accepted resting prior. Restoring cover is the restore
    path's job, never the ladder's; the ladder must not turn an unknown or a
    missing stop into a second stop.
    """
    from tests.quick_live.test_ledger_matrix import _trade

    from jarvise_assist.quick_live.protect_ladder import run_ladder

    swap_rig.conn.execute("UPDATE assist_quick_attempt SET state='UNKNOWN_HELD' WHERE leg='sl'")
    swap_rig.conn.commit()
    swap_rig.world.query_fails = True  # the venue cannot prove the stop either
    swap_rig.world.algos[:] = [row for row in swap_rig.world.algos if row["orderType"] != "STOP_MARKET"]
    _trade(swap_rig.exchange, swap_rig.next_trade, "-0.4", order_id="1001")
    swap_rig.set_position("0.6")
    for _ in range(3):
        run_ladder(swap_rig.ctx())
    placed = [
        info
        for name, info in swap_rig.world.wire
        if name == "place_algo_stop" and info["order_type"] == "STOP_MARKET"
    ]
    assert len(placed) == 1  # only the original stop
    assert swap_rig.resting("STOP_MARKET") == set()


def test_decimal_literals_in_this_module_are_exact() -> None:
    assert Decimal("0.6") == D("0.6")
