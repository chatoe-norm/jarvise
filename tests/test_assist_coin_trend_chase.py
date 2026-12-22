"""On-demand chase filtering must happen before Main's slot and risk checks."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures, _ms_bangkok, _seed_analysis

from jarvise_assist import ASSIST_SYMBOLS, menu, signals
from jarvise_assist.futures import FuturesPosition
from jarvise_assist.sizing import SAME_IDEA_MS, SizedSignal, size_signal
from jarvise_assist.store import ensure_settings, insert_signal, record_blocked_signal, write_settings
from jarvise_ingest.db import open_db

NOW = _ms_bangkok(2026, 12, 22, 2, 15)
CHASE = "ราคาวิ่งไปแล้ว — ไม่แนะนำไล่"
SLOTS = "ไม่ข้ามลำดับ — รอบนี้เลือกครบ 2 ไม้แล้ว"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setattr(menu, "market_scan_enabled", lambda: False)
    with closing(open_db(tmp_path / "trend.db")) as conn:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        yield conn


def _market(db: sqlite3.Connection, *, side: str = "short") -> FakeFutures:
    for symbol in ASSIST_SYMBOLS:
        _seed_analysis(
            db,
            symbol=symbol,
            action=side,
            confidence=0.75,
            invalidation=110.0 if side == "short" else 90.0,
            ts=NOW - 60_000,
        )
    return FakeFutures(
        marks=dict.fromkeys(ASSIST_SYMBOLS, Decimal("100")),
        steps=dict.fromkeys(ASSIST_SYMBOLS, Decimal("0.001")),
    )


def _baseline(symbol: str, side: str = "short", entry: str = "100") -> SizedSignal:
    price = Decimal(entry)
    sized = size_signal(
        symbol=symbol,
        side=side,
        entry=price,
        stop=price + (10 if side == "short" else -10),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("0.001"),
    )
    assert sized is not None
    return sized


def _prior(db: sqlite3.Connection, sized: SizedSignal, status: str = "sent", age: int = 1000) -> None:
    insert_signal(
        db, sized, status=status, created_at_ms=NOW - age, expires_at_ms=NOW + 1, sent_at_ms=NOW - age
    )


def _buttons(markup: dict[str, Any] | None) -> list[str]:
    assert markup is not None
    return [row[0]["callback_data"] for row in markup["inline_keyboard"]]


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("chased_count", [1, 2])
def test_chased_keep_rank_but_only_next_two_get_buttons_and_reviews(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, side: str, chased_count: int
) -> None:
    fake = _market(db, side=side)
    for sym in ASSIST_SYMBOLS[:chased_count]:
        _prior(db, _baseline(sym, side))
        fake.marks[sym] = Decimal("96.99" if side == "short" else "103.01")
    evaluated: list[str] = []

    def evaluate(_conn: Any, ideas: list[SizedSignal], **_: Any) -> dict[str, tuple[str, str]]:
        evaluated.extend(s.symbol for s in ideas)
        return {s.symbol: (f"ผลตรวจ {s.symbol}", "ทดลอง") for s in ideas}

    monkeypatch.setattr(menu, "evaluate_openable", evaluate)
    (ranking, rank_buttons), (ideas, buttons) = menu.render_coin_trend(db, futures=fake, now_ms=NOW)
    expected = list(ASSIST_SYMBOLS[chased_count : chased_count + 2])
    assert rank_buttons is None
    assert _buttons(buttons) == [f"ec:{sym}:{side[0]}" for sym in expected]
    assert evaluated == expected
    lines = [line for line in ranking.splitlines() if line[:1].isdigit()]
    assert [line.split()[1] for line in lines] == list(ASSIST_SYMBOLS)
    for rank, (line, sym) in enumerate(zip(lines, ASSIST_SYMBOLS, strict=True)):
        if rank < chased_count:
            assert CHASE in line and f"{sym} {CHASE}" in ideas
        elif sym in expected:
            assert f"ผลตรวจ {sym}" in line and f"ผลตรวจ {sym}" in ideas
        else:
            assert SLOTS in line


def test_all_chased_keep_reason_lines_and_skip_evaluator(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _market(db)
    for sym in ASSIST_SYMBOLS:
        _prior(db, _baseline(sym))
        fake.marks[sym] = Decimal("96")
    monkeypatch.setattr(menu, "evaluate_openable", lambda *_a, **_kw: pytest.fail("no openable ideas"))
    expected = ("\n\n".join(f"{sym} {CHASE}" for sym in ASSIST_SYMBOLS), None)
    (ranking, markup), message = menu.render_coin_trend(db, futures=fake, now_ms=NOW)
    assert ranking.count(CHASE) == 7 and markup is None
    assert message == menu.render_anything_now(db, futures=fake, now_ms=NOW) == expected


def test_blocked_third_coin_yields_its_slot_and_shadow_keeps_every_candidate(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _market(db)
    _prior(db, _baseline("BTCUSDT"))
    fake.marks["BTCUSDT"] = fake.marks["SOLUSDT"] = Decimal("96")
    assert record_blocked_signal(
        db, _baseline("SOLUSDT"), reason="risk_cap", created_at_ms=NOW - SAME_IDEA_MS
    )
    shadow: dict[str, Any] = {}
    monkeypatch.setattr(signals, "_shadow_coin_trend", lambda _conn, **kw: shadow.update(kw))
    before = db.total_changes
    scan = signals.scan_signal_candidates(db, futures=fake, now_ms=NOW, persist=False, on_demand=True)
    assert [c.sized.symbol for c in scan["admitted"]] == ["ETHUSDT", "BNBUSDT"]
    assert [c.sized.symbol for c in scan["chased"]] == ["BTCUSDT", "SOLUSDT"]
    assert [c.sized.symbol for c in scan["candidates"]] == list(ASSIST_SYMBOLS)
    assert shadow == dict(candidates=scan["candidates"], existing=[], now_ms=NOW, balance=Decimal("1000"))
    (ranking, _), (ideas, buttons) = menu.render_coin_trend(db, futures=fake, now_ms=NOW)
    assert ranking.count(CHASE) == 2 and f"SOLUSDT {CHASE}" in ideas
    assert _buttons(buttons) == ["ec:ETHUSDT:s", "ec:BNBUSDT:s"]
    assert db.total_changes == before


@pytest.mark.parametrize(
    ("side", "age", "mark"),
    [("short", SAME_IDEA_MS + 1, "96"), ("long", 1000, "96"), ("short", 1000, "97")],
)
def test_blocked_baseline_excludes_stale_opposite_and_exact_threshold(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, side: str, age: int, mark: str
) -> None:
    fake = _market(db)
    _prior(db, _baseline("BTCUSDT", side), "blocked", age)
    fake.marks["BTCUSDT"] = Decimal(mark)
    monkeypatch.setattr(menu, "cap_requote_qty", lambda *_a, **_kw: pytest.fail("blocked is not a send"))
    ideas, buttons = menu.render_anything_now(db, futures=fake, now_ms=NOW)
    assert _buttons(buttons) == ["ec:BTCUSDT:s", "ec:ETHUSDT:s"]
    assert "ไอเดียที่ส่งล่าสุด" not in ideas and CHASE not in ideas


def test_seen_beats_newer_blocked_and_latest_blocked_wins_without_seen(db: sqlite3.Connection) -> None:
    fake = _market(db)
    for sym in ("BTCUSDT", "ETHUSDT"):
        _prior(db, _baseline(sym, entry="100"), "blocked", 3000)
        _prior(db, _baseline(sym, entry="104"), "blocked", 1000)
    _prior(db, _baseline("BTCUSDT"), "taken", 2000)
    ideas, buttons = menu.render_anything_now(db, futures=fake, now_ms=NOW)
    assert _buttons(buttons) == ["ec:BTCUSDT:s", "ec:SOLUSDT:s"]
    assert ideas.count("ไอเดียที่ส่งล่าสุด") == 1
    assert f"ETHUSDT {CHASE}" in ideas


@pytest.mark.parametrize("over_budget", [False, True])
def test_chased_does_not_spend_risk_or_bypass_held_slot_and_no_backfill(
    db: sqlite3.Connection, over_budget: bool
) -> None:
    fake = _market(db)
    _prior(db, _baseline("BTCUSDT"))
    fake.marks["BTCUSDT"] = Decimal("96")
    fake.positions = [FuturesPosition("XRPUSDT", "BOTH", Decimal("1"), Decimal("100"), Decimal("100"), NOW)]
    fake.orders = [
        dict(
            symbol="XRPUSDT",
            side="SELL",
            type="STOP_MARKET",
            stopPrice="89" if over_budget else "95",
            reduceOnly=True,
            positionSide="BOTH",
        )
    ]
    fake.steps["SOLUSDT"] = Decimal("0.6")  # ~6 USDT would fit after the 11 USDT held risk.
    (ranking, _), (ideas, buttons) = menu.render_coin_trend(db, futures=fake, now_ms=NOW)
    assert f"BTCUSDT {CHASE}" in ideas
    if over_budget:
        assert buttons is None
        assert "ความเสี่ยงรวมเกิน 2%" in ranking and "ใช้อยู่ 1.1%" in ranking
        assert "ไม้ที่มั่นใจกว่าถูกบล็อกก่อน" in ranking and SLOTS not in ranking
    else:
        assert _buttons(buttons) == ["ec:ETHUSDT:s"]
        assert SLOTS in ranking


def test_push_ignores_blocked_chase_baseline(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _market(db)
    _prior(db, _baseline("BTCUSDT", entry="104"), "blocked")
    shadow: dict[str, Any] = {}
    monkeypatch.setattr(signals, "_shadow_coin_trend", lambda _conn, **kw: shadow.update(kw))
    scan = signals.scan_signal_candidates(db, futures=fake, now_ms=NOW, persist=False, on_demand=False)
    assert [c.sized.symbol for c in scan["admitted"]] == ["BTCUSDT", "ETHUSDT"]
    assert [c.sized.symbol for c in scan["rejected"]] == list(ASSIST_SYMBOLS[2:])
    assert shadow == dict(candidates=scan["candidates"], existing=[], now_ms=NOW, balance=Decimal("1000"))


def test_morning_still_checks_held_entry_before_admission_and_shadow(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _market(db)
    _prior(db, _baseline("BTCUSDT"), "held")
    _prior(db, _baseline("ETHUSDT"), "held")
    fake.marks["BTCUSDT"] = Decimal("96")
    shadow: dict[str, Any] = {}
    monkeypatch.setattr(signals, "_shadow_coin_trend", lambda _conn, **kw: shadow.update(kw))
    sent: list[str] = []

    def send(text: str, **_: Any) -> bool:
        sent.append(text)
        return True

    result = signals.run_assist_morning(db, futures=fake, now_ms_value=NOW, send=send)
    assert len(result["expired"]) == len(result["sent"]) == 1
    assert len(sent) == 1 and "ETHUSDT" in sent[0]
    assert [c.sized.symbol for c in shadow["candidates"]] == ["ETHUSDT"]
    assert shadow["existing"] == [] and shadow["now_ms"] == NOW and shadow["balance"] == fake.balance
