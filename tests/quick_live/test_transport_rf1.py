"""Review-round transport pins. MockTransport only. No real socket."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import Clock, arm, attempt, connect
from tests.quick_live.test_adapter import _INFO

from jarvise_assist.execute import DEMO_FAPI_BASE as MAIN_DEMO_FAPI_BASE
from jarvise_assist.quick_live.client import BinanceAdapter, DispatchContext
from jarvise_assist.quick_live.errors import (
    READ_FAIL_CLOSED,
    REDUCE_ONLY_REJECTED,
    STOP_WOULD_TRIGGER,
    UNKNOWN,
)
from jarvise_assist.quick_live.ledger import LedgerIoError, rate_block_reason
from jarvise_assist.quick_live.probe import _count_open, _probe_client_id, _probe_run_suffix
from jarvise_assist.quick_live.repo import acquire_symbol_lease
from jarvise_assist.quick_live.settings_inert import inert_int
from jarvise_assist.quick_live.transport import (
    ALLOW_VENUE_REFUSED,
    DEMO_FAPI_BASE,
    PROBE_ALLOW_REFUSED,
    STALE_CLOCK_ALERT,
    STALE_EXINFO_ALERT,
    QuickReadError,
    QuickTransport,
    QuickTransportError,
    success_view,
)
from jarvise_assist.quick_live.transport_settings import build_transport_settings
from jarvise_assist.venue_window import BlockedWrite, probe_allow
from jarvise_exchange.binance_spot import BinanceAuth, signature_for_query

pytestmark = pytest.mark.usefixtures("_no_socket")

_MS_PER_MIN = 60_000


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _auth(key: str = "trade-key") -> BinanceAuth:
    return BinanceAuth(api_key=key, hmac_secret="trade-secret")


def _client(handler: object) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)  # type: ignore[arg-type]


def _row(conn, venue: str):
    return conn.execute(
        """
        SELECT used, limit_value, ban_until_ms, cooldown_until_ms
        FROM assist_quick_rate_state
        WHERE venue=? AND scope='ip' AND kind='ip_weight' AND interval_s=60
        """,
        (venue,),
    ).fetchone()


def _state(conn, attempt_id: str) -> tuple[str, str | None]:
    row = conn.execute(
        "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    assert row is not None
    return str(row["state"]), row["terminal_outcome"]


def _posts(seen: list[httpx.Request]) -> list[httpx.Request]:
    return [request for request in seen if request.method == "POST"]


def _extend_lease(box) -> None:
    """Keep the original epoch after a test clock jump. The lease is 15 seconds."""
    box.conn.execute(
        """
        UPDATE assist_quick_lease
        SET expires_at_ms=?, expires_mono_ms=?
        WHERE holder_id='entry-1' AND epoch=1
        """,
        (box.clock.wall + _MS_PER_MIN, box.clock.mono + _MS_PER_MIN),
    )
    box.conn.commit()


def _world(
    tmp_path: Path,
    handler,
    *,
    settings=None,
    base_url: str = "https://quick.test",
    venue: str = "live",
    alerts: list | None = None,
    trade_auth: BinanceAuth | None = None,
    read_auth: BinanceAuth | None = None,
    clock: Clock | None = None,
):
    conn = connect(tmp_path)
    armed = arm(conn, venue=venue)
    fp = armed.account_fp or ""
    if clock is None:
        clock = Clock(1_700_000_000_000, 0)
    grant = acquire_symbol_lease(
        conn, venue, fp, "BTCUSDT", "entry-1", clock.wall, clock.mono, purpose="entry"
    )
    assert grant.ok and grant.epoch == 1
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    transport = QuickTransport(
        base_url=base_url,
        client=_client(wrapped),
        venue=venue,
        conn=conn,
        account_fp=fp,
        settings=settings,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
        alert=None if alerts is None else lambda kind, payload: alerts.append((kind, payload.get("reason"))),
    )
    trade = trade_auth if trade_auth is not None else _auth("trade-key-demo")
    read = read_auth if read_auth is not None else _auth("read-key-demo")
    adapter = BinanceAdapter(transport, conn=conn, trade_auth=trade, read_auth=read)
    return SimpleNamespace(
        conn=conn,
        fp=fp,
        clock=clock,
        seen=seen,
        transport=transport,
        adapter=adapter,
        venue=venue,
        trade=trade,
    )


def _dispatch(box, **kwargs: object) -> DispatchContext:
    spec = attempt(account_fp=box.fp, venue=box.venue, **kwargs)  # type: ignore[arg-type]
    return DispatchContext(spec=spec, allow=BlockedWrite(origin="quick", venue=box.venue))


def _ok(clock: Clock, *, fail_time: bool = False, fail_info: bool = False, info_body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fapi/v1/time":
            if fail_time:
                return httpx.Response(500, json={"code": -1000, "msg": "down"})
            return httpx.Response(200, json={"serverTime": clock.wall})
        if path == "/fapi/v1/exchangeInfo":
            if fail_info:
                if info_body is not None:
                    return httpx.Response(200, json=info_body)
                return httpx.Response(500, json={"code": -1000, "msg": "down"})
            return httpx.Response(200, json=_INFO)
        if request.method in {"POST", "DELETE"}:
            return httpx.Response(200, json={"orderId": 9, "algoId": 9, "status": "NEW"})
        return httpx.Response(200, json=[])

    return handler


def _limited_read(tmp_path: Path, response: httpx.Response, *, load_info: bool = False):
    clock = Clock(1_700_000_000_000, 0)
    conn = connect(tmp_path)
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return response

    transport = QuickTransport(
        base_url="https://quick.test",
        client=_client(handler),
        venue="live",
        conn=conn,
        account_fp="quick",
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    if load_info:
        transport.ensure_exchange_info()
    return transport, conn, clock, paths


def _refuse_next(transport, conn, clock, paths, *, category: str, token: str) -> None:
    auth = _auth()
    with pytest.raises(QuickReadError) as raised:
        transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert raised.value.category == category
    assert rate_block_reason(conn, "live", clock.wall) == token
    before = len(paths)
    with pytest.raises(QuickReadError) as again:
        transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "ETHUSDT")])
    assert again.value.category == category
    assert len(paths) == before
    assert transport.rate_refusal() == token


def test_headerless_418_records_the_ban_and_blocks_the_next_send(tmp_path: Path) -> None:
    response = httpx.Response(418, json={"msg": "banned"})
    transport, conn, clock, paths = _limited_read(tmp_path, response)
    _refuse_next(transport, conn, clock, paths, category="BANNED", token="rate_ban")
    row = _row(conn, "live")
    assert row is not None
    assert row["limit_value"] is None
    assert int(row["used"]) == 0
    assert int(row["ban_until_ms"]) == clock.wall + inert_int("quick_ban_default_s") * 1000
    assert row["cooldown_until_ms"] is None


def test_headerless_418_retry_after_wins_when_it_is_longer(tmp_path: Path) -> None:
    retry_s = inert_int("quick_ban_default_s") + 1
    response = httpx.Response(418, json={"msg": "banned"}, headers={"Retry-After": str(retry_s)})
    transport, conn, clock, paths = _limited_read(tmp_path, response)
    _refuse_next(transport, conn, clock, paths, category="BANNED", token="rate_ban")
    row = _row(conn, "live")
    assert row is not None and int(row["ban_until_ms"]) == clock.wall + retry_s * 1000


def test_headerless_429_records_the_cooldown_and_blocks_the_next_send(tmp_path: Path) -> None:
    response = httpx.Response(429, json={"msg": "slow"})
    transport, conn, clock, paths = _limited_read(tmp_path, response)
    _refuse_next(transport, conn, clock, paths, category="RATE_COOLDOWN", token="rate_cooldown")
    row = _row(conn, "live")
    assert row is not None
    assert row["limit_value"] is None
    assert int(row["cooldown_until_ms"]) == clock.wall + inert_int("quick_backoff_s") * 1000
    assert row["ban_until_ms"] is None


def test_headerless_1003_records_the_cooldown_and_blocks_the_next_send(tmp_path: Path) -> None:
    response = httpx.Response(400, json={"code": -1003, "msg": "Too many requests"})
    transport, conn, clock, paths = _limited_read(tmp_path, response)
    _refuse_next(transport, conn, clock, paths, category="RATE_COOLDOWN", token="rate_cooldown")
    row = _row(conn, "live")
    assert row is not None and row["limit_value"] is None
    assert int(row["cooldown_until_ms"]) == clock.wall + inert_int("quick_backoff_s") * 1000


def test_headerless_ban_keeps_a_cached_weight_limit(tmp_path: Path) -> None:
    response = httpx.Response(429, json={"msg": "slow"})
    transport, conn, _clock, paths = _limited_read(tmp_path, response, load_info=True)
    _refuse_next(transport, conn, _clock, paths, category="RATE_COOLDOWN", token="rate_cooldown")
    row = _row(conn, "live")
    assert row is not None
    assert int(row["limit_value"]) == 2400
    assert int(row["used"]) == 0


def test_failed_limit_record_fails_closed_until_the_hold_passes(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    conn = connect(tmp_path)
    conn.execute(
        """
        CREATE TRIGGER fail_rate BEFORE INSERT ON assist_quick_rate_state
        BEGIN
            SELECT RAISE(FAIL, 'blocked');
        END
        """
    )
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        return httpx.Response(429, json={"msg": "slow"})

    transport = QuickTransport(
        base_url="https://quick.test",
        client=_client(handler),
        venue="live",
        conn=conn,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    auth = _auth()
    with pytest.raises(QuickReadError):
        transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert rate_block_reason(conn, "live", clock.wall) is None
    assert transport.rate_refusal() == "rate_cooldown"
    before = len(paths)
    with pytest.raises(QuickReadError) as blocked:
        transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "ETHUSDT")])
    assert blocked.value.category == "RATE_COOLDOWN"
    assert len(paths) == before
    clock.wall += inert_int("quick_backoff_s") * 1000
    assert transport.rate_refusal() is None
    with pytest.raises(QuickReadError):
        transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert len(paths) > before


def test_known_limit_is_not_replaced_by_the_used_count(tmp_path: Path) -> None:
    clock = Clock(60_000, 0)
    conn = connect(tmp_path)
    headers = {"X-MBX-USED-WEIGHT-1M": "7", "X-MBX-ORDER-COUNT-10S": "2"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json=[], headers=headers)

    transport = QuickTransport(
        base_url="https://quick.test",
        client=_client(handler),
        venue="live",
        conn=conn,
        account_fp="acct",
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    transport.ensure_exchange_info()
    transport.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    weight = _row(conn, "live")
    orders = conn.execute(
        """
        SELECT used, limit_value FROM assist_quick_rate_state
        WHERE venue='live' AND kind='account_orders' AND interval_s=10
        """
    ).fetchone()
    assert weight is not None and int(weight["used"]) == 7 and int(weight["limit_value"]) == 2400
    assert orders is not None and int(orders["used"]) == 2 and int(orders["limit_value"]) == 300


def test_newer_header_window_replaces_a_higher_used_count(tmp_path: Path) -> None:
    clock = Clock(60_000, 0)
    conn = connect(tmp_path)
    used = {"n": "100"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json=[], headers={"X-MBX-USED-WEIGHT-1M": used["n"]})

    transport = QuickTransport(
        base_url="https://quick.test",
        client=_client(handler),
        venue="live",
        conn=conn,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    transport.ensure_exchange_info()
    auth = _auth()
    transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert int(_row(conn, "live")["used"]) == 100
    clock.wall = 120_000
    clock.mono = 0
    used["n"] = "4"
    transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert int(_row(conn, "live")["used"]) == 4
    clock.wall = 150_000
    used["n"] = "2"
    transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert int(_row(conn, "live")["used"]) == 4
    used["n"] = "9"
    transport.signed_read(auth, "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert int(_row(conn, "live")["used"]) == 9


def test_caller_begin_immediate_refuses_before_http(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    conn = connect(tmp_path)
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"serverTime": clock.wall})

    transport = QuickTransport(
        base_url="https://quick.test",
        client=_client(handler),
        venue="live",
        conn=conn,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(LedgerIoError):
        transport.signed_read(_auth(), "/fapi/v1/premiumIndex", [("symbol", "BTCUSDT")])
    assert paths == []
    conn.rollback()


def test_probe_allow_on_a_live_host_sends_nothing(tmp_path: Path) -> None:
    box = _world(tmp_path, _ok(Clock(0, 0)), base_url="https://fapi.binance.com", venue="live")
    spec = attempt(account_fp=box.fp, venue="live", attempt_id="probe-live", client_order_id="cid-probe")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id=spec.client_order_id,
            dispatch=DispatchContext(spec=spec, allow=probe_allow()),
        )
    assert raised.value.sent is False
    assert raised.value.reason_th == PROBE_ALLOW_REFUSED
    assert box.seen == []


def test_probe_allow_on_the_demo_host_with_a_live_venue_sends_nothing(tmp_path: Path) -> None:
    box = _world(tmp_path, _ok(Clock(0, 0)), base_url=DEMO_FAPI_BASE, venue="live")
    spec = attempt(account_fp=box.fp, venue="live", attempt_id="probe-venue", client_order_id="cid-probe-2")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id=spec.client_order_id,
            dispatch=DispatchContext(spec=spec, allow=probe_allow()),
        )
    assert raised.value.reason_th == PROBE_ALLOW_REFUSED
    assert box.seen == []


def test_mismatched_allow_venue_sends_nothing(tmp_path: Path) -> None:
    box = _world(tmp_path, _ok(Clock(0, 0)))
    spec = attempt(account_fp=box.fp, venue="live", attempt_id="venue-mismatch", client_order_id="cid-venue")
    allow = BlockedWrite(origin="quick", venue="demo")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id=spec.client_order_id,
            dispatch=DispatchContext(spec=spec, allow=allow),
        )
    assert raised.value.sent is False
    assert raised.value.reason_th == ALLOW_VENUE_REFUSED
    assert box.seen == []


def test_demo_base_matches_the_main_constant() -> None:
    assert DEMO_FAPI_BASE == MAIN_DEMO_FAPI_BASE == "https://demo-fapi.binance.com"


def test_write_bodies_need_an_acknowledgement() -> None:
    assert success_view("POST", "/fapi/v1/order", None, 200).transport == "lost"
    assert success_view("POST", "/fapi/v1/order", "ok", 200).transport == "lost"
    assert success_view("POST", "/fapi/v1/order", [], 200).transport == "lost"
    assert success_view("POST", "/fapi/v1/order", {"executedQty": "0"}, 200).transport == "lost"
    assert success_view("POST", "/fapi/v1/order", {"orderId": 4}, 200).status == "NEW"
    assert success_view("POST", "/fapi/v1/order", {"status": "NEW"}, 200).status == "NEW"
    assert success_view("DELETE", "/fapi/v1/order", {}, 200).transport == "lost"
    assert success_view("DELETE", "/fapi/v1/order", {"orderId": "5"}, 200).status == "CANCELED"
    assert success_view("DELETE", "/fapi/v1/order", {"status": "CANCELED"}, 200).status == "CANCELED"
    assert success_view("POST", "/fapi/v1/leverage", {}, 200).status == "FILLED"
    assert success_view("POST", "/fapi/v1/leverage", [], 200).transport == "lost"
    assert success_view("POST", "/fapi/v1/order", {"orderId": True}, 200).transport == "lost"


def test_empty_write_body_is_unknown_until_the_client_id_query(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(200, content=b"")
        if "origClientOrderId" in str(request.url):
            return httpx.Response(200, json={"status": "NEW", "orderId": 4})
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, clock=clock)
    dispatch = _dispatch(box, attempt_id="empty-healed", client_order_id="cid-empty")
    body = box.adapter.market_order(
        symbol="BTCUSDT",
        side="BUY",
        qty=Decimal("0.001"),
        client_id="cid-empty",
        dispatch=dispatch,
    )
    assert body["status"] == "NEW"
    assert body["orderId"] == 4
    assert any("origClientOrderId=cid-empty" in str(request.url) for request in box.seen)
    assert _state(box.conn, "empty-healed") == ("ACCEPTED_NOT_TERMINAL", None)


def test_empty_write_stays_unknown_when_the_query_is_not_an_ack(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(200, content=b"not-json")
        return httpx.Response(200, json={"executedQty": "0"})

    box = _world(tmp_path, handler, clock=clock)
    dispatch = _dispatch(box, attempt_id="empty-lost", client_order_id="cid-lost")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-lost",
            dispatch=dispatch,
        )
    assert raised.value.category == UNKNOWN
    assert raised.value.sent is True
    assert _state(box.conn, "empty-lost") == ("UNKNOWN_HELD", None)
    assert any("origClientOrderId=cid-lost" in str(request.url) for request in box.seen)


def test_delete_without_an_echo_is_unknown_and_an_id_echo_is_canceled(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    mode = {"echo": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "DELETE":
            if mode["echo"]:
                return httpx.Response(200, json={"orderId": 5})
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})

    box = _world(tmp_path, handler, clock=clock)
    echoed = replace(
        attempt(
            account_fp=box.fp, venue="live", leg="cancel", attempt_id="cancel-ok", client_order_id="cid-y"
        ),
        target_exchange_order_id="5",
    )
    mode["echo"] = True
    body = box.adapter.cancel_order(
        symbol="BTCUSDT",
        order_id="5",
        dispatch=DispatchContext(spec=echoed, allow=BlockedWrite(origin="quick", venue="live")),
    )
    assert body["orderId"] == 5
    assert _state(box.conn, "cancel-ok") == ("TERMINAL", "CANCELED")
    mode["echo"] = False
    lost = replace(
        attempt(
            account_fp=box.fp, venue="live", leg="cancel", attempt_id="cancel-lost", client_order_id="cid-x"
        ),
        target_exchange_order_id="5",
    )
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.cancel_order(
            symbol="BTCUSDT",
            order_id="5",
            dispatch=DispatchContext(spec=lost, allow=BlockedWrite(origin="quick", venue="live")),
        )
    assert raised.value.category == UNKNOWN
    assert _state(box.conn, "cancel-lost") == ("UNKNOWN_HELD", None)


def test_leverage_accepts_only_a_dict_body(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    mode = {"raw": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            if mode["raw"]:
                return httpx.Response(200, content=b"")
            return httpx.Response(200, json={})
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, clock=clock)
    accepted = _dispatch(box, attempt_id="lev-ok", client_order_id="cid-lev")
    assert box.adapter.set_leverage("BTCUSDT", 5, dispatch=accepted) == {}
    assert _state(box.conn, "lev-ok") == ("TERMINAL", "FILLED")
    mode["raw"] = True
    lost = _dispatch(box, attempt_id="lev-lost", client_order_id="cid-lev-2")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.set_leverage("BTCUSDT", 5, dispatch=lost)
    assert raised.value.category == UNKNOWN
    assert _state(box.conn, "lev-lost") == ("UNKNOWN_HELD", None)


def test_stop_and_reduce_only_stay_unknown_held(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    code = {"n": -2021}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(400, json={"code": code["n"], "msg": "rejected"})
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, clock=clock)
    stop = _dispatch(box, leg="sl", attempt_id="stop-held", client_order_id="cid-stop")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.place_algo_stop(
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal("0.001"),
            trigger=Decimal("100"),
            order_type="STOP_MARKET",
            client_id="cid-stop",
            dispatch=stop,
        )
    assert raised.value.category == STOP_WOULD_TRIGGER
    assert raised.value.sent is True
    assert _state(box.conn, "stop-held") == ("UNKNOWN_HELD", None)
    code["n"] = -2022
    close = _dispatch(box, leg="close", attempt_id="reduce-held", client_order_id="cid-reduce")
    with pytest.raises(QuickTransportError) as reduce_raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal("0.001"),
            reduce_only=True,
            client_id="cid-reduce",
            dispatch=close,
        )
    assert reduce_raised.value.category == REDUCE_ONLY_REJECTED
    assert reduce_raised.value.sent is True
    assert _state(box.conn, "reduce-held") == ("UNKNOWN_HELD", None)


def test_protective_clock_may_be_stale_and_an_entry_may_not(tmp_path: Path) -> None:
    settings = replace(
        build_transport_settings(),
        time_sync_min=1,
        protect_stale_clock_max_min=10,
        ratelimit_refresh_min=60,
    )
    clock = Clock(1_700_000_000_000, 0)
    fail = {"time": False}
    alerts: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(clock, fail_time=fail["time"])(request)

    box = _world(tmp_path, handler, settings=settings, alerts=alerts, clock=clock)
    box.transport.ensure_clock()
    box.transport.ensure_exchange_info()
    fail["time"] = True
    clock.mono += settings.time_sync_min * _MS_PER_MIN
    clock.wall += settings.time_sync_min * _MS_PER_MIN
    _extend_lease(box)
    entry = _dispatch(box, attempt_id="stale-entry", client_order_id="cid-stale-entry")
    with pytest.raises(QuickTransportError) as refused:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-stale-entry",
            dispatch=entry,
        )
    assert refused.value.category == "CLOCK"
    assert _posts(box.seen) == []
    assert box.transport.estimate is None
    assert alerts == []
    protective = _dispatch(box, leg="sl", attempt_id="stale-sl", client_order_id="cid-stale-sl")
    body = box.adapter.place_algo_stop(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("0.001"),
        trigger=Decimal("100"),
        order_type="STOP_MARKET",
        client_id="cid-stale-sl",
        dispatch=protective,
    )
    assert body["algoId"] == 9
    assert alerts == [("protect_stale", STALE_CLOCK_ALERT)]
    assert "เวลาตลาดเก่า" in STALE_CLOCK_ALERT
    posted = _posts(box.seen)
    assert len(posted) == 1
    signed_ts = parse_qs(posted[0].url.query.decode())["timestamp"][0]
    assert signed_ts == str(1_700_000_000_000 + settings.time_sync_min * _MS_PER_MIN)


def test_protective_clock_past_the_bound_and_with_no_sample_fails_closed(tmp_path: Path) -> None:
    settings = replace(
        build_transport_settings(),
        time_sync_min=1,
        protect_stale_clock_max_min=10,
        ratelimit_refresh_min=60,
    )
    clock = Clock(1_700_000_000_000, 0)
    fail = {"time": False}

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(clock, fail_time=fail["time"])(request)

    box = _world(tmp_path, handler, settings=settings, clock=clock)
    box.transport.ensure_clock()
    box.transport.ensure_exchange_info()
    fail["time"] = True
    clock.mono += (settings.protect_stale_clock_max_min + 1) * _MS_PER_MIN
    clock.wall += (settings.protect_stale_clock_max_min + 1) * _MS_PER_MIN
    protective = _dispatch(box, leg="cancel", attempt_id="clock-bound", client_order_id="cid-clock-bound")
    protective = replace(
        protective,
        spec=replace(protective.spec, target_exchange_order_id="5"),
    )
    with pytest.raises(QuickTransportError):
        box.adapter.cancel_order(symbol="BTCUSDT", order_id="5", dispatch=protective)
    assert _posts(box.seen) == []
    bare_dir = tmp_path / "no-clock"
    bare_dir.mkdir()
    bare = _world(bare_dir, lambda request: httpx.Response(500, json={"msg": "down"}), settings=settings)
    missing = _dispatch(bare, leg="sl", attempt_id="clock-none", client_order_id="cid-clock-none")
    with pytest.raises(QuickTransportError):
        bare.adapter.place_algo_stop(
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal("0.001"),
            trigger=Decimal("100"),
            order_type="STOP_MARKET",
            client_id="cid-clock-none",
            dispatch=missing,
        )
    assert _posts(bare.seen) == []


def test_wall_step_forces_a_resync_and_refuses_the_entry(tmp_path: Path) -> None:
    settings = build_transport_settings()
    clock = Clock(1_700_000_000_000, 0)
    fail = {"time": False}
    calls = {"time": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            calls["time"] += 1
        return _ok(clock, fail_time=fail["time"])(request)

    box = _world(tmp_path, handler, settings=settings, clock=clock)
    box.transport.ensure_clock()
    box.transport.ensure_exchange_info()
    fail["time"] = True
    clock.wall += settings.max_clock_skew_ms + 1
    entry = _dispatch(box, attempt_id="step-entry", client_order_id="cid-step")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-step",
            dispatch=entry,
        )
    assert raised.value.category == "CLOCK"
    assert calls["time"] == 2
    assert box.transport.estimate is None
    assert _posts(box.seen) == []


def test_protective_exchange_info_may_be_stale_and_an_entry_may_not(tmp_path: Path) -> None:
    settings = replace(
        build_transport_settings(),
        time_sync_min=60,
        ratelimit_refresh_min=5,
        protect_stale_exinfo_max_min=60,
        protect_stale_clock_max_min=1440,
    )
    clock = Clock(1_700_000_000_000, 0)
    fail = {"info": False}
    alerts: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(clock, fail_info=fail["info"], info_body=[])(request)

    box = _world(tmp_path, handler, settings=settings, alerts=alerts, clock=clock)
    box.transport.ensure_clock()
    box.transport.ensure_exchange_info()
    fail["info"] = True
    age = settings.ratelimit_refresh_min * _MS_PER_MIN
    clock.mono += age
    clock.wall += age
    _extend_lease(box)
    with pytest.raises(QuickReadError):
        box.transport.symbol_limits("BTCUSDT")
    entry = _dispatch(box, attempt_id="info-entry", client_order_id="cid-info-entry")
    with pytest.raises(QuickReadError):
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-info-entry",
            dispatch=entry,
        )
    assert _posts(box.seen) == []
    assert alerts == []
    close = _dispatch(box, leg="close", attempt_id="info-close", client_order_id="cid-info-close")
    body = box.adapter.market_order(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("0.001"),
        reduce_only=True,
        client_id="cid-info-close",
        dispatch=close,
    )
    assert body["orderId"] == 9
    assert alerts == [("protect_stale", STALE_EXINFO_ALERT)]
    assert "ข้อมูลสัญญาเก่า" in STALE_EXINFO_ALERT
    assert len(_posts(box.seen)) == 1


def test_protective_exchange_info_past_the_bound_and_with_no_cache_fails_closed(tmp_path: Path) -> None:
    settings = replace(
        build_transport_settings(),
        time_sync_min=60,
        ratelimit_refresh_min=5,
        protect_stale_exinfo_max_min=60,
        protect_stale_clock_max_min=1440,
    )
    clock = Clock(1_700_000_000_000, 0)
    fail = {"info": False}

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(clock, fail_info=fail["info"], info_body=[])(request)

    box = _world(tmp_path, handler, settings=settings, clock=clock)
    box.transport.ensure_clock()
    box.transport.ensure_exchange_info()
    fail["info"] = True
    age = (settings.protect_stale_exinfo_max_min + 1) * _MS_PER_MIN
    clock.mono += age
    clock.wall += age
    close = _dispatch(box, leg="close", attempt_id="info-bound", client_order_id="cid-info-bound")
    with pytest.raises(QuickReadError):
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal("0.001"),
            reduce_only=True,
            client_id="cid-info-bound",
            dispatch=close,
        )
    assert _posts(box.seen) == []

    def bare_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        return httpx.Response(200, json=[])

    bare_dir = tmp_path / "no-info"
    bare_dir.mkdir()
    bare = _world(bare_dir, bare_handler, settings=settings, clock=clock)
    missing = _dispatch(bare, leg="sl", attempt_id="info-none", client_order_id="cid-info-none")
    with pytest.raises(QuickReadError):
        bare.adapter.place_algo_stop(
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal("0.001"),
            trigger=Decimal("100"),
            order_type="STOP_MARKET",
            client_id="cid-info-none",
            dispatch=missing,
        )
    assert _posts(bare.seen) == []


def test_write_past_the_total_deadline_is_not_a_fill(tmp_path: Path) -> None:
    settings = build_transport_settings()
    clock = Clock(1_700_000_000_000, 0)
    budget = settings.write_timeout_s * 1000

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            clock.mono += budget + 1
            return httpx.Response(200, json={"status": "FILLED", "orderId": 1})
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json={})

    box = _world(tmp_path, handler, settings=settings, clock=clock)
    dispatch = _dispatch(box, attempt_id="deadline", client_order_id="cid-deadline")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-deadline",
            dispatch=dispatch,
        )
    assert raised.value.category == UNKNOWN
    assert raised.value.sent is True
    assert _state(box.conn, "deadline") == ("UNKNOWN_HELD", None)
    direct = QuickTransport(
        base_url="https://quick.test",
        client=_client(handler),
        venue="live",
        conn=box.conn,
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
        settings=settings,
    )
    started = clock.mono
    delivery = direct.deliver_signed(
        method="POST",
        path="/fapi/v1/order",
        signed=b"symbol=BTCUSDT&side=BUY&type=MARKET&quantity=0.001&timestamp=1&recvWindow=5000&signature=ab",
        auth=_auth(),
        gate_params={"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET"},
        allow=BlockedWrite(origin="quick", venue="live"),
    )
    assert clock.mono - started > budget
    assert delivery.handed_off is True
    assert delivery.view.transport == "timeout"


def test_redirect_after_send_is_not_success(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(302, headers={"Location": "https://quick.test/elsewhere"})
        return httpx.Response(200, json={})

    box = _world(tmp_path, handler, clock=clock)
    dispatch = _dispatch(box, attempt_id="redirect", client_order_id="cid-redirect")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-redirect",
            dispatch=dispatch,
        )
    assert raised.value.category == UNKNOWN
    assert _state(box.conn, "redirect") == ("UNKNOWN_HELD", None)


def test_unparseable_reads_fail_closed(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    body: dict[str, object] = {"kind": "mark-bad"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/premiumIndex":
            if body["kind"] == "mark-bad":
                return httpx.Response(200, json={"symbol": "BTCUSDT"})
            if body["kind"] == "mark-text":
                return httpx.Response(200, json={"markPrice": "nope"})
            return httpx.Response(200, json={"markPrice": "100"})
        if request.url.path == "/fapi/v3/positionRisk":
            if body["kind"] == "amt-bad":
                return httpx.Response(200, json=[{"positionAmt": "zz", "positionSide": "BOTH"}])
            if body["kind"] == "flat":
                return httpx.Response(200, json=[{"positionAmt": "0", "positionSide": "BOTH"}])
            return httpx.Response(
                200,
                json=[{"positionAmt": "1", "entryPrice": "nope", "markPrice": "100", "positionSide": "BOTH"}],
            )
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, clock=clock)
    with pytest.raises(QuickReadError) as missing:
        box.adapter.mark_price("BTCUSDT")
    assert missing.value.category == READ_FAIL_CLOSED
    body["kind"] = "mark-text"
    with pytest.raises(QuickReadError):
        box.adapter.mark_price("BTCUSDT")
    body["kind"] = "amt-bad"
    with pytest.raises(QuickReadError):
        box.adapter.position_risk(symbol="BTCUSDT")
    body["kind"] = "open-bad"
    with pytest.raises(QuickReadError):
        box.adapter.position_risk(symbol="BTCUSDT")
    body["kind"] = "flat"
    assert box.adapter.position_risk(symbol="BTCUSDT") == []
    with pytest.raises(QuickReadError):
        _count_open([{"positionAmt": "nope"}])
    with pytest.raises(QuickReadError):
        _count_open([{"symbol": "BTCUSDT"}])
    assert _count_open([{"positionAmt": "0"}, {"positionAmt": "1.5"}]) == 1


def test_probe_client_ids_are_unique_and_within_the_charset() -> None:
    first = _probe_run_suffix()
    second = _probe_run_suffix()
    assert first != second
    place = _probe_client_id("BTCUSDT", "b", first)
    cancel = _probe_client_id("BTCUSDT", "x", first)
    assert place != cancel
    for client_id in (place, cancel):
        assert len(client_id) <= 36
        assert client_id.startswith("qdpBTCUSDT")
        assert all(ch.isalnum() for ch in client_id)
    long_id = _probe_client_id("THISSYMBOLISFARTOOLONGFORTHEHEAD", "b", first)
    assert len(long_id) <= 36
    assert long_id.endswith(f"b{first}")


def test_ed25519_wire_bytes_match_the_signed_form(tmp_path: Path) -> None:
    settings = build_transport_settings()
    clock = Clock(1_700_000_000_000, 0)
    pairs = [
        ("symbol", "BTCUSDT"),
        ("side", "BUY"),
        ("type", "MARKET"),
        ("quantity", "0.001"),
        ("newClientOrderId", "cid-ed"),
        ("newOrderRespType", "RESULT"),
    ]
    from urllib.parse import urlencode

    unsigned = urlencode(
        [*pairs, ("timestamp", str(clock.wall)), ("recvWindow", str(settings.write_recv_window_ms))]
    )
    trade = None
    for _ in range(40):
        candidate = BinanceAuth(api_key="ed-key", private_key=Ed25519PrivateKey.generate())
        if "%" in signature_for_query(candidate, unsigned):
            trade = candidate
            break
    assert trade is not None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(200, json={"status": "FILLED", "orderId": 11})
        return httpx.Response(200, json=[])

    box = _world(
        tmp_path,
        handler,
        settings=settings,
        trade_auth=trade,
        read_auth=_auth("read-key-demo"),
        clock=clock,
    )
    dispatch = _dispatch(box, attempt_id="ed-wire", client_order_id="cid-ed")
    box.adapter.market_order(
        symbol="BTCUSDT",
        side="BUY",
        qty=Decimal("0.001"),
        client_id="cid-ed",
        dispatch=dispatch,
    )
    posted = _posts(box.seen)
    assert len(posted) == 1
    from jarvise_assist.quick_live.transport import sign_form

    expected = sign_form(
        trade,
        pairs,
        timestamp_ms=clock.wall,
        recv_window_ms=settings.write_recv_window_ms,
    )
    assert posted[0].url.raw_path.split(b"?", 1)[1] == expected
    assert b"%" in expected
