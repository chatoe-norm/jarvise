"""Release a mixed Quick position to the owner, on the protective-order contract.

On Binance one-way mode a reduceOnly order caps at the whole position. When the
owner adds on a coin Quick holds, any resting bot stop or TP can close owner
quantity. The bot never sends a market close on a mixed position: it cancels
every order of ours, proves those cancels terminal, then releases the whole
position to the owner.

The rules live in ``protect_contract``: MIXED on a final checkpoint opens a cleanup
obligation and records ``started`` in one transaction (``handover_mixed``);
``service_cancels`` cancels and proves every owned order; ``finish`` releases (or
cleans at a zero residual) in the same transaction that clears the obligation.
This module keeps the task entry points and the names the tests import.

A flip keeps today's evidence path. Once the exit has started it finishes even
if the owner later removes their quantity. Owner orders are never cancelled.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live.alerts import Alerter, episode_alert_key, write_allowed
from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.protect_core import (
    NoticeCtx,
    ProtectCtx,
    _trade_cursor,
    emit,
    emit_raising,
    notify,
    stored_intent_state,
    sync_attempts,
    take_checkpoint,
)
from jarvise_assist.quick_live.repo import append_event_in_tx

logger = logging.getLogger(__name__)

EVENT = contract.MIXED_EVENT
_OPEN = frozenset({"OPEN", "PROTECTED"})
_SYNC = ("tp1", "tp2", "sl")
_HELD = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED", "CLEANED", "FLAT"})

__all__ = [
    "EVENT",
    "MixedExitResult",
    "append_event_in_tx",
    "cancel_released_leftovers",
    "finish_mixed_exit_cleanup",
    "handover_if_mixed",
    "handover_mixed",
    "mixed_exit_due",
    "mixed_exit_pending",
    "mixed_exit_started",
    "mixed_release_episode",
    "release_mixed",
    "run_mixed_exit",
    "run_released",
]


@dataclass(frozen=True)
class MixedExitResult:
    """``status``: done, waiting, dry_run, blocked, incomplete, held, nothing, route, flip, stale."""

    status: str
    detail: str = ""


def mixed_exit_started(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True when this episode has recorded that a mixed exit started."""
    found = contract._newest(
        conn, intent_id, {EVENT: frozenset({"started"})}, after=contract.episode_start(conn, intent_id)
    )
    return found is not None


def mixed_exit_pending(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True when a mixed exit started in this episode and has not recorded done."""
    return contract.mixed_pending(conn, intent_id)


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


def mixed_release_episode(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True when the current episode released a mixed position to the owner."""
    release = contract.current_release(conn, intent_id)
    return release is not None and release.mixed


# --- task entry points -----------------------------------------------------------------------


def run_mixed_exit(ctx: ProtectCtx) -> MixedExitResult:
    """Start the mixed exit on a MIXED checkpoint, or carry on a pending one."""
    ctx.cancelled_targets.clear()
    if not ctx.route.allowed:
        return MixedExitResult("route", ctx.route.reason)
    sync_attempts(ctx, _SYNC)
    cp = take_checkpoint(ctx)
    from jarvise_assist.quick_live.protect_settle import hold_for_evidence

    held = hold_for_evidence(ctx, cp)
    if held is not None:
        return MixedExitResult("held", held.status)
    started = mixed_exit_pending(ctx.conn, ctx.intent_id)
    if started:
        # Cleanup does not need a complete checkpoint: cancels and proofs go by owned id.
        if cp.flip:
            return MixedExitResult("flip", "flip")
        return _service(ctx)
    if not cp.complete or cp.snap is None:
        emit(ctx, EVENT, "blocked", reason=cp.reason)
        return MixedExitResult("incomplete", cp.reason)
    emit(ctx, EVENT, "checkpoint", owner_qty=str(cp.owner_qty), bot_qty=str(cp.bot_qty))
    if cp.flip:
        _record_not_mixed(ctx, cp.trade_version)
        return MixedExitResult("flip", "flip")
    if contract.classify(cp) is not contract.Ownership.MIXED:
        _record_not_mixed(ctx, cp.trade_version)
        return MixedExitResult("nothing")
    return handover_mixed(ctx, cp)


def handover_mixed(ctx: ProtectCtx, cp: Any) -> MixedExitResult:
    """MIXED at a write or a transition: obligation + ``started`` in one transaction, then cleanup.

    The write that saw MIXED is dropped by its caller and never retried.
    """
    if not mixed_exit_pending(ctx.conn, ctx.intent_id):
        if cp is None or not cp.complete or cp.snap is None:
            return MixedExitResult("incomplete", getattr(cp, "reason", "no_checkpoint"))
        if contract.classify(cp) is not contract.Ownership.MIXED:
            return MixedExitResult("nothing")
        if not _record_started(ctx, cp):
            return MixedExitResult("blocked", "started_unrecorded")
        notify(ctx, "mixed_exit_started", once=True)
    return _service(ctx)


def handover_if_mixed(ctx: ProtectCtx, cp: Any) -> str | None:
    """Hand a mixed checkpoint (or a pending mixed exit) to the mixed exit. None: carry on.

    A held intent is classified too: an ordinary release that turned mixed loses
    its kept stop (I2.4) and owes cleanup, but it is never released again here.
    """
    _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    complete = bool(getattr(cp, "complete", False)) and getattr(cp, "snap", None) is not None
    if stored in _HELD:
        if complete and contract.classify(cp) is contract.Ownership.MIXED:
            if contract.retention_valid(ctx.conn, ctx.intent_id) is not None:
                contract.open_obligation(ctx, "release_mixed")
        return "held"
    if mixed_exit_pending(ctx.conn, ctx.intent_id):
        return run_mixed_exit(ctx).status
    if complete and contract.classify(cp) is contract.Ownership.MIXED:
        return handover_mixed(ctx, cp).status
    return None


def _service(ctx: ProtectCtx) -> MixedExitResult:
    result = contract.service_obligation(ctx)
    if result.status == "waiting":
        emit(ctx, EVENT, "wait", reason=result.detail)
    return _result(result)


def _result(result: contract.ServiceResult) -> MixedExitResult:
    if result.status in {"released", "cleaned"}:
        return MixedExitResult("done", result.status)
    return MixedExitResult(result.status, result.detail)


def _record_started(ctx: ProtectCtx, cp: Any) -> bool:
    """Obligation open + ``started`` in one transaction. False when refused or not written."""
    try:
        contract.transition(
            ctx,
            contract.bound_token(ctx).lifecycle or "OPEN",
            cp=cp,
            reason="mixed_exit",
            obligation="open",
            events=(
                (
                    EVENT,
                    {"step": "started", "bot_qty": str(cp.bot_qty), "owner_qty": str(cp.owner_qty)},
                ),
            ),
        )
    except contract.TransitionRefused as refused:
        emit(ctx, EVENT, "blocked", reason=refused.reason)
        return False
    except (sqlite3.Error, ValueError, TypeError):
        return False
    return True


def release_mixed(ctx: ProtectCtx, cp: Any) -> MixedExitResult:
    """Hand the whole mixed position to the owner. No market close.

    ``RELEASED_OPEN`` + ``released`` + ``done`` + obligation cleared, in one transaction.
    """
    try:
        contract.transition(
            ctx,
            "RELEASED_OPEN",
            cp=cp,
            reason="mixed_exit_released",
            obligation="clear",
            flat=False,
            events=(
                (
                    "protect_hold",
                    {
                        "step": "released",
                        "reason": "mixed_exit",
                        "released_qty": None if cp.exchange_qty is None else str(cp.exchange_qty),
                        "released_side": cp.exchange_side,
                    },
                ),
                (
                    EVENT,
                    {
                        "step": "done",
                        "reason": "released",
                        "bot_qty": str(cp.bot_qty),
                        "owner_qty": str(cp.owner_qty),
                    },
                ),
            ),
        )
    except contract.TransitionRefused as refused:
        return MixedExitResult("blocked", refused.reason)
    except (sqlite3.Error, ValueError, TypeError):
        return MixedExitResult("blocked", "release_unrecorded")
    _release_alert_due(ctx)
    return MixedExitResult("done", "released")


def _release_mixed(ctx: ProtectCtx, cp: Any) -> MixedExitResult:
    return release_mixed(ctx, cp)


def reconcile_notice(ctx: ProtectCtx | NoticeCtx, kind: str) -> bool:
    """Retry an unstamped notice or repair its audit. Only the episode stamp proves delivery."""
    conn, intent = ctx.conn, ctx.intent_id
    step = {"mixed_exit_released": "release_alert_sent", "mixed_exit_done": "done_alert_sent"}[kind]
    token = contract.token_for(conn, intent)
    expected = "CLEANED" if kind == "mixed_exit_done" else "RELEASED_OPEN"
    if token.lifecycle != expected or token.position_gen != ctx.generation:
        return False
    if isinstance(ctx, ProtectCtx) and token != contract.bound_token(ctx):
        return False
    start = contract.episode_start(conn, intent)
    key = episode_alert_key(conn, kind, ctx.symbol, intent, ctx.generation)

    def delivered() -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM assist_quick_alert_state WHERE alert_key=? AND last_sent_ms IS NOT NULL",
                (key,),
            ).fetchone()
            is not None
        )

    def recorded() -> bool:
        event = contract._newest(conn, intent, {EVENT: frozenset({step})}, after=start)
        # Older release events have no key but do carry the generation.
        return (
            event is not None
            and event[2].get("generation") == ctx.generation
            and event[2].get("alert_key", key) == key
        )

    if not delivered():
        notify(ctx, kind, once=True)
        if not delivered():
            return False
    if recorded():
        return True
    try:
        # A guard and a worker can both see the same missing event. Serialize only
        # the database checks and append, never the send.
        emit_raising(
            ctx,
            EVENT,
            step,
            alert_key=key,
            only_if=lambda: contract.token_for(conn, intent) == token and delivered() and not recorded(),
        )
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("quick mixed notice audit failed: %s", type(exc).__name__)
    return True


def recover_cleaned_notices(conn: sqlite3.Connection, alerts: Alerter, now_ms: int) -> None:
    """A mixed cleanup leaves no picker task. Queue its missing text for the bounded guard flush."""
    rows = conn.execute(
        """
        SELECT i.intent_id, i.venue, i.symbol, e.id, e.detail_json
          FROM assist_quick_event e JOIN assist_quick_intent i USING(intent_id)
         WHERE i.origin='quick' AND i.state='CLEANED' AND e.kind=?
           AND json_valid(e.detail_json) AND json_extract(e.detail_json,'$.step')='done'
           AND json_extract(e.detail_json,'$.reason')='cleaned'
           AND NOT EXISTS (
               SELECT 1 FROM assist_quick_event a JOIN assist_quick_alert_state s
                 ON s.alert_key=json_extract(a.detail_json,'$.alert_key')
                WHERE a.intent_id=e.intent_id AND a.kind=e.kind AND a.id>e.id
                  AND json_valid(a.detail_json) AND json_extract(a.detail_json,'$.step')='done_alert_sent'
                  AND s.last_sent_ms IS NOT NULL
           )
        """,
        (EVENT,),
    ).fetchall()
    for row in rows:
        if not write_allowed():
            return
        intent = str(row["intent_id"])
        if row["id"] <= contract.episode_start(conn, intent) or contract.obligation_open(conn, intent):
            continue
        generation = contract._detail(row["detail_json"]).get("generation")
        if type(generation) is int:
            ctx = NoticeCtx(conn, alerts, row["venue"], row["symbol"], intent, generation, lambda: now_ms)
            reconcile_notice(ctx, "mixed_exit_done")


def finish_mixed_exit_cleanup(ctx: ProtectCtx, settled: Any = None) -> None:
    """Kept for callers. ``done`` is written only with CLEANED (settle) or the release itself."""
    if not mixed_exit_pending(ctx.conn, ctx.intent_id):
        return
    if settled is None:
        from jarvise_assist.quick_live.protect_settle import run_settle

        run_settle(ctx)
    if mixed_exit_pending(ctx.conn, ctx.intent_id):
        notify(ctx, "mixed_exit_cleanup_waiting", once=True)


def run_released(ctx: ProtectCtx) -> str:
    """Follow-up for RELEASED_OPEN: the stop-keeping check, cleanup, then settle when flat.

    An ordinary release keeps its stop only while the venue still shows the released
    quantity on the released side with no owner quantity (I2.4). Any change opens
    the cleanup obligation (``retention_lost``), and the stop is never kept again in
    this episode. A zero position with anything of ours unproven opens ``flat_seen``.
    """
    ctx.cancelled_targets.clear()
    if contract.obligation_open(ctx.conn, ctx.intent_id):
        return contract.service_obligation(ctx).status
    release = contract.retention_valid(ctx.conn, ctx.intent_id)
    cp = take_checkpoint(ctx)
    if release is not None and _retention_lost(release, cp):
        contract.open_obligation(ctx, "retention_lost")
    if contract.obligation_open(ctx.conn, ctx.intent_id):
        return contract.service_obligation(ctx).status
    if mixed_release_episode(ctx.conn, ctx.intent_id):
        observed = _alert_released_leftovers(ctx)
        if contract.obligation_open(ctx.conn, ctx.intent_id):
            return contract.service_obligation(ctx).status
        if observed:
            _release_alert_due(ctx)
    flat = cp.exchange_qty is not None and cp.exchange_qty == 0
    if flat and contract._ack_needed(ctx):
        return "pending"
    if flat and cp.complete:
        from jarvise_assist.quick_live.protect_settle import _settle_released

        return _settle_released(ctx).status
    return "pending"


def _retention_lost(release: contract.Release, cp: Any) -> bool:
    """I2.4 on the newest known reading. An unknown quantity changes nothing."""
    if cp.exchange_qty is None:
        return False
    if cp.exchange_qty == 0:
        return True
    if release.qty is not None and cp.exchange_qty != release.qty:
        return True
    if release.side is not None and cp.exchange_side is not None and cp.exchange_side != release.side:
        return True
    return bool(cp.complete and cp.owner_qty > 0)


def _release_alert_due(ctx: ProtectCtx) -> bool:
    """Reconcile this mixed release and report whether delivery is still pending."""
    return mixed_release_episode(ctx.conn, ctx.intent_id) and not reconcile_notice(ctx, "mixed_exit_released")


def _alert_released_leftovers(ctx: ProtectCtx) -> bool:
    """Current-state leftover alert of a mixed release. Cleanup itself runs under the obligation."""
    snap = contract.snapshot(ctx)
    if snap is None or contract.obligation_open(ctx.conn, ctx.intent_id):
        notify(ctx, "released_leftover_orders", once=True)
        return False
    contract._alert_cleared(ctx)
    return True


def cancel_released_leftovers(ctx: ProtectCtx) -> int:
    """Cancel live owned orders of a released intent through the obligation. Returns DELETEs sent."""
    if not ctx.route.allowed:
        return 0
    before = _cancels(ctx)
    if not contract.obligation_open(ctx.conn, ctx.intent_id):
        contract.snapshot(ctx)
    if contract.obligation_open(ctx.conn, ctx.intent_id):
        contract.service_obligation(ctx)
    return _cancels(ctx) - before


def _cancels(ctx: ProtectCtx) -> int:
    row = ctx.conn.execute(
        "SELECT COUNT(*) AS n FROM assist_quick_attempt WHERE intent_id=? AND leg='cancel' AND state != 'ABORTED'",
        (ctx.intent_id,),
    ).fetchone()
    return 0 if row is None else int(row["n"])


def _record_not_mixed(ctx: ProtectCtx, watermark: int | None) -> None:
    emit_raising(ctx, EVENT, "not_mixed", watermark=watermark)


def _rearm_boundary(conn: sqlite3.Connection, intent_id: str) -> int:
    """Where the current episode began. The one boundary scan lives in ``protect_contract``."""
    return contract.episode_start(conn, intent_id)


def _not_mixed_watermark(conn: sqlite3.Connection, intent_id: str) -> object:
    found = contract._newest(
        conn, intent_id, {EVENT: frozenset({"not_mixed"})}, after=contract.episode_start(conn, intent_id)
    )
    return object() if found is None else found[2].get("watermark")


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
