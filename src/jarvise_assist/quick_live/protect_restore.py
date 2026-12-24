"""Stop re-place (spec §3.5.4 to §3.5.6). One task per symbol, off the read pass.

Order of work: grace, query our own stop attempts (a terminal answer frees the
leg), a fresh exhaustive checkpoint, the pure coverage decision, then at most
one placement. The new stop is ``STOP_MARKET``, ``quantity`` plus ``reduceOnly``,
``workingType=MARK_PRICE``, never ``closePosition`` (the adapter builds that
shape; nothing here can change it). The old stop is never cancelled here: it
stays until the new one is verified, and after that PR-5 owns resizing.

Only our own failed POSTs and failed verifies count toward
``quick_guard_max_replace``. An owner cancel, a refused send, a -2022 re-read
and a rejected upgrade write no ``fail`` event. At the limit the bot quantity
is closed through ``protect_close`` and then the owner is told.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from jarvise_assist.quick_live.errors import (
    REDUCE_ONLY_REJECTED,
    STOP_WOULD_TRIGGER,
)
from jarvise_assist.quick_live.fence import OutcomeView
from jarvise_assist.quick_live.guard_core import CLOSE, REPLACE_STOP, RESUME, decide
from jarvise_assist.quick_live.protect_core import (
    Checkpoint,
    ProtectCtx,
    WriteResult,
    _guard_module,
    checkpoint_usable,
    closing_side,
    emit,
    floor_to_step,
    leg_ids,
    next_leg_index,
    notify,
    replace_failures,
    restored_stop_level,
    send_write,
    sync_attempts,
    take_checkpoint,
    tick_stop,
)
from jarvise_assist.quick_live.protect_ingest import POSITION_EXCESS_PENDING
from jarvise_assist.quick_live.repo import ingest_outcome

logger = logging.getLogger(__name__)

_SL_FLOOR = 2
_MS_PER_S = 1000  # unit conversion, not policy


@dataclass(frozen=True)
class RestoreResult:
    """``status`` is one of: covered, nothing, placed, placed_over_budget, dry_run, blocked,
    incomplete, no_level, no_qty, route, budget, failed, unverified (stop written, book
    unreadable), closed, close_started, reread, reread_exhausted, flip (detached on
    confirmed evidence), quarantined (ambiguity confirmed), residual_refused and
    residual_unproven (a bot residual below the stop minimum whose close was refused
    or not proven; the owner is told the symbol and quantity).
    """

    status: str
    detail: str = ""


def restore_stop(ctx: ProtectCtx) -> RestoreResult:
    """Restore cover for the proven bot quantity, or say why not. Never loops on a write."""
    from jarvise_assist.quick_live import protect_contract as contract

    if contract.mixed_pending(ctx.conn, ctx.intent_id):
        return RestoreResult("held", "mixed_exit")
    from jarvise_assist.quick_live.protect_core import stored_intent_state

    _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    if stored in {"RELEASED_OPEN", "DETACHED", "QUARANTINED", "CLEANED", "FLAT"}:
        return RestoreResult("held", "lifecycle")
    s = ctx.settings
    if not ctx.route.allowed:
        return RestoreResult("route", ctx.route.reason)
    if not ctx.immediate and s.grace_s > 0:
        ctx.sleep(s.grace_s)
    first_write_ms: int | None = None
    for _attempt in range(s.reread_max):
        if first_write_ms is not None and ctx.mono_ms() - first_write_ms > s.write_budget_s * _MS_PER_S:
            # Required re-reads sit inside quick_protect_write_budget_s (§3.5.9).
            # Past it the write is not counted as restored; the alert path runs.
            emit(ctx, "protect_restore", "budget_breach", stage="reread", budget_s=s.write_budget_s)
            notify(ctx, "sla_no_proof")
            return RestoreResult("budget", "write_budget")
        _note_terminal_stops(ctx, sync_attempts(ctx, ("sl",)))
        # Filters before the final checkpoint: a read after it would make it stale (I1).
        _filters(ctx)
        cp = take_checkpoint(ctx)
        # Evidence classes first (§3.5.3): a confirmed sign flip is detached and
        # never gets a stop for the old direction; a confirmed ambiguity is
        # quarantined; an unconfirmed one blocks the write and changes no state.
        from jarvise_assist.quick_live.protect_settle import hold_for_evidence

        held = hold_for_evidence(ctx, cp)
        if held is not None:
            if held.status == "detached":
                return RestoreResult("flip", held.status)
            if held.status == "quarantined":
                return RestoreResult("quarantined", held.detail)
            emit(ctx, "protect_restore", "blocked", reason="evidence_unconfirmed")
            notify(ctx, "incomplete_checkpoint")
            notify(ctx, "unprotected_blocked")
            return RestoreResult("incomplete", "evidence_unconfirmed")
        if not cp.complete or cp.snap is None:
            emit(ctx, "protect_restore", "blocked", reason=cp.reason)
            if cp.reason == f"ledger_{POSITION_EXCESS_PENDING}":
                # The trade page lags the position: one deduplicated alert, then wait.
                notify(ctx, "incomplete_checkpoint")
                return RestoreResult("incomplete", cp.reason)
            notify(ctx, "incomplete_checkpoint")
            notify(ctx, "unprotected_blocked")
            return RestoreResult("incomplete", cp.reason)
        from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

        handed = handover_if_mixed(ctx, cp)
        if handed is not None:
            return RestoreResult(handed, "mixed_exit")
        kinds = {item.kind for item in decide(cp.snap, ctx.core)}
        if RESUME in kinds:
            return RestoreResult("covered")
        if CLOSE in kinds:
            return _close(ctx, "crossed")
        if REPLACE_STOP not in kinds:
            return RestoreResult("nothing")
        if replace_failures(ctx.conn, ctx.intent_id, cp.generation).fails >= s.max_replace:
            return _exhausted(ctx)
        if first_write_ms is None:
            first_write_ms = ctx.mono_ms()
        placed = _place_once(ctx, cp)
        if placed.status == "placed" and _over_claim(ctx, first_write_ms):
            # §3.5.9 prices one write plus its verify reads after detection. A
            # stop that landed only after extra re-reads is on the book, but the
            # finite restoration claim does not cover it: say so, do not claim it.
            emit(ctx, "protect_restore", "budget_breach", stage="claim", budget_s=s.write_budget_s)
            notify(ctx, "sla_no_proof")
            return RestoreResult("placed_over_budget", placed.detail)
        if placed.status != "reread":
            return placed
    emit(ctx, "protect_restore", "reread_exhausted")
    notify(ctx, "unprotected_blocked")
    return RestoreResult("reread_exhausted")


def _over_claim(ctx: ProtectCtx, first_write_ms: int | None) -> bool:
    """True when first write to verified stop took longer than write budget plus verify reads.

    That is exactly the ``T_restore - T_detect`` term of §3.5.9
    (``quick_protect_write_budget_s`` plus the verify reads and their gaps).
    """
    if first_write_ms is None:
        return False
    s = ctx.settings
    allowed_ms = (
        s.write_budget_s * _MS_PER_S
        + s.verify_reads * s.read_timeout_s * _MS_PER_S
        + max(0, s.verify_reads - 1) * s.verify_gap_ms
    )
    return ctx.mono_ms() - first_write_ms > allowed_ms


def _note_terminal_stops(ctx: ProtectCtx, moved: list[tuple[str, str, str]]) -> None:
    """A stop of ours that turned CANCELED or EXPIRED with no cancel from us is the owner's doing."""
    for attempt_id, _leg, status in moved:
        if status not in {"CANCELED", "EXPIRED"}:
            continue
        row = ctx.conn.execute(
            "SELECT client_order_id FROM assist_quick_attempt WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if row is None:
            continue
        ours = ctx.conn.execute(
            """
            SELECT 1 FROM assist_quick_attempt
            WHERE intent_id=? AND leg='cancel' AND target_client_order_id=?
            LIMIT 1
            """,
            (ctx.intent_id, str(row["client_order_id"])),
        ).fetchone()
        if ours is None:
            emit(ctx, "protect_restore", "owner_cancel", attempt_id=attempt_id, status=status)
            notify(ctx, "owner_cancelled_stop")


def _close(ctx: ProtectCtx, reason: str) -> RestoreResult:
    from jarvise_assist.quick_live.protect_close import close_bot

    result = close_bot(ctx, reason)
    if result.status == "closed":
        return RestoreResult("closed", result.detail)
    return RestoreResult("close_started", f"{result.status}:{result.detail}")


def _exhausted(ctx: ProtectCtx) -> RestoreResult:
    """Limit reached: close the trade through §3.6 first, then tell the owner what happened.

    The alert reports the close outcome. Only a fresh complete checkpoint with
    a zero bot residual counts as closed; anything else is "sent, not proven".
    """
    emit(ctx, "protect_restore", "exhausted")
    outcome = _close(ctx, "replace_exhausted")
    emit(ctx, "protect_restore", "exhausted_close", status=outcome.status)
    notify(ctx, "replace_exhausted_closed" if outcome.status == "closed" else "replace_exhausted")
    return outcome


def _filters(ctx: ProtectCtx) -> tuple[Decimal, Decimal, Decimal] | None:
    """``(tick, step, min_qty)`` from the venue filters. None when they cannot be read."""
    try:
        found = ctx.symbol_filters()
    except Exception as exc:  # a missing filter is no write
        logger.warning("quick protect filters failed: %s", type(exc).__name__)
        return None
    return found.tick_size, found.step_size, found.min_qty


def _place_once(ctx: ProtectCtx, cp: Checkpoint) -> RestoreResult:
    """One placement from a complete checkpoint. Returns ``reread`` to ask for another read."""
    # The confirmed stop, or the break-even level once the bot moved it (PR-5b, tighten only).
    level = restored_stop_level(ctx.conn, ctx.intent_id)
    if level is None:
        emit(ctx, "protect_restore", "blocked", reason="no_level")
        notify(ctx, "unprotected_blocked")
        return RestoreResult("no_level")
    sizes = _filters(ctx)
    if sizes is None:
        emit(ctx, "protect_restore", "blocked", reason="filters")
        notify(ctx, "unprotected_blocked")
        return RestoreResult("blocked", "filters")
    tick, step, min_qty = sizes
    held = cp.exchange_qty if cp.exchange_qty is not None else Decimal("0")
    qty = floor_to_step(min(cp.bot_qty, held), step)
    if qty <= 0 or qty < min_qty:
        if cp.bot_qty > 0 and held > 0:
            # A real bot residual that no valid stop can cover (below one lot
            # step, or below the minimum quantity). Do not just report it:
            # hand it to the one close primitive.
            return _residual_fallback(ctx, cp, qty, min_qty, step)
        emit(ctx, "protect_restore", "blocked", reason="no_qty")
        notify(ctx, "unprotected_blocked")
        return RestoreResult("no_qty")
    trigger = tick_stop(cp.side, level, tick)
    if cp.mark is not None and _crossed(cp.side, trigger, cp.mark):
        ctx.check_restore_trigger = True
        try:
            return _close(ctx, "crossed")
        finally:
            ctx.check_restore_trigger = False
    if not checkpoint_usable(ctx, cp):
        return RestoreResult("reread", "stale_checkpoint")
    index = next_leg_index(ctx.conn, ctx.intent_id, ctx.venue, ctx.account_fp, "sl", _SL_FLOOR)
    attempt_id, client_id = leg_ids(ctx.intent_id, "sl", index)
    side = closing_side(cp.side)

    def op(writer: Any, dispatch: Any) -> dict[str, Any]:
        if dispatch is None:
            return writer.place_algo_stop(
                symbol=ctx.symbol,
                side=side,
                qty=qty,
                trigger=trigger,
                order_type="STOP_MARKET",
                client_id=client_id,
            )
        return writer.place_algo_stop(
            symbol=ctx.symbol,
            side=side,
            qty=qty,
            trigger=trigger,
            order_type="STOP_MARKET",
            client_id=client_id,
            dispatch=dispatch,
        )

    from jarvise_assist.quick_live import protect_contract as contract

    sent = send_write(
        ctx,
        op=contract.Op.PLACE_STOP,
        cp=cp,
        qty=qty,
        target=None,
        leg="sl",
        leg_gen=index,
        attempt_id=attempt_id,
        client_id=client_id,
        call=op,
    )
    if sent.verdict == contract.REREAD:
        return RestoreResult("reread", "stale_checkpoint")
    if sent.verdict == contract.HANDOVER:
        from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

        return RestoreResult(handover_if_mixed(ctx, cp) or "held", "mixed_exit")
    if sent.verdict == contract.STALE_TASK:
        return RestoreResult("blocked", "stale_task")
    return _after_send(ctx, cp, sent, client_id=client_id, qty=qty, trigger=trigger)


_RESIDUAL_REFUSED = frozenset({"blocked", "dust", "flip", "detached", "quarantined"})


def _residual_fallback(
    ctx: ProtectCtx, cp: Checkpoint, floored: Decimal, min_qty: Decimal, step: Decimal
) -> RestoreResult:
    """A positive bot residual below the stop minimum or below one step.

    No stop of a valid size exists for it, so the position would sit naked. The
    only action is the existing close primitive (``protect_close.close_bot``):
    it is route-gated, takes a fresh complete checkpoint, sizes the bot
    residual only, never sends a duplicate of a close that may be on the wire
    except under the bounded ``quick_close_dup_max`` proof, and calls it done
    only on a fresh checkpoint with a zero bot residual. This function adds
    nothing to that: no second order path, no ``closePosition``.

    Closed (proven) returns ``closed``. A refused close (the primitive says it
    cannot, for example the residual is dust for the close too, the route is
    closed, or the owner's side is involved) or an unproven one gets a Thai
    alert with the symbol and the residual quantity, and a status the caller
    can tell apart: ``residual_refused`` or ``residual_unproven``. Neither
    counts as a failed stop POST, so neither counts toward ``quick_guard_max_replace``.
    """
    residual = format(cp.bot_qty.normalize(), "f")
    emit(
        ctx,
        "protect_restore",
        "residual_below_min",
        residual=residual,
        floored=str(floored),
        min_qty=str(min_qty),
        lot_step=str(step),
    )
    from jarvise_assist.quick_live.protect_close import close_bot

    result = close_bot(ctx, "residual_below_min")
    emit(ctx, "protect_restore", "residual_close", status=result.status, residual=residual)
    if result.status == "closed":
        return RestoreResult("closed", "residual")
    if result.status == "dry_run":
        return RestoreResult("dry_run", "residual")
    detail = f"{result.status}:{result.detail}"
    if result.request_sent:
        # An order may be on the wire, so the close is unproven whatever the status says.
        notify(ctx, "residual_close_unproven", qty=residual)
        return RestoreResult("residual_unproven", detail)
    # Nothing reached the venue: the copy must not say a close was sent.
    if result.status in _RESIDUAL_REFUSED:
        notify(ctx, "residual_close_refused", qty=residual)
        return RestoreResult("residual_refused", detail)
    notify(ctx, "residual_close_not_sent", qty=residual)
    return RestoreResult("residual_unproven", detail)


def _crossed(side: str, trigger: Decimal, mark: Decimal) -> bool:
    if side == "long":
        return trigger >= mark
    return trigger <= mark


def _after_send(
    ctx: ProtectCtx,
    cp: Checkpoint,
    sent: WriteResult,
    *,
    client_id: str,
    qty: Decimal,
    trigger: Decimal,
) -> RestoreResult:
    if sent.dry_run:
        emit(ctx, "protect_restore", "dry_run", attempt_id=sent.attempt_id)
        notify(ctx, "dry_run_write", once=True)
        return RestoreResult("dry_run", _store_paper_stop(ctx, cp, client_id, qty, trigger))
    if not sent.sent:
        # Nothing may be on the wire. A refusal is not a failed POST and does not count.
        emit(ctx, "protect_restore", "refused", attempt_id=sent.attempt_id, reason=sent.reason)
        notify(ctx, "unprotected_blocked")
        return RestoreResult("blocked", sent.reason)
    if sent.code == STOP_WOULD_TRIGGER:
        return _close(ctx, "stop_would_trigger")
    if sent.code == REDUCE_ONLY_REJECTED:
        # -2022 is our own POST being rejected. It counts toward the persistent
        # limit; the re-read loop stays bounded by quick_reread_max.
        emit(ctx, "protect_restore", "fail", attempt_id=sent.attempt_id, reason="reduce_only")
        if replace_failures(ctx.conn, ctx.intent_id, cp.generation).fails >= ctx.settings.max_replace:
            return _exhausted(ctx)
        return RestoreResult("reread", REDUCE_ONLY_REJECTED)
    verdict = "not_on_book"
    if sent.state in {"ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD"}:
        verdict = _verify_state(ctx, client_id, closing_side(cp.side), qty, trigger)
    if verdict == "read_error":
        # The book could not be read, so nothing is proven either way. No
        # ``fail`` event (it would count toward closing a trade that may be
        # covered). The attempt row stays as possibly placed, which keeps the
        # bounded-duplicate rules in force, and the next checkpoint reads it.
        emit(ctx, "protect_restore", "verify_unreadable", attempt_id=sent.attempt_id)
        notify(ctx, "unprotected_blocked")
        return RestoreResult("unverified", "read_error")
    if verdict == "ok":
        if sent.state == "UNKNOWN_HELD":
            _accept(ctx, sent.attempt_id)
        if sent.over_budget:
            # On the book, but the write ran past its budget: the finite
            # restoration claim is void for this symbol, so no "ok" event.
            emit(ctx, "protect_restore", "budget_breach", stage="write", attempt_id=sent.attempt_id)
            notify(ctx, "sla_no_proof")
            return RestoreResult("placed_over_budget", client_id)
        emit(ctx, "protect_restore", "ok", attempt_id=sent.attempt_id)
        notify(ctx, "restore_placed")
        return RestoreResult("placed", client_id)
    reason = "rejected" if sent.outcome == "REJECTED" else "unverified"
    emit(ctx, "protect_restore", "fail", attempt_id=sent.attempt_id, reason=reason)
    notify(ctx, "restore_failed")
    sync_attempts(ctx, ("sl",))
    if replace_failures(ctx.conn, ctx.intent_id, cp.generation).fails >= ctx.settings.max_replace:
        return _exhausted(ctx)
    return RestoreResult("failed", reason)


def _store_paper_stop(ctx: ProtectCtx, cp: Checkpoint, client_id: str, qty: Decimal, trigger: Decimal) -> str:
    """Dry-run only: store the stop the paper trade would have, then verify it from the store.

    Returns ``""`` for any venue but ``paper`` (nothing is stored), ``verified``
    when the stored stop reads back as the covering stop we computed, or
    ``unverified:<why>``. The signed adapter was refused before this; this
    writes one event row and sends nothing.
    """
    if ctx.venue != "paper":
        return ""
    from jarvise_assist.quick_live.protect_paper import store_paper_stop

    side = closing_side(cp.side)
    try:
        store_paper_stop(
            ctx.conn,
            intent_id=ctx.intent_id,
            symbol=ctx.symbol,
            side=side,
            qty=qty,
            trigger=trigger,
            client_id=client_id,
            now_ms=ctx.now_ms(),
        )
    except Exception as exc:  # no stored stop is "not verified", never a crash
        logger.warning("quick paper stop store failed: %s", type(exc).__name__)
        emit(ctx, "protect_restore", "dry_run_unverified", reason="store_failed")
        return "unverified:store_failed"
    verdict = _verify_state(ctx, client_id, side, qty, trigger)
    if verdict == "ok":
        emit(ctx, "protect_restore", "dry_run_verified", client_id=client_id)
        return "verified"
    emit(ctx, "protect_restore", "dry_run_unverified", reason=verdict)
    return f"unverified:{verdict}"


def _accept(ctx: ProtectCtx, attempt_id: str) -> None:
    """The stop is on the book. Move an UNKNOWN attempt to accepted by that read."""
    try:
        ingest_outcome(ctx.conn, attempt_id, OutcomeView(status="NEW"), now_ms=ctx.now_ms(), late=True)
    except Exception as exc:  # the read stays the proof; the row is only bookkeeping
        logger.warning("quick protect accept failed: %s", type(exc).__name__)


def _verify(ctx: ProtectCtx, client_id: str, side: str, qty: Decimal, trigger: Decimal) -> bool:
    return _verify_state(ctx, client_id, side, qty, trigger) == "ok"


def _verify_state(ctx: ProtectCtx, client_id: str, side: str, qty: Decimal, trigger: Decimal) -> str:
    """Read the book up to ``quick_verify_reads`` times for exactly the stop we sent.

    Returns ``ok``, ``not_on_book`` (at least one authoritative read, and none
    showed the stop) or ``read_error`` (no read was authoritative). The two
    failures are different facts: a stop that is not on the book was rejected
    or dropped; a book that could not be read says nothing about the stop, and
    the attempt row keeps it as possibly placed.

    Proof needs our own client id, the closing ``side``, STOP_MARKET,
    ``reduceOnly`` and no ``closePosition``, MARK_PRICE, a trigger equal to the
    one sent, and a remaining quantity not below the quantity sent. The read
    drops terminal rows, so only an active covering order counts.
    """
    guard = _guard_module()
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
        stops, _working = guard._parse_orders([], list(algos or []), now_ms=ctx.wall_ms())
        for stop in stops:
            if (
                stop.order_id == client_id
                and not stop.owner
                and stop.side.upper() == side
                and stop.order_type == "STOP_MARKET"
                and stop.reduce_only
                and not stop.close_position
                and stop.working_type == "MARK_PRICE"
                and stop.qty is not None
                and stop.qty >= qty
                and stop.trigger == trigger
            ):
                return "ok"
    return "not_on_book" if authoritative else "read_error"
