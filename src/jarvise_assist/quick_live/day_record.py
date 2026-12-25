"""Bot-Quick day record, streak lock, and the admission policy adapter.

Decimals only. This module does not call the network. The equity figure is
the one the admission already read: USDT wallet balance plus unrealised PnL.
``U = day_start_equity × risk_pct_frozen / 100``, frozen on the first
admission attempt of the day that has a valid policy and a positive equity.
A later change of ``quick_risk_pct`` or ``quick_day_reset_time`` applies on
the next day record. The open record keeps its window, its equity, and its U.

``Proposal.u`` must equal that frozen U. The sizing basis
``min(live equity, day_start_equity)`` is the caller's quantity limit, not a
second unit. A smaller live-equity unit is ``u_mismatch`` as well. Planned
risk above 1 U stays the caller's number (D12); the day cap is what limits it.

The day-loss sum is ``ledger.day_gross_loss_usdt``: signed fee and funding
segments whose exchange event time is in ``[day_start_ms, day_end_ms)``.
Profits do not reduce it. Open exposure stays the ledger's planned-risk
figure in each plan's own stored U (D12). It is not recomputed when the day
rolls. Hand Quick rows are not read.

A loss streak that reaches ``quick_max_consec_losses`` writes a lock for
that window. The stored day id is the calendar date of the start plus the
reset clock (``YYYY-MM-DD@HHMM``), so a later reset time cannot reuse an
expired row. A later win does not clear the lock. The lock applies only to
the window it was written for: the next window's count starts over.
Owner re-enable clears the lock and stamps ``reenable_baseline_ms`` from the
``now_ms`` the caller passes. It does not touch the day record or the day cap.
A baseline after ``now_ms`` is ``policy_invalid``, so the stamp and the
admission clock have to be the same reading.

The decide savepoint rolls the plan back on a refusal. The day record and
the lock are staged here and written by ``persist_policy_writes`` after that
rollback, still inside the outer ``BEGIN IMMEDIATE``, so a refusal keeps them.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext

from jarvise_assist.quick_live.policy import (
    POLICY_DECIMAL_PREC,
    PolicyInput,
    day_cap_blocks_usdt,
    day_window,
    evaluate,
    load_policy_settings,
    max_consecutive_losses,
    streak_locked,
    validate_invariants,
)
from jarvise_assist.quick_live.repo import inert_overrides
from jarvise_assist.quick_live.settings_inert import parse_clock_text

logger = logging.getLogger(__name__)

_MONEY = Context(prec=POLICY_DECIMAL_PREC)
_HUNDRED = Decimal(100)
# Optional sign, digits, optional fraction. ``.5`` is included. Scientific
# notation is not a documented stored form, so ``1e2`` is refused.
_PLAIN_DECIMAL = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
_VENUES = frozenset({"demo", "live", "paper"})
_LOCK_ACTORS = frozenset({"ledger", "owner"})
EQUITY_UNAVAILABLE = "equity_unavailable"
U_MISMATCH = "u_mismatch"


@dataclass
class PolicyWrites:
    """Rows to insert after the decide savepoint rolls back or releases."""

    day: tuple[object, ...] | None = None
    lock: tuple[object, ...] | None = None


@dataclass(frozen=True)
class DayRecord:
    """One frozen day. ``u`` is the unit the proposal must match."""

    day_id: str
    day_start_ms: int
    day_end_ms: int
    reset_hhmm: str
    day_start_equity: Decimal
    risk_pct_frozen: Decimal
    u: Decimal
    frozen_at_ms: int


@dataclass(frozen=True)
class StreakState:
    """Missing row is unlocked with baseline 0. A bad row is not this."""

    locked: bool
    locked_day_id: str | None
    reenable_baseline_ms: int
    set_by: str
    locked_at_ms: int | None = None


def read_admission_equity(reader: object) -> Decimal | None:
    """Wallet plus unrealised PnL. ``None`` means do not freeze a number.

    Wallet is the USDT balance, not available balance. Unrealised is the
    cached sum from the admission's account-wide position read. A missing
    method, a non-decimal, a non-finite value, or a total at or below zero
    is a failed read.
    """
    try:
        wallet = _wallet_usdt(reader)
        upnl = _unrealized_usdt(reader)
    except Exception as exc:
        logger.warning("quick_equity_unavailable exc=%s", type(exc).__name__)
        return None
    if wallet is None or upnl is None:
        return None
    with localcontext(_MONEY):
        total = wallet + upnl
    if not total.is_finite() or total <= 0:
        return None
    return total


def planned_day_unit(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    equity: Decimal,
) -> tuple[Decimal, Decimal] | None:
    """Stored day U and day-start equity, or the U this equity would freeze.

    Does not insert a day row. ``None`` when the policy or equity cannot
    produce a unit. Reuses ``_unit`` and the stored day-row parser.
    """
    if type(now_ms) is not int or now_ms < 0:
        return None
    if type(equity) is not Decimal or not equity.is_finite() or equity <= 0:
        return None
    risk = _strict_setting(conn, "quick_risk_pct", missing_default=False)
    if risk is None:
        return None
    try:
        policy = load_policy_settings(inert_overrides(conn))
    except Exception:
        return None
    if not policy.day_reset_time:
        return None
    rows = conn.execute(
        """
        SELECT day_id, day_start_ms, day_end_ms, reset_hhmm, day_start_equity,
               risk_pct_frozen, u, frozen_at_ms
        FROM assist_quick_day_record
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchall()
    containing: list[DayRecord] = []
    for row in rows:
        parsed = _parse_day_row(row)
        if parsed is None:
            return None
        if parsed.day_start_ms <= now_ms < parsed.day_end_ms:
            containing.append(parsed)
    if len(containing) > 1:
        return None
    if len(containing) == 1:
        record = containing[0]
        return record.u, record.day_start_equity
    unit = _unit(equity, risk)
    if unit is None:
        return None
    return unit, equity


def policy_slot(intent: object) -> int:
    """Slots for the policy. A flat plan that still holds an attempt counts.

    ``IntentView.slot`` is 0 when a permanent close keeps a pending or held
    attempt. That hole still holds the slot. Released, quarantined, and
    settling plans already carry ``slot`` 1 unless they are that hole.
    """
    slot = getattr(intent, "slot", 0)
    pending = bool(getattr(intent, "pending", False))
    hold = bool(getattr(intent, "hold", False))
    if type(slot) is int and slot > 0:
        return slot
    if pending or hold:
        return 1
    return 0


def reenable_streak(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
) -> tuple[bool, str]:
    """Clear the lock and set the baseline to ``now_ms``. One write.

    Does not read the clock and does not change the day record. The caller
    passes the same ``now_ms`` it would hand to an admission.
    """
    if type(now_ms) is not int or now_ms < 0:
        return False, "now_ms"
    venue_s = venue.strip().lower()
    account_s = account_fp.strip()
    if venue_s not in _VENUES or account_s == "":
        return False, "account"
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_account
        WHERE venue=? AND account_fp=?
        """,
        (venue_s, account_s),
    ).fetchone()
    if row is None:
        return False, "missing"
    from jarvise_ingest.db import transaction

    with transaction(conn):
        conn.execute(
            """
            INSERT INTO assist_quick_streak_lock (
                venue, account_fp, locked, locked_at_ms, locked_day_id,
                reenable_baseline_ms, set_by
            ) VALUES (?, ?, 0, NULL, NULL, ?, 'owner')
            ON CONFLICT(venue, account_fp) DO UPDATE SET
                locked=0,
                locked_day_id=NULL,
                reenable_baseline_ms=excluded.reenable_baseline_ms,
                set_by='owner'
            """,
            (venue_s, account_s, now_ms),
        )
    return True, "reenabled"


def persist_policy_writes(conn: sqlite3.Connection, writes: PolicyWrites) -> None:
    """Insert the staged day row and lock. Conflict on the day keeps the first U.

    A lock update requires the stored re-enable baseline to still be the one
    the assessment read, and the new clock to be at or after that baseline.
    An owner clear that moved the baseline, or a clock before it, is left
    unlocked.
    """
    if writes.day is not None:
        conn.execute(
            """
            INSERT INTO assist_quick_day_record (
                venue, account_fp, day_id, day_start_ms, day_end_ms, reset_hhmm,
                day_start_equity, risk_pct_frozen, u, frozen_at_ms
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(venue, account_fp, day_id) DO NOTHING
            """,
            writes.day,
        )
    if writes.lock is not None:
        conn.execute(
            """
            INSERT INTO assist_quick_streak_lock (
                venue, account_fp, locked, locked_at_ms, locked_day_id,
                reenable_baseline_ms, set_by
            ) VALUES (?, ?, 1, ?, ?, ?, 'ledger')
            ON CONFLICT(venue, account_fp) DO UPDATE SET
                locked=1,
                locked_at_ms=excluded.locked_at_ms,
                locked_day_id=excluded.locked_day_id,
                set_by='ledger'
            WHERE assist_quick_streak_lock.reenable_baseline_ms = excluded.reenable_baseline_ms
              AND excluded.locked_at_ms >= assist_quick_streak_lock.reenable_baseline_ms
              AND (
                assist_quick_streak_lock.locked = 0
                OR assist_quick_streak_lock.locked_at_ms IS NULL
                OR excluded.locked_at_ms > assist_quick_streak_lock.locked_at_ms
              )
            """,
            writes.lock,
        )


def assess_policy(
    conn: sqlite3.Connection,
    view: object,
    *,
    bundle_unit: Decimal,
    bundle_risk: Decimal,
    bundle_side: str,
    venue: str,
    account_fp: str,
    symbol: str,
    now_ms: int,
    equity: Decimal | None,
    settings: object,
    writes: PolicyWrites,
) -> object | None:
    """Refuse, or ``None`` when the policy allows the entry.

    May stage a day insert and a lock insert on ``writes``. It does not
    execute them. ``LedgerResult`` is returned as an opaque object so this
    module's type checker does not need the ledger dataclass at import time
    beyond the runtime class.
    """
    from jarvise_assist.quick_live.ledger import LedgerResult

    try:
        return _assess(
            conn,
            view,
            bundle_unit=bundle_unit,
            bundle_risk=bundle_risk,
            bundle_side=bundle_side,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            now_ms=now_ms,
            equity=equity,
            settings=settings,
            writes=writes,
        )
    except Exception as exc:
        logger.warning("quick_policy_refused exc=%s", type(exc).__name__)
        return LedgerResult(False, "policy_invalid", detail=f"exc:{type(exc).__name__}")


def _assess(
    conn: sqlite3.Connection,
    view: object,
    *,
    bundle_unit: Decimal,
    bundle_risk: Decimal,
    bundle_side: str,
    venue: str,
    account_fp: str,
    symbol: str,
    now_ms: int,
    equity: Decimal | None,
    settings: object,
    writes: PolicyWrites,
) -> object | None:
    from jarvise_assist.quick_live.ledger import (
        LedgerResult,
        _episodes,
        _fills,
        _funding_attributions,
        _funding_settles,
        _plan_rows,
        _settling,
        day_gross_loss_usdt,
    )
    from jarvise_assist.quick_live.repo import inert_overrides

    if type(now_ms) is not int or now_ms < 0:
        return LedgerResult(False, "policy_invalid", detail="now_ms")
    risk = _strict_setting(conn, "quick_risk_pct", missing_default=False)
    if risk is None:
        return LedgerResult(False, "policy_invalid", detail="quick_risk_pct")
    fee = _strict_setting(conn, "quick_fee_bps_per_side", missing_default=True)
    if fee is None:
        return LedgerResult(False, "policy_invalid", detail="quick_fee_bps_per_side")
    same_side = _strict_int_setting(conn, "quick_same_side_cap", missing_default=True)
    if same_side is None:
        return LedgerResult(False, "policy_invalid", detail="quick_same_side_cap")
    policy = load_policy_settings(inert_overrides(conn))
    reasons = validate_invariants(policy, risk, fee)
    if reasons:
        return LedgerResult(False, "policy_invalid", detail=",".join(reasons))
    if equity is None or type(equity) is not Decimal or not equity.is_finite() or equity <= 0:
        return LedgerResult(False, EQUITY_UNAVAILABLE)
    streak = _read_streak(conn, venue, account_fp, now_ms)
    if isinstance(streak, str):
        return LedgerResult(False, "policy_invalid", detail=streak)
    if streak.locked and streak.locked_at_ms is not None and now_ms < streak.locked_at_ms:
        return LedgerResult(False, "policy_invalid", detail="stale_clock")
    record = _day_record(
        conn,
        venue=venue,
        account_fp=account_fp,
        now_ms=now_ms,
        equity=equity,
        risk_pct=risk,
        reset_hhmm=policy.day_reset_time,
        writes=writes,
    )
    if not isinstance(record, DayRecord):
        return LedgerResult(False, "policy_invalid", detail="day_record")
    if now_ms < record.frozen_at_ms:
        return LedgerResult(False, "policy_invalid", detail="stale_clock")
    if bundle_unit != record.u:
        return LedgerResult(False, U_MISMATCH)
    loss_usdt, incomplete = day_gross_loss_usdt(
        conn,
        venue,
        account_fp,
        settings,  # type: ignore[arg-type]
        day_start_ms=record.day_start_ms,
        day_end_ms=record.day_end_ms,
    )
    if incomplete:
        return LedgerResult(False, "policy_invalid", detail="gross_fee")
    with localcontext(_MONEY):
        gross_u = loss_usdt / record.u
    if not gross_u.is_finite() or gross_u < 0:
        return LedgerResult(False, "policy_invalid", detail="gross")
    exposure = getattr(view, "quick_exposure", None)
    if type(exposure) is not Decimal or not exposure.is_finite() or exposure < 0:
        return LedgerResult(False, "policy_invalid", detail="exposure")
    intents = getattr(view, "intents", ())
    episodes = _episodes(conn, venue)
    slots = 0
    positions: list[tuple[str, str]] = []
    for intent in intents:
        held = policy_slot(intent)
        # A naturally flat generation keeps its slot until losses_complete.
        # The projected slot stays 0. The group count does not include it.
        if held == 0 and _settling(
            str(getattr(intent, "phase", "")),
            str(getattr(intent, "intent_id", "")),
            episodes,
        ):
            slots += 1
            continue
        slots += held
        if held > 0:
            positions.append((str(intent.symbol), str(intent.side)))
    plans = _plan_rows(conn, venue, account_fp)
    settles = _funding_settles(conn, venue, {str(plan["intent_id"]) for plan in plans})
    fills = _fills(conn, venue, account_fp)
    funding = _funding_attributions(
        conn,
        venue,
        account_fp,
        settings,  # type: ignore[arg-type]
        plans,
        fills,
        settles,
    )
    closed = _closed_rows(
        intents,
        plans,
        fills,
        funding,
        now_ms=now_ms,
    )
    if isinstance(closed, str):
        return LedgerResult(False, "policy_invalid", detail=closed)
    count = max_consecutive_losses(
        closed,
        day_start_ms=record.day_start_ms,
        reenable_baseline_ms=streak.reenable_baseline_ms,
        min_r=policy.streak_min_r,
    )
    lock_applies = streak.locked and streak.locked_day_id == record.day_id
    if streak_locked(count, policy.max_consec_losses) and not lock_applies:
        writes.lock = (
            venue,
            account_fp,
            now_ms,
            record.day_id,
            streak.reenable_baseline_ms,
        )
        lock_applies = True
    decision = evaluate(
        PolicyInput(
            settings=policy,
            risk_pct_frozen=record.risk_pct_frozen,
            fee_bps_per_side=fee,
            same_side_cap=same_side,
            now_ms=now_ms,
            symbol=symbol,
            side=bundle_side,
            proposed_u=bundle_risk,
            gross_loss_u=gross_u,
            open_exposure_u=exposure,
            held_slots=slots,
            open_positions=tuple(positions),
            closed_trades=tuple(closed),
            reenable_baseline_ms=streak.reenable_baseline_ms,
            day_start_ms=record.day_start_ms,
        )
    )
    if decision.detail.startswith("exc:"):
        logger.warning("quick_policy_refused exc=%s", decision.detail.removeprefix("exc:"))
    if decision.reason in {"policy_invalid", "unmapped_symbol"}:
        return LedgerResult(False, decision.reason, detail=decision.detail)
    if lock_applies:
        return LedgerResult(False, "streak_lock")
    exact_cap = day_cap_blocks_usdt(
        loss_usdt,
        exposure,
        bundle_risk,
        record.u,
        record.day_start_equity,
        policy.day_loss_cap_r,
        policy.day_loss_cap_pct,
        policy.cap_tol_pct,
    )
    if not decision.ok and decision.reason != "day_cap":
        return LedgerResult(False, decision.reason, detail=decision.detail)
    if exact_cap:
        return LedgerResult(False, "day_cap")
    return None


def _window_key(start_ms: int, reset_hhmm: str) -> tuple[str, int] | None:
    """``(day_id, end_ms)`` when ``start_ms`` is that reset's window start.

    ``day_id`` is ``YYYY-MM-DD@HHMM`` of the start. Two reset clocks on the
    same calendar date do not share a key. ``None`` means ``start_ms`` is not
    the boundary ``day_window`` would freeze for this clock.
    """
    try:
        clock = parse_clock_text(reset_hhmm)
    except ValueError:
        return None
    date_id, start, end = day_window(start_ms, clock)
    if start != start_ms or end <= start_ms:
        return None
    return f"{date_id}@{clock[0:2]}{clock[3:5]}", end


def _day_record(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    now_ms: int,
    equity: Decimal,
    risk_pct: Decimal,
    reset_hhmm: str,
    writes: PolicyWrites,
) -> DayRecord | None:
    """The persisted record that contains ``now_ms``.

    A new window is inserted here. The decision uses the row read back after
    that insert, not the equity this call would have frozen if the insert lost.
    The insert is also staged so a later rollback of the decide savepoint can
    write it again.
    """
    rows = conn.execute(
        """
        SELECT day_id, day_start_ms, day_end_ms, reset_hhmm, day_start_equity,
               risk_pct_frozen, u, frozen_at_ms
        FROM assist_quick_day_record
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchall()
    containing: list[DayRecord] = []
    for row in rows:
        parsed = _parse_day_row(row)
        if parsed is None:
            return None
        if parsed.day_start_ms <= now_ms < parsed.day_end_ms:
            containing.append(parsed)
    if len(containing) > 1:
        return None
    if len(containing) == 1:
        return containing[0]
    _date_id, start_ms, end_ms = day_window(now_ms, reset_hhmm)
    keyed = _window_key(start_ms, reset_hhmm)
    unit = _unit(equity, risk_pct)
    if keyed is None or keyed[1] != end_ms or unit is None:
        return None
    day_id = keyed[0]
    clock = parse_clock_text(reset_hhmm)
    values = (
        venue,
        account_fp,
        day_id,
        start_ms,
        end_ms,
        clock,
        _text(equity),
        _text(risk_pct),
        _text(unit),
        now_ms,
    )
    inserted = conn.execute(
        """
        INSERT INTO assist_quick_day_record (
            venue, account_fp, day_id, day_start_ms, day_end_ms, reset_hhmm,
            day_start_equity, risk_pct_frozen, u, frozen_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(venue, account_fp, day_id) DO NOTHING
        """,
        values,
    )
    if inserted.rowcount == 1:
        writes.day = values
    persisted = conn.execute(
        """
        SELECT day_id, day_start_ms, day_end_ms, reset_hhmm, day_start_equity,
               risk_pct_frozen, u, frozen_at_ms
        FROM assist_quick_day_record
        WHERE venue=? AND account_fp=? AND day_id=?
        """,
        (venue, account_fp, day_id),
    ).fetchone()
    if persisted is None:
        return None
    parsed = _parse_day_row(persisted)
    if parsed is None or not (parsed.day_start_ms <= now_ms < parsed.day_end_ms):
        return None
    return parsed


def _parse_day_row(row: sqlite3.Row) -> DayRecord | None:
    try:
        day_id = str(row["day_id"])
        start = int(row["day_start_ms"])
        end = int(row["day_end_ms"])
        clock = parse_clock_text(str(row["reset_hhmm"]))
        equity = _stored_decimal(str(row["day_start_equity"]))
        risk = _stored_decimal(str(row["risk_pct_frozen"]))
        unit = _stored_decimal(str(row["u"]))
        frozen_at = int(row["frozen_at_ms"])
    except (TypeError, ValueError, KeyError):
        return None
    if equity is None or risk is None or unit is None:
        return None
    # A Bangkok midnight before 1970-01-01 07:00 UTC is a negative start.
    # frozen_at belongs to this window: start <= frozen_at < end.
    if end <= start or day_id == "" or frozen_at < start or frozen_at >= end:
        return None
    keyed = _window_key(start, clock)
    if keyed is None or keyed[0] != day_id or keyed[1] != end:
        return None
    expected = _unit(equity, risk)
    if expected is None or expected != unit:
        return None
    return DayRecord(day_id, start, end, clock, equity, risk, unit, frozen_at)


def _read_streak(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    now_ms: int,
) -> StreakState | str:
    row = conn.execute(
        """
        SELECT locked, locked_at_ms, locked_day_id, reenable_baseline_ms, set_by
        FROM assist_quick_streak_lock
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp),
    ).fetchone()
    if row is None:
        return StreakState(False, None, 0, "ledger")
    try:
        locked_raw = row["locked"]
        baseline = row["reenable_baseline_ms"]
        actor = str(row["set_by"])
        day_id = None if row["locked_day_id"] is None else str(row["locked_day_id"])
        locked_at = row["locked_at_ms"]
    except (TypeError, KeyError):
        return "streak_row"
    if type(locked_raw) is not int or locked_raw not in (0, 1):
        return "streak_row"
    if type(baseline) is not int or baseline < 0 or baseline > now_ms:
        return "streak_row"
    if actor not in _LOCK_ACTORS:
        return "streak_row"
    locked = locked_raw == 1
    if locked and (day_id is None or day_id == "" or type(locked_at) is not int):
        return "streak_row"
    if locked and not _lock_inside_its_window(conn, venue, account_fp, day_id, locked_at):
        return "streak_row"
    if not locked and day_id not in (None, ""):
        return "streak_row"
    stamp = locked_at if locked and type(locked_at) is int else None
    return StreakState(locked, day_id, baseline, actor, stamp)


def _lock_inside_its_window(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    day_id: str | None,
    locked_at: object,
) -> bool:
    """A lock names the window that contains its ``locked_at`` timestamp."""
    if type(locked_at) is not int or day_id is None:
        return False
    row = conn.execute(
        """
        SELECT day_start_ms, day_end_ms
        FROM assist_quick_day_record
        WHERE venue=? AND account_fp=? AND day_id=?
        """,
        (venue, account_fp, day_id),
    ).fetchone()
    if row is None:
        return False
    try:
        start = int(row["day_start_ms"])
        end = int(row["day_end_ms"])
    except (TypeError, ValueError):
        return False
    return start <= locked_at < end


def _closed_rows(
    intents: Sequence[object],
    plans: list[sqlite3.Row],
    fills: list[sqlite3.Row],
    funding: tuple[tuple[str, Decimal, int], ...],
    *,
    now_ms: int,
) -> list[tuple[int, Decimal]] | str:
    """``(closed_ms, net_r)`` for flat bot plans. A future close is left out.

    ``closed_ms`` is the latest linked exit or close fill. Entry fills and
    funding change the net and never the close time. Funding whose event
    time is after ``now_ms`` is left out of the net. A flat generation is
    checked even when it still holds a slot. A linked entry and no linked
    reducing fill returns ``fill_evidence_missing`` instead of being dropped.
    A flat with no linked entry stays out: it was not a filled bot generation.
    A non-flat intent is left to the slot and group counts. ``net_r`` is the
    signed sum of that plan's fee, trade, and counted funding divided by its
    own planned risk in USDT. A row that cannot be priced returns a detail
    token instead of a default.
    """
    by_plan = {str(plan["intent_id"]): plan for plan in plans}
    by_fill: dict[str, list[sqlite3.Row]] = {}
    for fill in fills:
        if fill["intent_id"] is None:
            continue
        by_fill.setdefault(str(fill["intent_id"]), []).append(fill)
    by_funding: dict[str, list[tuple[Decimal, int]]] = {}
    for intent_id, amount, when in funding:
        by_funding.setdefault(intent_id, []).append((amount, when))
    rows: list[tuple[int, Decimal]] = []
    for intent in intents:
        if str(getattr(intent, "phase", "")) != "FLAT":
            continue
        intent_id = str(getattr(intent, "intent_id", ""))
        plan = by_plan.get(intent_id)
        if plan is None:
            return "closed_plan"
        try:
            planned = Decimal(str(plan["planned_risk_u"])) * Decimal(str(plan["unit_usdt"]))
        except Exception:
            return "closed_plan"
        if not planned.is_finite() or planned <= 0:
            return "closed_plan"
        net = Decimal(0)
        exit_times: list[int] = []
        from jarvise_assist.quick_live.ledger import _ENTRY_LEGS, _REDUCING_LEGS, net_trade_amount

        saw_segment = False
        saw_entry = False
        for fill in by_fill.get(intent_id, []):
            if fill["leg"] is None:
                continue
            leg = str(fill["leg"])
            text, other = net_trade_amount(
                str(fill["realized_pnl"] or "0"),
                str(fill["commission"] or "0"),
                str(fill["commission_asset"] or ""),
                None if fill["asset_price"] is None else str(fill["asset_price"]),
            )
            if other is not None or text is None:
                return "closed_fee"
            piece = Decimal(text)
            if not piece.is_finite():
                return "closed_fee"
            net += piece
            saw_segment = True
            if leg in _ENTRY_LEGS:
                saw_entry = True
            if leg in _REDUCING_LEGS:
                exit_times.append(int(fill["event_ts_ms"]))
        for amount, when in by_funding.get(intent_id, []):
            if not amount.is_finite() or type(when) is not int:
                return "closed_funding"
            # A credit dated after the admission clock must not flatten a loss.
            if when > now_ms:
                continue
            net += amount
            saw_segment = True
        if saw_entry and not exit_times:
            return "fill_evidence_missing"
        if not saw_segment or not exit_times:
            continue
        closed_ms = max(exit_times)
        if closed_ms > now_ms:
            continue
        with localcontext(_MONEY):
            net_r = net / planned
        if not net_r.is_finite():
            return "closed_r"
        rows.append((closed_ms, net_r))
    return rows


def _unit(equity: Decimal, risk_pct: Decimal) -> Decimal | None:
    with localcontext(_MONEY):
        if not equity.is_finite() or not risk_pct.is_finite() or equity <= 0 or risk_pct <= 0:
            return None
        unit = equity * risk_pct / _HUNDRED
    if not unit.is_finite() or unit <= 0:
        return None
    return unit


def _stored_decimal(text: str) -> Decimal | None:
    """Plain decimal text, or ``None`` when the text is not that form.

    Optional ASCII sign, digits, and an optional fraction: ``5``, ``0.5``,
    ``.5``, ``+1.25``. Scientific notation is not a documented stored form,
    so ``1e2`` is refused even though ``Decimal`` accepts it. Underscores
    (``5__``, ``1_0``, ``_5``), whitespace, an empty string, a trailing dot,
    and non-ASCII digits are refused. ``Decimal`` would turn those
    underscores into a number.
    """
    if _PLAIN_DECIMAL.fullmatch(text) is None:
        return None
    try:
        value = Decimal(text)
    except Exception:
        return None
    if not value.is_finite():
        return None
    return value


def _text(value: Decimal) -> str:
    return format(value, "f")


def _strict_setting(
    conn: sqlite3.Connection,
    key: str,
    *,
    missing_default: bool,
) -> Decimal | None:
    """The stored text, or ``None`` when it is garbled or outside the registry.

    A missing fee row uses the registry default. A missing risk row does not:
    there is no admission default. The lenient clamp in ``get_quick_config``
    stays on the display path. Integer keys use ``_strict_int_setting``.
    """
    from jarvise_assist.quick_config import QUICK_CONFIG

    entry = next((item for item in QUICK_CONFIG if item.key == key), None)
    if entry is None or not isinstance(entry.hard_min, Decimal) or not isinstance(entry.hard_max, Decimal):
        return None
    if not isinstance(entry.default, Decimal):
        return None
    text = _setting_text(conn, key)
    if text is None:
        return entry.default if missing_default else None
    parsed = _stored_decimal(text)
    if parsed is None or parsed < entry.hard_min or parsed > entry.hard_max:
        return None
    return parsed


def _strict_int_setting(
    conn: sqlite3.Connection,
    key: str,
    *,
    missing_default: bool,
) -> int | None:
    """The stored integer, or ``None`` when it is garbled or outside the registry.

    A missing ``quick_same_side_cap`` row uses the registry entry default,
    the same rule as a missing fee row. That default is the registry constant,
    not ``JARVISE_QUICK_SAME_SIDE_CAP``, and a stored value is never clamped.
    Non-integral text, including ``1.5``, is refused. ``get_quick_config``
    still clamps for display.
    """
    from jarvise_assist.quick_config import QUICK_CONFIG

    entry = next((item for item in QUICK_CONFIG if item.key == key), None)
    if entry is None or entry.type != "int":
        return None
    if type(entry.default) is not int or type(entry.hard_min) is not int or type(entry.hard_max) is not int:
        return None
    text = _setting_text(conn, key)
    if text is None:
        if not missing_default:
            return None
        if entry.default < entry.hard_min or entry.default > entry.hard_max:
            return None
        return entry.default
    parsed = _stored_int(text)
    if parsed is None or parsed < entry.hard_min or parsed > entry.hard_max:
        return None
    return parsed


def _stored_int(text: str) -> int | None:
    parsed = _stored_decimal(text)
    if parsed is None or parsed != parsed.to_integral_value():
        return None
    return int(parsed)


def _setting_text(conn: sqlite3.Connection, key: str) -> str | None:
    if key == "quick_risk_pct":
        row = conn.execute(
            "SELECT CAST(risk_pct AS TEXT) AS text FROM assist_quick_settings WHERE id=1"
        ).fetchone()
    elif key in {"quick_fee_bps_per_side", "quick_same_side_cap"}:
        row = conn.execute("SELECT value AS text FROM assist_quick_config WHERE key=?", (key,)).fetchone()
    else:
        return None
    if row is None or row["text"] is None:
        return None
    return str(row["text"])


def _wallet_usdt(reader: object) -> Decimal | None:
    fn = getattr(reader, "usdt_wallet", None)
    if fn is None:
        fn = getattr(reader, "usdt_wallet_and_available", None)
    if fn is None:
        return None
    raw = fn()
    if not isinstance(raw, tuple) or len(raw) < 1:
        return None
    value = raw[0]
    if type(value) is not Decimal or not value.is_finite():
        return None
    return value


def _unrealized_usdt(reader: object) -> Decimal | None:
    fn = getattr(reader, "cached_unrealized_usdt", None)
    if fn is None:
        return None
    raw = fn()
    if type(raw) is not str:
        return None
    return _stored_decimal(raw)
