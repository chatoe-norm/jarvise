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

from jarvise.quick_projection import OPEN_DISPATCH_SQL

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
    "assist_quick_order_ref",
)
_DAY_RESET_DEFAULT = "00:00"
_CLOCK_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_PLAIN_DECIMAL = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
_HUNDRED = Decimal("100")
_FUNDING_DEFAULT = "open_window"
_QTY_EPS_DEFAULT = Decimal("0")
_CONTINUE_REASONS = frozenset({"account_missing", "day_record_missing", "venue_mismatch"})
_CLOSED_STATES = ("CLEANED", "FLAT")
_HOLD_STATES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED", "SETTLE_PENDING"})
_MAYBE_STATES = frozenset({"SENT", "ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD", "TERMINAL"})
_TTL_DEFAULT_S = 900
_TTL_MIN_S = 60
_TTL_MAX_S = 86_400
_MS_PER_S = 1000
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
    open_exposure_u: Decimal = Decimal("0")
    unresolved_symbols: frozenset[str] = frozenset()
    contradicted_symbols: frozenset[str] = frozenset()
    unresolved_scope: str = "account"
    quarantine_scope: str = "symbol"
    quarantine_mode: str = "derived"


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
    reserved: dict[str, Decimal]
    reserved_u: dict[str, Decimal]
    reserved_side: dict[str, str]
    unresolved_symbols: frozenset[str]
    contradicted_symbols: frozenset[str]
    unresolved_scope: str
    quarantine_scope: str
    quarantine_mode: str
    phases: dict[str, str]


@dataclass
class _Episode:
    complete: bool = False
    left: bool = False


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
        book = _book(conn, chosen, account_fp, now_ms)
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
        open_exposure_u=sum(book.reserved_u.values(), Decimal("0")),
        unresolved_symbols=book.unresolved_symbols,
        contradicted_symbols=book.contradicted_symbols,
        unresolved_scope=book.unresolved_scope,
        quarantine_scope=book.quarantine_scope,
        quarantine_mode=book.quarantine_mode,
    )


def day_cap_blocks_usdt(
    loss_usdt: Decimal,
    open_exposure_u: Decimal,
    proposed_u: Decimal,
    unit_usdt: Decimal,
    equity_usdt: Decimal,
    cap_r: Decimal,
    cap_pct: Decimal,
    tol_pct: Decimal,
) -> bool:
    """Refuse when ``loss + (exposure_u + proposed_u) × unit`` is strictly above room."""
    if min(loss_usdt, open_exposure_u, proposed_u, tol_pct, cap_r, cap_pct) < 0:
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
    return loss_usdt + (open_exposure_u + proposed_u) * unit_usdt > room


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _inert_text(conn: sqlite3.Connection, key: str) -> str | None:
    if not _table_exists(conn, "assist_quick_inert_setting"):
        return None
    row = conn.execute("SELECT value FROM assist_quick_inert_setting WHERE key=?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _ttl_s(conn: sqlite3.Connection) -> int:
    raw = _inert_text(conn, "quick_ledger_plan_no_attempt_ttl_s")
    if raw is None:
        return _TTL_DEFAULT_S
    text = raw.strip()
    if not text.isdigit():
        raise ValueError("plan_ttl")
    value = int(text)
    if value < _TTL_MIN_S or value > _TTL_MAX_S:
        raise ValueError("plan_ttl")
    return value


def _open_exposure_mode(conn: sqlite3.Connection) -> str:
    raw = _inert_text(conn, "quick_ledger_open_exposure")
    mode = "proportional" if raw is None else raw.strip()
    if mode not in {"proportional", "hold_planned"}:
        raise ValueError("open_exposure")
    return mode


def _qty(raw: object) -> Decimal:
    if raw is None:
        raise ValueError("qty")
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("qty") from exc
    if not value.is_finite():
        raise ValueError("qty")
    return abs(value)


def _maybe_sent(row: sqlite3.Row) -> bool:
    if str(row["leg"]) == "cancel" or str(row["state"]) == "ABORTED":
        return False
    if row["terminal_outcome"] == "REJECTED":
        return False
    if row["dispatch_signed_ts_ms"] is not None or int(row["planned_used"] or 0) != 0:
        return True
    return str(row["state"]) in _MAYBE_STATES


def _episodes(conn: sqlite3.Connection, venue: str) -> dict[str, _Episode]:
    rows = conn.execute(
        """
        SELECT intent_id, detail_json
        FROM assist_quick_event
        WHERE kind='generation_flat' AND (venue=? OR venue IS NULL)
        ORDER BY id
        """,
        (venue,),
    ).fetchall()
    found: dict[str, _Episode] = {}
    for row in rows:
        if row["intent_id"] is None:
            continue
        episode = found.setdefault(str(row["intent_id"]), _Episode())
        op = _event_detail(row["detail_json"]).get("op")
        if op in {None, "flat_seen"}:
            episode.complete = False
            episode.left = False
        elif op == "flat_left":
            episode.left = True
            episode.complete = False
        elif op == "losses_complete":
            episode.complete = True
            episode.left = False
    return found


def _settling(phase: str, intent_id: str, episodes: dict[str, _Episode]) -> bool:
    if phase != "FLAT":
        return False
    episode = episodes.get(intent_id)
    if episode is None:
        return True
    return not episode.complete or episode.left


def _enum_setting(conn: sqlite3.Connection, key: str, default: str, choices: frozenset[str]) -> str:
    raw = _inert_text(conn, key)
    if raw is None:
        return default
    text = raw.strip()
    if text not in choices:
        raise ValueError(key)
    return text


def _account_events(
    conn: sqlite3.Connection,
    venue: str,
    plan_ids: set[str],
    attempt_ids: set[str],
) -> list[sqlite3.Row]:
    events = conn.execute(
        """
        SELECT id, intent_id, attempt_id, symbol, kind, detail_json
        FROM assist_quick_event
        WHERE kind IN (
            'contradiction', 'quarantine_on', 'quarantine_off', 'owner_clear', 'external_settle'
        )
          AND (venue=? OR venue IS NULL)
        ORDER BY id
        """,
        (venue,),
    ).fetchall()
    return [
        event
        for event in events
        if (event["intent_id"] is not None and str(event["intent_id"]) in plan_ids)
        or (
            str(event["kind"]) == "owner_clear"
            and event["attempt_id"] is not None
            and str(event["attempt_id"]) in attempt_ids
        )
    ]


def _cleared_attempts(events: list[sqlite3.Row]) -> set[str]:
    cleared: set[str] = set()
    for event in events:
        if str(event["kind"]) != "owner_clear" or event["attempt_id"] is None:
            continue
        op = _event_detail(event["detail_json"]).get("op")
        if op in {None, "clear_unresolved"}:
            cleared.add(str(event["attempt_id"]))
    return cleared


def _quarantine_latch(events: list[sqlite3.Row]) -> dict[str, str]:
    latch: dict[str, str] = {}
    for event in events:
        kind = str(event["kind"])
        if kind in {"external_settle", "owner_clear", "contradiction"}:
            continue
        if event["intent_id"] is None:
            continue
        latch[str(event["intent_id"])] = kind
    return latch


def _active_ref_conflicts(
    attempts: list[sqlite3.Row],
    refs: list[sqlite3.Row],
    events: list[sqlite3.Row],
) -> set[str]:
    owners: dict[tuple[str, str, str], str] = {}
    canonical: set[str] = set()
    cleared_children: set[tuple[str, str]] = set()
    for event in events:
        if str(event["kind"]) != "owner_clear" or event["attempt_id"] is None:
            continue
        detail = _event_detail(event["detail_json"])
        exchange_id = detail.get("exchange_id")
        if detail.get("op") == "clear_algo_child" and type(exchange_id) is str:
            cleared_children.add((str(event["attempt_id"]), exchange_id))
    for ref in refs:
        owners[(str(ref["symbol"]), str(ref["kind"]), str(ref["exchange_id"]))] = str(ref["attempt_id"])
        if str(ref["role"]) in {"created", "adopted"}:
            canonical.add(str(ref["attempt_id"]))
    intent_of = {str(row["attempt_id"]): str(row["intent_id"]) for row in attempts}
    found: set[str] = set()
    for event in events:
        if str(event["kind"]) != "contradiction" or event["attempt_id"] is None:
            continue
        attempt_id = str(event["attempt_id"])
        detail = _event_detail(event["detail_json"])
        if detail.get("op") != "ref_conflict":
            continue
        kind = detail.get("kind")
        exchange_id = detail.get("exchange_id")
        role = detail.get("role")
        symbol = None if event["symbol"] is None else str(event["symbol"])
        if type(kind) is not str or type(exchange_id) is not str or symbol is None:
            continue
        owner = owners.get((symbol, kind, exchange_id))
        if role == "algo_child":
            if (attempt_id, exchange_id) in cleared_children:
                continue
            if owner is None or owner == attempt_id:
                continue
        elif attempt_id in canonical or owner is None or owner == attempt_id:
            continue
        intent = intent_of.get(attempt_id)
        if intent is None and event["intent_id"] is not None:
            intent = str(event["intent_id"])
        if intent is not None:
            found.add(intent)
    return found


def _exposure_floor(planned_risk: Decimal, planned_qty: Decimal, entry_cum: Decimal) -> Decimal:
    if entry_cum == 0 or planned_qty == 0:
        return planned_risk
    filled = planned_risk * entry_cum / planned_qty
    return planned_risk if planned_risk > filled else filled


def _book(conn: sqlite3.Connection, venue: str, account_fp: str, now_ms: int) -> _BookView:
    ttl_s = _ttl_s(conn)
    exposure_mode = _open_exposure_mode(conn)
    unresolved_scope = _enum_setting(
        conn, "quick_ledger_unresolved_scope", "account", frozenset({"account", "symbol"})
    )
    quarantine_mode = _enum_setting(
        conn, "quick_ledger_quarantine_mode", "derived", frozenset({"derived", "sticky"})
    )
    quarantine_scope = _enum_setting(
        conn, "quick_ledger_quarantine_scope", "symbol", frozenset({"symbol", "account"})
    )
    _mode, eps = _funding_settings(conn)
    plans = _plan_rows(conn, venue, account_fp)
    plan_ids = {str(plan["intent_id"]) for plan in plans}
    intent_state = {
        str(row["intent_id"]): str(row["state"])
        for row in conn.execute(
            "SELECT intent_id, state FROM assist_quick_intent WHERE venue=? AND account_fp=?",
            (venue, account_fp),
        )
    }
    attempts = conn.execute(
        """
        SELECT attempt_id, intent_id, symbol, leg, state, terminal_outcome, planned_used,
               dispatch_signed_ts_ms
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchall()
    refs = conn.execute(
        """
        SELECT attempt_id, intent_id, symbol, kind, exchange_id, role
        FROM assist_quick_order_ref
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchall()
    fills = _fills(conn, venue, account_fp)
    for fill in fills:
        _qty(fill["qty_signed"])
        if fill["intent_id"] is None:
            symbol = str(fill["symbol"])
            if any(str(plan["symbol"]) == symbol for plan in plans):
                raise ValueError("ownership")
        elif str(fill["intent_id"]) not in plan_ids:
            raise ValueError("ownership")
    for attempt in attempts:
        if str(attempt["intent_id"]) not in plan_ids and (
            str(attempt["leg"]) in _ENTRY_LEGS
            and (
                str(attempt["state"]) in {"UNKNOWN_HELD", "ACCEPTED_NOT_TERMINAL", "RECORDED", "SENT"}
                or (str(attempt["state"]) == "PLANNED" and int(attempt["planned_used"] or 0) == 1)
            )
        ):
            raise ValueError("open_plan")
    attempt_ids = {str(row["attempt_id"]) for row in attempts}
    events = _account_events(conn, venue, plan_ids, attempt_ids)
    cleared = _cleared_attempts(events)
    latch = _quarantine_latch(events)
    ref_conflicts = _active_ref_conflicts(list(attempts), list(refs), events)
    ref_attempts = {str(row["attempt_id"]) for row in refs}
    ref_intents = {str(row["intent_id"]) for row in refs}
    unresolved: set[str] = set()
    by_attempt: dict[str, list[sqlite3.Row]] = {}
    for attempt in attempts:
        by_attempt.setdefault(str(attempt["intent_id"]), []).append(attempt)
        attempt_id = str(attempt["attempt_id"])
        if _maybe_sent(attempt) and attempt_id not in ref_attempts and attempt_id not in cleared:
            unresolved.add(str(attempt["symbol"]).upper())
    by_fill: dict[str, list[sqlite3.Row]] = {}
    by_attempt_entry: dict[str, Decimal] = {}
    for fill in fills:
        if fill["leg"] is not None and fill["attempt_id"] is not None and str(fill["leg"]) in _ENTRY_LEGS:
            attempt_key = str(fill["attempt_id"])
            by_attempt_entry[attempt_key] = by_attempt_entry.get(attempt_key, Decimal("0")) + _qty(
                fill["qty_signed"]
            )
        if fill["intent_id"] is None:
            continue
        by_fill.setdefault(str(fill["intent_id"]), []).append(fill)
    settles = _funding_settles(conn, venue, plan_ids)
    episodes = _episodes(conn, venue)
    rows: list[tuple[str, str]] = []
    same = {"long": 0, "short": 0}
    reserved: dict[str, Decimal] = {}
    reserved_u: dict[str, Decimal] = {}
    reserved_side: dict[str, str] = {}
    directional_ids: list[str] = []
    contradicted_symbols: set[str] = set()
    phases: dict[str, str] = {}
    slots = 0
    for plan in plans:
        intent_id = str(plan["intent_id"])
        symbol = str(plan["symbol"]).upper()
        side = str(plan["side"] or "").lower()
        if side not in same:
            raise ValueError("open_plan")
        planned_qty = _qty(plan["planned_qty"])
        planned_risk = Decimal(str(plan["planned_risk_u"]))
        unit = Decimal(str(plan["unit_usdt"]))
        if planned_qty <= 0 or not planned_risk.is_finite() or planned_risk < 0:
            raise ValueError("open_plan")
        if not unit.is_finite() or unit <= 0:
            raise ValueError("open_risk")
        intent_fills = by_fill.get(intent_id, [])
        intent_attempts = by_attempt.get(intent_id, [])
        entry = Decimal("0")
        exit_qty = Decimal("0")
        for fill in intent_fills:
            if fill["leg"] is None:
                continue
            qty = _qty(fill["qty_signed"])
            leg = str(fill["leg"])
            if leg in _ENTRY_LEGS:
                entry += qty
            elif leg in _REDUCING_LEGS:
                exit_qty += qty
        latest = _latest_settle(settles.get(intent_id, ()))
        permanent = latest is not None
        settlement_bad = False
        external = False
        overfill = False
        if permanent:
            assert latest is not None
            open_qty = Decimal("0")
            settlement_bad = _settlement_contradicted(
                fills,
                symbol,
                intent_id,
                latest,
                int(plan["generation_start_trade_id"]),
            )
        else:
            open_qty = entry - exit_qty
            overfill = exit_qty > entry + eps
            external = _foreign_reducing_hit(plan, fills, eps)
        conflict = intent_id in ref_conflicts
        pending = any(
            _maybe_sent(row)
            and str(row["attempt_id"]) not in ref_attempts
            and str(row["attempt_id"]) not in cleared
            for row in intent_attempts
        )
        hold = intent_state.get(intent_id) in _HOLD_STATES or any(
            str(row["state"]) == "UNKNOWN_HELD" and str(row["attempt_id"]) not in cleared
            for row in intent_attempts
        )
        derived = overfill or conflict or external or settlement_bad
        latched = latch.get(intent_id) == "quarantine_on"
        contradicted = derived or latched if quarantine_mode == "sticky" else derived
        if contradicted:
            contradicted_symbols.add(symbol)
        untouched = not intent_attempts and intent_id not in ref_intents and intent_id not in by_fill
        entry_rows = [row for row in intent_attempts if str(row["leg"]) in _ENTRY_LEGS]
        entry_done = bool(entry_rows) and all(
            _row_done(row, cleared=cleared, by_attempt_entry=by_attempt_entry, eps=eps) for row in entry_rows
        )
        all_done = bool(intent_attempts) and all(
            _row_done(row, cleared=cleared, by_attempt_entry=by_attempt_entry, eps=eps)
            for row in intent_attempts
        )
        if permanent:
            phase = "FLAT"
        elif untouched:
            created = int(plan["created_at_ms"])
            expired = now_ms - created >= ttl_s * _MS_PER_S
            phase = "FLAT" if expired else "PLANNED"
        elif entry_done and open_qty > eps:
            phase = "OPEN"
        elif entry_done and open_qty <= eps and all_done:
            phase = "FLAT"
        else:
            phase = "WORKING"
        if not permanent and phase == "FLAT" and (pending or hold or contradicted):
            phase = "WORKING"
        overlay = pending or hold or contradicted
        if permanent and (pending or hold):
            held_risk = _exposure_floor(planned_risk, planned_qty, entry)
            held_slot = 0
        elif permanent or phase == "FLAT":
            held_risk = Decimal("0")
            held_slot = 0
        else:
            if overlay:
                held_risk = _exposure_floor(planned_risk, planned_qty, entry)
            elif phase == "OPEN" and exposure_mode == "proportional":
                held_risk = planned_risk * open_qty / planned_qty
            elif phase == "OPEN":
                held_risk = planned_risk
            elif entry == 0:
                held_risk = planned_risk
            else:
                held_risk = _exposure_floor(planned_risk, planned_qty, entry)
            held_slot = 1
        phases[intent_id] = phase
        settling = _settling(phase, intent_id, episodes)
        if held_risk > 0:
            reserved_usdt = held_risk * unit
            if not reserved_usdt.is_finite() or reserved_usdt < 0:
                raise ValueError("open_risk")
            if not held_risk.is_finite() or held_risk < 0:
                raise ValueError("open_risk")
            reserved[intent_id] = reserved_usdt
            reserved_u[intent_id] = held_risk
            reserved_side[intent_id] = side
        if held_slot > 0:
            slots += 1
            directional_ids.append(intent_id)
            same[side] += 1
            rows.append((symbol, side))
        elif settling:
            slots += 1
    return _BookView(
        count=slots,
        rows=rows,
        same_side=same,
        intent_ids=sorted(directional_ids),
        reserved=reserved,
        reserved_u=reserved_u,
        reserved_side=reserved_side,
        unresolved_symbols=frozenset(unresolved),
        contradicted_symbols=frozenset(contradicted_symbols),
        unresolved_scope=unresolved_scope,
        quarantine_scope=quarantine_scope,
        quarantine_mode=quarantine_mode,
        phases=phases,
    )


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
            SELECT intent_id, attempt_id, leg, realized_pnl, commission, commission_asset, asset_price,
                   event_ts_ms, symbol, qty_signed, trade_id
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
        if parsed is None:
            raise ValueError("settlement")
        rows.setdefault(str(event["intent_id"]), []).append(parsed)
    return {key: tuple(value) for key, value in rows.items()}


def _latest_settle(items: tuple[_Settle, ...]) -> _Settle | None:
    chosen: _Settle | None = None
    for item in items:
        if chosen is None or item.through_trade_id >= chosen.through_trade_id:
            chosen = item
    return chosen


def _row_done(
    row: sqlite3.Row,
    *,
    cleared: set[str],
    by_attempt_entry: dict[str, Decimal],
    eps: Decimal,
) -> bool:
    state = str(row["state"])
    attempt_id = str(row["attempt_id"])
    leg = str(row["leg"])
    owned_fill = by_attempt_entry.get(attempt_id, Decimal("0"))
    if state == "TERMINAL":
        return True
    if attempt_id in cleared and leg in _REDUCING_LEGS:
        return True
    if attempt_id in cleared and owned_fill <= eps:
        return True
    if state != "ABORTED":
        return False
    never_sent = (
        row["dispatch_signed_ts_ms"] is None and int(row["planned_used"] or 0) == 0 and owned_fill <= eps
    )
    if never_sent:
        return True
    if leg in _ENTRY_LEGS:
        return owned_fill <= eps
    return True


def _settlement_contradicted(
    fills: list[sqlite3.Row],
    symbol: str,
    intent_id: str,
    settle: _Settle,
    floor: int,
) -> bool:
    for fill in fills:
        if str(fill["symbol"]).upper() != symbol:
            continue
        trade_id = int(fill["trade_id"])
        if trade_id <= floor:
            continue
        if trade_id <= settle.through_trade_id and trade_id not in settle.known_trade_ids:
            return True
        if (
            trade_id > settle.through_trade_id
            and fill["intent_id"] is not None
            and str(fill["intent_id"]) == intent_id
        ):
            return True
    return False


def _foreign_reducing_hit(
    plan: sqlite3.Row,
    fills: list[sqlite3.Row],
    eps: Decimal,
) -> bool:
    start = int(plan["generation_start_trade_id"])
    symbol = str(plan["symbol"]).upper()
    intent_id = str(plan["intent_id"])
    sign = Decimal("1") if str(plan["side"]) == "long" else Decimal("-1")
    ordered = sorted(
        (fill for fill in fills if str(fill["symbol"]).upper() == symbol),
        key=lambda fill: (int(fill["event_ts_ms"]), int(fill["trade_id"])),
    )
    bot = Decimal("0")
    for fill in ordered:
        trade_id = int(fill["trade_id"])
        units = Decimal(str(fill["qty_signed"])) * sign
        owned = fill["intent_id"] is not None and str(fill["intent_id"]) == intent_id
        if owned:
            if fill["leg"] is not None:
                bot += units
            continue
        if trade_id <= start:
            continue
        if units > 0:
            continue
        if bot <= eps:
            continue
        if fill["intent_id"] is not None:
            return True
    return False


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
    phases = _book(conn, venue, account_fp, now_ms).phases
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
    seen: set[str] = set()
    for plan in plans:
        intent_id = str(plan["intent_id"])
        if phases.get(intent_id) != "FLAT" or intent_id in seen:
            continue
        seen.add(intent_id)
        planned = Decimal(str(plan["planned_risk_u"])) * Decimal(str(plan["unit_usdt"]))
        if not planned.is_finite() or planned <= 0:
            raise ValueError("closed_plan")
        net = Decimal("0")
        exits = []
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
        settled = _latest_settle(settles.get(intent_id, ())) is not None
        entry_qty, exit_qty = _leg_sums(intent_fills)
        if not settled and (entry_qty - exit_qty > eps or exit_qty - entry_qty > eps):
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
