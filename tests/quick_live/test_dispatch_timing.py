"""Close/trim checkpoint-to-dispatch timing evidence (PR-E0). No socket."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import INTENT, PAPER, SYMBOL, VENUE, make_ctx
from tests.quick_live.support import attempt, connect
from tests.quick_live.test_dispatch import _ready
from tests.quick_live.test_protect import Rig
from typer.testing import CliRunner

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live import protect_core
from jarvise_assist.quick_live.client import PaperAdapter
from jarvise_assist.quick_live.fence import OutcomeView, load_fence_settings
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_contract import Op
from jarvise_assist.quick_live.protect_core import WriteResult, leg_ids, send_write, take_checkpoint
from jarvise_assist.quick_live.protect_manage import PlanData, _postfill_trim, load_manage_settings
from jarvise_assist.quick_live.repo import run_fenced_dispatch


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = Rig(tmp_path, monkeypatch)
    yield made
    made.close()


def _close_call(client: str, qty: Decimal):
    def call(writer: Any, dispatch: Any) -> dict[str, Any]:
        if dispatch is None:
            return writer.market_order(
                symbol=SYMBOL, side="SELL", qty=qty, reduce_only=True, client_id=client
            )
        return writer.market_order(
            symbol=SYMBOL,
            side="SELL",
            qty=qty,
            reduce_only=True,
            client_id=client,
            dispatch=dispatch,
        )

    return call


def _timing_events(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind='protect_contract' ORDER BY id"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        detail = json.loads(str(row["detail_json"]))
        if detail.get("step") == "dispatch_timing":
            out.append(detail)
    return out


def _stale_events(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind='protect_contract' ORDER BY id"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        detail = json.loads(str(row["detail_json"]))
        if detail.get("step") == "stale_task":
            out.append(detail)
    return out


def _kind_steps(conn: Any, kind: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind=? ORDER BY id", (kind,)
    ).fetchall()
    return [json.loads(str(row["detail_json"])) for row in rows]


def _send_counted(conn: Any, fp: str, clock: Any, spec: Any, view: OutcomeView) -> tuple[Any, list[bytes]]:
    calls: list[bytes] = []

    def sender(body: bytes) -> OutcomeView:
        calls.append(body)
        assert body.startswith(b"signed:")
        return view

    result = run_fenced_dispatch(
        conn,
        spec,
        build=lambda: b"body",
        signer=lambda body: b"signed:" + body,
        sender=sender,
        signed_ts_ms=clock.wall,
        recv_window_ms=5000,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    return result, calls


def _paper_ctx(rig: Rig) -> Any:
    return make_ctx(
        rig.conn,
        rig.fp,
        rig.world,
        rig.clock,
        rig.texts,
        route=PAPER,
        writer=PaperAdapter(rig.world),
    )


def _close_once(rig: Rig) -> WriteResult:
    ctx = rig.ctx
    cp = take_checkpoint(ctx)
    attempt_id, client = leg_ids(INTENT, "c", 1)
    return send_write(
        ctx,
        op=Op.CLOSE,
        cp=cp,
        qty=cp.bot_qty,
        target=None,
        leg="close",
        leg_gen=1,
        attempt_id=attempt_id,
        client_id=client,
        call=_close_call(client, cp.bot_qty),
    )


def test_r1_stale_checkpoint_close_records_fence_timing(rig: Rig) -> None:
    ctx = rig.ctx
    cp = take_checkpoint(ctx)
    assert cp.complete
    valid = load_fence_settings(rig.conn).dispatch_valid_ms
    stale = replace(cp, taken_ms=ctx.now_ms() - (valid + 1))
    attempt_id, client = leg_ids(INTENT, "c", 1)
    before = list(rig.world.wire)
    result = send_write(
        ctx,
        op=Op.CLOSE,
        cp=stale,
        qty=stale.bot_qty,
        target=None,
        leg="close",
        leg_gen=1,
        attempt_id=attempt_id,
        client_id=client,
        call=_close_call(client, stale.bot_qty),
    )
    assert result.sent is False and result.reason == "fence"
    assert rig.world.wire == before
    row = rig.conn.execute(
        "SELECT state FROM assist_quick_attempt WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    assert row is not None and str(row["state"]) == "ABORTED"
    timing = _timing_events(rig.conn)
    assert len(timing) == 1
    assert timing[0]["result"] == "fence"
    assert int(timing[0]["checkpoint_age_ms"]) >= valid + 1
    refusal = rig.conn.execute(
        """SELECT detail_json FROM assist_quick_event
           WHERE kind='refusal' AND attempt_id=?""",
        (attempt_id,),
    ).fetchone()
    assert refusal is not None
    detail = json.loads(str(refusal["detail_json"]))
    assert detail["detail"] == "stale_task"
    assert int(detail["checkpoint_age_ms"]) == valid + 1


@pytest.mark.parametrize("leg", ["close", "trim"])
def test_r2_dispatch_age_boundary(tmp_path: Path, leg: str) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        valid = load_fence_settings(conn).dispatch_valid_ms
        pass_spec = replace(
            attempt(
                account_fp=fp,
                attempt_id=f"{leg}-pass",
                client_order_id=f"cid-{leg}-pass",
                leg=leg,
                holder="entry-1",
                epoch=grant.epoch or 1,
            ),
            checkpoint_taken_ms=clock.wall - valid,
        )
        passed, pass_calls = _send_counted(conn, fp, clock, pass_spec, OutcomeView(status="FILLED"))
        assert passed.sent is True
        assert len(pass_calls) == 1

        refuse_spec = replace(
            attempt(
                account_fp=fp,
                attempt_id=f"{leg}-refuse",
                client_order_id=f"cid-{leg}-refuse",
                leg=leg,
                holder="entry-1",
                epoch=grant.epoch or 1,
            ),
            checkpoint_taken_ms=clock.wall - (valid + 1),
        )
        refused, refuse_calls = _send_counted(conn, fp, clock, refuse_spec, OutcomeView(status="FILLED"))
        assert refused.sent is False and refused.reason == "fence"
        assert refuse_calls == []
        row = conn.execute(
            "SELECT state FROM assist_quick_attempt WHERE attempt_id=?", (refuse_spec.attempt_id,)
        ).fetchone()
        assert row is not None and str(row["state"]) == "ABORTED"
    finally:
        conn.close()


def test_r2_stop_leg_ignores_checkpoint_age(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    try:
        valid = load_fence_settings(conn).dispatch_valid_ms
        spec = replace(
            attempt(
                account_fp=fp,
                attempt_id="sl-old",
                client_order_id="cid-sl-old",
                leg="sl",
                holder="entry-1",
                epoch=grant.epoch or 1,
            ),
            checkpoint_taken_ms=clock.wall - (valid + 1),
        )
        result, calls = _send_counted(conn, fp, clock, spec, OutcomeView(status="NEW"))
        assert result.sent is True
        assert len(calls) == 1
    finally:
        conn.close()


def test_r3_in_window_close_records_sent_timing(rig: Rig) -> None:
    ctx = rig.ctx
    cp = take_checkpoint(ctx)
    assert cp.complete
    valid = load_fence_settings(rig.conn).dispatch_valid_ms
    attempt_id, client = leg_ids(INTENT, "c", 1)
    result = send_write(
        ctx,
        op=Op.CLOSE,
        cp=cp,
        qty=cp.bot_qty,
        target=None,
        leg="close",
        leg_gen=1,
        attempt_id=attempt_id,
        client_id=client,
        call=_close_call(client, cp.bot_qty),
    )
    assert result.sent is True and result.reason == "sent"
    timing = _timing_events(rig.conn)
    assert len(timing) == 1
    event = timing[0]
    assert event["result"] == "sent"
    age = int(event["checkpoint_age_ms"])
    assert 0 <= age <= valid
    assert int(event["write_end_ms"]) >= int(event["write_start_ms"])


@pytest.mark.parametrize("leg,op,tag", [("close", Op.CLOSE, "c"), ("trim", Op.TRIM, "t")])
def test_r4_paper_close_trim_are_dry_run(rig: Rig, leg: str, op: Op, tag: str) -> None:
    ctx = make_ctx(
        rig.conn,
        rig.fp,
        rig.world,
        rig.clock,
        rig.texts,
        route=PAPER,
        writer=PaperAdapter(rig.world),
    )
    cp = take_checkpoint(ctx)
    assert cp.complete
    attempt_id, client = leg_ids(INTENT, tag, 1)
    result = send_write(
        ctx,
        op=op,
        cp=cp,
        qty=cp.bot_qty,
        target=None,
        leg=leg,
        leg_gen=1,
        attempt_id=attempt_id,
        client_id=client,
        call=_close_call(client, cp.bot_qty),
    )
    assert result.reason == "dry_run" and result.dry_run is True and result.sent is False
    timing = _timing_events(rig.conn)
    assert len(timing) == 1
    assert timing[0]["result"] == "dry_run"
    assert timing[0]["route"] == "paper"
    rows = rig.conn.execute(
        """SELECT dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                  dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
           FROM assist_quick_attempt WHERE venue=?""",
        (VENUE,),
    ).fetchall()
    paper_rows = rig.conn.execute(
        """SELECT dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                  dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
           FROM assist_quick_attempt WHERE venue='paper'"""
    ).fetchall()
    for row in list(rows) + list(paper_rows):
        assert row["dispatch_signed_ts_ms"] is None
        assert row["dispatch_recv_window_ms"] is None
        assert row["dispatch_payload_hash"] is None
        assert row["dispatch_lease_expires_mono_ms"] is None
        assert row["dispatch_lease_expires_wall_ms"] is None
    assert rig.world.wire == []
    caller = _paper_ctx(rig)
    if leg == "close":
        closed = close_bot(caller, "test")
        assert closed.status == "dry_run"
        close_events = _kind_steps(rig.conn, "protect_close")
        assert any(item.get("step") == "dry_run" for item in close_events)
    else:
        cp = take_checkpoint(caller)
        assert cp.complete
        trimmed = _postfill_trim(
            caller,
            cp,
            PlanData(
                side="long",
                base=Decimal("100"),
                stop=Decimal("95"),
                first_fill_ms=rig.clock.wall,
                planned_qty=Decimal("1"),
                planned_risk_usdt=Decimal("1"),
                fee_bps=Decimal("6"),
                ts_on=False,
                ts_minutes=30,
                ts_tf="5m",
                ts_min_r=Decimal("0"),
                ts_problem=None,
            ),
            load_manage_settings(rig.conn),
            {},
        )
        assert trimmed.status == "dry_run"
        manage_events = _kind_steps(rig.conn, "protect_manage")
        assert any(item.get("step") == "dry_run" and item.get("leg") == "trim" for item in manage_events)


def test_r5_barrier_stale_task_carries_age_without_timing(rig: Rig) -> None:
    ctx = rig.ctx
    cp = take_checkpoint(ctx)
    assert cp.complete
    other = make_ctx(rig.conn, rig.fp, rig.world, rig.clock, rig.texts)
    assert contract.open_obligation(other, "test")
    attempt_id, client = leg_ids(INTENT, "c", 1)
    result = send_write(
        ctx,
        op=Op.CLOSE,
        cp=cp,
        qty=cp.bot_qty,
        target=None,
        leg="close",
        leg_gen=1,
        attempt_id=attempt_id,
        client_id=client,
        call=_close_call(client, cp.bot_qty),
    )
    assert result.sent is False and result.reason == "stale_task"
    stale = _stale_events(rig.conn)
    assert stale and "checkpoint_age_ms" in stale[-1]
    assert stale[-1]["checkpoint_taken_ms"] == cp.taken_ms
    assert _timing_events(rig.conn) == []


def test_r6_timing_write_failure_keeps_write_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain = Rig(tmp_path, monkeypatch, name="plain.db")
    try:
        expected = _close_once(plain)
    finally:
        plain.close()
    patched = Rig(tmp_path, monkeypatch, name="patched.db")
    try:
        real = protect_core.append_event_in_tx

        def fail(conn: sqlite3.Connection, **kw: Any) -> None:
            detail = kw.get("detail") or {}
            if isinstance(detail, dict) and detail.get("step") == "dispatch_timing":
                raise sqlite3.Error("timing")
            real(conn, **kw)

        monkeypatch.setattr(protect_core, "append_event_in_tx", fail)
        result = _close_once(patched)
        assert result == expected
        assert result.sent is True and result.reason == "sent"
        assert result.state is not None and result.outcome is not None
        assert result.attempt_id == expected.attempt_id
        assert result.dry_run is False
        assert _timing_events(patched.conn) == []
    finally:
        patched.close()


def test_r7_dispatch_timing_does_not_move_boundary(rig: Rig) -> None:
    ctx = rig.ctx
    cp = take_checkpoint(ctx)
    before = contract.boundary_id(rig.conn, INTENT)
    attempt_id, client = leg_ids(INTENT, "c", 1)
    result = send_write(
        ctx,
        op=Op.CLOSE,
        cp=cp,
        qty=cp.bot_qty,
        target=None,
        leg="close",
        leg_gen=1,
        attempt_id=attempt_id,
        client_id=client,
        call=_close_call(client, cp.bot_qty),
    )
    assert result.sent is True
    assert _timing_events(rig.conn)
    assert contract.boundary_id(rig.conn, INTENT) == before


def _seed_report(tmp_path: Path) -> Path:
    conn = connect(tmp_path)
    now = 1_700_000_000_000
    rows = [
        (
            now - 3_000,
            "att-close",
            "demo",
            "BTCUSDT",
            "protect_contract",
            {
                "step": "dispatch_timing",
                "leg": "close",
                "route": "exchange",
                "result": "sent",
                "checkpoint_age_ms": 100,
                "checkpoint_taken_ms": now - 200,
                "checkpoint_done_ms": now - 150,
                "dispatch_valid_ms": 3000,
            },
        ),
        (
            now - 2_000,
            "att-trim",
            "demo",
            "ETHUSDT",
            "protect_contract",
            {
                "step": "dispatch_timing",
                "leg": "trim",
                "route": "exchange",
                "result": "fence",
                "checkpoint_age_ms": 3001,
                "checkpoint_taken_ms": now - 4000,
                "checkpoint_done_ms": now - 3900,
                "dispatch_valid_ms": 3000,
            },
        ),
        (
            now - 1_000,
            "att-live",
            "live",
            "BTCUSDT",
            "protect_contract",
            {
                "step": "dispatch_timing",
                "leg": "close",
                "route": "exchange",
                "result": "sent",
                "checkpoint_age_ms": 50,
                "checkpoint_taken_ms": now - 80,
                "checkpoint_done_ms": now - 40,
                "dispatch_valid_ms": 3000,
            },
        ),
        (
            now - 900,
            "att-barrier",
            "demo",
            "BTCUSDT",
            "protect_contract",
            {"step": "stale_task", "leg": "close"},
        ),
        (
            now - 800,
            "att-over",
            "demo",
            "BTCUSDT",
            "refusal",
            {
                "reason": "fence",
                "detail": "stale_task",
                "checkpoint_age_ms": 3001,
                "dispatch_valid_ms": 3000,
            },
        ),
        (
            now - 750,
            "att-equal",
            "demo",
            "BTCUSDT",
            "refusal",
            {
                "reason": "fence",
                "detail": "stale_task",
                "checkpoint_age_ms": 3000,
                "dispatch_valid_ms": 3000,
            },
        ),
        (
            now - 725,
            "att-inbudget",
            "demo",
            "BTCUSDT",
            "refusal",
            {
                "reason": "fence",
                "detail": "stale_task",
                "checkpoint_age_ms": 100,
                "dispatch_valid_ms": 3000,
            },
        ),
        (
            now - 710,
            "att-nothreshold",
            "demo",
            "BTCUSDT",
            "refusal",
            {"reason": "fence", "detail": "stale_task", "checkpoint_age_ms": 3001},
        ),
        (
            now - 700,
            "att-missing",
            "demo",
            "BTCUSDT",
            "refusal",
            {"reason": "fence", "detail": "stale_task"},
        ),
        (
            now - 40 * 86_400_000,
            "att-old",
            "demo",
            "BTCUSDT",
            "protect_contract",
            {
                "step": "dispatch_timing",
                "leg": "close",
                "route": "exchange",
                "result": "sent",
                "checkpoint_age_ms": 10,
                "dispatch_valid_ms": 3000,
            },
        ),
    ]
    try:
        for ts, attempt_id, venue, symbol, kind, detail in rows:
            conn.execute(
                """INSERT INTO assist_quick_event
                   (intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("intent", attempt_id, venue, symbol, kind, 1, json.dumps(detail), ts),
            )
        conn.commit()
    finally:
        conn.close()
    return tmp_path / "quick.db"


def test_r8_dispatch_report_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_assist.quick_live.cli import dispatch_report_payload, open_readonly, quick_account_app

    db = _seed_report(tmp_path)
    before = db.read_bytes()
    monkeypatch.setattr("jarvise_assist.quick_live.cli._wall_ms", lambda: 1_700_000_000_000)
    runner = CliRunner()
    result = runner.invoke(
        quick_account_app,
        ["dispatch-report", "--db", str(db), "--venue", "demo", "--since-days", "1", "--rows", "2"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["venue"] == "demo"
    close_trim = payload["close_trim"]
    assert close_trim["count"] == 2
    assert close_trim["by_leg"] == {"close": 1, "trim": 1}
    assert close_trim["by_result"]["sent"] == 1
    assert close_trim["by_result"]["fence"] == 1
    assert close_trim["over_valid"] == 1
    assert close_trim["age_ms"] == {"p50": "100", "p90": "3001", "p99": "3001", "max": "3001"}
    assert close_trim["read_ms"] == {"p50": "50", "p90": "100", "p99": "100", "max": "100"}
    stale = payload["stale_task"]
    assert stale["barrier_record_or_task"] == 1
    assert stale["fence"] == 5
    assert stale["fence_checkpoint_age"] == 1
    assert stale["total"] == 6
    assert len(payload["rows"]) == 2
    assert payload["rows"][0] == {
        "attempt_id": "att-trim",
        "symbol": "ETHUSDT",
        "venue": "demo",
        "leg": "trim",
        "route": "exchange",
        "checkpoint_age_ms": 3001,
        "result": "fence",
    }
    assert payload["rows"][1] == {
        "attempt_id": "att-close",
        "symbol": "BTCUSDT",
        "venue": "demo",
        "leg": "close",
        "route": "exchange",
        "checkpoint_age_ms": 100,
        "result": "sent",
    }
    empty_leg = runner.invoke(quick_account_app, ["dispatch-report", "--db", str(db), "--venue", "paper"])
    assert empty_leg.exit_code == 0, empty_leg.output
    paper = json.loads(empty_leg.output)
    assert paper["close_trim"]["count"] == 0
    assert paper["close_trim"]["by_leg"] == {"close": 0, "trim": 0}
    bad = runner.invoke(quick_account_app, ["dispatch-report", "--db", str(db), "--venue", "spot"])
    assert bad.exit_code == 2
    assert json.loads(bad.output) == {"ok": False, "reason": "venue"}
    missing = runner.invoke(quick_account_app, ["dispatch-report", "--db", str(tmp_path / "missing.db")])
    assert missing.exit_code == 2
    assert json.loads(missing.output) == {"ok": False, "reason": "db_error"}
    assert db.read_bytes() == before
    conn = open_readonly(db)
    try:
        direct = dispatch_report_payload(conn, venue="demo", since_days=1, now_ms=1_700_000_000_000, rows=20)
    finally:
        conn.close()
    assert direct["close_trim"]["count"] == 2
