"""Alert claim, repeat, queue, and soft-fail. No socket and no Telegram."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect

from jarvise_assist.quick_live.alerts import Alerter, alert_key
from jarvise_assist.quick_live.repo import set_inert_override

pytestmark = pytest.mark.usefixtures("_no_socket")

_NOW = 1_000_000


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _send_to(sink: list[str]):
    def send(text: str) -> int:
        sink.append(text)
        return 1

    return send


def test_dedup_repeat_generation_and_deleted_row(tmp_path: Path) -> None:
    conn = connect(tmp_path, "alerts.db")
    sent: list[str] = []
    alerter = Alerter(_send_to(sent))
    try:
        assert alerter.try_send(
            conn, kind="unprotected", symbol="BTCUSDT", intent="intent-1", generation=1, now_ms=_NOW
        )
        assert (
            alerter.try_send(
                conn, kind="unprotected", symbol="BTCUSDT", intent="intent-1", generation=1, now_ms=_NOW + 1
            )
            is False
        )
        assert len(sent) == 1
        assert "ลองใหม่" not in sent[0]
        later = _NOW + 5 * 60_000
        assert alerter.try_send(
            conn, kind="unprotected", symbol="BTCUSDT", intent="intent-1", generation=1, now_ms=later
        )
        assert len(sent) == 2
        assert alerter.try_send(
            conn, kind="unprotected", symbol="BTCUSDT", intent="intent-1", generation=2, now_ms=later
        )
        assert len(sent) == 3
        conn.execute(
            "DELETE FROM assist_quick_alert_state WHERE alert_key LIKE 'unprotected:BTCUSDT:intent-1:1'"
        )
        conn.commit()
        restarted = Alerter(_send_to(sent))
        assert restarted.try_send(
            conn, kind="unprotected", symbol="BTCUSDT", intent="intent-1", generation=1, now_ms=later
        )
        assert len(sent) == 4
    finally:
        conn.close()


def test_success_blocks_a_new_alerter_until_the_window(tmp_path: Path) -> None:
    conn = connect(tmp_path, "restart.db")
    sent: list[str] = []
    try:
        assert Alerter(_send_to(sent)).try_send(
            conn, kind="unknown", symbol="ETHUSDT", intent="-", generation=0, now_ms=_NOW
        )
        again: list[str] = []
        assert (
            Alerter(_send_to(again)).try_send(
                conn, kind="unknown", symbol="ETHUSDT", intent="-", generation=0, now_ms=_NOW + 1
            )
            is False
        )
        assert again == []
    finally:
        conn.close()


def test_soft_fail_releases_the_claim_and_a_new_alerter_can_send(tmp_path: Path) -> None:
    conn = connect(tmp_path, "soft.db")
    try:
        failed = Alerter(lambda _text: None)
        assert (
            failed.try_send(conn, kind="reader_failing", symbol="-", intent="-", generation=0, now_ms=_NOW)
            is False
        )
        row = conn.execute(
            "SELECT claim_ms, last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
            ("reader_failing:-:-:0",),
        ).fetchone()
        assert row is not None
        assert row["claim_ms"] is None
        assert row["last_sent_ms"] is None
        sent: list[str] = []
        assert Alerter(_send_to(sent)).try_send(
            conn, kind="reader_failing", symbol="-", intent="-", generation=0, now_ms=_NOW
        )
        assert len(sent) == 1
        stored = conn.execute(
            "SELECT claim_ms, last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
            ("reader_failing:-:-:0",),
        ).fetchone()
        assert stored["claim_ms"] is None
        assert stored["last_sent_ms"] == _NOW
    finally:
        conn.close()


def test_queue_drops_the_oldest(tmp_path: Path) -> None:
    conn = connect(tmp_path, "queue.db")
    try:
        assert set_inert_override(conn, "quick_alert_queue_max", 10, _NOW).ok
        alerter = Alerter(lambda _text: None)
        for index in range(11):
            alerter.try_send(
                conn,
                kind="rate_ban",
                symbol=str(index),
                intent="-",
                generation=0,
                now_ms=_NOW,
            )
        assert alerter.dropped == 1
        assert len(alerter._queue) == 10
    finally:
        conn.close()


def test_equity_prefix_is_refused() -> None:
    with pytest.raises(ValueError, match="alert_key"):
        alert_key("equity_sample", "BTCUSDT", "-", 0)


def test_unreadable_repeat_returns_without_raising(tmp_path: Path) -> None:
    conn = connect(tmp_path, "bad.db")
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES ('quick_alert_repeat_min', 'nope', 'test', ?)
            """,
            (_NOW,),
        )
        conn.commit()
        sent: list[str] = []
        assert (
            Alerter(_send_to(sent)).try_send(
                conn, kind="settings", symbol="-", intent="-", generation=0, now_ms=_NOW
            )
            is False
        )
        assert sent == []
    finally:
        conn.close()


def test_send_is_text_only(tmp_path: Path) -> None:
    conn = connect(tmp_path, "plain.db")
    seen: list[tuple[object, ...]] = []

    def send(text: str) -> int:
        seen.append((text,))
        return 3

    try:
        assert Alerter(send).try_send(
            conn, kind="crossed", symbol="BTCUSDT", intent="intent-1", generation=0, now_ms=_NOW
        )
        assert len(seen) == 1
        assert len(seen[0]) == 1
    finally:
        conn.close()


def test_deferred_send_waits_for_flush_and_keeps_a_failed_key(tmp_path: Path) -> None:
    conn = connect(tmp_path, "flush.db")
    sent: list[str] = []
    calls = {"n": 0}

    def send(text: str, timeout_s: float = 3) -> int | None:
        del timeout_s
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        sent.append(text)
        return 4

    alerter = Alerter(send)
    try:
        assert (
            alerter.try_send(
                conn,
                kind="unprotected",
                symbol="BTCUSDT",
                intent="-",
                generation=1,
                now_ms=_NOW,
                defer=True,
            )
            is False
        )
        assert sent == []
        assert alerter.flush(conn, _NOW) == 1
        assert sent == []
        assert alerter.flush(conn, _NOW) == 0
        assert sent == ["Quick BTCUSDT ไม่มี stop ครอบ"]
    finally:
        conn.close()


def test_default_sender_uses_the_timeout_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_assist.quick_live import alerts as alerts_mod
    from jarvise_assist.quick_live import transport as transport_mod

    conn = connect(tmp_path, "timeout.db")
    seen: list[float] = []

    class _Client:
        def __init__(self, timeout: float | None = None) -> None:
            seen.append(0 if timeout is None else float(timeout))

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(transport_mod.httpx, "Client", _Client)
    monkeypatch.setattr(alerts_mod, "send_message", lambda text, client=None: 9)
    try:
        assert Alerter().try_send(
            conn, kind="crossed", symbol="BTCUSDT", intent="-", generation=0, now_ms=_NOW
        )
        assert seen == [3.0]
    finally:
        conn.close()
