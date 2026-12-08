"""Supervisor, cadence, and the jobs zero-call pin. No socket and no sleep-as-logic."""

from __future__ import annotations

import logging
import threading
from pathlib import Path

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


def test_supervisor_restarts_after_backoff_and_alerts(tmp_path: Path) -> None:
    recorded: list[float] = []
    sent: list[str] = []

    def wait(seconds: float) -> bool:
        recorded.append(seconds)
        return False

    def boom(_conn: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monitor = start_quick_monitor(
        db_path=tmp_path / "reap.db",
        wait=wait,
        start_thread=False,
        clock=lambda: 5_000,
        guard_pass=boom,
        alerter=Alerter(lambda text: sent.append(text) or 1),
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        first = monitor.thread("guard")
        for _step in range(3):
            monitor.join_lane("guard", 2)
            monitor.reap()
        second = monitor.thread("guard")
        assert first is not None and second is not None
        assert first is not second
        assert not first.is_alive()
        assert recorded == [5.0, 10.0, 20.0]
        assert monitor.crashes("guard") == 3
        assert any("เธรดเฝ้าล้มซ้ำ" in text for text in sent)
    finally:
        monitor.stop()


def test_one_healthy_pass_does_not_reset_the_crash_count(tmp_path: Path) -> None:
    state = {"n": 0}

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
        guard_pass=flaky,
        alerter=Alerter(lambda _text: 1),
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        monitor.join_lane("guard", 2)
        monitor.reap()
        monitor.join_lane("guard", 2)
        monitor.reap()
        monitor.join_lane("guard", 2)
        assert state["n"] == 3
        assert monitor.crashes("guard") == 2
        monitor.reap()
        assert monitor.crashes("guard") == 2
    finally:
        monitor.stop()


def test_three_healthy_passes_reset_the_crash_count(tmp_path: Path) -> None:
    state = {"n": 0}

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
        guard_pass=flaky,
        alerter=Alerter(lambda _text: 1),
    )
    assert monitor is not None
    try:
        monitor.start_lane("guard")
        monitor.join_lane("guard", 2)
        monitor.reap()
        monitor.join_lane("guard", 2)
        monitor.reap()
        monitor.join_lane("guard", 2)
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
        assert recorded == [1.0]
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
        assert recorded == [5.0]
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
        assert recorded == [5.0]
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
