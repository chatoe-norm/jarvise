"""spread-report owner CLI (PR-4a-3). Read-only. No socket."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect
from typer.testing import CliRunner

from jarvise_assist.quick_live.cli import open_readonly, quick_account_app, spread_report_payload
from jarvise_assist.quick_live.repo import set_inert_override

NOW = 1_700_000_000_000
DAY = 86_400_000


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _seed(tmp_path: Path) -> Path:
    conn = connect(tmp_path)
    try:
        rows = []
        for i in range(10):
            rows.append(
                (NOW - i * 1000, "live", "BTCUSDT", str(i + 1), str((i + 1) / 100), 100 * (i + 1), "interval")
            )
        rows.append((NOW - 40 * DAY, "live", "BTCUSDT", "50", "1", 9000, "confirm"))
        rows.append((NOW, "live", "PAXGUSDT", "4", "0.2", None, "confirm"))
        conn.executemany(
            "INSERT INTO assist_quick_spread_sample "
            "(ts_ms, venue, symbol, spread_bps, mark_last_dev_pct, quote_age_ms, source) VALUES (?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return tmp_path / "quick.db"


def test_percentiles_and_threshold_counts(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    conn = open_readonly(db)
    try:
        payload = spread_report_payload(conn, symbol=None, since_days=30, now_ms=NOW, source="all")
    finally:
        conn.close()
    assert payload["ok"] is True
    assert payload["rows"] == 11
    btc = payload["symbols"]["BTCUSDT"]  # type: ignore[index]
    assert btc["count"] == 10
    assert btc["spread_bps"] == {"p50": "5", "p90": "9", "p99": "10", "max": "10"}
    assert btc["quote_age_ms"] == {"p50": "500", "p90": "900", "p99": "1000", "max": "1000"}
    assert btc["over"] == {"spread": 7, "spread_hard": 0, "mark_last": 0, "stale": 0}
    assert btc["over_pct"]["spread"] == "70"
    assert btc["sources"] == {"interval": 10}
    paxg = payload["symbols"]["PAXGUSDT"]  # type: ignore[index]
    assert paxg["over"] == {"spread": 0, "spread_hard": 0, "mark_last": 0, "stale": 1}
    assert paxg["spread_limit_bps"] == "5"
    assert payload["not_evaluated"] == ["quick_spread_pct_of_stop"]


def test_all_rows_symbol_filter_and_registry_thresholds(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    conn = connect(tmp_path)
    try:
        assert set_inert_override(conn, "quick_spread_bps_major", "8", NOW).ok
    finally:
        conn.close()
    ro = open_readonly(db)
    try:
        payload = spread_report_payload(ro, symbol="btcusdt", since_days=None, now_ms=NOW, source="all")
    finally:
        ro.close()
    btc = payload["symbols"]["BTCUSDT"]  # type: ignore[index]
    assert list(payload["symbols"]) == ["BTCUSDT"]  # type: ignore[call-overload]
    assert btc["count"] == 11
    assert btc["over"]["spread"] == 3
    assert btc["over"]["spread_hard"] == 1
    assert btc["over"]["mark_last"] == 1
    assert btc["over"]["stale"] == 1
    assert payload["thresholds"]["quick_spread_bps_major"] == "8"  # type: ignore[index]


def test_connection_is_read_only(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    conn = open_readonly(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM assist_quick_spread_sample")
    finally:
        conn.close()


def test_cli_empty_and_bad_symbol(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    conn.close()
    db = tmp_path / "quick.db"
    runner = CliRunner()
    result = runner.invoke(quick_account_app, ["spread-report", "--db", str(db)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rows"] == 0 and payload["reason"] == "no_samples"
    bad = runner.invoke(quick_account_app, ["spread-report", "--db", str(db), "--symbol", "BTC;DROP"])
    assert bad.exit_code == 2
    assert json.loads(bad.output) == {"ok": False, "reason": "symbol"}


def test_cli_writes_nothing(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    before = db.read_bytes()
    result = CliRunner().invoke(quick_account_app, ["spread-report", "--db", str(db), "--source", "all"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["rows"] == 12
    default = CliRunner().invoke(quick_account_app, ["spread-report", "--db", str(db)])
    assert json.loads(default.output)["rows"] == 10 and json.loads(default.output)["source"] == "interval"
    # Seed rows are from 2023; a 7-day window ending at the wall clock is empty.
    recent = CliRunner().invoke(quick_account_app, ["spread-report", "--db", str(db), "--since-days", "7"])
    assert recent.exit_code == 0, recent.output
    assert json.loads(recent.output)["rows"] == 0
    assert db.read_bytes() == before


def test_source_filter_keeps_confirm_rows_apart(tmp_path: Path) -> None:
    db = _seed(tmp_path)
    conn = open_readonly(db)
    try:
        interval = spread_report_payload(conn, symbol=None, since_days=None, now_ms=NOW)
        confirm = spread_report_payload(conn, symbol=None, since_days=None, now_ms=NOW, source="confirm")
        with pytest.raises(ValueError, match="source"):
            spread_report_payload(conn, symbol=None, since_days=None, now_ms=NOW, source="bogus")
    finally:
        conn.close()
    assert interval["rows"] == 10 and interval["source"] == "interval"
    assert list(interval["symbols"]) == ["BTCUSDT"]  # type: ignore[call-overload]
    assert confirm["rows"] == 2
    assert sorted(confirm["symbols"]) == ["BTCUSDT", "PAXGUSDT"]  # type: ignore[call-overload]
    bad = CliRunner().invoke(quick_account_app, ["spread-report", "--db", str(db), "--source", "x"])
    assert bad.exit_code == 2 and json.loads(bad.output) == {"ok": False, "reason": "source"}


def test_corrupt_rows_never_raise_or_expand(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        conn.executemany(
            "INSERT INTO assist_quick_spread_sample "
            "(ts_ms, venue, symbol, spread_bps, mark_last_dev_pct, quote_age_ms, source) VALUES (?,?,?,?,?,?,?)",
            [
                (NOW, "live", "BTCUSDT", "1E+999999999", "x", "junk", "interval"),
                (NOW, "live", "BTCUSDT", "0E-999999999", "0E+999999999", None, "interval"),
                (NOW, "live", "BTCUSDT", "2", "0.01", 40, "interval"),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    ro = open_readonly(tmp_path / "quick.db")
    try:
        payload = spread_report_payload(ro, symbol=None, since_days=None, now_ms=NOW)
    finally:
        ro.close()
    btc = payload["symbols"]["BTCUSDT"]  # type: ignore[index]
    assert btc["count"] == 3
    assert btc["spread_bps"]["max"] == "2"  # type: ignore[index]
    assert btc["quote_age_ms"]["max"] == "40"  # type: ignore[index]
