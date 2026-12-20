"""Read-only Bot Quick ledger projection for review and preview.

SELECT only. This module does not import ``quick_live``, does not call
``open_db``, and never inserts a day row or a streak lock.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from jarvise.quick_projection import OPEN_DISPATCH_SQL, OPEN_INTENT_STATES

BANGKOK = ZoneInfo("Asia/Bangkok")
_ENTRY_LEGS = frozenset({"entry", "limit"})
_REDUCING_LEGS = frozenset({"sl", "tp1", "tp2", "close", "trim"})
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
)
_DAY_RESET_DEFAULT = "00:00"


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


def selected_venue() -> str:
    raw = (os.environ.get("JARVISE_ASSIST_EXECUTE") or "off").strip().lower()
    if raw == "testnet":
        return "demo"
    if raw == "live":
        return "live"
    return "paper"


def load_bot_ledger(conn: sqlite3.Connection, *, now_ms: int) -> BotLedger:
    """Committed Bot book, closes, day loss, and lock for the selected account."""
    missing = [name for name in _REQUIRED if not _table_exists(conn, name)]
    if missing:
        return BotLedger(False, "tables_missing")
    venue = selected_venue()
    try:
        account = conn.execute(
            "SELECT account_fp FROM assist_quick_account WHERE venue=?",
            (venue,),
        ).fetchone()
    except sqlite3.Error:
        return BotLedger(False, "account_read")
    if account is None or not str(account[0] or "").strip():
        return BotLedger(False, "account_missing", venue=venue)
    account_fp = str(account[0])
    try:
        book = _book(conn, venue, account_fp)
        lock_on, baseline, day = _lock_and_day(conn, venue, account_fp, now_ms)
        if day is None:
            return BotLedger(False, "day_record", venue=venue, account_fp=account_fp)
        closed, day_loss = _outcomes(
            conn,
            venue,
            account_fp,
            now_ms,
            day_start_ms=day[1],
            day_end_ms=day[4],
        )
        held = book["rows"]
        if not isinstance(held, list):
            raise TypeError("book")
        open_risk, same_risk = _open_risk(conn, venue, account_fp, {symbol for symbol, _side in held})
    except (sqlite3.Error, InvalidOperation, ValueError, TypeError):
        return BotLedger(False, "ledger_unreadable", venue=venue, account_fp=account_fp)
    day_id, day_start, equity, unit, _day_end = day
    return BotLedger(
        True,
        "",
        venue=venue,
        account_fp=account_fp,
        count=int(book["count"]) if isinstance(book["count"], int) else 0,
        rows=tuple(book["rows"]) if isinstance(book["rows"], list) else (),
        same_side=tuple(book["same_side"].items()) if isinstance(book["same_side"], dict) else (),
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
    )


def day_cap_blocks(
    loss_usdt: Decimal,
    open_exposure_usdt: Decimal,
    proposed_usdt: Decimal,
    unit_usdt: Decimal,
    equity_usdt: Decimal,
    cap_r: Decimal,
    cap_pct: Decimal,
    tol_pct: Decimal,
) -> bool:
    """Strict ``>`` of the tighter enabled USDT leg. ``0`` turns a leg off."""
    if min(loss_usdt, open_exposure_usdt, proposed_usdt, tol_pct, cap_r, cap_pct) < 0:
        raise ValueError("day_cap")
    legs: list[Decimal] = []
    if cap_r > 0:
        if not unit_usdt.is_finite() or unit_usdt <= 0:
            raise ValueError("unit_usdt")
        legs.append(cap_r * unit_usdt)
    if cap_pct > 0:
        if not equity_usdt.is_finite() or equity_usdt <= 0:
            raise ValueError("equity_usdt")
        legs.append(equity_usdt * cap_pct / Decimal("100"))
    if not legs:
        return False
    if not unit_usdt.is_finite() or unit_usdt <= 0:
        raise ValueError("unit_usdt")
    room = min(legs) * (Decimal("1") + tol_pct / Decimal("100"))
    return loss_usdt + open_exposure_usdt + proposed_usdt > room


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _inert_text(conn: sqlite3.Connection, key: str) -> str | None:
    if not _table_exists(conn, "assist_quick_inert_setting"):
        return None
    row = conn.execute("SELECT value FROM assist_quick_inert_setting WHERE key=?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _book(
    conn: sqlite3.Connection, venue: str, account_fp: str
) -> dict[str, int | list[tuple[str, str]] | dict[str, int]]:
    intents = conn.execute(
        f"""
        SELECT i.intent_id, i.symbol, p.side
        FROM assist_quick_intent i
        LEFT JOIN assist_quick_intent_plan p ON p.intent_id = i.intent_id
        WHERE i.venue=? AND i.account_fp=? AND i.state IN ({",".join("?" for _ in OPEN_INTENT_STATES)})
        """,
        (venue, account_fp, *tuple(sorted(OPEN_INTENT_STATES))),
    ).fetchall()
    attempts = conn.execute(
        f"""
        SELECT a.intent_id, a.symbol, p.side
        FROM assist_quick_attempt a
        LEFT JOIN assist_quick_intent_plan p ON p.intent_id = a.intent_id
        WHERE a.venue=? AND a.account_fp=? AND ({OPEN_DISPATCH_SQL}) AND a.leg IN ('entry', 'limit')
        """,
        (venue, account_fp),
    ).fetchall()
    seen: set[str] = set()
    rows: list[tuple[str, str]] = []
    same = {"long": 0, "short": 0}
    for row in list(intents) + list(attempts):
        intent_id = str(row[0])
        if intent_id in seen:
            continue
        if row[2] is None:
            raise ValueError("open_plan")
        seen.add(intent_id)
        symbol = str(row[1]).upper()
        side = str(row[2] or "").lower()
        if side in same:
            same[side] += 1
        rows.append((symbol, side))
    return {"count": len(seen), "rows": rows, "same_side": same}


def _window(now_ms: int, reset_hhmm: str) -> tuple[str, int, int]:
    try:
        hour = int(reset_hhmm[:2])
        minute = int(reset_hhmm[3:5])
        if reset_hhmm[2] != ":" or not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("reset")
    except (TypeError, ValueError, IndexError) as exc:
        raise ValueError("reset") from exc
    local = datetime.fromtimestamp(now_ms / 1000, tz=BANGKOK)
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local < start:
        start = start - timedelta(days=1)
    end = start + timedelta(days=1)
    day_id = f"{start.strftime('%Y-%m-%d')}@{hour:02d}{minute:02d}"
    return day_id, int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _outcomes(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
    *,
    day_start_ms: int,
    day_end_ms: int,
) -> tuple[list[tuple[int, Decimal]], Decimal]:
    intents = conn.execute(
        """
        SELECT intent_id FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND state='FLAT'
        """,
        (venue, account_fp),
    ).fetchall()
    plans = {
        str(row[0]): row
        for row in conn.execute(
            """
            SELECT intent_id, planned_risk_u, unit_usdt, symbol, created_at_ms
            FROM assist_quick_intent_plan
            WHERE venue=? AND account_fp=?
            """,
            (venue, account_fp),
        ).fetchall()
    }
    fills = conn.execute(
        """
        SELECT intent_id, leg, realized_pnl, commission, commission_asset, event_ts_ms, symbol
        FROM assist_quick_fill
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchall()
    by_intent: dict[str, list[sqlite3.Row]] = {}
    for fill in fills:
        if fill["intent_id"] is None:
            continue
        by_intent.setdefault(str(fill["intent_id"]), []).append(fill)
    funding = conn.execute(
        """
        SELECT symbol, amount, exchange_event_ts_ms
        FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND resource='risk'
          AND source='income' AND entry_kind='realised'
        """,
        (venue, account_fp),
    ).fetchall()
    closed: list[tuple[int, Decimal]] = []
    day_loss = Decimal("0")
    for fill in fills:
        if fill["intent_id"] is None or fill["leg"] is None:
            continue
        when = int(fill["event_ts_ms"])
        if day_start_ms <= when < day_end_ms:
            piece = _fill_net(fill)
            if piece < 0:
                day_loss += -piece
    for row in funding:
        amount = Decimal(str(row["amount"]))
        if not amount.is_finite():
            raise ValueError("funding")
        when = int(row["exchange_event_ts_ms"])
        if amount < 0 and day_start_ms <= when < day_end_ms:
            day_loss += -amount
    for row in intents:
        intent_id = str(row[0])
        plan = plans.get(intent_id)
        if plan is None:
            raise ValueError("closed_plan")
        planned = Decimal(str(plan[1])) * Decimal(str(plan[2]))
        if not planned.is_finite() or planned <= 0:
            raise ValueError("closed_plan")
        net = Decimal("0")
        exits: list[int] = []
        entries: list[int] = []
        saw_entry = False
        symbol = str(plan[3]).upper()
        for fill in by_intent.get(intent_id, []):
            if fill["leg"] is None:
                continue
            piece = _fill_net(fill)
            net += piece
            leg = str(fill["leg"])
            when = int(fill["event_ts_ms"])
            if leg in _ENTRY_LEGS:
                saw_entry = True
                entries.append(when)
            if leg in _REDUCING_LEGS:
                exits.append(when)
        if saw_entry and not exits:
            raise ValueError("fill_evidence_missing")
        if not exits:
            continue
        closed_ms = max(exits)
        opened_ms = min(entries) if entries else closed_ms
        for fund in funding:
            if str(fund["symbol"]).upper() != symbol:
                continue
            when = int(fund["exchange_event_ts_ms"])
            if opened_ms <= when <= closed_ms:
                amount = Decimal(str(fund["amount"]))
                if not amount.is_finite():
                    raise ValueError("funding")
                net += amount
        if closed_ms > now_ms:
            continue
        closed.append((closed_ms, net / planned))
    return closed, day_loss


def _fill_net(fill: sqlite3.Row) -> Decimal:
    pnl = Decimal(str(fill["realized_pnl"] or "0"))
    fee = abs(Decimal(str(fill["commission"] or "0")))
    asset = str(fill["commission_asset"] or "").strip().upper()
    if fee != 0 and asset not in {"", "USDT", "USDC", "BUSD", "FDUSD"}:
        raise ValueError("fee")
    if not pnl.is_finite():
        raise ValueError("pnl")
    return pnl - fee


def _lock_and_day(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
) -> tuple[bool, int, tuple[str, int, Decimal, Decimal, int] | None]:
    reset = _inert_text(conn, "quick_day_reset_time") or _DAY_RESET_DEFAULT
    day_id, start_ms, end_ms = _window(now_ms, reset)
    row = conn.execute(
        """
        SELECT day_id, day_start_ms, day_end_ms, reset_hhmm, day_start_equity, u
        FROM assist_quick_day_record
        WHERE venue=? AND account_fp=? AND day_id=?
        """,
        (venue, account_fp, day_id),
    ).fetchone()
    if row is None:
        return False, 0, None
    stored_start = int(row["day_start_ms"])
    stored_end = int(row["day_end_ms"])
    if stored_start != start_ms or stored_end != end_ms or not (stored_start <= now_ms < stored_end):
        return False, 0, None
    equity = Decimal(str(row["day_start_equity"]))
    unit = Decimal(str(row["u"]))
    if not equity.is_finite() or not unit.is_finite():
        raise ValueError("day_record")
    lock = conn.execute(
        """
        SELECT locked, locked_day_id, reenable_baseline_ms
        FROM assist_quick_streak_lock
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchone()
    baseline = 0
    lock_on = False
    if lock is not None:
        baseline = int(lock["reenable_baseline_ms"] or 0)
        if baseline < 0 or baseline > now_ms:
            raise ValueError("baseline")
        lock_on = int(lock["locked"] or 0) == 1 and str(lock["locked_day_id"] or "") == day_id
    return lock_on, baseline, (day_id, stored_start, equity, unit, stored_end)


def _open_risk(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    held_symbols: set[str],
) -> tuple[Decimal, dict[str, Decimal]]:
    total = Decimal("0")
    same = {"long": Decimal("0"), "short": Decimal("0")}
    rows = conn.execute(
        f"""
        SELECT p.planned_risk_u, p.unit_usdt, i.symbol, p.side
        FROM assist_quick_intent i
        JOIN assist_quick_intent_plan p ON p.intent_id = i.intent_id
        WHERE i.venue=? AND i.account_fp=? AND i.state IN ({",".join("?" for _ in OPEN_INTENT_STATES)})
        """,
        (venue, account_fp, *tuple(sorted(OPEN_INTENT_STATES))),
    ).fetchall()
    seen: set[str] = set()
    for row in rows:
        risk = Decimal(str(row[0])) * Decimal(str(row[1]))
        if not risk.is_finite() or risk < 0:
            raise ValueError("open_risk")
        total += risk
        side = str(row[3] or "").lower()
        if side in same:
            same[side] += risk
        seen.add(str(row[2]).upper())
    missing_plan = conn.execute(
        f"""
        SELECT i.intent_id
        FROM assist_quick_intent i
        LEFT JOIN assist_quick_intent_plan p ON p.intent_id = i.intent_id
        WHERE i.venue=? AND i.account_fp=? AND i.state IN ({",".join("?" for _ in OPEN_INTENT_STATES)})
          AND p.intent_id IS NULL
        """,
        (venue, account_fp, *tuple(sorted(OPEN_INTENT_STATES))),
    ).fetchall()
    if missing_plan:
        raise ValueError("open_plan")
    regs = conn.execute(
        """
        SELECT symbol, planned_entry, planned_stop, qty, side
        FROM assist_quick_registration
        WHERE status='open'
        """
    ).fetchall()
    for row in regs:
        symbol = str(row[0]).upper()
        if symbol in held_symbols or symbol in seen:
            continue
        risk = abs(Decimal(str(row[1])) - Decimal(str(row[2]))) * Decimal(str(row[3]))
        if not risk.is_finite() or risk < 0:
            raise ValueError("registration_risk")
        total += risk
        side = str(row[4] or "").lower()
        if side in same:
            same[side] += risk
    return total, same
