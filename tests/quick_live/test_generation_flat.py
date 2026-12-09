"""Flat-generation gate. Real rows only: a false predicate lets a protective leg through."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_ledger import MONO, VENUE, WALL, ExchangeBook, _account, _admit
from tests.quick_live.test_ledger_matrix import _deal, _ingest, _one, _own, _plant, _trade

from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    _generation_flat,
    abort_recorded_attempt,
    append_event_in_tx,
    attach_ref_in_tx,
    consume_planned,
    planned_attempt_id,
    record_attempt,
    run_fenced_dispatch,
)
from jarvise_ingest.db import transaction

pytestmark = pytest.mark.usefixtures("_no_socket")

_TTL_MS = 900_000
_LEGS = ("entry", "limit", "sl", "tp1", "tp2", "close", "trim", "cancel")
_FLAT = frozenset({"sl", "tp1", "tp2", "close", "trim"})


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _spec(fp: str, epoch: int, leg: str, attempt: str) -> AttemptSpec:
    return AttemptSpec(
        attempt_id=attempt,
        intent_id="intent-1",
        venue=VENUE,
        account_fp=fp,
        symbol="BTCUSDT",
        leg=leg,
        leg_gen=0,
        position_gen=0,
        client_order_id=f"cid-{attempt}",
        holder="entry-1",
        epoch=epoch,
        target_client_order_id="cid-target" if leg == "cancel" else None,
    )


def _record(conn, fp: str, epoch: int, leg: str, now: int, attempt: str):
    return record_attempt(
        conn,
        _spec(fp, epoch, leg, attempt),
        signed=b"signed",
        signed_ts_ms=now,
        recv_window_ms=5000,
        now_wall_ms=now,
        now_mono_ms=MONO,
    )


def _expect(result, leg: str, *, flat: bool) -> None:
    if flat and leg in _FLAT:
        assert result.ok is False
        assert result.reason == "generation_flat"
        return
    assert result.reason != "generation_flat", leg


def test_docstring_names_the_staleness_caveat() -> None:
    text = _generation_flat.__doc__ or ""
    assert "has not ingested" in text
    assert "not ingested yet" in text
    assert "unclosed" in text
    assert "generation_flat" in text
    assert "plan_expired" in text


def test_planned_and_ttl_matrix(tmp_path: Path) -> None:
    for leg in _LEGS:
        conn, fp = _account(tmp_path, f"planned-{leg}.db")
        try:
            admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
            assert admitted.ok and admitted.epoch is not None
            assert _one(conn, fp).phase == "PLANNED"
            planned = _record(conn, fp, admitted.epoch, leg, WALL, f"planned-{leg}")
            _expect(planned, leg, flat=False)
        finally:
            conn.close()
        conn, fp = _account(tmp_path, f"ttl-{leg}.db")
        try:
            admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
            assert admitted.ok and admitted.epoch is not None
            later = WALL + _TTL_MS
            assert project(conn, VENUE, fp, None, now_ms=later).intents[0].phase == "FLAT"
            expired = _record(conn, fp, admitted.epoch, leg, later, f"ttl-{leg}")
            if leg in _FLAT:
                assert expired.reason == "generation_flat"
            elif leg == "cancel":
                assert expired.reason == "plan_expired"
            else:
                assert expired.reason == "plan_expired"
        finally:
            conn.close()


def test_natural_flat_refuses_protective_legs_only(tmp_path: Path) -> None:
    for leg in _LEGS:
        conn, fp = _account(tmp_path, f"flat-{leg}.db")
        try:
            admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
            assert admitted.ok and admitted.epoch is not None
            _own(conn, fp, "55", client_id="cid-entry")
            _own(conn, fp, "56", leg="close", client_id="cid-close")
            book = ExchangeBook()
            _trade(book, 9, "1")
            _trade(book, 10, "-1", order_id="56")
            book.set_position("0")
            assert _ingest(conn, fp, book).ok
            assert _one(conn, fp).phase == "FLAT"
            result = _record(conn, fp, admitted.epoch, leg, WALL, f"flat-{leg}")
            _expect(result, leg, flat=True)
        finally:
            conn.close()


def test_working_and_open_allow_a_protective_leg(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "working.db")
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        recorded = _record(conn, fp, admitted.epoch, "entry", WALL, "working-entry")
        assert recorded.ok, recorded.reason
        assert _one(conn, fp).phase == "WORKING"
        follow = _record(conn, fp, admitted.epoch, "sl", WALL, "working-sl")
        assert follow.reason != "generation_flat"
    finally:
        conn.close()

    conn, fp = _account(tmp_path, "open.db")
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="tp1", client_id="cid-tp")
        book = ExchangeBook()
        _trade(book, 9, "1")
        _trade(book, 10, "-0.5", order_id="56")
        book.set_position("0.5")
        assert _ingest(conn, fp, book).ok
        assert _one(conn, fp).phase == "OPEN"
        follow = _record(conn, fp, admitted.epoch, "sl", WALL, "open-sl")
        assert follow.reason != "generation_flat"
        book.add_trade(11, "-0.5", order_id="99")
        assert _one(conn, fp).phase == "OPEN"
        stale = _record(conn, fp, admitted.epoch, "close", WALL, "open-close")
        assert stale.reason != "generation_flat"
    finally:
        conn.close()


def _natural_flat(tmp_path: Path, name: str):
    """Entry and stop fills net to zero, with a leftover PLANNED tp1 slot."""
    conn, fp = _account(tmp_path, name)
    admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
    assert admitted.ok and admitted.epoch is not None
    recorded = record_attempt(
        conn,
        _spec(fp, int(admitted.epoch), "entry", "flat-entry"),
        signed=b"signed",
        signed_ts_ms=WALL,
        recv_window_ms=5000,
        now_wall_ms=WALL,
        now_mono_ms=MONO,
        with_planned=True,
    )
    assert recorded.ok, recorded.reason
    conn.execute(
        """
        UPDATE assist_quick_attempt
        SET state='TERMINAL', terminal_outcome='FILLED', exchange_order_id='55'
        WHERE attempt_id='flat-entry'
        """
    )
    conn.execute(
        """
        UPDATE assist_quick_attempt SET leg='tp1'
        WHERE intent_id='intent-1' AND planned_slot='sl1'
        """
    )
    conn.commit()
    _own(conn, fp, "56", leg="sl", client_id="cid-sl-fill")
    book = ExchangeBook()
    _trade(book, 9, "1", order_id="55")
    _trade(book, 10, "-1", order_id="56")
    book.set_position("0")
    assert _ingest(conn, fp, book).ok
    return conn, fp, int(admitted.epoch)


def test_leftover_planned_tp1_is_refused_after_a_real_flat(tmp_path: Path) -> None:
    """A false predicate lets consume_planned flip the leftover slot."""
    conn, _fp, _epoch = _natural_flat(tmp_path, "leftover.db")
    try:
        assert _one(conn, _fp).phase == "WORKING"
        slot = planned_attempt_id("intent-1", "sl1")
        assert _generation_flat(
            conn,
            venue=VENUE,
            account_fp=_fp,
            intent_id="intent-1",
            leg="tp1",
            now_ms=WALL,
            attempt_id=slot,
        )
        flipped = consume_planned(conn, slot, WALL + 1)
        assert flipped.send is False
        assert flipped.reason == "generation_flat"
        kept = conn.execute(
            "SELECT state, planned_used, leg FROM assist_quick_attempt WHERE attempt_id=?",
            (slot,),
        ).fetchone()
        assert kept["leg"] == "tp1"
        assert kept["state"] == "PLANNED" and int(kept["planned_used"]) == 0
    finally:
        conn.close()


def test_close_after_natural_flat_refuses_and_cancel_does_not(tmp_path: Path) -> None:
    conn, fp, epoch = _natural_flat(tmp_path, "close-flat.db")
    try:
        closed = _record(conn, fp, epoch, "close", WALL, "flat-close")
        assert closed.ok is False and closed.reason == "generation_flat"
        cancelled = _record(conn, fp, epoch, "cancel", WALL, "flat-cancel")
        assert cancelled.reason != "generation_flat"
    finally:
        conn.close()


def test_recheck_refuses_a_recorded_stop_after_the_fill(tmp_path: Path) -> None:
    """The stop was recorded while the position was open. A false predicate sends it."""
    conn, fp = _account(tmp_path, "recheck.db")
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "99", leg="close", client_id="cid-exit")
        book = ExchangeBook()
        _trade(book, 9, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        assert _one(conn, fp).phase == "OPEN"
        sent = {"n": 0}

        def _sender(_body: bytes) -> OutcomeView:
            sent["n"] += 1
            return OutcomeView(status="FILLED")

        def _flatten() -> None:
            closing = ExchangeBook()
            _trade(closing, 10, "-1", order_id="99")
            closing.set_position("0")
            assert _ingest(conn, fp, closing).ok

        dispatched = run_fenced_dispatch(
            conn,
            _spec(fp, int(admitted.epoch), "sl", "recheck-sl"),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=_sender,
            signed_ts_ms=WALL,
            recv_window_ms=5000,
            wall_ms=lambda: WALL,
            mono_ms=lambda: MONO,
            on_persisted=_flatten,
        )
        assert dispatched.sent is False
        assert dispatched.reason == "generation_flat"
        assert sent["n"] == 0
        state = conn.execute(
            "SELECT state FROM assist_quick_attempt WHERE attempt_id='recheck-sl'"
        ).fetchone()
        assert state["state"] == "ABORTED"
        cancelled = _record(conn, fp, int(admitted.epoch), "cancel", WALL, "recheck-cancel")
        assert cancelled.reason != "generation_flat"
    finally:
        conn.close()


def test_filled_entry_without_ingested_fills_allows_the_stop(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "unfilled.db")
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        _own(conn, fp, "55", client_id="cid-entry")
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert (
            _generation_flat(
                conn,
                venue=VENUE,
                account_fp=fp,
                intent_id="intent-1",
                leg="sl",
                now_ms=WALL,
                attempt_id="missing-fills",
            )
            is False
        )
        follow = _record(conn, fp, int(admitted.epoch), "sl", WALL, "unfilled-sl")
        assert follow.reason != "generation_flat"
    finally:
        conn.close()


def test_rejected_entry_refuses_a_protective_leg(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "rejected.db")
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        _own(conn, fp, "55", client_id="cid-entry", outcome="REJECTED")
        refused = _record(conn, fp, int(admitted.epoch), "sl", WALL, "rejected-sl")
        assert refused.ok is False and refused.reason == "generation_flat"
        cancelled = _record(conn, fp, int(admitted.epoch), "cancel", WALL, "rejected-cancel")
        assert cancelled.reason != "generation_flat"
    finally:
        conn.close()


def test_expired_and_closed_keeps_plan_expired(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "expired-closed.db")
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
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
        later = WALL + _TTL_MS
        for leg in ("entry", "sl", "cancel"):
            result = _record(conn, fp, int(admitted.epoch), leg, later, f"both-{leg}")
            assert result.reason == "plan_expired", leg
    finally:
        conn.close()


def _admitted(tmp_path: Path, name: str):
    conn, fp = _account(tmp_path, name)
    admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
    assert admitted.ok and admitted.epoch is not None
    return conn, fp, int(admitted.epoch)


@pytest.mark.parametrize("outcome", ["EXPIRED", "CANCELED"])
def test_terminal_entry_without_an_ingested_fill_allows_the_stop(tmp_path: Path, outcome: str) -> None:
    """CANCELED and EXPIRED carry no executed quantity. Zero fills is unknown."""
    conn, fp, epoch = _admitted(tmp_path, f"{outcome.lower()}.db")
    try:
        _own(conn, fp, "55", client_id="cid-entry", outcome=outcome)
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        follow = _record(conn, fp, epoch, "sl", WALL, f"{outcome.lower()}-sl")
        assert follow.ok is True, follow.reason
        assert follow.reason != "generation_flat"
    finally:
        conn.close()


def test_expired_entry_with_an_ingested_partial_and_no_exit_allows_the_stop(tmp_path: Path) -> None:
    conn, fp, epoch = _admitted(tmp_path, "expired-partial.db")
    try:
        _own(conn, fp, "55", client_id="cid-entry", outcome="EXPIRED")
        book = ExchangeBook()
        _trade(book, 9, "0.4", order_id="55")
        book.set_position("0.4")
        assert _ingest(conn, fp, book).ok
        stored = conn.execute(
            "SELECT attempt_id, leg, qty_signed FROM assist_quick_fill WHERE trade_id=9"
        ).fetchone()
        assert stored is not None
        assert stored["leg"] == "entry"
        assert stored["attempt_id"] is not None
        assert Decimal(str(stored["qty_signed"])) == Decimal("0.4")
        exits = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE leg IN ('sl','tp1','tp2','close','trim')"
        ).fetchone()
        assert exits["n"] == 0
        follow = _record(conn, fp, epoch, "sl", WALL, "expired-partial-sl")
        assert follow.ok is True, follow.reason
    finally:
        conn.close()


def test_aborted_unsent_entry_refuses_a_protective_leg(tmp_path: Path) -> None:
    """ABORTED is written before SENT. A signature timestamp is not a send."""
    conn, fp, epoch = _admitted(tmp_path, "aborted.db")
    try:
        recorded = _record(conn, fp, epoch, "entry", WALL, "aborted-entry")
        assert recorded.ok, recorded.reason
        assert abort_recorded_attempt(conn, "aborted-entry", now_ms=WALL, reason="before send")
        row = conn.execute(
            """
            SELECT state, dispatch_signed_ts_ms FROM assist_quick_attempt
            WHERE attempt_id='aborted-entry'
            """
        ).fetchone()
        assert row["state"] == "ABORTED"
        assert row["dispatch_signed_ts_ms"] is not None
        assert (
            conn.execute("SELECT 1 FROM assist_quick_order_ref WHERE attempt_id='aborted-entry'").fetchone()
            is None
        )
        refused = _record(conn, fp, epoch, "sl", WALL, "aborted-sl")
        assert refused.ok is False and refused.reason == "generation_flat"
    finally:
        conn.close()


def test_rejected_entry_with_a_held_row_is_not_flat(tmp_path: Path) -> None:
    """The never-filled branch still runs the blocked check."""
    conn, fp, epoch = _admitted(tmp_path, "held.db")
    try:
        _own(conn, fp, "55", client_id="cid-entry", outcome="REJECTED")
        _plant(
            conn,
            fp,
            attempt_id="held-sl",
            client_id="cid-held",
            leg="sl",
            state="UNKNOWN_HELD",
        )
        assert (
            _generation_flat(
                conn,
                venue=VENUE,
                account_fp=fp,
                intent_id="intent-1",
                leg="sl",
                now_ms=WALL,
                attempt_id="next-sl",
            )
            is False
        )
        follow = _record(conn, fp, epoch, "sl", WALL, "held-next")
        assert follow.reason != "generation_flat"
    finally:
        conn.close()


def test_unattributed_entry_fill_is_not_a_never_filled_flat(tmp_path: Path) -> None:
    """A fill with leg entry and no attempt id still counts as open quantity."""
    conn, fp, _epoch = _admitted(tmp_path, "orphan-fill.db")
    try:
        _own(conn, fp, "55", client_id="cid-entry", outcome="REJECTED")
        conn.execute(
            """
            INSERT INTO assist_quick_fill (
                venue, account_fp, symbol, trade_id, order_id, qty_signed, price,
                realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
                intent_id, attempt_id, leg, first_seen_at_ms
            ) VALUES (?, ?, 'BTCUSDT', 9, '55', '0.4', NULL, '0', '0', 'USDT', NULL, ?,
                      'intent-1', NULL, 'entry', ?)
            """,
            (VENUE, fp, WALL, WALL),
        )
        conn.commit()
        assert (
            _generation_flat(
                conn,
                venue=VENUE,
                account_fp=fp,
                intent_id="intent-1",
                leg="sl",
                now_ms=WALL,
            )
            is False
        )
    finally:
        conn.close()


def test_resting_partial_limit_allows_a_protective_leg(tmp_path: Path) -> None:
    """The stop closed the filled part. The limit is still live, so the leg is allowed."""
    conn, fp, epoch = _admitted(tmp_path, "resting-limit.db")
    try:
        _plant(
            conn,
            fp,
            attempt_id="limit-resting",
            client_id="cid-limit",
            leg="limit",
            state="ACCEPTED_NOT_TERMINAL",
            order_id="55",
        )
        _plant(
            conn,
            fp,
            attempt_id="sl-filled",
            client_id="cid-sl-filled",
            leg="sl",
            state="TERMINAL",
            outcome="FILLED",
            order_id="56",
        )
        book = ExchangeBook()
        _trade(book, 9, "0.4", order_id="55")
        _trade(book, 10, "-0.4", order_id="56")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        resting = conn.execute(
            "SELECT state FROM assist_quick_attempt WHERE attempt_id='limit-resting'"
        ).fetchone()
        assert resting["state"] == "ACCEPTED_NOT_TERMINAL"
        assert (
            conn.execute("SELECT 1 FROM assist_quick_order_ref WHERE attempt_id='limit-resting'").fetchone()
            is not None
        )
        follow = _record(conn, fp, epoch, "sl", WALL, "resting-sl")
        assert follow.ok is True, follow.reason
        assert follow.reason != "generation_flat"
    finally:
        conn.close()


def test_released_ref_conflict_lets_the_flat_gate_fire(tmp_path: Path) -> None:
    """An active ref conflict blocks flat. A later canonical ref releases it."""
    conn, fp, epoch = _natural_flat(tmp_path, "released.db")
    try:
        _plant(
            conn,
            fp,
            attempt_id="other-1",
            client_id="cid-other",
            leg="sl",
            state="ABORTED",
        )
        with transaction(conn):
            assert (
                attach_ref_in_tx(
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
                == "conflict"
            )
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='contradiction'"
            ).fetchone()["n"]
            >= 1
        )
        assert (
            _generation_flat(
                conn,
                venue=VENUE,
                account_fp=fp,
                intent_id="intent-1",
                leg="sl",
                now_ms=WALL,
                attempt_id="during-conflict",
            )
            is False
        )
        with transaction(conn):
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="regular",
                    exchange_id="66",
                    attempt_id="other-1",
                    intent_id="intent-1",
                    role="adopted",
                    now_ms=WALL,
                )
                == "ok"
            )
        refused = _record(conn, fp, epoch, "sl", WALL, "after-release")
        assert refused.ok is False and refused.reason == "generation_flat"
    finally:
        conn.close()
