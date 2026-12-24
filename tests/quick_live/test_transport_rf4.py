"""Review-round rf4 pins. MockTransport only. No real socket."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import Clock
from tests.quick_live.test_adapter import _INFO
from tests.quick_live.test_transport_rf1 import (
    _MS_PER_MIN,
    _dispatch,
    _extend_lease,
    _posts,
    _state,
    _world,
)

from jarvise_assist.quick_live.errors import (
    MAX_DIGIT_CHARS,
    RATE_COOLDOWN,
    READ_FAIL_CLOSED,
    UNKNOWN,
    binance_code,
)
from jarvise_assist.quick_live.transport import (
    STALE_CLOCK_ALERT,
    QuickReadError,
    QuickTransportError,
    RateLimit,
    parse_exchange_info,
    success_view,
    windows_from_headers,
)
from jarvise_assist.quick_live.transport import _header_int as header_int
from jarvise_assist.quick_live.transport import _info_interval_s as info_interval_s
from jarvise_assist.quick_live.transport import _interval_from_header as interval_from_header
from jarvise_assist.quick_live.transport_settings import build_transport_settings

pytestmark = pytest.mark.usefixtures("_no_socket")

_SUPERSCRIPT = "\u00b2"
_RAW_SUPERSCRIPT = b"\xc2\xb2"
_LONG = "9" * 5000
_ACCEPTED = {"orderId": 9, "status": "NEW"}


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _garbled_weight(status: int, **kwargs: object) -> httpx.Response:
    response = httpx.Response(
        status,
        headers=[(b"X-MBX-USED-WEIGHT-1M", _RAW_SUPERSCRIPT)],
        **kwargs,  # type: ignore[arg-type]
    )
    value = response.headers["X-MBX-USED-WEIGHT-1M"]
    assert value == _RAW_SUPERSCRIPT.decode("utf-8")
    assert not value.isascii()
    assert any(ch.isdigit() for ch in value)
    return response


def _routes(clock: Clock, order: httpx.Response, *, query: httpx.Response | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST" and path == "/fapi/v1/order":
            return order
        if query is not None and "origClientOrderId" in str(request.url):
            return query
        return httpx.Response(200, json=[])

    return handler


def test_garbled_weight_header_on_a_200_write_keeps_the_body(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    order = _garbled_weight(200, json=_ACCEPTED)
    box = _world(tmp_path, _routes(clock, order), clock=clock)
    dispatch = _dispatch(box, attempt_id="garbled-ok", client_order_id="cid-garbled-ok")
    body = box.adapter.market_order(
        symbol="BTCUSDT",
        side="BUY",
        qty=Decimal("0.001"),
        client_id="cid-garbled-ok",
        dispatch=dispatch,
    )
    assert body == _ACCEPTED
    assert _state(box.conn, "garbled-ok") == ("ACCEPTED_NOT_TERMINAL", None)
    posted = _posts(box.seen)
    assert len(posted) == 1
    assert posted[0].url.path == "/fapi/v1/order"
    assert box.transport.rate_refusal() is None


def test_garbled_retry_after_on_a_429_write_arms_the_hold(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    limited = httpx.Response(
        429,
        json={"msg": "slow"},
        headers=[(b"Retry-After", _RAW_SUPERSCRIPT)],
    )
    assert limited.headers["Retry-After"] == _SUPERSCRIPT
    box = _world(tmp_path, _routes(clock, limited), clock=clock)
    dispatch = _dispatch(box, attempt_id="garbled-429", client_order_id="cid-garbled-429")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-garbled-429",
            dispatch=dispatch,
        )
    assert type(raised.value) is QuickTransportError
    assert raised.value.sent is True
    assert raised.value.category == RATE_COOLDOWN
    assert box.transport.rate_refusal() == "rate_cooldown"
    before = len(box.seen)
    posts = len(_posts(box.seen))
    again = _dispatch(box, attempt_id="garbled-429-next", client_order_id="cid-garbled-429-next")
    with pytest.raises(QuickTransportError) as blocked:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-garbled-429-next",
            dispatch=again,
        )
    assert blocked.value.sent is False
    assert blocked.value.category == RATE_COOLDOWN
    assert len(box.seen) == before
    assert len(_posts(box.seen)) == posts == 1


def test_garbled_header_on_a_follow_up_query_does_not_abort(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    empty = _garbled_weight(200, content=b"")
    answer = dict(_ACCEPTED, symbol="BTCUSDT", clientOrderId="cid-query-healed")
    healed = _garbled_weight(200, json=answer)
    box = _world(tmp_path, _routes(clock, empty, query=healed), clock=clock)
    dispatch = _dispatch(box, attempt_id="query-healed", client_order_id="cid-query-healed")
    body = box.adapter.market_order(
        symbol="BTCUSDT",
        side="BUY",
        qty=Decimal("0.001"),
        client_id="cid-query-healed",
        dispatch=dispatch,
    )
    assert body == answer
    assert _state(box.conn, "query-healed") == ("ACCEPTED_NOT_TERMINAL", None)
    assert any("origClientOrderId=cid-query-healed" in str(request.url) for request in box.seen)

    lost_dir = tmp_path / "lost"
    lost_dir.mkdir()
    lost_query = _garbled_weight(200, json={"executedQty": "0"})
    lost = _world(lost_dir, _routes(clock, empty, query=lost_query), clock=clock)
    lost_dispatch = _dispatch(lost, attempt_id="query-lost", client_order_id="cid-query-lost")
    with pytest.raises(QuickTransportError) as raised:
        lost.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-query-lost",
            dispatch=lost_dispatch,
        )
    assert type(raised.value) is QuickTransportError
    assert raised.value.sent is True
    assert raised.value.category == UNKNOWN
    assert _state(lost.conn, "query-lost") == ("UNKNOWN_HELD", None)
    assert any("origClientOrderId=cid-query-lost" in str(request.url) for request in lost.seen)


def test_garbled_time_header_lets_a_protective_leg_use_a_stale_clock(tmp_path: Path) -> None:
    settings = replace(
        build_transport_settings(),
        time_sync_min=1,
        protect_stale_clock_max_min=10,
        ratelimit_refresh_min=60,
    )
    clock = Clock(1_700_000_000_000, 0)
    mode = {"fail": False}
    alerts: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fapi/v1/time":
            if mode["fail"]:
                return _garbled_weight(500, json={"code": -1000, "msg": "down"})
            return _garbled_weight(200, json={"serverTime": clock.wall})
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(200, json={"algoId": 9, "algoStatus": "NEW"})
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, settings=settings, alerts=alerts, clock=clock)
    estimate = box.transport.ensure_clock()
    assert estimate is not None
    assert estimate.server_ms == clock.wall
    assert alerts == []
    box.transport.ensure_exchange_info()
    mode["fail"] = True
    clock.mono += settings.time_sync_min * _MS_PER_MIN
    clock.wall += settings.time_sync_min * _MS_PER_MIN
    _extend_lease(box)
    protective = _dispatch(box, leg="sl", attempt_id="stale-time", client_order_id="cid-stale-time")
    body = box.adapter.place_algo_stop(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("0.001"),
        trigger=Decimal("100"),
        order_type="STOP_MARKET",
        client_id="cid-stale-time",
        dispatch=protective,
    )
    assert body["algoId"] == 9
    assert _state(box.conn, "stale-time") == ("ACCEPTED_NOT_TERMINAL", None)
    assert alerts == [("protect_stale", STALE_CLOCK_ALERT)]
    assert len(_posts(box.seen)) == 1


def test_garbled_header_on_exchange_info_stays_a_read_error(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return _garbled_weight(200, json=_INFO)
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, clock=clock)
    with pytest.raises(QuickReadError) as raised:
        box.transport.ensure_exchange_info()
    assert type(raised.value) is QuickReadError
    assert raised.value.category == READ_FAIL_CLOSED
    assert raised.value.sent is False


def test_overlong_exchange_digits_are_unparsable(tmp_path: Path) -> None:
    assert MAX_DIGIT_CHARS == 19
    assert header_int(_LONG) is None
    assert header_int("12") == 12
    assert binance_code({"code": _LONG}) is None
    assert binance_code({"code": "-" + _LONG}) is None
    assert binance_code({"code": "9" * 20}) is None
    assert binance_code({"code": "-1003"}) == -1003
    assert binance_code({"code": "9" * 19}) == int("9" * 19)
    assert info_interval_s({"interval": "MINUTE", "intervalNum": _LONG}) is None
    assert info_interval_s({"interval": "MINUTE", "intervalNum": "1"}) == 60
    assert interval_from_header(_LONG + "M") is None
    assert interval_from_header("1M") == 60
    parsed = parse_exchange_info(
        {
            "rateLimits": [
                {
                    "rateLimitType": "REQUEST_WEIGHT",
                    "interval": "MINUTE",
                    "intervalNum": _LONG,
                    "limit": 10,
                }
            ],
            "symbols": [{"symbol": "BTCUSDT", "filters": []}],
        }
    )
    assert parsed.limits == ()
    assert "BTCUSDT" in parsed.symbols
    assert success_view("POST", "/fapi/v1/order", {"orderId": _LONG}, 200).transport == "lost"
    assert success_view("POST", "/fapi/v1/order", {"algoId": _LONG}, 200).transport == "lost"
    assert (
        windows_from_headers(
            {f"X-MBX-USED-WEIGHT-{_LONG}M": "1"},
            limits=(RateLimit("REQUEST_WEIGHT", 60, 10),),
            account_fp="quick",
        )
        == ()
    )

    clock = Clock(1_700_000_000_000, 0)
    order = httpx.Response(
        200,
        json={"orderId": _LONG},
        headers={"X-MBX-USED-WEIGHT-1M": _LONG},
    )
    query = httpx.Response(200, json={"executedQty": "0"})
    box = _world(tmp_path, _routes(clock, order, query=query), clock=clock)
    dispatch = _dispatch(box, attempt_id="long-id", client_order_id="cid-long-id")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cid-long-id",
            dispatch=dispatch,
        )
    assert type(raised.value) is QuickTransportError
    assert raised.value.sent is True
    assert raised.value.category == UNKNOWN
    assert _state(box.conn, "long-id") == ("UNKNOWN_HELD", None)
    assert any("origClientOrderId=cid-long-id" in str(request.url) for request in box.seen)
