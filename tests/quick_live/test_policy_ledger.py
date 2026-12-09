"""PR-7b: the ledger calls the bot-Quick policy inside the admission transaction.

No network. Exchange reads are the local ``ExchangeBook``. ``BINANCE_*`` is unset.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from tests.quick_live.support import connect
from tests.quick_live.test_ledger import (
    MONO,
    VENUE,
    WALL,
    ExchangeBook,
    _account,
    _admit,
    _proposal,
)
from tests.quick_live.test_ledger_matrix import _deal, _own, _trade
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.quick_live.day_record import policy_slot
from jarvise_assist.quick_live.ledger import (
    Income,
    book_income,
    clear_external_ownership,
    day_gross_loss_usdt,
    external_confirm,
    ingest_fills,
    project,
    resolve_ledger_settings,
)
from jarvise_assist.quick_live.policy import day_window
from jarvise_assist.quick_live.repo import append_event_in_tx
from jarvise_ingest.db import transaction

_BANGKOK = ZoneInfo("Asia/Bangkok")
runner = CliRunner()


def _bkk(year: int, month: int, day: int, hour: int, minute: int, second: int = 0, micro: int = 0) -> int:
    moment = datetime(year, month, day, hour, minute, second, micro, tzinfo=_BANGKOK)
    return int(moment.timestamp() * 1000)


def _inert(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES (?, ?, 'test', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (key, value),
    )


def _risk(conn: sqlite3.Connection, risk: str) -> None:
    conn.execute("UPDATE assist_quick_settings SET risk_pct=? WHERE id=1", (risk,))


def _same_side(conn: sqlite3.Connection, value: str) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_config (key, value, updated_at_ms)
        VALUES ('quick_same_side_cap', ?, 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (value,),
    )


def _book(wallet: str = "200") -> ExchangeBook:
    book = ExchangeBook()
    book.wallet = Decimal(wallet)
    book.unrealized = Decimal("0")
    return book


def _day(conn: sqlite3.Connection, fp: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT day_id, day_start_ms, day_end_ms, reset_hhmm, day_start_equity,
               risk_pct_frozen, u, frozen_at_ms
        FROM assist_quick_day_record
        WHERE venue=? AND account_fp=?
        """,
        (VENUE, fp),
    ).fetchone()


def _days(conn: sqlite3.Connection, fp: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT day_id, u, risk_pct_frozen, day_start_ms, day_end_ms, frozen_at_ms
            FROM assist_quick_day_record
            WHERE venue=? AND account_fp=?
            ORDER BY day_start_ms
            """,
            (VENUE, fp),
        )
    )


def _close(
    conn: sqlite3.Connection,
    fp: str,
    book: ExchangeBook,
    *,
    intent: str,
    symbol: str,
    entry_id: str,
    exit_id: str,
    entry_trade: int,
    exit_trade: int,
    pnl: str,
    when: int,
) -> None:
    _own(conn, fp, entry_id, symbol=symbol, intent=intent, client_id=f"cid-{entry_id}")
    _own(conn, fp, exit_id, symbol=symbol, intent=intent, leg="close", client_id=f"cid-{exit_id}")
    _trade(book, entry_trade, "1", symbol=symbol, order_id=entry_id, time_ms=when)
    _trade(book, exit_trade, "-1", symbol=symbol, order_id=exit_id, pnl=pnl, time_ms=when)
    book.set_position("0", symbol=symbol)
    assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol=symbol, reader=book, now_ms=when).ok


def test_seed_risk_refuses_with_the_comparison_name(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        refused = _admit(conn, _book("100"), fp)
        assert refused.ok is False
        assert refused.reason == "policy_invalid"
        assert "cap_below_concurrent" in refused.detail
        assert _day(conn, fp) is None
    finally:
        conn.close()


def test_equity_failure_does_not_freeze(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _inert(conn, "quick_max_concurrent", "1")
        conn.commit()
        book = _book("100")
        book.equity_error = RuntimeError("down")
        refused = _admit(conn, book, fp)
        assert refused.reason == "equity_unavailable"
        assert _day(conn, fp) is None
        book.equity_error = None
        book.wallet = Decimal("-1")
        refused = _admit(conn, book, fp, holder="entry-2", proposal=_proposal("intent-2"))
        assert refused.reason == "equity_unavailable"
        assert _day(conn, fp) is None
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("reset", "before", "after"),
    [
        ("00:00", _bkk(2026, 12, 8, 23, 59, 59, 999000), _bkk(2026, 12, 9, 0, 0)),
        ("07:30", _bkk(2026, 12, 8, 7, 29, 59, 999000), _bkk(2026, 12, 8, 7, 30)),
    ],
)
def test_freeze_is_the_window_that_contains_now(tmp_path: Path, reset: str, before: int, after: int) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        _inert(conn, "quick_day_reset_time", reset)
        _inert(conn, "quick_group_same_dir_cap", "3")
        _same_side(conn, "5")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, wall=before, mono=before).ok
        first = _day(conn, fp)
        assert first is not None
        assert int(first["day_start_ms"]) <= before < int(first["day_end_ms"])
        assert str(first["reset_hhmm"]) == reset
        assert Decimal(str(first["u"])) == Decimal(1)
        assert int(first["frozen_at_ms"]) == before
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_proposal("intent-eth"),
            wall=after,
            mono=after,
        ).ok
        rows = _days(conn, fp)
        assert len(rows) == 2
        assert rows[0]["day_id"] != rows[1]["day_id"]
        assert int(rows[1]["day_start_ms"]) <= after < int(rows[1]["day_end_ms"])
    finally:
        conn.close()


def test_mid_day_risk_and_reset_do_not_move_the_frozen_u(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, wall=WALL, mono=MONO).ok
        frozen = str(_day(conn, fp)["u"])
        _risk(conn, "0.25")
        _inert(conn, "quick_day_reset_time", "07:30")
        conn.commit()
        _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_proposal("intent-eth"),
            wall=WALL + 1,
            mono=MONO + 1,
        )
        row = _day(conn, fp)
        assert str(row["u"]) == frozen
        assert str(row["reset_hhmm"]) == "00:00"
        assert Decimal(str(row["risk_pct_frozen"])) == Decimal("0.5")
    finally:
        conn.close()


def test_u_mismatch_ignores_the_caller_cap(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        conn.commit()
        book = _book()
        refused = _admit(conn, book, fp, proposal=_proposal(u="2", cap="100"))
        assert refused.reason == "u_mismatch"
        row = _day(conn, fp)
        assert row is not None and Decimal(str(row["u"])) == Decimal(1)
        assert _admit(conn, book, fp, holder="entry-2", proposal=_proposal("intent-2", u="1", cap="0.01")).ok
    finally:
        conn.close()


def test_policy_invalid_ignores_the_caller_cap(tmp_path: Path) -> None:
    for cap in ("1000", "0.01"):
        conn, fp = _account(tmp_path, f"cap-{cap}.db", policy="strict")
        try:
            refused = _admit(conn, _book("200"), fp, proposal=_proposal(cap=cap))
            assert refused.reason == "policy_invalid"
            assert "cap_below_concurrent" in refused.detail
            assert _day(conn, fp) is None
        finally:
            conn.close()


def test_incomplete_day_loss_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "jarvise_assist.quick_live.ledger.day_gross_loss_usdt",
        lambda *_args, **_kwargs: (Decimal("0"), True),
    )
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        refused = _admit(conn, _book(), fp, proposal=_deal(u="1", risk="0.2"))
        assert refused.reason == "policy_invalid"
        assert refused.detail == "gross_fee"
    finally:
        conn.close()


def test_day_loss_uses_event_time_not_all_time(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        _inert(conn, "quick_group_same_dir_cap", "3")
        _inert(conn, "quick_ledger_funding_attribution", "symbol_all")
        _same_side(conn, "5")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(risk="1", cap="10")).ok
        row = _day(conn, fp)
        start = int(row["day_start_ms"])
        end = int(row["day_end_ms"])
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="close", client_id="cid-close")
        _trade(book, 1, "1", order_id="55", pnl="-5", time_ms=start - 1)
        _trade(book, 2, "-1", order_id="56", pnl="-0.5", time_ms=end - 1)
        book.set_position("0")
        assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=end).ok
        assert book_income(
            conn, venue=VENUE, account_fp=fp, income=Income("in", "-0.4", end - 1, "BTCUSDT"), now_ms=end
        ).ok
        assert book_income(
            conn, venue=VENUE, account_fp=fp, income=Income("out", "-9", end, "BTCUSDT"), now_ms=end
        ).ok
        settings = resolve_ledger_settings(None, conn)
        loss, _bad = day_gross_loss_usdt(conn, VENUE, fp, settings, day_start_ms=start, day_end_ms=end)
        assert loss == Decimal("0.9")
        assert project(conn, VENUE, fp, settings, now_ms=end).gross_loss_usdt > loss
        admitted = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", risk="1", cap="1"),
            wall=end - 1,
            mono=end - 1,
        )
        assert admitted.ok, admitted.reason
    finally:
        conn.close()


def test_day_cap_tie_is_admitted_and_just_over_is_refused(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "tie.db", policy="strict")
    over, over_fp = _account(tmp_path, "over.db", policy="strict")
    try:
        for db in (conn, over):
            _risk(db, "0.5")
            _inert(db, "quick_group_same_dir_cap", "3")
            _same_side(db, "5")
            db.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(risk="1.04")).ok
        assert _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", risk="1.00")
        ).ok
        other = _book()
        assert _admit(over, other, over_fp, proposal=_deal(risk="1.04")).ok
        refused = _admit(
            over,
            other,
            over_fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", risk="1.01"),
        )
        assert refused.reason == "day_cap"
    finally:
        conn.close()
        over.close()


def test_exact_usdt_tie_is_admitted_and_one_unit_over_is_refused(tmp_path: Path) -> None:
    """U 0.70 and a 3.989 loss plus 0.13 U lands on 4.08. Strict > admits the tie."""
    tie, tie_fp = _account(tmp_path, "tie-usdt.db", policy="strict")
    over, over_fp = _account(tmp_path, "over-usdt.db", policy="strict")
    try:
        for db in (tie, over):
            _open_policy(db, risk="0.35")
            _inert(db, "quick_day_loss_cap_r", "0")
            _inert(db, "quick_day_loss_cap_pct", "2")
            _inert(db, "quick_cap_tol_pct", "2")
            db.commit()
        for db, fp, pnl in ((tie, tie_fp, "-3.989"), (over, over_fp, "-3.990")):
            book = _book("200")
            assert _admit(db, book, fp, proposal=_deal(u="0.70", risk="0.2")).ok
            _close(
                db,
                fp,
                book,
                intent="intent-1",
                symbol="BTCUSDT",
                entry_id="55",
                exit_id="56",
                entry_trade=1,
                exit_trade=2,
                pnl=pnl,
                when=WALL,
            )
            _finish_settle(db, fp, "intent-1", "BTCUSDT", WALL)
        tie_book = _book("200")
        admitted = _admit(
            tie,
            tie_book,
            tie_fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="0.70", risk="0.13"),
        )
        assert admitted.ok, admitted.reason
        over_book = _book("200")
        refused = _admit(
            over,
            over_book,
            over_fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="0.70", risk="0.13"),
        )
        assert refused.reason == "day_cap"
    finally:
        tie.close()
        over.close()


def test_legs_off_does_not_apply_the_caller_cap(tmp_path: Path) -> None:
    """Dropping the policy replacement and restoring ``Proposal.risk_cap_u`` fails this."""
    conn, fp = _account(tmp_path)
    try:
        book = _book("100")
        assert _admit(conn, book, fp, proposal=_deal(cap="100")).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="-5",
            when=WALL,
        )
        admitted = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", risk="1", cap="1"),
        )
        assert admitted.ok, admitted.reason
    finally:
        conn.close()


def test_streak_persists_across_reopen_and_a_late_win(tmp_path: Path) -> None:
    path = tmp_path / "streak.db"
    conn, fp = _account(tmp_path, "streak.db", policy="strict")
    try:
        _risk(conn, "0.5")
        _inert(conn, "quick_group_same_dir_cap", "3")
        _same_side(conn, "5")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(risk="0.2")).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="-0.2",
            when=WALL,
        )
        future = WALL + 50_000_000
        assert _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth", risk="0.2")
        ).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-eth",
            symbol="ETHUSDT",
            entry_id="65",
            exit_id="66",
            entry_trade=3,
            exit_trade=4,
            pnl="1",
            when=future,
        )
        assert _admit(
            conn, book, fp, symbol="SOLUSDT", holder="entry-sol", proposal=_deal("intent-sol", risk="0.2")
        ).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-sol",
            symbol="SOLUSDT",
            entry_id="75",
            exit_id="76",
            entry_trade=5,
            exit_trade=6,
            pnl="-0.2",
            when=WALL,
        )
        # A win dated after now must not reset the two losses. Dropping that
        # filter makes this admission succeed, because the win would clear the count.
        locked = _admit(
            conn, book, fp, symbol="BNBUSDT", holder="entry-bnb", proposal=_deal("intent-bnb", risk="0.2")
        )
        assert locked.reason == "streak_lock"
        # At the win's own clock the count resets. The stored lock still refuses.
        # Dropping that override admits this entry.
        after_win = _admit(
            conn,
            book,
            fp,
            symbol="BNBUSDT",
            holder="entry-bnb-2",
            proposal=_deal("intent-bnb-2", risk="0.2"),
            wall=future,
            mono=future,
        )
        assert after_win.reason == "streak_lock"
    finally:
        conn.close()
    again = connect(tmp_path, "streak.db")
    try:
        still = _admit(
            again,
            _book(),
            fp,
            symbol="XRPUSDT",
            holder="entry-xrp",
            proposal=_deal("intent-xrp", risk="0.2"),
            wall=future,
            mono=future,
        )
        assert still.reason == "streak_lock"
    finally:
        again.close()
    assert path.exists()


def test_reenable_clears_the_streak_and_not_the_day_cap(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        _inert(conn, "quick_group_same_dir_cap", "3")
        _same_side(conn, "5")
        conn.commit()
        book = _book()
        for spec in (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4),
        ):
            intent, symbol, holder, entry, exit_id, a, b = spec
            assert _admit(conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, risk="1")).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl="-1",
                when=WALL,
            )
            _finish_settle(conn, fp, intent, symbol, WALL)
        locked = _admit(
            conn, book, fp, symbol="SOLUSDT", holder="entry-sol", proposal=_deal("intent-sol", risk="1")
        )
        assert locked.reason == "streak_lock"
        from jarvise_assist.quick_live.day_record import reenable_streak

        # A close at the stamp still counts. The stamp is the next millisecond.
        stamp = WALL + 1
        ok, reason = reenable_streak(conn, venue=VENUE, account_fp=fp, now_ms=stamp)
        assert ok and reason == "reenabled"
        row = conn.execute(
            "SELECT locked, reenable_baseline_ms FROM assist_quick_streak_lock WHERE account_fp=?",
            (fp,),
        ).fetchone()
        assert int(row["locked"]) == 0 and int(row["reenable_baseline_ms"]) == stamp
        refused = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", risk="1"),
            wall=stamp,
            mono=stamp,
        )
        assert refused.reason == "day_cap"
        assert _day(conn, fp) is not None
    finally:
        conn.close()


def test_streak_reenable_command_stamps_one_clock(tmp_path: Path) -> None:
    db = tmp_path / "cli.db"
    conn, fp = _account(tmp_path, "cli.db", policy="strict")
    conn.execute(
        """
        INSERT INTO assist_quick_streak_lock (
            venue, account_fp, locked, locked_at_ms, locked_day_id,
            reenable_baseline_ms, set_by
        ) VALUES (?, ?, 1, 1, '1970-01-01', 0, 'ledger')
        """,
        (VENUE, fp),
    )
    conn.commit()
    u_before = None
    conn.close()
    preview = runner.invoke(
        app,
        ["assist", "quick-account", "streak-reenable", "--venue", VENUE, "--account-fp", fp, "--db", str(db)],
    )
    assert preview.exit_code == 2
    assert json.loads(preview.stdout)["reason"] == "confirm_with_yes"
    written = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "streak-reenable",
            "--venue",
            VENUE,
            "--account-fp",
            fp,
            "--db",
            str(db),
            "--yes",
        ],
    )
    assert written.exit_code == 0, written.stdout
    body = json.loads(written.stdout)
    again = connect(tmp_path, "cli.db")
    try:
        row = again.execute(
            "SELECT locked, reenable_baseline_ms, set_by FROM assist_quick_streak_lock WHERE account_fp=?",
            (fp,),
        ).fetchone()
        assert int(row["locked"]) == 0
        assert int(row["reenable_baseline_ms"]) == body["reenable_baseline_ms"]
        assert row["set_by"] == "owner"
        assert u_before is None
    finally:
        again.close()


def test_held_attempt_and_quarantine_keep_a_slot(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _inert(conn, "quick_max_concurrent", "1")
        # Account scope would refuse the other symbol before the policy slot count.
        _inert(conn, "quick_ledger_unresolved_scope", "symbol")
        conn.commit()
        book = _book("100")
        assert _admit(conn, book, fp).ok
        conn.execute(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
                client_order_id, state, terminal_outcome, planned_slot, planned_used,
                dispatch_signed_ts_ms, exchange_order_id, target_client_order_id,
                created_at_ms, updated_at_ms
            ) VALUES ('held-1','intent-1',?,?,?,'entry',0,0,'cid-held','SENT',NULL,NULL,0,NULL,NULL,NULL,?,?)
            """,
            (VENUE, fp, "BTCUSDT", WALL, WALL),
        )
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
        view = project(conn, VENUE, fp, None, now_ms=WALL)
        assert view.intents[0].slot == 0
        assert policy_slot(view.intents[0]) == 1
        refused = _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_proposal("intent-eth")
        )
        assert refused.reason == "max_concurrent"
    finally:
        conn.close()


@pytest.mark.parametrize("state", ["RELEASED_OPEN", "QUARANTINED", "SETTLE_PENDING"])
def test_released_quarantined_and_settling_hold_the_slot(tmp_path: Path, state: str) -> None:
    conn, fp = _account(tmp_path, f"{state}.db", policy="strict")
    try:
        _risk(conn, "0.5")
        _inert(conn, "quick_max_concurrent", "1")
        _inert(conn, "quick_group_same_dir_cap", "3")
        _same_side(conn, "5")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal()).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="0",
            when=WALL,
        )
        assert project(conn, VENUE, fp, None, now_ms=WALL).intents[0].slot == 0
        conn.execute(
            """
            INSERT INTO assist_quick_intent (
                intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms
            ) VALUES ('intent-1', ?, ?, 'BTCUSDT', 'test', ?, 1, ?)
            """,
            (VENUE, fp, state, WALL),
        )
        conn.commit()
        assert project(conn, VENUE, fp, None, now_ms=WALL).intents[0].slot == 1
        refused = _admit(conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth"))
        assert refused.reason == "max_concurrent"
    finally:
        conn.close()


def test_natural_flat_keeps_the_slot_until_losses_complete(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn, concurrent="1")
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="0",
            when=WALL,
        )
        view = project(conn, VENUE, fp, None, now_ms=WALL)
        assert view.intents[0].phase == "FLAT"
        assert view.intents[0].slot == 0
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
        )
        assert refused.reason == "max_concurrent"
        _finish_settle(conn, fp, "intent-1", "BTCUSDT", WALL)
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
        ).ok
    finally:
        conn.close()


def test_two_admissions_race_to_one_slot_and_one_day(tmp_path: Path) -> None:
    """Different equities, room for both. The first persisted U is the one that decides."""
    conn, fp = _account(tmp_path, "race.db", policy="strict")
    _open_policy(conn, concurrent="2")
    conn.close()
    barrier = threading.Barrier(2)
    results: list[object] = [None, None]
    specs = (("200", "1"), ("400", "2"))

    def _run(index: int, symbol: str, intent: str, wallet: str, unit: str) -> None:
        local = connect(tmp_path, "race.db")
        try:

            def _before(attempt: int) -> None:
                if attempt == 0:
                    barrier.wait(timeout=5)

            results[index] = _admit(
                local,
                _book(wallet),
                fp,
                symbol=symbol,
                holder=f"entry-{index}",
                proposal=_deal(intent, u=unit, risk="0.2"),
                on_before_lock=_before,
            )
        finally:
            local.close()

    threads = [
        threading.Thread(target=_run, args=(0, "BTCUSDT", "intent-btc", *specs[0])),
        threading.Thread(target=_run, args=(1, "ETHUSDT", "intent-eth", *specs[1])),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    reasons = sorted(result.reason for result in results)  # type: ignore[attr-defined]
    assert reasons == ["admitted", "u_mismatch"]
    check = connect(tmp_path, "race.db")
    try:
        rows = _days(check, fp)
        assert len(rows) == 1
        assert Decimal(str(rows[0]["u"])) in {Decimal(1), Decimal(2)}
    finally:
        check.close()


def test_smaller_group_cap_wins_and_unmapped_is_refused(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        _inert(conn, "quick_group_same_dir_cap", "1")
        _same_side(conn, "2")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal()).ok
        refused = _admit(conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_deal("intent-eth"))
        assert refused.reason == "group_cap"
        _inert(conn, "quick_group_same_dir_cap", "3")
        _same_side(conn, "1")
        conn.commit()
        refused = _admit(conn, book, fp, symbol="SOLUSDT", holder="entry-sol", proposal=_deal("intent-sol"))
        assert refused.reason == "group_cap"
        unknown = _admit(conn, book, fp, symbol="SUIUSDT", holder="entry-sui", proposal=_deal("intent-sui"))
        assert unknown.reason == "unmapped_symbol"
    finally:
        conn.close()


def test_hand_quick_is_not_a_bot_slot(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        _inert(conn, "quick_group_same_dir_cap", "1")
        conn.commit()
        conn.execute(
            """
            INSERT INTO assist_quick_trade (id, registration_id, symbol, side, status, updated_at_ms)
            VALUES ('hand-1', 'reg-1', 'ETHUSDT', 'long', 'open', ?)
            """,
            (WALL,),
        )
        conn.commit()
        assert _admit(conn, _book(), fp, proposal=_deal()).ok
    finally:
        conn.close()


def test_garbled_day_and_lock_rows_fail_closed(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp).ok
        conn.execute("UPDATE assist_quick_day_record SET u='2' WHERE account_fp=?", (fp,))
        conn.commit()
        garbled = _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_proposal("intent-eth")
        )
        assert garbled.reason == "policy_invalid"
        conn.execute("UPDATE assist_quick_day_record SET u='1' WHERE account_fp=?", (fp,))
        conn.execute(
            """
            INSERT INTO assist_quick_streak_lock (
                venue, account_fp, locked, locked_at_ms, locked_day_id,
                reenable_baseline_ms, set_by
            ) VALUES (?, ?, 1, 1, '1970-01-01', -1, 'ledger')
            """,
            (VENUE, fp),
        )
        conn.commit()
        bad_lock = _admit(
            conn, book, fp, symbol="ETHUSDT", holder="entry-eth", proposal=_proposal("intent-eth")
        )
        assert bad_lock.reason == "policy_invalid"
    finally:
        conn.close()


def test_live_venue_still_refuses_before_any_read(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, venue="live", policy="strict")
    try:
        book = _book("100")
        refused = _admit(conn, book, fp, venue="live")
        assert refused.reason == "live_admission_unavailable"
        assert book.calls == []
    finally:
        conn.close()


def test_refusal_order_streak_before_slots_before_group_before_day(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        assert _admit(
            conn, book, fp, symbol="SOLUSDT", holder="entry-sol", proposal=_deal("intent-sol", risk="0.2")
        ).ok
        for spec in (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4),
        ):
            intent, symbol, holder, entry, exit_id, a, b = spec
            assert _admit(conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, risk="0.5")).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl="-0.5",
                when=WALL,
            )
            _finish_settle(conn, fp, intent, symbol, WALL)
        _inert(conn, "quick_max_concurrent", "1")
        conn.commit()
        # An open same-direction slot, two settled losses, and a proposal over the day cap.
        assert (
            _admit(
                conn, book, fp, symbol="BNBUSDT", holder="entry-bnb", proposal=_deal("intent-bnb", risk="1")
            ).reason
            == "streak_lock"
        )
        from jarvise_assist.quick_live.day_record import reenable_streak

        stamp = WALL + 1
        assert reenable_streak(conn, venue=VENUE, account_fp=fp, now_ms=stamp)[0]
        # The open plan still holds the only slot. Dropping that check would be day_cap.
        assert (
            _admit(
                conn,
                book,
                fp,
                symbol="BNBUSDT",
                holder="entry-bnb2",
                proposal=_deal("intent-bnb2", risk="1"),
                wall=stamp,
                mono=stamp,
            ).reason
            == "max_concurrent"
        )
    finally:
        conn.close()


def test_policy_slot_counts_the_flat_hole() -> None:
    class _Intent:
        def __init__(self, slot: int, pending: bool, hold: bool) -> None:
            self.slot = slot
            self.pending = pending
            self.hold = hold

    assert policy_slot(_Intent(0, True, False)) == 1
    assert policy_slot(_Intent(0, False, True)) == 1
    assert policy_slot(_Intent(0, False, False)) == 0
    assert policy_slot(_Intent(1, False, False)) == 1


def test_two_losses_then_a_win_lock_with_no_admission_between(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        specs = (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2, "-0.2"),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4, "-0.2"),
            ("intent-sol", "SOLUSDT", "entry-sol", "75", "76", 5, 6, "1"),
        )
        for intent, symbol, holder, entry, exit_id, a, b, pnl in specs:
            assert _admit(
                conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, u="1", risk="0.2")
            ).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl=pnl,
                when=WALL + a,
            )
            _finish_settle(conn, fp, intent, symbol, WALL + a)
        locked = _admit(
            conn,
            book,
            fp,
            symbol="BNBUSDT",
            holder="entry-bnb",
            proposal=_deal("intent-bnb", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert locked.reason == "streak_lock"
    finally:
        conn.close()


def test_loss_then_win_then_loss_does_not_lock(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        specs = (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2, "-0.2"),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4, "1"),
            ("intent-sol", "SOLUSDT", "entry-sol", "75", "76", 5, 6, "-0.2"),
        )
        for intent, symbol, holder, entry, exit_id, a, b, pnl in specs:
            assert _admit(
                conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, u="1", risk="0.2")
            ).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl=pnl,
                when=WALL + a,
            )
            _finish_settle(conn, fp, intent, symbol, WALL + a)
        nxt = _admit(
            conn,
            book,
            fp,
            symbol="BNBUSDT",
            holder="entry-bnb",
            proposal=_deal("intent-bnb", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert nxt.ok, nxt.reason
    finally:
        conn.close()


def test_reenable_baseline_equal_to_the_close_still_counts(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        for spec in (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4),
        ):
            intent, symbol, holder, entry, exit_id, a, b = spec
            assert _admit(
                conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, u="1", risk="0.2")
            ).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl="-0.2",
                when=WALL,
            )
            _finish_settle(conn, fp, intent, symbol, WALL)
        from jarvise_assist.quick_live.day_record import reenable_streak

        assert reenable_streak(conn, venue=VENUE, account_fp=fp, now_ms=WALL)[0]
        locked = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="1", risk="0.2"),
            wall=WALL,
            mono=WALL,
        )
        assert locked.reason == "streak_lock"
    finally:
        conn.close()


def test_stale_clock_cannot_replace_a_newer_lock(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.day_record import PolicyWrites, persist_policy_writes

    conn, fp = _account(tmp_path, policy="strict")
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_streak_lock (
                venue, account_fp, locked, locked_at_ms, locked_day_id,
                reenable_baseline_ms, set_by
            ) VALUES (?, ?, 1, ?, ?, 0, 'ledger')
            """,
            (VENUE, fp, 5_000, "2026-12-10@0000"),
        )
        conn.commit()
        persist_policy_writes(conn, PolicyWrites(lock=(VENUE, fp, 4_000, "2026-12-09@0000", 0)))
        row = conn.execute(
            "SELECT locked, locked_at_ms, locked_day_id FROM assist_quick_streak_lock WHERE account_fp=?",
            (fp,),
        ).fetchone()
        assert int(row["locked"]) == 1
        assert int(row["locked_at_ms"]) == 5_000
        assert str(row["locked_day_id"]) == "2026-12-10@0000"
        persist_policy_writes(conn, PolicyWrites(lock=(VENUE, fp, 6_000, "2026-12-11@0000", 0)))
        moved = conn.execute(
            "SELECT locked_at_ms, locked_day_id FROM assist_quick_streak_lock WHERE account_fp=?",
            (fp,),
        ).fetchone()
        assert int(moved["locked_at_ms"]) == 6_000
        assert str(moved["locked_day_id"]) == "2026-12-11@0000"
        conn.execute(
            """
            UPDATE assist_quick_streak_lock
            SET locked=0, locked_at_ms=NULL, locked_day_id=NULL,
                reenable_baseline_ms=6000, set_by='owner'
            WHERE account_fp=?
            """,
            (fp,),
        )
        conn.commit()
        persist_policy_writes(conn, PolicyWrites(lock=(VENUE, fp, 7_000, "2026-12-12@0000", 0)))
        stale_baseline = conn.execute(
            """
            SELECT locked, locked_day_id, reenable_baseline_ms
            FROM assist_quick_streak_lock WHERE account_fp=?
            """,
            (fp,),
        ).fetchone()
        assert int(stale_baseline["locked"]) == 0
        assert stale_baseline["locked_day_id"] is None
        assert int(stale_baseline["reenable_baseline_ms"]) == 6_000
        persist_policy_writes(conn, PolicyWrites(lock=(VENUE, fp, 5_999, "2026-12-12@0000", 6_000)))
        before_baseline = conn.execute(
            "SELECT locked FROM assist_quick_streak_lock WHERE account_fp=?",
            (fp,),
        ).fetchone()
        assert int(before_baseline["locked"]) == 0
        persist_policy_writes(conn, PolicyWrites(lock=(VENUE, fp, 6_000, "2026-12-12@0000", 6_000)))
        again = conn.execute(
            """
            SELECT locked, locked_day_id, reenable_baseline_ms
            FROM assist_quick_streak_lock WHERE account_fp=?
            """,
            (fp,),
        ).fetchone()
        assert int(again["locked"]) == 1
        assert str(again["locked_day_id"]) == "2026-12-12@0000"
        assert int(again["reenable_baseline_ms"]) == 6_000
    finally:
        conn.close()


def _stored_fee(conn: sqlite3.Connection, value: str) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_config (key, value, updated_at_ms)
        VALUES ('quick_fee_bps_per_side', ?, 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (value,),
    )
    conn.commit()


@pytest.mark.parametrize(
    ("stored", "unit"),
    [
        ("nope", "1"),
        ("NaN", "1"),
        ("Infinity", "1"),
        ("0", "0.1"),
        ("-1", "0.1"),
        ("0.01", "0.1"),
        ("3", "4"),
    ],
)
def test_stored_risk_never_falls_back_to_a_default(tmp_path: Path, stored: str, unit: str) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn, risk=stored)
        refused = _admit(conn, _book("200"), fp, proposal=_deal(u=unit, risk="0.1"))
        assert refused.reason == "policy_invalid"
        assert refused.detail == "quick_risk_pct"
        assert _day(conn, fp) is None
    finally:
        conn.close()


@pytest.mark.parametrize("stored", ["junk", "-1", "0", "1", "100", "NaN"])
def test_stored_fee_never_falls_back_to_a_default(tmp_path: Path, stored: str) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _stored_fee(conn, stored)
        refused = _admit(conn, _book("200"), fp, proposal=_deal(u="1", risk="0.1"))
        assert refused.reason == "policy_invalid"
        assert refused.detail == "quick_fee_bps_per_side"
        assert _day(conn, fp) is None
    finally:
        conn.close()


def test_day_row_bounds_and_lock_window_fail_closed(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.1")).ok
        row = _day(conn, fp)
        assert row is not None
        start = int(row["day_start_ms"])
        end = int(row["day_end_ms"])
        day_id = str(row["day_id"])
        conn.execute(
            "UPDATE assist_quick_day_record SET frozen_at_ms=? WHERE account_fp=?",
            (start - 1, fp),
        )
        conn.commit()
        early = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.1"),
        )
        assert early.reason == "policy_invalid"
        conn.execute(
            "UPDATE assist_quick_day_record SET frozen_at_ms=? WHERE account_fp=?",
            (end, fp),
        )
        conn.commit()
        late = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.1"),
        )
        assert late.reason == "policy_invalid"
        conn.execute(
            "UPDATE assist_quick_day_record SET frozen_at_ms=?, day_id=? WHERE account_fp=?",
            (int(row["frozen_at_ms"]), "1999-01-01@0000", fp),
        )
        conn.commit()
        renamed = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.1"),
        )
        assert renamed.reason == "policy_invalid"
        conn.execute(
            "UPDATE assist_quick_day_record SET day_id=?, day_start_equity='0' WHERE account_fp=?",
            (day_id, fp),
        )
        conn.commit()
        zero_equity = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.1"),
        )
        assert zero_equity.reason == "policy_invalid"
        conn.execute(
            """
            UPDATE assist_quick_day_record
            SET day_start_equity=?, u=?
            WHERE account_fp=?
            """,
            (str(row["day_start_equity"]), str(row["u"]), fp),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_streak_lock (
                venue, account_fp, locked, locked_at_ms, locked_day_id,
                reenable_baseline_ms, set_by
            ) VALUES (?, ?, 1, ?, ?, 0, 'ledger')
            """,
            (VENUE, fp, end, day_id),
        )
        conn.commit()
        outside = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.1"),
        )
        assert outside.reason == "policy_invalid"
        assert outside.detail == "streak_row"
    finally:
        conn.close()


def test_symbol_all_funding_does_not_move_a_closed_loss(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _inert(conn, "quick_ledger_funding_attribution", "symbol_all")
        conn.commit()
        book = _book()
        specs = (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4),
        )
        for intent, symbol, holder, entry, exit_id, a, b in specs:
            assert _admit(
                conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, u="1", risk="0.2")
            ).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl="-0.2",
                when=WALL + a,
            )
            _finish_settle(conn, fp, intent, symbol, WALL + a)
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("credit", "0.01", WALL + 100, "BTCUSDT"),
            now_ms=WALL + 100,
        ).ok
        locked = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert locked.reason == "streak_lock"
    finally:
        conn.close()


def test_funding_without_an_exit_does_not_invent_a_close_time() -> None:
    from jarvise_assist.quick_live.day_record import _closed_rows

    class _Flat:
        phase = "FLAT"
        slot = 0
        pending = False
        hold = False
        intent_id = "intent-1"

    plan = {"intent_id": "intent-1", "planned_risk_u": "0.2", "unit_usdt": "1"}
    fill = {
        "intent_id": "intent-1",
        "leg": "entry",
        "realized_pnl": "0",
        "commission": "0",
        "commission_asset": "USDT",
        "asset_price": None,
        "event_ts_ms": 10,
    }
    funding = (("intent-1", Decimal("-0.01"), 50),)
    assert _closed_rows([_Flat()], [plan], [fill], funding, now_ms=100) == "fill_evidence_missing"
    assert _closed_rows([_Flat()], [plan], [], funding, now_ms=100) == []


def test_window_matches_day_window_for_the_frozen_clock() -> None:
    now = _bkk(2026, 12, 9, 0, 0)
    day_id, start, end = day_window(now, "00:00")
    assert start == now
    assert end > start
    assert day_id


def _open_policy(
    conn: sqlite3.Connection,
    *,
    concurrent: str | None = None,
    reset: str | None = None,
    risk: str = "0.5",
) -> None:
    _risk(conn, risk)
    _inert(conn, "quick_group_same_dir_cap", "3")
    _same_side(conn, "5")
    if concurrent is not None:
        _inert(conn, "quick_max_concurrent", concurrent)
    if reset is not None:
        _inert(conn, "quick_day_reset_time", reset)
    conn.commit()


def _finish_settle(conn: sqlite3.Connection, fp: str, intent: str, symbol: str, when: int) -> None:
    with transaction(conn):
        append_event_in_tx(
            conn,
            kind="generation_flat",
            now_ms=when,
            venue=VENUE,
            symbol=symbol,
            intent_id=intent,
            detail={"op": "losses_complete"},
        )


def test_reset_0000_to_0730_keeps_each_windows_u_and_lock(tmp_path: Path) -> None:
    """A new window must not reuse the expired row's day id or its streak lock.

    Losses at 01:00 sit in the 00:00 window and before the 07:30 window. After
    the clock crosses into the 07:30 window, that window freezes its own U and
    the old lock does not apply. Flipping live equity must not retarget U.
    """
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book("200")
        first = _bkk(2026, 12, 9, 0, 30)
        assert _admit(conn, book, fp, wall=first, mono=first, proposal=_deal(u="1", risk="0.2")).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="-0.2",
            when=_bkk(2026, 12, 9, 1, 0),
        )
        second = _bkk(2026, 12, 9, 2, 0)
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=second,
            mono=second,
        ).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-eth",
            symbol="ETHUSDT",
            entry_id="65",
            exit_id="66",
            entry_trade=3,
            exit_trade=4,
            pnl="-0.2",
            when=_bkk(2026, 12, 9, 2, 30),
        )
        locked_at = _bkk(2026, 12, 9, 6, 0)
        locked = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="1", risk="0.2"),
            wall=locked_at,
            mono=locked_at,
        )
        assert locked.reason == "streak_lock"
        _finish_settle(conn, fp, "intent-1", "BTCUSDT", _bkk(2026, 12, 9, 1, 0))
        _finish_settle(conn, fp, "intent-eth", "ETHUSDT", _bkk(2026, 12, 9, 2, 30))
        old = _day(conn, fp)
        assert old is not None and Decimal(str(old["u"])) == Decimal(1)
        old_id = str(old["day_id"])

        _inert(conn, "quick_day_reset_time", "07:30")
        conn.commit()
        book.wallet = Decimal("400")
        opened_at = _bkk(2026, 12, 10, 2, 0)
        opened = _admit(
            conn,
            book,
            fp,
            symbol="BNBUSDT",
            holder="entry-bnb",
            proposal=_deal("intent-bnb", u="2", risk="0.1"),
            wall=opened_at,
            mono=opened_at,
        )
        assert opened.ok, opened.reason
        rows = _days(conn, fp)
        assert len(rows) == 2
        assert str(rows[0]["day_id"]) == old_id
        assert str(rows[1]["day_id"]) != old_id
        assert Decimal(str(rows[0]["u"])) == Decimal(1)
        assert Decimal(str(rows[1]["u"])) == Decimal(2)
        assert int(rows[0]["day_start_ms"]) < int(rows[1]["day_start_ms"])
        lock = conn.execute(
            "SELECT locked_day_id, locked_at_ms FROM assist_quick_streak_lock WHERE account_fp=?",
            (fp,),
        ).fetchone()
        assert str(lock["locked_day_id"]) == old_id

        book.wallet = Decimal("800")
        flipped = _admit(
            conn,
            book,
            fp,
            symbol="XRPUSDT",
            holder="entry-xrp",
            proposal=_deal("intent-xrp", u="4", risk="0.1"),
            wall=opened_at + 1,
            mono=opened_at + 1,
        )
        assert flipped.reason == "u_mismatch"
        assert Decimal(str(_days(conn, fp)[1]["u"])) == Decimal(2)
    finally:
        conn.close()


def test_reset_0730_to_0000_freezes_the_new_window(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn, reset="07:30")
        book = _book("200")
        start = _bkk(2026, 12, 9, 10, 0)
        assert _admit(conn, book, fp, wall=start, mono=start, proposal=_deal(u="1", risk="0.1")).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="0",
            when=start,
        )
        _finish_settle(conn, fp, "intent-1", "BTCUSDT", start)
        _inert(conn, "quick_day_reset_time", "00:00")
        conn.commit()
        book.wallet = Decimal("400")
        opened_at = _bkk(2026, 12, 10, 8, 0)
        opened = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="2", risk="0.1"),
            wall=opened_at,
            mono=opened_at,
        )
        assert opened.ok, opened.reason
        rows = _days(conn, fp)
        assert len(rows) == 2
        assert rows[0]["day_id"] != rows[1]["day_id"]
        assert Decimal(str(rows[0]["u"])) == Decimal(1)
        assert Decimal(str(rows[1]["u"])) == Decimal(2)
        book.wallet = Decimal("800")
        flipped = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="4", risk="0.1"),
            wall=opened_at + 1,
            mono=opened_at + 1,
        )
        assert flipped.reason == "u_mismatch"
        assert Decimal(str(_days(conn, fp)[1]["u"])) == Decimal(2)
    finally:
        conn.close()


def test_new_window_day_cap_uses_the_frozen_u_not_live_equity(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book("200")
        frozen_at = _bkk(2026, 12, 9, 12, 0)
        assert _admit(conn, book, fp, wall=frozen_at, mono=frozen_at, proposal=_deal(u="1", risk="0.1")).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="0",
            when=frozen_at,
        )
        _finish_settle(conn, fp, "intent-1", "BTCUSDT", frozen_at)
        _inert(conn, "quick_day_reset_time", "07:30")
        conn.commit()
        book.wallet = Decimal("400")
        opened_at = _bkk(2026, 12, 10, 2, 0)
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="2", risk="0.1"),
            wall=opened_at,
            mono=opened_at,
        ).ok
        rows = _days(conn, fp)
        assert len(rows) == 2
        assert Decimal(str(rows[0]["u"])) == Decimal(1)
        assert Decimal(str(rows[1]["u"])) == Decimal(2)
        _close(
            conn,
            fp,
            book,
            intent="intent-eth",
            symbol="ETHUSDT",
            entry_id="65",
            exit_id="66",
            entry_trade=3,
            exit_trade=4,
            pnl="-4",
            when=opened_at,
        )
        capped = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="2", risk="0.2"),
            wall=opened_at + 1,
            mono=opened_at + 1,
        )
        assert capped.reason == "day_cap"
        book.wallet = Decimal("800")
        bypass = _admit(
            conn,
            book,
            fp,
            symbol="BNBUSDT",
            holder="entry-bnb",
            proposal=_deal("intent-bnb", u="4", risk="0.2"),
            wall=opened_at + 2,
            mono=opened_at + 2,
        )
        assert bypass.reason == "u_mismatch"
        assert Decimal(str(_days(conn, fp)[1]["u"])) == Decimal(2)
    finally:
        conn.close()


def test_future_funding_credit_cannot_flatten_a_streak_loss(tmp_path: Path) -> None:
    """A credit dated after the admission clock must not turn a loss into a flat."""
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _inert(conn, "quick_ledger_funding_attribution", "symbol_all")
        conn.commit()
        book = _book()
        specs = (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2, WALL + 1),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4, WALL + 3),
        )
        for intent, symbol, holder, entry, exit_id, a, b, when in specs:
            assert _admit(
                conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, u="1", risk="0.2")
            ).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl="-0.2",
                when=when,
            )
            _finish_settle(conn, fp, intent, symbol, when)
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("flip", "0.2", WALL + 100, "BTCUSDT"),
            now_ms=WALL + 100,
        ).ok
        settings = resolve_ledger_settings(None, conn)
        start = int(_day(conn, fp)["day_start_ms"])
        end = int(_day(conn, fp)["day_end_ms"])
        loss, bad = day_gross_loss_usdt(conn, VENUE, fp, settings, day_start_ms=start, day_end_ms=end)
        assert bad is False
        assert loss == Decimal("0.4")
        locked = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert locked.reason == "streak_lock"
    finally:
        conn.close()


def test_future_funding_debit_stays_in_the_day_loss_and_out_of_the_streak(tmp_path: Path) -> None:
    """A debit after the admission clock still adds to the day loss and does not invent a streak loss."""
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _inert(conn, "quick_max_consec_losses", "1")
        _inert(conn, "quick_ledger_funding_attribution", "symbol_all")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="0",
            when=WALL + 1,
        )
        _finish_settle(conn, fp, "intent-1", "BTCUSDT", WALL + 1)
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("later-debit", "-0.05", WALL + 100, "BTCUSDT"),
            now_ms=WALL + 100,
        ).ok
        settings = resolve_ledger_settings(None, conn)
        row = _day(conn, fp)
        loss, bad = day_gross_loss_usdt(
            conn,
            VENUE,
            fp,
            settings,
            day_start_ms=int(row["day_start_ms"]),
            day_end_ms=int(row["day_end_ms"]),
        )
        assert bad is False
        assert loss == Decimal("0.05")
        opened = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert opened.ok, opened.reason
    finally:
        conn.close()


def test_future_funding_credit_does_not_change_net_r() -> None:
    from jarvise_assist.quick_live.day_record import _closed_rows

    class _Flat:
        phase = "FLAT"
        slot = 0
        pending = False
        hold = False
        intent_id = "intent-1"

    plan = {"intent_id": "intent-1", "planned_risk_u": "0.2", "unit_usdt": "1"}
    fills = [
        {
            "intent_id": "intent-1",
            "leg": "entry",
            "realized_pnl": "0",
            "commission": "0",
            "commission_asset": "USDT",
            "asset_price": None,
            "event_ts_ms": 10,
        },
        {
            "intent_id": "intent-1",
            "leg": "close",
            "realized_pnl": "-0.2",
            "commission": "0",
            "commission_asset": "USDT",
            "asset_price": None,
            "event_ts_ms": 20,
        },
    ]
    funding = (("intent-1", Decimal("0.2"), 500),)
    assert _closed_rows([_Flat()], [plan], fills, funding, now_ms=100) == [(20, Decimal("-1"))]


@pytest.mark.parametrize(
    "stored",
    ["nope", "NaN", "Infinity", "-Infinity", "1.5", "", "0", "6", "-1", " 2"],
)
def test_stored_same_side_cap_never_falls_back(tmp_path: Path, stored: str) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _same_side(conn, stored)
        refused = _admit(conn, _book(), fp, proposal=_deal(u="1", risk="0.1"))
        assert refused.reason == "policy_invalid"
        assert refused.detail == "quick_same_side_cap"
        assert _day(conn, fp) is None
    finally:
        conn.close()


def test_missing_same_side_cap_uses_the_registry_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing row is the registry default 2. The env value and the clamp are not read."""
    monkeypatch.setenv("JARVISE_QUICK_SAME_SIDE_CAP", "5")
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _risk(conn, "0.5")
        _inert(conn, "quick_day_loss_cap_r", "4")
        _inert(conn, "quick_day_loss_cap_pct", "2")
        _inert(conn, "quick_group_same_dir_cap", "3")
        _inert(conn, "quick_max_concurrent", "3")
        conn.execute("DELETE FROM assist_quick_config WHERE key='quick_same_side_cap'")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
        ).ok
        third = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="1", risk="0.2"),
        )
        assert third.reason == "group_cap"
    finally:
        conn.close()


def test_clock_older_than_the_freeze_is_stale(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        noon = _bkk(2026, 12, 9, 12, 0)
        assert _admit(conn, book, fp, wall=noon, mono=noon, proposal=_deal(u="1", risk="0.2")).ok
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=noon - 60_000,
            mono=noon - 60_000,
        )
        assert refused.reason == "policy_invalid"
        assert refused.detail == "stale_clock"
    finally:
        conn.close()


def test_stale_clock_cannot_ignore_a_newer_lock_on_another_day(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        later = _bkk(2026, 12, 10, 12, 0)
        assert _admit(conn, book, fp, wall=later, mono=later, proposal=_deal(u="1", risk="0.2")).ok
        row = _day(conn, fp)
        assert row is not None
        conn.execute(
            """
            INSERT INTO assist_quick_streak_lock (
                venue, account_fp, locked, locked_at_ms, locked_day_id,
                reenable_baseline_ms, set_by
            ) VALUES (?, ?, 1, ?, ?, 0, 'ledger')
            """,
            (VENUE, fp, later, str(row["day_id"])),
        )
        conn.commit()
        earlier = _bkk(2026, 12, 9, 12, 0)
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=earlier,
            mono=earlier,
        )
        assert refused.reason == "policy_invalid"
        assert refused.detail == "stale_clock"
        assert len(_days(conn, fp)) == 1
    finally:
        conn.close()


def test_pre_baseline_closes_cannot_relock(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.day_record import PolicyWrites, persist_policy_writes, reenable_streak

    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        for spec in (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4),
        ):
            intent, symbol, holder, entry, exit_id, a, b = spec
            assert _admit(
                conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, u="1", risk="0.2")
            ).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl="-0.2",
                when=WALL,
            )
            _finish_settle(conn, fp, intent, symbol, WALL)
        assert (
            _admit(
                conn,
                book,
                fp,
                symbol="SOLUSDT",
                holder="entry-sol",
                proposal=_deal("intent-sol", u="1", risk="0.2"),
                wall=WALL + 10,
                mono=WALL + 10,
            ).reason
            == "streak_lock"
        )
        stamp = WALL + 11
        assert reenable_streak(conn, venue=VENUE, account_fp=fp, now_ms=stamp)[0]
        day_id = str(_day(conn, fp)["day_id"])
        persist_policy_writes(conn, PolicyWrites(lock=(VENUE, fp, stamp + 1, day_id, 0)))
        row = conn.execute(
            "SELECT locked, reenable_baseline_ms FROM assist_quick_streak_lock WHERE account_fp=?",
            (fp,),
        ).fetchone()
        assert int(row["locked"]) == 0
        assert int(row["reenable_baseline_ms"]) == stamp
        opened = _admit(
            conn,
            book,
            fp,
            symbol="BNBUSDT",
            holder="entry-bnb",
            proposal=_deal("intent-bnb", u="1", risk="0.2"),
            wall=stamp,
            mono=stamp,
        )
        assert opened.ok, opened.reason
    finally:
        conn.close()


def _external_flat(
    conn: sqlite3.Connection,
    fp: str,
    book: ExchangeBook,
    *,
    intent: str,
    symbol: str,
    holder: str,
    entry_id: str,
    exit_order: str,
    entry_trade: int,
    exit_trade: int,
    pnl: str,
    entry_when: int,
    exit_when: int,
    commission: str = "0",
    risk: str = "0.2",
) -> None:
    assert _admit(
        conn,
        book,
        fp,
        symbol=symbol,
        holder=holder,
        proposal=_deal(intent, u="1", risk=risk),
        wall=entry_when,
        mono=entry_when,
    ).ok
    _own(conn, fp, entry_id, symbol=symbol, intent=intent, client_id=f"cid-{entry_id}")
    _trade(book, entry_trade, "1", symbol=symbol, order_id=entry_id, time_ms=entry_when)
    _trade(
        book,
        exit_trade,
        "-1",
        symbol=symbol,
        order_id=exit_order,
        pnl=pnl,
        commission=commission,
        time_ms=exit_when,
    )
    book.set_position("0", symbol=symbol)
    ingested = ingest_fills(conn, venue=VENUE, account_fp=fp, symbol=symbol, reader=book, now_ms=exit_when)
    assert ingested.ok, ingested.reason
    cleared = clear_external_ownership(
        conn,
        venue=VENUE,
        account_fp=fp,
        symbol=symbol,
        confirm=external_confirm(symbol),
        now_ms=exit_when,
        reader=book,
    )
    assert cleared.ok, cleared.reason


def _link_reducing(conn: sqlite3.Connection, fp: str, symbol: str, trade_id: int, intent: str) -> None:
    updated = conn.execute(
        """
        UPDATE assist_quick_fill
        SET intent_id=?, leg='close'
        WHERE venue=? AND account_fp=? AND symbol=? AND trade_id=? AND intent_id IS NULL
        """,
        (intent, VENUE, fp, symbol, trade_id),
    )
    assert updated.rowcount == 1
    conn.commit()


def test_linked_manual_close_counts_in_the_day_cap_and_the_streak(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _inert(conn, "quick_max_consec_losses", "1")
        conn.commit()
        book = _book()
        _external_flat(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            holder="entry-1",
            entry_id="55",
            exit_order="999",
            entry_trade=11,
            exit_trade=12,
            pnl="-3",
            commission="0.01",
            entry_when=WALL,
            exit_when=WALL + 5,
        )
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("while-open", "-0.02", WALL + 1, "BTCUSDT"),
            now_ms=WALL + 5,
        ).ok
        _link_reducing(conn, fp, "BTCUSDT", 12, "intent-1")
        settings = resolve_ledger_settings(None, conn)
        row = _day(conn, fp)
        loss, bad = day_gross_loss_usdt(
            conn,
            VENUE,
            fp,
            settings,
            day_start_ms=int(row["day_start_ms"]),
            day_end_ms=int(row["day_end_ms"]),
        )
        assert bad is False
        assert loss == Decimal("3.03")
        locked = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert locked.reason == "streak_lock"
    finally:
        conn.close()


def test_flat_without_a_reducing_fill_blocks_until_it_is_linked(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        _external_flat(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            holder="entry-1",
            entry_id="55",
            exit_order="999",
            entry_trade=11,
            exit_trade=12,
            pnl="0",
            entry_when=WALL,
            exit_when=WALL,
        )
        blocked = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert blocked.reason == "policy_invalid"
        assert blocked.detail == "fill_evidence_missing"
        _link_reducing(conn, fp, "BTCUSDT", 12, "intent-1")
        opened = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert opened.ok, opened.reason
    finally:
        conn.close()


def test_missing_fill_evidence_refuses_before_the_streak(tmp_path: Path) -> None:
    """``fill_evidence_missing`` is a ``policy_invalid`` detail and wins over ``streak_lock``."""
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _inert(conn, "quick_max_consec_losses", "0")
        conn.commit()
        book = _book()
        for spec in (
            ("intent-1", "BTCUSDT", "entry-1", "55", "56", 1, 2),
            ("intent-eth", "ETHUSDT", "entry-eth", "65", "66", 3, 4),
        ):
            intent, symbol, holder, entry, exit_id, a, b = spec
            assert _admit(
                conn, book, fp, symbol=symbol, holder=holder, proposal=_deal(intent, u="1", risk="0.2")
            ).ok
            _close(
                conn,
                fp,
                book,
                intent=intent,
                symbol=symbol,
                entry_id=entry,
                exit_id=exit_id,
                entry_trade=a,
                exit_trade=b,
                pnl="-0.2",
                when=WALL,
            )
            _finish_settle(conn, fp, intent, symbol, WALL)
        _external_flat(
            conn,
            fp,
            book,
            intent="intent-sol",
            symbol="SOLUSDT",
            holder="entry-sol",
            entry_id="75",
            exit_order="999",
            entry_trade=11,
            exit_trade=12,
            pnl="-0.2",
            entry_when=WALL + 1,
            exit_when=WALL + 1,
        )
        _inert(conn, "quick_max_consec_losses", "2")
        conn.commit()
        refused = _admit(
            conn,
            book,
            fp,
            symbol="BNBUSDT",
            holder="entry-bnb",
            proposal=_deal("intent-bnb", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert refused.reason == "policy_invalid"
        assert refused.detail == "fill_evidence_missing"
    finally:
        conn.close()


def test_unrelated_external_fill_is_not_a_bot_loss(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        conn.execute(
            """
            INSERT INTO assist_quick_fill (
                venue, account_fp, symbol, trade_id, order_id, qty_signed, price,
                realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
                intent_id, attempt_id, leg, first_seen_at_ms
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)
            """,
            (VENUE, fp, "ETHUSDT", 99, "ext-eth", "-1", "1", "-50", "0", "USDT", None, WALL, WALL),
        )
        conn.commit()
        settings = resolve_ledger_settings(None, conn)
        row = _day(conn, fp)
        loss, bad = day_gross_loss_usdt(
            conn,
            VENUE,
            fp,
            settings,
            day_start_ms=int(row["day_start_ms"]),
            day_end_ms=int(row["day_end_ms"]),
        )
        assert bad is False
        assert loss == Decimal("0")
        opened = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="1", risk="0.2"),
        )
        assert opened.ok, opened.reason
    finally:
        conn.close()


def test_funding_debit_at_the_exit_millisecond_counts(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _inert(conn, "quick_max_consec_losses", "1")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        _close(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            entry_id="55",
            exit_id="56",
            entry_trade=1,
            exit_trade=2,
            pnl="-0.01",
            when=WALL + 50,
        )
        _finish_settle(conn, fp, "intent-1", "BTCUSDT", WALL + 50)
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("exit-ms", "-0.02", WALL + 50, "BTCUSDT"),
            now_ms=WALL + 50,
        ).ok
        settings = resolve_ledger_settings(None, conn)
        row = _day(conn, fp)
        loss, bad = day_gross_loss_usdt(
            conn,
            VENUE,
            fp,
            settings,
            day_start_ms=int(row["day_start_ms"]),
            day_end_ms=int(row["day_end_ms"]),
        )
        assert bad is False
        assert loss == Decimal("0.03")
        locked = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=WALL + 60,
            mono=WALL + 60,
        )
        assert locked.reason == "streak_lock"
    finally:
        conn.close()


def _store_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    if key == "quick_risk_pct":
        _risk(conn, value)
    elif key == "quick_fee_bps_per_side":
        _stored_fee(conn, value)
    elif key == "quick_same_side_cap":
        _same_side(conn, value)
    else:
        raise AssertionError(key)
    conn.commit()


@pytest.mark.parametrize(
    "text",
    ["5", "0.5", ".5", "+0.5", "-0.25", "05", "0.50", "1.25", "+.5"],
)
def test_stored_decimal_accepts_plain_text(text: str) -> None:
    """``5``, ``0.5``, and ``.5`` stay legal. A leading sign is legal too."""
    from jarvise_assist.quick_live.day_record import _stored_decimal

    assert _stored_decimal(text) == Decimal(text)


@pytest.mark.parametrize(
    "text",
    [
        "5__",
        "1_0",
        "_5",
        " 5 ",
        "5 ",
        " 5",
        "",
        "NaN",
        "Infinity",
        "-Infinity",
        "1e2",
        "1E2",
        "5e0",
        "1e0",
        "5.",
        "١.٥",
        "1_000",
    ],
)
def test_stored_decimal_refuses_non_plain_text(text: str) -> None:
    """Underscores and exponents are not a documented stored form.

    ``Decimal`` accepts ``5__``, ``1_0``, ``_5``, and ``1e2``. The strict
    reader does not. Scientific notation stays refused.
    """
    from jarvise_assist.quick_live.day_record import _stored_decimal

    assert _stored_decimal(text) is None


_MALFORMED_SETTINGS = [
    ("quick_risk_pct", "5__"),
    ("quick_risk_pct", "1_0"),
    ("quick_risk_pct", "_5"),
    ("quick_risk_pct", " 5 "),
    ("quick_risk_pct", ""),
    ("quick_risk_pct", "NaN"),
    ("quick_risk_pct", "Infinity"),
    ("quick_risk_pct", "-Infinity"),
    ("quick_risk_pct", "0.5_"),
    ("quick_risk_pct", "0_.5"),
    ("quick_risk_pct", "1__"),
    ("quick_fee_bps_per_side", "5__"),
    ("quick_fee_bps_per_side", "1_0"),
    ("quick_fee_bps_per_side", "_5"),
    ("quick_fee_bps_per_side", " 5 "),
    ("quick_fee_bps_per_side", "5 "),
    ("quick_fee_bps_per_side", " 5"),
    ("quick_fee_bps_per_side", ""),
    ("quick_fee_bps_per_side", "NaN"),
    ("quick_fee_bps_per_side", "Infinity"),
    ("quick_fee_bps_per_side", "-Infinity"),
    ("quick_fee_bps_per_side", "5e0"),
    ("quick_fee_bps_per_side", "1e2"),
    ("quick_fee_bps_per_side", "5."),
    ("quick_same_side_cap", "5__"),
    ("quick_same_side_cap", "1_0"),
    ("quick_same_side_cap", "_5"),
    ("quick_same_side_cap", " 5 "),
    ("quick_same_side_cap", " 2"),
    ("quick_same_side_cap", ""),
    ("quick_same_side_cap", "NaN"),
    ("quick_same_side_cap", "Infinity"),
    ("quick_same_side_cap", "-Infinity"),
    ("quick_same_side_cap", "2e0"),
    ("quick_same_side_cap", "1e2"),
]


@pytest.mark.parametrize(("key", "stored"), _MALFORMED_SETTINGS)
def test_malformed_stored_settings_name_the_key(tmp_path: Path, key: str, stored: str) -> None:
    """A non-plain stored value is ``policy_invalid`` and names that key."""
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _store_setting(conn, key, stored)
        refused = _admit(conn, _book(), fp, proposal=_deal(u="1", risk="0.1"))
        assert refused.reason == "policy_invalid"
        assert refused.detail == key
        assert _day(conn, fp) is None
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("key", "stored"),
    [
        ("quick_risk_pct", "0.5"),
        ("quick_risk_pct", ".5"),
        ("quick_risk_pct", "+0.5"),
        ("quick_fee_bps_per_side", "5"),
        ("quick_fee_bps_per_side", "6"),
        ("quick_same_side_cap", "5"),
        ("quick_same_side_cap", "2"),
    ],
)
def test_plain_stored_settings_still_admit(tmp_path: Path, key: str, stored: str) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _store_setting(conn, key, stored)
        assert _admit(conn, _book(), fp, proposal=_deal(u="1", risk="0.1")).ok
    finally:
        conn.close()


def test_missing_setting_rows_keep_their_rules(tmp_path: Path) -> None:
    """A missing fee or same-side row uses the registry default. Risk does not."""
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        conn.execute("DELETE FROM assist_quick_config WHERE key='quick_fee_bps_per_side'")
        conn.commit()
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        conn.execute("DELETE FROM assist_quick_config WHERE key='quick_same_side_cap'")
        conn.commit()
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
        ).ok
        conn.execute("DELETE FROM assist_quick_settings WHERE id=1")
        conn.commit()
        missing_risk = _admit(
            conn,
            book,
            fp,
            symbol="BNBUSDT",
            holder="entry-bnb",
            proposal=_deal("intent-bnb", u="1", risk="0.2"),
        )
        assert missing_risk.reason == "policy_invalid"
        assert missing_risk.detail == "quick_risk_pct"
    finally:
        conn.close()


@pytest.mark.parametrize("stored_risk", [".5", "+0.5"])
def test_day_record_plain_fraction_and_sign_still_parse(tmp_path: Path, stored_risk: str) -> None:
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        conn.execute(
            "UPDATE assist_quick_day_record SET risk_pct_frozen=? WHERE account_fp=?",
            (stored_risk, fp),
        )
        conn.commit()
        assert _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
        ).ok
    finally:
        conn.close()


def test_day_record_underscore_equity_refuses(tmp_path: Path) -> None:
    """``2_0_0`` is not stored equity of 200."""
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        conn.execute(
            "UPDATE assist_quick_day_record SET day_start_equity='2_0_0' WHERE account_fp=?",
            (fp,),
        )
        conn.commit()
        garbled = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
        )
        assert garbled.reason == "policy_invalid"
        assert garbled.detail == "day_record"
    finally:
        conn.close()


def test_day_record_refuses_scientific_notation(tmp_path: Path) -> None:
    """``1e2`` is not a stored equity, even when the unit would match 100."""
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        book = _book()
        assert _admit(conn, book, fp, proposal=_deal(u="1", risk="0.2")).ok
        conn.execute(
            """
            UPDATE assist_quick_day_record
            SET day_start_equity='1e2', u='0.5'
            WHERE account_fp=?
            """,
            (fp,),
        )
        conn.commit()
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="0.5", risk="0.2"),
        )
        assert refused.reason == "policy_invalid"
        assert refused.detail == "day_record"
    finally:
        conn.close()


def test_flat_held_attempt_still_needs_fill_evidence(tmp_path: Path) -> None:
    """A flat generation that still holds an attempt is not skipped.

    No linked reducing fill is ``fill_evidence_missing``. Once that fill is
    linked, the loss is in the day cap and the streak, and the attempt is
    still one slot.
    """
    from jarvise_assist.quick_live.day_record import reenable_streak

    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn, concurrent="2")
        _inert(conn, "quick_max_consec_losses", "1")
        _inert(conn, "quick_ledger_unresolved_scope", "symbol")
        conn.commit()
        book = _book()
        _external_flat(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            holder="entry-1",
            entry_id="55",
            exit_order="999",
            entry_trade=11,
            exit_trade=12,
            pnl="-0.2",
            entry_when=WALL,
            exit_when=WALL + 5,
        )
        conn.execute(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
                client_order_id, state, terminal_outcome, planned_slot, planned_used,
                dispatch_signed_ts_ms, exchange_order_id, target_client_order_id,
                created_at_ms, updated_at_ms
            ) VALUES ('held-1','intent-1',?,?,?,'entry',0,0,'cid-held','SENT',NULL,NULL,0,NULL,NULL,NULL,?,?)
            """,
            (VENUE, fp, "BTCUSDT", WALL, WALL),
        )
        conn.commit()
        view = project(conn, VENUE, fp, None, now_ms=WALL + 5)
        flat = next(item for item in view.intents if item.intent_id == "intent-1")
        assert flat.phase == "FLAT"
        assert flat.slot == 0
        assert policy_slot(flat) == 1
        blocked = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert blocked.reason == "policy_invalid"
        assert blocked.detail == "fill_evidence_missing"
        _link_reducing(conn, fp, "BTCUSDT", 12, "intent-1")
        settings = resolve_ledger_settings(None, conn)
        row = _day(conn, fp)
        loss, bad = day_gross_loss_usdt(
            conn,
            VENUE,
            fp,
            settings,
            day_start_ms=int(row["day_start_ms"]),
            day_end_ms=int(row["day_end_ms"]),
        )
        assert bad is False
        assert loss == Decimal("0.2")
        locked = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=WALL + 10,
            mono=WALL + 10,
        )
        assert locked.reason == "streak_lock"
        stamp = WALL + 11
        assert reenable_streak(conn, venue=VENUE, account_fp=fp, now_ms=stamp)[0]
        _inert(conn, "quick_max_consec_losses", "0")
        conn.commit()
        opened = _admit(
            conn,
            book,
            fp,
            symbol="SOLUSDT",
            holder="entry-sol",
            proposal=_deal("intent-sol", u="1", risk="0.2"),
            wall=stamp,
            mono=stamp,
        )
        assert opened.ok, opened.reason
        again = project(conn, VENUE, fp, None, now_ms=stamp)
        held = next(item for item in again.intents if item.intent_id == "intent-1")
        assert policy_slot(held) == 1
    finally:
        conn.close()


def test_funding_debit_on_the_settle_boundary_counts(tmp_path: Path) -> None:
    """A linked exit that shares the settle boundary keeps that funding debit.

    ``open_window`` counts it in the day loss and the streak. A debit printed
    after the boundary is a different case and is not this row.
    """
    conn, fp = _account(tmp_path, policy="strict")
    try:
        _open_policy(conn)
        _inert(conn, "quick_max_consec_losses", "1")
        _inert(conn, "quick_ledger_funding_attribution", "open_window")
        conn.commit()
        book = _book()
        boundary = WALL + 50
        _external_flat(
            conn,
            fp,
            book,
            intent="intent-1",
            symbol="BTCUSDT",
            holder="entry-1",
            entry_id="55",
            exit_order="999",
            entry_trade=11,
            exit_trade=12,
            pnl="0",
            entry_when=WALL,
            exit_when=boundary,
        )
        fill = conn.execute(
            "SELECT event_ts_ms, intent_id FROM assist_quick_fill WHERE trade_id=12"
        ).fetchone()
        assert int(fill["event_ts_ms"]) == boundary
        assert fill["intent_id"] is None
        settle = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind='external_settle'"
        ).fetchone()
        assert json.loads(str(settle["detail_json"]))["boundary_ts_ms"] == boundary
        _link_reducing(conn, fp, "BTCUSDT", 12, "intent-1")
        assert book_income(
            conn,
            venue=VENUE,
            account_fp=fp,
            income=Income("boundary-debit", "-0.05", boundary, "BTCUSDT"),
            now_ms=boundary,
        ).ok
        settings = resolve_ledger_settings(None, conn)
        row = _day(conn, fp)
        loss, bad = day_gross_loss_usdt(
            conn,
            VENUE,
            fp,
            settings,
            day_start_ms=int(row["day_start_ms"]),
            day_end_ms=int(row["day_end_ms"]),
        )
        assert bad is False
        assert loss == Decimal("0.05")
        locked = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", u="1", risk="0.2"),
            wall=boundary + 10,
            mono=boundary + 10,
        )
        assert locked.reason == "streak_lock"
    finally:
        conn.close()
