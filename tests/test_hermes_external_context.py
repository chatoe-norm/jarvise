"""Hermes external context: redacted fetches, non-WAL publish, MCP read."""

from __future__ import annotations

import ast
import errno
import fcntl
import gzip
import io
import json
import logging
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpcore
import httpx
import pytest
from httpx._types import SyncByteStream
from starlette.testclient import TestClient
from tests.test_compose_env import _service_env
from tests.test_hermes_compose import _service_block

from jarvise.hermes_external import fetch as fetch_mod
from jarvise.hermes_external.constants import (
    ROW_KIND_ALPHA,
    ROW_KIND_COINGECKO,
    ROW_KIND_FRED,
    ROW_KIND_SESSION,
    SCHEMA_KIND,
    SETTINGS_VERSION,
)
from jarvise.hermes_external.db import ExternalRow, fetch_row, published_at_ms, read_external_db
from jarvise.hermes_external.fetch import _get_json, run_hermes_external_fetch_body
from jarvise.hermes_external.publish import _PRIVATE_DB_NAME, publish_external_snapshot
from jarvise.hermes_external.redact import install_query_redaction, redact_text
from jarvise.hermes_external.settings import (
    context_mcp_compose_defaults,
    jobs_compose_defaults,
    load_external_settings,
)
from jarvise.jobs import JobHandler
from jarvise_context_mcp.constants import DEFAULT_EXTERNAL_DB
from jarvise_context_mcp.queries import ContextTools
from jarvise_context_mcp.server import build_app, build_mcp, build_tools
from jarvise_context_mcp.snapshot_store import SnapshotStore, ms_iso

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "jarvise" / "hermes_external"
_FRED_SECRET = "synthetic-fred-key-9f3a7c"
_ALPHA_SECRET = "synthetic-alpha-key-b81e2d"
_CG_SECRET = "synthetic-cg-key-44c0aa"
_EXTERNAL_ENV = (
    "JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S",
    "JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S",
    "JARVISE_HERMES_EXTERNAL_DEADLINE_EPSILON_S",
    "JARVISE_HERMES_EXTERNAL_WATCHDOG_POLL_S",
    "JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS",
    "JARVISE_HERMES_EXTERNAL_MAX_BODY_BYTES",
    "JARVISE_HERMES_EXTERNAL_MACRO_STALE_AFTER_MS",
    "JARVISE_HERMES_EXTERNAL_FUTURE_SKEW_MS",
    "JARVISE_HERMES_EXTERNAL_MIN_OBSERVATION_YEAR",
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


def test_redact_text_consumes_quoted_query_values() -> None:
    secret = "SYNTHETIC"
    samples = (
        f"https://example.invalid/?api_key={secret}",
        f"https://example.invalid/?api_key='{secret}'",
        f'https://example.invalid/?api_key="{secret}"',
        f"https://example.invalid/?api_key=%27{secret}%27",
        f"https://example.invalid/?api_key=%22{secret}%22",
        f"https://example.invalid/?API_KEY='{secret}'&file_type=json",
    )
    for sample in samples:
        cleaned = redact_text(sample)
        assert secret not in cleaned
        assert "REDACTED" in cleaned
        assert f"{secret}" not in cleaned


def test_chained_exceptions_and_repr_args_are_redacted(caplog: pytest.LogCaptureFixture) -> None:
    """Cause, context, exception groups, and %r query values stay out of logs."""
    install_query_redaction()
    _arm(caplog)
    secret = "SYNTHETIC"
    log = logging.getLogger("jarvise.hermes_external.redact_probe")
    caused = ValueError("https://example.invalid/?api_key=SYNTHETIC")
    implicit = ValueError("https://example.invalid/?api_key=SYNTHETIC")
    grouped = ValueError("https://example.invalid/?api_key=SYNTHETIC")

    def _log_current() -> str:
        with _RootCapture() as captured:
            log.error("request failed", exc_info=True)
        return captured.getvalue()

    try:
        try:
            raise caused
        except ValueError as exc:
            raise RuntimeError("outer") from exc
    except RuntimeError:
        caused_text = _log_current()
    try:
        try:
            raise implicit
        except ValueError:
            raise RuntimeError("outer")  # noqa: B904 — implicit context is the case under test
    except RuntimeError:
        implicit_text = _log_current()
    try:
        raise ExceptionGroup("group", [grouped])
    except ExceptionGroup:
        grouped_text = _log_current()
    with _RootCapture() as captured:
        log.info("https://example.invalid/?api_key=%r", secret)
    repr_text = captured.getvalue()

    for blob in (caplog.text, caused_text, implicit_text, grouped_text, repr_text):
        assert secret not in blob
    assert caused.args == ("https://example.invalid/?api_key=SYNTHETIC",)
    assert implicit.args == ("https://example.invalid/?api_key=SYNTHETIC",)
    assert grouped.args == ("https://example.invalid/?api_key=SYNTHETIC",)
    assert "api_key=REDACTED" in repr_text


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
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS", "0")
    assert load_external_settings().dns_max_workers == 4
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS", "33")
    assert load_external_settings().dns_max_workers == 4
    assert "33" not in caplog.text
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS", "8")
    assert load_external_settings().dns_max_workers == 8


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


class _RootCapture:
    def __init__(self) -> None:
        self.buffer = io.StringIO()
        self.handler = logging.StreamHandler(self.buffer)
        self.handler.setLevel(logging.DEBUG)
        self.root = logging.getLogger()
        self.previous = self.root.level

    def __enter__(self) -> io.StringIO:
        self.root.setLevel(logging.DEBUG)
        self.root.addHandler(self.handler)
        return self.buffer

    def __exit__(self, *exc: object) -> None:
        self.root.removeHandler(self.handler)
        self.root.setLevel(self.previous)


def _read_request(conn: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 65536:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _serve_once(payload: bytes, *, drip_s: float = 0.0) -> tuple[str, threading.Thread, socket.socket]:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(5)
    port = server.getsockname()[1]

    def run() -> None:
        try:
            conn, _addr = server.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(2)
            try:
                _read_request(conn)
                if drip_s <= 0:
                    conn.sendall(payload)
                    return
                for index in range(len(payload)):
                    conn.sendall(payload[index : index + 1])
                    time.sleep(drip_s)
            except OSError:
                return

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}/observations", thread, server


def _arm_children(caplog: pytest.LogCaptureFixture) -> None:
    _arm(caplog)
    for name in ("httpcore.http11", "httpcore.connection", "httpx._client", "httpcore.http11.future"):
        caplog.set_level(logging.DEBUG, logger=name)


def test_httpcore_redirect_location_is_redacted(caplog: pytest.LogCaptureFixture) -> None:
    install_query_redaction()
    install_query_redaction()
    secret = "synthetic-redirect-key-c0ffee"
    _arm_children(caplog)
    payload = (
        b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: "
        + f"http://127.0.0.1/next?api_key={secret}".encode()
        + b"\r\n\r\n"
    )
    url, thread, server = _serve_once(payload)
    try:
        with _RootCapture() as captured:
            result = _get_json(url, host="fred", params={"api_key": secret, "file_type": "json"})
        text = captured.getvalue()
    finally:
        server.close()
        thread.join(timeout=2)
    assert result.reason == "http_status"
    assert secret not in caplog.text
    assert secret not in text
    assert "api_key=REDACTED" in caplog.text
    assert "api_key=REDACTED" in text
    for record in caplog.records:
        assert secret not in record.getMessage()
        blob = f"{record.msg} {record.args} {record.exc_text}"
        assert secret not in blob


def test_httpcore_error_header_is_redacted(caplog: pytest.LogCaptureFixture) -> None:
    install_query_redaction()
    secret = "synthetic-header-key-d1ee"
    _arm_children(caplog)
    payload = (
        b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\nX-Trace: "
        + f"http://127.0.0.1/err?apikey={secret}".encode()
        + b"\r\n\r\n"
    )
    url, thread, server = _serve_once(payload)
    try:
        with _RootCapture() as captured:
            result = _get_json(url, host="alphavantage", params={"apikey": secret})
        text = captured.getvalue()
    finally:
        server.close()
        thread.join(timeout=2)
    assert result.reason == "http_status"
    assert secret not in caplog.text
    assert secret not in text
    assert "apikey=REDACTED" in caplog.text
    assert "apikey=REDACTED" in text


def test_mixed_message_and_args_are_redacted(caplog: pytest.LogCaptureFixture) -> None:
    install_query_redaction()
    secret = "synthetic-mixed-key-51aa"
    _arm_children(caplog)

    class _Carrier:
        def __str__(self) -> str:
            return f"http://127.0.0.1/v?apikey={secret}"

    with _RootCapture() as captured:
        logging.getLogger("httpcore.http11").error(
            "failed http://127.0.0.1/v?api_key=%s note=%s",
            secret,
            "tail",
        )
        logging.getLogger("httpx._client").error(
            "failed http://127.0.0.1/v?apikey=%s note=%%s",
            secret,
        )
        logging.getLogger("httpcore.connection").error(
            f"failed http://127.0.0.1/v?api_key={secret} note=%s",
            "tail",
        )
        logging.getLogger("httpcore.http11").error("got %s", _Carrier())
        logging.getLogger("httpcore.http11.future").error(
            "later http://127.0.0.1/z?api_key=%s",
            secret,
        )
        try:
            raise RuntimeError(f"boom http://127.0.0.1/e?api_key={secret}")
        except RuntimeError:
            logging.getLogger("httpcore.http11").error("wrapped %s", "ok", exc_info=True)
    text = captured.getvalue()
    assert secret not in caplog.text
    assert secret not in text
    assert "api_key=REDACTED" in text
    assert "apikey=REDACTED" in text


def test_foreign_sqlite_is_not_replaced(tmp_path: Path) -> None:
    foreign = tmp_path / "external_context.db"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, note TEXT)")
    conn.execute("INSERT INTO trades (note) VALUES ('keep')")
    conn.commit()
    conn.close()
    wal = Path(f"{foreign}-wal")
    shm = Path(f"{foreign}-shm")
    wal.write_bytes(b"wal-sentinel")
    shm.write_bytes(b"shm-sentinel")
    before = foreign.read_bytes()
    result = publish_external_snapshot(foreign, [_session_row(1)], now_ms=1)
    assert result == {"ok": False, "error": "identity_mismatch"}
    assert foreign.read_bytes() == before
    assert wal.read_bytes() == b"wal-sentinel"
    assert shm.read_bytes() == b"shm-sentinel"
    check = sqlite3.connect(foreign)
    try:
        note = check.execute("SELECT note FROM trades").fetchone()
    finally:
        check.close()
    assert note is not None
    assert note[0] == "keep"


def test_non_sqlite_file_is_not_replaced(tmp_path: Path) -> None:
    raw = tmp_path / "external_context.db"
    raw.write_bytes(b"this is not a database")
    journal = Path(f"{raw}-journal")
    journal.write_bytes(b"journal-sentinel")
    result = publish_external_snapshot(raw, [_session_row(1)], now_ms=1)
    assert result == {"ok": False, "error": "identity_mismatch"}
    assert raw.read_bytes() == b"this is not a database"
    assert journal.read_bytes() == b"journal-sentinel"


def test_ledger_paths_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    named = tmp_path / "jarvise.db"
    named.write_bytes(b"ledger-bytes")
    named_wal = Path(f"{named}-wal")
    named_wal.write_bytes(b"ledger-wal")
    named_result = publish_external_snapshot(named, [_session_row(1)], now_ms=1)
    assert named_result == {"ok": False, "error": "ledger_refused"}
    assert named.read_bytes() == b"ledger-bytes"
    assert named_wal.read_bytes() == b"ledger-wal"

    custom = tmp_path / "custom-ledger.sqlite"
    custom.write_bytes(b"custom-ledger")
    monkeypatch.setenv("JARVISE_DB", str(custom))
    custom_result = publish_external_snapshot(custom, [_session_row(1)], now_ms=1)
    assert custom_result == {"ok": False, "error": "ledger_refused"}
    assert custom.read_bytes() == b"custom-ledger"

    helper = tmp_path / "helper-ledger.sqlite"
    helper.write_bytes(b"helper-bytes")
    monkeypatch.delenv("JARVISE_DB", raising=False)
    monkeypatch.setattr("jarvise.charts.analytics_db_path", lambda: helper)
    helper_result = publish_external_snapshot(helper, [_session_row(1)], now_ms=1)
    assert helper_result == {"ok": False, "error": "ledger_refused"}
    assert helper.read_bytes() == b"helper-bytes"

    container = Path("/app/data/analytics/jarvise.db")
    existed = container.exists()
    before = container.read_bytes() if existed else None
    container_result = publish_external_snapshot(container, [_session_row(1)], now_ms=1)
    assert container_result == {"ok": False, "error": "ledger_refused"}
    assert container.exists() is existed
    if before is not None:
        assert container.read_bytes() == before


def test_matching_identity_is_replaced(tmp_path: Path) -> None:
    db = tmp_path / "external_context.db"
    now = 1_700_000_000_000
    first = publish_external_snapshot(db, [_macro_row(ROW_KIND_FRED, now, now)], now_ms=now)
    assert first["ok"] is True
    second = publish_external_snapshot(
        db,
        [_macro_row(ROW_KIND_FRED, now + 5, now + 5)],
        now_ms=now + 5,
    )
    assert second["ok"] is True
    with read_external_db(db) as conn:
        row = fetch_row(conn, ROW_KIND_FRED)
    assert row is not None
    assert row["fetched_at_ms"] == now + 5
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE schema_meta SET value = 'v0' WHERE key = 'version'")
        conn.commit()
    finally:
        conn.close()
    before = db.read_bytes()
    refused = publish_external_snapshot(db, [_session_row(now + 9)], now_ms=now + 9)
    assert refused == {"ok": False, "error": "identity_mismatch"}
    assert db.read_bytes() == before


def test_header_drip_stops_at_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S", "1")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S", "30")
    payload = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
    url, thread, server = _serve_once(payload, drip_s=0.2)
    started = time.monotonic()
    try:
        result = _get_json(url, host="fred")
    finally:
        server.close()
        thread.join(timeout=2)
    elapsed = time.monotonic() - started
    assert result.status == "error"
    assert result.reason == "deadline"
    assert elapsed < 4.0


def _slice_sleep(seconds: float, stopped: Callable[[], bool]) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if stopped():
            raise OSError(errno.ECONNABORTED, "closed")
        time.sleep(0.02)


class _SetupBackend(httpcore.NetworkBackend):
    """In-memory connect delay, TLS delay, then a one-byte header drip."""

    def __init__(self, *, connect_s: float, tls_s: float, drip_s: float, payload: bytes) -> None:
        self.connect_s = connect_s
        self.tls_s = tls_s
        self.drip_s = drip_s
        self.payload = payload
        self.drip_reads = 0

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.NetworkStream:
        _slice_sleep(self.connect_s, lambda: False)
        return _SetupStream(self)


class _SetupStream(httpcore.NetworkStream):
    def __init__(self, backend: _SetupBackend) -> None:
        self.backend = backend
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        raise OSError(errno.EAGAIN, "tls pending")

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return

    def close(self) -> None:
        self.closed = True

    def start_tls(
        self,
        ssl_context: object,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        _slice_sleep(self.backend.tls_s, lambda: self.closed)
        if self.closed:
            raise OSError(errno.ECONNABORTED, "closed")
        return _ByteDrip(self.backend)


class _ByteDrip(httpcore.NetworkStream):
    def __init__(self, backend: _SetupBackend) -> None:
        self.backend = backend
        self.pos = 0
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self.closed:
            raise OSError(errno.ECONNABORTED, "closed")
        if self.pos >= len(self.backend.payload):
            return b""
        time.sleep(self.backend.drip_s)
        if self.closed:
            raise OSError(errno.ECONNABORTED, "closed")
        self.backend.drip_reads += 1
        byte = self.backend.payload[self.pos : self.pos + 1]
        self.pos += 1
        return byte

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return

    def close(self) -> None:
        self.closed = True


def _slow_setup_transport(backend: _SetupBackend) -> httpx.HTTPTransport:
    transport = httpx.HTTPTransport(trust_env=False)
    transport._pool._network_backend = backend
    return transport


def test_connect_tls_and_header_drip_stop_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connect 0.6s, TLS 0.6s, then a slow header drip still dies inside 1.5s."""
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S", "1")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S", "30")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DEADLINE_EPSILON_S", "0.05")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_WATCHDOG_POLL_S", "0.05")
    payload = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}" + (b" " * 80)
    backend = _SetupBackend(connect_s=0.6, tls_s=0.6, drip_s=0.04, payload=payload)
    started = time.monotonic()
    result = _get_json(
        "https://127.0.0.1/observations",
        host="fred",
        transport=_slow_setup_transport(backend),
    )
    elapsed = time.monotonic() - started
    assert result.status == "error"
    assert result.reason == "deadline"
    assert elapsed < 1.5
    assert backend.drip_reads < 10


def test_slow_dns_stops_at_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S", "1")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S", "30")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DEADLINE_EPSILON_S", "0.05")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_WATCHDOG_POLL_S", "0.05")

    def slow_dns(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        time.sleep(3.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 9))]

    monkeypatch.setattr(socket, "getaddrinfo", slow_dns)
    started = time.monotonic()
    result = _get_json("http://slow.test/observations", host="fred")
    elapsed = time.monotonic() - started
    assert result.status == "error"
    assert result.reason == "deadline"
    assert elapsed < 1.5


def test_gzip_expansion_is_rejected_without_allocating_past_the_cap() -> None:
    expanded = b"\x00" * (4 * 1024 * 1024)
    compressed = gzip.compress(expanded)
    assert 1024 < len(compressed) < 8192
    del expanded

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        # stream= keeps the gzip bytes raw. content= would decode them in the constructor.
        return httpx.Response(
            200,
            stream=httpx.ByteStream(compressed),
            headers={
                "Content-Encoding": "gzip",
                "Content-Type": "application/json",
                "Content-Length": str(len(compressed)),
            },
        )

    tracemalloc.start()
    result = _get_json(
        "https://example.test/fred",
        host="fred",
        transport=httpx.MockTransport(handler),
    )
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert result.status == "error"
    assert result.reason == "encoded_body"
    assert peak < 256 * 1024


def test_invalid_bytes_do_not_stop_later_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)
    monkeypatch.setenv("JARVISE_ALPHAVANTAGE_API_KEY", _ALPHA_SECRET)
    today = datetime.now(tz=UTC).date().isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        if "stlouisfed" in request.url.host:
            return httpx.Response(200, content=b"\xff")
        return httpx.Response(
            200,
            json={
                "Realtime Currency Exchange Rate": {
                    "1. From_Currency Code": "USD",
                    "3. To_Currency Code": "THB",
                    "5. Exchange Rate": "34.5",
                    "6. Last Refreshed": f"{today} 00:00:00",
                }
            },
        )

    out = run_hermes_external_fetch_body(transport=httpx.MockTransport(handler))
    assert out["ok"] is True
    assert out["rows"][ROW_KIND_FRED] == "error"
    assert out["reasons"][ROW_KIND_FRED] == "bad_body"
    assert ROW_KIND_FRED in out["failed"]
    assert out["rows"][ROW_KIND_ALPHA] == "ok"
    with read_external_db(db) as conn:
        alpha = fetch_row(conn, ROW_KIND_ALPHA)
        session = fetch_row(conn, ROW_KIND_SESSION)
    assert alpha is not None
    assert alpha["payload"]["rate"] == "34.5"
    assert session is not None


def test_future_and_oversized_timestamps_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.setenv("JARVISE_FRED_API_KEY", _FRED_SECRET)

    def far(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"observations": [{"date": "2099-01-01", "value": "1.1"}]})

    far_out = run_hermes_external_fetch_body(transport=httpx.MockTransport(far))
    with read_external_db(db) as conn:
        far_row = fetch_row(conn, ROW_KIND_FRED)
    assert far_out["rows"][ROW_KIND_FRED] == "ok"
    assert far_row is not None
    assert far_row["as_of_ms"] is None
    assert far_row["stale"] is True

    def huge(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"observations": [{"date": 10**1000, "value": "1.2"}]})

    huge_out = run_hermes_external_fetch_body(transport=httpx.MockTransport(huge))
    with read_external_db(db) as conn:
        huge_row = fetch_row(conn, ROW_KIND_FRED)
    assert huge_out["rows"][ROW_KIND_FRED] == "ok"
    assert huge_row is not None
    assert huge_row["as_of_ms"] is None
    assert huge_row["stale"] is True

    soon = (datetime.now(tz=UTC) + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def near(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"observations": [{"date": soon, "value": "1.3"}]})

    near_out = run_hermes_external_fetch_body(transport=httpx.MockTransport(near))
    with read_external_db(db) as conn:
        near_row = fetch_row(conn, ROW_KIND_FRED)
    assert near_out["rows"][ROW_KIND_FRED] == "ok"
    assert near_row is not None
    assert near_row["as_of_ms"] is not None
    assert near_row["stale"] is False

    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_FUTURE_SKEW_MS", "1000")
    later = (datetime.now(tz=UTC) + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def beyond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"observations": [{"date": later, "value": "1.4"}]})

    beyond_out = run_hermes_external_fetch_body(transport=httpx.MockTransport(beyond))
    with read_external_db(db) as conn:
        beyond_row = fetch_row(conn, ROW_KIND_FRED)
    assert beyond_out["rows"][ROW_KIND_FRED] == "ok"
    assert beyond_row is not None
    assert beyond_row["as_of_ms"] is None
    assert beyond_row["stale"] is True


def test_stored_future_observation_is_stale_at_read(tmp_path: Path) -> None:
    db = tmp_path / "external_context.db"
    now = int(time.time() * 1000)
    future = int(datetime(2099, 1, 1, tzinfo=UTC).timestamp() * 1000)
    published = publish_external_snapshot(
        db,
        [_macro_row(ROW_KIND_FRED, now, future)],
        now_ms=now,
    )
    assert published["ok"] is True
    snap = _tools(db, tmp_path / "absent.db").external_macro_snapshot()
    assert snap["ok"] is True
    assert snap["rows"][0]["stale"] is True
    assert snap["stale"] is True
    assert snap["rows"][0]["as_of"] == ms_iso(future)


def _assert_no_temps(directory: Path) -> None:
    assert list(directory.glob("external_context.db.*.tmp")) == []
    assert list(directory.glob(".tmp-publish-*")) == []


def test_fsync_enospc_keeps_the_previous_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = tmp_path / "external_context.db"
    now = 1_700_000_000_000
    assert publish_external_snapshot(db, [_session_row(now)], now_ms=now)["ok"] is True
    before = db.read_bytes()

    def enospc(_path: Path) -> None:
        raise OSError(errno.ENOSPC, "SYNTHETIC-IO")

    monkeypatch.setattr("jarvise.hermes_external.publish._fsync_file", enospc)
    caplog.set_level(logging.WARNING, logger="jarvise.hermes_external.publish")
    result = publish_external_snapshot(db, [_session_row(now + 1)], now_ms=now + 1)
    assert result == {"ok": False, "error": "io_error_before_replace"}
    assert "SYNTHETIC-IO" not in json.dumps(result)
    assert "SYNTHETIC-IO" not in caplog.text
    assert db.read_bytes() == before
    _assert_no_temps(tmp_path)


def test_mkdir_failure_keeps_the_previous_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "external_context.db"
    now = 1_700_000_000_000
    assert publish_external_snapshot(db, [_session_row(now)], now_ms=now)["ok"] is True
    before = db.read_bytes()

    def fail_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        raise OSError(errno.EIO, "SYNTHETIC-IO")

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    result = publish_external_snapshot(db, [_session_row(now + 1)], now_ms=now + 1)
    assert result == {"ok": False, "error": "io_error_before_replace"}
    assert "SYNTHETIC-IO" not in json.dumps(result)
    assert db.read_bytes() == before
    _assert_no_temps(tmp_path)


def test_replace_failure_keeps_the_previous_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "external_context.db"
    now = 1_700_000_000_000
    assert publish_external_snapshot(db, [_session_row(now)], now_ms=now)["ok"] is True
    before = db.read_bytes()

    def fail_replace(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "SYNTHETIC-IO")

    monkeypatch.setattr("jarvise.hermes_external.publish.os.replace", fail_replace)
    result = publish_external_snapshot(db, [_session_row(now + 1)], now_ms=now + 1)
    assert result == {"ok": False, "error": "io_error_before_replace"}
    assert "SYNTHETIC-IO" not in json.dumps(result)
    assert db.read_bytes() == before
    _assert_no_temps(tmp_path)


def test_dir_fsync_failure_reports_after_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "external_context.db"
    now = 1_700_000_000_000
    assert publish_external_snapshot(db, [_session_row(now)], now_ms=now)["ok"] is True

    def fail_dir(_path: Path) -> None:
        raise OSError(errno.ENOSPC, "SYNTHETIC-IO")

    monkeypatch.setattr("jarvise.hermes_external.publish._fsync_dir", fail_dir)
    result = publish_external_snapshot(db, [_session_row(now + 1)], now_ms=now + 1)
    assert result == {"ok": False, "error": "io_error_after_replace"}
    assert "SYNTHETIC-IO" not in json.dumps(result)
    _assert_no_temps(tmp_path)
    with read_external_db(db) as conn:
        assert published_at_ms(conn) == now + 1


def test_jobs_handler_returns_io_failure_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "external_context.db"
    _point(db, monkeypatch)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("JARVISE_JOBS_TOKEN", raising=False)

    def enospc(_path: Path) -> None:
        raise OSError(errno.ENOSPC, "SYNTHETIC-IO")

    monkeypatch.setattr("jarvise.hermes_external.publish._fsync_file", enospc)

    class _Handler(JobHandler):
        def __init__(self) -> None:
            self.command = "POST"
            self.path = "/jobs/hermes-external-fetch"
            self.headers: dict[str, str] = {}
            self.wfile = io.BytesIO()
            self._status: int | None = None

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code

        def send_header(self, keyword: str, value: str) -> None:
            return

        def end_headers(self) -> None:
            return

    handler = _Handler()
    handler._dispatch()
    raw = handler.wfile.getvalue()
    body = json.loads(raw)
    assert handler._status == 500
    assert body["ok"] is False
    assert body["error"] == "io_error_before_replace"
    assert b"SYNTHETIC-IO" not in raw
    _assert_no_temps(tmp_path)


def _sentinel_db(path: Path) -> bytes:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO sentinel (id) VALUES (1)")
    conn.commit()
    conn.close()
    return path.read_bytes()


def _table_names(path: Path) -> set[str]:
    conn = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    finally:
        conn.close()
    return {str(row[0]) for row in rows}


def test_symlink_publish_does_not_write_the_sentinel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A symlink at the destination directory or the private db path is not followed."""
    sentinel = tmp_path / "sentinel.db"
    before = _sentinel_db(sentinel)
    assert "schema_meta" not in _table_names(sentinel)
    assert "external_rows" not in _table_names(sentinel)

    real = tmp_path / "real"
    real.mkdir()
    target = real / "external_context.db"
    target.write_bytes(before)
    linked = tmp_path / "linked-dir"
    linked.symlink_to(real, target_is_directory=True)
    refused = publish_external_snapshot(linked / "external_context.db", [_session_row(1)], now_ms=1)
    assert refused == {"ok": False, "error": "lock_refused"}
    assert target.read_bytes() == before
    assert sentinel.read_bytes() == before

    parent = tmp_path / "publish"
    parent.mkdir()
    planted = parent / ".tmp-publish-fixed"
    planted.mkdir(mode=0o700)
    (planted / _PRIVATE_DB_NAME).symlink_to(sentinel)

    def fake_mkdtemp(*_args: object, **_kwargs: object) -> str:
        return str(planted)

    monkeypatch.setattr("jarvise.hermes_external.publish.tempfile.mkdtemp", fake_mkdtemp)
    connects: list[str] = []
    real_connect = sqlite3.connect

    def guarded(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        text = os.fspath(database)  # type: ignore[arg-type]
        connects.append(text)
        assert not os.path.islink(text)
        assert Path(text).resolve() != sentinel.resolve()
        return real_connect(database, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("jarvise.hermes_external.publish.sqlite3.connect", guarded)
    result = publish_external_snapshot(parent / "external_context.db", [_session_row(2)], now_ms=2)
    assert result["ok"] is False
    assert connects == []
    assert sentinel.read_bytes() == before
    assert "schema_meta" not in _table_names(sentinel)
    assert "external_rows" not in _table_names(sentinel)


def test_private_publish_dir_is_0700_and_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def spy(*args: object, **kwargs: object) -> str:
        path = Path(real_mkdtemp(*args, **kwargs))  # type: ignore[arg-type]
        seen.append(path)
        return str(path)

    monkeypatch.setattr("jarvise.hermes_external.publish.tempfile.mkdtemp", spy)
    real_connect = sqlite3.connect
    private_opens: list[str] = []

    def spy_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        text = os.fspath(database)  # type: ignore[arg-type]
        if ".tmp-publish-" in text and not text.startswith("file:"):
            private_opens.append(text)
            parent = Path(text).parent
            assert parent.name.startswith(".tmp-publish-")
            assert stat.S_IMODE(parent.stat().st_mode) & 0o777 == 0o700
            assert not parent.is_symlink()
        return real_connect(database, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("jarvise.hermes_external.publish.sqlite3.connect", spy_connect)
    db = tmp_path / "external_context.db"
    assert publish_external_snapshot(db, [_session_row(1)], now_ms=1)["ok"] is True
    assert private_opens
    assert seen
    assert all(not path.exists() for path in seen)

    def boom(_path: Path) -> None:
        raise OSError(errno.ENOSPC, "SYNTHETIC-IO")

    monkeypatch.setattr("jarvise.hermes_external.publish._fsync_file", boom)
    seen.clear()
    failed = publish_external_snapshot(db, [_session_row(2)], now_ms=2)
    assert failed == {"ok": False, "error": "io_error_before_replace"}
    assert seen
    assert all(not path.exists() for path in seen)
    with read_external_db(db) as conn:
        assert published_at_ms(conn) == 1


def test_context_mcp_starts_when_external_db_is_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JARVISE_HERMES_EXTERNAL_DB", raising=False)
    monkeypatch.setenv("JARVISE_CONTEXT_DB", str(tmp_path / "missing-context.db"))
    monkeypatch.setenv("JARVISE_CONTEXT_DIGEST_DIR", str(tmp_path / "digests"))
    monkeypatch.setenv("JARVISE_CONTEXT_MCP_TOKEN", "synthetic-token")
    assert DEFAULT_EXTERNAL_DB == "/app/data/hermes-external-context/external_context.db"
    assert build_tools().external_db == Path(DEFAULT_EXTERNAL_DB)
    missing = tmp_path / "external_context.db"
    assert not missing.exists()
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DB", str(missing))
    tools = build_tools()
    assert tools.external_db == missing
    assert not tools.external_db.is_file()
    app = build_app(build_mcp(tools))
    with TestClient(app) as client:
        health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["ok"] is True
    clock = tools.session_clock_info()
    macro = tools.external_macro_snapshot()
    assert clock["ok"] is False
    assert clock["error"] == "external_missing"
    assert clock["rows"] == []
    assert macro["ok"] is False
    assert macro["error"] == "external_missing"
    assert macro["rows"] == []
    rendered = json.dumps({"clock": clock, "macro": macro})
    assert "Traceback" not in rendered
    assert "external_missing" in rendered


def test_external_context_mounts_are_split_from_the_proxy() -> None:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    jobs = _service_block(text, "jobs")
    mcp = _service_block(text, "jarvise-context-mcp")
    proxy = _service_block(text, "hermes-firecrawl-proxy")
    db_line = (
        "JARVISE_HERMES_EXTERNAL_DB=${JARVISE_HERMES_EXTERNAL_DB:-"
        "/app/data/hermes-external-context/external_context.db}"
    )
    assert "./data:/app/data" in jobs
    assert db_line in jobs
    assert db_line in mcp
    assert "./data/hermes-external-context:/app/data/hermes-external-context:ro" in mcp
    assert "./data/hermes-external:/app/data/hermes-external" not in mcp
    assert "hermes-external-context" not in proxy
    assert "./data/hermes-external:/app/data/hermes-external" in proxy
    assert "JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS=${JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS:-4}" in jobs
    assert "JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS" not in mcp
    assert "JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS" not in proxy


_OK_HTTP = (
    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{}"
)
_PUBLIC_V4 = "8.8.8.8"
_PUBLIC_V6 = "2001:4860:4860::8888"


class _HttpBytes(httpcore.NetworkStream):
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.pos = 0

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self.pos >= len(self.payload):
            return b""
        chunk = self.payload[self.pos : self.pos + max_bytes]
        self.pos += len(chunk)
        return chunk

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return

    def close(self) -> None:
        return

    def start_tls(
        self,
        ssl_context: object,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        raise OSError(errno.ENOTSUP, "tls")

    def get_extra_info(self, info: str) -> object:
        return None


class _AddressBackend(httpcore.NetworkBackend):
    def __init__(self, *, fail: set[str] | None = None, delay_s: float = 0.0) -> None:
        self.fail = fail or set()
        self.delay_s = delay_s
        self.attempted: list[str] = []

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.NetworkStream:
        self.attempted.append(host)
        if self.delay_s:
            time.sleep(self.delay_s if timeout is None else min(self.delay_s, max(timeout, 0.0)))
        if host in self.fail or self.delay_s:
            raise OSError(errno.ENETUNREACH, "unreachable")
        return _HttpBytes(_OK_HTTP)


def _address_transport(backend: _AddressBackend) -> httpx.HTTPTransport:
    transport = httpx.HTTPTransport(trust_env=False)
    transport._pool._network_backend = backend
    return transport


def _addrinfo(addresses: list[tuple[int, str]]) -> list[tuple[object, ...]]:
    rows: list[tuple[object, ...]] = []
    for family, address in addresses:
        if family == socket.AF_INET6:
            sockaddr: tuple[object, ...] = (address, 80, 0, 0)
        else:
            sockaddr = (address, 80)
        rows.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
    return rows


def _abandon_dns_slots() -> None:
    """Drop the admission semaphore without joining a stuck resolver."""
    with fetch_mod._dns_guard:
        fetch_mod._dns_slots = None
        fetch_mod._dns_workers = 0


def _dns_workers_started(previous: set[threading.Thread]) -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith(fetch_mod._DNS_THREAD_PREFIX) and thread not in previous
    ]


def test_dns_pool_stays_bounded_and_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS", "4")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S", "1")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S", "30")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DEADLINE_EPSILON_S", "0.05")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_WATCHDOG_POLL_S", "0.05")
    _abandon_dns_slots()
    held = fetch_mod._dns_slots_for(4)
    assert fetch_mod._dns_slots_for(4) is held
    assert held.acquire(blocking=False)
    replacement = fetch_mod._dns_slots_for(2)
    assert replacement is not held
    held.release()
    assert replacement.acquire(blocking=False)
    before = {
        thread for thread in threading.enumerate() if thread.name.startswith(fetch_mod._DNS_THREAD_PREFIX)
    }
    gate = threading.Event()

    def blocked(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        gate.wait(timeout=15)
        return _addrinfo([(socket.AF_INET, _PUBLIC_V4)])

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    durations: list[float] = []
    owned: list[threading.Thread] = []
    try:
        for index in range(5):
            started = time.monotonic()
            result = _get_json("http://held.example/observations", host="fred")
            durations.append(time.monotonic() - started)
            assert result.status == "error"
            assert result.reason == "deadline"
            owned = _dns_workers_started(before)
            assert len(owned) == min(index + 1, 4)
            assert all(thread.daemon for thread in owned)
        assert min(durations[:4]) > 0.5
        assert max(durations[:4]) < 1.5
        assert durations[4] < 0.3
        teardown_started = time.monotonic()
        _abandon_dns_slots()
        assert time.monotonic() - teardown_started < 0.5
        assert all(thread.is_alive() for thread in owned)
    finally:
        gate.set()
        for thread in owned:
            thread.join(timeout=0.5)
        _abandon_dns_slots()
    assert not any(thread.is_alive() for thread in owned)


# 1s resolver deadline, plus import and the time allowed for process exit.
_HELD_DNS_DEADLINE_S = 1.0
_HELD_DNS_EXIT_S = 4.0
_HELD_DNS_CHILD = """\
import socket
import threading
import time

from jarvise.hermes_external.fetch import _Budget, _DeadlineExceeded, _resolve


def _block(*_args, **_kwargs):
    threading.Event().wait()
    return []


socket.getaddrinfo = _block
clock = time.monotonic
budget = _Budget(clock() + {deadline}, clock, {deadline}, 0.05, 0.05)
try:
    _resolve("held.example", 80, budget)
except _DeadlineExceeded:
    print("deadline", flush=True)
else:
    raise SystemExit("resolver returned")
"""


def _dns_child_env() -> dict[str, str]:
    markers = ("KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("BINANCE_", "TELEGRAM_"))
        and not any(marker in key.upper() for marker in markers)
    }
    for key in list(env):
        if key.startswith("JARVISE_"):
            env.pop(key)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if part
    )
    env["JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS"] = "4"
    return env


def test_held_dns_resolver_lets_the_interpreter_exit() -> None:
    """A getaddrinfo that never returns must still let the process finish."""
    started = time.monotonic()
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _HELD_DNS_CHILD.format(deadline=_HELD_DNS_DEADLINE_S)],
            capture_output=True,
            text=True,
            env=_dns_child_env(),
            cwd=ROOT,
            timeout=_HELD_DNS_EXIT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(f"interpreter still alive after {_HELD_DNS_EXIT_S}s") from exc
    elapsed = time.monotonic() - started
    assert completed.returncode == 0, completed.stderr
    assert "deadline" in completed.stdout
    assert elapsed < _HELD_DNS_EXIT_S


def test_resolve_falls_back_and_skips_blocked_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S", "5")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S", "5")
    _abandon_dns_slots()

    def mixed(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        return _addrinfo(
            [
                (socket.AF_INET6, _PUBLIC_V6),
                (socket.AF_INET, _PUBLIC_V4),
            ]
        )

    monkeypatch.setattr(socket, "getaddrinfo", mixed)
    fallback = _AddressBackend(fail={_PUBLIC_V6})
    result = _get_json(
        "http://fallback.example/observations",
        host="fred",
        transport=_address_transport(fallback),
    )
    assert result.status == "ok"
    assert fallback.attempted == [_PUBLIC_V6, _PUBLIC_V4]

    blocked = ["10.1.2.3", "169.254.169.254", "76.13.218.48"]

    def filtered(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        rows = [(socket.AF_INET, address) for address in blocked]
        rows.append((socket.AF_INET, _PUBLIC_V4))
        return _addrinfo(rows)

    monkeypatch.setattr(socket, "getaddrinfo", filtered)
    safe = _AddressBackend()
    safe_result = _get_json(
        "http://filtered.example/observations",
        host="fred",
        transport=_address_transport(safe),
    )
    assert safe_result.status == "ok"
    assert safe.attempted == [_PUBLIC_V4]
    for address in blocked:
        assert address not in safe.attempted


def test_slow_addresses_share_one_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S", "1")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S", "30")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_DEADLINE_EPSILON_S", "0.05")
    monkeypatch.setenv("JARVISE_HERMES_EXTERNAL_WATCHDOG_POLL_S", "0.05")
    _abandon_dns_slots()
    public = ["1.1.1.1", "8.8.8.8", "9.9.9.9", "1.0.0.1"]

    def many(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        return _addrinfo([(socket.AF_INET, address) for address in public])

    monkeypatch.setattr(socket, "getaddrinfo", many)
    backend = _AddressBackend(delay_s=0.45)
    started = time.monotonic()
    result = _get_json(
        "http://slow-addrs.example/observations",
        host="fred",
        transport=_address_transport(backend),
    )
    elapsed = time.monotonic() - started
    assert result.status == "error"
    assert result.reason == "deadline"
    assert elapsed < 1.5
    assert len(backend.attempted) >= 2
    assert len(backend.attempted) < len(public)
