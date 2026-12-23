"""Release a mixed Quick position to the owner.

On Binance one-way mode a reduceOnly order caps at the whole position. When the
owner adds on a coin Quick holds, any resting bot stop or TP can close owner
quantity. The bot never sends a market close on a mixed position: it cancels
every order of ours, proves those cancels terminal, then releases the whole
position to the owner.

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

from jarvise_assist.quick_live.fence import store_exchange_id
from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.protect_core import (
    ProtectCtx,
    _guard_module,
    _trade_cursor,
    emit,
    emit_raising,
    notify,
    sync_attempts,
    take_checkpoint,
)
from jarvise_assist.quick_live.repo import append_event_in_tx
from jarvise_ingest.db import transaction

EVENT = "protect_mixed_exit"
_OPEN = frozenset({"OPEN", "PROTECTED"})
_SYNC = ("tp1", "tp2", "sl", "cancel")
_ALGO_LEGS = frozenset({"sl", "tp1", "tp2"})
_TERMINAL = frozenset({"CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "FINISHED", "FILLED"})


@dataclass(frozen=True)
class MixedExitResult:
    """``status``: done, waiting, dry_run, blocked, incomplete, held, nothing, route, flip."""

    status: str
    detail: str = ""


@dataclass(frozen=True)
class RestingOrder:
    """One venue order that belongs to this intent."""

    kind: str
    client_id: str
    exchange_id: str


@dataclass(frozen=True)
class VenueSnapshot:
    """Fresh open orders and open algo orders. ``None`` fields mean the read failed."""

    orders: tuple[dict[str, Any], ...]
    algos: tuple[dict[str, Any], ...]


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
    emit_raising(ctx, EVENT, "done")
    notify(ctx, "mixed_exit_done")


def run_released(ctx: ProtectCtx) -> str:
    """Follow-up for RELEASED_OPEN: leftover cleanup, then settle if flat."""
    mixed = mixed_release_episode(ctx.conn, ctx.intent_id)
    cp = take_checkpoint(ctx)
    flat = cp.exchange_qty is not None and cp.exchange_qty == 0
    if flat or mixed:
        cancel_released_leftovers(ctx)
        _alert_released_leftovers(ctx)
    if mixed and _release_alert_due(ctx) and notify(ctx, "mixed_exit_released", once=True):
        try:
            emit_raising(ctx, EVENT, "release_alert_sent")
        except (sqlite3.Error, ValueError):
            pass
    if flat and cp.complete:
        from jarvise_assist.quick_live.protect_settle import _settle_released

        return _settle_released(ctx).status
    return "pending"


def mixed_release_episode(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True when the current episode released a mixed position to the owner."""
    boundary = _rearm_boundary(conn, intent_id)
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind=? AND id>?
        ORDER BY id DESC
        """,
        (intent_id, EVENT, boundary),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if isinstance(detail, dict) and detail.get("step") == "done" and detail.get("reason") == "released":
            return True
    return False


def read_venue_snapshot(ctx: ProtectCtx) -> VenueSnapshot | None:
    """Fresh open-orders and open-algo-orders read. None when either read fails."""
    guard = _guard_module()
    timeout_s = ctx.settings.read_timeout_s
    orders, orders_ok = guard._call(ctx.reader.open_orders, symbol=ctx.symbol, timeout_s=timeout_s)
    algos, algos_ok = guard._call(ctx.reader.open_algo_orders, symbol=ctx.symbol, timeout_s=timeout_s)
    if not (orders_ok and algos_ok):
        return None
    order_rows = tuple(row for row in list(orders or []) if isinstance(row, dict))
    algo_rows = tuple(row for row in list(algos or []) if isinstance(row, dict))
    return VenueSnapshot(order_rows, algo_rows)


def our_resting_orders(ctx: ProtectCtx, snapshot: Any) -> list[RestingOrder]:
    """This intent's resting orders on ``snapshot``, matched by attempt row."""
    attempts = list(
        ctx.conn.execute(
            """
            SELECT leg, client_order_id, exchange_order_id FROM assist_quick_attempt
            WHERE intent_id=? AND venue=? AND account_fp=? AND symbol=?
            """,
            (ctx.intent_id, ctx.venue, ctx.account_fp, ctx.symbol),
        )
    )
    found: list[RestingOrder] = []
    seen: set[tuple[str, str, str]] = set()
    for row in _snapshot_rows(snapshot, algo=False):
        matched = _match_attempt(attempts, row, algo=False)
        if matched is None:
            continue
        item = RestingOrder("regular", matched[0], matched[1])
        key = (item.kind, item.client_id, item.exchange_id)
        if key not in seen:
            seen.add(key)
            found.append(item)
    for row in _snapshot_rows(snapshot, algo=True):
        matched = _match_attempt(attempts, row, algo=True)
        if matched is None:
            continue
        item = RestingOrder("algo", matched[0], matched[1])
        key = (item.kind, item.client_id, item.exchange_id)
        if key not in seen:
            seen.add(key)
            found.append(item)
    child_ids = {
        str(row["exchange_id"])
        for row in ctx.conn.execute(
            """
            SELECT exchange_id FROM assist_quick_order_ref
            WHERE intent_id=? AND venue=? AND account_fp=? AND symbol=?
              AND kind='regular' AND role='algo_child'
            """,
            (ctx.intent_id, ctx.venue, ctx.account_fp, ctx.symbol),
        )
    }
    for row in _snapshot_rows(snapshot, algo=False):
        exchange = str(row.get("orderId") or "")
        if exchange == "" or exchange not in child_ids:
            continue
        client = str(row.get("clientOrderId") or "")
        item = RestingOrder("regular", client, exchange)
        key = (item.kind, item.client_id, item.exchange_id)
        if key not in seen:
            seen.add(key)
            found.append(item)
    return found


def _snapshot_rows(snapshot: Any, *, algo: bool) -> list[dict[str, Any]]:
    if snapshot is None:
        return []
    raw = getattr(snapshot, "algos" if algo else "orders", ())
    rows: list[dict[str, Any]] = []
    for row in list(raw or []):
        if not isinstance(row, dict):
            continue
        status = str(row.get("algoStatus") or row.get("status") or "NEW").upper()
        if status in _TERMINAL:
            continue
        rows.append(row)
    return rows


def _norm_exchange(raw: object, *, algo: bool) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return store_exchange_id(text, algo=algo)
    except (TypeError, ValueError):
        return None


def _match_attempt(attempts: list[Any], row: dict[str, Any], *, algo: bool) -> tuple[str, str] | None:
    client = str((row.get("clientAlgoId") if algo else row.get("clientOrderId")) or "")
    exchange = str((row.get("algoId") if algo else row.get("orderId")) or "")
    venue_id = _norm_exchange(exchange, algo=algo)
    for attempt in attempts:
        leg = str(attempt["leg"])
        if algo != (leg in _ALGO_LEGS):
            continue
        attempt_client = str(attempt["client_order_id"] or "")
        if client and attempt_client and client == attempt_client:
            return attempt_client, exchange
        stored = _norm_exchange(attempt["exchange_order_id"], algo=algo)
        if venue_id and stored and venue_id == stored and (not client or client != attempt_client):
            return attempt_client, exchange
    return None


def orders_unproven(ctx: ProtectCtx) -> bool:
    """True when a fresh query or snapshot cannot prove every order of ours gone."""
    snapshot = read_venue_snapshot(ctx)
    if snapshot is None or our_resting_orders(ctx, snapshot):
        return True
    guard = _guard_module()
    timeout_s = ctx.settings.read_timeout_s
    rows = ctx.conn.execute(
        """
        SELECT leg, client_order_id FROM assist_quick_attempt
        WHERE intent_id=? AND venue=? AND account_fp=? AND symbol=?
          AND leg IN ('sl', 'tp1', 'tp2')
        """,
        (ctx.intent_id, ctx.venue, ctx.account_fp, ctx.symbol),
    ).fetchall()
    for row in rows:
        client = str(row["client_order_id"] or "")
        if client == "":
            continue
        body, ok = guard._call(
            ctx.reader.query_algo_order,
            symbol=ctx.symbol,
            client_algo_id=client,
            timeout_s=timeout_s,
        )
        if not ok:
            return True
        # A missing body is not a positive sighting. Rejected attempts query as
        # absent; a live reappearance answers NEW and keeps release pending.
        if body is None:
            continue
        if not isinstance(body, dict):
            return True
        status = str(body.get("algoStatus") or body.get("status") or "").upper()
        if status not in _TERMINAL:
            return True
    children = ctx.conn.execute(
        """
        SELECT exchange_id FROM assist_quick_order_ref
        WHERE intent_id=? AND venue=? AND account_fp=? AND symbol=?
          AND kind='regular' AND role='algo_child'
        """,
        (ctx.intent_id, ctx.venue, ctx.account_fp, ctx.symbol),
    ).fetchall()
    for child in children:
        exchange = str(child["exchange_id"] or "")
        live = next(
            (
                row
                for row in snapshot.orders
                if str(row.get("orderId") or "") == exchange
                and str(row.get("status") or "NEW").upper() not in _TERMINAL
            ),
            None,
        )
        if live is not None:
            return True
        client = str(live.get("clientOrderId") or "") if isinstance(live, dict) else ""
        if client:
            body, ok = guard._call(
                ctx.reader.query_order,
                symbol=ctx.symbol,
                orig_client_order_id=client,
                timeout_s=timeout_s,
            )
            if not ok:
                return True
            if body is None:
                continue
            if not isinstance(body, dict):
                return True
            status = str(body.get("status") or "").upper()
            if status not in _TERMINAL:
                return True
    return False


def _alert_released_leftovers(ctx: ProtectCtx) -> None:
    from jarvise_assist.quick_live.alerts import episode_alert_key

    snapshot = read_venue_snapshot(ctx)
    if snapshot is None:
        notify(ctx, "released_leftover_orders", once=True)
        return
    ours = our_resting_orders(ctx, snapshot)
    if ours:
        notify(ctx, "released_leftover_orders", once=True)
        return
    key = episode_alert_key(ctx.conn, "released_leftover_orders", ctx.symbol, ctx.intent_id, ctx.generation)
    sent = ctx.conn.execute(
        "SELECT last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?",
        (key,),
    ).fetchone()
    if sent is not None and sent["last_sent_ms"] is not None:
        notify(ctx, "released_leftover_cleared", once=True)


def _release_alert_due(ctx: ProtectCtx) -> bool:
    boundary = _rearm_boundary(ctx.conn, ctx.intent_id)
    rows = ctx.conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind=? AND id>?
        ORDER BY id DESC
        """,
        (ctx.intent_id, EVENT, boundary),
    ).fetchall()
    released = False
    sent = False
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict):
            continue
        if detail.get("step") == "done" and detail.get("reason") == "released":
            released = True
        if detail.get("step") == "release_alert_sent":
            sent = True
    return released and not sent


def handover_if_mixed(ctx: ProtectCtx, cp: Any) -> str | None:
    """Hand a fresh mixed checkpoint to mixed-exit before any other write."""
    from jarvise_assist.quick_live.protect_core import stored_intent_state

    _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    if stored in {"RELEASED_OPEN", "DETACHED", "QUARANTINED", "CLEANED", "FLAT"}:
        return "held"
    if not getattr(cp, "complete", False) or cp.snap is None:
        return None
    if mixed_exit_started(ctx.conn, ctx.intent_id):
        return None
    if cp.mixed and cp.bot_qty > 0 and not cp.flip:
        return run_mixed_exit(ctx).status
    return None


def run_mixed_exit(ctx: ProtectCtx) -> MixedExitResult:
    """Cancel our resting orders, prove those cancels, then release the position."""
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
    sync_attempts(ctx, _SYNC + ("trim", "close", "entry", "limit"))
    fresh = take_checkpoint(ctx)
    if not fresh.complete or fresh.snap is None:
        emit(ctx, EVENT, "blocked", reason=fresh.reason)
        return MixedExitResult("incomplete", fresh.reason)
    blocked = _pre_close_wait(ctx, fresh)
    if blocked is not None:
        return blocked
    if fresh.bot_qty == 0:
        from jarvise_assist.quick_live.protect_settle import run_settle

        settled = run_settle(ctx)
        finish_mixed_exit_cleanup(ctx, settled)
        if mixed_exit_pending(ctx.conn, ctx.intent_id):
            return MixedExitResult("waiting", "cleanup")
        return MixedExitResult("done", "cleaned")
    return _release_mixed(ctx, fresh)


def _cancel_ours(ctx: ProtectCtx, cp: Any) -> MixedExitResult | None:
    """Cancel every resting stop and TP of ours. None when every cancel is proven."""
    from jarvise_assist.quick_live.protect_ladder import _cancel, _leg_state

    targets: list[tuple[str, str]] = []
    snapshot = read_venue_snapshot(ctx)
    ours = [] if snapshot is None else our_resting_orders(ctx, snapshot)
    algo_rows = {} if snapshot is None else {str(row.get("algoId") or ""): row for row in snapshot.algos}
    from jarvise_assist.quick_live.protect_settle import _cancel_one

    unproven = False
    for item in ours:
        if item.kind == "algo":
            continue
        sent = _cancel_one(ctx, item.client_id or item.exchange_id, "order", item.exchange_id)
        if sent.dry_run:
            return MixedExitResult("dry_run", "cancel")
        if not sent.sent:
            unproven = True
            emit(ctx, EVENT, "wait", reason="cancel_unproven", target=item.exchange_id)
    for item in ours:
        if item.kind != "algo":
            continue
        row = algo_rows.get(item.exchange_id, {})
        kind = str(row.get("orderType") or row.get("type") or "").upper()
        status = str(row.get("algoStatus") or row.get("status") or "NEW").upper()
        if kind in {"STOP_MARKET", "STOP", "STOP_LOSS", "STOP_LOSS_LIMIT"}:
            targets.append((item.client_id, item.exchange_id))
        elif kind in {"TAKE_PROFIT_MARKET", "TAKE_PROFIT"} and status == "NEW":
            targets.append((item.client_id, item.exchange_id))
    for leg in ("tp1", "tp2"):
        for client, algo_id, _qty, _trigger in _leg_state(ctx, cp, leg).live:
            if (client, algo_id) not in targets:
                targets.append((client, algo_id))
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
    snapshot = read_venue_snapshot(ctx)
    still = [] if snapshot is None else our_resting_orders(ctx, snapshot)
    still_tp = [item for leg in ("tp1", "tp2") for item in _leg_state(ctx, fresh, leg).live]
    if still or still_tp or snapshot is None:
        emit(ctx, EVENT, "wait", reason="cancel_unproven")
        notify(ctx, "mixed_exit_waiting", once=True)
        return MixedExitResult("waiting", "cancel_unproven")
    return None


def _pre_close_wait(ctx: ProtectCtx, fresh: Any) -> MixedExitResult | None:
    """Wait when any of our stop or TP attempts may still rest. None: release may run."""
    from jarvise_assist.quick_live.protect_ladder import _leg_state, _resting_algo

    if not fresh.complete or fresh.snap is None:
        emit(ctx, EVENT, "blocked", reason=fresh.reason)
        return MixedExitResult("incomplete", fresh.reason)
    in_doubt = ctx.conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE intent_id=? AND leg IN ('sl', 'tp1', 'tp2', 'trim', 'close', 'entry', 'limit', 'cancel')
          AND state IN ('RECORDED', 'SENT', 'UNKNOWN_HELD', 'ACCEPTED_NOT_TERMINAL')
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
    snapshot = read_venue_snapshot(ctx)
    if snapshot is None:
        emit(ctx, EVENT, "wait", reason="attempt_unresolved")
        notify(ctx, "mixed_exit_waiting", once=True)
        return MixedExitResult("waiting", "attempt_unresolved")
    ours = our_resting_orders(ctx, snapshot)
    resting_ids = {item.client_id for item in ours if item.kind == "algo"}
    for row in rows:
        client = str(row["client_order_id"])
        resting = _resting_algo(fresh, client)
        status = "" if resting is None else str(resting.get("algoStatus") or "NEW").upper()
        if client not in resting_ids or resting is None or status != "NEW":
            sl_not_new = True
            break
    our_stop_rests = any(item.kind == "algo" for item in ours)
    venue_ours = {item.client_id or item.exchange_id for item in ours}
    if (
        in_doubt is None
        and not unresolved_tp
        and not live_tp
        and not sl_not_new
        and not our_stop_rests
        and not venue_ours
        and not orders_unproven(ctx)
    ):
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


def _release_mixed(ctx: ProtectCtx, cp: Any) -> MixedExitResult:
    """Hand the whole mixed position to the owner. No market close."""
    from jarvise_assist.quick_live.protect_close import set_state_raising

    try:
        with transaction(ctx.conn):
            set_state_raising(ctx, "RELEASED_OPEN", flat=False)
            append_event_in_tx(
                ctx.conn,
                kind="protect_hold",
                now_ms=ctx.now_ms(),
                venue=ctx.venue,
                symbol=ctx.symbol,
                epoch=ctx.epoch,
                intent_id=ctx.intent_id,
                attempt_id=None,
                detail={"step": "released", "generation": ctx.generation, "reason": "mixed_exit"},
            )
            append_event_in_tx(
                ctx.conn,
                kind=EVENT,
                now_ms=ctx.now_ms(),
                venue=ctx.venue,
                symbol=ctx.symbol,
                epoch=ctx.epoch,
                intent_id=ctx.intent_id,
                attempt_id=None,
                detail={
                    "step": "done",
                    "generation": ctx.generation,
                    "reason": "released",
                    "bot_qty": str(cp.bot_qty),
                    "owner_qty": str(cp.owner_qty),
                },
            )
    except (sqlite3.Error, ValueError, TypeError):
        return MixedExitResult("blocked", "release_unrecorded")
    if notify(ctx, "mixed_exit_released", once=True):
        emit_raising(ctx, EVENT, "release_alert_sent")
    return MixedExitResult("done", "released")


def _record_not_mixed(ctx: ProtectCtx, watermark: int | None) -> None:
    emit_raising(
        ctx,
        EVENT,
        "not_mixed",
        watermark=watermark,
    )


def cancel_released_leftovers(ctx: ProtectCtx) -> int:
    """Cancel resting orders of this intent. Foreign and owner orders stay."""
    from jarvise_assist.quick_live.protect_settle import _cancel_one

    if not ctx.route.allowed:
        return 0
    snapshot = read_venue_snapshot(ctx)
    if snapshot is None:
        return 0
    sent = 0
    for item in our_resting_orders(ctx, snapshot):
        kind = "algo" if item.kind == "algo" else "order"
        result = _cancel_one(ctx, item.client_id, kind, item.exchange_id)
        if result.sent:
            sent += 1
    return sent


def _rearm_boundary(conn: sqlite3.Connection, intent_id: str) -> int:
    rows = conn.execute(
        """
        SELECT id, detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind='protect_hold'
        ORDER BY id DESC
        """,
        (intent_id,),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if isinstance(detail, dict) and detail.get("step") == "rearmed":
            return int(row["id"])
    return 0


def _not_mixed_watermark(conn: sqlite3.Connection, intent_id: str) -> object:
    boundary = _rearm_boundary(conn, intent_id)
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind=? AND id>?
        ORDER BY id DESC
        """,
        (intent_id, EVENT, boundary),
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
    boundary = _rearm_boundary(conn, intent_id)
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind=? AND id>?
        ORDER BY id DESC
        """,
        (intent_id, EVENT, boundary),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if isinstance(detail, dict) and detail.get("step") == step:
            return True
    return False
