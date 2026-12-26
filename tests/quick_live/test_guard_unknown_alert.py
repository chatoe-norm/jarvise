"""Unknown-alert guard path. Resting SL/TP must not look unknown."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect
from tests.quick_live.test_guard_pass import _armed, _factory, _OpenReader, _position, _stop_row
from tests.quick_live.test_ledger import VENUE, WALL
from tests.quick_live.test_paper_sim_protect import _admit_sim, _public_http
from tests.quick_live.test_protect_paper_integration import _no_signed_or_exchange, _wait_idle

from jarvise_assist.quick_live import monitor as monitor_mod
from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.guard import run_guard_pass
from jarvise_assist.quick_live.monitor import QuickMonitor, _build_protect
from jarvise_assist.quick_live.protect_pool import ProtectHooks
from jarvise_assist.quick_live.repo import set_intent_state

_UNKNOWN = "ยังไม่ทราบผลคำสั่ง"
_DRY_RUN = "🧪 DRY-RUN (ไม้จำลอง) · "
_PASSES_AFTER_AGE = 3
_REPEAT_MS = 5 * 60_000


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _unknown_texts(sent: list[str]) -> list[str]:
    return [text for text in sent if _UNKNOWN in text]


def _tp_row(*, client_id: str, qty: str = "1") -> dict[str, object]:
    return {
        "symbol": "BTCUSDT",
        "algoId": 11,
        "algoStatus": "NEW",
        "clientAlgoId": client_id,
        "orderType": "TAKE_PROFIT_MARKET",
        "side": "SELL",
        "reduceOnly": True,
        "closePosition": False,
        "quantity": qty,
        "triggerPrice": "110",
        "workingType": "MARK_PRICE",
    }


def _insert_attempt(
    conn: Any,
    fp: str,
    *,
    attempt_id: str,
    intent_id: str,
    venue: str,
    leg: str,
    client_order_id: str,
    state: str,
    created_at_ms: int,
    symbol: str = "BTCUSDT",
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, planned_used, created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 0, ?, ?)
        """,
        (
            attempt_id,
            intent_id,
            venue,
            fp,
            symbol,
            leg,
            client_order_id,
            state,
            created_at_ms,
            created_at_ms,
        ),
    )


def test_paper_resting_sl_tp_does_not_alert_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    _public_http(monkeypatch)
    _no_signed_or_exchange(monkeypatch)
    now = int(time.time() * 1000)
    db = tmp_path / "paper-unknown.db"
    conn = connect(tmp_path, db.name)
    preview_id = _admit_sim(conn, side="long", now=now)
    sent: list[str] = []
    alerter = Alerter(lambda text, **_kw: sent.append(text) or 1)

    def no_reader(*_a: Any) -> Any:
        pytest.fail("the exchange reader factory was used on the paper path")

    mon = QuickMonitor(
        db,
        mode="on",
        factory=no_reader,
        alerter=alerter,
        clock=lambda: now,
        wait=None,
        guard_pass=run_guard_pass,
        feed_pass=lambda *_a, **_k: None,
    )
    hooks = _build_protect(mon)
    assert isinstance(hooks, ProtectHooks)
    try:
        run_guard_pass(conn, now_ms=now, guard_mode="on", factory=no_reader, alerter=alerter, protect=hooks)
        _wait_idle(hooks)
        resting = conn.execute(
            """
            SELECT leg, state FROM assist_quick_attempt
            WHERE intent_id=? AND state='ACCEPTED_NOT_TERMINAL' AND planned_slot IS NULL
            ORDER BY leg
            """,
            (preview_id,),
        ).fetchall()
        assert resting, "paper SL/TP never reached ACCEPTED_NOT_TERMINAL"
        later = now + 61_000
        for step in range(_PASSES_AFTER_AGE):
            run_guard_pass(
                conn,
                now_ms=later + step * 5_000,
                guard_mode="on",
                factory=no_reader,
                alerter=alerter,
                protect=hooks,
            )
            _wait_idle(hooks)
        assert _unknown_texts(sent) == []
        unknown_held = conn.execute(
            "SELECT COUNT(*) FROM assist_quick_attempt WHERE intent_id=? AND state='UNKNOWN_HELD'",
            (preview_id,),
        ).fetchone()[0]
        assert int(unknown_held) == 0
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_exchange_resting_sl_tp_does_not_alert_unknown(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "exchange-unknown.db")
    created = WALL - 61_000
    _insert_attempt(
        conn,
        fp,
        attempt_id="attempt-sl",
        intent_id="intent-1",
        venue=VENUE,
        leg="sl",
        client_order_id="jv-stop-1",
        state="ACCEPTED_NOT_TERMINAL",
        created_at_ms=created,
    )
    _insert_attempt(
        conn,
        fp,
        attempt_id="attempt-tp",
        intent_id="intent-1",
        venue=VENUE,
        leg="tp1",
        client_order_id="jv-tp-1",
        state="ACCEPTED_NOT_TERMINAL",
        created_at_ms=created,
    )
    conn.commit()
    reader = _OpenReader()
    reader.positions = [_position("1")]
    reader.algos = [_stop_row(owner=False, qty="1"), _tp_row(client_id="jv-tp-1")]
    reader.query = {
        "symbol": "BTCUSDT",
        "clientAlgoId": "jv-stop-1",
        "algoId": 10,
        "algoStatus": "NEW",
        "executedQty": "0",
    }
    sent: list[str] = []
    alerter = Alerter(lambda text: sent.append(text) or 1)
    try:
        for step in range(_PASSES_AFTER_AGE):
            run_guard_pass(
                conn,
                now_ms=WALL + step * 5_000,
                factory=_factory(reader),
                alerter=alerter,
            )
        assert _unknown_texts(sent) == []
        states = {
            str(row["attempt_id"]): str(row["state"])
            for row in conn.execute(
                "SELECT attempt_id, state FROM assist_quick_attempt WHERE attempt_id IN ('attempt-sl', 'attempt-tp')"
            )
        }
        assert states == {"attempt-sl": "ACCEPTED_NOT_TERMINAL", "attempt-tp": "ACCEPTED_NOT_TERMINAL"}
    finally:
        conn.close()


def _open_intent(conn: Any, fp: str, *, venue: str, intent_id: str, now_ms: int) -> None:
    set_intent_state(
        conn,
        intent_id=intent_id,
        venue=venue,
        account_fp=fp,
        symbol="BTCUSDT",
        state="OPEN",
        position_flat=False,
        now_ms=now_ms,
    )


def _held_reader() -> _OpenReader:
    reader = _OpenReader()
    reader.positions = [_position("1")]
    reader.algos = [_stop_row(owner=False, qty="1")]
    reader.query = {
        "symbol": "BTCUSDT",
        "clientAlgoId": "jv-stop-1",
        "algoId": 10,
        "algoStatus": "NEW",
        "executedQty": "0",
    }
    return reader


def test_unknown_held_alerts_and_repeats(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "held-repeat.db")
    _open_intent(conn, fp, venue=VENUE, intent_id="intent-1", now_ms=WALL)
    _insert_attempt(
        conn,
        fp,
        attempt_id="attempt-held",
        intent_id="intent-1",
        venue=VENUE,
        leg="sl",
        client_order_id="jv-stop-1",
        state="UNKNOWN_HELD",
        created_at_ms=WALL - 61_000,
    )
    conn.commit()
    reader = _held_reader()
    sent: list[str] = []
    alerter = Alerter(lambda text: sent.append(text) or 1)
    try:
        run_guard_pass(conn, now_ms=WALL, factory=_factory(reader), alerter=alerter)
        first = _unknown_texts(sent)
        assert len(first) == 1
        run_guard_pass(conn, now_ms=WALL + 60_000, factory=_factory(reader), alerter=alerter)
        assert _unknown_texts(sent) == first
        run_guard_pass(conn, now_ms=WALL + _REPEAT_MS, factory=_factory(reader), alerter=alerter)
        assert len(_unknown_texts(sent)) == 2
    finally:
        conn.close()


def test_unknown_held_demo_alert_has_no_prefix(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "held-demo.db")
    _open_intent(conn, fp, venue=VENUE, intent_id="intent-1", now_ms=WALL)
    _insert_attempt(
        conn,
        fp,
        attempt_id="attempt-held",
        intent_id="intent-1",
        venue=VENUE,
        leg="sl",
        client_order_id="jv-stop-1",
        state="UNKNOWN_HELD",
        created_at_ms=WALL - 61_000,
    )
    conn.commit()
    sent: list[str] = []
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            factory=_factory(_held_reader()),
            alerter=Alerter(lambda text: sent.append(text) or 1),
        )
        held = _unknown_texts(sent)
        assert held
        assert all(not text.startswith(_DRY_RUN) for text in held)
        assert held[0] == "Quick BTCUSDT ยังไม่ทราบผลคำสั่ง"
    finally:
        conn.close()


def test_unknown_held_paper_alert_has_dry_run_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    _public_http(monkeypatch)
    _no_signed_or_exchange(monkeypatch)
    now = int(time.time() * 1000)
    db = tmp_path / "paper-held.db"
    conn = connect(tmp_path, db.name)
    preview_id = _admit_sim(conn, side="long", now=now)
    sent: list[str] = []
    alerter = Alerter(lambda text, **_kw: sent.append(text) or 1)

    def no_reader(*_a: Any) -> Any:
        pytest.fail("the exchange reader factory was used on the paper path")

    mon = QuickMonitor(
        db,
        mode="on",
        factory=no_reader,
        alerter=alerter,
        clock=lambda: now,
        wait=None,
        guard_pass=run_guard_pass,
        feed_pass=lambda *_a, **_k: None,
    )
    hooks = _build_protect(mon)
    assert isinstance(hooks, ProtectHooks)
    try:
        run_guard_pass(conn, now_ms=now, guard_mode="on", factory=no_reader, alerter=alerter, protect=hooks)
        _wait_idle(hooks)
        updated = conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='UNKNOWN_HELD', created_at_ms=?
            WHERE intent_id=? AND leg='sl' AND planned_slot IS NULL
            """,
            (now - 61_000, preview_id),
        )
        conn.commit()
        assert updated.rowcount == 1
        sent.clear()
        run_guard_pass(
            conn,
            now_ms=now + 1_000,
            guard_mode="on",
            factory=no_reader,
            alerter=alerter,
            protect=hooks,
        )
        _wait_idle(hooks)
        held = _unknown_texts(sent)
        assert held
        assert held[0].startswith(_DRY_RUN)
        assert held[0] == f"{_DRY_RUN}Quick BTCUSDT ยังไม่ทราบผลคำสั่ง"
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()
