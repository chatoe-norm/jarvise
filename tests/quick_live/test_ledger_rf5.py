"""RF5 regressions. Each test fails when its repro is reverted."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from tests.quick_live.test_ledger import VENUE, WALL, ExchangeBook, _account
from tests.quick_live.test_ledger_matrix import (
    _account_cap,
    _admit,
    _deal,
    _ingest,
    _own,
    _plans,
    _plant,
    _trade,
)

from jarvise_assist.quick_live.ledger import (
    Income,
    book_income,
    clear_external_ownership,
    external_confirm,
    project,
)
from jarvise_assist.quick_live.repo import attach_ref_in_tx
from jarvise_ingest.db import transaction

_ACK = WALL + 1_000


def _events(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event").fetchone()["n"])


def _intent(conn, fp: str, intent_id: str = "intent-1"):
    found = [
        item for item in project(conn, VENUE, fp, None, now_ms=_ACK).intents if item.intent_id == intent_id
    ]
    assert len(found) == 1, intent_id
    return found[0]


def test_h1_main_rebuy_before_clear_keeps_main_risk(tmp_path: Path) -> None:
    """Codex r9 HIGH 1. Main's rebuy before the ack is not given back to Quick.

    Clear writes nothing. Main's 9U stays priced, so ETH is refused at an
    account cap of 3U (Main 9 + headroom 1 + Quick 1 + proposal 1).
    """
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1", order_id="999")
        _trade(book, 13, "1", order_id="1000")
        book.set_position("1")
        book.risk_by_symbol["BTCUSDT"] = "9"
        assert _ingest(conn, fp, book).ok
        before = _events(conn)
        refused = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert refused.reason == "not_flat"
        assert _events(conn) == before
        held = _intent(conn, fp)
        assert held.contradicted
        assert held.open_qty == Decimal("1")
        assert project(conn, VENUE, fp, None, now_ms=_ACK).open_qty("BTCUSDT") == Decimal("0")
        eth = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=_account_cap("3"),
        )
        assert eth.reason == "account_cap"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_h1_round_trip_back_to_flat_still_refuses_clear(tmp_path: Path) -> None:
    """A Main buy after the hit still blocks clear once the book is flat again."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1", order_id="999")
        _trade(book, 13, "1", order_id="1000")
        _trade(book, 14, "-1", order_id="1001")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        before = _events(conn)
        refused = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert refused.reason == "external_after_hit"
        assert _events(conn) == before
        assert _intent(conn, fp).contradicted
    finally:
        conn.close()


def test_h1_late_preclear_fill_requarantines_without_reviving(tmp_path: Path) -> None:
    """Codex r9 HIGH 2. Fills from before the ack do not reopen the generation.

    Main's later funding stays off Quick's loss.
    """
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 15, "-1", order_id="999")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        cleared = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert cleared.ok, cleared.reason
        assert _intent(conn, fp).phase == "FLAT"
        _trade(book, 12, "0.5", order_id="55", time_ms=WALL)
        _trade(book, 13, "-0.5", order_id="998", time_ms=WALL)
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        revived = _intent(conn, fp)
        assert revived.phase == "FLAT"
        assert revived.open_qty == Decimal("0")
        assert revived.exposure == Decimal("0")
        assert revived.signed_qty == Decimal("0")
        view = project(conn, VENUE, fp, None, now_ms=_ACK)
        assert "BTCUSDT" in view.contradicted_symbols
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("main-fund", "-3", _ACK + 5_000, "BTCUSDT"),
            now_ms=_ACK + 5_000,
        ).ok
        charged = project(conn, VENUE, fp, None, now_ms=_ACK + 5_000)
        assert charged.gross_loss_usdt == Decimal("0")
        assert _intent(conn, fp).open_qty == Decimal("0")
    finally:
        conn.close()


def test_h1_new_fill_on_the_closed_generation_does_not_revive(tmp_path: Path) -> None:
    """A Quick fill after the ack re-quarantines the closed generation at zero."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1", order_id="999")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        ).ok
        _trade(book, 16, "1", order_id="55", time_ms=_ACK + 1_000)
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        closed = _intent(conn, fp)
        assert closed.phase == "FLAT"
        assert closed.open_qty == Decimal("0")
        assert closed.exposure == Decimal("0")
        assert "BTCUSDT" in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
    finally:
        conn.close()


def test_h1_partial_external_close_clears_only_once_flat(tmp_path: Path) -> None:
    """A partial owner sale is allocated (PR-5a). Only the close to flat is an ownership hit."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="1", risk="4", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-0.4", order_id="999")
        book.set_position("0.6")
        assert _ingest(conn, fp, book).ok
        before = _events(conn)
        refused = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        # Nothing to clear: no owner-first allocation was ambiguous.
        assert refused.reason == "not_contradicted"
        assert _events(conn) == before
        partial = _intent(conn, fp)
        assert not partial.contradicted
        assert partial.open_qty == Decimal("0.6")
        assert partial.exposure == Decimal("2.4")
        _trade(book, 13, "-0.6", order_id="998")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert _intent(conn, fp).contradicted
        cleared = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert cleared.ok, cleared.reason
        done = _intent(conn, fp)
        assert done.phase == "FLAT"
        assert done.open_qty == Decimal("0")
        assert done.exposure == Decimal("0")
        assert "BTCUSDT" not in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
    finally:
        conn.close()


def test_h1_short_external_close_can_clear_when_flat(tmp_path: Path) -> None:
    """A partial external buy of a short is allocated; the buy to flat is the clearable hit."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(side="short", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "-1", order_id="55")
        _trade(book, 12, "0.5", order_id="999")
        book.set_position("-0.5")
        assert _ingest(conn, fp, book).ok
        held = _intent(conn, fp)
        assert not held.external
        assert held.signed_qty == Decimal("-0.5")
        assert held.open_qty == Decimal("0.5")
        before = _events(conn)
        refused = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert refused.reason == "not_contradicted"
        assert _events(conn) == before
        _trade(book, 13, "0.5", order_id="998")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        cleared = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert cleared.ok, cleared.reason
        done = _intent(conn, fp)
        assert done.phase == "FLAT"
        assert done.open_qty == Decimal("0")
        assert done.exposure == Decimal("0")
        assert done.signed_qty == Decimal("0")
    finally:
        conn.close()


def test_h1_open_order_refuses_a_flat_clear(tmp_path: Path) -> None:
    """A flat position with an open regular or algo order does not clear."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1", order_id="999")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        book.orders.append({"symbol": "BTCUSDT", "orderId": "70"})
        before = _events(conn)
        regular = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert regular.reason == "open_orders"
        assert _events(conn) == before
        book.orders.clear()
        book.algos.append({"symbol": "BTCUSDT", "algoId": "71"})
        algo = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert algo.reason == "open_orders"
        assert _events(conn) == before
        book.algos.clear()
        assert clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        ).ok
    finally:
        conn.close()


def test_h1_clear_without_a_reader_writes_nothing(tmp_path: Path) -> None:
    """No fresh read means no ack."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1", order_id="999")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        before = _events(conn)
        refused = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
        )
        assert refused.reason == "reader_required"
        assert _events(conn) == before
        assert _intent(conn, fp).contradicted
    finally:
        conn.close()


def test_h2_planless_open_order_is_priced_as_main(tmp_path: Path) -> None:
    """Codex r9 HIGH 3. A ref with no plan does not hide a 9U order.

    ETH is refused at an account cap of 3U.
    """
    conn, fp = _account(tmp_path)
    try:
        _plant(
            conn,
            fp,
            attempt_id="legacy-1",
            client_id="cid-legacy",
            state="ACCEPTED_NOT_TERMINAL",
            order_id="55",
            intent="intent-legacy",
            dispatch=True,
        )
        book = ExchangeBook()
        book.orders = [{"symbol": "BTCUSDT", "orderId": "55", "risk_u": "9"}]
        book.set_position("0")
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=_account_cap("3"),
        )
        assert refused.reason == "account_cap"
        assert _plans(conn, "ETHUSDT") == 0
        view = project(conn, VENUE, fp, None, now_ms=WALL)
        assert ("BTCUSDT", "55") not in view.quick_orders
        assert view.quick_exposure == Decimal("0")
    finally:
        conn.close()


def test_h2_planless_order_without_risk_is_unpriced(tmp_path: Path) -> None:
    """A plan-less order with no risk_u is Main's missing price, not a Quick skip."""
    conn, fp = _account(tmp_path)
    try:
        _plant(
            conn,
            fp,
            attempt_id="legacy-1",
            client_id="cid-legacy",
            state="ACCEPTED_NOT_TERMINAL",
            order_id="55",
            intent="intent-legacy",
            dispatch=True,
        )
        book = ExchangeBook()
        book.orders = [{"symbol": "BTCUSDT", "orderId": "55"}]
        book.set_position("0")
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=_account_cap("3"),
        )
        assert refused.reason == "main_unpriced"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_h3_ref_conflict_on_a_flat_exchange_is_a_position_mismatch(tmp_path: Path) -> None:
    """A ref conflict does not use the external flat exemption."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        _trade(book, 10, "1", order_id="55")
        book.set_position("0")
        assert _admit(conn, book, fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        assert _ingest(conn, fp, book).ok
        conn.execute(
            """
            UPDATE assist_quick_fill
            SET intent_id='intent-1', attempt_id='att-BTCUSDT-55', leg='entry'
            WHERE trade_id=10 AND intent_id IS NULL
            """
        )
        conn.commit()
        conn.execute(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
                client_order_id, state, terminal_outcome, planned_slot, planned_used,
                exchange_order_id, created_at_ms, updated_at_ms
            ) VALUES (
                'other-1','intent-1',?,?, 'BTCUSDT','sl',0,0,'cid-other','TERMINAL','REJECTED',
                NULL,0,NULL,?,?
            )
            """,
            (VENUE, fp, WALL, WALL),
        )
        conn.commit()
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
        owned = _intent(conn, fp)
        assert owned.contradicted
        assert owned.ref_conflict
        assert owned.external is False
        assert owned.open_qty == Decimal("1")
        opened = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert opened.reason == "position_mismatch"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_row_65_third_symbol_prices_main_order_with_the_same_id(tmp_path: Path) -> None:
    """Codex r9 LOW. BTC's Quick order 55 does not hide Main's ETH order 55.

    SOL is the admitted symbol, so neither order is the one being opened.
    """
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-btc")
        book = ExchangeBook()
        book.set_position("0", symbol="BTCUSDT")
        book.orders = [{"symbol": "ETHUSDT", "orderId": "55", "risk_u": "9"}]
        refused = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", cap="100"),
            settings=_account_cap("3"),
        )
        assert refused.reason == "account_cap"
        assert _plans(conn, "SOLUSDT") == 0
    finally:
        conn.close()
