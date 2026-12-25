"""Unsigned local paper venue. The journal plays the exchange.

No credentials, no HTTP writes, no signed transport, and no trading client.
Every mutation re-reads the stamped venue and refuses anything but ``paper``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.quick_live.fence import store_exchange_id
from jarvise_assist.quick_live.ledger import attribute_in_tx
from jarvise_assist.quick_live.paper_sim import (
    PAPER_VENUE,
    _advance_paper_watermark,
    _fee_bps,
    _next_order_id,
    _next_trade_id,
    confirmed_preview,
    is_simulated_trade,
)
from jarvise_assist.quick_live.quote import read_inert
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    append_event_in_tx,
    attach_ref_in_tx,
    record_unsigned_paper_write_in_tx,
)
from jarvise_ingest.db import transaction

_STOP_TYPES = frozenset({"STOP_MARKET", "STOP", "STOP_LOSS", "STOP_LOSS_LIMIT"})
_TP_TYPES = frozenset({"TAKE_PROFIT_MARKET", "TAKE_PROFIT"})
_LIVE = frozenset({"NEW", "PARTIALLY_FILLED", "TRIGGERING", "TRIGGERED", "WORKING"})
QuoteFn = Callable[[str], Any]


class PaperVenueError(Exception):
    """A paper venue mutation was refused. Nothing was written."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class PaperOrder:
    kind: str
    exchange_id: str
    client_id: str
    symbol: str
    intent_id: str
    attempt_id: str
    leg: str
    order_type: str
    side: str
    qty: Decimal
    trigger: Decimal | None
    status: str
    placed_ms: int
    actual_order_id: str | None = None
    executed_qty: Decimal = Decimal("0")


def _decimal(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return number


def _require_paper_stamp(conn: sqlite3.Connection, intent_id: str) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT venue, account_fp, symbol, position_gen
        FROM assist_quick_identity WHERE intent_id=?
        """,
        (intent_id,),
    ).fetchone()
    if row is None or str(row["venue"]) != PAPER_VENUE:
        raise PaperVenueError("paper venue")
    return row


def _events(conn: sqlite3.Connection, *, account_fp: str, symbol: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT intent_id, attempt_id, detail_json, created_at_ms
        FROM assist_quick_event
        WHERE kind='paper_order' AND venue=? AND symbol=?
        ORDER BY id
        """,
        (PAPER_VENUE, symbol.upper()),
    ).fetchall()
    found: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict):
            continue
        if str(detail.get("account_fp") or "") not in {"", account_fp}:
            continue
        detail["_intent_id"] = None if row["intent_id"] is None else str(row["intent_id"])
        detail["_attempt_id"] = None if row["attempt_id"] is None else str(row["attempt_id"])
        detail["_created_at_ms"] = int(row["created_at_ms"] or 0)
        found.append(detail)
    return found


def journal_orders(
    conn: sqlite3.Connection, *, account_fp: str, symbol: str
) -> dict[tuple[str, str], PaperOrder]:
    """Latest state of every journal order for this paper account and symbol."""
    latest: dict[tuple[str, str], PaperOrder] = {}
    for detail in _events(conn, account_fp=account_fp, symbol=symbol):
        kind = str(detail.get("kind") or "")
        exchange_id = str(detail.get("exchange_id") or "")
        if kind not in {"regular", "algo"} or not exchange_id.isdigit():
            continue
        qty = _decimal(detail.get("qty")) or Decimal("0")
        executed = _decimal(detail.get("executed_qty")) or Decimal("0")
        trigger = _decimal(detail.get("trigger"))
        latest[(kind, exchange_id)] = PaperOrder(
            kind=kind,
            exchange_id=exchange_id,
            client_id=str(detail.get("client_id") or ""),
            symbol=symbol.upper(),
            intent_id=str(detail.get("_intent_id") or detail.get("intent_id") or ""),
            attempt_id=str(detail.get("_attempt_id") or detail.get("attempt_id") or ""),
            leg=str(detail.get("leg") or ""),
            order_type=str(detail.get("order_type") or ""),
            side=str(detail.get("side") or ""),
            qty=qty,
            trigger=trigger,
            status=str(detail.get("status") or "NEW"),
            placed_ms=int(detail.get("placed_ms") or detail.get("_created_at_ms") or 0),
            actual_order_id=(
                None if detail.get("actualOrderId") in (None, "") else str(detail.get("actualOrderId"))
            ),
            executed_qty=executed,
        )
    return latest


def _next_algo_id(conn: sqlite3.Connection, account_fp: str, symbol: str) -> str:
    row = conn.execute(
        """
        SELECT MAX(CAST(exchange_id AS INTEGER)) AS n FROM assist_quick_order_ref
        WHERE venue=? AND account_fp=? AND symbol=? AND kind='algo'
        """,
        (PAPER_VENUE, account_fp, symbol),
    ).fetchone()
    current = 0 if row is None or row["n"] is None else int(row["n"])
    return str(current + 1)


def _generation_start(conn: sqlite3.Connection, intent_id: str) -> int:
    row = conn.execute(
        "SELECT generation_start_trade_id FROM assist_quick_intent_plan WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    if row is None or row["generation_start_trade_id"] is None:
        return 0
    return int(row["generation_start_trade_id"])


def signed_residual(conn: sqlite3.Connection, *, account_fp: str, symbol: str) -> Decimal:
    rows = conn.execute(
        """
        SELECT qty_signed FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id IS NOT NULL
        """,
        (PAPER_VENUE, account_fp, symbol.upper()),
    ).fetchall()
    total = Decimal("0")
    for row in rows:
        qty = _decimal(row["qty_signed"])
        if qty is not None:
            total += qty
    return total


def average_entry(
    conn: sqlite3.Connection, *, account_fp: str, symbol: str, intent_id: str
) -> Decimal | None:
    rows = conn.execute(
        """
        SELECT qty_signed, price FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg='entry'
        """,
        (PAPER_VENUE, account_fp, symbol.upper(), intent_id),
    ).fetchall()
    qty = Decimal("0")
    notional = Decimal("0")
    for row in rows:
        signed = _decimal(row["qty_signed"])
        price = _decimal(row["price"])
        if signed is None or price is None or price <= 0:
            return None
        piece = abs(signed)
        qty += piece
        notional += piece * price
    if qty <= 0:
        return None
    return notional / qty


def _append_order(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    attempt_id: str,
    symbol: str,
    account_fp: str,
    now_ms: int,
    detail: dict[str, object],
) -> None:
    payload = dict(detail)
    payload["account_fp"] = account_fp
    payload["intent_id"] = intent_id
    payload["attempt_id"] = attempt_id
    append_event_in_tx(
        conn,
        kind="paper_order",
        now_ms=now_ms,
        venue=PAPER_VENUE,
        symbol=symbol,
        intent_id=intent_id,
        attempt_id=attempt_id,
        detail=payload,
    )


def algo_answer(order: PaperOrder) -> dict[str, Any]:
    body: dict[str, Any] = {
        "symbol": order.symbol,
        "algoId": order.exchange_id,
        "clientAlgoId": order.client_id,
        "orderType": order.order_type,
        "side": order.side,
        "reduceOnly": True,
        "closePosition": False,
        "quantity": format(order.qty, "f"),
        "triggerPrice": "" if order.trigger is None else format(order.trigger, "f"),
        "workingType": "MARK_PRICE",
        "algoStatus": order.status,
        "status": order.status,
    }
    if order.actual_order_id is not None:
        body["actualOrderId"] = order.actual_order_id
    return body


def regular_answer(order: PaperOrder) -> dict[str, Any]:
    return {
        "symbol": order.symbol,
        "orderId": order.exchange_id,
        "clientOrderId": order.client_id,
        "status": order.status,
        "side": order.side,
        "executedQty": format(order.executed_qty, "f"),
        "origQty": format(order.qty, "f"),
        "type": order.order_type or "MARKET",
        "reduceOnly": True,
    }


def query_journal_order(
    conn: sqlite3.Connection,
    *,
    account_fp: str,
    symbol: str,
    algo: bool,
    client_id: str | None = None,
    exchange_id: str | None = None,
) -> dict[str, Any] | None:
    kind = "algo" if algo else "regular"
    orders = journal_orders(conn, account_fp=account_fp, symbol=symbol)
    for order in orders.values():
        if order.kind != kind:
            continue
        if client_id is not None and order.client_id == client_id:
            return algo_answer(order) if algo else regular_answer(order)
        if exchange_id is not None and order.exchange_id == str(exchange_id):
            return algo_answer(order) if algo else regular_answer(order)
    if not algo:
        return _entry_answer(
            conn, account_fp=account_fp, symbol=symbol, client_id=client_id, exchange_id=exchange_id
        )
    return None


def _entry_answer(
    conn: sqlite3.Connection,
    *,
    account_fp: str,
    symbol: str,
    client_id: str | None,
    exchange_id: str | None,
) -> dict[str, Any] | None:
    if client_id is not None:
        row = conn.execute(
            """
            SELECT client_order_id, exchange_order_id, terminal_outcome, symbol
            FROM assist_quick_attempt
            WHERE venue=? AND account_fp=? AND symbol=? AND client_order_id=? AND leg='entry'
            """,
            (PAPER_VENUE, account_fp, symbol.upper(), client_id),
        ).fetchone()
    elif exchange_id is not None:
        row = conn.execute(
            """
            SELECT client_order_id, exchange_order_id, terminal_outcome, symbol
            FROM assist_quick_attempt
            WHERE venue=? AND account_fp=? AND symbol=? AND exchange_order_id=? AND leg='entry'
            """,
            (PAPER_VENUE, account_fp, symbol.upper(), str(exchange_id)),
        ).fetchone()
    else:
        return None
    if row is None or row["exchange_order_id"] is None:
        return None
    filled = conn.execute(
        """
        SELECT qty_signed FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND order_id=? AND leg='entry'
        """,
        (PAPER_VENUE, account_fp, symbol.upper(), str(row["exchange_order_id"])),
    ).fetchone()
    qty = abs(_decimal(filled["qty_signed"]) or Decimal("0")) if filled is not None else Decimal("0")
    status = "FILLED" if row["terminal_outcome"] == "FILLED" else "NEW"
    return {
        "symbol": str(row["symbol"]),
        "orderId": str(row["exchange_order_id"]),
        "clientOrderId": str(row["client_order_id"]),
        "status": status,
        "executedQty": format(qty, "f"),
        "origQty": format(qty, "f"),
        "type": "MARKET",
    }


def open_journal_algos(conn: sqlite3.Connection, *, account_fp: str, symbol: str) -> list[dict[str, Any]]:
    return [
        algo_answer(order)
        for order in journal_orders(conn, account_fp=account_fp, symbol=symbol).values()
        if order.kind == "algo" and order.status in _LIVE
    ]


def open_journal_regulars(conn: sqlite3.Connection, *, account_fp: str, symbol: str) -> list[dict[str, Any]]:
    return [
        regular_answer(order)
        for order in journal_orders(conn, account_fp=account_fp, symbol=symbol).values()
        if order.kind == "regular" and order.status in _LIVE
    ]


class PaperVenueWriter:
    """Writer with the same signatures the existing paper call closures use."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        account_fp: str,
        intent_id: str,
        symbol: str,
        holder: str,
        epoch: int,
        attempt_id: str,
        client_id: str,
        leg: str,
        leg_gen: int,
        mark: Decimal | None,
        now_ms: int,
        target_exchange_id: str | None = None,
    ) -> None:
        self._conn = conn
        self._fp = account_fp
        self._intent_id = intent_id
        self._symbol = symbol.upper()
        self._holder = holder
        self._epoch = epoch
        self._attempt_id = attempt_id
        self._client_id = client_id
        self._leg = leg
        self._leg_gen = leg_gen
        self._mark = mark
        self._now_ms = now_ms
        self._target = target_exchange_id

    def _stamp(self) -> sqlite3.Row:
        row = _require_paper_stamp(self._conn, self._intent_id)
        if str(row["account_fp"]) != self._fp or str(row["symbol"]).upper() != self._symbol:
            raise PaperVenueError("paper venue")
        if not is_simulated_trade(self._conn, self._intent_id):
            raise PaperVenueError("not_simulated")
        return row

    def _spec(self, stamp: sqlite3.Row) -> AttemptSpec:
        return AttemptSpec(
            attempt_id=self._attempt_id,
            intent_id=self._intent_id,
            venue=PAPER_VENUE,
            account_fp=self._fp,
            symbol=self._symbol,
            leg=self._leg,
            leg_gen=self._leg_gen,
            position_gen=int(stamp["position_gen"]),
            client_order_id=self._client_id,
            holder=self._holder,
            epoch=self._epoch,
        )

    def _run(self, work: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        if self._conn.in_transaction:
            return work()
        with transaction(self._conn):
            return work()

    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        reduce_only: bool = False,
        client_id: str,
    ) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            stamp = self._stamp()
            if symbol.upper() != self._symbol or client_id != self._client_id:
                raise PaperVenueError("mismatch")
            if not reduce_only:
                raise PaperVenueError("reduce_only")
            if self._mark is None or not self._mark.is_finite() or self._mark <= 0:
                raise PaperVenueError("mark")
            residual = signed_residual(self._conn, account_fp=self._fp, symbol=self._symbol)
            if residual == 0:
                raise PaperVenueError("flat")
            close_qty = min(abs(qty), abs(residual))
            if close_qty <= 0:
                raise PaperVenueError("qty")
            if residual > 0 and side != "SELL":
                raise PaperVenueError("side")
            if residual < 0 and side != "BUY":
                raise PaperVenueError("side")
            order_id = _next_order_id(self._conn, self._fp, self._symbol)
            spec = self._spec(stamp)
            record_unsigned_paper_write_in_tx(
                self._conn,
                spec,
                exchange_order_id=order_id,
                now_ms=self._now_ms,
                state="TERMINAL",
                terminal_outcome="FILLED",
            )
            attached = attach_ref_in_tx(
                self._conn,
                venue=PAPER_VENUE,
                account_fp=self._fp,
                symbol=self._symbol,
                kind="regular",
                exchange_id=order_id,
                attempt_id=self._attempt_id,
                intent_id=self._intent_id,
                role="created",
                now_ms=self._now_ms,
            )
            if attached != "ok":
                raise PaperVenueError("order_ref")
            _fill_exit(
                self._conn,
                account_fp=self._fp,
                intent_id=self._intent_id,
                symbol=self._symbol,
                attempt_id=self._attempt_id,
                leg=self._leg,
                order_id=order_id,
                side=side,
                qty=close_qty,
                mark=self._mark,
                now_ms=self._now_ms,
            )
            _append_order(
                self._conn,
                intent_id=self._intent_id,
                attempt_id=self._attempt_id,
                symbol=self._symbol,
                account_fp=self._fp,
                now_ms=self._now_ms,
                detail={
                    "kind": "regular",
                    "exchange_id": order_id,
                    "client_id": client_id,
                    "leg": self._leg,
                    "order_type": "MARKET",
                    "side": side,
                    "qty": format(close_qty, "f"),
                    "status": "FILLED",
                    "executed_qty": format(close_qty, "f"),
                    "placed_ms": self._now_ms,
                },
            )
            return {
                "symbol": self._symbol,
                "orderId": order_id,
                "clientOrderId": client_id,
                "status": "FILLED",
                "executedQty": format(close_qty, "f"),
                "origQty": format(close_qty, "f"),
            }

        return self._run(work)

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
        def work() -> dict[str, Any]:
            stamp = self._stamp()
            if symbol.upper() != self._symbol or client_id != self._client_id:
                raise PaperVenueError("mismatch")
            if qty <= 0 or trigger <= 0:
                raise PaperVenueError("levels")
            algo_id = _next_algo_id(self._conn, self._fp, self._symbol)
            spec = self._spec(stamp)
            record_unsigned_paper_write_in_tx(
                self._conn,
                spec,
                exchange_order_id=store_exchange_id(algo_id, algo=True),
                now_ms=self._now_ms,
                state="ACCEPTED_NOT_TERMINAL",
            )
            attached = attach_ref_in_tx(
                self._conn,
                venue=PAPER_VENUE,
                account_fp=self._fp,
                symbol=self._symbol,
                kind="algo",
                exchange_id=algo_id,
                attempt_id=self._attempt_id,
                intent_id=self._intent_id,
                role="created",
                now_ms=self._now_ms,
            )
            if attached != "ok":
                raise PaperVenueError("order_ref")
            _append_order(
                self._conn,
                intent_id=self._intent_id,
                attempt_id=self._attempt_id,
                symbol=self._symbol,
                account_fp=self._fp,
                now_ms=self._now_ms,
                detail={
                    "kind": "algo",
                    "exchange_id": algo_id,
                    "client_id": client_id,
                    "leg": self._leg,
                    "order_type": order_type,
                    "side": side,
                    "qty": format(qty, "f"),
                    "trigger": format(trigger, "f"),
                    "status": "NEW",
                    "placed_ms": self._now_ms,
                },
            )
            return {
                "symbol": self._symbol,
                "algoId": algo_id,
                "clientAlgoId": client_id,
                "algoStatus": "NEW",
                "status": "NEW",
                "orderType": order_type,
                "side": side,
                "quantity": format(qty, "f"),
                "triggerPrice": format(trigger, "f"),
            }

        return self._run(work)

    def cancel_order(self, *, symbol: str, order_id: str | int) -> Any:
        return self._cancel(symbol=symbol, kind="regular", exchange_id=str(order_id), client_id=None)

    def cancel_algo(self, *, symbol: str, algo_id: str | int) -> Any:
        return self._cancel(symbol=symbol, kind="algo", exchange_id=str(algo_id), client_id=None)

    def cancel_algo_by_client_id(self, *, symbol: str, client_algo_id: str) -> Any:
        return self._cancel(symbol=symbol, kind="algo", exchange_id=None, client_id=client_algo_id)

    def _cancel(
        self, *, symbol: str, kind: str, exchange_id: str | None, client_id: str | None
    ) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            self._stamp()
            if symbol.upper() != self._symbol:
                raise PaperVenueError("mismatch")
            found: PaperOrder | None = None
            for order in journal_orders(self._conn, account_fp=self._fp, symbol=self._symbol).values():
                if order.kind != kind:
                    continue
                if exchange_id is not None and order.exchange_id == str(exchange_id):
                    found = order
                    break
                if client_id is not None and order.client_id == client_id:
                    found = order
                    break
            if found is None:
                raise PaperVenueError("missing")
            if found.status not in _LIVE:
                return algo_answer(found) if kind == "algo" else regular_answer(found)
            _append_order(
                self._conn,
                intent_id=found.intent_id or self._intent_id,
                attempt_id=found.attempt_id or self._attempt_id,
                symbol=self._symbol,
                account_fp=self._fp,
                now_ms=self._now_ms,
                detail={
                    "kind": found.kind,
                    "exchange_id": found.exchange_id,
                    "client_id": found.client_id,
                    "leg": found.leg,
                    "order_type": found.order_type,
                    "side": found.side,
                    "qty": format(found.qty, "f"),
                    "trigger": None if found.trigger is None else format(found.trigger, "f"),
                    "status": "CANCELED",
                    "placed_ms": found.placed_ms,
                    "executed_qty": format(found.executed_qty, "f"),
                    "actualOrderId": found.actual_order_id,
                },
            )
            canceled = PaperOrder(
                kind=found.kind,
                exchange_id=found.exchange_id,
                client_id=found.client_id,
                symbol=found.symbol,
                intent_id=found.intent_id,
                attempt_id=found.attempt_id,
                leg=found.leg,
                order_type=found.order_type,
                side=found.side,
                qty=found.qty,
                trigger=found.trigger,
                status="CANCELED",
                placed_ms=found.placed_ms,
                actual_order_id=found.actual_order_id,
                executed_qty=found.executed_qty,
            )
            return algo_answer(canceled) if kind == "algo" else regular_answer(canceled)

        return self._run(work)


def _fill_exit(
    conn: sqlite3.Connection,
    *,
    account_fp: str,
    intent_id: str,
    symbol: str,
    attempt_id: str,
    leg: str,
    order_id: str,
    side: str,
    qty: Decimal,
    mark: Decimal,
    now_ms: int,
) -> None:
    preview = confirmed_preview(conn, intent_id) or {}
    fee_bps = _fee_bps(conn, preview if isinstance(preview, dict) else {})
    entry = average_entry(conn, account_fp=account_fp, symbol=symbol, intent_id=intent_id)
    if entry is None:
        raise PaperVenueError("entry")
    signed = -qty if side == "SELL" else qty
    # Long close is SELL: PnL = (exit - entry) * qty. Short close is BUY: (entry - exit) * qty.
    realized = (mark - entry) * qty if side == "SELL" else (entry - mark) * qty
    commission = (qty * mark * fee_bps) / Decimal(10000)
    trade_id = _next_trade_id(conn, account_fp, symbol, _generation_start(conn, intent_id))
    conn.execute(
        """
        INSERT INTO assist_quick_fill (
            venue, account_fp, symbol, trade_id, order_id, qty_signed, price,
            realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
            intent_id, attempt_id, leg, first_seen_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            PAPER_VENUE,
            account_fp,
            symbol,
            trade_id,
            order_id,
            format(signed, "f"),
            format(mark, "f"),
            format(realized, "f"),
            format(commission, "f"),
            "USDT",
            None,
            now_ms,
            intent_id,
            attempt_id,
            leg,
            now_ms,
        ),
    )
    attribute_in_tx(conn, PAPER_VENUE, account_fp, symbol)
    _advance_paper_watermark(conn, account_fp=account_fp, symbol=symbol, trade_id=trade_id, now_ms=now_ms)


def _triggered(order: PaperOrder, mark: Decimal, *, long: bool) -> bool:
    if order.trigger is None:
        return False
    stop = order.order_type in _STOP_TYPES or order.leg == "sl"
    if long:
        return mark <= order.trigger if stop else mark >= order.trigger
    return mark >= order.trigger if stop else mark <= order.trigger


def _priority(order: PaperOrder) -> int:
    if order.order_type in _STOP_TYPES or order.leg == "sl":
        return 0
    if order.leg == "tp1":
        return 1
    return 2


def process_paper_triggers(
    conn: sqlite3.Connection,
    *,
    account_fp: str,
    symbols: tuple[str, ...],
    now_ms: int,
    quote_fn: QuoteFn,
) -> None:
    """Fire resting simulated orders from one public mark per symbol. Quote is read first."""
    max_age = int(read_inert(conn, "quick_quote_max_age_rest_ms"))
    pending: list[tuple[str, Decimal, int | None]] = []
    for symbol in symbols:
        quote = quote_fn(symbol)
        if quote is None:
            continue
        mark = getattr(quote, "mark", None)
        named = str(getattr(quote, "symbol", "") or "")
        source = getattr(quote, "source_ts_ms", None)
        if named.upper() != symbol.upper():
            continue
        if not isinstance(mark, Decimal) or not mark.is_finite() or mark <= 0:
            continue
        if type(source) is not int:
            continue
        if now_ms - source > max_age:
            continue
        pending.append((symbol.upper(), mark, source))
    for symbol, mark, source in pending:
        _fire_symbol(conn, account_fp=account_fp, symbol=symbol, mark=mark, source_ts=source, now_ms=now_ms)


def _fire_symbol(
    conn: sqlite3.Connection,
    *,
    account_fp: str,
    symbol: str,
    mark: Decimal,
    source_ts: int | None,
    now_ms: int,
) -> None:
    intent = conn.execute(
        """
        SELECT intent_id FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND symbol=?
        ORDER BY updated_at_ms DESC LIMIT 1
        """,
        (PAPER_VENUE, account_fp, symbol),
    ).fetchone()
    if intent is None or not is_simulated_trade(conn, str(intent["intent_id"])):
        return
    intent_id = str(intent["intent_id"])
    while True:
        residual = signed_residual(conn, account_fp=account_fp, symbol=symbol)
        if residual == 0:
            return
        long = residual > 0
        live = [
            order
            for order in journal_orders(conn, account_fp=account_fp, symbol=symbol).values()
            if order.kind == "algo" and order.status in _LIVE and order.intent_id == intent_id
        ]
        live.sort(key=_priority)
        chosen: PaperOrder | None = None
        for order in live:
            if source_ts is not None and source_ts < order.placed_ms:
                continue
            if _triggered(order, mark, long=long):
                chosen = order
                break
        if chosen is None:
            return
        with transaction(conn):
            current = journal_orders(conn, account_fp=account_fp, symbol=symbol).get(
                ("algo", chosen.exchange_id)
            )
            if current is None or current.status not in _LIVE:
                continue
            residual = signed_residual(conn, account_fp=account_fp, symbol=symbol)
            if residual == 0:
                return
            qty = min(current.qty, abs(residual))
            if qty <= 0:
                return
            side = "SELL" if residual > 0 else "BUY"
            child_id = _next_order_id(conn, account_fp, symbol)
            child_client = f"{current.client_id}-x"[:36]
            attached = attach_ref_in_tx(
                conn,
                venue=PAPER_VENUE,
                account_fp=account_fp,
                symbol=symbol,
                kind="regular",
                exchange_id=child_id,
                attempt_id=current.attempt_id,
                intent_id=intent_id,
                role="algo_child",
                now_ms=now_ms,
                parent_exchange_id=current.exchange_id,
            )
            if attached != "ok":
                raise PaperVenueError("order_ref")
            _fill_exit(
                conn,
                account_fp=account_fp,
                intent_id=intent_id,
                symbol=symbol,
                attempt_id=current.attempt_id,
                leg=current.leg,
                order_id=child_id,
                side=side,
                qty=qty,
                mark=mark,
                now_ms=now_ms,
            )
            _append_order(
                conn,
                intent_id=intent_id,
                attempt_id=current.attempt_id,
                symbol=symbol,
                account_fp=account_fp,
                now_ms=now_ms,
                detail={
                    "kind": "algo",
                    "exchange_id": current.exchange_id,
                    "client_id": current.client_id,
                    "leg": current.leg,
                    "order_type": current.order_type,
                    "side": current.side,
                    "qty": format(current.qty, "f"),
                    "trigger": None if current.trigger is None else format(current.trigger, "f"),
                    "status": "FINISHED",
                    "placed_ms": current.placed_ms,
                    "actualOrderId": child_id,
                    "executed_qty": format(qty, "f"),
                },
            )
            _append_order(
                conn,
                intent_id=intent_id,
                attempt_id=current.attempt_id,
                symbol=symbol,
                account_fp=account_fp,
                now_ms=now_ms,
                detail={
                    "kind": "regular",
                    "exchange_id": child_id,
                    "client_id": child_client,
                    "leg": current.leg,
                    "order_type": "MARKET",
                    "side": side,
                    "qty": format(qty, "f"),
                    "status": "FILLED",
                    "executed_qty": format(qty, "f"),
                    "placed_ms": now_ms,
                },
            )
