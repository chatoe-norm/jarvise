"""PR-T2a: demo market entry engine. Fake venue only. No real network."""

from __future__ import annotations

import ast
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.support import READ_FP, TRADE_FP, arm, connect, write_guard_heartbeat
from tests.quick_live.test_ledger import _relax_policy

from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_live.client import PaperAdapter, SignedWriteRefused
from jarvise_assist.quick_live.demo_entry import run_demo_market_entry, store_demo_preview
from jarvise_assist.quick_live.errors import TERMINAL_REJECT, UNKNOWN
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.guard import run_feed_lane, run_guard_pass
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.transport import DEMO_FAPI_BASE, QuickTransportError
from jarvise_assist.venue_window import set_window_state
from jarvise_ingest.db import SCHEMA_VERSION, open_db

NOW = 1_700_000_000_000
SYMBOL = "BTCUSDT"
FILTERS = SymbolFilters(
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    min_notional=Decimal("5"),
    tick_size=Decimal("0.1"),
)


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
            self._fill_entry(symbol, side, qty, client_id)
            return {"status": "FILLED", "symbol": symbol, "clientOrderId": client_id, "executedQty": str(qty)}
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
