"""Quick spread and mark-last sampler (PR-4a-3). Public reads only. No orders.

Gate: hidden setting ``quick_spread_sampling_on`` (default ``off``), read on
every cycle and on every confirm. Off means no client is built and no
request is made.

Host (D10): the live public host ``LIVE_FAPI_BASE`` with no key, no signature
and no timestamp, whatever the Quick execute mode is. Rows carry
``venue='live'``. The transport records the rate headers on the ``live``
venue, so a 418/429 here holds later live reads too (same IP).

Interval cycle: one all-symbols ``bookTicker``, ``premiumIndex`` and
``ticker/price`` GET, one row per Quick-universe symbol, then a per-symbol
prune of this table's rows older than ``quick_spread_retention_days``. A
read, parse or database failure is logged and counted; the lane keeps
running. ``quote_age_ms`` is the fetch age: local monotonic ms from sending
the ``bookTicker`` request to recording the row. A rate hold skips the
cycle without a request; the lane does not stretch its interval.

Confirm hook (D11): ``schedule_confirm_sample`` starts one background daemon
thread and returns at once, so the confirm path never waits on the
exchange. The worker opens its own connection and client, makes the three
one-symbol reads and writes one ``source='confirm'`` row. The worker opens
SQLite without running migrations. ``quick_confirm_sample_budget_ms`` bounds
the result: a sample that ends after it is dropped. It does not bound the
thread: each read keeps the transport's per-phase timeout of the budget
rounded up to whole seconds. At most one worker runs; a second confirm while
one runs is dropped and counted. Nothing here raises into the caller.
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jarvise_assist.quick_live.quote import (
    BOOK_PATH,
    PREMIUM_PATH,
    PRICE_PATH,
    QUICK_UNIVERSE,
    Quote,
    decimal_text,
    parse_quotes,
    read_inert,
)
from jarvise_obs.metrics import inc_counter, set_gauge

logger = logging.getLogger(__name__)

SAMPLE_VENUE = "live"
_DAY_MS = 86_400_000
_MS = 1000

# Builds the HTTP client. The HTTP library stays inside transport.py (pinned).
ClientFactory = Callable[[], Any]
ClockFn = Callable[[], int]
MonoFn = Callable[[], float]

_CONFIRM_SLOT = threading.BoundedSemaphore(1)


@dataclass(frozen=True)
class SampleOutcome:
    """``off``, ``ok``, ``read_failed``, ``setting_failed``, ``parse_failed`` or ``db_failed``."""

    status: str
    rows: int = 0
    errors: int = 0
    pruned: int = 0


def sampling_on(conn: sqlite3.Connection) -> bool:
    """True only when the stored setting is ``on``. A read failure is off."""
    try:
        return read_inert(conn, "quick_spread_sampling_on") == "on"
    except Exception as exc:
        logger.warning("quick spread sampling setting unreadable: %s", type(exc).__name__)
        return False


def run_sample_lane(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    clock: ClockFn | None = None,
    client_factory: ClientFactory | None = None,
    mono: MonoFn | None = None,
) -> SampleOutcome:
    """One interval cycle. Off returns before any client is built.

    ``now_ms`` is the supervisor's pass time and is not used for rows; each
    row is stamped with ``clock()`` after the reads.
    """
    wall = clock if clock is not None else _wall_ms
    monotonic = mono if mono is not None else time.monotonic
    if not sampling_on(conn):
        set_gauge("jarvise_quick_spread_sampling_on", 0.0)
        return SampleOutcome("off")
    set_gauge("jarvise_quick_spread_sampling_on", 1.0)
    try:
        max_age_ms = int(read_inert(conn, "quick_quote_max_age_rest_ms"))
        retention_days = int(read_inert(conn, "quick_spread_retention_days"))
    except Exception as exc:
        logger.warning("quick spread sample settings failed: %s", type(exc).__name__)
        inc_counter("jarvise_quick_spread_sample_total", result="setting_failed")
        return SampleOutcome("setting_failed")
    try:
        started, bodies = _read_three(
            conn, (), client_factory=client_factory, timeout_s=None, deadline=None, mono=monotonic
        )
    except Exception as exc:
        logger.warning("quick spread sample read failed: %s", type(exc).__name__)
        inc_counter("jarvise_quick_spread_sample_total", result="read_failed")
        return SampleOutcome("read_failed")
    if bodies is None:
        inc_counter("jarvise_quick_spread_sample_total", result="read_failed")
        return SampleOutcome("read_failed")
    stamp = wall()
    try:
        batch = parse_quotes(
            *bodies,
            age_ms=_age_ms(started, monotonic()),
            max_age_ms=max_age_ms,
            universe=QUICK_UNIVERSE,
        )
    except Exception as exc:
        logger.warning("quick spread sample parse failed: %s", type(exc).__name__)
        inc_counter("jarvise_quick_spread_sample_total", result="parse_failed")
        return SampleOutcome("parse_failed")
    if batch.errors:
        inc_counter("jarvise_quick_spread_parse_errors_total", amount=float(batch.errors))
    if not batch.quotes:
        inc_counter("jarvise_quick_spread_sample_total", result="parse_failed")
        return SampleOutcome("parse_failed", errors=batch.errors)
    try:
        written = insert_samples(conn, batch.quotes, ts_ms=stamp, source="interval")
    except Exception as exc:
        _rollback(conn)
        logger.warning("quick spread sample write failed: %s", type(exc).__name__)
        inc_counter("jarvise_quick_spread_sample_total", result="db_failed")
        return SampleOutcome("db_failed", errors=batch.errors)
    try:
        pruned = prune_samples(conn, now_ms=stamp, retention_days=retention_days)
    except Exception as exc:
        _rollback(conn)
        logger.warning("quick spread sample prune failed: %s", type(exc).__name__)
        inc_counter("jarvise_quick_spread_prune_failed_total")
        pruned = 0
    inc_counter("jarvise_quick_spread_sample_total", result="ok")
    set_gauge("jarvise_quick_spread_sample_rows", float(written))
    return SampleOutcome("ok", rows=written, errors=batch.errors, pruned=pruned)


def insert_samples(
    conn: sqlite3.Connection,
    quotes: Sequence[Quote],
    *,
    ts_ms: int,
    source: str,
) -> int:
    """Insert one row per quote and commit. Only ``assist_quick_spread_sample``."""
    if source not in {"interval", "confirm"}:
        raise ValueError("source")
    if not quotes:
        return 0
    conn.executemany(
        """
        INSERT INTO assist_quick_spread_sample (
            ts_ms, venue, symbol, bid, ask, spread_bps, mark, last,
            mark_last_dev_pct, quote_age_ms, source
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        [
            (
                ts_ms,
                SAMPLE_VENUE,
                quote.symbol,
                decimal_text(quote.bid),
                decimal_text(quote.ask),
                decimal_text(quote.spread_bps),
                decimal_text(quote.mark),
                decimal_text(quote.last),
                decimal_text(quote.mark_last_dev_pct),
                quote.quote_age_ms,
                source,
            )
            for quote in quotes
        ],
    )
    conn.commit()
    return len(quotes)


def prune_samples(conn: sqlite3.Connection, *, now_ms: int, retention_days: int) -> int:
    """Delete this table's rows older than the retention window. Nothing else.

    One delete per Quick symbol so the ``(symbol, ts_ms)`` index bounds each
    scan. Only the sampler writes this table, and only Quick symbols.
    """
    cutoff = now_ms - retention_days * _DAY_MS
    removed = 0
    for symbol in QUICK_UNIVERSE:
        cursor = conn.execute(
            "DELETE FROM assist_quick_spread_sample WHERE symbol = ? AND ts_ms < ?",
            (symbol, cutoff),
        )
        removed += int(cursor.rowcount or 0)
    conn.commit()
    return removed


def schedule_confirm_sample(
    conn: sqlite3.Connection,
    intent: Mapping[str, Any],
    *,
    client_factory: ClientFactory | None = None,
    spawn: Callable[[Callable[[], None]], None] | None = None,
) -> bool:
    """Best-effort one-symbol sample after the Quick confirm guards. Never raises.

    Returns True when a background worker was started. Off (the setting, or
    ``JARVISE_QUICK_GUARD=off`` like the sample lane), a symbol outside the
    Quick universe, a busy worker slot, or any error returns False.
    """
    try:
        if _guard_env_off():
            return False
        symbol = str(intent.get("symbol") or "").strip().upper()
        if symbol not in QUICK_UNIVERSE:
            return False
        if not sampling_on(conn):
            return False
        budget_ms = int(read_inert(conn, "quick_confirm_sample_budget_ms"))
        max_age_ms = int(read_inert(conn, "quick_quote_max_age_rest_ms"))
        path = _db_file(conn)
        if path is None:
            return False
        if not _CONFIRM_SLOT.acquire(blocking=False):
            inc_counter("jarvise_quick_confirm_sample_total", result="busy")
            return False
        started = [False]
        try:

            def work() -> None:
                started[0] = True
                try:
                    confirm_sample_worker(
                        path,
                        symbol,
                        budget_ms=budget_ms,
                        max_age_ms=max_age_ms,
                        client_factory=client_factory,
                    )
                finally:
                    _CONFIRM_SLOT.release()

            (spawn if spawn is not None else _spawn_daemon)(work)
        except BaseException:
            if not started[0]:
                _CONFIRM_SLOT.release()
            raise
        return True
    except Exception as exc:
        logger.warning("quick confirm sample skipped: %s", type(exc).__name__)
        return False


def confirm_sample_worker(
    path: Path,
    symbol: str,
    *,
    budget_ms: int,
    max_age_ms: int,
    client_factory: ClientFactory | None = None,
    clock: ClockFn | None = None,
    mono: MonoFn | None = None,
) -> SampleOutcome:
    """Body of the confirm worker. The caller owns the worker slot. Never raises."""
    wall = clock if clock is not None else _wall_ms
    monotonic = mono if mono is not None else time.monotonic
    conn: sqlite3.Connection | None = None
    try:
        from jarvise_ingest.db import connect

        deadline = monotonic() + budget_ms / _MS
        # No migrate: the confirm connection already migrated this file, and a
        # migrate here would run DDL next to the confirm's own transaction.
        conn = connect(path)
        timeout_s = max(1, math.ceil(budget_ms / _MS))
        started, bodies = _read_three(
            conn,
            (("symbol", symbol),),
            client_factory=client_factory,
            timeout_s=timeout_s,
            deadline=(deadline, monotonic),
            mono=monotonic,
        )
        if bodies is None or monotonic() > deadline:
            inc_counter("jarvise_quick_confirm_sample_total", result="over_budget")
            return SampleOutcome("read_failed")
        stamp = wall()
        batch = parse_quotes(
            *bodies,
            age_ms=_age_ms(started, monotonic()),
            max_age_ms=max_age_ms,
            universe=(symbol,),
        )
        if not batch.quotes:
            inc_counter("jarvise_quick_confirm_sample_total", result="parse_failed")
            return SampleOutcome("parse_failed", errors=batch.errors)
        written = insert_samples(conn, batch.quotes, ts_ms=stamp, source="confirm")
        inc_counter("jarvise_quick_confirm_sample_total", result="ok")
        return SampleOutcome("ok", rows=written, errors=batch.errors)
    except Exception as exc:
        logger.warning("quick confirm sample failed: %s", type(exc).__name__)
        inc_counter("jarvise_quick_confirm_sample_total", result="failed")
        return SampleOutcome("read_failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                logger.warning("quick confirm sample close failed")


def open_live_public(
    conn: sqlite3.Connection,
    client_factory: ClientFactory | None = None,
) -> tuple[Any, Any]:
    """A key-less transport bound to the live host. Only ``public_read`` is used."""
    from jarvise_assist.quick_live import transport as transport_mod

    settings = transport_mod.resolve_transport_settings(conn)
    client = client_factory() if client_factory is not None else transport_mod.open_quick_client(settings)
    try:
        public = transport_mod.QuickTransport(
            base_url=transport_mod.LIVE_FAPI_BASE,
            client=client,
            venue=SAMPLE_VENUE,
            conn=conn,
            settings=settings,
        )
    except BaseException:
        client.close()
        raise
    return public, client


def _read_three(
    conn: sqlite3.Connection,
    pairs: Sequence[tuple[str, str]],
    *,
    client_factory: ClientFactory | None,
    timeout_s: int | None,
    deadline: tuple[float, MonoFn] | None,
    mono: MonoFn,
) -> tuple[float, tuple[Any, Any, Any] | None]:
    """bookTicker, premiumIndex, ticker/price in that order.

    Returns the monotonic time just before the ``bookTicker`` send, and the
    bodies, or None when over the deadline.
    """
    public, client = open_live_public(conn, client_factory)
    try:
        started = mono()
        bodies: list[Any] = []
        for path in (BOOK_PATH, PREMIUM_PATH, PRICE_PATH):
            if deadline is not None and deadline[1]() > deadline[0]:
                return started, None
            bodies.append(public.public_read(path, pairs, timeout_s=timeout_s))
        return started, (bodies[0], bodies[1], bodies[2])
    finally:
        client.close()


def _db_file(conn: sqlite3.Connection) -> Path | None:
    row = conn.execute("PRAGMA database_list").fetchone()
    if row is None:
        return None
    raw = row[2]
    if not raw:
        return None
    return Path(str(raw))


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.rollback()
    except sqlite3.Error:
        logger.warning("quick spread sample rollback failed")


def _spawn_daemon(work: Callable[[], None]) -> None:
    thread = threading.Thread(target=work, name="quick-confirm-sample", daemon=True)
    thread.start()


def _guard_env_off() -> bool:
    # Same "off" token as monitor.parse_guard_mode; monitor imports this module.
    return os.environ.get("JARVISE_QUICK_GUARD", "").strip().lower() == "off"


def _age_ms(started: float, now: float) -> int:
    return max(0, round((now - started) * _MS))


def _wall_ms() -> int:
    return int(time.time() * 1000)
