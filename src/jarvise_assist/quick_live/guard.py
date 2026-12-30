"""Alert-only protection lane. Every exchange request this module makes is a GET.

Symbol reads run in waves of ``quick_guard_parallel``. ``quick_guard_pass_reserve``
is not subtracted here: it stays registered for PR-4b restore tasks. Outstanding
futures, including ones already abandoned, stay at or below
``quick_guard_parallel`` (default 4, bounds 1–8). A future that passes the
modeled wave budget (symbol budget, trade pages, and id resolution — the same
terms as ``sla_bounds``, not a new formula) is abandoned: its thread is not
joined, and its result is never written. A symbol with no outcome fails the
pass. Each lane thread and each symbol worker opens its own
SQLite connection, reader, and transport. Results that cross threads are frozen
values. Nothing here places, cancels, or posts an order.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import ContextVar
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_live.alerts import (
    Alerter,
    WritePermit,
    alert_text,
    current_write_gate,
    pop_write_gate,
    push_write_gate,
    write_allowed,
)
from jarvise_assist.quick_live.armed import armed_rows
from jarvise_assist.quick_live.feed import run_feed_pass
from jarvise_assist.quick_live.guard_core import (
    ALERT_ONLY,
    CLOSE,
    QUERY,
    REPLACE_STOP,
    RESUME,
    SETTLE,
    SIDE_MISMATCH,
    AttemptView,
    GuardAction,
    GuardCoreSettings,
    GuardSnapshot,
    StopView,
    WorkingView,
    decide,
    side_mismatch,
)
from jarvise_assist.quick_live.ledger import LedgerResult, load_ledger_settings, project, rate_block_reason
from jarvise_assist.quick_live.mode import parse_quick_execute_mode
from jarvise_assist.quick_live.order_answer import OrderAnswer, validate_answer
from jarvise_assist.quick_live.protect_core import load_protect_settings, stored_intent_state
from jarvise_assist.quick_live.protect_ingest import ingest_symbol_read, read_symbol, strict_rows
from jarvise_assist.quick_live.reader import _strict_book
from jarvise_assist.quick_live.repo import append_event_in_tx, is_quick_client_id
from jarvise_assist.quick_live.repo import trade_cursor as _trade_cursor
from jarvise_assist.quick_live.settings_inert import inert_int, inert_text, parse_stored_inert
from jarvise_assist.quick_live.sla import SlaInputs, load_sla_inputs_conn, sla_bounds
from jarvise_assist.quick_live.transport import QuickReadError
from jarvise_ingest.db import transaction
from jarvise_obs.metrics import observe_job, set_gauge

logger = logging.getLogger(__name__)

_TIMEOUT: ContextVar[int | None] = ContextVar("quick_guard_read_timeout_s", default=None)
_WRITE_HEADS = frozenset({"insert", "update", "delete", "replace", "begin", "create", "alter", "drop"})
# Wake used to notice a stop or a new epoch while a symbol job is still running.
# The abandon deadline is the modeled wave, measured from submit.
_STOP_SLICE_S = 0.05


def _sql_writes(sql: str) -> bool:
    head = sql.lstrip().split(None, 1)[0].lower() if sql.strip() else ""
    return head in _WRITE_HEADS


def _refuse_foreign(obj: Any, kind: str) -> None:
    """Raise when ``obj`` is used from a thread other than the one that created it."""
    owner = getattr(obj, "owner_thread", None)
    if type(owner) is int and owner != threading.get_ident():
        raise RuntimeError(f"{kind} used from a thread other than its creator")


def _claim_creator(obj: Any, owner: int, kind: str) -> None:
    current = getattr(obj, "owner_thread", None)
    if current is None:
        try:
            obj.owner_thread = owner
        except (AttributeError, TypeError):
            return
        return
    if current != owner:
        raise RuntimeError(f"{kind} used from a thread other than its creator")


class LaneFence:
    """Generation token for one lane.

    A write calls ``begin_write`` and ``end_write`` on the bound permit.
    ``bump`` and ``stop`` advance the generation and wait until writes that
    already began have finished. A permit from the previous generation then
    fails. The supervisor calls ``bump`` only after the old thread missed its
    join, and ``stop`` when the monitor is shutting down. Callers do not call
    ``bump`` or ``stop`` from inside a write.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._epoch = 1
        self._stopped = False
        self._writers = 0

    def token(self) -> int:
        with self._cond:
            return self._epoch

    def allow(self, token: int) -> bool:
        with self._cond:
            return (not self._stopped) and token == self._epoch

    def begin_write(self, token: int) -> bool:
        with self._cond:
            if self._stopped or token != self._epoch:
                return False
            self._writers += 1
            return True

    def end_write(self) -> None:
        with self._cond:
            if self._writers:
                self._writers -= 1
            self._cond.notify_all()

    def bump(self) -> int:
        """Invalidate the current generation. Returns the new token."""
        with self._cond:
            self._epoch += 1
            epoch = self._epoch
            while self._writers:
                self._cond.wait()
            return epoch

    def stop(self) -> None:
        """Refuse every generation, including the one that was current."""
        with self._cond:
            self._stopped = True
            self._epoch += 1
            while self._writers:
                self._cond.wait()

    def bind(self, token: int) -> _BoundGate:
        return _BoundGate(self, token)


class _BoundGate:
    """Permit for one generation of a ``LaneFence``."""

    def __init__(self, fence: LaneFence, token: int) -> None:
        self._fence = fence
        self._token = token

    def allow(self) -> bool:
        return self._fence.allow(self._token)

    def begin_write(self) -> bool:
        return self._fence.begin_write(self._token)

    def end_write(self) -> None:
        self._fence.end_write()


class JobPermit:
    """One symbol job. ``revoke`` drops a late result's writes.

    The parent permit is the lane generation. A revoked job fails even when
    the lane generation is still current, which is how an abandoned future
    is kept from writing after its budget.
    """

    def __init__(self, parent: WritePermit | None) -> None:
        self._parent = parent
        self._lock = threading.Lock()
        self._revoked = False
        self._writes = 0

    def revoke(self) -> None:
        with self._lock:
            self._revoked = True

    def allow(self) -> bool:
        with self._lock:
            if self._revoked:
                return False
        return self._parent is None or self._parent.allow()

    def begin_write(self) -> bool:
        with self._lock:
            if self._revoked:
                return False
            if self._parent is not None and not self._parent.begin_write():
                return False
            self._writes += 1
            return True

    def end_write(self) -> None:
        with self._lock:
            if not self._writes:
                return
            self._writes -= 1
        if self._parent is not None:
            self._parent.end_write()


class FencedConnection(sqlite3.Connection):
    """SQLite connection that refuses a foreign thread and a stale lane generation."""

    gate: WritePermit | None = None
    owner_thread: int = 0

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        self._check_owner()
        writing = _sql_writes(sql)
        if writing and not self._enter():
            raise sqlite3.OperationalError("lane fenced")
        try:
            return super().execute(sql, parameters)
        finally:
            if writing:
                self._leave()

    def executemany(self, sql: str, seq_of_parameters: Any) -> sqlite3.Cursor:
        self._check_owner()
        writing = _sql_writes(sql)
        if writing and not self._enter():
            raise sqlite3.OperationalError("lane fenced")
        try:
            return super().executemany(sql, seq_of_parameters)
        finally:
            if writing:
                self._leave()

    def executescript(self, sql_script: str) -> sqlite3.Cursor:
        self._check_owner()
        if not self._enter():
            raise sqlite3.OperationalError("lane fenced")
        try:
            return super().executescript(sql_script)
        finally:
            self._leave()

    def commit(self) -> None:
        self._check_owner()
        if not self._enter():
            # The statement transaction is still open. Drop it before the
            # caller sees the fence, or the write lock stays until close.
            try:
                super().rollback()
            except sqlite3.Error:
                logger.warning("quick lane fenced rollback failed")
            raise sqlite3.OperationalError("lane fenced")
        try:
            super().commit()
        finally:
            self._leave()

    def rollback(self) -> None:
        self._check_owner()
        super().rollback()

    def _check_owner(self) -> None:
        _refuse_foreign(self, "connection")

    def _enter(self) -> bool:
        gate = self.gate
        if gate is None:
            return True
        return gate.begin_write()

    def _leave(self) -> None:
        gate = self.gate
        if gate is not None:
            gate.end_write()


def open_owned(path: Path, gate: WritePermit | None, *, migrate_schema: bool = True) -> sqlite3.Connection:
    """Open a database on this thread and bind it to ``gate``.

    The connection records the creating thread. A later use from another
    thread raises. ``gate`` None means a single-threaded caller with no lane.
    ``migrate_schema`` is false for a symbol worker: the lane connection
    already migrated this file. The worker still uses a fenced connection.
    """
    from jarvise_ingest.db import BUSY_TIMEOUT_MS, migrate

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=BUSY_TIMEOUT_MS / 1000.0,
        factory=FencedConnection,
    )
    owned = conn
    if not isinstance(owned, FencedConnection):
        conn.close()
        raise RuntimeError("connection")
    owned.row_factory = sqlite3.Row
    owned.gate = gate
    owned.owner_thread = threading.get_ident()
    owned.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    owned.execute("PRAGMA foreign_keys = ON")
    try:
        owned.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    owned.execute("PRAGMA synchronous = NORMAL")
    if migrate_schema:
        migrate(owned)
    return owned


class _BoundReader:
    """Reader and its transport stay on the thread that bound them."""

    def __init__(self, inner: Any, owner: int) -> None:
        self._inner = inner
        self._owner = owner
        _stamp_reader(inner, owner)

    def _check(self) -> None:
        if threading.get_ident() != self._owner:
            raise RuntimeError("reader used from a thread other than its creator")
        _refuse_foreign(self._inner, "reader")
        inner = getattr(self._inner, "_reader", None)
        if inner is not None:
            _refuse_foreign(inner, "reader")
            _refuse_foreign(getattr(inner, "_transport", None), "transport")
        _refuse_foreign(getattr(self._inner, "_transport", None), "transport")

    def __getattr__(self, name: str) -> Any:
        self._check()
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            self._check()
            return attr(*args, **kwargs)

        return call


def _stamp_reader(reader: Any, owner: int) -> None:
    _claim_creator(reader, owner, "reader")
    inner = getattr(reader, "_reader", None)
    if inner is not None and inner is not reader:
        _claim_creator(inner, owner, "reader")
        transport = getattr(inner, "_transport", None)
        if transport is not None:
            _claim_creator(transport, owner, "transport")
    transport = getattr(reader, "_transport", None)
    if transport is not None:
        _claim_creator(transport, owner, "transport")


def _bind_reader(reader: Any) -> _BoundReader:
    return _BoundReader(reader, threading.get_ident())


class LaneWork:
    """Outstanding symbol futures for one guard-lane generation.

    The cap is ``quick_guard_parallel``. A discarded future stays outstanding
    until its thread finishes, so a later pass cannot start unbounded work.
    ``shutdown`` does not wait for a running future. The result of a discarded
    future is read and ignored.
    """

    def __init__(self, *, workers: int | None = None) -> None:
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._workers = workers
        self._reads: LaneWork | None = None
        self._closed = False
        self.outstanding: list[Future[Any]] = []
        self._discarded: set[Future[Any]] = set()

    def read_work(self) -> LaneWork:
        # The symbol coordinator cannot submit reads to the executor it waits
        # on. Keep a separate bounded executor owned by this lane generation.
        with self._lock:
            if self._reads is None:
                self._reads = LaneWork(workers=4 * 8)  # Four endpoints, max eight symbols.
                if self._closed:
                    self._reads.shutdown()
            return self._reads

    def submit(self, cap: int, fn: Callable[..., Any], *args: Any) -> Future[Any] | None:
        limit = cap if cap >= 1 else 1
        finished = self.reap()
        with self._lock:
            if self._closed or len(self.outstanding) >= limit:
                future = None
            else:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=self._workers or limit,
                        thread_name_prefix="quick-guard",
                    )
                future = self._executor.submit(fn, *args)
                self.outstanding.append(future)
        for item in finished:
            _ignore_future(item)
        return future

    def discard(self, future: Future[Any]) -> None:
        with self._lock:
            self._discarded.add(future)
        if future.done():
            self._finish_discarded(future)
        else:
            future.add_done_callback(self._finish_discarded)

    def take(self, future: Future[Any]) -> Any:
        with self._lock:
            if future in self._discarded:
                raise RuntimeError("discarded future")
            if future in self.outstanding:
                self.outstanding.remove(future)
        return future.result()

    def reap(self) -> list[Future[Any]]:
        """Drop finished discarded futures from the cap. Caller ignores their results."""
        with self._lock:
            alive: list[Future[Any]] = []
            finished: list[Future[Any]] = []
            for future in self.outstanding:
                if future.done() and future in self._discarded:
                    self._discarded.discard(future)
                    finished.append(future)
                    continue
                alive.append(future)
            self.outstanding = alive
        return finished

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            executor = self._executor
            self._executor = None
            reads = self._reads
        if reads is not None:
            reads.shutdown()
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _finish_discarded(self, future: Future[Any]) -> None:
        with self._lock:
            if future not in self._discarded:
                return
            self._discarded.discard(future)
            if future in self.outstanding:
                self.outstanding.remove(future)
        _ignore_future(future)


def _ignore_future(future: Future[Any]) -> None:
    try:
        future.result()
    except Exception:
        logger.warning("quick guard abandoned symbol failed")


_TERMINAL_ORDER = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED", "FINISHED", "CANCELLED"})
_QUERY_STATES = ("ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD")

Clock = Callable[[], int]
ReaderFactory = Callable[[str, sqlite3.Connection, str], tuple[Any, str | None]]


class GuardReader(Protocol):
    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[Any]: ...

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]: ...

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]: ...

    def user_trades(
        self,
        *,
        symbol: str,
        from_id: int | None = None,
        limit: int | None = None,
        timeout_s: int = 3,
    ) -> list[dict[str, Any]]: ...

    def query_order(
        self,
        *,
        symbol: str,
        orig_client_order_id: str | None = None,
        order_id: str | None = None,
        timeout_s: int = 3,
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
    incomplete_grace: int
    unarmed_on: bool
    busy_ms: int
    # PR-4b. ``alert`` (the default) keeps this pass read-only: no hook, no
    # attribution. ``on`` plus a hook object hands protective work to its own pool.
    guard_mode: str = "alert"
    protect: Any = None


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
    """Upsert one heartbeat. A not-ok pass does not move ``last_ok_ms`` forward.

    A replaced or stopped lane returns without writing.
    """
    if not write_allowed():
        logger.warning("quick heartbeat fenced")
        return
    try:
        _write_heartbeat_row(conn, worker, now_ms, quick_mode, guard_mode, ok)
    except sqlite3.OperationalError as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            logger.warning("quick heartbeat rollback failed")
        if "fenced" in str(exc) or not write_allowed():
            logger.warning("quick heartbeat fenced")
            return
        raise


def _write_heartbeat_row(
    conn: sqlite3.Connection,
    worker: str,
    now_ms: int,
    quick_mode: str,
    guard_mode: str,
    ok: bool,
) -> None:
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
    incomplete_streak: dict[str, int] | None = None,
    lane_work: LaneWork | None = None,
    should_stop: Callable[[], bool] | None = None,
    protect: Any = None,
) -> None:
    """One protection pass. An idle guard may still check one previously cleaned symbol.

    ``protect`` is the PR-4b hook object. It is used only in guard mode ``on``;
    this function never writes to a venue and never waits for the hook.

    ``factory`` builds the exchange reader. The default is the read-key reader.
    Paper venues never call it. Symbol workers return frozen outcomes; this
    thread is the one that writes events, alerts, and the heartbeat.
    """
    if not write_allowed():
        logger.warning("quick guard fenced")
        return
    started = _now(clock, now_ms)
    alerts = alerter if alerter is not None else Alerter()
    mode = quick_mode_from_env()
    box = failures if failures is not None else {}
    # The caller owns this. The monitor keeps one dict for the guard lane.
    # A missing dict does not remember earlier passes (a restart starts over).
    streaks = incomplete_streak if incomplete_streak is not None else {}
    try:
        settings = _load(conn)
        if guard_mode == "on" and protect is not None:
            settings = replace(settings, guard_mode="on", protect=protect)
        _apply_busy(conn, settings.busy_ms)
    except (ValueError, TypeError, sqlite3.Error) as exc:
        logger.warning("quick guard setting failed: %s: %s", type(exc).__name__, exc)
        _safe_alert(alerts, conn, kind="settings", symbol="-", intent="-", generation=0, now_ms=started)
        alerts.flush(conn, started)
        _safe_heartbeat(
            conn, worker="guard", now_ms=started, quick_mode=mode, guard_mode=guard_mode, ok=False
        )
        return
    set_gauge("jarvise_quick_guard_mode", 1.0, mode=guard_mode)
    ok = True
    armed_count = 0
    exchange_armed = 0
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
                simulated, legacy = _split_paper_symbols(conn, venue, account_fp, symbols)
                paper_ready = (
                    guard_mode == "on"
                    and settings.protect is not None
                    and getattr(settings.protect, "_paper_reads", None) is not None
                )
                if simulated and paper_ready:
                    from jarvise_assist.quick_live.paper_venue import process_paper_triggers
                    from jarvise_assist.quick_live.protect_paper import public_paper_quote

                    process_paper_triggers(
                        conn,
                        account_fp=account_fp,
                        symbols=simulated,
                        now_ms=int(time.time() * 1000),
                        quote_fn=public_paper_quote,
                    )
                    exchange_armed += len(simulated)
                    counted, failed = _protect_exchange(
                        conn,
                        venue,
                        account_fp,
                        simulated,
                        settings,
                        clock,
                        alerts,
                        box,
                        streaks,
                        _paper_reader_factory(settings.protect),
                        started,
                        lane_work=lane_work,
                        should_stop=should_stop,
                    )
                    unknown += counted
                    if failed:
                        ok = False
                if legacy or not (simulated and paper_ready):
                    rest = legacy if simulated and paper_ready else symbols
                    _paper_symbols(
                        conn, venue, account_fp, rest, settings, started, clock, alerts, guard_mode
                    )
                    _hand_paper(conn, venue, account_fp, rest, settings, started)
                if paper_ready:
                    settled = _settle_paper_flats(conn, venue, account_fp, symbols, settings, started, clock)
                    if not settled:
                        ok = False
                continue
            exchange_armed += len(symbols)
            counted, failed = _protect_exchange(
                conn,
                venue,
                account_fp,
                symbols,
                settings,
                clock,
                alerts,
                box,
                streaks,
                factory,
                started,
                lane_work=lane_work,
                should_stop=should_stop,
            )
            unknown += counted
            if failed:
                ok = False
        # Submit all active protection first. Rediscovery never occupies a
        # protective worker and runs even when there are no armed symbols.
        if settings.protect is not None:
            _rediscover_cleaned(conn, settings, factory, alerts, _now(clock, now_ms), should_stop)
        if guard_mode != "off" and not _halted(should_stop) and write_allowed():
            from jarvise_assist.quick_live.protect_mixed_exit import recover_cleaned_notices

            recover_cleaned_notices(conn, alerts, _now(clock, now_ms))
    except (ValueError, TypeError, sqlite3.Error) as exc:
        logger.warning("quick guard pass failed: %s: %s", type(exc).__name__, exc)
        _safe_alert(alerts, conn, kind="settings", symbol="-", intent="-", generation=0, now_ms=started)
        ok = False
    finished = _now(clock, now_ms)
    duration_s = max(0.0, (finished - started) / 1000)
    set_gauge("jarvise_quick_armed_count", float(armed_count))
    set_gauge("jarvise_quick_unknown_count", float(unknown))
    set_gauge("jarvise_quick_pass_seconds", duration_s, lane="guard")
    set_gauge("jarvise_quick_weight_used", float(_weight_used(conn)))
    observe_job("quick_guard", ok=ok, duration_s=duration_s)
    if exchange_armed > 0:
        _sla_check(conn, settings.sla, exchange_armed, finished - started, finished, alerts)
    _record_guard_pass(conn, started_ms=started, finished_ms=finished, ok=ok)
    alerts.flush(conn, finished)
    _safe_heartbeat(
        conn,
        worker="guard",
        now_ms=_now(clock, finished),
        quick_mode=mode,
        guard_mode=guard_mode,
        ok=ok,
    )


def _rediscover_cleaned(
    conn: sqlite3.Connection,
    settings: _PassSettings,
    factory: ReaderFactory | None,
    alerts: Alerter,
    now_ms: int,
    should_stop: Callable[[], bool] | None,
) -> None:
    """Probe at most one symbol per guard pass. Only positive sightings matter."""
    from jarvise_assist.quick_live.protect_contract import scan_symbol_orders

    select = getattr(settings.protect, "next_cleaned_symbol", None)
    if select is None:
        return
    key = select(conn)
    if key is None or not write_allowed() or (should_stop and should_stop()):
        return
    venue, account_fp, symbol = key
    if _rate_blocked(conn, venue, now_ms, alerts):
        return
    reader = _open_reader(venue, conn, account_fp, factory, alerts, now_ms)
    if reader is None:
        return
    try:
        bound = _bind_reader(reader)
        orders, _ = strict_rows(bound.open_orders, symbol=symbol, timeout_s=settings.read_timeout_s)
        if not write_allowed() or (should_stop and should_stop()):
            return
        algos, _ = strict_rows(bound.open_algo_orders, symbol=symbol, timeout_s=settings.read_timeout_s)
        if write_allowed() and not (should_stop and should_stop()):
            scan_symbol_orders(conn, venue, account_fp, symbol, orders, algos, now_ms=now_ms)
    finally:
        _close_reader(reader)


def run_feed_lane(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    guard_mode: str = "alert",
    factory: ReaderFactory | None = None,
    alerter: Alerter | None = None,
) -> None:
    """One feed pass through ``run_feed_pass``. Nothing armed means no reader.

    The reader and its transport are bound to this thread. Ledger writes use
    this connection, which refuses them when the lane generation is stale.
    """
    if not write_allowed():
        logger.warning("quick feed fenced")
        return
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
            reader = _bind_reader(reader)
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
        logger.warning("quick feed lane failed: %s: %s", type(exc).__name__, exc)
        _safe_alert(alerts, conn, kind="settings", symbol="-", intent="-", generation=0, now_ms=now_ms)
        ok = False
        settings = None
    finished = now_ms
    if settings is not None:
        set_gauge("jarvise_quick_pass_seconds", 0.0, lane="feed")
    alerts.flush(conn, finished)
    _safe_heartbeat(conn, worker="feed", now_ms=finished, quick_mode=mode, guard_mode=guard_mode, ok=ok)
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
    incomplete_streak: dict[str, int],
    factory: ReaderFactory | None,
    now_ms: int,
    *,
    lane_work: LaneWork | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[int, bool]:
    """Read armed symbols. A file database uses a pool; each worker owns its connection.

    An in-memory database stays on this thread: a second connection would be a
    different database. That path binds one reader to this thread and does not
    share it.
    """
    path = _database_file(conn)
    if path == "":
        reader = _open_reader(venue, conn, account_fp, factory, alerts, now_ms)
        if reader is None:
            return 0, True
        bound = _bind_reader(reader)
        try:
            outcomes = []
            for symbol in symbols:
                if should_stop is not None and should_stop():
                    outcomes.append(_lane_failed(conn, venue, account_fp, symbol, settings, now_ms))
                    continue
                outcomes.append(
                    _timed_read(
                        conn,
                        bound,
                        venue,
                        account_fp,
                        symbol,
                        settings,
                        clock,
                        now_ms,
                        _now(clock, now_ms),
                    )
                )
        finally:
            _close_reader(bound)
        return _apply_outcomes(
            conn, venue, account_fp, outcomes, settings, alerts, failures, incomplete_streak, now_ms
        )
    own_work = lane_work is None
    work = lane_work if lane_work is not None else LaneWork()
    try:
        pooled = _collect_symbols(
            path,
            venue,
            account_fp,
            symbols,
            settings,
            clock,
            factory,
            now_ms,
            work,
            should_stop,
            conn,
        )
    finally:
        if own_work:
            work.shutdown()
    return _apply_outcomes(
        conn, venue, account_fp, pooled, settings, alerts, failures, incomplete_streak, now_ms
    )


def _split_paper_symbols(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    from jarvise_assist.quick_live.paper_sim import is_simulated_trade

    simulated: list[str] = []
    legacy: list[str] = []
    for symbol in symbols:
        intent_id, _state = stored_intent_state(conn, venue, account_fp, symbol)
        if intent_id is not None and is_simulated_trade(conn, intent_id):
            simulated.append(symbol)
        else:
            legacy.append(symbol)
    return tuple(simulated), tuple(legacy)


def _settle_paper_flats(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    settings: _PassSettings,
    now_ms: int,
    clock: Clock | None,
) -> bool:
    """Read and ingest settling paper generations so ``flat_seen`` / ``losses_complete`` can stamp.

    Open intents stay on the protection path. Reads run before the ingest
    transaction. A failed read leaves the slot held.
    """
    reads = getattr(settings.protect, "_paper_reads", None)
    if reads is None:
        return True
    try:
        reader = reads(conn, account_fp)
        scope = load_protect_settings(conn)
        ledger_settings = load_ledger_settings(conn)
    except (sqlite3.Error, ValueError, TypeError) as exc:
        logger.warning("quick paper settle setup failed: %s", type(exc).__name__)
        return False
    tick = clock if clock is not None else (lambda: int(time.monotonic() * 1000))
    ok = True
    for symbol in symbols:
        intent_id, _state = stored_intent_state(conn, venue, account_fp, symbol)
        if intent_id is not None:
            continue
        try:
            read = read_symbol(
                conn,
                reader,
                venue=venue,
                account_fp=account_fp,
                symbol=symbol,
                settings=scope,
                ledger_settings=ledger_settings,
                clock=tick,
                now_ms=now_ms,
            )
            if isinstance(read, LedgerResult):
                ok = False
                continue
            done = ingest_symbol_read(
                conn,
                read,
                venue=venue,
                account_fp=account_fp,
                now_ms=now_ms,
                settings=ledger_settings,
            )
        except Exception as exc:  # settle must not abort the rest of the pass
            logger.warning("quick paper settle failed: %s: %s", type(exc).__name__, exc)
            ok = False
            continue
        if not done.ok:
            ok = False
    return ok


def _paper_reader_factory(protect: Any) -> ReaderFactory:
    reads = getattr(protect, "_paper_reads", None)

    def build(venue: str, conn: sqlite3.Connection, account_fp: str) -> tuple[Any, str | None]:
        if venue != "paper" or reads is None:
            return None, "reader_unavailable"
        return reads(conn, account_fp), None

    return build


def _record_guard_pass(conn: sqlite3.Connection, *, started_ms: int, finished_ms: int, ok: bool) -> None:
    from jarvise_assist.quick_live.paper_sim import is_simulated_trade

    try:
        armed = 0
        for row in conn.execute(
            """
            SELECT intent_id FROM assist_quick_intent
            WHERE venue='paper' AND origin='quick' AND state NOT IN ('CLEANED', 'FLAT')
            """
        ):
            if is_simulated_trade(conn, str(row["intent_id"])):
                armed += 1
        if armed < 1:
            return
        with transaction(conn):
            append_event_in_tx(
                conn,
                kind="guard_pass",
                now_ms=finished_ms,
                venue="paper",
                detail={
                    "started_ms": started_ms,
                    "finished_ms": finished_ms,
                    "armed": armed,
                    "ok": ok,
                },
            )
    except (sqlite3.Error, ValueError, TypeError):
        logger.warning("quick guard pass history write failed")


def _wave_budget_s(settings: _PassSettings) -> float:
    """Seconds from submit until a symbol job is abandoned.

    Matches the wave inside ``sla_bounds``: symbol budget, then trade pages,
    then id resolution. The SLA formula and its pins are unchanged.
    """
    return float(
        settings.symbol_budget_s + settings.max_pages * settings.read_timeout_s + settings.id_resolve_budget_s
    )


def _collect_symbols(
    path: str,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    settings: _PassSettings,
    clock: Clock | None,
    factory: ReaderFactory | None,
    now_ms: int,
    work: LaneWork,
    should_stop: Callable[[], bool] | None,
    conn: sqlite3.Connection,
) -> list[_Outcome]:
    """Submit symbol jobs and keep only results that finish inside the wave.

    The cap is ``quick_guard_parallel``, including jobs already abandoned.
    A job still running at the wave budget, a skipped cap slot, a revoked
    permit, or a future that raises becomes a failed outcome built on this
    lane connection. This thread writes nothing until the caller applies them.
    """
    parent = current_write_gate()
    cap = settings.sla.parallel if settings.sla.parallel >= 1 else 1
    if settings.guard_mode == "on" and settings.protect is not None:
        # Restore tasks hold slots; the pass keeps at least the reserve.
        cap = settings.protect.pass_cap(cap)
    outcomes: list[_Outcome] = []
    done: set[str] = set()
    size = settings.wave_size if settings.wave_size >= 1 else 1
    abandon_s = _wave_budget_s(settings)
    for offset in range(0, len(symbols), size):
        if _halted(should_stop):
            break
        batch: list[tuple[str, Future[Any], JobPermit]] = []
        for symbol in symbols[offset : offset + size]:
            if _halted(should_stop):
                _abandon_batch(work, [(future, permit) for _symbol, future, permit in batch])
                batch = []
                break
            permit = JobPermit(parent)
            origin = _now(clock, now_ms)
            future = work.submit(
                cap,
                _symbol_job,
                path,
                permit,
                venue,
                account_fp,
                symbol,
                settings,
                clock,
                factory,
                now_ms,
                origin,
                work,
                cap,
            )
            if future is None:
                logger.warning("quick guard outstanding cap")
                outcomes.append(_lane_failed(conn, venue, account_fp, symbol, settings, now_ms))
                done.add(symbol)
                continue
            batch.append((symbol, future, permit))
        got, missed, halted = _await_batch(work, batch, abandon_s, should_stop)
        outcomes.extend(got)
        done.update(item.symbol for item in got)
        for symbol in missed:
            if symbol in done:
                continue
            outcomes.append(_lane_failed(conn, venue, account_fp, symbol, settings, now_ms))
            done.add(symbol)
        if halted:
            break
    for symbol in symbols:
        if symbol in done:
            continue
        outcomes.append(_lane_failed(conn, venue, account_fp, symbol, settings, now_ms))
    return outcomes


def _halted(should_stop: Callable[[], bool] | None) -> bool:
    return should_stop is not None and should_stop()


def _abandon(work: LaneWork, future: Future[Any], permit: JobPermit) -> None:
    permit.revoke()
    work.discard(future)
    logger.warning("quick guard symbol abandoned")


def _abandon_batch(work: LaneWork, batch: Sequence[tuple[Future[Any], JobPermit]]) -> None:
    for future, permit in batch:
        _abandon(work, future, permit)


def _await_batch(
    work: LaneWork,
    batch: Sequence[tuple[str, Future[Any], JobPermit]],
    budget_s: float,
    should_stop: Callable[[], bool] | None,
) -> tuple[list[_Outcome], list[str], bool]:
    pending = {future: (symbol, permit) for symbol, future, permit in batch}
    deadlines = {future: time.monotonic() + budget_s for _symbol, future, _permit in batch}
    outcomes: list[_Outcome] = []
    missed: list[str] = []
    while pending:
        if _halted(should_stop):
            for future, (symbol, permit) in list(pending.items()):
                _abandon(work, future, permit)
                missed.append(symbol)
            return outcomes, missed, True
        now = time.monotonic()
        expired = [future for future in pending if now >= deadlines[future] or not pending[future][1].allow()]
        for future in expired:
            symbol, permit = pending.pop(future)
            _abandon(work, future, permit)
            missed.append(symbol)
        if not pending:
            break
        soonest = min(deadlines[future] for future in pending)
        slice_s = min(_STOP_SLICE_S, max(0.0, soonest - time.monotonic()))
        done, _waiting = wait(set(pending), timeout=slice_s, return_when=FIRST_COMPLETED)
        for future in done:
            symbol, permit = pending.pop(future)
            outcome = _finished_outcome(work, future, permit)
            if outcome is None:
                missed.append(symbol)
            else:
                outcomes.append(outcome)
    return outcomes, missed, False


def _finished_outcome(work: LaneWork, future: Future[Any], permit: JobPermit) -> _Outcome | None:
    if not permit.allow():
        _abandon(work, future, permit)
        return None
    try:
        outcome = work.take(future)
    except Exception as exc:
        logger.warning("quick guard symbol failed: %s: %s", type(exc).__name__, exc)
        return None
    if not permit.allow() or not isinstance(outcome, _Outcome):
        logger.warning("quick guard symbol fenced")
        return None
    return outcome


def _symbol_job(
    path: str,
    permit: JobPermit,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock | None,
    factory: ReaderFactory | None,
    now_ms: int,
    origin_ms: int,
    work: LaneWork,
    cap: int,
) -> _Outcome:
    """One symbol on a worker thread. The connection, reader, and transport are created here."""
    ctx = push_write_gate(permit)
    conn: sqlite3.Connection | None = None
    try:
        conn = open_owned(Path(path), permit, migrate_schema=False)
        _apply_busy(conn, settings.busy_ms)
        build = factory if factory is not None else default_reader_factory
        try:
            reader, reason = build(venue, conn, account_fp)
        except Exception as exc:
            logger.warning("quick reader open failed: %s: %s", type(exc).__name__, exc)
            reader, reason = None, "reader_unavailable"
        if reader is None:
            kind = reason if reason in {"credential_mismatch", "reader_unavailable"} else "reader_unavailable"
            return _Outcome(symbol, (), 0, True, (), kind)
        bound = _bind_reader(reader)
        try:
            return _timed_read(
                conn,
                bound,
                venue,
                account_fp,
                symbol,
                settings,
                clock,
                now_ms,
                origin_ms,
                _symbol_fan(path, permit, venue, account_fp, settings, build, work, cap),
            )
        finally:
            _close_reader(bound)
    except Exception as exc:
        logger.warning("quick guard symbol failed: %s: %s", type(exc).__name__, exc)
        raise
    finally:
        if conn is not None:
            conn.close()
        pop_write_gate(ctx)


def _symbol_fan(
    path: str,
    permit: JobPermit,
    venue: str,
    account_fp: str,
    settings: _PassSettings,
    build: ReaderFactory,
    work: LaneWork,
    cap: int,
) -> Any:
    """A read fan for one symbol job, or None to keep the serial reads.

    Only the protective mode (``on`` with a hook that asks for it) fans out.
    The alert-only pass is unchanged. The fan opens its own connection and
    reader on each worker thread, so nothing of this thread's is shared.
    """
    if venue == "paper":
        return None
    if settings.guard_mode != "on" or settings.protect is None:
        return None
    if not getattr(settings.protect, "concurrent_reads", False):
        return None
    from jarvise_assist.quick_live.protect_reads import ReadFan

    return ReadFan(
        db_path=path,
        venue=venue,
        account_fp=account_fp,
        factory=build,
        parent=permit,
        work=work.read_work(),
        cap=4 * cap,
    )


def _timed_read(
    conn: sqlite3.Connection,
    reader: GuardReader,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock | None,
    now_ms: int,
    origin_ms: int,
    fan: Any = None,
) -> _Outcome:
    began = _now(clock, now_ms)
    outcome = _read_symbol(conn, reader, venue, account_fp, symbol, settings, clock, now_ms, origin_ms, fan)
    ended = _now(clock, began)
    latency = max(0, ended - began)
    set_gauge("jarvise_quick_symbol_read_seconds", latency / 1000, symbol=symbol)
    set_gauge("jarvise_quick_detect_latency_seconds", latency / 1000, symbol=symbol)
    return replace(outcome, latency_ms=latency)


def _apply_outcomes(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    outcomes: list[_Outcome],
    settings: _PassSettings,
    alerts: Alerter,
    failures: dict[str, int],
    incomplete_streak: dict[str, int],
    now_ms: int,
) -> tuple[int, bool]:
    unknown = 0
    failed = False
    told: set[str] = set()
    for outcome in outcomes:
        if not write_allowed():
            logger.warning("quick guard fenced")
            return unknown, failed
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
            if count >= settings.fail_passes:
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
        _alert_actions(
            alerts,
            conn,
            outcome.actions,
            ended,
            incomplete_streak=incomplete_streak,
            streak_key=key,
            incomplete_grace=settings.incomplete_grace,
        )
        _unknown_age(
            alerts,
            conn,
            outcome.aged,
            outcome.symbol,
            ended,
            settings.unknown_alert_s,
            outcome.intent_id or "-",
        )
        _hand_to_protect(conn, venue, account_fp, outcome, settings, ended)
    return unknown, failed


def _hand_to_protect(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    outcome: _Outcome,
    settings: _PassSettings,
    now_ms: int,
) -> None:
    """Start the PR-4b task for a symbol that needs one. Never waits and never raises.

    A symbol with no actions still reaches the hook: an owner request (release
    or legacy re-arm) is stored in the database and is picked up here.
    """
    if outcome.failed or settings.guard_mode != "on" or settings.protect is None:
        return
    try:
        if outcome.parents and outcome.intent_id:
            from jarvise_assist.quick_live.protect_contract import observe_parents

            observe_parents(
                conn, venue, account_fp, outcome.symbol, outcome.intent_id, outcome.parents, now_ms
            )
        actions = (*outcome.actions, *outcome.hook_only)
        settings.protect.on_outcome(conn, venue, account_fp, outcome.symbol, actions, now_ms)
    except Exception as exc:  # the read pass must finish whatever the hook does
        logger.warning("quick guard hook failed: %s: %s", type(exc).__name__, exc)


def _hand_paper(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbols: tuple[str, ...],
    settings: _PassSettings,
    now_ms: int,
) -> None:
    """Start the dry-run checkpoint task for each paper symbol. Never waits, never raises.

    The task runs on the pool with its own connection and reads from the stored
    paper rows. It can only reach ``PaperAdapter``: the route is ``paper`` or
    nothing (``protect_gate``), and a task never builds a signed adapter for it.
    """
    if settings.guard_mode != "on" or settings.protect is None:
        return
    start = getattr(settings.protect, "on_paper_symbol", None)
    if start is None:
        return
    for symbol in symbols:
        try:
            start(conn, venue, account_fp, symbol, now_ms)
        except Exception as exc:  # the read pass finishes whatever the hook does
            logger.warning("quick guard paper hook failed: %s: %s", type(exc).__name__, exc)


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
    # Actions for the protective hook only (never recorded or alerted).
    hook_only: tuple[GuardAction, ...] = ()
    # Workers return immutable evidence. Only the admitted outcome may write it.
    intent_id: str | None = None
    parents: tuple[OrderAnswer, ...] = ()


def _read_symbol(
    conn: sqlite3.Connection,
    reader: GuardReader,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock | None,
    now_ms: int,
    origin_ms: int,
    fan: Any = None,
) -> _Outcome:
    tick = clock if clock is not None else (lambda: now_ms)
    book = _book_snapshot(conn, venue, account_fp, symbol, tick(), settings.core)
    # Base reads share the symbol budget, and that budget starts at submit.
    base_budget = settings.symbol_budget_s * 1000
    orders: list[dict[str, Any]] | None
    algos: list[dict[str, Any]] | None
    if fan is not None:
        # §3.5.1: positionRisk, openOrders and openAlgoOrders at the same time,
        # each on its own thread-owned reader. Every userTrades page is read
        # serially on this thread afterwards (``_trades_complete``).
        timeout_s = _timeout(settings, tick, origin_ms, base_budget)
        if timeout_s is None:
            return _failed_outcome(book, settings)
        fanned = _fan_base(
            fan,
            symbol,
            timeout_s,
            max(0, base_budget - (tick() - origin_ms)),
        )
        if fanned is None or _budget_spent(tick, origin_ms, base_budget):
            return _failed_outcome(book, settings)
        positions, orders, algos = fanned
    else:
        positions, pos_ok = _call(
            reader.position_risk, symbol=symbol, timeout_s=_timeout(settings, tick, origin_ms, base_budget)
        )
        if not pos_ok or _budget_spent(tick, origin_ms, base_budget):
            return _failed_outcome(book, settings)
        orders = _read_book(reader, symbol, _timeout(settings, tick, origin_ms, base_budget), algo=False)
        if orders is None or _budget_spent(tick, origin_ms, base_budget):
            return _failed_outcome(book, settings)
        algos = _read_book(reader, symbol, _timeout(settings, tick, origin_ms, base_budget), algo=True)
        if algos is None or _budget_spent(tick, origin_ms, base_budget):
            return _failed_outcome(book, settings)
    parents = [
        item for row in algos if (item := validate_answer(row, symbol, algo=True)) and item.trigger_evidence
    ]
    stops, working = _parse_orders(orders, algos, now_ms=tick())
    last: Decimal | None = None
    acquired_ms: int | None = None
    if _needs_last(stops):
        timeout_s = _timeout(settings, tick, origin_ms, base_budget)
        if timeout_s is None:
            return _failed_outcome(book, settings)
        try:
            last = reader.last_price(symbol, timeout_s=timeout_s)
        except (QuickReadError, TimeoutError, OSError):
            last = None
        if last is not None:
            acquired_ms = tick()
    trade_origin = tick()
    trade_budget = settings.max_pages * settings.read_timeout_s * 1000
    trades_complete = _trades_complete(
        reader,
        conn,
        venue,
        account_fp,
        symbol,
        settings,
        tick,
        trade_origin,
        trade_budget,
        strict=fan is not None,
    )
    if fan is not None and trades_complete is None:
        return _failed_outcome(book, settings)
    complete = trades_complete is True
    mark, qty, side, entry = _position_fields(list(positions or []))
    resolve_origin = tick()
    attempts, aged, unknown = _query_attempts(
        conn, reader, venue, account_fp, symbol, settings, tick, resolve_origin, parents
    )
    resolve_budget = settings.id_resolve_budget_s * 1000
    working = _query_expired(reader, symbol, working, settings, tick, resolve_origin, resolve_budget)
    decided_ms = tick()
    last_age = None if last is None or acquired_ms is None else max(0, decided_ms - acquired_ms)
    # Several non-zero rows (hedge, or more than one position) leave quantity
    # unknown. That is a failed read: the heartbeat must not advance.
    hedged = qty is None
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
        pending=book.pending,
        conflict=book.conflict,
        attributed=settings.guard_mode == "on" and settings.protect is not None and complete,
        exchange_side=side,
        bot_side=book.side,
    )
    # A side mismatch goes to the protective hook only, as one more action. It is
    # not recorded and not alerted here, so alert mode is exactly as before.
    hook_only: tuple[GuardAction, ...] = ()
    if side_mismatch(snap):
        hook_only = (GuardAction(ALERT_ONLY, symbol, SIDE_MISMATCH, snap.intent_id, snap.generation),)
    return _Outcome(
        symbol,
        decide(snap, settings.core),
        unknown,
        hedged,
        tuple(aged),
        hook_only=hook_only,
        intent_id=book.intent_id,
        parents=tuple(parents),
    )


def _read_book(
    reader: GuardReader, symbol: str, timeout_s: int | None, *, algo: bool
) -> list[dict[str, Any]] | None:
    """Even a reader that ignores strict mode must never turn a bad row into absence."""
    method = reader.open_algo_orders if algo else reader.open_orders
    rows, ok = strict_rows(method, symbol=symbol, timeout_s=timeout_s)
    if not ok or rows is None:
        return None
    try:
        return _strict_book(rows, symbol, algo=algo)
    except QuickReadError:
        return None


def _fan_base(
    fan: Any,
    symbol: str,
    timeout_s: int,
    budget_ms: int,
) -> tuple[list[Any], list[Any], list[Any]] | None:
    """The three base reads at once. None when any read fails or misses its budget."""
    jobs: dict[str, Callable[[Any], Any]] = {
        "position": lambda r: r.position_risk(symbol=symbol, timeout_s=timeout_s),
        "orders": lambda r: _read_book(r, symbol, timeout_s, algo=False),
        "algos": lambda r: _read_book(r, symbol, timeout_s, algo=True),
    }
    results, _local = fan.run(jobs, budget_s=budget_ms / 1000)
    for name in jobs:
        if not results[name].ok or not isinstance(results[name].value, list):
            return None
    return (
        list(results["position"].value or []),
        list(results["orders"].value or []),
        list(results["algos"].value or []),
    )


def _lane_failed(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    now_ms: int,
) -> _Outcome:
    """A symbol this pass did not finish. Built on the lane connection."""
    book = _book_snapshot(conn, venue, account_fp, symbol, now_ms, settings.core)
    return _failed_outcome(book, settings)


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
    """Seconds for one read, or None when the budget is already spent.

    A leftover under one second still returns one second. The default id
    budget is one second, and treating anything under 1000 ms as spent skipped
    every expired-order query after the first millisecond. The result is also
    capped by the whole seconds still inside the budget and by the read timeout.
    """
    remaining = budget_ms - (clock() - start)
    if remaining <= 0:
        return None
    seconds = remaining // 1000
    if seconds < 1:
        seconds = 1
    return min(settings.read_timeout_s, seconds)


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
    pending = False
    conflict = False
    if chosen is not None:
        pending = bool(chosen.pending)
        conflict = bool(chosen.ref_conflict)
    if _symbol_named(view.unresolved_symbols, symbol):
        pending = True
    if _symbol_named(view.contradicted_symbols, symbol):
        conflict = True
    return GuardSnapshot(
        symbol=symbol,
        phase=phase,
        side=side,
        bot_qty=abs(view.open_qty(symbol)),
        exchange_qty=None,
        intent_id=intent_id,
        generation=generation,
        exchange_known=False,
        pending=pending,
        conflict=conflict,
    )


def _symbol_named(names: frozenset[str], symbol: str) -> bool:
    wanted = symbol.upper()
    return any(str(name).upper() == wanted for name in names)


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
    *,
    strict: bool = False,
) -> bool | None:
    """True for no new trades, False for new trades, None when the read was incomplete."""
    cursor = _trade_cursor(conn, venue, account_fp, symbol)
    saw_trade = False
    for _page in range(settings.max_pages):
        timeout_s = _timeout(settings, clock, start, budget_ms)
        if timeout_s is None:
            return None
        try:
            rows = reader.user_trades(
                symbol=symbol, from_id=cursor, limit=settings.page_limit, timeout_s=timeout_s
            )
        except (QuickReadError, TimeoutError, OSError, TypeError):
            return None
        if strict and (type(rows) is not list or _budget_spent(clock, start, budget_ms)):
            return None
        # A short page is the end of the HTTP stream, not an ownership proof.
        # Any fetched trade stays unattributed until 4b, so it cannot complete
        # the checkpoint. An empty short page is the proof that nothing new arrived.
        if rows:
            saw_trade = True
        if len(rows) < settings.page_limit:
            return not saw_trade
        last_id = _trade_id(rows[-1])
        if last_id is None:
            return None
        cursor = last_id + 1
    return None


def _query_attempts(
    conn: sqlite3.Connection,
    reader: GuardReader,
    venue: str,
    account_fp: str,
    symbol: str,
    settings: _PassSettings,
    clock: Clock,
    start: int,
    parents: list[OrderAnswer] | None = None,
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
        timeout_s = _timeout(settings, clock, start, resolve_ms)
        if timeout_s is None:
            found.append(AttemptView(str(row["attempt_id"]), str(row["state"])))
            continue
        if row["leg"] == "cancel":
            # A DELETE has no venue order under its synthetic client id.
            # Only reconcile_cancels can resolve it, by the original target.
            found.append(AttemptView(str(row["attempt_id"]), str(row["state"])))
            continue
        status, qty = _query_one(
            reader, symbol, str(row["client_order_id"]), str(row["leg"]), timeout_s, parents
        )
        found.append(AttemptView(str(row["attempt_id"]), str(row["state"]), status, qty))
    return found, aged, unknown


def _query_one(
    reader: GuardReader,
    symbol: str,
    client_id: str,
    leg: str,
    timeout_s: int,
    parents: list[OrderAnswer] | None = None,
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
    answer = validate_answer(body, symbol, algo=leg in {"sl", "tp1", "tp2"}, client_id=client_id)
    if answer is None:
        return None, None
    if parents is not None and leg in {"sl", "tp1", "tp2"} and answer.trigger_evidence:
        parents.append(answer)
    qty = body.get("executedQty") or body.get("cumQty") or body.get("actualQty")
    return (answer.status, None if qty is None else str(qty))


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
                    working_type=_working_type(row.get("workingType")),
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
    held: list[tuple[Decimal | None, Decimal, str, Decimal]] = []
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
            mark = _decimal(row.get("markPrice"))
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
    if not write_allowed():
        logger.warning("quick guard event fenced")
        return
    interesting = [item for item in actions if item.kind != RESUME]
    if not interesting:
        return
    signature = _event_signature(interesting)
    once = all(item.reason == "paper_no_exchange" for item in interesting)
    head = interesting[0]
    if not _event_due(
        conn,
        kind="guard_would_act",
        venue=venue,
        symbol=head.symbol,
        signature=signature,
        now_ms=now_ms,
        once=once,
    ):
        return
    detail: dict[str, object] = {
        "actions": [{"kind": item.kind, "reason": item.reason} for item in actions],
        "detect_latency_ms": str(latency_ms),
        "signature": signature,
    }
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
    except (sqlite3.Error, ValueError) as exc:
        if "fenced" in str(exc) or not write_allowed():
            logger.warning("quick guard event fenced")
            return
        logger.warning("quick guard event failed: %s: %s", type(exc).__name__, exc)


def _covered_but_blocked(actions: tuple[GuardAction, ...]) -> bool:
    """A covering stop whose resume is blocked. Not a missing stop."""
    reasons = {item.reason for item in actions}
    if "incomplete_checkpoint" not in reasons or "unprotected" in reasons:
        return False
    return all(item.kind != REPLACE_STOP for item in actions)


def _alert_actions(
    alerts: Alerter,
    conn: sqlite3.Connection,
    actions: tuple[GuardAction, ...],
    now_ms: int,
    *,
    incomplete_streak: dict[str, int] | None = None,
    streak_key: str = "",
    incomplete_grace: int | None = None,
) -> None:
    mapping = {
        REPLACE_STOP: "unprotected",
        CLOSE: "crossed",
        SETTLE: "book_flat",
        ALERT_ONLY: None,
        QUERY: None,
    }
    box = incomplete_streak if incomplete_streak is not None else {}
    key = streak_key or (actions[0].symbol if actions else "")
    grace = (
        incomplete_grace if incomplete_grace is not None else inert_int("quick_guard_incomplete_grace_passes")
    )
    covered_block = _covered_but_blocked(actions)
    if covered_block:
        box[key] = box.get(key, 0) + 1
    elif key:
        box[key] = 0
    hold_incomplete = covered_block and box.get(key, 0) < grace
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
        if kind == "paper_no_exchange":
            continue
        if hold_incomplete and kind == "incomplete_checkpoint":
            continue
        _safe_alert(
            alerts,
            conn,
            kind=kind,
            symbol=action.symbol,
            intent=action.intent_id or "-",
            generation=action.generation,
            now_ms=now_ms,
            once=kind == "unarmed",
        )


def _unknown_age(
    alerts: Alerter,
    conn: sqlite3.Connection,
    ages: tuple[int, ...],
    symbol: str,
    now_ms: int,
    threshold_s: int,
    intent: str,
) -> None:
    if any(age >= threshold_s * 1000 for age in ages):
        _safe_alert(alerts, conn, kind="unknown", symbol=symbol, intent=intent, generation=0, now_ms=now_ms)


def _sla_check(
    conn: sqlite3.Connection,
    settings: SlaInputs,
    armed: int,
    elapsed_ms: int,
    now_ms: int,
    alerts: Alerter,
) -> None:
    """Compare the measured gap plus this pass with the formula's gap+pass.

    ``armed`` is the exchange-armed count. Paper symbols are not part of N.
    """
    if type(armed) is not int or armed < 1:
        return
    bounds = sla_bounds(settings, armed)
    # Gap is the time before this pass. Adding elapsed on top of a gap that
    # already ends at ``now_ms`` would count the pass twice.
    gap_at = now_ms - max(0, elapsed_ms)
    measured = _measured_gap_ms(conn, gap_at, settings.interval_s) + max(0, elapsed_ms)
    if measured <= bounds.gap_pass_ms:
        return
    signature = "sla_breach"
    if _event_due(
        conn,
        kind="sla_breach",
        venue=None,
        symbol=None,
        signature=signature,
        now_ms=now_ms,
        once=False,
    ):
        try:
            with transaction(conn):
                append_event_in_tx(
                    conn,
                    kind="sla_breach",
                    now_ms=now_ms,
                    detail={
                        "detect_latency_ms": str(elapsed_ms),
                        "measured_gap_pass_ms": str(measured),
                        "gap_pass_ms": str(bounds.gap_pass_ms),
                        "armed": str(armed),
                        "signature": signature,
                    },
                )
        except (sqlite3.Error, ValueError) as exc:
            logger.warning("quick sla event failed: %s: %s", type(exc).__name__, exc)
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
        generation = _ledger_position_gen(conn, venue, account_fp, symbol)
        if generation is None:
            logger.warning("quick unarmed generation unavailable: %s", symbol)
            continue
        actions = decide(
            GuardSnapshot(
                symbol=symbol,
                phase="OPEN",
                side="long",
                bot_qty=Decimal("0"),
                exchange_qty=abs(qty),
                generation=generation,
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
    except Exception as exc:
        logger.warning("quick reader open failed: %s: %s", type(exc).__name__, exc)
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
    # Alert-only width is the full parallel pool. The reserve is for 4b restores.
    wave = sla.parallel if sla.parallel >= 1 else 1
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
        incomplete_grace=_setting_int(conn, "quick_guard_incomplete_grace_passes"),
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


def _working_type(raw: object) -> str:
    """Missing ``workingType`` is unknown and is not coverage."""
    if raw is None:
        return ""
    text = str(raw).strip().upper()
    if text == "":
        return ""
    return text


def _event_signature(actions: Sequence[GuardAction]) -> str:
    parts = sorted(f"{item.kind}|{item.reason}|{item.intent_id or '-'}" for item in actions)
    return ",".join(parts)


def _event_due(
    conn: sqlite3.Connection,
    *,
    kind: str,
    venue: str | None,
    symbol: str | None,
    signature: str,
    now_ms: int,
    once: bool,
) -> bool:
    """True when the lane should append this event.

    The last row is read on the caller's connection, which is the lane's.
    A restart re-derives the same answer from that row. ``once`` never repeats
    the same signature. Other events repeat after ``quick_alert_repeat_min``.
    """
    try:
        if kind == "sla_breach":
            row = conn.execute(
                """
                SELECT detail_json, created_at_ms FROM assist_quick_event
                WHERE kind=?
                ORDER BY id DESC
                LIMIT 1
                """,
                (kind,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT detail_json, created_at_ms FROM assist_quick_event
                WHERE kind=? AND venue=? AND symbol=?
                ORDER BY id DESC
                LIMIT 1
                """,
                (kind, venue, symbol),
            ).fetchone()
    except sqlite3.Error as exc:
        logger.warning("quick event read failed: %s: %s", type(exc).__name__, exc)
        return True
    if row is None:
        return True
    previous = _stored_signature(row["detail_json"])
    if previous != signature:
        return True
    if once:
        return False
    try:
        window = _setting_int(conn, "quick_alert_repeat_min") * 60_000
    except (ValueError, TypeError, sqlite3.Error):
        window = inert_int("quick_alert_repeat_min") * 60_000
    return now_ms - int(row["created_at_ms"]) >= window


def _stored_signature(detail_json: object) -> str | None:
    if detail_json is None:
        return None
    try:
        detail = json.loads(str(detail_json))
    except json.JSONDecodeError:
        return None
    if isinstance(detail, dict) and type(detail.get("signature")) is str:
        return str(detail["signature"])
    return None


def _measured_gap_ms(conn: sqlite3.Connection, now_ms: int, interval_s: int) -> int:
    """Milliseconds since the previous guard heartbeat, or one interval."""
    try:
        row = conn.execute("SELECT last_ok_ms FROM assist_quick_heartbeat WHERE worker='guard'").fetchone()
    except sqlite3.Error as exc:
        logger.warning("quick heartbeat read failed: %s: %s", type(exc).__name__, exc)
        return interval_s * 1000
    if row is None or row["last_ok_ms"] is None:
        return interval_s * 1000
    previous = int(row["last_ok_ms"])
    if previous <= 0 or previous > now_ms:
        return interval_s * 1000
    return now_ms - previous


def _ledger_position_gen(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> int | None:
    """Latest identity ``position_gen`` for this symbol. None when the ledger has none."""
    try:
        row = conn.execute(
            """
            SELECT position_gen FROM assist_quick_identity
            WHERE venue=? AND account_fp=? AND symbol=?
            ORDER BY position_gen DESC
            LIMIT 1
            """,
            (venue, account_fp, symbol),
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning("quick unarmed generation read failed: %s: %s", type(exc).__name__, exc)
        return None
    if row is None or row["position_gen"] is None:
        return None
    try:
        generation = int(row["position_gen"])
    except (TypeError, ValueError):
        return None
    if generation < 0:
        return None
    return generation


def _safe_alert(
    alerts: Alerter,
    conn: sqlite3.Connection,
    *,
    kind: str,
    symbol: str,
    intent: str,
    generation: int,
    now_ms: int,
    once: bool = False,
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
            defer=True,
            once=once,
        )
    except (ValueError, sqlite3.Error, TypeError) as exc:
        logger.warning("quick alert failed: %s: %s", type(exc).__name__, exc)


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
        self,
        *,
        symbol: str,
        orig_client_order_id: str | None = None,
        order_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        if order_id is not None:
            return self._call(self._reader.query_order, timeout_s, symbol=symbol, order_id=order_id)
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

    def public_read(self, path: str, pairs: Any = (), *, timeout_s: int | None = None) -> Any:
        """Unsigned klines and mark reads (PR-5b) on this reader's own stamped venue transport."""
        return self._reader._transport.public_read(path, pairs, timeout_s=timeout_s)

    def last_price(self, symbol: str, *, timeout_s: int = 3) -> Decimal | None:
        body = self._reader._transport.public_read(
            "/fapi/v1/ticker/price",
            [("symbol", symbol)],
            timeout_s=timeout_s,
        )
        if not isinstance(body, dict):
            return None
        return _decimal(body.get("price"))

    def mark_price(self, symbol: str) -> Decimal:
        return self._reader.mark_price(symbol)

    def book(self, symbol: str) -> tuple[Decimal, Decimal]:
        return self._reader.book(symbol)

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self._reader.usdt_wallet_and_available()

    def symbol_filters(self, symbol: str) -> Any:
        return self._reader.symbol_filters(symbol)

    def maint_margin_ratio(self, symbol: str) -> Decimal:
        return self._reader.maint_margin_ratio(symbol)

    def close(self) -> None:
        self._reader.close()

    def _call(self, method: Callable[..., Any], timeout_s: int, **kwargs: Any) -> Any:
        token = _TIMEOUT.set(timeout_s)
        try:
            return method(**kwargs)
        finally:
            _TIMEOUT.reset(token)
