"""Quick execution client protocol, the paper adapter, and the Binance adapter.

``PaperAdapter`` refuses every signed write. ``BinanceAdapter`` is the Quick
transport client. Nothing in entry, guard, jobs, or listen constructs it.
``JARVISE_QUICK_EXECUTE`` is not read here.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlencode

from jarvise_assist import venue_window
from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_live.errors import BANNED, NOT_SENT, RATE_COOLDOWN, UNKNOWN, reason_th
from jarvise_assist.quick_live.fence import (
    PROTECT_STALE_LEGS,
    CloseDupInputs,
    OutcomeView,
    StopSwapProof,
    swap_pairs_problem,
)
from jarvise_assist.quick_live.repo import (
    CLIENT_ID_MAX,
    AttemptSpec,
    abort_recorded_attempt,
    run_fenced_dispatch,
)
from jarvise_assist.quick_live.transport import (
    SYMBOL_REQUIRED,
    ClockEstimate,
    PreparedWrite,
    QuickReadError,
    QuickTransport,
    QuickTransportError,
    SignedDelivery,
    checked_allow,
    entry_clock_ok,
    plain_decimal,
    sign_form,
)
from jarvise_assist.venue_window import PROBE_NAME, BlockedWrite, classify_signed_write, gate_signed_write
from jarvise_exchange.binance_spot import BinanceAuth

PROTECT_MARKET_REFUSED = "ไม้ปกป้องต้องเป็น reduce-only — ไม่ส่งคำสั่ง"
ADAPTER_PROBE_REFUSED = "ช่องทาง Quick ไม่รับโทเคนโพรบ — ไม่ส่งคำสั่ง"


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
    """Reads plus the signed writes. ``BinanceAdapter`` adds a dispatch argument."""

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


@dataclass(frozen=True)
class DispatchContext:
    """One fenced write. There is no send without this context.

    ``_after_persist`` runs after the immutable dispatch row is stored and
    before the lease is checked again. Tests use it to drop the lease or to
    move the monotonic clock. It must not open a socket.
    """

    spec: AttemptSpec
    allow: BlockedWrite
    _after_persist: Callable[[], None] | None = None
    # Fresh-read inputs for the bounded duplicate close (spec §3.2 item 6). None
    # for every other write, so a duplicate close with no inputs is refused.
    close: CloseDupInputs | None = None
    # The §3.6 protective stop swap proof. None for every other write; a swap is
    # only a STOP_MARKET placement whose parameters match the proof exactly.
    swap: StopSwapProof | None = None
    prepared: PreparedWrite | None = None
    # Entry dispatch inserts the planned sl0/sl1/c0 rows. Other writes leave this false.
    with_planned: bool = False


class UnfencedWrite(Exception):
    """A write was called with no dispatch context. Nothing was signed or sent."""

    def __init__(self, method: str) -> None:
        self.method = method
        super().__init__(method)


class BinanceAdapter:
    """Quick reads and the presigned dispatch path. Not wired into jobs or listen."""

    def __init__(
        self,
        transport: QuickTransport,
        *,
        conn: sqlite3.Connection,
        trade_auth: BinanceAuth,
        read_auth: BinanceAuth,
    ) -> None:
        self._transport = transport
        self._conn = conn
        self._trade = trade_auth
        self._read = read_auth

    def prepare_write(self) -> PreparedWrite:
        """Fetch clock and exchange info before the checkpoint that sizes a write."""
        estimate = self._transport.ensure_clock(allow_stale=False)
        if estimate is None:
            raise QuickTransportError(
                "clock",
                sent=False,
                reason_th="ยังไม่มีเวลาตลาด — ไม่ส่งคำสั่ง",
                category="CLOCK",
            )
        info = self._transport.ensure_exchange_info(allow_stale=False)
        return PreparedWrite(
            estimate, info, venue_window.redis_contribution(venue_window.read_redis_mirror())
        )

    def position_risk(self, *, symbol: str | None = None, allow_stale: bool = False) -> list[FuturesPosition]:
        name = _required_symbol(symbol)
        body = self._read_json("/fapi/v3/positionRisk", [("symbol", name)], allow_stale=allow_stale)
        if not isinstance(body, list):
            raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
        found: list[FuturesPosition] = []
        for row in body:
            if _open_amount(row) != 0:
                found.append(_position(row))
        return found

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, allow_stale: bool = False
    ) -> list[dict[str, Any]]:
        del strict
        name = _required_symbol(symbol)
        body = self._read_json("/fapi/v1/openOrders", [("symbol", name)], allow_stale=allow_stale)
        return _dict_list(body)

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, allow_stale: bool = False
    ) -> list[dict[str, Any]]:
        del strict
        name = _required_symbol(symbol)
        body = self._read_json(
            "/fapi/v1/openAlgoOrders",
            [("symbol", name), ("algoType", "CONDITIONAL")],
            allow_stale=allow_stale,
        )
        return _dict_list(body)

    def query_order_by_client_id(
        self, *, symbol: str, client_id: str, allow_stale: bool = False
    ) -> dict[str, Any]:
        body = self._read_json(
            "/fapi/v1/order",
            [("symbol", _required_symbol(symbol)), ("origClientOrderId", _required_client(client_id))],
            allow_stale=allow_stale,
        )
        return _dict_body(body)

    def query_algo_by_client_id(
        self, *, symbol: str, client_id: str, allow_stale: bool = False
    ) -> dict[str, Any]:
        body = self._read_json(
            "/fapi/v1/algoOrder",
            [("symbol", _required_symbol(symbol)), ("clientAlgoId", _required_client(client_id))],
            allow_stale=allow_stale,
        )
        return _dict_body(body)

    def mark_price(self, symbol: str) -> Decimal:
        body = self._read_json("/fapi/v1/premiumIndex", [("symbol", _required_symbol(symbol))])
        if not isinstance(body, dict) or "markPrice" not in body:
            raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
        return _required_decimal(body.get("markPrice"))

    def symbol_filters(self, symbol: str, *, allow_stale: bool = False) -> SymbolFilters:
        limits = self._transport.symbol_limits(_required_symbol(symbol), allow_stale=allow_stale)
        return SymbolFilters(
            step_size=limits.step_size,
            min_qty=limits.min_qty,
            min_notional=limits.min_notional,
            tick_size=limits.tick_size,
        )

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return parse_usdt_wallet(self._read_json("/fapi/v3/balance", []))

    def last_price(self, symbol: str) -> Decimal:
        body = self._transport.public_read("/fapi/v1/ticker/price", [("symbol", _required_symbol(symbol))])
        if not isinstance(body, dict):
            raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
        return _required_decimal(body.get("price"))

    def book(self, symbol: str) -> tuple[Decimal, Decimal]:
        body = self._transport.public_read(
            "/fapi/v1/ticker/bookTicker", [("symbol", _required_symbol(symbol))]
        )
        if not isinstance(body, dict):
            raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
        return _required_decimal(body.get("bidPrice")), _required_decimal(body.get("askPrice"))

    def maint_margin_ratio(self, symbol: str) -> Decimal:
        body = self._read_json("/fapi/v1/leverageBracket", [("symbol", _required_symbol(symbol))])
        rows = body if isinstance(body, list) else [body]
        for row in rows:
            if not isinstance(row, dict):
                continue
            brackets = row.get("brackets")
            if not isinstance(brackets, list) or not brackets or not isinstance(brackets[0], dict):
                continue
            return _required_decimal(brackets[0].get("maintMarginRatio"))
        raise QuickReadError(reason_th("READ_FAIL_CLOSED"))

    def set_isolated(self, symbol: str, *, dispatch: DispatchContext | None = None) -> Any:
        name = _required_symbol(symbol)
        return self._write(
            "set_isolated",
            method="POST",
            path="/fapi/v1/marginType",
            pairs=[("symbol", name), ("marginType", "ISOLATED")],
            dispatch=dispatch,
            query_path=None,
            query_pairs=None,
        )

    def set_leverage(self, symbol: str, leverage: int, *, dispatch: DispatchContext | None = None) -> Any:
        name = _required_symbol(symbol)
        if type(leverage) is not int or leverage < 1:
            raise QuickTransportError(
                "leverage", sent=False, reason_th=reason_th(NOT_SENT), category=NOT_SENT
            )
        return self._write(
            "set_leverage",
            method="POST",
            path="/fapi/v1/leverage",
            pairs=[("symbol", name), ("leverage", str(leverage))],
            dispatch=dispatch,
            query_path=None,
            query_pairs=None,
        )

    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        reduce_only: bool = False,
        client_id: str,
        dispatch: DispatchContext | None = None,
    ) -> dict[str, Any]:
        name = _required_symbol(symbol)
        cid = _required_client(client_id)
        pairs: list[tuple[str, str]] = [
            ("symbol", name),
            ("side", side.upper()),
            ("type", "MARKET"),
            ("quantity", plain_decimal(qty)),
            ("newClientOrderId", cid),
            ("newOrderRespType", "RESULT"),
        ]
        if reduce_only:
            pairs.append(("reduceOnly", "true"))
        body = self._write(
            "market_order",
            method="POST",
            path="/fapi/v1/order",
            pairs=pairs,
            dispatch=dispatch,
            client_id=cid,
            query_path="/fapi/v1/order",
            query_pairs=[("symbol", name), ("origClientOrderId", cid)],
        )
        return _dict_body(body)

    def place_algo_stop(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        trigger: Decimal,
        order_type: str,
        client_id: str,
        dispatch: DispatchContext | None = None,
    ) -> dict[str, Any]:
        name = _required_symbol(symbol)
        cid = _required_client(client_id)
        body = self._write(
            "place_algo_stop",
            method="POST",
            path="/fapi/v1/algoOrder",
            pairs=algo_stop_pairs(
                symbol=name,
                side=side,
                qty=qty,
                trigger=trigger,
                order_type=order_type,
                client_id=cid,
            ),
            dispatch=dispatch,
            client_id=cid,
            query_path="/fapi/v1/algoOrder",
            query_pairs=[("symbol", name), ("clientAlgoId", cid)],
        )
        return _dict_body(body)

    def cancel_order(
        self,
        *,
        symbol: str,
        order_id: str | int,
        dispatch: DispatchContext | None = None,
    ) -> Any:
        name = _required_symbol(symbol)
        oid = str(order_id)
        return self._write(
            "cancel_order",
            method="DELETE",
            path="/fapi/v1/order",
            pairs=[("symbol", name), ("orderId", oid)],
            dispatch=dispatch,
            query_path="/fapi/v1/order",
            query_pairs=[("symbol", name), ("orderId", oid)],
        )

    def cancel_algo(
        self,
        *,
        symbol: str,
        algo_id: str | int,
        dispatch: DispatchContext | None = None,
    ) -> Any:
        name = _required_symbol(symbol)
        aid = str(algo_id)
        return self._write(
            "cancel_algo",
            method="DELETE",
            path="/fapi/v1/algoOrder",
            pairs=[("symbol", name), ("algoId", aid)],
            dispatch=dispatch,
            query_path="/fapi/v1/algoOrder",
            query_pairs=[("symbol", name), ("algoId", aid)],
        )

    def cancel_algo_by_client_id(
        self,
        *,
        symbol: str,
        client_algo_id: str,
        dispatch: DispatchContext | None = None,
    ) -> Any:
        name = _required_symbol(symbol)
        cid = _required_client(client_algo_id)
        return self._write(
            "cancel_algo_by_client_id",
            method="DELETE",
            path="/fapi/v1/algoOrder",
            pairs=[("symbol", name), ("clientAlgoId", cid)],
            dispatch=dispatch,
            client_id=cid,
            query_path="/fapi/v1/algoOrder",
            query_pairs=[("symbol", name), ("clientAlgoId", cid)],
        )

    def _read_json(self, path: str, pairs: list[tuple[str, str]], *, allow_stale: bool = False) -> Any:
        return self._transport.signed_read(self._read, path, pairs, allow_stale=allow_stale)

    def _write(
        self,
        name: str,
        *,
        method: str,
        path: str,
        pairs: list[tuple[str, str]],
        dispatch: DispatchContext | None,
        query_path: str | None,
        query_pairs: list[tuple[str, str]] | None,
        client_id: str | None = None,
    ) -> Any:
        if dispatch is None:
            raise UnfencedWrite(name)
        if client_id is not None and client_id != dispatch.spec.client_order_id:
            raise QuickTransportError(
                "client_id", sent=False, reason_th=reason_th(NOT_SENT), category=NOT_SENT
            )
        if dispatch.swap is not None:
            # Payload boundary of the stop swap: only the proven stop may be signed.
            problem = "method" if name != "place_algo_stop" else swap_pairs_problem(dispatch.swap, pairs)
            if problem is not None:
                raise QuickTransportError(
                    f"swap_{problem}", sent=False, reason_th=reason_th(NOT_SENT), category=NOT_SENT
                )
        estimate = self._before_send(method, path, pairs, dispatch)
        signed_ts = self._transport.timestamp_ms(estimate)
        recv_window = self._transport.settings.write_recv_window_ms
        box: dict[str, SignedDelivery] = {}

        def build() -> bytes:
            return urlencode(pairs).encode("ascii")

        def signer(_unsigned: bytes) -> bytes:
            return sign_form(
                self._trade,
                pairs,
                timestamp_ms=signed_ts,
                recv_window_ms=recv_window,
            )

        def sender(signed: bytes) -> OutcomeView:
            delivery = self._transport.deliver_signed(
                method=method,
                path=path,
                signed=signed,
                auth=self._trade,
                gate_params=dict(pairs),
                allow=dispatch.allow,
                read_auth=self._read,
                query_path=query_path,
                query_pairs=query_pairs,
                prepared=dispatch.prepared,
            )
            box["delivery"] = delivery
            if not delivery.handed_off:
                abort_recorded_attempt(
                    self._conn,
                    dispatch.spec.attempt_id,
                    now_ms=self._transport.wall_ms(),
                    reason=delivery.refused or "refused",
                )
                return OutcomeView()
            return delivery.view

        result = run_fenced_dispatch(
            self._conn,
            dispatch.spec,
            build=build,
            signer=signer,
            sender=sender,
            signed_ts_ms=signed_ts,
            recv_window_ms=recv_window,
            wall_ms=self._transport.wall_ms,
            mono_ms=self._transport.mono_ms,
            close=dispatch.close,
            on_persisted=dispatch._after_persist,
            swap=dispatch.swap,
            with_planned=dispatch.with_planned,
        )
        delivery = box.get("delivery")
        if delivery is not None and not delivery.handed_off:
            raise QuickTransportError(
                delivery.refused or "refused",
                sent=False,
                reason_th=delivery.reason_th,
                category=delivery.decision_category,
            )
        if not result.sent or delivery is None:
            raise QuickTransportError(
                result.reason,
                sent=False,
                reason_th=reason_th(NOT_SENT),
                category=NOT_SENT,
            )
        if delivery.decision_category is not None:
            raise QuickTransportError(
                delivery.decision_category,
                sent=True,
                reason_th=delivery.reason_th,
                category=delivery.decision_category,
            )
        if delivery.view.transport == "lost":
            raise QuickTransportError(
                UNKNOWN,
                sent=True,
                reason_th=reason_th(UNKNOWN),
                category=UNKNOWN,
            )
        return delivery.body

    def _before_send(
        self,
        method: str,
        path: str,
        pairs: list[tuple[str, str]],
        dispatch: DispatchContext,
    ) -> ClockEstimate:
        if dispatch.allow.probe == PROBE_NAME:
            raise QuickTransportError(
                "adapter_probe",
                sent=False,
                reason_th=ADAPTER_PROBE_REFUSED,
                category="venue_window",
            )
        checked = checked_allow(
            dispatch.allow,
            base_url=self._transport.base_url,
            venue=self._transport.venue,
            trade_key=self._trade.api_key,
            read_key=self._read.api_key,
        )
        if isinstance(checked, str):
            raise QuickTransportError("venue_window", sent=False, reason_th=checked, category="venue_window")
        blocked = self._transport.rate_refusal()
        if blocked is not None:
            category = BANNED if blocked == "rate_ban" else RATE_COOLDOWN
            if blocked not in {"rate_ban", "rate_cooldown"}:
                category = NOT_SENT
            raise QuickTransportError(
                blocked,
                sent=False,
                reason_th=reason_th(category),
                category=category,
            )
        params = dict(pairs)
        kind = classify_signed_write(method, path, params)
        if _mislabelled_protective_market(dispatch.spec.leg, method, path, params, kind):
            raise QuickTransportError(
                "protect_shape",
                sent=False,
                reason_th=PROTECT_MARKET_REFUSED,
                category=NOT_SENT,
            )
        if dispatch.spec.leg in {"close", "trim"} and kind == "protective":
            prepared = dispatch.prepared
            clock_sample = self._transport.prepared_clock(prepared)
            if prepared is None or clock_sample is None:
                raise QuickTransportError("clock", sent=False, reason_th=reason_th("CLOCK"), category="CLOCK")
            refusal = prepared.window_refusal(checked)
            if refusal is not None:
                raise QuickTransportError(
                    "venue_window", sent=False, reason_th=refusal, category="venue_window"
                )
            return clock_sample
        refusal = gate_signed_write(method, path, params, allow=checked)
        if refusal is not None:
            raise QuickTransportError("venue_window", sent=False, reason_th=refusal, category="venue_window")
        protective = dispatch.spec.leg in PROTECT_STALE_LEGS and kind == "protective"
        estimate = self._transport.ensure_clock(allow_stale=protective)
        if estimate is None:
            raise QuickTransportError(
                "clock",
                sent=False,
                reason_th="ยังไม่มีเวลาตลาด — ไม่ส่งคำสั่ง",
                category="CLOCK",
            )
        if not protective:
            clock = entry_clock_ok(estimate, self._transport.settings)
            if isinstance(clock, str):
                raise QuickTransportError("skew", sent=False, reason_th=clock, category="CLOCK")
        self._transport.ensure_exchange_info(allow_stale=protective)
        return estimate


def algo_stop_pairs(
    *,
    symbol: str,
    side: str,
    qty: Decimal,
    trigger: Decimal,
    order_type: str,
    client_id: str,
) -> list[tuple[str, str]]:
    """Unsigned algo-stop fields. ``place_algo_stop`` and the demo probe share this."""
    name = _required_symbol(symbol)
    cid = _required_client(client_id)
    return [
        ("algoType", "CONDITIONAL"),
        ("symbol", name),
        ("side", side.upper()),
        ("positionSide", "BOTH"),
        ("type", order_type),
        ("triggerPrice", plain_decimal(trigger)),
        ("quantity", plain_decimal(qty)),
        ("reduceOnly", "true"),
        ("workingType", "MARK_PRICE"),
        ("clientAlgoId", cid),
    ]


def _required_symbol(symbol: str | None) -> str:
    if type(symbol) is not str or symbol.strip() == "":
        raise QuickReadError(SYMBOL_REQUIRED)
    return symbol.strip().upper()


def _required_client(client_id: str) -> str:
    if type(client_id) is not str or client_id.strip() == "":
        raise QuickTransportError("client_id", sent=False, reason_th=reason_th(NOT_SENT), category=NOT_SENT)
    text = client_id.strip()
    if len(text) > CLIENT_ID_MAX or any(not (ch.isalnum() or ch in "_-") for ch in text):
        raise QuickTransportError("client_id", sent=False, reason_th=reason_th(NOT_SENT), category=NOT_SENT)
    return text


def _read_fail() -> QuickReadError:
    return QuickReadError(reason_th("READ_FAIL_CLOSED"))


def _mislabelled_protective_market(
    leg: str,
    method: str,
    path: str,
    params: dict[str, str],
    kind: str | None,
) -> bool:
    """A market order on a protective leg that is not reduce-only or close-position."""
    if leg not in PROTECT_STALE_LEGS or kind == "protective":
        return False
    endpoint = path.split("?", 1)[0]
    return (
        method.upper() == "POST"
        and endpoint == "/fapi/v1/order"
        and str(params.get("type") or "").upper() == "MARKET"
    )


def parse_usdt_wallet(body: Any) -> tuple[Decimal, Decimal]:
    """USDT balance and available balance. A missing or junk field fails closed."""
    if not isinstance(body, list):
        raise _read_fail()
    for row in body:
        if not isinstance(row, dict):
            raise _read_fail()
        if str(row.get("asset") or "") != "USDT":
            continue
        return (
            _required_decimal(row.get("balance")),
            _required_decimal(row.get("availableBalance")),
        )
    raise _read_fail()


def _dict_list(body: Any) -> list[dict[str, Any]]:
    if not isinstance(body, list):
        raise _read_fail()
    rows: list[dict[str, Any]] = []
    for row in body:
        if not isinstance(row, dict):
            raise _read_fail()
        rows.append(row)
    return rows


def _dict_body(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise QuickTransportError(UNKNOWN, sent=True, reason_th=reason_th(UNKNOWN), category=UNKNOWN)
    return body


def _required_decimal(raw: object) -> Decimal:
    if raw is None or raw == "":
        raise _read_fail()
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        raise _read_fail() from None
    if not number.is_finite():
        raise _read_fail()
    return number


def _open_amount(row: Any) -> Decimal:
    if not isinstance(row, dict) or "positionAmt" not in row:
        raise _read_fail()
    return _required_decimal(row.get("positionAmt"))


def _position(row: Any) -> FuturesPosition:
    if not isinstance(row, dict):
        raise _read_fail()
    for key in ("positionAmt", "entryPrice", "markPrice"):
        if key not in row:
            raise _read_fail()
    update_raw = row.get("updateTime")
    update_ms = int(update_raw) if type(update_raw) is int else None
    return FuturesPosition(
        symbol=str(row.get("symbol") or "").upper(),
        position_side=str(row.get("positionSide") or "BOTH").upper(),
        position_amt=_required_decimal(row.get("positionAmt")),
        entry_price=_required_decimal(row.get("entryPrice")),
        mark_price=_required_decimal(row.get("markPrice")),
        update_time_ms=update_ms,
    )


if TYPE_CHECKING:

    def _paper_adapter_is_quick_exec_client(adapter: PaperAdapter) -> QuickExecClient:
        """mypy sees this return. The function is not defined at runtime."""
        return adapter
