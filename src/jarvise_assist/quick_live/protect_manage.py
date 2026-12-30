"""PR-5b management of an open bot trade: post-fill risk check, time stop, break-even (spec §3.5.11, §3.6, §4.4).

One task per symbol (``protect_pool.TASK_MANAGE``), chosen by ``manage_due`` (a database check
only) after the PR-5a ladder. It never replaces a stop restore, a close or a settle, and it
sends nothing the PR-4b gates would refuse: every write goes through ``protect_core.send_write``
(route, lease at an epoch, attempt row before the signed bytes) from a fresh complete
checkpoint, reduce-only with an explicit quantity, never ``closePosition``. Owner orders and
owner quantity are never touched.

Order inside one task, strongest first:

1. **Post-fill risk check** (§4.4), once per intent. Close conditions come first (actual risk
   above ``quick_postfill_close_pct`` of the planned all-in risk, a stop on the wrong side of
   the mark, a stop within ``quick_postfill_atr_mult`` ATR of the mark). A missing ATR skips only
   that condition and alerts once. Otherwise a trim to the planned risk when above
   ``quick_postfill_trim_pct``. An UNKNOWN trim is queried, never re-sent, and never becomes a
   close unless a fresh close condition holds. The decision is persisted, so a later ordinary
   trade or a late fill is never judged as a new post-fill trim.
2. **Time stop** (§3.5.11) at ``first fill + quick_time_stop_minutes`` when the best favourable
   excursion (frozen R from the actual bot entry) is still below ``quick_time_stop_min_r`` and the
   evidence is complete. Incomplete evidence (a gap in the fill-bar samples, a stale or gapped
   candle series, a missing sample window) never closes: it alerts once and waits.
3. **Break-even** after an attributed TP1 fill (``quick_be_after_tp1``): the stop moves to
   break-even plus the offset through the PR-5a stop swap (new stop verified first, fresh
   re-read, then the old stop cancelled). Tighten only, behind the mark buffer.

State lives in append-only ``assist_quick_event`` rows (no schema change): ``protect_manage``
(plan, post-fill, break-even and time-stop outcomes, waits), ``protect_mfe`` (mark samples) and
``protect_reached`` (the sticky "threshold reached" fact, which never un-happens).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from jarvise_assist.quick_live.candles import (
    INTERVAL_MS,
    CandleSettings,
    load_candle_settings,
    read_closed_candles,
)
from jarvise_assist.quick_live.guard_core import RESUME, decide
from jarvise_assist.quick_live.manage_rules import (
    TF_MINUTES,
    be_level,
    be_offset,
    behind_mark,
    favourable_r,
    plan_qty,
    risk_at_stop,
    stop_buffer,
    tighter,
    wilder_atr,
    wrong_side,
)
from jarvise_assist.quick_live.paper_sim import confirmed_preview
from jarvise_assist.quick_live.protect_core import (
    Checkpoint,
    ProtectCtx,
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
from jarvise_assist.quick_live.protect_gate import ROUTE_PAPER
from jarvise_assist.quick_live.protect_ladder import LadderResult
from jarvise_assist.quick_live.repo import append_event_in_tx, inert_overrides
from jarvise_assist.quick_live.settings_inert import default_inert_text, parse_stored_inert
from jarvise_ingest.db import transaction

logger = logging.getLogger(__name__)

EVENT = "protect_manage"
MFE_EVENT = "protect_mfe"
REACHED_EVENT = "protect_reached"
PREMIUM_PATH = "/fapi/v1/premiumIndex"
OPEN_STATES = frozenset({"OPEN", "PROTECTED"})
_ENTRY_LEGS = ("entry", "limit")
_IN_DOUBT = ("RECORDED", "SENT", "UNKNOWN_HELD", "ACCEPTED_NOT_TERMINAL")
_TRIM_TAG = "tr"
_TRIM_FLOOR = 1
_MS = 1000
_MS_PER_MIN = 60_000
_PCT = Decimal("100")


# --- settings (cached per task, consistent by construction) -------------------------


@dataclass(frozen=True)
class ManageSettings:
    be_after_tp1: bool
    be_mode: str
    be_offset_pct: Decimal
    be_max_r: Decimal
    fee_bps: Decimal
    buffer_pct: Decimal
    buffer_ticks: int
    ts_on: bool
    ts_minutes: int
    ts_tf: str
    ts_candles: int
    ts_min_r: Decimal
    sample_s: int
    trim_pct: int
    close_pct: int
    atr_mult: Decimal
    atr_tf: str
    atr_period: int
    last_age_ms: int
    skew_ms: int
    gap_ms: int
    retry_ms: int
    candle: CandleSettings

    @property
    def grid_consistent(self) -> bool:
        """The §5 rule candles x tf minutes = minutes. A broken rule means no time stop."""
        return self.ts_candles * TF_MINUTES.get(self.ts_tf, 0) == self.ts_minutes


def load_manage_settings(conn: sqlite3.Connection) -> ManageSettings:
    """Registry defaults merged with stored overrides. A bad stored value raises ``ValueError``."""
    from jarvise_assist.quick_config import get_quick_config

    stored = inert_overrides(conn)

    def raw(key: str) -> Any:
        text = stored[key] if key in stored else default_inert_text(key)
        return parse_stored_inert(key, text)

    def integer(key: str) -> int:
        found = raw(key)
        if type(found) is not int:
            raise ValueError(key)
        return found

    def decimal(key: str) -> Decimal:
        found = raw(key)
        if not isinstance(found, Decimal):
            raise ValueError(key)
        return found

    def text(key: str) -> str:
        found = raw(key)
        if type(found) is not str:
            raise ValueError(key)
        return found

    values = get_quick_config(conn).values
    interval_s = integer("quick_guard_interval_s")
    return ManageSettings(
        be_after_tp1=text("quick_be_after_tp1") == "on",
        be_mode=text("quick_be_offset_mode"),
        be_offset_pct=Decimal(str(values["quick_be_offset_pct"])),
        be_max_r=decimal("quick_be_offset_max_r"),
        fee_bps=Decimal(str(values["quick_fee_bps_per_side"])),
        buffer_pct=decimal("quick_stop_mark_buffer_pct"),
        buffer_ticks=integer("quick_stop_mark_buffer_ticks"),
        ts_on=text("quick_time_stop_on") == "on",
        ts_minutes=integer("quick_time_stop_minutes"),
        ts_tf=text("quick_time_stop_tf"),
        ts_candles=int(values["quick_time_stop_candles"]),
        ts_min_r=Decimal(str(values["quick_time_stop_min_r"])),
        sample_s=integer("quick_mark_sample_s"),
        trim_pct=integer("quick_postfill_trim_pct"),
        close_pct=integer("quick_postfill_close_pct"),
        atr_mult=decimal("quick_postfill_atr_mult"),
        atr_tf=text("quick_postfill_atr_tf"),
        atr_period=integer("quick_postfill_atr_period"),
        last_age_ms=integer("quick_last_price_max_age_ms"),
        skew_ms=integer("quick_max_clock_skew_ms"),
        gap_ms=integer("quick_guard_interval_max_s") * _MS,
        # Non-protective work stretches (§3.5.9): a retry waits stretch x interval seconds.
        retry_ms=integer("quick_guard_stretch_mult") * interval_s * _MS,
        candle=load_candle_settings(conn),
    )


# --- the frozen plan and the journal ---------------------------------------------------


@dataclass(frozen=True)
class PlanData:
    side: str
    base: Decimal
    stop: Decimal
    first_fill_ms: int
    planned_qty: Decimal
    planned_risk_usdt: Decimal
    fee_bps: Decimal
    ts_on: bool
    ts_minutes: int
    ts_tf: str
    ts_min_r: Decimal
    ts_problem: str | None

    @property
    def r_dist(self) -> Decimal:
        return abs(self.base - self.stop)

    @property
    def deadline_ms(self) -> int:
        return self.first_fill_ms + self.ts_minutes * _MS_PER_MIN

    def as_detail(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "base": str(self.base),
            "stop": str(self.stop),
            "first_fill_ms": self.first_fill_ms,
            "planned_qty": str(self.planned_qty),
            "planned_risk_usdt": str(self.planned_risk_usdt),
            "fee_bps": str(self.fee_bps),
            "ts_on": self.ts_on,
            "ts_minutes": self.ts_minutes,
            "ts_tf": self.ts_tf,
            "ts_min_r": str(self.ts_min_r),
            "ts_problem": self.ts_problem,
        }


@dataclass
class Journal:
    plan: PlanData | None = None
    postfill_done: bool = False
    be_done: bool = False
    ts_done: bool = False
    reached: bool = False
    postfill_close_tries: int = 0
    waits: dict[str, int] = field(default_factory=dict)


def _json(text: object) -> dict[str, Any]:
    try:
        found = json.loads(str(text or "{}"))
    except json.JSONDecodeError:
        return {}
    return found if isinstance(found, dict) else {}


def _plan_from(detail: dict[str, Any]) -> PlanData | None:
    base = decimal_or_none(detail.get("base"), positive=True)
    stop = decimal_or_none(detail.get("stop"), positive=True)
    planned_qty = decimal_or_none(detail.get("planned_qty"), positive=True)
    risk = decimal_or_none(detail.get("planned_risk_usdt"), positive=True)
    fee = decimal_or_none(detail.get("fee_bps"))
    min_r = decimal_or_none(detail.get("ts_min_r"), positive=True)
    first = detail.get("first_fill_ms")
    minutes = detail.get("ts_minutes")
    side = detail.get("side")
    tf = detail.get("ts_tf")
    if (
        base is None
        or stop is None
        or planned_qty is None
        or risk is None
        or fee is None
        or min_r is None
        or type(first) is not int
        or type(minutes) is not int
        or side not in {"long", "short"}
        or type(tf) is not str
        or base == stop
    ):
        return None
    problem = detail.get("ts_problem")
    return PlanData(
        side=str(side),
        base=base,
        stop=stop,
        first_fill_ms=first,
        planned_qty=planned_qty,
        planned_risk_usdt=risk,
        fee_bps=fee,
        ts_on=bool(detail.get("ts_on")),
        ts_minutes=minutes,
        ts_tf=tf,
        ts_min_r=min_r,
        ts_problem=problem if isinstance(problem, str) else None,
    )


def load_journal(conn: sqlite3.Connection, intent_id: str) -> Journal:
    """What this intent's management already decided. Small: samples are read on their own."""
    journal = Journal()
    rows = conn.execute(
        """
        SELECT detail_json, created_at_ms FROM assist_quick_event
        WHERE intent_id=? AND kind=? ORDER BY id
        """,
        (intent_id, EVENT),
    ).fetchall()
    for row in rows:
        detail = _json(row["detail_json"])
        step = detail.get("step")
        if step == "plan" and journal.plan is None:
            journal.plan = _plan_from(detail)
        elif step == "postfill" and detail.get("done") is True:
            journal.postfill_done = True
        elif step == "postfill_close_try":
            journal.postfill_close_tries += 1
        elif step == "be" and detail.get("done") is True:
            journal.be_done = True
        elif step == "timestop" and detail.get("done") is True:
            journal.ts_done = True
        elif step == "wait":
            what = str(detail.get("what") or "")
            journal.waits[what] = int(row["created_at_ms"])
    journal.reached = (
        conn.execute(
            "SELECT 1 FROM assist_quick_event WHERE intent_id=? AND kind=? LIMIT 1",
            (intent_id, REACHED_EVENT),
        ).fetchone()
        is not None
    )
    return journal


def first_fill_ms(
    conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, intent_id: str
) -> int | None:
    """Exchange time of the first attributed entry fill (the time-stop clock starts here)."""
    row = conn.execute(
        """
        SELECT MIN(event_ts_ms) AS first FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg IN ('entry', 'limit')
        """,
        (venue, account_fp, symbol, intent_id),
    ).fetchone()
    return None if row is None or row["first"] is None else int(row["first"])


def entry_settled(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, intent_id: str) -> bool:
    """No entry attempt of this intent may still be on the wire or resting (a late fill is not judged here)."""
    marks = ",".join("?" for _ in _IN_DOUBT)
    row = conn.execute(
        f"""
        SELECT 1 FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=?
          AND leg IN ('entry', 'limit') AND state IN ({marks}) LIMIT 1
        """,
        (venue, account_fp, symbol, intent_id, *_IN_DOUBT),
    ).fetchone()
    return row is None


def tp1_consumed(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, intent_id: str) -> bool:
    """An attributed TP1 fill exists. An owner or manual partial close is never this."""
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg='tp1' LIMIT 1
        """,
        (venue, account_fp, symbol, intent_id),
    ).fetchone()
    return row is not None


def _preview(conn: sqlite3.Connection, intent_id: str) -> dict[str, Any]:
    found = confirmed_preview(conn, intent_id)
    return found if isinstance(found, dict) else {}


def derive_plan(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    ms: ManageSettings,
) -> PlanData | None:
    """The plan from the ledger and the confirmed preview. None until the bot has an entry fill.

    ``base`` is the average of the attributed entry fills (the actual bot entry), ``stop`` the
    confirmed stop, and the planned all-in risk the immutable admission row (``planned_risk_u`` x
    ``unit_usdt``). R is ``|base - stop|``, frozen with this plan.
    """
    fills = conn.execute(
        """
        SELECT qty_signed, price FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg IN ('entry', 'limit')
        """,
        (venue, account_fp, symbol, intent_id),
    ).fetchall()
    total = Decimal("0")
    paid = Decimal("0")
    priced = True
    for row in fills:
        qty = decimal_or_none(row["qty_signed"])
        price = decimal_or_none(row["price"], positive=True)
        if qty is None:
            return None
        total += abs(qty)
        if price is None:
            priced = False
        else:
            paid += abs(qty) * price
    preview = _preview(conn, intent_id)
    first = first_fill_ms(conn, venue, account_fp, symbol, intent_id)
    stop = planned_stop_level(conn, intent_id)
    plan = conn.execute(
        "SELECT side, planned_qty, planned_risk_u, unit_usdt FROM assist_quick_intent_plan WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    if total <= 0 or first is None or stop is None or plan is None:
        return None
    # The average of the attributed entry fills. An unpriced fill uses the same
    # fallback as the PR-5a ladder: stored demo entry, fail closed for a demo
    # entry intent without levels, otherwise the confirmed preview entry.
    base: Decimal | None
    if priced:
        base = paid / total
    else:
        levels = demo_levels(conn, intent_id)
        if levels is not None:
            base = decimal_or_none(levels.get("entry"), positive=True)
        elif venue == "demo" and demo_entry_intent(conn, intent_id):
            base = None
        else:
            base = decimal_or_none(preview.get("entry"), positive=True)
    unit = decimal_or_none(plan["unit_usdt"], positive=True)
    risk_u = decimal_or_none(plan["planned_risk_u"], positive=True)
    planned_qty = decimal_or_none(plan["planned_qty"], positive=True)
    if base is None or base == stop or unit is None or risk_u is None or planned_qty is None:
        return None
    cfg = preview.get("cfg")
    fee = decimal_or_none(cfg.get("quick_fee_bps_per_side")) if isinstance(cfg, dict) else None
    problem = None if ms.grid_consistent else "grid"
    return PlanData(
        side=str(plan["side"]),
        base=base,
        stop=stop,
        first_fill_ms=first,
        planned_qty=planned_qty,
        planned_risk_usdt=risk_u * unit,
        fee_bps=fee if fee is not None else ms.fee_bps,
        ts_on=ms.ts_on,
        ts_minutes=ms.ts_minutes,
        ts_tf=ms.ts_tf,
        ts_min_r=ms.ts_min_r,
        ts_problem=problem,
    )


# --- selection (database only) -----------------------------------------------------------


def _cooling(journal: Journal, what: str, now_ms: int, ms: ManageSettings) -> bool:
    last = journal.waits.get(what)
    return last is not None and now_ms - last < ms.retry_ms


def manage_due(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    state: str | None,
    kinds: set[str],
    now_ms: int,
) -> bool:
    """True when a manage task may have work. Database only; sends and reads nothing remote.

    Needs the intent open and covered (the restore, close and settle tasks come first) and its
    entry settled. Waits that were recorded (an incomplete time-stop proof, a blocked
    break-even) are not retried until ``quick_guard_stretch_mult`` x ``quick_guard_interval_s``
    seconds pass, so a stuck look costs no read every pass.
    """
    if state not in OPEN_STATES or RESUME not in kinds:
        return False
    try:
        ms = load_manage_settings(conn)
        journal = load_journal(conn, intent_id)
        first = first_fill_ms(conn, venue, account_fp, symbol, intent_id)
        if first is None or not entry_settled(conn, venue, account_fp, symbol, intent_id):
            return False
        if _cooling(journal, "any", now_ms, ms):
            return False
        if not journal.postfill_done and not _cooling(journal, "postfill", now_ms, ms):
            return True
        if (
            ms.be_after_tp1
            and not journal.be_done
            and tp1_consumed(conn, venue, account_fp, symbol, intent_id)
            and not _cooling(journal, "be", now_ms, ms)
        ):
            return True
        if (
            ms.ts_on
            and not journal.ts_done
            and not journal.reached
            and not _cooling(journal, "timestop", now_ms, ms)
        ):
            plan = journal.plan
            deadline = plan.deadline_ms if plan is not None else first + ms.ts_minutes * _MS_PER_MIN
            return now_ms >= deadline
    except (sqlite3.Error, ValueError, TypeError, ArithmeticError, KeyError) as exc:
        logger.warning("quick manage due failed: %s", type(exc).__name__)
    return False


# --- excursion evidence ----------------------------------------------------------------


@dataclass(frozen=True)
class Excursion:
    """Best favourable price and whether the evidence behind the time stop is complete."""

    complete: bool
    reason: str
    best: Decimal | None
    mfe_r: Decimal | None


def _covered(stamps: list[int], start: int, end: int, gap_ms: int) -> bool:
    """Samples with no hole over ``[start, end]``: first near the start, last near the end, no gap above ``gap_ms``."""
    inside = sorted(stamp for stamp in stamps if start <= stamp <= end)
    if not inside:
        return end <= start
    if inside[0] - start > gap_ms or end - inside[-1] > gap_ms:
        return False
    return all(later - earlier <= gap_ms for earlier, later in zip(inside, inside[1:], strict=False))


def _better(side: str, best: Decimal | None, price: Decimal) -> Decimal:
    if best is None:
        return price
    return max(best, price) if side == "long" else min(best, price)


def evaluate_excursion(
    plan: PlanData,
    *,
    samples: list[tuple[int, Decimal]],
    bars: tuple[Any, ...],
    candle_status: str,
    candle_reason: str,
    mark: Decimal | None,
    gap_ms: int,
) -> Excursion:
    """Best favourable price in R and the completeness of the evidence up to the deadline (§3.5.11).

    Sources: mark samples since the fill, the extreme of every later closed bar (high for a long,
    low for a short) and the fresh mark. Completeness needs (a) samples with no hole over the part
    of the fill bar after the fill, (b) contiguous closed bars from the first full bar after the
    fill bar up to the deadline, and (c) samples over any tail between the last closed bar and
    the deadline. The maximum never decreases: ``best`` only ever takes a better price.
    """
    step = INTERVAL_MS[plan.ts_tf]
    fill = plan.first_fill_ms
    deadline = plan.deadline_ms
    fill_bar_end = (fill // step + 1) * step
    best: Decimal | None = None
    samples = [item for item in samples if item[0] >= fill]
    for _stamp, price in samples:
        best = _better(plan.side, best, price)
    if mark is not None:
        best = _better(plan.side, best, mark)
    stamps = [stamp for stamp, _price in samples]
    # (a) the fill bar after the fill: only samples can show it.
    head_end = min(fill_bar_end, deadline)
    complete = True
    reason = "ok"
    if not _covered(stamps, fill, head_end, gap_ms):
        complete, reason = False, "fill_bar_gap"
    # (b) the closed bars from the first full bar after the fill bar up to the deadline.
    tail_start = head_end
    if deadline > fill_bar_end:
        usable = [bar for bar in bars if bar.open_ms >= fill_bar_end and bar.close_ms + 1 <= deadline]
        if candle_status != "ok":
            if complete:
                complete, reason = False, f"candles_{candle_reason}"
        elif usable:
            if complete and usable[0].open_ms != fill_bar_end:
                complete, reason = False, "candles_start"
            for bar in usable:
                best = _better(plan.side, best, bar.high if plan.side == "long" else bar.low)
            tail_start = usable[-1].close_ms + 1
        elif complete and deadline - fill_bar_end >= step:
            complete, reason = False, "candles_missing"
        else:
            tail_start = fill_bar_end
        # (c) between the last closed bar and the deadline only samples can show it.
        if complete and not _covered(stamps, tail_start, deadline, gap_ms):
            complete, reason = False, "tail_gap"
    if complete and mark is None:
        complete, reason = False, "mark_stale"
    r = None if best is None else favourable_r(plan.side, best, plan.base, plan.r_dist)
    return Excursion(complete, reason, best, r)


def load_samples(conn: sqlite3.Connection, intent_id: str) -> list[tuple[int, Decimal]]:
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id",
        (intent_id, MFE_EVENT),
    ).fetchall()
    found: list[tuple[int, Decimal]] = []
    for row in rows:
        detail = _json(row["detail_json"])
        stamp = detail.get("ts_ms")
        mark = decimal_or_none(detail.get("mark"), positive=True)
        if type(stamp) is int and mark is not None:
            found.append((stamp, mark))
    return found


# --- the task ----------------------------------------------------------------------------


_ADVANCED = frozenset({"done", "progress", "closed", "paper", "route"})


def run_manage(ctx: ProtectCtx) -> LadderResult:
    """Post-fill check, then time stop, then break-even. Bounded; every write is fenced and verified.

    A look that did not advance (a wait, a block, an incomplete read) records one ``any`` wait, so
    ``manage_due`` leaves the symbol alone for ``quick_guard_stretch_mult`` x interval seconds and
    the ladder is never starved by a stuck manage look.
    """
    from jarvise_assist.quick_live import protect_contract as contract

    if contract.mixed_pending(ctx.conn, ctx.intent_id):
        return LadderResult("held", "mixed_exit")
    from jarvise_assist.quick_live.protect_core import stored_intent_state

    _, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    if stored in {"RELEASED_OPEN", "DETACHED", "QUARANTINED", "CLEANED", "FLAT"}:
        return LadderResult("held", "lifecycle")
    result = _run_manage(ctx)
    if result.status not in _ADVANCED:
        _wait(ctx, "any", result.status, detail=result.detail)
    return result


def _run_manage(ctx: ProtectCtx) -> LadderResult:
    if not ctx.route.allowed:
        return LadderResult("route", ctx.route.reason)
    if ctx.route.kind == ROUTE_PAPER or ctx.venue == "paper":
        from jarvise_assist.quick_live.paper_sim import is_simulated_trade

        if not is_simulated_trade(ctx.conn, ctx.intent_id):
            # A legacy paper route has no signed read, no candle read and no mark sample.
            return LadderResult("paper")
    try:
        ms = load_manage_settings(ctx.conn)
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        logger.warning("quick manage settings failed: %s", type(exc).__name__)
        emit(ctx, EVENT, "blocked", reason="settings")
        return LadderResult("blocked", "settings")
    sync_attempts(ctx, ("trim", "close", "sl", "cancel"))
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
        return LadderResult("uncovered")
    if cp.bot_qty <= 0:
        return LadderResult("nothing")
    journal = load_journal(ctx.conn, ctx.intent_id)
    plan = _frozen_plan(ctx, ms, journal)
    if plan is None:
        emit(ctx, EVENT, "blocked", reason="no_plan")
        return LadderResult("no_plan")
    if not journal.postfill_done:
        step = _postfill(ctx, cp, plan, ms, journal)
        if step is not None:
            return step
    if ms.ts_on and not journal.ts_done and not journal.reached:
        step = _time_stop(ctx, cp, plan, ms)
        if step is not None:
            return step
    if (
        ms.be_after_tp1
        and not journal.be_done
        and tp1_consumed(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id)
    ):
        return _break_even(ctx, plan, ms)
    return LadderResult("done")


def _frozen_plan(ctx: ProtectCtx, ms: ManageSettings, journal: Journal) -> PlanData | None:
    if journal.plan is not None:
        return journal.plan
    built = derive_plan(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, ms)
    if built is None:
        return None
    emit(ctx, EVENT, "plan", **built.as_detail())
    stored = load_journal(ctx.conn, ctx.intent_id).plan
    if stored is None:
        # The freeze did not persist: a later look could read other numbers. Nothing is judged on it.
        emit(ctx, EVENT, "blocked", reason="plan_unstored")
        return None
    if stored.ts_on and stored.ts_problem is not None:
        notify(ctx, "time_stop_settings", once=True)
    return stored


def _wait(ctx: ProtectCtx, what: str, reason: str, **detail: Any) -> None:
    emit(ctx, EVENT, "wait", what=what, reason=reason, **detail)


# --- 1. post-fill risk check ------------------------------------------------------------------


def _postfill(
    ctx: ProtectCtx, cp: Checkpoint, plan: PlanData, ms: ManageSettings, journal: Journal
) -> LadderResult | None:
    """None when the check finished without a write (the run goes on); a result when it acted or waits."""
    mark = cp.mark
    if mark is None:
        _wait(ctx, "postfill", "no_mark")
        return LadderResult("waiting", "no_mark")
    actual = risk_at_stop(cp.bot_qty, plan.base, plan.stop, plan.fee_bps)
    ratio = actual / plan.planned_risk_usdt * _PCT
    reasons: list[str] = []
    if ratio > ms.close_pct:
        reasons.append("risk")
    if wrong_side(cp.side, plan.stop, mark):
        reasons.append("wrong_side")
    atr: Decimal | None = None
    if ms.atr_mult > 0:
        atr = _atr(ctx, ms)
        if atr is None:
            # Skipped, never a close: the other close conditions and the trim still apply.
            emit(ctx, EVENT, "atr_missing", tf=ms.atr_tf, period=ms.atr_period)
            notify(ctx, "postfill_atr_missing", once=True)
        elif abs(mark - plan.stop) <= ms.atr_mult * atr:
            reasons.append("atr")
    evidence: dict[str, Any] = {
        "ratio_pct": str(ratio.quantize(Decimal("0.01"))),
        "actual_risk": str(actual),
        "planned_risk": str(plan.planned_risk_usdt),
        "qty": str(cp.bot_qty),
        "base": str(plan.base),
        "stop": str(plan.stop),
        "mark": str(mark),
        "atr": None if atr is None else str(atr),
        "reasons": reasons,
    }
    if reasons:
        return _postfill_close(ctx, journal, ms, evidence)
    if ratio > ms.trim_pct:
        return _postfill_trim(ctx, cp, plan, ms, evidence)
    emit(ctx, EVENT, "postfill", done=True, outcome="ok", **evidence)
    return None


def _atr(ctx: ProtectCtx, ms: ManageSettings) -> Decimal | None:
    """ATR of fresh closed bars on the stamped venue. None for missing, stale or gapped candles."""
    try:
        now = int(ctx.reader.server_time_ms())
        read = read_closed_candles(ctx.reader, ctx.symbol, ms.atr_tf, server_now_ms=now, settings=ms.candle)
    except Exception as exc:  # no read, no ATR: the condition is skipped and alerted
        logger.warning("quick postfill atr read failed: %s", type(exc).__name__)
        return None
    if read.status != "ok":
        return None
    return wilder_atr([(bar.high, bar.low, bar.close) for bar in read.bars], ms.atr_period)


def _postfill_close(
    ctx: ProtectCtx, journal: Journal, ms: ManageSettings, evidence: dict[str, Any]
) -> LadderResult:
    from jarvise_assist.quick_live.protect_close import close_bot

    if journal.postfill_close_tries >= ctx.settings.max_replace:
        emit(ctx, EVENT, "postfill", done=True, outcome="close_failed", **evidence)
        notify(ctx, "close_failed")
        return LadderResult("blocked", "postfill_close_failed")
    emit(ctx, EVENT, "postfill_close_try", **evidence)
    notify(ctx, "postfill_close", once=True)
    result = close_bot(ctx, "postfill")
    if result.status == "closed":
        emit(ctx, EVENT, "postfill", done=True, outcome="closed", **evidence)
        return LadderResult("closed", "postfill")
    _wait(ctx, "postfill", f"close_{result.status}")
    return LadderResult("waiting", f"close_{result.status}")


def _trim_rows(ctx: ProtectCtx) -> list[sqlite3.Row]:
    return ctx.conn.execute(
        """
        SELECT attempt_id, state, terminal_outcome FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg='trim'
        ORDER BY created_at_ms, attempt_id
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id),
    ).fetchall()


def _postfill_trim(
    ctx: ProtectCtx, cp: Checkpoint, plan: PlanData, ms: ManageSettings, evidence: dict[str, Any]
) -> LadderResult:
    rows = _trim_rows(ctx)
    if any(str(row["state"]) in _IN_DOUBT for row in rows):
        # Possibly on the wire: queried by ``sync_attempts``, never re-sent, never a close on its own.
        emit(ctx, EVENT, "trim_unknown", **evidence)
        notify(ctx, "postfill_trim_unknown", once=True)
        _wait(ctx, "postfill", "trim_unresolved")
        return LadderResult("waiting", "trim_unresolved")
    if any(str(row["state"]) == "TERMINAL" and row["terminal_outcome"] == "FILLED" for row in rows):
        emit(ctx, EVENT, "postfill", done=True, outcome="trimmed", **evidence)
        return LadderResult("progress", "trimmed")
    if len(rows) >= ctx.settings.close_attempts:
        emit(ctx, EVENT, "postfill", done=True, outcome="trim_failed", **evidence)
        notify(ctx, "postfill_trim_dust", once=True)
        return LadderResult("blocked", "trim_failed")
    try:
        found = ctx.symbol_filters()
        ctx.prepare_writer()
    except Exception as exc:  # no filters, no sized order
        logger.warning("quick trim filters failed: %s", type(exc).__name__)
        _wait(ctx, "postfill", "filters")
        return LadderResult("blocked", "filters")
    # The post-fill check read candles and filters after the run's checkpoint. The
    # trim is sized from a final checkpoint taken after every one of those reads (I1).
    first = cp
    cp = take_checkpoint(ctx)
    if not cp.complete or cp.snap is None or cp.generation != first.generation:
        emit(ctx, EVENT, "blocked", reason=cp.reason or "generation")
        _wait(ctx, "postfill", "trim_reread")
        return LadderResult("incomplete", cp.reason or "generation")
    from jarvise_assist.quick_live import protect_contract as contract
    from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

    if contract.classify(cp) is contract.Ownership.MIXED:
        return LadderResult(handover_if_mixed(ctx, cp) or "held", "mixed_exit")
    mark = cp.mark if cp.mark is not None else plan.base
    held = cp.exchange_qty if cp.exchange_qty is not None else Decimal("0")
    keep = plan_qty(plan.planned_risk_usdt, plan.base, plan.stop, plan.fee_bps)
    trim = floor_to_step(min(cp.bot_qty, held) - keep, found.step_size)
    remainder = cp.bot_qty - trim

    def legal(qty: Decimal) -> bool:
        from jarvise_assist.sizing import below_min_notional

        return qty > 0 and not below_min_notional(
            qty=qty, notional=qty * mark, min_qty=found.min_qty, min_notional=found.min_notional
        )

    if not legal(trim) or not legal(remainder):
        # Dust: no trim, the stop stays, the owner is told (§4.4). Decided once.
        emit(ctx, EVENT, "postfill", done=True, outcome="trim_dust", trim=str(trim), **evidence)
        notify(ctx, "postfill_trim_dust", once=True)
        return LadderResult("blocked", "trim_dust")
    index = next_leg_index(ctx.conn, ctx.intent_id, ctx.venue, ctx.account_fp, _TRIM_TAG, _TRIM_FLOOR)
    attempt_id, client_id = leg_ids(ctx.intent_id, _TRIM_TAG, index)
    side = closing_side(cp.side)
    emit(ctx, EVENT, "trim_attempt", attempt_id=attempt_id, trim=str(trim), keep=str(remainder), **evidence)
    notify(ctx, "postfill_trim", once=True)

    def call(writer: Any, dispatch: Any) -> dict[str, Any]:
        if dispatch is None:
            return writer.market_order(
                symbol=ctx.symbol, side=side, qty=trim, reduce_only=True, client_id=client_id
            )
        return writer.market_order(
            symbol=ctx.symbol, side=side, qty=trim, reduce_only=True, client_id=client_id, dispatch=dispatch
        )

    sent = send_write(
        ctx,
        op=contract.Op.TRIM,
        cp=cp,
        qty=trim,
        target=None,
        leg="trim",
        leg_gen=index,
        attempt_id=attempt_id,
        client_id=client_id,
        call=call,
    )
    if sent.verdict == contract.HANDOVER:
        return LadderResult(handover_if_mixed(ctx, cp) or "held", "mixed_exit")
    if sent.verdict == contract.REREAD:
        return LadderResult("progress", "stale_checkpoint")
    if sent.verdict == contract.STALE_TASK:
        return LadderResult("blocked", "stale_task")
    if sent.dry_run:
        emit(ctx, EVENT, "dry_run", leg="trim", qty=str(trim))
        return LadderResult("dry_run", "trim")
    if not sent.sent:
        emit(ctx, EVENT, "refused", attempt_id=attempt_id, leg="trim", reason=sent.reason)
        _wait(ctx, "postfill", f"trim_{sent.reason}")
        return LadderResult("blocked", sent.reason)
    sync_attempts(ctx, ("trim",))
    row = ctx.conn.execute(
        "SELECT state, terminal_outcome FROM assist_quick_attempt WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    if row is not None and str(row["state"]) == "TERMINAL" and row["terminal_outcome"] == "FILLED":
        emit(ctx, EVENT, "postfill", done=True, outcome="trimmed", attempt_id=attempt_id, **evidence)
        return LadderResult("progress", "trimmed")
    if row is not None and str(row["state"]) == "TERMINAL":
        emit(ctx, EVENT, "trim_terminal", attempt_id=attempt_id, outcome=row["terminal_outcome"])
        return LadderResult("progress", "trim_terminal")
    notify(ctx, "postfill_trim_unknown", once=True)
    return LadderResult("waiting", "trim_unresolved")


# --- 2. time stop ---------------------------------------------------------------------------------


def _time_stop(ctx: ProtectCtx, cp: Checkpoint, plan: PlanData, ms: ManageSettings) -> LadderResult | None:
    """None when it is not due, was decided without a close, or the run may go on; else the result."""
    if not plan.ts_on or plan.ts_problem is not None:
        return None
    now = ctx.now_ms()
    if now < plan.deadline_ms:
        return None
    samples = load_samples(ctx.conn, ctx.intent_id)
    bars: tuple[Any, ...] = ()
    status, why = "error", "no_read"
    try:
        server_now = int(ctx.reader.server_time_ms())
        read = read_closed_candles(
            ctx.reader, ctx.symbol, plan.ts_tf, server_now_ms=server_now, settings=ms.candle
        )
        bars, status, why = read.bars, read.status, read.reason
    except Exception as exc:  # no candle read is incomplete evidence, never a close
        logger.warning("quick time stop candle read failed: %s", type(exc).__name__)
    seen = evaluate_excursion(
        plan,
        samples=samples,
        bars=bars,
        candle_status=status,
        candle_reason=why,
        mark=cp.mark,
        gap_ms=ms.gap_ms,
    )
    if seen.mfe_r is not None and seen.mfe_r >= plan.ts_min_r:
        # Real evidence of the threshold stands whatever else is missing, and it never un-happens.
        emit(ctx, REACHED_EVENT, "reached", mfe_r=str(seen.mfe_r), source="deadline")
        emit(ctx, EVENT, "timestop", done=True, outcome="reached", mfe_r=str(seen.mfe_r))
        return None
    if not seen.complete:
        _wait(ctx, "timestop", seen.reason, mfe_r=None if seen.mfe_r is None else str(seen.mfe_r))
        notify(ctx, "time_stop_blocked", once=True)
        return LadderResult("waiting", f"time_stop_{seen.reason}")
    from jarvise_assist.quick_live.protect_close import close_bot

    emit(ctx, EVENT, "timestop_close_try", mfe_r=str(seen.mfe_r), deadline_ms=plan.deadline_ms, now_ms=now)
    result = close_bot(ctx, "time_stop")
    if result.status == "closed":
        emit(ctx, EVENT, "timestop", done=True, outcome="closed", mfe_r=str(seen.mfe_r))
        notify(ctx, "time_stop_closed", once=True)
        return LadderResult("closed", "time_stop")
    _wait(ctx, "timestop", f"close_{result.status}")
    return LadderResult("waiting", f"close_{result.status}")


# --- 3. break-even ----------------------------------------------------------------------------------


def _break_even(ctx: ProtectCtx, plan: PlanData, ms: ManageSettings) -> LadderResult:
    """Move our stop to break-even plus the offset after an attributed TP1 fill. Tighten only."""
    from jarvise_assist.quick_live.protect_ladder import _filters, _own_stops, _resize_stop, _swap_stop

    f = _filters(ctx)
    if f is None:
        _wait(ctx, "be", "filters")
        return LadderResult("blocked", "filters")
    # The stop is first brought down to the bot residual by the PR-5a swap, so the break-even
    # stop is the same size as what is left.
    cp = take_checkpoint(ctx)
    if not cp.complete or cp.snap is None:
        emit(ctx, EVENT, "blocked", reason=cp.reason)
        return LadderResult("incomplete", cp.reason)
    from jarvise_assist.quick_live.protect_mixed_exit import handover_if_mixed

    handed = handover_if_mixed(ctx, cp)
    if handed is not None:
        return LadderResult(handed, "mixed_exit")
    if cp.mixed:
        return LadderResult("held", "mixed_exit")
    resized = _resize_stop(ctx, cp, f)
    if resized is not None:
        return resized
    ours = _own_stops(ctx, cp)
    if not ours:
        # No stop of ours rests: the restore task owns that, never this one.
        return LadderResult("uncovered", "no_own_stop")
    mark = cp.mark
    if mark is None:
        _wait(ctx, "be", "no_mark")
        return LadderResult("waiting", "no_mark")
    offset = be_offset(
        mode=ms.be_mode,
        base=plan.base,
        r_dist=plan.r_dist,
        fee_bps_per_side=plan.fee_bps,
        offset_pct=ms.be_offset_pct,
        max_r=ms.be_max_r,
    )
    level = be_level(cp.side, plan.base, offset, f.tick)
    best = max(ours, key=lambda item: item[0].trigger if cp.side == "long" else -item[0].trigger)
    tightest = best[0].trigger
    reached = not tighter(cp.side, level, tightest)
    if len(ours) > 1:
        # A swap that finished its first half: the break-even stop rests next to a looser one of
        # ours. The looser one goes only once the tight one covers the bot alone (a fresh read).
        loose = [item for item in ours if tighter(cp.side, tightest, item[0].trigger)]
        if not reached or best[0].qty != cp.bot_qty or not loose:
            emit(ctx, EVENT, "blocked", reason="be_stops")
            return LadderResult("blocked", "be_stops")
        from jarvise_assist.quick_live.protect_ladder import _cancel_old_stop, _covers_alone

        if not _covers_alone(ctx, cp, best[0]):
            _wait(ctx, "be", "cover")
            return LadderResult("waiting", "be_cover")
        for stop, algo_id, _attempt in loose:
            done = _cancel_old_stop(ctx, cp, stop, algo_id)
            if done is not None:
                return done
        emit(ctx, EVENT, "be", done=True, outcome="moved", level=str(tightest), side=cp.side)
        notify(ctx, "be_moved", once=True)
        return LadderResult("progress", "be_cancelled_old")
    if reached:
        emit(
            ctx, EVENT, "be", done=True, outcome="already", level=str(level), side=cp.side, have=str(tightest)
        )
        return LadderResult("done", "be_already")
    stop = ours[0][0]
    if stop.qty is None or stop.qty > cp.bot_qty:
        # Larger than what the bot holds (an owner quantity shares the position): the stop is kept
        # as it is and the PR-5a oversize alert already told the owner. No break-even on it.
        # This runs before the mixed wait so be_blocked_mixed is never sent while the stop still
        # covers owner quantity.
        emit(ctx, EVENT, "blocked", reason="be_stop_oversize")
        return LadderResult("blocked", "be_stop_oversize")
    if cp.mixed:
        # The owner shares the venue position: a second stop of ours next to the first could close
        # owner quantity (reduceOnly caps at the whole position). The stop stays until that is gone.
        _wait(ctx, "be", "mixed", owner_qty=str(cp.owner_qty))
        notify(ctx, "be_blocked_mixed", once=True)
        return LadderResult("blocked", "be_mixed")
    buffer = stop_buffer(mark, f.tick, ms.buffer_pct, ms.buffer_ticks)
    if not behind_mark(cp.side, level, mark, buffer):
        # Too close to the mark to place a stop that would not fire at once. The old stop stays.
        _wait(ctx, "be", "mark_buffer", level=str(level), mark=str(mark))
        notify(ctx, "be_blocked", once=True)
        return LadderResult("waiting", "be_mark_buffer")
    swapped = _swap_stop(ctx, cp, ours[0], stop.qty, move_to=level)
    fresh = take_checkpoint(ctx)
    handed = handover_if_mixed(ctx, fresh)
    if handed is not None:
        return LadderResult(handed, "mixed_exit")
    if swapped is None:
        _wait(ctx, "be", "swap_blocked")
        notify(ctx, "be_blocked", once=True)
        return LadderResult("waiting", "be_swap_blocked")
    if swapped.status == "progress" and swapped.detail == "stop_swapped":
        emit(ctx, EVENT, "be", done=True, outcome="moved", level=str(level), side=cp.side)
        notify(ctx, "be_moved", once=True)
        return swapped
    if swapped.status == "waiting":
        _wait(ctx, "be", swapped.detail)
        if swapped.detail in {"swap_rejected"}:
            notify(ctx, "be_blocked", once=True)
    return swapped


# --- the mark sampler (separate lane; a public read, never a write to the venue) -------------------


def last_sample_ms(conn: sqlite3.Connection, intent_id: str) -> int | None:
    row = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id DESC LIMIT 1",
        (intent_id, MFE_EVENT),
    ).fetchone()
    if row is None:
        return None
    stamp = _json(row["detail_json"]).get("ts_ms")
    return stamp if type(stamp) is int else None


def sample_due(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    state: str | None,
    now_ms: int,
) -> bool:
    """True when one more mark sample is wanted. Database only.

    Only an open intent with the time stop on, a consistent grid, a first fill, no decision yet
    and a sample older than ``quick_mark_sample_s``. Sampling stops one gap after the deadline.
    """
    if state not in OPEN_STATES:
        return False
    try:
        ms = load_manage_settings(conn)
        if not ms.ts_on or not ms.grid_consistent:
            return False
        journal = load_journal(conn, intent_id)
        if journal.ts_done or journal.reached:
            return False
        first = first_fill_ms(conn, venue, account_fp, symbol, intent_id)
        if first is None:
            return False
        deadline = (
            journal.plan.deadline_ms if journal.plan is not None else first + ms.ts_minutes * _MS_PER_MIN
        )
        if now_ms > deadline + ms.gap_ms:
            return False
        last = last_sample_ms(conn, intent_id)
        return last is None or now_ms - last >= ms.sample_s * _MS
    except (sqlite3.Error, ValueError, TypeError, ArithmeticError, KeyError) as exc:
        logger.warning("quick sample due failed: %s", type(exc).__name__)
        return False


def _append(
    conn: sqlite3.Connection,
    *,
    venue: str,
    symbol: str,
    intent_id: str,
    kind: str,
    now_ms: int,
    **detail: object,
) -> None:
    with transaction(conn):
        append_event_in_tx(
            conn,
            kind=kind,
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            epoch=None,
            intent_id=intent_id,
            attempt_id=None,
            detail=dict(detail),
        )


def take_sample(
    conn: sqlite3.Connection,
    reader: Any,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    now_ms: int,
) -> str:
    """One unsigned mark read on the stamped venue transport, kept only when fresh and after the fill.

    Returns a short status token. A failed, stale, malformed or pre-fill read stores nothing, so a
    gap stays a gap and the time stop sees it as one. Never raises.
    """
    try:
        ms = load_manage_settings(conn)
        first = first_fill_ms(conn, venue, account_fp, symbol, intent_id)
        if first is None:
            return "no_fill"
        body = reader.public_read(PREMIUM_PATH, [("symbol", symbol)])
        if not isinstance(body, dict):
            return "bad_body"
        mark = decimal_or_none(body.get("markPrice"), positive=True)
        stamp = body.get("time")
        if mark is None or type(stamp) is not int:
            return "bad_body"
        if abs(now_ms - stamp) > ms.last_age_ms + ms.skew_ms:
            return "stale"
        if stamp < first:
            return "before_fill"
        last = last_sample_ms(conn, intent_id)
        if last is not None and stamp <= last:
            return "old"
        journal = load_journal(conn, intent_id)
        plan = journal.plan
        detail: dict[str, object] = {"ts_ms": stamp, "mark": str(mark)}
        reached = False
        if plan is not None:
            r = favourable_r(plan.side, mark, plan.base, plan.r_dist)
            detail["mfe_r"] = str(r)
            reached = r >= plan.ts_min_r and stamp <= plan.deadline_ms
        _append(
            conn, venue=venue, symbol=symbol, intent_id=intent_id, kind=MFE_EVENT, now_ms=now_ms, **detail
        )
        if reached and not journal.reached:
            _append(
                conn,
                venue=venue,
                symbol=symbol,
                intent_id=intent_id,
                kind=REACHED_EVENT,
                now_ms=now_ms,
                step="reached",
                source="sample",
                ts_ms=stamp,
                mark=str(mark),
            )
        return "recorded"
    except Exception as exc:  # a sample never takes the lane down
        logger.warning("quick mark sample failed: %s", type(exc).__name__)
        return "error"


__all__ = [
    "Excursion",
    "ManageSettings",
    "PlanData",
    "derive_plan",
    "entry_settled",
    "evaluate_excursion",
    "first_fill_ms",
    "load_journal",
    "load_manage_settings",
    "load_samples",
    "manage_due",
    "run_manage",
    "sample_due",
    "take_sample",
    "tp1_consumed",
]
