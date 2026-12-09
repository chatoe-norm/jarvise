"""Jobs /healthz coarse guard fields and token-gated gauges. No socket."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from io import BytesIO
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect

from jarvise.jobs import JobHandler
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_obs.metrics import snapshot_for_tests
from jarvise_web.app import healthz
from jarvise_web.quick_watchdog import publish_guard_gauges, read_guard_health

pytestmark = pytest.mark.usefixtures("_no_socket")

# Body of jobs GET /healthz before the coarse guard fields.
LEGACY_JOBS_HEALTH_KEYS = frozenset({"ok", "paper_only"})
NOW_S = 2_000.0
NOW_MS = 2_000_000
MISS_MS = 30_000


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
        "JARVISE_JOBS_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


class _Handler(JobHandler):
    def __init__(self) -> None:
        self.command = "GET"
        self.path = "/healthz"
        self.headers: dict[str, str] = {}
        self.wfile = BytesIO()
        self._status: int | None = None

    def send_response(self, code: int, message: str | None = None) -> None:
        self._status = code

    def send_header(self, keyword: str, value: str) -> None:
        return

    def end_headers(self) -> None:
        return


def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvise.jobs.time.time", lambda: NOW_S)


def _dispatch(monkeypatch: pytest.MonkeyPatch, path: Path | None) -> tuple[int | None, dict[str, object]]:
    _clock(monkeypatch)
    if path is not None:
        monkeypatch.setenv("JARVISE_DB", str(path))
    else:
        monkeypatch.delenv("JARVISE_DB", raising=False)
    handler = _Handler()
    handler._dispatch()
    payload = json.loads(handler.wfile.getvalue())
    return handler._status, payload


def _beat(path: Path, *, updated_at: int, last_ok: int, guard_mode: str = "alert") -> None:
    conn = connect(path.parent, path.name)
    conn.execute(
        """
        INSERT INTO assist_quick_heartbeat (
            worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms
        ) VALUES ('guard', ?, 'dryrun', ?, ?)
        """,
        (last_ok, guard_mode, updated_at),
    )
    conn.commit()
    conn.close()


def test_healthz_keeps_the_legacy_keys_and_adds_only_the_coarse_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "health.db"
    _beat(path, updated_at=NOW_MS, last_ok=NOW_MS - 1_000)
    status, payload = _dispatch(monkeypatch, path)
    assert status == 200
    assert set(payload) == LEGACY_JOBS_HEALTH_KEYS | {"quick_guard_ok", "quick_guard_last_ok_age_s"}
    assert payload["ok"] is True
    assert payload["paper_only"] is True
    assert payload["quick_guard_ok"] is True
    assert payload["quick_guard_last_ok_age_s"] == 1
    raw = json.dumps(payload)
    assert "dryrun" not in raw
    assert "alert" not in raw
    assert "guard_mode" not in payload
    assert "quick_mode" not in payload


def test_healthz_ok_follows_last_ok_not_a_fresh_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "split.db"
    _beat(path, updated_at=NOW_MS, last_ok=NOW_MS - 1_000_000)
    _status, payload = _dispatch(monkeypatch, path)
    assert payload["quick_guard_ok"] is False
    assert payload["quick_guard_last_ok_age_s"] == 1_000


@pytest.mark.parametrize("age_ms,ok", [(MISS_MS - 1, True), (MISS_MS, False), (MISS_MS + 1, False)])
def test_healthz_last_ok_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age_ms: int, ok: bool
) -> None:
    path = tmp_path / f"bound-{age_ms}.db"
    _beat(path, updated_at=NOW_MS - age_ms, last_ok=NOW_MS - age_ms)
    _status, payload = _dispatch(monkeypatch, path)
    assert payload["quick_guard_ok"] is ok
    assert payload["quick_guard_last_ok_age_s"] == age_ms // 1000


def test_healthz_clock_behind_the_stamp_stays_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "behind.db"
    _beat(path, updated_at=NOW_MS + 5_000, last_ok=NOW_MS + 5_000)
    _status, payload = _dispatch(monkeypatch, path)
    assert payload["quick_guard_ok"] is True
    assert payload["quick_guard_last_ok_age_s"] == 0


def test_guard_mode_off_is_not_ok_and_the_mode_stays_off_the_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "off.db"
    _beat(path, updated_at=NOW_MS, last_ok=NOW_MS, guard_mode="off")
    _status, payload = _dispatch(monkeypatch, path)
    assert payload["quick_guard_ok"] is False
    assert payload["quick_guard_last_ok_age_s"] == 0
    raw = json.dumps(payload)
    assert "off" not in raw


def test_missing_database_does_not_break_healthz_or_create_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "absent.db"
    status, payload = _dispatch(monkeypatch, path)
    assert status == 200
    assert payload["ok"] is True
    assert payload["paper_only"] is True
    assert payload["quick_guard_ok"] is False
    assert payload["quick_guard_last_ok_age_s"] is None
    assert not path.exists()


def test_a_failing_health_computation_keeps_the_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_path: Path, _now_ms: int) -> object:
        raise RuntimeError("db")

    monkeypatch.setattr("jarvise.jobs.read_guard_health", boom)
    status, payload = _dispatch(monkeypatch, tmp_path / "unused.db")
    assert status == 200
    assert payload["ok"] is True
    assert payload["paper_only"] is True
    assert payload["quick_guard_ok"] is False


def test_metrics_gauges_are_token_gated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "metrics.db"
    _beat(path, updated_at=NOW_MS, last_ok=NOW_MS - 2_500)
    monkeypatch.setenv("JARVISE_DB", str(path))
    monkeypatch.setenv("JARVISE_JOBS_TOKEN", "jobs-token")
    blocked = _Handler()
    blocked.path = "/metrics"
    blocked._dispatch()
    assert blocked._status == 401
    opened = _Handler()
    opened.path = "/metrics"
    opened.headers = {"X-Jarvise-Token": "jobs-token"}
    opened._dispatch()
    assert opened._status == 200
    body = opened.wfile.getvalue().decode()
    assert 'jarvise_quick_mode{mode="dryrun"}' in body
    assert 'jarvise_quick_guard_mode{mode="alert"}' in body
    assert "jarvise_quick_guard_last_ok_ms" in body
    assert "edge-1" not in body


def test_metrics_failure_still_returns_the_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_path: Path) -> None:
        raise RuntimeError("db")

    monkeypatch.setattr("jarvise.jobs.publish_guard_gauges", boom)
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "nope.db"))
    handler = _Handler()
    handler.path = "/metrics"
    handler._dispatch()
    assert handler._status == 200
    assert "jarvise_up" in handler.wfile.getvalue().decode()


def test_health_future_stamp_is_fresh_inside_skew_and_unknown_beyond(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "future.db"
    skew = max(MISS_MS, 60_000)
    _beat(path, updated_at=NOW_MS + skew, last_ok=NOW_MS + skew)
    fresh = read_guard_health(path, NOW_MS)
    assert fresh.ok is True
    assert fresh.last_ok_age_s == 0
    conn = connect(path.parent, path.name)
    conn.execute(
        """
        UPDATE assist_quick_heartbeat
        SET last_ok_ms=?, updated_at_ms=?
        WHERE worker='guard'
        """,
        (NOW_MS + skew + 1, NOW_MS + skew + 1),
    )
    conn.commit()
    conn.close()
    stale = read_guard_health(path, NOW_MS)
    assert stale.ok is False
    assert stale.last_ok_age_s is None
    status, payload = _dispatch(monkeypatch, path)
    assert status == 200
    assert payload["quick_guard_ok"] is False
    assert payload["quick_guard_last_ok_age_s"] is None


def test_health_threshold_follows_nondefault_settings(
    tmp_path: Path,
) -> None:
    path = tmp_path / "custom.db"
    _beat(path, updated_at=NOW_MS, last_ok=NOW_MS - 20_000)
    conn = connect(path.parent, path.name)
    assert set_inert_override(conn, "quick_guard_interval_s", 4, 1).ok
    assert set_inert_override(conn, "quick_hb_miss_mult", 4, 1).ok
    conn.close()
    snap = read_guard_health(path, NOW_MS)
    assert snap.ok is False
    assert snap.last_ok_age_s == 20


def test_locked_database_healthz_answers_within_one_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "locked.db"
    _beat(path, updated_at=NOW_MS, last_ok=NOW_MS)
    holder = sqlite3.connect(path, timeout=1.0)
    holder.execute("PRAGMA locking_mode=EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    holder.execute("SELECT 1 FROM assist_quick_heartbeat").fetchone()
    caplog.set_level(logging.WARNING, logger="jarvise_web.quick_watchdog")
    try:
        started = time.monotonic()
        status, payload = _dispatch(monkeypatch, path)
        elapsed = time.monotonic() - started
        status_again, payload_again = _dispatch(monkeypatch, path)
    finally:
        holder.close()
    assert status == 200
    assert payload["ok"] is True
    assert payload["quick_guard_ok"] is False
    assert payload["quick_guard_last_ok_age_s"] is None
    assert elapsed < 2.0
    assert status_again == 200
    assert payload_again["quick_guard_ok"] is False
    health_logs = [rec.message for rec in caplog.records if "health" in rec.message]
    assert len(health_logs) == 1


def test_guard_gauges_clear_the_previous_mode_and_skip_a_non_positive_stamp(tmp_path: Path) -> None:
    path = tmp_path / "modes.db"
    _beat(path, updated_at=NOW_MS, last_ok=NOW_MS, guard_mode="alert")
    publish_guard_gauges(path)
    conn = connect(path.parent, path.name)
    conn.execute(
        """
        UPDATE assist_quick_heartbeat
        SET quick_mode='live', guard_mode='on', last_ok_ms=0
        WHERE worker='guard'
        """
    )
    conn.commit()
    conn.close()
    publish_guard_gauges(path)
    gauges = snapshot_for_tests()["gauges"]
    assert gauges['jarvise_quick_mode|mode="dryrun"'] == 0.0
    assert gauges['jarvise_quick_mode|mode="live"'] == 1.0
    assert gauges['jarvise_quick_guard_mode|mode="alert"'] == 0.0
    assert gauges['jarvise_quick_guard_mode|mode="on"'] == 1.0
    assert gauges.get("jarvise_quick_guard_last_ok_ms") != 0.0


def test_web_healthz_is_unchanged() -> None:
    body = healthz()
    assert set(body) == {"ok", "paper_only", "disk"}
    assert "quick_guard_ok" not in body
    assert "quick_guard_last_ok_age_s" not in body
