"""Hermes trader library (S1 settings, S2 snapshots, S2b account snapshot, S3 analytics and Risk Guard).

Importing this package does not read the process environment, open a database,
or contact the network. S1–S3 stay unwired from Main, assist, analyze, ingest,
trade, jobs, web, and compose. ``coin_trend_gates`` is called by assist in
shadow mode to log a verdict per card. That call does not change the card.
Main night hold reads ``NIGHT_HOLD_ENABLED`` and its window through ``load_trader_settings``.
"""

import importlib
from typing import Any

from jarvise_trader.account import (
    AccountAssessment,
    AccountContext,
    AccountPosition,
    PendingExposure,
    assess_account,
    pending_risk_usdt,
    position_risk_usdt,
    resolve_risk_pct,
)
from jarvise_trader.analytics import analyze_market
from jarvise_trader.filter import (
    FilteredMarket,
    FilterError,
    accept_filtered_snapshot,
    filter_market_payload,
)
from jarvise_trader.indicators import DirectionalMovement, adx, atr, ema
from jarvise_trader.klines import KlineError, fetch_closed_klines
from jarvise_trader.plan import TargetLevel, TradePlan, build_trade_plan
from jarvise_trader.portfolio import (
    CorrGroup,
    ManagementAction,
    OpenRiskRow,
    PortfolioView,
    ReturnSeries,
    build_portfolio,
    correlation_groups,
    suggest_management,
)
from jarvise_trader.regime import TimeframeRegime, classify_series, classify_symbol, pick_series
from jarvise_trader.risk_guard import (
    Admission,
    GuardedResult,
    LevelOverlay,
    SymbolView,
    apply_risk_guard,
)
from jarvise_trader.settings import (
    ORDERED_PAIRS,
    SettingSpec,
    TraderSettings,
    load_trader_settings,
    settings_catalog,
)
from jarvise_trader.setup import SetupView, apply_chase, entry_allowed, evaluate_setup
from jarvise_trader.size import SizeResult, size_position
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
from jarvise_trader.zones import PriceZone, build_zones

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ACCOUNT_SNAPSHOT_NAME": ("jarvise_trader.account_snapshot", "ACCOUNT_SNAPSHOT_NAME"),
    "ACCOUNT_SNAPSHOT_SCHEMA": ("jarvise_trader.account_snapshot", "ACCOUNT_SNAPSHOT_SCHEMA"),
    "ACCOUNT_SNAPSHOT_VERSION": ("jarvise_trader.account_snapshot", "ACCOUNT_SNAPSHOT_VERSION"),
    "AccountLoad": ("jarvise_trader.account_snapshot", "AccountLoad"),
    "AccountMarker": ("jarvise_trader.account_snapshot", "AccountMarker"),
    "AccountSnapshotBuild": ("jarvise_trader.account_source", "AccountSnapshotBuild"),
    "AccountSnapshotError": ("jarvise_trader.account_snapshot", "AccountSnapshotError"),
    "AccountUse": ("jarvise_trader.account_snapshot", "AccountUse"),
    "MARKER_NAME": ("jarvise_trader.account_snapshot", "MARKER_NAME"),
    "build_account_snapshot": ("jarvise_trader.account_source", "build_account_snapshot"),
    "build_unusable_marker": ("jarvise_trader.account_snapshot", "build_unusable_marker"),
    "clear_account_marker": ("jarvise_trader.account_snapshot", "clear_account_marker"),
    "default_snapshot_dir": ("jarvise_trader.account_snapshot", "default_snapshot_dir"),
    "load_account_context": ("jarvise_trader.account_snapshot", "load_account_context"),
    "load_and_assess": ("jarvise_trader.account_snapshot", "load_and_assess"),
    "write_account_marker": ("jarvise_trader.account_snapshot", "write_account_marker"),
    "write_account_snapshot": ("jarvise_trader.account_snapshot", "write_account_snapshot"),
}


def __getattr__(name: str) -> Any:
    """Load the account-snapshot surface on first use.

    Assist imports ``jarvise_trader.coin_trend_gates``. That executes this
    package init. The snapshot modules stay unloaded until a caller asks
    for one of these names.
    """
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(name)
    module = importlib.import_module(target[0])
    value = getattr(module, target[1])
    globals()[name] = value
    return value


__all__ = [
    "ACCOUNT_SNAPSHOT_NAME",
    "ACCOUNT_SNAPSHOT_SCHEMA",
    "ACCOUNT_SNAPSHOT_VERSION",
    "ORDERED_PAIRS",
    "AccountAssessment",
    "AccountContext",
    "AccountLoad",
    "AccountMarker",
    "AccountPosition",
    "AccountSnapshotBuild",
    "AccountSnapshotError",
    "AccountUse",
    "Admission",
    "CorrGroup",
    "DirectionalMovement",
    "FilterError",
    "FilteredMarket",
    "GuardedResult",
    "KlineError",
    "LevelOverlay",
    "MARKER_NAME",
    "ManagementAction",
    "MarketSnapshot",
    "MarketStructure",
    "OpenRiskRow",
    "PendingExposure",
    "PortfolioView",
    "PriceZone",
    "ReturnSeries",
    "SettingSpec",
    "SetupView",
    "SizeResult",
    "SnapshotError",
    "StartupCheckError",
    "StartupCheckResult",
    "SwingPivot",
    "SymbolView",
    "TargetLevel",
    "TimeframeRegime",
    "TradePlan",
    "TraderSettings",
    "TraderStore",
    "TraderStoreError",
    "accept_filtered_snapshot",
    "adx",
    "analyze_market",
    "apply_chase",
    "apply_risk_guard",
    "assess_account",
    "atr",
    "build_account_snapshot",
    "build_market_snapshot",
    "build_unusable_marker",
    "build_portfolio",
    "build_trade_plan",
    "build_zones",
    "check_trader_process_env",
    "clear_account_marker",
    "classify_series",
    "classify_symbol",
    "correlation_groups",
    "default_snapshot_dir",
    "default_store_path",
    "describe_structure",
    "ema",
    "ensure_trader_process_env",
    "entry_allowed",
    "evaluate_setup",
    "fetch_closed_klines",
    "filter_market_payload",
    "load_account_context",
    "load_and_assess",
    "load_trader_settings",
    "market_structure",
    "open_default_store",
    "open_trader_store",
    "pending_risk_usdt",
    "persist_market_snapshot",
    "pick_series",
    "position_risk_usdt",
    "resolve_risk_pct",
    "settings_catalog",
    "size_position",
    "suggest_management",
    "swing_pivots",
    "write_account_marker",
    "write_account_snapshot",
]
