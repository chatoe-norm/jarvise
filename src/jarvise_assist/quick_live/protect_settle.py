"""SETTLING, SETTLE_PENDING, release, detach, quarantine, legacy re-arm (spec §3.3).

Cancellation ownership is the attempt table: an order is ours to cancel only
when one of this intent's attempt rows carries its client id. An order with the
``jv-`` shape and no such row is the owner's or Main's and is never touched.

Nothing here frees risk by guessing. A cancel that is not proven terminal by a
query leaves SETTLE_PENDING in place, with the reservation, and every pass
asks again. A late fill is closed or protected per ``quick_late_fill_action``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live.guard_core import CLOSE, REPLACE_STOP, RESUME, decide
from jarvise_assist.quick_live.order_answer import validate_answer
from jarvise_assist.quick_live.protect_close import close_bot, set_state
from jarvise_assist.quick_live.protect_core import (
    Checkpoint,
    ProtectCtx,
    WriteResult,
    _guard_module,
    _trade_cursor,
    emit,
    leg_ids,
    next_leg_index,
    notify,
    send_write,
    stored_intent_state,
    sync_attempts,
    take_checkpoint,
)

logger = logging.getLogger(__name__)

_MS_PER_MIN = 60_000
_CANCEL_FLOOR = 1
_OPEN_STATES = ("ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD")
_IN_FLIGHT = ("RECORDED", "SENT")
_ENTRY_LEGS = ("entry", "limit")
_TP_LEGS = ("tp1", "tp2")
_STOP_LEGS = ("sl",)
_EXIT_LEGS = ("close", "trim")
_ALGO_LEGS = frozenset({"sl", "tp1", "tp2"})
_SETTLE_STATES = frozenset({"EXITING", "SETTLING", "SETTLE_PENDING"})
_HOLD_STATES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED"})


@dataclass(frozen=True)
class SettleResult:
    """``status``: cleaned, open, restoring, pending, quarantined, late_closed, blocked."""

    status: str
    detail: str = ""


def run_settle(ctx: ProtectCtx) -> SettleResult:
    """One settle pass (§3.3 steps 1 to 7). Safe to repeat: every step reads before it writes.

    Order of evidence, strongest first:

    1. a confirmed sign flip or ambiguity is handled before any restore or
       late-fill write (detach or quarantine, ``hold_for_evidence``);
    2. an entry remainder that is not proven terminal, or entry quantity the
       ledger has not accounted for, keeps SETTLE_PENDING with every stop, the
       reservation and the risk;
    3. a bot residual above zero is a LATE FILL only when fresh attributed
       entry fills (ingested after this settle began) or the entry's final
       ``executedQty`` prove it. Only then does ``quick_late_fill_action``
       apply. Any other residual (a partial close, a TP1 exit) is returned to
       OPEN when protected and re-protected when not, never closed for being open;
    4. residual zero cancels our remaining TPs and stop and cleans up.
    """
    ctx.cancelled_targets.clear()
    _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    if contract.obligation_open(ctx.conn, ctx.intent_id):
        return _serviced(ctx)
    released = stored == "RELEASED_OPEN"
    if released:
        return _settle_released(ctx)
    if stored not in {"SETTLING", "SETTLE_PENDING"}:
        set_state(ctx, "SETTLING", flat=False)
    # The ledger watermark when this settle began. Entry fills ingested after it
    # are "not yet accounted for" in the sense of §3.3 step 4.
    floor = _settle_floor(ctx)
    if ctx.route.allowed:
        cancel_own(ctx, _ENTRY_LEGS)
    sync_attempts(ctx, _ENTRY_LEGS)
    cp = take_checkpoint(ctx)
    held = hold_for_evidence(ctx, cp)
    if held is not None:
        if held.status == "unconfirmed":
            return _pending(ctx, "evidence_unconfirmed")
        return SettleResult(held.status, held.detail)
    entries_open = bool(_attempts(ctx, _ENTRY_LEGS, _OPEN_STATES + _IN_FLIGHT))
    if not cp.complete or cp.snap is None:
        return _pending(ctx, "entry_open" if entries_open else cp.reason)
    if contract.classify(cp) is contract.Ownership.MIXED:
        return SettleResult(contract.handover(ctx, cp), "mixed_exit")
    accounted = _entry_accounted(ctx, cp.side)
    cp = take_checkpoint(ctx)
    if not cp.complete or cp.snap is None or cp.flip:
        return _pending(ctx, "reread")
    if contract.classify(cp) is contract.Ownership.MIXED:
        return SettleResult(contract.handover(ctx, cp), "mixed_exit")
    late_qty = _late_entry_qty(ctx, cp.side, floor)
    if cp.bot_qty > 0:
        return _residual(ctx, cp, entries_open=entries_open, accounted=accounted, late_qty=late_qty)
    if entries_open or accounted is not True:
        why = (
            "entry_open" if entries_open else ("entry_unknown" if accounted is None else "entry_unaccounted")
        )
        return _pending(ctx, why)
    if ctx.route.allowed:
        cancel_own(ctx, _TP_LEGS + _STOP_LEGS)
    sync_attempts(ctx, _TP_LEGS + _STOP_LEGS + _EXIT_LEGS + ("cancel",))
    if _attempts(ctx, _TP_LEGS + _STOP_LEGS, _OPEN_STATES + _IN_FLIGHT):
        return _pending(ctx, "cancel_open")
    # A zero residual read is not proof that the order which produced it is
    # finished: a close or trim with no final answer may still be working, or
    # may still fill (§3.3 step 7, completion rules). Keep the reservation.
    if _attempts(ctx, _EXIT_LEGS, _OPEN_STATES + _IN_FLIGHT):
        return _pending(ctx, "exit_order_open")
    # Every owned order, by exact id. A missing answer is never proof.
    snap = contract.snapshot(ctx)
    if not contract.all_owned_proven(ctx, snap, prove=True):
        if ctx.route.allowed and snap is not None:
            contract.cancel_live(ctx, snap)
        return _pending(ctx, "leftover_orders")
    cp = take_checkpoint(ctx)
    if not contract.is_final(ctx, cp) or cp.bot_qty != 0:
        if contract.is_final(ctx, cp) and contract.classify(cp) is contract.Ownership.MIXED:
            return SettleResult(contract.handover(ctx, cp), "mixed_exit")
        return _pending(ctx, "reread")
    refused = _to(
        ctx,
        "CLEANED",
        cp=cp,
        reason="settled",
        flat=cp.exchange_qty == 0,
        events=(("protect_settle", {"step": "cleaned", "exchange_qty": str(cp.exchange_qty)}),),
    )
    if refused is not None:
        return SettleResult("pending", refused)
    return SettleResult("cleaned")


def _settle_released(ctx: ProtectCtx) -> SettleResult:
    """RELEASED_OPEN stays held until the venue is flat, then leftover orders of ours go.

    Owner quantity after a release is the owner's to close. An unattributed
    flatten can make the ownership checkpoint incomplete; a known venue
    position of zero is still enough to cancel leftover bot orders (the
    ``flat_seen`` obligation) and clean. Never set OPEN from RELEASED_OPEN.
    """
    from jarvise_assist.quick_live import protect_mixed_exit

    if contract.obligation_open(ctx.conn, ctx.intent_id):
        return _serviced(ctx)
    cp = take_checkpoint(ctx)
    flat = cp.exchange_qty is not None and cp.exchange_qty == 0
    if flat or protect_mixed_exit.mixed_release_episode(ctx.conn, ctx.intent_id):
        protect_mixed_exit._alert_released_leftovers(ctx)
    if contract.obligation_open(ctx.conn, ctx.intent_id):
        return _serviced(ctx)
    if not flat:
        return SettleResult("pending", "released_open")
    snap = contract.snapshot(ctx)
    if not contract.all_owned_proven(ctx, snap, prove=True):
        contract.open_obligation(ctx, "flat_seen")
        _serviced(ctx)
        return SettleResult("pending", "leftover_orders")
    if _attempts(ctx, _ENTRY_LEGS + _TP_LEGS + _STOP_LEGS, _OPEN_STATES + _IN_FLIGHT):
        return SettleResult("pending", "cancel_open")
    if _attempts(ctx, _EXIT_LEGS, _OPEN_STATES + _IN_FLIGHT):
        return SettleResult("pending", "exit_order_open")
    if contract._ack_needed(ctx):
        return SettleResult("pending", "owner_ack_needed")
    cp = take_checkpoint(ctx)
    # Ownership stays fail-closed: a known venue zero may cancel leftovers, but
    # CLEANED still needs a complete checkpoint.
    if not cp.complete or cp.exchange_qty != 0:
        return SettleResult("pending", cp.reason or "incomplete")
    refused = _to(
        ctx,
        "CLEANED",
        cp=cp,
        reason="released_flat",
        flat=True,
        events=(("protect_settle", {"step": "cleaned", "exchange_qty": str(cp.exchange_qty)}),),
    )
    if refused is not None:
        return SettleResult("pending", refused)
    contract._alert_cleared(ctx)
    return SettleResult("cleaned")


def _serviced(ctx: ProtectCtx) -> SettleResult:
    """Run the open obligation's cleanup and report it as a settle result."""
    result = contract.service_obligation(ctx)
    if result.status in {"cleaned", "cleared"}:
        return SettleResult(
            "cleaned" if result.status == "cleaned" else "pending", result.detail or result.status
        )
    if result.status == "waiting" and result.detail in {"unproven", "snapshot", "reappeared"}:
        return SettleResult("pending", "leftover_orders")
    return SettleResult("pending", result.detail or result.status)


def _to(
    ctx: ProtectCtx,
    state: str,
    *,
    cp: Checkpoint | None = None,
    reason: str,
    events: Any = (),
    obligation: str | None = None,
    flat: bool | None = None,
) -> str | None:
    """One lifecycle write through the contract. The refusal reason, or None when written."""
    try:
        contract.transition(ctx, state, cp=cp, reason=reason, events=events, obligation=obligation, flat=flat)
    except contract.TransitionRefused as refused:
        emit(ctx, contract.CONTRACT_EVENT, "transition_refused", reason=refused.reason, to=state)
        return refused.reason
    return None


def _residual(
    ctx: ProtectCtx,
    cp: Checkpoint,
    *,
    entries_open: bool,
    accounted: bool | None,
    late_qty: Decimal,
) -> SettleResult:
    """The bot still holds quantity while settling. Decide late fill, protected partial or uncovered."""
    if cp.snap is None:
        return _pending(ctx, "no_snapshot")
    kinds = {item.kind for item in decide(cp.snap, ctx.core)}
    protected = RESUME in kinds
    # The entry remainder is not proven terminal, or the venue executed more
    # than the ledger holds, or that could not be asked: stay SETTLE_PENDING.
    waiting = entries_open or accounted is not True
    wait_reason = (
        "entry_open" if entries_open else ("entry_unknown" if accounted is None else "entry_unaccounted")
    )
    late = late_qty > 0 or accounted is False
    if late:
        emit(
            ctx,
            "protect_settle",
            "late_fill",
            qty=str(cp.bot_qty),
            late_qty=str(late_qty),
            action=ctx.settings.late_fill_action,
        )
        notify(ctx, "late_fill")
        if ctx.settings.late_fill_action == "close" or _sl_fired(ctx):
            # ``protect`` is not allowed after the stop fired: the plan that
            # justified the entry is over (§3.3 step 4).
            outcome = close_bot(ctx, "late_fill")
            return SettleResult("late_closed" if outcome.status == "closed" else "blocked", outcome.detail)
    if protected:
        if waiting:
            # The stop covers the residual; the remainder is still unproven, so
            # the reservation and the symbol stay held.
            return _pending(ctx, wait_reason)
        refused = _to(
            ctx,
            "OPEN",
            cp=cp,
            reason="open_protected",
            flat=False,
            events=(("protect_settle", {"step": "open_protected"}),),
        )
        if refused is not None:
            return SettleResult("blocked", refused)
        return SettleResult("open")
    from jarvise_assist.quick_live.protect_restore import restore_stop

    if CLOSE in kinds:
        outcome = close_bot(ctx, "crossed")
        return SettleResult("closing", outcome.status)
    if REPLACE_STOP in kinds:
        if not waiting:
            refused = _to(ctx, "OPEN", cp=cp, reason="restoring", flat=False)
            if refused is not None:
                return SettleResult("blocked", refused)
        placed = restore_stop(ctx)
        return SettleResult("restoring", placed.status)
    return _pending(ctx, "unprotected_unexplained")


def _settle_floor(ctx: ProtectCtx) -> int:
    """Trade id from which entry fills count as late for the current settle.

    The first pass of a settle records ``begin`` with the ledger's next trade
    id. ``cleaned`` and ``open_protected`` end a settle, so a later exit of the
    same intent starts a new floor.
    """
    rows = ctx.conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='protect_settle' ORDER BY id",
        (ctx.intent_id,),
    ).fetchall()
    floor: int | None = None
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict):
            continue
        step = detail.get("step")
        if step in {"cleaned", "open_protected"}:
            floor = None
        elif step == "begin" and type(detail.get("floor")) is int:
            floor = int(detail["floor"])
    if floor is not None:
        return floor
    begun = _trade_cursor(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol) or 0
    emit(ctx, "protect_settle", "begin", floor=begun)
    return begun


def _entry_fill_qty(ctx: ProtectCtx, side: str, floor: int = 0) -> Decimal:
    """Quantity the ledger attributed to this intent that ADDED to the ``side`` position.

    Selected by sign, not by the stored leg label: the bot only adds to a
    position through its entry, so an attributed fill in the entry direction
    is an entry fill. ``floor`` limits it to trades from that id on.
    """
    rows = ctx.conn.execute(
        """
        SELECT qty_signed FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND trade_id>=?
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, floor),
    ).fetchall()
    total = Decimal("0")
    for row in rows:
        try:
            signed = Decimal(str(row["qty_signed"]))
        except (ArithmeticError, ValueError):
            continue
        if (signed > 0) == (side == "long") and signed != 0:
            total += abs(signed)
    return total


def _late_entry_qty(ctx: ProtectCtx, side: str, floor: int) -> Decimal:
    """Entry-direction quantity attributed from trade ``floor`` on: fresh since this settle began."""
    return _entry_fill_qty(ctx, side, floor)


def _entry_accounted(ctx: ProtectCtx, side: str) -> bool | None:
    """True when the venue's final entry ``executedQty`` is held by the ledger.

    False: the venue executed more than the ledger has attributed (a late fill
    not yet ingested). None: it could not be asked, or an answer was malformed;
    that is unknown, never accounted. An answer with no ``executedQty`` field
    carries no quantity and is skipped.
    """
    rows = ctx.conn.execute(
        """
        SELECT client_order_id, exchange_order_id FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg IN ('entry','limit')
          AND state NOT IN ('ABORTED','PLANNED')
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id),
    ).fetchall()
    if not rows:
        return True
    guard = _guard_module()
    executed = Decimal("0")
    for row in rows:
        answer, ok = guard._call(
            ctx.reader.query_order,
            symbol=ctx.symbol,
            orig_client_order_id=str(row["client_order_id"]),
            timeout_s=ctx.settings.read_timeout_s,
        )
        if not ok:
            return None
        if answer is None:
            continue
        if (
            not isinstance(answer, dict)
            or validate_answer(
                answer,
                ctx.symbol,
                algo=False,
                client_id=str(row["client_order_id"]),
                exchange_id=row["exchange_order_id"],
            )
            is None
        ):
            return None
        raw = answer.get("executedQty")
        if raw is None:
            continue
        try:
            value = Decimal(str(raw))
        except (ArithmeticError, ValueError):
            return None
        if not value.is_finite() or value < 0:
            return None
        executed += value
    return executed <= _entry_fill_qty(ctx, side)


def _sl_fired(ctx: ProtectCtx) -> bool:
    """True when a stop of this intent filled: the plan that justified a late entry fill is over."""
    fill = ctx.conn.execute(
        """
        SELECT 1 FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg='sl' LIMIT 1
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id),
    ).fetchone()
    if fill is not None:
        return True
    attempt = ctx.conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg='sl'
          AND terminal_outcome='FILLED' LIMIT 1
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id),
    ).fetchone()
    return attempt is not None


# --- evidence classes: detach and quarantine ---------------------------------

EVIDENCE_FLIP = "flip"
EVIDENCE_AMBIGUOUS = "ambiguous"
EVIDENCE_OWNER = "owner_only"
# Checkpoint reasons that mean the ledger and the position contradict each
# other after a complete ingest (``ledger_position_mismatch``: the trades do not
# explain the position, so lineage is unclear and the spec says quarantine).
# Anything else incomplete (a pending fill, a failed read, a newer trade, a
# budget breach) is a wait, not a contradiction.
_AMBIGUOUS_REASONS = frozenset({"bot_above_position", "conflict", "ledger_position_mismatch"})


def evidence_class(cp: Checkpoint, *, owner_only: bool = False) -> str | None:
    """``flip``, ``owner_only``, ``ambiguous`` or None for one checkpoint. One checkpoint is only a claim.

    A flip needs a complete checkpoint where the ledger holds bot quantity on
    one side and the venue shows a nonzero position on the other. The signed
    position alone proves nothing: it can be the owner's trade on top of ours.

    ``owner_only`` (a complete checkpoint where the ledger explains the venue
    position and shows no bot quantity at all) is a class only for the evidence
    task. Settle, restore and close treat that case as their own and must not be
    redirected, so they never ask for it.
    """
    if cp.complete:
        if (
            owner_only
            and cp.bot_qty == 0
            and cp.exchange_qty is not None
            and cp.exchange_qty > 0
            and cp.exchange_side is not None
        ):
            return EVIDENCE_OWNER
        if (
            cp.flip
            and cp.bot_qty > 0
            and cp.exchange_qty is not None
            and cp.exchange_qty > 0
            and cp.exchange_side is not None
            and cp.exchange_side != cp.side
        ):
            return EVIDENCE_FLIP
        return None
    if cp.reason in _AMBIGUOUS_REASONS:
        return EVIDENCE_AMBIGUOUS
    return None


def hold_for_evidence(ctx: ProtectCtx, first: Checkpoint, *, owner_only: bool = False) -> HoldResult | None:
    """Act on confirmed evidence only. None means no evidence class, carry on.

    The class must be seen twice, ``quick_verify_gap_ms`` apart, with the same
    ledger watermark and (for a flip or owner-only position) the same
    quantities. Then: a flip or an owner-only position detaches the intent (our
    entry and TP orders go, never a market close), an ambiguity quarantines it.
    A first sighting that the second read does not repeat returns
    ``unconfirmed``: no state change, no write this pass, protection and
    reservation untouched.
    """
    kind = evidence_class(first, owner_only=owner_only)
    if kind is None:
        return None
    version = ctx.trade_version
    ctx.sleep(ctx.settings.verify_gap_ms / 1000)
    second = take_checkpoint(ctx)
    repeated = (
        evidence_class(second, owner_only=owner_only) == kind
        and ctx.trade_version == version
        and second.generation == first.generation
        and second.exchange_qty == first.exchange_qty
        and second.bot_qty == first.bot_qty
        and second.exchange_side == first.exchange_side
        and (kind != EVIDENCE_AMBIGUOUS or second.reason == first.reason)
    )
    if not repeated:
        emit(ctx, "protect_hold", "evidence_unconfirmed", evidence=kind, reason=first.reason)
        return HoldResult("unconfirmed", kind)
    emit(ctx, "protect_hold", "evidence_confirmed", evidence=kind, reason=second.reason)
    if kind in {EVIDENCE_FLIP, EVIDENCE_OWNER}:
        return detach_intent(ctx, cp=second)
    result = quarantine_intent(ctx, second.reason)
    return HoldResult(result.status, result.detail)


def run_evidence(ctx: ProtectCtx) -> HoldResult:
    """The evidence task: look once, act only on a confirmed class. Writes nothing otherwise."""
    _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    if stored not in {"OPEN", "PROTECTED"}:
        return HoldResult("refused", "state")
    cp = take_checkpoint(ctx)
    from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

    handed = handover_if_mixed(ctx, cp)
    if handed is not None:
        return HoldResult(handed, "mixed_exit")
    held = hold_for_evidence(ctx, cp, owner_only=True)
    if held is None:
        return HoldResult("none", cp.reason)
    return held


def _pending(ctx: ProtectCtx, reason: str) -> SettleResult:
    """Keep SETTLE_PENDING. Alert after N passes and loudly after the long bound. Never releases."""
    set_state(ctx, "SETTLE_PENDING", flat=False)
    passes, first_ms = _pending_history(ctx)
    emit(ctx, "protect_settle", "pending", reason=reason, passes=passes + 1)
    if passes + 1 >= ctx.settings.settle_alert_passes:
        notify(ctx, "settle_pending")
    start = first_ms if first_ms is not None else ctx.now_ms()
    if ctx.now_ms() - start >= ctx.settings.settle_max_min * _MS_PER_MIN:
        notify(ctx, "settle_stuck")
    return SettleResult("pending", reason)


def _pending_history(ctx: ProtectCtx) -> tuple[int, int | None]:
    rows = ctx.conn.execute(
        "SELECT detail_json, created_at_ms FROM assist_quick_event WHERE intent_id=? AND kind='protect_settle' ORDER BY id",
        (ctx.intent_id,),
    ).fetchall()
    count = 0
    first: int | None = None
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict):
            continue
        step = detail.get("step")
        if step in {"cleaned", "open_protected"}:
            count, first = 0, None
        elif step == "pending":
            count += 1
            if first is None:
                first = int(row["created_at_ms"])
    return count, first


def _attempts(ctx: ProtectCtx, legs: tuple[str, ...], states: tuple[str, ...]) -> list[sqlite3.Row]:
    leg_marks = ",".join("?" for _ in legs)
    state_marks = ",".join("?" for _ in states)
    return ctx.conn.execute(
        f"""
        SELECT attempt_id, leg, client_order_id, exchange_order_id, state FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=?
          AND leg IN ({leg_marks}) AND state IN ({state_marks})
        ORDER BY created_at_ms, attempt_id
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, *legs, *states),
    ).fetchall()


def cancel_own(ctx: ProtectCtx, legs: tuple[str, ...]) -> int:
    """Cancel live owned orders of ``legs`` (the owned-order registry, never a cancel attempt).

    Returns how many cancels were sent. An order that is not resting is left to
    ``sync_attempts`` and the exact-id proofs.
    """
    # A terminal placement can have a newer live sighting.
    if not any(order.leg in legs for order in contract.ctx_owned(ctx)):
        return 0
    snap = contract.snapshot(ctx)
    if snap is None:
        return 0
    contract.reconcile_cancels(ctx, snap)
    owned = [order for order in contract.ctx_owned(ctx) if order.leg in legs]
    sent_count = 0
    for item in contract.sightings(owned, snap)[0]:
        result = contract.cancel_owned(ctx, item.order, item.row)
        if result is None:
            continue
        if result.sent:
            sent_count += 1
        elif not result.dry_run:
            emit(ctx, "protect_settle", "cancel_refused", attempt_id=result.attempt_id, reason=result.reason)
    return sent_count


def _cancel_one(
    ctx: ProtectCtx,
    target: str,
    kind: str,
    exchange_id: str,
    *,
    order: contract.OwnedOrder | None = None,
) -> WriteResult:
    """One DELETE through ``send_write`` (CANCEL). The cancel attempt records both target ids."""
    index = next_leg_index(ctx.conn, ctx.intent_id, ctx.venue, ctx.account_fp, "x", _CANCEL_FLOOR)
    attempt_id, client_id = leg_ids(ctx.intent_id, "x", index)
    algo = kind == "algo"
    owned = order
    if owned is None:
        owned = contract.find_owned(
            ctx,
            kind="algo" if algo else "regular",
            exchange_id=exchange_id,
            client_id=target if target != exchange_id else None,
        )
    if owned is not None and owned.exchange_id is None:
        stored = contract._store(exchange_id, algo=algo)
        owned = replace(owned, exchange_id=stored)

    def op(writer: Any, dispatch: Any) -> Any:
        if algo:
            if dispatch is None:
                return writer.cancel_algo(symbol=ctx.symbol, algo_id=exchange_id)
            return writer.cancel_algo(symbol=ctx.symbol, algo_id=exchange_id, dispatch=dispatch)
        if dispatch is None:
            return writer.cancel_order(symbol=ctx.symbol, order_id=exchange_id)
        return writer.cancel_order(symbol=ctx.symbol, order_id=exchange_id, dispatch=dispatch)

    if owned is not None:
        if owned.key in ctx.cancelled_targets:
            return WriteResult(False, None, None, "already_cancelled", attempt_id)
        if owned.bare_id != exchange_id or owned.kind != ("algo" if algo else "regular"):
            return WriteResult(False, None, None, "target_mismatch", attempt_id)
    sent = send_write(
        ctx,
        op=contract.Op.CANCEL,
        cp=None,
        qty=None,
        target=owned,
        leg="cancel",
        leg_gen=index,
        attempt_id=attempt_id,
        client_id=client_id,
        call=op,
        target_client_id=(owned.client_id if owned is not None else None) or target,
    )
    if owned is not None and sent.sent:
        ctx.cancelled_targets.add(owned.key)
    return sent


def _quarantine(ctx: ProtectCtx, reason: str, *, open_orders: int = 0) -> SettleResult:
    refused = _to(
        ctx,
        "QUARANTINED",
        reason=reason,
        flat=False,
        events=(("protect_hold", {"step": "quarantine", "reason": reason, "open_orders": open_orders}),),
    )
    if refused is not None:
        return SettleResult("blocked", refused)
    notify(ctx, "quarantine_hold")
    return SettleResult("quarantined", reason)


def quarantine_intent(ctx: ProtectCtx, reason: str) -> SettleResult:
    """Hold the intent: fresh management stops, protection and risk stay, the owner is told.

    Only our own non-protective orders (entry remainder, TPs) are cancelled, and
    only through ``send_write``. The state is set at once, because blocking
    further management is the point; a cancel not proven terminal is recorded
    (``open``) and settled when the position is flat (``released_flat``).
    """
    if ctx.route.allowed:
        cancel_own(ctx, _ENTRY_LEGS + _TP_LEGS)
    sync_attempts(ctx, _ENTRY_LEGS + _TP_LEGS + ("cancel",))
    left = _attempts(ctx, _ENTRY_LEGS + _TP_LEGS, _OPEN_STATES + _IN_FLIGHT)
    return _quarantine(ctx, reason, open_orders=len(left))


@dataclass(frozen=True)
class HoldResult:
    """``status``: released, pending (cancel not yet proven terminal), detached, rearmed, refused."""

    status: str
    detail: str = ""


def release_intent(ctx: ProtectCtx) -> HoldResult:
    """Owner takes the trade but the stop stays. Our TP and remainder orders are cancelled.

    Refused unless a fresh complete checkpoint shows the bot quantity already
    covered: releasing an unprotected position would leave it with no stop. The
    class comes from a final checkpoint taken after the cancels and proofs (I2):
    BOT_ONLY releases and records ``released_qty``, ``released_side`` and the kept
    stop; MIXED starts the mixed exit and ends the request ``superseded_mixed``.
    """
    ctx.cancelled_targets.clear()
    cp = take_checkpoint(ctx)
    if not cp.complete or cp.snap is None:
        emit(ctx, "protect_hold", "refused", reason=cp.reason)
        notify(ctx, "unprotected_blocked")
        return HoldResult("refused", cp.reason)
    if contract.classify(cp) is contract.Ownership.MIXED:
        return _supersede(ctx, cp)
    if cp.bot_qty > 0 and RESUME not in {item.kind for item in decide(cp.snap, ctx.core)}:
        emit(ctx, "protect_hold", "refused", reason="unprotected")
        notify(ctx, "unprotected_blocked")
        return HoldResult("refused", "unprotected")
    work = _ENTRY_LEGS + _TP_LEGS
    if ctx.route.allowed:
        cancel_own(ctx, work)
    sync_attempts(ctx, work + ("cancel",))
    left = len(_attempts(ctx, work, _OPEN_STATES + _IN_FLIGHT))
    if not left:
        snap = contract.snapshot(ctx)
        owned = contract.ctx_owned(ctx)
        live_stops = {item.order.key for item in contract.sightings(owned, snap)[0] if item.order.leg == "sl"}
        if not contract.all_owned_proven(ctx, snap, prove=True, keep=lambda order: order.key in live_stops):
            left = 1
    if left:
        # A cancel that is not proven terminal by a query is not a release. The
        # stop and the reservation stay, the state stays OPEN, and the request
        # stays open: ``pending_owner_request`` hands the next pass back here.
        why = "no_route" if not ctx.route.allowed else "cancel_open"
        emit(ctx, "protect_hold", "release_pending", reason=why, open=left)
        notify(ctx, "release_pending")
        return HoldResult("pending", why)
    final = take_checkpoint(ctx)
    if not contract.is_final(ctx, final) or final.snap is None:
        emit(ctx, "protect_hold", "refused", reason=final.reason or "reread")
        notify(ctx, "unprotected_blocked")
        return HoldResult("refused", final.reason or "reread")
    ownership = contract.classify(final)
    if ownership is contract.Ownership.MIXED:
        return _supersede(ctx, final)
    if ownership is not contract.Ownership.BOT_ONLY or RESUME not in {
        item.kind for item in decide(final.snap, ctx.core)
    }:
        emit(ctx, "protect_hold", "refused", reason="unprotected")
        notify(ctx, "unprotected_blocked")
        return HoldResult("refused", "unprotected")
    owned = contract.ctx_owned(ctx)
    kept = contract.sightings(owned, contract.VenueSnapshot((), final.algos))[0]
    retained = sorted({item.order.client_id or "" for item in kept if item.order.leg == "sl"} - {""})
    refused = _to(
        ctx,
        "RELEASED_OPEN",
        cp=final,
        reason="owner_release",
        flat=False,
        events=(
            (
                "protect_hold",
                {
                    "step": "released",
                    "reason": "owner",
                    "released_qty": None if final.exchange_qty is None else str(final.exchange_qty),
                    "released_side": final.exchange_side,
                    "retained_stop": retained,
                },
            ),
        ),
    )
    if refused is not None:
        return HoldResult("refused", refused)
    notify(ctx, "released")
    return HoldResult("released")


def _supersede(ctx: ProtectCtx, cp: Checkpoint) -> HoldResult:
    """A release request on a MIXED position: the mixed exit starts and the request ends."""
    from jarvise_assist.quick_live.protect_mixed_exit import handover_mixed

    emit(ctx, "protect_hold", "refused", reason="superseded_mixed")
    handed = handover_mixed(ctx, cp)
    return HoldResult("refused", "superseded_mixed" if handed.status != "blocked" else handed.detail)


def run_owner_request(ctx: ProtectCtx) -> HoldResult:
    """Carry out the open owner request, if any: release, or a legacy re-arm.

    The first run of a release request checks the generation and ledger
    watermark the owner saw; a changed one ends the request as stale, and the
    owner taps again on a fresh card. A ``release_pending`` request is not
    re-validated, since the owner already approved this exact release.
    """
    from jarvise_assist.quick_live.owner_actions import pending_owner_request

    request = pending_owner_request(ctx.conn, ctx.intent_id)
    if request is None:
        return HoldResult("refused", "no_request")
    op, detail, first = request
    stored_id, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    if stored_id != ctx.intent_id:
        emit(ctx, "protect_hold", "refused", reason="intent")
        return HoldResult("refused", "intent")
    if op == "rearm":
        # Cleanup is never gated by the owner request: it runs first, and a rearm
        # waits while anything of ours is still owed.
        if contract.obligation_open(ctx.conn, ctx.intent_id):
            waiting = _rearm_waiting(ctx)
            contract.service_obligation(ctx)
            return waiting
        else:
            _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
            from jarvise_assist.quick_live.protect_mixed_exit import (
                cancel_released_leftovers,
                mixed_release_episode,
            )

            if stored == "RELEASED_OPEN" and mixed_release_episode(ctx.conn, ctx.intent_id):
                cancel_released_leftovers(ctx)
        return rearm_legacy(ctx, confirm=True)
    if stored not in {"OPEN", "PROTECTED"}:
        emit(ctx, "protect_hold", "refused", reason="state")
        return HoldResult("refused", "state")
    if first:
        generation = detail.get("generation")
        version = detail.get("version")
        fresh = False
        if type(generation) is int and (version is None or type(version) is int):
            fresh = callback_is_fresh(
                ctx.conn,
                venue=ctx.venue,
                account_fp=ctx.account_fp,
                symbol=ctx.symbol,
                generation=generation,
                trade_version=version,
            )
        if not fresh:
            emit(ctx, "protect_hold", "request_stale")
            notify(ctx, "stale_request")
            return HoldResult("refused", "stale")
    return release_intent(ctx)


def detach_intent(ctx: ProtectCtx, cp: Checkpoint | None = None) -> HoldResult:
    """The owner takes over. Our entry and TP orders go; our stop stays unless it would close owner quantity.

    Cancels reach the venue only through ``send_write`` (mode, lease, fence) and
    only for orders an attempt row of this intent names. ``DETACHED`` is set once
    every cancel is proven terminal by a query; until then the result is
    ``pending``, the state is unchanged, and the next pass asks again.

    The stop is protective. A sign flip alone does not remove it: a reduce-only
    stop in the bot's direction cannot add to the owner's opposite position. It
    is cancelled only when the venue shows an owner position in the stop's own
    closing direction and the ledger shows no bot quantity left, i.e. when it
    would close the owner's quantity.
    """
    cp = cp if cp is not None else take_checkpoint(ctx)
    if not cp.complete or cp.snap is None:
        emit(ctx, "protect_hold", "refused", reason=cp.reason)
        return HoldResult("refused", cp.reason)
    stop_hits_owner = (
        cp.bot_qty == 0
        and cp.exchange_qty is not None
        and cp.exchange_qty > 0
        and cp.exchange_side is not None
        and cp.exchange_side == cp.side
    )
    legs = _ENTRY_LEGS + _TP_LEGS + (_STOP_LEGS if stop_hits_owner else ())
    if ctx.route.allowed:
        cancel_own(ctx, legs)
    sync_attempts(ctx, legs + ("cancel",))
    left = _attempts(ctx, legs, _OPEN_STATES + _IN_FLIGHT)
    if left:
        why = "no_route" if not ctx.route.allowed else "cancel_open"
        emit(ctx, "protect_hold", "detach_pending", reason=why, open=len(left))
        return HoldResult("pending", why)
    if not contract.is_final(ctx, cp):
        final = take_checkpoint(ctx)
        if not contract.is_final(ctx, final) or (
            cp.bot_qty,
            cp.exchange_qty,
            cp.exchange_side,
            cp.trade_version,
        ) != (final.bot_qty, final.exchange_qty, final.exchange_side, final.trade_version):
            return HoldResult("pending", "reread")
        cp = final
    refused = _to(
        ctx,
        "DETACHED",
        cp=cp,
        reason="detached",
        flat=False,
        events=(("protect_hold", {"step": "detached", "stop_cancelled": stop_hits_owner}),),
    )
    if refused is not None:
        return HoldResult("refused", refused)
    notify(ctx, "detached")
    return HoldResult("detached")


def rearm_legacy(ctx: ProtectCtx, *, confirm: bool) -> HoldResult:
    """Put a released, detached or quarantined intent back under the guard.

    Needs ``confirm=True`` from the owner and a fresh complete checkpoint with a
    positive bot residual and no flip. The state returns to OPEN and the stop
    is re-placed only through the normal restore path.
    """
    from jarvise_assist.quick_live.owner_actions import intent_link_problem, pending_owner_request

    _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    if stored not in _HOLD_STATES:
        return HoldResult("refused", "state")
    if not confirm:
        return HoldResult("refused", "confirm")
    # No implicit adoption: an approved manual request for this very intent must
    # be on record, and the intent must be linked by lifecycle, identity and
    # attempt rows to this venue, account and symbol.
    request = pending_owner_request(ctx.conn, ctx.intent_id)
    if request is None or request[0] != "rearm":
        emit(ctx, "protect_hold", "refused", reason="no_request")
        return HoldResult("refused", "no_request")
    problem = intent_link_problem(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id)
    if problem is not None:
        emit(ctx, "protect_hold", "refused", reason=problem)
        return HoldResult("refused", problem)
    if contract.obligation_open(ctx.conn, ctx.intent_id):
        return _rearm_waiting(ctx)
    cp = take_checkpoint(ctx)
    if contract.obligation_open(ctx.conn, ctx.intent_id):
        return _rearm_waiting(ctx)
    if not cp.complete or cp.snap is None or cp.flip or cp.bot_qty <= 0:
        emit(ctx, "protect_hold", "refused", reason=cp.reason if not cp.complete else "residual")
        return HoldResult("refused", "checkpoint")
    if cp.mixed or cp.owner_qty > 0:
        emit(ctx, "protect_hold", "refused", reason="mixed")
        notify(ctx, "rearm_refused_mixed", once=True)
        return HoldResult("refused", "mixed")
    # Every owned order of the earlier episode must be proven terminal, except a
    # stop the hold may keep: the ordinary release's kept stop while I2.4 holds, or
    # the protective stop a detach or quarantine left in place.
    snap = contract.snapshot(ctx)
    contract.reconcile_cancels(ctx, snap)
    keep = _rearm_keep(ctx, stored, cp, snap)
    if not contract.all_owned_proven(ctx, snap, prove=True, keep=keep):
        if snap is not None:
            contract.open_obligation(ctx, "rearm_leftover")
        return _rearm_waiting(ctx)
    final = take_checkpoint(ctx)
    if contract.obligation_open(ctx.conn, ctx.intent_id):
        return _rearm_waiting(ctx)
    if contract.classify(final) is not contract.Ownership.BOT_ONLY or final.bot_qty <= 0:
        emit(ctx, "protect_hold", "refused", reason="checkpoint")
        return HoldResult("refused", "checkpoint")
    try:
        refused = _to(
            ctx,
            "OPEN",
            cp=final,
            reason="rearm",
            flat=False,
            events=(("protect_hold", {"step": "rearmed"}),),
        )
    except (sqlite3.Error, ValueError, TypeError):
        return HoldResult("refused", "rearm_unrecorded")
    if refused is not None:
        return HoldResult("refused", refused)
    notify(ctx, "legacy_rearmed")
    from jarvise_assist.quick_live.protect_restore import restore_stop

    ctx.immediate = True
    placed = restore_stop(ctx)
    return HoldResult("rearmed", placed.status)


def _rearm_waiting(ctx: ProtectCtx) -> HoldResult:
    """A rearm while cleanup is owed: refused ``cleanup_pending``; the request stays open."""
    newest = contract._newest(ctx.conn, ctx.intent_id, {"protect_hold": frozenset({"rearm_waiting"})})
    boundary = contract.boundary_id(ctx.conn, ctx.intent_id)
    if newest is None or newest[0] < boundary:
        emit(ctx, "protect_hold", "rearm_waiting", reason="cleanup_pending")
    return HoldResult("refused", "cleanup_pending")


def _rearm_keep(ctx: ProtectCtx, stored: str | None, cp: Checkpoint, snap: Any) -> Any:
    owned = contract.ctx_owned(ctx)
    live_stops = {item.order.key for item in contract.sightings(owned, snap)[0] if item.order.leg == "sl"}
    if stored in {"DETACHED", "QUARANTINED"}:
        return lambda order: order.key in live_stops
    release = contract.retention_valid(ctx.conn, ctx.intent_id)
    if release is None:
        return None
    from jarvise_assist.quick_live.protect_mixed_exit import _retention_lost

    if _retention_lost(release, cp):
        return None
    return lambda order: order.key in live_stops and contract._is_retained(order, release)


def callback_is_fresh(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    generation: int,
    trade_version: int | None,
) -> bool:
    """A button carries the generation and ledger watermark it was drawn with. Stale means refuse."""
    row = conn.execute(
        """
        SELECT position_gen FROM assist_quick_identity
        WHERE venue=? AND account_fp=? AND symbol=?
        ORDER BY position_gen DESC LIMIT 1
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    current = 0 if row is None else int(row["position_gen"])
    return current == generation and _trade_cursor(conn, venue, account_fp, symbol) == trade_version


def fast_lane(conn: sqlite3.Connection, venue: str, account_fp: str, quick_entry_types: str) -> list[str]:
    """WORKING_LIMIT hook for PR-6. Idle, and database-only, while limits are not enabled.

    It returns the intent ids a limit fast lane would own. With
    ``quick_entry_types=market`` it returns an empty list without a read or a
    write. Even when the list is not empty this function sends nothing.
    """
    if "limit" not in {part.strip() for part in quick_entry_types.split(",")}:
        return []
    rows = conn.execute(
        "SELECT intent_id FROM assist_quick_intent WHERE venue=? AND account_fp=? AND state='WORKING_LIMIT'",
        (venue, account_fp),
    ).fetchall()
    return [str(row["intent_id"]) for row in rows]
