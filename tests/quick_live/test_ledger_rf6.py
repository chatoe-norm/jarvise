"""RF6 regressions. Each test fails when its repro is reverted."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from tests.quick_live.test_ledger import MONO, VENUE, WALL, ExchangeBook, _account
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
