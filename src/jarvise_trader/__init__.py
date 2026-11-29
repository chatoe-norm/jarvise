"""Hermes trader settings and pure indicators (S1).

Nothing in this package reads the process environment on import, and nothing
here is wired into Main, assist, analyze, ingest, trade, or jobs.
"""

from jarvise_trader.indicators import DirectionalMovement, adx, atr, ema
from jarvise_trader.settings import (
    ORDERED_PAIRS,
    SettingSpec,
    TraderSettings,
    load_trader_settings,
    settings_catalog,
)
from jarvise_trader.structure import (
    MarketStructure,
    SwingPivot,
    describe_structure,
    market_structure,
    swing_pivots,
)

__all__ = [
    "ORDERED_PAIRS",
    "DirectionalMovement",
    "MarketStructure",
    "SettingSpec",
    "SwingPivot",
    "TraderSettings",
    "adx",
    "atr",
    "describe_structure",
    "ema",
    "load_trader_settings",
    "market_structure",
    "settings_catalog",
    "swing_pivots",
]
