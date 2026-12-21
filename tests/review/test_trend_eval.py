"""Display-only evaluator headlines on the Telegram coin-trend press."""

from __future__ import annotations

import importlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from decimal import Decimal
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from tests.review.support import NOW_MS, cards_by_id, open_review_db, reviewer_settings
from tests.review.test_evaluator_inputs import MISSING, TRIAL, FakeFutures
from tests.test_assist import FakeFutures as ScanFutures
from tests.test_assist import _ms_bangkok, _seed_analysis

from jarvise.jobs import configure_process_logging
from jarvise_assist.futures import BinanceFuturesClient, SymbolFilters
from jarvise_assist.menu import render_coin_trend
from jarvise_assist.sizing import expected_analysis_bar_ms
from jarvise_assist.store import ensure_settings, write_settings
from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_ingest.http import DEFAULT_TIMEOUT_S
from jarvise_review import tap
from jarvise_review.evaluator import VERDICT_NO_TRADE, EvaluatorResult

CARDS = cards_by_id("cards.json")
UNAVAILABLE = MISSING
WAIT_CHASE = "ราคาวิ่งหนีจุดเข้า"
PASS_A = "ผ่าน (เกรด A)"
_ORIGINAL_HTTPX_CLIENT = httpx.Client
P1_AS_OF_MS = int(CARDS["P1"]["as_of_ms"])


def _filters() -> SymbolFilters:
    return SymbolFilters(
        step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("5"),
        tick_size=Decimal("0.1"),
    )


def _idea(
    symbol: str,
    *,
    side: str = "long",
    entry: str = "111.61",
    stop: str = "110.87",
    target: str = "114.09",
    analysis_id: str | None = "aid-1",
) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=symbol,
        side=side,
        entry=Decimal(entry),
        stop=Decimal(stop),
        target=Decimal(target),
        qty=Decimal("1"),
        leverage=2,
        notional=Decimal("111.61"),
        analysis_id=analysis_id,
    )


def _card_for_row(row: dict[str, Any]) -> dict[str, Any]:
    card = dict(CARDS["P1"])
    card["symbol"] = str(row["symbol"])
    card["side"] = str(row["side"])
    card["entry"] = float(row["entry"])
    card["stop"] = float(row["stop"])
    card["tp"] = float(row["target"])
    return card


def _capture_logs() -> tuple[StringIO, tuple[list[logging.Handler], int, bool]]:
    log = logging.getLogger("jarvise_assist")
    saved = (list(log.handlers), log.level, log.propagate)
    log.handlers.clear()
    stream = StringIO()
    configure_process_logging(stream=stream)
    return stream, saved


def _restore_logs(saved: tuple[list[logging.Handler], int, bool]) -> None:
    log = logging.getLogger("jarvise_assist")
    for handler in list(log.handlers):
        log.removeHandler(handler)
        handler.close()
    handlers, level, propagate = saved
    for handler in handlers:
        log.addHandler(handler)
    log.setLevel(level)
    log.propagate = propagate


def _shadow_payloads(stream: StringIO) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for line in stream.getvalue().splitlines():
        marker = "evaluator_shadow {"
        idx = line.find(marker)
        if idx == -1:
            continue
        payloads.append(json.loads(line[idx + len("evaluator_shadow ") :]))
    return payloads


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    ]
    return {name: int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]) for name in names}


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_review_db(tmp_path / "trend.db")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def trend_eval() -> Any:
    return importlib.import_module("jarvise_review.trend_eval")


def test_two_symbols_share_account_reads_and_log_once_each(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    futures = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    filters = {"BTCUSDT": _filters(), "ETHUSDT": _filters()}
    stream, saved = _capture_logs()
    try:
        before = _table_counts(db)
        out = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT", analysis_id="btc-1"), _idea("ETHUSDT", analysis_id="eth-1")],
            filters_by_symbol=filters,
            now_ms=NOW_MS,
            settings=reviewer_settings(),
        )
        after = _table_counts(db)
    finally:
        _restore_logs(saved)
    assert set(out) == {"BTCUSDT", "ETHUSDT"}
    assert futures.calls.count("assert_key_safe") == 1
    assert futures.calls.count("balance_rows") == 1
    assert futures.calls.count("position_risk") == 1
    assert futures.calls.count("mark_price") == 2
    assert futures.calls.count("book_ticker") == 2
    assert futures.calls.count("leverage_bracket") == 2
    assert futures.calls.count("symbol_filters") == 0
    payloads = _shadow_payloads(stream)
    assert len(payloads) == 2
    assert {row["surface"] for row in payloads} == {"trend_view"}
    assert {row["symbol"] for row in payloads} == {"BTCUSDT", "ETHUSDT"}
    assert before == after


def test_headline_matches_on_ranking_and_card(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
    )
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    conn = open_review_db(tmp_path / "rank.db")
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = _ms_bangkok(2026, 11, 17, 12, 0)
        _seed_analysis(
            conn, symbol="ETHUSDT", action="short", confidence=0.90, invalidation=2060.0, ts=now - 60_000
        )
        _seed_analysis(
            conn, symbol="SOLUSDT", action="short", confidence=0.80, invalidation=103.0, ts=now - 60_000
        )
        fake = ScanFutures(
            balance=Decimal("1000"),
            marks={"ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")},
            steps={"ETHUSDT": Decimal("0.001"), "SOLUSDT": Decimal("0.01")},
        )
        ranking, ideas = render_coin_trend(conn, futures=fake, now_ms=now)
        ranking_text = ranking[0]
        idea_text = ideas[0]
        eth_row = next(ln for ln in ranking_text.splitlines() if ln[:1].isdigit() and "ETHUSDT" in ln)
        assert "ตัวกรองทดลอง" in eth_row
        headline = eth_row.split(" → ", 1)[1].split(" · ", 1)[1]
        assert headline in idea_text
        assert TRIAL in idea_text
        assert ranking_text.splitlines()[-1] == TRIAL
        blocked = [ln for ln in ranking_text.splitlines() if ln[:1].isdigit() and "เปิดได้" not in ln]
        for line in blocked:
            assert "ตัวกรองทดลอง" not in line
        assert "\n" not in eth_row
    finally:
        conn.close()


def test_only_openable_and_first_two_are_evaluated(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    futures = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    seen: list[str] = []

    def _card(
        _conn: sqlite3.Connection, row: dict[str, Any], _settings: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        seen.append(str(row["symbol"]))
        return _card_for_row(dict(row))

    monkeypatch.setattr(trend_eval, "card_from_signal", _card)
    out = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT"), _idea("ETHUSDT"), _idea("SOLUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
    )
    assert list(out) == ["BTCUSDT", "ETHUSDT"]
    assert seen == ["BTCUSDT", "ETHUSDT"]
    assert "SOLUSDT" not in out


def test_seven_ranked_one_openable_evaluates_only_that_symbol(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    futures = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    seen: list[str] = []

    def _card(
        _conn: sqlite3.Connection, row: dict[str, Any], _settings: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        seen.append(str(row["symbol"]))
        return _card_for_row(dict(row))

    monkeypatch.setattr(trend_eval, "card_from_signal", _card)
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", "1")
    conn = open_review_db(tmp_path / "seven.db")
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = _ms_bangkok(2026, 11, 17, 12, 0)
        marks: dict[str, Decimal] = {}
        steps: dict[str, Decimal] = {}
        levels = (
            ("BTCUSDT", "100", 103.0, "0.001", 0.90),
            ("ETHUSDT", "2000", 2060.0, "0.001", 0.85),
            ("SOLUSDT", "100", 103.0, "0.01", 0.80),
            ("BNBUSDT", "500", 515.0, "0.01", 0.75),
            ("ADAUSDT", "0.40", 0.412, "1", 0.70),
            ("DOGEUSDT", "0.10", 0.103, "1", 0.65),
            ("XRPUSDT", "0.50", 0.515, "1", 0.60),
        )
        for symbol, mark, inv, step, conf in levels:
            _seed_analysis(
                conn, symbol=symbol, action="short", confidence=conf, invalidation=inv, ts=now - 60_000
            )
            marks[symbol] = Decimal(mark)
            steps[symbol] = Decimal(step)
        fake = ScanFutures(balance=Decimal("1000"), marks=marks, steps=steps)
        ranking = render_coin_trend(conn, futures=fake, now_ms=now)[0][0]
        rows = [ln for ln in ranking.splitlines() if ln[:1].isdigit()]
        assert len(rows) == 7
        openable = [ln for ln in rows if "เปิดได้" in ln]
        assert len(openable) == 1
        assert seen == [openable[0].split()[1]]
        for line in rows:
            if "เปิดได้" not in line:
                assert "ตัวกรองทดลอง" not in line
    finally:
        conn.close()


def test_no_openable_idea_builds_no_client_and_keeps_output(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("client built")),
    )
    stream, saved = _capture_logs()
    conn = open_review_db(tmp_path / "flat.db")
    try:
        ensure_settings(conn)
        write_settings(conn, enabled=True)
        now = _ms_bangkok(2026, 11, 17, 12, 0)
        messages = render_coin_trend(conn, futures=ScanFutures(), now_ms=now)
        empty = trend_eval.evaluate_openable(
            conn, [], filters_by_symbol={}, now_ms=now, settings=reviewer_settings()
        )
    finally:
        conn.close()
        text = stream.getvalue()
        _restore_logs(saved)
    assert empty == {}
    assert "evaluator_shadow {" not in text
    assert len(messages) == 1
    assert "ตัวกรองทดลอง" not in messages[0][0]


def test_key_probe_failure_is_once_and_both_messages_still_send(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    futures = FakeFutures(key_safe=False)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    conn = open_review_db(tmp_path / "key.db")
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = _ms_bangkok(2026, 11, 17, 12, 0)
        _seed_analysis(
            conn, symbol="BTCUSDT", action="short", confidence=0.90, invalidation=103.0, ts=now - 60_000
        )
        _seed_analysis(
            conn, symbol="ETHUSDT", action="short", confidence=0.80, invalidation=2060.0, ts=now - 60_000
        )
        fake = ScanFutures(
            balance=Decimal("1000"),
            marks={"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("2000")},
            steps={"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.001")},
        )
        messages = render_coin_trend(conn, futures=fake, now_ms=now)
    finally:
        conn.close()
    assert futures.calls.count("assert_key_safe") == 1
    assert len(messages) == 2
    ranking, ideas = messages[0][0], messages[1][0]
    assert ranking.count(UNAVAILABLE) == 2
    assert ideas.count(UNAVAILABLE) == 2
    assert TRIAL in ranking
    assert TRIAL in ideas


class _SecondSymbolBlocks(FakeFutures):
    def __init__(self, gate: threading.Event) -> None:
        super().__init__(mark=Decimal("111.61"), bid="111.51", ask="111.71")
        self.gate = gate
        self.blocked = False

    def book_ticker(self, symbol: str) -> dict[str, str]:
        if str(symbol).upper() == "ETHUSDT":
            self.blocked = True
            self.calls.append("book_ticker")
            self.gate.wait()
            return {"bidPrice": self.bid, "askPrice": self.ask}
        return super().book_ticker(symbol)


def test_second_symbol_timeout_keeps_first_verdict(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    futures = _SecondSymbolBlocks(gate)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 0.5)
    started = time.monotonic()
    try:
        out = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT"), _idea("ETHUSDT")],
            filters_by_symbol={},
            now_ms=NOW_MS,
            settings=reviewer_settings(),
        )
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert out["BTCUSDT"][0] != UNAVAILABLE
        assert out["ETHUSDT"][0] == UNAVAILABLE
    finally:
        gate.set()
    deadline = time.monotonic() + 2.0
    freed = False
    while time.monotonic() < deadline:
        if trend_eval._TREND_SLOTS.acquire(blocking=False):
            trend_eval._TREND_SLOTS.release()
            freed = True
            break
        time.sleep(0.01)
    assert freed is True


def test_shipped_budget_is_at_most_one_point_eight(trend_eval: Any) -> None:
    assert trend_eval._TREND_BUDGET_S <= 1.8


def _wait_trend_slot(trend_eval: Any, *, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if trend_eval._TREND_SLOTS.acquire(blocking=False):
            trend_eval._TREND_SLOTS.release()
            return True
        time.sleep(0.01)
    return False


class _ReleaseOnTimeout(logging.Handler):
    """Unblock the second symbol as soon as the caller logs a timeout."""

    def __init__(self, gate: threading.Event, trend_eval: Any) -> None:
        super().__init__()
        self.gate = gate
        self.trend_eval = trend_eval
        self.released = False

    def emit(self, record: logging.LogRecord) -> None:
        if self.released or "evaluator trend timed out" not in record.getMessage():
            return
        self.released = True
        self.gate.set()
        _wait_trend_slot(self.trend_eval, timeout_s=2.0)


def test_late_worker_result_stays_unavailable_on_rank_card_and_shadow(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    futures = _SecondSymbolBlocks(gate)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    stream, saved = _capture_logs()
    handler = _ReleaseOnTimeout(gate, trend_eval)
    logging.getLogger("jarvise_assist.evaluator_shadow").addHandler(handler)
    conn = open_review_db(tmp_path / "late.db")
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = _ms_bangkok(2026, 11, 17, 12, 0)
        _seed_analysis(
            conn, symbol="BTCUSDT", action="short", confidence=0.90, invalidation=103.0, ts=now - 60_000
        )
        _seed_analysis(
            conn, symbol="ETHUSDT", action="short", confidence=0.80, invalidation=2060.0, ts=now - 60_000
        )
        fake = ScanFutures(
            balance=Decimal("1000"),
            marks={"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("2000")},
            steps={"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.001")},
        )
        messages = render_coin_trend(conn, futures=fake, now_ms=now)
        logged = stream.getvalue()
        payloads = _shadow_payloads(stream)
    finally:
        gate.set()
        logging.getLogger("jarvise_assist.evaluator_shadow").removeHandler(handler)
        conn.close()
        _restore_logs(saved)
    ranking, ideas = messages[0][0], messages[1][0]
    btc_row = next(ln for ln in ranking.splitlines() if ln[:1].isdigit() and "BTCUSDT" in ln)
    eth_row = next(ln for ln in ranking.splitlines() if ln[:1].isdigit() and "ETHUSDT" in ln)
    assert UNAVAILABLE not in btc_row
    assert "ตัวกรองทดลอง" in btc_row
    assert UNAVAILABLE in eth_row
    assert UNAVAILABLE in ideas
    assert ideas.count(UNAVAILABLE) == 1
    assert handler.released is True
    assert len(payloads) == 2
    assert {row["surface"] for row in payloads} == {"trend_view"}
    by_symbol = {row["symbol"]: row for row in payloads}
    assert by_symbol["BTCUSDT"]["verdict"] is not None
    assert by_symbol["ETHUSDT"]["verdict"] is None
    assert "evaluator_shadow {" in logged
    assert _wait_trend_slot(trend_eval) is True


def test_busy_slot_returns_unavailable_without_touching_tap_slots(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: FakeFutures(),
    )
    tap_before = tap._TAP_SLOTS._value
    assert trend_eval._TREND_SLOTS.acquire(blocking=False)
    started = time.monotonic()
    try:
        out = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT")],
            filters_by_symbol={},
            now_ms=NOW_MS,
            settings=reviewer_settings(),
        )
        elapsed = time.monotonic() - started
    finally:
        trend_eval._TREND_SLOTS.release()
    assert elapsed < 0.2
    assert out["BTCUSDT"][0] == UNAVAILABLE
    assert tap._TAP_SLOTS._value == tap_before


def test_card_failure_on_one_symbol_keeps_the_other_verdict(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
    )

    def _card(
        _conn: sqlite3.Connection, row: dict[str, Any], _settings: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        if str(row["symbol"]) == "BTCUSDT":
            raise RuntimeError("card boom")
        return _card_for_row(dict(row))

    monkeypatch.setattr(trend_eval, "card_from_signal", _card)
    stream, saved = _capture_logs()
    try:
        out = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT"), _idea("ETHUSDT")],
            filters_by_symbol={},
            now_ms=NOW_MS,
            settings=reviewer_settings(),
        )
        logged = stream.getvalue()
    finally:
        _restore_logs(saved)
    assert out["BTCUSDT"][0] == UNAVAILABLE
    assert out["ETHUSDT"][0] != UNAVAILABLE
    assert "RuntimeError" in logged
    assert "card boom" not in logged


def test_worker_httpx_timeout_matches_default(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def factory(**kwargs: Any) -> FakeFutures:
        captured["client"] = kwargs.get("client")
        return FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")

    monkeypatch.setattr(trend_eval, "build_futures_client", factory)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
    )
    client = captured["client"]
    assert client is not None
    assert client.timeout.read == DEFAULT_TIMEOUT_S


def test_empty_eval_keeps_messages_identical_and_verdicts_keep_buttons(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_review_db(tmp_path / "parity.db")
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = _ms_bangkok(2026, 11, 17, 12, 0)
        _seed_analysis(
            conn, symbol="ETHUSDT", action="short", confidence=0.90, invalidation=2060.0, ts=now - 60_000
        )
        fake = ScanFutures(
            balance=Decimal("1000"),
            marks={"ETHUSDT": Decimal("2000")},
            steps={"ETHUSDT": Decimal("0.001")},
        )
        monkeypatch.setattr("jarvise_assist.menu.evaluate_openable", lambda *_a, **_k: {})
        baseline = render_coin_trend(conn, futures=fake, now_ms=now)
        monkeypatch.setattr("jarvise_assist.menu.evaluate_openable", trend_eval.evaluate_openable)
        monkeypatch.setattr(
            trend_eval,
            "build_futures_client",
            lambda **_kwargs: FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
        )
        monkeypatch.setattr(
            trend_eval,
            "card_from_signal",
            lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
        )
        no_trade = EvaluatorResult(
            mode="main",
            verdict=VERDICT_NO_TRADE,
            reasons=("flat",),
            score={"total": 10.0},
            structure_state="mixed",
            analyzer_regime="trend_down",
            room_state="room_r",
            suggested_limit=None,
        )
        monkeypatch.setattr(trend_eval, "evaluate_main_card", lambda **_kwargs: no_trade)
        with_verdict = render_coin_trend(conn, futures=fake, now_ms=now)
    finally:
        conn.close()
    assert "ตัวกรองทดลอง" not in baseline[0][0]
    assert "ตัวกรองทดลอง" not in baseline[1][0]
    assert baseline[0][1] is None
    assert with_verdict[0][1] is None
    assert baseline[1][1] == with_verdict[1][1]
    base_rows = [ln for ln in baseline[0][0].splitlines() if ln[:1].isdigit()]
    verd_rows = [ln for ln in with_verdict[0][0].splitlines() if ln[:1].isdigit()]
    assert [ln.split()[1] for ln in base_rows] == [ln.split()[1] for ln in verd_rows]
    assert [ln.split(" → ")[1].split(" · ")[0] for ln in base_rows] == [
        ln.split(" → ")[1].split(" · ")[0] for ln in verd_rows
    ]
    assert with_verdict[1][1] is not None
    blob = json.dumps(with_verdict[1][1])
    assert "ec:ETHUSDT" in blob
    assert "ยังไม่ควรเข้า" in with_verdict[1][0]
    assert "เข้าไม้" in blob or "ETHUSDT SHORT" in blob


def test_evaluate_openable_writes_no_table_rows(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
    )
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    before = _table_counts(db)
    changes = db.total_changes
    trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT")],
        filters_by_symbol={"BTCUSDT": _filters()},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
    )
    assert db.total_changes == changes
    assert _table_counts(db) == before


class _CloseRaisesClient:
    def __init__(self, timeout: object = None) -> None:
        self.timeout = timeout

    def close(self) -> None:
        raise httpx.CloseError("close boom https://example.invalid/secret")


def _healthy_eval(trend_eval: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trend_eval.httpx, "Client", _ORIGINAL_HTTPX_CLIENT)
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
    )


def test_close_error_releases_slot_after_normal_completion(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_client = trend_eval.httpx.Client
    assert original_client is _ORIGINAL_HTTPX_CLIENT
    monkeypatch.setattr(trend_eval.httpx, "Client", _CloseRaisesClient)
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
    )
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    stream, saved = _capture_logs()
    try:
        first = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT")],
            filters_by_symbol={},
            now_ms=NOW_MS,
            settings=reviewer_settings(),
        )
        logged = stream.getvalue()
    finally:
        _restore_logs(saved)
    assert first["BTCUSDT"][0] != UNAVAILABLE
    assert _wait_trend_slot(trend_eval) is True
    _healthy_eval(trend_eval, monkeypatch)
    assert trend_eval.httpx.Client is original_client
    second = trend_eval.evaluate_openable(
        db,
        [_idea("ETHUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
    )
    assert second["ETHUSDT"][0] != UNAVAILABLE
    assert "CloseError" in logged
    assert "close boom" not in logged
    assert "example.invalid" not in logged


def test_close_error_releases_slot_after_timeout(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    futures = _SecondSymbolBlocks(gate)
    original_client = trend_eval.httpx.Client
    assert original_client is _ORIGINAL_HTTPX_CLIENT
    monkeypatch.setattr(trend_eval.httpx, "Client", _CloseRaisesClient)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 0.5)
    try:
        first = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT"), _idea("ETHUSDT")],
            filters_by_symbol={},
            now_ms=NOW_MS,
            settings=reviewer_settings(),
        )
        assert first["BTCUSDT"][0] != UNAVAILABLE
        assert first["ETHUSDT"][0] == UNAVAILABLE
    finally:
        gate.set()
    assert _wait_trend_slot(trend_eval) is True
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 1.8)
    _healthy_eval(trend_eval, monkeypatch)
    assert trend_eval.httpx.Client is original_client
    second = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
    )
    assert second["BTCUSDT"][0] != UNAVAILABLE


def test_two_openable_coins_reuse_scan_marks_and_positions(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    futures = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    conn = open_review_db(tmp_path / "reuse.db")
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = _ms_bangkok(2026, 11, 17, 12, 0)
        _seed_analysis(
            conn, symbol="BTCUSDT", action="short", confidence=0.90, invalidation=103.0, ts=now - 60_000
        )
        _seed_analysis(
            conn, symbol="ETHUSDT", action="short", confidence=0.80, invalidation=2060.0, ts=now - 60_000
        )
        fake = ScanFutures(
            balance=Decimal("1000"),
            marks={"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("2000")},
            steps={"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.001")},
        )
        messages = render_coin_trend(conn, futures=fake, now_ms=now)
    finally:
        conn.close()
    assert len(messages) == 2
    assert futures.calls.count("assert_key_safe") == 1
    assert futures.calls.count("balance_rows") == 1
    assert futures.calls.count("book_ticker") == 2
    assert futures.calls.count("leverage_bracket") == 2
    assert futures.calls.count("mark_price") == 2
    assert futures.calls.count("position_risk") == 0


def test_empty_positions_skip_read_and_none_reads_once(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    empty = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: empty)
    trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=[],
    )
    assert empty.calls.count("position_risk") == 0
    missing = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: missing)
    trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=None,
    )
    assert missing.calls.count("position_risk") == 1


def test_supplied_marks_and_positions_keep_the_live_verdict(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    live_futures = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: live_futures)
    live = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT"), _idea("ETHUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
    )
    reused = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: reused)
    supplied = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT"), _idea("ETHUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=[],
    )
    assert live == supplied
    assert live["BTCUSDT"][0] != UNAVAILABLE
    assert reused.calls.count("mark_price") == 2
    assert reused.calls.count("position_risk") == 0


class _MissingMarkFutures(FakeFutures):
    def mark_price(self, symbol: str) -> Decimal:
        self.calls.append("mark_price")
        raise RuntimeError("mark missing")


def _render_sol_p1(
    tmp_path: Path,
    trend_eval: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    worker_mark: str,
    bid: str,
    ask: str,
    db_name: str,
) -> tuple[str, str, list[dict[str, Any]], FakeFutures]:
    futures = FakeFutures(mark=Decimal(worker_mark), bid=bid, ask=ask)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    stream, saved = _capture_logs()
    conn = open_review_db(tmp_path / db_name)
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = P1_AS_OF_MS
        _seed_analysis(
            conn,
            symbol="SOLUSDT",
            action="long",
            confidence=0.90,
            invalidation=110.87,
            ts=expected_analysis_bar_ms(now),
        )
        fake = ScanFutures(
            balance=Decimal("1000"),
            marks={"SOLUSDT": Decimal("111.61")},
            steps={"SOLUSDT": Decimal("0.01")},
            ticks={"SOLUSDT": Decimal("0.01")},
        )
        ranking, ideas = render_coin_trend(conn, futures=fake, now_ms=now)
        payloads = _shadow_payloads(stream)
    finally:
        conn.close()
        _restore_logs(saved)
    return ranking[0], ideas[0], payloads, futures


def test_sol_independent_mark_chase_waits_on_ranking_card_and_shadow(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ranking, ideas, payloads, futures = _render_sol_p1(
        tmp_path,
        trend_eval,
        monkeypatch,
        worker_mark="112.05",
        bid="111.95",
        ask="112.15",
        db_name="sol-chase.db",
    )
    assert WAIT_CHASE in ranking
    assert WAIT_CHASE in ideas
    assert "รอราคา limit" in ranking
    assert "รอราคา limit" in ideas
    assert payloads
    assert payloads[0]["symbol"] == "SOLUSDT"
    assert payloads[0]["verdict"] == "WAIT"
    assert "mark_chase" in payloads[0]["reasons"]
    assert futures.calls.count("mark_price") == 1


def test_sol_unchanged_mark_still_passes_a(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ranking, ideas, payloads, futures = _render_sol_p1(
        tmp_path,
        trend_eval,
        monkeypatch,
        worker_mark="111.61",
        bid="111.51",
        ask="111.71",
        db_name="sol-pass.db",
    )
    assert PASS_A in ranking
    assert PASS_A in ideas
    assert payloads
    assert payloads[0]["verdict"] == "PASS_A"
    assert futures.calls.count("mark_price") == 1


def test_missing_current_mark_stays_unavailable(
    tmp_path: Path, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    futures = _MissingMarkFutures(mark=Decimal("111.61"), bid="111.95", ask="112.15")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    conn = open_review_db(tmp_path / "sol-missing-mark.db")
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = P1_AS_OF_MS
        _seed_analysis(
            conn,
            symbol="SOLUSDT",
            action="long",
            confidence=0.90,
            invalidation=110.87,
            ts=expected_analysis_bar_ms(now),
        )
        fake = ScanFutures(
            balance=Decimal("1000"),
            marks={"SOLUSDT": Decimal("111.61")},
            steps={"SOLUSDT": Decimal("0.01")},
            ticks={"SOLUSDT": Decimal("0.01")},
        )
        ranking, ideas = render_coin_trend(conn, futures=fake, now_ms=now)
    finally:
        conn.close()
    assert UNAVAILABLE in ranking[0]
    assert UNAVAILABLE in ideas[0]
    assert futures.calls.count("mark_price") == 1
    assert "111.95" not in ranking[0]
    assert "112.15" not in ranking[0]


_INVALID_MARK_CASES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("missing", {"symbol": "SOLUSDT"}),
    ("null", {"symbol": "SOLUSDT", "markPrice": None}),
    ("empty", {"symbol": "SOLUSDT", "markPrice": ""}),
    ("zero", {"symbol": "SOLUSDT", "markPrice": "0"}),
    ("negative", {"symbol": "SOLUSDT", "markPrice": "-1"}),
    ("nan", {"symbol": "SOLUSDT", "markPrice": "NaN"}),
    ("infinity", {"symbol": "SOLUSDT", "markPrice": "Infinity"}),
)


class _RealParserMarkFutures(FakeFutures):
    """Keep fake account reads, but parse marks with the production client."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.parser = BinanceFuturesClient(
            BinanceAuth(api_key="k", hmac_secret="s"),
            base_url="https://fapi.binance.com",
        )

    def mark_price(self, symbol: str) -> Decimal:
        self.calls.append("mark_price")
        return self.parser.mark_price(symbol)


def _install_premium_index_json(
    monkeypatch: pytest.MonkeyPatch, payloads_by_symbol: dict[str, dict[str, Any]]
) -> None:
    def fake_get_json(url: Any, **_kwargs: Any) -> dict[str, Any]:
        text = str(url)
        for symbol, payload in payloads_by_symbol.items():
            if f"symbol={symbol}" in text:
                return payload
        raise AssertionError(text)

    monkeypatch.setattr("jarvise_assist.futures.get_json", fake_get_json)


def _ranking_row(ranking: str, symbol: str) -> str:
    return next(line for line in ranking.splitlines() if line[:1].isdigit() and symbol in line)


def _idea_block(ideas: str, symbol: str) -> str:
    return next(block for block in ideas.split("\n\n") if symbol in block)


def test_production_parser_missing_mark_price_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_premium_index_json(monkeypatch, {"SOLUSDT": {"symbol": "SOLUSDT"}})
    parser = BinanceFuturesClient(
        BinanceAuth(api_key="k", hmac_secret="s"),
        base_url="https://fapi.binance.com",
    )
    assert parser.mark_price("SOLUSDT") == Decimal("0")


def test_press_client_keeps_a_valid_production_mark(trend_eval: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_premium_index_json(monkeypatch, {"SOLUSDT": {"symbol": "SOLUSDT", "markPrice": "112.05"}})
    inner = _RealParserMarkFutures(mark=Decimal("111.61"), bid="111.95", ask="112.15")
    press = trend_eval._PressClient(inner, {})
    assert press.mark_price("SOLUSDT") == Decimal("112.05")


@pytest.mark.parametrize(("case", "payload"), _INVALID_MARK_CASES)
def test_press_client_rejects_invalid_production_marks(
    case: str,
    payload: dict[str, Any],
    trend_eval: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del case
    _install_premium_index_json(monkeypatch, {"SOLUSDT": payload})
    inner = _RealParserMarkFutures(mark=Decimal("111.61"), bid="111.95", ask="112.15")
    press = trend_eval._PressClient(inner, {})
    with pytest.raises(ValueError, match="mark price unavailable"):
        press.mark_price("SOLUSDT")


@pytest.mark.parametrize(("case", "payload"), _INVALID_MARK_CASES)
def test_invalid_production_mark_stays_unavailable_and_keeps_the_other_verdict(
    case: str,
    payload: dict[str, Any],
    tmp_path: Path,
    trend_eval: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    futures = _RealParserMarkFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    _install_premium_index_json(
        monkeypatch,
        {
            "SOLUSDT": payload,
            "BTCUSDT": {"symbol": "BTCUSDT", "markPrice": "111.61"},
        },
    )
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    stream, saved = _capture_logs()
    conn = open_review_db(tmp_path / f"invalid-mark-{case}.db")
    try:
        ensure_settings(conn)
        write_settings(conn, risk_pct=1.0, enabled=True)
        now = P1_AS_OF_MS
        bar = expected_analysis_bar_ms(now)
        _seed_analysis(
            conn,
            symbol="BTCUSDT",
            action="long",
            confidence=0.91,
            invalidation=110.87,
            ts=bar,
        )
        _seed_analysis(
            conn,
            symbol="SOLUSDT",
            action="long",
            confidence=0.90,
            invalidation=110.87,
            ts=bar,
        )
        fake = ScanFutures(
            balance=Decimal("1000"),
            marks={"BTCUSDT": Decimal("111.61"), "SOLUSDT": Decimal("111.61")},
            steps={"BTCUSDT": Decimal("0.01"), "SOLUSDT": Decimal("0.01")},
            ticks={"BTCUSDT": Decimal("0.01"), "SOLUSDT": Decimal("0.01")},
        )
        ranking, ideas = render_coin_trend(conn, futures=fake, now_ms=now)
        payloads = _shadow_payloads(stream)
    finally:
        conn.close()
        _restore_logs(saved)
    ranking_text, idea_text = ranking[0], ideas[0]
    sol_row = _ranking_row(ranking_text, "SOLUSDT")
    btc_row = _ranking_row(ranking_text, "BTCUSDT")
    sol_idea = _idea_block(idea_text, "SOLUSDT")
    btc_idea = _idea_block(idea_text, "BTCUSDT")
    assert UNAVAILABLE in sol_row
    assert UNAVAILABLE in sol_idea
    assert PASS_A not in sol_row
    assert PASS_A not in sol_idea
    assert "111.51" not in sol_row
    assert "111.71" not in sol_row
    assert PASS_A in btc_row
    assert PASS_A in btc_idea
    assert UNAVAILABLE not in btc_row
    by_symbol = {row["symbol"]: row for row in payloads}
    assert by_symbol["SOLUSDT"]["verdict"] is None
    assert by_symbol["BTCUSDT"]["verdict"] == "PASS_A"
    assert futures.calls.count("mark_price") == 2


class _StagedBarrierFutures(FakeFutures):
    """Hold stage-1 reads together, then stage-2 reads after the probe returns."""

    def __init__(self, stage1: threading.Barrier, stage2: threading.Barrier) -> None:
        super().__init__(mark=Decimal("111.61"), bid="111.51", ask="111.71")
        self.stage1 = stage1
        self.stage2 = stage2
        self.stage1_arrived = 0
        self.stage2_arrived = 0
        self.probe_returned = False
        self.stage2_before_probe = False
        self._arrive_lock = threading.Lock()

    def _arrive(self, name: str, barrier: threading.Barrier, *, stage2: bool) -> None:
        self._hit(name)
        with self._arrive_lock:
            if stage2:
                if not self.probe_returned:
                    self.stage2_before_probe = True
                self.stage2_arrived += 1
            else:
                self.stage1_arrived += 1
        barrier.wait(timeout=1.0)

    def assert_key_safe(self) -> dict[str, Any]:
        self._arrive("assert_key_safe", self.stage1, stage2=False)
        if not self.key_safe:
            raise RuntimeError("key unsafe")
        with self._arrive_lock:
            self.probe_returned = True
        return {"ok_for_assist": True}

    def balance_rows(self) -> object:
        self._arrive("balance_rows", self.stage2, stage2=True)
        return [
            {
                "asset": "USDT",
                "balance": str(self.available),
                "availableBalance": str(self.available),
            }
        ]

    def mark_price(self, symbol: str) -> Decimal:
        self._arrive("mark_price", self.stage1, stage2=False)
        return self.mark

    def book_ticker(self, symbol: str) -> dict[str, str]:
        self._arrive("book_ticker", self.stage1, stage2=False)
        return {"bidPrice": self.bid, "askPrice": self.ask}

    def leverage_bracket(self, symbol: str) -> list[dict[str, Any]]:
        self._arrive("leverage_bracket", self.stage2, stage2=True)
        rows = []
        for row in self.brackets:
            copied = dict(row)
            copied["symbol"] = symbol.upper()
            rows.append(copied)
        return rows


class _EthBookFails(FakeFutures):
    def book_ticker(self, symbol: str) -> dict[str, str]:
        self._hit("book_ticker")
        if str(symbol).upper() == "ETHUSDT":
            raise RuntimeError("eth book")
        return {"bidPrice": self.bid, "askPrice": self.ask}


class _CloseTrackingClient:
    instances: list[_CloseTrackingClient] = []

    def __init__(self, timeout: object = None) -> None:
        self.timeout = timeout
        self.closed = False
        type(self).instances.append(self)

    def close(self) -> None:
        self.closed = True


def test_two_coin_reads_overlap(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage1 = threading.Barrier(5)
    stage2 = threading.Barrier(3)
    futures = _StagedBarrierFutures(stage1, stage2)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    out = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT"), _idea("ETHUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=[],
    )
    assert futures.stage1_arrived == 5
    assert futures.stage2_arrived == 3
    assert futures.stage2_before_probe is False
    assert out["BTCUSDT"][0] != UNAVAILABLE
    assert out["ETHUSDT"][0] != UNAVAILABLE
    assert futures.calls.count("assert_key_safe") == 1
    assert futures.calls.count("balance_rows") == 1
    assert futures.calls.count("mark_price") == 2
    assert futures.calls.count("book_ticker") == 2
    assert futures.calls.count("leverage_bracket") == 2
    assert futures.calls.count("position_risk") == 0


def test_failed_eth_read_keeps_btc_verdict(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    futures = _EthBookFails(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    out = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT"), _idea("ETHUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=[],
    )
    assert out["BTCUSDT"][0] != UNAVAILABLE
    assert out["ETHUSDT"][0] == UNAVAILABLE


def test_unsafe_key_or_failed_balance_leaves_both_unavailable(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    unsafe = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71", key_safe=False)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: unsafe)
    unsafe_out = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT"), _idea("ETHUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=[],
    )
    assert unsafe_out["BTCUSDT"][0] == UNAVAILABLE
    assert unsafe_out["ETHUSDT"][0] == UNAVAILABLE
    broken = FakeFutures(
        mark=Decimal("111.61"),
        bid="111.51",
        ask="111.71",
        raise_on="balance_rows",
    )
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: broken)
    broken_out = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT"), _idea("ETHUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=[],
    )
    assert broken_out["BTCUSDT"][0] == UNAVAILABLE
    assert broken_out["ETHUSDT"][0] == UNAVAILABLE


def test_blocked_eth_read_does_not_close_http_before_the_read_finishes(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    futures = _SecondSymbolBlocks(gate)
    _CloseTrackingClient.instances = []
    monkeypatch.setattr(trend_eval.httpx, "Client", _CloseTrackingClient)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 0.5)
    started = time.monotonic()
    try:
        out = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT"), _idea("ETHUSDT")],
            filters_by_symbol={},
            now_ms=NOW_MS,
            settings=reviewer_settings(),
            positions=[],
        )
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert out["BTCUSDT"][0] != UNAVAILABLE
        assert out["ETHUSDT"][0] == UNAVAILABLE
        assert futures.blocked is True
        assert _CloseTrackingClient.instances
        assert _CloseTrackingClient.instances[0].closed is False
    finally:
        gate.set()
    assert _wait_trend_slot(trend_eval) is True
    assert _CloseTrackingClient.instances[0].closed is True
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 1.8)
    _healthy_eval(trend_eval, monkeypatch)


def test_prefetch_error_releases_the_trend_slot(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom_pool(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("pool boom")

    monkeypatch.setattr(trend_eval, "ThreadPoolExecutor", boom_pool)
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
    )
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    out = trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=[],
    )
    assert out["BTCUSDT"][0] == UNAVAILABLE
    assert _wait_trend_slot(trend_eval) is True


def test_reader_pool_shutdown_error_releases_the_trend_slot(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ShutdownBoom(trend_eval.ThreadPoolExecutor):
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            super().shutdown(wait=wait, cancel_futures=cancel_futures)
            raise RuntimeError("shutdown boom")

    monkeypatch.setattr(trend_eval, "ThreadPoolExecutor", _ShutdownBoom)
    monkeypatch.setattr(
        trend_eval,
        "build_futures_client",
        lambda **_kwargs: FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71"),
    )
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    stream, saved = _capture_logs()
    try:
        out = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT")],
            filters_by_symbol={},
            now_ms=NOW_MS,
            settings=reviewer_settings(),
            positions=[],
        )
        logged = stream.getvalue()
    finally:
        _restore_logs(saved)
    assert out["BTCUSDT"][0] != UNAVAILABLE
    assert _wait_trend_slot(trend_eval) is True
    assert "shutdown boom" not in logged
    assert "RuntimeError" in logged


def _signed_counts(futures: FakeFutures) -> tuple[int, int, int]:
    return (
        futures.calls.count("balance_rows"),
        futures.calls.count("leverage_bracket"),
        futures.calls.count("position_risk"),
    )


class _ProbeBlocks(FakeFutures):
    def __init__(self, gate: threading.Event) -> None:
        super().__init__(mark=Decimal("111.61"), bid="111.51", ask="111.71")
        self.gate = gate
        self.blocked = False

    def assert_key_safe(self) -> dict[str, Any]:
        self.blocked = True
        self.calls.append("assert_key_safe")
        self.gate.wait()
        return {"ok_for_assist": True}


class _FirstSymbolBlocks(FakeFutures):
    def __init__(self, gate: threading.Event) -> None:
        super().__init__(mark=Decimal("111.61"), bid="111.51", ask="111.71")
        self.gate = gate
        self.blocked = False

    def book_ticker(self, symbol: str) -> dict[str, str]:
        if str(symbol).upper() == "BTCUSDT":
            self.blocked = True
            self.calls.append("book_ticker")
            self.gate.wait()
            return {"bidPrice": self.bid, "askPrice": self.ask}
        return super().book_ticker(symbol)


def _eval_two_coins(
    db: sqlite3.Connection,
    trend_eval: Any,
    monkeypatch: pytest.MonkeyPatch,
    futures: FakeFutures,
    *,
    positions: list[Any] | None,
) -> dict[str, tuple[str, str]]:
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    return trend_eval.evaluate_openable(
        db,
        [_idea("BTCUSDT"), _idea("ETHUSDT")],
        filters_by_symbol={},
        now_ms=NOW_MS,
        settings=reviewer_settings(),
        positions=positions,
    )


@pytest.mark.parametrize("positions", [[], None])
def test_blocked_probe_sends_no_signed_reads(
    db: sqlite3.Connection,
    trend_eval: Any,
    monkeypatch: pytest.MonkeyPatch,
    positions: list[Any] | None,
) -> None:
    gate = threading.Event()
    futures = _ProbeBlocks(gate)
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 0.5)
    started = time.monotonic()
    try:
        out = _eval_two_coins(db, trend_eval, monkeypatch, futures, positions=positions)
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert futures.blocked is True
        assert _signed_counts(futures) == (0, 0, 0)
        assert out["BTCUSDT"][0] == UNAVAILABLE
        assert out["ETHUSDT"][0] == UNAVAILABLE
    finally:
        gate.set()
    assert _wait_trend_slot(trend_eval) is True
    assert _signed_counts(futures) == (0, 0, 0)
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 1.8)


@pytest.mark.parametrize("positions", [[], None])
def test_rejected_probe_sends_no_signed_reads(
    db: sqlite3.Connection,
    trend_eval: Any,
    monkeypatch: pytest.MonkeyPatch,
    positions: list[Any] | None,
) -> None:
    futures = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71", key_safe=False)
    stream, saved = _capture_logs()
    try:
        out = _eval_two_coins(db, trend_eval, monkeypatch, futures, positions=positions)
        logged = stream.getvalue()
    finally:
        _restore_logs(saved)
    assert out["BTCUSDT"][0] == UNAVAILABLE
    assert out["ETHUSDT"][0] == UNAVAILABLE
    assert futures.calls.count("assert_key_safe") == 1
    assert _signed_counts(futures) == (0, 0, 0)
    assert "evaluator trend key check failed" in logged
    assert "RuntimeError" in logged
    assert "key unsafe" not in logged


def test_first_symbol_timeout_keeps_second_verdict(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    futures = _FirstSymbolBlocks(gate)
    monkeypatch.setattr(trend_eval, "build_futures_client", lambda **_kwargs: futures)
    monkeypatch.setattr(
        trend_eval,
        "card_from_signal",
        lambda _conn, row, _settings, **_kwargs: _card_for_row(dict(row)),
    )
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 0.5)
    stream, saved = _capture_logs()
    started = time.monotonic()
    try:
        out = trend_eval.evaluate_openable(
            db,
            [_idea("BTCUSDT"), _idea("ETHUSDT")],
            filters_by_symbol={},
            now_ms=NOW_MS,
            settings=reviewer_settings(),
            positions=[],
        )
        elapsed = time.monotonic() - started
        payloads = _shadow_payloads(stream)
        assert elapsed < 1.5
        assert out["ETHUSDT"][0] != UNAVAILABLE
        assert out["BTCUSDT"][0] == UNAVAILABLE
        assert futures.blocked is True
        assert len(payloads) == 2
        by_symbol = {row["symbol"]: row for row in payloads}
        assert by_symbol["ETHUSDT"]["verdict"] is not None
        assert by_symbol["BTCUSDT"]["verdict"] is None
        shown = dict(out)
    finally:
        gate.set()
        _restore_logs(saved)
    assert _wait_trend_slot(trend_eval) is True
    assert shown["BTCUSDT"][0] == UNAVAILABLE
    assert shown["ETHUSDT"][0] != UNAVAILABLE
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 1.8)


def test_successful_two_coin_press_read_counts(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    supplied = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    supplied_out = _eval_two_coins(db, trend_eval, monkeypatch, supplied, positions=[])
    assert supplied_out["BTCUSDT"][0] != UNAVAILABLE
    assert supplied_out["ETHUSDT"][0] != UNAVAILABLE
    assert supplied.calls.count("assert_key_safe") == 1
    assert supplied.calls.count("balance_rows") == 1
    assert supplied.calls.count("mark_price") == 2
    assert supplied.calls.count("book_ticker") == 2
    assert supplied.calls.count("leverage_bracket") == 2
    assert supplied.calls.count("position_risk") == 0
    missing = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    missing_out = _eval_two_coins(db, trend_eval, monkeypatch, missing, positions=None)
    assert missing_out["BTCUSDT"][0] != UNAVAILABLE
    assert missing_out["ETHUSDT"][0] != UNAVAILABLE
    assert missing.calls.count("assert_key_safe") == 1
    assert missing.calls.count("balance_rows") == 1
    assert missing.calls.count("mark_price") == 2
    assert missing.calls.count("book_ticker") == 2
    assert missing.calls.count("leverage_bracket") == 2
    assert missing.calls.count("position_risk") == 1


_SAFE_RESTRICTIONS = {
    "enableReading": True,
    "enableWithdrawals": False,
    "enableInternalTransfer": False,
    "permitsUniversalTransfer": False,
    "enableSpotAndMarginTrading": False,
    "enableFutures": False,
}
_MARKS = {"BTCUSDT": "111.61", "ETHUSDT": "222.22"}


def _shared_client_handler(request: httpx.Request) -> httpx.Response:
    parsed = urlparse(str(request.url))
    query = parse_qs(parsed.query)
    symbol = (query.get("symbol") or [""])[0].upper()
    path = parsed.path
    if path.endswith("/apiRestrictions"):
        return httpx.Response(200, json=_SAFE_RESTRICTIONS)
    if path.endswith("/premiumIndex"):
        return httpx.Response(200, json={"symbol": symbol, "markPrice": _MARKS[symbol]})
    if path.endswith("/ticker/bookTicker"):
        return httpx.Response(
            200,
            json={"symbol": symbol, "bidPrice": "1.0", "askPrice": "1.1"},
        )
    if path.endswith("/leverageBracket"):
        return httpx.Response(200, json=[{"symbol": symbol, "brackets": []}])
    if path.endswith("/balance"):
        return httpx.Response(200, json=[{"asset": "USDT", "availableBalance": "1000"}])
    if path.endswith("/positionRisk"):
        return httpx.Response(200, json=[])
    return httpx.Response(404, json={"error": path})


def test_shared_futures_client_keeps_symbol_and_attributes_across_threads() -> None:
    transport = httpx.MockTransport(_shared_client_handler)
    with httpx.Client(transport=transport) as http:
        client = BinanceFuturesClient(
            BinanceAuth(api_key="throwaway-key", hmac_secret="throwaway-secret"),
            client=http,
            base_url="https://fapi.binance.com",
        )
        before = {
            "auth": client._auth,
            "http": client._client,
            "base_url": client._base_url,
            "exchange_info": client._exchange_info,
            "filters": dict(client._filters),
        }

        def _read(symbol: str) -> tuple[str, Decimal, str, str]:
            client.assert_key_safe()
            mark = client.mark_price(symbol)
            book = client.book_ticker(symbol)
            brackets = client.leverage_bracket(symbol)
            client.balance_rows()
            client.position_risk()
            return symbol, mark, str(book.get("symbol")), str(brackets[0].get("symbol"))

        symbols = ["BTCUSDT", "ETHUSDT"] * 4
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(_read, symbols))
        after = {
            "auth": client._auth,
            "http": client._client,
            "base_url": client._base_url,
            "exchange_info": client._exchange_info,
            "filters": dict(client._filters),
        }
    assert after == before
    for symbol, mark, book_symbol, bracket_symbol in rows:
        assert mark == Decimal(_MARKS[symbol])
        assert book_symbol == symbol
        assert bracket_symbol == symbol


@pytest.mark.parametrize("blocked_symbol", [None, "BTCUSDT"])
def test_read_that_ends_during_the_ready_check_still_wakes_the_loop(
    db: sqlite3.Connection,
    trend_eval: Any,
    monkeypatch: pytest.MonkeyPatch,
    blocked_symbol: str | None,
) -> None:
    gate = threading.Event()
    last = threading.Event()

    class _LateBracket(FakeFutures):
        def book_ticker(self, symbol: str) -> dict[str, str]:
            if symbol == blocked_symbol:
                gate.wait()
            return super().book_ticker(symbol)

        def leverage_bracket(self, symbol: str) -> list[dict[str, Any]]:
            last.wait(2.0)
            return super().leverage_bracket(symbol)

    original = trend_eval._PressClient.job_reads_done

    def finish_reads_after_the_check(self: Any, symbol: str) -> bool:
        done = original(self, symbol)
        if not done and symbol == "ETHUSDT" and not last.is_set():
            last.set()
            others = [f for name, f in self._futures.items() if name != f"book_ticker:{blocked_symbol}"]
            wait(others, timeout=2.0)
        return done

    monkeypatch.setattr(trend_eval._PressClient, "job_reads_done", finish_reads_after_the_check)
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 0.5)
    futures = _LateBracket(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    try:
        out = _eval_two_coins(db, trend_eval, monkeypatch, futures, positions=[])
    finally:
        gate.set()
    assert _wait_trend_slot(trend_eval) is True
    assert out["ETHUSDT"][0] != UNAVAILABLE
    assert (out["BTCUSDT"][0] == UNAVAILABLE) is (blocked_symbol == "BTCUSDT")


def test_no_signed_read_starts_after_the_deadline(
    db: sqlite3.Connection, trend_eval: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    resume = threading.Event()
    original = trend_eval._PressClient._submit

    def pause_after_balance(self: Any, pool: Any, name: str, reader: Any) -> None:
        original(self, pool, name, reader)
        if name == "balance_rows":
            resume.wait()

    monkeypatch.setattr(trend_eval._PressClient, "_submit", pause_after_balance)
    monkeypatch.setattr(trend_eval, "_TREND_BUDGET_S", 0.5)
    futures = FakeFutures(mark=Decimal("111.61"), bid="111.51", ask="111.71")
    try:
        out = _eval_two_coins(db, trend_eval, monkeypatch, futures, positions=None)
        assert _signed_counts(futures) == (1, 0, 0)
    finally:
        resume.set()
    assert _wait_trend_slot(trend_eval) is True
    assert _signed_counts(futures) == (1, 0, 0)
    assert out["BTCUSDT"][0] == UNAVAILABLE
    assert out["ETHUSDT"][0] == UNAVAILABLE
