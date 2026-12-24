"""PR-4b routing, task selection, pool isolation, the read-pass hook and source pins."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import arm, connect
from tests.quick_live.test_guard_pass import (
    _armed,
    _events,
    _factory,
    _OpenReader,
    _patch_qty,
    _position,
    _stop_row,
)
from tests.quick_live.test_ledger import WALL

from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.guard import run_guard_pass
from jarvise_assist.quick_live.guard_core import ALERT_ONLY, CLOSE, REPLACE_STOP, SETTLE, GuardAction
from jarvise_assist.quick_live.protect_gate import (
    ROUTE_EXCHANGE,
    ROUTE_NONE,
    ROUTE_PAPER,
    WriteRoute,
    route_for,
)
from jarvise_assist.quick_live.protect_pool import (
    TASK_CLOSE,
    TASK_EVIDENCE,
    TASK_RELEASED,
    TASK_RESTORE,
    TASK_SETTLE,
    ProtectHooks,
    choose_task,
)
from jarvise_assist.quick_live.repo import set_intent_state

pytestmark = pytest.mark.usefixtures("_no_socket")

ROOT = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live"
_NEW_MODULES = (
    "protect_gate.py",
    "protect_core.py",
    "protect_restore.py",
    "protect_close.py",
    "protect_settle.py",
    "protect_pool.py",
    "protect_ingest.py",
    "owner_actions.py",
)


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


# --- gates -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("guard", "venue", "assist", "quick", "kind"),
    [
        ("alert", "demo", "testnet", "testnet", ROUTE_NONE),
        ("off", "live", "live", "live", ROUTE_NONE),
        ("on", "demo", "off", "testnet", ROUTE_NONE),
        ("on", "live", "off", "live", ROUTE_NONE),
        ("on", "demo", "live", "live", ROUTE_NONE),
        ("on", "live", "testnet", "testnet", ROUTE_NONE),
        ("on", "demo", "testnet", "dryrun", ROUTE_NONE),
        ("on", "live", "live", "dryrun", ROUTE_NONE),
        ("on", "demo", "testnet", "live", ROUTE_NONE),
        ("on", "live", "live", "testnet", ROUTE_NONE),
        ("on", "paper", "off", "off", ROUTE_NONE),
        ("on", "paper", "live", "live", ROUTE_NONE),
        # The owner's execute switch precedes adapter choice: even the simulated
        # paper write is refused while JARVISE_ASSIST_EXECUTE=off.
        ("on", "paper", "off", "dryrun", ROUTE_NONE),
        ("on", "paper", "testnet", "dryrun", ROUTE_PAPER),
        ("on", "paper", "live", "dryrun", ROUTE_PAPER),
        ("on", "paper", "live", "testnet", ROUTE_NONE),
        ("on", "demo", "testnet", "testnet", ROUTE_EXCHANGE),
        ("on", "live", "live", "live", ROUTE_EXCHANGE),
        ("on", "demo", "testnet", "off", ROUTE_EXCHANGE),
        ("on", "mars", "live", "live", ROUTE_NONE),
    ],
)
def test_write_route_matrix(guard: str, venue: str, assist: str, quick: str, kind: str) -> None:
    assert route_for(guard, venue, assist, quick).kind == kind


def test_route_for_returns_a_reason_when_refused() -> None:
    refused = route_for("alert", "live", "live", "live")
    assert isinstance(refused, WriteRoute) and not refused.allowed and refused.reason == "guard_alert"


# --- task selection ----------------------------------------------------------


def _intent(conn, fp: str, symbol: str, state: str = "OPEN") -> str:
    intent = f"intent-{symbol}"
    set_intent_state(
        conn,
        intent_id=intent,
        venue="demo",
        account_fp=fp,
        symbol=symbol,
        state=state,
        position_flat=False,
        now_ms=3,
    )
    return intent


def _act(kind: str, symbol: str, reason: str = "x") -> GuardAction:
    return GuardAction(kind, symbol, reason, intent_id=f"intent-{symbol}")


def test_choose_task_follows_stored_state_then_the_decided_action(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        fp = arm(conn, venue="demo").account_fp or ""
        _intent(conn, fp, "BTCUSDT")
        assert choose_task(conn, "demo", fp, "BTCUSDT", (_act(REPLACE_STOP, "BTCUSDT"),)).kind == TASK_RESTORE
        assert choose_task(conn, "demo", fp, "BTCUSDT", (_act(CLOSE, "BTCUSDT"),)).kind == TASK_CLOSE
        assert (
            choose_task(conn, "demo", fp, "BTCUSDT", (_act(SETTLE, "BTCUSDT", "book_flat"),)).kind
            == TASK_SETTLE
        )
        # No bot quantity under an open intent is evidence to look at, never a write.
        assert (
            choose_task(conn, "demo", fp, "BTCUSDT", (_act(ALERT_ONLY, "BTCUSDT", "no_bot_qty"),)).kind
            == TASK_EVIDENCE
        )
        assert (
            choose_task(conn, "demo", fp, "BTCUSDT", (_act(ALERT_ONLY, "BTCUSDT", "paper_no_exchange"),))
            is None
        )
        # The read pass cannot finish a checkpoint with a newer trade. It says "unprotected".
        assert (
            choose_task(conn, "demo", fp, "BTCUSDT", (_act(ALERT_ONLY, "BTCUSDT", "unprotected"),)).kind
            == TASK_RESTORE
        )
        _intent(conn, fp, "ETHUSDT", "SETTLE_PENDING")
        assert choose_task(conn, "demo", fp, "ETHUSDT", ()).kind == TASK_SETTLE
        _intent(conn, fp, "SOLUSDT", "RELEASED_OPEN")
        assert (
            choose_task(conn, "demo", fp, "SOLUSDT", (_act(REPLACE_STOP, "SOLUSDT"),)).kind == TASK_RELEASED
        )
        assert choose_task(conn, "demo", fp, "SOLUSDT", (_act(CLOSE, "SOLUSDT"),)).kind == TASK_RELEASED
        assert (
            choose_task(conn, "demo", fp, "SOLUSDT", (_act(SETTLE, "SOLUSDT", "released_flat"),)).kind
            == TASK_RELEASED
        )
        for held in ("DETACHED", "QUARANTINED"):
            _intent(conn, fp, "SOLUSDT", held)
            assert choose_task(conn, "demo", fp, "SOLUSDT", (_act(REPLACE_STOP, "SOLUSDT"),)) is None
            assert choose_task(conn, "demo", fp, "SOLUSDT", (_act(CLOSE, "SOLUSDT"),)) is None
            assert (
                choose_task(conn, "demo", fp, "SOLUSDT", (_act(SETTLE, "SOLUSDT", "released_flat"),)).kind
                == TASK_SETTLE
            )
    finally:
        conn.close()


def test_an_incomplete_checkpoint_under_an_open_position_starts_the_evidence_task(tmp_path: Path) -> None:
    conn = connect(tmp_path, "evidence.db")
    try:
        fp = arm(conn, venue="demo").account_fp or ""
        for state in ("OPEN", "PROTECTED"):
            _intent(conn, fp, "BTCUSDT", state)
            task = choose_task(
                conn, "demo", fp, "BTCUSDT", (_act(ALERT_ONLY, "BTCUSDT", "incomplete_checkpoint"),)
            )
            assert task is not None and task.kind == TASK_EVIDENCE
        # A stop to restore or a position to close still comes first.
        both = (_act(ALERT_ONLY, "BTCUSDT", "incomplete_checkpoint"), _act(REPLACE_STOP, "BTCUSDT"))
        assert choose_task(conn, "demo", fp, "BTCUSDT", both).kind == TASK_RESTORE
        both = (_act(ALERT_ONLY, "BTCUSDT", "incomplete_checkpoint"), _act(CLOSE, "BTCUSDT"))
        assert choose_task(conn, "demo", fp, "BTCUSDT", both).kind == TASK_CLOSE
        # A held intent is never re-judged by the evidence task.
        _intent(conn, fp, "SOLUSDT", "RELEASED_OPEN")
        assert (
            choose_task(
                conn, "demo", fp, "SOLUSDT", (_act(ALERT_ONLY, "SOLUSDT", "incomplete_checkpoint"),)
            ).kind
            == TASK_RELEASED
        )
        for held in ("DETACHED", "QUARANTINED"):
            _intent(conn, fp, "SOLUSDT", held)
            assert (
                choose_task(
                    conn, "demo", fp, "SOLUSDT", (_act(ALERT_ONLY, "SOLUSDT", "incomplete_checkpoint"),)
                )
                is None
            )
    finally:
        conn.close()


@pytest.mark.parametrize("reason", ["side_mismatch", "no_bot_qty"])
def test_a_side_claim_or_missing_bot_quantity_starts_the_evidence_task_not_a_write(
    tmp_path: Path, reason: str
) -> None:
    conn = connect(tmp_path, f"claim_{reason}.db")
    try:
        fp = arm(conn, venue="demo").account_fp or ""
        for state in ("OPEN", "PROTECTED"):
            _intent(conn, fp, "BTCUSDT", state)
            task = choose_task(conn, "demo", fp, "BTCUSDT", (_act(ALERT_ONLY, "BTCUSDT", reason),))
            assert task is not None and task.kind == TASK_EVIDENCE
        # An uncovered stop or a position to close still comes first.
        mixed = (_act(ALERT_ONLY, "BTCUSDT", reason), _act(REPLACE_STOP, "BTCUSDT"))
        assert choose_task(conn, "demo", fp, "BTCUSDT", mixed).kind == TASK_RESTORE
        mixed = (_act(ALERT_ONLY, "BTCUSDT", reason), _act(CLOSE, "BTCUSDT"))
        assert choose_task(conn, "demo", fp, "BTCUSDT", mixed).kind == TASK_CLOSE
        _intent(conn, fp, "SOLUSDT", "RELEASED_OPEN")
        assert (
            choose_task(conn, "demo", fp, "SOLUSDT", (_act(ALERT_ONLY, "SOLUSDT", reason),)).kind
            == TASK_RELEASED
        )
        for held in ("DETACHED", "QUARANTINED", "WORKING_LIMIT"):
            _intent(conn, fp, "SOLUSDT", held)
            assert choose_task(conn, "demo", fp, "SOLUSDT", (_act(ALERT_ONLY, "SOLUSDT", reason),)) is None
    finally:
        conn.close()


def test_a_working_limit_gets_no_protective_task_whatever_the_actions(tmp_path: Path) -> None:
    conn = connect(tmp_path, "limit.db")
    try:
        fp = arm(conn, venue="demo").account_fp or ""
        _intent(conn, fp, "BTCUSDT", "WORKING_LIMIT")
        for item in (
            _act(REPLACE_STOP, "BTCUSDT"),
            _act(CLOSE, "BTCUSDT"),
            _act(SETTLE, "BTCUSDT", "book_flat"),
            _act(ALERT_ONLY, "BTCUSDT", "incomplete_checkpoint"),
            _act(ALERT_ONLY, "BTCUSDT", "unprotected"),
        ):
            assert choose_task(conn, "demo", fp, "BTCUSDT", (item,)) is None
        assert choose_task(conn, "demo", fp, "BTCUSDT", ()) is None
    finally:
        conn.close()


def test_a_dormant_working_limit_opens_no_transport_and_the_fast_lane_hook_stays_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path, "dormant.db")
    try:
        fp = arm(conn, venue="demo").account_fp or ""
        _intent(conn, fp, "BTCUSDT", "WORKING_LIMIT")
        opened: list[str] = []
        jobs: list = []
        hooks = ProtectHooks(
            db_path=str(tmp_path / "dormant.db"),
            reader_factory=lambda *_a: opened.append("reader") or (None, "x"),
            writer_factory=lambda *_a: opened.append("writer") or (None, "x"),
            runner=jobs.append,
        )
        monkeypatch.setattr(hooks, "execute", lambda task: opened.append("execute") or "ok")
        outcome = hooks.on_outcome(conn, "demo", fp, "BTCUSDT", (_act(CLOSE, "BTCUSDT"),), 10)
        assert outcome == "none"
        assert jobs == [] and opened == []
        # The PR-6 seam: DB-only, empty while ``market`` is the only entry type.
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        assert hooks.fast_lane_ids(conn, "demo", fp) == []
        conn.set_trace_callback(None)
        assert statements == []
        # Even with limits named, the hook only lists ids and sends nothing.
        limit_hooks = ProtectHooks(
            db_path=str(tmp_path / "dormant.db"),
            reader_factory=lambda *_a: opened.append("reader") or (None, "x"),
            writer_factory=lambda *_a: opened.append("writer") or (None, "x"),
            runner=jobs.append,
            entry_types="market,limit",
        )
        assert limit_hooks.fast_lane_ids(conn, "demo", fp) == ["intent-BTCUSDT"]
        assert jobs == [] and opened == []
    finally:
        conn.close()


# --- pool --------------------------------------------------------------------


def _hooks(db: Path, jobs: list, executed: list, monkeypatch: pytest.MonkeyPatch) -> ProtectHooks:
    hooks = ProtectHooks(
        db_path=str(db),
        reader_factory=lambda *_a: (None, "x"),
        writer_factory=lambda *_a: (None, "x"),
        runner=jobs.append,
        route=lambda _g, _v: WriteRoute(ROUTE_NONE, "test"),
    )
    monkeypatch.setattr(hooks, "execute", lambda task: executed.append(task.symbol) or "ok")
    return hooks


def test_pool_runs_one_task_per_symbol_queues_the_rest_and_keeps_the_pass_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path, "pool.db")
    try:
        fp = arm(conn, venue="demo").account_fp or ""
        symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT")
        for symbol in symbols:
            _intent(conn, fp, symbol)
        jobs: list = []
        executed: list[str] = []
        hooks = _hooks(tmp_path / "pool.db", jobs, executed, monkeypatch)
        results = [
            hooks.on_outcome(conn, "demo", fp, symbol, (_act(REPLACE_STOP, symbol),), 10)
            for symbol in symbols
        ]
        # quick_restore_max_parallel 3, quick_guard_parallel 4, pass reserve 1.
        assert results == ["started", "started", "started", "queued"]
        assert hooks.on_outcome(conn, "demo", fp, "BTCUSDT", (_act(REPLACE_STOP, "BTCUSDT"),), 11) == "dedup"
        assert hooks.on_outcome(conn, "demo", fp, "BNBUSDT", (_act(REPLACE_STOP, "BNBUSDT"),), 11) == "dedup"
        assert hooks.slots_in_use() == 3
        assert hooks.pass_cap(4) == 1
        assert len(jobs) == 3
        jobs[0]()
        assert executed == ["BTCUSDT"]
        assert len(jobs) == 4
        jobs[3]()
        assert executed == ["BTCUSDT", "BNBUSDT"]
        jobs[1]()
        jobs[2]()
        assert hooks.slots_in_use() == 0
        assert hooks.pass_cap(4) == 4
    finally:
        conn.close()


def test_pool_survives_a_task_that_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = connect(tmp_path, "boom.db")
    try:
        fp = arm(conn, venue="demo").account_fp or ""
        _intent(conn, fp, "BTCUSDT")
        jobs: list = []
        hooks = _hooks(tmp_path / "boom.db", jobs, [], monkeypatch)

        def boom(_task: object) -> str:
            raise RuntimeError("boom")

        monkeypatch.setattr(hooks, "execute", boom)
        assert hooks.on_outcome(conn, "demo", fp, "BTCUSDT", (_act(REPLACE_STOP, "BTCUSDT"),), 1) == "started"
        jobs[0]()
        assert hooks.slots_in_use() == 0
    finally:
        conn.close()


def test_an_in_memory_database_starts_no_task() -> None:
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    hooks = ProtectHooks(
        db_path="",
        reader_factory=lambda *_a: (None, "x"),
        writer_factory=lambda *_a: (None, "x"),
        runner=lambda _w: None,
    )
    assert (
        hooks.on_outcome(conn, "demo", "fp", "BTCUSDT", (_act(REPLACE_STOP, "BTCUSDT"),), 1) == "no_file_db"
    )
    conn.close()


def test_execute_with_no_route_opens_nothing(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_pool import Task

    opened: list[str] = []
    hooks = ProtectHooks(
        db_path=str(tmp_path / "none.db"),
        reader_factory=lambda *_a: opened.append("reader") or (None, "x"),
        writer_factory=lambda *_a: opened.append("writer") or (None, "x"),
        route=lambda _g, _v: WriteRoute(ROUTE_NONE, "guard_alert"),
    )
    assert hooks.execute(Task(TASK_RESTORE, "demo", "fp", "BTCUSDT", "i")) == "route_guard_alert"
    assert opened == []


# --- read pass hook ----------------------------------------------------------


class _Spy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[GuardAction, ...]]] = []

    def on_outcome(self, _conn, _venue, _fp, symbol, actions, _now) -> str:
        self.calls.append((symbol, tuple(actions)))
        return "started"

    def pass_cap(self, parallel: int) -> int:
        return parallel


def _naked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str):
    conn, _fp = _armed(tmp_path, name)
    _patch_qty(monkeypatch, Decimal("1"))
    reader = _OpenReader()
    reader.positions = [_position("1")]
    return conn, reader


def test_the_read_pass_hands_an_uncovered_position_to_the_hook_only_in_on_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, reader = _naked(tmp_path, monkeypatch, "on.db")
    spy = _Spy()
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            guard_mode="on",
            factory=_factory(reader),
            alerter=Alerter(lambda _t: 1),
            protect=spy,
        )
        assert [symbol for symbol, _ in spy.calls] == ["BTCUSDT"]
        assert REPLACE_STOP in {item.kind for item in spy.calls[0][1]}
    finally:
        conn.close()


@pytest.mark.parametrize("mode", ["alert", "off"])
def test_the_read_pass_never_calls_the_hook_outside_on_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    conn, reader = _naked(tmp_path, monkeypatch, f"{mode}.db")
    spy = _Spy()
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            guard_mode=mode,
            factory=_factory(reader),
            alerter=Alerter(lambda _t: 1),
            protect=spy,
        )
        assert spy.calls == []
    finally:
        conn.close()


class _Item:
    """The one open intent the ledger view names: ours, long, nothing pending."""

    def __init__(self, side: str) -> None:
        self.symbol = "BTCUSDT"
        self.phase = "OPEN"
        self.intent_id = "intent-BTCUSDT"
        self.side = side
        self.pending = False
        self.ref_conflict = False


class _IntentView:
    def __init__(self, qty: Decimal, side: str) -> None:
        self.intents: tuple[object, ...] = (_Item(side),)
        self.unresolved_symbols: frozenset[str] = frozenset()
        self.contradicted_symbols: frozenset[str] = frozenset()
        self._qty = qty

    def open_qty(self, symbol: str) -> Decimal:
        del symbol
        return self._qty


def _bot_holds(monkeypatch: pytest.MonkeyPatch, qty: str, side: str = "long") -> None:
    from jarvise_assist.quick_live import guard as guard_mod

    view = _IntentView(Decimal(qty), side)
    monkeypatch.setattr(guard_mod, "project", lambda *_a, **_k: view)


class _Seen(_Spy):
    def __init__(self) -> None:
        super().__init__()
        self.where: tuple[str, str] | None = None

    def on_outcome(self, _conn, venue, fp, symbol, actions, _now) -> str:
        self.where = (venue, fp)
        return super().on_outcome(_conn, venue, fp, symbol, actions, _now)


def _own_stop(side: str, trigger: str) -> dict[str, object]:
    return {**_stop_row(owner=False), "side": side, "triggerPrice": trigger}


def _pass(conn, reader, mode: str, spy: _Spy) -> None:
    run_guard_pass(
        conn,
        now_ms=WALL,
        guard_mode=mode,
        factory=_factory(reader),
        alerter=Alerter(lambda _t: 1),
        protect=spy,
    )


def _reasons(spy: _Spy) -> set[str]:
    return {item.reason for _, actions in spy.calls for item in actions if item.kind == ALERT_ONLY}


def test_the_exchange_side_is_carried_apart_from_the_bot_side_to_the_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _fp = _armed(tmp_path, "mismatch.db")
    _bot_holds(monkeypatch, "1", "long")
    reader = _OpenReader()
    reader.positions = [_position("-1")]
    spy = _Seen()
    try:
        _pass(conn, reader, "on", spy)
        assert [symbol for symbol, _ in spy.calls] == ["BTCUSDT"]
        claims = [item for item in spy.calls[0][1] if item.reason == "side_mismatch"]
        assert len(claims) == 1
        assert claims[0].kind == ALERT_ONLY and claims[0].intent_id == "intent-BTCUSDT"
        # The claim becomes the evidence task and never a write by itself.
        venue, fp = spy.where or ("", "")
        set_intent_state(
            conn,
            intent_id="intent-BTCUSDT",
            venue=venue,
            account_fp=fp,
            symbol="BTCUSDT",
            state="OPEN",
            position_flat=False,
            now_ms=3,
        )
        task = choose_task(conn, venue, fp, "BTCUSDT", spy.calls[0][1])
        assert task is not None and task.kind in {TASK_EVIDENCE, TASK_RESTORE}
    finally:
        conn.close()


def test_a_mismatch_on_a_position_that_looks_covered_still_reaches_the_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _fp = _armed(tmp_path, "covered.db")
    _bot_holds(monkeypatch, "1", "long")
    reader = _OpenReader()
    reader.positions = [_position("-1")]
    # A closing BUY stop above the mark covers the venue's SHORT position.
    reader.algos = [_own_stop("BUY", "110")]
    spy = _Seen()
    try:
        _pass(conn, reader, "on", spy)
        kinds = {item.kind for _, actions in spy.calls for item in actions}
        assert REPLACE_STOP not in kinds and CLOSE not in kinds
        assert "side_mismatch" in _reasons(spy)
        venue, fp = spy.where or ("", "")
        set_intent_state(
            conn,
            intent_id="intent-BTCUSDT",
            venue=venue,
            account_fp=fp,
            symbol="BTCUSDT",
            state="PROTECTED",
            position_flat=False,
            now_ms=3,
        )
        task = choose_task(conn, venue, fp, "BTCUSDT", spy.calls[0][1])
        assert task is not None and task.kind == TASK_EVIDENCE
    finally:
        conn.close()


def test_the_same_side_raises_no_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _fp = _armed(tmp_path, "same.db")
    _bot_holds(monkeypatch, "1", "long")
    reader = _OpenReader()
    reader.positions = [_position("1")]
    spy = _Seen()
    try:
        _pass(conn, reader, "on", spy)
        assert "side_mismatch" not in _reasons(spy)
    finally:
        conn.close()


def test_a_venue_position_with_no_bot_quantity_is_reported_as_no_bot_qty_not_a_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _fp = _armed(tmp_path, "nobotqty.db")
    _bot_holds(monkeypatch, "0", "long")
    reader = _OpenReader()
    reader.positions = [_position("-1")]
    spy = _Seen()
    try:
        _pass(conn, reader, "on", spy)
        reasons = _reasons(spy)
        assert "no_bot_qty" in reasons and "side_mismatch" not in reasons
    finally:
        conn.close()


@pytest.mark.parametrize("mode", ["alert", "off"])
def test_the_side_claim_changes_nothing_outside_on_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    conn, _fp = _armed(tmp_path, f"claim_{mode}.db")
    _bot_holds(monkeypatch, "1", "long")
    reader = _OpenReader()
    reader.positions = [_position("-1")]
    reader.algos = [_own_stop("BUY", "110")]
    spy = _Seen()
    try:
        _pass(conn, reader, mode, spy)
        assert spy.calls == []
        # Nothing about the claim is recorded either: alert mode is as it was.
        assert not any("side_mismatch" in detail for detail in _events(conn, "guard_would_act"))
    finally:
        conn.close()


def test_the_claim_is_not_recorded_or_alerted_in_on_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _fp = _armed(tmp_path, "claim_quiet.db")
    _bot_holds(monkeypatch, "1", "long")
    reader = _OpenReader()
    reader.positions = [_position("-1")]
    reader.algos = [_own_stop("BUY", "110")]
    texts: list[str] = []
    spy = _Seen()
    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            guard_mode="on",
            factory=_factory(reader),
            alerter=Alerter(lambda text: texts.append(text) or 1),
            protect=spy,
        )
        assert "side_mismatch" in _reasons(spy)
        assert not any("side_mismatch" in detail for detail in _events(conn, "guard_would_act"))
        assert not any("side_mismatch" in text for text in texts)
    finally:
        conn.close()


def test_a_hook_that_raises_does_not_fail_the_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, reader = _naked(tmp_path, monkeypatch, "raise.db")

    class _Bad(_Spy):
        def on_outcome(self, *_a: object) -> str:
            raise RuntimeError("hook")

    try:
        run_guard_pass(
            conn,
            now_ms=WALL,
            guard_mode="on",
            factory=_factory(reader),
            alerter=Alerter(lambda _t: 1),
            protect=_Bad(),
        )
        row = conn.execute("SELECT last_ok_ms FROM assist_quick_heartbeat WHERE worker='guard'").fetchone()
        assert row is not None
    finally:
        conn.close()


# --- source pins -------------------------------------------------------------


def test_new_modules_keep_the_old_pins() -> None:
    for name in _NEW_MODULES:
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "ลองใหม่" not in text, name
        assert "BinanceTradeClient" not in text, name
        assert "import httpx" not in text and "from httpx" not in text, name
        assert re.search(r"jarvise_assist\.execute\b|from jarvise_assist import execute", text) is None, name
        assert re.search(r"closePosition['\"]?\s*[:=,]\s*['\"]?true", text, re.IGNORECASE) is None, name
        assert "close_position=True" not in text, name


def test_only_the_gate_module_reads_the_environment() -> None:
    for name in _NEW_MODULES:
        text = (ROOT / name).read_text(encoding="utf-8")
        assert ("os.environ" in text) == (name == "protect_gate.py"), name


def test_the_read_pass_files_still_name_no_write() -> None:
    for name in ("guard.py", "guard_core.py", "monitor.py", "alerts.py", "sla.py"):
        text = (ROOT / name).read_text(encoding="utf-8")
        for banned in ("deliver_signed", "market_order", "place_algo_stop", "cancel_order", "cancel_algo"):
            assert banned not in text, (name, banned)


def test_every_write_in_the_new_modules_goes_through_send_write() -> None:
    for name in ("protect_restore.py", "protect_close.py", "protect_settle.py"):
        text = (ROOT / name).read_text(encoding="utf-8")
        for call in ("place_algo_stop(", "market_order(", "cancel_order(", "cancel_algo("):
            for match in re.finditer(re.escape(call), text):
                before = text[: match.start()]
                # Each venue call sits inside an ``op`` closure handed to send_write.
                assert "def op(" in before, (name, call)
        assert "send_write(" in text, name


def test_only_on_mode_builds_a_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_assist.quick_live import monitor as monitor_mod
    from jarvise_assist.quick_live.monitor import start_quick_monitor

    # No thread starts here. Reset the module slot so no monitor outlives the test.
    monkeypatch.setattr(monitor_mod, "_CURRENT", None)

    def build(token: str):
        monkeypatch.setenv("JARVISE_QUICK_GUARD", token)
        return start_quick_monitor(
            db_path=tmp_path / f"{token}.db",
            factory=lambda *_a: (None, "x"),
            start_thread=False,
        )

    alert = build("alert")
    assert alert is not None and alert.protect is None
    on = build("on")
    assert on is not None and isinstance(on.protect, ProtectHooks)
    # PR-4b2: the production hook carries the database-backed dry-run read
    # source. It serves stored paper rows only; its market inputs are not
    # wired, so those reads fail closed.
    assert on.protect._paper_reads is not None
    assert build("off") is None


def _paper_task():
    from jarvise_assist.quick_live.protect_pool import Task

    return Task(TASK_RESTORE, "paper", "fp", "BTCUSDT", "i")


def test_the_paper_route_builds_only_a_paper_adapter_over_the_injected_reads(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.client import PaperAdapter

    reads = object()
    signed: list[tuple] = []
    hooks = ProtectHooks(
        db_path=str(tmp_path / "paper.db"),
        reader_factory=lambda *_a: (None, "x"),
        writer_factory=lambda *a: signed.append(a) or (None, "signed"),
        paper_reads=lambda _conn, _fp: reads,
    )
    writer, why = hooks._build_writer(WriteRoute(ROUTE_PAPER, "dryrun"), _paper_task(), object())  # type: ignore[arg-type]
    assert why is None and isinstance(writer, PaperAdapter)
    assert writer._reads is reads
    assert signed == []  # the signed factory is never asked for a simulated route


def test_the_paper_route_without_injected_reads_has_no_writer_and_no_signed_fallback(tmp_path: Path) -> None:
    signed: list[tuple] = []
    hooks = ProtectHooks(
        db_path=str(tmp_path / "paper2.db"),
        reader_factory=lambda *_a: (None, "x"),
        writer_factory=lambda *a: signed.append(a) or (None, "signed"),
    )
    writer, why = hooks._build_writer(WriteRoute(ROUTE_PAPER, "dryrun"), _paper_task(), object())  # type: ignore[arg-type]
    assert writer is None and why == "paper_reads_unavailable"
    assert signed == []


def test_an_exchange_route_never_gets_a_paper_adapter(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.protect_gate import ROUTE_EXCHANGE

    signed: list[tuple] = []
    hooks = ProtectHooks(
        db_path=str(tmp_path / "ex.db"),
        reader_factory=lambda *_a: (None, "x"),
        writer_factory=lambda *a: signed.append(a) or (None, "signed"),
        paper_reads=lambda _conn, _fp: object(),
    )
    writer, _why = hooks._build_writer(WriteRoute(ROUTE_EXCHANGE, "ok"), _paper_task(), object())  # type: ignore[arg-type]
    assert writer is None and len(signed) == 1


def test_a_paper_symbol_never_reaches_the_hook_from_the_read_pass(tmp_path: Path) -> None:
    from jarvise_assist.quick_live import guard as guard_mod

    text = (ROOT / "guard.py").read_text(encoding="utf-8")
    # ``_paper_symbols`` records and alerts only; it names no hook and no write.
    start = text.index("def _paper_symbols(")
    end = text.index("def _protect_exchange(")
    body = text[start:end]
    assert "on_outcome" not in body and "protect" not in body
    assert hasattr(guard_mod, "_paper_symbols")
