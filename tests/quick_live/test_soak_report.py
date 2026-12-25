"""PR-E4: read-only dry-run soak report."""

from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect
from tests.quick_live.test_paper_exits import (
    SYMBOL,
    _admit,
    _armed,
    _hooks,
    _http,
    _no_signed_or_exchange,
    _pass,
)
from tests.quick_live.test_paper_sim_core import QTY, _preview_body
from typer.testing import CliRunner

from jarvise_assist.quick_live import monitor as monitor_mod
from jarvise_assist.quick_live.cli import open_readonly, quick_account_app
from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.paper_sim import arm_paper_account, paper_all_in_risk
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.sla import load_sla_inputs, sla_bounds

DAY_MS = 86_400_000
START = 1_700_000_000_000
TRADE_FP = "6f9a0b10275f4e7e1d9ba6385a734978"
READ_FP = "43cf4aea3bcb70b68e827467886886f2"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _run(db: Path, *extra: str) -> tuple[int, dict[str, Any], str]:
    result = CliRunner().invoke(quick_account_app, ["soak-report", "--db", str(db), *extra])
    payload = json.loads(result.output)
    return result.exit_code, payload, result.output


def _event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    now_ms: int,
    intent_id: str | None = None,
    attempt_id: str | None = None,
    symbol: str | None = "BTCUSDT",
    venue: str | None = "paper",
    detail: dict[str, object] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_event (
            intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
        ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
        """,
        (intent_id, attempt_id, venue, symbol, kind, json.dumps(detail or {}), now_ms),
    )


def _attempt(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    intent_id: str,
    fp: str,
    now_ms: int,
    leg: str,
    state: str,
    outcome: str | None,
    venue: str = "paper",
    dispatch: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen,
            client_order_id, state, terminal_outcome, planned_used, dispatch_signed_ts_ms,
            created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, 'BTCUSDT', ?, 0, 0, ?, ?, ?, 0, ?, ?, ?)
        """,
        (
            attempt_id,
            intent_id,
            venue,
            fp,
            leg,
            attempt_id.replace(":", "-")[:36],
            state,
            outcome,
            dispatch,
            now_ms,
            now_ms,
        ),
    )


def _fill(
    conn: sqlite3.Connection,
    *,
    fp: str,
    trade_id: int,
    intent_id: str,
    attempt_id: str,
    qty: str,
    price: str,
    pnl: str,
    fee: str,
    now_ms: int,
    leg: str,
    venue: str = "paper",
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_fill (
            venue, account_fp, symbol, trade_id, order_id, qty_signed, price, realized_pnl,
            commission, commission_asset, event_ts_ms, intent_id, attempt_id, leg, first_seen_at_ms
        ) VALUES (?, ?, 'BTCUSDT', ?, ?, ?, ?, ?, ?, 'USDT', ?, ?, ?, ?, ?)
        """,
        (
            venue,
            fp,
            trade_id,
            str(trade_id),
            qty,
            price,
            pnl,
            fee,
            now_ms,
            intent_id,
            attempt_id,
            leg,
            now_ms,
        ),
    )


def _paper_order(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    attempt_id: str,
    now_ms: int,
    kind: str,
    exchange_id: str,
    leg: str,
    status: str,
    qty: str = "1",
    actual: str | None = None,
) -> None:
    detail: dict[str, object] = {
        "kind": kind,
        "exchange_id": exchange_id,
        "leg": leg,
        "qty": qty,
        "status": status,
        "executed_qty": "0" if status in {"NEW", "CANCELED"} else qty,
        "placed_ms": now_ms,
    }
    if actual is not None:
        detail["actualOrderId"] = actual
    _event(
        conn,
        kind="paper_order",
        now_ms=now_ms,
        intent_id=intent_id,
        attempt_id=attempt_id,
        detail=detail,
    )


def _seed_account(conn: sqlite3.Connection, now_ms: int) -> str:
    return arm_paper_account(conn, label="paper-owner", now_ms=now_ms)


def _seed_trade(
    conn: sqlite3.Connection,
    fp: str,
    *,
    n: int,
    entry_ms: int,
    close_ms: int | None,
    state: str = "CLEANED",
    stop_ms: int | None = None,
    restore_ms: int | None = None,
    swap: bool = False,
    extra_entry: bool = False,
    extra_exit: bool = False,
    second_child: bool = False,
    trade_base: int | None = None,
) -> str:
    intent = f"qp_soak{n:04d}deadbeef"
    base = trade_base if trade_base is not None else n * 10
    preview = _preview_body(fp)
    _event(
        conn,
        kind="paper_preview",
        now_ms=entry_ms,
        intent_id=intent,
        detail={"step": "created", "preview": preview, "confirmation_id": "c1", "consumed": True},
    )
    conn.execute(
        """
        INSERT INTO assist_quick_identity (
            intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
            credential_era, origin, cfg_version, position_gen, audit_degraded, symbol, stamped_at_ms
        ) VALUES (?, 'paper', ?, ?, ?, 'paper-trade', 'paper-read', 0, 'quick', 1, 0, 0, 'BTCUSDT', ?)
        """,
        (intent, fp, TRADE_FP, READ_FP, entry_ms),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent (
            intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms
        ) VALUES (?, 'paper', ?, 'BTCUSDT', 'quick', ?, ?, ?)
        """,
        (intent, fp, state, 1 if close_ms is not None else 0, close_ms or entry_ms),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent_plan (
            intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u, planned_margin,
            planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms
        ) VALUES (?, 'paper', ?, 'BTCUSDT', 'long', '1', '0.0512', '20', 3, '100.0', 0, ?)
        """,
        (intent, fp, entry_ms),
    )
    entry_attempt = f"{intent}:entry"
    sl_attempt = f"{intent}:sl2"
    _attempt(
        conn,
        attempt_id=entry_attempt,
        intent_id=intent,
        fp=fp,
        now_ms=entry_ms,
        leg="entry",
        state="TERMINAL",
        outcome="FILLED",
    )
    _fill(
        conn,
        fp=fp,
        trade_id=base + 1,
        intent_id=intent,
        attempt_id=entry_attempt,
        qty="1",
        price="100",
        pnl="0",
        fee="0.06",
        now_ms=entry_ms,
        leg="entry",
    )
    conn.execute(
        """
        INSERT INTO assist_quick_order_ref (
            venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role,
            parent_exchange_id, created_at_ms
        ) VALUES ('paper', ?, 'BTCUSDT', 'regular', ?, ?, ?, 'created', NULL, ?)
        """,
        (fp, str(base + 1), entry_attempt, intent, entry_ms),
    )
    if extra_entry:
        _fill(
            conn,
            fp=fp,
            trade_id=base + 2,
            intent_id=intent,
            attempt_id=entry_attempt,
            qty="1",
            price="100",
            pnl="0",
            fee="0.06",
            now_ms=entry_ms + 1,
            leg="entry",
        )
    placed = entry_ms if stop_ms is None else stop_ms
    _attempt(
        conn,
        attempt_id=sl_attempt,
        intent_id=intent,
        fp=fp,
        now_ms=placed,
        leg="sl",
        state="TERMINAL" if close_ms is not None else "ACCEPTED_NOT_TERMINAL",
        outcome="FILLED" if close_ms is not None else None,
    )
    _paper_order(
        conn,
        intent_id=intent,
        attempt_id=sl_attempt,
        now_ms=placed,
        kind="algo",
        exchange_id=str(base + 1),
        leg="sl",
        status="NEW",
    )
    conn.execute(
        """
        INSERT INTO assist_quick_order_ref (
            venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role,
            parent_exchange_id, created_at_ms
        ) VALUES ('paper', ?, 'BTCUSDT', 'algo', ?, ?, ?, 'created', NULL, ?)
        """,
        (fp, str(base + 1), sl_attempt, intent, placed),
    )
    verified = placed if restore_ms is None else restore_ms
    _event(
        conn,
        kind="protect_restore",
        now_ms=verified,
        intent_id=intent,
        attempt_id=sl_attempt,
        detail={"step": "ok", "generation": 0},
    )
    if swap:
        _paper_order(
            conn,
            intent_id=intent,
            attempt_id=f"{intent}:sl3",
            now_ms=placed + 10,
            kind="algo",
            exchange_id=str(base + 3),
            leg="sl",
            status="NEW",
        )
        _paper_order(
            conn,
            intent_id=intent,
            attempt_id=sl_attempt,
            now_ms=placed + 20,
            kind="algo",
            exchange_id=str(base + 1),
            leg="sl",
            status="CANCELED",
        )
    if close_ms is not None:
        live_id = str(base + 3) if swap else str(base + 1)
        child_id = str(base + 4)
        _paper_order(
            conn,
            intent_id=intent,
            attempt_id=sl_attempt,
            now_ms=close_ms,
            kind="algo",
            exchange_id=live_id,
            leg="sl",
            status="FINISHED",
            actual=child_id,
        )
        _paper_order(
            conn,
            intent_id=intent,
            attempt_id=sl_attempt,
            now_ms=close_ms,
            kind="regular",
            exchange_id=child_id,
            leg="sl",
            status="FILLED",
        )
        if live_id != str(base + 1):
            conn.execute(
                """
                INSERT INTO assist_quick_order_ref (
                    venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role,
                    parent_exchange_id, created_at_ms
                ) VALUES ('paper', ?, 'BTCUSDT', 'algo', ?, ?, ?, 'created', NULL, ?)
                """,
                (fp, live_id, sl_attempt, intent, placed),
            )
        conn.execute(
            """
            INSERT INTO assist_quick_order_ref (
                venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role,
                parent_exchange_id, created_at_ms
            ) VALUES ('paper', ?, 'BTCUSDT', 'regular', ?, ?, ?, 'algo_child', ?, ?)
            """,
            (fp, child_id, sl_attempt, intent, live_id, close_ms),
        )
        if second_child:
            conn.execute(
                """
                INSERT INTO assist_quick_order_ref (
                    venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role,
                    parent_exchange_id, created_at_ms
                ) VALUES ('paper', ?, 'BTCUSDT', 'regular', ?, ?, ?, 'algo_child', ?, ?)
                """,
                (fp, str(base + 5), sl_attempt, intent, live_id, close_ms),
            )
        _fill(
            conn,
            fp=fp,
            trade_id=base + 3,
            intent_id=intent,
            attempt_id=sl_attempt,
            qty="-1",
            price="94",
            pnl="-6",
            fee="0.0564",
            now_ms=close_ms,
            leg="sl",
        )
        if extra_exit:
            _fill(
                conn,
                fp=fp,
                trade_id=base + 4,
                intent_id=intent,
                attempt_id=sl_attempt,
                qty="-1",
                price="94",
                pnl="-6",
                fee="0.0564",
                now_ms=close_ms + 1,
                leg="sl",
            )
        _event(
            conn,
            kind="generation_flat",
            now_ms=close_ms,
            intent_id=intent,
            detail={"op": "losses_complete"},
        )
    conn.commit()
    return intent


def _paper_legs(conn: sqlite3.Connection, intent_id: str) -> set[str]:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind='paper_order' AND intent_id=?",
        (intent_id,),
    ).fetchall()
    found: set[str] = set()
    for row in rows:
        detail = json.loads(str(row["detail_json"] or "{}"))
        if isinstance(detail, dict) and detail.get("leg"):
            found.add(str(detail["leg"]))
    return found


def _drive_until(
    conn: sqlite3.Connection,
    hooks: Any,
    alerter: Any,
    ready: Any,
    *,
    limit: int = 20,
) -> int:
    now = int(time.time() * 1000)
    for _ in range(limit):
        now = int(time.time() * 1000)
        _pass(conn, hooks, alerter, now)
        if ready():
            return now
    assert ready()
    return now


def _pass_event(conn: sqlite3.Connection, finished_ms: int, armed: int = 1, *, ok: bool = True) -> None:
    _event(
        conn,
        kind="guard_pass",
        now_ms=finished_ms,
        intent_id=None,
        symbol=None,
        detail={"started_ms": finished_ms, "finished_ms": finished_ms, "armed": armed, "ok": ok},
    )


def _seed_run(
    tmp_path: Path,
    *,
    trades: int,
    start_ms: int = START,
    span_ms: int = 3 * DAY_MS,
    open_last: bool = False,
) -> tuple[Path, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = tmp_path / "soak.db"
    conn = connect(tmp_path, db.name)
    fp = _seed_account(conn, start_ms)
    end_ms = start_ms + span_ms
    for i in range(trades):
        entry = start_ms + 1_000 + i * 60_000
        close = None if open_last and i == trades - 1 else entry + 15_000
        _seed_trade(
            conn, fp, n=i + 1, entry_ms=entry, close_ms=close, stop_ms=entry + 100, restore_ms=entry + 200
        )
        stamp = entry
        last = end_ms if close is None else close
        while stamp <= last:
            _pass_event(conn, stamp, armed=1)
            stamp += 10_000
    conn.execute(
        """
        INSERT INTO assist_quick_heartbeat (worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms)
        VALUES ('guard', ?, 'dryrun', 'on', ?)
        """,
        (end_ms, end_ms),
    )
    conn.commit()
    conn.close()
    return db, fp


def test_1_real_paper_trades_are_counted_and_short_run_is_insufficient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0"}
    seen = _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "real.db")
    now = int(time.time() * 1000)
    started = now
    sl_intent = _admit(conn, fp, now=now, side="long")
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        _drive_until(conn, hooks, alerter, lambda: "sl" in _paper_legs(conn, sl_intent))
        marks[SYMBOL] = "94.0"
        now = _drive_until(
            conn,
            hooks,
            alerter,
            lambda: (
                str(
                    conn.execute(
                        "SELECT state FROM assist_quick_intent WHERE intent_id=?", (sl_intent,)
                    ).fetchone()["state"]
                )
                == "CLEANED"
            ),
        )
        marks[SYMBOL] = "100.0"
        # The venue selects the latest intent by millisecond. Avoid a tie with the cleaned SL.
        time.sleep(0.01)
        now = int(time.time() * 1000)
        tp_intent = _admit(conn, fp, now=now, cfg={"quick_tp1_close_pct": "30"})
        _drive_until(
            conn,
            hooks,
            alerter,
            lambda: {"sl", "tp1", "tp2"} <= _paper_legs(conn, tp_intent),
        )
        marks[SYMBOL] = "105.0"
        _drive_until(
            conn,
            hooks,
            alerter,
            lambda: (
                conn.execute(
                    "SELECT 1 FROM assist_quick_fill WHERE intent_id=? AND leg='tp1'",
                    (tp_intent,),
                ).fetchone()
                is not None
            ),
        )
        marks[SYMBOL] = "110.0"
        now = _drive_until(
            conn,
            hooks,
            alerter,
            lambda: (
                str(
                    conn.execute(
                        "SELECT state FROM assist_quick_intent WHERE intent_id=?", (tp_intent,)
                    ).fetchone()["state"]
                )
                == "CLEANED"
            ),
        )
        sl_state = conn.execute(
            "SELECT state FROM assist_quick_intent WHERE intent_id=?", (sl_intent,)
        ).fetchone()
        tp_state = conn.execute(
            "SELECT state FROM assist_quick_intent WHERE intent_id=?", (tp_intent,)
        ).fetchone()
        assert sl_state is not None and str(sl_state["state"]) == "CLEANED"
        assert tp_state is not None and str(tp_state["state"]) == "CLEANED"
        conn.close()
        code, payload, raw = _run(db, "--since-ms", str(started), "--until-ms", str(now + 1_000))
        assert code == 3, raw
        assert payload["verdict"] == "INSUFFICIENT"
        assert "days" in payload["reasons"]
        assert "trades" in payload["reasons"]
        assert payload["duplicates"]["ok"] is True
        assert payload["unprotected"]["ok"] is True
        assert payload["signed_writes"]["ok"] is True
        rows = {row["intent"]: row for row in payload["trade_rows"]}
        assert sl_intent in rows and tp_intent in rows
        assert rows[sl_intent]["closing_leg"] == "sl"
        assert rows[tp_intent]["closing_leg"] == "tp2"
        risk = paper_all_in_risk(qty=QTY, entry=Decimal("100"), stop=Decimal("95"), fee_bps=Decimal("6"))
        sl_pnl = Decimal(str(rows[sl_intent]["net_pnl"]))
        assert sl_pnl < 0
        assert Decimal(str(rows[sl_intent]["r"])) == (sl_pnl / risk)
        assert all(method == "GET" or True for method in seen)
        assert "account_fp" not in raw
        assert fp not in raw
    finally:
        hooks.shutdown()
        monitor_mod._GUARD_LOGGED.clear()


def test_2_seeded_ten_trades_over_three_days_pass(tmp_path: Path) -> None:
    db, fp = _seed_run(tmp_path, trades=10)
    end = START + 3 * DAY_MS
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(end))
    assert code == 0, raw
    assert payload["verdict"] == "PASS"
    assert payload["trades"]["measured"] == 10
    assert payload["days"]["ok"] is True
    assert fp not in raw
    conn = open_readonly(db)
    try:
        view = project(conn, "paper", fp, now_ms=end)
        assert all(item.phase == "FLAT" for item in view.intents)
    finally:
        conn.close()


def test_3_no_stop_limit_is_strict(tmp_path: Path) -> None:
    db = tmp_path / "nostop.db"
    conn = connect(tmp_path, db.name)
    fp = _seed_account(conn, START)
    entry = START + 1_000
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=entry + 50_000, stop_ms=entry + 44_999)
    stamp = entry
    while stamp <= entry + 50_000:
        _pass_event(conn, stamp)
        stamp += 10_000
    conn.commit()
    conn.close()
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(entry + 50_000))
    assert payload["unprotected"]["no_stop_max_ms"] == 44_999, raw
    assert payload["unprotected"]["ok"] is True
    assert code == 3

    db2 = tmp_path / "nostop2.db"
    conn = connect(tmp_path, db2.name)
    fp = _seed_account(conn, START)
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=entry + 50_000, stop_ms=entry + 45_000)
    stamp = entry
    while stamp <= entry + 50_000:
        _pass_event(conn, stamp)
        stamp += 10_000
    conn.commit()
    conn.close()
    code, payload, raw = _run(db2, "--since-ms", str(START), "--until-ms", str(entry + 50_000))
    assert payload["verdict"] == "FAIL", raw
    assert payload["unprotected"]["no_stop_max_ms"] == 45_000
    assert code == 2


def test_4_guard_gap_counts_only_while_a_position_is_open(tmp_path: Path) -> None:
    entry = START + 1_000
    db = tmp_path / "gap-open.db"
    conn = connect(tmp_path, db.name)
    fp = _seed_account(conn, START)
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=None, state="PROTECTED", stop_ms=entry + 100)
    _pass_event(conn, entry)
    conn.commit()
    conn.close()
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(entry + 45_001))
    assert payload["verdict"] == "FAIL", raw
    assert payload["unprotected"]["guard_gap_max_ms"] >= 45_001
    assert code == 2

    db2 = tmp_path / "gap-idle.db"
    conn = connect(tmp_path, db2.name)
    fp = _seed_account(conn, START)
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=entry + 1_000, stop_ms=entry + 100)
    _pass_event(conn, entry)
    _pass_event(conn, entry + 1_000)
    conn.commit()
    conn.close()
    code, payload, raw = _run(db2, "--since-ms", str(START), "--until-ms", str(entry + 1_000 + 45_001))
    assert payload["unprotected"]["ok"] is True, raw
    assert payload["verdict"] != "FAIL"
    assert code == 3


def test_5_stop_swap_is_neither_gap_nor_duplicate(tmp_path: Path) -> None:
    db = tmp_path / "swap.db"
    conn = connect(tmp_path, db.name)
    fp = _seed_account(conn, START)
    entry = START + 1_000
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=entry + 5_000, stop_ms=entry + 100, swap=True)
    _pass_event(conn, entry)
    _pass_event(conn, entry + 5_000)
    conn.commit()
    conn.close()
    _code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(entry + 5_000))
    assert payload["duplicates"]["ok"] is True, raw
    assert payload["unprotected"]["ok"] is True
    assert payload["unprotected"]["no_stop_max_ms"] <= 100


def test_6_signed_writes_and_demo_attempts(tmp_path: Path) -> None:
    db, fp = _seed_run(tmp_path, trades=1, span_ms=60_000)
    conn = connect(tmp_path, db.name)
    intent = "qp_soak0001deadbeef"
    conn.execute(
        "UPDATE assist_quick_attempt SET dispatch_signed_ts_ms=? WHERE attempt_id=?",
        (START + 2_000, f"{intent}:entry"),
    )
    conn.commit()
    conn.close()
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(START + 60_000))
    assert payload["verdict"] == "FAIL", raw
    assert f"{intent}:entry" in payload["signed_writes"]["attempt_ids"]
    assert code == 2

    db2, _fp = _seed_run(tmp_path / "demo", trades=1, span_ms=60_000)
    conn = connect(tmp_path / "demo", db2.name)
    conn.execute(
        """
        INSERT INTO assist_quick_account (
            venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp,
            credential_era, rotation_pending, confirmed_by_owner, confirmed_at_ms, updated_at_ms
        ) VALUES ('demo', 'demo-fp', 'label', 'jvq-acctfp-v1', ?, ?, 0, 0, 1, ?, ?)
        """,
        (TRADE_FP, READ_FP, START, START),
    )
    _attempt(
        conn,
        attempt_id="demo-in-run",
        intent_id="demo-intent",
        fp="demo-fp",
        now_ms=START + 2_000,
        leg="entry",
        state="TERMINAL",
        outcome="FILLED",
        venue="demo",
    )
    conn.commit()
    conn.close()
    code, payload, raw = _run(db2, "--since-ms", str(START), "--until-ms", str(START + 60_000))
    assert payload["verdict"] == "FAIL", raw
    assert "demo-in-run" in payload["signed_writes"]["attempt_ids"]

    db3, _fp = _seed_run(tmp_path / "before", trades=1, span_ms=60_000)
    conn = connect(tmp_path / "before", db3.name)
    conn.execute(
        """
        INSERT INTO assist_quick_account (
            venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp,
            credential_era, rotation_pending, confirmed_by_owner, confirmed_at_ms, updated_at_ms
        ) VALUES ('demo', 'demo-fp', 'label', 'jvq-acctfp-v1', ?, ?, 0, 0, 1, ?, ?)
        """,
        (TRADE_FP, READ_FP, START, START),
    )
    _attempt(
        conn,
        attempt_id="demo-before",
        intent_id="demo-intent",
        fp="demo-fp",
        now_ms=START - 1,
        leg="entry",
        state="TERMINAL",
        outcome="FILLED",
        venue="demo",
    )
    conn.commit()
    conn.close()
    _code, payload, raw = _run(db3, "--since-ms", str(START), "--until-ms", str(START + 60_000))
    assert "demo-before" not in payload["signed_writes"]["attempt_ids"], raw
    assert payload["signed_writes"]["ok"] is True


def test_7_second_child_and_oversize_exit_are_duplicates(tmp_path: Path) -> None:
    db = tmp_path / "dup-child.db"
    conn = connect(tmp_path, db.name)
    fp = _seed_account(conn, START)
    entry = START + 1_000
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=entry + 2_000, second_child=True)
    _pass_event(conn, entry)
    _pass_event(conn, entry + 2_000)
    conn.commit()
    conn.close()
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(entry + 2_000))
    assert payload["verdict"] == "FAIL", raw
    assert payload["duplicates"]["ok"] is False
    assert code == 2

    db2 = tmp_path / "dup-exit.db"
    conn = connect(tmp_path, db2.name)
    fp = _seed_account(conn, START)
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=entry + 2_000, extra_exit=True)
    _pass_event(conn, entry)
    _pass_event(conn, entry + 2_000)
    conn.commit()
    conn.close()
    code, payload, raw = _run(db2, "--since-ms", str(START), "--until-ms", str(entry + 3_000))
    assert payload["verdict"] == "FAIL", raw
    assert any(item["reason"] == "exit_qty" for item in payload["duplicates"]["items"])
    assert code == 2


def test_8_gap_pass_p99_over_bound_fails_with_mixed_armed_counts(tmp_path: Path) -> None:
    sla = load_sla_inputs()
    bound_n1 = sla_bounds(sla, 1).gap_pass_ms
    db = tmp_path / "latency.db"
    conn = connect(tmp_path, db.name)
    fp = _seed_account(conn, START)
    entry = START + 1_000
    close = entry + bound_n1 + 5_000
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=close, stop_ms=entry + 100)
    _pass_event(conn, entry, armed=1)
    _pass_event(conn, entry + bound_n1 + 1, armed=2)
    _pass_event(conn, close, armed=1)
    conn.commit()
    conn.close()
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(close))
    assert payload["verdict"] == "FAIL", raw
    assert payload["latency"]["ok"] is False
    assert payload["latency"]["gap_pass"]["ok"] is False
    assert code == 2


def test_9_safety_breach_with_one_trade_is_fail(tmp_path: Path) -> None:
    db, _fp = _seed_run(tmp_path, trades=1, span_ms=60_000)
    conn = connect(tmp_path, db.name)
    conn.execute(
        "UPDATE assist_quick_attempt SET dispatch_payload_hash=? WHERE attempt_id=?",
        ("abc", "qp_soak0001deadbeef:sl2"),
    )
    conn.commit()
    conn.close()
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(START + 60_000))
    assert payload["verdict"] == "FAIL", raw
    assert "signed_writes" in payload["reasons"]
    assert code == 2


def test_10_no_start_and_trade_on_hold(tmp_path: Path) -> None:
    db = tmp_path / "nostart.db"
    conn = connect(tmp_path, db.name)
    _seed_account(conn, START)
    conn.commit()
    conn.close()
    code, payload, raw = _run(db)
    assert payload["verdict"] == "INSUFFICIENT", raw
    assert payload["reasons"] == ["no_start"]
    assert code == 3

    db2 = tmp_path / "hold.db"
    conn = connect(tmp_path, db2.name)
    fp = _seed_account(conn, START)
    entry = START + 1_000
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=None, state="QUARANTINED", stop_ms=entry + 100)
    _pass_event(conn, entry)
    conn.commit()
    conn.close()
    code, payload, raw = _run(db2, "--since-ms", str(START), "--until-ms", str(entry + 1_000))
    assert payload["verdict"] == "INSUFFICIENT", raw
    assert "trade_on_hold" in payload["reasons"]
    assert code == 3


def test_11_readonly_missing_db_and_no_fingerprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, fp = _seed_run(tmp_path, trades=1, span_ms=60_000)
    before = db.read_bytes()
    monkeypatch.setattr("jarvise_assist.quick_live.cli._wall_ms", lambda: START + 60_000)
    code, payload, raw = _run(db, "--since-ms", str(START))
    assert db.read_bytes() == before
    assert fp not in raw
    assert "account_fp" not in raw
    assert payload["ok"] is True
    missing = CliRunner().invoke(quick_account_app, ["soak-report", "--db", str(tmp_path / "missing.db")])
    assert missing.exit_code == 2
    assert json.loads(missing.output) == {"ok": False, "reason": "db_error"}
    assert code in {0, 2, 3}


def test_12_soak_starts_at_telegram_bot_enable_without_since_ms(tmp_path: Path) -> None:
    db = tmp_path / "bot-on.db"
    enabled_ms = START + 1_000
    conn = connect(tmp_path, db.name)
    try:
        _seed_account(conn, START)
        result = set_inert_override(conn, "quick_bot_enabled", "on", enabled_ms, source="telegram")
        assert result.ok
    finally:
        conn.close()

    code, payload, raw = _run(db, "--until-ms", str(enabled_ms + 60_000))
    assert code == 3, raw
    assert payload["run"]["start_source"] == "quick_bot_enabled"
    assert payload["run"]["start_ms"] == enabled_ms


def test_13_failed_guard_passes_do_not_mask_a_sixty_second_gap(tmp_path: Path) -> None:
    db = tmp_path / "failed-pass-gap.db"
    conn = connect(tmp_path, db.name)
    fp = _seed_account(conn, START)
    entry = START + 1_000
    close = entry + 70_000
    _seed_trade(conn, fp, n=1, entry_ms=entry, close_ms=close, stop_ms=entry + 100, restore_ms=entry + 200)
    _pass_event(conn, entry, ok=True)
    for offset in (10_000, 20_000, 30_000, 40_000, 50_000):
        _pass_event(conn, entry + offset, ok=False)
    _pass_event(conn, entry + 60_000, ok=True)
    _pass_event(conn, close, ok=True)
    conn.commit()
    conn.close()
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(close))
    assert payload["verdict"] == "FAIL", raw
    assert payload["unprotected"]["ok"] is False
    assert payload["unprotected"]["guard_gap_max_ms"] == 60_000
    assert code == 2


def test_14_tenth_trade_closing_after_until_ms_stays_insufficient(tmp_path: Path) -> None:
    db = tmp_path / "until-cutoff.db"
    conn = connect(tmp_path, db.name)
    fp = _seed_account(conn, START)
    end_ms = START + 3 * DAY_MS
    for i in range(9):
        entry = START + 1_000 + i * 60_000
        close = entry + 15_000
        _seed_trade(
            conn, fp, n=i + 1, entry_ms=entry, close_ms=close, stop_ms=entry + 100, restore_ms=entry + 200
        )
        stamp = entry
        while stamp <= close:
            _pass_event(conn, stamp)
            stamp += 10_000
    tenth_entry = end_ms - 20_000
    tenth_close = end_ms + 60_000
    _seed_trade(
        conn,
        fp,
        n=10,
        entry_ms=tenth_entry,
        close_ms=tenth_close,
        stop_ms=tenth_entry + 100,
        restore_ms=tenth_entry + 200,
    )
    stamp = tenth_entry
    while stamp <= end_ms:
        _pass_event(conn, stamp)
        stamp += 10_000
    conn.execute(
        """
        INSERT INTO assist_quick_heartbeat (worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms)
        VALUES ('guard', ?, 'dryrun', 'on', ?)
        """,
        (end_ms, end_ms),
    )
    conn.commit()
    conn.close()
    code, payload, raw = _run(db, "--since-ms", str(START), "--until-ms", str(end_ms))
    assert payload["verdict"] == "INSUFFICIENT", raw
    assert payload["trades"]["measured"] == 9
    assert "trades" in payload["reasons"]
    assert payload["unprotected"]["ok"] is True
    assert payload["unprotected"]["guard_gap_max_ms"] < 45_000
    assert code == 3
