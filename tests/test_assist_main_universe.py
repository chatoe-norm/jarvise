"""Main assist reads the active paper_liquid universe instead of hardcoded coins."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.futures import FuturesPosition
from jarvise_assist.pause import evaluate_pause
from jarvise_assist.signals import build_existing_ideas, scan_signal_candidates
from jarvise_assist.sizing import expected_analysis_bar_ms
from jarvise_assist.store import upsert_watch_position
from jarvise_assist.watch import run_assist_watch
from jarvise_ingest.db import open_db, record_membership, upsert_analysis_output
from jarvise_ingest.universe import PAPER_LIQUID

BANGKOK = timezone(timedelta(hours=7), name="Asia/Bangkok")
LISTED_AT = 1_609_459_200_000  # 2021-01-01 UTC
ACTIVE = (
    "BTCUSDT",
    "DOGEUSDT",
    "ETHUSDT",
    "HYPEUSDT",
    "LTCUSDT",
    "NEARUSDT",
    "ONDOUSDT",
    "SOLUSDT",
    "UNIUSDT",
    "ZECUSDT",
)
DELISTED = ("BNBUSDT", "ADAUSDT", "XRPUSDT")


def _ms_bangkok(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    dt = datetime(year, month, day, hour, minute, tzinfo=BANGKOK)
    return int(dt.timestamp() * 1000)


def _seed_main_universe(conn: Any, *, delist_at_ms: int) -> None:
    for symbol in ACTIVE:
        record_membership(
            conn,
            universe_id=PAPER_LIQUID,
            symbol=symbol,
            asset_class="crypto",
            listed_at=LISTED_AT,
        )
    for symbol in DELISTED:
        record_membership(
            conn,
            universe_id=PAPER_LIQUID,
            symbol=symbol,
            asset_class="crypto",
            listed_at=LISTED_AT,
            delisted_at=delist_at_ms,
        )


def _seed_analysis(conn: Any, *, symbol: str, ts: int) -> None:
    upsert_analysis_output(
        conn,
        {
            "analysis_id": f"{symbol}-{ts}",
            "timestamp": ts,
            "symbol": symbol,
            "timeframe": "4h",
            "regime_state": "trend_up",
            "confidence_score": 0.75,
            "action": "long",
            "invalidation_price": 90.0,
            "size_pct_equity": 1.0,
            "thesis": "test",
        },
    )
    conn.commit()


class _FakeFutures:
    def __init__(
        self,
        *,
        balance: Decimal = Decimal("1000"),
        marks: dict[str, Decimal] | None = None,
        positions: list[FuturesPosition] | None = None,
        income: list[dict[str, Any]] | None = None,
    ) -> None:
        self.balance = balance
        self.marks = marks or {}
        self.positions = list(positions or [])
        self.income = list(income or [])

    def assert_key_safe(self) -> dict[str, Any]:
        return {"ok_for_assist": True}

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self.balance, self.balance

    def usdt_wallet_balance(self) -> Decimal:
        return self.balance

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        if symbol:
            return [p for p in self.positions if p.symbol == symbol]
        return list(self.positions)

    def mark_price(self, symbol: str) -> Decimal:
        return self.marks.get(symbol.upper(), Decimal("100"))

    def step_size(self, symbol: str) -> Decimal:
        return Decimal("0.001")

    def symbol_filters(self, symbol: str) -> Any:
        from jarvise_assist.futures import SymbolFilters

        return SymbolFilters(
            step_size=Decimal("0.001"),
            min_qty=Decimal("0"),
            min_notional=Decimal("0"),
            tick_size=Decimal("0.01"),
        )

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return []

    def open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return []

    def open_algo_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return []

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


@pytest.fixture(autouse=True)
def _clear_universe_cache() -> Any:
    try:
        from jarvise_assist.main_universe import clear_main_assist_symbols_cache
    except ImportError:
        yield
        return
    clear_main_assist_symbols_cache()
    yield
    clear_main_assist_symbols_cache()


def test_main_assist_symbols_reads_active_paper_liquid(tmp_path: Path) -> None:
    from jarvise_assist.main_universe import main_assist_symbols

    conn = open_db(tmp_path / "universe.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    got = main_assist_symbols(conn, now_ms=now)
    assert set(got) == set(ACTIVE)
    assert "BNBUSDT" not in got
    assert "HYPEUSDT" in got
    conn.close()


def test_main_assist_symbols_falls_back_when_empty(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from jarvise_assist.main_universe import main_assist_symbols

    conn = open_db(tmp_path / "empty.db")
    with caplog.at_level(logging.WARNING):
        got = main_assist_symbols(conn)
    assert got == ASSIST_SYMBOLS
    assert any("main assist universe" in rec.message.lower() for rec in caplog.records)
    conn.close()


def test_main_assist_symbols_falls_back_when_read_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from jarvise_assist.main_universe import main_assist_symbols

    conn = open_db(tmp_path / "broken.db")
    conn.execute("DROP TABLE universe_membership")
    conn.commit()
    with caplog.at_level(logging.WARNING):
        got = main_assist_symbols(conn)
    assert got == ASSIST_SYMBOLS
    assert any("main assist universe" in rec.message.lower() for rec in caplog.records)
    conn.close()


def test_scan_includes_new_coin_and_skips_delisted(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "scan.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    bar = expected_analysis_bar_ms(now)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="HYPEUSDT", ts=bar)
    _seed_analysis(conn, symbol="BNBUSDT", ts=bar)
    fake = _FakeFutures(marks={"HYPEUSDT": Decimal("100"), "BNBUSDT": Decimal("100")})
    result = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False)
    scanned = {c.sized.symbol for c in result["candidates"]} | {
        str(row["symbol"]) for row in result["skipped"]
    }
    assert "HYPEUSDT" in scanned
    assert "BNBUSDT" not in scanned
    assert any(c.sized.symbol == "HYPEUSDT" for c in result["candidates"])
    conn.close()


def test_watch_covers_open_main_position_on_delisted_coin(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "watch.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    conn.execute(
        "UPDATE universe_membership SET delisted_at=? WHERE universe_id=? AND symbol=?",
        (now - 1, PAPER_LIQUID, "HYPEUSDT"),
    )
    conn.commit()
    upsert_watch_position(
        conn,
        {
            "symbol": "HYPEUSDT",
            "position_side": "BOTH",
            "side": "long",
            "entry": 100.0,
            "qty": 1.0,
            "in_universe": 1,
            "signal_id": None,
            "initial_stop": 90.0,
            "initial_stop_source": "signal",
            "entry_time_ms": now - 3_600_000,
            "no_stop_latched": 0,
            "last_seen_ms": now - 60_000,
            "closed_at_ms": None,
        },
    )
    pos = FuturesPosition(
        symbol="HYPEUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    payload = run_assist_watch(
        conn,
        futures=_FakeFutures(positions=[pos], marks={"HYPEUSDT": Decimal("100")}),
        now_ms_value=now,
        send=lambda _t: True,
    )
    assert not any(a.get("action") == "outside_universe" for a in payload["actions"])
    conn.close()


def test_open_cap_counts_new_universe_coin(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "cap.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    pos = FuturesPosition(
        symbol="HYPEUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    ideas = build_existing_ideas(
        conn,
        positions=[pos],
        orders=[],
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        now_ms=now,
    )
    assert [idea.symbol for idea in ideas] == ["HYPEUSDT"]
    conn.close()


def test_streak_pause_counts_new_universe_coins(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "pause.db")
    now = _ms_bangkok(2026, 12, 1, 15, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    income = [
        {"symbol": "HYPEUSDT", "incomeType": "REALIZED_PNL", "income": "-5", "time": now - 3000},
        {"symbol": "NEARUSDT", "incomeType": "REALIZED_PNL", "income": "-4", "time": now - 2000},
        {"symbol": "ONDOUSDT", "incomeType": "REALIZED_PNL", "income": "-3", "time": now - 1000},
    ]
    result = evaluate_pause(
        conn,
        futures=_FakeFutures(balance=Decimal("1000"), income=income),
        now_ms=now,
        send=lambda _t: True,
    )
    assert result["paused"] is True
    assert result["reason"] == "streak"
    conn.close()
