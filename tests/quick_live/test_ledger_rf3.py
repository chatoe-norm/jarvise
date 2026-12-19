"""RF3 regressions. Each test can fail when its repro is reverted."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from tests.quick_live.support import NEW_TRADE_FP
from tests.quick_live.test_ledger import SERVER, VENUE, WALL, ExchangeBook, _account
from tests.quick_live.test_ledger_matrix import (
    _account_cap,
    _admit,
    _deal,
    _ingest,
    _own,
    _plans,
    _plant,
    _repair,
    _trade,
)
from tests.quick_live.test_ledger_matrix_rest import _spec_exposure
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.quick_live import ledger as ledger_mod
from jarvise_assist.quick_live.ledger import (
    algo_child_confirm,
    build_ledger_settings,
    clear_algo_child_conflict,
    clear_external_ownership,
    external_confirm,
    ingest_fills,
    project,
)
from jarvise_assist.quick_live.repo import attach_ref_in_tx
from jarvise_ingest.db import open_db, transaction

runner = CliRunner()
_SETTLE_MS = 300_000


def _flat_ops(conn) -> list[str]:
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE kind='generation_flat'
        ORDER BY id
        """
    ).fetchall()
    return [str(_detail(row["detail_json"]).get("op")) for row in rows]


def _detail(raw: object) -> dict[str, object]:
    parsed = json.loads(str(raw))
    assert isinstance(parsed, dict)
    return parsed


def test_f1_external_close_to_flat_then_clear_admits(tmp_path: Path) -> None:
    """F1. An acknowledged external close stays unattributed until the fill is linked.

    Clear leaves the reducing fill without an intent. The next entry is
    ``fill_evidence_missing`` until that link. A quarantined mismatch still
    refuses only the symbol when the quarantine scope is the symbol.
    """
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade_close(book)
        assert _ingest(conn, fp, book).ok
        assert _stored_intent(conn, 12) is None
        view = project(conn, VENUE, fp, None, now_ms=WALL)
        assert "BTCUSDT" in view.contradicted_symbols
        assert view.gross_loss_usdt == Decimal("0")
        assert view.intents[0].open_qty == Decimal("1")
        opened = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert opened.ok
        assert opened.reason != "position_mismatch"
        same = _admit(
            conn,
            book,
            fp,
            holder="entry-again",
            proposal=_deal("intent-again", cap="100"),
        )
        assert same.reason == "exposure_quarantine"
        wrong = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm="clear-external:ETHUSDT",
            now_ms=WALL,
        )
        assert wrong.reason == "confirm"
        cleared = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=WALL,
            reader=book,
        )
        assert cleared.ok
        settle = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind='external_settle'"
        ).fetchone()
        assert settle is not None
        detail = _detail(settle["detail_json"])
        assert detail["op"] == "external_settle"
        assert detail["confirm"] == "clear-external:BTCUSDT"
        assert detail["account_fp"] == fp
        assert detail["known_trade_ids"] == [11, 12]
        assert "closed_qty" not in detail
        again = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=WALL,
            reader=book,
        )
        assert again.reason == "already_cleared"
        assert again.ok is False
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='external_settle'"
            ).fetchone()["n"]
            == 1
        )
        settled = project(conn, VENUE, fp, None, now_ms=WALL)
        quick = next(item for item in settled.intents if item.intent_id == "intent-1")
        assert quick.phase == "FLAT"
        assert quick.open_qty == Decimal("0")
        assert "BTCUSDT" not in settled.contradicted_symbols
        assert settled.gross_loss_usdt == Decimal("0")
        assert _stored_intent(conn, 12) is None
        blocked = _admit(
            conn,
            book,
            fp,
            holder="entry-1",
            proposal=_deal("intent-next", cap="100"),
        )
        assert blocked.reason == "policy_invalid"
        assert blocked.detail == "fill_evidence_missing"
        conn.execute(
            """
            UPDATE assist_quick_fill
            SET intent_id='intent-1', leg='close'
            WHERE trade_id=12 AND intent_id IS NULL
            """
        )
        conn.commit()
        nxt = _admit(
            conn,
            book,
            fp,
            holder="entry-1",
            proposal=_deal("intent-next", cap="100"),
        )
        assert nxt.ok, nxt.reason
    finally:
        conn.close()


def test_f1_quarantine_scope_account_refuses_every_symbol(tmp_path: Path) -> None:
    """F1. Account scope still refuses other symbols, and the reason is the quarantine."""
    conn, fp = _account(tmp_path, "scope.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade_close(book)
        assert _ingest(conn, fp, book).ok
        scoped = replace(build_ledger_settings(), quarantine_scope="account")
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=scoped,
        )
        assert refused.reason == "exposure_quarantine"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_h1_partial_external_reduce_stays_quarantined(tmp_path: Path) -> None:
    """H1. A partial external reduce is allocated to the bot (PR-5a); clear has nothing to do.

    The bot's share of that trade's realised loss counts as the bot's. A reduce
    that cannot be placed (flat, through zero, an unresolved reducing attempt)
    is still the old ownership hit: see the close-to-flat and flip fixtures.
    """
    conn, fp = _account(tmp_path, "partial.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="1", risk="4", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-0.5", order_id="999", pnl="-3")
        book.set_position("0.5")
        assert _ingest(conn, fp, book).ok
        # The whole reduce came out of the bot's quantity (owner held none), so the whole -3.
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("3")
        before = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event").fetchone()["n"]
        refused = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=WALL,
            reader=book,
        )
        assert refused.reason == "not_contradicted"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event").fetchone()["n"] == before
        item = project(conn, VENUE, fp, None, now_ms=WALL).intents[0]
        assert item.open_qty == Decimal("0.5")
        assert item.phase == "OPEN"
        assert not item.contradicted
        # Risk follows the bot's remaining half (proportional open exposure).
        assert item.exposure == Decimal("2.0")
        assert _stored_intent(conn, 12) is None
    finally:
        conn.close()


def test_high_equal_qty_close_reopen_rebinds_before_caps(tmp_path: Path) -> None:
    """Codex r7 HIGH 1. Equal qty with a new updateTime is retried, then the caps see it."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "88", leg="trim", client_id="cid-trim")
        book = ExchangeBook()
        _trade(book, 10, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        fired = {"n": 0}

        def _mutate(symbol: str | None) -> None:
            if symbol is not None or fired["n"]:
                return
            fired["n"] = 1
            _trade(book, 11, "-1", order_id="88", pnl="-3")
            _trade(book, 12, "1", order_id="999")
            book.set_position("1", update_ms=SERVER + 1)
            book.risk_by_symbol["BTCUSDT"] = "9"

        book.on_position = _mutate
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
        assert fired["n"] == 1
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("3")
        assert _plans(conn, "ETHUSDT") == 0
        assert _stored_intent(conn, 12) is None
    finally:
        conn.close()


def test_high_stuck_version_gap_refuses_before_caps(tmp_path: Path) -> None:
    """A version that never matches refuses before a roomy cap can admit."""
    conn, fp = _account(tmp_path, "stuck.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 10, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        clock = {"ms": SERVER}

        def _bump(symbol: str | None) -> None:
            if symbol is not None:
                return
            clock["ms"] += 1
            book.set_position("1", update_ms=clock["ms"])

        book.on_position = _bump
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert refused.reason == "position_disagreement"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_high_external_clear_is_scoped_to_the_account(tmp_path: Path) -> None:
    """Codex r7 HIGH 2. Clearing one account does not release the other account's symbol."""
    conn, fp_a = _account(tmp_path)
    fp_b = NEW_TRADE_FP
    try:
        assert _admit(conn, ExchangeBook(), fp_a, proposal=_deal(cap="100")).ok
        assert _admit(
            conn,
            ExchangeBook(),
            fp_b,
            holder="entry-b",
            proposal=_deal("intent-b", cap="100"),
        ).ok
        _own(conn, fp_a, "55", client_id="cid-a")
        _own(conn, fp_b, "65", client_id="cid-b", intent="intent-b")
        book_a = ExchangeBook()
        book_b = ExchangeBook()
        _trade(book_a, 1001, "1", order_id="55")
        _trade(book_a, 1002, "-1", order_id="999")
        book_a.set_position("0")
        _trade(book_b, 11, "1", order_id="65")
        _trade(book_b, 12, "-1", order_id="997")
        _trade(book_b, 13, "1", order_id="996")
        book_b.set_position("1")
        book_b.risk_by_symbol["BTCUSDT"] = "9"
        assert _ingest(conn, fp_a, book_a).ok
        assert ingest_fills(
            conn, venue=VENUE, account_fp=fp_b, symbol="BTCUSDT", reader=book_b, now_ms=WALL
        ).ok
        before = project(conn, VENUE, fp_b, None, now_ms=WALL)
        assert "BTCUSDT" in before.contradicted_symbols
        assert before.open_qty("BTCUSDT") == Decimal("0")
        assert clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp_a,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=WALL,
            reader=book_a,
        ).ok
        after = project(conn, VENUE, fp_b, None, now_ms=WALL)
        assert "BTCUSDT" in after.contradicted_symbols
        assert after.open_qty("BTCUSDT") == Decimal("0")
        assert "BTCUSDT" not in project(conn, VENUE, fp_a, None, now_ms=WALL).contradicted_symbols
    finally:
        conn.close()


def test_medium_main_round_trip_before_quick_does_not_quarantine(tmp_path: Path) -> None:
    """Codex r7 MEDIUM. Main's round trip inside this generation does not quarantine Quick.

    Admit first, then Main's round trip, then Quick's entry. Both Main fills are
    inside the generation boundary. A check against the final quantity treats
    that round trip as Quick's and quarantines the symbol.
    """
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        book = ExchangeBook()
        _trade(book, 1, "-1", order_id="999")
        _trade(book, 2, "1", order_id="998")
        _own(conn, fp, "55", client_id="cid-entry")
        _trade(book, 3, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        view = project(conn, VENUE, fp, None, now_ms=WALL)
        assert "BTCUSDT" not in view.contradicted_symbols
        assert view.intents[0].phase == "OPEN"
        assert view.intents[0].open_qty == Decimal("1")
    finally:
        conn.close()


def test_medium_losses_complete_needs_a_floor_read(tmp_path: Path) -> None:
    """Claude r9 MEDIUM 2. The clock alone does not mark losses complete."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "88", leg="trim", client_id="cid-trim")
        book = ExchangeBook()
        _trade(book, 100, "1", order_id="55")
        _trade(book, 105, "-1", order_id="88")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert "losses_complete" not in _flat_ops(conn)
        later = WALL + _SETTLE_MS
        settings = build_ledger_settings()
        with ledger_mod._ledger_tx(conn, settings):
            view = project(conn, VENUE, fp, settings, now_ms=later)
            ledger_mod._note_generation_flat(
                conn,
                view,
                settings,
                venue=VENUE,
                now_ms=later,
                floor_symbols=frozenset(),
                read_symbols=frozenset({"BTCUSDT"}),
            )
        assert "losses_complete" not in _flat_ops(conn)
        with ledger_mod._ledger_tx(conn, settings):
            view = project(conn, VENUE, fp, settings, now_ms=later)
            ledger_mod._note_generation_flat(
                conn,
                view,
                settings,
                venue=VENUE,
                now_ms=later,
                floor_symbols=frozenset({"BTCUSDT"}),
                read_symbols=frozenset({"BTCUSDT"}),
            )
        assert _flat_ops(conn).count("losses_complete") == 1
    finally:
        conn.close()


def test_low_projection_memo_drops_rolled_back_fill_updates(tmp_path: Path) -> None:
    """Codex r7 LOW. Rolling back price or attribution does not keep the cached view."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        book.add_trade(10, "1", order_id="55", commission="1", asset="BNB")
        book.add_trade(11, "1", order_id="999")
        book.set_position("2")
        assert _ingest(conn, fp, book).ok
        assert project(conn, VENUE, fp, None, now_ms=WALL).fee_incomplete
        settings = build_ledger_settings()
        with ledger_mod._ledger_tx(conn, settings):
            conn.execute("SAVEPOINT probe")
            conn.execute(
                """
                UPDATE assist_quick_fill SET asset_price='2'
                WHERE trade_id=10 AND asset_price IS NULL
                """
            )
            assert project(conn, VENUE, fp, settings, now_ms=WALL).fee_incomplete is False
            conn.execute("ROLLBACK TO probe")
            assert project(conn, VENUE, fp, settings, now_ms=WALL).fee_incomplete
            conn.execute("SAVEPOINT attr")
            before = project(conn, VENUE, fp, settings, now_ms=WALL).intents[0].open_qty
            conn.execute(
                """
                UPDATE assist_quick_fill
                SET intent_id='intent-1', attempt_id='att-BTCUSDT-55', leg='entry'
                WHERE trade_id=11 AND intent_id IS NULL
                """
            )
            assert project(conn, VENUE, fp, settings, now_ms=WALL).intents[0].open_qty == before + Decimal(
                "1"
            )
            conn.execute("ROLLBACK TO attr")
            assert project(conn, VENUE, fp, settings, now_ms=WALL).intents[0].open_qty == before
    finally:
        conn.close()


def test_low_child_that_never_trades_is_attached(tmp_path: Path) -> None:
    """An executed child with no unknown order in the prefix is attached."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        book = ExchangeBook()
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "actualOrderId": "123",
            "algoStatus": "FINISHED",
        }
        assert _repair(conn, fp, book).ok
        child = conn.execute(
            "SELECT exchange_id FROM assist_quick_order_ref WHERE role='algo_child'"
        ).fetchone()
        assert child is not None and child["exchange_id"] == "123"
    finally:
        conn.close()


def test_low_resting_child_is_not_unexplained(tmp_path: Path) -> None:
    """A child that is not executed is attached even when it has not traded."""
    conn, fp = _account(tmp_path, "resting.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        book = ExchangeBook()
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "actualOrderId": "123",
            "algoStatus": "NEW",
        }
        assert _repair(conn, fp, book).ok
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_order_ref WHERE exchange_id='123'"
            ).fetchone()["n"]
            == 1
        )
    finally:
        conn.close()


def test_low_owner_can_clear_an_algo_child_conflict(tmp_path: Path) -> None:
    """A permanent algo-child conflict clears only with the exact confirm, once."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT")
        _plant(conn, fp, attempt_id="other-1", client_id="cid-other", state="SENT")
        with transaction(conn):
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="algo",
                    exchange_id="77",
                    attempt_id="sl-1",
                    intent_id="intent-1",
                    role="created",
                    now_ms=WALL,
                )
                == "ok"
            )
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="regular",
                    exchange_id="88",
                    attempt_id="other-1",
                    intent_id="intent-1",
                    role="created",
                    now_ms=WALL,
                )
                == "ok"
            )
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="regular",
                    exchange_id="88",
                    attempt_id="sl-1",
                    intent_id="intent-1",
                    role="algo_child",
                    now_ms=WALL,
                    parent_exchange_id="77",
                )
                == "conflict"
            )
        assert project(conn, VENUE, fp, None, now_ms=WALL).intents[0].contradicted
        wrong = clear_algo_child_conflict(
            conn,
            attempt_id="sl-1",
            exchange_id="88",
            confirm="clear-algo-child:sl-1:99",
            now_ms=WALL,
        )
        assert wrong.reason == "confirm"
        assert (
            conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='owner_clear'").fetchone()[
                "n"
            ]
            == 0
        )
        assert "retry" not in clear_algo_child_conflict.__code__.co_varnames
        cleared = clear_algo_child_conflict(
            conn,
            attempt_id="sl-1",
            exchange_id="88",
            confirm=algo_child_confirm("sl-1", "88"),
            now_ms=WALL,
        )
        assert cleared.ok
        assert project(conn, VENUE, fp, None, now_ms=WALL).intents[0].contradicted is False
        owner = conn.execute(
            "SELECT attempt_id FROM assist_quick_order_ref WHERE exchange_id='88'"
        ).fetchone()
        assert owner is not None and owner["attempt_id"] == "other-1"
        again = clear_algo_child_conflict(
            conn,
            attempt_id="sl-1",
            exchange_id="88",
            confirm=algo_child_confirm("sl-1", "88"),
            now_ms=WALL,
        )
        assert again.ok
        assert (
            conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='owner_clear'").fetchone()[
                "n"
            ]
            == 1
        )
    finally:
        conn.close()


def test_low_parent_query_keeps_only_the_latest_rows(tmp_path: Path) -> None:
    """Parent-query audit rows stop at the keep setting. The mark still moves."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        book = ExchangeBook()
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "algoStatus": "NEW",
        }
        assert _repair(conn, fp, book).ok
        assert _repair(conn, fp, book, now_ms=WALL + 60_000).ok
        assert _repair(conn, fp, book, now_ms=WALL + 120_000).ok
        assert _parent_events(conn) == 1
        mark = conn.execute("SELECT next_ms FROM assist_quick_parent_mark").fetchone()
        assert mark is not None and int(mark["next_ms"]) == WALL + 120_000 + 60_000
    finally:
        conn.close()
    conn, fp = _account(tmp_path, "keep2.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        book = ExchangeBook()
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "algoStatus": "NEW",
        }
        settings = replace(build_ledger_settings(), parent_query_keep=2)
        assert _repair(conn, fp, book, settings=settings).ok
        assert _repair(conn, fp, book, now_ms=WALL + 60_000, settings=settings).ok
        assert _repair(conn, fp, book, now_ms=WALL + 120_000, settings=settings).ok
        assert _parent_events(conn) == 2
    finally:
        conn.close()


def test_low_clear_external_refuses_an_ambiguous_account(tmp_path: Path) -> None:
    """Two accounts on one symbol need an explicit account. The newest plan is not assumed."""
    conn, fp_a = _account(tmp_path)
    fp_b = NEW_TRADE_FP
    db = tmp_path / "quick.db"
    try:
        assert _admit(conn, ExchangeBook(), fp_a, proposal=_deal(cap="100")).ok
        assert _admit(conn, ExchangeBook(), fp_b, holder="entry-b", proposal=_deal("intent-b", cap="100")).ok
        _own(conn, fp_a, "55", client_id="cid-a")
        _own(conn, fp_b, "65", client_id="cid-b", intent="intent-b")
        book_a = ExchangeBook()
        book_b = ExchangeBook()
        _trade(book_a, 11, "1", order_id="55")
        _trade(book_a, 12, "-1", order_id="999")
        _trade(book_a, 13, "1", order_id="998")
        book_a.set_position("1")
        _trade(book_b, 11, "1", order_id="65")
        _trade(book_b, 12, "-1", order_id="997")
        _trade(book_b, 13, "1", order_id="996")
        book_b.set_position("1")
        assert _ingest(conn, fp_a, book_a).ok
        assert ingest_fills(
            conn, venue=VENUE, account_fp=fp_b, symbol="BTCUSDT", reader=book_b, now_ms=WALL
        ).ok
    finally:
        conn.close()
    ambiguous = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            VENUE,
            "--symbol",
            "BTCUSDT",
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(db),
        ],
    )
    assert ambiguous.exit_code == 2
    assert json.loads(ambiguous.stdout)["reason"] == "ambiguous"
    conn = open_db(db)
    try:
        assert "BTCUSDT" in project(conn, VENUE, fp_a, None, now_ms=WALL).contradicted_symbols
        assert "BTCUSDT" in project(conn, VENUE, fp_b, None, now_ms=WALL).contradicted_symbols
    finally:
        conn.close()
    chosen = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            VENUE,
            "--symbol",
            "BTCUSDT",
            "--account-fp",
            fp_a,
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(db),
        ],
    )
    assert chosen.exit_code == 2, chosen.stdout
    assert json.loads(chosen.stdout)["reason"] == "reader_unavailable"
    assert fp_a not in chosen.stdout
    conn = open_db(db)
    try:
        assert "BTCUSDT" in project(conn, VENUE, fp_a, None, now_ms=WALL).contradicted_symbols
        assert "BTCUSDT" in project(conn, VENUE, fp_b, None, now_ms=WALL).contradicted_symbols
    finally:
        conn.close()


def test_flat_seen_restarts_after_a_working_gap(tmp_path: Path) -> None:
    """A flat episode that leaves and returns starts its settle window again."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "88", leg="trim", client_id="cid-trim")
        book = ExchangeBook()
        _trade(book, 100, "1", order_id="55")
        _trade(book, 105, "-1", order_id="88")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        _plant(
            conn,
            fp,
            attempt_id="sl-1",
            client_id="cid-sl",
            leg="sl",
            state="TERMINAL",
            outcome="FILLED",
        )
        _plant(
            conn,
            fp,
            attempt_id="other-1",
            client_id="cid-other",
            state="TERMINAL",
            outcome="FILLED",
        )
        with transaction(conn):
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="algo",
                    exchange_id="77",
                    attempt_id="sl-1",
                    intent_id="intent-1",
                    role="created",
                    now_ms=WALL,
                )
                == "ok"
            )
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="regular",
                    exchange_id="89",
                    attempt_id="other-1",
                    intent_id="intent-1",
                    role="created",
                    now_ms=WALL,
                )
                == "ok"
            )
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="regular",
                    exchange_id="89",
                    attempt_id="sl-1",
                    intent_id="intent-1",
                    role="algo_child",
                    now_ms=WALL,
                    parent_exchange_id="77",
                )
                == "conflict"
            )
        later = WALL + _SETTLE_MS + 1_000
        blocked = _repair(conn, fp, book, now_ms=later)
        assert blocked.reason == "position_mismatch"
        assert project(conn, VENUE, fp, None, now_ms=later).intents[0].phase == "WORKING"
        assert clear_algo_child_conflict(
            conn,
            attempt_id="sl-1",
            exchange_id="89",
            confirm=algo_child_confirm("sl-1", "89"),
            now_ms=later,
        ).ok
        returned = later + 1_000
        assert _repair(conn, fp, book, now_ms=returned).ok
        ops = _flat_ops(conn)
        assert ops.count("flat_seen") >= 2
        assert "losses_complete" not in ops
        latest = conn.execute(
            """
            SELECT created_at_ms, detail_json FROM assist_quick_event
            WHERE kind='generation_flat'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
        assert _detail(latest["detail_json"]).get("op") == "flat_seen"
        assert int(latest["created_at_ms"]) == returned
    finally:
        conn.close()


def test_p3_oracle_is_independent_of_the_ledger_helper() -> None:
    """The exposure oracle states products itself and does not call the ledger."""
    source = (
        Path(__file__).resolve().parent.joinpath("test_ledger_matrix_rest.py").read_text(encoding="utf-8")
    )
    assert "_exposure_floor" not in source
    assert _spec_exposure(
        Decimal("4"), Decimal("4"), Decimal("8"), Decimal("0"), "OPEN", overlay=True
    ) == Decimal("8")
    assert _spec_exposure(
        Decimal("4"), Decimal("4"), Decimal("1"), Decimal("0"), "OPEN", overlay=True
    ) == Decimal("4")
    assert _spec_exposure(Decimal("4"), Decimal("4"), Decimal("4"), Decimal("3"), "OPEN") == Decimal("1")


def _trade_close(book: ExchangeBook) -> None:
    _trade(book, 11, "1", order_id="55")
    _trade(book, 12, "-1", order_id="999", pnl="-3")
    book.set_position("0")


def _stored_intent(conn, trade_id: int):
    row = conn.execute(
        "SELECT intent_id FROM assist_quick_fill WHERE trade_id=?",
        (trade_id,),
    ).fetchone()
    assert row is not None
    return row["intent_id"]


def _parent_events(conn) -> int:
    rows = conn.execute("SELECT detail_json FROM assist_quick_event WHERE kind='resolve_defer'").fetchall()
    return sum(1 for row in rows if _detail(row["detail_json"]).get("op") == "parent_query")
