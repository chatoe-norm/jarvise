"""Production ledger reader. Mock transport only. No socket."""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import Clock, connect

from jarvise_assist.quick_live.client import BinanceAdapter
from jarvise_assist.quick_live.errors import READ_FAIL_CLOSED
from jarvise_assist.quick_live.reader import QuickLedgerReader
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.transport import (
    DEMO_FAPI_BASE,
    SYMBOL_REQUIRED,
    QuickReadError,
    QuickTransport,
)
from jarvise_exchange.binance_spot import BinanceAuth

pytestmark = pytest.mark.usefixtures("_no_socket")

_SEEN: list[str] = []
_ROOT = Path(__file__).resolve().parents[2]
_DB = 0


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _note(request: httpx.Request) -> None:
    assert request.method == "GET"
    _SEEN.append(f"{request.method} {request.url.path}")


def _auth() -> BinanceAuth:
    return BinanceAuth(api_key="read-key", hmac_secret="read-secret")


def _reader(tmp_path: Path, handler, **kwargs: object) -> tuple[QuickLedgerReader, list[httpx.Request]]:
    global _DB
    _DB += 1
    seen: list[httpx.Request] = []
    clock = Clock(1_700_000_000_000, 0)

    def wrapped(request: httpx.Request) -> httpx.Response:
        _note(request)
        seen.append(request)
        return handler(request)

    transport = QuickTransport(
        base_url=DEMO_FAPI_BASE,
        client=httpx.Client(transport=httpx.MockTransport(wrapped), trust_env=False),
        venue="demo",
        conn=connect(tmp_path, f"reader-{_DB}.db"),
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    return QuickLedgerReader(transport, _auth(), **kwargs), seen


def _ok(request: httpx.Request, body: object) -> httpx.Response:
    if request.url.path == "/fapi/v1/time":
        return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
    return httpx.Response(
        200,
        json=body,
        headers={"X-MBX-USED-WEIGHT-1M": "1"},
    )


def _position(amt: str = "1", **extra: object) -> dict[str, object]:
    row: dict[str, object] = {
        "symbol": "BTCUSDT",
        "positionAmt": amt,
        "entryPrice": "100",
        "markPrice": "100",
        "positionSide": "BOTH",
        "updateTime": 1_700_000_000_000,
        "unRealizedProfit": "0.5",
    }
    row.update(extra)
    return row


def _stop(**extra: object) -> dict[str, object]:
    row: dict[str, object] = {
        "symbol": "BTCUSDT",
        "algoId": "7",
        "clientAlgoId": "cid-sl",
        "type": "STOP_MARKET",
        "side": "SELL",
        "reduceOnly": True,
        "closePosition": False,
        "algoStatus": "NEW",
        "quantity": "1",
        "triggerPrice": "90",
    }
    row.update(extra)
    return row


def test_adapter_still_refuses_account_wide_position_risk(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        _note(request)
        raise AssertionError(request.url.path)

    clock = Clock(1_700_000_000_000, 0)
    transport = QuickTransport(
        base_url=DEMO_FAPI_BASE,
        client=httpx.Client(transport=httpx.MockTransport(handler), trust_env=False),
        venue="demo",
        conn=connect(tmp_path),
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    auth = _auth()
    adapter = BinanceAdapter(transport, conn=connect(tmp_path, "adapter.db"), trade_auth=auth, read_auth=auth)
    before = len(_SEEN)
    with pytest.raises(QuickReadError) as raised:
        adapter.position_risk(symbol=None)
    assert raised.value.reason_th == SYMBOL_REQUIRED
    assert len(_SEEN) == before


def test_reader_maps_each_read(tmp_path: Path) -> None:
    state: dict[str, object] = {
        "positions": [_position(), _position("0", symbol="ETHUSDT")],
        "orders": [{"symbol": "BTCUSDT", "orderId": 4, "side": "BUY", "type": "LIMIT"}],
        "algos": [_stop()],
        "trades": [
            {
                "id": 3,
                "orderId": 55,
                "symbol": "BTCUSDT",
                "side": "SELL",
                "qty": "1.5",
                "price": "90",
                "realizedPnl": "-1",
                "commission": "0.01",
                "commissionAsset": "USDT",
                "time": 11,
                "asset_price": "1",
            }
        ],
        "income": [
            {
                "symbol": "BTCUSDT",
                "incomeType": "FUNDING_FEE",
                "income": "-0.01",
                "time": 11,
                "tranId": "9",
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fapi/v3/positionRisk":
            return _ok(request, state["positions"])
        if path == "/fapi/v1/openOrders":
            return _ok(request, state["orders"])
        if path == "/fapi/v1/openAlgoOrders":
            query = str(request.url.query)
            assert "algoType=CONDITIONAL" in query
            assert "symbol=" not in query
            return _ok(request, state["algos"])
        if path == "/fapi/v1/userTrades":
            query = str(request.url.query)
            assert "symbol=BTCUSDT" in query
            assert "fromId=3" in query
            assert "limit=1000" in query
            return _ok(request, state["trades"])
        if path == "/fapi/v1/income":
            query = str(request.url.query)
            assert "incomeType=FUNDING_FEE" in query
            assert "limit=1000" in query
            assert "symbol=" not in query
            return _ok(request, state["income"])
        if path == "/fapi/v3/balance":
            return _ok(
                request,
                [{"asset": "USDT", "balance": "10", "availableBalance": "8"}],
            )
        return _ok(request, [])

    reader, _seen = _reader(tmp_path, handler, unit_usdt="10", fee_bps_per_side="6")
    positions = reader.position_risk(symbol=None)
    assert [row.symbol for row in positions] == ["BTCUSDT"]
    assert positions[0].update_time_ms == 1_700_000_000_000
    assert positions[0].position_amt == Decimal("1")
    assert reader.cached_unrealized_usdt() == "0.5"
    assert reader.open_orders(symbol=None)[0]["orderId"] == 4
    assert "risk_u" not in reader.open_orders(symbol="BTCUSDT")[0]
    algos = reader.open_algo_orders(symbol=None)
    assert algos[0]["algoId"] == "7"
    assert "risk_u" not in algos[0]
    trade = reader.user_trades(symbol="BTCUSDT", from_id=3, limit=1000)[0]
    assert trade["qty"] == "-1.5"
    assert trade["realizedPnl"] == "-1"
    assert trade["commission"] == "0.01"
    assert trade["asset_price"] == "1"
    assert trade["id"] == 3
    assert reader.income(symbol=None)[0]["tranId"] == "9"
    balance, available = reader.usdt_wallet()
    assert balance == Decimal("10")
    assert available == Decimal("8")
    assert isinstance(reader.server_time_ms(), int)


def test_query_not_found_is_none_and_other_errors_raise(tmp_path: Path) -> None:
    script = {"code": -2013, "status": 400}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in {"/fapi/v1/order", "/fapi/v1/algoOrder"}:
            return httpx.Response(script["status"], json={"code": script["code"], "msg": "missing"})
        return _ok(request, {})

    reader, _seen = _reader(tmp_path, handler)
    assert reader.query_order(symbol="BTCUSDT", orig_client_order_id="cid") is None
    script["code"] = -2011
    assert reader.query_algo_order(symbol="BTCUSDT", algo_id="9") is None
    script["status"] = 404
    script["code"] = -1000
    assert reader.query_order(symbol="BTCUSDT", orig_client_order_id="cid") is None
    script["status"] = 400
    script["code"] = -2019
    with pytest.raises(QuickReadError) as raised:
        reader.query_algo_order(symbol="BTCUSDT", client_algo_id="cid")
    assert raised.value.code == -2019
    assert raised.value.category == READ_FAIL_CLOSED


def test_non_list_and_non_dict_bodies_fail_closed(tmp_path: Path) -> None:
    body: object = {"nope": True}

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(request, body)

    reader, _seen = _reader(tmp_path, handler)
    with pytest.raises(QuickReadError):
        reader.position_risk(symbol=None)
    body = [1]
    with pytest.raises(QuickReadError):
        reader.open_orders(symbol=None)
    body = ["nope"]
    with pytest.raises(QuickReadError):
        reader.query_order(symbol="BTCUSDT", orig_client_order_id="cid")


def test_position_risk_u_uses_the_cache_and_no_extra_request(tmp_path: Path) -> None:
    state: dict[str, object] = {
        "positions": [_position()],
        "algos": [_stop(), _stop(triggerPrice="95", algoId="8")],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v3/positionRisk":
            return _ok(request, state["positions"])
        if request.url.path == "/fapi/v1/openAlgoOrders":
            return _ok(request, state["algos"])
        return _ok(request, [])

    bare, bare_seen = _reader(tmp_path, handler)
    assert bare.position_risk_u("BTCUSDT") is None
    assert bare_seen == []

    reader, seen = _reader(tmp_path, handler, unit_usdt="10", fee_bps_per_side="6")
    reader.position_risk(symbol=None)
    reader.open_algo_orders(symbol=None)
    before = len(seen)
    assert reader.position_risk_u("BTCUSDT") == "1.0054"
    assert len(seen) == before
    assert reader.position_risk_u("ETHUSDT") is None
    assert len(seen) == before

    state["algos"] = []
    reader.open_algo_orders(symbol=None)
    before = len(seen)
    assert reader.position_risk_u("BTCUSDT") is None
    assert len(seen) == before

    state["algos"] = [_stop(quantity="0.1")]
    reader.open_algo_orders(symbol=None)
    assert reader.position_risk_u("BTCUSDT") is None

    state["algos"] = [_stop(triggerPrice="nope")]
    reader.open_algo_orders(symbol=None)
    assert reader.position_risk_u("BTCUSDT") is None

    state["algos"] = [_stop(closePosition=True, quantity="0", reduceOnly=False)]
    reader.open_algo_orders(symbol=None)
    assert reader.position_risk_u("BTCUSDT") == "1.0054"

    missing, seen_missing = _reader(tmp_path, handler)
    missing.position_risk(symbol=None)
    missing.open_algo_orders(symbol=None)
    before = len(seen_missing)
    assert missing.position_risk_u("BTCUSDT") is None
    assert len(seen_missing) == before

    fee_only, seen_fee = _reader(tmp_path, handler, fee_bps_per_side="6")
    fee_only.position_risk(symbol=None)
    fee_only.open_algo_orders(symbol=None)
    before = len(seen_fee)
    assert fee_only.position_risk_u("BTCUSDT") is None
    assert len(seen_fee) == before

    unit_only, seen_unit = _reader(tmp_path, handler, unit_usdt="10")
    unit_only.position_risk(symbol=None)
    unit_only.open_algo_orders(symbol=None)
    before = len(seen_unit)
    assert unit_only.position_risk_u("BTCUSDT") is None
    assert len(seen_unit) == before

    state["positions"] = [
        _position("1", positionSide="LONG"),
        _position("-1", positionSide="SHORT", symbol="BTCUSDT"),
    ]
    reader.position_risk(symbol=None)
    before = len(seen)
    assert reader.position_risk_u("BTCUSDT") is None
    assert len(seen) == before


def test_symbol_scoped_read_does_not_drop_the_account_cache(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v3/positionRisk" and "symbol=" in str(request.url.query):
            return _ok(request, [])
        if request.url.path == "/fapi/v3/positionRisk":
            return _ok(request, [_position()])
        if request.url.path == "/fapi/v1/openAlgoOrders":
            return _ok(request, [_stop()])
        return _ok(request, [])

    reader, seen = _reader(tmp_path, handler, unit_usdt="10", fee_bps_per_side="6")
    reader.position_risk(symbol=None)
    reader.open_algo_orders(symbol=None)
    reader.position_risk(symbol="ETHUSDT")
    before = len(seen)
    assert reader.position_risk_u("BTCUSDT") == "1.0054"
    assert len(seen) == before


def test_full_trade_page_is_truncated_by_the_ledger(tmp_path: Path) -> None:
    from tests.quick_live.test_ledger import VENUE, WALL, ExchangeBook, _account

    from jarvise_assist.quick_live.ledger import Proposal, admit_quick_entry, repair_ledger

    conn, fp = _account(tmp_path)
    try:
        assert admit_quick_entry(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbol="BTCUSDT",
            holder="entry-1",
            now_wall_ms=WALL,
            now_mono_ms=5_000_000,
            proposal=Proposal("intent-1", "1", "10", "1"),
            reader=ExchangeBook(),
        ).ok
        assert set_inert_override(conn, "quick_ledger_trade_pages_max", 1, WALL).ok
        trades = [
            {
                "id": index,
                "orderId": 1,
                "symbol": "BTCUSDT",
                "side": "BUY",
                "qty": "0.001",
                "price": "1",
                "realizedPnl": "0",
                "commission": "0",
                "commissionAsset": "USDT",
                "time": WALL,
            }
            for index in range(1000)
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/fapi/v1/userTrades":
                return _ok(request, trades)
            return _ok(request, [])

        reader, _seen = _reader(tmp_path, handler, unit_usdt="1", fee_bps_per_side="6")
        repaired = repair_ledger(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbols=("BTCUSDT",),
            reader=reader,
            now_ms=WALL,
        )
        assert repaired.ok is False
        assert repaired.reason == "truncated"
    finally:
        conn.close()


def test_new_modules_do_not_import_or_call_order_sends() -> None:
    banned = {
        "deliver_signed",
        "market_order",
        "place_algo_stop",
        "cancel_order",
        "cancel_algo",
        "cancel_algo_by_client_id",
    }
    for name in ("reader.py", "feed.py", "armed.py"):
        tree = ast.parse((_ROOT / "src" / "jarvise_assist" / "quick_live" / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert banned.isdisjoint(alias.name for alias in node.names)
            elif isinstance(node, ast.Attribute):
                assert node.attr not in banned
            elif isinstance(node, ast.Name):
                assert node.id not in banned


def test_server_time_uses_the_public_rate_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader, _seen = _reader(tmp_path, lambda _request: httpx.Response(200, json={"serverTime": 1}))
    blocked = QuickReadError("held")
    monkeypatch.setattr(reader._transport, "ensure_clock", lambda allow_stale=False: None)
    monkeypatch.setattr(reader._transport, "rate_error", lambda: blocked)
    with pytest.raises(QuickReadError, match="held"):
        reader.server_time_ms()


def test_every_recorded_reader_request_was_get() -> None:
    assert _SEEN
    assert all(item.startswith("GET ") for item in _SEEN)
