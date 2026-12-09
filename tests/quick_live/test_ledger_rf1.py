"""RF1 regressions. Each test can fail when its decision or repro is reverted."""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from tests.quick_live.support import connect
from tests.quick_live.test_ledger import SERVER, VENUE, WALL, ExchangeBook, _account, use_day_cap
from tests.quick_live.test_ledger_matrix import (
    _account_cap,
    _admit,
    _deal,
    _funding,
    _ingest,
    _one,
    _own,
    _plans,
    _plant,
    _repair,
    _trade,
)
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.quick_live import ledger as ledger_mod
from jarvise_assist.quick_live.cli import clear_unresolved_command
from jarvise_assist.quick_live.ledger import (
    build_ledger_settings,
    clear_unresolved_attempt,
    project,
    unresolved_confirm,
)
from jarvise_assist.quick_live.repo import attach_ref_in_tx, set_intent_state
from jarvise_assist.quick_live.settings_inert import INERT_REGISTRY
from jarvise_ingest.db import transaction

runner = CliRunner()
_TTL_MS = 900_000


def _events(conn, kind: str | None = None) -> list[str]:
    if kind is None:
        rows = conn.execute("SELECT kind FROM assist_quick_event ORDER BY id")
    else:
        rows = conn.execute(
            "SELECT kind FROM assist_quick_event WHERE kind=? ORDER BY id",
            (kind,),
        )
    return [str(row["kind"]) for row in rows]


def _generation(conn, symbol: str = "BTCUSDT") -> int:
    row = conn.execute(
        """
        SELECT generation_start_trade_id AS start_id
        FROM assist_quick_intent_plan WHERE symbol=?
        """,
        (symbol,),
    ).fetchone()
    assert row is not None and row["start_id"] is not None
    return int(row["start_id"])


def test_d1_plan_without_attempt_expires_after_ttl(tmp_path: Path) -> None:
    """D1. No attempt, ref, or fill: flat only after the TTL. None does not expire."""
    row = next(item for item in INERT_REGISTRY if item.key == "quick_ledger_plan_no_attempt_ttl_s")
    assert (row.alias, row.default, row.minimum, row.maximum) == ("lednottl", 900, 60, 86400)
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="1")).ok
        assert project(conn, VENUE, fp, None).intents[0].phase == "PLANNED"
        early = project(conn, VENUE, fp, None, now_ms=WALL + _TTL_MS - 1)
        assert early.intents[0].phase == "PLANNED"
        assert early.quick_exposure == Decimal("1")
        expired = project(conn, VENUE, fp, None, now_ms=WALL + _TTL_MS)
        assert expired.intents[0].phase == "FLAT"
        assert expired.quick_exposure == Decimal("0")
        nxt = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="1"),
            wall=WALL + _TTL_MS,
        )
        assert nxt.ok
    finally:
        conn.close()


def test_d1_attempt_or_fill_blocks_expiry(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "d1-attempt.db")
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="sent-1", client_id="cid-sent", state="SENT", dispatch=True)
        late = project(conn, VENUE, fp, None, now_ms=WALL + _TTL_MS)
        assert late.intents[0].phase != "FLAT"
        assert late.quick_exposure == Decimal("1")
    finally:
        conn.close()
    conn, fp = _account(tmp_path, "d1-fill.db")
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        late = project(conn, VENUE, fp, None, now_ms=WALL + _TTL_MS)
        assert late.intents[0].phase != "FLAT"
        assert late.quick_exposure == Decimal("1")
    finally:
        conn.close()


def test_codex_high_1_hold_keeps_full_planned_exposure(tmp_path: Path) -> None:
    """Codex HIGH 1. A detached quarter-open still reserves the whole 4U plan."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="4", risk="4", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="trim", client_id="cid-trim")
        book = ExchangeBook()
        _trade(book, 1, "4", order_id="55")
        _trade(book, 2, "-3", order_id="56")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        set_intent_state(
            conn,
            intent_id="intent-1",
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            state="DETACHED",
            position_flat=False,
            now_ms=WALL,
        )
        assert _one(conn, fp).exposure == Decimal("4")
        use_day_cap(conn, "4", concurrent="2")
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", risk="1", cap="2"),
        )
        assert refused.reason == "day_cap"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_codex_high_2_and_d2_algo_child_off_the_open_list(tmp_path: Path) -> None:
    """D2 / Codex HIGH 2. A triggered stop that left open algos is still attributed."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 55, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        _plant(
            conn,
            fp,
            attempt_id="sl-1",
            client_id="cid-sl",
            leg="sl",
            state="SENT",
            order_id="algo:77",
        )
        book.algos = []
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "actualOrderId": "88",
            "algoStatus": "FINISHED",
        }
        _trade(book, 88, "-1", order_id="88", pnl="-3")
        _trade(book, 999, "1", order_id="999")
        book.set_position("1")
        book.calls.clear()
        assert _repair(conn, fp, book).ok
        assert book.calls.count("query_algo_order") == 1
        child = conn.execute(
            """
            SELECT exchange_id, parent_exchange_id FROM assist_quick_order_ref
            WHERE role='algo_child'
            """
        ).fetchone()
        assert child is not None
        assert (child["exchange_id"], child["parent_exchange_id"]) == ("88", "77")
        view = project(conn, VENUE, fp, None, now_ms=WALL)
        assert view.gross_loss_usdt == Decimal("3")
        assert view.open_qty("BTCUSDT") == Decimal("0")
        book.risk_by_symbol["BTCUSDT"] = "9"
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
    finally:
        conn.close()


def test_d3_first_seen_symbol_anchors_at_the_recent_trade(tmp_path: Path) -> None:
    """D3. No plan and no cursor reads the recent window, not from_id 0."""
    conn, fp = _account(tmp_path)

    class _Recent(ExchangeBook):
        def __init__(self) -> None:
            super().__init__()
            self.from_ids: list[int | None] = []

        def user_trades(self, *, symbol: str, from_id: int | None = None, limit: int | None = None):
            self.from_ids.append(from_id)
            rows = super().user_trades(symbol=symbol, from_id=from_id, limit=None)
            if from_id is None and rows:
                newest = max(int(row["id"]) for row in rows)
                rows = [row for row in rows if int(row["id"]) == newest]
            if limit is None:
                return rows
            return rows[:limit]

    try:
        book = _Recent()
        _trade(book, 1, "5", order_id="1")
        _trade(book, 100, "-5", order_id="2")
        book.set_position("0")
        assert _admit(conn, book, fp).ok
        assert book.from_ids[0] is None
        assert 0 not in book.from_ids
        stored = {int(row["trade_id"]) for row in conn.execute("SELECT trade_id FROM assist_quick_fill")}
        assert stored == {100}
        assert _generation(conn) == 100
        book.from_ids.clear()
        assert _ingest(conn, fp, book).ok
        assert 100 in book.from_ids
        assert 0 not in book.from_ids
    finally:
        conn.close()


def test_codex_high_3_and_d4_cursor_reads_generation_start(tmp_path: Path) -> None:
    """D4 / Codex HIGH 3. A later older trade is still ingested from generation start."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        assert _generation(conn) == 0
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="close", client_id="cid-close")
        book = ExchangeBook()
        _trade(book, 105, "0.4", order_id="55")
        book.set_position("0.4")
        assert _ingest(conn, fp, book).ok
        seen: list[int | None] = []

        class _Watch(ExchangeBook):
            def user_trades(self, *, symbol: str, from_id: int | None = None, limit: int | None = None):
                seen.append(from_id)
                return super().user_trades(symbol=symbol, from_id=from_id, limit=limit)

        watched = _Watch()
        watched.trades = list(book.trades)
        watched.positions = list(book.positions)
        _trade(watched, 101, "0.6", order_id="55")
        _trade(watched, 102, "-0.6", order_id="56", pnl="-3")
        watched.set_position("0.4")
        assert _ingest(conn, fp, watched).ok
        assert 0 in seen
        stored = {int(row["trade_id"]) for row in conn.execute("SELECT trade_id FROM assist_quick_fill")}
        assert stored == {101, 102, 105}
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("3")
        use_day_cap(conn, "2", concurrent="2")
        refused = _admit(
            conn,
            watched,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="2"),
        )
        assert refused.reason == "day_cap"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_d5_derived_clears_and_sticky_stays(tmp_path: Path) -> None:
    """D5. One contradiction event. Derived clears from current refs. Sticky stays latched."""

    def _clash(name: str):
        conn, fp = _account(tmp_path, name)
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="owner-1", client_id="cid-owner", state="SENT")
        _plant(conn, fp, attempt_id="other-1", client_id="cid-other", leg="sl", state="SENT")
        with transaction(conn):
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="regular",
                    exchange_id="55",
                    attempt_id="owner-1",
                    intent_id="intent-1",
                    role="created",
                    now_ms=WALL,
                )
                == "ok"
            )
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
        assert _events(conn, "contradiction") == ["contradiction"]
        assert _one(conn, fp).contradicted
        blocked = _repair(conn, fp, ExchangeBook())
        assert blocked.reason == "position_mismatch"
        assert "quarantine_on" in _events(conn)
        return conn, fp

    conn, fp = _clash("d5-clear.db")
    try:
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
        assert _repair(conn, fp, ExchangeBook()).ok
        assert _events(conn).count("contradiction") == 1
        assert "quarantine_off" in _events(conn)
        assert _one(conn, fp).contradicted is False
    finally:
        conn.close()

    conn, fp = _clash("d5-sticky.db")
    try:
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
        sticky = replace(build_ledger_settings(), quarantine_mode="sticky")
        assert _repair(conn, fp, ExchangeBook(), settings=sticky).ok
        assert "quarantine_off" not in _events(conn)
        assert _one(conn, fp, quarantine_mode="sticky").contradicted
    finally:
        conn.close()


def test_d6_clear_unresolved_requires_exact_confirm(tmp_path: Path) -> None:
    """D6. Exact confirm, one audited event, no retry, state stays SENT."""
    assert "retry" not in inspect.signature(clear_unresolved_attempt).parameters
    assert "ลองใหม่" not in inspect.getsource(clear_unresolved_attempt)
    assert "retry" not in inspect.signature(clear_unresolved_command).parameters
    assert "ลองใหม่" not in inspect.getsource(clear_unresolved_command)
    conn, fp = _account(tmp_path)
    db = tmp_path / "quick.db"
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="1")).ok
        _plant(conn, fp, attempt_id="stuck-1", client_id="cid-stuck", state="SENT", dispatch=True)
        blocked = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="1"),
        )
        assert blocked.reason == "unresolved_attempt"
        wrong = clear_unresolved_attempt(
            conn, attempt_id="stuck-1", confirm="clear-unresolved:other", now_ms=WALL
        )
        assert wrong.reason == "confirm"
        assert _events(conn, "owner_clear") == []
        missing = clear_unresolved_attempt(
            conn, attempt_id="missing-1", confirm=unresolved_confirm("missing-1"), now_ms=WALL
        )
        assert missing.reason == "missing"
    finally:
        conn.close()
    refused = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "clear-unresolved",
            "--attempt-id",
            "stuck-1",
            "--confirm",
            "nope",
            "--db",
            str(db),
        ],
    )
    assert refused.exit_code == 2
    assert json.loads(refused.stdout)["reason"] == "confirm"
    accepted = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "clear-unresolved",
            "--attempt-id",
            "stuck-1",
            "--confirm",
            "clear-unresolved:stuck-1",
            "--db",
            str(db),
        ],
    )
    assert accepted.exit_code == 0, accepted.stdout
    check = connect(tmp_path)
    try:
        assert (
            check.execute("SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='owner_clear'").fetchone()[
                "n"
            ]
            == 1
        )
        assert (
            check.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='stuck-1'").fetchone()[
                "state"
            ]
            == "SENT"
        )
        again = clear_unresolved_attempt(
            check, attempt_id="stuck-1", confirm=unresolved_confirm("stuck-1"), now_ms=WALL
        )
        assert again.ok
        assert (
            check.execute("SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='owner_clear'").fetchone()[
                "n"
            ]
            == 1
        )
        assert project(check, VENUE, fp, None, now_ms=WALL).intents[0].phase == "FLAT"
        opened = _admit(
            check,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="1"),
        )
        assert opened.ok
    finally:
        check.close()


def test_codex_high_4_tracked_set_is_recomputed_inside_the_transaction(tmp_path: Path) -> None:
    """Codex HIGH 4. A symbol admitted before the lock is included on the retry."""
    conn, fp = _account(tmp_path)
    other = connect(tmp_path)
    try:
        book = ExchangeBook()
        use_day_cap(conn, "2", concurrent="2")

        def hook(index: int) -> None:
            if index != 0:
                return
            inner = ExchangeBook()
            assert _admit(
                other,
                inner,
                fp,
                symbol="BTCUSDT",
                holder="entry-btc",
                proposal=_deal("intent-btc", cap="2"),
            ).ok
            _own(other, fp, "55", client_id="cid-btc", symbol="BTCUSDT", intent="intent-btc")
            _trade(book, 50, "1", commission="0.1")
            book.set_position("1", symbol="BTCUSDT")
            book.set_position("0", symbol="ETHUSDT")

        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="2"),
            on_before_lock=hook,
        )
        assert refused.reason == "day_cap"
        assert _plans(conn, "ETHUSDT") == 0
        assert _plans(conn, "BTCUSDT") == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 1
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("0.1")
    finally:
        conn.close()
        other.close()


def test_codex_medium_5_valuation_is_inside_the_snapshot_age(tmp_path: Path) -> None:
    """Codex MEDIUM 5. position_risk_u runs before the closing server-time sample."""
    conn, fp = _account(tmp_path)

    class _Slow(ExchangeBook):
        def position_risk_u(self, symbol: str) -> str | None:
            self.server_ms += 60_000
            return super().position_risk_u(symbol)

    try:
        book = _Slow()
        book.set_position("0")
        assert _admit(conn, book, fp).reason == "snapshot_age"
        assert _plans(conn) == 0
    finally:
        conn.close()


def test_codex_medium_6_refusal_still_ingests_every_bound_symbol(tmp_path: Path) -> None:
    """Codex MEDIUM 6. The first mismatch is kept, and later symbols plus funding are stored."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        book = ExchangeBook()
        _trade(book, 1, "1", order_id="55")
        book.set_position("5", symbol="BTCUSDT")
        _trade(book, 2, "1", symbol="ETHUSDT", order_id="77")
        book.set_position("1", symbol="ETHUSDT")
        _funding(book, "fee-eth", "-1", "ETHUSDT", SERVER)
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
        )
        assert refused.reason == "position_mismatch"
        symbols = {str(row["symbol"]) for row in conn.execute("SELECT symbol FROM assist_quick_fill")}
        assert symbols == {"BTCUSDT", "ETHUSDT"}
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_ledger_entry WHERE source='income'"
            ).fetchone()["n"]
            == 1
        )
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_codex_medium_7_created_ref_must_match_the_persisted_parent(tmp_path: Path) -> None:
    """Codex MEDIUM 7. A different created id, or a child of another parent, is parent_mismatch."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _plant(
            conn,
            fp,
            attempt_id="sl-1",
            client_id="cid-sl",
            leg="sl",
            state="SENT",
            order_id="algo:77",
        )
        with transaction(conn):
            moved = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="regular",
                exchange_id="99",
                attempt_id="att-BTCUSDT-55",
                intent_id="intent-1",
                role="created",
                now_ms=WALL,
            )
            child = attach_ref_in_tx(
                conn,
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                kind="regular",
                exchange_id="88",
                attempt_id="sl-1",
                intent_id="intent-1",
                role="algo_child",
                now_ms=WALL,
                parent_exchange_id="99",
            )
        assert moved == "parent_mismatch"
        assert child == "parent_mismatch"
        ids = {
            str(row["exchange_id"]) for row in conn.execute("SELECT exchange_id FROM assist_quick_order_ref")
        }
        assert "99" not in ids
        assert "88" not in ids
        assert _events(conn, "contradiction") == []
    finally:
        conn.close()


def test_aborted_zero_fill_is_flat_and_a_filled_abort_is_not(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "abort-empty.db")
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="aborted-1", client_id="cid-abort", state="ABORTED")
        item = _one(conn, fp)
        assert item.phase == "FLAT"
        assert item.exposure == Decimal("0")
    finally:
        conn.close()
    conn, fp = _account(tmp_path, "abort-filled.db")
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "56", leg="close", client_id="cid-close")
        book = ExchangeBook()
        _trade(book, 1, "1", order_id="55")
        _trade(book, 2, "-1", order_id="56")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        conn.execute(
            """
            UPDATE assist_quick_attempt SET state='ABORTED', terminal_outcome=NULL
            WHERE client_order_id='cid-entry'
            """
        )
        conn.commit()
        assert _one(conn, fp).phase == "WORKING"
    finally:
        conn.close()


def test_reduce_only_needs_no_risk_and_empty_symbol_is_unpriced(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "reduce.db")
    try:
        book = ExchangeBook()
        book.orders.append({"symbol": "ETHUSDT", "orderId": "9", "reduceOnly": True})
        assert _admit(conn, book, fp).ok
    finally:
        conn.close()
    conn, fp = _account(tmp_path, "opening.db")
    try:
        book = ExchangeBook()
        book.orders.append({"symbol": "ETHUSDT", "orderId": "8"})
        assert _admit(conn, book, fp).reason == "main_unpriced"
        assert _plans(conn) == 0
    finally:
        conn.close()
    conn, fp = _account(tmp_path, "blank.db")
    try:
        book = ExchangeBook()
        book.orders.append({"symbol": "", "orderId": "7"})
        assert _admit(conn, book, fp).reason == "main_unpriced"
        assert _plans(conn) == 0
    finally:
        conn.close()


def test_symbol_exclusive_uses_the_bound_read(tmp_path: Path) -> None:
    """An account-wide flat that disagrees with the bound read is a position gap.

    The admission symbol is not an exception. The old skip reached
    symbol_not_exclusive after ignoring that gap.
    """
    conn, fp = _account(tmp_path)

    class _AccountFlat(ExchangeBook):
        def position_risk(self, *, symbol: str | None = None):
            self._hit("position_risk")
            if symbol is None:
                return []
            wanted = symbol.upper()
            return [row for row in self.positions if row.symbol.upper() == wanted]

    try:
        book = _AccountFlat()
        _trade(book, 1, "1", order_id="55")
        book.set_position("1")
        assert _admit(conn, book, fp).reason == "position_disagreement"
        assert _plans(conn) == 0
    finally:
        conn.close()


def test_rolled_back_terminal_outcome_stays_unresolved(tmp_path: Path) -> None:
    """Codex r8 LOW 5. A rolled-back terminal outcome is not a cleared attempt.

    ROLLBACK TO does not move total_changes. A projection memo that omitted
    terminal_outcome kept the REJECTED view and dropped the pending entry.
    """
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _plant(
            conn,
            fp,
            attempt_id="sent-1",
            client_id="cid-sent",
            state="TERMINAL",
            outcome="FILLED",
            dispatch=True,
        )
        settings = build_ledger_settings()
        with ledger_mod._ledger_tx(conn, settings):
            before = project(conn, VENUE, fp, settings, now_ms=WALL)
            assert "BTCUSDT" in before.unresolved_symbols
            assert before.quick_exposure == Decimal("1")
            conn.execute("SAVEPOINT probe")
            conn.execute(
                """
                UPDATE assist_quick_attempt
                SET terminal_outcome='REJECTED'
                WHERE attempt_id='sent-1'
                """
            )
            mid = project(conn, VENUE, fp, settings, now_ms=WALL)
            assert "BTCUSDT" not in mid.unresolved_symbols
            conn.execute("ROLLBACK TO probe")
            after = project(conn, VENUE, fp, settings, now_ms=WALL)
            assert "BTCUSDT" in after.unresolved_symbols
            assert after.quick_exposure == Decimal("1")
    finally:
        conn.close()


def test_slot_outside_zero_or_one_is_refused(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(slot="2")).reason == "amount"
        assert _plans(conn) == 0
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(slot="1")).ok
    finally:
        conn.close()


def test_unit_step_is_not_hidden_behind_int_true() -> None:
    source = Path(ledger_mod.__file__).read_text(encoding="utf-8")
    assert "int(True)" not in source
    assert ledger_mod._ONE == 1
    assert "figure * _abs(qty - quick) / _abs(qty)" in source
    assert "figure * (_abs(qty - quick) / _abs(qty))" not in source
