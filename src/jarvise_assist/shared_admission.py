"""Shared in-flight headroom for Main entry and Quick admission.

Neutral module: SQL only, no Quick package import. Both sides call these
readers. Under observe the Main confirm path reads the mode row and, on release,
looks for a held row without writing one. Under enforced it also reads
Quick plans and Main reservations.

A missing mode row is observe. An unreadable database or an unknown stored
mode is enforced. Readers never delete reservation rows.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.sizing import (
    ExistingIdea,
    SignalCandidate,
    admit_signals,
    assign_shared_leverage,
    max_open_ideas,
    portfolio_risk_cap_pct,
)
from jarvise_assist.venue_window import acting_venue
from jarvise_ingest.db import transaction

logger = logging.getLogger(__name__)

MODE_KEY = "quick_ledger_shared_admission"
OBSERVE = "observe"
ENFORCED = "enforced"
CONFIRM_PREFIX = "shared-admission:"
SOURCE_MAIN = "main"
UNBOUND = "unbound"
REASON_UNAVAILABLE = "shared_unavailable"
REASON_ALGO = "algo_cap"
REASON_RISK = "risk_cap"
REASON_MARGIN = "margin_cap"

_MODES = frozenset({OBSERVE, ENFORCED})
_VENUES = frozenset({"demo", "live", "paper"})
_HELD_STATUSES = frozenset({"preview", "confirmed", "unknown", "recovering"})
_RELEASE_REASONS = frozenset(
    {
        "done",
        "failed",
        "not_sent",
        "expired",
        "cancelled",
        "stale",
        "not_found",
        "declined",
    }
)

# Defaults duplicated from the inert registry so this module stays import-neutral.
_INT_SETTINGS: dict[str, tuple[int, int, int]] = {
    "quick_db_busy_ms": (3000, 500, 15000),
    "quick_algo_cap": (200, 10, 1000),
    "quick_algo_headroom": (5, 1, 50),
    "quick_ledger_plan_no_attempt_ttl_s": (900, 60, 86400),
    "shared_reservation_ttl_s": (600, 60, 3600),
    "venue_window_hold_alert_min": (30, 5, 180),
}

# Minutes to milliseconds. Unit conversion, not a policy threshold.
_MS_PER_MIN = 60_000

_READ_ERROR = object()


class _Refuse(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


@dataclass(frozen=True)
class Inflight:
    risk_usdt: Decimal
    margin_usdt: Decimal
    algo_slots: int
    idea_slots: int = 0
    slot_risk_usdt: Decimal = Decimal("0")

    @staticmethod
    def zero() -> Inflight:
        return Inflight(risk_usdt=Decimal("0"), margin_usdt=Decimal("0"), algo_slots=0)


@dataclass(frozen=True)
class AdmissionSnap:
    """In-memory confirm snapshot. Not written into preview JSON."""

    balance: Decimal
    available: Decimal
    risk_pct: Decimal
    exchange_risk_usdt: Decimal
    exchange_count: int
    open_algo_count: int
    pre_leverage: SignalCandidate
    final_qty: Decimal
    risk_usdt: Decimal
    margin_usdt: Decimal
    leverage: int
    algo_slots: int
    symbol: str
    side: str
    snap_ms: int


@dataclass(frozen=True)
class ReserveOutcome:
    ok: bool
    reason: str


def normalize_stored_mode(raw: object) -> str:
    """Strip and accept only the two mode names. Anything else is enforced."""
    text = str(raw).strip()
    if text in _MODES:
        return text
    return ENFORCED


def stored_admission_mode(conn: sqlite3.Connection) -> str | None:
    """``observe``, ``enforced``, or None when the read fails.

    A missing row is observe. Stored text outside the two modes is enforced.
    """
    try:
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key = ?",
            (MODE_KEY,),
        ).fetchone()
        if row is None:
            return OBSERVE
        value = normalize_stored_mode(row[0])
    except Exception:  # noqa: BLE001 — any read failure is unreadable
        return None
    return value


def admission_mode(conn: sqlite3.Connection) -> str:
    """Mode for a decision. A failed read is enforced.

    A read that opens its own transaction is committed, so a later write does
    not share that transaction. A caller that is already inside a transaction
    keeps it.
    """
    pending = not conn.in_transaction
    mode = stored_admission_mode(conn)
    if pending and conn.in_transaction:
        conn.commit()
    if mode is None:
        return ENFORCED
    return mode


def read_int_setting(conn: sqlite3.Connection, key: str) -> int | None:
    """Registry default when the row is missing. None when the read is unusable."""
    default, low, high = _INT_SETTINGS[key]
    try:
        row = conn.execute(
            "SELECT value FROM assist_quick_inert_setting WHERE key = ?",
            (key,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return default
    raw = _at(row, 0)
    if raw is _READ_ERROR:
        return None
    try:
        value = int(str(raw).strip())
    except ValueError:
        return None
    if value < low or value > high:
        return None
    return value


def window_hold_alert_ms(conn: sqlite3.Connection) -> int:
    """Milliseconds between repeat venue-window hold alerts. Alert timing only.

    A missing row uses the registry default. A garbled, out-of-range, or
    unreadable row uses that default too. This never places or cancels an order.
    """
    default_min, _low, _high = _INT_SETTINGS["venue_window_hold_alert_min"]
    minutes = read_int_setting(conn, "venue_window_hold_alert_min")
    if minutes is None:
        minutes = default_min
    return minutes * _MS_PER_MIN


def account_fingerprint(conn: sqlite3.Connection, venue: str) -> str | None:
    """Stored fingerprint, ``unbound`` when the venue has no row, None on a bad read."""
    try:
        row = conn.execute(
            "SELECT account_fp FROM assist_quick_account WHERE venue = ?",
            (venue,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return UNBOUND
    raw = _at(row, 0)
    if raw is _READ_ERROR:
        return None
    fp = str(raw or "").strip()
    if fp == "":
        return None
    return fp


def entry_algo_slots(target: object) -> int:
    """Stop plus a take-profit when the target is a positive number.

    An unreadable target counts both orders.
    """
    try:
        value = Decimal(str(target))
    except (InvalidOperation, ValueError, TypeError):
        return 2
    if not value.is_finite():
        return 2
    if value > 0:
        return 2
    return 1


def count_open_algos(orders: Sequence[Mapping[str, Any]]) -> int:
    """Algo rows already returned by the account's open-order read."""
    count = 0
    for order in orders:
        if not isinstance(order, dict):
            continue
        if (
            _present(order.get("algoId"))
            or _present(order.get("clientAlgoId"))
            or _present(order.get("algoStatus"))
        ):
            count += 1
    return count


def fold_headroom(
    existing: list[ExistingIdea],
    available: Decimal,
    extra_risk: Decimal,
    extra_margin: Decimal,
    *,
    idea_slots: int = 0,
    slot_risk: Decimal = Decimal("0"),
) -> tuple[list[ExistingIdea], Decimal, int | None]:
    """Fold Quick risk without a slot, then add Main idea slots.

    Slotless risk sits on the book, or on one extra idea when the book is empty.
    That extra idea does not consume a real slot. Held Main rows do, and so does
    a Main row released inside the snapshot window.
    """
    slots = idea_slots if idea_slots > 0 else 0
    reserved = slot_risk if slots and slot_risk > 0 else Decimal("0")
    slotless = extra_risk - reserved
    if slotless < 0:
        slotless = Decimal("0")
    ideas = existing
    cap: int | None = None
    if slotless > 0:
        if ideas:
            first = ideas[0]
            ideas = [replace(first, risk_usdt=first.risk_usdt + slotless), *ideas[1:]]
        else:
            ideas = [ExistingIdea(symbol="shared-inflight", side="long", risk_usdt=slotless)]
            cap = max_open_ideas() + 1
    if slots:
        held_ideas = [
            ExistingIdea(symbol=f"shared-slot-{index}", side="long", risk_usdt=Decimal("0"))
            for index in range(slots)
        ]
        held_ideas[0] = replace(held_ideas[0], risk_usdt=reserved)
        ideas = [*ideas, *held_ideas]
    left = available
    if extra_margin > 0:
        left = available - extra_margin
    return ideas, left, cap


def read_entry_headroom(conn: sqlite3.Connection, *, now_ms: int) -> Inflight | None:
    """Quick in-flight plus other held Main reservations. None refuses."""
    venue = acting_venue()
    fp = account_fingerprint(conn, venue)
    if fp is None:
        return None
    quick = quick_inflight(conn, venue, fp, now_ms)
    held = held_main(conn, venue, fp, now_ms)
    if quick is None or held is None:
        return None
    return Inflight(
        risk_usdt=quick.risk_usdt + held.risk_usdt,
        margin_usdt=quick.margin_usdt + held.margin_usdt,
        algo_slots=quick.algo_slots + held.algo_slots,
        idea_slots=held.idea_slots,
        slot_risk_usdt=held.slot_risk_usdt,
    )


def algo_block_reason(
    conn: sqlite3.Connection,
    *,
    open_algos: int,
    inflight_algos: int,
    this_slots: int,
) -> str | None:
    """``algo_cap`` when the sum exceeds the cap, or unavailable when a cap cannot be read."""
    cap = read_int_setting(conn, "quick_algo_cap")
    headroom = read_int_setting(conn, "quick_algo_headroom")
    if cap is None or headroom is None:
        return REASON_UNAVAILABLE
    if open_algos + inflight_algos + this_slots + headroom > cap:
        return REASON_ALGO
    return None


def main_hold_for_quick(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    unit: Decimal,
    now_ms: int,
    snap_ms: int | None = None,
) -> tuple[Decimal, int] | None:
    """Held Main risk in Quick units, and algo slots. None when the read fails.

    ``snap_ms`` also counts Main rows released ``done`` or ``failed`` at or after that time.
    """
    if unit <= 0:
        return None
    held = held_main(conn, venue, account_fp, now_ms, snap_ms=snap_ms)
    if held is None:
        return None
    return (held.risk_usdt / unit, held.algo_slots)


def reserve_main_entry(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    snap: AdmissionSnap | None,
    now_ms: int,
    mode: str | None = None,
    on_locked: Callable[[], None] | None = None,
) -> ReserveOutcome:
    """Insert one Main reservation under enforced. Observe writes nothing.

    ``mode`` is the confirm's already-read mode. A missing or unknown value
    reads the row. One ``BEGIN IMMEDIATE``. No network inside it. A database
    error refuses and does not retry. A failed commit is rolled back, so the
    insert is not left pending.
    """
    chosen = mode if mode in _MODES else admission_mode(conn)
    if chosen != ENFORCED:
        return ReserveOutcome(True, OBSERVE)
    if not isinstance(snap, AdmissionSnap):
        return ReserveOutcome(False, REASON_UNAVAILABLE)
    busy = read_int_setting(conn, "quick_db_busy_ms")
    if busy is None:
        return ReserveOutcome(False, REASON_UNAVAILABLE)
    previous: int | None = None
    try:
        row = conn.execute("PRAGMA busy_timeout").fetchone()
        if row is None:
            return ReserveOutcome(False, REASON_UNAVAILABLE)
        previous = int(row[0])
        conn.execute(f"PRAGMA busy_timeout = {int(busy)}")
        with transaction(conn):
            _recheck_and_insert(conn, intent_id=intent_id, snap=snap, now_ms=now_ms, on_locked=on_locked)
    except _Refuse as exc:
        return ReserveOutcome(False, exc.reason)
    except sqlite3.Error:
        _rollback_quietly(conn)
        return ReserveOutcome(False, REASON_UNAVAILABLE)
    finally:
        if previous is not None:
            try:
                conn.execute(f"PRAGMA busy_timeout = {int(previous)}")
            except sqlite3.Error:
                pass
    return ReserveOutcome(True, "reserved")


def release_main_reservation(
    conn: sqlite3.Connection,
    *,
    source_id: str,
    reason: str,
    now_ms: int,
) -> None:
    """Release one held Main row in either mode. No held row does no write.

    A database error is logged by class name and leaves the row held.
    The rollback runs only when this function opened the transaction.
    """
    opened = not conn.in_transaction
    try:
        row = conn.execute(
            """
            SELECT 1 FROM assist_shared_reservation
            WHERE source = ? AND source_id = ? AND released_at_ms IS NULL
            """,
            (SOURCE_MAIN, source_id),
        ).fetchone()
        if row is None:
            if opened and conn.in_transaction:
                _rollback_quietly(conn)
            return
        conn.execute(
            """
            UPDATE assist_shared_reservation
            SET released_at_ms = ?, release_reason = ?
            WHERE source = ? AND source_id = ? AND released_at_ms IS NULL
            """,
            (int(now_ms), _release_reason(reason), SOURCE_MAIN, source_id),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 — release must not raise
        if opened:
            _rollback_quietly(conn)
        logger.warning("shared reservation release failed type=%s", type(exc).__name__)


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        if conn.in_transaction:
            conn.rollback()
    except Exception:  # noqa: BLE001 — a failed rollback stays logged as the original error
        return


def set_rejection(mode: str, confirm: str, reason: str) -> str | None:
    """Owner-facing refusal before any database open. None means the command is valid."""
    if mode not in _MODES:
        return "mode must be observe or enforced"
    if confirm != f"{CONFIRM_PREFIX}{mode}":
        return "confirm must equal shared-admission:<mode>"
    text = reason.strip()
    if text == "" or len(text) > 200 or any(ord(ch) < 32 for ch in text):
        return "reason required"
    return None


def set_shared_admission(
    conn: sqlite3.Connection,
    *,
    mode: str,
    confirm: str,
    reason: str,
    now_ms: int,
    set_by: str = "cli",
) -> ReserveOutcome:
    """Write the mode and one audit row in a single transaction. No retry."""
    rejection = set_rejection(mode, confirm, reason)
    if rejection is not None:
        return ReserveOutcome(False, rejection)
    text = reason.strip()
    try:
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    source = excluded.source,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (MODE_KEY, mode, "cli", int(now_ms)),
            )
            conn.execute(
                """
                INSERT INTO assist_shared_admission_audit (mode, set_at_ms, set_by, reason)
                VALUES (?, ?, ?, ?)
                """,
                (mode, int(now_ms), set_by, text),
            )
    except sqlite3.Error:
        return ReserveOutcome(False, "database error")
    return ReserveOutcome(True, mode)


def format_show(mode: str | None) -> str:
    if mode is None:
        return "shared-admission: unreadable"
    return f"shared-admission: {mode}"


def quick_inflight(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
    *,
    snap_ms: int | None = None,
) -> Inflight | None:
    """Quick plans that are not yet on the exchange. None when a number cannot be read.

    An unbound account contributes zero. An unreadable plan-age setting does
    not expire untouched plans. Finished plans are filtered in SQL. Plan
    numbers are parsed only for plans that still count. ``snap_ms`` also counts
    an entry that became terminal and filled at or after that time.
    """
    if account_fp == UNBOUND:
        return Inflight.zero()
    ttl_s = read_int_setting(conn, "quick_ledger_plan_no_attempt_ttl_s")
    ttl_on = 0 if ttl_s is None else 1
    ttl_ms = 0 if ttl_s is None else ttl_s * 1000
    window_off = 1 if snap_ms is None else 0
    snap_compare = 0 if snap_ms is None else int(snap_ms)
    try:
        plans = conn.execute(
            _QUICK_INFLIGHT_SQL,
            (venue, account_fp, ttl_on, int(now_ms), ttl_ms, window_off, snap_compare),
        ).fetchall()
    except sqlite3.Error:
        return None
    risk = Decimal("0")
    margin = Decimal("0")
    algo = 0
    for plan in plans:
        counted = _counted_plan(plan, now_ms=now_ms, ttl_s=ttl_s, snap_ms=snap_ms)
        if counted is None:
            return None
        count_risk, count_algo, amounts = counted
        if amounts is None:
            continue
        plan_risk, plan_margin, plan_algo = amounts
        if count_risk:
            risk += plan_risk
            margin += plan_margin
        if count_algo:
            algo += plan_algo
    return Inflight(risk_usdt=risk, margin_usdt=margin, algo_slots=algo)


def held_main(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
    *,
    exclude_source_id: str | None = None,
    snap_ms: int | None = None,
) -> Inflight | None:
    """Unreleased Main reservations that still count. None when the read fails.

    A row older than the TTL is ignored only when its intent is missing or
    terminal. Readers do not delete it. ``snap_ms`` also counts a row released
    ``done`` or ``failed`` at or after that exchange-read time. That row takes
    an idea slot, the same as a row that is still held. ``not_sent`` and the
    other pre-send reasons stay out.
    """
    ttl_s = read_int_setting(conn, "shared_reservation_ttl_s")
    if ttl_s is None:
        return None
    window_on = 0 if snap_ms is None else 1
    snap_compare = 0 if snap_ms is None else int(snap_ms)
    try:
        rows = conn.execute(
            """
            SELECT source_id, risk_usdt, margin_usdt, algo_slots, created_at_ms,
                   released_at_ms, release_reason
            FROM assist_shared_reservation
            WHERE venue = ? AND account_fp = ? AND source = ?
            AND (
                released_at_ms IS NULL
                OR (? = 1 AND release_reason IN ('done', 'failed') AND released_at_ms >= ?)
            )
            """,
            (venue, account_fp, SOURCE_MAIN, window_on, snap_compare),
        ).fetchall()
    except sqlite3.Error:
        return None
    risk = Decimal("0")
    margin = Decimal("0")
    algo = 0
    slots = 0
    slot_risk = Decimal("0")
    limit_ms = ttl_s * 1000
    for row in rows:
        source_raw = _at(row, 0)
        if source_raw is _READ_ERROR:
            return None
        source_id = str(source_raw)
        if exclude_source_id is not None and source_id == exclude_source_id:
            continue
        released_at = _at(row, 5)
        if released_at is _READ_ERROR:
            return None
        if released_at is not None:
            amounts = _held_amounts(row)
            if amounts is None:
                return None
            row_risk, row_margin, row_algo = amounts
            risk += row_risk
            margin += row_margin
            algo += row_algo
            slots += 1
            slot_risk += row_risk
            continue
        created = _parse_int(_at(row, 4))
        if created is None:
            return None
        if now_ms - created >= limit_ms:
            status = _intent_status(conn, source_id)
            if status is _READ_ERROR:
                return None
            if status is None or status not in _HELD_STATUSES:
                continue
        amounts = _held_amounts(row)
        if amounts is None:
            return None
        row_risk, row_margin, row_algo = amounts
        risk += row_risk
        margin += row_margin
        algo += row_algo
        slots += 1
        slot_risk += row_risk
    return Inflight(
        risk_usdt=risk,
        margin_usdt=margin,
        algo_slots=algo,
        idea_slots=slots,
        slot_risk_usdt=slot_risk,
    )


def _recheck_and_insert(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    snap: AdmissionSnap,
    now_ms: int,
    on_locked: Callable[[], None] | None,
) -> None:
    venue = acting_venue()
    if venue not in _VENUES:
        raise _Refuse(REASON_UNAVAILABLE)
    fp = account_fingerprint(conn, venue)
    if fp is None:
        raise _Refuse(REASON_UNAVAILABLE)
    quick = quick_inflight(conn, venue, fp, now_ms, snap_ms=snap.snap_ms)
    held = held_main(
        conn,
        venue,
        fp,
        now_ms,
        exclude_source_id=intent_id,
        snap_ms=snap.snap_ms,
    )
    if quick is None or held is None:
        raise _Refuse(REASON_UNAVAILABLE)
    extra_risk = quick.risk_usdt + held.risk_usdt
    extra_margin = quick.margin_usdt + held.margin_usdt
    ideas = _book_ideas(snap.exchange_count, snap.exchange_risk_usdt)
    ideas, available, cap = fold_headroom(
        ideas,
        snap.available,
        extra_risk,
        extra_margin,
        idea_slots=held.idea_slots,
        slot_risk=held.slot_risk_usdt,
    )
    admitted, rejected = admit_signals(
        existing=ideas,
        candidates=[snap.pre_leverage],
        balance=snap.balance,
        max_risk_pct=portfolio_risk_cap_pct(snap.risk_pct),
        max_ideas=cap,
    )
    if rejected or not admitted:
        raise _Refuse(REASON_RISK)
    sized_rows, dropped = assign_shared_leverage(admitted, available_balance=available)
    if dropped or not sized_rows:
        raise _Refuse(REASON_MARGIN)
    if int(sized_rows[0].sized.leverage) > snap.leverage:
        raise _Refuse(REASON_MARGIN)
    if sized_rows[0].sized.qty != snap.final_qty:
        raise _Refuse(REASON_MARGIN)
    block = algo_block_reason(
        conn,
        open_algos=snap.open_algo_count,
        inflight_algos=quick.algo_slots + held.algo_slots,
        this_slots=snap.algo_slots,
    )
    if block is not None:
        raise _Refuse(block)
    if on_locked is not None:
        on_locked()
    _insert_held(conn, venue=venue, account_fp=fp, intent_id=intent_id, snap=snap, now_ms=now_ms)


def _insert_held(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    intent_id: str,
    snap: AdmissionSnap,
    now_ms: int,
) -> None:
    if snap.side not in {"long", "short"} or snap.symbol.strip() == "":
        raise _Refuse(REASON_UNAVAILABLE)
    conn.execute(
        """
        INSERT INTO assist_shared_reservation (
            venue, account_fp, source, source_id, symbol, side,
            risk_usdt, margin_usdt, algo_slots, created_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(venue, account_fp, source, source_id) DO NOTHING
        """,
        (
            venue,
            account_fp,
            SOURCE_MAIN,
            intent_id,
            snap.symbol,
            snap.side,
            _money(snap.risk_usdt),
            _money(snap.margin_usdt),
            int(snap.algo_slots),
            int(now_ms),
        ),
    )
    row = conn.execute(
        """
        SELECT released_at_ms FROM assist_shared_reservation
        WHERE venue = ? AND account_fp = ? AND source = ? AND source_id = ?
        """,
        (venue, account_fp, SOURCE_MAIN, intent_id),
    ).fetchone()
    if row is None:
        raise _Refuse(REASON_UNAVAILABLE)
    released_at = _at(row, 0)
    if released_at is _READ_ERROR or released_at is not None:
        raise _Refuse(REASON_UNAVAILABLE)


def _book_ideas(count: int, risk: Decimal) -> list[ExistingIdea]:
    ideas = [
        ExistingIdea(symbol=f"book-{index}", side="long", risk_usdt=Decimal("0")) for index in range(count)
    ]
    if ideas and risk > 0:
        ideas[0] = replace(ideas[0], risk_usdt=risk)
    elif risk > 0:
        ideas = [ExistingIdea(symbol="book-0", side="long", risk_usdt=risk)]
    return ideas


# Plans that can still be in flight, with one grouped attempt read and one grouped
# fill read. A clean terminal entry, and an untouched plan past the TTL, stay out.
# A clean terminal entry filled at or after snap_ms stays in.
_QUICK_INFLIGHT_SQL = """
WITH candidate AS (
    SELECT p.intent_id, p.planned_risk_u, p.planned_margin, p.planned_algo_slots,
           p.unit_usdt, p.created_at_ms
    FROM assist_quick_intent_plan p
    WHERE p.venue = ? AND p.account_fp = ?
    AND NOT (
        NOT EXISTS (
            SELECT 1 FROM assist_quick_attempt a WHERE a.intent_id = p.intent_id
        )
        AND NOT EXISTS (
            SELECT 1 FROM assist_quick_fill f WHERE f.intent_id = p.intent_id
        )
        AND ? = 1
        AND (? - p.created_at_ms) >= ?
    )
    AND NOT (
        EXISTS (
            SELECT 1 FROM assist_quick_attempt a WHERE a.intent_id = p.intent_id
        )
        AND NOT EXISTS (
            SELECT 1 FROM assist_quick_attempt a
            WHERE a.intent_id = p.intent_id
              AND a.state NOT IN ('TERMINAL', 'ABORTED', 'WRITTEN_OFF')
        )
        AND EXISTS (
            SELECT 1 FROM assist_quick_attempt a
            WHERE a.intent_id = p.intent_id AND a.leg IN ('entry', 'limit')
        )
        AND NOT EXISTS (
            SELECT 1 FROM assist_quick_attempt a
            WHERE a.intent_id = p.intent_id
              AND a.leg IN ('entry', 'limit')
              AND a.state <> 'TERMINAL'
        )
        AND (
            ? = 1
            OR (
                NOT EXISTS (
                    SELECT 1 FROM assist_quick_attempt a
                    WHERE a.intent_id = p.intent_id
                      AND a.leg IN ('entry', 'limit')
                      AND a.state = 'TERMINAL'
                      AND typeof(a.updated_at_ms) <> 'integer'
                )
                AND NOT EXISTS (
                    SELECT 1 FROM assist_quick_fill f
                    WHERE f.intent_id = p.intent_id
                      AND f.leg IN ('entry', 'limit')
                      AND typeof(f.event_ts_ms) <> 'integer'
                )
                AND (
                    SELECT MAX(v) FROM (
                        SELECT a.updated_at_ms AS v
                        FROM assist_quick_attempt a
                        WHERE a.intent_id = p.intent_id
                          AND a.leg IN ('entry', 'limit')
                          AND a.state = 'TERMINAL'
                          AND typeof(a.updated_at_ms) = 'integer'
                        UNION ALL
                        SELECT f.event_ts_ms AS v
                        FROM assist_quick_fill f
                        WHERE f.intent_id = p.intent_id
                          AND f.leg IN ('entry', 'limit')
                          AND typeof(f.event_ts_ms) = 'integer'
                    )
                ) IS NOT NULL
                AND (
                    SELECT MAX(v) FROM (
                        SELECT a.updated_at_ms AS v
                        FROM assist_quick_attempt a
                        WHERE a.intent_id = p.intent_id
                          AND a.leg IN ('entry', 'limit')
                          AND a.state = 'TERMINAL'
                          AND typeof(a.updated_at_ms) = 'integer'
                        UNION ALL
                        SELECT f.event_ts_ms AS v
                        FROM assist_quick_fill f
                        WHERE f.intent_id = p.intent_id
                          AND f.leg IN ('entry', 'limit')
                          AND typeof(f.event_ts_ms) = 'integer'
                    )
                ) < ?
            )
        )
    )
)
SELECT
    c.intent_id,
    c.planned_risk_u,
    c.planned_margin,
    c.planned_algo_slots,
    c.unit_usdt,
    c.created_at_ms,
    COALESCE(a.n_attempts, 0),
    COALESCE(a.n_open, 0),
    COALESCE(a.n_entry, 0),
    COALESCE(a.n_entry_terminal, 0),
    COALESCE(f.n_fills, 0),
    f.entry_qtys,
    a.entry_terminal_ms,
    f.entry_fill_ms
FROM candidate c
LEFT JOIN (
    SELECT intent_id,
           COUNT(*) AS n_attempts,
           SUM(
               CASE
                   WHEN state NOT IN ('TERMINAL', 'ABORTED', 'WRITTEN_OFF') THEN 1
                   ELSE 0
               END
           ) AS n_open,
           SUM(CASE WHEN leg IN ('entry', 'limit') THEN 1 ELSE 0 END) AS n_entry,
           SUM(
               CASE
                   WHEN leg IN ('entry', 'limit') AND state = 'TERMINAL' THEN 1
                   ELSE 0
               END
           ) AS n_entry_terminal,
           MAX(
               CASE
                   WHEN leg IN ('entry', 'limit') AND state = 'TERMINAL' THEN updated_at_ms
               END
           ) AS entry_terminal_ms
    FROM assist_quick_attempt
    WHERE intent_id IN (SELECT intent_id FROM candidate)
    GROUP BY intent_id
) a ON a.intent_id = c.intent_id
LEFT JOIN (
    SELECT intent_id,
           COUNT(*) AS n_fills,
           group_concat(
               CASE WHEN leg IN ('entry', 'limit') THEN qty_signed END,
               char(31)
           ) AS entry_qtys,
           MAX(CASE WHEN leg IN ('entry', 'limit') THEN event_ts_ms END) AS entry_fill_ms
    FROM assist_quick_fill
    WHERE intent_id IN (SELECT intent_id FROM candidate)
    GROUP BY intent_id
) f ON f.intent_id = c.intent_id
"""


def _counted_plan(
    plan: Any,
    *,
    now_ms: int,
    ttl_s: int | None,
    snap_ms: int | None = None,
) -> tuple[bool, bool, tuple[Decimal, Decimal, int] | None] | None:
    """(count risk, count algo, amounts). Amounts are None when the plan does not count.

    None for the whole result means the read failed. Plan numbers are parsed
    only when the plan counts.
    """
    take = _take_from_facts(plan, now_ms=now_ms, ttl_s=ttl_s)
    if take is None:
        return None
    window = False if snap_ms is None else _snapshot_window(plan, snap_ms)
    if window is None:
        return None
    count_risk = take[0] or window
    count_algo = take[1] or window
    if not count_risk and not count_algo:
        return (False, False, None)
    amounts = _plan_amounts(plan)
    if amounts is None:
        return None
    return (count_risk, count_algo, amounts)


def _snapshot_window(plan: Any, snap_ms: int) -> bool | None:
    """True when a terminal filled entry should still count after ``snap_ms``.

    None when the entry facts cannot be read. A missing or unusable time counts.
    """
    n_entry = _parse_count(_at(plan, 8))
    n_entry_terminal = _parse_count(_at(plan, 9))
    entry_qty = _entry_qty(_at(plan, 11))
    if n_entry is None or n_entry_terminal is None or entry_qty is None:
        return None
    if entry_qty <= 0 or n_entry == 0 or n_entry != n_entry_terminal:
        return False
    attempt_raw = _at(plan, 12)
    fill_raw = _at(plan, 13)
    # A terminal filled entry with either time missing cannot be proved old.
    if attempt_raw is None or fill_raw is None:
        return True
    latest: int | None = None
    for raw in (attempt_raw, fill_raw):
        parsed = _parse_int(raw)
        if parsed is None:
            return True
        if latest is None or parsed > latest:
            latest = parsed
    if latest is None:
        return True
    return latest >= snap_ms


def _take_from_facts(
    plan: Any,
    *,
    now_ms: int,
    ttl_s: int | None,
) -> tuple[bool, bool] | None:
    """Same classification as the per-plan read. None on a conversion error."""
    n_attempts = _parse_count(_at(plan, 6))
    n_open = _parse_count(_at(plan, 7))
    n_entry = _parse_count(_at(plan, 8))
    n_entry_terminal = _parse_count(_at(plan, 9))
    n_fills = _parse_count(_at(plan, 10))
    entry_qty = _entry_qty(_at(plan, 11))
    if (
        n_attempts is None
        or n_open is None
        or n_entry is None
        or n_entry_terminal is None
        or n_fills is None
        or entry_qty is None
    ):
        return None
    if n_attempts == 0 and n_fills == 0:
        created = _parse_int(_at(plan, 5))
        if created is None:
            return None
        if ttl_s is not None and now_ms - created >= ttl_s * 1000:
            return (False, False)
        return (True, True)
    entry_terminal = n_entry > 0 and n_entry == n_entry_terminal
    if entry_qty > 0 and entry_terminal:
        return (False, n_open > 0)
    if n_attempts > 0 and entry_qty == 0 and n_open == 0:
        return (False, False)
    return (True, True)


def _plan_amounts(plan: Any) -> tuple[Decimal, Decimal, int] | None:
    unit = _parse_decimal(_at(plan, 4))
    planned_risk = _parse_decimal(_at(plan, 1))
    planned_margin = _parse_decimal(_at(plan, 2))
    slots = _parse_int(_at(plan, 3))
    if unit is None or planned_risk is None or planned_margin is None or slots is None:
        return None
    if unit <= 0 or planned_risk <= 0 or planned_margin < 0 or slots < 0:
        return None
    return (planned_risk * unit, planned_margin, slots)


def _held_amounts(row: Any) -> tuple[Decimal, Decimal, int] | None:
    # Column order of the held_main SELECT: risk, margin, algo slots.
    risk = _parse_decimal(_at(row, 1))
    margin = _parse_decimal(_at(row, 2))
    slots = _parse_int(_at(row, 3))
    if risk is None or margin is None or slots is None:
        return None
    if risk < 0 or margin < 0 or slots < 0:
        return None
    return (risk, margin, slots)


def _intent_status(conn: sqlite3.Connection, source_id: str) -> str | None | object:
    try:
        row = conn.execute(
            "SELECT status FROM assist_exec_intent WHERE id = ?",
            (source_id,),
        ).fetchone()
    except sqlite3.Error:
        return _READ_ERROR
    if row is None:
        return None
    status = _at(row, 0)
    if status is _READ_ERROR:
        return _READ_ERROR
    return str(status)


def _parse_decimal(raw: object) -> Decimal | None:
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite():
        return None
    return value


def _at(row: Any, index: int) -> Any:
    try:
        return row[index]
    except Exception:  # noqa: BLE001 — a bad row is an unreadable plan
        return _READ_ERROR


def _parse_count(raw: object) -> int | None:
    if raw is _READ_ERROR:
        return None
    if type(raw) is float:
        if not raw.is_integer():
            return None
        return int(raw)
    return _parse_int(raw)


def _entry_qty(raw: object) -> Decimal | None:
    if raw is _READ_ERROR:
        return None
    if raw is None:
        return Decimal("0")
    total = Decimal("0")
    for part in str(raw).split("\x1f"):
        if part == "":
            continue
        qty = _parse_decimal(part)
        if qty is None:
            return None
        total += abs(qty)
    return total


def _parse_int(raw: object) -> int | None:
    if type(raw) is bool:
        return None
    if type(raw) is int:
        return raw
    try:
        text = str(raw).strip()
        if text == "":
            return None
        return int(text)
    except (TypeError, ValueError):
        return None


def _money(value: Decimal) -> str:
    return format(value, "f")


def _present(raw: object) -> bool:
    return raw not in (None, "")


def _release_reason(reason: str) -> str:
    text = reason.strip()
    if text in _RELEASE_REASONS:
        return text
    return text[:80] if text else "failed"
