"""Redesign test matrix. One assertion block per finding. Fake reads only.

Deferred, and not faked: row 48, claude-r5 F4 ``guard_settings_failure_alerts``.
That guard-path settings failure is PR-4a, outside this ledger.

Rows the note marks "same as" call the named test they share. Each function
asserts the invariant itself, so a regression fails here.

Allow-listed property bound (not a policy threshold): ``PROPERTY_ITERS``
repeats, seeded by ``PROPERTY_SEED``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from tests.quick_live.fake_binance import FakeBinance
from tests.quick_live.support import connect
from tests.quick_live.test_ledger import (
    SERVER,
    VENUE,
    WALL,
    ExchangeBook,
    _account,
    _admit,
    _attach_order,
    _orders,
    _Pos,
    _weight,
    use_day_cap,
)

from jarvise_assist.quick_live.ledger import (
    LedgerReader,
    Proposal,
    apply_exchange_limit,
    build_ledger_settings,
    ingest_fills,
    project,
    repair_ledger,
)
from jarvise_assist.quick_live.repo import (
    set_intent_state,
)
from jarvise_assist.quick_live.settings_inert import _plain_int

# Allow-listed iteration count for P1-P3. A failure replays from PROPERTY_SEED.
PROPERTY_ITERS = 12
PROPERTY_SEED = 20261206

_ENTRY = frozenset({"entry", "limit"})
_EXIT = frozenset({"sl", "tp1", "tp2", "close", "trim"})


def _deal(
    intent: str = "intent-1",
    *,
    risk: str = "1",
    margin: str = "0",
    slot: str = "0",
    algo: str = "0",
    cap: str = "10",
    u: str = "1",
    qty: str = "1",
    side: str = "long",
) -> Proposal:
    return Proposal(intent, u, cap, risk, margin, slot, algo, qty, side)


def _view(conn: sqlite3.Connection, fp: str, **kwargs: object):
    settings = replace(build_ledger_settings(), **kwargs) if kwargs else None
    return project(conn, VENUE, fp, settings)


def _one(conn: sqlite3.Connection, fp: str, intent: str = "intent-1", **kwargs: object):
    found = [item for item in _view(conn, fp, **kwargs).intents if item.intent_id == intent]
    assert len(found) == 1, intent
    return found[0]


def _trade(
    book: ExchangeBook,
    trade_id: int,
    qty: str,
    *,
    symbol: str = "BTCUSDT",
    order_id: str = "55",
    pnl: str = "0",
    commission: str = "0",
    asset: str = "USDT",
    asset_price: str | None = None,
    client_id: str | None = None,
    time_ms: int = SERVER,
) -> None:
    book.add_trade(
        trade_id,
        qty,
        symbol=symbol,
        order_id=order_id,
        pnl=pnl,
        commission=commission,
        asset=asset,
        asset_price=asset_price,
        client_id=client_id,
    )
    book.trades[-1]["time"] = time_ms


def _funding(book: ExchangeBook, tran: str, amount: str, symbol: str, time_ms: int) -> None:
    book.incomes.append(
        {
            "symbol": symbol,
            "incomeType": "FUNDING_FEE",
            "tranId": tran,
            "income": amount,
            "time": time_ms,
        }
    )


def _plant(
    conn: sqlite3.Connection,
    fp: str,
    *,
    attempt_id: str,
    client_id: str,
    leg: str = "entry",
    state: str = "SENT",
    outcome: str | None = None,
    order_id: str | None = None,
    symbol: str = "BTCUSDT",
    intent: str = "intent-1",
    dispatch: bool = False,
    target_client: str | None = None,
    planned_slot: str | None = None,
) -> None:
    if leg == "cancel" and target_client is None:
        target_client = "cid-target"
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, terminal_outcome, planned_slot, planned_used,
            dispatch_signed_ts_ms, exchange_order_id, target_client_order_id,
            created_at_ms, updated_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            attempt_id,
            intent,
            VENUE,
            fp,
            symbol,
            leg,
            0,
            0,
            client_id,
            state,
            outcome,
            planned_slot,
            0,
            WALL if dispatch else None,
            None if leg == "cancel" else order_id,
            target_client,
            WALL,
            WALL,
        ),
    )
    conn.commit()


def _own(
    conn: sqlite3.Connection,
    fp: str,
    order_id: str | None,
    *,
    symbol: str = "BTCUSDT",
    intent: str = "intent-1",
    leg: str = "entry",
    client_id: str,
    state: str = "TERMINAL",
    outcome: str | None = "FILLED",
) -> None:
    _attach_order(
        conn,
        fp,
        order_id,
        symbol=symbol,
        intent=intent,
        venue=VENUE,
        client_id=client_id,
        state=state,
        outcome=outcome,
        leg=leg,
    )


def _ingest(conn: sqlite3.Connection, fp: str, book: ExchangeBook, symbol: str = "BTCUSDT"):
    return ingest_fills(conn, venue=VENUE, account_fp=fp, symbol=symbol, reader=book, now_ms=WALL)


def _repair(
    conn: sqlite3.Connection, fp: str, book: ExchangeBook, *symbols: str, now_ms: int = WALL, **kwargs
):
    named = symbols or ("BTCUSDT",)
    return repair_ledger(
        conn,
        venue=VENUE,
        account_fp=fp,
        symbols=named,
        reader=book,
        now_ms=now_ms,
        **kwargs,
    )


def _fill_intent(conn: sqlite3.Connection, trade_id: int, symbol: str = "BTCUSDT"):
    row = conn.execute(
        """
        SELECT intent_id, leg, qty_signed FROM assist_quick_fill
        WHERE symbol=? AND trade_id=?
        """,
        (symbol, trade_id),
    ).fetchone()
    assert row is not None
    return row


def _plans(conn: sqlite3.Connection, symbol: str | None = None) -> int:
    if symbol is None:
        row = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent_plan").fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_intent_plan WHERE symbol=?",
            (symbol,),
        ).fetchone()
    return int(row["n"])


def _account_cap(cap: str):
    return replace(build_ledger_settings(), account_risk_cap_u=Decimal(cap))


def test_repair_hour_old_held_position_ok(tmp_path: Path) -> None:
    """Row 1. Age is the server-clock gap, so an hour-old held position repairs."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        _trade(book, 8, "1", order_id="77")
        book.set_position("1", update_ms=SERVER - 3_600_000)
        repaired = _repair(conn, fp, book)
        assert repaired.ok and repaired.reason == "repaired"
        mark = conn.execute(
            "SELECT server_ts FROM assist_quick_ledger_watermark WHERE stream='positions'"
        ).fetchone()
        assert int(mark["server_ts"]) == SERVER
        assert _admit(conn, book, fp).reason == "symbol_not_exclusive"
    finally:
        conn.close()


def test_crash_between_fill_and_ingest_cash_once_after_repair(tmp_path: Path) -> None:
    """Row 2. A fill the crash missed is cashed once when repair reads it."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "1", pnl="-2")
        book.set_position("1")
        assert _repair(conn, fp, book).reason == "repaired"
        assert _view(conn, fp).gross_loss_usdt == Decimal("2")
        assert _repair(conn, fp, book).reason == "repaired"
        assert _view(conn, fp).gross_loss_usdt == Decimal("2")
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 1
    finally:
        conn.close()


def test_out_of_order_ids_105_before_101_all_attributed(tmp_path: Path) -> None:
    """Row 3. A page that lists 105 before 101 still stores both."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")

        class _Reversed(ExchangeBook):
            def user_trades(self, *, symbol: str, from_id: int | None = None, limit: int | None = None):
                rows = super().user_trades(symbol=symbol, from_id=from_id, limit=limit)
                return list(reversed(rows))

        book = _Reversed()
        _trade(book, 105, "0.4")
        _trade(book, 101, "0.6")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        owned = {
            int(row["trade_id"]): row["intent_id"]
            for row in conn.execute("SELECT trade_id, intent_id FROM assist_quick_fill")
        }
        assert owned[105] == "intent-1" and owned[101] == "intent-1"
    finally:
        conn.close()


def test_main_bnb_fee_trade_on_tracked_symbol_does_not_block(tmp_path: Path) -> None:
    """Row 4. An unattributed Main fee on a tracked symbol is not Quick's fee."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        book = ExchangeBook()
        _trade(book, 4, "0", order_id="88", commission="1", asset="BNB")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert _fill_intent(conn, 4)["intent_id"] is None
        assert _view(conn, fp).fee_incomplete is False
        assert _admit(conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")).ok
    finally:
        conn.close()


def test_fill_after_cancel_terminal_raises_entry_cum(tmp_path: Path) -> None:
    """Row 5. Fills after a cancel still add into entry_cum."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry", outcome="CANCELED")
        book = ExchangeBook()
        _trade(book, 11, "0.25")
        _trade(book, 12, "0.25")
        book.set_position("0.5")
        assert _ingest(conn, fp, book).ok
        assert _one(conn, fp).open_qty == Decimal("0.5")
    finally:
        conn.close()


def test_backoff_ladder_escalates(tmp_path: Path) -> None:
    """Row 6. A 429 while the cooldown is still hot doubles the delay."""
    conn, _fp = _account(tmp_path)
    try:
        window = _weight(1000)
        now = WALL
        delay = 5_000
        for _step in range(2):
            assert apply_exchange_limit(
                conn, venue=VENUE, now_ms=now, windows=(window,), http_status=429, retry_after_s=None
            ).ok
            row = conn.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
            assert int(row["cooldown_until_ms"]) == now + delay
            now += delay
            delay *= 2
    finally:
        conn.close()


def test_backoff_compounds_past_one_step(tmp_path: Path) -> None:
    """Row 18. The third 429 is 20s, not stuck on a single step."""
    conn, _fp = _account(tmp_path)
    try:
        window = _weight(1000)
        now = WALL
        delay = 5_000
        for _step in range(3):
            assert apply_exchange_limit(
                conn, venue=VENUE, now_ms=now, windows=(window,), http_status=429, retry_after_s=None
            ).ok
            now += delay
            delay *= 2
        row = conn.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(row["cooldown_until_ms"]) == WALL + 5_000 + 10_000 + 20_000
    finally:
        conn.close()


def test_two_1u_admit_third_refused_at_2_04(tmp_path: Path) -> None:
    """Row 7. Two open 1U plans fill the two slots. The third is max_concurrent.

    A frozen cap cannot sit under the slot count, so the old 2.04 caller cap
    no longer refuses this third open plan ahead of the slot check.
    """
    conn, fp = _account(tmp_path)
    try:
        use_day_cap(conn, concurrent="2")
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="2.04")).ok
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="2.04"),
        ).ok
        third = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", cap="2.04"),
        )
        assert third.reason == "max_concurrent"
        assert _plans(conn, "SOLUSDT") == 0
    finally:
        conn.close()


def test_account_cap_separate(tmp_path: Path) -> None:
    """Rows 7 and 27. Day cap ignores Main. The account ceiling counts it."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.orders = [{"symbol": "ETHUSDT", "orderId": "9", "risk_u": "9"}]
        assert _admit(conn, book, fp, proposal=_deal(cap="2.04")).ok
    finally:
        conn.close()
    other, other_fp = _account(tmp_path, "account.db")
    try:
        assert (
            _admit(
                other,
                ExchangeBook(),
                other_fp,
                proposal=_deal(cap="10"),
                settings=_account_cap("1.5"),
            ).reason
            == "account_cap"
        )
    finally:
        other.close()


def test_live_refused_both_modes_before_read(tmp_path: Path) -> None:
    """Row 8. Live admission refuses in observe and enforced before any read."""
    conn, fp = _account(tmp_path, "live.db", venue="live")
    try:
        for mode in ("observe", "enforced"):
            book = ExchangeBook()
            settings = replace(build_ledger_settings(), shared_admission=mode)
            refused = _admit(conn, book, fp, venue="live", settings=settings)
            assert refused.reason == "live_admission_unavailable"
            assert book.calls == []
    finally:
        conn.close()


def test_duplicate_intent_returns_duplicate_before_caps(tmp_path: Path) -> None:
    """Row 9. The same intent is duplicate even when the cap would refuse it."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(risk="1", cap="10")).ok
        again = _admit(conn, ExchangeBook(), fp, proposal=_deal(risk="100", cap="0.5"))
        assert again.reason == "duplicate"
        set_intent_state(
            conn,
            intent_id="intent-1",
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            state="OPEN",
            position_flat=False,
            now_ms=WALL,
        )
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(risk="100", cap="0.5")).reason == "duplicate"
        assert _plans(conn) == 1
    finally:
        conn.close()


def test_other_symbol_plan_does_not_block(tmp_path: Path) -> None:
    """Row 9. A plan on ETH does not make BTC busy."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(
            conn, ExchangeBook(), fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")
        ).ok
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal("intent-btc")).ok
    finally:
        conn.close()


def test_funding_before_first_generation_ignored(tmp_path: Path) -> None:
    """Row 10. Funding before the plan's created time is not a Quick loss."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="1")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 5, "1", time_ms=WALL - 500)
        book.set_position("1")
        _funding(book, "early", "-4", "BTCUSDT", WALL - 100)
        _funding(book, "later", "-0.2", "BTCUSDT", WALL + 10)
        assert _repair(conn, fp, book).ok
        assert _view(conn, fp).gross_loss_usdt == Decimal("0.2")
    finally:
        conn.close()


def test_funding_while_flat_ignored(tmp_path: Path) -> None:
    """Row 10. Funding after the Quick is flat does not add to the loss."""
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
        assert _one(conn, fp).phase == "FLAT"
        assert _view(conn, fp).gross_loss_usdt == Decimal("0.4")
        wide = _view(conn, fp, funding_attribution="symbol_all")
        assert wide.gross_loss_usdt == Decimal("5.4")
    finally:
        conn.close()


def test_funding_on_main_only_symbol_ignored(tmp_path: Path) -> None:
    """Row 35. Funding on a symbol with no Quick plan is not Quick's loss."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        _funding(book, "eth", "-5", "ETHUSDT", WALL)
        assert _admit(conn, book, fp, proposal=_deal(cap="1")).ok
        assert _view(conn, fp).gross_loss_usdt == Decimal("0")
    finally:
        conn.close()


def test_tp1_half_exit_halves_exposure(tmp_path: Path) -> None:
    """Row 11. A half TP cuts OPEN exposure in half and keeps the slot."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="tp1", client_id="cid-tp")
        book = ExchangeBook()
        _trade(book, 9, "1")
        _trade(book, 10, "-0.5", order_id="56")
        book.set_position("0.5")
        assert _ingest(conn, fp, book).ok
        item = _one(conn, fp)
        assert item.phase == "OPEN"
        assert item.exposure == Decimal("0.5")
        assert item.slot == 1
        assert item.contradicted is False
    finally:
        conn.close()


def test_full_exit_flat_zero_exposure_slot_freed(tmp_path: Path) -> None:
    """Row 11. A flat Quick holds no exposure, so the next 1U plan fits."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="1")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="close", client_id="cid-close")
        book = ExchangeBook()
        _trade(book, 9, "1")
        _trade(book, 10, "-1", order_id="56")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert _one(conn, fp).phase == "FLAT"
        assert _one(conn, fp).exposure == Decimal("0")
        assert _one(conn, fp).slot == 0
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="1"),
        ).ok
    finally:
        conn.close()


def test_fake_reader_contract_signed_qty_actual_order_id_position_side(tmp_path: Path) -> None:
    """Rows 12 and 51. The fake keeps signed qty, actualOrderId, positionSide, and prices."""
    doc = LedgerReader.__doc__ or ""
    for phrase in ("signed", "actualOrderId", "positionSide", "asset_price", "risk_u"):
        assert phrase in doc
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "-1")
        book.set_position("-1")
        assert _ingest(conn, fp, book).ok
        assert Decimal(_fill_intent(conn, 9)["qty_signed"]) == Decimal("-1")
    finally:
        conn.close()
    fake = FakeBinance()
    fake.algo_by_client[("BTCUSDT", "cid")] = {"algoId": "9", "actualOrderId": "77", "reduceOnly": True}
    body = fake.query_algo_order(symbol="BTCUSDT", client_algo_id="cid")
    assert body is not None
    assert body["actualOrderId"] == "77"
    assert "closePosition" in body and "algoStatus" in body
    side = ExchangeBook()
    side.positions = [_Pos("BTCUSDT", Decimal("0"), SERVER, "LONG")]
    assert side.position_risk(symbol="BTCUSDT")[0].position_side == "LONG"


def test_per_intent_generation_start_from_own_read(tmp_path: Path) -> None:
    """Row 13. Each plan stores the trade id from its own bound read."""
    conn, fp = _account(tmp_path)
    try:
        btc = ExchangeBook()
        _trade(btc, 10, "0", order_id="1")
        btc.set_position("0")
        assert _admit(conn, btc, fp).ok
        eth = ExchangeBook()
        _trade(eth, 10, "0", order_id="1")
        _trade(eth, 3, "0", symbol="ETHUSDT", order_id="2")
        eth.set_position("0", symbol="BTCUSDT")
        eth.set_position("0", symbol="ETHUSDT")
        assert _admit(conn, eth, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth")).ok
        starts = {
            row["symbol"]: int(row["generation_start_trade_id"])
            for row in conn.execute("SELECT symbol, generation_start_trade_id FROM assist_quick_intent_plan")
        }
        assert starts == {"BTCUSDT": 10, "ETHUSDT": 3}
    finally:
        conn.close()


def test_cursor_not_skip_rule(tmp_path: Path) -> None:
    """Row 13. applied_trade_id is not the read cursor and does not drop a lower id."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        conn.execute(
            """
            INSERT INTO assist_quick_ledger_watermark (
                venue, account_fp, symbol, stream, server_ts, last_trade_id,
                applied_trade_id, updated_at_ms
            ) VALUES (?, ?, 'BTCUSDT', 'trades', NULL, NULL, 200, ?)
            ON CONFLICT(venue, account_fp, symbol, stream) DO UPDATE SET
                applied_trade_id=excluded.applied_trade_id
            """,
            (VENUE, fp, WALL),
        )
        conn.commit()
        seen: list[int | None] = []

        class _Watch(ExchangeBook):
            def user_trades(self, *, symbol: str, from_id: int | None = None, limit: int | None = None):
                seen.append(from_id)
                return super().user_trades(symbol=symbol, from_id=from_id, limit=limit)

        book = _Watch()
        _trade(book, 105, "0.4")
        _trade(book, 101, "0.6")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        stored = {int(row["trade_id"]) for row in conn.execute("SELECT trade_id FROM assist_quick_fill")}
        assert stored == {101, 105}
        applied = conn.execute(
            """
            SELECT applied_trade_id FROM assist_quick_ledger_watermark
            WHERE symbol='BTCUSDT' AND stream='trades'
            """
        ).fetchone()
        assert int(applied["applied_trade_id"]) == 200
        assert 0 in seen and 200 not in seen
    finally:
        conn.close()


def test_no_snapshot_rows_written(tmp_path: Path) -> None:
    """Row 13. Admission does not write a snapshot ledger row."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_ledger_entry WHERE source='snapshot'"
            ).fetchone()["n"]
            == 0
        )
    finally:
        conn.close()


def test_proposal_u_used_for_cash(tmp_path: Path) -> None:
    """Row 14. A later proposal cannot shrink a booked loss by naming a larger U."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(u="1", cap="10")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 9, "1", pnl="-2")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _view(conn, fp).gross_loss_usdt == Decimal("2")
        tight = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="2", risk="1", cap="2.9"),
        )
        assert tight.reason == "u_mismatch"
        assert _plans(conn, "ETHUSDT") == 0
        still = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="2", risk="1", cap="3"),
        )
        assert still.reason == "u_mismatch"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_plain_int_rejects_non_ascii_digits() -> None:
    """Row 14. Non-ASCII digits are not an integer override."""
    assert _plain_int("10") is True
    assert _plain_int("٥") is False


def test_refused_admit_does_not_record_the_rate_cost(tmp_path: Path) -> None:
    """Row 14. A day-cap refusal does not keep the rate-window cost."""
    conn, fp = _account(tmp_path)
    try:
        use_day_cap(conn, "1", concurrent="1")
        refused = _admit(
            conn,
            ExchangeBook(),
            fp,
            proposal=_deal(risk="5", cap="1"),
            rate_windows=(_weight(1000, cost=4),),
        )
        assert refused.reason == "day_cap"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_rate_state").fetchone()["n"] == 0
    finally:
        conn.close()


def test_algo_cap_formula_pinned(tmp_path: Path) -> None:
    """Row 15. Both algo headrooms are subtracted. 200 fits, 201 does not."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.algos = [
            {"symbol": "ETHUSDT", "algoId": str(i), "reduceOnly": True, "closePosition": False}
            for i in range(189)
        ]
        assert _admit(conn, book, fp, proposal=_deal(algo="1")).ok
    finally:
        conn.close()
    tight, tight_fp = _account(tmp_path, "tight.db")
    try:
        book = ExchangeBook()
        book.algos = [
            {"symbol": "ETHUSDT", "algoId": str(i), "reduceOnly": True, "closePosition": False}
            for i in range(190)
        ]
        assert _admit(tight, book, tight_fp, proposal=_deal(algo="1")).reason == "algo_cap"
    finally:
        tight.close()


def test_budget_protect_pct_on_order_count_row(tmp_path: Path) -> None:
    """Row 16. The 40/20 budget applies to weight and to the order-count row."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, rate_windows=(_orders(100, cost=33),)).reason == "rate_budget"
    finally:
        conn.close()
    weight, weight_fp = _account(tmp_path, "weight.db")
    try:
        assert (
            _admit(weight, ExchangeBook(), weight_fp, rate_windows=(_weight(100, cost=33),)).reason
            == "rate_budget"
        )
    finally:
        weight.close()
    fit, fit_fp = _account(tmp_path, "fit.db")
    try:
        assert _admit(fit, ExchangeBook(), fit_fp, rate_windows=(_orders(100, cost=32),)).ok
    finally:
        fit.close()


def test_retry_max_counts_total_attempts(tmp_path: Path) -> None:
    """Row 17. retry_max 1 is one pre-read, then watermark, with no extra try."""
    conn, fp = _account(tmp_path)
    other = connect(tmp_path)
    try:
        book = ExchangeBook()
        seen: list[int] = []

        def bump(from_id: int | None) -> None:
            if from_id is not None:
                return
            seen.append(1)
            other.execute(
                """
                INSERT INTO assist_quick_ledger_watermark (
                    venue, account_fp, symbol, stream, server_ts, last_trade_id,
                    applied_trade_id, updated_at_ms
                ) VALUES (?, ?, 'BTCUSDT', 'positions', ?, NULL, NULL, ?)
                ON CONFLICT(venue, account_fp, symbol, stream) DO UPDATE SET
                    server_ts=excluded.server_ts
                """,
                (VENUE, fp, len(seen), len(seen)),
            )
            other.commit()

        book.on_user_trades = bump
        result = _admit(conn, book, fp, settings=replace(build_ledger_settings(), retry_max=1))
        assert result.reason == "watermark"
        assert len(seen) == 1
    finally:
        conn.close()
        other.close()


def test_ban_beats_cooldown(tmp_path: Path) -> None:
    """Row 19. A ban on one row wins over a cooldown on another."""
    conn, fp = _account(tmp_path)
    try:
        assert apply_exchange_limit(
            conn, venue=VENUE, now_ms=WALL, windows=(_weight(1000),), http_status=429, retry_after_s=None
        ).ok
        assert apply_exchange_limit(
            conn, venue=VENUE, now_ms=WALL, windows=(_orders(100),), http_status=418, retry_after_s=None
        ).ok
        assert _admit(conn, ExchangeBook(), fp, wall=WALL + 1).reason == "rate_ban"
    finally:
        conn.close()


def test_backoff_ladder_resets_after_quiet(tmp_path: Path) -> None:
    """Row 24. After the quiet gap the next delay starts at the base again."""
    conn, _fp = _account(tmp_path)
    try:
        window = _weight(1000)
        reset = replace(build_ledger_settings(), backoff_reset_s=30)
        assert apply_exchange_limit(
            conn,
            venue=VENUE,
            now_ms=WALL,
            windows=(window,),
            http_status=429,
            retry_after_s=None,
            settings=reset,
        ).ok
        quiet_at = WALL + 5_000 + 30_000
        assert apply_exchange_limit(
            conn,
            venue=VENUE,
            now_ms=quiet_at,
            windows=(window,),
            http_status=429,
            retry_after_s=None,
            settings=reset,
        ).ok
        row = conn.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(row["cooldown_until_ms"]) == quiet_at + 5_000
    finally:
        conn.close()
