"""RF2 regressions. Each test can fail when its decision or repro is reverted."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from tests.quick_live.test_ledger import MONO, VENUE, WALL, ExchangeBook, _account
from tests.quick_live.test_ledger_matrix import (
    _account_cap,
    _admit,
    _deal,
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
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.ledger import (
    build_ledger_settings,
    clear_external_ownership,
    clear_unresolved_attempt,
    external_confirm,
    ingest_fills,
    list_unresolved_attempts,
    plan_expired,
    project,
    repair_ledger,
    unresolved_confirm,
)
from jarvise_assist.quick_live.repo import AttemptSpec, attach_ref_in_tx, record_attempt, run_fenced_dispatch
from jarvise_assist.quick_live.settings_inert import INERT_REGISTRY
from jarvise_ingest.db import transaction

runner = CliRunner()
_SETTLE_MS = 300_000
_TTL_MS = 900_000


class _Seen(ExchangeBook):
    """Records each userTrades cursor. Still a fake reader."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[tuple[str, int | None]] = []

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None
    ) -> list[dict[str, object]]:
        self.reads.append((symbol.upper(), from_id))
        return super().user_trades(symbol=symbol, from_id=from_id, limit=limit)


def _stored(conn, trade_id: int, symbol: str = "BTCUSDT"):
    return conn.execute(
        "SELECT intent_id, realized_pnl FROM assist_quick_fill WHERE symbol=? AND trade_id=?",
        (symbol, trade_id),
    ).fetchone()


def _queries(book: ExchangeBook) -> int:
    return book.calls.count("query_algo_order")


def test_high_1_overfill_overlay_keeps_filled_risk(tmp_path: Path) -> None:
    """Codex HIGH 1. DETACHED exposure is max(plan, filled plan), so 8U blocks a 5U cap."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="4", risk="4", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-over")
        book = ExchangeBook()
        _trade(book, 1, "8", order_id="55")
        book.set_position("8")
        assert _ingest(conn, fp, book).ok
        from jarvise_assist.quick_live.repo import set_intent_state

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
        assert _one(conn, fp).exposure == Decimal("8")
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", risk="1", cap="5"),
        )
        assert refused.reason == "day_cap"
        assert _plans(conn, "ETHUSDT") == 0
    finally:
        conn.close()


def test_high_2_stop_during_the_position_read_is_attributed(tmp_path: Path) -> None:
    """Codex HIGH 2. A stop that triggers during the bound read is still Quick's loss."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 55, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "algoStatus": "NEW",
        }
        fired = {"n": 0}

        def _trigger(symbol: str | None) -> None:
            if symbol != "BTCUSDT" or fired["n"]:
                return
            fired["n"] = 1
            book.algos_by_id[("BTCUSDT", "77")] = {
                "symbol": "BTCUSDT",
                "algoId": "77",
                "actualOrderId": "88",
                "algoStatus": "FINISHED",
            }
            _trade(book, 88, "-1", order_id="88", pnl="-3")
            _trade(book, 999, "1", order_id="999")
            book.set_position("1")

        book.on_position = _trigger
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
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("3")
        assert _plans(conn, "ETHUSDT") == 0
        child = conn.execute(
            "SELECT exchange_id FROM assist_quick_order_ref WHERE role='algo_child'"
        ).fetchone()
        assert child is not None and child["exchange_id"] == "88"
    finally:
        conn.close()


def test_high_2_child_missing_from_the_prefix_is_unexplained(tmp_path: Path) -> None:
    """An executed child missing from a prefix that has an unknown order is not attached."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        book = ExchangeBook()
        _trade(book, 50, "1", order_id="999")
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "actualOrderId": "123",
            "algoStatus": "FINISHED",
        }
        refused = _repair(conn, fp, book)
        assert refused.reason == "ownership_unexplained"
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_order_ref WHERE exchange_id='123'"
            ).fetchone()["n"]
            == 0
        )
    finally:
        conn.close()


def test_e1_flat_generation_stays_in_read_back_for_the_settle_window(tmp_path: Path) -> None:
    """E1 / Codex HIGH 3. Delayed fills under the cursor are stored until the window ends."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "88", leg="trim", client_id="cid-trim")
        book = _Seen()
        _trade(book, 100, "1", order_id="55")
        _trade(book, 105, "-1", order_id="88")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert project(conn, VENUE, fp, None, now_ms=WALL).intents[0].phase == "FLAT"
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("0")
        _trade(book, 101, "1", order_id="55")
        _trade(book, 102, "-1", order_id="88", pnl="-3")
        book.reads.clear()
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
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("3")
        assert _stored(conn, 101) is not None and _stored(conn, 102) is not None
        assert ("BTCUSDT", 0) in book.reads
    finally:
        conn.close()


def test_e1_flat_symbol_drops_after_the_settle_window(tmp_path: Path) -> None:
    """Losses complete only after a floor read past the window. Then the symbol drops."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "88", leg="trim", client_id="cid-trim")
        book = _Seen()
        _trade(book, 100, "1", order_id="55")
        _trade(book, 105, "-1", order_id="88")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        assert (
            conn.execute(
                """
                SELECT COUNT(*) AS n FROM assist_quick_event
                WHERE kind='generation_flat' AND detail_json LIKE '%losses_complete%'
                """
            ).fetchone()["n"]
            == 0
        )
        later = WALL + _SETTLE_MS
        _trade(book, 101, "1", order_id="55")
        _trade(book, 102, "-1", order_id="88", pnl="-3")
        book.reads.clear()
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", risk="1", cap="2"),
            wall=later,
            mono=MONO + _SETTLE_MS,
        )
        assert refused.reason == "day_cap"
        assert _stored(conn, 101) is not None and _stored(conn, 102) is not None
        assert ("BTCUSDT", 0) in book.reads
        assert project(conn, VENUE, fp, None, now_ms=later).gross_loss_usdt == Decimal("3")
        assert (
            conn.execute(
                """
                SELECT COUNT(*) AS n FROM assist_quick_event
                WHERE kind='generation_flat' AND detail_json LIKE '%losses_complete%'
                """
            ).fetchone()["n"]
            == 1
        )
        book.reads.clear()
        opened = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth-2",
            proposal=_deal("intent-eth-2", risk="1", cap="100"),
            wall=later,
            mono=MONO + _SETTLE_MS,
        )
        assert opened.ok
        assert all(symbol != "BTCUSDT" for symbol, _from_id in book.reads)
    finally:
        conn.close()


def test_e2_external_close_and_reopen_is_not_quick(tmp_path: Path) -> None:
    """E2 / Codex HIGH 4. A manual round trip quarantines the symbol and prices Main."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1", order_id="999")
        _trade(book, 13, "1", order_id="998")
        book.set_position("1")
        book.risk_by_symbol["BTCUSDT"] = "9"
        assert _ingest(conn, fp, book).ok
        assert _stored(conn, 12)["intent_id"] is None
        assert _stored(conn, 13)["intent_id"] is None
        view = project(conn, VENUE, fp, None, now_ms=WALL)
        assert "BTCUSDT" in view.contradicted_symbols
        same = _admit(
            conn,
            book,
            fp,
            holder="entry-again",
            proposal=_deal("intent-again", cap="100"),
        )
        assert same.reason == "exposure_quarantine"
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


def test_e2_owner_clear_is_exact_and_a_later_reduce_quarantines_again(tmp_path: Path) -> None:
    """External clear needs the exact confirm, records the prior state, and does not retry."""
    assert "retry" not in external_confirm.__code__.co_varnames
    conn, fp = _account(tmp_path)
    db = tmp_path / "quick.db"
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        state = conn.execute("SELECT state FROM assist_quick_attempt").fetchone()
        book = ExchangeBook()
        _trade(book, 11, "1", order_id="55")
        _trade(book, 12, "-1", order_id="999")
        _trade(book, 13, "1", order_id="998")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        wrong = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm="clear-external:ETHUSDT",
            now_ms=WALL,
        )
        assert wrong.reason == "confirm"
        assert (
            conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='owner_clear'").fetchone()[
                "n"
            ]
            == 0
        )
        cleared = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=WALL,
        )
        assert cleared.ok
        row = conn.execute("SELECT detail_json FROM assist_quick_event WHERE kind='owner_clear'").fetchone()
        detail = json.loads(str(row["detail_json"]))
        assert detail["op"] == "clear_external"
        assert detail["confirm"] == "clear-external:BTCUSDT"
        assert detail["prior_state"] == "contradicted"
        assert detail["through_trade_id"] == 13
        assert conn.execute("SELECT state FROM assist_quick_attempt").fetchone()["state"] == state["state"]
        assert "BTCUSDT" not in project(conn, VENUE, fp, None, now_ms=WALL).contradicted_symbols
        again = clear_external_ownership(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            confirm=external_confirm("BTCUSDT"),
            now_ms=WALL,
        )
        assert again.ok
        assert (
            conn.execute("SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='owner_clear'").fetchone()[
                "n"
            ]
            == 1
        )
        _trade(book, 20, "-1", order_id="997")
        _trade(book, 21, "1", order_id="996")
        assert _ingest(conn, fp, book).ok
        assert "BTCUSDT" in project(conn, VENUE, fp, None, now_ms=WALL).contradicted_symbols
        assert _stored(conn, 20)["intent_id"] is None
    finally:
        conn.close()
    refused = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            VENUE,
            "--symbol",
            "BTCUSDT",
            "--confirm",
            "nope",
            "--db",
            str(db),
        ],
    )
    assert refused.exit_code == 2
    assert json.loads(refused.stdout)["reason"] == "confirm"


def test_high_5_bound_and_account_positions_must_agree(tmp_path: Path) -> None:
    """Codex HIGH 5. A close that lands between the bound read and the account read is retried."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "88", leg="trim", client_id="cid-trim")
        book = ExchangeBook()
        _trade(book, 10, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        fired = {"n": 0}

        def _mutate(symbol: str | None) -> None:
            if symbol is not None or fired["n"]:
                return
            fired["n"] = 1
            _trade(book, 11, "-1", order_id="88", pnl="-3")
            _trade(book, 12, "2", order_id="999")
            book.set_position("2")
            book.risk_by_symbol["BTCUSDT"] = "9"

        book.on_position = _mutate
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            settings=_account_cap("8"),
        )
        assert refused.reason == "account_cap"
        assert project(conn, VENUE, fp, None, now_ms=WALL).gross_loss_usdt == Decimal("3")
        assert _plans(conn, "ETHUSDT") == 0
        assert fired["n"] == 1
    finally:
        conn.close()


def test_medium_algo_child_conflict_survives_the_parent_ref(tmp_path: Path) -> None:
    """Codex MEDIUM 6. Owning the algo parent does not clear a contested child."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT")
        _plant(conn, fp, attempt_id="other-1", client_id="cid-other", state="SENT")
        with transaction(conn):
            assert (
                attach_ref_in_tx(
                    conn,
                    venue=VENUE,
                    account_fp=fp,
                    symbol="BTCUSDT",
                    kind="algo",
                    exchange_id="77",
                    attempt_id="sl-1",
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
                    exchange_id="88",
                    attempt_id="other-1",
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
                    exchange_id="88",
                    attempt_id="sl-1",
                    intent_id="intent-1",
                    role="algo_child",
                    now_ms=WALL,
                    parent_exchange_id="77",
                )
                == "conflict"
            )
        assert _one(conn, fp).contradicted
        assert _repair(conn, fp, ExchangeBook()).ok
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='quarantine_on'"
            ).fetchone()["n"]
            == 1
        )
    finally:
        conn.close()


def test_medium_refused_first_sight_can_admit_later(tmp_path: Path) -> None:
    """Codex MEDIUM 7. A refused first flat sight does not wedge the next admit."""
    conn, fp = _account(tmp_path)
    try:
        book = _Seen()
        _trade(book, 100, "-5", order_id="999")
        book.set_position("0")
        first = _admit(conn, book, fp, proposal=_deal(risk="1", cap="0.5"))
        assert first.reason == "day_cap"
        assert _plans(conn) == 0
        assert _stored(conn, 100) is not None
        book.reads.clear()
        second = _admit(conn, book, fp, proposal=_deal(risk="1", cap="100"))
        assert second.ok
        assert second.reason != "position_mismatch"
        assert ("BTCUSDT", 100) in book.reads
        assert ("BTCUSDT", 0) not in book.reads
    finally:
        conn.close()


def test_e3_read_floor_is_the_live_generation(tmp_path: Path) -> None:
    """E3. The anchor is the live plan's start, not the oldest plan on the symbol."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _own(conn, fp, "88", leg="trim", client_id="cid-trim")
        book = _Seen()
        _trade(book, 100, "1", order_id="55")
        _trade(book, 105, "-1", order_id="88")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        later = WALL + _SETTLE_MS
        opened = _admit(
            conn,
            book,
            fp,
            holder="entry-2",
            proposal=_deal("intent-2", cap="100"),
            wall=later,
            mono=MONO + _SETTLE_MS,
        )
        assert opened.ok, opened.reason
        start = conn.execute(
            """
            SELECT generation_start_trade_id AS start_id
            FROM assist_quick_intent_plan WHERE intent_id='intent-2'
            """
        ).fetchone()
        assert int(start["start_id"]) == 105
        _trade(book, 50, "-1", order_id="50")
        _trade(book, 200, "1", order_id="200")
        book.set_position("1")
        book.reads.clear()
        assert ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=later).ok
        assert _stored(conn, 50) is None
        assert _stored(conn, 200) is not None
        assert ("BTCUSDT", 105) in book.reads
        assert ("BTCUSDT", 0) not in book.reads
    finally:
        conn.close()


def test_e4_expired_plan_cannot_be_dispatched(tmp_path: Path) -> None:
    """E4. An expired plan refuses attempt creation and does not become WORKING."""
    conn, fp = _account(tmp_path)
    try:
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100"))
        assert admitted.ok and admitted.epoch is not None
        almost = WALL + _TTL_MS - 1
        assert plan_expired(conn, "intent-1", now_ms=almost) is False
        later = WALL + _TTL_MS
        assert plan_expired(conn, "intent-1", now_ms=later) is True
        sent = {"n": 0}

        def _sender(_body: bytes) -> OutcomeView:
            sent["n"] += 1
            return OutcomeView(status="FILLED")

        dispatched = run_fenced_dispatch(
            conn,
            AttemptSpec(
                attempt_id="attempt-late",
                intent_id="intent-1",
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                leg="entry",
                leg_gen=0,
                position_gen=0,
                client_order_id="cid-late",
                holder="entry-1",
                epoch=admitted.epoch,
            ),
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=_sender,
            signed_ts_ms=later,
            recv_window_ms=5000,
            wall_ms=lambda: later,
            mono_ms=lambda: MONO + _TTL_MS,
        )
        assert dispatched.sent is False
        assert dispatched.reason == "plan_expired"
        assert sent["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_attempt").fetchone()["n"] == 0
        assert project(conn, VENUE, fp, None, now_ms=later).intents[0].phase == "FLAT"
        direct = record_attempt(
            conn,
            AttemptSpec(
                attempt_id="attempt-late-2",
                intent_id="intent-1",
                venue=VENUE,
                account_fp=fp,
                symbol="BTCUSDT",
                leg="entry",
                leg_gen=0,
                position_gen=0,
                client_order_id="cid-late-2",
                holder="entry-1",
                epoch=admitted.epoch,
            ),
            signed=b"signed",
            signed_ts_ms=later,
            recv_window_ms=5000,
            now_wall_ms=later,
            now_mono_ms=MONO + _TTL_MS,
        )
        assert direct.reason == "plan_expired"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_attempt").fetchone()["n"] == 0
    finally:
        conn.close()


def test_row_done_is_per_attempt_and_a_cleared_stop_can_finish(tmp_path: Path) -> None:
    """An aborted unsent entry does not hold the plan, and a cleared stop can go flat."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(qty="4", risk="4", cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        _plant(
            conn,
            fp,
            attempt_id="aborted-entry",
            client_id="cid-aborted",
            leg="entry",
            state="ABORTED",
        )
        book = ExchangeBook()
        _trade(book, 1, "2", order_id="55")
        book.set_position("2")
        assert _ingest(conn, fp, book).ok
        assert _one(conn, fp).phase == "OPEN"
        _own(conn, fp, "56", leg="trim", client_id="cid-trim")
        _trade(book, 2, "-2", order_id="56")
        book.set_position("0")
        assert _ingest(conn, fp, book).ok
        _plant(
            conn, fp, attempt_id="stuck-sl", client_id="cid-stuck-sl", leg="sl", state="SENT", dispatch=True
        )
        assert _one(conn, fp).phase == "WORKING"
        listed = list_unresolved_attempts(conn)
        assert [row["attempt_id"] for row in listed] == ["stuck-sl"]
        assert "account_fp" not in listed[0]
        cleared = clear_unresolved_attempt(
            conn, attempt_id="stuck-sl", confirm=unresolved_confirm("stuck-sl"), now_ms=WALL
        )
        assert cleared.ok
        detail = json.loads(
            str(
                conn.execute(
                    "SELECT detail_json FROM assist_quick_event WHERE kind='owner_clear'"
                ).fetchone()["detail_json"]
            )
        )
        assert detail["confirm"] == "clear-unresolved:stuck-sl"
        assert detail["prior_state"] == "SENT"
        assert detail["prior_leg"] == "sl"
        assert (
            conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='stuck-sl'").fetchone()[
                "state"
            ]
            == "SENT"
        )
        assert project(conn, VENUE, fp, None, now_ms=WALL).intents[0].phase == "FLAT"
        assert list_unresolved_attempts(conn) == ()
    finally:
        conn.close()


def test_projection_memo_drops_a_rolled_back_savepoint(tmp_path: Path) -> None:
    """Codex LOW 8. A savepoint rollback is not served from the projection cache."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        settings = build_ledger_settings()
        with ledger_mod._ledger_tx(conn, settings):
            conn.execute("SAVEPOINT probe")
            conn.execute(
                """
                INSERT INTO assist_quick_intent (
                    intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms
                ) VALUES ('intent-1', ?, ?, 'BTCUSDT', 'quick', 'DETACHED', 0, ?)
                """,
                (VENUE, fp, WALL),
            )
            assert project(conn, VENUE, fp, settings, now_ms=WALL).intents[0].hold
            conn.execute("ROLLBACK TO probe")
            assert project(conn, VENUE, fp, settings, now_ms=WALL).intents[0].hold is False
    finally:
        conn.close()


def test_projection_cache_key_includes_settings(tmp_path: Path) -> None:
    """Two setting bundles in one transaction do not share a projection."""
    conn, fp = _account(tmp_path)
    calls = {"n": 0}
    real = ledger_mod._project_facts

    def _wrapped(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    ledger_mod._project_facts = _wrapped
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        calls["n"] = 0
        settings = build_ledger_settings()
        other = replace(settings, flat_settle_s=settings.flat_settle_s + 30)
        with ledger_mod._ledger_tx(conn, settings):
            project(conn, VENUE, fp, settings, now_ms=WALL)
            project(conn, VENUE, fp, settings, now_ms=WALL)
            project(conn, VENUE, fp, other, now_ms=WALL)
        assert calls["n"] == 2
    finally:
        ledger_mod._project_facts = real
        conn.close()


def test_conflict_dedupe_covers_every_identity(tmp_path: Path) -> None:
    """Codex LOW 9. The 21st distinct conflict is still remembered when the first repeats."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _plant(conn, fp, attempt_id="other-1", client_id="cid-other", state="SENT")
        for number in range(1, 22):
            _plant(conn, fp, attempt_id=f"owner-{number}", client_id=f"cid-owner-{number}", state="SENT")
        with transaction(conn):
            for number in range(1, 22):
                exchange_id = str(number)
                assert (
                    attach_ref_in_tx(
                        conn,
                        venue=VENUE,
                        account_fp=fp,
                        symbol="BTCUSDT",
                        kind="regular",
                        exchange_id=exchange_id,
                        attempt_id=f"owner-{number}",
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
                        exchange_id=exchange_id,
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
                    exchange_id="1",
                    attempt_id="other-1",
                    intent_id="intent-1",
                    role="created",
                    now_ms=WALL,
                )
                == "conflict"
            )
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='contradiction'"
        ).fetchone()
        assert int(count["n"]) == 21
    finally:
        conn.close()


def test_childless_parent_is_throttled_and_zero_is_not_a_child(tmp_path: Path) -> None:
    """A terminal parent is queried once. actualOrderId 0 is not a child ref."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 10, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "algoStatus": "CANCELED",
        }
        assert _repair(conn, fp, book).ok
        assert _queries(book) == 1
        book.calls.clear()
        assert _repair(conn, fp, book, now_ms=WALL + 3_600_000).ok
        assert _queries(book) == 0
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "actualOrderId": "0",
            "algoStatus": "FINISHED",
        }
        # The terminal marker already skips this parent. A second parent covers "0".
        _plant(conn, fp, attempt_id="tp-1", client_id="cid-tp", leg="tp1", state="SENT", order_id="algo:78")
        book.algos_by_id[("BTCUSDT", "78")] = {
            "symbol": "BTCUSDT",
            "algoId": "78",
            "actualOrderId": "0",
            "algoStatus": "FINISHED",
        }
        book.calls.clear()
        assert _repair(conn, fp, book, now_ms=WALL + 3_600_000).ok
        assert _queries(book) == 1
        assert (
            conn.execute("SELECT COUNT(*) AS n FROM assist_quick_order_ref WHERE exchange_id='0'").fetchone()[
                "n"
            ]
            == 0
        )
        book.algos_by_id[("BTCUSDT", "78")] = {
            "symbol": "BTCUSDT",
            "algoId": "78",
            "actualOrderId": "88",
            "algoStatus": "FINISHED",
        }
        _trade(book, 88, "-1", order_id="88", pnl="-1")
        book.set_position("0")
        book.calls.clear()
        assert _repair(conn, fp, book, now_ms=WALL + 3_600_000 + 60_000).ok
        child = conn.execute(
            "SELECT exchange_id FROM assist_quick_order_ref WHERE role='algo_child' AND parent_exchange_id='78'"
        ).fetchone()
        assert child is not None and child["exchange_id"] == "88"
    finally:
        conn.close()


def test_open_parent_query_waits_for_the_setting(tmp_path: Path) -> None:
    """A childless non-terminal parent is not queried again inside the gap."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        book = ExchangeBook()
        book.algos_by_id[("BTCUSDT", "77")] = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "algoStatus": "NEW",
        }
        assert _repair(conn, fp, book).ok
        assert _queries(book) == 1
        book.calls.clear()
        assert _repair(conn, fp, book, now_ms=WALL + 1_000).ok
        assert _queries(book) == 0
        book.calls.clear()
        assert _repair(conn, fp, book, now_ms=WALL + 60_000).ok
        assert _queries(book) == 1
    finally:
        conn.close()


def test_repair_empty_symbols_uses_the_tracked_set(tmp_path: Path) -> None:
    """An empty repair list reconciles what is tracked and does not raise."""
    conn, fp = _account(tmp_path)
    try:
        idle = repair_ledger(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbols=(),
            reader=ExchangeBook(),
            now_ms=WALL,
        )
        assert idle.ok and idle.reason == "repaired"
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 7, "1", order_id="55")
        book.set_position("1")
        repaired = repair_ledger(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbols=(),
            reader=book,
            now_ms=WALL,
        )
        assert repaired.ok
        assert _stored(conn, 7) is not None
    finally:
        conn.close()


def test_ledger_import_stays_inside_the_quick_command() -> None:
    """The Quick CLI imports the ledger inside the command, not at module import."""
    source = (Path(__file__).resolve().parents[2] / "src/jarvise_assist/quick_live/cli.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "jarvise_assist.quick_live.ledger":
            raise AssertionError("module-level ledger import")
    commands = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name
        in {
            "clear_unresolved_command",
            "list_unresolved_command",
            "clear_external_command",
            "clear_algo_child_command",
        }
    ]
    assert len(commands) == 4
    for command in commands:
        found = False
        for child in ast.walk(command):
            if isinstance(child, ast.ImportFrom) and child.module == "jarvise_assist.quick_live.ledger":
                found = True
        assert found, command.name


def test_list_unresolved_command_omits_the_account(tmp_path: Path) -> None:
    """The list command shows stuck attempts and no account fingerprint."""
    conn, fp = _account(tmp_path)
    db = tmp_path / "quick.db"
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="1")).ok
        _plant(conn, fp, attempt_id="stuck-1", client_id="cid-stuck", state="SENT", dispatch=True)
    finally:
        conn.close()
    listed = runner.invoke(app, ["assist", "quick-account", "list-unresolved", "--db", str(db)])
    assert listed.exit_code == 0, listed.stdout
    payload = json.loads(listed.stdout)
    assert payload["attempts"][0]["attempt_id"] == "stuck-1"
    assert "account_fp" not in payload["attempts"][0]
    assert fp not in listed.stdout


def test_sticky_quarantine_documents_that_it_has_no_clear() -> None:
    """Sticky mode says there is no owner command that releases it."""
    entry = next(item for item in INERT_REGISTRY if item.key == "quick_ledger_quarantine_mode")
    assert "no owner command" in entry.help


def test_child_on_the_open_list_is_attached_once(tmp_path: Path) -> None:
    """The query path and the open-algo path do not write two child refs."""
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        _own(conn, fp, "55", client_id="cid-entry")
        book = ExchangeBook()
        _trade(book, 55, "1", order_id="55")
        book.set_position("1")
        assert _ingest(conn, fp, book).ok
        _plant(conn, fp, attempt_id="sl-1", client_id="cid-sl", leg="sl", state="SENT", order_id="algo:77")
        payload = {
            "symbol": "BTCUSDT",
            "algoId": "77",
            "actualOrderId": "88",
            "algoStatus": "FINISHED",
        }
        book.algos = [payload]
        book.algos_by_id[("BTCUSDT", "77")] = payload
        _trade(book, 88, "-1", order_id="88", pnl="-3")
        book.set_position("0")
        assert _repair(conn, fp, book).ok
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_order_ref WHERE role='algo_child'"
        ).fetchone()
        assert int(count["n"]) == 1
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='contradiction'"
            ).fetchone()["n"]
            == 0
        )
    finally:
        conn.close()
