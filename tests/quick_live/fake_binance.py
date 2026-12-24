"""In-memory QuickExecClient. Records calls. Does not touch the network."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from jarvise_assist.futures import FuturesPosition, SymbolFilters


class FakeBinance:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.positions: list[FuturesPosition] = []
        self.orders: list[dict[str, Any]] = []
        self.algo_orders: list[dict[str, Any]] = []
        self.order_by_id: dict[tuple[str, str], dict[str, Any]] = {}
        self.order_by_client: dict[tuple[str, str], dict[str, Any]] = {}
        self.algo_by_client: dict[tuple[str, str], dict[str, Any]] = {}
        self.algo_by_id: dict[tuple[str, str], dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.incomes: list[dict[str, Any]] = []
        self.server_ms = 0
        self.marks: dict[str, Decimal] = {}
        self.filters: dict[str, SymbolFilters] = {}
        self.wallet: tuple[Decimal, Decimal] = (Decimal("0"), Decimal("0"))

    def _rec(self, name: str, **kwargs: Any) -> None:
        self.calls.append((name, kwargs))

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        self._rec("position_risk", symbol=symbol)
        if symbol is None:
            return list(self.positions)
        wanted = symbol.upper()
        return [row for row in self.positions if row.symbol.upper() == wanted]

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        self._rec("open_orders", symbol=symbol, strict=strict)
        return _filter_symbol(self.orders, symbol)

    def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        self._rec("open_algo_orders", symbol=symbol, strict=strict)
        return _filter_symbol(self.algo_orders, symbol)

    def query_order_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        self._rec("query_order_by_client_id", symbol=symbol, client_id=client_id)
        return dict(self.order_by_client[(symbol.upper(), client_id)])

    def query_order(
        self, *, symbol: str, orig_client_order_id: str | None = None, order_id: str | int | None = None
    ) -> dict[str, Any] | None:
        """Lookup by the planned client id, or by orderId (``order_by_id``). No network."""
        self._rec("query_order", symbol=symbol, orig_client_order_id=orig_client_order_id, order_id=order_id)
        if order_id is not None:
            by_id = self.order_by_id.get((symbol.upper(), str(order_id)))
            return None if by_id is None else dict(by_id)
        found = self.order_by_client.get((symbol.upper(), str(orig_client_order_id)))
        if found is None:
            return None
        return dict(found)

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Algo lookup by clientAlgoId or algoId. No network."""
        self._rec(
            "query_algo_order",
            symbol=symbol,
            client_algo_id=client_algo_id,
            algo_id=algo_id,
        )
        found: dict[str, Any] | None = None
        if client_algo_id is not None:
            found = self.algo_by_client.get((symbol.upper(), client_algo_id))
        if found is None and algo_id is not None:
            found = self.algo_by_id.get((symbol.upper(), algo_id))
        if found is None and algo_id is not None:
            for row in self.algo_orders:
                if (
                    str(row.get("algoId") or "") == algo_id
                    and str(row.get("symbol") or "").upper() == symbol.upper()
                ):
                    found = row
                    break
        if found is None:
            return None
        body = dict(found)
        body.setdefault("algoId", body.get("algoId", ""))
        body.setdefault("clientAlgoId", client_algo_id or body.get("clientAlgoId", ""))
        body.setdefault("reduceOnly", body.get("reduceOnly"))
        body.setdefault("closePosition", body.get("closePosition"))
        body.setdefault("algoStatus", body.get("algoStatus", body.get("status")))
        body.setdefault("actualOrderId", body.get("actualOrderId"))
        return body

    def user_trades(
        self,
        *,
        symbol: str,
        from_id: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Trades at or after ``from_id``. One call is one page. No network."""
        self._rec("user_trades", symbol=symbol, from_id=from_id, limit=limit)
        wanted = symbol.upper()
        rows = [dict(row) for row in self.trades if str(row.get("symbol") or "").upper() == wanted]
        if from_id is not None:
            rows = [row for row in rows if int(row["id"]) >= from_id]
        rows.sort(key=lambda row: int(row["id"]))
        if limit is not None:
            return rows[:limit]
        return rows

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        self._rec("income", symbol=symbol)
        return _filter_symbol(self.incomes, symbol)

    def server_time_ms(self) -> int:
        self._rec("server_time_ms")
        return self.server_ms

    def position_risk_u(self, symbol: str) -> str | None:
        self._rec("position_risk_u", symbol=symbol)
        return None

    def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        self._rec("query_algo_by_client_id", symbol=symbol, client_id=client_id)
        return dict(self.algo_by_client[(symbol.upper(), client_id)])

    def mark_price(self, symbol: str) -> Decimal:
        self._rec("mark_price", symbol=symbol)
        return self.marks.get(symbol.upper(), Decimal("0"))

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        self._rec("symbol_filters", symbol=symbol)
        cached = self.filters.get(symbol.upper())
        if cached is not None:
            return cached
        return SymbolFilters(
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5"),
            tick_size=Decimal("0.01"),
        )

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        self._rec("usdt_wallet_and_available")
        return self.wallet

    def set_isolated(self, symbol: str) -> Any:
        self._rec("set_isolated", symbol=symbol)
        return {"symbol": symbol.upper(), "marginType": "ISOLATED"}

    def set_leverage(self, symbol: str, leverage: int) -> Any:
        self._rec("set_leverage", symbol=symbol, leverage=leverage)
        return {"symbol": symbol.upper(), "leverage": int(leverage)}

    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        reduce_only: bool = False,
        client_id: str,
    ) -> dict[str, Any]:
        self._rec(
            "market_order",
            symbol=symbol,
            side=side,
            qty=qty,
            reduce_only=reduce_only,
            client_id=client_id,
        )
        body = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "clientOrderId": client_id,
            "status": "FILLED",
        }
        self.order_by_client[(symbol.upper(), client_id)] = body
        return dict(body)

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
        self._rec(
            "place_algo_stop",
            symbol=symbol,
            side=side,
            qty=qty,
            trigger=trigger,
            order_type=order_type,
            client_id=client_id,
        )
        body = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "clientAlgoId": client_id,
            "type": order_type,
        }
        self.algo_by_client[(symbol.upper(), client_id)] = body
        return dict(body)

    def cancel_order(self, *, symbol: str, order_id: str | int) -> Any:
        self._rec("cancel_order", symbol=symbol, order_id=order_id)
        return {"symbol": symbol.upper(), "orderId": order_id, "status": "CANCELED"}

    def cancel_algo(self, *, symbol: str, algo_id: str | int) -> Any:
        self._rec("cancel_algo", symbol=symbol, algo_id=algo_id)
        return {"symbol": symbol.upper(), "algoId": algo_id, "status": "CANCELED"}

    def cancel_algo_by_client_id(self, *, symbol: str, client_algo_id: str) -> Any:
        self._rec("cancel_algo_by_client_id", symbol=symbol, client_algo_id=client_algo_id)
        return {"symbol": symbol.upper(), "clientAlgoId": client_algo_id, "status": "CANCELED"}


def _filter_symbol(rows: list[dict[str, Any]], symbol: str | None) -> list[dict[str, Any]]:
    if symbol is None:
        return [dict(row) for row in rows]
    wanted = symbol.upper()
    return [dict(row) for row in rows if str(row.get("symbol") or "").upper() == wanted]
