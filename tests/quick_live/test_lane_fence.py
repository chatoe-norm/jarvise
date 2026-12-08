"""Thread ownership, abandoned symbol work, and lane epoch fencing. No network."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect
from tests.quick_live.test_guard_pass import _armed, _events, _Reader
from tests.quick_live.test_ledger import VENUE, WALL

from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.guard import (
    LaneWork,
    _bind_reader,
    _record,
    _refuse_foreign,
    open_owned,
    run_guard_pass,
    write_heartbeat,
)
from jarvise_assist.quick_live.guard_core import ALERT_ONLY, GuardAction
from jarvise_assist.quick_live.monitor import start_quick_monitor
from jarvise_assist.quick_live.repo import set_inert_override

pytestmark = pytest.mark.usefixtures("_no_socket")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _ids() -> dict[str, int]:
    return {"creator": threading.get_ident()}


def test_a_fenced_commit_rolls_the_transaction_back(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.guard import LaneFence

    fence = LaneFence()
    gate = fence.bind(fence.token())
    conn = open_owned(tmp_path / "fence-commit.db", gate)
    try:
        conn.execute("CREATE TABLE fence_probe (n INTEGER)")
        conn.execute("BEGIN")
        conn.execute("INSERT INTO fence_probe (n) VALUES (1)")
        fence.stop()
        with pytest.raises(sqlite3.OperationalError, match="lane fenced"):
            conn.commit()
        assert conn.in_transaction is False
        assert conn.execute("SELECT COUNT(*) FROM fence_probe").fetchone()[0] == 0
    finally:
        conn.close()


def test_connection_reader_and_transport_stay_on_the_creator_thread(tmp_path: Path) -> None:
    ids = _ids()
    conn = open_owned(tmp_path / "owned.db", None)
    assert conn.owner_thread == ids["creator"]
    foreign: dict[str, object] = {}

    def poke_conn() -> None:
        foreign["conn_thread"] = threading.get_ident()
        try:
            conn.execute("SELECT 1")
        except RuntimeError as exc:
            foreign["conn_error"] = str(exc)

    thread = threading.Thread(target=poke_conn)
    thread.start()
    thread.join(2)
    assert foreign["conn_thread"] != ids["creator"]
    assert "thread" in str(foreign["conn_error"])
    assert conn.execute("SELECT 1").fetchone()[0] == 1
    conn.close()

    reader = _Reader()
    reader._transport = SimpleNamespace()
    bound = _bind_reader(reader)
    assert reader.owner_thread == ids["creator"]
    assert reader._transport.owner_thread == ids["creator"]

    def poke_reader() -> None:
        foreign["reader_thread"] = threading.get_ident()
        try:
            bound.position_risk()
        except RuntimeError as exc:
            foreign["reader_error"] = str(exc)
        try:
            _refuse_foreign(reader._transport, "transport")
        except RuntimeError as exc:
            foreign["transport_error"] = str(exc)

    other = threading.Thread(target=poke_reader)
    other.start()
    other.join(2)
    assert foreign["reader_thread"] != ids["creator"]
    assert "thread" in str(foreign["reader_error"])
    assert "thread" in str(foreign["transport_error"])
    assert bound.position_risk() == []


def test_symbol_worker_uses_its_own_connection_and_reader(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "worker.db")
    seen: dict[str, int] = {}
    reader = _Reader()
    reader._transport = SimpleNamespace()

    def build(venue: str, db: sqlite3.Connection, account_fp: str) -> tuple[_Reader, None]:
        del venue, account_fp
        seen["worker"] = threading.get_ident()
        seen["conn_owner"] = int(db.owner_thread)
        return reader, None

    try:
        run_guard_pass(conn, now_ms=WALL, factory=build)
        assert seen["worker"] != threading.get_ident()
        assert seen["conn_owner"] == seen["worker"]
        assert reader.owner_thread == seen["worker"]
        assert reader._transport.owner_thread == seen["worker"]
        with pytest.raises(RuntimeError, match="thread"):
            _refuse_foreign(reader, "reader")
        with pytest.raises(RuntimeError, match="thread"):
            _refuse_foreign(reader._transport, "transport")
    finally:
        conn.close()


def test_a_second_connection_holding_the_write_lock_does_not_hang_the_pass(tmp_path: Path) -> None:
    path = tmp_path / "busy.db"
    setup = connect(tmp_path, "busy.db")
    assert set_inert_override(setup, "quick_db_busy_ms", 500, WALL).ok
    setup.close()
    ids = {"holder": 0, "pass": 0}
    ready = threading.Event()
    release = threading.Event()

    def hold() -> None:
        ids["holder"] = threading.get_ident()
        other = sqlite3.connect(path)
        other.execute("BEGIN IMMEDIATE")
        ready.set()
        release.wait(5)
        other.rollback()
        other.close()

    holder = threading.Thread(target=hold)
    holder.start()
    assert ready.wait(2)
    done = threading.Event()

    def run() -> None:
        ids["pass"] = threading.get_ident()
        db = connect(tmp_path, "busy.db")
        try:
            run_guard_pass(db, now_ms=WALL)
        finally:
            db.close()
            done.set()

    began = time.monotonic()
    passer = threading.Thread(target=run)
    passer.start()
    assert done.wait(3)
    elapsed = time.monotonic() - began
    release.set()
    holder.join(2)
    passer.join(2)
    assert ids["holder"] != ids["pass"]
    assert elapsed < 2.5
    check = connect(tmp_path, "busy.db")
    try:
        row = check.execute("SELECT worker FROM assist_quick_heartbeat").fetchone()
        assert row is None
    finally:
        check.close()


def test_a_slow_symbol_is_abandoned_and_its_late_write_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "slow.db"
    setup, _fp = _armed(tmp_path, "slow.db")
    assert set_inert_override(setup, "quick_guard_read_timeout_s", 1, WALL).ok
    assert set_inert_override(setup, "quick_guard_symbol_budget_s", 1, WALL).ok
    assert set_inert_override(setup, "quick_trades_max_pages", 1, WALL).ok
    assert set_inert_override(setup, "quick_id_resolve_budget_s", 0, WALL).ok
    setup.close()
    release = threading.Event()
    started = threading.Event()
    finished = threading.Event()
    wrote: list[str] = []

    def build(venue: str, db: sqlite3.Connection, account_fp: str) -> tuple[_Reader, None]:
        del venue, account_fp
        reader = _Reader()

        def position_risk(*, symbol: str | None = None, timeout_s: int = 3) -> list[object]:
            del symbol, timeout_s
            started.set()
            release.wait(10)
            try:
                db.execute(
                    """
                    INSERT INTO assist_quick_heartbeat (
                        worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms
                    ) VALUES ('late', 1, 'off', 'alert', 1)
                    """
                )
                wrote.append("committed")
            except sqlite3.OperationalError as exc:
                wrote.append(str(exc))
            finally:
                finished.set()
            return []

        reader.position_risk = position_risk  # type: ignore[method-assign]
        return reader, None

    done = threading.Event()

    def run() -> None:
        db = connect(tmp_path, "slow.db")
        try:
            run_guard_pass(db, now_ms=WALL, factory=build)
        finally:
            db.close()
            done.set()

    began = time.monotonic()
    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(2)
    assert done.wait(4)
    elapsed = time.monotonic() - began
    try:
        assert elapsed < 3
        check = connect(tmp_path, "slow.db")
        try:
            details = _events(check, "guard_would_act")
            assert len(details) == 1 and "read_failed" in details[0]
            late = check.execute("SELECT worker FROM assist_quick_heartbeat WHERE worker='late'").fetchone()
            assert late is None
        finally:
            check.close()
        release.set()
        assert finished.wait(2)
        assert wrote == ["lane fenced"]
        check = connect(tmp_path, "slow.db")
        try:
            details = _events(check, "guard_would_act")
            assert len(details) == 1 and "read_failed" in details[0]
            late = check.execute("SELECT worker FROM assist_quick_heartbeat WHERE worker='late'").fetchone()
            assert late is None
        finally:
            check.close()
    finally:
        release.set()
        thread.join(2)
    del path


def test_shutdown_abandons_a_running_symbol_job(tmp_path: Path) -> None:
    setup, _fp = _armed(tmp_path, "stop.db")
    setup.close()
    stop = threading.Event()
    release = threading.Event()
    started = threading.Event()
    finished = threading.Event()
    wrote: list[str] = []

    def build(venue: str, db: sqlite3.Connection, account_fp: str) -> tuple[_Reader, None]:
        del venue, account_fp
        reader = _Reader()

        def position_risk(*, symbol: str | None = None, timeout_s: int = 3) -> list[object]:
            del symbol, timeout_s
            started.set()
            release.wait(10)
            try:
                db.execute(
                    """
                    INSERT INTO assist_quick_heartbeat (
                        worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms
                    ) VALUES ('late', 1, 'off', 'alert', 1)
                    """
                )
                wrote.append("committed")
            except sqlite3.OperationalError as exc:
                wrote.append(str(exc))
            finally:
                finished.set()
            return []

        reader.position_risk = position_risk  # type: ignore[method-assign]
        return reader, None

    done = threading.Event()

    def run() -> None:
        db = connect(tmp_path, "stop.db")
        try:
            run_guard_pass(db, now_ms=WALL, factory=build, should_stop=stop.is_set)
        finally:
            db.close()
            done.set()

    began = time.monotonic()
    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(2)
    stop.set()
    assert done.wait(2)
    elapsed = time.monotonic() - began
    try:
        assert elapsed < 1.5
        release.set()
        assert finished.wait(2)
        assert wrote == ["lane fenced"]
        check = connect(tmp_path, "stop.db")
        try:
            details = _events(check, "guard_would_act")
            assert len(details) == 1 and "read_failed" in details[0]
        finally:
            check.close()
    finally:
        release.set()
        stop.set()
        thread.join(2)


def test_outstanding_futures_stay_at_the_parallel_cap(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "cap.db")
    release = threading.Event()
    started = threading.Event()
    workers: list[int] = []
    work = LaneWork()

    def block() -> None:
        workers.append(threading.get_ident())
        if len(workers) >= 4:
            started.set()
        release.wait(5)

    futures = [work.submit(4, block) for _index in range(4)]
    assert all(item is not None for item in futures)
    assert work.submit(4, block) is None
    assert started.wait(2)
    assert len(workers) == 4
    assert threading.get_ident() not in workers
    reader = _Reader()
    try:
        run_guard_pass(conn, now_ms=WALL, factory=lambda *_args: (reader, None), lane_work=work)
        assert reader.calls == []
        assert len(work.outstanding) == 4
    finally:
        release.set()
        for future in futures:
            assert future is not None
            future.result(timeout=2)
        work.shutdown()
        conn.close()


def test_a_stuck_lane_is_fenced_before_its_replacement_starts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "restart.db"
    setup = connect(tmp_path, "restart.db")
    assert set_inert_override(setup, "quick_monitor_restart_backoff_s", 1, 5_000).ok
    setup.close()
    release = threading.Event()
    entered = threading.Event()
    replaced = threading.Event()
    old_done = threading.Event()
    late: list[str] = []
    role: dict[str, int | None] = {"stuck": None}

    def guard_pass(conn: sqlite3.Connection, **_kwargs: object) -> None:
        if role["stuck"] is None:
            role["stuck"] = threading.get_ident()
        if threading.get_ident() == role["stuck"]:
            entered.set()
            release.wait(10)
            write_heartbeat(conn, worker="guard", now_ms=1, quick_mode="off", guard_mode="alert", ok=True)
            sent = Alerter(lambda _text: 1).try_send(
                conn,
                kind="lane_crash",
                symbol="guard",
                intent="-",
                generation=0,
                now_ms=1,
            )
            late.append("sent" if sent else "alert-refused")
            _record(conn, VENUE, (GuardAction(ALERT_ONLY, "BTCUSDT", "stale_last"),), 1, 0)
            try:
                conn.execute(
                    """
                    INSERT INTO assist_quick_heartbeat (
                        worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms
                    ) VALUES ('old', 1, 'off', 'alert', 1)
                    """
                )
                late.append("wrote")
            except sqlite3.OperationalError as exc:
                late.append(str(exc))
            old_done.set()
            return
        write_heartbeat(conn, worker="guard", now_ms=9_000, quick_mode="off", guard_mode="alert", ok=True)
        replaced.set()

    def wait(_seconds: float) -> bool:
        return True

    monitor = start_quick_monitor(
        db_path=path,
        wait=wait,
        start_thread=False,
        clock=lambda: 5_000,
        guard_pass=guard_pass,
        alerter=Alerter(lambda _text: 1),
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        assert entered.wait(2)
        with caplog.at_level(logging.WARNING):
            monitor.start_lane("guard")
        assert replaced.wait(2)
        assert any(
            "did not stop within the join bound; fenced at epoch 2" in record.message
            for record in caplog.records
        )
        check = connect(tmp_path, "restart.db")
        try:
            row = check.execute(
                "SELECT updated_at_ms FROM assist_quick_heartbeat WHERE worker='guard'"
            ).fetchone()
            assert row is not None
            assert int(row["updated_at_ms"]) == 9_000
        finally:
            check.close()
        release.set()
        assert old_done.wait(2)
        assert "alert-refused" in late
        assert "lane fenced" in late
        check = connect(tmp_path, "restart.db")
        try:
            row = check.execute(
                "SELECT updated_at_ms FROM assist_quick_heartbeat WHERE worker='guard'"
            ).fetchone()
            assert int(row["updated_at_ms"]) == 9_000
            old = check.execute("SELECT worker FROM assist_quick_heartbeat WHERE worker='old'").fetchone()
            assert old is None
            assert _events(check, "guard_would_act") == []
            alert = check.execute(
                "SELECT alert_key FROM assist_quick_alert_state WHERE alert_key LIKE 'lane_crash:%'"
            ).fetchone()
            assert alert is None
        finally:
            check.close()
    finally:
        release.set()
        monitor.stop()
