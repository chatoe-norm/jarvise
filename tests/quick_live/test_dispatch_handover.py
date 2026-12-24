"""PR-B: stale dispatch, mixed handover, CLEANED rediscovery, DELETE retry, queued alerts."""

from __future__ import annotations

from copy import copy
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import EXCHANGE
from tests.quick_live.support import identity
from tests.quick_live.test_adapter import _INFO, Capture
from tests.quick_live.test_mixed_exit import _market_closes, _owner_adds
from tests.quick_live.test_mixed_exit_round10 import _cleanup, _zero_residual
from tests.quick_live.test_pr5_ladder_flow import COVERED, _Rig
from tests.quick_live.test_pr5b_manage import _MRig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE, WALL

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live import protect_core
from jarvise_assist.quick_live.alerts import Alerter, alert_text
from jarvise_assist.quick_live.armed import armed_rows
from jarvise_assist.quick_live.client import BinanceAdapter
from jarvise_assist.quick_live.feed import feed_status, run_feed_pass
from jarvise_assist.quick_live.guard import run_guard_pass
from jarvise_assist.quick_live.guard_core import ALERT_ONLY, GuardAction
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_ladder import run_ladder
from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_pending, run_mixed_exit
from jarvise_assist.quick_live.protect_pool import (
    TASK_CLEANUP,
    TASK_EVIDENCE,
    ProtectHooks,
    choose_task,
    run_task,
)
from jarvise_assist.quick_live.protect_settle import run_evidence
from jarvise_assist.quick_live.repo import AttemptSpec, set_intent_state, stamp_intent
from jarvise_assist.quick_live.transport import DEMO_FAPI_BASE, QuickTransport
from jarvise_exchange.binance_spot import BinanceAuth

SL = "jv-intent-1-sl2"
TP1 = "jv-intent-1-t11"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path) -> Any:
    made = _Rig(tmp_path, "dispatch-handover.db")
    try:
        made.start()
        yield made
    finally:
        made.close()


class _PrepWriter:
    """World writes, with the real BinanceAdapter preparation path in front of dispatch."""

    def __init__(self, world: Any, adapter: BinanceAdapter) -> None:
        self._world = world
        self._adapter = adapter
        self.owned_adapter = adapter

    def prepare_write(self) -> None:
        prepare = getattr(self._adapter, "prepare_write", None)
        if callable(prepare):
            prepare()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._world, name)

    def market_order(self, **kw: Any) -> Any:
        dispatch = kw.get("dispatch")
        if dispatch is not None:
            transport = self._adapter._transport
            transport.ensure_clock(allow_stale=False)
            transport.ensure_exchange_info(allow_stale=False)
        return self._world.market_order(**kw)


def _adapter_for(rig: _Rig, on_time: Any) -> BinanceAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fapi/v1/time":
            on_time()
            return httpx.Response(200, json={"serverTime": rig.clock.wall})
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json={})

    capture = Capture(handler)
    transport = QuickTransport(
        base_url=DEMO_FAPI_BASE,
        client=capture,  # type: ignore[arg-type]
        venue="demo",
        conn=rig.conn,
        account_fp=rig.fp,
        wall_ms=rig.clock.wall_ms,
        mono_ms=rig.clock.mono_ms,
    )
    auth = BinanceAuth(api_key="trade-key-demo", hmac_secret="trade-secret-demo")
    read = BinanceAuth(api_key="read-key-demo", hmac_secret="read-secret-demo")
    return BinanceAdapter(transport, conn=rig.conn, trade_auth=auth, read_auth=read)


def test_tp_fill_and_owner_add_during_writer_prep_sends_no_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _MRig(tmp_path, monkeypatch, "dispatch-close.db")
    rig.start()
    raced = {"armed": False, "hits": 0}

    def on_time() -> None:
        if not raced["armed"]:
            return
        raced["armed"] = False
        raced["hits"] += 1
        rig.fire(TP1, "0.5", "77", "0.5")
        _owner_adds(rig, "0.5", "1.0")

    adapter = _adapter_for(rig, on_time)
    ctx = rig.ctx()
    ctx.writer = _PrepWriter(rig.world, adapter)
    real_checkpoint = take_checkpoint

    def after_checkpoint(inner: Any) -> Any:
        cp = real_checkpoint(inner)
        if cp.complete and not raced["hits"]:
            raced["hits"] += 1
            rig.fire(TP1, "0.5", "77", "0.5")
            _owner_adds(rig, "0.5", "1.0")
        return cp

    import jarvise_assist.quick_live.protect_close as close_mod
    import jarvise_assist.quick_live.protect_core as core_mod

    close_mod.take_checkpoint = after_checkpoint  # type: ignore[method-assign]
    core_mod.take_checkpoint = after_checkpoint  # type: ignore[method-assign]
    rig.set_mark("94")
    try:
        close_bot(ctx, "guard")
    finally:
        close_mod.take_checkpoint = real_checkpoint  # type: ignore[method-assign]
        core_mod.take_checkpoint = real_checkpoint  # type: ignore[method-assign]
    try:
        assert raced["hits"] == 1
        assert _market_closes(rig) == []
    finally:
        rig.close()


def test_owner_add_during_stop_swap_starts_handover_without_stop_swapped(rig: _Rig) -> None:
    rig.fire(TP1, "0.5", "77", "0.5")
    real = take_checkpoint
    seen = {"n": 0}

    def racing(ctx: Any) -> Any:
        seen["n"] += 1
        if seen["n"] == 2:
            _owner_adds(rig, "0.5", "1.0")
        return real(ctx)

    import jarvise_assist.quick_live.protect_ladder as ladder

    ladder.take_checkpoint = racing  # type: ignore[method-assign]
    try:
        result = run_ladder(rig.ctx())
    finally:
        ladder.take_checkpoint = real  # type: ignore[method-assign]
    steps = [
        row[0]
        for row in rig.conn.execute(
            "SELECT json_extract(detail_json, '$.step') FROM assist_quick_event WHERE intent_id=?",
            (LEDGER_INTENT,),
        )
    ]
    assert "stop_resized" not in steps
    assert result.detail != "stop_swapped"
    assert mixed_exit_pending(rig.conn, LEDGER_INTENT) or result.detail == "mixed_exit"


def test_evidence_checkpoint_hands_over_when_mixed(rig: _Rig) -> None:
    _owner_adds(rig, "0.5", "1.5")
    result = run_evidence(rig.ctx())
    assert mixed_exit_pending(rig.conn, LEDGER_INTENT) or result.status in {"waiting", "done", "released"}
    assert _market_closes(rig) == []


def _clean_and_retire(rig: _Rig) -> dict[str, Any]:
    old = dict(rig.algo(SL))
    _zero_residual(rig)
    rig.world.cancel_is_noop = False
    assert _cleanup(rig) == "cleaned"
    assert rig.state() == "CLEANED"
    # Complete the loss window so the ledger itself no longer needs the symbol.
    rig.clock.sleep(301)
    assert take_checkpoint(rig.ctx()).complete
    rig.world.read_log.clear()
    rig.fake.calls.clear()
    return old


def _history(rig: _Rig, symbol: str, intent: str) -> None:
    stamp = replace(identity(rig.fp, intent_id=intent, symbol=symbol), venue=VENUE)
    assert stamp_intent(rig.conn, stamp, WALL - 1).ok
    set_intent_state(
        rig.conn,
        intent_id=intent,
        venue=VENUE,
        account_fp=rig.fp,
        symbol=symbol,
        state="CLEANED",
        position_flat=True,
        now_ms=WALL - 1,
    )


@pytest.fixture
def scheduler(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(protect_core, "_mono", rig.clock.mono_ms)
    monkeypatch.setattr(protect_core, "_wall", rig.clock.wall_ms)
    jobs: list[Any] = []
    alerts = Alerter(lambda *_a, **_kw: 1)

    def reader(*_args: Any) -> tuple[Any, None]:
        # Thread-owned readers share the scripted venue and its read log.
        return copy(rig.world), None

    hooks = ProtectHooks(
        db_path=rig.conn.execute("PRAGMA database_list").fetchone()[2],
        reader_factory=reader,
        writer_factory=lambda *_a: (rig.world, None),
        alerts=alerts,
        runner=jobs.append,
        route=lambda *_a: EXCHANGE,
    )

    def one_pass() -> None:
        run_guard_pass(
            rig.conn,
            now_ms=rig.clock.wall_ms(),
            clock=rig.clock.wall_ms,
            guard_mode="on",
            factory=reader,
            protect=hooks,
            alerter=alerts,
        )

    try:
        yield one_pass, jobs
    finally:
        hooks.shutdown()


def test_cleaned_stop_is_found_by_the_scheduler_after_owner_reopens(rig: _Rig, scheduler: Any) -> None:
    one_pass, jobs = scheduler
    old = _clean_and_retire(rig)
    for symbol in ("AAAUSDT", "BBBUSDT"):
        _history(rig, symbol, "old-" + symbol)
    rig.world.algos.append(old)
    rig.set_position("0.5")
    assert armed_rows(rig.conn, VENUE, rig.fp, now_ms=rig.clock.wall) == ()
    assert choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED) is None
    for _ in range(3):
        one_pass()
        assert not jobs
        if contract.obligation_open(rig.conn, LEDGER_INTENT):
            break
    assert {symbol for name, symbol in rig.world.read_log if name == "open_orders"} == {
        "AAAUSDT",
        "BBBUSDT",
        SYMBOL,
    }
    assert contract.obligation_open(rig.conn, LEDGER_INTENT)
    assert SYMBOL in armed_rows(rig.conn, VENUE, rig.fp, now_ms=rig.clock.wall)
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
    assert task and task.kind == TASK_CLEANUP and task.intent_id == LEDGER_INTENT
    one_pass()
    assert len(jobs) == 1
    before = len(rig.world.wire)
    jobs.pop()()
    assert [(name, str(info["algo_id"])) for name, info in rig.world.wire[before:]] == [
        ("cancel_algo", str(old["algoId"]))
    ]
    assert not any(str(row.get("clientAlgoId")) == SL for row in rig.world.algos)
    assert not _market_closes(rig)


def test_twenty_cleaned_symbols_cost_one_book_pair_and_leave_feed_idle(rig: _Rig, scheduler: Any) -> None:
    one_pass, jobs = scheduler
    _clean_and_retire(rig)
    for i in range(19):
        _history(rig, f"OLD{i:02}USDT", f"old-{i}")
    assert not rig.world.algos and not rig.world.orders
    rig.set_position("0")
    one_pass()
    assert not rig.fake.calls
    assert rig.world.read_log == [("open_orders", SYMBOL), ("open_algo_orders", SYMBOL)]
    assert not jobs
    assert choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ()) is None
    assert armed_rows(rig.conn, VENUE, rig.fp, now_ms=rig.clock.wall) == ()
    assert feed_status(rig.conn, VENUE, rig.fp, now_ms=rig.clock.wall).reason == "idle"
    rig.world.read_log.clear()
    assert (
        run_feed_pass(rig.conn, rig.world, venue=VENUE, account_fp=rig.fp, now_ms=rig.clock.wall).reason
        == "skipped"
    )
    assert not rig.world.read_log and not rig.fake.calls


def _old_stop(rig: _Rig) -> None:
    _history(rig, SYMBOL, "older")
    rig.conn.execute(
        """INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, terminal_outcome, created_at_ms, updated_at_ms, exchange_order_id
        ) VALUES ('older:sl', 'older', ?, ?, ?, 'sl', 1, 0, 'old-stop', 'TERMINAL',
                  'CANCELED', 1, 2, 'algo:98765')""",
        (VENUE, rig.fp, SYMBOL),
    )
    rig.conn.commit()
    rig.world.algos.append(dict(rig.algo(SL), algoId="98765", clientAlgoId="old-stop"))


def test_new_intent_task_finds_cleaned_stop_without_extra_reads(rig: _Rig) -> None:
    actions = (GuardAction(ALERT_ONLY, SYMBOL, "incomplete_checkpoint", LEDGER_INTENT),)
    baseline = rig.ctx()
    assert run_evidence(baseline).status == "none"
    _old_stop(rig)
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, actions)
    assert task and task.kind == TASK_EVIDENCE and task.intent_id == LEDGER_INTENT
    rig.world.read_log.clear()
    ctx = rig.ctx()
    assert run_task(ctx, task.kind) == "none"
    assert ctx.io_seq == baseline.io_seq == 5
    assert rig.world.read_log.count(("open_orders", SYMBOL)) == 1
    assert rig.world.read_log.count(("open_algo_orders", SYMBOL)) == 1
    assert contract.obligation_open(rig.conn, "older")
    assert not contract.obligation_open(rig.conn, LEDGER_INTENT)
    pending = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, actions)
    assert pending and pending.kind == TASK_CLEANUP and pending.intent_id == "older"


def test_snapshot_finds_old_stop_using_only_the_requested_book(rig: _Rig) -> None:
    _old_stop(rig)
    ctx = rig.ctx()
    assert contract.snapshot(ctx, algos_only=True) is not None
    assert ctx.io_seq == 1
    assert contract.obligation_open(rig.conn, "older")
    assert not contract.obligation_open(rig.conn, LEDGER_INTENT)


def test_leftover_scan_loads_only_cleaned_ownership(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _old_stop(rig)
    loaded = []
    real = contract.owned_orders

    def load(*args: Any) -> Any:
        loaded.append(args[-1])
        return real(*args)

    monkeypatch.setattr(contract, "owned_orders", load)
    assert contract.scan_symbol_orders(rig.conn, VENUE, rig.fp, SYMBOL, [], rig.world.algos, now_ms=WALL) == 1
    assert loaded == ["older"]
    assert contract.obligation_open(rig.conn, "older")


def test_guard_skips_a_symbol_already_assigned_to_a_task(rig: _Rig, scheduler: Any) -> None:
    one_pass, jobs = scheduler
    _old_stop(rig)
    set_intent_state(
        rig.conn,
        intent_id=LEDGER_INTENT,
        venue=VENUE,
        account_fp=rig.fp,
        symbol=SYMBOL,
        state="SETTLING",
        position_flat=False,
        now_ms=WALL,
    )
    rig.world.read_log.clear()
    one_pass()
    assert len(jobs) == 1
    assert rig.world.read_log.count(("open_orders", SYMBOL)) == 1
    assert rig.world.read_log.count(("open_algo_orders", SYMBOL)) == 1
    assert not contract.obligation_open(rig.conn, "older")


def test_round_robin_wraps_after_failed_reads_and_ignores_foreign_orders(rig: _Rig, scheduler: Any) -> None:
    one_pass, jobs = scheduler
    old = _clean_and_retire(rig)
    _history(rig, "ZZZUSDT", "other")
    rig.world.algos_mode = "error"
    one_pass()
    rig.world.algos_mode = "ok"
    rig.world.algos.append(dict(old, algoId="999999", clientAlgoId="jv-main-sl0"))
    one_pass()
    one_pass()
    assert [sym for name, sym in rig.world.read_log if name == "open_algo_orders"] == [
        SYMBOL,
        "ZZZUSDT",
        SYMBOL,
    ]
    assert not contract.obligation_open(rig.conn, LEDGER_INTENT)
    assert not jobs


@pytest.mark.parametrize("leg", ["close", "trim"])
def test_watermark_advance_between_checkpoint_and_dispatch_blocks_send(rig: _Rig, leg: str) -> None:
    ctx = rig.ctx()
    cp = take_checkpoint(ctx)
    assert cp.complete and cp.trade_version == 10
    attempt, client = protect_core.leg_ids(LEDGER_INTENT, "c" if leg == "close" else "t", 1)
    before = list(rig.world.wire)

    def advance_then_send(writer: Any, dispatch: Any) -> Any:
        rig.conn.execute(
            """UPDATE assist_quick_ledger_watermark SET last_trade_id=10
               WHERE venue=? AND account_fp=? AND symbol=? AND stream='trades'""",
            (VENUE, rig.fp, SYMBOL),
        )
        rig.conn.commit()
        return writer.market_order(
            symbol=SYMBOL, side="SELL", qty=cp.bot_qty, client_id=client, dispatch=dispatch
        )

    result = protect_core.send_write(
        ctx,
        op=contract.Op.CLOSE if leg == "close" else contract.Op.TRIM,
        cp=cp,
        qty=cp.bot_qty,
        target=None,
        leg=leg,
        leg_gen=1,
        attempt_id=attempt,
        client_id=client,
        call=advance_then_send,
    )
    assert not result.sent and rig.world.wire == before
    assert not protect_core.checkpoint_usable(ctx, cp)
    assert (
        rig.conn.execute(
            """SELECT json_extract(detail_json, '$.detail') FROM assist_quick_event
           WHERE kind='refusal' AND attempt_id=?""",
            (attempt,),
        ).fetchone()[0]
        == "stale_task"
    )


def test_live_exact_query_frees_an_uncertain_delete(rig: _Rig) -> None:
    target = next(order for order in contract.ctx_owned(rig.ctx()) if order.leg == "sl")
    rig.world.script = ["lost"]
    assert contract.cancel_owned(rig.ctx(), target).sent
    row = rig.conn.execute("SELECT state FROM assist_quick_attempt WHERE leg='cancel'").fetchone()
    assert str(row["state"]) in {"UNKNOWN_HELD", "SENT", "ACCEPTED_NOT_TERMINAL"}
    rig.world.algos[:] = [item for item in rig.world.algos if item.get("clientAlgoId") != SL]
    rig.world.query_status[SL] = "NEW"
    snap = contract.snapshot(rig.ctx())
    contract.reconcile_cancels(rig.ctx(), snap)
    before = rig.world.wire_names().count("cancel_algo")
    contract.cancel_owned(rig.ctx(), target)
    assert rig.world.wire_names().count("cancel_algo") == before + 1


def test_queued_waiting_and_leftover_alerts_drop_after_cleanup(rig: _Rig) -> None:
    delivered: list[str] = []
    waiting = alert_text("mixed_exit_waiting", SYMBOL)
    leftover = alert_text("released_leftover_orders", SYMBOL)

    def send(body: str, **_kw: Any) -> int | None:
        delivered.append(body)
        return None

    ctx = rig.ctx()
    ctx.alerts = Alerter(send)
    _owner_adds(rig, "0.5", "1.5")
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(ctx).status == "waiting"
    ctx.alerts.try_send(
        rig.conn,
        kind="mixed_exit_waiting",
        symbol=SYMBOL,
        intent=LEDGER_INTENT,
        generation=0,
        now_ms=WALL,
    )
    ctx.alerts.try_send(
        rig.conn,
        kind="released_leftover_orders",
        symbol=SYMBOL,
        intent=LEDGER_INTENT,
        generation=0,
        now_ms=WALL,
    )
    rig.world.cancel_is_noop = False
    for _ in range(6):
        task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
        if task is None:
            break
        run_task(rig.ctx(), task.kind)
    delivered.clear()
    ctx.alerts.flush(rig.conn, WALL + 1000)
    assert waiting not in delivered
    assert leftover not in delivered


def test_actual_order_id_zero_is_not_attached(rig: _Rig) -> None:
    order = next(item for item in contract.ctx_owned(rig.ctx()) if item.leg == "tp1")
    parent_id = order.bare_id

    def answer(**kw: Any) -> dict[str, Any]:
        return {
            "symbol": SYMBOL,
            "algoId": parent_id,
            "clientAlgoId": TP1,
            "algoStatus": "FINISHED",
            "actualOrderId": "0",
        }

    rig.world.query_algo_order = answer  # type: ignore[method-assign]
    contract.query_owned(rig.ctx(), order)
    assert all(item.bare_id != "0" for item in contract.ctx_owned(rig.ctx()))


def test_dispatch_spec_carries_checkpoint_authority() -> None:
    spec = AttemptSpec(
        attempt_id="a",
        intent_id="i",
        venue=VENUE,
        account_fp="fp",
        symbol=SYMBOL,
        leg="close",
        leg_gen=1,
        position_gen=0,
        client_order_id="jv-intent-1-c1",
        holder="h",
        epoch=1,
    )
    assert hasattr(spec, "expected_trade_version")
    assert hasattr(spec, "checkpoint_taken_ms")
