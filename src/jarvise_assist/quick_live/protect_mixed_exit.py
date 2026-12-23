"""Exit the bot share when a Quick position becomes mixed.

On Binance one-way mode a reduceOnly order caps at the whole position. When the
owner adds on a coin Quick holds, any resting bot stop or TP can close owner
quantity. The chosen behaviour (Chana, 2026-12-23) is to leave: cancel every
order of ours, prove those cancels terminal, then close only the bot residual.

A flip keeps today's evidence path. Once the exit has started it finishes even
if the owner later removes their quantity. Owner orders are never cancelled.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.protect_core import (
    ProtectCtx,
    _trade_cursor,
    emit,
    notify,
    sync_attempts,
    take_checkpoint,
)
from jarvise_assist.quick_live.repo import append_event_in_tx
from jarvise_ingest.db import transaction

EVENT = "protect_mixed_exit"
_OPEN = frozenset({"OPEN", "PROTECTED"})
_SYNC = ("tp1", "tp2", "sl", "cancel")


@dataclass(frozen=True)
class MixedExitResult:
    """``status``: done, waiting, dry_run, blocked, incomplete, held, nothing, route, flip."""

    status: str
    detail: str = ""


def mixed_exit_started(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True when this intent has recorded that a mixed exit started."""
    return _event_step(conn, intent_id, "started")


def mixed_exit_pending(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True when a mixed exit started and has not recorded done."""
    return mixed_exit_started(conn, intent_id) and not _event_step(conn, intent_id, "done")


def mixed_exit_due(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    state: str | None,
    actions: Sequence[Any],
) -> bool:
    """True when the picker should run the mixed-exit task. Database only."""
    if state not in _OPEN:
        return False
    if any(getattr(item, "reason", "") == "side_mismatch" for item in actions):
        return False
    if mixed_exit_pending(conn, intent_id):
        return True
    if _not_mixed_watermark(conn, intent_id) == _trade_cursor(conn, venue, account_fp, symbol):
        return False
    bot_qty, owner_qty = _ledger_qtys(conn, venue, account_fp, symbol, intent_id)
    return bot_qty > 0 and owner_qty > 0


def finish_mixed_exit_cleanup(ctx: ProtectCtx, settled: Any = None) -> None:
    """Record mixed-exit done only after settle proved every order of ours terminal."""
    if not mixed_exit_pending(ctx.conn, ctx.intent_id):
        return
    if settled is None:
        from jarvise_assist.quick_live.protect_settle import run_settle

        settled = run_settle(ctx)
    open_ours = ctx.conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2')
          AND state IN ('ACCEPTED_NOT_TERMINAL', 'UNKNOWN_HELD', 'RECORDED', 'SENT')
        LIMIT 1
        """,
        (ctx.intent_id,),
    ).fetchone()
    if open_ours is not None or getattr(settled, "status", "") != "cleaned":
        notify(ctx, "mixed_exit_cleanup_waiting", once=True)
        return
    cp = take_checkpoint(ctx)
    if cp.complete:
        owner = str(cp.owner_qty)
        emit(ctx, EVENT, "done", owner_qty=owner)
        notify(ctx, "mixed_exit_done", qty=owner)
        return
    stored = _last_complete_owner_qty(ctx.conn, ctx.intent_id)
    if stored is None:
        emit(ctx, EVENT, "done", owner_qty=None)
        notify(ctx, "mixed_exit_done_unconfirmed")
        return
    emit(ctx, EVENT, "done", owner_qty=stored)
    notify(ctx, "mixed_exit_done", qty=stored)


def handover_if_mixed(ctx: ProtectCtx, cp: Any) -> str | None:
    """Hand a fresh mixed checkpoint to mixed-exit before any other write."""
    if not getattr(cp, "complete", False) or cp.snap is None:
        return None
    if mixed_exit_started(ctx.conn, ctx.intent_id):
        return None
    if cp.mixed and cp.bot_qty > 0 and not cp.flip:
        return run_mixed_exit(ctx).status
    return None


def run_mixed_exit(ctx: ProtectCtx) -> MixedExitResult:
    """Cancel our resting orders, prove those cancels, then close the bot residual."""
    if not ctx.route.allowed:
        return MixedExitResult("route", ctx.route.reason)
    sync_attempts(ctx, _SYNC)
    cp = take_checkpoint(ctx)
    from jarvise_assist.quick_live.protect_settle import hold_for_evidence

    held = hold_for_evidence(ctx, cp)
    if held is not None:
        return MixedExitResult("held", held.status)
    if not cp.complete or cp.snap is None:
        emit(ctx, EVENT, "blocked", reason=cp.reason)
        return MixedExitResult("incomplete", cp.reason)
    emit(ctx, EVENT, "checkpoint", owner_qty=str(cp.owner_qty), bot_qty=str(cp.bot_qty))
    started = mixed_exit_started(ctx.conn, ctx.intent_id)
    if cp.flip:
        if not started:
            _record_not_mixed(ctx, cp.trade_version)
        return MixedExitResult("flip", "flip")
    if started and cp.bot_qty == 0:
        from jarvise_assist.quick_live.protect_close import close_bot

        closed = close_bot(ctx, "mixed_exit", via_mixed_exit=True)
        if closed.status == "closed":
            if mixed_exit_pending(ctx.conn, ctx.intent_id):
                return MixedExitResult("waiting", "cleanup")
            return MixedExitResult("done", "closed")
        return MixedExitResult("waiting", closed.status)
    if not started:
        if not (cp.mixed and cp.bot_qty > 0):
            _record_not_mixed(ctx, cp.trade_version)
            return MixedExitResult("nothing")
        if not _record_started(ctx, cp):
            return MixedExitResult("blocked", "started_unrecorded")
        notify(ctx, "mixed_exit_started", once=True)
    waiting = _cancel_ours(ctx, cp)
    if waiting is not None:
        return waiting
    blocked = _pre_close_wait(ctx)
    if blocked is not None:
        return blocked
    from jarvise_assist.quick_live.protect_close import close_bot

    closed = close_bot(ctx, "mixed_exit", via_mixed_exit=True)
    if closed.status == "dry_run":
        emit(ctx, EVENT, "dry_run", leg="close")
        return MixedExitResult("dry_run", "close")
    if closed.status == "dust":
        return _finish_dust(ctx, closed.detail)
    if closed.status == "closed":
        if mixed_exit_pending(ctx.conn, ctx.intent_id):
            return MixedExitResult("waiting", "cleanup")
        return MixedExitResult("done", "closed")
    emit(ctx, EVENT, "wait", reason=closed.status, detail=closed.detail)
    return MixedExitResult("waiting", closed.status)


def _cancel_ours(ctx: ProtectCtx, cp: Any) -> MixedExitResult | None:
    """Cancel every resting stop and TP of ours. None when every cancel is proven."""
    from jarvise_assist.quick_live.protect_ladder import _cancel, _leg_state, _own_stops

    targets: list[tuple[str, str]] = []
    for stop, algo_id, _attempt in _own_stops(ctx, cp):
        targets.append((stop.order_id, algo_id))
    for leg in ("tp1", "tp2"):
        for client, algo_id, _qty, _trigger in _leg_state(ctx, cp, leg).live:
            targets.append((client, algo_id))
    if not targets:
        return None
    unproven = False
    for client_id, algo_id in targets:
        done = _cancel(ctx, client_id, algo_id)
        if done is None:
            emit(ctx, EVENT, "cancelled", target=client_id)
            continue
        if done.status == "dry_run":
            emit(ctx, EVENT, "dry_run", leg="cancel", target=client_id)
            return MixedExitResult("dry_run", "cancel")
        unproven = True
        emit(ctx, EVENT, "wait", reason="cancel_unproven", target=client_id)
    if unproven:
        notify(ctx, "mixed_exit_waiting", once=True)
        return MixedExitResult("waiting", "cancel_unproven")
    # A cancel this pass may have finished; re-read so a still-resting order
    # cannot sit next to the close.
    sync_attempts(ctx, _SYNC)
    fresh = take_checkpoint(ctx)
    if not fresh.complete or fresh.snap is None:
        emit(ctx, EVENT, "blocked", reason=fresh.reason)
        return MixedExitResult("incomplete", fresh.reason)
    still = _own_stops(ctx, fresh)
    still_tp = [item for leg in ("tp1", "tp2") for item in _leg_state(ctx, fresh, leg).live]
    if still or still_tp:
        emit(ctx, EVENT, "wait", reason="cancel_unproven")
        notify(ctx, "mixed_exit_waiting", once=True)
        return MixedExitResult("waiting", "cancel_unproven")
    return None


def _pre_close_wait(ctx: ProtectCtx) -> MixedExitResult | None:
    """Wait when any of our stop or TP attempts may still rest. None: close may run."""
    from jarvise_assist.quick_live.protect_ladder import _leg_state, _resting_algo

    sync_attempts(ctx, _SYNC)
    fresh = take_checkpoint(ctx)
    if not fresh.complete or fresh.snap is None:
        emit(ctx, EVENT, "blocked", reason=fresh.reason)
        return MixedExitResult("incomplete", fresh.reason)
    if fresh.bot_qty <= 0:
        return None
    in_doubt = ctx.conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2')
          AND state IN ('RECORDED', 'SENT', 'UNKNOWN_HELD')
        LIMIT 1
        """,
        (ctx.intent_id,),
    ).fetchone()
    tp1 = _leg_state(ctx, fresh, "tp1")
    tp2 = _leg_state(ctx, fresh, "tp2")
    unresolved_tp = tp1.unresolved or tp2.unresolved
    live_tp = bool(tp1.live or tp2.live)
    sl_not_new = False
    rows = ctx.conn.execute(
        """
        SELECT client_order_id FROM assist_quick_attempt
        WHERE intent_id=? AND leg='sl' AND state='ACCEPTED_NOT_TERMINAL'
        """,
        (ctx.intent_id,),
    ).fetchall()
    resting_ids = {stop.order_id for stop in fresh.stops if not stop.owner}
    for row in rows:
        client = str(row["client_order_id"])
        resting = _resting_algo(fresh, client)
        status = "" if resting is None else str(resting.get("algoStatus") or "NEW").upper()
        if client not in resting_ids or resting is None or status != "NEW":
            sl_not_new = True
            break
    our_stop_rests = any(not stop.owner for stop in fresh.stops)
    if in_doubt is None and not unresolved_tp and not live_tp and not sl_not_new and not our_stop_rests:
        return None
    emit(ctx, EVENT, "wait", reason="attempt_unresolved")
    notify(ctx, "mixed_exit_waiting", once=True)
    return MixedExitResult("waiting", "attempt_unresolved")


def _record_started(ctx: ProtectCtx, cp: Any) -> bool:
    """Persist the started marker. False when the write fails; the caller sends nothing."""
    payload: dict[str, object] = {
        "step": "started",
        "generation": ctx.generation,
        "bot_qty": str(cp.bot_qty),
        "owner_qty": str(cp.owner_qty),
    }
    try:
        with transaction(ctx.conn):
            append_event_in_tx(
                ctx.conn,
                kind=EVENT,
                now_ms=ctx.now_ms(),
                venue=ctx.venue,
                symbol=ctx.symbol,
                epoch=ctx.epoch,
                intent_id=ctx.intent_id,
                attempt_id=None,
                detail=payload,
            )
    except (sqlite3.Error, ValueError):
        return False
    return True


def _finish_dust(ctx: ProtectCtx, residual: str) -> MixedExitResult:
    """Close an exact below-minimum residual, or leave it with the owner as dust."""
    from jarvise_assist.quick_live.protect_close import EXACT_RESIDUAL_REASON, close_bot

    qty = Decimal(residual)
    try:
        filters = ctx.writer.symbol_filters(ctx.symbol)
    except Exception:
        filters = None
    can_exact = filters is not None and qty > 0 and qty >= filters.min_qty
    if can_exact:
        exact = close_bot(ctx, EXACT_RESIDUAL_REASON, via_mixed_exit=True)
        if exact.status == "closed":
            if mixed_exit_pending(ctx.conn, ctx.intent_id):
                return MixedExitResult("waiting", "cleanup")
            return MixedExitResult("done", "closed")
        if exact.status not in {"dust", "blocked", "failed"}:
            emit(ctx, EVENT, "wait", reason=exact.status, detail=exact.detail)
            return MixedExitResult("waiting", exact.status)
    emit(ctx, EVENT, "done", reason="dust_left", residual=residual)
    notify(ctx, "mixed_exit_dust_left", qty=residual, once=True)
    from jarvise_assist.quick_live.protect_close import set_state

    set_state(ctx, "RELEASED_OPEN", flat=False)
    emit(ctx, "protect_hold", "released", reason="dust_left")
    return MixedExitResult("done", "dust_left")


def _record_not_mixed(ctx: ProtectCtx, watermark: int | None) -> None:
    emit(
        ctx,
        EVENT,
        "not_mixed",
        watermark=watermark,
    )


def _last_complete_owner_qty(conn: sqlite3.Connection, intent_id: str) -> str | None:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id DESC",
        (intent_id, EVENT),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict):
            continue
        owner = detail.get("owner_qty")
        if isinstance(owner, str) and owner not in {"", "0"}:
            return owner
        if (
            isinstance(owner, str)
            and owner == "0"
            and detail.get("step") in {"checkpoint", "started", "done"}
        ):
            return owner
    return None


def _not_mixed_watermark(conn: sqlite3.Connection, intent_id: str) -> object:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id DESC",
        (intent_id, EVENT),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if isinstance(detail, dict) and detail.get("step") == "not_mixed":
            return detail.get("watermark")
    return object()


def _ledger_qtys(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
) -> tuple[Decimal, Decimal]:
    """Bot residual and owner quantity from the ingested ledger. No exchange read."""
    view = project(conn, venue, account_fp)
    bot = view.open_qty(symbol)
    plan = conn.execute(
        """
        SELECT generation_start_trade_id FROM assist_quick_intent_plan
        WHERE intent_id=? AND venue=? AND account_fp=? AND symbol=?
        """,
        (intent_id, venue, account_fp, symbol),
    ).fetchone()
    if plan is None:
        return bot, Decimal("0")
    start = int(plan["generation_start_trade_id"])
    rows = conn.execute(
        """
        SELECT qty_signed FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND trade_id>?
        """,
        (venue, account_fp, symbol, start),
    ).fetchall()
    position = sum((Decimal(str(row["qty_signed"])) for row in rows), Decimal("0"))
    owner = max(Decimal("0"), abs(position) - bot)
    return bot, owner


def _event_step(conn: sqlite3.Connection, intent_id: str, step: str) -> bool:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id DESC",
        (intent_id, EVENT),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if isinstance(detail, dict) and detail.get("step") == step:
            return True
    return False
