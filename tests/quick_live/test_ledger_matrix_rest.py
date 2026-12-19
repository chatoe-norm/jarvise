"""Matrix rows 20-79 and properties P1-P3. Fake reads only.

Row 48 stays in the ``test_ledger_matrix`` module docstring. It is PR-4a.
"""

from __future__ import annotations

import ast
import inspect
import random
import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.support import attempt
from tests.quick_live.test_ledger import MONO, SERVER, VENUE, WALL, ExchangeBook, _Pos, use_day_cap
from tests.quick_live.test_ledger_matrix import (
    _ENTRY,
    _EXIT,
    PROPERTY_ITERS,
    PROPERTY_SEED,
    _account_cap,
    _admit,
    _deal,
    _fill_intent,
    _funding,
    _ingest,
    _one,
    _own,
    _plans,
    _plant,
    _repair,
    _trade,
    _view,
)

from jarvise_assist.quick_live import ledger as ledger_mod
from jarvise_assist.quick_live import repo as repo_mod
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.ledger import (
    admit_quick_entry,
    build_ledger_settings,
    project,
    rate_refresh_after_ms,
)
from jarvise_assist.quick_live.repo import (
    append_event_in_tx,
    attach_ref_in_tx,
    ingest_outcome,
    record_attempt,
    set_inert_override,
    set_intent_state,
)
from jarvise_ingest.db import transaction


def _account(tmp_path: Path, name: str = "quick.db"):
    from tests.quick_live.test_ledger import _account as account

    return account(tmp_path, name)


def _dispatch(
    conn: sqlite3.Connection,
    fp: str,
    *,
    attempt_id: str = "sent-1",
    client_id: str = "cid-sent",
    epoch: int = 1,
    symbol: str = "BTCUSDT",
    intent: str = "intent-1",
    leg: str = "entry",
) -> None:
    recorded = record_attempt(
        conn,
        attempt(
            account_fp=fp,
            attempt_id=attempt_id,
            client_order_id=client_id,
            venue=VENUE,
            epoch=epoch,
            symbol=symbol,
            intent_id=intent,
            leg=leg,
        ),
        signed=b"signed:body",
        signed_ts_ms=WALL,
        recv_window_ms=5000,
        now_wall_ms=WALL,
        now_mono_ms=MONO,
    )
    assert recorded.ok, recorded.reason


def _signature(conn: sqlite3.Connection, fp: str) -> tuple[object, ...]:
    view = project(conn, VENUE, fp, None)
    fills = tuple(
        (
            str(row["symbol"]),
            int(row["trade_id"]),
            str(row["order_id"]),
            row["intent_id"],
            row["leg"],
            str(row["qty_signed"]),
        )
        for row in conn.execute(
            """
            SELECT symbol, trade_id, order_id, intent_id, leg, qty_signed
            FROM assist_quick_fill ORDER BY symbol, trade_id
            """
        )
    )
    intents = tuple(
        (
            item.intent_id,
            item.phase,
            str(item.open_qty),
            str(item.exposure),
            item.contradicted,
            item.pending,
            item.slot,
        )
        for item in view.intents
    )
    return (intents, fills, str(view.quick_exposure), str(view.gross_loss_usdt), view.fee_incomplete)


def _flat_round(
    conn: sqlite3.Connection,
    fp: str,
    *,
    symbol: str,
    intent: str,
    holder: str,
    pnl: str,
    order_entry: str,
    order_exit: str,
    u: str = "1",
    cap: str = "10",
) -> ExchangeBook:
    assert _admit(
        conn, ExchangeBook(), fp, symbol=symbol, holder=holder, proposal=_deal(intent, u=u, cap=cap)
    ).ok
    _own(conn, fp, order_entry, symbol=symbol, intent=intent, client_id=f"cid-{symbol}-entry")
    _own(
        conn,
        fp,
        order_exit,
        symbol=symbol,
        intent=intent,
        leg="close",
        client_id=f"cid-{symbol}-close",
    )
    book = ExchangeBook()
    _trade(book, 20, "1", symbol=symbol, order_id=order_entry, pnl=pnl, time_ms=WALL + 100)
    _trade(book, 21, "-1", symbol=symbol, order_id=order_exit, time_ms=WALL + 200)
    book.set_position("0", symbol=symbol)
    assert _ingest(conn, fp, book, symbol).ok
    assert _one(conn, fp, intent).phase == "FLAT"
    return book


def _settle(conn: sqlite3.Connection, fp: str, intent: str, symbol: str) -> None:
    """Mark the flat episode complete so the policy slot is released."""
    with transaction(conn):
        append_event_in_tx(
            conn,
            kind="generation_flat",
            now_ms=WALL,
            venue=VENUE,
            symbol=symbol,
            intent_id=intent,
            detail={"op": "losses_complete"},
        )


def test_repair_then_ingest_then_terminal_open_position_keeps_exposure(tmp_path: Path) -> None:
    """Row 20. Cash from a missed fill does not drop exposure while the position is open."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "1", pnl="-2")
        book.set_position("1")
        assert _repair(conn, fp, book).reason == "repaired"
        item = _one(conn, fp)
        assert item.phase == "OPEN" and item.exposure == Decimal("1")
        assert _ingest(conn, fp, book).ok
        item = _one(conn, fp)
        assert item.exposure == Decimal("1") and item.open_qty == Decimal("1")
        assert _view(conn, fp).gross_loss_usdt == Decimal("2")
    finally:
        conn.close()


def test_scan_and_ingest_same_projection(tmp_path: Path) -> None:
    """Row 21. Ingest and repair of the same facts project the same view."""

    def build(name: str, path: str) -> tuple[object, ...]:
        conn, fp = _account(tmp_path, name)
        try:
            assert _admit(conn, ExchangeBook(), fp).ok
            _own(conn, fp, "55", client_id="cid-entry")
            book = ExchangeBook()
            _trade(book, 9, "1", pnl="-2")
            book.set_position("1")
            if path == "ingest":
                assert _ingest(conn, fp, book).ok
                assert _ingest(conn, fp, book).ok
            else:
                assert _repair(conn, fp, book).ok
            return _signature(conn, fp)
        finally:
            conn.close()

    assert build("scan.db", "ingest") == build("repair.db", "repair")


def test_sent_no_id_blocks_admission_then_repair_resolves_and_attributes(tmp_path: Path) -> None:
    """Row 22. A sent attempt with no id blocks, then repair attributes the fill."""
    conn, fp = _account(tmp_path)
    try:
        admitted = _admit(conn, ExchangeBook(), fp)
        assert admitted.ok and admitted.epoch == 1
        _dispatch(conn, fp, epoch=int(admitted.epoch))
        blocked = _admit(
            conn, ExchangeBook(), fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")
        )
        assert blocked.reason == "unresolved_attempt"
        book = ExchangeBook()
        book.orders_by_client[("BTCUSDT", "cid-sent")] = {"orderId": "77", "status": "FILLED"}
        _trade(book, 9, "1", order_id="77")
        book.set_position("1")
        assert _repair(conn, fp, book).reason == "repaired"
        assert _fill_intent(conn, 9)["intent_id"] == "intent-1"
        assert _one(conn, fp).open_qty == Decimal("1")
        assert _one(conn, fp).exposure == Decimal("1")
        assert _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", cap="10")
        ).ok
    finally:
        conn.close()


def test_main_jv_prefix_order_not_quick(tmp_path: Path) -> None:
    """Row 23. A jv- client id without a ref is Main, and unpriced Main refuses."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.orders = [{"symbol": "ETHUSDT", "orderId": "15", "clientOrderId": "jv-main-9"}]
        assert _admit(conn, book, fp).reason == "main_unpriced"
        assert _plans(conn) == 0
    finally:
        conn.close()
    priced, priced_fp = _account(tmp_path, "priced.db")
    try:
        book = ExchangeBook()
        book.orders = [{"symbol": "ETHUSDT", "orderId": "15", "clientOrderId": "jv-main-9", "risk_u": "1"}]
        assert _admit(priced, book, priced_fp, proposal=_deal(cap="10")).ok
    finally:
        priced.close()


def test_adopt_prefix_attempt_owns_via_ref(tmp_path: Path) -> None:
    """Row 23. An adopt- attempt owns the fill through the ref, and the role is adopted."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(
            conn,
            fp,
            attempt_id="adopt-55",
            client_id="cid-adopt",
            state="TERMINAL",
            outcome="FILLED",
            order_id="55",
        )
        book = ExchangeBook()
        _trade(book, 9, "1")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 9)["intent_id"] == "intent-1"
        role = conn.execute(
            "SELECT role FROM assist_quick_order_ref WHERE exchange_id='55' AND kind='regular'"
        ).fetchone()
        assert role["role"] == "adopted"
    finally:
        conn.close()


def test_priced_fee_stored_on_fill_not_reblocked(tmp_path: Path) -> None:
    """Row 25. A priced BNB fee is a loss once, and the next admit is not fee-blocked."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "1", commission="1", asset="BNB", asset_price="2")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        view = _view(conn, fp)
        assert view.fee_incomplete is False
        assert view.gross_loss_usdt == Decimal("2")
        assert _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", cap="10")
        ).ok
    finally:
        conn.close()


def test_age_spans_all_reads(tmp_path: Path) -> None:
    """Row 26. The two server-time samples bracket the position read. updateTime is not age."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.set_position("0", update_ms=SERVER - 3_600_000)
        assert _admit(conn, book, fp).ok
        first = book.calls.index("server_time_ms")
        second = book.calls.index("server_time_ms", first + 1)
        assert first < book.calls.index("position_risk") < second
        mark = conn.execute(
            "SELECT server_ts FROM assist_quick_ledger_watermark WHERE stream='positions'"
        ).fetchone()
        assert int(mark["server_ts"]) == SERVER
    finally:
        conn.close()


def test_refused_admission_commits_ingested_loss(tmp_path: Path) -> None:
    """Row 28. A day-cap refusal keeps the fill and the funding row."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="10")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "1", pnl="-4")
        book.set_position("1")
        _funding(book, "fee", "-1", "BTCUSDT", SERVER)
        use_day_cap(conn, "2", concurrent="2")
        refused = _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", cap="2")
        )
        assert refused.reason == "day_cap"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 1
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_ledger_entry WHERE source='income'"
            ).fetchone()["n"]
            == 1
        )
        assert _plans(conn, "ETHUSDT") == 0
        assert _view(conn, fp).gross_loss_usdt == Decimal("5")
    finally:
        conn.close()


def test_u2_minus3usdt_counts_1_5u_refuse_at_cap(tmp_path: Path) -> None:
    """Row 29. A 3 USDT loss at the frozen U=2 is 1.5U. Cap 3 refuses and cap 4 admits."""
    conn, fp = _account(tmp_path)
    try:
        opened = ExchangeBook()
        opened.wallet = Decimal("200")
        assert _admit(conn, opened, fp, proposal=_deal(u="2", cap="10")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "1", pnl="-3")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _view(conn, fp).gross_loss_usdt == Decimal("3")
        use_day_cap(conn, "3", concurrent="2")
        tight = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="2", cap="3.4"),
        )
        assert tight.reason == "day_cap"
        assert _plans(conn, "ETHUSDT") == 0
        use_day_cap(conn, "4", concurrent="2")
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="2", cap="4"),
        ).ok
    finally:
        conn.close()


def test_two_closed_trades_flat_next_admits_if_loss_allows(tmp_path: Path) -> None:
    """Row 30. Two flat 0.3 losses free both slots. Cap 1.5 refuses and 1.6 admits."""
    conn, fp = _account(tmp_path)
    try:
        _flat_round(
            conn,
            fp,
            symbol="BTCUSDT",
            intent="intent-btc",
            holder="entry-btc",
            pnl="-0.3",
            order_entry="55",
            order_exit="56",
        )
        eth = ExchangeBook()
        eth.set_position("0", symbol="BTCUSDT")
        assert _admit(
            conn, eth, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", cap="10")
        ).ok
        _own(conn, fp, "65", symbol="ETHUSDT", intent="intent-eth", client_id="cid-eth-entry")
        _own(conn, fp, "66", symbol="ETHUSDT", intent="intent-eth", leg="close", client_id="cid-eth-close")
        eth_book = ExchangeBook()
        eth_book.set_position("0", symbol="BTCUSDT")
        _trade(eth_book, 30, "1", symbol="ETHUSDT", order_id="65", pnl="-0.3", time_ms=WALL + 100)
        _trade(eth_book, 31, "-1", symbol="ETHUSDT", order_id="66", time_ms=WALL + 200)
        eth_book.set_position("0", symbol="ETHUSDT")
        assert _ingest(conn, fp, eth_book, "ETHUSDT").ok
        assert _view(conn, fp).gross_loss_usdt == Decimal("0.6")
        _settle(conn, fp, "intent-btc", "BTCUSDT")
        _settle(conn, fp, "intent-eth", "ETHUSDT")
        use_day_cap(conn, "1.5", concurrent="1")
        assert (
            _admit(
                conn,
                ExchangeBook(),
                fp,
                symbol="SOLUSDT",
                holder="entry-sol",
                proposal=_deal("intent-sol", cap="1.5"),
            ).reason
            == "day_cap"
        )
        use_day_cap(conn, "1.6", concurrent="1")
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", cap="1.6"),
        ).ok
    finally:
        conn.close()


def test_late_fill_after_cancel_counts_full_entry_cum(tmp_path: Path) -> None:
    """Row 31. A fill after a cancel is the open quantity, not a released zero."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry", outcome="CANCELED")
        book = ExchangeBook()
        _trade(book, 9, "1")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        item = _one(conn, fp)
        assert item.phase == "OPEN"
        assert item.open_qty == Decimal("1")
        assert item.exposure == Decimal("1")
    finally:
        conn.close()


def test_slot_margin_algo_follow_phase_not_fills(tmp_path: Path) -> None:
    """Row 32. Slot, margin, and algo stay at the plan until the Quick is flat."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(risk="1", margin="2", algo="3", qty="1")).ok
        item = _one(conn, fp)
        assert item.phase == "PLANNED"
        assert item.exposure == Decimal("1") and item.slot == 1
        assert item.margin == Decimal("2") and item.algo_slots == 3
        _own(conn, fp, "55", client_id="cid-entry", state="SENT", outcome=None)
        book = ExchangeBook()
        _trade(book, 9, "0.4")
        book.set_position("0.4")
        assert _ingest(conn, fp, book).ok
        item = _one(conn, fp)
        assert item.phase == "WORKING"
        assert item.exposure == Decimal("1")
        assert item.slot == 1 and item.margin == Decimal("2") and item.algo_slots == 3
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='TERMINAL', terminal_outcome='FILLED', updated_at_ms=?
            WHERE client_order_id='cid-entry'
            """,
            (WALL,),
        )
        conn.commit()
        item = _one(conn, fp)
        assert item.phase == "OPEN" and item.exposure == Decimal("0.4")
        assert item.slot == 1 and item.margin == Decimal("2") and item.algo_slots == 3
        _own(conn, fp, "56", leg="close", client_id="cid-close")
        _trade(book, 10, "-0.4", order_id="56")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        item = _one(conn, fp)
        assert item.phase == "FLAT"
        assert item.exposure == Decimal("0") and item.slot == 0
        assert item.margin == Decimal("0") and item.algo_slots == 0
    finally:
        conn.close()


def test_aborted_rejected_unused_planned_not_queried(tmp_path: Path) -> None:
    """Row 33. Repair queries a sent attempt and skips aborted, rejected, and unused planned."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="att-abort", client_id="cid-abort", state="ABORTED")
        _plant(
            conn,
            fp,
            attempt_id="att-plan",
            client_id="cid-plan",
            leg="sl",
            state="PLANNED",
            planned_slot="sl0",
        )
        _plant(
            conn,
            fp,
            attempt_id="att-rej",
            client_id="cid-rej",
            state="TERMINAL",
            outcome="REJECTED",
        )
        _plant(conn, fp, attempt_id="att-sent", client_id="cid-sent-q", state="SENT")
        book = ExchangeBook()
        book.set_position("0")
        assert _repair(conn, fp, book).reason == "pending"
        assert book.calls.count("query_order") == 1
        assert book.calls.count("query_algo_order") == 0
    finally:
        conn.close()


def test_algo_leg_resolved_by_query_algo_order(tmp_path: Path) -> None:
    """Row 34. An sl attempt is resolved with query_algo_order, including its child id."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="att-sl", client_id="cid-sl", leg="sl", state="SENT")
        book = ExchangeBook()
        book.orders_by_client[("BTCUSDT", "cid-sl")] = {
            "algoId": "42",
            "algoStatus": "NEW",
            "actualOrderId": "77",
            "reduceOnly": True,
        }
        book.set_position("0")
        assert _repair(conn, fp, book).reason == "repaired"
        assert book.calls.count("query_algo_order") == 1
        assert book.calls.count("query_order") == 0
        refs = {
            (row["kind"], row["exchange_id"], row["role"])
            for row in conn.execute("SELECT kind, exchange_id, role FROM assist_quick_order_ref")
        }
        assert ("algo", "42", "created") in refs
        assert ("regular", "77", "algo_child") in refs
    finally:
        conn.close()


def test_none_override_does_not_store_empty(tmp_path: Path) -> None:
    """Row 36. None raises and does not store an empty override."""
    conn, _fp = _account(tmp_path)
    try:
        with pytest.raises(ValueError):
            set_inert_override(conn, "quick_backoff_s", None, WALL)
        row = conn.execute("SELECT 1 FROM assist_quick_inert_setting WHERE key='quick_backoff_s'").fetchone()
        assert row is None
    finally:
        conn.close()


def test_gross_loss_sum_then_divide_two_rows_boundary(tmp_path: Path) -> None:
    """Row 37. Two USDT loss rows are summed, then divided once by the frozen U."""
    conn, fp = _account(tmp_path)
    try:
        opened = ExchangeBook()
        opened.wallet = Decimal("200")
        assert _admit(conn, opened, fp, proposal=_deal(u="2", cap="10")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="close", client_id="cid-close")
        book = ExchangeBook()
        _trade(book, 9, "1", pnl="-1", time_ms=WALL + 100)
        _trade(book, 10, "-1", order_id="56", time_ms=WALL + 200)
        book.set_position("0")
        _funding(book, "fund", "-1", "BTCUSDT", WALL + 150)
        assert _repair(conn, fp, book).ok
        assert _one(conn, fp).phase == "FLAT"
        assert _view(conn, fp).gross_loss_usdt == Decimal("2")
        _settle(conn, fp, "intent-1", "BTCUSDT")
        mismatched = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="3", cap="1.6"),
        )
        assert mismatched.reason == "u_mismatch"
        assert _plans(conn, "ETHUSDT") == 0
        use_day_cap(conn, "1.5", concurrent="1")
        tight = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="2", cap="1.6"),
        )
        assert tight.reason == "day_cap"
        use_day_cap(conn, "2", concurrent="1")
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="2", cap="2"),
        ).ok
    finally:
        conn.close()


def test_unpriced_main_refuses_even_if_cap_unset(tmp_path: Path) -> None:
    """Row 38. An unpriced Main algo refuses while the account cap is unset."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "ETHUSDT", "algoId": "9"}]
        assert build_ledger_settings().account_risk_cap_u is None
        assert _admit(conn, book, fp).reason == "main_unpriced"
        assert _plans(conn) == 0
    finally:
        conn.close()


def test_no_release_step_flat_from_projection(tmp_path: Path) -> None:
    """Row 39. Flat exposure is the projection. There is no release step."""
    conn, fp = _account(tmp_path)
    try:
        _flat_round(
            conn,
            fp,
            symbol="BTCUSDT",
            intent="intent-1",
            holder="entry-1",
            pnl="0",
            order_entry="55",
            order_exit="56",
            cap="1",
        )
        assert _one(conn, fp).exposure == Decimal("0")
        source = Path(ledger_mod.__file__).read_text(encoding="utf-8")
        assert "release_remainder" not in source
        assert hasattr(ledger_mod, "release_remainder") is False
    finally:
        conn.close()


def test_terminal_filled_no_id_queried_and_attributed(tmp_path: Path) -> None:
    """Row 40. A terminal FILLED attempt with no id is queried and then owns the fill."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(
            conn,
            fp,
            attempt_id="att-filled",
            client_id="cid-filled",
            state="TERMINAL",
            outcome="FILLED",
        )
        book = ExchangeBook()
        book.orders_by_client[("BTCUSDT", "cid-filled")] = {"orderId": "61", "status": "FILLED"}
        _trade(book, 9, "1", order_id="61")
        book.set_position("1")
        assert _repair(conn, fp, book).reason == "repaired"
        assert _fill_intent(conn, 9)["intent_id"] == "intent-1"
        item = _one(conn, fp)
        assert item.phase == "OPEN" and item.open_qty == Decimal("1") and item.exposure == Decimal("1")
    finally:
        conn.close()


def test_stale_read_refuses_no_precount_path(tmp_path: Path) -> None:
    """Rows 41 and 60. A stale clock refuses before any fill, income, or plan is written."""
    conn, fp = _account(tmp_path)
    try:

        class _Drift(ExchangeBook):
            def server_time_ms(self) -> int:
                self._hit("server_time_ms")
                current = self.server_ms
                self.server_ms += 11_000
                return current

        book = _Drift()
        _trade(book, 9, "1", pnl="-4")
        book.set_position("1")
        _funding(book, "fee", "-1", "BTCUSDT", SERVER)
        assert _admit(conn, book, fp).reason == "snapshot_age"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_ledger_entry WHERE source='income'"
            ).fetchone()["n"]
            == 0
        )
        assert _plans(conn) == 0
    finally:
        conn.close()


def test_duplicate_trade_and_tranid_rows_ingested_once(tmp_path: Path) -> None:
    """Row 42. The same trade id and the same tranId are stored once."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        _trade(book, 7, "0", order_id="1")
        _trade(book, 7, "0", order_id="1")
        book.set_position("0")
        _funding(book, "same", "-1", "BTCUSDT", WALL)
        _funding(book, "same", "-1", "BTCUSDT", WALL)
        assert _admit(conn, book, fp, proposal=_deal(cap="10")).ok
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 1
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_ledger_entry WHERE source='income'"
            ).fetchone()["n"]
            == 1
        )
        assert _ingest(conn, fp, book).ok
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 1
    finally:
        conn.close()


def test_projection_is_only_reader(tmp_path: Path) -> None:
    """Row 43. project builds the view. Fact readers stay inside the projection and reconcile."""
    del tmp_path
    source = Path(ledger_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    callers: dict[str, list[str]] = {"LedgerView": [], "_funding_loss": [], "_stored_qty": []}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for child in ast.walk(node):
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                    if child.func.id in callers:
                        callers[child.func.id].append(node.name)
    assert callers["LedgerView"] == ["project"]
    assert callers["_funding_loss"] == ["day_gross_loss_usdt", "_project_facts"]
    assert set(callers["_stored_qty"]) == {"reconcile_symbol_in_tx"}
    assert "release_remainder" not in source
    assert "def book_fill" not in source
    assert "def apply_new_trades" not in source


def test_second_admission_same_facts_stable_usage(tmp_path: Path) -> None:
    """Row 44. Two 1U plans stay 2U when the projection is read again."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="10")).ok
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="10"),
        ).ok
        assert _view(conn, fp).quick_exposure == Decimal("2")
        assert project(conn, VENUE, fp, None).quick_exposure == Decimal("2")
    finally:
        conn.close()


def test_restored_fill_counted_once_quick_not_main(tmp_path: Path) -> None:
    """Row 45. A Quick-owned position is Quick exposure, not also Main risk."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "1")
        book.set_position("1")
        book.risk_by_symbol["BTCUSDT"] = "9"
        assert _ingest(conn, fp, book).ok
        assert _view(conn, fp).open_qty("BTCUSDT") == Decimal("1")
        assert _one(conn, fp).exposure == Decimal("1")
        tight = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=_account_cap("2.9"),
        )
        assert tight.reason == "account_cap"
        assert _plans(conn, "ETHUSDT") == 0
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=_account_cap("3"),
        ).ok
    finally:
        conn.close()


def test_unattributed_fill_attributed_after_late_ref(tmp_path: Path) -> None:
    """Row 46. A fill stored before its ref is attributed when the ref arrives."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        book = ExchangeBook()
        _trade(book, 9, "1")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 9)["intent_id"] is None
        _own(conn, fp, "55", client_id="cid-entry")
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 9)["intent_id"] == "intent-1"
        assert _one(conn, fp).open_qty == Decimal("1")
    finally:
        conn.close()


def test_cursor_only_trade_ids_no_clock(tmp_path: Path) -> None:
    """Row 47. Watermarks store the server clock and the trade id, not the wall clock."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.server_ms = 2222
        _trade(book, 7, "0", order_id="1", time_ms=2222)
        book.set_position("0", update_ms=1)
        assert _admit(conn, book, fp, wall=WALL).ok
        rows = {
            row["stream"]: row
            for row in conn.execute(
                """
                SELECT stream, server_ts, last_trade_id, applied_trade_id
                FROM assist_quick_ledger_watermark WHERE symbol='BTCUSDT'
                """
            )
        }
        assert int(rows["trades"]["server_ts"]) == 2222
        assert int(rows["positions"]["server_ts"]) == 2222
        assert int(rows["trades"]["last_trade_id"]) == 7
        assert rows["trades"]["applied_trade_id"] is None
        assert int(rows["positions"]["server_ts"]) != 1
    finally:
        conn.close()


def test_minutes_constant_is_named_s_per_min() -> None:
    """Row 49. The minute factor is seconds per minute, and the refresh is milliseconds."""
    assert ledger_mod._S_PER_MIN == 60
    assert hasattr(ledger_mod, "_MS_PER_MIN") is False
    assert rate_refresh_after_ms() == 3_600_000


def test_override_cross_check_backoff(tmp_path: Path) -> None:
    """Row 50. backoff_s cannot be stored above backoff_max_s. A constructed pair still runs."""
    conn, _fp = _account(tmp_path)
    try:
        assert set_inert_override(conn, "quick_backoff_s", 60, WALL).ok
        with pytest.raises(ValueError):
            set_inert_override(conn, "quick_backoff_max_s", 10, WALL)
        stored = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key='quick_backoff_max_s'"
        ).fetchone()
        assert stored is None
    finally:
        conn.close()
    other, _other_fp = _account(tmp_path, "pair.db")
    try:
        assert set_inert_override(other, "quick_backoff_max_s", 10, WALL).ok
        with pytest.raises(ValueError):
            set_inert_override(other, "quick_backoff_s", 30, WALL)
        kept = other.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key='quick_backoff_s'"
        ).fetchone()
        assert kept is None
        with pytest.raises(ValueError):
            set_inert_override(other, "quick_backoff_s", 30, WALL, apply=False)
    finally:
        other.close()
    with pytest.raises(ValueError):
        build_ledger_settings({"quick_backoff_s": "60", "quick_backoff_max_s": "10"})
    legal, _legal_fp = _account(tmp_path, "legal.db")
    try:
        assert set_inert_override(legal, "quick_backoff_max_s", 30, WALL).ok
        assert set_inert_override(legal, "quick_backoff_s", 10, WALL).ok
    finally:
        legal.close()
    capped = replace(build_ledger_settings(), backoff_max_s=10)
    assert capped.backoff_max_s == 10


def test_algo_id_55_never_matches_fill_order_55(tmp_path: Path) -> None:
    """Row 52. An algo id 55 does not own a regular fill whose order id is 55."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(
            conn,
            fp,
            attempt_id="att-sl",
            client_id="cid-sl",
            leg="sl",
            state="TERMINAL",
            outcome="FILLED",
            order_id="algo:55",
        )
        book = ExchangeBook()
        _trade(book, 9, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 9)["intent_id"] is None
        item = _one(conn, fp)
        assert item.open_qty == Decimal("0")
        assert item.exposure == Decimal("1")
        assert item.contradicted is False
    finally:
        conn.close()


def test_source_limit_is_a_named_constant(tmp_path: Path) -> None:
    """Row 53. The source and holder length caps are named, and 33 characters refuse."""
    assert repo_mod._SOURCE_MAX == 32
    assert repo_mod._HOLDER_MAX == 128
    source = Path(repo_mod.__file__).read_text(encoding="utf-8")
    assert "len(text) > _SOURCE_MAX" in source
    assert "len(text) > _HOLDER_MAX" in source
    assert "len(text) > 32" not in source
    assert "len(text) > 128" not in source
    conn, _fp = _account(tmp_path)
    try:
        with pytest.raises(ValueError):
            set_inert_override(conn, "quick_backoff_s", 10, WALL, source="x" * 33)
        assert set_inert_override(conn, "quick_backoff_s", 10, WALL, source="s" * 32).ok
    finally:
        conn.close()


def test_not_found_attempt_requeried_after_resolve_retry_s(tmp_path: Path) -> None:
    """Row 54. A missing order is queried again only after resolve_retry_s."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="att-miss", client_id="cid-miss", state="SENT")
        settings = replace(build_ledger_settings(), resolve_retry_s=60)
        first = ExchangeBook()
        first.set_position("0")
        assert _repair(conn, fp, first, now_ms=WALL, settings=settings).reason == "pending"
        assert first.calls.count("query_order") == 1
        soon = ExchangeBook()
        soon.set_position("0")
        assert _repair(conn, fp, soon, now_ms=WALL + 1, settings=settings).reason == "pending"
        assert soon.calls.count("query_order") == 0
        later = ExchangeBook()
        later.set_position("0")
        assert _repair(conn, fp, later, now_ms=WALL + 60_000, settings=settings).reason == "pending"
        assert later.calls.count("query_order") == 1
    finally:
        conn.close()


def test_two_partials_and_tp_and_sl_no_quarantine(tmp_path: Path) -> None:
    """Row 55. Two entry partials, a TP, and an SL do not quarantine."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="tp1", client_id="cid-tp")
        _own(conn, fp, "57", leg="sl", client_id="cid-sl")
        book = ExchangeBook()
        _trade(book, 11, "0.4")
        _trade(book, 12, "0.6")
        _trade(book, 13, "-0.2", order_id="56")
        _trade(book, 14, "-0.3", order_id="57")
        book.set_position("0.5")
        assert _ingest(conn, fp, book).ok
        item = _one(conn, fp)
        assert item.exposure == Decimal("0.5")
        assert item.open_qty == Decimal("0.5")
        assert item.contradicted is False
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='quarantine_on'"
            ).fetchone()["n"]
            == 0
        )
    finally:
        conn.close()


def _flagless(tmp_path: Path, name: str, algo: dict[str, object]) -> str:
    conn, fp = _account(tmp_path, name)
    try:
        book = ExchangeBook()
        book.algos = [algo]
        return _admit(conn, book, fp).reason
    finally:
        conn.close()


def test_algo_missing_flags_main_unpriced(tmp_path: Path) -> None:
    """Row 56. An algo with neither flag is unpriced Main."""
    assert _flagless(tmp_path, "none.db", {"symbol": "ETHUSDT", "algoId": "9"}) == "main_unpriced"


def test_close_false_only_unpriced(tmp_path: Path) -> None:
    """Row 56. closePosition false without reduceOnly is unpriced, not protective."""
    reason = _flagless(tmp_path, "close.db", {"symbol": "ETHUSDT", "algoId": "9", "closePosition": False})
    assert reason == "main_unpriced"


def test_missing_algo_flags_same_as_row_56(tmp_path: Path) -> None:
    """Row 77. A missing flag is the same unpriced Main refusal."""
    assert _flagless(tmp_path, "row77.db", {"symbol": "ETHUSDT", "algoId": "3"}) == "main_unpriced"


def test_terminal_cancel_attempt_not_unresolved(tmp_path: Path) -> None:
    """Row 57. A cancel attempt does not block the next Quick entry."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(
            conn,
            fp,
            attempt_id="att-cancel",
            client_id="cid-cancel",
            leg="cancel",
            state="SENT",
            dispatch=True,
            target_client="cid-entry",
        )
        assert _admit(
            conn, ExchangeBook(), fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")
        ).ok
    finally:
        conn.close()


def test_sl_algo_triggered_child_fill_attributed_as_sl(tmp_path: Path) -> None:
    """Row 58. The algo's actualOrderId fill is the sl leg."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _plant(
            conn,
            fp,
            attempt_id="att-sl",
            client_id="cid-sl",
            leg="sl",
            state="TERMINAL",
            outcome="FILLED",
            order_id="algo:99",
        )
        book = ExchangeBook()
        book.algos = [
            {
                "symbol": "BTCUSDT",
                "algoId": "99",
                "actualOrderId": "77",
                "reduceOnly": True,
                "closePosition": False,
            }
        ]
        _trade(book, 9, "1")
        _trade(book, 10, "-0.4", order_id="77")
        book.set_position("0.6")
        assert _ingest(conn, fp, book).ok
        child = _fill_intent(conn, 10)
        assert child["intent_id"] == "intent-1" and child["leg"] == "sl"
        item = _one(conn, fp)
        assert item.exposure == Decimal("0.6")
        assert item.open_qty == Decimal("0.6")
        assert item.contradicted is False
    finally:
        conn.close()


def test_admission_requires_flat_symbol_no_caller_start(tmp_path: Path) -> None:
    """Row 59. Admission takes no caller start. A position blocks. A flat read stores its own id."""
    assert "generation_start" not in inspect.signature(admit_quick_entry).parameters
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        _trade(book, 4, "1", order_id="9")
        book.set_position("1")
        assert _admit(conn, book, fp).reason == "symbol_not_exclusive"
        assert _plans(conn) == 0
    finally:
        conn.close()
    fresh, fresh_fp = _account(tmp_path, "flat.db")
    try:
        flat = ExchangeBook()
        _trade(flat, 7, "0", order_id="1")
        flat.set_position("0")
        assert _admit(fresh, flat, fresh_fp).ok
        start = fresh.execute("SELECT generation_start_trade_id FROM assist_quick_intent_plan").fetchone()
        assert int(start["generation_start_trade_id"]) == 7
    finally:
        fresh.close()


def test_hedge_mode_refused(tmp_path: Path) -> None:
    """Row 61. Long and short on one symbol net to zero and still refuse."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.positions = [
            _Pos("BTCUSDT", Decimal("1"), SERVER, "LONG"),
            _Pos("BTCUSDT", Decimal("-1"), SERVER, "SHORT"),
        ]
        assert _admit(conn, book, fp).reason == "hedge_mode"
        assert _plans(conn) == 0
    finally:
        conn.close()


def test_attach_same_id_twice_success_conflict_contradiction(tmp_path: Path) -> None:
    """Row 62. The same attempt attaching twice succeeds. A second attempt conflicts."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="att-a", client_id="cid-a", state="SENT")
        _plant(conn, fp, attempt_id="att-b", client_id="cid-b", state="SENT")
        with transaction(conn):
            first = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="regular",
                exchange_id="55",
                attempt_id="att-a",
                intent_id="intent-1",
                role="created",
                now_ms=WALL,
            )
            again = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="regular",
                exchange_id="55",
                attempt_id="att-a",
                intent_id="intent-1",
                role="created",
                now_ms=WALL,
            )
            clash = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="regular",
                exchange_id="55",
                attempt_id="att-b",
                intent_id="intent-1",
                role="created",
                now_ms=WALL,
            )
        assert first == "ok" and again == "ok" and clash == "conflict"
        stored = conn.execute("SELECT attempt_id FROM assist_quick_order_ref").fetchone()
        assert stored["attempt_id"] == "att-a"
        event = conn.execute("SELECT 1 FROM assist_quick_event WHERE kind='contradiction'").fetchone()
        assert event is not None
    finally:
        conn.close()


def test_truncated_page_refuses(tmp_path: Path) -> None:
    """Row 63. A full page with no remaining page budget refuses before a plan is written."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        for trade_id in range(1, 1001):
            _trade(book, trade_id, "0", order_id="1")
        book.set_position("0")
        settings = replace(build_ledger_settings(), trade_pages_max=1)
        assert _admit(conn, book, fp, settings=settings).reason == "truncated"
        assert _plans(conn) == 0
    finally:
        conn.close()


def test_untracked_symbol_needs_no_trades(tmp_path: Path) -> None:
    """Row 63. An untracked symbol is not read."""
    conn, fp = _account(tmp_path)
    try:

        class _Watch(ExchangeBook):
            def user_trades(self, *, symbol: str, from_id: int | None = None, limit: int | None = None):
                self.seen.append(symbol)
                if symbol.upper() == "BTCUSDT":
                    raise RuntimeError("untracked")
                return super().user_trades(symbol=symbol, from_id=from_id, limit=limit)

        book = _Watch()
        book.seen = []
        assert _admit(conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")).ok
        assert book.seen == ["ETHUSDT", "ETHUSDT"]
    finally:
        conn.close()


def test_same_trade_id_two_symbols_two_fills_two_intents(tmp_path: Path) -> None:
    """Row 64. Trade id 7 on two symbols is two fills and two intents."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal("intent-btc")).ok
        assert _admit(
            conn, ExchangeBook(), fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")
        ).ok
        _own(conn, fp, "55", symbol="BTCUSDT", intent="intent-btc", client_id="cid-btc")
        _own(conn, fp, "55", symbol="ETHUSDT", intent="intent-eth", client_id="cid-eth")
        book = ExchangeBook()
        _trade(book, 7, "1", symbol="BTCUSDT")
        _trade(book, 7, "1", symbol="ETHUSDT")
        book.set_position("1", symbol="BTCUSDT")
        book.set_position("1", symbol="ETHUSDT")
        assert _ingest(conn, fp, book, "BTCUSDT").ok
        intents = {
            row["symbol"]: row["intent_id"]
            for row in conn.execute("SELECT symbol, intent_id FROM assist_quick_fill WHERE trade_id=7")
        }
        assert intents == {"BTCUSDT": "intent-btc", "ETHUSDT": "intent-eth"}
    finally:
        conn.close()


def test_btc_55_does_not_own_eth_55(tmp_path: Path) -> None:
    """Row 65. BTC's order 55 does not own an ETH fill with order 55."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-btc")
        book = ExchangeBook()
        book.set_position("0", symbol="BTCUSDT")
        _trade(book, 8, "1", symbol="ETHUSDT", order_id="55")
        book.set_position("1", symbol="ETHUSDT")
        assert _ingest(conn, fp, book, "ETHUSDT").ok
        assert _fill_intent(conn, 8, "ETHUSDT")["intent_id"] is None
        assert _view(conn, fp).open_qty("BTCUSDT") == Decimal("0")
    finally:
        conn.close()


def test_recovered_3u_fill_counted_before_cap(tmp_path: Path) -> None:
    """Row 66. A recovered 3x fill is exposure before the next cap check."""
    conn, fp = _account(tmp_path)
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="1", risk="1", cap="100"))
        assert admitted.ok and admitted.epoch == 1
        _dispatch(conn, fp, epoch=int(admitted.epoch))
        book = ExchangeBook()
        book.orders_by_client[("BTCUSDT", "cid-sent")] = {"orderId": "77", "status": "FILLED"}
        _trade(book, 9, "3", order_id="77")
        book.set_position("3")
        assert _repair(conn, fp, book).reason == "repaired"
        assert _one(conn, fp).exposure == Decimal("3")
        use_day_cap(conn, "3", concurrent="2")
        refused = _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", cap="3")
        )
        assert refused.reason == "day_cap"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_partial_cancel_no_id_recovered(tmp_path: Path) -> None:
    """Row 67. A canceled attempt with no id is recovered, and its partial fill counts."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(
            conn,
            fp,
            attempt_id="att-cancel-fill",
            client_id="cid-part",
            state="TERMINAL",
            outcome="CANCELED",
        )
        book = ExchangeBook()
        book.orders_by_client[("BTCUSDT", "cid-part")] = {"orderId": "62", "status": "CANCELED"}
        _trade(book, 9, "0.4", order_id="62")
        book.set_position("0.4")
        assert _repair(conn, fp, book).reason == "repaired"
        item = _one(conn, fp)
        assert item.open_qty == Decimal("0.4")
        assert item.exposure == Decimal("0.4")
        assert item.phase == "OPEN"
    finally:
        conn.close()


def test_nonzero_commission_empty_asset_fee_incomplete(tmp_path: Path) -> None:
    """Row 68. A nonzero commission with an empty asset blocks the next admit."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "1", commission="1", asset="")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _view(conn, fp).fee_incomplete is True
        assert (
            _admit(conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")).reason
            == "fee_incomplete"
        )
    finally:
        conn.close()


def test_rate_refresh_minutes_are_not_seconds() -> None:
    """Row 69. Five refresh minutes are 300000 milliseconds."""
    assert rate_refresh_after_ms() == 3_600_000
    custom = replace(build_ledger_settings(), ratelimit_refresh_min=5)
    assert rate_refresh_after_ms(custom) == 300_000


def test_client_only_attempt_unresolved_until_id_then_attributed(tmp_path: Path) -> None:
    """Row 70. A stored fill stays unowned until repair learns the exchange id."""
    conn, fp = _account(tmp_path)
    try:
        admitted = _admit(conn, ExchangeBook(), fp)
        assert admitted.ok and admitted.epoch == 1
        _dispatch(conn, fp, epoch=int(admitted.epoch))
        book = ExchangeBook()
        _trade(book, 9, "1", order_id="77")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 9)["intent_id"] is None
        assert (
            _admit(conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")).reason
            == "unresolved_attempt"
        )
        book.orders_by_client[("BTCUSDT", "cid-sent")] = {"orderId": "77", "status": "FILLED"}
        assert _repair(conn, fp, book).reason == "repaired"
        assert _fill_intent(conn, 9)["intent_id"] == "intent-1"
        assert _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", cap="10")
        ).ok
    finally:
        conn.close()


def test_btc_plan_no_fill_main_9u_position_priced(tmp_path: Path) -> None:
    """Row 71. A BTC plan with no Quick fill still prices the Main position on that symbol."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        book = ExchangeBook()
        _trade(book, 9, "9", order_id="999")
        book.set_position("9")
        book.risk_by_symbol["BTCUSDT"] = "9"
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=_account_cap("11"),
        )
        assert refused.reason == "account_cap"
        assert _fill_intent(conn, 9)["intent_id"] is None
        assert _view(conn, fp).open_qty("BTCUSDT") == Decimal("0")
        assert _one(conn, fp).exposure == Decimal("1")
    finally:
        conn.close()


def test_opening_main_algo_9u_counts(tmp_path: Path) -> None:
    """Row 72. An opening Main algo adds its risk. A protective one does not. A missing price refuses."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.algos = [
            {
                "symbol": "ETHUSDT",
                "algoId": "9",
                "reduceOnly": False,
                "closePosition": False,
                "risk_u": "9",
            }
        ]
        assert _admit(conn, book, fp, settings=_account_cap("3")).reason == "account_cap"
        assert _plans(conn) == 0
    finally:
        conn.close()
    bare, bare_fp = _account(tmp_path, "bare.db")
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "ETHUSDT", "algoId": "9", "reduceOnly": False, "closePosition": False}]
        assert _admit(bare, book, bare_fp, settings=_account_cap("3")).reason == "main_unpriced"
    finally:
        bare.close()
    protective, protective_fp = _account(tmp_path, "protective.db")
    try:
        book = ExchangeBook()
        book.algos = [
            {
                "symbol": "ETHUSDT",
                "algoId": "9",
                "reduceOnly": True,
                "closePosition": False,
                "risk_u": "9",
            }
        ]
        assert _admit(protective, book, protective_fp, settings=_account_cap("3")).ok
    finally:
        protective.close()


def test_client_text_collision_never_owns(tmp_path: Path) -> None:
    """Row 73. A client id on a fill does not own it. Only the regular order ref does."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-x")
        book = ExchangeBook()
        _trade(book, 9, "1", order_id="99", client_id="cid-x")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 9)["intent_id"] is None
        assert _one(conn, fp).open_qty == Decimal("0")
    finally:
        conn.close()


def test_blank_id_rejected_by_ref_check_and_recovered(tmp_path: Path) -> None:
    """Row 74. A blank id is not a ref. Repair waits, then stores the real id."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        with transaction(conn):
            blank = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="regular",
                exchange_id="",
                attempt_id="att-missing",
                intent_id="intent-1",
                role="created",
                now_ms=WALL,
            )
            prefixed = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="algo",
                exchange_id="algo:55",
                attempt_id="att-missing",
                intent_id="intent-1",
                role="created",
                now_ms=WALL,
            )
        assert blank == "bad_id" and prefixed == "bad_id"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_order_ref").fetchone()["n"] == 0
        _plant(conn, fp, attempt_id="att-blank", client_id="cid-blank", state="SENT")
        book = ExchangeBook()
        book.orders_by_client[("BTCUSDT", "cid-blank")] = {"orderId": "   ", "status": "NEW"}
        book.set_position("0")
        assert _repair(conn, fp, book, now_ms=WALL).reason == "pending"
        assert book.calls.count("query_order") == 1
        book.calls.clear()
        book.orders_by_client[("BTCUSDT", "cid-blank")] = {"orderId": "88", "status": "FILLED"}
        assert _repair(conn, fp, book, now_ms=WALL + 1).reason == "pending"
        assert book.calls.count("query_order") == 0
        _trade(book, 9, "1", order_id="88")
        book.set_position("1")
        assert _repair(conn, fp, book, now_ms=WALL + 60_000).reason == "repaired"
        ref = conn.execute("SELECT exchange_id FROM assist_quick_order_ref WHERE kind='regular'").fetchone()
        assert ref["exchange_id"] == "88"
        assert _fill_intent(conn, 9)["intent_id"] == "intent-1"
    finally:
        conn.close()


def test_btc_late_3u_fill_counted_when_admitting_eth(tmp_path: Path) -> None:
    """Row 75. ETH admission reconciles BTC's late 3x fill before the day cap."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="1", risk="1", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "3")
        book.set_position("3")
        use_day_cap(conn, "3", concurrent="2")
        refused = _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", cap="3")
        )
        assert refused.reason == "day_cap"
        assert _one(conn, fp).exposure == Decimal("3")
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_manual_regular_55_fill_not_owned_by_quick_algo_55(tmp_path: Path) -> None:
    """Row 76. Quick's algo 55 does not claim a manual regular fill 55."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "70", client_id="cid-entry")
        _plant(
            conn,
            fp,
            attempt_id="att-sl",
            client_id="cid-sl",
            leg="sl",
            state="TERMINAL",
            outcome="FILLED",
            order_id="algo:55",
        )
        book = ExchangeBook()
        _trade(book, 9, "1", order_id="70")
        _trade(book, 10, "2", order_id="55")
        book.set_position("3")
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 10)["intent_id"] is None
        item = _one(conn, fp)
        assert item.open_qty == Decimal("1")
        assert item.contradicted is False
    finally:
        conn.close()


def test_released_plan_two_partials_exposure_le_planned_x_fill_ratio(tmp_path: Path) -> None:
    """Row 78. Two partials of 0.4 are 0.8 exposure, not 1.6."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "0.4")
        _trade(book, 12, "0.4")
        book.set_position("0.8")
        assert _ingest(conn, fp, book).ok
        item = _one(conn, fp)
        assert item.phase == "OPEN"
        assert item.open_qty == Decimal("0.8")
        assert item.exposure == Decimal("0.8")
    finally:
        conn.close()


def test_funding_attribution_open_window_not_the_whole_symbol(tmp_path: Path) -> None:
    """Row 79. open_window counts funding while the Quick is open. symbol_all counts the later row too."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="close", client_id="cid-close")
        book = ExchangeBook()
        _trade(book, 5, "1", time_ms=WALL + 100)
        _trade(book, 6, "-1", order_id="56", time_ms=WALL + 200)
        book.set_position("0")
        _funding(book, "open", "-0.4", "BTCUSDT", WALL + 150)
        _funding(book, "flat", "-5", "BTCUSDT", WALL + 300)
        assert _repair(conn, fp, book).ok
        assert _view(conn, fp).gross_loss_usdt == Decimal("0.4")
        assert _view(conn, fp, funding_attribution="symbol_all").gross_loss_usdt == Decimal("5.4")
    finally:
        conn.close()


class _AllTrades(ExchangeBook):
    """Every trade at or after from_id. None still means the whole book."""

    def user_trades(self, *, symbol: str, from_id: int | None = None, limit: int | None = None):
        self._hit("user_trades")
        if self.on_user_trades is not None:
            self.on_user_trades(from_id)
        wanted = symbol.upper()
        rows = [dict(row) for row in self.trades if str(row.get("symbol") or "").upper() == wanted]
        if from_id is not None:
            rows = [row for row in rows if int(row["id"]) >= from_id]
        rows.sort(key=lambda row: int(row["id"]))
        if limit is not None:
            return rows[:limit]
        return rows


def test_p1_reader_honours_from_id() -> None:
    """P1 harness. A cursor must hide older ids. Returning the whole book is a bypass."""
    book = _AllTrades()
    _trade(book, 10, "1")
    _trade(book, 20, "1")
    bounded = [int(row["id"]) for row in book.user_trades(symbol="BTCUSDT", from_id=15, limit=1000)]
    entire = [int(row["id"]) for row in book.user_trades(symbol="BTCUSDT", from_id=None, limit=1000)]
    assert bounded == [20]
    assert entire == [10, 20]


_P1_FILLS = {
    "fill-a": (11, "1", "55"),
    "fill-b": (12, "-0.25", "56"),
}


def _p1_net(book: ExchangeBook) -> None:
    total = Decimal("0")
    for row in book.trades:
        if str(row.get("symbol") or "").upper() == "BTCUSDT":
            total += Decimal(str(row["qty"]))
    book.set_position(str(total))


def _p1_play(conn: sqlite3.Connection, fp: str, book: _AllTrades, order: list[str]) -> None:
    placed: set[str] = set()
    for event in order:
        if event in _P1_FILLS:
            if event not in placed:
                trade_id, qty, order_id = _P1_FILLS[event]
                _trade(book, trade_id, qty, order_id=order_id)
                placed.add(event)
            _p1_net(book)
            result = _ingest(conn, fp, book)
            assert result.ok, (event, result.reason)
        elif event in {"ref-a", "ref-b"}:
            attempt_id = "att-a" if event == "ref-a" else "att-b"
            exchange_id = "55" if event == "ref-a" else "56"
            with transaction(conn):
                status = attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="regular",
                    exchange_id=exchange_id,
                    attempt_id=attempt_id,
                    intent_id="intent-1",
                    role="created",
                    now_ms=WALL,
                )
            assert status == "ok", event
        elif event in {"out-a", "out-b"}:
            attempt_id = "att-a" if event == "out-a" else "att-b"
            state = ingest_outcome(conn, attempt_id, OutcomeView(status="FILLED"), now_ms=WALL)
            assert state == "TERMINAL", (event, state)
        elif event == "read":
            _p1_net(book)
            result = _ingest(conn, fp, book)
            assert result.ok, result.reason
        elif event == "restart":
            _p1_net(book)
            result = _repair(conn, fp, book)
            assert result.ok, (event, result.reason)
        else:
            raise AssertionError(event)
    for name, (trade_id, qty, order_id) in _P1_FILLS.items():
        if name not in placed:
            _trade(book, trade_id, qty, order_id=order_id)
    _p1_net(book)
    final = _ingest(conn, fp, book)
    assert final.ok, final.reason


def _p1_prepare(tmp_path: Path, name: str) -> tuple[sqlite3.Connection, str, _AllTrades]:
    conn, fp = _account(tmp_path, name)
    assert _admit(conn, ExchangeBook(), fp, proposal=_deal(risk="2", qty="1", cap="100")).ok
    _plant(conn, fp, attempt_id="att-a", client_id="cid-a", leg="entry", state="SENT")
    _plant(conn, fp, attempt_id="att-b", client_id="cid-b", leg="trim", state="SENT")
    book = _AllTrades()
    book.orders_by_client[("BTCUSDT", "cid-a")] = {"orderId": "55", "status": "FILLED"}
    book.orders_by_client[("BTCUSDT", "cid-b")] = {"orderId": "56", "status": "FILLED"}
    return conn, fp, book


def test_p1_interleavings_match_clean_replay(tmp_path: Path) -> None:
    """P1. Shuffled fill, ref, outcome, read, and restart end on the clean view."""
    events = ["fill-a", "fill-b", "ref-a", "ref-b", "out-a", "out-b", "read", "restart"]
    clean_conn, clean_fp, clean_book = _p1_prepare(tmp_path, "clean.db")
    try:
        _p1_play(
            clean_conn, clean_fp, clean_book, ["ref-a", "ref-b", "out-a", "out-b", "fill-a", "fill-b", "read"]
        )
        clean = _signature(clean_conn, clean_fp)
    finally:
        clean_conn.close()
    assert clean[0][0][1] == "OPEN"
    assert Decimal(str(clean[0][0][2])) == Decimal("0.75")
    assert Decimal(str(clean[0][0][3])) == Decimal("1.5")
    assert clean[0][0][4] is False
    for index in range(PROPERTY_ITERS):
        conn, fp, book = _p1_prepare(tmp_path, f"mix-{index}.db")
        try:
            order = list(events)
            random.Random(PROPERTY_SEED + index).shuffle(order)
            _p1_play(conn, fp, book, order)
            assert _signature(conn, fp) == clean, (index, order)
        finally:
            conn.close()


def _attributed_open(conn: sqlite3.Connection, symbol: str) -> Decimal:
    entry = Decimal("0")
    exit_qty = Decimal("0")
    rows = conn.execute(
        """
        SELECT qty_signed, leg FROM assist_quick_fill
        WHERE symbol=? AND intent_id IS NOT NULL
        """,
        (symbol,),
    )
    for row in rows:
        qty = abs(Decimal(str(row["qty_signed"])))
        if row["leg"] in _ENTRY:
            entry += qty
        elif row["leg"] in _EXIT:
            exit_qty += qty
    return entry - exit_qty


def test_p2_quick_open_qty_matches_main_subtraction(tmp_path: Path) -> None:
    """P2. The qty taken out of Main is the qty counted as Quick."""
    headroom = Decimal(build_ledger_settings().main_headroom_risk_u)
    for index in range(PROPERTY_ITERS):
        rng = random.Random(PROPERTY_SEED + index)
        quick = Decimal(rng.randint(1, 3))
        extra = Decimal(rng.randint(1, 3))
        pos = quick + extra
        figure = Decimal(rng.randint(2, 6))
        conn, fp = _account(tmp_path, f"p2-{index}.db")
        try:
            assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty=str(quick), risk="1", cap="100")).ok
            _own(conn, fp, "55", client_id="cid-entry")
            book = ExchangeBook()
            _trade(book, 11, str(quick), order_id="55")
            _trade(book, 12, str(extra), order_id="999")
            book.set_position(str(pos))
            book.risk_by_symbol["BTCUSDT"] = str(figure)
            assert _ingest(conn, fp, book).ok
            counted = _attributed_open(conn, "BTCUSDT")
            assert counted == quick
            assert _view(conn, fp).open_qty("BTCUSDT") == counted
            assert _fill_intent(conn, 12)["intent_id"] is None
            main = figure * extra / pos
            ignored = headroom + Decimal("1") + Decimal("1")
            exact = main + ignored
            refused = _admit(
                conn,
                book,
                fp,
                symbol="ETHUSDT",
                holder="entry-eth",
                proposal=_deal("intent-eth", cap="100"),
                settings=_account_cap(str(ignored)),
            )
            assert refused.reason == "account_cap", index
            assert _plans(conn, "ETHUSDT") == 0
            assert _admit(
                conn,
                book,
                fp,
                symbol="ETHUSDT",
                holder="entry-eth",
                proposal=_deal("intent-eth", cap="100"),
                settings=_account_cap(str(exact)),
            ).ok
        finally:
            conn.close()


def test_p2_external_reduction_quarantines_the_symbol(tmp_path: Path) -> None:
    """P2. An external reduce that cannot be allocated is not Quick qty and quarantines the symbol.

    A reduce through zero is a generation boundary. (A plain partial reduce is
    allocated owner-first, PR-5a, and does not quarantine.)
    """
    conn, fp = _account(tmp_path, "p2-external.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="1", risk="1", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1.5", order_id="999")
        book.set_position("-0.5")
        book.risk_by_symbol["BTCUSDT"] = "9"
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 12)["intent_id"] is None
        assert "BTCUSDT" in _view(conn, fp).contradicted_symbols
        same = _admit(
            conn,
            book,
            fp,
            holder="entry-again",
            proposal=_deal("intent-again", cap="100"),
        )
        assert same.reason == "exposure_quarantine"
        assert _plans(conn, "BTCUSDT") == 1
    finally:
        conn.close()


def _raw_qty(conn: sqlite3.Connection, intent: str) -> tuple[Decimal, Decimal]:
    entry = Decimal("0")
    exit_qty = Decimal("0")
    rows = conn.execute(
        "SELECT qty_signed, leg FROM assist_quick_fill WHERE intent_id=?",
        (intent,),
    )
    for row in rows:
        if row["leg"] is None:
            continue
        qty = abs(Decimal(str(row["qty_signed"])))
        if row["leg"] in _ENTRY:
            entry += qty
        elif row["leg"] in _EXIT:
            exit_qty += qty
    return entry, exit_qty


def _expected_phase(conn: sqlite3.Connection, intent: str, entry: Decimal, exit_qty: Decimal) -> str:
    attempts = list(conn.execute("SELECT leg, state FROM assist_quick_attempt WHERE intent_id=?", (intent,)))
    if not attempts:
        return "PLANNED"
    entry_rows = [row for row in attempts if row["leg"] in _ENTRY]
    entry_done = bool(entry_rows) and all(row["state"] == "TERMINAL" for row in entry_rows)
    all_done = all(row["state"] in {"TERMINAL", "ABORTED"} for row in attempts)
    open_qty = entry - exit_qty
    if entry_done and open_qty > 0:
        return "OPEN"
    if entry_done and open_qty <= 0 and all_done:
        return "FLAT"
    return "WORKING"


def _spec_exposure(
    planned_risk: Decimal,
    planned_qty: Decimal,
    entry: Decimal,
    exit_qty: Decimal,
    phase: str,
    *,
    overlay: bool = False,
    mode: str = "proportional",
) -> Decimal:
    """P3 oracle. Products, not the ledger helper.

    The plan is the larger product unless the filled product is larger.
    Proportional OPEN is the open share. This function does not call the ledger.
    """
    if phase == "FLAT":
        return Decimal("0")
    open_units = entry - exit_qty
    plan_product = planned_risk * planned_qty
    fill_product = planned_risk * entry
    if planned_qty == 0 or entry == 0 or plan_product >= fill_product:
        greater = planned_risk
    else:
        greater = fill_product / planned_qty
    if phase == "OPEN" and not overlay:
        if mode != "proportional" or planned_qty == 0:
            return planned_risk
        return planned_risk * open_units / planned_qty
    if phase == "PLANNED":
        return planned_risk
    return greater


def _assert_floor(conn: sqlite3.Connection, fp: str, planned_risk: Decimal, planned_qty: Decimal) -> None:
    entry, exit_qty = _raw_qty(conn, "intent-1")
    phase = _expected_phase(conn, "intent-1", entry, exit_qty)
    floor = _spec_exposure(planned_risk, planned_qty, entry, exit_qty, phase)
    item = _one(conn, fp)
    assert item.phase == phase
    assert item.exposure == floor
    assert item.exposure >= floor
    if phase != "FLAT":
        assert item.exposure > 0


def test_p3_exposure_never_below_i10_floor(tmp_path: Path) -> None:
    """P3. While the Quick is not flat, exposure stays on the I10 floor."""
    planned_qty = Decimal("8")
    planned_risk = Decimal("4")
    for index in range(PROPERTY_ITERS):
        rng = random.Random(PROPERTY_SEED + index)
        conn, fp = _account(tmp_path, f"p3-{index}.db")
        try:
            assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="8", risk="4", cap="100")).ok
            _assert_floor(conn, fp, planned_risk, planned_qty)
            _own(conn, fp, "55", client_id="cid-p3-entry", state="SENT", outcome=None)
            _assert_floor(conn, fp, planned_risk, planned_qty)
            book = ExchangeBook()
            entry = Decimal("0")
            trade_id = 10
            for _chunk in range(rng.randint(1, 3)):
                room = int(planned_qty - entry)
                if room <= 1:
                    break
                chunk = Decimal(rng.randint(1, room - 1))
                entry += chunk
                _trade(book, trade_id, str(chunk), order_id="55")
                trade_id += 1
                book.set_position(str(entry))
                assert _ingest(conn, fp, book).ok
                _assert_floor(conn, fp, planned_risk, planned_qty)
            if entry < 2:
                need = Decimal("2") - entry
                entry += need
                _trade(book, trade_id, str(need), order_id="55")
                trade_id += 1
                book.set_position(str(entry))
                assert _ingest(conn, fp, book).ok
                _assert_floor(conn, fp, planned_risk, planned_qty)
            conn.execute(
                """
                UPDATE assist_quick_attempt
                SET state='TERMINAL', terminal_outcome='FILLED', updated_at_ms=?
                WHERE client_order_id='cid-p3-entry'
                """,
                (WALL,),
            )
            conn.commit()
            _assert_floor(conn, fp, planned_risk, planned_qty)
            cut = Decimal(rng.randint(1, int(entry) - 1))
            _own(conn, fp, "56", leg="trim", client_id="cid-p3-trim")
            _trade(book, trade_id, str(-cut), order_id="56")
            book.set_position(str(entry - cut))
            assert _ingest(conn, fp, book).ok
            _assert_floor(conn, fp, planned_risk, planned_qty)
            held = _view(conn, fp, open_exposure="hold_planned")
            assert held.intents[0].phase == "OPEN"
            assert held.intents[0].exposure == planned_risk
        finally:
            conn.close()
    _p3_overlay_keeps_the_full_plan(tmp_path)


def _open_quarter(tmp_path: Path, name: str):
    """4U plan reduced to a 1 qty open. Proportional exposure would be 1U."""
    conn, fp = _account(tmp_path, name)
    assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="4", risk="4", cap="100")).ok
    _own(conn, fp, "55", client_id="cid-quarter")
    _own(conn, fp, "56", leg="trim", client_id="cid-quarter-trim")
    book = ExchangeBook()
    _trade(book, 1, "4", order_id="55")
    _trade(book, 2, "-3", order_id="56")
    book.set_position("1")
    assert _ingest(conn, fp, book).ok
    item = _one(conn, fp)
    assert item.phase == "OPEN"
    assert item.exposure == Decimal("1")
    return conn, fp, book


def _p3_overlay_keeps_the_full_plan(tmp_path: Path) -> None:
    """HOLD, unresolved, and contradicted keep the full plan, not the open fraction."""
    conn, fp, _book = _open_quarter(tmp_path, "p3-hold.db")
    try:
        set_intent_state(
            conn,
            intent_id="intent-1",
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            state="DETACHED",
            position_flat=False,
            now_ms=WALL,
        )
        held = _one(conn, fp)
        assert held.hold
        assert held.exposure == Decimal("4")
    finally:
        conn.close()

    conn, fp, _book = _open_quarter(tmp_path, "p3-pending.db")
    try:
        _plant(
            conn,
            fp,
            attempt_id="pend-1",
            client_id="cid-pend",
            leg="sl",
            state="SENT",
            dispatch=True,
        )
        pending = _one(conn, fp)
        assert pending.pending
        assert pending.exposure == Decimal("4")
    finally:
        conn.close()

    conn, fp, _book = _open_quarter(tmp_path, "p3-conflict.db")
    try:
        _plant(conn, fp, attempt_id="other-1", client_id="cid-other", leg="sl", state="SENT")
        with transaction(conn):
            clash = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="regular",
                exchange_id="55",
                attempt_id="other-1",
                intent_id="intent-1",
                role="created",
                now_ms=WALL,
            )
        assert clash == "conflict"
        contradicted = _one(conn, fp)
        assert contradicted.contradicted
        assert contradicted.exposure == Decimal("4")
    finally:
        conn.close()
    _p3_overfill_overlay_keeps_filled_risk(tmp_path)


def _p3_overfill_overlay_keeps_filled_risk(tmp_path: Path) -> None:
    """An overfilled contradicted plan keeps filled risk, not the bare plan."""
    conn, fp = _account(tmp_path, "p3-overfill.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="4", risk="4", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-over")
        book = ExchangeBook()
        _trade(book, 1, "8", order_id="55")
        book.set_position("8")
        assert _ingest(conn, fp, book).ok
        set_intent_state(
            conn,
            intent_id="intent-1",
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            state="DETACHED",
            position_flat=False,
            now_ms=WALL,
        )
        held = _one(conn, fp)
        assert held.hold
        assert held.exposure == Decimal("8")
        assert _spec_exposure(
            Decimal("4"), Decimal("4"), Decimal("8"), Decimal("0"), "OPEN", overlay=True
        ) == (Decimal("8"))
    finally:
        conn.close()
