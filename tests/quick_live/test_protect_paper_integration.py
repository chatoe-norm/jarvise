"""Production path for a stamped paper row, end to end, with nothing of ours stubbed.

Real SQLite rows (the stamp, the intent, the plan, a terminal entry attempt and a
fill the ledger attributes) go through ``QuickMonitor`` -> ``_build_protect`` ->
``run_guard_pass`` -> ``ProtectHooks`` -> the real ledger projection and ingest ->
``restore_stop`` -> ``PaperAdapter`` -> one stored, verified ``paper_stop``.

Only two outside edges are replaced: the public HTTP transport (under the real ``get_json``) and the signed-adapter constructor, which fails the
test if anything calls it. ``ledger.project``, ``ingest_symbol_read`` and the
hook's route and reader wiring are production code.
"""

from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import arm, connect

from jarvise_assist.quick_live import client, guard
from jarvise_assist.quick_live import monitor as monitor_mod
from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.guard import run_guard_pass
from jarvise_assist.quick_live.monitor import QuickMonitor, _build_protect
from jarvise_assist.quick_live.protect_pool import ProtectHooks
from jarvise_assist.quick_live.repo import set_intent_state

VENUE = "paper"
SYMBOL = "BTCUSDT"
INTENT = "aei_paper0123456"
ATTEMPT = "att-paper-entry"

EXCHANGE_INFO = {
    "rateLimits": [],
    "symbols": [
        {
            "symbol": SYMBOL,
            "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        }
    ],
}


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _seed_paper_trade(conn: Any, fp: str, *, now: int, qty: str = "1") -> None:
    """A stamped, filled paper long as the entry path leaves it. No ledger call."""
    conn.execute(
        """
        INSERT INTO assist_exec_intent (id, kind, symbol, side, preview_json, created_at_ms, expires_at_ms, status)
        VALUES (?, 'entry', ?, 'long', '{"stop": "95", "entry": "100"}', ?, ?, 'confirmed')
        """,
        (INTENT, SYMBOL, now - 60_000, now + 60_000),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_identity (
            intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
            credential_era, origin, cfg_version, position_gen, audit_degraded, symbol, stamped_at_ms
        ) VALUES (?, ?, ?, 't', 'r', 'tk', 'rk', 0, 'quick', 1, 0, 0, ?, ?)
        """,
        (INTENT, VENUE, fp, SYMBOL, now - 50_000),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent_plan (
            intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u, planned_margin,
            planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms
        ) VALUES (?, ?, ?, ?, 'long', ?, '5', '10', 1, '100', 0, ?)
        """,
        (INTENT, VENUE, fp, SYMBOL, qty, now - 55_000),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, state, terminal_outcome,
            client_order_id, exchange_order_id, created_at_ms, updated_at_ms
        ) VALUES (?, ?, ?, ?, ?, 'entry', 'TERMINAL', 'FILLED', 'cid-paper-entry', 'paper-order-1', ?, ?)
        """,
        (ATTEMPT, INTENT, VENUE, fp, SYMBOL, now - 50_000, now - 49_000),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_order_ref (
            venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role, created_at_ms
        ) VALUES (?, ?, ?, 'regular', 'paper-order-1', ?, ?, 'created', ?)
        """,
        (VENUE, fp, SYMBOL, ATTEMPT, INTENT, now - 49_000),
    )
    # The cursors an earlier ingest of that fill leaves: the ledger's conservation
    # check sums stored fills up to the trades cursor, so the cursor must cover trade 1.
    for stream, last_trade in (("positions", None), ("trades", 1)):
        conn.execute(
            """
            INSERT INTO assist_quick_ledger_watermark (
                venue, account_fp, symbol, stream, server_ts, last_trade_id, applied_trade_id, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (VENUE, fp, SYMBOL, stream, now - 49_000, last_trade, last_trade, now - 49_000),
        )
    conn.execute(
        """
        INSERT INTO assist_quick_fill (
            venue, account_fp, symbol, trade_id, order_id, qty_signed, price, realized_pnl,
            commission, commission_asset, event_ts_ms, intent_id, attempt_id, leg, first_seen_at_ms
        ) VALUES (?, ?, ?, 1, 'paper-order-1', ?, '100', '0', '0', 'USDT', ?, ?, ?, 'entry', ?)
        """,
        (VENUE, fp, SYMBOL, qty, now - 49_000, INTENT, ATTEMPT, now - 49_000),
    )
    conn.commit()
    set_intent_state(
        conn,
        intent_id=INTENT,
        venue=VENUE,
        account_fp=fp,
        symbol=SYMBOL,
        state="OPEN",
        position_flat=False,
        now_ms=now - 48_000,
    )


def _public_http(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer the two public GETs the paper inputs make. Anything else fails the test."""
    urls: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        url = request.url
        urls.append(str(url))
        assert request.method == "GET"
        assert "x-mbx-apikey" not in request.headers
        if url.path == "/fapi/v1/premiumIndex":
            assert dict(url.params) == {"symbol": SYMBOL}
            return httpx.Response(200, json={"symbol": SYMBOL, "markPrice": "100.0"})
        if url.path == "/fapi/v1/exchangeInfo":
            assert not url.params
            return httpx.Response(200, json=EXCHANGE_INFO)
        pytest.fail(f"unexpected HTTP GET {url}")

    guarded_init = httpx.Client.__init__
    transport = httpx.MockTransport(reply)

    def with_mock(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        assert "transport" not in kwargs
        guarded_init(self, *args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_mock)
    return urls


def _no_signed_or_exchange(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    built: list[str] = []

    def refuse(label: str) -> Any:
        def _refused(*_a: Any, **_k: Any) -> Any:
            built.append(label)
            raise AssertionError(f"{label} constructed on the paper path")

        return _refused

    monkeypatch.setattr(client.BinanceAdapter, "__init__", refuse("BinanceAdapter"))
    monkeypatch.setattr(guard, "default_reader_factory", refuse("default_reader_factory"))
    from jarvise_assist.quick_live import cli

    monkeypatch.setattr(cli, "build_clear_external_reader", refuse("build_clear_external_reader"))
    return built


def _wait_idle(hooks: ProtectHooks) -> None:
    pool = hooks._pool
    if pool is not None:
        pool.shutdown(wait=True)
        hooks._pool = None


def test_a_real_stamped_paper_row_reaches_a_verified_stored_stop_through_the_guard_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    urls = _public_http(monkeypatch)
    built = _no_signed_or_exchange(monkeypatch)
    now = int(time.time() * 1000)

    conn = connect(tmp_path, "paper-prod.db")
    fp = str(arm(conn, venue=VENUE, now_ms=now - 100_000).account_fp)
    _seed_paper_trade(conn, fp, now=now)
    texts: list[str] = []
    alerter = Alerter(lambda text, **_kw: texts.append(text) or 1)

    def no_reader(*_a: Any) -> Any:
        built.append("reader_factory")
        pytest.fail("the exchange reader factory was used on the paper path")

    mon = QuickMonitor(
        tmp_path / "paper-prod.db",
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
            "SELECT detail_json FROM assist_quick_event WHERE kind='paper_stop' AND intent_id=?", (INTENT,)
        ).fetchall()
        assert len(stored) == 1
        stop = json.loads(stored[0]["detail_json"])
        assert stop["side"] == "SELL"
        assert Decimal(stop["qty"]) == Decimal("1")
        assert Decimal(stop["trigger"]) == Decimal("95")
        checkpoint = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind='protect_paper' ORDER BY id"
        ).fetchall()
        steps = [json.loads(row["detail_json"]) for row in checkpoint]
        assert [(s["status"], s["detail"]) for s in steps] == [("dry_run", "verified")]

        # A second pass reads the stored stop as cover and writes nothing new.
        run_guard_pass(
            conn, now_ms=now + 1000, guard_mode="on", factory=no_reader, alerter=alerter, protect=hooks
        )
        _wait_idle(hooks)
        again = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_stop' AND intent_id=?", (INTENT,)
        ).fetchone()
        assert again["n"] == 1

        # Nothing signed, nothing exchange-side, no order attempt beyond the seeded entry.
        assert built == []
        attempts = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_attempt").fetchone()
        assert attempts["n"] == 1
        assert any("premiumIndex" in u for u in urls) and any("exchangeInfo" in u for u in urls)
        assert all(("premiumIndex" in u or "exchangeInfo" in u) for u in urls)
    finally:
        hooks.shutdown()
        conn.close()
        monitor_mod._GUARD_LOGGED.clear()
