"""Read-only Bot Quick ledger projection for review and preview.

SELECT only. This module calls allowlisted read-only ``quick_live`` functions.
It does not call ``open_db``, and never inserts a day row or a streak lock.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.quick_live.day_record import _closed_rows, policy_slot
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.ledger import (
    _episodes,
    _fills,
    _funding_attributions,
    _funding_settles,
    _plan_rows,
    _settling,
    build_ledger_settings,
    day_gross_loss_usdt,
    load_ledger_settings,
    project,
)
from jarvise_assist.quick_live.policy import day_window
from jarvise_assist.quick_live.settings_inert import inert_by_name

_REQUIRED = (
    "assist_quick_account",
    "assist_quick_intent",
    "assist_quick_intent_plan",
    "assist_quick_attempt",
    "assist_quick_fill",
    "assist_quick_day_record",
    "assist_quick_streak_lock",
    "assist_quick_ledger_entry",
    "assist_quick_registration",
    "assist_quick_trade",
    "assist_quick_event",
    "assist_quick_order_ref",
)
_DAY_RESET_DEFAULT = "00:00"
_CLOCK_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_PLAIN_DECIMAL = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
_HUNDRED = Decimal("100")
_CONTINUE_REASONS = frozenset({"account_missing", "day_record_missing", "venue_mismatch"})


@dataclass(frozen=True)
class BotLedger:
    ok: bool
    reason: str
    venue: str = "paper"
    account_fp: str = ""
    count: int = 0
    rows: tuple[tuple[str, str], ...] = ()
    same_side: tuple[tuple[str, int], ...] = (("long", 0), ("short", 0))
    same_side_risk: tuple[tuple[str, Decimal], ...] = (("long", Decimal("0")), ("short", Decimal("0")))
    open_risk: Decimal = Decimal("0")
    closed: tuple[tuple[int, Decimal], ...] = ()
    lock_on: bool = False
    baseline_ms: int = 0
    day_id: str = ""
    day_start_ms: int = 0
    day_loss_usdt: Decimal = Decimal("0")
    day_equity: Decimal = Decimal("0")
    day_unit: Decimal = Decimal("0")
    risk_pct_frozen: Decimal = Decimal("0")
    frozen_at_ms: int = 0
    read_key_fp: str = ""
    open_exposure_u: Decimal = Decimal("0")
    unresolved_symbols: frozenset[str] = frozenset()
    contradicted_symbols: frozenset[str] = frozenset()
    unresolved_scope: str = "account"
    quarantine_scope: str = "symbol"
    quarantine_mode: str = "derived"


@dataclass(frozen=True)
class _BookView:
    count: int
    rows: list[tuple[str, str]]
    same_side: dict[str, int]
    intent_ids: list[str]
    reserved: dict[str, Decimal]
    reserved_u: dict[str, Decimal]
    reserved_side: dict[str, str]
    unresolved_symbols: frozenset[str]
    contradicted_symbols: frozenset[str]
    unresolved_scope: str
    quarantine_scope: str
    quarantine_mode: str


def selected_venue() -> str:
    raw = (os.environ.get("JARVISE_ASSIST_EXECUTE") or "off").strip().lower()
    if raw == "testnet":
        return "demo"
    if raw == "live":
        return "live"
    return "paper"


def ledger_continues(reason: str) -> bool:
    return reason in _CONTINUE_REASONS


def review_key_fingerprint(venue: str, api_key: str) -> str:
    """Canonical ``jvq-keyfp-v1`` read-key fingerprint. The raw key is not retained."""
    return key_fingerprint(venue, api_key)


def load_bot_ledger(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    venue: str | None = None,
) -> BotLedger:
    """Committed Bot book, closes, day loss, and lock for the selected account."""
    missing = [name for name in _REQUIRED if not _table_exists(conn, name)]
    if missing:
        return BotLedger(False, "tables_missing")
    mapped = selected_venue()
    chosen = mapped if venue is None else str(venue).strip().lower()
    if chosen != mapped or chosen not in {"paper", "demo", "live"}:
        return BotLedger(False, "venue_mismatch", venue=mapped)
    try:
        account = conn.execute(
            """
            SELECT account_fp, confirmed_by_owner, rotation_pending, read_key_fp
            FROM assist_quick_account WHERE venue=?
            """,
            (chosen,),
        ).fetchone()
    except sqlite3.Error:
        return BotLedger(False, "account_read")
    if (
        account is None
        or not str(account[0] or "").strip()
        or int(account[1] or 0) != 1
        or int(account[2] or 0) == 1
    ):
        try:
            open_risk, same_risk = _manual_open_risk(conn, set())
        except (sqlite3.Error, InvalidOperation, ValueError, TypeError):
            return BotLedger(False, "ledger_unreadable", venue=chosen)
        return BotLedger(
            False,
            "account_missing",
            venue=chosen,
            open_risk=open_risk,
            same_side_risk=tuple(same_risk.items()),
        )
    account_fp = str(account[0])
    read_key_fp = "" if account[3] is None else str(account[3]).strip()
    try:
        settings = _ledger_settings(conn)
        book = _book(conn, chosen, account_fp, now_ms, settings)
        open_risk, same_risk = _open_risk(conn, book)
        lock_on, baseline, day = _lock_and_day(conn, chosen, account_fp, now_ms)
        if day is None:
            return BotLedger(
                False,
                "day_record_missing",
                venue=chosen,
                account_fp=account_fp,
                count=book.count,
                rows=tuple(book.rows),
                same_side=tuple(book.same_side.items()),
                same_side_risk=tuple(same_risk.items()),
                open_risk=open_risk,
                lock_on=lock_on,
                baseline_ms=baseline,
                read_key_fp=read_key_fp,
                open_exposure_u=sum(book.reserved_u.values(), Decimal("0")),
                unresolved_symbols=book.unresolved_symbols,
                contradicted_symbols=book.contradicted_symbols,
                unresolved_scope=book.unresolved_scope,
                quarantine_scope=book.quarantine_scope,
                quarantine_mode=book.quarantine_mode,
            )
        closed, day_loss = _outcomes(
            conn,
            chosen,
            account_fp,
            now_ms,
            settings,
            day_start_ms=day[1],
            day_end_ms=day[4],
        )
    except (sqlite3.Error, InvalidOperation, ValueError, TypeError, ArithmeticError):
        return BotLedger(False, "ledger_unreadable", venue=chosen, account_fp=account_fp)
    day_id, day_start, equity, unit, _day_end, frozen_risk, frozen_at = day
    return BotLedger(
        True,
        "",
        venue=chosen,
        account_fp=account_fp,
        count=book.count,
        rows=tuple(book.rows),
        same_side=tuple(book.same_side.items()),
        same_side_risk=tuple(same_risk.items()),
        open_risk=open_risk,
        closed=tuple(closed),
        lock_on=lock_on,
        baseline_ms=baseline,
        day_id=day_id,
        day_start_ms=day_start,
        day_loss_usdt=day_loss,
        day_equity=equity,
        day_unit=unit,
        risk_pct_frozen=frozen_risk,
        frozen_at_ms=frozen_at,
        read_key_fp=read_key_fp,
        open_exposure_u=sum(book.reserved_u.values(), Decimal("0")),
        unresolved_symbols=book.unresolved_symbols,
        contradicted_symbols=book.contradicted_symbols,
        unresolved_scope=book.unresolved_scope,
        quarantine_scope=book.quarantine_scope,
        quarantine_mode=book.quarantine_mode,
    )


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _ledger_settings(conn: sqlite3.Connection) -> Any:
    if not _table_exists(conn, "assist_quick_inert_setting"):
        return build_ledger_settings(None)
    try:
        return load_ledger_settings(conn)
    except ValueError:
        # load_ledger_settings rejects keys outside the inert registry. Review
        # fixtures also store quick_entry_types, which that registry does not own.
        # A bad value on a known key still fails closed.
        overrides: dict[str, str] = {}
        unknown = False
        for row in conn.execute("SELECT key, value FROM assist_quick_inert_setting"):
            key = str(row["key"])
            if inert_by_name(key) is None:
                unknown = True
                continue
            overrides[key] = str(row["value"])
        if not unknown:
            raise
        return build_ledger_settings(overrides)


def _book(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
    settings: Any,
) -> _BookView:
    _refuse_unreadable_facts(conn, venue, account_fp)
    view = project(conn, venue, account_fp, settings, now_ms=now_ms)  # type: ignore[arg-type]
    plans = {str(plan["intent_id"]): plan for plan in _plan_rows(conn, venue, account_fp)}
    episodes = _episodes(conn, venue)
    rows: list[tuple[str, str]] = []
    same = {"long": 0, "short": 0}
    reserved: dict[str, Decimal] = {}
    reserved_u: dict[str, Decimal] = {}
    reserved_side: dict[str, str] = {}
    directional_ids: list[str] = []
    slots = 0
    for intent in view.intents:
        held = policy_slot(intent)
        if held == 0 and _settling(str(intent.phase), str(intent.intent_id), episodes):
            slots += 1
            continue
        slots += held
        if held <= 0:
            continue
        symbol = str(intent.symbol)
        side = str(intent.side)
        if side not in same:
            raise ValueError("open_plan")
        rows.append((symbol, side))
        same[side] += 1
        directional_ids.append(str(intent.intent_id))
        exposure = Decimal(str(intent.exposure))
        if exposure <= 0:
            continue
        plan = plans.get(str(intent.intent_id))
        if plan is None:
            raise ValueError("open_plan")
        unit = Decimal(str(plan["unit_usdt"]))
        reserved_usdt = exposure * unit
        if not unit.is_finite() or unit <= 0 or not reserved_usdt.is_finite() or reserved_usdt < 0:
            raise ValueError("open_risk")
        reserved[str(intent.intent_id)] = reserved_usdt
        reserved_u[str(intent.intent_id)] = exposure
        reserved_side[str(intent.intent_id)] = side
    return _BookView(
        count=slots,
        rows=rows,
        same_side=same,
        intent_ids=sorted(directional_ids),
        reserved=reserved,
        reserved_u=reserved_u,
        reserved_side=reserved_side,
        unresolved_symbols=frozenset(view.unresolved_symbols),
        contradicted_symbols=frozenset(view.contradicted_symbols),
        unresolved_scope=str(settings.unresolved_scope),
        quarantine_scope=str(settings.quarantine_scope),
        quarantine_mode=str(settings.quarantine_mode),
    )


def _outcomes(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
    settings: Any,
    *,
    day_start_ms: int,
    day_end_ms: int,
) -> tuple[list[tuple[int, Decimal]], Decimal]:
    view = project(conn, venue, account_fp, settings, now_ms=now_ms)  # type: ignore[arg-type]
    plans = _plan_rows(conn, venue, account_fp)
    fills = _fills(conn, venue, account_fp)
    settles = _funding_settles(conn, venue, {str(plan["intent_id"]) for plan in plans})
    funding = _funding_attributions(
        conn,
        venue,
        account_fp,
        settings,  # type: ignore[arg-type]
        plans,
        fills,
        settles,
    )
    closed = _closed_rows(view.intents, plans, fills, funding, now_ms=now_ms)
    if isinstance(closed, str):
        raise ValueError(closed)
    day_loss, incomplete = day_gross_loss_usdt(
        conn,
        venue,
        account_fp,
        settings,  # type: ignore[arg-type]
        day_start_ms=day_start_ms,
        day_end_ms=day_end_ms,
    )
    if incomplete:
        raise ValueError("fee")
    _refuse_bad_closes(conn, venue, account_fp, view, plans, fills, settles, settings)
    return closed, day_loss


def _refuse_unreadable_facts(conn: sqlite3.Connection, venue: str, account_fp: str) -> None:
    plans = _plan_rows(conn, venue, account_fp)
    plan_ids = {str(plan["intent_id"]) for plan in plans}
    symbols = {str(plan["symbol"]) for plan in plans}
    for fill in _fills(conn, venue, account_fp):
        Decimal(str(fill["qty_signed"]))
        if fill["intent_id"] is None:
            if str(fill["symbol"]) in symbols:
                raise ValueError("ownership")
        elif str(fill["intent_id"]) not in plan_ids:
            raise ValueError("ownership")
    for attempt in conn.execute(
        """
        SELECT intent_id, leg, state, planned_used
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ):
        if str(attempt["intent_id"]) in plan_ids:
            continue
        if str(attempt["leg"]) in {"entry", "limit"} and (
            str(attempt["state"]) in {"UNKNOWN_HELD", "ACCEPTED_NOT_TERMINAL", "RECORDED", "SENT"}
            or (str(attempt["state"]) == "PLANNED" and int(attempt["planned_used"] or 0) == 1)
        ):
            raise ValueError("open_plan")


def _refuse_bad_closes(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    view: object,
    plans: list[sqlite3.Row],
    fills: list[sqlite3.Row],
    settles: Mapping[str, tuple[object, ...]],
    settings: Any,
) -> None:
    del view
    eps = Decimal(str(settings.qty_epsilon))
    by_intent: dict[str, list[sqlite3.Row]] = {}
    for fill in fills:
        if fill["intent_id"] is None:
            continue
        by_intent.setdefault(str(fill["intent_id"]), []).append(fill)
    closed_ids = {
        str(row["intent_id"])
        for row in conn.execute(
            """
            SELECT intent_id FROM assist_quick_intent
            WHERE venue=? AND account_fp=? AND state IN ('CLEANED', 'FLAT')
            """,
            (venue, account_fp),
        )
    }
    for plan in plans:
        intent_id = str(plan["intent_id"])
        if intent_id not in closed_ids:
            continue
        intent_fills = by_intent.get(intent_id, [])
        entry = Decimal("0")
        exit_qty = Decimal("0")
        saw_entry = False
        exits = 0
        for fill in intent_fills:
            if fill["leg"] is None:
                continue
            qty = abs(Decimal(str(fill["qty_signed"])))
            leg = str(fill["leg"])
            if leg in {"entry", "limit"}:
                entry += qty
                saw_entry = True
            elif leg in {"sl", "tp1", "tp2", "close", "trim"}:
                exit_qty += qty
                exits += 1
        if saw_entry and exits == 0:
            raise ValueError("fill_evidence_missing")
        if exits and not saw_entry:
            raise ValueError("contradictory_close")
        settled = bool(settles.get(intent_id))
        if exits and not settled and (entry - exit_qty > eps or exit_qty - entry > eps):
            raise ValueError("contradictory_close")


def _parse_clock(reset_hhmm: object) -> str | None:
    if type(reset_hhmm) is not str or _CLOCK_RE.fullmatch(reset_hhmm) is None:
        return None
    return reset_hhmm


def _stored_decimal(text: str) -> Decimal | None:
    if _PLAIN_DECIMAL.fullmatch(text) is None:
        return None
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _unit(equity: Decimal, risk_pct: Decimal) -> Decimal | None:
    if not equity.is_finite() or not risk_pct.is_finite() or equity <= 0 or risk_pct <= 0:
        return None
    unit = equity * risk_pct / _HUNDRED
    if not unit.is_finite() or unit <= 0:
        return None
    return unit


def _window_key(start_ms: int, reset_hhmm: str) -> tuple[str, int] | None:
    clock = _parse_clock(reset_hhmm)
    if clock is None:
        return None
    try:
        date_id, start, end = day_window(start_ms, clock)
    except (TypeError, ValueError):
        return None
    if start != start_ms or end <= start_ms:
        return None
    return f"{date_id}@{clock[0:2]}{clock[3:5]}", end


def _parse_day_row(row: sqlite3.Row) -> tuple[str, int, Decimal, Decimal, int, Decimal, int] | None:
    try:
        day_id = str(row["day_id"])
        start = int(row["day_start_ms"])
        end = int(row["day_end_ms"])
        clock = _parse_clock(str(row["reset_hhmm"]))
        equity = _stored_decimal(str(row["day_start_equity"]))
        risk = _stored_decimal(str(row["risk_pct_frozen"]))
        unit = _stored_decimal(str(row["u"]))
        frozen_at = int(row["frozen_at_ms"])
    except (TypeError, ValueError, KeyError, InvalidOperation):
        return None
    if clock is None or equity is None or risk is None or unit is None:
        return None
    if end <= start or day_id == "" or frozen_at < start or frozen_at >= end:
        return None
    keyed = _window_key(start, clock)
    if keyed is None or keyed[0] != day_id or keyed[1] != end:
        return None
    expected = _unit(equity, risk)
    if expected is None or expected != unit:
        return None
    return day_id, start, equity, unit, end, risk, frozen_at


def _inert_text(conn: sqlite3.Connection, key: str) -> str | None:
    if not _table_exists(conn, "assist_quick_inert_setting"):
        return None
    row = conn.execute("SELECT value FROM assist_quick_inert_setting WHERE key=?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _reset_clock(conn: sqlite3.Connection) -> str | None:
    raw = _inert_text(conn, "quick_day_reset_time")
    if raw is None:
        return _DAY_RESET_DEFAULT
    return _parse_clock(raw)


def _lock_and_day(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
) -> tuple[bool, int, tuple[str, int, Decimal, Decimal, int, Decimal, int] | None]:
    if _reset_clock(conn) is None:
        return False, 0, None
    rows = conn.execute(
        """
        SELECT day_id, day_start_ms, day_end_ms, reset_hhmm, day_start_equity,
               risk_pct_frozen, u, frozen_at_ms
        FROM assist_quick_day_record
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchall()
    containing: list[tuple[str, int, Decimal, Decimal, int, Decimal, int]] = []
    for row in rows:
        parsed = _parse_day_row(row)
        if parsed is None:
            return False, 0, None
        if parsed[1] <= now_ms < parsed[4]:
            containing.append(parsed)
    lock = conn.execute(
        """
        SELECT locked, locked_day_id, reenable_baseline_ms
        FROM assist_quick_streak_lock
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchone()
    baseline = 0
    locked = False
    locked_day_id = ""
    if lock is not None:
        baseline = int(lock["reenable_baseline_ms"] or 0)
        if baseline < 0 or baseline > now_ms:
            raise ValueError("baseline")
        locked = int(lock["locked"] or 0) == 1
        locked_day_id = str(lock["locked_day_id"] or "")
    if len(containing) != 1:
        return False, baseline, None
    parsed = containing[0]
    if now_ms < parsed[6]:
        return False, baseline, None
    lock_on = locked and locked_day_id == parsed[0]
    return lock_on, baseline, parsed


def _manual_open_risk(
    conn: sqlite3.Connection,
    open_intent_ids: set[str],
) -> tuple[Decimal, dict[str, Decimal]]:
    return _add_manual_risk(
        conn, Decimal("0"), {"long": Decimal("0"), "short": Decimal("0")}, open_intent_ids
    )


def _open_risk(
    conn: sqlite3.Connection,
    book: _BookView,
) -> tuple[Decimal, dict[str, Decimal]]:
    total = Decimal("0")
    same = {"long": Decimal("0"), "short": Decimal("0")}
    for intent_id, risk in book.reserved.items():
        total += risk
        side = book.reserved_side.get(intent_id, "")
        if side in same:
            same[side] += risk
    return _add_manual_risk(conn, total, same, set(book.intent_ids))


def _registration_exec_ids(conn: sqlite3.Connection) -> dict[str, str]:
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(assist_quick_registration)")}
    if "exec_intent_id" not in columns:
        return {}
    found: dict[str, str] = {}
    for row in conn.execute(
        """
        SELECT id, exec_intent_id FROM assist_quick_registration
        WHERE exec_intent_id IS NOT NULL AND TRIM(exec_intent_id) != ''
        """
    ):
        found[str(row[0])] = str(row[1])
    return found


def _add_manual_risk(
    conn: sqlite3.Connection,
    total: Decimal,
    same: dict[str, Decimal],
    open_intent_ids: set[str],
) -> tuple[Decimal, dict[str, Decimal]]:
    linked: set[str] = set()
    exec_ids = _registration_exec_ids(conn)
    trades = conn.execute(
        """
        SELECT registration_id, symbol, side, risk_usdt
        FROM assist_quick_trade
        WHERE status='open'
        """
    ).fetchall()
    for row in trades:
        registration_id = str(row[0] or "")
        if registration_id:
            linked.add(registration_id)
        exec_id = exec_ids.get(registration_id, "")
        if exec_id and exec_id in open_intent_ids:
            continue
        if row[3] is None:
            raise ValueError("trade_risk")
        risk = Decimal(str(row[3]))
        if not risk.is_finite() or risk < 0:
            raise ValueError("trade_risk")
        total += risk
        side = str(row[2] or "").lower()
        if side in same:
            same[side] += risk
    regs = conn.execute(
        """
        SELECT id, symbol, planned_entry, planned_stop, qty, side
        FROM assist_quick_registration
        WHERE status='open'
        """
    ).fetchall()
    for row in regs:
        registration_id = str(row[0])
        if registration_id in linked:
            continue
        exec_id = exec_ids.get(registration_id, "")
        if exec_id and exec_id in open_intent_ids:
            continue
        if row[2] is None or row[3] is None or row[4] is None:
            raise ValueError("registration_risk")
        risk = abs(Decimal(str(row[2])) - Decimal(str(row[3]))) * Decimal(str(row[4]))
        if not risk.is_finite() or risk < 0:
            raise ValueError("registration_risk")
        total += risk
        side = str(row[5] or "").lower()
        if side in same:
            same[side] += risk
    return total, same
