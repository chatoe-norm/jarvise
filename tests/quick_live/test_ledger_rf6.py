"""RF6 regressions. Each test fails when its repro is reverted."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from tests.quick_live.test_ledger import MONO, SERVER, VENUE, WALL, ExchangeBook, _account, _Pos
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

from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.ledger import (
    build_ledger_settings,
    clear_external_ownership,
    external_confirm,
    project,
)
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    append_event_in_tx,
    attach_ref_in_tx,
    record_attempt,
    run_fenced_dispatch,
    set_intent_state,
)
from jarvise_ingest.db import transaction

_ACK = WALL + 1_000


def _attempts(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM assist_quick_attempt").fetchone()["n"])


def _events(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event").fetchone()["n"])


def _details(conn, kind: str) -> list[dict[str, object]]:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind=? ORDER BY id",
        (kind,),
    ).fetchall()
    return [json.loads(str(row["detail_json"])) for row in rows]


def _external_book(conn, fp) -> ExchangeBook:
    """Quick buy, then an unattributed sell that leaves the exchange flat."""
    assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
    _own(conn, fp, "55", client_id="cid-entry")
    book = ExchangeBook()
    _trade(book, 11, "1", order_id="55")
    _trade(book, 12, "-1", order_id="999")
    book.set_position("0")
    assert _ingest(conn, fp, book).ok
    return book


def _clash_entry(conn, fp) -> None:
    """A second attempt claims the entry order. The ref stays with the first."""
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


def _closed_flat(conn, fp) -> tuple[ExchangeBook, int]:
    """Admit, fill, external flatten, and acknowledge. Returns the book and epoch."""
    admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="1", risk="4", cap="100"))
    assert admitted.ok and admitted.epoch is not None
    _own(conn, fp, "55", client_id="cid-entry")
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
    return book, admitted.epoch


def _spec(fp: str, epoch: int, attempt_id: str, client_id: str) -> AttemptSpec:
    return AttemptSpec(
        attempt_id=attempt_id,
        intent_id="intent-1",
        venue=VENUE,
        account_fp=fp,
        symbol="BTCUSDT",
        leg="limit",
        leg_gen=0,
        position_gen=0,
        client_order_id=client_id,
        holder="entry-1",
        epoch=epoch,
    )


def test_closed_generation_order_stays_priced_as_main(tmp_path: Path) -> None:
    """Codex r10 HIGH. A cleared generation's open order is Main risk.

    BTC is flat in Quick's books. Its 9U order still counts, so ETH is refused
    at an account cap of 3U (order 9 + headroom 1 + proposal 1).
    """
    conn, fp = _account(tmp_path)
    try:
        book, _epoch = _closed_flat(conn, fp)
        conn.execute(
            """
            UPDATE assist_quick_fill
            SET intent_id='intent-1', leg='close'
            WHERE venue=? AND account_fp=? AND symbol='BTCUSDT' AND trade_id=12
              AND intent_id IS NULL
            """,
            (VENUE, fp),
        )
        conn.commit()
        _plant(
            conn,
            fp,
            attempt_id="rest-limit",
            client_id="cid-rest",
            leg="limit",
            state="TERMINAL",
            outcome="FILLED",
        )
        _plant(
            conn,
            fp,
            attempt_id="rest-algo",
            client_id="cid-algo",
            leg="sl",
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
                    kind="regular",
                    exchange_id="70",
                    attempt_id="rest-limit",
                    intent_id="intent-1",
                    role="created",
                    now_ms=_ACK,
                )
                == "ok"
            )
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="algo",
                    exchange_id="80",
                    attempt_id="rest-algo",
                    intent_id="intent-1",
                    role="created",
                    now_ms=_ACK,
                )
                == "ok"
            )
        book.orders = [{"symbol": "BTCUSDT", "orderId": "70", "risk_u": "9"}]
        view = project(conn, VENUE, fp, None, now_ms=_ACK)
        assert ("BTCUSDT", "70") not in view.quick_orders
        assert ("BTCUSDT", "80") not in view.quick_algos
        assert view.quick_exposure == Decimal("0")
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


def test_closed_generation_refuses_dispatch_before_send(tmp_path: Path) -> None:
    """Codex r10 HIGH. A new attempt on a cleared intent never reaches the sender."""
    conn, fp = _account(tmp_path)
    try:
        _book, epoch = _closed_flat(conn, fp)
        before = _attempts(conn)
        sent = {"n": 0}

        def _sender(_body: bytes) -> OutcomeView:
            sent["n"] += 1
            return OutcomeView(status="FILLED")

        dispatched = run_fenced_dispatch(
            conn,
            _spec(fp, epoch, "attempt-late", "cid-late"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=_sender,
            signed_ts_ms=_ACK,
            recv_window_ms=5000,
            wall_ms=lambda: _ACK,
            mono_ms=lambda: MONO,
        )
        assert dispatched.sent is False
        assert dispatched.reason == "generation_closed"
        assert "send" not in dispatched.trace
        assert sent["n"] == 0
        assert _attempts(conn) == before
        direct = record_attempt(
            conn,
            _spec(fp, epoch, "attempt-late-2", "cid-late-2"),
            signed=b"signed",
            signed_ts_ms=_ACK,
            recv_window_ms=5000,
            now_wall_ms=_ACK,
            now_mono_ms=MONO,
        )
        assert direct.reason == "generation_closed"
        assert _attempts(conn) == before
    finally:
        conn.close()


def test_recheck_refuses_a_generation_closed_after_persist(tmp_path: Path) -> None:
    """The pre-send recheck aborts an attempt if the generation closes after persist."""
    conn, fp = _account(tmp_path)
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        sent = {"n": 0}

        def _sender(_body: bytes) -> OutcomeView:
            sent["n"] += 1
            return OutcomeView(status="FILLED")

        def _close_after_persist() -> None:
            with transaction(conn):
                append_event_in_tx(
                    conn,
                    kind="external_settle",
                    now_ms=WALL,
                    venue=VENUE,
                    symbol="BTCUSDT",
                    intent_id="intent-1",
                    detail={
                        "op": "external_settle",
                        "through_trade_id": 0,
                        "boundary_ts_ms": WALL,
                        "known_trade_ids": [],
                    },
                )

        dispatched = run_fenced_dispatch(
            conn,
            _spec(fp, admitted.epoch, "attempt-race", "cid-race"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=_sender,
            signed_ts_ms=WALL,
            recv_window_ms=5000,
            wall_ms=lambda: WALL,
            mono_ms=lambda: MONO,
            on_persisted=_close_after_persist,
        )
        assert dispatched.sent is False
        assert dispatched.reason == "generation_closed"
        assert sent["n"] == 0
        state = conn.execute(
            "SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-race'"
        ).fetchone()
        assert state is not None and state["state"] == "ABORTED"
    finally:
        conn.close()


def test_symbol_scope_keeps_exposure_floor_for_a_pending_closed_generation(tmp_path: Path) -> None:
    """Claude r12 LOW. Symbol scope still counts a maybe-sent attempt after clear."""
    conn, fp = _account(tmp_path)
    try:
        book, _epoch = _closed_flat(conn, fp)
        # The close has to be linked. An unlinked reducing fill is
        # fill_evidence_missing and never reaches the exposure floor.
        conn.execute(
            """
            UPDATE assist_quick_fill
            SET intent_id='intent-1', leg='close'
            WHERE venue=? AND account_fp=? AND symbol='BTCUSDT' AND trade_id=12
              AND intent_id IS NULL
            """,
            (VENUE, fp),
        )
        conn.commit()
        scoped = replace(
            build_ledger_settings(),
            unresolved_scope="symbol",
            account_risk_cap_u=Decimal("3"),
        )
        flat = project(conn, VENUE, fp, scoped, now_ms=_ACK)
        assert flat.quick_exposure == Decimal("0")
        _plant(
            conn,
            fp,
            attempt_id="maybe-limit",
            client_id="cid-maybe",
            leg="limit",
            state="SENT",
            dispatch=True,
        )
        held = project(conn, VENUE, fp, scoped, now_ms=_ACK)
        intent = next(item for item in held.intents if item.intent_id == "intent-1")
        assert intent.phase == "FLAT"
        assert intent.pending
        assert intent.hold is False
        assert intent.exposure == Decimal("4")
        eth = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=scoped,
        )
        assert eth.reason == "account_cap"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_symbol_scope_keeps_exposure_floor_for_a_held_closed_generation(tmp_path: Path) -> None:
    """Claude r12 LOW. A held closed generation keeps the exposure floor."""
    conn, fp = _account(tmp_path)
    try:
        book, _epoch = _closed_flat(conn, fp)
        # Linked close, same as the pending case. The exposure floor is what this checks.
        conn.execute(
            """
            UPDATE assist_quick_fill
            SET intent_id='intent-1', leg='close'
            WHERE venue=? AND account_fp=? AND symbol='BTCUSDT' AND trade_id=12
              AND intent_id IS NULL
            """,
            (VENUE, fp),
        )
        conn.commit()
        set_intent_state(
            conn,
            intent_id="intent-1",
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            state="DETACHED",
            position_flat=True,
            now_ms=_ACK,
        )
        scoped = replace(
            build_ledger_settings(),
            unresolved_scope="symbol",
            account_risk_cap_u=Decimal("3"),
        )
        held = project(conn, VENUE, fp, scoped, now_ms=_ACK)
        intent = next(item for item in held.intents if item.intent_id == "intent-1")
        assert intent.phase == "FLAT"
        assert intent.pending is False
        assert intent.hold
        assert intent.exposure == Decimal("4")
        eth = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=scoped,
        )
        assert eth.reason == "account_cap"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_clear_refuses_while_a_ref_conflict_is_pending(tmp_path: Path) -> None:
    """Codex r10 MEDIUM. An external clear does not ack a separate ownership conflict."""
    conn, fp = _account(tmp_path)
    try:
        book = _external_book(conn, fp)
        _clash_entry(conn, fp)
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
        assert refused.reason == "ref_conflict"
        assert refused.ok is False
        assert _events(conn) == before
        assert _details(conn, "external_settle") == []
        eth = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert eth.reason == "position_mismatch"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_ref_conflict_at_zero_qty_is_an_account_mismatch(tmp_path: Path) -> None:
    """C3. A flat exchange with Quick quantity 0 still refuses on a ref conflict."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        _trade(book, 10, "1", order_id="55")
        _trade(book, 11, "-1", order_id="999")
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
        conn.execute(
            """
            UPDATE assist_quick_fill
            SET intent_id='intent-1', attempt_id='att-BTCUSDT-55', leg='close'
            WHERE trade_id=11 AND intent_id IS NULL
            """
        )
        conn.commit()
        _clash_entry(conn, fp)
        owned = next(
            item
            for item in project(conn, VENUE, fp, None, now_ms=_ACK).intents
            if item.intent_id == "intent-1"
        )
        assert owned.open_qty == Decimal("0")
        assert owned.ref_conflict
        eth = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert eth.reason == "position_mismatch"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_clear_refuses_in_hedge_mode(tmp_path: Path) -> None:
    """Claude r12 LOW. A long and a short that net to zero are not flat."""
    conn, fp = _account(tmp_path)
    try:
        book = _external_book(conn, fp)
        book.positions = [
            _Pos("BTCUSDT", Decimal("1"), SERVER, "LONG"),
            _Pos("BTCUSDT", Decimal("-1"), SERVER, "SHORT"),
        ]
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
        assert refused.ok is False
        assert _events(conn) == before
        book.set_position("0")
        cleared = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert cleared.reason == "cleared"
        assert cleared.ok
    finally:
        conn.close()


def test_clear_refuses_when_a_snapshot_trade_is_unstored(tmp_path: Path) -> None:
    """Claude r12 LOW. A zero-qty trade the ledger has not stored blocks the ack."""
    conn, fp = _account(tmp_path)
    try:
        book = _external_book(conn, fp)
        _trade(book, 13, "0", order_id="1000")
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
        assert refused.reason == "stale_facts"
        assert refused.ok is False
        assert _events(conn) == before
        assert "BTCUSDT" in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
    finally:
        conn.close()


def test_clear_refuses_when_position_versions_disagree(tmp_path: Path) -> None:
    """Claude r12 LOW. Equal quantity with a newer account version is not the same flat."""
    conn, fp = _account(tmp_path)
    try:
        book = _external_book(conn, fp)

        def _bump(symbol: str | None) -> None:
            if symbol is not None:
                return
            for row in book.positions:
                row.update_time_ms = SERVER + 5

        book.on_position = _bump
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
        assert refused.reason == "position_disagreement"
        assert refused.ok is False
        assert _events(conn) == before
    finally:
        conn.close()


def test_repeat_clear_is_already_cleared(tmp_path: Path) -> None:
    """A second ack writes nothing and is not reported as cleared."""
    conn, fp = _account(tmp_path)
    try:
        book, _epoch = _closed_flat(conn, fp)
        assert "BTCUSDT" not in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
        before = _events(conn)
        again = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert again.reason == "already_cleared"
        assert again.ok is False
        assert _events(conn) == before
    finally:
        conn.close()


def test_late_preclear_fill_makes_a_repeat_clear_settlement_contradicted(tmp_path: Path) -> None:
    """A no-op ack of a still-quarantined close is not 'cleared'."""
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
        assert cleared.reason == "cleared"
        _trade(book, 12, "0.5", order_id="55", time_ms=WALL)
        _trade(book, 13, "-0.5", order_id="998", time_ms=WALL)
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert "BTCUSDT" in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
        before = _events(conn)
        again = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK + 1,
            reader=book,
        )
        assert again.reason == "settlement_contradicted"
        assert again.ok is False
        assert _events(conn) == before
        assert "BTCUSDT" in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
    finally:
        conn.close()


def test_clear_stores_ids_above_the_generation_floor(tmp_path: Path) -> None:
    """Known ids are strictly above the floor. The floor id does not re-quarantine."""
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        _trade(book, 20, "0")
        assert _admit(conn, book, fp, proposal=_deal(cap="100")).ok
        start = conn.execute(
            "SELECT generation_start_trade_id FROM assist_quick_intent_plan WHERE intent_id='intent-1'"
        ).fetchone()
        assert start is not None and int(start["generation_start_trade_id"]) == 20
        _own(conn, fp, "55", client_id="cid-entry")
        _trade(book, 21, "1", order_id="55")
        _trade(book, 22, "-1", order_id="999")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        conn.execute(
            """
            INSERT INTO assist_quick_fill (
                venue, account_fp, symbol, trade_id, order_id, qty_signed, price,
                realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
                intent_id, attempt_id, leg, first_seen_at_ms
            ) VALUES (?,?, 'BTCUSDT', 4, '1', '0', NULL, '0', '0', 'USDT', NULL, ?, NULL, NULL, NULL, ?)
            """,
            (VENUE, fp, WALL, WALL),
        )
        conn.commit()
        cleared = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
        )
        assert cleared.reason == "cleared"
        assert cleared.ok
        stored_floor = conn.execute("SELECT trade_id FROM assist_quick_fill WHERE trade_id=20").fetchone()
        assert stored_floor is not None
        for kind in ("owner_clear", "external_settle"):
            detail = _details(conn, kind)[-1]
            assert detail["prior_state"] == "contradicted"
            assert detail["known_trade_ids"] == [21, 22]
            assert 20 not in detail["known_trade_ids"]
        released = project(conn, VENUE, fp, None, now_ms=_ACK)
        assert "BTCUSDT" not in released.contradicted_symbols
    finally:
        conn.close()


def test_clear_refuses_when_known_ids_exceed_the_cap(tmp_path: Path) -> None:
    """More ids than quick_ledger_settle_known_ids_max refuses. Nothing is truncated."""
    conn, fp = _account(tmp_path)
    try:
        book = _external_book(conn, fp)
        before = _events(conn)
        capped = replace(build_ledger_settings(), settle_known_ids_max=1)
        refused = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=_ACK,
            reader=book,
            settings=capped,
        )
        assert refused.reason == "known_ids"
        assert refused.ok is False
        assert _events(conn) == before
        assert "BTCUSDT" in project(conn, VENUE, fp, None, now_ms=_ACK).contradicted_symbols
    finally:
        conn.close()
