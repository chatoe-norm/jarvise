"""Quick execution client protocol and the paper adapter.

No Binance transport lives here. Signed writes on the paper adapter refuse.
Reads come from an injected provider and do not open a network connection.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from jarvise_assist.futures import FuturesPosition, SymbolFilters


class SignedWriteRefused(Exception):
    """PaperAdapter refuses every signed write."""

    def __init__(self, method: str) -> None:
        self.method = method
        super().__init__(f"signed write refused: {method}")


class QuickReadProvider(Protocol):
    """Read surface injected into PaperAdapter. No writes."""

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]: ...

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]: ...

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False
    ) -> list[dict[str, Any]]: ...

    def query_order_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]: ...

    def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]: ...

    def mark_price(self, symbol: str) -> Decimal: ...

    def symbol_filters(self, symbol: str) -> SymbolFilters: ...

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]: ...


class QuickExecClient(QuickReadProvider, Protocol):
    """Reads plus the signed writes Quick will need. No BinanceAdapter in PR-1."""

    def set_isolated(self, symbol: str) -> Any: ...

    def set_leverage(self, symbol: str, leverage: int) -> Any: ...

    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        reduce_only: bool = False,
        client_id: str,
    ) -> dict[str, Any]: ...

    def place_algo_stop(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        trigger: Decimal,
        order_type: str,
        client_id: str,
    ) -> dict[str, Any]: ...

    def cancel_order(self, *, symbol: str, order_id: str | int) -> Any: ...

    def cancel_algo(self, *, symbol: str, algo_id: str | int) -> Any: ...

    def cancel_algo_by_client_id(self, *, symbol: str, client_algo_id: str) -> Any: ...


def _refuse(method: str) -> Any:
    raise SignedWriteRefused(method)


class PaperAdapter:
    """Paper venue: serve reads from ``reads``, refuse every signed write."""

    def __init__(self, reads: QuickReadProvider) -> None:
        self._reads = reads

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        return self._reads.position_risk(symbol=symbol)

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        return self._reads.open_orders(symbol=symbol, strict=strict)

    def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        return self._reads.open_algo_orders(symbol=symbol, strict=strict)

    def query_order_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        return self._reads.query_order_by_client_id(symbol=symbol, client_id=client_id)

    def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        return self._reads.query_algo_by_client_id(symbol=symbol, client_id=client_id)

    def mark_price(self, symbol: str) -> Decimal:
        return self._reads.mark_price(symbol)

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        return self._reads.symbol_filters(symbol)

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self._reads.usdt_wallet_and_available()

    def set_isolated(self, symbol: str) -> Any:
        return _refuse("set_isolated")

    def set_leverage(self, symbol: str, leverage: int) -> Any:
        return _refuse("set_leverage")

    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        reduce_only: bool = False,
        client_id: str,
    ) -> dict[str, Any]:
        return _refuse("market_order")

    def place_algo_stop(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        trigger: Decimal,
        order_type: str,
        client_id: str,
    ) -> dict[str, Any]:
        return _refuse("place_algo_stop")

    def cancel_order(self, *, symbol: str, order_id: str | int) -> Any:
        return _refuse("cancel_order")

    def cancel_algo(self, *, symbol: str, algo_id: str | int) -> Any:
        return _refuse("cancel_algo")

    def cancel_algo_by_client_id(self, *, symbol: str, client_algo_id: str) -> Any:
        return _refuse("cancel_algo_by_client_id")


if TYPE_CHECKING:

    def _paper_adapter_is_quick_exec_client(adapter: PaperAdapter) -> QuickExecClient:
        """mypy sees this return. The function is not defined at runtime."""
        return adapter
