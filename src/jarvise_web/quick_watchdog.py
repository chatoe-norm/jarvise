"""DB-only Quick watchdog. One daemon thread in the web process.

Reads the guard heartbeat, armed symbols, and rate state on a ``mode=ro``
connection. The only write is the alert claim on ``assist_quick_alert_state``,
through a separate ``mode=rw`` connection. Telegram is the existing
``send_message`` helper. This module does not read ``JARVISE_QUICK_GUARD``:
the web container does not see that variable, and jobs does not write
``guard_mode=off`` (the monitor returns before any write). A stale heartbeat
keeps the previous mode. While a trade is armed, or the armed lookup fails,
a stale row alerts whatever that mode says. A stored ``off`` stays silent
only when nothing is armed and the scope is ``always``.

A missing heartbeat row is not off. Scope ``armed`` (the default) alerts
when a trade is armed or the armed lookup is indeterminate, and stays
silent when that lookup succeeded and nothing is armed. The page is the
same ``ไม่มีแถว`` text scope ``always`` uses, on the same guard key, so a
later stale row inside the cooldown does not send again. Scope ``always``
alerts on a missing row either way. There is no startup grace. D13 (a
missing row stays silent in scope ``armed``) was superseded by the owner's
decision 9 Dec 10:04 BKK.

``quick_unarmed_alert_on`` stays on the guard. This thread does not read
positions. Staleness is ``updated_at_ms`` against one clock read. A stamp
further in the future than ``max(threshold, 60 s)`` is stale. Jobs
``/healthz`` uses ``last_ok_ms`` for the coarse ok flag and the same skew.

Recovery does not delete ``last_sent_ms``. The next alert waits for
``quick_alert_repeat_min``. The claim itself uses a short lease
(``quick_alert_send_timeout_s`` plus 2 s) so a crash between claim and send
can retry. The Telegram call uses that same timeout, and each claim reads
the clock immediately before the insert, so the lease covers the in-flight
send. If Telegram accepts the send and the sent-mark fails, this process
retries only the mark. Another process can still send once the lease
expires. That is the duplicate window.

Rate alerts follow the same scope. Scope ``armed`` pages only while the armed
state is non-empty or indeterminate. A 418 ban and a 429 cooldown are
separate keys per venue. An active ban suppresses that venue's cooldown
page. A later 418 still uses the ban key.

A failed heartbeat read is not a missing row. When the read fails and a
trade is armed, the armed lookup is indeterminate, or the scope is
``always``, the thread pages on its own heartbeat-unreadable key.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from jarvise_assist.quick_live.alerts import _claim, _mark_sent, _release, alert_key
from jarvise_assist.quick_live.settings_inert import inert_int, inert_text, parse_stored_inert
from jarvise_notify.telegram import notify_configured, send_message
from jarvise_obs.metrics import set_gauge

logger = logging.getLogger(__name__)

GUARD_KIND = "guard_down"
GUARD_KEY = alert_key(GUARD_KIND, "-", "-", 0)
HEARTBEAT_KIND = "heartbeat_unreadable"
HEARTBEAT_KEY = alert_key(HEARTBEAT_KIND, "-", "-", 0)
_MS = 1000
_SKEW_FLOOR_MS = 60_000
_CLAIM_MARGIN_S = 2
_HEALTH_TIMEOUT_S = 1.0
_CRASH_WAIT_CAP_S = 30.0
_MARK_RETRY_CAP = 5
_QUICK_MODE_LABELS = ("off", "dryrun", "testnet", "live")
_GUARD_MODE_LABELS = ("off", "alert", "on")
_STREAKS: set[str] = set()
_LAST_SCOPE: str | None = None

SendFn = Callable[[str], int | None]
ClockFn = Callable[[], int]
WaitFn = Callable[[float], bool]
PollFn = Callable[[], None]


@dataclass(frozen=True)
class GuardHealth:
    """Coarse jobs health. Modes stay off this object."""

    ok: bool
    last_ok_age_s: int | None


@dataclass(frozen=True)
class _Action:
    key: str
    kind: str
    text: str


@dataclass(frozen=True)
class _Armed:
    symbols: tuple[str, ...]
    indeterminate: bool


@dataclass
class _PendingMark:
    claim_ms: int
    accepted_ms: int
    tries: int


_PENDING_MARKS: dict[str, _PendingMark] = {}


def reset_watchdog_state() -> None:
    """Drop process memory. Tests call this between cases."""
    global _CURRENT, _LAST_SCOPE
    _CURRENT = None
    _LAST_SCOPE = None
    _STREAKS.clear()
    _PENDING_MARKS.clear()


def _warn_once(token: str, message: str, *args: object) -> None:
    if token in _STREAKS:
        return
    _STREAKS.add(token)
    logger.warning(message, *args)


def _clear_streak(token: str) -> None:
    _STREAKS.discard(token)


def default_db_path() -> Path:
    raw = (os.environ.get("JARVISE_DB") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[2] / "data" / "analytics" / "jarvise.db"


def _uri(path: Path, mode: str) -> str:
    return "file:" + quote(str(path.resolve()), safe="/") + f"?mode={mode}"


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open SQLite with ``mode=ro``. A write on this connection raises."""
    conn = sqlite3.connect(_uri(path, "ro"), uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _open_health(path: Path) -> sqlite3.Connection:
    """One-second budget. The caller issues a single statement."""
    conn = sqlite3.connect(_uri(path, "ro"), uri=True, timeout=_HEALTH_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    return conn


def _open_writer(path: Path, busy_ms: int) -> sqlite3.Connection:
    """``mode=rw`` refuses to create a missing file."""
    conn = sqlite3.connect(_uri(path, "rw"), uri=True, timeout=max(busy_ms, 0) / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")
    return conn


def _wall_ms() -> int:
    return int(time.time() * _MS)


def _default_send(text: str, timeout_s: float | None = None) -> int | None:
    """Send with the watchdog timeout so the claim lease covers the call."""
    if not notify_configured():
        _warn_once("telegram-unset", "quick watchdog telegram unset")
        return None
    _clear_streak("telegram-unset")
    limit = inert_int("quick_alert_send_timeout_s") if timeout_s is None else timeout_s
    try:
        with httpx.Client(timeout=float(limit)) as client:
            return send_message(text, client=client)
    except Exception as exc:
        _warn_once("telegram-fail", "quick watchdog telegram failed: %s", type(exc).__name__)
        return None


def _stored_int(conn: sqlite3.Connection, key: str) -> int:
    token = "settings:" + key
    try:
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key = ?",
            (key,),
        ).fetchone()
    except sqlite3.Error as exc:
        _warn_once(token, "quick watchdog setting failed: %s", type(exc).__name__)
        return inert_int(key)
    if row is None or row["value"] is None:
        _clear_streak(token)
        return inert_int(key)
    try:
        parsed = parse_stored_inert(key, str(row["value"]))
    except (TypeError, ValueError):
        _warn_once(token, "quick watchdog setting failed: %s", key)
        return inert_int(key)
    if type(parsed) is not int:
        _warn_once(token, "quick watchdog setting failed: %s", key)
        return inert_int(key)
    _clear_streak(token)
    return parsed


def _coerce_int(raw: object, key: str) -> int:
    if raw is None:
        return inert_int(key)
    try:
        parsed = parse_stored_inert(key, str(raw))
    except (TypeError, ValueError):
        return inert_int(key)
    if type(parsed) is not int:
        return inert_int(key)
    return parsed


def _scope(conn: sqlite3.Connection) -> str:
    global _LAST_SCOPE
    try:
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key = ?",
            ("quick_watchdog_scope",),
        ).fetchone()
    except sqlite3.Error as exc:
        _warn_once("scope", "quick watchdog setting failed: %s", type(exc).__name__)
        return _LAST_SCOPE or "armed"
    if row is None or row["value"] is None:
        parsed = inert_text("quick_watchdog_scope")
    else:
        try:
            parsed_raw = parse_stored_inert("quick_watchdog_scope", str(row["value"]))
        except (TypeError, ValueError):
            _warn_once("scope", "quick watchdog setting failed: quick_watchdog_scope")
            return _LAST_SCOPE or "armed"
        parsed = str(parsed_raw)
        if parsed not in {"armed", "always"}:
            _warn_once("scope", "quick watchdog setting failed: quick_watchdog_scope")
            return _LAST_SCOPE or "armed"
    _clear_streak("scope")
    _LAST_SCOPE = parsed
    return parsed


def _threshold_ms(conn: sqlite3.Connection) -> int:
    return _stored_int(conn, "quick_hb_miss_mult") * _stored_int(conn, "quick_guard_interval_s") * _MS


def _repeat_ms(conn: sqlite3.Connection) -> int:
    return _stored_int(conn, "quick_alert_repeat_min") * 60_000


def _default_threshold_ms() -> int:
    return inert_int("quick_hb_miss_mult") * inert_int("quick_guard_interval_s") * _MS


def _skew_ms(threshold: int) -> int:
    return max(threshold, _SKEW_FLOOR_MS)


def _is_stale(age_ms: int, threshold: int) -> bool:
    if age_ms < 0:
        return -age_ms > _skew_ms(threshold)
    return age_ms >= threshold


def _armed_state(conn: sqlite3.Connection, now_ms: int) -> _Armed:
    from jarvise_assist.quick_live.armed import armed_rows, ledger_settings_defaults

    try:
        rows = conn.execute(
            """
            SELECT venue, account_fp FROM assist_quick_account
            UNION
            SELECT venue, account_fp FROM assist_quick_identity
            """
        ).fetchall()
    except sqlite3.Error:
        _warn_once("armed", "quick watchdog armed failed")
        return _Armed((), True)
    found: set[str] = set()
    failed = False
    defaults = None
    for row in rows:
        venue = str(row["venue"])
        account = str(row["account_fp"])
        try:
            stamps = conn.execute(
                """
                SELECT DISTINCT symbol FROM assist_quick_identity
                WHERE venue=? AND account_fp=? AND symbol IS NOT NULL
                """,
                (venue, account),
            ).fetchall()
        except sqlite3.Error:
            failed = True
            continue
        if not any(str(item["symbol"]).strip() for item in stamps if item["symbol"] is not None):
            continue
        try:
            try:
                names = armed_rows(conn, venue, account, now_ms=now_ms)
            except ValueError:
                if defaults is None:
                    defaults = ledger_settings_defaults()
                names = armed_rows(conn, venue, account, defaults, now_ms=now_ms)
        except Exception:
            failed = True
            continue
        found.update(names)
    if failed:
        _warn_once("armed", "quick watchdog armed failed")
    else:
        _clear_streak("armed")
    return _Armed(tuple(sorted(found)), failed)


def _guard_text(symbols: tuple[str, ...], age_ms: int | None) -> str:
    who = " ".join(symbols) if symbols else "Quick"
    if age_ms is None:
        age = "ไม่มีแถว"
    else:
        age = f"{abs(age_ms) // _MS} วินาที"
    return f"🚨 guard หยุดทำงาน {who} อายุ {age}"


def _guard_action(
    conn: sqlite3.Connection,
    now_ms: int,
    scope: str,
    threshold: int,
    armed: _Armed,
) -> _Action | None:
    row = conn.execute(
        """
        SELECT guard_mode, updated_at_ms
        FROM assist_quick_heartbeat
        WHERE worker = 'guard'
        """
    ).fetchone()
    if row is None:
        # Owner decision 9 Dec 10:04 BKK supersedes D13. No startup grace.
        if scope == "always" or armed.symbols or armed.indeterminate:
            return _Action(GUARD_KEY, GUARD_KIND, _guard_text(armed.symbols, None))
        return None
    age = now_ms - int(row["updated_at_ms"])
    if not _is_stale(age, threshold):
        return None
    mode = str(row["guard_mode"] or "").strip().lower()
    if armed.symbols or armed.indeterminate:
        return _Action(GUARD_KEY, GUARD_KIND, _guard_text(armed.symbols, age))
    if scope == "always" and mode != "off":
        return _Action(GUARD_KEY, GUARD_KIND, _guard_text((), age))
    return None


def _unreadable_action(scope: str, armed: _Armed) -> _Action | None:
    """Page when the heartbeat cannot be read. A missing row does not come here."""
    if scope != "always" and not armed.symbols and not armed.indeterminate:
        return None
    who = " ".join(armed.symbols) if armed.symbols else "Quick"
    return _Action(HEARTBEAT_KEY, HEARTBEAT_KIND, f"🚨 อ่าน heartbeat ของ guard ไม่ได้ {who}")


def _rate_text(venue: str, kind: str) -> str:
    if kind == "rate_ban":
        return f"🚨 Quick ถูกจำกัดเรต {venue} 418 ban"
    return f"🚨 Quick ถูกจำกัดเรต {venue} cooldown/429"


def _rate_actions(
    conn: sqlite3.Connection,
    now_ms: int,
    scope: str,
    armed: _Armed,
) -> list[_Action]:
    if scope == "armed" and not armed.symbols and not armed.indeterminate:
        return []
    rows = conn.execute(
        """
        SELECT
            venue,
            MAX(CASE WHEN ban_until_ms > ? THEN 1 ELSE 0 END) AS banned,
            MAX(CASE WHEN cooldown_until_ms > ? THEN 1 ELSE 0 END) AS cooling
        FROM assist_quick_rate_state
        GROUP BY venue
        """,
        (now_ms, now_ms),
    ).fetchall()
    actions: list[_Action] = []
    for row in rows:
        venue = str(row["venue"])
        banned = int(row["banned"] or 0) == 1
        if banned:
            actions.append(
                _Action(alert_key("rate_ban", venue, "-", 0), "rate_ban", _rate_text(venue, "rate_ban"))
            )
        elif int(row["cooling"] or 0) == 1:
            actions.append(
                _Action(
                    alert_key("rate_cooldown", venue, "-", 0),
                    "rate_cooldown",
                    _rate_text(venue, "rate_cooldown"),
                )
            )
    return actions


def _plan(conn: sqlite3.Connection, now_ms: int) -> tuple[list[_Action], int, int, int, int]:
    """Guard and rate are planned apart. A failure of one keeps the other.

    Settings that cannot be read fall back to the registry, except scope,
    which keeps the last valid value (``armed`` until one has been read).
    The last value is the Telegram timeout in seconds.
    """
    try:
        scope = _scope(conn)
    except sqlite3.Error as exc:
        _warn_once("scope", "quick watchdog setting failed: %s", type(exc).__name__)
        scope = _LAST_SCOPE or "armed"
    try:
        threshold = _threshold_ms(conn)
    except sqlite3.Error as exc:
        _warn_once("settings:threshold", "quick watchdog setting failed: %s", type(exc).__name__)
        threshold = _default_threshold_ms()
    try:
        repeat_ms = _repeat_ms(conn)
    except sqlite3.Error as exc:
        _warn_once("settings:repeat", "quick watchdog setting failed: %s", type(exc).__name__)
        repeat_ms = inert_int("quick_alert_repeat_min") * 60_000
    try:
        timeout_s = _stored_int(conn, "quick_alert_send_timeout_s")
        lease_ms = (timeout_s + _CLAIM_MARGIN_S) * _MS
    except sqlite3.Error as exc:
        _warn_once("settings:lease", "quick watchdog setting failed: %s", type(exc).__name__)
        timeout_s = inert_int("quick_alert_send_timeout_s")
        lease_ms = (timeout_s + _CLAIM_MARGIN_S) * _MS
    try:
        armed = _armed_state(conn, now_ms)
    except sqlite3.Error:
        _warn_once("armed", "quick watchdog armed failed")
        armed = _Armed((), True)
    actions: list[_Action] = []
    try:
        guard = _guard_action(conn, now_ms, scope, threshold, armed)
    except Exception as exc:
        _warn_once("guard-read", "quick watchdog guard read failed: %s", type(exc).__name__)
        guard = _unreadable_action(scope, armed)
    else:
        _clear_streak("guard-read")
    if guard is not None:
        actions.append(guard)
    try:
        actions.extend(_rate_actions(conn, now_ms, scope, armed))
    except Exception as exc:
        _warn_once("rate-read", "quick watchdog rate read failed: %s", type(exc).__name__)
    else:
        _clear_streak("rate-read")
    return actions, repeat_ms, lease_ms, _skew_ms(threshold), timeout_s


def _release_quiet(conn: sqlite3.Connection, key: str, claim_ms: int) -> None:
    try:
        _release(conn, key, claim_ms=claim_ms)
    except sqlite3.Error as exc:
        _warn_once("release", "quick watchdog release failed: %s", type(exc).__name__)


def _future_stamp(raw: object, limit: int) -> bool:
    if raw is None:
        return False
    if isinstance(raw, bool):
        return True
    if isinstance(raw, int):
        return raw > limit
    if isinstance(raw, str):
        try:
            return int(raw) > limit
        except ValueError:
            return True
    return True


def _normalize_future_dedup(
    conn: sqlite3.Connection,
    keys: list[str],
    now_ms: int,
    skew_ms: int,
) -> None:
    """Clear future claim or sent stamps on this watchdog's keys only.

    A stamp inside the skew stays. Guard rows are not in ``keys``.
    """
    limit = now_ms + skew_ms
    for key in keys:
        row = conn.execute(
            "SELECT claim_ms, last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
            (key,),
        ).fetchone()
        if row is None:
            continue
        clear_claim = _future_stamp(row["claim_ms"], limit)
        clear_sent = _future_stamp(row["last_sent_ms"], limit)
        if not clear_claim and not clear_sent:
            continue
        conn.execute(
            """
            UPDATE assist_quick_alert_state
            SET claim_ms=CASE WHEN ?=1 THEN NULL ELSE claim_ms END,
                last_sent_ms=CASE WHEN ?=1 THEN NULL ELSE last_sent_ms END
            WHERE alert_key=?
            """,
            (1 if clear_claim else 0, 1 if clear_sent else 0, key),
        )
    conn.commit()


def _retry_pending_marks(conn: sqlite3.Connection) -> set[str]:
    """Retry a mark that already reached Telegram. Those keys are not sent again."""
    blocked: set[str] = set()
    for key, pending in list(_PENDING_MARKS.items()):
        if pending.tries >= _MARK_RETRY_CAP:
            _PENDING_MARKS.pop(key, None)
            _warn_once("mark-give-up", "quick watchdog mark gave up")
            continue
        blocked.add(key)
        try:
            _mark_sent(conn, key, pending.accepted_ms, claim_ms=pending.claim_ms)
        except sqlite3.Error as exc:
            pending.tries += 1
            if pending.tries >= _MARK_RETRY_CAP:
                _PENDING_MARKS.pop(key, None)
                _warn_once("mark-give-up", "quick watchdog mark gave up")
            else:
                _warn_once("mark", "quick watchdog mark failed: %s", type(exc).__name__)
            continue
        row = conn.execute(
            "SELECT last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
            (key,),
        ).fetchone()
        _PENDING_MARKS.pop(key, None)
        blocked.discard(key)
        if row is not None and row["last_sent_ms"] is not None:
            _clear_streak("mark")
    return blocked


def _bind_send(send: SendFn, timeout_s: int) -> SendFn:
    if send is not _default_send:
        return send

    def bound(text: str) -> int | None:
        return _default_send(text, timeout_s=timeout_s)

    return bound


def _apply(
    conn: sqlite3.Connection,
    actions: list[_Action],
    now_ms: int,
    repeat_ms: int,
    lease_ms: int,
    skew_ms: int,
    send: SendFn,
    clock: ClockFn,
    *,
    default_sender: bool,
) -> int:
    """Send only after a claim. Release that same claim token on a soft fail.

    ``claim_ms`` is a fresh clock read immediately before the claim. The
    sent-mark and the release both pass that token, so a newer claim is left
    alone. A failed sent-mark is retried without another Telegram call.
    """
    try:
        _normalize_future_dedup(conn, [action.key for action in actions], now_ms, skew_ms)
    except sqlite3.Error as exc:
        _warn_once("normalize", "quick watchdog normalize failed: %s", type(exc).__name__)
    blocked = _retry_pending_marks(conn)
    sent = 0
    for action in actions:
        if action.key in blocked or action.key in _PENDING_MARKS:
            continue
        claim_ms = clock()
        if not _claim(
            conn,
            action.key,
            claim_ms,
            action.kind,
            repeat_ms,
            claim_lease_ms=lease_ms,
        ):
            continue
        try:
            message_id = send(action.text)
        except Exception as exc:
            _warn_once("telegram-fail", "quick watchdog telegram failed: %s", type(exc).__name__)
            _release_quiet(conn, action.key, claim_ms)
            continue
        if message_id is None:
            if not default_sender:
                _warn_once("telegram-soft", "quick watchdog telegram soft-fail")
            _release_quiet(conn, action.key, claim_ms)
            continue
        accepted_ms = clock()
        try:
            _mark_sent(conn, action.key, accepted_ms, claim_ms=claim_ms)
        except sqlite3.Error as exc:
            _PENDING_MARKS[action.key] = _PendingMark(claim_ms, accepted_ms, 1)
            _warn_once("mark", "quick watchdog mark failed: %s", type(exc).__name__)
            continue
        _clear_streak("mark")
        sent += 1
    return sent


def poll_once(
    path: Path,
    *,
    now_ms: int,
    send: SendFn | None = None,
    clock: ClockFn | None = None,
) -> int:
    """One pass. Returns how many Telegram sends were accepted."""
    sender = _default_send if send is None else send
    ticker = clock if clock is not None else (lambda: now_ms)
    try:
        return _poll_body(path, now_ms, sender, ticker)
    finally:
        set_gauge("jarvise_quick_watchdog_last_poll_ms", float(now_ms))


def _poll_body(path: Path, now_ms: int, sender: SendFn, clock: ClockFn) -> int:
    try:
        ro = open_readonly(path)
    except sqlite3.Error as exc:
        _warn_once("db-open", "quick watchdog database failed: %s", type(exc).__name__)
        return 0
    _clear_streak("db-open")
    try:
        busy_ms = _stored_int(ro, "quick_db_busy_ms")
        actions, repeat_ms, lease_ms, skew_ms, timeout_s = _plan(ro, now_ms)
    finally:
        ro.close()
    if not actions:
        return 0
    try:
        writer = _open_writer(path, busy_ms)
    except sqlite3.Error as exc:
        _warn_once("db-write", "quick watchdog database failed: %s", type(exc).__name__)
        return 0
    try:
        return _apply(
            writer,
            actions,
            now_ms,
            repeat_ms,
            lease_ms,
            skew_ms,
            _bind_send(sender, timeout_s),
            clock,
            default_sender=sender is _default_send,
        )
    except Exception as exc:
        _warn_once("db-write", "quick watchdog claim failed: %s", type(exc).__name__)
        return 0
    finally:
        writer.close()


_HEALTH_SQL = """
SELECT
    guard_mode,
    last_ok_ms,
    (
        SELECT value FROM assist_quick_inert_setting
        WHERE key = 'quick_hb_miss_mult'
    ) AS miss_mult,
    (
        SELECT value FROM assist_quick_inert_setting
        WHERE key = 'quick_guard_interval_s'
    ) AS interval_s
FROM assist_quick_heartbeat
WHERE worker = 'guard'
"""


def read_guard_health(path: Path, now_ms: int) -> GuardHealth:
    """Coarse guard health from one heartbeat row.

    The connection waits at most one second, and this function runs one
    statement. A lock, a timeout, or any other read failure returns
    ``ok`` false and a null age. A stamp further in the future than
    ``max(threshold, 60 s)`` does the same. A small negative age inside
    that tolerance is fresh.
    """
    try:
        conn = _open_health(path)
        try:
            row = conn.execute(_HEALTH_SQL).fetchone()
        finally:
            conn.close()
    except Exception as exc:
        _warn_once("health", "quick guard health failed: %s", type(exc).__name__)
        return GuardHealth(False, None)
    _clear_streak("health")
    if row is None:
        return GuardHealth(False, None)
    mode = str(row["guard_mode"] or "").strip().lower()
    raw_ok = row["last_ok_ms"]
    last_ok = int(raw_ok) if raw_ok is not None else 0
    if last_ok <= 0:
        return GuardHealth(False, None)
    threshold = (
        _coerce_int(row["miss_mult"], "quick_hb_miss_mult")
        * _coerce_int(row["interval_s"], "quick_guard_interval_s")
        * _MS
    )
    delta = now_ms - last_ok
    if delta < 0 and -delta > _skew_ms(threshold):
        return GuardHealth(False, None)
    age_s = 0 if delta < 0 else delta // _MS
    if mode == "off":
        return GuardHealth(False, age_s)
    if delta < 0:
        return GuardHealth(True, 0)
    return GuardHealth(delta < threshold, age_s)


def _publish_mode(name: str, labels: tuple[str, ...], current: str) -> None:
    wanted = set(labels)
    if current:
        wanted.add(current)
    for label in sorted(wanted):
        set_gauge(name, 1.0 if label == current else 0.0, mode=label)


def publish_guard_gauges(path: Path) -> None:
    """Token-gated metrics. The route's auth is unchanged.

    Every known mode label is written on each call, 1 for the current mode
    and 0 for the others. ``last_ok_ms`` at or below 0 is not written.
    """
    conn = open_readonly(path)
    try:
        row = conn.execute(
            """
            SELECT quick_mode, guard_mode, last_ok_ms
            FROM assist_quick_heartbeat
            WHERE worker = 'guard'
            """
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        _publish_mode("jarvise_quick_mode", _QUICK_MODE_LABELS, "")
        _publish_mode("jarvise_quick_guard_mode", _GUARD_MODE_LABELS, "")
        return
    quick_mode = str(row["quick_mode"] or "")
    guard_mode = str(row["guard_mode"] or "")
    _publish_mode("jarvise_quick_mode", _QUICK_MODE_LABELS, quick_mode)
    _publish_mode("jarvise_quick_guard_mode", _GUARD_MODE_LABELS, guard_mode)
    raw_ok = row["last_ok_ms"]
    if raw_ok is not None and int(raw_ok) > 0:
        set_gauge("jarvise_quick_guard_last_ok_ms", float(raw_ok))


class QuickWatchdog:
    """Daemon thread. ``stop`` sets an event and does not join."""

    def __init__(
        self,
        db_path: Path,
        *,
        clock: ClockFn,
        wait: WaitFn | None,
        send: SendFn,
        poll: PollFn | None = None,
    ) -> None:
        self.db_path = db_path
        self._clock = clock
        self._wait_fn = wait
        self._send = send
        self._poll = poll
        self._stop = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop.clear()
        thread = threading.Thread(target=self._loop, name="quick-watchdog", daemon=True)
        self.thread = thread
        thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _wait(self, seconds: float) -> bool:
        if self._wait_fn is not None:
            return bool(self._wait_fn(seconds))
        if seconds < 0:
            seconds = 0.0
        return self._stop.wait(seconds)

    def _poll_s(self) -> float:
        try:
            conn = open_readonly(self.db_path)
        except sqlite3.Error:
            return float(inert_int("quick_watchdog_poll_s"))
        try:
            return float(_stored_int(conn, "quick_watchdog_poll_s"))
        finally:
            conn.close()

    def _backoff_s(self, crashes: int) -> float:
        base = inert_int("quick_monitor_restart_backoff_s")
        cap = inert_int("quick_monitor_restart_backoff_max_s")
        try:
            conn = open_readonly(self.db_path)
        except sqlite3.Error:
            conn = None
        if conn is not None:
            try:
                base = _stored_int(conn, "quick_monitor_restart_backoff_s")
                cap = _stored_int(conn, "quick_monitor_restart_backoff_max_s")
            finally:
                conn.close()
        if cap < base:
            cap = base
        steps = crashes - 1
        if steps < 0:
            steps = 0
        if steps > 16:
            steps = 16
        delay = base * (2**steps)
        if delay > cap:
            return float(cap)
        return float(delay)

    def _fallback_s(self) -> float:
        return float(inert_int("quick_watchdog_poll_s"))

    def _loop(self) -> None:
        crashes = 0
        while not self._stop.is_set():
            delay = self._fallback_s()
            try:
                if self._poll is not None:
                    self._poll()
                else:
                    now_ms = self._clock()
                    poll_once(self.db_path, now_ms=now_ms, send=self._send, clock=self._clock)
                crashes = 0
                delay = self._poll_s()
            except Exception as exc:
                crashes += 1
                logger.warning("quick watchdog crashed: %s", type(exc).__name__)
                try:
                    delay = self._backoff_s(crashes)
                except Exception as inner:
                    logger.warning("quick watchdog crashed: %s", type(inner).__name__)
                    delay = self._fallback_s()
                floor = self._fallback_s()
                if delay < floor:
                    delay = floor
                if delay > _CRASH_WAIT_CAP_S:
                    delay = _CRASH_WAIT_CAP_S
            try:
                if self._wait(delay):
                    return
            except Exception as exc:
                logger.warning("quick watchdog crashed: %s", type(exc).__name__)
                return


_CURRENT: QuickWatchdog | None = None


def start_quick_watchdog(
    *,
    force: bool = False,
    db_path: Path | None = None,
    clock: ClockFn | None = None,
    wait: WaitFn | None = None,
    send: SendFn | None = None,
) -> QuickWatchdog | None:
    """Start the daemon. Under pytest this returns without starting a thread.

    A second call returns the live thread. Path resolution, construction,
    and ``Thread.start`` failures are logged and return ``None``. A later
    call tries again. Importing the web app cannot fail here.
    """
    global _CURRENT
    if not force and "pytest" in sys.modules:
        return None
    if _CURRENT is not None and _CURRENT.thread is not None and _CURRENT.thread.is_alive():
        return _CURRENT
    try:
        dog = QuickWatchdog(
            default_db_path() if db_path is None else db_path,
            clock=_wall_ms if clock is None else clock,
            wait=wait,
            send=_default_send if send is None else send,
        )
        dog.start()
    except Exception as exc:
        logger.error("quick watchdog start failed: %s", type(exc).__name__)
        return None
    _CURRENT = dog
    return dog
