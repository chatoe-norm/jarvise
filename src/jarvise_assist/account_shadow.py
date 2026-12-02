"""Shadow consumer for the account snapshot.

Reads the snapshot the writer already published, compares it with the watch
book from this run, and appends reason codes to a separate sqlite. It does
not place orders, write the main ledger, or change a watch decision.

Normalized guards keep ``close_position``, ``price``, and ``qty``. They do
not keep ``reduceOnly`` beside ``closePosition``, so this module does not
count ``close_all_reduce_only_rows``.

``READER_MODE=off`` returns before any snapshot, database, or alert work.
``advice`` is refused: one reason line, then the same return.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from jarvise_assist.futures import is_protective_stop, protective_stop_coverage
from jarvise_trader.account_snapshot import load_and_assess, open_directory
from jarvise_trader.read_settings import catalog_bool, catalog_float, catalog_int, catalog_str
from jarvise_trader.risk_guard import gated_coverage_inputs
from jarvise_trader.settings import TraderSettings, load_trader_settings

logger = logging.getLogger(__name__)

_CODE = re.compile(r"[a-z0-9_]{1,64}\Z")
_SYMBOL = re.compile(r"[A-Z0-9]{2,20}\Z")
_STATUS_FIELDS = (
    "consecutive_failures",
    "last_attempt_ms",
    "last_ok_ms",
    "last_reason",
    "used_weight_1m",
)
_STATUS_NAME = "writer_status.json"
_STATUS_BYTES = 4096
_DIR_SKIP = frozenset(
    {
        "bad_type",
        "not_a_directory",
        "bad_path",
        "refusing_database",
        "symlink",
        "bad_mode",
        "bad_owner",
    }
)
_UNKNOWN_STOP = frozenset(
    {
        "unknown_order_shape",
        "unknown_stop_trigger",
        "unknown_order_qty",
        "unknown_order_state",
        "unverified_stop_type",
    }
)
_PAUSE_OK = frozenset({"streak", "week_loss", "day_loss", "day_loss_deeper"})
_RUN = """
CREATE TABLE IF NOT EXISTS jarvise_account_snapshot_shadow (
    id INTEGER PRIMARY KEY,
    observed_at_ms INTEGER NOT NULL,
    reason TEXT NOT NULL,
    symbol TEXT NOT NULL DEFAULT '',
    open_count INTEGER NOT NULL DEFAULT 0,
    agree_count INTEGER NOT NULL DEFAULT 0,
    danger INTEGER NOT NULL DEFAULT 0,
    danger_covered INTEGER NOT NULL DEFAULT 0,
    danger_sizeable INTEGER NOT NULL DEFAULT 0,
    exchange_mismatch INTEGER NOT NULL DEFAULT 0,
    unknown_assist_stops INTEGER NOT NULL DEFAULT 0,
    pause_active INTEGER NOT NULL DEFAULT 0,
    pause_reason TEXT NOT NULL DEFAULT '',
    x4_mode TEXT NOT NULL DEFAULT 'unset'
);
"""
_ALERT = """
CREATE TABLE IF NOT EXISTS jarvise_account_snapshot_shadow_alert (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_key TEXT NOT NULL DEFAULT '',
    last_sent_ms INTEGER,
    last_ok_ms INTEGER,
    first_seen_ms INTEGER,
    alert_active INTEGER NOT NULL DEFAULT 0
);
"""


class _DuplicateKey(Exception):
    """The status object repeated a key."""


def settings_from_environ(environ: Mapping[str, str] | None = None) -> TraderSettings:
    """Catalog settings from ``HERMES_*`` names only. Other env is ignored."""
    source = os.environ if environ is None else environ
    picked = {
        key: value for key, value in source.items() if key.startswith("HERMES_") and isinstance(value, str)
    }
    return load_trader_settings(picked, quiet=True)


def observe_account_shadow(
    conn: Any,
    *,
    now_ms: int,
    positions: Sequence[Any] = (),
    orders: Sequence[Any] = (),
    coverage_by_symbol: Mapping[str, str] | None = None,
    watch_ready: bool = False,
    send: Callable[..., Any] | None = None,
    settings: TraderSettings | None = None,
    market: Any = None,
    views: Sequence[Any] = (),
    tick_size_by_symbol: Mapping[str, Decimal | float] | None = None,
    clock: Callable[[], float] | None = None,
) -> None:
    """One shadow pass. Exceptions stay here and do not change the caller."""
    try:
        _observe(
            conn,
            now_ms=now_ms,
            positions=positions,
            orders=orders,
            coverage_by_symbol={} if coverage_by_symbol is None else coverage_by_symbol,
            watch_ready=watch_ready,
            send=send,
            settings=settings if settings is not None else settings_from_environ(),
            market=market,
            views=views,
            tick_size_by_symbol=tick_size_by_symbol,
            clock=time.monotonic if clock is None else clock,
        )
    except Exception:
        logger.warning("account_shadow reason=shadow_failed")


def shadow_summary(conn: sqlite3.Connection, settings: TraderSettings) -> dict[str, object]:
    """R2 numbers from shadow rows. Flat samples add no position-minutes."""
    rows = _select_runs(conn)
    return _summarize(rows, settings)


def load_shadow_summary(settings: TraderSettings | None = None) -> dict[str, object]:
    """Open the shadow sqlite read-only and return :func:`shadow_summary`."""
    loaded = settings if settings is not None else settings_from_environ()
    path = _db_path(loaded)
    if path is None or not path.is_file():
        return _summarize((), loaded, reason="shadow_db_missing")
    uri = "file:" + path.as_posix() + "?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=0.05)
    except sqlite3.Error:
        return _summarize((), loaded, reason="shadow_db")
    try:
        return shadow_summary(db, loaded)
    except sqlite3.Error:
        return _summarize((), loaded, reason="shadow_db")
    finally:
        db.close()


def _observe(
    conn: Any,
    *,
    now_ms: int,
    positions: Sequence[Any],
    orders: Sequence[Any],
    coverage_by_symbol: Mapping[str, str],
    watch_ready: bool,
    send: Callable[..., Any] | None,
    settings: TraderSettings,
    market: Any,
    views: Sequence[Any],
    tick_size_by_symbol: Mapping[str, Decimal | float] | None,
    clock: Callable[[], float],
) -> None:
    mode = catalog_str(settings, "ACCOUNT_SNAPSHOT_READER_MODE")
    if mode == "off":
        return
    if mode == "advice":
        logger.warning("account_shadow reason=advice_not_enabled_in_s4")
        return
    if mode != "shadow":
        logger.warning("account_shadow reason=reader_mode")
        return
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        logger.warning("account_shadow reason=bad_time")
        return
    started = clock()
    budget = catalog_int(settings, "ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS")

    def over() -> bool:
        return (clock() - started) * 1000 > budget

    if over():
        logger.warning("account_shadow reason=shadow_budget")
        _store_budget(settings, now_ms)
        return
    folder = Path(catalog_str(settings, "ACCOUNT_SNAPSHOT_DIR"))
    atrs, ticks = gated_coverage_inputs(
        market,
        views,
        settings,
        now_ms,
        tick_size_by_symbol,
    )
    use = load_and_assess(folder, settings, now_ms, atrs, ticks)
    if over():
        logger.warning("account_shadow reason=shadow_budget")
        _store_budget(settings, now_ms)
        return
    pause_active, pause_reason = _pause(conn, now_ms)
    logger.warning(
        "account_shadow reason=pause pause_active=%s pause_reason=%s x4_mode=unset",
        pause_active,
        pause_reason,
    )
    compared = _empty_compare()
    if watch_ready and use.load.context is not None:
        compared = _compare(
            conn,
            context=use.load.context,
            labels=use.coverage,
            sizeable=use.assessment.sizeable,
            positions=positions,
            orders=orders,
            coverage_by_symbol=coverage_by_symbol,
            unknown_codes=set(use.load.codes),
        )
    elif not watch_ready:
        compared["reason"] = "watch_not_ready"
    else:
        compared["reason"] = use.load.reason if _CODE.fullmatch(use.load.reason) else "bad_document"
    if watch_ready and use.load.context is not None:
        load_reason = use.assessment.reason
        compared["reason"] = load_reason if _CODE.fullmatch(load_reason) else "bad_document"
    failures = None
    if use.load.reason not in _DIR_SKIP:
        failures = _failure_count(folder, catalog_int(settings, "ACCOUNT_SNAPSHOT_EXPECTED_UID"))
    alert_codes, alert_state = _alert_codes(
        settings,
        now_ms=now_ms,
        load_reason=use.load.reason,
        assessment_reason=use.assessment.reason,
        codes=use.load.codes,
        failures=failures,
    )
    if over():
        logger.warning("account_shadow reason=shadow_budget")
        compared["reason"] = "shadow_budget"
        alert_codes = ()
    _store(
        settings,
        now_ms=now_ms,
        compared=compared,
        pause_active=pause_active,
        pause_reason=pause_reason,
        alert_codes=alert_codes,
        alert_state=alert_state,
        send=send,
        ok_snapshot=use.assessment.reason == "ok",
    )


def _empty_compare() -> dict[str, Any]:
    return {
        "reason": "ok",
        "open_count": 0,
        "agree_count": 0,
        "danger": 0,
        "danger_covered": 0,
        "danger_sizeable": 0,
        "exchange_mismatch": 0,
        "unknown_assist_stops": 0,
        "rows": [],
    }


def _compare(
    conn: Any,
    *,
    context: Any,
    labels: Mapping[str, str],
    sizeable: bool,
    positions: Sequence[Any],
    orders: Sequence[Any],
    coverage_by_symbol: Mapping[str, str],
    unknown_codes: set[str],
) -> dict[str, Any]:
    result = _empty_compare()
    watch: dict[str, tuple[Any, str, float]] = {}
    hedged: set[str] = set()
    for pos in positions:
        symbol = _symbol(getattr(pos, "symbol", ""))
        side = str(getattr(pos, "side", ""))
        if symbol is None or side not in {"long", "short"}:
            result["rows"].append(("", "bad_symbol"))
            continue
        if symbol in watch:
            hedged.add(symbol)
            continue
        try:
            qty = float(pos.qty)
        except (TypeError, ValueError):
            result["rows"].append((symbol, "bad_qty"))
            continue
        if not math.isfinite(qty) or qty <= 0:
            result["rows"].append((symbol, "bad_qty"))
            continue
        watch[symbol] = (pos, side, qty)
    for symbol in hedged:
        watch.pop(symbol, None)
        result["rows"].append((symbol, "hedge_position"))
    snap = {}
    for position in context.positions:
        symbol = _symbol(position.symbol)
        if symbol is None:
            result["rows"].append(("", "bad_symbol"))
            continue
        snap[symbol] = position
    union = set(snap) | set(watch) | hedged
    result["open_count"] = len(union)
    agree = 0
    danger_covered = 0
    danger_sizeable = 0
    dangerous: set[str] = set()
    for symbol in sorted(union):
        if symbol in hedged:
            continue
        if symbol not in snap or symbol not in watch:
            result["rows"].append((symbol, "position_set"))
            if symbol in snap and labels.get(symbol) == "covered":
                danger_covered += 1
                dangerous.add(symbol)
                result["rows"].append((symbol, "danger_covered"))
            if sizeable and symbol in snap and symbol not in watch:
                danger_sizeable += 1
                dangerous.add(symbol)
                result["rows"].append((symbol, "danger_sizeable"))
            continue
        pos, side, qty = watch[symbol]
        label = labels.get(symbol, "uncovered")
        watch_label = _watch_label(pos, orders, coverage_by_symbol)
        side_ok = snap[symbol].side == side
        qty_ok = math.isclose(float(snap[symbol].qty), qty, rel_tol=1e-9, abs_tol=1e-8)
        cover_ok = _coverage_agrees(label, watch_label)
        if side_ok and qty_ok and cover_ok:
            agree += 1
        if not side_ok:
            result["rows"].append((symbol, "side"))
        if not qty_ok:
            result["rows"].append((symbol, "qty"))
        if not cover_ok:
            result["rows"].append((symbol, "coverage"))
        unprotected = watch_label in {"none", "partial"}
        if label == "covered" and unprotected:
            danger_covered += 1
            dangerous.add(symbol)
            result["rows"].append((symbol, "danger_covered"))
        if sizeable and unprotected:
            danger_sizeable += 1
            dangerous.add(symbol)
            result["rows"].append((symbol, "danger_sizeable"))
        if _exchange_mismatch(conn, symbol, pos, qty, label, result):
            result["exchange_mismatch"] += 1
    result["agree_count"] = agree
    result["danger"] = len(dangerous)
    result["danger_covered"] = danger_covered
    result["danger_sizeable"] = danger_sizeable
    if unknown_codes & _UNKNOWN_STOP:
        result["unknown_assist_stops"] = _unknown_assist_stops(positions, orders)
    return result


def _watch_label(pos: Any, orders: Sequence[Any], recorded: Mapping[str, str]) -> str:
    symbol = str(getattr(pos, "symbol", ""))
    known = recorded.get(symbol)
    if known in {"none", "partial", "full"}:
        return str(known)
    try:
        qty = Decimal(str(pos.qty))
        return protective_stop_coverage(
            [row for row in orders if isinstance(row, dict)],
            symbol=symbol,
            position_side=str(getattr(pos, "position_side", "BOTH")),
            trade_side=str(getattr(pos, "side", "")),
            position_qty=qty,
            step_size=Decimal("0"),
        )
    except Exception:
        logger.warning("account_shadow reason=watch_coverage_unknown")
        return "unknown"


def _coverage_agrees(label: str, watch_label: str) -> bool:
    if label == "covered":
        return watch_label == "full"
    if label == "uncovered":
        return watch_label in {"none", "partial"}
    return False


def _exchange_mismatch(
    conn: Any,
    symbol: str,
    pos: Any,
    qty: float,
    label: str,
    result: dict[str, Any],
) -> bool:
    if result.get("exchange_blocked"):
        return False
    side = str(getattr(pos, "position_side", "BOTH")).upper()
    if not _SYMBOL.fullmatch(side) and side not in {"BOTH", "LONG", "SHORT"}:
        side = "BOTH"
    try:
        row = _select_one(
            conn,
            """
            SELECT stop_price, position_qty FROM assist_exchange_stop
            WHERE symbol=? AND position_side=?
            ORDER BY observed_at_ms DESC, id DESC LIMIT 1
            """,
            (symbol, side),
        )
    except Exception:
        logger.warning("account_shadow reason=exchange_unreadable")
        result["exchange_blocked"] = True
        return False
    if row is None:
        result["rows"].append((symbol, "exchange_missing"))
        return True
    stop_price, position_qty = row
    mismatch = False
    if position_qty is not None and not _close_number(position_qty, qty):
        result["rows"].append((symbol, "exchange_qty"))
        mismatch = True
    has_stop = stop_price is not None
    if label == "covered" and not has_stop:
        result["rows"].append((symbol, "exchange_stop"))
        mismatch = True
    if label == "uncovered" and has_stop:
        result["rows"].append((symbol, "exchange_stop"))
        mismatch = True
    return mismatch


def _unknown_assist_stops(positions: Sequence[Any], orders: Sequence[Any]) -> int:
    count = 0
    for order in orders:
        if not isinstance(order, dict):
            continue
        client_id = str(order.get("clientAlgoId") or order.get("clientOrderId") or "")
        if not client_id.startswith("jv-"):
            continue
        for pos in positions:
            try:
                hit = is_protective_stop(
                    order,
                    position_side=str(getattr(pos, "position_side", "BOTH")),
                    trade_side=str(getattr(pos, "side", "")),
                )
            except Exception:
                hit = False
            if hit:
                count += 1
                break
    return count


def _pause(conn: Any, now_ms: int) -> tuple[int, str]:
    try:
        row = _select_one(
            conn,
            "SELECT paused_until_ms, pause_reason FROM assist_settings WHERE id=1",
            (),
        )
    except Exception:
        logger.warning("account_shadow reason=pause_unreadable")
        return 0, ""
    if row is None:
        return 0, ""
    until, reason = row
    if isinstance(until, bool) or not isinstance(until, int) or until <= now_ms:
        return 0, ""
    text = reason if isinstance(reason, str) else ""
    if text not in _PAUSE_OK:
        text = "unknown" if text else ""
    return 1, text or "unknown"


def _alert_codes(
    settings: TraderSettings,
    *,
    now_ms: int,
    load_reason: str,
    assessment_reason: str,
    codes: Sequence[str],
    failures: int | None,
) -> tuple[tuple[str, ...], dict[str, Any]]:
    found: set[str] = set()
    if load_reason in {"key_unsafe", "clock_skew"}:
        found.add(load_reason)
    if "multi_assets_mode" in codes:
        found.add("multi_assets_mode")
    limit = catalog_int(settings, "ACCOUNT_SNAPSHOT_FAIL_ALERT_COUNT")
    if failures is not None and failures >= limit:
        found.add("writer_failures")
    state = _alert_state(_db_path(settings))
    ok = assessment_reason == "ok"
    stale_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_STALE_ALERT_S") * 1000
    if ok:
        state["last_ok_ms"] = now_ms
    else:
        anchor = state.get("last_ok_ms")
        if not isinstance(anchor, int):
            seen = state.get("first_seen_ms")
            if not isinstance(seen, int):
                state["first_seen_ms"] = now_ms
            else:
                anchor = seen
        if isinstance(anchor, int) and now_ms - anchor >= stale_ms:
            found.add("stale")
    return tuple(sorted(found)), state


def _alert_state(path: Path | None) -> dict[str, Any]:
    state: dict[str, Any] = {
        "last_key": "",
        "last_sent_ms": None,
        "last_ok_ms": None,
        "first_seen_ms": None,
        "alert_active": 0,
    }
    if path is None or not path.is_file():
        return state
    try:
        db = sqlite3.connect(path, timeout=0.05)
    except sqlite3.Error:
        return state
    try:
        row = db.execute(
            """
            SELECT last_key, last_sent_ms, last_ok_ms, first_seen_ms, alert_active
            FROM jarvise_account_snapshot_shadow_alert WHERE id=1
            """
        ).fetchone()
    except sqlite3.Error:
        return state
    finally:
        db.close()
    if row is None:
        return state
    state["last_key"] = row[0] if isinstance(row[0], str) else ""
    state["last_sent_ms"] = row[1] if isinstance(row[1], int) else None
    state["last_ok_ms"] = row[2] if isinstance(row[2], int) else None
    state["first_seen_ms"] = row[3] if isinstance(row[3], int) else None
    state["alert_active"] = 1 if row[4] else 0
    return state


def _store(
    settings: TraderSettings,
    *,
    now_ms: int,
    compared: Mapping[str, Any],
    pause_active: int,
    pause_reason: str,
    alert_codes: Sequence[str],
    alert_state: Mapping[str, Any],
    send: Callable[..., Any] | None,
    ok_snapshot: bool,
) -> None:
    path = _db_path(settings)
    if path is None:
        logger.warning("account_shadow reason=bad_path")
        return
    try:
        path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=0.05)
    except (OSError, sqlite3.Error):
        logger.warning("account_shadow reason=shadow_db")
        return
    try:
        _chmod_new(path)
        db.executescript(_RUN + _ALERT)
        _write_rows(db, now_ms, compared, pause_active, pause_reason)
        keep = now_ms - catalog_int(settings, "ACCOUNT_SNAPSHOT_SHADOW_RETENTION_DAYS") * 86_400_000
        db.execute(
            "DELETE FROM jarvise_account_snapshot_shadow WHERE observed_at_ms < ?",
            (keep,),
        )
        _write_alert(
            db,
            settings,
            now_ms=now_ms,
            codes=alert_codes,
            alert_state=alert_state,
            send=send,
            ok_snapshot=ok_snapshot,
        )
        db.commit()
    except sqlite3.Error:
        logger.warning("account_shadow reason=shadow_db")
        db.rollback()
    finally:
        db.close()


def _store_budget(settings: TraderSettings, now_ms: int) -> None:
    _store(
        settings,
        now_ms=now_ms,
        compared=_empty_compare() | {"reason": "shadow_budget"},
        pause_active=0,
        pause_reason="",
        alert_codes=(),
        alert_state={},
        send=None,
        ok_snapshot=False,
    )


def _write_rows(
    db: sqlite3.Connection,
    now_ms: int,
    compared: Mapping[str, Any],
    pause_active: int,
    pause_reason: str,
) -> None:
    reason = compared.get("reason")
    if not isinstance(reason, str) or _CODE.fullmatch(reason) is None:
        reason = "bad_document"
    pause_text = pause_reason if pause_reason in _PAUSE_OK or pause_reason == "unknown" else ""
    db.execute(
        """
        INSERT INTO jarvise_account_snapshot_shadow (
            observed_at_ms, reason, symbol, open_count, agree_count, danger,
            danger_covered, danger_sizeable, exchange_mismatch, unknown_assist_stops,
            pause_active, pause_reason, x4_mode
        ) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unset')
        """,
        (
            now_ms,
            reason,
            int(compared.get("open_count") or 0),
            int(compared.get("agree_count") or 0),
            int(compared.get("danger") or 0),
            int(compared.get("danger_covered") or 0),
            int(compared.get("danger_sizeable") or 0),
            int(compared.get("exchange_mismatch") or 0),
            int(compared.get("unknown_assist_stops") or 0),
            1 if pause_active else 0,
            pause_text,
        ),
    )
    for item in compared.get("rows") or ():
        symbol, row_reason = item
        safe_symbol = symbol if isinstance(symbol, str) and _SYMBOL.fullmatch(symbol) else ""
        safe_reason = (
            row_reason if isinstance(row_reason, str) and _CODE.fullmatch(row_reason) else "bad_document"
        )
        db.execute(
            """
            INSERT INTO jarvise_account_snapshot_shadow (
                observed_at_ms, reason, symbol, x4_mode
            ) VALUES (?, ?, ?, 'unset')
            """,
            (now_ms, safe_reason, safe_symbol),
        )


def _write_alert(
    db: sqlite3.Connection,
    settings: TraderSettings,
    *,
    now_ms: int,
    codes: Sequence[str],
    alert_state: Mapping[str, Any],
    send: Callable[..., Any] | None,
    ok_snapshot: bool,
) -> None:
    state = alert_state
    last_ok = now_ms if ok_snapshot else state.get("last_ok_ms")
    first_seen = state.get("first_seen_ms")
    key = " ".join(code for code in codes if _CODE.fullmatch(code))
    last_key = state.get("last_key") if isinstance(state.get("last_key"), str) else ""
    last_sent = state.get("last_sent_ms") if isinstance(state.get("last_sent_ms"), int) else None
    active = 1 if state.get("alert_active") else 0
    alerts_on = catalog_bool(settings, "ACCOUNT_SNAPSHOT_ALERTS_ON")
    dedup_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_ALERT_DEDUP_MIN") * 60_000
    text = ""
    if alerts_on and key:
        fresh = last_key != key or last_sent is None or now_ms - last_sent >= dedup_ms
        if fresh:
            text = "account_snapshot " + key
    elif alerts_on and active and not key:
        text = "account_snapshot recovered"
    if text and send is not None:
        try:
            send(text)
        except Exception:
            logger.warning("account_shadow reason=alert_failed")
        else:
            last_key = key
            last_sent = now_ms
            active = 1 if key else 0
    db.execute(
        """
        INSERT INTO jarvise_account_snapshot_shadow_alert (
            id, last_key, last_sent_ms, last_ok_ms, first_seen_ms, alert_active
        ) VALUES (1, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            last_key=excluded.last_key,
            last_sent_ms=excluded.last_sent_ms,
            last_ok_ms=excluded.last_ok_ms,
            first_seen_ms=excluded.first_seen_ms,
            alert_active=excluded.alert_active
        """,
        (last_key, last_sent, last_ok, first_seen, active),
    )


def _failure_count(directory: Path, expected_uid: int) -> int | None:
    try:
        dirfd = open_directory(directory)
    except Exception:
        logger.warning("account_shadow reason=status_unreadable")
        return None
    try:
        blob = _read_status(dirfd, expected_uid)
    finally:
        os.close(dirfd)
    if blob is None:
        return None
    try:
        payload = json.loads(
            blob.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=_reject_constant,
        )
    except (_DuplicateKey, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        logger.warning("account_shadow reason=status_bad")
        return None
    if not isinstance(payload, dict) or tuple(sorted(payload)) != _STATUS_FIELDS:
        logger.warning("account_shadow reason=status_bad")
        return None
    count = payload.get("consecutive_failures")
    reason = payload.get("last_reason")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        logger.warning("account_shadow reason=status_bad")
        return None
    if reason is not None and (not isinstance(reason, str) or _CODE.fullmatch(reason) is None):
        logger.warning("account_shadow reason=status_bad")
        return None
    return count


def _read_status(dirfd: int, expected_uid: int) -> bytes | None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        info = os.lstat(_STATUS_NAME, dir_fd=dirfd)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        logger.warning("account_shadow reason=status_bad")
        return None
    if info.st_uid != expected_uid or stat.S_IMODE(info.st_mode) & 0o022:
        logger.warning("account_shadow reason=status_bad")
        return None
    if info.st_size > _STATUS_BYTES:
        logger.warning("account_shadow reason=status_bad")
        return None
    try:
        opened = os.open(_STATUS_NAME, flags, dir_fd=dirfd)
    except OSError:
        logger.warning("account_shadow reason=status_unreadable")
        return None
    try:
        blob = os.read(opened, _STATUS_BYTES + 1)
    except OSError:
        logger.warning("account_shadow reason=status_unreadable")
        return None
    finally:
        os.close(opened)
    if len(blob) > _STATUS_BYTES:
        logger.warning("account_shadow reason=status_bad")
        return None
    return blob


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found: dict[str, object] = {}
    for key, value in pairs:
        if key in found:
            raise _DuplicateKey
        found[key] = value
    return found


def _reject_constant(value: str) -> None:
    raise ValueError(value)


def _select_runs(conn: sqlite3.Connection) -> list[tuple[int, int, int, int, int]]:
    try:
        rows = conn.execute(
            """
            SELECT observed_at_ms, open_count, agree_count, danger, unknown_assist_stops
            FROM jarvise_account_snapshot_shadow
            WHERE symbol=''
            ORDER BY observed_at_ms, id
            """
        ).fetchall()
    except sqlite3.Error:
        return []
    clean: list[tuple[int, int, int, int, int]] = []
    for observed, open_count, agree_count, danger, unknown in rows:
        if isinstance(observed, bool) or not isinstance(observed, int):
            continue
        clean.append(
            (
                observed,
                int(open_count or 0),
                int(agree_count or 0),
                int(danger or 0),
                int(unknown or 0),
            )
        )
    return clean


def _summarize(
    rows: Sequence[tuple[int, int, int, int, int]],
    settings: TraderSettings,
    *,
    reason: str = "ok",
) -> dict[str, object]:
    gap_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S") * 1000
    position_minutes = 0.0
    agree_minutes = 0.0
    danger = 0
    unknown = 0
    for index, row in enumerate(rows):
        observed, open_count, agree_count, row_danger, row_unknown = row
        danger += row_danger
        unknown += row_unknown
        if index + 1 >= len(rows):
            continue
        nxt = rows[index + 1][0]
        gap = nxt - observed
        if gap <= 0 or open_count <= 0:
            continue
        capped = min(gap, gap_ms)
        position_minutes += open_count * capped / 60_000
        agree_minutes += min(agree_count, open_count) * capped / 60_000
    if len(rows) >= 2:
        days = (rows[-1][0] - rows[0][0]) / 86_400_000
    else:
        days = 0.0
    agreement = None if position_minutes <= 0 else agree_minutes / position_minutes
    minimum_minutes = catalog_int(settings, "ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN")
    minimum_days = catalog_int(settings, "ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS")
    agree_min = catalog_float(settings, "ACCOUNT_SNAPSHOT_AGREE_MIN")
    tolerance = catalog_int(settings, "ACCOUNT_SNAPSHOT_DANGER_TOLERANCE")
    position_ok = position_minutes >= minimum_minutes
    days_ok = days >= minimum_days
    agreement_ok = agreement is not None and agreement >= agree_min
    danger_ok = danger <= tolerance
    unknown_ok = unknown == 0
    return {
        "reason": reason,
        "position_minutes": position_minutes,
        "agree_minutes": agree_minutes,
        "agreement": agreement,
        "days": days,
        "dangerous": danger,
        "unknown_assist_stops": unknown,
        "min_position_min": minimum_minutes,
        "min_days": minimum_days,
        "agree_min": agree_min,
        "danger_tolerance": tolerance,
        "position_minutes_ok": position_ok,
        "days_ok": days_ok,
        "agreement_ok": agreement_ok,
        "danger_ok": danger_ok,
        "unknown_ok": unknown_ok,
        "ready": bool(position_ok and days_ok and agreement_ok and danger_ok and unknown_ok),
    }


def _select_one(conn: Any, sql: str, params: tuple[object, ...]) -> tuple[Any, ...] | None:
    lead = sql.lstrip().split(None, 1)[0].upper()
    if lead != "SELECT":
        raise RuntimeError("shadow_write")
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return tuple(row)


def _db_path(settings: TraderSettings) -> Path | None:
    raw = catalog_str(settings, "ACCOUNT_SNAPSHOT_SHADOW_DB_PATH")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path.name == "jarvise.db":
        return None
    return path


def _symbol(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    if _SYMBOL.fullmatch(text) is None:
        return None
    return text


def _close_number(left: object, right: float) -> bool:
    try:
        number = float(left)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if isinstance(left, bool) or not math.isfinite(number):
        return False
    return math.isclose(number, right, rel_tol=1e-9, abs_tol=1e-8)


def _chmod_new(path: Path) -> None:
    try:
        os.chmod(path, 0o640)
    except OSError:
        logger.warning("account_shadow reason=shadow_db")
