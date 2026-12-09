"""Astra A01: a Main post-fill audit failure must never abandon stop placement.

Main now writes ``market_attempt`` before the send (fail closed) and treats audit
writes after the send as best-effort, the same as Quick. A later handler error
then leaves the intent ``unknown`` for recovery instead of ``failed``/``not_sent``.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist_quick_execute_a1 import RecordingTrade, _daytime_ms, _seed_settings  # noqa: E402

from jarvise_assist.execute import (
    MSG_BINANCE_NOT_SENT,
    MSG_OUTCOME_UNKNOWN,
    client_order_id,
    handle_exec_callback,
)
from jarvise_assist.store import get_exec_intent, insert_exec_intent, list_recoverable_exec_intents
from jarvise_ingest.db import open_db


def _main_env(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    import jarvise_assist.execute as ex

    monkeypatch.setattr(ex, "_stale_card_levels", lambda *_a, **_k: None)
    monkeypatch.setattr(ex, "_confirm_guards_entry", lambda *_a, **_k: None)
    released: list[str] = []
    monkeypatch.setattr(ex, "_release_shared", lambda _c, _i, reason: released.append(reason))
    return released


def _fail_steps(monkeypatch: pytest.MonkeyPatch, steps: set[str]) -> None:
    import jarvise_assist.execute as ex
    import jarvise_assist.store as store_mod

    orig_insert = store_mod.insert_exec_log

    def _flaky(conn2: Any, **kwargs: Any) -> None:
        if kwargs.get("step") in steps:
            raise RuntimeError(f"db down on {kwargs.get('step')}")
        return orig_insert(conn2, **kwargs)

    monkeypatch.setattr(store_mod, "insert_exec_log", _flaky)
    monkeypatch.setattr(ex, "insert_exec_log", _flaky)


def _main_ey(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> tuple[Any, str, RecordingTrade, list[str], int]:
    conn = open_db(tmp_path / f"{name}.db")
    _seed_settings(conn)
    ts = _daytime_ms()
    preview = {
        "qty": "0.05",
        "entry": "100",
        "stop": "99",
        "target": "101",
        "leverage": 2,
        "loss_at_stop": "0.05",
        "signal_id": f"sig_{name}",
    }
    iid = insert_exec_intent(
        conn,
        kind="entry",
        symbol="BTCUSDT",
        side="long",
        preview=preview,
        created_at_ms=ts,
        expires_at_ms=ts + 30_000,
    )
    trade = RecordingTrade(mark=Decimal("100"), fill_qty=Decimal("0.05"))
    return conn, iid, trade, [], ts


def _tap(conn: Any, iid: str, trade: RecordingTrade, sent: list[str], ts: int) -> dict[str, Any]:
    return handle_exec_callback(
        conn,
        f"ey:{iid}",
        send=lambda t, **_k: sent.append(str(t)) or True,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: None,
        trade=trade,
        now_ms_value=ts + 1_000,
    )


def _stops(trade: RecordingTrade) -> list[Any]:
    return [c for c in trade.calls if c[0] == "place_algo_stop" and c[1]["order_type"] == "STOP_MARKET"]


def test_a01_main_two_market_audit_failures_still_place_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra's chain: the market log and its error log both fail → the stop is still placed."""
    released = _main_env(monkeypatch)
    conn, iid, trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_chain")
    _fail_steps(monkeypatch, {"market"})
    _tap(conn, iid, trade, sent, ts)
    assert any(c[0] == "market_order" and not c[1].get("reduce_only") for c in trade.calls)
    stops = _stops(trade)
    assert len(stops) == 1 and stops[0][1]["reduce_only"] is True
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "done", intent
    assert released == ["done"]
    conn.close()


def test_a01_main_handler_error_after_send_stays_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every post-send audit write fails and the sequence raises → unknown, recoverable, held."""
    released = _main_env(monkeypatch)
    conn, iid, trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_raise")
    _fail_steps(monkeypatch, {"market", "stop", "tp", "market_query", "emergency_close"})
    import jarvise_assist.execute as ex

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("post-send sequence boom")

    monkeypatch.setattr(ex, "_place_and_verify_stop", _boom)
    out = _tap(conn, iid, trade, sent, ts)
    assert out.get("reason") == "handler_error"
    intent = get_exec_intent(conn, iid)
    assert intent is not None
    assert intent["status"] == "unknown", intent
    assert str(intent.get("result_text") or "") == MSG_OUTCOME_UNKNOWN
    assert iid in {str(row["id"]) for row in list_recoverable_exec_intents(conn)}
    assert released == []
    conn.close()


def test_a01_main_attempt_write_failure_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pre-send attempt write fails → no market order, failed, not sent."""
    released = _main_env(monkeypatch)
    conn, iid, trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_attempt")
    _fail_steps(monkeypatch, {"market_attempt"})
    _tap(conn, iid, trade, sent, ts)
    assert not any(c[0] == "market_order" for c in trade.calls)
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "failed"
    assert MSG_BINANCE_NOT_SENT in str(intent.get("result_text") or "")
    assert released == ["not_sent"]
    conn.close()


def test_a01_main_happy_path_writes_attempt_then_market(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _main_env(monkeypatch)
    conn, iid, trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_ok")
    _tap(conn, iid, trade, sent, ts)
    steps = [
        str(r["step"])
        for r in conn.execute("SELECT step FROM assist_exec_log WHERE intent_id=? ORDER BY id", (iid,))
    ]
    assert "market_attempt" in steps and "market" in steps
    assert steps.index("market_attempt") < steps.index("market")
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "done", intent
    assert len(_stops(trade)) == 1
    conn.close()


def _placement_log_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import jarvise_assist.execute as ex

    def _boom(_conn: Any, _intent_id: str) -> set[str]:
        raise RuntimeError("audit db read failed")

    monkeypatch.setattr(ex, "_placement_log_client_ids", _boom)


def _verified_stop_order(intent_id: str) -> dict[str, Any]:
    return {
        "symbol": "BTCUSDT",
        "algoId": "8100",
        "clientAlgoId": client_order_id(intent_id, "sl0"),
        "side": "SELL",
        "type": "STOP_MARKET",
        "orderType": "STOP_MARKET",
        "quantity": "0.05",
        "triggerPrice": "99",
        "reduceOnly": True,
        "algoStatus": "NEW",
        "workingType": "MARK_PRICE",
        "positionSide": "BOTH",
    }


class _VenueStopAfterAttempt(RecordingTrade):
    """Show one verified stop only after a STOP_MARKET attempt.

    The pre-market jv- sweep runs first and must see an empty book. The stop
    is on the open-algo list when protection verifies, which is the venue
    evidence used when the placement log cannot be read.
    """

    def __init__(self, stop_order: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._stop_order = stop_order

    def open_algo_orders(self, symbol: str | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
        attempted = any(
            call[0] == "place_algo_stop" and call[1].get("order_type") == "STOP_MARKET" for call in self.calls
        )
        cid = self._stop_order.get("clientAlgoId")
        if attempted and not any(order.get("clientAlgoId") == cid for order in self._orders):
            self._orders.append(self._stop_order)
        return super().open_algo_orders(symbol, strict=strict)


def test_a01_placement_log_failure_with_no_venue_stop_emergency_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed placement-log read with an empty open-algo list still closes."""
    _main_env(monkeypatch)
    _placement_log_raises(monkeypatch)
    conn, iid, trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_nolog_close")
    trade.stop_ok = False
    out = _tap(conn, iid, trade, sent, ts)
    assert out.get("reason") != "handler_error"
    assert any(c[0] == "market_order" and not c[1].get("reduce_only") for c in trade.calls)
    closes = [c for c in trade.calls if c[0] == "market_order" and c[1].get("reduce_only") is True]
    assert len(closes) == 1
    conn.close()


def test_a01_placement_log_failure_keeps_a_verified_venue_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed placement-log read keeps a stop that the exchange list already proves."""
    released = _main_env(monkeypatch)
    _placement_log_raises(monkeypatch)
    conn, iid, _trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_nolog_keep")
    stop = _verified_stop_order(iid)
    trade = _VenueStopAfterAttempt(stop, mark=Decimal("100"), fill_qty=Decimal("0.05"), stop_ok=False)
    out = _tap(conn, iid, trade, sent, ts)
    assert out.get("reason") != "handler_error"
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "done", intent
    assert released == ["done"]
    kept = [order for order in trade._orders if order.get("clientAlgoId") == stop["clientAlgoId"]]
    assert kept == [stop]
    assert not any(c[0] == "market_order" and c[1].get("reduce_only") for c in trade.calls)
    assert not any(c[0] in {"cancel_algo", "cancel_algo_order"} for c in trade.calls)
    conn.close()
