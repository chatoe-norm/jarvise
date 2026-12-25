"""Read-only dry-run soak report. Scores stored paper evidence. Writes nothing."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.quick_live.ledger import project
from jarvise_assist.quick_live.paper_sim import confirmed_preview, is_simulated_trade
from jarvise_assist.quick_live.quote import decimal_text
from jarvise_assist.quick_live.repo import inert_overrides
from jarvise_assist.quick_live.settings_inert import inert_int, parse_stored_inert
from jarvise_assist.quick_live.sla import GUARD_WRITE_KEYS, load_sla_inputs, sla_bounds

_DAY_MS = 86_400_000
_LIVE = frozenset({"NEW", "PARTIALLY_FILLED", "TRIGGERING", "TRIGGERED", "WORKING"})
_HOLD_STATES = frozenset({"QUARANTINED", "DETACHED", "SETTLE_PENDING"})
_DISPATCH_COLUMNS = (
    "dispatch_signed_ts_ms",
    "dispatch_recv_window_ms",
    "dispatch_payload_hash",
    "dispatch_lease_expires_mono_ms",
    "dispatch_lease_expires_wall_ms",
)
_PERCENTILES = (50, 90, 99)
_NOTES = "simulated fills, funding excluded; not evidence of live fill quality"
_CONTEXT_KEYS = frozenset({"quick_bot_enabled", "quick_soak_min_days", "quick_soak_min_trades"})


class SoakReportError(ValueError):
    """Bad soak-report argument. The CLI maps this to exit 2."""


@dataclass
class _Fill:
    trade_id: int
    qty_signed: Decimal
    realized_pnl: Decimal
    commission: Decimal
    event_ts_ms: int
    leg: str


@dataclass
class _OrderEvent:
    event_id: int
    created_at_ms: int
    kind: str
    exchange_id: str
    leg: str
    qty: Decimal
    executed_qty: Decimal
    status: str
    actual_order_id: str | None


@dataclass
class _Pass:
    finished_ms: int
    armed: int
    started_ms: int


@dataclass
class _Trade:
    intent_id: str
    symbol: str
    side: str
    state: str
    fills: list[_Fill]
    orders: list[_OrderEvent]
    restores: list[tuple[int, str | None]]
    losses_complete: bool
    preview_risk: Decimal | None
    phase: str
    residual: Decimal
    entry_ms: int
    closed_ms: int | None
    closing_leg: str | None
    net_pnl: Decimal
    r_multiple: Decimal | None
    completed: bool
    on_hold: bool


@dataclass
class _Window:
    kind: str
    intent_id: str
    symbol: str
    start_ms: int
    duration_ms: int


@dataclass
class _Snapshot:
    events: list[sqlite3.Row]
    fills: list[sqlite3.Row]
    attempts: list[sqlite3.Row]
    intents: dict[str, sqlite3.Row]
    refs: list[sqlite3.Row]
    heartbeat: sqlite3.Row | None
    paper_fp: str | None
    settings: dict[str, str]


def soak_report_payload(
    conn: sqlite3.Connection,
    *,
    since_ms: int | None,
    until_ms: int | None,
    now_ms: int,
) -> dict[str, object]:
    """Score the dry-run soak from one SQLite snapshot. Writes nothing."""
    if since_ms is not None and (type(since_ms) is not int or since_ms < 0):
        raise SoakReportError("since_ms")
    if until_ms is not None and (type(until_ms) is not int or until_ms < 0):
        raise SoakReportError("until_ms")
    end_ms = now_ms if until_ms is None else until_ms
    began = not conn.in_transaction
    if began:
        conn.execute("BEGIN")
    try:
        snap = _load(conn)
        start_ms, start_source = _run_start(snap.events, since_ms)
        if start_ms is None:
            return _insufficient_no_start(end_ms, snap)
        if end_ms < start_ms:
            raise SoakReportError("until_ms")
        trades = _trades(conn, snap, start_ms, end_ms)
        return _score(snap, trades, start_ms, end_ms, start_source)
    finally:
        if began and conn.in_transaction:
            conn.execute("COMMIT")


def exit_code_for(payload: dict[str, object]) -> int:
    verdict = payload.get("verdict")
    if verdict == "PASS":
        return 0
    if verdict == "INSUFFICIENT":
        return 3
    return 2


def _load(conn: sqlite3.Connection) -> _Snapshot:
    events = list(
        conn.execute(
            """
            SELECT id, intent_id, attempt_id, venue, symbol, kind, detail_json, created_at_ms
            FROM assist_quick_event
            ORDER BY id
            """
        )
    )
    fills = list(
        conn.execute(
            """
            SELECT venue, account_fp, symbol, trade_id, qty_signed, realized_pnl, commission,
                   event_ts_ms, intent_id, attempt_id, leg
            FROM assist_quick_fill
            ORDER BY event_ts_ms, trade_id
            """
        )
    )
    attempts = list(
        conn.execute(
            """
            SELECT attempt_id, intent_id, venue, symbol, leg, state, created_at_ms,
                   dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                   dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
            FROM assist_quick_attempt
            """
        )
    )
    intents = {
        str(row["intent_id"]): row
        for row in conn.execute("SELECT intent_id, venue, symbol, state FROM assist_quick_intent")
    }
    refs = list(
        conn.execute(
            """
            SELECT intent_id, kind, exchange_id, role, parent_exchange_id
            FROM assist_quick_order_ref
            """
        )
    )
    heartbeat = conn.execute(
        "SELECT quick_mode, guard_mode FROM assist_quick_heartbeat WHERE worker='guard'"
    ).fetchone()
    paper = conn.execute("SELECT account_fp FROM assist_quick_account WHERE venue='paper'").fetchone()
    paper_fp = None if paper is None else str(paper["account_fp"])
    return _Snapshot(
        events=events,
        fills=fills,
        attempts=attempts,
        intents=intents,
        refs=refs,
        heartbeat=heartbeat,
        paper_fp=paper_fp,
        settings=inert_overrides(conn),
    )


def _run_start(events: list[sqlite3.Row], since_ms: int | None) -> tuple[int | None, str | None]:
    if since_ms is not None:
        return since_ms, "since_ms"
    for event in events:
        if str(event["kind"]) != "setting":
            continue
        detail = _detail(event["detail_json"])
        if str(detail.get("key") or "") != "quick_bot_enabled":
            continue
        if str(detail.get("value") or "") != "on":
            continue
        return int(event["created_at_ms"]), "quick_bot_enabled"
    return None, None


def _insufficient_no_start(end_ms: int, snap: _Snapshot) -> dict[str, object]:
    empty_latency = _latency_block([], Decimal(1), no_sample=0)
    return {
        "ok": True,
        "verdict": "INSUFFICIENT",
        "reasons": ["no_start"],
        "run": {"start_ms": None, "end_ms": end_ms, "days": None, "start_source": None},
        "days": {"limit": _stored_int(snap.settings, "quick_soak_min_days"), "measured": None, "ok": False},
        "trades": {
            "limit": _stored_int(snap.settings, "quick_soak_min_trades"),
            "measured": 0,
            "ok": False,
            "completed": [],
            "open": [],
            "on_hold": [],
        },
        "signed_writes": {"limit": 0, "measured": 0, "ok": True, "attempt_ids": []},
        "duplicates": {"limit": 0, "measured": 0, "ok": True, "items": []},
        "unprotected": {
            "limit_ms": _detect_ms(snap.settings),
            "no_stop_max_ms": 0,
            "guard_gap_max_ms": 0,
            "ok": True,
            "windows": [],
        },
        "latency": {"gap_pass": empty_latency, "fill_to_stop": empty_latency, "ok": True},
        "trade_rows": [],
        "totals": {"wins": 0, "losses": 0, "net_usdt": "0", "net_r": "0"},
        "context": _context(snap, None, end_ms),
        "notes": _NOTES,
    }


def _trades(conn: sqlite3.Connection, snap: _Snapshot, start_ms: int, end_ms: int) -> list[_Trade]:
    fills_by_intent: dict[str, list[_Fill]] = {}
    for row in snap.fills:
        intent_id = row["intent_id"]
        if intent_id is None:
            continue
        qty = _decimal(row["qty_signed"])
        if qty is None:
            continue
        fills_by_intent.setdefault(str(intent_id), []).append(
            _Fill(
                trade_id=int(row["trade_id"]),
                qty_signed=qty,
                realized_pnl=_decimal(row["realized_pnl"]) or Decimal("0"),
                commission=_decimal(row["commission"]) or Decimal("0"),
                event_ts_ms=int(row["event_ts_ms"]),
                leg=str(row["leg"] or ""),
            )
        )
    orders_by_intent: dict[str, list[_OrderEvent]] = {}
    restores_by_intent: dict[str, list[tuple[int, str | None]]] = {}
    losses: set[str] = set()
    for event in snap.events:
        kind = str(event["kind"])
        intent_id = None if event["intent_id"] is None else str(event["intent_id"])
        detail = _detail(event["detail_json"])
        created = int(event["created_at_ms"])
        if created > end_ms:
            continue
        if kind == "paper_order" and intent_id is not None:
            exchange_id = str(detail.get("exchange_id") or "")
            order_kind = str(detail.get("kind") or "")
            if order_kind in {"regular", "algo"} and exchange_id:
                orders_by_intent.setdefault(intent_id, []).append(
                    _OrderEvent(
                        event_id=int(event["id"]),
                        created_at_ms=created,
                        kind=order_kind,
                        exchange_id=exchange_id,
                        leg=str(detail.get("leg") or ""),
                        qty=_decimal(detail.get("qty")) or Decimal("0"),
                        executed_qty=_decimal(detail.get("executed_qty")) or Decimal("0"),
                        status=str(detail.get("status") or "NEW"),
                        actual_order_id=(
                            None
                            if detail.get("actualOrderId") in (None, "")
                            else str(detail.get("actualOrderId"))
                        ),
                    )
                )
        elif kind == "protect_restore" and intent_id is not None and str(detail.get("step") or "") == "ok":
            attempt = None if event["attempt_id"] is None else str(event["attempt_id"])
            restores_by_intent.setdefault(intent_id, []).append((created, attempt))
        elif kind == "generation_flat" and intent_id is not None and detail.get("op") == "losses_complete":
            losses.add(intent_id)

    phases: dict[str, str] = {}
    if snap.paper_fp is not None:
        view = project(conn, "paper", snap.paper_fp, now_ms=end_ms)
        phases = {item.intent_id: item.phase for item in view.intents}

    found: list[_Trade] = []
    candidates = set(fills_by_intent) | set(snap.intents)
    for intent_id in sorted(candidates):
        if not is_simulated_trade(conn, intent_id):
            continue
        fills = [fill for fill in fills_by_intent.get(intent_id, []) if fill.event_ts_ms <= end_ms]
        entries = [fill for fill in fills if fill.leg == "entry"]
        if not entries:
            continue
        entry_ms = min(fill.event_ts_ms for fill in entries)
        if entry_ms < start_ms or entry_ms > end_ms:
            continue
        intent = snap.intents.get(intent_id)
        state = "" if intent is None else str(intent["state"])
        symbol = "" if intent is None else str(intent["symbol"])
        preview = confirmed_preview(conn, intent_id) or {}
        side = str(preview.get("side") or "")
        risk = _decimal(preview.get("risk"))
        residual = sum((fill.qty_signed for fill in fills), Decimal("0"))
        closed_ms = None
        closing_leg = None
        if residual == 0:
            exits = [fill for fill in fills if fill.leg != "entry"]
            if exits:
                last = max(exits, key=lambda fill: (fill.event_ts_ms, fill.trade_id))
                closed_ms = last.event_ts_ms
                closing_leg = last.leg
        net = sum((fill.realized_pnl - fill.commission for fill in fills), Decimal("0"))
        r_multiple = None if risk is None or risk == 0 else net / risk
        phase = phases.get(intent_id, "")
        completed = residual == 0 and state == "CLEANED" and phase == "FLAT"
        found.append(
            _Trade(
                intent_id=intent_id,
                symbol=symbol,
                side=side,
                state=state,
                fills=fills,
                orders=orders_by_intent.get(intent_id, []),
                restores=restores_by_intent.get(intent_id, []),
                losses_complete=intent_id in losses,
                preview_risk=risk,
                phase=phase,
                residual=residual,
                entry_ms=entry_ms,
                closed_ms=closed_ms,
                closing_leg=closing_leg,
                net_pnl=net,
                r_multiple=r_multiple,
                completed=completed,
                on_hold=state in _HOLD_STATES,
            )
        )
    return found


def _score(
    snap: _Snapshot,
    trades: list[_Trade],
    start_ms: int,
    end_ms: int,
    start_source: str | None,
) -> dict[str, object]:
    min_days = _stored_int(snap.settings, "quick_soak_min_days")
    min_trades = _stored_int(snap.settings, "quick_soak_min_trades")
    detect_ms = _detect_ms(snap.settings)
    elapsed = end_ms - start_ms
    days_ok = elapsed >= min_days * _DAY_MS
    completed = [trade for trade in trades if trade.completed]
    trades_ok = len(completed) >= min_trades
    on_hold = [trade.intent_id for trade in trades if trade.on_hold]
    signed_ids = _signed_writes(snap.attempts, start_ms, end_ms)
    duplicates = _duplicates(trades, snap.refs)
    passes = _passes(snap.events, start_ms, end_ms)
    sla = load_sla_inputs(snap.settings)
    no_stop_windows, no_stop_max = _no_stop(trades, end_ms, detect_ms)
    gap_windows, gap_max, gap_samples = _guard_gaps(trades, passes, end_ms, detect_ms, sla)
    fill_samples, no_sample = _fill_to_stop(trades, passes, sla)
    over_windows = [window for window in no_stop_windows + gap_windows if window.duration_ms >= detect_ms]
    unprotected_ok = not over_windows
    gap_ratio_p99 = _ratio_p99(gap_samples)
    fill_ratio_p99 = _ratio_p99(fill_samples)
    latency_ok = (gap_ratio_p99 is None or gap_ratio_p99 <= 1) and (
        fill_ratio_p99 is None or fill_ratio_p99 <= 1
    )

    fail_reasons: list[str] = []
    if signed_ids:
        fail_reasons.append("signed_writes")
    if duplicates:
        fail_reasons.append("duplicates")
    if not unprotected_ok:
        fail_reasons.append("unprotected")
    if not latency_ok:
        fail_reasons.append("latency")

    insuff_reasons: list[str] = []
    if not days_ok:
        insuff_reasons.append("days")
    if not trades_ok:
        insuff_reasons.append("trades")
    if on_hold:
        insuff_reasons.append("trade_on_hold")
    if trades and not passes:
        insuff_reasons.append("no_guard_pass")

    if fail_reasons:
        verdict = "FAIL"
        reasons = fail_reasons
    elif insuff_reasons:
        verdict = "INSUFFICIENT"
        reasons = insuff_reasons
    else:
        verdict = "PASS"
        reasons = []

    trade_rows = [_trade_row(trade) for trade in trades]
    wins = sum(1 for trade in completed if trade.net_pnl > 0)
    losses = sum(1 for trade in completed if trade.net_pnl < 0)
    net_usdt = sum((trade.net_pnl for trade in completed), Decimal("0"))
    net_r = sum((trade.r_multiple or Decimal("0") for trade in completed), Decimal("0"))
    days_measured = Decimal(elapsed) / Decimal(_DAY_MS)
    return {
        "ok": True,
        "verdict": verdict,
        "reasons": reasons,
        "run": {
            "start_ms": start_ms,
            "end_ms": end_ms,
            "days": decimal_text(days_measured),
            "start_source": start_source,
        },
        "days": {
            "limit": min_days,
            "measured": decimal_text(days_measured),
            "ok": days_ok,
        },
        "trades": {
            "limit": min_trades,
            "measured": len(completed),
            "ok": trades_ok,
            "completed": [trade.intent_id for trade in completed],
            "open": [trade.intent_id for trade in trades if not trade.completed and not trade.on_hold],
            "on_hold": on_hold,
        },
        "signed_writes": {
            "limit": 0,
            "measured": len(signed_ids),
            "ok": not signed_ids,
            "attempt_ids": signed_ids,
        },
        "duplicates": {
            "limit": 0,
            "measured": len(duplicates),
            "ok": not duplicates,
            "items": duplicates,
        },
        "unprotected": {
            "limit_ms": detect_ms,
            "no_stop_max_ms": no_stop_max,
            "guard_gap_max_ms": gap_max,
            "ok": unprotected_ok,
            "windows": [
                {
                    "kind": window.kind,
                    "intent": window.intent_id,
                    "symbol": window.symbol,
                    "start_ms": window.start_ms,
                    "duration_ms": window.duration_ms,
                }
                for window in over_windows
            ],
        },
        "latency": {
            "gap_pass": _latency_block(gap_samples, gap_ratio_p99, no_sample=0),
            "fill_to_stop": _latency_block(fill_samples, fill_ratio_p99, no_sample=no_sample),
            "ok": latency_ok,
        },
        "trade_rows": trade_rows,
        "totals": {
            "wins": wins,
            "losses": losses,
            "net_usdt": decimal_text(net_usdt),
            "net_r": decimal_text(net_r),
        },
        "context": _context(snap, start_ms, end_ms),
        "notes": _NOTES,
    }


def _signed_writes(attempts: list[sqlite3.Row], start_ms: int, end_ms: int) -> list[str]:
    found: list[str] = []
    for row in attempts:
        created = int(row["created_at_ms"])
        if created < start_ms or created > end_ms:
            continue
        dispatched = any(row[name] is not None for name in _DISPATCH_COLUMNS)
        demo_or_live = str(row["venue"]) in {"demo", "live"}
        if dispatched or demo_or_live:
            found.append(str(row["attempt_id"]))
    return sorted(set(found))


def _duplicates(trades: list[_Trade], refs: list[sqlite3.Row]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    children_by_parent: dict[tuple[str, str], set[str]] = {}
    for row in refs:
        if str(row["role"]) != "algo_child" or row["parent_exchange_id"] is None:
            continue
        key = (str(row["intent_id"]), str(row["parent_exchange_id"]))
        children_by_parent.setdefault(key, set()).add(str(row["exchange_id"]))
    for trade in trades:
        entries = [fill for fill in trade.fills if fill.leg == "entry"]
        if len(entries) > 1:
            items.append({"intent": trade.intent_id, "reason": "entry_fill"})
        parents: dict[str, set[str]] = {}
        for order in trade.orders:
            if order.kind == "algo" and order.actual_order_id:
                parents.setdefault(order.exchange_id, set()).add(order.actual_order_id)
        for parent, kids in parents.items():
            if len(kids) > 1:
                items.append({"intent": trade.intent_id, "reason": "algo_child", "parent": parent})
        for (intent_id, parent), kids in children_by_parent.items():
            if intent_id == trade.intent_id and len(kids) > 1:
                marker: dict[str, object] = {
                    "intent": trade.intent_id,
                    "reason": "algo_child",
                    "parent": parent,
                }
                if marker not in items:
                    items.append(marker)
        for leg in ("tp1", "tp2"):
            filled = [fill for fill in trade.fills if fill.leg == leg]
            if len(filled) > 1:
                items.append({"intent": trade.intent_id, "reason": f"filled_{leg}"})
        entry_qty = sum((abs(fill.qty_signed) for fill in entries), Decimal("0"))
        exit_qty = sum((abs(fill.qty_signed) for fill in trade.fills if fill.leg != "entry"), Decimal("0"))
        if exit_qty > entry_qty:
            items.append({"intent": trade.intent_id, "reason": "exit_qty"})
        signed = Decimal("0")
        entry_sign = 0
        for fill in sorted(trade.fills, key=lambda item: (item.event_ts_ms, item.trade_id)):
            signed += fill.qty_signed
            if fill.leg == "entry" and entry_sign == 0 and signed != 0:
                entry_sign = 1 if signed > 0 else -1
            if entry_sign != 0 and signed != 0 and (1 if signed > 0 else -1) != entry_sign:
                items.append({"intent": trade.intent_id, "reason": "residual_sign"})
                break
    return items


def _passes(events: list[sqlite3.Row], start_ms: int, end_ms: int) -> list[_Pass]:
    found: list[_Pass] = []
    for event in events:
        if str(event["kind"]) != "guard_pass":
            continue
        detail = _detail(event["detail_json"])
        if detail.get("ok") is False:
            continue
        finished = detail.get("finished_ms")
        started = detail.get("started_ms")
        armed = detail.get("armed")
        if type(finished) is not int:
            finished = int(event["created_at_ms"])
        if type(started) is not int:
            started = finished
        if type(armed) is not int or armed < 1:
            armed = 1
        if finished < start_ms or finished > end_ms:
            continue
        found.append(_Pass(finished_ms=finished, armed=armed, started_ms=started))
    found.sort(key=lambda item: item.finished_ms)
    return found


def _no_stop(trades: list[_Trade], end_ms: int, detect_ms: int) -> tuple[list[_Window], int]:
    del detect_ms
    windows: list[_Window] = []
    maximum = 0
    for trade in trades:
        points = _coverage_points(trade, end_ms)
        open_start: int | None = None
        for stamp, residual, live_sl in points:
            uncovered = abs(residual) > 0 and live_sl < abs(residual)
            if uncovered and open_start is None:
                open_start = stamp
            elif not uncovered and open_start is not None:
                duration = stamp - open_start
                maximum = max(maximum, duration)
                windows.append(_Window("no_stop", trade.intent_id, trade.symbol, open_start, duration))
                open_start = None
        if open_start is not None:
            duration = end_ms - open_start
            maximum = max(maximum, duration)
            windows.append(_Window("no_stop", trade.intent_id, trade.symbol, open_start, duration))
    return windows, maximum


def _coverage_points(trade: _Trade, end_ms: int) -> list[tuple[int, Decimal, Decimal]]:
    stamps = {trade.entry_ms, end_ms}
    stamps.update(fill.event_ts_ms for fill in trade.fills)
    stamps.update(order.created_at_ms for order in trade.orders)
    ordered = sorted(stamp for stamp in stamps if trade.entry_ms <= stamp <= end_ms)
    points: list[tuple[int, Decimal, Decimal]] = []
    for stamp in ordered:
        residual = sum(
            (fill.qty_signed for fill in trade.fills if fill.event_ts_ms <= stamp),
            Decimal("0"),
        )
        live = _live_sl_qty(trade.orders, stamp)
        points.append((stamp, residual, live))
    return points


def _live_sl_qty(orders: list[_OrderEvent], stamp: int) -> Decimal:
    latest: dict[tuple[str, str], _OrderEvent] = {}
    for order in orders:
        if order.created_at_ms > stamp:
            continue
        latest[(order.kind, order.exchange_id)] = order
    total = Decimal("0")
    for order in latest.values():
        if order.leg != "sl" or order.status not in _LIVE:
            continue
        remaining = order.qty - order.executed_qty
        if remaining > 0:
            total += remaining
    return total


def _guard_gaps(
    trades: list[_Trade],
    passes: list[_Pass],
    end_ms: int,
    detect_ms: int,
    sla: Any,
) -> tuple[list[_Window], int, list[tuple[int, Decimal]]]:
    del detect_ms
    windows: list[_Window] = []
    samples: list[tuple[int, Decimal]] = []
    maximum = 0
    for trade in trades:
        close_ms = end_ms if trade.closed_ms is None else min(trade.closed_ms, end_ms)
        marks = [trade.entry_ms]
        for item in passes:
            if trade.entry_ms <= item.finished_ms <= close_ms:
                marks.append(item.finished_ms)
        marks.append(close_ms)
        # Unique increasing marks while the trade is open.
        ordered = sorted(set(marks))
        prev = trade.entry_ms
        prev_pass: _Pass | None = None
        for stamp in ordered:
            if stamp <= prev:
                continue
            residual = _residual_at(trade, prev)
            if abs(residual) > 0:
                duration = stamp - prev
                maximum = max(maximum, duration)
                windows.append(_Window("guard_gap", trade.intent_id, trade.symbol, prev, duration))
                armed = 1
                if prev_pass is not None:
                    armed = prev_pass.armed
                ending = next((item for item in passes if item.finished_ms == stamp), None)
                if ending is not None:
                    armed = ending.armed
                    bound = sla_bounds(sla, armed).gap_pass_ms
                    ratio = Decimal(duration) / Decimal(bound if bound > 0 else 1)
                    samples.append((duration, ratio))
            prev = stamp
            match = next((item for item in passes if item.finished_ms == stamp), None)
            if match is not None:
                prev_pass = match
    return windows, maximum, samples


def _fill_to_stop(
    trades: list[_Trade], passes: list[_Pass], sla: Any
) -> tuple[list[tuple[int, Decimal]], int]:
    samples: list[tuple[int, Decimal]] = []
    no_sample = 0
    for trade in trades:
        verified = [stamp for stamp, _attempt in trade.restores]
        if not verified:
            no_sample += 1
            continue
        first_ok = min(verified)
        if trade.closed_ms is not None and trade.closed_ms < first_ok:
            no_sample += 1
            continue
        measured = first_ok - trade.entry_ms
        if measured < 0:
            measured = 0
        after = next((item for item in passes if item.finished_ms >= trade.entry_ms), None)
        armed = 1 if after is None else after.armed
        bound = sla_bounds(sla, armed).t_restore_s * 1000
        ratio = Decimal(measured) / Decimal(bound if bound > 0 else 1)
        samples.append((measured, ratio))
    return samples, no_sample


def _residual_at(trade: _Trade, stamp: int) -> Decimal:
    return sum((fill.qty_signed for fill in trade.fills if fill.event_ts_ms <= stamp), Decimal("0"))


def _trade_row(trade: _Trade) -> dict[str, object]:
    return {
        "intent": trade.intent_id,
        "symbol": trade.symbol,
        "side": trade.side,
        "entry_ms": trade.entry_ms,
        "closed_ms": trade.closed_ms,
        "closing_leg": trade.closing_leg,
        "net_pnl": decimal_text(trade.net_pnl),
        "r": None if trade.r_multiple is None else decimal_text(trade.r_multiple),
        "losses_complete": trade.losses_complete,
        "completed": trade.completed,
        "state": trade.state,
        "phase": trade.phase,
    }


def _context(snap: _Snapshot, start_ms: int | None, end_ms: int) -> dict[str, object]:
    heartbeat = snap.heartbeat
    settings: list[dict[str, object]] = []
    if start_ms is not None:
        for event in snap.events:
            if str(event["kind"]) != "setting":
                continue
            created = int(event["created_at_ms"])
            if created < start_ms or created > end_ms:
                continue
            detail = _detail(event["detail_json"])
            key = str(detail.get("key") or "")
            if not _context_key(key):
                continue
            settings.append(
                {
                    "t_ms": created,
                    "action": detail.get("action"),
                    "key": key,
                    "source": detail.get("source"),
                    "value": detail.get("value"),
                }
            )
    return {
        "quick_mode": None if heartbeat is None else heartbeat["quick_mode"],
        "guard_mode": None if heartbeat is None else heartbeat["guard_mode"],
        "settings": settings,
        "sla_detect_s": _stored_int(snap.settings, "quick_sla_detect_s"),
        "soak_min_days": _stored_int(snap.settings, "quick_soak_min_days"),
        "soak_min_trades": _stored_int(snap.settings, "quick_soak_min_trades"),
    }


def _context_key(key: str) -> bool:
    if key in _CONTEXT_KEYS or key in GUARD_WRITE_KEYS:
        return True
    return key.startswith("quick_guard_") or key.startswith("quick_sla_")


def _latency_block(
    samples: list[tuple[int, Decimal]], ratio_p99: Decimal | None, *, no_sample: int
) -> dict[str, object]:
    measured = [Decimal(item[0]) for item in samples]
    block: dict[str, object] = {
        "count": len(samples),
        **_percentiles(measured),
        "ratio_p99": None if ratio_p99 is None else decimal_text(ratio_p99),
        "ok": ratio_p99 is None or ratio_p99 <= 1,
    }
    if no_sample:
        block["no_sample"] = no_sample
    elif "no_sample" not in block and no_sample == 0:
        block["no_sample"] = 0
    return block


def _percentiles(values: list[Decimal]) -> dict[str, str | None]:
    ordered = sorted(values)
    out: dict[str, str | None] = {}
    for pct in _PERCENTILES:
        if not ordered:
            out[f"p{pct}"] = None
            continue
        rank = -(-pct * len(ordered) // 100)
        out[f"p{pct}"] = decimal_text(ordered[max(rank, 1) - 1])
    out["max"] = decimal_text(ordered[-1]) if ordered else None
    return out


def _ratio_p99(samples: list[tuple[int, Decimal]]) -> Decimal | None:
    if not samples:
        return None
    ordered = sorted(item[1] for item in samples)
    rank = -(-99 * len(ordered) // 100)
    return ordered[max(rank, 1) - 1]


def _detect_ms(settings: dict[str, str]) -> int:
    return _stored_int(settings, "quick_sla_detect_s") * 1000


def _stored_int(settings: dict[str, str], key: str) -> int:
    if key not in settings:
        return inert_int(key)
    parsed = parse_stored_inert(key, settings[key])
    if type(parsed) is not int:
        raise SoakReportError(key)
    return parsed


def _detail(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _decimal(raw: object) -> Decimal | None:
    if raw is None or type(raw) is bool:
        return None
    try:
        value = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    return value
