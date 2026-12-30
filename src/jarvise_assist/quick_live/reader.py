"""Production ledger reader. GET only. No orders.

``BinanceAdapter`` still refuses ``symbol=None``. This reader is the account-wide
read the ledger protocol describes. ``position_risk_u`` prices a position from
the account-wide position and algo caches of this instance. It does not send
another request. Open orders and opening algos are not annotated with
``risk_u`` here.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_live.client import _position, parse_usdt_wallet
from jarvise_assist.quick_live.errors import READ_FAIL_CLOSED, reason_th
from jarvise_assist.quick_live.order_answer import validated_lookup, validated_rows
from jarvise_assist.quick_live.transport import QuickReadError, QuickTransport
from jarvise_exchange.binance_spot import BinanceAuth

# Binance "order does not exist" codes. The read phase fail-closes both;
# a query maps them, and HTTP 404, to None.
_NOT_FOUND = frozenset({-2011, -2013})
# Binance /fapi/v1/income maximum page. The exchange default is 100 rows of
# every income type, which drops FUNDING_FEE on a busy account.
_INCOME_PAGE_LEN = 1000
_BPS = Decimal("10000")
_TERMINAL_ALGO = frozenset({"CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "FINISHED", "TRIGGERED"})


class _Unparsed:
    """One covering-stop row could not be priced. The symbol then fails closed."""


def _fail() -> QuickReadError:
    return QuickReadError(reason_th(READ_FAIL_CLOSED))


def _decimal(raw: object) -> Decimal | None:
    if type(raw) is bool or raw is None or raw == "":
        return None
    if type(raw) not in {str, int}:
        return None
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return number


def _flag(row: dict[str, Any], key: str) -> bool | None:
    if key not in row or row.get(key) is None:
        return None
    raw = row[key]
    if type(raw) is bool:
        return raw
    if type(raw) is not str:
        return None
    text = raw.strip().lower()
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def _money(raw: object) -> str:
    if raw is None:
        return "0"
    if type(raw) is str:
        return raw
    if type(raw) is int and not isinstance(raw, bool):
        return str(raw)
    raise _fail()


class QuickLedgerReader:
    """``LedgerReader`` over a ``QuickTransport`` and a read-only ``BinanceAuth``."""

    def __init__(
        self,
        transport: QuickTransport,
        auth: BinanceAuth,
        *,
        unit_usdt: str | None = None,
        fee_bps_per_side: str | None = None,
    ) -> None:
        self._transport = transport
        self._auth = auth
        self._unit_usdt = unit_usdt
        self._fee_bps = fee_bps_per_side
        self._positions: list[FuturesPosition] = []
        self._positions_loaded = False
        self._upnl: list[str] = []
        self._upnl_ok = False
        self._algos: list[dict[str, Any]] = []
        self._algos_loaded = False

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        body = self._list("/fapi/v3/positionRisk", _symbol_pairs(symbol))
        positions: list[FuturesPosition] = []
        upnl: list[str] = []
        upnl_ok = True
        for row in body:
            amount = _amount(row)
            if amount == 0:
                continue
            positions.append(_position(row))
            if symbol is None:
                profit = row.get("unRealizedProfit", row.get("unrealizedProfit"))
                parsed = _decimal(profit) if type(profit) is str else None
                if parsed is None:
                    upnl_ok = False
                else:
                    upnl.append(format(parsed, "f"))
        if symbol is None:
            self._positions = positions
            self._upnl = upnl
            self._upnl_ok = upnl_ok
            self._positions_loaded = True
        return positions

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        rows = self._list("/fapi/v1/openOrders", _symbol_pairs(symbol))
        return _strict_book(rows, symbol, algo=False) if strict else rows

    def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        pairs = [("algoType", "CONDITIONAL")]
        pairs.extend(_symbol_pairs(symbol))
        rows = self._list("/fapi/v1/openAlgoOrders", pairs)
        if strict:
            rows = _strict_book(rows, symbol, algo=True)
        if symbol is None:
            self._algos = [dict(row) for row in rows]
            self._algos_loaded = True
        return rows

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        if type(symbol) is not str or symbol.strip() == "":
            raise _fail()
        pairs: list[tuple[str, str]] = [("symbol", symbol.strip().upper())]
        if from_id is not None:
            pairs.append(("fromId", str(from_id)))
        if limit is not None:
            pairs.append(("limit", str(limit)))
        rows = self._list("/fapi/v1/userTrades", pairs)
        return [_trade(row) for row in rows]

    def query_order(
        self, *, symbol: str, orig_client_order_id: str | None = None, order_id: str | None = None
    ) -> dict[str, Any] | None:
        """GET /fapi/v1/order by exactly one of ``origClientOrderId`` or ``orderId``."""
        pairs = [("symbol", _required(symbol))]
        if orig_client_order_id is not None:
            pairs.append(("origClientOrderId", _required(orig_client_order_id)))
        if order_id is not None:
            pairs.append(("orderId", _required(order_id)))
        if len(pairs) != 2:
            raise _fail()
        return self._query("/fapi/v1/order", pairs)

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
    ) -> dict[str, Any] | None:
        pairs = [("symbol", _required(symbol))]
        if client_algo_id is not None:
            pairs.append(("clientAlgoId", _required(client_algo_id)))
        if algo_id is not None:
            pairs.append(("algoId", _required(algo_id)))
        if len(pairs) == 1:
            raise _fail()
        return self._query("/fapi/v1/algoOrder", pairs)

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        pairs = [("incomeType", "FUNDING_FEE"), ("limit", str(_INCOME_PAGE_LEN))]
        pairs.extend(_symbol_pairs(symbol))
        return self._list("/fapi/v1/income", pairs)

    def server_time_ms(self) -> int:
        """Transport clock. Strict: a stale sample is not used."""
        estimate = self._transport.ensure_clock(allow_stale=False)
        if estimate is None:
            blocked = self._transport.rate_error()
            if blocked is not None:
                raise blocked
            raise _fail()
        return self._transport.timestamp_ms(estimate)

    def usdt_wallet(self) -> tuple[Decimal, Decimal]:
        """USDT wallet and available balance. One signed GET."""
        body = self._body("/fapi/v3/balance", [])
        return parse_usdt_wallet(body)

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self.usdt_wallet()

    def mark_price(self, symbol: str) -> Decimal:
        body = self._transport.public_read("/fapi/v1/premiumIndex", [("symbol", _required(symbol))])
        if not isinstance(body, dict):
            raise _fail()
        mark = _decimal(body.get("markPrice"))
        if mark is None or mark <= 0:
            raise _fail()
        return mark

    def last_price(self, symbol: str) -> Decimal:
        body = self._transport.public_read("/fapi/v1/ticker/price", [("symbol", _required(symbol))])
        if not isinstance(body, dict):
            raise _fail()
        last = _decimal(body.get("price"))
        if last is None or last <= 0:
            raise _fail()
        return last

    def book(self, symbol: str) -> tuple[Decimal, Decimal]:
        body = self._transport.public_read("/fapi/v1/ticker/bookTicker", [("symbol", _required(symbol))])
        if not isinstance(body, dict):
            raise _fail()
        bid = _decimal(body.get("bidPrice"))
        ask = _decimal(body.get("askPrice"))
        if bid is None or ask is None or bid <= 0 or ask <= 0:
            raise _fail()
        return bid, ask

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        limits = self._transport.symbol_limits(_required(symbol), allow_stale=False)
        return SymbolFilters(
            step_size=limits.step_size,
            min_qty=limits.min_qty,
            min_notional=limits.min_notional,
            tick_size=limits.tick_size,
        )

    def maint_margin_ratio(self, symbol: str) -> Decimal:
        body = self._body("/fapi/v1/leverageBracket", [("symbol", _required(symbol))])
        rows = body if isinstance(body, list) else [body]
        for row in rows:
            if not isinstance(row, dict):
                continue
            brackets = row.get("brackets")
            if not isinstance(brackets, list) or not brackets:
                continue
            first = brackets[0]
            if not isinstance(first, dict):
                continue
            ratio = _decimal(first.get("maintMarginRatio"))
            if ratio is None or ratio < 0:
                raise _fail()
            return ratio
        raise _fail()

    def cached_unrealized_usdt(self) -> str | None:
        """Sum of unrealised PnL from the last account-wide position read.

        ``None`` when that read has not happened or a row could not be parsed.
        Does not send a request.
        """
        if not self._positions_loaded or not self._upnl_ok:
            return None
        total = sum((Decimal(item) for item in self._upnl), Decimal("0"))
        return format(total, "f")

    def position_risk_u(self, symbol: str) -> str | None:
        """Risk at the covering stop, in U, from the caches. No HTTP.

        ``None`` when the caches are missing, the position is uncovered, the
        unit or fee was not supplied, or a candidate stop does not parse.
        Several covering stops use the one with the largest risk.
        """
        if not self._positions_loaded or not self._algos_loaded:
            return None
        if self._unit_usdt is None or self._fee_bps is None:
            return None
        unit = _decimal(self._unit_usdt)
        fee = _decimal(self._fee_bps)
        if unit is None or fee is None or unit <= 0 or fee < 0:
            return None
        name = symbol.strip().upper()
        held = [row for row in self._positions if row.symbol.upper() == name]
        if len(held) != 1:
            return None
        position = held[0]
        need = _closing_side(position)
        if need is None:
            return None
        qty = abs(position.position_amt)
        best: Decimal | None = None
        for algo in self._algos:
            if str(algo.get("symbol") or "").upper() != name:
                continue
            priced = _stop_risk(algo, need=need, qty=qty, entry=position.entry_price, fee=fee)
            if priced is _Unparsed:
                return None
            if not isinstance(priced, Decimal):
                continue
            if best is None or priced > best:
                best = priced
        if best is None:
            return None
        return format(best / unit, "f")

    def close(self) -> None:
        """Close the HTTP client this reader borrowed. Safe to call twice."""
        self._transport._client.close()

    def _list(self, path: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        body = self._body(path, pairs)
        if not isinstance(body, list):
            raise _fail()
        rows: list[dict[str, Any]] = []
        for row in body:
            if not isinstance(row, dict):
                raise _fail()
            rows.append(row)
        return rows

    def _query(self, path: str, pairs: list[tuple[str, str]]) -> dict[str, Any] | None:
        try:
            body = self._body(path, pairs)
        except QuickReadError as exc:
            # 404 is "not found" only because the ledger defers a missing order.
            # Any other status still raises, and the ledger maps that to reader_io.
            if exc.code in _NOT_FOUND or exc.http_status == 404:
                return None
            raise
        checked = validated_lookup(body, pairs)
        if checked is None:
            raise _fail()
        return checked

    def _body(self, path: str, pairs: list[tuple[str, str]]) -> Any:
        return self._transport.signed_read(self._auth, path, pairs)


def _strict_book(rows: list[dict[str, Any]], symbol: str | None, *, algo: bool) -> list[dict[str, Any]]:
    """Never remove a malformed row from the account's risk and exclusivity checks."""
    checked: list[dict[str, Any]] = []
    for row in rows:
        name = symbol if symbol is not None else row.get("symbol")
        if not isinstance(name, str) or not name.strip() or name != name.strip().upper():
            raise _fail()
        valid = validated_rows((row,), name, algo=algo)
        if not valid:
            raise _fail()
        checked.extend(valid)
    return checked


def _symbol_pairs(symbol: str | None) -> list[tuple[str, str]]:
    if symbol is None:
        return []
    return [("symbol", _required(symbol))]


def _required(value: str) -> str:
    if type(value) is not str or value.strip() == "":
        raise _fail()
    return value.strip()


def _amount(row: dict[str, Any]) -> Decimal:
    number = _decimal(row.get("positionAmt"))
    if number is None:
        raise _fail()
    return number


def _trade(row: dict[str, Any]) -> dict[str, Any]:
    side = str(row.get("side") or "").upper()
    qty = _decimal(row.get("qty"))
    trade_id = row.get("id")
    when = row.get("time")
    if qty is None or qty < 0 or type(trade_id) is not int or type(when) is not int:
        raise _fail()
    if side == "SELL":
        qty = -qty
    elif side != "BUY":
        raise _fail()
    mapped: dict[str, Any] = {
        "id": trade_id,
        "orderId": str(row.get("orderId") or row.get("order_id") or "").strip(),
        "qty": format(qty, "f"),
        "realizedPnl": _money(row.get("realizedPnl")),
        "commission": _money(row.get("commission")),
        "commissionAsset": str(row.get("commissionAsset") or ""),
        "time": when,
    }
    if "price" in row and row.get("price") is not None:
        mapped["price"] = str(row["price"])
    if "asset_price" in row and row.get("asset_price") is not None:
        mapped["asset_price"] = str(row["asset_price"])
    return mapped


def _closing_side(position: FuturesPosition) -> str | None:
    amt = position.position_amt
    label = position.position_side.upper()
    if label == "LONG":
        if amt <= 0:
            return None
        return "SELL"
    if label == "SHORT":
        if amt >= 0:
            return None
        return "BUY"
    if label != "BOTH" or amt == 0:
        return None
    return "SELL" if amt > 0 else "BUY"


def _stop_risk(
    algo: dict[str, Any],
    *,
    need: str,
    qty: Decimal,
    entry: Decimal,
    fee: Decimal,
) -> Decimal | None | type[_Unparsed]:
    status = str(algo.get("algoStatus") or algo.get("status") or "").upper()
    if status in _TERMINAL_ALGO:
        return None
    kind = str(algo.get("type") or algo.get("orderType") or algo.get("origType") or "").upper()
    if kind != "STOP_MARKET":
        return None
    if str(algo.get("side") or "").upper() != need:
        return None
    reduce = _flag(algo, "reduceOnly")
    close = _flag(algo, "closePosition")
    if _junk_flag(algo, "reduceOnly", reduce) or _junk_flag(algo, "closePosition", close):
        return _Unparsed
    if reduce is not True and close is not True:
        return None
    trigger = _decimal(algo.get("triggerPrice"))
    if trigger is None:
        trigger = _decimal(algo.get("stopPrice"))
    if trigger is None or trigger <= 0:
        return _Unparsed
    if close is not True:
        cover = _decimal(algo.get("quantity"))
        if cover is None:
            cover = _decimal(algo.get("origQty"))
        if cover is None:
            cover = _decimal(algo.get("qty"))
        if cover is None or cover < qty:
            if cover is None:
                return _Unparsed
            return None
    risk = qty * abs(entry - trigger) + qty * trigger * fee / _BPS
    if risk < 0:
        return _Unparsed
    return risk


def _junk_flag(row: dict[str, Any], key: str, parsed: bool | None) -> bool:
    if parsed is not None or key not in row or row.get(key) is None:
        return False
    return True
