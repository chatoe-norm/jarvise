"""Main night hold follows NIGHT_HOLD_ENABLED. Off is the catalog default."""

from __future__ import annotations

import inspect
import logging
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures, _ms_bangkok, _seed_analysis

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.journal import _send_pending, journal_on_close
from jarvise_assist.signals import _night_hold_env, is_night_hold, run_assist_morning, run_assist_signals
from jarvise_assist.store import advice_already_sent, insert_watch_advice, list_held_signals, write_settings
from jarvise_assist.watch import flush_held_watch_advice, run_assist_watch
from jarvise_ingest.db import open_db
from jarvise_trader.settings import _enforce_night_window, load_trader_settings, settings_catalog

_NIGHT_ENV = (
    "HERMES_NIGHT_HOLD_ENABLED",
    "HERMES_NIGHT_START",
    "HERMES_NIGHT_END",
    "HERMES_NIGHT_HOLD_MAX_MINUTES",
)
_BATCH = 8 * 60 + 20
_DAY = 1440


def _at(hour: int, minute: int, *, day: int = 27) -> int:
    return _ms_bangkok(2026, 10, day, hour, minute)


def _seed_doge(conn: Any, ts: int, *, invalidation: float = 0.0835) -> FakeFutures:
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=invalidation,
        ts=ts - 60_000,
    )
    return FakeFutures(
        balance=Decimal("1000"),
        marks={"DOGEUSDT": Decimal("0.0800")},
        steps={"DOGEUSDT": Decimal("1")},
    )


def _signal_statuses(conn: Any) -> list[str]:
    return [str(row[0]) for row in conn.execute("SELECT status FROM assist_signal").fetchall()]


def _keep(bucket: list[str]) -> Any:
    def capture(text: str) -> bool:
        bucket.append(text)
        return True

    return capture


def _markup_capture(bucket: list[dict[str, Any]]) -> Any:
    def capture(text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        bucket.append({"text": text, "reply_markup": reply_markup})
        return True

    return capture


def test_default_off_at_the_old_boundaries() -> None:
    for hour, minute in ((23, 30), (0, 0), (3, 0), (7, 29), (7, 30), (8, 20), (12, 0)):
        day = 26 if hour == 23 else 27
        assert is_night_hold(now_ms=_at(hour, minute, day=day)) is False


def test_on_defaults_match_the_old_formula(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    midnight = _ms_bangkok(2026, 10, 27, 0, 0)
    for minute in range(_DAY):
        held = is_night_hold(now_ms=midnight + minute * 60_000)
        old = minute >= 23 * 60 + 30 or minute < 7 * 60 + 30
        assert held is old, minute


def test_max_1439_keeps_a_window_the_default_max_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    monkeypatch.setenv("HERMES_NIGHT_HOLD_MAX_MINUTES", "1439")
    monkeypatch.setenv("HERMES_NIGHT_START", "08:21")
    monkeypatch.setenv("HERMES_NIGHT_END", "08:20")
    assert is_night_hold(now_ms=_at(8, 19)) is True
    assert is_night_hold(now_ms=_at(8, 20)) is False
    monkeypatch.delenv("HERMES_NIGHT_HOLD_MAX_MINUTES", raising=False)
    assert is_night_hold(now_ms=_at(8, 19)) is False
    assert is_night_hold(now_ms=_at(23, 30, day=26)) is True
    assert is_night_hold(now_ms=_at(7, 29)) is True
    assert is_night_hold(now_ms=_at(7, 30)) is False


@pytest.mark.parametrize(
    ("start", "end", "inside_at", "before_start", "exclusive_end"),
    [
        ("01:00", "02:00", (1, 59, 27), (0, 59, 27), (2, 0, 27)),
        ("22:00", "01:00", (0, 30, 27), (21, 59, 26), (1, 0, 27)),
    ],
)
def test_custom_windows(
    monkeypatch: pytest.MonkeyPatch,
    start: str,
    end: str,
    inside_at: tuple[int, int, int],
    before_start: tuple[int, int, int],
    exclusive_end: tuple[int, int, int],
) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    monkeypatch.setenv("HERMES_NIGHT_START", start)
    monkeypatch.setenv("HERMES_NIGHT_END", end)

    def at(point: tuple[int, int, int]) -> int:
        return _at(point[0], point[1], day=point[2])

    assert is_night_hold(now_ms=at(inside_at)) is True
    assert is_night_hold(now_ms=at(before_start)) is False
    assert is_night_hold(now_ms=at(exclusive_end)) is False
    assert is_night_hold(now_ms=_at(8, 20)) is False


def test_empty_window_holds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    monkeypatch.setenv("HERMES_NIGHT_START", "03:00")
    monkeypatch.setenv("HERMES_NIGHT_END", "03:00")
    assert is_night_hold(now_ms=_at(3, 0)) is False
    assert is_night_hold(now_ms=_at(23, 30, day=26)) is False


@pytest.mark.parametrize(
    "env",
    [
        {"HERMES_NIGHT_END": "09:00"},
        {"HERMES_NIGHT_START": "08:00", "HERMES_NIGHT_END": "07:00"},
        {"HERMES_NIGHT_START": "08:30", "HERMES_NIGHT_END": "08:00"},
    ],
)
def test_rejected_window_uses_the_default_clocks(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert is_night_hold(now_ms=_at(23, 30, day=26)) is True
    assert is_night_hold(now_ms=_at(7, 29)) is True
    assert is_night_hold(now_ms=_at(7, 30)) is False
    assert is_night_hold(now_ms=_at(8, 20)) is False


def test_signals_at_2345_follow_the_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    for switch, expect_held in (("false", False), ("true", True)):
        monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", switch)
        conn = open_db(tmp_path / f"sig-{switch}.db")
        write_settings(conn, enabled=True)
        fake = _seed_doge(conn, night)
        sent: list[dict[str, Any]] = []
        payload = run_assist_signals(conn, futures=fake, now_ms_value=night, send=_markup_capture(sent))
        assert payload["night_hold"] is expect_held
        if expect_held:
            assert sent == []
            assert _signal_statuses(conn) == ["held"]
        else:
            assert sent
            assert _signal_statuses(conn) == ["sent"]
            assert any(data.startswith("ec:") for data in _callbacks(sent))
        conn.close()


def _doge_position(entry_ts: int) -> FuturesPosition:
    return FuturesPosition(
        symbol="DOGEUSDT",
        position_side="BOTH",
        position_amt=Decimal("-100"),
        entry_price=Decimal("0.1673"),
        mark_price=Decimal("0.164"),
        update_time_ms=entry_ts,
    )


def _doge_futures(entry_ts: int) -> FakeFutures:
    return FakeFutures(
        positions=[_doge_position(entry_ts)],
        orders=[
            {
                "symbol": "DOGEUSDT",
                "side": "BUY",
                "type": "STOP_MARKET",
                "reduceOnly": True,
                "stopPrice": "0.1748",
                "origQty": "100",
                "clientAlgoId": "owner-stop",
            }
        ],
        ticks={"DOGEUSDT": Decimal("0.0001")},
        steps={"DOGEUSDT": Decimal("1")},
        marks={"DOGEUSDT": Decimal("0.164")},
    )


def _seed_move(conn: Any, entry_ts: int) -> None:
    from tests.test_assist_execute import _seed_move_stop_watch

    _seed_move_stop_watch(
        conn,
        entry_ts=entry_ts,
        entry="0.1673",
        initial_stop="0.1748",
        best_low=0.16355,
    )


def _button_labels(sent: list[dict[str, Any]]) -> list[str]:
    return [
        button["text"]
        for row in sent
        if row["reply_markup"]
        for line in row["reply_markup"]["inline_keyboard"]
        for button in line
    ]


def _callbacks(sent: list[dict[str, Any]]) -> list[str]:
    return [
        str(button["callback_data"])
        for row in sent
        if row.get("reply_markup")
        for line in row["reply_markup"]["inline_keyboard"]
        for button in line
    ]


def test_watch_night_off_sends_advice_and_live_buttons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "false")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "watch-off.db")
    ts = _ms_bangkok(2026, 11, 14, 23, 40)
    entry_ts = ts - 2 * 3_600_000
    _seed_move(conn, entry_ts)
    sent: list[dict[str, Any]] = []

    def capture(text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        sent.append({"text": text, "reply_markup": reply_markup})
        return True

    payload = run_assist_watch(conn, futures=_doge_futures(entry_ts), now_ms_value=ts, send=capture)
    assert payload["night_hold"] is False
    assert sent
    assert "✅ เลื่อน → 0.1670" in _button_labels(sent)
    advice = conn.execute("SELECT kind, status FROM assist_watch_advice WHERE symbol='DOGEUSDT'").fetchall()
    assert [(str(row[0]), str(row[1])) for row in advice] == [("move_stop", "sent")]
    conn.close()


def test_watch_night_on_holds_and_skips_live_buttons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "watch-on.db")
    ts = _ms_bangkok(2026, 11, 14, 23, 40)
    entry_ts = ts - 2 * 3_600_000
    _seed_move(conn, entry_ts)
    sent: list[dict[str, Any]] = []
    payload = run_assist_watch(
        conn,
        futures=_doge_futures(entry_ts),
        now_ms_value=ts,
        send=lambda text, reply_markup=None: sent.append(text) or True,
    )
    assert payload["night_hold"] is True
    assert sent == []
    advice = conn.execute("SELECT kind, status FROM assist_watch_advice WHERE symbol='DOGEUSDT'").fetchall()
    assert [(str(row[0]), str(row[1])) for row in advice] == [("move_stop", "held")]
    assert conn.execute("SELECT COUNT(*) FROM assist_exec_intent").fetchone()[0] == 0
    conn.close()


def test_watch_night_off_sends_live_exit_button(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "false")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "watch-exit-off.db")
    ts = _ms_bangkok(2026, 11, 14, 23, 40)
    entry_ts = ts - 2 * 3_600_000
    _seed_move(conn, entry_ts)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="flat",
        confidence=0.9,
        invalidation=None,
        ts=ts - 60_000,
    )
    sent: list[dict[str, Any]] = []
    payload = run_assist_watch(
        conn, futures=_doge_futures(entry_ts), now_ms_value=ts, send=_markup_capture(sent)
    )
    assert payload["night_hold"] is False
    assert any(data.startswith("xx:") for data in _callbacks(sent))
    advice = conn.execute(
        "SELECT status FROM assist_watch_advice WHERE symbol='DOGEUSDT' AND kind='exit'"
    ).fetchall()
    assert [str(row[0]) for row in advice] == ["sent"]
    assert conn.execute("SELECT COUNT(*) FROM assist_exec_intent WHERE kind='exit'").fetchone()[0] >= 1
    conn.close()


def test_watch_night_on_holds_exit_without_buttons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "watch-exit-on.db")
    ts = _ms_bangkok(2026, 11, 14, 23, 40)
    entry_ts = ts - 2 * 3_600_000
    _seed_move(conn, entry_ts)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="flat",
        confidence=0.9,
        invalidation=None,
        ts=ts - 60_000,
    )
    sent: list[dict[str, Any]] = []
    payload = run_assist_watch(
        conn, futures=_doge_futures(entry_ts), now_ms_value=ts, send=_markup_capture(sent)
    )
    assert payload["night_hold"] is True
    assert sent == []
    advice = conn.execute(
        "SELECT status FROM assist_watch_advice WHERE symbol='DOGEUSDT' AND kind='exit'"
    ).fetchall()
    assert [str(row[0]) for row in advice] == ["held"]
    assert conn.execute("SELECT COUNT(*) FROM assist_exec_intent WHERE kind='exit'").fetchone()[0] == 0
    conn.close()


def test_progress_alert_follows_the_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_assist_progress import _capture, _progress, _r_mark, _seed_stop, _watch

    night = _ms_bangkok(2026, 11, 13, 23, 30)
    entry_ms = night - 2 * 3_600_000
    for switch, expect_alert in (("false", True), ("true", False)):
        monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", switch)
        conn = open_db(tmp_path / f"prog-{switch}.db")
        _seed_stop(conn, night)
        sent, send = _capture()
        payload = _watch(conn, mark=_r_mark("0.5"), now=night, entry_ms=entry_ms, send=send)
        assert payload["night_hold"] is (not expect_alert)
        assert bool(_progress(sent)) is expect_alert
        conn.close()


def _hold_journal_card(conn: Any, night: int) -> None:
    from tests.test_assist_journal import _noop_sync, _trade, _watch

    _watch(conn, closed_at_ms=night, entry_time_ms=night - 60_000, symbol="ADAUSDT", side="long")
    _trade(
        conn,
        entry_order_id="ada-night",
        symbol="ADAUSDT",
        side="long",
        entry_time_ms=night - 60_000,
        exit_time_ms=night,
        signal_id="sig1",
    )
    sent: list[str] = []

    def send(text: str, *, reply_markup: dict[str, Any] | None = None) -> int:
        sent.append(text)
        return 1

    held = journal_on_close(
        conn,
        [("ADAUSDT", "BOTH")],
        futures=None,
        now_ms_value=night,
        send=send,
        sync_fn=_noop_sync,
    )
    assert held["sent"] == []
    assert sent == []


def test_send_pending_on_returns_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "journal-on.db")
    night = _ms_bangkok(2026, 11, 6, 23, 30)
    _hold_journal_card(conn, night)
    sent: list[str] = []
    ids = _send_pending(conn, lambda text, **_k: sent.append(text) or 1, now_ms=night)
    assert ids == []
    assert sent == []
    conn.close()


def test_send_pending_off_sends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    conn = open_db(tmp_path / "journal-off.db")
    night = _ms_bangkok(2026, 11, 6, 23, 30)
    _hold_journal_card(conn, night)
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "false")
    sent: list[str] = []
    ids = _send_pending(conn, lambda text, **_k: sent.append(text) or 1, now_ms=night)
    assert ids == ["ada-night"]
    assert sent
    conn.close()


@pytest.mark.parametrize(
    ("switch", "night_end"),
    [("false", None), ("true", None), ("true", "08:20")],
)
def test_morning_releases_held_main_signals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
    night_end: str | None,
) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    label = switch if night_end is None else f"{switch}-end"
    conn = open_db(tmp_path / f"morning-{label}.db")
    night = _ms_bangkok(2026, 10, 26, 23, 45)
    fake = _seed_doge(conn, night)
    run_assist_signals(conn, futures=fake, now_ms_value=night, send=lambda _text: True)
    assert [row["status"] for row in list_held_signals(conn)] == ["held"]
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", switch)
    if night_end is not None:
        monkeypatch.setenv("HERMES_NIGHT_END", night_end)
    morning = _ms_bangkok(2026, 10, 27, 8, 20)
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0830,
        ts=morning - 60_000,
    )
    fake.marks["DOGEUSDT"] = Decimal("0.0795")
    sent: list[str] = []
    payload = run_assist_morning(conn, futures=fake, now_ms_value=morning, send=_keep(sent))
    assert payload["ok"] is True
    assert payload["sent"]
    assert sent
    assert list_held_signals(conn) == []
    if night_end == "08:20":
        assert is_night_hold(now_ms=_ms_bangkok(2026, 10, 27, 8, 19)) is True
    assert is_night_hold(now_ms=morning) is False
    conn.close()


def test_morning_batch_source_does_not_consult_night_hold() -> None:
    from jarvise.jobs import run_assist_morning_job

    for fn in (run_assist_morning, flush_held_watch_advice):
        src = inspect.getsource(fn)
        assert "is_night_hold" not in src
        assert "NIGHT_" not in src
    job = inspect.getsource(run_assist_morning_job)
    assert "is_night_hold" not in job
    assert "NIGHT_" not in job
    assert job.index("run_assist_morning(") < job.index("run_partner_audit_job")


def test_paused_morning_returns_before_the_watch_flush(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "paused.db")
    morning = _ms_bangkok(2026, 10, 27, 8, 20)
    write_settings(conn, paused_until_ms=morning + 3_600_000, pause_reason="streak")
    insert_watch_advice(
        conn,
        symbol="DOGEUSDT",
        position_side="BOTH",
        kind="move_stop",
        reason="trail",
        level=0.16,
        approx_r=0.4,
        status="held",
        created_at_ms=morning - 60_000,
    )
    payload = run_assist_morning(conn, futures=FakeFutures(), now_ms_value=morning, send=lambda _text: True)
    assert payload["skipped"] == "streak_pause"
    assert "watch_advice" not in payload
    status = conn.execute("SELECT status FROM assist_watch_advice").fetchone()[0]
    assert status == "held"
    conn.close()


def test_turning_the_switch_off_keeps_held_advice_until_the_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "dedupe.db")
    ts = _ms_bangkok(2026, 11, 14, 23, 40)
    entry_ts = ts - 2 * 3_600_000
    _seed_move(conn, entry_ts)
    futures = _doge_futures(entry_ts)
    first: list[str] = []
    run_assist_watch(
        conn,
        futures=futures,
        now_ms_value=ts,
        send=lambda text, reply_markup=None: first.append(text) or True,
    )
    assert first == []
    row = conn.execute(
        "SELECT symbol, position_side, kind, reason, level, status FROM assist_watch_advice"
    ).fetchone()
    assert row[5] == "held"
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "false")
    second: list[str] = []
    run_assist_watch(
        conn,
        futures=futures,
        now_ms_value=ts + 60_000,
        send=lambda text, reply_markup=None: second.append(text) or True,
    )
    assert second == []
    assert advice_already_sent(
        conn,
        symbol=str(row[0]),
        position_side=str(row[1]),
        kind=str(row[2]),
        reason=str(row[3]),
        level=float(row[4]),
        since_ms=entry_ts,
    )
    assert conn.execute("SELECT COUNT(*) FROM assist_watch_advice WHERE status='held'").fetchone()[0] == 1
    flushed: list[str] = []
    morning = _ms_bangkok(2026, 11, 15, 8, 20)
    result = flush_held_watch_advice(
        conn,
        futures=futures,
        now_ms_value=morning,
        send=lambda text, reply_markup=None: flushed.append(text) or True,
    )
    assert result["sent"]
    assert flushed
    assert conn.execute("SELECT status FROM assist_watch_advice").fetchone()[0] == "sent"
    conn.close()


def test_failed_send_under_off_still_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "false")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "fail-send.db")
    ts = _ms_bangkok(2026, 11, 14, 23, 40)
    entry_ts = ts - 2 * 3_600_000
    _seed_move(conn, entry_ts)
    attempts: list[str] = []

    def capture(text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        attempts.append(text)
        return False

    run_assist_watch(conn, futures=_doge_futures(entry_ts), now_ms_value=ts, send=capture)
    assert attempts
    advice = conn.execute("SELECT kind, status FROM assist_watch_advice WHERE symbol='DOGEUSDT'").fetchall()
    assert [(str(row[0]), str(row[1])) for row in advice] == [("move_stop", "held")]
    conn.close()


def test_helper_reads_only_the_four_names(monkeypatch: pytest.MonkeyPatch) -> None:
    src = inspect.getsource(_night_hold_env)
    found = set(re.findall(r'"([A-Z][A-Z0-9_]*)"', src))
    assert found == set(_NIGHT_ENV)
    body = inspect.getsource(is_night_hold)
    assert "account_shadow" not in body
    assert "JARVISE_" not in body
    assert "BINANCE_" not in body
    seen: dict[str, str] = {}
    real = load_trader_settings

    def capture(env: dict[str, str], *, quiet: bool = False) -> Any:
        seen.clear()
        seen.update(env)
        return real(env, quiet=quiet)

    monkeypatch.setattr("jarvise_trader.settings.load_trader_settings", capture)
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    monkeypatch.setenv("HERMES_NIGHT_START", "22:00")
    monkeypatch.setenv("HERMES_NIGHT_END", "06:00")
    monkeypatch.setenv("HERMES_NIGHT_HOLD_MAX_MINUTES", "720")
    monkeypatch.setenv("HERMES_LLM_ON", "true")
    monkeypatch.setenv("JARVISE_LIVE_TRADING", "true")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "live")
    monkeypatch.setenv("BINANCE_API_KEY", "not-a-real-key")
    assert is_night_hold(now_ms=_at(23, 0, day=26)) is True
    assert set(seen) == set(_NIGHT_ENV)


def test_unreadable_settings_are_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError("HERMES_NIGHT_HOLD_ENABLED=secret-value")

    monkeypatch.setattr("jarvise_trader.settings.load_trader_settings", boom)
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    with caplog.at_level(logging.WARNING, logger="jarvise_assist.signals"):
        assert is_night_hold(now_ms=_at(23, 30, day=26)) is False
    assert "secret-value" not in caplog.text
    assert "unreadable" in caplog.text
    assert "RuntimeError" in caplog.text


def _minutes(clock: str) -> int:
    hour, minute = clock.split(":")
    return int(hour) * 60 + int(minute)


def _duration(start: int, end: int) -> int:
    if start > end:
        return (_DAY - start) + end
    return end - start


def _inside(minute: int, start: int, end: int) -> bool:
    if start > end:
        return minute >= start or minute < end
    return start <= minute < end


def _sample_clocks() -> list[str]:
    minutes = set(range(0, _DAY, 5))
    minutes.update(
        [0, 59, 60, 419, 420, 449, 450, 479, 480, 499, 500, 501, 539, 540, 719, 720, 721, 1199, 1410, 1439]
    )
    return [f"{minute // 60:02d}:{minute % 60:02d}" for minute in sorted(minutes)]


def test_enforce_night_window_property() -> None:
    """Resolved windows obey R-A, R-B, and R-C, and a second call changes nothing."""
    by_key = {spec.key: spec for spec in settings_catalog()}
    clocks = _sample_clocks()
    maxima = (59, 60, 300, 479, 480, 720, 1439)
    previous = logging.root.manager.disable
    logging.disable(logging.WARNING)
    try:
        for start in clocks:
            for end in clocks:
                for maximum in maxima:
                    resolved = {
                        "NIGHT_START": start,
                        "NIGHT_END": end,
                        "NIGHT_HOLD_MAX_MINUTES": maximum,
                        "NIGHT_HOLD_ENABLED": True,
                    }
                    _enforce_night_window(resolved, by_key)
                    start_m = _minutes(start)
                    end_m = _minutes(end)
                    violated = (
                        end_m > _BATCH
                        or (start_m > end_m and start_m <= _BATCH)
                        or _duration(start_m, end_m) > maximum
                    )
                    if violated:
                        assert resolved["NIGHT_START"] == "23:30", (start, end, maximum)
                        assert resolved["NIGHT_END"] == "07:30", (start, end, maximum)
                        expect_max = 720 if 480 > maximum else maximum
                        assert resolved["NIGHT_HOLD_MAX_MINUTES"] == expect_max
                    else:
                        assert resolved["NIGHT_START"] == start
                        assert resolved["NIGHT_END"] == end
                        assert resolved["NIGHT_HOLD_MAX_MINUTES"] == maximum
                    assert resolved["NIGHT_HOLD_ENABLED"] is True
                    out_start = _minutes(str(resolved["NIGHT_START"]))
                    out_end = _minutes(str(resolved["NIGHT_END"]))
                    out_max = int(resolved["NIGHT_HOLD_MAX_MINUTES"])  # type: ignore[arg-type]
                    assert out_end <= _BATCH
                    assert not (out_start > out_end and out_start <= _BATCH)
                    assert _duration(out_start, out_end) <= out_max
                    assert _inside(_BATCH, out_start, out_end) is False
                    again = dict(resolved)
                    _enforce_night_window(again, by_key)
                    assert again == resolved
    finally:
        logging.disable(previous)


def test_unparseable_clock_resets_then_stabilizes(caplog: pytest.LogCaptureFixture) -> None:
    by_key = {spec.key: spec for spec in settings_catalog()}
    resolved: dict[str, object] = {
        "NIGHT_START": "nope",
        "NIGHT_END": "07:30",
        "NIGHT_HOLD_MAX_MINUTES": 60,
        "NIGHT_HOLD_ENABLED": False,
    }
    with caplog.at_level(logging.WARNING, logger="jarvise_trader.settings"):
        _enforce_night_window(resolved, by_key)
    assert resolved["NIGHT_START"] == "23:30"
    assert resolved["NIGHT_END"] == "07:30"
    assert resolved["NIGHT_HOLD_MAX_MINUTES"] == 60
    assert resolved["NIGHT_HOLD_ENABLED"] is False
    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "reason=bad_window_state" in warnings[0]
    assert "nope" not in warnings[0]
    assert "rejected" not in warnings[0]
    caplog.clear()
    _enforce_night_window(resolved, by_key)
    assert resolved["NIGHT_HOLD_MAX_MINUTES"] == 720
    again = dict(resolved)
    _enforce_night_window(again, by_key)
    assert again == resolved
