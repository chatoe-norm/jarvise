"""Pure arm adapters for the offline simulator.

``decide_a`` and ``decide_b`` are functions of a point-in-time view, one card,
the prior card, and a read-only book snapshot. They do not keep caches, read
the clock, or read the process environment. C0 is the E3 seam: this module
does not decide it.

``PointInTime`` keeps only bars whose close instant is at or before
``decision_ts`` (``open_time + interval <= decision_ts``), the same predicate
as ``history.known_at`` and, for a 4h bar, ``coin_trend_gates.closed_before``.

Arm A accepts a card in ``EVAL_CARD_KINDS`` and ``EVAL_COHORT`` and prices the
card's own entry, stop, and leverage. The gate verdict is attached and is not
a filter. Arm B accepts only when ``evaluate_cards`` passes, and the stop and
leverage it returns are the gated ones. Mutex opens are the snapshot's opens
that are still live at ``decision_ts`` (an exit at that instant is already
settled). A caller-supplied prior score is ignored: the adapter scores the
prior on this view, cut at the prior card's timestamp.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from functools import wraps

from jarvise_trader.coin_trend_gates import (
    INSUFFICIENT,
    GateVerdict,
    OhlcBars,
    TrendCard,
    bar_limit,
    closed_before,
    evaluate_cards,
    gate_config,
)
from jarvise_trader.eval.cards import EvalCard, SpotBar, format_stored_number
from jarvise_trader.eval.history import known_at
from jarvise_trader.settings import TraderSettings
from jarvise_trader.sources import require_interval

# Gate series for baseline v1. ``evaluate_cards`` reads 4h bars.
_GATE_INTERVAL = "4h"
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
# Structural precision for arm quotients and canonical score text. Not a threshold.
SIM_DECIMAL_PREC = 28
SIM_CONTEXT = Context(prec=SIM_DECIMAL_PREC, rounding=ROUND_HALF_EVEN)


def _fixed_decimal(fn):  # type: ignore[no-untyped-def]
    @wraps(fn)
    def wrapped(*args, **kwargs):  # type: ignore[no-untyped-def]
        with localcontext(SIM_CONTEXT):
            return fn(*args, **kwargs)

    return wrapped


class SimError(ValueError):
    """Fail closed. The message is a code."""


@dataclass(frozen=True, slots=True)
class PointInTime:
    """Spot bars already closed at ``decision_ts``. Outcome rows are absent.

    Direct construction rejects a bar that is still open at ``decision_ts``.
    The factory filters first; ``__post_init__`` applies the same predicate.
    """

    decision_ts: int
    bars: tuple[SpotBar, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.bars, tuple):
            if isinstance(self.bars, (str, bytes)) or not isinstance(self.bars, Sequence):
                raise SimError("bar_type")
            object.__setattr__(self, "bars", tuple(self.bars))
        _require_closed(self.decision_ts, self.bars)


@dataclass(frozen=True, slots=True)
class ArmBookView:
    """Read-only opens at ``decision_ts``: symbol, side, card id, exit time.

    Exit time is ``None`` while the slot is still held. ``decision_ts`` is the
    instant this snapshot was taken and must equal the card being decided.
    """

    opens: tuple[tuple[str, str, str, int | None], ...]
    decision_ts: int


@dataclass(frozen=True, slots=True)
class GateView:
    """Gate verdict in canonical text so two runs compare equal."""

    passed: bool
    codes: tuple[str, ...]
    score: str
    gated_stop: str
    gated_leverage: int


@dataclass(frozen=True, slots=True)
class Decision:
    """One arm's accept or reject. ``stop`` and ``leverage`` are what a fill would use."""

    card_id: str
    accept: bool
    reasons: tuple[str, ...]
    entry: str
    stop: str
    planned_target: str
    leverage: int
    gate: GateView | None


@dataclass(frozen=True, slots=True)
class ArmInput:
    """One card and its prior. ``prior_score`` is ignored and derived inside."""

    view: PointInTime
    card: EvalCard
    prior: EvalCard | None
    prior_score: float | None = None


def _require_closed(decision_ts: int, bars: Sequence[SpotBar]) -> None:
    """Reject a future bar. Consumers call this again even after construction."""
    if type(decision_ts) is not int or decision_ts < 0:
        raise SimError("bad_time")
    for bar in bars:
        if not isinstance(bar, SpotBar):
            raise SimError("bar_type")
        if type(bar.open_time) is not int:
            raise SimError("bad_time")
        step = require_interval(bar.interval)
        if not known_at(bar.open_time, step, decision_ts):
            raise SimError("future_bar")


def point_in_time(bars: Sequence[SpotBar], *, decision_ts: int) -> PointInTime:
    """Drop bars that are still forming at ``decision_ts`` and any later bar."""
    if type(decision_ts) is not int or decision_ts < 0:
        raise SimError("bad_time")
    kept: list[SpotBar] = []
    for bar in bars:
        if not isinstance(bar, SpotBar):
            raise SimError("bar_type")
        if type(bar.open_time) is not int:
            raise SimError("bad_time")
        step = require_interval(bar.interval)
        if known_at(bar.open_time, step, decision_ts):
            kept.append(bar)
    kept.sort(key=lambda bar: (bar.symbol, bar.interval, bar.open_time))
    return PointInTime(decision_ts=decision_ts, bars=_dedupe_spot(kept))


@_fixed_decimal
def decide_a(
    view: PointInTime,
    card: EvalCard,
    prior: EvalCard | None,
    book: ArmBookView,
    *,
    settings: TraderSettings,
    prior_score: float | None = None,
) -> Decision:
    """Accept the card's own plan. The attached verdict does not filter.

    ``prior_score`` is not an input. The adapter derives it from ``view``.
    """
    del prior_score
    decided = decide_a_batch((ArmInput(view, card, prior),), book, settings=settings)
    return decided[0]


@_fixed_decimal
def decide_b(
    view: PointInTime,
    card: EvalCard,
    prior: EvalCard | None,
    book: ArmBookView,
    *,
    settings: TraderSettings,
    prior_score: float | None = None,
) -> Decision:
    """Accept only a passing gate. Stop and leverage are the gated values.

    ``prior_score`` is not an input. The adapter derives it from ``view``.
    """
    del prior_score
    decided = decide_b_batch((ArmInput(view, card, prior),), book, settings=settings)
    return decided[0]


@_fixed_decimal
def decide_a_batch(
    items: Sequence[ArmInput],
    book: ArmBookView,
    *,
    settings: TraderSettings,
) -> tuple[Decision, ...]:
    """Arm A in input order. Same-timestamp mutex is visible on ``gate`` only."""
    return tuple(_from_row(item.card, row, gated=False) for item, row in _rows(items, book, settings))


@_fixed_decimal
def decide_b_batch(
    items: Sequence[ArmInput],
    book: ArmBookView,
    *,
    settings: TraderSettings,
) -> tuple[Decision, ...]:
    """Arm B in input order. One ``evaluate_cards`` call, so mutex sees the batch."""
    return tuple(_from_row(item.card, row, gated=True) for item, row in _rows(items, book, settings))


def _from_row(card: EvalCard, row: GateVerdict | str, *, gated: bool) -> Decision:
    if isinstance(row, str):
        return Decision(card.id, False, (row,), card.entry, card.stop, card.target, card.leverage, None)
    accept = row.passed if gated else card.side in {"long", "short"}
    gate = _gate_view(row)
    extra = ("confidence_unknown",) if card.confidence == "confidence_unknown" else ()
    reasons = extra if accept else row.codes + extra
    stop = gate.gated_stop if gated else card.stop
    leverage = gate.gated_leverage if gated else card.leverage
    return Decision(card.id, accept, reasons, card.entry, stop, card.target, leverage, gate)


def _rows(
    items: Sequence[ArmInput],
    book: ArmBookView,
    settings: TraderSettings,
) -> tuple[tuple[ArmInput, GateVerdict | str], ...]:
    kinds = _kinds(settings)
    cohort = _cohort(settings)
    if type(book) is not ArmBookView:
        raise SimError("bad_book")
    prepared: list[TrendCard | str] = []
    for item in items:
        if not isinstance(item.view, PointInTime) or not isinstance(item.card, EvalCard):
            raise SimError("bad_view")
        _require_closed(item.view.decision_ts, item.view.bars)
        _bind(item, book)
        if item.card.kind not in kinds:
            prepared.append("kind")
            continue
        if item.card.cohort != cohort:
            prepared.append("cohort")
            continue
        prepared.append(_trend(item, settings))
    trends = [row for row in prepared if isinstance(row, TrendCard)]
    verdicts = evaluate_cards(trends, settings, _opens(book)) if trends else ()
    cursor = 0
    paired: list[tuple[ArmInput, GateVerdict | str]] = []
    for item, row in zip(items, prepared, strict=True):
        if isinstance(row, str):
            paired.append((item, row))
            continue
        paired.append((item, verdicts[cursor]))
        cursor += 1
    return tuple(paired)


def _kinds(settings: TraderSettings) -> tuple[str, ...]:
    value = settings["EVAL_CARD_KINDS"]
    if not isinstance(value, tuple) or not value or any(not isinstance(item, str) for item in value):
        raise SimError("setting_type")
    return value


def _cohort(settings: TraderSettings) -> str:
    value = settings["EVAL_COHORT"]
    if not isinstance(value, str) or value == "":
        raise SimError("setting_type")
    return value


def _opens(book: ArmBookView) -> tuple[tuple[str, str], ...]:
    """Rows still open at the snapshot. ``exit_ms <= decision_ts`` is settled."""
    live: list[tuple[str, str]] = []
    for symbol, side, _card_id, exit_ms in book.opens:
        if exit_ms is not None and type(exit_ms) is not int:
            raise SimError("bad_time")
        if exit_ms is not None and exit_ms <= book.decision_ts:
            continue
        live.append((symbol, side))
    return tuple(live)


def _exact_ms(value: object) -> None:
    """Reject bool and float, including values that compare equal to an int."""
    if type(value) is not int:
        raise SimError("bad_time")


def _bind(item: ArmInput, book: ArmBookView) -> None:
    """The view, the book, and the prior are all as of this card's own timestamp."""
    _exact_ms(item.card.created_at_ms)
    _exact_ms(item.card.expires_at_ms)
    _exact_ms(item.view.decision_ts)
    if item.view.decision_ts != item.card.created_at_ms:
        raise SimError("decision_ts")
    if type(book.decision_ts) is not int or book.decision_ts != item.card.created_at_ms:
        raise SimError("book_ts")
    for bar in item.view.bars:
        _exact_ms(bar.open_time)
    prior = item.prior
    if prior is None:
        return
    if not isinstance(prior, EvalCard):
        raise SimError("prior_card")
    if prior.symbol != item.card.symbol or prior.side != item.card.side:
        raise SimError("prior_card")
    _exact_ms(prior.created_at_ms)
    _exact_ms(prior.expires_at_ms)
    if prior.created_at_ms >= item.card.created_at_ms:
        raise SimError("prior_card")


@_fixed_decimal
def score_prior(view: PointInTime, prior: EvalCard, settings: TraderSettings) -> float | None:
    """Score ``prior`` on the current card's window, cut at the prior's time.

    Production tails the closed 4h series to ``bar_limit`` at the current
    decision, then drops bars that were still open at the prior card. An
    empty cut, ``insufficient_bars``, or a missing ADX is a missing score.
    The prior is not scored on the window it had when it was issued.
    """
    window = _four_h(view, prior.symbol, settings)
    sliced = closed_before(window, prior.created_at_ms)
    if not sliced.close:
        return None
    verdict = evaluate_cards(
        (
            TrendCard(
                symbol=prior.symbol,
                side=prior.side,
                entry=_as_float(prior.entry),
                stop=_as_float(prior.stop),
                leverage=prior.leverage,
                confidence=0.0,
                bars=sliced,
            ),
        ),
        settings,
        (),
    )[0]
    if INSUFFICIENT in verdict.codes or verdict.adx is None:
        return None
    return float(verdict.score)


def _trend(item: ArmInput, settings: TraderSettings) -> TrendCard:
    card = item.card
    prior = item.prior
    prior_score = None if prior is None else score_prior(item.view, prior, settings)
    return TrendCard(
        symbol=card.symbol,
        side=card.side,
        entry=_as_float(card.entry),
        stop=_as_float(card.stop),
        leverage=card.leverage,
        confidence=_confidence(card.confidence),
        bars=_four_h(item.view, card.symbol, settings),
        prior_stop=None if prior is None else _as_float(prior.stop),
        prior_leverage=None if prior is None else prior.leverage,
        prior_score=prior_score,
    )


def _four_h(view: PointInTime, symbol: str, settings: TraderSettings) -> OhlcBars:
    """The last ``bar_limit`` closed 4h bars, the same tail ``gate_ohlc`` keeps."""
    rows = [bar for bar in view.bars if bar.symbol == symbol and bar.interval == _GATE_INTERVAL]
    rows.sort(key=lambda bar: bar.open_time)
    limit = bar_limit(gate_config(settings))
    if len(rows) > limit:
        rows = rows[-limit:]
    if not rows:
        return OhlcBars((), (), (), ())
    return OhlcBars(
        high=tuple(_as_float(bar.high) for bar in rows),
        low=tuple(_as_float(bar.low) for bar in rows),
        close=tuple(_as_float(bar.close) for bar in rows),
        open_ms=tuple(bar.open_time for bar in rows),
    )


def _confidence(value: str) -> float:
    if value == "confidence_unknown":
        return 0.0
    return _as_float(value)


def _as_float(value: str) -> float:
    return float(_decimal(value))


def _gate_view(verdict: GateVerdict) -> GateView:
    return GateView(
        passed=verdict.passed,
        codes=verdict.codes,
        score=format_stored_number(verdict.score),
        gated_stop=format_stored_number(verdict.gated_stop),
        gated_leverage=verdict.gated_leverage,
    )


def _dedupe_spot(bars: Sequence[SpotBar]) -> tuple[SpotBar, ...]:
    seen: dict[tuple[str, str, int], SpotBar] = {}
    for bar in bars:
        _check_spot(bar)
        key = (bar.symbol, bar.interval, bar.open_time)
        prior = seen.get(key)
        if prior is None:
            seen[key] = bar
            continue
        if (prior.open, prior.high, prior.low, prior.close) != (bar.open, bar.high, bar.low, bar.close):
            raise SimError("duplicate_bar")
    ordered = sorted(seen.values(), key=lambda bar: (bar.symbol, bar.interval, bar.open_time))
    return tuple(ordered)


def _decimal(value: str) -> Decimal:
    if not isinstance(value, str) or _NUMBER.fullmatch(value) is None:
        raise SimError("bad_price")
    number = Decimal(value)
    if not number.is_finite():
        raise SimError("bad_price")
    return number


def _check_spot(bar: SpotBar) -> None:
    opened = _decimal(bar.open)
    high = _decimal(bar.high)
    low = _decimal(bar.low)
    closed = _decimal(bar.close)
    if any(price <= 0 for price in (opened, high, low, closed)):
        raise SimError("bad_price")
    if high < low or high < opened or high < closed or low > opened or low > closed:
        raise SimError("bad_ohlc")
