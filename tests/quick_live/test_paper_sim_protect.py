"""Simulator-created paper longs and shorts reach a verified journal stop."""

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
from jarvise_assist.quick_live.guard import run_guard_pass
from jarvise_assist.quick_live.ledger import admit_quick_entry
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

SYMBOL = "BTCUSDT"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _public_http(monkeypatch: pytest.MonkeyPatch) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        url = request.url
        assert request.method == "GET"
        assert "x-mbx-apikey" not in request.headers
        if url.path == "/fapi/v1/premiumIndex":
            return httpx.Response(
                200, json={"symbol": SYMBOL, "markPrice": "100.0", "time": int(time.time() * 1000)}
            )
        if url.path == "/fapi/v1/ticker/price":
            return httpx.Response(200, json={"symbol": SYMBOL, "price": "100.0"})
        if url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=EXCHANGE_INFO)
        pytest.fail(f"unexpected HTTP GET {url}")

    guarded_init = httpx.Client.__init__
    transport = httpx.MockTransport(reply)

    def with_mock(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        assert "transport" not in kwargs
        guarded_init(self, *args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_mock)


def _admit_sim(conn: Any, *, side: str, now: int) -> str:
    fp = arm_paper_account(conn, label="paper-owner", now_ms=now)
    _relax_policy(conn)
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_bot_enabled', 'on', 'test', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """
    )
    conn.commit()
    stop = Decimal("95") if side == "long" else Decimal("105")
    preview_id = new_preview_id()
    preview = _preview_body(fp, side=side, stop=stop)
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
        symbol=SYMBOL,
        admission=admission,
        quote=_quote(ts=now),
        bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
    )
    assert refused is None, refused
    claim = PaperClaim(
        preview_id=preview_id,
        confirmation_id="c1",
        mark=PaperMark(SYMBOL, ENTRY, ENTRY, now, now),
        quote=_quote(ts=now),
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
        symbol=SYMBOL,
        holder="paper-entry",
        now_wall_ms=now,
        now_mono_ms=5_000_000,
        proposal=_proposal_for(preview_id, preview),
        reader=_admission_reader(conn, fp, clock_ms=lambda: now),
        paper_claim=claim,
    )
    assert result.ok, result.reason
    fill = conn.execute(
        "SELECT qty_signed FROM assist_quick_fill WHERE intent_id=?", (preview_id,)
    ).fetchone()
    assert fill is not None
    signed = Decimal(str(fill["qty_signed"]))
    assert signed == (QTY if side == "long" else -QTY)
    water = conn.execute(
        """
        SELECT last_trade_id FROM assist_quick_ledger_watermark
        WHERE venue='paper' AND symbol=? AND stream='trades'
        """,
        (SYMBOL,),
    ).fetchone()
    assert water is not None and int(water["last_trade_id"]) >= 1
    return preview_id


def _checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, side: str) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    _public_http(monkeypatch)
    built = _no_signed_or_exchange(monkeypatch)
    now = int(time.time() * 1000)
    db = tmp_path / f"paper-{side}.db"
    conn = connect(tmp_path, db.name)
    preview_id = _admit_sim(conn, side=side, now=now)
    texts: list[str] = []
    alerter = Alerter(lambda text, **_kw: texts.append(text) or 1)

    def no_reader(*_a: Any) -> Any:
        built.append("reader_factory")
        pytest.fail("the exchange reader factory was used on the paper path")

    mon = QuickMonitor(
        db,
        mode="on",
        factory=no_reader,
        alerter=alerter,
        clock=lambda: now,
        wait=None,
        guard_pass=run_guard_pass,
        feed_pass=lambda *_a, **_k: None,
    )
    hooks = _build_protect(mon)
    assert isinstance(hooks, ProtectHooks)
    try:
        run_guard_pass(conn, now_ms=now, guard_mode="on", factory=no_reader, alerter=alerter, protect=hooks)
        _wait_idle(hooks)
        stored = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind='paper_stop' AND intent_id=?",
            (preview_id,),
        ).fetchall()
        assert stored == []
        orders = conn.execute(
            """
            SELECT detail_json FROM assist_quick_event
            WHERE kind='paper_order' AND intent_id=? ORDER BY id
            """,
            (preview_id,),
        ).fetchall()
        assert orders
        stop = json.loads(orders[0]["detail_json"])
        assert stop["kind"] == "algo"
        assert stop["side"] == ("SELL" if side == "long" else "BUY")
        assert Decimal(stop["qty"]) == QTY
        assert Decimal(stop["trigger"]) == (Decimal("95") if side == "long" else Decimal("105"))
        assert stop["status"] == "NEW"
        placed = conn.execute(
            """
            SELECT state, terminal_outcome, dispatch_signed_ts_ms
            FROM assist_quick_attempt
            WHERE intent_id=? AND leg='sl' AND planned_slot IS NULL
            """,
            (preview_id,),
        ).fetchone()
        assert placed is not None
        assert placed["dispatch_signed_ts_ms"] is None
        restore = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind='protect_restore' ORDER BY id"
        ).fetchall()
        steps = [json.loads(row["detail_json"]).get("step") for row in restore]
        assert "ok" in steps
        assert built == []
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()


def test_simulator_long_reaches_verified_journal_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _checkpoint(tmp_path, monkeypatch, side="long")


def test_simulator_short_reaches_verified_journal_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _checkpoint(tmp_path, monkeypatch, side="short")
