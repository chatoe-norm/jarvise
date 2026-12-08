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
    rate_block_reason,
    repair_ledger,
    tracked_symbols,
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
    """One pass. ``skipped`` means nothing was armed, so the reader was not called.

    ``unarmed_tracked`` is how many tracked symbols have no identity stamp.
    This pass does not alert on that count.
    """

    ok: bool
    reason: str
    unarmed_tracked: int = 0


@dataclass(frozen=True)
class FeedStatus:
    """Health from ``feed_status``. Call that, which already checks ``armed_rows``.

    ``reason`` is ``idle``, ``never_run``, ``ok``, ``pending``, ``stale``,
    ``failing``, or ``banned``. ``idle`` means nothing is armed. ``pending``
    means the last repair ran and unresolved attempts remain. ``banned`` means
    a rate hold or ban is still active.
    """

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
    only after a success has reset it. An equity sample failure alerts on the
    first miss of a streak and does not change this result. The wallet read
    and the unrealised PnL are not one timestamp: PnL comes from the position
    read inside the repair, and the wallet is read after that. The gap only
    matters when 7b freezes ``day_start_equity``. A settings or parse error
    alerts and does not leave this function. ``QuickReadError`` and
    ``LedgerIoError`` stay ``reader_io``; any other repair error is ``internal``.
    """
    try:
        tracked = tracked_symbols(conn, venue, account_fp, settings, now_ms=now_ms)
        armed = armed_rows(conn, venue, account_fp, settings, now_ms=now_ms)
    except (ValueError, TypeError) as exc:
        logger.warning("quick feed setting failed: %s", type(exc).__name__)
        _hook(alert, "feed_settings", {"reason": type(exc).__name__})
        return FeedResult(False, "internal")
    unarmed = len({name.upper() for name in tracked} - {name.upper() for name in armed})
    if not armed:
        return FeedResult(True, "skipped", unarmed)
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
    except Exception:
        result = LedgerResult(False, "internal")
    failures = _record_state(conn, venue, account_fp, now_ms, result)
    threshold = _optional_setting(conn, "quick_alert_fail_passes", alert)
    if threshold is not None and not result.ok and failures == threshold:
        _hook(alert, "feed_failing", {"reason": result.reason, "failures": str(failures)})
    if result.ok:
        _sample_equity(conn, reader, venue=venue, account_fp=account_fp, now_ms=now_ms, alert=alert)
    return FeedResult(result.ok, result.reason, unarmed)


def feed_status(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    *,
    now_ms: int,
    settings: LedgerSettings | None = None,
) -> FeedStatus:
    """Health for consumers. This already checks ``armed_rows`` and does not write.

    An empty armed set is ``idle`` even when an older row says failing or
    stale. ``pending`` is a repair that ran while unresolved attempts remain.
    ``banned`` is a rate hold or ban still active in ``assist_quick_rate_state``.
    """
    row = conn.execute(
        """
        SELECT last_ok_ms, last_reason, consecutive_failures
        FROM assist_quick_feed_state
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchone()
    if not armed_rows(conn, venue, account_fp, settings, now_ms=now_ms):
        return _status_row(row, now_ms, "idle", active=False)
    if rate_block_reason(conn, venue, now_ms) is not None:
        return _status_row(row, now_ms, "banned", active=False)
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
    if row["last_reason"] == "pending":
        return FeedStatus(True, int(last_ok), age, "pending")
    return FeedStatus(True, int(last_ok), age, _FEED_OK)


def _status_row(
    row: sqlite3.Row | None,
    now_ms: int,
    reason: str,
    *,
    active: bool,
) -> FeedStatus:
    if row is None or row["last_ok_ms"] is None:
        return FeedStatus(active, None, None, reason)
    last_ok = int(row["last_ok_ms"])
    return FeedStatus(active, last_ok, now_ms - last_ok, reason)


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
    """Wallet plus the repair's cached unrealised PnL.

    Those two numbers are not from the same moment. The position read happens
    during ``repair_ledger``; the wallet read happens here, afterwards. The
    skew only matters for the later ``day_start_equity`` freeze. A failed
    attempt alerts once per streak and is not retried before
    ``quick_equity_sample_interval_s``.
    """
    try:
        interval_s = _setting(conn, "quick_equity_sample_interval_s")
    except (ValueError, TypeError) as exc:
        logger.warning("quick equity sample failed: %s", type(exc).__name__)
        _hook(alert, "feed_settings", {"reason": type(exc).__name__})
        return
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
        _note_equity(conn, venue, account_fp, now_ms, "equity_sample_ok")
        conn.commit()
    except (QuickReadError, LedgerIoError, sqlite3.Error, ValueError, TypeError, ArithmeticError) as exc:
        logger.warning("quick equity sample failed: %s", type(exc).__name__)
        if conn.in_transaction:
            conn.rollback()
        previous = _note_equity(conn, venue, account_fp, now_ms, "equity_sample_failed")
        try:
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            previous = None
        if previous != "equity_sample_failed":
            _hook(alert, "equity_sample_failed", {"reason": type(exc).__name__})


def _sample_due(conn: sqlite3.Connection, venue: str, account_fp: str, now_ms: int, interval_s: int) -> bool:
    row = conn.execute(
        """
        SELECT MAX(ts_ms) AS ts FROM assist_quick_equity_sample
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchone()
    latest = None if row is None or row["ts"] is None else int(row["ts"])
    attempt = _equity_attempt_ms(conn, venue, account_fp)
    if attempt is not None and (latest is None or attempt > latest):
        latest = attempt
    if latest is None:
        return True
    return now_ms - latest > interval_s * _MS_PER_S


def _equity_key(venue: str, account_fp: str) -> str:
    return f"equity_sample:{venue}:{account_fp}"


def _equity_attempt_ms(conn: sqlite3.Connection, venue: str, account_fp: str) -> int | None:
    row = conn.execute(
        "SELECT last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
        (_equity_key(venue, account_fp),),
    ).fetchone()
    if row is None or row["last_sent_ms"] is None:
        return None
    return int(row["last_sent_ms"])


def _note_equity(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
    kind: str,
) -> str | None:
    """Remember this equity attempt. Returns the previous kind, if any."""
    key = _equity_key(venue, account_fp)
    row = conn.execute(
        "SELECT last_kind FROM assist_quick_alert_state WHERE alert_key=?",
        (key,),
    ).fetchone()
    previous = None if row is None or row["last_kind"] is None else str(row["last_kind"])
    conn.execute(
        """
        INSERT INTO assist_quick_alert_state (
            alert_key, claim_ms, last_sent_ms, last_kind, detail_json
        ) VALUES (?, NULL, ?, ?, NULL)
        ON CONFLICT(alert_key) DO UPDATE SET
            last_sent_ms=excluded.last_sent_ms,
            last_kind=excluded.last_kind
        """,
        (key, now_ms, kind),
    )
    return previous


def _optional_setting(conn: sqlite3.Connection, key: str, alert: AlertHook | None) -> int | None:
    """The stored integer, or None after an alert when the value will not parse."""
    try:
        return _setting(conn, key)
    except (ValueError, TypeError) as exc:
        logger.warning("quick feed setting failed: %s", type(exc).__name__)
        _hook(alert, "feed_settings", {"reason": type(exc).__name__})
        return None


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
