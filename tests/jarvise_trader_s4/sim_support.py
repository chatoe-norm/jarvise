"""Builders for the offline simulator tests. Not a test module."""

from __future__ import annotations

from jarvise_trader.eval.cards import EvalCard, FundingRow, SpotBar
from jarvise_trader.eval.sim import SimBar
from jarvise_trader.settings import TraderSettings, load_trader_settings

PERP = "binance_usdm_perp_trade"


def settings(extra: dict[str, str] | None = None) -> TraderSettings:
    env = {"HERMES_SIM_DECISION_LATENCY_S": "0"}
    if extra:
        env.update(extra)
    return load_trader_settings(env)


def card(**overrides: object) -> EvalCard:
    raw: dict[str, object] = {
        "id": "c1",
        "analysis_id": None,
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": "100",
        "stop": "80",
        "target": "999",
        "leverage": 2,
        "leverage_capped": False,
        "uncapped_leverage": None,
        "created_at_ms": 0,
        "expires_at_ms": 1,
        "kind": "sent",
        "cohort": "core7_4h_v2",
        "block_reason": None,
        "confidence": "0.8",
    }
    raw.update(overrides)
    return EvalCard(**raw)  # type: ignore[arg-type]


def perp(
    open_time: int,
    open_px: str,
    high: str,
    low: str,
    close: str,
    *,
    symbol: str = "BTCUSDT",
    interval: str = "5m",
    source: str = PERP,
) -> SimBar:
    return SimBar(symbol, interval, source, open_time, open_px, high, low, close)


def spot(
    open_time: int,
    open_px: str,
    high: str,
    low: str,
    close: str,
    *,
    symbol: str = "BTCUSDT",
    interval: str = "4h",
) -> SpotBar:
    return SpotBar(symbol, interval, open_time, open_px, high, low, close, "1")


def funding(at_ms: int, rate: str, *, symbol: str = "BTCUSDT") -> FundingRow:
    return FundingRow(symbol, at_ms, rate)


def grid(
    end: int,
    start: int = 0,
    step: int = 300_000,
    *,
    symbol: str = "BTCUSDT",
    at: dict[int, tuple[str, str, str, str]] | None = None,
) -> list[SimBar]:
    """Contiguous ``SIM_TF`` bars. ``at`` replaces the flat 100/101/99/100 template."""
    chosen = {} if at is None else at
    bars: list[SimBar] = []
    opened = start
    while opened <= end:
        prices = chosen.get(opened, ("100", "101", "99", "100"))
        bars.append(perp(opened, *prices, symbol=symbol))
        opened += step
    return bars
