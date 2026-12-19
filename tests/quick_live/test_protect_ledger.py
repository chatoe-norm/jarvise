"""PR-4b protection with the REAL ledger: no patched ``ingest_fills`` and no patched ``_book_snapshot``.

The bot position is built the way the ledger tests build one (admit, own the
entry order, read the fill), so ownership, the generation and the position
reconciliation are the production code. Only the venue is fake: the reads come
from ``ExchangeBook`` and the writes go through ``World``, whose last hop is
scripted while the dispatch, the attempt row and the lease are production code.

Assumptions a reviewer should know about:

* time is the ledger tests' clock (``WALL``/``MONO``), so the ledger does not see a stale snapshot;
* the entry lease taken by ``_admit`` is released by the test, as the entry flow does when it finishes;
* the owner-fill cases assert the safety invariant (no write for quantity the ledger cannot
  prove, never more than the bot quantity), not which of "incomplete" or "mixed" the ledger picks.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import Book, TClock, World, attempts, make_ctx
from tests.quick_live.support import READ_FP, TRADE_FP
from tests.quick_live.test_ledger import MONO, VENUE, WALL, ExchangeBook, _account, _admit, _lease
from tests.quick_live.test_ledger_matrix import _deal, _ingest, _own, _trade

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_live import protect_core, protect_ingest
from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.repo import release_lease

SYMBOL = "BTCUSDT"
LEDGER_INTENT = "intent-1"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


class LedgerWorld(World):
    """``World`` for writes and order reads; position and trade reads come from the ledger fake."""

    def __init__(self, conn: Any, clock: TClock, exchange: ExchangeBook) -> None:
        super().__init__(conn, clock, Book("0"))
        self.exchange = exchange

    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[FuturesPosition]:
        del timeout_s
        self.read_log.append(("position_risk", symbol))
        self._read()
        wanted = None if symbol is None else symbol.upper()
        return [
            FuturesPosition(
                row.symbol,
                "BOTH",
                row.position_amt,
                self.entry,
                self.mark,
                update_time_ms=row.update_time_ms,
            )
            for row in self.exchange.positions
            if wanted is None or row.symbol.upper() == wanted
        ]

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del timeout_s
        self.read_log.append(("user_trades", symbol))
        self.trade_calls.append((from_id, limit))
        return self.exchange.user_trades(symbol=symbol, from_id=from_id, limit=limit)


def _setup(
    tmp_path: Path,
    name: str,
    *,
    owner_trade: str | None = None,
    own_entry: bool = True,
    release_entry_lease: bool = True,
    generation: int | None = None,
    entry_qty: str = "1",
) -> tuple[Any, str, ExchangeBook]:
    conn, fp = _account(tmp_path, name)
    assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="1", qty=entry_qty)).ok
    if own_entry:
        _own(conn, fp, "55", client_id="cid-entry")
    exchange = ExchangeBook()
    _trade(exchange, 9, entry_qty)
    position = Decimal(entry_qty)
    if owner_trade is not None:
        _trade(exchange, 10, owner_trade, order_id="999")
        position += Decimal(owner_trade)
    exchange.set_position(str(position))
    lease = _lease(conn)
    if release_entry_lease and lease is not None:
        release_lease(conn, VENUE, fp, SYMBOL, str(lease["holder_id"]), int(lease["epoch"]), WALL)
    conn.execute(
        """
        INSERT INTO assist_exec_intent (id, kind, symbol, side, preview_json, created_at_ms, expires_at_ms, status)
        VALUES (?, 'entry', ?, 'long', '{"stop": "95"}', 1, 2, 'confirmed')
        """,
        (LEDGER_INTENT, SYMBOL),
    )
    if generation is not None:
        conn.execute(
            """
            INSERT INTO assist_quick_identity (
                intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
                credential_era, origin, cfg_version, position_gen, audit_degraded, symbol, stamped_at_ms
            ) VALUES (?, ?, ?, ?, ?, 't', 'r', 0, 'quick', 3, ?, 0, ?, 1)
            """,
            (LEDGER_INTENT, VENUE, fp, TRADE_FP, READ_FP, generation, SYMBOL),
        )
    conn.commit()
    return conn, fp, exchange


def _ctx(conn: Any, fp: str, exchange: ExchangeBook, texts: list[str]) -> tuple[Any, LedgerWorld]:
    clock = TClock(wall=WALL, mono=MONO)
    world = LedgerWorld(conn, clock, exchange)
    return make_ctx(conn, fp, world, clock, texts, intent_id=LEDGER_INTENT), world


def test_this_file_runs_the_production_ledger_not_a_patch() -> None:
    assert protect_core.ingest_symbol_read is protect_ingest.ingest_symbol_read
    assert protect_core.read_symbol is protect_ingest.read_symbol
    # A guard checkpoint does not go through the regular account-wide ingest at all.
    assert not hasattr(protect_core, "ingest_fills")


def test_the_real_ledger_proves_the_bot_quantity_and_the_stop_covers_exactly_it(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "proven.db")
    try:
        texts: list[str] = []
        ctx, world = _ctx(conn, fp, exchange, texts)
        # ``project`` reads stored fills only. Before the first ingest the intent
        # is WORKING with no quantity; the real ingest attributes trade 9 to the
        # entry attempt that owns order 55. That is the evidence, not a patch.
        before = project(conn, VENUE, fp, now_ms=WALL)
        assert before.open_qty(SYMBOL) == Decimal("0")
        assert _ingest(conn, fp, exchange).ok
        after = project(conn, VENUE, fp, now_ms=WALL)
        assert after.open_qty(SYMBOL) == Decimal("1")
        assert not any(item.pending for item in after.intents if item.symbol == SYMBOL)
        cp = take_checkpoint(ctx)
        assert cp.complete, cp.reason
        assert cp.bot_qty == Decimal("1") and cp.exchange_qty == Decimal("1") and not cp.mixed
        result = restore_stop(ctx)
        assert result.status == "placed", result
        assert world.wire_names() == ["place_algo_stop"]
        info = world.wire[0][1]
        assert info["qty"] == Decimal("1") and info["side"] == "SELL" and info["order_type"] == "STOP_MARKET"
        rows = attempts(conn, "sl")
        assert len(rows) == 1 and rows[0][1] == "ACCEPTED_NOT_TERMINAL"
    finally:
        conn.close()


def test_a_fill_the_ledger_cannot_attribute_never_gets_a_stop(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "unowned.db", own_entry=False)
    try:
        ctx, world = _ctx(conn, fp, exchange, [])
        result = restore_stop(ctx)
        assert result.status != "placed"
        assert world.wire == []
        assert attempts(conn, "sl") == []
    finally:
        conn.close()


def test_an_owner_fill_on_the_same_symbol_is_never_covered_by_the_bot_stop(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "mixed.db", owner_trade="2")
    try:
        ctx, world = _ctx(conn, fp, exchange, [])
        cp = take_checkpoint(ctx)
        if cp.complete:
            assert cp.bot_qty == Decimal("1") and cp.exchange_qty == Decimal("3")
            assert cp.owner_qty == Decimal("2") and cp.mixed
        restore_stop(ctx)
        for _name, info in world.wire:
            assert info["qty"] <= Decimal("1")
    finally:
        conn.close()


def test_a_trade_that_lands_after_the_position_read_is_no_proof_and_blocks_the_write(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "newer.db")
    try:
        ctx, world = _ctx(conn, fp, exchange, [])
        # The position is read first. A trade that lands before the trade page is
        # read is in the page but not in the position: the conservation check
        # refuses it, so the stored facts and the venue disagree and nothing is sent.
        state = {"fired": False}

        def late(_from_id: int | None) -> None:
            if not state["fired"]:
                state["fired"] = True
                _trade(exchange, 11, "0.1", order_id="998")

        exchange.on_user_trades = late
        # The book stays contradictory on the second read too (trade 11 is in the
        # trades, the position never took it): that is a proven ambiguity, not a
        # wait. The task quarantines and still sends no signed write.
        result = restore_stop(ctx)
        assert result.status == "quarantined"
        assert world.wire == []
        assert attempts(conn, "sl") == []
        steps = _hold_steps(conn)
        assert steps.index("evidence_confirmed") < steps.index("quarantine")
        assert _hold_details(conn, "evidence_confirmed")[-1]["evidence"] == "ambiguous"
        assert _hold_details(conn, "evidence_confirmed")[-1]["reason"] == "ledger_position_mismatch"
    finally:
        conn.close()


def test_a_transient_position_race_that_catches_up_never_quarantines_or_places(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "catchup.db")
    try:
        ctx, world = _ctx(conn, fp, exchange, [])
        state = {"fired": False}

        def late(_from_id: int | None) -> None:
            if not state["fired"]:
                state["fired"] = True
                _trade(exchange, 11, "0.1", order_id="998")
                # The next position read already holds the trade.
                exchange.set_position("1.1")

        exchange.on_user_trades = late
        result = restore_stop(ctx)
        assert (result.status, result.detail) == ("incomplete", "evidence_unconfirmed")
        assert world.wire == []
        assert attempts(conn, "sl") == []
        steps = _hold_steps(conn)
        assert steps[-1] == "evidence_unconfirmed"
        assert "evidence_confirmed" not in steps and "quarantine" not in steps
        assert _hold_details(conn, "evidence_unconfirmed")[-1]["evidence"] == "ambiguous"
    finally:
        conn.close()


def _hold_rows(conn: Any) -> list[Any]:
    return conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind='protect_hold' ORDER BY id"
    ).fetchall()


def _hold_details(conn: Any, step: str) -> list[dict[str, Any]]:
    import json

    found = [json.loads(str(row["detail_json"] or "{}")) for row in _hold_rows(conn)]
    return [item for item in found if item.get("step") == step]


def _hold_steps(conn: Any) -> list[str]:
    import json

    return [str(json.loads(str(row["detail_json"] or "{}")).get("step")) for row in _hold_rows(conn)]


def test_a_live_entry_lease_blocks_the_guard_write(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "leased.db", release_entry_lease=False)
    try:
        ctx, world = _ctx(conn, fp, exchange, [])
        result = restore_stop(ctx)
        assert result.status == "blocked"
        assert world.wire == []
        assert attempts(conn, "sl") == []
    finally:
        conn.close()


def test_the_generation_comes_from_the_stamped_identity_and_rides_the_attempt_row(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "gen.db", generation=1)
    try:
        ctx, world = _ctx(conn, fp, exchange, [])
        cp = take_checkpoint(ctx)
        assert cp.generation == 1
        result = restore_stop(ctx)
        if result.status == "placed":
            row = conn.execute("SELECT position_gen FROM assist_quick_attempt WHERE leg='sl'").fetchone()
            assert int(row["position_gen"]) == 1
        else:
            assert world.wire == []
    finally:
        conn.close()
