"""PR-5a take-profit ladder: TP1 and TP2, their terminal state, and resize (spec §3.5.7, §3.6, G4, G5).

One task per symbol, started by ``protect_pool.choose_task`` only when the read
pass already found the bot quantity covered and a database-only check says the
ledger moved since the last ladder look (``ladder_due``). The ladder never
replaces a stop restore, a close or a settle: those are chosen first.

Every write goes through ``protect_core.send_write`` (route, lease at an epoch,
attempt row before the signed bytes) and is decided from a fresh complete
checkpoint. Orders are ours only when one of this intent's attempt rows names
them; an owner order is never cancelled or resized. New orders are
``TAKE_PROFIT_MARKET`` or ``STOP_MARKET`` with an explicit ``quantity`` and
``reduceOnly`` and never ``closePosition`` (the adapter builds that shape).

Rules, strongest first:

* An attempt of ours that may be on the wire and is not proven (RECORDED, SENT,
  UNKNOWN_HELD, or accepted but not on the book) stops every ladder write for
  the pass. Nothing is sent twice on an ambiguous outcome.
* A filled TP leg is consumed and never placed again (restart-safe: the
  attempt row and the ledger fill are the record). A TP leg the owner
  cancelled is not placed again. A TP the venue rejected (known terminal) is
  placed again only with ``quick_tp_retry`` on and fewer than
  ``quick_guard_max_replace`` rejections of that leg.
* Stop cover is never given up for a resize. A stop of ours larger than the
  bot residual (after a TP fill or an owner reduce) is swapped (§3.6): a new
  right-sized stop first, verified, then a fresh re-read, then the old stop
  cancelled and proven terminal (see ``_resize_stop``).
* A resting TP whose size no longer matches the plan for the bot residual is
  cancelled (terminal by query) before its replacement is placed, so resting
  take-profit quantity never exceeds the bot residual.

The plan is frozen on the first look: the entry base (attributed entry fills,
else the confirmed preview entry), the confirmed stop, the frozen TP1 distance
and share (preview ``cfg``, the same fallbacks the entry sequence uses), and the
TP2 distance read once from ``quick_tp2_r``. A TP2 that breaks the rule
(``tp_rules.tp2_problem``) or cannot be read is not placed (fail closed).
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from jarvise_assist.quick_live.guard_core import QUERY, RESUME, GuardAction, StopView, decide
from jarvise_assist.quick_live.paper_sim import preview_dict_or_empty
from jarvise_assist.quick_live.protect_core import (
    Checkpoint,
    ProtectCtx,
    WriteResult,
    _trade_cursor,
    checkpoint_usable,
    closing_side,
    decimal_or_none,
    demo_entry_intent,
    demo_levels,
    emit,
    floor_to_step,
    leg_ids,
    next_leg_index,
    notify,
    planned_stop_level,
    send_write,
    sync_attempts,
    take_checkpoint,
)
from jarvise_assist.quick_live.tp_rules import on_profit_side, stored_tp2_r, tp2_problem

logger = logging.getLogger(__name__)

EVENT = "protect_ladder"
TP_TYPE = "TAKE_PROFIT_MARKET"
_TP_LEGS = ("tp1", "tp2")
_TAGS = {"tp1": "t1", "tp2": "t2"}
_TP_FLOOR = 1
_SL_FLOOR = 2  # sl0 and sl1 are the PLANNED fallback ids (same floor as the restore path)
_SYNC_LEGS = ("tp1", "tp2", "sl", "cancel")
_UNRESOLVED = ("RECORDED", "SENT", "UNKNOWN_HELD")
_LADDER_STATES = frozenset({"OPEN", "PROTECTED"})
_MARK_STEPS = frozenset({"settled", "waiting"})
_TERMINAL_PREFIX = "would mark TERMINAL"
_MS_PER_S = 1000  # unit conversion, not policy


@dataclass(frozen=True)
class LadderResult:
    """``status``: done, waiting, progress, dry_run, blocked, incomplete, held, uncovered,
    nothing, route, no_plan."""

    status: str
    detail: str = ""


@dataclass(frozen=True)
class Plan:
    base: Decimal
    stop: Decimal
    tp1_r: Decimal
    tp1_pct: Decimal
    tp2_r: Decimal
    tp2_problem: str | None


@dataclass(frozen=True)
class LegState:
    """What our attempt rows and the fresh book say about one TP leg."""

    live: tuple[tuple[str, str, Decimal, Decimal], ...]  # (client id, algo id, qty, trigger)
    consumed: bool
    stopped: bool
    unresolved: bool


# --- selection (database only) -------------------------------------------------


def ladder_due(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    state: str | None,
    actions: tuple[GuardAction, ...] | list[GuardAction],
) -> bool:
    """True when a ladder look may have work. Database only; sends and reads nothing remote.

    Due when the intent is OPEN or PROTECTED, the read pass found it covered,
    and either the ledger watermark, the generation or our attempt states moved
    since the last ladder mark, or the read pass saw one of our attempts turn
    terminal at the venue (so the ladder can take that proof).
    """
    if state not in _LADDER_STATES:
        return False
    kinds = {item.kind for item in actions}
    if RESUME not in kinds:
        return False
    if any(item.kind == QUERY and item.reason.startswith(_TERMINAL_PREFIX) for item in actions):
        return True
    mark = _last_mark(conn, intent_id)
    if mark is None:
        return True
    return mark != _mark_key(conn, venue, account_fp, symbol, intent_id)


def _mark_key(
    conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, intent_id: str
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT position_gen FROM assist_quick_identity
        WHERE venue=? AND account_fp=? AND symbol=?
        ORDER BY position_gen DESC LIMIT 1
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    generation = 0 if row is None else int(row["position_gen"])
    return {
        "cursor": _trade_cursor(conn, venue, account_fp, symbol),
        "generation": generation,
        "attempts": _attempt_print(conn, intent_id),
    }


def _attempt_print(conn: sqlite3.Connection, intent_id: str) -> str:
    rows = conn.execute(
        """
        SELECT attempt_id, state, COALESCE(terminal_outcome, '') AS outcome FROM assist_quick_attempt
        WHERE intent_id=? AND leg IN ('tp1', 'tp2', 'sl', 'cancel')
        ORDER BY attempt_id
        """,
        (intent_id,),
    ).fetchall()
    text = "|".join(f"{row['attempt_id']}={row['state']}/{row['outcome']}" for row in rows)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _last_mark(conn: sqlite3.Connection, intent_id: str) -> dict[str, Any] | None:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id DESC",
        (intent_id, EVENT),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if isinstance(detail, dict) and detail.get("step") in _MARK_STEPS:
            mark = detail.get("mark")
            return mark if isinstance(mark, dict) else None
    return None


def _set_mark(ctx: ProtectCtx, step: str, status: str, reason: str = "") -> None:
    mark = _mark_key(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id)
    emit(ctx, EVENT, step, mark=mark, status=status, reason=reason)


# --- the task -------------------------------------------------------------------


def run_ladder(ctx: ProtectCtx) -> LadderResult:
    """Bring TP1, TP2 and the stop size in line with the bot residual. Bounded; never loops on a write."""
    from jarvise_assist.quick_live import protect_contract as contract

    if contract.mixed_pending(ctx.conn, ctx.intent_id):
        return LadderResult("held", "mixed_exit")
    if not ctx.route.allowed:
        return LadderResult("route", ctx.route.reason)
    result = LadderResult("nothing")
    for _step in range(max(1, ctx.settings.reread_max)):
        result = _one_step(ctx)
        if result.status != "progress":
            break
    if result.status in {"done", "nothing"}:
        _set_mark(ctx, "settled", status=result.status)
    elif result.status in {"waiting", "dry_run", "no_plan"}:
        # A persistent wait is marked, so the next look needs a ledger or
        # attempt change (or a terminal answer the read pass saw) first.
        _set_mark(ctx, "waiting", status=result.status, reason=result.detail)
    return result


def _one_step(ctx: ProtectCtx) -> LadderResult:
    sync_attempts(ctx, _SYNC_LEGS)
    # Filters before the final checkpoint: a read after it would make it stale (I1).
    _filters(ctx)
    cp = take_checkpoint(ctx)
    from jarvise_assist.quick_live.protect_settle import hold_for_evidence

    held = hold_for_evidence(ctx, cp)
    if held is not None:
        return LadderResult("held", held.status)
    if not cp.complete or cp.snap is None:
        emit(ctx, EVENT, "blocked", reason=cp.reason)
        return LadderResult("incomplete", cp.reason)
    from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

    handed = handover_if_mixed(ctx, cp)
    if handed is not None:
        return LadderResult(handed, "mixed_exit")
    if RESUME not in {item.kind for item in decide(cp.snap, ctx.core)}:
        # Cover first: the restore, close or settle task owns this symbol now.
        return LadderResult("uncovered")
    if cp.bot_qty <= 0:
        return LadderResult("nothing")
    stops_open = _attempt_rows(ctx, ("sl", "cancel"), _UNRESOLVED)
    if stops_open:
        emit(ctx, EVENT, "wait", reason="stop_unresolved", attempts=len(stops_open))
        return LadderResult("waiting", "stop_unresolved")
    legs = {leg: _leg_state(ctx, cp, leg) for leg in _TP_LEGS}
    if any(item.unresolved for item in legs.values()):
        emit(ctx, EVENT, "wait", reason="tp_unresolved")
        notify(ctx, "tp_unknown")
        return LadderResult("waiting", "tp_unresolved")
    plan = _plan(ctx)
    if plan is None:
        return LadderResult("no_plan")
    filters = _filters(ctx)
    if filters is None:
        emit(ctx, EVENT, "blocked", reason="filters")
        return LadderResult("blocked", "filters")
    if cp.mixed:
        from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

        handed = handover_if_mixed(ctx, cp)
        return LadderResult(handed or "held", "mixed_exit")
    stop_step = _resize_stop(ctx, cp, filters)
    if stop_step is not None:
        return stop_step
    return _tp_step(ctx, cp, plan, legs, filters)


# --- reading our own orders -----------------------------------------------------


def _attempt_rows(ctx: ProtectCtx, legs: tuple[str, ...], states: tuple[str, ...]) -> list[sqlite3.Row]:
    leg_marks = ",".join("?" for _ in legs)
    state_marks = ",".join("?" for _ in states)
    return ctx.conn.execute(
        f"""
        SELECT attempt_id, leg, client_order_id, state, terminal_outcome FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=?
          AND leg IN ({leg_marks}) AND state IN ({state_marks})
        ORDER BY created_at_ms, attempt_id
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, *legs, *states),
    ).fetchall()


def _resting_algo(cp: Checkpoint, client_id: str) -> dict[str, Any] | None:
    for row in cp.algos:
        if str(row.get("clientAlgoId") or "") == client_id:
            return row
    return None


def _cancelled_by_us(ctx: ProtectCtx, client_id: str) -> bool:
    row = ctx.conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE intent_id=? AND leg='cancel' AND target_client_order_id=? LIMIT 1
        """,
        (ctx.intent_id, client_id),
    ).fetchone()
    return row is not None


def _leg_filled(ctx: ProtectCtx, leg: str) -> bool:
    row = ctx.conn.execute(
        """
        SELECT 1 FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg=? LIMIT 1
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, leg),
    ).fetchone()
    return row is not None


def _leg_state(ctx: ProtectCtx, cp: Checkpoint, leg: str) -> LegState:
    rows = ctx.conn.execute(
        """
        SELECT client_order_id, state, terminal_outcome FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg=?
        ORDER BY created_at_ms, attempt_id
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, leg),
    ).fetchall()
    live: list[tuple[str, str, Decimal, Decimal]] = []
    consumed = _leg_filled(ctx, leg)
    stopped = False
    unresolved = False
    rejected = 0
    for row in rows:
        state = str(row["state"])
        client = str(row["client_order_id"])
        outcome = None if row["terminal_outcome"] is None else str(row["terminal_outcome"])
        if state in _UNRESOLVED:
            unresolved = True
        elif state == "ACCEPTED_NOT_TERMINAL":
            resting = _resting_algo(cp, client)
            qty = None if resting is None else decimal_or_none(resting.get("quantity"), positive=True)
            trigger = None if resting is None else decimal_or_none(resting.get("triggerPrice"), positive=True)
            status = "" if resting is None else str(resting.get("algoStatus") or "NEW").upper()
            if resting is None or qty is None or trigger is None or status != "NEW":
                # Accepted but not resting as NEW (gone, or triggering/triggered):
                # filled or cancelled, not proven yet. Never resized or cancelled.
                unresolved = True
            else:
                live.append((client, str(resting.get("algoId") or ""), qty, trigger))
        elif state == "TERMINAL" and _reappeared(ctx, cp, client):
            # A terminal TP that shows again is live or unresolved, never free (I5):
            # a new TP is never placed over one that reappeared.
            unresolved = True
        elif state == "TERMINAL":
            if outcome == "FILLED":
                consumed = True
            elif outcome == "REJECTED":
                # Known terminal by the venue's own answer, so a new attempt cannot
                # duplicate it. ``quick_tp_retry`` on allows a new attempt while the
                # leg has fewer than ``quick_guard_max_replace`` rejections.
                rejected += 1
                stopped = not ctx.settings.tp_retry or rejected >= ctx.settings.max_replace
            elif not _cancelled_by_us(ctx, client):
                # Expired or cancelled by the owner: not placed again.
                stopped = True
            else:
                stopped = False
    return LegState(tuple(live), consumed, stopped, unresolved)


def _reappeared(ctx: ProtectCtx, cp: Checkpoint, client: str) -> bool:
    """True when a terminal attempt's order rests in the checkpoint or its newest evidence is a sighting."""
    from jarvise_assist.quick_live import protect_contract as contract

    if _resting_algo(cp, client) is not None:
        return True
    owned = [order for order in contract.ctx_owned(ctx) if order.client_id == client]
    if not owned:
        return False
    states = contract.order_evidence(ctx.conn, ctx.intent_id, owned, None)
    return any(item == contract.SEEN_LIVE for item in states.values())


# --- the frozen plan --------------------------------------------------------------


def _plan(ctx: ProtectCtx) -> Plan | None:
    stored = _stored_plan(ctx)
    if stored is not None:
        return stored
    built = _build_plan(ctx)
    if built is None:
        return None
    emit(
        ctx,
        EVENT,
        "plan",
        base=str(built.base),
        stop=str(built.stop),
        tp1_r=str(built.tp1_r),
        tp1_pct=str(built.tp1_pct),
        tp2_r=str(built.tp2_r),
        tp2_problem=built.tp2_problem,
    )
    stored = _stored_plan(ctx)
    if stored is None:
        # The freeze did not persist: a later look could read other settings. No TP write.
        emit(ctx, EVENT, "blocked", reason="plan_unstored")
        return None
    if stored.tp2_problem is not None:
        notify(ctx, "tp2_invalid")
    return stored


def _stored_plan(ctx: ProtectCtx) -> Plan | None:
    rows = ctx.conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id",
        (ctx.intent_id, EVENT),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict) or detail.get("step") != "plan":
            continue
        base = decimal_or_none(detail.get("base"), positive=True)
        stop = decimal_or_none(detail.get("stop"), positive=True)
        tp1_r = decimal_or_none(detail.get("tp1_r"))
        tp1_pct = decimal_or_none(detail.get("tp1_pct"))
        tp2_r = decimal_or_none(detail.get("tp2_r"))
        if base is None or stop is None or tp1_r is None or tp1_pct is None or tp2_r is None:
            return None
        problem = detail.get("tp2_problem")
        # A stored pair is re-judged, so an edited row cannot turn a bad TP2 on.
        return Plan(
            base,
            stop,
            tp1_r,
            tp1_pct,
            tp2_r,
            problem if isinstance(problem, str) else tp2_problem(tp1_r, tp2_r),
        )
    return None


def _preview(ctx: ProtectCtx) -> dict[str, Any]:
    try:
        return preview_dict_or_empty(ctx.conn, ctx.intent_id)
    except sqlite3.Error:
        return {}


def _entry_base(ctx: ProtectCtx, preview: dict[str, Any]) -> Decimal | None:
    """Average price of the attributed entry fills, else the confirmed preview entry."""
    rows = ctx.conn.execute(
        """
        SELECT qty_signed, price FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg IN ('entry', 'limit')
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id),
    ).fetchall()
    total = Decimal("0")
    paid = Decimal("0")
    priced = bool(rows)
    for row in rows:
        qty = decimal_or_none(row["qty_signed"])
        price = decimal_or_none(row["price"], positive=True)
        if qty is None or price is None:
            priced = False
            break
        total += abs(qty)
        paid += abs(qty) * price
    if priced and total > 0:
        return paid / total
    levels = demo_levels(ctx.conn, ctx.intent_id)
    if levels is not None:
        return decimal_or_none(levels.get("entry"), positive=True)
    if ctx.venue == "demo" and demo_entry_intent(ctx.conn, ctx.intent_id):
        return None
    return decimal_or_none(preview.get("entry"), positive=True)


def _build_plan(ctx: ProtectCtx) -> Plan | None:
    from jarvise_assist.quick_execute import cfg_val

    preview = _preview(ctx)
    stop = planned_stop_level(ctx.conn, ctx.intent_id)
    base = _entry_base(ctx, preview)
    if stop is None or base is None or base == stop:
        emit(ctx, EVENT, "blocked", reason="no_plan")
        return None
    raw_cfg = preview.get("cfg")
    cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    # The entry sequence's own fallbacks (execute.py TP1 block), so TP1 economics match.
    tp1_r = decimal_or_none(cfg_val(cfg, "quick_tp1_r", "1"))
    tp1_pct = decimal_or_none(cfg_val(cfg, "quick_tp1_close_pct", "50"))
    if tp1_r is None or tp1_pct is None:
        emit(ctx, EVENT, "blocked", reason="no_plan")
        return None
    problem: str | None
    try:
        tp2_r = stored_tp2_r(ctx.conn)
        problem = tp2_problem(tp1_r, tp2_r)
    except (ValueError, sqlite3.Error):
        # An unreadable stored TP2 is not guessed: TP2 stays off for this trade.
        tp2_r = Decimal("0")
        problem = "tp2_unreadable"
    return Plan(base, stop, tp1_r, tp1_pct, tp2_r, problem)


def _target(side: str, plan: Plan, r_mult: Decimal, tick: Decimal) -> Decimal:
    from jarvise_assist.sizing import round_level_to_tick

    distance = abs(plan.base - plan.stop)
    raw = plan.base + r_mult * distance if side == "long" else plan.base - r_mult * distance
    return round_level_to_tick(raw, tick, side=side, kind="target")


@dataclass(frozen=True)
class _Filters:
    tick: Decimal
    step: Decimal
    min_qty: Decimal
    min_notional: Decimal


def _filters(ctx: ProtectCtx) -> _Filters | None:
    try:
        found = ctx.symbol_filters()
    except Exception as exc:  # a missing filter is no write
        logger.warning("quick ladder filters failed: %s", type(exc).__name__)
        return None
    return _Filters(found.tick_size, found.step_size, found.min_qty, found.min_notional)


def _legal(qty: Decimal, price: Decimal, f: _Filters) -> bool:
    from jarvise_assist.sizing import below_min_notional

    if qty <= 0:
        return False
    return not below_min_notional(
        qty=qty, notional=qty * price, min_qty=f.min_qty, min_notional=f.min_notional
    )


# --- stop resize (protection first) ------------------------------------------------


def _own_stops(ctx: ProtectCtx, cp: Checkpoint) -> list[tuple[StopView, str, str]]:
    """Our resting stops (an accepted ``sl`` attempt names them): ``(stop, algo id, attempt id)``."""
    ours = {
        str(row["client_order_id"]): str(row["attempt_id"])
        for row in _attempt_rows(ctx, ("sl",), ("ACCEPTED_NOT_TERMINAL",))
    }
    found: list[tuple[StopView, str, str]] = []
    for stop in cp.stops:
        if stop.owner or stop.order_id not in ours:
            continue
        resting = _resting_algo(cp, stop.order_id)
        algo_id = "" if resting is None else str(resting.get("algoId") or "")
        found.append((stop, algo_id, ours[stop.order_id]))
    return found


def _covers_alone(ctx: ProtectCtx, cp: Checkpoint, stop: StopView) -> bool:
    if cp.snap is None:
        return False
    alone = replace(cp.snap, stops=(stop,))
    return RESUME in {item.kind for item in decide(alone, ctx.core)}


def _resize_stop(ctx: ProtectCtx, cp: Checkpoint, f: _Filters) -> LadderResult | None:
    """Bring our stop down to the bot residual without a gap in cover. None: no stop step.

    Spec §3.6: a new verified ``STOP_MARKET`` first, then cancel the old one.

    * An exact-size stop of ours already covers on its own (a swap finished its
      first half, also after a restart): cancel the larger stop of ours and
      prove it terminal.
    * Exactly one stop of ours, larger than the residual: place one more
      stop through the fence's narrow swap proof (``fence.StopSwapProof``),
      verify it on the book, re-read a fresh checkpoint, and only then cancel
      the old stop. An unproven step keeps both stops; nothing is re-sent.
    * A bot residual below the stop minimum or one lot step: the PR-4b2
      residual close (``protect_restore._residual_fallback``) with its Thai alert.
    * Anything else (more than one stop of ours and none exact, a residual
      that is not a whole lot step): the larger stop is kept, it still covers
      the bot, and ``stop_oversize`` is reported. Never a third stop.

    Known limit (a venue constraint, owner decision open in docs/ops/quick-live.md
    "Mixed positions"): on a mixed position the TP1 fill itself leaves the old
    stop larger than the bot residual, so owner quantity is exposed before any
    swap starts. Verify-new-then-cancel-old is the only exit that keeps cover;
    until the cancel is proven a trigger of the old stop can still reduce the
    owner's quantity; see ``_cancel_old_stop``.
    """
    if cp.mixed:
        from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

        handover_if_mixed(ctx, cp)
        return LadderResult("held", "mixed_exit")
    target = cp.bot_qty
    ours = _own_stops(ctx, cp)
    larger = [item for item in ours if item[0].qty is not None and item[0].qty > target]
    if not larger:
        return None
    held = cp.exchange_qty if cp.exchange_qty is not None else Decimal("0")
    floored = floor_to_step(min(target, held), f.step)
    if target > 0 and (floored <= 0 or floored < f.min_qty):
        return _residual_close(ctx, cp, floored, f)
    if floored != target:
        return _oversize(ctx, cp, larger, "step")
    exact = [item for item in ours if item[0].qty == target and _covers_alone(ctx, cp, item[0])]
    if exact:
        for stop, algo_id, _attempt in larger:
            done = _cancel_old_stop(ctx, cp, stop, algo_id)
            if done is not None:
                return done
        emit(ctx, EVENT, "stop_resized", qty=str(target))
        notify(ctx, "ladder_resized")
        return LadderResult("progress", "stop_cancelled")
    if len(ours) != 1:
        return _oversize(ctx, cp, larger, "overlap")
    return _swap_stop(ctx, cp, ours[0], target)


def _cancel_old_stop(ctx: ProtectCtx, cp: Checkpoint, stop: StopView, algo_id: str) -> LadderResult | None:
    """Cancel the old, larger stop of ours once its replacement is verified. None when proven.

    On a mixed position the old stop outsizes the bot residual: while it rests, a
    trigger would also reduce the owner's quantity, and the bot may not touch the
    owner's side to prevent that. It never looks safe: every pass that cannot
    prove the cancel records ``stop_owner_exposed`` and alerts. Nothing is placed
    or closed to compensate, and the ladder never completes (never FLAT).
    """
    done = _cancel(ctx, stop.order_id, algo_id)
    if done is not None and done.status != "dry_run" and cp.mixed:
        emit(
            ctx,
            EVENT,
            "stop_owner_exposed",
            target=stop.order_id,
            stop_qty=str(stop.qty),
            bot_qty=str(cp.bot_qty),
            owner_qty=str(cp.owner_qty),
            reason=done.detail,
        )
        notify(ctx, "stop_cancel_unproven_mixed")
    return done


def _oversize(
    ctx: ProtectCtx, cp: Checkpoint, larger: list[tuple[StopView, str, str]], reason: str
) -> LadderResult | None:
    sizes = sorted({str(item[0].qty) for item in larger})
    emit(
        ctx,
        EVENT,
        "stop_oversize",
        reason=reason,
        bot_qty=str(cp.bot_qty),
        stop_qty=sizes,
        owner_qty=str(cp.owner_qty),
    )
    if cp.mixed:
        notify(ctx, "stop_oversize")
    return None


def _residual_close(ctx: ProtectCtx, cp: Checkpoint, floored: Decimal, f: _Filters) -> LadderResult:
    """A bot residual no stop can carry. The one close primitive, as the restore path does."""
    from jarvise_assist.quick_live.protect_restore import _residual_fallback

    result = _residual_fallback(ctx, cp, floored, f.min_qty, f.step)
    emit(ctx, EVENT, "residual_close", status=result.status, detail=result.detail)
    if result.status == "closed":
        return LadderResult("done", "residual_closed")
    if result.status == "dry_run":
        return LadderResult("dry_run", "residual_close")
    return LadderResult("waiting", result.status)


# Swap refusals that only mean "something moved or is still in flight": wait quietly.
_SWAP_QUIET = frozenset({"swap_watermark", "swap_busy", "swap_unresolved"})


def _swap_stop(
    ctx: ProtectCtx,
    cp: Checkpoint,
    prior: tuple[StopView, str, str],
    target: Decimal,
    move_to: Decimal | None = None,
) -> LadderResult | None:
    """Place the right-sized stop next to our one larger stop, verify it, re-read, then cancel the old.

    ``move_to`` (PR-5b break-even) puts the new stop at a tighter trigger than the old one. The
    swap proof still refuses a looser trigger, a growing quantity and anything unverified.
    """
    from jarvise_assist.quick_live.fence import StopSwapProof
    from jarvise_assist.quick_live.protect_restore import _accept, _crossed, _verify_state

    if cp.mixed:
        from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

        handover_if_mixed(ctx, cp)
        return LadderResult("held", "mixed_exit")
    stop, algo_id, prior_attempt = prior
    resting = _resting_algo(cp, stop.order_id)
    status = "" if resting is None else str(resting.get("algoStatus") or "NEW").upper()
    if (
        stop.order_type != "STOP_MARKET"
        or not stop.reduce_only
        or stop.close_position
        or stop.working_type != "MARK_PRICE"
        or stop.qty is None
        or status != "NEW"
        or algo_id == ""
    ):
        emit(ctx, EVENT, "blocked", reason="swap_prior", target=stop.order_id)
        return _oversize(ctx, cp, [prior], "swap_prior")
    trigger = stop.trigger
    new_trigger = trigger if move_to is None else move_to
    if cp.mark is None or _crossed(cp.side, trigger, cp.mark) or _crossed(cp.side, new_trigger, cp.mark):
        # A stop at a crossed trigger is not cover; the restore and close rules own that.
        emit(ctx, EVENT, "blocked", reason="swap_mark", target=stop.order_id)
        return None
    if not checkpoint_usable(ctx, cp):
        return LadderResult("progress", "stale_checkpoint")
    proof = StopSwapProof(
        prior_attempt_id=prior_attempt,
        prior_client_id=stop.order_id,
        position_side=cp.side,
        prior_qty=stop.qty,
        prior_trigger=trigger,
        qty=target,
        trigger=new_trigger,
        bot_qty=cp.bot_qty,
        exchange_qty=cp.exchange_qty if cp.exchange_qty is not None else Decimal("0"),
        generation=cp.generation,
        trade_version=cp.trade_version,
        checkpoint_complete=cp.complete,
        owner_qty=cp.owner_qty,
    )
    index = next_leg_index(ctx.conn, ctx.intent_id, ctx.venue, ctx.account_fp, "sl", _SL_FLOOR)
    attempt_id, client_id = leg_ids(ctx.intent_id, "sl", index)
    side = closing_side(cp.side)
    from jarvise_assist.quick_live import protect_contract as contract

    sent = send_write(
        ctx,
        op=contract.Op.SWAP_STOP,
        cp=cp,
        qty=target,
        target=None,
        leg="sl",
        leg_gen=index,
        attempt_id=attempt_id,
        client_id=client_id,
        call=_algo_op(ctx, side, target, new_trigger, "STOP_MARKET", client_id),
        swap=proof,
    )
    verdict_result = _verdict(ctx, cp, sent)
    if verdict_result is not None:
        return verdict_result
    if sent.dry_run:
        emit(ctx, EVENT, "dry_run", leg="sl", qty=str(target), trigger=str(new_trigger))
        notify(ctx, "dry_run_write", once=True)
        return LadderResult("dry_run", "stop_swap")
    if not sent.sent:
        emit(ctx, EVENT, "stop_swap_refused", attempt_id=attempt_id, reason=sent.reason)
        if sent.reason not in _SWAP_QUIET and sent.reason.startswith("swap_"):
            notify(ctx, "stop_swap_blocked")
        return LadderResult("waiting", sent.reason)
    if sent.outcome == "REJECTED":
        # Terminal by the venue's own answer. The old stop is untouched and still covers.
        emit(ctx, EVENT, "stop_swap_rejected", attempt_id=attempt_id, code=sent.code)
        notify(ctx, "stop_swap_blocked")
        return LadderResult("waiting", "swap_rejected")
    verdict = "not_on_book"
    if sent.state in {"ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD"}:
        verdict = _verify_state(ctx, client_id, side, target, new_trigger)
    if verdict != "ok":
        # Possibly on the wire: both stops may rest. Never re-sent; the old one is kept.
        emit(ctx, EVENT, "stop_swap_unverified", attempt_id=attempt_id, verdict=verdict, state=sent.state)
        notify(ctx, "stop_swap_unproven")
        sync_attempts(ctx, ("sl",))
        return LadderResult("waiting", "swap_unverified")
    if sent.state == "UNKNOWN_HELD":
        _accept(ctx, attempt_id)
    emit(ctx, EVENT, "stop_swap_placed", attempt_id=attempt_id, qty=str(target), trigger=str(new_trigger))
    # Re-read before the cancel: the new stop must cover the fresh bot residual on its own.
    fresh = take_checkpoint(ctx)
    from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

    handed = handover_if_mixed(ctx, fresh)
    if handed is not None:
        return LadderResult(handed, "mixed_exit")
    placed = next((item for item in fresh.stops if item.order_id == client_id and not item.owner), None)
    if (
        not fresh.complete
        or fresh.snap is None
        or fresh.generation != cp.generation
        or placed is None
        or placed.qty != fresh.bot_qty
        or not _covers_alone(ctx, fresh, placed)
    ):
        emit(ctx, EVENT, "stop_swap_hold", reason=fresh.reason, attempt_id=attempt_id)
        return LadderResult("waiting", "swap_reread")
    done = _cancel_old_stop(ctx, fresh, stop, algo_id)
    if done is not None:
        # Both stops stay; the next look finds the exact one and retries the cancel only.
        return done
    emit(ctx, EVENT, "stop_resized", qty=str(target), attempt_id=attempt_id)
    if move_to is None:
        notify(ctx, "ladder_resized")
    return LadderResult("progress", "stop_swapped")


# --- take profits ----------------------------------------------------------------


def _plan_sizes(
    cp: Checkpoint, plan: Plan, legs: dict[str, LegState], f: _Filters, t1: Decimal, t2: Decimal
) -> tuple[Decimal, Decimal]:
    """``(tp1 qty, tp2 qty)`` the plan wants for the bot residual now. 0 means none."""
    from jarvise_assist.quick_execute import tp1_leg_qty

    bot = cp.bot_qty
    tp1 = Decimal("0")
    if not legs["tp1"].consumed:
        found, _refuse = tp1_leg_qty(
            bot,
            step=f.step,
            min_qty=f.min_qty,
            min_notional=f.min_notional,
            mark=t1,
            close_pct=plan.tp1_pct,
        )
        tp1 = found if found is not None else Decimal("0")
    tp2 = Decimal("0")
    if plan.tp2_r > 0 and plan.tp2_problem is None and not legs["tp2"].consumed:
        tp2 = floor_to_step(bot - tp1, f.step)
        if not _legal(tp2, t2, f):
            tp2 = Decimal("0")
    return tp1, tp2


def _tp_step(
    ctx: ProtectCtx, cp: Checkpoint, plan: Plan, legs: dict[str, LegState], f: _Filters
) -> LadderResult:
    t1 = _target(cp.side, plan, plan.tp1_r, f.tick)
    t2 = _target(cp.side, plan, plan.tp2_r, f.tick)
    want_tp1, want_tp2 = _plan_sizes(cp, plan, legs, f, t1, t2)
    wants = {"tp1": (want_tp1, t1), "tp2": (want_tp2, t2)}
    # 1. A resting TP of ours whose size or level no longer matches is cancelled first.
    for leg in _TP_LEGS:
        want, trigger = wants[leg]
        for client, algo_id, qty, at in legs[leg].live:
            if qty == want and at == trigger and len(legs[leg].live) == 1:
                continue
            done = _cancel(ctx, client, algo_id)
            if done is not None:
                return done
            emit(ctx, EVENT, "tp_cancelled", leg=leg, qty=str(qty), want=str(want))
            notify(ctx, "ladder_resized")
            return LadderResult("progress", f"{leg}_cancelled")
    # 2. Place what is missing. Resting plus new never exceeds the bot residual.
    resting = sum((qty for leg in _TP_LEGS for _c, _a, qty, _t in legs[leg].live), Decimal("0"))
    placed: list[str] = []
    for leg in _TP_LEGS:
        want, trigger = wants[leg]
        state = legs[leg]
        if want <= 0 or state.live or state.consumed or state.stopped:
            continue
        if resting + want > cp.bot_qty:
            emit(ctx, EVENT, "blocked", reason="tp_over_residual", leg=leg)
            continue
        if cp.mark is None or not on_profit_side(cp.side, trigger, cp.mark):
            # It would fire at once. No market-like exit is invented here.
            emit(ctx, EVENT, "skip", leg=leg, reason="tp_crossed", trigger=str(trigger))
            continue
        outcome = _place_tp(ctx, cp, leg, want, trigger)
        if outcome is not None:
            return outcome
        resting += want
        placed.append(leg)
    if placed:
        return LadderResult("progress", ",".join(placed))
    return LadderResult("done")


def _place_tp(
    ctx: ProtectCtx, cp: Checkpoint, leg: str, qty: Decimal, trigger: Decimal
) -> LadderResult | None:
    """Place one TP and prove it. None when it is on the book; a result to stop otherwise."""
    if not checkpoint_usable(ctx, cp):
        return LadderResult("progress", "stale_checkpoint")
    tag = _TAGS[leg]
    index = next_leg_index(ctx.conn, ctx.intent_id, ctx.venue, ctx.account_fp, tag, _TP_FLOOR)
    attempt_id, client_id = leg_ids(ctx.intent_id, tag, index)
    side = closing_side(cp.side)
    from jarvise_assist.quick_live import protect_contract as contract

    sent = send_write(
        ctx,
        op=contract.Op.PLACE_TP,
        cp=cp,
        qty=qty,
        target=None,
        leg=leg,
        leg_gen=index,
        attempt_id=attempt_id,
        client_id=client_id,
        call=_algo_op(ctx, side, qty, trigger, TP_TYPE, client_id),
    )
    verdict_result = _verdict(ctx, cp, sent)
    if verdict_result is not None:
        return verdict_result
    return _after_tp(ctx, sent, leg, client_id, side, qty, trigger)


def _verdict(ctx: ProtectCtx, cp: Checkpoint, sent: WriteResult) -> LadderResult | None:
    """The barrier's answer for a ladder write. None: the write went to the route and fence."""
    from jarvise_assist.quick_live import protect_contract as contract

    if sent.verdict == contract.REREAD:
        return LadderResult("progress", "stale_checkpoint")
    if sent.verdict == contract.HANDOVER:
        from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

        return LadderResult(handover_if_mixed(ctx, cp) or "held", "mixed_exit")
    if sent.verdict == contract.STALE_TASK:
        return LadderResult("blocked", "stale_task")
    return None


def _after_tp(
    ctx: ProtectCtx,
    sent: WriteResult,
    leg: str,
    client_id: str,
    side: str,
    qty: Decimal,
    trigger: Decimal,
) -> LadderResult | None:
    if sent.dry_run:
        emit(ctx, EVENT, "dry_run", leg=leg, qty=str(qty), trigger=str(trigger))
        notify(ctx, "dry_run_write", once=True)
        return LadderResult("dry_run", leg)
    if not sent.sent:
        emit(ctx, EVENT, "refused", attempt_id=sent.attempt_id, leg=leg, reason=sent.reason)
        return LadderResult("blocked", sent.reason)
    if sent.outcome == "REJECTED":
        # The attempt is terminal REJECTED, so this leg is never sent again.
        emit(ctx, EVENT, "tp_rejected", attempt_id=sent.attempt_id, leg=leg, code=sent.code)
        return LadderResult("progress", f"{leg}_rejected")
    verdict = "not_on_book"
    if sent.state in {"ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD"}:
        verdict = verify_tp(ctx, client_id, side, qty, trigger)
    if verdict == "ok":
        if sent.state == "UNKNOWN_HELD":
            from jarvise_assist.quick_live.protect_restore import _accept

            _accept(ctx, sent.attempt_id)
        emit(ctx, EVENT, "tp_placed", attempt_id=sent.attempt_id, leg=leg, qty=str(qty), trigger=str(trigger))
        return None
    # Possibly on the wire and not proven: wait for a terminal answer, never re-send.
    emit(ctx, EVENT, "tp_unverified", attempt_id=sent.attempt_id, leg=leg, verdict=verdict, state=sent.state)
    notify(ctx, "tp_unknown")
    sync_attempts(ctx, (leg,))
    return LadderResult("waiting", f"{leg}_unverified")


def verify_tp(ctx: ProtectCtx, client_id: str, side: str, qty: Decimal, trigger: Decimal) -> str:
    """Read the algo book up to ``quick_verify_reads`` times for exactly the TP we sent.

    ``ok``, ``not_on_book`` (read, not there) or ``read_error`` (no read was usable).
    Proof needs our client id, the closing side, ``TAKE_PROFIT_MARKET``,
    ``reduceOnly`` and no ``closePosition``, the trigger sent, and a quantity
    not below the quantity sent.
    """
    reads = ctx.settings.verify_reads
    gap_s = ctx.settings.verify_gap_ms / _MS_PER_S
    authoritative = False
    for index in range(reads):
        if index:
            ctx.sleep(gap_s)
        from jarvise_assist.quick_live import protect_contract as contract

        book = contract.snapshot(ctx, algos_only=True)
        if book is None:
            continue
        algos = book.algos
        authoritative = True
        for row in list(algos or []):
            if not isinstance(row, dict) or str(row.get("clientAlgoId") or "") != client_id:
                continue
            kind = str(row.get("orderType") or row.get("type") or "").upper()
            row_qty = decimal_or_none(row.get("quantity"))
            row_trigger = decimal_or_none(row.get("triggerPrice"))
            if (
                kind == TP_TYPE
                and str(row.get("side") or "").upper() == side
                and _truth(row.get("reduceOnly"))
                and not _truth(row.get("closePosition"))
                and row_qty is not None
                and row_qty >= qty
                and row_trigger == trigger
            ):
                return "ok"
    return "not_on_book" if authoritative else "read_error"


def _truth(value: object) -> bool:
    if type(value) is bool:
        return value
    return str(value).strip().lower() == "true"


# --- shared write pieces -----------------------------------------------------------


def _algo_op(
    ctx: ProtectCtx, side: str, qty: Decimal, trigger: Decimal, order_type: str, client_id: str
) -> Any:
    def call(writer: Any, dispatch: Any) -> dict[str, Any]:
        if dispatch is None:
            return writer.place_algo_stop(
                symbol=ctx.symbol,
                side=side,
                qty=qty,
                trigger=trigger,
                order_type=order_type,
                client_id=client_id,
            )
        return writer.place_algo_stop(
            symbol=ctx.symbol,
            side=side,
            qty=qty,
            trigger=trigger,
            order_type=order_type,
            client_id=client_id,
            dispatch=dispatch,
        )

    return call


def _cancel(ctx: ProtectCtx, client_id: str, algo_id: str) -> LadderResult | None:
    """Cancel one of our resting algo orders and prove it terminal. None when proven."""
    from jarvise_assist.quick_live.protect_settle import _cancel_one

    if algo_id == "":
        emit(ctx, EVENT, "blocked", reason="no_algo_id", target=client_id)
        return LadderResult("blocked", "no_algo_id")
    sent = _cancel_one(ctx, client_id, "algo", algo_id)
    if sent.dry_run:
        emit(ctx, EVENT, "dry_run", leg="cancel", target=client_id)
        return LadderResult("dry_run", "cancel")
    if not sent.sent:
        emit(ctx, EVENT, "refused", attempt_id=sent.attempt_id, leg="cancel", reason=sent.reason)
        return LadderResult("blocked", sent.reason)
    sync_attempts(ctx, _SYNC_LEGS)
    row = ctx.conn.execute(
        """
        SELECT state, terminal_outcome FROM assist_quick_attempt
        WHERE intent_id=? AND client_order_id=? AND leg IN ('sl', 'tp1', 'tp2')
        """,
        (ctx.intent_id, client_id),
    ).fetchone()
    if row is None or str(row["state"]) != "TERMINAL":
        # Not proven terminal: no replacement this pass, the next pass asks again.
        emit(ctx, EVENT, "wait", reason="cancel_unproven", target=client_id)
        return LadderResult("waiting", "cancel_unproven")
    return None


__all__ = ["EVENT", "LadderResult", "TP_TYPE", "ladder_due", "run_ladder", "verify_tp"]
