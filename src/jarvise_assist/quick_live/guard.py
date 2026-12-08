"""Alert-only protection lane. Every exchange request this module makes is a GET.

Symbol reads run in waves of ``quick_guard_parallel - quick_guard_pass_reserve``.
Each worker opens its own SQLite connection. Each read uses ``timeout_s``, and
a symbol that runs out of ``quick_guard_symbol_budget_s`` does not start another
read. Nothing here places, cancels, or posts an order.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_live.alerts import Alerter, alert_text
from jarvise_assist.quick_live.armed import armed_rows
from jarvise_assist.quick_live.feed import run_feed_pass
from jarvise_assist.quick_live.guard_core import (
    ALERT_ONLY,
    CLOSE,
    QUERY,
    REPLACE_STOP,
    RESUME,
    SETTLE,
    AttemptView,
    GuardAction,
    GuardCoreSettings,
    GuardSnapshot,
    StopView,
    WorkingView,
    decide,
)
from jarvise_assist.quick_live.ledger import project, rate_block_reason
from jarvise_assist.quick_live.mode import parse_quick_execute_mode
from jarvise_assist.quick_live.repo import append_event_in_tx, is_quick_client_id
from jarvise_assist.quick_live.settings_inert import inert_int, inert_text, parse_stored_inert
from jarvise_assist.quick_live.sla import SlaInputs, load_sla_inputs_conn, sla_bounds
from jarvise_assist.quick_live.transport import QuickReadError
from jarvise_ingest.db import transaction
from jarvise_obs.metrics import observe_job, set_gauge

logger = logging.getLogger(__name__)

_TIMEOUT: ContextVar[int | None] = ContextVar("quick_guard_read_timeout_s", default=None)
_TERMINAL_ORDER = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED", "FINISHED", "CANCELLED"})
_QUERY_STATES = ("ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD")

Clock = Callable[[], int]
ReaderFactory = Callable[[str, sqlite3.Connection, str], tuple[Any, str | None]]


class GuardReader(Protocol):
    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[Any]: ...

    def open_orders(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[dict[str, Any]]: ...

    def open_algo_orders(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[dict[str, Any]]: ...

    def user_trades(
        self,
        *,
        symbol: str,
        from_id: int | None = None,
        limit: int | None = None,
        timeout_s: int = 3,
    ) -> list[dict[str, Any]]: ...

    def query_order(
        self, *, symbol: str, orig_client_order_id: str, timeout_s: int = 3
    ) -> dict[str, Any] | None: ...

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None: ...

    def last_price(self, symbol: str, *, timeout_s: int = 3) -> Decimal | None: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class _PassSettings:
    core: GuardCoreSettings
    sla: SlaInputs
    read_timeout_s: int
    symbol_budget_s: int
    page_limit: int
    max_pages: int
    id_resolve_budget_s: int
    wave_size: int
    unknown_alert_s: int
    fail_passes: int
    unarmed_on: bool
    busy_ms: int


def quick_mode_from_env() -> str:
    """Effective Quick execute mode. Does not change that parser."""
    return parse_quick_execute_mode(
        os.environ.get("JARVISE_QUICK_EXECUTE") or "",
        os.environ.get("JARVISE_ASSIST_EXECUTE") or "",
    )


def write_heartbeat(
    conn: sqlite3.Connection,
    *,
    worker: str,
    now_ms: int,
    quick_mode: str,
    guard_mode: str,
    ok: bool,
) -> None:
    """Upsert one heartbeat. A not-ok pass does not move ``last_ok_ms`` forward."""
    previous = conn.execute(
        "SELECT last_ok_ms FROM assist_quick_heartbeat WHERE worker=?",
        (worker,),
    ).fetchone()
    if ok or previous is None:
        last_ok = now_ms if ok else 0
    else:
        last_ok = int(previous["last_ok_ms"])
    conn.execute(
        """
        INSERT INTO assist_quick_heartbeat (
            worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(worker) DO UPDATE SET
            last_ok_ms=excluded.last_ok_ms,
            quick_mode=excluded.quick_mode,
            guard_mode=excluded.guard_mode,
            updated_at_ms=excluded.updated_at_ms
        """,
        (worker, last_ok, quick_mode, guard_mode, now_ms),
    )
    conn.commit()


def account_pairs(conn: sqlite3.Connection) -> tuple[tuple[str, str], ...]:
    rows = conn.execute(
        """
        SELECT venue, account_fp FROM assist_quick_account
        UNION
        SELECT venue, account_fp FROM assist_quick_identity
        ORDER BY 1, 2
        """
    ).fetchall()
    return tuple((str(row["venue"]), str(row["account_fp"])) for row in rows)


def run_guard_pass(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    guard_mode: str = "alert",
    factory: ReaderFactory | None = None,
    clock: Clock | None = None,
    alerter: Alerter | None = None,
    failures: dict[str, int] | None = None,
) -> None:
    """One protection pass. An empty armed set writes the heartbeat and returns.

    ``factory`` builds the exchange reader. The default is the read-key reader.
    Paper venues never call it.
    """
    started = _now(clock, now_ms)
    alerts = alerter if alerter is not None else Alerter()
    mode = quick_mode_from_env()
    box = failures if failures is not None else {}
    try:
        settings = _load(conn)
        _apply_busy(conn, settings.busy_ms)
    except (ValueError, TypeError, sqlite3.Error) as exc:
        logger.warning("quick guard setting failed: %s", type(exc).__name__)
        _safe_alert(alerts, conn, kind="settings", symbol="-", intent="-", generation=0, now_ms=started)
        _safe_heartbeat(
            conn, worker="guard", now_ms=started, quick_mode=mode, guard_mode=guard_mode, ok=False
        )
        return
    set_gauge("jarvise_quick_guard_mode", 1.0, mode=guard_mode)
    ok = True
    armed_count = 0
    unknown = 0
    try:
        pairs = account_pairs(conn)
        for venue, account_fp in pairs:
            symbols = armed_rows(conn, venue, account_fp, now_ms=started)
            if not symbols:
                continue
            armed_count += len(symbols)
            if _rate_blocked(conn, venue, started, alerts):
                ok = False
                continue
            if venue == "paper":
                _paper_symbols(conn, venue, account_fp, symbols, settings, started, clock, alerts, guard_mode)
                continue
            counted, failed = _protect_exchange(
                conn,
                venue,
                account_fp,
                symbols,
                settings,
                clock,
                alerts,
                box,
                factory,
                started,
            )
            unknown += counted
            if failed:
                ok = False
    except (ValueError, TypeError, sqlite3.Error) as exc:
        logger.warning("quick guard pass failed: %s", type(exc).__name__)
        _safe_alert(alerts, conn, kind="settings", symbol="-", intent="-", generation=0, now_ms=started)
        ok = False
    finished = _now(clock, now_ms)
    duration_s = max(0.0, (finished - started) / 1000)
    set_gauge("jarvise_quick_armed_count", float(armed_count))
    set_gauge("jarvise_quick_unknown_count", float(unknown))
    set_gauge("jarvise_quick_pass_seconds", duration_s, lane="guard")
    set_gauge("jarvise_quick_weight_used", float(_weight_used(conn)))
    observe_job("quick_guard", ok=ok, duration_s=duration_s)
    if armed_count > 0:
        _sla_check(conn, settings.sla, armed_count, finished - started, finished, alerts)
    _safe_heartbeat(conn, worker="guard", now_ms=finished, quick_mode=mode, guard_mode=guard_mode, ok=ok)
    alerts.flush(conn, finished)


def run_feed_lane(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    guard_mode: str = "alert",
    factory: ReaderFactory | None = None,
    alerter: Alerter | None = None,
) -> None:
    """One feed pass through ``run_feed_pass``. Nothing armed means no reader."""
    alerts = alerter if alerter is not None else Alerter()
    mode = quick_mode_from_env()
    started = now_ms
    ok = True
    try:
        settings = _load(conn)
        _apply_busy(conn, settings.busy_ms)
        for venue, account_fp in account_pairs(conn):
            symbols = armed_rows(conn, venue, account_fp, now_ms=now_ms)
            if not symbols or venue == "paper":
                continue
            reader = _open_reader(venue, conn, account_fp, factory, alerts, now_ms)
            if reader is None:
                ok = False
                continue
            try:
                result = run_feed_pass(
                    conn,
                    reader,
                    venue=venue,
                    account_fp=account_fp,
                    now_ms=now_ms,
                    alert=_feed_hook(alerts, conn, now_ms),
                )
                ok = ok and result.ok
                if result.ok and settings.unarmed_on:
                    _unarmed_from_cache(
                        conn, reader, venue, account_fp, symbols, alerts, now_ms, settings.core
                    )
            finally:
                _close_reader(reader)
    except (ValueError, TypeError, sqlite3.Error) as exc:
        logger.warning("quick feed lane failed: %s", type(exc).__name__)
        _safe_alert(alerts, conn, kind="settings", symbol="-", intent="-", generation=0, now_ms=now_ms)
        ok = False
        settings = None
    finished = now_ms
    if settings is not None:
        set_gauge("jarvise_quick_pass_seconds", 0.0, lane="feed")
    _safe_heartbeat(conn, worker="feed", now_ms=finished, quick_mode=mode, guard_mode=guard_mode, ok=ok)
    alerts.flush(conn, finished)
    del started


def default_reader_factory(venue: str, conn: sqlite3.Connection, account_fp: str) -> tuple[Any, str | None]:
    """Read-key reader. GET methods only. Paper is not asked to build one."""
    from jarvise_assist.quick_live.cli import build_clear_external_reader

    reader, reason = build_clear_external_reader(venue, conn, account_fp)
    if reader is None:
        return None, reason
    _pin_get_only(reader)
    _bind_timeout(reader)
    return _ReaderAdapter(reader), None


def _paper_symbols(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    settings: _PassSettings,
    now_ms: int,
    clock: Clock | None,
    alerts: Alerter,
    guard_mode: str,
) -> None:
    del guard_mode
    for symbol in symbols:
        snap = _book_snapshot(conn, venue, account_fp, symbol, now_ms, settings.core)
        snap = GuardSnapshot(
            symbol=snap.symbol,
            phase=snap.phase,
            side=snap.side,
            bot_qty=snap.bot_qty,
            exchange_qty=None,
            intent_id=snap.intent_id,
            generation=snap.generation,
            exchange_known=False,
        )
        actions = decide(snap, settings.core)
        _record(conn, venue, actions, now_ms, 0)
        _alert_actions(alerts, conn, actions, now_ms)


def _protect_exchange(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    settings: _PassSettings,
    clock: Clock | None,
    alerts: Alerter,
    failures: dict[str, int],
    factory: ReaderFactory | None,
    now_ms: int,
) -> tuple[int, bool]:
    """Read armed symbols. A file database uses a pool; each worker owns its connection."""
    path = _database_file(conn)
    if path == "":
        reader = _open_reader(venue, conn, account_fp, factory, alerts, now_ms)
        if reader is None:
            return 0, True
        try:
            outcomes = [
                _timed_read(conn, reader, venue, account_fp, symbol, settings, clock, now_ms)
                for symbol in _waved(symbols, settings.wave_size)
            ]
        finally:
            _close_reader(reader)
        return _apply_outcomes(conn, venue, account_fp, outcomes, settings, alerts, failures, now_ms)
    pooled: list[_Outcome] = []
    size = settings.wave_size
    for offset in range(0, len(symbols), size):
        wave = symbols[offset : offset + size]
        with ThreadPoolExecutor(max_workers=len(wave), thread_name_prefix="quick-guard") as pool:
            futures = [
                pool.submit(
                    _symbol_job,
                    path,
                    venue,
                    account_fp,
                    symbol,
                    settings,
                    clock,
                    factory,
                    now_ms,
                )
                for symbol in wave
            ]
            for future in futures:
                pooled.append(future.result())
    return _apply_outcomes(conn, venue, account_fp, pooled, settings, alerts, failures, now_ms)


def _symbol_job(
    path: str,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock | None,
    factory: ReaderFactory | None,
    now_ms: int,
) -> _Outcome:
    """One symbol on a worker thread. The connection is opened and closed here."""
    from jarvise_ingest.db import open_db

    conn = open_db(Path(path))
    try:
        _apply_busy(conn, settings.busy_ms)
        build = factory if factory is not None else default_reader_factory
        try:
            reader, reason = build(venue, conn, account_fp)
        except (OSError, ValueError, TypeError):
            reader, reason = None, "reader_unavailable"
        if reader is None:
            kind = reason if reason in {"credential_mismatch", "reader_unavailable"} else "reader_unavailable"
            return _Outcome(symbol, (), 0, True, (), kind)
        try:
            return _timed_read(conn, reader, venue, account_fp, symbol, settings, clock, now_ms)
        finally:
            _close_reader(reader)
    except Exception:
        logger.warning("quick guard symbol failed")
        return _Outcome(symbol, (), 0, True, (), None)
    finally:
        conn.close()


def _timed_read(
    conn: sqlite3.Connection,
    reader: GuardReader,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock | None,
    now_ms: int,
) -> _Outcome:
    began = _now(clock, now_ms)
    outcome = _read_symbol(conn, reader, venue, account_fp, symbol, settings, clock, now_ms)
    ended = _now(clock, began)
    latency = max(0, ended - began)
    set_gauge("jarvise_quick_symbol_read_seconds", latency / 1000, symbol=symbol)
    set_gauge("jarvise_quick_detect_latency_seconds", latency / 1000, symbol=symbol)
    return _Outcome(
        symbol,
        outcome.actions,
        outcome.unknown,
        outcome.failed,
        outcome.aged,
        None,
        latency,
    )


def _apply_outcomes(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    outcomes: list[_Outcome],
    settings: _PassSettings,
    alerts: Alerter,
    failures: dict[str, int],
    now_ms: int,
) -> tuple[int, bool]:
    unknown = 0
    failed = False
    told: set[str] = set()
    for outcome in outcomes:
        ended = now_ms if outcome.latency_ms == 0 else now_ms + outcome.latency_ms
        unknown += outcome.unknown
        if outcome.credential is not None:
            failed = True
            if outcome.credential not in told:
                told.add(outcome.credential)
                _safe_alert(
                    alerts,
                    conn,
                    kind=outcome.credential,
                    symbol="-",
                    intent=account_fp,
                    generation=0,
                    now_ms=ended,
                )
            continue
        key = f"{venue}:{account_fp}:{outcome.symbol}"
        if outcome.failed:
            failed = True
            count = failures.get(key, 0) + 1
            failures[key] = count
            if count == settings.fail_passes:
                _safe_alert(
                    alerts,
                    conn,
                    kind="reader_failing",
                    symbol=outcome.symbol,
                    intent="-",
                    generation=0,
                    now_ms=ended,
                )
        else:
            failures[key] = 0
        _record(conn, venue, outcome.actions, ended, outcome.latency_ms)
        _alert_actions(alerts, conn, outcome.actions, ended)
        _unknown_age(alerts, conn, outcome.aged, outcome.symbol, ended, settings.unknown_alert_s)
    return unknown, failed


def _waved(symbols: tuple[str, ...], size: int) -> tuple[str, ...]:
    """Preserve order. The width is the pool size; callers still slice by it."""
    del size
    return symbols


@dataclass(frozen=True)
class _Outcome:
    symbol: str
    actions: tuple[GuardAction, ...]
    unknown: int
    failed: bool
    aged: tuple[int, ...]
    credential: str | None = None
    latency_ms: int = 0


def _read_symbol(
    conn: sqlite3.Connection,
    reader: GuardReader,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock | None,
    now_ms: int,
) -> _Outcome:
    tick = clock if clock is not None else (lambda: now_ms)
    book = _book_snapshot(conn, venue, account_fp, symbol, tick(), settings.core)
    start = tick()
    budget_ms = settings.symbol_budget_s * 1000
    positions, pos_ok = _call(
        reader.position_risk, symbol=symbol, timeout_s=_timeout(settings, tick, start, budget_ms)
    )
    if not pos_ok or _budget_spent(tick, start, budget_ms):
        return _failed_outcome(book, settings)
    orders, orders_ok = _call(
        reader.open_orders, symbol=symbol, timeout_s=_timeout(settings, tick, start, budget_ms)
    )
    if not orders_ok or _budget_spent(tick, start, budget_ms):
        return _failed_outcome(book, settings)
    algos, algos_ok = _call(
        reader.open_algo_orders, symbol=symbol, timeout_s=_timeout(settings, tick, start, budget_ms)
    )
    if not algos_ok or _budget_spent(tick, start, budget_ms):
        return _failed_outcome(book, settings)
    stops, working = _parse_orders(list(orders or []), list(algos or []), now_ms=tick())
    last: Decimal | None = None
    last_age: int | None = None
    if _needs_last(stops):
        timeout_s = _timeout(settings, tick, start, budget_ms)
        if timeout_s is None:
            return _failed_outcome(book, settings)
        try:
            last = reader.last_price(symbol, timeout_s=timeout_s)
            last_age = 0 if last is not None else None
        except (QuickReadError, TimeoutError, OSError):
            last = None
            last_age = None
    complete = _trades_complete(reader, conn, venue, account_fp, symbol, settings, tick, start, budget_ms)
    mark, qty, side, entry = _position_fields(list(positions or []))
    attempts, aged, unknown = _query_attempts(conn, reader, venue, account_fp, symbol, settings, tick, start)
    working = _query_expired(reader, symbol, working, settings, tick, start, budget_ms)
    snap = GuardSnapshot(
        symbol=symbol,
        phase=book.phase,
        side=side or book.side,
        bot_qty=book.bot_qty,
        exchange_qty=qty,
        mark=mark,
        last=last,
        last_age_ms=last_age,
        entry=entry,
        intent_id=book.intent_id,
        generation=book.generation,
        armed=True,
        exchange_known=True,
        checkpoint_complete=complete,
        stops=tuple(stops),
        working=tuple(working),
        attempts=tuple(attempts),
    )
    return _Outcome(symbol, decide(snap, settings.core), unknown, False, tuple(aged))


def _failed_outcome(book: GuardSnapshot, settings: _PassSettings) -> _Outcome:
    snap = GuardSnapshot(
        symbol=book.symbol,
        phase=book.phase,
        side=book.side,
        bot_qty=book.bot_qty,
        exchange_qty=None,
        intent_id=book.intent_id,
        generation=book.generation,
        exchange_known=True,
        checkpoint_complete=False,
    )
    return _Outcome(book.symbol, decide(snap, settings.core), 0, True, ())


def _call(method: Callable[..., Any], **kwargs: Any) -> tuple[Any, bool]:
    timeout_s = kwargs.get("timeout_s")
    if timeout_s is None:
        return None, False
    try:
        return method(**kwargs), True
    except (QuickReadError, TimeoutError, OSError, TypeError):
        return None, False


def _timeout(settings: _PassSettings, clock: Clock, start: int, budget_ms: int) -> int | None:
    remaining = budget_ms - (clock() - start)
    if remaining < 1000:
        return None
    return min(settings.read_timeout_s, remaining // 1000)


def _budget_spent(clock: Clock, start: int, budget_ms: int) -> bool:
    return clock() - start >= budget_ms


def _book_snapshot(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    now_ms: int,
    settings: GuardCoreSettings,
) -> GuardSnapshot:
    del settings
    view = project(conn, venue, account_fp, now_ms=now_ms)
    chosen = None
    for item in view.intents:
        if item.symbol.upper() == symbol.upper() and item.phase != "FLAT":
            chosen = item
            break
    phase = chosen.phase if chosen is not None else "FLAT"
    intent_id = chosen.intent_id if chosen is not None else None
    row = conn.execute(
        """
        SELECT position_gen FROM assist_quick_identity
        WHERE venue=? AND account_fp=? AND symbol=?
        ORDER BY position_gen DESC
        LIMIT 1
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    generation = 0 if row is None else int(row["position_gen"])
    side = chosen.side if chosen is not None else "long"
    return GuardSnapshot(
        symbol=symbol,
        phase=phase,
        side=side,
        bot_qty=view.open_qty(symbol),
        exchange_qty=None,
        intent_id=intent_id,
        generation=generation,
        exchange_known=False,
    )


def _trades_complete(
    reader: GuardReader,
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock,
    start: int,
    budget_ms: int,
) -> bool:
    cursor = _trade_cursor(conn, venue, account_fp, symbol)
    for _page in range(settings.max_pages):
        timeout_s = _timeout(settings, clock, start, budget_ms)
        if timeout_s is None:
            return False
        try:
            rows = reader.user_trades(
                symbol=symbol, from_id=cursor, limit=settings.page_limit, timeout_s=timeout_s
            )
        except (QuickReadError, TimeoutError, OSError, TypeError):
            return False
        if len(rows) < settings.page_limit:
            return True
        last_id = _trade_id(rows[-1])
        if last_id is None:
            return False
        cursor = last_id + 1
    return False


def _query_attempts(
    conn: sqlite3.Connection,
    reader: GuardReader,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock,
    start: int,
) -> tuple[list[AttemptView], list[int], int]:
    rows = conn.execute(
        """
        SELECT attempt_id, state, client_order_id, leg, created_at_ms
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND state IN ('ACCEPTED_NOT_TERMINAL', 'UNKNOWN_HELD')
        ORDER BY created_at_ms
        """,
        (venue, account_fp, symbol),
    ).fetchall()
    found: list[AttemptView] = []
    aged: list[int] = []
    unknown = 0
    resolve_ms = settings.id_resolve_budget_s * 1000
    for row in rows:
        if row["state"] == "UNKNOWN_HELD":
            unknown += 1
        age = clock() - int(row["created_at_ms"])
        if age >= settings.unknown_alert_s * 1000:
            aged.append(age)
        if clock() - start > resolve_ms and found:
            found.append(AttemptView(str(row["attempt_id"]), str(row["state"])))
            continue
        status, qty = _query_one(
            reader, symbol, str(row["client_order_id"]), str(row["leg"]), settings.read_timeout_s
        )
        found.append(AttemptView(str(row["attempt_id"]), str(row["state"]), status, qty))
    return found, aged, unknown


def _query_one(
    reader: GuardReader, symbol: str, client_id: str, leg: str, timeout_s: int
) -> tuple[str | None, str | None]:
    try:
        if leg in {"sl", "tp1", "tp2"}:
            body = reader.query_algo_order(symbol=symbol, client_algo_id=client_id, timeout_s=timeout_s)
        else:
            body = reader.query_order(symbol=symbol, orig_client_order_id=client_id, timeout_s=timeout_s)
    except (QuickReadError, TimeoutError, OSError, TypeError):
        return None, None
    if not isinstance(body, dict):
        return None, None
    status = body.get("status") or body.get("algoStatus")
    qty = body.get("executedQty") or body.get("cumQty") or body.get("actualQty")
    return (None if status is None else str(status), None if qty is None else str(qty))


def _query_expired(
    reader: GuardReader,
    symbol: str,
    working: list[WorkingView],
    settings: _PassSettings,
    clock: Clock,
    start: int,
    budget_ms: int,
) -> list[WorkingView]:
    updated: list[WorkingView] = []
    for item in working:
        if not item.expired:
            updated.append(item)
            continue
        timeout_s = _timeout(settings, clock, start, budget_ms)
        if timeout_s is None:
            updated.append(item)
            continue
        status, qty = _query_one(reader, symbol, item.order_id, "entry", timeout_s)
        updated.append(WorkingView(item.order_id, True, status, qty))
    return updated


def _parse_orders(
    orders: Sequence[dict[str, Any]], algos: Sequence[dict[str, Any]], *, now_ms: int
) -> tuple[list[StopView], list[WorkingView]]:
    stops: list[StopView] = []
    working: list[WorkingView] = []
    for row in list(orders) + list(algos):
        if _terminal_status(row):
            continue
        kind = str(row.get("type") or row.get("orderType") or row.get("origType") or "").upper()
        order_id = str(
            row.get("clientAlgoId")
            or row.get("clientOrderId")
            or row.get("algoId")
            or row.get("orderId")
            or ""
        )
        owner = not is_quick_client_id(order_id)
        if kind in {"STOP_MARKET", "STOP", "STOP_LOSS", "STOP_LOSS_LIMIT"}:
            trigger = _decimal(row.get("triggerPrice"))
            if trigger is None:
                trigger = _decimal(row.get("stopPrice"))
            if trigger is None:
                continue
            stops.append(
                StopView(
                    order_id=order_id,
                    order_type="STOP_MARKET" if kind == "STOP_MARKET" else "STOP",
                    side=str(row.get("side") or "").upper(),
                    reduce_only=_truth(row.get("reduceOnly")),
                    close_position=_truth(row.get("closePosition")),
                    qty=_decimal(
                        row.get("quantity") if row.get("quantity") is not None else row.get("origQty")
                    ),
                    trigger=trigger,
                    working_type=str(row.get("workingType") or "MARK_PRICE").upper(),
                    price_protect=_truth(row.get("priceProtect")),
                    owner=owner,
                )
            )
            continue
        if kind in {"LIMIT", "TAKE_PROFIT", "TAKE_PROFIT_MARKET"} or kind == "":
            expired = _expired(row, now_ms)
            if kind == "LIMIT" or expired:
                working.append(WorkingView(order_id, expired))
    return stops, working


def _needs_last(stops: Sequence[StopView]) -> bool:
    return any(
        stop.owner and stop.working_type == "CONTRACT_PRICE" and stop.order_type == "STOP_MARKET"
        for stop in stops
    )


def _position_fields(
    rows: Sequence[Any],
) -> tuple[Decimal | None, Decimal | None, str | None, Decimal | None]:
    held: list[tuple[Decimal, Decimal, str, Decimal]] = []
    for row in rows:
        if isinstance(row, FuturesPosition):
            if row.position_amt == 0:
                continue
            held.append((row.mark_price, row.position_amt, row.side, row.entry_price))
            continue
        if isinstance(row, dict):
            amount = _decimal(row.get("positionAmt"))
            if amount is None or amount == 0:
                continue
            mark = _decimal(row.get("markPrice")) or Decimal("0")
            entry = _decimal(row.get("entryPrice")) or Decimal("0")
            side = "long" if amount > 0 else "short"
            held.append((mark, amount, side, entry))
    if len(held) != 1:
        if not held:
            return None, Decimal("0"), None, None
        return None, None, None, None
    mark, amount, side, entry = held[0]
    return mark, abs(amount), side, entry


def _record(
    conn: sqlite3.Connection,
    venue: str,
    actions: tuple[GuardAction, ...],
    now_ms: int,
    latency_ms: int,
) -> None:
    interesting = [item for item in actions if item.kind != RESUME]
    if not interesting:
        return
    detail: dict[str, object] = {
        "actions": [{"kind": item.kind, "reason": item.reason} for item in actions],
        "detect_latency_ms": str(latency_ms),
    }
    head = interesting[0]
    try:
        with transaction(conn):
            append_event_in_tx(
                conn,
                kind="guard_would_act",
                now_ms=now_ms,
                venue=venue,
                symbol=head.symbol,
                intent_id=head.intent_id,
                detail=detail,
            )
    except (sqlite3.Error, ValueError):
        logger.warning("quick guard event failed")


def _alert_actions(
    alerts: Alerter, conn: sqlite3.Connection, actions: tuple[GuardAction, ...], now_ms: int
) -> None:
    mapping = {
        REPLACE_STOP: "unprotected",
        CLOSE: "crossed",
        SETTLE: "book_flat",
        ALERT_ONLY: None,
        QUERY: None,
    }
    for action in actions:
        if action.kind == RESUME:
            continue
        kind = action.reason if action.kind == ALERT_ONLY else mapping.get(action.kind)
        if action.kind == QUERY and action.reason == "expiry_not_proof":
            kind = "expired"
        if action.kind == QUERY and action.reason.startswith("would mark TERMINAL"):
            continue
        if action.kind == SETTLE and action.reason.startswith("would mark TERMINAL"):
            kind = "expired"
        if kind is None:
            continue
        if kind in {"covered", "working_order", "query", "re-query"}:
            continue
        if action.reason.startswith("would re-place"):
            kind = "unprotected"
        _safe_alert(
            alerts,
            conn,
            kind=kind,
            symbol=action.symbol,
            intent=action.intent_id or "-",
            generation=action.generation,
            now_ms=now_ms,
        )


def _unknown_age(
    alerts: Alerter,
    conn: sqlite3.Connection,
    ages: tuple[int, ...],
    symbol: str,
    now_ms: int,
    threshold_s: int,
) -> None:
    if any(age >= threshold_s * 1000 for age in ages):
        _safe_alert(alerts, conn, kind="unknown", symbol=symbol, intent="-", generation=0, now_ms=now_ms)


def _sla_check(
    conn: sqlite3.Connection,
    settings: SlaInputs,
    armed: int,
    elapsed_ms: int,
    now_ms: int,
    alerts: Alerter,
) -> None:
    bounds = sla_bounds(settings, armed)
    if elapsed_ms <= bounds.t_detect_s * 1000:
        return
    try:
        with transaction(conn):
            append_event_in_tx(
                conn,
                kind="sla_breach",
                now_ms=now_ms,
                detail={
                    "detect_latency_ms": str(elapsed_ms),
                    "t_detect_s": str(bounds.t_detect_s),
                    "armed": str(armed),
                },
            )
    except (sqlite3.Error, ValueError):
        logger.warning("quick sla event failed")
    _safe_alert(alerts, conn, kind="sla_breach", symbol="-", intent="-", generation=0, now_ms=now_ms)


def _unarmed_from_cache(
    conn: sqlite3.Connection,
    reader: Any,
    venue: str,
    account_fp: str,
    armed: tuple[str, ...],
    alerts: Alerter,
    now_ms: int,
    settings: GuardCoreSettings,
) -> None:
    """D19 from positions the feed already read. Does not send another request."""
    inner = getattr(reader, "_reader", None)
    loaded = bool(getattr(reader, "positions_loaded", False)) or bool(
        getattr(reader, "_positions_loaded", False)
    )
    if inner is not None:
        loaded = loaded or bool(getattr(inner, "_positions_loaded", False))
    if not loaded:
        return
    raw = getattr(reader, "cached_positions", None)
    if raw is None:
        raw = getattr(reader, "_positions", None)
    if raw is None and inner is not None:
        raw = getattr(inner, "_positions", None)
    if not raw:
        return
    registered = {
        str(row["symbol"]).upper()
        for row in conn.execute(
            """
            SELECT symbol FROM assist_quick_identity
            WHERE venue=? AND account_fp=?
            """,
            (venue, account_fp),
        ).fetchall()
    }
    armed_set = {name.upper() for name in armed}
    for item in raw:
        symbol, qty = _cached_symbol(item)
        if symbol is None or qty is None or qty == 0:
            continue
        if symbol not in registered or symbol in armed_set:
            continue
        actions = decide(
            GuardSnapshot(
                symbol=symbol,
                phase="OPEN",
                side="long",
                bot_qty=Decimal("0"),
                exchange_qty=abs(qty),
                armed=False,
                registered=True,
                exchange_known=True,
            ),
            settings,
        )
        _alert_actions(alerts, conn, actions, now_ms)


def _cached_symbol(item: Any) -> tuple[str | None, Decimal | None]:
    if isinstance(item, FuturesPosition):
        return item.symbol.upper(), item.position_amt
    if isinstance(item, dict):
        name = item.get("symbol")
        return (None if name is None else str(name).upper(), _decimal(item.get("positionAmt")))
    return None, None


def _feed_hook(
    alerts: Alerter, conn: sqlite3.Connection, now_ms: int
) -> Callable[[str, dict[str, str]], None]:
    def hook(kind: str, fields: dict[str, str]) -> None:
        mapped = (
            "settings" if kind == "feed_settings" else "reader_failing" if kind == "feed_failing" else None
        )
        if mapped is None:
            return
        symbol = fields.get("symbol") or "-"
        _safe_alert(alerts, conn, kind=mapped, symbol=symbol, intent="-", generation=0, now_ms=now_ms)

    return hook


def _rate_blocked(conn: sqlite3.Connection, venue: str, now_ms: int, alerts: Alerter) -> bool:
    try:
        reason = rate_block_reason(conn, venue, now_ms)
    except sqlite3.Error:
        return False
    if reason is None:
        return False
    _safe_alert(alerts, conn, kind="rate_ban", symbol="-", intent=venue, generation=0, now_ms=now_ms)
    return True


def _open_reader(
    venue: str,
    conn: sqlite3.Connection,
    account_fp: str,
    factory: ReaderFactory | None,
    alerts: Alerter,
    now_ms: int,
) -> Any | None:
    build = factory if factory is not None else default_reader_factory
    try:
        reader, reason = build(venue, conn, account_fp)
    except (OSError, ValueError, TypeError):
        reader, reason = None, "reader_unavailable"
    if reader is None:
        kind = reason if reason in {"credential_mismatch", "reader_unavailable"} else "reader_unavailable"
        _safe_alert(alerts, conn, kind=kind, symbol="-", intent=account_fp, generation=0, now_ms=now_ms)
        return None
    return reader


def _close_reader(reader: Any) -> None:
    closer = getattr(reader, "close", None)
    if closer is None:
        return
    try:
        closer()
    except (OSError, sqlite3.Error):
        return


def _load(conn: sqlite3.Connection) -> _PassSettings:
    sla = load_sla_inputs_conn(conn)
    accept_stop = _enum(conn, "quick_guard_accept_owner_stop") == "on"
    accept_protect = _enum(conn, "quick_guard_accept_price_protect") == "on"
    trigger = _enum(conn, "quick_guard_accept_owner_trigger")
    if trigger == "mark,last":
        sources = frozenset({"mark", "last"})
    elif trigger in {"mark", "last"}:
        sources = frozenset({trigger})
    else:
        raise ValueError("quick_guard_accept_owner_trigger")
    wave = sla.parallel - sla.pass_reserve
    if wave < 1:
        wave = 1
    return _PassSettings(
        core=GuardCoreSettings(
            accept_owner_stop=accept_stop,
            accept_owner_trigger=sources,
            accept_price_protect=accept_protect,
            last_price_max_age_ms=_setting_int(conn, "quick_last_price_max_age_ms"),
            grace_s=sla.grace_s,
        ),
        sla=sla,
        read_timeout_s=sla.read_timeout_s,
        symbol_budget_s=sla.symbol_budget_s,
        page_limit=_setting_int(conn, "quick_trades_page_limit"),
        max_pages=sla.trades_max_pages,
        id_resolve_budget_s=sla.id_resolve_budget_s,
        wave_size=wave,
        unknown_alert_s=_setting_int(conn, "quick_unknown_alert_s"),
        fail_passes=_setting_int(conn, "quick_alert_fail_passes"),
        unarmed_on=_enum(conn, "quick_unarmed_alert_on") == "on",
        busy_ms=sla.db_busy_ms,
    )


def _setting_int(conn: sqlite3.Connection, key: str) -> int:
    from jarvise_assist.quick_live.repo import inert_overrides

    stored = inert_overrides(conn)
    if key not in stored:
        return inert_int(key)
    parsed = parse_stored_inert(key, stored[key])
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


def _enum(conn: sqlite3.Connection, key: str) -> str:
    from jarvise_assist.quick_live.repo import inert_overrides

    stored = inert_overrides(conn)
    if key not in stored:
        return inert_text(key)
    parsed = parse_stored_inert(key, stored[key])
    if type(parsed) is not str:
        raise ValueError(key)
    return parsed


def _apply_busy(conn: sqlite3.Connection, busy_ms: int) -> None:
    conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")


def _database_file(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    if row is None or row[2] is None:
        return ""
    return str(row[2])


def _safe_alert(
    alerts: Alerter,
    conn: sqlite3.Connection,
    *,
    kind: str,
    symbol: str,
    intent: str,
    generation: int,
    now_ms: int,
) -> None:
    try:
        alerts.try_send(
            conn,
            kind=kind,
            symbol=symbol,
            intent=intent,
            generation=generation,
            now_ms=now_ms,
            text=alert_text(kind, symbol),
        )
    except (ValueError, sqlite3.Error, TypeError):
        logger.warning("quick alert failed")


def _safe_heartbeat(
    conn: sqlite3.Connection,
    *,
    worker: str,
    now_ms: int,
    quick_mode: str,
    guard_mode: str,
    ok: bool,
) -> None:
    try:
        write_heartbeat(
            conn, worker=worker, now_ms=now_ms, quick_mode=quick_mode, guard_mode=guard_mode, ok=ok
        )
    except sqlite3.Error:
        logger.warning("quick heartbeat failed")


def _weight_used(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT MAX(used) AS used FROM assist_quick_rate_state").fetchone()
    except sqlite3.Error:
        return 0
    if row is None or row["used"] is None:
        return 0
    return int(row["used"])


def _trade_cursor(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> int | None:
    row = conn.execute(
        """
        SELECT last_trade_id FROM assist_quick_ledger_watermark
        WHERE venue=? AND account_fp=? AND symbol=? AND stream='trades'
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    if row is None or row["last_trade_id"] is None:
        return None
    return int(row["last_trade_id"]) + 1


def _trade_id(row: dict[str, Any]) -> int | None:
    raw = row.get("id")
    if type(raw) is int:
        return raw
    if type(raw) is str and raw.isdigit():
        return int(raw)
    return None


def _terminal_status(row: dict[str, Any]) -> bool:
    status = str(row.get("status") or row.get("algoStatus") or "").upper()
    return status in _TERMINAL_ORDER


def _expired(row: dict[str, Any], now_ms: int) -> bool:
    raw = row.get("goodTillDate") or row.get("expireTime")
    if type(raw) is int:
        stamp = raw if raw > 10_000_000_000 else raw * 1000
        return stamp <= now_ms
    if type(raw) is str and raw.isdigit():
        return _expired({"goodTillDate": int(raw)}, now_ms)
    return False


def _truth(value: object) -> bool:
    if type(value) is bool:
        return value
    if type(value) is str:
        return value.strip().lower() == "true"
    return False


def _decimal(value: object) -> Decimal | None:
    if type(value) is Decimal:
        return value
    if type(value) is not str and type(value) is not int:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return parsed


def _now(clock: Clock | None, fallback: int) -> int:
    if clock is None:
        return fallback
    return clock()


def _pin_get_only(reader: Any) -> None:
    transport = reader._transport
    original = transport._request

    def _request(
        method: str,
        path: str,
        *,
        query: bytes | None,
        timeout_s: int,
        headers: dict[str, str] | None,
        total_ms: int | None = None,
    ) -> Any:
        if method != "GET":
            raise QuickReadError("monitor GET only")
        return original(
            method,
            path,
            query=query,
            timeout_s=timeout_s,
            headers=headers,
            total_ms=total_ms,
        )

    transport._request = _request


def _bind_timeout(reader: Any) -> None:
    transport = reader._transport
    auth = reader._auth

    def _body(path: str, pairs: list[tuple[str, str]]) -> Any:
        return transport.signed_read(auth, path, pairs, timeout_s=_TIMEOUT.get())

    reader._body = _body


class _ReaderAdapter:
    """Pass ``timeout_s`` through to the 4a-1 reader. Adds ``last_price``."""

    def __init__(self, reader: Any) -> None:
        self._reader = reader

    @property
    def positions_loaded(self) -> bool:
        return bool(getattr(self._reader, "_positions_loaded", False))

    @property
    def cached_positions(self) -> list[Any]:
        return list(getattr(self._reader, "_positions", []))

    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[Any]:
        return self._call(self._reader.position_risk, timeout_s, symbol=symbol)

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        return self._call(self._reader.open_orders, timeout_s, symbol=symbol, strict=strict)

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        return self._call(self._reader.open_algo_orders, timeout_s, symbol=symbol, strict=strict)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._reader, name)

    def user_trades(
        self,
        *,
        symbol: str,
        from_id: int | None = None,
        limit: int | None = None,
        timeout_s: int = 3,
    ) -> list[dict[str, Any]]:
        return self._call(self._reader.user_trades, timeout_s, symbol=symbol, from_id=from_id, limit=limit)

    def query_order(
        self, *, symbol: str, orig_client_order_id: str, timeout_s: int = 3
    ) -> dict[str, Any] | None:
        return self._call(
            self._reader.query_order,
            timeout_s,
            symbol=symbol,
            orig_client_order_id=orig_client_order_id,
        )

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        return self._call(
            self._reader.query_algo_order,
            timeout_s,
            symbol=symbol,
            client_algo_id=client_algo_id,
            algo_id=algo_id,
        )

    def last_price(self, symbol: str, *, timeout_s: int = 3) -> Decimal | None:
        body = self._reader._transport.public_read(
            "/fapi/v1/ticker/price",
            [("symbol", symbol)],
            timeout_s=timeout_s,
        )
        if not isinstance(body, dict):
            return None
        return _decimal(body.get("price"))

    def close(self) -> None:
        self._reader.close()

    def _call(self, method: Callable[..., Any], timeout_s: int, **kwargs: Any) -> Any:
        token = _TIMEOUT.set(timeout_s)
        try:
            return method(**kwargs)
        finally:
            _TIMEOUT.reset(token)
