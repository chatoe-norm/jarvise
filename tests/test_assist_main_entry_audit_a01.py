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

from jarvise_assist.exec_outcome import StopVerifyResult
from jarvise_assist.execute import (
    MSG_BINANCE_NOT_SENT,
    MSG_OUTCOME_UNKNOWN,
    TradeClientError,
    VenueWindowRefused,
    _positive_fill_price,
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


class _AbsentExactStop(RecordingTrade):
    """Stop placement is rejected and the exact-id lookup reports the id missing."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(stop_ok=False, **kwargs)

    def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        self.calls.append(("query_algo_by_client_id", {"symbol": symbol, "client_id": client_id}))
        raise TradeClientError("Order does not exist.", http_status=400, binance_code=-2013)


class _ExactLookupStop(RecordingTrade):
    """Open-algo list stays empty. The exact client-id query returns our stop."""

    def __init__(self, stop_order: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(stop_ok=False, **kwargs)
        self._hidden = stop_order

    def open_algo_orders(self, symbol: str | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
        self.calls.append(("open_algo_orders", {"symbol": symbol, "strict": strict}))
        return []

    def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        self.calls.append(("query_algo_by_client_id", {"symbol": symbol, "client_id": client_id}))
        if client_id == self._hidden.get("clientAlgoId"):
            return self._hidden
        raise TradeClientError("Order does not exist.", http_status=400, binance_code=-2013)


class _NanFillTrade(RecordingTrade):
    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        client_id: str,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        body = super().market_order(
            symbol=symbol, side=side, qty=qty, client_id=client_id, reduce_only=reduce_only
        )
        if not reduce_only:
            body["avgPrice"] = "NaN"
        return body


class _WindowRefuseTrade(RecordingTrade):
    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        client_id: str,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        if not reduce_only:
            self.calls.append(
                (
                    "market_order",
                    {
                        "symbol": symbol,
                        "side": side,
                        "qty": qty,
                        "client_id": client_id,
                        "reduce_only": reduce_only,
                    },
                )
            )
            raise VenueWindowRefused()
        return super().market_order(
            symbol=symbol, side=side, qty=qty, client_id=client_id, reduce_only=reduce_only
        )


def test_a01_placement_log_failure_with_no_venue_stop_emergency_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed placement-log read still closes when the exact-id lookup misses."""
    _main_env(monkeypatch)
    _placement_log_raises(monkeypatch)
    conn, iid, _trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_nolog_close")
    trade = _AbsentExactStop(mark=Decimal("100"), fill_qty=Decimal("0.05"))
    out = _tap(conn, iid, trade, sent, ts)
    assert out.get("reason") != "handler_error"
    assert any(c[0] == "query_algo_by_client_id" for c in trade.calls)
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


def test_a01_placement_log_failure_exact_lookup_prevents_emergency_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty open list still protects the fill when the exact-id query finds our stop."""
    released = _main_env(monkeypatch)
    _placement_log_raises(monkeypatch)
    conn, iid, _trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_nolog_exact")
    stop = _verified_stop_order(iid)
    trade = _ExactLookupStop(stop, mark=Decimal("100"), fill_qty=Decimal("0.05"))
    out = _tap(conn, iid, trade, sent, ts)
    assert out.get("reason") != "handler_error"
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "done", intent
    assert released == ["done"]
    assert any(
        c[0] == "query_algo_by_client_id" and c[1].get("client_id") == stop["clientAlgoId"]
        for c in trade.calls
    )
    assert not any(c[0] == "market_order" and c[1].get("reduce_only") for c in trade.calls)
    conn.close()


def test_a01_stop_write_failure_exact_lookup_prevents_emergency_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop audit write fails, the read succeeds with no row, and the exact id still protects."""
    released = _main_env(monkeypatch)
    conn, iid, _trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_nowrite_exact")
    _fail_steps(monkeypatch, {"stop"})
    stop = _verified_stop_order(iid)
    trade = _ExactLookupStop(stop, mark=Decimal("100"), fill_qty=Decimal("0.05"))
    out = _tap(conn, iid, trade, sent, ts)
    assert out.get("reason") != "handler_error"
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "done", intent
    assert released == ["done"]
    rows = conn.execute(
        "SELECT client_order_id FROM assist_exec_log WHERE intent_id=? AND step='stop'",
        (iid,),
    ).fetchall()
    assert rows == []
    assert any(
        c[0] == "query_algo_by_client_id" and c[1].get("client_id") == stop["clientAlgoId"]
        for c in trade.calls
    )
    assert not any(c[0] == "market_order" and c[1].get("reduce_only") for c in trade.calls)
    conn.close()


def test_a01_attempted_stop_ids_do_not_leak_across_intents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ids recorded for intent A are not used when verifying intent B."""
    import jarvise_assist.execute as ex
    import jarvise_assist.store as store_mod

    _main_env(monkeypatch)
    conn, iid_a, _trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_leak")
    iid_b = insert_exec_intent(
        conn,
        kind="entry",
        symbol="BTCUSDT",
        side="long",
        preview={
            "qty": "0.05",
            "entry": "100",
            "stop": "99",
            "target": "101",
            "leverage": 2,
            "loss_at_stop": "0.05",
            "signal_id": "sig_a01_leak_b",
        },
        created_at_ms=ts,
        expires_at_ms=ts + 30_000,
    )
    orig_insert = store_mod.insert_exec_log
    nested: dict[str, Any] = {}

    def _flaky(conn2: Any, **kwargs: Any) -> None:
        if kwargs.get("step") == "stop" and kwargs.get("intent_id") == iid_a and "done" not in nested:
            memory = ex._ATTEMPTED_STOP_IDS.get()
            nested["memory"] = set(memory or ())
            spy = _ExactLookupStop(_verified_stop_order(iid_b), mark=Decimal("100"), fill_qty=Decimal("0.05"))
            result = ex._verify_stop_ids(
                spy,
                conn=conn,
                symbol="BTCUSDT",
                intent_id=iid_b,
                side="long",
                stop=Decimal("99"),
                position_qty=Decimal("0.05"),
            )
            nested["b_result"] = result[0]
            nested["b_queries"] = [
                c[1].get("client_id") for c in spy.calls if c[0] == "query_algo_by_client_id"
            ]
            nested["done"] = True
            raise RuntimeError("db down on stop")
        if kwargs.get("step") == "stop":
            raise RuntimeError("db down on stop")
        return orig_insert(conn2, **kwargs)

    monkeypatch.setattr(store_mod, "insert_exec_log", _flaky)
    monkeypatch.setattr(ex, "insert_exec_log", _flaky)
    trade = _ExactLookupStop(_verified_stop_order(iid_a), mark=Decimal("100"), fill_qty=Decimal("0.05"))
    out = _tap(conn, iid_a, trade, sent, ts)
    assert out.get("reason") != "handler_error"
    assert client_order_id(iid_a, "sl0") in nested["memory"]
    assert client_order_id(iid_b, "sl0") not in nested["memory"]
    assert nested["b_queries"] == []
    assert nested["b_result"] == StopVerifyResult.NOT_PROTECTED
    assert ex._ATTEMPTED_STOP_IDS.get() is None
    intent = get_exec_intent(conn, iid_a)
    assert intent is not None and intent["status"] == "done", intent
    later = _ExactLookupStop(_verified_stop_order(iid_b), mark=Decimal("100"), fill_qty=Decimal("0.05"))
    later_result = ex._verify_stop_ids(
        later,
        conn=conn,
        symbol="BTCUSDT",
        intent_id=iid_b,
        side="long",
        stop=Decimal("99"),
        position_qty=Decimal("0.05"),
    )
    assert later_result[0] == StopVerifyResult.NOT_PROTECTED
    assert not any(c[0] == "query_algo_by_client_id" for c in later.calls)
    conn.close()


def test_positive_fill_price_skips_malformed_and_non_finite() -> None:
    assert _positive_fill_price({"avgPrice": "101.25"}) == Decimal("101.25")
    assert _positive_fill_price({"avgPrice": "NaN", "price": "100"}) == Decimal("100")
    assert _positive_fill_price({"avgPrice": "Infinity"}) is None
    assert _positive_fill_price({"avgPrice": "nope", "price": "99.5"}) == Decimal("99.5")
    assert _positive_fill_price({"avgPrice": "0", "price": "NaN"}) is None
    assert _positive_fill_price(None) is None


def test_a01_nan_avg_price_still_places_the_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """avgPrice NaN with a positive executedQty must not skip stop placement."""
    released = _main_env(monkeypatch)
    conn, iid, _trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_nan")
    trade = _NanFillTrade(mark=Decimal("100"), fill_qty=Decimal("0.05"))
    _tap(conn, iid, trade, sent, ts)
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "done", intent
    stops = _stops(trade)
    assert len(stops) == 1 and stops[0][1]["reduce_only"] is True
    assert not any(c[0] == "market_order" and c[1].get("reduce_only") for c in trade.calls)
    assert released == ["done"]
    conn.close()


def test_a01_venue_window_refusal_after_attempt_releases_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window refusal after the attempt row releases as failed. Pin, do not change it."""
    released = _main_env(monkeypatch)
    conn, iid, _trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_window")
    trade = _WindowRefuseTrade(mark=Decimal("100"), fill_qty=Decimal("0.05"))
    _tap(conn, iid, trade, sent, ts)
    steps = [
        str(r["step"])
        for r in conn.execute("SELECT step FROM assist_exec_log WHERE intent_id=? ORDER BY id", (iid,))
    ]
    assert "market_attempt" in steps
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "failed", intent
    assert released == ["failed"]
    assert not _stops(trade)
    assert not any(c[0] == "market_order" and c[1].get("reduce_only") for c in trade.calls)
    conn.close()


def test_a01_audit_write_failures_still_run_the_real_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """market/stop/tp audit writes fail and the real stop flow still protects the fill."""
    released = _main_env(monkeypatch)
    conn, iid, trade, sent, ts = _main_ey(tmp_path, monkeypatch, "a01_real_stop")
    _fail_steps(monkeypatch, {"market", "stop", "tp"})
    out = _tap(conn, iid, trade, sent, ts)
    assert out.get("reason") != "handler_error"
    intent = get_exec_intent(conn, iid)
    assert intent is not None and intent["status"] == "done", intent
    stops = _stops(trade)
    assert len(stops) == 1 and stops[0][1]["reduce_only"] is True
    assert not any(c[0] == "market_order" and c[1].get("reduce_only") for c in trade.calls)
    assert released == ["done"]
    conn.close()
