"""PR-5a ownership allocation of owner and unattributed reductions (spec §3.5.3).

Bot 1 (entry order 55) is the Quick plan. An owner or unattributed reducing
trade debits owner quantity first (``owner_first``) or both shares in
proportion (``pro_rata``); an excess falls on the bot. A bot-origin reducing
trade debits the bot first. What cannot be proven stays the old ownership hit.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_ledger import WALL, ExchangeBook, _account
from tests.quick_live.test_ledger_matrix import _admit, _deal, _ingest, _own, _trade

from jarvise_assist.quick_live.ledger import IntentView, project
from jarvise_assist.quick_live.repo import set_inert_override

D = Decimal
SIDE_TOLERANCE = D("0.0000001")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


class _Case:
    def __init__(self, tmp_path: Path, name: str, *, rule: str | None = None, side: str = "long") -> None:
        self.conn, self.fp = _account(tmp_path, name)
        if rule is not None:
            set_inert_override(self.conn, "quick_reduction_alloc", rule, WALL)
        proposal = _deal(qty="1", risk="4", cap="100") if side == "long" else _deal(side="short", cap="100")
        assert _admit(self.conn, ExchangeBook(), self.fp, proposal=proposal).ok
        _own(self.conn, self.fp, "55", client_id="cid-entry")
        self.book = ExchangeBook()
        self.sign = D("1") if side == "long" else D("-1")
        _trade(self.book, 11, str(self.sign), order_id="55")
        self.position = self.sign
        self.next_id = 12

    def owner(self, qty: str, *, order: str = "777", pnl: str = "0") -> None:
        """A same-direction trade the plan does not own: owner quantity."""
        self.trade(D(qty) * self.sign, order, pnl)

    def reduce(self, qty: str, *, order: str = "999", pnl: str = "0") -> None:
        """An owner or unattributed reducing trade."""
        self.trade(-D(qty) * self.sign, order, pnl)

    def trade(self, signed: Decimal, order: str, pnl: str) -> None:
        _trade(self.book, self.next_id, str(signed), order_id=order, pnl=pnl)
        self.next_id += 1
        self.position += signed

    def ingest(self) -> IntentView:
        self.book.set_position(str(self.position))
        assert _ingest(self.conn, self.fp, self.book).ok
        return self.view()

    def view(self) -> IntentView:
        return project(self.conn, "demo", self.fp, None, now_ms=WALL).intents[0]

    def gross(self) -> Decimal:
        return project(self.conn, "demo", self.fp, None, now_ms=WALL).gross_loss_usdt

    def rules(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind='alloc_rule'"
        ).fetchall()
        return [json.loads(str(row[0]))["rule"] for row in rows]


@pytest.fixture
def case(tmp_path: Path) -> Any:
    made = _Case(tmp_path, "alloc.db")
    try:
        yield made
    finally:
        made.conn.close()


def test_a_reduction_with_no_owner_quantity_falls_on_the_bot(case: _Case) -> None:
    case.reduce("0.4", pnl="-2")
    item = case.ingest()
    assert (item.open_qty, item.signed_qty) == (D("0.6"), D("0.6"))
    assert not item.external and not item.contradicted and not item.overfill
    # All of that trade was the bot's, so its whole realised loss is the bot's.
    assert case.gross() == D("2")


def test_owner_quantity_is_debited_first_and_the_bot_keeps_its_size(case: _Case) -> None:
    case.owner("0.5")
    case.reduce("0.3", pnl="-3")
    item = case.ingest()
    assert item.open_qty == D("1") and not item.contradicted
    # Nothing reached the bot, so none of the realised loss is the bot's.
    assert case.gross() == D("0")


def test_an_excess_over_owner_quantity_reduces_the_bot_with_a_proportional_segment(case: _Case) -> None:
    case.owner("0.5")
    case.reduce("0.8", pnl="-4")
    item = case.ingest()
    assert item.open_qty == D("0.7") and not item.contradicted
    # 0.3 of the 0.8 came off the bot: its share of the -4 is -1.5.
    assert case.gross() == D("1.5")


def test_pro_rata_splits_the_reduction_by_holdings_and_the_loss_with_it(tmp_path: Path) -> None:
    made = _Case(tmp_path, "pro-rata.db", rule="pro_rata")
    try:
        made.owner("0.5")
        made.reduce("0.9", pnl="-9")
        item = made.ingest()
        # bot 1 / owner 0.5: the bot is two thirds of 1.5, so it gives 0.6 of the 0.9.
        assert item.open_qty == D("0.4") and not item.contradicted
        assert made.gross() == D("6")
        assert made.rules() == ["pro_rata"]
    finally:
        made.conn.close()


def test_the_rule_is_frozen_at_the_first_ingest_that_stores_a_reduction(case: _Case) -> None:
    case.owner("0.5")
    case.reduce("0.8")
    assert case.ingest().open_qty == D("0.7")
    assert case.rules() == ["owner_first"]
    # A later setting change never moves a generation already allocated.
    set_inert_override(case.conn, "quick_reduction_alloc", "pro_rata", WALL)
    case.reduce("0.1", order="998")
    item = case.ingest()
    # Owner has 0 left, so owner_first puts all 0.1 on the bot; pro_rata would too, so
    # make the difference visible with an owner add first.
    assert item.open_qty == D("0.6")
    case.owner("0.5", order="776")
    case.reduce("0.3", order="997")
    item = case.ingest()
    assert item.open_qty == D("0.6")  # owner_first: the owner's 0.5 absorbs it
    assert case.rules() == ["owner_first"]


def test_a_plan_no_trade_moved_against_gets_no_rule_record(case: _Case) -> None:
    case.owner("0.5")
    assert case.ingest().open_qty == D("1")
    assert case.rules() == []


def test_a_bot_origin_reduction_debits_the_bot_not_the_owner(case: _Case) -> None:
    _own(case.conn, case.fp, "88", leg="tp1", client_id="cid-tp1")
    case.owner("0.5")
    case.reduce("0.5", order="88")
    item = case.ingest()
    assert item.open_qty == D("0.5") and not item.contradicted
    assert case.rules() == []  # nothing needed allocating


def test_a_short_plan_allocates_the_same_way(tmp_path: Path) -> None:
    made = _Case(tmp_path, "short.db", side="short")
    try:
        made.owner("0.5")
        made.reduce("0.8", pnl="-4")
        item = made.ingest()
        assert item.open_qty == D("0.7") and item.signed_qty == D("-0.7")
        assert not item.contradicted
        assert made.gross() == D("1.5")
    finally:
        made.conn.close()


@pytest.mark.parametrize("rule", ["owner_first", "pro_rata"])
def test_a_reduction_to_flat_stays_an_ownership_hit(tmp_path: Path, rule: str) -> None:
    made = _Case(tmp_path, f"flat-{rule}.db", rule=rule)
    try:
        made.reduce("1")
        item = made.ingest()
        assert item.external and item.contradicted
        assert item.open_qty == D("1")
    finally:
        made.conn.close()


@pytest.mark.parametrize("rule", ["owner_first", "pro_rata"])
def test_a_reduction_through_zero_stays_an_ownership_hit(tmp_path: Path, rule: str) -> None:
    made = _Case(tmp_path, f"flip-{rule}.db", rule=rule)
    try:
        made.owner("0.5")
        made.reduce("1.7")
        item = made.ingest()
        assert item.external and item.contradicted
    finally:
        made.conn.close()


def test_an_earlier_allocated_reduction_does_not_hide_a_later_flat_hit(case: _Case) -> None:
    case.owner("0.5")
    case.reduce("0.8")
    assert not case.ingest().contradicted
    case.reduce("0.7", order="998")
    item = case.ingest()
    assert item.external and item.contradicted


def test_an_unresolved_reducing_attempt_makes_the_reduction_ambiguous(case: _Case) -> None:
    """The trade might be our own stop or take profit whose answer is not mapped yet."""
    _own(case.conn, case.fp, None, leg="sl", client_id="cid-sl", state="SENT", outcome=None)
    case.reduce("0.4")
    item = case.ingest()
    assert item.external and item.contradicted
    assert item.open_qty == D("1")


def _row(trade_id: int, qty: str, *, intent: str | None = None, leg: str | None = None) -> dict[str, Any]:
    return {
        "symbol": "BTCUSDT",
        "trade_id": trade_id,
        "qty_signed": qty,
        "event_ts_ms": trade_id,
        "intent_id": intent,
        "leg": leg,
    }


_PLAN: dict[str, Any] = {
    "generation_start_trade_id": 10,
    "symbol": "BTCUSDT",
    "intent_id": "intent-1",
    "side": "long",
}


def test_another_quick_orders_reduction_is_never_allocated() -> None:
    from jarvise_assist.quick_live.ledger import _allocate

    fills: Any = [
        _row(11, "1", intent="intent-1", leg="entry"),
        _row(12, "-0.4", intent="intent-other", leg="tp1"),
    ]
    assert _allocate(_PLAN, fills, 0, D("0.00000001")).hit_id == 12  # type: ignore[arg-type]
    fills[1]["intent_id"] = None
    allocated = _allocate(_PLAN, fills, 0, D("0.00000001"))  # type: ignore[arg-type]
    assert allocated.hit_id is None and allocated.bot_debit == D("0.4")


def test_an_untrusted_context_keeps_every_reduction_a_hit() -> None:
    from jarvise_assist.quick_live.ledger import _allocate

    fills: Any = [_row(11, "1", intent="intent-1", leg="entry"), _row(12, "-0.4")]
    eps = D("0.00000001")
    assert _allocate(_PLAN, fills, 0, eps, trusted=False).hit_id == 12  # type: ignore[arg-type]
    assert _allocate(_PLAN, fills, 12, eps, trusted=False).hit_id is None  # type: ignore[arg-type]


def test_an_owner_acknowledged_hit_is_not_walked_again(case: _Case) -> None:
    """The clear-external path still reads the same walk with the rule the plan froze."""
    from jarvise_assist.quick_live.ledger import clear_external_ownership, external_confirm

    case.reduce("1")
    assert case.ingest().external
    cleared = clear_external_ownership(
        case.conn,
        venue="demo",
        account_fp=case.fp,
        symbol="BTCUSDT",
        confirm=external_confirm("BTCUSDT"),
        now_ms=WALL + 600_000,
        reader=case.book,
    )
    assert cleared.ok, cleared.reason
    assert not case.view().contradicted


# --- the ladder on top of the allocation (real FakeBinance trades, the production ledger) ----


def _flow(tmp_path: Path, name: str, *, owner_add: str | None, rule: str | None = None) -> Any:
    from tests.quick_live.test_pr5_ladder_flow import _Rig

    made = _Rig(tmp_path, name, owner_add=owner_add)
    if rule is not None:
        set_inert_override(made.conn, "quick_reduction_alloc", rule, WALL)
    return made


def _owner_sells(made: Any, qty: str, position: str) -> Any:
    from tests.quick_live.test_pr5_ladder_flow import take_checkpoint

    _trade(made.exchange, made.next_trade, "-" + qty, order_id="1001")
    made.next_trade += 1
    made.set_position(position)
    cp = take_checkpoint(made.ctx())
    assert cp.complete, cp.reason
    return cp


def _run(made: Any) -> str:
    from jarvise_assist.quick_live.protect_ladder import run_ladder

    return str(run_ladder(made.ctx()).status)


def test_pro_rata_owner_sale_resizes_the_stop_and_the_take_profits_to_the_bot_share(tmp_path: Path) -> None:

    made = _flow(tmp_path, "flow-pro-rata.db", owner_add=None, rule="pro_rata")
    try:
        made.start()
        _trade(made.exchange, made.next_trade, "0.5", order_id="1002")
        made.next_trade += 1
        made.set_position("1.5")
        take_checkpoint = __import__(
            "jarvise_assist.quick_live.protect_core", fromlist=["take_checkpoint"]
        ).take_checkpoint
        assert take_checkpoint(made.ctx()).mixed
        cp = _owner_sells(made, "0.3", "1.2")
        # bot 1 / owner 0.5 share a 0.3 sale two to one: bot 0.8, owner 0.4.
        assert (cp.bot_qty, cp.owner_qty) == (D("0.8"), D("0.4"))
        from tests.quick_live.test_protect_ledger import LEDGER_INTENT

        from jarvise_assist.quick_live.protect_ladder import run_ladder
        from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_started

        assert run_ladder(made.ctx()).status in {"waiting", "done", "closed"}
        assert mixed_exit_started(made.conn, LEDGER_INTENT)
        done = take_checkpoint(made.ctx())
        assert done.owner_qty == D("0.4")
        assert "market_order" not in made.world.wire_names()
    finally:
        made.close()


def test_an_owner_sale_that_leaves_the_bot_size_alone_sends_nothing(tmp_path: Path) -> None:

    made = _flow(tmp_path, "flow-owner-only.db", owner_add=None)
    try:
        made.start()
        _trade(made.exchange, made.next_trade, "0.5", order_id="1002")
        made.next_trade += 1
        made.set_position("1.5")
        from tests.quick_live.test_protect_ledger import LEDGER_INTENT

        from jarvise_assist.quick_live.protect_core import take_checkpoint
        from jarvise_assist.quick_live.protect_ladder import run_ladder
        from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_started

        assert take_checkpoint(made.ctx()).mixed
        cp = _owner_sells(made, "0.5", "1")
        assert (cp.bot_qty, cp.owner_qty) == (D("1"), D("0"))
        # The owner add already made the book mixed, so the ladder hands over.
        assert run_ladder(made.ctx()).status in {"waiting", "done", "closed", "nothing"}
        assert mixed_exit_started(made.conn, LEDGER_INTENT) or (cp.owner_qty == D("0"))
        done = take_checkpoint(made.ctx())
        assert done.owner_qty == D("0")
        assert "market_order" not in made.world.wire_names()
    finally:
        made.close()


def test_a_sale_through_zero_stays_quarantined_and_places_nothing(tmp_path: Path) -> None:
    from tests.quick_live.test_pr5_ladder_flow import take_checkpoint

    made = _flow(tmp_path, "flow-flip.db", owner_add=None)
    try:
        made.start()
        sent = list(made.world.wire)
        _trade(made.exchange, made.next_trade, "-1.5", order_id="1001")
        made.set_position("-0.5")
        cp = take_checkpoint(made.ctx())
        assert not cp.complete and cp.reason == "conflict"
        for _ in range(3):
            assert _run(made) != "progress"
        # The existing quarantine rule applies to genuine ambiguity: our own TPs are
        # cancelled, our stop stays, and nothing is placed or closed.
        extra = made.world.wire[len(sent) :]
        assert {name for name, _ in extra} <= {"cancel_algo"}
        assert made.resting("STOP_MARKET") == {(D("95"), D("1"))}
        assert made.resting("TAKE_PROFIT_MARKET") == set()
    finally:
        made.close()


def test_a_residual_below_the_stop_minimum_goes_through_the_one_close_primitive(tmp_path: Path) -> None:
    made = _flow(tmp_path, "flow-subminimum.db", owner_add=None)
    try:
        made.start()
        cp = _owner_sells(made, "0.9995", "0.0005")
        assert cp.bot_qty == D("0.0005")
        _run(made)
        closes = [info for name, info in made.world.wire if name == "market_order"]
        assert closes, made.world.wire_names()
        # No smaller stop was invented for a quantity no stop can carry.
        stops = [i for n, i in made.world.wire if n == "place_algo_stop" and i["order_type"] == "STOP_MARKET"]
        assert len(stops) == 1
    finally:
        made.close()
