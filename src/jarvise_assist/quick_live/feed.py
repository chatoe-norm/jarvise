"""One ledger repair pass. Nothing here schedules the next one, and nothing sends."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from decimal import Decimal

from jarvise_assist.quick_live.armed import armed_rows
from jarvise_assist.quick_live.ledger import (
    AlertHook,
    LedgerIoError,
    LedgerReader,
    LedgerResult,
    LedgerSettings,
    repair_ledger,
)
from jarvise_assist.quick_live.repo import inert_overrides
from jarvise_assist.quick_live.settings_inert import inert_int, parse_stored_inert
from jarvise_assist.quick_live.transport import QuickReadError

logger = logging.getLogger(__name__)

_MS_PER_S = 1000
_FEED_OK = "ok"
_SOURCE = "feed"


@dataclass(frozen=True)
class FeedResult:
    """One pass. ``skipped`` means nothing was armed, so the reader was not called."""

    ok: bool
    reason: str


@dataclass(frozen=True)
class FeedStatus:
    """Stored feed health. ``reason`` is ``never_run``, ``ok``, ``stale``, or ``failing``."""

    active: bool
    last_ok_ms: int | None
    age_ms: int | None
    reason: str


def run_feed_pass(
    conn: sqlite3.Connection,
    reader: LedgerReader,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    alert: AlertHook | None = None,
    settings: LedgerSettings | None = None,
) -> FeedResult:
    """Repair armed symbols once. An empty armed set returns ``skipped`` and does not read.

    Income is stored by ``repair_ledger``. There is no separate income poll.
    Consecutive failures are counted on ``assist_quick_feed_state``. The alert
    fires once when the count reaches ``quick_alert_fail_passes``, and again
    only after a success has reset it. An equity sample failure is logged and
    alerted. It does not change this result.
    """
    if not armed_rows(conn, venue, account_fp, settings, now_ms=now_ms):
        return FeedResult(True, "skipped")
    try:
        result = repair_ledger(
            conn,
            venue=venue,
            account_fp=account_fp,
            symbols=(),
            reader=reader,
            now_ms=now_ms,
            alert=alert,
            settings=settings,
        )
    except QuickReadError:
        result = LedgerResult(False, "reader_io")
    except LedgerIoError:
        result = LedgerResult(False, "reader_io")
    failures = _record_state(conn, venue, account_fp, now_ms, result)
    if not result.ok and failures == _setting(conn, "quick_alert_fail_passes"):
        _hook(alert, "feed_failing", {"reason": result.reason, "failures": str(failures)})
    if result.ok:
        _sample_equity(conn, reader, venue=venue, account_fp=account_fp, now_ms=now_ms, alert=alert)
    return FeedResult(result.ok, result.reason)


def feed_status(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    *,
    now_ms: int,
    settings: LedgerSettings | None = None,
) -> FeedStatus:
    """Health of the stored feed row. A skip does not write one, so a prior row stays."""
    del settings
    row = conn.execute(
        """
        SELECT last_ok_ms, consecutive_failures
        FROM assist_quick_feed_state
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchone()
    if row is None:
        return FeedStatus(False, None, None, "never_run")
    failures = int(row["consecutive_failures"])
    last_ok = row["last_ok_ms"]
    if last_ok is None:
        if failures > 0:
            return FeedStatus(False, None, None, "failing")
        return FeedStatus(False, None, None, "never_run")
    age = now_ms - int(last_ok)
    if failures > 0:
        return FeedStatus(False, int(last_ok), age, "failing")
    limit = _setting(conn, "quick_feed_stale_mult") * _setting(conn, "quick_feed_interval_s") * _MS_PER_S
    if age > limit:
        return FeedStatus(False, int(last_ok), age, "stale")
    return FeedStatus(True, int(last_ok), age, _FEED_OK)


def _record_state(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
    result: LedgerResult,
) -> int:
    previous = conn.execute(
        """
        SELECT consecutive_failures FROM assist_quick_feed_state
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchone()
    prior = 0 if previous is None else int(previous["consecutive_failures"])
    failures = 0 if result.ok else prior + 1
    last_ok = now_ms if result.ok else None
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_feed_state (
                venue, account_fp, last_attempt_ms, last_ok_ms, last_reason, consecutive_failures
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(venue, account_fp) DO UPDATE SET
                last_attempt_ms=excluded.last_attempt_ms,
                last_ok_ms=COALESCE(excluded.last_ok_ms, assist_quick_feed_state.last_ok_ms),
                last_reason=excluded.last_reason,
                consecutive_failures=excluded.consecutive_failures
            """,
            (venue, account_fp, now_ms, last_ok, result.reason, failures),
        )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
    if not result.ok:
        logger.warning("quick feed pass failed: %s", result.reason)
    return failures


def _sample_equity(
    conn: sqlite3.Connection,
    reader: LedgerReader,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    alert: AlertHook | None,
) -> None:
    interval_s = _setting(conn, "quick_equity_sample_interval_s")
    if interval_s <= 0:
        return
    if not _sample_due(conn, venue, account_fp, now_ms, interval_s):
        return
    try:
        wallet = getattr(reader, "usdt_wallet", None)
        cached = getattr(reader, "cached_unrealized_usdt", None)
        if wallet is None or cached is None:
            raise QuickReadError("equity sample has no cached read")
        balance, _available = wallet()
        upnl_text = cached()
        if type(upnl_text) is not str:
            raise QuickReadError("equity sample unrealised pnl")
        upnl = Decimal(upnl_text)
        equity = balance + upnl
        conn.execute(
            """
            INSERT INTO assist_quick_equity_sample (
                ts_ms, venue, account_fp, wallet_usdt, upnl_usdt, equity_usdt, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_ms,
                venue,
                account_fp,
                format(balance, "f"),
                format(upnl, "f"),
                format(equity, "f"),
                _SOURCE,
            ),
        )
        conn.commit()
    except (QuickReadError, LedgerIoError, sqlite3.Error, ValueError, TypeError, ArithmeticError) as exc:
        logger.warning("quick equity sample failed: %s", type(exc).__name__)
        _hook(alert, "equity_sample_failed", {"reason": type(exc).__name__})


def _sample_due(conn: sqlite3.Connection, venue: str, account_fp: str, now_ms: int, interval_s: int) -> bool:
    row = conn.execute(
        """
        SELECT MAX(ts_ms) AS ts FROM assist_quick_equity_sample
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchone()
    if row is None or row["ts"] is None:
        return True
    return now_ms - int(row["ts"]) > interval_s * _MS_PER_S


def _setting(conn: sqlite3.Connection, key: str) -> int:
    stored = inert_overrides(conn)
    if key not in stored:
        return inert_int(key)
    parsed = parse_stored_inert(key, stored[key])
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


def _hook(alert: AlertHook | None, kind: str, payload: dict[str, str]) -> None:
    if alert is None:
        return
    try:
        alert(kind, payload)
    except Exception:
        logger.warning("quick feed alert failed: %s", kind)
