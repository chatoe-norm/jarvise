"""RF4 regressions. Each test fails when its repro is reverted."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from tests.quick_live.test_ledger import SERVER, VENUE, WALL, ExchangeBook, _account, use_day_cap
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

from jarvise_assist.quick_live import ledger as ledger_mod
from jarvise_assist.quick_live.ledger import (
    Income,
    book_income,
    clear_external_ownership,
    clear_unresolved_attempt,
    external_confirm,
    list_unresolved_attempts,
    project,
    unresolved_confirm,
)
from jarvise_assist.quick_live.repo import append_event_in_tx, attach_ref_in_tx
from jarvise_ingest.db import transaction

_ACK = WALL + 1_000


def _detail(raw: object) -> dict[str, object]:
    parsed = json.loads(str(raw))
    assert isinstance(parsed, dict)
    return parsed


def _settle_flat(conn, fp) -> ExchangeBook:
    """Quick buys 1, an external order closes it, and the owner acknowledges that."""
    assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
    _own(conn, fp, "55", client_id="cid-entry")
    book = ExchangeBook()
    _trade(book, 11, "1", order_id="55")
    _trade(book, 12, "-1", order_id="999", pnl="-3")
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
    return book


def _link_external_close(conn, fp, trade_id: int = 12) -> None:
    """The owner ack does not link the fill. Policy needs that link."""
    updated = conn.execute(
        """
        UPDATE assist_quick_fill
        SET intent_id='intent-1', leg='close'
        WHERE venue=? AND account_fp=? AND symbol='BTCUSDT' AND trade_id=?
          AND intent_id IS NULL
        """,
        (VENUE, fp, trade_id),
    )
    assert updated.rowcount == 1
    conn.commit()


def _intent(conn, fp, intent_id: str):
    found = [
        item for item in project(conn, VENUE, fp, None, now_ms=_ACK).intents if item.intent_id == intent_id
    ]
    assert len(found) == 1, intent_id
    return found[0]


def test_g1_main_rebuy_after_ack_does_not_revive_quick(tmp_path: Path) -> None:
    """Codex r8 HIGH 1. After the ack, Main's 1 BTC at 9U stays Main's.

    The old intent stays flat. ETH is refused at an account cap of 3U
    (Main 9 + headroom 1 + proposal 1).
    """
    conn, fp = _account(tmp_path)
    try:
        book = _settle_flat(conn, fp)
        settled = _intent(conn, fp, "intent-1")
        assert settled.phase == "FLAT"
        assert settled.open_qty == Decimal("0")
        row = conn.execute(
            "SELECT intent_id, detail_json FROM assist_quick_event WHERE kind='external_settle'"
        ).fetchone()
        assert row is not None
        assert str(row["intent_id"]) == "intent-1"
        detail = _detail(row["detail_json"])
        assert detail["known_trade_ids"] == [11, 12]
        assert "closed_qty" not in detail
        assert detail["through_trade_id"] == 12
        assert detail["boundary_ts_ms"] == _ACK
        _trade(book, 13, "1", order_id="1000")
        book.set_position("1")
        book.risk_by_symbol["BTCUSDT"] = "9"
        assert _ingest(conn, fp, book).ok
        revived = _intent(conn, fp, "intent-1")
        assert revived.phase == "FLAT"
        assert revived.open_qty == Decimal("0")
        assert "BTCUSDT" not in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
        _link_external_close(conn, fp)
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
        assert _intent(conn, fp, "intent-1").phase == "FLAT"
    finally:
        conn.close()


def test_g1_new_generation_does_not_claim_the_settled_quantity(tmp_path: Path) -> None:
    """Codex r8 HIGH 1. A new Quick on the same symbol does not revive the old one."""
    conn, fp = _account(tmp_path)
    try:
        book = _settle_flat(conn, fp)
        _link_external_close(conn, fp)
        assert _admit(
            conn,
            book,
            fp,
            proposal=_deal("intent-2", cap="100"),
        ).ok
        _own(conn, fp, "56", client_id="cid-next", intent="intent-2")
        _trade(book, 13, "1", order_id="56")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        old = _intent(conn, fp, "intent-1")
        nxt = _intent(conn, fp, "intent-2")
        assert old.phase == "FLAT"
        assert old.open_qty == Decimal("0")
        assert nxt.phase == "OPEN"
        assert nxt.open_qty == Decimal("1")
        assert project(conn, VENUE, fp, None, now_ms=_ACK).open_qty("BTCUSDT") == Decimal("1")
    finally:
        conn.close()


def test_g1_position_lag_on_the_next_intent_is_a_mismatch(tmp_path: Path) -> None:
    """Claude r10 #1. A later intent is not capped by an earlier settle.

    The stop is visible on positionRisk and missing from userTrades. The new
    intent keeps its attributed quantity, and the account read is a mismatch.
    """
    conn, fp = _account(tmp_path)
    try:
        book = _settle_flat(conn, fp)
        _link_external_close(conn, fp)
        assert _admit(
            conn,
            book,
            fp,
            proposal=_deal("intent-2", cap="100"),
        ).ok
        _own(conn, fp, "56", client_id="cid-next", intent="intent-2")
        _trade(book, 13, "1", order_id="56")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        book.set_position("0", update_ms=SERVER)
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert refused.reason == "position_mismatch"
        assert _plans(conn, "ETHUSDT") == 0
        lagged = _intent(conn, fp, "intent-2")
        assert lagged.open_qty == Decimal("1")
        assert lagged.phase == "OPEN"
        assert _intent(conn, fp, "intent-1").open_qty == Decimal("0")
    finally:
        conn.close()


def test_h1_opposite_position_does_not_settle(tmp_path: Path) -> None:
    """H1. A short exchange quantity does not settle a long Quick.

    The symbol is not flat, so clear writes nothing and the attributed
    quantity stays the Quick fill.
    """
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1.5", order_id="999", pnl="-3")
        book.set_position("-0.5")
        assert _ingest(conn, fp, book).ok
        before = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event").fetchone()["n"]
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
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event").fetchone()["n"] == before
        item = _intent(conn, fp, "intent-1")
        assert item.open_qty == Decimal("1")
        assert item.contradicted
        assert project(conn, VENUE, fp, None, now_ms=_ACK).gross_loss_usdt == Decimal("0")
    finally:
        conn.close()


def test_g1_clear_without_an_external_hit_writes_nothing(tmp_path: Path) -> None:
    """A clear while Quick still owns the position is not_contradicted."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        before = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event").fetchone()["n"]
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
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event").fetchone()["n"] == before
        assert _intent(conn, fp, "intent-1").open_qty == Decimal("1")
    finally:
        conn.close()


def test_g1_funding_after_the_ack_stays_with_main(tmp_path: Path) -> None:
    """Codex r8 MEDIUM 4. Funding during Main's later round trip is not Quick's.

    Funding before the ack still counts. The later round trip does not
    quarantine the symbol again.
    """
    conn, fp = _account(tmp_path)
    try:
        book = _settle_flat(conn, fp)
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("early", "-0.4", WALL + 50, "BTCUSDT"),
            now_ms=_ACK,
        ).ok
        _trade(book, 13, "1", order_id="1000", time_ms=_ACK + 1_000)
        _trade(book, 14, "-1", order_id="1001", time_ms=_ACK + 3_000, pnl="-1")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("later", "-3", _ACK + 2_000, "BTCUSDT"),
            now_ms=_ACK + 3_000,
        ).ok
        view = project(conn, VENUE, fp, None, now_ms=_ACK + 3_000)
        assert view.gross_loss_usdt == Decimal("0.4")
        assert "BTCUSDT" not in view.contradicted_symbols
        assert _intent(conn, fp, "intent-1").phase == "FLAT"
    finally:
        conn.close()


def test_h3_ref_conflict_flat_is_an_account_mismatch(tmp_path: Path) -> None:
    """H3. A ref-conflict quarantine on a flat exchange is an account mismatch.

    The generation window is flat. Quick still attributes a boundary fill, and
    the intent is quarantined for a ref conflict rather than an external close.
    """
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
        _plant_conflict(conn, fp)
        owned = _intent(conn, fp, "intent-1")
        assert owned.contradicted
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
        assert _intent(conn, fp, "intent-1").contradicted
    finally:
        conn.close()


def test_g2_admission_symbol_version_gap_refuses_before_the_day_cap(tmp_path: Path) -> None:
    """Codex r8 HIGH 2. A version gap on the admitted symbol is not skipped.

    The losing round trip shows up on the last account read, after that
    attempt's trade sandwich. Skipping this symbol's gap would admit against
    a day cap of 2U while the 3U loss is still unseen.
    """
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "88", leg="trim", client_id="cid-trim")
        book = ExchangeBook()
        _trade(book, 10, "1", order_id="55")
        _trade(book, 11, "-1", order_id="88")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        settled = project(conn, VENUE, fp, None, now_ms=WALL)
        assert settled.gross_loss_usdt == Decimal("0")
        assert _intent(conn, fp, "intent-1").phase == "FLAT"
        reads = {"n": 0}

        def _reveal(symbol: str | None) -> None:
            if symbol is not None:
                return
            reads["n"] += 1
            book.set_position("0", update_ms=SERVER + reads["n"])
            if reads["n"] == 3:
                _trade(book, 201, "1", order_id="55")
                _trade(book, 202, "-1", order_id="88", pnl="-3")

        book.on_position = _reveal
        refused = _admit(conn, book, fp, proposal=_deal("intent-2", cap="2"))
        assert refused.reason == "position_disagreement"
        assert reads["n"] == 3
        assert _plans(conn) == 1
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("0")
        book.on_position = None
        assert _ingest(conn, fp, book).ok
        caught = project(conn, VENUE, fp, None, now_ms=WALL)
        assert caught.gross_loss_usdt == Decimal("3")
        assert _intent(conn, fp, "intent-1").phase == "FLAT"
        with transaction(conn):
            append_event_in_tx(
                conn,
                kind="generation_flat",
                now_ms=WALL,
                venue=VENUE,
                symbol="BTCUSDT",
                intent_id="intent-1",
                detail={"op": "losses_complete"},
            )
        use_day_cap(conn, "2", concurrent="1")
        later = _admit(conn, book, fp, proposal=_deal("intent-3", cap="2"))
        assert later.reason == "day_cap"
        assert _plans(conn) == 1
    finally:
        conn.close()


def test_medium_planless_attempt_clear_unblocks_admission(tmp_path: Path) -> None:
    """Codex r8 MEDIUM 3. Clearing a plan-less sent attempt unblocks the account.

    The attempt has no intent plan. The ack is this attempt's venue and
    account, and the next entry is admitted.
    """
    conn, fp = _account(tmp_path)
    try:
        _plant(
            conn,
            fp,
            attempt_id="stuck-old",
            client_id="cid-old",
            state="SENT",
            dispatch=True,
            intent="intent-old",
        )
        book = ExchangeBook()
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert refused.reason == "unresolved_attempt"
        assert _plans(conn, "ETHUSDT") == 0
        cleared = clear_unresolved_attempt(
            conn,
            attempt_id="stuck-old",
            confirm=unresolved_confirm("stuck-old"),
            now_ms=WALL,
        )
        assert cleared.ok
        assert list_unresolved_attempts(conn) == ()
        assert project(conn, VENUE, fp, None, now_ms=WALL).unresolved_symbols == frozenset()
        assert (
            conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='stuck-old'").fetchone()[
                "state"
            ]
            == "SENT"
        )
        opened = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert opened.ok, opened.reason
        assert _plans(conn, "ETHUSDT") == 1
    finally:
        conn.close()


def test_floor_symbols_follow_the_live_generation(tmp_path: Path) -> None:
    """The flat note receives the generation floors from admit, ingest, and repair."""
    conn, fp = _account(tmp_path)
    real = ledger_mod._note_generation_flat
    seen: list[frozenset[str]] = []

    def _spy(*args: object, **kwargs: object) -> None:
        floors = kwargs["floor_symbols"]
        assert isinstance(floors, frozenset)
        seen.append(floors)
        real(*args, **kwargs)

    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 10, "1", order_id="55")
        book.set_position("1")
        ledger_mod._note_generation_flat = _spy
        assert _ingest(conn, fp, book).ok
        assert seen and "BTCUSDT" in seen[-1]
        seen.clear()
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        ).ok
        assert any("BTCUSDT" in item for item in seen)
        seen.clear()
        assert _repair(conn, fp, book).ok
        assert seen and "BTCUSDT" in seen[-1]
    finally:
        ledger_mod._note_generation_flat = real
        conn.close()


def _plant_conflict(conn, fp) -> None:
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
