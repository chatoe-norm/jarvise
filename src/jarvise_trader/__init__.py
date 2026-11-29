"""Hermes trader library (S1 settings and indicators, S2 market snapshot).

Importing this package does not read the process environment, open a database,
or contact the network. Nothing here is wired into Main, assist, analyze,
ingest, trade, jobs, web, or compose.
"""

from jarvise_trader.filter import (
    FilteredMarket,
    FilterError,
    accept_filtered_snapshot,
    filter_market_payload,
)
from jarvise_trader.indicators import DirectionalMovement, adx, atr, ema
from jarvise_trader.klines import KlineError, fetch_closed_klines
from jarvise_trader.settings import (
    ORDERED_PAIRS,
    SettingSpec,
    TraderSettings,
    load_trader_settings,
    settings_catalog,
)
from jarvise_trader.snapshot import (
    MarketSnapshot,
    SnapshotError,
    build_market_snapshot,
    persist_market_snapshot,
)
from jarvise_trader.startup import (
    StartupCheckError,
    StartupCheckResult,
    check_trader_process_env,
    ensure_trader_process_env,
)
from jarvise_trader.store import (
    TraderStore,
    TraderStoreError,
    default_store_path,
    open_default_store,
    open_trader_store,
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
    "FilterError",
    "FilteredMarket",
    "KlineError",
    "MarketSnapshot",
    "MarketStructure",
    "SettingSpec",
    "SnapshotError",
    "StartupCheckError",
    "StartupCheckResult",
    "SwingPivot",
    "TraderSettings",
    "TraderStore",
    "TraderStoreError",
    "accept_filtered_snapshot",
    "adx",
    "atr",
    "build_market_snapshot",
    "check_trader_process_env",
    "default_store_path",
    "describe_structure",
    "ema",
    "ensure_trader_process_env",
    "fetch_closed_klines",
    "filter_market_payload",
    "load_trader_settings",
    "market_structure",
    "open_default_store",
    "open_trader_store",
    "persist_market_snapshot",
    "settings_catalog",
    "swing_pivots",
]
