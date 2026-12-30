"""Task selection and the isolated restore pool (spec §3.5.6, §3.5.8).

The fixed-rate read pass never writes. When it sees a symbol that needs a
protective write it calls ``ProtectHooks.on_outcome``, which starts one task on
its own thread with its own connection and reader, then returns at once. A
slow or stuck venue write therefore cannot hold up the next pass.

Capacity: at most ``min(quick_restore_max_parallel, quick_guard_parallel -
quick_guard_pass_reserve)`` tasks run, and ``pass_cap`` tells the read pass how
many of its own slots stay free. One task per symbol: a second request for a
symbol that already has a task is dropped, because the running task re-reads
the exchange itself and decides from that.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live.alerts import Alerter, current_write_gate
from jarvise_assist.quick_live.guard_core import (
    ALERT_ONLY,
    CLOSE,
    REPLACE_STOP,
    SETTLE,
    GuardAction,
    GuardCoreSettings,
)
from jarvise_assist.quick_live.owner_actions import pending_owner_request
from jarvise_assist.quick_live.protect_core import (
    ProtectCtx,
    load_protect_settings,
    release_task_lease,
    stored_intent_state,
)
from jarvise_assist.quick_live.protect_gate import ROUTE_PAPER, WriteRoute, route_from_env

logger = logging.getLogger(__name__)

TASK_RESTORE = "restore"
TASK_CLOSE = "close"
TASK_SETTLE = "settle"
TASK_OWNER = "owner"
TASK_EVIDENCE = "evidence"
TASK_PAPER = "paper"
TASK_LADDER = "ladder"
TASK_MANAGE = "manage"
TASK_MIXED_EXIT = "mixed_exit"
TASK_RELEASED = "released"
# An open cleanup obligation (I5). Chosen first, never gated by the task kind,
# an owner request or an alert.
TASK_CLEANUP = "cleanup"

_PRIORITY = {
    TASK_CLEANUP: 0,
    TASK_RESTORE: 0,
    TASK_CLOSE: 0,
    TASK_SETTLE: 1,
    TASK_EVIDENCE: 1,
    TASK_OWNER: 2,
    TASK_LADDER: 3,
    TASK_MANAGE: 3,
    TASK_MIXED_EXIT: 0,
    TASK_RELEASED: 1,
    TASK_PAPER: 3,
}
_SETTLE_STATES = frozenset({"EXITING", "SETTLING", "SETTLE_PENDING"})
_EVIDENCE_STATES = frozenset({"OPEN", "PROTECTED"})
# What asks for the evidence task. ``side_mismatch`` is the hook-only claim the
# read pass makes when the venue side is not the proved bot side (even when the
# position looks covered). ``no_bot_qty`` is a venue position with no bot
# quantity under an open intent: owner-only, or a ledger gap. Each is only a
# claim; the task takes two fresh checkpoints before it writes anything.
_EVIDENCE_REASONS = frozenset({"incomplete_checkpoint", "side_mismatch", "no_bot_qty"})
_FAST_LANE_STATES = frozenset({"WORKING_LIMIT"})
_HOLD_STATES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED"})

WriterFactory = Callable[[str, sqlite3.Connection, str], tuple[Any, str | None]]
ReaderFactory = Callable[[str, sqlite3.Connection, str], tuple[Any, str | None]]


@dataclass(frozen=True)
class Task:
    kind: str
    venue: str
    account_fp: str
    symbol: str
    intent_id: str
    immediate: bool = False
    gate: Any = field(default=None, compare=False)
    # The episode token the task was chosen in. ``run_task`` refuses a task whose
    # token moved (except cleanup), and every write and transition re-checks it.
    token: contract.EpisodeToken | None = field(default=None, compare=False)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.venue, self.account_fp, self.symbol)


def choose_task(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    actions: Sequence[GuardAction],
    *,
    now_ms: int | None = None,
    manage: bool = False,
) -> Task | None:
    """Which protective task, if any, one symbol's decided actions call for.

    The stored lifecycle state wins: a SETTLING intent settles, and a released,
    detached or quarantined intent is never restored or closed by the guard.
    ``manage`` (PR-5b, off unless the guard turns it on) adds the manage task
    after every protective need and before the ladder.
    """
    # CLEANED is omitted from stored_intent_state. A reappearing order from
    # such an intent still has priority over a newer intent on the symbol.
    for row in conn.execute(
        """SELECT DISTINCT i.intent_id FROM assist_quick_intent i
           JOIN assist_quick_event e ON e.intent_id=i.intent_id
           WHERE i.venue=? AND i.account_fp=? AND i.symbol=? AND i.origin='quick'
             AND e.kind IN ('protect_obligation','protect_mixed_exit') ORDER BY i.intent_id""",
        (venue, account_fp, symbol),
    ):
        owed = str(row["intent_id"])
        if contract.obligation_open(conn, owed):
            return Task(
                TASK_CLEANUP,
                venue,
                account_fp,
                symbol,
                owed,
                immediate=True,
                token=contract.token_for(conn, owed),
            )
    intent_id, state = stored_intent_state(conn, venue, account_fp, symbol)
    if intent_id is None:
        for item in actions:
            if item.intent_id:
                intent_id = item.intent_id
                break
    if intent_id is not None and state is None:
        held = conn.execute(
            "SELECT state FROM assist_quick_intent WHERE intent_id=?",
            (intent_id,),
        ).fetchone()
        state = None if held is None else str(held["state"])
    if intent_id is None or state == "CLEANED":
        return None
    if state in _FAST_LANE_STATES:
        # The limit fast lane (PR-6) owns a working limit. No protective task
        # starts on one: it holds no bot quantity and nothing here may send on it.
        return None
    token = contract.token_for(conn, intent_id)
    chosen = _choose(conn, venue, account_fp, symbol, intent_id, state, actions, now_ms=now_ms, manage=manage)
    if chosen is None:
        return None
    return replace(chosen, token=token)


def _choose(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    state: str | None,
    actions: Sequence[GuardAction],
    *,
    now_ms: int | None,
    manage: bool,
) -> Task | None:
    kinds = {item.kind for item in actions}
    if contract.obligation_open(conn, intent_id):
        return Task(TASK_CLEANUP, venue, account_fp, symbol, intent_id, immediate=True)
    if state in _SETTLE_STATES:
        return Task(TASK_SETTLE, venue, account_fp, symbol, intent_id, immediate=True)
    request = pending_owner_request(conn, intent_id)
    wanted = request[0] if request is not None else None
    if state in _HOLD_STATES:
        # A legacy re-arm is the one owner request a held intent acts on.
        if wanted == "rearm":
            return Task(TASK_OWNER, venue, account_fp, symbol, intent_id, immediate=True)
        if state == "RELEASED_OPEN":
            return Task(TASK_RELEASED, venue, account_fp, symbol, intent_id)
        if SETTLE in kinds:
            return Task(TASK_SETTLE, venue, account_fp, symbol, intent_id)
        return None
    # Mixed exit sits after hold/settle handling and before close, restore,
    # manage and ladder, so no other writer can place, move or resize a bot
    # order while the exit is pending. A flip reports ``side_mismatch`` and
    # stays on the evidence path. The check is database-only.
    from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_due

    if intent_id is not None and mixed_exit_due(conn, venue, account_fp, symbol, intent_id, state, actions):
        return Task(TASK_MIXED_EXIT, venue, account_fp, symbol, intent_id, immediate=True)
    if CLOSE in kinds:
        return Task(TASK_CLOSE, venue, account_fp, symbol, intent_id, immediate=True)
    # The read pass cannot finish a checkpoint while a trade is newer than the
    # ledger, so it reports ``unprotected`` instead of REPLACE_STOP. The task
    # takes its own exhaustive checkpoint and decides from that, never from
    # this report.
    unprotected = any(item.kind == ALERT_ONLY and item.reason == "unprotected" for item in actions)
    if REPLACE_STOP in kinds or unprotected:
        return Task(TASK_RESTORE, venue, account_fp, symbol, intent_id)
    if SETTLE in kinds:
        return Task(TASK_SETTLE, venue, account_fp, symbol, intent_id)
    # The read pass carries the venue side apart from the bot side and reports a
    # mismatch (or no bot quantity, or an unfinished checkpoint) as a claim. The
    # evidence task takes its own two reads and acts only on a confirmed
    # contradiction (otherwise it writes nothing).
    unclear = any(item.kind == ALERT_ONLY and item.reason in _EVIDENCE_REASONS for item in actions)
    if unclear and state in _EVIDENCE_STATES:
        return Task(TASK_EVIDENCE, venue, account_fp, symbol, intent_id)
    # A release waits for every protective need above: it never runs on a symbol
    # that is uncovered or closing, and a pending one resumes here each pass.
    if wanted == "release":
        return Task(TASK_OWNER, venue, account_fp, symbol, intent_id, immediate=True)
    # PR-5a: the take-profit ladder comes last, only on a covered OPEN/PROTECTED
    # intent, and only when the ledger or our attempts moved since its last look
    # (a database check; it starts no read of its own).
    from jarvise_assist.quick_live.protect_ladder import ladder_due

    if manage and now_ms is not None:
        from jarvise_assist.quick_live.protect_manage import manage_due

        if manage_due(conn, venue, account_fp, symbol, intent_id, state, kinds, now_ms):
            return Task(TASK_MANAGE, venue, account_fp, symbol, intent_id, immediate=True)
    if ladder_due(conn, venue, account_fp, symbol, intent_id, state, list(actions)):
        return Task(TASK_LADDER, venue, account_fp, symbol, intent_id, immediate=True)
    return None


def run_task(ctx: ProtectCtx, kind: str) -> str:
    """Run one task on a prepared context. Returns the result status token.

    The task's episode token is checked first (a moved token writes nothing,
    except for cleanup). An open obligation is serviced before any task body; while
    it stays open only the owner task (to record a refused rearm) still runs.
    """
    ctx.cancelled_targets.clear()
    if kind == TASK_CLEANUP or ctx.bound is None:
        ctx.bound = contract.current_token(ctx)
    try:
        if contract.stale(ctx):
            contract.emit_contract(ctx, "stale_task", task=kind)
            return "stale_task"
        if contract.obligation_open(ctx.conn, ctx.intent_id):
            pending = pending_owner_request(ctx.conn, ctx.intent_id)
            if pending and pending[0] == "rearm":
                from jarvise_assist.quick_live.protect_settle import _rearm_waiting

                _rearm_waiting(ctx)
            return contract.service_obligation(ctx).status
        return _run_body(ctx, kind)
    except contract.TransitionRefused as refused:
        contract.emit_contract(ctx, "transition_refused", task=kind, reason=refused.reason)
        return refused.reason
    finally:
        release_task_lease(ctx)


def _run_body(ctx: ProtectCtx, kind: str) -> str:
    from jarvise_assist.quick_live.protect_close import close_bot
    from jarvise_assist.quick_live.protect_restore import restore_stop
    from jarvise_assist.quick_live.protect_settle import run_evidence, run_owner_request, run_settle

    if kind == TASK_CLEANUP:
        return contract.service_obligation(ctx).status
    if kind == TASK_EVIDENCE:
        return run_evidence(ctx).status
    if kind == TASK_RESTORE:
        return restore_stop(ctx).status
    if kind == TASK_CLOSE:
        return close_bot(ctx, "guard").status
    if kind == TASK_SETTLE:
        return run_settle(ctx).status
    if kind == TASK_OWNER:
        return run_owner_request(ctx).status
    if kind == TASK_LADDER:
        from jarvise_assist.quick_live.protect_ladder import run_ladder

        return run_ladder(ctx).status
    if kind == TASK_MANAGE:
        from jarvise_assist.quick_live.protect_manage import run_manage

        return run_manage(ctx).status
    if kind == TASK_MIXED_EXIT:
        from jarvise_assist.quick_live.protect_mixed_exit import run_mixed_exit

        return run_mixed_exit(ctx).status
    if kind == TASK_RELEASED:
        from jarvise_assist.quick_live.protect_mixed_exit import run_released

        return run_released(ctx)
    if kind == TASK_PAPER:
        from jarvise_assist.quick_live.protect_paper import run_dryrun_checkpoint

        return run_dryrun_checkpoint(ctx).status
    return "unknown_task"


class ProtectHooks:
    """The only link between the read pass and the protective writers."""

    def __init__(
        self,
        *,
        db_path: str,
        reader_factory: ReaderFactory,
        writer_factory: WriterFactory,
        alerts: Alerter | None = None,
        guard_mode: str = "on",
        route: Callable[[str, str], WriteRoute] | None = None,
        runner: Callable[[Callable[[], None]], Any] | None = None,
        core: GuardCoreSettings | None = None,
        max_threads: int = 8,
        paper_reads: Callable[[sqlite3.Connection, str], Any] | None = None,
        entry_types: str = "market",
        concurrent_reads: bool = False,
        manage: bool = False,
    ) -> None:
        # True only when ``reader_factory`` builds a fresh, thread-owned reader
        # on every call (the production default factory does). The read pass
        # and every checkpoint then run a symbol's base reads at the same time.
        # A factory that hands back one shared reader must leave this False.
        from jarvise_assist.quick_live.guard import LaneWork

        self.concurrent_reads = concurrent_reads
        self._read_work = LaneWork(workers=4 * max_threads)
        self._entry_types = entry_types
        # ``paper_reads(conn, account_fp)`` supplies dry-run read inputs for the
        # paper route. With none, a paper task opens no writer at all.
        self._paper_reads = paper_reads
        self._db_path = db_path
        self._reader_factory = reader_factory
        self._writer_factory = writer_factory
        self._alerts = alerts if alerts is not None else Alerter()
        self._guard_mode = guard_mode
        self._route = route if route is not None else route_from_env
        self._core = core
        self._lock = threading.Lock()
        self._running: set[tuple[str, str, str]] = set()
        self._queued: deque[Task] = deque()
        self._queued_keys: set[tuple[str, str, str]] = set()
        # The guard consumes this set once at the end of each pass. A fast
        # task may have finished by then and no longer be in _running.
        self._pass_tasks: set[tuple[str, str, str]] = set()
        self._cleaned_cursor: tuple[str, str, str] | None = None
        self._limit = 1
        self._parallel = 1
        self._reserve = 0
        self._pool: ThreadPoolExecutor | None = None
        self._runner = runner
        self._max_threads = max_threads
        # PR-5b: the manage task and the mark sampler. Off unless the guard turns it on, so a
        # hook built without it behaves exactly as PR-5a did.
        self._manage = manage
        self._sampling: set[tuple[str, str, str]] = set()
        self._sampler: ThreadPoolExecutor | None = None

    def fast_lane_ids(self, conn: sqlite3.Connection, venue: str, account_fp: str) -> list[str]:
        """The PR-6 seam: working limits a fast lane would own. DB-only, sends nothing.

        ``entry_types`` is the constructor value (``market``), because the
        ``quick_entry_types`` setting does not exist in this branch. While it
        holds no ``limit`` this returns an empty list without a query. Nothing
        in the guard path calls it: the PR-6 lane will.
        """
        from jarvise_assist.quick_live.protect_settle import fast_lane

        return fast_lane(conn, venue, account_fp, self._entry_types)

    def slots_in_use(self) -> int:
        with self._lock:
            return len(self._running)

    def pass_cap(self, parallel: int) -> int:
        """Slots the read pass may use now. At least ``quick_guard_pass_reserve`` stay."""
        with self._lock:
            used = len(self._running)
            reserve = self._reserve
        return max(reserve, parallel - used, 1)

    def on_outcome(
        self,
        conn: sqlite3.Connection,
        venue: str,
        account_fp: str,
        symbol: str,
        actions: Sequence[GuardAction],
        now_ms: int,
    ) -> str:
        """Called by the read pass. Never waits and never raises."""
        if self._db_path == "":
            # An in-memory database cannot be opened again by a task thread.
            return "no_file_db"
        task: Task | None = None
        settings: Any = None
        try:
            task = choose_task(conn, venue, account_fp, symbol, actions, now_ms=now_ms, manage=self._manage)
            if task is not None:
                task = replace(task, gate=current_write_gate())
                settings = load_protect_settings(conn)
        except (sqlite3.Error, ValueError, TypeError) as exc:
            logger.warning("quick protect select failed: %s", type(exc).__name__)
            return "error"
        started = "none" if task is None else self._enqueue(task, settings)
        if self._manage:
            # After the protective choice, so a sample's gate can never delay a restore or a close.
            self._maybe_sample(conn, venue, account_fp, symbol, now_ms)
        return started

    def next_cleaned_symbol(self, conn: sqlite3.Connection) -> tuple[str, str, str] | None:
        """One stamped exchange symbol without a task, rotating across all accounts."""
        with self._lock:
            busy = self._pass_tasks | self._running | self._queued_keys
            self._pass_tasks.clear()
        # The guard lane alone advances this cursor. A failed read still yields
        # to the next symbol, and removing the cursor row cannot skip its successor.
        first = None
        for row in conn.execute(
            """
            SELECT DISTINCT i.venue, i.account_fp, i.symbol
            FROM assist_quick_intent i
            JOIN assist_quick_identity s ON s.intent_id=i.intent_id
              AND s.venue=i.venue AND s.account_fp=i.account_fp AND s.symbol=i.symbol
            WHERE i.origin='quick' AND i.state='CLEANED' AND i.venue IN ('demo','live')
            ORDER BY i.venue, i.account_fp, i.symbol
            """
        ):
            key = (str(row["venue"]), str(row["account_fp"]), str(row["symbol"]))
            if key in busy:
                continue
            if first is None:
                first = key
            if self._cleaned_cursor is None or key > self._cleaned_cursor:
                self._cleaned_cursor = key
                return key
        if first is not None:
            self._cleaned_cursor = first
        return first

    def on_paper_symbol(
        self, conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, now_ms: int
    ) -> str:
        """Start the dry-run checkpoint for one stamped paper symbol. Never waits, never raises.

        Needs a dry-run read source (``paper_reads``); without one nothing starts.
        Only a paper venue is accepted, and the task can reach ``PaperAdapter``
        and nothing else (``execute`` builds no signed writer for a paper route).
        """
        del now_ms
        if self._db_path == "" or self._paper_reads is None or venue != "paper":
            return "none"
        try:
            intent_id, state = stored_intent_state(conn, venue, account_fp, symbol)
            if intent_id is None or state not in _EVIDENCE_STATES:
                return "none"
            task = Task(TASK_PAPER, venue, account_fp, symbol, intent_id, immediate=True)
            task = replace(task, gate=current_write_gate())
            settings = load_protect_settings(conn)
        except (sqlite3.Error, ValueError, TypeError) as exc:
            logger.warning("quick protect paper select failed: %s", type(exc).__name__)
            return "error"
        return self._enqueue(task, settings)

    def _maybe_sample(
        self, conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, now_ms: int
    ) -> str:
        """Queue one mark sample for an open trade. DB-only gate; the read runs on its own lane.

        The lane is one worker apart from the protective pool, with one job per symbol at a
        time, so a slow public read never delays a protective write or a read pass. A paper
        route never samples. Never raises.
        """
        from jarvise_assist.quick_live.protect_manage import sample_due

        try:
            route = self._route(self._guard_mode, venue)
            if not route.allowed:
                return "none"
            if (route.kind == ROUTE_PAPER or venue == "paper") and not self._simulated_paper(
                conn, venue, account_fp, symbol
            ):
                return "none"
            intent_id, state = stored_intent_state(conn, venue, account_fp, symbol)
            if intent_id is None or not sample_due(conn, venue, account_fp, symbol, intent_id, state, now_ms):
                return "none"
            key = (venue, account_fp, symbol)
            with self._lock:
                if key in self._sampling:
                    return "dedup"
                self._sampling.add(key)
            gate = current_write_gate()
        except Exception as exc:  # sampling is never allowed to break the protective pass
            logger.warning("quick sample select failed: %s", type(exc).__name__)
            return "error"

        def work() -> None:
            try:
                self._sample(venue, account_fp, symbol, intent_id, gate)
            except Exception as exc:  # a sample never takes the pass down
                logger.warning("quick sample failed: %s", type(exc).__name__)
            finally:
                with self._lock:
                    self._sampling.discard(key)

        if self._runner is not None:
            self._runner(work)
            return "started"
        if self._sampler is None:
            self._sampler = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quick-sample")
        self._sampler.submit(work)
        return "started"

    def _sample(self, venue: str, account_fp: str, symbol: str, intent_id: str, gate: Any) -> str:
        """Own connection and reader on the stamped venue; one unsigned mark read."""
        import time as _time

        from jarvise_assist.quick_live.alerts import pop_write_gate, push_write_gate
        from jarvise_assist.quick_live.guard import JobPermit, _bind_reader, _close_reader, open_owned
        from jarvise_assist.quick_live.protect_manage import take_sample

        route = self._route(self._guard_mode, venue)
        if not route.allowed:
            return "none"
        permit = JobPermit(gate)
        token = push_write_gate(permit)
        conn = open_owned(Path(self._db_path), permit, migrate_schema=False)
        bound: Any = None
        try:
            if route.kind == ROUTE_PAPER or venue == "paper":
                if not self._simulated_paper(conn, venue, account_fp, symbol):
                    return "none"
                reader = self._paper_reads(conn, account_fp) if self._paper_reads is not None else None
            else:
                reader, _why = self._reader_factory(venue, conn, account_fp)
            if reader is None:
                return "reader_unavailable"
            bound = _bind_reader(reader)
            return take_sample(
                conn,
                bound,
                venue=venue,
                account_fp=account_fp,
                symbol=symbol,
                intent_id=intent_id,
                now_ms=int(_time.time() * 1000),
            )
        finally:
            if bound is not None:
                _close_reader(bound)
            conn.close()
            pop_write_gate(token)

    def _enqueue(self, task: Task, settings: Any) -> str:
        with self._lock:
            self._pass_tasks.add(task.key)
            self._parallel = settings.parallel
            self._reserve = settings.pass_reserve
            self._limit = max(
                1, min(settings.restore_max_parallel, settings.parallel - settings.pass_reserve)
            )
            if task.key in self._running or task.key in self._queued_keys:
                return "dedup"
            if len(self._running) >= self._limit:
                self._queued.append(task)
                self._queued_keys.add(task.key)
                return "queued"
            self._running.add(task.key)
        self._submit(task)
        return "started"

    def _submit(self, task: Task) -> None:
        def work() -> None:
            try:
                self.execute(task)
            except Exception as exc:  # a task never takes the pass down
                logger.warning("quick protect task failed: %s: %s", type(exc).__name__, exc)
            finally:
                self._finished(task)

        if self._runner is not None:
            self._runner(work)
            return
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=self._max_threads, thread_name_prefix="quick-protect")
        self._pool.submit(work)

    def _finished(self, task: Task) -> None:
        nxt: Task | None = None
        with self._lock:
            self._running.discard(task.key)
            while self._queued and len(self._running) < self._limit:
                # Stop cover and closes wait for nothing: a queued restore or
                # close goes before a queued settle or owner request. Equal
                # kinds keep arrival order (``min`` returns the first).
                candidate = min(self._queued, key=lambda item: _PRIORITY.get(item.kind, 3))
                self._queued.remove(candidate)
                self._queued_keys.discard(candidate.key)
                if candidate.key in self._running:
                    continue
                self._running.add(candidate.key)
                nxt = candidate
                break
        if nxt is not None:
            self._submit(nxt)

    def shutdown(self) -> None:
        self._read_work.shutdown()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
        if self._sampler is not None:
            self._sampler.shutdown(wait=False, cancel_futures=True)
            self._sampler = None

    def execute(self, task: Task) -> str:
        """Open this task's own connection, reader and writer, then run it."""
        from jarvise_assist.quick_live.alerts import pop_write_gate, push_write_gate
        from jarvise_assist.quick_live.guard import (
            JobPermit,
            _bind_reader,
            _close_reader,
            open_owned,
        )

        route = self._route(self._guard_mode, task.venue)
        if not route.allowed:
            return f"route_{route.reason}"
        # The task thread carries the lane's write gate, so a fenced lane stops its writes.
        permit = JobPermit(task.gate)
        token = push_write_gate(permit)
        conn = open_owned(Path(self._db_path), permit, migrate_schema=False)
        bound: Any = None
        writer: Any = None
        try:
            settings = load_protect_settings(conn)
            fan: Any = None
            if route.kind == ROUTE_PAPER:
                # A simulated route reads the stored paper rows and nothing else:
                # no key, no signed adapter, no exchange reader. A source that does
                # not serve the guard surface (no ``user_trades``) is unavailable:
                # the reader factory is never a fallback on this route.
                paper = self._paper_reads(conn, task.account_fp) if self._paper_reads is not None else None
                reader = paper if paper is not None and hasattr(paper, "user_trades") else None
            else:
                reader, why = self._reader_factory(task.venue, conn, task.account_fp)
                if self.concurrent_reads and self._db_path != "":
                    from jarvise_assist.quick_live.protect_reads import ReadFan

                    fan = ReadFan(
                        db_path=self._db_path,
                        venue=task.venue,
                        account_fp=task.account_fp,
                        factory=self._reader_factory,
                        parent=permit,
                        work=self._read_work,
                        cap=4 * min(settings.restore_max_parallel, self._max_threads),
                    )
            if reader is None:
                logger.warning("quick protect reader unavailable")
                return "reader_unavailable"
            bound = _bind_reader(reader)
            writer, why = self._build_writer(route, task, conn)
            if writer is None:
                logger.warning("quick protect writer unavailable: %s", why)
                return "writer_unavailable"
            core = self._core if self._core is not None else _default_core(conn)
            ctx = ProtectCtx(
                conn=conn,
                reader=bound,
                writer=writer,
                route=route,
                venue=task.venue,
                account_fp=task.account_fp,
                symbol=task.symbol,
                intent_id=task.intent_id,
                settings=settings,
                core=core,
                alerts=self._alerts,
                immediate=task.immediate,
                route_check=lambda: self._route(self._guard_mode, task.venue),
                cards=True,
                read_fan=fan,
                bound=task.token,
            )
            return run_task(ctx, task.kind)
        finally:
            if bound is not None:
                _close_reader(bound)
            # Task code is synchronous on this thread, so no write of ours is in
            # flight here. Only a writer this factory owns is disposed.
            dispose = getattr(writer, "dispose", None)
            if callable(dispose):
                try:
                    dispose()
                except Exception as exc:  # disposal never hides the task result
                    logger.warning("quick protect writer dispose failed: %s", type(exc).__name__)
            conn.close()
            pop_write_gate(token)

    def _build_writer(
        self, route: WriteRoute, task: Task, conn: sqlite3.Connection
    ) -> tuple[Any, str | None]:
        """The paper route gets a ``PaperAdapter`` over dry-run reads; everything else the factory."""
        if route.kind == ROUTE_PAPER:
            from jarvise_assist.quick_live.client import PaperAdapter

            reads = self._paper_reads(conn, task.account_fp) if self._paper_reads is not None else None
            if reads is None:
                return None, "paper_reads_unavailable"
            return PaperAdapter(reads), None
        return self._writer_factory(task.venue, conn, task.account_fp)

    def _simulated_paper(self, conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> bool:
        from jarvise_assist.quick_live.paper_sim import is_simulated_trade
        from jarvise_assist.quick_live.protect_core import stored_intent_state

        if venue != "paper":
            return False
        intent_id, _state = stored_intent_state(conn, venue, account_fp, symbol)
        return intent_id is not None and is_simulated_trade(conn, intent_id)


def _default_core(conn: sqlite3.Connection) -> GuardCoreSettings:
    from jarvise_assist.quick_live.guard import _load

    return _load(conn).core


class OwnedWriter:
    """A writer plus the HTTP client the factory opened for it.

    The pool calls ``dispose`` after the task returns. Task code is synchronous
    on one thread, so no write of this writer is in flight by then; a write
    that timed out has already been resolved or left UNKNOWN_HELD by the
    transport, and closing the client cannot change that. Writers a caller
    passes in (test doubles) have no ``dispose`` and are never closed.
    """

    def __init__(self, adapter: Any, client: Any) -> None:
        self.owned_adapter = adapter
        self._client = client
        self.disposed = False

    def __getattr__(self, name: str) -> Any:
        if name in {"owned_adapter", "_client", "disposed"}:
            raise AttributeError(name)
        return getattr(self.owned_adapter, name)

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed = True
        self._client.close()


def default_writer_factory(venue: str, conn: sqlite3.Connection, account_fp: str) -> tuple[Any, str | None]:
    """A ``BinanceAdapter`` on the trade key, or ``(None, reason)``.

    Paper has no signed writer here: a dry-run needs a ``PaperAdapter`` over a
    read source the caller supplies. Both keys must match the stored
    fingerprints for this account, or no adapter is built. Key material is read
    only by the shared probe loader and is never logged.
    """
    name = venue.strip().lower()
    if name not in {"demo", "live"}:
        return None, "writer_unavailable"
    from cryptography.exceptions import UnsupportedAlgorithm

    from jarvise_assist.quick_live.client import BinanceAdapter
    from jarvise_assist.quick_live.identity import key_fingerprint
    from jarvise_assist.quick_live.probe import _auth_from_env, _private_key_refused
    from jarvise_assist.quick_live.transport import (
        DEMO_FAPI_BASE,
        LIVE_FAPI_BASE,
        QuickTransport,
        open_quick_client,
        require_venue_host,
        resolve_transport_settings,
    )

    try:
        trade = _auth_from_env(
            "BINANCE_TRADE_API_KEY",
            "BINANCE_TRADE_API_SECRET",
            "BINANCE_TRADE_PRIVATE_KEY_PATH",
            "BINANCE_TRADE_PRIVATE_KEY_PASSPHRASE",
        )
        read = _auth_from_env(
            "BINANCE_API_KEY",
            "BINANCE_API_SECRET",
            "BINANCE_API_PRIVATE_KEY_PATH",
            "BINANCE_API_PRIVATE_KEY_PASSPHRASE",
        )
    except (OSError, TypeError, ValueError, UnsupportedAlgorithm):
        return None, "writer_unavailable"
    if trade is None or read is None or _private_key_refused(trade) or _private_key_refused(read):
        return None, "writer_unavailable"
    row = conn.execute(
        "SELECT trade_key_fp, read_key_fp FROM assist_quick_account WHERE venue=? AND account_fp=?",
        (name, account_fp),
    ).fetchone()
    if (
        row is None
        or str(row["trade_key_fp"] or "") != key_fingerprint(name, trade.api_key)
        or str(row["read_key_fp"] or "") != key_fingerprint(name, read.api_key)
    ):
        return None, "credential_mismatch"
    base = LIVE_FAPI_BASE if name == "live" else DEMO_FAPI_BASE
    require_venue_host(name, base)
    client = open_quick_client(resolve_transport_settings(conn))
    try:
        transport = QuickTransport(base_url=base, client=client, venue=name, conn=conn, account_fp=account_fp)
        return OwnedWriter(
            BinanceAdapter(transport, conn=conn, trade_auth=trade, read_auth=read), client
        ), None
    except Exception:
        client.close()
        raise


__all__ = [
    "ROUTE_PAPER",
    "TASK_CLEANUP",
    "TASK_EVIDENCE",
    "TASK_LADDER",
    "TASK_MANAGE",
    "TASK_MIXED_EXIT",
    "TASK_OWNER",
    "TASK_PAPER",
    "OwnedWriter",
    "ProtectHooks",
    "Task",
    "choose_task",
    "default_writer_factory",
    "run_task",
]
