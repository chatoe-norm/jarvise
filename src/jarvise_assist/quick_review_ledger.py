"""Read-only Bot Quick ledger projection for review and preview.

SELECT only. This module does not import ``quick_live``, does not call
``open_db``, and never inserts a day row or a streak lock.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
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
    "assist_quick_trade",
    "assist_quick_event",
)
_DAY_RESET_DEFAULT = "00:00"
_CLOCK_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_PLAIN_DECIMAL = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
_HUNDRED = Decimal("100")
_FUNDING_DEFAULT = "open_window"
_QTY_EPS_DEFAULT = Decimal("0")
_CONTINUE_REASONS = frozenset({"account_missing", "day_record_missing", "venue_mismatch"})
_CLOSED_STATES = ("CLEANED", "FLAT")
_USDT = "USDT"
_PEGGED = frozenset({"BNFCR", "USDC", "FDUSD", "BFUSD"})
_KEY_TAG = b"jvq-keyfp-v1"
_FP_HEX_LEN = 32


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


@dataclass(frozen=True)
class _Settle:
    through_trade_id: int
    boundary_ts_ms: int
    known_trade_ids: frozenset[int]


@dataclass(frozen=True)
class _BookView:
    count: int
    rows: list[tuple[str, str]]
    same_side: dict[str, int]
    intent_ids: list[str]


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
    """Copy of the ``jvq-keyfp-v1`` read-key fingerprint. The raw key is not retained."""
    if type(venue) is not str or type(api_key) is not str:
        raise TypeError("venue and api_key must be str")
    inner = hashlib.sha256(api_key.encode("utf-8")).digest()
    payload = bytearray(_KEY_TAG)
    payload.extend(b"\x00")
    payload.extend(venue.encode("utf-8"))
    payload.extend(b"\x00")
    payload.extend(inner)
    return hashlib.sha256(payload).hexdigest()[:_FP_HEX_LEN]


def _decimal_amount(raw: object, *, signed: bool) -> Decimal | None:
    if raw is None:
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    if not signed and value < 0:
        return None
    return value


def fee_signed(
    commission: Decimal,
    asset: str,
    asset_price: Decimal | None,
) -> tuple[Decimal, str | None]:
    """Canonical fee sign. Negative means a cost. Unpriced fees return an other tag."""
    fee = abs(commission)
    name = asset.strip().upper()
    if fee != 0 and name == "":
        return Decimal("0"), "fee"
    if name == _USDT or name in _PEGGED:
        return -fee, None
    if name and fee != 0:
        if asset_price is not None and asset_price > 0:
            return -(fee * asset_price), None
        return Decimal("0"), f"{name}:{fee}"
    return Decimal("0"), None


def net_trade_amount(
    realized_pnl: str,
    commission: str,
    commission_asset: str,
    asset_price: str | None = None,
) -> tuple[Decimal | None, str | None]:
    """``realizedPnl + fee_signed``. ``(None, other)`` when the fee cannot be priced."""
    pnl = _decimal_amount(realized_pnl, signed=True)
    fee = _decimal_amount(commission, signed=True)
    if pnl is None or fee is None:
        return None, "fee"
    price: Decimal | None = None
    if asset_price is not None:
        price = _decimal_amount(asset_price, signed=False)
        if price is None or price <= 0:
            price = None
    signed, other = fee_signed(fee, commission_asset, price)
    if other is not None:
        return None, other
    return pnl + signed, None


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
        book = _book(conn, chosen, account_fp)
        open_risk, same_risk = _open_risk(conn, chosen, account_fp, set(book.intent_ids))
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
            )
        closed, day_loss = _outcomes(
            conn,
            chosen,
            account_fp,
            now_ms,
            day_start_ms=day[1],
            day_end_ms=day[4],
        )
    except (sqlite3.Error, InvalidOperation, ValueError, TypeError):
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


def _book(conn: sqlite3.Connection, venue: str, account_fp: str) -> _BookView:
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
    return _BookView(count=len(seen), rows=rows, same_side=same, intent_ids=sorted(seen))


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
        day_id, start, end = _window(start_ms, clock)
    except ValueError:
        return None
    if start != start_ms or end <= start_ms:
        return None
    return day_id, end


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


def _window(now_ms: int, reset_hhmm: str) -> tuple[str, int, int]:
    clock = _parse_clock(reset_hhmm)
    if clock is None:
        raise ValueError("reset")
    hour = int(clock[:2])
    minute = int(clock[3:5])
    local = datetime.fromtimestamp(now_ms / 1000, tz=BANGKOK)
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local < start:
        start = start - timedelta(days=1)
    end = start + timedelta(days=1)
    day_id = f"{start.strftime('%Y-%m-%d')}@{hour:02d}{minute:02d}"
    return day_id, int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _plan_rows(conn: sqlite3.Connection, venue: str, account_fp: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT intent_id, symbol, side, planned_qty, planned_risk_u, planned_margin,
                   planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms
            FROM assist_quick_intent_plan
            WHERE venue=? AND account_fp=?
            ORDER BY created_at_ms, intent_id
            """,
            (venue, account_fp),
        ).fetchall()
    )


def _fills(conn: sqlite3.Connection, venue: str, account_fp: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT intent_id, leg, realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
                   symbol, qty_signed, trade_id
            FROM assist_quick_fill
            WHERE venue=? AND account_fp=?
            ORDER BY event_ts_ms, trade_id
            """,
            (venue, account_fp),
        ).fetchall()
    )


def _funding_settings(conn: sqlite3.Connection) -> tuple[str, Decimal]:
    raw_mode = _inert_text(conn, "quick_ledger_funding_attribution")
    mode = _FUNDING_DEFAULT if raw_mode is None else raw_mode.strip()
    if mode not in {"open_window", "symbol_all"}:
        raise ValueError("funding_attribution")
    raw_eps = _inert_text(conn, "quick_ledger_qty_epsilon")
    eps = _QTY_EPS_DEFAULT if raw_eps is None else Decimal(raw_eps)
    if not eps.is_finite() or eps < 0:
        raise ValueError("qty_epsilon")
    return mode, eps


def _event_detail(raw: object) -> dict[str, object]:
    if raw is None:
        return {}
    try:
        detail = json.loads(str(raw))
    except json.JSONDecodeError:
        return {}
    if type(detail) is not dict:
        return {}
    return detail


def _known_trade_ids(raw: object) -> frozenset[int] | None:
    if type(raw) is not list:
        return None
    found: list[int] = []
    for item in raw:
        if type(item) is not int:
            return None
        found.append(item)
    return frozenset(found)


def _parse_settle(event: sqlite3.Row) -> _Settle | None:
    detail = _event_detail(event["detail_json"])
    through = detail.get("through_trade_id")
    boundary = detail.get("boundary_ts_ms")
    if type(through) is not int or type(boundary) is not int:
        return None
    known = _known_trade_ids(detail.get("known_trade_ids"))
    if known is None:
        known = frozenset()
    return _Settle(through, boundary, known)


def _funding_settles(
    conn: sqlite3.Connection,
    venue: str,
    plan_ids: set[str],
) -> dict[str, tuple[_Settle, ...]]:
    events = conn.execute(
        """
        SELECT id, intent_id, attempt_id, symbol, kind, detail_json
        FROM assist_quick_event
        WHERE kind='external_settle' AND (venue=? OR venue IS NULL)
        ORDER BY id
        """,
        (venue,),
    ).fetchall()
    rows: dict[str, list[_Settle]] = {}
    for event in events:
        if event["intent_id"] is None or str(event["intent_id"]) not in plan_ids:
            continue
        parsed = _parse_settle(event)
        if parsed is not None:
            rows.setdefault(str(event["intent_id"]), []).append(parsed)
    return {key: tuple(value) for key, value in rows.items()}


def _latest_settle(items: tuple[_Settle, ...]) -> _Settle | None:
    chosen: _Settle | None = None
    for item in items:
        if chosen is None or item.through_trade_id >= chosen.through_trade_id:
            chosen = item
    return chosen


def _leg_sums(fills: list[sqlite3.Row], *, ts: int | None = None) -> tuple[Decimal, Decimal]:
    entry = Decimal("0")
    exit_qty = Decimal("0")
    for fill in fills:
        if fill["leg"] is None:
            continue
        when = int(fill["event_ts_ms"])
        leg = str(fill["leg"])
        if ts is not None and (when > ts or (when == ts and leg in _REDUCING_LEGS)):
            continue
        qty = abs(Decimal(str(fill["qty_signed"])))
        if leg in _ENTRY_LEGS:
            entry += qty
        elif leg in _REDUCING_LEGS:
            exit_qty += qty
    return entry, exit_qty


def _open_at(
    fills: list[sqlite3.Row],
    ts: int,
    eps: Decimal,
    settles: tuple[_Settle, ...] = (),
) -> bool:
    latest = _latest_settle(settles)
    if latest is not None and ts > latest.boundary_ts_ms:
        return False
    if latest is not None and ts == latest.boundary_ts_ms:
        on_exit = any(
            fill["leg"] is not None and int(fill["event_ts_ms"]) == ts and str(fill["leg"]) in _REDUCING_LEGS
            for fill in fills
        )
        if not on_exit:
            return False
    entry, exit_qty = _leg_sums(fills, ts=ts)
    return entry - exit_qty > eps


def _funding_attributions(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    plans: list[sqlite3.Row],
    fills: list[sqlite3.Row],
    settles: dict[str, tuple[_Settle, ...]],
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[tuple[str, Decimal, int], ...]:
    mode, eps = _funding_settings(conn)
    by_intent: dict[str, list[sqlite3.Row]] = {}
    for fill in fills:
        if fill["intent_id"] is None:
            continue
        by_intent.setdefault(str(fill["intent_id"]), []).append(fill)
    rows = conn.execute(
        """
        SELECT symbol, amount, exchange_event_ts_ms
        FROM assist_quick_ledger_entry
        WHERE venue=? AND account_fp=? AND resource='risk'
          AND source='income' AND entry_kind='realised'
        """,
        (venue, account_fp),
    ).fetchall()
    found: list[tuple[str, Decimal, int]] = []
    for row in rows:
        amount = Decimal(str(row["amount"]))
        if not amount.is_finite():
            raise ValueError("funding")
        symbol = str(row["symbol"])
        when = int(row["exchange_event_ts_ms"])
        if start_ms is not None and when < start_ms:
            continue
        if end_ms is not None and when >= end_ms:
            continue
        owned = [plan for plan in plans if str(plan["symbol"]) == symbol]
        if not owned:
            continue
        earliest = min(int(plan["created_at_ms"]) for plan in owned)
        if when < earliest:
            continue
        if mode == "symbol_all":
            host = min(owned, key=lambda plan: (int(plan["created_at_ms"]), str(plan["intent_id"])))
            found.append((str(host["intent_id"]), amount, when))
            continue
        for plan in owned:
            intent_id = str(plan["intent_id"])
            if _open_at(
                by_intent.get(intent_id, []),
                when,
                eps,
                settles.get(intent_id, ()),
            ):
                found.append((intent_id, amount, when))
                break
    return tuple(found)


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
        f"""
        SELECT intent_id FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND state IN ({",".join("?" for _ in _CLOSED_STATES)})
        """,
        (venue, account_fp, *_CLOSED_STATES),
    ).fetchall()
    unresolved = {
        str(row[0])
        for row in conn.execute(
            f"""
            SELECT DISTINCT intent_id FROM assist_quick_attempt
            WHERE venue=? AND account_fp=? AND ({OPEN_DISPATCH_SQL})
            """,
            (venue, account_fp),
        ).fetchall()
        if row[0] is not None
    }
    _mode, eps = _funding_settings(conn)
    plans = _plan_rows(conn, venue, account_fp)
    plan_by_id = {str(row["intent_id"]): row for row in plans}
    fills = _fills(conn, venue, account_fp)
    by_intent: dict[str, list[sqlite3.Row]] = {}
    for fill in fills:
        if fill["intent_id"] is None:
            continue
        by_intent.setdefault(str(fill["intent_id"]), []).append(fill)
    settles = _funding_settles(conn, venue, {str(plan["intent_id"]) for plan in plans})
    funding = _funding_attributions(conn, venue, account_fp, plans, fills, settles)
    by_funding: dict[str, list[tuple[Decimal, int]]] = {}
    for intent_id, amount, when in funding:
        by_funding.setdefault(intent_id, []).append((amount, when))
    closed: list[tuple[int, Decimal]] = []
    day_loss = Decimal("0")
    for fill in fills:
        if fill["intent_id"] is None or fill["leg"] is None:
            continue
        when = int(fill["event_ts_ms"])
        if day_start_ms <= when < day_end_ms:
            piece = _fill_net(fill)
            if piece is None:
                raise ValueError("fee")
            if piece < 0:
                day_loss += -piece
    day_funding = _funding_attributions(
        conn,
        venue,
        account_fp,
        plans,
        fills,
        settles,
        start_ms=day_start_ms,
        end_ms=day_end_ms,
    )
    for _intent_id, amount, _when in day_funding:
        if amount < 0:
            day_loss += -amount
    for row in intents:
        intent_id = str(row[0])
        if intent_id in unresolved:
            raise ValueError("unresolved_close")
        plan = plan_by_id.get(intent_id)
        if plan is None:
            raise ValueError("closed_plan")
        planned = Decimal(str(plan["planned_risk_u"])) * Decimal(str(plan["unit_usdt"]))
        if not planned.is_finite() or planned <= 0:
            raise ValueError("closed_plan")
        net = Decimal("0")
        exits: list[int] = []
        saw_entry = False
        intent_fills = by_intent.get(intent_id, [])
        for fill in intent_fills:
            if fill["leg"] is None:
                continue
            piece = _fill_net(fill)
            if piece is None:
                raise ValueError("fee")
            net += piece
            leg = str(fill["leg"])
            when = int(fill["event_ts_ms"])
            if leg in _ENTRY_LEGS:
                saw_entry = True
            if leg in _REDUCING_LEGS:
                exits.append(when)
        for amount, when in by_funding.get(intent_id, []):
            if when > now_ms:
                continue
            net += amount
        if saw_entry and not exits:
            raise ValueError("fill_evidence_missing")
        if not exits:
            continue
        if not saw_entry:
            raise ValueError("contradictory_close")
        entry_qty, exit_qty = _leg_sums(intent_fills)
        if entry_qty - exit_qty > eps or exit_qty - entry_qty > eps:
            raise ValueError("contradictory_close")
        closed_ms = max(exits)
        if closed_ms > now_ms:
            continue
        closed.append((closed_ms, net / planned))
    return closed, day_loss


def _fill_net(fill: sqlite3.Row) -> Decimal | None:
    amount, other = net_trade_amount(
        str(fill["realized_pnl"] or "0"),
        str(fill["commission"] or "0"),
        str(fill["commission_asset"] or ""),
        None if fill["asset_price"] is None else str(fill["asset_price"]),
    )
    if other is not None or amount is None:
        return None
    return amount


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
    venue: str,
    account_fp: str,
    open_intent_ids: set[str],
) -> tuple[Decimal, dict[str, Decimal]]:
    total = Decimal("0")
    same = {"long": Decimal("0"), "short": Decimal("0")}
    seen_intents: set[str] = set(open_intent_ids)
    if open_intent_ids:
        ordered = tuple(sorted(open_intent_ids))
        rows = conn.execute(
            f"""
            SELECT intent_id, planned_risk_u, unit_usdt, side
            FROM assist_quick_intent_plan
            WHERE venue=? AND account_fp=? AND intent_id IN ({",".join("?" for _ in ordered)})
            """,
            (venue, account_fp, *ordered),
        ).fetchall()
        found = {str(row[0]) for row in rows}
        if found != set(open_intent_ids):
            raise ValueError("open_plan")
        for row in rows:
            risk = Decimal(str(row[1])) * Decimal(str(row[2]))
            if not risk.is_finite() or risk < 0:
                raise ValueError("open_risk")
            total += risk
            side = str(row[3] or "").lower()
            if side in same:
                same[side] += risk
    return _add_manual_risk(conn, total, same, seen_intents)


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
