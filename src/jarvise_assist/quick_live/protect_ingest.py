"""Guard-scoped checkpoint read and ledger ingest (spec §3.5.1, §3.5.3, §3.5.9).

``ledger.ingest_fills`` is the regular reconciliation path. It gathers every
tracked symbol, reads ``openOrders``/``openAlgoOrders``/``positionRisk`` for the
whole account, reads account figures, walks extra trade pages, queries algo
parents and attempts over the network and retries. A protective re-read may not
do that. This module is the guard's own entry point. It changes nothing in the
regular path; it reuses its fold and ownership transaction (``_run_facts`` over
one ``BoundRead``) unchanged.

One checkpoint is two steps:

1. ``read_symbol`` (network, no transaction). Only the ``ScopedReader`` surface
   is reachable: ``positionRisk(symbol)``, ``openOrders(symbol, strict)``,
   ``openAlgoOrders(symbol, strict)`` and the exchange clock, all under ONE
   budget (``quick_guard_symbol_budget_s``, each read capped by
   ``quick_guard_read_timeout_s``); then ``userTrades(symbol, fromId)`` for at
   most ``quick_trades_max_pages`` sequential pages of ``quick_trades_page_limit``
   rows under their own page budget. No account-wide read, no account figures,
   no funds, no income, no per-attempt or per-parent query.
2. ``ingest_symbol_read`` (database only). Identity resolves from the local
   attempt and order-ref tables plus the ids seen in the book just read; the
   observed trades and ids go through ``reconcile_symbol_in_tx``; the watermark
   tuple and the generation anchor read before the network must be unchanged
   inside the transaction, or nothing is written.

Concurrency. The guard reader and its transport are bound to the creating
thread (``_BoundReader``), so one reader is never shared. With a
``protect_reads.ReadFan`` only the position and both order books run at the
same time, each on a reader its own thread built, under the one symbol budget;
every ``userTrades`` page is then read serially on the caller's reader, after
the fan returns. Without a fan (tests, in-memory databases) the reads are serial on the
caller's reader. Either way any failed or missed read fails the whole read.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Protocol

from jarvise_assist.quick_live.ledger import (
    _ALGO_LEGS,
    BoundRead,
    LedgerIoError,
    LedgerResult,
    LedgerSettings,
    _apply_lookup,
    _generation_floors,
    _last_known,
    _ledger_tx,
    _marks_moved,
    _parse_trade,
    _position_amt,
    _position_side,
    _PositionExcessPending,
    _read_from_id,
    _rollback_quietly,
    _run_facts,
    _Snap,
    _store_reduction_deferral,
    _Trade,
    _watermark_tuple,
    _WatermarkConflict,
    resolve_ledger_settings,
)
from jarvise_assist.quick_live.order_answer import LIVE, validate_answer, validated_rows

logger = logging.getLogger(__name__)

_MS_PER_S = 1000
_BOTH = "BOTH"
# Ingest reason for a concurrent read whose trade page lags its position. The
# checkpoint reason is ``ledger_`` + this; it is a wait, never an ambiguity.
POSITION_EXCESS_PENDING = "position_excess_pending"
_READ_SAVEPOINT = "quick_symbol_read"

Marks = tuple[tuple[str, int | None, int | None, int | None], ...]


class ScopeSettings(Protocol):
    """The four registry numbers the guard-scoped read uses."""

    @property
    def symbol_budget_s(self) -> int: ...

    @property
    def read_timeout_s(self) -> int: ...

    @property
    def trades_max_pages(self) -> int: ...

    @property
    def trades_page_limit(self) -> int: ...


class Budget:
    """A deadline measured on an injected clock. ``timeout`` is whole seconds, at least one."""

    def __init__(self, clock: Callable[[], int], total_ms: int, read_timeout_s: int) -> None:
        self._clock = clock
        self._start = clock()
        self._total_ms = total_ms
        self._cap = read_timeout_s

    def timeout(self) -> int | None:
        """Seconds for the next read, or None when the budget is spent."""
        left = self._total_ms - (self._clock() - self._start)
        if left <= 0:
            return None
        return max(1, min(self._cap, left // _MS_PER_S))


class ScopedReader:
    """The only reader surface a guard checkpoint may use, bound to one symbol.

    There is no ``income``, ``position_risk_u``, wallet or equity method here, and
    no way to pass ``symbol=None``. Reaching the account-wide reads from a
    guard checkpoint is therefore a missing attribute, not a convention.
    """

    def __init__(self, reader: Any, symbol: str) -> None:
        self._reader = reader
        self.symbol = symbol

    def worker(self, reader: Any) -> ScopedReader:
        wrap = getattr(self._reader, "_count_worker", None)
        return ScopedReader(wrap(reader) if wrap else reader, self.symbol)

    def server_time_ms(self) -> Any:
        return self._reader.server_time_ms()

    def position_risk(self, timeout_s: int) -> Any:
        return self._reader.position_risk(symbol=self.symbol, timeout_s=timeout_s)

    def open_orders(self, timeout_s: int) -> Any:
        return self._reader.open_orders(symbol=self.symbol, strict=True, timeout_s=timeout_s)

    def open_algo_orders(self, timeout_s: int) -> Any:
        return self._reader.open_algo_orders(symbol=self.symbol, strict=True, timeout_s=timeout_s)

    def user_trades(self, from_id: int | None, limit: int, timeout_s: int) -> Any:
        return self._reader.user_trades(symbol=self.symbol, from_id=from_id, limit=limit, timeout_s=timeout_s)

    def last_price(self, timeout_s: int) -> Any:
        return self._reader.last_price(self.symbol, timeout_s=timeout_s)


def strict_rows(
    method: Callable[..., Any], *, symbol: str, timeout_s: int | None
) -> tuple[list[dict[str, Any]] | None, bool]:
    """``(rows, True)`` only for a well-formed list of order dicts, else ``(None, False)``.

    ``openOrders`` and ``openAlgoOrders`` are asked with ``strict=True``. A
    transport error, a refusal, a timeout, a malformed body or a row that is not
    an object is "not read". Only a real empty list is an authoritative empty
    book. Nothing here defaults a failure to ``[]``.
    """
    if timeout_s is None:
        return None, False
    try:
        rows = method(symbol=symbol, strict=True, timeout_s=timeout_s)
    except Exception as exc:  # every read failure is "no proof", whatever its class
        logger.warning("quick strict read failed: %s", type(exc).__name__)
        return None, False
    if type(rows) is not list or any(not isinstance(row, dict) for row in rows):
        return None, False
    return rows, True


@dataclass(frozen=True)
class SymbolRead:
    """Everything one guard checkpoint observed for one symbol. No database state changed yet."""

    symbol: str
    server_ms: int
    positions: tuple[Any, ...]
    orders: tuple[dict[str, Any], ...]
    algos: tuple[dict[str, Any], ...]
    trades: tuple[_Trade, ...]
    pages: int
    last_known: int
    marks: Marks
    floor: int | None
    scoped: ScopedReader
    wave: Budget
    concurrent: bool = False


def _partial(
    symbol: str,
    reason: str,
    positions: Any,
    detail: str = "",
    orders: list[dict[str, Any]] | None = None,
    algos: list[dict[str, Any]] | None = None,
) -> LedgerResult:
    """Keep valid parts of a failed read for sightings and stop cleanup only."""
    from jarvise_assist.quick_live.guard import _position_fields

    qty, side = None, None
    if isinstance(positions, list):
        own = [row for row in positions if str(getattr(row, "symbol", "")).upper() == symbol]
        if all(_position_side(row) == _BOTH for row in own):
            try:
                _, qty, side, _ = _position_fields(own)
            except (ArithmeticError, TypeError, ValueError):
                pass
    return LedgerResult(
        False,
        reason,
        detail=detail,
        observed_qty=qty,
        observed_side=side,
        orders=None if orders is None else tuple(orders),
        algos=None if algos is None else tuple(algos),
    )


def _attempt(call: Callable[[], Any]) -> tuple[Any, bool]:
    try:
        return call(), True
    except Exception as exc:  # a failed read is no proof, whatever raised it
        logger.warning("quick guard read failed: %s", type(exc).__name__)
        return None, False


def read_symbol(
    conn: sqlite3.Connection,
    reader: Any,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: ScopeSettings,
    ledger_settings: LedgerSettings,
    clock: Callable[[], int],
    now_ms: int,
    fan: Any = None,
) -> SymbolRead | LedgerResult:
    """Read one symbol for a checkpoint. Failure is a ``LedgerResult(False, reason)``.

    Reasons: ``read_budget`` (the symbol budget ran out), ``read_failed`` (the
    position, a book or the clock could not be read, or a body was malformed),
    ``hedge`` (a position row is not one-way), ``trade_budget``,
    ``trade_read_failed``, ``trade`` (a malformed trade row) and
    ``trades_truncated`` (the page cap ended on a full page). None of them writes.

    ``fan`` is a ``protect_reads.ReadFan``. With it, ``positionRisk``,
    ``openOrders`` and ``openAlgoOrders`` run at the same time on their own
    thread-owned readers (the clock read runs on this thread meanwhile); all
    ``userTrades`` pages are then read serially on ``reader``. Any failed or
    missed read fails the whole read. With no fan the reads are serial, on
    ``reader``, exactly as before.
    """
    symbol = symbol.strip().upper()
    marks = _watermark_tuple(conn, venue, account_fp, symbol)
    floors = _generation_floors(conn, venue, account_fp, (symbol,), ledger_settings, now_ms=now_ms)
    floor = floors.get(symbol)
    last_known = _last_known(marks)
    # A stored cursor is the next read. With no cursor yet, a live generation
    # starts from its own first trade id, never from a guessed zero.
    from_id = floor if (last_known == 0 and floor is not None) else _read_from_id(last_known, None)
    scoped = ScopedReader(reader, symbol)
    wave = Budget(clock, settings.symbol_budget_s * _MS_PER_S, settings.read_timeout_s)

    timeout = wave.timeout()
    if timeout is None:
        return LedgerResult(False, "read_budget")
    orders: list[dict[str, Any]] | None = None
    algos: list[dict[str, Any]] | None = None
    if fan is not None:
        fanned = _read_base_concurrent(fan, scoped, symbol, settings, wave, timeout)
        if isinstance(fanned, LedgerResult):
            return fanned
        server, positions, orders, algos = fanned
    else:
        server, ok = _attempt(scoped.server_time_ms)
        if not ok or type(server) is not int or server <= 0:
            return LedgerResult(False, "read_failed", detail="clock")
        timeout = wave.timeout()
        if timeout is None:
            return LedgerResult(False, "read_budget")
        position_secs: int = timeout
        positions, ok = _attempt(lambda: scoped.position_risk(position_secs))
        if not ok or type(positions) is not list:
            return LedgerResult(False, "read_failed", detail="position")
        timeout = wave.timeout()
        if timeout is None:
            return _partial(symbol, "read_budget", positions, orders=orders, algos=algos)
        orders, orders_ok = strict_rows(
            lambda **kw: scoped.open_orders(kw["timeout_s"]), symbol=symbol, timeout_s=timeout
        )
        if not orders_ok:
            return _partial(symbol, "read_failed", positions, "open_orders")
        timeout = wave.timeout()
        if timeout is None:
            return _partial(symbol, "read_budget", positions, orders=orders, algos=algos)
        algos, algos_ok = strict_rows(
            lambda **kw: scoped.open_algo_orders(kw["timeout_s"]), symbol=symbol, timeout_s=timeout
        )
        if not algos_ok:
            return _partial(symbol, "read_failed", positions, "open_algo_orders", orders)
        if wave.timeout() is None:
            return _partial(symbol, "read_budget", positions, orders=orders, algos=algos)

    own: list[Any] = []
    for row in positions:
        if str(getattr(row, "symbol", "")).upper() != symbol:
            continue  # a row for another symbol is not evidence about this one
        if _position_side(row) != _BOTH:
            return LedgerResult(False, "hedge")
        own.append(row)

    pages_budget = Budget(
        clock, settings.trades_max_pages * settings.read_timeout_s * _MS_PER_S, settings.read_timeout_s
    )
    walked = _walk_pages(scoped, symbol, from_id, settings, pages_budget)
    if isinstance(walked, LedgerResult):
        # The position and both books were read before the trade pages failed.
        # Keep what was observed: a zero position still owes cleanup (O2).
        partial = _partial(symbol, walked.reason, own, walked.detail, orders, algos)
        return replace(
            walked,
            observed_qty=partial.observed_qty,
            observed_side=partial.observed_side,
            orders=partial.orders,
            algos=partial.algos,
        )
    trades, pages = walked
    return SymbolRead(
        symbol=symbol,
        server_ms=server,
        positions=tuple(own),
        orders=validated_rows(tuple(orders or ()), symbol, algo=False),
        algos=validated_rows(tuple(algos or ()), symbol, algo=True),
        trades=trades,
        pages=pages,
        last_known=last_known,
        marks=marks,
        floor=floor,
        scoped=scoped,
        wave=wave,
        concurrent=fan is not None,
    )


def _read_base_concurrent(
    fan: Any,
    scoped: ScopedReader,
    symbol: str,
    settings: ScopeSettings,
    wave: Budget,
    timeout: int,
) -> tuple[int, list[Any], list[dict[str, Any]], list[dict[str, Any]]] | LedgerResult:
    """Clock (this thread) plus the three base reads (own threads), one wave.

    The three reads are ``positionRisk``, ``openOrders`` and ``openAlgoOrders``.

    Returns ``(server_ms, positions, orders, algos)`` or the failure. The fan
    owns its threads; ``scoped`` is only used for the clock, on this thread's
    reader. No ``userTrades`` page is read here: every page is read serially by
    the caller after the fan returns.
    """

    def positions_job(reader: Any) -> Any:
        return scoped.worker(reader).position_risk(timeout)

    def orders_job(reader: Any) -> Any:
        inner = scoped.worker(reader)
        return strict_rows(lambda **kw: inner.open_orders(kw["timeout_s"]), symbol=symbol, timeout_s=timeout)

    def algos_job(reader: Any) -> Any:
        inner = scoped.worker(reader)
        return strict_rows(
            lambda **kw: inner.open_algo_orders(kw["timeout_s"]), symbol=symbol, timeout_s=timeout
        )

    results, clock_value = fan.run(
        {"position": positions_job, "orders": orders_job, "algos": algos_job},
        budget_s=settings.symbol_budget_s,
        local=lambda: _attempt(scoped.server_time_ms),
    )
    server, clock_ok = clock_value if clock_value is not None else (None, False)
    positions = results["position"].value if results["position"].ok else None
    orders, orders_ok = results["orders"].value if results["orders"].ok else (None, False)
    algos, algos_ok = results["algos"].value if results["algos"].ok else (None, False)

    def partial(reason: str, detail: str = "") -> LedgerResult:
        return _partial(symbol, reason, positions, detail, orders, algos)

    if not clock_ok or type(server) is not int or server <= 0:
        return partial("read_failed", "clock")
    for name, detail in (("position", "position"), ("orders", "open_orders"), ("algos", "open_algo_orders")):
        got = results[name]
        if got.missed:
            return partial("read_budget")
        if not got.ok:
            return partial("read_failed", detail)
    if type(positions) is not list:
        return partial("read_failed", "position")
    if not orders_ok or orders is None:
        return partial("read_failed", "open_orders")
    if not algos_ok or algos is None:
        return partial("read_failed", "open_algo_orders")
    if wave.timeout() is None:
        return partial("read_budget")
    return server, positions, orders, algos


def _read_page(scoped: ScopedReader, from_id: int | None, limit: int, timeout_s: int) -> tuple[Any, bool]:
    """One trade page. Any failure is ``(None, False)``; the body is not interpreted here."""
    try:
        return scoped.user_trades(from_id, limit, timeout_s), True
    except Exception as exc:  # a failed read is no proof, whatever raised it
        logger.warning("quick guard read failed: %s", type(exc).__name__)
        return None, False


def _walk_pages(
    scoped: ScopedReader,
    symbol: str,
    from_id: int | None,
    settings: ScopeSettings,
    budget: Budget,
) -> tuple[tuple[_Trade, ...], int] | LedgerResult:
    """At most ``trades_max_pages`` sequential pages. A full last page is not complete."""
    collected: list[_Trade] = []
    seen: set[int] = set()
    cursor = from_id
    used = 0
    limit = settings.trades_page_limit
    while used < settings.trades_max_pages:
        timeout = budget.timeout()
        if timeout is None:
            return LedgerResult(False, "trade_budget")
        batch, ok = _read_page(scoped, cursor, limit, timeout)
        if not ok or type(batch) is not list:
            return LedgerResult(False, "trade_read_failed")
        used += 1
        highest: int | None = None
        for raw in batch:
            if not isinstance(raw, Mapping):
                return LedgerResult(False, "trade")
            named = raw.get("symbol")
            if named is not None and str(named).upper() != symbol:
                return LedgerResult(False, "trade")
            trade = _parse_trade(raw)
            if trade is None:
                return LedgerResult(False, "trade")
            if trade.trade_id in seen:
                continue
            seen.add(trade.trade_id)
            collected.append(trade)
            if highest is None or trade.trade_id > highest:
                highest = trade.trade_id
        if len(batch) < limit:
            collected.sort(key=lambda item: item.trade_id)
            return tuple(collected), used
        if highest is None or (cursor is not None and highest < cursor):
            return LedgerResult(False, "trade")
        cursor = highest + 1
    return LedgerResult(False, "trades_truncated")


def _bind(read: SymbolRead) -> BoundRead | LedgerResult:
    """One bound symbol from the observed position and trades."""
    amt = Decimal("0")
    version: int | None = None
    missing = False
    for position in read.positions:
        amt += _position_amt(position)
        stamp = getattr(position, "update_time_ms", None)
        if stamp is None or type(stamp) is not int:
            missing = True
            continue
        if version is None or stamp > version:
            version = stamp
    if missing:
        return LedgerResult(False, "snapshot_time")
    trade_s = max((trade.trade_id for trade in read.trades), default=read.last_known)
    return BoundRead(
        read.symbol,
        read.server_ms,
        trade_s,
        amt,
        read.trades,
        version,
        read.algos,
        concurrent=read.concurrent,
    )


def _observed_lookups(
    conn: sqlite3.Connection, read: SymbolRead, *, venue: str, account_fp: str
) -> list[tuple[sqlite3.Row, Mapping[str, Any]]]:
    """Attempts of this symbol with no id yet whose client id is on the book just read.

    This is the whole identity resolution of a guard checkpoint: a local table
    and ids already in the symbol's own reads. An attempt that is not on the
    book stays unresolved, its trades stay pending, and the checkpoint is
    incomplete (§3.5.9); nothing is queried to find it.
    """
    rows = conn.execute(
        """
        SELECT attempt_id, intent_id, symbol, leg, client_order_id, state
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=?
          AND leg != 'cancel'
          AND state != 'ABORTED'
          AND (terminal_outcome IS NULL OR terminal_outcome <> 'REJECTED')
          AND (exchange_order_id IS NULL OR TRIM(exchange_order_id) = '')
          AND (
                dispatch_signed_ts_ms IS NOT NULL
                OR planned_used != 0
                OR state IN ('SENT', 'ACCEPTED_NOT_TERMINAL', 'UNKNOWN_HELD', 'TERMINAL')
              )
          AND NOT EXISTS (
                SELECT 1 FROM assist_quick_order_ref AS ref
                WHERE ref.attempt_id = assist_quick_attempt.attempt_id
              )
        """,
        (venue, account_fp, read.symbol),
    ).fetchall()
    found: list[tuple[sqlite3.Row, Mapping[str, Any]]] = []
    for row in rows:
        client = str(row["client_order_id"] or "")
        if client == "":
            continue
        algo = str(row["leg"]) in _ALGO_LEGS
        book = read.algos if algo else read.orders
        for order in book:
            answer = validate_answer(order, read.symbol, algo=algo, client_id=client)
            if answer is not None and answer.status in LIVE:
                found.append((row, order))
                break
    return found


def ingest_symbol_read(
    conn: sqlite3.Connection,
    read: SymbolRead,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    settings: LedgerSettings | None = None,
) -> LedgerResult:
    """Store the observed facts of one symbol through the ledger's own transaction.

    Nothing is written unless: the position carries an ``updateTime``, the
    watermark tuple and the generation anchor read before the network are
    unchanged inside the transaction, and the conservation check passes. A
    watermark that moved (another writer, or a regular ingest) is ``watermark``:
    the caller re-reads, it does not guess. A returned reason leaves the
    ledger's usual facts in a transaction that is still committed, exactly as
    the regular path does.
    """
    resolved = resolve_ledger_settings(settings, conn)
    bound = _bind(read)
    if isinstance(bound, LedgerResult):
        return bound
    symbol = read.symbol
    deferred = False
    reason: str | None = None
    try:
        with _ledger_tx(conn, resolved):
            if _marks_moved(conn, venue, account_fp, {symbol: read.marks}):
                raise _WatermarkConflict()
            floors = _generation_floors(conn, venue, account_fp, (symbol,), resolved, now_ms=now_ms)
            if floors.get(symbol) != read.floor:
                raise _WatermarkConflict()
            # Everything below up to the fold is undone by the savepoint when a
            # same-side reduction is deferred; only the deferral event survives,
            # in this same write transaction (no fill, watermark or ownership).
            conn.execute(f"SAVEPOINT {_READ_SAVEPOINT}")
            try:
                for row, payload in _observed_lookups(conn, read, venue=venue, account_fp=account_fp):
                    _apply_lookup(
                        conn,
                        row,
                        payload,
                        venue=venue,
                        account_fp=account_fp,
                        now_ms=now_ms,
                        settings=resolved,
                    )
                snap = _Snap(
                    read.server_ms,
                    read.server_ms,
                    {symbol: bound},
                    read.orders,
                    read.algos,
                    read.positions,
                    (),
                    {},
                    (),
                )
                reason = _run_facts(
                    conn,
                    snap,
                    [],
                    venue=venue,
                    account_fp=account_fp,
                    now_ms=now_ms,
                    settings=resolved,
                    alert=None,
                    store_income=False,
                    children=(),
                    floor_symbols=frozenset({symbol}) if read.floor is not None else frozenset(),
                )
            except _PositionExcessPending as pending:
                if pending.evidence is None:
                    raise
                conn.execute(f"ROLLBACK TO SAVEPOINT {_READ_SAVEPOINT}")
                conn.execute(f"RELEASE SAVEPOINT {_READ_SAVEPOINT}")
                _store_reduction_deferral(
                    conn, venue=venue, symbol=symbol, evidence=pending.evidence, now_ms=now_ms
                )
                deferred = True
            else:
                conn.execute(f"RELEASE SAVEPOINT {_READ_SAVEPOINT}")
        if deferred:
            return LedgerResult(False, POSITION_EXCESS_PENDING)
        if reason is not None:
            return LedgerResult(False, reason)
        return LedgerResult(True, "ingested")
    except _WatermarkConflict:
        return LedgerResult(False, "watermark")
    except _PositionExcessPending:
        # The transaction rolled back: no fill, watermark or ownership change.
        return LedgerResult(False, POSITION_EXCESS_PENDING)
    except LedgerIoError:
        _rollback_quietly(conn)
        return LedgerResult(False, "reader_io")
    except sqlite3.Error:
        _rollback_quietly(conn)
        return LedgerResult(False, "db_failed")


__all__ = [
    "Budget",
    "ScopedReader",
    "SymbolRead",
    "ingest_symbol_read",
    "read_symbol",
    "strict_rows",
]
