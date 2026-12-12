"""Frozen entry, exit, and cost model for every arm.

Entry is the first ``SIM_TF`` grid open at or after
``decision_ts + SIM_DECISION_LATENCY_S``. The grid is aligned to the epoch,
the same phase as ``history.expected_opens``. A perp open that is not on
that grid is ``misaligned_open`` and is never used. A missing bar at the
entry open is a ``data_gap``. A later bar is never used in its place. An
open at or after the run's data cutoff is ``end_of_data`` (censored, not
entered). An inferred cutoff is only that label: it does not enter the
occupancy stream and does not release the slot. A pinned ``data_end_ms``,
a bar that exists, or a later on-grid bar that proves a hole may release.

An accepted decision reserves its symbol at ``decision_ts``, whether or not
the entry bar is in the file. The fill or cancel is scheduled at the grid
open. Missed chase and invalid entry release the slot then. A missing entry
bar keeps the slot until the gap is observable (the next present open, or
a pinned data cutoff), never at the missing open itself.

The same hold applies after entry. A hole in the perp path is ``data_gap``
with no P&L. The slot stays blocked across the hole and is released when
the next bar proves the hole, or at a pinned data cutoff when no later bar
exists. Appending a bar must not move that release back to the missing
open. A path that reaches the cutoff with no hole is censored and keeps
the slot.

Open-price exits (gap stop, target gap, time stop) and the entry fill use
the open when that open is before the cutoff. A wick stop, a wick target,
and the bar's high and low (MFE, MAE, reach flags) count only when the bar
has closed by the cutoff (``open_time + interval <= data_end``). Otherwise
the trade is censored at the cutoff and no P&L is credited. On an open,
the order is gap stop, then target gap, then time stop. Stop first applies
only when the open is between the two levels and the wick touches both. A
target gap fills at the open. Exit slip stays adverse.

Excursions: bars before the exit bar use the full high and low. An open
exit adds only that bar's open. A wick stop adds the stop fill to MAE and
does not add the favourable wick. A wick target adds the target to MFE and
does not add the adverse wick. Nothing after the exit bar is counted.
Reach flags follow MFE. Primary helpers count ``status == "traded"`` only.

Funding settlements are UTC multiples of ``SIM_FUNDING_INTERVAL_H`` from the
Unix epoch. A settlement at ``T`` is known only from an export row in
``(T - interval, T]``. An older row is not carried forward. A censored trade's observed span runs to the cutoff, so a settlement inside
a bar that has not closed still counts. A data gap stops at the hole, not
at the bar that reveals it. Either one sets ``funding_unknown`` when that
span lacks a fresh row. P&L stays unset.

``SIM_DECIMAL_PREC`` lives in ``arms`` and is the structural precision of
every quotient here. It is not a catalog threshold. Costs and the funding
interval still come from settings. Native entry and exit raise
``native_entry`` / ``native_exit``. C0 is not implemented.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from functools import wraps
from typing import Protocol, TypeVar

from jarvise_trader.eval.arms import (
    SIM_CONTEXT,
    ArmBookView,
    ArmInput,
    Decision,
    SimError,
    decide_a_batch,
    decide_b_batch,
    point_in_time,
)
from jarvise_trader.eval.cards import EvalCard, FundingRow, SpotBar
from jarvise_trader.eval.history import expected_opens, known_at, prior_card
from jarvise_trader.settings import TraderSettings
from jarvise_trader.sources import require_interval

MS_PER_S = 1000
SEC_PER_HOUR = 3600
BPS_PER_UNIT = 10_000
_SIM_CONTEXT = SIM_CONTEXT
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_SIDES = frozenset({"long", "short"})
STATUS_TRADED = "traded"
STATUS_COUNTERFACTUAL = "counterfactual"
STATUS_REJECTED = "rejected"
STATUS_SKIPPED_OCCUPIED = "skipped_occupied"
STATUS_SKIPPED_DUPLICATE = "skipped_duplicate_symbol"
STATUS_MISSED_CHASE = "missed_chase"
STATUS_INVALID_ENTRY = "invalid_entry"
STATUS_DATA_GAP = "data_gap"
STATUS_CENSORED = "censored"
_TAKEN = frozenset({STATUS_TRADED, STATUS_CENSORED, STATUS_DATA_GAP})


class _OpensAt(Protocol):
    open_time: int


_T = TypeVar("_T", bound=_OpensAt)


class _Decider(Protocol):
    def __call__(
        self,
        inputs: Sequence[ArmInput],
        snapshot: ArmBookView,
        *,
        settings: TraderSettings,
    ) -> tuple[Decision, ...]: ...


def _sim_decimal(fn):  # type: ignore[no-untyped-def]
    @wraps(fn)
    def wrapped(*args, **kwargs):  # type: ignore[no-untyped-def]
        with localcontext(_SIM_CONTEXT):
            return fn(*args, **kwargs)

    return wrapped


@dataclass(frozen=True, slots=True)
class SimBar:
    """One perp bar the fill model may read. Prices are decimal text."""

    symbol: str
    interval: str
    source: str
    open_time: int
    open: str
    high: str
    low: str
    close: str


@dataclass(frozen=True, slots=True)
class Cost:
    """Per-side fee and adverse slip, in basis points."""

    fee_bps: Decimal
    slip_bps: Decimal


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """One card after the fill model. ``None`` numbers were not computed.

    ``status`` is ``traded``, ``counterfactual``, ``rejected``,
    ``skipped_occupied``, ``skipped_duplicate_symbol``, ``missed_chase``,
    ``invalid_entry``, ``data_gap``, or ``censored``. A censored row that
    never opened has reason ``end_of_data``. ``effective_target`` is the
    fill-derived target at
    ``TARGET_R`` once the trade has opened. ``planned_target`` on the
    decision is the card's own target and is not the fill target.
    """

    card_id: str
    symbol: str
    side: str
    created_at_ms: int
    decision: Decision
    accepted: bool
    opened: bool = False
    occupied_skip: bool = False
    in_primary: bool = False
    no_entry_bar: bool = False
    missed_chase: bool = False
    invalid_entry: bool = False
    censored: bool = False
    funding_unknown: bool = False
    status: str = STATUS_REJECTED
    reasons: tuple[str, ...] = ()
    leverage: int = 0
    entry_ms: int | None = None
    exit_ms: int | None = None
    exit_reason: str | None = None
    planned_entry: Decimal | None = None
    stop: Decimal | None = None
    effective_target: Decimal | None = None
    fill: Decimal | None = None
    exit_raw: Decimal | None = None
    exit_fill: Decimal | None = None
    r_net: Decimal | None = None
    r_ex_funding: Decimal | None = None
    fee_r: Decimal | None = None
    slip_r: Decimal | None = None
    funding_r: Decimal | None = None
    chase_r: Decimal | None = None
    mfe_r: Decimal | None = None
    mae_r: Decimal | None = None
    basis: Decimal | None = None
    reached: tuple[tuple[str, bool], ...] = ()


@dataclass(frozen=True, slots=True)
class ArmResult:
    """Unconstrained card results, and the trades this arm's book took.

    ``book`` is opened trades only (``traded``, ``censored``, or a
    ``data_gap`` after entry). Priced rejects are ``counterfactual``.
    Occupied skips, misses, invalids, and not-entered gaps are ``skipped``.
    """

    arm: str
    unconstrained: tuple[TradeRecord, ...]
    book: tuple[TradeRecord, ...]
    sim_source: str
    gate_source: str
    counterfactual: tuple[TradeRecord, ...] = ()
    skipped: tuple[TradeRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class _Config:
    interval: str
    interval_ms: int
    latency_s: int
    target_r: Decimal
    tp_levels: tuple[Decimal, ...]
    chase_r: Decimal
    stop_first: bool
    max_hold_ms: int
    funding_mode: str
    sim_source: str
    gate_source: str
    funding_interval_ms: int


@dataclass(frozen=True, slots=True)
class _Px:
    open_time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class _Exit:
    reason: str
    raw: Decimal
    exit_ms: int
    index: int
    mode: str = "stop"


@dataclass(frozen=True, slots=True)
class _Path:
    kind: str
    exit: _Exit | None = None
    prior: tuple[_Px, ...] = ()
    exit_bar: _Px | None = None
    hole_ms: int | None = None
    reveal_ms: int | None = None
    completed: tuple[_Px, ...] = ()


@dataclass(frozen=True, slots=True)
class _Planned:
    record: TradeRecord
    release_ms: int | None
    hold: bool


@dataclass(frozen=True, slots=True)
class _Reservation:
    card: EvalCard
    decision: Decision
    born_ms: int
    entry_ms: int


class ArmBook:
    """Symbol slots for one arm and one run. Exit times are not on the view."""

    def __init__(self) -> None:
        self._live: list[tuple[str, str, str]] = []

    def occupied(self, symbol: str) -> bool:
        return any(row[0] == symbol for row in self._live)

    def view(self, decision_ts: int) -> ArmBookView:
        rows = tuple(
            sorted(
                ((symbol, side, card_id, None) for symbol, side, card_id in self._live),
                key=lambda item: (item[0], item[1], item[2]),
            )
        )
        return ArmBookView(rows, decision_ts)

    def add(self, card: EvalCard) -> None:
        self._live.append((card.symbol, card.side, card.id))

    def drop(self, card_id: str) -> None:
        self._live = [row for row in self._live if row[2] != card_id]


@_sim_decimal
def gap_aware_stop_fill(
    *,
    side: str,
    stop_f: Decimal | float,
    open_px: Decimal | float,
    low: Decimal | float,
    high: Decimal | float,
) -> Decimal | float | None:
    """Gap-through fills at the open. A wick touch fills at the stop.

    Any side other than ``long`` uses the short branch. Zero and negative
    prices are returned, not rejected. ``_px`` rejects non-positive OHLC
    before it calls this. Parity with the assist track lives in the tests.
    """
    if side == "long":
        if low > stop_f:
            return None
        return open_px if open_px <= stop_f else stop_f
    if high < stop_f:
        return None
    return open_px if open_px >= stop_f else stop_f


def entry_deadline_ms(decision_ts: int, latency_s: int) -> int:
    """``decision_ts + latency``. The entry bar opens at or after this instant."""
    if type(decision_ts) is not int or type(latency_s) is not int:
        raise SimError("bad_time")
    if decision_ts < 0 or latency_s < 0:
        raise SimError("bad_time")
    return decision_ts + latency_s * MS_PER_S


def select_entry_bar(bars: Sequence[_T], *, deadline_ms: int) -> _T | None:
    """First bar whose open is at or after ``deadline_ms``. Holes are the runner's."""
    eligible = [bar for bar in bars if bar.open_time >= deadline_ms]
    if not eligible:
        return None
    eligible.sort(key=lambda bar: bar.open_time)
    return eligible[0]


def primary_cost(settings: TraderSettings) -> Cost:
    """Decision-cell cost: ``ASSIST_FEE_BPS_PER_SIDE`` and ``SIM_SLIP_BPS``."""
    return Cost(
        fee_bps=_decimal_setting(settings, "ASSIST_FEE_BPS_PER_SIDE"),
        slip_bps=_decimal_setting(settings, "SIM_SLIP_BPS"),
    )


def sensitivity_cost(settings: TraderSettings) -> Cost:
    """E3 seam. ``EVAL_SENS_FEE_BPS`` and ``EVAL_SENS_SLIP_BPS`` are not the decision cell."""
    return Cost(
        fee_bps=_decimal_setting(settings, "EVAL_SENS_FEE_BPS"),
        slip_bps=_decimal_setting(settings, "EVAL_SENS_SLIP_BPS"),
    )


@_sim_decimal
def quantize_r(value: Decimal, decimals: int) -> Decimal:
    """Half-even rounding. ``decimals`` is ``EVAL_REPORT_DECIMALS`` at the report edge."""
    if type(decimals) is not int or decimals < 0:
        raise SimError("decimals")
    return value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_EVEN)


@_sim_decimal
def report_r(value: Decimal, settings: TraderSettings) -> Decimal:
    places = settings["EVAL_REPORT_DECIMALS"]
    if type(places) is not int:
        raise SimError("setting_type")
    return quantize_r(value, places)


@_sim_decimal
def mfe_reach_rate(records: Sequence[TradeRecord], level: Decimal) -> Decimal | None:
    """Share of traded rows whose MFE is at or above ``level``.

    Counterfactual, censored, data-gap, and skipped rows are not in the sample.
    """
    sample = [row for row in records if row.status == STATUS_TRADED and row.mfe_r is not None]
    if not sample:
        return None
    hits = sum(1 for row in sample if row.mfe_r is not None and row.mfe_r >= level)
    return Decimal(hits) / Decimal(len(sample))


@_sim_decimal
def chase_skip_rate(records: Sequence[TradeRecord], threshold: Decimal) -> Decimal | None:
    """Share of rows whose ``chase_r`` is strictly above ``threshold``."""
    sample = [row for row in records if row.chase_r is not None]
    if not sample:
        return None
    hits = sum(1 for row in sample if row.chase_r is not None and row.chase_r > threshold)
    return Decimal(hits) / Decimal(len(sample))


@_sim_decimal
def expectancy(records: Sequence[TradeRecord]) -> Decimal | None:
    """Mean ``r_net`` of traded rows. That is the primary sample."""
    vals = [row.r_net for row in records if row.status == STATUS_TRADED and row.r_net is not None]
    if not vals:
        return None
    return sum(vals, Decimal(0)) / Decimal(len(vals))


def a_minus_b(arm_a: ArmResult, arm_b: ArmResult) -> tuple[TradeRecord, ...]:
    """Cards A accepted and B did not. A's own rejects are excluded."""
    accepted = {row.card_id for row in arm_b.unconstrained if row.accepted}
    return tuple(row for row in arm_a.unconstrained if row.accepted and row.card_id not in accepted)


@_sim_decimal
def book_cumulative_r(records: Sequence[TradeRecord]) -> tuple[Decimal, ...]:
    """Traded ``r_net`` summed in exit-time order, then card id."""
    closed = [
        row
        for row in records
        if row.status == STATUS_TRADED and row.r_net is not None and row.exit_ms is not None
    ]
    closed.sort(key=lambda row: (row.exit_ms if row.exit_ms is not None else 0, row.card_id))
    total = Decimal(0)
    out: list[Decimal] = []
    for row in closed:
        if row.r_net is None:
            continue
        total += row.r_net
        out.append(total)
    return tuple(out)


def occupied_skip_count(records: Sequence[TradeRecord]) -> int:
    return sum(1 for row in records if row.occupied_skip)


def b_subset_of_a(arm_a: ArmResult, arm_b: ArmResult) -> bool:
    """Every card B accepts is accepted by A, same id."""
    accepted = {row.card_id for row in arm_a.unconstrained if row.accepted}
    return all(row.card_id in accepted for row in arm_b.unconstrained if row.accepted)


def ledger(result: ArmResult) -> tuple[TradeRecord, ...]:
    """Book-pass rows in decision order: taken, counterfactual, and skipped."""
    rows = [*result.book, *result.counterfactual, *result.skipped]
    rows.sort(key=lambda row: (row.created_at_ms, row.card_id))
    return tuple(rows)


@_sim_decimal
def run_pair(
    cards: Sequence[EvalCard],
    *,
    perp: Sequence[SimBar],
    spot: Sequence[SpotBar],
    funding: Sequence[FundingRow],
    settings: TraderSettings,
    cost: Cost | None = None,
    data_end_ms: int | None = None,
) -> tuple[ArmResult, ArmResult]:
    """Arm A and arm B, each with its own fresh book. No outcome argument."""
    arm_a = run_arm(
        "A",
        cards,
        perp=perp,
        spot=spot,
        funding=funding,
        settings=settings,
        cost=cost,
        data_end_ms=data_end_ms,
    )
    arm_b = run_arm(
        "B",
        cards,
        perp=perp,
        spot=spot,
        funding=funding,
        settings=settings,
        cost=cost,
        data_end_ms=data_end_ms,
    )
    return arm_a, arm_b


@_sim_decimal
def run_arm(
    name: str,
    cards: Sequence[EvalCard],
    *,
    perp: Sequence[SimBar],
    spot: Sequence[SpotBar],
    funding: Sequence[FundingRow],
    settings: TraderSettings,
    cost: Cost | None = None,
    data_end_ms: int | None = None,
) -> ArmResult:
    """One arm. ``cost`` defaults to the decision cell. Pass ``sensitivity_cost`` for the seam.

    ``data_end_ms`` is the exclusive end of perp coverage. Omit it and each
    symbol ends at its last bar open plus one ``SIM_TF``. Bars at or after
    the cutoff are ignored, so they cannot change an earlier decision.
    """
    if name == "C0":
        raise SimError("c0_later")
    if name == "A":
        decider = decide_a_batch
    elif name == "B":
        decider = decide_b_batch
    else:
        raise SimError("arm")
    config = _config(settings)
    used = primary_cost(settings) if cost is None else cost
    ordered = _cards(cards)
    bars, ends = _clip(_perp(perp, config), config.interval_ms, data_end_ms)
    spots = tuple(spot)
    funds = _funds(funding)
    free = _unconstrained(ordered, spots, bars, ends, funds, config, used, decider, settings, data_end_ms)
    taken, counter, skipped = _constrained(
        ordered, spots, bars, ends, funds, config, used, decider, settings, data_end_ms
    )
    return ArmResult(name, free, taken, config.sim_source, config.gate_source, counter, skipped)


def _unconstrained(
    cards: tuple[EvalCard, ...],
    spot: Sequence[SpotBar],
    bars: dict[str, tuple[_Px, ...]],
    ends: dict[str, int],
    funding: tuple[FundingRow, ...],
    config: _Config,
    cost: Cost,
    decider: _Decider,
    settings: TraderSettings,
    explicit_end: int | None,
) -> tuple[TradeRecord, ...]:
    out: list[TradeRecord] = []
    for ts, group in _groups(cards):
        decisions = _decide_group(group, cards, spot, ArmBookView((), ts), decider, settings)
        for card, decision in zip(group, decisions, strict=True):
            out.append(
                _record_for(
                    card,
                    decision,
                    bars.get(card.symbol, ()),
                    spot,
                    funding,
                    config,
                    cost,
                    _end_of(ends, card.symbol, explicit_end),
                )
            )
    return tuple(out)


def _constrained(
    cards: tuple[EvalCard, ...],
    spot: Sequence[SpotBar],
    bars: dict[str, tuple[_Px, ...]],
    ends: dict[str, int],
    funding: tuple[FundingRow, ...],
    config: _Config,
    cost: Cost,
    decider: _Decider,
    settings: TraderSettings,
    explicit_end: int | None,
) -> tuple[tuple[TradeRecord, ...], tuple[TradeRecord, ...], tuple[TradeRecord, ...]]:
    """Exits, then earlier fills, then decisions, then fills born at this time."""
    by_ts = dict(_groups(cards))
    heap: list[int] = []
    seen: set[int] = set()
    book = ArmBook()
    reservations: list[_Reservation] = []
    releases: list[tuple[int, str]] = []
    taken: list[TradeRecord] = []
    counter: list[TradeRecord] = []
    skipped: list[TradeRecord] = []

    def push(ts: int) -> None:
        if ts in seen:
            return
        seen.add(ts)
        heapq.heappush(heap, ts)

    for ts in by_ts:
        push(ts)

    def free_due(ts: int) -> None:
        due = [card_id for release_ms, card_id in releases if release_ms <= ts]
        for card_id in due:
            book.drop(card_id)
        if due:
            releases[:] = [item for item in releases if item[0] > ts]

    def resolve(ts: int, *, earlier: bool) -> None:
        ready = [
            item
            for item in reservations
            if item.entry_ms == ts and (item.born_ms < ts if earlier else item.born_ms == ts)
        ]
        for item in ready:
            reservations.remove(item)
            _finish(
                item,
                ts,
                bars.get(item.card.symbol, ()),
                spot,
                funding,
                config,
                cost,
                _end_of(ends, item.card.symbol, explicit_end),
                explicit_end is not None,
                book,
                releases,
                taken,
                skipped,
                push,
            )

    while heap:
        ts = heapq.heappop(heap)
        free_due(ts)
        resolve(ts, earlier=True)
        group = by_ts.get(ts)
        if group:
            _admit(
                group,
                cards,
                spot,
                bars,
                ends,
                funding,
                config,
                cost,
                decider,
                settings,
                explicit_end,
                book,
                reservations,
                counter,
                skipped,
                push,
            )
        resolve(ts, earlier=False)
    return _ordered(taken), _ordered(counter), _ordered(skipped)


def _admit(
    group: tuple[EvalCard, ...],
    cards: tuple[EvalCard, ...],
    spot: Sequence[SpotBar],
    bars: dict[str, tuple[_Px, ...]],
    ends: dict[str, int],
    funding: tuple[FundingRow, ...],
    config: _Config,
    cost: Cost,
    decider: _Decider,
    settings: TraderSettings,
    explicit_end: int | None,
    book: ArmBook,
    reservations: list[_Reservation],
    counter: list[TradeRecord],
    skipped: list[TradeRecord],
    push: Callable[[int], None],
) -> None:
    ts = group[0].created_at_ms
    snapshot = book.view(ts)
    pending: list[EvalCard] = []
    for card in group:
        if book.occupied(card.symbol):
            # Solo, so this symbol is not in the batch that evaluate_cards mutexes.
            decision = _decide_group((card,), cards, spot, snapshot, decider, settings)[0]
            skipped.append(
                _occupied_record(
                    card,
                    decision,
                    bars.get(card.symbol, ()),
                    config,
                    cost,
                    _end_of(ends, card.symbol, explicit_end),
                )
            )
            continue
        pending.append(card)
    if not pending:
        return
    solo = [(card, _decide_group((card,), cards, spot, snapshot, decider, settings)[0]) for card in pending]
    winners, dupes = _one_per_symbol(solo)
    for card, decision in dupes:
        skipped.append(
            _duplicate_record(
                card,
                decision,
                bars.get(card.symbol, ()),
                config,
                cost,
                _end_of(ends, card.symbol, explicit_end),
            )
        )
    if not winners:
        return
    chosen = tuple(card for card, _decision in winners)
    decisions = _decide_group(chosen, cards, spot, snapshot, decider, settings)
    for card, decision in zip(chosen, decisions, strict=True):
        if book.occupied(card.symbol):
            skipped.append(
                _occupied_record(
                    card,
                    decision,
                    bars.get(card.symbol, ()),
                    config,
                    cost,
                    _end_of(ends, card.symbol, explicit_end),
                )
            )
            continue
        if not decision.accept:
            _keep_reject(
                _record_for(
                    card,
                    decision,
                    bars.get(card.symbol, ()),
                    spot,
                    funding,
                    config,
                    cost,
                    _end_of(ends, card.symbol, explicit_end),
                ),
                counter,
                skipped,
            )
            continue
        _reserve(card, decision, config, reservations, book, push)


def _one_per_symbol(
    rows: list[tuple[EvalCard, Decision]],
) -> tuple[list[tuple[EvalCard, Decision]], list[tuple[EvalCard, Decision]]]:
    """One candidate per symbol. Rank matches ``evaluate_cards``, then card id."""
    by_symbol: dict[str, list[tuple[EvalCard, Decision]]] = {}
    for item in rows:
        by_symbol.setdefault(item[0].symbol, []).append(item)
    winners: list[tuple[EvalCard, Decision]] = []
    dupes: list[tuple[EvalCard, Decision]] = []
    for symbol in sorted(by_symbol):
        ordered = sorted(by_symbol[symbol], key=_rank_key)
        winners.append(ordered[0])
        dupes.extend(ordered[1:])
    winners.sort(key=lambda item: item[0].id)
    return winners, dupes


def _rank_key(item: tuple[EvalCard, Decision]) -> tuple[object, ...]:
    """Who represents this symbol. Matches ``evaluate_cards`` among eligible cards.

    An accepted card beats a reject, so a kind error cannot duplicate-skip a
    fill. A real gate beats a pre-gate reject when neither is eligible.
    """
    card, decision = item
    gate = decision.gate
    admitted = 0 if decision.accept else 1
    eligible = 0 if gate is not None and gate.passed else 1
    scored = 0 if gate is not None else 1
    score = 0.0 if gate is None else float(gate.score)
    if card.confidence == "confidence_unknown":
        confidence = 0.0
    else:
        confidence = float(card.confidence)
    return (admitted, eligible, scored, -score, -confidence, card.symbol, card.id)


def _reserve(
    card: EvalCard,
    decision: Decision,
    config: _Config,
    reservations: list[_Reservation],
    book: ArmBook,
    push: Callable[[int], None],
) -> None:
    """Hold the slot now. The fill or cancel waits for the grid open."""
    deadline = entry_deadline_ms(card.created_at_ms, config.latency_s)
    when = grid_open_at_or_after(deadline, config.interval_ms)
    book.add(card)
    reservations.append(_Reservation(card, decision, card.created_at_ms, when))
    if when != card.created_at_ms:
        push(when)


def _finish(
    item: _Reservation,
    ts: int,
    symbol_bars: tuple[_Px, ...],
    spot: Sequence[SpotBar],
    funding: tuple[FundingRow, ...],
    config: _Config,
    cost: Cost,
    data_end: int,
    pinned: bool,
    book: ArmBook,
    releases: list[tuple[int, str]],
    taken: list[TradeRecord],
    skipped: list[TradeRecord],
    push: Callable[[int], None],
) -> None:
    planned = _economics(item.card, item.decision, symbol_bars, spot, funding, config, cost, data_end, pinned)
    record = planned.record
    if not planned.hold:
        book.drop(item.card.id)
        skipped.append(record)
        return
    release = planned.release_ms
    if release is not None and release <= ts:
        book.drop(item.card.id)
    elif release is not None:
        releases.append((release, item.card.id))
        push(release)
    if record.opened and record.status in _TAKEN:
        taken.append(record)
        return
    skipped.append(record)


def _decide_group(
    group: tuple[EvalCard, ...],
    cards: tuple[EvalCard, ...],
    spot: Sequence[SpotBar],
    snapshot: ArmBookView,
    decider: _Decider,
    settings: TraderSettings,
) -> tuple[Decision, ...]:
    inputs: list[ArmInput] = []
    for card in group:
        view = point_in_time(spot, decision_ts=card.created_at_ms)
        prior = prior_card(cards, symbol=card.symbol, side=card.side, decision_ts=card.created_at_ms)
        inputs.append(ArmInput(view, card, prior))
    decisions = decider(inputs, snapshot, settings=settings)
    for decision in decisions:
        if not isinstance(decision, Decision):
            raise SimError("bad_decision")
    return decisions


def _record_for(
    card: EvalCard,
    decision: Decision,
    symbol_bars: tuple[_Px, ...],
    spot: Sequence[SpotBar],
    funding: tuple[FundingRow, ...],
    config: _Config,
    cost: Cost,
    data_end: int,
) -> TradeRecord:
    if decision.accept:
        return _economics(card, decision, symbol_bars, spot, funding, config, cost, data_end).record
    if decision.gate is not None and card.side in _SIDES:
        planned = _economics(card, decision, symbol_bars, spot, funding, config, cost, data_end)
        return replace(planned.record, status=STATUS_COUNTERFACTUAL, in_primary=False)
    return replace(_identity(card, decision, config), status=STATUS_REJECTED, in_primary=False)


def _keep_reject(record: TradeRecord, counter: list[TradeRecord], skipped: list[TradeRecord]) -> None:
    if record.status == STATUS_COUNTERFACTUAL:
        counter.append(record)
        return
    skipped.append(record)


def _occupied_record(
    card: EvalCard,
    decision: Decision,
    symbol_bars: tuple[_Px, ...],
    config: _Config,
    cost: Cost,
    data_end: int,
) -> TradeRecord:
    base = replace(
        _identity(card, decision, config),
        occupied_skip=True,
        status=STATUS_SKIPPED_OCCUPIED,
        reasons=("occupied",),
        opened=False,
        in_primary=False,
    )
    return _with_chase(base, card, decision, symbol_bars, config, cost, data_end)


def _duplicate_record(
    card: EvalCard,
    decision: Decision,
    symbol_bars: tuple[_Px, ...],
    config: _Config,
    cost: Cost,
    data_end: int,
) -> TradeRecord:
    base = replace(
        _identity(card, decision, config),
        status=STATUS_SKIPPED_DUPLICATE,
        reasons=("skipped_duplicate_symbol",),
        opened=False,
        in_primary=False,
    )
    return _with_chase(base, card, decision, symbol_bars, config, cost, data_end)


def _with_chase(
    base: TradeRecord,
    card: EvalCard,
    decision: Decision,
    symbol_bars: tuple[_Px, ...],
    config: _Config,
    cost: Cost,
    data_end: int,
) -> TradeRecord:
    """Chase is a diagnostic. It is not an admission input."""
    if card.side not in _SIDES:
        return base
    deadline = entry_deadline_ms(card.created_at_ms, config.latency_s)
    when = grid_open_at_or_after(deadline, config.interval_ms)
    if when >= data_end:
        return base
    bar = _bar_at(symbol_bars, when)
    if bar is None:
        return base
    planned = _decimal(decision.entry)
    stop = _decimal(decision.stop)
    fill = _entry_fill(bar.open, card.side, cost.slip_bps)
    unit = abs(planned - stop)
    chase = None if unit <= 0 else _chase(card.side, fill, planned, unit)
    return replace(
        base,
        planned_entry=planned,
        stop=stop,
        fill=fill,
        entry_ms=when,
        chase_r=chase,
        leverage=decision.leverage,
    )


def _not_entered(card: EvalCard, decision: Decision, config: _Config, *, no_entry: bool) -> TradeRecord:
    reasons = decision.reasons if no_entry else ("data_gap",)
    return replace(
        _identity(card, decision, config),
        status=STATUS_DATA_GAP,
        no_entry_bar=no_entry,
        reasons=reasons,
        opened=False,
        in_primary=False,
    )


def _end_of_data(card: EvalCard, decision: Decision, config: _Config) -> TradeRecord:
    """The grid open is at or after the coverage cutoff. The trade did not open."""
    return replace(
        _identity(card, decision, config),
        status=STATUS_CENSORED,
        censored=True,
        no_entry_bar=True,
        reasons=("end_of_data",),
        opened=False,
        in_primary=False,
    )


def _economics(
    card: EvalCard,
    decision: Decision,
    bars: tuple[_Px, ...],
    spot: Sequence[SpotBar],
    funding: Sequence[FundingRow],
    config: _Config,
    cost: Cost,
    data_end: int,
    pinned: bool = False,
) -> _Planned:
    base = _identity(card, decision, config)
    if card.side not in _SIDES:
        return _Planned(replace(base, status=STATUS_REJECTED), None, False)
    planned = _decimal(decision.entry)
    stop = _decimal(decision.stop)
    deadline = entry_deadline_ms(card.created_at_ms, config.latency_s)
    when = grid_open_at_or_after(deadline, config.interval_ms)
    if when >= data_end:
        # Pinned coverage can cancel here. An inferred end stays held.
        return _Planned(_end_of_data(card, decision, config), None, not pinned)
    entry = _bar_at(bars, when)
    if entry is None:
        return _Planned(
            _not_entered(card, decision, config, no_entry=False),
            _gap_observable(when, bars, data_end),
            True,
        )
    fill = _entry_fill(entry.open, card.side, cost.slip_bps)
    basis = _basis(spot, card.symbol, entry.open_time, entry.open)
    unit = abs(planned - stop)
    chase = None if unit <= 0 else _chase(card.side, fill, planned, unit)
    quoted = replace(
        base,
        planned_entry=planned,
        stop=stop,
        fill=fill,
        entry_ms=entry.open_time,
        chase_r=chase,
        basis=basis,
        leverage=decision.leverage,
    )
    if chase is not None and chase > config.chase_r:
        return _Planned(replace(quoted, missed_chase=True, status=STATUS_MISSED_CHASE), None, False)
    if not _protects(card.side, fill, stop):
        return _Planned(replace(quoted, invalid_entry=True, status=STATUS_INVALID_ENTRY), None, False)
    risk = fill - stop if card.side == "long" else stop - fill
    target = _effective(card.side, fill, risk, config.target_r)
    quoted = replace(quoted, effective_target=target, opened=True)
    entry_at = bars.index(entry)
    path = _walk(
        bars,
        entry_at,
        card.side,
        stop,
        target,
        entry.open_time + config.max_hold_ms,
        config.stop_first,
        config.interval_ms,
        data_end,
    )
    if path.kind == "gap":
        mfe, mae = _full_excursions(card.side, fill, risk, path.completed)
        record = replace(
            quoted,
            status=STATUS_DATA_GAP,
            reasons=("data_gap",),
            funding_unknown=_incomplete_funding(
                card.symbol, entry.open_time, path, funding, config, data_end
            ),
            mfe_r=mfe,
            mae_r=mae,
            reached=_reached(config.tp_levels, mfe),
        )
        # The missing open is not the release. Hold until the hole is proved.
        return _Planned(record, path.reveal_ms, True)
    if path.kind == "censored":
        mfe, mae = _full_excursions(card.side, fill, risk, path.completed)
        record = replace(
            quoted,
            status=STATUS_CENSORED,
            censored=True,
            funding_unknown=_incomplete_funding(
                card.symbol, entry.open_time, path, funding, config, data_end
            ),
            mfe_r=mfe,
            mae_r=mae,
            reached=_reached(config.tp_levels, mfe),
        )
        return _Planned(record, None, True)
    found = path.exit
    if found is None or path.exit_bar is None:
        raise SimError("bad_time")
    mfe, mae = _exit_excursions(card.side, fill, risk, path.prior, path.exit_bar, found.mode, found.raw)
    exit_fill = _exit_fill(found.raw, card.side, cost.slip_bps)
    gross = exit_fill - fill if card.side == "long" else fill - exit_fill
    fee_price = (cost.fee_bps / Decimal(BPS_PER_UNIT)) * (abs(fill) + abs(exit_fill))
    slip_price = abs(fill - entry.open) + abs(exit_fill - found.raw)
    funding_price, unknown = _funding_price(
        card.symbol,
        card.side,
        entry.open_time,
        found.exit_ms,
        fill,
        bars,
        funding,
        config,
    )
    net = gross - fee_price - funding_price
    record = replace(
        quoted,
        status=STATUS_TRADED,
        opened=True,
        in_primary=decision.accept,
        funding_unknown=unknown,
        exit_ms=found.exit_ms,
        exit_reason=found.reason,
        exit_raw=found.raw,
        exit_fill=exit_fill,
        r_net=net / risk,
        r_ex_funding=(gross - fee_price) / risk,
        fee_r=fee_price / risk,
        slip_r=slip_price / risk,
        funding_r=funding_price / risk,
        mfe_r=mfe,
        mae_r=mae,
        reached=_reached(config.tp_levels, mfe),
    )
    return _Planned(record, found.exit_ms, True)


def grid_open_at_or_after(deadline_ms: int, interval_ms: int) -> int:
    """First epoch-aligned ``SIM_TF`` open at or after ``deadline_ms``."""
    if type(deadline_ms) is not int or type(interval_ms) is not int:
        raise SimError("bad_time")
    if deadline_ms < 0 or interval_ms <= 0:
        raise SimError("bad_time")
    if deadline_ms % interval_ms == 0:
        return deadline_ms
    return deadline_ms + (interval_ms - deadline_ms % interval_ms)


def _gap_observable(hole_ms: int, bars: tuple[_Px, ...], data_end: int) -> int:
    """When a missing open is known. Never the missing open itself."""
    later = [bar.open_time for bar in bars if bar.open_time > hole_ms]
    if later:
        return min(later)
    return data_end


def _bar_at(bars: tuple[_Px, ...], open_time: int) -> _Px | None:
    for bar in bars:
        if bar.open_time == open_time:
            return bar
    return None


def _walk(
    bars: tuple[_Px, ...],
    entry_at: int,
    side: str,
    stop: Decimal,
    target: Decimal,
    hold_deadline: int,
    stop_first: bool,
    interval_ms: int,
    data_end: int,
) -> _Path:
    for index in range(entry_at, len(bars)):
        bar = bars[index]
        if index > entry_at:
            expected = bars[index - 1].open_time + interval_ms
            if bar.open_time != expected:
                return _Path(
                    "gap",
                    hole_ms=expected,
                    reveal_ms=bar.open_time,
                    completed=bars[entry_at:index],
                )
        if bar.open_time >= data_end:
            return _Path("censored", completed=bars[entry_at:index])
        opened = _open_exit(side, bar, stop, target, hold_deadline, index)
        if opened is not None:
            return _Path("exit", exit=opened, prior=bars[entry_at:index], exit_bar=bar)
        # The open is known. The wick and the high/low are not, until the close.
        if not known_at(bar.open_time, interval_ms, data_end):
            return _Path("censored", completed=bars[entry_at:index])
        wick = _wick_exit(side, bar, stop, target, stop_first, interval_ms, index)
        if wick is not None:
            return _Path("exit", exit=wick, prior=bars[entry_at:index], exit_bar=bar)
    if bars:
        next_open = bars[-1].open_time + interval_ms
        if next_open < data_end:
            return _Path("gap", hole_ms=next_open, reveal_ms=data_end, completed=bars[entry_at:])
    return _Path("censored", completed=bars[entry_at:])


def _open_exit(
    side: str,
    bar: _Px,
    stop: Decimal,
    target: Decimal,
    hold_deadline: int,
    index: int,
) -> _Exit | None:
    if _gapped(side, bar.open, stop):
        return _Exit("stop", bar.open, bar.open_time, index, "open")
    if _through_target(side, bar.open, target):
        return _Exit("target_gap", bar.open, bar.open_time, index, "open")
    if bar.open_time >= hold_deadline:
        return _Exit("time_stop", bar.open, bar.open_time, index, "open")
    return None


def _wick_exit(
    side: str,
    bar: _Px,
    stop: Decimal,
    target: Decimal,
    stop_first: bool,
    interval_ms: int,
    index: int,
) -> _Exit | None:
    hit_stop = _wick_stop(side, bar, stop)
    hit_target = _wick_target(side, bar, target)
    close_ms = bar.open_time + interval_ms
    if hit_stop and hit_target:
        if stop_first:
            return _Exit("stop", stop, close_ms, index, "stop")
        return _Exit("target", target, close_ms, index, "target")
    if hit_stop:
        return _Exit("stop", stop, close_ms, index, "stop")
    if hit_target:
        return _Exit("target", target, close_ms, index, "target")
    return None


def _through_target(side: str, open_px: Decimal, target: Decimal) -> bool:
    if side == "long":
        return open_px >= target
    return open_px <= target


def _wick_stop(side: str, bar: _Px, stop: Decimal) -> bool:
    if side == "long":
        return bar.low <= stop and bar.open > stop
    return bar.high >= stop and bar.open < stop


def _wick_target(side: str, bar: _Px, target: Decimal) -> bool:
    if side == "long":
        return bar.high >= target and bar.open < target
    return bar.low <= target and bar.open > target


def _observed_until(path: _Path, data_end: int) -> int:
    """Last instant the position was actually seen. Not the unobserved hole."""
    if path.kind == "gap":
        if path.hole_ms is None:
            raise SimError("bad_time")
        return path.hole_ms
    return data_end


def _funding_unknown(
    symbol: str,
    entry_ms: int,
    until_ms: int,
    funding: Sequence[FundingRow],
    config: _Config,
) -> bool:
    """True when an observed settlement has no fresh export row. No P&L."""
    if config.funding_mode == "off" or until_ms <= entry_ms:
        return False
    for payment in _payments(entry_ms, until_ms, config.funding_interval_ms):
        if _rate_at(funding, symbol, payment, config.funding_interval_ms) is None:
            return True
    return False


def _incomplete_funding(
    symbol: str,
    entry_ms: int,
    path: _Path,
    funding: Sequence[FundingRow],
    config: _Config,
    data_end: int,
) -> bool:
    return _funding_unknown(
        symbol,
        entry_ms,
        _observed_until(path, data_end),
        funding,
        config,
    )


def _funding_price(
    symbol: str,
    side: str,
    entry_ms: int,
    exit_ms: int,
    fill: Decimal,
    bars: tuple[_Px, ...],
    funding: Sequence[FundingRow],
    config: _Config,
) -> tuple[Decimal, bool]:
    if config.funding_mode == "off":
        return Decimal(0), False
    unknown = False
    cost = Decimal(0)
    for payment in _payments(entry_ms, exit_ms, config.funding_interval_ms):
        rate = _rate_at(funding, symbol, payment, config.funding_interval_ms)
        if rate is None:
            unknown = True
            continue
        mark = _mark(bars, payment, config.interval_ms, fill)
        cost += rate * mark if side == "long" else -(rate * mark)
    return cost, unknown


def _payments(entry_ms: int, exit_ms: int, interval_ms: int) -> tuple[int, ...]:
    if exit_ms <= entry_ms or interval_ms <= 0:
        return ()
    first = entry_ms // interval_ms + 1
    last = exit_ms // interval_ms
    if first > last:
        return ()
    return tuple(index * interval_ms for index in range(first, last + 1))


def _rate_at(rows: Sequence[FundingRow], symbol: str, payment: int, interval_ms: int) -> Decimal | None:
    """Latest rate with ``at_ms`` in ``(payment - interval, payment]``. No carry-forward."""
    start = payment - interval_ms
    chosen: FundingRow | None = None
    for row in rows:
        if row.symbol != symbol or row.at_ms <= start or row.at_ms > payment:
            continue
        if chosen is not None and row.at_ms == chosen.at_ms and row.rate != chosen.rate:
            raise SimError("funding_conflict")
        if chosen is None or row.at_ms > chosen.at_ms:
            chosen = row
    if chosen is None:
        return None
    return _decimal(chosen.rate)


def _mark(bars: Sequence[_Px], payment: int, interval_ms: int, fallback: Decimal) -> Decimal:
    known = [bar for bar in bars if known_at(bar.open_time, interval_ms, payment)]
    if not known:
        return fallback
    known.sort(key=lambda bar: bar.open_time)
    return known[-1].close


def _identity(card: EvalCard, decision: Decision, config: _Config) -> TradeRecord:
    flags = tuple((format(level.normalize(), "f"), False) for level in config.tp_levels)
    return TradeRecord(
        card_id=card.id,
        symbol=card.symbol,
        side=card.side,
        created_at_ms=card.created_at_ms,
        decision=decision,
        accepted=decision.accept,
        status=STATUS_REJECTED,
        reasons=decision.reasons,
        leverage=decision.leverage,
        reached=flags,
    )


def _config(settings: TraderSettings) -> _Config:
    if settings["EVAL_ENTRY_MODEL"] != "market_next_bar":
        raise SimError("native_entry")
    if settings["EVAL_EXIT_MODEL"] != "single_target":
        raise SimError("native_exit")
    interval = settings["SIM_TF"]
    latency = settings["SIM_DECISION_LATENCY_S"]
    hold = settings["SIM_MAX_HOLD_HOURS"]
    stop_first = settings["SIM_STOP_FIRST_AMBIGUOUS"]
    funding_mode = settings["SIM_FUNDING_MODE"]
    funding_hours = settings["SIM_FUNDING_INTERVAL_H"]
    sim_source = settings["EVAL_PRICE_SOURCE_SIM"]
    gate_source = settings["EVAL_PRICE_SOURCE_GATES"]
    if not isinstance(interval, str) or not isinstance(funding_mode, str):
        raise SimError("setting_type")
    if not isinstance(sim_source, str) or not isinstance(gate_source, str):
        raise SimError("setting_type")
    if type(latency) is not int or type(hold) is not int or type(stop_first) is not bool:
        raise SimError("setting_type")
    if type(funding_hours) is not int or funding_hours <= 0:
        raise SimError("setting_type")
    return _Config(
        interval=interval,
        interval_ms=require_interval(interval),
        latency_s=latency,
        target_r=_decimal_setting(settings, "TARGET_R"),
        tp_levels=_level_tuple(settings["TP_R_LEVELS"]),
        chase_r=_decimal_setting(settings, "AGENT_CHASE_R"),
        stop_first=stop_first,
        max_hold_ms=hold * SEC_PER_HOUR * MS_PER_S,
        funding_mode=funding_mode,
        sim_source=sim_source,
        gate_source=gate_source,
        funding_interval_ms=funding_hours * SEC_PER_HOUR * MS_PER_S,
    )


def _decimal_setting(settings: TraderSettings, key: str) -> Decimal:
    value = settings[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SimError("setting_type")
    number = Decimal(str(value))
    if not number.is_finite():
        raise SimError("setting_type")
    return number


def _level_tuple(value: object) -> tuple[Decimal, ...]:
    if not isinstance(value, tuple) or not value:
        raise SimError("setting_type")
    levels: list[Decimal] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise SimError("setting_type")
        number = Decimal(str(item))
        if not number.is_finite() or number <= 0:
            raise SimError("setting_type")
        levels.append(number)
    return tuple(levels)


def _cards(cards: Sequence[EvalCard]) -> tuple[EvalCard, ...]:
    rows = tuple(cards)
    for card in rows:
        if not isinstance(card, EvalCard):
            raise SimError("card_type")
    if len({card.id for card in rows}) != len(rows):
        raise SimError("duplicate_id")
    return tuple(sorted(rows, key=lambda card: (card.created_at_ms, card.id)))


def _groups(cards: tuple[EvalCard, ...]) -> tuple[tuple[int, tuple[EvalCard, ...]], ...]:
    groups: list[tuple[int, list[EvalCard]]] = []
    for card in cards:
        if not groups or groups[-1][0] != card.created_at_ms:
            groups.append((card.created_at_ms, [card]))
            continue
        groups[-1][1].append(card)
    return tuple((ts, tuple(rows)) for ts, rows in groups)


def _clip(
    bars: dict[str, tuple[_Px, ...]],
    interval_ms: int,
    explicit: int | None,
) -> tuple[dict[str, tuple[_Px, ...]], dict[str, int]]:
    """Drop opens at or after the cutoff. The cutoff is exclusive."""
    if explicit is not None and (type(explicit) is not int or explicit < 0):
        raise SimError("bad_time")
    clipped: dict[str, tuple[_Px, ...]] = {}
    ends: dict[str, int] = {}
    for symbol in sorted(bars):
        rows = bars[symbol]
        if explicit is not None:
            end = explicit
        elif rows:
            end = rows[-1].open_time + interval_ms
        else:
            end = 0
        ends[symbol] = end
        clipped[symbol] = tuple(bar for bar in rows if bar.open_time < end)
    return clipped, ends


def _end_of(ends: dict[str, int], symbol: str, explicit: int | None) -> int:
    if symbol in ends:
        return ends[symbol]
    if explicit is not None:
        return explicit
    return 0


def _perp(bars: Sequence[SimBar], config: _Config) -> dict[str, tuple[_Px, ...]]:
    grouped: dict[str, list[_Px]] = {}
    seen: dict[tuple[str, int], _Px] = {}
    ordered = sorted(
        bars, key=lambda bar: (bar.symbol, bar.open_time, bar.open, bar.high, bar.low, bar.close)
    )
    for bar in ordered:
        if not isinstance(bar, SimBar):
            raise SimError("bar_type")
        if bar.interval != config.interval:
            raise SimError("interval")
        if bar.source != config.sim_source:
            raise SimError("price_source")
        px = _px(bar)
        _require_grid(px.open_time, config.interval_ms)
        key = (bar.symbol, bar.open_time)
        prior = seen.get(key)
        if prior is not None and prior != px:
            raise SimError("duplicate_bar")
        if prior is not None:
            continue
        seen[key] = px
        grouped.setdefault(bar.symbol, []).append(px)
    return {symbol: tuple(rows) for symbol, rows in grouped.items()}


def _px(bar: SimBar) -> _Px:
    opened = _decimal(bar.open)
    high = _decimal(bar.high)
    low = _decimal(bar.low)
    closed = _decimal(bar.close)
    if min(opened, high, low, closed) <= 0:
        raise SimError("bad_price")
    if high < low or high < opened or high < closed or low > opened or low > closed:
        raise SimError("bad_ohlc")
    if type(bar.open_time) is not int or bar.open_time < 0:
        raise SimError("bad_time")
    return _Px(bar.open_time, opened, high, low, closed)


def _require_grid(open_time: int, interval_ms: int) -> None:
    """The history loader's epoch grid. Off-grid opens are not a hole."""
    if expected_opens(open_time, open_time + interval_ms, interval_ms) != (open_time,):
        raise SimError("misaligned_open")


def _funds(rows: Sequence[FundingRow]) -> tuple[FundingRow, ...]:
    for row in rows:
        if not isinstance(row, FundingRow):
            raise SimError("funding_type")
        _decimal(row.rate)
    return tuple(sorted(rows, key=lambda row: (row.symbol, row.at_ms, row.rate)))


def _decimal(value: str) -> Decimal:
    if not isinstance(value, str) or _NUMBER.fullmatch(value) is None:
        raise SimError("bad_price")
    number = Decimal(value)
    if not number.is_finite():
        raise SimError("bad_price")
    return number


def _entry_fill(open_px: Decimal, side: str, slip_bps: Decimal) -> Decimal:
    rate = slip_bps / Decimal(BPS_PER_UNIT)
    if side == "long":
        return open_px * (Decimal(1) + rate)
    return open_px * (Decimal(1) - rate)


def _exit_fill(raw: Decimal, side: str, slip_bps: Decimal) -> Decimal:
    rate = slip_bps / Decimal(BPS_PER_UNIT)
    if side == "long":
        return raw * (Decimal(1) - rate)
    return raw * (Decimal(1) + rate)


def _chase(side: str, fill: Decimal, planned: Decimal, unit: Decimal) -> Decimal:
    if side == "long":
        return (fill - planned) / unit
    return (planned - fill) / unit


def _protects(side: str, fill: Decimal, stop: Decimal) -> bool:
    if side == "long":
        return stop < fill
    return stop > fill


def _gapped(side: str, open_px: Decimal, stop: Decimal) -> bool:
    if side == "long":
        return open_px <= stop
    return open_px >= stop


def _effective(side: str, fill: Decimal, risk: Decimal, target_r: Decimal) -> Decimal:
    if side == "long":
        return fill + target_r * risk
    return fill - target_r * risk


def _exit_excursions(
    side: str,
    fill: Decimal,
    risk: Decimal,
    prior: Sequence[_Px],
    exit_bar: _Px,
    mode: str,
    raw: Decimal,
) -> tuple[Decimal, Decimal]:
    favorable: list[Decimal] = []
    adverse: list[Decimal] = []
    for bar in prior:
        if side == "long":
            favorable.append(bar.high)
            adverse.append(bar.low)
        else:
            favorable.append(bar.low)
            adverse.append(bar.high)
    favorable.append(exit_bar.open)
    adverse.append(exit_bar.open)
    if mode == "stop":
        adverse.append(raw)
    elif mode == "target":
        favorable.append(raw)
    return _range_r(side, fill, risk, favorable, adverse)


def _full_excursions(
    side: str,
    fill: Decimal,
    risk: Decimal,
    window: Sequence[_Px],
) -> tuple[Decimal, Decimal]:
    if side == "long":
        favorable = [bar.high for bar in window]
        adverse = [bar.low for bar in window]
    else:
        favorable = [bar.low for bar in window]
        adverse = [bar.high for bar in window]
    return _range_r(side, fill, risk, favorable, adverse)


def _range_r(
    side: str,
    fill: Decimal,
    risk: Decimal,
    favorable: Sequence[Decimal],
    adverse: Sequence[Decimal],
) -> tuple[Decimal, Decimal]:
    if not favorable or not adverse:
        return Decimal(0), Decimal(0)
    if side == "long":
        mfe = max(Decimal(0), max(favorable) - fill) / risk
        mae = max(Decimal(0), fill - min(adverse)) / risk
    else:
        mfe = max(Decimal(0), fill - min(favorable)) / risk
        mae = max(Decimal(0), max(adverse) - fill) / risk
    return mfe, mae


def _reached(levels: tuple[Decimal, ...], mfe: Decimal) -> tuple[tuple[str, bool], ...]:
    return tuple((format(level.normalize(), "f"), mfe >= level) for level in levels)


def _basis(
    spot: Sequence[SpotBar],
    symbol: str,
    known_by_ms: int,
    perp_open: Decimal,
) -> Decimal | None:
    """Diagnostic. Spot bars closed by the entry open, never a decision input."""
    view = point_in_time(spot, decision_ts=known_by_ms)
    rows = [bar for bar in view.bars if bar.symbol == symbol]
    if not rows:
        return None

    def _key(bar: SpotBar) -> tuple[int, int]:
        return (bar.open_time + require_interval(bar.interval), bar.open_time)

    latest = max(rows, key=_key)
    spot_close = _decimal(latest.close)
    return (perp_open - spot_close) / spot_close


def _ordered(rows: list[TradeRecord]) -> tuple[TradeRecord, ...]:
    rows.sort(key=lambda row: (row.created_at_ms, row.card_id))
    return tuple(rows)
