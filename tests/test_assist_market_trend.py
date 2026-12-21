"""Display-only market cache rows and owner-only Quick navigation."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures, _ms_bangkok
from tests.test_assist_coin_trend import _seed_fresh
from tests.test_assist_quick_coin_picker import _perp, _seed_analysis

from jarvise_analyze.engine import CONFIDENCE_THRESHOLD
from jarvise_assist import ASSIST_SYMBOLS, market_scan
from jarvise_assist.explore import explore_db_path
from jarvise_assist.listen import process_update
from jarvise_assist.menu import _render_main_coin_trend, render_anything_now, render_coin_trend
from jarvise_assist.quick_config import set_quick_config
from jarvise_assist.quick_execute import symbol_in_quick_exec_universe
from jarvise_assist.quick_regime import quick_side_risk, quick_trend_4h
from jarvise_assist.store import ensure_settings, insert_explore_symbol, write_settings
from jarvise_assist.trend_view import MARKET_TREND_ROW_CAP, MARKET_TREND_STALE
from jarvise_ingest.db import open_db

NOW = _ms_bangkok(2026, 12, 19, 12, 0)
HOUR = 3_600_000


def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
    pytest.fail("unexpected scan, registration, or order call")


@pytest.fixture(autouse=True)
def _guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "on")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "off")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "off")
    monkeypatch.setattr(market_scan, "run_market_scan", _forbidden)
    monkeypatch.setattr("jarvise_assist.quick_m1a1.create_quick_registration", _forbidden)


@pytest.fixture
def conn(tmp_path: Path):
    with closing(open_db(tmp_path / "jarvise.db")) as db:
        ensure_settings(db)
        write_settings(db, enabled=True)
        yield db


def _cache(
    tmp_path: Path,
    rows: list[tuple[str, float, float, str, str | None]],
    *,
    status: str = "complete",
    age: int = HOUR,
    top_n: int = 40,
) -> None:
    path = market_scan.market_scan_db_path(tmp_path / "jarvise.db")
    with closing(sqlite3.connect(path)) as db:
        db.executescript(market_scan._SCAN_SCHEMA)
        db.execute(
            "INSERT INTO scan_run VALUES (1, ?, ?, ?, ?)", (NOW - age - 1000, NOW - age, top_n, status)
        )
        db.executemany(
            "INSERT INTO scan_row VALUES (1, ?, ?, ?, 200, ?, 'trend', ?, ?, ?)",
            [
                (i, sym, volume, action, confidence, NOW - 4 * HOUR, skip)
                for i, (sym, confidence, volume, action, skip) in enumerate(rows, 1)
            ],
        )
        db.commit()


def _main(conn: Any) -> FakeFutures:
    _seed_fresh(conn, symbol="BTCUSDT", action="long", confidence=0.8, invalidation=97, now=NOW)
    return FakeFutures(marks={"BTCUSDT": Decimal("100")}, steps={"BTCUSDT": Decimal("0.001")})


def test_flag_off_preserves_main_messages_byte_for_byte(conn: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _main(conn)
    expected = _render_main_coin_trend(conn, futures=fake, now_ms=NOW)
    monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "off")
    monkeypatch.setattr("jarvise_assist.menu.latest_scan", _forbidden)
    actual = render_coin_trend(conn, futures=fake, now_ms=NOW)
    assert actual == expected
    assert render_anything_now(conn, futures=fake, now_ms=NOW) == expected[-1]
    assert actual == [
        (
            "🔎 เทรนด์เหรียญ · เรียงตามความมั่นใจ (สูง→ต่ำ)\n"
            "ความมั่นใจไม่ใช่โอกาสชนะ · เป้า 2R ทุกไม้\n"
            "1. BTCUSDT LONG · มั่นใจ 0.80 · stop ห่าง 3.0% · เสี่ยง 1.0% → ✅ เปิดได้ ↓ · "
            "🧪 ตัวกรองทดลอง: ประเมินไม่ได้ (อ่านข้อมูลไม่ครบ)\n"
            "ไม่มีสัญญาณ: ETHUSDT ไม่มีแนวโน้ม · SOLUSDT ไม่มีแนวโน้ม · BNBUSDT ไม่มีแนวโน้ม · "
            "ADAUSDT ไม่มีแนวโน้ม · DOGEUSDT ไม่มีแนวโน้ม · XRPUSDT ไม่มีแนวโน้ม\n"
            "ตัวกรองทดลอง — ยังไม่ล็อกการเข้าไม้",
            None,
        ),
        (
            "🔺 BTCUSDT · LONG (4h)\n"
            "เข้า: 100.00000000\n"
            "Stop: 97.00000000 (-3.0%)\n"
            "เป้า: 106.00000000 (2R)\n"
            "ขนาด: 3.205 BTC ≈ 320.5 USDT\n"
            "ฐาน: Futures 1000 USDT × 1% = งบ 10 USDT\n"
            "Leverage ที่ต้องใช้: 1x (isolated — บัญชีต้องเป็น Single-Asset ไม่ใช่ Multi-Assets)\n"
            "margin ≈ 320.5 USDT\n"
            "ถ้าชน stop เสีย: 9.62 USDT (0.96%)\n"
            "ราคานี้ถึง 12:25 · กดหลังจากนั้นบอทคิดราคาใหม่\n"
            "ตั้ง Stop-Market (Reduce-Only, trigger = Mark Price) ทันทีหลังเข้า\n"
            "ตั้ง TP เป็น Mark Price เช่นกัน\n"
            "ตั้ง TP/SL ที่เดียว (ใน order หรือ Position TP/SL) — ตั้งทั้งสองที่จะได้ stop 2 ตัว\n"
            "🧪 ตัวกรองทดลอง: ประเมินไม่ได้ (อ่านข้อมูลไม่ครบ)\n"
            "ตัวกรองทดลอง — ยังไม่ล็อกการเข้าไม้",
            None,
        ),
    ]


def test_cache_ranking_excludes_core_applies_floor_and_caps_rows(conn: Any, tmp_path: Path) -> None:
    rows = [
        ("LOWUSDT", CONFIDENCE_THRESHOLD - 0.01, 999_000_000, "long", None),
        ("FLATUSDT", 1, 999_000_000, "flat", None),
        ("SKIPUSDT", 1, 999_000_000, "long", "fetch_error"),
        *((sym, 1, 999_000_000, "long", None) for sym in ASSIST_SYMBOLS),
        ("ALPHAUSDT", 0.92, 20_000_000, "short", None),
        ("BETAUSDT", 0.92, 40_000_000, "long", None),
        ("GAMMAUSDT", CONFIDENCE_THRESHOLD, 60_000_000, "long", None),
        *((f"COIN{i}USDT", 0.7, float(i * 1_000_000), "long", None) for i in range(16)),
    ]
    _cache(tmp_path, rows)
    fake = _main(conn)
    expected = _render_main_coin_trend(conn, futures=fake, now_ms=NOW)
    actual = render_coin_trend(conn, futures=fake, now_ms=NOW)
    assert actual[:-1] == expected
    body, keyboard = actual[-1]
    assert body.startswith("🌐 ทั้งตลาด · top 40 ตาม volume 24h\nอัปเดต 11:00 · อายุ 1.0 ชม.")
    ranked = [line.split()[1] for line in body.splitlines()[2:]]
    assert len(ranked) == MARKET_TREND_ROW_CAP == 15
    assert ranked[:3] == ["BETAUSDT", "ALPHAUSDT", "COIN15USDT"]
    assert not set(ranked) & set(ASSIST_SYMBOLS)
    assert not set(ranked) & {"LOWUSDT", "FLATUSDT", "SKIPUSDT"}
    assert "1. BETAUSDT ⬆️ 92% · vol 40.0M USDT" in body
    assert "2. ALPHAUSDT ⬇️ 92% · vol 20.0M USDT" in body
    assert keyboard is not None
    buttons = [button for row in keyboard["inline_keyboard"] for button in row]
    assert [button["callback_data"] for button in buttons] == [f"qk:ts:{sym}" for sym in ranked]
    assert all(len(row) == 3 for row in keyboard["inline_keyboard"])
    assert all(len(button["callback_data"].encode()) <= 64 for button in buttons)
    assert render_anything_now(conn, futures=fake, now_ms=NOW) == expected[-1]


def test_partial_scoring_floor_boundary_and_callback_length(conn: Any, tmp_path: Path) -> None:
    long_symbol = "X" * 64 + "USDT"
    _cache(
        tmp_path,
        [
            ("EDGEUSDT", CONFIDENCE_THRESHOLD, 8_000_000, "long", None),
            (long_symbol, 0.95, 1_000_000, "short", None),
            ("FLATUSDT", 0.6, 2_000_000, "flat", None),
            ("SKIPUSDT", 0.9, 2_000_000, "long", "fetch_error"),
        ],
        status="partial",
        top_n=10,
        age=market_scan.MARKET_SCAN_MAX_AGE_MS,
    )
    body, keyboard = render_coin_trend(conn, futures=FakeFutures(), now_ms=NOW)[-1]
    assert "สแกนไม่ครบ 3/10" in body
    assert long_symbol in body and "EDGEUSDT" in body
    assert keyboard == {"inline_keyboard": [[{"text": "⚡ EDGEUSDT", "callback_data": "qk:ts:EDGEUSDT"}]]}


@pytest.mark.parametrize("cache_state", ["missing", "stale", "empty", "error"])
def test_empty_or_unreadable_market_cache_has_no_buttons(conn: Any, tmp_path: Path, cache_state: str) -> None:
    if cache_state == "stale":
        _cache(
            tmp_path, [("AAAUSDT", 0.9, 3_000_000, "long", None)], age=market_scan.MARKET_SCAN_MAX_AGE_MS + 1
        )
    elif cache_state == "empty":
        _cache(tmp_path, [("AAAUSDT", 0.1, 3_000_000, "long", None)])
    elif cache_state == "error":
        market_scan.market_scan_db_path(tmp_path / "jarvise.db").write_text("corrupt")
    body, keyboard = render_coin_trend(conn, futures=FakeFutures(), now_ms=NOW)[-1]
    assert keyboard is None
    if cache_state == "empty":
        assert "ทั้งตลาดยังไม่มีเหรียญที่เทรนด์ชัด" in body
    else:
        assert body == MARKET_TREND_STALE


class _NoOrderFutures:
    def mark_price(self, symbol: str) -> Decimal:
        return Decimal("100")

    def __getattr__(self, name: str) -> Any:
        return _forbidden


def _tap(
    conn: Any, symbol: str, *, lookup: Any, chat: int = 42
) -> tuple[dict[str, Any], list[Any], list[Any]]:
    sent: list[Any] = []
    answers: list[Any] = []
    result = process_update(
        conn,
        {
            "callback_query": {
                "id": "tap",
                "data": f"qk:ts:{symbol}",
                "message": {"chat": {"id": chat}, "message_id": 1},
            }
        },
        send=lambda text, **kw: sent.append((text, kw)),
        answer=lambda _id, **kw: answers.append(kw.get("text")),
        edit=_forbidden,
        futures=_NoOrderFutures(),
        explore_lookup=lookup,
        now_ms_value=NOW,
    )
    return result, sent, answers


def test_market_tap_opens_existing_side_picker_without_registration(conn: Any) -> None:
    before = conn.execute("SELECT COUNT(*) FROM assist_quick_registration").fetchone()[0]
    result, sent, answers = _tap(conn, "LINKUSDT", lookup=_perp)
    assert result == {"ok": True, "step": "pick_side", "symbol": "LINKUSDT"}
    assert answers == [None]
    assert "⚡ LINKUSDT" in sent[0][0]
    assert "mark 100" in sent[0][0]
    callbacks = [btn["callback_data"] for row in sent[0][1]["reply_markup"]["inline_keyboard"] for btn in row]
    assert f"qk:sd:l:LINKUSDT:{NOW // 1000}" in callbacks
    assert f"qk:sd:s:LINKUSDT:{NOW // 1000}" in callbacks
    assert conn.execute("SELECT COUNT(*) FROM assist_quick_registration").fetchone()[0] == before
    assert conn.execute("SELECT COUNT(*) FROM assist_quick_card").fetchone()[0] == 0
    assert not symbol_in_quick_exec_universe(conn, "LINKUSDT")


@pytest.mark.parametrize("chat,enabled", [(43, True), (42, False)])
def test_foreign_or_disabled_market_taps_do_not_lookup_or_send(
    conn: Any, monkeypatch: pytest.MonkeyPatch, chat: int, enabled: bool
) -> None:
    if not enabled:
        monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "off")
    result, sent, _ = _tap(conn, "LINKUSDT", lookup=_forbidden, chat=chat)
    assert not sent
    if chat == 43:
        assert result == {"ignored": "foreign_chat"}
    else:
        assert result["ok"] is False


def test_invalid_contract_refused(conn: Any) -> None:
    result, sent, answers = _tap(
        conn, "LINKUSDT", lookup=lambda sym: {**_perp(sym), "status": "PENDING_TRADING"}
    )
    assert result == {"ok": False, "reason": "contract"}
    assert not sent and answers[0]
    assert "PERPETUAL" in answers[0] or "USDT" in answers[0]


def test_quick_trend_cache_preserves_core_and_explore_precedence(
    conn: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cache(
        tmp_path,
        [
            ("BTCUSDT", 0.9, 6_000_000, "short", None),
            ("LINKUSDT", 0.9, 6_000_000, "short", None),
            ("SUIUSDT", 0.9, 6_000_000, "long", None),
            ("WIFUSDT", 0.9, 6_000_000, "short", None),
            ("FLATUSDT", 0.9, 6_000_000, "flat", None),
            ("SKIPUSDT", 0.9, 6_000_000, "long", "fetch_error"),
        ],
    )
    _seed_analysis(conn, "BTCUSDT", action="long", now_ms=NOW)
    insert_explore_symbol(conn, "LINKUSDT", NOW)
    with closing(open_db(explore_db_path(tmp_path / "jarvise.db"))) as ec:
        _seed_analysis(ec, "LINKUSDT", action="long", now_ms=NOW)
        for flag in ("off", "on"):
            monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", flag)
            assert quick_trend_4h(conn, "BTCUSDT", now_ms=NOW) == "up"
            assert quick_trend_4h(conn, "LINKUSDT", now_ms=NOW, explore_conn=ec) == "up"
        assert quick_trend_4h(conn, "SUIUSDT", now_ms=NOW) == "up"
        assert quick_trend_4h(conn, "WIFUSDT", now_ms=NOW) == "down"
        for symbol in ("FLATUSDT", "SKIPUSDT", "MISSINGUSDT"):
            assert quick_trend_4h(conn, symbol, now_ms=NOW) == "unknown"
        assert quick_trend_4h(conn, "SUIUSDT", now_ms=NOW + 5 * HOUR) == "unknown"

    eff = {"risk_used": Decimal("1"), "counter_used": Decimal("0.5")}
    assert quick_side_risk(quick_trend_4h(conn, "SUIUSDT", now_ms=NOW), "long", eff) == (False, Decimal("1"))
    monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "off")
    assert quick_trend_4h(conn, "SUIUSDT", now_ms=NOW) == "unknown"
    monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "on")
    monkeypatch.setattr(
        "jarvise_assist.quick_regime.latest_scan", lambda *a, **kw: (_ for _ in ()).throw(OSError())
    )
    assert quick_trend_4h(conn, "SUIUSDT", now_ms=NOW) == "unknown"


def test_any_universe_scan_picker_reports_actual_trend(conn: Any, tmp_path: Path) -> None:
    _cache(tmp_path, [("LINKUSDT", 0.9, 5_000_000, "long", None)])
    set_quick_config(conn, "quick_exec_universe", "any", source="test", now_ms=NOW)
    result, sent, _ = _tap(conn, "LINKUSDT", lookup=_perp)
    assert result["ok"]
    assert "ไม่ทราบเทรนด์" not in sent[0][0]
    assert "risk สวนเทรนด์" in sent[0][0]
