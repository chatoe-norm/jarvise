"""#563 regressions. Real guard, dispatch fence and isolated ledger. No external I/O."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_adapter import _adapter, _routes
from tests.quick_live.test_mixed_exit import _market_closes, _owner_adds
from tests.quick_live.test_mixed_exit_round10 import SL, TP1, _cleanup, _deletes, _zero_residual
from tests.quick_live.test_ownership_proof import FALLBACK, _unknown_without_exchange_id
from tests.quick_live.test_pr5_ladder_flow import _Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE

from jarvise_assist import venue_window
from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live import protect_core as core
from jarvise_assist.quick_live.alerts import alert_text
from jarvise_assist.quick_live.protect_mixed_exit import run_mixed_exit


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Rig]:
    install_socket_guard(monkeypatch)
    made = _Rig(Path(), ":memory:")
    try:
        made.start()
        yield made
    finally:
        made.close()


def _order(rig: _Rig, client: str) -> contract.OwnedOrder:
    return next(o for o in contract.ctx_owned(rig.ctx()) if o.client_id == client)


def _answer_for(rig: _Rig, monkeypatch: pytest.MonkeyPatch, client: str, body: dict[str, Any]) -> None:
    original = rig.world.query_algo_order

    def answer(**kw: Any) -> Any:
        if kw.get("client_algo_id") == client or (
            kw.get("algo_id") is not None and kw["algo_id"] == body.get("algoId")
        ):
            return dict(body)
        return original(**kw)

    monkeypatch.setattr(rig.world, "query_algo_order", answer)


@pytest.mark.parametrize(
    "bad",
    [{"algoId": value} for value in (0, "0", " ", " 42", -1, True, 1.5)]
    + [{"status": "REJECTED", "algoStatus": "NEW"}],
)
def test_bad_rejection_cannot_drop_visible_stop(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, bad: dict[str, Any]
) -> None:
    _owner_adds(rig, "0.5", "1.5")
    _unknown_without_exchange_id(rig, FALLBACK)
    stop = dict(rig.algo(SL), symbol=SYMBOL, clientAlgoId=FALLBACK, algoId="8090")
    rig.world.algos.append(stop)
    _answer_for(rig, monkeypatch, FALLBACK, {**stop, "algoStatus": "REJECTED", **bad})
    before = _order(rig, FALLBACK)
    assert core.sync_attempts(rig.ctx(), ("sl",)) == []
    assert before in contract.ctx_owned(rig.ctx())
    rig.world.cancel_is_noop = True
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert "8090" in _deletes(rig)
    assert _order(rig, FALLBACK).bare_id == "8090"


@pytest.mark.parametrize("bad", [{"symbol": None}, {"status": "NEW"}])
def test_bad_exact_reply_never_proves(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, bad: dict[str, Any]
) -> None:
    order = _order(rig, SL)
    body = dict(
        rig.algo(SL), symbol=SYMBOL, algoStatus="CANCELED", **{k: v for k, v in bad.items() if v is not None}
    )
    if bad.get("symbol", SYMBOL) is None:
        del body["symbol"]
    _answer_for(rig, monkeypatch, SL, body)
    assert contract.query_owned(rig.ctx(), order) is None
    assert _order(rig, SL) == order
    assert contract.open_evidence(rig.conn, LEDGER_INTENT, keep_retained=False)


@pytest.mark.parametrize("reader", ["snapshot", "checkpoint"])
def test_bad_snapshot_cannot_adopt_or_attach(rig: _Rig, reader: str) -> None:
    _unknown_without_exchange_id(rig, FALLBACK)
    before = _order(rig, FALLBACK)
    rig.world.algos.append(
        dict(
            rig.algo(SL),
            symbol=SYMBOL,
            clientAlgoId=FALLBACK,
            algoId="8090",
            status="REJECTED",
            actualOrderId=801,
        )
    )
    if reader == "snapshot":
        contract.snapshot(rig.ctx())
    else:
        core.take_checkpoint(rig.ctx())
    assert before in contract.ctx_owned(rig.ctx())
    assert all(o.bare_id != "801" for o in contract.ctx_owned(rig.ctx()))


def test_client_rejection_cannot_hide_live_sighting(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _owner_adds(rig, "0.5", "1.5")
    _unknown_without_exchange_id(rig, FALLBACK)
    stop = dict(rig.algo(SL), symbol=SYMBOL, clientAlgoId=FALLBACK, algoId="8090")
    rig.world.algos.append(stop)
    _answer_for(rig, monkeypatch, FALLBACK, dict(stop, algoId="8091", algoStatus="REJECTED"))
    assert run_mixed_exit(rig.ctx()).detail == "released"
    assert stop not in rig.world.algos
    assert "8090" in _deletes(rig) and "8091" not in _deletes(rig)


@pytest.mark.parametrize("source", ["query", "snapshot", "fallback"])
def test_child_survives_finished_without_id(rig: _Rig, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    client = TP1
    if source == "fallback":
        client = FALLBACK
        _unknown_without_exchange_id(rig, client)
        parent = dict(rig.algo(SL), algoId="8090", clientAlgoId=client)
    else:
        parent = rig.algo(TP1)
        rig.world.algos.remove(parent)
    body = dict(parent, symbol=SYMBOL, algoStatus="TRIGGERED", actualOrderId=8801)
    _answer_for(rig, monkeypatch, client, body)
    if source == "query":
        assert contract.query_owned(rig.ctx(), _order(rig, client)) == "TRIGGERED"
    elif source == "snapshot":
        rig.world.algos.append(body)
        contract.snapshot(rig.ctx())
        rig.world.algos.remove(body)
    else:
        core.sync_attempts(rig.ctx(), ("sl",))
    child = {"symbol": SYMBOL, "orderId": 8801, "clientOrderId": "child-8801", "status": "NEW"}
    rig.world.orders.append(child)
    body["algoStatus"] = "FINISHED"
    del body["actualOrderId"]
    _owner_adds(rig, "0.5", "1.5")
    run_mixed_exit(rig.ctx())
    assert child not in rig.world.orders
    assert "8801" in _deletes(rig)
    assert any(o.leg == "algo_child" and o.bare_id == "8801" for o in contract.ctx_owned(rig.ctx()))
    assert _market_closes(rig) == []


@pytest.mark.parametrize("zero", [False, True])
@pytest.mark.parametrize("ending", ["FINISHED", "CANCELED"])
def test_trigger_without_child_waits_once(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, zero: bool, ending: str
) -> None:
    if zero:
        _zero_residual(rig)
        rig.world.cancel_is_noop = False
    else:
        _owner_adds(rig, "0.5", "1.5")
    body = dict(rig.algo(SL), symbol=SYMBOL, algoStatus="TRIGGERED", actualOrderId="0")
    rig.world.algos.remove(rig.algo(SL))
    _answer_for(rig, monkeypatch, SL, body)
    if ending == "CANCELED":
        contract.query_owned(rig.ctx(), _order(rig, SL))
    body["algoStatus"] = ending
    assert run_mixed_exit(rig.ctx()).status == "waiting"
    assert _cleanup(rig) == "waiting"
    assert rig.texts.count(alert_text("mixed_exit_waiting", SYMBOL)) == 1
    assert rig.state() not in {"RELEASED_OPEN", "CLEANED"}
    body["actualOrderId"] = "8999"
    rig.world.order_status["8999"] = "FILLED"
    for _ in range(3):
        if not contract.obligation_open(rig.conn, LEDGER_INTENT):
            break
        _cleanup(rig)
    assert rig.state() == ("CLEANED" if zero else "RELEASED_OPEN")


@pytest.mark.parametrize("zero", [False, True])
def test_written_off_needs_exact_proof(rig: _Rig, monkeypatch: pytest.MonkeyPatch, zero: bool) -> None:
    if zero:
        _zero_residual(rig)
        rig.world.cancel_is_noop = False
    else:
        _owner_adds(rig, "0.5", "1.5")
    _unknown_without_exchange_id(rig, FALLBACK)
    rig.conn.execute(
        "UPDATE assist_quick_attempt SET state='WRITTEN_OFF',exchange_order_id='algo:8090' WHERE client_order_id=?",
        (FALLBACK,),
    )
    rig.conn.commit()
    stop = dict(rig.algo(SL), symbol=SYMBOL, clientAlgoId=FALLBACK, algoId="8090")
    rig.world.algos.append(stop)
    real = rig.world.open_algo_orders
    monkeypatch.setattr(
        rig.world, "open_algo_orders", lambda **kw: [r for r in real(**kw) if r["algoId"] != "8090"]
    )
    asked = []
    query = rig.world.query_algo_order

    def spy(**kw: Any) -> Any:
        asked.append(kw.get("algo_id"))
        return query(**kw)

    monkeypatch.setattr(rig.world, "query_algo_order", spy)
    result = run_mixed_exit(rig.ctx())
    assert "8090" in asked
    assert result.status == "waiting" and stop in rig.world.algos
    assert rig.state() not in {"RELEASED_OPEN", "CLEANED"}
    rig.world.owner_cancel(FALLBACK)
    assert _cleanup(rig) == ("cleaned" if zero else "released")


@pytest.mark.parametrize("leg", ["close", "trim"])
@pytest.mark.parametrize("fault", ["step", "expired_info", "unprepared"])
def test_dispatch_never_refreshes_after_checkpoint(rig: _Rig, leg: str, fault: str) -> None:
    ctx = rig.ctx()
    requests, handler = _routes(rig.clock, [httpx.Response(200, json={"status": "FILLED", "orderId": 81})])
    late: list[str] = []
    after = False

    def race(request: httpx.Request) -> httpx.Response:
        if after and request.method == "GET":
            late.append(request.url.path)
            if request.url.path.endswith("/time"):
                rig.fire(TP1, "0.5", "77", "0.5")
                _owner_adds(rig, "0.5", "1.0")
        return handler(request)

    ctx.writer, capture = _adapter(rig.conn, rig.clock, race, VENUE, rig.fp)
    try:
        if fault != "unprepared":
            ctx.prepare_writer()
        cp = core.take_checkpoint(ctx)
        assert cp.complete and cp.bot_qty == 1
        after = True
        attempt, client = core.leg_ids(ctx.intent_id, "c" if leg == "close" else "t", 1)

        def dispatch(writer: Any, token: Any) -> Any:
            if fault == "step":
                rig.clock.wall += 1100
            elif fault == "expired_info":
                writer._transport._info_mono = -(10**9)
            return writer.market_order(
                symbol=SYMBOL, side="SELL", qty=cp.bot_qty, client_id=client, reduce_only=True, dispatch=token
            )

        result = core.send_write(
            ctx,
            op=contract.Op(leg),
            cp=cp,
            qty=cp.bot_qty,
            target=None,
            leg=leg,
            leg_gen=1,
            attempt_id=attempt,
            client_id=client,
            call=dispatch,
        )
        assert late == []
        assert not result.sent
        assert not any(r.method == "POST" for r in requests)
    finally:
        capture.close()


def test_prepared_dispatch_only_posts(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = rig.ctx()
    requests, handler = _routes(rig.clock, [httpx.Response(200, json={"status": "FILLED", "orderId": 81})])
    ctx.writer, capture = _adapter(rig.conn, rig.clock, handler, VENUE, rig.fp)
    try:
        ctx.prepare_writer()
        cp = core.take_checkpoint(ctx)
        requests.clear()
        reads = []

        def mirror() -> Any:
            reads.append("redis")
            return venue_window.WindowRead("missing")

        monkeypatch.setattr(venue_window, "read_redis_mirror", mirror)
        attempt, client = core.leg_ids(ctx.intent_id, "c", 1)
        result = core.send_write(
            ctx,
            op=contract.Op.CLOSE,
            cp=cp,
            qty=cp.bot_qty,
            target=None,
            leg="close",
            leg_gen=1,
            attempt_id=attempt,
            client_id=client,
            call=lambda w, d: w.market_order(
                symbol=SYMBOL, side="SELL", qty=cp.bot_qty, client_id=client, reduce_only=True, dispatch=d
            ),
        )
        assert result.sent
        assert [r.method for r in requests] == ["POST"]
        assert reads == []
    finally:
        capture.close()


def test_scheduler_retries_omitted_delete_next_pass(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _order(rig, SL)
    for parent in list(rig.world.algos):
        if parent["clientAlgoId"] != SL:
            rig.world.owner_cancel(parent["clientAlgoId"])
    rig.world.script = ["lost"]
    assert contract.cancel_owned(rig.ctx(), target).sent
    assert contract.open_obligation(rig.ctx(), "leftover_seen")
    real = rig.world.open_algo_orders
    monkeypatch.setattr(
        rig.world, "open_algo_orders", lambda **kw: [r for r in real(**kw) if r["clientAlgoId"] != SL]
    )
    rig.world.cancel_is_noop = True
    counts = []
    for _ in range(4):
        assert _cleanup(rig) == "waiting"
        assert set(_deletes(rig)) == {target.bare_id}
        counts.append(len(_deletes(rig)))
    assert counts[:2] == [1, 2]
    assert all(b - a <= 1 for a, b in zip([1, *counts[:-1]], counts, strict=True))
    assert _market_closes(rig) == []


@pytest.mark.parametrize("path", ["entry", "close", "expiry"])
def test_invalid_regular_answer_cannot_prove_execution(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from jarvise_assist.quick_live import guard, protect_close, protect_settle

    body = {
        "symbol": SYMBOL,
        "orderId": 55,
        "clientOrderId": "cid-entry",
        "status": "FILLED",
        "algoStatus": "NEW",
        "executedQty": "1",
    }
    monkeypatch.setattr(rig.world, "query_order", lambda **kw: body)
    ctx = rig.ctx()
    if path == "entry":
        assert protect_settle._entry_accounted(ctx, "long") is None
    elif path == "close":
        row = {"client_order_id": "cid-entry", "exchange_order_id": "55", "terminal_outcome": "FILLED"}
        assert protect_close._query_execution(ctx, row) is None
    else:
        assert guard._query_one(ctx.reader, SYMBOL, "cid-entry", "entry", 3) == (None, None)


def test_terminal_without_id_is_unproven(rig: _Rig) -> None:
    _unknown_without_exchange_id(rig, FALLBACK)
    rig.conn.execute(
        "UPDATE assist_quick_attempt SET state='TERMINAL',terminal_outcome='CANCELED' WHERE client_order_id=?",
        (FALLBACK,),
    )
    rig.conn.commit()
    assert FALLBACK in contract.open_evidence(rig.conn, LEDGER_INTENT, keep_retained=False)


def test_malformed_row_cannot_verify_cover(rig: _Rig) -> None:
    rig.algo(SL)["algoId"] = "0"
    cp = core.take_checkpoint(rig.ctx())
    assert not cp.complete or not cp.stops


def test_rediscovery_remembers_trigger_across_restart(rig: _Rig) -> None:
    from tests.quick_live.test_dispatch_handover import _clean_and_retire

    parent = _clean_and_retire(rig)
    parent.update(symbol=SYMBOL, algoStatus="TRIGGERED")
    assert (
        contract.scan_symbol_orders(rig.conn, VENUE, rig.fp, SYMBOL, [], [parent], now_ms=rig.clock.wall) == 1
    )
    rig.world.query_status[SL] = "CANCELED"
    assert _cleanup(rig) == "waiting"
    assert contract.obligation_open(rig.conn, LEDGER_INTENT)


@pytest.mark.parametrize("algo", [False, True])
def test_reader_rejects_unmatched_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, algo: bool) -> None:
    from tests.quick_live.test_reader import _ok, _reader

    from jarvise_assist.quick_live.transport import QuickReadError

    install_socket_guard(monkeypatch)
    row = {"symbol": SYMBOL, "status": "NEW", "orderId": 7, "clientOrderId": "other", "algoId": 7}
    reader, _ = _reader(tmp_path, lambda request: _ok(request, row))
    with closing(reader._transport._conn), closing(reader), pytest.raises(QuickReadError):
        if algo:
            reader.query_algo_order(symbol=SYMBOL, algo_id="8")
        else:
            reader.query_order(symbol=SYMBOL, orig_client_order_id="ours")


def test_followup_query_cannot_resolve_from_wrong_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from decimal import Decimal

    from tests.quick_live.support import Clock
    from tests.quick_live.test_transport_rf1 import _dispatch, _state, _world
    from tests.quick_live.test_transport_rf4 import _routes as routes

    from jarvise_assist.quick_live.transport import QuickTransportError

    install_socket_guard(monkeypatch)
    clock = Clock(1_700_000_000_000, 0)
    wrong = {"symbol": SYMBOL, "clientOrderId": "other", "orderId": 90, "status": "FILLED"}
    box = _world(
        tmp_path,
        routes(clock, httpx.Response(200, content=b""), query=httpx.Response(200, json=wrong)),
        clock=clock,
    )
    with closing(box.conn), closing(box.transport._client):
        dispatch = _dispatch(box, attempt_id="unmatched", client_order_id="cid-unmatched")
        with pytest.raises(QuickTransportError) as failed:
            box.adapter.market_order(
                symbol=SYMBOL, side="BUY", qty=Decimal("0.001"), client_id="cid-unmatched", dispatch=dispatch
            )
        assert failed.value.sent and _state(box.conn, "unmatched") == ("UNKNOWN_HELD", None)


def test_written_off_client_lookup_only_binds_id(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _unknown_without_exchange_id(rig, FALLBACK)
    rig.conn.execute(
        "UPDATE assist_quick_attempt SET state='WRITTEN_OFF' WHERE client_order_id=?", (FALLBACK,)
    )
    rig.conn.commit()
    body = dict(rig.algo(SL), symbol=SYMBOL, clientAlgoId=FALLBACK, algoId="8090", algoStatus="CANCELED")
    exact = []

    def lookup(**kw: Any) -> Any:
        if kw.get("client_algo_id") == FALLBACK:
            return body
        exact.append(kw.get("algo_id"))
        return None if len(exact) == 1 else body

    monkeypatch.setattr(rig.world, "query_algo_order", lookup)
    assert not contract.prove_terminal(rig.ctx(), _order(rig, FALLBACK))
    bound = _order(rig, FALLBACK)
    assert bound.bare_id == "8090" and exact == ["8090"]
    assert bound.attempt_state == "WRITTEN_OFF"
    assert contract.prove_terminal(rig.ctx(), bound)


def test_fallback_child_kept_when_book_also_sees_parent(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _unknown_without_exchange_id(rig, FALLBACK)
    stop = dict(rig.algo(SL), symbol=SYMBOL, clientAlgoId=FALLBACK, algoId="8090")
    rig.world.algos.append(stop)
    _answer_for(rig, monkeypatch, FALLBACK, dict(stop, algoStatus="FINISHED", actualOrderId=8801))
    core.sync_attempts(rig.ctx(), ("sl",))
    assert any(o.leg == "algo_child" and o.bare_id == "8801" for o in contract.ctx_owned(rig.ctx()))
    assert _order(rig, FALLBACK).attempt_state != "TERMINAL"


def test_live_fallback_binds_and_accepts(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _unknown_without_exchange_id(rig, FALLBACK)
    stop = dict(
        rig.algo(SL), symbol=SYMBOL, clientAlgoId=FALLBACK, algoId="8090", status="new", algoStatus="new"
    )
    _answer_for(rig, monkeypatch, FALLBACK, stop)
    assert core.sync_attempts(rig.ctx(), ("sl",)) == []
    order = _order(rig, FALLBACK)
    assert order.attempt_state == "ACCEPTED_NOT_TERMINAL" and order.bare_id == "8090"
    rig.world.algos.append(stop)
    snap = contract.snapshot(rig.ctx())
    assert contract.order_evidence(rig.conn, LEDGER_INTENT, [order], snap)[order.key] == contract.SEEN_LIVE


@pytest.mark.parametrize("source", ["book", "query"])
def test_guard_remembers_child_before_scheduling(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from jarvise_assist.quick_live import guard

    parent = rig.algo(TP1)
    trigger = dict(parent, symbol=SYMBOL, algoStatus="TRIGGERING", actualOrderId=8801)
    if source == "book":
        parent.update(trigger)
    else:
        rig.world.algos.remove(parent)
        _answer_for(rig, monkeypatch, TP1, trigger)

    scheduled = []
    hook = SimpleNamespace(on_outcome=lambda *_args: scheduled.append(contract.ctx_owned(rig.ctx())))
    settings = replace(guard._load(rig.conn), guard_mode="on", protect=hook)
    now = rig.clock.wall
    outcome = guard._timed_read(rig.conn, rig.world, VENUE, rig.fp, SYMBOL, settings, None, now, now)
    assert all(o.bare_id != "8801" for o in contract.ctx_owned(rig.ctx()))
    guard._hand_to_protect(rig.conn, VENUE, rig.fp, outcome, settings, now)
    assert any(o.leg == "algo_child" and o.bare_id == "8801" for o in scheduled[0])


def test_account_snapshot_cannot_feed_invalid_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.quick_live.test_reader import _ok, _reader

    from jarvise_assist.quick_live.transport import QuickReadError

    install_socket_guard(monkeypatch)
    row = {"symbol": SYMBOL, "status": "NEW", "algoStatus": "FINISHED", "algoId": 7, "actualOrderId": 8801}
    reader, _ = _reader(tmp_path, lambda request: _ok(request, [row]))
    with closing(reader._transport._conn), closing(reader), pytest.raises(QuickReadError):
        reader.open_algo_orders(symbol=None, strict=True)


def test_unknown_client_lookup_does_not_prove_an_omitted_live_stop(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unknown_without_exchange_id(rig, FALLBACK)
    stop = dict(rig.algo(SL), symbol=SYMBOL, clientAlgoId=FALLBACK, algoId="8090")
    original = rig.world.query_algo_order

    def lookup(**kw: Any) -> Any:
        if kw.get("client_algo_id") == FALLBACK:
            return dict(stop, algoStatus="CANCELED")
        if kw.get("algo_id") == "8090":
            return stop
        return original(**kw)

    monkeypatch.setattr(rig.world, "query_algo_order", lookup)
    core.sync_attempts(rig.ctx(), ("sl",))
    order = _order(rig, FALLBACK)
    assert order.bare_id == "8090"
    assert order.attempt_state != "TERMINAL"
    assert not contract.prove_terminal(rig.ctx(), order)
