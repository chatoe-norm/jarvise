"""Trade assistant PR A/B — sizing, risk cap, watch, night hold."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.futures import (
    FuturesKeyUnsafeError,
    FuturesPermissionError,
    FuturesPosition,
    SymbolAccountConfig,
    SymbolFilters,
    audit_key_for_assist,
)
from jarvise_assist.menu import render_anything_now, render_empty_on_demand
from jarvise_assist.messages import (
    format_exit_advice,
    format_move_stop_advice,
    format_no_stop_warning,
    format_signal_message,
)
from jarvise_assist.signals import is_night_hold, run_assist_morning, run_assist_signals
from jarvise_assist.sizing import (
    MAX_LEVERAGE,
    ExistingIdea,
    SignalCandidate,
    SizedSignal,
    admit_signals,
    assign_shared_leverage,
    cap_requote_qty,
    chase_exceeded,
    floor_to_step,
    next_4h_close_ms,
    next_assist_run_ms,
    passes_signal_floor,
    portfolio_risk_cap_pct,
    round_level_to_tick,
    size_signal,
)
from jarvise_assist.store import (
    ensure_settings,
    get_edge,
    get_signal,
    get_watch_position,
    insert_signal,
    list_held_signals,
    list_held_watch_advice,
    upsert_watch_position,
    write_settings,
)
from jarvise_assist.trail_advice import current_trail_advice
from jarvise_assist.watch import run_assist_watch
from jarvise_ingest.db import open_db, upsert_analysis_output, upsert_market_technicals

BANGKOK = timezone(timedelta(hours=7), name="Asia/Bangkok")
FOUR_H_MS = 4 * 3_600_000


class FakeFutures:
    def __init__(
        self,
        *,
        balance: Decimal = Decimal("1000"),
        available: Decimal | None = None,
        marks: dict[str, Decimal] | None = None,
        steps: dict[str, Decimal] | None = None,
        min_qty: dict[str, Decimal] | None = None,
        min_notional: dict[str, Decimal] | None = None,
        open_symbols: set[str] | None = None,
        positions: list[FuturesPosition] | None = None,
        orders: list[dict[str, Any]] | None = None,
        algo_orders: list[dict[str, Any]] | None = None,
        key_safe: bool = True,
        key_error: Exception | None = None,
        read_error: Exception | None = None,
        permission_on_balance: Exception | None = None,
        income: list[dict[str, Any]] | None = None,
        ticks: dict[str, Decimal] | None = None,
        symbol_configs: dict[str, SymbolAccountConfig] | None = None,
        symbol_config_error: Exception | None = None,
    ) -> None:
        self.balance = balance
        self.available = available
        self.marks = marks or {}
        self.steps = steps or {}
        self.min_qty = min_qty or {}
        self.min_notional = min_notional or {}
        self.ticks = ticks or {}
        self.symbol_configs = symbol_configs or {}
        self.symbol_config_error = symbol_config_error
        self._open = open_symbols or set()
        self.positions = list(positions or [])
        self.orders = list(orders or [])
        self.algo_orders = list(algo_orders or [])
        self.key_safe = key_safe
        self.key_error = key_error
        self.read_error = read_error
        self.permission_on_balance = permission_on_balance
        self.income = list(income or [])
        self.api_key = "TEST_KEY_SHOULD_NEVER_APPEAR"

    def assert_key_safe(self) -> dict[str, Any]:
        if self.key_error:
            raise self.key_error
        if not self.key_safe:
            raise FuturesKeyUnsafeError("enableWithdrawals=true")
        return {"ok_for_assist": True}

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        if self.permission_on_balance:
            raise self.permission_on_balance
        if self.read_error:
            raise self.read_error
        avail = self.balance if self.available is None else self.available
        return self.balance, avail

    def usdt_wallet_balance(self) -> Decimal:
        return self.usdt_wallet_and_available()[0]

    def usdt_available_balance(self) -> Decimal:
        return self.usdt_wallet_and_available()[1]

    def open_symbols(self) -> set[str]:
        if self.read_error:
            raise self.read_error
        if self.positions:
            return {p.symbol for p in self.positions}
        return set(self._open)

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        if self.read_error:
            raise self.read_error
        if self.positions:
            out = self.positions
        else:
            out = []
            for sym in self._open:
                out.append(
                    FuturesPosition(
                        symbol=sym,
                        position_side="BOTH",
                        position_amt=Decimal("1"),
                        entry_price=Decimal("1"),
                        mark_price=self.marks.get(sym, Decimal("1")),
                        update_time_ms=1,
                    )
                )
        if symbol:
            return [p for p in out if p.symbol == symbol]
        return list(out)

    def mark_price(self, symbol: str) -> Decimal:
        return self.marks.get(symbol.upper(), Decimal("100"))

    def step_size(self, symbol: str) -> Decimal:
        return self.symbol_filters(symbol).step_size

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        sym = symbol.upper()
        return SymbolFilters(
            step_size=self.steps.get(sym, Decimal("1")),
            min_qty=self.min_qty.get(sym, Decimal("0")),
            min_notional=self.min_notional.get(sym, Decimal("0")),
            tick_size=self.ticks.get(sym, Decimal("0.00000001")),
        )

    def symbol_config(self) -> dict[str, SymbolAccountConfig]:
        if self.symbol_config_error is not None:
            raise self.symbol_config_error
        return dict(self.symbol_configs)

    def open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        if symbol:
            return [o for o in self.orders if str(o.get("symbol")) == symbol]
        return list(self.orders)

    def open_algo_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        if symbol:
            return [o for o in self.algo_orders if str(o.get("symbol")) == symbol]
        return list(self.algo_orders)

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return [*self.open_orders(symbol=symbol), *self.open_algo_orders(symbol=symbol)]

    def income_history(
        self,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        income_type: str | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        out = list(self.income)
        if income_type:
            out = [r for r in out if str(r.get("incomeType") or "") == income_type]
        if start_ms is not None:
            out = [r for r in out if int(r.get("time") or 0) >= int(start_ms)]
        if end_ms is not None:
            out = [r for r in out if int(r.get("time") or 0) <= int(end_ms)]
        return out[:limit]


def _seed_analysis(
    conn: Any,
    *,
    symbol: str,
    action: str,
    confidence: float,
    invalidation: float | None,
    ts: int = 1_700_000_000_000,
) -> None:
    upsert_analysis_output(
        conn,
        {
            "analysis_id": f"{symbol}-{ts}",
            "timestamp": ts,
            "symbol": symbol,
            "timeframe": "4h",
            "regime_state": "trend_up" if action == "long" else "trend_down",
            "confidence_score": confidence,
            "action": action,
            "invalidation_price": invalidation,
            "size_pct_equity": 1.0 if action != "flat" else 0.0,
            "thesis": "test",
        },
    )
    conn.commit()


def _ms_bangkok(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    dt = datetime(year, month, day, hour, minute, tzinfo=BANGKOK)
    return int(dt.timestamp() * 1000)


def test_floor_to_step_rounds_down() -> None:
    assert floor_to_step(Decimal("12.9"), Decimal("1")) == Decimal("12")
    assert floor_to_step(Decimal("5.75"), Decimal("0.1")) == Decimal("5.7")


def test_size_signal_2r_long_and_short() -> None:
    from jarvise_assist.sizing import real_stop_loss_usdt

    long_s = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        balance=Decimal("1000"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert long_s is not None
    assert long_s.target == Decimal("120")  # 2R
    # Fee-aware: 20 / (10 + 0.0012*100) → floor 1.976; loss_at_stop stays price risk.
    assert long_s.qty == Decimal("1.976")
    assert long_s.loss_at_stop == Decimal("19.76")
    assert real_stop_loss_usdt(qty=long_s.qty, entry=Decimal("100"), stop=Decimal("90")) <= Decimal("20")

    short_s = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.0800"),
        stop=Decimal("0.0835"),
        balance=Decimal("1000"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    assert short_s is not None
    assert short_s.target == Decimal("0.0730")
    assert short_s.qty == Decimal("5561")  # floor(20 / (0.0035 + 0.0012*0.08))
    assert real_stop_loss_usdt(qty=short_s.qty, entry=Decimal("0.0800"), stop=Decimal("0.0835")) <= Decimal(
        "20"
    )


def test_build_existing_ideas_counts_sent_risk_including_fees(tmp_path: Path) -> None:
    """Sent/held signal risk must include fees (price-only would count 62.5)."""
    from jarvise_assist.signals import build_existing_ideas
    from jarvise_assist.sizing import IDEA_LOOKBACK_MS, SizedSignal, real_stop_loss_usdt

    conn = open_db(tmp_path / "ideas_fees.db")
    now = _ms_bangkok(2026, 11, 2, 12, 0)
    sized = SizedSignal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99.8"),
        target=Decimal("100.4"),
        qty=Decimal("312.5"),
        notional=Decimal("31250"),
        leverage=4,
        loss_at_stop=Decimal("62.5"),  # price-only; admission must use fees → 100
        risk_pct=Decimal("1"),
        r_distance=Decimal("0.2"),
        leverage_capped=False,
        uncapped_leverage=4,
        analysis_id=None,
        step_size=Decimal("0.001"),
    )
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=now - 60_000,
        expires_at_ms=now + IDEA_LOOKBACK_MS,
        sent_at_ms=now - 60_000,
    )
    ideas = build_existing_ideas(
        conn,
        positions=[],
        orders=[],
        balance=Decimal("10000"),
        risk_pct=Decimal("1"),
        now_ms=now,
    )
    assert len(ideas) == 1
    expected = real_stop_loss_usdt(qty=Decimal("312.5"), entry=Decimal("100"), stop=Decimal("99.8"))
    assert expected == Decimal("100")
    assert ideas[0].risk_usdt == expected
    assert ideas[0].risk_usdt != Decimal("62.5")
    conn.close()


def test_size_signal_includes_round_trip_fees_audit_case() -> None:
    from jarvise_assist.sizing import (
        floor_to_step,
        real_stop_loss_usdt,
        round_trip_fee_rate,
    )

    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99.8"),
        balance=Decimal("10000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    # Pin the fee-aware closed form, not only the final qty. A fee-blind
    # denominator (raw = risk/r = 500) plus the post-check loop still lands
    # on 312.5, but leaves leverage=5 and a "step" reduce reason. The
    # fee-aware formula must size 312.5 on the first shot.
    entry, stop, step = Decimal("100"), Decimal("99.8"), Decimal("0.001")
    r = (entry - stop).copy_abs()
    expected = floor_to_step(
        Decimal("100") / (r + round_trip_fee_rate() * entry),
        step,
    )
    assert expected == Decimal("312.500")
    assert sized.qty == expected
    assert sized.leverage == 4
    assert sized.leverage_capped is False
    assert sized.reduce_reasons == ()
    assert real_stop_loss_usdt(qty=sized.qty, entry=entry, stop=stop) <= Decimal("100")


def test_size_signal_after_5x_cap_real_risk_within_budget() -> None:
    from jarvise_assist.sizing import real_stop_loss_usdt

    # r=0.07 → fee-aware raw qty would need >5x; cap then re-check real risk.
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99.93"),
        balance=Decimal("10000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    assert sized.leverage == 5
    assert sized.leverage_capped is True
    assert sized.notional <= Decimal("50000")
    assert real_stop_loss_usdt(qty=sized.qty, entry=Decimal("100"), stop=Decimal("99.93")) <= Decimal("100")


def test_size_signal_invalid_inputs_return_none() -> None:
    base = dict(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("0.001"),
    )
    assert size_signal(**{**base, "entry": Decimal("0")}) is None
    assert size_signal(**{**base, "stop": Decimal("101")}) is None  # long stop on wrong side
    assert size_signal(**{**base, "balance": Decimal("0")}) is None
    assert size_signal(**{**base, "risk_pct": Decimal("0")}) is None
    # Qty floors to zero when step is larger than the raw size.
    assert (
        size_signal(
            symbol="BTCUSDT",
            side="long",
            entry=Decimal("100"),
            stop=Decimal("99"),
            balance=Decimal("1"),
            risk_pct=Decimal("1"),
            step_size=Decimal("100"),
        )
        is None
    )


def test_leverage_cap_at_5x() -> None:
    from jarvise_assist.sizing import real_stop_loss_usdt

    # Tight stop → huge qty → leverage would exceed 5x.
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99.9"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    assert sized.leverage == 5
    assert sized.leverage_capped is True
    assert sized.uncapped_leverage > 5
    assert sized.notional <= Decimal("500")
    assert real_stop_loss_usdt(qty=sized.qty, entry=Decimal("100"), stop=Decimal("99.9")) <= Decimal("2")


def test_passes_signal_floor() -> None:
    assert passes_signal_floor({"action": "long", "confidence_score": 0.55, "invalidation_price": 1.0})
    assert passes_signal_floor({"action": "short", "confidence_score": 0.60, "invalidation_price": 1.0})
    assert not passes_signal_floor({"action": "long", "confidence_score": 0.54, "invalidation_price": 1.0})
    assert not passes_signal_floor({"action": "flat", "confidence_score": 0.9, "invalidation_price": 1.0})
    assert not passes_signal_floor({"action": "long", "confidence_score": 0.9, "invalidation_price": None})
    # 0.70 is not required for assist.
    assert passes_signal_floor({"action": "long", "confidence_score": 0.56, "invalidation_price": 1.0})


def test_chase_limit_0_3r() -> None:
    assert chase_exceeded(
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        mark=Decimal("103.1"),
    )
    assert not chase_exceeded(
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        mark=Decimal("103.0"),
    )
    assert chase_exceeded(
        side="short",
        entry=Decimal("100"),
        stop=Decimal("110"),
        mark=Decimal("96.9"),
    )


def test_format_signal_message_style_a() -> None:
    sized = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.0800"),
        stop=Decimal("0.0835"),
        balance=Decimal("1000"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    # Expiry 20:00 Bangkok.
    expires = _ms_bangkok(2026, 10, 26, 20, 0)
    text = format_signal_message(sized, expires_at_ms=expires, balance=Decimal("1000"))
    assert "🔻 DOGEUSDT · SHORT (4h)" in text
    assert "เข้า: 0.08" in text or "เข้า: 0.0800" in text or "เข้า: 0.080" in text
    assert "Stop:" in text and "+" in text
    assert "เป้าอ้างอิง 2R · ไม่ได้ตั้ง TP" in text
    assert "isolated" in text
    assert "margin ≈" in text
    assert "ตั้ง Stop-Market (Reduce-Only, trigger = Mark Price) ทันทีหลังเข้า" in text
    assert "ตั้ง TP เป็น Mark Price เช่นกัน" not in text
    assert "ราคานี้ถึง 20:00 · กดหลังจากนั้นบอทคิดราคาใหม่" in text
    assert "api_key" not in text.lower()


def test_night_hold_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    assert is_night_hold(now_ms=_ms_bangkok(2026, 10, 26, 23, 30))
    assert is_night_hold(now_ms=_ms_bangkok(2026, 10, 27, 0, 0))
    assert is_night_hold(now_ms=_ms_bangkok(2026, 10, 27, 7, 29))
    assert not is_night_hold(now_ms=_ms_bangkok(2026, 10, 27, 7, 30))
    assert not is_night_hold(now_ms=_ms_bangkok(2026, 10, 27, 12, 0))


def test_no_signal_when_position_exists(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "a.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    _seed_analysis(conn, symbol="BTCUSDT", action="long", confidence=0.7, invalidation=90.0, ts=day - 60_000)
    fake = FakeFutures(
        marks={"BTCUSDT": Decimal("100")},
        open_symbols={"BTCUSDT"},
    )
    sent: list[str] = []

    def capture(text: str) -> bool:
        sent.append(text)
        return True

    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=capture)
    assert payload["ok"] is True
    assert sent == []
    assert any(s.get("reason") == "open_position" for s in payload["skipped"])
    conn.close()


def test_floor_blocks_flat_and_low_conf(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "b.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    _seed_analysis(conn, symbol="ETHUSDT", action="flat", confidence=0.9, invalidation=None, ts=day - 60_000)
    _seed_analysis(conn, symbol="SOLUSDT", action="long", confidence=0.5, invalidation=10.0, ts=day - 60_000)
    fake = FakeFutures(marks={"ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")})
    sent: list[str] = []

    def capture(text: str) -> bool:
        sent.append(text)
        return True

    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=capture)
    assert sent == []
    reasons = {s["symbol"]: s["reason"] for s in payload["skipped"]}
    assert reasons.get("ETHUSDT") == "flat"
    assert reasons.get("SOLUSDT") == "low_confidence"
    conn.close()


def test_scan_logs_candidate_and_skip_summary(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    conn = open_db(tmp_path / "log.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    _seed_analysis(conn, symbol="ETHUSDT", action="flat", confidence=0.9, invalidation=None, ts=day - 60_000)
    fake = FakeFutures(marks={"ETHUSDT": Decimal("2000")})
    with caplog.at_level(logging.INFO, logger="jarvise_assist.signals"):
        run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("assist scan:")]
    assert len(lines) == 1
    assert "candidates=0" in lines[0]
    assert "ETHUSDT:flat" in lines[0]
    conn.close()


def test_night_hold_then_morning_send(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "c.db")
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=night - 60_000,
    )
    fake = FakeFutures(
        balance=Decimal("1000"),
        marks={"DOGEUSDT": Decimal("0.0800")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    sent: list[str] = []

    def capture(text: str) -> bool:
        sent.append(text)
        return True

    p1 = run_assist_signals(conn, futures=fake, now_ms_value=night, send=capture)
    assert p1["night_hold"] is True
    assert sent == []
    held = list_held_signals(conn)
    assert len(held) == 1
    assert held[0]["status"] == "held"
    assert held[0]["expires_at_ms"] == next_assist_run_ms(night)
    night_entry = held[0]["entry"]
    night_stop = held[0]["stop"]

    morning = _ms_bangkok(2026, 10, 27, 8, 0)
    # Keep analysis fresh for morning.
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0830,
        ts=morning - 60_000,
    )
    fake.marks["DOGEUSDT"] = Decimal("0.0795")
    p2 = run_assist_morning(conn, futures=fake, now_ms_value=morning, send=capture)
    assert p2["ok"] is True
    assert len(p2["sent"]) == 1
    assert len(sent) == 1
    assert "DOGEUSDT" in sent[0]
    assert "0.083" in sent[0]  # newest invalidation in message
    assert "อ้างอิงเท่านั้น ไม่ต้องตั้ง · ไอเดียกลางคืน: เข้า" in sent[0]
    assert "stop 0.0835" in sent[0]  # first held idea stop
    assert "ส่งครั้งแรก:" not in sent[0]
    assert "ไอเดียแรก" not in sent[0]
    stored = get_signal(conn, p2["sent"][0])
    assert stored is not None
    assert stored["status"] == "sent"
    stored_entry = Decimal(str(stored["entry"]))
    stored_stop = Decimal(str(stored["stop"]))
    assert stored_entry != Decimal(str(night_entry))
    assert stored_stop != Decimal(str(night_stop))
    assert stored_entry == Decimal("0.0795")
    assert stored_stop == Decimal("0.083")
    assert list_held_signals(conn) == []
    conn.close()


def test_morning_expires_on_chase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "d.db")
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=night - 60_000,
    )
    fake = FakeFutures(
        marks={"DOGEUSDT": Decimal("0.0800")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    run_assist_signals(conn, futures=fake, now_ms_value=night, send=lambda _t: True)
    morning = _ms_bangkok(2026, 10, 27, 8, 0)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=morning - 60_000,
    )
    fake.marks["DOGEUSDT"] = Decimal("0.0780")
    sent: list[str] = []

    def capture(text: str) -> bool:
        sent.append(text)
        return True

    p = run_assist_morning(conn, futures=fake, now_ms_value=morning, send=capture)
    assert p["expired"]
    assert sent == []
    conn.close()


def test_stale_analysis_skipped(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "stale.db")
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="long",
        confidence=0.7,
        invalidation=90.0,
        ts=day - 9 * 3_600_000,
    )
    fake = FakeFutures(marks={"BTCUSDT": Decimal("100")}, steps={"BTCUSDT": Decimal("0.001")})
    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    assert any(s.get("reason") == "stale_analysis" for s in payload["skipped"])
    conn.close()


def test_morning_dedupes_two_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "dup.db")
    night1 = _ms_bangkok(2026, 10, 27, 0, 25)
    night2 = _ms_bangkok(2026, 10, 27, 4, 25)
    fake = FakeFutures(
        marks={"DOGEUSDT": Decimal("0.0800")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=night1 - 60_000,
    )
    run_assist_signals(conn, futures=fake, now_ms_value=night1, send=lambda _t: True)
    # Force a second held by inserting after clearing same_idea via older created_at.
    # Expire the first manually then create another held at night2.
    conn.execute("UPDATE assist_signal SET status='expired'")
    conn.commit()
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=night2 - 60_000,
    )
    # Side flip then back so same_idea allows a new signal, then force two held rows.
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="long",
        confidence=0.72,
        invalidation=0.0760,
        ts=night2 - 120_000,
    )
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=night2 - 60_000,
    )
    run_assist_signals(conn, futures=fake, now_ms_value=night2, send=lambda _t: True)
    # Insert a second held row with older created_at to simulate the pre-fix race.
    held = list_held_signals(conn)
    assert len(held) >= 1
    keep = held[0]
    conn.execute(
        """
        INSERT INTO assist_signal (
            id, analysis_id, symbol, side, entry, stop, target, qty, notional,
            leverage, loss_at_stop, created_at_ms, expires_at_ms, status, sent_at_ms,
            leverage_capped, uncapped_leverage
        ) VALUES (
            'as_old_dup', ?, 'DOGEUSDT', 'short', 0.08, 0.0835, 0.073, 5714, 457,
            1, 20, ?, ?, 'held', NULL, 0, 1
        )
        """,
        (keep.get("analysis_id"), night1, keep["expires_at_ms"]),
    )
    conn.commit()
    assert len(list_held_signals(conn)) == 2

    morning = _ms_bangkok(2026, 10, 27, 8, 0)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=morning - 60_000,
    )
    sent: list[str] = []

    def capture(text: str) -> bool:
        sent.append(text)
        return True

    p = run_assist_morning(conn, futures=fake, now_ms_value=morning, send=capture)
    assert len(p["sent"]) == 1
    assert "as_old_dup" in p["expired"]
    assert len(sent) == 1
    conn.close()


def test_same_idea_skips_then_allows_after_24h_or_side_change(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "idea.db")
    t0 = _ms_bangkok(2026, 10, 27, 12, 25)
    fake = FakeFutures(marks={"BTCUSDT": Decimal("100")}, steps={"BTCUSDT": Decimal("0.001")})
    _seed_analysis(conn, symbol="BTCUSDT", action="long", confidence=0.7, invalidation=90.0, ts=t0 - 60_000)
    p0 = run_assist_signals(conn, futures=fake, now_ms_value=t0, send=lambda _t: True)
    assert len(p0["created"]) == 1
    assert p0["available_usdt"] is not None  # handoff 2026-10-28 §3.3: payload carries availableBalance

    t1 = t0 + 4 * 3_600_000
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="long",
        confidence=0.7,
        invalidation=91.0,
        ts=t1 - 60_000,
    )
    # Previous bar same side + recent signal → same_idea
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="long",
        confidence=0.7,
        invalidation=90.0,
        ts=t1 - 4 * 3_600_000 - 60_000,
    )
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="long",
        confidence=0.7,
        invalidation=91.0,
        ts=t1 - 60_000,
    )
    p1 = run_assist_signals(conn, futures=fake, now_ms_value=t1, send=lambda _t: True)
    assert any(s.get("reason") == "same_idea" for s in p1["skipped"])

    # Side change allows a new signal inside 24h.
    t2 = t1 + 4 * 3_600_000
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="long",
        confidence=0.7,
        invalidation=91.0,
        ts=t2 - 4 * 3_600_000 - 60_000,
    )
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="short",
        confidence=0.7,
        invalidation=110.0,
        ts=t2 - 60_000,
    )
    p2 = run_assist_signals(conn, futures=fake, now_ms_value=t2, send=lambda _t: True)
    assert any(c.get("symbol") == "BTCUSDT" for c in p2["created"])

    # After 24h same side may send again.
    t3 = t2 + 25 * 3_600_000
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="short",
        confidence=0.7,
        invalidation=110.0,
        ts=t3 - 4 * 3_600_000 - 60_000,
    )
    _seed_analysis(
        conn,
        symbol="BTCUSDT",
        action="short",
        confidence=0.7,
        invalidation=111.0,
        ts=t3 - 60_000,
    )
    p3 = run_assist_signals(conn, futures=fake, now_ms_value=t3, send=lambda _t: True)
    assert any(c.get("symbol") == "BTCUSDT" for c in p3["created"])
    conn.close()


def test_expiry_equals_next_assist_run() -> None:
    now = _ms_bangkok(2026, 10, 27, 12, 25)
    nxt = next_assist_run_ms(now)
    assert nxt == _ms_bangkok(2026, 10, 27, 16, 25)
    assert next_assist_run_ms(_ms_bangkok(2026, 10, 27, 20, 25)) == _ms_bangkok(2026, 10, 28, 0, 25)


def test_permission_refusal_before_fapi() -> None:
    audit = audit_key_for_assist(
        {
            "enableReading": True,
            "enableWithdrawals": True,
            "enableInternalTransfer": False,
            "permitsUniversalTransfer": False,
            "enableSpotAndMarginTrading": False,
            "enableFutures": False,
        }
    )
    assert audit["ok_for_assist"] is False
    audit2 = audit_key_for_assist(
        {
            "enableReading": True,
            "enableWithdrawals": False,
            "enableInternalTransfer": False,
            "permitsUniversalTransfer": False,
            "enableSpotAndMarginTrading": True,
            "enableFutures": False,
        }
    )
    assert audit2["ok_for_assist"] is False
    audit3 = audit_key_for_assist(
        {
            "enableReading": True,
            "enableWithdrawals": False,
            "enableInternalTransfer": False,
            "permitsUniversalTransfer": False,
            "enableSpotAndMarginTrading": False,
            "enableFutures": True,
        }
    )
    assert audit3["ok_for_assist"] is False


def test_key_unsafe_alert_once(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "e.db")
    fake = FakeFutures(key_safe=False)
    sent: list[str] = []

    def capture(text: str) -> bool:
        sent.append(text)
        return True

    p1 = run_assist_signals(
        conn,
        futures=fake,
        now_ms_value=_ms_bangkok(2026, 10, 27, 12, 0),
        send=capture,
    )
    assert p1["ok"] is False
    assert p1["error"] == "key_unsafe"
    assert len(sent) == 1
    assert get_edge(conn)["key_unsafe_reported"] is True
    p2 = run_assist_signals(
        conn,
        futures=fake,
        now_ms_value=_ms_bangkok(2026, 10, 27, 12, 5),
        send=capture,
    )
    assert p2["error"] == "key_unsafe"
    assert len(sent) == 1
    conn.close()


def test_permission_flag_only_on_successful_send_and_clears(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "f.db")
    ensure_settings(conn)
    fake = FakeFutures(permission_on_balance=FuturesPermissionError("code=-2015"))
    p_fail = run_assist_signals(
        conn,
        futures=fake,
        now_ms_value=_ms_bangkok(2026, 10, 27, 12, 0),
        send=lambda _t: False,
    )
    assert p_fail["error"] == "permission_error"
    assert get_edge(conn)["permission_error_reported"] is False

    sent: list[str] = []

    def capture(text: str) -> bool:
        sent.append(text)
        return True

    p_ok = run_assist_signals(
        conn,
        futures=fake,
        now_ms_value=_ms_bangkok(2026, 10, 27, 12, 5),
        send=capture,
    )
    assert p_ok["error"] == "permission_error"
    assert get_edge(conn)["permission_error_reported"] is True
    assert len(sent) == 1

    # Recovery clears flags after a successful futures read.
    fake.permission_on_balance = None
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    _seed_analysis(conn, symbol="BTCUSDT", action="long", confidence=0.7, invalidation=90.0, ts=day - 60_000)
    fake.marks["BTCUSDT"] = Decimal("100")
    fake.steps["BTCUSDT"] = Decimal("0.001")
    run_assist_signals(conn, futures=fake, now_ms_value=day, send=capture)
    edge = get_edge(conn)
    assert edge["permission_error_reported"] is False
    assert edge["key_unsafe_reported"] is False
    conn.close()


def test_payload_never_contains_api_key(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "g.db")
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    _seed_analysis(conn, symbol="BTCUSDT", action="long", confidence=0.7, invalidation=90.0, ts=day - 60_000)
    fake = FakeFutures(marks={"BTCUSDT": Decimal("100")}, steps={"BTCUSDT": Decimal("0.001")})
    payload = run_assist_signals(
        conn,
        futures=fake,
        now_ms_value=day,
        send=lambda _t: True,
    )
    blob = json.dumps(payload)
    assert "TEST_KEY" not in blob
    assert "api_key" not in blob.lower()
    conn.close()


def test_migration_14_creates_assist_tables(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "h.db")
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'assist_%'"
        ).fetchall()
    }
    assert tables >= {
        "assist_settings",
        "assist_edge",
        "assist_signal",
        "assist_track",
        "assist_position_seen",
        "assist_watch_position",
        "assist_watch_advice",
    }
    settings = ensure_settings(conn)
    assert settings["risk_pct"] == 1.0
    assert settings["enabled"] is True
    conn.close()


def test_next_4h_close_ms() -> None:
    # 2026-10-27 10:00 UTC → next boundary 12:00 UTC
    ts = int(datetime(2026, 10, 27, 10, 0, tzinfo=UTC).timestamp() * 1000)
    nxt = next_4h_close_ms(ts)
    assert datetime.fromtimestamp(nxt / 1000, tz=UTC).hour == 12


ONE_H_MS = 3_600_000


def _seed_candle(
    conn: Any,
    *,
    symbol: str,
    ts: int,
    open_: float,
    high: float,
    low: float,
    close: float,
    atr: float,
    timeframe: str = "4h",
) -> None:
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": symbol,
                "timestamp": ts,
                "timeframe": timeframe,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": 1.0,
            }
        ],
    )
    conn.execute(
        "UPDATE market_technicals SET atr_14=? WHERE symbol=? AND timeframe=? AND timestamp=?",
        (atr, symbol, timeframe, ts),
    )
    conn.commit()


def test_portfolio_risk_cap_pct_helper() -> None:
    assert portfolio_risk_cap_pct(Decimal("3")) == Decimal("6")
    assert portfolio_risk_cap_pct(Decimal("2")) == Decimal("4")
    assert portfolio_risk_cap_pct(Decimal("0.5")) == Decimal("1.0")
    assert portfolio_risk_cap_pct(Decimal("3.5")) == Decimal("6")
    assert portfolio_risk_cap_pct(Decimal("0")) == Decimal("0")


def test_incident_replay_admit_at_6_not_4() -> None:
    """2026-11-17: balance 431, open 6.96, candidate 12.93 — needs 6% cap."""
    balance = Decimal("431")
    existing = [ExistingIdea(symbol="BTCUSDT", side="long", risk_usdt=Decimal("6.96"))]
    sized = size_signal(
        symbol="ETHUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        balance=balance,
        risk_pct=Decimal("3"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    # Pin the incident candidate loss so the budget math is exact.
    sized = replace(sized, loss_at_stop=Decimal("12.93"))
    cand = SignalCandidate(sized=sized, confidence=0.8, symbol_rank=0)
    admitted6, rejected6 = admit_signals(
        existing=existing,
        candidates=[cand],
        balance=balance,
        max_risk_pct=Decimal("6"),
    )
    assert admitted6 == [cand]
    assert rejected6 == []
    admitted4, rejected4 = admit_signals(
        existing=existing,
        candidates=[cand],
        balance=balance,
        max_risk_pct=Decimal("4"),
    )
    assert admitted4 == []
    assert rejected4 == [cand]
    # Exactly equal sum is admitted (strict ">").
    equal_existing = [ExistingIdea(symbol="BTCUSDT", side="long", risk_usdt=Decimal("12.93"))]
    admitted_eq, rejected_eq = admit_signals(
        existing=equal_existing,
        candidates=[cand],
        balance=balance,
        max_risk_pct=Decimal("6"),
    )
    assert admitted_eq == [cand]
    assert rejected_eq == []
    with pytest.raises(TypeError):
        admit_signals(existing=existing, candidates=[cand], balance=balance)  # type: ignore[call-arg]


def test_admit_signals_stops_after_first_reject() -> None:
    sized_hi = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("1"),
        stop=Decimal("1.02"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    sized_mid = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("1"),
        stop=Decimal("1.02"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    sized_lo = size_signal(
        symbol="XRPUSDT",
        side="short",
        entry=Decimal("1"),
        stop=Decimal("1.02"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    assert sized_hi and sized_mid and sized_lo
    existing = [ExistingIdea(symbol="BTCUSDT", side="long", risk_usdt=Decimal("2"))]
    admitted, rejected = admit_signals(
        existing=existing,
        candidates=[
            SignalCandidate(sized=sized_lo, confidence=0.56, symbol_rank=6),
            SignalCandidate(sized=sized_hi, confidence=0.80, symbol_rank=4),
            SignalCandidate(sized=sized_mid, confidence=0.70, symbol_rank=5),
        ],
        balance=Decimal("100"),
        max_risk_pct=portfolio_risk_cap_pct(Decimal("2")),
    )
    assert [c.sized.symbol for c in admitted] == ["ADAUSDT"]
    assert [c.sized.symbol for c in rejected] == ["DOGEUSDT", "XRPUSDT"]


def test_risk_cap_sends_highest_confidence_only(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "risk.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=2.0)
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    # One existing open idea occupies a slot.
    existing = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert existing is not None
    insert_signal(
        conn,
        existing,
        status="sent",
        created_at_ms=day - 60_000,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=day - 60_000,
    )
    for sym, conf, inv in (
        ("ADAUSDT", 0.80, 0.42),
        ("DOGEUSDT", 0.70, 0.21),
        ("XRPUSDT", 0.60, 2.6),
    ):
        _seed_analysis(conn, symbol=sym, action="short", confidence=conf, invalidation=inv, ts=day - 60_000)
    fake = FakeFutures(
        balance=Decimal("100"),
        marks={
            "ADAUSDT": Decimal("0.40"),
            "DOGEUSDT": Decimal("0.20"),
            "XRPUSDT": Decimal("2.5"),
        },
        steps={
            "ADAUSDT": Decimal("1"),
            "DOGEUSDT": Decimal("1"),
            "XRPUSDT": Decimal("0.1"),
        },
    )
    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    created_syms = [c["symbol"] for c in payload["created"]]
    assert created_syms == ["ADAUSDT"]
    risk_skips = [s for s in payload["skipped"] if s.get("reason") == "risk_cap"]
    assert {s["symbol"] for s in risk_skips} == {"DOGEUSDT", "XRPUSDT"}
    conn.close()


def test_blocked_record_failure_still_sends_real_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken blocked-track write must not stop the admitted signal from going out."""

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("db locked")

    monkeypatch.setattr("jarvise_assist.signals.record_blocked_signal", boom)
    test_risk_cap_sends_highest_confidence_only(tmp_path)


def test_two_fresh_3pct_ideas_both_admitted(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "two3.db")
    write_settings(conn, risk_pct=3.0)
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    for sym, conf, inv in (
        ("ADAUSDT", 0.80, 0.42),
        ("DOGEUSDT", 0.70, 0.21),
    ):
        _seed_analysis(conn, symbol=sym, action="short", confidence=conf, invalidation=inv, ts=day - 60_000)
    fake = FakeFutures(
        balance=Decimal("100"),
        marks={"ADAUSDT": Decimal("0.40"), "DOGEUSDT": Decimal("0.20")},
        steps={"ADAUSDT": Decimal("1"), "DOGEUSDT": Decimal("1")},
    )
    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    created = {c["symbol"] for c in payload["created"]}
    assert created == {"ADAUSDT", "DOGEUSDT"}
    assert not any(s.get("reason") == "risk_cap" for s in payload["skipped"])
    conn.close()


def test_older_higher_pct_position_binds_cap(tmp_path: Path) -> None:
    """Open position risking ~3% of balance (price+fees): settings 2% rejects; 3% admits."""
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    # qty chosen so real_stop_loss (price + 6bps×2 fees) ≈ 3 USDT = 3% of 100.
    btc = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.296"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=day - 60_000,
    )
    stop_order = {
        "symbol": "BTCUSDT",
        "type": "STOP_MARKET",
        "side": "SELL",
        "positionSide": "BOTH",
        "reduceOnly": True,
        "triggerPrice": "90",
        "quantity": "0.296",
        "algoId": 1,
    }

    def _run(risk: float) -> dict[str, Any]:
        conn = open_db(tmp_path / f"older_{risk}.db")
        write_settings(conn, risk_pct=risk)
        _seed_analysis(
            conn, symbol="ADAUSDT", action="short", confidence=0.8, invalidation=0.42, ts=day - 60_000
        )
        fake = FakeFutures(
            balance=Decimal("100"),
            positions=[btc],
            orders=[stop_order],
            marks={"ADAUSDT": Decimal("0.40"), "BTCUSDT": Decimal("100")},
            steps={"ADAUSDT": Decimal("1"), "BTCUSDT": Decimal("0.001")},
        )
        payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
        conn.close()
        return payload

    at_2 = _run(2.0)
    assert at_2["created"] == []
    assert any(s.get("symbol") == "ADAUSDT" and s.get("reason") == "risk_cap" for s in at_2["skipped"])
    at_3 = _run(3.0)
    assert any(c.get("symbol") == "ADAUSDT" for c in at_3["created"])
    assert not any(s.get("symbol") == "ADAUSDT" and s.get("reason") == "risk_cap" for s in at_3["skipped"])


def test_morning_admits_second_idea_at_3pct_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """08:20 admit: open 2.5% position; held ADA expires at 2% (cap 4), sends at 3% (cap 6)."""
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    # qty=0.25, entry=100, stop=90 → risk 2.5 USDT = 2.5% of 100
    btc = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.25"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=1,
    )
    stop_order = {
        "symbol": "BTCUSDT",
        "type": "STOP_MARKET",
        "side": "SELL",
        "positionSide": "BOTH",
        "reduceOnly": True,
        "triggerPrice": "90",
        "quantity": "0.25",
    }

    def _run(risk: float) -> tuple[dict[str, Any], list[str], Any]:
        conn = open_db(tmp_path / f"morning_cap_{risk}.db")
        write_settings(conn, risk_pct=risk)
        night = _ms_bangkok(2026, 10, 26, 23, 45)
        _seed_analysis(
            conn,
            symbol="ADAUSDT",
            action="short",
            confidence=0.80,
            invalidation=0.42,
            ts=night - 60_000,
        )
        fake = FakeFutures(
            balance=Decimal("100"),
            marks={"ADAUSDT": Decimal("0.40")},
            steps={"ADAUSDT": Decimal("1")},
        )
        night_payload = run_assist_signals(conn, futures=fake, now_ms_value=night, send=lambda _t: True)
        assert night_payload["night_hold"] is True
        held = list_held_signals(conn)
        assert len(held) == 1
        held_id = held[0]["id"]

        morning = _ms_bangkok(2026, 10, 27, 8, 20)
        _seed_analysis(
            conn,
            symbol="ADAUSDT",
            action="short",
            confidence=0.80,
            invalidation=0.42,
            ts=morning - 60_000,
        )
        fake.positions = [btc]
        fake.orders = [stop_order]
        fake.marks["BTCUSDT"] = Decimal("100")
        fake.steps["BTCUSDT"] = Decimal("0.001")
        sent_texts: list[str] = []
        payload = run_assist_morning(
            conn,
            futures=fake,
            now_ms_value=morning,
            send=lambda t: sent_texts.append(t) or True,
        )
        conn.close()
        return payload, sent_texts, held_id

    at_2, _, held_2 = _run(2.0)
    assert at_2["sent"] == []
    assert held_2 in at_2["expired"]

    at_3, texts_3, _ = _run(3.0)
    assert len(at_3["sent"]) == 1
    assert any("ADAUSDT" in t for t in texts_3)


def test_below_min_notional_does_not_raise_qty(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "min.db")
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    _seed_analysis(conn, symbol="ADAUSDT", action="short", confidence=0.7, invalidation=0.42, ts=day - 60_000)
    fake = FakeFutures(
        balance=Decimal("100"),
        marks={"ADAUSDT": Decimal("0.40")},
        steps={"ADAUSDT": Decimal("1")},
        min_notional={"ADAUSDT": Decimal("500")},
    )
    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    skips = [s for s in payload["skipped"] if s.get("reason") == "below_min_notional"]
    assert len(skips) == 1
    assert skips[0]["min_notional"] == 500.0
    assert skips[0]["notional"] < 500.0
    assert payload["created"] == []
    conn.close()


def test_format_watch_messages() -> None:
    assert (
        format_no_stop_warning(symbol="ADAUSDT", side="long", stop=Decimal("0.32"))
        == "⚠️ ADAUSDT LONG ไม่มี stop order — ตั้ง Stop-Market (Reduce-Only, Mark Price) ที่ 0.32"
    )
    long_txt = format_move_stop_advice(
        symbol="ADAUSDT",
        side="long",
        qty=Decimal("10"),
        old_stop=Decimal("0.32"),
        new_stop=Decimal("0.35"),
        mark=Decimal("0.40"),
        entry=Decimal("0.36"),
        initial_stop=Decimal("0.32"),
        expires_at_ms=1_762_000_000_000,
    )
    assert "ADAUSDT LONG · qty 10" in long_txt
    assert "stop 0.32 → 0.35" in long_txt
    assert "ปุ่มหมดอายุ" in long_txt
    short_txt = format_move_stop_advice(
        symbol="ADAUSDT",
        side="short",
        qty=Decimal("10"),
        old_stop=None,
        new_stop=Decimal("0.48"),
        mark=Decimal("0.45"),
        entry=Decimal("0.50"),
        initial_stop=Decimal("0.55"),
        expires_at_ms=1_762_000_000_000,
    )
    assert "stop ไม่มี → 0.48" in short_txt
    assert "ADAUSDT SHORT" in short_txt
    text = format_exit_advice(symbol="ADAUSDT", side="short", reason="flat", approx_r=Decimal("0.4"))
    assert text == "✅ ADAUSDT SHORT · ออกตอนนี้\nสัญญาณ 4h เป็น FLAT · ประมาณ 0.4R"


def test_no_stop_warning_once_then_rearms(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "nostop.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    entry_ts = day - FOUR_H_MS
    _seed_candle(
        conn,
        symbol="ADAUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.40,
        high=0.41,
        low=0.39,
        close=0.40,
        atr=0.02,
    )
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="BOTH",
        position_amt=Decimal("100"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.40"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(positions=[pos], marks={"ADAUSDT": Decimal("0.40")})
    sent: list[str] = []
    p1 = run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert any(a.get("action") == "no_stop" for a in p1["actions"])
    assert len(sent) == 1
    assert "ไม่มี stop order" in sent[0]
    run_assist_watch(conn, futures=fake, now_ms_value=day + 60_000, send=lambda t: sent.append(t) or True)
    assert len(sent) == 1
    # Stop appears then disappears → re-arm (long closes with SELL stop).
    fake.orders = [
        {
            "symbol": "ADAUSDT",
            "side": "SELL",
            "type": "STOP_MARKET",
            "reduceOnly": True,
            "positionSide": "BOTH",
            "stopPrice": "0.37",
        }
    ]
    run_assist_watch(conn, futures=fake, now_ms_value=day + 120_000, send=lambda t: sent.append(t) or True)
    fake.orders = []
    run_assist_watch(conn, futures=fake, now_ms_value=day + 180_000, send=lambda t: sent.append(t) or True)
    assert len(sent) == 2
    conn.close()


def test_algo_stop_counts_as_protective_stop(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "algo.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    entry_ts = day - FOUR_H_MS
    _seed_candle(
        conn,
        symbol="ADAUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.40,
        high=0.41,
        low=0.39,
        close=0.40,
        atr=0.02,
    )
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="BOTH",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.40"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        algo_orders=[
            {
                "symbol": "ADAUSDT",
                "side": "BUY",
                "orderType": "STOP_MARKET",
                "reduceOnly": True,
                "positionSide": "BOTH",
                "triggerPrice": "0.43",
            }
        ],
    )
    sent: list[str] = []
    payload = run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert not any(a.get("action") == "no_stop" for a in payload["actions"])
    assert sent == []
    conn.close()


def test_main_watch_stop_without_tp_is_not_missing_protection(tmp_path: Path) -> None:
    """Main protection is the stop. A missing take-profit is normal, not a no_stop alert."""
    conn = open_db(tmp_path / "main-no-tp.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    entry_ts = day - FOUR_H_MS
    _seed_candle(
        conn,
        symbol="ADAUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.40,
        high=0.41,
        low=0.39,
        close=0.40,
        atr=0.02,
    )
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="BOTH",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.40"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        algo_orders=[
            {
                "symbol": "ADAUSDT",
                "side": "BUY",
                "orderType": "STOP_MARKET",
                "reduceOnly": True,
                "positionSide": "BOTH",
                "triggerPrice": "0.43",
                "quantity": "100",
            }
        ],
    )
    sent: list[str] = []
    payload = run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert not any(a.get("action") == "no_stop" for a in payload["actions"])
    assert not any("TP" in text and "ไม่มี" in text for text in sent)
    conn.close()


def test_taken_links_signal_stop(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "taken.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    sized = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("0.40"),
        stop=Decimal("0.43"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    sid = insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=day - 60_000,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=day - 60_000,
    )
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="BOTH",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.40"),
        update_time_ms=day - 30_000,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "ADAUSDT",
                "side": "BUY",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "0.43",
            }
        ],
    )
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    row = get_watch_position(conn, "ADAUSDT", "BOTH")
    assert row is not None
    assert row["signal_id"] == sid
    assert row["initial_stop_source"] == "signal"
    assert float(row["initial_stop"]) == 0.43
    status = conn.execute("SELECT status FROM assist_signal WHERE id=?", (sid,)).fetchone()[0]
    assert status == "taken"
    conn.close()


def test_off_signal_stop_is_1_5_atr(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "atr.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    entry_ts = day - FOUR_H_MS
    _seed_candle(
        conn,
        symbol="ADAUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.40,
        high=0.41,
        low=0.39,
        close=0.40,
        atr=0.02,
    )
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="BOTH",
        position_amt=Decimal("-50"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.40"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "ADAUSDT",
                "side": "BUY",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "0.43",
            }
        ],
    )
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    row = get_watch_position(conn, "ADAUSDT", "BOTH")
    assert row is not None
    assert row["initial_stop_source"] == "atr"
    # short: entry + 1.5 * 0.02 = 0.43
    assert abs(float(row["initial_stop"]) - 0.43) < 1e-9
    conn.close()


def test_move_stop_once_per_level(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "move.db")
    day = _ms_bangkok(2026, 10, 27, 14, 0)
    entry_ts = day - 2 * ONE_H_MS
    # 1h candle opened at entry; favorable high for long (>= 0.5R).
    # entry 100, initial stop 90, R=10; high 106 → breakeven ~100.2
    _seed_candle(
        conn,
        symbol="BTCUSDT",
        ts=entry_ts,
        open_=100,
        high=106,
        low=99,
        close=105,
        atr=6.67,
        timeframe="1h",
    )
    pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("105"),
        update_time_ms=entry_ts,
    )
    # Link via signal stop 90
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        balance=Decimal("1000"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "90",
            }
        ],
        marks={"BTCUSDT": Decimal("105")},
    )
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    # Mark is +0.5R, so the progress alert goes out first. The move-stop is unchanged.
    assert len(sent) == 2
    assert "ถึง +0.5R" in sent[0]
    assert "stop " in sent[1] and "→" in sent[1]
    run_assist_watch(conn, futures=fake, now_ms_value=day + 60_000, send=lambda t: sent.append(t) or True)
    assert len(sent) == 2
    conn.close()


def test_pre_entry_extreme_does_not_move_stop(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "pre.db")
    day = _ms_bangkok(2026, 10, 27, 14, 0)
    entry_ts = day - ONE_H_MS
    # Bar opened before entry with high past entry+1R must not drive trail.
    _seed_candle(
        conn,
        symbol="BTCUSDT",
        ts=entry_ts - ONE_H_MS,
        open_=100,
        high=115,
        low=99,
        close=114,
        atr=6.67,
        timeframe="1h",
    )
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        balance=Decimal("1000"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=entry_ts,
    )
    pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("101"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "90",
            }
        ],
        marks={"BTCUSDT": Decimal("101")},
    )
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert not any("→" in t and "stop " in t and "ปุ่มหมดอายุ" in t for t in sent)
    conn.close()


def test_1h_candle_after_entry_moves_stop(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "post1h.db")
    day = _ms_bangkok(2026, 10, 27, 14, 0)
    entry_ts = day - 2 * ONE_H_MS
    _seed_candle(
        conn,
        symbol="BTCUSDT",
        ts=entry_ts,
        open_=100,
        high=111,
        low=99,
        close=110,
        atr=6.67,
        timeframe="1h",
    )
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        balance=Decimal("1000"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=entry_ts,
    )
    pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("110"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "90",
            }
        ],
        marks={"BTCUSDT": Decimal("110")},
    )
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    # Mark is +1R, so one progress alert (the +1R level) precedes the move-stop.
    assert len(sent) == 2
    assert "ถึง +1R" in sent[0]
    assert "stop " in sent[1] and "→" in sent[1]
    conn.close()


def test_no_stop_still_sends_exit_on_flat_and_2r(tmp_path: Path) -> None:
    # Flat exit with no protective order.
    conn = open_db(tmp_path / "nostop_exit.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    entry_ts = day - FOUR_H_MS
    _seed_candle(
        conn,
        symbol="ADAUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.40,
        high=0.41,
        low=0.39,
        close=0.40,
        atr=0.02,
    )
    sized = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("0.40"),
        stop=Decimal("0.43"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=entry_ts,
    )
    _seed_analysis(conn, symbol="ADAUSDT", action="flat", confidence=0.9, invalidation=None, ts=day - 60_000)
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="BOTH",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.39"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(positions=[pos], orders=[], marks={"ADAUSDT": Decimal("0.39")})
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert any("ไม่มี stop order" in t for t in sent)
    assert any("FLAT" in t for t in sent)
    assert sum(1 for t in sent if "ไม่มี stop order" in t) == 1
    conn.close()

    # 2R with no protective order.
    conn2 = open_db(tmp_path / "nostop_2r.db")
    _seed_candle(
        conn2,
        symbol="XRPUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=2.5,
        high=2.6,
        low=2.4,
        close=2.5,
        atr=0.1,
    )
    sized2 = size_signal(
        symbol="XRPUSDT",
        side="long",
        entry=Decimal("2.5"),
        stop=Decimal("2.4"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.1"),
    )
    assert sized2 is not None
    insert_signal(
        conn2,
        sized2,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=entry_ts,
    )
    _seed_analysis(conn2, symbol="XRPUSDT", action="long", confidence=0.7, invalidation=2.4, ts=day - 60_000)
    pos2 = FuturesPosition(
        symbol="XRPUSDT",
        position_side="BOTH",
        position_amt=Decimal("10"),
        entry_price=Decimal("2.5"),
        mark_price=Decimal("2.7"),
        update_time_ms=entry_ts,
    )
    fake2 = FakeFutures(positions=[pos2], orders=[], marks={"XRPUSDT": Decimal("2.7")})
    sent2: list[str] = []
    run_assist_watch(conn2, futures=fake2, now_ms_value=day, send=lambda t: sent2.append(t) or True)
    assert any("ไม่มี stop order" in t for t in sent2)
    assert any("2R" in t for t in sent2)
    conn2.close()


def test_hedge_short_stop_without_reduce_only(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "hedge.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    entry_ts = day - FOUR_H_MS
    _seed_candle(
        conn,
        symbol="ADAUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.40,
        high=0.41,
        low=0.39,
        close=0.40,
        atr=0.02,
    )
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="SHORT",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.40"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "ADAUSDT",
                "side": "BUY",
                "type": "STOP_MARKET",
                "positionSide": "SHORT",
                "stopPrice": "0.43",
            }
        ],
    )
    sent: list[str] = []
    payload = run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert not any(a.get("action") == "no_stop" for a in payload["actions"])
    assert not any("ไม่มี stop order" in t for t in sent)
    conn.close()


def test_exit_on_flat_opposite_and_2r(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "exit.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    entry_ts = day - FOUR_H_MS
    _seed_candle(
        conn,
        symbol="ADAUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.40,
        high=0.41,
        low=0.39,
        close=0.40,
        atr=0.02,
    )
    sized = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("0.40"),
        stop=Decimal("0.43"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=entry_ts,
    )
    stop_order = {
        "symbol": "ADAUSDT",
        "side": "BUY",
        "type": "STOP_MARKET",
        "reduceOnly": True,
        "stopPrice": "0.43",
    }

    # Flat exit
    _seed_analysis(conn, symbol="ADAUSDT", action="flat", confidence=0.9, invalidation=None, ts=day - 60_000)
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="BOTH",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.39"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(positions=[pos], orders=[stop_order], marks={"ADAUSDT": Decimal("0.39")})
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert any("FLAT" in t for t in sent)

    # Opposite on a fresh symbol/position
    conn2 = open_db(tmp_path / "exit2.db")
    _seed_candle(
        conn2,
        symbol="DOGEUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.20,
        high=0.21,
        low=0.19,
        close=0.20,
        atr=0.01,
    )
    sized2 = size_signal(
        symbol="DOGEUSDT",
        side="long",
        entry=Decimal("0.20"),
        stop=Decimal("0.185"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    assert sized2 is not None
    insert_signal(
        conn2,
        sized2,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=entry_ts,
    )
    _seed_analysis(
        conn2, symbol="DOGEUSDT", action="short", confidence=0.7, invalidation=0.22, ts=day - 60_000
    )
    pos2 = FuturesPosition(
        symbol="DOGEUSDT",
        position_side="BOTH",
        position_amt=Decimal("100"),
        entry_price=Decimal("0.20"),
        mark_price=Decimal("0.20"),
        update_time_ms=entry_ts,
    )
    fake2 = FakeFutures(
        positions=[pos2],
        orders=[
            {
                "symbol": "DOGEUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "0.185",
            }
        ],
    )
    sent2: list[str] = []
    run_assist_watch(conn2, futures=fake2, now_ms_value=day, send=lambda t: sent2.append(t) or True)
    assert any("กลับด้าน" in t for t in sent2)

    # 2R target
    conn3 = open_db(tmp_path / "exit3.db")
    _seed_candle(
        conn3,
        symbol="XRPUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=2.5,
        high=2.6,
        low=2.4,
        close=2.5,
        atr=0.1,
    )
    sized3 = size_signal(
        symbol="XRPUSDT",
        side="long",
        entry=Decimal("2.5"),
        stop=Decimal("2.4"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.1"),
    )
    assert sized3 is not None
    insert_signal(
        conn3,
        sized3,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=day + 3_600_000,
        sent_at_ms=entry_ts,
    )
    _seed_analysis(conn3, symbol="XRPUSDT", action="long", confidence=0.7, invalidation=2.4, ts=day - 60_000)
    pos3 = FuturesPosition(
        symbol="XRPUSDT",
        position_side="BOTH",
        position_amt=Decimal("10"),
        entry_price=Decimal("2.5"),
        mark_price=Decimal("2.7"),  # +2R (R=0.1)
        update_time_ms=entry_ts,
    )
    fake3 = FakeFutures(
        positions=[pos3],
        orders=[
            {
                "symbol": "XRPUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "2.4",
            }
        ],
        marks={"XRPUSDT": Decimal("2.7")},
    )
    sent3: list[str] = []
    run_assist_watch(conn3, futures=fake3, now_ms_value=day, send=lambda t: sent3.append(t) or True)
    assert any("2R" in t for t in sent3)
    conn.close()
    conn2.close()
    conn3.close()


def test_morning_drops_held_advice_when_position_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "drop.db")
    night = _ms_bangkok(2026, 10, 27, 0, 0)
    morning = _ms_bangkok(2026, 10, 27, 8, 0)
    entry_ts = night - FOUR_H_MS
    _seed_candle(
        conn,
        symbol="ADAUSDT",
        ts=entry_ts - FOUR_H_MS,
        open_=0.40,
        high=0.41,
        low=0.39,
        close=0.40,
        atr=0.02,
    )
    sized = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("0.40"),
        stop=Decimal("0.43"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=entry_ts,
        expires_at_ms=morning + 3_600_000,
        sent_at_ms=entry_ts,
    )
    _seed_analysis(
        conn, symbol="ADAUSDT", action="flat", confidence=0.9, invalidation=None, ts=night - 60_000
    )
    pos = FuturesPosition(
        symbol="ADAUSDT",
        position_side="BOTH",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.40"),
        mark_price=Decimal("0.39"),
        update_time_ms=entry_ts,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "ADAUSDT",
                "side": "BUY",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "0.43",
            }
        ],
    )
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=night, send=lambda t: sent.append(t) or True)
    assert sent == []  # night hold
    held = list_held_watch_advice(conn)
    assert held
    # Position closed by morning.
    fake.positions = []
    payload = run_assist_morning(
        conn, futures=fake, now_ms_value=morning, send=lambda t: sent.append(t) or True
    )
    assert payload["watch_advice"]["dropped"]
    assert sent == []
    conn.close()


def test_outside_universe_is_stored_without_advice(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "out.db")
    day = _ms_bangkok(2026, 10, 27, 12, 0)
    pos = FuturesPosition(
        symbol="LTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("80"),
        mark_price=Decimal("80"),
        update_time_ms=day,
    )
    fake = FakeFutures(positions=[pos])
    sent: list[str] = []
    payload = run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert sent == []
    assert any(a.get("action") == "outside_universe" for a in payload["actions"])
    row = get_watch_position(conn, "LTCUSDT", "BOTH")
    assert row is not None
    assert int(row["in_universe"]) == 0
    conn.close()


def test_unsent_held_or_expired_signal_does_not_block_resend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression 2026-10-27: an idea the owner never saw must not count as same_idea."""
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "unsent.db")
    night = _ms_bangkok(2026, 10, 27, 0, 25)
    fake = FakeFutures(marks={"DOGEUSDT": Decimal("0.0800")}, steps={"DOGEUSDT": Decimal("1")})
    bar = 4 * 3_600_000
    _seed_analysis(
        conn, symbol="DOGEUSDT", action="short", confidence=0.75, invalidation=0.0835, ts=night - bar - 60_000
    )
    _seed_analysis(
        conn, symbol="DOGEUSDT", action="short", confidence=0.75, invalidation=0.0835, ts=night - 60_000
    )
    p0 = run_assist_signals(conn, futures=fake, now_ms_value=night, send=lambda _t: True)
    assert [c["status"] for c in p0["created"]] == ["held"]
    conn.execute("UPDATE assist_signal SET status='expired'")
    conn.commit()

    day = _ms_bangkok(2026, 10, 27, 8, 25)
    _seed_analysis(
        conn, symbol="DOGEUSDT", action="short", confidence=0.75, invalidation=0.0835, ts=day - 60_000
    )
    p1 = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    assert not any(s.get("reason") == "same_idea" for s in p1["skipped"])
    assert [c["status"] for c in p1["created"]] == ["sent"]

    # Once sent, the same idea is not repeated within 24 h.
    later = day + bar
    _seed_analysis(
        conn, symbol="DOGEUSDT", action="short", confidence=0.75, invalidation=0.0835, ts=later - 60_000
    )
    p2 = run_assist_signals(conn, futures=fake, now_ms_value=later, send=lambda _t: True)
    assert any(s.get("reason") == "same_idea" for s in p2["skipped"])


def test_morning_batch_after_paper_run_sends_held_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression 2026-10-27: at 08:00 the newest analysis is 9 h old (stale); at 08:20 it is fresh."""
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "morning_fresh.db")
    held_at = _ms_bangkok(2026, 10, 27, 4, 25)  # 21:25 UTC
    fake = FakeFutures(marks={"DOGEUSDT": Decimal("0.0800")}, steps={"DOGEUSDT": Decimal("1")})
    bar_16 = _ms_bangkok(2026, 10, 26, 23, 0)  # 16:00 UTC bar, written by the 04:00 paper-run
    _seed_analysis(conn, symbol="DOGEUSDT", action="short", confidence=0.75, invalidation=0.0835, ts=bar_16)
    p0 = run_assist_signals(conn, futures=fake, now_ms_value=held_at, send=lambda _t: True)
    assert [c["status"] for c in p0["created"]] == ["held"]

    bar_20 = _ms_bangkok(2026, 10, 27, 3, 0)  # 20:00 UTC bar, written by the 08:00 paper-run
    _seed_analysis(conn, symbol="DOGEUSDT", action="short", confidence=0.75, invalidation=0.0835, ts=bar_20)
    sent: list[str] = []
    p1 = run_assist_morning(
        conn,
        futures=fake,
        now_ms_value=_ms_bangkok(2026, 10, 27, 8, 20),
        send=lambda t: sent.append(t) or True,
    )
    assert len(p1["sent"]) == 1
    assert sent and "DOGEUSDT" in sent[0]


def _candidate_with_notional(
    *,
    symbol: str,
    notional: Decimal,
    confidence: float,
    symbol_rank: int,
) -> SignalCandidate:
    entry = Decimal("1")
    stop = Decimal("0.9")
    qty = notional / entry
    return SignalCandidate(
        sized=SizedSignal(
            symbol=symbol,
            side="long",
            entry=entry,
            stop=stop,
            target=Decimal("1.2"),
            qty=qty,
            notional=notional,
            leverage=1,
            loss_at_stop=Decimal("1"),
            risk_pct=Decimal("1"),
            r_distance=entry - stop,
            leverage_capped=False,
            uncapped_leverage=1,
            analysis_id=None,
        ),
        confidence=confidence,
        symbol_rank=symbol_rank,
    )


def test_assign_shared_leverage_ada_doge_l2() -> None:
    """ADA 69.39 + DOGE 100.32 on available 100 → shared L=2; margins sum under 100."""
    ada = _candidate_with_notional(
        symbol="ADAUSDT",
        notional=Decimal("69.39"),
        confidence=0.70,
        symbol_rank=4,
    )
    doge = _candidate_with_notional(
        symbol="DOGEUSDT",
        notional=Decimal("100.32"),
        confidence=0.72,
        symbol_rank=5,
    )
    admitted, dropped = assign_shared_leverage(
        [ada, doge],
        available_balance=Decimal("100"),
    )
    assert dropped == []
    assert len(admitted) == 2
    assert {c.sized.leverage for c in admitted} == {2}
    margins = sum((c.sized.notional / Decimal(c.sized.leverage) for c in admitted), Decimal("0"))
    assert margins < Decimal("100")
    assert margins == (Decimal("69.39") + Decimal("100.32")) / Decimal("2")


def test_assign_shared_leverage_drops_margin_cap() -> None:
    high = _candidate_with_notional(
        symbol="BTCUSDT",
        notional=Decimal("100"),
        confidence=0.80,
        symbol_rank=0,
    )
    low = _candidate_with_notional(
        symbol="ETHUSDT",
        notional=Decimal("80"),
        confidence=0.60,
        symbol_rank=1,
    )
    # available 30 → batch L=7; drop ETH; BTC alone needs L=4.
    admitted, dropped = assign_shared_leverage(
        [high, low],
        available_balance=Decimal("30"),
    )
    assert len(dropped) == 1
    assert dropped[0].sized.symbol == "ETHUSDT"
    assert len(admitted) == 1
    assert admitted[0].sized.symbol == "BTCUSDT"
    assert admitted[0].sized.leverage == 4


def test_assign_shared_leverage_lower_available_raises_l() -> None:
    ada = _candidate_with_notional(
        symbol="ADAUSDT",
        notional=Decimal("69.39"),
        confidence=0.70,
        symbol_rank=4,
    )
    doge = _candidate_with_notional(
        symbol="DOGEUSDT",
        notional=Decimal("100.32"),
        confidence=0.72,
        symbol_rank=5,
    )
    full, _ = assign_shared_leverage([ada, doge], available_balance=Decimal("100"))
    tight, _ = assign_shared_leverage([ada, doge], available_balance=Decimal("50"))
    assert full[0].sized.leverage == 2
    assert tight[0].sized.leverage > full[0].sized.leverage
    assert {c.sized.leverage for c in tight} == {4}


def test_shared_leverage_two_idea_telegram_text() -> None:
    """Fixture: print the two-idea Telegram text for the report."""
    ada = _candidate_with_notional(
        symbol="ADAUSDT",
        notional=Decimal("69.39"),
        confidence=0.70,
        symbol_rank=4,
    )
    doge = _candidate_with_notional(
        symbol="DOGEUSDT",
        notional=Decimal("100.32"),
        confidence=0.72,
        symbol_rank=5,
    )
    admitted, _ = assign_shared_leverage(
        [ada, doge],
        available_balance=Decimal("100"),
    )
    expires = _ms_bangkok(2026, 10, 27, 12, 25)
    blocks = [format_signal_message(c.sized, expires_at_ms=expires, balance=Decimal("100")) for c in admitted]
    text = "\n\n".join(blocks)
    assert "ADAUSDT" in text and "DOGEUSDT" in text
    assert text.count("Leverage ที่ต้องใช้: 2x (isolated") == 2
    assert "margin ≈" in text
    # Visible in pytest -s / CI logs for the PR report.
    print(text)


def _seed_sent_ada_short(
    conn: Any,
    *,
    sent_at_ms: int,
    entry: Decimal = Decimal("0.40"),
    stop: Decimal = Decimal("0.42"),
) -> str:
    sized = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=entry,
        stop=stop,
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    expires = next_assist_run_ms(sent_at_ms)
    return insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=sent_at_ms,
        expires_at_ms=expires,
        sent_at_ms=sent_at_ms,
    )


def test_on_demand_shows_same_idea_with_sent_at(tmp_path: Path) -> None:
    """ADA short 0.75, sent 20:59, fresh bar: on demand shows it; push still same_idea."""
    conn = open_db(tmp_path / "ondemand_ada.db")
    now = _ms_bangkok(2026, 10, 28, 10, 0)
    sent_at = _ms_bangkok(2026, 10, 27, 20, 59)
    analysis_ts = now - 7 * 3_600_000
    _seed_analysis(
        conn,
        symbol="ADAUSDT",
        action="short",
        confidence=0.75,
        invalidation=0.42,
        ts=analysis_ts,
    )
    _seed_sent_ada_short(conn, sent_at_ms=sent_at)
    before = conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0]
    fake = FakeFutures(marks={"ADAUSDT": Decimal("0.40")}, steps={"ADAUSDT": Decimal("1")})

    text, _markup = render_anything_now(conn, futures=fake, now_ms=now)
    print(text)
    assert "ADAUSDT" in text
    assert "SHORT" in text
    assert "ไอเดียที่ส่งล่าสุด (20:59)" in text
    assert "ส่งแล้วเมื่อ" not in text
    assert "ราคาวิ่งไปแล้ว" not in text
    after = conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0]
    assert after == before

    push = run_assist_signals(conn, futures=fake, now_ms_value=now, send=lambda _t: True)
    assert any(s.get("symbol") == "ADAUSDT" and s.get("reason") == "same_idea" for s in push["skipped"])
    conn.close()


def test_on_demand_chase_shows_do_not_chase(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "ondemand_chase.db")
    now = _ms_bangkok(2026, 10, 28, 10, 0)
    sent_at = _ms_bangkok(2026, 10, 27, 20, 59)
    analysis_ts = now - 7 * 3_600_000
    _seed_analysis(
        conn,
        symbol="ADAUSDT",
        action="short",
        confidence=0.75,
        invalidation=0.42,
        ts=analysis_ts,
    )
    _seed_sent_ada_short(conn, sent_at_ms=sent_at, entry=Decimal("0.40"), stop=Decimal("0.42"))
    # Short chase: mark < entry - 0.3R; R=0.02 → mark < 0.394.
    fake = FakeFutures(marks={"ADAUSDT": Decimal("0.39")}, steps={"ADAUSDT": Decimal("1")})
    text, _markup = render_anything_now(conn, futures=fake, now_ms=now)
    assert text == "ADAUSDT ราคาวิ่งไปแล้ว — ไม่แนะนำไล่"
    assert "เข้า:" not in text
    conn.close()


def test_on_demand_all_flat_lists_seven_reasons(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "ondemand_flat.db")
    now = _ms_bangkok(2026, 10, 28, 10, 0)
    fake = FakeFutures()
    text, _markup = render_anything_now(conn, futures=fake, now_ms=now)
    print(text)
    lines = text.splitlines()
    assert len(lines) == 7
    assert lines == [f"{sym} ไม่มีแนวโน้ม" for sym in ASSIST_SYMBOLS]
    assert conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0] == 0
    conn.close()


def test_signal_message_warns_margin_mode_and_duplicate_tp_sl() -> None:
    """Owner's first trade, 2026-10-28: Multi-Assets blocked Isolated; order TP/SL plus Position TP/SL made 2 stops."""
    sized = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("0.2065"),
        stop=Decimal("0.2129"),
        balance=Decimal("100"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    text = format_signal_message(
        sized, expires_at_ms=_ms_bangkok(2026, 10, 28, 12, 25), balance=Decimal("100")
    )
    assert "Single-Asset" in text and "Multi-Assets" in text
    assert "trigger = Mark Price" in text
    assert "เป้าอ้างอิง 2R · ไม่ได้ตั้ง TP" in text
    assert "stop 2 ตัว" not in text


def test_capped_leverage_note_sits_before_stop_instruction() -> None:
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99.9"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None and sized.leverage_capped
    lines = format_signal_message(
        sized, expires_at_ms=_ms_bangkok(2026, 10, 28, 12, 25), balance=Decimal("100")
    ).split("\n")
    stop_i = next(i for i, line in enumerate(lines) if line.startswith("ตั้ง Stop-Market"))
    assert lines[stop_i - 1].startswith("ขนาดเต็มต้องใช้")
    assert lines[-1].startswith("ตั้ง Stop-Market")


def test_prior_idea_omits_missing_time_and_non_positive_stop() -> None:
    from jarvise_assist.messages import format_prior_idea_line

    missing = format_prior_idea_line(
        label="ไอเดียที่ส่งล่าสุด",
        entry=Decimal("0.0800"),
        stop=Decimal("0"),
        qty=Decimal("759"),
        sent_at_ms=None,
        with_time=True,
    )
    assert missing.startswith("อ้างอิงเท่านั้น ไม่ต้องตั้ง · ไอเดียที่ส่งล่าสุด:")
    assert "(" not in missing
    assert "stop" not in missing
    assert "759" in missing
    zero_time = format_prior_idea_line(
        label="ไอเดียที่ส่งล่าสุด",
        entry=Decimal("0.0800"),
        stop=Decimal("0.07616"),
        qty=Decimal("10"),
        sent_at_ms=0,
        with_time=True,
    )
    assert zero_time.startswith("อ้างอิงเท่านั้น ไม่ต้องตั้ง · ไอเดียที่ส่งล่าสุด:")
    assert "07:00" not in zero_time
    assert "(00:" not in zero_time
    assert "stop 0.07616" in zero_time


def test_on_demand_reason_lines_are_thai_for_size_and_mark_errors() -> None:
    text = render_empty_on_demand(
        [
            {"symbol": "BTCUSDT", "reason": "size_failed"},
            {"symbol": "ETHUSDT", "reason": "mark:ReadTimeout"},
        ]
    )
    assert "BTCUSDT ⛔ ราคาทะลุ stop เดิมแล้ว หรือไม้เล็กเกินไป · รอสัญญาณใหม่" in text
    assert "ETHUSDT อ่านราคาไม่ได้" in text
    assert "size_failed" not in text and "ReadTimeout" not in text


def test_on_demand_requote_caps_loss_at_first_sent(tmp_path: Path) -> None:
    """Mark toward stop grows qty; re-quote keeps loss at or under the first send."""
    conn = open_db(tmp_path / "requote.db")
    now = _ms_bangkok(2026, 10, 28, 10, 0)
    sent_at = _ms_bangkok(2026, 10, 27, 20, 59)
    step = Decimal("1")
    # First send at entry 0.0800, stop 0.0835 → R=0.0035; 1% of 1000 = 10.
    sid = _seed_sent_ada_short(
        conn,
        sent_at_ms=sent_at,
        entry=Decimal("0.0800"),
        stop=Decimal("0.0835"),
    )
    first = get_signal(conn, sid)
    assert first is not None
    first_qty = Decimal(str(first["qty"]))
    first_loss = Decimal(str(first["loss_at_stop"]))
    # Re-size at mark closer to stop: smaller R → larger raw qty.
    raw = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("0.0815"),
        stop=Decimal("0.0835"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert raw is not None
    assert raw.qty > first_qty
    capped, reason = cap_requote_qty(
        raw,
        first_qty=first_qty,
        first_loss=first_loss,
        balance=Decimal("1000"),
    )
    assert reason is None and capped is not None
    expected = floor_to_step(first_loss / raw.r_distance, step)
    # Fee-aware raw may already sit under the first-loss cap; never raise above raw.
    assert capped.qty == min(raw.qty, expected)
    assert capped.qty >= first_qty or capped.loss_at_stop <= first_loss
    assert capped.loss_at_stop <= first_loss

    _seed_analysis(
        conn,
        symbol="ADAUSDT",
        action="short",
        confidence=0.75,
        invalidation=0.0835,
        ts=now - 7 * 3_600_000,
    )
    # Mark moved toward stop (short: mark up), not past chase.
    fake = FakeFutures(
        marks={"ADAUSDT": Decimal("0.0815")},
        steps={"ADAUSDT": step},
    )
    text, _ = render_anything_now(conn, futures=fake, now_ms=now)
    assert "ไอเดียที่ส่งล่าสุด (20:59): เข้า" in text
    assert "stop 0.0835" in text
    assert f"· {first_qty:g}" in text or f"· {int(first_qty)}" in text
    assert "ส่งครั้งแรก:" not in text
    # Sized line uses min(fee-aware raw, first-loss cap); prior line still cites first qty.
    assert f"ขนาด: {fmt_qty_local(min(raw.qty, expected))}" in text
    conn.close()


def test_cap_requote_tighter_stop_grows_qty_within_first_loss() -> None:
    step = Decimal("1")
    balance = Decimal("1000")
    entry = Decimal("1")
    first = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=entry,
        stop=Decimal("0.4"),
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    tight = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=entry,
        stop=Decimal("0.7"),
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert first is not None and tight is not None
    assert tight.r_distance < first.r_distance
    assert tight.qty > first.qty
    capped, reason = cap_requote_qty(
        tight,
        first_qty=first.qty,
        first_loss=first.loss_at_stop,
        balance=balance,
    )
    assert reason is None and capped is not None
    expected = floor_to_step(first.loss_at_stop / tight.r_distance, step)
    assert capped.qty == expected
    assert capped.qty > first.qty
    assert capped.loss_at_stop <= first.loss_at_stop
    assert capped.loss_at_stop == capped.qty * capped.r_distance
    assert capped.entry == tight.entry
    assert capped.stop == tight.stop
    assert capped.target == tight.target


def test_cap_requote_wider_stop_shrinks_qty_within_first_loss() -> None:
    step = Decimal("1")
    balance = Decimal("1000")
    entry = Decimal("1")
    first = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=entry,
        stop=Decimal("0.4"),
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    wide = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=entry,
        stop=Decimal("0.1"),
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert first is not None and wide is not None
    assert wide.r_distance > first.r_distance
    capped, reason = cap_requote_qty(
        wide,
        first_qty=first.qty,
        first_loss=first.loss_at_stop,
        balance=balance,
    )
    assert reason is None and capped is not None
    expected = floor_to_step(first.loss_at_stop / wide.r_distance, step)
    assert capped.qty == expected
    assert capped.qty < first.qty
    assert capped.loss_at_stop <= first.loss_at_stop
    assert capped.loss_at_stop == capped.qty * capped.r_distance


def test_cap_requote_missing_first_loss_keeps_first_qty() -> None:
    step = Decimal("1")
    balance = Decimal("1000")
    entry = Decimal("1")
    first = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=entry,
        stop=Decimal("0.4"),
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    tight = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=entry,
        stop=Decimal("0.7"),
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert first is not None and tight is not None
    assert tight.qty > first.qty
    capped, reason = cap_requote_qty(
        tight,
        first_qty=first.qty,
        first_loss=None,
        balance=balance,
    )
    assert reason is None and capped is not None
    expected = floor_to_step(first.qty, step)
    assert capped.qty == expected
    assert capped.qty < tight.qty
    assert capped.loss_at_stop == capped.qty * tight.r_distance


def test_cap_requote_ada_2026_11_06_uses_first_loss() -> None:
    """ADA 2026-11-06: first loss 0.4624, re-quote R 0.00450182, step 1."""
    step = Decimal("1")
    balance = Decimal("100")
    entry = Decimal("1")
    r = Decimal("0.00450182")
    first_loss = Decimal("0.4624")
    first_qty = Decimal("95")
    sized = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=entry,
        stop=entry - r,
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert sized is not None
    assert sized.r_distance == r
    assert sized.qty > first_qty
    capped, reason = cap_requote_qty(
        sized,
        first_qty=first_qty,
        first_loss=first_loss,
        balance=balance,
    )
    assert reason is None and capped is not None
    expected = floor_to_step(first_loss / r, step)
    assert capped.qty == expected
    assert capped.qty > first_qty
    assert capped.loss_at_stop <= first_loss
    assert capped.loss_at_stop == expected * r
    notional = expected * entry
    uncapped = int(math.ceil(float(notional / balance)))
    assert capped.notional == notional
    assert capped.uncapped_leverage == uncapped
    assert capped.leverage_capped is (uncapped > MAX_LEVERAGE)
    assert capped.leverage == (MAX_LEVERAGE if uncapped > MAX_LEVERAGE else max(1, uncapped))
    assert capped.entry == sized.entry
    assert capped.stop == sized.stop
    assert capped.target == sized.target


def test_risk_and_margin_caps_apply_after_requote_loss_cap() -> None:
    """Qty may grow with a tighter stop; portfolio and margin caps still see that size."""
    step = Decimal("1")
    balance = Decimal("100")
    entry = Decimal("10")
    stop = Decimal("9.95")
    fresh = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=entry,
        stop=stop,
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    eth = size_signal(
        symbol="ETHUSDT",
        side="long",
        entry=entry,
        stop=stop,
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert fresh is not None and eth is not None
    first_qty = Decimal("1")
    first_loss = fresh.loss_at_stop
    capped, reason = cap_requote_qty(fresh, first_qty=first_qty, first_loss=first_loss, balance=balance)
    capped_eth, reason_eth = cap_requote_qty(eth, first_qty=first_qty, first_loss=first_loss, balance=balance)
    assert reason is None and capped is not None
    assert reason_eth is None and capped_eth is not None
    expected = floor_to_step(first_loss / fresh.r_distance, step)
    assert capped.qty == expected
    assert capped.qty > first_qty
    assert capped.loss_at_stop <= first_loss

    budget = balance * (portfolio_risk_cap_pct(Decimal("2")) / Decimal("100"))
    expected_loss = expected * fresh.r_distance
    existing_risk = budget - expected_loss + Decimal("0.01")
    admitted, rejected = admit_signals(
        existing=[ExistingIdea(symbol="ETHUSDT", side="long", risk_usdt=existing_risk)],
        candidates=[SignalCandidate(sized=capped, confidence=0.8, symbol_rank=0)],
        balance=balance,
        max_risk_pct=portfolio_risk_cap_pct(Decimal("2")),
    )
    assert admitted == []
    assert len(rejected) == 1

    kept, dropped = assign_shared_leverage(
        [
            SignalCandidate(sized=capped, confidence=0.9, symbol_rank=0),
            SignalCandidate(sized=capped_eth, confidence=0.7, symbol_rank=1),
        ],
        available_balance=Decimal("20"),
    )
    assert dropped
    assert len(kept) < 2


def fmt_qty_local(value: Decimal) -> str:
    from jarvise_assist.messages import fmt_qty

    return fmt_qty(value)


def test_format_signal_tick_matches_directional_round_level() -> None:
    from jarvise_assist.sizing import round_level_to_tick

    tick = Decimal("0.001")
    stop = Decimal("0.083456")
    # Short stop ceils; short target floors.
    assert round_level_to_tick(stop, tick, side="short", kind="stop") == Decimal("0.084")
    sized = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.0800123"),
        stop=stop,
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    text = format_signal_message(
        sized,
        expires_at_ms=_ms_bangkok(2026, 10, 28, 12, 25),
        balance=Decimal("1000"),
        tick_size=tick,
    )
    rounded_stop = round_level_to_tick(stop, tick, side="short", kind="stop")
    rounded_target = round_level_to_tick(sized.target, tick, side="short", kind="target")
    assert f"Stop: {rounded_stop}" in text
    assert f"เป้าอ้างอิง 2R · ไม่ได้ตั้ง TP · {rounded_target}" in text
    assert "เข้า: 0.080" in text


def test_leverage_warning_and_config_failure_soft(tmp_path: Path) -> None:
    # Tight stop → large notional → leverage > 1.
    sized = size_signal(
        symbol="BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        balance=Decimal("100"),
        risk_pct=Decimal("2"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    assert sized.leverage >= 2
    expires = _ms_bangkok(2026, 10, 28, 12, 25)
    cfg = SymbolAccountConfig(symbol="BTCUSDT", leverage=1, margin_type="CROSSED")
    text = format_signal_message(
        sized,
        expires_at_ms=expires,
        balance=Decimal("100"),
        account_config=cfg,
    )
    assert "บัญชีตั้ง BTCUSDT ไว้ 1x — ต้องเปลี่ยนเป็น" in text
    assert "บัญชีตั้ง BTCUSDT เป็น CROSSED — ต้องเป็น Isolated" in text

    conn = open_db(tmp_path / "lev_fail.db")
    now = _ms_bangkok(2026, 10, 28, 10, 0)
    _seed_analysis(
        conn,
        symbol="ADAUSDT",
        action="short",
        confidence=0.75,
        invalidation=0.42,
        ts=now - 7 * 3_600_000,
    )
    fake = FakeFutures(
        marks={"ADAUSDT": Decimal("0.40")},
        steps={"ADAUSDT": Decimal("1")},
        symbol_config_error=RuntimeError("boom"),
    )
    text2, _ = render_anything_now(conn, futures=fake, now_ms=now)
    assert "ADAUSDT" in text2
    assert "บัญชีตั้ง" not in text2
    conn.close()


def test_cap_requote_floors_to_zero_fails_closed() -> None:
    """Usable first_loss that floors to 0 does not fall back to first_qty."""
    step = Decimal("1")
    fresh = size_signal(
        symbol="DOGEUSDT",
        side="long",
        entry=Decimal("1"),
        stop=Decimal("0"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert fresh is not None
    # R = 1; first_loss 0.01 floors to 0 lots even with a usable first_qty.
    capped, reason = cap_requote_qty(
        fresh,
        first_qty=Decimal("10"),
        first_loss=Decimal("0.01"),
        balance=Decimal("1000"),
    )
    assert capped is None
    assert reason == "requote_cap_zero"


@pytest.mark.parametrize(
    "first_qty,first_loss",
    [
        (Decimal("0"), Decimal("0")),
        (Decimal("-1"), Decimal("-2")),
        (Decimal("NaN"), Decimal("NaN")),
        (Decimal("Infinity"), Decimal("Infinity")),
        (None, None),
        (Decimal("0"), None),
        (None, Decimal("0")),
    ],
)
def test_cap_requote_unusable_baselines_fail_closed(
    first_qty: Decimal | None,
    first_loss: Decimal | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fresh = size_signal(
        symbol="DOGEUSDT",
        side="long",
        entry=Decimal("1"),
        stop=Decimal("0.5"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert fresh is not None
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.sizing"):
        capped, reason = cap_requote_qty(
            fresh,
            first_qty=first_qty,
            first_loss=first_loss,
            balance=Decimal("1000"),
        )
    assert capped is None
    assert reason == "requote_no_baseline"
    assert any(
        "requote_no_baseline" in r.getMessage() and "DOGEUSDT" in r.getMessage() for r in caplog.records
    )


def test_cap_requote_zero_loss_falls_back_to_first_qty() -> None:
    step = Decimal("1")
    fresh = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=Decimal("1"),
        stop=Decimal("0.7"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert fresh is not None
    first_qty = Decimal("5")
    assert fresh.qty > first_qty
    capped, reason = cap_requote_qty(
        fresh,
        first_qty=first_qty,
        first_loss=Decimal("0"),
        balance=Decimal("1000"),
    )
    assert reason is None and capped is not None
    assert capped.qty == floor_to_step(first_qty, step)
    assert capped.qty <= fresh.qty


def test_cap_requote_nan_loss_falls_back_to_first_qty() -> None:
    step = Decimal("1")
    fresh = size_signal(
        symbol="ADAUSDT",
        side="long",
        entry=Decimal("1"),
        stop=Decimal("0.7"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=step,
    )
    assert fresh is not None
    first_qty = Decimal("8")
    capped, reason = cap_requote_qty(
        fresh,
        first_qty=first_qty,
        first_loss=Decimal("NaN"),
        balance=Decimal("1000"),
    )
    assert reason is None and capped is not None
    assert capped.qty == floor_to_step(first_qty, step)
    assert capped.qty <= fresh.qty


def test_morning_expires_on_requote_cap_zero(tmp_path: Path) -> None:
    from dataclasses import replace

    conn = open_db(tmp_path / "morning_cap0.db")
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    morning = _ms_bangkok(2026, 10, 27, 8, 20)
    bar = _ms_bangkok(2026, 10, 27, 3, 0)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.083,
        ts=bar,
    )
    first = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.08"),
        stop=Decimal("0.083"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert first is not None
    # Loss floors to 0 on R=0.003 with step 1; qty stays positive so DB NOT NULL holds.
    held = replace(first, qty=Decimal("10"), notional=Decimal("0.8"), loss_at_stop=Decimal("0.001"))
    sid = insert_signal(
        conn,
        held,
        status="held",
        created_at_ms=night,
        expires_at_ms=next_assist_run_ms(night),
    )
    fake = FakeFutures(
        marks={"DOGEUSDT": Decimal("0.08")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    sent: list[str] = []
    p = run_assist_morning(conn, futures=fake, now_ms_value=morning, send=lambda t: sent.append(t) or True)
    assert sid in p["expired"]
    assert sent == []
    conn.close()


def test_morning_expires_when_requote_under_min_notional(tmp_path: Path) -> None:
    from dataclasses import replace

    conn = open_db(tmp_path / "morning_cap_min.db")
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    morning = _ms_bangkok(2026, 10, 27, 8, 20)
    bar = _ms_bangkok(2026, 10, 27, 3, 0)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.083,
        ts=bar,
    )
    first = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.08"),
        stop=Decimal("0.083"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert first is not None
    # Cap leaves qty=1 (notional 0.08) under min_notional 5; fresh size alone clears the min.
    held = replace(first, qty=Decimal("100"), notional=Decimal("8"), loss_at_stop=Decimal("0.003"))
    sid = insert_signal(
        conn,
        held,
        status="held",
        created_at_ms=night,
        expires_at_ms=next_assist_run_ms(night),
    )
    fake = FakeFutures(
        marks={"DOGEUSDT": Decimal("0.08")},
        steps={"DOGEUSDT": Decimal("1")},
        min_notional={"DOGEUSDT": Decimal("5")},
    )
    sent: list[str] = []
    p = run_assist_morning(conn, futures=fake, now_ms_value=morning, send=lambda t: sent.append(t) or True)
    assert sid in p["expired"]
    assert sent == []
    conn.close()


def test_on_demand_requote_below_min_notional_reason_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "ondemand_min.db")
    now = _ms_bangkok(2026, 10, 28, 10, 0)
    sent_at = _ms_bangkok(2026, 10, 27, 20, 59)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.75,
        invalidation=0.083,
        ts=now - 7 * 3_600_000,
    )
    first = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.08"),
        stop=Decimal("0.083"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert first is not None
    first = replace(first, qty=Decimal("100"), notional=Decimal("8"), loss_at_stop=Decimal("0.003"))
    insert_signal(
        conn,
        first,
        status="sent",
        created_at_ms=sent_at,
        expires_at_ms=next_assist_run_ms(sent_at),
        sent_at_ms=sent_at,
    )
    fake = FakeFutures(
        marks={"DOGEUSDT": Decimal("0.08")},
        steps={"DOGEUSDT": Decimal("1")},
        min_notional={"DOGEUSDT": Decimal("5")},
    )
    text, markup = render_anything_now(conn, futures=fake, now_ms=now)
    assert "DOGEUSDT ไม้เล็กกว่าขั้นต่ำ" in text
    assert "ขนาด:" not in text
    assert markup is None or "ec:DOGEUSDT" not in json.dumps(markup)
    conn.close()


def test_on_demand_requote_cap_zero_reason_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "ondemand_cap0.db")
    now = _ms_bangkok(2026, 10, 28, 10, 0)
    sent_at = _ms_bangkok(2026, 10, 27, 20, 59)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.75,
        invalidation=0.083,
        ts=now - 7 * 3_600_000,
    )
    first = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.08"),
        stop=Decimal("0.083"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert first is not None
    first = replace(first, qty=Decimal("10"), notional=Decimal("0.8"), loss_at_stop=Decimal("0.001"))
    insert_signal(
        conn,
        first,
        status="sent",
        created_at_ms=sent_at,
        expires_at_ms=next_assist_run_ms(sent_at),
        sent_at_ms=sent_at,
    )
    fake = FakeFutures(
        marks={"DOGEUSDT": Decimal("0.08")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    text, markup = render_anything_now(conn, futures=fake, now_ms=now)
    assert "DOGEUSDT จำกัดตามไอเดียแรกแล้วขนาดเหลือ 0 — ไม่ส่ง" in text
    assert "ขนาด:" not in text
    assert markup is None or "ec:DOGEUSDT" not in json.dumps(markup)
    conn.close()


def test_scan_sizes_on_rounded_stop(tmp_path: Path) -> None:
    """Daytime scan sizes qty on the outward-rounded stop, not the raw invalidation."""
    conn = open_db(tmp_path / "scan_round.db")
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=100.4,
        ts=day - 60_000,
    )
    balance = Decimal("1000")
    risk_pct = Decimal("1")
    entry = Decimal("100")
    tick = Decimal("1")
    fake = FakeFutures(
        balance=balance,
        marks={"DOGEUSDT": entry},
        steps={"DOGEUSDT": Decimal("1")},
        ticks={"DOGEUSDT": tick},
    )
    sent: list[str] = []
    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    assert payload.get("ok") is True
    created = payload.get("created") or []
    doge = [c for c in created if c.get("symbol") == "DOGEUSDT"]
    assert doge
    row = get_signal(conn, doge[0]["id"])
    assert row is not None
    rounded_stop = Decimal("101")
    loss = Decimal(str(row["loss_at_stop"]))
    qty = Decimal(str(row["qty"]))
    assert Decimal(str(row["stop"])) == rounded_stop
    assert loss == qty * abs(entry - rounded_stop)
    assert loss <= balance * (risk_pct / Decimal("100"))
    # Counterfactual: sizing on the unrounded stop would overshoot the risk budget at the rounded R.
    unrounded = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=entry,
        stop=Decimal("100.4"),
        balance=balance,
        risk_pct=risk_pct,
        step_size=Decimal("1"),
    )
    assert unrounded is not None
    assert unrounded.qty * abs(entry - rounded_stop) > balance * (risk_pct / Decimal("100"))
    assert any("Stop: 101" in t for t in sent)
    conn.close()


class _NoSymbolFilters:
    """Delegates to FakeFutures but has no symbol_filters attribute (hasattr is False)."""

    def __init__(self, inner: FakeFutures) -> None:
        object.__setattr__(self, "_inner", inner)

    def __getattr__(self, name: str) -> Any:
        if name == "symbol_filters":
            raise AttributeError(name)
        return getattr(self._inner, name)


def test_scan_fallback_tick_zero_leaves_stop(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "scan_fb.db")
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    raw_stop = Decimal("0.078443")
    entry = Decimal("0.076")
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=float(raw_stop),
        ts=day - 60_000,
    )
    inner = FakeFutures(
        marks={"DOGEUSDT": entry},
        steps={"DOGEUSDT": Decimal("1")},
        ticks={"DOGEUSDT": Decimal("0.01")},  # ignored: wrapper has no symbol_filters
    )
    fake = _NoSymbolFilters(inner)
    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda _t: True)
    created = [c for c in (payload.get("created") or []) if c.get("symbol") == "DOGEUSDT"]
    assert created
    row = get_signal(conn, created[0]["id"])
    assert row is not None
    assert Decimal(str(row["stop"])) == raw_stop
    conn.close()


def test_morning_fallback_tick_zero_leaves_stop(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "morning_fb.db")
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    morning = _ms_bangkok(2026, 10, 27, 8, 20)
    bar = _ms_bangkok(2026, 10, 27, 3, 0)
    raw_stop = Decimal("0.078443")
    entry = Decimal("0.076")
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=float(raw_stop),
        ts=bar,
    )
    first = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=entry,
        stop=raw_stop,
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert first is not None
    sid = insert_signal(
        conn,
        first,
        status="held",
        created_at_ms=night,
        expires_at_ms=next_assist_run_ms(night),
    )
    inner = FakeFutures(
        marks={"DOGEUSDT": entry},
        steps={"DOGEUSDT": Decimal("1")},
        ticks={"DOGEUSDT": Decimal("0.01")},
    )
    fake = _NoSymbolFilters(inner)
    sent: list[str] = []
    payload = run_assist_morning(
        conn, futures=fake, now_ms_value=morning, send=lambda t: sent.append(t) or True
    )
    assert sid in (payload.get("sent") or [])
    assert sid not in (payload.get("expired") or [])
    row = get_signal(conn, sid)
    assert row is not None
    assert row["status"] == "sent"
    assert Decimal(str(row["stop"])) == raw_stop
    conn.close()


@pytest.mark.parametrize("side,expected_stop", [("long", "0.07844"), ("short", "0.07845")])
def test_scan_tick_rounds_stop_to_card_and_row(tmp_path: Path, side: str, expected_stop: str) -> None:
    conn = open_db(tmp_path / f"scan_tick_{side}.db")
    day = _ms_bangkok(2026, 10, 27, 12, 25)
    raw_stop = Decimal("0.078443")
    tick = Decimal("0.00001")
    expected = Decimal(expected_stop)
    assert round_level_to_tick(raw_stop, tick, side=side, kind="stop") == expected
    entry = Decimal("0.080") if side == "long" else Decimal("0.076")
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action=side,
        confidence=0.72,
        invalidation=float(raw_stop),
        ts=day - 60_000,
    )
    fake = FakeFutures(
        marks={"DOGEUSDT": entry},
        steps={"DOGEUSDT": Decimal("1")},
        ticks={"DOGEUSDT": tick},
    )
    sent: list[str] = []
    payload = run_assist_signals(conn, futures=fake, now_ms_value=day, send=lambda t: sent.append(t) or True)
    created = [c for c in (payload.get("created") or []) if c.get("symbol") == "DOGEUSDT"]
    assert created
    row = get_signal(conn, created[0]["id"])
    assert row is not None
    stored = Decimal(str(row["stop"]))
    assert stored == expected
    assert any(f"Stop: {expected_stop}" in t for t in sent)
    conn.close()


@pytest.mark.parametrize("side,expected_stop", [("long", "0.07844"), ("short", "0.07845")])
def test_morning_tick_rounds_stop_to_card_signal_and_track(
    tmp_path: Path, side: str, expected_stop: str
) -> None:
    conn = open_db(tmp_path / f"morning_tick_{side}.db")
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    morning = _ms_bangkok(2026, 10, 27, 8, 20)
    bar = _ms_bangkok(2026, 10, 27, 3, 0)
    raw_stop = Decimal("0.078443")
    tick = Decimal("0.00001")
    expected = Decimal(expected_stop)
    entry = Decimal("0.080") if side == "long" else Decimal("0.076")
    # Held stop already on-grid so chase uses a safe prior level; morning re-sizes on analysis stop.
    held_stop = Decimal("0.07844") if side == "long" else Decimal("0.07845")
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action=side,
        confidence=0.72,
        invalidation=float(raw_stop),
        ts=bar,
    )
    first = size_signal(
        symbol="DOGEUSDT",
        side=side,
        entry=entry,
        stop=held_stop,
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert first is not None
    sid = insert_signal(
        conn,
        first,
        status="held",
        created_at_ms=night,
        expires_at_ms=next_assist_run_ms(night),
    )
    fake = FakeFutures(
        marks={"DOGEUSDT": entry},
        steps={"DOGEUSDT": Decimal("1")},
        ticks={"DOGEUSDT": tick},
    )
    sent: list[str] = []
    payload = run_assist_morning(
        conn, futures=fake, now_ms_value=morning, send=lambda t: sent.append(t) or True
    )
    assert sid not in (payload.get("expired") or [])
    row = get_signal(conn, sid)
    assert row is not None
    assert row["status"] == "sent"
    assert Decimal(str(row["stop"])) == expected
    track = conn.execute(
        "SELECT stop, sent_at_ms, kind FROM assist_track WHERE signal_id=?",
        (sid,),
    ).fetchone()
    assert track is not None
    assert Decimal(str(track[0])) == expected
    assert track[2] == "sent"
    assert any(f"Stop: {expected_stop}" in t for t in sent)
    conn.close()


def test_on_demand_requote_no_baseline_reason_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "ondemand_nobase.db")
    now = _ms_bangkok(2026, 10, 28, 10, 0)
    sent_at = _ms_bangkok(2026, 10, 27, 20, 59)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.75,
        invalidation=0.083,
        ts=now - 7 * 3_600_000,
    )
    first = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.08"),
        stop=Decimal("0.083"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert first is not None
    first = replace(first, qty=Decimal("0"), notional=Decimal("0"), loss_at_stop=Decimal("0"))
    insert_signal(
        conn,
        first,
        status="sent",
        created_at_ms=sent_at,
        expires_at_ms=next_assist_run_ms(sent_at),
        sent_at_ms=sent_at,
    )
    fake = FakeFutures(
        marks={"DOGEUSDT": Decimal("0.08")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    text, markup = render_anything_now(conn, futures=fake, now_ms=now)
    assert "DOGEUSDT ไม่มีขนาดอ้างอิงจากไอเดียแรก" in text
    assert "ขนาด:" not in text
    assert markup is None or "ec:DOGEUSDT" not in json.dumps(markup)
    conn.close()


def test_short_breakeven_exact_half_r_tick() -> None:
    entry = Decimal("0.1673")
    initial = Decimal("0.1748")
    tick = Decimal("0.0001")
    entry_ms = 1_700_000_000_000
    now = entry_ms + 3_600_000

    def advice(low: str) -> tuple[Decimal, str] | None:
        return current_trail_advice(
            side="short",
            entry=entry,
            initial_stop=initial,
            candles_1h=[
                {
                    "timestamp": entry_ms,
                    "open": "0.1673",
                    "high": "0.1680",
                    "low": low,
                    "close": low,
                }
            ],
            entry_time_ms=entry_ms,
            now_ms=now,
            tick=tick,
            symbol="ADAUSDT",
        )

    hit = advice("0.16355")
    assert hit == (Decimal("0.1670"), "breakeven")
    assert advice("0.16356") is None


def _exchange_stop_case(tmp_path: Path, *, stop_px: str, name: str) -> list[str]:
    conn = open_db(tmp_path / f"{name}.db")
    day = _ms_bangkok(2026, 11, 14, 14, 0)
    entry_time = day - 2 * 3_600_000
    upsert_watch_position(
        conn,
        {
            "symbol": "DOGEUSDT",
            "position_side": "BOTH",
            "side": "short",
            "entry": 0.1673,
            "qty": 100.0,
            "in_universe": 1,
            "signal_id": None,
            "initial_stop": 0.1748,
            "initial_stop_source": "signal",
            "entry_time_ms": entry_time,
            "no_stop_latched": 0,
            "last_seen_ms": entry_time,
            "closed_at_ms": None,
        },
    )
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "DOGEUSDT",
                "timestamp": entry_time,
                "timeframe": "1h",
                "open": 0.1673,
                "high": 0.1680,
                "low": 0.16355,
                "close": 0.1640,
                "volume": 1.0,
            }
        ],
    )
    pos = FuturesPosition(
        symbol="DOGEUSDT",
        position_side="BOTH",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.1673"),
        mark_price=Decimal("0.164"),
        update_time_ms=entry_time,
    )
    fake = FakeFutures(
        positions=[pos],
        orders=[
            {
                "symbol": "DOGEUSDT",
                "side": "BUY",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": stop_px,
                "origQty": "100",
                "clientAlgoId": "owner-stop",
            }
        ],
        ticks={"DOGEUSDT": Decimal("0.0001")},
        steps={"DOGEUSDT": Decimal("1")},
        marks={"DOGEUSDT": Decimal("0.164")},
    )
    sent: list[str] = []
    run_assist_watch(conn, futures=fake, now_ms_value=day, send=lambda text, **_k: sent.append(text) or True)
    conn.close()
    return [text for text in sent if "ปุ่มหมดอายุ" in text]


def test_move_stop_respects_tighter_exchange_stop(tmp_path: Path) -> None:
    wider = _exchange_stop_case(tmp_path, stop_px="0.1676", name="wider")
    assert len(wider) == 1
    assert "stop 0.1676 → 0.1670" in wider[0]
    tighter = _exchange_stop_case(tmp_path, stop_px="0.1668", name="tighter")
    assert tighter == []
