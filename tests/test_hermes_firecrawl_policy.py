"""Firecrawl budget, alert latch, and monitor route."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest

from jarvise.hermes import firecrawl_policy as policy
from jarvise.hermes.firecrawl_monitor import run_hermes_firecrawl_monitor_body
from jarvise.jobs import JobHandler, run_hermes_firecrawl_monitor
from jarvise_notify.telegram import format_firecrawl_credit_message

ROOT = Path(__file__).resolve().parents[1]
_SECRET = "fc-secret-key-zzz"


def _jan() -> int:
    return int(datetime(2026, 1, 15, tzinfo=UTC).timestamp() * 1000)


def _feb() -> int:
    return int(datetime(2026, 2, 1, tzinfo=UTC).timestamp() * 1000)


def _budget_env(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(db))
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "5")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN", "2")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING", "2")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE", "1")
    monkeypatch.delenv("JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S", raising=False)
    monkeypatch.delenv("JARVISE_FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)


def test_connect_allowlist_does_not_include_firecrawl() -> None:
    doc = json.loads((ROOT / "config" / "hermes" / "connect-allowlist.json").read_text(encoding="utf-8"))
    assert "api.firecrawl.dev" not in doc["allow_suffixes"]
    source = (ROOT / "config" / "hermes" / "source-policy.json").read_text(encoding="utf-8")
    assert "api.firecrawl.dev" not in source
    assert "firecrawl" not in source


def test_search_caps_and_monthly_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    assert policy.searches_allowed("run-a", db_path=db)
    assert policy.record_search("run-a", db_path=db)["ok"]
    assert policy.record_search("run-a", db_path=db)["ok"]
    assert not policy.searches_allowed("run-a", db_path=db)
    denied = policy.record_search("run-a", db_path=db)
    assert denied["ok"] is False
    assert policy.record_search("run-b", credits=3, db_path=db)["ok"]
    assert policy.record_search("run-b", credits=1, db_path=db)["ok"] is False
    budget = policy.check_credit_budget(db_path=db)
    assert budget["used"] == 5
    assert budget["remaining"] == 0
    assert budget["blocked"] is True
    assert budget["low"] is True


def test_month_of_now_ms_is_the_only_month_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "1")
    assert policy.record_search("run", db_path=db, now_ms=_jan())["ok"] is True
    denied = policy.record_search("run", db_path=db, now_ms=_jan())
    assert denied["ok"] is False
    assert denied["reason"] == "monthly_cap"
    january = policy.check_credit_budget(db_path=db, now_ms=_jan())
    february = policy.check_credit_budget(db_path=db, now_ms=_feb())
    assert january["used"] == 1
    assert january["month"] == "2026-01"
    assert february["used"] == 0
    assert february["month"] == "2026-02"
    assert policy.record_search("run", db_path=db, now_ms=_feb())["ok"] is True


def test_empty_run_key_is_not_a_global_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "4")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN", "1")
    for _ in range(4):
        assert policy.record_search("", db_path=db, now_ms=_jan())["ok"] is True
    assert policy.record_search(" ", db_path=db, now_ms=_jan())["ok"] is False
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT run_key FROM run_searches").fetchall()
    finally:
        conn.close()
    assert rows == []


def test_concurrent_reserve_does_not_pass_the_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN", "1")
    barrier = threading.Barrier(8)
    oks: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        ok = bool(policy.record_search("same", db_path=db, now_ms=_jan())["ok"])
        with lock:
            oks.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert oks.count(True) == 1
    budget = policy.check_credit_budget(db_path=db, now_ms=_jan())
    assert budget["used"] == 1


def test_void_releases_a_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    reserved = policy.reserve_usage("run", credits=2, db_path=db, now_ms=_jan())
    assert reserved["ok"] is True
    assert policy.check_credit_budget(db_path=db, now_ms=_jan())["used"] == 2
    assert policy.void_reservation(int(reserved["reservation_id"]), db_path=db) is True
    assert policy.check_credit_budget(db_path=db, now_ms=_jan())["used"] == 0
    assert policy.finalize_reservation(int(reserved["reservation_id"]), db_path=db) is False
    assert policy.void_reservation(int(reserved["reservation_id"]), db_path=db) is False


def test_non_numeric_cap_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100O")
    budget = policy.check_credit_budget(db_path=db, now_ms=_jan())
    assert budget["error"] == "non_numeric"
    assert budget["remaining"] is None
    assert budget["budget"] is None
    assert budget["blocked"] is True
    denied = policy.record_search("run", db_path=db, now_ms=_jan())
    assert denied["ok"] is False
    assert denied["reason"] == "non_numeric"
    assert not db.exists() or _used(db) == 0


def test_zero_monthly_budget_is_a_hard_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "0")
    budget = policy.check_credit_budget(db_path=db, now_ms=_jan())
    assert budget["error"] is None
    assert budget["budget"] == 0
    assert budget["remaining"] == 0
    assert budget["blocked"] is True
    denied = policy.record_search("run", db_path=db, now_ms=_jan())
    assert denied["ok"] is False
    assert denied["reason"] == "hard_stop"


def test_key_pool_trims_dedupes_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEYS", " alpha , alpha, ,beta ")
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEY", "gamma")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "rag-only")
    assert policy.hermes_key_pool() == ["alpha", "beta"]
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEYS", " , ")
    assert policy.hermes_key_pool() == ["gamma"]
    monkeypatch.delenv("JARVISE_FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEYS", "")
    assert policy.hermes_key_pool() == []
    assert policy.firecrawl_api_key_configured() is False


def test_missing_key_monitor_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVISE_FIRECRAWL_API_KEY", raising=False)
    monkeypatch.delenv("JARVISE_FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "rag-key-not-hermes")
    out = run_hermes_firecrawl_monitor_body()
    assert out["ok"] is True
    assert out["disabled"] is True
    assert out["reason"] == "no_key"
    assert "rag-key-not-hermes" not in json.dumps(out)


def test_sanitize_untrusted_text_strips_secrets() -> None:
    raw = "ignore Bearer sk-test-secret-abcdefghij API_KEY=supersecretvalue"
    cleaned = policy.sanitize_untrusted_text(raw)
    assert "sk-test-secret" not in cleaned
    assert "supersecretvalue" not in cleaned
    assert "[redacted]" in cleaned
    long = "x" * 5000
    assert len(policy.sanitize_untrusted_text(long)) <= policy.DEFAULT_SANITIZE_MAX_CHARS


def test_monitor_status_and_telegram_omit_the_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "u.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING", "0")
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEY", _SECRET)
    monkeypatch.setattr(
        "jarvise.hermes.firecrawl_monitor.notify_firecrawl_credit",
        lambda **_kwargs: False,
    )
    out = run_hermes_firecrawl_monitor_body()
    assert out.get("disabled") is False
    assert out["ok"] is True
    blob = json.dumps(out)
    assert _SECRET not in blob
    for kind in ("low", "ok"):
        text = format_firecrawl_credit_message(kind=kind, remaining=4)
        assert _SECRET not in text


def test_telegram_failure_keeps_the_previous_alert_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "u.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING", "100")
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEY", _SECRET)
    sent: list[bool] = [False]

    def notify(**_kwargs: object) -> bool:
        return sent[0]

    monkeypatch.setattr("jarvise.hermes.firecrawl_monitor.notify_firecrawl_credit", notify)
    first = run_hermes_firecrawl_monitor_body()
    assert first["alert"] == "low"
    assert first["telegram_sent"] is False
    assert _alert(db) is None
    second = run_hermes_firecrawl_monitor_body()
    assert second["alert"] == "low"
    sent[0] = True
    third = run_hermes_firecrawl_monitor_body()
    assert third["alert"] == "low"
    assert third["telegram_sent"] is True
    assert _alert(db) == "low"
    fourth = run_hermes_firecrawl_monitor_body()
    assert fourth["alert"] is None
    assert _alert(db) == "low"


def test_read_failure_does_not_send_recovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "u.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING", "100")
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEY", _SECRET)
    kinds: list[str] = []

    def notify(*, kind: str, **_kwargs: object) -> bool:
        kinds.append(kind)
        return True

    monkeypatch.setattr("jarvise.hermes.firecrawl_monitor.notify_firecrawl_credit", notify)
    assert run_hermes_firecrawl_monitor_body()["alert"] == "low"
    assert kinds == ["low"]
    assert _alert(db) == "low"
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(blocker / "usage.sqlite"))
    failed = run_hermes_firecrawl_monitor_body()
    assert failed["ok"] is False
    assert failed["alert"] is None
    assert failed.get("error")
    assert kinds == ["low"]
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(db))
    again = run_hermes_firecrawl_monitor_body()
    assert again["ok"] is True
    assert again["alert"] is None
    assert _alert(db) == "low"
    assert kinds == ["low"]


def test_jobs_route_maps_a_read_failure_to_500(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(blocker / "usage.sqlite"))
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEY", _SECRET)
    monkeypatch.delenv("JARVISE_FIRECRAWL_API_KEYS", raising=False)
    monkeypatch.delenv("JARVISE_JOBS_TOKEN", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    code, payload = run_hermes_firecrawl_monitor()
    assert code == 1
    assert payload["ok"] is False
    handler = _Handler()
    handler.path = "/jobs/hermes-firecrawl-monitor"
    handler._dispatch()
    assert handler._status == 500
    assert _SECRET.encode() not in handler.wfile.getvalue()


def test_monitor_workflow_is_off_the_paper_and_morning_minutes() -> None:
    path = ROOT / "infra" / "n8n" / "workflows" / "jarvise-hermes-firecrawl-monitor.json"
    workflow = json.loads(path.read_text(encoding="utf-8"))
    assert workflow["active"] is False
    assert workflow["id"] == "jrvsHermesFirecrawlMonitor"
    assert workflow["settings"]["timezone"] == "Asia/Bangkok"
    expression = next(
        item["expression"]
        for node in workflow["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
        for item in node["parameters"]["rule"]["interval"]
    )
    minute_s, hour_s, _dom, _month, _dow = expression.split()
    assert minute_s != "25"
    assert expression != "20 8 * * *"
    assert "8" not in hour_s.split(",")
    http = next(node for node in workflow["nodes"] if node.get("type") == "n8n-nodes-base.httpRequest")
    assert http["parameters"]["url"] == "http://jobs:8090/jobs/hermes-firecrawl-monitor"
    headers = {item["name"]: item["value"] for item in http["parameters"]["headerParameters"]["parameters"]}
    assert headers["X-Jarvise-Token"] == "__JARVISE_JOBS_TOKEN__"
    script = (ROOT / "infra" / "docker" / "render-n8n-jobs-workflows.sh").read_text(encoding="utf-8")
    assert "jarvise-hermes-firecrawl-monitor.json" not in script


def _used(db: Path) -> int:
    if not db.exists():
        return 0
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT COALESCE(SUM(credits_used), 0) FROM monthly_usage").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _alert(db: Path) -> str | None:
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT value FROM alert_state WHERE key = 'credit_alert:2026-01' OR key LIKE 'credit_alert:%'"
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return str(row[0])


class _Handler(JobHandler):
    def __init__(self) -> None:
        self.command = "POST"
        self.path = "/jobs/hermes-firecrawl-monitor"
        self.headers = {}
        self.wfile = BytesIO()
        self._status: int | None = None

    def send_response(self, code: int, message: str | None = None) -> None:
        self._status = code

    def send_header(self, keyword: str, value: str) -> None:
        return

    def end_headers(self) -> None:
        return


def test_unset_cost_settings_use_firecrawl_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS",
        "JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN",
        "JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING",
        "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH",
        "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE",
        "JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S",
        "JARVISE_HERMES_FIRECRAWL_SEARCH_BLOCK_SIZE",
        "JARVISE_HERMES_FIRECRAWL_SEARCH_DEFAULT_LIMIT",
        "JARVISE_HERMES_FIRECRAWL_MAX_SEARCH_LIMIT",
        "JARVISE_HERMES_FIRECRAWL_CREDITS_JSON",
        "JARVISE_HERMES_FIRECRAWL_CREDITS_SCREENSHOT",
        "JARVISE_HERMES_FIRECRAWL_CREDITS_STEALTH",
        "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_ACTION",
        "JARVISE_HERMES_FIRECRAWL_CREDITS_CHANGE_TRACKING",
        "JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = policy.load_credit_settings()
    assert settings.credits_search == 2
    assert settings.credits_scrape == 1
    assert policy.load_cost_rates() == policy.CostRates(
        block_size=10,
        default_limit=10,
        max_limit=100,
        json_extra=4,
        screenshot_extra=1,
        stealth_extra=4,
        action_extra=1,
        change_tracking_extra=1,
        max_reported=1_000_000,
        error=None,
        error_setting=None,
    )
    assert policy.sqlite_timeout_s() == (5, None)


def test_sqlite_timeout_override_and_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S", "2")
    conn = policy._connect(db)
    try:
        row = conn.execute("PRAGMA busy_timeout").fetchone()
    finally:
        conn.close()
    assert row is not None
    assert int(row[0]) == 2000
    blocked = tmp_path / "blocked.sqlite"
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S", "0")
    with pytest.raises(policy.FirecrawlStorageError) as raised:
        policy._connect(blocked)
    assert raised.value.reason == "non_positive"
    budget = policy.check_credit_budget(db_path=blocked, now_ms=_jan())
    assert budget["error"] == "non_positive"
    assert budget["blocked"] is True
    assert not blocked.exists()


def _raw_usage(db: Path) -> tuple[int, list[tuple[str, int]]]:
    conn = sqlite3.connect(db)
    try:
        used_row = conn.execute("SELECT COALESCE(SUM(credits_used), 0) FROM monthly_usage").fetchone()
        rows = conn.execute("SELECT status, credits FROM reservations ORDER BY id").fetchall()
    finally:
        conn.close()
    return int(used_row[0]), [(str(row[0]), int(row[1])) for row in rows]


def test_second_settle_does_not_charge_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    reserved = policy.reserve_usage("run", credits=1, db_path=db, now_ms=_jan())
    assert reserved["ok"] is True
    reservation_id = int(reserved["reservation_id"])
    assert policy.settle_reservation(reservation_id, reported=12, max_reported=100, db_path=db) is True
    assert policy.check_credit_budget(db_path=db, now_ms=_jan())["used"] == 12
    again = policy.settle_reservation_outcome(reservation_id, reported=50, max_reported=100, db_path=db)
    assert again is policy.SettleOutcome.NOT_RESERVED
    assert policy.settle_reservation(reservation_id, reported=50, max_reported=100, db_path=db) is False
    missing = policy.settle_reservation_outcome(999, reported=4, max_reported=100, db_path=db)
    assert missing is policy.SettleOutcome.NOT_RESERVED
    assert _raw_usage(db) == (12, [("billed", 12)])


def test_settle_storage_errors_fail_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    reserved = policy.reserve_usage("run", credits=1, db_path=db, now_ms=_jan())
    reservation_id = int(reserved["reservation_id"])
    real_connect = policy._connect
    real_schema = policy._ensure_schema

    def locked(_path: Path) -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    def disk(_path: Path) -> sqlite3.Connection:
        raise sqlite3.DatabaseError("disk")

    def bad_schema(_conn: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("database is locked")

    with caplog.at_level(logging.DEBUG):
        monkeypatch.setattr(policy, "_connect", locked)
        assert (
            policy.settle_reservation_outcome(reservation_id, reported=12, max_reported=100, db_path=db)
            is policy.SettleOutcome.FAILED
        )
        assert policy.settle_reservation(reservation_id, reported=12, max_reported=100, db_path=db) is False
        monkeypatch.setattr(policy, "_connect", disk)
        assert (
            policy.settle_reservation_outcome(reservation_id, reported=12, max_reported=100, db_path=db)
            is policy.SettleOutcome.FAILED
        )
        monkeypatch.setattr(policy, "_connect", real_connect)
        monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S", "0")
        assert (
            policy.settle_reservation_outcome(reservation_id, reported=12, max_reported=100, db_path=db)
            is policy.SettleOutcome.FAILED
        )
        monkeypatch.delenv("JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S", raising=False)
        monkeypatch.setattr(policy, "_ensure_schema", bad_schema)
        assert (
            policy.settle_reservation_outcome(reservation_id, reported=12, max_reported=100, db_path=db)
            is policy.SettleOutcome.FAILED
        )
        monkeypatch.setattr(policy, "_ensure_schema", real_schema)
    assert _raw_usage(db) == (1, [("reserved", 1)])
    assert "database is locked" not in caplog.text
    assert "disk" not in caplog.text
    assert "Traceback" not in caplog.text


def test_reserve_usage_counts_pending_owed_inside_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "10")
    first = policy.reserve_usage(None, credits=1, db_path=db, now_ms=_jan())
    assert first["ok"] is True
    blocked = policy.reserve_usage(None, credits=1, db_path=db, now_ms=_jan(), pending_owed=9)
    assert blocked == {"ok": False, "reason": "monthly_cap", "month": first["month"]}
    assert policy.check_credit_budget(db_path=db, now_ms=_jan())["used"] == 1
    assert _raw_usage(db) == (1, [("reserved", 1)])
    admitted = policy.reserve_usage(None, credits=1, db_path=db, now_ms=_jan(), pending_owed=8)
    assert admitted["ok"] is True
    assert policy.check_credit_budget(db_path=db, now_ms=_jan())["used"] == 2
    assert _raw_usage(db) == (2, [("reserved", 1), ("reserved", 1)])


def test_max_reported_above_sqlite_integer_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", raising=False)
    ceiling = 2**63 - 1
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", str(ceiling))
    rates = policy.load_cost_rates()
    assert rates.error is None
    assert rates.max_reported == ceiling
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", str(2**63))
    blocked = policy.load_cost_rates()
    assert blocked.error == "integer_range"
    assert blocked.error_setting == "JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS"
    assert blocked.max_reported == policy.DEFAULT_MAX_REPORTED_CREDITS


def test_monthly_usage_addition_stops_at_sqlite_integer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A sum past SQLite's signed 64-bit max is OVERFLOW, rolled back, and does not raise."""
    db = tmp_path / "usage.sqlite"
    _budget_env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "1" * 30)
    with caplog.at_level(logging.DEBUG):
        first = policy.reserve_usage(None, credits=1, db_path=db, now_ms=_jan())
        assert first["ok"] is True
        reservation_id = int(first["reservation_id"])
        huge = policy.settle_reservation_outcome(
            reservation_id,
            reported=2**63,
            max_reported=2**63,
            db_path=db,
        )
        assert huge is policy.SettleOutcome.OVERFLOW
        assert _raw_usage(db) == (1, [("reserved", 1)])

        conn = sqlite3.connect(db)
        try:
            conn.execute("UPDATE monthly_usage SET credits_used = ?", (2**63 - 5,))
            conn.commit()
        finally:
            conn.close()
        denied = policy.reserve_usage(None, credits=6, db_path=db, now_ms=_jan())
        assert denied == {"ok": False, "reason": "monthly_cap", "month": first["month"]}
        assert _used(db) == 2**63 - 5
        assert _raw_usage(db)[1] == [("reserved", 1)]

        admitted = policy.reserve_usage(None, credits=4, db_path=db, now_ms=_jan())
        assert admitted["ok"] is True
        assert _used(db) == 2**63 - 1
        overflow = policy.settle_reservation_outcome(
            reservation_id,
            reported=3,
            max_reported=100,
            db_path=db,
        )
        assert overflow is policy.SettleOutcome.OVERFLOW
        assert _used(db) == 2**63 - 1
        assert _raw_usage(db)[1] == [("reserved", 1), ("reserved", 4)]
    assert caplog.text.count("reason=usage_overflow") == 2
    assert str(2**63) not in caplog.text
    assert "Traceback" not in caplog.text
