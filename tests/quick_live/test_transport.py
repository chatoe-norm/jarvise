"""Clock, exchangeInfo cache, settings, and rate recording. MockTransport only."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import Clock, connect

from jarvise_assist.quick_live.errors import CLOCK
from jarvise_assist.quick_live.ledger import (
    LedgerIoError,
    _ledger_tx,
    rate_block_reason,
    record_rate_observation,
    resolve_ledger_settings,
)
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.settings_inert import inert_int
from jarvise_assist.quick_live.transport import (
    NO_CLOCK_ENTRY,
    SKEW_ENTRY,
    QuickReadError,
    QuickTransport,
    clock_offset,
    entry_clock_ok,
)
from jarvise_assist.quick_live.transport_settings import (
    build_transport_settings,
    resolve_transport_settings,
)
from jarvise_exchange.binance_spot import BinanceAuth

pytestmark = pytest.mark.usefixtures("_no_socket")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def test_clock_offset_uses_midpoint_and_half_rtt() -> None:
    estimate = clock_offset(1000, 100, 300, 0, 40)
    assert estimate.offset_ms == 800
    assert estimate.rtt_ms == 40
    assert estimate.uncertainty_ms == 20
    assert estimate.server_ms == 1000
    assert estimate.synced_mono_ms == 40


def test_skew_gate_boundary() -> None:
    settings = build_transport_settings()
    cap = settings.max_clock_skew_ms
    at_cap = clock_offset(cap, 0, 0, 0, 0)
    over = clock_offset(cap + 1, 0, 0, 0, 0)
    with_band = clock_offset(cap - 100, 0, 0, 0, 200)
    assert entry_clock_ok(at_cap, settings) is True
    assert entry_clock_ok(over, settings) == SKEW_ENTRY
    assert entry_clock_ok(with_band, settings) is True
    assert entry_clock_ok(clock_offset(cap - 99, 0, 0, 0, 200), settings) == SKEW_ENTRY
    assert entry_clock_ok(None, settings) == NO_CLOCK_ENTRY
    tighter = replace(settings, max_clock_skew_ms=200)
    assert entry_clock_ok(clock_offset(150, 0, 0, 0, 0), tighter) is True
    assert entry_clock_ok(clock_offset(201, 0, 0, 0, 0), tighter) == SKEW_ENTRY


def test_defaults_satisfy_the_transport_invariant() -> None:
    settings = build_transport_settings()
    assert settings.recv_window_ms == inert_int("quick_recv_window_ms")
    assert settings.write_recv_window_ms == inert_int("quick_write_recv_window_ms")
    assert settings.write_timeout_s == inert_int("quick_write_timeout_s")
    assert settings.probe_limit_dev_pct == inert_int("quick_probe_limit_dev_pct")
    assert settings.write_timeout_s * 1000 <= settings.write_recv_window_ms
    assert settings.dispatch_valid_ms >= settings.write_recv_window_ms


def test_garbled_override_falls_back_and_illegal_pair_is_refused(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_recv_window_ms', 'nope', 'test', 1)
        """
    )
    conn.commit()
    assert resolve_transport_settings(conn).recv_window_ms == inert_int("quick_recv_window_ms")
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_write_timeout_s', '10', 'test', 1),
               ('quick_write_recv_window_ms', '500', 'test', 1)
        """
    )
    conn.commit()
    with pytest.raises(ValueError, match="transport invariant"):
        resolve_transport_settings(conn)
    fresh = connect(tmp_path, "set.db")
    with pytest.raises(ValueError, match="transport invariant"):
        set_inert_override(fresh, "quick_write_timeout_s", 10, 1)
    row = fresh.execute(
        "SELECT 1 FROM assist_quick_inert_setting WHERE key='quick_write_timeout_s'"
    ).fetchone()
    assert row is None


def _client(handler: httpx.MockTransport) -> httpx.Client:  # type: ignore[type-arg]
    return httpx.Client(transport=handler, trust_env=False)


def test_lazy_resync_and_read_clock_error(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    calls: list[str] = []
    positions = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        positions["n"] += 1
        if positions["n"] == 1:
            return httpx.Response(400, json={"code": -1021, "msg": "Timestamp for this request is outside"})
        return httpx.Response(200, json=[])

    transport = QuickTransport(
        base_url="https://quick.test",
        client=_client(httpx.MockTransport(handler)),
        venue="demo",
        conn=connect(tmp_path),
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    auth = BinanceAuth(api_key="read-key", hmac_secret="read-secret")
    with pytest.raises(QuickReadError) as raised:
        transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert raised.value.category == CLOCK
    assert calls == [
        "GET /fapi/v1/time",
        "GET /fapi/v3/positionRisk",
        "GET /fapi/v1/time",
    ]
    calls.clear()
    transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert calls == ["GET /fapi/v3/positionRisk"]
    ttl = inert_int("quick_time_sync_min") * 60 * 1000
    clock.mono = ttl - 1
    calls.clear()
    transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert calls == ["GET /fapi/v3/positionRisk"]
    clock.mono = ttl
    calls.clear()
    transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert calls[0] == "GET /fapi/v1/time"


def test_exchange_info_refreshes_on_ttl_and_once_per_force(tmp_path: Path) -> None:
    clock = Clock(1, 0)
    calls: list[str] = []
    info = {
        "rateLimits": [
            {"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 2400},
        ],
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    {"filterType": "PERCENT_PRICE", "multiplierUp": "1.05", "multiplierDown": "0.95"},
                ],
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=info)

    settings = replace(build_transport_settings(), ratelimit_refresh_min=5)
    transport = QuickTransport(
        base_url="https://quick.test",
        client=_client(httpx.MockTransport(handler)),
        venue="demo",
        conn=connect(tmp_path),
        settings=settings,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    from decimal import Decimal

    limits = transport.symbol_limits("BTCUSDT")
    assert limits.tick_size == Decimal("0.10")
    assert limits.min_qty == Decimal("0.001")
    assert limits.percent_up == Decimal("1.05")
    transport.symbol_limits("BTCUSDT")
    transport.ensure_exchange_info(force=True)
    transport.ensure_exchange_info(force=True)
    assert calls.count("/fapi/v1/exchangeInfo") == 2
    clock.mono = settings.ratelimit_refresh_min * 60 * 1000
    transport.symbol_limits("BTCUSDT")
    assert calls.count("/fapi/v1/exchangeInfo") == 3
    assert transport.rate_limits()[0].limit_value == 2400


def test_rate_headers_cooldown_and_no_io_inside_a_ledger_tx(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    conn = connect(tmp_path)
    seen: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        return httpx.Response(
            200,
            json=[],
            headers={"X-MBX-USED-WEIGHT-1M": "7", "X-MBX-ORDER-COUNT-10S": "2"},
        )

    from jarvise_assist.quick_live import transport as transport_mod

    real = transport_mod.record_rate_observation

    def spy(conn_arg: object, **kwargs: object) -> object:
        seen.append(bool(getattr(conn_arg, "in_transaction", True)))
        return real(conn_arg, **kwargs)  # type: ignore[arg-type]

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(transport_mod, "record_rate_observation", spy)
    try:
        transport = QuickTransport(
            base_url="https://quick.test",
            client=_client(httpx.MockTransport(handler)),
            venue="demo",
            conn=conn,
            account_fp="quick",
            wall_ms=clock.wall_ms,
            mono_ms=clock.mono_ms,
        )
        auth = BinanceAuth(api_key="read-key", hmac_secret="read-secret")
        assert transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")]) == []
    finally:
        monkeypatch.undo()
    assert seen == [False]
    weight = conn.execute(
        """
        SELECT used, limit_value FROM assist_quick_rate_state
        WHERE venue='demo' AND kind='ip_weight' AND interval_s=60
        """
    ).fetchone()
    orders = conn.execute(
        """
        SELECT used FROM assist_quick_rate_state
        WHERE venue='demo' AND kind='account_orders' AND interval_s=10
        """
    ).fetchone()
    assert weight is not None and int(weight["used"]) == 7 and int(weight["limit_value"]) == 7
    assert orders is not None and int(orders["used"]) == 2
    settings = resolve_ledger_settings(None, conn)
    with _ledger_tx(conn, settings):
        with pytest.raises(LedgerIoError):
            record_rate_observation(conn, venue="demo", now_ms=clock.wall, windows=())
        with pytest.raises(LedgerIoError):
            transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])

    def limited(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        return httpx.Response(
            429,
            json={"code": -1003, "msg": "Too many requests"},
            headers={"Retry-After": "2", "X-MBX-USED-WEIGHT-1M": "8"},
        )

    limited_transport = QuickTransport(
        base_url="https://quick.test",
        client=_client(httpx.MockTransport(limited)),
        venue="demo",
        conn=conn,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    with pytest.raises(QuickReadError) as raised:
        limited_transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert raised.value.category == "RATE_COOLDOWN"
    assert rate_block_reason(conn, "demo", clock.wall) == "rate_cooldown"
    with pytest.raises(QuickReadError):
        limited_transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "ETHUSDT")])
