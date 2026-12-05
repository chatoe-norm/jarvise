"""Quick clock gates are retired.

There is no Quick cutoff cron job. The only clock hook was watch calling
maybe_send_cutoff_alerts; that hook is removed. A refusal with reason
"paused" is the 08:20 loss-pause (or streak / week-loss), not a clock gate.
These tests seed no loss-pause.
"""

from __future__ import annotations

import importlib
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures, _ms_bangkok
from tests.test_assist_quick_card import _happy_fake
from tests.test_assist_quick_execute_a1 import (
    RecordingTrade,
    _FuturesRead,
    _insert_quoted_card,
    _seed_quick_settings,
    _seed_settings,
)
from tests.test_assist_quick_execute_a1_round2 import _ey_env, _insert_ready_intent
from tests.test_assist_quick_m1a1_round1 import _flow_to_quoted, _run_qk

from jarvise_assist.execute import handle_exec_callback
from jarvise_assist.futures import FuturesKeyUnsafeError, FuturesPermissionError
from jarvise_assist.quick import summarize_quick
from jarvise_assist.quick_card import handle_quick_text
from jarvise_assist.quick_config import get_quick_config, reset_quick_config, set_quick_config
from jarvise_assist.quick_config_ui import (
    handle_quick_config_text,
    parse_quick_config_command,
    render_group,
    render_history,
)
from jarvise_assist.quick_execute import pause_blocks_bot
from jarvise_assist.quick_m1a1 import handle_quick_draft_text, handle_quick_trade_callback
from jarvise_assist.quick_tags import quick_symbols
from jarvise_assist.signals import is_night_hold
from jarvise_assist.watch import run_assist_watch
from jarvise_ingest.db import open_db

# 23:45 is inside the old 23:30–07:30 window and past the old 23:30 entry cutoff.
# 00:30 is inside that window. 23:29 and 00:00 are the old cutoff edges.
T_2345 = _ms_bangkok(2026, 11, 23, 23, 45)
T_2329 = _ms_bangkok(2026, 11, 23, 23, 29)
T_0030 = _ms_bangkok(2026, 11, 24, 0, 30)
T_0000 = _ms_bangkok(2026, 11, 24, 0, 0)

_CLOCKS = (
    ("23:45", T_2345),
    ("00:30", T_0030),
    ("23:29", T_2329),
    ("00:00", T_0000),
)
_CLOCK_REASONS = frozenset({"night", "cutoff_block"})
_CLOCK_COPY = ("ใกล้ cutoff", "ช่วงคืนของบอท", "ช่วงตัดรอบ", "หลัง 23:30")
_RETIRED_KEYS = ("quick_night_start", "quick_night_end", "quick_auto_be_time")
_BANNED_SRC = (
    "quick_night_",
    "quick_auto_be_time",
    "in_quick_bot_night",
    "in_entry_block",
    "cutoff_block",
    "maybe_send_cutoff_alerts",
    "e_cutoff_block",
    "quick_cutoff",
)


def _no_clock_copy(blob: str) -> None:
    for piece in _CLOCK_COPY:
        assert piece not in blob


def _insert_trade(
    conn: Any,
    *,
    tid: str = "t1",
    rid: str = "r1",
    sym: str = "BTCUSDT",
    side: str = "long",
    entry_time_ms: int,
    updated_at_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_trade (
            id, registration_id, symbol, side, status, entry_time_ms,
            updated_at_ms, cutoff_notice_day
        ) VALUES (?, ?, ?, ?, 'open', ?, ?, NULL)
        """,
        (tid, rid, sym, side, entry_time_ms, updated_at_ms),
    )
    conn.commit()


def _insert_reg(conn: Any, *, expires_at_ms: int, created_at_ms: int) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_registration (
            id, symbol, side, planned_entry, planned_stop, qty,
            created_at_ms, expires_at_ms, status, updated_at_ms, cutoff_notice_day
        ) VALUES ('reg1', 'ETHUSDT', 'short', 100, 90, 0.01, ?, ?, 'open', ?, NULL)
        """,
        (created_at_ms, expires_at_ms, created_at_ms),
    )
    conn.commit()


def _notice_days(conn: Any) -> list[str | None]:
    rows = conn.execute(
        """
        SELECT cutoff_notice_day FROM assist_quick_trade
        UNION ALL
        SELECT cutoff_notice_day FROM assist_quick_registration
        """
    ).fetchall()
    return [r[0] for r in rows]


@pytest.mark.parametrize(("label", "when"), _CLOCKS, ids=[c[0] for c in _CLOCKS])
def test_quick_clock_does_not_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str, when: int
) -> None:
    """Entry, preview, registration, card, settings, watch, and confirm ignore the clock.

    Auto-assist coverage is ``qk:ex`` (``_handle_qk_ex``). Confirm is ``ey:`` with a
    frozen preview that still carries the removed night keys.
    """
    _ey_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    # Main night hold stays (switch on). Quick must not borrow it.
    monkeypatch.setenv("HERMES_NIGHT_HOLD_ENABLED", "true")
    assert is_night_hold(now_ms=when) is (label != "23:29")

    conn = open_db(tmp_path / "sweep.db")
    _seed_settings(conn)
    _seed_quick_settings(conn)
    assert pause_blocks_bot(conn, now_ms=when) is False

    group_text, group_kb = render_group(conn, "time", now_ms=when)
    group_blob = group_text + str(group_kb)
    assert "ttl" in group_text
    for token in ("nightstart", "nightend", "autobe", "quick_night_", "quick_auto_be_time"):
        assert token not in group_blob
    sent_cfg: list[str] = []
    parsed_settings = parse_quick_config_command("q settings")
    assert parsed_settings is not None
    handle_quick_config_text(
        conn,
        parsed_settings,
        send=lambda text, **_k: sent_cfg.append(text) or True,
        now_ms=when,
    )
    parsed_set = parse_quick_config_command("q set nightstart 23:30")
    assert parsed_set is not None
    handle_quick_config_text(
        conn,
        parsed_set,
        send=lambda text, **_k: sent_cfg.append(text) or True,
        now_ms=when,
    )
    cfg_blob = "\n".join(sent_cfg)
    _no_clock_copy(cfg_blob)
    assert "ไม่รู้จัก" in cfg_blob
    assert "nightstart" not in group_blob

    card_sent: list[str] = []
    card = handle_quick_text(
        conn,
        "q BTC short 0.4%",
        futures=_happy_fake(),
        send=lambda text, **_k: card_sent.append(text) or 1,
        now_ms=when,
    )
    assert card is not None
    assert card.get("reason") not in _CLOCK_REASONS
    assert card.get("ok") is True, card
    _no_clock_copy("\n".join(card_sent))

    fake = _happy_fake()
    cid = _flow_to_quoted(conn, fake, now_ms=when)
    _sent, _answers, reg_out, _edits = _run_qk(conn, f"qk:rg:{cid}", fake, now_ms=when)
    assert reg_out.get("reason") not in _CLOCK_REASONS
    assert (
        conn.execute("SELECT status FROM assist_quick_card WHERE id=?", (cid,)).fetchone()["status"]
        == "registered"
    )
    assert conn.execute("SELECT status FROM assist_quick_registration").fetchone()["status"] == "open"

    eth = _insert_quoted_card(conn, symbol="ETHUSDT", now_ms_value=when, qty=0.2, size_mode="risk")
    fut = _FuturesRead(mark=Decimal("100"), balance=Decimal("10000"))
    preview = handle_quick_trade_callback(
        conn,
        f"qk:ex:{eth}",
        futures=fut,
        send=lambda *_a, **_k: True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: True,
        now_ms=when,
        message={"message_id": 1, "chat": {"id": 42}},
    )
    assert preview.get("reason") not in _CLOCK_REASONS | {"off", "paused", "quote_expired", "disabled"}
    assert preview.get("ok") is True, preview

    iid, _ts, _card = _insert_ready_intent(
        conn,
        qty="0.2",
        ts=when,
        preview_extra={
            "cfg": {
                "quick_night_start": "23:30",
                "quick_night_end": "07:30",
                "quick_auto_be_time": "night",
            }
        },
    )
    trade = RecordingTrade(mark=Decimal("100"), fill_qty=Decimal("0.2"))
    confirm_sent: list[str] = []
    confirmed = handle_exec_callback(
        conn,
        f"ey:{iid}",
        send=lambda text, **_k: confirm_sent.append(str(text)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=when + 1_000,
    )
    assert confirmed.get("reason") not in _CLOCK_REASONS | {"cfg_changed", "disabled", "expired", "paused"}
    assert confirmed.get("ok") is True, confirmed
    _no_clock_copy("\n".join(confirm_sent))

    summary = summarize_quick(conn, until_ms=when + 1_000)
    assert isinstance(summary, dict)
    _no_clock_copy(str(summary))
    assert "SUIUSDT" in quick_symbols(conn)
    conn.close()

    watch_conn = open_db(tmp_path / "watch.db")
    _seed_settings(watch_conn)
    _insert_trade(watch_conn, entry_time_ms=when - 60_000, updated_at_ms=when)
    _insert_reg(watch_conn, expires_at_ms=when + 60_000, created_at_ms=when - 60_000)
    monkeypatch.setattr("jarvise_assist.watch.sync_quick_trades", lambda *_a, **_k: {})
    watch_sent: list[str] = []
    watched = run_assist_watch(
        watch_conn,
        futures=FakeFutures(),
        now_ms_value=when,
        send=lambda text, **_k: watch_sent.append(str(text)) or True,
    )
    assert watched.get("ok") is True, watched
    assert "quick_cutoff" not in watched
    _no_clock_copy("\n".join(watch_sent))
    assert _notice_days(watch_conn) == [None, None]
    watch_conn.close()


def test_src_has_no_quick_clock_runtime() -> None:
    root = Path(__file__).resolve().parents[1] / "src"
    hits: list[str] = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for token in _BANNED_SRC:
            if token in text:
                hits.append(f"{path.relative_to(root)}:{token}")
    assert hits == []
    with pytest.raises(ImportError):
        importlib.import_module("jarvise_assist.quick_cutoff")


def test_historical_night_config_rows_are_ignored(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "hist.db")
    _seed_settings(conn)
    for key, value in (
        ("quick_night_start", "23:30"),
        ("quick_night_end", "07:30"),
        ("quick_auto_be_time", "night"),
    ):
        conn.execute(
            "INSERT INTO assist_quick_config (key, value, updated_at_ms) VALUES (?, ?, 1)",
            (key, value),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_config_log (key, old_value, new_value, source, at_ms)
            VALUES (?, NULL, ?, 'legacy', 1)
            """,
            (key, value),
        )
    conn.commit()
    set_quick_config(conn, "quick_confirm_ttl_s", "90", source="t", now_ms=2)
    view = get_quick_config(conn)
    for key in _RETIRED_KEYS:
        assert key not in view.values
    history = render_history(conn)
    assert "ttl" in history
    for token in ("nightstart", "nightend", "autobe", *_RETIRED_KEYS):
        assert token not in history
    reset_quick_config(conn, "all", source="reset_all", now_ms=3)
    view = get_quick_config(conn)
    for key in _RETIRED_KEYS:
        assert key not in view.values
    assert view.values["quick_confirm_ttl_s"] == 30
    left = conn.execute(
        "SELECT key FROM assist_quick_config WHERE key IN ('quick_night_start', 'quick_night_end', 'quick_auto_be_time')"
    ).fetchall()
    assert {r[0] for r in left} == set(_RETIRED_KEYS)
    conn.close()


def _seed_open_quick(conn: Any, when: int) -> None:
    _seed_settings(conn)
    _insert_trade(conn, entry_time_ms=when - 120_000, updated_at_ms=when)
    _insert_reg(conn, expires_at_ms=when + 120_000, created_at_ms=when - 120_000)


def _watch(conn: Any, fake: Any, when: int) -> tuple[dict[str, Any], list[str]]:
    sent: list[str] = []
    out = run_assist_watch(
        conn,
        futures=fake,
        now_ms_value=when,
        send=lambda text, **_k: sent.append(str(text)) or True,
    )
    return out, sent


def test_watch_no_auth_has_no_cutoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = open_db(tmp_path / "na.db")
    _seed_open_quick(conn, T_2345)
    monkeypatch.setattr("jarvise_assist.watch.build_futures_client", lambda: None)
    out, sent = _watch(conn, None, T_2345)
    assert out.get("error") == "no_binance_auth"
    assert "quick_cutoff" not in out
    _no_clock_copy("\n".join(sent))
    assert _notice_days(conn) == [None, None]
    conn.close()


def test_watch_key_unsafe_permission_and_futures_down(tmp_path: Path) -> None:
    cases = (
        (FakeFutures(key_error=FuturesKeyUnsafeError("unsafe")), "key_unsafe"),
        (FakeFutures(permission_on_balance=FuturesPermissionError("code=-2015")), "permission_error"),
        (FakeFutures(read_error=RuntimeError("binance unreachable")), "futures_unavailable"),
    )
    for idx, (fake, error) in enumerate(cases):
        conn = open_db(tmp_path / f"early{idx}.db")
        _seed_open_quick(conn, T_2345)
        out, sent = _watch(conn, fake, T_2345)
        assert out.get("error") == error
        assert "quick_cutoff" not in out
        _no_clock_copy("\n".join(sent))
        assert _notice_days(conn) == [None, None]
        conn.close()


def test_watch_ensure_settings_and_client_build_raise_without_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = open_db(tmp_path / "es.db")
    _seed_open_quick(conn, T_2345)
    with monkeypatch.context() as patch:
        patch.setattr(
            "jarvise_assist.watch.ensure_settings",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("settings")),
        )
        with pytest.raises(RuntimeError, match="settings"):
            run_assist_watch(conn, futures=FakeFutures(), now_ms_value=T_2345, send=lambda *_a, **_k: True)
    assert _notice_days(conn) == [None, None]
    conn.close()

    conn = open_db(tmp_path / "br.db")
    _seed_open_quick(conn, T_2345)
    monkeypatch.setattr(
        "jarvise_assist.watch.build_futures_client",
        lambda: (_ for _ in ()).throw(FileNotFoundError("key")),
    )
    with pytest.raises(FileNotFoundError):
        run_assist_watch(conn, futures=None, now_ms_value=T_0000, send=lambda *_a, **_k: True)
    assert _notice_days(conn) == [None, None]
    conn.close()


def test_watch_key_probe_error_propagates_without_notice(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "ks.db")
    _seed_open_quick(conn, T_0030)
    fake = FakeFutures(key_error=RuntimeError("network"))
    with pytest.raises(RuntimeError, match="network"):
        run_assist_watch(conn, futures=fake, now_ms_value=T_0030, send=lambda *_a, **_k: True)
    assert _notice_days(conn) == [None, None]
    conn.close()


def test_watch_sync_failure_does_not_stop_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = open_db(tmp_path / "sr.db")
    _seed_open_quick(conn, T_2345)

    def boom(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise RuntimeError("sync fail")

    monkeypatch.setattr("jarvise_assist.watch.sync_quick_trades", boom)
    out, sent = _watch(conn, FakeFutures(), T_2345)
    assert out.get("ok") is True
    assert "quick_cutoff" not in out
    assert "actions" in out and "pause" in out
    _no_clock_copy("\n".join(sent))
    assert _notice_days(conn) == [None, None]
    conn.close()


def test_watch_auto_resume_failure_still_finishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = open_db(tmp_path / "ar.db")
    _seed_open_quick(conn, T_2329)

    def boom_resume(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("resume")

    monkeypatch.setattr("jarvise_assist.watch.maybe_auto_resume", boom_resume)
    monkeypatch.setattr("jarvise_assist.watch.sync_quick_trades", lambda *_a, **_k: {})
    out, sent = _watch(conn, FakeFutures(), T_2329)
    assert out.get("ok") is True
    assert "actions" in out and "pause" in out
    assert "quick_cutoff" not in out
    _no_clock_copy("\n".join(sent))
    assert _notice_days(conn) == [None, None]
    conn.close()


def test_draft_pct_range_still_rejected(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "rng.db")
    conn.execute(
        """
        INSERT INTO assist_quick_card (
            id, side, symbol, stop_kind, stop_value, status,
            created_at_ms, updated_at_ms, message_id
        ) VALUES ('dc3', 'long', 'BTCUSDT', 'pct', '0.5', 'pick_stop', ?, ?, 1)
        """,
        (T_2345, T_2345),
    )
    conn.commit()
    edits: list[str] = []
    out = handle_quick_draft_text(
        conn,
        "20%",
        futures=_happy_fake(),
        send=lambda *_a, **_k: 1,
        edit=lambda _mid, text, **_k: edits.append(text) or True,
        now_ms=T_2345,
    )
    assert out and out.get("rejected")
    assert edits and "ต้องมากกว่า 0" in edits[0]
    assert "cutoff" not in edits[0]
    row = conn.execute("SELECT stop_value FROM assist_quick_card WHERE id='dc3'").fetchone()
    assert row["stop_value"] == "0.5"
    conn.close()


def test_draft_garbage_returns_none(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "gar.db")
    conn.execute(
        """
        INSERT INTO assist_quick_card (
            id, side, symbol, stop_kind, stop_value, status,
            created_at_ms, updated_at_ms
        ) VALUES ('dc4', 'long', 'BTCUSDT', 'pct', '0.5', 'pick_stop', ?, ?)
        """,
        (T_0000, T_0000),
    )
    conn.commit()
    assert (
        handle_quick_draft_text(
            conn,
            "hello",
            futures=_happy_fake(),
            send=lambda *_a, **_k: 1,
            edit=lambda *_a, **_k: True,
            now_ms=T_0000,
        )
        is None
    )
    conn.close()
