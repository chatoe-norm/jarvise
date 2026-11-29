"""Setup state machine: NO_SETUP, WATCH, ARMED, TRIGGERED, INVALIDATED.

A long uses support, pullback, or retest. A short uses resistance, pullback,
or retest. ``ARMED`` means the location close is inside the zone or within
``ARM_ATR`` on the approach side. ``TRIGGERED`` requires that proximity plus
a rejection wick on ``TRG_TF`` inside the last ``TRG_RECLAIM_BARS``, with the
latest close still through the zone midpoint. ``INV_TF`` closes through the
zone invalidate first. A missing, incomplete, stale, or empty invalidation
series is not treated as "still valid": a setup that would otherwise
trigger stays unarmed for entry (``invalidation_unverified``).

``apply_chase`` refuses a fresh entry once price has already moved
``AGENT_CHASE_R`` from the plan entry toward the target. The score is a
quality label against ``SCORE_PASS``. It is not an admission gate.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from jarvise_trader.filter import FilteredBar
from jarvise_trader.read_settings import catalog_float, catalog_int, catalog_str, require_settings
from jarvise_trader.regime import TimeframeRegime, bar_close, bar_ohlc
from jarvise_trader.settings import TraderSettings
from jarvise_trader.snapshot import SeriesSnapshot
from jarvise_trader.zones import PriceZone, series_atr

_STATES = frozenset({"NO_SETUP", "WATCH", "ARMED", "TRIGGERED", "INVALIDATED"})
_KIND_RANK = {"retest": 0, "pullback": 1, "support": 2, "resistance": 2}


@dataclass(frozen=True, slots=True)
class SetupView:
    """One symbol's setup. ``fresh_entry`` is true only for a clean trigger."""

    symbol: str
    state: str
    side: str | None
    reason: str
    score: int
    passes_score: bool
    chase: bool
    fresh_entry: bool
    zone: PriceZone | None
    trigger_index: int | None

    def __post_init__(self) -> None:
        if self.state not in _STATES:
            raise ValueError("bad_state")
        if self.side is not None and self.side not in {"long", "short"}:
            raise ValueError("bad_side")
        if isinstance(self.score, bool) or not isinstance(self.score, int):
            raise TypeError("bad_score")
        if not 0 <= self.score <= 100:
            raise ValueError("bad_score")
        if not isinstance(self.passes_score, bool) or not isinstance(self.chase, bool):
            raise TypeError("bad_flag")
        if not isinstance(self.fresh_entry, bool):
            raise TypeError("bad_flag")
        if self.zone is not None and not isinstance(self.zone, PriceZone):
            raise TypeError("bad_zone")
        if self.trigger_index is not None and (
            isinstance(self.trigger_index, bool)
            or not isinstance(self.trigger_index, int)
            or self.trigger_index < 0
        ):
            raise ValueError("bad_index")


def entry_allowed(setup: SetupView) -> bool:
    """True when the guard may size a new entry from this setup."""
    if not isinstance(setup, SetupView):
        raise TypeError("setup_type")
    return setup.state == "TRIGGERED" and setup.fresh_entry and not setup.chase


def choose_zone(zones: Sequence[PriceZone], side: str, close: float | None) -> PriceZone | None:
    """Prefer retest, then pullback, then the nearest support or resistance."""
    if side == "long":
        allowed = {"retest", "pullback", "support"}
    elif side == "short":
        allowed = {"retest", "pullback", "resistance"}
    else:
        return None
    ranked = [zone for zone in zones if isinstance(zone, PriceZone) and zone.kind in allowed]
    if not ranked:
        return None

    def sort_key(zone: PriceZone) -> tuple[int, float, float, str]:
        distance = 0.0 if close is None else _distance(close, zone)
        return (_KIND_RANK[zone.kind], distance, zone.low, zone.timeframe)

    ranked.sort(key=sort_key)
    return ranked[0]


def evaluate_setup(
    *,
    symbol: str,
    bias: str,
    zones: Sequence[PriceZone],
    higher: SeriesSnapshot | None,
    trigger: SeriesSnapshot | None,
    invalidation: SeriesSnapshot | None,
    regimes: Sequence[TimeframeRegime],
    settings: TraderSettings,
) -> SetupView:
    """Return the setup for one symbol. Chase is applied separately."""
    require_settings(settings)
    side = "long" if bias == "TREND_UP" else "short" if bias == "TREND_DOWN" else None
    if side is None:
        return _view(symbol, "NO_SETUP", None, "no_bias", 0, False, None, None)
    close = _location_close(trigger, higher, settings)
    zone = choose_zone(zones, side, close)
    if zone is None:
        return _view(symbol, "NO_SETUP", side, "no_zone", 0, False, None, None)
    if close is None:
        return _view(symbol, "NO_SETUP", side, "no_price", 0, False, zone, None)
    invalidation_status = _invalidation_status(invalidation, zone, side, settings)
    if invalidation_status == "invalidated":
        return _view(symbol, "INVALIDATED", side, "invalidation", 0, False, zone, None)
    atr = series_atr(higher)
    inside = zone.low <= close <= zone.high
    if atr is None and not inside:
        return _view(symbol, "NO_SETUP", side, "no_atr", 0, False, zone, None)
    if atr is None:
        proximity, broken = True, False
    else:
        proximity, broken = _proximity(close, zone, side, atr, settings)
    triggered, index = _triggered(trigger, zone, side, settings)
    if broken:
        state, reason, fresh, trigger_index = "INVALIDATED", "through_zone", False, None
    elif triggered and proximity and invalidation_status != "clear":
        state, reason, fresh, trigger_index = "ARMED", "invalidation_unverified", False, None
    elif triggered and proximity:
        state, reason, fresh, trigger_index = "TRIGGERED", "trigger", True, index
    elif proximity:
        state, reason, fresh, trigger_index = "ARMED", "in_zone", False, None
    else:
        state, reason, fresh, trigger_index = "WATCH", "waiting", False, None
    score = 0 if state == "INVALIDATED" else _score(state, side, regimes)
    passes = score >= catalog_int(settings, "SCORE_PASS")
    return _view(symbol, state, side, reason, score, passes, zone, trigger_index, fresh=fresh)


def apply_chase(
    setup: SetupView,
    *,
    entry: float,
    stop: float,
    mark: float,
    settings: TraderSettings,
) -> SetupView:
    """Invalidate a fresh entry that has already run ``AGENT_CHASE_R``."""
    require_settings(settings)
    if not isinstance(setup, SetupView):
        raise TypeError("setup_type")
    if setup.state not in {"TRIGGERED", "ARMED"} or setup.side is None:
        return setup
    if not _positive(entry) or not _positive(stop) or not _positive(mark):
        return setup
    distance = abs(entry - stop)
    if distance <= 0:
        return setup
    moved = (mark - entry) / distance if setup.side == "long" else (entry - mark) / distance
    if moved < catalog_float(settings, "AGENT_CHASE_R"):
        return setup
    return SetupView(
        symbol=setup.symbol,
        state="INVALIDATED",
        side=setup.side,
        reason="chase",
        score=0,
        passes_score=False,
        chase=True,
        fresh_entry=False,
        zone=setup.zone,
        trigger_index=setup.trigger_index,
    )


def _view(
    symbol: str,
    state: str,
    side: str | None,
    reason: str,
    score: int,
    passes: bool,
    zone: PriceZone | None,
    trigger_index: int | None,
    *,
    fresh: bool = False,
) -> SetupView:
    return SetupView(
        symbol=symbol,
        state=state,
        side=side,
        reason=reason,
        score=score,
        passes_score=passes,
        chase=False,
        fresh_entry=fresh,
        zone=zone,
        trigger_index=trigger_index,
    )


def _positive(value: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _location_close(
    trigger: SeriesSnapshot | None,
    higher: SeriesSnapshot | None,
    settings: TraderSettings,
) -> float | None:
    trg = catalog_str(settings, "TRG_TF")
    if (
        trigger is not None
        and trigger.interval == trg
        and trigger.complete
        and not trigger.stale
        and trigger.bars
    ):
        return bar_close(trigger.bars[-1])
    if higher is not None and higher.bars:
        return bar_close(higher.bars[-1])
    return None


def _proximity(
    close: float,
    zone: PriceZone,
    side: str,
    atr: float,
    settings: TraderSettings,
) -> tuple[bool, bool]:
    """Return ``(near enough to arm, broken through the zone)``."""
    if side == "long" and close < zone.low:
        return False, True
    if side == "short" and close > zone.high:
        return False, True
    if zone.low <= close <= zone.high:
        return True, False
    near = _distance(close, zone) <= catalog_float(settings, "ARM_ATR") * atr
    return near, False


def _distance(price: float, zone: PriceZone) -> float:
    if zone.low <= price <= zone.high:
        return 0.0
    if price > zone.high:
        return price - zone.high
    return zone.low - price


def _invalidation_status(
    series: SeriesSnapshot | None,
    zone: PriceZone,
    side: str,
    settings: TraderSettings,
) -> str:
    """``invalidated``, ``clear``, or ``unknown``.

    Unknown means the invalidation frame cannot be read. Callers must not
    turn that into a fresh trigger.
    """
    interval = catalog_str(settings, "INV_TF")
    if series is None or series.interval != interval or not series.complete or series.stale:
        return "unknown"
    if not series.bars:
        return "unknown"
    close = bar_close(series.bars[-1])
    if close is None:
        return "unknown"
    if side == "long" and close < zone.low:
        return "invalidated"
    if side == "short" and close > zone.high:
        return "invalidated"
    return "clear"


def _triggered(
    series: SeriesSnapshot | None,
    zone: PriceZone,
    side: str,
    settings: TraderSettings,
) -> tuple[bool, int | None]:
    interval = catalog_str(settings, "TRG_TF")
    if series is None or series.interval != interval or not series.complete or series.stale:
        return False, None
    if not series.bars:
        return False, None
    wick_pct = catalog_int(settings, "TRG_WICK_PCT")
    window = catalog_int(settings, "TRG_RECLAIM_BARS")
    start = max(0, len(series.bars) - window)
    found: int | None = None
    for index in range(start, len(series.bars)):
        if _rejection(series.bars[index], zone, side, wick_pct):
            found = index
    if found is None:
        return False, None
    last = bar_close(series.bars[-1])
    assert last is not None
    mid = (zone.low + zone.high) / 2
    if side == "long" and last < mid:
        return False, None
    if side == "short" and last > mid:
        return False, None
    return True, found


def _rejection(bar: object, zone: PriceZone, side: str, wick_pct: int) -> bool:
    if not isinstance(bar, FilteredBar):
        return False
    ohlc = bar_ohlc(bar)
    if ohlc is None:
        return False
    open_, high, low, close = ohlc
    span = high - low
    if span <= 0:
        return False
    mid = (zone.low + zone.high) / 2
    if side == "long":
        wick = min(open_, close) - low
        touches = low <= zone.high and high >= zone.low
        reclaim = close >= mid and close >= open_
    else:
        wick = high - max(open_, close)
        touches = high >= zone.low and low <= zone.high
        reclaim = close <= mid and close <= open_
    return touches and reclaim and wick / span * 100 >= wick_pct


def _score(state: str, side: str, regimes: Sequence[TimeframeRegime]) -> int:
    by_tf = {item.interval: item for item in regimes if isinstance(item, TimeframeRegime)}
    score = 0

    def agrees(interval: str) -> bool:
        item = by_tf.get(interval)
        if item is None:
            return False
        if side == "long":
            return item.direction == "TREND_UP"
        return item.direction == "TREND_DOWN"

    if agrees("4h"):
        score += 40
    if agrees("1d"):
        score += 20
    if agrees("1h"):
        score += 15
    score += {"TRIGGERED": 15, "ARMED": 10, "WATCH": 5}.get(state, 0)
    four = by_tf.get("4h")
    if agrees("4h") and four is not None and not four.high_vol:
        score += 10
    return min(score, 100)
