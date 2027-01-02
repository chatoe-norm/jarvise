"""PR-2e: Main jv- sweeps leave non-terminal Quick client ids in place."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tests.test_assist import FakeFutures
from tests.test_assist_execute import (
    RecordingTransport,
    _base_entry_handlers,
    _client,
    _noop_sleep,
    _verified_stop,
)

from jarvise_assist.execute import (
    _orphan_cancel_after_close,
    cancel_jv_orders_for_symbol,
    client_order_id,
    run_entry_sequence,
)
from jarvise_assist.quick_live.main_sweep import QuickSweepReadError
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.store import upsert_watch_position
from jarvise_assist.watch import _cleanup_flat_symbol_leftovers, run_assist_watch
from jarvise_ingest.db import open_db

_NOW = 1_700_000_000_000
_QUICK = "jv-quicklive000-sl0"
_MAIN = "jv-mainstale01-sl0"
_MANUAL = "manual-stop"
_ENTRY = "aei_mainentry0001"
_COLLIDE = "aei_0123456789abcdef"


def _attempt(
    conn: sqlite3.Connection,
    *,
    client_order_id: str = _QUICK,
    state: str = "ACCEPTED_NOT_TERMINAL",
    outcome: str | None = None,
    symbol: str = "DOGEUSDT",
) -> None:
    row: dict[str, object] = {
        "attempt_id": "att-sweep",
        "intent_id": "intent-sweep",
        "venue": "demo",
        "account_fp": "fp",
        "symbol": symbol,
        "leg": "sl",
        "client_order_id": client_order_id,
        "state": state,
        "created_at_ms": 1,
        "updated_at_ms": 1,
    }
    if outcome is not None:
        row["terminal_outcome"] = outcome
    cols = list(row)
    conn.execute(
        f"INSERT INTO assist_quick_attempt ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        tuple(row[col] for col in cols),
    )


def _algos(*, quick_id: str = _QUICK) -> list[dict[str, object]]:
    return [
        {"algoId": 77, "clientAlgoId": quick_id, "symbol": "DOGEUSDT"},
        {"algoId": 88, "clientAlgoId": _MAIN, "symbol": "DOGEUSDT"},
        {"algoId": 3, "clientAlgoId": _MANUAL, "symbol": "DOGEUSDT"},
    ]


class SweepBook:
    """Records the trade calls a sweep makes. No network."""

    def __init__(self, algos: list[dict[str, object]]) -> None:
        self.algos = [dict(row) for row in algos]
        self.calls: list[tuple[Any, ...]] = []

    def position_risk(self, *, symbol: str | None = None) -> list[object]:
        self.calls.append(("position_risk", symbol))
        return []

    def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        self.calls.append(("open_algo_orders", symbol, strict))
        return [dict(row) for row in self.algos]

    def cancel_algo(self, *, symbol: str, algo_id: str | int) -> dict[str, str]:
        self.calls.append(("cancel_algo", symbol, str(algo_id)))
        return {"algoId": str(algo_id)}

    def cancel_algo_by_client_id(self, *, symbol: str, client_algo_id: str) -> dict[str, str]:
        self.calls.append(("cancel_algo_by_client_id", symbol, client_algo_id))
        return {"clientAlgoId": client_algo_id}


def _cancelled(book: SweepBook) -> list[str]:
    return [call[2] for call in book.calls if call[0] == "cancel_algo"]


def _db(tmp_path: Path, name: str) -> sqlite3.Connection:
    return open_db(tmp_path / name)


def _flat(conn: sqlite3.Connection, book: SweepBook) -> dict[str, Any]:
    return _cleanup_flat_symbol_leftovers(
        conn,
        book,
        symbol="DOGEUSDT",
        side="short",
        position_side="BOTH",
        anchor_ms=_NOW,
        also_cancel_jv=True,
        send=lambda _text: True,
    )


def _watch_row(conn: sqlite3.Connection) -> None:
    upsert_watch_position(
        conn,
        {
            "symbol": "DOGEUSDT",
            "position_side": "BOTH",
            "side": "short",
            "entry": 0.08,
            "qty": 100.0,
            "in_universe": 1,
            "signal_id": "sig-sweep",
            "initial_stop": 0.09,
            "initial_stop_source": "signal",
            "entry_time_ms": _NOW,
            "no_stop_latched": 0,
            "last_seen_ms": _NOW,
            "closed_at_ms": None,
        },
    )


def _watch(
    conn: sqlite3.Connection,
    book: SweepBook,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], list[int]]:
    journalled: list[int] = []

    def journal(*_a: object, **_k: object) -> dict[str, bool]:
        journalled.append(1)
        return {"ok": True}

    monkeypatch.setattr("jarvise_assist.watch.assist_execute_mode", lambda: "live")
    monkeypatch.setattr("jarvise_assist.watch.build_trade_client", lambda: (book, None))
    monkeypatch.setattr("jarvise_assist.watch.sync_quick_trades", lambda *_a, **_k: {})
    monkeypatch.setattr("jarvise_assist.watch.journal_on_close", journal)
    _watch_row(conn)
    result = run_assist_watch(conn, futures=FakeFutures(), now_ms_value=_NOW, send=lambda _t: True)
    return result, journalled


def _seed_entry(conn: sqlite3.Connection, intent_id: str = _ENTRY) -> None:
    preview = {
        "qty": "100",
        "stop": "0.083",
        "target": "0.07",
        "leverage": 5,
        "entry": "0.08",
        "loss_at_stop": "0.3",
        "r_distance": "0.003",
    }
    conn.execute(
        """
        INSERT INTO assist_exec_intent (
            id, kind, symbol, side, preview_json, created_at_ms, expires_at_ms, status
        ) VALUES (?, 'entry', 'DOGEUSDT', 'short', ?, ?, ?, 'confirmed')
        """,
        (intent_id, json.dumps(preview), _NOW, _NOW + 120_000),
    )
    conn.commit()


def _entry_transport(intent_id: str, first: list[dict[str, object]]) -> RecordingTransport:
    handlers = _base_entry_handlers(intent_id=intent_id)
    sl0 = client_order_id(intent_id, "sl0")
    seen = {"n": 0}

    def open_algo(_clean: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
        seen["n"] += 1
        if seen["n"] == 1:
            return (200, [dict(row) for row in first])
        return (200, [_verified_stop(client_id=sl0)])

    handlers[("GET", "/fapi/v1/openAlgoOrders")] = open_algo
    return RecordingTransport(handlers)


def _deleted_algos(calls: list[tuple[str, str, dict[str, Any]]]) -> list[str]:
    return [
        str(params["algoId"])
        for method, path, params in calls
        if method == "DELETE" and path == "/fapi/v1/algoOrder" and "algoId" in params
    ]


def _enter(conn: sqlite3.Connection, transport: RecordingTransport) -> str:
    return run_entry_sequence(
        conn,
        _ENTRY,
        trade=_client(transport),
        sleep=_noop_sleep,
    )


def _off(conn: sqlite3.Connection) -> None:
    assert set_inert_override(conn, "qswex", "off", _NOW).ok is True
    conn.commit()


def _drop_attempts(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE assist_quick_attempt")
    conn.commit()


def _trace(conn: sqlite3.Connection) -> list[str]:
    sqls: list[str] = []
    conn.set_trace_callback(sqls.append)
    return sqls


def _assert_class_only(caplog: pytest.LogCaptureFixture) -> None:
    matched = [rec for rec in caplog.records if "OperationalError" in rec.message]
    assert matched
    assert all(rec.exc_info is None for rec in matched)
    assert "no such table" not in caplog.text
    assert "assist_quick_attempt" not in caplog.text


def test_flat_sweep_skips_live_quick_stop_and_cancels_main(tmp_path: Path) -> None:
    conn = _db(tmp_path, "flat-skip.db")
    try:
        _attempt(conn)
        conn.commit()
        book = SweepBook(_algos())
        out = _flat(conn, book)
        assert _cancelled(book) == ["88"]
        assert out["jv_cancelled"] == ["88"]
        assert out["jv_failed"] is False
        assert out.get("error") is None
    finally:
        conn.close()


def test_watch_orphan_sweep_skips_live_quick_stop_and_cancels_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _db(tmp_path, "watch-skip.db")
    try:
        _attempt(conn)
        conn.commit()
        book = SweepBook(_algos())
        result, journalled = _watch(conn, book, monkeypatch)
        assert result["ok"] is True
        assert journalled == [1]
        assert _cancelled(book) == ["88"]
        assert result["orphan_cancelled"] == [{"symbol": "DOGEUSDT", "algo_id": "88"}]
    finally:
        conn.close()


def test_close_orphan_sweep_skips_live_quick_stop_and_cancels_main(tmp_path: Path) -> None:
    conn = _db(tmp_path, "close-skip.db")
    try:
        _attempt(conn)
        conn.commit()
        book = SweepBook(_algos())
        ok = _orphan_cancel_after_close(book, conn=conn, intent_id=_ENTRY, symbol="DOGEUSDT")
        assert ok is True
        assert _cancelled(book) == ["88"]
    finally:
        conn.close()


def test_close_orphan_skips_direct_sl0_when_it_is_a_quick_id(tmp_path: Path) -> None:
    """Main sl0/sl1 use the same jv-{12}-slot shape as Quick planned ids."""
    conn = _db(tmp_path, "collide.db")
    try:
        sl0 = client_order_id(_COLLIDE, "sl0")
        sl1 = client_order_id(_COLLIDE, "sl1")
        _attempt(conn, client_order_id=sl0)
        conn.commit()
        book = SweepBook(_algos(quick_id=sl0))
        ok = _orphan_cancel_after_close(book, conn=conn, intent_id=_COLLIDE, symbol="DOGEUSDT")
        assert ok is True
        assert ("cancel_algo", "DOGEUSDT", "77") not in book.calls
        assert ("cancel_algo", "DOGEUSDT", "88") in book.calls
        assert ("cancel_algo_by_client_id", "DOGEUSDT", sl0) not in book.calls
        assert ("cancel_algo_by_client_id", "DOGEUSDT", sl1) in book.calls
    finally:
        conn.close()


def test_premarket_does_not_cancel_live_quick_sl_while_main_enters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = _db(tmp_path, "pre-skip.db")
    try:
        _seed_entry(conn)
        _attempt(conn, state="ACCEPTED_NOT_TERMINAL")
        conn.commit()
        transport = _entry_transport(_ENTRY, _algos())
        result = _enter(conn, transport)
        deleted = _deleted_algos(transport.calls)
        assert "77" not in deleted
        assert "88" in deleted
        assert ("POST", "/fapi/v1/marginType") in {(m, p) for m, p, _ in transport.calls}
        assert ("POST", "/fapi/v1/order") in {(m, p) for m, p, _ in transport.calls}
        assert result
    finally:
        conn.close()


def test_terminal_quick_ids_are_swept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _db(tmp_path, "terminal.db")
    try:
        _attempt(conn, state="TERMINAL", outcome="CANCELED")
        conn.commit()
        flat_book = SweepBook(_algos())
        out = _flat(conn, flat_book)
        assert _cancelled(flat_book) == ["77", "88"]
        assert out["jv_cancelled"] == ["77", "88"]

        watch_book = SweepBook(_algos())
        result, _journalled = _watch(conn, watch_book, monkeypatch)
        assert result["ok"] is True
        assert _cancelled(watch_book) == ["77", "88"]

        close_book = SweepBook(_algos())
        assert _orphan_cancel_after_close(close_book, conn=conn, intent_id=_ENTRY, symbol="DOGEUSDT") is True
        assert _cancelled(close_book) == ["77", "88"]
    finally:
        conn.close()


def test_terminal_quick_sl_is_swept_on_premarket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = _db(tmp_path, "pre-terminal.db")
    try:
        _seed_entry(conn)
        _attempt(conn, state="TERMINAL", outcome="CANCELED")
        conn.commit()
        transport = _entry_transport(_ENTRY, _algos())
        _enter(conn, transport)
        deleted = _deleted_algos(transport.calls)
        assert "77" in deleted
        assert "88" in deleted
    finally:
        conn.close()


def test_flat_read_error_cancels_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_assist.watch")
    conn = _db(tmp_path, "flat-fail.db")
    try:
        _drop_attempts(conn)
        book = SweepBook(_algos())
        out = _flat(conn, book)
        assert _cancelled(book) == []
        assert out["jv_cancelled"] == []
        assert out["jv_failed"] is True
        assert out.get("error") is None
        _assert_class_only(caplog)
    finally:
        conn.close()


def test_watch_read_error_cancels_nothing_and_still_journals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_assist.watch")
    conn = _db(tmp_path, "watch-fail.db")
    try:
        _drop_attempts(conn)
        book = SweepBook(_algos())
        result, journalled = _watch(conn, book, monkeypatch)
        assert result["ok"] is True
        assert journalled == [1]
        assert _cancelled(book) == []
        assert result["orphan_cancelled"] == []
        _assert_class_only(caplog)
    finally:
        conn.close()


def test_watch_setting_read_failure_cancels_nothing_and_still_journals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A bad setting never lists orders. The close is still journalled."""
    caplog.set_level(logging.WARNING, logger="jarvise_assist.watch")
    conn = _db(tmp_path, "watch-setting.db")
    try:
        _store_setting(conn, "ON")
        book = SweepBook(_algos())
        result, journalled = _watch(conn, book, monkeypatch)
        assert result["ok"] is True
        assert journalled == [1]
        assert book.calls == []
        assert result["orphan_cancelled"] == []
        matched = [rec for rec in caplog.records if "ValueError" in rec.message]
        assert matched
        assert all(rec.exc_info is None for rec in matched)
        assert "ON" not in caplog.text
    finally:
        conn.close()


def test_close_orphan_read_error_cancels_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_assist.execute")
    conn = _db(tmp_path, "close-fail.db")
    try:
        _drop_attempts(conn)
        book = SweepBook(_algos())
        ok = _orphan_cancel_after_close(book, conn=conn, intent_id=_ENTRY, symbol="DOGEUSDT")
        assert ok is False
        assert _cancelled(book) == []
        assert ("open_algo_orders", "DOGEUSDT", False) in book.calls
        assert not any(call[0] == "cancel_algo_by_client_id" for call in book.calls)
        logged = conn.execute(
            "SELECT step FROM assist_exec_log WHERE intent_id = ?",
            (_ENTRY,),
        ).fetchall()
        assert [row[0] for row in logged] == ["orphan_cancel"]
        _assert_class_only(caplog)
    finally:
        conn.close()


def test_premarket_read_error_cancels_nothing_and_enters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    caplog.set_level(logging.WARNING, logger="jarvise_assist.execute")
    conn = _db(tmp_path, "pre-fail.db")
    try:
        _seed_entry(conn)
        _drop_attempts(conn)
        transport = _entry_transport(_ENTRY, _algos())
        result = _enter(conn, transport)
        assert _deleted_algos(transport.calls) == []
        assert ("POST", "/fapi/v1/marginType") in {(m, p) for m, p, _ in transport.calls}
        assert ("POST", "/fapi/v1/order") in {(m, p) for m, p, _ in transport.calls}
        assert result
        _assert_class_only(caplog)
    finally:
        conn.close()


def test_setting_off_cancels_quick_ids_without_reading_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = _db(tmp_path, "off.db")
    try:
        _attempt(conn)
        conn.commit()
        _off(conn)
        sqls = _trace(conn)
        flat_book = SweepBook(_algos())
        out = _flat(conn, flat_book)
        assert _cancelled(flat_book) == ["77", "88"]
        assert out["jv_cancelled"] == ["77", "88"]

        watch_book = SweepBook(_algos())
        result, _journalled = _watch(conn, watch_book, monkeypatch)
        assert result["ok"] is True
        assert _cancelled(watch_book) == ["77", "88"]

        close_book = SweepBook(_algos())
        assert _orphan_cancel_after_close(close_book, conn=conn, intent_id=_ENTRY, symbol="DOGEUSDT") is True
        sl0 = client_order_id(_ENTRY, "sl0")
        sl1 = client_order_id(_ENTRY, "sl1")
        assert close_book.calls == [
            ("open_algo_orders", "DOGEUSDT", False),
            ("cancel_algo", "DOGEUSDT", "77"),
            ("cancel_algo", "DOGEUSDT", "88"),
            ("cancel_algo_by_client_id", "DOGEUSDT", sl0),
            ("cancel_algo_by_client_id", "DOGEUSDT", sl1),
        ]
        joined = "\n".join(sqls)
        assert "assist_quick_inert_setting" in joined
        assert "assist_quick_attempt" not in joined
        assert "assist_quick_order_ref" not in joined
    finally:
        conn.set_trace_callback(None)
        conn.close()


def test_setting_off_premarket_cancels_quick_sl_without_reading_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = _db(tmp_path, "pre-off.db")
    try:
        _seed_entry(conn)
        _attempt(conn)
        conn.commit()
        _off(conn)
        sqls = _trace(conn)
        transport = _entry_transport(_ENTRY, _algos())
        _enter(conn, transport)
        deleted = _deleted_algos(transport.calls)
        assert "77" in deleted
        assert "88" in deleted
        joined = "\n".join(sqls)
        assert "assist_quick_inert_setting" in joined
        assert "assist_quick_attempt" not in joined
        assert "assist_quick_order_ref" not in joined
    finally:
        conn.set_trace_callback(None)
        conn.close()


def test_quick_unused_matches_setting_off_on_flat_watch_and_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(
        name: str, *, off: bool
    ) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]]]:
        conn = _db(tmp_path, name)
        try:
            if off:
                _off(conn)
            flat_book = SweepBook(_algos())
            flat_out = _flat(conn, flat_book)
            watch_book = SweepBook(_algos())
            watch_out, journalled = _watch(conn, watch_book, monkeypatch)
            close_book = SweepBook(_algos())
            close_ok = _orphan_cancel_after_close(close_book, conn=conn, intent_id=_ENTRY, symbol="DOGEUSDT")
            assert journalled == [1]
            assert watch_out["ok"] is True
            assert flat_out["jv_failed"] is False
            assert close_ok is True
            return flat_book.calls, watch_book.calls, close_book.calls
        finally:
            conn.close()

    on_flat, on_watch, on_close = run("unused-on.db", off=False)
    off_flat, off_watch, off_close = run("unused-off.db", off=True)
    flat_calls = [
        ("position_risk", "DOGEUSDT"),
        ("open_algo_orders", "DOGEUSDT", False),
        ("cancel_algo", "DOGEUSDT", "77"),
        ("cancel_algo", "DOGEUSDT", "88"),
    ]
    watch_calls = [
        ("open_algo_orders", "DOGEUSDT", False),
        ("cancel_algo", "DOGEUSDT", "77"),
        ("cancel_algo", "DOGEUSDT", "88"),
    ]
    close_calls = [
        ("open_algo_orders", "DOGEUSDT", False),
        ("cancel_algo", "DOGEUSDT", "77"),
        ("cancel_algo", "DOGEUSDT", "88"),
        ("cancel_algo_by_client_id", "DOGEUSDT", "jv-mainentry000-sl0"),
        ("cancel_algo_by_client_id", "DOGEUSDT", "jv-mainentry000-sl1"),
    ]
    assert on_flat == off_flat == flat_calls
    assert on_watch == off_watch == watch_calls
    assert on_close == off_close == close_calls


def test_quick_unused_premarket_matches_setting_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")

    def run(name: str, *, off: bool) -> tuple[str, list[tuple[str, str, dict[str, Any]]]]:
        conn = _db(tmp_path, name)
        try:
            _seed_entry(conn)
            if off:
                _off(conn)
            transport = _entry_transport(_ENTRY, _algos())
            result = _enter(conn, transport)
            return result, transport.calls
        finally:
            conn.close()

    on_result, on_calls = run("pre-on.db", off=False)
    off_result, off_calls = run("pre-off.db", off=True)
    entry_calls = [
        ("GET", "/fapi/v1/exchangeInfo", {}),
        ("GET", "/fapi/v3/positionRisk", {"symbol": "DOGEUSDT"}),
        ("GET", "/fapi/v1/openAlgoOrders", {"algoType": "CONDITIONAL", "symbol": "DOGEUSDT"}),
        ("DELETE", "/fapi/v1/algoOrder", {"symbol": "DOGEUSDT", "algoId": "77"}),
        ("DELETE", "/fapi/v1/algoOrder", {"symbol": "DOGEUSDT", "algoId": "88"}),
        ("POST", "/fapi/v1/marginType", {"symbol": "DOGEUSDT", "marginType": "ISOLATED"}),
        ("POST", "/fapi/v1/leverage", {"symbol": "DOGEUSDT", "leverage": "5"}),
        (
            "POST",
            "/fapi/v1/order",
            {
                "symbol": "DOGEUSDT",
                "side": "SELL",
                "type": "MARKET",
                "quantity": "100",
                "newClientOrderId": "jv-mainentry000-mkt",
                "newOrderRespType": "RESULT",
            },
        ),
        ("GET", "/fapi/v1/premiumIndex", {"symbol": "DOGEUSDT"}),
        (
            "POST",
            "/fapi/v1/algoOrder",
            {
                "algoType": "CONDITIONAL",
                "symbol": "DOGEUSDT",
                "side": "BUY",
                "positionSide": "BOTH",
                "type": "STOP_MARKET",
                "triggerPrice": "0.083",
                "quantity": "100",
                "reduceOnly": "true",
                "workingType": "MARK_PRICE",
                "clientAlgoId": "jv-mainentry000-sl0",
            },
        ),
        ("GET", "/fapi/v1/openAlgoOrders", {"algoType": "CONDITIONAL", "symbol": "DOGEUSDT"}),
        ("GET", "/fapi/v3/positionRisk", {"symbol": "DOGEUSDT"}),
        ("GET", "/fapi/v1/openAlgoOrders", {"algoType": "CONDITIONAL", "symbol": "DOGEUSDT"}),
        (
            "POST",
            "/fapi/v1/algoOrder",
            {
                "algoType": "CONDITIONAL",
                "symbol": "DOGEUSDT",
                "side": "BUY",
                "positionSide": "BOTH",
                "type": "TAKE_PROFIT_MARKET",
                "triggerPrice": "0.068",
                "quantity": "100",
                "reduceOnly": "true",
                "workingType": "MARK_PRICE",
                "clientAlgoId": "jv-mainentry000-tp",
            },
        ),
    ]
    assert on_result == off_result
    assert on_calls == off_calls == entry_calls


def test_empty_skip_matches_omitted_keyword() -> None:
    omitted = SweepBook(_algos())
    empty = SweepBook(_algos())
    omitted_ids = cancel_jv_orders_for_symbol(omitted, "DOGEUSDT")
    empty_ids = cancel_jv_orders_for_symbol(empty, "DOGEUSDT", skip_client_ids=frozenset())
    assert omitted_ids == empty_ids == (["77", "88"], True)
    assert omitted.calls == empty.calls


def test_intent_scoped_cancel_ignores_skip() -> None:
    intent = "aei_abcdef012345ffff"
    own = client_order_id(intent, "sl0")
    book = SweepBook(
        [
            {"algoId": 1, "clientAlgoId": own, "symbol": "DOGEUSDT"},
            {"algoId": 2, "clientAlgoId": _QUICK, "symbol": "DOGEUSDT"},
        ]
    )
    ids, ok = cancel_jv_orders_for_symbol(
        book,
        "DOGEUSDT",
        intent_id=intent,
        skip_client_ids=frozenset({own, _QUICK}),
    )
    assert ok is True
    assert ids == ["1"]
    assert ("open_algo_orders", "DOGEUSDT", True) in book.calls


def test_attempt_committed_during_the_list_is_skipped(tmp_path: Path) -> None:
    """A Quick row committed after the list returns, before cancels, is kept."""
    conn = _db(tmp_path, "late-list.db")
    try:

        class _Late(SweepBook):
            def open_algo_orders(
                self, *, symbol: str | None = None, strict: bool = False
            ) -> list[dict[str, Any]]:
                self.calls.append(("open_algo_orders", symbol, strict))
                _attempt(conn)
                conn.commit()
                return [dict(row) for row in self.algos]

        book = _Late(_algos())
        out = _flat(conn, book)
        assert _cancelled(book) == ["88"]
        assert out["jv_cancelled"] == ["88"]
        assert out["jv_failed"] is False
    finally:
        conn.close()


def test_close_orphan_rereads_before_direct_sl_cancel(tmp_path: Path) -> None:
    """An id recorded during the list cancels is skipped on the direct sl0 call."""
    conn = _db(tmp_path, "reread.db")
    try:
        sl0 = client_order_id(_COLLIDE, "sl0")
        sl1 = client_order_id(_COLLIDE, "sl1")
        inserted = {"done": False}

        class _Late(SweepBook):
            def cancel_algo(self, *, symbol: str, algo_id: str | int) -> dict[str, str]:
                self.calls.append(("cancel_algo", symbol, str(algo_id)))
                if not inserted["done"]:
                    _attempt(conn, client_order_id=sl0)
                    conn.commit()
                    inserted["done"] = True
                return {"algoId": str(algo_id)}

        book = _Late(_algos(quick_id=sl0))
        ok = _orphan_cancel_after_close(book, conn=conn, intent_id=_COLLIDE, symbol="DOGEUSDT")
        assert ok is True
        assert ("cancel_algo", "DOGEUSDT", "77") in book.calls
        assert ("cancel_algo_by_client_id", "DOGEUSDT", sl0) not in book.calls
        assert ("cancel_algo_by_client_id", "DOGEUSDT", sl1) in book.calls
    finally:
        conn.close()


def test_skip_callable_read_error_lists_then_cancels_nothing() -> None:
    def _boom() -> frozenset[str]:
        raise QuickSweepReadError("OperationalError")

    book = SweepBook(_algos())
    ids, ok = cancel_jv_orders_for_symbol(book, "DOGEUSDT", skip_client_ids=_boom)
    assert (ids, ok) == ([], False)
    assert book.calls == [("open_algo_orders", "DOGEUSDT", False)]


def test_close_orphan_read_and_audit_failure_does_not_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_assist.execute")
    conn = _db(tmp_path, "both-fail.db")
    try:
        _drop_attempts(conn)

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise sqlite3.OperationalError("disk")

        monkeypatch.setattr("jarvise_assist.execute.insert_exec_log", _boom)
        book = SweepBook(_algos())
        ok = _orphan_cancel_after_close(book, conn=conn, intent_id=_ENTRY, symbol="DOGEUSDT")
        assert ok is False
        assert _cancelled(book) == []
        assert not any(call[0] == "cancel_algo_by_client_id" for call in book.calls)
        assert "disk" not in caplog.text
        _assert_class_only(caplog)
    finally:
        conn.close()


def _store_setting(conn: sqlite3.Connection, value: str) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_main_sweep_exempt', ?, 'test', 1)
        """,
        (value,),
    )
    conn.commit()


def test_flat_bad_setting_cancels_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_assist.watch")
    conn = _db(tmp_path, "bad-setting.db")
    try:
        _store_setting(conn, "ON")
        book = SweepBook(_algos())
        out = _flat(conn, book)
        assert _cancelled(book) == []
        assert ("open_algo_orders", "DOGEUSDT", False) not in book.calls
        assert out["jv_failed"] is True
        matched = [rec for rec in caplog.records if "ValueError" in rec.message]
        assert matched
        assert all(rec.exc_info is None for rec in matched)
        assert "ON" not in caplog.text
    finally:
        conn.close()


def test_flat_missing_setting_table_cancels_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="jarvise_assist.watch")
    conn = _db(tmp_path, "no-setting.db")
    try:
        conn.execute("DROP TABLE assist_quick_inert_setting")
        conn.commit()
        book = SweepBook(_algos())
        out = _flat(conn, book)
        assert _cancelled(book) == []
        assert ("open_algo_orders", "DOGEUSDT", False) not in book.calls
        assert out["jv_failed"] is True
        _assert_class_only(caplog)
    finally:
        conn.close()


def test_close_setting_read_failure_skips_list_and_contains_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A bad setting never lists orders. The audit row is written, and a failed write stays inside."""
    caplog.set_level(logging.WARNING, logger="jarvise_assist.execute")
    conn = _db(tmp_path, "close-setting.db")
    try:
        _store_setting(conn, "ON")
        book = SweepBook(_algos())
        ok = _orphan_cancel_after_close(book, conn=conn, intent_id=_ENTRY, symbol="DOGEUSDT")
        assert ok is False
        assert book.calls == []
        logged = conn.execute(
            "SELECT step FROM assist_exec_log WHERE intent_id = ?",
            (_ENTRY,),
        ).fetchall()
        assert [row[0] for row in logged] == ["orphan_cancel"]
        matched = [rec for rec in caplog.records if "ValueError" in rec.message]
        assert matched
        assert all(rec.exc_info is None for rec in matched)
        assert "ON" not in caplog.text
    finally:
        conn.close()

    caplog.clear()
    conn = _db(tmp_path, "close-setting-audit.db")
    try:
        _store_setting(conn, "ON")

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise sqlite3.OperationalError("disk")

        monkeypatch.setattr("jarvise_assist.execute.insert_exec_log", _boom)
        book = SweepBook(_algos())
        ok = _orphan_cancel_after_close(book, conn=conn, intent_id=_ENTRY, symbol="DOGEUSDT")
        assert ok is False
        assert book.calls == []
        assert "disk" not in caplog.text
        assert any("OperationalError" in rec.message for rec in caplog.records)
        assert all(rec.exc_info is None for rec in caplog.records)
    finally:
        conn.close()


def test_premarket_setting_read_failure_skips_sweep_and_enters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    caplog.set_level(logging.WARNING, logger="jarvise_assist.execute")
    conn = _db(tmp_path, "pre-setting.db")
    try:
        _seed_entry(conn)
        _store_setting(conn, "ON")
        transport = _entry_transport(_ENTRY, _algos())
        result = _enter(conn, transport)
        assert _deleted_algos(transport.calls) == []
        prefix = [(method, path) for method, path, _params in transport.calls[:3]]
        assert prefix == [
            ("GET", "/fapi/v1/exchangeInfo"),
            ("GET", "/fapi/v3/positionRisk"),
            ("POST", "/fapi/v1/marginType"),
        ]
        assert ("POST", "/fapi/v1/order") in {(method, path) for method, path, _params in transport.calls}
        assert result.startswith("✅")
        matched = [rec for rec in caplog.records if "ValueError" in rec.message]
        assert matched
        assert all(rec.exc_info is None for rec in matched)
        assert "ON" not in caplog.text
    finally:
        conn.close()
