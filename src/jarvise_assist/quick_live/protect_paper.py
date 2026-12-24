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
from jarvise_assist.quick_live.protect_core import ProtectCtx, emit, stored_intent_state, unwrap_writer
from jarvise_assist.quick_live.protect_gate import ROUTE_PAPER
from jarvise_assist.quick_live.repo import append_event_in_tx
from jarvise_assist.quick_live.transport import QuickReadError
from jarvise_ingest.db import transaction
from jarvise_ingest.http import get_json

logger = logging.getLogger(__name__)

PAPER_VENUE = "paper"
PAPER_STOP_KIND = "paper_stop"

MarkSource = Callable[[str], Decimal | None]
FiltersSource = Callable[[str], SymbolFilters | None]
ClockMs = Callable[[], int]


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
    ) -> None:
        self._conn = conn
        self._fp = account_fp
        self._mark_source = mark_source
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
        row = self._conn.execute(
            "SELECT preview_json FROM assist_exec_intent WHERE id=?", (intent_id,)
        ).fetchone()
        if row is None or row["preview_json"] is None:
            return {}
        try:
            body = json.loads(str(row["preview_json"]))
        except json.JSONDecodeError:
            return {}
        return body if isinstance(body, dict) else {}

    # -- guard reader surface ------------------------------------------------
    def server_time_ms(self) -> int:
        return self._clock_ms()

    def mark_price(self, symbol: str) -> Decimal:
        mark = self._mark_source(symbol) if self._mark_source is not None else None
        if mark is None or not mark.is_finite() or mark <= 0:
            raise QuickReadError("paper mark unavailable")
        return mark

    def last_price(self, symbol: str, *, timeout_s: int = 3) -> Decimal | None:
        del timeout_s
        return self.mark_price(symbol)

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
        qty = view.open_qty(symbol)
        if qty <= 0:
            return []
        side = "long"
        for item in view.intents:
            if item.symbol.upper() == symbol.upper() and item.phase != "FLAT":
                side = item.side
                break
        mark = self.mark_price(symbol)
        entry = _decimal(self._preview(intent_id).get("entry")) or mark
        amount = qty if side == "long" else -qty
        return [FuturesPosition(symbol, "BOTH", amount, entry, mark, update_time_ms=stamp_ms)]

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del symbol, strict, timeout_s
        return []

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del strict, timeout_s
        stamped = self._intent(symbol)
        if stamped is None or symbol is None:
            return []
        return [_algo_row(item) for item in _stored_stops(self._conn, stamped[0], symbol)]

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del symbol, from_id, limit, timeout_s
        return []

    def query_order(
        self,
        *,
        symbol: str,
        orig_client_order_id: str | None = None,
        order_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        del symbol, orig_client_order_id, order_id, timeout_s
        return None

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        del timeout_s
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
        del symbol, client_id
        raise QuickReadError("paper has no regular orders")

    def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
        found = self.query_algo_order(symbol=symbol, client_algo_id=client_id)
        if found is None:
            raise QuickReadError("paper stop not found")
        return found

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


def public_paper_mark(symbol: str) -> Decimal | None:
    """Read the paper reference price from the public premium-index endpoint."""
    body = get_json(
        f"{FAPI_BASE}{PREMIUM_INDEX_PATH}",
        params={"symbol": symbol},
        timeout=3,
        retries=0,
        provider="quick_paper_mark",
    )
    return _decimal(body.get("markPrice")) if isinstance(body, dict) else None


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
    "paper_reads_from_db",
    "run_dryrun_checkpoint",
    "store_paper_stop",
]
