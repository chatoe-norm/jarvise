"""PR-5a ladder through the production ledger, dispatch and settle, against a scripted venue.

The venue (``_BookWithTargets``) is the PR-4b test world plus FakeBinance
positions and trades. Every write is a fenced dispatch with an attempt row. TP
fills are algo children the ledger attributes from the open-algo read
(``actualOrderId``), as a triggered take profit reads on Binance. Entry 1 at
100, stop 95 (1R = 5), so TP1 is 105 and the default TP2 (2R) is 110.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.fake_binance import FakeBinance
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import EXCHANGE, TClock, core_settings, make_ctx
from tests.quick_live.test_ledger_matrix import _trade
from tests.quick_live.test_pr5_ladder_contract import PREVIEW, _BookWithTargets
from tests.quick_live.test_protect_ledger import (
    LEDGER_INTENT,
    MONO,
    SYMBOL,
    VENUE,
    WALL,
    _ingest,
    _setup,
)

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_live import protect_core
from jarvise_assist.quick_live.guard_core import QUERY, RESUME, SETTLE, GuardAction
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_gate import ROUTE_NONE, WriteRoute
from jarvise_assist.quick_live.protect_ladder import run_ladder
from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_started
from jarvise_assist.quick_live.protect_pool import TASK_LADDER, ProtectHooks, choose_task, run_task
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.protect_settle import run_settle
from jarvise_assist.quick_live.repo import set_intent_state

COVERED = (GuardAction(RESUME, SYMBOL, "covered", LEDGER_INTENT),)
D = Decimal


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


class _Rig:
    def __init__(
        self,
        tmp_path: Path,
        name: str,
        *,
        preview: str = PREVIEW,
        tp2: str | None = None,
        owner_add: str | None = None,
    ) -> None:
        self.conn, self.fp, self.exchange = _setup(
            tmp_path, name, generation=0, entry_qty="1", owner_trade=owner_add
        )
        assert _ingest(self.conn, self.fp, self.exchange).ok
        self.conn.execute("UPDATE assist_exec_intent SET preview_json=? WHERE id=?", (preview, LEDGER_INTENT))
        if tp2 is not None:
            # A row written around the guarded setters (old data or a direct edit).
            self.conn.execute(
                """
                INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
                VALUES ('quick_tp2_r', ?, 'test', 1)
                """,
                (tp2,),
            )
        self.conn.commit()
        set_intent_state(
            self.conn,
            intent_id=LEDGER_INTENT,
            venue=VENUE,
            account_fp=self.fp,
            symbol=SYMBOL,
            state="OPEN",
            position_flat=False,
            now_ms=WALL,
        )
        self.fake = FakeBinance()
        self.fake.trades = self.exchange.trades
        self.set_position(str(D("1") + D(owner_add or "0")))
        self.clock = TClock(wall=WALL, mono=MONO)
        self.world = _BookWithTargets(self.conn, self.clock, self.exchange, self.fake)
        self.texts: list[str] = []
        self.next_trade = 20

    def ctx(self) -> Any:
        return make_ctx(self.conn, self.fp, self.world, self.clock, self.texts, intent_id=LEDGER_INTENT)

    def set_position(self, qty: str) -> None:
        amount = D(qty)
        self.fake.positions = (
            [] if amount == 0 else [FuturesPosition(SYMBOL, "BOTH", amount, D("100"), D("100"), WALL)]
        )

    def algo(self, client: str) -> dict[str, Any]:
        return next(row for row in self.world.algos if row["clientAlgoId"] == client)

    def resting(self, kind: str) -> set[tuple[Decimal, Decimal]]:
        return {
            (D(str(row["triggerPrice"])), D(str(row["quantity"])))
            for row in self.world.algos
            if row["orderType"] == kind
        }

    def fire(self, client: str, qty: str, child: str, position: str) -> None:
        """A take profit triggers: the child fills, the venue shows it once, then drops the parent."""
        row = self.algo(client)
        row.update({"symbol": SYMBOL, "actualOrderId": child, "algoStatus": "TRIGGERED"})
        self.world.executed[client] = qty
        _trade(self.exchange, self.next_trade, f"-{qty}", order_id=child)
        self.next_trade += 1
        self.set_position(position)
        cp = take_checkpoint(self.ctx())
        assert cp.complete, cp.reason
        self.world.algos.remove(row)
        self.world.query_status[client] = "FINISHED"

    def start(self) -> None:
        assert restore_stop(self.ctx()).status == "placed"
        assert run_ladder(self.ctx()).status == "done"
        assert self.resting("TAKE_PROFIT_MARKET") == {(D("105"), D("0.5")), (D("110"), D("0.5"))}

    def state(self) -> str:
        row = self.conn.execute(
            "SELECT state FROM assist_quick_intent WHERE intent_id=?", (LEDGER_INTENT,)
        ).fetchone()
        return str(row[0])

    def close(self) -> None:
        self.conn.close()


@pytest.fixture
def rig(tmp_path: Path) -> Any:
    made = _Rig(tmp_path, "ladder-flow.db")
    try:
        yield made
    finally:
        made.close()


def _steps(conn: Any) -> list[str]:
    import json

    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind='protect_ladder' ORDER BY id"
    ).fetchall()
    return [str(json.loads(str(row[0])).get("step")) for row in rows]


def _tp_places(world: Any) -> list[dict[str, Any]]:
    return [
        info
        for name, info in world.wire
        if name == "place_algo_stop" and info["order_type"] == "TAKE_PROFIT_MARKET"
    ]


def _until_done(rig: _Rig, runs: int = 3) -> str:
    status = ""
    for _ in range(runs):
        status = run_ladder(rig.ctx()).status
        if status == "done":
            break
    return status


def test_tp1_fill_is_consumed_never_replaced_and_tp2_keeps_the_remainder(rig: _Rig) -> None:
    rig.start()
    rig.fire("jv-intent-1-t11", "0.5", "77", "0.5")
    assert take_checkpoint(rig.ctx()).bot_qty == D("0.5")
    # The read pass sees cover; the ledger moved, so the ladder is due.
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED)
    assert task is not None and task.kind == TASK_LADDER
    before = len(_tp_places(rig.world))
    assert run_ladder(rig.ctx()).status == "done"
    row = rig.conn.execute(
        "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE leg='tp1'"
    ).fetchone()
    assert tuple(row) == ("TERMINAL", "FILLED")
    # TP1 is consumed and never placed again; TP2 already matched the remainder.
    assert len(_tp_places(rig.world)) == before
    assert rig.resting("TAKE_PROFIT_MARKET") == {(D("110"), D("0.5"))}
    # Replace protection before cancelling the old stop, with a fresh read in between.
    assert rig.resting("STOP_MARKET") == {(D("95"), D("0.5"))}
    assert rig.world.wire_names()[-2:] == ["place_algo_stop", "cancel_algo"]
    assert rig.world.reads_at_write[-1] > rig.world.reads_at_write[-2]
    assert "stop_resized" in _steps(rig.conn)
    assert not any("ใหญ่กว่าส่วนของบอท" in text for text in rig.texts)  # no owner quantity, no alert
    # A restart mid-ladder re-derives the same book and sends nothing.
    sent = list(rig.world.wire)
    assert choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED) is None
    assert run_ladder(rig.ctx()).status == "done"
    assert rig.world.wire == sent


def test_tp2_fill_ends_flat_only_after_every_owned_order_is_proven_terminal(rig: _Rig) -> None:
    rig.start()
    rig.fire("jv-intent-1-t11", "0.5", "77", "0.5")
    assert run_ladder(rig.ctx()).status == "done"
    rig.world.owner_stop(client="owner-stop", qty="1", trigger="80")
    rig.fire("jv-intent-1-t21", "0.5", "78", "0")
    flat = (GuardAction(SETTLE, SYMBOL, "book_flat", LEDGER_INTENT),)
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, flat)
    assert task is not None and task.kind == "settle"
    # The cancel of our stop is acknowledged but the book still shows it: not FLAT.
    rig.world.cancel_is_noop = True
    assert run_settle(rig.ctx()).status == "pending"
    assert rig.state() == "SETTLE_PENDING"
    rig.world.cancel_is_noop = False
    assert run_settle(rig.ctx()).status == "cleaned"
    assert rig.state() == "CLEANED"
    # Only the owner's stop is left; no market order was ever sent.
    assert [row["clientAlgoId"] for row in rig.world.algos] == ["owner-stop"]
    assert "market_order" not in rig.world.wire_names()
    open_rows = rig.conn.execute(
        """
        SELECT COUNT(*) FROM assist_quick_attempt
        WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2') AND state <> 'TERMINAL'
        """,
        (LEDGER_INTENT,),
    ).fetchone()[0]
    assert open_rows == 0


def test_a_partial_tp1_fill_moves_the_remainder_to_tp2_cancel_first(rig: _Rig) -> None:
    rig.start()
    # TP1 triggers; its market child fills 0.3 of 0.5 and the rest expires.
    rig.fire("jv-intent-1-t11", "0.3", "77", "0.7")
    assert take_checkpoint(rig.ctx()).bot_qty == D("0.7")
    assert _until_done(rig) == "done"
    # TP1 is consumed (it filled, if only partly) and is not placed again; TP2
    # now carries the whole bot residual at the frozen 2R level.
    assert rig.resting("TAKE_PROFIT_MARKET") == {(D("110"), D("0.7"))}
    clients = [info["client_id"] for info in _tp_places(rig.world)]
    assert clients == ["jv-intent-1-t11", "jv-intent-1-t21", "jv-intent-1-t22"]
    # The old TP2 was cancelled and proven terminal before the new one went out.
    names = rig.world.wire_names()
    assert names[-2:] == ["cancel_algo", "place_algo_stop"]
    row = rig.conn.execute(
        "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE client_order_id='jv-intent-1-t21'"
    ).fetchone()
    assert tuple(row) == ("TERMINAL", "CANCELED")
    assert any("ปรับ TP/stop" in text for text in rig.texts)
    assert rig.resting("STOP_MARKET") == {(D("95"), D("0.7"))}


def test_an_unproven_cancel_places_no_replacement(rig: _Rig) -> None:
    rig.start()
    rig.fire("jv-intent-1-t11", "0.3", "77", "0.7")
    rig.world.cancel_is_noop = True
    for _ in range(3):
        assert run_ladder(rig.ctx()).status == "waiting"
    # The cancel went out once per look, the old TP2 is still resting, and no
    # replacement was ever sent next to it.
    assert [info["client_id"] for info in _tp_places(rig.world)] == ["jv-intent-1-t11", "jv-intent-1-t21"]
    assert rig.resting("TAKE_PROFIT_MARKET") == {(D("110"), D("0.5"))}
    assert "wait" in _steps(rig.conn)


@pytest.mark.parametrize(
    ("owner_add", "sale", "bot_left", "owner_left"),
    [(None, "0.4", "0.6", "0"), ("0.5", "0.3", "1", "0.2"), ("0.5", "0.8", "0.7", "0")],
)
def test_owner_sale_debits_owner_first_and_resizes_only_bot_orders(
    tmp_path: Path, owner_add: str | None, sale: str, bot_left: str, owner_left: str
) -> None:
    made = _Rig(tmp_path, "owner-sale.db")
    try:
        made.start()
        if owner_add is not None:
            _trade(made.exchange, made.next_trade, owner_add, order_id="1002")
            made.next_trade += 1
            made.set_position(str(D("1") + D(owner_add)))
            assert take_checkpoint(made.ctx()).mixed
        sent = list(made.world.wire)
        _trade(made.exchange, made.next_trade, "-" + sale, order_id="1001")
        made.set_position(str(D(bot_left) + D(owner_left)))
        cp = take_checkpoint(made.ctx())
        assert cp.complete, cp.reason
        assert (cp.bot_qty, cp.owner_qty) == (D(bot_left), D(owner_left))
        if D(owner_left) > 0:
            status = run_ladder(made.ctx()).status
            assert mixed_exit_started(made.conn, LEDGER_INTENT)
            assert status in {"waiting", "done", "closed"}
        else:
            assert _until_done(made, runs=6) == "done"
            assert made.resting("STOP_MARKET") == {(D("95"), D(bot_left))}
            assert sum(qty for _, qty in made.resting("TAKE_PROFIT_MARKET")) == D(bot_left)
            assert "market_order" not in made.world.wire_names()
            if D(bot_left) == 1:
                assert made.world.wire == sent
    finally:
        made.close()


def test_cancel_not_proven_never_adds_a_third_stop(rig: _Rig) -> None:
    rig.start()
    rig.fire("jv-intent-1-t11", "0.5", "77", "0.5")
    rig.world.cancel_is_noop = True
    for _ in range(3):
        assert run_ladder(rig.ctx()).status == "waiting"
        assert rig.resting("STOP_MARKET") == {(D("95"), D("1")), (D("95"), D("0.5"))}
    rig.world.cancel_is_noop = False
    assert _until_done(rig) == "done"
    assert rig.resting("STOP_MARKET") == {(D("95"), D("0.5"))}
    assert sum(info.get("order_type") == "STOP_MARKET" for _, info in rig.world.wire) == 2


def test_mixed_position_stop_covers_only_bot_residual(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "mixed.db")
    try:
        made.start()
        _trade(made.exchange, made.next_trade, "0.5", order_id="1002")
        made.next_trade += 1
        made.set_position("1.5")
        cp = take_checkpoint(made.ctx())
        assert cp.complete and cp.bot_qty == D("1") and cp.owner_qty == D("0.5")
        status = run_ladder(made.ctx()).status
        assert mixed_exit_started(made.conn, LEDGER_INTENT)
        assert status in {"waiting", "done", "closed"}
        assert (
            not any(row["clientAlgoId"].startswith("jv-") for row in made.world.algos) or status == "waiting"
        )
    finally:
        made.close()


def test_mixed_old_stop_cancel_not_proven_stays_explicitly_unsafe(tmp_path: Path) -> None:
    """Spec §3.6 keeps the old stop until the new one is verified. If the cancel is then
    not proven, both reduce-only stops rest and the old one (1) is larger than the bot
    residual (0.5): a trigger would also reduce the owner's 0.5. The bot cannot make
    that safe from its side, so it must never look safe: no third stop, an explicit
    owner-exposure event and alert on every pass, never FLAT, and a clean finish
    only once the old stop is proven gone.
    """
    made = _Rig(tmp_path, "mixed-cancel-fail.db")
    try:
        made.start()
        _trade(made.exchange, made.next_trade, "0.5", order_id="1002")
        made.next_trade += 1
        made.set_position("1.5")
        take_checkpoint(made.ctx())
        made.fire("jv-intent-1-t11", "0.5", "77", "1")
        made.world.cancel_is_noop = True
        for _ in range(3):
            result = run_ladder(made.ctx())
            assert result.status in {"waiting", "held"}
            assert "market_order" not in made.world.wire_names()
        assert mixed_exit_started(made.conn, LEDGER_INTENT)
        made.world.cancel_is_noop = False
        task = choose_task(made.conn, VENUE, made.fp, SYMBOL, COVERED)
        assert task is not None
        assert run_task(made.ctx(), task.kind) in {"released", "cleaned", "done", "pending"}
        assert not any(str(row.get("clientAlgoId") or "").startswith("jv-") for row in made.world.algos)
        done = take_checkpoint(made.ctx())
        assert done.owner_qty == D("0.5")
        assert made.fake.positions and D(str(made.fake.positions[0].position_amt)) == D("1")
        assert "market_order" not in made.world.wire_names()
    finally:
        made.close()


def test_mixed_unproven_old_stop_trigger_can_reduce_owner_qty(tmp_path: Path) -> None:
    """While the old mixed stop still rests, a simulated trigger of that stop
    reduces the owner's quantity. The ladder must already have marked the
    window unsafe; this pins the remaining exposure the fail-closed path
    cannot remove without cancelling the old stop first.
    """
    made = _Rig(tmp_path, "mixed-cancel-trigger.db")
    try:
        made.start()
        _trade(made.exchange, made.next_trade, "0.5", order_id="1002")
        made.next_trade += 1
        made.set_position("1.5")
        take_checkpoint(made.ctx())
        made.fire("jv-intent-1-t11", "0.5", "77", "1")
        made.world.cancel_is_noop = True
        assert run_ladder(made.ctx()).status == "waiting"
        old = next(
            row
            for row in made.world.algos
            if row["orderType"] == "STOP_MARKET" and D(str(row["quantity"])) == D("1")
        )
        old.update({"symbol": SYMBOL, "actualOrderId": "88", "algoStatus": "TRIGGERED"})
        _trade(made.exchange, made.next_trade, "-1", order_id="88")
        made.next_trade += 1
        made.set_position("0")
        made.world.algos.remove(old)
        made.world.query_status[str(old["clientAlgoId"])] = "FINISHED"
        cp = take_checkpoint(made.ctx())
        # The oversized stop closed the whole mixed position. Ownership may
        # refuse the print as a conflict; either way the owner quantity is gone
        # and the trade is not treated as a clean FLAT.
        if cp.complete:
            assert cp.owner_qty == D("0")
        else:
            assert cp.reason == "conflict"
        assert made.state() not in {"FLAT", "CLEANED"}
    finally:
        made.close()


def test_a_lost_take_profit_answer_is_never_sent_again(rig: _Rig) -> None:
    assert restore_stop(rig.ctx()).status == "placed"
    rig.world.script = ["lost"]
    assert run_ladder(rig.ctx()).status == "waiting"
    assert len(_tp_places(rig.world)) == 1
    row = rig.conn.execute("SELECT state FROM assist_quick_attempt WHERE leg='tp1'").fetchone()
    assert row[0] == "UNKNOWN_HELD"
    for _ in range(3):
        rig.clock.sleep(10)
        # An unknown attempt also makes the ledger checkpoint incomplete: no write either way.
        assert run_ladder(rig.ctx()).status in {"waiting", "incomplete"}
    # Nothing more went out: not TP1 again, and not TP2 while TP1 is unknown.
    assert len(_tp_places(rig.world)) == 1
    assert any("TP ยังไม่ทราบผล" in text for text in rig.texts)
    assert not any("ลองใหม่" in text for text in rig.texts)
    # Waiting is marked: the read pass starts no ladder until something moves.
    assert choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED) is None
    # The read pass sees the venue's terminal answer: due again.
    terminal = (*COVERED, GuardAction(QUERY, SYMBOL, "would mark TERMINAL (CANCELED, 0)", LEDGER_INTENT))
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, terminal)
    assert task is not None and task.kind == TASK_LADDER


def test_a_lost_answer_that_reads_back_on_the_book_is_accepted_not_resent(rig: _Rig) -> None:
    assert restore_stop(rig.ctx()).status == "placed"
    rig.world.script = ["accept_lost"]
    first = run_ladder(rig.ctx())
    assert first.status == "done", (first, _steps(rig.conn))
    # The read-back proved TP1 on the book; TP2 followed; TP1 went out once.
    clients = [info["client_id"] for info in _tp_places(rig.world)]
    assert clients == ["jv-intent-1-t11", "jv-intent-1-t21"]
    row = rig.conn.execute("SELECT state FROM assist_quick_attempt WHERE leg='tp1'").fetchone()
    assert row[0] == "ACCEPTED_NOT_TERMINAL"


@pytest.mark.parametrize("retry", [True, False])
def test_only_proven_rejections_can_retry_when_enabled(rig: _Rig, retry: bool) -> None:
    if not retry:
        rig.conn.execute(
            "INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms) "
            "VALUES ('quick_tp_retry', 'off', 'test', 1)"
        )
        rig.conn.commit()
    assert rig.ctx().settings.tp_retry is retry
    assert restore_stop(rig.ctx()).status == "placed"
    rig.world.script = ["reject"]
    run_ladder(rig.ctx())
    run_ladder(rig.ctx())
    clients = [info["client_id"] for info in _tp_places(rig.world)]
    assert clients.count("jv-intent-1-t11") == 1
    assert clients.count("jv-intent-1-t12") == int(retry)


def test_repeated_tp_rejections_stop_at_the_per_leg_bound(rig: _Rig) -> None:
    assert restore_stop(rig.ctx()).status == "placed"
    bound = rig.ctx().settings.max_replace
    rig.world.script = ["reject"] * (4 * bound)
    for _ in range(4 * bound):
        run_ladder(rig.ctx())
    clients = [info["client_id"] for info in _tp_places(rig.world)]
    assert len(set(clients)) == len(clients)
    for leg in ("t1", "t2"):
        assert sum(client.startswith(f"jv-intent-1-{leg}") for client in clients) == bound


@pytest.mark.parametrize("stored", ["1", "0.8", "0.3"])
def test_a_stored_tp2_that_breaks_the_rule_places_tp1_only(tmp_path: Path, stored: str) -> None:
    made = _Rig(tmp_path, f"bad-{stored}.db", tp2=stored)
    try:
        assert restore_stop(made.ctx()).status == "placed"
        assert run_ladder(made.ctx()).status == "done"
        assert made.resting("TAKE_PROFIT_MARKET") == {(D("105"), D("0.5"))}
        assert any("TP2 ใช้ไม่ได้" in text for text in made.texts)
    finally:
        made.close()


def test_tp2_zero_is_off_and_places_tp1_only(tmp_path: Path) -> None:
    made = _Rig(tmp_path, "off.db", tp2="0")
    try:
        assert restore_stop(made.ctx()).status == "placed"
        assert run_ladder(made.ctx()).status == "done"
        assert made.resting("TAKE_PROFIT_MARKET") == {(D("105"), D("0.5"))}
        assert not any("TP2" in text for text in made.texts)
    finally:
        made.close()


def test_the_tp2_distance_is_frozen_at_the_first_look(rig: _Rig) -> None:
    rig.start()
    from jarvise_assist.quick_live.repo import set_inert_override

    assert set_inert_override(rig.conn, "quick_tp2_r", "3", WALL).ok
    rig.fire("jv-intent-1-t11", "0.3", "77", "0.7")
    assert _until_done(rig) == "done"
    # The resized TP2 keeps the frozen 2R level, not the new 3R setting.
    assert rig.resting("TAKE_PROFIT_MARKET") == {(D("110"), D("0.7"))}


def test_the_frozen_tp1_share_and_distance_are_honoured(tmp_path: Path) -> None:
    preview = '{"stop": "95", "entry": "100", "cfg": {"quick_tp1_r": "1.5", "quick_tp1_close_pct": "30"}}'
    made = _Rig(tmp_path, "frozen.db", preview=preview)
    try:
        assert restore_stop(made.ctx()).status == "placed"
        assert run_ladder(made.ctx()).status == "done"
        # TP1 at 1.5R for 30%, TP2 (default 2R) for the remainder.
        assert made.resting("TAKE_PROFIT_MARKET") == {(D("107.5"), D("0.3")), (D("110"), D("0.7"))}
    finally:
        made.close()


def test_the_monitor_hook_runs_the_ladder_task_and_a_closed_route_writes_nothing(
    tmp_path: Path, rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hook-created contexts and the fake dispatcher must share one lease clock.
    # A freshly booted CI runner can have less uptime than the fake monotonic clock.
    monkeypatch.setattr(protect_core, "_mono", rig.clock.mono_ms)
    monkeypatch.setattr(protect_core, "_wall", rig.clock.wall_ms)
    assert restore_stop(rig.ctx()).status == "placed"
    db = str(tmp_path / "ladder-flow.db")
    jobs: list[Any] = []

    def hooks(route: WriteRoute) -> ProtectHooks:
        return ProtectHooks(
            db_path=db,
            reader_factory=lambda *_a: (rig.world, None),
            writer_factory=lambda *_a: (rig.world, None),
            runner=jobs.append,
            route=lambda _g, _v: route,
            core=core_settings(),
        )

    assert (
        hooks(WriteRoute(ROUTE_NONE, "guard_alert")).on_outcome(
            rig.conn, VENUE, rig.fp, SYMBOL, COVERED, WALL
        )
        == "started"
    )
    sent = list(rig.world.wire)
    for job in jobs:
        job()
    assert rig.world.wire == sent
    jobs.clear()
    assert hooks(EXCHANGE).on_outcome(rig.conn, VENUE, rig.fp, SYMBOL, COVERED, WALL) == "started"
    for job in jobs:
        job()
    assert len(_tp_places(rig.world)) == 2
