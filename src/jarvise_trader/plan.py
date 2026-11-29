"""Trade plan: entry band, stop, fee-aware targets.

``atr4h`` (the catalog default) sets the stop ``ATR_STOP_MULT`` times the
stored 4h ATR from the zone midpoint. ``structure`` uses the last 4h swing
plus ``STOP_BUFFER_ATR1H`` on the stored 1h ATR, and never wider than
``MAX_STOP_ATR1H``. The S1 catalog enum lists ``atr4h`` only, so a normal
``load_trader_settings`` call stays on ``atr4h``. ``structure`` runs when the
setting value is that token or ``stop_model="structure"`` is passed.

Gross R is stop distance. Net R removes both-side
``ASSIST_FEE_BPS_PER_SIDE`` from the reward and adds those fees to the risk.
``TP1_CLOSE_PCT`` is a suggested partial on the first ``TP_R_LEVELS`` target,
not an order. A plan whose fees exceed ``FEE_MAX_R_PCT`` of gross R is marked
``fee_blocks_size`` and is not a sizeable risk figure.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from jarvise_trader.read_settings import (
    catalog_float,
    catalog_floats,
    catalog_int,
    catalog_str,
    require_settings,
)
from jarvise_trader.regime import bar_ohlc
from jarvise_trader.settings import TraderSettings
from jarvise_trader.snapshot import SeriesSnapshot
from jarvise_trader.sources import SourceError, pivot_n_for
from jarvise_trader.structure import describe_structure, swing_pivots
from jarvise_trader.zones import PriceZone, series_atr

_MODELS = frozenset({"atr4h", "structure"})


@dataclass(frozen=True, slots=True)
class TargetLevel:
    """One R multiple. ``partial_pct`` is set only on the first target."""

    r_multiple: float
    price: float
    net_r: float
    partial_pct: int | None


@dataclass(frozen=True, slots=True)
class TradePlan:
    """Deterministic levels. Prices are floats from the snapshot ATR and zone."""

    symbol: str
    side: str
    entry: float
    entry_low: float
    entry_high: float
    stop: float
    stop_model: str
    stop_distance: float
    targets: tuple[TargetLevel, ...]
    target_r: float
    rr_net: float
    fee_share_pct: float
    fee_blocks_size: bool
    tp1_close_pct: int
    blocking_prices: tuple[float, ...]
    atr_4h: float
    atr_1h: float | None


def fee_rate_for(settings: TraderSettings) -> float:
    """Fraction charged on each side. 6 bps is 0.0006."""
    return catalog_int(settings, "ASSIST_FEE_BPS_PER_SIDE") / 10_000


def fee_share_pct(entry: float, stop: float, rate: float) -> float:
    """Fees at the stop as a percent of gross stop distance, per unit quantity."""
    distance = abs(entry - stop)
    if distance <= 0:
        return math.inf
    return rate * (entry + stop) / distance * 100


def unit_risk(entry: float, stop: float, rate: float) -> float:
    """USDT risk of one unit, including both-side fees if the stop fills."""
    return abs(entry - stop) + rate * (entry + stop)


def net_r(entry: float, stop: float, target: float, rate: float) -> float:
    """Fee-aware R of ``target`` measured against fee-inclusive stop risk."""
    gross_risk = abs(entry - stop)
    net_risk = gross_risk + rate * (entry + stop)
    if net_risk <= 0:
        return 0.0
    reward = abs(target - entry) - rate * (entry + target)
    return reward / net_risk


def build_trade_plan(
    *,
    symbol: str,
    side: str,
    zone: PriceZone,
    higher: SeriesSnapshot,
    lower: SeriesSnapshot | None,
    zones: Sequence[PriceZone],
    settings: TraderSettings,
    stop_model: str | None = None,
) -> TradePlan | None:
    """Build a plan, or return None when the stop or target is not a real price."""
    require_settings(settings)
    if side not in {"long", "short"}:
        raise ValueError("bad_side")
    if not isinstance(zone, PriceZone) or not isinstance(higher, SeriesSnapshot):
        raise TypeError("plan_input")
    model = _stop_model(settings, stop_model)
    atr4 = series_atr(higher)
    if atr4 is None:
        return None
    entry_low = min(zone.low, zone.high)
    entry_high = max(zone.low, zone.high)
    entry = (entry_low + entry_high) / 2
    atr1 = series_atr(lower)
    stop = _stop(side, entry, atr4, atr1, higher, settings, model)
    if stop is None or stop <= 0:
        return None
    distance = abs(entry - stop)
    rate = fee_rate_for(settings)
    share = fee_share_pct(entry, stop, rate)
    target_r = catalog_float(settings, "TARGET_R")
    rr_price = _target_price(side, entry, distance, target_r)
    if rr_price is None:
        return None
    levels = _targets(side, entry, stop, distance, rate, settings)
    if levels is None:
        return None
    blockers = _blockers(zones, side, entry, tuple(level.price for level in levels), atr4, settings)
    return TradePlan(
        symbol=symbol,
        side=side,
        entry=entry,
        entry_low=entry_low,
        entry_high=entry_high,
        stop=stop,
        stop_model=model,
        stop_distance=distance,
        targets=levels,
        target_r=target_r,
        rr_net=net_r(entry, stop, rr_price, rate),
        fee_share_pct=share,
        fee_blocks_size=share > catalog_float(settings, "FEE_MAX_R_PCT"),
        tp1_close_pct=catalog_int(settings, "TP1_CLOSE_PCT"),
        blocking_prices=blockers,
        atr_4h=atr4,
        atr_1h=atr1,
    )


def _stop_model(settings: TraderSettings, override: str | None) -> str:
    if override is not None:
        if override not in _MODELS:
            raise ValueError("bad_stop_model")
        return override
    name = catalog_str(settings, "STOP_MODEL")
    if name not in _MODELS:
        raise ValueError("bad_stop_model")
    return name


def _stop(
    side: str,
    entry: float,
    atr4: float,
    atr1: float | None,
    higher: SeriesSnapshot,
    settings: TraderSettings,
    model: str,
) -> float | None:
    if model == "atr4h":
        distance = catalog_float(settings, "ATR_STOP_MULT") * atr4
        if distance <= 0:
            return None
        return entry - distance if side == "long" else entry + distance
    if atr1 is None:
        return None
    structure = _structure(higher, settings)
    if structure is None:
        return None
    buffer = catalog_float(settings, "STOP_BUFFER_ATR1H") * atr1
    cap = catalog_float(settings, "MAX_STOP_ATR1H") * atr1
    if side == "long":
        if structure.last_low is None:
            return None
        raw = structure.last_low.price - buffer
        if entry - raw > cap:
            raw = entry - cap
        if raw <= 0 or raw >= entry:
            return None
        return raw
    if structure.last_high is None:
        return None
    raw = structure.last_high.price + buffer
    if raw - entry > cap:
        raw = entry + cap
    if raw <= entry:
        return None
    return raw


def _structure(series: SeriesSnapshot, settings: TraderSettings):
    try:
        width = pivot_n_for(series.interval, settings)
    except SourceError:
        return None
    highs: list[float] = []
    lows: list[float] = []
    for bar in series.bars:
        ohlc = bar_ohlc(bar)
        if ohlc is None:
            return None
        _open, high, low, _close = ohlc
        highs.append(high)
        lows.append(low)
    if not highs:
        return None
    return describe_structure(swing_pivots(highs, lows, width))


def _target_price(side: str, entry: float, distance: float, multiple: float) -> float | None:
    price = entry + multiple * distance if side == "long" else entry - multiple * distance
    if not math.isfinite(price) or price <= 0:
        return None
    return price


def _targets(
    side: str,
    entry: float,
    stop: float,
    distance: float,
    rate: float,
    settings: TraderSettings,
) -> tuple[TargetLevel, ...] | None:
    multiples = catalog_floats(settings, "TP_R_LEVELS")
    partial = catalog_int(settings, "TP1_CLOSE_PCT")
    levels: list[TargetLevel] = []
    for index, multiple in enumerate(multiples):
        price = _target_price(side, entry, distance, multiple)
        if price is None:
            return None
        levels.append(
            TargetLevel(
                r_multiple=multiple,
                price=price,
                net_r=net_r(entry, stop, price, rate),
                partial_pct=partial if index == 0 else None,
            )
        )
    return tuple(levels)


def _blockers(
    zones: Sequence[PriceZone],
    side: str,
    entry: float,
    targets: tuple[float, ...],
    atr: float,
    settings: TraderSettings,
) -> tuple[float, ...]:
    if not targets:
        return ()
    far = max(targets) if side == "long" else min(targets)
    near = catalog_float(settings, "NEAR_LEVEL_ATR") * atr
    found: list[float] = []
    for zone in zones:
        if not isinstance(zone, PriceZone) or zone.kind not in {"support", "resistance"}:
            continue
        level = (zone.low + zone.high) / 2
        if side == "long":
            hit = entry < level < far or (level >= entry and abs(level - far) <= near)
        else:
            hit = far < level < entry or (level <= entry and abs(level - far) <= near)
        if hit:
            found.append(level)
    return _unique(found)


def _unique(prices: list[float]) -> tuple[float, ...]:
    ordered = sorted(prices)
    kept: list[float] = []
    for price in ordered:
        if not kept or abs(price - kept[-1]) > 1e-8:
            kept.append(price)
    return tuple(kept)
