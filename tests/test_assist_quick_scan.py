"""Fixture-only Quick scanner screen, cache, isolation and Telegram navigation."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures
from tests.test_assist_market_trend import NOW, _cache
from tests.test_assist_quick_coin_picker import _perp, _seed_analysis

from jarvise_assist import market_scan, quick_scan
from jarvise_assist.listen import process_update
from jarvise_assist.quick import render_quick_menu
from jarvise_assist.quick_config import set_quick_config
from jarvise_assist.quick_scan import Candidate, render_card, run_scan, screen
from jarvise_assist.store import ensure_settings
from jarvise_ingest.db import MARKET_TECHNICALS_SCHEMA, connect, open_db

D = Decimal
STEP = 900_000


def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
    pytest.fail("unexpected network, order, or registration")


@pytest.fixture(autouse=True)
def _guards(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("JARVISE_ASSIST_MARKET_SCAN", "JARVISE_QUICK_SCAN"):
        monkeypatch.setenv(key, "on")
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "off")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "off")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr("jarvise_assist.execute.build_trade_client", _forbidden)
    monkeypatch.setattr("jarvise_assist.quick_m1a1.create_quick_registration", _forbidden)
    monkeypatch.setattr("httpx.Client.get", _forbidden)
    monkeypatch.setattr("jarvise_assist.listen.build_futures_client", _forbidden)
    monkeypatch.setattr(quick_scan, "build_futures_client", _Futures)


@pytest.fixture
def conn(tmp_path: Path):
    with closing(open_db(tmp_path / "jarvise.db")) as db:
        ensure_settings(db)
        yield db


def _bar(close: str = "100.5", rsi: str = "50", ema: str = "100", atr: str = "1") -> dict[str, Any]:
    return dict(close=close, ema_20=ema, atr_14=atr, rsi_14=rsi, timestamp=NOW - STEP)


@pytest.mark.parametrize(
    "side,close,rsi,reason",
    [
        ("long", "100.5", "40", None),
        ("long", "100.5", "60", None),
        ("short", "99.5", "40", None),
        ("short", "99.5", "60", None),
        ("long", "100.5001", "50", "pullback"),
        ("short", "99.4999", "50", "pullback"),
        ("long", "100.2", "39.99", "rsi"),
        ("short", "99.8", "60.01", "rsi"),
        ("long", "100", "50", "trend_side"),
        ("short", "100", "50", "trend_side"),
        ("long", "99.9", "50", "trend_side"),
        ("short", "100.1", "50", "trend_side"),
    ],
)
def test_screen_boundaries(conn: Any, side: str, close: str, rsi: str, reason: str | None) -> None:
    hit, actual = screen(
        conn, Candidate("SUIUSDT", side, 0.8, NOW - 4 * 3_600_000), _bar(close, rsi), tick=D("0.01")
    )
    assert actual == reason
    assert (hit is not None) == (reason is None)


@pytest.mark.parametrize("side,close,stop", [("long", "100.7", "99.1"), ("short", "99.7", "101.1")])
def test_tick_round_and_cap(conn: Any, side: str, close: str, stop: str) -> None:
    set_quick_config(conn, "quick_stop_far_pct", "1", source="test", now_ms=NOW)
    hit, reason = screen(
        conn,
        Candidate("SUIUSDT", side, 0.8, NOW - 4 * 3_600_000),
        _bar(close, ema="100.07", atr="5"),
        tick=D("0.1"),
    )
    assert reason is None and hit is not None
    assert D(hit["limit"]) == D("100.1")
    assert D(hit["stop"]) == D(stop)
    assert abs(D(hit["limit"]) - D(hit["stop"])) <= D(hit["limit"]) / 100
    sign = 1 if side == "long" else -1
    assert D(hit["tp1"]) == D("100.1") + sign * D("1")
    assert D(hit["tp2"]) == D("100.1") + sign * D("2")


class _Futures(FakeFutures):
    def exchange_symbol(self, symbol: str) -> dict[str, Any]:
        return _perp(symbol)

    def __getattr__(self, name: str) -> Any:
        return _forbidden


class _Public:
    def __init__(self, *, shorts: set[str] | None = None, crossed: set[str] | None = None):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.shorts = shorts or set()
        self.crossed = crossed or set()
        self.lock = threading.Lock()

    def __call__(self, path: str, params: dict[str, Any], timeout: float) -> Any:
        assert 0 < timeout <= quick_scan.REFRESH_BUDGET_S
        with self.lock:
            self.calls.append((path, params))
        symbol = params["symbol"]
        if path.endswith("/klines"):
            assert params["interval"] == "15m"
            forming = params["endTime"] + 1
            sign = -1 if symbol in self.shorts else 1
            closes = [100 + sign * (0.5 if i % 2 else -0.5) for i in range(199)] + [100 + sign * 0.3]
            rows = []
            for i, close in enumerate(closes):
                at = forming - STEP * (200 - i)
                rows.append([at, close, close + 0.6, close - 0.6, close, 10, at + STEP - 1])
            return rows[-params["limit"] :]
        if path.endswith("/bookTicker"):
            return (
                {"bidPrice": "99.8", "askPrice": "99.9"}
                if symbol in self.crossed
                else {"bidPrice": "99.9", "askPrice": "100.1"}
            )
        if path.endswith("/premiumIndex"):
            return {"markPrice": "100"}
        pytest.fail(f"unexpected path: {path}")


def test_run_scan_cohort_and_cache_no_main_write(
    conn: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    symbols = ["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT", "EEEUSDT", "FFFUSDT", "GGGUSDT", "HHHUSDT"]
    _cache(
        tmp_path,
        [
            *((sym, 0.9 - i * 0.01, 10_000_000, "long", None) for i, sym in enumerate(symbols)),
            ("LOWUSDT", 0.54, 10_000_000, "long", None),
            ("BTCUSDT", 0.99, 10_000_000, "short", None),
        ],
    )
    _seed_analysis(conn, "BTCUSDT", action="long", now_ms=NOW)
    public = _Public(crossed={"AAAUSDT"})
    fake = _Futures(open_symbols={"HHHUSDT"}, min_qty={"BBBUSDT": D("1000000")})
    before = "\n".join(conn.iterdump())
    changes = conn.total_changes
    result = run_scan(conn, futures=fake, now_ms=NOW, get=public)
    assert result is not None and result["status"] == "complete", result
    assert result["candidates"] == 8
    assert result["misses"] == {"AAAUSDT": "marketable", "BBBUSDT": "size"}
    hits = result["hits"]
    assert len(hits) == 7 > quick_scan.CARD_CAP
    assert hits[0]["symbol"] == "BBBUSDT" and hits[0]["qty"] is None
    assert next(hit for hit in hits if hit["symbol"] == "BTCUSDT")["side"] == "long"
    assert all(hit["qty"] is not None for hit in hits[1:])
    assert all(hit["cohort"] == "quick_scan_v1" and hit["source_4h_ms"] for hit in hits)
    assert all(
        hit["best_bid"] == "99.9" and hit["best_ask"] == "100.1" and hit["mark_price"] == "100"
        for hit in hits
    )
    assert "\n".join(conn.iterdump()) == before
    assert conn.total_changes == changes
    with closing(sqlite3.connect(market_scan.market_scan_db_path(tmp_path / "jarvise.db"))) as cache:
        assert cache.execute("SELECT COUNT(*) FROM quick_scan_hit").fetchone()[0] == 7
        assert cache.execute("SELECT COUNT(*) FROM quick_scan_run").fetchone()[0] == 1
    calls = len(public.calls)
    assert run_scan(conn, futures=None, now_ms=NOW + 60_000, get=_forbidden) == result
    assert len(public.calls) == calls
    assert "ขนาด / leverage / risk: — (size)" in render_card(hits[0])[0]
    sent = []
    response = _tap(conn, fake, sent)
    assert response == {"ok": True, "step": "scanning"}
    _wait_scan()
    assert sent[0] == ("answer", None)
    assert sent[1][0] == "กำลังสแกน…"
    assert len(sent) == 3 + quick_scan.CARD_CAP
    for body, kwargs in sent[3:]:
        callbacks = {b["callback_data"] for row in kwargs["reply_markup"]["inline_keyboard"] for b in row}
        symbol = body.split()[1]
        assert callbacks == {f"qk:ts:{symbol}", "qk:scan"}
        assert all(len(cb.encode()) <= 64 for cb in callbacks)
        assert "การ์ดนี้ยังไม่ส่ง order" in body
    print("SUMMARY\n" + sent[2][0] + "\nCARD\n" + sent[4][0])


def _wait_scan() -> None:
    assert quick_scan._scan_lock.acquire(timeout=5), "background scan did not release its lock"
    quick_scan._scan_lock.release()


def _tap(conn: Any, fake: Any, sent: list[Any], *, chat: int = 42, data: str = "qk:scan") -> dict[str, Any]:
    return process_update(
        conn,
        {
            "callback_query": {
                "id": "scan",
                "data": data,
                "message": {"chat": {"id": chat}, "message_id": 1},
            }
        },
        send=lambda text, **kw: sent.append((text, kw)),
        answer=lambda _id, **kw: sent.append(("answer", kw.get("text"))),
        edit=_forbidden,
        futures=fake,
        now_ms_value=NOW,
    )


@pytest.mark.parametrize("flag", ["JARVISE_QUICK_SCAN", "JARVISE_ASSIST_MARKET_SCAN"])
def test_flag_off_removes_button_and_refuses_callback(
    conn: Any, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    assert any(
        b["callback_data"] == "qk:scan"
        for row in render_quick_menu(conn, now_ms=NOW)[1]["inline_keyboard"]
        for b in row
    )
    monkeypatch.setenv(flag, "off")
    monkeypatch.setattr(quick_scan, "run_scan", _forbidden)
    assert all(
        b["callback_data"] != "qk:scan"
        for row in render_quick_menu(conn, now_ms=NOW)[1]["inline_keyboard"]
        for b in row
    )
    sent = []
    assert _tap(conn, _Futures(), sent) == {"ok": False}
    assert len(sent) == 1 and sent[0][0] == "answer"


@pytest.mark.parametrize("stale", [False, True])
def test_missing_or_stale_market_cache(
    conn: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    if stale:
        _cache(
            tmp_path, [("AAAUSDT", 0.9, 10_000_000, "long", None)], age=market_scan.MARKET_SCAN_MAX_AGE_MS + 1
        )
    monkeypatch.setattr(quick_scan, "run_scan", _forbidden)
    sent = []
    assert _tap(conn, _Futures(), sent) == {"ok": True, "step": "scanning"}
    _wait_scan()
    assert sent == [("answer", None), ("กำลังสแกน…", {}), (quick_scan.MARKET_TREND_STALE, {})]
    assert _tap(conn, _Futures(), [], chat=43) == {"ignored": "foreign_chat"}


def test_refresh_closed_incremental_and_failure(conn: Any, tmp_path: Path) -> None:
    with closing(connect(tmp_path / "isolated.db")) as cache:
        cache.executescript(MARKET_TECHNICALS_SCHEMA)
        public = _Public()
        candles, misses = quick_scan.refresh_15m(cache, ["AAAUSDT"], NOW, get=public)
        assert not misses and candles["AAAUSDT"]["timestamp"] == NOW - STEP
        assert public.calls[0][1]["limit"] == 200
        assert cache.execute("SELECT COUNT(*) FROM market_technicals").fetchone()[0] == 200
        candles, misses = quick_scan.refresh_15m(cache, ["AAAUSDT"], NOW + STEP, get=public)
        assert not misses and candles["AAAUSDT"]["timestamp"] == NOW
        assert public.calls[-1][1]["limit"] == 2

        def broken(*args: Any) -> Any:
            raise ValueError("fetch failed")

        candles, misses = quick_scan.refresh_15m(cache, ["AAAUSDT"], NOW + STEP, get=broken)
        assert candles == {} and misses == {"AAAUSDT": "fetch_error"}


def test_callback_bytes_and_short_card(conn: Any) -> None:
    hit, reason = screen(
        conn, Candidate("X" * 64 + "USDT", "short", 0.8, NOW - STEP), _bar("99.5"), tick=D("0.01")
    )
    assert hit is not None and reason is None
    body, keyboard = render_card(hit)
    assert "SHORT" in body
    assert keyboard == {"inline_keyboard": [[{"text": "🔄 สแกนใหม่", "callback_data": "qk:scan"}]]}


def test_refresh_deadline_limits_workers_and_discards_late_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(quick_scan, "REFRESH_BUDGET_S", 0.2)
    release = threading.Event()
    lock = threading.Lock()
    starts = []
    public = _Public()

    def blocked(path: str, params: dict[str, Any], timeout: float) -> Any:
        with lock:
            starts.append(params["symbol"])
        release.wait(2)
        return public(path, params, timeout)

    symbols = [f"COIN{i}USDT" for i in range(12)]
    try:
        with closing(connect(tmp_path / "deadline.db")) as cache:
            cache.executescript(MARKET_TECHNICALS_SCHEMA)
            before = time.monotonic()
            bars, misses = quick_scan.refresh_15m(cache, symbols, NOW, get=blocked)
            assert time.monotonic() - before < 1
            assert bars == {} and misses == dict.fromkeys(symbols, "budget")
            assert 1 <= len(starts) <= 8
            assert cache.execute("SELECT COUNT(*) FROM market_technicals").fetchone()[0] == 0
    finally:
        release.set()


def test_cache_expiry_and_short_marketable(conn: Any, tmp_path: Path) -> None:
    _cache(tmp_path, [("AAAUSDT", 0.9, 10_000_000, "short", None)])
    public = _Public(shorts={"AAAUSDT"})
    fake = _Futures()
    first = run_scan(conn, futures=fake, now_ms=NOW, get=public)
    assert first is not None and first["hits"][0]["side"] == "short"
    expires = first["finished_ms"] + quick_scan.CACHE_MS
    assert run_scan(conn, futures=None, now_ms=expires - 1, get=_forbidden) == first

    def crossed(path: str, params: dict[str, Any], timeout: float) -> Any:
        if path.endswith("/bookTicker"):
            return {"bidPrice": "100.1", "askPrice": "100.2"}
        return public(path, params, timeout)

    next_run = run_scan(conn, futures=fake, now_ms=expires, get=crossed)
    assert next_run is not None and next_run["run_id"] != first["run_id"]
    assert next_run["hits"] == []
    assert next_run["misses"] == {"AAAUSDT": "marketable"}


def test_listener_returns_and_exit_proceeds_with_single_flight_scan(
    conn: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cache(tmp_path, [("SUIUSDT", 0.9, 10_000_000, "long", None)])
    entered = threading.Event()
    release = threading.Event()
    listener_client = _Futures()
    worker_client = _Futures()
    listener_thread = threading.current_thread()
    builds = []
    calls = []
    exits = []

    def factory() -> _Futures:
        builds.append(threading.current_thread())
        return worker_client

    def blocked(worker_conn: Any, *, futures: Any, now_ms: int) -> dict[str, Any]:
        calls.append((worker_conn, futures, threading.current_thread()))
        entered.set()
        assert release.wait(5), "listener never returned to release the scan"
        assert worker_conn.execute("SELECT 1").fetchone()[0] == 1
        return {"status": "complete", "candidates": 0, "hits": [], "misses": {}}

    def handle_exit(exit_conn: Any, data: str, *, read_futures: Any, **kw: Any) -> dict[str, Any]:
        exits.append((exit_conn, data, read_futures))
        return {"ok": True, "exit": True}

    monkeypatch.setattr(quick_scan, "build_futures_client", factory)
    monkeypatch.setattr(quick_scan, "run_scan", blocked)
    monkeypatch.setattr("jarvise_assist.listen.handle_exec_callback", handle_exit)
    sent = []
    try:
        assert _tap(conn, listener_client, sent) == {"ok": True, "step": "scanning"}
        assert entered.wait(5)
        assert not release.is_set()
        assert sent == [("answer", None), ("กำลังสแกน…", {})]
        assert len(calls) == 1
        worker_conn, futures, worker_thread = calls[0]
        assert worker_conn is not conn
        assert futures is worker_client and futures is not listener_client
        assert worker_thread is not listener_thread and worker_thread.daemon
        assert builds == [worker_thread]

        duplicate = []
        assert _tap(conn, listener_client, duplicate) == {"ok": False, "reason": "running"}
        assert duplicate == [("answer", "กำลังสแกนอยู่")]
        assert len(calls) == 1 and builds == [worker_thread]

        assert _tap(conn, listener_client, [], data="xx:fixture") == {"ok": True, "exit": True}
        assert exits == [(conn, "xx:fixture", listener_client)]
        assert not release.is_set() and quick_scan._scan_lock.locked()
        # The production listener closes its database after a poll cycle.
        conn.close()
    finally:
        release.set()
        _wait_scan()
    assert sent[-1][0] == "🔍 หาเหรียญ Quick · คัดกรอง 0 เหรียญ\nผ่าน 0 เหรียญ\nเหตุผลหลักที่ไม่ผ่าน/ไม่มีขนาด: —"


def test_worker_failure_alerts_and_releases_single_flight(
    conn: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _cache(tmp_path, [("SUIUSDT", 0.9, 10_000_000, "long", None)])

    def fail(worker_conn: Any, **kw: Any) -> dict[str, Any]:
        # The connection is genuinely read-only, even if an accidental write is attempted.
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            worker_conn.execute("CREATE TABLE forbidden_write (id INTEGER)")
        raise RuntimeError("fixture scan failure")

    monkeypatch.setattr(quick_scan, "run_scan", fail)
    sent = []
    assert _tap(conn, _Futures(), sent) == {"ok": True, "step": "scanning"}
    _wait_scan()
    assert sent[-1] == ("อ่านข้อมูล Quick ไม่ได้", {})
    assert "quick scan unavailable (RuntimeError)" in caplog.text
    assert not quick_scan._scan_lock.locked()

    monkeypatch.setattr(
        quick_scan,
        "run_scan",
        lambda *a, **kw: {"status": "complete", "candidates": 0, "hits": [], "misses": {}},
    )
    assert _tap(conn, _Futures(), sent) == {"ok": True, "step": "scanning"}
    _wait_scan()
    assert sent[-1][0].startswith("🔍 หาเหรียญ Quick")


def test_thread_start_failure_releases_single_flight(conn: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_start(self: Any) -> None:
        raise RuntimeError("fixture thread start failure")

    monkeypatch.setattr(quick_scan.Thread, "start", fail_start)
    sent = []
    assert _tap(conn, _Futures(), sent) == {"ok": False, "reason": "unavailable"}
    assert sent[-1] == ("อ่านข้อมูล Quick ไม่ได้", {})
    assert not quick_scan._scan_lock.locked()
