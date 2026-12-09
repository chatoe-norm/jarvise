"""Fact-store primitives: projection, attribution, quarantine, and admission."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from tests.quick_live.support import attempt
from tests.quick_live.test_ledger import (
    SERVER,
    VENUE,
    WALL,
    ExchangeBook,
    _account,
    _admit,
    _attach_order,
    _proposal,
    use_day_cap,
)

from jarvise_assist.quick_live.ledger import (
    build_ledger_settings,
    ingest_fills,
    project,
    repair_ledger,
)
from jarvise_assist.quick_live.reader import _trade as map_trade
from jarvise_assist.quick_live.repo import attach_ref_in_tx, record_attempt
from jarvise_ingest.db import transaction

MONO = 5_000_000


@dataclass
class _Side:
    symbol: str
    position_amt: Decimal
    update_time_ms: int | None
    position_side: str = "BOTH"


def _view(conn: sqlite3.Connection, fp: str, **kwargs: object):
    settings = replace(build_ledger_settings(), **kwargs) if kwargs else None
    return project(conn, VENUE, fp, settings)


def test_open_exposure_follows_qty_unless_hold_planned(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="2")).ok
        _attach_order(conn, fp, "55")
        book = ExchangeBook()
        book.add_trade(9, "0.25", order_id="55", pnl="0", commission="0")
        book.set_position("0.25")
        assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL).ok
        view = _view(conn, fp)
        assert view.intents[0].phase == "OPEN"
        assert view.quick_exposure == Decimal("0.5")
        held = _view(conn, fp, open_exposure="hold_planned")
        assert held.quick_exposure == Decimal("2")
    finally:
        conn.close()


def test_regular_ref_attributes_and_an_algo_id_does_not(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _attach_order(conn, fp, "55")
        _attach_order(conn, fp, "algo:99", intent="intent-sl", client_id="cid-sl", leg="sl")
        book = ExchangeBook()
        book.add_trade(3, "1", order_id="55", pnl="0", commission="0")
        book.add_trade(4, "1", order_id="99", pnl="0", commission="0")
        book.set_position("2")
        assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL).ok
        rows = {
            int(row["trade_id"]): row["intent_id"]
            for row in conn.execute("SELECT trade_id, intent_id FROM assist_quick_fill")
        }
        assert rows[3] == "intent-1"
        assert rows[4] is None
    finally:
        conn.close()


def test_attach_ref_is_idempotent_until_a_second_attempt_claims_it(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        _attach_order(conn, fp, None, intent="intent-a", client_id="cid-a")
        _attach_order(conn, fp, None, intent="intent-b", client_id="cid-b")
        first_id = conn.execute(
            "SELECT attempt_id FROM assist_quick_attempt WHERE intent_id='intent-a'"
        ).fetchone()["attempt_id"]
        second_id = conn.execute(
            "SELECT attempt_id FROM assist_quick_attempt WHERE intent_id='intent-b'"
        ).fetchone()["attempt_id"]
        with transaction(conn):
            first = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="regular",
                exchange_id="55",
                attempt_id=str(first_id),
                intent_id="intent-a",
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
                attempt_id=str(first_id),
                intent_id="intent-a",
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
                attempt_id=str(second_id),
                intent_id="intent-b",
                role="created",
                now_ms=WALL,
            )
        assert first == "ok" and again == "ok" and clash == "conflict"
        stored = conn.execute("SELECT attempt_id FROM assist_quick_order_ref").fetchone()
        assert stored["attempt_id"] == first_id
        event = conn.execute("SELECT kind FROM assist_quick_event WHERE kind='contradiction'").fetchone()
        assert event is not None
    finally:
        conn.close()


def test_unresolved_attempt_blocks_every_symbol_until_the_scope_narrows(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        recorded = record_attempt(
            conn,
            attempt(account_fp=fp, attempt_id="sent-1", client_order_id="cid-sent", venue=VENUE, epoch=1),
            signed=b"signed:body",
            signed_ts_ms=WALL,
            recv_window_ms=5000,
            now_wall_ms=WALL,
            now_mono_ms=MONO,
        )
        assert recorded.ok
        blocked = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth"),
        )
        assert blocked.reason == "unresolved_attempt"
        scoped = replace(build_ledger_settings(), unresolved_scope="symbol")
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth"),
            settings=scoped,
        ).ok
    finally:
        conn.close()


def test_hedge_mode_refuses_before_a_flat_book_would_admit(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.positions = [_Side("ETHUSDT", Decimal("0"), SERVER, "LONG")]
        assert _admit(conn, book, fp).reason == "hedge_mode"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent_plan").fetchone()["n"] == 0
    finally:
        conn.close()


def test_mismatch_commits_the_fill_and_not_the_plan(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.add_trade(1, "1")
        book.set_position("2")
        refused = _admit(conn, book, fp)
        assert refused.reason == "position_mismatch"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent_plan").fetchone()["n"] == 0
        assert conn.execute("SELECT holder_id FROM assist_quick_lease").fetchone() is None
    finally:
        conn.close()


def test_incomplete_fee_blocks_only_an_attributed_fill(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="1", cap="10")).ok
        _attach_order(conn, fp, "55")
        book = ExchangeBook()
        book.add_trade(9, "1", order_id="55", pnl="0", commission="1", asset="")
        book.set_position("1")
        assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL).ok
        assert _view(conn, fp).fee_incomplete is True
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth", risk="1", cap="10"),
        )
        assert refused.reason == "fee_incomplete"
    finally:
        conn.close()

    other, other_fp = _account(tmp_path, "main-fee.db")
    try:
        book = ExchangeBook()
        book.add_trade(2, "0", order_id="8", pnl="0", commission="1", asset="")
        book.set_position("0")
        assert _admit(other, book, other_fp).ok
    finally:
        other.close()


def test_bnb_commission_without_a_price_fails_closed(tmp_path: Path) -> None:
    """A Quick fill paid in BNB with no asset_price is fee_incomplete. No pricing is added."""
    mapped = map_trade(
        {
            "id": 9,
            "side": "BUY",
            "qty": "1",
            "time": WALL,
            "orderId": "55",
            "realizedPnl": "0",
            "commission": "0.001",
            "commissionAsset": "BNB",
        }
    )
    assert mapped["commissionAsset"] == "BNB"
    assert "asset_price" not in mapped
    conn, fp = _account(tmp_path, "bnb-fee.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="1", cap="10")).ok
        _attach_order(conn, fp, "55")
        book = ExchangeBook()
        book.add_trade(9, "1", order_id="55", pnl="0", commission="0.001", asset="BNB")
        book.set_position("1")
        assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL).ok
        assert _view(conn, fp).fee_incomplete is True
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth", risk="1", cap="10"),
        )
        assert refused.reason == "fee_incomplete"
    finally:
        conn.close()


def test_funding_counts_while_a_quick_is_open(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="1", cap="1.5")).ok
        _attach_order(conn, fp, "55")
        book = ExchangeBook()
        book.add_trade(9, "1", order_id="55", pnl="0", commission="0")
        book.set_position("1")
        book.incomes = [
            {
                "symbol": "BTCUSDT",
                "incomeType": "FUNDING_FEE",
                "tranId": "7",
                "income": "-0.6",
                "time": SERVER,
            }
        ]
        assert repair_ledger(
            conn, venue=VENUE, account_fp=fp, symbols=("BTCUSDT",), reader=book, now_ms=WALL
        ).ok
        assert _view(conn, fp).gross_loss_usdt == Decimal("0.6")
        use_day_cap(conn, "2", concurrent="2")
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth", risk="1", cap="1.5"),
        )
        assert refused.reason == "day_cap"
    finally:
        conn.close()


def test_generation_start_is_the_bound_trade_id(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.add_trade(4, "0", order_id="1", pnl="0", commission="0")
        book.set_position("0")
        assert _admit(conn, book, fp).ok
        start = conn.execute("SELECT generation_start_trade_id FROM assist_quick_intent_plan").fetchone()
        assert int(start["generation_start_trade_id"]) == 4
        _attach_order(conn, fp, "55")
        book.add_trade(5, "1", order_id="55", pnl="0", commission="0")
        book.set_position("1")
        assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL).ok
        owned = {
            int(row["trade_id"]): row["intent_id"]
            for row in conn.execute("SELECT trade_id, intent_id FROM assist_quick_fill")
        }
        assert owned[4] is None
        assert owned[5] == "intent-1"
    finally:
        conn.close()


def test_partial_exit_does_not_quarantine(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _attach_order(conn, fp, "55", leg="entry")
        _attach_order(conn, fp, "56", intent="intent-1", client_id="cid-sl", leg="sl")
        book = ExchangeBook()
        book.add_trade(9, "1", order_id="55", pnl="0", commission="0")
        book.add_trade(10, "-0.4", order_id="56", pnl="0", commission="0")
        book.set_position("0.6")
        assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL).ok
        view = _view(conn, fp)
        assert view.intents[0].contradicted is False
        assert view.intents[0].open_qty == Decimal("0.6")
        assert view.quick_exposure == Decimal("0.6")
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='quarantine_on'"
            ).fetchone()["n"]
            == 0
        )
    finally:
        conn.close()


def test_external_flat_quarantines_the_symbol_without_a_position_mismatch(tmp_path: Path) -> None:
    """An external close to flat is an ownership hit, not an account-wide mismatch."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _attach_order(conn, fp, "55")
        book = ExchangeBook()
        book.add_trade(9, "1", order_id="55", pnl="0", commission="0")
        book.add_trade(10, "-1", order_id="999", pnl="0", commission="0")
        book.set_position("0")
        result = ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL)
        assert result.ok and result.reason == "ingested"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 2
        view = project(conn, VENUE, fp, None, now_ms=WALL)
        assert "BTCUSDT" in view.contradicted_symbols
        assert view.intents[0].open_qty == Decimal("1")
    finally:
        conn.close()


def test_derived_quarantine_clears_when_the_latch_is_stale(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        conn.execute(
            """
            INSERT INTO assist_quick_event (
                intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
            ) VALUES ('intent-1', NULL, ?, 'BTCUSDT', 'quarantine_on', NULL, NULL, ?)
            """,
            (VENUE, WALL),
        )
        conn.commit()
        assert repair_ledger(
            conn, venue=VENUE, account_fp=fp, symbols=("BTCUSDT",), reader=ExchangeBook(), now_ms=WALL
        ).ok
        kinds = [
            row["kind"]
            for row in conn.execute(
                "SELECT kind FROM assist_quick_event WHERE intent_id='intent-1' ORDER BY id"
            )
        ]
        assert kinds == ["quarantine_on", "quarantine_off"]
    finally:
        conn.close()


def test_repair_attaches_a_sent_order_and_defers_a_miss(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        assert record_attempt(
            conn,
            attempt(account_fp=fp, attempt_id="sent-1", client_order_id="cid-sent", venue=VENUE, epoch=1),
            signed=b"signed:body",
            signed_ts_ms=WALL,
            recv_window_ms=5000,
            now_wall_ms=WALL,
            now_mono_ms=MONO,
        ).ok
        found = ExchangeBook()
        found.orders_by_client[("BTCUSDT", "cid-sent")] = {"orderId": 77, "status": "FILLED"}
        assert (
            repair_ledger(
                conn, venue=VENUE, account_fp=fp, symbols=("BTCUSDT",), reader=found, now_ms=WALL
            ).reason
            == "repaired"
        )
        ref = conn.execute("SELECT exchange_id FROM assist_quick_order_ref").fetchone()
        assert ref["exchange_id"] == "77"
        state = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='sent-1'").fetchone()
        assert state["state"] == "TERMINAL"
    finally:
        conn.close()

    missing, missing_fp = _account(tmp_path, "miss.db")
    try:
        assert _admit(missing, ExchangeBook(), missing_fp).ok
        assert record_attempt(
            missing,
            attempt(
                account_fp=missing_fp,
                attempt_id="sent-1",
                client_order_id="cid-sent",
                venue=VENUE,
                epoch=1,
            ),
            signed=b"signed:body",
            signed_ts_ms=WALL,
            recv_window_ms=5000,
            now_wall_ms=WALL,
            now_mono_ms=MONO,
        ).ok
        book = ExchangeBook()
        assert (
            repair_ledger(
                missing, venue=VENUE, account_fp=missing_fp, symbols=("BTCUSDT",), reader=book, now_ms=WALL
            ).reason
            == "pending"
        )
        assert book.calls.count("query_order") == 1
        again = ExchangeBook()
        assert (
            repair_ledger(
                missing, venue=VENUE, account_fp=missing_fp, symbols=("BTCUSDT",), reader=again, now_ms=WALL
            ).reason
            == "pending"
        )
        assert again.calls.count("query_order") == 0
    finally:
        missing.close()
