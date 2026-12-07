"""Main signing golden pin. No runtime assert in Main. No real socket."""

from __future__ import annotations

import time
from urllib.parse import urlencode

import pytest
from tests.quick_live.http_guard import install_socket_guard

from jarvise_assist.execute import BinanceTradeClient
from jarvise_exchange.binance_spot import BinanceAuth

# HMAC-SHA256 of the fixed query with the fixed secret ``test-secret``.
_FIXED_SIGNATURE = "af67731cbd8501817b01f7285f17e790d0205fe7b326ce8927c65f6995532a4d"

pytestmark = pytest.mark.usefixtures("_no_socket")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def test_main_sign_params_uses_local_time_and_no_recv_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: 1700000000.5)
    auth = BinanceAuth(api_key="k", hmac_secret="test-secret")
    client = BinanceTradeClient(auth)
    original = {"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "0.001"}
    snapshot = dict(original)
    signed = client._sign_params(original)
    assert original == snapshot
    assert list(signed) == ["symbol", "side", "type", "quantity", "timestamp", "signature"]
    assert signed["timestamp"] == 1700000000500
    assert "recvWindow" not in signed
    query = urlencode([(key, signed[key]) for key in list(signed) if key != "signature"])
    assert query == "symbol=BTCUSDT&side=BUY&type=MARKET&quantity=0.001&timestamp=1700000000500"
    assert signed["signature"] == _FIXED_SIGNATURE
