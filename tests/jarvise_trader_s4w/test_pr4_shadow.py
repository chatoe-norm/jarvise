"""PR-4 shadow consumer. No network, no keys, no main-ledger writes."""

from __future__ import annotations

import ast
import json
import logging
import os
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import NOW, _position, _settings, _stop, _times
from tests.jarvise_trader_s4w.test_pr1_library import _folder, _save
from tests.jarvise_trader_s4w.test_pr4_g2 import _fresh_view

from jarvise_assist.account_shadow import (
    _unknown_assist_stops,
    load_shadow_summary,
    observe_account_shadow,
    shadow_summary,
)
from jarvise_trader.account_snapshot import build_unusable_marker, write_account_marker

ROOT = Path(__file__).resolve().parents[2]
_SECRET = "10000"


class _Pos:
    def __init__(self, *, coverage: str = "full", update_time_ms: int | None = None) -> None:
        self.symbol = "BTCUSDT"
        self.side = "long"
        self.qty = Decimal("0.01")
        self.position_side = "BOTH"
        self.coverage = coverage
        self.update_time_ms = update_time_ms


def _shadow_db(tmp_path: Path, name: str = "account_shadow.sqlite") -> Path:
    folder = tmp_path / "hermes-shadow"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / name


def _deliver(sent: list[str]) -> Any:
    def _send(text: str, *_args: object, **_kwargs: object) -> bool:
        sent.append(text)
        return True

    return _send


def _shadow_settings(tmp_path: Path, folder: Path, **overrides: object) -> Any:
    values: dict[str, object] = {
        "ACCOUNT_SNAPSHOT_READER_MODE": "shadow",
        "ACCOUNT_SNAPSHOT_DIR": str(folder),
        "ACCOUNT_SNAPSHOT_SHADOW_DB_PATH": str(_shadow_db(tmp_path)),
        "ACCOUNT_SNAPSHOT_ALERTS_ON": False,
    }
    values.update(overrides)
    return _settings(**values)


def _conn(*, paused_until: int | None = None, pause_reason: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE assist_settings (
            id INTEGER PRIMARY KEY,
            paused_until_ms INTEGER,
            pause_reason TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO assist_settings (id, paused_until_ms, pause_reason) VALUES (1, ?, ?)",
        (paused_until, pause_reason),
    )
    conn.execute(
        """
        CREATE TABLE assist_exchange_stop (
            id INTEGER PRIMARY KEY,
            symbol TEXT,
            position_side TEXT,
            observed_at_ms INTEGER,
            stop_price REAL,
            covered_qty REAL,
            position_qty REAL
        )
        """
    )
    return conn


def _book(tmp_path: Path, name: str = "snap") -> Path:
    folder = _folder(tmp_path, name)
    _save(
        folder,
        position_rows=[
            _position(markPrice="50000", liquidationPrice="40000", updateTime=NOW),
        ],
        open_order_rows=[_stop(stopPrice="40400")],
    )
    return folder


def _runs(path: Path) -> list[tuple[Any, ...]]:
    db = sqlite3.connect(path)
    try:
        return db.execute(
            """
            SELECT reason, open_count, agree_count, danger, danger_covered,
                   danger_sizeable, exchange_mismatch, unknown_assist_stops,
                   pause_active, pause_reason, x4_mode
            FROM jarvise_account_snapshot_shadow
            WHERE symbol=''
            """
        ).fetchall()
    finally:
        db.close()


def test_reader_off_does_not_touch_the_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_READER_MODE="off")

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("load")

    monkeypatch.setattr("jarvise_assist.account_shadow.load_and_assess", _boom)
    sent: list[str] = []
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        send=_deliver(sent),
        settings=settings,
    )
    assert sent == []
    assert not _shadow_db(tmp_path).exists()


def test_advice_is_refused_without_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_READER_MODE="advice")

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("load")

    monkeypatch.setattr("jarvise_assist.account_shadow.load_and_assess", _boom)
    caplog.set_level("WARNING", logger="jarvise_assist.account_shadow")
    sent: list[str] = []
    observe_account_shadow(_conn(), now_ms=NOW, send=_deliver(sent), settings=settings)
    assert sent == []
    assert not _shadow_db(tmp_path).exists()
    assert caplog.records[-1].getMessage() == "account_shadow reason=advice_not_enabled_in_s4"


def test_same_book_agrees_and_a_thin_label_is_not_dangerous(tmp_path: Path) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder)
    market, view = _fresh_view()
    conn = _conn()
    conn.execute(
        """
        INSERT INTO assist_exchange_stop (
            symbol, position_side, observed_at_ms, stop_price, covered_qty, position_qty
        ) VALUES ('BTCUSDT', 'BOTH', ?, 40400, 0.01, 0.01)
        """,
        (NOW,),
    )
    observe_account_shadow(
        conn,
        now_ms=NOW,
        positions=(_Pos(),),
        orders=(),
        coverage_by_symbol={"BTCUSDT": "full"},
        watch_ready=True,
        settings=settings,
        market=market,
        views=(view,),
    )
    row = _runs(_shadow_db(tmp_path))[0]
    assert row[0] == "ok"
    assert row[1:4] == (1, 1, 0)
    bare = _shadow_settings(tmp_path, folder)
    bare_db = _shadow_db(tmp_path, "bare.sqlite")
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        coverage_by_symbol={"BTCUSDT": "full"},
        watch_ready=True,
        settings=_settings(
            ACCOUNT_SNAPSHOT_READER_MODE="shadow",
            ACCOUNT_SNAPSHOT_DIR=str(folder),
            ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(bare_db),
            ACCOUNT_SNAPSHOT_ALERTS_ON=False,
            ACCOUNT_SNAPSHOT_EXPECTED_UID=os.getuid(),
        ),
    )
    bare_row = _runs(bare_db)[0]
    assert bare_row[1:4] == (1, 0, 0)
    assert settings is not None
    assert bare is not None


def test_covered_while_watch_is_open_is_dangerous_and_pause_does_not_clear_it(tmp_path: Path) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder)
    market, view = _fresh_view()
    observe_account_shadow(
        _conn(paused_until=NOW + 60_000, pause_reason="streak"),
        now_ms=NOW,
        positions=(_Pos(coverage="none"),),
        coverage_by_symbol={"BTCUSDT": "none"},
        watch_ready=True,
        settings=settings,
        market=market,
        views=(view,),
    )
    reason, _open, _agree, danger, covered, sizeable, _ex, _unknown, paused, pause_reason, x4 = _runs(
        _shadow_db(tmp_path)
    )[0]
    assert reason == "ok"
    assert danger == 1
    assert covered == 1
    assert sizeable == 1
    assert paused == 1
    assert pause_reason == "streak"
    assert x4 == "unset"


def _pause_log_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "jarvise_assist.account_shadow" and record.levelno >= logging.WARNING
    ]


def test_inactive_pause_is_not_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder)
    market, view = _fresh_view()
    caplog.set_level("WARNING", logger="jarvise_assist.account_shadow")
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        coverage_by_symbol={"BTCUSDT": "full"},
        watch_ready=True,
        settings=settings,
        market=market,
        views=(view,),
    )
    messages = _pause_log_messages(caplog)
    assert not any("account_shadow reason=pause" in message for message in messages)
    assert not any("account_shadow pause_in_force" in message for message in messages)
    assert _runs(_shadow_db(tmp_path))


def test_pause_in_force_is_logged_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder)
    market, view = _fresh_view()
    caplog.set_level("WARNING", logger="jarvise_assist.account_shadow")
    observe_account_shadow(
        _conn(paused_until=NOW + 60_000, pause_reason="streak"),
        now_ms=NOW,
        positions=(_Pos(coverage="none"),),
        coverage_by_symbol={"BTCUSDT": "none"},
        watch_ready=True,
        settings=settings,
        market=market,
        views=(view,),
    )
    messages = _pause_log_messages(caplog)
    assert messages.count("account_shadow pause_in_force reason=streak") == 1
    assert not any("account_shadow reason=pause" in message for message in messages)
    _reason, _open, _agree, _danger, _covered, _sizeable, _ex, _unknown, paused, pause_reason, x4 = _runs(
        _shadow_db(tmp_path)
    )[0]
    assert paused == 1
    assert pause_reason == "streak"
    assert x4 == "unset"


def test_alerts_dedup_recover_and_repeat_failures(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "alerts")
    _save(folder)
    marker = build_unusable_marker("key_unsafe", written_at_ms=NOW)
    write_account_marker(marker, folder, settings=_settings())
    settings = _shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_ALERTS_ON=True)
    sent: list[str] = []
    observe_account_shadow(_conn(), now_ms=NOW, watch_ready=False, send=_deliver(sent), settings=settings)
    observe_account_shadow(
        _conn(), now_ms=NOW + 1_000, watch_ready=False, send=_deliver(sent), settings=settings
    )
    assert sent == ["account_snapshot key_unsafe"]
    fresh = _book(tmp_path, "fresh")
    healed_path = _shadow_db(tmp_path)
    healed = _settings(
        ACCOUNT_SNAPSHOT_READER_MODE="shadow",
        ACCOUNT_SNAPSHOT_DIR=str(fresh),
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(healed_path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
        ACCOUNT_SNAPSHOT_EXPECTED_UID=os.getuid(),
    )
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 60_000,
        watch_ready=False,
        send=_deliver(sent),
        settings=healed,
    )
    assert sent[-1] == "account_snapshot recovered"
    before = len(sent)
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 70_000,
        watch_ready=False,
        send=_deliver(sent),
        settings=healed,
    )
    assert len(sent) == before
    status = {
        "consecutive_failures": 3,
        "last_attempt_ms": NOW,
        "last_ok_ms": NOW,
        "last_reason": "writer_failed",
        "used_weight_1m": 1,
    }
    (fresh / "writer_status.json").write_text(json.dumps(status), encoding="utf-8")
    (fresh / "writer_status.json").chmod(0o640)
    fail_sent: list[str] = []
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        watch_ready=False,
        send=_deliver(fail_sent),
        settings=_settings(
            ACCOUNT_SNAPSHOT_READER_MODE="shadow",
            ACCOUNT_SNAPSHOT_DIR=str(fresh),
            ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(_shadow_db(tmp_path, "fail.sqlite")),
            ACCOUNT_SNAPSHOT_ALERTS_ON=True,
            ACCOUNT_SNAPSHOT_EXPECTED_UID=os.getuid(),
        ),
    )
    assert fail_sent == ["account_snapshot writer_failures"]
    assert _SECRET not in " ".join(sent + fail_sent)
    assert "callback_data" not in " ".join(sent)


def test_multi_assets_alerts_immediately(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "multi")
    _save(folder, multi_assets_mode=True)
    sent: list[str] = []
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        watch_ready=False,
        send=_deliver(sent),
        settings=_shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_ALERTS_ON=True),
    )
    assert sent == ["account_snapshot multi_assets_mode"]


def test_stale_alert_waits_for_the_window(tmp_path: Path) -> None:
    missing = tmp_path / "missing-snapshot"
    settings = _settings(
        ACCOUNT_SNAPSHOT_READER_MODE="shadow",
        ACCOUNT_SNAPSHOT_DIR=str(missing),
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(_shadow_db(tmp_path, "stale.sqlite")),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
        ACCOUNT_SNAPSHOT_EXPECTED_UID=os.getuid(),
    )
    sent: list[str] = []
    observe_account_shadow(_conn(), now_ms=NOW, watch_ready=False, send=_deliver(sent), settings=settings)
    assert sent == []
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 300_000,
        watch_ready=False,
        send=_deliver(sent),
        settings=settings,
    )
    assert sent == ["account_snapshot stale"]


def test_budget_skips_the_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=10)
    calls: list[str] = []

    def _boom(*_args: object, **_kwargs: object) -> None:
        calls.append("load")
        raise AssertionError("load")

    monkeypatch.setattr("jarvise_assist.account_shadow.load_and_assess", _boom)
    ticks = iter((0.0, 1.0))
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        watch_ready=True,
        settings=settings,
        clock=lambda: next(ticks),
    )
    assert calls == []
    assert not _shadow_db(tmp_path).exists()


def test_unknown_assist_stops_count_jv_protective_rows_only() -> None:
    order = {
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "reduceOnly": True,
        "stopPrice": "90",
        "clientOrderId": "jv-1-sl0",
    }
    assert _unknown_assist_stops([_Pos()], [order]) == 1
    plain = dict(order)
    plain["clientOrderId"] = "owner-stop"
    assert _unknown_assist_stops([_Pos()], [plain]) == 0


def test_summary_uses_position_minutes_and_caps_the_gap(tmp_path: Path) -> None:
    path = _shadow_db(tmp_path, "summary.sqlite")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE jarvise_account_snapshot_shadow (
            id INTEGER PRIMARY KEY,
            observed_at_ms INTEGER NOT NULL,
            reason TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT '',
            open_count INTEGER NOT NULL DEFAULT 0,
            agree_count INTEGER NOT NULL DEFAULT 0,
            danger INTEGER NOT NULL DEFAULT 0,
            danger_covered INTEGER NOT NULL DEFAULT 0,
            danger_sizeable INTEGER NOT NULL DEFAULT 0,
            exchange_mismatch INTEGER NOT NULL DEFAULT 0,
            unknown_assist_stops INTEGER NOT NULL DEFAULT 0,
            pause_active INTEGER NOT NULL DEFAULT 0,
            pause_reason TEXT NOT NULL DEFAULT '',
            x4_mode TEXT NOT NULL DEFAULT 'unset',
            close_all_reduce_only_rows INTEGER NOT NULL DEFAULT 0,
            snapshot_loaded INTEGER NOT NULL DEFAULT 0,
            snapshot_fresh INTEGER NOT NULL DEFAULT 0,
            position_set_lag INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    day = 86_400_000
    db.execute(
        """
        INSERT INTO jarvise_account_snapshot_shadow (
            observed_at_ms, reason, symbol, open_count, agree_count, danger,
            unknown_assist_stops, snapshot_loaded, snapshot_fresh, position_set_lag
        ) VALUES (?, 'ok', '', 1, 1, 0, 0, 1, 1, 2)
        """,
        (NOW,),
    )
    db.execute(
        """
        INSERT INTO jarvise_account_snapshot_shadow (
            observed_at_ms, reason, symbol, open_count, agree_count, snapshot_loaded,
            snapshot_fresh, position_set_lag
        ) VALUES (?, 'ok', '', 0, 0, 1, 1, 3)
        """,
        (NOW + day,),
    )
    db.commit()
    settings = _settings(
        ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN=10,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS=1,
        ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S=900,
        ACCOUNT_SNAPSHOT_AGREE_MIN=0.99,
        ACCOUNT_SNAPSHOT_DANGER_TOLERANCE=0,
    )
    report = shadow_summary(db, settings)
    assert report["position_minutes"] == 15
    assert report["agreement"] == 1
    assert report["days"] == pytest.approx(900 / 86_400)
    assert report["position_set_lag"] == 5
    assert report["days_ok"] is False
    assert report["ready"] is False
    db.execute(
        """
        INSERT INTO jarvise_account_snapshot_shadow (
            observed_at_ms, reason, symbol, open_count, agree_count, danger, unknown_assist_stops
        ) VALUES (?, 'ok', '', 1, 1, 1, 2)
        """,
        (NOW + 2 * day,),
    )
    db.commit()
    blocked = shadow_summary(db, settings)
    assert blocked["dangerous"] == 1
    assert blocked["unknown_assist_stops"] == 2
    assert blocked["danger_ok"] is False
    assert blocked["unknown_ok"] is False
    assert blocked["ready"] is False
    db.close()
    loaded = load_shadow_summary(
        _settings(ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path), ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S=900)
    )
    assert loaded["position_minutes"] == 15


def test_watch_result_is_identical_with_shadow_on_or_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_assist import FakeFutures

    from jarvise_assist.watch import run_assist_watch
    from jarvise_ingest.db import open_db

    conn = open_db(tmp_path / "ledger.db")
    day = NOW

    def _send(_text: str, reply_markup: dict[str, object] | None = None) -> bool:
        return True

    first = run_assist_watch(conn, futures=FakeFutures(positions=[]), now_ms_value=day, send=_send)
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_READER_MODE", "shadow")
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_DIR", str(tmp_path / "no-snapshot"))
    monkeypatch.setenv(
        "HERMES_ACCOUNT_SNAPSHOT_SHADOW_DB_PATH",
        str(_shadow_db(tmp_path, "watch-shadow.sqlite")),
    )
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_ALERTS_ON", "false")
    second = run_assist_watch(conn, futures=FakeFutures(positions=[]), now_ms_value=day, send=_send)
    assert json.dumps(first, sort_keys=True, default=str) == json.dumps(second, sort_keys=True, default=str)
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert "jarvise_account_snapshot_shadow" not in names

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("hidden")

    monkeypatch.setattr("jarvise_assist.account_shadow.observe_account_shadow", _boom)
    third = run_assist_watch(conn, futures=FakeFutures(positions=[]), now_ms_value=day, send=_send)
    assert json.dumps(third, sort_keys=True, default=str) == json.dumps(first, sort_keys=True, default=str)


def test_summary_command_prints_numbers_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _shadow_db(tmp_path, "empty-shadow.sqlite")
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_SHADOW_DB_PATH", str(path))
    from jarvise.cli import assist_account_shadow_summary

    assist_account_shadow_summary()
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["reason"] == "shadow_db_missing"
    assert payload["dangerous"] == 0
    assert _SECRET not in out


def _save_at(folder: Path, stamp: int, **overrides: object) -> None:
    _save(
        folder,
        written_at_ms=stamp,
        fetched_at_ms=_times(
            balance=stamp,
            positions=stamp - 2,
            open_orders=stamp - 4,
            algo_orders=stamp - 4,
            symbol_config=stamp,
        ),
        **overrides,
    )


def _alert_row(path: Path) -> tuple[Any, ...]:
    db = sqlite3.connect(path)
    try:
        row = db.execute(
            """
            SELECT last_key, last_sent_ms, last_ok_ms, alert_active
            FROM jarvise_account_snapshot_shadow_alert WHERE id=1
            """
        ).fetchone()
    finally:
        db.close()
    assert row is not None
    return row


def test_shadow_db_refuses_symlink_same_inode_and_wrong_parent(tmp_path: Path) -> None:
    folder = _book(tmp_path)
    main = tmp_path / "jarvise.db"
    main_conn = sqlite3.connect(main)
    shadow = _shadow_db(tmp_path, "linked.sqlite")
    shadow.symlink_to(main)
    observe_account_shadow(
        main_conn,
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        settings=_shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(shadow)),
    )
    names = [row[0] for row in main_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert "jarvise_account_snapshot_shadow" not in names
    main_conn.close()

    parent = tmp_path / "real-shadow"
    parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(parent, target_is_directory=True)
    renamed = linked_parent / "hermes-shadow"
    renamed.mkdir()
    other = renamed / "ledger.sqlite"
    other_conn = sqlite3.connect(other)
    observe_account_shadow(
        other_conn,
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        settings=_shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(other)),
    )
    other_names = [row[0] for row in other_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert "jarvise_account_snapshot_shadow" not in other_names
    other_conn.close()

    wrong = tmp_path / "account_shadow.sqlite"
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        watch_ready=True,
        settings=_shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(wrong)),
    )
    assert not wrong.exists()
    outside = tmp_path / "outside-shadow"
    outside.mkdir()
    alias_parent = tmp_path / "alias-home"
    alias_parent.mkdir()
    alias = alias_parent / "hermes-shadow"
    alias.symlink_to(outside, target_is_directory=True)
    aliased = alias / "account_shadow.sqlite"
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        watch_ready=True,
        settings=_shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(aliased)),
    )
    assert not aliased.exists()

    normal = _conn()
    observe_account_shadow(
        normal,
        now_ms=NOW,
        positions=(_Pos(),),
        coverage_by_symbol={"BTCUSDT": "full"},
        watch_ready=True,
        settings=_shadow_settings(tmp_path, folder),
    )
    assert _shadow_db(tmp_path).is_file()
    kept = [row[0] for row in normal.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert "jarvise_account_snapshot_shadow" not in kept


def test_budget_expiring_mid_pass_skips_the_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=10)
    seen = {"load": 0, "after": False}
    from jarvise_assist.account_shadow import load_and_assess as real_load

    def _clock() -> float:
        return 1.0 if seen["after"] else 0.0

    def _load(*args: object, **kwargs: object) -> object:
        seen["load"] += 1
        loaded = real_load(*args, **kwargs)
        seen["after"] = True
        return loaded

    monkeypatch.setattr("jarvise_assist.account_shadow.load_and_assess", _load)
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        settings=settings,
        clock=_clock,
    )
    assert seen["load"] == 1
    assert not _shadow_db(tmp_path).exists()


def test_slow_send_does_not_mark_the_alert_sent(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "slow")
    _save(folder)
    write_account_marker(
        build_unusable_marker("key_unsafe", written_at_ms=NOW),
        folder,
        settings=_settings(),
    )
    path = _shadow_db(tmp_path, "slow.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
    )
    late = {"on": False}
    sent: list[str] = []

    def _clock() -> float:
        return 1.0 if late["on"] else 0.0

    def _send(text: str, *_args: object, **_kwargs: object) -> bool:
        late["on"] = True
        sent.append(text)
        return True

    observe_account_shadow(
        _conn(), now_ms=NOW, watch_ready=False, send=_send, settings=settings, clock=_clock
    )
    assert sent == ["account_snapshot key_unsafe"]
    assert _alert_row(path)[0] == "key_unsafe"
    assert _alert_row(path)[1] == NOW
    assert _alert_row(path)[3] == 1
    late["on"] = False
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 1_000,
        watch_ready=False,
        send=_send,
        settings=settings,
        clock=_clock,
    )
    assert sent == ["account_snapshot key_unsafe"]
    assert _alert_row(path)[1] == NOW


def test_failed_send_leaves_the_alert_to_retry(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "retry")
    _save(folder)
    write_account_marker(
        build_unusable_marker("key_unsafe", written_at_ms=NOW),
        folder,
        settings=_settings(),
    )
    path = _shadow_db(tmp_path, "retry.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
    )
    sent: list[str] = []

    def _send(text: str, *_args: object, **_kwargs: object) -> bool:
        sent.append(text)
        return False

    observe_account_shadow(_conn(), now_ms=NOW, watch_ready=False, send=_send, settings=settings)
    observe_account_shadow(_conn(), now_ms=NOW + 1_000, watch_ready=False, send=_send, settings=settings)
    assert sent == ["account_snapshot key_unsafe", "account_snapshot key_unsafe"]
    assert _alert_row(path)[1] is None
    assert _alert_row(path)[3] == 0


def test_missing_snapshot_after_key_unsafe_does_not_recover(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "incident")
    _save(folder)
    write_account_marker(
        build_unusable_marker("key_unsafe", written_at_ms=NOW),
        folder,
        settings=_settings(),
    )
    path = _shadow_db(tmp_path, "incident.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
    )
    sent: list[str] = []
    observe_account_shadow(_conn(), now_ms=NOW, watch_ready=False, send=_deliver(sent), settings=settings)
    empty = tmp_path / "gone"
    empty.mkdir()
    later = _shadow_settings(
        tmp_path,
        empty,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
    )
    observe_account_shadow(
        _conn(), now_ms=NOW + 1_000, watch_ready=False, send=_deliver(sent), settings=later
    )
    assert sent == ["account_snapshot key_unsafe"]
    assert _alert_row(path)[3] == 1


def test_unknown_risk_book_does_not_raise_the_stale_alert(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "unknown")
    _save_at(
        folder,
        NOW,
        position_rows=[_position(updateTime=NOW)],
        open_order_rows=[],
        algo_order_rows=[],
    )
    path = _shadow_db(tmp_path, "unknown.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
    )
    sent: list[str] = []
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        send=_deliver(sent),
        settings=settings,
    )
    assert _runs(path)[0][0] == "unknown_risk"
    later = NOW + 300_000
    _save_at(
        folder,
        later,
        position_rows=[_position(updateTime=later)],
        open_order_rows=[],
        algo_order_rows=[],
    )
    observe_account_shadow(
        _conn(),
        now_ms=later,
        positions=(_Pos(),),
        watch_ready=True,
        send=_deliver(sent),
        settings=settings,
    )
    assert sent == []
    assert _alert_row(path)[2] == later


def test_snapshot_only_is_not_dangerous_and_watch_only_on_a_sizeable_book_is(
    tmp_path: Path,
) -> None:
    folder = _book(tmp_path)
    settings = _shadow_settings(tmp_path, folder)
    market, view = _fresh_view()
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(),
        watch_ready=True,
        settings=settings,
        market=market,
        views=(view,),
    )
    snapshot_only = _runs(_shadow_db(tmp_path))[0]
    assert snapshot_only[3:6] == (0, 0, 0)

    flat = _folder(tmp_path, "flat")
    _save_at(flat, NOW, position_rows=[], open_order_rows=[], algo_order_rows=[])
    flat_db = _shadow_db(tmp_path, "flat.sqlite")
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        settings=_shadow_settings(
            tmp_path,
            flat,
            ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(flat_db),
        ),
    )
    watch_only = _runs(flat_db)[0]
    assert watch_only[0] == "ok"
    assert watch_only[3:6] == (1, 0, 1)

    thin = _folder(tmp_path, "thin-book")
    _save_at(
        thin,
        NOW,
        position_rows=[_position(symbol="ETHUSDT", updateTime=NOW)],
        open_order_rows=[],
        algo_order_rows=[],
    )
    thin_db = _shadow_db(tmp_path, "thin.sqlite")
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        settings=_shadow_settings(
            tmp_path,
            thin,
            ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(thin_db),
        ),
    )
    unknown = _runs(thin_db)[0]
    assert unknown[0] == "unknown_risk"
    assert unknown[3:6] == (0, 0, 0)


def test_outage_stays_in_the_minute_denominator_and_out_of_the_day_gate(tmp_path: Path) -> None:
    folder = _book(tmp_path)
    hour = 3_600_000
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
        ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S=3600,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN=500,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS=7,
        ACCOUNT_SNAPSHOT_AGREE_MIN=0.99,
    )
    held = _Pos(coverage="none")
    for index in range(10):
        stamp = NOW + index * hour
        _save_at(
            folder,
            stamp,
            position_rows=[_position(updateTime=stamp)],
            open_order_rows=[],
            algo_order_rows=[],
        )
        observe_account_shadow(
            _conn(),
            now_ms=stamp,
            positions=(held,),
            coverage_by_symbol={"BTCUSDT": "none"},
            watch_ready=True,
            settings=settings,
        )
    empty = tmp_path / "outage"
    empty.mkdir()
    outage = _shadow_settings(
        tmp_path,
        empty,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(_shadow_db(tmp_path)),
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
        ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S=3600,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN=500,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS=7,
        ACCOUNT_SNAPSHOT_AGREE_MIN=0.99,
    )
    for stamp in (NOW + 10 * hour, NOW + 7 * 86_400_000):
        observe_account_shadow(
            _conn(),
            now_ms=stamp,
            positions=(held,),
            coverage_by_symbol={"BTCUSDT": "none"},
            watch_ready=True,
            settings=outage,
        )
    db = sqlite3.connect(_shadow_db(tmp_path))
    try:
        rows = db.execute(
            """
            SELECT reason, open_count, agree_count
            FROM jarvise_account_snapshot_shadow
            WHERE symbol=''
            ORDER BY observed_at_ms, id
            """
        ).fetchall()
        report = shadow_summary(db, settings)
    finally:
        db.close()
    assert rows[-2] == ("missing_file", 1, 0)
    assert rows[-1] == ("missing_file", 1, 0)
    assert report["agree_minutes"] == 600
    assert report["position_minutes"] == 660
    assert report["days"] == pytest.approx(10 / 24)
    assert report["days_ok"] is False
    assert report["agreement_ok"] is False
    assert report["ready"] is False


def test_close_all_reduce_only_rows_are_counted_strictly(tmp_path: Path) -> None:
    folder = _book(tmp_path)
    path = _shadow_db(tmp_path, "flags.sqlite")
    orders = (
        {"reduceOnly": True, "closePosition": True},
        {"reduceOnly": "true", "closePosition": "true"},
        {"reduceOnly": "True", "closePosition": "true"},
        {"reduceOnly": "false", "closePosition": True},
        {"reduceOnly": 1, "closePosition": 1},
    )
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        orders=orders,
        watch_ready=True,
        settings=_shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path)),
    )
    db = sqlite3.connect(path)
    try:
        counted = db.execute(
            """
            SELECT close_all_reduce_only_rows
            FROM jarvise_account_snapshot_shadow WHERE symbol=''
            """
        ).fetchone()
        report = shadow_summary(db, _settings())
    finally:
        db.close()
    assert counted == (2,)
    assert report["close_all_reduce_only_rows"] == 2


def test_watch_uses_its_own_clock_and_stored_candles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_assist import FakeFutures

    from jarvise_assist.futures import FuturesPosition
    from jarvise_assist.watch import run_assist_watch
    from jarvise_ingest.db import open_db
    from jarvise_trader.sources import INTERVAL_MS, bars_required

    ledger = open_db(tmp_path / "ledger.db")
    catalog = _settings()
    symbol = "BTCUSDT"

    def _seed(*, fresh: bool) -> None:
        ledger.execute("DELETE FROM market_technicals WHERE symbol=?", (symbol,))
        for interval in ("1d", "4h", "1h"):
            step = INTERVAL_MS[interval]
            count = bars_required(interval, catalog)
            last_open = NOW - step if fresh else NOW - 4 * step
            first_open = last_open - (count - 1) * step
            rows = [
                (
                    symbol,
                    first_open + index * step,
                    interval,
                    100.0,
                    101.0,
                    99.0,
                    100.0,
                    1.0,
                    1.0,
                )
                for index in range(count)
            ]
            ledger.executemany(
                """
                INSERT INTO market_technicals (
                    symbol, timestamp, timeframe, open, high, low, close, volume, atr_14
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        ledger.commit()

    def _watch(folder: Path, db_name: str) -> tuple[Any, ...]:
        monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_READER_MODE", "shadow")
        monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_DIR", str(folder))
        monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_SHADOW_DB_PATH", str(_shadow_db(tmp_path, db_name)))
        monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_ALERTS_ON", "false")
        monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_EXPECTED_UID", str(os.getuid()))
        monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS", "2000")
        monkeypatch.setattr("jarvise_assist.watch.time.time", lambda: NOW / 1000)
        held = FuturesPosition(
            symbol=symbol,
            position_side="BOTH",
            position_amt=Decimal("0.01"),
            entry_price=Decimal("50000"),
            mark_price=Decimal("50100"),
            update_time_ms=NOW,
        )
        order = {
            "symbol": symbol,
            "type": "STOP_MARKET",
            "side": "SELL",
            "positionSide": "BOTH",
            "reduceOnly": True,
            "stopPrice": "49000",
            "origQty": "0.01",
            "status": "NEW",
        }
        result = run_assist_watch(
            ledger,
            futures=FakeFutures(positions=[held], orders=[order], ticks={symbol: Decimal("0.01")}),
            now_ms_value=NOW,
            send=lambda *_args, **_kwargs: True,
        )
        assert "shadow" not in result
        names = [row[0] for row in ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        assert "jarvise_account_snapshot_shadow" not in names
        return _runs(_shadow_db(tmp_path, db_name))[0]

    fresh_folder = _folder(tmp_path, "watch-fresh")
    _save_at(
        fresh_folder,
        NOW,
        position_rows=[_position(updateTime=NOW)],
        open_order_rows=[_stop(stopPrice="49000", origQty="0.01")],
    )
    _seed(fresh=True)
    fresh = _watch(fresh_folder, "watch-fresh.sqlite")
    assert fresh[0] == "ok"
    assert fresh[1:4] == (1, 1, 0)

    stale_folder = _folder(tmp_path, "watch-stale")
    _save_at(
        stale_folder,
        NOW,
        position_rows=[_position(updateTime=NOW)],
        open_order_rows=[_stop(stopPrice="49000", origQty="0.01")],
    )
    _seed(fresh=False)
    stale = _watch(stale_folder, "watch-stale.sqlite")
    assert stale[0] == "ok"
    assert stale[1:4] == (1, 0, 0)

    future_folder = _folder(tmp_path, "watch-future")
    written = NOW + 30_000
    _save_at(future_folder, written, position_rows=[], open_order_rows=[], algo_order_rows=[])
    monkeypatch.setattr("jarvise_assist.watch.time.time", lambda: (NOW + 60_000) / 1000)
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_DIR", str(future_folder))
    monkeypatch.setenv(
        "HERMES_ACCOUNT_SNAPSHOT_SHADOW_DB_PATH",
        str(_shadow_db(tmp_path, "watch-future.sqlite")),
    )
    run_assist_watch(
        ledger,
        futures=FakeFutures(positions=[]),
        now_ms_value=NOW,
        send=lambda *_args, **_kwargs: True,
    )
    assert _runs(_shadow_db(tmp_path, "watch-future.sqlite"))[0][0] != "future_written"


def _detail_reasons(path: Path) -> list[str]:
    db = sqlite3.connect(path)
    try:
        rows = db.execute(
            """
            SELECT reason FROM jarvise_account_snapshot_shadow
            WHERE symbol<>''
            ORDER BY id
            """
        ).fetchall()
    finally:
        db.close()
    return [row[0] for row in rows]


def _run_flags(path: Path) -> list[tuple[Any, ...]]:
    db = sqlite3.connect(path)
    try:
        return db.execute(
            """
            SELECT reason, open_count, agree_count, snapshot_loaded
            FROM jarvise_account_snapshot_shadow
            WHERE symbol=''
            ORDER BY observed_at_ms, id
            """
        ).fetchall()
    finally:
        db.close()


def _gate_settings(tmp_path: Path, folder: Path, path: Path) -> Any:
    return _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
        ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S=900,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN=500,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS=7,
        ACCOUNT_SNAPSHOT_AGREE_MIN=0.99,
    )


def _agreeing_sample(folder: Path, settings: Any, stamp: int, held: _Pos) -> None:
    _save_at(
        folder,
        stamp,
        position_rows=[_position(updateTime=stamp)],
        open_order_rows=[],
        algo_order_rows=[],
    )
    observe_account_shadow(
        _conn(),
        now_ms=stamp,
        positions=(held,),
        coverage_by_symbol={"BTCUSDT": "none"},
        watch_ready=True,
        settings=settings,
    )


def test_send_none_is_not_delivered(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "no-send")
    _save(folder)
    write_account_marker(
        build_unusable_marker("key_unsafe", written_at_ms=NOW),
        folder,
        settings=_settings(),
    )
    path = _shadow_db(tmp_path, "no-send.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
    )
    observe_account_shadow(_conn(), now_ms=NOW, watch_ready=False, send=None, settings=settings)
    assert _alert_row(path)[1] is None
    assert _alert_row(path)[3] == 0
    sent: list[str] = []
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 1_000,
        watch_ready=False,
        send=_deliver(sent),
        settings=settings,
    )
    assert sent == ["account_snapshot key_unsafe"]


def test_budget_exhausted_before_send_does_not_send(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _folder(tmp_path, "before-send")
    _save(folder)
    write_account_marker(
        build_unusable_marker("key_unsafe", written_at_ms=NOW),
        folder,
        settings=_settings(),
    )
    path = _shadow_db(tmp_path, "before-send.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=50,
    )
    late = {"on": False}
    sent: list[str] = []

    def _clock() -> float:
        return 1.0 if late["on"] else 0.0

    def _send(text: str, *_args: object, **_kwargs: object) -> bool:
        sent.append(text)
        return True

    real_connect = sqlite3.connect

    def _connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        db = real_connect(*args, **kwargs)

        def _trace(sql: str) -> None:
            if sql.lstrip().upper().startswith("INSERT INTO JARVISE_ACCOUNT_SNAPSHOT_SHADOW ("):
                late["on"] = True

        db.set_trace_callback(_trace)
        return db

    monkeypatch.setattr("jarvise_assist.account_shadow.sqlite3.connect", _connect)
    observe_account_shadow(
        _conn(), now_ms=NOW, watch_ready=False, send=_send, settings=settings, clock=_clock
    )
    assert sent == []
    db = sqlite3.connect(path)
    try:
        runs = db.execute("SELECT COUNT(*) FROM jarvise_account_snapshot_shadow").fetchone()
        alerts = db.execute("SELECT COUNT(*) FROM jarvise_account_snapshot_shadow_alert").fetchone()
    finally:
        db.close()
    assert runs == (0,)
    assert alerts == (0,)


def test_sqlite_wait_is_bounded_by_remaining_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _folder(tmp_path, "sqlite-wait")
    _save(folder)
    write_account_marker(
        build_unusable_marker("key_unsafe", written_at_ms=NOW),
        folder,
        settings=_settings(),
    )
    path = _shadow_db(tmp_path, "sqlite-wait.sqlite")
    seen: list[float] = []
    real_connect = sqlite3.connect

    def _connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        if "timeout" in kwargs:
            seen.append(float(kwargs["timeout"]))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr("jarvise_assist.account_shadow.sqlite3.connect", _connect)
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=100,
        ACCOUNT_SNAPSHOT_SHADOW_SQLITE_TIMEOUT_S=1.0,
    )
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        watch_ready=False,
        settings=settings,
        clock=lambda: 0.0,
    )
    assert seen
    assert all(timeout == pytest.approx(0.1) for timeout in seen)
    seen.clear()
    calls = {"n": 0}

    def _exact() -> float:
        calls["n"] += 1
        return 0.0 if calls["n"] == 1 else 0.1

    observe_account_shadow(
        _conn(),
        now_ms=NOW + 1_000,
        watch_ready=False,
        settings=settings,
        clock=_exact,
    )
    assert seen == []


def test_shadow_budget_reason_from_compare_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _book(tmp_path)
    path = _shadow_db(tmp_path, "budget-reason.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=10,
    )
    market, view = _fresh_view()
    seen = {"loaded": False}
    from jarvise_assist.account_shadow import load_and_assess as real_load

    def _load(*args: object, **kwargs: object) -> object:
        loaded = real_load(*args, **kwargs)
        seen["loaded"] = True
        return loaded

    def _clock() -> float:
        return 1.0 if seen["loaded"] else 0.0

    monkeypatch.setattr("jarvise_assist.account_shadow.load_and_assess", _load)
    monkeypatch.setattr("jarvise_assist.account_shadow._budget_stop", lambda _deadline: False)
    monkeypatch.setattr(
        "jarvise_assist.account_shadow._sqlite_timeout",
        lambda _settings, _deadline: 0.05,
    )
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        settings=settings,
        market=market,
        views=(view,),
        clock=_clock,
    )
    assert _runs(path)[0][0] == "shadow_budget"


def test_unavailable_watch_after_agreeing_minutes_is_not_ready(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "codex-days")
    path = _shadow_db(tmp_path, "codex-days.sqlite")
    settings = _gate_settings(tmp_path, folder, path)
    held = _Pos(coverage="none")
    step = 900_000
    count = 36
    for index in range(count):
        _agreeing_sample(folder, settings, NOW + index * step, held)
    empty = tmp_path / "codex-missing"
    empty.mkdir()
    outage = _gate_settings(tmp_path, empty, path)
    last = NOW + (count - 1) * step
    for stamp in (last + step, NOW + 7 * 86_400_000):
        observe_account_shadow(
            _conn(),
            now_ms=stamp,
            positions=(held,),
            coverage_by_symbol={"BTCUSDT": "none"},
            watch_ready=False,
            settings=outage,
        )
    db = sqlite3.connect(path)
    try:
        report = shadow_summary(db, settings)
    finally:
        db.close()
    flags = _run_flags(path)
    assert flags[-2][0] == "watch_not_ready"
    assert flags[-1][0] == "watch_not_ready"
    assert flags[-1][3] == 0
    assert report["position_minutes"] >= 525
    assert report["agreement_ok"] is True
    assert report["days"] < 7
    assert report["days_ok"] is False
    assert report["ready"] is False


def test_missing_snapshot_between_healthy_rows_does_not_fill_the_day_gate(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "claude-a")
    path = _shadow_db(tmp_path, "claude-a.sqlite")
    settings = _gate_settings(tmp_path, folder, path)
    held = _Pos(coverage="none")
    step = 900_000
    count = 40
    for index in range(count):
        _agreeing_sample(folder, settings, NOW + index * step, held)
    empty = tmp_path / "claude-a-missing"
    empty.mkdir()
    outage = _gate_settings(tmp_path, empty, path)
    last = NOW + (count - 1) * step
    for day in range(1, 8):
        observe_account_shadow(
            _conn(),
            now_ms=last + day * 86_400_000,
            positions=(),
            watch_ready=True,
            settings=outage,
        )
    flat = _folder(tmp_path, "claude-a-flat")
    flat_stamp = last + 7 * 86_400_000 + step
    _save_at(flat, flat_stamp, position_rows=[], open_order_rows=[], algo_order_rows=[])
    observe_account_shadow(
        _conn(),
        now_ms=flat_stamp,
        positions=(),
        watch_ready=True,
        settings=_gate_settings(tmp_path, flat, path),
    )
    db = sqlite3.connect(path)
    try:
        report = shadow_summary(db, settings)
    finally:
        db.close()
    flags = _run_flags(path)
    assert any(row[0] == "missing_file" and row[3] == 0 for row in flags)
    assert flags[-1][0] == "ok"
    assert flags[-1][1] == 0
    assert flags[-1][3] == 1
    assert report["agreement_ok"] is True
    assert report["days"] < 7
    assert report["ready"] is False


def test_watch_not_ready_rows_do_not_fill_the_day_gate(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "claude-b")
    path = _shadow_db(tmp_path, "claude-b.sqlite")
    settings = _gate_settings(tmp_path, folder, path)
    held = _Pos(coverage="none")
    step = 900_000
    count = 40
    for index in range(count):
        _agreeing_sample(folder, settings, NOW + index * step, held)
    last = NOW + (count - 1) * step
    for day in range(1, 8):
        stamp = last + day * 86_400_000
        _save_at(
            folder,
            stamp,
            position_rows=[_position(updateTime=stamp)],
            open_order_rows=[],
            algo_order_rows=[],
        )
        observe_account_shadow(
            _conn(),
            now_ms=stamp,
            positions=(held,),
            watch_ready=False,
            settings=settings,
        )
    db = sqlite3.connect(path)
    try:
        report = shadow_summary(db, settings)
    finally:
        db.close()
    flags = _run_flags(path)
    assert flags[-1][0] == "watch_not_ready"
    assert flags[-1][3] == 1
    assert report["days"] < 7
    assert report["ready"] is False

    dense = _shadow_db(tmp_path, "claude-b-dense.sqlite")
    stored = sqlite3.connect(dense)
    stored.execute(
        """
        CREATE TABLE jarvise_account_snapshot_shadow (
            id INTEGER PRIMARY KEY,
            observed_at_ms INTEGER NOT NULL,
            reason TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT '',
            open_count INTEGER NOT NULL DEFAULT 0,
            agree_count INTEGER NOT NULL DEFAULT 0,
            danger INTEGER NOT NULL DEFAULT 0,
            unknown_assist_stops INTEGER NOT NULL DEFAULT 0,
            close_all_reduce_only_rows INTEGER NOT NULL DEFAULT 0,
            snapshot_loaded INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    hour = 3_600_000
    for index in range(36):
        stored.execute(
            """
            INSERT INTO jarvise_account_snapshot_shadow (
                observed_at_ms, reason, symbol, open_count, agree_count, snapshot_loaded
            ) VALUES (?, 'ok', '', 1, 1, 1)
            """,
            (NOW + index * step,),
        )
    origin = NOW + 35 * step
    for index in range(1, 7 * 24 + 1):
        stored.execute(
            """
            INSERT INTO jarvise_account_snapshot_shadow (
                observed_at_ms, reason, symbol, open_count, agree_count, snapshot_loaded
            ) VALUES (?, 'watch_not_ready', '', 0, 0, 1)
            """,
            (origin + index * hour,),
        )
    stored.commit()
    dense_settings = _settings(
        ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S=3600,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN=500,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS=7,
        ACCOUNT_SNAPSHOT_AGREE_MIN=0.99,
    )
    try:
        dense_report = shadow_summary(stored, dense_settings)
    finally:
        stored.close()
    assert dense_report["position_minutes"] >= 525
    assert dense_report["days"] < 7
    assert dense_report["ready"] is False


def test_seven_healthy_days_are_ready(tmp_path: Path) -> None:
    path = _shadow_db(tmp_path, "seven.sqlite")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE jarvise_account_snapshot_shadow (
            id INTEGER PRIMARY KEY,
            observed_at_ms INTEGER NOT NULL,
            reason TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT '',
            open_count INTEGER NOT NULL DEFAULT 0,
            agree_count INTEGER NOT NULL DEFAULT 0,
            danger INTEGER NOT NULL DEFAULT 0,
            unknown_assist_stops INTEGER NOT NULL DEFAULT 0,
            close_all_reduce_only_rows INTEGER NOT NULL DEFAULT 0,
            snapshot_loaded INTEGER NOT NULL DEFAULT 0,
            snapshot_fresh INTEGER NOT NULL DEFAULT 0,
            position_set_lag INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    hour = 3_600_000
    for index in range(7 * 24 + 1):
        db.execute(
            """
            INSERT INTO jarvise_account_snapshot_shadow (
                observed_at_ms, reason, symbol, open_count, agree_count, danger,
                unknown_assist_stops, snapshot_loaded, snapshot_fresh
            ) VALUES (?, 'ok', '', 1, 1, 0, 0, 1, 1)
            """,
            (NOW + index * hour,),
        )
    db.commit()
    settings = _settings(
        ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S=3600,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN=500,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS=7,
        ACCOUNT_SNAPSHOT_AGREE_MIN=0.99,
        ACCOUNT_SNAPSHOT_DANGER_TOLERANCE=0,
    )
    try:
        report = shadow_summary(db, settings)
    finally:
        db.close()
    assert report["days"] == 7
    assert report["position_minutes"] == 7 * 24 * 60
    assert report["agreement"] == 1
    assert report["ready"] is True


def test_old_incomplete_snapshot_raises_stale_and_does_not_recover(tmp_path: Path) -> None:
    from jarvise_trader.account_snapshot import ACCOUNT_SNAPSHOT_NAME, refresh_body_sha256

    folder = _folder(tmp_path, "old-incomplete")
    _save(folder)
    write_account_marker(
        build_unusable_marker("key_unsafe", written_at_ms=NOW),
        folder,
        settings=_settings(),
    )
    path = _shadow_db(tmp_path, "old-incomplete.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
    )
    sent: list[str] = []
    observe_account_shadow(_conn(), now_ms=NOW, watch_ready=False, send=_deliver(sent), settings=settings)
    marker = folder / "account_snapshot.marker.json"
    marker.unlink()
    generated = NOW - 121_000
    _save_at(
        folder,
        generated,
        position_rows=[_position(updateTime=generated)],
        open_order_rows=[],
        algo_order_rows=[],
    )
    document = folder / ACCOUNT_SNAPSHOT_NAME
    payload = json.loads(document.read_text(encoding="utf-8"))
    payload["order_sections_present"] = False
    refresh_body_sha256(payload)
    document.write_text(json.dumps(payload), encoding="utf-8")
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 1_000,
        positions=(_Pos(),),
        watch_ready=True,
        send=_deliver(sent),
        settings=settings,
    )
    assert sent == ["account_snapshot key_unsafe"]
    assert _alert_row(path)[2] is None
    assert _alert_row(path)[3] == 1
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 300_000,
        positions=(_Pos(),),
        watch_ready=True,
        send=_deliver(sent),
        settings=settings,
    )
    assert sent == ["account_snapshot key_unsafe", "account_snapshot stale"]
    assert _alert_row(path)[2] is None
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 301_000,
        positions=(_Pos(),),
        watch_ready=True,
        send=_deliver(sent),
        settings=settings,
    )
    assert "account_snapshot recovered" not in sent
    assert _runs(path)[-1][0] == "incomplete"


def test_gapped_candles_withhold_atr_and_label_thin(tmp_path: Path) -> None:
    from jarvise_assist.account_shadow import _local_coverage_market
    from jarvise_ingest.db import open_db
    from jarvise_trader.account_snapshot import load_and_assess
    from jarvise_trader.portfolio import coverage_label
    from jarvise_trader.risk_guard import gated_coverage_inputs
    from jarvise_trader.sources import INTERVAL_MS, bars_required

    ledger = open_db(tmp_path / "ledger.db")
    catalog = _settings()
    symbol = "BTCUSDT"
    for interval in ("1d", "4h", "1h"):
        step = INTERVAL_MS[interval]
        count = bars_required(interval, catalog)
        fresh_open = NOW - step
        old_last = fresh_open - 10 * step
        first = old_last - (count - 1) * step
        rows = [
            (symbol, first + index * step, interval, 100.0, 101.0, 99.0, 100.0, 1.0, 1.0)
            for index in range(count)
        ]
        rows.append((symbol, fresh_open, interval, 100.0, 101.0, 99.0, 100.0, 1.0, 4.0))
        ledger.executemany(
            """
            INSERT INTO market_technicals (
                symbol, timestamp, timeframe, open, high, low, close, volume, atr_14
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    ledger.commit()
    folder = _folder(tmp_path, "gapped")
    _save_at(
        folder,
        NOW,
        position_rows=[_position(updateTime=NOW)],
        open_order_rows=[_stop(stopPrice="49000", origQty="0.01")],
    )
    path = _shadow_db(tmp_path, "gapped.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
    )
    market, views = _local_coverage_market(ledger, (_Pos(),), settings, NOW, None)
    assert market is not None
    frame = next(item for item in market.series if item.interval == "1h")
    assert frame.complete is False
    atrs, ticks = gated_coverage_inputs(market, views, settings, NOW, None)
    assert atrs == {}
    use = load_and_assess(folder, settings, NOW, atrs, ticks)
    assert coverage_label(use.load.context.positions[0], settings, atrs.get(symbol)) == "thin"
    observe_account_shadow(
        ledger,
        now_ms=NOW,
        positions=(_Pos(),),
        coverage_by_symbol={"BTCUSDT": "full"},
        watch_ready=True,
        settings=settings,
    )
    row = _runs(path)[0]
    assert row[0] == "ok"
    assert row[1:4] == (1, 0, 0)
    names = [item[0] for item in ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert "jarvise_account_snapshot_shadow" not in names


def test_snapshot_published_during_the_market_read_is_not_future_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist import account_shadow as shadow

    folder = _folder(tmp_path, "during-read")
    path = _shadow_db(tmp_path, "during-read.sqlite")
    phase = {"read": False}

    def _sample() -> int:
        return NOW + 5_000 if phase["read"] else NOW

    real = shadow._local_coverage_market

    def _during(*args: object, **kwargs: object) -> object:
        phase["read"] = True
        _save_at(folder, NOW + 1, position_rows=[], open_order_rows=[], algo_order_rows=[])
        return real(*args, **kwargs)

    monkeypatch.setattr(shadow, "_local_coverage_market", _during)
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(),),
        watch_ready=True,
        settings=_shadow_settings(
            tmp_path,
            folder,
            ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
            ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
        ),
        snapshot_now_ms=_sample,
    )
    assert phase["read"] is True
    assert _runs(path)[0][0] != "future_written"


def test_position_set_lag_is_not_dangerous(tmp_path: Path) -> None:
    older = _folder(tmp_path, "lag-older")
    _save_at(older, NOW, position_rows=[], open_order_rows=[], algo_order_rows=[])
    older_path = _shadow_db(tmp_path, "lag-older.sqlite")
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 10_000,
        positions=(_Pos(update_time_ms=NOW + 5_000),),
        watch_ready=True,
        settings=_shadow_settings(
            tmp_path,
            older,
            ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(older_path),
            ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
        ),
    )
    older_row = _runs(older_path)[0]
    assert older_row[0] == "ok"
    assert older_row[3] == 0
    assert older_row[2] == 0
    older_reasons = _detail_reasons(older_path)
    assert "position_set" in older_reasons
    assert "position_set_lag" in older_reasons
    assert "danger_sizeable" not in older_reasons

    covered = _book(tmp_path)
    covered_path = _shadow_db(tmp_path, "lag-newer.sqlite")
    market, view = _fresh_view()
    observe_account_shadow(
        _conn(),
        now_ms=NOW - 10_000,
        positions=(_Pos(coverage="none", update_time_ms=NOW - 20_000),),
        coverage_by_symbol={"BTCUSDT": "none"},
        watch_ready=True,
        settings=_shadow_settings(
            tmp_path,
            covered,
            ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(covered_path),
            ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
        ),
        market=market,
        views=(view,),
        snapshot_now_ms=lambda: NOW,
    )
    newer_row = _runs(covered_path)[0]
    assert newer_row[3:6] == (0, 0, 0)
    assert newer_row[2] == 0
    newer_reasons = _detail_reasons(covered_path)
    assert "position_set_lag" in newer_reasons
    assert "danger_covered" not in newer_reasons
    assert "coverage" in newer_reasons

    danger = _folder(tmp_path, "lag-danger")
    _save_at(danger, NOW, position_rows=[], open_order_rows=[], algo_order_rows=[])
    danger_path = _shadow_db(tmp_path, "lag-danger.sqlite")
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        positions=(_Pos(update_time_ms=NOW - 60_000),),
        watch_ready=True,
        settings=_shadow_settings(
            tmp_path,
            danger,
            ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(danger_path),
            ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
        ),
    )
    danger_row = _runs(danger_path)[0]
    assert danger_row[3:6] == (1, 0, 1)
    danger_reasons = _detail_reasons(danger_path)
    assert "danger_sizeable" in danger_reasons
    assert "position_set_lag" not in danger_reasons
    assert "position_set" in danger_reasons


def _fresh_flags(path: Path) -> list[tuple[Any, ...]]:
    db = sqlite3.connect(path)
    try:
        return db.execute(
            """
            SELECT reason, snapshot_loaded, snapshot_fresh, position_set_lag
            FROM jarvise_account_snapshot_shadow
            WHERE symbol=''
            ORDER BY observed_at_ms, id
            """
        ).fetchall()
    finally:
        db.close()


def _report(path: Path, settings: Any) -> dict[str, object]:
    db = sqlite3.connect(path)
    try:
        return shadow_summary(db, settings)
    finally:
        db.close()


def test_stale_file_left_by_a_dead_writer_does_not_fill_the_day_gate(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "dead-writer")
    path = _shadow_db(tmp_path, "dead-writer.sqlite")
    settings = _gate_settings(tmp_path, folder, path)
    held = _Pos(coverage="none")
    step = 900_000
    count = 40
    for index in range(count):
        _agreeing_sample(folder, settings, NOW + index * step, held)
    last = NOW + (count - 1) * step
    healthy = _fresh_flags(path)
    assert {row[2] for row in healthy} == {1}
    for index in range(1, 7 * 96 + 1):
        observe_account_shadow(
            _conn(),
            now_ms=last + index * step,
            positions=(held,),
            coverage_by_symbol={"BTCUSDT": "none"},
            watch_ready=True,
            settings=settings,
        )
    flags = _fresh_flags(path)
    assert len(flags) == count + 7 * 96
    assert all(row[1] == 1 and row[2] == 0 for row in flags[count:])
    report = _report(path, settings)
    assert report["position_minutes_ok"] is True
    assert report["agreement_ok"] is True
    assert report["danger_ok"] is True
    assert report["days"] < 1
    assert report["days_ok"] is False
    assert report["ready"] is False


def test_seven_fresh_days_from_the_consumer_are_ready(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "fresh-week")
    path = _shadow_db(tmp_path, "fresh-week.sqlite")
    settings = _gate_settings(tmp_path, folder, path)
    held = _Pos(coverage="none")
    step = 900_000
    for index in range(7 * 96 + 1):
        _agreeing_sample(folder, settings, NOW + index * step, held)
    flags = _fresh_flags(path)
    assert {row[2] for row in flags} == {1}
    report = _report(path, settings)
    assert report["days"] == 7
    assert report["days_ok"] is True
    assert report["ready"] is True


def test_old_shadow_file_without_the_fresh_column_still_reads_as_not_fresh(tmp_path: Path) -> None:
    hour = 3_600_000
    settings = _settings(
        ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S=3600,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN=500,
        ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS=7,
        ACCOUNT_SNAPSHOT_AGREE_MIN=0.99,
    )
    for name, extra in (("loaded", ", snapshot_loaded INTEGER NOT NULL DEFAULT 0"), ("plain", "")):
        path = _shadow_db(tmp_path, f"old-{name}.sqlite")
        db = sqlite3.connect(path)
        db.execute(
            f"""
            CREATE TABLE jarvise_account_snapshot_shadow (
                id INTEGER PRIMARY KEY,
                observed_at_ms INTEGER NOT NULL,
                reason TEXT NOT NULL,
                symbol TEXT NOT NULL DEFAULT '',
                open_count INTEGER NOT NULL DEFAULT 0,
                agree_count INTEGER NOT NULL DEFAULT 0,
                danger INTEGER NOT NULL DEFAULT 0,
                unknown_assist_stops INTEGER NOT NULL DEFAULT 0,
                close_all_reduce_only_rows INTEGER NOT NULL DEFAULT 0
                {extra}
            )
            """
        )
        for index in range(7 * 24 + 1):
            if name == "loaded":
                db.execute(
                    """
                    INSERT INTO jarvise_account_snapshot_shadow (
                        observed_at_ms, reason, symbol, open_count, agree_count, snapshot_loaded
                    ) VALUES (?, 'ok', '', 1, 1, 1)
                    """,
                    (NOW + index * hour,),
                )
            else:
                db.execute(
                    """
                    INSERT INTO jarvise_account_snapshot_shadow (
                        observed_at_ms, reason, symbol, open_count, agree_count
                    ) VALUES (?, 'ok', '', 1, 1)
                    """,
                    (NOW + index * hour,),
                )
        db.commit()
        try:
            report = shadow_summary(db, settings)
        finally:
            db.close()
        assert report["position_minutes"] == 7 * 24 * 60
        assert report["days"] == 0
        assert report["position_set_lag"] == 0
        assert report["ready"] is False


def test_observe_adds_the_new_columns_to_an_old_shadow_file(tmp_path: Path) -> None:
    folder = _book(tmp_path, "migrate")
    path = _shadow_db(tmp_path, "migrate.sqlite")
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE jarvise_account_snapshot_shadow (
            id INTEGER PRIMARY KEY,
            observed_at_ms INTEGER NOT NULL,
            reason TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT '',
            open_count INTEGER NOT NULL DEFAULT 0,
            agree_count INTEGER NOT NULL DEFAULT 0,
            danger INTEGER NOT NULL DEFAULT 0,
            danger_covered INTEGER NOT NULL DEFAULT 0,
            danger_sizeable INTEGER NOT NULL DEFAULT 0,
            exchange_mismatch INTEGER NOT NULL DEFAULT 0,
            unknown_assist_stops INTEGER NOT NULL DEFAULT 0,
            pause_active INTEGER NOT NULL DEFAULT 0,
            pause_reason TEXT NOT NULL DEFAULT '',
            x4_mode TEXT NOT NULL DEFAULT 'unset',
            close_all_reduce_only_rows INTEGER NOT NULL DEFAULT 0,
            snapshot_loaded INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    db.execute(
        """
        INSERT INTO jarvise_account_snapshot_shadow (observed_at_ms, reason, snapshot_loaded)
        VALUES (?, 'ok', 1)
        """,
        (NOW - 1_000,),
    )
    db.commit()
    db.close()
    observe_account_shadow(
        _conn(),
        now_ms=NOW,
        watch_ready=False,
        settings=_shadow_settings(tmp_path, folder, ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path)),
    )
    flags = _fresh_flags(path)
    assert flags[0] == ("ok", 1, 0, 0)
    assert len(flags) == 2


def test_fetch_time_decides_whether_a_newer_snapshot_is_position_set_lag(tmp_path: Path) -> None:
    def _watch_only(name: str, fetched: int | None) -> Path:
        folder = _folder(tmp_path, name)
        _save_at(folder, NOW, position_rows=[], open_order_rows=[], algo_order_rows=[])
        path = _shadow_db(tmp_path, f"{name}.sqlite")
        observe_account_shadow(
            _conn(),
            now_ms=NOW - 10_000,
            fetched_ms=fetched,
            positions=(_Pos(update_time_ms=NOW - 60_000),),
            watch_ready=True,
            settings=_shadow_settings(
                tmp_path,
                folder,
                ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
                ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
            ),
            snapshot_now_ms=lambda: NOW + 2_000,
        )
        return path

    after_row = _watch_only("fetch-after-snapshot", NOW + 1_000)
    assert _runs(after_row)[0][3:6] == (1, 0, 1)
    after_reasons = _detail_reasons(after_row)
    assert "danger_sizeable" in after_reasons
    assert "position_set_lag" not in after_reasons
    assert _fresh_flags(after_row)[0][3] == 0

    before_row = _watch_only("fetch-before-snapshot", NOW - 5_000)
    assert _runs(before_row)[0][3:6] == (0, 0, 0)
    before_reasons = _detail_reasons(before_row)
    assert "position_set_lag" in before_reasons
    assert "danger_sizeable" not in before_reasons
    assert _fresh_flags(before_row)[0][3] == 1

    missing = _watch_only("fetch-missing", None)
    assert "position_set_lag" in _detail_reasons(missing)


def test_position_closing_between_the_two_reads_is_lag_not_danger(tmp_path: Path) -> None:
    def _watch_only(name: str, positions_fetched: int | None) -> Path:
        folder = _folder(tmp_path, name)
        _save_at(folder, NOW, position_rows=[], open_order_rows=[], algo_order_rows=[])
        path = _shadow_db(tmp_path, f"{name}.sqlite")
        observe_account_shadow(
            _conn(),
            now_ms=NOW - 10_000,
            fetched_ms=NOW + 1_000,
            positions_fetched_ms=positions_fetched,
            positions=(_Pos(update_time_ms=NOW - 60_000),),
            watch_ready=True,
            settings=_shadow_settings(
                tmp_path,
                folder,
                ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
                ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
            ),
            snapshot_now_ms=lambda: NOW + 2_000,
        )
        return path

    closed = _watch_only("closed-between-reads", NOW - 500)
    assert _runs(closed)[0][3:6] == (0, 0, 0)
    closed_reasons = _detail_reasons(closed)
    assert "position_set_lag" in closed_reasons
    assert "danger_sizeable" not in closed_reasons

    still_open = _watch_only("positions-read-after-snapshot", NOW + 500)
    assert _runs(still_open)[0][3:6] == (1, 0, 1)
    assert "danger_sizeable" in _detail_reasons(still_open)

    unknown = _watch_only("positions-read-time-missing", None)
    assert _runs(unknown)[0][3:6] == (1, 0, 1)


def test_watch_records_the_fetch_time_after_the_exchange_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_assist import FakeFutures

    from jarvise_assist.watch import run_assist_watch
    from jarvise_ingest.db import open_db

    conn = open_db(tmp_path / "fetch-ledger.db")
    seen: list[dict[str, object]] = []

    def _capture(*_args: object, **kwargs: object) -> None:
        seen.append(dict(kwargs))

    monkeypatch.setattr("jarvise_assist.account_shadow.observe_account_shadow", _capture)
    clock = {"t": NOW + 100}
    monkeypatch.setattr("jarvise_assist.watch.now_ms", lambda: clock["t"])

    class _Timed(FakeFutures):
        def position_risk(self, *, symbol: str | None = None) -> Any:
            found = super().position_risk(symbol=symbol)
            clock["t"] = NOW + 200
            return found

        def all_open_orders(self) -> list[Any]:
            clock["t"] = NOW + 300
            return []

    def _send(_text: str, reply_markup: dict[str, object] | None = None) -> bool:
        return True

    run_assist_watch(conn, futures=_Timed(positions=[]), now_ms_value=NOW, send=_send)
    assert seen[-1]["now_ms"] == NOW
    assert seen[-1]["positions_fetched_ms"] == NOW + 200
    assert seen[-1]["fetched_ms"] == NOW + 300


def test_position_set_lag_is_summed_and_printed_without_changing_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path, "lag-sum")
    _save_at(folder, NOW, position_rows=[], open_order_rows=[], algo_order_rows=[])
    path = _shadow_db(tmp_path, "lag-sum.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS=2000,
    )
    for index in range(3):
        observe_account_shadow(
            _conn(),
            now_ms=NOW + 10_000 + index * 1_000,
            positions=(_Pos(update_time_ms=NOW + 5_000),),
            watch_ready=True,
            settings=settings,
        )
    flags = _fresh_flags(path)
    assert [row[3] for row in flags] == [1, 1, 1]
    report = _report(path, settings)
    assert report["position_set_lag"] == 3
    assert report["dangerous"] == 0
    assert report["danger_ok"] is True
    copy = _shadow_db(tmp_path, "lag-sum-baseline.sqlite")
    copy.write_bytes(path.read_bytes())
    db = sqlite3.connect(copy)
    try:
        db.execute("UPDATE jarvise_account_snapshot_shadow SET position_set_lag=0")
        db.commit()
        baseline = shadow_summary(db, settings)
    finally:
        db.close()
    assert baseline["position_set_lag"] == 0
    for key, value in report.items():
        if key != "position_set_lag":
            assert baseline[key] == value
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_SHADOW_DB_PATH", str(path))
    from jarvise.cli import assist_account_shadow_summary

    assist_account_shadow_summary()
    printed = json.loads(capsys.readouterr().out)
    assert printed["position_set_lag"] == 3
    assert printed["dangerous"] == 0


def _first_seen(path: Path) -> Any:
    db = sqlite3.connect(path)
    try:
        return db.execute(
            "SELECT first_seen_ms FROM jarvise_account_snapshot_shadow_alert WHERE id=1"
        ).fetchone()
    finally:
        db.close()


def test_unreadable_alert_row_sends_nothing_and_keeps_the_stored_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path, "alert-unreadable")
    _save(folder)
    write_account_marker(
        build_unusable_marker("key_unsafe", written_at_ms=NOW),
        folder,
        settings=_settings(),
    )
    path = _shadow_db(tmp_path, "alert-unreadable.sqlite")
    settings = _shadow_settings(
        tmp_path,
        folder,
        ACCOUNT_SNAPSHOT_SHADOW_DB_PATH=str(path),
        ACCOUNT_SNAPSHOT_ALERTS_ON=True,
    )
    sent: list[str] = []
    observe_account_shadow(_conn(), now_ms=NOW, watch_ready=False, send=_deliver(sent), settings=settings)
    assert sent == ["account_snapshot key_unsafe"]
    before = _alert_row(path)
    assert before[1] == NOW
    before_seen = _first_seen(path)
    runs_before = len(_fresh_flags(path))

    real_connect = sqlite3.connect
    broken = {"on": True}

    class _Locked(sqlite3.Connection):
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
            if broken["on"] and "FROM jarvise_account_snapshot_shadow_alert" in sql:
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args, **kwargs)

    def _connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        return real_connect(*args, factory=_Locked, **kwargs)

    later = NOW + 10 * 86_400_000
    monkeypatch.setattr(sqlite3, "connect", _connect)
    observe_account_shadow(_conn(), now_ms=later, watch_ready=False, send=_deliver(sent), settings=settings)
    broken["on"] = False
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    assert sent == ["account_snapshot key_unsafe"]
    assert _alert_row(path) == before
    assert _first_seen(path) == before_seen
    assert len(_fresh_flags(path)) == runs_before + 1

    observe_account_shadow(
        _conn(), now_ms=later + 1_000, watch_ready=False, send=_deliver(sent), settings=settings
    )
    assert len(sent) == 2
    assert sent[1].startswith("account_snapshot key_unsafe")
    assert _alert_row(path)[1] == later + 1_000


def test_shadow_source_imports_no_order_path_or_quickfeed() -> None:
    path = ROOT / "src" / "jarvise_assist" / "account_shadow.py"
    text = path.read_text(encoding="utf-8")
    banned_names = {
        "JARVISE_LIVE_TRADING",
        "JARVISE_QUICK_EXECUTE",
        "JARVISE_ASSIST_REDUCE",
        "JARVISE_ASSIST_CANCEL_OWNER",
        "callback_data",
        "build_trade_client",
        "quickfeed",
    }
    for name in banned_names:
        assert name not in text
    banned_modules = {"jarvise_assist.execute", "jarvise_assist.quickfeed", "redis"}
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in banned_modules:
            raise AssertionError(node.module)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in banned_modules or alias.name == "redis":
                    raise AssertionError(alias.name)
        if isinstance(node, ast.Attribute) and node.attr.lower() in {"post", "put", "delete"}:
            raise AssertionError(node.attr)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for name in list(env):
        if name.startswith("BINANCE_"):
            del env[name]
    script = (
        "import sys\n"
        "import jarvise_assist.account_shadow\n"
        "banned = [name for name in sys.modules if 'quickfeed' in name"
        " or name.startswith('jarvise_assist.execute') or name == 'redis'"
        " or name.startswith('redis.')]\n"
        "raise SystemExit(0 if banned == [] else 1)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
