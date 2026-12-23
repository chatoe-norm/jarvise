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
    emit,
    notify,
    sync_attempts,
    take_checkpoint,
)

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
    bot_qty, owner_qty = _ledger_qtys(conn, venue, account_fp, symbol, intent_id)
    return bot_qty > 0 and owner_qty > 0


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
    if cp.flip:
        return MixedExitResult("flip", "flip")
    started = mixed_exit_started(ctx.conn, ctx.intent_id)
    if started and cp.bot_qty == 0:
        from jarvise_assist.quick_live.protect_close import close_bot

        closed = close_bot(ctx, "mixed_exit")
        if closed.status == "closed":
            emit(ctx, EVENT, "done", owner_qty=str(cp.owner_qty))
            return MixedExitResult("done", "closed")
        return MixedExitResult("waiting", closed.status)
    if not started:
        if not (cp.mixed and cp.bot_qty > 0):
            return MixedExitResult("nothing")
        emit(ctx, EVENT, "started", bot_qty=str(cp.bot_qty), owner_qty=str(cp.owner_qty))
        notify(ctx, "mixed_exit_started", once=True)
    waiting = _cancel_ours(ctx, cp)
    if waiting is not None:
        return waiting
    from jarvise_assist.quick_live.protect_close import close_bot

    closed = close_bot(ctx, "mixed_exit")
    if closed.status == "dry_run":
        emit(ctx, EVENT, "dry_run", leg="close")
        return MixedExitResult("dry_run", "close")
    if closed.status == "closed":
        emit(ctx, EVENT, "done", owner_qty=str(cp.owner_qty))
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
