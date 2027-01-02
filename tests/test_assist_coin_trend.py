"""Display-only 🔎 coin-trend ranking (no admission / order-path changes)."""

from __future__ import annotations

import logging
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures, _ms_bangkok, _seed_analysis

import jarvise_assist.cap_env as cap_env
import jarvise_assist.trend_view as trend_view
from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.futures import FuturesPosition
from jarvise_assist.keyboard import BTN_ANYTHING
from jarvise_assist.menu import (
    _reason_line,
    handle_menu_text,
    render_anything_now,
    render_coin_trend,
)
from jarvise_assist.quick_cap import quick_same_side_cap
from jarvise_assist.signals import scan_signal_candidates
from jarvise_assist.sizing import (
    MAX_OPEN_IDEAS,
    ExistingIdea,
    SignalCandidate,
    SizedSignal,
    admit_signals,
    max_open_ideas,
    portfolio_risk_cap_pct,
    size_signal,
)
from jarvise_assist.store import ensure_settings, insert_signal, write_settings
from jarvise_assist.trend_view import (
    ON_DEMAND_REASON_TH,
    _format_risk_status,
    _utf16_len,
    build_trend_rows,
    explain_risk_rejections,
    fit_telegram,
    render_trend_ranking,
)
from jarvise_ingest.db import open_db

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_RAW_REASON_KEYS = re.compile(
    r"\b(risk_cap|slot_cap|scan_cap|risk_budget|no_backfill|mark:\w+|size_failed|"
    r"below_min_notional|open_position|low_confidence|stale_analysis)\b"
)
_HELD_CAP = f"⛔ ถืออยู่ครบ {MAX_OPEN_IDEAS} ไม้แล้ว"
_SCAN_CAP = f"⛔ ไม่ข้ามลำดับ — รอบนี้เลือกครบ {MAX_OPEN_IDEAS} ไม้แล้ว"
# ~3% stops so a full-size idea stays near risk_pct of balance (fee-aware ≤ budget).
_SHORT_LEVELS: tuple[tuple[str, str, str, str], ...] = (
    ("BTCUSDT", "100", "103", "0.001"),
    ("ETHUSDT", "2000", "2060", "0.001"),
    ("SOLUSDT", "100", "103", "0.001"),
    ("BNBUSDT", "500", "515", "0.01"),
    ("ADAUSDT", "0.40", "0.412", "1"),
    ("DOGEUSDT", "0.10", "0.103", "1"),
    ("XRPUSDT", "0.50", "0.515", "1"),
)


def _seed_fresh(
    conn: Any, *, symbol: str, action: str, confidence: float, invalidation: float, now: int
) -> None:
    _seed_analysis(
        conn,
        symbol=symbol,
        action=action,
        confidence=confidence,
        invalidation=invalidation,
        ts=now - 60_000,
    )


def _ranking_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln[:1].isdigit()]


def _row(lines: list[str], symbol: str) -> str:
    return next(ln for ln in lines if ln.split()[1] == symbol)


def _seed_shorts(
    conn: Any,
    *,
    now: int,
    confidence: float,
    symbols: tuple[str, ...] | None = None,
    conf_by_symbol: dict[str, float] | None = None,
) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    wanted = set(symbols) if symbols is not None else None
    marks: dict[str, Decimal] = {}
    steps: dict[str, Decimal] = {}
    for sym, mark_s, inv_s, step_s in _SHORT_LEVELS:
        if wanted is not None and sym not in wanted:
            continue
        conf = confidence if conf_by_symbol is None else conf_by_symbol[sym]
        _seed_fresh(conn, symbol=sym, action="short", confidence=conf, invalidation=float(inv_s), now=now)
        marks[sym] = Decimal(mark_s)
        steps[sym] = Decimal(step_s)
    return marks, steps


def _insert_sent_short(
    conn: Any,
    *,
    symbol: str,
    now: int,
    balance: Decimal,
    risk_pct: Decimal,
) -> None:
    level = next(row for row in _SHORT_LEVELS if row[0] == symbol)
    sized = size_signal(
        symbol=symbol,
        side="short",
        entry=Decimal(level[1]),
        stop=Decimal(level[2]),
        balance=balance,
        risk_pct=risk_pct,
        step_size=Decimal(level[3]),
    )
    assert sized is not None
    created = now - 2 * 3_600_000
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=created,
        expires_at_ms=now + 4 * 3_600_000,
        sent_at_ms=created,
    )


def test_coin_trend_held_btc_risk_budget_ranking(tmp_path: Path) -> None:
    """BTC held (~3%+ risk) + six shorts at risk_pct 3 → one ranking message, no markup."""
    conn = open_db(tmp_path / "trend_held.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=3.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    # BTC long held: qty×|entry−stop| = 30.01 → 3.001% of 1000 (displays 3.0%).
    btc_pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    btc_stop = {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "stopPrice": "69.99",
        "reduceOnly": True,
        "positionSide": "BOTH",
    }
    _seed_fresh(conn, symbol="BTCUSDT", action="long", confidence=0.72, invalidation=69.99, now=now)
    shorts = (
        ("ETHUSDT", 0.90, Decimal("2000"), 2060.0),
        ("SOLUSDT", 0.85, Decimal("100"), 103.0),
        ("BNBUSDT", 0.80, Decimal("500"), 515.0),
        ("ADAUSDT", 0.75, Decimal("0.40"), 0.412),
        ("DOGEUSDT", 0.70, Decimal("0.10"), 0.103),
        ("XRPUSDT", 0.65, Decimal("0.50"), 0.515),
    )
    marks: dict[str, Decimal] = {"BTCUSDT": Decimal("100")}
    steps: dict[str, Decimal] = {"BTCUSDT": Decimal("0.001")}
    for sym, conf, mark, inv in shorts:
        _seed_fresh(conn, symbol=sym, action="short", confidence=conf, invalidation=inv, now=now)
        marks[sym] = mark
        steps[sym] = Decimal("0.001") if sym in {"ETHUSDT", "SOLUSDT", "BNBUSDT"} else Decimal("1")

    before_sig = conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0]
    before_track = conn.execute("SELECT COUNT(*) FROM assist_track").fetchone()[0]
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc_pos],
        orders=[btc_stop],
        marks=marks,
        steps=steps,
    )
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    assert len(messages) == 1
    text, markup = messages[0]
    print("TEST1_RENDERED:\n", text)
    assert markup is None
    assert "🔎 เทรนด์เหรียญ" in text
    assert "ความมั่นใจไม่ใช่โอกาสชนะ" in text
    lines = [ln for ln in text.splitlines() if ln[:1].isdigit()]
    assert len(lines) == 7
    # Confidence order: ETH 0.90 … XRP 0.65, BTC held 0.72 sits between ADA and DOGE.
    order = [ln.split()[1] for ln in lines]
    assert order == [
        "ETHUSDT",
        "SOLUSDT",
        "BNBUSDT",
        "ADAUSDT",
        "BTCUSDT",
        "DOGEUSDT",
        "XRPUSDT",
    ]
    top = lines[0]
    assert "เกิน 6%" in top
    assert "ใช้อยู่ 3.0%" in top
    assert "ไม้นี้ 3.0%" in top
    assert "ถืออยู่ครบ" not in top
    assert "รอบนี้เลือกครบ" not in top
    assert "ครบ 2 ไม้แล้ว" not in top
    btc_line = next(ln for ln in lines if "BTCUSDT" in ln)
    assert "ถืออยู่แล้ว" in btc_line
    assert conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0] == before_sig
    assert conn.execute("SELECT COUNT(*) FROM assist_track").fetchone()[0] == before_track
    assert _RAW_REASON_KEYS.search(text) is None
    assert _DEVANAGARI.search(text) is None
    conn.close()


def test_held_row_shows_position_side(tmp_path: Path) -> None:
    """Held BTC LONG with analysis SHORT must show position side, not signal side."""
    conn = open_db(tmp_path / "held_side.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    btc_pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    btc_stop = {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "stopPrice": "97",
        "reduceOnly": True,
        "positionSide": "BOTH",
    }
    _seed_fresh(conn, symbol="BTCUSDT", action="short", confidence=0.80, invalidation=103.0, now=now)
    _seed_fresh(conn, symbol="ETHUSDT", action="short", confidence=0.70, invalidation=2060.0, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc_pos],
        orders=[btc_stop],
        marks={"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("2000")},
        steps={"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.001")},
    )
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    assert messages
    text = next(t for t, _m in messages if "🔎 เทรนด์เหรียญ" in t)
    lines = [ln for ln in text.splitlines() if ln[:1].isdigit()]
    btc_line = next(ln for ln in lines if "BTCUSDT" in ln)
    print("HELD_SIDE_BTC:\n", btc_line)
    assert "ถืออยู่แล้ว (LONG)" in btc_line
    assert "(short)" not in btc_line
    assert "(SHORT)" not in btc_line
    conn.close()


def test_held_row_without_stop_shows_no_distance(tmp_path: Path) -> None:
    """Held position with no protective stop must not invent a stop distance %."""
    conn = open_db(tmp_path / "held_no_stop.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    btc_pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    _seed_fresh(conn, symbol="BTCUSDT", action="short", confidence=0.80, invalidation=103.0, now=now)
    _seed_fresh(conn, symbol="ETHUSDT", action="short", confidence=0.70, invalidation=2060.0, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc_pos],
        orders=[],
        marks={"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("2000")},
        steps={"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.001")},
    )
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    assert messages
    text = next(t for t, _m in messages if "🔎 เทรนด์เหรียญ" in t)
    lines = [ln for ln in text.splitlines() if ln[:1].isdigit()]
    btc_line = next(ln for ln in lines if "BTCUSDT" in ln)
    print("HELD_NO_STOP_BTC:\n", btc_line)
    assert "stop ห่าง" not in btc_line
    assert "ไม่มี stop" in btc_line
    conn.close()


def test_explain_risk_rejections_kinds() -> None:
    balance = Decimal("1000")
    # Fee-aware hi is ~28 USDT; 35 + ~28 > 60 (cap 6%) so the top fails risk_budget.
    existing = [ExistingIdea(symbol="BTCUSDT", side="long", risk_usdt=Decimal("35"))]
    hi = size_signal(
        symbol="ETHUSDT",
        side="short",
        entry=Decimal("100"),
        stop=Decimal("103"),
        balance=balance,
        risk_pct=Decimal("3"),
        step_size=Decimal("1"),
    )
    mid = size_signal(
        symbol="SOLUSDT",
        side="short",
        entry=Decimal("100"),
        stop=Decimal("103"),
        balance=balance,
        risk_pct=Decimal("3"),
        step_size=Decimal("1"),
    )
    # Smaller later candidate that would fit the remaining budget alone.
    lo = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("100"),
        stop=Decimal("101"),
        balance=balance,
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert hi and mid and lo
    candidates = [
        SignalCandidate(sized=hi, confidence=0.9, symbol_rank=1),
        SignalCandidate(sized=mid, confidence=0.8, symbol_rank=2),
        SignalCandidate(sized=lo, confidence=0.7, symbol_rank=4),
    ]
    cap = portfolio_risk_cap_pct(Decimal("3"))
    _admitted, rejected = admit_signals(
        existing=existing,
        candidates=candidates,
        balance=balance,
        max_risk_pct=cap,
    )
    # 35 + fee-aware ~28 > 60 → ETH/SOL risk_budget; ADA (~1%) would fit → no_backfill.
    explains = explain_risk_rejections(existing, candidates, rejected, balance, max_risk_pct=cap)
    assert explains["ETHUSDT"].kind == "risk_budget"
    assert explains["SOLUSDT"].kind == "risk_budget"
    assert explains["ADAUSDT"].kind == "no_backfill"
    assert float(explains["ETHUSDT"].cap_pct) == 6.0
    budget_text = _format_risk_status(explains["ETHUSDT"])
    assert budget_text.startswith("⛔ ความเสี่ยงรวมเกิน 6%")
    assert "ใช้อยู่" in budget_text
    assert "ไม้นี้" in budget_text
    assert _HELD_CAP not in budget_text
    assert _SCAN_CAP not in budget_text

    # Held cap: two existing ideas already fill the slots.
    two = [
        ExistingIdea(symbol="BTCUSDT", side="long", risk_usdt=Decimal("1")),
        ExistingIdea(symbol="ETHUSDT", side="short", risk_usdt=Decimal("1")),
    ]
    _a2, rej2 = admit_signals(existing=two, candidates=candidates[:1], balance=balance, max_risk_pct=cap)
    expl2 = explain_risk_rejections(two, candidates[:1], rej2, balance, max_risk_pct=cap)
    assert expl2["ETHUSDT"].kind == "slot_cap"
    assert expl2["ETHUSDT"].max_ideas == MAX_OPEN_IDEAS
    assert _format_risk_status(expl2["ETHUSDT"]) == _HELD_CAP

    # Same-scan cap: no existing ideas; two ~1% admits fill the slots under a 6% budget.
    scan_cands: list[SignalCandidate] = []
    for rank, sym in enumerate(("BTCUSDT", "ETHUSDT", "SOLUSDT")):
        sized_row = size_signal(
            symbol=sym,
            side="short",
            entry=Decimal("100"),
            stop=Decimal("103"),
            balance=balance,
            risk_pct=Decimal("1"),
            step_size=Decimal("0.001"),
        )
        assert sized_row is not None
        scan_cands.append(SignalCandidate(sized=sized_row, confidence=0.75, symbol_rank=rank))
    scan_admitted, scan_rejected = admit_signals(
        existing=[],
        candidates=scan_cands,
        balance=balance,
        max_risk_pct=Decimal("6"),
    )
    assert [c.sized.symbol for c in scan_admitted] == ["BTCUSDT", "ETHUSDT"]
    assert [c.sized.symbol for c in scan_rejected] == ["SOLUSDT"]
    expl_scan = explain_risk_rejections([], scan_cands, scan_rejected, balance, max_risk_pct=Decimal("6"))
    assert expl_scan["SOLUSDT"].kind == "scan_cap"
    assert _format_risk_status(expl_scan["SOLUSDT"]) == _SCAN_CAP

    # Balance 0 → budget 0 → risk_budget.
    _a0, rej0 = admit_signals(existing=[], candidates=candidates[:1], balance=Decimal("0"), max_risk_pct=cap)
    expl0 = explain_risk_rejections([], candidates[:1], rej0, Decimal("0"), max_risk_pct=cap)
    assert expl0["ETHUSDT"].kind == "risk_budget"


def test_scan_parity_candidates_existing(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "parity.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=2.0)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    for sym, conf, inv in (
        ("ADAUSDT", 0.80, 0.42),
        ("DOGEUSDT", 0.70, 0.21),
        ("XRPUSDT", 0.60, 2.6),
    ):
        _seed_fresh(conn, symbol=sym, action="short", confidence=conf, invalidation=inv, now=now)
    fake = FakeFutures(
        balance=Decimal("100"),
        marks={
            "ADAUSDT": Decimal("0.40"),
            "DOGEUSDT": Decimal("0.20"),
            "XRPUSDT": Decimal("2.5"),
        },
        steps={"ADAUSDT": Decimal("1"), "DOGEUSDT": Decimal("1"), "XRPUSDT": Decimal("1")},
        open_symbols={"BTCUSDT"},
        positions=[
            FuturesPosition(
                symbol="BTCUSDT",
                position_side="BOTH",
                position_amt=Decimal("0.01"),
                entry_price=Decimal("100"),
                mark_price=Decimal("100"),
                update_time_ms=now,
            )
        ],
        orders=[
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "stopPrice": "90",
                "reduceOnly": True,
                "positionSide": "BOTH",
            }
        ],
    )
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert "candidates" in scan and "existing" in scan
    admitted_syms = [c.sized.symbol for c in scan["admitted"]]
    rejected_syms = [c.sized.symbol for c in scan["rejected"]]
    skipped = list(scan["skipped"])
    _a, rejected = admit_signals(
        existing=scan["existing"],
        candidates=scan["candidates"],
        balance=Decimal(str(scan["balance_usdt"])),
        max_risk_pct=portfolio_risk_cap_pct(Decimal("2")),
    )
    assert [c.sized.symbol for c in rejected] == rejected_syms
    # Re-scan must be stable for admission sets.
    scan2 = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert [c.sized.symbol for c in scan2["admitted"]] == admitted_syms
    assert [c.sized.symbol for c in scan2["rejected"]] == rejected_syms
    assert [(s["symbol"], s["reason"]) for s in scan2["skipped"]] == [
        (s["symbol"], s["reason"]) for s in skipped
    ]
    conn.close()


def test_one_admitted_two_messages_parity(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "two_msg.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    # One open idea slot used → only one new admit; two more rejected.
    btc = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.01"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    orders = [
        {
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_MARKET",
            "stopPrice": "99",
            "reduceOnly": True,
            "positionSide": "BOTH",
        }
    ]
    _seed_fresh(conn, symbol="BTCUSDT", action="long", confidence=0.60, invalidation=99.0, now=now)
    for sym, conf, _mark, inv, _step in (
        ("ETHUSDT", 0.90, Decimal("2000"), 1940.0, Decimal("0.001")),
        ("SOLUSDT", 0.80, Decimal("100"), 97.0, Decimal("0.01")),
        ("ADAUSDT", 0.70, Decimal("0.40"), 0.388, Decimal("1")),
    ):
        _seed_fresh(conn, symbol=sym, action="long", confidence=conf, invalidation=inv, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc],
        orders=orders,
        marks={
            "BTCUSDT": Decimal("100"),
            "ETHUSDT": Decimal("2000"),
            "SOLUSDT": Decimal("100"),
            "ADAUSDT": Decimal("0.40"),
        },
        steps={
            "ETHUSDT": Decimal("0.001"),
            "SOLUSDT": Decimal("0.01"),
            "ADAUSDT": Decimal("1"),
        },
    )
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    assert len(messages) == 2
    ranking, rank_markup = messages[0]
    ideas, idea_markup = messages[1]
    print("TEST4_RANKING:\n", ranking)
    print("TEST4_IDEAS:\n", ideas)
    assert rank_markup is None
    assert "ETHUSDT" in ranking
    old_text, old_markup = render_anything_now(conn, futures=fake, now_ms=now)
    assert ideas == old_text
    assert idea_markup == old_markup
    # Buttons only for admitted symbols (ETH); never for blocked SOL/ADA.
    if idea_markup is not None:
        blob = str(idea_markup)
        assert "ETHUSDT" in blob
        assert "SOLUSDT" not in blob
        assert "ADAUSDT" not in blob
    assert _RAW_REASON_KEYS.search(ranking) is None
    assert _DEVANAGARI.search(ranking + ideas) is None
    conn.close()


def test_row_status_chase_requote_below_min(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = open_db(tmp_path / "status_rows.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    # ADA admitted but chase → status without entry button path.
    _seed_fresh(conn, symbol="ADAUSDT", action="short", confidence=0.85, invalidation=0.42, now=now)
    sized = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("0.40"),
        stop=Decimal("0.42"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert sized is not None
    insert_signal(
        conn,
        sized,
        status="sent",
        created_at_ms=now - 3_600_000,
        expires_at_ms=now + 3_600_000,
        sent_at_ms=now - 3_600_000,
    )
    # Short chase: mark < entry - 0.3R.
    fake = FakeFutures(
        balance=Decimal("1000"),
        marks={"ADAUSDT": Decimal("0.39")},
        steps={"ADAUSDT": Decimal("1")},
    )
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    ranking = messages[0][0]
    assert "ราคาวิ่งไปแล้ว" in ranking or (len(messages) > 1 and "ราคาวิ่งไปแล้ว" in messages[1][0])

    # Requote cap zero on a fresh DB.
    conn2 = open_db(tmp_path / "status_requote.db")
    ensure_settings(conn2)
    write_settings(conn2, risk_pct=1.0, enabled=True)
    _seed_fresh(conn2, symbol="DOGEUSDT", action="short", confidence=0.80, invalidation=0.12, now=now)
    first = size_signal(
        symbol="DOGEUSDT",
        side="short",
        entry=Decimal("0.10"),
        stop=Decimal("0.12"),
        balance=Decimal("1000"),
        risk_pct=Decimal("1"),
        step_size=Decimal("1"),
    )
    assert first is not None
    insert_signal(
        conn2,
        first,
        status="sent",
        created_at_ms=now - 3_600_000,
        expires_at_ms=now + 3_600_000,
        sent_at_ms=now - 3_600_000,
    )

    def _cap_zero(sized_arg: Any, **_kwargs: Any) -> tuple[Any, str]:
        return None, "requote_cap_zero"

    monkeypatch.setattr("jarvise_assist.menu.cap_requote_qty", _cap_zero)
    fake2 = FakeFutures(
        balance=Decimal("1000"),
        marks={"DOGEUSDT": Decimal("0.10")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    msgs2 = render_coin_trend(conn2, futures=fake2, now_ms=now)
    blob2 = "\n".join(m[0] for m in msgs2)
    assert "จำกัดตามไอเดียแรก" in blob2

    # below_min_notional after margin shrink: high min_notional + tiny available.
    conn3 = open_db(tmp_path / "status_min.db")
    ensure_settings(conn3)
    write_settings(conn3, risk_pct=1.0, enabled=True)
    _seed_fresh(conn3, symbol="XRPUSDT", action="short", confidence=0.78, invalidation=0.52, now=now)
    fake3 = FakeFutures(
        balance=Decimal("1000"),
        available=Decimal("0.01"),
        marks={"XRPUSDT": Decimal("0.50")},
        steps={"XRPUSDT": Decimal("1")},
        min_notional={"XRPUSDT": Decimal("100000")},
    )
    msgs3 = render_coin_trend(conn3, futures=fake3, now_ms=now)
    blob3 = "\n".join(m[0] for m in msgs3)
    # Either margin or below-min Thai label — never the raw key.
    assert "below_min_notional" not in blob3
    assert "ไม้เล็กกว่าขั้นต่ำ" in blob3 or "margin ไม่พอ" in blob3 or "ไม่มีแนวโน้ม" in blob3
    conn.close()
    conn2.close()
    conn3.close()


def test_equal_confidence_universe_order(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "eq_conf.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    # Same confidence; universe order ETH before SOL before ADA.
    for sym, inv, _mark, _step in (
        ("ADAUSDT", 0.388, Decimal("0.40"), Decimal("1")),
        ("ETHUSDT", 1940.0, Decimal("2000"), Decimal("0.001")),
        ("SOLUSDT", 97.0, Decimal("100"), Decimal("0.01")),
    ):
        _seed_fresh(conn, symbol=sym, action="long", confidence=0.80, invalidation=inv, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        marks={"ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100"), "ADAUSDT": Decimal("0.40")},
        steps={"ETHUSDT": Decimal("0.001"), "SOLUSDT": Decimal("0.01"), "ADAUSDT": Decimal("1")},
    )
    ranking = render_coin_trend(conn, futures=fake, now_ms=now)[0][0]
    lines = [ln for ln in ranking.splitlines() if ln[:1].isdigit()]
    order = [ln.split()[1] for ln in lines]
    assert order == ["ETHUSDT", "SOLUSDT", "ADAUSDT"]
    conn.close()


def test_fit_telegram_and_length_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = open_db(tmp_path / "fit.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    # Labels and the default admit path read max_open_ideas(), not the constant.
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", "4")
    monkeypatch.setattr(
        "jarvise_assist.signals.portfolio_risk_cap_pct",
        lambda _r: Decimal("8"),
    )
    real_admit = admit_signals

    def _admit_wide(
        *,
        existing: list[ExistingIdea],
        candidates: list[SignalCandidate],
        balance: Decimal,
        max_ideas: int = MAX_OPEN_IDEAS,
        max_risk_pct: Decimal,
    ) -> tuple[list[SignalCandidate], list[SignalCandidate]]:
        return real_admit(
            existing=existing,
            candidates=candidates,
            balance=balance,
            max_ideas=4,
            max_risk_pct=Decimal("8"),
        )

    monkeypatch.setattr("jarvise_assist.signals.admit_signals", _admit_wide)

    marks: dict[str, Decimal] = {}
    steps: dict[str, Decimal] = {}
    for i, sym in enumerate(ASSIST_SYMBOLS):
        # Distinct confidences; wide stops so re-quote lines stay long when admitted.
        inv = 90.0 if sym == "BTCUSDT" else (0.5 + i * 0.01)
        mark = Decimal("100") if sym == "BTCUSDT" else Decimal(str(0.4 + i * 0.01))
        _seed_fresh(conn, symbol=sym, action="long", confidence=0.90 - i * 0.01, invalidation=inv, now=now)
        # Prior sent idea → re-quote line on the idea message.
        sized = size_signal(
            symbol=sym,
            side="long",
            entry=mark,
            stop=Decimal(str(inv)),
            balance=Decimal("10000"),
            risk_pct=Decimal("1"),
            step_size=Decimal("0.001")
            if sym in {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"}
            else Decimal("1"),
        )
        if sized is not None:
            insert_signal(
                conn,
                sized,
                status="sent",
                created_at_ms=now - 3_600_000,
                expires_at_ms=now + 3_600_000,
                sent_at_ms=now - 3_600_000,
            )
        marks[sym] = mark
        steps[sym] = Decimal("0.001") if sym in {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"} else Decimal("1")

    fake = FakeFutures(balance=Decimal("10000"), marks=marks, steps=steps)
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    for text, _markup in messages:
        assert _utf16_len(text) <= 4096
    # Idea blocks (message 2+) must never be trimmed by fit_telegram.
    if len(messages) >= 2:
        idea = messages[1][0]
        assert fit_telegram(idea) == idea
    # Synthetic oversize ranking shrinks.
    fat = "🔎 เทรนด์เหรียญ · เรียงตามความมั่นใจ (สูง→ต่ำ)\nความมั่นใจไม่ใช่โอกาสชนะ · เป้าอ้างอิง 2R · ไม่ได้ตั้ง TP\n"
    fat += "\n".join(f"{i}. COIN{i} LONG · มั่นใจ 0.99 · stop ห่าง 1.0% · เสี่ยง 1.0% → x" for i in range(1, 80))
    fat += "\nไม่มีสัญญาณ: Z ไม่มีแนวโน้ม"
    trimmed = fit_telegram(fat, limit=500)
    assert _utf16_len(trimmed) <= 500
    assert "ไม่มีสัญญาณ:" not in trimmed or _utf16_len(trimmed) <= 500
    conn.close()


def test_held_row_no_stop_risk_is_estimate(tmp_path: Path) -> None:
    """Held with no protective stop: risk is an estimate, side labeled as signal."""
    conn = open_db(tmp_path / "held_est.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    btc_pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    _seed_fresh(conn, symbol="BTCUSDT", action="short", confidence=0.80, invalidation=103.0, now=now)
    _seed_fresh(conn, symbol="ETHUSDT", action="short", confidence=0.70, invalidation=2060.0, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc_pos],
        orders=[],
        marks={"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("2000")},
        steps={"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.001")},
    )
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    assert messages
    text = next(t for t, _m in messages if "🔎 เทรนด์เหรียญ" in t)
    lines = [ln for ln in text.splitlines() if ln[:1].isdigit()]
    btc_line = next(ln for ln in lines if "BTCUSDT" in ln)
    print("HELD_ESTIMATE_BTC:\n", btc_line)
    assert "สัญญาณ SHORT" in btc_line
    assert "เสี่ยง ~" in btc_line
    assert "(ประมาณ)" in btc_line
    assert "ไม่มี stop" in btc_line
    conn.close()


def test_held_row_with_stop_risk_not_estimate(tmp_path: Path) -> None:
    """Held with a protective stop: risk % is exact, not approximate wording."""
    conn = open_db(tmp_path / "held_exact.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    btc_pos = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    btc_stop = {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "stopPrice": "97",
        "reduceOnly": True,
        "positionSide": "BOTH",
    }
    _seed_fresh(conn, symbol="BTCUSDT", action="short", confidence=0.80, invalidation=103.0, now=now)
    _seed_fresh(conn, symbol="ETHUSDT", action="short", confidence=0.70, invalidation=2060.0, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc_pos],
        orders=[btc_stop],
        marks={"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("2000")},
        steps={"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.001")},
    )
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    assert messages
    text = next(t for t, _m in messages if "🔎 เทรนด์เหรียญ" in t)
    lines = [ln for ln in text.splitlines() if ln[:1].isdigit()]
    btc_line = next(ln for ln in lines if "BTCUSDT" in ln)
    print("HELD_EXACT_BTC:\n", btc_line)
    assert "เสี่ยง 0.3%" in btc_line
    assert "(ประมาณ)" not in btc_line
    assert "สัญญาณ SHORT" in btc_line
    conn.close()


def test_openable_risk_matches_requote_capped_idea(tmp_path: Path) -> None:
    """Ranking risk % matches idea-block loss after re-quote cap to a prior sent idea."""
    conn = open_db(tmp_path / "requote_parity.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    _seed_fresh(conn, symbol="ADAUSDT", action="short", confidence=0.85, invalidation=0.42, now=now)
    first = size_signal(
        symbol="ADAUSDT",
        side="short",
        entry=Decimal("0.40"),
        stop=Decimal("0.42"),
        balance=Decimal("1000"),
        risk_pct=Decimal("0.5"),
        step_size=Decimal("1"),
    )
    assert first is not None
    insert_signal(
        conn,
        first,
        status="sent",
        created_at_ms=now - 3_600_000,
        expires_at_ms=now + 3_600_000,
        sent_at_ms=now - 3_600_000,
    )
    fake = FakeFutures(
        balance=Decimal("1000"),
        marks={"ADAUSDT": Decimal("0.40")},
        steps={"ADAUSDT": Decimal("1")},
    )
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    ranking = messages[0][0]
    lines = [ln for ln in ranking.splitlines() if ln[:1].isdigit()]
    ada_line = next(ln for ln in lines if "ADAUSDT" in ln)
    print("REQUOTE_RANK_ADA:\n", ada_line)
    assert "เสี่ยง 0.5%" in ada_line
    assert len(messages) >= 2
    idea = messages[1][0]
    print("REQUOTE_IDEA_ADA:\n", idea)
    m = re.search(r"ถ้าชน stop เสีย: [0-9.]+ USDT \(([0-9.]+)%\)", idea)
    assert m is not None
    assert float(m.group(1)) == pytest.approx(0.5, abs=0.05)
    conn.close()


def test_openable_risk_after_margin_shrink(tmp_path: Path) -> None:
    """Lone admit shrunk by assign_shared_leverage: ranking risk uses post-shrink loss."""
    conn = open_db(tmp_path / "margin_shrink.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    # entry 2000, stop 2060 → r=60; risk 1% of 1000 → loss≈10, notional≈332.
    # available 20 → needs L>5 → shrink to notional 100, loss=3 → 0.3%.
    _seed_fresh(conn, symbol="ETHUSDT", action="short", confidence=0.90, invalidation=2060.0, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        available=Decimal("20"),
        marks={"ETHUSDT": Decimal("2000")},
        steps={"ETHUSDT": Decimal("0.001")},
    )
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    admitted = list(scan["admitted"])
    assert len(admitted) == 1
    cand = next(c for c in scan["candidates"] if c.sized.symbol == "ETHUSDT")
    shrunk = admitted[0].sized
    assert shrunk.loss_at_stop < cand.sized.loss_at_stop
    assert "margin_cap" in shrunk.reduce_reasons
    expected_pct = (shrunk.loss_at_stop / Decimal("1000")) * Decimal("100")
    expected_s = f"{float(expected_pct):.1f}"
    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    ranking = messages[0][0]
    lines = [ln for ln in ranking.splitlines() if ln[:1].isdigit()]
    eth_line = next(ln for ln in lines if "ETHUSDT" in ln)
    print("MARGIN_SHRINK_ETH:\n", eth_line)
    assert f"เสี่ยง {expected_s}%" in eth_line
    conn.close()


def test_reason_label_single_source() -> None:
    for k in ON_DEMAND_REASON_TH:
        assert _reason_line("X", k) == f"X {trend_view.ON_DEMAND_REASON_TH[k]}"
    assert _reason_line("X", "mark:ReadTimeout") == "X อ่านราคาไม่ได้"
    assert _reason_line("X", "weird") == "X weird"
    menu_src = Path(__file__).resolve().parents[1] / "src" / "jarvise_assist" / "menu.py"
    assert "ON_DEMAND_REASON_TH: dict" not in menu_src.read_text(encoding="utf-8")


def test_build_trend_rows_size_failed_uses_crossed_stop_label(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "size_failed_label.db")
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    _seed_fresh(
        conn,
        symbol="BTCUSDT",
        action="short",
        confidence=0.70,
        invalidation=103.0,
        now=now,
    )
    rows, _footer = build_trend_rows(
        conn,
        {
            "balance_usdt": "1000",
            "max_risk_pct": "6",
            "skipped": [{"symbol": "BTCUSDT", "reason": "size_failed"}],
        },
        {},
        now,
    )
    btc = next(row for row in rows if row.symbol == "BTCUSDT")
    assert btc.status == "⛔ ราคาทะลุ stop เดิมแล้ว หรือไม้เล็กเกินไป · รอสัญญาณใหม่"
    conn.close()


def test_scan_returns_max_risk_pct(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "max_risk.db")
    ensure_settings(conn)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    fake = FakeFutures(balance=Decimal("1000"))
    write_settings(conn, risk_pct=3.0, enabled=True)
    scan3 = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert Decimal(str(scan3["max_risk_pct"])) == Decimal("6")
    write_settings(conn, risk_pct=1.0, enabled=True)
    scan1 = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert Decimal(str(scan1["max_risk_pct"])) == Decimal("2")
    conn.close()


def test_header_reads_target_r() -> None:
    text = render_trend_ranking([], "")
    assert "เป้าอ้างอิง 2R · ไม่ได้ตั้ง TP" in text


def test_handle_menu_sends_each_message(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "menu_send.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    btc = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.01"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    _seed_fresh(conn, symbol="BTCUSDT", action="long", confidence=0.60, invalidation=99.0, now=now)
    _seed_fresh(conn, symbol="ETHUSDT", action="long", confidence=0.90, invalidation=1940.0, now=now)
    _seed_fresh(conn, symbol="SOLUSDT", action="long", confidence=0.80, invalidation=97.0, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc],
        orders=[
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "stopPrice": "99",
                "reduceOnly": True,
                "positionSide": "BOTH",
            }
        ],
        marks={"ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100"), "BTCUSDT": Decimal("100")},
        steps={"ETHUSDT": Decimal("0.001"), "SOLUSDT": Decimal("0.01")},
    )
    sent: list[tuple[str, Any]] = []

    def _send(t: str, **kw: Any) -> bool:
        sent.append((t, kw.get("reply_markup")))
        return True

    result = handle_menu_text(conn, BTN_ANYTHING, futures=fake, now_ms=now, send=_send)
    assert result["handled"] is True
    assert result.get("messages") == len(sent)
    if len(sent) >= 2:
        assert sent[0][1] is None
    conn.close()


def test_coin_trend_same_scan_cap_when_no_positions(tmp_path: Path) -> None:
    """No open positions: BTC and ETH fill this scan; the other five are not 'already holding'."""
    conn = open_db(tmp_path / "same_scan.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=3.0, enabled=True)
    now = _ms_bangkok(2026, 11, 28, 22, 3)
    marks, steps = _seed_shorts(conn, now=now, confidence=0.75)
    before = conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0]
    fake = FakeFutures(balance=Decimal("1000"), marks=marks, steps=steps)
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert scan["existing"] == []
    assert [c.sized.symbol for c in scan["admitted"]] == ["BTCUSDT", "ETHUSDT"]
    assert not any(row.get("reason") == "open_position" for row in scan["skipped"])
    assert conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0] == before

    messages = render_coin_trend(conn, futures=fake, now_ms=now)
    assert len(messages) == 2
    ranking, markup = messages[0]
    assert markup is None
    lines = _ranking_lines(ranking)
    assert [ln.split()[1] for ln in lines] == [
        "BTCUSDT",
        "ETHUSDT",
        "SOLUSDT",
        "BNBUSDT",
        "ADAUSDT",
        "DOGEUSDT",
        "XRPUSDT",
    ]
    assert "✅ เปิดได้" in _row(lines, "BTCUSDT")
    assert "✅ เปิดได้" in _row(lines, "ETHUSDT")
    for sym in ("SOLUSDT", "BNBUSDT", "ADAUSDT", "DOGEUSDT", "XRPUSDT"):
        row = _row(lines, sym)
        assert _SCAN_CAP in row
        assert _HELD_CAP not in row
        assert "ความเสี่ยงรวมเกิน" not in row
    assert conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0] == before
    assert _RAW_REASON_KEYS.search(ranking) is None
    conn.close()


def test_coin_trend_held_cap_when_two_positions_open(tmp_path: Path) -> None:
    """Two open universe positions: a new floor-passing coin says the book is already full."""
    conn = open_db(tmp_path / "held_full.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 28, 22, 3)
    marks, steps = _seed_shorts(conn, now=now, confidence=0.75)
    positions = [
        FuturesPosition(
            symbol="BTCUSDT",
            position_side="BOTH",
            position_amt=Decimal("0.01"),
            entry_price=Decimal("100"),
            mark_price=Decimal("100"),
            update_time_ms=now,
        ),
        FuturesPosition(
            symbol="ETHUSDT",
            position_side="BOTH",
            position_amt=Decimal("0.01"),
            entry_price=Decimal("2000"),
            mark_price=Decimal("2000"),
            update_time_ms=now,
        ),
    ]
    orders = [
        {
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_MARKET",
            "stopPrice": "99",
            "reduceOnly": True,
            "positionSide": "BOTH",
        },
        {
            "symbol": "ETHUSDT",
            "side": "SELL",
            "type": "STOP_MARKET",
            "stopPrice": "1980",
            "reduceOnly": True,
            "positionSide": "BOTH",
        },
    ]
    fake = FakeFutures(balance=Decimal("1000"), positions=positions, orders=orders, marks=marks, steps=steps)
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert {idea.symbol for idea in scan["existing"]} == {"BTCUSDT", "ETHUSDT"}
    assert scan["admitted"] == []
    open_skips = {row["symbol"] for row in scan["skipped"] if row.get("reason") == "open_position"}
    assert open_skips == {"BTCUSDT", "ETHUSDT"}

    ranking = render_coin_trend(conn, futures=fake, now_ms=now)[0][0]
    lines = _ranking_lines(ranking)
    for sym in ("SOLUSDT", "BNBUSDT", "ADAUSDT", "DOGEUSDT", "XRPUSDT"):
        row = _row(lines, sym)
        assert _HELD_CAP in row
        assert _SCAN_CAP not in row
        assert "ความเสี่ยงรวมเกิน" not in row
    conn.close()


def test_coin_trend_mixed_one_open_uses_same_scan_cap(tmp_path: Path) -> None:
    """One open position leaves one slot; later coins are blocked by this scan, not a full book."""
    conn = open_db(tmp_path / "mixed_cap.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 28, 22, 3)
    marks, steps = _seed_shorts(
        conn,
        now=now,
        confidence=0.75,
        symbols=("ETHUSDT", "SOLUSDT", "BNBUSDT", "ADAUSDT"),
        conf_by_symbol={
            "ETHUSDT": 0.90,
            "SOLUSDT": 0.85,
            "BNBUSDT": 0.80,
            "ADAUSDT": 0.75,
        },
    )
    _seed_fresh(conn, symbol="BTCUSDT", action="long", confidence=0.60, invalidation=99.0, now=now)
    marks["BTCUSDT"] = Decimal("100")
    btc = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("0.01"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    orders = [
        {
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_MARKET",
            "stopPrice": "99",
            "reduceOnly": True,
            "positionSide": "BOTH",
        }
    ]
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc],
        orders=orders,
        marks=marks,
        steps=steps,
    )
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert len(scan["existing"]) == 1
    assert [c.sized.symbol for c in scan["admitted"]] == ["ETHUSDT"]
    ranking = render_coin_trend(conn, futures=fake, now_ms=now)[0][0]
    lines = _ranking_lines(ranking)
    assert "✅ เปิดได้" in _row(lines, "ETHUSDT")
    for sym in ("SOLUSDT", "BNBUSDT", "ADAUSDT"):
        row = _row(lines, sym)
        assert _SCAN_CAP in row
        assert "ถืออยู่ครบ" not in row
    assert "ถืออยู่ครบ" not in ranking
    conn.close()


def test_on_demand_ignores_sent_ideas_for_slots(tmp_path: Path) -> None:
    """Sent XRP/DOGE inside the lookback do not occupy on-demand slots."""
    conn = open_db(tmp_path / "ondemand_sent.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=3.0, enabled=True)
    now = _ms_bangkok(2026, 11, 28, 22, 3)
    balance = Decimal("1000")
    _insert_sent_short(conn, symbol="XRPUSDT", now=now, balance=balance, risk_pct=Decimal("0.5"))
    _insert_sent_short(conn, symbol="DOGEUSDT", now=now, balance=balance, risk_pct=Decimal("0.5"))
    marks, steps = _seed_shorts(conn, now=now, confidence=0.75)
    before = conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0]
    assert before == 2
    fake = FakeFutures(balance=balance, marks=marks, steps=steps)
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert scan["existing"] == []
    assert [c.sized.symbol for c in scan["admitted"]] == ["BTCUSDT", "ETHUSDT"]
    assert not any(row.get("reason") == "open_position" for row in scan["skipped"])
    assert conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0] == before
    ranking = render_coin_trend(conn, futures=fake, now_ms=now)[0][0]
    lines = _ranking_lines(ranking)
    assert "✅ เปิดได้" in _row(lines, "BTCUSDT")
    assert "✅ เปิดได้" in _row(lines, "ETHUSDT")
    for sym in ("SOLUSDT", "BNBUSDT", "ADAUSDT", "DOGEUSDT", "XRPUSDT"):
        row = _row(lines, sym)
        assert _SCAN_CAP in row
        assert _HELD_CAP not in row
    conn.close()


def test_scheduled_scan_counts_sent_ideas_as_existing_slots(tmp_path: Path) -> None:
    """Scheduled scan still counts unexpired sent ideas, so a third candidate is held-full."""
    conn = open_db(tmp_path / "scheduled_sent.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=3.0, enabled=True)
    now = _ms_bangkok(2026, 11, 28, 22, 3)
    balance = Decimal("1000")
    _insert_sent_short(conn, symbol="XRPUSDT", now=now, balance=balance, risk_pct=Decimal("0.5"))
    _insert_sent_short(conn, symbol="DOGEUSDT", now=now, balance=balance, risk_pct=Decimal("0.5"))
    marks, steps = _seed_shorts(
        conn,
        now=now,
        confidence=0.90,
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    )
    before = conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0]
    fake = FakeFutures(balance=balance, marks=marks, steps=steps)
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=False)
    assert {idea.symbol for idea in scan["existing"]} == {"XRPUSDT", "DOGEUSDT"}
    assert scan["admitted"] == []
    assert {c.sized.symbol for c in scan["rejected"]} == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}
    explains = explain_risk_rejections(
        scan["existing"],
        scan["candidates"],
        scan["rejected"],
        Decimal(str(scan["balance_usdt"])),
        max_risk_pct=Decimal(str(scan["max_risk_pct"])),
    )
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        assert explains[sym].kind == "slot_cap"
        assert _format_risk_status(explains[sym]) == _HELD_CAP
    assert conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0] == before
    conn.close()


def test_risk_budget_label_when_slot_still_free(tmp_path: Path) -> None:
    """One open idea leaves a slot, but its risk still blocks the next coin on the 6% cap."""
    conn = open_db(tmp_path / "budget_slot_free.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=3.0, enabled=True)
    now = _ms_bangkok(2026, 11, 17, 12, 0)
    btc = FuturesPosition(
        symbol="BTCUSDT",
        position_side="BOTH",
        position_amt=Decimal("1"),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        update_time_ms=now,
    )
    orders = [
        {
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_MARKET",
            "stopPrice": "69.99",
            "reduceOnly": True,
            "positionSide": "BOTH",
        }
    ]
    _seed_fresh(conn, symbol="BTCUSDT", action="long", confidence=0.72, invalidation=69.99, now=now)
    _seed_fresh(conn, symbol="ETHUSDT", action="short", confidence=0.90, invalidation=2060.0, now=now)
    fake = FakeFutures(
        balance=Decimal("1000"),
        positions=[btc],
        orders=orders,
        marks={"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("2000")},
        steps={"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.001")},
    )
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert len(scan["existing"]) == 1
    assert scan["admitted"] == []
    assert [c.sized.symbol for c in scan["rejected"]] == ["ETHUSDT"]
    ranking = render_coin_trend(conn, futures=fake, now_ms=now)[0][0]
    eth = _row(_ranking_lines(ranking), "ETHUSDT")
    assert "เกิน 6%" in eth
    assert "ใช้อยู่" in eth
    assert "ไม้นี้" in eth
    assert _HELD_CAP not in eth
    assert _SCAN_CAP not in eth
    assert "ครบ 2 ไม้แล้ว" not in eth
    conn.close()


def _small_idea(symbol: str, rank: int) -> SignalCandidate:
    """Equal-confidence idea whose cash risk is about 1 USDT, under a 6% budget."""
    return SignalCandidate(
        sized=SizedSignal(
            symbol=symbol,
            side="long",
            entry=Decimal("100"),
            stop=Decimal("99"),
            target=Decimal("102"),
            qty=Decimal("1"),
            notional=Decimal("100"),
            leverage=1,
            loss_at_stop=Decimal("1"),
            risk_pct=Decimal("1"),
            r_distance=Decimal("1"),
            leverage_capped=False,
            uncapped_leverage=1,
            analysis_id=None,
        ),
        confidence=0.80,
        symbol_rank=rank,
    )


def test_env_cap_three_admits_three_and_labels_the_fourth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", "3")
    symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT")
    candidates = [_small_idea(sym, rank) for rank, sym in enumerate(symbols)]
    balance = Decimal("1000")
    admitted, rejected = admit_signals(
        existing=[],
        candidates=candidates,
        balance=balance,
        max_risk_pct=Decimal("6"),
    )
    assert [c.sized.symbol for c in admitted] == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert [c.sized.symbol for c in rejected] == ["BNBUSDT"]
    explains = explain_risk_rejections(
        [],
        candidates,
        rejected,
        balance,
        max_risk_pct=Decimal("6"),
    )
    assert explains["BNBUSDT"].kind == "scan_cap"
    assert explains["BNBUSDT"].max_ideas == 3
    assert _format_risk_status(explains["BNBUSDT"]) == "⛔ ไม่ข้ามลำดับ — รอบนี้เลือกครบ 3 ไม้แล้ว"
    held = [
        ExistingIdea(symbol="BTCUSDT", side="long", risk_usdt=Decimal("1")),
        ExistingIdea(symbol="ETHUSDT", side="long", risk_usdt=Decimal("1")),
        ExistingIdea(symbol="SOLUSDT", side="long", risk_usdt=Decimal("1")),
    ]
    _admitted, held_rejected = admit_signals(
        existing=held,
        candidates=candidates[:1],
        balance=balance,
        max_risk_pct=Decimal("6"),
    )
    held_explain = explain_risk_rejections(
        held,
        candidates[:1],
        held_rejected,
        balance,
        max_risk_pct=Decimal("6"),
    )
    assert held_explain["BTCUSDT"].kind == "slot_cap"
    assert _format_risk_status(held_explain["BTCUSDT"]) == "⛔ ถืออยู่ครบ 3 ไม้แล้ว"


def test_explicit_max_ideas_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", "3")
    candidates = [_small_idea(sym, rank) for rank, sym in enumerate(("BTCUSDT", "ETHUSDT", "SOLUSDT"))]
    admitted, rejected = admit_signals(
        existing=[],
        candidates=candidates,
        balance=Decimal("1000"),
        max_ideas=2,
        max_risk_pct=Decimal("6"),
    )
    assert [c.sized.symbol for c in admitted] == ["BTCUSDT", "ETHUSDT"]
    assert [c.sized.symbol for c in rejected] == ["SOLUSDT"]
    held = [
        ExistingIdea(symbol=sym, side="long", risk_usdt=Decimal("1"))
        for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT")
    ]
    explains = explain_risk_rejections(
        held,
        candidates[:1],
        candidates[:1],
        Decimal("1000"),
        max_ideas=4,
        max_risk_pct=Decimal("6"),
    )
    assert explains["BTCUSDT"].kind == "slot_cap"
    assert explains["BTCUSDT"].max_ideas == 4
    assert _format_risk_status(explains["BTCUSDT"]) == "⛔ ถืออยู่ครบ 4 ไม้แล้ว"


@pytest.mark.parametrize("raw", ["0", "-1", "2.5", "abc"])
def test_invalid_main_cap_falls_back_to_two(
    raw: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cap_env._WARNED.clear()
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", raw)
    candidates = [_small_idea(sym, rank) for rank, sym in enumerate(("BTCUSDT", "ETHUSDT", "SOLUSDT"))]
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.cap_env"):
        assert max_open_ideas() == MAX_OPEN_IDEAS
        admitted, rejected = admit_signals(
            existing=[],
            candidates=candidates,
            balance=Decimal("1000"),
            max_risk_pct=Decimal("6"),
        )
        explains = explain_risk_rejections(
            [],
            candidates,
            rejected,
            Decimal("1000"),
            max_risk_pct=Decimal("6"),
        )
    assert [c.sized.symbol for c in admitted] == ["BTCUSDT", "ETHUSDT"]
    assert _format_risk_status(explains["SOLUSDT"]) == _SCAN_CAP
    assert any("JARVISE_ASSIST_MAX_OPEN_IDEAS" in rec.getMessage() for rec in caplog.records)


def test_blank_main_cap_is_two_without_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cap_env._WARNED.clear()
    monkeypatch.delenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", raising=False)
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.cap_env"):
        assert max_open_ideas() == 2
        assert max_open_ideas({}) == 2
        assert max_open_ideas({"JARVISE_ASSIST_MAX_OPEN_IDEAS": "   "}) == 2
    assert caplog.records == []


def test_oversized_digit_cap_env_falls_back_to_two(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    limit = sys.get_int_max_str_digits()
    assert limit > 0
    raw = "0" * (limit + 1)
    with pytest.raises(ValueError):
        int(raw)
    cap_env._WARNED.clear()
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", raw)
    monkeypatch.setenv("JARVISE_QUICK_SAME_SIDE_CAP", raw)
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.cap_env"):
        assert max_open_ideas() == 2
        assert quick_same_side_cap() == 2
    messages = [rec.getMessage() for rec in caplog.records]
    assert any("JARVISE_ASSIST_MAX_OPEN_IDEAS" in message for message in messages)
    assert any("JARVISE_QUICK_SAME_SIDE_CAP" in message for message in messages)


def test_invalid_main_cap_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    cap_env._WARNED.clear()
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.cap_env"):
        assert max_open_ideas({"JARVISE_ASSIST_MAX_OPEN_IDEAS": "abc"}) == 2
        assert max_open_ideas({"JARVISE_ASSIST_MAX_OPEN_IDEAS": "abc"}) == 2
    hits = [rec for rec in caplog.records if "JARVISE_ASSIST_MAX_OPEN_IDEAS" in rec.getMessage()]
    assert len(hits) == 1


def test_coin_trend_held_cap_follows_env_three(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", "3")
    conn = open_db(tmp_path / "held_three.db")
    ensure_settings(conn)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 28, 22, 3)
    marks, steps = _seed_shorts(conn, now=now, confidence=0.75)
    positions = []
    orders = []
    for sym, amt, entry, stop in (
        ("BTCUSDT", "0.01", "100", "99"),
        ("ETHUSDT", "0.01", "2000", "1980"),
        ("SOLUSDT", "0.1", "100", "99"),
    ):
        positions.append(
            FuturesPosition(
                symbol=sym,
                position_side="BOTH",
                position_amt=Decimal(amt),
                entry_price=Decimal(entry),
                mark_price=Decimal(entry),
                update_time_ms=now,
            )
        )
        orders.append(
            {
                "symbol": sym,
                "side": "SELL",
                "type": "STOP_MARKET",
                "stopPrice": stop,
                "reduceOnly": True,
                "positionSide": "BOTH",
            }
        )
    fake = FakeFutures(balance=Decimal("10000"), positions=positions, orders=orders, marks=marks, steps=steps)
    scan = scan_signal_candidates(conn, futures=fake, now_ms=now, persist=False, on_demand=True)
    assert {idea.symbol for idea in scan["existing"]} == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}
    assert scan["admitted"] == []
    ranking = render_coin_trend(conn, futures=fake, now_ms=now)[0][0]
    lines = _ranking_lines(ranking)
    held = "⛔ ถืออยู่ครบ 3 ไม้แล้ว"
    for sym in ("BNBUSDT", "ADAUSDT", "DOGEUSDT", "XRPUSDT"):
        row = _row(lines, sym)
        assert held in row
        assert _HELD_CAP not in row
        assert _SCAN_CAP not in row
    conn.close()
