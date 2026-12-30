"""Demo market entry for one stored, confirmed Quick preview.

Listen calls this module only from the owner ``qt:`` path. Paper entry and jobs
do not. Signed writes go through the existing fence. Live venue is always
refused. No network I/O runs inside a database transaction.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.pause import main_week_loss_pause_until
from jarvise_assist.quick_config import get_quick_config
from jarvise_assist.quick_execute import build_bot_plan, symbol_in_quick_exec_universe
from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.client import DispatchContext
from jarvise_assist.quick_live.day_record import planned_day_unit, read_admission_equity
from jarvise_assist.quick_live.errors import TERMINAL_REJECT, UNKNOWN
from jarvise_assist.quick_live.guard_core import GuardCoreSettings
from jarvise_assist.quick_live.identity import ExecIdentity
from jarvise_assist.quick_live.ledger import Proposal, admit_quick_entry
from jarvise_assist.quick_live.monitor import parse_guard_mode
from jarvise_assist.quick_live.paper_sim import (
    PREVIEW_PREFIX,
    PaperBracket,
    confirmed_preview,
    guard_heartbeat_health,
    paper_all_in_risk,
    paper_margin,
    quick_bot_enabled_allows,
)
from jarvise_assist.quick_live.protect_core import ProtectCtx, load_protect_settings
from jarvise_assist.quick_live.protect_gate import route_from_env
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.quote import PAXG_SYMBOL, load_thresholds, read_inert
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    attach_ref_in_tx,
    open_demo_intent_in_tx,
    release_lease,
    stamp_intent_in_tx,
    transfer_lease_to_guard,
)
from jarvise_assist.quick_live.transport import DEMO_FAPI_BASE, QuickTransportError
from jarvise_assist.venue_window import BlockedWrite, effective_window_state
from jarvise_risk import kill_switch_state

DEMO_VENUE = "demo"
_HOLDER = "demo-entry"
_GUARD_HOLDER = "guard"
_BPS = Decimal(10000)
_PCT = Decimal(100)
_PREVIEW_KIND = "paper_preview"

ClockMs = Callable[[], int]


def store_demo_preview(
    conn: sqlite3.Connection,
    *,
    preview_id: str,
    preview: dict[str, Any],
    confirmation_id: str,
    now_ms: int,
    ttl_s: int = 600,
) -> None:
    """Persist one confirmed demo preview in the existing preview event log."""
    if not preview_id.startswith(PREVIEW_PREFIX):
        raise ValueError("preview_id")
    if type(ttl_s) is not int or ttl_s < 1:
        raise ValueError("ttl_s")
    detail = {
        "step": "created",
        "preview": dict(preview),
        "confirmation_id": confirmation_id,
        "expires_at_ms": int(now_ms) + ttl_s * 1000,
        "consumed": False,
    }
    payload = json.dumps(detail, sort_keys=True, separators=(",", ":"), default=str)
    conn.execute(
        """
        INSERT INTO assist_quick_event (
            intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
        ) VALUES (?, NULL, ?, ?, ?, NULL, ?, ?)
        """,
        (
            preview_id,
            DEMO_VENUE,
            str(preview.get("symbol") or "").upper(),
            _PREVIEW_KIND,
            payload,
            int(now_ms),
        ),
    )
    conn.commit()


def preview_demo_market_entry(
    conn: sqlite3.Connection,
    preview: dict[str, Any],
    *,
    reader: Any,
    writer: Any,
    now_ms: int,
) -> dict[str, Any]:
    """Read-only demo gates, sizing, and exclusivity. No signed write."""
    symbol = str(preview.get("symbol") or "").upper()
    account_fp = str(preview.get("account_fp") or "")
    gate = _gates(conn, reader, writer, symbol=symbol, account_fp=account_fp, now_ms=now_ms)
    if gate is not None:
        return _refuse(gate)
    priced = _price_and_size(conn, reader, preview, now_ms=now_ms)
    if isinstance(priced, str):
        return _refuse(priced)
    plan, demo_mark, demo_stop, demo_target, _filters, _equity, _available = priced
    exclusive = _exclusive(reader, symbol)
    if exclusive is not None:
        return _refuse(exclusive)
    qty = Decimal(str(plan["qty"]))
    leverage = int(plan["leverage"])
    fee = Decimal(str(plan["fee_bps"]))
    risk = paper_all_in_risk(qty=qty, entry=demo_mark, stop=demo_stop, fee_bps=fee)
    return {
        "ok": True,
        "symbol": symbol,
        "side": str(preview.get("side") or ""),
        "qty": format(qty, "f"),
        "entry": format(demo_mark, "f"),
        "stop": format(demo_stop, "f"),
        "target": format(demo_target, "f"),
        "leverage": leverage,
        "risk": format(risk, "f"),
        "fee_bps": format(fee, "f"),
    }


def run_demo_market_entry(
    conn: sqlite3.Connection,
    preview_id: str,
    *,
    confirmation_id: str,
    reader: Any,
    writer: Any,
    now_ms: int | None = None,
    clock_ms: ClockMs | None = None,
    mono_ms: ClockMs | None = None,
    alerter: Alerter | None = None,
) -> dict[str, Any]:
    """Run one demo market entry for a stored, confirmed preview."""
    wall = clock_ms if clock_ms is not None else (lambda: int(time.time() * 1000))
    mono = mono_ms if mono_ms is not None else (lambda: int(time.monotonic() * 1000))
    stamp = int(now_ms) if now_ms is not None else int(wall())
    preview = confirmed_preview(conn, preview_id)
    if not isinstance(preview, dict):
        return _refuse("preview_missing")
    stored_confirm = _stored_confirmation(conn, preview_id)
    if stored_confirm is None or stored_confirm != confirmation_id:
        return _refuse("confirmation")
    if _preview_expired(conn, preview_id, stamp):
        return _refuse("preview_expired")
    if _entry_attempt_exists(conn, preview_id):
        return _refuse("already_sent")
    venue = str(preview.get("venue") or "")
    if venue == "live":
        return _refuse("live_refused")
    if venue != DEMO_VENUE:
        return _refuse("venue")
    symbol = str(preview.get("symbol") or "").upper()
    side = str(preview.get("side") or "")
    account_fp = str(preview.get("account_fp") or "")
    gate = _gates(conn, reader, writer, symbol=symbol, account_fp=account_fp, now_ms=stamp)
    if gate is not None:
        return _refuse(gate)
    priced = _price_and_size(conn, reader, preview, now_ms=stamp)
    if isinstance(priced, str):
        return _refuse(priced)
    plan, demo_mark, demo_stop, demo_target, filters, equity, available = priced
    exclusive = _exclusive(reader, symbol)
    if exclusive is not None:
        return _refuse(exclusive)
    unit_pair = planned_day_unit(conn, venue=DEMO_VENUE, account_fp=account_fp, now_ms=stamp, equity=equity)
    if unit_pair is None:
        return _refuse("policy_invalid")
    unit, _day = unit_pair
    qty = Decimal(str(plan["qty"]))
    leverage = int(plan["leverage"])
    risk = paper_all_in_risk(
        qty=qty,
        entry=demo_mark,
        stop=demo_stop,
        fee_bps=Decimal(str(plan["fee_bps"])),
    )
    margin = paper_margin(qty=qty, entry=demo_mark, leverage=leverage)
    admitted = admit_quick_entry(
        conn,
        venue=DEMO_VENUE,
        account_fp=account_fp,
        symbol=symbol,
        holder=_HOLDER,
        now_wall_ms=stamp,
        now_mono_ms=int(mono()),
        proposal=Proposal(
            preview_id,
            format(unit, "f"),
            "10",
            format(risk / unit, "f") if unit > 0 else "0",
            format(margin, "f"),
            "1",
            "3",
            format(qty, "f"),
            side,
        ),
        reader=reader,
    )
    if not admitted.ok or admitted.epoch is None:
        return _refuse(admitted.reason or "admit")
    epoch = int(admitted.epoch)
    stamped = _stamp(conn, preview, preview_id=preview_id, symbol=symbol, now_ms=stamp)
    if stamped is not None:
        _release_before_entry(conn, account_fp, symbol, epoch, wall, mono, preview_id)
        return _refuse(stamped)
    allow = _allow(conn, account_fp)
    margin_fail = _setup_write(
        conn,
        writer,
        preview_id=preview_id,
        account_fp=account_fp,
        symbol=symbol,
        epoch=epoch,
        leg="margin",
        allow=allow,
        call=lambda dispatch: writer.set_isolated(symbol, dispatch=dispatch),
    )
    if margin_fail is not None:
        _release_before_entry(conn, account_fp, symbol, epoch, wall, mono, preview_id)
        return _refuse(margin_fail)
    lev_fail = _setup_write(
        conn,
        writer,
        preview_id=preview_id,
        account_fp=account_fp,
        symbol=symbol,
        epoch=epoch,
        leg="leverage",
        allow=allow,
        call=lambda dispatch: writer.set_leverage(symbol, leverage, dispatch=dispatch),
    )
    if lev_fail is not None:
        _release_before_entry(conn, account_fp, symbol, epoch, wall, mono, preview_id)
        return _refuse(lev_fail)
    gate = _gates(conn, reader, writer, symbol=symbol, account_fp=account_fp, now_ms=int(wall()))
    if gate is not None:
        _release_before_entry(conn, account_fp, symbol, epoch, wall, mono, preview_id)
        return _refuse(gate)
    exclusive = _exclusive(reader, symbol)
    if exclusive is not None:
        _release_before_entry(conn, account_fp, symbol, epoch, wall, mono, preview_id)
        return _refuse(exclusive)
    _store_demo_levels(
        conn,
        preview_id=preview_id,
        symbol=symbol,
        entry=demo_mark,
        stop=demo_stop,
        target=demo_target,
        now_ms=int(wall()),
    )
    client_id = _entry_client_id(preview_id)
    spec = AttemptSpec(
        attempt_id=f"{preview_id}:entry",
        intent_id=preview_id,
        venue=DEMO_VENUE,
        account_fp=account_fp,
        symbol=symbol,
        leg="entry",
        leg_gen=0,
        position_gen=0,
        client_order_id=client_id,
        holder=_HOLDER,
        epoch=epoch,
    )
    open_side = "BUY" if side == "long" else "SELL"
    try:
        body = writer.market_order(
            symbol=symbol,
            side=open_side,
            qty=qty,
            reduce_only=False,
            client_id=client_id,
            dispatch=DispatchContext(spec=spec, allow=allow, with_planned=True),
        )
    except QuickTransportError as exc:
        if exc.category == UNKNOWN or not exc.sent:
            if exc.category == UNKNOWN:
                return {"ok": False, "reason": "unknown", "preview_id": preview_id}
            _release_before_entry(conn, account_fp, symbol, epoch, wall, mono, preview_id)
            return _refuse(exc.category or "entry")
        if exc.category == TERMINAL_REJECT:
            _release_before_entry(conn, account_fp, symbol, epoch, wall, mono, preview_id)
            return _refuse("entry_rejected")
        return {"ok": False, "reason": "unknown", "preview_id": preview_id}
    filled, order_id = _confirm_fill(reader, symbol=symbol, client_id=client_id, body=body)
    if filled is None:
        return {"ok": False, "reason": "unknown", "preview_id": preview_id}
    if filled <= 0:
        _release_before_entry(conn, account_fp, symbol, epoch, wall, mono, preview_id)
        return _refuse("entry_rejected")
    if not _position_visible(reader, symbol, side):
        # The fill quantity is known, but the position read still lags. Leave
        # the intent CLAIMED so the guard can protect it. Do not clean.
        return {"ok": False, "reason": "unknown", "preview_id": preview_id}
    if order_id:
        _attach_entry_ref(
            conn,
            preview_id=preview_id,
            account_fp=account_fp,
            symbol=symbol,
            order_id=order_id,
            now_ms=int(wall()),
        )
    _mark_open(conn, preview_id, account_fp, symbol, int(wall()))
    restored = _restore(
        conn,
        reader,
        writer,
        preview_id=preview_id,
        account_fp=account_fp,
        symbol=symbol,
        wall=wall,
        mono=mono,
        alerter=alerter,
    )
    if restored not in {"placed", "covered", "placed_over_budget"}:
        return {
            "ok": False,
            "reason": "stop_failed",
            "preview_id": preview_id,
            "restore": restored,
            "stop": format(demo_stop, "f"),
            "target": format(demo_target, "f"),
        }
    handed = _handoff(conn, account_fp, symbol, wall, mono)
    if not handed:
        return {"ok": False, "reason": "handoff", "preview_id": preview_id}
    del filters, available
    return {
        "ok": True,
        "preview_id": preview_id,
        "symbol": symbol,
        "side": side,
        "qty": format(qty, "f"),
        "stop": format(demo_stop, "f"),
        "target": format(demo_target, "f"),
        "mark": format(demo_mark, "f"),
    }


def _refuse(reason: str) -> dict[str, Any]:
    return {"ok": False, "reason": reason}


def _preview_expired(conn: sqlite3.Connection, preview_id: str, now_ms: int) -> bool:
    row = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind=? ORDER BY id LIMIT 1
        """,
        (preview_id, _PREVIEW_KIND),
    ).fetchone()
    if row is None:
        return True
    try:
        detail = json.loads(str(row["detail_json"]))
    except json.JSONDecodeError:
        return True
    expires = detail.get("expires_at_ms")
    return type(expires) is not int or now_ms > expires


def _store_demo_levels(
    conn: sqlite3.Connection,
    *,
    preview_id: str,
    symbol: str,
    entry: Decimal,
    stop: Decimal,
    target: Decimal,
    now_ms: int,
) -> None:
    payload = json.dumps(
        {
            "entry": format(entry, "f"),
            "stop": format(stop, "f"),
            "target": format(target, "f"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_event (
            intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
        ) VALUES (?, NULL, ?, ?, 'demo_levels', NULL, ?, ?)
        """,
        (preview_id, DEMO_VENUE, symbol, payload, now_ms),
    )
    conn.commit()


def _stored_confirmation(conn: sqlite3.Connection, preview_id: str) -> str | None:
    row = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind=? ORDER BY id LIMIT 1
        """,
        (preview_id, _PREVIEW_KIND),
    ).fetchone()
    if row is None:
        return None
    try:
        detail = json.loads(str(row["detail_json"]))
    except json.JSONDecodeError:
        return None
    value = detail.get("confirmation_id")
    return str(value) if value else None


def _entry_attempt_exists(conn: sqlite3.Connection, preview_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM assist_quick_attempt WHERE intent_id=? AND leg='entry' LIMIT 1",
        (preview_id,),
    ).fetchone()
    return row is not None


def _gates(
    conn: sqlite3.Connection,
    reader: Any,
    writer: Any,
    *,
    symbol: str,
    account_fp: str,
    now_ms: int,
) -> str | None:
    if (os.environ.get("JARVISE_ASSIST_EXECUTE") or "").strip().lower() != "testnet":
        return "assist_mode"
    if (os.environ.get("JARVISE_QUICK_EXECUTE") or "").strip().lower() != "testnet":
        return "quick_mode"
    if parse_guard_mode(os.environ.get("JARVISE_QUICK_GUARD")) != "on":
        return "guard"
    _mode, healthy = guard_heartbeat_health(conn, now_ms=now_ms)
    if not healthy:
        return "guard"
    try:
        window = effective_window_state()
    except Exception:
        return "venue_window"
    if window != "blocked":
        return "venue_window"
    base = str(
        getattr(getattr(writer, "_transport", None), "base_url", "") or getattr(reader, "base_url", "")
    )
    if base and base != DEMO_FAPI_BASE:
        return "demo_host"
    if getattr(reader, "venue", DEMO_VENUE) not in {DEMO_VENUE, ""}:
        return "demo_host"
    row = conn.execute(
        """
        SELECT account_fp, trade_key_fp, read_key_fp, confirmed_by_owner
        FROM assist_quick_account WHERE venue=?
        """,
        (DEMO_VENUE,),
    ).fetchone()
    if row is None or int(row["confirmed_by_owner"]) != 1:
        return "not_armed"
    if str(row["account_fp"]) != account_fp:
        return "fingerprint"
    trade_fp = str(getattr(writer, "trade_key_fp", "") or row["trade_key_fp"])
    read_fp = str(getattr(reader, "read_key_fp", "") or row["read_key_fp"])
    if trade_fp != str(row["trade_key_fp"]) or read_fp != str(row["read_key_fp"]):
        return "fingerprint"
    if not quick_bot_enabled_allows(conn):
        return "quick_bot_disabled"
    ks = kill_switch_state(strict=True)
    if not bool(ks.get("known")) or bool(ks.get("engaged")):
        return "kill_switch"
    pause_until = main_week_loss_pause_until(conn, now_ms=now_ms)
    if pause_until is not None and pause_until > now_ms:
        return "week_loss_pause"
    if not symbol_in_quick_exec_universe(conn, symbol):
        return "universe"
    return None


def _price_and_size(
    conn: sqlite3.Connection,
    reader: Any,
    preview: dict[str, Any],
    *,
    now_ms: int,
) -> tuple[dict[str, Any], Decimal, Decimal, Decimal, Any, Decimal, Decimal] | str:
    symbol = str(preview.get("symbol") or "").upper()
    side = str(preview.get("side") or "")
    main_mark = _dec(preview.get("mainnet_mark") or preview.get("entry"))
    card_stop = _dec(preview.get("stop"))
    card_target = _dec(preview.get("target") or preview.get("tp"))
    if main_mark is None or card_stop is None or main_mark <= 0:
        return "preview_levels"
    try:
        demo_mark = Decimal(str(reader.mark_price(symbol)))
        last = Decimal(str(reader.last_price(symbol)))
        bid, ask = reader.book(symbol)
        bid = Decimal(str(bid))
        ask = Decimal(str(ask))
        wallet, available = reader.usdt_wallet_and_available()
        wallet = Decimal(str(wallet))
        available = Decimal(str(available))
        filters = reader.symbol_filters(symbol)
        mmr = Decimal(str(reader.maint_margin_ratio(symbol)))
    except Exception:
        return "read_failed"
    if demo_mark <= 0 or last <= 0:
        return "read_failed"
    demo_stop = _remap(card_stop, main_mark, demo_mark)
    demo_target = _remap(card_target, main_mark, demo_mark) if card_target is not None else demo_mark
    equity = read_admission_equity(_Equity(wallet, available, reader))
    if equity is None:
        return "equity"
    plan = build_bot_plan(
        conn,
        symbol=symbol,
        side=side,
        entry=demo_mark,
        stop=demo_stop,
        balance=equity,
        available=available,
        step=Decimal(str(filters.step_size)),
        tick=Decimal(str(filters.tick_size)),
        min_qty=Decimal(str(filters.min_qty)),
        min_notional=Decimal(str(filters.min_notional)),
        now_ms=now_ms,
    )
    if plan is None:
        return "size"
    guard = _price_guards(
        conn,
        symbol=symbol,
        side=side,
        mark=demo_mark,
        last=last,
        bid=bid,
        ask=ask,
        entry=demo_mark,
        stop=demo_stop,
        leverage=int(plan["leverage"]),
        mmr=mmr,
    )
    if guard is not None:
        return guard
    return plan, demo_mark, demo_stop, demo_target, filters, equity, available


def _price_guards(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    side: str,
    mark: Decimal,
    last: Decimal,
    bid: Decimal,
    ask: Decimal,
    entry: Decimal,
    stop: Decimal,
    leverage: int,
    mmr: Decimal,
) -> str | None:
    if bid <= 0 or ask <= 0 or last <= 0 or ask < bid:
        return "quote"
    thresholds = load_thresholds(conn)
    mid = (bid + ask) / Decimal(2)
    spread_bps = ((ask - bid) / mid) * _BPS
    if spread_bps > thresholds.spread_limit(symbol) or spread_bps > thresholds.spread_hard_bps:
        return "spread"
    stop_distance = abs(entry - stop)
    if stop_distance <= 0:
        return "stop_distance"
    if side == "long" and stop >= entry:
        return "stop_distance"
    if side == "short" and stop <= entry:
        return "stop_distance"
    if ((ask - bid) / stop_distance) * _PCT > thresholds.spread_pct_of_stop:
        return "spread_stop"
    if (abs(mark - last) / last) * _PCT > thresholds.mark_last_limit(symbol):
        return "mark_last"
    slip_key = "quick_entry_slip_pct_paxg" if symbol == PAXG_SYMBOL else "quick_entry_slip_pct"
    if (abs(mark - entry) / entry) * _PCT > Decimal(str(read_inert(conn, slip_key))):
        return "entry_slip"
    from jarvise_assist.quick_execute import quick_chase_exceeded
    from jarvise_assist.quick_live.paper_sim import _liquidation_reason

    chase_r = Decimal(str(get_quick_config(conn).values["quick_chase_r"]))
    if quick_chase_exceeded(side=side, entry=entry, stop=stop, mark=mark, chase_r=chase_r):
        return "chase"
    return _liquidation_reason(
        conn,
        PaperBracket(leverage=leverage, maint_margin_ratio=mmr),
        {"side": side},
        mark=mark,
        stop=stop,
    )


def _exclusive(reader: Any, symbol: str) -> str | None:
    try:
        positions = list(reader.position_risk(symbol=symbol))
        orders = list(reader.open_orders(symbol=symbol))
        algos = list(reader.open_algo_orders(symbol=symbol))
    except Exception:
        return "read_failed"
    for pos in positions:
        amt = Decimal(str(getattr(pos, "position_amt", 0)))
        if amt != 0:
            return "symbol_not_exclusive"
    if orders or algos:
        return "symbol_not_exclusive"
    return None


def _stamp(
    conn: sqlite3.Connection,
    preview: dict[str, Any],
    *,
    preview_id: str,
    symbol: str,
    now_ms: int,
) -> str | None:
    row = conn.execute(
        """
        SELECT trade_key_fp, read_key_fp, credential_era FROM assist_quick_account WHERE venue=?
        """,
        (DEMO_VENUE,),
    ).fetchone()
    if row is None:
        return "not_armed"
    identity = ExecIdentity(
        venue=DEMO_VENUE,
        account_fp=str(preview["account_fp"]),
        trade_key_fp=str(row["trade_key_fp"]),
        read_key_fp=str(row["read_key_fp"]),
        trade_key_id="demo-trade",
        read_key_id="demo-read",
        credential_era=int(row["credential_era"]),
        origin="quick",
        cfg_version=int(preview.get("cfg_version") or 1),
        position_gen=0,
        audit_degraded=0,
        symbol=symbol,
        intent_id=preview_id,
    )
    try:
        conn.execute("BEGIN IMMEDIATE")
        stamped = stamp_intent_in_tx(conn, identity, now_ms)
        if not stamped.ok:
            conn.rollback()
            return stamped.reason
        open_demo_intent_in_tx(
            conn,
            intent_id=preview_id,
            account_fp=str(preview["account_fp"]),
            symbol=symbol,
            state="CLAIMED",
            position_flat=False,
            now_ms=now_ms,
        )
        conn.commit()
    except sqlite3.Error:
        if conn.in_transaction:
            conn.rollback()
        return "db_failed"
    return None


def _setup_write(
    conn: sqlite3.Connection,
    writer: Any,
    *,
    preview_id: str,
    account_fp: str,
    symbol: str,
    epoch: int,
    leg: str,
    allow: BlockedWrite,
    call: Callable[[DispatchContext], Any],
) -> str | None:
    spec = AttemptSpec(
        attempt_id=f"{preview_id}:{leg}",
        intent_id=preview_id,
        venue=DEMO_VENUE,
        account_fp=account_fp,
        symbol=symbol,
        leg=leg,
        leg_gen=0,
        position_gen=0,
        client_order_id=_setup_client_id(preview_id, leg),
        holder=_HOLDER,
        epoch=epoch,
    )
    try:
        call(DispatchContext(spec=spec, allow=allow))
    except QuickTransportError as exc:
        if exc.category == UNKNOWN:
            return "unknown"
        return leg
    except Exception:
        return leg
    row = conn.execute(
        "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE attempt_id=?",
        (spec.attempt_id,),
    ).fetchone()
    if row is None:
        return leg
    if str(row["state"]) == "UNKNOWN_HELD":
        return "unknown"
    if str(row["state"]) != "TERMINAL" or str(row["terminal_outcome"]) != "FILLED":
        return leg
    return None


def _confirm_fill(
    reader: Any,
    *,
    symbol: str,
    client_id: str,
    body: Any,
) -> tuple[Decimal | None, str]:
    """Classify the entry. ``None`` means a fill is still possible.

    A definite reject, or a terminal status whose ``executedQty`` is explicitly
    zero, is no position. Any positive executed quantity is a fill even when
    the position read still lags. A missing quantity stays unclear.
    """
    status = ""
    order_id = ""
    executed: Decimal | None = None
    if isinstance(body, dict):
        status = str(body.get("status") or "").upper()
        order_id = str(body.get("orderId") or "")
        executed = _dec(body.get("executedQty"))
    try:
        queried = reader.query_order(symbol=symbol, orig_client_order_id=client_id)
    except Exception:
        queried = None
    if isinstance(queried, dict):
        status = str(queried.get("status") or status).upper()
        order_id = str(queried.get("orderId") or order_id)
        queried_qty = _dec(queried.get("executedQty"))
        if queried_qty is not None:
            executed = queried_qty
    if status == "REJECTED":
        return Decimal("0"), order_id
    if status in {"FILLED", "CANCELED", "EXPIRED"}:
        if executed is None:
            return None, order_id
        if executed > 0:
            return executed, order_id
        if executed == 0:
            return Decimal("0"), order_id
        return None, order_id
    return None, order_id


def _position_visible(reader: Any, symbol: str, side: str) -> bool:
    try:
        positions = list(reader.position_risk(symbol=symbol))
    except Exception:
        return False
    signed = Decimal("0")
    for pos in positions:
        signed += Decimal(str(getattr(pos, "position_amt", 0)))
    if side == "long":
        return signed > 0
    if side == "short":
        return signed < 0
    return False


def _attach_entry_ref(
    conn: sqlite3.Connection,
    *,
    preview_id: str,
    account_fp: str,
    symbol: str,
    order_id: str,
    now_ms: int,
) -> None:
    conn.execute("BEGIN IMMEDIATE")
    attach_ref_in_tx(
        conn,
        venue=DEMO_VENUE,
        account_fp=account_fp,
        symbol=symbol,
        kind="regular",
        exchange_id=order_id,
        attempt_id=f"{preview_id}:entry",
        intent_id=preview_id,
        role="created",
        now_ms=now_ms,
    )
    conn.commit()


def _restore(
    conn: sqlite3.Connection,
    reader: Any,
    writer: Any,
    *,
    preview_id: str,
    account_fp: str,
    symbol: str,
    wall: ClockMs,
    mono: ClockMs,
    alerter: Alerter | None,
) -> str:
    route = route_from_env("on", DEMO_VENUE)
    ctx = ProtectCtx(
        conn=conn,
        reader=reader,
        writer=writer,
        route=route,
        venue=DEMO_VENUE,
        account_fp=account_fp,
        symbol=symbol,
        intent_id=preview_id,
        settings=load_protect_settings(conn),
        core=_core(conn),
        alerts=alerter if alerter is not None else Alerter(),
        wall_ms=wall,
        mono_ms=mono,
        sleep=lambda _s: None,
        holder=_HOLDER,
        immediate=True,
    )
    result = restore_stop(ctx)
    return str(result.status)


def _handoff(
    conn: sqlite3.Connection,
    account_fp: str,
    symbol: str,
    wall: ClockMs,
    mono: ClockMs,
) -> bool:
    row = conn.execute(
        """
        SELECT holder_id, epoch FROM assist_quick_lease
        WHERE venue=? AND account_fp=? AND symbol=?
        """,
        (DEMO_VENUE, account_fp, symbol),
    ).fetchone()
    if row is None or row["holder_id"] is None:
        return False
    handed = transfer_lease_to_guard(
        conn,
        DEMO_VENUE,
        account_fp,
        symbol,
        str(row["holder_id"]),
        int(row["epoch"]),
        f"{_GUARD_HOLDER}:{symbol}",
        int(wall()),
        int(mono()),
    )
    return bool(handed.ok)


def _release_before_entry(
    conn: sqlite3.Connection,
    account_fp: str,
    symbol: str,
    epoch: int,
    wall: ClockMs,
    mono: ClockMs,
    preview_id: str | None = None,
) -> None:
    del mono
    now = int(wall())
    if preview_id is not None:
        conn.execute("BEGIN IMMEDIATE")
        open_demo_intent_in_tx(
            conn,
            intent_id=preview_id,
            account_fp=account_fp,
            symbol=symbol,
            state="CLEANED",
            position_flat=True,
            now_ms=now,
        )
        conn.commit()
    release_lease(conn, DEMO_VENUE, account_fp, symbol, _HOLDER, epoch, now)


def _mark_open(conn: sqlite3.Connection, preview_id: str, account_fp: str, symbol: str, now_ms: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    open_demo_intent_in_tx(
        conn,
        intent_id=preview_id,
        account_fp=account_fp,
        symbol=symbol,
        state="OPEN",
        position_flat=False,
        now_ms=now_ms,
    )
    conn.commit()


def _allow(conn: sqlite3.Connection, account_fp: str) -> BlockedWrite:
    row = conn.execute(
        "SELECT trade_key_fp, read_key_fp FROM assist_quick_account WHERE venue=? AND account_fp=?",
        (DEMO_VENUE, account_fp),
    ).fetchone()
    trade = "" if row is None else str(row["trade_key_fp"])
    read = "" if row is None else str(row["read_key_fp"])
    return BlockedWrite(
        origin="quick",
        venue=DEMO_VENUE,
        trade_key_fp=trade,
        read_key_fp=read,
        expected_trade_fp=trade,
        expected_read_fp=read,
    )


def _core(conn: sqlite3.Connection) -> GuardCoreSettings:
    trigger = str(read_inert(conn, "quick_guard_accept_owner_trigger"))
    if trigger == "mark,last":
        sources = frozenset({"mark", "last"})
    elif trigger in {"mark", "last"}:
        sources = frozenset({trigger})
    else:
        sources = frozenset({"mark"})
    return GuardCoreSettings(
        accept_owner_stop=str(read_inert(conn, "quick_guard_accept_owner_stop")) == "on",
        accept_owner_trigger=sources,
        accept_price_protect=str(read_inert(conn, "quick_guard_accept_price_protect")) == "on",
        last_price_max_age_ms=int(read_inert(conn, "quick_last_price_max_age_ms")),
        grace_s=int(read_inert(conn, "quick_guard_grace_s")),
    )


def _remap(level: Decimal, main_mark: Decimal, demo_mark: Decimal) -> Decimal:
    return demo_mark * (level / main_mark)


def _entry_client_id(preview_id: str) -> str:
    short = preview_id.replace(PREVIEW_PREFIX, "")[:12]
    return f"jv-{short}-e0"


def _setup_client_id(preview_id: str, leg: str) -> str:
    short = preview_id.replace(PREVIEW_PREFIX, "")[:12]
    tag = "m0" if leg == "margin" else "g0"
    return f"jv-{short}-{tag}"


def _dec(raw: object) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    return value


class _Equity:
    def __init__(self, wallet: Decimal, available: Decimal, reader: Any) -> None:
        self._wallet = wallet
        self._available = available
        self._reader = reader

    def usdt_wallet(self) -> tuple[Decimal, Decimal]:
        return self._wallet, self._available

    def cached_unrealized_usdt(self) -> str:
        fn = getattr(self._reader, "cached_unrealized_usdt", None)
        if callable(fn):
            raw = fn()
            if type(raw) is str:
                return raw
        return "0"
