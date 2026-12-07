"""RF8 regressions. Each test fails when its repro is reverted."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

from tests.quick_live.test_ledger import MONO, VENUE, WALL, ExchangeBook, _account
from tests.quick_live.test_ledger_matrix import _admit, _deal, _ingest, _trade

from jarvise_assist.quick_live.ledger import (
    clear_external_ownership,
    external_confirm,
    project,
)
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    attach_ref_in_tx,
    consume_planned,
    record_attempt,
)
from jarvise_ingest.db import transaction

_ACK = WALL + 1_000


def _slot(conn: sqlite3.Connection, attempt_id: str) -> tuple[str, int]:
    row = conn.execute(
        "SELECT state, planned_used FROM assist_quick_attempt WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    assert row is not None
    return str(row["state"]), int(row["planned_used"])


def _record_planned(conn: sqlite3.Connection, fp: str, epoch: int) -> None:
    recorded = record_attempt(
        conn,
        AttemptSpec(
            attempt_id="attempt-entry",
            intent_id="intent-1",
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            leg="entry",
            leg_gen=0,
            position_gen=0,
            client_order_id="cid-entry",
            holder="entry-1",
            epoch=epoch,
        ),
        signed=b"signed-entry",
        signed_ts_ms=WALL,
        recv_window_ms=5000,
        now_wall_ms=WALL,
        now_mono_ms=MONO,
        with_planned=True,
    )
    assert recorded.ok, recorded.reason


def _codex_reopen(conn: sqlite3.Connection, fp: str) -> ExchangeBook:
    """Admit, record planned slots, fill, flatten, clear, then Main reopens."""
    admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="1", risk="4", cap="100"))
    assert admitted.ok and admitted.epoch is not None
    _record_planned(conn, fp, admitted.epoch)
    with transaction(conn):
        attached = attach_ref_in_tx(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            kind="regular",
            exchange_id="55",
            attempt_id="attempt-entry",
            intent_id="intent-1",
            role="created",
            now_ms=WALL,
        )
    assert attached == "ok"
    book = ExchangeBook()
    _trade(book, 11, "1", order_id="55")
    _trade(book, 12, "-1", order_id="999")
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
    book.set_position("1")
    view = project(conn, VENUE, fp, None, now_ms=_ACK)
    owned = next(item for item in view.intents if item.intent_id == "intent-1")
    assert owned.phase == "FLAT"
    assert owned.open_qty == Decimal("0")
    assert book.positions[0].position_amt == Decimal("1")
    return book


def test_closed_generation_refuses_planned_close_and_stop(tmp_path: Path) -> None:
    """Codex r12 HIGH. A cleared generation cannot flip ``c0`` or ``sl0``.

    Admit BTC, record the entry with planned slots, fill, flatten, and clear.
    Main then reopens the symbol. Both pre-recorded slots stay unused.
    """
    conn, fp = _account(tmp_path)
    try:
        _codex_reopen(conn, fp)
        before_close = _slot(conn, "intent-1:c0")
        before_stop = _slot(conn, "intent-1:sl0")
        assert before_close == ("PLANNED", 0)
        assert before_stop == ("PLANNED", 0)
        close = consume_planned(conn, "intent-1:c0", _ACK)
        stop = consume_planned(conn, "intent-1:sl0", _ACK)
        assert close.send is False
        assert close.reason == "generation_closed"
        assert stop.send is False
        assert stop.reason == "generation_closed"
        assert _slot(conn, "intent-1:c0") == before_close
        assert _slot(conn, "intent-1:sl0") == before_stop
        assert _slot(conn, "intent-1:sl1") == ("PLANNED", 0)
    finally:
        conn.close()


def test_open_generation_still_flips_a_planned_slot(tmp_path: Path) -> None:
    """A generation that was never closed may still send its planned slot."""
    conn, fp = _account(tmp_path)
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        _record_planned(conn, fp, admitted.epoch)
        flipped = consume_planned(conn, "intent-1:sl0", WALL + 1)
        assert flipped.send is True
        assert flipped.reason == "ok"
        assert _slot(conn, "intent-1:sl0") == ("RECORDED", 1)
        assert _slot(conn, "intent-1:c0") == ("PLANNED", 0)
    finally:
        conn.close()
