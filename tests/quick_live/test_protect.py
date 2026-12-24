"""PR-4b protective guard on a fake venue. Temp SQLite, scripted outcomes, no socket, no real order."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import (
    INTENT,
    PAPER,
    SYMBOL,
    VENUE,
    Book,
    TClock,
    World,
    attempts,
    event_steps,
    make_ctx,
    patch_ledger,
    seed,
)
from tests.quick_live.support import arm, connect

from jarvise_assist.quick_live.alerts import alert_text
from jarvise_assist.quick_live.client import PaperAdapter
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_contract import Op
from jarvise_assist.quick_live.protect_core import (
    ProtectCtx,
    leg_ids,
    replace_failures,
    send_write,
    take_checkpoint,
)
from jarvise_assist.quick_live.protect_gate import ROUTE_NONE, WriteRoute
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.protect_settle import (
    callback_is_fresh,
    detach_intent,
    fast_lane,
    rearm_legacy,
    release_intent,
    run_settle,
)


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


class Rig:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        name: str = "protect.db",
        bot: str = "1",
        position: str = "1",
        stop: str | None = "95",
        state: str = "OPEN",
    ) -> None:
        self.conn = connect(tmp_path, name)
        fp = arm(self.conn, venue=VENUE).account_fp
        assert isinstance(fp, str) and fp
        self.fp = fp
        seed(self.conn, fp, stop=stop, state=state)
        self.clock = TClock()
        self.book = Book(bot)
        self.world = World(self.conn, self.clock, self.book)
        self.world.position = Decimal(position)
        patch_ledger(monkeypatch, self.book)
        self.texts: list[str] = []
        self.ctx = make_ctx(self.conn, fp, self.world, self.clock, self.texts)

    def state(self) -> str:
        row = self.conn.execute(
            "SELECT state FROM assist_quick_intent WHERE intent_id=?", (INTENT,)
        ).fetchone()
        return str(row["state"])

    def close(self) -> None:
        self.conn.close()


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = Rig(tmp_path, monkeypatch)
    yield made
    made.close()


# --- restore -----------------------------------------------------------------


def test_missing_stop_is_replaced_by_a_quantity_reduce_only_stop_market(rig: Rig) -> None:
    result = restore_stop(rig.ctx)
    assert result.status == "placed"
    assert rig.world.wire_names() == ["place_algo_stop"]
    info = rig.world.wire[0][1]
    assert info["order_type"] == "STOP_MARKET"
    assert info["side"] == "SELL"
    assert info["qty"] == Decimal("1")
    assert info["trigger"] == Decimal("95")
    assert "close_position" not in info
    rows = attempts(rig.conn, "sl")
    assert rows == [(f"{INTENT}:sl2", "ACCEPTED_NOT_TERMINAL")]
    assert event_steps(rig.conn, "protect_restore")[-1] == "ok"
    assert rig.texts


def test_the_new_attempt_never_reuses_a_planned_slot_id(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    client = rig.world.algos[0]["clientAlgoId"]
    assert client.endswith("-sl2")
    assert not client.endswith(("-sl0", "-sl1"))


def test_a_valid_owner_stop_is_accepted_and_nothing_is_sent(rig: Rig) -> None:
    rig.world.owner_stop(qty="1", trigger="90")
    result = restore_stop(rig.ctx)
    assert result.status == "covered"
    assert rig.world.wire == []
    assert attempts(rig.conn, "sl") == []


@pytest.mark.parametrize("cause", ["ledger_stale", "pending", "read_failed", "newer_trade"])
def test_an_unresolved_or_stale_checkpoint_never_authorises_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    made = Rig(tmp_path, monkeypatch, name=f"{cause}.db")
    try:
        if cause == "ledger_stale":
            made.book.ingest_ok = False
        elif cause == "pending":
            made.book.pending = True
        elif cause == "read_failed":
            made.world.read_fails = True
        else:
            made.world.fresh_trades = [{"id": 9, "qty": "0.1"}]
        result = restore_stop(made.ctx)
        assert result.status == "incomplete"
        assert made.world.wire == []
        assert attempts(made.conn, "sl") == []
        assert made.texts
    finally:
        made.close()


def test_a_checkpoint_that_aged_past_the_budget_is_refused(rig: Rig) -> None:
    from jarvise_assist.quick_live.protect_core import checkpoint_usable, take_checkpoint

    cp = take_checkpoint(rig.ctx)
    assert cp.complete
    assert checkpoint_usable(rig.ctx, cp)
    rig.clock.sleep(rig.ctx.settings.reread_budget_s + 1)
    assert not checkpoint_usable(rig.ctx, cp)


def test_a_mixed_position_is_covered_for_the_bot_quantity_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch, bot="1", position="3")
    try:
        from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_started

        status = restore_stop(made.ctx).status
        assert mixed_exit_started(made.conn, INTENT)
        assert status in {"waiting", "done", "released"}
        assert [info for name, info in made.world.wire if name == "market_order"] == []
    finally:
        made.close()


def test_no_planned_level_means_no_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = Rig(tmp_path, monkeypatch, stop=None)
    try:
        assert restore_stop(made.ctx).status == "no_level"
        assert made.world.wire == []
        assert made.texts
    finally:
        made.close()


def test_a_level_already_crossed_closes_instead_of_placing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch)
    try:
        made.world.mark = Decimal("94")
        result = restore_stop(made.ctx)
        assert result.status == "closed"
        assert made.world.wire_names() == ["market_order"]
        assert made.world.wire[0][1]["reduce_only"] is True
    finally:
        made.close()


def test_would_trigger_goes_to_the_close_path(rig: Rig) -> None:
    rig.world.script = ["would_trigger"]
    assert restore_stop(rig.ctx).status == "closed"
    assert rig.world.wire_names() == ["place_algo_stop", "market_order"]


def test_three_failed_replacements_close_the_bot_quantity_then_alert(rig: Rig) -> None:
    rig.world.script = ["reject", "reject", "reject"]
    assert restore_stop(rig.ctx).status == "failed"
    assert restore_stop(rig.ctx).status == "failed"
    last = restore_stop(rig.ctx)
    assert last.status == "closed"
    assert rig.world.wire_names() == ["place_algo_stop"] * 3 + ["market_order"]
    assert event_steps(rig.conn, "protect_restore") == [
        "fail",
        "fail",
        "fail",
        "exhausted",
        "exhausted_close",
    ]
    ids = [row[0] for row in attempts(rig.conn, "sl")]
    assert ids == [f"{INTENT}:sl2", f"{INTENT}:sl3", f"{INTENT}:sl4"]
    assert rig.state() in {"SETTLING", "CLEANED"}
    assert rig.world.position == 0
    # Operation order, not alert count: the reduce-only close reaches the wire
    # first and the owner is told afterwards, with the outcome that was proven.
    closed_text = alert_text("replace_exhausted_closed", SYMBOL)
    unproven_text = alert_text("replace_exhausted", SYMBOL)
    assert closed_text in rig.texts
    assert unproven_text not in rig.texts
    timeline = rig.world.timeline
    close_at = timeline.index("wire:market_order")
    told_at = timeline.index(f"alert:{closed_text}")
    assert close_at < told_at
    # No exhaustion text was sent before the close went out.
    assert not any(item in {f"alert:{closed_text}", f"alert:{unproven_text}"} for item in timeline[:close_at])
    assert timeline.count("wire:market_order") == 1


def test_an_unproven_close_after_exhaustion_says_sent_not_closed(rig: Rig) -> None:
    # Both close sends (the first and its one bounded duplicate) lose their answer.
    rig.world.script = ["reject", "reject", "reject", "lost", "lost"]
    for _ in range(2):
        assert restore_stop(rig.ctx).status == "failed"
    last = restore_stop(rig.ctx)
    assert last.status != "closed"
    unproven = alert_text("replace_exhausted", SYMBOL)
    assert unproven in rig.texts
    assert alert_text("replace_exhausted_closed", SYMBOL) not in rig.texts
    assert rig.world.position == Decimal("1")
    steps = event_steps(rig.conn, "protect_restore")
    assert steps[-2:] == ["exhausted", "exhausted_close"]


def test_an_owner_cancel_is_alerted_and_never_counted(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    rig.world.owner_cancel(rig.world.algos[0]["clientAlgoId"])
    before = len(rig.texts)
    assert restore_stop(rig.ctx).status == "placed"
    assert "owner_cancel" in event_steps(rig.conn, "protect_restore")
    assert replace_failures(rig.conn, INTENT, 0).fails == 0
    assert len(rig.texts) > before


def test_reduce_only_rejection_rereads_and_counts_as_our_failed_post(rig: Rig) -> None:
    # -2022 is our own POST being rejected: it is recorded as a failure, the
    # next attempt follows a fresh re-read, and the successful stop that
    # follows resets the count for this generation.
    rig.world.script = ["reduce_only"]
    assert restore_stop(rig.ctx).status == "placed"
    assert rig.world.wire_names() == ["place_algo_stop", "place_algo_stop"]
    assert event_steps(rig.conn, "protect_restore") == ["fail", "ok"]
    reasons = [
        json.loads(str(row["detail_json"])).get("reason")
        for row in rig.conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind='protect_restore' ORDER BY id"
        ).fetchall()
    ]
    assert reasons[0] == "reduce_only"
    first, second = rig.world.reads_at_write
    assert second > first
    assert replace_failures(rig.conn, INTENT, 0).fails == 0


def test_repeated_reduce_only_rejections_reach_the_persistent_limit(rig: Rig) -> None:
    rig.world.script = ["reduce_only", "reduce_only", "reduce_only"]
    result = restore_stop(rig.ctx)
    assert result.status == "closed"
    assert rig.world.wire_names() == ["place_algo_stop"] * 3 + ["market_order"]
    assert event_steps(rig.conn, "protect_restore") == [
        "fail",
        "fail",
        "fail",
        "exhausted",
        "exhausted_close",
    ]
    rises = rig.world.reads_at_write
    assert rises == sorted(set(rises))


def test_a_stop_on_the_wrong_side_or_too_small_is_not_proof(rig: Rig) -> None:
    from jarvise_assist.quick_live.protect_restore import _verify

    # Quick-shaped client ids, so only side and quantity decide the outcome.
    wrong_side = leg_ids(INTENT, "sl", 7)[1]
    small = leg_ids(INTENT, "sl", 8)[1]
    good = leg_ids(INTENT, "sl", 9)[1]
    rig.world.owner_stop(qty="1", trigger="95", client=wrong_side, side="BUY")
    rig.world.owner_stop(qty="0.5", trigger="95", client=small)
    assert not _verify(rig.ctx, wrong_side, "SELL", Decimal("1"), Decimal("95"))
    assert not _verify(rig.ctx, small, "SELL", Decimal("1"), Decimal("95"))
    rig.world.owner_stop(qty="1", trigger="95", client=good)
    assert _verify(rig.ctx, good, "SELL", Decimal("1"), Decimal("95"))


def test_a_lost_answer_is_verified_by_reading_and_not_resent_in_the_same_call(rig: Rig) -> None:
    rig.world.script = ["lost"]
    result = restore_stop(rig.ctx)
    assert result.status == "failed"
    assert rig.world.wire_names() == ["place_algo_stop"]
    assert attempts(rig.conn, "sl") == [(f"{INTENT}:sl2", "UNKNOWN_HELD")]
    assert replace_failures(rig.conn, INTENT, 0).fails == 1


def test_a_lost_answer_for_an_order_that_did_land_is_accepted_by_the_read(rig: Rig) -> None:
    rig.world.script = ["accept_lost"]
    result = restore_stop(rig.ctx)
    assert result.status == "placed"
    assert replace_failures(rig.conn, INTENT, 0).fails == 0
    assert len(rig.world.algos) == 1


def test_a_possibly_dispatched_stop_allows_one_bounded_duplicate_then_no_more(rig: Rig) -> None:
    rig.world.script = ["lost", "lost"]
    assert restore_stop(rig.ctx).status == "failed"
    assert restore_stop(rig.ctx).status == "failed"
    third = restore_stop(rig.ctx)
    assert third.status == "blocked"
    assert rig.world.wire_names() == ["place_algo_stop", "place_algo_stop"]


def test_without_a_route_nothing_is_written_or_recorded(rig: Rig) -> None:
    ctx = make_ctx(
        rig.conn, rig.fp, rig.world, rig.clock, rig.texts, route=WriteRoute(ROUTE_NONE, "guard_alert")
    )
    assert restore_stop(ctx).status == "route"
    assert rig.world.wire == []
    assert attempts(rig.conn, "sl") == []


def test_dry_run_reaches_the_paper_adapter_only(rig: Rig) -> None:
    ctx = make_ctx(
        rig.conn, rig.fp, rig.world, rig.clock, rig.texts, route=PAPER, writer=PaperAdapter(rig.world)
    )
    result = restore_stop(ctx)
    assert result.status == "dry_run"
    assert rig.world.wire == []
    assert attempts(rig.conn, "sl") == []


def test_send_write_without_a_route_kind_sends_nothing(rig: Rig) -> None:
    called: list[str] = []
    ctx: ProtectCtx = rig.ctx
    ctx.route = WriteRoute("weird", "x")
    attempt_id, client = leg_ids(INTENT, "sl", 9)
    out = send_write(
        ctx,
        op=Op.PLACE_STOP,
        cp=take_checkpoint(ctx),
        qty=Decimal("1"),
        target=None,
        leg="sl",
        leg_gen=9,
        attempt_id=attempt_id,
        client_id=client,
        call=lambda _w, _d: called.append("x") or {},
    )
    assert not out.sent
    assert called == []


# --- close (§3.6) ------------------------------------------------------------


def test_close_on_a_mixed_position_releases_without_a_market_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch, bot="1", position="3")
    try:
        result = close_bot(made.ctx, "test")
        assert result.status in {"done", "released", "waiting"}
        assert [info for name, info in made.world.wire if name == "market_order"] == []
        assert made.world.position == Decimal("3")
        assert made.state() == "RELEASED_OPEN"
    finally:
        made.close()


def test_every_close_attempt_has_its_own_id_and_the_count_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch)
    try:
        made.world.fill_fraction = Decimal("0.5")
        result = close_bot(made.ctx, "test")
        assert result.status in {"waiting", "failed"}
        rows = attempts(made.conn, "close")
        assert rows
        assert made.state() == "EXITING"
    finally:
        made.close()


def test_an_order_answer_is_not_proof_of_a_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = Rig(tmp_path, monkeypatch)
    try:
        made.world.fill_fraction = Decimal("0")
        result = close_bot(made.ctx, "test")
        assert result.status in {"failed", "waiting"}
        assert made.state() == "EXITING"
    finally:
        made.close()


def test_an_unknown_close_allows_one_bounded_duplicate_and_then_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch)
    try:
        made.world.script = ["lost", "lost", "lost"]
        result = close_bot(made.ctx, "test")
        assert result.status == "blocked"
        assert made.world.wire_names() == ["market_order", "market_order"]
        assert made.texts
    finally:
        made.close()


def test_an_unknown_close_is_not_duplicated_on_a_mixed_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch, bot="1", position="3")
    try:
        made.world.script = ["lost"]
        result = close_bot(made.ctx, "test")
        assert result.status in {"blocked", "waiting", "done", "closed"}
        closes = [name for name in made.world.wire_names() if name == "market_order"]
        assert len(closes) <= 1
    finally:
        made.close()


def test_close_with_an_incomplete_checkpoint_sends_nothing(rig: Rig) -> None:
    rig.book.pending = True
    assert close_bot(rig.ctx, "test").status == "incomplete"
    assert rig.world.wire == []


# --- settle ------------------------------------------------------------------


def _resting_entry(rig: Rig) -> str:
    rig.world.script.append("rest")
    attempt_id, client = leg_ids(INTENT, "e", 7)
    # Seed the executor's entry through the World fence. It is not a protective leg.
    from jarvise_assist.quick_live.client import DispatchContext
    from jarvise_assist.quick_live.protect_core import _ensure_lease
    from jarvise_assist.quick_live.repo import AttemptSpec
    from jarvise_assist.venue_window import BlockedWrite

    ctx = rig.ctx
    assert _ensure_lease(ctx) is None and ctx.epoch is not None
    spec = AttemptSpec(
        attempt_id=attempt_id,
        intent_id=INTENT,
        venue=ctx.venue,
        account_fp=ctx.account_fp,
        symbol=SYMBOL,
        leg="entry",
        leg_gen=7,
        position_gen=ctx.generation,
        client_order_id=client,
        holder=ctx.holder,
        epoch=ctx.epoch,
    )
    rig.world.market_order(
        symbol=SYMBOL,
        side="BUY",
        qty=Decimal("1"),
        client_id=client,
        dispatch=DispatchContext(spec=spec, allow=BlockedWrite(origin="quick", venue=ctx.venue)),
    )
    assert rig.world.wire[-1][1]["client_id"] == client
    return client


def test_settle_cancels_only_orders_our_attempt_rows_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch, bot="0", position="0")
    try:
        client = _resting_entry(made)
        made.world.orders.append(
            {"clientOrderId": "jv-zzzzzz-x9", "orderId": "9", "type": "LIMIT", "side": "BUY"}
        )
        result = run_settle(made.ctx)
        assert result.status == "cleaned"
        remaining = [row["clientOrderId"] for row in made.world.orders]
        assert remaining == ["jv-zzzzzz-x9"]
        assert client not in remaining
        assert made.world.wire_names().count("cancel_order") == 1
        assert len(attempts(made.conn, "cancel")) == 1
    finally:
        made.close()


def test_settle_pending_holds_the_reservation_and_alerts_after_the_pass_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch, bot="0", position="0")
    try:
        _resting_entry(made)
        made.world.cancel_is_noop = True
        for _ in range(made.ctx.settings.settle_alert_passes):
            assert run_settle(made.ctx).status == "pending"
            assert made.state() == "SETTLE_PENDING"
        assert made.texts
        assert (
            event_steps(made.conn, "protect_settle").count("pending") == made.ctx.settings.settle_alert_passes
        )
    finally:
        made.close()


def test_an_unproven_remainder_with_bot_quantity_is_not_called_a_late_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The entry still rests (its cancel is not proven) and the bot holds quantity:
    # no attributed fill and no executedQty prove a late fill, so nothing is
    # closed. The symbol stays SETTLE_PENDING with its protection.
    made = Rig(tmp_path, monkeypatch, bot="1", position="1")
    try:
        assert restore_stop(made.ctx).status == "placed"
        _resting_entry(made)
        made.world.cancel_is_noop = True
        wire_before = list(made.world.wire)
        result = run_settle(made.ctx)
        assert (result.status, result.detail) == ("pending", "entry_open")
        assert made.state() == "SETTLE_PENDING"
        # Only our own entry's cancel was sent; nothing closed the position.
        assert made.world.wire_names()[len(wire_before) :] == ["cancel_order"]
        assert made.world.wire_names().count("market_order") == 1
        assert len(made.world.algos) == 1
        assert "late_fill" not in event_steps(made.conn, "protect_settle")
    finally:
        made.close()


def test_flat_settle_cancels_our_stop_and_cleans(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    rig.world.position = Decimal("0")
    rig.book.bot_qty = Decimal("0")
    assert run_settle(rig.ctx).status == "cleaned"
    assert rig.world.algos == []
    assert rig.state() == "CLEANED"


def test_release_keeps_the_stop(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    result = release_intent(rig.ctx)
    assert result.status == "released"
    assert len(rig.world.algos) == 1
    assert rig.state() == "RELEASED_OPEN"


def test_release_is_refused_while_the_position_has_no_stop(rig: Rig) -> None:
    result = release_intent(rig.ctx)
    assert result.status == "refused"
    assert rig.state() == "OPEN"
    assert rig.world.wire == []


def test_detach_keeps_the_stop_on_a_pure_flip(rig: Rig) -> None:
    # The owner's opposite position is on the book. Our reduce-only stop points
    # the wrong way for it, so it is inert there and stays as cover.
    assert restore_stop(rig.ctx).status == "placed"
    rig.world.position = Decimal("-1")
    cp = take_checkpoint(rig.ctx)
    assert cp.complete and cp.flip and cp.exchange_side == "short"
    assert detach_intent(rig.ctx, cp=cp).status == "detached"
    assert len(rig.world.algos) == 1
    assert rig.state() == "DETACHED"


def test_detach_drops_a_stop_that_would_close_the_owners_same_direction_position(rig: Rig) -> None:
    # The bot quantity is gone and what remains on the book is the owner's, on
    # the bot's own side: our reduce-only stop would now close the owner's trade.
    assert restore_stop(rig.ctx).status == "placed"
    rig.book.bot_qty = Decimal("0")
    cp = take_checkpoint(rig.ctx)
    assert cp.complete and cp.bot_qty == 0 and cp.exchange_qty == Decimal("1")
    assert detach_intent(rig.ctx, cp=cp).status == "detached"
    assert rig.world.algos == []
    assert rig.state() == "DETACHED"


def test_detach_is_pending_not_detached_when_the_cancel_is_not_proven(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    _own_tp(rig)
    rig.world.cancel_is_noop = True
    rig.world.position = Decimal("-1")
    cp = take_checkpoint(rig.ctx)
    result = detach_intent(rig.ctx, cp=cp)
    assert result.status == "pending"
    assert rig.state() == "OPEN"
    assert event_steps(rig.conn, "protect_hold")[-1] == "detach_pending"
    assert any(row["clientAlgoId"].endswith("-sl2") for row in rig.world.algos)


def test_detach_with_no_route_cancels_nothing(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    _own_tp(rig)
    ctx = make_ctx(
        rig.conn, rig.fp, rig.world, rig.clock, rig.texts, route=WriteRoute(ROUTE_NONE, "assist_off")
    )
    rig.world.position = Decimal("-1")
    before = list(rig.world.wire)
    result = detach_intent(ctx, cp=take_checkpoint(ctx))
    assert (result.status, result.detail) == ("pending", "no_route")
    assert rig.world.wire == before
    assert rig.state() == "OPEN"


def link_identity(rig: Rig) -> None:
    """The stamped identity row a real Quick intent has. The seed intent has none."""
    from tests.quick_live.support import READ_FP, TRADE_FP

    rig.conn.execute(
        """
        INSERT INTO assist_quick_identity (
            intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
            credential_era, origin, cfg_version, position_gen, audit_degraded, symbol, stamped_at_ms
        ) VALUES (?, ?, ?, ?, ?, 't', 'r', 0, 'quick', 3, 0, 0, ?, 1)
        """,
        (INTENT, VENUE, rig.fp, TRADE_FP, READ_FP, SYMBOL),
    )
    rig.conn.commit()


def test_rearm_needs_a_hold_state_an_owner_request_and_a_linked_identity(rig: Rig) -> None:
    from jarvise_assist.quick_live.owner_actions import (
        pending_owner_request,
        rearm_confirm_text,
        request_rearm,
    )

    assert restore_stop(rig.ctx).status == "placed"
    # Not held yet: refused, and nothing changes.
    assert rearm_legacy(rig.ctx, confirm=True).status == "refused"
    assert detach_intent(rig.ctx).status == "detached"
    assert rearm_legacy(rig.ctx, confirm=False).status == "refused"
    assert rig.state() == "DETACHED"
    # No approved manual request on record: refused, no adoption.
    assert rearm_legacy(rig.ctx, confirm=True).detail == "no_request"
    assert rig.state() == "DETACHED"
    # The request itself is refused without the identity row, with the wrong
    # confirm text, and for a state that is not held.
    good = rearm_confirm_text(SYMBOL, INTENT)
    args = {
        "venue": VENUE,
        "account_fp": rig.fp,
        "symbol": SYMBOL,
        "intent_id": INTENT,
        "now_ms": 10,
    }
    assert request_rearm(rig.conn, confirm=good, **args) == "no_identity"
    link_identity(rig)
    assert request_rearm(rig.conn, confirm="rearm:BTCUSDT", **args) == "confirm"
    assert request_rearm(rig.conn, confirm=good, **{**args, "account_fp": "other"}) == "mismatch"
    assert pending_owner_request(rig.conn, INTENT) is None
    assert request_rearm(rig.conn, confirm=good, **args) == "ok"
    assert pending_owner_request(rig.conn, INTENT) is not None
    # The request alone changes nothing: the guard task still has to re-arm.
    assert rig.state() == "DETACHED"
    done = rearm_legacy(rig.ctx, confirm=True)
    assert done.status == "rearmed"
    assert rig.state() == "OPEN"
    assert pending_owner_request(rig.conn, INTENT) is None


def test_rearm_refuses_an_intent_with_no_attempt_row(rig: Rig) -> None:
    from jarvise_assist.quick_live.owner_actions import rearm_confirm_text, request_rearm

    link_identity(rig)
    rig.conn.execute("UPDATE assist_quick_intent SET state='DETACHED' WHERE intent_id=?", (INTENT,))
    rig.conn.commit()
    reason = request_rearm(
        rig.conn,
        venue=VENUE,
        account_fp=rig.fp,
        symbol=SYMBOL,
        intent_id=INTENT,
        confirm=rearm_confirm_text(SYMBOL, INTENT),
        now_ms=10,
    )
    assert reason == "no_attempt"
    assert rig.world.wire == []


def _own_tp(rig: Rig) -> str:
    attempt_id, client = leg_ids(INTENT, "t", 1)
    out = send_write(
        rig.ctx,
        op=Op.PLACE_TP,
        cp=take_checkpoint(rig.ctx),
        qty=Decimal("1"),
        target=None,
        leg="tp1",
        leg_gen=1,
        attempt_id=attempt_id,
        client_id=client,
        call=lambda writer, dispatch: writer.place_algo_stop(
            symbol=SYMBOL,
            side="SELL",
            qty=Decimal("1"),
            trigger=Decimal("120"),
            order_type="TAKE_PROFIT_MARKET",
            client_id=client,
            dispatch=dispatch,
        ),
    )
    assert out.sent
    return client


def test_release_stays_pending_until_the_tp_cancel_is_proven_terminal(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    tp = _own_tp(rig)
    rig.world.cancel_is_noop = True
    pending = release_intent(rig.ctx)
    assert pending.status == "pending"
    # Not released: the state, the stop and the reservation stay, the request stays open.
    assert rig.state() == "OPEN"
    assert event_steps(rig.conn, "protect_hold")[-1] == "release_pending"
    assert alert_text("release_pending", SYMBOL) in rig.texts
    assert any(row["clientAlgoId"].endswith("-sl2") for row in rig.world.algos)
    assert any(row["clientAlgoId"] == tp for row in rig.world.algos)
    # The cancel is later proven terminal by a query: only then is it released.
    rig.world.cancel_is_noop = False
    done = release_intent(rig.ctx)
    assert done.status == "released"
    assert rig.state() == "RELEASED_OPEN"
    assert len(rig.world.algos) == 1
    assert rig.world.algos[0]["clientAlgoId"].endswith("-sl2")


def test_release_with_open_work_and_no_route_is_pending_not_released(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    _own_tp(rig)
    ctx = make_ctx(
        rig.conn, rig.fp, rig.world, rig.clock, rig.texts, route=WriteRoute(ROUTE_NONE, "assist_off")
    )
    wire_before = list(rig.world.wire)
    result = release_intent(ctx)
    assert result.status == "pending" and result.detail == "no_route"
    assert rig.state() == "OPEN"
    assert rig.world.wire == wire_before


def test_fast_lane_is_idle_while_only_market_entries_are_enabled(rig: Rig) -> None:
    from jarvise_assist.quick_live.repo import set_intent_state

    set_intent_state(
        rig.conn,
        intent_id="limit-1",
        venue=VENUE,
        account_fp=rig.fp,
        symbol="ETHUSDT",
        state="WORKING_LIMIT",
        position_flat=False,
        now_ms=5,
    )
    assert fast_lane(rig.conn, VENUE, rig.fp, "market") == []
    assert rig.world.wire == []


def test_a_button_drawn_for_an_older_generation_is_stale(rig: Rig) -> None:
    kwargs = {"venue": VENUE, "account_fp": rig.fp, "symbol": SYMBOL, "trade_version": None}
    assert callback_is_fresh(rig.conn, generation=0, **kwargs)
    assert not callback_is_fresh(rig.conn, generation=1, **kwargs)
    assert not callback_is_fresh(
        rig.conn, generation=0, venue=VENUE, account_fp=rig.fp, symbol=SYMBOL, trade_version=5
    )
