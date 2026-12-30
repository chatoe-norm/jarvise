"""Binance USDⓈ-M futures read-only client. Signed GETs only. Never places orders."""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

import httpx

from jarvise_exchange.binance_spot import (
    BinanceAuth,
    resolve_binance_auth,
    signature_for_query,
)
from jarvise_exchange.permissions import audit_key_permissions, fetch_api_restrictions
from jarvise_ingest.http import ProviderError, get_json

FAPI_BASE = "https://fapi.binance.com"
BALANCE_PATH = "/fapi/v3/balance"
POSITION_RISK_PATH = "/fapi/v3/positionRisk"
PREMIUM_INDEX_PATH = "/fapi/v1/premiumIndex"
EXCHANGE_INFO_PATH = "/fapi/v1/exchangeInfo"
OPEN_ORDERS_PATH = "/fapi/v1/openOrders"
BOOK_TICKER_PATH = "/fapi/v1/ticker/bookTicker"
OPEN_ALGO_ORDERS_PATH = "/fapi/v1/openAlgoOrders"
INCOME_PATH = "/fapi/v1/income"
SYMBOL_CONFIG_PATH = "/fapi/v1/symbolConfig"
LEVERAGE_BRACKET_PATH = "/fapi/v1/leverageBracket"
USER_TRADES_PATH = "/fapi/v1/userTrades"
ALL_ORDERS_PATH = "/fapi/v1/allOrders"
# Binance startTime/endTime window for userTrades and allOrders (ms).
FAPI_HISTORY_WINDOW_MS = 7 * 24 * 3_600_000

TP_ORDER_TYPES = frozenset({"TAKE_PROFIT", "TAKE_PROFIT_MARKET"})

# Binance codes that mean the key cannot use this endpoint.
PERMISSION_ERROR_CODES = frozenset({-2014, -2015, -1022})

STOP_ORDER_TYPES = frozenset(
    {
        "STOP",
        "STOP_MARKET",
        "STOP_LOSS",
        "STOP_LOSS_LIMIT",
        "TRAILING_STOP_MARKET",
    }
)


class FuturesPermissionError(RuntimeError):
    """Key lacks futures read access or has trading/withdraw scope."""


class FuturesKeyUnsafeError(RuntimeError):
    """API key has trading or withdrawal permission; refuse all futures use."""


@dataclass(frozen=True)
class FuturesPosition:
    symbol: str
    position_side: str
    position_amt: Decimal
    entry_price: Decimal
    mark_price: Decimal
    update_time_ms: int | None = None
    liquidation_price: Decimal | None = None
    isolated_wallet: Decimal | None = None
    position_initial_margin: Decimal | None = None
    margin_asset: str | None = None
    unrealized_pnl: Decimal | None = None

    @property
    def side(self) -> str:
        """Trade side: long or short (hedge positionSide or one-way amt sign)."""
        ps = self.position_side.upper()
        if ps == "LONG":
            return "long"
        if ps == "SHORT":
            return "short"
        return "long" if self.position_amt > 0 else "short"

    @property
    def qty(self) -> Decimal:
        return abs(self.position_amt)


def _optional_decimal(raw: Any) -> Decimal | None:
    """Parse an optional Decimal from a Binance row field; never raises."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    return value


@dataclass(frozen=True)
class SymbolAccountConfig:
    symbol: str
    leverage: int
    margin_type: str


@dataclass(frozen=True)
class ProtectiveOrderInfo:
    price: Decimal
    working_type: str | None


@dataclass(frozen=True)
class TakeProfitOrderInfo:
    price: Decimal
    working_type: str | None


@dataclass(frozen=True)
class SymbolFilters:
    step_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    tick_size: Decimal = Decimal("0.01")


def audit_key_for_assist(perms: dict[str, Any]) -> dict[str, Any]:
    """Refuse withdraw, transfer, spot trading, and futures trading flags."""
    base = audit_key_permissions(perms)
    withdraw = bool(base.get("enableWithdrawals"))
    internal = bool(base.get("enableInternalTransfer"))
    universal = bool(base.get("permitsUniversalTransfer"))
    spot = bool(base.get("enableSpotAndMarginTrading"))
    futures_trade = bool(base.get("enableFutures"))
    reading = bool(base.get("enableReading", True))
    reasons: list[str] = []
    if not reading:
        reasons.append("enableReading=false")
    if withdraw:
        reasons.append("enableWithdrawals=true")
    if internal:
        reasons.append("enableInternalTransfer=true")
    if universal:
        reasons.append("permitsUniversalTransfer=true")
    if spot:
        reasons.append("spot trading enabled")
    if futures_trade:
        reasons.append("enableFutures=true")
    return {
        "ok_for_assist": reading and not reasons,
        "block_reasons": reasons,
        "enableReading": reading,
        "enableWithdrawals": withdraw,
        "enableFutures": futures_trade,
        "enableSpotAndMarginTrading": spot,
    }


def _is_permission_failure(exc: BaseException) -> bool:
    if isinstance(exc, FuturesPermissionError):
        return True
    if isinstance(exc, ProviderError):
        if exc.status in {401, 403}:
            return True
        msg = str(exc)
        for code in PERMISSION_ERROR_CODES:
            if str(code) in msg:
                return True
    return False


def order_type(order: dict[str, Any]) -> str:
    return str(order.get("type") or order.get("orderType") or "").upper()


def order_stop_price(order: dict[str, Any]) -> Decimal | None:
    """Stop / trigger price from a regular or algo order row.

    ``TRAILING_STOP_MARKET`` never uses ``activatePrice`` as the stop level.
    """
    keys: tuple[str, ...] = ("stopPrice", "triggerPrice")
    if order_type(order) != "TRAILING_STOP_MARKET":
        keys = (*keys, "activatePrice")
    for key in keys:
        raw = order.get(key)
        if raw is None or str(raw) in {"", "0", "0.0", "0.00000000"}:
            continue
        try:
            px = Decimal(str(raw))
        except Exception:  # noqa: BLE001
            continue
        if px > 0:
            return px
    return None


def _close_position_true(order: dict[str, Any]) -> bool:
    raw = order.get("closePosition")
    if raw is True:
        return True
    return str(raw or "").lower() in {"true", "1"}


def order_stop_qty(order: dict[str, Any]) -> Decimal | None:
    """Stop size. ``None`` when the quantity field is absent (treat as full cover)."""
    has_field = False
    for key in ("origQty", "quantity"):
        if key not in order:
            continue
        has_field = True
        raw = order.get(key)
        if raw is None or str(raw) in {"", "0", "0.0", "0.00000000"}:
            continue
        try:
            qty = Decimal(str(raw))
        except Exception:  # noqa: BLE001
            continue
        if qty > 0:
            return qty
    if not has_field:
        return None
    return Decimal("0")


def is_protective_stop(
    order: dict[str, Any],
    *,
    position_side: str,
    trade_side: str,
) -> bool:
    """True when the order is a reduce-only / close stop on the closing side.

    One-way (missing positionSide or BOTH): requires reduceOnly or closePosition.
    Hedge (LONG/SHORT): matching positionSide + closing side is enough without reduceOnly.
    Trailing stops count even when there is no comparable stop price.
    """
    otype = order_type(order)
    if otype not in STOP_ORDER_TYPES:
        return False
    close_side = "SELL" if trade_side == "long" else "BUY"
    if str(order.get("side") or "").upper() != close_side:
        return False
    if order_stop_price(order) is None and otype != "TRAILING_STOP_MARKET":
        return False
    ops = str(order.get("positionSide") or "BOTH").upper()
    pos_side = position_side.upper()
    reduce_only = bool(order.get("reduceOnly")) or _close_position_true(order)
    if ops in {"LONG", "SHORT"}:
        return ops == pos_side
    # One-way: BOTH or missing.
    if ops not in {"BOTH", pos_side}:
        return False
    return reduce_only


def order_working_type(order: dict[str, Any]) -> str | None:
    raw = order.get("workingType")
    if raw is None or str(raw).strip() == "":
        return None
    return str(raw).upper()


def trigger_label(working_type: str | None) -> str | None:
    if working_type is None:
        return None
    wt = working_type.upper()
    if wt == "MARK_PRICE":
        return "Mark"
    if wt == "CONTRACT_PRICE":
        return "Last"
    return wt


def find_protective_stop_info(
    orders: list[dict[str, Any]],
    *,
    symbol: str,
    position_side: str,
    trade_side: str,
) -> ProtectiveOrderInfo | None:
    """Tightest protective stop with its workingType, or None."""
    best: ProtectiveOrderInfo | None = None
    for order in orders:
        if str(order.get("symbol") or "").upper() != symbol.upper():
            continue
        if not is_protective_stop(order, position_side=position_side, trade_side=trade_side):
            continue
        px = order_stop_price(order)
        if px is None:
            continue
        info = ProtectiveOrderInfo(price=px, working_type=order_working_type(order))
        if best is None:
            best = info
            continue
        if trade_side == "long" and info.price > best.price:
            best = info
        elif trade_side == "short" and info.price < best.price:
            best = info
    return best


def find_protective_stop(
    orders: list[dict[str, Any]],
    *,
    symbol: str,
    position_side: str,
    trade_side: str,
) -> Decimal | None:
    """Best (tightest for the side) protective stop price, or None.

    Trailing stops without a usable stop price are skipped here; they still
    count toward :func:`protective_stop_coverage`.
    """
    info = find_protective_stop_info(
        orders,
        symbol=symbol,
        position_side=position_side,
        trade_side=trade_side,
    )
    return info.price if info is not None else None


def is_take_profit_order(
    order: dict[str, Any],
    *,
    position_side: str,
    trade_side: str,
) -> bool:
    """True when the order is a reduce-only take-profit on the closing side."""
    otype = order_type(order)
    if otype not in TP_ORDER_TYPES:
        return False
    close_side = "SELL" if trade_side == "long" else "BUY"
    if str(order.get("side") or "").upper() != close_side:
        return False
    if order_stop_price(order) is None:
        return False
    ops = str(order.get("positionSide") or "BOTH").upper()
    pos_side = position_side.upper()
    reduce_only = bool(order.get("reduceOnly")) or _close_position_true(order)
    if ops in {"LONG", "SHORT"}:
        return ops == pos_side
    if ops not in {"BOTH", pos_side}:
        return False
    return reduce_only


def find_take_profit_info(
    orders: list[dict[str, Any]],
    *,
    symbol: str,
    position_side: str,
    trade_side: str,
) -> TakeProfitOrderInfo | None:
    """Best (nearest) reduce-only take-profit with workingType, or None."""
    best: TakeProfitOrderInfo | None = None
    for order in orders:
        if str(order.get("symbol") or "").upper() != symbol.upper():
            continue
        if not is_take_profit_order(order, position_side=position_side, trade_side=trade_side):
            continue
        px = order_stop_price(order)
        if px is None:
            continue
        info = TakeProfitOrderInfo(price=px, working_type=order_working_type(order))
        if best is None:
            best = info
            continue
        # Nearest TP to the position: long prefers lowest TP; short prefers highest.
        if trade_side == "long" and info.price < best.price:
            best = info
        elif trade_side == "short" and info.price > best.price:
            best = info
    return best


def protective_stop_coverage(
    orders: list[dict[str, Any]],
    *,
    symbol: str,
    position_side: str,
    trade_side: str,
    position_qty: Decimal,
    step_size: Decimal,
) -> str:
    """``none`` / ``partial`` / ``full`` for reduce-only stops on this position.

    ``closePosition`` or a missing quantity field means full coverage (today's
    behaviour). Otherwise the sum of stop sizes must reach position qty within
    one lot step.
    """
    covered = Decimal("0")
    saw_protective = False
    for order in orders:
        if str(order.get("symbol") or "").upper() != symbol.upper():
            continue
        if not is_protective_stop(order, position_side=position_side, trade_side=trade_side):
            continue
        saw_protective = True
        if _close_position_true(order):
            return "full"
        qty = order_stop_qty(order)
        if qty is None:
            return "full"
        covered += qty
    if not saw_protective:
        return "none"
    if position_qty <= 0:
        return "full"
    step = step_size if step_size > 0 else Decimal("0")
    if covered + step >= position_qty:
        return "full"
    if covered > 0:
        return "partial"
    return "none"


def protective_stop_covered_qty(
    orders: list[dict[str, Any]],
    *,
    symbol: str,
    position_side: str,
    trade_side: str,
) -> Decimal:
    """Sum of known stop quantities for display; zero when none or unknown."""
    total = Decimal("0")
    for order in orders:
        if str(order.get("symbol") or "").upper() != symbol.upper():
            continue
        if not is_protective_stop(order, position_side=position_side, trade_side=trade_side):
            continue
        qty = order_stop_qty(order)
        if qty is not None:
            total += qty
    return total


def _exchange_symbol_row(payload: dict[str, Any], symbol: str) -> dict[str, Any] | None:
    sym = symbol.upper()
    for row in payload.get("symbols") or []:
        if isinstance(row, dict) and str(row.get("symbol") or "").upper() == sym:
            return row
    return None


def public_exchange_symbol(symbol: str, *, client: httpx.Client | None = None) -> dict[str, Any] | None:
    """Public USD-M exchangeInfo row. No API key and no order."""
    payload = get_json(
        f"{FAPI_BASE}{EXCHANGE_INFO_PATH}",
        client=client,
        provider="binance_fapi_exchange_info",
    )
    if not isinstance(payload, dict):
        return None
    return _exchange_symbol_row(payload, symbol)


class BinanceFuturesClient:
    """Read-only USDⓈ-M client. No POST/PUT/DELETE order methods."""

    def __init__(
        self,
        auth: BinanceAuth,
        *,
        client: httpx.Client | None = None,
        base_url: str = FAPI_BASE,
    ) -> None:
        self._auth = auth
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._exchange_info: dict[str, Any] | None = None
        self._filters: dict[str, SymbolFilters] = {}

    def _signed_url(self, path: str, params: dict[str, Any] | None = None) -> str:
        merged = dict(params or {})
        merged["timestamp"] = int(time.time() * 1000)
        query = urlencode(merged)
        signature = signature_for_query(self._auth, query)
        return f"{self._base_url}{path}?{query}&signature={signature}"

    def _headers(self) -> dict[str, str]:
        return {"X-MBX-APIKEY": self._auth.api_key}

    def _signed_get(self, path: str, params: dict[str, Any] | None = None, *, provider: str) -> Any:
        try:
            return get_json(
                lambda: self._signed_url(path, params),
                headers=self._headers(),
                client=self._client,
                provider=provider,
            )
        except ProviderError as exc:
            if _is_permission_failure(exc):
                raise FuturesPermissionError(str(exc)) from exc
            raise

    def assert_key_safe(self) -> dict[str, Any]:
        """Probe apiRestrictions; raise FuturesKeyUnsafeError when trade/withdraw is on."""
        raw = fetch_api_restrictions(self._auth, client=self._client)
        audit = audit_key_for_assist(raw)
        if not audit["ok_for_assist"]:
            raise FuturesKeyUnsafeError("; ".join(audit["block_reasons"]) or "key unsafe")
        return audit

    def balance_rows(self) -> list[dict[str, Any]]:
        """Signed GET balance rows. Raises when the payload is not a list."""
        payload = self._signed_get(BALANCE_PATH, provider="binance_fapi_balance")
        if not isinstance(payload, list):
            raise ValueError("unexpected balance response type")
        return list(payload)

    def position_rows(self) -> list[dict[str, Any]]:
        """Signed GET positionRisk rows. Raises when the payload is not a list."""
        payload = self._signed_get(POSITION_RISK_PATH, provider="binance_fapi_position")
        if not isinstance(payload, list):
            raise ValueError("unexpected positionRisk response type")
        return list(payload)

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        """USDT wallet ``balance`` and ``availableBalance`` from one GET."""
        payload = self.balance_rows()
        for row in payload:
            if str(row.get("asset") or "") == "USDT":
                balance = Decimal(str(row.get("balance") or "0"))
                raw_avail = row.get("availableBalance")
                if raw_avail is None or str(raw_avail) == "":
                    available = balance
                else:
                    available = Decimal(str(raw_avail))
                return balance, available
        return Decimal("0"), Decimal("0")

    def usdt_wallet_balance(self) -> Decimal:
        return self.usdt_wallet_and_available()[0]

    def usdt_available_balance(self) -> Decimal:
        return self.usdt_wallet_and_available()[1]

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        params = {"symbol": symbol} if symbol else None
        payload = self._signed_get(POSITION_RISK_PATH, params, provider="binance_fapi_position")
        if not isinstance(payload, list):
            raise ValueError("unexpected positionRisk response type")
        out: list[FuturesPosition] = []
        for row in payload:
            amt = Decimal(str(row.get("positionAmt") or "0"))
            if amt == 0:
                continue
            update_raw = row.get("updateTime")
            update_ms = int(update_raw) if update_raw not in (None, "") else None
            liq_raw = row.get("liquidationPrice")
            liq: Decimal | None = None
            if liq_raw not in (None, "", "0", "0.0", "0.00000000"):
                try:
                    liq_val = Decimal(str(liq_raw))
                except Exception:  # noqa: BLE001
                    liq_val = Decimal("0")
                if liq_val > 0:
                    liq = liq_val
            out.append(
                FuturesPosition(
                    symbol=str(row.get("symbol") or "").upper(),
                    position_side=str(row.get("positionSide") or "BOTH").upper(),
                    position_amt=amt,
                    entry_price=Decimal(str(row.get("entryPrice") or "0")),
                    mark_price=Decimal(str(row.get("markPrice") or "0")),
                    update_time_ms=update_ms,
                    liquidation_price=liq,
                    isolated_wallet=_optional_decimal(row.get("isolatedWallet")),
                    position_initial_margin=_optional_decimal(row.get("positionInitialMargin")),
                    margin_asset=(str(row.get("marginAsset") or "").strip().upper() or None),
                    unrealized_pnl=_optional_decimal(
                        row.get("unRealizedProfit", row.get("unrealizedProfit"))
                    ),
                )
            )
        return out

    def open_symbols(self) -> set[str]:
        return {p.symbol for p in self.position_risk()}

    def mark_price(self, symbol: str) -> Decimal:
        url = f"{self._base_url}{PREMIUM_INDEX_PATH}?symbol={symbol.upper()}"
        payload = get_json(url, client=self._client, provider="binance_fapi_mark")
        if not isinstance(payload, dict):
            raise ValueError("unexpected premiumIndex response type")
        return Decimal(str(payload.get("markPrice") or "0"))

    def _load_exchange_info(self) -> dict[str, Any]:
        if self._exchange_info is not None:
            return self._exchange_info
        url = f"{self._base_url}{EXCHANGE_INFO_PATH}"
        payload = get_json(url, client=self._client, provider="binance_fapi_exchange_info")
        if not isinstance(payload, dict):
            raise ValueError("unexpected exchangeInfo response type")
        self._exchange_info = payload
        return payload

    def exchange_symbol(self, symbol: str) -> dict[str, Any] | None:
        """Public exchangeInfo row, or None when Binance has no such symbol."""
        return _exchange_symbol_row(self._load_exchange_info(), symbol)

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        sym = symbol.upper()
        cached = self._filters.get(sym)
        if cached is not None:
            return cached
        row = self.exchange_symbol(sym)
        if row is None:
            raise ValueError(f"exchangeInfo missing for {symbol}")
        step = Decimal("1")
        min_qty = Decimal("0")
        min_notional = Decimal("0")
        tick_size = Decimal("0.01")
        for filt in row.get("filters") or []:
            ftype = str(filt.get("filterType") or "")
            if ftype == "LOT_SIZE":
                step = Decimal(str(filt.get("stepSize") or "1"))
                min_qty = Decimal(str(filt.get("minQty") or "0"))
            elif ftype in {"MIN_NOTIONAL", "NOTIONAL"}:
                raw = filt.get("notional")
                if raw is None:
                    raw = filt.get("minNotional")
                min_notional = Decimal(str(raw or "0"))
            elif ftype == "PRICE_FILTER":
                tick_size = Decimal(str(filt.get("tickSize") or "0.01"))
        filters = SymbolFilters(
            step_size=step,
            min_qty=min_qty,
            min_notional=min_notional,
            tick_size=tick_size,
        )
        self._filters[sym] = filters
        return filters

    def step_size(self, symbol: str) -> Decimal:
        return self.symbol_filters(symbol).step_size

    def open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol} if symbol else None
        payload = self._signed_get(OPEN_ORDERS_PATH, params, provider="binance_fapi_open_orders")
        return list(payload) if isinstance(payload, list) else []

    def open_algo_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"algoType": "CONDITIONAL"}
        if symbol:
            params["symbol"] = symbol
        payload = self._signed_get(OPEN_ALGO_ORDERS_PATH, params, provider="binance_fapi_open_algo")
        return list(payload) if isinstance(payload, list) else []

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return [*self.open_orders(symbol=symbol), *self.open_algo_orders(symbol=symbol)]

    def book_ticker(self, symbol: str) -> dict[str, Any]:
        """Public GET /fapi/v1/ticker/bookTicker. Read-only."""
        url = f"{self._base_url}{BOOK_TICKER_PATH}?symbol={symbol.upper()}"
        payload = get_json(url, client=self._client, provider="binance_fapi_book")
        if not isinstance(payload, dict):
            raise ValueError("unexpected bookTicker response type")
        return payload

    def income_history(
        self,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        income_type: str | None = None,
        limit: int = 1000,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        """Signed GET /fapi/v1/income. Read-only; never places orders."""
        params: dict[str, Any] = {"limit": int(limit)}
        if start_ms is not None:
            params["startTime"] = int(start_ms)
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        if income_type:
            params["incomeType"] = income_type
        if symbol:
            params["symbol"] = symbol.upper()
        payload = self._signed_get(INCOME_PATH, params, provider="binance_fapi_income")
        return list(payload) if isinstance(payload, list) else []

    def income_rows(
        self,
        *,
        start_ms: int,
        end_ms: int,
        income_type: str,
        limit: int = 1000,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        """Signed GET /fapi/v1/income. Raises when the payload is not a list."""
        params: dict[str, Any] = {
            "limit": int(limit),
            "startTime": int(start_ms),
            "endTime": int(end_ms),
            "incomeType": income_type,
        }
        if symbol:
            params["symbol"] = symbol.upper()
        payload = self._signed_get(INCOME_PATH, params, provider="binance_fapi_income")
        if not isinstance(payload, list):
            raise ValueError("unexpected income response type")
        return list(payload)

    def asset_usdt_close_1m(self, asset: str, fill_time_ms: int) -> float | None:
        """Public 1m ``{asset}USDT`` close covering ``fill_time_ms``. No API key.

        Soft-fails to None on any error so callers leave the fee incomplete
        rather than inventing a rate.
        """
        sym = str(asset or "").upper()
        if not sym or sym == "USDT":
            return None
        pair = f"{sym}USDT"
        minute = (int(fill_time_ms) // 60_000) * 60_000
        try:
            payload = get_json(
                f"{FAPI_BASE}/fapi/v1/klines",
                params={
                    "symbol": pair,
                    "interval": "1m",
                    "startTime": minute,
                    "endTime": minute + 60_000 - 1,
                    "limit": 1,
                },
                provider="binance_fapi_kline_fee",
            )
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(payload, list) or not payload:
            return None
        row = payload[0]
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            return None
        try:
            close = float(row[4])
        except (TypeError, ValueError):
            return None
        return close if close > 0 else None

    def user_trades(
        self,
        symbol: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        from_id: int | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Signed GET /fapi/v1/userTrades.

        Binance rejects ``fromId`` together with ``startTime``/``endTime``.
        Pass either a time window (inclusive ``end_ms``) or a ``from_id`` cursor.
        """
        if from_id is not None and (start_ms is not None or end_ms is not None):
            raise ValueError("fromId cannot be sent with startTime or endTime")
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "limit": int(limit),
        }
        if from_id is not None:
            params["fromId"] = int(from_id)
        else:
            if start_ms is None or end_ms is None:
                raise ValueError("startTime and endTime are required without fromId")
            params["startTime"] = int(start_ms)
            params["endTime"] = int(end_ms)
        payload = self._signed_get(USER_TRADES_PATH, params, provider="binance_fapi_user_trades")
        return list(payload) if isinstance(payload, list) else []

    def all_orders(
        self,
        symbol: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        order_id: int | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Signed GET /fapi/v1/allOrders.

        Later pages send ``orderId`` alone (same cursor pattern as userTrades).
        Mixing ``orderId`` with a time window is unspecified, so refuse it here.
        """
        if order_id is not None and (start_ms is not None or end_ms is not None):
            raise ValueError("orderId cannot be sent with startTime or endTime")
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "limit": int(limit),
        }
        if order_id is not None:
            params["orderId"] = int(order_id)
        else:
            if start_ms is None or end_ms is None:
                raise ValueError("startTime and endTime are required without orderId")
            params["startTime"] = int(start_ms)
            params["endTime"] = int(end_ms)
        payload = self._signed_get(ALL_ORDERS_PATH, params, provider="binance_fapi_all_orders")
        return list(payload) if isinstance(payload, list) else []

    def symbol_config(self) -> dict[str, SymbolAccountConfig]:
        """Signed GET /fapi/v1/symbolConfig. Read-only; never changes leverage."""
        payload = self._signed_get(SYMBOL_CONFIG_PATH, provider="binance_fapi_symbol_config")
        rows = list(payload) if isinstance(payload, list) else []
        out: dict[str, SymbolAccountConfig] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").upper()
            if not sym:
                continue
            try:
                lev = int(row.get("leverage") or 0)
            except (TypeError, ValueError):
                lev = 0
            margin = str(row.get("marginType") or "").upper()
            out[sym] = SymbolAccountConfig(symbol=sym, leverage=lev, margin_type=margin)
        return out

    def leverage_bracket(self, symbol: str) -> Any:
        """Signed GET /fapi/v1/leverageBracket?symbol=... Read-only."""
        return self._signed_get(
            LEVERAGE_BRACKET_PATH,
            {"symbol": symbol.upper()},
            provider="binance_fapi_leverage_bracket",
        )


def build_futures_client(*, client: httpx.Client | None = None) -> BinanceFuturesClient | None:
    auth = resolve_binance_auth()
    if auth is None:
        return None
    return BinanceFuturesClient(auth, client=client)


DEMO_FAPI_BASE = "https://demo-fapi.binance.com"


class SplitQuickCardClient:
    """Quick card reads for the testnet window.

    Public market data comes from mainnet with no API key. Signed GETs go to
    the demo host with the demo read key. The demo key is never sent to mainnet.
    """

    def __init__(
        self,
        signed: BinanceFuturesClient,
        *,
        public_client: httpx.Client | None = None,
    ) -> None:
        self._signed = signed
        self._public_client = public_client
        self._exchange_info: dict[str, Any] | None = None
        self._filters: dict[str, SymbolFilters] = {}

    def mark_price(self, symbol: str) -> Decimal:
        url = f"{FAPI_BASE}{PREMIUM_INDEX_PATH}?symbol={symbol.upper()}"
        payload = get_json(url, client=self._public_client, provider="binance_fapi_mark")
        if not isinstance(payload, dict):
            raise ValueError("unexpected premiumIndex response type")
        return Decimal(str(payload.get("markPrice") or "0"))

    def exchange_symbol(self, symbol: str) -> dict[str, Any] | None:
        return _exchange_symbol_row(self._load_exchange_info(), symbol)

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        sym = symbol.upper()
        cached = self._filters.get(sym)
        if cached is not None:
            return cached
        row = self.exchange_symbol(sym)
        if row is None:
            raise ValueError(f"exchangeInfo missing for {symbol}")
        step = Decimal("1")
        min_qty = Decimal("0")
        min_notional = Decimal("0")
        tick_size = Decimal("0.01")
        for filt in row.get("filters") or []:
            ftype = str(filt.get("filterType") or "")
            if ftype == "LOT_SIZE":
                step = Decimal(str(filt.get("stepSize") or "1"))
                min_qty = Decimal(str(filt.get("minQty") or "0"))
            elif ftype in {"MIN_NOTIONAL", "NOTIONAL"}:
                raw = filt.get("notional")
                if raw is None:
                    raw = filt.get("minNotional")
                min_notional = Decimal(str(raw or "0"))
            elif ftype == "PRICE_FILTER":
                tick_size = Decimal(str(filt.get("tickSize") or "0.01"))
        filters = SymbolFilters(
            step_size=step,
            min_qty=min_qty,
            min_notional=min_notional,
            tick_size=tick_size,
        )
        self._filters[sym] = filters
        return filters

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        return self._signed.position_risk(symbol=symbol)

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return self._signed.all_open_orders(symbol=symbol)

    def open_algo_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return self._signed.open_algo_orders(symbol=symbol)

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self._signed.usdt_wallet_and_available()

    def leverage_bracket(self, symbol: str) -> Any:
        return self._signed.leverage_bracket(symbol)

    def _load_exchange_info(self) -> dict[str, Any]:
        if self._exchange_info is not None:
            return self._exchange_info
        url = f"{FAPI_BASE}{EXCHANGE_INFO_PATH}"
        payload = get_json(url, client=self._public_client, provider="binance_fapi_exchange_info")
        if not isinstance(payload, dict):
            raise ValueError("unexpected exchangeInfo response type")
        self._exchange_info = payload
        return payload


def build_quick_card_client(*, client: httpx.Client | None = None) -> SplitQuickCardClient | None:
    """Testnet Quick card client. None when the demo read key is missing."""
    auth = resolve_binance_auth()
    if auth is None:
        return None
    signed = BinanceFuturesClient(auth, client=client, base_url=DEMO_FAPI_BASE)
    return SplitQuickCardClient(signed, public_client=client)
