"""PR-D. Isolated SQLite, scripted venue and local senders only."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_mixed_exit import _owner_adds, _request_rearm
from tests.quick_live.test_mixed_exit_round10 import SL, _cleanup, _events, _remove_owner, _zero_residual
from tests.quick_live.test_pr5_ladder_flow import _Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, SYMBOL, VENUE, WALL

from jarvise_assist.quick_live import guard
from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live import protect_mixed_exit as mixed
from jarvise_assist.quick_live.alerts import Alerter, alert_text, episode_alert_key
from jarvise_assist.quick_live.protect_core import take_checkpoint
from jarvise_assist.quick_live.protect_pool import choose_task
from jarvise_assist.quick_live.protect_reads import FanResult
from jarvise_assist.quick_live.protect_settle import rearm_legacy
from jarvise_assist.quick_live.transport import QuickReadError

RELEASE = "mixed_exit_released"
DONE = "mixed_exit_done"


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Rig]:
    install_socket_guard(monkeypatch)
    made = _Rig(tmp_path, "quick.db")
    try:
        made.start()
        yield made
    finally:
        made.close()


def _count(rig: _Rig, step: str) -> int:
    return sum(e["step"] == step for e in _events(rig, contract.MIXED_EVENT))


def _stamp(rig: _Rig, kind: str) -> int | None:
    key = episode_alert_key(rig.conn, kind, SYMBOL, LEDGER_INTENT, 0)
    row = rig.conn.execute(
        "SELECT last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?", (key,)
    ).fetchone()
    return row[0] if row else None


@pytest.mark.parametrize("stop", ["before_send", "after_delivery"])
def test_cleaned_notice_recovers_without_a_task(
    rig: _Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    _zero_residual(rig)
    rig.world.cancel_is_noop = False
    original = Alerter.try_send

    def interrupt(self: Alerter, conn: sqlite3.Connection, **kw: Any) -> bool:
        if kw["kind"] == DONE:
            if stop == "after_delivery":
                assert original(self, conn, **kw)
            raise SystemExit("stop at completion")
        return original(self, conn, **kw)

    with monkeypatch.context() as patch, pytest.raises(SystemExit, match="stop at completion"):
        patch.setattr(Alerter, "try_send", interrupt)
        _cleanup(rig)
    assert rig.state() == "CLEANED" and _count(rig, "done") == 1
    assert (_stamp(rig, DONE) is not None) == (stop == "after_delivery")
    # Let normal tracking finish so recovery runs on an otherwise idle guard.
    rig.clock.sleep(301)
    assert take_checkpoint(rig.ctx()).complete
    assert not guard.armed_rows(rig.conn, VENUE, rig.fp, now_ms=rig.clock.wall)
    before = tuple(rig.conn.execute("SELECT * FROM assist_quick_intent").fetchone())
    io = rig.world.reads, list(rig.world.wire)
    rig.conn.close()
    rig.conn = sqlite3.connect(tmp_path / "quick.db")
    rig.conn.row_factory = sqlite3.Row
    alerts = Alerter(lambda text: rig.texts.append(text) or 1)
    for i in range(3):
        guard.run_guard_pass(
            rig.conn,
            now_ms=rig.clock.wall + i,
            alerter=alerts,
            guard_mode="on",
            factory=lambda *_: pytest.fail("notice recovery opened a venue reader"),
        )
        assert choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ()) is None
    assert io == (rig.world.reads, rig.world.wire)
    assert tuple(rig.conn.execute("SELECT * FROM assist_quick_intent").fetchone()) == before
    assert rig.texts.count(alert_text(DONE, SYMBOL)) == 1
    assert _stamp(rig, DONE) is not None and _count(rig, "done_alert_sent") == 1


@pytest.mark.parametrize("gap", ["queue", "event_abort"])
def test_release_reconciles_once_from_delivery(rig: _Rig, gap: str) -> None:
    _owner_adds(rig, "0.5", "1.5")
    # The previous episode's durable stamp and audit must not count for this release.
    assert mixed.run_mixed_exit(rig.ctx()).status == "done"
    previous_key = episode_alert_key(rig.conn, RELEASE, SYMBOL, LEDGER_INTENT, 0)
    _remove_owner(rig)
    _request_rearm(rig)
    assert rearm_legacy(rig.ctx(), confirm=True).status == "rearmed"
    _owner_adds(rig, "0.5", "1.5")
    assert previous_key != episode_alert_key(rig.conn, RELEASE, SYMBOL, LEDGER_INTENT, 0)
    ctx = rig.ctx()
    calls = []

    def send(body: str, **kw: Any) -> int | None:
        if body == alert_text(RELEASE, SYMBOL):
            calls.append(body)
            if gap == "queue" and len(calls) == 1:
                return None
        return 1

    ctx.alerts = Alerter(send)
    if gap == "event_abort":
        rig.conn.execute("""
            CREATE TRIGGER interrupt_event BEFORE INSERT ON assist_quick_event
            WHEN NEW.detail_json LIKE '%release_alert_sent%'
            BEGIN SELECT RAISE(ABORT, 'interrupt audit'); END
        """)
    assert mixed.run_mixed_exit(ctx).status == "done"
    if gap == "queue":
        assert _stamp(rig, RELEASE) is None
        mixed.run_released(ctx)
        assert len(calls) == 1 and _count(rig, "release_alert_sent") == 1
        assert ctx.alerts.flush(rig.conn, WALL + 1) == 0
    else:
        rig.conn.execute("DROP TRIGGER interrupt_event")
    assert _stamp(rig, RELEASE) is not None and _count(rig, "release_alert_sent") == 1
    for _ in range(3):
        mixed.run_released(ctx)
    assert len(calls) == (2 if gap == "queue" else 1)
    assert _count(rig, "release_alert_sent") == 2
    assert not mixed._release_alert_due(ctx)


def _abort_mark(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TRIGGER abort_mark BEFORE UPDATE OF last_sent_ms ON assist_quick_alert_state
        WHEN NEW.last_kind='mixed_exit_released' AND NEW.last_sent_ms IS NOT NULL
        BEGIN SELECT RAISE(ABORT, 'abort mark'); END
    """)


def test_release_retries_without_a_durable_stamp(rig: _Rig) -> None:
    _owner_adds(rig, "0.5", "1.5")
    _abort_mark(rig.conn)
    ctx = rig.ctx()
    assert mixed.run_mixed_exit(ctx).status == "done"
    assert rig.texts.count(alert_text(RELEASE, SYMBOL)) == 1
    assert _stamp(rig, RELEASE) is None and _count(rig, "release_alert_sent") == 0
    assert any(
        e["step"] == "alert_mark_failed" and e["kind"] == RELEASE
        for e in _events(rig, contract.CONTRACT_EVENT)
    )
    rig.conn.execute("DROP TRIGGER abort_mark")
    for _ in range(3):
        mixed.run_released(ctx)
    assert rig.texts.count(alert_text(RELEASE, SYMBOL)) == 2
    assert _stamp(rig, RELEASE) is not None and _count(rig, "release_alert_sent") == 1


@pytest.mark.parametrize("queued", [False, True])
def test_mark_abort_rolls_back_before_release_audit(
    rig: _Rig, queued: bool, caplog: pytest.LogCaptureFixture
) -> None:
    _owner_adds(rig, "0.5", "1.5")
    ctx = rig.ctx()
    ctx.alerts = Alerter(lambda *_: None)
    assert mixed.run_mixed_exit(ctx).status == "done"
    conn = rig.conn
    conn.execute("CREATE TABLE marker (n INTEGER)")
    _abort_mark(conn)

    def send(text: str) -> int:
        assert text == alert_text(RELEASE, SYMBOL)
        conn.execute("INSERT INTO marker VALUES (1)")
        return 1

    alerts = Alerter(send)
    delivered = alerts.try_send(
        conn,
        kind=RELEASE,
        symbol=SYMBOL,
        intent=LEDGER_INTENT,
        generation=0,
        now_ms=WALL,
        once=True,
        defer=queued,
    )
    if queued:
        assert not delivered and alerts.flush(conn, WALL + 1) == 0
    else:
        assert delivered is True
    assert "quick alert mark failed" in caplog.text
    assert not conn.in_transaction
    assert _stamp(rig, RELEASE) is None and _count(rig, "release_alert_sent") == 0
    conn.execute("DROP TRIGGER abort_mark")
    ctx.alerts = Alerter(lambda *_: 2)
    mixed.run_released(ctx)
    assert _stamp(rig, RELEASE) is not None and _count(rig, "release_alert_sent") == 1
    assert not conn.in_transaction and conn.execute("SELECT count(*) FROM marker").fetchone()[0] == 0


@pytest.mark.parametrize("fan", [False, True])
@pytest.mark.parametrize("algo", [False, True])
def test_malformed_stop_fails_guard_without_dispatch(rig: _Rig, fan: bool, algo: bool) -> None:
    if algo:
        rig.algo(SL)["algoId"] = "0"
    else:
        rig.world.orders.append({"symbol": SYMBOL, "type": "STOP_MARKET", "orderId": 0, "status": "NEW"})

    def run(jobs: dict[str, Any], **kw: Any) -> Any:
        results = {}
        for name, job in jobs.items():
            try:
                results[name] = FanResult(job(rig.world), ok=True)
            except QuickReadError:
                results[name] = FanResult()
        return results, None

    rig.world.strict_seen.clear()
    writes = list(rig.world.wire)
    hook = SimpleNamespace(on_outcome=lambda *_: pytest.fail("dispatched an unreadable symbol"))
    settings = replace(guard._load(rig.conn), guard_mode="on", protect=hook)
    outcome = guard._read_symbol(
        rig.conn,
        rig.world,
        VENUE,
        rig.fp,
        SYMBOL,
        settings,
        None,
        WALL,
        WALL,
        fan=SimpleNamespace(run=run) if fan else None,
    )
    assert outcome.failed
    assert rig.world.strict_seen and all(rig.world.strict_seen)
    guard._hand_to_protect(rig.conn, VENUE, rig.fp, outcome, settings, WALL)
    assert rig.world.wire == writes


@pytest.mark.parametrize("kind", ["regular", "algo"])
def test_terminal_attempt_cannot_prove_a_second_id(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    ctx = rig.ctx()
    own = next(o for o in contract.ctx_owned(ctx) if o.leg == "entry")
    assert own.bare_id == "55" and own.attempt_state == "TERMINAL"
    # Legacy second binding, which the current ingestion API refuses to create.
    rig.conn.execute(
        """
        INSERT INTO assist_quick_order_ref
            (venue,account_fp,symbol,kind,exchange_id,attempt_id,intent_id,role,created_at_ms)
        VALUES (?,?,?,?, '897', ?,?, 'adopted', ?)
    """,
        (VENUE, rig.fp, SYMBOL, kind, own.attempt_id, LEDGER_INTENT, WALL),
    )
    rig.conn.commit()
    orders = [o for o in contract.ctx_owned(ctx) if o.attempt_id == own.attempt_id]
    assert len(orders) == 2
    ref = next(o for o in orders if o.leg == "ref")
    assert ref.bare_id == "897"
    states = contract.order_evidence(rig.conn, LEDGER_INTENT, orders, None)
    assert states[own.key] == contract.TERMINAL_PROVEN
    assert states[ref.key] == contract.ABSENT_UNPROVEN
    algo = kind == "algo"

    def answer(**kw: Any) -> dict[str, Any]:
        assert kw["algo_id" if algo else "order_id"] == "897"
        return {"symbol": SYMBOL, "algoId" if algo else "orderId": "897", "status": "CANCELED"}

    monkeypatch.setattr(rig.world, "query_algo_order" if algo else "query_order", answer)
    assert contract.query_owned(ctx, ref) == "CANCELED"
    assert contract.order_evidence(rig.conn, LEDGER_INTENT, orders, None)[ref.key] == contract.TERMINAL_PROVEN
