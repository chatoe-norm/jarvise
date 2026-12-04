"""PR-1 PaperAdapter refuses signed writes. FakeBinance stays in memory."""

from __future__ import annotations

import socket
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from tests.quick_live.fake_binance import FakeBinance

from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_live.client import PaperAdapter, SignedWriteRefused

READS = (
    "position_risk",
    "open_orders",
    "open_algo_orders",
    "query_order_by_client_id",
    "query_algo_by_client_id",
    "mark_price",
    "symbol_filters",
    "usdt_wallet_and_available",
)
WRITES = (
    "set_isolated",
    "set_leverage",
    "market_order",
    "place_algo_stop",
    "cancel_order",
    "cancel_algo",
    "cancel_algo_by_client_id",
)


def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network I/O")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(httpx.Client, "request", refuse)
    monkeypatch.setattr(httpx.Client, "send", refuse)


def _fake() -> FakeBinance:
    fake = FakeBinance()
    fake.positions = [
        FuturesPosition(
            symbol="BTCUSDT",
            position_side="BOTH",
            position_amt=Decimal("0.01"),
            entry_price=Decimal("100"),
            mark_price=Decimal("101"),
        )
    ]
    fake.orders = [{"symbol": "BTCUSDT", "orderId": 1}]
    fake.algo_orders = [{"symbol": "BTCUSDT", "algoId": 2}]
    fake.order_by_client[("BTCUSDT", "c1")] = {"orderId": 1, "clientOrderId": "c1"}
    fake.algo_by_client[("BTCUSDT", "a1")] = {"algoId": 2, "clientAlgoId": "a1"}
    fake.marks["BTCUSDT"] = Decimal("101.5")
    fake.filters["BTCUSDT"] = SymbolFilters(
        step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("5"),
        tick_size=Decimal("0.1"),
    )
    fake.wallet = (Decimal("1000"), Decimal("400"))
    return fake


def test_paper_adapter_refuses_signed_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_network(monkeypatch)
    fake = _fake()
    adapter = PaperAdapter(fake)
    assert adapter.position_risk(symbol="BTCUSDT")[0].symbol == "BTCUSDT"
    assert adapter.position_risk(symbol="ETHUSDT") == []
    assert adapter.open_orders(symbol="BTCUSDT", strict=True) == [{"symbol": "BTCUSDT", "orderId": 1}]
    assert adapter.open_algo_orders(symbol="BTCUSDT") == [{"symbol": "BTCUSDT", "algoId": 2}]
    assert adapter.query_order_by_client_id(symbol="BTCUSDT", client_id="c1")["orderId"] == 1
    assert adapter.query_algo_by_client_id(symbol="BTCUSDT", client_id="a1")["algoId"] == 2
    assert adapter.mark_price("BTCUSDT") == Decimal("101.5")
    assert adapter.symbol_filters("BTCUSDT").tick_size == Decimal("0.1")
    assert adapter.usdt_wallet_and_available() == (Decimal("1000"), Decimal("400"))
    recorded = [call[0] for call in fake.calls]
    assert recorded == ["position_risk", "position_risk", *READS[1:]]

    writes: tuple[tuple[str, tuple[object, ...], dict[str, object]], ...] = (
        ("set_isolated", ("BTCUSDT",), {}),
        ("set_leverage", ("BTCUSDT", 5), {}),
        (
            "market_order",
            (),
            {
                "symbol": "BTCUSDT",
                "side": "BUY",
                "qty": Decimal("0.01"),
                "client_id": "cid",
            },
        ),
        (
            "place_algo_stop",
            (),
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "qty": Decimal("0.01"),
                "trigger": Decimal("90"),
                "order_type": "STOP_MARKET",
                "client_id": "sid",
            },
        ),
        ("cancel_order", (), {"symbol": "BTCUSDT", "order_id": 1}),
        ("cancel_algo", (), {"symbol": "BTCUSDT", "algo_id": 2}),
        ("cancel_algo_by_client_id", (), {"symbol": "BTCUSDT", "client_algo_id": "sid"}),
    )
    assert tuple(item[0] for item in writes) == WRITES
    for name, args, kwargs in writes:
        with pytest.raises(SignedWriteRefused, match=name) as raised:
            getattr(adapter, name)(*args, **kwargs)
        assert raised.value.method == name
    assert [call[0] for call in fake.calls] == recorded
    for name in WRITES:
        assert name not in {call[0] for call in fake.calls}


def test_fake_binance_records_writes_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_network(monkeypatch)
    fake = FakeBinance()
    body = fake.market_order(symbol="BTCUSDT", side="BUY", qty=Decimal("1"), client_id="c1")
    assert body["status"] == "FILLED"
    assert fake.calls == [
        (
            "market_order",
            {
                "symbol": "BTCUSDT",
                "side": "BUY",
                "qty": Decimal("1"),
                "reduce_only": False,
                "client_id": "c1",
            },
        )
    ]
    assert fake.query_order_by_client_id(symbol="BTCUSDT", client_id="c1")["clientOrderId"] == "c1"


def test_protocol_surface_and_no_binance_adapter() -> None:
    for name in READS + WRITES:
        assert callable(getattr(PaperAdapter, name))
        assert callable(getattr(FakeBinance, name))
    root = Path(__file__).resolve().parents[2]
    package = root / "src" / "jarvise_assist" / "quick_live"
    for path in package.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "class BinanceAdapter" not in text
        assert "httpx" not in text
        assert "socket" not in text
    fake_text = (root / "tests" / "quick_live" / "fake_binance.py").read_text(encoding="utf-8")
    assert "httpx" not in fake_text
    assert "socket" not in fake_text
    assert "urllib" not in fake_text
