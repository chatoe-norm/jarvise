"""Supervisor, cadence, and the jobs zero-call pin. No socket and no sleep-as-logic."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard

from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.monitor import (
    current_monitor,
    parse_guard_mode,
    reset_guard_mode_log,
    start_quick_monitor,
)
from jarvise_ingest.db import open_db

pytestmark = pytest.mark.usefixtures("_no_socket")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)
    yield
    running = current_monitor()
    if running is not None:
        running.stop()


def test_off_starts_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "off")
    assert start_quick_monitor(db_path=tmp_path / "off.db") is None
    names = {thread.name for thread in threading.enumerate()}
    assert "quick-monitor" not in names
    assert "quick-guard" not in names
    assert "quick-feed" not in names


def test_on_and_unknown_log_once_and_run_as_alert(caplog: pytest.LogCaptureFixture) -> None:
    reset_guard_mode_log()
    with caplog.at_level(logging.WARNING):
        assert parse_guard_mode(None) == "alert"
        assert parse_guard_mode("  ") == "alert"
        assert parse_guard_mode("on") == "alert"
        assert parse_guard_mode("on") == "alert"
        assert parse_guard_mode("sometimes") == "alert"
        assert parse_guard_mode("sometimes") == "alert"
    messages = [record.message for record in caplog.records if "runs as alert" in record.message]
    assert messages == [
        "JARVISE_QUICK_GUARD=on runs as alert",
        "JARVISE_QUICK_GUARD=sometimes runs as alert",
    ]


def test_feed_and_guard_cadence(tmp_path: Path) -> None:
    recorded: list[float] = []

    def wait(seconds: float) -> bool:
        recorded.append(seconds)
        return True

    monitor = start_quick_monitor(
        db_path=tmp_path / "cadence.db",
        wait=wait,
        start_thread=False,
        clock=lambda: 5_000,
    )
    assert monitor is not None
    try:
        monitor.start_lane("feed")
        monitor.join_lane("feed", 2)
        assert recorded == [30.0]
        recorded.clear()
        monitor.start_lane("guard")
        monitor.join_lane("guard", 2)
        assert recorded == [10.0]
        conn = open_db(tmp_path / "cadence.db")
        try:
            workers = {
                str(row["worker"]): str(row["guard_mode"])
                for row in conn.execute("SELECT worker, guard_mode FROM assist_quick_heartbeat")
            }
        finally:
            conn.close()
        assert workers == {"feed": "alert", "guard": "alert"}
    finally:
        monitor.stop()


def _due_restart(monitor: Any, now: dict[str, float], name: str = "guard") -> None:
    """Schedule a dead lane, then start it once its own backoff is due."""
    monitor.reap()
    due = monitor._next_restart_at[name]
    assert due is not None
    now["mono"] = float(due)
    monitor.reap()
    monitor.join_lane(name, 2)


def test_supervisor_restarts_after_backoff_and_alerts(tmp_path: Path) -> None:
    sent: list[str] = []
    now = {"mono": 0.0}

    def boom(_conn: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monitor = start_quick_monitor(
        db_path=tmp_path / "reap.db",
        wait=lambda _seconds: False,
        start_thread=False,
        clock=lambda: 5_000,
        mono=lambda: now["mono"],
        guard_pass=boom,
        alerter=Alerter(lambda text: sent.append(text) or 1),
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        first = monitor.thread("guard")
        monitor.join_lane("guard", 2)
        previous = first
        for delay in (5.0, 10.0, 20.0):
            monitor.reap()
            assert monitor._next_restart_at["guard"] == now["mono"] + delay
            now["mono"] += delay
            monitor.reap()
            monitor.join_lane("guard", 2)
            current = monitor.thread("guard")
            assert previous is not None and current is not None
            assert current is not previous
            assert not previous.is_alive()
            previous = current
        assert monitor.crashes("guard") == 3
        assert any("เธรดเฝ้าล้มซ้ำ" in text for text in sent)
    finally:
        monitor.stop()


def test_one_healthy_pass_does_not_reset_the_crash_count(tmp_path: Path) -> None:
    state = {"n": 0}
    now = {"mono": 0.0}

    def wait(_seconds: float) -> bool:
        return state["n"] >= 3

    def flaky(_conn: object, **_kwargs: object) -> None:
        state["n"] += 1
        if state["n"] < 3:
            raise RuntimeError("boom")

    monitor = start_quick_monitor(
        db_path=tmp_path / "reset.db",
        wait=wait,
        start_thread=False,
        clock=lambda: 5_000,
        mono=lambda: now["mono"],
        guard_pass=flaky,
        alerter=Alerter(lambda _text: 1),
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        monitor.join_lane("guard", 2)
        _due_restart(monitor, now)
        _due_restart(monitor, now)
        assert state["n"] == 3
        assert monitor.crashes("guard") == 2
        monitor.reap()
        assert monitor.crashes("guard") == 2
    finally:
        monitor.stop()


def test_three_healthy_passes_reset_the_crash_count(tmp_path: Path) -> None:
    state = {"n": 0}
    now = {"mono": 0.0}

    def wait(_seconds: float) -> bool:
        return state["n"] >= 5

    def flaky(_conn: object, **_kwargs: object) -> None:
        state["n"] += 1
        if state["n"] < 3:
            raise RuntimeError("boom")

    monitor = start_quick_monitor(
        db_path=tmp_path / "healthy.db",
        wait=wait,
        start_thread=False,
        clock=lambda: 5_000,
        mono=lambda: now["mono"],
        guard_pass=flaky,
        alerter=Alerter(lambda _text: 1),
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        monitor.join_lane("guard", 2)
        _due_restart(monitor, now)
        _due_restart(monitor, now)
        assert state["n"] == 5
        assert monitor.crashes("guard") == 0
    finally:
        monitor.stop()


def test_jobs_main_on_an_empty_database_builds_no_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise import jobs
    from jarvise_assist.quick_live import guard as guard_mod

    db = tmp_path / "jobs.db"
    monkeypatch.setenv("JARVISE_DB", str(db))
    monkeypatch.delenv("JARVISE_QUICK_GUARD", raising=False)
    monkeypatch.delenv("JARVISE_QUICK_EXECUTE", raising=False)
    monkeypatch.delenv("JARVISE_ASSIST_EXECUTE", raising=False)
    for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCE_API_PRIVATE_KEY_PATH"):
        monkeypatch.delenv(name, raising=False)
    built: list[int] = []

    def no_reader(*_args: object, **_kwargs: object) -> tuple[None, str]:
        built.append(1)
        return None, "reader_unavailable"

    def no_client(*_args: object, **_kwargs: object) -> None:
        built.append(1)
        raise AssertionError("client")

    monkeypatch.setattr(guard_mod, "default_reader_factory", no_reader)
    monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", no_client)
    monkeypatch.setattr(jobs, "start_listener_thread", lambda: None)
    monkeypatch.setattr(jobs, "serve", lambda port=8090: None)
    log = logging.getLogger("jarvise_assist")
    level, propagate, handlers = log.level, log.propagate, list(log.handlers)
    try:
        jobs.main()
        monitor = current_monitor()
        assert monitor is not None
        try:
            assert monitor.ready.wait(5)
            assert built == []
            conn = open_db(db)
            try:
                row = conn.execute(
                    "SELECT worker, guard_mode, quick_mode FROM assist_quick_heartbeat WHERE worker='guard'"
                ).fetchone()
            finally:
                conn.close()
            assert row["guard_mode"] == "alert"
            assert row["quick_mode"] == "off"
        finally:
            monitor.stop()
    finally:
        for handler in list(log.handlers):
            if handler not in handlers:
                log.removeHandler(handler)
                handler.close()
        log.setLevel(level)
        log.propagate = propagate


def test_open_db_failure_still_reaches_serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    from jarvise import jobs

    db = tmp_path / "boom.db"
    monkeypatch.setenv("JARVISE_DB", str(db))
    monkeypatch.delenv("JARVISE_QUICK_GUARD", raising=False)
    for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCE_API_PRIVATE_KEY_PATH"):
        monkeypatch.delenv(name, raising=False)
    callers: list[str] = []
    opened = threading.Event()

    def boom(*_args: object, **_kwargs: object) -> None:
        callers.append(threading.current_thread().name)
        opened.set()
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr("jarvise_assist.quick_live.monitor.open_db", boom)
    order: list[str] = []
    monkeypatch.setattr(jobs, "start_listener_thread", lambda: order.append("listener"))
    monkeypatch.setattr(jobs, "serve", lambda port=8090: order.append(f"serve:{port}"))
    found: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            found.append(record.getMessage())

    log = logging.getLogger("jarvise_assist")
    child = logging.getLogger("jarvise_assist.quick_live.monitor")
    handler = _Capture()
    level, propagate, handlers = log.level, log.propagate, list(log.handlers)
    child.addHandler(handler)
    child.setLevel(logging.WARNING)
    monitor = None
    try:
        jobs.main()
        assert order == ["listener", "serve:8090"]
        assert opened.wait(2)
        assert callers == ["quick-monitor"]
        monitor = current_monitor()
        assert monitor is not None
        monitor.stop()
        monitor = None
        assert any("OperationalError" in message and "locked" in message for message in found)
    finally:
        child.removeHandler(handler)
        running = current_monitor()
        if running is not None:
            running.stop()
        for item in list(log.handlers):
            if item not in handlers:
                log.removeHandler(item)
                item.close()
        log.setLevel(level)
        log.propagate = propagate


def test_a_failing_database_open_does_not_kill_the_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    recorded: list[float] = []

    def wait(seconds: float) -> bool:
        recorded.append(seconds)
        return True

    def boom(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr("jarvise_assist.quick_live.monitor.open_db", boom)
    monitor = start_quick_monitor(db_path=tmp_path / "supervisor.db", wait=wait, start_thread=True)
    assert monitor is not None
    try:
        supervisor = monitor._supervisor
        assert supervisor is not None
        supervisor.join(2)
        assert recorded == [5.0]
        assert not supervisor.is_alive()
    finally:
        monitor.stop()


def test_lane_open_failure_is_a_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    recorded: list[float] = []

    def wait(seconds: float) -> bool:
        recorded.append(seconds)
        return True

    def boom(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr("jarvise_assist.quick_live.monitor.open_owned", boom)
    monitor = start_quick_monitor(db_path=tmp_path / "lane-open.db", wait=wait, start_thread=False)
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        monitor.join_lane("guard", 2)
        monitor.reap()
        assert monitor.crashes("guard") == 1
        assert recorded == []
        assert monitor._next_restart_at["guard"] is not None
        assert monitor.thread("guard") is not None
        assert not monitor.thread("guard").is_alive()  # type: ignore[union-attr]
    finally:
        monitor.stop()


def test_a_lane_that_returns_without_a_stop_is_a_crash(tmp_path: Path) -> None:
    recorded: list[float] = []

    def wait(seconds: float) -> bool:
        recorded.append(seconds)
        return True

    monitor = start_quick_monitor(db_path=tmp_path / "bare.db", wait=wait, start_thread=False)
    assert monitor is not None
    monitor._loop = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    try:
        monitor.start_lane("guard")
        monitor.join_lane("guard", 2)
        assert monitor.crashes("guard") == 0
        monitor.reap()
        assert monitor.crashes("guard") == 1
        assert recorded == []
        assert monitor._next_restart_at["guard"] is not None
    finally:
        monitor.stop()


def test_restart_helpers_fall_back_when_the_database_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    def boom(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr("jarvise_assist.quick_live.monitor.open_db", boom)
    monitor = start_quick_monitor(db_path=tmp_path / "helpers.db", start_thread=False)
    assert monitor is not None
    try:
        assert monitor._restart_backoff() == 5
        assert monitor._restart_alert_after() == 3
        assert monitor._healthy_reset() == 3
        monitor._crashes["guard"] = 8
        assert monitor._restart_delay("guard") == 300.0
        monitor._maybe_alert("guard")
    finally:
        monitor.stop()


def test_a_flapping_feed_does_not_delay_the_guard_restart(tmp_path: Path) -> None:
    now = {"mono": 0.0}

    def boom(_conn: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monitor = start_quick_monitor(
        db_path=tmp_path / "flap.db",
        wait=lambda _seconds: True,
        start_thread=False,
        clock=lambda: 5_000,
        mono=lambda: now["mono"],
        guard_pass=boom,
        feed_pass=boom,
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        monitor.start_lane("feed")
        monitor.join_lane("guard", 2)
        monitor.join_lane("feed", 2)
        guard = monitor.thread("guard")
        feed = monitor.thread("feed")
        monitor._crashes["feed"] = 8
        monitor.reap()
        assert monitor._next_restart_at["guard"] == 5.0
        assert monitor._next_restart_at["feed"] == 300.0
        now["mono"] = 5.0
        monitor.reap()
        assert monitor.thread("guard") is not guard
        assert monitor.thread("feed") is feed
    finally:
        monitor.stop()


def test_lane_passes_do_not_open_the_database_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = {"n": 0}

    def counting(path: Path) -> object:
        opened["n"] += 1
        return open_db(path)

    monkeypatch.setattr("jarvise_assist.quick_live.monitor.open_db", counting)
    state = {"n": 0}
    monitor = start_quick_monitor(
        db_path=tmp_path / "opens.db",
        wait=lambda _seconds: state["n"] >= 4,
        start_thread=False,
        clock=lambda: 5_000,
        guard_pass=lambda _conn, **_kwargs: state.__setitem__("n", state["n"] + 1),
        feed_pass=lambda _conn, **_kwargs: None,
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        monitor.join_lane("guard", 2)
        assert state["n"] == 4
        assert opened["n"] == 1
    finally:
        monitor.stop()


def test_database_open_retries_and_logs_once_per_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import sqlite3

    def boom(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr("jarvise_assist.quick_live.monitor.open_db", boom)
    monitor = start_quick_monitor(
        db_path=tmp_path / "retry.db",
        wait=lambda _seconds: True,
        start_thread=False,
        guard_pass=lambda _conn, **_kwargs: None,
        feed_pass=lambda _conn, **_kwargs: None,
    )
    assert monitor is not None
    try:
        with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.monitor"):
            assert monitor._step() == 5.0
            assert monitor._step() == 10.0
            assert monitor._step() == 20.0
        failed = [record.message for record in caplog.records if "database failed" in record.message]
        assert failed == ["quick monitor database failed: OperationalError: locked"]
        monkeypatch.setattr("jarvise_assist.quick_live.monitor.open_db", open_db)
        assert monitor._step() == 1.0
        assert monitor._db_fails == 0
        monkeypatch.setattr("jarvise_assist.quick_live.monitor.open_db", boom)
        monitor._db_ready = False
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.monitor"):
            assert monitor._step() == 5.0
        again = [record.message for record in caplog.records if "database failed" in record.message]
        assert again == ["quick monitor database failed: OperationalError: locked"]
    finally:
        monitor.stop()


def test_open_db_closes_when_migrate_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    closed = {"n": 0}

    class _Conn:
        def close(self) -> None:
            closed["n"] += 1

    monkeypatch.setattr("jarvise_ingest.db.connect", lambda _path: _Conn())

    def migrate(_conn: object) -> None:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr("jarvise_ingest.db.migrate", migrate)
    with pytest.raises(sqlite3.OperationalError):
        open_db(tmp_path / "leak.db")
    assert closed["n"] == 1


def test_a_stuck_lane_is_fenced_and_restarted(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from jarvise_assist.quick_live.repo import set_inert_override

    release = threading.Event()
    entered = threading.Event()
    clock = {"ms": 5_000}
    sent: list[str] = []
    db = tmp_path / "stuck.db"

    def guard(_conn: object, **_kwargs: object) -> None:
        entered.set()
        release.wait()

    monitor = start_quick_monitor(
        db_path=db,
        wait=lambda _seconds: False,
        start_thread=False,
        clock=lambda: clock["ms"],
        guard_pass=guard,
        feed_pass=lambda _conn, **_kwargs: None,
        alerter=Alerter(lambda text: sent.append(text) or 1),
    )
    assert monitor is not None
    setup = open_db(db)
    try:
        assert set_inert_override(setup, "quick_monitor_restart_backoff_s", 1, 5_000).ok
        assert set_inert_override(setup, "quick_monitor_restart_alert_after", 1, 5_000).ok
    finally:
        setup.close()
    try:
        monitor.start_lane("guard")
        assert entered.wait(2)
        first = monitor.thread("guard")
        epoch = monitor._fences["guard"].token()
        # Older than the guard interval (10s) plus quick_sla_crash_s (75s).
        clock["ms"] += 90_000
        with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.monitor"):
            monitor.reap()
        second = monitor.thread("guard")
        assert first is not None and second is not None
        assert first is not second
        assert first.is_alive()
        assert monitor._fences["guard"].token() == epoch + 1
        assert any("เธรดเฝ้าล้มซ้ำ" in text for text in sent)
        assert any("stalled" in record.message for record in caplog.records)
    finally:
        release.set()
        monitor.stop()


def test_a_long_feed_interval_is_not_stuck_and_a_blocked_lane_is(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from jarvise_assist.quick_live.repo import set_inert_override

    release_feed = threading.Event()
    release_guard = threading.Event()
    feed_waiting = threading.Event()
    guard_entered = threading.Event()
    clock = {"ms": 5_000}
    waits: list[float] = []
    db = tmp_path / "healthy-feed.db"

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        feed_waiting.set()
        release_feed.wait()
        return False

    def guard(_conn: object, **_kwargs: object) -> None:
        guard_entered.set()
        release_guard.wait()

    monitor = start_quick_monitor(
        db_path=db,
        wait=wait,
        start_thread=False,
        clock=lambda: clock["ms"],
        guard_pass=guard,
        feed_pass=lambda _conn, **_kwargs: None,
    )
    assert monitor is not None
    setup = open_db(db)
    try:
        assert set_inert_override(setup, "quick_feed_interval_s", 120, 5_000).ok
        assert set_inert_override(setup, "quick_monitor_restart_backoff_s", 1, 5_000).ok
    finally:
        setup.close()
    try:
        monitor.start_lane("feed")
        assert feed_waiting.wait(2)
        assert waits == [120.0]
        feed = monitor.thread("feed")
        clock["ms"] += 80_000
        with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.monitor"):
            monitor.reap()
        assert monitor.thread("feed") is feed
        assert not any("stalled" in record.message for record in caplog.records)
        monitor.start_lane("guard")
        assert guard_entered.wait(2)
        guard_thread = monitor.thread("guard")
        clock["ms"] += 90_000
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.monitor"):
            monitor.reap()
        assert monitor.thread("feed") is feed
        replaced = monitor.thread("guard")
        assert guard_thread is not None and replaced is not None
        assert guard_thread is not replaced
        assert any("stalled" in record.message for record in caplog.records)
    finally:
        release_feed.set()
        release_guard.set()
        monitor.stop()


def test_lane_interval_wait_honors_the_lane_stop(tmp_path: Path) -> None:
    monitor = start_quick_monitor(
        db_path=tmp_path / "pause.db",
        wait=lambda _seconds: False,
        start_thread=False,
    )
    assert monitor is not None
    done = threading.Event()

    def pause() -> None:
        assert monitor._pause_lane("feed", 120) is True
        done.set()

    monitor._wait_fn = None
    monitor._lane_stop["feed"].set()
    thread = threading.Thread(target=pause)
    thread.start()
    try:
        assert done.wait(1)
    finally:
        monitor._stop.set()
        monitor._lane_stop["feed"].set()
        thread.join(2)
        monitor.stop()


def test_stall_checks_connect_on_the_cache_period(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import math

    from jarvise_assist.quick_live.monitor import _STALL_CACHE_S
    from jarvise_ingest.db import connect as real_connect

    release = threading.Event()
    entered = {"guard": threading.Event(), "feed": threading.Event()}
    mono = {"t": 0.0}
    connects = {"n": 0}

    def hold(name: str):
        def body(_conn: object, **_kwargs: object) -> None:
            entered[name].set()
            release.wait()

        return body

    def counting(path: Path):
        connects["n"] += 1
        return real_connect(path)

    monitor = start_quick_monitor(
        db_path=tmp_path / "stall-cache.db",
        wait=lambda _seconds: False,
        start_thread=False,
        clock=lambda: 5_000,
        mono=lambda: mono["t"],
        guard_pass=hold("guard"),
        feed_pass=hold("feed"),
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        monitor.start_lane("feed")
        assert entered["guard"].wait(2)
        assert entered["feed"].wait(2)
        monkeypatch.setattr("jarvise_ingest.db.connect", counting)
        connects["n"] = 0
        ticks = 65
        for step in range(ticks):
            mono["t"] = float(step)
            monitor._restart_stuck()
        assert connects["n"] <= math.ceil(ticks / _STALL_CACHE_S)
        assert connects["n"] == math.ceil(ticks / _STALL_CACHE_S)
    finally:
        release.set()
        monitor.stop()


def test_stall_setting_failure_logs_once_per_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import sqlite3

    from jarvise_ingest.db import connect as real_connect

    release = threading.Event()
    entered = threading.Event()
    mono = {"t": 0.0}
    failing = {"on": True}

    def guard(_conn: object, **_kwargs: object) -> None:
        entered.set()
        release.wait()

    def counting(path: Path):
        if failing["on"]:
            raise sqlite3.OperationalError("locked")
        return real_connect(path)

    monitor = start_quick_monitor(
        db_path=tmp_path / "stall-log.db",
        wait=lambda _seconds: False,
        start_thread=False,
        clock=lambda: 5_000,
        mono=lambda: mono["t"],
        guard_pass=guard,
        feed_pass=lambda _conn, **_kwargs: None,
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        assert entered.wait(2)
        monkeypatch.setattr("jarvise_ingest.db.connect", counting)
        with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.monitor"):
            monitor._restart_stuck()
            monitor._restart_stuck()
            mono["t"] = 30.0
            monitor._restart_stuck()
        failed = [record.message for record in caplog.records if "setting failed" in record.message]
        assert failed == ["quick monitor setting failed: OperationalError: locked"]
        failing["on"] = False
        mono["t"] = 60.0
        monitor._restart_stuck()
        failing["on"] = True
        caplog.clear()
        mono["t"] = 90.0
        with caplog.at_level(logging.WARNING, logger="jarvise_assist.quick_live.monitor"):
            monitor._restart_stuck()
        again = [record.message for record in caplog.records if "setting failed" in record.message]
        assert again == ["quick monitor setting failed: OperationalError: locked"]
    finally:
        release.set()
        monitor.stop()


def test_a_hung_send_does_not_block_start_lane(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.repo import set_inert_override

    release = threading.Event()
    started = threading.Event()
    db = tmp_path / "hung-send.db"

    def send(text: str, timeout_s: float = 3) -> int:
        del text, timeout_s
        started.set()
        release.wait()
        return 1

    alerter = Alerter(send)

    def guard(conn: Any, **_kwargs: object) -> None:
        alerter.try_send(
            conn,
            kind="unprotected",
            symbol="BTCUSDT",
            intent="-",
            generation=1,
            now_ms=5_000,
        )

    monitor = start_quick_monitor(
        db_path=db,
        wait=lambda _seconds: False,
        start_thread=False,
        clock=lambda: 5_000,
        guard_pass=guard,
        feed_pass=lambda _conn, **_kwargs: None,
        alerter=alerter,
    )
    assert monitor is not None
    setup = open_db(db)
    try:
        assert set_inert_override(setup, "quick_monitor_restart_backoff_s", 1, 5_000).ok
    finally:
        setup.close()
    finished = threading.Event()

    def replace() -> None:
        monitor.start_lane("guard")
        finished.set()

    replacer: threading.Thread | None = None
    try:
        monitor.start_lane("guard")
        assert started.wait(2)
        replacer = threading.Thread(target=replace)
        replacer.start()
        assert finished.wait(3)
    finally:
        release.set()
        if replacer is not None:
            replacer.join(2)
        monitor.stop()
