"""Concurrent reads for one symbol (spec §3.5.1, §3.5.9). GET only; nothing here writes to a venue.

One symbol fans three independent reads before a decision: ``positionRisk``,
``openOrders`` and ``openAlgoOrders``. They run at the same time, each on its
own thread, inside the symbol budget. Every ``userTrades`` page is read
serially by the caller after the fan returns (page N+1 needs the cursor of
page N); no trade page is fanned.

Thread ownership. A reader, its transport and its SQLite connection belong to
the thread that created them (``guard._BoundReader`` and ``FencedConnection``
refuse any other thread). So a worker never receives the caller's reader. It
opens its own connection, builds its own reader from the factory, uses it for
one read, and closes both. Only frozen results cross threads.

The lane owns a separate bounded executor for these endpoint reads. The
coordinator can wait without occupying a worker that its reads need. A timed
out request still occupies its read slot until it actually returns.

Fail closed. A read that raises, a factory that has no reader, a read that is
still running at the deadline, or a refused submit is a failed read, and the
caller treats the whole symbol as not read. A missed read is revoked (its
permit refuses later writes) and abandoned, never joined.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jarvise_assist.quick_live.guard import LaneWork

logger = logging.getLogger(__name__)

ReaderFactory = Callable[[str, sqlite3.Connection, str], tuple[Any, str | None]]
ReadJob = Callable[[Any], Any]


class ReaderUnavailable(Exception):
    """The factory had no reader for this read. A failed read, nothing more."""


@dataclass(frozen=True)
class FanResult:
    """One read. ``missed`` means no outcome inside the budget; ``ok`` implies not missed."""

    value: Any = None
    ok: bool = False
    missed: bool = False


class ReadFan:
    """Runs a set of reads at once, each on a thread-owned connection and reader.

    ``parent`` is the write permit of the lane or task (``JobPermit`` or a lane
    gate). It is used only so a fenced lane stops its workers' database writes
    (a reader may record rate state).
    """

    def __init__(
        self,
        *,
        db_path: str,
        venue: str,
        account_fp: str,
        factory: ReaderFactory,
        work: LaneWork,
        cap: int,
        parent: Any = None,
    ) -> None:
        self._db_path = db_path
        self._venue = venue
        self._account_fp = account_fp
        self._factory = factory
        self._parent = parent
        self._work = work
        self._cap = cap

    def run(
        self,
        jobs: Mapping[str, ReadJob],
        *,
        budget_s: float,
        local: Callable[[], Any] | None = None,
    ) -> tuple[dict[str, FanResult], Any]:
        """Start every job, run ``local`` on this thread meanwhile, and collect.

        Returns ``(results, local_value)``. ``local`` is for a read on the
        caller's own reader (the exchange clock); its exception propagates to
        the caller after the workers are collected, so nothing is left running
        unrecorded.
        """
        from jarvise_assist.quick_live.guard import JobPermit

        work = self._work
        deadline = time.monotonic() + max(0.0, budget_s)
        results: dict[str, FanResult] = {}
        pending: dict[Future[Any], tuple[str, Any]] = {}
        local_value: Any = None
        local_error: BaseException | None = None
        try:
            for name, job in jobs.items():
                permit = JobPermit(self._parent)
                future = work.submit(self._cap, self._worker, permit, job)
                if future is None:
                    results[name] = FanResult()
                    continue
                pending[future] = (name, permit)
            if local is not None:
                try:
                    local_value = local()
                except Exception as exc:  # the caller decides; workers are collected first
                    local_error = exc
            while pending:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                done, _rest = wait(set(pending), timeout=left, return_when=FIRST_COMPLETED)
                for future in done:
                    name, permit = pending.pop(future)
                    results[name] = self._take(work, future, permit)
        finally:
            for future, (name, permit) in pending.items():
                permit.revoke()
                work.discard(future)
                logger.warning("quick read abandoned: %s", name)
                results[name] = FanResult(missed=True)
        if local_error is not None:
            raise local_error
        return results, local_value

    @staticmethod
    def _take(work: Any, future: Future[Any], permit: Any) -> FanResult:
        if not permit.allow():
            permit.revoke()
            work.discard(future)
            return FanResult(missed=True)
        try:
            value = work.take(future)
        except Exception as exc:  # any failure of a read is "not read"
            logger.warning("quick read failed: %s", type(exc).__name__)
            return FanResult()
        return FanResult(value=value, ok=True)

    def _worker(self, permit: Any, job: ReadJob) -> Any:
        """One read on this thread's own connection and reader."""
        from jarvise_assist.quick_live.alerts import pop_write_gate, push_write_gate
        from jarvise_assist.quick_live.guard import _bind_reader, _close_reader, open_owned

        token = push_write_gate(permit)
        conn: sqlite3.Connection | None = None
        try:
            conn = open_owned(Path(self._db_path), permit, migrate_schema=False)
            reader, _why = self._factory(self._venue, conn, self._account_fp)
            if reader is None:
                raise ReaderUnavailable()
            bound = _bind_reader(reader)
            try:
                return job(bound)
            finally:
                _close_reader(bound)
        finally:
            if conn is not None:
                conn.close()
            pop_write_gate(token)


__all__ = ["FanResult", "ReadFan", "ReaderUnavailable"]
