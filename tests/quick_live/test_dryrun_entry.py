"""PR-E3: Quick dry-run entry through listen.process_update."""

from __future__ import annotations

import json
import re
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect
from tests.quick_live.test_ledger import _relax_policy
from tests.quick_live.test_paper_exits import _hooks, _pass
from tests.test_assist_quick_card import QuickFake, _cq, _msg, _seed_settings

from jarvise_assist.listen import process_update
from jarvise_assist.quick_live import monitor as monitor_mod
from jarvise_assist.quick_live.alerts import Alerter, alert_text
from jarvise_assist.quick_live.guard import run_guard_pass
from jarvise_assist.quick_live.monitor import QuickMonitor, _build_protect
from jarvise_assist.quick_live.protect_pool import ProtectHooks
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_ingest.db import open_db

SYMBOL = "BTCUSDT"
OWNER = 42
PREFIX = "🧪 DRY-RUN (ไม้จำลอง)"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


class _Fake(QuickFake):
    def __init__(self, **kwargs: Any) -> None:
        wallet_values = kwargs.pop("wallet_values", None)
        super().__init__(**kwargs)
        self.wallet_reads = 0
        self.wallet_values: list[Decimal] | None = wallet_values

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        self.wallet_reads += 1
        if self.wallet_values:
            idx = min(self.wallet_reads - 1, len(self.wallet_values) - 1)
            value = self.wallet_values[idx]
            return value, value
        return super().usdt_wallet_and_available()

    def leverage_bracket(self, symbol: str) -> Any:
        return [
            {
                "symbol": symbol.upper(),
                "brackets": [
                    {
                        "bracket": 1,
                        "initialLeverage": 5,
                        "notionalCap": 1000000,
                        "notionalFloor": 0,
                        "maintMarginRatio": 0.004,
                    }
                ],
            }
        ]


def _fake(**kwargs: Any) -> _Fake:
    marks = kwargs.pop("marks", {SYMBOL: Decimal("100")})
    return _Fake(
        balance=kwargs.pop("balance", Decimal("10000")),
        marks=marks,
        ticks={SYMBOL: Decimal("0.1")},
        steps={SYMBOL: Decimal("0.001")},
        min_qty={SYMBOL: Decimal("0.001")},
        min_notional={SYMBOL: Decimal("5")},
        **kwargs,
    )


def _http(
    monkeypatch: pytest.MonkeyPatch,
    marks: dict[str, str],
    *,
    times: list[int] | None = None,
    stamp: Any = None,
) -> list[str]:
    seen: list[str] = []
    clock = {"n": 0}

    def reply(request: httpx.Request) -> httpx.Response:
        url = request.url
        seen.append(f"{request.method} {url.path}")
        assert request.method == "GET"
        symbol = str(url.params.get("symbol") or SYMBOL)
        mark = marks.get(symbol, marks.get(SYMBOL, "100.0"))
        if stamp is not None:
            stamp_ms = int(stamp())
        elif times is not None:
            stamp_ms = times[min(clock["n"], len(times) - 1)]
            clock["n"] += 1
        else:
            stamp_ms = int(time.time() * 1000) - (10_000 if marks.get("_stale") else 0)
        if url.path == "/fapi/v1/premiumIndex":
            return httpx.Response(200, json={"symbol": symbol, "markPrice": mark, "time": stamp_ms})
        if url.path == "/fapi/v1/ticker/price":
            return httpx.Response(200, json={"symbol": symbol, "price": mark})
        if url.path == "/fapi/v1/ticker/bookTicker":
            tick = Decimal(mark) * Decimal("0.0001")
            return httpx.Response(
                200,
                json={
                    "symbol": symbol,
                    "bidPrice": format(Decimal(mark) - tick, "f"),
                    "askPrice": format(Decimal(mark) + tick, "f"),
                },
            )
        if url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(
                200,
                json={
                    "rateLimits": [],
                    "symbols": [
                        {
                            "symbol": SYMBOL,
                            "filters": [
                                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                                {"filterType": "MIN_NOTIONAL", "notional": "5"},
                            ],
                        }
                    ],
                },
            )
        if url.path == "/fapi/v1/klines":
            now = int(marks.get("_now") or time.time() * 1000)
            rows = []
            aligned = (now // 60_000) * 60_000
            for i in range(40):
                open_ms = aligned - (40 - i) * 60_000
                rows.append([open_ms, mark, mark, mark, mark, "1", open_ms + 59_999, "1", 1, "1", "1", "0"])
            return httpx.Response(200, json=rows)
        pytest.fail(f"unexpected HTTP GET {url}")

    current = httpx.Client.__init__
    guarded_init = getattr(current, "_jarvise_orig", current)
    transport = httpx.MockTransport(reply)

    def with_mock(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs.pop("transport", None)
        guarded_init(self, *args, transport=transport, **kwargs)

    with_mock._jarvise_orig = guarded_init  # type: ignore[attr-defined]
    monkeypatch.setattr(httpx.Client, "__init__", with_mock)
    return seen


def _env(monkeypatch: pytest.MonkeyPatch, *, quick: str = "dryrun", assist: str = "testnet") -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(OWNER))
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", quick)
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", assist)
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    monkeypatch.setattr(
        "jarvise_assist.quick_live.entry.kill_switch_state",
        lambda strict=True: {"known": True, "engaged": False, "reason": None, "error": None},
    )
    monkeypatch.setattr("jarvise_assist.quick_live.entry.effective_window_state", lambda: "closed")
    monkeypatch.setattr("jarvise_assist.quick_live.entry.time.sleep", lambda _s: None)


def _heartbeat(conn: Any, now: int) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_heartbeat (worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms)
        VALUES ('guard', ?, 'dryrun', 'on', ?)
        ON CONFLICT(worker) DO UPDATE SET
            last_ok_ms=excluded.last_ok_ms,
            quick_mode=excluded.quick_mode,
            guard_mode=excluded.guard_mode,
            updated_at_ms=excluded.updated_at_ms
        """,
        (now, now),
    )
    conn.commit()


def _ready(tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Path, _Fake, list[str]]:
    db = tmp_path / name
    conn = connect(tmp_path, db.name)
    _seed_settings(conn)
    _relax_policy(conn)
    now = int(time.time() * 1000)
    _heartbeat(conn, now)
    fake = _fake()
    sent: list[str] = []

    def send(text: str, **_kw: Any) -> int:
        sent.append(text)
        return 1

    return conn, db, fake, sent


def _capture() -> tuple[list[tuple[str, dict[str, Any]]], Any]:
    sent: list[tuple[str, dict[str, Any]]] = []

    def send(text: str, **kw: Any) -> int:
        sent.append((text, kw))
        send.last = text  # type: ignore[attr-defined]
        return 1

    send.last = ""  # type: ignore[attr-defined]
    return sent, send


def _quote_card(conn: Any, fake: _Fake, send: Any, *, side: str = "long") -> str:
    stop = "95" if side == "long" else "105"
    out = process_update(conn, _msg(f"q BTC {side} {stop}"), send=send, futures=fake)
    assert out.get("ok") is True, out
    card_id = str(out["card_id"])
    return card_id


def _preview_id(conn: Any) -> str:
    row = conn.execute(
        "SELECT intent_id FROM assist_quick_event WHERE kind='paper_preview' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    return str(row["intent_id"])


def _enter(conn: Any, fake: _Fake, send: Any, *, side: str = "long") -> str:
    process_update(conn, _msg("q bot on"), send=send, futures=fake)
    card_id = _quote_card(conn, fake, send, side=side)
    before = conn.execute(
        "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_preview'"
    ).fetchone()["n"]
    process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
    after = conn.execute(
        "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_preview'"
    ).fetchone()["n"]
    assert int(after) > int(before), getattr(send, "last", "preview was not stored")
    preview_id = _preview_id(conn)
    process_update(conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
    return preview_id


@pytest.mark.parametrize("side", ["long", "short"])
def test_dryrun_entry_fill_stop_and_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str) -> None:
    _env(monkeypatch)
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    conn, db, fake, _sent = _ready(tmp_path, f"entry-{side}.db", monkeypatch)
    sent, send = _capture()
    try:
        preview_id = _enter(conn, fake, send, side=side)
        texts = [item[0] for item in sent]
        assert any(
            text.startswith(PREFIX) and "เข้าแล้ว" in text and "กำลังวาง stop โดยการ์ดเฝ้า" in text
            for text in texts
        )
        fill = conn.execute(
            "SELECT price FROM assist_quick_fill WHERE intent_id=? AND leg='entry'",
            (preview_id,),
        ).fetchone()
        assert fill is not None and Decimal(str(fill["price"])) == Decimal("100")
        now = int(time.time() * 1000)
        _mon, hooks, alerter = _hooks(tmp_path, db, now)
        try:
            _pass(conn, hooks, alerter, now)
            marks[SYMBOL] = "94.0" if side == "long" else "106.0"
            for _ in range(6):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, alerter, now)
                state = conn.execute(
                    "SELECT state FROM assist_quick_intent WHERE intent_id=?", (preview_id,)
                ).fetchone()
                if state is not None and str(state["state"]) == "CLEANED":
                    break
            state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (preview_id,)
            ).fetchone()
            assert state is not None and str(state["state"]) == "CLEANED"
        finally:
            hooks.shutdown()
            monitor_mod._GUARD_LOGGED.clear()
    finally:
        conn.close()


def test_double_confirm_fills_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    _http(monkeypatch, {SYMBOL: "100.0"})
    conn, _db, fake, _ = _ready(tmp_path, "double.db", monkeypatch)
    sent, send = _capture()
    try:
        preview_id = _enter(conn, fake, send)
        first = [text for text, _kw in sent if "เข้าแล้ว" in text][-1]
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        fills = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE intent_id=? AND leg='entry'",
            (preview_id,),
        ).fetchone()
        assert fills is not None and int(fills["n"]) == 1
        assert sent[-1][0] == first
    finally:
        conn.close()


def test_wallet_change_on_first_day_does_not_u_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    _http(monkeypatch, {SYMBOL: "100.0"})
    conn, _db, fake, _ = _ready(tmp_path, "wallet.db", monkeypatch)
    fake.wallet_values = [Decimal("10000"), Decimal("10000"), Decimal("8000"), Decimal("8000")]
    sent, send = _capture()
    try:
        preview_id = _enter(conn, fake, send)
        fill = conn.execute(
            "SELECT 1 FROM assist_quick_fill WHERE intent_id=? AND leg='entry'",
            (preview_id,),
        ).fetchone()
        assert fill is not None
        assert not any("u_mismatch" in text for text, _kw in sent)
    finally:
        conn.close()


def test_preconfirm_mark_retries_then_fills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    state = {"confirm": False, "n": 0}

    def stamp() -> int:
        now_ms = int(time.time() * 1000)
        if not state["confirm"]:
            return now_ms
        state["n"] += 1
        if state["n"] <= 3:
            return now_ms - 5_000
        return now_ms

    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks, stamp=stamp)
    conn, _db, fake, _ = _ready(tmp_path, "retry.db", monkeypatch)
    sent, send = _capture()
    try:
        process_update(conn, _msg("q bot on"), send=send, futures=fake)
        card_id = _quote_card(conn, fake, send)
        process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        preview_id = _preview_id(conn)
        state["confirm"] = True
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        fill = conn.execute(
            "SELECT price FROM assist_quick_fill WHERE intent_id=? AND leg='entry'",
            (preview_id,),
        ).fetchone()
        assert fill is not None
    finally:
        conn.close()


def test_all_stale_marks_refuse_without_fill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    marks = {SYMBOL: "100.0", "_stale": "1"}
    _http(monkeypatch, marks)
    conn, _db, fake, _ = _ready(tmp_path, "stale.db", monkeypatch)
    sent, send = _capture()
    try:
        process_update(conn, _msg("q bot on"), send=send, futures=fake)
        card_id = _quote_card(conn, fake, send)
        process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        preview_id = _preview_id(conn)
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        fills = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()
        assert fills is not None and int(fills["n"]) == 0
        assert sent[-1][0].startswith(PREFIX)
    finally:
        conn.close()


def test_expired_cancelled_or_toggle_off_refuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    _http(monkeypatch, {SYMBOL: "100.0"})
    conn, _db, fake, _ = _ready(tmp_path, "refuse.db", monkeypatch)
    sent, send = _capture()
    try:
        process_update(conn, _msg("q bot on"), send=send, futures=fake)
        card_id = _quote_card(conn, fake, send)
        process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        preview_id = _preview_id(conn)
        real_time = time.time
        monkeypatch.setattr(
            "jarvise_assist.quick_live.entry.time.time",
            lambda: real_time() + 120,
        )
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        monkeypatch.setattr("jarvise_assist.quick_live.entry.time.time", real_time)
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0

        card_id = _quote_card(conn, fake, send)
        process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        preview_id = _preview_id(conn)
        process_update(
            conn, _cq(f"qe:n:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0

        card_id = _quote_card(conn, fake, send)
        process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        preview_id = _preview_id(conn)
        process_update(conn, _msg("q bot off"), send=send, futures=fake)
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert any(text.startswith(PREFIX) for text, _ in sent)
    finally:
        conn.close()


def test_bot_off_leaves_open_trade_to_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    conn, db, fake, _ = _ready(tmp_path, "off-open.db", monkeypatch)
    sent, send = _capture()
    try:
        preview_id = _enter(conn, fake, send)
        process_update(conn, _msg("q bot off"), send=send, futures=fake)
        now = int(time.time() * 1000)
        _mon, hooks, alerter = _hooks(tmp_path, db, now)
        try:
            _pass(conn, hooks, alerter, now)
            marks[SYMBOL] = "94.0"
            for _ in range(6):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, alerter, now)
                state = conn.execute(
                    "SELECT state FROM assist_quick_intent WHERE intent_id=?", (preview_id,)
                ).fetchone()
                if state is not None and str(state["state"]) == "CLEANED":
                    break
            state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (preview_id,)
            ).fetchone()
            assert state is not None and str(state["state"]) == "CLEANED"
        finally:
            hooks.shutdown()
            monitor_mod._GUARD_LOGGED.clear()
    finally:
        conn.close()


@pytest.mark.parametrize("mode", ["off", "testnet", "live"])
def test_non_dryrun_modes_hide_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    _env(monkeypatch, quick=mode, assist="live" if mode == "live" else "testnet")
    _http(monkeypatch, {SYMBOL: "100.0"})
    conn, _db, fake, _ = _ready(tmp_path, f"mode-{mode}.db", monkeypatch)
    sent, send = _capture()
    try:
        process_update(conn, _msg("q bot on"), send=send, futures=fake)
        if mode == "testnet":
            assert any("TESTNET" in text for text, _kw in sent)
        else:
            assert any("dryrun" in text for text, _kw in sent)
        out = process_update(conn, _msg("q BTC long 95"), send=send, futures=fake)
        markup = sent[-1][1].get("reply_markup") or {}
        buttons = [btn.get("text") for row in markup.get("inline_keyboard", []) for btn in row]
        assert "🧪 DRY-RUN ให้บอทเข้า" not in buttons
        if out.get("card_id"):
            process_update(
                conn,
                _cq(f"qe:p:{out['card_id']}"),
                send=send,
                answer=lambda *_a, **_k: None,
                futures=fake,
            )
        events = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_preview'"
        ).fetchone()
        assert events is not None and int(events["n"]) == 0
        armed = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_account WHERE venue='paper'").fetchone()
        assert armed is not None and int(armed["n"]) == 0
    finally:
        conn.close()


def test_foreign_chat_qe_and_q_bot_do_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    _http(monkeypatch, {SYMBOL: "100.0"})
    conn, _db, fake, _ = _ready(tmp_path, "foreign.db", monkeypatch)
    sent, send = _capture()
    try:
        foreign_msg = {"message": {"chat": {"id": 99}, "text": "q bot on"}}
        foreign_cb = {
            "callback_query": {
                "id": "cq-f",
                "data": "qe:p:card",
                "message": {"chat": {"id": 99}, "message_id": 1},
            }
        }
        assert process_update(conn, foreign_msg, send=send, futures=fake) == {"ignored": "foreign_chat"}
        assert process_update(conn, foreign_cb, send=send, futures=fake)["ignored"] == "foreign_chat"
        assert sent == []
        assert (
            conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_inert_setting WHERE key='quick_bot_enabled'"
            ).fetchone()["n"]
            == 0
        )
    finally:
        conn.close()


def test_zero_signed_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    seen = _http(monkeypatch, {SYMBOL: "100.0"})
    conn, _db, fake, _ = _ready(tmp_path, "writes.db", monkeypatch)
    sent, send = _capture()
    called = {"trade": 0}

    def boom(*_a: Any, **_k: Any) -> Any:
        called["trade"] += 1
        raise AssertionError("build_trade_client")

    monkeypatch.setattr("jarvise_assist.execute.build_trade_client", boom)
    try:
        preview_id = _enter(conn, fake, send)
        assert called["trade"] == 0
        assert all(item.startswith("GET ") for item in seen)
        rows = conn.execute(
            """
            SELECT dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                   dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
            FROM assist_quick_attempt WHERE intent_id=?
            """,
            (preview_id,),
        ).fetchall()
        assert rows
        for row in rows:
            assert row["dispatch_signed_ts_ms"] is None
            assert row["dispatch_recv_window_ms"] is None
            assert row["dispatch_payload_hash"] is None
            assert row["dispatch_lease_expires_mono_ms"] is None
            assert row["dispatch_lease_expires_wall_ms"] is None
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_registration").fetchone()["n"] == 0
        watch = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%watch%'"
        ).fetchall()
        for table in watch:
            count = conn.execute(f"SELECT COUNT(*) AS n FROM {table['name']}").fetchone()
            assert count is not None and int(count["n"]) == 0
    finally:
        conn.close()


def test_alert_labels_paper_demo_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    conn, db, fake, _ = _ready(tmp_path, "alerts.db", monkeypatch)
    sent, send = _capture()
    captured: list[str] = []
    try:
        preview_id = _enter(conn, fake, send)
        now = int(time.time() * 1000)
        alerter = Alerter(lambda text, **_kw: captured.append(text) or 1)
        mon = QuickMonitor(
            db,
            mode="on",
            factory=lambda *_a: (_ for _ in ()).throw(AssertionError("exchange reader")),
            alerter=alerter,
            clock=lambda: now,
            wait=None,
            guard_pass=run_guard_pass,
            feed_pass=lambda *_a, **_k: None,
        )
        hooks = _build_protect(mon)
        assert isinstance(hooks, ProtectHooks)
        hooks_alerter = alerter
        try:
            for _ in range(4):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, hooks_alerter, now)
            marks[SYMBOL] = "106.0"
            for _ in range(8):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, hooks_alerter, now)
            paper_be = [text for text in captured if "เสมอตัว" in text]
            assert paper_be
            assert paper_be[0].startswith("🧪 DRY-RUN (ไม้จำลอง) · ")
            assert "ยืนยันบนกระดานแล้ว" not in paper_be[0]
            deferred: list[str] = []
            delayed = Alerter(lambda text, **_kw: deferred.append(text) or 1)
            delayed.try_send(
                conn,
                kind="paper_no_exchange",
                symbol=SYMBOL,
                intent=preview_id,
                generation=0,
                now_ms=now,
                defer=True,
            )
            delayed.flush(conn, now)
            assert deferred and deferred[0].startswith("🧪 DRY-RUN (ไม้จำลอง) · ")
        finally:
            hooks.shutdown()
            monitor_mod._GUARD_LOGGED.clear()

        demo = open_db(tmp_path / "demo-alert.db")
        try:
            demo.execute(
                """
                INSERT INTO assist_quick_intent (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
                VALUES ('demo-1', 'demo', 'fp', 'BTCUSDT', 'quick', 'OPEN', 0, 1)
                """
            )
            demo.commit()
            demo_texts: list[str] = []
            Alerter(lambda text, **_kw: demo_texts.append(text) or 1).try_send(
                demo, kind="be_moved", symbol="BTC", intent="demo-1", generation=0, now_ms=2
            )
            assert demo_texts == [alert_text("be_moved", "BTC")]
            live = open_db(tmp_path / "live-alert.db")
            live.execute(
                """
                INSERT INTO assist_quick_intent (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
                VALUES ('live-1', 'live', 'fp', 'BTCUSDT', 'quick', 'OPEN', 0, 1)
                """
            )
            live.commit()
            live_texts: list[str] = []
            Alerter(lambda text, **_kw: live_texts.append(text) or 1).try_send(
                live, kind="be_moved", symbol="BTC", intent="live-1", generation=0, now_ms=2
            )
            assert live_texts == [alert_text("be_moved", "BTC")]
            live.close()
        finally:
            demo.close()
    finally:
        conn.close()


def test_seeded_policy_invalid_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    _http(monkeypatch, {SYMBOL: "100.0"})
    db = tmp_path / "policy.db"
    conn = connect(tmp_path, db.name)
    _seed_settings(conn)
    now = int(time.time() * 1000)
    _heartbeat(conn, now)
    fake = _fake()
    sent, send = _capture()
    try:
        process_update(conn, _msg("q bot on"), send=send, futures=fake)
        card_id = _quote_card(conn, fake, send)
        process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        preview_id = _preview_id(conn)
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert any("policy-check" in text for text, _kw in sent)
    finally:
        conn.close()


def test_e2_gaps_pnl_tp1_trim_and_time_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    conn, db, fake, _ = _ready(tmp_path, "gaps.db", monkeypatch)
    conn.execute(
        """
        INSERT INTO assist_quick_config (key, value, updated_at_ms)
        VALUES ('quick_tp1_r', '1.5', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """
    )
    conn.execute(
        """
        INSERT INTO assist_quick_config (key, value, updated_at_ms)
        VALUES ('quick_tp1_close_pct', '40', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """
    )
    conn.commit()
    sent, send = _capture()
    try:
        long_id = _enter(conn, fake, send, side="long")
        fill = conn.execute(
            "SELECT realized_pnl, commission FROM assist_quick_fill WHERE intent_id=? AND leg='entry'",
            (long_id,),
        ).fetchone()
        assert fill is not None
        assert Decimal(str(fill["realized_pnl"])) == Decimal("0")
        assert Decimal(str(fill["commission"])) > 0
        now = int(time.time() * 1000)
        _mon, hooks, alerter = _hooks(tmp_path, db, now)
        try:
            for _ in range(4):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, alerter, now)
            tps = [
                json.loads(r["detail_json"])
                for r in conn.execute(
                    "SELECT detail_json FROM assist_quick_event WHERE kind='paper_order' AND intent_id=?",
                    (long_id,),
                )
            ]
            tp1 = [item for item in tps if item.get("leg") == "tp1"]
            assert tp1
            assert Decimal(str(tp1[-1].get("trigger") or tp1[-1].get("price") or "0")) >= Decimal("107")
            marks[SYMBOL] = "94.0"
            for _ in range(6):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, alerter, now)
            close = conn.execute(
                "SELECT realized_pnl, commission FROM assist_quick_fill WHERE intent_id=? AND leg!='entry'",
                (long_id,),
            ).fetchone()
            assert close is not None
            assert close["realized_pnl"] is not None and close["commission"] is not None
            long_state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (long_id,)
            ).fetchone()
            assert long_state is not None and str(long_state["state"]) == "CLEANED"
        finally:
            hooks.shutdown()
            monitor_mod._GUARD_LOGGED.clear()

        marks[SYMBOL] = "100.0"
        fake.marks[SYMBOL] = Decimal("100")
        short_id = _enter(conn, fake, send, side="short")
        short_fill = conn.execute(
            "SELECT realized_pnl, commission FROM assist_quick_fill WHERE intent_id=? AND leg='entry'",
            (short_id,),
        ).fetchone()
        assert short_fill is not None and Decimal(str(short_fill["commission"])) > 0
        now = int(time.time() * 1000)
        _mon, hooks, alerter = _hooks(tmp_path, db, now)
        try:
            _pass(conn, hooks, alerter, now)
            marks[SYMBOL] = "106.0"
            for _ in range(6):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, alerter, now)
            short_close = conn.execute(
                "SELECT realized_pnl, commission FROM assist_quick_fill WHERE intent_id=? AND leg!='entry'",
                (short_id,),
            ).fetchone()
            assert short_close is not None
            short_state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (short_id,)
            ).fetchone()
            assert short_state is not None and str(short_state["state"]) == "CLEANED"
        finally:
            hooks.shutdown()
            monitor_mod._GUARD_LOGGED.clear()

        set_inert_override(conn, "quick_entry_slip_pct", "1", int(time.time() * 1000), source="test")
        conn.execute(
            """
            INSERT INTO assist_quick_config (key, value, updated_at_ms)
            VALUES ('quick_chase_r', '0.5', 0)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """
        )
        conn.commit()
        marks[SYMBOL] = "100.0"
        fake.marks[SYMBOL] = Decimal("100")
        process_update(conn, _msg("q bot on"), send=send, futures=fake)
        out = process_update(conn, _msg("q BTC long 99.5"), send=send, futures=fake)
        assert out.get("ok") is True, out
        card_id = str(out["card_id"])
        process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        trim_id = _preview_id(conn)
        marks[SYMBOL] = "100.2"
        process_update(conn, _cq(f"qe:y:{trim_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        trim_fill = conn.execute(
            "SELECT price FROM assist_quick_fill WHERE intent_id=? AND leg='entry'",
            (trim_id,),
        ).fetchone()
        assert trim_fill is not None, sent[-1][0]
        assert Decimal(str(trim_fill["price"])) == Decimal("100.2")
        now = int(time.time() * 1000)
        _mon, hooks, alerter = _hooks(tmp_path, db, now)
        try:
            for _ in range(6):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, alerter, now)
            trim_events = conn.execute(
                "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='protect_manage'",
                (trim_id,),
            ).fetchall()
            trim_blob = " ".join(str(r["detail_json"]) for r in trim_events)
            trim_fills = conn.execute(
                "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE intent_id=? AND leg='trim'",
                (trim_id,),
            ).fetchone()
            assert "trim" in trim_blob or (trim_fills is not None and int(trim_fills["n"]) >= 1)
            marks[SYMBOL] = "99.4"
            fake.marks[SYMBOL] = Decimal("99.4")
            for _ in range(8):
                now = int(time.time() * 1000)
                _heartbeat(conn, now)
                _pass(conn, hooks, alerter, now)
            trim_state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (trim_id,)
            ).fetchone()
            assert trim_state is not None and str(trim_state["state"]) == "CLEANED"
        finally:
            hooks.shutdown()
            monitor_mod._GUARD_LOGGED.clear()

        for key, value in (("quick_time_stop_tf", "1m"), ("quick_time_stop_minutes", "5")):
            conn.execute(
                """
                INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
                VALUES (?, ?, 'test', 0)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, value),
            )
        conn.execute(
            """
            INSERT INTO assist_quick_config (key, value, updated_at_ms)
            VALUES ('quick_time_stop_candles', '5', 0)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """
        )
        conn.commit()
    finally:
        conn.close()

    conn2, db2, fake2, _ = _ready(tmp_path, "gaps-ts.db", monkeypatch)
    for key, value in (("quick_time_stop_tf", "1m"), ("quick_time_stop_minutes", "5")):
        conn2.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES (?, ?, 'test', 0)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )
    conn2.execute(
        """
        INSERT INTO assist_quick_config (key, value, updated_at_ms)
        VALUES ('quick_time_stop_candles', '5', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """
    )
    conn2.commit()
    sent2, send2 = _capture()
    marks[SYMBOL] = "100.0"
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() - 360)
    monkeypatch.setattr("jarvise_assist.quick_live.entry.time.time", lambda: real_time() - 360)
    _heartbeat(conn2, int(time.time() * 1000))
    try:
        timed = _enter(conn2, fake2, send2, side="long")
        fill_row = conn2.execute(
            "SELECT event_ts_ms FROM assist_quick_fill WHERE intent_id=? AND leg='entry'",
            (timed,),
        ).fetchone()
        assert fill_row is not None, sent2[-1][0]
        fill_ms = int(fill_row["event_ts_ms"])
        monkeypatch.setattr(time, "time", real_time)
        monkeypatch.setattr("jarvise_assist.quick_live.entry.time.time", real_time)
        now = int(time.time() * 1000)
        marks["_now"] = str(now)
        stamp = fill_ms
        while stamp <= now:
            conn2.execute(
                """
                INSERT INTO assist_quick_event (
                    intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
                ) VALUES (?, NULL, 'paper', ?, 'protect_mfe', NULL, ?, ?)
                """,
                (timed, SYMBOL, json.dumps({"mark": "100.0", "ts_ms": stamp}), stamp),
            )
            stamp += 5_000
        conn2.commit()
        _mon, hooks, alerter = _hooks(tmp_path, db2, now)
        try:
            for _ in range(8):
                now = int(time.time() * 1000)
                _heartbeat(conn2, now)
                _pass(conn2, hooks, alerter, now)
            reason = conn2.execute(
                "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='protect_manage'",
                (timed,),
            ).fetchall()
            blob = " ".join(str(r["detail_json"]) for r in reason)
            assert "time_stop" in blob or "timestop" in blob, blob
        finally:
            hooks.shutdown()
            monitor_mod._GUARD_LOGGED.clear()
    finally:
        conn2.close()


def _fill_count(conn: Any) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill WHERE leg='entry'").fetchone()
    assert row is not None
    return int(row["n"])


def _flat_ops(conn: Any, intent_id: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE kind='generation_flat' AND intent_id=?
        ORDER BY id
        """,
        (intent_id,),
    ).fetchall()
    ops: list[str] = []
    for row in rows:
        detail = json.loads(str(row["detail_json"] or "{}"))
        ops.append(str(detail.get("op") or ""))
    return ops


def _preview_only(conn: Any, fake: _Fake, send: Any) -> str:
    process_update(conn, _msg("q bot on"), send=send, futures=fake)
    card_id = _quote_card(conn, fake, send)
    process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
    return _preview_id(conn)


def _stale_then_fresh_stamp(state: dict[str, Any]) -> Any:
    def stamp() -> int:
        now_ms = int(time.time() * 1000)
        if not state["confirm"]:
            return now_ms
        state["n"] += 1
        if state["n"] <= 3:
            return now_ms - 5_000
        return now_ms

    return stamp


def test_kill_switch_engaged_during_mark_wait_refuses_without_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    state: dict[str, Any] = {"confirm": False, "n": 0, "engaged": False}

    def kill(strict: bool = True) -> dict[str, Any]:
        del strict
        return {"known": True, "engaged": bool(state["engaged"]), "reason": None, "error": None}

    monkeypatch.setattr("jarvise_assist.quick_live.entry.kill_switch_state", kill)
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks, stamp=_stale_then_fresh_stamp(state))
    conn, _db, fake, _ = _ready(tmp_path, "ks-wait.db", monkeypatch)
    sent, send = _capture()
    try:
        preview_id = _preview_only(conn, fake, send)
        state["confirm"] = True

        def wait(_seconds: float) -> None:
            state["engaged"] = True

        monkeypatch.setattr("jarvise_assist.quick_live.entry.time.sleep", wait)
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        assert _fill_count(conn) == 0
        assert "kill_switch" in str(getattr(send, "last", "")) or "คิลสวิตช์" in str(getattr(send, "last", ""))
        assert any("คิลสวิตช์" in text for text, _kw in sent)
    finally:
        conn.close()


def test_heartbeat_stale_during_mark_wait_refuses_without_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    state: dict[str, Any] = {"confirm": False, "n": 0}
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks, stamp=_stale_then_fresh_stamp(state))
    conn, _db, fake, _ = _ready(tmp_path, "hb-wait.db", monkeypatch)
    sent, send = _capture()
    try:
        preview_id = _preview_only(conn, fake, send)
        state["confirm"] = True

        def wait(_seconds: float) -> None:
            stale = int(time.time() * 1000) - 60_000
            conn.execute(
                "UPDATE assist_quick_heartbeat SET last_ok_ms=?, updated_at_ms=? WHERE worker='guard'",
                (stale, stale),
            )
            conn.commit()

        monkeypatch.setattr("jarvise_assist.quick_live.entry.time.sleep", wait)
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        assert _fill_count(conn) == 0
        assert any("การ์ดเฝ้ายังไม่พร้อม" in text for text, _kw in sent)
    finally:
        conn.close()


@pytest.mark.parametrize("guard_env", ["off", "alert"])
def test_env_guard_off_or_alert_refuses_preview_and_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_env: str
) -> None:
    _env(monkeypatch)
    _http(monkeypatch, {SYMBOL: "100.0"})
    conn, _db, fake, _ = _ready(tmp_path, f"guard-env-{guard_env}.db", monkeypatch)
    sent, send = _capture()
    try:
        preview_id = _preview_only(conn, fake, send)
        monkeypatch.setenv("JARVISE_QUICK_GUARD", guard_env)
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        assert _fill_count(conn) == 0
        assert any("การ์ดเฝ้ายังไม่พร้อม" in text for text, _kw in sent)

        sent.clear()
        card_id = _quote_card(conn, fake, send)
        before = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_preview'"
        ).fetchone()["n"]
        process_update(conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake)
        after = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_preview'"
        ).fetchone()["n"]
        assert int(after) == int(before)
        assert any("การ์ดเฝ้ายังไม่พร้อม" in text for text, _kw in sent)
        _heartbeat(conn, int(time.time() * 1000))
    finally:
        conn.close()


def test_guard_settle_frees_slot_after_300s_without_new_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    conn, db, fake, _ = _ready(tmp_path, "slot-settle.db", monkeypatch)
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_max_concurrent', '1', 'test', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """
    )
    conn.commit()
    sent, send = _capture()
    clock = {"now": time.time()}
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    monkeypatch.setattr("jarvise_assist.quick_live.entry.time.time", lambda: clock["now"])
    try:
        _heartbeat(conn, int(clock["now"] * 1000))
        first = _enter(conn, fake, send)
        now = int(clock["now"] * 1000)
        _mon, hooks, alerter = _hooks(tmp_path, db, now)
        try:
            _pass(conn, hooks, alerter, now)
            marks[SYMBOL] = "94.0"
            for _ in range(6):
                clock["now"] = real_time()
                now = int(clock["now"] * 1000)
                marks["_now"] = str(now)
                _heartbeat(conn, now)
                _pass(conn, hooks, alerter, now)
                state = conn.execute(
                    "SELECT state FROM assist_quick_intent WHERE intent_id=?", (first,)
                ).fetchone()
                if state is not None and str(state["state"]) == "CLEANED":
                    break
            state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (first,)
            ).fetchone()
            assert state is not None and str(state["state"]) == "CLEANED"
            now = int(clock["now"] * 1000)
            _heartbeat(conn, now)
            _pass(conn, hooks, alerter, now)
            assert "flat_seen" in _flat_ops(conn, first)
            assert "losses_complete" not in _flat_ops(conn, first)

            marks[SYMBOL] = "100.0"
            sent.clear()
            process_update(conn, _msg("q bot on"), send=send, futures=fake)
            card_id = _quote_card(conn, fake, send)
            process_update(
                conn, _cq(f"qe:p:{card_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
            )
            preview_id = _preview_id(conn)
            process_update(
                conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
            )
            assert _fill_count(conn) == 1
            assert any("ครบจำนวนไม้พร้อมกันแล้ว" in text for text, _kw in sent)

            clock["now"] = clock["now"] + 301
            now = int(clock["now"] * 1000)
            marks["_now"] = str(now)
            _heartbeat(conn, now)
            for _ in range(3):
                _pass(conn, hooks, alerter, now)
            assert "losses_complete" in _flat_ops(conn, first)

            sent.clear()
            second = _enter(conn, fake, send)
            assert second != first
            assert _fill_count(conn) == 2
        finally:
            hooks.shutdown()
            monitor_mod._GUARD_LOGGED.clear()
    finally:
        conn.close()


def test_unreadable_and_insufficient_margin_use_different_texts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    _http(monkeypatch, {SYMBOL: "100.0"})
    conn, _db, fake, _ = _ready(tmp_path, "margin-text.db", monkeypatch)
    sent, send = _capture()
    try:
        preview_id = _preview_only(conn, fake, send)
        fake.usdt_wallet_and_available = lambda: (Decimal("10000"), Decimal("NaN"))  # type: ignore[method-assign]
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        unread = sent[-1][0]
        assert "อ่านมาร์จิ้นไม่ได้" in unread
        assert _fill_count(conn) == 0

        fake.usdt_wallet_and_available = lambda: (Decimal("10000"), Decimal("10000"))  # type: ignore[method-assign]
        preview_id = _preview_only(conn, fake, send)
        fake.usdt_wallet_and_available = lambda: (Decimal("10000"), Decimal("1.12345678"))  # type: ignore[method-assign]
        process_update(
            conn, _cq(f"qe:y:{preview_id}"), send=send, answer=lambda *_a, **_k: None, futures=fake
        )
        short = sent[-1][0]
        assert "อ่านมาร์จิ้นไม่ได้" not in short
        assert "มาร์จิ้นไม่พอ" in short
        assert "มี 1.12 USDT" in short
        assert "1.12345678" not in short
        amounts = re.findall(r"\d+\.\d+", short)
        assert len(amounts) == 2
        assert all(re.fullmatch(r"\d+\.\d{2}", amount) for amount in amounts)
        assert amounts[0] != amounts[1]
        assert _fill_count(conn) == 0
        assert unread != short
    finally:
        conn.close()
