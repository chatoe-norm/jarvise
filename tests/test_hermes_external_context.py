"""Hermes external context: redacted fetches, non-WAL publish, MCP read."""

from __future__ import annotations

import ast
import fcntl
import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from httpx._types import SyncByteStream
from tests.test_compose_env import _service_env

from jarvise.hermes_external.constants import (
    ROW_KIND_ALPHA,
    ROW_KIND_COINGECKO,
    ROW_KIND_FRED,
    ROW_KIND_SESSION,
    SCHEMA_KIND,
    SETTINGS_VERSION,
)
from jarvise.hermes_external.db import ExternalRow, fetch_row, published_at_ms, read_external_db
from jarvise.hermes_external.fetch import run_hermes_external_fetch_body
from jarvise.hermes_external.publish import publish_external_snapshot
from jarvise.hermes_external.redact import install_query_redaction
from jarvise.hermes_external.settings import (
    context_mcp_compose_defaults,
    jobs_compose_defaults,
    load_external_settings,
)
from jarvise_context_mcp.queries import ContextTools
from jarvise_context_mcp.snapshot_store import SnapshotStore, ms_iso

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "jarvise" / "hermes_external"
_FRED_SECRET = "synthetic-fred-key-9f3a7c"
_ALPHA_SECRET = "synthetic-alpha-key-b81e2d"
_CG_SECRET = "synthetic-cg-key-44c0aa"
_EXTERNAL_ENV = (
    "JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S",
    "JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S",
    "JARVISE_HERMES_EXTERNAL_MAX_BODY_BYTES",
    "JARVISE_HERMES_EXTERNAL_MACRO_STALE_AFTER_MS",
    "JARVISE_HERMES_EXTERNAL_SESSION_STALE_AFTER_MS",
    "JARVISE_HERMES_SESSION_ASIA_HOURS",
    "JARVISE_HERMES_SESSION_LONDON_HOURS",
    "JARVISE_HERMES_SESSION_NEW_YORK_HOURS",
    "JARVISE_COINGECKO_API_KEY",
    "JARVISE_FRED_API_KEY",
    "JARVISE_ALPHAVANTAGE_API_KEY",
)


@pytest.fixture(autouse=True)
def _clear_external_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _EXTERNAL_ENV:
        monkeypatch.delenv(name, raising=False)


def _arm(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")


def _secret_absent(caplog: pytest.LogCaptureFixture, secret: str, *blobs: object) -> None:
    assert secret not in caplog.text
    for record in caplog.records:
        assert secret not in record.getMessage()
        if record.exc_text:
            assert secret not in record.exc_text
    for blob in blobs:
        assert secret not in blob


def _tools(external: Path, context: Path) -> ContextTools:
    return ContextTools(
        SnapshotStore(context),
        digest_dir=external.parent / "digests",
        qdrant_url="http://127.0.0.1:6333",
        qdrant_key="",
        external_db=external,
    )


def _session_row(now_ms: int) -> ExternalRow:
    return ExternalRow(
        kind=ROW_KIND_SESSION,
        source="session_clock",
        payload={"settings_version": SETTINGS_VERSION, "local_time": "09:00", "weekday": "Mon"},
        as_of_ms=None,
        fetched_at_ms=now_ms,
        stale=False,
    )


def _macro_row(kind: str, now_ms: int, as_of_ms: int | None) -> ExternalRow:
    return ExternalRow(
        kind=kind,
        source=kind,
        payload={"value": "4.2"},
        as_of_ms=as_of_ms,
        fetched_at_ms=now_ms,
        stale=False,
    )


class _Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class _CountingStream(SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.reads = 0

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.reads += 1
            yield chunk


class _Drip(SyncByteStream):
    def __init__(self, clock: _Clock, *, steps: int, step_s: float) -> None:
        self.clock = clock
        self.steps = steps
        self.step_s = step_s
        self.reads = 0

    def __iter__(self) -> Iterator[bytes]:
        for _ in range(self.steps):
            self.clock.advance(self.step_s)
            self.reads += 1
            yield b'{"ok":true}'


def _point(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DB", str(db))


def test_external_package_does_not_import_the_trader() -> None:
    forbidden = {"jarvise_trader", "jarvise_trade", "jarvise_assist"}
    for path in PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = {node.module.split(".")[0]}
            else:
                continue
            assert names.isdisjoint(forbidden), path.name


def test_publish_is_delete_journal_without_sidecars(tmp_path: Path) -> None:
    db = tmp_path / "external_context.db"
    now = 1_700_000_000_000
    result = publish_external_snapshot(db, [_session_row(now)], now_ms=now)
    assert result["ok"] is True
    assert result["published_at_ms"] == now
    with read_external_db(db) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        assert mode is not None
        assert str(mode[0]).lower() == "delete"
        assert published_at_ms(conn) == now
        kind = conn.execute("SELECT value FROM schema_meta WHERE key = 'kind'").fetchone()
        assert kind is not None
        assert kind["value"] == SCHEMA_KIND
        row = fetch_row(conn, ROW_KIND_SESSION)
    assert row is not None
    assert row["schema_version"] == "v1"
    assert row["fetched_at_ms"] == now
    names = [item.name for item in tmp_path.iterdir()]
    assert not any(name.endswith("-wal") or name.endswith("-shm") for name in names)


def test_fetch_skips_missing_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)

    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("missing keys must not open a connection")

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    assert out["ok"] is True
    assert out["rows"][ROW_KIND_SESSION] == "ok"
    assert out["rows"][ROW_KIND_COINGECKO] == "skipped"
    assert out["reasons"][ROW_KIND_COINGECKO] == "missing_key"
    assert out["failed"] == []
    with read_external_db(db) as conn:
        count = conn.execute("SELECT COUNT(*) FROM external_rows").fetchone()
    assert count is not None
    assert count[0] == 1


def test_http_failure_is_not_a_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)

    def handler(request: httpx.Request) -> httpx.Response:
        assert "stlouisfed" in request.url.host
        return httpx.Response(403)

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    dumped = json.dumps(out)
    assert out["ok"] is True
    assert out["rows"][ROW_KIND_FRED] == "error"
    assert out["reasons"][ROW_KIND_FRED] == "http_status"
    assert out["rows"][ROW_KIND_COINGECKO] == "skipped"
    assert out["failed"] == [ROW_KIND_FRED]
    assert _FRED_SECRET not in dumped
    assert _FRED_SECRET.encode() not in db.read_bytes()


def test_context_mcp_reads_the_clock_at_read_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    run_hermes_external_fetch_body()
    context = tmp_path / "context.db"
    tools = _tools(db, context)
    assert tools.store.stale() is True
    clock = tools.session_clock_info()
    assert clock["ok"] is True
    assert clock["stale"] is False
    window = clock["rows"][0]["payload"]["no_overnight_window"]
    assert window["start"] == "23:30"
    assert window["end"] == "07:30"
    assert window["enabled"] is False
    assert clock["rows"][0]["payload"]["sessions"][0]["hours_local"] == "08:00\u201317:00"
    macro = tools.external_macro_snapshot()
    assert macro["ok"] is True
    assert macro["rows"] == []
    assert macro["stale"] is True


def test_logged_exceptions_redact_query_keys(caplog: pytest.LogCaptureFixture) -> None:
    install_query_redaction()
    _arm(caplog)
    secret = "synthetic-status-key-77ab"
    request = httpx.Request("GET", f"https://example.test/fred?api_key={secret}&file_type=json")
    response = httpx.Response(403, request=request)
    status = httpx.HTTPStatusError(
        f"Client error '403 Forbidden' for url '{request.url}'",
        request=request,
        response=response,
    )
    logging.getLogger("httpx").error("status failed", exc_info=(type(status), status, None))
    connect = httpx.ConnectError(f"failed https://www.alphavantage.co/query?apikey={secret}")
    logging.getLogger("httpcore").error("connect failed", exc_info=(type(connect), connect, None))
    _secret_absent(caplog, secret)
    assert "api_key=REDACTED" in caplog.text
    assert "apikey=REDACTED" in caplog.text


@pytest.mark.parametrize(
    ("env_name", "kind", "host", "query_name", "secret", "status_code"),
    [
        ("JARVISE_FRED_API_KEY", ROW_KIND_FRED, "stlouisfed.org", "api_key", _FRED_SECRET, 200),
        ("JARVISE_FRED_API_KEY", ROW_KIND_FRED, "stlouisfed.org", "api_key", _FRED_SECRET, 403),
        ("JARVISE_ALPHAVANTAGE_API_KEY", ROW_KIND_ALPHA, "alphavantage.co", "apikey", _ALPHA_SECRET, 200),
        ("JARVISE_ALPHAVANTAGE_API_KEY", ROW_KIND_ALPHA, "alphavantage.co", "apikey", _ALPHA_SECRET, 503),
    ],
)
def test_query_keys_never_reach_logs_results_or_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env_name: str,
    kind: str,
    host: str,
    query_name: str,
    secret: str,
    status_code: int,
) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv(env_name, secret)
    _arm(caplog)
    today = datetime.now(tz=UTC).date().isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        assert host in request.url.host
        assert secret in str(request.url)
        if status_code != 200:
            return httpx.Response(status_code)
        if kind == ROW_KIND_FRED:
            body = {"observations": [{"date": today, "value": "4.1"}]}
        else:
            body = {
                "Realtime Currency Exchange Rate": {
                    "1. From_Currency Code": "USD",
                    "3. To_Currency Code": "THB",
                    "5. Exchange Rate": "34.5",
                    "6. Last Refreshed": f"{today} 00:00:00",
                }
            }
        return httpx.Response(200, json=body)

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    _secret_absent(caplog, secret, json.dumps(out), db.read_bytes().decode("utf-8", "replace"))
    assert f"{query_name}=REDACTED" in caplog.text
    if status_code == 200:
        assert out["rows"][kind] == "ok"
        assert kind not in out["failed"]
    else:
        assert out["rows"][kind] == "error"
        assert out["reasons"][kind] == "http_status"
        assert out["ok"] is True


def test_transport_error_does_not_log_the_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)
    _arm(caplog)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"connect failed {request.url}")

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    _secret_absent(caplog, _FRED_SECRET, json.dumps(out), db.read_bytes().decode("utf-8", "replace"))
    assert out["rows"][ROW_KIND_FRED] == "error"
    assert out["reasons"][ROW_KIND_FRED] == "transport"
    assert "reason=transport" in caplog.text
    assert out["ok"] is True


def test_coingecko_header_key_stays_out_of_logs_and_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_COINGECKO_API_KEY", _CG_SECRET)
    _arm(caplog)
    updated = int(time.time())

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-cg-demo-api-key"] == _CG_SECRET
        assert _CG_SECRET not in str(request.url)
        return httpx.Response(
            200,
            json={
                "data": {
                    "updated_at": updated,
                    "total_market_cap": {"usd": 1.0},
                    "market_cap_percentage": {"btc": 50.0},
                }
            },
        )

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    assert out["rows"][ROW_KIND_COINGECKO] == "ok"
    with read_external_db(db) as conn:
        row = fetch_row(conn, ROW_KIND_COINGECKO)
    assert row is not None
    assert row["payload"]["btc_dominance_pct"] == 50.0
    assert row["as_of_ms"] == updated * 1000
    assert row["stale"] is False
    _secret_absent(caplog, _CG_SECRET, json.dumps(out), db.read_bytes().decode("utf-8", "replace"))


def test_provider_observation_time_is_not_fetch_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)
    old = "2020-01-01"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"observations": [{"date": old, "value": "1.5"}]})

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    expected = int(datetime(2020, 1, 1, tzinfo=UTC).timestamp() * 1000)
    with read_external_db(db) as conn:
        row = fetch_row(conn, ROW_KIND_FRED)
    assert row is not None
    assert row["as_of_ms"] == expected
    assert row["fetched_at_ms"] == out["fetched_at_ms"]
    assert row["fetched_at_ms"] != row["as_of_ms"]
    assert row["stale"] is True
    assert out["rows"][ROW_KIND_FRED] == "ok"


def test_fresh_observation_is_not_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)
    today = datetime.now(tz=UTC).date().isoformat()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"observations": [{"date": today, "value": "4.2"}]})

    run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    with read_external_db(db) as conn:
        row = fetch_row(conn, ROW_KIND_FRED)
    assert row is not None
    assert row["stale"] is False
    assert row["as_of_ms"] is not None


def test_missing_provider_timestamp_is_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_ALPHAVANTAGE_API_KEY", _ALPHA_SECRET)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Realtime Currency Exchange Rate": {
                    "1. From_Currency Code": "USD",
                    "3. To_Currency Code": "THB",
                    "5. Exchange Rate": "34.5",
                }
            },
        )

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    with read_external_db(db) as conn:
        row = fetch_row(conn, ROW_KIND_ALPHA)
    assert out["rows"][ROW_KIND_ALPHA] == "ok"
    assert row is not None
    assert row["as_of_ms"] is None
    assert row["stale"] is True
    assert row["fetched_at_ms"] == out["fetched_at_ms"]


def test_oversized_body_is_refused_before_the_stream_is_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_MAX_BODY_BYTES", "1024")
    _arm(caplog)
    stream = _CountingStream([b"x" * 50])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream, headers={"content-length": "5000"})

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    assert stream.reads == 0
    assert out["reasons"][ROW_KIND_FRED] == "body_too_large"
    assert out["rows"][ROW_KIND_FRED] == "error"
    _secret_absent(caplog, _FRED_SECRET, json.dumps(out))


def test_stream_over_the_cap_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_MAX_BODY_BYTES", "1024")
    stream = _CountingStream([b"x" * 1100])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    assert stream.reads == 1
    assert out["reasons"][ROW_KIND_FRED] == "body_too_large"


def test_slow_drip_stops_at_the_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)
    clock = _Clock()
    stream = _Drip(clock, steps=10, step_s=5.0)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    started = time.monotonic()
    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler), clock=clock)
    assert time.monotonic() - started < 1.0
    assert stream.reads < stream.steps
    assert out["reasons"][ROW_KIND_FRED] == "deadline"
    assert _FRED_SECRET.encode() not in db.read_bytes()


def test_invalid_settings_fall_back_without_the_rejected_text(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S", "nope")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_MAX_BODY_BYTES", "10000000")
    caplog.set_level(logging.WARNING, logger="jarvise.hermes_external.settings")
    loaded = load_external_settings()
    assert loaded.http_timeout_s == 12.0
    assert loaded.max_body_bytes == 262144
    assert "nope" not in caplog.text
    assert "10000000" not in caplog.text
    assert "reason=bad_float" in caplog.text
    assert "reason=out_of_range" in caplog.text
    caplog.clear()
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_MAX_BODY_BYTES", "1024")
    monkeypatch.delenv("JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S")
    assert load_external_settings().max_body_bytes == 1024


def test_night_window_reads_the_configured_clocks(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise.hermes_external.settings")
    plain = load_external_settings()
    assert plain.night_hold_enabled is False
    assert plain.night_start == "23:30"
    assert plain.night_end == "07:30"
    assert caplog.records == []

    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    monkeypatch.setenv("HERMES_NIGHT_START", "22:00")
    monkeypatch.setenv("HERMES_NIGHT_END", "06:00")
    custom = load_external_settings()
    assert custom.night_hold_enabled is True
    assert custom.night_start == "22:00"
    assert custom.night_end == "06:00"
    assert caplog.records == []

    monkeypatch.setenv("HERMES_NIGHT_START", "nope")
    caplog.clear()
    bad_clock = load_external_settings()
    assert bad_clock.night_start == "23:30"
    assert "nope" not in caplog.text
    assert "reason=bad_clock" in caplog.text

    monkeypatch.setenv("HERMES_NIGHT_START", "23:30")
    monkeypatch.setenv("HERMES_NIGHT_END", "09:00")
    caplog.clear()
    after_batch = load_external_settings()
    assert after_batch.night_start == "23:30"
    assert after_batch.night_end == "07:30"
    assert "09:00" not in caplog.text
    assert "reason=end_after_morning_batch" in caplog.text

    monkeypatch.setenv("HERMES_NIGHT_END", "07:30")
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "maybe")
    caplog.clear()
    bad_bool = load_external_settings()
    assert bad_bool.night_hold_enabled is False
    assert "maybe" not in caplog.text
    assert "reason=bad_bool" in caplog.text


def test_readonly_directory_still_returns_rows(tmp_path: Path) -> None:
    directory = tmp_path / "hermes-external"
    directory.mkdir()
    db = directory / "external_context.db"
    context = tmp_path / "context.db"
    now = int(time.time() * 1000)
    result = publish_external_snapshot(
        db,
        [_session_row(now), _macro_row(ROW_KIND_FRED, now, now - 60_000)],
        now_ms=now,
    )
    assert result["ok"] is True
    names = [item.name for item in directory.iterdir()]
    assert not any(name.endswith("-wal") or name.endswith("-shm") for name in names)
    mode = directory.stat().st_mode
    try:
        directory.chmod(0o555)
        tools = _tools(db, context)
        clock = tools.session_clock_info()
        macro = tools.external_macro_snapshot()
    finally:
        directory.chmod(mode)
    assert clock["ok"] is True
    assert clock["rows"][0]["payload"]["timezone"] == "Asia/Bangkok"
    assert macro["ok"] is True
    assert macro["rows"][0]["kind"] == ROW_KIND_FRED
    assert macro["stale"] is False


def test_sqlite_error_is_external_unreadable(tmp_path: Path) -> None:
    db = tmp_path / "external_context.db"
    db.write_bytes(b"this is not a database")
    tools = _tools(db, tmp_path / "missing-context.db")
    clock = tools.session_clock_info()
    macro = tools.external_macro_snapshot()
    assert clock["ok"] is False
    assert clock["error"] == "external_unreadable"
    assert macro["error"] == "external_unreadable"
    assert "row_missing" not in json.dumps(clock)
    assert "row_missing" not in json.dumps(macro)


def test_fresh_row_ignores_a_stale_context_snapshot(tmp_path: Path) -> None:
    db = tmp_path / "external_context.db"
    now = int(time.time() * 1000)
    published = publish_external_snapshot(
        db,
        [_session_row(now), _macro_row(ROW_KIND_COINGECKO, now, now - 60_000)],
        now_ms=now,
    )
    assert published["ok"] is True
    missing = _tools(db, tmp_path / "absent.db")
    assert missing.store.stale() is True
    fresh_missing = missing.external_macro_snapshot()
    assert fresh_missing["ok"] is True
    assert fresh_missing["stale"] is False
    assert fresh_missing["snapshot_ts"] == ms_iso(now)

    context = tmp_path / "context.db"
    old = now - 50 * 60 * 1000
    conn = sqlite3.connect(context)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("CREATE TABLE context_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO context_meta (key, value) VALUES ('snapshot_ts_ms', ?)", (str(old),))
    conn.commit()
    conn.close()
    stale_store = _tools(db, context)
    assert stale_store.store.stale() is True
    fresh = stale_store.external_macro_snapshot()
    assert fresh["stale"] is False
    assert fresh["snapshot_ts"] == ms_iso(now)
    assert fresh["snapshot_ts"] != ms_iso(old)
    clock = stale_store.session_clock_info()
    assert clock["stale"] is False
    assert clock["snapshot_ts"] == ms_iso(now)


def test_macro_threshold_is_the_provider_clock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = tmp_path / "external_context.db"
    now = int(time.time() * 1000)
    as_of = now - 2 * 60 * 60 * 1000
    assert publish_external_snapshot(
        db,
        [_macro_row(ROW_KIND_FRED, now, as_of)],
        now_ms=now,
    )["ok"]
    tools = _tools(db, tmp_path / "absent.db")
    assert tools.external_macro_snapshot()["rows"][0]["stale"] is False
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_MACRO_STALE_AFTER_MS", "3600000")
    assert _tools(db, tmp_path / "absent.db").external_macro_snapshot()["rows"][0]["stale"] is True
    caplog.set_level(logging.WARNING, logger="jarvise.hermes_external.settings")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_MACRO_STALE_AFTER_MS", "nope")
    again = _tools(db, tmp_path / "absent.db").external_macro_snapshot()
    assert again["rows"][0]["stale"] is False
    assert "nope" not in caplog.text
    assert "reason=bad_int" in caplog.text


def test_session_clock_follows_the_read_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    stored = int(datetime(2026, 12, 14, 2, 0, tzinfo=UTC).timestamp() * 1000)
    assert publish_external_snapshot(db, [_session_row(stored)], now_ms=stored)["ok"]
    read_at = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
    read_ms = int(read_at.timestamp() * 1000)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            if tz is None:
                return read_at
            return read_at.astimezone(tz)  # type: ignore[arg-type]

    monkeypatch.setattr("jarvise.hermes_external.session_clock.datetime", _Frozen)
    monkeypatch.setattr("jarvise_context_mcp.queries.now_ms", lambda: read_ms)
    tools = _tools(db, tmp_path / "absent.db")
    assert tools.store.stale() is True
    clock = tools.session_clock_info()
    payload = clock["rows"][0]["payload"]
    assert payload["local_time"] == "08:00"
    assert payload["local_date"] == "2026-12-15"
    assert payload["weekday"] == "Tue"
    assert clock["as_of"] == ms_iso(read_ms)
    assert clock["stale"] is False
    assert clock["rows"][0]["as_of"] == ms_iso(read_ms)


def test_failed_provider_keeps_the_prior_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_COINGECKO_API_KEY", _CG_SECRET)

    def first(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": {"updated_at": int(time.time()), "market_cap_percentage": {"btc": 42.0}}},
        )

    first_out = run_hermes_external_fetch_body(transport=httpx.MockTransport(first))
    assert first_out["rows"][ROW_KIND_COINGECKO] == "ok"
    monkeypatch.delenv("JARVISE_COINGECKO_API_KEY")
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)

    def second(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    second_out = run_hermes_external_fetch_body(transport=httpx.MockTransport(second))
    assert second_out["ok"] is True
    assert second_out["rows"][ROW_KIND_FRED] == "error"
    assert second_out["rows"][ROW_KIND_COINGECKO] == "skipped"
    with read_external_db(db) as conn:
        row = fetch_row(conn, ROW_KIND_COINGECKO)
    assert row is not None
    assert row["payload"]["btc_dominance_pct"] == 42.0


def test_held_lock_returns_snapshot_busy(tmp_path: Path) -> None:
    db = tmp_path / "external_context.db"
    now = 50
    assert publish_external_snapshot(db, [_session_row(now)], now_ms=now)["ok"]
    published = db.read_bytes()
    lock = tmp_path / "external_context.db.lock"
    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        second = publish_external_snapshot(db, [_session_row(now + 1)], now_ms=now + 1)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert second == {"ok": False, "error": "snapshot_busy"}
    assert db.read_bytes() == published


def test_compose_forwards_external_settings() -> None:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    jobs = _service_env(text, "jobs")
    mcp = _service_env(text, "jarvise-context-mcp")
    for key, token in jobs_compose_defaults():
        assert jobs[key] == f"${{{key}:-{token}}}"
    for key, token in context_mcp_compose_defaults():
        assert mcp[key] == f"${{{key}:-{token}}}"
    assert jobs["JARVISE_FIRECRAWL_API_KEY"] == "${JARVISE_FIRECRAWL_API_KEY:-}"
