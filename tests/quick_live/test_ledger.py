"""Quick resource ledger. Fake reads, injected clocks, no network.

PR-7 day-cap, streak, group, and proposed_U tests are not here.
PR-2d enforced Main+Quick admission tests are not here.
"""

from __future__ import annotations

import ast
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.support import arm, attempt, connect

from jarvise_assist.quick_config import QUICK_CONFIG
from jarvise_assist.quick_config_ui import render_settings_home
from jarvise_assist.quick_execute import quick_execute_enabled
from jarvise_assist.quick_live.ledger import (
    _ALLOWED_LITERALS,
    _LEDGER_TX,
    Fill,
    Income,
    LedgerIoError,
    LedgerResult,
    Proposal,
    RateWindow,
    admit_quick_entry,
    apply_exchange_limit,
    apply_new_trades,
    book_fill,
    book_income,
    build_ledger_settings,
    dispatch_blocked,
    fee_signed,
    guarded_call,
    load_ledger_settings,
    net_trade_amount,
    rate_refresh_after_ms,
    release_remainder,
    repair_ledger,
    resolve_ledger_settings,
)
from jarvise_assist.quick_live.repo import (
    acquire_symbol_lease,
    record_attempt,
    release_lease,
    set_inert_override,
    set_intent_state,
    transfer_lease_to_guard,
)
from jarvise_assist.quick_live.settings_inert import INERT_REGISTRY, inert_by_name, parse_stored_inert
from jarvise_assist.store import ensure_settings

WALL = 1_000_000
MONO = 5_000_000
SERVER = 1_000_000

_LEDGER_ALIASES = {
    "ledage": ("quick_ledger_snapshot_max_age_s", 10),
    "ledretry": ("quick_ledger_retry_max", 3),
    "ledpair": ("quick_ledger_snapshot_pair_retries", 3),
    "ledadm": ("quick_ledger_shared_admission", "observe"),
    "mhrisk": ("quick_main_headroom_risk_u", 1),
    "mhalgo": ("quick_main_headroom_algo", 5),
    "wgtpct": ("quick_weight_budget_pct", 40),
    "protres": ("quick_protect_reserve_pct", 20),
    "ratetrust": ("quick_rate_trust_mode", "enforce"),
    "bakoff": ("quick_backoff_s", 5),
    "bakmul": ("quick_backoff_mult", 2),
    "bakmax": ("quick_backoff_max_s", 60),
    "rlimref": ("quick_ratelimit_refresh_min", 60),
    "algocap": ("quick_algo_cap", 200),
    "algohead": ("quick_algo_headroom", 5),
}


@dataclass
class _Pos:
    symbol: str
    position_amt: Decimal
    update_time_ms: int | None


class ExchangeBook:
    """Injected exchange reads. Records every call. Does not touch the network."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.trades: list[dict[str, Any]] = []
        self.positions: list[_Pos] = []
        self.orders: list[dict[str, Any]] = []
        self.algos: list[dict[str, Any]] = []
        self.incomes: list[dict[str, Any]] = []
        self.server_ms = SERVER
        self.risk_by_symbol: dict[str, str | None] = {}
        self.on_user_trades: Callable[[int | None], None] | None = None
        self.on_position: Callable[[str | None], None] | None = None
        self._seq = 0

    def _hit(self, name: str) -> None:
        if _LEDGER_TX.get():
            raise LedgerIoError(name)
        self.calls.append(name)

    def position_risk(self, *, symbol: str | None = None) -> list[_Pos]:
        self._hit("position_risk")
        if self.on_position is not None:
            self.on_position(symbol)
        if symbol is None:
            return list(self.positions)
        wanted = symbol.upper()
        return [row for row in self.positions if row.symbol.upper() == wanted]

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        self._hit("open_orders")
        return _filter_symbol(self.orders, symbol)

    def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        self._hit("open_algo_orders")
        return _filter_symbol(self.algos, symbol)

    def user_trades(self, *, symbol: str, from_id: int | None = None) -> list[dict[str, Any]]:
        self._hit("user_trades")
        if self.on_user_trades is not None:
            self.on_user_trades(from_id)
        wanted = symbol.upper()
        rows = [dict(row) for row in self.trades if str(row.get("symbol") or "").upper() == wanted]
        if from_id is not None:
            rows = [row for row in rows if int(row["id"]) >= from_id]
        return rows

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        self._hit("income")
        return _filter_symbol(self.incomes, symbol)

    def server_time_ms(self) -> int:
        self._hit("server_time_ms")
        return self.server_ms

    def position_risk_u(self, symbol: str) -> str | None:
        self._hit("position_risk_u")
        return self.risk_by_symbol.get(symbol.upper())

    def add_trade(
        self,
        trade_id: int,
        qty: str,
        *,
        symbol: str = "BTCUSDT",
        order_id: str = "55",
        pnl: str = "0",
        commission: str = "0",
        asset: str = "USDT",
        risk_u: str | None = None,
        asset_price: str | None = None,
    ) -> None:
        row: dict[str, Any] = {
            "id": trade_id,
            "symbol": symbol.upper(),
            "qty": qty,
            "orderId": order_id,
            "realizedPnl": pnl,
            "commission": commission,
            "commissionAsset": asset,
            "time": SERVER,
        }
        if risk_u is not None:
            row["risk_u"] = risk_u
        if asset_price is not None:
            row["asset_price"] = asset_price
        self.trades.append(row)

    def set_position(self, amt: str, *, symbol: str = "BTCUSDT", update_ms: int = SERVER) -> None:
        self.positions = [row for row in self.positions if row.symbol.upper() != symbol.upper()]
        self.positions.append(_Pos(symbol.upper(), Decimal(amt), update_ms))


def _filter_symbol(rows: list[dict[str, Any]], symbol: str | None) -> list[dict[str, Any]]:
    if symbol is None:
        return [dict(row) for row in rows]
    wanted = symbol.upper()
    return [dict(row) for row in rows if str(row.get("symbol") or "").upper() == wanted]


def _account(
    tmp_path: Path, name: str = "quick.db", *, venue: str = "live"
) -> tuple[sqlite3.Connection, str]:
    conn = connect(tmp_path, name)
    fp = arm(conn, venue=venue).account_fp
    assert isinstance(fp, str) and fp
    return conn, fp


def _proposal(
    intent: str = "intent-1",
    *,
    risk: str = "1",
    margin: str = "0",
    slot: str = "0",
    algo: str = "0",
    cap: str = "10",
    u: str = "1",
) -> Proposal:
    return Proposal(intent, u, cap, risk, margin, slot, algo)


def _admit(
    conn: sqlite3.Connection,
    book: ExchangeBook,
    fp: str,
    *,
    symbol: str = "BTCUSDT",
    holder: str = "entry-1",
    proposal: Proposal | None = None,
    venue: str = "live",
    wall: int = WALL,
    mono: int = MONO,
    **kwargs: Any,
) -> LedgerResult:
    return admit_quick_entry(
        conn,
        venue=venue,
        account_fp=fp,
        symbol=symbol,
        holder=holder,
        now_wall_ms=wall,
        now_mono_ms=mono,
        proposal=proposal or _proposal(),
        reader=book,
        **kwargs,
    )


def _rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT symbol, resource, source, source_id, entry_kind, amount, state
            FROM assist_quick_ledger_entry
            ORDER BY id
            """
        )
    )


def _lease(conn: sqlite3.Connection, symbol: str = "BTCUSDT") -> sqlite3.Row | None:
    return conn.execute(
        "SELECT holder_id, epoch FROM assist_quick_lease WHERE symbol=?",
        (symbol,),
    ).fetchone()


def _attach_order(
    conn: sqlite3.Connection,
    fp: str,
    order_id: str,
    *,
    symbol: str = "BTCUSDT",
    intent: str = "intent-1",
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, terminal_outcome, planned_used, exchange_order_id,
            created_at_ms, updated_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            f"att-{symbol}-{order_id}",
            intent,
            "live",
            fp,
            symbol,
            "entry",
            0,
            0,
            f"cid-{symbol}-{order_id}",
            "TERMINAL",
            "FILLED",
            0,
            order_id,
            WALL,
            WALL,
        ),
    )
    conn.commit()


def _fill(
    trade_id: int = 7,
    *,
    order_id: str = "55",
    risk: str = "1",
    pnl: str = "-10",
    commission: str = "1",
    asset: str = "USDT",
    fee_risk: str = "0",
    terminal: bool = False,
    price: str | None = None,
) -> Fill:
    return Fill(
        trade_id,
        order_id,
        pnl,
        commission,
        asset,
        SERVER,
        risk=risk,
        entry_fee_risk=fee_risk,
        terminal=terminal,
        asset_price=price,
    )


def _weight(limit: int, used: int = 0, cost: int = 1) -> RateWindow:
    return RateWindow("ip", "203.0.113.5", "ip_weight", 60, limit, used, cost)


def _orders(limit: int, used: int = 0, cost: int = 1, scope_id: str = "acct") -> RateWindow:
    return RateWindow("account", scope_id, "account_orders", 10, limit, used, cost)


def test_fee_sign_matches_the_worked_example() -> None:
    amount, other = net_trade_amount("-10", "1", "USDT")
    assert amount == "-11" and other is None
    signed, tag = fee_signed(Decimal("1"), "USDT", None)
    assert signed == Decimal("-1") and tag is None
    priced, priced_tag = net_trade_amount("0", "1", "BNB", "2")
    assert priced == "-2" and priced_tag is None
    missing, missing_tag = net_trade_amount("-10", "1", "BNB")
    assert missing is None and missing_tag == "BNB:1"
    pegged, pegged_tag = net_trade_amount("0", "1.5", "USDC")
    assert pegged == "-1.5" and pegged_tag is None
    source = (
        Path(__file__)
        .resolve()
        .parents[2]
        .joinpath("src/jarvise_assist/quick_live/ledger.py")
        .read_text(encoding="utf-8")
    )
    assert "_fee_usdt_and_other(" not in source
    assert "assist_exec_intent" not in source
    assert "fapi/" not in source
    assert "BinanceAdapter" not in source


def test_settings_defaults_aliases_bounds_and_hidden_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = build_ledger_settings()
    assert loaded.snapshot_max_age_s == 10
    assert loaded.retry_max == 3
    assert loaded.snapshot_pair_retries == 3
    assert loaded.shared_admission == "observe"
    assert loaded.main_headroom_risk_u == 1
    assert loaded.main_headroom_algo == 5
    assert loaded.weight_budget_pct == 40
    assert loaded.protect_reserve_pct == 20
    assert loaded.rate_trust_mode == "enforce"
    assert loaded.backoff_s == 5 and loaded.backoff_mult == 2 and loaded.backoff_max_s == 60
    assert loaded.ratelimit_refresh_min == 60
    assert loaded.algo_cap == 200 and loaded.algo_headroom == 5
    assert rate_refresh_after_ms(loaded) == 60_000
    aliases = [item.alias.lower() for item in INERT_REGISTRY]
    assert len(aliases) == len(set(aliases))
    quick_aliases = {item.alias.lower() for item in QUICK_CONFIG}
    for alias, (key, default) in _LEDGER_ALIASES.items():
        entry = inert_by_name(alias)
        assert entry is not None and entry.key == key and entry.default == default
        assert alias not in quick_aliases
        sample = entry.maximum if entry.kind == "int" else entry.default
        assert len(f"qc:v:{alias}:{sample}".encode()) <= 64
        with pytest.raises(ValueError):
            if entry.kind == "int":
                assert entry.minimum is not None and entry.maximum is not None
                parse_stored_inert(key, str(entry.minimum - 1))
            else:
                parse_stored_inert(key, "nope")
    conn, _fp = _account(tmp_path)
    try:
        set_inert_override(conn, "ledage", 120, WALL)
        overridden = load_ledger_settings(conn)
        assert overridden.snapshot_max_age_s == 120
        supplied = replace(overridden, snapshot_max_age_s=4)
        assert resolve_ledger_settings(supplied, conn).snapshot_max_age_s == 4
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES ('quick_backoff_mult', '9', 'cli', 1)
            """
        )
        conn.commit()
        with pytest.raises(ValueError):
            load_ledger_settings(conn)
        ensure_settings(conn)
        home, _keyboard = render_settings_home(conn, now_ms=WALL)
        assert "ledage" not in home
        assert "quick_ledger" not in home
        assert "mhrisk" not in home
    finally:
        conn.close()
    monkeypatch.delenv("JARVISE_QUICK_EXECUTE", raising=False)
    monkeypatch.delenv("JARVISE_ASSIST_EXECUTE", raising=False)
    monkeypatch.delenv("JARVISE_LIVE_TRADING", raising=False)
    assert quick_execute_enabled() is False


def test_ledger_numeric_literals_stay_on_the_allow_list() -> None:
    path = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live" / "ledger.py"
    found: set[int] = set()

    class _Visitor(ast.NodeVisitor):
        def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
            if (
                isinstance(node.op, ast.USub)
                and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) is int
            ):
                found.add(-node.operand.value)
                return
            self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> None:
            if type(node.value) is int:
                found.add(node.value)

    _Visitor().visit(ast.parse(path.read_text(encoding="utf-8")))
    assert found <= _ALLOWED_LITERALS


def test_flat_admit_reserves_lease_and_resources_together(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        result = _admit(conn, book, fp, proposal=_proposal(risk="1.5", margin="2", slot="1", algo="1"))
        assert result.ok and result.reason == "admitted" and result.epoch == 1
        stored = {(row["resource"], row["symbol"], row["amount"], row["state"]) for row in _rows(conn)}
        assert ("risk", "BTCUSDT", "1.5", "open") in stored
        assert ("margin", "BTCUSDT", "2", "open") in stored
        assert ("slot", "BTCUSDT", "1", "open") in stored
        assert ("algo_slot", "", "1", "open") in stored
        assert _lease(conn)["holder_id"] == "entry-1"
        assert "user_trades" in book.calls
        assert book.calls.index("user_trades") < book.calls.index("server_time_ms")
    finally:
        conn.close()


def test_client_call_inside_the_transaction_rolls_back(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        alerts: list[str] = []

        def on_locked() -> None:
            guarded_call(book, "server_time_ms")

        result = _admit(conn, book, fp, on_locked=on_locked, alert=lambda kind, _detail: alerts.append(kind))
        assert result.ok is False and result.reason == "reader_io"
        assert alerts == ["reader_io"]
        assert _rows(conn) == []
        assert _lease(conn) is None
    finally:
        conn.close()


def test_watermark_change_during_the_read_retries_then_refuses(tmp_path: Path) -> None:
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
                ) VALUES ('live', ?, 'BTCUSDT', 'positions', ?, NULL, NULL, ?)
                ON CONFLICT(venue, account_fp, symbol, stream) DO UPDATE SET
                    server_ts=excluded.server_ts, updated_at_ms=excluded.updated_at_ms
                """,
                (fp, len(seen), len(seen)),
            )
            other.commit()

        book.on_user_trades = bump
        result = _admit(
            conn,
            book,
            fp,
            settings=replace(build_ledger_settings(), retry_max=2),
        )
        assert result.ok is False and result.reason == "watermark"
        assert len(seen) == 2
        assert _rows(conn) == []
        assert _lease(conn) is None
    finally:
        other.close()
        conn.close()


def test_protective_attempt_completes_during_the_pre_read(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        grant = acquire_symbol_lease(conn, "live", fp, "BTCUSDT", "entry-1", WALL, MONO)
        assert grant.ok and grant.epoch == 1
        inside = threading.Event()
        release = threading.Event()
        done: dict[str, Any] = {}

        def reader_for(local: sqlite3.Connection) -> ExchangeBook:
            book = ExchangeBook()

            def pause(from_id: int | None) -> None:
                if from_id is None and not inside.is_set():
                    inside.set()
                    assert release.wait(3)

            book.on_user_trades = pause
            done["book"] = book
            done["conn"] = local
            return book

        def admit_side() -> None:
            local = connect(tmp_path)
            try:
                done["admit"] = _admit(local, reader_for(local), fp)
            finally:
                local.close()

        def record_side() -> None:
            assert inside.wait(3)
            local = connect(tmp_path)
            try:
                done["record"] = record_attempt(
                    local,
                    attempt(account_fp=fp, attempt_id="sl-1", leg="sl", client_order_id="sl-cid", epoch=1),
                    signed=b"signed:body",
                    signed_ts_ms=WALL,
                    recv_window_ms=5000,
                    now_wall_ms=WALL,
                    now_mono_ms=MONO,
                )
            finally:
                local.close()
                release.set()

        threads = [threading.Thread(target=admit_side), threading.Thread(target=record_side)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
        assert done["record"].ok is True
        row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='sl-1'").fetchone()
        assert row["state"] == "RECORDED"
    finally:
        conn.close()


def test_fill_between_the_first_trade_read_and_the_position_is_rebound(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        injected = {"done": False}

        def between(symbol: str | None) -> None:
            if symbol is None or injected["done"]:
                return
            injected["done"] = True
            book.add_trade(4, "0.25", order_id="55")
            book.set_position("0.25")

        book.on_position = between
        book.risk_by_symbol["BTCUSDT"] = "0"
        result = _admit(conn, book, fp)
        assert result.ok
        snapshot = [row for row in _rows(conn) if row["source"] == "snapshot"]
        assert len(snapshot) == 1 and snapshot[0]["amount"] == "0.25"
        assert book.calls.count("user_trades") == 4
    finally:
        conn.close()


def test_sandwich_retries_then_refuses_when_the_pair_never_binds(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()

        def grow(from_id: int | None) -> None:
            if from_id is None:
                return
            book._seq += 1
            book.add_trade(book._seq, "0")

        book.on_user_trades = grow
        result = _admit(conn, book, fp)
        assert result.reason == "snapshot_unbound"
        assert book.calls.count("user_trades") == 6
        assert _rows(conn) == []
    finally:
        conn.close()


def test_fill_between_the_reads_is_inside_the_bound_prefix(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        injected = {"done": False}

        def between_position_and_after(from_id: int | None) -> None:
            if from_id is None or injected["done"]:
                return
            injected["done"] = True
            book.add_trade(4, "0.25", order_id="55")
            book.set_position("0.25")

        book.on_user_trades = between_position_and_after
        book.risk_by_symbol["BTCUSDT"] = "0"
        result = _admit(conn, book, fp)
        assert result.ok
        snapshot = [row for row in _rows(conn) if row["source"] == "snapshot"]
        assert len(snapshot) == 1 and snapshot[0]["amount"] == "0.25"
        assert [row for row in _rows(conn) if row["source"] == "trade"] == []
        applied = apply_new_trades(
            conn, venue="live", account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL
        )
        assert applied.ok
        assert [row for row in _rows(conn) if row["source"] == "trade"] == []
    finally:
        conn.close()


def test_position_mismatch_and_stale_age_store_nothing(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        mismatch = ExchangeBook()
        mismatch.add_trade(1, "1")
        mismatch.set_position("2")
        refused = _admit(conn, mismatch, fp)
        assert refused.reason == "position_mismatch"
        assert _rows(conn) == []
        old = ExchangeBook()
        old.add_trade(1, "1")
        old.set_position("1", update_ms=SERVER - 11_000)
        old.risk_by_symbol["BTCUSDT"] = "0"
        aged = _admit(conn, old, fp)
        assert aged.reason == "snapshot_age"
        assert _rows(conn) == []
        fresh = _admit(
            conn,
            old,
            fp,
            settings=replace(build_ledger_settings(), snapshot_max_age_s=20),
        )
        assert fresh.ok
    finally:
        conn.close()


def test_stale_snapshot_is_ignored_and_a_released_reservation_stays_released(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        first = ExchangeBook()
        assert _admit(conn, first, fp, proposal=_proposal("intent-1")).ok
        assert release_remainder(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            intent_id="intent-1",
            status="CANCELED",
            now_ms=WALL,
        ).ok
        book = ExchangeBook()
        book.add_trade(2, "1")
        book.set_position("1", update_ms=SERVER - 1_000)
        book.risk_by_symbol["BTCUSDT"] = "0"
        second = _admit(conn, book, fp, proposal=_proposal("intent-2"))
        assert second.ok
        snapshots = [row for row in _rows(conn) if row["source"] == "snapshot"]
        assert [row["source_id"] for row in snapshots] == [str(SERVER)]
        released = [
            row
            for row in _rows(conn)
            if row["source_id"] == "intent-1" and row["entry_kind"] == "reservation"
        ]
        assert released and all(row["state"] == "released" for row in released)
    finally:
        conn.close()


def test_partial_fill_keeps_the_remainder_until_terminal_release(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        assert _admit(conn, book, fp, proposal=_proposal(risk="2", margin="1", slot="1", algo="1")).ok
        _attach_order(conn, fp, "55")
        booked = book_fill(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            fill=_fill(risk="0.5", fee_risk="0.25"),
            now_ms=WALL,
        )
        assert booked.ok and booked.reason == "booked"
        risk = next(
            row for row in _rows(conn) if row["resource"] == "risk" and row["entry_kind"] == "reservation"
        )
        assert risk["amount"] == "1.25" and risk["state"] == "open"
        exposure = next(
            row for row in _rows(conn) if row["entry_kind"] == "exposure" and row["source"] == "trade"
        )
        realised = next(row for row in _rows(conn) if row["entry_kind"] == "realised")
        assert exposure["amount"] == "0.5" and exposure["state"] == "open"
        assert (
            realised["amount"] == "-11" and realised["state"] == "consumed" and realised["source"] == "trade"
        )
        margin = next(row for row in _rows(conn) if row["resource"] == "margin")
        assert margin["state"] == "open" and margin["amount"] == "1"
        assert (
            release_remainder(
                conn,
                venue="live",
                account_fp=fp,
                symbol="BTCUSDT",
                intent_id="intent-1",
                status="NEW",
                now_ms=WALL,
            ).reason
            == "not_terminal"
        )
        assert release_remainder(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            intent_id="intent-1",
            status="CANCELED",
            now_ms=WALL + 1,
        ).ok
        open_left = [
            row for row in _rows(conn) if row["entry_kind"] == "reservation" and row["state"] == "open"
        ]
        assert open_left == []
        again = book_fill(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            fill=_fill(trade_id=8, risk="0.1"),
            now_ms=WALL,
        )
        assert again.reason == "released"
    finally:
        conn.close()


def test_entry_fee_and_realised_row_roll_back_together(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="2")).ok
        _attach_order(conn, fp, "55")
        conn.execute(
            """
            CREATE TRIGGER ledger_test_realised_boom
            BEFORE INSERT ON assist_quick_ledger_entry
            WHEN NEW.entry_kind = 'realised'
            BEGIN SELECT RAISE(ABORT, 'boom'); END
            """
        )
        alerts: list[str] = []
        result = book_fill(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            fill=_fill(risk="1", fee_risk="0.5"),
            now_ms=WALL,
            alert=lambda kind, _detail: alerts.append(kind),
        )
        assert result.reason == "db_failed" and alerts == ["db"]
        risk = next(row for row in _rows(conn) if row["entry_kind"] == "reservation")
        assert risk["amount"] == "2" and risk["state"] == "open"
        assert [row for row in _rows(conn) if row["entry_kind"] == "realised"] == []
    finally:
        conn.close()


def test_duplicate_exposure_does_not_keep_a_partial_consume(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="2")).ok
        _attach_order(conn, fp, "55")
        conn.execute(
            """
            INSERT INTO assist_quick_ledger_entry (
                venue, account_fp, symbol, resource, source, source_id, entry_kind,
                amount, state, exchange_event_ts_ms, created_at_ms, updated_at_ms
            ) VALUES ('live', ?, 'BTCUSDT', 'risk', 'trade', '9', 'exposure', '1', 'open', NULL, ?, ?)
            """,
            (fp, WALL, WALL),
        )
        conn.commit()
        result = book_fill(
            conn, venue="live", account_fp=fp, symbol="BTCUSDT", fill=_fill(trade_id=9, risk="1"), now_ms=WALL
        )
        assert result.reason == "duplicate"
        risk = next(row for row in _rows(conn) if row["entry_kind"] == "reservation")
        assert risk["amount"] == "2"
    finally:
        conn.close()


def test_same_trade_id_on_two_symbols_coexists_and_a_repeat_is_rejected(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, symbol="BTCUSDT", proposal=_proposal("intent-btc")).ok
        assert _admit(
            conn, ExchangeBook(), fp, symbol="ETHUSDT", holder="entry-2", proposal=_proposal("intent-eth")
        ).ok
        _attach_order(conn, fp, "55", symbol="BTCUSDT", intent="intent-btc")
        _attach_order(conn, fp, "55", symbol="ETHUSDT", intent="intent-eth")
        assert book_fill(conn, venue="live", account_fp=fp, symbol="BTCUSDT", fill=_fill(), now_ms=WALL).ok
        assert book_fill(conn, venue="live", account_fp=fp, symbol="ETHUSDT", fill=_fill(), now_ms=WALL).ok
        again = book_fill(conn, venue="live", account_fp=fp, symbol="BTCUSDT", fill=_fill(), now_ms=WALL)
        assert again.reason == "duplicate"
        realised = [
            row for row in _rows(conn) if row["entry_kind"] == "realised" and row["source"] == "trade"
        ]
        assert {row["symbol"] for row in realised} == {"BTCUSDT", "ETHUSDT"}
    finally:
        conn.close()


def test_incomplete_fee_books_nothing_and_blocks_admission(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        _attach_order(conn, fp, "55")
        missing = book_fill(
            conn,
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            fill=_fill(asset="BNB"),
            now_ms=WALL,
        )
        assert missing.reason == "fee_incomplete"
        assert [row for row in _rows(conn) if row["source"] == "trade"] == []
        blocked = ExchangeBook()
        blocked.add_trade(3, "1", symbol="ETHUSDT", asset="BNB", commission="1")
        blocked.set_position("1", symbol="ETHUSDT")
        blocked.risk_by_symbol["BTCUSDT"] = "0"
        refused = _admit(
            conn, blocked, fp, symbol="ETHUSDT", holder="entry-2", proposal=_proposal("intent-2")
        )
        assert refused.reason == "fee_incomplete"
        assert [row for row in _rows(conn) if row["symbol"] == "ETHUSDT"] == []
    finally:
        conn.close()


def test_apply_new_trades_rolls_back_when_a_later_fee_is_incomplete(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="2")).ok
        _attach_order(conn, fp, "55")
        book = ExchangeBook()
        book.add_trade(4, "0", pnl="-1", commission="0.5", risk_u="1")
        book.add_trade(5, "0", pnl="-1", commission="1", asset="BNB")
        result = apply_new_trades(
            conn, venue="live", account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL
        )
        assert result.reason == "fee_incomplete"
        assert [row for row in _rows(conn) if row["source"] == "trade"] == []
        risk = next(row for row in _rows(conn) if row["entry_kind"] == "reservation")
        assert risk["amount"] == "2"
    finally:
        conn.close()


def test_funding_is_its_own_realised_row(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.incomes = [
            {"symbol": "BTCUSDT", "incomeType": "COMMISSION", "tranId": "1", "income": "-1", "time": 10},
            {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "tranId": "2", "income": "-0.4", "time": 20},
        ]
        assert _admit(conn, book, fp).ok
        income_rows = [row for row in _rows(conn) if row["source"] == "income"]
        assert len(income_rows) == 1
        assert income_rows[0]["source_id"] == "2"
        assert income_rows[0]["entry_kind"] == "realised"
        assert income_rows[0]["state"] == "consumed"
        assert income_rows[0]["amount"] == "-0.4"
        direct = book_income(
            conn,
            venue="live",
            account_fp=fp,
            income=Income("9", "0.2", 30, "BTCUSDT"),
            now_ms=WALL,
        )
        assert direct.ok
        assert (
            book_income(
                conn,
                venue="live",
                account_fp=fp,
                income=Income("9", "0.2", 30, "BTCUSDT"),
                now_ms=WALL,
            ).reason
            == "duplicate"
        )
    finally:
        conn.close()


def test_main_headroom_refuses_what_does_not_fit_and_writes_no_main_rows(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        before = conn.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"]
        crowded = ExchangeBook()
        crowded.orders = [{"symbol": "ETHUSDT", "orderId": "9", "risk_u": "2"}]
        refused = _admit(conn, crowded, fp, proposal=_proposal(risk="1", cap="3"))
        assert refused.reason == "risk_headroom"
        assert _rows(conn) == []
        unpriced = ExchangeBook()
        unpriced.orders = [{"symbol": "ETHUSDT", "orderId": "8"}]
        assert _admit(conn, unpriced, fp).reason == "main_unpriced"
        _attach_order(conn, fp, "9", symbol="ETHUSDT", intent="intent-own")
        owned = ExchangeBook()
        owned.orders = [{"symbol": "ETHUSDT", "orderId": "9", "risk_u": "2"}]
        assert _admit(conn, owned, fp, proposal=_proposal(risk="1", cap="3")).ok
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"] == before
    finally:
        conn.close()


def test_algo_cap_uses_main_headroom_and_exchange_headroom(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "ETHUSDT", "algoId": str(index)} for index in range(6)]
        fit = replace(build_ledger_settings(), algo_cap=12, algo_headroom=1, main_headroom_algo=0)
        assert _admit(conn, book, fp, proposal=_proposal(algo="5"), settings=fit).ok
    finally:
        conn.close()
    conn, fp = _account(tmp_path, "tight.db")
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "ETHUSDT", "algoId": str(index)} for index in range(6)]
        tight = replace(build_ledger_settings(), algo_cap=12, algo_headroom=1, main_headroom_algo=1)
        refused = _admit(conn, book, fp, proposal=_proposal(algo="5"), settings=tight)
        assert refused.reason == "algo_cap"
        assert _rows(conn) == []
    finally:
        conn.close()


def test_enforced_shared_admission_fails_closed_on_live_and_stays_observe_on_demo(tmp_path: Path) -> None:
    live, live_fp = _account(tmp_path, "live.db", venue="live")
    demo, demo_fp = _account(tmp_path, "demo.db", venue="demo")
    try:
        enforced = replace(build_ledger_settings(), shared_admission="enforced")
        live_book = ExchangeBook()
        refused = _admit(live, live_book, live_fp, settings=enforced)
        assert refused.reason == "shared_admission_unavailable"
        assert live_book.calls == []
        assert _rows(live) == []
        demo_book = ExchangeBook()
        assert _admit(demo, demo_book, demo_fp, venue="demo", settings=enforced).ok
        assert demo_book.calls
        assert live.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"] == 0
    finally:
        live.close()
        demo.close()


def test_rate_limit_cooldown_ban_and_budget(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        weight = _weight(1000, used=0, cost=0)
        orders = _orders(100, used=0, cost=0, scope_id=fp)
        limited = apply_exchange_limit(
            conn,
            venue="live",
            now_ms=WALL,
            windows=(weight, orders),
            http_status=429,
            retry_after_s=30,
        )
        assert limited.ok
        rows = list(
            conn.execute("SELECT scope, kind, cooldown_until_ms, ban_until_ms FROM assist_quick_rate_state")
        )
        assert {(row["scope"], row["kind"]) for row in rows} == {
            ("ip", "ip_weight"),
            ("account", "account_orders"),
        }
        assert all(int(row["cooldown_until_ms"]) == WALL + 30_000 for row in rows)
        assert all(row["ban_until_ms"] is None for row in rows)
        blocked = _admit(conn, ExchangeBook(), fp, wall=WALL + 1)
        assert blocked.reason == "rate_cooldown"
        short = apply_exchange_limit(
            conn,
            venue="live",
            now_ms=WALL + 1,
            windows=(weight,),
            code=-1003,
            retry_after_s=1,
        )
        assert short.ok
        cool = conn.execute(
            "SELECT cooldown_until_ms FROM assist_quick_rate_state WHERE kind='ip_weight'"
        ).fetchone()
        assert int(cool["cooldown_until_ms"]) == WALL + 30_000
        alerts: list[str] = []
        banned = apply_exchange_limit(
            conn,
            venue="live",
            now_ms=WALL,
            windows=(weight,),
            http_status=418,
            retry_after_s=1,
            alert=lambda kind, _detail: alerts.append(kind),
        )
        assert banned.ok and alerts == ["ban"]
        assert dispatch_blocked(conn, "live", WALL + 1) is True
        observe = replace(build_ledger_settings(), rate_trust_mode="observe")
        assert _admit(conn, ExchangeBook(), fp, wall=WALL + 1, settings=observe).reason == "rate_ban"
    finally:
        conn.close()

    conn, fp = _account(tmp_path, "budget.db")
    try:
        over = (_weight(1000, used=300, cost=30), _orders(10_000, used=0, cost=1, scope_id=fp))
        refused = _admit(conn, ExchangeBook(), fp, rate_windows=over)
        assert refused.reason == "rate_budget"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_rate_state").fetchone()["n"] == 0
        assert _rows(conn) == []
        observe = replace(build_ledger_settings(), rate_trust_mode="observe")
        assert _admit(conn, ExchangeBook(), fp, rate_windows=over, settings=observe).ok
        orders_over = (_weight(100_000, used=0, cost=1), _orders(100, used=30, cost=5, scope_id=fp))
        fresh, fresh_fp = _account(tmp_path, "orders.db")
        try:
            assert _admit(fresh, ExchangeBook(), fresh_fp, rate_windows=orders_over).reason == "rate_budget"
        finally:
            fresh.close()
    finally:
        conn.close()


def test_retry_after_uses_the_later_of_header_and_backoff(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        window = _weight(1000)
        assert apply_exchange_limit(
            conn, venue="live", now_ms=WALL, windows=(window,), http_status=429, retry_after_s=100
        ).ok
        row = conn.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(row["cooldown_until_ms"]) == WALL + 100_000
        assert apply_exchange_limit(
            conn, venue="live", now_ms=WALL, windows=(window,), http_status=429, retry_after_s=2
        ).ok
        row = conn.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(row["cooldown_until_ms"]) == WALL + 100_000
    finally:
        conn.close()


def test_second_symbol_reserves_and_a_busy_symbol_does_not(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal("intent-btc", risk="2")).ok
        assert (
            _admit(
                conn,
                ExchangeBook(),
                fp,
                symbol="ETHUSDT",
                holder="entry-2",
                proposal=_proposal("intent-eth", risk="8", cap="10"),
            ).reason
            == "risk_headroom"
        )
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth", risk="1"),
        ).ok
        set_intent_state(
            conn,
            intent_id="intent-btc",
            venue="live",
            account_fp=fp,
            symbol="BTCUSDT",
            state="OPEN",
            position_flat=False,
            now_ms=WALL,
        )
        busy = _admit(conn, ExchangeBook(), fp, holder="entry-1", proposal=_proposal("intent-other"))
        assert busy.ok is False and busy.reason == "busy"
        other = acquire_symbol_lease(conn, "live", fp, "SOLUSDT", "holder-x", WALL, MONO)
        assert other.ok
        held = _admit(
            conn, ExchangeBook(), fp, symbol="SOLUSDT", holder="entry-1", proposal=_proposal("intent-sol")
        )
        assert held.reason == "held"
        assert [row for row in _rows(conn) if row["symbol"] == "SOLUSDT" and row["source"] == "intent"] == []
    finally:
        conn.close()


def test_lease_failure_leaves_no_reservation_and_db_failure_leaves_no_lease(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        grant = acquire_symbol_lease(conn, "live", fp, "BTCUSDT", "holder-x", WALL, MONO)
        assert grant.ok
        held = _admit(conn, ExchangeBook(), fp)
        assert held.reason == "held"
        assert _rows(conn) == []
        assert _lease(conn)["holder_id"] == "holder-x"
        alerts: list[str] = []

        def boom() -> None:
            raise sqlite3.OperationalError("disk")

        failed = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth"),
            on_locked=boom,
            alert=lambda kind, _detail: alerts.append(kind),
        )
        assert failed.reason == "db_failed" and alerts == ["db"]
        assert _lease(conn, "ETHUSDT") is None
        assert [row for row in _rows(conn) if row["symbol"] == "ETHUSDT"] == []
    finally:
        conn.close()


def test_handoff_does_not_create_or_release_reservations(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp).ok
        recorded = record_attempt(
            conn,
            attempt(account_fp=fp, epoch=1),
            signed=b"signed:body",
            signed_ts_ms=WALL,
            recv_window_ms=5000,
            now_wall_ms=WALL,
            now_mono_ms=MONO,
        )
        assert recorded.ok
        conn.execute("UPDATE assist_quick_attempt SET state='SENT' WHERE attempt_id='attempt-1'")
        conn.commit()
        before = [(row["source_id"], row["amount"], row["state"]) for row in _rows(conn)]
        handoff = transfer_lease_to_guard(
            conn, "live", fp, "BTCUSDT", "entry-1", 1, "guard-1", WALL + 20, MONO + 20
        )
        assert handoff.ok
        after = [(row["source_id"], row["amount"], row["state"]) for row in _rows(conn)]
        assert after == before
        released = release_lease(conn, "live", fp, "BTCUSDT", "guard-1", int(handoff.epoch or 0), WALL + 30)
        assert released.ok
        assert [(row["source_id"], row["amount"], row["state"]) for row in _rows(conn)] == before
    finally:
        conn.close()


def test_boot_repair_rebuilds_the_snapshot_and_a_db_failure_alerts(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.add_trade(6, "0.5")
        book.set_position("0.5")
        book.incomes = [
            {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "tranId": "4", "income": "0.1", "time": 40}
        ]
        repaired = repair_ledger(
            conn,
            venue="live",
            account_fp=fp,
            symbols=("BTCUSDT",),
            reader=book,
            now_ms=WALL,
        )
        assert repaired.ok and repaired.reason == "repaired"
        assert [row for row in _rows(conn) if row["source"] == "intent"] == []
        snapshot = next(row for row in _rows(conn) if row["source"] == "snapshot")
        assert snapshot["amount"] == "0.5" and snapshot["entry_kind"] == "exposure"
        income = next(row for row in _rows(conn) if row["source"] == "income")
        assert income["state"] == "consumed" and income["amount"] == "0.1"
        conn.execute(
            """
            CREATE TRIGGER ledger_test_boom
            BEFORE INSERT ON assist_quick_ledger_entry
            BEGIN SELECT RAISE(ABORT, 'boom'); END
            """
        )
        alerts: list[str] = []
        broken = repair_ledger(
            conn,
            venue="live",
            account_fp=fp,
            symbols=("ETHUSDT",),
            reader=ExchangeBook(),
            now_ms=WALL,
            alert=lambda kind, _detail: alerts.append(kind),
        )
        assert broken.reason == "db_failed" and alerts == ["db"]
        assert [row for row in _rows(conn) if row["symbol"] == "ETHUSDT"] == []
    finally:
        conn.close()


def test_two_writers_serialise_and_do_not_double_reserve(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    conn.close()
    held = threading.Event()
    release = threading.Event()
    results: dict[str, LedgerResult] = {}

    def hold() -> None:
        local = connect(tmp_path)
        try:

            def on_locked() -> None:
                held.set()
                assert release.wait(3)

            results["a"] = _admit(
                local,
                ExchangeBook(),
                fp,
                symbol="BTCUSDT",
                holder="entry-1",
                proposal=_proposal("intent-a"),
                on_locked=on_locked,
            )
        finally:
            local.close()

    def wait_for_other(symbol: str, intent: str, holder: str, key: str) -> None:
        assert held.wait(3)
        local = connect(tmp_path)
        try:
            started = time.monotonic()
            results[key] = _admit(
                local,
                ExchangeBook(),
                fp,
                symbol=symbol,
                holder=holder,
                proposal=_proposal(intent),
            )
            results_wait[key] = time.monotonic() - started
        finally:
            local.close()

    results_wait: dict[str, float] = {}
    first = threading.Thread(target=hold)
    second = threading.Thread(target=lambda: wait_for_other("ETHUSDT", "intent-b", "entry-2", "b"))
    first.start()
    second.start()
    assert held.wait(3)
    second.join(0.4)
    assert second.is_alive()
    release.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert results["a"].ok and results["b"].ok
    assert results_wait["b"] >= 0.3
    check = connect(tmp_path)
    try:
        symbols = {
            row["symbol"] for row in _rows(check) if row["resource"] == "risk" and row["source"] == "intent"
        }
        assert symbols == {"BTCUSDT", "ETHUSDT"}
    finally:
        check.close()

    same_held = threading.Event()
    same_release = threading.Event()
    same: dict[str, LedgerResult] = {}

    def hold_same() -> None:
        local = connect(tmp_path, "same.db")
        try:
            arm(local)

            def on_locked() -> None:
                same_held.set()
                assert same_release.wait(3)

            same["a"] = _admit(local, ExchangeBook(), fp, proposal=_proposal("intent-a"), on_locked=on_locked)
        finally:
            local.close()

    def second_same() -> None:
        assert same_held.wait(3)
        local = connect(tmp_path, "same.db")
        try:
            same["b"] = _admit(
                local,
                ExchangeBook(),
                fp,
                holder="entry-2",
                proposal=_proposal("intent-b"),
            )
        finally:
            local.close()

    threads = [threading.Thread(target=hold_same), threading.Thread(target=second_same)]
    for thread in threads:
        thread.start()
    assert same_held.wait(3)
    threads[1].join(0.4)
    assert threads[1].is_alive()
    same_release.set()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    assert same["a"].ok and same["b"].ok is False
    check = connect(tmp_path, "same.db")
    try:
        risks = [
            row for row in _rows(check) if row["resource"] == "risk" and row["entry_kind"] == "reservation"
        ]
        assert len(risks) == 1 and risks[0]["source_id"] == "intent-a"
    finally:
        check.close()


def test_main_modules_do_not_import_the_ledger() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist"
    for name in ("execute.py", "watch.py", "store.py", "quick_execute.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "quick_live" not in text
        assert "admit_quick_entry" not in text
        assert "ledger" not in text
