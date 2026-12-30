"""PR-E2: simulated paper exits through the real guard pass."""

from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect, write_guard_heartbeat
from tests.quick_live.test_ledger import _relax_policy
from tests.quick_live.test_paper_sim_core import (
    ENTRY,
    LEV,
    QTY,
    _admission,
    _admission_reader,
    _admit_doge_paper,
    _enable_quick_bot,
    _preview_body,
    _proposal_for,
    _quote,
)
from tests.quick_live.test_protect_paper_integration import (
    EXCHANGE_INFO,
    _no_signed_or_exchange,
    _wait_idle,
)

from jarvise_assist.quick_live import monitor as monitor_mod
from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.client import PaperAdapter, SignedWriteRefused
from jarvise_assist.quick_live.guard import run_guard_pass
from jarvise_assist.quick_live.ledger import admit_quick_entry, project
from jarvise_assist.quick_live.main_sweep import quick_sweep_exempt_ids
from jarvise_assist.quick_live.monitor import QuickMonitor, _build_protect
from jarvise_assist.quick_live.paper_sim import (
    PaperBracket,
    PaperClaim,
    PaperMark,
    arm_paper_account,
    new_preview_id,
    store_quick_preview,
)
from jarvise_assist.quick_live.protect_pool import ProtectHooks
from jarvise_assist.quick_live.repo import set_account_label
from jarvise_assist.quick_review_ledger import load_bot_ledger
from jarvise_assist.shared_admission import quick_inflight
from jarvise_ingest.db import open_db

_INFO = {
    "rateLimits": [],
    "symbols": [
        *EXCHANGE_INFO["symbols"],
        {
            "symbol": "ETHUSDT",
            "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        },
        {
            "symbol": "DOGEUSDT",
            "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "1", "minQty": "1"},
                {"filterType": "PRICE_FILTER", "tickSize": "0.00001"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        },
    ],
}

SYMBOL = "BTCUSDT"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _http(monkeypatch: pytest.MonkeyPatch, marks: dict[str, str]) -> list[str]:
    seen: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        url = request.url
        seen.append(f"{request.method} {url.path}")
        assert request.method == "GET"
        assert "x-mbx-apikey" not in request.headers
        symbol = str(url.params.get("symbol") or SYMBOL)
        mark = marks.get(symbol, marks.get(SYMBOL, "100.0"))
        stamp = int(time.time() * 1000) - (10_000 if marks.get("_stale") else 0)
        if url.path == "/fapi/v1/premiumIndex":
            return httpx.Response(200, json={"symbol": symbol, "markPrice": mark, "time": stamp})
        if url.path == "/fapi/v1/ticker/price":
            return httpx.Response(200, json={"symbol": symbol, "price": mark})
        if url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if url.path == "/fapi/v1/klines":
            now = int(time.time() * 1000)
            rows = []
            step = 60_000
            aligned = (now // step) * step
            for i in range(40):
                open_ms = aligned - (40 - i) * step
                rows.append([open_ms, mark, mark, mark, mark, "1", open_ms + step - 1, "1", 1, "1", "1", "0"])
            return httpx.Response(200, json=rows)
        pytest.fail(f"unexpected HTTP GET {url}")

    current = httpx.Client.__init__
    guarded_init = getattr(current, "_jarvise_orig", current)
    transport = httpx.MockTransport(reply)

    def with_mock(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs.pop("transport", None)
        guarded_init(self, *args, transport=transport, **kwargs)

    with_mock._jarvise_orig = guarded_init  # type: ignore[attr-defined]
    monkeypatch.setattr(httpx.Client, "__init__", with_mock)
    return seen


def _admit(
    conn: Any,
    fp: str,
    *,
    now: int,
    symbol: str = SYMBOL,
    side: str = "long",
    stop: Decimal | None = None,
    cfg: dict[str, str] | None = None,
) -> str:
    stop_px = stop if stop is not None else (Decimal("95") if side == "long" else Decimal("105"))
    preview_id = new_preview_id()
    preview = _preview_body(fp, symbol=symbol, side=side, stop=stop_px)
    if cfg is not None:
        preview["cfg"] = {**preview["cfg"], **cfg}
    preview["credential_era"] = int(
        conn.execute("SELECT credential_era FROM assist_quick_account WHERE venue='paper'").fetchone()[0]
    )
    admission = _admission(fp)
    refused = store_quick_preview(
        conn,
        preview_id=preview_id,
        preview=preview,
        confirmation_id="c1",
        expires_at_ms=now + 600_000,
        now_ms=now,
        symbol=symbol,
        admission=admission,
        quote=_quote(symbol=symbol, ts=now),
        bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
    )
    assert refused is None, refused
    claim = PaperClaim(
        preview_id=preview_id,
        confirmation_id="c1",
        mark=PaperMark(symbol, ENTRY, ENTRY, now, now),
        quote=_quote(symbol=symbol, ts=now),
        bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
        admission=admission,
        mode="dryrun",
        cfg_version=1,
        confirmed_at_ms=now,
        clock_ms=lambda: now,
    )
    write_guard_heartbeat(conn, now)
    result = admit_quick_entry(
        conn,
        venue="paper",
        account_fp=fp,
        symbol=symbol,
        holder="paper-entry",
        now_wall_ms=now,
        now_mono_ms=5_000_000,
        proposal=_proposal_for(preview_id, preview),
        reader=_admission_reader(conn, fp, clock_ms=lambda: now),
        paper_claim=claim,
    )
    assert result.ok, result.reason
    return preview_id


def _hooks(tmp_path: Path, db: Path, now: int) -> tuple[Any, ProtectHooks, Alerter]:
    alerter = Alerter(lambda text, **_kw: 1)
    mon = QuickMonitor(
        db,
        mode="on",
        factory=lambda *_a: (_ for _ in ()).throw(AssertionError("exchange reader")),
        alerter=alerter,
        clock=lambda: now,
        wait=None,
        guard_pass=run_guard_pass,
        feed_pass=lambda *_a, **_k: None,
    )
    hooks = _build_protect(mon)
    assert isinstance(hooks, ProtectHooks)
    return mon, hooks, alerter


def _pass(conn: Any, hooks: ProtectHooks, alerter: Alerter, now: int) -> None:
    run_guard_pass(
        conn,
        now_ms=now,
        guard_mode="on",
        factory=lambda *_a: (_ for _ in ()).throw(AssertionError("exchange reader")),
        alerter=alerter,
        protect=hooks,
    )
    _wait_idle(hooks)


def _armed(tmp_path: Path, name: str) -> tuple[Any, str, Path]:
    db = tmp_path / name
    conn = connect(tmp_path, db.name)
    fp = arm_paper_account(conn, label="paper-owner", now_ms=int(time.time() * 1000))
    _relax_policy(conn)
    _enable_quick_bot(conn)
    return conn, fp, db


@pytest.mark.parametrize("side", ["long", "short"])
def test_stop_fill_cleans_and_frees_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, f"sl-{side}.db")
    now = int(time.time() * 1000)
    intent = _admit(conn, fp, now=now, side=side)
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        _pass(conn, hooks, alerter, now)
        marks[SYMBOL] = "94.0" if side == "long" else "106.0"
        for _ in range(6):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
            state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent,)
            ).fetchone()
            if state is not None and str(state["state"]) == "CLEANED":
                break
        state = conn.execute("SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent,)).fetchone()
        assert state is not None and str(state["state"]) == "CLEANED"
        view = project(conn, "paper", fp, now_ms=now)
        intent_view = next(item for item in view.intents if item.intent_id == intent)
        assert intent_view.phase == "FLAT"
        assert intent_view.slot == 0
        assert intent_view.margin == 0
        fills = conn.execute(
            "SELECT price, realized_pnl, commission, qty_signed FROM assist_quick_fill WHERE intent_id=? AND leg!='entry'",
            (intent,),
        ).fetchall()
        assert len(fills) == 1
        assert Decimal(str(fills[0]["price"])) == Decimal(marks[SYMBOL])
        slots = conn.execute(
            """
            SELECT planned_slot, state FROM assist_quick_attempt
            WHERE intent_id=? AND planned_slot IS NOT NULL ORDER BY planned_slot
            """,
            (intent,),
        ).fetchall()
        assert [(str(r["planned_slot"]), str(r["state"])) for r in slots] == [
            ("c0", "ABORTED"),
            ("sl0", "ABORTED"),
            ("sl1", "ABORTED"),
        ]
        retired = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_planned_retire' AND intent_id=?",
            (intent,),
        ).fetchone()
        assert retired is not None and int(retired["n"]) == 1
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_third_admission_after_two_closed_trades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0", "ETHUSDT": "100.0"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "three.db")
    for key, value in (("quick_max_concurrent", "2"), ("quick_ledger_flat_settle_s", "30")):
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES (?, ?, 'test', 0)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )
    now = int(time.time() * 1000)
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        first = _admit(conn, fp, now=now, symbol="BTCUSDT")
        _pass(conn, hooks, alerter, now)
        marks["BTCUSDT"] = "94.0"
        for _ in range(6):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
        second = _admit(conn, fp, now=now, symbol="ETHUSDT")
        _pass(conn, hooks, alerter, now)
        marks["ETHUSDT"] = "94.0"
        for _ in range(6):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
        now = int(time.time() * 1000) + 31_000
        for _ in range(3):
            _pass(conn, hooks, alerter, now)
        third = _admit(conn, fp, now=now, symbol="BTCUSDT")
        assert first and second and third
        cleaned = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_intent WHERE venue='paper' AND state='CLEANED'"
        ).fetchone()
        assert cleaned is not None and int(cleaned["n"]) == 2
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_stale_missing_or_wrong_symbol_mark_does_not_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "stale.db")
    now = int(time.time() * 1000)
    intent = _admit(conn, fp, now=now)
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        _pass(conn, hooks, alerter, now)
        marks[SYMBOL] = "94.0"
        marks["_stale"] = "1"
        now = int(time.time() * 1000)
        _pass(conn, hooks, alerter, now)
        fills = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE intent_id=? AND leg!='entry'",
            (intent,),
        ).fetchone()
        assert fills is not None and int(fills["n"]) == 0
        state = conn.execute("SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent,)).fetchone()
        assert state is not None and str(state["state"]) != "CLEANED"
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_zero_signed_writes_on_paper_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    seen = _http(monkeypatch, {SYMBOL: "100.0"})
    _no_signed_or_exchange(monkeypatch)
    called = {"fenced": 0}

    def boom(*_a: Any, **_k: Any) -> Any:
        called["fenced"] += 1
        raise AssertionError("run_fenced_dispatch")

    monkeypatch.setattr("jarvise_assist.quick_live.repo.run_fenced_dispatch", boom)
    conn, fp, db = _armed(tmp_path, "zerosign.db")
    now = int(time.time() * 1000)
    _admit(conn, fp, now=now)
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        _pass(conn, hooks, alerter, now)
        rows = conn.execute(
            """
            SELECT dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                   dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
            FROM assist_quick_attempt WHERE venue='paper'
            """
        ).fetchall()
        assert rows
        for row in rows:
            assert all(row[name] is None for name in row.keys())
        assert called["fenced"] == 0
        assert all(item.startswith("GET ") for item in seen)
        reads = hooks._paper_reads(conn, fp)
        with pytest.raises(SignedWriteRefused):
            PaperAdapter(reads).market_order(
                symbol=SYMBOL, side="SELL", qty=QTY, reduce_only=True, client_id="x"
            )
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_guard_pass_events_only_while_armed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    _http(monkeypatch, {SYMBOL: "100.0"})
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "guard-pass.db")
    now = int(time.time() * 1000)
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        _pass(conn, hooks, alerter, now)
        before = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='guard_pass'"
        ).fetchone()
        assert before is not None and int(before["n"]) == 0
        _admit(conn, fp, now=now)
        _pass(conn, hooks, alerter, now)
        after = conn.execute("SELECT detail_json FROM assist_quick_event WHERE kind='guard_pass'").fetchall()
        assert after
        detail = json.loads(after[-1]["detail_json"])
        assert detail["armed"] >= 1
        assert "started_ms" in detail and "finished_ms" in detail and "ok" in detail
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_tp1_partial_then_breakeven_then_tp2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "tp.db")
    now = int(time.time() * 1000)
    intent = _admit(conn, fp, now=now, cfg={"quick_tp1_close_pct": "30"})
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        for _ in range(4):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
        tps = conn.execute(
            """
            SELECT detail_json FROM assist_quick_event
            WHERE kind='paper_order' AND intent_id=? ORDER BY id
            """,
            (intent,),
        ).fetchall()
        legs = {json.loads(r["detail_json"]).get("leg") for r in tps}
        assert "tp1" in legs and "tp2" in legs
        marks[SYMBOL] = "105.0"
        for _ in range(6):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
        residual = conn.execute(
            "SELECT COALESCE(SUM(CAST(qty_signed AS REAL)), 0) AS q FROM assist_quick_fill WHERE intent_id=?",
            (intent,),
        ).fetchone()
        assert residual is not None and Decimal(str(residual["q"])) == Decimal("0.7")
        stops = [
            json.loads(r["detail_json"])
            for r in conn.execute(
                "SELECT detail_json FROM assist_quick_event WHERE kind='paper_order' AND intent_id=? ORDER BY id",
                (intent,),
            )
        ]
        live_stops = [s for s in stops if s.get("leg") == "sl" and s.get("status") == "NEW"]
        assert live_stops
        assert Decimal(str(live_stops[-1]["trigger"])) >= Decimal("100")
        marks[SYMBOL] = "110.0"
        for _ in range(6):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
            state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent,)
            ).fetchone()
            if state is not None and str(state["state"]) == "CLEANED":
                break
        state = conn.execute("SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent,)).fetchone()
        assert state is not None and str(state["state"]) == "CLEANED"
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_second_symbol_admitted_while_first_has_resting_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0", "ETHUSDT": "100.0"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "two.db")
    now = int(time.time() * 1000)
    first = _admit(conn, fp, now=now, symbol="BTCUSDT")
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        for _ in range(4):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
        live = conn.execute(
            """
            SELECT COUNT(*) AS n FROM assist_quick_event
            WHERE kind='paper_order' AND intent_id=?
            """,
            (first,),
        ).fetchone()
        assert live is not None and int(live["n"]) >= 1
        second = _admit(conn, fp, now=now, symbol="ETHUSDT")
        assert second
        opened = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_intent WHERE venue='paper' AND state!='CLEANED'"
        ).fetchone()
        assert opened is not None and int(opened["n"]) == 2
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_restart_does_not_duplicate_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "restart.db")
    now = int(time.time() * 1000)
    intent = _admit(conn, fp, now=now)
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    for _ in range(4):
        now = int(time.time() * 1000)
        _pass(conn, hooks, alerter, now)
    hooks.shutdown()
    conn.close()
    conn = connect(tmp_path, db.name)
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        before = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_order' AND intent_id=?",
            (intent,),
        ).fetchone()
        _pass(conn, hooks, alerter, now)
        _pass(conn, hooks, alerter, now)
        after = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_order' AND intent_id=?",
            (intent,),
        ).fetchone()
        assert before is not None and after is not None
        assert int(after["n"]) == int(before["n"])
        marks[SYMBOL] = "94.0"
        for _ in range(6):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
        state = conn.execute("SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent,)).fetchone()
        assert state is not None and str(state["state"]) == "CLEANED"
        fills = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE intent_id=? AND leg!='entry'",
            (intent,),
        ).fetchone()
        assert fills is not None and int(fills["n"]) == 1
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_used_slot_and_demo_rows_are_not_retired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "retire.db")
    now = int(time.time() * 1000)
    intent = _admit(conn, fp, now=now)
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, state, planned_slot,
            planned_used, client_order_id, created_at_ms, updated_at_ms
        ) VALUES ('demo-sl0', 'demo-intent', 'demo', 'demo-fp', 'BTCUSDT', 'sl', 'PLANNED', 'sl0',
                  0, 'jv-demo-sl0', ?, ?)
        """,
        (now, now),
    )
    conn.commit()
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        _pass(conn, hooks, alerter, now)
        used = conn.execute(
            """
            SELECT state FROM assist_quick_attempt
            WHERE intent_id=? AND leg='sl' AND planned_slot IS NULL
            """,
            (intent,),
        ).fetchone()
        assert used is not None and str(used["state"]) != "ABORTED"
        marks[SYMBOL] = "94.0"
        for _ in range(6):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
        demo = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='demo-sl0'").fetchone()
        assert demo is not None and str(demo["state"]) == "PLANNED"
        used_after = conn.execute(
            """
            SELECT state FROM assist_quick_attempt
            WHERE intent_id=? AND leg='sl' AND planned_slot IS NULL
            """,
            (intent,),
        ).fetchone()
        assert used_after is not None and str(used_after["state"]) != "ABORTED"
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_resting_paper_orders_leave_main_paths_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {"DOGEUSDT": "0.08"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn = open_db(tmp_path / "main-iso-exits.db")
    db = tmp_path / "main-iso-exits.db"
    try:
        live = set_account_label(
            conn,
            venue="live",
            label="123456",
            trade_key_fp="6f9a0b10275f4e7e1d9ba6385a734978",
            read_key_fp="43cf4aea3bcb70b68e827467886886f2",
            now_ms=int(time.time() * 1000),
        )
        assert live.account_fp
        before_ids = quick_sweep_exempt_ids(conn, symbol="DOGEUSDT")
        before_live = quick_inflight(conn, "live", live.account_fp, int(time.time() * 1000))
        before_ledger = load_bot_ledger(conn, now_ms=int(time.time() * 1000), venue="live")
        intent = _admit_doge_paper(conn)
        now = int(time.time() * 1000)
        _mon, hooks, alerter = _hooks(tmp_path, db, now)
        for _ in range(4):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
        orders = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_order' AND intent_id=?",
            (intent,),
        ).fetchone()
        assert orders is not None and int(orders["n"]) >= 1
        assert quick_sweep_exempt_ids(conn, symbol="DOGEUSDT") == before_ids
        assert quick_inflight(conn, "live", live.account_fp, int(time.time() * 1000)) == before_live
        assert load_bot_ledger(conn, now_ms=int(time.time() * 1000), venue="live") == before_ledger
        hooks.shutdown()
    finally:
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_time_stop_closes_from_samples_and_klines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    marks = {SYMBOL: "100.0"}
    _http(monkeypatch, marks)
    _no_signed_or_exchange(monkeypatch)
    conn, fp, db = _armed(tmp_path, "timestop.db")
    for key, value in (("quick_time_stop_tf", "1m"), ("quick_time_stop_minutes", "5")):
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES (?, ?, 'test', 0)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )
    conn.execute(
        """
        INSERT INTO assist_quick_config (key, value, updated_at_ms)
        VALUES ('quick_time_stop_candles', '5', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """
    )
    now = int(time.time() * 1000)
    fill_ms = now - 6 * 60_000
    intent = _admit(conn, fp, now=fill_ms)
    stamp = fill_ms
    while stamp <= now:
        conn.execute(
            """
            INSERT INTO assist_quick_event (
                intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
            ) VALUES (?, NULL, 'paper', ?, 'protect_mfe', NULL, ?, ?)
            """,
            (intent, SYMBOL, json.dumps({"mark": "100.0", "ts_ms": stamp}), stamp),
        )
        stamp += 5_000
    conn.commit()
    _mon, hooks, alerter = _hooks(tmp_path, db, now)
    try:
        for _ in range(8):
            now = int(time.time() * 1000)
            _pass(conn, hooks, alerter, now)
            state = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent,)
            ).fetchone()
            if state is not None and str(state["state"]) == "CLEANED":
                break
        fills = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE intent_id=? AND leg!='entry'",
            (intent,),
        ).fetchone()
        assert fills is not None and int(fills["n"]) >= 1
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()
