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
from jarvise_assist.signals import build_existing_ideas, run_assist_morning, scan_signal_candidates
from jarvise_assist.sizing import expected_analysis_bar_ms, size_signal
from jarvise_assist.store import (
    get_signal,
    get_watch_position,
    insert_exec_intent,
    insert_signal,
    upsert_watch_position,
    write_settings,
)
from jarvise_assist.watch import run_assist_watch
from jarvise_ingest.db import open_db, record_membership, upsert_analysis_output
from jarvise_ingest.universe import PAPER_CORE, PAPER_LIQUID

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
        orders: list[dict[str, Any]] | None = None,
    ) -> None:
        self.balance = balance
        self.marks = marks or {}
        self.positions = list(positions or [])
        self.income = list(income or [])
        self.orders = list(orders or [])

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

    def open_symbols(self) -> set[str]:
        return {p.symbol for p in self.positions}

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        if symbol:
            return [o for o in self.orders if str(o.get("symbol") or "").upper() == symbol.upper()]
        return list(self.orders)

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
def _clear_universe_cache(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("JARVISE_PAPER_UNIVERSE", PAPER_LIQUID)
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


def test_main_assist_symbols_unavailable_when_empty(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from jarvise_assist.main_universe import main_assist_symbols, main_universe_unavailable

    conn = open_db(tmp_path / "empty.db")
    with caplog.at_level(logging.WARNING):
        got = main_assist_symbols(conn)
        unavailable = main_universe_unavailable(conn)
    assert got == ()
    assert unavailable is True
    assert any("main assist universe unavailable" in rec.message.lower() for rec in caplog.records)
    conn.close()


def test_main_assist_symbols_unavailable_when_read_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from jarvise_assist.main_universe import main_assist_symbols, main_universe_unavailable

    conn = open_db(tmp_path / "broken.db")
    conn.execute("DROP TABLE universe_membership")
    conn.commit()
    with caplog.at_level(logging.WARNING):
        got = main_assist_symbols(conn)
        unavailable = main_universe_unavailable(conn)
    assert got == ()
    assert unavailable is True
    assert any("main assist universe unavailable" in rec.message.lower() for rec in caplog.records)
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


def test_main_assist_symbols_follows_paper_universe_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.main_universe import clear_main_assist_symbols_cache, main_assist_symbols

    conn = open_db(tmp_path / "env.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    record_membership(
        conn,
        universe_id=PAPER_CORE,
        symbol="BTCUSDT",
        asset_class="crypto",
        listed_at=LISTED_AT,
    )
    _seed_main_universe(conn, delist_at_ms=now - 1)
    monkeypatch.setenv("JARVISE_PAPER_UNIVERSE", PAPER_CORE)
    clear_main_assist_symbols_cache()
    got = main_assist_symbols(conn, now_ms=now)
    assert got == ("BTCUSDT",)
    assert "HYPEUSDT" not in got
    conn.close()


def test_real_trade_sync_fetches_new_main_and_open_or_recent_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.real_trades import build_real_rows

    conn = open_db(tmp_path / "sync.db")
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
    upsert_watch_position(
        conn,
        {
            "symbol": "NEARUSDT",
            "position_side": "BOTH",
            "side": "long",
            "entry": 10.0,
            "qty": 1.0,
            "in_universe": 1,
            "signal_id": None,
            "initial_stop": 9.0,
            "initial_stop_source": "signal",
            "entry_time_ms": now - 7_200_000,
            "no_stop_latched": 0,
            "last_seen_ms": now - 120_000,
            "closed_at_ms": now - 60_000,
        },
    )
    conn.execute(
        "UPDATE universe_membership SET delisted_at=? WHERE universe_id=? AND symbol=?",
        (now - 1, PAPER_LIQUID, "NEARUSDT"),
    )
    conn.commit()
    fetched: list[str] = []

    def _orders(_client: Any, symbol: str, **_k: Any) -> list[dict[str, Any]]:
        fetched.append(symbol)
        return []

    def _trades(_client: Any, symbol: str, **_k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr("jarvise_assist.real_trades.fetch_all_orders", _orders)
    monkeypatch.setattr("jarvise_assist.real_trades.fetch_all_user_trades", _trades)
    build_real_rows(conn, object(), since_ms=now - 86_400_000, until_ms=now)
    assert "DOGEUSDT" in fetched
    assert "HYPEUSDT" in fetched
    assert "NEARUSDT" in fetched
    assert "BNBUSDT" in fetched
    watch_ltc = conn.execute(
        "SELECT 1 FROM assist_watch_position WHERE symbol=?",
        ("LTCUSDT",),
    ).fetchone()
    assert watch_ltc is None
    assert "LTCUSDT" in fetched

    income_fetched: list[str] = []

    def _income(_client: Any, *, symbol: str, **_k: Any) -> list[dict[str, Any]]:
        income_fetched.append(symbol)
        return []

    monkeypatch.setattr("jarvise_assist.real_trades.fetch_income_range", _income)
    from jarvise_assist.real_trades import build_income_reconcile

    build_income_reconcile(
        object(),
        [],
        since_ms=now - 86_400_000,
        until_ms=now,
        conn=conn,
    )
    assert "HYPEUSDT" in income_fetched
    assert "BNBUSDT" in income_fetched
    assert "LTCUSDT" in income_fetched
    conn.close()


def test_weekly_income_counts_new_main_coin(tmp_path: Path) -> None:
    from jarvise_assist.weekly import summarize_income

    conn = open_db(tmp_path / "weekly.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    income = [
        {
            "symbol": "HYPEUSDT",
            "incomeType": "REALIZED_PNL",
            "income": "-7",
            "time": now - 1000,
        },
        {
            "symbol": "AAAUSDT",
            "incomeType": "REALIZED_PNL",
            "income": "3",
            "time": now - 500,
        },
    ]
    real = summarize_income(income, conn=conn, now_ms=now)
    assert real["realized_pnl"] == -7.0
    assert real["universe_usdt"] == -7.0
    assert real["other_usdt"] == 3.0
    conn.close()


def test_streak_pause_counts_delisted_main_closes(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "pause-delist.db")
    now = _ms_bangkok(2026, 12, 1, 15, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    for symbol in ("HYPEUSDT", "NEARUSDT", "ONDOUSDT"):
        conn.execute(
            "UPDATE universe_membership SET delisted_at=? WHERE universe_id=? AND symbol=?",
            (now - 1, PAPER_LIQUID, symbol),
        )
    conn.commit()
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


def test_open_cap_counts_delisted_main_position(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "cap-delist.db")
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


def test_evaluator_main_open_count_includes_new_and_delisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_review.evaluator_inputs import _main_open_count

    conn = open_db(tmp_path / "eval-cap.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    conn.execute(
        "UPDATE universe_membership SET delisted_at=? WHERE universe_id=? AND symbol=?",
        (now - 1, PAPER_LIQUID, "NEARUSDT"),
    )
    conn.commit()
    upsert_watch_position(
        conn,
        {
            "symbol": "NEARUSDT",
            "position_side": "BOTH",
            "side": "long",
            "entry": 10.0,
            "qty": 1.0,
            "in_universe": 1,
            "signal_id": None,
            "initial_stop": 9.0,
            "initial_stop_source": "signal",
            "entry_time_ms": now - 3_600_000,
            "no_stop_latched": 0,
            "last_seen_ms": now - 60_000,
            "closed_at_ms": None,
        },
    )

    class _Pos:
        def __init__(self, symbol: str) -> None:
            self.symbol = symbol
            self.side = "long"
            self.position_side = "BOTH"

    count = _main_open_count(
        [_Pos("HYPEUSDT"), _Pos("NEARUSDT"), _Pos("PAXGUSDT")],
        tagged=frozenset(),
        proven_quick=frozenset(),
        unfilled_quick=frozenset(),
        conn=conn,
        now_ms=now,
    )
    assert count == 2
    conn.close()


def _entry_preview() -> dict[str, Any]:
    return {
        "qty": "1",
        "stop": "90",
        "target": "120",
        "leverage": 1,
        "entry": "100",
        "loss_at_stop": "10",
        "r_distance": "10",
    }


def _held_long(conn: Any, *, symbol: str, now: int) -> str:
    sized = size_signal(
        symbol=symbol,
        side="long",
        entry=Decimal("100"),
        stop=Decimal("90"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    return insert_signal(
        conn,
        sized,
        status="held",
        created_at_ms=now - 3_600_000,
        expires_at_ms=now + 3_600_000,
    )


def test_ey_confirm_allows_eligible_ltc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_assist.execute import _confirm_guards_entry

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    conn = open_db(tmp_path / "ey-ltc.db")
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    bar = expected_analysis_bar_ms(now)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="LTCUSDT", ts=bar)
    preview = _entry_preview()
    intent_id = insert_exec_intent(
        conn,
        kind="entry",
        symbol="LTCUSDT",
        side="long",
        preview=preview,
        created_at_ms=now,
        expires_at_ms=now + 120_000,
    )
    intent = {
        "id": intent_id,
        "symbol": "LTCUSDT",
        "side": "long",
        "expires_at_ms": now + 120_000,
        "preview": preview,
    }
    guard = _confirm_guards_entry(
        conn,
        intent,
        _FakeFutures(marks={"LTCUSDT": Decimal("100")}),
        now_ms_value=now + 2_000,
    )
    assert guard is None
    conn.close()


def test_ey_confirm_refuses_symbol_removed_from_main_universe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.execute import _confirm_guards_entry, _reason_th
    from jarvise_assist.main_universe import main_assist_symbols

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    conn = open_db(tmp_path / "ey.db")
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    bar = expected_analysis_bar_ms(now)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="SOLUSDT", ts=bar)
    preview = _entry_preview()
    intent_id = insert_exec_intent(
        conn,
        kind="entry",
        symbol="SOLUSDT",
        side="long",
        preview=preview,
        created_at_ms=now,
        expires_at_ms=now + 120_000,
    )
    primed = main_assist_symbols(conn, now_ms=now)
    assert "SOLUSDT" in primed
    conn.execute(
        "UPDATE universe_membership SET delisted_at=? WHERE universe_id=? AND symbol=?",
        (now + 1, PAPER_LIQUID, "SOLUSDT"),
    )
    conn.commit()
    intent = {
        "id": intent_id,
        "symbol": "SOLUSDT",
        "side": "long",
        "expires_at_ms": now + 120_000,
        "preview": preview,
    }
    guard = _confirm_guards_entry(
        conn,
        intent,
        _FakeFutures(marks={"SOLUSDT": Decimal("100")}),
        now_ms_value=now + 2_000,
    )
    assert guard == "universe"
    assert "จักรวาล" in _reason_th(guard)
    conn.close()


def test_morning_delivers_held_signal_for_eligible_ltc(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "morning-ltc.db")
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 2, 8, 20)
    bar = expected_analysis_bar_ms(now)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="LTCUSDT", ts=bar)
    signal_id = _held_long(conn, symbol="LTCUSDT", now=now)
    payload = run_assist_morning(
        conn,
        futures=_FakeFutures(marks={"LTCUSDT": Decimal("100")}),
        now_ms_value=now,
        send=lambda _t: True,
    )
    stored = get_signal(conn, signal_id)
    assert stored is not None
    assert stored["status"] == "sent"
    assert signal_id in (payload.get("sent") or [])
    conn.close()


def test_morning_expires_held_signal_removed_from_main_universe(tmp_path: Path) -> None:
    from jarvise_assist.main_universe import main_assist_symbols

    conn = open_db(tmp_path / "morning.db")
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 2, 8, 20)
    bar = expected_analysis_bar_ms(now)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="SOLUSDT", ts=bar)
    signal_id = _held_long(conn, symbol="SOLUSDT", now=now)
    primed = main_assist_symbols(conn, now_ms=now)
    assert "SOLUSDT" in primed
    conn.execute(
        "UPDATE universe_membership SET delisted_at=? WHERE universe_id=? AND symbol=?",
        (now - 1, PAPER_LIQUID, "SOLUSDT"),
    )
    conn.commit()
    payload = run_assist_morning(
        conn,
        futures=_FakeFutures(marks={"SOLUSDT": Decimal("100")}),
        now_ms_value=now,
        send=lambda _t: True,
    )
    stored = get_signal(conn, signal_id)
    assert stored is not None
    assert stored["status"] == "expired"
    assert signal_id in (payload.get("expired") or [])
    conn.close()


def test_quick_position_render_keeps_assist_symbols_membership(tmp_path: Path) -> None:
    from jarvise_assist.menu import render_open_positions
    from jarvise_assist.quick import create_quick_registration

    conn = open_db(tmp_path / "menu.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    rid, why = create_quick_registration(
        conn,
        symbol="BNBUSDT",
        side="long",
        planned_entry=100.0,
        planned_stop=90.0,
        qty=1.0,
        now_ms=now,
    )
    assert rid is not None, why
    pos = FuturesPosition(
        symbol="BNBUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    text = render_open_positions(
        conn,
        futures=_FakeFutures(
            positions=[pos],
            marks={"BNBUSDT": Decimal("100")},
            orders=[
                {
                    "symbol": "BNBUSDT",
                    "type": "STOP_MARKET",
                    "side": "SELL",
                    "stopPrice": "90",
                    "reduceOnly": True,
                    "positionSide": "BOTH",
                    "workingType": "MARK_PRICE",
                }
            ],
        ),
        now_ms=now,
    )
    assert "BNBUSDT" in text
    assert "no data, no advice" not in text
    assert "stop ที่ตั้งไว้" in text
    conn.close()


def _unavailable_conn(tmp_path: Path, name: str, *, empty: bool) -> Any:
    conn = open_db(tmp_path / name)
    if empty:
        return conn
    conn.execute("DROP TABLE universe_membership")
    conn.commit()
    from jarvise_assist.main_universe import clear_main_assist_symbols_cache

    clear_main_assist_symbols_cache()
    return conn


@pytest.mark.parametrize("empty", [False, True])
def test_unavailable_scan_ey_and_morning_hold(
    tmp_path: Path, empty: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.execute import _confirm_guards_entry
    from jarvise_assist.main_universe import MSG_UNIVERSE_UNAVAILABLE
    from jarvise_assist.menu import render_anything_now

    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    conn = _unavailable_conn(tmp_path, f"unavail-{int(empty)}.db", empty=empty)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 2, 8, 20)
    bar = expected_analysis_bar_ms(now)
    _seed_analysis(conn, symbol="BTCUSDT", ts=bar)
    fake = _FakeFutures(marks={"BTCUSDT": Decimal("100")})
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False)
    assert scan["candidates"] == []
    text, _markup = render_anything_now(conn, futures=fake, now_ms=now)
    assert text == MSG_UNIVERSE_UNAVAILABLE
    preview = _entry_preview()
    intent_id = insert_exec_intent(
        conn,
        kind="entry",
        symbol="BTCUSDT",
        side="long",
        preview=preview,
        created_at_ms=now,
        expires_at_ms=now + 120_000,
    )
    guard = _confirm_guards_entry(
        conn,
        {
            "id": intent_id,
            "symbol": "BTCUSDT",
            "side": "long",
            "expires_at_ms": now + 120_000,
            "preview": preview,
        },
        fake,
        now_ms_value=now + 2_000,
    )
    assert guard == "universe_unavailable"
    signal_id = _held_long(conn, symbol="BTCUSDT", now=now)
    sent: list[str] = []
    payload = run_assist_morning(
        conn,
        futures=fake,
        now_ms_value=now,
        send=lambda t: sent.append(t) or True,
    )
    stored = get_signal(conn, signal_id)
    assert stored is not None
    assert stored["status"] == "held"
    assert signal_id not in (payload.get("sent") or [])
    assert signal_id not in (payload.get("expired") or [])
    assert sent == []
    conn.close()


@pytest.mark.parametrize("empty", [False, True])
def test_unavailable_manual_inactive_writes_no_row_then_recovers(tmp_path: Path, empty: bool) -> None:
    conn = open_db(tmp_path / f"manual-{int(empty)}.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    if empty:
        conn.execute("DELETE FROM universe_membership")
        conn.commit()
    else:
        conn.execute("DROP TABLE universe_membership")
        conn.commit()
    from jarvise_assist.main_universe import clear_main_assist_symbols_cache

    clear_main_assist_symbols_cache()
    pos = FuturesPosition(
        symbol="BNBUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    sent: list[str] = []
    payload = run_assist_watch(
        conn,
        futures=_FakeFutures(positions=[pos], marks={"BNBUSDT": Decimal("100")}),
        now_ms_value=now,
        send=lambda t: sent.append(t) or True,
    )
    assert any(a.get("action") == "universe_unknown" for a in payload["actions"])
    assert get_watch_position(conn, "BNBUSDT", "BOTH") is None
    assert sent == []
    if empty:
        _seed_main_universe(conn, delist_at_ms=now - 1)
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS universe_membership (
                universe_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                asset_class TEXT NOT NULL,
                listed_at INTEGER NOT NULL,
                delisted_at INTEGER,
                PRIMARY KEY (universe_id, symbol, listed_at)
            )
            """
        )
        conn.commit()
        _seed_main_universe(conn, delist_at_ms=now - 1)
    clear_main_assist_symbols_cache()
    run_assist_watch(
        conn,
        futures=_FakeFutures(positions=[pos], marks={"BNBUSDT": Decimal("100")}),
        now_ms_value=now + 1_000,
        send=lambda _t: True,
    )
    row = get_watch_position(conn, "BNBUSDT", "BOTH")
    assert row is not None
    assert int(row["in_universe"]) == 0
    conn.close()


def test_unavailable_main_open_counts_toward_cap_and_covers_after_recovery(tmp_path: Path) -> None:
    from jarvise_assist.main_universe import counts_toward_main_cap, covers_main_watch

    conn = open_db(tmp_path / "cap-unknown.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    conn.execute("DROP TABLE universe_membership")
    conn.commit()
    from jarvise_assist.main_universe import clear_main_assist_symbols_cache

    clear_main_assist_symbols_cache()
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
    assert counts_toward_main_cap(conn, "HYPEUSDT", "BOTH", now_ms=now) is True
    run_assist_watch(
        conn,
        futures=_FakeFutures(positions=[pos], marks={"HYPEUSDT": Decimal("100")}),
        now_ms_value=now,
        send=lambda _t: True,
    )
    assert get_watch_position(conn, "HYPEUSDT", "BOTH") is None
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS universe_membership (
            universe_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            asset_class TEXT NOT NULL,
            listed_at INTEGER NOT NULL,
            delisted_at INTEGER,
            PRIMARY KEY (universe_id, symbol, listed_at)
        )
        """
    )
    conn.commit()
    _seed_main_universe(conn, delist_at_ms=now - 1)
    clear_main_assist_symbols_cache()
    assert covers_main_watch(conn, "HYPEUSDT", "BOTH", now_ms=now) is True
    run_assist_watch(
        conn,
        futures=_FakeFutures(positions=[pos], marks={"HYPEUSDT": Decimal("100")}),
        now_ms_value=now + 1_000,
        send=lambda _t: True,
    )
    row = get_watch_position(conn, "HYPEUSDT", "BOTH")
    assert row is not None
    assert int(row["in_universe"]) == 1
    conn.close()


def test_ec_preview_allows_active_ltc_not_assist_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.execute import handle_exec_callback

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    conn = open_db(tmp_path / "ec-ltc.db")
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="LTCUSDT", ts=expected_analysis_bar_ms(now))
    sent: list[str] = []
    result = handle_exec_callback(
        conn,
        "ec:LTCUSDT:l",
        send=lambda text, **_k: sent.append(text) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        read_futures=_FakeFutures(marks={"LTCUSDT": Decimal("100")}),
        now_ms_value=now,
    )
    assert result.get("reason") != "universe"
    assert "ไม่อยู่ในจักรวาล" not in sent
    conn.close()


def test_held_positions_menu_covers_active_ltc(tmp_path: Path) -> None:
    from jarvise_assist.menu import render_open_positions

    conn = open_db(tmp_path / "held-ltc.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    pos = FuturesPosition(
        symbol="LTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("80"),
        mark_price=Decimal("80"),
        update_time_ms=now,
    )
    text = render_open_positions(
        conn,
        futures=_FakeFutures(positions=[pos], marks={"LTCUSDT": Decimal("80")}),
        now_ms=now,
    )
    assert "LTCUSDT" in text
    assert "no data, no advice" not in text
    conn.close()


def test_coin_trend_lists_active_ltc_not_assist_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.menu import render_coin_trend

    monkeypatch.setattr("jarvise_assist.menu.market_scan_enabled", lambda: False)
    conn = open_db(tmp_path / "trend-ltc.db")
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    bar = expected_analysis_bar_ms(now)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="LTCUSDT", ts=bar)
    messages = render_coin_trend(
        conn,
        futures=_FakeFutures(marks={"LTCUSDT": Decimal("100")}),
        now_ms=now,
    )
    text = "\n".join(body for body, _markup in messages)
    assert "LTCUSDT" in text
    conn.close()


def test_bnb_inactive_refuses_main_entry_but_keeps_open_main_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.execute import _confirm_guards_entry, handle_exec_callback

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    conn = open_db(tmp_path / "bnb.db")
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    bar = expected_analysis_bar_ms(now)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="BNBUSDT", ts=bar)
    fake = _FakeFutures(marks={"BNBUSDT": Decimal("100")})
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False)
    scanned = {c.sized.symbol for c in scan["candidates"]} | {str(row["symbol"]) for row in scan["skipped"]}
    assert "BNBUSDT" not in scanned
    sent: list[str] = []
    result = handle_exec_callback(
        conn,
        "ec:BNBUSDT:l",
        send=lambda text, **_k: sent.append(text) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        read_futures=fake,
        now_ms_value=now,
    )
    assert result.get("reason") == "universe"
    preview = _entry_preview()
    guard = _confirm_guards_entry(
        conn,
        {
            "id": "bnb",
            "symbol": "BNBUSDT",
            "side": "long",
            "expires_at_ms": now + 120_000,
            "preview": preview,
        },
        fake,
        now_ms_value=now,
    )
    assert guard == "universe"
    upsert_watch_position(
        conn,
        {
            "symbol": "BNBUSDT",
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
        symbol="BNBUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    payload = run_assist_watch(
        conn,
        futures=_FakeFutures(positions=[pos], marks={"BNBUSDT": Decimal("100")}),
        now_ms_value=now,
        send=lambda _t: True,
    )
    assert not any(a.get("action") == "outside_universe" for a in payload["actions"])
    conn.close()


def test_scan_skips_one_failing_active_coin_and_keeps_others(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "skip-one.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    bar = expected_analysis_bar_ms(now)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    _seed_analysis(conn, symbol="HYPEUSDT", ts=bar)
    _seed_analysis(conn, symbol="LTCUSDT", ts=bar)

    class _Partial(_FakeFutures):
        def symbol_filters(self, symbol: str) -> Any:
            if symbol.upper() == "HYPEUSDT":
                raise RuntimeError("no contract")
            return super().symbol_filters(symbol)

        def mark_price(self, symbol: str) -> Decimal:
            if symbol.upper() == "HYPEUSDT":
                raise RuntimeError("no contract")
            return super().mark_price(symbol)

    result = scan_signal_candidates(
        conn,
        futures=_Partial(marks={"HYPEUSDT": Decimal("100"), "LTCUSDT": Decimal("100")}),
        now_ms=now,
        persist=False,
    )
    skipped = {str(row["symbol"]): str(row["reason"]) for row in result["skipped"]}
    assert "HYPEUSDT" in skipped
    assert skipped["HYPEUSDT"].startswith("mark:")
    assert any(c.sized.symbol == "LTCUSDT" for c in result["candidates"])
    conn.close()


def test_quick_bnb_unchanged_when_bnb_not_in_ops_universe(tmp_path: Path) -> None:
    from jarvise_assist.quick_execute import symbol_in_quick_exec_universe

    conn = open_db(tmp_path / "quick-bnb.db")
    now = _ms_bangkok(2026, 12, 1, 12, 0)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    assert "BNBUSDT" in ASSIST_SYMBOLS
    assert symbol_in_quick_exec_universe(conn, "BNBUSDT") is True
    conn.close()


def test_morning_and_watch_cover_active_ltc(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "ltc-watch.db")
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 12, 2, 8, 20)
    _seed_main_universe(conn, delist_at_ms=now - 1)
    pos = FuturesPosition(
        symbol="LTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("80"),
        mark_price=Decimal("80"),
        update_time_ms=now,
    )
    payload = run_assist_watch(
        conn,
        futures=_FakeFutures(positions=[pos], marks={"LTCUSDT": Decimal("80")}),
        now_ms_value=now,
        send=lambda _t: True,
    )
    assert not any(a.get("action") in {"outside_universe", "universe_unknown"} for a in payload["actions"])
    row = get_watch_position(conn, "LTCUSDT", "BOTH")
    assert row is not None
    assert int(row["in_universe"]) == 1
    conn.close()
