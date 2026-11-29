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
symbol A–Z. The EMA (default period 50, slope lag 3) is recorded on the
verdict and is not a pass/fail gate. The log key stays ``ema50``. A missing
EMA may repeat an older finite sample.

ADX, +DI, −DI, and the ATR used for the S/R buffer are the last closed bar
only. A missing sample is not filled from an older bar. No ADX at that bar
is ``insufficient_bars`` (DI is not consulted). ADX with a missing DI is
``di_against`` when alignment is required. A missing ATR is ``sr_unavailable``.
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
_BAR_FLOOR = 150
_BAR_CAP = 5000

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


@dataclass(frozen=True, slots=True)
class OhlcBars:
    """Closed 4h bars, oldest first."""

    high: tuple[float, ...]
    low: tuple[float, ...]
    close: tuple[float, ...]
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
    )


def bar_limit(config: GateConfig) -> int:
    """How many closed 4h bars to load. At least 150, never above 5000.

    The count covers ADX warm-up, the first Wilder ATR (``atr_period + 1``
    bars), and the EMA period plus its slope lag. A longer S/R lookback wins
    when it is larger.
    """
    warmup = max(
        2 * config.adx_period + config.pivot_n + 5,
        config.atr_period + 1,
        config.ema_period + config.ema_slope_lag,
    )
    return min(_BAR_CAP, max(config.sr_lookback, warmup, _BAR_FLOOR))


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
    Indicators and pivots then see this same series. No network and no writes.
    """
    rows = conn.execute(
        """
        SELECT timestamp, high, low, close
        FROM market_technicals
        WHERE symbol=? AND timeframe='4h'
          AND timestamp + ? <= ?
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (symbol.upper(), FOUR_H_MS, int(now_ms), int(limit)),
    ).fetchall()
    parsed: list[tuple[int, float, float, float]] = []
    for row in reversed(rows):
        open_ms = _as_int(_field(row, "timestamp", 0))
        high = _as_float(_field(row, "high", 1))
        low = _as_float(_field(row, "low", 2))
        close = _as_float(_field(row, "close", 3))
        if open_ms is None or high is None or low is None or close is None:
            continue
        if high < low:
            continue
        parsed.append((open_ms, high, low, close))
    return OhlcBars(
        high=tuple(item[1] for item in parsed),
        low=tuple(item[2] for item in parsed),
        close=tuple(item[3] for item in parsed),
        open_ms=tuple(item[0] for item in parsed),
    )


def shadow_log_scan(
    conn: Any,
    *,
    candidates: Sequence[Any],
    existing: Sequence[Any],
    now_ms: int,
    env: Mapping[str, str] | None = None,
) -> None:
    """Log one JSON line per card. Swallows errors. Does not mutate inputs."""
    try:
        _shadow_log_scan(conn, candidates=candidates, existing=existing, now_ms=now_ms, env=env)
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
) -> None:
    settings = load_trader_settings({} if env is None else coin_trend_env(env), quiet=True)
    if catalog_str(settings, "COIN_TREND_GATES_MODE") != "shadow":
        return
    if not candidates:
        return
    config = gate_config(settings)
    limit = bar_limit(config)
    opens = _open_slots(existing) + _quick_opens(conn)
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
            logger.info("coin_trend_gates %s", _line(_bad_verdict_raw()))
            continue
        cards.append(card)
    for verdict in evaluate_cards(cards, settings, opens):
        logger.info("coin_trend_gates %s", _line(verdict))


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
    bars = load_4h_ohlc(conn, symbol, limit=limit, now_ms=now_ms)
    prior_stop, prior_leverage, prior_score = _prior_fields(
        conn,
        symbol=symbol,
        side=side,
        bars=bars,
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
    )


def _prior_fields(
    conn: Any,
    *,
    symbol: str,
    side: str,
    bars: OhlcBars,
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
    sliced = closed_before(bars, created_at)
    if not sliced.close:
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
    found: list[tuple[str, str]] = []
    for row in rows:
        symbol = _field(row, "symbol", 0)
        side = _field(row, "side", 1)
        if symbol is None or side is None:
            continue
        found.append((str(symbol).upper(), str(side).lower()))
    return tuple(found)


def _open_slots(existing: Sequence[Any]) -> tuple[tuple[str, str], ...]:
    slots: list[tuple[str, str]] = []
    for idea in existing:
        symbol = getattr(idea, "symbol", None)
        side = getattr(idea, "side", None)
        if symbol is None or side is None:
            continue
        slots.append((str(symbol).upper(), str(side).lower()))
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


def _line(verdict: GateVerdict) -> str:
    payload = {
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
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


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
