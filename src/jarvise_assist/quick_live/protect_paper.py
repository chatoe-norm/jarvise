"""Production dry-run checkpoint (spec §4.2 ``dryrun``). No key, no network, no signed adapter.

A stamped paper trade (venue ``paper``, an ``assist_quick_intent`` row, its
identity stamp and its preview) is checked the same way a live one is: the
ordinary fresh checkpoint (``protect_core.take_checkpoint``), the pure coverage
decision (``guard_core.decide``), and the restore path (``protect_restore``).
The only difference is where the facts come from and where a write ends:

* ``PaperReads`` serves every read from the database: the position is the bot
  quantity the ledger proves for the paper intent, the open algo orders are the
  stored paper stops, trades and open orders are empty. The mark and the lot
  filters are injected read sources; with none, a read fails and the
  checkpoint is incomplete (fail closed), it is never guessed.
* The writer is ``PaperAdapter``. It refuses every signed write, so a stop the
  restore would send becomes ``dry_run``: the stop is stored as one
  ``paper_stop`` event and read back through ``PaperReads`` to verify it exactly
  as a live stop is verified (``protect_restore._verify_state``). The next
  checkpoint then finds that stored stop covering and writes nothing.

``run_dryrun_checkpoint`` refuses anything but a ``paper`` venue on a ``paper``
route with a ``PaperAdapter`` writer. It constructs no signed adapter and imports none.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.futures import (
    EXCHANGE_INFO_PATH,
    FAPI_BASE,
    PREMIUM_INDEX_PATH,
    FuturesPosition,
    SymbolFilters,
)
from jarvise_assist.quick_live.client import PaperAdapter
from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.paper_sim import confirmed_preview, is_simulated_trade
from jarvise_assist.quick_live.paper_venue import (
    average_entry,
    open_journal_algos,
    open_journal_regulars,
    query_journal_order,
)
from jarvise_assist.quick_live.protect_core import ProtectCtx, emit, stored_intent_state, unwrap_writer
from jarvise_assist.quick_live.protect_gate import ROUTE_PAPER
from jarvise_assist.quick_live.quote import read_inert
from jarvise_assist.quick_live.repo import append_event_in_tx
from jarvise_assist.quick_live.transport import QuickReadError
from jarvise_ingest.db import transaction
from jarvise_ingest.http import get_json

logger = logging.getLogger(__name__)

PAPER_VENUE = "paper"
PAPER_STOP_KIND = "paper_stop"

MarkSource = Callable[[str], Decimal | None]
LastSource = Callable[[str], Decimal | None]
FiltersSource = Callable[[str], SymbolFilters | None]
ClockMs = Callable[[], int]


@dataclass(frozen=True)
class PublicPaperQuote:
    """Public premium-index mark plus independent last, with source and observation times."""

    symbol: str
    mark: Decimal
    last: Decimal | None
    source_ts_ms: int | None
    observed_ts_ms: int


@dataclass(frozen=True)
class PaperResult:
    """``status``: the restore status (``covered``, ``dry_run`` ...) or a refusal token."""

    status: str
    detail: str = ""


def store_paper_stop(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    symbol: str,
    side: str,
    qty: Decimal,
    trigger: Decimal,
    client_id: str,
    now_ms: int,
) -> bool:
    """Store one simulated stop as an event row. True when new, False when this id is stored.

    Append-only and idempotent by client id. Sends nothing.
    """
    if _stored_stops(conn, intent_id, symbol, client_id=client_id):
        return False
    detail: dict[str, object] = {
        "client_id": client_id,
        "side": side,
        "qty": str(qty),
        "trigger": str(trigger),
    }
    with transaction(conn):
        append_event_in_tx(
            conn,
            kind=PAPER_STOP_KIND,
            now_ms=now_ms,
            venue=PAPER_VENUE,
            symbol=symbol,
            intent_id=intent_id,
            detail=detail,
        )
    return True


def _stored_stops(
    conn: sqlite3.Connection, intent_id: str, symbol: str, *, client_id: str | None = None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, detail_json FROM assist_quick_event
        WHERE kind=? AND venue=? AND symbol=? AND intent_id=?
        ORDER BY id
        """,
        (PAPER_STOP_KIND, PAPER_VENUE, symbol, intent_id),
    ).fetchall()
    found: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict) or type(detail.get("client_id")) is not str:
            continue
        if client_id is not None and detail["client_id"] != client_id:
            continue
        found.append({**detail, "symbol": symbol, "event_id": row["id"]})
    return found


class PaperReads:
    """Dry-run reads for one paper account, from the database. Read-only.

    One object serves both the ``PaperAdapter`` read surface and the guard
    reader surface (``timeout_s`` is accepted and ignored: nothing here waits).
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        account_fp: str,
        *,
        mark_source: MarkSource | None = None,
        filters_source: FiltersSource | None = None,
        clock_ms: ClockMs,
        last_source: LastSource | None = None,
    ) -> None:
        self._conn = conn
        self._fp = account_fp
        self._mark_source = mark_source
        self._last_source = last_source
        self._filters_source = filters_source
        self._clock_ms = clock_ms

    # -- the stamped paper trade ---------------------------------------------
    def _intent(self, symbol: str | None) -> tuple[str, str] | None:
        """``(intent_id, state)`` of the open paper intent on ``symbol``, or None."""
        if symbol is None:
            raise QuickReadError("paper symbol required")
        found, state = stored_intent_state(self._conn, PAPER_VENUE, self._fp, symbol)
        if found is None or state is None:
            return None
        return found, state

    def _stamp_ms(self, intent_id: str) -> int:
        row = self._conn.execute(
            "SELECT stamped_at_ms FROM assist_quick_identity WHERE intent_id=? AND venue=?",
            (intent_id, PAPER_VENUE),
        ).fetchone()
        if row is None:
            raise QuickReadError("paper trade is not stamped")
        return int(row["stamped_at_ms"])

    def _preview(self, intent_id: str) -> dict[str, Any]:
        found = confirmed_preview(self._conn, intent_id)
        return found if isinstance(found, dict) else {}

    # -- guard reader surface ------------------------------------------------
    def server_time_ms(self) -> int:
        return self._clock_ms()

    def mark_price(self, symbol: str) -> Decimal:
        stamped = None
        try:
            stamped = self._intent(symbol)
        except QuickReadError:
            stamped = None
        if stamped is not None and is_simulated_trade(self._conn, stamped[0]):
            quote = public_paper_quote(symbol, clock_ms=self._clock_ms)
            if quote is None or quote.source_ts_ms is None:
                raise QuickReadError("paper mark unavailable")
            max_age = int(read_inert(self._conn, "quick_quote_max_age_rest_ms"))
            if self._clock_ms() - quote.source_ts_ms > max_age or quote.source_ts_ms > self._clock_ms():
                raise QuickReadError("paper mark stale")
            return quote.mark
        mark = self._mark_source(symbol) if self._mark_source is not None else None
        if mark is None or not mark.is_finite() or mark <= 0:
            raise QuickReadError("paper mark unavailable")
        return mark

    def last_price(self, symbol: str, *, timeout_s: int = 3) -> Decimal | None:
        del timeout_s
        if self._last_source is None:
            return self.mark_price(symbol)
        last = self._last_source(symbol)
        if last is None or not last.is_finite() or last <= 0:
            return None
        return last

    def position_risk(
        self, *, symbol: str | None = None, timeout_s: int = 3, strict: bool = False
    ) -> list[FuturesPosition]:
        del timeout_s, strict
        stamped = self._intent(symbol)
        if stamped is None or symbol is None:
            return []
        intent_id, _state = stamped
        stamp_ms = self._stamp_ms(intent_id)
        view = project(self._conn, PAPER_VENUE, self._fp, now_ms=self._clock_ms())
        signed = view.open_qty(symbol)
        if signed == 0:
            return []
        mark = self.mark_price(symbol)
        if is_simulated_trade(self._conn, intent_id):
            filled = average_entry(self._conn, account_fp=self._fp, symbol=symbol, intent_id=intent_id)
            entry = filled if filled is not None else mark
        else:
            entry = _decimal(self._preview(intent_id).get("entry")) or mark
        return [FuturesPosition(symbol, "BOTH", signed, entry, mark, update_time_ms=stamp_ms)]

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del strict, timeout_s
        stamped = self._intent(symbol)
        if stamped is None or symbol is None or not is_simulated_trade(self._conn, stamped[0]):
            return []
        return open_journal_regulars(self._conn, account_fp=self._fp, symbol=symbol)

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del strict, timeout_s
        stamped = self._intent(symbol)
        if stamped is None or symbol is None:
            return []
        if is_simulated_trade(self._conn, stamped[0]):
            return open_journal_algos(self._conn, account_fp=self._fp, symbol=symbol)
        return [_algo_row(item) for item in _stored_stops(self._conn, stamped[0], symbol)]

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del timeout_s
        rows = self._conn.execute(
            """
            SELECT trade_id, order_id, qty_signed, price, realized_pnl, commission,
                   commission_asset, event_ts_ms
            FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND symbol=?
            ORDER BY trade_id
            """,
            (PAPER_VENUE, self._fp, symbol.upper()),
        ).fetchall()
        found: list[dict[str, Any]] = []
        for row in rows:
            trade_id = int(row["trade_id"])
            if from_id is not None and trade_id < from_id:
                continue
            found.append(
                {
                    "id": trade_id,
                    "symbol": symbol.upper(),
                    "qty": str(row["qty_signed"]),
                    "orderId": str(row["order_id"]),
                    "price": str(row["price"]),
                    "realizedPnl": str(row["realized_pnl"] or "0"),
                    "commission": str(row["commission"] or "0"),
                    "commissionAsset": str(row["commission_asset"] or "USDT"),
                    "time": int(row["event_ts_ms"] or 0),
                }
            )
            if limit is not None and len(found) >= limit:
                break
        return found

    def query_order(
        self,
        *,
        symbol: str,
        orig_client_order_id: str | None = None,
        order_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        del timeout_s
        stamped = self._intent(symbol)
        if stamped is None or not is_simulated_trade(self._conn, stamped[0]):
            return None
        return query_journal_order(
            self._conn,
            account_fp=self._fp,
            symbol=symbol,
            algo=False,
            client_id=orig_client_order_id,
            exchange_id=None if order_id is None else str(order_id),
        )

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        del timeout_s
        stamped = self._intent(symbol)
        if stamped is not None and is_simulated_trade(self._conn, stamped[0]):
            return query_journal_order(
                self._conn,
                account_fp=self._fp,
                symbol=symbol,
                algo=True,
                client_id=client_algo_id,
                exchange_id=None if algo_id is None else str(algo_id),
            )
        for row in self.open_algo_orders(symbol=symbol):
            if client_algo_id is not None and row["clientAlgoId"] == client_algo_id:
                return row
            if algo_id is not None and str(row.get("algoId") or "") == str(algo_id):
                return row
        return None

    def close(self) -> None:
        return None

    # -- PaperAdapter read surface -------------------------------------------
    def query_order_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        found = self.query_order(symbol=symbol, orig_client_order_id=client_id)
        if found is None:
            raise QuickReadError("paper has no regular orders")
        return found

    def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        found = self.query_algo_order(symbol=symbol, client_algo_id=client_id)
        if found is None:
            raise QuickReadError("paper stop not found")
        return found

    def public_read(
        self,
        path: str,
        pairs: Any = (),
        *,
        timeout_s: int | None = None,
    ) -> Any:
        del timeout_s
        if path not in {PREMIUM_INDEX_PATH, "/fapi/v1/klines"}:
            raise QuickReadError("paper public path refused")
        params = {str(key): str(value) for key, value in pairs}
        body = get_json(
            f"{FAPI_BASE}{path}",
            params=params,
            timeout=3,
            retries=0,
            provider="quick_paper_public",
        )
        if body is None:
            raise QuickReadError("paper public read failed")
        return body

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        found = self._filters_source(symbol) if self._filters_source is not None else None
        if found is None:
            raise QuickReadError("paper filters unavailable")
        return found

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        raise QuickReadError("paper has no wallet")


def _algo_row(item: dict[str, Any]) -> dict[str, Any]:
    """A stored paper stop in the shape the venue's open-algo read has."""
    return {
        "clientAlgoId": str(item["client_id"]),
        "symbol": item["symbol"],
        "algoId": str(item["event_id"]),
        "orderType": "STOP_MARKET",
        "side": str(item.get("side", "")),
        "reduceOnly": True,
        "closePosition": False,
        "quantity": str(item.get("qty", "")),
        "triggerPrice": str(item.get("trigger", "")),
        "workingType": "MARK_PRICE",
        "algoStatus": "NEW",
    }


def _decimal(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number <= 0:
        return None
    return number


def public_paper_quote(symbol: str, *, clock_ms: ClockMs | None = None) -> PublicPaperQuote | None:
    """Read mark, independent last, and premium-index time from public endpoints."""
    import time

    observed = clock_ms() if clock_ms is not None else int(time.time() * 1000)
    body = get_json(
        f"{FAPI_BASE}{PREMIUM_INDEX_PATH}",
        params={"symbol": symbol},
        timeout=3,
        retries=0,
        provider="quick_paper_mark",
    )
    if not isinstance(body, dict):
        return None
    named = body.get("symbol")
    if named is not None and str(named).upper() != symbol.upper():
        return None
    mark = _decimal(body.get("markPrice"))
    if mark is None:
        return None
    source = body.get("time")
    source_ts = int(source) if type(source) is int else None
    last_body = get_json(
        f"{FAPI_BASE}/fapi/v1/ticker/price",
        params={"symbol": symbol},
        timeout=3,
        retries=0,
        provider="quick_paper_last",
    )
    last = None
    if isinstance(last_body, dict):
        last_named = last_body.get("symbol")
        if last_named is None or str(last_named).upper() == symbol.upper():
            last = _decimal(last_body.get("price"))
    return PublicPaperQuote(symbol.upper(), mark, last, source_ts, observed)


def public_paper_mark(symbol: str) -> Decimal | None:
    """Read the paper reference price from the public premium-index endpoint."""
    body = get_json(
        f"{FAPI_BASE}{PREMIUM_INDEX_PATH}",
        params={"symbol": symbol},
        timeout=3,
        retries=0,
        provider="quick_paper_mark",
    )
    if not isinstance(body, dict):
        return None
    named = body.get("symbol")
    if named is not None and str(named).upper() != symbol.upper():
        return None
    return _decimal(body.get("markPrice"))


def public_paper_filters(symbol: str) -> SymbolFilters | None:
    """Use the venue's public market filters for paper sizing."""
    from jarvise_assist.quick_live.transport import parse_exchange_info

    body = get_json(
        f"{FAPI_BASE}{EXCHANGE_INFO_PATH}",
        timeout=3,
        retries=0,
        provider="quick_paper_exchange_info",
    )
    if not isinstance(body, dict):
        return None
    limits = parse_exchange_info(body).symbols.get(symbol)
    if limits is None:
        return None
    return SymbolFilters(
        tick_size=limits.tick_size,
        step_size=limits.step_size,
        min_qty=limits.min_qty,
        min_notional=limits.min_notional,
    )


def paper_reads_from_db(
    *,
    mark_source: MarkSource | None = None,
    filters_source: FiltersSource | None = None,
    clock_ms: ClockMs | None = None,
) -> Callable[[sqlite3.Connection, str], PaperReads]:
    """The ``paper_reads`` argument of ``ProtectHooks``: ``(conn, account_fp) -> PaperReads``.

    ``mark_source`` and ``filters_source`` are the read-only market inputs. With
    none, reads that need them raise and the checkpoint is incomplete.
    """
    import time

    tick: ClockMs = clock_ms if clock_ms is not None else (lambda: int(time.time() * 1000))

    def build(conn: sqlite3.Connection, account_fp: str) -> PaperReads:
        return PaperReads(
            conn, account_fp, mark_source=mark_source, filters_source=filters_source, clock_ms=tick
        )

    return build


def run_dryrun_checkpoint(ctx: ProtectCtx) -> PaperResult:
    """One dry-run checkpoint for a stamped paper trade, through the verified stored paper stop.

    Refuses (writes nothing, builds nothing) unless the context is a paper
    venue, on the paper route, with a ``PaperAdapter`` writer. Then it runs the
    restore path: ``covered`` when the stored paper stop covers the proven bot
    quantity; ``dry_run`` when none does (the stop is stored and read back, the
    detail says ``verified``); anything else is the restore's own refusal.
    """
    if ctx.venue != PAPER_VENUE:
        return PaperResult("venue", ctx.venue)
    if ctx.route.kind != ROUTE_PAPER or not ctx.route.allowed:
        return PaperResult("route", ctx.route.reason)
    if not isinstance(unwrap_writer(ctx.writer), PaperAdapter):
        return PaperResult("paper_needs_paper_adapter")
    from jarvise_assist.quick_live.protect_restore import restore_stop

    result = restore_stop(ctx)
    emit(ctx, "protect_paper", "checkpoint", status=result.status, detail=result.detail)
    return PaperResult(result.status, result.detail)


__all__ = [
    "PAPER_STOP_KIND",
    "PaperReads",
    "PaperResult",
    "PublicPaperQuote",
    "paper_reads_from_db",
    "public_paper_mark",
    "public_paper_quote",
    "run_dryrun_checkpoint",
    "store_paper_stop",
]
