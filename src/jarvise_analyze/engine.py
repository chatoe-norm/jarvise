"""Deterministic paper analyzer (no orders).

Uses stored indicators only. Doctrine: structure first, oscillators as context,
stops >= 1.5x ATR, FLAT below confidence threshold, never full Kelly.
Optional HTF confirm (T2.3) via ``analyze_mtf`` / ``JARVISE_ANALYZE_MTF``.

Thresholds live in ``jarvise_analyze.settings``. The names below stay bound to
the code defaults so existing importers keep today's values.
"""

from __future__ import annotations

import hashlib
import math
import os
from typing import Any

from jarvise_analyze.settings import (
    _UNSET,
    DEFAULT_ANALYZER_SETTINGS,
    AnalyzerSettings,
    _Omitted,
    htf_timeframe_from_env,
    mtf_enabled_from_env,
    resolve_analyzer_settings,
    resolve_confidence_threshold,
)

# Back-compat aliases. Other layers import these. Env overrides do not move them.
CONFIDENCE_THRESHOLD = DEFAULT_ANALYZER_SETTINGS.confidence_threshold
ATR_STOP_MULT = DEFAULT_ANALYZER_SETTINGS.atr_stop_mult
RANGE_EMA_PCT = DEFAULT_ANALYZER_SETTINGS.range_ema_pct
CHAOTIC_ATR_PCT = DEFAULT_ANALYZER_SETTINGS.chaotic_atr_pct
MAX_SIZE_PCT = DEFAULT_ANALYZER_SETTINGS.max_size_pct
BASE_SIZE_PCT = DEFAULT_ANALYZER_SETTINGS.base_size_pct
DEFAULT_HTF = DEFAULT_ANALYZER_SETTINGS.htf_tf


def mtf_enabled() -> bool:
    """HTF confirm on by default once wired; set JARVISE_ANALYZE_MTF=false to disable."""
    return mtf_enabled_from_env(os.environ)


def htf_timeframe() -> str:
    return htf_timeframe_from_env(os.environ)


def analyze_snapshot(
    candle: dict[str, Any],
    *,
    confidence_threshold: float | None | _Omitted = _UNSET,
    settings: AnalyzerSettings | None = None,
) -> dict[str, Any]:
    """Classify one closed candle into analysis_output fields.

    Omitted ``confidence_threshold`` uses ``settings`` (default 0.55). An
    explicit float wins over ``settings``. An explicit ``None`` is compared
    as in e9b5d70: a long or short lean raises ``TypeError`` at ``>=``; a
    flat lean does not compare and returns.
    """
    cfg = resolve_analyzer_settings(settings)
    threshold = resolve_confidence_threshold(cfg, confidence_threshold)
    symbol = str(candle["symbol"]).upper()
    timeframe = str(candle.get("timeframe") or "")
    timestamp = int(candle["timestamp"])
    close = _num(candle.get("close"))
    atr = _num(candle.get("atr_14"))
    rsi = _num(candle.get("rsi_14"))
    ema20 = _num(candle.get("ema_20"))
    ema200 = _num(candle.get("ema_200"))

    if close is None or atr is None or ema20 is None or ema200 is None or close <= 0:
        return _result(
            symbol,
            timeframe,
            timestamp,
            regime="chaotic",
            action="flat",
            confidence=cfg.conf_insufficient,
            invalidation=None,
            size=0.0,
            thesis="Insufficient indicators (warm-up or missing); stay flat.",
        )

    atr_pct = atr / close
    ema_gap_pct = abs(ema20 - ema200) / close
    bullish_stack = ema20 > ema200
    bearish_stack = ema20 < ema200

    if atr_pct >= cfg.chaotic_atr_pct and _rsi_conflicts(bullish_stack, bearish_stack, rsi, cfg):
        regime = "chaotic"
        lean = "flat"
        confidence = cfg.conf_chaotic
        thesis = f"Chaotic: ATR {atr_pct:.1%} with momentum conflict vs EMA stack; flat."
    elif ema_gap_pct < cfg.range_ema_pct:
        regime = "range"
        lean = "flat"
        confidence = cfg.conf_range
        thesis = f"Range: EMA gap {ema_gap_pct:.2%} of price; no directional stack."
    elif bullish_stack:
        regime = "trend_up"
        lean = "long"
        confidence = _trend_confidence(rsi, side="long", settings=cfg)
        if close < ema20:
            confidence = max(cfg.conf_min, confidence - cfg.conf_ema20_penalty)
        thesis = (
            f"Trend up: EMA20 {ema20:.4g} > EMA200 {ema200:.4g}; RSI={rsi if rsi is not None else 'n/a'}."
        )
    elif bearish_stack:
        regime = "trend_down"
        lean = "short"
        confidence = _trend_confidence(rsi, side="short", settings=cfg)
        if close > ema20:
            confidence = max(cfg.conf_min, confidence - cfg.conf_ema20_penalty)
        thesis = (
            f"Trend down: EMA20 {ema20:.4g} < EMA200 {ema200:.4g}; RSI={rsi if rsi is not None else 'n/a'}."
        )
    else:
        regime = "range"
        lean = "flat"
        confidence = cfg.conf_no_stack
        thesis = "No clear EMA stack alignment; treat as range / flat."

    action = lean
    size = 0.0
    invalidation = None
    # Any keeps the e9b5d70 operators. Explicit None raises TypeError from >= / <
    # and never reaches the f-string; a flat lean skips both comparisons.
    gate: Any = threshold
    if lean in ("long", "short") and confidence >= gate:
        invalidation = close - cfg.atr_stop_mult * atr if lean == "long" else close + cfg.atr_stop_mult * atr
        size = min(cfg.max_size_pct, round(cfg.base_size_pct * confidence, 4))
    else:
        action = "flat"
        size = 0.0
        if lean in ("long", "short") and confidence < gate:
            thesis += f" Confidence {confidence:.2f} < {gate:.2f}; FLAT."

    return _result(
        symbol,
        timeframe,
        timestamp,
        regime=regime,
        action=action,
        confidence=round(confidence, 4),
        invalidation=round(invalidation, 8) if invalidation is not None else None,
        size=size,
        thesis=thesis,
    )


def analyze_mtf(
    ltf_candle: dict[str, Any],
    htf_candle: dict[str, Any] | None,
    *,
    confidence_threshold: float | None | _Omitted = _UNSET,
    settings: AnalyzerSettings | None = None,
) -> dict[str, Any]:
    """LTF signal only when HTF regime agrees; else force flat (fail-closed).

    ``confidence_threshold`` is forwarded to both snapshots, including an
    explicit ``None``.
    """
    cfg = resolve_analyzer_settings(settings)
    threshold = resolve_confidence_threshold(cfg, confidence_threshold)
    ltf = analyze_snapshot(ltf_candle, confidence_threshold=threshold, settings=cfg)
    if htf_candle is None:
        return _force_flat(
            ltf,
            reason="htf_missing",
            thesis_suffix=" HTF candle missing; stay flat.",
        )
    htf = analyze_snapshot(htf_candle, confidence_threshold=threshold, settings=cfg)
    htf_regime = str(htf.get("regime_state") or "")
    ltf["htf_regime"] = htf_regime
    ltf["htf_timeframe"] = str(htf_candle.get("timeframe") or "")
    if ltf["action"] == "flat":
        ltf["thesis"] = f"{ltf['thesis']} HTF={htf_regime}."
        return ltf
    if htf_regime == "chaotic":
        return _force_flat(
            ltf,
            reason="htf_conflict",
            thesis_suffix=f" HTF chaotic; flatten LTF {ltf['action']}.",
        )
    if htf_regime == "range":
        return _force_flat(
            ltf,
            reason="htf_range",
            thesis_suffix=" HTF range; no directional LTF.",
        )
    if htf_regime == "trend_up" and ltf["action"] != "long":
        return _force_flat(
            ltf,
            reason="htf_conflict",
            thesis_suffix=f" HTF trend_up conflicts with LTF {ltf['action']}.",
        )
    if htf_regime == "trend_down" and ltf["action"] != "short":
        return _force_flat(
            ltf,
            reason="htf_conflict",
            thesis_suffix=f" HTF trend_down conflicts with LTF {ltf['action']}.",
        )
    ltf["thesis"] = f"{ltf['thesis']} HTF {htf_regime} confirms."
    ltf["mtf_reason"] = "htf_confirm"
    return ltf


def _force_flat(
    base: dict[str, Any],
    *,
    reason: str,
    thesis_suffix: str,
) -> dict[str, Any]:
    out = dict(base)
    out["action"] = "flat"
    out["size_pct_equity"] = 0.0
    out["invalidation_price"] = None
    out["thesis"] = f"{base.get('thesis') or ''}{thesis_suffix}".strip()
    out["mtf_reason"] = reason
    # Re-hash analysis_id so MTF flats do not collide with the unfiltered LTF id.
    material = (
        f"{out['symbol']}|{out['timeframe']}|{out['timestamp']}|{out['regime_state']}|"
        f"flat|{out['confidence_score']:.4f}|None|0.0000|{reason}"
    )
    out["analysis_id"] = hashlib.sha256(material.encode()).hexdigest()[:12]
    return out


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _rsi_conflicts(
    bullish: bool,
    bearish: bool,
    rsi: float | None,
    settings: AnalyzerSettings,
) -> bool:
    if rsi is None:
        return False
    if bullish and rsi < settings.conf_rsi_conflict_long:
        return True
    if bearish and rsi > settings.conf_rsi_conflict_short:
        return True
    return False


def _trend_confidence(rsi: float | None, *, side: str, settings: AnalyzerSettings) -> float:
    conf = settings.conf_base
    if rsi is None:
        return conf
    if side == "long":
        if settings.conf_rsi_long_lo <= rsi <= settings.conf_rsi_long_hi:
            conf += settings.conf_rsi_bonus
        elif rsi < settings.conf_rsi_long_os:
            conf -= settings.conf_rsi_penalty
        elif rsi > settings.conf_rsi_long_ob:
            conf -= settings.conf_rsi_extreme
    else:
        if settings.conf_rsi_short_lo <= rsi <= settings.conf_rsi_short_hi:
            conf += settings.conf_rsi_bonus
        elif rsi > settings.conf_rsi_short_ob:
            conf -= settings.conf_rsi_penalty
        elif rsi < settings.conf_rsi_short_os:
            conf -= settings.conf_rsi_extreme
    return max(settings.conf_min, min(settings.conf_max, conf))


def _result(
    symbol: str,
    timeframe: str,
    timestamp: int,
    *,
    regime: str,
    action: str,
    confidence: float,
    invalidation: float | None,
    size: float,
    thesis: str,
) -> dict[str, Any]:
    material = (
        f"{symbol}|{timeframe}|{timestamp}|{regime}|{action}|{confidence:.4f}|{invalidation}|{size:.4f}"
    )
    analysis_id = hashlib.sha256(material.encode()).hexdigest()[:12]
    return {
        "analysis_id": analysis_id,
        "timestamp": timestamp,
        "symbol": symbol,
        "timeframe": timeframe,
        "regime_state": regime,
        "confidence_score": confidence,
        "action": action,
        "invalidation_price": invalidation,
        "size_pct_equity": size,
        "thesis": thesis,
    }
