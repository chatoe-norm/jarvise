"""Shadow verdicts for main 4h coin-trend cards.

The assist scan still sends the card it already sized. This module only
computes a verdict and a log line. It does not write the database, change
stops, or change leverage.

Score (every weight is a ``COIN_TREND_SCORE_W_*`` setting; defaults sum to 100):

- ADX: ``weight * min(ADX, 100) / 100`` when ADX >= the trend minimum, else 0.
  With the default weight of 40, ADX 25 contributes 10 points and ADX 50
  contributes 20. That 10 point step is why ``COIN_TREND_REPRICE_MIN_SCORE_GAIN``
  defaults to 10: a real regime improvement clears it, a few ADX points do not.
- DI: ``weight * min(|+DI - -DI|, 100) / 100`` when DI agrees with the side, else 0.
- Structure: the full weight when the side's swing pair is present (long HH+HL,
  short LH+LL), else 0.
- S/R: the full weight for ``sr_ok`` or ``sr_break_retest_ok``, else 0.

Mutex keeps the higher score, then the higher Jarvise confidence, then the
symbol A–Z. Shadow occupancy is the scan's existing ideas, open quick
trades, open real trades, and unexpired sent/held cards. One normalized
(symbol, side) fills one slot. The opposite side of that symbol is a second
slot. The card being logged does not count against its own pair. The EMA
(default period 50, slope lag 3) is recorded on the
verdict and is not a pass/fail gate. The log key stays ``ema50``. A missing
EMA may repeat an older finite sample.

ADX, +DI, −DI, and the ATR used for the S/R buffer are the last closed bar
only. A missing sample is not filled from an older bar. No ADX at that bar
is ``insufficient_bars`` (DI is not consulted). ADX with a missing DI is
``di_against`` when alignment is required. A missing ATR is ``sr_unavailable``.

Log-only fields do not change ``passed`` or ``codes``. A missing sample is
null plus a short code in ``null_reasons``.

The five gates load ``bar_limit`` closed 4h bars. That count is ADX warm-up,
the first Wilder ATR (``atr_period + 1``), the slow EMA plus its slope lag,
and the S/R lookback, with a floor of 150 and a cap of 5000.
``COIN_TREND_ATR_AVG_WINDOW`` and ``COIN_TREND_EMA_FAST_PERIOD`` do not
change it. ``metric_bar_limit`` loads any extra bars those two settings
need. The gates still see only the newest ``bar_limit`` rows of that read.

An invalid closed row is a missing price, a non-finite price, or high < low.
A row with no timestamp is not a bar. The log series keeps an invalid row
as a hole. A hole on the newest bar, or anywhere in the series a log field
reads, makes that field null with ``bad_bar``. The gate series still omits
an interior invalid row. A bad newest 4h row is not replaced by an older
bar: the gate series is empty and the verdict is ``insufficient_bars``.
The prior score uses those same newest rows, still marked, cut at the prior
card's ``created_at_ms``. An invalid row at that cutoff is not replaced by
an older bar: ``prior_score`` is missing and re-price keeps the original
stop and leverage.

- ``atr_ratio`` is the last closed 4h ATR divided by the mean of ATR on the
  last ``COIN_TREND_ATR_AVG_WINDOW`` closed 4h bars. A hole in that series
  is ``bad_bar``. A series that is too short, once every row is valid, is
  ``insufficient_bars``. A zero mean is ``atr_avg_zero``.
- ``symbol_open`` is true when the symbol is already in the scan's existing
  ideas or in an open ``assist_quick_trade``, open ``assist_real_trade``, or
  unexpired sent/held ``assist_signal`` row. ``risk_cap`` compares open risk
  plus this card's ``loss_at_stop`` with ``COIN_TREND_RISK_CAP_PCT``.
  ``over_cap`` is true only when the total is strictly above the cap. The
  wallet figure is the one the scan already fetched. There is no exchange
  call. Open dollars are deduped by normalized (symbol, side) across those
  sources. The same pair is not counted twice. The opposite side still
  counts. A sent/held row with this card's symbol and side is left out,
  because the card replaces it. The other side of that symbol still counts.
  A side that is not long or short is unknown. It still counts (fail
  closed): its dollars are added once and are not treated as a known side,
  and the majors mutex fills both slots so neither side is treated as free.
- ``structure_stop`` is the last confirmed 1h swing low (long) or high
  (short), minus or plus ``COIN_TREND_STRUCT_STOP_ATR_MULT`` times ATR on
  closed 1h bars. Pivots are S1 strict swings at
  ``COIN_TREND_STRUCT_PIVOT_N_1H`` (equal highs are not pivots). A stop that
  is not strictly on the protecting side of entry is ``stop_wrong_side``.
- ``target_blocked`` is true when a level is in the way: an opposing 4h
  level with at least ``COIN_TREND_TARGET_ROOM_MIN_TOUCHES`` touches has its
  near edge strictly between entry and entry ± ``COIN_TREND_TARGET_ROOM_R``
  × R. Exactly the far multiple does not block. The price is
  ``target_blocked_level``. A single swing does not count.
- ``ema20_dist_atr`` is (last close − fast EMA) / ATR, signed, both at the
  last closed 4h bar.
- ``nearest_sr`` is the closest 4h support or resistance to entry, including
  a single swing. Equal distance keeps the lower price, then support.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from jarvise_trader.indicators import adx, atr, ema
from jarvise_trader.read_settings import catalog_float, catalog_int, catalog_str, catalog_strings
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.structure import market_structure, swing_pivots

logger = logging.getLogger(__name__)

FOUR_H_MS = 4 * 60 * 60 * 1000
ONE_H_MS = 60 * 60 * 1000
_BAR_FLOOR = 150
_BAR_CAP = 5000
_LOG_FIELDS = (
    "atr_ratio",
    "ema20_dist_atr",
    "nearest_sr",
    "risk_cap",
    "structure_stop",
    "structure_stop_pct",
    "structure_stop_r",
    "symbol_open",
    "target_blocked",
    "target_blocked_level",
)

ADX_SKIP = "adx_skip"
ADX_GRAY = "adx_gray"
DI_AGAINST = "di_against"
STRUCTURE_AGAINST = "structure_against"
STRUCTURE_MISSING = "structure_missing"
SHORT_AT_SUPPORT = "short_at_support"
LONG_AT_RESISTANCE = "long_at_resistance"
SR_OK = "sr_ok"
SR_BREAK_RETEST_OK = "sr_break_retest_ok"
SR_UNAVAILABLE = "sr_unavailable"
MUTEX_MAJORS = "mutex_majors"
MUTEX_OK = "mutex_ok"
REPRICE_KEEP = "reprice_keep_original"
REPRICE_ALLOWED = "reprice_allowed"
REPRICE_LEVERAGE_CAPPED = "reprice_leverage_capped"
REPRICE_STOP_INVALID = "reprice_stop_invalid"
INSUFFICIENT = "insufficient_bars"
BAD_SIDE = "bad_side"
BAD_CARD = "bad_card"

_GATE_BLOCK = frozenset(
    {
        INSUFFICIENT,
        BAD_SIDE,
        BAD_CARD,
        ADX_SKIP,
        ADX_GRAY,
        DI_AGAINST,
        STRUCTURE_AGAINST,
        STRUCTURE_MISSING,
        SHORT_AT_SUPPORT,
        LONG_AT_RESISTANCE,
        SR_UNAVAILABLE,
        REPRICE_STOP_INVALID,
    }
)
_PASS_BLOCK = _GATE_BLOCK | {MUTEX_MAJORS}
_SR_PASS = frozenset({SR_OK, SR_BREAK_RETEST_OK})


@dataclass(frozen=True, slots=True)
class GateConfig:
    """Coin-trend numbers copied off a trader settings snapshot."""

    adx_period: int
    adx_trend_min: float
    adx_skip_below: float
    require_di: bool
    pivot_n: int
    require_structure: bool
    atr_period: int
    ema_period: int
    ema_slope_lag: int
    sr_buffer_atr: float
    sr_lookback: int
    sr_min_touches: int
    majors: tuple[str, ...]
    max_per_side: int
    w_adx: float
    w_di: float
    w_structure: float
    w_sr: float
    reprice_min_gain: float
    atr_avg_window: int
    risk_cap_pct: float
    struct_stop_atr_mult: float
    struct_pivot_n_1h: int
    target_room_min_touches: int
    target_room_r: float
    ema_fast_period: int


@dataclass(frozen=True, slots=True)
class OhlcBars:
    """Closed bars, oldest first. Every price is finite and high >= low."""

    high: tuple[float, ...]
    low: tuple[float, ...]
    close: tuple[float, ...]
    open_ms: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class MarkedBars:
    """Closed bars, oldest first. None prices are invalid rows kept in place."""

    high: tuple[float | None, ...]
    low: tuple[float | None, ...]
    close: tuple[float | None, ...]
    open_ms: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class TrendCard:
    """One sized card plus the candles used to judge it."""

    symbol: str
    side: str
    entry: float
    stop: float
    leverage: int
    confidence: float
    bars: OhlcBars
    prior_stop: float | None = None
    prior_leverage: int | None = None
    prior_score: float | None = None
    loss_at_stop: Decimal | None = None
    metric_bars: MarkedBars | None = None


@dataclass(frozen=True, slots=True)
class GateVerdict:
    """Frozen shadow result. ``gated_*`` is what an enforce mode would send."""

    symbol: str
    side: str
    codes: tuple[str, ...]
    score: float
    confidence: float
    passed: bool
    adx: float | None
    plus_di: float | None
    minus_di: float | None
    structure: str
    atr: float | None
    sr_level: float | None
    ema50: float | None
    ema_slope: str | None
    gated_stop: float
    gated_leverage: int


@dataclass(frozen=True, slots=True)
class OpenBook:
    """Symbols already open, and the USDT already at risk when every row had a number."""

    symbols: frozenset[str]
    open_risk_usdt: Decimal
    risk_known: bool


@dataclass(frozen=True, slots=True)
class RiskCapView:
    """Percents of the scan wallet. ``over_cap`` uses the unrounded total."""

    open_risk_pct: float
    card_risk_pct: float
    total_pct: float
    cap_pct: float
    over_cap: bool


@dataclass(frozen=True, slots=True)
class NearLevel:
    """Closest 4h S/R level to entry."""

    price: float
    side: str
    dist_atr: float
    dist_pct: float


@dataclass(frozen=True, slots=True)
class ShadowMetrics:
    """Log-only additions. None of these fields is a pass/fail code."""

    atr_ratio: float | None
    symbol_open: bool | None
    risk_cap: RiskCapView | None
    structure_stop: float | None
    structure_stop_r: float | None
    structure_stop_pct: float | None
    target_blocked: bool | None
    target_blocked_level: float | None
    ema20_dist_atr: float | None
    nearest_sr: NearLevel | None
    null_reasons: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _Level:
    lo: float
    hi: float
    last_index: int


@dataclass(frozen=True, slots=True)
class _MutexRow:
    symbol: str
    side: str
    score: float
    confidence: float
    eligible: bool


def gate_config(settings: TraderSettings) -> GateConfig:
    """Read the ``COIN_TREND_*`` keys. Raises if the snapshot is the wrong type."""
    return GateConfig(
        adx_period=catalog_int(settings, "COIN_TREND_ADX_PERIOD"),
        adx_trend_min=catalog_float(settings, "COIN_TREND_ADX_TREND_MIN"),
        adx_skip_below=catalog_float(settings, "COIN_TREND_ADX_SKIP_BELOW"),
        require_di=settings["COIN_TREND_REQUIRE_DI_ALIGN"] is True,
        pivot_n=catalog_int(settings, "COIN_TREND_PIVOT_N"),
        require_structure=settings["COIN_TREND_REQUIRE_STRUCTURE"] is True,
        atr_period=catalog_int(settings, "COIN_TREND_ATR_PERIOD"),
        ema_period=catalog_int(settings, "COIN_TREND_EMA_PERIOD"),
        ema_slope_lag=catalog_int(settings, "COIN_TREND_EMA_SLOPE_LAG"),
        sr_buffer_atr=catalog_float(settings, "COIN_TREND_SR_BUFFER_ATR"),
        sr_lookback=catalog_int(settings, "COIN_TREND_SR_LOOKBACK_BARS"),
        sr_min_touches=catalog_int(settings, "COIN_TREND_SR_MIN_TOUCHES"),
        majors=catalog_strings(settings, "COIN_TREND_MAJORS"),
        max_per_side=catalog_int(settings, "COIN_TREND_MAJORS_MAX_PER_SIDE"),
        w_adx=catalog_float(settings, "COIN_TREND_SCORE_W_ADX"),
        w_di=catalog_float(settings, "COIN_TREND_SCORE_W_DI"),
        w_structure=catalog_float(settings, "COIN_TREND_SCORE_W_STRUCTURE"),
        w_sr=catalog_float(settings, "COIN_TREND_SCORE_W_SR"),
        reprice_min_gain=catalog_float(settings, "COIN_TREND_REPRICE_MIN_SCORE_GAIN"),
        atr_avg_window=catalog_int(settings, "COIN_TREND_ATR_AVG_WINDOW"),
        risk_cap_pct=catalog_float(settings, "COIN_TREND_RISK_CAP_PCT"),
        struct_stop_atr_mult=catalog_float(settings, "COIN_TREND_STRUCT_STOP_ATR_MULT"),
        struct_pivot_n_1h=catalog_int(settings, "COIN_TREND_STRUCT_PIVOT_N_1H"),
        target_room_min_touches=catalog_int(settings, "COIN_TREND_TARGET_ROOM_MIN_TOUCHES"),
        target_room_r=catalog_float(settings, "COIN_TREND_TARGET_ROOM_R"),
        ema_fast_period=catalog_int(settings, "COIN_TREND_EMA_FAST_PERIOD"),
    )


def bar_limit(config: GateConfig) -> int:
    """How many closed 4h bars the five gates see. At least 150, never above 5000.

    The count covers ADX warm-up, the first Wilder ATR (``atr_period + 1``
    bars), and the slow EMA plus its slope lag. A longer S/R lookback wins
    when it is larger. Log-only ``atr_avg_window`` and ``ema_fast_period``
    are not part of this count.
    """
    warmup = max(
        2 * config.adx_period + config.pivot_n + 5,
        config.atr_period + 1,
        config.ema_period + config.ema_slope_lag,
    )
    return min(_BAR_CAP, max(config.sr_lookback, warmup, _BAR_FLOOR))


def metric_bar_limit(config: GateConfig) -> int:
    """Closed 4h bars for the log fields. Never shorter than ``bar_limit``.

    The extra bars cover ATR on the last average window (``atr_period +
    atr_avg_window``, which includes the first Wilder ATR) and the fast EMA.
    The gates do not read this longer series.
    """
    needed = max(
        bar_limit(config),
        config.atr_period + config.atr_avg_window,
        config.ema_fast_period,
    )
    return min(_BAR_CAP, max(needed, _BAR_FLOOR))


def hour_bar_limit(config: GateConfig) -> int:
    """How many closed 1h bars to load for the structure-stop log.

    At least 150, never above 5000. The count covers the first Wilder ATR
    and one confirmed pivot of width ``struct_pivot_n_1h``.
    """
    warmup = max(config.atr_period + 1, 2 * config.struct_pivot_n_1h + 5)
    return min(_BAR_CAP, max(warmup, _BAR_FLOOR))


def adx_band(value: float | None, *, skip_below: float, trend_min: float) -> str:
    """``skip`` below the floor, ``gray`` until the trend minimum, else ``trend``.

    Exactly ``trend_min`` is a trend. Exactly ``skip_below`` is gray.
    """
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return "missing"
    number = float(value)
    if not math.isfinite(number):
        return "missing"
    if number < skip_below:
        return "skip"
    if number < trend_min:
        return "gray"
    return "trend"


def _finite_number(value: object) -> float | None:
    """One finite real number, or None. Bools and non-numbers are missing."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def latest_finite(values: Sequence[float | None]) -> float | None:
    """Last finite sample, walking backward past missing points.

    Not a pass/fail read. The EMA metric still uses it. ADX, DI, and the
    ATR buffer use ``_finite_at_end`` so a hole on the last bar stays a hole.
    """
    for value in reversed(values):
        number = _finite_number(value)
        if number is not None:
            return number
    return None


def _finite_at_end(values: Sequence[float | None]) -> float | None:
    """Finite sample at the last index. Does not search older bars."""
    if not values:
        return None
    return _finite_number(values[-1])


def regime_codes(
    adx_value: float | None,
    plus_di: float | None,
    minus_di: float | None,
    side: str,
    config: GateConfig,
) -> tuple[str, ...]:
    """ADX band, then ``di_against`` when alignment is required.

    Missing ADX is ``insufficient_bars`` and stops there, so a missing DI
    on that same bar is not also ``di_against``. When ADX is present and
    alignment is required, a missing DI is ``di_against``.
    """
    band = adx_band(adx_value, skip_below=config.adx_skip_below, trend_min=config.adx_trend_min)
    if band == "missing":
        return (INSUFFICIENT,)
    codes: list[str] = []
    if band == "skip":
        codes.append(ADX_SKIP)
    elif band == "gray":
        codes.append(ADX_GRAY)
    if config.require_di and not _di_aligned(plus_di, minus_di, side):
        codes.append(DI_AGAINST)
    return tuple(codes)


def structure_label(high: Sequence[float], low: Sequence[float], n: int) -> str:
    """``HH+HL``, ``LH+LL``, ``mixed``, or ``missing`` from the last two swings."""
    try:
        labeled = market_structure(high, low, n)
    except (TypeError, ValueError):
        return "missing"
    high_name = labeled.high_structure
    low_name = labeled.low_structure
    if high_name == "HH" and low_name == "HL":
        return "HH+HL"
    if high_name == "LH" and low_name == "LL":
        return "LH+LL"
    if high_name is None or low_name is None:
        return "missing"
    return "mixed"


def structure_codes(label: str, side: str, *, required: bool) -> tuple[str, ...]:
    """Empty when structure is off or the side's pair is present."""
    if not required:
        return ()
    if side == "long":
        wanted = "HH+HL"
    elif side == "short":
        wanted = "LH+LL"
    else:
        return (STRUCTURE_AGAINST,)
    if label == "missing":
        return (STRUCTURE_MISSING,)
    if label != wanted:
        return (STRUCTURE_AGAINST,)
    return ()


def cluster_prices(
    points: Sequence[tuple[int, float]],
    *,
    gap: float,
    min_touches: int,
) -> tuple[_Level, ...]:
    """Merge swings that sit within ``gap``. A lone swing is always a level.

    A group smaller than ``min_touches`` (and larger than one) stays as
    separate single-swing levels. A group that meets the count becomes one
    zone from the lowest price to the highest.
    """
    if not points or gap < 0 or min_touches < 1:
        return ()
    ordered = sorted(points, key=lambda item: (item[1], item[0]))
    groups: list[list[tuple[int, float]]] = [[ordered[0]]]
    for index, price in ordered[1:]:
        if price - groups[-1][-1][1] <= gap:
            groups[-1].append((index, price))
        else:
            groups.append([(index, price)])
    levels: list[_Level] = []
    for group in groups:
        if len(group) == 1 or len(group) >= min_touches:
            prices = [price for _, price in group]
            levels.append(
                _Level(
                    lo=min(prices),
                    hi=max(prices),
                    last_index=max(index for index, _ in group),
                )
            )
            continue
        for index, price in group:
            levels.append(_Level(lo=price, hi=price, last_index=index))
    return tuple(levels)


def sr_verdict(
    *,
    side: str,
    entry: float,
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    config: GateConfig,
) -> tuple[str, float | None]:
    """Block a short above support and a long under resistance, unless unlocked.

    The buffer uses ATR at the last bar. A missing sample is
    ``sr_unavailable`` and does not fall back to an older ATR.
    """
    if side not in {"long", "short"}:
        return SR_UNAVAILABLE, None
    try:
        atr_values = atr(high, low, close, config.atr_period)
        pivots = swing_pivots(high, low, config.pivot_n)
    except (TypeError, ValueError):
        return SR_UNAVAILABLE, None
    atr_now = _finite_at_end(atr_values)
    if atr_now is None or atr_now < 0:
        return SR_UNAVAILABLE, None
    buffer = config.sr_buffer_atr * atr_now
    start = max(0, len(close) - config.sr_lookback)
    if side == "short":
        points = [
            (pivot.index, pivot.price) for pivot in pivots if pivot.kind == "low" and pivot.index >= start
        ]
        levels = cluster_prices(points, gap=buffer, min_touches=config.sr_min_touches)
        return _sr_side(
            entry=entry,
            levels=levels,
            high=high,
            low=low,
            close=close,
            buffer=buffer,
            blocked_code=SHORT_AT_SUPPORT,
            break_down=True,
        )
    points = [(pivot.index, pivot.price) for pivot in pivots if pivot.kind == "high" and pivot.index >= start]
    levels = cluster_prices(points, gap=buffer, min_touches=config.sr_min_touches)
    return _sr_side(
        entry=entry,
        levels=levels,
        high=high,
        low=low,
        close=close,
        buffer=buffer,
        blocked_code=LONG_AT_RESISTANCE,
        break_down=False,
    )


def gate_score(
    *,
    adx_value: float | None,
    plus_di: float | None,
    minus_di: float | None,
    side: str,
    structure: str,
    sr_code: str,
    config: GateConfig,
) -> float:
    """Deterministic 0–100 style score. Weights come from settings."""
    adx_term = 0.0
    if adx_value is not None and adx_value >= config.adx_trend_min:
        adx_term = config.w_adx * min(max(adx_value, 0.0), 100.0) / 100.0
    di_term = 0.0
    if _di_aligned(plus_di, minus_di, side) and plus_di is not None and minus_di is not None:
        di_term = config.w_di * min(abs(plus_di - minus_di), 100.0) / 100.0
    wanted = "HH+HL" if side == "long" else "LH+LL" if side == "short" else ""
    structure_term = config.w_structure if structure == wanted else 0.0
    sr_term = config.w_sr if sr_code in _SR_PASS else 0.0
    return adx_term + di_term + structure_term + sr_term


def decide_reprice(
    *,
    entry: float,
    stop: float,
    leverage: int,
    score: float,
    prior_stop: float | None,
    prior_leverage: int | None,
    prior_score: float | None,
    min_gain: float,
    side: str,
) -> tuple[str, float, int]:
    """What the gated card would use. Leverage never increases. Stops never widen.

    No prior card returns an empty code and the proposed stop and leverage.
    A missing prior score, or a gain under ``min_gain``, keeps the original
    stop and leverage. A gain at or above the threshold may tighten the stop
    and may lower leverage. A higher proposed leverage stays at the original
    and the code is ``reprice_leverage_capped``.

    A long stop has to be below the current entry and a short stop above it.
    When the stop selected above is on the wrong side, the code is
    ``reprice_stop_invalid`` and the card does not pass. Price can cross an
    old stop between issuances; keeping that stop would not protect the entry.
    """
    if prior_stop is None or prior_leverage is None:
        if not _stop_on_side(side, entry, stop):
            return REPRICE_STOP_INVALID, stop, leverage
        return "", stop, leverage
    if prior_score is None or score < prior_score + min_gain:
        code = REPRICE_KEEP
        use_stop = prior_stop
        use_leverage = prior_leverage
    else:
        use_stop = stop if abs(entry - stop) <= abs(entry - prior_stop) else prior_stop
        if leverage > prior_leverage:
            code = REPRICE_LEVERAGE_CAPPED
            use_leverage = prior_leverage
        else:
            code = REPRICE_ALLOWED
            use_leverage = leverage
    if not _stop_on_side(side, entry, use_stop):
        return REPRICE_STOP_INVALID, use_stop, use_leverage
    return code, use_stop, use_leverage


def apply_mutex(
    rows: Sequence[_MutexRow],
    opens: Sequence[tuple[str, str]],
    *,
    majors: Sequence[str],
    max_per_side: int,
) -> tuple[str, ...]:
    """One code per row. Open majors on that side consume slots first."""
    major_set = {symbol.upper() for symbol in majors}
    occupied = {"long": 0, "short": 0}
    seen: set[tuple[str, str]] = set()
    for symbol, side in opens:
        key = (symbol.upper(), side.lower())
        if key in seen or key[1] not in occupied or key[0] not in major_set:
            continue
        seen.add(key)
        occupied[key[1]] += 1
    codes = [""] * len(rows)
    by_side: dict[str, list[int]] = {"long": [], "short": []}
    for index, row in enumerate(rows):
        if row.eligible and row.side in by_side and row.symbol.upper() in major_set:
            by_side[row.side].append(index)
    for side, indexes in by_side.items():
        indexes.sort(key=lambda index: (-rows[index].score, -rows[index].confidence, rows[index].symbol))
        room = max_per_side - occupied[side]
        for rank, index in enumerate(indexes):
            codes[index] = MUTEX_OK if rank < room else MUTEX_MAJORS
    return tuple(codes)


def evaluate_cards(
    cards: Sequence[TrendCard],
    settings: TraderSettings,
    opens: Sequence[tuple[str, str]] = (),
) -> tuple[GateVerdict, ...]:
    """Verdicts in card order. Mutex is applied across the batch."""
    config = gate_config(settings)
    built: list[GateVerdict] = []
    mutex_rows: list[_MutexRow] = []
    for card in cards:
        try:
            verdict, eligible = _one_card(card, config)
        except Exception:
            logger.exception("coin_trend_gates card failed symbol=%s", getattr(card, "symbol", ""))  # noqa: BLE001
            verdict = _bad_verdict(card)
            eligible = False
        built.append(verdict)
        mutex_rows.append(
            _MutexRow(
                symbol=verdict.symbol,
                side=verdict.side,
                score=verdict.score,
                confidence=verdict.confidence,
                eligible=eligible,
            )
        )
    mutex_codes = apply_mutex(
        mutex_rows,
        opens,
        majors=config.majors,
        max_per_side=config.max_per_side,
    )
    finished: list[GateVerdict] = []
    for verdict, mutex_code in zip(built, mutex_codes, strict=True):
        codes = verdict.codes
        if mutex_code:
            codes = (*codes, mutex_code)
        passed = not any(code in _PASS_BLOCK for code in codes)
        finished.append(replace(verdict, codes=codes, passed=passed))
    return tuple(finished)


def closed_before(bars: OhlcBars, created_at_ms: int) -> OhlcBars:
    """Bars whose 4h close is at or before ``created_at_ms``."""
    if len(bars.open_ms) != len(bars.close) or not bars.open_ms:
        return OhlcBars((), (), (), ())
    keep = [index for index, open_ms in enumerate(bars.open_ms) if open_ms + FOUR_H_MS <= created_at_ms]
    return OhlcBars(
        high=tuple(bars.high[index] for index in keep),
        low=tuple(bars.low[index] for index in keep),
        close=tuple(bars.close[index] for index in keep),
        open_ms=tuple(bars.open_ms[index] for index in keep),
    )


def load_4h_ohlc(conn: Any, symbol: str, *, limit: int, now_ms: int) -> OhlcBars:
    """Read-only 4h OHLC that has closed by ``now_ms``, oldest first.

    ``timestamp + 4h <= now_ms`` is applied in SQL before ``LIMIT``, so a
    forming or future bar cannot take a slot from an older closed bar.
    A bad newest row returns an empty series (``insufficient_bars``). An
    interior invalid row is omitted. No network and no writes.
    """
    marked = _load_marked(
        conn,
        symbol=symbol,
        timeframe="4h",
        bar_ms=FOUR_H_MS,
        limit=limit,
        now_ms=now_ms,
        catch=False,
    )
    return gate_ohlc(marked)


def load_1h_ohlc(conn: Any, symbol: str, *, limit: int, now_ms: int) -> OhlcBars:
    """Read-only 1h OHLC that has closed by ``now_ms``, oldest first.

    The cutoff is ``timestamp + 1h <= now_ms``, the same closed-bar rule as
    4h. A failed read is an empty series (``no_1h_bars``), not a crash.
    A bad newest row is an empty series. An interior invalid row is omitted.
    The log path keeps the hole and reports ``bad_bar`` instead of this view.
    """
    marked = _load_marked(
        conn,
        symbol=symbol,
        timeframe="1h",
        bar_ms=ONE_H_MS,
        limit=limit,
        now_ms=now_ms,
        catch=True,
    )
    return gate_ohlc(marked)


def gate_ohlc(marked: MarkedBars, *, limit: int | None = None) -> OhlcBars:
    """Valid bars for the five gates, oldest first.

    ``limit`` keeps the newest rows only, the same rows a SQL ``LIMIT`` of
    that size would return. Interior invalid rows are omitted. A bad newest
    row returns an empty series so the gates report ``insufficient_bars``
    instead of scoring an older bar.
    """
    series = marked if limit is None else _tail_marked(marked, limit)
    if not series.close:
        return OhlcBars((), (), (), ())
    if _latest_bad(series):
        return OhlcBars((), (), (), ())
    return _compress_marked(series)


def _load_marked(
    conn: Any,
    *,
    symbol: str,
    timeframe: str,
    bar_ms: int,
    limit: int,
    now_ms: int,
    catch: bool,
) -> MarkedBars:
    if catch:
        try:
            rows = _select_closed(conn, symbol, timeframe, bar_ms, limit, now_ms)
        except Exception:
            logger.warning("coin_trend_gates 1h read failed symbol=%s", symbol)  # noqa: BLE001
            return MarkedBars((), (), (), ())
    else:
        rows = _select_closed(conn, symbol, timeframe, bar_ms, limit, now_ms)
    return _marked_from_rows(rows)


def _select_closed(
    conn: Any,
    symbol: str,
    timeframe: str,
    bar_ms: int,
    limit: int,
    now_ms: int,
) -> list[Any]:
    return list(
        conn.execute(
            """
            SELECT timestamp, high, low, close
            FROM market_technicals
            WHERE symbol=? AND timeframe=?
              AND timestamp + ? <= ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (symbol.upper(), timeframe, int(bar_ms), int(now_ms), int(limit)),
        ).fetchall()
    )


def _marked_from_rows(rows: Sequence[Any]) -> MarkedBars:
    """Keep every closed row that has a timestamp. Invalid prices stay None."""
    high: list[float | None] = []
    low: list[float | None] = []
    close: list[float | None] = []
    open_ms: list[int] = []
    for row in reversed(rows):
        opened = _as_int(_field(row, "timestamp", 0))
        if opened is None:
            continue
        bar_high = _as_float(_field(row, "high", 1))
        bar_low = _as_float(_field(row, "low", 2))
        bar_close = _as_float(_field(row, "close", 3))
        if bar_high is None or bar_low is None or bar_close is None or bar_high < bar_low:
            high.append(None)
            low.append(None)
            close.append(None)
        else:
            high.append(bar_high)
            low.append(bar_low)
            close.append(bar_close)
        open_ms.append(opened)
    return MarkedBars(tuple(high), tuple(low), tuple(close), tuple(open_ms))


def _tail_marked(marked: MarkedBars, limit: int) -> MarkedBars:
    count = len(marked.close)
    if limit >= count:
        return marked
    start = count - limit
    return MarkedBars(
        marked.high[start:],
        marked.low[start:],
        marked.close[start:],
        marked.open_ms[start:],
    )


def _latest_bad(marked: MarkedBars) -> bool:
    return marked.high[-1] is None or marked.low[-1] is None or marked.close[-1] is None


def _has_hole(marked: MarkedBars) -> bool:
    return any(
        bar_high is None or bar_low is None or bar_close is None
        for bar_high, bar_low, bar_close in zip(marked.high, marked.low, marked.close, strict=True)
    )


def _compress_marked(marked: MarkedBars) -> OhlcBars:
    high: list[float] = []
    low: list[float] = []
    close: list[float] = []
    open_ms: list[int] = []
    for index, bar_close in enumerate(marked.close):
        bar_high = marked.high[index]
        bar_low = marked.low[index]
        if bar_high is None or bar_low is None or bar_close is None:
            continue
        high.append(bar_high)
        low.append(bar_low)
        close.append(bar_close)
        open_ms.append(marked.open_ms[index])
    return OhlcBars(tuple(high), tuple(low), tuple(close), tuple(open_ms))


def _metric_ohlc(marked: MarkedBars | None, fallback: OhlcBars) -> tuple[OhlcBars | None, str | None]:
    """Log series. A hole is ``bad_bar``. No marked series uses ``fallback``."""
    if marked is None:
        return fallback, None
    if not marked.close:
        return OhlcBars((), (), (), ()), None
    if _has_hole(marked):
        return None, "bad_bar"
    return _compress_marked(marked), None


def shadow_log_scan(
    conn: Any,
    *,
    candidates: Sequence[Any],
    existing: Sequence[Any],
    now_ms: int,
    env: Mapping[str, str] | None = None,
    balance: Decimal | float | None = None,
) -> None:
    """Log one JSON line per card. Swallows errors. Does not mutate inputs.

    ``balance`` is the wallet the scan already fetched. Omitting it leaves
    ``risk_cap`` null. This function does not call an exchange.
    """
    try:
        _shadow_log_scan(
            conn,
            candidates=candidates,
            existing=existing,
            now_ms=now_ms,
            env=env,
            balance=balance,
        )
    except Exception:
        logger.exception("coin_trend_gates shadow failed")  # noqa: BLE001


def coin_trend_env(source: Mapping[str, str]) -> dict[str, str]:
    """``HERMES_COIN_TREND_*`` entries from an explicit mapping. Other keys are ignored."""
    return {key: value for key, value in source.items() if key.startswith("HERMES_COIN_TREND_")}


def _shadow_log_scan(
    conn: Any,
    *,
    candidates: Sequence[Any],
    existing: Sequence[Any],
    now_ms: int,
    env: Mapping[str, str] | None,
    balance: Decimal | float | None,
) -> None:
    settings = load_trader_settings({} if env is None else coin_trend_env(env), quiet=True)
    if catalog_str(settings, "COIN_TREND_GATES_MODE") != "shadow":
        return
    if not candidates:
        return
    config = gate_config(settings)
    limit = bar_limit(config)
    book = read_open_book(conn, existing, now_ms=now_ms)
    hour_limit = hour_bar_limit(config)
    hours: dict[str, MarkedBars] = {}

    def hour_marked(symbol: str) -> MarkedBars:
        key = symbol.upper()
        if key not in hours:
            hours[key] = _load_marked(
                conn,
                symbol=key,
                timeframe="1h",
                bar_ms=ONE_H_MS,
                limit=hour_limit,
                now_ms=now_ms,
                catch=True,
            )
        return hours[key]

    cards: list[TrendCard] = []
    for candidate in candidates:
        card = _card_from_candidate(
            conn,
            candidate,
            config=config,
            limit=limit,
            settings=settings,
            now_ms=now_ms,
        )
        if card is None:
            logger.info(
                "coin_trend_gates %s",
                _line(_bad_verdict_raw(), _metrics_for_bad(config, book, balance)),
            )
            continue
        cards.append(card)
    opens = _mutex_opens(
        conn,
        existing,
        now_ms=now_ms,
        replacing={(card.symbol, card.side) for card in cards},
    )
    verdicts = evaluate_cards(cards, settings, opens)
    for card, verdict in zip(cards, verdicts, strict=True):
        metrics = _metrics_or_blank(
            card,
            config,
            gate_ohlc(hour_marked(card.symbol)),
            read_open_book(
                conn,
                existing,
                now_ms=now_ms,
                replacing=(card.symbol, card.side),
            ),
            balance,
            bars_1h_marked=hour_marked(card.symbol),
        )
        logger.info("coin_trend_gates %s", _line(verdict, metrics))


def _card_from_candidate(
    conn: Any,
    candidate: Any,
    *,
    config: GateConfig,
    limit: int,
    settings: TraderSettings,
    now_ms: int,
) -> TrendCard | None:
    sized = getattr(candidate, "sized", None)
    if sized is None:
        return None
    symbol = str(getattr(sized, "symbol", "")).upper()
    side = str(getattr(sized, "side", "")).lower()
    entry = _as_float(getattr(sized, "entry", None))
    stop = _as_float(getattr(sized, "stop", None))
    leverage = _as_int(getattr(sized, "leverage", None))
    confidence = _as_float(getattr(candidate, "confidence", None))
    if not symbol or entry is None or stop is None or leverage is None or confidence is None:
        return None
    marked = _load_marked(
        conn,
        symbol=symbol,
        timeframe="4h",
        bar_ms=FOUR_H_MS,
        limit=metric_bar_limit(config),
        now_ms=now_ms,
        catch=False,
    )
    bars = gate_ohlc(marked, limit=limit)
    prior_stop, prior_leverage, prior_score = _prior_fields(
        conn,
        symbol=symbol,
        side=side,
        marked=marked,
        limit=limit,
        settings=settings,
    )
    return TrendCard(
        symbol=symbol,
        side=side,
        entry=entry,
        stop=stop,
        leverage=leverage,
        confidence=confidence,
        bars=bars,
        prior_stop=prior_stop,
        prior_leverage=prior_leverage,
        prior_score=prior_score,
        loss_at_stop=_loss_at_stop(getattr(sized, "loss_at_stop", None)),
        metric_bars=marked,
    )


def _marked_closed_before(marked: MarkedBars, created_at_ms: int) -> MarkedBars:
    """Marked rows whose 4h close is at or before ``created_at_ms``. Invalid prices stay."""
    if len(marked.open_ms) != len(marked.close) or not marked.open_ms:
        return MarkedBars((), (), (), ())
    keep = [index for index, open_ms in enumerate(marked.open_ms) if open_ms + FOUR_H_MS <= created_at_ms]
    return MarkedBars(
        high=tuple(marked.high[index] for index in keep),
        low=tuple(marked.low[index] for index in keep),
        close=tuple(marked.close[index] for index in keep),
        open_ms=tuple(marked.open_ms[index] for index in keep),
    )


def _prior_gate_bars(marked: MarkedBars, created_at_ms: int, limit: int) -> OhlcBars | None:
    """Gate bars as of the prior card, or None when the cutoff bar is invalid.

    ``limit`` is the newest marked rows, the same window ``gate_ohlc`` uses.
    Those rows are cut at ``created_at_ms`` before any hole is dropped. An
    invalid row at that cutoff would otherwise compress away, and the score
    would be rebuilt from the older bar. None means the score is missing.
    An empty series is a real empty window.
    """
    window = _tail_marked(marked, limit)
    sliced = _marked_closed_before(window, created_at_ms)
    if not sliced.close:
        return OhlcBars((), (), (), ())
    if _latest_bad(sliced):
        return None
    return _compress_marked(sliced)


def _prior_fields(
    conn: Any,
    *,
    symbol: str,
    side: str,
    marked: MarkedBars,
    limit: int,
    settings: TraderSettings,
) -> tuple[float | None, int | None, float | None]:
    row = _prior_row(conn, symbol, side)
    if row is None:
        return None, None, None
    prior_entry = _as_float(_field(row, "entry", 0))
    prior_stop = _as_float(_field(row, "stop", 1))
    prior_leverage = _as_int(_field(row, "leverage", 2))
    created_at = _as_int(_field(row, "created_at_ms", 3))
    if prior_stop is None or prior_leverage is None:
        return None, None, None
    if prior_entry is None or created_at is None:
        return prior_stop, prior_leverage, None
    sliced = _prior_gate_bars(marked, created_at, limit)
    if sliced is None or not sliced.close:
        return prior_stop, prior_leverage, None
    try:
        scored = evaluate_cards(  # noqa: BLE001
            (
                TrendCard(
                    symbol=symbol,
                    side=side,
                    entry=prior_entry,
                    stop=prior_stop,
                    leverage=prior_leverage,
                    confidence=0.0,
                    bars=sliced,
                ),
            ),
            settings,
            (),
        )[0]
    except Exception:
        logger.warning("coin_trend_gates prior score failed symbol=%s", symbol)  # noqa: BLE001
        return prior_stop, prior_leverage, None
    if INSUFFICIENT in scored.codes or scored.adx is None:
        return prior_stop, prior_leverage, None
    return prior_stop, prior_leverage, scored.score


def _prior_row(conn: Any, symbol: str, side: str) -> Any:
    try:
        return conn.execute(
            """
            SELECT entry, stop, leverage, created_at_ms
            FROM assist_signal
            WHERE symbol=? AND side=?
              AND status IN ('sent', 'taken', 'skipped', 'held')
            ORDER BY created_at_ms DESC
            LIMIT 1
            """,
            (symbol, side),
        ).fetchone()
    except Exception:
        logger.warning("coin_trend_gates prior read failed symbol=%s", symbol)  # noqa: BLE001
        return None


def _quick_opens(conn: Any) -> tuple[tuple[str, str], ...]:
    try:
        rows = conn.execute(
            """
            SELECT symbol, side
            FROM assist_quick_trade
            WHERE status='open'
            """
        ).fetchall()
    except Exception:
        logger.warning("coin_trend_gates quick read failed")  # noqa: BLE001
        return ()
    return _pairs(rows)


def _open_slots(existing: Sequence[Any]) -> tuple[tuple[str, str], ...]:
    slots: list[tuple[str, str]] = []
    for idea in existing:
        slots.append((_symbol_text(getattr(idea, "symbol", None)), _known_side(getattr(idea, "side", None))))
    return tuple(slots)


def _pairs(rows: Sequence[Any]) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    for row in rows:
        symbol = _symbol_text(_field(row, "symbol", 0))
        if not symbol:
            continue
        found.append((symbol, _known_side(_field(row, "side", 1))))
    return tuple(found)


def _real_opens(conn: Any) -> tuple[tuple[str, str], ...]:
    rows = _fetch(conn, "SELECT symbol, side FROM assist_real_trade WHERE status='open'", ())
    if rows is None:
        return ()
    return _pairs(rows)


def _open_signal_rows(conn: Any, now_ms: int) -> list[Any] | None:
    """Unexpired sent/held cards. The same rows ``read_open_book`` counts."""
    return _fetch(
        conn,
        """
        SELECT symbol, side, loss_at_stop FROM assist_signal
        WHERE status IN ('sent', 'held') AND expires_at_ms > ?
        """,
        (int(now_ms),),
    )


def _signal_opens(conn: Any, now_ms: int) -> tuple[tuple[str, str], ...]:
    rows = _open_signal_rows(conn, now_ms)
    if rows is None:
        return ()
    return _pairs(rows)


def _remember_open(
    slots: list[tuple[str, str]],
    seen_pairs: set[tuple[str, str]],
    symbol: str,
    side: str,
) -> None:
    if not symbol or not side:
        return
    pair = (symbol, side)
    if pair in seen_pairs:
        return
    seen_pairs.add(pair)
    slots.append(pair)


def _occupy(
    slots: list[tuple[str, str]],
    seen_pairs: set[tuple[str, str]],
    symbol: str,
    side: str,
) -> None:
    """One known side, or both slots when the side is unknown (fail closed)."""
    if side not in {"long", "short"}:
        _remember_open(slots, seen_pairs, symbol, "long")
        _remember_open(slots, seen_pairs, symbol, "short")
        return
    _remember_open(slots, seen_pairs, symbol, side)


def _mutex_opens(
    conn: Any,
    existing: Sequence[Any],
    *,
    now_ms: int,
    replacing: set[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    """Majors-mutex slots. One normalized (symbol, side) counts once.

    Existing ideas, open quick trades, open real trades, and unexpired
    sent/held cards are the same occupancy. The exact pair in ``replacing``
    is the sent/held card this scan is re-issuing and is left out. The other
    side of that symbol still counts. A real or quick position and a sent
    card for the same pair still count once.

    A side that is not long or short is unknown. It still counts (fail
    closed): that symbol fills both slots, so neither side is treated as free.
    """
    slots: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for symbol, side in (*_open_slots(existing), *_quick_opens(conn), *_real_opens(conn)):
        _occupy(slots, seen_pairs, symbol, side)
    for symbol, side in _signal_opens(conn, now_ms):
        if side in {"long", "short"} and (symbol, side) in replacing:
            continue
        _occupy(slots, seen_pairs, symbol, side)
    return tuple(slots)


def _one_card(card: TrendCard, config: GateConfig) -> tuple[GateVerdict, bool]:
    side = card.side.lower()
    ema50, ema_slope = _ema_read(
        card.bars.close,
        period=config.ema_period,
        lag=config.ema_slope_lag,
    )
    if side not in {"long", "short"}:
        verdict = _base_verdict(
            card,
            codes=(BAD_SIDE,),
            score=0.0,
            adx_value=None,
            plus_di=None,
            minus_di=None,
            structure="missing",
            atr_now=None,
            sr_level=None,
            ema50=ema50,
            ema_slope=ema_slope,
            config=config,
        )
        return verdict, False
    adx_value, plus_di, minus_di = _adx_read(card.bars, config.adx_period)
    regime = regime_codes(adx_value, plus_di, minus_di, side, config)
    if regime == (INSUFFICIENT,):
        verdict = _base_verdict(
            card,
            codes=(INSUFFICIENT,),
            score=0.0,
            adx_value=None,
            plus_di=None,
            minus_di=None,
            structure="missing",
            atr_now=None,
            sr_level=None,
            ema50=ema50,
            ema_slope=ema_slope,
            config=config,
        )
        return verdict, False
    structure = structure_label(card.bars.high, card.bars.low, config.pivot_n)
    sr_code, sr_level = sr_verdict(
        side=side,
        entry=card.entry,
        high=card.bars.high,
        low=card.bars.low,
        close=card.bars.close,
        config=config,
    )
    atr_now = _finite_at_end(atr(card.bars.high, card.bars.low, card.bars.close, config.atr_period))
    codes = (*regime, *structure_codes(structure, side, required=config.require_structure), sr_code)
    score = gate_score(
        adx_value=adx_value,
        plus_di=plus_di,
        minus_di=minus_di,
        side=side,
        structure=structure,
        sr_code=sr_code,
        config=config,
    )
    verdict = _base_verdict(
        card,
        codes=codes,
        score=score,
        adx_value=adx_value,
        plus_di=plus_di,
        minus_di=minus_di,
        structure=structure,
        atr_now=atr_now,
        sr_level=sr_level,
        ema50=ema50,
        ema_slope=ema_slope,
        config=config,
    )
    eligible = not any(code in _GATE_BLOCK for code in verdict.codes)
    return verdict, eligible


def _base_verdict(
    card: TrendCard,
    *,
    codes: tuple[str, ...],
    score: float,
    adx_value: float | None,
    plus_di: float | None,
    minus_di: float | None,
    structure: str,
    atr_now: float | None,
    sr_level: float | None,
    ema50: float | None,
    ema_slope: str | None,
    config: GateConfig,
) -> GateVerdict:
    reprice_code, gated_stop, gated_leverage = decide_reprice(
        entry=card.entry,
        stop=card.stop,
        leverage=card.leverage,
        score=score,
        prior_stop=card.prior_stop,
        prior_leverage=card.prior_leverage,
        prior_score=card.prior_score,
        min_gain=config.reprice_min_gain,
        side=card.side.lower(),
    )
    full_codes = (*codes, reprice_code) if reprice_code else codes
    return GateVerdict(
        symbol=card.symbol.upper(),
        side=card.side.lower(),
        codes=full_codes,
        score=score,
        confidence=card.confidence,
        passed=False,
        adx=adx_value,
        plus_di=plus_di,
        minus_di=minus_di,
        structure=structure,
        atr=atr_now,
        sr_level=sr_level,
        ema50=ema50,
        ema_slope=ema_slope,
        gated_stop=gated_stop,
        gated_leverage=gated_leverage,
    )


def _bad_verdict(card: TrendCard) -> GateVerdict:
    return GateVerdict(
        symbol=str(getattr(card, "symbol", "")).upper(),
        side=str(getattr(card, "side", "")).lower(),
        codes=(BAD_CARD,),
        score=0.0,
        confidence=_as_float(getattr(card, "confidence", None)) or 0.0,
        passed=False,
        adx=None,
        plus_di=None,
        minus_di=None,
        structure="missing",
        atr=None,
        sr_level=None,
        ema50=None,
        ema_slope=None,
        gated_stop=_as_float(getattr(card, "stop", None)) or 0.0,
        gated_leverage=_as_int(getattr(card, "leverage", None)) or 0,
    )


def _bad_verdict_raw() -> GateVerdict:
    return GateVerdict(
        symbol="",
        side="",
        codes=(BAD_CARD,),
        score=0.0,
        confidence=0.0,
        passed=False,
        adx=None,
        plus_di=None,
        minus_di=None,
        structure="missing",
        atr=None,
        sr_level=None,
        ema50=None,
        ema_slope=None,
        gated_stop=0.0,
        gated_leverage=0,
    )


def _adx_read(bars: OhlcBars, period: int) -> tuple[float | None, float | None, float | None]:
    """ADX, +DI, and −DI at the last closed bar. No backward fill.

    All three come from that same index. None stays None: no ADX becomes
    ``insufficient_bars``; ADX with a missing DI becomes ``di_against``
    when alignment is required.
    """
    try:
        movement = adx(bars.high, bars.low, bars.close, period)
    except (TypeError, ValueError):
        return None, None, None
    return (
        _finite_at_end(movement.adx),
        _finite_at_end(movement.plus_di),
        _finite_at_end(movement.minus_di),
    )


def _ema_read(close: Sequence[float], *, period: int, lag: int) -> tuple[float | None, str | None]:
    try:
        values = ema(close, period)
    except (TypeError, ValueError):
        return None, None
    # Logged only. Not a pass/fail input, so an older finite sample may show.
    last = latest_finite(values)
    if last is None:
        return None, None
    lag_index = len(values) - 1 - lag
    if lag_index < 0:
        return last, None
    previous = values[lag_index]
    if previous is None or not math.isfinite(previous):
        return last, None
    if last > previous:
        return last, "up"
    if last < previous:
        return last, "down"
    return last, "flat"


def _di_aligned(plus_di: float | None, minus_di: float | None, side: str) -> bool:
    if plus_di is None or minus_di is None:
        return False
    if side == "long":
        return plus_di > minus_di
    if side == "short":
        return minus_di > plus_di
    return False


def _sr_side(
    *,
    entry: float,
    levels: Sequence[_Level],
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    buffer: float,
    blocked_code: str,
    break_down: bool,
) -> tuple[str, float | None]:
    near: list[tuple[_Level, bool]] = []
    for level in levels:
        if break_down:
            touches = level.lo <= entry <= level.hi + buffer
        else:
            touches = level.lo - buffer <= entry <= level.hi
        if not touches:
            continue
        near.append((level, _unlocked(level, high, low, close, buffer, break_down=break_down)))
    if not near:
        return SR_OK, None
    locked = [(level, unlocked) for level, unlocked in near if not unlocked]
    if locked:
        level = min(locked, key=lambda item: abs(entry - item[0].hi if break_down else entry - item[0].lo))[0]
        price = level.hi if break_down else level.lo
        return blocked_code, price
    level = near[0][0]
    price = level.hi if break_down else level.lo
    return SR_BREAK_RETEST_OK, price


def _stop_on_side(side: str, entry: float, stop: float) -> bool:
    """True when ``stop`` protects ``entry``. Other sides are not this check."""
    if side == "long":
        return stop < entry
    if side == "short":
        return stop > entry
    return True


def _unlocked(
    level: _Level,
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    buffer: float,
    *,
    break_down: bool,
) -> bool:
    """True when the latest break still has a failed retest.

    The whole history after the pivot is scanned. A close back through the
    level cancels that break and any retest already seen. A later bar has to
    break again, and a bar after that break has to trade into ``level ± buffer``
    and close still beyond the level.
    """
    index = level.last_index + 1
    count = len(close)
    band_lo = level.lo - buffer
    band_hi = level.hi + buffer
    unlocked = False
    while index < count:
        if not _closed_beyond(close[index], level, break_down=break_down):
            index += 1
            continue
        index += 1
        while index < count:
            if _reclaimed(close[index], level, break_down=break_down):
                unlocked = False
                break
            traded = high[index] >= band_lo and low[index] <= band_hi
            if traded and _closed_beyond(close[index], level, break_down=break_down):
                unlocked = True
            index += 1
        else:
            return unlocked
        index += 1
    return unlocked


def _closed_beyond(close: float, level: _Level, *, break_down: bool) -> bool:
    if break_down:
        return close < level.lo
    return close > level.hi


def _reclaimed(close: float, level: _Level, *, break_down: bool) -> bool:
    if break_down:
        return close >= level.lo
    return close <= level.hi


def _loss_at_stop(value: object) -> Decimal | None:
    return _as_decimal(value)


def blank_metrics(reason: str = "compute_failed") -> ShadowMetrics:
    """Every log field null, one shared reason. The gate verdict is separate."""
    return ShadowMetrics(
        atr_ratio=None,
        symbol_open=None,
        risk_cap=None,
        structure_stop=None,
        structure_stop_r=None,
        structure_stop_pct=None,
        target_blocked=None,
        target_blocked_level=None,
        ema20_dist_atr=None,
        nearest_sr=None,
        null_reasons=tuple((name, reason) for name in _LOG_FIELDS),
    )


def _metrics_or_blank(
    card: TrendCard,
    config: GateConfig,
    bars_1h: OhlcBars,
    book: OpenBook | None,
    balance: Decimal | float | None,
    *,
    bars_1h_marked: MarkedBars | None = None,
) -> ShadowMetrics:
    try:
        return shadow_metrics(
            card,
            config,
            bars_1h=bars_1h,
            book=book,
            balance=balance,
            bars_1h_marked=bars_1h_marked,
        )
    except Exception:
        logger.exception("coin_trend_gates log fields failed symbol=%s", card.symbol)  # noqa: BLE001
        return blank_metrics()


def _metrics_for_bad(
    config: GateConfig,
    book: OpenBook | None,
    balance: Decimal | float | None,
) -> ShadowMetrics:
    card = TrendCard(
        symbol="",
        side="",
        entry=0.0,
        stop=0.0,
        leverage=0,
        confidence=0.0,
        bars=OhlcBars((), (), ()),
    )
    return _metrics_or_blank(card, config, OhlcBars((), (), ()), book, balance)


def shadow_metrics(
    card: TrendCard,
    config: GateConfig,
    *,
    bars_1h: OhlcBars,
    book: OpenBook | None,
    balance: Decimal | float | None,
    bars_1h_marked: MarkedBars | None = None,
) -> ShadowMetrics:
    """Log fields for one card. Does not read ``passed`` or ``codes``."""
    reasons: list[tuple[str, str | None]] = []
    log_bars, log_reason = _metric_ohlc(card.metric_bars, card.bars)
    if log_bars is None:
        atr_ratio, atr_reason = None, log_reason
        ema_dist, ema_reason = None, log_reason
        blocked, level, block_reason = None, None, log_reason
        near, near_reason = None, log_reason
    else:
        atr_ratio, atr_reason = _atr_ratio(log_bars, period=config.atr_period, window=config.atr_avg_window)
        ema_dist, ema_reason = _ema_dist(
            log_bars, ema_period=config.ema_fast_period, atr_period=config.atr_period
        )
        blocked, level, block_reason = _target_block(
            log_bars,
            side=card.side.lower(),
            entry=card.entry,
            card_stop=card.stop,
            config=config,
        )
        near, near_reason = _nearest_sr(log_bars, entry=card.entry, config=config)
    reasons.append(("atr_ratio", atr_reason))
    reasons.append(("ema20_dist_atr", ema_reason))
    hour_bars, hour_reason = _metric_ohlc(bars_1h_marked, bars_1h)
    if hour_bars is None:
        stop, stop_r, stop_pct = None, None, None
        stop_reasons = tuple(
            (name, hour_reason) for name in ("structure_stop", "structure_stop_r", "structure_stop_pct")
        )
    else:
        stop, stop_r, stop_pct, stop_reasons = _structure_fields(
            hour_bars,
            side=card.side.lower(),
            entry=card.entry,
            card_stop=card.stop,
            atr_period=config.atr_period,
            pivot_n=config.struct_pivot_n_1h,
            mult=config.struct_stop_atr_mult,
        )
    reasons.extend(stop_reasons)
    reasons.append(("target_blocked", block_reason))
    if block_reason is not None:
        reasons.append(("target_blocked_level", block_reason))
    reasons.append(("nearest_sr", near_reason))
    opened, open_reason = _symbol_open(book, card.symbol)
    reasons.append(("symbol_open", open_reason))
    cap, cap_reason = _risk_view(book, balance, card.loss_at_stop, config.risk_cap_pct)
    reasons.append(("risk_cap", cap_reason))
    return ShadowMetrics(
        atr_ratio=atr_ratio,
        symbol_open=opened,
        risk_cap=cap,
        structure_stop=stop,
        structure_stop_r=stop_r,
        structure_stop_pct=stop_pct,
        target_blocked=blocked,
        target_blocked_level=level,
        ema20_dist_atr=ema_dist,
        nearest_sr=near,
        null_reasons=tuple((key, reason) for key, reason in reasons if reason is not None),
    )


def _atr_ratio(bars: OhlcBars, *, period: int, window: int) -> tuple[float | None, str | None]:
    """Last ATR / mean of ATR on the last ``window`` bars. Holes are not skipped."""
    if window < 1 or len(bars.close) < window:
        return None, INSUFFICIENT
    try:
        values = atr(bars.high, bars.low, bars.close, period)
    except (TypeError, ValueError):
        return None, INSUFFICIENT
    numbers: list[float] = []
    for value in values[-window:]:
        number = _finite_number(value)
        if number is None:
            return None, INSUFFICIENT
        numbers.append(number)
    mean = sum(numbers) / window
    if mean == 0:
        return None, "atr_avg_zero"
    return numbers[-1] / mean, None


def _ema_dist(bars: OhlcBars, *, ema_period: int, atr_period: int) -> tuple[float | None, str | None]:
    """Signed (close − EMA) / ATR at the last bar. No backward fill."""
    if not bars.close:
        return None, INSUFFICIENT
    try:
        ema_values = ema(bars.close, ema_period)
        atr_values = atr(bars.high, bars.low, bars.close, atr_period)
    except (TypeError, ValueError):
        return None, INSUFFICIENT
    last_ema = _finite_at_end(ema_values)
    last_atr = _finite_at_end(atr_values)
    close = _finite_number(bars.close[-1])
    if last_ema is None or last_atr is None or close is None:
        return None, INSUFFICIENT
    if last_atr == 0:
        return None, "atr_zero"
    return (close - last_ema) / last_atr, None


def _structure_fields(
    bars: OhlcBars,
    *,
    side: str,
    entry: float,
    card_stop: float,
    atr_period: int,
    pivot_n: int,
    mult: float,
) -> tuple[float | None, float | None, float | None, tuple[tuple[str, str | None], ...]]:
    names = ("structure_stop", "structure_stop_r", "structure_stop_pct")

    def blocked(
        reason: str,
    ) -> tuple[float | None, float | None, float | None, tuple[tuple[str, str | None], ...]]:
        return None, None, None, tuple((name, reason) for name in names)

    if not bars.close:
        return blocked("no_1h_bars")
    if side not in {"long", "short"}:
        return blocked(BAD_SIDE)
    try:
        atr_values = atr(bars.high, bars.low, bars.close, atr_period)
        pivots = swing_pivots(bars.high, bars.low, pivot_n)
    except (TypeError, ValueError):
        return blocked(INSUFFICIENT)
    atr_now = _finite_at_end(atr_values)
    kind = "low" if side == "long" else "high"
    swings = [pivot for pivot in pivots if pivot.kind == kind]
    if atr_now is None or atr_now < 0 or not swings:
        return blocked(INSUFFICIENT)
    last = swings[-1].price
    stop = last - mult * atr_now if side == "long" else last + mult * atr_now
    if not _stop_on_side(side, entry, stop):
        return blocked("stop_wrong_side")
    if abs(entry - card_stop) == 0:
        r_value: float | None = None
        r_reason: str | None = "zero_r"
    else:
        r_value = abs(entry - stop) / abs(entry - card_stop)
        r_reason = None
    if entry == 0:
        pct_value: float | None = None
        pct_reason: str | None = "bad_entry"
    else:
        pct_value = (stop - entry) / entry * 100.0
        pct_reason = None
    return (
        stop,
        r_value,
        pct_value,
        (
            ("structure_stop", None),
            ("structure_stop_r", r_reason),
            ("structure_stop_pct", pct_reason),
        ),
    )


def _target_block(
    bars: OhlcBars,
    *,
    side: str,
    entry: float,
    card_stop: float,
    config: GateConfig,
) -> tuple[bool | None, float | None, str | None]:
    """True when an opposing level's near edge is strictly inside the R room.

    The far end ``entry ± COIN_TREND_TARGET_ROOM_R × R`` is exclusive, and so
    is entry itself. The near edge is the zone side first touched from entry
    (the low of a resistance for a long, the high of a support for a short).
    """
    if side not in {"long", "short"}:
        return None, None, BAD_SIDE
    if not bars.close:
        return None, None, INSUFFICIENT
    reach_r = abs(entry - card_stop)
    if reach_r == 0:
        return None, None, "zero_r"
    atr_now = _atr_last(bars, config.atr_period)
    if atr_now is None:
        return None, None, INSUFFICIENT
    kind = "high" if side == "long" else "low"
    points = _pivot_points(bars, n=config.pivot_n, lookback=config.sr_lookback, kind=kind)
    if points is None:
        return None, None, INSUFFICIENT
    reach = config.target_room_r * reach_r
    levels = _levels_with_min_touches(
        points,
        gap=config.sr_buffer_atr * atr_now,
        min_touches=config.target_room_min_touches,
    )
    hits: list[float] = []
    for level in levels:
        ahead = _ahead(side, entry, reach, level)
        if ahead is not None:
            hits.append(ahead)
    if not hits:
        return False, None, None
    price = min(hits, key=lambda item: (abs(item - entry), item))
    return True, price, None


def _ahead(side: str, entry: float, reach: float, level: _Level) -> float | None:
    if reach <= 0:
        return None
    if side == "long" and entry < level.lo < entry + reach:
        return level.lo
    if side == "short" and entry - reach < level.hi < entry:
        return level.hi
    return None


def _nearest_sr(
    bars: OhlcBars,
    *,
    entry: float,
    config: GateConfig,
) -> tuple[NearLevel | None, str | None]:
    """Closest 4h level on either side. A single swing counts, as in the S/R gate."""
    if not bars.close:
        return None, INSUFFICIENT
    atr_now = _atr_last(bars, config.atr_period)
    if atr_now is None:
        return None, INSUFFICIENT
    if atr_now == 0:
        return None, "atr_zero"
    found: list[tuple[float, float, str]] = []
    for kind, side_name in (("low", "support"), ("high", "resistance")):
        points = _pivot_points(bars, n=config.pivot_n, lookback=config.sr_lookback, kind=kind)
        if points is None:
            return None, INSUFFICIENT
        levels = cluster_prices(points, gap=config.sr_buffer_atr * atr_now, min_touches=config.sr_min_touches)
        for level in levels:
            price = _zone_edge(level, entry)
            distance = 0.0 if level.lo <= entry <= level.hi else abs(entry - price)
            found.append((distance, price, side_name))
    if not found:
        return None, "no_sr_level"
    if entry == 0:
        return None, "bad_entry"
    distance, price, side_name = min(
        found, key=lambda item: (item[0], item[1], 0 if item[2] == "support" else 1)
    )
    return NearLevel(price, side_name, distance / atr_now, distance / abs(entry) * 100.0), None


def _zone_edge(level: _Level, entry: float) -> float:
    if entry <= level.lo:
        return level.lo
    if entry >= level.hi:
        return level.hi
    if abs(entry - level.lo) <= abs(entry - level.hi):
        return level.lo
    return level.hi


def _pivot_points(
    bars: OhlcBars,
    *,
    n: int,
    lookback: int,
    kind: str,
) -> tuple[tuple[int, float], ...] | None:
    try:
        pivots = swing_pivots(bars.high, bars.low, n)
    except (TypeError, ValueError):
        return None
    start = max(0, len(bars.close) - lookback)
    return tuple(
        (pivot.index, pivot.price) for pivot in pivots if pivot.kind == kind and pivot.index >= start
    )


def _atr_last(bars: OhlcBars, period: int) -> float | None:
    try:
        values = atr(bars.high, bars.low, bars.close, period)
    except (TypeError, ValueError):
        return None
    value = _finite_at_end(values)
    if value is None or value < 0:
        return None
    return value


def _levels_with_min_touches(
    points: Sequence[tuple[int, float]],
    *,
    gap: float,
    min_touches: int,
) -> tuple[_Level, ...]:
    """Zones with at least ``min_touches`` swings. A lone swing is not a level."""
    if not points or min_touches < 1:
        return ()
    ordered = sorted(points, key=lambda item: (item[1], item[0]))
    groups: list[list[tuple[int, float]]] = [[ordered[0]]]
    for index, price in ordered[1:]:
        if price - groups[-1][-1][1] <= gap:
            groups[-1].append((index, price))
        else:
            groups.append([(index, price)])
    levels: list[_Level] = []
    for group in groups:
        if len(group) < min_touches:
            continue
        prices = [price for _, price in group]
        levels.append(
            _Level(
                lo=min(prices),
                hi=max(prices),
                last_index=max(index for index, _ in group),
            )
        )
    return tuple(levels)


def _symbol_open(book: OpenBook | None, symbol: str) -> tuple[bool | None, str | None]:
    if book is None:
        return None, "account_data_unavailable"
    return symbol.upper() in book.symbols, None


def _risk_view(
    book: OpenBook | None,
    balance: Decimal | float | None,
    card_loss: object,
    cap_pct: float,
) -> tuple[RiskCapView | None, str | None]:
    if book is None or not book.risk_known:
        return None, "account_data_unavailable"
    bal = _as_decimal(balance)
    loss = _as_decimal(card_loss)
    if bal is None or bal <= 0:
        return None, "account_data_unavailable"
    if loss is None or loss < 0:
        return None, "card_risk_missing"
    cap = _as_decimal(cap_pct)
    if cap is None:
        return None, "account_data_unavailable"
    open_pct = book.open_risk_usdt / bal * Decimal(100)
    card_pct = loss / bal * Decimal(100)
    total = open_pct + card_pct
    return (
        RiskCapView(
            open_risk_pct=float(open_pct),
            card_risk_pct=float(card_pct),
            total_pct=float(total),
            cap_pct=float(cap),
            over_cap=total > cap,
        ),
        None,
    )


def read_open_book(
    conn: Any,
    existing: Sequence[Any],
    *,
    now_ms: int,
    replacing: tuple[str, str] | None = None,
) -> OpenBook | None:
    """Open symbols and USDT at risk from the scan plus local rows.

    A failed read returns None (``account_data_unavailable``). An empty table
    is a real empty book. Dollars are deduped by normalized (symbol, side)
    across existing ideas, open quick trades, open real trades, and unexpired
    sent/held cards. The same pair counts once. The opposite side still
    counts. ``replacing`` is the card's symbol and side: that sent/held row
    is left out, because the card replaces it. The symbol still counts as
    open, and the other side of that symbol still counts.

    A side that is not long or short is unknown. It still counts (fail
    closed): its dollars are added once under that symbol and are not treated
    as the same position as a known long or short.
    """
    quick = _fetch(conn, "SELECT symbol, side, risk_usdt FROM assist_quick_trade WHERE status='open'", ())
    real = _fetch(conn, "SELECT symbol, side, loss_at_stop FROM assist_real_trade WHERE status='open'", ())
    signals = _open_signal_rows(conn, now_ms)
    if quick is None or real is None or signals is None:
        return None
    symbols: set[str] = set()
    counted: set[tuple[str, str]] = set()
    total = Decimal(0)
    known = True
    for idea in existing:
        raw = getattr(idea, "symbol", None)
        total, known = _add_risk(
            symbols=symbols,
            counted=counted,
            total=total,
            known=known,
            symbol=raw.strip().upper() if isinstance(raw, str) else "",
            side=_known_side(getattr(idea, "side", None)),
            risk=getattr(idea, "risk_usdt", None),
        )
    total, known = _absorb(
        quick, risk_name="risk_usdt", symbols=symbols, counted=counted, total=total, known=known
    )
    total, known = _absorb(
        real,
        risk_name="loss_at_stop",
        symbols=symbols,
        counted=counted,
        total=total,
        known=known,
    )
    total, known = _add_signal_risk(
        signals,
        symbols=symbols,
        counted=counted,
        total=total,
        known=known,
        replacing=replacing,
    )
    return OpenBook(symbols=frozenset(symbols), open_risk_usdt=total, risk_known=known)


def _add_signal_risk(
    rows: Sequence[Any],
    *,
    symbols: set[str],
    counted: set[tuple[str, str]],
    total: Decimal,
    known: bool,
    replacing: tuple[str, str] | None,
) -> tuple[Decimal, bool]:
    replace_symbol = ""
    replace_side = ""
    if replacing is not None:
        raw_symbol = replacing[0]
        replace_symbol = raw_symbol.strip().upper() if isinstance(raw_symbol, str) else ""
        replace_side = _known_side(replacing[1])
    for row in rows:
        sym = _symbol_text(_named(row, "symbol"))
        if not sym:
            continue
        symbols.add(sym)
        side = _known_side(_named(row, "side"))
        if side in {"long", "short"} and sym == replace_symbol and side == replace_side:
            continue
        total, known = _add_risk(
            symbols=symbols,
            counted=counted,
            total=total,
            known=known,
            symbol=sym,
            side=side,
            risk=_named(row, "loss_at_stop"),
        )
    return total, known


def _side_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _known_side(value: object) -> str:
    """``long`` or ``short``. Any other value is unknown and still counts."""
    side = _side_text(value)
    if side in {"long", "short"}:
        return side
    return ""


def _add_risk(
    *,
    symbols: set[str],
    counted: set[tuple[str, str]],
    total: Decimal,
    known: bool,
    symbol: str,
    side: str,
    risk: object,
) -> tuple[Decimal, bool]:
    """Add dollars once per (symbol, side). Unknown side is its own pair."""
    if not symbol:
        return total, known
    symbols.add(symbol)
    key = (symbol, side if side in {"long", "short"} else "")
    if key in counted:
        return total, known
    amount = _as_decimal(risk)
    if amount is None or amount < 0:
        return total, False
    counted.add(key)
    return total + amount, known


def _absorb(
    rows: Sequence[Any],
    *,
    risk_name: str,
    symbols: set[str],
    counted: set[tuple[str, str]],
    total: Decimal,
    known: bool,
) -> tuple[Decimal, bool]:
    for row in rows:
        total, known = _add_risk(
            symbols=symbols,
            counted=counted,
            total=total,
            known=known,
            symbol=_symbol_text(_named(row, "symbol")),
            side=_known_side(_named(row, "side")),
            risk=_named(row, risk_name),
        )
    return total, known


def _fetch(conn: Any, sql: str, params: tuple[object, ...]) -> list[Any] | None:
    try:
        return list(conn.execute(sql, params).fetchall())
    except Exception:
        logger.warning("coin_trend_gates account read failed")  # noqa: BLE001
        return None


def _named(row: Any, name: str) -> Any:
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return None


def _symbol_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().upper()


def _as_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if not number.is_finite():
        return None
    return number


def _line(verdict: GateVerdict, metrics: ShadowMetrics) -> str:
    payload: dict[str, object] = {
        "adx": _round(verdict.adx),
        "atr": _round(verdict.atr),
        "codes": list(verdict.codes),
        "confidence": _round(verdict.confidence),
        "ema50": _round(verdict.ema50),
        "ema_slope": verdict.ema_slope,
        "gated_leverage": verdict.gated_leverage,
        "gated_stop": _round(verdict.gated_stop),
        "minus_di": _round(verdict.minus_di),
        "passed": verdict.passed,
        "plus_di": _round(verdict.plus_di),
        "score": _round(verdict.score),
        "side": verdict.side,
        "sr_level": _round(verdict.sr_level),
        "structure": verdict.structure,
        "symbol": verdict.symbol,
    }
    payload.update(_metrics_payload(metrics))
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _metrics_payload(metrics: ShadowMetrics) -> dict[str, object]:
    risk: dict[str, object] | None = None
    if metrics.risk_cap is not None:
        risk = {
            "cap_pct": _round(metrics.risk_cap.cap_pct),
            "card_risk_pct": _round(metrics.risk_cap.card_risk_pct),
            "open_risk_pct": _round(metrics.risk_cap.open_risk_pct),
            "over_cap": metrics.risk_cap.over_cap,
            "total_pct": _round(metrics.risk_cap.total_pct),
        }
    near: dict[str, object] | None = None
    if metrics.nearest_sr is not None:
        near = {
            "dist_atr": _round(metrics.nearest_sr.dist_atr),
            "dist_pct": _round(metrics.nearest_sr.dist_pct),
            "price": _round(metrics.nearest_sr.price),
            "side": metrics.nearest_sr.side,
        }
    return {
        "atr_ratio": _round(metrics.atr_ratio),
        "ema20_dist_atr": _round(metrics.ema20_dist_atr),
        "nearest_sr": near,
        "null_reasons": dict(metrics.null_reasons),
        "risk_cap": risk,
        "structure_stop": _round(metrics.structure_stop),
        "structure_stop_pct": _round(metrics.structure_stop_pct),
        "structure_stop_r": _round(metrics.structure_stop_r),
        "symbol_open": metrics.symbol_open,
        "target_blocked": metrics.target_blocked,
        "target_blocked_level": _round(metrics.target_blocked_level),
    }


def _round(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, 6)


def _field(row: Any, name: str, index: int) -> Any:
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        try:
            return row[index]
        except (IndexError, KeyError, TypeError):
            return None


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or isinstance(value, float):
        return None
    if isinstance(value, int):
        return value
    return None
