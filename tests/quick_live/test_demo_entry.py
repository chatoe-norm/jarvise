"""PR-T2a: demo market entry engine. Fake venue only. No real network."""

from __future__ import annotations

import ast
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.quick_live.support import READ_FP, TRADE_FP, Clock, arm, connect, write_guard_heartbeat
from tests.quick_live.test_ledger import _relax_policy

from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.client import BinanceAdapter, PaperAdapter, SignedWriteRefused
from jarvise_assist.quick_live.demo_entry import run_demo_market_entry, store_demo_preview
from jarvise_assist.quick_live.errors import TERMINAL_REJECT, UNKNOWN
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.guard import _ReaderAdapter, run_feed_lane, run_guard_pass
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.protect_manage import derive_plan, load_manage_settings
from jarvise_assist.quick_live.reader import QuickLedgerReader
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.transport import DEMO_FAPI_BASE, QuickTransport, QuickTransportError
from jarvise_assist.venue_window import set_window_state
from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_ingest.db import SCHEMA_VERSION, open_db

NOW = 1_700_000_000_000
SYMBOL = "BTCUSDT"
FILTERS = SymbolFilters(
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    min_notional=Decimal("5"),
    tick_size=Decimal("0.1"),
)


@pytest.fixture(autouse=True)
def _shared_guard_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard ProtectCtx uses host monotonic time; DemoVenue signs at 9_000_000."""
    monkeypatch.setattr("jarvise_assist.quick_live.protect_core._mono", lambda: 9_000_000)


class DemoVenue:
    """In-memory demo venue. Signed writes use the real fence. No socket."""

    venue = "demo"
    base_url = DEMO_FAPI_BASE

    def __init__(self, conn: sqlite3.Connection, fp: str) -> None:
        self.conn = conn
        self.fp = fp
        self.trade_key_fp = TRADE_FP
        self.read_key_fp = READ_FP
        self.writes: list[str] = []
        self.mark = Decimal("100")
        self.last = Decimal("100")
        self.bid = Decimal("99.99")
        self.ask = Decimal("100.01")
        self.wallet = Decimal("10000")
        self.positions: list[FuturesPosition] = []
        self.orders: list[dict[str, Any]] = []
        self.algos: list[dict[str, Any]] = []
        self.finished_algos: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []
        self.orders_by_client: dict[str, dict[str, Any]] = {}
        self.server_ms = NOW
        self.margin_outcome = "fill"
        self.leverage_outcome = "fill"
        self.entry_outcome = "fill"
        self.stop_outcome = "fill"
        self.hide_position = False
        self.entry_status = "FILLED"
        self.entry_executed: str | None = None
        self.triggers: list[str] = []
        self._trade_id = 0
        self._order_id = 0

    def mark_price(self, symbol: str) -> Decimal:
        del symbol
        return self.mark

    def last_price(self, symbol: str, timeout_s: int = 3) -> Decimal:
        del symbol, timeout_s
        return self.last

    def book(self, symbol: str) -> tuple[Decimal, Decimal]:
        del symbol
        return self.bid, self.ask

    def maint_margin_ratio(self, symbol: str) -> Decimal:
        del symbol
        return Decimal("0.004")

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        del symbol
        return FILTERS

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self.wallet, self.wallet

    def usdt_wallet(self) -> tuple[Decimal, Decimal]:
        return self.wallet, self.wallet

    def cached_unrealized_usdt(self) -> str:
        return "0"

    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[Any]:
        del timeout_s
        if self.hide_position:
            return []
        if symbol is None:
            return list(self.positions)
        wanted = symbol.upper()
        return [row for row in self.positions if row.symbol.upper() == wanted]

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del strict, timeout_s
        return _for_symbol(self.orders, symbol)

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del strict, timeout_s
        return _for_symbol(self.algos, symbol)

    def user_trades(
        self,
        *,
        symbol: str,
        from_id: int | None = None,
        limit: int | None = None,
        timeout_s: int = 3,
    ) -> list[dict[str, Any]]:
        del timeout_s
        rows = [dict(row) for row in self.trades if str(row.get("symbol") or "").upper() == symbol.upper()]
        if from_id is not None:
            rows = [row for row in rows if int(row["id"]) >= from_id]
        rows.sort(key=lambda row: int(row["id"]))
        if limit is not None:
            return rows[:limit]
        return rows

    def query_order(
        self,
        *,
        symbol: str,
        orig_client_order_id: str | None = None,
        order_id: str | int | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        del symbol, timeout_s
        if orig_client_order_id is not None:
            found = self.orders_by_client.get(orig_client_order_id)
            return None if found is None else dict(found)
        if order_id is None:
            return None
        for row in self.orders_by_client.values():
            if str(row.get("orderId")) == str(order_id):
                return dict(row)
        for row in self.trades:
            if str(row.get("orderId")) == str(order_id):
                return {
                    "status": "FILLED",
                    "symbol": row.get("symbol"),
                    "orderId": str(order_id),
                    "executedQty": str(abs(Decimal(str(row.get("qty") or "0")))),
                }
        return None

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        del timeout_s
        for row in [*self.algos, *self.finished_algos]:
            if client_algo_id is not None and str(row.get("clientAlgoId")) == client_algo_id:
                return dict(row)
            if algo_id is not None and str(row.get("algoId")) == str(algo_id):
                return dict(row)
        del symbol
        return None

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        del symbol
        return []

    def server_time_ms(self) -> int:
        return self.server_ms

    def position_risk_u(self, symbol: str) -> str | None:
        del symbol
        return None

    def set_isolated(self, symbol: str, *, dispatch: Any = None) -> Any:
        return self._dispatch("set_isolated", dispatch, self.margin_outcome, symbol=symbol)

    def set_leverage(self, symbol: str, leverage: int, *, dispatch: Any = None) -> Any:
        return self._dispatch(
            "set_leverage", dispatch, self.leverage_outcome, symbol=symbol, leverage=leverage
        )

    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        reduce_only: bool = False,
        client_id: str,
        dispatch: Any = None,
    ) -> dict[str, Any]:
        body = self._dispatch(
            "market_order",
            dispatch,
            self.entry_outcome,
            symbol=symbol,
            side=side,
            qty=qty,
            reduce_only=reduce_only,
            client_id=client_id,
        )
        if self.entry_outcome == "fill":
            filled_qty = qty if self.entry_executed is None else Decimal(self.entry_executed)
            if filled_qty > 0:
                self._fill_entry(symbol, side, filled_qty, client_id)
            status = self.entry_status
            executed = format(filled_qty, "f")
            self.orders_by_client[client_id] = {
                "status": status,
                "symbol": symbol,
                "clientOrderId": client_id,
                "orderId": str(self._order_id),
                "executedQty": executed,
            }
            return {
                "status": status,
                "symbol": symbol,
                "clientOrderId": client_id,
                "executedQty": executed,
                "orderId": str(self._order_id),
            }
        return body if isinstance(body, dict) else {"status": "NEW"}

    def place_algo_stop(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        trigger: Decimal,
        order_type: str,
        client_id: str,
        dispatch: Any = None,
    ) -> dict[str, Any]:
        self._dispatch(
            "place_algo_stop",
            dispatch,
            self.stop_outcome,
            symbol=symbol,
            side=side,
            qty=qty,
            trigger=trigger,
            order_type=order_type,
            client_id=client_id,
        )
        if self.stop_outcome != "fill":
            raise QuickTransportError(TERMINAL_REJECT, sent=True, category=TERMINAL_REJECT)
        self._order_id += 1
        row = {
            "symbol": symbol,
            "algoId": str(self._order_id),
            "clientAlgoId": client_id,
            "orderType": "STOP_MARKET",
            "side": side,
            "quantity": str(qty),
            "triggerPrice": str(trigger),
            "reduceOnly": True,
            "closePosition": False,
            "algoStatus": "NEW",
            "workingType": "MARK_PRICE",
        }
        self.algos.append(row)
        self.triggers.append(str(trigger))
        return row

    def _dispatch(self, name: str, dispatch: Any, outcome: str, **_kw: Any) -> dict[str, Any]:
        from jarvise_assist.quick_live.repo import run_fenced_dispatch

        if dispatch is None:
            raise AssertionError("unfenced write")

        def sender(_signed: bytes) -> OutcomeView:
            self.writes.append(name)
            if outcome == "reject":
                return OutcomeView(status="REJECTED", code=-2019, http_status=400)
            if outcome == "unknown":
                return OutcomeView(transport="timeout")
            if name == "market_order":
                return OutcomeView(status="FILLED", http_status=200)
            if name == "place_algo_stop":
                return OutcomeView(status="NEW", http_status=200)
            return OutcomeView(status="FILLED", http_status=200)

        result = run_fenced_dispatch(
            self.conn,
            dispatch.spec,
            build=lambda: name.encode("ascii"),
            signer=lambda raw: raw,
            sender=sender,
            signed_ts_ms=self.server_ms,
            recv_window_ms=5000,
            wall_ms=lambda: self.server_ms,
            mono_ms=lambda: 9_000_000,
            with_planned=bool(getattr(dispatch, "with_planned", False)),
        )
        if outcome == "unknown":
            raise QuickTransportError(UNKNOWN, sent=True, category=UNKNOWN)
        if outcome == "reject" or not result.sent:
            raise QuickTransportError(TERMINAL_REJECT, sent=bool(result.sent), category=TERMINAL_REJECT)
        return {"ok": True}

    def _fill_entry(self, symbol: str, side: str, qty: Decimal, client_id: str) -> None:
        signed = qty if side == "BUY" else -qty
        self.positions = [
            FuturesPosition(
                symbol=symbol,
                position_side="BOTH",
                position_amt=signed,
                entry_price=self.mark,
                mark_price=self.mark,
                update_time_ms=self.server_ms,
            )
        ]
        self._order_id += 1
        order = {
            "status": "FILLED",
            "symbol": symbol,
            "clientOrderId": client_id,
            "orderId": str(self._order_id),
            "executedQty": str(qty),
        }
        self.orders_by_client[client_id] = order
        self._trade_id += 1
        self.trades.append(
            {
                "id": self._trade_id,
                "symbol": symbol,
                "orderId": str(self._order_id),
                "clientOrderId": client_id,
                "qty": str(signed),
                "price": str(self.mark),
                "realizedPnl": "0",
                "commission": "0",
                "commissionAsset": "USDT",
                "time": self.server_ms,
                "side": side,
            }
        )

    def close_flat(self, symbol: str) -> None:
        qty = Decimal("0")
        if self.positions:
            qty = abs(Decimal(str(self.positions[0].position_amt)))
        self.positions = []
        self._order_id += 1
        child = str(8000 + self._order_id)
        if self.algos:
            done = dict(self.algos[-1])
            done["algoStatus"] = "FILLED"
            done["actualOrderId"] = child
            self.finished_algos.append(done)
        self.algos = []
        self._trade_id += 1
        self.trades.append(
            {
                "id": self._trade_id,
                "symbol": symbol,
                "orderId": child,
                "qty": format(-qty, "f"),
                "price": str(self.mark),
                "realizedPnl": "0",
                "commission": "0",
                "commissionAsset": "USDT",
                "time": self.server_ms + 1,
                "side": "SELL",
            }
        )


def _for_symbol(rows: list[dict[str, Any]], symbol: str | None) -> list[dict[str, Any]]:
    if symbol is None:
        return [dict(row) for row in rows]
    wanted = symbol.upper()
    return [dict(row) for row in rows if str(row.get("symbol") or "").upper() == wanted]


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    monkeypatch.setattr(
        "jarvise_assist.quick_live.demo_entry.kill_switch_state",
        lambda strict=True: {"known": True, "engaged": False, "reason": None, "error": None},
    )
    monkeypatch.setattr(
        "jarvise_assist.quick_live.demo_entry.effective_window_state",
        lambda: "blocked",
    )
    monkeypatch.setattr(
        "jarvise_assist.quick_live.protect_gate.assist_mode_from_env",
        lambda: "testnet",
    )
    monkeypatch.setattr(
        "jarvise_assist.quick_live.protect_gate.quick_mode_from_environment",
        lambda: "testnet",
    )


def _ready(tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str, DemoVenue]:
    _env(monkeypatch)
    conn = connect(tmp_path, name)
    fp = arm(conn, venue="demo").account_fp
    assert isinstance(fp, str)
    _relax_policy(conn)
    set_inert_override(conn, "quick_bot_enabled", "on", NOW, source="test")
    write_guard_heartbeat(conn, NOW)
    set_window_state(
        conn,
        state="blocked",
        confirm="venue-window:blocked",
        reason="demo entry test",
        now_ms=NOW,
        set_by="test",
    )
    venue = DemoVenue(conn, fp)
    return conn, fp, venue


def _preview(fp: str, *, side: str = "long", mark: str = "100", stop: str = "95") -> dict[str, Any]:
    return {
        "owner": "demo-owner",
        "card_id": "card-1",
        "card_revision": 1,
        "origin": "quick",
        "mode": "testnet",
        "venue": "demo",
        "account_fp": fp,
        "credential_era": 0,
        "cfg_version": 1,
        "symbol": SYMBOL,
        "side": side,
        "entry_type": "market",
        "mainnet_mark": mark,
        "entry": mark,
        "stop": stop,
        "target": "110" if side == "long" else "90",
        "leverage": 5,
        "fee_bps": "6",
    }


def _run(conn: Any, venue: DemoVenue, preview_id: str = "qp_demolong0001") -> dict[str, Any]:
    return run_demo_market_entry(
        conn,
        preview_id,
        confirmation_id="c1",
        reader=venue,
        writer=venue,
        now_ms=NOW,
        clock_ms=lambda: NOW,
        mono_ms=lambda: 9_000_000,
    )


def test_happy_path_long_and_short(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for side, stop, preview_id in (
        ("long", "95", "qp_demolong0001"),
        ("short", "105", "qp_demoshort001"),
    ):
        conn, fp, venue = _ready(tmp_path, f"happy-{side}.db", monkeypatch)
        try:
            store_demo_preview(
                conn,
                preview_id=preview_id,
                preview=_preview(fp, side=side, stop=stop),
                confirmation_id="c1",
                now_ms=NOW,
            )
            result = _run(conn, venue, preview_id)
            assert result["ok"] is True, result
            assert venue.writes[:4] == ["set_isolated", "set_leverage", "market_order", "place_algo_stop"]
            assert venue.writes.count("market_order") == 1
            lease = conn.execute(
                "SELECT holder_id FROM assist_quick_lease WHERE venue='demo' AND symbol=?",
                (SYMBOL,),
            ).fetchone()
            assert lease is not None
            assert str(lease["holder_id"]).startswith("guard:")
            planned = conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_attempt WHERE intent_id=? AND state='PLANNED'",
                (preview_id,),
            ).fetchone()
            assert int(planned["n"]) == 3
        finally:
            conn.close()


@pytest.mark.parametrize(
    "setup,reason",
    [
        ("assist", "assist_mode"),
        ("quick", "quick_mode"),
        ("guard_env", "guard"),
        ("heartbeat", "guard"),
        ("window", "venue_window"),
        ("host", "demo_host"),
        ("fingerprint", "fingerprint"),
        ("unconfirmed", "not_armed"),
        ("bot", "quick_bot_disabled"),
        ("kill", "kill_switch"),
        ("universe", "universe"),
    ],
)
def test_each_gate_refuses_with_zero_signed_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: str, reason: str
) -> None:
    conn, fp, venue = _ready(tmp_path, f"gate-{setup}.db", monkeypatch)
    try:
        preview = _preview(fp)
        if setup == "assist":
            monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "off")
        elif setup == "quick":
            monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
        elif setup == "guard_env":
            monkeypatch.setenv("JARVISE_QUICK_GUARD", "alert")
        elif setup == "heartbeat":
            conn.execute("UPDATE assist_quick_heartbeat SET last_ok_ms=1 WHERE worker='guard'")
            conn.commit()
        elif setup == "window":
            monkeypatch.setattr(
                "jarvise_assist.quick_live.demo_entry.effective_window_state",
                lambda: "closed",
            )
        elif setup == "host":
            venue.base_url = "https://fapi.binance.com"
        elif setup == "fingerprint":
            venue.trade_key_fp = "0" * 32
        elif setup == "unconfirmed":
            conn.execute("UPDATE assist_quick_account SET confirmed_by_owner=0 WHERE venue='demo'")
            conn.commit()
        elif setup == "bot":
            set_inert_override(conn, "quick_bot_enabled", "off", NOW, source="test")
        elif setup == "kill":
            monkeypatch.setattr(
                "jarvise_assist.quick_live.demo_entry.kill_switch_state",
                lambda strict=True: {"known": True, "engaged": True, "reason": None, "error": None},
            )
        elif setup == "universe":
            preview["symbol"] = "ZZZUSDT"
        store_demo_preview(
            conn, preview_id="qp_gate00000001", preview=preview, confirmation_id="c1", now_ms=NOW
        )
        result = _run(conn, venue, "qp_gate00000001")
        assert result["ok"] is False
        assert result["reason"] == reason
        assert venue.writes == []
    finally:
        conn.close()


def test_week_loss_pause_refuses_with_zero_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "gate-week.db", monkeypatch)
    try:
        monkeypatch.setattr(
            "jarvise_assist.quick_live.demo_entry.main_week_loss_pause_until",
            lambda *_a, **_k: NOW + 60_000,
        )
        store_demo_preview(
            conn,
            preview_id="qp_gateweek0001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_gateweek0001")
        assert result["reason"] == "week_loss_pause"
        assert venue.writes == []
    finally:
        conn.close()


def test_kill_switch_between_admit_and_entry_sends_no_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp, venue = _ready(tmp_path, "kill-mid.db", monkeypatch)
    state = {"engaged": False}

    def kill(strict: bool = True) -> dict[str, Any]:
        del strict
        return {"known": True, "engaged": state["engaged"], "reason": None, "error": None}

    monkeypatch.setattr("jarvise_assist.quick_live.demo_entry.kill_switch_state", kill)
    original = venue.set_leverage

    def leverage_then_kill(symbol: str, leverage: int, *, dispatch: Any = None) -> Any:
        body = original(symbol, leverage, dispatch=dispatch)
        state["engaged"] = True
        return body

    venue.set_leverage = leverage_then_kill  # type: ignore[method-assign]
    try:
        store_demo_preview(
            conn,
            preview_id="qp_killmid00001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_killmid00001")
        assert result["ok"] is False
        assert result["reason"] == "kill_switch"
        assert "market_order" not in venue.writes
    finally:
        conn.close()


def test_margin_failure_releases_slot_and_sends_no_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp, venue = _ready(tmp_path, "margin-fail.db", monkeypatch)
    venue.margin_outcome = "reject"
    try:
        store_demo_preview(
            conn,
            preview_id="qp_mfail0000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_mfail0000001")
        assert result["ok"] is False
        assert "market_order" not in venue.writes
        store_demo_preview(
            conn,
            preview_id="qp_mnext0000001",
            preview=_preview(fp),
            confirmation_id="c2",
            now_ms=NOW,
        )
        venue.margin_outcome = "fill"
        nxt = run_demo_market_entry(
            conn,
            "qp_mnext0000001",
            confirmation_id="c2",
            reader=venue,
            writer=venue,
            now_ms=NOW,
            clock_ms=lambda: NOW,
            mono_ms=lambda: 9_000_000,
        )
        assert nxt["ok"] is True, nxt
    finally:
        conn.close()


def test_entry_reject_releases_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "entry-reject.db", monkeypatch)
    venue.entry_outcome = "reject"
    try:
        store_demo_preview(
            conn,
            preview_id="qp_entryrej0001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_entryrej0001")
        assert result["reason"] == "entry_rejected"
        assert venue.positions == []
    finally:
        conn.close()


def test_entry_unknown_is_not_resent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "entry-unknown.db", monkeypatch)
    venue.entry_outcome = "unknown"
    try:
        store_demo_preview(
            conn,
            preview_id="qp_entryunk0001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        first = _run(conn, venue, "qp_entryunk0001")
        assert first["reason"] == "unknown"
        second = _run(conn, venue, "qp_entryunk0001")
        assert second["reason"] == "already_sent"
        assert venue.writes.count("market_order") == 1
    finally:
        conn.close()


def test_stop_failure_keeps_slot_and_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "stop-fail.db", monkeypatch)
    venue.stop_outcome = "reject"
    try:
        store_demo_preview(
            conn,
            preview_id="qp_stopfail0001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_stopfail0001")
        assert result["reason"] == "stop_failed"
        assert venue.positions
        lease = conn.execute(
            "SELECT holder_id FROM assist_quick_lease WHERE venue='demo' AND symbol=?",
            (SYMBOL,),
        ).fetchone()
        assert lease is not None
    finally:
        conn.close()


def test_same_confirmation_sends_at_most_one_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "once.db", monkeypatch)
    try:
        store_demo_preview(
            conn,
            preview_id="qp_once00000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        first = _run(conn, venue, "qp_once00000001")
        assert first["ok"] is True, first
        second = _run(conn, venue, "qp_once00000001")
        assert second["reason"] == "already_sent"
        assert venue.writes.count("market_order") == 1
    finally:
        conn.close()


def test_demo_mark_keeps_percentage_distance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "remap.db", monkeypatch)
    venue.mark = Decimal("110")
    venue.last = Decimal("110")
    venue.bid = Decimal("109.99")
    venue.ask = Decimal("110.01")
    try:
        store_demo_preview(
            conn,
            preview_id="qp_remap0000001",
            preview=_preview(fp, mark="100", stop="95"),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_remap0000001")
        assert result["ok"] is True, result
        assert Decimal(result["stop"]) == Decimal("104.5")
        assert Decimal(result["target"]) == Decimal("121")
    finally:
        conn.close()


def test_live_venue_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "live.db", monkeypatch)
    try:
        preview = _preview(fp)
        preview["venue"] = "live"
        store_demo_preview(
            conn,
            preview_id="qp_live00000001",
            preview=preview,
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_live00000001")
        assert result["reason"] == "live_refused"
        assert venue.writes == []
    finally:
        conn.close()


class _VenueView:
    """Fresh object per factory call so a pool thread can own its reader."""

    def __init__(self, inner: DemoVenue) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _settle_pass(conn: Any, venue: DemoVenue, db: Path, now_ms: int) -> None:
    from jarvise_assist.quick_live.protect_pool import ProtectHooks

    def factory(*_a: Any) -> tuple[_VenueView, None]:
        return _VenueView(venue), None

    hooks = ProtectHooks(
        db_path=str(db),
        reader_factory=factory,
        writer_factory=lambda *_a: (venue, None),
        guard_mode="on",
        runner=lambda fn: fn(),
    )
    write_guard_heartbeat(conn, now_ms)
    run_feed_lane(conn, now_ms=now_ms, factory=factory, guard_mode="on")
    run_guard_pass(conn, now_ms=now_ms, guard_mode="on", factory=factory, protect=hooks)


def test_demo_settle_proof_via_feed_and_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "settle.db", monkeypatch)
    db = tmp_path / "settle.db"
    try:
        set_inert_override(conn, "quick_max_concurrent", "1", NOW, source="test")
        store_demo_preview(
            conn,
            preview_id="qp_settle000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        opened = _run(conn, venue, "qp_settle000001")
        assert opened["ok"] is True, opened
        venue.close_flat(SYMBOL)
        later = NOW + 1_000
        venue.server_ms = later
        _settle_pass(conn, venue, db, later)
        _settle_pass(conn, venue, db, later + 1_000)
        done = later + 302_000
        venue.server_ms = done
        _settle_pass(conn, venue, db, done)
        _settle_pass(conn, venue, db, done + 1_000)
        ops = [
            str(row["detail_json"])
            for row in conn.execute("SELECT detail_json FROM assist_quick_event WHERE kind='generation_flat'")
        ]
        assert any("losses_complete" in item for item in ops), ops
    finally:
        conn.close()


def test_next_demo_entry_after_settle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "slot.db", monkeypatch)
    db = tmp_path / "slot.db"
    try:
        set_inert_override(conn, "quick_max_concurrent", "1", NOW, source="test")
        store_demo_preview(
            conn,
            preview_id="qp_slota0000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        first = _run(conn, venue, "qp_slota0000001")
        assert first["ok"] is True, first
        venue.close_flat(SYMBOL)
        later = NOW + 1_000
        venue.server_ms = later
        _settle_pass(conn, venue, db, later)
        _settle_pass(conn, venue, db, later + 1_000)
        later = later + 302_000
        venue.server_ms = later
        _settle_pass(conn, venue, db, later)
        _settle_pass(conn, venue, db, later + 1_000)
        store_demo_preview(
            conn,
            preview_id="qp_slotb0000001",
            preview=_preview(fp),
            confirmation_id="c2",
            now_ms=later,
        )
        second = run_demo_market_entry(
            conn,
            "qp_slotb0000001",
            confirmation_id="c2",
            reader=venue,
            writer=venue,
            now_ms=later,
            clock_ms=lambda: later,
            mono_ms=lambda: 9_000_000,
        )
        assert second["ok"] is True, second
    finally:
        conn.close()


def test_migration_58_rebuilds_existing_attempt_check(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    conn = open_db(path)
    conn.close()
    raw = sqlite3.connect(path)
    try:
        sql = raw.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='assist_quick_attempt'"
        ).fetchone()[0]
        assert "'margin'" in sql and "'leverage'" in sql
        raw.execute("PRAGMA user_version = 57")
        raw.commit()
    finally:
        raw.close()
    again = open_db(path)
    try:
        assert again.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        again.execute(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
                client_order_id, state, planned_used, created_at_ms, updated_at_ms
            ) VALUES ('a-margin', 'qp_x', 'demo', 'fp', 'BTCUSDT', 'margin', 0, 0, 'cid-m', 'RECORDED', 0, 1, 1)
            """
        )
        again.commit()
    finally:
        again.close()


def test_pins_demo_entry_unreachable_and_paper_refuses_writes() -> None:
    root = Path(__file__).resolve().parents[2]
    for rel in (
        "src/jarvise_assist/listen.py",
        "src/jarvise_assist/quick_live/entry.py",
        "src/jarvise/jobs.py",
    ):
        text = (root / rel).read_text()
        assert "demo_entry" not in text
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "demo_entry" in node.module:
                raise AssertionError(rel)
            if isinstance(node, ast.Import):
                assert all("demo_entry" not in alias.name for alias in node.names)

    class _Reads:
        def position_risk(self, *, symbol: str) -> list[Any]:
            del symbol
            return []

    paper = PaperAdapter(_Reads())  # type: ignore[arg-type]
    with pytest.raises(SignedWriteRefused):
        paper.market_order(symbol=SYMBOL, side="BUY", qty=Decimal("1"), client_id="jv-x")
    with pytest.raises(SignedWriteRefused):
        paper.set_isolated(SYMBOL)
    with pytest.raises(SignedWriteRefused):
        paper.set_leverage(SYMBOL, 5)


def test_venue_stop_uses_demo_levels_for_long_and_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for side, stop, preview_id, expected in (
        ("long", "95", "qp_lvl_long0001", Decimal("104.5")),
        ("short", "105", "qp_lvl_short001", Decimal("115.5")),
    ):
        conn, fp, venue = _ready(tmp_path, f"lvl-{side}.db", monkeypatch)
        venue.mark = Decimal("110")
        venue.last = Decimal("110")
        venue.bid = Decimal("109.99")
        venue.ask = Decimal("110.01")
        try:
            store_demo_preview(
                conn,
                preview_id=preview_id,
                preview=_preview(fp, side=side, mark="100", stop=stop),
                confirmation_id="c1",
                now_ms=NOW,
            )
            result = _run(conn, venue, preview_id)
            assert result["ok"] is True, result
            assert venue.triggers
            assert Decimal(venue.triggers[-1]) == expected
            card = conn.execute(
                "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='paper_preview'",
                (preview_id,),
            ).fetchone()
            assert card is not None and f'"stop":"{stop}"' in str(card["detail_json"]).replace(" ", "")
        finally:
            conn.close()


def test_demo_mark_below_card_stop_does_not_close_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp, venue = _ready(tmp_path, "below.db", monkeypatch)
    venue.mark = Decimal("94")
    venue.last = Decimal("94")
    venue.bid = Decimal("93.99")
    venue.ask = Decimal("94.01")
    try:
        store_demo_preview(
            conn,
            preview_id="qp_below0000001",
            preview=_preview(fp, mark="100", stop="95"),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_below0000001")
        assert result["ok"] is True, result
        assert venue.positions
        assert Decimal(venue.triggers[-1]) < Decimal("94")
        assert "market_order" in venue.writes
        assert venue.writes.count("market_order") == 1
    finally:
        conn.close()


def test_position_lag_and_expired_partial_get_a_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "lag.db", monkeypatch)
    venue.hide_position = True
    try:
        store_demo_preview(
            conn,
            preview_id="qp_lag000000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        lagged = _run(conn, venue, "qp_lag000000001")
        assert lagged.get("reason") != "entry_rejected"
        state = conn.execute(
            "SELECT state FROM assist_quick_intent WHERE intent_id=?", ("qp_lag000000001",)
        ).fetchone()
        assert state is not None and str(state["state"]) != "CLEANED"
        venue.hide_position = False
        _settle_pass(conn, venue, tmp_path / "lag.db", NOW + 1_000)
        assert venue.algos
    finally:
        conn.close()

    conn, fp, venue = _ready(tmp_path, "partial.db", monkeypatch)
    venue.entry_status = "EXPIRED"
    venue.entry_executed = "0.010"
    try:
        store_demo_preview(
            conn,
            preview_id="qp_part00000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        partial = _run(conn, venue, "qp_part00000001")
        assert partial.get("reason") != "entry_rejected"
        _settle_pass(conn, venue, tmp_path / "partial.db", NOW + 1_000)
        assert venue.algos
        assert Decimal(str(venue.algos[-1]["quantity"])) == Decimal("0.010")
    finally:
        conn.close()


def test_rejected_entry_frees_slot_after_settle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "rejslot.db", monkeypatch)
    venue.entry_outcome = "reject"
    try:
        set_inert_override(conn, "quick_max_concurrent", "1", NOW, source="test")
        store_demo_preview(
            conn,
            preview_id="qp_rejslot00001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        rejected = _run(conn, venue, "qp_rejslot00001")
        assert rejected["reason"] == "entry_rejected"
        planned = conn.execute(
            "SELECT state FROM assist_quick_attempt WHERE intent_id=? AND planned_slot IS NOT NULL",
            ("qp_rejslot00001",),
        ).fetchall()
        assert planned and all(str(row["state"]) == "ABORTED" for row in planned)
        later = NOW + 1_000
        venue.server_ms = later
        _settle_pass(conn, venue, tmp_path / "rejslot.db", later)
        later = later + 301_000
        venue.server_ms = later
        venue.entry_outcome = "fill"
        _settle_pass(conn, venue, tmp_path / "rejslot.db", later)
        _settle_pass(conn, venue, tmp_path / "rejslot.db", later + 1_000)
        store_demo_preview(
            conn,
            preview_id="qp_rejnext00001",
            preview=_preview(fp),
            confirmation_id="c2",
            now_ms=later,
        )
        same = run_demo_market_entry(
            conn,
            "qp_rejnext00001",
            confirmation_id="c2",
            reader=venue,
            writer=venue,
            now_ms=later,
            clock_ms=lambda: later,
            mono_ms=lambda: 9_000_000,
        )
        assert same["ok"] is True, same
    finally:
        conn.close()

    conn, fp, venue = _ready(tmp_path, "rejeth.db", monkeypatch)
    venue.entry_outcome = "reject"
    try:
        set_inert_override(conn, "quick_max_concurrent", "1", NOW, source="test")
        store_demo_preview(
            conn,
            preview_id="qp_rejsloteth01",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        assert _run(conn, venue, "qp_rejsloteth01")["reason"] == "entry_rejected"
        later = NOW + 1_000
        venue.server_ms = later
        _settle_pass(conn, venue, tmp_path / "rejeth.db", later)
        later = later + 301_000
        venue.server_ms = later
        venue.entry_outcome = "fill"
        _settle_pass(conn, venue, tmp_path / "rejeth.db", later)
        _settle_pass(conn, venue, tmp_path / "rejeth.db", later + 1_000)
        other = dict(_preview(fp))
        other["symbol"] = "ETHUSDT"
        store_demo_preview(
            conn,
            preview_id="qp_rejeth000001",
            preview=other,
            confirmation_id="c3",
            now_ms=later,
        )
        other_entry = run_demo_market_entry(
            conn,
            "qp_rejeth000001",
            confirmation_id="c3",
            reader=venue,
            writer=venue,
            now_ms=later,
            clock_ms=lambda: later,
            mono_ms=lambda: 9_000_000,
        )
        assert other_entry["ok"] is True, other_entry
    finally:
        conn.close()


def test_unknown_then_filled_places_demo_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "unkfill.db", monkeypatch)
    venue.mark = Decimal("110")
    venue.last = Decimal("110")
    venue.bid = Decimal("109.99")
    venue.ask = Decimal("110.01")
    venue.entry_outcome = "unknown"
    try:
        store_demo_preview(
            conn,
            preview_id="qp_unkfill00001",
            preview=_preview(fp, mark="100", stop="95"),
            confirmation_id="c1",
            now_ms=NOW,
        )
        first = _run(conn, venue, "qp_unkfill00001")
        assert first["reason"] == "unknown"
        levels = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='demo_levels'",
            ("qp_unkfill00001",),
        ).fetchone()
        assert levels is not None and "104.5" in str(levels["detail_json"])
        venue.entry_outcome = "fill"
        venue._fill_entry(SYMBOL, "BUY", Decimal("0.010"), "jv-unkfill00001-e0")
        _settle_pass(conn, venue, tmp_path / "unkfill.db", NOW + 1_000)
        assert venue.triggers
        assert Decimal(venue.triggers[-1]) == Decimal("104.5")
    finally:
        conn.close()


def test_unpriced_demo_fill_uses_demo_entry_not_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "unpriced.db", monkeypatch)
    venue.mark = Decimal("110")
    venue.last = Decimal("110")
    venue.bid = Decimal("109.99")
    venue.ask = Decimal("110.01")
    try:
        store_demo_preview(
            conn,
            preview_id="qp_unpriced0001",
            preview=_preview(fp, mark="100", stop="95"),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = _run(conn, venue, "qp_unpriced0001")
        assert result["ok"] is True, result
        fill = conn.execute(
            """
            SELECT venue, account_fp, symbol, order_id, intent_id, attempt_id, leg
            FROM assist_quick_fill WHERE intent_id=? AND leg IN ('entry', 'limit')
            """,
            ("qp_unpriced0001",),
        ).fetchone()
        assert fill is not None
        conn.execute(
            """
            INSERT INTO assist_quick_fill (
                venue, account_fp, symbol, trade_id, order_id, qty_signed, price,
                realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
                intent_id, attempt_id, leg, first_seen_at_ms
            ) VALUES (?,?,?,?,?,?,NULL,NULL,NULL,NULL,NULL,?,?,?,?,?)
            """,
            (
                str(fill["venue"]),
                str(fill["account_fp"]),
                str(fill["symbol"]),
                9_001,
                str(fill["order_id"]),
                "0.001",
                NOW,
                str(fill["intent_id"]),
                str(fill["attempt_id"]),
                str(fill["leg"]),
                NOW,
            ),
        )
        conn.commit()
        plan = derive_plan(
            conn,
            "demo",
            fp,
            SYMBOL,
            "qp_unpriced0001",
            load_manage_settings(conn),
        )
        assert plan is not None
        assert plan.base == Decimal("110")
        assert plan.base != Decimal("100")
    finally:
        conn.close()


def test_expired_preview_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "expired.db", monkeypatch)
    try:
        store_demo_preview(
            conn,
            preview_id="qp_expired00001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = run_demo_market_entry(
            conn,
            "qp_expired00001",
            confirmation_id="c1",
            reader=venue,
            writer=venue,
            now_ms=NOW + 600_001,
            clock_ms=lambda: NOW + 600_001,
            mono_ms=lambda: 9_000_000,
        )
        assert result["reason"] == "preview_expired"
        assert venue.writes == []
    finally:
        conn.close()


def test_restore_failure_uses_injected_alerter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, venue = _ready(tmp_path, "alert.db", monkeypatch)
    venue.stop_outcome = "reject"
    sent: list[str] = []

    def send(text: str, **_kw: Any) -> int:
        sent.append(text)
        return 1

    try:
        store_demo_preview(
            conn,
            preview_id="qp_alert0000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = run_demo_market_entry(
            conn,
            "qp_alert0000001",
            confirmation_id="c1",
            reader=venue,
            writer=venue,
            now_ms=NOW,
            clock_ms=lambda: NOW,
            mono_ms=lambda: 9_000_000,
            alerter=Alerter(send),
        )
        assert result["reason"] == "stop_failed"
        assert sent
    finally:
        conn.close()


class _MockDemo:
    def __init__(self, mark: str = "100") -> None:
        self.mark = mark
        self.now = NOW
        self.position = "0"
        self.orders: dict[str, dict[str, Any]] = {}
        self.algos: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.triggers: list[str] = []
        self.margin_mode = "ok"
        self.next_id = 1

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = dict(request.url.params)
        if path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": self.now})
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(
                200,
                json={
                    "rateLimits": [
                        {
                            "rateLimitType": "REQUEST_WEIGHT",
                            "interval": "MINUTE",
                            "intervalNum": 1,
                            "limit": 2400,
                        },
                        {"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": 10, "limit": 300},
                    ],
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "contractType": "PERPETUAL",
                            "status": "TRADING",
                            "quoteAsset": "USDT",
                            "filters": [
                                {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                                {"filterType": "MIN_NOTIONAL", "notional": "5"},
                            ],
                        }
                    ],
                },
            )
        if path == "/fapi/v1/premiumIndex":
            return httpx.Response(200, json={"symbol": "BTCUSDT", "markPrice": self.mark})
        if path == "/fapi/v1/ticker/price":
            return httpx.Response(200, json={"symbol": "BTCUSDT", "price": self.mark})
        if path == "/fapi/v1/ticker/bookTicker":
            mark = Decimal(self.mark)
            return httpx.Response(
                200,
                json={
                    "symbol": "BTCUSDT",
                    "bidPrice": format(mark - Decimal("0.01"), "f"),
                    "askPrice": format(mark + Decimal("0.01"), "f"),
                },
            )
        if path == "/fapi/v3/balance":
            return httpx.Response(
                200, json=[{"asset": "USDT", "balance": "10000", "availableBalance": "10000"}]
            )
        if path == "/fapi/v1/leverageBracket":
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "BTCUSDT",
                        "brackets": [
                            {"maintMarginRatio": "0.004", "notionalFloor": "0", "notionalCap": "1000000"}
                        ],
                    }
                ],
            )
        if path == "/fapi/v3/positionRisk":
            if Decimal(self.position) == 0:
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "BTCUSDT",
                        "positionAmt": self.position,
                        "entryPrice": self.mark,
                        "markPrice": self.mark,
                        "positionSide": "BOTH",
                        "unRealizedProfit": "0",
                        "updateTime": NOW,
                    }
                ],
            )
        if path == "/fapi/v1/openOrders":
            return httpx.Response(200, json=[])
        if path == "/fapi/v1/openAlgoOrders":
            return httpx.Response(200, json=list(self.algos.values()))
        if path == "/fapi/v1/userTrades":
            return httpx.Response(200, json=self.trades)
        if path == "/fapi/v1/income":
            return httpx.Response(200, json=[])
        if path == "/fapi/v1/order" and request.method == "GET":
            found = self.orders.get(query.get("origClientOrderId", ""))
            if found is None:
                return httpx.Response(400, json={"code": -2013, "msg": "missing"})
            return httpx.Response(200, json=found)
        if path == "/fapi/v1/algoOrder" and request.method == "GET":
            found = self.algos.get(query.get("clientAlgoId", ""))
            if found is None:
                return httpx.Response(400, json={"code": -2013, "msg": "missing"})
            return httpx.Response(200, json=found)
        if path == "/fapi/v1/marginType":
            if self.margin_mode == "4046":
                return httpx.Response(400, json={"code": -4046, "msg": "No need to change margin type."})
            if self.margin_mode == "timeout":
                raise httpx.TimeoutException("margin")
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if path == "/fapi/v1/leverage":
            return httpx.Response(200, json={"leverage": 5, "symbol": "BTCUSDT"})
        if path == "/fapi/v1/order" and request.method == "POST":
            qty = query.get("quantity", "0")
            cid = query.get("newClientOrderId", "")
            self.next_id += 1
            side = query.get("side", "BUY")
            signed = qty if side == "BUY" else f"-{qty}"
            self.position = signed
            order = {
                "symbol": "BTCUSDT",
                "orderId": self.next_id,
                "clientOrderId": cid,
                "status": "FILLED",
                "executedQty": qty,
                "side": side,
            }
            self.orders[cid] = order
            self.trades.append(
                {
                    "id": self.next_id,
                    "symbol": "BTCUSDT",
                    "orderId": self.next_id,
                    "side": side,
                    "qty": qty,
                    "price": self.mark,
                    "realizedPnl": "0",
                    "commission": "0",
                    "commissionAsset": "USDT",
                    "time": NOW,
                }
            )
            return httpx.Response(200, json=order)
        if path == "/fapi/v1/algoOrder" and request.method == "POST":
            cid = query.get("clientAlgoId", "")
            trigger = query.get("triggerPrice", "")
            self.triggers.append(trigger)
            self.next_id += 1
            algo = {
                "symbol": "BTCUSDT",
                "algoId": self.next_id,
                "clientAlgoId": cid,
                "algoStatus": "NEW",
                "orderType": "STOP_MARKET",
                "side": query.get("side", "SELL"),
                "quantity": query.get("quantity", "0"),
                "triggerPrice": trigger,
                "reduceOnly": True,
                "closePosition": False,
                "workingType": "MARK_PRICE",
            }
            self.algos[cid] = algo
            return httpx.Response(200, json=algo)
        return httpx.Response(200, json=[])


def _real_clients(
    conn: Any, fp: str, mock: _MockDemo, monkeypatch: pytest.MonkeyPatch, db: Path
) -> tuple[_ReaderAdapter, BinanceAdapter]:
    monkeypatch.setenv("JARVISE_DB", str(db))
    conn.execute(
        """
        UPDATE assist_quick_account
        SET trade_key_fp=?, read_key_fp=?
        WHERE venue='demo'
        """,
        (key_fingerprint("demo", "trade-key-demo"), key_fingerprint("demo", "read-key-demo")),
    )
    conn.commit()
    clock = Clock(NOW, 9_000_000)
    read_http = httpx.Client(transport=httpx.MockTransport(mock.handler), trust_env=False)
    trade_http = httpx.Client(transport=httpx.MockTransport(mock.handler), trust_env=False)
    read_transport = QuickTransport(
        base_url=DEMO_FAPI_BASE,
        client=read_http,
        venue="demo",
        conn=conn,
        account_fp=fp,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    trade_transport = QuickTransport(
        base_url=DEMO_FAPI_BASE,
        client=trade_http,
        venue="demo",
        conn=conn,
        account_fp=fp,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    reader = _ReaderAdapter(
        QuickLedgerReader(
            read_transport, BinanceAuth(api_key="read-key-demo", hmac_secret="read-secret-demo")
        )
    )
    writer = BinanceAdapter(
        trade_transport,
        conn=conn,
        trade_auth=BinanceAuth(api_key="trade-key-demo", hmac_secret="trade-secret-demo"),
        read_auth=BinanceAuth(api_key="read-key-demo", hmac_secret="read-secret-demo"),
    )
    return reader, writer


def test_real_adapter_happy_path_and_margin_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, _venue = _ready(tmp_path, "real.db", monkeypatch)
    mock = _MockDemo(mark="110")
    reader, writer = _real_clients(conn, fp, mock, monkeypatch, tmp_path / "real.db")
    fp = str(
        conn.execute("SELECT account_fp FROM assist_quick_account WHERE venue='demo'").fetchone()[
            "account_fp"
        ]
    )
    try:
        store_demo_preview(
            conn,
            preview_id="qp_real00000001",
            preview=_preview(fp, mark="100", stop="95"),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = run_demo_market_entry(
            conn,
            "qp_real00000001",
            confirmation_id="c1",
            reader=reader,
            writer=writer,
            now_ms=NOW,
            clock_ms=lambda: NOW,
            mono_ms=lambda: 9_000_000,
        )
        assert result["ok"] is True, result
        assert mock.triggers and Decimal(mock.triggers[-1]) == Decimal("104.5")
    finally:
        conn.close()

    conn, fp, _venue = _ready(tmp_path, "m4046.db", monkeypatch)
    mock = _MockDemo()
    mock.margin_mode = "4046"
    reader, writer = _real_clients(conn, fp, mock, monkeypatch, tmp_path / "m4046.db")
    fp = str(
        conn.execute("SELECT account_fp FROM assist_quick_account WHERE venue='demo'").fetchone()[
            "account_fp"
        ]
    )
    try:
        store_demo_preview(
            conn,
            preview_id="qp_m40460000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = run_demo_market_entry(
            conn,
            "qp_m40460000001",
            confirmation_id="c1",
            reader=reader,
            writer=writer,
            now_ms=NOW,
            clock_ms=lambda: NOW,
            mono_ms=lambda: 9_000_000,
        )
        assert result["ok"] is True, result
    finally:
        conn.close()


def test_margin_timeout_sends_no_entry_and_frees_after_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp, _venue = _ready(tmp_path, "mtime.db", monkeypatch)
    mock = _MockDemo()
    mock.margin_mode = "timeout"
    reader, writer = _real_clients(conn, fp, mock, monkeypatch, tmp_path / "mtime.db")
    fp = str(
        conn.execute("SELECT account_fp FROM assist_quick_account WHERE venue='demo'").fetchone()[
            "account_fp"
        ]
    )
    try:
        set_inert_override(conn, "quick_max_concurrent", "1", NOW, source="test")
        store_demo_preview(
            conn,
            preview_id="qp_mtime0000001",
            preview=_preview(fp),
            confirmation_id="c1",
            now_ms=NOW,
        )
        result = run_demo_market_entry(
            conn,
            "qp_mtime0000001",
            confirmation_id="c1",
            reader=reader,
            writer=writer,
            now_ms=NOW,
            clock_ms=lambda: NOW,
            mono_ms=lambda: 9_000_000,
        )
        assert result["ok"] is False
        assert mock.position == "0"
        mock.margin_mode = "ok"
        seen = NOW + 1_000
        write_guard_heartbeat(conn, seen)
        run_feed_lane(
            conn,
            now_ms=seen,
            factory=lambda *_a: (_real_clients(conn, fp, mock, monkeypatch, tmp_path / "mtime.db")[0], None),
            guard_mode="on",
        )
        later = seen + 301_000
        mock.now = later
        write_guard_heartbeat(conn, later)
        run_feed_lane(
            conn,
            now_ms=later,
            factory=lambda *_a: (_real_clients(conn, fp, mock, monkeypatch, tmp_path / "mtime.db")[0], None),
            guard_mode="on",
        )
        reader, writer = _real_clients(conn, fp, mock, monkeypatch, tmp_path / "mtime.db")
        reader._reader._transport.wall_ms = lambda: later
        writer._transport.wall_ms = lambda: later
        store_demo_preview(
            conn,
            preview_id="qp_mnext0000001",
            preview=_preview(fp),
            confirmation_id="c2",
            now_ms=later,
        )
        nxt = run_demo_market_entry(
            conn,
            "qp_mnext0000001",
            confirmation_id="c2",
            reader=reader,
            writer=writer,
            now_ms=later,
            clock_ms=lambda: later,
            mono_ms=lambda: 9_000_000,
        )
        assert nxt["ok"] is True, nxt
    finally:
        conn.close()
