"""BinanceAdapter presign path. MockTransport only. No real socket."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from tests.quick_live.fake_binance import FakeBinance
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import READ_FP, TRADE_FP, Clock, arm, attempt, connect

from jarvise_assist.quick_live.client import (
    BinanceAdapter,
    DispatchContext,
    PaperAdapter,
    QuickReadError,
    QuickTransportError,
    SignedWriteRefused,
    UnfencedWrite,
)
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.ledger import RateWindow, apply_exchange_limit
from jarvise_assist.quick_live.repo import (
    acquire_symbol_lease,
    release_lease,
    signed_payload_hash,
)
from jarvise_assist.quick_live.settings_inert import inert_int
from jarvise_assist.quick_live.transport import DEMO_FAPI_BASE, LIVE_FAPI_BASE, QuickTransport, sign_form
from jarvise_assist.venue_window import VENUE_WINDOW_MSG, BlockedWrite
from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_ingest.db import open_db

pytestmark = pytest.mark.usefixtures("_no_socket")

_INFO = {
    "rateLimits": [
        {"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "limit": 2400},
        {"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": 10, "limit": 300},
    ],
    "symbols": [
        {
            "symbol": "BTCUSDT",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        }
    ],
}


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


class Capture:
    def __init__(self, handler: object) -> None:
        self.inner = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)  # type: ignore[arg-type]
        self.timeouts: list[tuple[str, object]] = []

    def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        self.timeouts.append((method, kwargs.get("timeout")))
        return self.inner.request(method, url, **kwargs)

    def close(self) -> None:
        self.inner.close()


def _query(request: httpx.Request) -> bytes:
    return request.url.raw_path.split(b"?", 1)[1]


def _allow(venue: str = "demo") -> BlockedWrite:
    return BlockedWrite(
        origin="quick",
        venue=venue,
        trade_key_fp=TRADE_FP,
        read_key_fp=READ_FP,
        expected_trade_fp=TRADE_FP,
        expected_read_fp=READ_FP,
    )


def _ready(tmp_path: Path, venue: str = "live"):
    conn = connect(tmp_path)
    armed = arm(conn, venue=venue)
    fp = armed.account_fp or ""
    clock = Clock(1_700_000_000_000, 5_000_000)
    grant = acquire_symbol_lease(
        conn, venue, fp, "BTCUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
    )
    assert grant.ok and grant.expires_mono_ms is not None and grant.epoch is not None
    return conn, fp, clock, grant


def _adapter(conn, clock: Clock, handler: object, venue: str, fp: str) -> tuple[BinanceAdapter, Capture]:
    capture = Capture(handler)
    transport = QuickTransport(
        base_url=DEMO_FAPI_BASE if venue == "demo" else LIVE_FAPI_BASE,
        client=capture,  # type: ignore[arg-type]
        venue=venue,
        conn=conn,
        account_fp=fp,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    auth = BinanceAuth(api_key="trade-key-demo", hmac_secret="trade-secret-demo")
    read = BinanceAuth(api_key="read-key-demo", hmac_secret="read-secret-demo")
    return BinanceAdapter(transport, conn=conn, trade_auth=auth, read_auth=read), capture


def _routes(clock: Clock, orders: list[httpx.Response]) -> tuple[list[httpx.Request], object]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return orders.pop(0)
        if path == "/fapi/v1/order":
            return orders.pop(0) if orders else httpx.Response(200, json={"status": "FILLED"})
        return httpx.Response(200, json=[])

    return seen, handler


def _send(
    adapter: BinanceAdapter,
    fp: str,
    venue: str = "live",
    allow: BlockedWrite | None = None,
    **kwargs: object,
) -> dict[str, object]:
    spec = attempt(account_fp=fp, venue=venue, **kwargs)  # type: ignore[arg-type]
    body = adapter.market_order(
        symbol="BTCUSDT",
        side="BUY",
        qty=Decimal("0.001"),
        client_id=spec.client_order_id,
        dispatch=DispatchContext(
            spec=spec,
            allow=allow if allow is not None else _allow("demo" if venue == "demo" else "live"),
        ),
    )
    return body


def test_sign_once_wire_bytes_match_the_hash_and_windows_differ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    signs = {"n": 0}
    real = sign_form

    def counting(*args: object, **kwargs: object) -> bytes:
        signs["n"] += 1
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("jarvise_assist.quick_live.client.sign_form", counting)
    seen, handler = _routes(clock, [httpx.Response(200, json={"status": "FILLED", "orderId": 7})])
    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    body = _send(adapter, fp)
    assert body["status"] == "FILLED"
    assert signs["n"] == 1
    post = next(request for request in seen if request.method == "POST")
    wire = _query(post)
    row = conn.execute(
        "SELECT dispatch_payload_hash, dispatch_recv_window_ms FROM assist_quick_attempt WHERE attempt_id='attempt-1'"
    ).fetchone()
    assert row is not None
    assert signed_payload_hash(wire) == row["dispatch_payload_hash"]
    assert wire.count(b"signature=") == 1
    assert f"recvWindow={inert_int('quick_write_recv_window_ms')}".encode() in wire
    position = adapter.position_risk(symbol="BTCUSDT")
    assert position == []
    got = next(request for request in seen if request.url.path == "/fapi/v3/positionRisk")
    assert f"recvWindow={inert_int('quick_recv_window_ms')}".encode() in _query(got)
    assert b"symbol=BTCUSDT" in _query(got)
    write_s = float(inert_int("quick_write_timeout_s"))
    read_s = float(inert_int("quick_http_timeout_s"))
    posted = next(item for item in capture.timeouts if item[0] == "POST")
    read = next(item for item in capture.timeouts if item[0] == "GET")
    assert isinstance(posted[1], httpx.Timeout)
    assert posted[1].connect == write_s
    assert posted[1].read == write_s and posted[1].write == write_s and posted[1].pool == write_s
    assert isinstance(read[1], httpx.Timeout)
    assert read[1].connect == read_s and read[1].read == read_s
    with pytest.raises(QuickTransportError) as stale:
        _send(adapter, fp)
    assert stale.value.sent is False
    assert stale.value.reason == "stale_attempt"
    assert signs["n"] == 1
    assert sum(1 for request in seen if request.method == "POST") == 1
    capture.close()


def test_unfenced_persist_failure_and_lease_loss_send_nothing(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    seen, handler = _routes(clock, [httpx.Response(200, json={"status": "FILLED", "orderId": 1})])
    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    with pytest.raises(UnfencedWrite):
        adapter.market_order(symbol="BTCUSDT", side="BUY", qty=Decimal("0.001"), client_id="cid-1")
    assert seen == []
    with pytest.raises(QuickReadError) as missing:
        adapter.position_risk()
    assert "สัญลักษณ์" in str(missing.value)
    assert seen == []
    conn.execute("PRAGMA query_only = ON")
    with pytest.raises(QuickTransportError) as failed:
        _send(adapter, fp)
    assert failed.value.sent is False
    assert failed.value.reason == "persist_failed"
    assert not any(request.method == "POST" for request in seen)
    conn.execute("PRAGMA query_only = OFF")

    def lose() -> None:
        clock.mono = int(grant.expires_mono_ms or 0)

    spec = attempt(account_fp=fp, attempt_id="attempt-lease", client_order_id="cid-lease")
    with pytest.raises(QuickTransportError) as leased:
        adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id=spec.client_order_id,
            dispatch=DispatchContext(spec=spec, allow=_allow("live"), _after_persist=lose),
        )
    assert leased.value.sent is False
    assert leased.value.reason == "fence"
    row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-lease'").fetchone()
    assert row is not None and row["state"] == "ABORTED"
    assert not any(request.method == "POST" for request in seen)
    capture.close()


def test_margin_and_released_lease_are_not_sent(tmp_path: Path) -> None:
    conn, fp, clock, grant = _ready(tmp_path)
    seen, handler = _routes(clock, [])
    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    valid = inert_int("quick_dispatch_valid_ms")

    def tight() -> None:
        clock.mono = int(grant.expires_mono_ms or 0) - valid + 1

    spec = attempt(account_fp=fp, attempt_id="attempt-margin", client_order_id="cid-margin")
    with pytest.raises(QuickTransportError) as margin:
        adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id=spec.client_order_id,
            dispatch=DispatchContext(spec=spec, allow=_allow("live"), _after_persist=tight),
        )
    assert margin.value.reason == "fence"
    assert not any(request.method == "POST" for request in seen)
    clock.mono = 5_000_000

    def drop() -> None:
        release_lease(conn, "live", fp, "BTCUSDT", "entry-1", int(grant.epoch or 1), clock.wall)

    spec2 = attempt(account_fp=fp, attempt_id="attempt-drop", client_order_id="cid-drop")
    with pytest.raises(QuickTransportError) as released:
        adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id=spec2.client_order_id,
            dispatch=DispatchContext(spec=spec2, allow=_allow("live"), _after_persist=drop),
        )
    assert released.value.reason == "fence"
    assert not any(request.method == "POST" for request in seen)
    capture.close()


def test_clock_error_resyncs_before_query_and_unknown_is_not_resent(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(400, json={"code": -1021, "msg": "Timestamp"})
        return httpx.Response(
            200, json={"symbol": "BTCUSDT", "clientOrderId": "cid-1", "status": "NEW", "orderId": 3}
        )

    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    body = _send(adapter, fp)
    assert body["status"] == "NEW"
    methods = [(request.method, request.url.path) for request in seen]
    post_at = methods.index(("POST", "/fapi/v1/order"))
    query_at = methods.index(("GET", "/fapi/v1/order"))
    assert methods[post_at + 1] == ("GET", "/fapi/v1/time")
    assert query_at > post_at
    assert methods.count(("POST", "/fapi/v1/order")) == 1
    capture.close()


def test_unlisted_code_after_send_is_unknown_and_filter_refresh_is_once(tmp_path: Path) -> None:
    path = tmp_path / "unknown.db"
    conn = open_db(path)
    armed = arm(conn)
    fp = armed.account_fp or ""
    clock = Clock(1_700_000_000_000, 5_000_000)
    grant = acquire_symbol_lease(conn, "live", fp, "BTCUSDT", "entry-1", clock.wall, clock.mono)
    assert grant.ok
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(400, json={"code": -9999, "msg": "no such code"})
        return httpx.Response(400, json={"code": -2013, "msg": "Order does not exist"})

    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    with pytest.raises(QuickTransportError) as unknown:
        _send(adapter, fp)
    assert unknown.value.sent is True
    assert unknown.value.category == "UNKNOWN"
    assert unknown.value.reason_th is not None and "ลองใหม่" not in unknown.value.reason_th
    assert seen.count("POST /fapi/v1/order") == 1
    row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-1'").fetchone()
    assert row is not None and row["state"] == "UNKNOWN_HELD"
    capture.close()

    path2 = tmp_path / "filter.db"
    conn = open_db(path2)
    armed = arm(conn)
    fp = armed.account_fp or ""
    clock = Clock(1_700_000_000_000, 5_000_000)
    grant = acquire_symbol_lease(conn, "live", fp, "BTCUSDT", "entry-1", clock.wall, clock.mono)
    assert grant.ok
    seen.clear()

    def filtered(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(400, json={"code": -1111, "msg": "Precision is over the maximum"})

    adapter2, capture2 = _adapter(conn, clock, filtered, "live", fp)
    with pytest.raises(QuickTransportError) as rejected:
        _send(adapter2, fp, attempt_id="attempt-filter", client_order_id="cid-filter")
    assert rejected.value.category == "TERMINAL_REJECT"
    assert seen.count("/fapi/v1/exchangeInfo") == 2
    capture2.close()


def test_skew_boundary_on_the_adapter(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall + 1000})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json={"status": "FILLED", "orderId": 1})

    # offset 1000 is the default cap when the samples do not move. Equal is allowed.
    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    # First call sees serverTime = wall+1000 only when seen is empty at the start of the
    # handler. The time call appends first, so extra is 1000. That is the boundary.
    body = _send(adapter, fp)
    assert body["status"] == "FILLED"
    assert seen.count("POST") == 1
    capture.close()

    conn2 = connect(tmp_path, "skew.db")
    armed = arm(conn2)
    fp2 = armed.account_fp or ""
    clock2 = Clock(1_700_000_000_000, 5_000_000)
    grant = acquire_symbol_lease(conn2, "live", fp2, "BTCUSDT", "entry-1", clock2.wall, clock2.mono)
    assert grant.ok
    posted = {"n": 0}

    def far(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted["n"] += 1
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock2.wall + 1001})
        return httpx.Response(200, json=_INFO)

    adapter2, capture2 = _adapter(conn2, clock2, far, "live", fp2)
    with pytest.raises(QuickTransportError) as skewed:
        _send(adapter2, fp2)
    assert skewed.value.sent is False
    assert "นาฬิกาคลาด" in (skewed.value.reason_th or "")
    assert posted["n"] == 0
    capture2.close()


def test_rate_ban_refuses_before_send_and_after_persist(tmp_path: Path) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    apply_exchange_limit(
        conn,
        venue="live",
        now_ms=clock.wall,
        windows=(RateWindow("ip", "quick", "ip_weight", 60, 10, 10),),
        http_status=418,
    )
    seen, handler = _routes(clock, [])
    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    with pytest.raises(QuickTransportError) as banned:
        _send(adapter, fp)
    assert banned.value.sent is False
    assert banned.value.category == "BANNED"
    assert seen == []
    row = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_attempt").fetchone()
    assert row is not None and int(row["n"]) == 0
    capture.close()

    conn.execute("DELETE FROM assist_quick_rate_state")
    conn.commit()
    seen2: list[str] = []

    def handler2(request: httpx.Request) -> httpx.Response:
        seen2.append(request.method)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json={"status": "FILLED", "orderId": 1})

    adapter2, capture2 = _adapter(conn, clock, handler2, "live", fp)

    def plant() -> None:
        apply_exchange_limit(
            conn,
            venue="live",
            now_ms=clock.wall,
            windows=(RateWindow("ip", "quick", "ip_weight", 60, 10, 10),),
            http_status=418,
        )

    spec = attempt(account_fp=fp, attempt_id="attempt-ban", client_order_id="cid-ban")
    with pytest.raises(QuickTransportError) as late:
        adapter2.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id=spec.client_order_id,
            dispatch=DispatchContext(spec=spec, allow=_allow("live"), _after_persist=plant),
        )
    assert late.value.sent is False
    assert "POST" not in seen2
    state = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-ban'").fetchone()
    assert state is not None and state["state"] == "ABORTED"
    capture2.close()


def test_blocked_window_refuses_live_and_allows_verified_demo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "window.db"
    conn = open_db(path)
    conn.execute(
        """
        INSERT INTO assist_venue_window (id, state, set_at_ms, set_by, reason)
        VALUES (1, 'blocked', 1, 'test', 'window')
        """
    )
    conn.commit()
    monkeypatch.setenv("JARVISE_DB", str(path))
    armed = arm(conn, venue="live")
    fp = armed.account_fp or ""
    clock = Clock(1_700_000_000_000, 5_000_000)
    grant = acquire_symbol_lease(conn, "live", fp, "BTCUSDT", "entry-1", clock.wall, clock.mono)
    assert grant.ok
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json={"status": "FILLED", "orderId": 1})

    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    with pytest.raises(QuickTransportError) as refused:
        _send(adapter, fp, venue="live")
    assert refused.value.sent is False
    assert refused.value.reason_th == VENUE_WINDOW_MSG
    assert seen == []
    capture.close()

    demo = arm(conn, venue="demo", label="654321")
    demo_fp = demo.account_fp or ""
    grant2 = acquire_symbol_lease(conn, "demo", demo_fp, "BTCUSDT", "entry-1", clock.wall, clock.mono)
    assert grant2.ok
    adapter2, capture2 = _adapter(conn, clock, handler, "demo", demo_fp)
    trusted = BlockedWrite(
        origin="quick",
        venue="demo",
        trade_key_fp="not-the-key",
        read_key_fp="not-the-key",
        expected_trade_fp=key_fingerprint("demo", "trade-key-demo"),
        expected_read_fp=key_fingerprint("demo", "read-key-demo"),
    )
    body = _send(
        adapter2,
        demo_fp,
        venue="demo",
        allow=trusted,
        attempt_id="attempt-demo",
        client_order_id="cid-demo",
    )
    assert body["status"] == "FILLED"
    assert "POST" in seen
    capture2.close()


def test_gate_lost_after_persist_aborts_without_a_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp, clock, _grant = _ready(tmp_path)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        return httpx.Response(200, json=_INFO)

    calls = {"n": 0}

    def gate(*_args: object, **_kwargs: object) -> str | None:
        calls["n"] += 1
        if calls["n"] >= 2:
            return VENUE_WINDOW_MSG
        return None

    monkeypatch.setattr("jarvise_assist.quick_live.client.gate_signed_write", gate)
    monkeypatch.setattr("jarvise_assist.quick_live.transport.gate_signed_write", gate)
    adapter, capture = _adapter(conn, clock, handler, "live", fp)
    with pytest.raises(QuickTransportError) as refused:
        _send(adapter, fp)
    assert refused.value.sent is False
    assert refused.value.reason_th == VENUE_WINDOW_MSG
    assert "POST" not in seen
    row = conn.execute("SELECT state FROM assist_quick_attempt WHERE attempt_id='attempt-1'").fetchone()
    assert row is not None and row["state"] == "ABORTED"
    capture.close()


def test_paper_adapter_still_refuses_signed_writes() -> None:
    paper = PaperAdapter(FakeBinance())
    with pytest.raises(SignedWriteRefused):
        paper.market_order(symbol="BTCUSDT", side="BUY", qty=Decimal("0.001"), client_id="cid-1")
