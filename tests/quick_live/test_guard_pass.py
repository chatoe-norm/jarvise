"""Protection-lane passes. Injected readers, fake clocks, no socket."""

from __future__ import annotations

import sqlite3
import threading
from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import READ_FP, TRADE_FP, connect
from tests.quick_live.test_feed import _stamp
from tests.quick_live.test_ledger import VENUE, WALL, ExchangeBook, _account, _admit

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.guard import (
    LaneWork,
    _alert_actions,
    _collect_symbols,
    _ledger_position_gen,
    _load,
    _pin_get_only,
    _query_attempts,
    _query_expired,
    _record,
    _sla_check,
    run_feed_lane,
    run_guard_pass,
    write_heartbeat,
)
from jarvise_assist.quick_live.guard_core import (
    ALERT_ONLY,
    REPLACE_STOP,
    SETTLE,
    GuardAction,
    GuardSnapshot,
    WorkingView,
    decide,
)
from jarvise_assist.quick_live.identity import ExecIdentity
from jarvise_assist.quick_live.repo import set_inert_override, stamp_intent
from jarvise_assist.quick_live.sla import load_sla_inputs, sla_bounds
from jarvise_assist.quick_live.transport import QuickReadError

pytestmark = pytest.mark.usefixtures("_no_socket")

_BANNED = (
    "deliver_signed",
    "market_order",
    "place_algo_stop",
    "cancel_order",
    "cancel_algo",
)


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


class _Clock:
    def __init__(self, start: int) -> None:
        self.ms = start
        self._lock = threading.Lock()

    def __call__(self) -> int:
        with self._lock:
            return self.ms

    def advance(self, delta: int) -> None:
        with self._lock:
            self.ms += delta


class _Reader:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.thread_name = ""
        self.advance = 0
        self.clock: _Clock | None = None
        self.query: dict[str, str] = {"status": "NEW", "executedQty": "0"}
        self.positions: list[FuturesPosition] = []

    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[FuturesPosition]:
        del symbol, timeout_s
        self.calls.append("position_risk")
        self.thread_name = threading.current_thread().name
        if self.clock is not None and self.advance:
            self.clock.advance(self.advance)
        return list(self.positions)

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, object]]:
        del symbol, timeout_s
        self.calls.append("open_orders")
        return []

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, object]]:
        del symbol, timeout_s
        self.calls.append("open_algo_orders")
        return []

    def user_trades(
        self,
        *,
        symbol: str,
        from_id: int | None = None,
        limit: int | None = None,
        timeout_s: int = 3,
    ) -> list[dict[str, object]]:
        del symbol, from_id, limit, timeout_s
        self.calls.append("user_trades")
        return []

    def query_order(
        self,
        *,
        symbol: str,
        orig_client_order_id: str | None = None,
        order_id: str | int | None = None,
        timeout_s: int = 3,
    ) -> dict[str, str]:
        del symbol, orig_client_order_id, order_id, timeout_s
        self.calls.append("query_order")
        return dict(self.query)

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, str]:
        del symbol, client_algo_id, algo_id, timeout_s
        self.calls.append("query_algo_order")
        return dict(self.query)

    def last_price(self, symbol: str, *, timeout_s: int = 3) -> Decimal | None:
        del symbol, timeout_s
        self.calls.append("last_price")
        return Decimal("100")

    def close(self) -> None:
        self.calls.append("close")


def _armed(tmp_path: Path, name: str):
    conn, fp = _account(tmp_path, name)
    assert _admit(conn, ExchangeBook(), fp).ok
    _stamp(conn, fp)
    return conn, fp


def _factory(reader: _Reader):
    def build(venue: str, conn: object, account_fp: str) -> tuple[_Reader, None]:
        del venue, conn, account_fp
        return reader, None

    return build


def _events(conn, kind: str) -> list[str]:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind=? ORDER BY id",
        (kind,),
    ).fetchall()
    return ["" if row["detail_json"] is None else str(row["detail_json"]) for row in rows]


def test_empty_database_writes_a_heartbeat_and_builds_no_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JARVISE_QUICK_EXECUTE", raising=False)
    monkeypatch.delenv("JARVISE_ASSIST_EXECUTE", raising=False)
    conn = connect(tmp_path, "empty.db")
    built: list[int] = []
    try:

        def build(venue: str, db: object, account_fp: str) -> tuple[None, str]:
            del venue, db, account_fp
            built.append(1)
            return None, "reader_unavailable"

        run_guard_pass(conn, now_ms=WALL, factory=build)
        assert built == []
        row = conn.execute("SELECT * FROM assist_quick_heartbeat WHERE worker='guard'").fetchone()
        assert row["guard_mode"] == "alert"
        assert row["quick_mode"] == "off"
        assert int(row["last_ok_ms"]) == WALL
    finally:
        conn.close()


def test_armed_read_runs_on_the_pool_and_closes(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "pool.db")
    reader = _Reader()
    try:
        run_guard_pass(conn, now_ms=WALL, factory=_factory(reader))
        assert reader.calls[0] == "position_risk"
        assert "close" in reader.calls
        assert reader.thread_name.startswith("quick-guard")
    finally:
        conn.close()


def test_slow_read_does_not_start_the_next_read(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "slow.db")
    clock = _Clock(WALL)
    reader = _Reader()
    reader.clock = clock
    # The symbol budget is 4s. A positive remainder under one second still
    # starts a read; only a spent budget stops the next one.
    reader.advance = 4000
    try:
        run_guard_pass(conn, now_ms=WALL, factory=_factory(reader), clock=clock)
        assert reader.calls == ["position_risk", "close"]
        assert any("read_failed" in detail for detail in _events(conn, "guard_would_act"))
    finally:
        conn.close()


def test_query_reports_terminal_and_does_not_change_the_attempt(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "query.db")
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, planned_used, created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, 'BTCUSDT', 'entry', 0, 0, 'jv-entry-1',
                  'ACCEPTED_NOT_TERMINAL', 0, ?, ?)
        """,
        ("attempt-q", "intent-1", VENUE, fp, WALL - 61_000, WALL - 61_000),
    )
    conn.commit()
    reader = _Reader()
    reader.query = {
        "symbol": "BTCUSDT",
        "clientOrderId": "jv-entry-1",
        "orderId": 1,
        "status": "FILLED",
        "executedQty": "0.01",
    }
    sent: list[str] = []
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            factory=_factory(reader),
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        assert "query_order" in reader.calls
        row = conn.execute(
            "SELECT state, terminal_outcome, updated_at_ms FROM assist_quick_attempt WHERE attempt_id='attempt-q'"
        ).fetchone()
        assert row["state"] == "ACCEPTED_NOT_TERMINAL"
        assert row["terminal_outcome"] is None
        assert int(row["updated_at_ms"]) == WALL - 61_000
        assert any(
            "would mark TERMINAL (FILLED, 0.01)" in detail for detail in _events(conn, "guard_would_act")
        )
        assert not any("ยังไม่ทราบ" in text for text in sent)
    finally:
        conn.close()


def test_paper_venue_does_not_build_a_reader(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "paper.db", venue="paper")
    assert _admit(conn, ExchangeBook(), fp, venue="paper").ok
    stamped = stamp_intent(
        conn,
        ExecIdentity(
            venue="paper",
            account_fp=fp,
            trade_key_fp=TRADE_FP,
            read_key_fp=READ_FP,
            trade_key_id="trade-a",
            read_key_id="read-a",
            credential_era=0,
            origin="quick",
            cfg_version=3,
            position_gen=0,
            audit_degraded=0,
            symbol="BTCUSDT",
            intent_id="intent-1",
        ),
        WALL,
    )
    assert stamped.ok, stamped.reason
    built: list[int] = []
    try:

        def build(venue: str, db: object, account_fp: str) -> tuple[None, str]:
            del venue, db, account_fp
            built.append(1)
            return None, "reader_unavailable"

        run_guard_pass(conn, now_ms=WALL, factory=build)
        assert built == []
        assert any("paper_no_exchange" in detail for detail in _events(conn, "guard_would_act"))
    finally:
        conn.close()


def test_missing_key_mismatch_and_pem_do_not_open_a_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[int] = []

    def refuse_open(*_args: object, **_kwargs: object) -> None:
        opened.append(1)
        raise AssertionError("client")

    monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", refuse_open)
    monkeypatch.delenv("BINANCE_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_API_SECRET", raising=False)
    monkeypatch.delenv("BINANCE_API_PRIVATE_KEY_PATH", raising=False)

    conn, _fp = _armed(tmp_path, "missing.db")
    sent: list[str] = []
    try:
        run_guard_pass(conn, now_ms=WALL, alerter=Alerter(lambda text: sent.append(text) or 1))
        assert opened == []
        assert any("อ่านกระดานไม่ได้" in text for text in sent)
        row = conn.execute("SELECT last_ok_ms FROM assist_quick_heartbeat WHERE worker='guard'").fetchone()
        assert int(row["last_ok_ms"]) == 0
    finally:
        conn.close()

    monkeypatch.setenv("BINANCE_API_KEY", "test-key")
    monkeypatch.setenv("BINANCE_API_SECRET", "test-secret")
    mismatch, _fp = _armed(tmp_path, "mismatch.db")
    sent.clear()
    try:
        run_guard_pass(mismatch, now_ms=WALL, alerter=Alerter(lambda text: sent.append(text) or 1))
        assert opened == []
        assert any("กุญแจอ่านไม่ตรง" in text for text in sent)
    finally:
        mismatch.close()

    monkeypatch.delenv("BINANCE_API_SECRET", raising=False)
    monkeypatch.setenv("BINANCE_API_PRIVATE_KEY_PATH", str(tmp_path / "missing.pem"))
    pem, _fp = _armed(tmp_path, "pem.db")
    sent.clear()
    try:
        run_guard_pass(pem, now_ms=WALL, alerter=Alerter(lambda text: sent.append(text) or 1))
        assert opened == []
        assert any("อ่านกระดานไม่ได้" in text for text in sent)
    finally:
        pem.close()


def test_sla_breach_records_an_event(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "sla.db")
    clock = _Clock(WALL)
    reader = _Reader()
    reader.clock = clock
    reader.advance = 50_000
    try:
        run_guard_pass(conn, now_ms=WALL, factory=_factory(reader), clock=clock)
        assert _events(conn, "sla_breach")
    finally:
        conn.close()


def test_bad_setting_alerts_and_returns(tmp_path: Path) -> None:
    conn = connect(tmp_path, "bad-setting.db")
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_guard_interval_s', 'nope', 'test', ?)
        """,
        (WALL,),
    )
    conn.commit()
    sent: list[str] = []
    try:
        run_guard_pass(conn, now_ms=WALL, alerter=Alerter(lambda text: sent.append(text) or 1))
        assert any("อ่านค่าตั้งไม่ได้" in text for text in sent)
        row = conn.execute("SELECT last_ok_ms FROM assist_quick_heartbeat WHERE worker='guard'").fetchone()
        assert int(row["last_ok_ms"]) == 0
    finally:
        conn.close()


def test_unarmed_alert_uses_the_feed_cache_and_the_switch(tmp_path: Path) -> None:
    from tests.quick_live.test_feed import _ReadOnlyBook

    conn, fp = _armed(tmp_path, "unarmed.db")
    conn.execute(
        """
        INSERT INTO assist_quick_identity (
            intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
            credential_era, origin, cfg_version, position_gen, audit_degraded, symbol, stamped_at_ms
        ) VALUES ('intent-eth', ?, ?, ?, ?, 't', 'r', 0, 'quick', 3, 0, 0, 'ETHUSDT', ?)
        """,
        (VENUE, fp, TRADE_FP, READ_FP, WALL),
    )
    conn.commit()

    class _Book(_ReadOnlyBook):
        def __init__(self) -> None:
            super().__init__()
            self._positions_loaded = False
            self._positions: list[FuturesPosition] = []

        def position_risk(self, *, symbol: str | None = None) -> list[object]:
            rows = super().position_risk(symbol=symbol)
            if symbol is None:
                self._positions_loaded = True
                self._positions = [
                    FuturesPosition("ETHUSDT", "BOTH", Decimal("1"), Decimal("1"), Decimal("1"))
                ]
            return rows

    assert set_inert_override(conn, "quick_equity_sample_interval_s", 0, WALL).ok
    book = _Book()
    book.server_ms = WALL
    sent: list[str] = []

    def build(venue: str, db: object, account_fp: str) -> tuple[_Book, None]:
        del venue, db, account_fp
        return book, None

    try:
        run_feed_lane(conn, now_ms=WALL, factory=build, alerter=Alerter(lambda text: sent.append(text) or 1))
        assert any("ไม่มีแถวที่เฝ้า" in text for text in sent)
        assert set_inert_override(conn, "quick_unarmed_alert_on", "off", WALL).ok
        sent.clear()
        run_feed_lane(
            conn, now_ms=WALL + 1, factory=build, alerter=Alerter(lambda text: sent.append(text) or 1)
        )
        assert sent == []
    finally:
        conn.close()


def test_new_modules_do_not_name_a_write_and_reject_a_post() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live"
    for name in ("guard.py", "guard_core.py", "monitor.py", "alerts.py", "sla.py"):
        text = (root / name).read_text(encoding="utf-8")
        for banned in _BANNED:
            assert banned not in text, (name, banned)

    class _Transport:
        def _request(
            self,
            method: str,
            path: str,
            *,
            query: bytes | None,
            timeout_s: int,
            headers: dict[str, str] | None,
            total_ms: int | None = None,
        ) -> str:
            del path, query, timeout_s, headers, total_ms
            return method

    class _Holder:
        def __init__(self) -> None:
            self._transport = _Transport()

    holder = _Holder()
    _pin_get_only(holder)
    assert holder._transport._request("GET", "/fapi/v1/ping", query=None, timeout_s=1, headers=None) == "GET"
    with pytest.raises(QuickReadError, match="GET only"):
        holder._transport._request("POST", "/fapi/v1/order", query=None, timeout_s=1, headers=None)
    with pytest.raises(QuickReadError, match="GET only"):
        holder._transport._request("DELETE", "/fapi/v1/order", query=None, timeout_s=1, headers=None)


def test_expired_entry_query_on_an_open_position_alerts_unprotected(tmp_path: Path) -> None:
    conn = connect(tmp_path, "expired-open.db")
    settings = _load(conn)
    reader = _Reader()
    reader.query = {
        "symbol": "BTCUSDT",
        "clientOrderId": "entry-1",
        "orderId": 1,
        "status": "EXPIRED",
        "executedQty": "0.5",
    }
    working = _query_expired(
        reader,
        "BTCUSDT",
        [WorkingView("entry-1", True)],
        settings,
        _Clock(WALL),
        WALL,
        10_000,
    )
    actions = decide(
        GuardSnapshot(
            symbol="BTCUSDT",
            phase="OPEN",
            side="long",
            bot_qty=Decimal("1"),
            exchange_qty=Decimal("1"),
            mark=Decimal("100"),
            generation=2,
            armed=True,
            exchange_known=True,
            checkpoint_complete=True,
            stops=(),
            working=tuple(working),
        ),
        settings.core,
    )
    sent: list[str] = []
    try:
        assert "query_order" in reader.calls
        assert any(item.kind == SETTLE and "EXPIRED, 0.5" in item.reason for item in actions)
        assert any(item.kind == REPLACE_STOP for item in actions)
        alerter = Alerter(lambda text: sent.append(text) or 1)
        _alert_actions(alerter, conn, actions, WALL)
        alerter.flush(conn, WALL)
        assert any("ไม่มี stop ครอบ" in text for text in sent)
        assert any("ออเดอร์หมดอายุ" in text for text in sent)
    finally:
        conn.close()


def test_incomplete_checkpoint_without_a_stop_still_alerts(tmp_path: Path) -> None:
    conn = connect(tmp_path, "incomplete.db")
    actions = decide(
        GuardSnapshot(
            symbol="BTCUSDT",
            phase="OPEN",
            side="long",
            bot_qty=Decimal("1"),
            exchange_qty=Decimal("1"),
            checkpoint_complete=False,
            stops=(),
        ),
        _load(conn).core,
    )
    sent: list[str] = []
    alerter = Alerter(lambda text: sent.append(text) or 1)
    try:
        assert [item.kind for item in actions] == [ALERT_ONLY, ALERT_ONLY]
        assert [item.reason for item in actions] == ["incomplete_checkpoint", "unprotected"]
        _alert_actions(alerter, conn, actions, WALL)
        alerter.flush(conn, WALL)
        assert any("ไม่มี stop ครอบ" in text for text in sent)
    finally:
        conn.close()


def test_guard_events_repeat_on_a_new_signature_or_the_window(tmp_path: Path) -> None:
    conn = connect(tmp_path, "events.db")
    same = GuardAction(REPLACE_STOP, "BTCUSDT", "would re-place after 8s", "intent-1", 2)
    changed = GuardAction(ALERT_ONLY, "BTCUSDT", "unprotected", "intent-1", 2)
    try:
        _record(conn, "live", (same,), WALL, 10)
        _record(conn, "live", (same,), WALL + 1_000, 11)
        assert len(_events(conn, "guard_would_act")) == 1
        _record(conn, "live", (changed,), WALL + 2_000, 12)
        assert len(_events(conn, "guard_would_act")) == 2
        _record(conn, "live", (changed,), WALL + 2_000 + 5 * 60_000, 13)
        assert len(_events(conn, "guard_would_act")) == 3
    finally:
        conn.close()
    again = connect(tmp_path, "events.db")
    try:
        _record(again, "live", (changed,), WALL + 2_000 + 5 * 60_000 + 1_000, 14)
        assert len(_events(again, "guard_would_act")) == 3
    finally:
        again.close()


def test_paper_event_is_once_and_sends_no_telegram(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "paper-once.db", venue="paper")
    assert _admit(conn, ExchangeBook(), fp, venue="paper").ok
    stamped = stamp_intent(
        conn,
        ExecIdentity(
            venue="paper",
            account_fp=fp,
            trade_key_fp=TRADE_FP,
            read_key_fp=READ_FP,
            trade_key_id="trade-a",
            read_key_id="read-a",
            credential_era=0,
            origin="quick",
            cfg_version=3,
            position_gen=0,
            audit_degraded=0,
            symbol="BTCUSDT",
            intent_id="intent-1",
        ),
        WALL,
    )
    assert stamped.ok, stamped.reason
    sent: list[str] = []
    clock = _Clock(WALL)
    clock.advance(100_000)
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            clock=clock,
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        run_guard_pass(
            conn,
            now_ms=WALL + 10 * 60_000,
            clock=clock,
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        assert sent == []
        assert len(_events(conn, "guard_would_act")) == 1
        assert _events(conn, "sla_breach") == []
    finally:
        conn.close()


def test_sla_uses_gap_plus_pass_and_ignores_a_fast_pass(tmp_path: Path) -> None:
    conn = connect(tmp_path, "gap.db")
    alerter = Alerter(lambda _text: 1)
    try:
        _sla_check(conn, load_sla_inputs(), 4, 0, WALL, alerter)
        assert _events(conn, "sla_breach") == []
        _sla_check(conn, load_sla_inputs(), 4, 100_000, WALL, alerter)
        _sla_check(conn, load_sla_inputs(), 4, 200_000, WALL + 1_000, alerter)
        assert len(_events(conn, "sla_breach")) == 1
    finally:
        conn.close()


def test_four_symbols_share_one_wave(tmp_path: Path) -> None:
    path = tmp_path / "wave.db"
    conn = connect(tmp_path, "wave.db")
    loaded = _load(conn)
    sla = load_sla_inputs()
    assert loaded.wave_size == sla.parallel
    assert sla_bounds(sla, 4).waves == 1
    lock = threading.Lock()
    state = {"n": 0, "max": 0}
    barrier = threading.Barrier(4)

    class _Wave(_Reader):
        def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[FuturesPosition]:
            del symbol, timeout_s
            with lock:
                state["n"] += 1
                state["max"] = max(state["max"], state["n"])
            barrier.wait(timeout=2)
            with lock:
                state["n"] -= 1
            return []

    def build(venue: str, db: object, account_fp: str) -> tuple[_Wave, None]:
        del venue, db, account_fp
        return _Wave(), None

    work = LaneWork()
    try:
        _collect_symbols(
            str(path),
            "demo",
            "fp",
            ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"),
            loaded,
            None,
            build,
            WALL,
            work,
            None,
            conn,
        )
        assert state["max"] == 4
        assert work._executor is not None
        assert work._executor._max_workers == sla.parallel
    finally:
        conn.close()
        work.shutdown()


def test_a_slow_sender_stays_inside_the_flush_budget(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "slow-send.db")
    clock = _Clock(WALL)
    names: list[str] = []

    def send(text: str, timeout_s: float = 3) -> int:
        del text
        names.append(threading.current_thread().name)
        clock.advance(int(timeout_s * 1000))
        return 1

    alerter = Alerter(send)
    try:
        for index in range(12):
            alerter.try_send(
                conn,
                kind="unprotected",
                symbol=f"S{index}USDT",
                intent="-",
                generation=index,
                now_ms=WALL,
                defer=True,
            )
        run_guard_pass(conn, now_ms=WALL, factory=_factory(_Reader()), clock=clock, alerter=alerter)
        row = conn.execute("SELECT updated_at_ms FROM assist_quick_heartbeat WHERE worker='guard'").fetchone()
        assert int(row["updated_at_ms"]) - WALL == 5 * 3_000
        assert len(names) == 5
        assert all(not name.startswith("quick-guard") for name in names)
    finally:
        conn.close()


def test_unarmed_alert_uses_the_ledger_generation(tmp_path: Path) -> None:
    from tests.quick_live.test_feed import _ReadOnlyBook

    conn, fp = _armed(tmp_path, "gen.db")
    conn.executemany(
        """
        INSERT INTO assist_quick_identity (
            intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
            credential_era, origin, cfg_version, position_gen, audit_degraded, symbol, stamped_at_ms
        ) VALUES (?, ?, ?, ?, ?, 't', 'r', 0, 'quick', 3, ?, 0, 'ETHUSDT', ?)
        """,
        (
            ("intent-eth-a", VENUE, fp, TRADE_FP, READ_FP, 4, WALL),
            ("intent-eth-b", VENUE, fp, TRADE_FP, READ_FP, 9, WALL),
        ),
    )
    conn.commit()

    class _Book(_ReadOnlyBook):
        def __init__(self) -> None:
            super().__init__()
            self._positions_loaded = False
            self._positions: list[FuturesPosition] = []

        def position_risk(self, *, symbol: str | None = None) -> list[object]:
            rows = super().position_risk(symbol=symbol)
            if symbol is None:
                self._positions_loaded = True
                self._positions = [
                    FuturesPosition("ETHUSDT", "BOTH", Decimal("1"), Decimal("1"), Decimal("1"))
                ]
            return rows

    assert set_inert_override(conn, "quick_equity_sample_interval_s", 0, WALL).ok
    book = _Book()
    book.server_ms = WALL
    sent: list[str] = []

    def build(venue: str, db: object, account_fp: str) -> tuple[_Book, None]:
        del venue, db, account_fp
        return book, None

    try:
        assert _ledger_position_gen(conn, VENUE, fp, "ETHUSDT") == 9
        assert _ledger_position_gen(conn, VENUE, fp, "DOGEUSDT") is None
        run_feed_lane(conn, now_ms=WALL, factory=build, alerter=Alerter(lambda text: sent.append(text) or 1))
        assert any("ไม่มีแถวที่เฝ้า" in text for text in sent)
        row = conn.execute(
            "SELECT alert_key FROM assist_quick_alert_state WHERE alert_key LIKE 'unarmed:%'"
        ).fetchone()
        assert row["alert_key"] == "unarmed:ETHUSDT:-:9"
        sent.clear()
        run_feed_lane(
            conn,
            now_ms=WALL + 10 * 60_000,
            factory=build,
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        assert sent == []
        conn.execute("UPDATE assist_quick_identity SET position_gen=11 WHERE intent_id='intent-eth-b'")
        conn.commit()
        run_feed_lane(
            conn,
            now_ms=WALL + 20 * 60_000,
            factory=build,
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        assert any("ไม่มีแถวที่เฝ้า" in text for text in sent)
        fresh = conn.execute(
            "SELECT alert_key FROM assist_quick_alert_state WHERE alert_key='unarmed:ETHUSDT:-:11'"
        ).fetchone()
        assert fresh is not None
    finally:
        conn.close()


def test_unarmed_alert_is_skipped_when_the_generation_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.quick_live.test_feed import _ReadOnlyBook

    from jarvise_assist.quick_live import guard as guard_mod

    conn, fp = _armed(tmp_path, "nogen.db")
    conn.execute(
        """
        INSERT INTO assist_quick_identity (
            intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
            credential_era, origin, cfg_version, position_gen, audit_degraded, symbol, stamped_at_ms
        ) VALUES ('intent-eth', ?, ?, ?, ?, 't', 'r', 0, 'quick', 3, 3, 0, 'ETHUSDT', ?)
        """,
        (VENUE, fp, TRADE_FP, READ_FP, WALL),
    )
    conn.commit()

    class _Book(_ReadOnlyBook):
        def __init__(self) -> None:
            super().__init__()
            self._positions_loaded = True
            self._positions = [FuturesPosition("ETHUSDT", "BOTH", Decimal("1"), Decimal("1"), Decimal("1"))]

        def position_risk(self, *, symbol: str | None = None) -> list[object]:
            del symbol
            return []

    monkeypatch.setattr(guard_mod, "_ledger_position_gen", lambda *_args, **_kwargs: None)
    sent: list[str] = []
    try:
        run_feed_lane(
            conn,
            now_ms=WALL,
            factory=lambda venue, db, account_fp: (_Book(), None),
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        assert sent == []
    finally:
        conn.close()


def _seed_ok(conn: sqlite3.Connection, now_ms: int = WALL) -> None:
    write_heartbeat(conn, worker="guard", now_ms=now_ms, quick_mode="off", guard_mode="alert", ok=True)


def _last_ok(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT last_ok_ms FROM assist_quick_heartbeat WHERE worker='guard'").fetchone()
    assert row is not None
    return int(row["last_ok_ms"])


def _short_wave(conn: sqlite3.Connection) -> None:
    assert set_inert_override(conn, "quick_guard_read_timeout_s", 1, WALL).ok
    assert set_inert_override(conn, "quick_guard_symbol_budget_s", 1, WALL).ok
    assert set_inert_override(conn, "quick_trades_max_pages", 1, WALL).ok
    assert set_inert_override(conn, "quick_id_resolve_budget_s", 0, WALL).ok


def _position(amount: str) -> FuturesPosition:
    return FuturesPosition("BTCUSDT", "BOTH", Decimal(amount), Decimal("100"), Decimal("100"))


def _stop_row(*, owner: bool, qty: str = "1", working: str = "MARK_PRICE") -> dict[str, object]:
    return {
        "symbol": "BTCUSDT",
        "algoId": 10,
        "algoStatus": "NEW",
        "clientAlgoId": "owner-1" if owner else "jv-stop-1",
        "orderType": "STOP_MARKET",
        "side": "SELL",
        "reduceOnly": True,
        "closePosition": False,
        "quantity": qty,
        "triggerPrice": "90",
        "workingType": working,
    }


class _OpenReader(_Reader):
    def __init__(self) -> None:
        super().__init__()
        self.algos: list[dict[str, object]] = []
        self.trades: list[dict[str, object]] = []
        self.boom = False
        self.release: threading.Event | None = None

    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[FuturesPosition]:
        del symbol, timeout_s
        self.calls.append("position_risk")
        if self.boom:
            raise RuntimeError("boom")
        if self.release is not None:
            self.release.wait(20)
        return list(self.positions)

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, object]]:
        del symbol, timeout_s
        self.calls.append("open_algo_orders")
        return list(self.algos)

    def user_trades(
        self,
        *,
        symbol: str,
        from_id: int | None = None,
        limit: int | None = None,
        timeout_s: int = 3,
    ) -> list[dict[str, object]]:
        del symbol, from_id, limit, timeout_s
        self.calls.append("user_trades")
        if self.clock is not None and self.advance:
            self.clock.advance(self.advance)
        return list(self.trades)


class _LedgerQty:
    def __init__(
        self,
        qty: Decimal,
        *,
        unresolved: frozenset[str] = frozenset(),
        contradicted: frozenset[str] = frozenset(),
    ) -> None:
        self.intents: tuple[object, ...] = ()
        self.unresolved_symbols = unresolved
        self.contradicted_symbols = contradicted
        self._qty = qty

    def open_qty(self, symbol: str) -> Decimal:
        del symbol
        return self._qty


def _patch_qty(
    monkeypatch: pytest.MonkeyPatch,
    qty: Decimal,
    *,
    unresolved: frozenset[str] = frozenset(),
    contradicted: frozenset[str] = frozenset(),
) -> None:
    from jarvise_assist.quick_live import guard as guard_mod

    monkeypatch.setattr(
        guard_mod,
        "project",
        lambda *_args, **_kwargs: _LedgerQty(qty, unresolved=unresolved, contradicted=contradicted),
    )


def test_a_hung_reader_fails_the_pass_and_does_not_advance_last_ok(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "hung.db")
    _short_wave(conn)
    _seed_ok(conn)
    release = threading.Event()
    reader = _OpenReader()
    reader.release = release
    try:
        run_guard_pass(
            conn,
            now_ms=WALL + 60_000,
            factory=_factory(reader),
            alerter=Alerter(lambda _text: 1),
        )
        assert _last_ok(conn) == WALL
        assert any("read_failed" in detail for detail in _events(conn, "guard_would_act"))
    finally:
        release.set()
        conn.close()


def test_an_outstanding_cap_skip_fails_the_pass(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "cap.db")
    _seed_ok(conn)
    release = threading.Event()
    finished = threading.Event()
    pending = {"n": 4}
    lock = threading.Lock()

    def hang() -> None:
        release.wait()
        with lock:
            pending["n"] -= 1
            if pending["n"] == 0:
                finished.set()

    work = LaneWork()
    try:
        for _slot in range(4):
            assert work.submit(4, hang) is not None
        run_guard_pass(
            conn,
            now_ms=WALL + 60_000,
            factory=_factory(_Reader()),
            lane_work=work,
            alerter=Alerter(lambda _text: 1),
        )
        assert _last_ok(conn) == WALL
        assert any("read_failed" in detail for detail in _events(conn, "guard_would_act"))
    finally:
        release.set()
        assert finished.wait(2)
        conn.close()
        work.shutdown()


def test_a_symbol_job_exception_is_read_failed_immediately(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "boom.db")
    _seed_ok(conn)
    reader = _OpenReader()
    reader.boom = True
    try:
        run_guard_pass(
            conn,
            now_ms=WALL + 60_000,
            factory=_factory(reader),
            alerter=Alerter(lambda _text: 1),
        )
        assert _last_ok(conn) == WALL
        assert any("read_failed" in detail for detail in _events(conn, "guard_would_act"))
    finally:
        conn.close()


def test_a_short_trade_page_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _fp = _armed(tmp_path, "trades.db")
    _patch_qty(monkeypatch, Decimal("1"))
    reader = _OpenReader()
    reader.positions = [_position("1")]
    reader.algos = [_stop_row(owner=False)]
    reader.trades = [{"id": 7, "qty": "0.01"}]
    sent: list[str] = []
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            factory=_factory(reader),
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        details = _events(conn, "guard_would_act")
        assert any("incomplete_checkpoint" in detail for detail in details)
        assert all('"reason": "covered"' not in detail for detail in details)
        assert all("ไม่มี stop ครอบ" not in text for text in sent)
        assert sent == []
    finally:
        conn.close()


def test_pending_and_conflict_flags_are_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = (
        ("pending-flag.db", frozenset({"BTCUSDT"}), frozenset()),
        ("conflict-flag.db", frozenset(), frozenset({"BTCUSDT"})),
    )
    for name, unresolved, contradicted in cases:
        conn, _fp = _armed(tmp_path, name)
        _patch_qty(monkeypatch, Decimal("1"), unresolved=unresolved, contradicted=contradicted)
        reader = _OpenReader()
        reader.positions = [_position("1")]
        reader.algos = [_stop_row(owner=False)]
        try:
            run_guard_pass(conn, now_ms=WALL, factory=_factory(reader), alerter=Alerter(lambda _text: 1))
            details = _events(conn, "guard_would_act")
            assert any("incomplete_checkpoint" in detail for detail in details)
            assert all('"reason": "covered"' not in detail for detail in details)
        finally:
            conn.close()


def test_exchange_qty_above_bot_qty_alerts_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _fp = _armed(tmp_path, "qty-gap.db")
    _patch_qty(monkeypatch, Decimal("1"))
    reader = _OpenReader()
    reader.positions = [_position("2")]
    reader.algos = [_stop_row(owner=False, qty="1")]
    sent: list[str] = []
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            factory=_factory(reader),
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        details = _events(conn, "guard_would_act")
        assert any("incomplete_checkpoint" in detail for detail in details)
        assert any('"reason":"unprotected"' in detail for detail in details)
        assert all('"reason":"covered"' not in detail for detail in details)
        assert any("ไม่มี stop ครอบ" in text for text in sent)
    finally:
        conn.close()


def test_reduce_only_stop_without_bot_qty_is_not_coverage(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "no-bot.db")
    reader = _OpenReader()
    reader.positions = [_position("1")]
    reader.algos = [_stop_row(owner=False, qty="1")]
    sent: list[str] = []
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            factory=_factory(reader),
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        details = _events(conn, "guard_would_act")
        assert any("no_bot_qty" in detail for detail in details)
        assert all('"reason": "covered"' not in detail for detail in details)
        assert any("ไม่มีปริมาณของบอท" in text for text in sent)
    finally:
        conn.close()


def test_last_price_age_is_measured_at_the_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _fp = _armed(tmp_path, "last-age.db")
    _patch_qty(monkeypatch, Decimal("1"))
    clock = _Clock(WALL)
    reader = _OpenReader()
    reader.clock = clock
    reader.advance = 4_000
    reader.positions = [_position("1")]
    reader.algos = [_stop_row(owner=True, working="CONTRACT_PRICE")]
    try:
        run_guard_pass(
            conn, now_ms=WALL, factory=_factory(reader), clock=clock, alerter=Alerter(lambda _text: 1)
        )
        details = _events(conn, "guard_would_act")
        assert any("stale_last" in detail for detail in details)
        assert all('"reason": "covered"' not in detail for detail in details)
    finally:
        conn.close()


def test_covered_block_alerts_only_after_grace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_assist.quick_live.settings_inert import inert_int

    conn, _fp = _armed(tmp_path, "grace.db")
    _patch_qty(monkeypatch, Decimal("1"))
    reader = _OpenReader()
    reader.positions = [_position("1")]
    reader.algos = [_stop_row(owner=False)]
    reader.trades = [{"id": 7, "qty": "0.01"}]
    sent: list[str] = []
    streak: dict[str, int] = {}
    grace = inert_int("quick_guard_incomplete_grace_passes")
    alerter = Alerter(lambda text: sent.append(text) or 1)
    try:
        for _step in range(grace - 1):
            run_guard_pass(
                conn,
                now_ms=WALL,
                factory=_factory(reader),
                alerter=alerter,
                incomplete_streak=streak,
            )
        assert sent == []
        assert all("ไม่มี stop ครอบ" not in detail for detail in _events(conn, "guard_would_act"))
        run_guard_pass(
            conn,
            now_ms=WALL,
            factory=_factory(reader),
            alerter=alerter,
            incomplete_streak=streak,
        )
        assert any("อ่านเทรดไม่ครบ" in text for text in sent)
        assert all("ไม่มี stop ครอบ" not in text for text in sent)
    finally:
        conn.close()


def test_partly_naked_reduce_only_alerts_on_the_first_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = (
        ("naked-5-8.db", Decimal("5"), "8", "5"),
        ("naked-1-3.db", Decimal("1"), "3", "1"),
    )
    for name, bot_qty, exchange_qty, stop_qty in cases:
        conn, _fp = _armed(tmp_path, name)
        _patch_qty(monkeypatch, bot_qty)
        reader = _OpenReader()
        reader.positions = [_position(exchange_qty)]
        reader.algos = [_stop_row(owner=False, qty=stop_qty)]
        reader.trades = [{"id": 7, "qty": "0.01"}]
        sent: list[str] = []

        def _keep(text: str, *_extra: object, box: list[str] = sent) -> int:
            del _extra
            box.append(text)
            return 1

        try:
            run_guard_pass(
                conn,
                now_ms=WALL,
                factory=_factory(reader),
                alerter=Alerter(_keep),
            )
            details = _events(conn, "guard_would_act")
            assert any("incomplete_checkpoint" in detail for detail in details)
            assert any('"reason":"unprotected"' in detail for detail in details)
            assert any("ไม่มี stop ครอบ" in text for text in sent)
        finally:
            conn.close()


def test_reduce_only_stop_matching_exchange_qty_waits_for_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live.settings_inert import inert_int

    conn, _fp = _armed(tmp_path, "matched-stop.db")
    _patch_qty(monkeypatch, Decimal("5"))
    reader = _OpenReader()
    reader.positions = [_position("8")]
    reader.algos = [_stop_row(owner=False, qty="8")]
    reader.trades = [{"id": 7, "qty": "0.01"}]
    sent: list[str] = []
    streak: dict[str, int] = {}
    grace = inert_int("quick_guard_incomplete_grace_passes")
    alerter = Alerter(lambda text: sent.append(text) or 1)
    try:
        for _step in range(grace - 1):
            run_guard_pass(
                conn,
                now_ms=WALL,
                factory=_factory(reader),
                alerter=alerter,
                incomplete_streak=streak,
            )
        details = _events(conn, "guard_would_act")
        assert any("incomplete_checkpoint" in detail for detail in details)
        assert all('"reason":"unprotected"' not in detail for detail in details)
        assert sent == []
        run_guard_pass(
            conn,
            now_ms=WALL,
            factory=_factory(reader),
            alerter=alerter,
            incomplete_streak=streak,
        )
        assert any("อ่านเทรดไม่ครบ" in text for text in sent)
        assert all("ไม่มี stop ครอบ" not in text for text in sent)
    finally:
        conn.close()


def test_uncovered_incomplete_alerts_immediately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _fp = _armed(tmp_path, "naked-incomplete.db")
    _patch_qty(monkeypatch, Decimal("1"))
    reader = _OpenReader()
    reader.positions = [_position("1")]
    reader.trades = [{"id": 7, "qty": "0.01"}]
    sent: list[str] = []
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            factory=_factory(reader),
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        assert any("ไม่มี stop ครอบ" in text for text in sent)
    finally:
        conn.close()


def test_owner_close_position_without_bot_qty_alerts_and_does_not_resume(
    tmp_path: Path,
) -> None:
    from jarvise_assist.quick_live.settings_inert import inert_int

    conn, _fp = _armed(tmp_path, "close-position.db")
    algos = [
        {
            "symbol": "BTCUSDT",
            "algoId": 11,
            "algoStatus": "NEW",
            "clientAlgoId": "owner-close",
            "orderType": "STOP_MARKET",
            "side": "SELL",
            "reduceOnly": False,
            "closePosition": True,
            "triggerPrice": "90",
            "workingType": "MARK_PRICE",
        }
    ]

    def build(_venue: str, _conn: sqlite3.Connection, _account_fp: str) -> tuple[_OpenReader, None]:
        reader = _OpenReader()
        reader.positions = [_position("1")]
        reader.algos = algos
        return reader, None

    sent: list[str] = []
    streak: dict[str, int] = {}
    grace = inert_int("quick_guard_incomplete_grace_passes")
    alerter = Alerter(lambda text: sent.append(text) or 1)
    try:
        run_guard_pass(conn, now_ms=WALL, factory=build, alerter=alerter, incomplete_streak=streak)
        details = _events(conn, "guard_would_act")
        assert any("incomplete_checkpoint" in detail for detail in details)
        assert all('"reason": "covered"' not in detail for detail in details)
        assert all("ไม่มี stop ครอบ" not in text for text in sent)
        assert sent == []
        for _step in range(grace - 1):
            run_guard_pass(conn, now_ms=WALL, factory=build, alerter=alerter, incomplete_streak=streak)
        assert any("อ่านเทรดไม่ครบ" in text for text in sent)
        assert all("ไม่มี stop ครอบ" not in text for text in sent)
    finally:
        conn.close()


def test_hedged_position_rows_fail_the_pass(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "hedge.db")
    _seed_ok(conn)
    reader = _OpenReader()
    reader.positions = [
        FuturesPosition("BTCUSDT", "LONG", Decimal("1"), Decimal("100"), Decimal("100")),
        FuturesPosition("BTCUSDT", "SHORT", Decimal("-1"), Decimal("100"), Decimal("100")),
    ]
    try:
        run_guard_pass(conn, now_ms=WALL + 60_000, factory=_factory(reader), alerter=Alerter(lambda _text: 1))
        assert _last_ok(conn) == WALL
        assert any("read_failed" in detail for detail in _events(conn, "guard_would_act"))
    finally:
        conn.close()


def test_expired_query_uses_a_short_id_budget(tmp_path: Path) -> None:
    conn = connect(tmp_path, "expired-budget.db")
    settings = _load(conn)
    seen: list[int] = []

    class _Recording(_Reader):
        def query_order(
            self, *, symbol: str, orig_client_order_id: str, timeout_s: int = 3
        ) -> dict[str, str]:
            seen.append(timeout_s)
            return {
                "symbol": symbol,
                "clientOrderId": orig_client_order_id,
                "orderId": "1",
                "status": "EXPIRED",
                "executedQty": "0",
            }

    try:
        assert settings.read_timeout_s > 1
        updated = _query_expired(
            _Recording(),
            "BTCUSDT",
            [WorkingView("entry-1", True)],
            settings,
            _Clock(WALL),
            WALL,
            2_000,
        )
        assert seen == [2]
        assert updated[0].query_status == "EXPIRED"
        seen.clear()
        _query_expired(
            _Recording(),
            "BTCUSDT",
            [WorkingView("entry-1", True)],
            settings,
            _Clock(WALL + 1),
            WALL,
            settings.id_resolve_budget_s * 1000,
        )
        assert seen == [1]
        seen.clear()
        skipped = _query_expired(
            _Recording(),
            "BTCUSDT",
            [WorkingView("entry-1", True)],
            settings,
            _Clock(WALL + 1_000),
            WALL,
            1_000,
        )
        assert seen == []
        assert skipped[0].query_status is None
    finally:
        conn.close()


def test_attempt_query_is_capped_by_the_remaining_id_budget(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "attempt-budget.db")
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, planned_used, created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, 'BTCUSDT', 'entry', 0, 0, 'jv-entry-1',
                  'ACCEPTED_NOT_TERMINAL', 0, ?, ?)
        """,
        ("attempt-budget", "intent-1", VENUE, fp, WALL, WALL),
    )
    conn.commit()
    settings = _load(conn)
    seen: list[int] = []

    class _Recording(_Reader):
        def query_order(
            self, *, symbol: str, orig_client_order_id: str, timeout_s: int = 3
        ) -> dict[str, str]:
            del symbol, orig_client_order_id
            seen.append(timeout_s)
            return {"status": "NEW", "executedQty": "0"}

    try:
        _query_attempts(conn, _Recording(), VENUE, fp, "BTCUSDT", settings, _Clock(WALL + 1), WALL)
        assert seen == [1]
        assert seen[0] < settings.read_timeout_s
    finally:
        conn.close()


def test_settle_pending_naked_position_alerts_unprotected(tmp_path: Path) -> None:
    from tests.quick_live.test_guard_core import _settings, _snap

    conn = connect(tmp_path, "settle-naked.db")
    sent: list[str] = []
    alerter = Alerter(lambda text: sent.append(text) or 1)
    actions = decide(_snap(phase="SETTLE_PENDING", exchange_qty=Decimal("1"), stops=()), _settings())
    try:
        _alert_actions(alerter, conn, actions, WALL)
        alerter.flush(conn, WALL)
        assert any(item.reason == "re-query" for item in actions)
        assert any(item.kind == REPLACE_STOP for item in actions)
        assert any("ไม่มี stop ครอบ" in text for text in sent)
    finally:
        conn.close()
