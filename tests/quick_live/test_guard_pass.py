"""Protection-lane passes. Injected readers, fake clocks, no socket."""

from __future__ import annotations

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
    _query_expired,
    _record,
    _sla_check,
    run_feed_lane,
    run_guard_pass,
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

    def open_orders(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[dict[str, object]]:
        del symbol, timeout_s
        self.calls.append("open_orders")
        return []

    def open_algo_orders(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[dict[str, object]]:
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

    def query_order(self, *, symbol: str, orig_client_order_id: str, timeout_s: int = 3) -> dict[str, str]:
        del symbol, orig_client_order_id, timeout_s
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
    reader.advance = 3500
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
    reader.query = {"status": "FILLED", "executedQty": "0.01"}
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
        assert any("ยังไม่ทราบ" in text for text in sent)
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
    reader.query = {"status": "EXPIRED", "executedQty": "0.5"}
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
    conn.close()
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
        )
        assert state["max"] == 4
        assert work._executor is not None
        assert work._executor._max_workers == sla.parallel
    finally:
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
