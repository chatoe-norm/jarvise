"""QM-5 Telegram read-only Quick preview. No orders, no SQLite writes."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from jarvise_assist import listen, quick_preview_tg
from jarvise_assist.futures import SymbolFilters
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_preview_tg import (
    handle_quick_preview_callback,
    list_preview_symbols,
    render_preview_message,
    run_preview,
)
from jarvise_assist.store import insert_explore_symbol
from jarvise_ingest.db import open_db
from jarvise_ingest.http import DEFAULT_TIMEOUT_S

_BANNED_BUTTONS = (
    "submit",
    "confirm",
    "execute",
    "place order",
    "ยืนยัน",
    "ส่งคำสั่ง",
    "ส่ง order",
)
_MODULE = Path(__file__).resolve().parents[1] / "src" / "jarvise_assist" / "quick_preview_tg.py"


@pytest.fixture(autouse=True)
def _reset_preview_workers() -> Any:
    quick_preview_tg._preview_active = 0
    yield
    deadline = time.monotonic() + 2
    while quick_preview_tg._preview_active and time.monotonic() < deadline:
        time.sleep(0.01)
    quick_preview_tg._preview_active = 0


def _review(*, can_submit: bool = True, decision: str = "pass") -> dict[str, Any]:
    preview = {
        "entry": "100.0100",
        "sl": "99.5000",
        "tp1": "101.2500",
        "tp2": None,
        "size": "0.123456789",
        "leverage": 5,
        "margin": "2.468024680",
        "margin_mode": "ISOLATED",
        "tif": None,
        "can_submit": can_submit,
        "blocks": [],
        "warnings": [],
    }
    return {
        "decision": decision,
        "reasons": [],
        "freshness": {"account": "fresh", "candles": "fresh"},
        "preview": preview,
    }


def _markup_texts(markup: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for row in markup.get("inline_keyboard") or []:
        for button in row:
            texts.append(str(button.get("text") or ""))
    return texts


def _assert_no_submit(markup: dict[str, Any]) -> None:
    blob = " ".join(_markup_texts(markup)).lower()
    for banned in _BANNED_BUTTONS:
        assert banned not in blob


def test_option_b_field_order_verbatim_and_nulls() -> None:
    text, markup = render_preview_message(symbol="BTCUSDT", side="long", review=_review())
    lines = [line for line in text.splitlines() if line[:2] in {f"{i}." for i in range(1, 10)}]
    assert lines == [
        "1. entry: 100.0100",
        "2. sl: 99.5000",
        "3. tp1: 101.2500",
        "4. tp2: —",
        "5. size: 0.123456789",
        "6. leverage: 5",
        "7. margin: 2.468024680",
        "8. margin_mode: ISOLATED",
        "9. tif: MARKET",
    ]
    assert "0.123456789" in text
    assert "2.468024680" in text
    assert "SL เป็นค่าที่ระบบสมมติจาก mark ตาม 1.5×ATR 4h · ขนาดคำนวณจากระยะนี้" in text
    _assert_no_submit(markup)


def test_refusal_renders_thai_blocks_and_warnings() -> None:
    review = {
        "decision": "fail",
        "reasons": [
            {
                "code": "universe",
                "severity": "block",
                "text_th": "เหรียญนี้อยู่นอกจักรวาลที่บอทเข้าไม้ได้",
            },
            {
                "code": "shadow_adx_di_btc",
                "severity": "warn",
                "text_th": "ADX/DI หรือตัวกรอง BTC ไม่ผ่านในโหมดเงา",
            },
        ],
        "freshness": {"account": "fresh", "candles": "fresh"},
        "preview": {
            "entry": None,
            "sl": None,
            "tp1": None,
            "tp2": None,
            "size": None,
            "leverage": None,
            "margin": None,
            "margin_mode": "ISOLATED",
            "tif": None,
            "can_submit": False,
        },
    }
    text, markup = render_preview_message(symbol="LINKUSDT", side="short", review=review)
    assert "ผล: fail" in text
    assert "เหรียญนี้อยู่นอกจักรวาลที่บอทเข้าไม้ได้ (universe)" in text
    assert "ADX/DI หรือตัวกรอง BTC ไม่ผ่านในโหมดเงา (shadow_adx_di_btc)" in text
    assert text.index("บล็อก") < text.index("คำเตือน") < text.index("Option B") < text.index("1. entry: —")
    assert "1. entry: —" in text
    assert "9. tif: MARKET" in text
    _assert_no_submit(markup)


def test_unavailable_fail_closed_render() -> None:
    review = {
        "decision": "unavailable",
        "reasons": [{"code": "account_unavailable", "severity": "block", "text_th": "อ่านบัญชีไม่สำเร็จ"}],
        "freshness": {"account": "unavailable", "candles": "unavailable"},
        "preview": None,
    }
    text, markup = render_preview_message(symbol="BTCUSDT", side="long", review=review)
    assert "ผล: unavailable" in text
    assert "อ่านบัญชีไม่สำเร็จ (account_unavailable)" in text
    assert "1. entry: —" in text
    assert "9. tif: —" in text
    _assert_no_submit(markup)


def test_can_submit_true_still_has_zero_submit_buttons() -> None:
    _text, markup = render_preview_message(symbol="BTCUSDT", side="long", review=_review(can_submit=True))
    _assert_no_submit(markup)
    assert _markup_texts(markup) == ["🔴 SHORT", "🔄 รีเฟรช", "เลือกเหรียญอื่น"]


class _SafeReader:
    def __init__(self) -> None:
        self.account_reads = 0
        self.key_checks = 0

    def assert_key_safe(self) -> dict[str, Any]:
        self.key_checks += 1
        return {"ok_for_assist": True}

    def mark_price(self, symbol: str) -> str:
        del symbol
        return "100"

    def usdt_wallet_and_available(self) -> tuple[str, str]:
        self.account_reads += 1
        raise RuntimeError("account should not matter for this stub")


class _UnsafeReader(_SafeReader):
    def assert_key_safe(self) -> dict[str, Any]:
        self.key_checks += 1
        raise RuntimeError("https://signed.example/secret?signature=abc")


def test_module_stays_read_only_and_off_quick_live() -> None:
    text = _MODULE.read_text(encoding="utf-8")
    assert "open_db" not in text
    assert "jarvise_assist.quick_live" not in text
    assert "build_trade_client" not in text
    assert "place_" not in text


def test_run_preview_never_calls_open_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "jarvise.db"
    conn = open_db(path)
    conn.close()

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("open_db must not run")

    monkeypatch.setattr("jarvise_ingest.db.open_db", boom)
    monkeypatch.setattr(
        "jarvise_assist.quick_preview_tg.review_symbol",
        lambda *_a, **_k: _review(),
    )
    before = path.read_bytes()
    result = run_preview(path, "BTCUSDT", "long", now_ms=1, reader=_SafeReader())
    symbols = list_preview_symbols(path, now_ms=1)
    assert result["decision"] == "pass"
    assert "BTCUSDT" in symbols
    assert path.read_bytes() == before


def test_assert_key_safe_failure_skips_signed_reads_and_sanitizes_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "jarvise.db"
    open_db(path).close()
    reader = _UnsafeReader()
    called = {"review": 0}

    def boom_review(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        called["review"] += 1
        return _review()

    monkeypatch.setattr("jarvise_assist.quick_preview_tg.review_symbol", boom_review)
    sent: list[str] = []

    def send(text: str, reply_markup: Any = None) -> None:
        del reply_markup
        sent.append(text)

    monkeypatch.setattr(
        "jarvise_assist.quick_preview_tg.build_futures_client",
        lambda **_kwargs: reader,
    )
    with caplog.at_level(logging.WARNING):
        quick_preview_tg._preview_worker(path, "BTCUSDT", "long", now_ms=1, send=send)
    assert reader.key_checks == 1
    assert reader.account_reads == 0
    assert called["review"] == 0
    assert sent == ["อ่านพรีวิว Quick ไม่ได้"]
    joined = " ".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in joined
    assert "signature=abc" not in joined
    assert "signed.example" not in joined


def test_qp_callback_returns_immediately_and_xx_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    conn = open_db(tmp_path / "listen.db")
    blocked = threading.Event()
    started = threading.Event()

    def slow_preview(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        started.set()
        blocked.wait(timeout=5)
        return _review()

    monkeypatch.setattr(quick_preview_tg, "run_preview", slow_preview)
    answers: list[Any] = []
    sent: list[str] = []

    def answer(cq_id: str, *, text: str | None = None) -> bool:
        answers.append((cq_id, text))
        return True

    def send(text: str, reply_markup: Any = None) -> None:
        del reply_markup
        sent.append(text)

    qp = {
        "callback_query": {
            "id": "cq-qp",
            "data": "qp:p:BTCUSDT:long",
            "message": {"message_id": 1, "chat": {"id": 42}, "text": "x"},
        }
    }
    t0 = time.monotonic()
    out = listen.process_update(conn, qp, send=send, answer=answer, now_ms_value=1)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert out.get("ok") is True
    assert started.wait(timeout=1)

    xx = {
        "callback_query": {
            "id": "cq-xx",
            "data": "xx:missing-intent",
            "message": {"message_id": 2, "chat": {"id": 42}, "text": "x"},
        }
    }
    t1 = time.monotonic()
    xx_out = listen.process_update(conn, xx, send=send, answer=answer, now_ms_value=1)
    assert time.monotonic() - t1 < 0.5
    assert xx_out.get("ok") is False

    ms = {
        "callback_query": {
            "id": "cq-ms",
            "data": "ms:missing-intent",
            "message": {"message_id": 3, "chat": {"id": 42}, "text": "x"},
        }
    }
    t2 = time.monotonic()
    ms_out = listen.process_update(conn, ms, send=send, answer=answer, now_ms_value=1)
    assert time.monotonic() - t2 < 0.5
    assert ms_out.get("ok") is False
    blocked.set()
    deadline = time.monotonic() + 2
    while quick_preview_tg._preview_active and time.monotonic() < deadline:
        time.sleep(0.01)
    conn.close()


def test_handle_preview_answers_before_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = open_db(tmp_path / "cb.db")
    order: list[str] = []

    def answer(text: str | None = None) -> None:
        del text
        order.append("answer")

    def send(text: str, reply_markup: Any = None) -> None:
        del text, reply_markup
        order.append("send")

    monkeypatch.setattr(
        quick_preview_tg,
        "run_preview",
        lambda *_a, **_k: time.sleep(0.2) or _review(),
    )
    handle_quick_preview_callback(
        conn,
        "qp:p:BTCUSDT:long",
        send=send,
        answer=answer,
        now_ms=1,
    )
    assert order[0] == "answer"
    deadline = time.monotonic() + 2
    while quick_preview_tg._preview_active and time.monotonic() < deadline:
        time.sleep(0.01)
    conn.close()


def _seed_atr(path: Path, symbol: str, atr: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_technicals (
                symbol TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                timeframe TEXT NOT NULL,
                open REAL, high REAL, low REAL, close REAL, volume REAL,
                atr_14 REAL,
                PRIMARY KEY (symbol, timestamp, timeframe)
            )
            """
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO market_technicals
            (symbol, timestamp, timeframe, open, high, low, close, volume, atr_14)
            VALUES (?, 1, '4h', 100, 101, 99, 100, 10, ?)
            """,
            (symbol, float(atr)),
        )
        conn.commit()
    finally:
        conn.close()


def _capture_stop(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_review(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["stop"] = kwargs.get("stop")
        if kwargs.get("stop") is None:
            return {
                "decision": "fail",
                "reasons": [{"code": "size_failed", "severity": "block", "text_th": "คำนวณขนาดไม่ได้"}],
                "freshness": {"account": "fresh", "candles": "fresh"},
                "preview": None,
            }
        return _review()

    monkeypatch.setattr("jarvise_assist.quick_preview_tg.review_symbol", fake_review)
    return captured


def test_explore_symbol_reads_atr_from_explore_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "jarvise.db"
    conn = open_db(path)
    insert_explore_symbol(conn, "LINKUSDT", 1)
    conn.execute(
        """
        INSERT OR REPLACE INTO market_technicals
        (symbol, timestamp, timeframe, open, high, low, close, volume, atr_14)
        VALUES ('LINKUSDT', 1, '4h', 100, 101, 99, 100, 10, 99)
        """
    )
    conn.commit()
    conn.close()
    _seed_atr(tmp_path / "assist-explore.db", "LINKUSDT", "2")
    captured = _capture_stop(monkeypatch)
    result = run_preview(path, "LINKUSDT", "long", now_ms=1, reader=_SafeReader())
    assert captured["stop"] == "97.00"
    assert result["decision"] == "pass"
    assert all(row.get("code") != "size_failed" for row in result.get("reasons") or [])


def test_scan_symbol_reads_atr_from_scan_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "jarvise.db"
    conn = open_db(path)
    conn.execute(
        """
        INSERT OR REPLACE INTO market_technicals
        (symbol, timestamp, timeframe, open, high, low, close, volume, atr_14)
        VALUES ('AVAXUSDT', 1, '4h', 100, 101, 99, 100, 10, 99)
        """
    )
    conn.commit()
    conn.close()
    _seed_atr(tmp_path / "assist-scan.db", "AVAXUSDT", "2")
    captured = _capture_stop(monkeypatch)
    result = run_preview(path, "AVAXUSDT", "short", now_ms=1, reader=_SafeReader())
    assert captured["stop"] == "103.00"
    assert result["decision"] == "pass"
    assert all(row.get("code") != "size_failed" for row in result.get("reasons") or [])


def test_missing_main_db_skips_signed_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _SafeReader()
    called = {"review": 0}

    def boom_review(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        called["review"] += 1
        return _review()

    monkeypatch.setattr("jarvise_assist.quick_preview_tg.review_symbol", boom_review)
    result = run_preview(tmp_path / "missing.db", "BTCUSDT", "long", now_ms=1, reader=reader)
    assert result["decision"] == "unavailable"
    assert reader.key_checks == 0
    assert reader.account_reads == 0
    assert called["review"] == 0


def test_timeout_keeps_worker_slots_until_inner_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = open_db(tmp_path / "cap.db")
    monkeypatch.setattr(quick_preview_tg, "PREVIEW_TIMEOUT_S", 0.2)
    blocked = threading.Event()
    started = threading.Event()
    lock = threading.Lock()
    active = 0
    peak = 0

    def slow_preview(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active >= 2:
                started.set()
        blocked.wait(timeout=5)
        with lock:
            active -= 1
        return _review()

    monkeypatch.setattr(quick_preview_tg, "run_preview", slow_preview)

    def answer(_text: str | None = None) -> None:
        return None

    def send(_text: str, reply_markup: Any = None) -> None:
        del reply_markup

    try:
        first = handle_quick_preview_callback(conn, "qp:p:BTCUSDT:long", send=send, answer=answer, now_ms=1)
        second = handle_quick_preview_callback(conn, "qp:p:ETHUSDT:short", send=send, answer=answer, now_ms=1)
        assert first.get("ok") is True
        assert second.get("ok") is True
        assert started.wait(timeout=1)
        time.sleep(0.35)
        assert quick_preview_tg._preview_active == 2
        third = handle_quick_preview_callback(conn, "qp:p:SOLUSDT:long", send=send, answer=answer, now_ms=1)
        assert third == {"ok": False, "reason": "busy"}
        assert peak <= quick_preview_tg.PREVIEW_WORKERS
        with lock:
            assert active <= quick_preview_tg.PREVIEW_WORKERS
    finally:
        blocked.set()
        deadline = time.monotonic() + 2
        while quick_preview_tg._preview_active and time.monotonic() < deadline:
            time.sleep(0.01)
        conn.close()
    assert quick_preview_tg._preview_active == 0
    assert peak <= 2


def test_preview_http_client_uses_default_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "jarvise.db"
    open_db(path).close()
    captured: dict[str, Any] = {}

    def capture_client(*, client: Any = None, **_kwargs: Any) -> _SafeReader:
        captured["client"] = client
        return _SafeReader()

    monkeypatch.setattr("jarvise_assist.quick_preview_tg.build_futures_client", capture_client)
    monkeypatch.setattr(
        "jarvise_assist.quick_preview_tg.review_symbol",
        lambda *_a, **_k: _review(),
    )

    def send(_text: str, reply_markup: Any = None) -> None:
        del reply_markup

    quick_preview_tg._preview_worker(path, "BTCUSDT", "long", now_ms=1, send=send)
    http = captured["client"]
    assert http is not None
    assert http.timeout.read == DEFAULT_TIMEOUT_S
    deadline = time.monotonic() + 2
    while quick_preview_tg._preview_active and time.monotonic() < deadline:
        time.sleep(0.01)
    assert quick_preview_tg._preview_active == 0


# 2025-12-19 12:00:00 UTC / 19:00 Asia/Bangkok
_NOW = 1_766_145_600_000
_DAY_START = 1_766_077_200_000
_DAY_END = 1_766_163_600_000
_DAY_ID = "2025-12-19@0000"
_SYNTH_READ_KEY = "synthetic-review-read-key"


class _MainnetReader:
    """Mainnet-like reader with api_key and no venue. QM-5 must tag module-built clients."""

    def __init__(self) -> None:
        self.api_key = _SYNTH_READ_KEY
        self.wallet = Decimal("10000")
        self.available = Decimal("10000")
        self.mark = Decimal("100")
        self.bid = Decimal("99.99")
        self.ask = Decimal("100.01")

    def assert_key_safe(self) -> dict[str, Any]:
        return {"ok_for_assist": True}

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self.wallet, self.available

    def cached_unrealized_usdt(self) -> str:
        return "0"

    def position_risk(self, *, symbol: str | None = None) -> list[Any]:
        del symbol
        return []

    def mark_price(self, symbol: str) -> Decimal:
        del symbol
        return self.mark

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        del symbol
        return SymbolFilters(
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5"),
            tick_size=Decimal("0.01"),
        )

    def open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        del symbol
        return []

    def open_algo_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        del symbol
        return []

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return [*self.open_orders(symbol=symbol), *self.open_algo_orders(symbol=symbol)]

    def book_ticker(self, symbol: str) -> dict[str, Any]:
        del symbol
        return {"bidPrice": str(self.bid), "askPrice": str(self.ask)}


def _seed_venue_ledger(path: Path, *, venue: str) -> None:
    conn = open_db(path)
    try:
        conn.execute(
            "UPDATE assist_quick_settings SET risk_pct=?, cap_pct=? WHERE id=1",
            (0.5, 5.0),
        )
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_max_leverage', '5', ?)",
            (_NOW,),
        )
        step_4h = 14_400_000
        start_4h = _NOW - 80 * step_4h
        for i in range(80):
            ts = start_4h + i * step_4h
            px = 100 + (i % 7)
            conn.execute(
                """
                INSERT OR REPLACE INTO market_technicals
                (symbol, timestamp, timeframe, open, high, low, close, volume, atr_14)
                VALUES ('BTCUSDT', ?, '4h', ?, ?, ?, ?, 10, 2)
                """,
                (ts, px, px + 1, px - 1, px),
            )
        step_1h = 3_600_000
        start_1h = _NOW - 80 * step_1h
        for i in range(80):
            ts = start_1h + i * step_1h
            px = 100 + (i % 5)
            conn.execute(
                """
                INSERT OR REPLACE INTO market_technicals
                (symbol, timestamp, timeframe, open, high, low, close, volume)
                VALUES ('BTCUSDT', ?, '1h', ?, ?, ?, ?, 10)
                """,
                (ts, px, px + 1, px - 1, px),
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO assist_quick_account
            (venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp,
             credential_era, rotation_pending, confirmed_by_owner, confirmed_at_ms, updated_at_ms)
            VALUES (?, 'fp', 'label', 'jvq-acctfp-v1', 't', ?, 0, 0, 1, ?, ?)
            """,
            (venue, key_fingerprint(venue, _SYNTH_READ_KEY), _NOW, _NOW),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO assist_quick_day_record
            (venue, account_fp, day_id, day_start_ms, day_end_ms, reset_hhmm,
             day_start_equity, risk_pct_frozen, u, frozen_at_ms)
            VALUES (?, 'fp', ?, ?, ?, '00:00', '10000', '0.5', '50', ?)
            """,
            (venue, _DAY_ID, _DAY_START, _DAY_END, _DAY_START),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO analysis_output
            (analysis_id, timestamp, symbol, timeframe, regime_state, confidence_score, action)
            VALUES ('BTCUSDT-4h', ?, 'BTCUSDT', '4h', 'trend', 0.8, 'long')
            """,
            (_NOW - 14_400_000,),
        )
        conn.commit()
    finally:
        conn.close()


def _reason_codes(review: dict[str, Any]) -> set[str]:
    return {str(row.get("code")) for row in (review.get("reasons") or []) if isinstance(row, dict)}


def _can_submit(review: dict[str, Any]) -> bool:
    preview = review.get("preview")
    if isinstance(preview, dict) and preview.get("can_submit") is True:
        return True
    return review.get("can_submit") is True


def _patch_mainnet_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    def build(*, client: Any = None, **_kwargs: Any) -> _MainnetReader:
        del client
        return _MainnetReader()

    monkeypatch.setattr("jarvise_assist.quick_preview_tg.build_futures_client", build)


def test_paper_ledger_mainnet_preview_is_venue_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "jarvise.db"
    _seed_venue_ledger(path, venue="paper")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "off")
    _patch_mainnet_builder(monkeypatch)

    direct = run_preview(path, "BTCUSDT", "long", now_ms=_NOW)
    assert "venue_mismatch" in _reason_codes(direct)
    assert _can_submit(direct) is False

    captured: dict[str, Any] = {}
    real_run = quick_preview_tg.run_preview

    def wrap_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = real_run(*args, **kwargs)
        captured["review"] = result
        return result

    monkeypatch.setattr(quick_preview_tg, "run_preview", wrap_run)
    sent: list[str] = []

    def send(text: str, reply_markup: Any = None) -> None:
        del reply_markup
        sent.append(text)

    quick_preview_tg._preview_worker(path, "BTCUSDT", "long", now_ms=_NOW, send=send)
    worker_review = captured["review"]
    assert "venue_mismatch" in _reason_codes(worker_review)
    assert _can_submit(worker_review) is False
    assert sent
    assert "venue_mismatch" in sent[0]


def test_live_ledger_mainnet_preview_has_no_venue_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "jarvise.db"
    _seed_venue_ledger(path, venue="live")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    _patch_mainnet_builder(monkeypatch)

    direct = run_preview(path, "BTCUSDT", "long", now_ms=_NOW)
    assert "venue_mismatch" not in _reason_codes(direct)

    captured: dict[str, Any] = {}
    real_run = quick_preview_tg.run_preview

    def wrap_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = real_run(*args, **kwargs)
        captured["review"] = result
        return result

    monkeypatch.setattr(quick_preview_tg, "run_preview", wrap_run)

    def send(_text: str, reply_markup: Any = None) -> None:
        del reply_markup

    quick_preview_tg._preview_worker(path, "BTCUSDT", "long", now_ms=_NOW, send=send)
    assert "venue_mismatch" not in _reason_codes(captured["review"])


def test_preview_worker_start_failure_releases_one_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    quick_preview_tg._preview_active = 2

    def boom(self: Any) -> None:
        del self
        raise RuntimeError("start failed")

    monkeypatch.setattr(quick_preview_tg.Thread, "start", boom)

    def send(_text: str, reply_markup: Any = None) -> None:
        del reply_markup

    quick_preview_tg._preview_worker(Path("unused.db"), "BTCUSDT", "long", now_ms=1, send=send)
    assert quick_preview_tg._preview_active == 1


def test_preview_worker_send_failure_releases_one_slot_not_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "jarvise.db"
    open_db(path).close()
    quick_preview_tg._preview_active = 2
    monkeypatch.setattr(
        "jarvise_assist.quick_preview_tg.build_futures_client",
        lambda **_kwargs: _SafeReader(),
    )
    monkeypatch.setattr(
        "jarvise_assist.quick_preview_tg.review_symbol",
        lambda *_a, **_k: _review(),
    )
    calls = {"n": 0}

    def send(_text: str, reply_markup: Any = None) -> None:
        del reply_markup
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("send failed")

    quick_preview_tg._preview_worker(path, "BTCUSDT", "long", now_ms=1, send=send)
    deadline = time.monotonic() + 2
    while quick_preview_tg._preview_active > 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert quick_preview_tg._preview_active == 1


def test_refusal_without_preview_renders_tif_dash() -> None:
    review = {
        "decision": "fail",
        "reasons": [{"code": "venue_mismatch", "severity": "block", "text_th": "บัญชีไม่ตรงสมุด"}],
        "freshness": {"account": "fresh", "candles": "fresh"},
        "preview": None,
    }
    text, markup = render_preview_message(symbol="BTCUSDT", side="long", review=review)
    assert "9. tif: —" in text
    _assert_no_submit(markup)
