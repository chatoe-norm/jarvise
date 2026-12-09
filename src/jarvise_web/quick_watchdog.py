"""DB-only Quick watchdog. One daemon thread in the web process.

Reads the guard heartbeat, armed symbols, and rate state on a ``mode=ro``
connection. The only write is the alert claim on ``assist_quick_alert_state``,
through a separate connection. Telegram is the existing ``send_message``
helper. This module does not read ``JARVISE_QUICK_GUARD``: the web container
does not see that variable. ``guard_mode`` on the ``guard`` heartbeat row is
the off switch. A missing row is not off.

``quick_unarmed_alert_on`` stays on the guard. This thread does not read
positions. Staleness is ``updated_at_ms`` against one clock read. Jobs
``/healthz`` uses ``last_ok_ms`` for the coarse ok flag.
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

from jarvise_assist.quick_live.alerts import _claim, _mark_sent, _release, alert_key
from jarvise_assist.quick_live.settings_inert import inert_int, inert_text, parse_stored_inert
from jarvise_notify.telegram import notify_configured, send_message
from jarvise_obs.metrics import set_gauge

logger = logging.getLogger(__name__)

GUARD_KIND = "guard_down"
RATE_KIND = "rate_ban"
GUARD_KEY = alert_key(GUARD_KIND, "-", "-", 0)
RATE_KEY = alert_key(RATE_KIND, "-", "-", 0)
_MS = 1000
_DB_WARNED = False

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
    op: str


def default_db_path() -> Path:
    raw = (os.environ.get("JARVISE_DB") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[2] / "data" / "analytics" / "jarvise.db"


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open SQLite with ``mode=ro``. A write on this connection raises."""
    uri = "file:" + quote(str(path.resolve()), safe="/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _open_writer(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _wall_ms() -> int:
    return int(time.time() * _MS)


def _default_send(text: str) -> int | None:
    if not notify_configured():
        logger.warning("quick watchdog telegram unset")
        return None
    try:
        return send_message(text)
    except Exception as exc:
        logger.warning("quick watchdog telegram failed: %s", type(exc).__name__)
        return None


def _stored_int(conn: sqlite3.Connection, key: str) -> int:
    try:
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key = ?",
            (key,),
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning("quick watchdog setting failed: %s", type(exc).__name__)
        return inert_int(key)
    if row is None or row["value"] is None:
        return inert_int(key)
    try:
        parsed = parse_stored_inert(key, str(row["value"]))
    except (TypeError, ValueError):
        logger.warning("quick watchdog setting failed: %s", key)
        return inert_int(key)
    if type(parsed) is not int:
        logger.warning("quick watchdog setting failed: %s", key)
        return inert_int(key)
    return parsed


def _scope(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key = ?",
            ("quick_watchdog_scope",),
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning("quick watchdog setting failed: %s", type(exc).__name__)
        return "armed"
    if row is None or row["value"] is None:
        return inert_text("quick_watchdog_scope")
    try:
        parsed = parse_stored_inert("quick_watchdog_scope", str(row["value"]))
    except (TypeError, ValueError):
        logger.warning("quick watchdog setting failed: quick_watchdog_scope")
        return "armed"
    if parsed not in {"armed", "always"}:
        logger.warning("quick watchdog setting failed: quick_watchdog_scope")
        return "armed"
    return str(parsed)


def _threshold_ms(conn: sqlite3.Connection) -> int:
    return _stored_int(conn, "quick_hb_miss_mult") * _stored_int(conn, "quick_guard_interval_s") * _MS


def _repeat_ms(conn: sqlite3.Connection) -> int:
    return _stored_int(conn, "quick_alert_repeat_min") * 60_000


def _symbols(conn: sqlite3.Connection, now_ms: int) -> tuple[str, ...]:
    from jarvise_assist.quick_live.armed import armed_rows, ledger_settings_defaults

    rows = conn.execute(
        """
        SELECT venue, account_fp FROM assist_quick_account
        UNION
        SELECT venue, account_fp FROM assist_quick_identity
        """
    ).fetchall()
    found: set[str] = set()
    defaults = None
    for row in rows:
        venue = str(row["venue"])
        account = str(row["account_fp"])
        try:
            names = armed_rows(conn, venue, account, now_ms=now_ms)
        except ValueError:
            # The ledger loader rejects the whole override table when any row
            # is unreadable. Fall back to registry defaults and keep the same
            # predicate.
            logger.warning("quick watchdog setting failed: armed")
            if defaults is None:
                defaults = ledger_settings_defaults()
            names = armed_rows(conn, venue, account, defaults, now_ms=now_ms)
        found.update(names)
    return tuple(sorted(found))


def _guard_text(symbols: tuple[str, ...], age_ms: int | None) -> str:
    who = " ".join(symbols) if symbols else "Quick"
    if age_ms is None:
        age = "ไม่มีแถว"
    else:
        age = f"{max(age_ms, 0) // _MS} วินาที"
    return f"🚨 guard หยุดทำงาน {who} อายุ {age}"


def _exists(conn: sqlite3.Connection, key: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM assist_quick_alert_state WHERE alert_key = ?",
        (key,),
    ).fetchone()
    return row is not None


def _clear(key: str, kind: str, conn: sqlite3.Connection) -> _Action | None:
    if not _exists(conn, key):
        return None
    return _Action(key, kind, "", "clear")


def _guard_action(conn: sqlite3.Connection, now_ms: int, scope: str, threshold: int) -> _Action | None:
    row = conn.execute(
        """
        SELECT guard_mode, updated_at_ms
        FROM assist_quick_heartbeat
        WHERE worker = 'guard'
        """
    ).fetchone()
    if row is not None and str(row["guard_mode"] or "").strip().lower() == "off":
        return _clear(GUARD_KEY, GUARD_KIND, conn)
    if row is None:
        if scope != "always":
            return None
        return _Action(GUARD_KEY, GUARD_KIND, _guard_text(_symbols(conn, now_ms), None), "send")
    age = now_ms - int(row["updated_at_ms"])
    if age < 0 or age < threshold:
        return _clear(GUARD_KEY, GUARD_KIND, conn)
    symbols = _symbols(conn, now_ms)
    if scope == "armed" and not symbols:
        return None
    return _Action(GUARD_KEY, GUARD_KIND, _guard_text(symbols, age), "send")


def _rate_hot(conn: sqlite3.Connection, now_ms: int) -> bool:
    row = conn.execute(
        """
        SELECT
            MAX(CASE WHEN ban_until_ms > ? THEN 1 ELSE 0 END) AS banned,
            MAX(CASE WHEN cooldown_until_ms > ? THEN 1 ELSE 0 END) AS cooling
        FROM assist_quick_rate_state
        """,
        (now_ms, now_ms),
    ).fetchone()
    if row is None:
        return False
    return int(row["banned"] or 0) == 1 or int(row["cooling"] or 0) == 1


def _rate_action(conn: sqlite3.Connection, now_ms: int) -> _Action | None:
    if not _rate_hot(conn, now_ms):
        return _clear(RATE_KEY, RATE_KIND, conn)
    return _Action(RATE_KEY, RATE_KIND, "🚨 Quick ถูกจำกัดเรต", "send")


def _plan(conn: sqlite3.Connection, now_ms: int) -> tuple[list[_Action], int]:
    actions: list[_Action] = []
    guard = _guard_action(conn, now_ms, _scope(conn), _threshold_ms(conn))
    if guard is not None:
        actions.append(guard)
    rate = _rate_action(conn, now_ms)
    if rate is not None:
        actions.append(rate)
    return actions, _repeat_ms(conn)


def _release_quiet(conn: sqlite3.Connection, key: str) -> None:
    try:
        _release(conn, key)
    except sqlite3.Error as exc:
        logger.warning("quick watchdog release failed: %s", type(exc).__name__)


def _apply(
    conn: sqlite3.Connection,
    actions: list[_Action],
    now_ms: int,
    repeat_ms: int,
    send: SendFn,
) -> int:
    sent = 0
    for action in actions:
        if action.op == "clear":
            conn.execute("DELETE FROM assist_quick_alert_state WHERE alert_key = ?", (action.key,))
            conn.commit()
            continue
        if not _claim(conn, action.key, now_ms, action.kind, repeat_ms):
            continue
        try:
            message_id = send(action.text)
        except Exception as exc:
            logger.warning("quick watchdog telegram failed: %s", type(exc).__name__)
            _release_quiet(conn, action.key)
            continue
        if message_id is None:
            if send is not _default_send:
                logger.warning("quick watchdog telegram soft-fail")
            _release_quiet(conn, action.key)
            continue
        try:
            _mark_sent(conn, action.key, now_ms)
        except sqlite3.Error as exc:
            logger.warning("quick watchdog mark failed: %s", type(exc).__name__)
            continue
        sent += 1
    return sent


def poll_once(path: Path, *, now_ms: int, send: SendFn | None = None) -> int:
    """One pass. Returns how many Telegram sends were accepted."""
    global _DB_WARNED
    sender = _default_send if send is None else send
    try:
        ro = open_readonly(path)
    except sqlite3.Error as exc:
        if not _DB_WARNED:
            logger.warning("quick watchdog database failed: %s", type(exc).__name__)
            _DB_WARNED = True
        return 0
    _DB_WARNED = False
    try:
        try:
            actions, repeat_ms = _plan(ro, now_ms)
        except sqlite3.Error as exc:
            logger.warning("quick watchdog database failed: %s", type(exc).__name__)
            return 0
    finally:
        ro.close()
    if not actions:
        return 0
    try:
        writer = _open_writer(path)
    except sqlite3.Error as exc:
        logger.warning("quick watchdog database failed: %s", type(exc).__name__)
        return 0
    try:
        return _apply(writer, actions, now_ms, repeat_ms, sender)
    except Exception as exc:
        logger.warning("quick watchdog claim failed: %s", type(exc).__name__)
        return 0
    finally:
        writer.close()


def read_guard_health(path: Path, now_ms: int) -> GuardHealth:
    """Coarse guard health from ``last_ok_ms``. A missing file raises."""
    conn = open_readonly(path)
    try:
        threshold = _threshold_ms(conn)
        row = conn.execute(
            """
            SELECT guard_mode, last_ok_ms
            FROM assist_quick_heartbeat
            WHERE worker = 'guard'
            """
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return GuardHealth(False, None)
    mode = str(row["guard_mode"] or "").strip().lower()
    raw_ok = row["last_ok_ms"]
    last_ok = int(raw_ok) if raw_ok is not None else 0
    if last_ok <= 0:
        return GuardHealth(False, None)
    delta = now_ms - last_ok
    age_s = 0 if delta < 0 else delta // _MS
    if mode == "off":
        return GuardHealth(False, age_s)
    if delta < 0:
        return GuardHealth(True, 0)
    return GuardHealth(delta < threshold, age_s)


def publish_guard_gauges(path: Path) -> None:
    """Token-gated metrics. Names only; the caller catches a read failure."""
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
        return
    quick_mode = str(row["quick_mode"] or "")
    guard_mode = str(row["guard_mode"] or "")
    if quick_mode:
        set_gauge("jarvise_quick_mode", 1.0, mode=quick_mode)
    if guard_mode:
        set_gauge("jarvise_quick_guard_mode", 1.0, mode=guard_mode)
    if row["last_ok_ms"] is not None:
        set_gauge("jarvise_quick_guard_last_ok_ms", float(row["last_ok_ms"]))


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

    def _loop(self) -> None:
        crashes = 0
        while not self._stop.is_set():
            try:
                if self._poll is not None:
                    self._poll()
                else:
                    poll_once(self.db_path, now_ms=self._clock(), send=self._send)
            except Exception as exc:
                crashes += 1
                logger.warning("quick watchdog crashed: %s", type(exc).__name__)
                if self._wait(self._backoff_s(crashes)):
                    return
                continue
            crashes = 0
            if self._wait(self._poll_s()):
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
    """Start the daemon. Under pytest this returns without starting a thread."""
    global _CURRENT
    if not force and "pytest" in sys.modules:
        return None
    if _CURRENT is not None and _CURRENT.thread is not None and _CURRENT.thread.is_alive():
        return _CURRENT
    dog = QuickWatchdog(
        default_db_path() if db_path is None else db_path,
        clock=_wall_ms if clock is None else clock,
        wait=wait,
        send=_default_send if send is None else send,
    )
    dog.start()
    _CURRENT = dog
    return dog
