"""Review-round rf2 pins. MockTransport only. No real socket."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import Clock, connect
from tests.quick_live.test_adapter import _INFO
from tests.quick_live.test_probe import _armed, _reads, _run
from tests.quick_live.test_transport_rf1 import (
    _MS_PER_MIN,
    _auth,
    _dispatch,
    _extend_lease,
    _limited_read,
    _posts,
    _state,
    _world,
)

from jarvise_assist.futures import FAPI_BASE
from jarvise_assist.quick_live.client import PROTECT_MARKET_REFUSED, parse_usdt_wallet
from jarvise_assist.quick_live.errors import BANNED, READ_FAIL_CLOSED, is_success
from jarvise_assist.quick_live.fence import classify_outcome
from jarvise_assist.quick_live.probe import _place_reason, _wallet
from jarvise_assist.quick_live.probe import _Sent as _ProbeSent
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.settings_inert import inert_by_name
from jarvise_assist.quick_live.transport import (
    DEMO_FAPI_BASE,
    LIVE_FAPI_BASE,
    STALE_CLOCK_ALERT,
    STALE_EXINFO_ALERT,
    QuickReadError,
    QuickTransport,
    QuickTransportError,
    success_view,
)
from jarvise_assist.quick_live.transport import (
    _phase_timeout as phase_timeout,
)
from jarvise_assist.quick_live.transport_settings import (
    build_transport_settings,
    resolve_transport_settings,
)

pytestmark = pytest.mark.usefixtures("_no_socket")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _bare(base_url: str, venue: str) -> QuickTransport:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("socket")

    return QuickTransport(
        base_url=base_url,
        client=httpx.Client(transport=httpx.MockTransport(handler), trust_env=False),
        venue=venue,
    )


def test_algo_status_is_read_when_status_is_absent() -> None:
    for status in ("CANCELED", "EXPIRED", "REJECTED", "FILLED"):
        view = success_view("GET", "/fapi/v1/algoOrder", {"algoStatus": status}, 200)
        assert view.status == status
        assert classify_outcome(view, ()).state == "TERMINAL"
        assert classify_outcome(view, ()).terminal_outcome == status
    fresh = success_view("GET", "/fapi/v1/algoOrder", {"algoStatus": "NEW"}, 200)
    assert fresh.status == "NEW"
    assert classify_outcome(fresh, ()).state == "ACCEPTED_NOT_TERMINAL"
    echoed = success_view(
        "GET",
        "/fapi/v1/algoOrder",
        {"algoId": 5, "algoStatus": "CANCELED"},
        200,
    )
    assert echoed.status == "CANCELED"
    kept = success_view(
        "GET",
        "/fapi/v1/algoOrder",
        {"status": "NEW", "algoStatus": "CANCELED", "algoId": 5},
        200,
    )
    assert kept.status == "NEW"
    blank = success_view(
        "GET",
        "/fapi/v1/algoOrder",
        {"status": "", "algoStatus": "CANCELED", "algoId": 5},
        200,
    )
    assert blank.status == "NEW"


@pytest.mark.parametrize(
    ("status", "state", "outcome"),
    [
        ("CANCELED", "TERMINAL", "CANCELED"),
        ("EXPIRED", "TERMINAL", "EXPIRED"),
        ("REJECTED", "TERMINAL", "REJECTED"),
        ("FILLED", "TERMINAL", "FILLED"),
        ("NEW", "ACCEPTED_NOT_TERMINAL", None),
    ],
)
def test_algo_query_ingests_algo_status(tmp_path: Path, status: str, state: str, outcome: str | None) -> None:
    clock = Clock(1_700_000_000_000, 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(200, json={})
        if request.method == "GET" and request.url.path == "/fapi/v1/algoOrder":
            return httpx.Response(
                200,
                json={"symbol": "BTCUSDT", "algoId": 501, "clientAlgoId": client_id, "algoStatus": status},
            )
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, clock=clock)
    attempt_id = f"algo{status}"
    client_id = f"cid{status}"
    dispatch = _dispatch(box, leg="sl", attempt_id=attempt_id, client_order_id=client_id)
    body = box.adapter.place_algo_stop(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("0.001"),
        trigger=Decimal("100"),
        order_type="STOP_MARKET",
        client_id=client_id,
        dispatch=dispatch,
    )
    assert body["algoStatus"] == status
    assert _state(box.conn, attempt_id) == (state, outcome)


def test_missing_inert_table_arms_a_local_hold(tmp_path: Path) -> None:
    response = httpx.Response(418, json={"msg": "banned"})
    transport, conn, _clock, paths = _limited_read(tmp_path, response)
    conn.execute("DROP TABLE assist_quick_inert_setting")
    with pytest.raises(QuickReadError) as raised:
        transport.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert raised.value.category == BANNED
    assert transport.rate_refusal() == "rate_ban"
    before = len(paths)
    with pytest.raises(QuickReadError) as again:
        transport.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "ETHUSDT")])
    assert again.value.category == BANNED
    assert len(paths) == before


def test_huge_weight_header_is_ignored(tmp_path: Path) -> None:
    body = [
        {
            "symbol": "BTCUSDT",
            "positionAmt": "0",
            "entryPrice": "1",
            "markPrice": "1",
            "positionSide": "BOTH",
        }
    ]
    response = httpx.Response(200, json=body, headers={"X-MBX-USED-WEIGHT-1M": "9" * 30})
    transport, conn, _clock, _paths = _limited_read(tmp_path, response, load_info=True)
    assert transport.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")]) == body
    row = conn.execute("SELECT used FROM assist_quick_rate_state").fetchone()
    assert row is None

    banned = httpx.Response(
        418,
        json={"msg": "banned"},
        headers={"X-MBX-USED-WEIGHT-1M": "9" * 30},
    )
    ban_dir = tmp_path / "ban"
    ban_dir.mkdir()
    held, _conn, _clock2, paths = _limited_read(ban_dir, banned, load_info=True)
    with pytest.raises(QuickReadError) as raised:
        held.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert raised.value.category == BANNED
    before = len(paths)
    with pytest.raises(QuickReadError):
        held.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "ETHUSDT")])
    assert len(paths) == before
    assert held.rate_refusal() == "rate_ban"


def test_protective_reads_may_use_a_stale_clock_and_the_default_stays_strict(tmp_path: Path) -> None:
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
        path = request.url.path
        if path == "/fapi/v1/time":
            if fail["time"]:
                return httpx.Response(500, json={"code": -1000, "msg": "down"})
            return httpx.Response(200, json={"serverTime": clock.wall})
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if path == "/fapi/v3/positionRisk":
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "BTCUSDT",
                        "positionAmt": "0",
                        "entryPrice": "1",
                        "markPrice": "1",
                        "positionSide": "BOTH",
                    }
                ],
            )
        if path == "/fapi/v1/openOrders":
            return httpx.Response(200, json=[{"orderId": 1, "symbol": "BTCUSDT"}])
        if path == "/fapi/v1/openAlgoOrders":
            return httpx.Response(200, json=[{"algoId": 2, "symbol": "BTCUSDT"}])
        if path == "/fapi/v1/order":
            return httpx.Response(200, json={"orderId": 3, "status": "NEW", "symbol": "BTCUSDT"})
        if path == "/fapi/v1/algoOrder":
            return httpx.Response(200, json={"algoId": 4, "algoStatus": "NEW", "symbol": "BTCUSDT"})
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, settings=settings, alerts=alerts, clock=clock)
    box.transport.ensure_clock()
    box.transport.ensure_exchange_info()
    fail["time"] = True
    clock.mono += settings.time_sync_min * _MS_PER_MIN
    clock.wall += settings.time_sync_min * _MS_PER_MIN
    _extend_lease(box)
    with pytest.raises(QuickReadError):
        box.adapter.position_risk(symbol="BTCUSDT")
    leverage = _dispatch(box, leg="close", attempt_id="lev-close", client_order_id="cidlevclose")
    with pytest.raises(QuickTransportError) as clock_refused:
        box.adapter.set_leverage("BTCUSDT", 5, dispatch=leverage)
    assert clock_refused.value.category == "CLOCK"
    entry = _dispatch(box, attempt_id="stale-entry-read", client_order_id="cidentryread")
    with pytest.raises(QuickTransportError) as entry_refused:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cidentryread",
            dispatch=entry,
        )
    assert entry_refused.value.category == "CLOCK"
    assert _posts(box.seen) == []
    assert alerts == []
    assert box.adapter.position_risk(symbol="BTCUSDT", allow_stale=True) == []
    assert box.adapter.open_orders(symbol="BTCUSDT", allow_stale=True)[0]["orderId"] == 1
    assert box.adapter.open_algo_orders(symbol="BTCUSDT", allow_stale=True)[0]["algoId"] == 2
    assert (
        box.adapter.query_order_by_client_id(symbol="BTCUSDT", client_id="cidorder", allow_stale=True)[
            "orderId"
        ]
        == 3
    )
    assert (
        box.adapter.query_algo_by_client_id(symbol="BTCUSDT", client_id="cidalgo", allow_stale=True)[
            "algoStatus"
        ]
        == "NEW"
    )
    assert alerts == [("protect_stale", STALE_CLOCK_ALERT)]


def test_protective_market_without_reduce_only_is_refused_before_signing(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    box = _world(tmp_path, _reads_ok(clock), clock=clock)
    refused_dispatch = _dispatch(box, leg="close", attempt_id="shape", client_order_id="cidshape")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal("0.001"),
            reduce_only=False,
            client_id="cidshape",
            dispatch=refused_dispatch,
        )
    assert raised.value.sent is False
    assert raised.value.category == "NOT_SENT"
    assert raised.value.reason_th == PROTECT_MARKET_REFUSED
    assert box.seen == []
    missing = box.conn.execute("SELECT 1 FROM assist_quick_attempt WHERE attempt_id='shape'").fetchone()
    assert missing is None
    accepted = _dispatch(box, leg="close", attempt_id="shapeok", client_order_id="cidshapeok")
    body = box.adapter.market_order(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("0.001"),
        reduce_only=True,
        client_id="cidshapeok",
        dispatch=replace(accepted, prepared=box.adapter.prepare_write()),
    )
    assert body["orderId"] == 9
    assert len(_posts(box.seen)) == 1


def test_venue_is_bound_to_its_futures_host() -> None:
    from jarvise_assist.execute import trade_base_url
    from jarvise_assist.quick_live.transport import checked_allow
    from jarvise_assist.venue_window import probe_allow

    assert LIVE_FAPI_BASE == FAPI_BASE == trade_base_url("live")
    assert DEMO_FAPI_BASE == trade_base_url("testnet")
    _bare(DEMO_FAPI_BASE, "demo")
    _bare(LIVE_FAPI_BASE, "live")
    for base_url, venue in (
        (LIVE_FAPI_BASE, "demo"),
        (DEMO_FAPI_BASE, "live"),
        ("https://quick.test", "live"),
        ("https://quick.test", "demo"),
        (LIVE_FAPI_BASE, "paper"),
        (DEMO_FAPI_BASE + "/", "demo"),
        (LIVE_FAPI_BASE + "/", "live"),
    ):
        with pytest.raises(ValueError, match="venue host"):
            _bare(base_url, venue)
    refused = checked_allow(
        probe_allow(),
        base_url=DEMO_FAPI_BASE,
        venue="live",
        trade_key=None,
        read_key=None,
    )
    assert isinstance(refused, str)


def test_wallet_and_order_rows_fail_closed(tmp_path: Path) -> None:
    assert parse_usdt_wallet([{"asset": "USDT", "balance": "0", "availableBalance": "0"}]) == (
        Decimal("0"),
        Decimal("0"),
    )
    assert parse_usdt_wallet(
        [
            {"asset": "BTC", "balance": "1", "availableBalance": "1"},
            {"asset": "USDT", "balance": "2", "availableBalance": "1.5"},
        ]
    ) == (Decimal("2"), Decimal("1.5"))
    for body in (
        [],
        [{"asset": "BTC", "balance": "1", "availableBalance": "1"}],
        [{"asset": "USDT", "balance": "1"}],
        [{"asset": "USDT", "balance": "1", "availableBalance": ""}],
        [{"asset": "USDT", "balance": "nope", "availableBalance": "1"}],
        ["USDT", {"asset": "USDT", "balance": "1", "availableBalance": "1"}],
        {"asset": "USDT"},
    ):
        with pytest.raises(QuickReadError) as raised:
            parse_usdt_wallet(body)
        assert raised.value.category == READ_FAIL_CLOSED
        with pytest.raises(QuickReadError):
            _wallet(body)
    mode = {"wallet": "missing"}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        if path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if path == "/fapi/v3/balance":
            if mode["wallet"] == "missing":
                return httpx.Response(200, json=[{"asset": "BTC", "balance": "1", "availableBalance": "1"}])
            if mode["wallet"] == "junk":
                return httpx.Response(
                    200,
                    json=[{"asset": "USDT", "balance": "nope", "availableBalance": "1"}],
                )
            return httpx.Response(
                200,
                json=[{"asset": "USDT", "balance": "3", "availableBalance": "2"}],
            )
        if path == "/fapi/v1/openOrders":
            return httpx.Response(200, json=[{"orderId": 1}, "nope"])
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler)
    with pytest.raises(QuickReadError):
        box.adapter.usdt_wallet_and_available()
    mode["wallet"] = "junk"
    with pytest.raises(QuickReadError):
        box.adapter.usdt_wallet_and_available()
    mode["wallet"] = "ok"
    assert box.adapter.usdt_wallet_and_available() == (Decimal("3"), Decimal("2"))
    with pytest.raises(QuickReadError):
        box.adapter.open_orders(symbol="BTCUSDT")


def test_empty_symbols_keeps_the_previous_cache_and_throttles_the_alert(tmp_path: Path) -> None:
    settings = replace(
        build_transport_settings(),
        time_sync_min=60,
        ratelimit_refresh_min=5,
        protect_stale_exinfo_max_min=60,
        protect_stale_clock_max_min=1440,
        protect_stale_alert_min=15,
    )
    clock = Clock(1_700_000_000_000, 0)
    payload: dict[str, object] = {"info": _INFO}
    alerts: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=payload["info"])
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, settings=settings, alerts=alerts, clock=clock)
    box.transport.ensure_clock()
    first = box.adapter.symbol_filters("BTCUSDT")
    payload["info"] = {"symbols": []}
    clock.mono += settings.ratelimit_refresh_min * _MS_PER_MIN
    clock.wall += settings.ratelimit_refresh_min * _MS_PER_MIN
    _extend_lease(box)
    with pytest.raises(QuickReadError):
        box.adapter.symbol_filters("BTCUSDT")
    entry = _dispatch(box, attempt_id="empty-info", client_order_id="cidemptyinfo")
    with pytest.raises(QuickReadError):
        box.adapter.market_order(
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal("0.001"),
            client_id="cidemptyinfo",
            dispatch=entry,
        )
    assert _posts(box.seen) == []
    assert alerts == []
    kept = box.adapter.symbol_filters("BTCUSDT", allow_stale=True)
    assert kept.tick_size == first.tick_size
    assert alerts == [("protect_stale", STALE_EXINFO_ALERT)]
    again = box.adapter.symbol_filters("BTCUSDT", allow_stale=True)
    assert again.tick_size == first.tick_size
    assert len(alerts) == 1
    clock.mono += settings.protect_stale_alert_min * _MS_PER_MIN
    clock.wall += settings.protect_stale_alert_min * _MS_PER_MIN
    box.adapter.symbol_filters("BTCUSDT", allow_stale=True)
    assert len(alerts) == 2

    bare_dir = tmp_path / "empty"
    bare_dir.mkdir()
    payload["info"] = {}
    bare = _world(bare_dir, handler, settings=settings, clock=clock)
    with pytest.raises(QuickReadError):
        bare.transport.ensure_exchange_info()
    with pytest.raises(QuickReadError):
        bare.transport.ensure_exchange_info(allow_stale=True)


def test_stale_clock_bound_covers_the_sync_interval(tmp_path: Path) -> None:
    settings = build_transport_settings()
    assert settings.time_sync_min == 10
    assert settings.protect_stale_clock_max_min == 60
    assert settings.protect_stale_alert_min == 15
    assert settings.protect_stale_clock_max_min >= settings.time_sync_min
    entry = inert_by_name("qpalert")
    assert entry is not None
    assert entry.key == "quick_protect_stale_alert_min"
    assert entry.default == 15
    assert entry.minimum == 1
    assert entry.maximum == 120
    with pytest.raises(ValueError, match="transport invariant"):
        build_transport_settings(
            {
                "quick_time_sync_min": "60",
                "quick_protect_stale_clock_max_min": "10",
            }
        )
    conn = connect(tmp_path)
    set_inert_override(conn, "quick_time_sync_min", 60, 1)
    with pytest.raises(ValueError, match="transport invariant"):
        set_inert_override(conn, "quick_protect_stale_clock_max_min", 10, 2)
    stored = conn.execute(
        "SELECT 1 FROM assist_quick_inert_setting WHERE key='quick_protect_stale_clock_max_min'"
    ).fetchone()
    assert stored is None
    resolved = resolve_transport_settings(conn)
    assert resolved.time_sync_min == 60
    assert resolved.protect_stale_clock_max_min == 60


def test_deadline_docs_match_the_post_hoc_check() -> None:
    import jarvise_assist.quick_live.errors as errors
    import jarvise_assist.quick_live.transport as transport

    assert errors.__doc__ is not None and "post-hoc" in errors.__doc__
    assert "UNKNOWN_HELD" in errors.__doc__
    assert "marginType" in errors.__doc__
    assert transport.__doc__ is not None and "post-hoc" in transport.__doc__
    assert "marginType" in transport.__doc__
    assert is_success.__doc__ is not None and "deadline" in is_success.__doc__
    assert phase_timeout.__doc__ is not None and "post-hoc" in phase_timeout.__doc__
    text = Path(__file__).resolve().parents[2].joinpath("docs/ops/quick-live.md").read_text()
    assert "rate-state rows for venue `demo`" in text
    assert "GTX limit resting" in text


def test_probe_reports_a_rate_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _armed(tmp_path)
    armed = {"ban": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/exchangeInfo":
            armed["ban"] = True
        return _reads(request)

    def refusal(self: QuickTransport) -> str | None:
        del self
        if armed["ban"]:
            return "rate_ban"
        return None

    monkeypatch.setattr(QuickTransport, "rate_refusal", refusal)
    payload, calls = _run(conn, handler, order=True, confirm="quick-demo-probe:BTCUSDT")
    assert payload["ok"] is False
    assert payload["reason"] == "rate"
    assert payload["writes"] == 0
    assert not any(request.method == "POST" for request in calls)
    assert _place_reason(_ProbeSent(False, "persist", None, None)) == "persist"
    assert _place_reason(_ProbeSent(False, "BANNED", None, None)) == "rate"


def _reads_ok(clock: Clock):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        if request.method == "POST":
            return httpx.Response(200, json={"orderId": 9, "status": "NEW"})
        return httpx.Response(200, json=[])

    return handler
