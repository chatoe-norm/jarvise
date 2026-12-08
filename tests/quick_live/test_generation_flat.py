"""Flat-generation gate. A removed check lets a protective leg through."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_ledger import MONO, VENUE, WALL, ExchangeBook, _account, _admit
from tests.quick_live.test_ledger_matrix import _deal, _ingest, _one, _own, _trade

from jarvise_assist.quick_live import ledger as ledger_mod
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    _generation_flat,
    consume_planned,
    record_attempt,
    run_fenced_dispatch,
)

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
    assert "has not ingested" in (_generation_flat.__doc__ or "")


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


def test_recheck_aborts_when_the_phase_becomes_flat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Removing the flat check lets the sender run."""
    conn, fp = _account(tmp_path, "recheck.db")
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        flag = {"flat": False}
        real = ledger_mod.project

        def forced(conn, venue, account_fp, settings=None, *, now_ms):
            view = real(conn, venue, account_fp, settings, now_ms=now_ms)
            if not flag["flat"]:
                return view
            intents = tuple(replace(item, phase="FLAT") for item in view.intents)
            return replace(view, intents=intents)

        monkeypatch.setattr(ledger_mod, "project", forced)
        sent = {"n": 0}

        def _sender(_body: bytes) -> OutcomeView:
            sent["n"] += 1
            return OutcomeView(status="FILLED")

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
            on_persisted=lambda: flag.__setitem__("flat", True),
        )
        assert dispatched.sent is False
        assert dispatched.reason == "generation_flat"
        assert sent["n"] == 0
        state = conn.execute(
            "SELECT state FROM assist_quick_attempt WHERE attempt_id='recheck-sl'"
        ).fetchone()
        assert state["state"] == "ABORTED"
    finally:
        conn.close()


def test_consume_planned_stays_planned_when_phase_is_forced_flat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp = _account(tmp_path, "consume.db")
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        recorded = record_attempt(
            conn,
            _spec(fp, int(admitted.epoch), "entry", "consume-entry"),
            signed=b"signed",
            signed_ts_ms=WALL,
            recv_window_ms=5000,
            now_wall_ms=WALL,
            now_mono_ms=MONO,
            with_planned=True,
        )
        assert recorded.ok, recorded.reason
        slot = conn.execute(
            """
            SELECT attempt_id FROM assist_quick_attempt
            WHERE leg='sl' AND state='PLANNED' AND planned_used=0
            """
        ).fetchone()
        assert slot is not None
        real = ledger_mod.project

        def forced(conn, venue, account_fp, settings=None, *, now_ms):
            view = real(conn, venue, account_fp, settings, now_ms=now_ms)
            intents = tuple(replace(item, phase="FLAT") for item in view.intents)
            return replace(view, intents=intents)

        monkeypatch.setattr(ledger_mod, "project", forced)
        flipped = consume_planned(conn, str(slot["attempt_id"]), WALL + 1)
        assert flipped.send is False
        assert flipped.reason == "generation_flat"
        kept = conn.execute(
            "SELECT state, planned_used FROM assist_quick_attempt WHERE attempt_id=?",
            (slot["attempt_id"],),
        ).fetchone()
        assert kept["state"] == "PLANNED" and int(kept["planned_used"]) == 0
    finally:
        conn.close()
