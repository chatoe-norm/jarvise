"""The guard checkpoint's read scope (spec §3.5.1, §3.5.3, §3.5.9) against the REAL ledger.

The venue is fake (``LedgerWorld`` over ``ExchangeBook``); the ledger, the
ownership fold and the new ``protect_ingest`` path are production code. These
tests prove what a protective re-read is allowed to touch, and what it does
when a read, a clock or a watermark is not good enough.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_ledger import ExchangeBook
from tests.quick_live.test_ledger_matrix import _ingest, _own, _trade
from tests.quick_live.test_protect_ledger import SYMBOL, _ctx, _setup

from jarvise_assist.quick_live import ledger as ledger_mod
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_restore import restore_stop

_ALLOWED = {"server_time_ms", "position_risk", "open_orders", "open_algo_orders", "user_trades", "last_price"}
_ACCOUNT_WIDE = {"income", "position_risk_u", "query_order", "query_algo_order"}


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _forbid_regular_path(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make every account-wide gatherer of the regular ledger path record and fail."""
    hit: list[str] = []

    def trap(name: str):
        def boom(*_a: Any, **_k: Any) -> Any:
            hit.append(name)
            raise AssertionError(name)

        return boom

    for name in (
        "ingest_fills",
        "_symbols_for",
        "_tracked_symbols",
        "_read_account",
        "_bind_symbol",
        "_figures",
        "_child_resolver",
        "_resolve_algo_children",
        "_lookup_attempts",
        "_read_pages",
    ):
        monkeypatch.setattr(ledger_mod, name, trap(name))
    return hit


def test_a_checkpoint_reads_one_symbol_and_never_reaches_the_account_wide_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp, exchange = _setup(tmp_path, "scope.db")
    try:
        hit = _forbid_regular_path(monkeypatch)
        ctx, world = _ctx(conn, fp, exchange, [])
        cp = take_checkpoint(ctx)
        assert cp.complete, cp.reason
        assert hit == []
        names = [name for name, _symbol in world.read_log]
        assert names == ["server_time_ms", "position_risk", "open_orders", "open_algo_orders", "user_trades"]
        assert set(names) <= _ALLOWED and not set(names) & _ACCOUNT_WIDE
        # Every symbol argument is the one symbol; the clock read has none.
        assert {sym for name, sym in world.read_log if name != "server_time_ms"} == {SYMBOL}
        # Orders came from the strict book reads, once each, and no second read followed the ingest.
        assert world.strict_seen == [True, True]
        assert set(exchange.calls) <= {"user_trades"}
    finally:
        conn.close()


def test_a_whole_restore_stays_inside_the_same_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, exchange = _setup(tmp_path, "scope-restore.db")
    try:
        hit = _forbid_regular_path(monkeypatch)
        ctx, world = _ctx(conn, fp, exchange, [])
        assert restore_stop(ctx).status == "placed"
        assert hit == []
        names = {name for name, _symbol in world.read_log}
        # The restore also queries its own stop attempt and re-reads the algo book to verify it.
        assert not names & {"income", "position_risk_u"}
        assert all(sym in {None, SYMBOL} for _name, sym in world.read_log)
    finally:
        conn.close()


def test_the_scoped_reader_has_no_account_wide_surface() -> None:
    from jarvise_assist.quick_live.protect_ingest import ScopedReader

    scoped = ScopedReader(object(), SYMBOL)
    for name in ("income", "position_risk_u", "usdt_wallet", "cached_unrealized_usdt", "query_order"):
        assert not hasattr(scoped, name), name


def test_trade_pages_stop_at_the_guard_page_cap_and_a_full_last_page_is_incomplete(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "cap.db")
    try:
        conn.execute(
            "INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', 0)",
            ("quick_trades_max_pages", "1"),
        )
        conn.execute(
            "INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', 0)",
            ("quick_trades_page_limit", "50"),
        )
        conn.commit()
        exchange.trades.clear()
        for index in range(50):
            _trade(exchange, 9 + index, "0.02")
        ctx, world = _ctx(conn, fp, exchange, [])
        cp = take_checkpoint(ctx)
        assert not cp.complete and cp.reason == "trades_truncated"
        assert [limit for _from, limit in world.trade_calls] == [50]
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_fill").fetchone()[0] == 0
    finally:
        conn.close()


def test_two_trade_pages_are_read_in_sequence_when_the_cap_allows_it(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "pages.db")
    try:
        conn.execute(
            "INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', 0)",
            ("quick_trades_page_limit", "50"),
        )
        conn.commit()
        exchange.trades.clear()
        for index in range(50):
            _trade(exchange, 9 + index, "0.02")
        ctx, world = _ctx(conn, fp, exchange, [])
        cp = take_checkpoint(ctx)
        assert cp.complete, cp.reason
        assert cp.bot_qty == Decimal("1")
        assert len(world.trade_calls) == 2
        assert [limit for _from, limit in world.trade_calls] == [50, 50]
        assert world.trade_calls[1][0] == 59
    finally:
        conn.close()


def test_a_position_without_an_update_time_is_not_a_version_and_stores_nothing(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "notime.db")
    try:
        exchange.set_position("1", update_ms=None)  # type: ignore[arg-type]
        ctx, world = _ctx(conn, fp, exchange, [])
        cp = take_checkpoint(ctx)
        assert not cp.complete and cp.reason == "ledger_snapshot_time"
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_fill").fetchone()[0] == 0
        assert restore_stop(ctx).status == "incomplete"
        assert world.wire == []
    finally:
        conn.close()


def test_a_bad_exchange_clock_fails_closed_and_stores_nothing(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "badclock.db")
    try:
        ctx, world = _ctx(conn, fp, exchange, [])
        world.server_time_ms = lambda: "soon"  # type: ignore[method-assign,assignment]
        cp = take_checkpoint(ctx)
        assert not cp.complete and cp.reason == "read_failed"
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_fill").fetchone()[0] == 0
        world.server_time_ms = lambda: 0  # type: ignore[method-assign]
        assert take_checkpoint(ctx).reason == "read_failed"
        assert world.wire == []
    finally:
        conn.close()


def test_a_watermark_that_moves_during_the_read_writes_nothing_and_the_next_read_succeeds(
    tmp_path: Path,
) -> None:
    conn, fp, exchange = _setup(tmp_path, "moved.db")
    try:
        ctx, world = _ctx(conn, fp, exchange, [])
        state = {"fired": False}

        def regular_ingest_meanwhile(_from_id: int | None) -> None:
            if state["fired"]:
                return
            state["fired"] = True
            assert _ingest(conn, fp, exchange).ok

        exchange.on_user_trades = regular_ingest_meanwhile
        cp = take_checkpoint(ctx)
        assert not cp.complete and cp.reason == "ledger_watermark"
        assert world.wire == []
        # The marks it saw before the read are old; a fresh read starts from the new ones.
        again = take_checkpoint(ctx)
        assert again.complete, again.reason
    finally:
        conn.close()


def test_an_attempt_the_book_names_is_resolved_without_any_query(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "observed.db", own_entry=False)
    try:
        # The entry went out, its answer was lost, so the attempt has no exchange id.
        _own(conn, fp, None, client_id="cid-entry", state="ACCEPTED_NOT_TERMINAL", outcome=None)
        ctx, world = _ctx(conn, fp, exchange, [])
        world.orders.append(
            {
                "symbol": SYMBOL,
                "status": "NEW",
                "clientOrderId": "cid-entry",
                "orderId": "55",
                "type": "MARKET",
                "side": "BUY",
            }
        )
        cp = take_checkpoint(ctx)
        assert cp.complete, cp.reason
        assert cp.bot_qty == Decimal("1")
        names = [name for name, _symbol in world.read_log]
        assert "query_order" not in names and "query_algo_order" not in names
    finally:
        conn.close()


def test_an_attempt_the_book_does_not_name_stays_pending_and_is_not_queried_for(tmp_path: Path) -> None:
    conn, fp, exchange = _setup(tmp_path, "unobserved.db", own_entry=False)
    try:
        _own(conn, fp, None, client_id="cid-entry", state="ACCEPTED_NOT_TERMINAL", outcome=None)
        ctx, world = _ctx(conn, fp, exchange, [])
        cp = take_checkpoint(ctx)
        assert not cp.complete
        names = [name for name, _symbol in world.read_log]
        assert "query_order" not in names and "query_algo_order" not in names
        assert restore_stop(ctx).status == "incomplete"
        assert world.wire == []
    finally:
        conn.close()


def test_a_regular_ingest_is_unchanged_by_the_guard_path(tmp_path: Path) -> None:
    """The guard path adds facts only through the ledger's own functions, so the regular path still agrees."""
    conn, fp, exchange = _setup(tmp_path, "agree.db")
    try:
        ctx, _world = _ctx(conn, fp, exchange, [])
        assert take_checkpoint(ctx).complete
        regular = ExchangeBook()
        regular.positions = list(exchange.positions)
        regular.trades = [dict(row) for row in exchange.trades]
        assert _ingest(conn, fp, regular).ok
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_fill").fetchone()[0] == len(exchange.trades)
    finally:
        conn.close()
