"""PR-B: stale dispatch, mixed handover, CLEANED rediscovery, DELETE retry, queued alerts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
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
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_ladder import run_ladder
from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_pending, run_mixed_exit
from jarvise_assist.quick_live.protect_pool import choose_task, run_task
from jarvise_assist.quick_live.protect_settle import run_evidence
from jarvise_assist.quick_live.repo import AttemptSpec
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


def test_cleaned_stop_is_found_by_the_scheduler_after_owner_reopens(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = dict(rig.algo(SL))
    _zero_residual(rig)
    rig.world.cancel_is_noop = False
    assert _cleanup(rig) == "cleaned"
    assert rig.state() == "CLEANED"
    rig.world.algos.append(old)
    rig.set_position("0.5")
    assert SYMBOL in armed_rows(rig.conn, VENUE, rig.fp, now_ms=WALL)
    monkeypatch.setattr(protect_core, "_mono", rig.clock.mono_ms)
    monkeypatch.setattr(protect_core, "_wall", rig.clock.wall_ms)
    from pathlib import Path as _Path

    from tests.quick_live.protect_world import EXCHANGE

    from jarvise_assist.quick_live.protect_pool import ProtectHooks

    db = str(_Path(rig.conn.execute("PRAGMA database_list").fetchone()[2]))
    jobs: list[Any] = []
    hooks = ProtectHooks(
        db_path=db,
        reader_factory=lambda *_a: (rig.world, None),
        writer_factory=lambda *_a: (rig.world, None),
        runner=jobs.append,
        route=lambda *_a: EXCHANGE,
    )
    for _ in range(4):
        hooks.on_outcome(rig.conn, VENUE, rig.fp, SYMBOL, COVERED, WALL)
        while jobs:
            jobs.pop(0)()
    assert not any(str(row.get("clientAlgoId")) == SL for row in rig.world.algos)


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
