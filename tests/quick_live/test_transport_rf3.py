"""Review-round rf3 pins. MockTransport only. No real socket."""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import Clock
from tests.quick_live.test_adapter import _INFO
from tests.quick_live.test_probe import _armed, _reads, _run
from tests.quick_live.test_transport_rf1 import (
    _MS_PER_MIN,
    _auth,
    _dispatch,
    _extend_lease,
    _limited_read,
    _posts,
    _world,
)

from jarvise_assist.quick_live.errors import (
    BANNED,
    RATE_COOLDOWN,
    READ_FAIL_CLOSED,
    binance_code,
)
from jarvise_assist.quick_live.probe import _count_list, _place_reason, _probe_send
from jarvise_assist.quick_live.probe import _Sent as _ProbeSent
from jarvise_assist.quick_live.settings_inert import inert_by_name, parse_inert_int
from jarvise_assist.quick_live.transport import (
    SKEW_ENTRY,
    QuickReadError,
    QuickTransportError,
    parse_exchange_info,
    success_view,
)
from jarvise_assist.quick_live.transport import (
    _header_int as header_int,
)
from jarvise_assist.quick_live.transport_settings import build_transport_settings

pytestmark = pytest.mark.usefixtures("_no_socket")

_SUPERSCRIPT = "\u00b2"
_RAW_SUPERSCRIPT = b"\xc2\xb2"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _position() -> list[dict[str, str]]:
    return [
        {
            "symbol": "BTCUSDT",
            "positionAmt": "0",
            "entryPrice": "1",
            "markPrice": "1",
            "positionSide": "BOTH",
        }
    ]


def _header_has_non_ascii_digit(response: httpx.Response, name: str) -> None:
    value = response.headers[name]
    assert value == _RAW_SUPERSCRIPT.decode("utf-8")
    assert not value.isascii()
    assert any(ch.isdigit() for ch in value)


def _next_send_stays_local(transport, paths: list[str], *, category: str, token: str) -> None:
    before = len(paths)
    with pytest.raises(QuickReadError) as again:
        transport.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "ETHUSDT")])
    assert again.value.category == category
    assert len(paths) == before
    assert transport.rate_refusal() == token


def test_non_ascii_digits_are_not_passed_to_int() -> None:
    with pytest.raises(ValueError, match="non-ascii"):
        header_int(_SUPERSCRIPT)
    assert header_int("12") == 12
    assert header_int("9" * 30) is None
    assert binance_code({"code": _SUPERSCRIPT}) is None
    assert binance_code({"code": "-1003"}) == -1003
    assert binance_code({"code": "200"}) == 200
    view = success_view("DELETE", "/fapi/v1/order", {"orderId": _SUPERSCRIPT}, 200)
    assert view.transport == "lost"
    parsed = parse_exchange_info(
        {
            "rateLimits": [
                {
                    "rateLimitType": "REQUEST_WEIGHT",
                    "interval": "MINUTE",
                    "intervalNum": _SUPERSCRIPT,
                    "limit": 10,
                }
            ],
            "symbols": [{"symbol": "BTCUSDT", "filters": []}],
        }
    )
    assert parsed.limits == ()
    assert "BTCUSDT" in parsed.symbols


def test_garbled_retry_after_on_a_limited_reply_arms_a_local_hold(tmp_path: Path) -> None:
    limited = httpx.Response(
        429,
        json={"msg": "slow"},
        headers=[(b"Retry-After", _RAW_SUPERSCRIPT)],
    )
    _header_has_non_ascii_digit(limited, "Retry-After")
    transport, _conn, _clock, paths = _limited_read(tmp_path, limited)
    with pytest.raises(QuickReadError) as raised:
        transport.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert raised.value.category == RATE_COOLDOWN
    assert type(raised.value) is QuickReadError
    _next_send_stays_local(transport, paths, category=RATE_COOLDOWN, token="rate_cooldown")

    banned = httpx.Response(
        418,
        json={"msg": "banned"},
        headers=[(b"Retry-After", _RAW_SUPERSCRIPT)],
    )
    _header_has_non_ascii_digit(banned, "Retry-After")
    ban_dir = tmp_path / "ban"
    ban_dir.mkdir()
    held, _conn2, _clock2, ban_paths = _limited_read(ban_dir, banned)
    with pytest.raises(QuickReadError) as ban_raised:
        held.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert ban_raised.value.category == BANNED
    _next_send_stays_local(held, ban_paths, category=BANNED, token="rate_ban")

    coded = httpx.Response(
        400,
        json={"code": -1003, "msg": "Too many requests"},
        headers=[(b"Retry-After", _RAW_SUPERSCRIPT)],
    )
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    coded_transport, _conn3, _clock3, code_paths = _limited_read(code_dir, coded)
    with pytest.raises(QuickReadError) as code_raised:
        coded_transport.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert code_raised.value.category == RATE_COOLDOWN
    _next_send_stays_local(coded_transport, code_paths, category=RATE_COOLDOWN, token="rate_cooldown")


def test_non_ascii_weight_header_on_a_200_is_a_read_error(tmp_path: Path) -> None:
    response = httpx.Response(
        200,
        json=_position(),
        headers=[(b"X-MBX-USED-WEIGHT-1M", _RAW_SUPERSCRIPT)],
    )
    _header_has_non_ascii_digit(response, "X-MBX-USED-WEIGHT-1M")
    transport, conn, _clock, _paths = _limited_read(tmp_path, response, load_info=True)
    with pytest.raises(QuickReadError) as raised:
        transport.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert type(raised.value) is QuickReadError
    assert raised.value.category == READ_FAIL_CLOSED
    assert transport.rate_refusal() is None
    assert conn.execute("SELECT used FROM assist_quick_rate_state").fetchone() is None

    body = {"code": _SUPERSCRIPT}
    assert binance_code(body) is None
    coded = httpx.Response(200, json=body)
    code_dir = tmp_path / "body"
    code_dir.mkdir()
    reader, _conn2, _clock2, _paths2 = _limited_read(code_dir, coded, load_info=True)
    assert reader.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")]) == body


def test_exchange_info_ignores_a_non_ascii_interval(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000_000, 0)
    body = {
        "rateLimits": [
            {
                "rateLimitType": "REQUEST_WEIGHT",
                "interval": "MINUTE",
                "intervalNum": _SUPERSCRIPT,
                "limit": 10,
            }
        ],
        "symbols": [{"symbol": "BTCUSDT", "filters": []}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=body)
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, clock=clock)
    snapshot = box.transport.ensure_exchange_info()
    assert snapshot.limits == ()
    assert "BTCUSDT" in snapshot.symbols


def test_skew_gate_covers_non_protective_writes(tmp_path: Path) -> None:
    settings = build_transport_settings()
    clock = Clock(1_700_000_000_000, 0)
    extra = settings.max_clock_skew_ms + 1

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall + extra})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json={"orderId": 9, "status": "NEW"})

    box = _world(tmp_path, handler, settings=settings, clock=clock)
    leverage = _dispatch(box, leg="close", attempt_id="lev-skew", client_order_id="cidlevskew")
    with pytest.raises(QuickTransportError) as lev:
        box.adapter.set_leverage("BTCUSDT", 5, dispatch=leverage)
    assert lev.value.sent is False
    assert lev.value.category == "CLOCK"
    assert lev.value.reason_th == SKEW_ENTRY
    isolated = _dispatch(box, leg="sl", attempt_id="iso-skew", client_order_id="cidisoskew")
    with pytest.raises(QuickTransportError) as iso:
        box.adapter.set_isolated("BTCUSDT", dispatch=isolated)
    assert iso.value.sent is False
    assert iso.value.reason_th == SKEW_ENTRY
    assert _posts(box.seen) == []
    protective = _dispatch(box, leg="sl", attempt_id="sl-skew", client_order_id="cidslskew")
    body = box.adapter.market_order(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("0.001"),
        reduce_only=True,
        client_id="cidslskew",
        dispatch=protective,
    )
    assert body["orderId"] == 9
    assert len(_posts(box.seen)) == 1


def test_raising_alert_hook_does_not_break_the_call(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    def boom(_kind: str, _payload: dict[str, str]) -> None:
        raise RuntimeError("secret detail")

    settings = replace(
        build_transport_settings(),
        time_sync_min=1,
        protect_stale_clock_max_min=10,
        ratelimit_refresh_min=60,
    )
    clock = Clock(1_700_000_000_000, 0)
    fail = {"time": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            if fail["time"]:
                return httpx.Response(500, json={"code": -1000, "msg": "down"})
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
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

    box = _world(tmp_path, handler, settings=settings, clock=clock)
    box.transport._alert = boom
    box.transport.ensure_clock()
    box.transport.ensure_exchange_info()
    fail["time"] = True
    clock.mono += settings.time_sync_min * _MS_PER_MIN
    clock.wall += settings.time_sync_min * _MS_PER_MIN
    _extend_lease(box)
    with caplog.at_level(logging.WARNING):
        assert box.adapter.position_risk(symbol="BTCUSDT", allow_stale=True) == []
    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text

    caplog.clear()
    banned = httpx.Response(418, json={"msg": "banned"})
    ban_dir = tmp_path / "alert-ban"
    ban_dir.mkdir()
    held, _conn, _clock2, paths = _limited_read(ban_dir, banned)
    held._alert = boom
    with caplog.at_level(logging.WARNING):
        with pytest.raises(QuickReadError) as raised:
            held.signed_read(_auth(), "/fapi/v3/positionRisk", [("symbol", "BTCUSDT")])
    assert raised.value.category == BANNED
    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text
    _next_send_stays_local(held, paths, category=BANNED, token="rate_ban")


def test_failed_exchange_info_refresh_backs_off(tmp_path: Path) -> None:
    settings = replace(
        build_transport_settings(),
        ratelimit_refresh_min=1,
        exchange_info_fail_backoff_s=60,
        protect_stale_exinfo_max_min=10,
    )
    clock = Clock(1_700_000_000_000, 0)
    mode = {"info": "ok"}
    counts = {"info": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            counts["info"] += 1
            if mode["info"] == "ok":
                return httpx.Response(200, json=_INFO)
            return httpx.Response(500, json={"code": -1000, "msg": "down"})
        return httpx.Response(200, json=[])

    box = _world(tmp_path, handler, settings=settings, clock=clock)
    first = box.transport.ensure_exchange_info()
    assert "BTCUSDT" in first.symbols
    assert counts["info"] == 1
    mode["info"] = "down"
    clock.mono += _MS_PER_MIN
    clock.wall += _MS_PER_MIN
    with pytest.raises(QuickReadError):
        box.transport.ensure_exchange_info()
    assert counts["info"] == 2
    with pytest.raises(QuickReadError):
        box.transport.symbol_limits("BTCUSDT")
    with pytest.raises(QuickReadError):
        box.transport.ensure_exchange_info(force=True)
    assert counts["info"] == 2
    stale = box.transport.ensure_exchange_info(allow_stale=True)
    assert stale.symbols == first.symbols
    assert counts["info"] == 2
    clock.mono += settings.exchange_info_fail_backoff_s * 1000
    with pytest.raises(QuickReadError):
        box.transport.ensure_exchange_info()
    assert counts["info"] == 3
    entry = inert_by_name("qxback")
    assert entry is not None
    assert entry.key == "quick_exchange_info_fail_backoff_s"
    assert entry.default == 60
    assert entry.minimum == 5
    assert entry.maximum == 600
    assert build_transport_settings().exchange_info_fail_backoff_s == 60
    assert parse_inert_int("quick_exchange_info_fail_backoff_s", 60) == 60
    with pytest.raises(ValueError):
        parse_inert_int("quick_exchange_info_fail_backoff_s", 4)
    with pytest.raises(ValueError):
        parse_inert_int("quick_exchange_info_fail_backoff_s", 601)


def test_probe_count_and_place_reason(tmp_path: Path) -> None:
    assert _count_list([]) == 0
    assert _count_list([{"orderId": 1}]) == 1
    assert _count_list({"orderId": 1}) == "unknown"
    assert _count_list([{"orderId": 1}, "bad"]) == "unknown"
    assert _count_list(None) == "unknown"
    assert _place_reason(None) == "clock"
    assert _place_reason(_ProbeSent(False, "venue_window", None, None)) == "venue_window"
    assert _place_reason(_ProbeSent(False, "persist", None, None)) == "persist"
    assert _place_reason(_ProbeSent(False, "BANNED", None, None)) == "rate"

    conn = _armed(tmp_path)

    def bad_rows(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/openOrders":
            return httpx.Response(200, json={"code": _SUPERSCRIPT})
        if request.url.path == "/fapi/v1/openAlgoOrders":
            return httpx.Response(200, json=["bad", {"algoId": 1}])
        return _reads(request)

    payload, calls = _run(conn, bad_rows)
    assert payload["ok"] is True
    assert payload["open_orders"] == "unknown"
    assert payload["open_algo_orders"] == "unknown"
    assert not any(request.method == "POST" for request in calls)

    clock_dir = tmp_path / "clock"
    clock_dir.mkdir()
    clock = Clock(1_700_000_000_000, 0)

    def quiet(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": clock.wall})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json=[])

    box = _world(clock_dir, quiet, clock=clock)
    box.transport.ensure_clock = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    place = _probe_send(
        box.transport,
        trade_auth=box.trade,
        read_auth=_auth("read-key-demo"),
        method="POST",
        path="/fapi/v1/order",
        pairs=[("symbol", "BTCUSDT"), ("side", "BUY"), ("type", "LIMIT")],
        client_order_id="qdpclock",
        symbol="BTCUSDT",
        settings=box.transport.settings,
        persist=lambda _record: True,
        query_pairs=[("symbol", "BTCUSDT")],
    )
    assert place is None
    assert _place_reason(place) == "clock"
    assert _posts(box.seen) == []

    window = sqlite3.connect(os.environ["JARVISE_DB"])
    window.execute(
        """
        INSERT INTO assist_venue_window (id, state, set_at_ms, set_by, reason)
        VALUES (1, 'freeze_new', 1, 'test', 'window')
        """
    )
    window.commit()
    window.close()
    refused, refused_calls = _run(conn, _reads, order=True, confirm="quick-demo-probe:BTCUSDT")
    assert refused["ok"] is False
    assert refused["reason"] == "venue_window"
    assert refused["writes"] == 0
    assert not any(request.method == "POST" for request in refused_calls)
