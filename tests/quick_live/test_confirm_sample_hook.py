"""D11 confirm hook inside the real Quick ey: confirm path. No socket.

The hook never changes the confirm result or the orders, whether sampling is
off, on, or the hook's own machinery fails.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.test_assist_quick_execute_a1 import (
    RecordingTrade,
    _daytime_ms,
    _insert_quoted_card,
    _quick_preview,
    _seed_quick_settings,
    _seed_settings,
)

from jarvise_assist.quick_live import sampler as sampler_mod
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.store import insert_exec_intent
from jarvise_ingest.db import open_db


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)
    import threading

    monkeypatch.setattr(sampler_mod, "_CONFIRM_SLOT", threading.BoundedSemaphore(1))
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "on")
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )


def _confirm(tmp_path: Path, name: str, *, sampling: bool) -> tuple[dict[str, Any], RecordingTrade]:
    from jarvise_assist.execute import handle_exec_callback

    conn = open_db(tmp_path / f"{name}.db")
    try:
        _seed_settings(conn)
        _seed_quick_settings(conn)
        ts = _daytime_ms()
        if sampling:
            assert set_inert_override(conn, "quick_spread_sampling_on", "on", ts).ok
        card = _insert_quoted_card(conn, side="long", now_ms_value=ts, qty=0.2)
        preview = _quick_preview(side="long", qty="0.2", card_id=card, loss_at_stop="0.2")
        iid = insert_exec_intent(
            conn,
            kind="entry",
            symbol="BTCUSDT",
            side="long",
            preview=preview,
            created_at_ms=ts,
            expires_at_ms=ts + 30_000,
        )
        trade = RecordingTrade(mark=Decimal("100"), fill_qty=Decimal("0.2"))
        out = handle_exec_callback(
            conn,
            f"ey:{iid}",
            send=lambda *_a, **_k: True,
            answer=lambda *_a, **_k: None,
            edit=lambda *_a, **_k: None,
            trade=trade,
            now_ms_value=ts + 1_000,
        )
        return out, trade
    finally:
        conn.close()


def _calls(trade: RecordingTrade) -> list[str]:
    return [call[0] for call in trade.calls]


def test_off_starts_no_worker_and_confirm_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned: list[Callable[[], None]] = []
    monkeypatch.setattr(sampler_mod, "_spawn_daemon", spawned.append)
    baseline, base_trade = _confirm(tmp_path, "off", sampling=False)
    assert baseline.get("ok") is True
    assert spawned == []
    assert "market_order" in _calls(base_trade)


def test_on_starts_one_worker_and_confirm_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned: list[Callable[[], None]] = []
    monkeypatch.setattr(sampler_mod, "_spawn_daemon", spawned.append)
    off, off_trade = _confirm(tmp_path, "a", sampling=False)
    on, on_trade = _confirm(tmp_path, "b", sampling=True)
    assert len(spawned) == 1
    assert on.get("ok") is True and off.get("ok") is True
    assert _calls(on_trade) == _calls(off_trade)


def test_hook_failure_never_changes_the_confirm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_work: Callable[[], None]) -> None:
        raise RuntimeError("thread start failed")

    monkeypatch.setattr(sampler_mod, "_spawn_daemon", boom)
    out, trade = _confirm(tmp_path, "boom", sampling=True)
    assert out.get("ok") is True
    assert _calls(trade).count("market_order") == 1

    def bad_setting(_conn: object) -> bool:
        raise RuntimeError("setting")

    monkeypatch.setattr(sampler_mod, "sampling_on", bad_setting)
    out2, trade2 = _confirm(tmp_path, "boom2", sampling=True)
    assert out2.get("ok") is True
    assert _calls(trade2).count("market_order") == 1
