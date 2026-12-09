"""Quick watchdog. DB reads, claim-then-send, no socket."""

from __future__ import annotations

import ast
import logging
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect
from tests.quick_live.test_feed import _stamp
from tests.quick_live.test_ledger import WALL, ExchangeBook, _account, _admit

from jarvise_assist.quick_live.alerts import alert_key
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_ingest.db import open_db
from jarvise_web.quick_watchdog import (
    GUARD_KIND,
    RATE_KIND,
    QuickWatchdog,
    open_readonly,
    poll_once,
    start_quick_watchdog,
)

pytestmark = pytest.mark.usefixtures("_no_socket")

NOW = WALL + 40_000
MISS_MS = 30_000
GUARD_KEY = alert_key(GUARD_KIND, "-", "-", 0)
RATE_KEY = alert_key(RATE_KIND, "-", "-", 0)
_ROOT = Path(__file__).resolve().parents[2]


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


def test_guard_mode_off_is_silent_even_when_the_env_says_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    path, conn, _fp = _prepare(tmp_path, "off.db", armed=True)
    _beat(conn, NOW - 35_001, guard_mode="off")
    conn.close()
    assert _sent(path, NOW) == []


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


def test_missing_heartbeat_is_silent_when_armed_and_alerts_when_always(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "missing.db", armed=True)
    conn.close()
    assert _sent(path, NOW) == []
    conn = open_db(path)
    _scope(conn, "always")
    conn.close()
    sent = _sent(path, NOW)
    assert len(sent) == 1
    assert "ไม่มีแถว" in sent[0]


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
    assert _sent(path, NOW) == []


def test_recovery_clears_state_so_the_next_outage_alerts(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "recover.db", armed=True)
    _repeat(conn, 5)
    _beat(conn, NOW - 35_001)
    conn.close()
    assert len(_sent(path, NOW)) == 1
    conn = sqlite3.connect(path)
    _beat(conn, NOW + 1_000)
    conn.close()
    assert _sent(path, NOW + 1_000) == []
    assert _alert(path, GUARD_KEY) is None
    conn = sqlite3.connect(path)
    _beat(conn, NOW - 35_001)
    conn.close()
    assert len(_sent(path, NOW + 1_001)) == 1


def test_two_watchdogs_racing_one_db_send_once(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "race.db", armed=True)
    _beat(conn, NOW - 35_001)
    conn.close()
    sent: list[str] = []
    lock = threading.Lock()

    def send(text: str) -> int:
        with lock:
            sent.append(text)
        return 1

    def run() -> None:
        poll_once(path, now_ms=NOW, send=send)

    first = threading.Thread(target=run)
    second = threading.Thread(target=run)
    first.start()
    second.start()
    first.join(timeout=3)
    second.join(timeout=3)
    assert not first.is_alive()
    assert not second.is_alive()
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
    assert len(unset) == 2
    row = _alert(path, GUARD_KEY)
    assert row is not None
    assert row["claim_ms"] is None
    assert row["last_sent_ms"] is None


@pytest.mark.parametrize("column", ["ban_until_ms", "cooldown_until_ms"])
def test_rate_hold_alerts_once_then_cooldown_then_clears(tmp_path: Path, column: str) -> None:
    path, conn, fp = _prepare(tmp_path, f"rate-{column}.db", armed=True)
    _repeat(conn, 5)
    _beat(conn, NOW)
    if column == "ban_until_ms":
        _rate(conn, ban_until=NOW + 60_000, cooldown_until=None)
    else:
        _rate(conn, ban_until=None, cooldown_until=NOW + 60_000)
    conn.close()
    first = _sent(path, NOW)
    assert len(first) == 1
    assert "ถูกจำกัดเรต" in first[0]
    assert "edge-1" not in first[0]
    assert fp not in first[0]
    assert _sent(path, NOW + 1_000) == []
    conn = sqlite3.connect(path)
    conn.execute(f"UPDATE assist_quick_rate_state SET {column}=?", (NOW - 1,))
    conn.commit()
    conn.close()
    assert _sent(path, NOW + 1_001) == []
    assert _alert(path, RATE_KEY) is None
    conn = sqlite3.connect(path)
    if column == "ban_until_ms":
        _rate(conn, ban_until=NOW + 120_000, cooldown_until=None)
    else:
        _rate(conn, ban_until=None, cooldown_until=NOW + 120_000)
    conn.close()
    assert len(_sent(path, NOW + 1_002)) == 1


def test_readonly_connection_rejects_a_write(tmp_path: Path) -> None:
    path, conn, _fp = _prepare(tmp_path, "ro.db", armed=False)
    conn.close()
    ro = open_readonly(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO assist_quick_alert_state (alert_key) VALUES ('x')")
    finally:
        ro.close()
    assert "mode=ro" in Path(open_readonly.__code__.co_filename).read_text()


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
        "httpx",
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


def test_runbook_rows_are_present() -> None:
    text = (_ROOT / "docs/ops/quick-live.md").read_text()
    assert "watchdog alert tested" in text
    assert "web container does not see `JARVISE_QUICK_GUARD`" in text
    assert "whole-VPS outage is silent" in text
    assert "quick_guard_ok" in text
    assert "seeded-risk repair" in text
    assert "quick_spread_sampling_on on" in text
    assert "spread-report" in text
