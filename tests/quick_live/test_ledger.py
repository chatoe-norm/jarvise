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
    Income,
    LedgerIoError,
    LedgerResult,
    Proposal,
    RateWindow,
    admit_quick_entry,
    apply_exchange_limit,
    book_income,
    build_ledger_settings,
    dispatch_blocked,
    fee_signed,
    guarded_call,
    ingest_fills,
    load_ledger_settings,
    net_trade_amount,
    rate_refresh_after_ms,
    repair_ledger,
    resolve_ledger_settings,
)
from jarvise_assist.quick_live.repo import (
    acquire_symbol_lease,
    insert_plan_in_tx,
    planned_client_id,
    record_attempt,
    release_lease,
    set_inert_override,
    set_intent_state,
    transfer_lease_to_guard,
)
from jarvise_assist.quick_live.settings_inert import (
    INERT_REGISTRY,
    canonical_inert_text,
    default_inert_text,
    inert_by_name,
    parse_stored_inert,
)
from jarvise_assist.store import ensure_settings
from jarvise_ingest.db import transaction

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
    "bandef": ("quick_ban_default_s", 120),
    "bakreset": ("quick_backoff_reset_s", 300),
    "acctcap": ("account_risk_cap_u", None),
    "ledsyms": ("quick_ledger_reconcile_max_symbols", 6),
    "ledpages": ("quick_ledger_trade_pages_max", 5),
    "ledeps": ("quick_ledger_qty_epsilon", "0"),
    "ledunres": ("quick_ledger_unresolved_scope", "account"),
    "ledqmode": ("quick_ledger_quarantine_mode", "derived"),
    "ledqscope": ("quick_ledger_quarantine_scope", "symbol"),
    "ledexp": ("quick_ledger_open_exposure", "proportional"),
    "ledresol": ("quick_ledger_resolve_retry_s", 60),
    "ledfund": ("quick_ledger_funding_attribution", "open_window"),
    "ledhedge": ("quick_ledger_hedge_mode_action", "refuse"),
    "ledflag": ("quick_ledger_algo_flag_missing_action", "refuse"),
    "lednottl": ("quick_ledger_plan_no_attempt_ttl_s", 900),
    "ledflat": ("quick_ledger_flat_settle_s", 300),
    "ledaqry": ("quick_ledger_algo_parent_query_s", 60),
    "ledaqkp": ("quick_ledger_parent_query_keep", 1),
    "ledkids": ("quick_ledger_settle_known_ids_max", 1000),
    "rsvttl": ("shared_reservation_ttl_s", 600),
}

# Successful admits use demo. Venue live is refused until shared admission exists.
VENUE = "demo"


@dataclass
class _Pos:
    symbol: str
    position_amt: Decimal
    update_time_ms: int | None
    position_side: str = "BOTH"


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
        # Seed risk_pct is 1.0, so equity 100 freezes U at 1, matching Proposal.u "1".
        self.wallet = Decimal("100")
        self.unrealized = Decimal("0")
        self.equity_error: BaseException | None = None
        self.orders_by_client: dict[tuple[str, str], dict[str, Any]] = {}
        self.algos_by_id: dict[tuple[str, str], dict[str, Any]] = {}
        self.on_user_trades: Callable[[int | None], None] | None = None
        self.on_position: Callable[[str | None], None] | None = None
        self._seq = 0

    def _hit(self, name: str) -> None:
        if _LEDGER_TX.get():
            raise LedgerIoError(name)
        self.calls.append(name)

    def usdt_wallet(self) -> tuple[Decimal, Decimal]:
        self._hit("usdt_wallet")
        if self.equity_error is not None:
            raise self.equity_error
        return (self.wallet, self.wallet)

    def cached_unrealized_usdt(self) -> str | None:
        self._hit("cached_unrealized")
        if self.equity_error is not None:
            raise self.equity_error
        return format(self.unrealized, "f")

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

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self._hit("user_trades")
        if self.on_user_trades is not None:
            self.on_user_trades(from_id)
        wanted = symbol.upper()
        rows = [dict(row) for row in self.trades if str(row.get("symbol") or "").upper() == wanted]
        if from_id is not None:
            rows = [row for row in rows if int(row["id"]) >= from_id]
        rows.sort(key=lambda row: int(row["id"]))
        if limit is not None:
            return rows[:limit]
        return rows

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
    ) -> dict[str, Any] | None:
        self._hit("query_algo_order")
        found: dict[str, Any] | None = None
        if client_algo_id is not None:
            found = self.orders_by_client.get((symbol.upper(), client_algo_id))
        if found is None and algo_id is not None:
            found = self.algos_by_id.get((symbol.upper(), algo_id))
        if found is None and algo_id is not None:
            for row in self.algos:
                if (
                    str(row.get("algoId") or "") == algo_id
                    and str(row.get("symbol") or "").upper() == symbol.upper()
                ):
                    found = row
                    break
        if found is None:
            return None
        return dict(found)

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        self._hit("income")
        return _filter_symbol(self.incomes, symbol)

    def server_time_ms(self) -> int:
        self._hit("server_time_ms")
        return self.server_ms

    def position_risk_u(self, symbol: str) -> str | None:
        self._hit("position_risk_u")
        return self.risk_by_symbol.get(symbol.upper())

    def query_order(
        self, *, symbol: str, orig_client_order_id: str | None = None, order_id: str | int | None = None
    ) -> dict[str, Any] | None:
        self._hit("query_order")
        if order_id is not None:
            return None
        found = self.orders_by_client.get((symbol.upper(), str(orig_client_order_id)))
        if found is None:
            return None
        return dict(found)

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
        client_id: str | None = None,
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
        if client_id is not None:
            row["clientOrderId"] = client_id
        self.trades.append(row)

    def set_position(self, amt: str, *, symbol: str = "BTCUSDT", update_ms: int = SERVER) -> None:
        self.positions = [row for row in self.positions if row.symbol.upper() != symbol.upper()]
        self.positions.append(_Pos(symbol.upper(), Decimal(amt), update_ms))


def _filter_symbol(rows: list[dict[str, Any]], symbol: str | None) -> list[dict[str, Any]]:
    if symbol is None:
        return [dict(row) for row in rows]
    wanted = symbol.upper()
    return [dict(row) for row in rows if str(row.get("symbol") or "").upper() == wanted]


def _relax_policy(conn: sqlite3.Connection) -> None:
    """Keep older admission tests off the new day cap, streak, and group limits.

    The registry defaults would refuse a second same-direction bot and a third
    slot, and the seeded risk percent fails the cap invariant. These rows are
    the test stand-in for a loose caller cap. Policy tests pass ``policy='strict'``.
    """
    rows = (
        ("quick_day_loss_cap_r", "0"),
        ("quick_day_loss_cap_pct", "0"),
        ("quick_max_concurrent", "4"),
        ("quick_group_same_dir_cap", "3"),
        ("quick_max_consec_losses", "0"),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_config (key, value, updated_at_ms)
        VALUES ('quick_same_side_cap', '5', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """
    )
    for key, value in rows:
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES (?, ?, 'test', 0)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )
    conn.commit()


def use_day_cap(
    conn: sqlite3.Connection,
    cap_r: str | None = None,
    *,
    concurrent: str | None = None,
) -> None:
    """Turn the R-leg day cap on for the next admission. The percent leg stays off.

    ``Proposal.risk_cap_u`` is ignored. A test that used to pass a tight ``cap=``
    sets this cap instead. ``cap_r`` must stay at least ``concurrent`` or the
    next admission fails closed as ``policy_invalid``.
    """
    pairs: list[tuple[str, str]] = []
    if cap_r is not None:
        pairs.append(("quick_day_loss_cap_r", cap_r))
        pairs.append(("quick_day_loss_cap_pct", "0"))
    if concurrent is not None:
        pairs.append(("quick_max_concurrent", concurrent))
    for key, value in pairs:
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES (?, ?, 'test', 0)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )
    conn.commit()


def _account(
    tmp_path: Path,
    name: str = "quick.db",
    *,
    venue: str = VENUE,
    policy: str = "relaxed",
) -> tuple[sqlite3.Connection, str]:
    conn = connect(tmp_path, name)
    fp = arm(conn, venue=venue).account_fp
    assert isinstance(fp, str) and fp
    if policy == "relaxed":
        _relax_policy(conn)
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
    venue: str = VENUE,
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
    order_id: str | None,
    *,
    symbol: str = "BTCUSDT",
    intent: str = "intent-1",
    venue: str = VENUE,
    client_id: str | None = None,
    state: str = "TERMINAL",
    outcome: str | None = "FILLED",
    leg: str = "entry",
    planned_slot: str | None = None,
) -> None:
    stored_client = client_id if client_id is not None else planned_client_id(intent, "mkt")
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, terminal_outcome, planned_slot, planned_used,
            exchange_order_id, created_at_ms, updated_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            f"att-{symbol}-{order_id or stored_client}",
            intent,
            venue,
            fp,
            symbol,
            leg,
            0,
            0,
            stored_client,
            state,
            outcome,
            planned_slot,
            0,
            order_id,
            WALL,
            WALL,
        ),
    )
    conn.commit()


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
    blank, blank_tag = net_trade_amount("0", "1", "")
    assert blank is None and blank_tag == "fee"
    free, free_tag = net_trade_amount("0", "0", "")
    assert free == "0" and free_tag is None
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
    assert loaded.ban_default_s == 120
    assert loaded.backoff_reset_s == 300
    assert loaded.account_risk_cap_u is None
    retry = next(item for item in INERT_REGISTRY if item.key == "quick_ledger_retry_max")
    assert retry.help == "Total attempts, including the first. 1 means no retry."
    with pytest.raises(ValueError):
        parse_stored_inert("quick_backoff_s", "٥")
    assert loaded.ratelimit_refresh_min == 60
    assert loaded.algo_cap == 200 and loaded.algo_headroom == 5
    assert rate_refresh_after_ms(loaded) == 3_600_000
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
            elif entry.kind == "decimal":
                assert entry.decimal_max is not None
                parse_stored_inert(key, str(Decimal(entry.decimal_max) + 1))
            else:
                parse_stored_inert(key, "nope")
    assert parse_stored_inert("account_risk_cap_u", "2.04") == Decimal("2.04")
    assert parse_stored_inert("account_risk_cap_u", "0.1") == Decimal("0.1")
    assert parse_stored_inert("account_risk_cap_u", "100") == Decimal("100")
    with pytest.raises(ValueError):
        parse_stored_inert("account_risk_cap_u", "100.1")
    with pytest.raises(ValueError):
        canonical_inert_text("account_risk_cap_u", 1.5)
    with pytest.raises(ValueError):
        parse_stored_inert("account_risk_cap_u", "1_5")
    with pytest.raises(ValueError):
        parse_stored_inert("account_risk_cap_u", "١.٥")
    assert canonical_inert_text("account_risk_cap_u", None) == ""
    assert default_inert_text("account_risk_cap_u") == ""
    with pytest.raises(ValueError):
        parse_stored_inert("quick_backoff_reset_s", "29")
    conn, _fp = _account(tmp_path)
    try:
        with pytest.raises(ValueError):
            set_inert_override(conn, "account_risk_cap_u", None, WALL)
        assert (
            conn.execute(
                "SELECT value FROM assist_quick_inert_setting WHERE key=?",
                ("account_risk_cap_u",),
            ).fetchone()
            is None
        )
        set_inert_override(conn, "ledage", 120, WALL)
        set_inert_override(conn, "acctcap", "4.5", WALL)
        overridden = load_ledger_settings(conn)
        assert overridden.snapshot_max_age_s == 120
        assert overridden.account_risk_cap_u == Decimal("4.5")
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
        plan = conn.execute("SELECT * FROM assist_quick_intent_plan").fetchone()
        assert plan is not None
        assert plan["planned_risk_u"] == "1.5"
        assert plan["planned_margin"] == "2"
        assert int(plan["planned_algo_slots"]) == 1
        assert plan["side"] == "long"
        assert plan["symbol"] == "BTCUSDT"
        assert _lease(conn)["holder_id"] == "entry-1"
        assert book.calls.index("server_time_ms") < book.calls.index("user_trades")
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
                ) VALUES (?, ?, 'BTCUSDT', 'positions', ?, NULL, NULL, ?)
                ON CONFLICT(venue, account_fp, symbol, stream) DO UPDATE SET
                    server_ts=excluded.server_ts, updated_at_ms=excluded.updated_at_ms
                """,
                (VENUE, fp, len(seen), len(seen)),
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
        grant = acquire_symbol_lease(conn, VENUE, fp, "BTCUSDT", "entry-1", WALL, MONO)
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
                    attempt(
                        account_fp=fp,
                        attempt_id="sl-1",
                        leg="sl",
                        client_order_id="sl-cid",
                        epoch=1,
                        venue=VENUE,
                    ),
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
        assert result.reason == "symbol_not_exclusive"
        assert _rows(conn) == []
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
        assert result.reason == "symbol_not_exclusive"
        assert [row for row in _rows(conn) if row["source"] == "trade"] == []
        applied = ingest_fills(conn, venue=VENUE, account_fp=fp, symbol="BTCUSDT", reader=book, now_ms=WALL)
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
        held = ExchangeBook()
        _attach_order(conn, fp, "55")
        held.add_trade(1, "1", order_id="55", risk_u="1", pnl="0", commission="0")
        held.set_position("1", update_ms=SERVER - 11_000)
        held.risk_by_symbol["BTCUSDT"] = "0"
        aged = _admit(conn, held, fp)
        assert aged.reason == "symbol_not_exclusive"
        assert [row for row in _rows(conn) if row["source"] == "snapshot"] == []
        mark = conn.execute(
            "SELECT server_ts FROM assist_quick_ledger_watermark WHERE stream='positions'"
        ).fetchone()
        assert int(mark["server_ts"]) == SERVER
    finally:
        conn.close()

    gap_conn, gap_fp = _account(tmp_path, "gap.db")
    try:
        gap = ExchangeBook()
        gap.add_trade(1, "1")
        gap.set_position("1")
        gap.risk_by_symbol["BTCUSDT"] = "0"
        gap.server_ms = SERVER - 11_000

        def on_position(_symbol: str | None) -> None:
            gap.server_ms = SERVER

        gap.on_position = on_position
        stale = _admit(gap_conn, gap, gap_fp)
        assert stale.reason == "snapshot_age"
        assert _rows(gap_conn) == []
    finally:
        gap_conn.close()

    flat_conn, flat_fp = _account(tmp_path, "flat-gap.db")
    try:
        flat = ExchangeBook()
        flat.server_ms = SERVER - 11_000

        def bump(_symbol: str | None) -> None:
            flat.server_ms = SERVER

        flat.on_position = bump
        assert _admit(flat_conn, flat, flat_fp).reason == "snapshot_age"
        assert _rows(flat_conn) == []
    finally:
        flat_conn.close()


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
            venue=VENUE,
            account_fp=fp,
            income=Income("9", "0.2", 30, "BTCUSDT"),
            now_ms=WALL,
        )
        assert direct.ok and direct.reason == "booked"
        assert (
            book_income(
                conn,
                venue=VENUE,
                account_fp=fp,
                income=Income("9", "0.2", 30, "BTCUSDT"),
                now_ms=WALL,
            ).reason
            == "booked"
        )
        stored = [row for row in _rows(conn) if row["source"] == "income" and row["source_id"] == "9"]
        assert len(stored) == 1
    finally:
        conn.close()


def test_main_headroom_refuses_what_does_not_fit_and_writes_no_main_rows(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        before = conn.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"]
        crowded = ExchangeBook()
        crowded.orders = [{"symbol": "ETHUSDT", "orderId": "9", "risk_u": "2"}]
        # Day cap ignores Main. The account ceiling is what refuses this book.
        account = replace(build_ledger_settings(), account_risk_cap_u=Decimal("3"))
        refused = _admit(conn, crowded, fp, proposal=_proposal(risk="1", cap="3"), settings=account)
        assert refused.reason == "account_cap"
        assert _rows(conn) == []
        unpriced = ExchangeBook()
        unpriced.orders = [{"symbol": "ETHUSDT", "orderId": "8"}]
        assert _admit(conn, unpriced, fp).reason == "main_unpriced"
        _attach_order(conn, fp, "9", symbol="ETHUSDT", intent="intent-own")
        # A ref counts as Quick only when its intent has a plan. No plan is Main.
        with transaction(conn):
            insert_plan_in_tx(
                conn,
                intent_id="intent-own",
                venue=VENUE,
                account_fp=fp,
                symbol="ETHUSDT",
                side="long",
                planned_qty="1",
                planned_risk_u="1",
                planned_margin="0",
                planned_algo_slots=0,
                unit_usdt="1",
                generation_start_trade_id=0,
                now_ms=WALL,
            )
        owned = ExchangeBook()
        owned.orders = [{"symbol": "ETHUSDT", "orderId": "9", "risk_u": "2"}]
        assert _admit(conn, owned, fp, proposal=_proposal(risk="1", cap="3"), settings=account).ok
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"] == before
    finally:
        conn.close()


def test_algo_cap_uses_main_headroom_and_exchange_headroom(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "ETHUSDT", "algoId": str(index), "reduceOnly": True} for index in range(6)]
        fit = replace(build_ledger_settings(), algo_cap=12, algo_headroom=1, main_headroom_algo=0)
        assert _admit(conn, book, fp, proposal=_proposal(algo="5"), settings=fit).ok
    finally:
        conn.close()
    conn, fp = _account(tmp_path, "tight.db")
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "ETHUSDT", "algoId": str(index), "reduceOnly": True} for index in range(6)]
        tight = replace(build_ledger_settings(), algo_cap=12, algo_headroom=1, main_headroom_algo=1)
        refused = _admit(conn, book, fp, proposal=_proposal(algo="5"), settings=tight)
        assert refused.reason == "algo_cap"
        assert _rows(conn) == []
    finally:
        conn.close()


def test_live_admission_is_refused_in_observe_and_enforced(tmp_path: Path) -> None:
    live, live_fp = _account(tmp_path, "live.db", venue="live")
    demo, demo_fp = _account(tmp_path, "demo.db", venue="demo")
    paper, paper_fp = _account(tmp_path, "paper.db", venue="paper")
    try:
        for mode in ("observe", "enforced"):
            settings = replace(build_ledger_settings(), shared_admission=mode)
            book = ExchangeBook()
            refused = _admit(live, book, live_fp, venue="live", settings=settings)
            assert refused.reason == "live_admission_unavailable"
            assert book.calls == []
        assert _rows(live) == []
        demo_book = ExchangeBook()
        enforced = replace(build_ledger_settings(), shared_admission="enforced")
        assert _admit(demo, demo_book, demo_fp, venue="demo", settings=enforced).ok
        assert demo_book.calls
        paper_book = ExchangeBook()
        observe = replace(build_ledger_settings(), shared_admission="observe")
        assert _admit(paper, paper_book, paper_fp, venue="paper", settings=observe).ok
        assert live.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"] == 0
    finally:
        live.close()
        demo.close()
        paper.close()


def test_rate_limit_cooldown_ban_and_budget(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        weight = _weight(1000, used=0, cost=0)
        orders = _orders(100, used=0, cost=0, scope_id=fp)
        limited = apply_exchange_limit(
            conn,
            venue=VENUE,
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
            venue=VENUE,
            now_ms=WALL + 1,
            windows=(weight,),
            code=-1003,
            retry_after_s=1,
        )
        assert short.ok
        cool = conn.execute(
            "SELECT cooldown_until_ms FROM assist_quick_rate_state WHERE kind='ip_weight'"
        ).fetchone()
        assert int(cool["cooldown_until_ms"]) == WALL + 1 + 60_000
        alerts: list[str] = []
        banned = apply_exchange_limit(
            conn,
            venue=VENUE,
            now_ms=WALL,
            windows=(weight,),
            http_status=418,
            retry_after_s=1,
            alert=lambda kind, _detail: alerts.append(kind),
        )
        assert banned.ok and alerts == ["ban"]
        assert dispatch_blocked(conn, VENUE, WALL + 1) is True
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
            conn, venue=VENUE, now_ms=WALL, windows=(window,), http_status=429, retry_after_s=100
        ).ok
        row = conn.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(row["cooldown_until_ms"]) == WALL + 100_000
        assert apply_exchange_limit(
            conn, venue=VENUE, now_ms=WALL, windows=(window,), http_status=429, retry_after_s=2
        ).ok
        row = conn.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(row["cooldown_until_ms"]) == WALL + 100_000
    finally:
        conn.close()


def test_second_symbol_reserves_and_a_busy_symbol_does_not(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal("intent-btc", risk="2")).ok
        use_day_cap(conn, "10")
        assert (
            _admit(
                conn,
                ExchangeBook(),
                fp,
                symbol="ETHUSDT",
                holder="entry-2",
                proposal=_proposal("intent-eth", risk="9", cap="10"),
            ).reason
            == "day_cap"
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
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            state="OPEN",
            position_flat=False,
            now_ms=WALL,
        )
        busy = _admit(conn, ExchangeBook(), fp, holder="entry-1", proposal=_proposal("intent-other"))
        assert busy.ok is False and busy.reason == "busy"
        other = acquire_symbol_lease(conn, VENUE, fp, "SOLUSDT", "holder-x", WALL, MONO)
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
        grant = acquire_symbol_lease(conn, VENUE, fp, "BTCUSDT", "holder-x", WALL, MONO)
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
            attempt(account_fp=fp, epoch=1, venue=VENUE),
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
            conn, VENUE, fp, "BTCUSDT", "entry-1", 1, "guard-1", WALL + 20, MONO + 20
        )
        assert handoff.ok
        after = [(row["source_id"], row["amount"], row["state"]) for row in _rows(conn)]
        assert after == before
        released = release_lease(conn, VENUE, fp, "BTCUSDT", "guard-1", int(handoff.epoch or 0), WALL + 30)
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
            venue=VENUE,
            account_fp=fp,
            symbols=("BTCUSDT",),
            reader=book,
            now_ms=WALL,
        )
        assert repaired.ok and repaired.reason == "repaired"
        assert [row for row in _rows(conn) if row["source"] == "intent"] == []
        assert [row for row in _rows(conn) if row["source"] == "snapshot"] == []
        fill = conn.execute("SELECT qty_signed FROM assist_quick_fill WHERE trade_id=6").fetchone()
        assert fill is not None and fill["qty_signed"] == "0.5"
        income = next(row for row in _rows(conn) if row["source"] == "income")
        assert income["state"] == "consumed" and income["amount"] == "0.1" and income["source_id"] == "4"
        conn.execute(
            """
            CREATE TRIGGER ledger_test_boom
            BEFORE INSERT ON assist_quick_fill
            BEGIN SELECT RAISE(ABORT, 'boom'); END
            """
        )
        alerts: list[str] = []
        broken_book = ExchangeBook()
        broken_book.add_trade(3, "1", symbol="ETHUSDT")
        broken_book.set_position("1", symbol="ETHUSDT")
        broken = repair_ledger(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbols=("ETHUSDT",),
            reader=broken_book,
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
        symbols = {row["symbol"] for row in check.execute("SELECT symbol FROM assist_quick_intent_plan")}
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
            _relax_policy(local)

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
        plans = list(check.execute("SELECT intent_id FROM assist_quick_intent_plan"))
        assert len(plans) == 1 and plans[0]["intent_id"] == "intent-a"
    finally:
        check.close()


def test_hour_old_held_position_repairs_and_admits(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        old = SERVER - 3_600_000
        book = ExchangeBook()
        book.add_trade(8, "1")
        book.set_position("1", update_ms=old)
        book.risk_by_symbol["BTCUSDT"] = "0"
        repaired = repair_ledger(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbols=("BTCUSDT",),
            reader=book,
            now_ms=WALL,
        )
        assert repaired.ok and repaired.reason == "repaired"
        assert [row for row in _rows(conn) if row["source"] == "snapshot"] == []
        mark = conn.execute(
            "SELECT server_ts FROM assist_quick_ledger_watermark WHERE stream='positions'"
        ).fetchone()
        assert int(mark["server_ts"]) == SERVER
        admitted = _admit(conn, book, fp, holder="entry-2", proposal=_proposal("intent-2"))
        assert admitted.reason == "symbol_not_exclusive"
    finally:
        conn.close()


def test_main_bnb_fee_does_not_block_quick_admission(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.add_trade(3, "0", order_id="77", asset="BNB", commission="1")
        assert _admit(conn, book, fp).ok
        assert [row for row in _rows(conn) if row["source"] == "trade"] == []
    finally:
        conn.close()


def test_backoff_escalates_caps_and_418_uses_ban_default(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        window = _weight(1000)
        now = WALL
        delay = 5_000
        for _step in range(3):
            assert apply_exchange_limit(
                conn, venue=VENUE, now_ms=now, windows=(window,), http_status=429, retry_after_s=None
            ).ok
            until = int(_rate_until(conn, "cooldown_until_ms"))
            assert until == now + delay
            now = until
            delay *= 2
    finally:
        conn.close()

    conn, _fp = _account(tmp_path, "cap.db")
    try:
        window = _weight(1000)
        capped = replace(build_ledger_settings(), backoff_max_s=10)
        now = WALL
        for delay in (5_000, 10_000, 10_000):
            assert apply_exchange_limit(
                conn,
                venue=VENUE,
                now_ms=now,
                windows=(window,),
                http_status=429,
                retry_after_s=None,
                settings=capped,
            ).ok
            until = int(_rate_until(conn, "cooldown_until_ms"))
            assert until == now + delay
            now = until
    finally:
        conn.close()

    conn, _fp = _account(tmp_path, "ban.db")
    try:
        window = _weight(1000)
        assert apply_exchange_limit(
            conn, venue=VENUE, now_ms=WALL, windows=(window,), http_status=418, retry_after_s=None
        ).ok
        assert int(_rate_until(conn, "ban_until_ms")) == WALL + 120_000
        assert apply_exchange_limit(
            conn, venue=VENUE, now_ms=WALL, windows=(window,), http_status=418, retry_after_s=1
        ).ok
        assert int(_rate_until(conn, "ban_until_ms")) == WALL + 120_000
        assert apply_exchange_limit(
            conn, venue=VENUE, now_ms=WALL, windows=(window,), http_status=418, retry_after_s=200
        ).ok
        assert int(_rate_until(conn, "ban_until_ms")) == WALL + 200_000
        assert apply_exchange_limit(
            conn, venue=VENUE, now_ms=WALL, windows=(window,), http_status=418, retry_after_s=1
        ).ok
        assert int(_rate_until(conn, "ban_until_ms")) == WALL + 200_000
        assert dispatch_blocked(conn, VENUE, WALL + 1) is True
    finally:
        conn.close()


def _rate_until(conn: sqlite3.Connection, column: str) -> int:
    if column == "ban_until_ms":
        row = conn.execute("SELECT ban_until_ms AS until_ms FROM assist_quick_rate_state").fetchone()
    else:
        row = conn.execute("SELECT cooldown_until_ms AS until_ms FROM assist_quick_rate_state").fetchone()
    assert row is not None and row["until_ms"] is not None
    return int(row["until_ms"])


def test_symbol_reserved_ignores_another_symbol(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth"),
        ).ok
        grant = acquire_symbol_lease(conn, VENUE, fp, "BTCUSDT", "entry-1", WALL, MONO)
        assert grant.ok
        admitted = _admit(conn, ExchangeBook(), fp, proposal=_proposal("intent-btc"))
        assert admitted.ok and admitted.reason != "symbol_reserved"
        reserved = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth-2"),
        )
        assert reserved.reason == "busy"
    finally:
        conn.close()


def test_duplicate_intent_is_reported_before_headroom_or_busy(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="1")).ok
        tight = _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="100", cap="1"))
        assert tight.reason == "duplicate"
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
        busy = _admit(conn, ExchangeBook(), fp, proposal=_proposal("intent-1"))
        assert busy.reason == "duplicate"
    finally:
        conn.close()


def test_release_and_limit_report_sqlite_errors(tmp_path: Path) -> None:
    conn, _fp = _account(tmp_path, "rate-boom.db")
    try:
        conn.execute(
            """
            CREATE TRIGGER ledger_test_rate_boom
            BEFORE INSERT ON assist_quick_rate_state
            BEGIN SELECT RAISE(ABORT, 'boom'); END
            """
        )
        failed = apply_exchange_limit(
            conn, venue=VENUE, now_ms=WALL, windows=(_weight(1000),), http_status=429, retry_after_s=1
        )
        assert failed.reason == "db_failed"
    finally:
        conn.close()


def test_day_cap_admits_two_one_u_trades_and_refuses_the_third(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        use_day_cap(conn, concurrent="2")
        assert _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="1", cap="2.04")).ok
        assert _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth", risk="1", cap="2.04"),
        ).ok
        refused = _admit(
            conn,
            ExchangeBook(),
            fp,
            symbol="SOLUSDT",
            holder="entry-3",
            proposal=_proposal("intent-sol", risk="1", cap="2.04"),
        )
        assert refused.reason == "max_concurrent"
        assert [row for row in _rows(conn) if row["symbol"] == "SOLUSDT"] == []
    finally:
        conn.close()

    skipped, skipped_fp = _account(tmp_path, "main-ignored.db")
    try:
        book = ExchangeBook()
        book.orders = [{"symbol": "ETHUSDT", "orderId": "9", "risk_u": "9"}]
        assert _admit(skipped, book, skipped_fp, proposal=_proposal(risk="1", cap="10")).ok
    finally:
        skipped.close()

    loss, loss_fp = _account(tmp_path, "gross.db")
    try:
        assert book_income(
            loss,
            venue=VENUE,
            account_fp=loss_fp,
            income=Income("fee-1", "-0.5", SERVER, "BTCUSDT"),
            now_ms=WALL,
        ).ok
        assert _admit(loss, ExchangeBook(), loss_fp, proposal=_proposal(risk="1", cap="2.04")).ok
        # Funding booked before any plan is not an open-Quick loss.
        second = _admit(
            loss,
            ExchangeBook(),
            loss_fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth", risk="1", cap="2.04"),
        )
        assert second.ok
    finally:
        loss.close()


def test_account_cap_counts_main_and_headroom_when_set(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        tight = replace(build_ledger_settings(), account_risk_cap_u=Decimal("1.5"))
        refused = _admit(conn, ExchangeBook(), fp, proposal=_proposal(risk="1", cap="2.04"), settings=tight)
        assert refused.reason == "account_cap"
        assert _rows(conn) == []
        crowded = ExchangeBook()
        crowded.orders = [{"symbol": "ETHUSDT", "orderId": "9", "risk_u": "2"}]
        wider = replace(build_ledger_settings(), account_risk_cap_u=Decimal("3.9"))
        assert (
            _admit(conn, crowded, fp, proposal=_proposal(risk="1", cap="2.04"), settings=wider).reason
            == "account_cap"
        )
    finally:
        conn.close()


def test_backoff_resets_after_a_quiet_gap_and_418_keeps_the_ladder(tmp_path: Path) -> None:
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
        assert apply_exchange_limit(
            conn,
            venue=VENUE,
            now_ms=WALL + 1_000,
            windows=(window,),
            http_status=418,
            retry_after_s=None,
            settings=reset,
        ).ok
        row = conn.execute(
            """
            SELECT cooldown_until_ms, ban_until_ms, updated_at_ms
            FROM assist_quick_rate_state
            """
        ).fetchone()
        assert int(row["cooldown_until_ms"]) == WALL + 5_000
        assert int(row["updated_at_ms"]) == WALL
        assert int(row["ban_until_ms"]) == WALL + 1_000 + 120_000
        assert apply_exchange_limit(
            conn,
            venue=VENUE,
            now_ms=WALL + 5_000,
            windows=(window,),
            http_status=429,
            retry_after_s=None,
            settings=reset,
        ).ok
        cooled = conn.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(cooled["cooldown_until_ms"]) == WALL + 5_000 + 10_000
    finally:
        conn.close()

    early, _early_fp = _account(tmp_path, "early.db")
    try:
        window = _weight(1000)
        reset = replace(build_ledger_settings(), backoff_reset_s=30)
        now = WALL
        for delay in (5_000, 10_000):
            assert apply_exchange_limit(
                early,
                venue=VENUE,
                now_ms=now,
                windows=(window,),
                http_status=429,
                retry_after_s=None,
                settings=reset,
            ).ok
            now += delay
        before = now + 30_000 - 1
        assert apply_exchange_limit(
            early,
            venue=VENUE,
            now_ms=before,
            windows=(window,),
            http_status=429,
            retry_after_s=None,
            settings=reset,
        ).ok
        row = early.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(row["cooldown_until_ms"]) == before + 20_000
    finally:
        early.close()

    quiet, _quiet_fp = _account(tmp_path, "quiet.db")
    try:
        window = _weight(1000)
        reset = replace(build_ledger_settings(), backoff_reset_s=30)
        now = WALL
        for delay in (5_000, 10_000):
            assert apply_exchange_limit(
                quiet,
                venue=VENUE,
                now_ms=now,
                windows=(window,),
                http_status=429,
                retry_after_s=None,
                settings=reset,
            ).ok
            now += delay
        quiet_at = now + 30_000
        assert apply_exchange_limit(
            quiet,
            venue=VENUE,
            now_ms=quiet_at,
            windows=(window,),
            http_status=429,
            retry_after_s=None,
            settings=reset,
        ).ok
        row = quiet.execute("SELECT cooldown_until_ms FROM assist_quick_rate_state").fetchone()
        assert int(row["cooldown_until_ms"]) == quiet_at + 5_000
    finally:
        quiet.close()


def test_repair_skips_an_aborted_unused_planned_attempt(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        _attach_order(
            conn, fp, None, intent="intent-abort", client_id="abort-client", state="ABORTED", outcome=None
        )
        _attach_order(
            conn,
            fp,
            None,
            intent="intent-plan",
            client_id="planned-client",
            state="PLANNED",
            outcome=None,
            leg="sl",
            planned_slot="sl0",
        )
        _attach_order(
            conn,
            fp,
            None,
            intent="intent-reject",
            client_id="reject-client",
            state="TERMINAL",
            outcome="REJECTED",
        )
        _attach_order(
            conn, fp, None, intent="intent-sent", client_id="sent-client", state="SENT", outcome=None
        )
        book = ExchangeBook()
        book.orders_by_client[("BTCUSDT", "sent-client")] = {"orderId": "4242", "status": "FILLED"}
        assert repair_ledger(
            conn, venue=VENUE, account_fp=fp, symbols=("BTCUSDT",), reader=book, now_ms=WALL
        ).ok
        stored = {
            str(row["client_order_id"]): row["exchange_order_id"]
            for row in conn.execute("SELECT client_order_id, exchange_order_id FROM assist_quick_attempt")
        }
        assert book.calls.count("query_order") == 1
        assert stored["sent-client"] == "4242"
        assert stored["abort-client"] is None
        assert stored["planned-client"] is None
        assert stored["reject-client"] is None
    finally:
        conn.close()


def _account_cap(cap: str = "3"):
    return replace(build_ledger_settings(), account_risk_cap_u=Decimal(cap))


def test_manual_position_refuses_quick_admission(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        book = ExchangeBook()
        book.add_trade(1, "1", order_id="77", pnl="0", commission="0")
        book.set_position("1")
        refused = _admit(conn, book, fp)
        assert refused.reason == "symbol_not_exclusive"
        assert _rows(conn) == []
    finally:
        conn.close()


def test_main_open_order_and_algo_refuse_the_symbol(tmp_path: Path) -> None:
    regular, regular_fp = _account(tmp_path, "regular.db")
    try:
        book = ExchangeBook()
        book.orders = [{"symbol": "BTCUSDT", "orderId": "9", "risk_u": "1"}]
        refused = _admit(regular, book, regular_fp)
        assert refused.reason == "symbol_not_exclusive"
        assert _rows(regular) == []
    finally:
        regular.close()

    algo, algo_fp = _account(tmp_path, "algo.db")
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "BTCUSDT", "algoId": "9", "reduceOnly": True}]
        refused = _admit(algo, book, algo_fp)
        assert refused.reason == "symbol_not_exclusive"
        assert _rows(algo) == []
    finally:
        algo.close()


def test_opening_main_algo_counts_its_risk_and_an_unpriced_one_refuses(tmp_path: Path) -> None:
    counted, counted_fp = _account(tmp_path, "counted.db")
    try:
        book = ExchangeBook()
        book.algos = [
            {
                "symbol": "ETHUSDT",
                "algoId": "3",
                "reduceOnly": False,
                "closePosition": False,
                "risk_u": "9",
            }
        ]
        refused = _admit(
            counted, book, counted_fp, proposal=_proposal(risk="1", cap="10"), settings=_account_cap()
        )
        assert refused.reason == "account_cap"
        assert _rows(counted) == []
    finally:
        counted.close()

    protective, protective_fp = _account(tmp_path, "protective.db")
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "ETHUSDT", "algoId": "3", "reduceOnly": True, "risk_u": "9"}]
        assert _admit(
            protective,
            book,
            protective_fp,
            proposal=_proposal(risk="1", cap="10"),
            settings=_account_cap(),
        ).ok
    finally:
        protective.close()

    missing, missing_fp = _account(tmp_path, "unpriced-algo.db")
    try:
        book = ExchangeBook()
        book.algos = [{"symbol": "ETHUSDT", "algoId": "3", "reduceOnly": False, "closePosition": False}]
        refused = _admit(
            missing, book, missing_fp, proposal=_proposal(risk="1", cap="10"), settings=_account_cap()
        )
        assert refused.reason == "main_unpriced"
        assert _rows(missing) == []
    finally:
        missing.close()

    position, position_fp = _account(tmp_path, "unpriced-position.db")
    try:
        book = ExchangeBook()
        book.set_position("1", symbol="ETHUSDT")
        refused = _admit(
            position, book, position_fp, proposal=_proposal(risk="1", cap="10"), settings=_account_cap()
        )
        assert refused.reason == "main_unpriced"
        assert _rows(position) == []
    finally:
        position.close()


def test_client_id_does_not_own_a_regular_order_from_an_algo_attempt(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path)
    try:
        _attach_order(
            conn,
            fp,
            "algo:55",
            symbol="BTCUSDT",
            intent="intent-algo",
            client_id="same-client",
        )
        book = ExchangeBook()
        book.orders = [{"symbol": "BTCUSDT", "orderId": "9", "clientOrderId": "same-client", "risk_u": "9"}]
        refused = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-2",
            proposal=_proposal("intent-eth", risk="1", cap="10"),
            settings=_account_cap(),
        )
        assert refused.reason == "account_cap"
        assert _rows(conn) == []
    finally:
        conn.close()


_EXECUTE_SWEEP_IMPORT = """from jarvise_assist.quick_live.main_sweep import (
    QuickSweepReadError,
    quick_sweep_exempt_ids,
    quick_sweep_exemption_on,
    without_exempt_ids,
)"""
_WATCH_SWEEP_IMPORT = """from jarvise_assist.quick_live.main_sweep import (
    QuickSweepReadError,
    quick_sweep_exempt_ids,
    quick_sweep_exemption_on,
)"""


def test_main_modules_do_not_import_the_ledger() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist"
    sweep_imports = {
        "execute.py": _EXECUTE_SWEEP_IMPORT,
        "watch.py": _WATCH_SWEEP_IMPORT,
    }
    for name in ("execute.py", "watch.py", "store.py", "quick_execute.py"):
        text = (root / name).read_text(encoding="utf-8")
        if name in sweep_imports:
            expected = 2 if name == "execute.py" else 1
            assert text.count("jarvise_assist.quick_live") == expected, name
            assert sweep_imports[name] in text, name
            if name == "execute.py":
                assert "from jarvise_assist.quick_live.sampler import schedule_confirm_sample" in text
            assert "quick_live.repo" not in text, name
            assert "quick_live.ledger" not in text, name
        else:
            assert "quick_live" not in text, name
        assert "admit_quick_entry" not in text, name
        assert "ledger" not in text, name
