"""Alert-only Quick supervisor. One daemon thread, three lanes. No orders.

``start_quick_monitor`` is what ``jobs.main`` calls. ``JARVISE_QUICK_GUARD=off``
returns without a thread, a feed pass, a spread sample, or a heartbeat.
``on`` runs as ``alert`` and logs once. The ``sample`` lane (PR-4a-3) makes
no request while ``quick_spread_sampling_on`` is off (the default). Each
lane opens its own SQLite connection and its own epoch.
Replacing a lane joins it for ``quick_monitor_restart_backoff_s``. If that
thread is still running, the old epoch is bumped so its later writes fail,
and only then does the new lane start.

A lane is stuck when its stamp is older than that lane's interval plus
``quick_sla_crash_s``. Those four numbers are cached for ``_STALL_CACHE_S``
seconds (an internal 30s constant, not a hidden setting) so a 1s supervisor
tick does not open SQLite per lane. A failed read is logged once per streak.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jarvise_assist.quick_live.alerts import (
    Alerter,
    WritePermit,
    alert_text,
    current_write_gate,
    pop_write_gate,
    push_write_gate,
)
from jarvise_assist.quick_live.guard import LaneFence, LaneWork, open_owned, run_feed_lane, run_guard_pass
from jarvise_assist.quick_live.sampler import run_sample_lane
from jarvise_assist.quick_live.settings_inert import inert_int, parse_stored_inert
from jarvise_ingest.db import open_db

logger = logging.getLogger(__name__)

_GUARD_LOGGED: set[str] = set()
_CURRENT: QuickMonitor | None = None
_SUPERVISOR_IDLE_S = 1.0
# How long a cached stall bound is reused. Not an inert setting: the tick is
# 1s and the bound only changes when an operator writes a hidden setting.
_STALL_CACHE_S = 30.0
# Slice of a production interval wait. Each slice refreshes the stall stamp
# and notices this lane's stop event.
_STALL_SLICE_S = 1.0
_LANES: tuple[str, ...] = ("guard", "feed", "sample")

WaitFn = Callable[[float], bool]
ClockFn = Callable[[], int]
MonoFn = Callable[[], float]
PassFn = Callable[..., None]
SampleFn = Callable[..., object]


def reset_guard_mode_log() -> None:
    """Test hook. Production logs each non-alert token once per process."""
    _GUARD_LOGGED.clear()


def parse_guard_mode(raw: str | None) -> str:
    """``off``, ``alert``, or ``on``. Blank is ``alert``. Anything unknown acts as ``alert``.

    ``on`` (PR-4b) lets the guard send protective writes, and only after the
    mode and venue gates in ``protect_gate`` pass for the row's stamped venue.
    The default stays the read-only ``alert``.
    """
    if raw is None or raw.strip() == "":
        return "alert"
    token = raw.strip().lower()
    if token == "off":
        return "off"
    if token == "alert":
        return "alert"
    if token == "on":
        return "on"
    if token not in _GUARD_LOGGED:
        _GUARD_LOGGED.add(token)
        logger.warning("JARVISE_QUICK_GUARD=%s runs as alert", token)
    return "alert"


def current_monitor() -> QuickMonitor | None:
    return _CURRENT


def _build_protect(monitor: QuickMonitor) -> Any:
    """Hook object for guard mode ``on``. Imported here so ``alert`` never loads the writers."""
    from jarvise_assist.quick_live.guard import default_reader_factory
    from jarvise_assist.quick_live.protect_paper import (
        paper_reads_from_db,
        public_paper_filters,
        public_paper_mark,
    )
    from jarvise_assist.quick_live.protect_pool import ProtectHooks, default_writer_factory

    return ProtectHooks(
        db_path=str(monitor.db_path),
        reader_factory=monitor.factory if monitor.factory is not None else default_reader_factory,
        writer_factory=default_writer_factory,
        alerts=monitor.alerter,
        guard_mode=monitor.mode,
        paper_reads=paper_reads_from_db(mark_source=public_paper_mark, filters_source=public_paper_filters),
        # The default factory builds a fresh thread-owned reader on every call;
        # an injected test factory may share one, so only the default fans out.
        concurrent_reads=monitor.factory is None,
        # PR-5b: post-fill risk check, time stop and break-even run in production only.
        manage=True,
    )


def start_quick_monitor(
    *,
    db_path: Path | None = None,
    factory: Any = None,
    alerter: Alerter | None = None,
    clock: ClockFn | None = None,
    wait: WaitFn | None = None,
    guard_pass: PassFn | None = None,
    feed_pass: PassFn | None = None,
    start_thread: bool = True,
    mono: MonoFn | None = None,
    sample_pass: SampleFn | None = None,
) -> QuickMonitor | None:
    """Start the monitor, or return ``None`` when the guard is off.

    ``jobs.main`` calls this with no arguments. Tests pass the clock, the wait,
    and the pass functions. Nothing here places an order.
    """
    global _CURRENT
    mode = parse_guard_mode(os.environ.get("JARVISE_QUICK_GUARD"))
    if mode == "off":
        return None
    try:
        previous = _CURRENT
        if previous is not None:
            previous.stop()
        monitor = QuickMonitor(
            db_path if db_path is not None else _db_path(),
            mode=mode,
            factory=factory,
            alerter=alerter if alerter is not None else Alerter(),
            clock=clock if clock is not None else _wall_ms,
            wait=wait,
            guard_pass=guard_pass if guard_pass is not None else run_guard_pass,
            feed_pass=feed_pass if feed_pass is not None else run_feed_lane,
            mono=mono,
            sample_pass=sample_pass if sample_pass is not None else run_sample_lane,
        )
        _CURRENT = monitor
        if mode == "on" and monitor.protect is None:
            try:
                monitor.protect = _build_protect(monitor)
            except Exception as exc:  # no hook means the pass stays read-only
                logger.warning("quick protect hook failed: %s: %s", type(exc).__name__, exc)
        if start_thread:
            monitor.start()
        return monitor
    except Exception as exc:
        logger.warning("quick monitor start failed: %s: %s", type(exc).__name__, exc)
        return None


class QuickMonitor:
    """Owns the guard, feed and sample lanes. Restarts a lane that died."""

    def __init__(
        self,
        db_path: Path,
        *,
        mode: str,
        factory: Any,
        alerter: Alerter,
        clock: ClockFn,
        wait: WaitFn | None,
        guard_pass: PassFn,
        feed_pass: PassFn,
        mono: MonoFn | None = None,
        sample_pass: SampleFn | None = None,
        protect: Any = None,
    ) -> None:
        self.db_path = db_path
        self.mode = mode
        # PR-4b hook object. None in ``alert`` mode: the pass stays read-only.
        self.protect = protect
        self.factory = factory
        self.alerter = alerter
        self.ready = threading.Event()
        self._clock = clock
        self._wait_fn = wait
        self._guard_pass = guard_pass
        self._feed_pass = feed_pass
        self._sample_pass: SampleFn = sample_pass if sample_pass is not None else run_sample_lane
        self._mono = mono if mono is not None else time.monotonic
        self._stop = threading.Event()
        self._lane_stop = {name: threading.Event() for name in _LANES}
        self._fences = {name: LaneFence() for name in _LANES}
        self._work = LaneWork()
        self._threads: dict[str, threading.Thread] = {}
        self._errors: dict[str, BaseException | None] = dict.fromkeys(_LANES)
        self._clean_exit = dict.fromkeys(_LANES, False)
        self._crashes = dict.fromkeys(_LANES, 0)
        self._healthy = dict.fromkeys(_LANES, 0)
        self._next_restart_at: dict[str, float | None] = dict.fromkeys(_LANES)
        self._last_pass_ms: dict[str, int | None] = dict.fromkeys(_LANES)
        self._guard_failures: dict[str, int] = {}
        self._incomplete_streak: dict[str, int] = {}
        self._stall_at: float | None = None
        self._stall_values: tuple[int, int, int, int] | None = None
        self._stall_failed = False
        self._db_ready = False
        self._db_fails = 0
        self._db_logged = False
        self._supervisor: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        thread = threading.Thread(target=self._supervise, name="quick-monitor", daemon=True)
        self._supervisor = thread
        thread.start()

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        for event in self._lane_stop.values():
            event.set()
        for fence in self._fences.values():
            fence.stop()
        self._work.shutdown()
        closer = getattr(self.protect, "shutdown", None)
        if closer is not None:
            closer()
        if self._supervisor is not None:
            self._supervisor.join(timeout)
        for name in _LANES:
            self.join_lane(name, timeout)
            thread = self._threads.get(name)
            if thread is not None and thread.is_alive():
                logger.warning("quick %s lane did not stop within the join bound; fenced", name)

    def start_lane(self, name: str) -> None:
        """Start one lane. The previous thread is joined, then fenced, before this one runs."""
        self._ensure_db()
        previous = self._threads.get(name)
        if previous is not None:
            self._lane_stop[name].set()
            previous.join(self._join_bound())
            epoch = self._fences[name].bump()
            if previous.is_alive():
                logger.warning(
                    "quick %s lane did not stop within the join bound; fenced at epoch %s",
                    name,
                    epoch,
                )
        self._lane_stop[name] = threading.Event()
        self._errors[name] = None
        self._clean_exit[name] = False
        targets = {"guard": self._guard_loop, "feed": self._feed_loop, "sample": self._sample_loop}
        target = targets[name]
        thread = threading.Thread(target=target, name=f"quick-{name}", daemon=True)
        self._threads[name] = thread
        self._touch(name)
        thread.start()

    def join_lane(self, name: str, timeout: float) -> None:
        thread = self._threads.get(name)
        if thread is not None:
            thread.join(timeout)

    def thread(self, name: str) -> threading.Thread | None:
        return self._threads.get(name)

    def crashes(self, name: str) -> int:
        with self._lock:
            return self._crashes[name]

    def reap(self) -> None:
        """Restart a lane that crashed. A requested stop stays down."""
        try:
            self._reap_lanes()
        except Exception as exc:
            logger.warning("quick monitor reap failed: %s: %s", type(exc).__name__, exc)

    def _reap_lanes(self) -> None:
        if self._stop.is_set():
            return
        self._restart_stuck()
        for name in _LANES:
            self._schedule_dead(name)

    def _restart_stuck(self) -> None:
        """Replace a lane whose stamp is older than its interval plus ``quick_sla_crash_s``."""
        for name in _LANES:
            thread = self._threads.get(name)
            if thread is None or not thread.is_alive() or not self._stale(name):
                continue
            self._count_crash(name)
            self._maybe_alert(name)
            logger.warning("quick %s lane stalled", name)
            self._next_restart_at[name] = None
            self.start_lane(name)

    def _schedule_dead(self, name: str) -> None:
        """Record one lane's restart time without waiting out the other lane."""
        thread = self._threads.get(name)
        if thread is None or thread.is_alive():
            return
        if self._errors.get(name) is None and self._clean_exit.get(name):
            self._next_restart_at[name] = None
            return
        now = self._mono()
        due = self._next_restart_at.get(name)
        if due is None:
            self._count_crash(name)
            self._maybe_alert(name)
            self._next_restart_at[name] = now + self._restart_delay(name)
            return
        if now < due or self._stop.is_set():
            return
        self._next_restart_at[name] = None
        self._errors[name] = None
        self._clean_exit[name] = False
        self.start_lane(name)

    def _count_crash(self, name: str) -> None:
        with self._lock:
            self._healthy[name] = 0
            self._crashes[name] = self._crashes.get(name, 0) + 1

    def mark_healthy(self, name: str, conn: sqlite3.Connection | None = None) -> None:
        """Count one good pass. The crash count resets only after enough of them."""
        try:
            if conn is not None:
                need = _stored_int(conn, "quick_monitor_healthy_passes_reset")
            else:
                need = self._healthy_reset()
        except Exception as exc:
            logger.warning("quick healthy reset failed: %s: %s", type(exc).__name__, exc)
            need = inert_int("quick_monitor_healthy_passes_reset")
        with self._lock:
            self._healthy[name] = self._healthy.get(name, 0) + 1
            if self._healthy[name] >= need:
                self._crashes[name] = 0
                self._healthy[name] = 0

    def _supervise(self) -> None:
        while not self._stop.is_set():
            pause = _SUPERVISOR_IDLE_S
            try:
                pause = self._step()
            except Exception as exc:
                logger.warning("quick monitor step failed: %s: %s", type(exc).__name__, exc)
            if self._wait(pause):
                break
        for event in self._lane_stop.values():
            event.set()
        for name in _LANES:
            self.join_lane(name, 5)

    def _step(self) -> float:
        if not self._db_ready:
            try:
                self._ensure_db()
            except Exception:
                return self._db_retry_delay()
        if not self._db_ready:
            return self._db_retry_delay()
        if self.thread("guard") is None:
            self.start_lane("guard")
        if self.thread("feed") is None:
            self.start_lane("feed")
        if self.thread("sample") is None:
            self.start_lane("sample")
        self.reap()
        return _SUPERVISOR_IDLE_S

    def _guard_loop(self) -> None:
        self._loop("guard", "quick_guard_interval_s", self._run_guard)

    def _feed_loop(self) -> None:
        self._loop("feed", "quick_feed_interval_s", self._run_feed)

    def _sample_loop(self) -> None:
        self._loop("sample", "quick_spread_sample_interval_s", self._run_sample)

    def _loop(self, name: str, interval_key: str, body: Callable[[sqlite3.Connection], None]) -> None:
        gate: WritePermit | None = None
        token = None
        conn: sqlite3.Connection | None = None
        try:
            gate = self._fences[name].bind(self._fences[name].token())
            token = push_write_gate(gate)
            conn = open_owned(self.db_path, gate)
            while self._lane_open(name, gate):
                self._touch(name)
                began = self._clock()
                try:
                    body(conn)
                except Exception as exc:
                    if not gate.allow():
                        logger.warning("quick %s lane fenced", name)
                        self._mark_clean(name)
                        return
                    self._errors[name] = exc
                    logger.warning("quick %s lane crashed: %s: %s", name, type(exc).__name__, exc)
                    return
                if not self._lane_open(name, gate):
                    self._mark_clean(name)
                    return
                self._touch(name)
                elapsed_s = max(0.0, (self._clock() - began) / 1000)
                delay = max(0.0, self._interval(conn, interval_key) - elapsed_s)
                if self._pause_lane(name, delay) or not self._lane_open(name, gate):
                    self._mark_clean(name)
                    return
        except Exception as exc:
            if gate is not None and not gate.allow():
                logger.warning("quick %s lane fenced", name)
                self._mark_clean(name)
                return
            self._errors[name] = exc
            logger.warning("quick %s lane crashed: %s: %s", name, type(exc).__name__, exc)
        finally:
            if conn is not None:
                conn.close()
            if token is not None:
                pop_write_gate(token)

    def _run_guard(self, conn: sqlite3.Connection) -> None:
        gate = current_write_gate()

        def should_stop() -> bool:
            if self._stop.is_set():
                return True
            if gate is not None and not gate.allow():
                return True
            event = self._lane_stop.get("guard")
            return event is not None and event.is_set()

        extra: dict[str, Any] = {}
        if self.mode == "on" and self.protect is not None:
            extra["protect"] = self.protect
        self._guard_pass(
            conn,
            now_ms=self._clock(),
            guard_mode=self.mode,
            factory=self.factory,
            clock=self._clock,
            alerter=self.alerter,
            failures=self._guard_failures,
            incomplete_streak=self._incomplete_streak,
            lane_work=self._work,
            should_stop=should_stop,
            **extra,
        )
        self.ready.set()
        if self._stopped_lane("guard"):
            return
        self.mark_healthy("guard", conn)

    def _run_feed(self, conn: sqlite3.Connection) -> None:
        self._feed_pass(
            conn,
            now_ms=self._clock(),
            guard_mode=self.mode,
            factory=self.factory,
            alerter=self.alerter,
        )
        if self._stopped_lane("feed"):
            return
        self.mark_healthy("feed", conn)

    def _run_sample(self, conn: sqlite3.Connection) -> None:
        """Spread sample cycle. Off (the default) builds no client and sends nothing."""
        self._sample_pass(conn, now_ms=self._clock(), clock=self._clock)
        if self._stopped_lane("sample"):
            return
        self.mark_healthy("sample", conn)

    def _lane_open(self, name: str, gate: WritePermit) -> bool:
        if not gate.allow():
            return False
        return not self._lane_should_stop(name)

    def _lane_should_stop(self, name: str) -> bool:
        return self._stop.is_set() or self._lane_stop[name].is_set()

    def _stopped_lane(self, name: str) -> bool:
        gate = current_write_gate()
        if gate is not None and not gate.allow():
            return True
        return self._lane_should_stop(name)

    def _touch(self, name: str) -> None:
        with self._lock:
            self._last_pass_ms[name] = self._clock()

    def _stale(self, name: str) -> bool:
        with self._lock:
            stamp = self._last_pass_ms.get(name)
        if stamp is None:
            return False
        return self._clock() - stamp > self._stall_bound_ms(name)

    def _stall_bound_ms(self, name: str) -> int:
        """Milliseconds of silence before this lane is replaced.

        The lane's own interval is part of the bound, so a healthy feed wait
        of ``quick_feed_interval_s`` is not a crash when that interval is
        longer than ``quick_sla_crash_s``.
        """
        crash_s, guard_s, feed_s, sample_s = self._stall_settings()
        interval_s = {"guard": guard_s, "feed": feed_s, "sample": sample_s}[name]
        return (crash_s + interval_s) * 1000

    def _stall_settings(self) -> tuple[int, int, int, int]:
        """``(crash_s, guard_s, feed_s, sample_s)`` intervals, cached for ``_STALL_CACHE_S``."""
        now = self._mono()
        cached_at = self._stall_at
        cached = self._stall_values
        if cached_at is not None and cached is not None and now - cached_at < _STALL_CACHE_S:
            return cached
        loaded = self._read_stall_settings()
        self._stall_values = loaded
        self._stall_at = now
        return loaded

    def _read_stall_settings(self) -> tuple[int, int, int, int]:
        """One connection for the four stall numbers. A failure logs once per streak."""
        conn: sqlite3.Connection | None = None
        try:
            from jarvise_ingest.db import connect

            conn = connect(self.db_path)
            values = (
                _stored_int(conn, "quick_sla_crash_s"),
                _stored_int(conn, "quick_guard_interval_s"),
                _stored_int(conn, "quick_feed_interval_s"),
                _stored_int(conn, "quick_spread_sample_interval_s"),
            )
        except Exception as exc:
            if not self._stall_failed:
                logger.warning("quick monitor setting failed: %s: %s", type(exc).__name__, exc)
                self._stall_failed = True
            return (
                inert_int("quick_sla_crash_s"),
                inert_int("quick_guard_interval_s"),
                inert_int("quick_feed_interval_s"),
                inert_int("quick_spread_sample_interval_s"),
            )
        else:
            self._stall_failed = False
            return values
        finally:
            if conn is not None:
                conn.close()

    def _mark_clean(self, name: str) -> None:
        """A stop, a fence, or a wait that asked to stop. Not a crash."""
        if self._threads.get(name) is threading.current_thread():
            self._clean_exit[name] = True

    def _join_bound(self) -> float:
        """Seconds to wait for the old lane. The base backoff, not the crash delay."""
        return float(self._restart_backoff())

    def _pause_lane(self, name: str, seconds: float) -> bool:
        """Wait out one lane interval. True means this lane should leave the loop.

        The injected test wait stays one call so a cadence test still sees the
        full interval. Production waits in slices: each slice refreshes the
        stall stamp and returns when this lane's stop event is set, so a
        replacement does not sit in the join for the whole interval.
        """
        if self._wait_fn is not None:
            return bool(self._wait_fn(seconds)) or self._lane_should_stop(name)
        if seconds <= 0:
            self._touch(name)
            return self._lane_should_stop(name)
        event = self._lane_stop[name]
        left = seconds
        while left > 0:
            if event.is_set() or self._lane_stop[name] is not event or self._stop.is_set():
                return True
            self._touch(name)
            step = left if left < _STALL_SLICE_S else _STALL_SLICE_S
            if event.wait(step):
                return True
            if self._stop.is_set() or self._lane_stop[name] is not event:
                return True
            left -= step
        self._touch(name)
        return self._lane_should_stop(name)

    def _wait(self, seconds: float) -> bool:
        if self._wait_fn is not None:
            return self._wait_fn(seconds)
        if seconds <= 0:
            return self._stop.is_set()
        return self._stop.wait(seconds)

    def _ensure_db(self) -> None:
        if self._db_ready:
            return
        conn: sqlite3.Connection | None = None
        try:
            conn = open_db(self.db_path)
            self._pr5_migrations(conn)
            conn.close()
            conn = None
            self._db_ready = True
            self._db_fails = 0
            self._db_logged = False
        except Exception as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    logger.warning("quick monitor database close failed")
            self._db_fails += 1
            if not self._db_logged:
                logger.warning("quick monitor database failed: %s: %s", type(exc).__name__, exc)
                self._db_logged = True
            raise

    @staticmethod
    def _pr5_migrations(conn: sqlite3.Connection) -> None:
        """One-shot, idempotent PR-5b clamp of a stored BE offset. A failure never stops the monitor."""
        from jarvise_assist.quick_config import migrate_be_offset_pct

        try:
            migrate_be_offset_pct(conn, now_ms=int(time.time() * 1000))
        except Exception as exc:
            logger.warning("quick be offset migration failed: %s", type(exc).__name__)

    def _db_retry_delay(self) -> float:
        """Capped exponential pause after ``open_db`` fails. One streak, one log."""
        base, cap = self._backoff_limits()
        steps = self._db_fails - 1
        if steps < 0:
            steps = 0
        if steps > 16:
            steps = 16
        delay = base * (2**steps)
        if delay > cap:
            return float(cap)
        return float(delay)

    def _backoff_limits(self) -> tuple[int, int]:
        conn: sqlite3.Connection | None = None
        try:
            from jarvise_ingest.db import connect

            conn = connect(self.db_path)
            base = _stored_int(conn, "quick_monitor_restart_backoff_s")
            cap = _stored_int(conn, "quick_monitor_restart_backoff_max_s")
        except Exception:
            base = inert_int("quick_monitor_restart_backoff_s")
            cap = inert_int("quick_monitor_restart_backoff_max_s")
        finally:
            if conn is not None:
                conn.close()
        if cap < base:
            cap = base
        return base, cap

    def _interval(self, conn: sqlite3.Connection, key: str) -> float:
        try:
            return float(_stored_int(conn, key))
        except Exception as exc:
            logger.warning("quick interval failed: %s: %s", type(exc).__name__, exc)
            return float(inert_int(key))

    def _setting(self, key: str) -> int:
        try:
            conn = open_db(self.db_path)
        except Exception as exc:
            logger.warning("quick monitor setting failed: %s: %s", type(exc).__name__, exc)
            return inert_int(key)
        try:
            return _stored_int(conn, key)
        except Exception as exc:
            logger.warning("quick monitor setting failed: %s: %s", type(exc).__name__, exc)
            return inert_int(key)
        finally:
            conn.close()

    def _restart_backoff(self) -> int:
        return self._setting("quick_monitor_restart_backoff_s")

    def _restart_backoff_max(self) -> int:
        return self._setting("quick_monitor_restart_backoff_max_s")

    def _restart_delay(self, name: str) -> float:
        """Capped exponential delay. The first crash waits the base."""
        base = self._restart_backoff()
        cap = self._restart_backoff_max()
        if cap < base:
            cap = base
        with self._lock:
            steps = self._crashes[name] - 1
        if steps < 0:
            steps = 0
        if steps > 16:
            steps = 16
        delay = base * (2**steps)
        if delay > cap:
            return float(cap)
        return float(delay)

    def _restart_alert_after(self) -> int:
        return self._setting("quick_monitor_restart_alert_after")

    def _healthy_reset(self) -> int:
        return self._setting("quick_monitor_healthy_passes_reset")

    def _maybe_alert(self, name: str) -> None:
        conn: sqlite3.Connection | None = None
        try:
            with self._lock:
                count = self._crashes[name]
            if count < self._restart_alert_after():
                return
            conn = open_db(self.db_path)
            self.alerter.try_send(
                conn,
                kind="lane_crash",
                symbol=name,
                intent="-",
                generation=0,
                now_ms=self._clock(),
                text=_SAMPLE_CRASH_TEXT if name == "sample" else alert_text("lane_crash", name),
            )
        except Exception as exc:
            logger.warning("quick restart alert failed: %s: %s", type(exc).__name__, exc)
        finally:
            if conn is not None:
                conn.close()


# The sample lane is observation only; its crash must not read like a guard failure.
_SAMPLE_CRASH_TEXT = "Quick ตัวสุ่มสเปรดล้มซ้ำ (สังเกตอย่างเดียว การเฝ้ายังทำงาน)"


def _stored_int(conn: sqlite3.Connection, key: str) -> int:
    from jarvise_assist.quick_live.repo import inert_overrides

    stored = inert_overrides(conn)
    if key not in stored:
        return inert_int(key)
    parsed = parse_stored_inert(key, stored[key])
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


def _db_path() -> Path:
    raw = (os.environ.get("JARVISE_DB") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[3] / "data" / "analytics" / "jarvise.db"


def _wall_ms() -> int:
    return int(time.time() * 1000)
