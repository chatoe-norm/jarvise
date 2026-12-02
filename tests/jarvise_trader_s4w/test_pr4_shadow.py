"""PR-4 shadow consumer. No network, no keys, no main-ledger writes."""

from __future__ import annotations

import ast
import json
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
    def __init__(self, *, coverage: str = "full") -> None:
        self.symbol = "BTCUSDT"
        self.side = "long"
        self.qty = Decimal("0.01")
        self.position_side = "BOTH"
        self.coverage = coverage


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
            close_all_reduce_only_rows INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    day = 86_400_000
    db.execute(
        """
        INSERT INTO jarvise_account_snapshot_shadow (
            observed_at_ms, reason, symbol, open_count, agree_count, danger, unknown_assist_stops
        ) VALUES (?, 'ok', '', 1, 1, 0, 0)
        """,
        (NOW,),
    )
    db.execute(
        """
        INSERT INTO jarvise_account_snapshot_shadow (
            observed_at_ms, reason, symbol, open_count, agree_count
        ) VALUES (?, 'ok', '', 0, 0)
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
    assert report["days"] == 1
    assert report["ready"] is True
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
    assert _alert_row(path)[1] is None
    late["on"] = False
    observe_account_shadow(
        _conn(),
        now_ms=NOW + 1_000,
        watch_ready=False,
        send=_send,
        settings=settings,
        clock=_clock,
    )
    assert sent == ["account_snapshot key_unsafe", "account_snapshot key_unsafe"]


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
    assert report["days"] == 0.375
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
