"""Shadow consumer for the account snapshot.

Reads the snapshot the writer already published, compares it with the watch
book from this run, and appends reason codes to a separate sqlite. It does
not place orders, write the main ledger, or change a watch decision.

The shadow file must live in a directory named ``hermes-shadow``. A symlink
at that file or its parent is refused, as is any path whose real inode is
the main connection's database. Refusal logs a reason code and writes nothing.

The pass clock is sampled after the local market read and immediately before
``load_and_assess``. That sample is the snapshot freshness clock. The
``now_ms`` argument stays the watch observation time and is the row timestamp.
ATR comes from ``gated_coverage_inputs``. When the caller has no market, this
module reads ``market_technicals`` (the same table ``load_candles_in_range``
uses) for the newest ``bars_required`` closed 1d, 4h, and 1h bars. The window
is complete only when those opens are exactly one interval apart and the
newest bar is fresh. A gap leaves the frame incomplete and withholds ATR. It
does not call Binance and it does not write that table. Tick sizes are only
the ones the watch already fetched in this run.

The pass budget decides whether a Telegram send starts. The send itself is
bounded by the Telegram client's own timeout. A truthy return updates dedup
state even when the send was slow.

``close_all_reduce_only_rows`` counts raw watch orders that have both
``reduceOnly`` and ``closePosition`` strictly true (bool or the string
``true``). It does not reject a book.

A missing or unreadable snapshot keeps the watch open-position count, records
agreement as zero, and does not extend the day gate. Day credit is the sum of
capped gaps whose earlier row is an assessed snapshot that loaded and was
fresh (``snapshot_fresh``). An older shadow file without that column counts
as not fresh. ``watch_not_ready`` does not count. A watch-only symbol on a
sizeable book is dangerous unless the snapshot time lags the position update
or the watch fetch, which is ``position_set_lag``. The fetch clock is
``fetched_ms`` (after the open-orders read) when the watch recorded it,
otherwise the row time. A watch-only symbol is judged against
``positions_fetched_ms`` (right after the position read) instead, so a
position that closes between the two reads is lag, not danger. That lag
count is summed on the report and does not change ``ready``. A snapshot-only
symbol is a position-set mismatch only.

A failed read of the alert row (``alert_state_unreadable``) skips the alert
write and the send for that pass. Stored dedup stays as it was. The run row
is still stored when the shadow connection itself works.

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
from typing import Any, NamedTuple

from jarvise_assist.futures import is_protective_stop, protective_stop_coverage
from jarvise_trader.account_snapshot import load_and_assess, open_directory
from jarvise_trader.filter import FilteredBar
from jarvise_trader.read_settings import catalog_bool, catalog_float, catalog_int, catalog_str
from jarvise_trader.regime import TimeframeRegime
from jarvise_trader.risk_guard import SymbolView, gated_coverage_inputs
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.setup import SetupView
from jarvise_trader.size import no_size
from jarvise_trader.snapshot import MarketSnapshot, SeriesSnapshot
from jarvise_trader.sources import INTERVAL_MS, bars_required
from jarvise_trader.structure import MarketStructure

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
_ASSESSED = frozenset(
    {
        "ok",
        "incomplete",
        "snapshot_stale",
        "equity_stale",
        "position_stale",
        "unknown_risk",
    }
)
_EMPTY_STRUCTURE = MarketStructure(None, None, None, None, None, None)
_COVERAGE_INTERVALS = ("1d", "4h", "1h")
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
    x4_mode TEXT NOT NULL DEFAULT 'unset',
    close_all_reduce_only_rows INTEGER NOT NULL DEFAULT 0,
    snapshot_loaded INTEGER NOT NULL DEFAULT 0,
    snapshot_fresh INTEGER NOT NULL DEFAULT 0,
    position_set_lag INTEGER NOT NULL DEFAULT 0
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


class _Deadline:
    """Monotonic budget for one shadow pass."""

    def __init__(self, clock: Callable[[], float], budget_ms: int) -> None:
        self._clock = clock
        self._budget_ms = budget_ms
        self._started = clock()

    def over(self) -> bool:
        return (self._clock() - self._started) * 1000 > self._budget_ms

    def remaining_s(self) -> float:
        """Seconds left in the pass. Zero means do not start a sqlite wait."""
        left = self._budget_ms / 1000 - (self._clock() - self._started)
        if left <= 0:
            return 0.0
        return left


class _Run(NamedTuple):
    observed_at_ms: int
    open_count: int
    agree_count: int
    danger: int
    unknown_assist_stops: int
    reason: str
    close_all_reduce_only_rows: int
    snapshot_loaded: int
    snapshot_fresh: int
    position_set_lag: int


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
    fetched_ms: int | None = None,
    positions_fetched_ms: int | None = None,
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
    snapshot_now_ms: Callable[[], int] | None = None,
) -> None:
    """One shadow pass. Exceptions stay here and do not change the caller."""
    try:
        _observe(
            conn,
            now_ms=now_ms,
            fetched_ms=fetched_ms,
            positions_fetched_ms=positions_fetched_ms,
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
            snapshot_now_ms=snapshot_now_ms,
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
    path, path_reason = _db_path(loaded)
    if path is None:
        return _summarize((), loaded, reason=path_reason)
    if not path.is_file():
        return _summarize((), loaded, reason="shadow_db_missing")
    uri = "file:" + path.as_posix() + "?mode=ro"
    timeout = catalog_float(loaded, "ACCOUNT_SNAPSHOT_SHADOW_SQLITE_TIMEOUT_S")
    try:
        db = sqlite3.connect(uri, uri=True, timeout=timeout)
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
    fetched_ms: int | None,
    positions_fetched_ms: int | None,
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
    snapshot_now_ms: Callable[[], int] | None,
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
    deadline = _Deadline(clock, catalog_int(settings, "ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS"))
    if _budget_stop(deadline):
        return
    shadow_path, path_reason = _db_path(settings, conn)
    if shadow_path is None:
        logger.warning("account_shadow reason=%s", path_reason)
        return
    if market is None:
        market, views = _local_coverage_market(
            conn,
            positions,
            settings,
            now_ms,
            tick_size_by_symbol,
        )
    if _budget_stop(deadline):
        return
    snapshot_ms = _sample_snapshot_ms(now_ms, snapshot_now_ms)
    if snapshot_ms is None:
        logger.warning("account_shadow reason=bad_time")
        return
    folder = Path(catalog_str(settings, "ACCOUNT_SNAPSHOT_DIR"))
    atrs, ticks = gated_coverage_inputs(
        market,
        views,
        settings,
        snapshot_ms,
        tick_size_by_symbol,
    )
    use = load_and_assess(folder, settings, snapshot_ms, atrs, ticks)
    if _budget_stop(deadline):
        return
    pause_active, pause_reason = _pause(conn, snapshot_ms)
    logger.warning(
        "account_shadow reason=pause pause_active=%s pause_reason=%s x4_mode=unset",
        pause_active,
        pause_reason,
    )
    rel = catalog_float(settings, "ACCOUNT_SNAPSHOT_QTY_REL_TOL")
    abs_tol = catalog_float(settings, "ACCOUNT_SNAPSHOT_QTY_ABS_TOL")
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
            rel_tol=rel,
            abs_tol=abs_tol,
            deadline=deadline,
            generated_at_ms=use.load.generated_at_ms,
            fetch_ms=_fetch_clock(fetched_ms, now_ms),
            positions_fetch_ms=_fetch_clock(positions_fetched_ms, _fetch_clock(fetched_ms, now_ms)),
        )
    elif not watch_ready:
        compared["reason"] = "watch_not_ready"
    else:
        compared["reason"] = use.load.reason if _CODE.fullmatch(use.load.reason) else "bad_document"
        compared["open_count"] = _watch_open_count(positions)
        compared["agree_count"] = 0
    if watch_ready and use.load.context is not None and compared.get("reason") != "shadow_budget":
        load_reason = use.assessment.reason
        compared["reason"] = load_reason if _CODE.fullmatch(load_reason) else "bad_document"
    compared["snapshot_loaded"] = 1 if use.load.context is not None else 0
    compared["close_all_reduce_only_rows"] = _close_all_reduce_only_rows(orders)
    if _budget_stop(deadline):
        return
    fresh = _snapshot_fresh(use, settings, snapshot_ms)
    compared["snapshot_fresh"] = 1 if fresh else 0
    failures = None
    if use.load.reason not in _DIR_SKIP:
        failures = _failure_count(
            folder,
            catalog_int(settings, "ACCOUNT_SNAPSHOT_EXPECTED_UID"),
            catalog_int(settings, "ACCOUNT_SNAPSHOT_STATUS_MAX_BYTES"),
        )
    if _budget_stop(deadline):
        return
    alert_codes, alert_state = _alert_codes(
        settings,
        now_ms=snapshot_ms,
        load_reason=use.load.reason,
        snapshot_fresh=fresh,
        codes=use.load.codes,
        failures=failures,
        deadline=deadline,
    )
    if _budget_stop(deadline):
        return
    _store(
        settings,
        conn,
        now_ms=now_ms,
        compared=compared,
        pause_active=pause_active,
        pause_reason=pause_reason,
        alert_codes=alert_codes,
        alert_state=alert_state,
        send=send,
        snapshot_fresh=fresh,
        deadline=deadline,
        alert_now_ms=snapshot_ms,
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
        "close_all_reduce_only_rows": 0,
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
    rel_tol: float,
    abs_tol: float,
    deadline: _Deadline,
    generated_at_ms: int | None,
    fetch_ms: int,
    positions_fetch_ms: int,
) -> dict[str, Any]:
    result = _empty_compare()
    watch: dict[str, tuple[Any, str, float]] = {}
    hedged: set[str] = set()
    for pos in positions:
        if deadline.over():
            result["reason"] = "shadow_budget"
            return result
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
        if deadline.over():
            result["reason"] = "shadow_budget"
            return result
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
        if deadline.over():
            result["reason"] = "shadow_budget"
            return result
        if symbol in hedged:
            continue
        if symbol not in snap or symbol not in watch:
            result["rows"].append((symbol, "position_set"))
            if sizeable and symbol in watch and symbol not in snap:
                if _position_set_lag(generated_at_ms, watch[symbol][0], positions_fetch_ms):
                    result["rows"].append((symbol, "position_set_lag"))
                else:
                    danger_sizeable += 1
                    dangerous.add(symbol)
                    result["rows"].append((symbol, "danger_sizeable"))
            continue
        pos, side, qty = watch[symbol]
        label = labels.get(symbol, "uncovered")
        watch_label = _watch_label(pos, orders, coverage_by_symbol)
        side_ok = snap[symbol].side == side
        qty_ok = math.isclose(float(snap[symbol].qty), qty, rel_tol=rel_tol, abs_tol=abs_tol)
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
        covered_mismatch = label == "covered" and unprotected
        sizeable_open = sizeable and unprotected
        if (covered_mismatch or sizeable_open) and _position_set_lag(generated_at_ms, pos, fetch_ms):
            result["rows"].append((symbol, "position_set_lag"))
        else:
            if covered_mismatch:
                danger_covered += 1
                dangerous.add(symbol)
                result["rows"].append((symbol, "danger_covered"))
            if sizeable_open:
                danger_sizeable += 1
                dangerous.add(symbol)
                result["rows"].append((symbol, "danger_sizeable"))
        if _exchange_mismatch(conn, symbol, pos, qty, label, result, rel_tol, abs_tol):
            result["exchange_mismatch"] += 1
    result["agree_count"] = agree
    result["danger"] = len(dangerous)
    result["danger_covered"] = danger_covered
    result["danger_sizeable"] = danger_sizeable
    if unknown_codes & _UNKNOWN_STOP:
        if deadline.over():
            result["reason"] = "shadow_budget"
            return result
        result["unknown_assist_stops"] = _unknown_assist_stops(positions, orders, deadline)
        if deadline.over():
            result["reason"] = "shadow_budget"
            return result
    return result


def _position_update_ms(pos: Any) -> int | None:
    value = getattr(pos, "update_time_ms", None)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _fetch_clock(fetched_ms: int | None, now_ms: int) -> int:
    """Watch fetch time for the lag rule. Missing values use the row clock."""
    if isinstance(fetched_ms, bool) or not isinstance(fetched_ms, int) or fetched_ms < 0:
        return now_ms
    return fetched_ms


def _position_set_lag(generated_at_ms: int | None, pos: Any, fetch_ms: int) -> bool:
    """Snapshot older than the position update, or newer than the watch fetch.

    Equal bounds stay a real mismatch. ``ACCOUNT_SNAPSHOT_DANGER_TOLERANCE``
    stays zero.
    """
    if isinstance(generated_at_ms, bool) or not isinstance(generated_at_ms, int):
        return False
    if generated_at_ms > fetch_ms:
        return True
    updated = _position_update_ms(pos)
    return updated is not None and generated_at_ms < updated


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
    rel_tol: float,
    abs_tol: float,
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
    if position_qty is not None and not _close_number(position_qty, qty, rel_tol, abs_tol):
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


def _unknown_assist_stops(
    positions: Sequence[Any],
    orders: Sequence[Any],
    deadline: _Deadline | None = None,
) -> int:
    count = 0
    for order in orders:
        if deadline is not None and deadline.over():
            return count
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
    snapshot_fresh: bool,
    codes: Sequence[str],
    failures: int | None,
    deadline: _Deadline,
) -> tuple[tuple[str, ...], dict[str, Any]]:
    found: set[str] = set()
    if load_reason in {"key_unsafe", "clock_skew"}:
        found.add(load_reason)
    if "multi_assets_mode" in codes:
        found.add("multi_assets_mode")
    limit = catalog_int(settings, "ACCOUNT_SNAPSHOT_FAIL_ALERT_COUNT")
    if failures is not None and failures >= limit:
        found.add("writer_failures")
    path, _reason = _db_path(settings)
    state = _alert_state(path, settings, deadline)
    stale_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_STALE_ALERT_S") * 1000
    if snapshot_fresh:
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


def _alert_state(path: Path | None, settings: TraderSettings, deadline: _Deadline) -> dict[str, Any]:
    state: dict[str, Any] = {
        "last_key": "",
        "last_sent_ms": None,
        "last_ok_ms": None,
        "first_seen_ms": None,
        "alert_active": 0,
    }
    if path is None or not path.is_file():
        return state
    timeout = _sqlite_timeout(settings, deadline)
    if timeout is None:
        return state
    try:
        db = sqlite3.connect(path, timeout=timeout)
    except sqlite3.Error:
        logger.warning("account_shadow reason=alert_state_unreadable")
        return _unreadable_alert_state()
    try:
        row = db.execute(
            """
            SELECT last_key, last_sent_ms, last_ok_ms, first_seen_ms, alert_active
            FROM jarvise_account_snapshot_shadow_alert WHERE id=1
            """
        ).fetchone()
    except sqlite3.Error:
        logger.warning("account_shadow reason=alert_state_unreadable")
        return _unreadable_alert_state()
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


def _unreadable_alert_state() -> dict[str, Any]:
    """Dedup is unknown. The caller must not send or overwrite the stored row."""
    return {
        "last_key": "",
        "last_sent_ms": None,
        "last_ok_ms": None,
        "first_seen_ms": None,
        "alert_active": 0,
        "unreadable": True,
    }


def _store(
    settings: TraderSettings,
    conn: Any,
    *,
    now_ms: int,
    compared: Mapping[str, Any],
    pause_active: int,
    pause_reason: str,
    alert_codes: Sequence[str],
    alert_state: Mapping[str, Any],
    send: Callable[..., Any] | None,
    snapshot_fresh: bool,
    deadline: _Deadline,
    alert_now_ms: int,
) -> None:
    if _budget_stop(deadline):
        return
    path, path_reason = _db_path(settings, conn)
    if path is None:
        logger.warning("account_shadow reason=%s", path_reason)
        return
    timeout = _sqlite_timeout(settings, deadline)
    if timeout is None:
        logger.warning("account_shadow reason=shadow_budget")
        return
    try:
        path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        if path.is_symlink() or path.parent.is_symlink():
            logger.warning("account_shadow reason=shadow_symlink")
            return
        db = sqlite3.connect(path, timeout=timeout)
    except (OSError, sqlite3.Error):
        logger.warning("account_shadow reason=shadow_db")
        return
    try:
        _chmod_new(path)
        db.executescript(_RUN + _ALERT)
        _ensure_snapshot_loaded(db)
        if _budget_stop(deadline):
            db.rollback()
            return
        _write_rows(db, now_ms, compared, pause_active, pause_reason)
        keep = now_ms - catalog_int(settings, "ACCOUNT_SNAPSHOT_SHADOW_RETENTION_DAYS") * 86_400_000
        db.execute(
            "DELETE FROM jarvise_account_snapshot_shadow WHERE observed_at_ms < ?",
            (keep,),
        )
        if not _write_alert(
            db,
            settings,
            now_ms=alert_now_ms,
            codes=alert_codes,
            alert_state=alert_state,
            send=send,
            snapshot_fresh=snapshot_fresh,
            deadline=deadline,
        ):
            db.rollback()
            return
        db.commit()
    except sqlite3.Error:
        logger.warning("account_shadow reason=shadow_db")
        db.rollback()
    finally:
        db.close()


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
            pause_active, pause_reason, x4_mode, close_all_reduce_only_rows, snapshot_loaded,
            snapshot_fresh, position_set_lag
        ) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unset', ?, ?, ?, ?)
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
            int(compared.get("close_all_reduce_only_rows") or 0),
            1 if compared.get("snapshot_loaded") else 0,
            1 if compared.get("snapshot_fresh") else 0,
            _position_set_lag_count(compared),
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
    snapshot_fresh: bool,
    deadline: _Deadline,
) -> bool:
    """Write alert state. False means the budget expired before delivery started.

    The pass budget only decides whether a Telegram send starts. The send
    itself is bounded by the Telegram client's own timeout, not by this
    budget. A truthy return updates dedup, sent, and active state even when
    the send was slow. False, an exception, or ``send is None`` is not
    delivery: that state stays unchanged so a later pass can retry.

    An unreadable alert row skips both the send and this upsert. The stored
    dedup row stays untouched, and the caller still commits the run rows.
    """
    if alert_state.get("unreadable") is True:
        return True
    if _budget_stop(deadline):
        return False
    state = alert_state
    last_ok = now_ms if snapshot_fresh else state.get("last_ok_ms")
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
    elif alerts_on and active and not key and snapshot_fresh:
        text = "account_snapshot recovered"
    delivered = False
    if text and send is not None:
        if _budget_stop(deadline):
            return False
        try:
            delivered = bool(send(text))
        except Exception:
            logger.warning("account_shadow reason=alert_failed")
            delivered = False
        else:
            if not delivered:
                logger.warning("account_shadow reason=alert_failed")
        if delivered:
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
    return True


def _failure_count(directory: Path, expected_uid: int, max_bytes: int) -> int | None:
    try:
        dirfd = open_directory(directory)
    except Exception:
        logger.warning("account_shadow reason=status_unreadable")
        return None
    try:
        blob = _read_status(dirfd, expected_uid, max_bytes)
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


def _read_status(dirfd: int, expected_uid: int, max_bytes: int) -> bytes | None:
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
    if info.st_size > max_bytes:
        logger.warning("account_shadow reason=status_bad")
        return None
    try:
        opened = os.open(_STATUS_NAME, flags, dir_fd=dirfd)
    except OSError:
        logger.warning("account_shadow reason=status_unreadable")
        return None
    try:
        blob = os.read(opened, max_bytes + 1)
    except OSError:
        logger.warning("account_shadow reason=status_unreadable")
        return None
    finally:
        os.close(opened)
    if len(blob) > max_bytes:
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


def _select_runs(conn: sqlite3.Connection) -> list[_Run]:
    full_sql = """
        SELECT observed_at_ms, open_count, agree_count, danger,
               unknown_assist_stops, reason, close_all_reduce_only_rows,
               snapshot_loaded, snapshot_fresh, position_set_lag
        FROM jarvise_account_snapshot_shadow
        WHERE symbol=''
        ORDER BY observed_at_ms, id
    """
    loaded_sql = """
        SELECT observed_at_ms, open_count, agree_count, danger,
               unknown_assist_stops, reason, close_all_reduce_only_rows, snapshot_loaded
        FROM jarvise_account_snapshot_shadow
        WHERE symbol=''
        ORDER BY observed_at_ms, id
    """
    plain_sql = """
        SELECT observed_at_ms, open_count, agree_count, danger,
               unknown_assist_stops, reason, close_all_reduce_only_rows
        FROM jarvise_account_snapshot_shadow
        WHERE symbol=''
        ORDER BY observed_at_ms, id
    """
    width = "full"
    try:
        rows = conn.execute(full_sql).fetchall()
    except sqlite3.OperationalError:
        try:
            rows = conn.execute(loaded_sql).fetchall()
            width = "loaded"
        except sqlite3.OperationalError:
            width = "plain"
            try:
                rows = conn.execute(plain_sql).fetchall()
            except sqlite3.Error:
                return []
        except sqlite3.Error:
            return []
    except sqlite3.Error:
        return []
    clean: list[_Run] = []
    for row in rows:
        observed = row[0]
        if isinstance(observed, bool) or not isinstance(observed, int):
            continue
        if width == "full":
            loaded = row[7]
            fresh = row[8]
            lag = row[9]
        elif width == "loaded":
            loaded = row[7]
            fresh = 0
            lag = 0
        else:
            loaded = 0
            fresh = 0
            lag = 0
        clean.append(
            _Run(
                observed,
                int(row[1] or 0),
                int(row[2] or 0),
                int(row[3] or 0),
                int(row[4] or 0),
                row[5] if isinstance(row[5], str) else "",
                int(row[6] or 0),
                1 if loaded else 0,
                1 if fresh else 0,
                int(lag or 0),
            )
        )
    return clean


def _summarize(
    rows: Sequence[_Run],
    settings: TraderSettings,
    *,
    reason: str = "ok",
) -> dict[str, object]:
    gap_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S") * 1000
    position_minutes = 0.0
    agree_minutes = 0.0
    danger = 0
    unknown = 0
    close_all = 0
    position_set_lag = 0
    for index, row in enumerate(rows):
        danger += row.danger
        unknown += row.unknown_assist_stops
        close_all += row.close_all_reduce_only_rows
        position_set_lag += row.position_set_lag
        if index + 1 >= len(rows):
            continue
        gap = rows[index + 1].observed_at_ms - row.observed_at_ms
        if gap <= 0 or row.open_count <= 0:
            continue
        capped = min(gap, gap_ms)
        position_minutes += row.open_count * capped / 60_000
        agree_minutes += min(row.agree_count, row.open_count) * capped / 60_000
    counted_ms = 0
    for index, row in enumerate(rows):
        if index + 1 >= len(rows) or not _counts_for_days(row):
            continue
        gap = rows[index + 1].observed_at_ms - row.observed_at_ms
        if gap <= 0:
            continue
        counted_ms += min(gap, gap_ms)
    days = counted_ms / 86_400_000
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
        "position_set_lag": position_set_lag,
        "unknown_assist_stops": unknown,
        "close_all_reduce_only_rows": close_all,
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
    rows = _select_rows(conn, sql, params)
    if not rows:
        return None
    return rows[0]


def _select_rows(conn: Any, sql: str, params: tuple[object, ...]) -> list[tuple[Any, ...]]:
    lead = sql.lstrip().split(None, 1)[0].upper()
    if lead != "SELECT":
        raise RuntimeError("shadow_write")
    return [tuple(row) for row in conn.execute(sql, params).fetchall()]


def _db_path(
    settings: TraderSettings,
    conn: Any | None = None,
) -> tuple[Path | None, str]:
    raw = catalog_str(settings, "ACCOUNT_SNAPSHOT_SHADOW_DB_PATH")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path.name == "jarvise.db":
        return None, "bad_path"
    if path.parent.name != "hermes-shadow":
        return None, "bad_path"
    try:
        if path.is_symlink() or path.parent.is_symlink():
            return None, "shadow_symlink"
    except OSError:
        return None, "bad_path"
    if path.exists():
        try:
            info = os.stat(path.resolve())
        except OSError:
            return None, "bad_path"
        if conn is not None:
            identity = _identity_conflict(conn, info)
            if identity is not None:
                return None, identity
    return path, "ok"


def _symbol(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    if _SYMBOL.fullmatch(text) is None:
        return None
    return text


def _close_number(left: object, right: float, rel_tol: float, abs_tol: float) -> bool:
    try:
        number = float(left)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if isinstance(left, bool) or not math.isfinite(number):
        return False
    return math.isclose(number, right, rel_tol=rel_tol, abs_tol=abs_tol)


def _chmod_new(path: Path) -> None:
    try:
        os.chmod(path, 0o640)
    except OSError:
        logger.warning("account_shadow reason=shadow_db")


def _budget_stop(deadline: _Deadline) -> bool:
    if not deadline.over():
        return False
    logger.warning("account_shadow reason=shadow_budget")
    return True


def _sqlite_timeout(settings: TraderSettings, deadline: _Deadline) -> float | None:
    """Busy wait capped by the time still left. None means skip the sqlite call."""
    remaining = deadline.remaining_s()
    if remaining <= 0:
        return None
    configured = catalog_float(settings, "ACCOUNT_SNAPSHOT_SHADOW_SQLITE_TIMEOUT_S")
    return min(configured, remaining)


def _ensure_snapshot_loaded(db: sqlite3.Connection) -> None:
    rows = db.execute("PRAGMA table_info(jarvise_account_snapshot_shadow)").fetchall()
    names = {str(row[1]) for row in rows}
    if "snapshot_loaded" not in names:
        db.execute(
            "ALTER TABLE jarvise_account_snapshot_shadow ADD COLUMN snapshot_loaded "
            "INTEGER NOT NULL DEFAULT 0"
        )
    if "snapshot_fresh" not in names:
        db.execute(
            "ALTER TABLE jarvise_account_snapshot_shadow ADD COLUMN snapshot_fresh INTEGER NOT NULL DEFAULT 0"
        )
    if "position_set_lag" not in names:
        db.execute(
            "ALTER TABLE jarvise_account_snapshot_shadow ADD COLUMN position_set_lag "
            "INTEGER NOT NULL DEFAULT 0"
        )


def _sample_snapshot_ms(now_ms: int, sampler: Callable[[], int] | None) -> int | None:
    """Consumer clock sampled immediately before ``load_and_assess``.

    Direct callers that omit the sampler keep the passed ``now_ms``.
    """
    if sampler is None:
        return now_ms
    try:
        sampled = sampler()
    except Exception:
        return None
    if isinstance(sampled, bool) or not isinstance(sampled, int) or sampled < 0:
        return None
    return sampled


def _snapshot_fresh(use: Any, settings: TraderSettings, now_ms: int) -> bool:
    """Loaded, not marked stale, and published within the snapshot age limit.

    An incomplete book is fresh only when both the assessment flag and
    ``generated_at_ms`` are inside ``ACCOUNT_SNAPSHOT_MAX_AGE_S`` of the
    consumer clock. Exactly that age is fresh.
    """
    if use.load.reason not in {"ok", "incomplete"} or use.assessment.snapshot_stale:
        return False
    generated = use.load.generated_at_ms
    if isinstance(generated, bool) or not isinstance(generated, int):
        return False
    max_age_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_AGE_S") * 1000
    return now_ms >= generated and now_ms - generated <= max_age_ms


def _counts_for_days(row: _Run) -> bool:
    """Assessed row whose snapshot loaded and was fresh.

    A watch outage, a failed load, or a stale file left on disk does not count.
    A row from a shadow file that has no ``snapshot_fresh`` column is not fresh.
    """
    return row.reason in _ASSESSED and row.snapshot_loaded == 1 and row.snapshot_fresh == 1


def _position_set_lag_count(compared: Mapping[str, Any]) -> int:
    rows = compared.get("rows") or ()
    if isinstance(rows, str) or not isinstance(rows, Sequence):
        return 0
    count = 0
    for item in rows:
        if isinstance(item, tuple) and len(item) >= 2 and item[1] == "position_set_lag":
            count += 1
    return count


def _watch_open_count(positions: Sequence[Any]) -> int:
    """Open symbols the watch already listed. Hedged names count once."""
    seen: set[str] = set()
    for pos in positions:
        symbol = _symbol(getattr(pos, "symbol", ""))
        side = str(getattr(pos, "side", ""))
        if symbol is None or side not in {"long", "short"}:
            continue
        try:
            qty = float(pos.qty)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(qty) or qty <= 0:
            continue
        seen.add(symbol)
    return len(seen)


def _strict_true(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value == "true"


def _close_all_reduce_only_rows(orders: Sequence[Any]) -> int:
    """Raw watch rows with both flags strictly true. This does not reject the book."""
    count = 0
    for order in orders:
        if not isinstance(order, dict):
            continue
        if _strict_true(order.get("reduceOnly")) and _strict_true(order.get("closePosition")):
            count += 1
    return count


def _identity_conflict(conn: Any, info: os.stat_result) -> str | None:
    """``refusing_database`` when the shadow path is the main ledger. Unreadable fails closed."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        logger.warning("account_shadow reason=shadow_db")
        return "shadow_db"
    for row in rows:
        if len(row) < 3:
            continue
        file = row[2]
        if not isinstance(file, str) or file == "":
            continue
        try:
            main = os.stat(file)
        except OSError:
            continue
        if main.st_dev == info.st_dev and main.st_ino == info.st_ino:
            return "refusing_database"
    return None


def _local_coverage_market(
    conn: Any,
    positions: Sequence[Any],
    settings: TraderSettings,
    now_ms: int,
    tick_size_by_symbol: Mapping[str, Decimal | float] | None,
) -> tuple[MarketSnapshot | None, tuple[SymbolView, ...]]:
    """ATR inputs from candles the watch already stores.

    ``run_assist_watch`` keeps only the 1h bars since entry and one 4h ATR.
    That slice cannot satisfy the 1d/4h/1h freshness gate, so this pass reads
    ``market_technicals`` again: the newest ``bars_required`` closed bars of
    each frame. Those opens must be exactly one interval apart, and the
    newest bar must be fresh. A gap leaves the frame incomplete and withholds
    ATR. It does not rebuild indicators, call Binance, or write the table.
    Tick sizes stay the ones the watch fetched this run; they are not queried
    here.
    """
    del tick_size_by_symbol
    symbols: list[str] = []
    for pos in positions:
        symbol = _symbol(getattr(pos, "symbol", ""))
        if symbol is not None and symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        return None, ()
    try:
        series: list[SeriesSnapshot] = []
        views: list[SymbolView] = []
        for symbol in symbols:
            regimes: list[TimeframeRegime] = []
            for interval in _COVERAGE_INTERVALS:
                built, regime = _local_frame(conn, symbol, interval, settings, now_ms)
                series.append(built)
                regimes.append(regime)
            views.append(
                SymbolView(
                    symbol=symbol,
                    regimes=tuple(regimes),
                    zones=(),
                    setup=SetupView(
                        symbol=symbol,
                        state="NO_SETUP",
                        side=None,
                        reason="local_market",
                        score=0,
                        passes_score=False,
                        chase=False,
                        fresh_entry=False,
                        zone=None,
                        trigger_index=None,
                    ),
                    plan=None,
                    solo_size=no_size("local_market"),
                )
            )
        snapshot = MarketSnapshot(
            snapshot_id="local",
            as_of_ms=now_ms,
            symbols=tuple(sorted(symbols)),
            series=tuple(series),
        )
    except Exception:
        logger.warning("account_shadow reason=local_market")
        return None, ()
    return snapshot, tuple(views)


def _local_frame(
    conn: Any,
    symbol: str,
    interval: str,
    settings: TraderSettings,
    now_ms: int,
) -> tuple[SeriesSnapshot, TimeframeRegime]:
    step = INTERVAL_MS[interval]
    until = now_ms - step
    required = bars_required(interval, settings)
    window = _select_rows(
        conn,
        """
        SELECT timestamp, open, high, low, close, volume, atr_14
        FROM market_technicals
        WHERE symbol=? AND timeframe=? AND timestamp<=?
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (symbol, interval, until, required),
    )
    latest = window[0] if window else None
    bar = _closed_bar(latest, step)
    complete = bar is not None and len(window) >= required and _contiguous_opens(window, step)
    stale = True
    if bar is not None:
        stale = (
            now_ms < bar.close_time
            or now_ms - bar.close_time > catalog_int(settings, "DATA_STALE_BARS") * step
        )
    atr = (
        _positive_atr(latest[6])
        if latest is not None and complete and not stale and interval == "1h"
        else None
    )
    bars = () if bar is None else (bar,)
    blank: tuple[float | None, ...] = tuple(None for _ in bars)
    atr_values: tuple[float | None, ...] = (atr,) if atr is not None else blank
    built = SeriesSnapshot(
        source="binance_usdm_perp_trade",
        venue="binance",
        price_kind="trade",
        symbol=symbol,
        interval=interval,
        bars=bars,
        complete=complete,
        stale=stale,
        min_bars=required,
        ema_fast=blank,
        ema_mid=blank,
        ema_slow=blank,
        atr=atr_values,
        plus_di=blank,
        minus_di=blank,
        adx=blank,
        structure=_EMPTY_STRUCTURE,
    )
    regime = TimeframeRegime(
        symbol=symbol,
        interval=interval,
        label="RANGE",
        direction="RANGE",
        high_vol=False,
        incomplete=not complete,
        stale=stale,
        mixed=False,
        tradable=False,
        adx=None,
        plus_di=None,
        minus_di=None,
        ema_slope=None,
        ema_distance=None,
        atr=atr,
        atr_pct=None,
        close=float(bar.close) if bar is not None else None,
        source="binance_usdm_perp_trade",
    )
    return built, regime


def _contiguous_opens(window: Sequence[tuple[Any, ...]], step: int) -> bool:
    """True when newest-first bar opens are exactly one interval apart."""
    previous: int | None = None
    for row in window:
        stamp = row[0] if row else None
        if isinstance(stamp, bool) or not isinstance(stamp, int):
            return False
        if previous is not None and previous - stamp != step:
            return False
        previous = stamp
    return bool(window)


def _closed_bar(row: tuple[Any, ...] | None, step: int) -> FilteredBar | None:
    if row is None or len(row) < 6:
        return None
    open_time = row[0]
    if isinstance(open_time, bool) or not isinstance(open_time, int):
        return None
    prices = [_decimal_price(item) for item in row[1:6]]
    if any(item is None for item in prices):
        return None
    opened, high, low, close, volume = prices
    assert opened is not None and high is not None and low is not None and close is not None
    return FilteredBar(
        open_time=open_time,
        close_time=open_time + step,
        open=opened,
        high=high,
        low=low,
        close=close if close is not None else opened,
        volume=volume if volume is not None else Decimal(0),
    )


def _decimal_price(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except Exception:
        return None
    if not number.is_finite():
        return None
    return number


def _positive_atr(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number
