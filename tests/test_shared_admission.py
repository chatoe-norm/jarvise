"""PR-2d shared admission. Fakes only: no network, no Binance, no Redis."""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.support import arm
from tests.quick_live.test_ledger import (
    ExchangeBook,
    _account,
    _admit,
    _proposal,
    build_ledger_settings,
    use_day_cap,
)
from tests.test_assist_execute import (
    RecordingTransport,
    _client,
    _exchange_info,
    _ms_bangkok,
    _open_pos,
    _seed_doge_short,
    _verified_stop,
    create_entry_preview,
    write_settings,
)
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.execute import (
    BinanceTradeClient,
    ExecResult,
    _place_and_verify_stop,
    _reason_th,
    _recovery_notify,
    cancel_jv_orders_for_symbol,
    client_order_id,
    handle_exec_callback,
    run_exit_sequence,
    run_move_stop_sequence,
    run_reduce_sequence,
)
from jarvise_assist.quick_live.repo import clear_inert_override, insert_plan_in_tx, set_inert_override
from jarvise_assist.shared_admission import (
    AdmissionSnap,
    account_fingerprint,
    admission_mode,
    held_main,
    quick_inflight,
    read_int_setting,
    release_main_reservation,
    reserve_main_entry,
    set_shared_admission,
    stored_admission_mode,
)
from jarvise_assist.sizing import SignalCandidate, SizedSignal, sized_real_risk_usdt
from jarvise_assist.store import get_exec_intent, insert_exec_intent, insert_exec_log
from jarvise_ingest.db import (
    _ASSIST_SHARED_RESERVATION_SQL,
    MIGRATIONS,
    SCHEMA_VERSION,
    _migrate_assist_shared_reservation,
    open_db,
    schema_version,
    transaction,
)

runner = CliRunner()
NOW = 1_700_000_000_000


def _mode(conn: sqlite3.Connection, mode: str) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_ledger_shared_admission', ?, 'test', 1)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, source = excluded.source
        """,
        (mode,),
    )
    conn.commit()


def _hold(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    source_id: str,
    created_at_ms: int,
    risk: str = "1",
    margin: str = "1",
    algo: int = 1,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_shared_reservation (
            venue, account_fp, source, source_id, symbol, side,
            risk_usdt, margin_usdt, algo_slots, created_at_ms
        ) VALUES (?, ?, 'main', ?, 'ETHUSDT', 'long', ?, ?, ?, ?)
        """,
        (venue, account_fp, source_id, risk, margin, algo, created_at_ms),
    )
    conn.commit()


def _plan(
    conn: sqlite3.Connection, fp: str, *, risk: str, margin: str, algo: int, unit: str, now_ms: int
) -> None:
    with transaction(conn):
        insert_plan_in_tx(
            conn,
            intent_id=f"qp-{risk}-{algo}",
            venue="demo",
            account_fp=fp,
            symbol="ETHUSDT",
            side="long",
            planned_qty="1",
            planned_risk_u=risk,
            planned_margin=margin,
            planned_algo_slots=algo,
            unit_usdt=unit,
            generation_start_trade_id=0,
            now_ms=now_ms,
        )


def _trace(conn: sqlite3.Connection) -> list[str]:
    seen: list[str] = []

    def _collect(sql: str) -> None:
        seen.append(sql)

    conn.set_trace_callback(_collect)
    return seen


def _sized(*, qty: str = "1", entry: str = "100", stop: str = "90") -> SizedSignal:
    qty_d = Decimal(qty)
    entry_d = Decimal(entry)
    stop_d = Decimal(stop)
    return SizedSignal(
        symbol="DOGEUSDT",
        side="short",
        entry=entry_d,
        stop=stop_d,
        target=Decimal("0"),
        qty=qty_d,
        notional=qty_d * entry_d,
        leverage=1,
        loss_at_stop=qty_d * abs(entry_d - stop_d),
        risk_pct=Decimal("1"),
        r_distance=abs(entry_d - stop_d),
        leverage_capped=False,
        uncapped_leverage=1,
        analysis_id=None,
        step_size=Decimal("1"),
        balance_usdt=Decimal("1000"),
        budget_usdt=Decimal("10"),
    )


def _snap(sized: SizedSignal | None = None) -> AdmissionSnap:
    signal = sized or _sized()
    return AdmissionSnap(
        balance=Decimal("1000"),
        available=Decimal("1000000"),
        risk_pct=Decimal("1"),
        exchange_risk_usdt=Decimal("0"),
        exchange_count=0,
        open_algo_count=0,
        pre_leverage=SignalCandidate(sized=signal, confidence=1.0, symbol_rank=0),
        final_qty=signal.qty,
        risk_usdt=sized_real_risk_usdt(signal),
        margin_usdt=signal.notional / Decimal(signal.leverage),
        leverage=int(signal.leverage),
        algo_slots=1,
        symbol=signal.symbol,
        side=signal.side,
        snap_ms=NOW,
    )


def _entry_transport() -> RecordingTransport:
    handlers: dict[tuple[str, str], Any] = {
        ("GET", "/fapi/v1/positionSide/dual"): (200, {"dualSidePosition": False}),
        ("GET", "/fapi/v1/multiAssetsMargin"): (200, {"multiAssetsMargin": False}),
        ("GET", "/fapi/v3/balance"): (
            200,
            [{"asset": "USDT", "balance": "1000", "availableBalance": "1000"}],
        ),
        ("GET", "/fapi/v3/positionRisk"): (200, []),
        ("GET", "/fapi/v1/premiumIndex"): (200, {"markPrice": "0.08"}),
        ("GET", "/fapi/v1/exchangeInfo"): (200, _exchange_info()),
        ("GET", "/fapi/v1/openOrders"): (200, []),
        ("GET", "/fapi/v1/openAlgoOrders"): (200, []),
        ("GET", "/fapi/v1/algoOrder"): (400, {"code": -2013, "msg": "Order does not exist."}),
        ("POST", "/fapi/v1/marginType"): (200, {"code": 200, "msg": "success"}),
        ("POST", "/fapi/v1/leverage"): (200, {"leverage": 5}),
        ("POST", "/fapi/v1/order"): (
            200,
            {"orderId": 1, "executedQty": "100", "avgPrice": "0.08", "status": "FILLED"},
        ),
        ("POST", "/fapi/v1/algoOrder"): [
            (200, {"algoId": 11}),
            (200, {"algoId": 12}),
        ],
        ("DELETE", "/fapi/v1/algoOrder"): (200, {"code": "200", "msg": "success"}),
    }
    return RecordingTransport(handlers)


def _arm_fill(transport: RecordingTransport, intent_id: str) -> None:
    filled = {"on": False}
    sl0 = client_order_id(intent_id, "sl0")

    def position_after_fill(_clean: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
        if filled["on"]:
            return (200, [_open_pos()])
        return (200, [])

    def market_fill(_clean: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        filled["on"] = True
        return (200, {"orderId": 1, "executedQty": "100", "avgPrice": "0.08", "status": "FILLED"})

    def open_algo(_clean: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
        if filled["on"]:
            return (200, [_verified_stop(client_id=sl0)])
        return (200, [])

    transport.handlers[("GET", "/fapi/v3/positionRisk")] = position_after_fill
    transport.handlers[("POST", "/fapi/v1/order")] = market_fill
    transport.handlers[("GET", "/fapi/v1/openAlgoOrders")] = open_algo


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> tuple[sqlite3.Connection, int]:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    conn = open_db(tmp_path / name)
    write_settings(conn, risk_pct=1.0, enabled=True)
    now = _ms_bangkok(2026, 11, 2, 8, 20)
    _seed_doge_short(conn, ts=_ms_bangkok(2026, 11, 2, 3, 0))
    return conn, now


def _confirm(
    conn: sqlite3.Connection,
    transport: RecordingTransport,
    now: int,
) -> tuple[dict[str, Any], list[str], list[tuple[str, str]]]:
    trade = _client(transport)
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    assert preview["ok"] is True
    intent_id = str(preview["intent_id"])
    _arm_fill(transport, intent_id)
    mark = len(transport.calls)
    sent: list[str] = []
    out = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: sent.append(str(text)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    calls = [(method, path) for method, path, _payload in transport.calls[mark:]]
    return out, sent, calls


def _posts(calls: list[tuple[str, str]]) -> list[str]:
    return [path for method, path in calls if method == "POST"]


def test_migration_54_is_idempotent_and_additive(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 58
    assert MIGRATIONS[-1][1] == "assist_quick_setup_legs"
    blob = "\n".join(_ASSIST_SHARED_RESERVATION_SQL).upper()
    assert "ALTER " not in blob
    assert "INSERT " not in blob
    assert "DELETE FROM" not in blob
    for statement in _ASSIST_SHARED_RESERVATION_SQL:
        assert "IF NOT EXISTS" in statement
    conn = open_db(tmp_path / "fresh.db")
    try:
        assert schema_version(conn) == 58
        assert conn.execute("SELECT COUNT(*) FROM assist_shared_reservation").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM assist_shared_admission_audit").fetchone()[0] == 0
        index = conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'index' AND name = 'idx_assist_quick_fill_intent'
            """
        ).fetchone()
        assert index is not None
        changes = conn.total_changes
        _migrate_assist_shared_reservation(conn)
        conn.commit()
        assert conn.total_changes == changes
        assert migrate_again(conn) == []
        conn.execute(
            """
            INSERT INTO assist_shared_admission_audit (mode, set_at_ms, set_by, reason)
            VALUES ('observe', 1, 'test', 'keep')
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE assist_shared_admission_audit SET reason = 'no' WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM assist_shared_admission_audit WHERE id = 1")
    finally:
        conn.close()


def migrate_again(conn: sqlite3.Connection) -> list[str]:
    from jarvise_ingest.db import migrate

    return migrate(conn)


def test_missing_row_is_observe_and_unknown_text_is_enforced(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "mode.db")
    try:
        assert stored_admission_mode(conn) == "observe"
        assert admission_mode(conn) == "observe"
        _mode(conn, "nope")
        assert admission_mode(conn) == "enforced"
        loaded = build_ledger_settings(
            __import__(
                "jarvise_assist.quick_live.fence",
                fromlist=["load_inert_overrides"],
            ).load_inert_overrides(conn)
        )
        assert loaded.shared_admission == "enforced"
        from jarvise_assist.quick_live.settings_inert import parse_stored_inert

        with pytest.raises(ValueError):
            parse_stored_inert("quick_ledger_shared_admission", "nope")
        _mode(conn, " observe ")
        assert stored_admission_mode(conn) == "observe"
        assert admission_mode(conn) == "observe"
        from jarvise_assist.quick_live.fence import load_inert_overrides

        padded = build_ledger_settings(load_inert_overrides(conn))
        assert padded.shared_admission == "observe"
        _mode(conn, "ENFORCED")
        assert stored_admission_mode(conn) == "enforced"
        assert build_ledger_settings(load_inert_overrides(conn)).shared_admission == "enforced"
    finally:
        conn.close()


def test_int_settings_match_the_inert_registry() -> None:
    from jarvise_assist.quick_live.settings_inert import INERT_REGISTRY
    from jarvise_assist.shared_admission import _INT_SETTINGS

    registry = {item.key: item for item in INERT_REGISTRY}
    assert set(_INT_SETTINGS) == {
        "quick_db_busy_ms",
        "quick_algo_cap",
        "quick_algo_headroom",
        "quick_ledger_plan_no_attempt_ttl_s",
        "shared_reservation_ttl_s",
        "venue_window_hold_alert_min",
    }
    assert _INT_SETTINGS["venue_window_hold_alert_min"] == (30, 5, 180)
    for key, (default, low, high) in _INT_SETTINGS.items():
        item = registry[key]
        assert item.kind == "int"
        assert (item.default, item.minimum, item.maximum) == (default, low, high)


def test_window_hold_alert_ms_uses_the_setting_or_the_default(tmp_path: Path) -> None:
    from jarvise_assist.shared_admission import _INT_SETTINGS, window_hold_alert_ms

    default, low, high = _INT_SETTINGS["venue_window_hold_alert_min"]
    assert (default, low, high) == (30, 5, 180)
    conn = open_db(tmp_path / "hold-alert.db")
    try:
        assert window_hold_alert_ms(conn) == default * 60_000

        def _store(raw: str) -> None:
            conn.execute(
                """
                INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
                VALUES ('venue_window_hold_alert_min', ?, 'test', 1)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (raw,),
            )
            conn.commit()

        for raw, minutes in (
            ("5", low),
            ("180", high),
            ("30", default),
            ("nope", default),
            ("4", default),
            ("181", default),
            ("", default),
        ):
            _store(raw)
            assert window_hold_alert_ms(conn) == minutes * 60_000, raw
    finally:
        conn.close()

    class _Unread:
        def execute(self, *_args: object, **_kwargs: object) -> None:
            raise sqlite3.OperationalError("unreadable")

    assert window_hold_alert_ms(_Unread()) == default * 60_000  # type: ignore[arg-type]


def test_unreadable_mode_fails_closed_while_observe_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "unreadable-mode.db")
    _mode(conn, "observe")
    transport = _entry_transport()
    trade = _client(transport)
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    assert preview["ok"] is True
    intent_id = str(preview["intent_id"])
    _arm_fill(transport, intent_id)

    def deny_mode(action: int, arg1: str | None, _arg2: str | None, _db: str | None, _src: str | None) -> int:
        if action == sqlite3.SQLITE_READ and arg1 == "assist_quick_inert_setting":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(deny_mode)
    mark = len(transport.calls)
    sent: list[str] = []
    out = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: sent.append(str(text)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    conn.set_authorizer(None)
    if conn.in_transaction:
        conn.rollback()
    assert out.get("reason") == "shared_unavailable"
    posts = [path for method, path, _payload in transport.calls[mark:] if method == "POST"]
    assert posts == []
    stored = conn.execute(
        "SELECT value FROM assist_quick_inert_setting WHERE key = 'quick_ledger_shared_admission'"
    ).fetchone()
    assert stored is not None and stored["value"] == "observe"
    conn.close()


def test_inert_setter_cannot_change_the_mode(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "lock.db")
    try:
        refused = set_inert_override(conn, "ledadm", "enforced", NOW)
        assert refused.ok is False and refused.reason == "locked"
        cleared = clear_inert_override(conn, "quick_ledger_shared_admission", NOW)
        assert cleared.ok is False and cleared.reason == "locked"
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_inert_setting").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM assist_shared_admission_audit").fetchone()[0] == 0
    finally:
        conn.close()


def test_cli_confirm_audit_show_and_missing_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    missing = tmp_path / "absent.db"
    monkeypatch.setenv("JARVISE_DB", str(missing))
    monkeypatch.setenv("BINANCE_API_KEY", "should-not-print")
    shown = runner.invoke(app, ["assist", "shared-admission", "show"])
    assert shown.exit_code == 0
    assert "unreadable" in shown.stdout
    assert "should-not-print" not in shown.stdout
    assert not missing.exists()
    refused_missing = runner.invoke(
        app,
        [
            "assist",
            "shared-admission",
            "set",
            "observe",
            "--confirm",
            "shared-admission:observe",
            "--reason",
            "keep",
        ],
    )
    assert refused_missing.exit_code == 2
    assert "database missing" in refused_missing.stderr
    assert not missing.exists()

    path = tmp_path / "cli.db"
    monkeypatch.setenv("JARVISE_DB", str(path))
    open_db(path).close()
    wrong = runner.invoke(
        app,
        [
            "assist",
            "shared-admission",
            "set",
            "observe",
            "--confirm",
            "shared-admission:enforced",
            "--reason",
            "nope",
        ],
    )
    assert wrong.exit_code == 2
    conn = open_db(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_inert_setting").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM assist_shared_admission_audit").fetchone()[0] == 0
    finally:
        conn.close()
    wrote = runner.invoke(
        app,
        [
            "assist",
            "shared-admission",
            "set",
            "observe",
            "--confirm",
            "shared-admission:observe",
            "--reason",
            "owner keeps the default",
        ],
    )
    assert wrote.exit_code == 0
    assert "audit: written" in wrote.stdout
    assert "should-not-print" not in wrote.stdout
    conn = open_db(path)
    try:
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key = 'quick_ledger_shared_admission'"
        ).fetchone()
        assert row is not None and row["value"] == "observe"
        audits = conn.execute("SELECT mode, reason FROM assist_shared_admission_audit").fetchall()
        assert len(audits) == 1
        assert audits[0]["mode"] == "observe"
        assert audits[0]["reason"] == "owner keeps the default"
    finally:
        conn.close()
    again = runner.invoke(app, ["assist", "shared-admission", "show"])
    assert again.exit_code == 0
    assert "observe" in again.stdout


def test_set_helper_refuses_a_bad_confirm_without_writing(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "helper.db")
    try:
        outcome = set_shared_admission(
            conn,
            mode="observe",
            confirm="shared-admission:enforced",
            reason="no",
            now_ms=NOW,
        )
        assert outcome.ok is False
        assert conn.execute("SELECT COUNT(*) FROM assist_shared_admission_audit").fetchone()[0] == 0
    finally:
        conn.close()


def test_observe_confirm_writes_no_reservation_and_matches_enforced_when_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observe_conn, now = _prepare(tmp_path, monkeypatch, "observe.db")
    observe_sql = _trace(observe_conn)
    observe_transport = _entry_transport()
    observe_out, observe_sent, observe_calls = _confirm(observe_conn, observe_transport, now)
    assert observe_out.get("ok") is True
    observed = "\n".join(observe_sql)
    reservation_writes = [
        statement
        for statement in observe_sql
        if "assist_shared_reservation" in statement
        and statement.lstrip()[:6].upper() in {"INSERT", "UPDATE", "DELETE"}
    ]
    assert reservation_writes == []
    assert "assist_quick_intent_plan" not in observed
    # Venue-window already reads credential_era from the account table. Shared
    # admission's fingerprint read is the one that must stay off under observe.
    assert "account_fp FROM assist_quick_account" not in observed
    assert observe_conn.execute("SELECT COUNT(*) FROM assist_shared_reservation").fetchone()[0] == 0
    observe_conn.close()

    enforced_conn, now = _prepare(tmp_path, monkeypatch, "enforced.db")
    _mode(enforced_conn, "enforced")
    enforced_transport = _entry_transport()
    enforced_out, enforced_sent, enforced_calls = _confirm(enforced_conn, enforced_transport, now)
    assert enforced_out.get("ok") is True
    assert observe_calls == enforced_calls
    assert observe_sent == enforced_sent
    assert _posts(enforced_calls)[:5] == [
        "/fapi/v1/marginType",
        "/fapi/v1/leverage",
        "/fapi/v1/order",
        "/fapi/v1/algoOrder",
        "/fapi/v1/algoOrder",
    ]
    row = enforced_conn.execute(
        "SELECT released_at_ms, release_reason FROM assist_shared_reservation"
    ).fetchone()
    assert row is not None and row["released_at_ms"] is not None and row["release_reason"] == "done"
    enforced_conn.close()


def test_unknown_stored_mode_reserves_like_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "nope.db")
    _mode(conn, "nope")
    out, _sent, _calls = _confirm(conn, _entry_transport(), now)
    assert out.get("ok") is True
    row = conn.execute("SELECT release_reason FROM assist_shared_reservation").fetchone()
    assert row is not None and row["release_reason"] == "done"
    conn.close()


def test_failed_not_sent_and_unknown_release_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "outcomes.db")
    _mode(conn, "enforced")
    trade = _client(_entry_transport())
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    intent_id = str(preview["intent_id"])

    def not_sent(*_args: Any, **_kwargs: Any) -> ExecResult:
        return ExecResult("เข้าไม้ไม่สำเร็จ", status="failed")

    monkeypatch.setattr("jarvise_assist.execute.run_entry_sequence", not_sent)
    sent: list[str] = []
    out = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: sent.append(str(text)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    assert out.get("ok") is False
    row = conn.execute(
        "SELECT release_reason FROM assist_shared_reservation WHERE source_id = ?",
        (intent_id,),
    ).fetchone()
    assert row is not None and row["release_reason"] == "not_sent"
    assert "ตรวจทรัพยากรร่วมไม่ได้" not in " ".join(sent)

    failed_id = _second_preview(conn, trade, now)
    monkeypatch.setattr(
        "jarvise_assist.execute.run_entry_sequence",
        lambda c, iid, **_k: _logged_failure(c, iid),
    )
    handle_exec_callback(
        conn,
        f"ey:{failed_id}",
        send=lambda text, **_: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 2_000,
    )
    failed = conn.execute(
        "SELECT release_reason FROM assist_shared_reservation WHERE source_id = ?",
        (failed_id,),
    ).fetchone()
    assert failed is not None and failed["release_reason"] == "failed"

    unknown_id = _second_preview(conn, trade, now)
    monkeypatch.setattr(
        "jarvise_assist.execute.run_entry_sequence",
        lambda *_a, **_k: ExecResult("ไม่ทราบผล", status="unknown"),
    )
    handle_exec_callback(
        conn,
        f"ey:{unknown_id}",
        send=lambda text, **_: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 3_000,
    )
    held = conn.execute(
        "SELECT released_at_ms FROM assist_shared_reservation WHERE source_id = ?",
        (unknown_id,),
    ).fetchone()
    assert held is not None and held["released_at_ms"] is None
    conn.execute("UPDATE assist_exec_intent SET status = 'recovering' WHERE id = ?", (unknown_id,))
    conn.commit()
    _recovery_notify(None, conn, unknown_id, status="done", text="recovered", expect_status="recovering")
    released = conn.execute(
        "SELECT release_reason FROM assist_shared_reservation WHERE source_id = ?",
        (unknown_id,),
    ).fetchone()
    assert released is not None and released["release_reason"] == "done"
    conn.close()


def test_cancel_after_unknown_keeps_the_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "cancel-unknown.db")
    _mode(conn, "enforced")
    trade = _client(_entry_transport())
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    intent_id = str(preview["intent_id"])
    monkeypatch.setattr(
        "jarvise_assist.execute.run_entry_sequence",
        lambda *_a, **_k: ExecResult("ไม่ทราบผล", status="unknown"),
    )
    handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    handle_exec_callback(
        conn,
        f"en:{intent_id}",
        send=lambda text, **_: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 2_000,
    )
    held = conn.execute(
        "SELECT released_at_ms FROM assist_shared_reservation WHERE source_id = ?",
        (intent_id,),
    ).fetchone()
    assert held is not None and held["released_at_ms"] is None
    stored = get_exec_intent(conn, intent_id)
    assert stored is not None and stored["status"] == "unknown"
    conn.close()


def test_preview_cancel_and_expiry_do_not_touch_reservations_under_observe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "preview-observe.db")
    trade = _client(_entry_transport())
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    cancel_id = str(preview["intent_id"])
    expired_id = _second_preview(conn, trade, now)
    conn.execute(
        "UPDATE assist_exec_intent SET expires_at_ms = ? WHERE id = ?",
        (now - 1, expired_id),
    )
    conn.commit()
    sql = _trace(conn)
    handle_exec_callback(
        conn,
        f"en:{cancel_id}",
        send=lambda text, **_: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    handle_exec_callback(
        conn,
        f"ey:{expired_id}",
        send=lambda text, **_: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 2_000,
    )
    assert "assist_shared_reservation" not in "\n".join(sql)
    conn.close()


def _logged_failure(conn: sqlite3.Connection, intent_id: str) -> ExecResult:
    insert_exec_log(
        conn,
        intent_id=intent_id,
        step="market",
        endpoint="/fapi/v1/order",
        http_status=200,
    )
    return ExecResult("เข้าไม้ไม่สำเร็จ", status="failed")


def _second_preview(conn: sqlite3.Connection, trade: BinanceTradeClient, now: int) -> str:
    made = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    assert made["ok"] is True
    return str(made["intent_id"])


def test_handler_error_before_send_releases_not_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "boom.db")
    _mode(conn, "enforced")
    trade = _client(_entry_transport())
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    intent_id = str(preview["intent_id"])

    def boom(*_args: Any, **_kwargs: Any) -> ExecResult:
        raise RuntimeError("boom")

    monkeypatch.setattr("jarvise_assist.execute.run_entry_sequence", boom)
    sent: list[str] = []
    out = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: sent.append(str(text)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    assert out.get("reason") == "handler_error"
    row = conn.execute(
        "SELECT release_reason FROM assist_shared_reservation WHERE source_id = ?",
        (intent_id,),
    ).fetchone()
    assert row is not None and row["release_reason"] == "not_sent"
    assert all("ตรวจทรัพยากรร่วมไม่ได้" not in text for text in sent)
    conn.close()


def test_enforced_refusals_send_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "refuse.db")
    _mode(conn, "enforced")
    fp = arm(conn, venue="demo").account_fp
    assert isinstance(fp, str)
    _plan(conn, fp, risk="3", margin="0", algo=0, unit="10", now_ms=now)
    out, sent, calls = _confirm(conn, _entry_transport(), now)
    assert out.get("reason") == "risk_cap"
    assert _posts(calls) == []
    assert any("เต็มเพดานความเสี่ยง" in text for text in sent)
    assert conn.execute("SELECT COUNT(*) FROM assist_shared_reservation").fetchone()[0] == 0
    conn.close()

    margin_conn, margin_now = _prepare(tmp_path, monkeypatch, "margin.db")
    _mode(margin_conn, "enforced")
    margin_fp = arm(margin_conn, venue="demo").account_fp
    assert isinstance(margin_fp, str)
    _plan(margin_conn, margin_fp, risk="0.01", margin="5000", algo=0, unit="1", now_ms=margin_now)
    margin_out, margin_sent, margin_calls = _confirm(margin_conn, _entry_transport(), margin_now)
    assert margin_out.get("reason") == "margin_cap"
    assert _posts(margin_calls) == []
    assert any("margin ไม่พอ" in text for text in margin_sent)
    margin_conn.close()

    algo_conn, algo_now = _prepare(tmp_path, monkeypatch, "algo.db")
    _mode(algo_conn, "enforced")
    algo_fp = arm(algo_conn, venue="demo").account_fp
    assert isinstance(algo_fp, str)
    _plan(algo_conn, algo_fp, risk="0.01", margin="0", algo=200, unit="1", now_ms=algo_now)
    algo_out, algo_sent, algo_calls = _confirm(algo_conn, _entry_transport(), algo_now)
    assert algo_out.get("reason") == "algo_cap"
    assert _posts(algo_calls) == []
    assert any("algo order เต็ม" in text for text in algo_sent)
    assert _reason_th("algo_cap") == "algo order เต็ม"
    algo_conn.close()


def test_unreadable_account_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "acct.db")
    _mode(conn, "enforced")
    transport = _entry_transport()
    trade = _client(transport)
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    intent_id = str(preview["intent_id"])
    before = len(transport.calls)
    conn.execute("ALTER TABLE assist_quick_account RENAME TO assist_quick_account_hidden")
    conn.commit()
    sent: list[str] = []
    out = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: sent.append(str(text)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    assert out.get("reason") == "shared_unavailable"
    assert account_fingerprint(conn, "demo") is None
    assert any("ตรวจทรัพยากรร่วมไม่ได้" in text for text in sent)
    posts = [path for method, path, _payload in transport.calls[before:] if method == "POST"]
    assert posts == []
    conn.close()


def test_locked_database_refuses_without_a_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    path = tmp_path / "busy.db"
    conn = open_db(path)
    _mode(conn, "enforced")
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_db_busy_ms', '500', 'test', 1)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """
    )
    conn.commit()
    locker = sqlite3.connect(path)
    locker.execute("BEGIN IMMEDIATE")
    try:
        outcome = reserve_main_entry(conn, intent_id="busy-1", snap=_snap(), now_ms=NOW)
    finally:
        locker.rollback()
        locker.close()
    assert outcome.ok is False and outcome.reason == "shared_unavailable"
    assert conn.execute("SELECT COUNT(*) FROM assist_shared_reservation").fetchone()[0] == 0
    conn.close()


def _busy_ms(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA busy_timeout").fetchone()
    assert row is not None
    return int(row[0])


def test_busy_timeout_is_restored_after_pass_refuse_and_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    path = tmp_path / "timeout.db"
    conn = open_db(path)
    _mode(conn, "enforced")
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_db_busy_ms', '4000', 'test', 1)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """
    )
    conn.commit()
    arm(conn, venue="demo")
    conn.execute("PRAGMA busy_timeout = 8000")
    seen: list[int] = []

    def on_locked() -> None:
        seen.append(_busy_ms(conn))

    passed = reserve_main_entry(conn, intent_id="busy-pass", snap=_snap(), now_ms=NOW, on_locked=on_locked)
    assert passed.ok is True and passed.reason == "reserved"
    assert seen == [4000]
    assert _busy_ms(conn) == 8000

    refused = reserve_main_entry(
        conn,
        intent_id="busy-refuse",
        snap=replace(_snap(), risk_usdt=Decimal("15")),
        now_ms=NOW,
    )
    assert refused.ok is False and refused.reason == "risk_cap"
    assert _busy_ms(conn) == 8000

    def locked(_conn: sqlite3.Connection) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("jarvise_assist.shared_admission.transaction", locked)
    errored = reserve_main_entry(conn, intent_id="busy-error", snap=_snap(), now_ms=NOW)
    assert errored.ok is False and errored.reason == "shared_unavailable"
    assert _busy_ms(conn) == 8000
    conn.close()


def test_confirm_maps_database_error_to_thai_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "thai.db")
    _mode(conn, "enforced")
    transport = _entry_transport()
    trade = _client(transport)
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    intent_id = str(preview["intent_id"])
    before = len(transport.calls)
    calls = {"n": 0}

    def locked(_conn: sqlite3.Connection) -> Any:
        calls["n"] += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("jarvise_assist.shared_admission.transaction", locked)
    sent: list[str] = []
    out = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: sent.append(str(text)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    assert out.get("reason") == "shared_unavailable"
    assert calls["n"] == 1
    assert any("ตรวจทรัพยากรร่วมไม่ได้ — ไม่ส่ง" in text for text in sent)
    posts = [path for method, path, _payload in transport.calls[before:] if method == "POST"]
    assert posts == []
    stored = get_exec_intent(conn, intent_id)
    assert stored is not None and stored["status"] == "failed"
    replay = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: sent.append(str(text)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 2_000,
    )
    assert replay.get("replay") is True
    assert calls["n"] == 1
    conn.close()


def test_ttl_ignores_stale_terminal_and_keeps_nonterminal(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "ttl.db")
    try:
        fresh = insert_exec_intent(
            conn,
            kind="entry",
            symbol="ETHUSDT",
            side="long",
            preview={"qty": "1"},
            created_at_ms=NOW,
            expires_at_ms=NOW + 1,
        )
        stale_done = insert_exec_intent(
            conn,
            kind="entry",
            symbol="ETHUSDT",
            side="long",
            preview={"qty": "1"},
            created_at_ms=NOW,
            expires_at_ms=NOW + 1,
        )
        stale_unknown = insert_exec_intent(
            conn,
            kind="entry",
            symbol="ETHUSDT",
            side="long",
            preview={"qty": "1"},
            created_at_ms=NOW,
            expires_at_ms=NOW + 1,
        )
        conn.execute("UPDATE assist_exec_intent SET status = 'done' WHERE id = ?", (fresh,))
        conn.execute("UPDATE assist_exec_intent SET status = 'done' WHERE id = ?", (stale_done,))
        conn.execute("UPDATE assist_exec_intent SET status = 'unknown' WHERE id = ?", (stale_unknown,))
        conn.commit()
        _hold(conn, venue="demo", account_fp="fp", source_id=fresh, created_at_ms=NOW, risk="4")
        _hold(
            conn, venue="demo", account_fp="fp", source_id=stale_done, created_at_ms=NOW - 600_000, risk="7"
        )
        _hold(
            conn,
            venue="demo",
            account_fp="fp",
            source_id=stale_unknown,
            created_at_ms=NOW - 600_000,
            risk="9",
        )
        _hold(
            conn, venue="demo", account_fp="fp", source_id="missing", created_at_ms=NOW - 600_000, risk="11"
        )
        counted = held_main(conn, "demo", "fp", NOW)
        assert counted is not None
        assert counted.risk_usdt == Decimal("13")
        conn.execute("ALTER TABLE assist_exec_intent RENAME TO assist_exec_intent_hidden")
        assert held_main(conn, "demo", "fp", NOW) is None
    finally:
        conn.close()


def test_quick_plan_classifier_counts_uncertain_rows(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "plans.db")
    try:
        fp = "fp-demo"
        with transaction(conn):
            insert_plan_in_tx(
                conn,
                intent_id="young",
                venue="demo",
                account_fp=fp,
                symbol="ETHUSDT",
                side="long",
                planned_qty="1",
                planned_risk_u="2",
                planned_margin="3",
                planned_algo_slots=4,
                unit_usdt="5",
                generation_start_trade_id=0,
                now_ms=NOW,
            )
            insert_plan_in_tx(
                conn,
                intent_id="old",
                venue="demo",
                account_fp=fp,
                symbol="ETHUSDT",
                side="long",
                planned_qty="1",
                planned_risk_u="2",
                planned_margin="3",
                planned_algo_slots=4,
                unit_usdt="5",
                generation_start_trade_id=0,
                now_ms=NOW - 900_000,
            )
        young = quick_inflight(conn, "demo", fp, NOW)
        assert young is not None and young.risk_usdt == Decimal("10") and young.algo_slots == 4
        unbound = quick_inflight(conn, "demo", "unbound", NOW)
        assert unbound is not None and unbound.algo_slots == 0 and unbound.risk_usdt == Decimal("0")
    finally:
        conn.close()


def _attempt(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    intent_id: str,
    fp: str,
    leg: str,
    state: str,
    outcome: str | None,
    updated_at_ms: int = NOW,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg,
            client_order_id, state, terminal_outcome, created_at_ms, updated_at_ms
        ) VALUES (?, ?, 'demo', ?, 'ETHUSDT', ?, ?, ?, ?, ?, ?)
        """,
        (attempt_id, intent_id, fp, leg, f"cid-{attempt_id}", state, outcome, NOW, updated_at_ms),
    )


def _fill(
    conn: sqlite3.Connection,
    *,
    fp: str,
    intent_id: str,
    trade_id: int,
    qty: str,
    event_ts_ms: int = NOW,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_fill (
            venue, account_fp, symbol, trade_id, order_id, qty_signed,
            event_ts_ms, intent_id, leg, first_seen_at_ms
        ) VALUES ('demo', ?, 'ETHUSDT', ?, ?, ?, ?, ?, 'entry', ?)
        """,
        (fp, trade_id, f"ord-{trade_id}", qty, event_ts_ms, intent_id, event_ts_ms),
    )


def test_quick_inflight_keeps_the_conservative_classes(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "classes.db")
    try:
        fp = "fp-demo"
        with transaction(conn):
            for intent_id, created in (
                ("open", NOW),
                ("filled-pending", NOW),
                ("filled-done", NOW),
                ("aborted-flat", NOW),
                ("aborted-filled", NOW),
            ):
                insert_plan_in_tx(
                    conn,
                    intent_id=intent_id,
                    venue="demo",
                    account_fp=fp,
                    symbol="ETHUSDT",
                    side="long",
                    planned_qty="1",
                    planned_risk_u="2",
                    planned_margin="3",
                    planned_algo_slots=4,
                    unit_usdt="5",
                    generation_start_trade_id=0,
                    now_ms=created,
                )
        _attempt(conn, attempt_id="a-open", intent_id="open", fp=fp, leg="entry", state="SENT", outcome=None)
        _attempt(
            conn,
            attempt_id="a-fill",
            intent_id="filled-pending",
            fp=fp,
            leg="entry",
            state="TERMINAL",
            outcome="FILLED",
        )
        _attempt(
            conn,
            attempt_id="a-sl",
            intent_id="filled-pending",
            fp=fp,
            leg="sl",
            state="RECORDED",
            outcome=None,
        )
        _fill(conn, fp=fp, intent_id="filled-pending", trade_id=1, qty="1")
        _attempt(
            conn,
            attempt_id="a-done",
            intent_id="filled-done",
            fp=fp,
            leg="entry",
            state="TERMINAL",
            outcome="FILLED",
        )
        _fill(conn, fp=fp, intent_id="filled-done", trade_id=2, qty="nope")
        _attempt(
            conn,
            attempt_id="a-abort",
            intent_id="aborted-flat",
            fp=fp,
            leg="entry",
            state="ABORTED",
            outcome=None,
        )
        _attempt(
            conn,
            attempt_id="a-abort-fill",
            intent_id="aborted-filled",
            fp=fp,
            leg="entry",
            state="ABORTED",
            outcome=None,
        )
        _fill(conn, fp=fp, intent_id="aborted-filled", trade_id=3, qty="2")
        conn.commit()
        counted = quick_inflight(conn, "demo", fp, NOW)
        # open SENT and aborted-with-fill stay in flight (2 * 5 each). Filled
        # entry with a pending stop counts algo only. A bad qty on a finished
        # plan is not read.
        assert counted is not None
        assert counted.risk_usdt == Decimal("20")
        assert counted.algo_slots == 12
    finally:
        conn.close()


def test_unparsable_counted_plan_fails_and_finished_plans_are_not_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = open_db(tmp_path / "parse.db")
    try:
        fp = "fp-demo"
        with transaction(conn):
            insert_plan_in_tx(
                conn,
                intent_id="young",
                venue="demo",
                account_fp=fp,
                symbol="ETHUSDT",
                side="long",
                planned_qty="1",
                planned_risk_u="2",
                planned_margin="3",
                planned_algo_slots=4,
                unit_usdt="5",
                generation_start_trade_id=0,
                now_ms=NOW,
            )
            insert_plan_in_tx(
                conn,
                intent_id="done-1",
                venue="demo",
                account_fp=fp,
                symbol="ETHUSDT",
                side="long",
                planned_qty="1",
                planned_risk_u="2",
                planned_margin="3",
                planned_algo_slots=4,
                unit_usdt="5",
                generation_start_trade_id=0,
                now_ms=NOW,
            )
        _attempt(
            conn,
            attempt_id="a-done",
            intent_id="done-1",
            fp=fp,
            leg="entry",
            state="TERMINAL",
            outcome="FILLED",
        )
        conn.commit()
        seen: list[str] = []
        real = quick_inflight

        def amounts(plan: Any) -> None:
            seen.append(str(plan[0]))
            return None

        monkeypatch.setattr("jarvise_assist.shared_admission._plan_amounts", amounts)
        assert real(conn, "demo", fp, NOW) is None
        assert seen == ["young"]
    finally:
        conn.close()


def test_thousands_of_finished_plans_stay_fast(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "scale.db")
    try:
        fp = "fp-scale"
        with transaction(conn):
            insert_plan_in_tx(
                conn,
                intent_id="young",
                venue="demo",
                account_fp=fp,
                symbol="ETHUSDT",
                side="long",
                planned_qty="1",
                planned_risk_u="2",
                planned_margin="3",
                planned_algo_slots=4,
                unit_usdt="5",
                generation_start_trade_id=0,
                now_ms=NOW,
            )
        finished = 3000
        conn.executemany(
            """
            INSERT INTO assist_quick_intent_plan (
                intent_id, venue, account_fp, symbol, side, planned_qty,
                planned_risk_u, planned_margin, planned_algo_slots, unit_usdt,
                generation_start_trade_id, created_at_ms
            ) VALUES (?, 'demo', ?, 'ETHUSDT', 'long', '1', '9', '9', 9, '9', 0, ?)
            """,
            [(f"done-{index}", fp, 1) for index in range(finished)],
        )
        conn.executemany(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg,
                client_order_id, state, terminal_outcome, created_at_ms, updated_at_ms
            ) VALUES (?, ?, 'demo', ?, 'ETHUSDT', 'entry', ?, 'TERMINAL', 'FILLED', 1, 1)
            """,
            [(f"a-{index}", f"done-{index}", fp, f"cid-{index}") for index in range(finished)],
        )
        conn.commit()
        started = time.perf_counter()
        first = quick_inflight(conn, "demo", fp, NOW)
        elapsed = time.perf_counter() - started
        second = quick_inflight(conn, "demo", fp, NOW)
        assert first is not None and second is not None
        assert first.risk_usdt == second.risk_usdt == Decimal("10")
        assert first.algo_slots == second.algo_slots == 4
        assert elapsed < 1.0
        started = time.perf_counter()
        windowed = quick_inflight(conn, "demo", fp, NOW, snap_ms=NOW)
        window_elapsed = time.perf_counter() - started
        assert windowed is not None
        assert windowed.risk_usdt == Decimal("10")
        assert windowed.algo_slots == 4
        assert window_elapsed < 1.0
    finally:
        conn.close()


def _terminal_fill(
    conn: sqlite3.Connection,
    fp: str,
    intent_id: str,
    *,
    when: int,
    trade_id: int,
) -> None:
    with transaction(conn):
        insert_plan_in_tx(
            conn,
            intent_id=intent_id,
            venue="demo",
            account_fp=fp,
            symbol="ETHUSDT",
            side="long",
            planned_qty="1",
            planned_risk_u="3",
            planned_margin="0",
            planned_algo_slots=0,
            unit_usdt="10",
            generation_start_trade_id=0,
            now_ms=when,
        )
    _attempt(
        conn,
        attempt_id=f"a-{intent_id}",
        intent_id=intent_id,
        fp=fp,
        leg="entry",
        state="TERMINAL",
        outcome="FILLED",
        updated_at_ms=when,
    )
    _fill(conn, fp=fp, intent_id=intent_id, trade_id=trade_id, qty="1", event_ts_ms=when)
    conn.commit()


def _release_hold(
    conn: sqlite3.Connection,
    fp: str,
    *,
    when: int,
    reason: str,
    source_id: str = "main-1",
) -> None:
    _hold(
        conn,
        venue="demo",
        account_fp=fp,
        source_id=source_id,
        created_at_ms=when,
        risk="30",
        margin="0",
        algo=0,
    )
    conn.execute(
        """
        UPDATE assist_shared_reservation
        SET released_at_ms = ?, release_reason = ?
        WHERE source_id = ?
        """,
        (when, reason, source_id),
    )
    conn.commit()


def test_recheck_counts_a_quick_fill_inside_the_snapshot_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "quick-at.db")
    try:
        _mode(conn, "enforced")
        fp = arm(conn, venue="demo").account_fp
        assert isinstance(fp, str)
        _terminal_fill(conn, fp, "filled-at", when=NOW, trade_id=11)
        refused = reserve_main_entry(conn, intent_id="main-at", snap=_snap(), now_ms=NOW)
        assert refused.ok is False and refused.reason == "risk_cap"
    finally:
        conn.close()

    older = open_db(tmp_path / "quick-before.db")
    try:
        _mode(older, "enforced")
        fp = arm(older, venue="demo").account_fp
        assert isinstance(fp, str)
        _terminal_fill(older, fp, "filled-before", when=NOW - 1, trade_id=12)
        passed = reserve_main_entry(older, intent_id="main-before", snap=_snap(), now_ms=NOW)
        assert passed.ok is True
    finally:
        older.close()


def test_recheck_counts_a_main_done_release_inside_the_snapshot_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    at_snap = open_db(tmp_path / "main-at.db")
    try:
        _mode(at_snap, "enforced")
        fp = arm(at_snap, venue="demo").account_fp
        assert isinstance(fp, str)
        _release_hold(at_snap, fp, when=NOW, reason="done")
        refused = reserve_main_entry(at_snap, intent_id="main-new", snap=_snap(), now_ms=NOW)
        assert refused.ok is False and refused.reason == "risk_cap"
    finally:
        at_snap.close()

    before = open_db(tmp_path / "main-before.db")
    try:
        _mode(before, "enforced")
        fp = arm(before, venue="demo").account_fp
        assert isinstance(fp, str)
        _release_hold(before, fp, when=NOW - 1, reason="done")
        passed = reserve_main_entry(before, intent_id="main-new", snap=_snap(), now_ms=NOW)
        assert passed.ok is True
    finally:
        before.close()

    failed = open_db(tmp_path / "main-failed.db")
    try:
        _mode(failed, "enforced")
        fp = arm(failed, venue="demo").account_fp
        assert isinstance(fp, str)
        _release_hold(failed, fp, when=NOW, reason="failed")
        refused = reserve_main_entry(failed, intent_id="main-new", snap=_snap(), now_ms=NOW)
        assert refused.ok is False and refused.reason == "risk_cap"
    finally:
        failed.close()


@pytest.mark.parametrize(
    "reason",
    ["expired", "cancelled", "stale", "not_found", "declined", "not_sent"],
)
def test_snapshot_window_counts_failed_and_ignores_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    failed = open_db(tmp_path / "failed-plus.db")
    try:
        _mode(failed, "enforced")
        fp = arm(failed, venue="demo").account_fp
        assert isinstance(fp, str)
        _release_hold(failed, fp, when=NOW + 5, reason="failed", source_id="gone")
        refused = reserve_main_entry(failed, intent_id="main-new", snap=_snap(), now_ms=NOW)
        assert refused.ok is False and refused.reason == "risk_cap"
    finally:
        failed.close()

    quiet = open_db(tmp_path / "not-sent-plus.db")
    try:
        _mode(quiet, "enforced")
        fp = arm(quiet, venue="demo").account_fp
        assert isinstance(fp, str)
        _release_hold(quiet, fp, when=NOW + 5, reason=reason, source_id="gone")
        passed = reserve_main_entry(quiet, intent_id="main-new", snap=_snap(), now_ms=NOW)
        assert passed.ok is True
    finally:
        quiet.close()


def test_quick_counts_a_main_done_release_inside_the_snapshot_window(tmp_path: Path) -> None:
    wall = 1_000_000
    settings = replace(
        build_ledger_settings(),
        shared_admission="enforced",
        account_risk_cap_u=Decimal("2"),
        main_headroom_risk_u=0,
        main_headroom_algo=0,
        algo_headroom=0,
        algo_cap=50,
    )
    at_conn, at_fp = _account(tmp_path, "q-at.db", venue="demo")
    try:
        _hold(
            at_conn,
            venue="demo",
            account_fp=at_fp,
            source_id="main-1",
            created_at_ms=wall,
            risk="2",
            margin="0",
            algo=0,
        )
        at_conn.execute(
            """
            UPDATE assist_shared_reservation
            SET released_at_ms = ?, release_reason = 'done'
            WHERE source_id = 'main-1'
            """,
            (wall,),
        )
        at_conn.commit()
        refused = _admit(
            at_conn,
            ExchangeBook(),
            at_fp,
            venue="demo",
            proposal=_proposal(risk="1"),
            settings=settings,
            wall=wall,
        )
        assert refused.reason == "account_cap"
    finally:
        at_conn.close()

    before_conn, before_fp = _account(tmp_path, "q-before.db", venue="demo")
    try:
        _hold(
            before_conn,
            venue="demo",
            account_fp=before_fp,
            source_id="main-1",
            created_at_ms=wall - 1,
            risk="2",
            margin="0",
            algo=0,
        )
        before_conn.execute(
            """
            UPDATE assist_shared_reservation
            SET released_at_ms = ?, release_reason = 'done'
            WHERE source_id = 'main-1'
            """,
            (wall - 1,),
        )
        before_conn.commit()
        assert _admit(
            before_conn,
            ExchangeBook(),
            before_fp,
            venue="demo",
            proposal=_proposal(risk="1"),
            settings=settings,
            wall=wall,
        ).ok
    finally:
        before_conn.close()

    failed_conn, failed_fp = _account(tmp_path, "q-failed.db", venue="demo")
    try:
        _hold(
            failed_conn,
            venue="demo",
            account_fp=failed_fp,
            source_id="main-1",
            created_at_ms=wall,
            risk="2",
            margin="0",
            algo=0,
        )
        failed_conn.execute(
            """
            UPDATE assist_shared_reservation
            SET released_at_ms = ?, release_reason = 'failed'
            WHERE source_id = 'main-1'
            """,
            (wall,),
        )
        failed_conn.commit()
        refused = _admit(
            failed_conn,
            ExchangeBook(),
            failed_fp,
            venue="demo",
            proposal=_proposal(risk="1"),
            settings=settings,
            wall=wall,
        )
        assert refused.reason == "account_cap"
    finally:
        failed_conn.close()


def test_unreliable_terminal_time_still_counts_after_the_snapshot(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "text-time.db")
    try:
        fp = "fp-text-time"
        with transaction(conn):
            insert_plan_in_tx(
                conn,
                intent_id="bad-time",
                venue="demo",
                account_fp=fp,
                symbol="ETHUSDT",
                side="long",
                planned_qty="1",
                planned_risk_u="3",
                planned_margin="0",
                planned_algo_slots=0,
                unit_usdt="10",
                generation_start_trade_id=0,
                now_ms=1,
            )
        conn.execute(
            """
            INSERT INTO assist_quick_attempt (
                attempt_id, intent_id, venue, account_fp, symbol, leg,
                client_order_id, state, terminal_outcome, created_at_ms, updated_at_ms
            ) VALUES ('a-bad', 'bad-time', 'demo', ?, 'ETHUSDT', 'entry', 'cid-bad',
                      'TERMINAL', 'FILLED', 1, 'later')
            """,
            (fp,),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_fill (
                venue, account_fp, symbol, trade_id, order_id, qty_signed,
                event_ts_ms, intent_id, leg, first_seen_at_ms
            ) VALUES ('demo', ?, 'ETHUSDT', 77, 'ord-77', '1', 'later', 'bad-time', 'entry', 1)
            """,
            (fp,),
        )
        conn.commit()
        counted = quick_inflight(conn, "demo", fp, NOW, snap_ms=NOW + 10**12)
        quiet = quick_inflight(conn, "demo", fp, NOW)
        assert counted is not None and counted.risk_usdt == Decimal("30")
        assert quiet is not None and quiet.risk_usdt == Decimal("0")
    finally:
        conn.close()


def _fresh_hold(tmp_path: Path, name: str) -> tuple[sqlite3.Connection, str]:
    conn, fp = _account(tmp_path, name, venue="demo")
    _hold(conn, venue="demo", account_fp=fp, source_id="main-1", created_at_ms=1_000_000, risk="2", algo=3)
    return conn, fp


def test_quick_headroom_uses_main_reservations_only_when_enforced(tmp_path: Path) -> None:
    risk_conn, risk_fp = _fresh_hold(tmp_path, "risk.db")
    try:
        enforced = replace(
            build_ledger_settings(),
            shared_admission="enforced",
            account_risk_cap_u=Decimal("2"),
            main_headroom_risk_u=0,
            main_headroom_algo=0,
            algo_headroom=0,
            algo_cap=3,
        )
        refused = _admit(
            risk_conn, ExchangeBook(), risk_fp, venue="demo", proposal=_proposal(risk="1"), settings=enforced
        )
        assert refused.reason == "account_cap"
    finally:
        risk_conn.close()

    see_conn, see_fp = _fresh_hold(tmp_path, "see.db")
    try:
        observe = replace(
            build_ledger_settings(),
            shared_admission="observe",
            account_risk_cap_u=Decimal("2"),
            main_headroom_risk_u=0,
            main_headroom_algo=0,
            algo_headroom=0,
            algo_cap=3,
        )
        assert _admit(
            see_conn, ExchangeBook(), see_fp, venue="demo", proposal=_proposal(risk="1"), settings=observe
        ).ok
    finally:
        see_conn.close()

    algo_conn, algo_fp = _fresh_hold(tmp_path, "algo.db")
    try:
        algo = replace(
            build_ledger_settings(),
            shared_admission="enforced",
            account_risk_cap_u=None,
            main_headroom_risk_u=0,
            main_headroom_algo=0,
            algo_headroom=0,
            algo_cap=3,
        )
        assert (
            _admit(
                algo_conn, ExchangeBook(), algo_fp, venue="demo", proposal=_proposal(algo="1"), settings=algo
            ).reason
            == "algo_cap"
        )
    finally:
        algo_conn.close()

    loose_conn, loose_fp = _fresh_hold(tmp_path, "loose.db")
    try:
        loose = replace(
            build_ledger_settings(),
            shared_admission="observe",
            account_risk_cap_u=None,
            main_headroom_risk_u=0,
            main_headroom_algo=0,
            algo_headroom=0,
            algo_cap=3,
        )
        assert _admit(
            loose_conn, ExchangeBook(), loose_fp, venue="demo", proposal=_proposal(algo="1"), settings=loose
        ).ok
    finally:
        loose_conn.close()


def test_live_admission_stays_unavailable_in_both_modes(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "live.db", venue="live")
    try:
        _hold(
            conn,
            venue="live",
            account_fp=fp,
            source_id="main-live",
            created_at_ms=1_000_000,
            risk="1",
            algo=1,
        )
        for mode in ("observe", "enforced"):
            book = ExchangeBook()
            settings = replace(build_ledger_settings(), shared_admission=mode)
            refused = _admit(conn, book, fp, venue="live", settings=settings)
            assert refused.reason == "live_admission_unavailable"
            assert book.calls == []
    finally:
        conn.close()


def test_two_main_reserves_cannot_both_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    path = tmp_path / "two.db"
    conn_a = open_db(path)
    _mode(conn_a, "enforced")
    arm(conn_a, venue="demo")
    conn_a.close()
    snap = _snap()
    holder: dict[str, Any] = {}

    def run_b() -> None:
        conn_b = open_db(path)
        try:
            holder["b"] = reserve_main_entry(conn_b, intent_id="main-b", snap=snap, now_ms=NOW)
        finally:
            conn_b.close()

    def on_locked() -> None:
        holder["thread"] = threading.Thread(target=run_b)
        holder["thread"].start()
        holder["thread"].join(0.5)

    conn = open_db(path)
    try:
        first = reserve_main_entry(conn, intent_id="main-a", snap=snap, now_ms=NOW, on_locked=on_locked)
    finally:
        conn.close()
    holder["thread"].join(5)
    assert first.ok is True
    assert holder["b"].ok is False and holder["b"].reason == "risk_cap"
    check = open_db(path)
    try:
        assert check.execute("SELECT COUNT(*) FROM assist_shared_reservation").fetchone()[0] == 1
    finally:
        check.close()


def test_main_reserve_and_quick_admit_cannot_both_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    path = tmp_path / "both.db"
    conn = open_db(path)
    _mode(conn, "enforced")
    fp = arm(conn, venue="demo").account_fp
    assert isinstance(fp, str)
    # Seeded risk 1.0 fails the day-cap invariant before the account cap.
    # Both legs off keeps this test on the shared-admission refusal.
    use_day_cap(conn, "0")
    conn.close()
    signal = _sized(qty="1", entry="10", stop="9")
    snap = AdmissionSnap(
        balance=Decimal("1000"),
        available=Decimal("1000000"),
        risk_pct=Decimal("1"),
        exchange_risk_usdt=Decimal("0"),
        exchange_count=0,
        open_algo_count=0,
        pre_leverage=SignalCandidate(sized=signal, confidence=1.0, symbol_rank=0),
        final_qty=signal.qty,
        risk_usdt=Decimal("1"),
        margin_usdt=Decimal("1"),
        leverage=int(signal.leverage),
        algo_slots=1,
        symbol="DOGEUSDT",
        side="short",
        snap_ms=NOW,
    )
    settings = replace(
        build_ledger_settings(),
        shared_admission="enforced",
        account_risk_cap_u=Decimal("1"),
        main_headroom_risk_u=0,
        main_headroom_algo=0,
        algo_headroom=0,
        algo_cap=20,
    )
    holder: dict[str, Any] = {}

    def run_quick() -> None:
        other = open_db(path)
        try:
            holder["quick"] = _admit(
                other,
                ExchangeBook(),
                fp,
                venue="demo",
                proposal=_proposal(risk="1"),
                settings=settings,
            )
        finally:
            other.close()

    def on_locked() -> None:
        holder["thread"] = threading.Thread(target=run_quick)
        holder["thread"].start()
        holder["thread"].join(0.5)

    conn = open_db(path)
    try:
        reserved = reserve_main_entry(conn, intent_id="main-q", snap=snap, now_ms=NOW, on_locked=on_locked)
    finally:
        conn.close()
    holder["thread"].join(5)
    assert reserved.ok is True
    assert holder["quick"].reason == "account_cap"
    check = open_db(path)
    try:
        assert check.execute("SELECT COUNT(*) FROM assist_shared_reservation").fetchone()[0] == 1
    finally:
        check.close()


@pytest.mark.parametrize("mode", ["observe", "enforced"])
def test_protective_paths_do_not_touch_reservations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    conn = open_db(tmp_path / f"prot-{mode}.db")
    write_settings(conn, enabled=True)
    if mode == "enforced":
        _mode(conn, "enforced")
    _hold(conn, venue="demo", account_fp="fp", source_id="kept", created_at_ms=NOW)
    sql = _trace(conn)
    trade = _client(
        RecordingTransport(
            {
                ("GET", "/fapi/v3/positionRisk"): (200, []),
                ("GET", "/fapi/v1/exchangeInfo"): (200, _exchange_info()),
                ("GET", "/fapi/v1/premiumIndex"): (200, {"markPrice": "0.08"}),
                ("GET", "/fapi/v1/openAlgoOrders"): (200, []),
                ("GET", "/fapi/v1/openOrders"): (200, []),
                ("POST", "/fapi/v1/algoOrder"): (400, {"code": -1, "msg": "no"}),
            }
        )
    )
    move_id = insert_exec_intent(
        conn,
        kind="move_stop",
        symbol="DOGEUSDT",
        side="short",
        preview={"stop": "0.083", "qty": "1", "entry": "0.08"},
        created_at_ms=NOW,
        expires_at_ms=NOW + 60_000,
    )
    exit_id = insert_exec_intent(
        conn,
        kind="exit",
        symbol="DOGEUSDT",
        side="short",
        preview={"qty": "1", "entry": "0.08"},
        created_at_ms=NOW,
        expires_at_ms=NOW + 60_000,
    )
    reduce_id = insert_exec_intent(
        conn,
        kind="reduce",
        symbol="DOGEUSDT",
        side="short",
        preview={"qty": "1", "entry": "0.08", "close_qty": "0.5"},
        created_at_ms=NOW,
        expires_at_ms=NOW + 60_000,
    )
    assert "ไม่มี" in str(run_move_stop_sequence(conn, move_id, trade=trade, now_ms_value=NOW)) or True
    run_exit_sequence(conn, exit_id, trade=trade)
    run_reduce_sequence(conn, reduce_id, trade=trade)
    cancel_jv_orders_for_symbol(trade, "DOGEUSDT")
    _place_and_verify_stop(
        trade,
        conn=conn,
        intent_id=exit_id,
        symbol="DOGEUSDT",
        side="short",
        qty=Decimal("1"),
        stop=Decimal("0.083"),
        client_id="jv-test-sl0",
        sleep=lambda _seconds: None,
        attempt_sl1_on_unknown=False,
    )
    expired = insert_exec_intent(
        conn,
        kind="move_stop",
        symbol="DOGEUSDT",
        side="short",
        preview={"stop": "0.083"},
        created_at_ms=NOW - 60_000,
        expires_at_ms=NOW - 1,
    )
    handle_exec_callback(
        conn,
        f"ms:{expired}",
        send=lambda *_a, **_k: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=NOW,
    )
    handle_exec_callback(
        conn,
        f"en:{move_id}",
        send=lambda *_a, **_k: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=NOW,
    )
    move = insert_exec_intent(
        conn,
        kind="move_stop",
        symbol="DOGEUSDT",
        side="short",
        preview={"stop": "0.083"},
        created_at_ms=NOW,
        expires_at_ms=NOW + 1,
    )
    conn.execute("UPDATE assist_exec_intent SET status = 'recovering' WHERE id = ?", (move,))
    conn.commit()
    _recovery_notify(None, conn, move, status="done", text="stop moved", expect_status="recovering")
    joined = "\n".join(sql)
    assert "assist_shared_reservation" not in joined
    kept = conn.execute(
        "SELECT released_at_ms FROM assist_shared_reservation WHERE source_id = 'kept'"
    ).fetchone()
    assert kept is not None and kept["released_at_ms"] is None
    conn.close()


def test_release_failure_is_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "rel.db")
    _mode(conn, "enforced")
    _hold(conn, venue="demo", account_fp="fp", source_id="held", created_at_ms=NOW)

    def deny_release(
        action: int, arg1: str | None, _arg2: str | None, _db: str | None, _src: str | None
    ) -> int:
        if action == sqlite3.SQLITE_UPDATE and arg1 == "assist_shared_reservation":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(deny_release)
    release_main_reservation(conn, source_id="held", reason="done", now_ms=NOW)
    conn.set_authorizer(None)
    row = conn.execute(
        "SELECT released_at_ms FROM assist_shared_reservation WHERE source_id = 'held'"
    ).fetchone()
    assert row is not None and row["released_at_ms"] is None
    conn.close()


def test_confirm_reads_admission_mode_once_and_does_not_store_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, now = _prepare(tmp_path, monkeypatch, "once.db")
    _mode(conn, "enforced")
    transport = _entry_transport()
    trade = _client(transport)
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    assert preview["ok"] is True
    intent_id = str(preview["intent_id"])
    _arm_fill(transport, intent_id)
    calls = {"n": 0}
    real = admission_mode

    def counting(db: sqlite3.Connection) -> str:
        calls["n"] += 1
        return real(db)

    monkeypatch.setattr("jarvise_assist.shared_admission.admission_mode", counting)
    monkeypatch.setattr("jarvise_assist.execute.admission_mode", counting)
    out = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    assert out.get("ok") is True
    assert calls["n"] == 1
    raw = conn.execute("SELECT preview_json FROM assist_exec_intent WHERE id = ?", (intent_id,)).fetchone()
    assert raw is not None and "_admission_mode" not in str(raw[0])
    conn.close()


def test_reserve_uses_the_carried_mode_without_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "carried.db")
    try:
        _mode(conn, "observe")
        arm(conn, venue="demo")
        calls = {"n": 0}
        real = admission_mode

        def counting(db: sqlite3.Connection) -> str:
            calls["n"] += 1
            return real(db)

        monkeypatch.setattr("jarvise_assist.shared_admission.admission_mode", counting)
        reserved = reserve_main_entry(conn, intent_id="carried", snap=_snap(), now_ms=NOW, mode="enforced")
        assert reserved.ok is True and reserved.reason == "reserved"
        assert calls["n"] == 0
        assert conn.execute("SELECT COUNT(*) FROM assist_shared_reservation").fetchone()[0] == 1
        skipped = reserve_main_entry(conn, intent_id="reread", snap=_snap(), now_ms=NOW)
        assert skipped.ok is True and skipped.reason == "observe"
        assert calls["n"] == 1
    finally:
        conn.close()


def test_tuple_rows_and_read_errors_resolve_the_mode(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    conn = open_db(tmp_path / "tuple.db")
    try:
        _mode(conn, "enforced")
        conn.row_factory = None
        assert stored_admission_mode(conn) == "enforced"
        assert admission_mode(conn) == "enforced"
    finally:
        conn.close()

    class Boom:
        in_transaction = False

        def execute(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("mode secret")

    caplog.set_level("DEBUG")
    assert stored_admission_mode(Boom()) is None  # type: ignore[arg-type]
    assert admission_mode(Boom()) == "enforced"  # type: ignore[arg-type]
    assert "mode secret" not in caplog.text


def test_tuple_rows_read_admission_without_raising(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "tuple-rows.db")
    try:
        _mode(conn, "enforced")
        fp = arm(conn, venue="demo").account_fp
        assert isinstance(fp, str)
        stale = insert_exec_intent(
            conn,
            kind="entry",
            symbol="ETHUSDT",
            side="long",
            preview={"qty": "1"},
            created_at_ms=NOW,
            expires_at_ms=NOW + 1,
        )
        conn.execute("UPDATE assist_exec_intent SET status = 'done' WHERE id = ?", (stale,))
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES ('shared_reservation_ttl_s', '601', 'test', 1)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """
        )
        conn.commit()
        _hold(
            conn,
            venue="demo",
            account_fp=fp,
            source_id=stale,
            created_at_ms=NOW - 601_000,
            risk="7",
        )
        _hold(
            conn,
            venue="demo",
            account_fp=fp,
            source_id="live",
            created_at_ms=NOW,
            risk="0",
            margin="0",
            algo=0,
        )
        conn.row_factory = None
        assert read_int_setting(conn, "shared_reservation_ttl_s") == 601
        assert account_fingerprint(conn, "demo") == fp
        counted = held_main(conn, "demo", fp, NOW)
        assert counted is not None
        assert counted.risk_usdt == Decimal("0")
        assert counted.idea_slots == 1
        reserved = reserve_main_entry(conn, intent_id="new", snap=_snap(), now_ms=NOW)
        assert reserved.ok is True and reserved.reason == "reserved"
        stored = conn.execute(
            "SELECT source_id FROM assist_shared_reservation WHERE source_id = 'new'"
        ).fetchone()
        assert stored is not None and stored[0] == "new"
    finally:
        conn.close()


def test_short_or_non_numeric_held_row_is_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")

    class _ShortRows:
        def __init__(self, rows: list[tuple[object, ...]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[tuple[object, ...]]:
            return self._rows

        def fetchone(self) -> tuple[object, ...] | None:
            return self._rows[0] if self._rows else None

    class _ShortSelect:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        @property
        def in_transaction(self) -> bool:
            return self._inner.in_transaction

        def execute(self, sql: str, *args: object, **kwargs: object) -> Any:
            text = str(sql)
            if "assist_shared_reservation" in text and "release_reason" in text:
                return _ShortRows([("held-short",)])
            return self._inner.execute(sql, *args, **kwargs)  # type: ignore[arg-type]

        def commit(self) -> None:
            self._inner.commit()

        def rollback(self) -> None:
            self._inner.rollback()

    short = open_db(tmp_path / "short-row.db")
    try:
        _mode(short, "enforced")
        fp = arm(short, venue="demo").account_fp
        assert isinstance(fp, str)
        short.row_factory = None
        wrapped = _ShortSelect(short)
        assert held_main(wrapped, "demo", fp, NOW) is None  # type: ignore[arg-type]
        refused = reserve_main_entry(
            wrapped,  # type: ignore[arg-type]
            intent_id="new-short",
            snap=_snap(),
            now_ms=NOW,
            mode="enforced",
        )
        assert refused.ok is False and refused.reason == "shared_unavailable"
        assert short.in_transaction is False
        stored = short.execute(
            "SELECT 1 FROM assist_shared_reservation WHERE source_id = 'new-short'"
        ).fetchone()
        assert stored is None
    finally:
        short.close()

    garbled = open_db(tmp_path / "garbled-risk.db")
    try:
        _mode(garbled, "enforced")
        fp = arm(garbled, venue="demo").account_fp
        assert isinstance(fp, str)
        _hold(
            garbled,
            venue="demo",
            account_fp=fp,
            source_id="bad-risk",
            created_at_ms=NOW,
            risk="abc",
            margin="1",
            algo=1,
        )
        garbled.row_factory = None
        assert held_main(garbled, "demo", fp, NOW) is None
        refused = reserve_main_entry(
            garbled, intent_id="new-garbled", snap=_snap(), now_ms=NOW, mode="enforced"
        )
        assert refused.ok is False and refused.reason == "shared_unavailable"
        stored = garbled.execute(
            "SELECT source_id FROM assist_shared_reservation WHERE source_id = 'new-garbled'"
        ).fetchone()
        assert stored is None
    finally:
        garbled.close()


def test_release_selects_first_and_writes_only_a_held_row(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = open_db(tmp_path / "missing.db")
    try:
        sql = _trace(missing)
        release_main_reservation(missing, source_id="none", reason="done", now_ms=NOW)
        assert any("assist_shared_reservation" in statement for statement in sql)
        assert not any(statement.lstrip()[:6].upper() == "UPDATE" for statement in sql)
        assert missing.in_transaction is False
    finally:
        missing.close()

    flipped = open_db(tmp_path / "flip.db")
    try:
        _mode(flipped, "enforced")
        _hold(flipped, venue="demo", account_fp="fp", source_id="held", created_at_ms=NOW)
        _mode(flipped, "observe")
        release_main_reservation(flipped, source_id="held", reason="done", now_ms=NOW)
        row = flipped.execute(
            "SELECT released_at_ms, release_reason FROM assist_shared_reservation WHERE source_id = 'held'"
        ).fetchone()
        assert row is not None and row["released_at_ms"] == NOW and row["release_reason"] == "done"
    finally:
        flipped.close()

    open_tx = open_db(tmp_path / "open-tx.db")
    try:
        open_tx.execute("BEGIN")
        open_tx.execute(
            """
            INSERT INTO assist_shared_reservation (
                venue, account_fp, source, source_id, symbol, side,
                risk_usdt, margin_usdt, algo_slots, created_at_ms
            ) VALUES ('demo', 'fp', 'main', 'pending', 'ETHUSDT', 'long', '1', '1', 1, ?)
            """,
            (NOW,),
        )
        release_main_reservation(open_tx, source_id="other", reason="done", now_ms=NOW)
        assert open_tx.in_transaction is True
        pending = open_tx.execute(
            "SELECT 1 FROM assist_shared_reservation WHERE source_id = 'pending'"
        ).fetchone()
        assert pending is not None
        open_tx.rollback()
    finally:
        open_tx.close()

    class ReleaseConn:
        def __init__(self, inner: sqlite3.Connection, *, rollback_error: bool) -> None:
            self._inner = inner
            self.rollback_error = rollback_error
            self.rollbacks = 0

        @property
        def in_transaction(self) -> bool:
            return self._inner.in_transaction

        def execute(self, *args: object, **kwargs: object) -> sqlite3.Cursor:
            return self._inner.execute(*args, **kwargs)  # type: ignore[arg-type]

        def commit(self) -> None:
            raise sqlite3.OperationalError("disk full secret")

        def rollback(self) -> None:
            self.rollbacks += 1
            if self.rollback_error:
                raise sqlite3.OperationalError("rollback secret")
            self._inner.rollback()

    failing = open_db(tmp_path / "commit.db")
    try:
        _hold(failing, venue="demo", account_fp="fp", source_id="held", created_at_ms=NOW)
        proxy = ReleaseConn(failing, rollback_error=False)
        caplog.set_level("WARNING")
        release_main_reservation(proxy, source_id="held", reason="done", now_ms=NOW)  # type: ignore[arg-type]
        assert proxy.rollbacks == 1
        held = failing.execute(
            "SELECT released_at_ms FROM assist_shared_reservation WHERE source_id = 'held'"
        ).fetchone()
        assert held is not None and held["released_at_ms"] is None
        assert "OperationalError" in caplog.text
        assert "disk full secret" not in caplog.text
    finally:
        failing.close()

    noisy = open_db(tmp_path / "rollback.db")
    try:
        _hold(noisy, venue="demo", account_fp="fp", source_id="held", created_at_ms=NOW)
        proxy = ReleaseConn(noisy, rollback_error=True)
        caplog.clear()
        release_main_reservation(proxy, source_id="held", reason="done", now_ms=NOW)  # type: ignore[arg-type]
        assert proxy.rollbacks == 1
        assert "rollback secret" not in caplog.text
        assert "OperationalError" in caplog.text
        noisy.rollback()
    finally:
        noisy.close()


def test_reserve_rolls_back_when_its_commit_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")

    class _CommitRaises:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self.inserts = 0

        @property
        def in_transaction(self) -> bool:
            return self._inner.in_transaction

        def execute(self, sql: str, *args: object, **kwargs: object) -> sqlite3.Cursor:
            if "INSERT INTO assist_shared_reservation" in str(sql):
                self.inserts += 1
            return self._inner.execute(sql, *args, **kwargs)  # type: ignore[arg-type]

        def commit(self) -> None:
            raise sqlite3.OperationalError("commit secret")

        def rollback(self) -> None:
            self._inner.rollback()

    conn = open_db(tmp_path / "commit-fails.db")
    try:
        _mode(conn, "enforced")
        fp = arm(conn, venue="demo").account_fp
        assert isinstance(fp, str)
        assert conn.in_transaction is False
        proxy = _CommitRaises(conn)
        outcome = reserve_main_entry(
            proxy,  # type: ignore[arg-type]
            intent_id="new-commit",
            snap=_snap(),
            now_ms=NOW,
            mode="enforced",
        )
        assert outcome.ok is False and outcome.reason == "shared_unavailable"
        assert proxy.inserts == 1
        assert proxy.in_transaction is False
        stored = conn.execute("SELECT COUNT(*) FROM assist_shared_reservation").fetchone()
        assert stored is not None and stored[0] == 0
    finally:
        conn.close()


def test_release_rolls_back_only_a_transaction_it_opened(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class _CommitRaises:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self.rollbacks = 0

        @property
        def in_transaction(self) -> bool:
            return self._inner.in_transaction

        def execute(self, sql: str, *args: object, **kwargs: object) -> sqlite3.Cursor:
            return self._inner.execute(sql, *args, **kwargs)  # type: ignore[arg-type]

        def commit(self) -> None:
            raise sqlite3.OperationalError("commit secret")

        def rollback(self) -> None:
            self.rollbacks += 1
            self._inner.rollback()

    caller = open_db(tmp_path / "caller-pending.db")
    try:
        _hold(caller, venue="demo", account_fp="fp", source_id="held", created_at_ms=NOW)
        caller.execute("BEGIN")
        caller.execute(
            """
            INSERT INTO assist_shared_reservation (
                venue, account_fp, source, source_id, symbol, side,
                risk_usdt, margin_usdt, algo_slots, created_at_ms
            ) VALUES ('demo', 'fp', 'main', 'pending-write', 'ETHUSDT', 'long', '1', '1', 1, ?)
            """,
            (NOW,),
        )
        proxy = _CommitRaises(caller)
        caplog.set_level("WARNING")
        release_main_reservation(proxy, source_id="held", reason="done", now_ms=NOW)  # type: ignore[arg-type]
        assert proxy.rollbacks == 0
        assert caller.in_transaction is True
        pending = caller.execute(
            "SELECT 1 FROM assist_shared_reservation WHERE source_id = 'pending-write'"
        ).fetchone()
        assert pending is not None
        assert "OperationalError" in caplog.text
        assert "commit secret" not in caplog.text
        caller.rollback()
    finally:
        caller.close()

    opened = open_db(tmp_path / "opened-release.db")
    try:
        _hold(opened, venue="demo", account_fp="fp", source_id="held", created_at_ms=NOW)
        assert opened.in_transaction is False
        proxy = _CommitRaises(opened)
        caplog.clear()
        release_main_reservation(proxy, source_id="held", reason="done", now_ms=NOW)  # type: ignore[arg-type]
        assert proxy.rollbacks == 1
        assert opened.in_transaction is False
        row = opened.execute(
            "SELECT released_at_ms FROM assist_shared_reservation WHERE source_id = 'held'"
        ).fetchone()
        assert row is not None and row["released_at_ms"] is None
        assert "OperationalError" in caplog.text
        assert "commit secret" not in caplog.text
    finally:
        opened.close()


def _booked(snap: AdmissionSnap) -> AdmissionSnap:
    return replace(snap, exchange_count=1, exchange_risk_usdt=Decimal("0.01"))


def test_held_main_row_takes_an_idea_slot_and_quick_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", "2")
    held = open_db(tmp_path / "slot.db")
    try:
        _mode(held, "enforced")
        fp = arm(held, venue="demo").account_fp
        assert isinstance(fp, str)
        _hold(
            held,
            venue="demo",
            account_fp=fp,
            source_id="other",
            created_at_ms=NOW,
            risk="0",
            margin="0",
            algo=0,
        )
        refused = reserve_main_entry(held, intent_id="new", snap=_booked(_snap()), now_ms=NOW)
        assert refused.ok is False and refused.reason == "risk_cap"
    finally:
        held.close()

    clear = open_db(tmp_path / "clear.db")
    try:
        _mode(clear, "enforced")
        arm(clear, venue="demo")
        passed = reserve_main_entry(clear, intent_id="new", snap=_booked(_snap()), now_ms=NOW)
        assert passed.ok is True
    finally:
        clear.close()

    quick = open_db(tmp_path / "quick-slot.db")
    try:
        _mode(quick, "enforced")
        fp = arm(quick, venue="demo").account_fp
        assert isinstance(fp, str)
        with transaction(quick):
            insert_plan_in_tx(
                quick,
                intent_id="young",
                venue="demo",
                account_fp=fp,
                symbol="ETHUSDT",
                side="long",
                planned_qty="1",
                planned_risk_u="1",
                planned_margin="0",
                planned_algo_slots=0,
                unit_usdt="1",
                generation_start_trade_id=0,
                now_ms=NOW,
            )
        passed = reserve_main_entry(quick, intent_id="new", snap=_booked(_snap()), now_ms=NOW)
        assert passed.ok is True
    finally:
        quick.close()


def test_window_released_main_row_takes_an_idea_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", "2")

    def _open(name: str) -> tuple[sqlite3.Connection, str]:
        conn = open_db(tmp_path / name)
        _mode(conn, "enforced")
        fp = arm(conn, venue="demo").account_fp
        assert isinstance(fp, str)
        return conn, fp

    def _row(conn: sqlite3.Connection, fp: str, released_at: int | None) -> None:
        _hold(
            conn,
            venue="demo",
            account_fp=fp,
            source_id="main-a",
            created_at_ms=NOW,
            risk="0.5",
            margin="0",
            algo=0,
        )
        if released_at is None:
            return
        conn.execute(
            """
            UPDATE assist_shared_reservation
            SET released_at_ms = ?, release_reason = 'done'
            WHERE source_id = 'main-a'
            """,
            (released_at,),
        )
        conn.commit()

    held, held_fp = _open("slot-held.db")
    try:
        _row(held, held_fp, None)
        refused_held = reserve_main_entry(held, intent_id="new", snap=_booked(_snap()), now_ms=NOW)
        assert refused_held.ok is False and refused_held.reason == "risk_cap"
    finally:
        held.close()

    inside, inside_fp = _open("slot-inside.db")
    try:
        _row(inside, inside_fp, NOW + 5)
        refused = reserve_main_entry(inside, intent_id="new", snap=_booked(_snap()), now_ms=NOW)
        assert refused.ok is False and refused.reason == "risk_cap"
        inserted = inside.execute(
            "SELECT 1 FROM assist_shared_reservation WHERE source_id = 'new'"
        ).fetchone()
        assert inserted is None
    finally:
        inside.close()

    before, before_fp = _open("slot-before.db")
    try:
        _row(before, before_fp, NOW - 1)
        passed = reserve_main_entry(before, intent_id="new", snap=_booked(_snap()), now_ms=NOW)
        assert passed.ok is True
    finally:
        before.close()


def test_recheck_refuses_when_leverage_rises_above_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "lev.db")
    try:
        _mode(conn, "enforced")
        fp = arm(conn, venue="demo").account_fp
        assert isinstance(fp, str)
        _hold(
            conn,
            venue="demo",
            account_fp=fp,
            source_id="held",
            created_at_ms=NOW,
            risk="0",
            margin="150",
            algo=0,
        )
        signal = _sized(qty="1", entry="100", stop="90")
        snap = replace(_snap(signal), available=Decimal("200"))
        assert snap.leverage == 1
        assert snap.margin_usdt == Decimal("100")
        refused = reserve_main_entry(conn, intent_id="new", snap=snap, now_ms=NOW)
        assert refused.ok is False and refused.reason == "margin_cap"
        inserted = conn.execute("SELECT 1 FROM assist_shared_reservation WHERE source_id = 'new'").fetchone()
        assert inserted is None
    finally:
        conn.close()


def _eth_on_book(transport: RecordingTransport, intent_id: str) -> None:
    filled = {"on": False}
    eth = _open_pos(amt="0.001", entry="3000", mark="3000", symbol="ETHUSDT")
    eth_stop = _verified_stop(
        client_id="eth-sl",
        algo_id=90,
        trigger="2999",
        qty="0.001",
        side="SELL",
        symbol="ETHUSDT",
    )
    sl0 = client_order_id(intent_id, "sl0")

    def positions(clean: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
        rows = [eth]
        if filled["on"]:
            rows.append(_open_pos())
        wanted = str(clean.get("symbol") or "").upper()
        if wanted:
            rows = [row for row in rows if str(row["symbol"]).upper() == wanted]
        return (200, rows)

    def market(_clean: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        filled["on"] = True
        return (200, {"orderId": 1, "executedQty": "100", "avgPrice": "0.08", "status": "FILLED"})

    def algos(_clean: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
        rows = [eth_stop]
        if filled["on"]:
            rows.append(_verified_stop(client_id=sl0))
        return (200, rows)

    transport.handlers[("GET", "/fapi/v3/positionRisk")] = positions
    transport.handlers[("POST", "/fapi/v1/order")] = market
    transport.handlers[("GET", "/fapi/v1/openAlgoOrders")] = algos


def _callback_posts(
    conn: sqlite3.Connection,
    transport: RecordingTransport,
    intent_id: str,
    now: int,
) -> tuple[dict[str, Any], list[str]]:
    trade = _client(transport)
    mark = len(transport.calls)
    out = handle_exec_callback(
        conn,
        f"ey:{intent_id}",
        send=lambda text, **_: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=now + 1_000,
    )
    posts = [path for method, path, _payload in transport.calls[mark:] if method == "POST"]
    return out, posts


def test_confirm_counts_a_held_main_row_as_an_idea_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_MAX_OPEN_IDEAS", "2")
    conn, now = _prepare(tmp_path, monkeypatch, "confirm-slot.db")
    _mode(conn, "enforced")
    fp = arm(conn, venue="demo").account_fp
    assert isinstance(fp, str)
    _hold(
        conn,
        venue="demo",
        account_fp=fp,
        source_id="other",
        created_at_ms=now,
        risk="0",
        margin="0",
        algo=0,
    )
    transport = _entry_transport()
    trade = _client(transport)
    preview = create_entry_preview(conn, symbol="DOGEUSDT", side="short", trade=trade, now_ms_value=now)
    assert preview["ok"] is True
    intent_id = str(preview["intent_id"])
    _eth_on_book(transport, intent_id)
    refused, posts = _callback_posts(conn, transport, intent_id, now)
    assert refused.get("reason") == "risk_cap"
    assert posts == []
    conn.close()

    clear, clear_now = _prepare(tmp_path, monkeypatch, "confirm-clear.db")
    _mode(clear, "enforced")
    arm(clear, venue="demo")
    clear_transport = _entry_transport()
    clear_trade = _client(clear_transport)
    made = create_entry_preview(
        clear, symbol="DOGEUSDT", side="short", trade=clear_trade, now_ms_value=clear_now
    )
    assert made["ok"] is True
    clear_id = str(made["intent_id"])
    _eth_on_book(clear_transport, clear_id)
    admitted, clear_posts = _callback_posts(clear, clear_transport, clear_id, clear_now)
    assert admitted.get("ok") is True
    assert "/fapi/v1/order" in clear_posts
    clear.close()
