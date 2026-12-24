"""The protective state machine, including its structural write boundaries."""

from __future__ import annotations

import ast
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_mixed_exit import _flatten, _owner_adds, _request_rearm
from tests.quick_live.test_mixed_exit_round10 import SL, TP1, TP2, _cleanup, _events, _zero_residual
from tests.quick_live.test_pr5_ladder_flow import D, _Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE, WALL

from jarvise_assist.quick_live import protect_contract as c
from jarvise_assist.quick_live import repo
from jarvise_assist.quick_live.alerts import Alerter, alert_text, episode_alert_key
from jarvise_assist.quick_live.owner_actions import pending_owner_request
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_core import notify, take_checkpoint
from jarvise_assist.quick_live.protect_ladder import _leg_state
from jarvise_assist.quick_live.protect_mixed_exit import run_mixed_exit, run_released
from jarvise_assist.quick_live.protect_pool import TASK_RELEASED, choose_task, run_task
from jarvise_assist.quick_live.protect_settle import rearm_legacy, release_intent

ROOT = Path(c.__file__).parent


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Rig]:
    install_socket_guard(monkeypatch)
    made = _Rig(Path(), ":memory:")
    try:
        yield made
    finally:
        made.close()


def test_barrier_matrix(rig: _Rig) -> None:
    ctx = rig.ctx()
    cp = take_checkpoint(ctx)
    target = next(o for o in c.ctx_owned(ctx) if o.leg == "entry")
    cases = {
        c.Ownership.BOT_ONLY: (cp, c.OK),
        c.Ownership.OWNER_ONLY: (replace(cp, bot_qty=D(0), owner_qty=D(1)), c.REFUSE),
        c.Ownership.MIXED: (replace(cp, exchange_qty=D(2), owner_qty=D(1), mixed=True), c.HANDOVER),
        c.Ownership.FLIP: (replace(cp, flip=True, exchange_side="short"), c.EVIDENCE),
        c.Ownership.FLAT: (replace(cp, bot_qty=D(0), exchange_qty=D(0)), c.REFUSE),
        c.Ownership.FLAT_KNOWN: (replace(cp, complete=False, exchange_qty=D(0)), c.REREAD),
        c.Ownership.UNKNOWN: (replace(cp, complete=False, exchange_qty=None), c.REREAD),
    }
    assert set(cases) == set(c.Ownership)
    for ownership, (sample, verdict) in cases.items():
        assert c.classify(sample) is ownership
        for op in c.Op:
            cancel = op is c.Op.CANCEL
            got = c.barrier(
                ctx, op=op, cp=sample, qty=None if cancel else D(1), target=target if cancel else None
            )
            assert got.kind == (c.OK if cancel else verdict), (ownership, op, got)
            if not cancel:
                assert not c.barrier(ctx, op=op, cp=sample, qty=D("1.01"), target=None).ok
    assert not c.barrier(ctx, op=c.Op.CANCEL, cp=None, qty=None, target=None).ok
    for reason in ("guard", "crossed"):
        assert (
            c.barrier(ctx, op=c.Op.CLOSE, cp=cp, qty=D(1), target=None, close_reason=reason).reason
            == "close_authority"
        )
        assert close_bot(rig.ctx(), reason).detail == "close_authority"
    assert rig.state() == "OPEN" and not rig.world.wire


def test_quantities_include_unproven_absent_orders(rig: _Rig) -> None:
    rig.start()
    ctx = rig.ctx()
    for hidden in (False, True):
        if hidden:
            rig.world.algos.clear()
        cp = take_checkpoint(ctx)
        for op in (c.Op.PLACE_STOP, c.Op.PLACE_TP):
            assert not c.barrier(ctx, op=op, cp=cp, qty=D("0.001"), target=None).ok
    assert c.open_obligation(ctx, "test")
    for op in c.Op:
        if op is not c.Op.CANCEL:
            assert not c.barrier(ctx, op=op, cp=cp, qty=D("0.1"), target=None).ok


def test_io_seq_invalidation(rig: _Rig) -> None:
    ctx = rig.ctx()
    cp = take_checkpoint(ctx)
    assert cp.io_seq == ctx.io_seq > 0 and c.is_final(ctx, cp)
    ctx.symbol_filters()
    assert ctx.io_seq == cp.io_seq + 1 and not c.is_final(ctx, cp)
    cp = take_checkpoint(ctx)
    ctx.symbol_filters()
    assert c.is_final(ctx, cp)
    ctx.reader.query_order(symbol=SYMBOL, order_id="55")
    for op in c.Op:
        if op is not c.Op.CANCEL:
            assert c.barrier(ctx, op=op, cp=cp, qty=D(1), target=None).kind == c.REREAD
    cp = take_checkpoint(ctx)
    c.snapshot(ctx)
    assert ctx.io_seq == cp.io_seq + 2 and not c.is_final(ctx, cp)
    cp = take_checkpoint(ctx)
    assert not c.is_final(ctx, replace(cp, generation=cp.generation + 1))
    assert not c.is_final(ctx, replace(cp, trade_version=-1))
    rig.clock.sleep(ctx.settings.reread_budget_s + 1)
    assert not c.is_final(ctx, cp)


def test_fan_counts_each_worker_read(rig: _Rig) -> None:
    from jarvise_assist.quick_live.protect_reads import FanResult

    ctx = rig.ctx()
    raw = ctx.reader.inner

    class Fan:
        def run(self, jobs: Any, *, budget_s: float, local: Any) -> Any:
            return {k: FanResult(value=job(raw), ok=True) for k, job in jobs.items()}, local()

    serial = take_checkpoint(ctx)
    ctx.read_fan = Fan()
    parallel = take_checkpoint(ctx)
    assert serial.complete and parallel.complete
    assert parallel.io_seq - serial.io_seq == serial.io_seq >= 5
    assert not c.is_final(ctx, serial) and c.is_final(ctx, parallel)


def test_stale_token_and_transition_cas(rig: _Rig) -> None:
    ctx = rig.ctx()
    cp = take_checkpoint(ctx)
    before = ctx.bound
    other = rig.ctx()
    assert c.open_obligation(other, "test")
    assert before != other.bound == c.current_token(ctx)
    assert before.lifecycle == other.bound.lifecycle
    assert c.barrier(ctx, op=c.Op.TRIM, cp=cp, qty=D(1), target=None).kind == c.STALE_TASK
    with pytest.raises(c.TransitionRefused, match="stale_task"):
        c.transition(ctx, "EXITING", cp=cp, reason="guard")
    assert rig.state() == "OPEN" and not rig.world.wire
    assert ctx.bound == before


def test_dispatch_fence_rechecks_token_after_route(rig: _Rig) -> None:
    rig.start()
    ctx = rig.ctx()
    target = next(o for o in c.ctx_owned(ctx) if o.leg == "tp1")
    before = list(rig.world.wire)

    def gate() -> Any:
        assert c.open_obligation(rig.ctx(), "race")
        return ctx.route

    ctx.route_check = gate
    sent = c.cancel_owned(ctx, target)
    assert sent.reason == "stale_task" and not sent.sent
    assert rig.world.wire == before
    assert not rig.conn.execute("SELECT 1 FROM assist_quick_attempt WHERE leg='cancel'").fetchone()


def test_evidence_fold_requires_exact_proof_after_a_sighting(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.start()
    ctx = rig.ctx()
    order = next(o for o in c.ctx_owned(ctx) if o.leg == "tp1")
    old = rig.algo(TP1)
    rig.world.owner_cancel(TP1)
    assert c.prove_terminal(ctx, order)
    assert c.order_evidence(rig.conn, LEDGER_INTENT, [order], None)[order.key] == c.TERMINAL_PROVEN
    rig.world.algos.append(old)
    cp = take_checkpoint(ctx)
    assert _leg_state(ctx, cp, "tp1").unresolved
    assert c.order_evidence(rig.conn, LEDGER_INTENT, [order], None)[order.key] == c.SEEN_LIVE
    rig.world.owner_cancel(TP1)
    book = c.snapshot(ctx)
    assert c.order_evidence(rig.conn, LEDGER_INTENT, [order], book)[order.key] == c.ABSENT_UNPROVEN
    before = _events(rig, c.EVIDENCE_EVENT)
    real = rig.world.query_algo_order
    for bad in (
        None,
        {},
        ["CANCELED"],
        {"algoStatus": "CANCELED"},
        {"algoStatus": "CANCELED", "algoId": "123456"},
        {"algoStatus": "bogus"},
    ):
        monkeypatch.setattr(rig.world, "query_algo_order", lambda response=bad, **kw: response)
        assert not c.prove_terminal(ctx, order)
    assert _events(rig, c.EVIDENCE_EVENT) == before
    monkeypatch.setattr(rig.world, "query_algo_order", real)
    assert c.prove_terminal(ctx, order)
    assert not _leg_state(ctx, take_checkpoint(ctx), "tp1").unresolved


def test_registry_scoping_conflict_and_exclusions(rig: _Rig) -> None:
    rig.start()
    ctx = rig.ctx()
    owned = c.ctx_owned(ctx)
    assert {o.leg for o in owned} == {"entry", "sl", "tp1", "tp2"}
    for index in range(4):
        scope = [VENUE, rig.fp, SYMBOL, LEDGER_INTENT]
        scope[index] = "different"
        assert not c.owned_orders(rig.conn, *scope)
    assert c.match_row(owned, {**rig.algo(SL), "symbol": "OTHER"}, algo=True).order is None
    wrong = {**rig.algo(SL), "algoId": "99999"}
    assert c.match_row(owned, wrong, algo=True).conflict
    assert c.match_row(owned, {"orderId": rig.algo(SL)["algoId"]}, algo=False).order is None
    assert c.match_row(owned, {"algoId": "55"}, algo=True).order is None
    rig.world.algos.append(wrong)
    rig.world.owner_stop(client="jv-mainintent12-sl0")
    _owner_adds(rig, "0.5", "1.5")
    assert run_mixed_exit(ctx).status == "waiting"
    assert alert_text("ownership_conflict", SYMBOL) in rig.texts
    assert wrong in rig.world.algos and rig.algo("jv-mainintent12-sl0")
    assert not any(o.leg == "cancel" for o in c.ctx_owned(ctx))
    assert c.find_owned(ctx, kind="regular", exchange_id="99999", client_id="jv-intent-1-x1") is None


def test_cancel_deduplication_needs_newer_sighting(rig: _Rig) -> None:
    rig.start()
    ctx = rig.ctx()
    old = c.snapshot(ctx)
    target = next(o for o in c.ctx_owned(ctx) if o.leg == "sl")
    rig.world.script = ["lost"]
    assert c.cancel_owned(ctx, target).sent
    row = rig.conn.execute("SELECT * FROM assist_quick_attempt WHERE leg='cancel'").fetchone()
    assert (row["target_client_order_id"], row["target_exchange_order_id"]) == (SL, target.exchange_id)

    def allowed(client: str) -> bool:
        return repo.leg_send_allowed(
            rig.conn,
            venue=VENUE,
            account_fp=rig.fp,
            symbol=SYMBOL,
            leg="cancel",
            target_client=client,
            target_exchange="algo:" + rig.algo(client)["algoId"],
        ).allowed

    assert c.reconcile_cancels(ctx, old) == 0
    assert not allowed(SL) and allowed(TP1) and allowed(TP2)
    assert c.reconcile_cancels(ctx, c.snapshot(ctx)) == 1
    assert allowed(SL)
    assert (
        rig.conn.execute("SELECT terminal_outcome FROM assist_quick_attempt WHERE leg='cancel'").fetchone()[0]
        == "REJECTED"
    )
    assert not c.cancel_owned(ctx, target).sent
    assert rig.world.wire_names().count("cancel_algo") == 1


def test_cleaned_sighting_reopens_cleanup(rig: _Rig) -> None:
    rig.start()
    old = rig.algo(SL)
    _zero_residual(rig)
    rig.world.cancel_is_noop = False
    assert _cleanup(rig) == "cleaned"
    rig.world.algos.append(old)
    take_checkpoint(rig.ctx())
    assert c.obligation_open(rig.conn, LEDGER_INTENT)
    assert _cleanup(rig) == "cleared"
    assert not rig.world.algos and rig.state() == "CLEANED"
    assert [e["step"] for e in _events(rig, c.OBLIGATION_EVENT)] == ["open", "cleared"] * 2


def test_obligation_survives_failures_rearm_and_reopen(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.start()
    stop = next(o for o in c.ctx_owned(rig.ctx()) if o.leg == "sl")
    assert release_intent(rig.ctx()).status == "released"
    assert c.barrier(rig.ctx(), op=c.Op.CANCEL, cp=None, qty=None, target=stop).reason == "retained_stop"
    _request_rearm(rig)
    rig.set_position("0")
    rig.world.algos_mode = "error"
    ctx = rig.ctx()

    def fail(*a: Any, **kw: Any) -> None:
        raise RuntimeError

    monkeypatch.setattr(ctx.alerts, "try_send", fail)
    assert not notify(ctx, "released_leftover_orders")
    assert not take_checkpoint(ctx).complete
    assert c.obligation_open(rig.conn, LEDGER_INTENT)
    assert run_released(ctx) == "waiting"
    assert rearm_legacy(ctx, confirm=True).detail == "cleanup_pending"
    assert pending_owner_request(rig.conn, LEDGER_INTENT)
    rig.set_position("1")
    rig.world.algos_mode = "ok"
    rig.world.cancel_is_noop = True
    assert _cleanup(rig) == "waiting"
    assert c.obligation_open(rig.conn, LEDGER_INTENT)
    with pytest.raises(c.TransitionRefused, match="cleanup_pending"):
        c.transition(ctx, "RELEASED_OPEN", cp=take_checkpoint(ctx), reason="cleanup_done", obligation="clear")
    assert [e["step"] for e in _events(rig, c.OBLIGATION_EVENT)] == ["open"]
    rig.world.cancel_is_noop = False
    assert _cleanup(rig) == "cleared"
    assert c.retention_valid(rig.conn, LEDGER_INTENT) is None and SL not in [
        row["clientAlgoId"] for row in rig.world.algos
    ]


@pytest.mark.parametrize("fail_at", ["cleaned", "done", "cleared"])
def test_atomic_cleaned_done_clear(rig: _Rig, monkeypatch: pytest.MonkeyPatch, fail_at: str) -> None:
    rig.start()
    _zero_residual(rig)
    rig.world.cancel_is_noop = False
    real = repo.append_event_in_tx
    injected = []

    def fail(conn: sqlite3.Connection, **kw: Any) -> None:
        real(conn, **kw)
        if (
            kw["kind"] in {"protect_settle", c.MIXED_EVENT, c.OBLIGATION_EVENT}
            and kw["detail"]["step"] == fail_at
        ):
            injected.append(fail_at)
            raise sqlite3.OperationalError("rollback")

    with monkeypatch.context() as m:
        m.setattr(repo, "append_event_in_tx", fail)
        assert _cleanup(rig) == "waiting"
    assert injected == [fail_at]
    assert rig.state() == "OPEN" and c.obligation_open(rig.conn, LEDGER_INTENT)
    assert not any(e["step"] == "cleaned" for e in _events(rig, "protect_settle"))
    assert not any(e["step"] == "done" for e in _events(rig, c.MIXED_EVENT))
    assert [e["step"] for e in _events(rig, c.OBLIGATION_EVENT)] == ["open"]
    assert alert_text("mixed_exit_done", SYMBOL) not in rig.texts
    assert _cleanup(rig) == "cleaned" and rig.state() == "CLEANED"
    assert [e["step"] for e in _events(rig, c.OBLIGATION_EVENT)] == ["open", "cleared"]
    assert [e["step"] for e in _events(rig, c.MIXED_EVENT)].count("done") == 1


@pytest.mark.parametrize("mixed", [True, False])
def test_scheduled_cleanup_sends_released_ack_needed(rig: _Rig, mixed: bool) -> None:
    rig.start()
    if mixed:
        _owner_adds(rig, "0.5", "1.5")
        assert run_mixed_exit(rig.ctx()).status == "done"
    else:
        assert release_intent(rig.ctx()).status == "released"
    _flatten(rig, "1.5" if mixed else "1", "1099")
    for _ in range(2):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
        assert task and task.kind in {TASK_RELEASED, "cleanup"}
        run_task(rig.ctx(), task.kind)
    assert rig.state() == "RELEASED_OPEN"
    command = f"jarvise assist quick-account clear-external --venue {VENUE} --symbol {SYMBOL} --confirm clear-external:{SYMBOL}"
    assert rig.texts.count(alert_text("released_ack_needed", SYMBOL, command)) == 1


def test_queued_delivery_uses_episode_alert_state(rig: _Rig) -> None:
    rig.start()
    _owner_adds(rig, "0.5", "1.5")
    ctx = rig.ctx()
    text = alert_text("mixed_exit_released", SYMBOL)
    calls = []

    def sender(body: str, **kw: Any) -> int | None:
        if body == text:
            calls.append(text)
            if len(calls) == 1:
                return None
        return 1

    ctx.alerts = Alerter(sender)
    assert run_mixed_exit(ctx).status == "done"
    assert ctx.alerts.flush(rig.conn, WALL + 1) == 0
    key = episode_alert_key(rig.conn, "mixed_exit_released", SYMBOL, LEDGER_INTENT, 0)
    assert (
        rig.conn.execute(
            "SELECT last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?", (key,)
        ).fetchone()[0]
        == WALL + 1
    )
    assert not any(e["step"] == "release_alert_sent" for e in _events(rig, c.MIXED_EVENT))
    run_released(ctx)
    assert calls == [text, text]


def _calls() -> Iterator[tuple[Path, ast.Call, list[ast.FunctionDef]]]:
    for path in ROOT.glob("*.py"):
        tree = ast.parse(path.read_text())
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            node: ast.AST = call
            scope = []
            while node in parents:
                node = parents[node]
                if isinstance(node, ast.FunctionDef):
                    scope.append(node)
            yield path, call, scope


def test_venue_writes_only_in_send_write_closures() -> None:
    writes = {"market_order", "place_algo_stop", "cancel_order", "cancel_algo"}
    found = set()
    factories = set()
    for path, call, scope in _calls():
        if not path.name.startswith("protect_"):
            continue
        if isinstance(call.func, ast.Name) and call.func.id == "send_write":
            params = {kw.arg: kw.value for kw in call.keywords}
            assert {"op", "cp", "qty", "target", "call"} <= params.keys()
            if isinstance(params["call"], ast.Call):
                factories.add(ast.unparse(params["call"].func))
        if not isinstance(call.func, ast.Attribute) or call.func.attr not in writes:
            continue
        found.add(call.func.attr)
        assert len(scope) >= 2 and ast.unparse(call.func.value) == "writer", (path, call.lineno)
        inner, outer = scope[:2]
        refs = [n for n in ast.walk(outer) if isinstance(n, ast.Name) and n.id == inner.name]
        assert refs
        if outer.name == "_algo_op":
            assert all(
                any(isinstance(n, ast.Return) and n.value is ref for n in ast.walk(outer)) for ref in refs
            )
        else:
            assert all(
                any(
                    isinstance(n, ast.Call)
                    and ast.unparse(n.func) == "send_write"
                    and any(kw.arg == "call" and kw.value is ref for kw in n.keywords)
                    for n in ast.walk(outer)
                )
                for ref in refs
            )
    assert found == writes and factories == {"_algo_op"}


def test_lifecycle_writes_only_in_transition() -> None:
    seen = False
    for path, call, scope in _calls():
        name = ast.unparse(call.func).split(".")[-1]
        if name not in {"set_intent_state", "set_intent_state_in_tx"} or path.name == "repo.py":
            continue
        assert path.name == "protect_contract.py" and scope[0].name == "transition", (path, call.lineno)
        seen = True
    assert seen


def test_filters_only_through_context() -> None:
    direct = []
    for path, call, scope in _calls():
        if (
            not path.name.startswith("protect_")
            or not isinstance(call.func, ast.Attribute)
            or call.func.attr != "symbol_filters"
        ):
            continue
        if ast.unparse(call.func.value) == "ctx":
            assert not call.args and not call.keywords
        else:
            direct.append((path.name, scope[0].name, ast.unparse(call.func.value)))
    assert direct == [("protect_core.py", "symbol_filters", "self.writer")]
