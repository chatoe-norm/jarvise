"""Protective close of the bot's own residual (spec §3.6).

Sizing is strict: the bot residual the ledger proves, capped by the position
the exchange shows, floored to the lot step. Owner quantity is never part of
the order, so a mixed position is reduced by the bot share only and the owner
share stays. Each attempt has its own persisted id (``c1``, ``c2``, ...; ``c0``
belongs to the entry's PLANNED fallback row) and its own terminal answer.

A market close that may be on the wire is not sent again until a query shows
it terminal. The one exception is the bounded duplicate (``quick_close_dup_max``)
for an ``UNKNOWN_HELD`` close, and ``fence.decide_leg_send`` grants it only when
the caller proves, from a fresh complete checkpoint, that owner quantity is
zero, the generation and the bot residual did not move, and the position is
still open. This is not a market-entry retry: entry and limit legs never use it.

Success is never read from the order answer. It is a fresh complete checkpoint
with a zero bot residual. Then the intent goes to SETTLING.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live.errors import REDUCE_ONLY_REJECTED
from jarvise_assist.quick_live.fence import CloseDupInputs
from jarvise_assist.quick_live.order_answer import TERMINAL_OUTCOME, validate_answer
from jarvise_assist.quick_live.protect_core import (
    Checkpoint,
    ProtectCtx,
    WriteResult,
    closing_side,
    emit,
    floor_to_step,
    leg_ids,
    next_leg_index,
    notify,
    send_write,
    stored_intent_state,
    sync_attempts,
    take_checkpoint,
)

logger = logging.getLogger(__name__)

_CLOSE_FLOOR = 1
_IN_DOUBT = ("ACCEPTED_NOT_TERMINAL", "RECORDED", "SENT")
_SETTLE_STATES = frozenset({"SETTLING", "SETTLE_PENDING"})
_MIXED_REASONS = frozenset({"mixed"})
_FENCE_REFUSALS = frozenset(
    {
        "mixed",
        "checkpoint",
        "generation",
        "residual",
        "position",
        "close_dup_max",
        "close_inputs",
        "no_duplicate",
        "not_terminal",
    }
)


@dataclass(frozen=True)
class CloseResult:
    """``status``: closed, dry_run, blocked, incomplete, flip, dust, failed, waiting.

    ``request_sent`` is true only when a close order may have reached the venue
    during this call (an attempt row that is not ``ABORTED``). Alert copy that
    says "sent" must be chosen from it, never from the status alone.
    """

    status: str
    detail: str = ""
    request_sent: bool = False


# The one reason that may size the close to the exact bot residual (no flooring
# to the lot step, no minimum-quantity check), because the stop path already
# proved the residual is too small for a stop and the position would be naked.
EXACT_RESIDUAL_REASON = "residual_below_min"


def _wire_attempts(ctx: ProtectCtx) -> int:
    """Close attempt rows that may have reached the venue (anything but ABORTED)."""
    row = ctx.conn.execute(
        """
        SELECT COUNT(*) AS n FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg='close'
          AND state != 'ABORTED'
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def set_state(ctx: ProtectCtx, state: str, *, flat: bool, cp: Checkpoint | None = None) -> None:
    """Store a lifecycle state through ``protect_contract.transition``.

    A refused write (stale task, guard table) raises ``TransitionRefused``; a failed
    write raises the database error. Either stops the pass with nothing written.
    """
    contract.transition(ctx, state, cp=cp, reason=state.lower(), flat=flat)


def close_bot(ctx: ProtectCtx, reason: str) -> CloseResult:
    """Close the bot residual, bounded. Hands over to SETTLING on proven success.

    Only ``reason == "residual_below_min"`` may send the exact residual when it
    is below the lot step or the minimum quantity; every other reason keeps the
    floored, minimum-checked sizing.
    """
    before = _wire_attempts(ctx)
    result = _close_bot(ctx, reason, exact=reason == EXACT_RESIDUAL_REASON)
    sent = _wire_attempts(ctx) > before
    if sent == result.request_sent:
        return result
    return CloseResult(result.status, result.detail, sent)


def _close_bot(ctx: ProtectCtx, reason: str, *, exact: bool) -> CloseResult:
    s = ctx.settings
    if not ctx.route.allowed:
        return CloseResult("blocked", f"route_{ctx.route.reason}")
    _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    if stored in {"RELEASED_OPEN", "DETACHED", "QUARANTINED", "CLEANED", "FLAT"}:
        return CloseResult("blocked", "lifecycle")
    emit(ctx, "protect_close", "start", reason=reason)
    for number in range(1, s.close_attempts + 1):
        if number > 1:
            # §3.6 list: attempt 2 waits the first entry, attempt 3 the second.
            ctx.sleep(float(s.backoff_before(number)))
        sync_attempts(ctx, ("close",))
        # Sizing reads the symbol filters before the final checkpoint: a read after
        # it would make the checkpoint stale for the write (I1).
        try:
            ctx.symbol_filters()
            ctx.prepare_writer()
        except Exception as exc:  # no filters, no sized order
            logger.warning("quick protect filters failed: %s", type(exc).__name__)
            emit(ctx, "protect_close", "blocked", reason="filters")
            notify(ctx, "close_failed")
            return CloseResult("blocked", "filters")
        cp = take_checkpoint(ctx)
        # Evidence classes come before any write. A confirmed sign flip is
        # detached (a reduce-only order in the bot's closing direction would add
        # to the owner's new position); a confirmed ambiguity is quarantined; an
        # unconfirmed one blocks this close and keeps protection (§3.5.3).
        from jarvise_assist.quick_live.protect_settle import hold_for_evidence

        held = hold_for_evidence(ctx, cp)
        if held is not None:
            emit(ctx, "protect_close", "blocked", reason=held.status)
            if held.status == "unconfirmed":
                notify(ctx, "close_unknown")
                return CloseResult("incomplete", "evidence_unconfirmed")
            return CloseResult("flip" if held.status == "detached" else held.status, held.detail)
        if not cp.complete or cp.snap is None:
            emit(ctx, "protect_close", "blocked", reason=cp.reason)
            notify(ctx, "close_unknown")
            return CloseResult("incomplete", cp.reason)
        if contract.classify(cp) is contract.Ownership.MIXED or contract.mixed_pending(
            ctx.conn, ctx.intent_id
        ):
            return _handover(ctx, cp)
        if cp.bot_qty == 0:
            return _done(ctx, cp, reason)
        if _execution_unledgered(ctx):
            emit(ctx, "protect_close", "wait", reason="execution_unledgered")
            notify(ctx, "close_waiting_ledger", once=True)
            return CloseResult("waiting", "execution_unledgered")
        # Reconciliation can ingest a TP fill or an owner add. Size and mixed
        # ownership come from a checkpoint taken after that ingest.
        ctx.prepare_writer()
        cp = take_checkpoint(ctx)
        held = hold_for_evidence(ctx, cp)
        if held is not None:
            emit(ctx, "protect_close", "blocked", reason=held.status)
            if held.status == "unconfirmed":
                notify(ctx, "close_unknown")
                return CloseResult("incomplete", "evidence_unconfirmed")
            return CloseResult("flip" if held.status == "detached" else held.status, held.detail)
        if not cp.complete or cp.snap is None:
            emit(ctx, "protect_close", "blocked", reason=cp.reason)
            notify(ctx, "close_unknown")
            return CloseResult("incomplete", cp.reason)
        if contract.classify(cp) is contract.Ownership.MIXED or contract.mixed_pending(
            ctx.conn, ctx.intent_id
        ):
            return _handover(ctx, cp)
        if cp.bot_qty == 0:
            return _done(ctx, cp, reason)
        _, stored_now = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
        if stored_now in {"RELEASED_OPEN", "DETACHED", "QUARANTINED", "CLEANED", "FLAT"}:
            return CloseResult("blocked", "lifecycle")
        if _states(ctx, _IN_DOUBT):
            continue
        outcome = _send_close(ctx, cp, exact=exact, reason=reason)
        if outcome is not None:
            return outcome
    emit(ctx, "protect_close", "exhausted", reason=reason)
    notify(ctx, "close_unknown" if _states(ctx, ("UNKNOWN_HELD",)) else "close_failed")
    return CloseResult("failed", "attempts")


def _handover(ctx: ProtectCtx, cp: Checkpoint) -> CloseResult:
    """MIXED: the mixed exit takes over. The close is dropped and never retried."""
    from jarvise_assist.quick_live.protect_mixed_exit import (
        handover_mixed,
        mixed_exit_pending,
        run_mixed_exit,
    )

    handed = run_mixed_exit(ctx) if mixed_exit_pending(ctx.conn, ctx.intent_id) else handover_mixed(ctx, cp)
    return CloseResult(handed.status, handed.detail)


def _execution_unledgered(ctx: ProtectCtx) -> bool:
    """True when a close or trim of ours may have executed more than the ledger holds."""
    rows = ctx.conn.execute(
        """
        SELECT attempt_id, leg, client_order_id, exchange_order_id, state, terminal_outcome
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=?
          AND leg IN ('close', 'trim')
          AND state IN ('TERMINAL', 'ACCEPTED_NOT_TERMINAL')
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id),
    ).fetchall()
    if not rows:
        return False
    for row in rows:
        queried = _query_execution(ctx, row)
        if queried is None:
            return True
        status, executed = queried
        if str(row["state"]) == "TERMINAL" and status not in TERMINAL_OUTCOME:
            return True
        if (
            str(row["state"]) == "TERMINAL"
            and str(row["terminal_outcome"] or "") == "FILLED"
            and executed == 0
        ):
            return True
        if _ingested_close_qty(ctx, row) < executed:
            return True
    return False


def _query_execution(ctx: ProtectCtx, row: Any) -> tuple[str, Decimal] | None:
    from jarvise_assist.quick_live.protect_core import _guard_module

    guard = _guard_module()
    client = str(row["client_order_id"])
    timeout_s = ctx.settings.read_timeout_s
    answer, ok = guard._call(
        ctx.reader.query_order,
        symbol=ctx.symbol,
        orig_client_order_id=client,
        timeout_s=timeout_s,
    )
    if not ok:
        return None
    if answer is None and str(row["terminal_outcome"] or "") in {"REJECTED", "CANCELED"}:
        return str(row["terminal_outcome"]), Decimal("0")
    if not isinstance(answer, dict):
        return None
    checked = validate_answer(
        answer, ctx.symbol, algo=False, client_id=client, exchange_id=row["exchange_order_id"]
    )
    if checked is None:
        return None
    executed = _executed_qty(answer)
    if executed is None:
        return None
    return checked.status, executed


def _executed_qty(answer: dict[str, Any]) -> Decimal | None:
    raw = answer.get("executedQty")
    if raw is None:
        return None
    try:
        executed = Decimal(str(raw))
    except (ArithmeticError, ValueError):
        return None
    if not executed.is_finite() or executed < 0:
        return None
    return executed


def _ingested_close_qty(ctx: ProtectCtx, row: Any) -> Decimal:
    order_id = "" if row["exchange_order_id"] is None else str(row["exchange_order_id"]).strip()
    attempt_id = str(row["attempt_id"])
    fills = ctx.conn.execute(
        """
        SELECT qty_signed FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=?
          AND (attempt_id=? OR (? != '' AND order_id=?))
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, attempt_id, order_id, order_id),
    ).fetchall()
    total = Decimal("0")
    for fill in fills:
        total += abs(Decimal(str(fill["qty_signed"])))
    return total


def _states(ctx: ProtectCtx, states: tuple[str, ...]) -> list[str]:
    marks = ",".join("?" for _ in states)
    rows = ctx.conn.execute(
        f"""
        SELECT state FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg='close'
          AND state IN ({marks})
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, *states),
    ).fetchall()
    return [str(row["state"]) for row in rows]


def _baseline(ctx: ProtectCtx) -> tuple[Decimal | None, int | None]:
    """Residual and generation recorded when the newest close attempt was sent."""
    rows = ctx.conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='protect_close' ORDER BY id DESC",
        (ctx.intent_id,),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if isinstance(detail, dict) and detail.get("step") == "attempt":
            # Evidence is validated before it is used. A missing or malformed
            # value means no baseline, and no baseline refuses the duplicate.
            residual = detail.get("residual")
            generation = detail.get("generation")
            if type(residual) is not str or type(generation) is not int:
                return None, None
            try:
                return Decimal(residual), generation
            except (ArithmeticError, ValueError):
                return None, None
    return None, None


def _dup_inputs(ctx: ProtectCtx, cp: Checkpoint) -> CloseDupInputs | None:
    """Fresh-read proof for the bounded duplicate. None when no earlier close is UNKNOWN_HELD."""
    if not _states(ctx, ("UNKNOWN_HELD",)):
        return None
    residual, generation = _baseline(ctx)
    held = cp.exchange_qty if cp.exchange_qty is not None else Decimal("0")
    return CloseDupInputs(
        checkpoint_complete=cp.complete,
        owner_qty_zero=cp.owner_qty == 0,
        mixed=cp.mixed,
        generation_unchanged=generation is not None and generation == cp.generation,
        residual_unchanged=residual is not None and residual == cp.bot_qty,
        position_open=held > 0,
    )


def _send_close(
    ctx: ProtectCtx, cp: Checkpoint, *, exact: bool = False, reason: str = ""
) -> CloseResult | None:
    """One close attempt. None means: read again and decide from the fresh checkpoint."""
    try:
        found = ctx.symbol_filters()
    except Exception as exc:  # no filters, no sized order
        logger.warning("quick protect filters failed: %s", type(exc).__name__)
        emit(ctx, "protect_close", "blocked", reason="filters")
        notify(ctx, "close_failed")
        return CloseResult("blocked", "filters")
    held = cp.exchange_qty if cp.exchange_qty is not None else Decimal("0")
    qty = floor_to_step(min(cp.bot_qty, held), found.step_size)
    if exact and (qty <= 0 or qty < found.min_qty):
        # Exact bot residual, capped at what the same side of the book holds.
        # Never rounded up; the venue may still reject it, and that is handled
        # like any other close answer. A holding on the other side proves no
        # same-side quantity, so it is not a cap.
        same_side = cp.exchange_side is None or cp.exchange_side == cp.side
        qty = min(cp.bot_qty, held) if same_side else Decimal("0")
    elif qty <= 0 or qty < found.min_qty:
        qty = Decimal("0")
    if qty <= 0:
        emit(ctx, "protect_close", "blocked", reason="dust", residual=str(cp.bot_qty))
        notify(ctx, "close_failed")
        return CloseResult("dust", str(cp.bot_qty))
    if contract.bound_token(ctx).lifecycle not in _SETTLE_STATES:
        try:
            contract.transition(ctx, "EXITING", cp=cp, reason=reason, flat=False)
        except contract.TransitionRefused as refused:
            if refused.reason == "reread":
                return None
            contract.emit_contract(ctx, refused.reason)
            return CloseResult("blocked", refused.reason)
    side = closing_side(cp.side)
    index = next_leg_index(ctx.conn, ctx.intent_id, ctx.venue, ctx.account_fp, "c", _CLOSE_FLOOR)
    attempt_id, client_id = leg_ids(ctx.intent_id, "c", index)
    inputs = _dup_inputs(ctx, cp)
    emit(
        ctx,
        "protect_close",
        "attempt",
        attempt_id=attempt_id,
        residual=str(cp.bot_qty),
        qty=str(qty),
        generation=cp.generation,
        exact=bool(exact and qty != floor_to_step(qty, found.step_size)),
    )

    def op(writer: Any, dispatch: Any) -> dict[str, Any]:
        if dispatch is None:
            return writer.market_order(
                symbol=ctx.symbol, side=side, qty=qty, reduce_only=True, client_id=client_id
            )
        return writer.market_order(
            symbol=ctx.symbol, side=side, qty=qty, reduce_only=True, client_id=client_id, dispatch=dispatch
        )

    sent = send_write(
        ctx,
        op=contract.Op.CLOSE,
        cp=cp,
        qty=qty,
        target=None,
        close_reason=reason,
        leg="close",
        leg_gen=index,
        attempt_id=attempt_id,
        client_id=client_id,
        call=op,
        close_inputs=inputs,
    )
    if sent.verdict == contract.HANDOVER:
        return _handover(ctx, cp)
    if sent.verdict == contract.STALE_TASK:
        return CloseResult("blocked", "stale_task")
    if sent.verdict == contract.REREAD:
        return None
    return _after_send(ctx, sent)


def _after_send(ctx: ProtectCtx, sent: WriteResult) -> CloseResult | None:
    if sent.dry_run:
        emit(ctx, "protect_close", "dry_run", attempt_id=sent.attempt_id)
        notify(ctx, "dry_run_write", once=True)
        return CloseResult("dry_run")
    if not sent.sent:
        emit(ctx, "protect_close", "refused", attempt_id=sent.attempt_id, reason=sent.reason)
        if sent.reason in _MIXED_REASONS:
            notify(ctx, "close_mixed")
        elif sent.reason in _FENCE_REFUSALS:
            notify(ctx, "close_unknown")
        else:
            notify(ctx, "close_failed")
        return CloseResult("blocked", sent.reason)
    if sent.code == REDUCE_ONLY_REJECTED:
        emit(ctx, "protect_close", "reread", attempt_id=sent.attempt_id)
        return None
    emit(ctx, "protect_close", "sent", attempt_id=sent.attempt_id, state=sent.state, outcome=sent.outcome)
    return None


def _done(ctx: ProtectCtx, cp: Checkpoint, reason: str = "") -> CloseResult:
    """A fresh complete checkpoint shows a zero bot residual: hand over to SETTLING."""
    flat = cp.exchange_qty is not None and cp.exchange_qty == 0
    set_state(ctx, "SETTLING", flat=flat, cp=cp)
    emit(ctx, "protect_close", "done", exchange_qty=str(cp.exchange_qty), owner_qty=str(cp.owner_qty))
    if reason != "mixed_exit":
        notify(ctx, "close_mixed" if cp.mixed else "close_sent")
    from jarvise_assist.quick_live.protect_settle import run_settle

    settled = run_settle(ctx)
    if reason == "mixed_exit":
        from jarvise_assist.quick_live.protect_mixed_exit import finish_mixed_exit_cleanup

        finish_mixed_exit_cleanup(ctx, settled)
    return CloseResult("closed")
