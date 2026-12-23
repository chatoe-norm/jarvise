"""Catalog numbers for the trading-model evaluator. The only settings reader."""

from __future__ import annotations

from dataclasses import dataclass

from jarvise_review.settings_view import review_float, review_int
from jarvise_trader.read_settings import catalog_float, catalog_int
from jarvise_trader.settings import TraderSettings


@dataclass(frozen=True)
class EvaluatorThresholds:
    """Resolved catalog keys. ``evaluate()`` reads these numbers and never settings."""

    min_r_main: float
    min_r_quick: float
    adx_min: float
    adx_rising_min_delta: float
    di_gap_min: float
    opposing_zone_atr: float
    stop_buffer_atr: float
    tp_before_edge_atr: float
    max_stale_bars: int
    max_chase_r: float
    swing_fractal_k: int
    zone_lookback_4h: int
    atr_period: int
    adx_period: int
    min_bars_4h: int
    local_range_bars: int
    local_range_atr_mult: float
    mid_range_pct_low: float
    mid_range_pct_high: float
    adx_range: int
    stop_liq_buffer_pct: float
    stop_liq_buffer_atr_mult: float
    stop_liq_min_ticks: int
    max_pullback_atr4h_main: float
    max_pullback_atr1h_quick: float
    range_pos_decimals: int


def evaluator_thresholds(settings: TraderSettings) -> EvaluatorThresholds:
    """Resolve every evaluator threshold from an already loaded snapshot."""
    return EvaluatorThresholds(
        min_r_main=review_float(settings, "REVIEWER_MIN_R_MAIN"),
        min_r_quick=review_float(settings, "REVIEWER_MIN_R_QUICK"),
        adx_min=review_float(settings, "REVIEWER_ADX_MIN"),
        adx_rising_min_delta=review_float(settings, "REVIEWER_ADX_RISING_MIN_DELTA"),
        di_gap_min=review_float(settings, "REVIEWER_DI_GAP_MIN"),
        opposing_zone_atr=review_float(settings, "REVIEWER_OPPOSING_ZONE_ATR"),
        stop_buffer_atr=review_float(settings, "REVIEWER_STOP_BUFFER_ATR"),
        tp_before_edge_atr=review_float(settings, "REVIEWER_TP_BEFORE_EDGE_ATR"),
        max_stale_bars=review_int(settings, "REVIEWER_MAX_STALE_BARS"),
        max_chase_r=review_float(settings, "REVIEWER_MAX_CHASE_R"),
        swing_fractal_k=review_int(settings, "REVIEWER_SWING_FRACTAL_K"),
        zone_lookback_4h=review_int(settings, "REVIEWER_ZONE_LOOKBACK_4H"),
        atr_period=review_int(settings, "REVIEWER_ATR_PERIOD"),
        adx_period=review_int(settings, "REVIEWER_ADX_PERIOD"),
        min_bars_4h=review_int(settings, "REVIEWER_MIN_BARS_4H"),
        local_range_bars=review_int(settings, "REVIEWER_LOCAL_RANGE_BARS"),
        local_range_atr_mult=review_float(settings, "REVIEWER_LOCAL_RANGE_ATR_MULT"),
        mid_range_pct_low=review_float(settings, "REVIEWER_MID_RANGE_PCT_LOW"),
        mid_range_pct_high=review_float(settings, "REVIEWER_MID_RANGE_PCT_HIGH"),
        adx_range=catalog_int(settings, "ADX_RANGE"),
        stop_liq_buffer_pct=catalog_float(settings, "STOP_LIQ_BUFFER_PCT"),
        stop_liq_buffer_atr_mult=catalog_float(settings, "STOP_LIQ_BUFFER_ATR_MULT"),
        stop_liq_min_ticks=catalog_int(settings, "STOP_LIQ_MIN_TICKS"),
        max_pullback_atr4h_main=review_float(settings, "REVIEWER_MAX_PULLBACK_ATR4H_MAIN"),
        max_pullback_atr1h_quick=review_float(settings, "REVIEWER_MAX_PULLBACK_ATR1H_QUICK"),
        range_pos_decimals=review_int(settings, "REVIEWER_RANGE_POS_DECIMALS"),
    )
