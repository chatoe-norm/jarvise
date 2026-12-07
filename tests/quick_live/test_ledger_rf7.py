"""RF7 regressions. Each test fails when its repro is reverted."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from tests.quick_live.test_ledger import MONO, VENUE, WALL, ExchangeBook, _account
from tests.quick_live.test_ledger_matrix import _admit, _deal, _ingest, _own, _plans, _trade
from tests.quick_live.test_ledger_rf6 import _clash_entry, _closed_flat, _events, _external_book

from jarvise_assist.quick_live.ledger import (
    build_ledger_settings,
    clear_external_ownership,
    external_confirm,
    project,
    repair_ledger,
)

_ACK = WALL + 1_000
_SETTLE_MS = 300_000


def _flat_ops(conn) -> list[str]:
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE kind='generation_flat'
        ORDER BY id
        """
    ).fetchall()
    found: list[str] = []
    for row in rows:
        detail = json.loads(str(row["detail_json"]))
        op = detail.get("op")
        found.append("flat_seen" if op is None else str(op))
    return found


def _kind_count(conn, kind: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind=?",
        (kind,),
    ).fetchone()
    assert row is not None
    return int(row["n"])


def _insert_zero_fill(conn, fp: str, trade_id: int) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_fill (
            venue, account_fp, symbol, trade_id, order_id, qty_signed, price,
            realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
            intent_id, attempt_id, leg, first_seen_at_ms
        ) VALUES (?,?, 'BTCUSDT', ?, '1', '0', NULL, '0', '0', 'USDT', NULL, ?, NULL, NULL, NULL, ?)
        """,
        (VENUE, fp, trade_id, WALL, WALL),
    )
    conn.commit()


def test_ref_conflict_blocks_the_account_after_the_settle_window(tmp_path: Path) -> None:
    """Codex r11 MEDIUM. Settlement does not retire an active ref conflict.

    Admit BTC, enter, flatten, and clear. A later ref conflict still refuses
    ETH after ``ledflat``, and the retry stays refused.
    """
    conn, fp = _account(tmp_path)
    try:
        book, _epoch = _closed_flat(conn, fp)
        _clash_entry(conn, fp)
        repaired = repair_ledger(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbols=("BTCUSDT",),
            reader=book,
            now_ms=_ACK,
        )
        assert repaired.reason == "position_mismatch"
        assert "losses_complete" not in _flat_ops(conn)
        seen = conn.execute(
            """
            SELECT created_at_ms FROM assist_quick_event
            WHERE kind='generation_flat'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
        assert seen is not None
        later = int(seen["created_at_ms"]) + _SETTLE_MS
        eth = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            wall=later,
            mono=MONO + _SETTLE_MS,
        )
        assert eth.reason == "position_mismatch"
        assert eth.ok is False
        assert _plans(conn, "ETHUSDT") == 0
        assert "losses_complete" not in _flat_ops(conn)
        retry = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth-2",
            proposal=_deal("intent-eth-2", cap="100"),
            wall=later,
            mono=MONO + _SETTLE_MS,
        )
        assert retry.reason == "position_mismatch"
        assert retry.ok is False
        assert _plans(conn, "ETHUSDT") == 0
        owned = next(
            item
            for item in project(conn, VENUE, fp, None, now_ms=later).intents
            if item.intent_id == "intent-1"
        )
        assert owned.ref_conflict
        assert owned.contradicted
    finally:
        conn.close()


def test_clear_rolls_back_when_sticky_quarantine_stays(tmp_path: Path) -> None:
    """Claude r13 LOW 3. A post-write ack that leaves quarantine rolls back."""
    conn, fp = _account(tmp_path)
    try:
        book = _external_book(conn, fp)
        assert "BTCUSDT" in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
        before = _events(conn)
        sticky = replace(build_ledger_settings(), quarantine_mode="sticky")
        refused = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
            settings=sticky,
        )
        assert refused.reason == "settlement_contradicted"
        assert refused.ok is False
        assert _events(conn) == before
        assert _kind_count(conn, "external_settle") == 0
        assert _kind_count(conn, "owner_clear") == 0
        assert "BTCUSDT" in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
    finally:
        conn.close()


def test_known_ids_below_the_floor_do_not_count_toward_the_cap(tmp_path: Path) -> None:
    """Claude r13 LOW 4. The cap is applied after the floor filter.

    Three ids below the floor plus the floor id itself stay under a cap of
    two, which is the number of ids strictly above the floor. Counting the
    lower ids refuses the ack.
    """
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        _trade(book, 20, "0")
        assert _admit(conn, book, fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _trade(book, 21, "1", order_id="55")
        _trade(book, 22, "-1", order_id="999")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        for trade_id in (4, 5, 6):
            _insert_zero_fill(conn, fp, trade_id)
        before = _events(conn)
        capped = replace(build_ledger_settings(), settle_known_ids_max=2)
        cleared = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
            settings=capped,
        )
        assert cleared.reason == "cleared", cleared.reason
        assert cleared.ok
        assert _events(conn) > before
        row = conn.execute(
            """
            SELECT detail_json FROM assist_quick_event
            WHERE kind='external_settle'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
        assert row is not None
        detail = json.loads(str(row["detail_json"]))
        assert detail["known_trade_ids"] == [21, 22]
        assert all(trade_id not in detail["known_trade_ids"] for trade_id in (4, 5, 6, 20))
    finally:
        conn.close()
