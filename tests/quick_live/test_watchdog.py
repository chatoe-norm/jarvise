"""Quick watchdog. DB reads, claim-then-send, no socket."""

from __future__ import annotations

import ast
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect
from tests.quick_live.test_feed import _stamp
from tests.quick_live.test_ledger import VENUE, WALL, ExchangeBook, _account, _admit

from jarvise_assist.quick_live.alerts import alert_key
from jarvise_assist.quick_live.repo import append_event_in_tx, set_inert_override
from jarvise_ingest.db import open_db
from jarvise_obs.metrics import snapshot_for_tests
from jarvise_web import quick_watchdog as watchdog_mod
from jarvise_web.quick_watchdog import (
    GUARD_KIND,
    QuickWatchdog,
    open_readonly,
    poll_once,
    start_quick_watchdog,
)

pytestmark = pytest.mark.usefixtures("_no_socket")

NOW = WALL + 40_000
MISS_MS = 30_000
GUARD_KEY = alert_key(GUARD_KIND, "-", "-", 0)
_ROOT = Path(__file__).resolve().parents[2]


def _ban_key(venue: str) -> str:
    return alert_key("rate_ban", venue, "-", 0)


def _cool_key(venue: str) -> str:
    return alert_key("rate_cooldown", venue, "-", 0)


@pytest.fixture(autouse=True)
def _reset_watchdog_memory() -> None:
    reset = getattr(watchdog_mod, "reset_watchdog_state", None)
    if reset is not None:
        reset()
    yield
    if reset is None:
        return
    current = getattr(watchdog_mod, "_CURRENT", None)
    if current is not None and current.thread is not None:
        current.stop()
        current.thread.join(timeout=1)
    reset()


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "BINANCE_API_KEY",
        "BINANCE_API_SECRET",
        "BINANCE_API_PRIVATE_KEY_PATH",
        "BINANCE_TRADE_API_KEY",
        "BINANCE_TRADE_PRIVATE_KEY_PATH",
        "REDIS_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def _prepare(tmp_path: Path, name: str, *, armed: bool) -> tuple[Path, sqlite3.Connection, str]:
    if not armed:
        conn = connect(tmp_path, name)
        return tmp_path / name, conn, ""
    conn, fp = _account(tmp_path, name)
    assert _admit(conn, ExchangeBook(), fp).ok
    _stamp(conn, fp)
    return tmp_path / name, conn, fp


def _beat(
    conn: sqlite3.Connection,
    updated_at: int,
    *,
    guard_mode: str = "alert",
    last_ok: int | None = None,
    worker: str = "guard",
) -> None:
    stamp = updated_at if last_ok is None else last_ok
    conn.execute(
        """
        INSERT INTO assist_quick_heartbeat (
            worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms
        ) VALUES (?, ?, 'dryrun', ?, ?)
        ON CONFLICT(worker) DO UPDATE SET
            last_ok_ms=excluded.last_ok_ms,
            quick_mode=excluded.quick_mode,
            guard_mode=excluded.guard_mode,
            updated_at_ms=excluded.updated_at_ms
        """,
        (worker, stamp, guard_mode, updated_at),
    )
    conn.commit()


def _scope(conn: sqlite3.Connection, value: str) -> None:
    assert set_inert_override(conn, "quick_watchdog_scope", value, WALL).ok


def _repeat(conn: sqlite3.Connection, minutes: int) -> None:
    assert set_inert_override(conn, "quick_alert_repeat_min", minutes, WALL).ok


def _raw_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES (?, ?, 'test', ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (key, value, WALL),
    )
    conn.commit()


def _rate(
    conn: sqlite3.Connection,
    *,
    ban_until: int | None,
    cooldown_until: int | None,
) -> None:
    conn.execute("DELETE FROM assist_quick_rate_state")
    conn.execute(
        """
        INSERT INTO assist_quick_rate_state (
            venue, scope, scope_id, kind, interval_s, used,
            cooldown_until_ms, ban_until_ms, updated_at_ms
        ) VALUES ('demo', 'ip', 'edge-1', 'ip_weight', 60, 1, ?, ?, ?)
        """,
        (cooldown_until, ban_until, NOW),
    )
    conn.commit()


def _rate_upsert(
    conn: sqlite3.Connection,
    venue: str,
    *,
    ban_until: int | None,
    cooldown_until: int | None,
    scope_id: str = "edge-1",
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_rate_state (
            venue, scope, scope_id, kind, interval_s, used,
            cooldown_until_ms, ban_until_ms, updated_at_ms
        ) VALUES (?, 'ip', ?, 'ip_weight', 60, 1, ?, ?, ?)
        ON CONFLICT(venue, scope, scope_id, kind, interval_s) DO UPDATE SET
            cooldown_until_ms=excluded.cooldown_until_ms,
            ban_until_ms=excluded.ban_until_ms,
            updated_at_ms=excluded.updated_at_ms
        """,
        (venue, scope_id, cooldown_until, ban_until, NOW),
    )
    conn.commit()


def _clone_account(conn: sqlite3.Connection, venue: str) -> None:
    row = conn.execute("SELECT * FROM assist_quick_account").fetchone()
    assert row is not None
    columns = list(row.keys())
    values = [venue if column == "venue" else row[column] for column in columns]
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    conn.execute(f"INSERT INTO assist_quick_account ({names}) VALUES ({marks})", values)
    conn.commit()


def _lease_ms(timeout_s: int = 1) -> int:
    return watchdog_mod._claim_lease_ms(timeout_s)


def _mono_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Injectable monotonic clock. Tests advance it; the wall clock stays separate."""
    clock = {"now": 10_000.0}

    def monotonic() -> float:
        return clock["now"]

    monkeypatch.setattr(watchdog_mod, "_monotonic", monotonic)
    return clock


def _mono_elapsed(clock: dict[str, float], elapsed_ms: int) -> None:
    started = watchdog_mod._ACCEPTED_MONO[GUARD_KEY]
    clock["now"] = started + elapsed_ms / 1000


def _sent(path: Path, now_ms: int, send=None) -> list[str]:
    got: list[str] = []

    def capture(text: str) -> int:
        got.append(text)
        if send is None:
            return 1
        return send(text)

    poll_once(path, now_ms=now_ms, send=capture)
    return got


def _alert(path: Path, key: str) -> sqlite3.Row | None:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT claim_ms, last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
            (key,),
        ).fetchone()
    finally:
        conn.close()


def test_stale_armed_alerts_once_and_repeats_only_after_cooldown(tmp_path: Path) -> None:
    path, conn, fp = _prepare(tmp_path, "stale.db", armed=True)
    _repeat(conn, 1)
    _beat(conn, NOW - 35_001)
    conn.close()
    first = _sent(path, NOW)
    assert first == [first[0]]
    assert "🚨 guard หยุดทำงาน" in first[0]
    assert "BTCUSDT" in first[0]
    assert fp not in first[0]
    assert fp not in GUARD_KEY
    assert _sent(path, NOW + 59_999) == []
    again = _sent(path, NOW + 60_000)
    assert len(again) == 1
    assert "🚨 guard หยุดทำงาน" in again[0]


def test_restart_inside_the_cooldown_does_not_send_again(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "restart.db", armed=True)
    _repeat(conn, 5)
    _beat(conn, NOW - 35_001)
    conn.close()
    assert len(_sent(path, NOW)) == 1
    assert _sent(path, NOW + 1_000) == []
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["last_sent_ms"] == NOW


def test_no_armed_trade_is_silent_for_scope_armed(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "gap.db", armed=False)
    _beat(conn, NOW - 35_001)
    conn.close()
    assert _sent(path, NOW) == []


def test_deploy_gap_with_an_armed_row_alerts_once(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "gap-armed.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    assert len(_sent(path, NOW)) == 1
    assert _sent(path, NOW + 1_000) == []


def test_stale_off_row_alerts_when_a_trade_is_armed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    path, conn, _fp = _prepare(tmp_path, "off.db", armed=True)
    _beat(conn, NOW - 35_001, guard_mode="off")
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "🚨 guard หยุดทำงาน" in sent[0]


def test_env_off_does_not_hide_a_stale_alert_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "off")
    path, conn, _fp = _prepare(tmp_path, "env.db", armed=True)
    _beat(conn, NOW - 35_001, guard_mode="alert")
    conn.close()
    assert len(_sent(path, NOW)) == 1


@pytest.mark.parametrize("age_ms", [MISS_MS - 1, MISS_MS, MISS_MS + 1])
def test_staleness_boundary_uses_updated_at(tmp_path: Path, age_ms: int) -> None:
    path, conn, _fp = _prepare(tmp_path, f"edge-{age_ms}.db", armed=True)
    _beat(conn, NOW - age_ms)
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == (0 if age_ms < MISS_MS else 1)


def test_clock_going_backwards_does_not_alert(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "skew.db", armed=True)
    _beat(conn, NOW + 5_000)
    conn.close()
    assert _sent(path, NOW) == []


def test_fresh_updated_at_stays_quiet_when_last_ok_is_old(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "alive.db", armed=True)
    _beat(conn, NOW, last_ok=NOW - 1_000_000)
    conn.close()
    assert _sent(path, NOW) == []


def test_missing_heartbeat_alerts_once_when_a_trade_is_armed(tmp_path: Path) -> None:
    path, conn, fp = _prepare(tmp_path, "missing-armed.db", armed=True)
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "🚨 guard หยุดทำงาน" in sent[0]
    assert "ไม่มีแถว" in sent[0]
    assert "BTCUSDT" in sent[0]
    assert "Quick" not in sent[0]
    assert fp not in sent[0]
    assert _alert(path, GUARD_KEY) is not None
    assert _alert(path, alert_key("heartbeat_unreadable", "-", "-", 0)) is None


def test_missing_heartbeat_alerts_when_armed_state_is_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, _fp = _prepare(tmp_path, "missing-indet.db", armed=True)
    conn.close()

    def boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise RuntimeError("ledger")

    monkeypatch.setattr("jarvise_assist.quick_live.armed.armed_rows", boom)
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "ไม่มีแถว" in sent[0]
    assert "Quick" in sent[0]
    assert "อ่าน heartbeat" not in sent[0]
    assert _alert(path, GUARD_KEY) is not None
    assert _alert(path, alert_key("heartbeat_unreadable", "-", "-", 0)) is None


def test_missing_heartbeat_stays_silent_when_nothing_is_armed(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "missing-quiet.db", armed=False)
    conn.close()
    assert _sent(path, NOW) == []


def test_missing_heartbeat_still_alerts_in_scope_always(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "missing-always.db", armed=False)
    _scope(conn, "always")
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "ไม่มีแถว" in sent[0]
    assert "Quick" in sent[0]


def test_missing_row_shares_the_guard_cooldown_with_a_later_stale_row(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "missing-cool.db", armed=True)
    _repeat(conn, 5)
    conn.close()
    first = _sent(path, NOW)
    assert len(first) == 1
    assert "ไม่มีแถว" in first[0]
    assert "BTCUSDT" in first[0]
    assert _sent(path, NOW + 1_000) == []
    conn = sqlite3.connect(path)
    _beat(conn, NOW - 35_001)
    conn.close()
    assert _sent(path, NOW + 2_000) == []
    conn = sqlite3.connect(path)
    _beat(conn, NOW + 3_000)
    conn.close()
    assert _sent(path, NOW + 3_000) == []
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["last_sent_ms"] == NOW


def test_always_alerts_on_a_stale_row_with_nothing_armed(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "always.db", armed=False)
    _scope(conn, "always")
    _beat(conn, NOW - 35_001)
    conn.close()
    assert len(_sent(path, NOW)) == 1


def test_a_feed_row_is_not_the_guard_heartbeat(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "feed.db", armed=True)
    _beat(conn, NOW, worker="feed")
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "ไม่มีแถว" in sent[0]
    assert "BTCUSDT" in sent[0]


def test_flapping_heartbeat_sends_once_until_the_cooldown_ends(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "flap.db", armed=True)
    _repeat(conn, 5)
    conn.close()
    sends = 0
    for step in range(6):
        conn = sqlite3.connect(path)
        stale = step % 2 == 0
        _beat(conn, NOW - 35_001 if stale else NOW + step)
        conn.close()
        sends += len(_sent(path, NOW + step))
    assert sends == 1
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["last_sent_ms"] == NOW
    conn = sqlite3.connect(path)
    _beat(conn, NOW - 35_001)
    conn.close()
    assert _sent(path, NOW + 5 * 60_000 - 1) == []
    assert len(_sent(path, NOW + 5 * 60_000)) == 1


def test_second_poll_during_an_in_flight_send_does_not_double_alert(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "race.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    sent: list[str] = []
    entered = threading.Event()
    release = threading.Event()

    def send(text: str) -> int:
        sent.append(text)
        if len(sent) == 1:
            entered.set()
            assert release.wait(timeout=2)
        return 1

    worker = threading.Thread(target=lambda: poll_once(path, now_ms=NOW, send=send))
    worker.start()
    assert entered.wait(timeout=2)
    poll_once(path, now_ms=NOW, send=send)
    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert len(sent) == 1


def test_soft_fail_releases_the_claim_and_the_next_poll_sends(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "none.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    first = _sent(path, NOW, send=lambda _text: None)
    assert len(first) == 1
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["claim_ms"] is None
    assert row["last_sent_ms"] is None
    second = _sent(path, NOW + 1, send=lambda _text: 7)
    assert len(second) == 1


def test_send_raising_releases_the_claim_and_the_poll_survives(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "raise.db", armed=True)
    assert set_inert_override(conn, "quick_watchdog_poll_s", 2, WALL).ok
    _beat(conn, NOW - 35_001)
    conn.close()
    calls = {"n": 0}

    def send(_text: str) -> int:
        calls["n"] += 1
        raise RuntimeError("down")

    poll_once(path, now_ms=NOW, send=send)
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["claim_ms"] is None
    waits: list[float] = []

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return True

    dog = QuickWatchdog(path, clock=lambda: NOW, wait=wait, send=send)
    dog._loop()
    assert calls["n"] == 2
    assert waits == [2.0]


def test_telegram_unset_is_logged_and_does_not_stick(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path, conn, _fp = _prepare(tmp_path, "unset.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    caplog.set_level(logging.WARNING, logger="jarvise_web.quick_watchdog")
    poll_once(path, now_ms=NOW)
    poll_once(path, now_ms=NOW + 1)
    unset = [rec.message for rec in caplog.records if "unset" in rec.message]
    assert len(unset) == 1
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["claim_ms"] is None
    assert row["last_sent_ms"] is None


@pytest.mark.parametrize("kind", ["ban", "cooldown"])
def test_rate_hold_repeats_only_after_the_cooldown(tmp_path: Path, kind: str) -> None:
    path, conn, fp = _prepare(tmp_path, f"rate-{kind}.db", armed=True)
    _repeat(conn, 5)
    _beat(conn, NOW)
    if kind == "ban":
        _rate(conn, ban_until=NOW + 60_000, cooldown_until=None)
        token = "418 ban"
        key = _ban_key("demo")
        column = "ban_until_ms"
    else:
        _rate(conn, ban_until=None, cooldown_until=NOW + 60_000)
        token = "cooldown/429"
        key = _cool_key("demo")
        column = "cooldown_until_ms"
    conn.close()
    first = _sent(path, NOW)
    assert len(first) == 1
    assert token in first[0]
    assert "edge-1" not in first[0]
    assert fp not in first[0]
    assert _sent(path, NOW + 1_000) == []
    conn = sqlite3.connect(path)
    conn.execute(f"UPDATE assist_quick_rate_state SET {column}=?", (NOW - 1,))
    conn.commit()
    conn.close()
    assert _sent(path, NOW + 1_001) == []
    row = _alert(path, key)
    assert row is not None
    assert row["last_sent_ms"] == NOW
    conn = sqlite3.connect(path)
    if kind == "ban":
        _rate(conn, ban_until=NOW + 120_000, cooldown_until=None)
    else:
        _rate(conn, ban_until=None, cooldown_until=NOW + 120_000)
    conn.close()
    assert _sent(path, NOW + 1_002) == []
    conn = sqlite3.connect(path)
    later = NOW + 5 * 60_000
    _beat(conn, later)
    if kind == "ban":
        _rate(conn, ban_until=later + 60_000, cooldown_until=None)
    else:
        _rate(conn, ban_until=None, cooldown_until=later + 60_000)
    conn.close()
    again = _sent(path, later)
    assert len(again) == 1
    assert ("418 ban" if kind == "ban" else "cooldown/429") in again[0]


def test_readonly_connection_rejects_a_write(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "ro.db", armed=False)
    conn.close()
    ro = open_readonly(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO assist_quick_alert_state (alert_key) VALUES ('x')")
    finally:
        ro.close()
    missing = tmp_path / "missing-ro.db"
    with pytest.raises(sqlite3.OperationalError):
        open_readonly(missing)
    assert not missing.exists()


def test_empty_db_makes_no_telegram_call_and_no_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, _fp = _prepare(tmp_path, "empty.db", armed=False)
    conn.close()
    opened: list[bool] = []
    real = sqlite3.connect

    def spy(*args: object, **kwargs: object) -> sqlite3.Connection:
        opened.append(bool(kwargs.get("uri")))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite3, "connect", spy)
    assert _sent(path, NOW) == []
    assert opened == [True]


def test_unreadable_scope_falls_back_to_armed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path, conn, _fp = _prepare(tmp_path, "bad-scope.db", armed=False)
    _raw_setting(conn, "quick_watchdog_scope", "nope")
    _beat(conn, NOW - 35_001)
    conn.close()
    caplog.set_level(logging.WARNING, logger="jarvise_web.quick_watchdog")
    assert _sent(path, NOW) == []
    assert any("setting" in rec.message for rec in caplog.records)


def test_unreadable_miss_multiple_uses_the_default(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "bad-mult.db", armed=True)
    _raw_setting(conn, "quick_hb_miss_mult", "nope")
    _beat(conn, NOW - 25_000)
    conn.close()
    assert _sent(path, NOW) == []
    conn = sqlite3.connect(path)
    _beat(conn, NOW - MISS_MS)
    conn.close()
    assert len(_sent(path, NOW)) == 1


def test_each_poll_reads_the_clock_once(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "clock.db", armed=False)
    conn.close()
    reads = {"n": 0}

    def clock() -> int:
        reads["n"] += 1
        return NOW

    dog = QuickWatchdog(path, clock=clock, wait=lambda _seconds: True, send=lambda _text: 1)
    dog._loop()
    assert reads["n"] == 1


def test_thread_is_a_daemon_and_stop_does_not_block(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "daemon.db", armed=False)
    conn.close()
    started = threading.Event()
    release = threading.Event()

    def wait(_seconds: float) -> bool:
        started.set()
        release.wait(timeout=2)
        return True

    dog = QuickWatchdog(path, clock=lambda: NOW, wait=wait, send=lambda _text: 1)
    dog.start()
    assert dog.thread is not None
    assert dog.thread.daemon
    assert dog.thread.name == "quick-watchdog"
    assert started.wait(timeout=1)
    began = time.monotonic()
    dog.stop()
    assert time.monotonic() - began < 0.2
    release.set()
    dog.thread.join(timeout=1)
    assert not dog.thread.is_alive()


def test_a_crashed_poll_restarts_after_backoff(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "crash.db", armed=False)
    assert set_inert_override(conn, "quick_watchdog_poll_s", 2, WALL).ok
    conn.close()
    calls = {"n": 0}
    waits: list[float] = []

    def poll() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return calls["n"] >= 2

    dog = QuickWatchdog(path, clock=lambda: NOW, wait=wait, send=lambda _text: 1, poll=poll)
    dog._loop()
    assert calls["n"] == 2
    assert waits[0] == 5.0


def test_start_is_idle_under_pytest(tmp_path: Path) -> None:
    assert start_quick_watchdog(db_path=tmp_path / "idle.db") is None
    assert "quick-watchdog" not in [item.name for item in threading.enumerate()]


def test_app_registers_one_call() -> None:
    text = (_ROOT / "src/jarvise_web/app.py").read_text()
    assert text.count("start_quick_watchdog()") == 1


def test_watchdog_module_is_db_only() -> None:
    path = _ROOT / "src/jarvise_web/quick_watchdog.py"
    tree = ast.parse(path.read_text())
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    banned = (
        "quick_live.transport",
        "quick_live.client",
        "quick_live.ledger",
        "quick_live.execute",
        "quick_live.repo",
        "jarvise_ingest.db",
        "redis",
    )
    for name in modules:
        for item in banned:
            assert item not in name
    text = path.read_text()
    assert "armed_rows(" in text
    assert "mode=ro" in text
    assert "signed_read" not in text
    assert "deliver_signed" not in text
    assert "callback_data" not in text
    assert "reply_markup" not in text
    assert "import httpx" in text
    assert "httpx.Client" in text


def test_rate_table_error_does_not_drop_a_guard_alert(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "rate-down.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.execute("ALTER TABLE assist_quick_rate_state RENAME TO assist_quick_rate_state_hidden")
    conn.commit()
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "🚨 guard หยุดทำงาน" in sent[0]


def test_heartbeat_table_error_does_not_drop_a_rate_alert(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "hb-down.db", armed=True)
    _rate(conn, ban_until=NOW + 60_000, cooldown_until=None)
    conn.execute("ALTER TABLE assist_quick_heartbeat RENAME TO assist_quick_heartbeat_hidden")
    conn.commit()
    conn.close()
    sent = _sent(path, NOW)
    assert any("418 ban" in text for text in sent)
    assert any("อ่าน heartbeat" in text for text in sent)
    assert _alert(path, alert_key("heartbeat_unreadable", "-", "-", 0)) is not None


def test_armed_rows_value_error_twice_still_alerts_with_quick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, _fp = _prepare(tmp_path, "armed-value.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()

    def boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise ValueError("override")

    monkeypatch.setattr("jarvise_assist.quick_live.armed.armed_rows", boom)
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "Quick" in sent[0]


def test_armed_rows_runtime_error_still_alerts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, conn, _fp = _prepare(tmp_path, "armed-runtime.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()

    def boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise RuntimeError("ledger")

    monkeypatch.setattr("jarvise_assist.quick_live.armed.armed_rows", boom)
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "Quick" in sent[0]


def test_one_bad_account_does_not_hide_another(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, conn, _fp = _prepare(tmp_path, "two-accounts.db", armed=True)
    _clone_account(conn, "live")
    _beat(conn, NOW - 35_001)
    conn.close()

    def selective(*args: object, **_kwargs: object) -> tuple[str, ...]:
        venue = str(args[1])
        if venue == "live":
            raise RuntimeError("live account")
        return ("BTCUSDT",)

    monkeypatch.setattr("jarvise_assist.quick_live.armed.armed_rows", selective)
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "BTCUSDT" in sent[0]


def test_armed_failure_is_logged_once_per_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path, conn, _fp = _prepare(tmp_path, "armed-log.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()

    def boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise RuntimeError("ledger")

    monkeypatch.setattr("jarvise_assist.quick_live.armed.armed_rows", boom)
    caplog.set_level(logging.WARNING, logger="jarvise_web.quick_watchdog")
    assert len(_sent(path, NOW)) == 1
    assert len(_sent(path, NOW + 1)) == 0
    armed = [rec.message for rec in caplog.records if "armed" in rec.message]
    assert len(armed) == 1


def test_off_row_with_nothing_armed_is_silent_in_scope_always(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "off-always.db", armed=False)
    _scope(conn, "always")
    _beat(conn, NOW - 35_001, guard_mode="off")
    conn.close()
    assert _sent(path, NOW) == []


def test_unarmed_rate_hold_follows_scope(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "rate-scope.db", armed=False)
    _beat(conn, NOW)
    _rate(conn, ban_until=NOW + 60_000, cooldown_until=None)
    conn.close()
    assert _sent(path, NOW) == []
    conn = open_db(path)
    _scope(conn, "always")
    conn.close()
    sent = _sent(path, NOW + 1)
    assert len(sent) == 1
    assert "418 ban" in sent[0]
    assert "guard หยุดทำงาน" not in sent[0]


def test_live_ban_alerts_after_a_demo_cooldown(tmp_path: Path) -> None:
    path, conn, fp = _prepare(tmp_path, "venues.db", armed=True)
    _repeat(conn, 5)
    _beat(conn, NOW)
    _rate(conn, ban_until=None, cooldown_until=NOW + 60_000)
    conn.close()
    first = _sent(path, NOW)
    assert len(first) == 1
    assert "cooldown/429" in first[0]
    assert "demo" in first[0]
    assert fp not in first[0]
    conn = sqlite3.connect(path)
    _rate_upsert(conn, "live", ban_until=NOW + 60_000, cooldown_until=None, scope_id="edge-live")
    conn.close()
    second = _sent(path, NOW + 1)
    assert len(second) == 1
    assert "418 ban" in second[0]
    assert "live" in second[0]
    assert "edge-live" not in second[0]
    assert "edge-1" not in second[0]


def test_active_ban_suppresses_that_venues_cooldown(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "both-rate.db", armed=True)
    _beat(conn, NOW)
    _rate(conn, ban_until=NOW + 60_000, cooldown_until=NOW + 60_000)
    _rate_upsert(conn, "live", ban_until=None, cooldown_until=NOW + 60_000, scope_id="edge-live")
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == 2
    assert any("demo" in text and "418 ban" in text for text in sent)
    assert any("live" in text and "cooldown/429" in text for text in sent)
    assert not any("demo" in text and "cooldown/429" in text for text in sent)
    assert _alert(path, _ban_key("demo")) is not None
    assert _alert(path, _cool_key("demo")) is None
    assert _alert(path, _cool_key("live")) is not None


def test_cooldown_then_ban_on_the_same_venue_still_alerts(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "escalate.db", armed=True)
    _beat(conn, NOW)
    _rate(conn, ban_until=None, cooldown_until=NOW + 60_000)
    conn.close()
    first = _sent(path, NOW)
    assert len(first) == 1
    assert "cooldown/429" in first[0]
    conn = sqlite3.connect(path)
    _rate(conn, ban_until=NOW + 60_000, cooldown_until=NOW + 60_000)
    conn.close()
    second = _sent(path, NOW + 1)
    assert len(second) == 1
    assert "418 ban" in second[0]
    assert "cooldown/429" not in second[0]


def test_future_heartbeat_inside_skew_is_fresh_and_beyond_skew_alerts(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "future.db", armed=True)
    skew = max(MISS_MS, 60_000)
    _beat(conn, NOW + skew)
    conn.close()
    assert _sent(path, NOW) == []
    conn = sqlite3.connect(path)
    _beat(conn, NOW + skew + 1)
    conn.close()
    assert len(_sent(path, NOW)) == 1


def test_future_skew_grows_with_a_larger_threshold(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "future-wide.db", armed=True)
    assert set_inert_override(conn, "quick_hb_miss_mult", 10, WALL).ok
    skew = 10 * 10 * 1000
    _beat(conn, NOW + skew)
    conn.close()
    assert _sent(path, NOW) == []
    conn = sqlite3.connect(path)
    _beat(conn, NOW + skew + 1)
    conn.close()
    assert len(_sent(path, NOW)) == 1


def test_nondefault_interval_and_miss_multiple_boundary(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "bound-custom.db", armed=True)
    assert set_inert_override(conn, "quick_guard_interval_s", 4, WALL).ok
    assert set_inert_override(conn, "quick_hb_miss_mult", 4, WALL).ok
    threshold = 4 * 4 * 1000
    _beat(conn, NOW - (threshold - 1))
    conn.close()
    assert _sent(path, NOW) == []
    conn = sqlite3.connect(path)
    _beat(conn, NOW - threshold)
    conn.close()
    assert len(_sent(path, NOW)) == 1


def test_unreadable_scope_keeps_the_last_valid_value(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path, conn, _fp = _prepare(tmp_path, "scope-memory.db", armed=False)
    _scope(conn, "always")
    _beat(conn, NOW)
    conn.close()
    assert _sent(path, NOW) == []
    conn = open_db(path)
    _raw_setting(conn, "quick_watchdog_scope", "nope")
    _beat(conn, NOW - 35_001)
    conn.close()
    caplog.set_level(logging.WARNING, logger="jarvise_web.quick_watchdog")
    assert len(_sent(path, NOW + 1)) == 1
    assert len(_sent(path, NOW + 2)) == 0
    scope_logs = [rec.message for rec in caplog.records if "quick_watchdog_scope" in rec.message]
    assert len(scope_logs) == 1


def test_settings_table_error_keeps_the_last_scope(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "scope-drop.db", armed=False)
    _scope(conn, "always")
    _beat(conn, NOW)
    conn.close()
    assert _sent(path, NOW) == []
    conn = sqlite3.connect(path)
    _beat(conn, NOW - 35_001)
    conn.execute("DROP TABLE assist_quick_inert_setting")
    conn.commit()
    conn.close()
    assert len(_sent(path, NOW + 1)) == 1


def test_missing_tables_are_logged_once_per_streak(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "bare.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE keep (id INTEGER)")
    conn.commit()
    conn.close()
    caplog.set_level(logging.WARNING, logger="jarvise_web.quick_watchdog")
    assert _sent(path, NOW) == []
    failed = [rec.message for rec in caplog.records if "failed" in rec.message]
    assert any("guard read failed" in message for message in failed)
    assert any("rate read failed" in message for message in failed)
    assert _sent(path, NOW + 1) == []
    again = [rec.message for rec in caplog.records if "failed" in rec.message]
    assert again == failed


def test_orphaned_claim_is_retried_after_the_short_lease(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "orphan.db", armed=True)
    assert set_inert_override(conn, "quick_alert_send_timeout_s", 1, WALL).ok
    _beat(conn, NOW - 35_001)
    lease = _lease_ms(1)
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (alert_key, claim_ms, last_sent_ms, last_kind)
        VALUES (?, ?, NULL, ?)
        """,
        (GUARD_KEY, NOW - (lease - 1), GUARD_KIND),
    )
    conn.commit()
    conn.close()
    assert _sent(path, NOW) == []
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE assist_quick_alert_state SET claim_ms=? WHERE alert_key=?",
        (NOW - lease, GUARD_KEY),
    )
    conn.commit()
    conn.close()
    assert len(_sent(path, NOW)) == 1


def test_stale_sender_cannot_mark_or_release_a_newer_claim(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.alerts import _mark_sent, _release

    path, conn, _fp = _prepare(tmp_path, "fence.db", armed=False)
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (alert_key, claim_ms, last_sent_ms, last_kind)
        VALUES (?, ?, NULL, ?)
        """,
        (GUARD_KEY, NOW + 50, GUARD_KIND),
    )
    conn.commit()
    _mark_sent(conn, GUARD_KEY, NOW, claim_ms=NOW)
    _release(conn, GUARD_KEY, claim_ms=NOW)
    row = conn.execute(
        "SELECT claim_ms, last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
        (GUARD_KEY,),
    ).fetchone()
    conn.close()
    assert row is not None
    assert row["claim_ms"] == NOW + 50
    assert row["last_sent_ms"] is None
    assert not path.is_dir()


def test_failed_mark_is_retried_without_a_second_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, _fp = _prepare(tmp_path, "mark-fail.db", armed=True)
    assert set_inert_override(conn, "quick_alert_send_timeout_s", 1, WALL).ok
    _repeat(conn, 5)
    _beat(conn, NOW - 35_001)
    conn.close()
    real = watchdog_mod._mark_sent
    calls = {"n": 0}
    sends = {"n": 0}

    def flaky(*args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk")
        real(*args, **kwargs)  # type: ignore[arg-type]

    def send(_text: str) -> int:
        sends["n"] += 1
        return 1

    monkeypatch.setattr(watchdog_mod, "_mark_sent", flaky)
    assert len(_sent(path, NOW, send=send)) == 1
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["claim_ms"] == NOW
    assert row["last_sent_ms"] is None
    lease = _lease_ms(1)
    assert _sent(path, NOW + lease, send=send) == []
    assert sends["n"] == 1
    marked = _alert(path, GUARD_KEY)
    assert marked is not None
    assert marked["last_sent_ms"] is not None


def test_mark_retries_stop_and_do_not_resend_every_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path, conn, _fp = _prepare(tmp_path, "mark-cap.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    lease = _lease_ms(3)
    marks = {"n": 0}
    sends = {"n": 0}

    def broken(*_args: object, **_kwargs: object) -> None:
        marks["n"] += 1
        raise sqlite3.OperationalError("disk")

    def send(_text: str) -> int:
        sends["n"] += 1
        return 1

    monkeypatch.setattr(watchdog_mod, "_mark_sent", broken)
    clock = _mono_clock(monkeypatch)
    caplog.set_level(logging.WARNING, logger="jarvise_web.quick_watchdog")
    window = 5 * 60_000
    for step in range(6):
        _sent(path, NOW + step * lease, send=send)
    assert sends["n"] == 1
    _mono_elapsed(clock, window - 1)
    assert _sent(path, NOW + window - 1, send=send) == []
    assert sends["n"] == 1
    _mono_elapsed(clock, window)
    _sent(path, NOW + window, send=send)
    assert sends["n"] == 2
    gave_up = [rec.message for rec in caplog.records if "gave up" in rec.message]
    assert len(gave_up) == 1


def test_poll_interval_raising_does_not_kill_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, _fp = _prepare(tmp_path, "poll-s.db", armed=False)
    conn.close()
    calls = {"n": 0}
    waits: list[float] = []

    def poll() -> None:
        calls["n"] += 1

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return True

    def boom(self: QuickWatchdog) -> float:
        del self
        raise RuntimeError("poll interval")

    monkeypatch.setattr(QuickWatchdog, "_poll_s", boom)
    dog = QuickWatchdog(path, clock=lambda: NOW, wait=wait, send=lambda _text: 1, poll=poll)
    dog._loop()
    assert calls["n"] == 1
    assert waits == [float(5)]


def test_crash_wait_does_not_drop_below_the_poll_default(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "floor.db", armed=False)
    assert set_inert_override(conn, "quick_monitor_restart_backoff_s", 1, WALL).ok
    conn.close()
    waits: list[float] = []

    def poll() -> None:
        raise RuntimeError("boom")

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return True

    dog = QuickWatchdog(path, clock=lambda: NOW, wait=wait, send=lambda _text: 1, poll=poll)
    dog._loop()
    assert waits
    assert waits[0] >= 5.0


def test_thread_start_failure_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(self: threading.Thread) -> None:
        del self
        raise RuntimeError("thread limit")

    monkeypatch.setattr(threading.Thread, "start", boom)
    caplog.set_level(logging.ERROR, logger="jarvise_web.quick_watchdog")
    got = start_quick_watchdog(
        force=True,
        db_path=tmp_path / "start.db",
        clock=lambda: NOW,
        wait=lambda _seconds: True,
        send=lambda _text: 1,
    )
    assert got is None
    assert any(rec.levelno >= logging.ERROR for rec in caplog.records)


def test_start_twice_with_force_returns_one_thread(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "once.db", armed=False)
    conn.close()
    release = threading.Event()
    entered = threading.Event()

    def wait(_seconds: float) -> bool:
        entered.set()
        release.wait(timeout=2)
        return True

    first = start_quick_watchdog(
        force=True,
        db_path=path,
        clock=lambda: NOW,
        wait=wait,
        send=lambda _text: 1,
    )
    assert first is not None
    assert entered.wait(timeout=1)
    second = start_quick_watchdog(
        force=True,
        db_path=path,
        clock=lambda: NOW,
        wait=wait,
        send=lambda _text: 1,
    )
    names = [item.name for item in threading.enumerate() if item.name == "quick-watchdog"]
    release.set()
    assert first.thread is not None
    first.thread.join(timeout=1)
    assert second is first
    assert names == ["quick-watchdog"]


def test_thread_start_failure_leaves_app_import_ok(tmp_path: Path) -> None:
    db = tmp_path / "import.db"
    script = """
import os
import threading
os.environ["JARVISE_DB"] = os.environ["PROBE_DB"]
for key in list(os.environ):
    if key.startswith("BINANCE_") or key.startswith("TELEGRAM_"):
        os.environ.pop(key, None)
real = threading.Thread.start
def start(self):
    if getattr(self, "name", "") == "quick-watchdog":
        raise RuntimeError("thread limit")
    return real(self)
threading.Thread.start = start
import jarvise_web.app
print("APP_IMPORT_OK")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["PROBE_DB"] = str(db)
    env["JARVISE_DB"] = str(db)
    for key in list(env):
        if key.startswith("BINANCE_") or key.startswith("TELEGRAM_"):
            env.pop(key, None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=_ROOT,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "APP_IMPORT_OK" in proc.stdout


def test_import_does_not_load_transport_client_or_execute() -> None:
    script = """
import jarvise_web.quick_watchdog
import sys
banned = (
    "jarvise_assist.quick_live.transport",
    "jarvise_assist.quick_live.client",
    "jarvise_assist.execute",
)
loaded = [name for name in banned if name in sys.modules]
print("WATCHDOG:" + ",".join(loaded))
import jarvise_assist.quick_live.armed
armed = [name for name in banned if name in sys.modules]
print("ARMED:" + ",".join(armed))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    for key in list(env):
        if key.startswith("BINANCE_") or key.startswith("TELEGRAM_"):
            env.pop(key, None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=_ROOT,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = {line.split(":", 1)[0]: line.split(":", 1)[1] for line in proc.stdout.splitlines() if ":" in line}
    assert lines["WATCHDOG"] == ""
    assert lines["ARMED"] == ""


def test_completed_poll_sets_the_web_liveness_gauge(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "gauge.db", armed=False)
    conn.close()
    poll_once(path, now_ms=NOW, send=lambda _text: 1)
    gauges = snapshot_for_tests()["gauges"]
    assert gauges.get("jarvise_quick_watchdog_last_poll_ms") == float(NOW)


def test_writer_does_not_create_a_missing_database_and_uses_the_busy_budget(tmp_path: Path) -> None:
    opener = getattr(watchdog_mod, "_open_writer", None)
    assert opener is not None
    missing = tmp_path / "absent-writer.db"
    with pytest.raises(sqlite3.OperationalError):
        opener(missing, 4000)
    assert not missing.exists()
    path, conn, _fp = _prepare(tmp_path, "busy.db", armed=False)
    conn.close()
    writer = opener(path, 4000)
    try:
        busy = int(writer.execute("PRAGMA busy_timeout").fetchone()[0])
    finally:
        writer.close()
    assert busy == 4000


def test_in_flight_send_holds_the_claim_against_a_later_clock(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "cover.db", armed=True)
    assert set_inert_override(conn, "quick_alert_send_timeout_s", 3, WALL).ok
    _beat(conn, NOW - 35_001)
    conn.close()
    fresh = NOW + _lease_ms(3) + 1_000
    entered = threading.Event()
    release = threading.Event()
    sent: list[str] = []

    def send(text: str) -> int:
        sent.append(text)
        entered.set()
        assert release.wait(timeout=2)
        return 1

    worker = threading.Thread(target=lambda: poll_once(path, now_ms=NOW, send=send, clock=lambda: fresh))
    worker.start()
    assert entered.wait(timeout=2)
    second = _sent(path, fresh)
    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert second == []
    assert len(sent) == 1


def test_later_action_claims_at_a_fresh_clock_read(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "fresh-claim.db", armed=True)
    _beat(conn, NOW - 35_001)
    _rate(conn, ban_until=NOW + 60_000, cooldown_until=None)
    conn.close()
    seen: list[int] = []
    step = {"n": 0}

    def clock() -> int:
        step["n"] += 1
        return NOW + step["n"] * 1_000

    def send(text: str) -> int:
        key = GUARD_KEY if "guard หยุดทำงาน" in text else _ban_key("demo")
        row = _alert(path, key)
        assert row is not None
        assert row["claim_ms"] is not None
        seen.append(int(row["claim_ms"]))
        return 1

    poll_once(path, now_ms=NOW, send=send, clock=clock)
    assert seen == [NOW + 1_000, NOW + 3_000]


def test_send_cannot_mark_a_claim_replaced_during_the_send(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "fence-apply.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    newer = NOW + 50_000

    def send(_text: str) -> int:
        held = sqlite3.connect(path)
        held.execute(
            "UPDATE assist_quick_alert_state SET claim_ms=? WHERE alert_key=?",
            (newer, GUARD_KEY),
        )
        held.commit()
        held.close()
        return 1

    poll_once(path, now_ms=NOW, send=send)
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["last_sent_ms"] is None
    assert row["claim_ms"] == newer


def test_default_send_uses_the_alert_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, conn, _fp = _prepare(tmp_path, "timeout.db", armed=True)
    assert set_inert_override(conn, "quick_alert_send_timeout_s", 4, WALL).ok
    _beat(conn, NOW - 35_001)
    conn.close()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    seen: dict[str, object] = {}

    class RecordingClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args
            self.timeout = kwargs.get("timeout")

        def __enter__(self) -> RecordingClient:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    def fake(text: str, **kwargs: object) -> int:
        seen["text"] = text
        client = kwargs.get("client")
        assert isinstance(client, RecordingClient)
        seen["timeout"] = client.timeout
        return 42

    monkeypatch.setattr(watchdog_mod.httpx, "Client", RecordingClient)
    monkeypatch.setattr(watchdog_mod, "send_message", fake)
    assert poll_once(path, now_ms=NOW) == 1
    assert "guard หยุดทำงาน" in str(seen["text"])
    timeout = seen["timeout"]
    assert isinstance(timeout, watchdog_mod.httpx.Timeout)
    phases = (timeout.connect, timeout.read, timeout.write, timeout.pool)
    assert phases == watchdog_mod._send_phase_seconds(4)
    assert watchdog_mod._claim_lease_ms(4) >= int(sum(phases) * 1000) + 2_000


def test_guard_value_error_keeps_the_rate_alert_and_caps_the_crash_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, _fp = _prepare(tmp_path, "guard-boom.db", armed=True)
    _beat(conn, NOW)
    _rate(conn, ban_until=NOW + 60_000, cooldown_until=None)
    assert set_inert_override(conn, "quick_monitor_restart_backoff_s", 300, WALL).ok
    assert set_inert_override(conn, "quick_monitor_restart_backoff_max_s", 300, WALL).ok
    assert set_inert_override(conn, "quick_watchdog_poll_s", 9, WALL).ok
    conn.close()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise ValueError("updated_at_ms")

    monkeypatch.setattr(watchdog_mod, "_guard_action", boom)
    sent: list[str] = []
    waits: list[float] = []
    phase = {"n": 0}

    def poll() -> None:
        phase["n"] += 1
        if phase["n"] == 1:
            poll_once(path, now_ms=NOW, send=lambda text: sent.append(text) or 1)
            return
        raise RuntimeError("loop")

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return len(waits) >= 2

    dog = QuickWatchdog(path, clock=lambda: NOW, wait=wait, send=lambda _text: 1, poll=poll)
    dog._loop()
    assert any("418 ban" in text for text in sent)
    assert waits[0] == 9.0
    assert waits[1] <= 30.0
    assert waits[1] < 300.0


def test_non_int_heartbeat_stamp_does_not_drop_the_rate_alert(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "bad-stamp.db", armed=True)
    _beat(conn, NOW)
    conn.execute("UPDATE assist_quick_heartbeat SET updated_at_ms='nope' WHERE worker='guard'")
    conn.commit()
    _rate(conn, ban_until=NOW + 60_000, cooldown_until=None)
    conn.close()
    sent = _sent(path, NOW)
    assert any("418 ban" in text for text in sent)
    assert any("อ่าน heartbeat" in text for text in sent)


def test_clock_rollback_does_not_let_a_future_dedup_stamp_mute(
    tmp_path: Path,
) -> None:
    path, conn, _fp = _prepare(tmp_path, "rollback.db", armed=True)
    _beat(conn, NOW)
    foreign = alert_key("rate_ban", "-", "demo", 0)
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (alert_key, claim_ms, last_sent_ms, last_kind)
        VALUES (?, ?, ?, ?)
        """,
        (GUARD_KEY, NOW, NOW, GUARD_KIND),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (alert_key, claim_ms, last_sent_ms, last_kind)
        VALUES (?, ?, ?, ?)
        """,
        (foreign, NOW, NOW, "rate_ban"),
    )
    conn.commit()
    conn.close()
    sent = _sent(path, NOW - 120_000)
    assert len(sent) == 1
    assert "guard หยุดทำงาน" in sent[0]
    kept = _alert(path, foreign)
    assert kept is not None
    assert kept["claim_ms"] == NOW
    assert kept["last_sent_ms"] == NOW


def test_no_identity_stamp_skips_projection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, conn, _fp = _prepare(tmp_path, "unstamped.db", armed=True)
    conn.execute("DELETE FROM assist_quick_identity")
    _beat(conn, NOW - 35_001)
    conn.commit()
    conn.close()
    calls = {"n": 0}

    def boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        calls["n"] += 1
        raise RuntimeError("projection")

    monkeypatch.setattr("jarvise_assist.quick_live.armed.armed_rows", boom)
    assert _sent(path, NOW) == []
    assert calls["n"] == 0


def test_path_resolution_oserror_returns_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom() -> Path:
        raise OSError("resolve")

    monkeypatch.setattr(watchdog_mod, "default_db_path", boom)
    caplog.set_level(logging.ERROR, logger="jarvise_web.quick_watchdog")
    assert start_quick_watchdog(force=True) is None
    assert any(rec.levelno >= logging.ERROR for rec in caplog.records)


def test_constructor_oserror_then_a_later_call_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, _fp = _prepare(tmp_path, "retry-start.db", armed=False)
    conn.close()
    calls = {"n": 0}
    real = QuickWatchdog

    class Wrap(real):
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("ctor")
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(watchdog_mod, "QuickWatchdog", Wrap)
    assert (
        start_quick_watchdog(
            force=True,
            db_path=path,
            clock=lambda: NOW,
            wait=lambda _seconds: True,
            send=lambda _text: 1,
        )
        is None
    )
    release = threading.Event()
    entered = threading.Event()

    def wait(_seconds: float) -> bool:
        entered.set()
        release.wait(timeout=2)
        return True

    started = start_quick_watchdog(
        force=True,
        db_path=path,
        clock=lambda: NOW,
        wait=wait,
        send=lambda _text: 1,
    )
    assert started is not None
    assert started.thread is not None
    assert entered.wait(timeout=1)
    assert started.thread.is_alive()
    release.set()
    started.thread.join(timeout=1)


def test_startup_errors_do_not_fail_app_import(tmp_path: Path) -> None:
    db = tmp_path / "import-oserror.db"
    script = """
import jarvise_web.quick_watchdog as quick
def path_boom():
    raise OSError("resolve")
quick.default_db_path = path_boom
import jarvise_web.app
print("PATH_IMPORT_OK")
class Boom(quick.QuickWatchdog):
    def __init__(self, *args, **kwargs):
        raise OSError("ctor")
quick.QuickWatchdog = Boom
quick._CURRENT = None
assert quick.start_quick_watchdog(force=True) is None
print("CTOR_OK")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["PROBE_DB"] = str(db)
    env["JARVISE_DB"] = str(db)
    for key in list(env):
        if key.startswith("BINANCE_") or key.startswith("TELEGRAM_"):
            env.pop(key, None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=_ROOT,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PATH_IMPORT_OK" in proc.stdout
    assert "CTOR_OK" in proc.stdout


def test_quiet_poll_retries_the_mark_and_clears_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, conn, _fp = _prepare(tmp_path, "quiet-mark.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    real = watchdog_mod._mark_sent
    calls = {"n": 0}

    def flaky(*args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise sqlite3.OperationalError("disk")
        real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(watchdog_mod, "_mark_sent", flaky)
    assert len(_sent(path, NOW)) == 1
    assert watchdog_mod._PENDING_MARKS
    fresh = sqlite3.connect(path)
    _beat(fresh, NOW)
    fresh.close()
    assert _sent(path, NOW + 1_000) == []
    assert calls["n"] == 2
    assert watchdog_mod._PENDING_MARKS
    assert _sent(path, NOW + 2_000) == []
    assert calls["n"] == 3
    marked = _alert(path, GUARD_KEY)
    assert marked is not None
    assert marked["last_sent_ms"] is not None
    assert watchdog_mod._PENDING_MARKS == {}
    assert watchdog_mod._ACCEPTED_AT == {}


@pytest.mark.parametrize("timeout_s", [1, 3, 4, 15])
def test_claim_lease_covers_every_send_phase(timeout_s: int) -> None:
    phases = watchdog_mod._send_phase_seconds(timeout_s)
    assert len(phases) == 4
    assert all(phase >= 1.0 for phase in phases)
    if timeout_s >= 4:
        assert sum(phases) == float(timeout_s)
    else:
        assert phases == (1.0, 1.0, 1.0, 1.0)
    assert watchdog_mod._claim_lease_ms(timeout_s) >= int(sum(phases) * 1000) + 2_000


def test_in_flight_send_allows_a_claim_only_after_the_lease(tmp_path: Path) -> None:
    """Before the lease a second process does not claim. After it, it may."""
    path, conn, _fp = _prepare(tmp_path, "lease-edge.db", armed=True)
    assert set_inert_override(conn, "quick_alert_send_timeout_s", 3, WALL).ok
    _beat(conn, NOW - 35_001)
    conn.close()
    lease = _lease_ms(3)
    entered = threading.Event()
    release = threading.Event()

    def send(text: str) -> int:
        del text
        entered.set()
        assert release.wait(timeout=2)
        return 1

    worker = threading.Thread(target=lambda: poll_once(path, now_ms=NOW, send=send, clock=lambda: NOW))
    worker.start()
    assert entered.wait(timeout=2)
    assert _sent(path, NOW + lease - 1) == []
    second = _sent(path, NOW + lease)
    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert len(second) == 1


def test_claim_clock_is_read_after_the_write_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The claim clock is read after BEGIN IMMEDIATE returns.

    Another connection holds the write lock. Releasing it during that BEGIN
    moves the clock. The claim row is read while the send is still open,
    before the sent-mark clears it. A clock read taken before the lock would
    still show the old time.
    """
    path, conn, _fp = _prepare(tmp_path, "lock-clock.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    holder = sqlite3.connect(path, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    state = {"now": NOW}
    entered = threading.Event()
    release_send = threading.Event()

    def clock() -> int:
        return state["now"]

    def send(_text: str) -> int:
        entered.set()
        assert release_send.wait(timeout=2)
        return 1

    class _Writer:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, params: object = ()) -> sqlite3.Cursor:
            if isinstance(sql, str) and "BEGIN IMMEDIATE" in sql:

                def release() -> None:
                    state["now"] = NOW + 8_000
                    if holder.in_transaction:
                        holder.commit()

                threading.Thread(target=release, daemon=True).start()
            return self._inner.execute(sql, params)

        def commit(self) -> None:
            self._inner.commit()

        def rollback(self) -> None:
            self._inner.rollback()

        def close(self) -> None:
            self._inner.close()

        @property
        def in_transaction(self) -> bool:
            return self._inner.in_transaction

    real_open = watchdog_mod._open_writer

    def open_writer(db_path: Path, busy_ms: int) -> _Writer:
        return _Writer(real_open(db_path, busy_ms))

    monkeypatch.setattr(watchdog_mod, "_open_writer", open_writer)
    worker = threading.Thread(
        target=lambda: poll_once(path, now_ms=NOW, send=send, clock=clock),
        daemon=True,
    )
    try:
        worker.start()
        assert entered.wait(timeout=2)
        row = _alert(path, GUARD_KEY)
        assert row is not None
        assert row["claim_ms"] == NOW + 8_000
    finally:
        release_send.set()
        worker.join(timeout=2)
        if holder.in_transaction:
            holder.commit()
        holder.close()
    assert not worker.is_alive()


def test_future_dedup_cleanup_does_not_erase_a_concurrent_claim(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "cas.db", armed=False)
    future = NOW + 120_000
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (alert_key, claim_ms, last_sent_ms, last_kind)
        VALUES (?, ?, NULL, ?)
        """,
        (GUARD_KEY, future, GUARD_KIND),
    )
    conn.commit()
    conn.close()
    valid = NOW
    raced = {"done": False}

    class _Proxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._conn = inner

        def execute(self, sql: str, params: object = ()) -> sqlite3.Cursor:
            if "UPDATE assist_quick_alert_state" in sql and not raced["done"]:
                raced["done"] = True
                self._conn.commit()
                other = sqlite3.connect(path)
                other.execute(
                    """
                    UPDATE assist_quick_alert_state
                    SET claim_ms=?, last_sent_ms=?
                    WHERE alert_key=?
                    """,
                    (valid, valid, GUARD_KEY),
                )
                other.commit()
                other.close()
            return self._conn.execute(sql, params)

        def commit(self) -> None:
            self._conn.commit()

        def rollback(self) -> None:
            self._conn.rollback()

    writer = sqlite3.connect(path)
    writer.row_factory = sqlite3.Row
    watchdog_mod._normalize_future_dedup(_Proxy(writer), [GUARD_KEY], NOW, 60_000)  # type: ignore[arg-type]
    writer.close()
    row = _alert(path, GUARD_KEY)
    assert raced["done"]
    assert row is not None
    assert row["claim_ms"] == valid
    assert row["last_sent_ms"] == valid


def test_dedup_stamp_inside_heartbeat_skew_does_not_mute_past_the_lease(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "skew-dedup.db", armed=True)
    _beat(conn, NOW - 35_001)
    ahead = NOW + 30_000
    lease = _lease_ms(3)
    assert lease < 30_000 < max(MISS_MS, 60_000)
    foreign = alert_key("rate_ban", "-", "demo", 0)
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (alert_key, claim_ms, last_sent_ms, last_kind)
        VALUES (?, ?, ?, ?)
        """,
        (GUARD_KEY, ahead, ahead, GUARD_KIND),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (alert_key, claim_ms, last_sent_ms, last_kind)
        VALUES (?, ?, ?, ?)
        """,
        (foreign, ahead, ahead, "rate_ban"),
    )
    conn.commit()
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "guard หยุดทำงาน" in sent[0]
    kept = _alert(path, foreign)
    assert kept is not None
    assert kept["claim_ms"] == ahead
    assert kept["last_sent_ms"] == ahead


def test_dedup_stamp_inside_the_send_lease_still_blocks(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "lease-keep.db", armed=True)
    assert set_inert_override(conn, "quick_alert_send_timeout_s", 3, WALL).ok
    _beat(conn, NOW - 35_001)
    claim = NOW + 1_000
    assert claim - NOW < _lease_ms(3)
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (alert_key, claim_ms, last_sent_ms, last_kind)
        VALUES (?, ?, NULL, ?)
        """,
        (GUARD_KEY, claim, GUARD_KIND),
    )
    conn.commit()
    conn.close()
    assert _sent(path, NOW) == []
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["claim_ms"] == claim


def _finish_flat_episode(conn: sqlite3.Connection) -> None:
    """Close intent-1's flat episode so an expired plan leaves the armed set.

    A flat plan with no ``losses_complete`` stays in read-back. The default
    900s TTL still keeps this plan planned at 120s. A kept 60s override does not.
    """
    conn.execute("BEGIN IMMEDIATE")
    append_event_in_tx(
        conn,
        kind="generation_flat",
        now_ms=WALL,
        venue=VENUE,
        symbol="BTCUSDT",
        intent_id="intent-1",
        detail={"op": "losses_complete"},
    )
    conn.commit()


def test_valid_ttl_survives_a_malformed_unrelated_override(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "ttl-keep.db", armed=True)
    _finish_flat_episode(conn)
    # Plan rows are immutable. Age is the poll clock minus the admit wall.
    poll_at = WALL + 120_000
    assert set_inert_override(conn, "quick_ledger_plan_no_attempt_ttl_s", 60, WALL).ok
    _raw_setting(conn, "quick_db_busy_ms", "nope")
    _beat(conn, poll_at - 35_001)
    conn.close()
    assert _sent(path, poll_at) == []


def test_both_bad_overrides_stay_indeterminate(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "ttl-both.db", armed=True)
    # Relaxed admission seeds five valid policy overrides. Drop them so only
    # the two malformed rows remain; a kept valid row would look armed.
    conn.execute(
        """
        DELETE FROM assist_quick_inert_setting
        WHERE key IN (
            'quick_day_loss_cap_r',
            'quick_day_loss_cap_pct',
            'quick_max_concurrent',
            'quick_group_same_dir_cap',
            'quick_max_consec_losses'
        )
        """
    )
    conn.commit()
    poll_at = WALL + 1_000_000
    _raw_setting(conn, "quick_ledger_plan_no_attempt_ttl_s", "nope")
    _raw_setting(conn, "quick_db_busy_ms", "nope")
    _beat(conn, poll_at - 35_001)
    conn.close()
    sent = _sent(path, poll_at)
    assert len(sent) == 1
    assert "Quick" in sent[0]
    assert "BTCUSDT" not in sent[0]


class _FakeTimer:
    pending: list[_FakeTimer] = []

    def __init__(
        self,
        interval: float,
        function: object,
        args: object = None,
        kwargs: object = None,
    ) -> None:
        self.interval = float(interval)
        self.function = function
        self.args = tuple(args or ())
        self.kwargs = dict(kwargs or {})
        self.daemon = False
        self.cancelled = False
        self.fired = False
        _FakeTimer.pending.append(self)

    def start(self) -> None:
        return None

    def cancel(self) -> None:
        self.cancelled = True


def _fire_start_timers() -> None:
    while True:
        nxt = next((item for item in _FakeTimer.pending if not item.cancelled and not item.fired), None)
        if nxt is None:
            return
        nxt.fired = True
        nxt.function(*nxt.args, **nxt.kwargs)  # type: ignore[operator]


def test_start_retries_after_thread_start_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, conn, _fp = _prepare(tmp_path, "retry-thread.db", armed=False)
    conn.close()
    _FakeTimer.pending.clear()
    monkeypatch.setattr(watchdog_mod.threading, "Timer", _FakeTimer)
    started = {"n": 0}
    real = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if getattr(self, "name", "") == "quick-watchdog":
            started["n"] += 1
            if started["n"] == 1:
                raise RuntimeError("thread limit")
        real(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    assert (
        start_quick_watchdog(
            force=True,
            db_path=path,
            clock=lambda: NOW,
            wait=lambda _seconds: True,
            send=lambda _text: 1,
        )
        is None
    )
    assert [item.interval for item in _FakeTimer.pending] == [5.0]
    _fire_start_timers()
    dog = watchdog_mod._CURRENT
    assert dog is not None and dog.thread is not None
    dog.thread.join(timeout=1)
    assert started["n"] == 2
    assert not any(item.cancelled is False and item.fired is False for item in _FakeTimer.pending)


def test_start_gives_up_after_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _FakeTimer.pending.clear()
    monkeypatch.setattr(watchdog_mod.threading, "Timer", _FakeTimer)
    real = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if getattr(self, "name", "") == "quick-watchdog":
            raise RuntimeError("thread limit")
        real(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    caplog.set_level(logging.CRITICAL, logger="jarvise_web.quick_watchdog")
    assert (
        start_quick_watchdog(
            force=True,
            db_path=tmp_path / "give-up.db",
            clock=lambda: NOW,
            wait=lambda _seconds: True,
            send=lambda _text: 1,
        )
        is None
    )
    _fire_start_timers()
    delays = [item.interval for item in _FakeTimer.pending]
    assert delays == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0, 60.0, 60.0]
    critical = [rec for rec in caplog.records if rec.levelno >= logging.CRITICAL]
    assert len(critical) == 1
    assert "gave up" in critical[0].message
    assert not any(not item.cancelled and not item.fired for item in _FakeTimer.pending)


def test_timer_start_failure_gives_up_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """``Timer.start`` cannot create a thread. One CRITICAL, then stop."""
    path, conn, _fp = _prepare(tmp_path, "timer-start.db", armed=False)
    conn.close()
    _FakeTimer.pending.clear()

    class _BoomTimer(_FakeTimer):
        def start(self) -> None:
            raise RuntimeError("cannot create a thread")

    monkeypatch.setattr(watchdog_mod.threading, "Timer", _BoomTimer)
    real = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if getattr(self, "name", "") == "quick-watchdog":
            raise RuntimeError("thread limit")
        real(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    caplog.set_level(logging.CRITICAL, logger="jarvise_web.quick_watchdog")
    assert (
        start_quick_watchdog(
            force=True,
            db_path=path,
            clock=lambda: NOW,
            wait=lambda _seconds: True,
            send=lambda _text: 1,
        )
        is None
    )
    critical = [rec.message for rec in caplog.records if rec.levelno >= logging.CRITICAL]
    assert critical == ["quick watchdog start gave up"]
    assert len(_FakeTimer.pending) == 1
    assert watchdog_mod._START_TIMER is None
    assert watchdog_mod._START_GAVE_UP is True
    assert watchdog_mod._START_ATTEMPTS == 0


def test_backward_clock_does_not_extend_accepted_suppression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rollback must not add itself to the repeat window."""
    path, conn, _fp = _prepare(tmp_path, "clock-back.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    window = 5 * 60_000
    sends = {"n": 0}

    def broken(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("disk")

    def send(_text: str) -> int:
        sends["n"] += 1
        return 1

    monkeypatch.setattr(watchdog_mod, "_mark_sent", broken)
    clock = _mono_clock(monkeypatch)
    lease = _lease_ms(3)
    for step in range(6):
        _sent(path, NOW + step * lease, send=send)
    assert sends["n"] == 1
    accepted = watchdog_mod._ACCEPTED_AT[GUARD_KEY]
    rolled = accepted - 120_000
    assert _sent(path, rolled, send=send) == []
    assert sends["n"] == 1
    _mono_elapsed(clock, window - 1)
    assert _sent(path, rolled + window - 1, send=send) == []
    assert sends["n"] == 1
    _mono_elapsed(clock, window)
    _sent(path, rolled + window, send=send)
    assert sends["n"] == 2


def test_wall_clock_snapback_does_not_repeat_an_accepted_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 10-minute step back, then forward, stays inside the monotonic window."""
    path, conn, _fp = _prepare(tmp_path, "clock-snap.db", armed=True)
    _repeat(conn, 5)
    _beat(conn, NOW - 35_001)
    conn.close()
    window = 5 * 60_000
    back = 10 * 60_000
    sends = {"n": 0}

    def broken(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("disk")

    def send(_text: str) -> int:
        sends["n"] += 1
        return 1

    monkeypatch.setattr(watchdog_mod, "_mark_sent", broken)
    clock = _mono_clock(monkeypatch)
    lease = _lease_ms(3)
    for step in range(6):
        _sent(path, NOW + step * lease, send=send)
    assert sends["n"] == 1
    assert GUARD_KEY not in watchdog_mod._PENDING_MARKS
    rolled = NOW - back
    assert _sent(path, rolled, send=send) == []
    assert sends["n"] == 1
    cleared = _alert(path, GUARD_KEY)
    assert cleared is not None
    assert cleared["claim_ms"] is None
    snapped = rolled + back
    assert _sent(path, snapped, send=send) == []
    assert sends["n"] == 1
    _mono_elapsed(clock, window - 1)
    assert _sent(path, snapped, send=send) == []
    assert sends["n"] == 1
    _mono_elapsed(clock, window)
    _sent(path, snapped, send=send)
    assert sends["n"] == 2


def test_failed_commit_does_not_skip_the_next_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A busy commit on the first key leaves the writer in a transaction."""
    path, conn, _fp = _prepare(tmp_path, "busy-commit.db", armed=True)
    _beat(conn, NOW)
    _rate(conn, ban_until=NOW + 60_000, cooldown_until=NOW + 60_000)
    _rate_upsert(conn, "live", ban_until=None, cooldown_until=NOW + 60_000, scope_id="edge-live")
    conn.close()
    real_open = watchdog_mod._open_writer
    state = {"arm": False, "failed": 0}

    class _BusyWriter:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, params: object = ()) -> sqlite3.Cursor:
            return self._inner.execute(sql, params)

        def commit(self) -> None:
            if state["arm"]:
                state["arm"] = False
                state["failed"] += 1
                raise sqlite3.OperationalError("database is locked")
            self._inner.commit()

        def rollback(self) -> None:
            self._inner.rollback()

        def close(self) -> None:
            self._inner.close()

        @property
        def in_transaction(self) -> bool:
            return self._inner.in_transaction

    def open_writer(db_path: Path, busy_ms: int) -> _BusyWriter:
        return _BusyWriter(real_open(db_path, busy_ms))

    texts: list[str] = []

    def send(text: str) -> int:
        texts.append(text)
        if len(texts) == 1:
            state["arm"] = True
        return 1

    monkeypatch.setattr(watchdog_mod, "_open_writer", open_writer)
    poll_once(path, now_ms=NOW, send=send)
    assert state["failed"] == 1
    assert any("418 ban" in text for text in texts)
    assert any("cooldown/429" in text for text in texts)

    writer = real_open(path, 1_000)
    try:
        writer.execute("BEGIN IMMEDIATE")
        assert writer.in_transaction
        claim_ms = watchdog_mod._claim_after_lock(
            writer,
            lambda: NOW + 1,
            GUARD_KEY,
            GUARD_KIND,
            300_000,
            _lease_ms(3),
        )
        assert claim_ms == NOW + 1
    finally:
        if writer.in_transaction:
            writer.rollback()
        writer.close()


def test_other_tokens_sent_stamp_does_not_drop_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different claim's ``last_sent_ms`` is not this send's persist."""
    path, conn, _fp = _prepare(tmp_path, "token-mismatch.db", armed=True)
    _beat(conn, NOW - 35_001)
    _repeat(conn, 5)
    conn.close()
    real = watchdog_mod._mark_sent
    calls = {"n": 0}

    def flaky(*args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk")
        real(*args, **kwargs)  # type: ignore[arg-type]

    sends = {"n": 0}

    def send(_text: str) -> int:
        sends["n"] += 1
        return 1

    monkeypatch.setattr(watchdog_mod, "_mark_sent", flaky)
    assert len(_sent(path, NOW, send=send)) == 1
    assert sends["n"] == 1
    lease = _lease_ms(3)
    foreign = sqlite3.connect(path)
    foreign.execute(
        """
        UPDATE assist_quick_alert_state
        SET claim_ms=?, last_sent_ms=?
        WHERE alert_key=?
        """,
        (NOW - lease - 1, NOW - 10 * 60_000, GUARD_KEY),
    )
    foreign.commit()
    foreign.close()
    assert _sent(path, NOW + 1_000, send=send) == []
    assert sends["n"] == 1
    assert watchdog_mod._ACCEPTED_AT.get(GUARD_KEY) == NOW


def test_runbook_rows_are_present() -> None:
    text = (_ROOT / "docs/ops/quick-live.md").read_text()
    assert "watchdog alert tested" in text
    assert "web container does not see `JARVISE_QUICK_GUARD`" in text
    assert "whole-VPS outage is silent" in text
    assert "quick_guard_ok" in text
    assert "seeded-risk repair" in text
    assert "quick_spread_sampling_on on" in text
    assert "spread-report" in text
    section = text.split("## PR-4a-4", 1)[1].split("## Rollback", 1)[0]
    assert "quick_soak_min_days" in section
    assert "quick_hb_miss_mult" in section
    assert "one guard pass" in section
    assert "D25-armed" in section
    assert "previous heartbeat mode is left behind" in section
    assert "Rate alerts follow" in section
    assert "D13 superseded by owner's decision 9 Dec 10:04 BKK" in section
    assert "stays silent when the lookup succeeded and nothing is armed" in section
    assert "stays silent when the row never existed" not in section
    assert "`off` is silent" not in section
    assert "heartbeat advances" in section
    assert "quick_guard_ok` recovers" in section
    assert "excludes SQLite and Telegram delays" in section
    assert "does not forward `JARVISE_QUICK_GUARD`" in section
    assert "alive but failing every pass" in section
    assert "guard's own alerts cover that" in section
    assert "guard's own `rate_ban` page" in section
