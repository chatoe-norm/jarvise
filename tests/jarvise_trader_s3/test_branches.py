"""Branch coverage for the S3 library. No network."""

from __future__ import annotations

import math
from decimal import Decimal

import pytest
from tests.jarvise_trader_s3.builders import (
    AS_OF,
    EMPTY_STRUCTURE,
    bar,
    down_indicators,
    patched_settings,
    series,
    short_market,
    up_indicators,
)

from jarvise_trader.account import (
    AccountContext,
    AccountPosition,
    assess_account,
    position_risk_usdt,
    resolve_risk_pct,
)
from jarvise_trader.analytics import analyze_market
from jarvise_trader.filter import FilteredBar
from jarvise_trader.plan import TradePlan, build_trade_plan, fee_rate_for, unit_risk
from jarvise_trader.portfolio import (
    ManagementAction,
    build_portfolio,
    closes_to_returns,
    correlation_groups,
    pearson,
    returns_from_snapshot,
    suggest_management,
)
from jarvise_trader.read_settings import (
    catalog_float,
    catalog_floats,
    catalog_int,
    catalog_str,
    catalog_strings,
    require_settings,
)
from jarvise_trader.regime import (
    TimeframeRegime,
    bar_close,
    bar_ohlc,
    classify_series,
    classify_symbol,
    pick_series,
)
from jarvise_trader.risk_guard import LevelOverlay, SymbolView, apply_risk_guard
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.setup import SetupView, apply_chase, choose_zone, entry_allowed, evaluate_setup
from jarvise_trader.size import floor_qty, margin_budget_usdt, quality_scale, size_position
from jarvise_trader.snapshot import MarketSnapshot
from jarvise_trader.zones import PriceZone, build_zones, series_atr

SETTINGS = load_trader_settings(None)


def _account(**overrides: object) -> AccountContext:
    fields: dict[str, object] = {
        "wallet_usdt": 1_000.0,
        "available_usdt": 800.0,
        "as_of_ms": AS_OF,
        "equity_as_of_ms": AS_OF,
        "positions": (),
        "complete": True,
        "risk_pct": 1.0,
        "pending_orders": (),
        "orders_complete": True,
        "maintenance_margin_rate": 0.004,
        "liquidation_fee_rate": 0.0,
        "new_margin_mode": "isolated",
    }
    fields.update(overrides)
    return AccountContext(**fields)  # type: ignore[arg-type]


def _position(**overrides: object) -> AccountPosition:
    fields: dict[str, object] = {
        "symbol": "XRPUSDT",
        "side": "short",
        "qty": 1.0,
        "entry": 100.0,
        "last_seen_ms": AS_OF,
        "stop": 110.0,
        "stop_covered": True,
        "leverage": 5,
        "margin_mode": "cross",
        "liquidation_price": 150.0,
    }
    fields.update(overrides)
    return AccountPosition(**fields)  # type: ignore[arg-type]


def _frame(interval: str, direction: str, *, high_vol: bool = False, **flags: bool) -> TimeframeRegime:
    return TimeframeRegime(
        "XRPUSDT",
        interval,
        direction,
        direction,
        high_vol,
        flags.get("incomplete", False),
        flags.get("stale", False),
        flags.get("mixed", False),
        direction in {"TREND_UP", "TREND_DOWN"} and not any(flags.values()),
        30.0,
        20.0,
        10.0,
        0.1,
        0.01,
        1.0,
        0.01,
        100.0,
        "binance_usdm_perp_trade",
    )


def _plan(entry: float = 100.0, stop: float = 110.0, side: str = "short") -> TradePlan:
    distance = abs(entry - stop)
    first = entry - distance if side == "short" else entry + distance
    second = entry - 2 * distance if side == "short" else entry + 2 * distance
    from jarvise_trader.plan import TargetLevel

    return TradePlan(
        "XRPUSDT",
        side,
        entry,
        entry,
        entry,
        stop,
        "atr4h",
        distance,
        (
            TargetLevel(1.0, first, 0.9, 50),
            TargetLevel(2.0, second, 1.8, None),
        ),
        2.0,
        1.8,
        1.0,
        False,
        50,
        (),
        1.0,
        1.0,
    )


def _triggered(symbol: str = "XRPUSDT", **changes: object) -> SetupView:
    zone = PriceZone("resistance", 100.0, 100.2, 2, "4h")
    fields: dict[str, object] = {
        "symbol": symbol,
        "state": "TRIGGERED",
        "side": "short",
        "reason": "trigger",
        "score": 100,
        "passes_score": True,
        "chase": False,
        "fresh_entry": True,
        "zone": zone,
        "trigger_index": 0,
    }
    fields.update(changes)
    return SetupView(**fields)  # type: ignore[arg-type]


def test_account_validation_and_assessment() -> None:
    with pytest.raises(TypeError, match="qty"):
        _position(qty=True)
    with pytest.raises(ValueError, match="qty"):
        _position(qty=float("nan"))
    with pytest.raises(ValueError, match="entry"):
        _position(entry=-1)
    with pytest.raises(ValueError, match="bad_side"):
        _position(side="flat")
    with pytest.raises(ValueError, match="bad_symbol"):
        _position(symbol="nope")
    with pytest.raises(TypeError, match="last_seen_ms"):
        _position(last_seen_ms=-1)
    with pytest.raises(TypeError, match="stop_covered"):
        _position(stop_covered=1)
    with pytest.raises(TypeError, match="leverage"):
        _position(leverage=True)
    with pytest.raises(ValueError, match="leverage"):
        _position(leverage=0)
    with pytest.raises(ValueError, match="leverage"):
        _position(leverage=126)
    with pytest.raises(ValueError, match="margin_mode"):
        _position(margin_mode="weird")
    with pytest.raises(ValueError, match="mark"):
        _position(mark=0)
    with pytest.raises(TypeError, match="positions"):
        _account(positions="XRPUSDT")
    with pytest.raises(TypeError, match="position_type"):
        _account(positions=("nope",))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="duplicate_symbol"):
        _account(positions=(_position(), _position()))
    with pytest.raises(ValueError, match="risk_pct"):
        _account(risk_pct=0)
    with pytest.raises(ValueError, match="risk_pct"):
        _account(risk_pct=101)
    with pytest.raises(TypeError, match="pause_active"):
        _account(pause_active="yes")
    with pytest.raises(ValueError, match="pause_reason"):
        _account(pause_reason="bad reason")
    with pytest.raises(ValueError, match="pause_reason"):
        _account(pause_reason="ü")
    with pytest.raises(ValueError, match="x4_mode"):
        _account(x4_mode="off")
    with pytest.raises(TypeError, match="x4_remaining"):
        _account(x4_remaining=-1)
    book = _account(pause_reason="week_loss", x4_remaining=1, pause_active=False)
    assert book.pause_reason == "week_loss"
    with pytest.raises(ValueError, match="bad_time"):
        assess_account(book, SETTINGS, True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="account_type"):
        assess_account(object(), SETTINGS, AS_OF)  # type: ignore[arg-type]
    future = assess_account(_account(as_of_ms=AS_OF + 5), SETTINGS, AS_OF)
    assert future.snapshot_stale is True
    assert future.reason == "snapshot_stale"
    wallet = assess_account(_account(wallet_usdt=0), SETTINGS, AS_OF)
    assert wallet.reason == "unknown_risk"
    naked = assess_account(_account(positions=(_position(stop=None),)), SETTINGS, AS_OF)
    assert naked.reason == "unknown_risk"
    isolated = assess_account(
        _account(positions=(_position(margin_mode="isolated", isolated_margin=None),)),
        SETTINGS,
        AS_OF,
    )
    assert isolated.reason == "unknown_risk"
    assert resolve_risk_pct(None, SETTINGS) == 1.0
    assert resolve_risk_pct(_account(risk_pct=None), SETTINGS) == 1.0
    assert resolve_risk_pct(_account(risk_pct=3), SETTINGS) == 3
    explicit = _position(stop_risk_usdt=0)
    computed = position_risk_usdt(_position(stop_risk_usdt=None), fee_bps=6)
    assert computed is not None and computed > 10
    assert position_risk_usdt(explicit, fee_bps=6) == computed
    with pytest.raises(TypeError, match="position_type"):
        position_risk_usdt(object(), fee_bps=6)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_fee"):
        position_risk_usdt(_position(), fee_bps=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_fee"):
        position_risk_usdt(_position(), fee_bps=-1)


def test_read_settings_rejects_bad_values() -> None:
    with pytest.raises(TypeError, match="settings_type"):
        require_settings(object())
    broken = patched_settings(
        EMA_FAST="nope", ADX_PERIOD=True, TRG_TF="", TP_R_LEVELS="1", MUTEX_GROUP=("ok", 1)
    )
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_float(broken, "MISSING")
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_float(broken, "EMA_FAST")
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_float(patched_settings(HIGH_VOL_X=float("nan")), "HIGH_VOL_X")
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_int(broken, "ADX_PERIOD")
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_str(broken, "TRG_TF")
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_floats(broken, "TP_R_LEVELS")
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_floats(patched_settings(TP_R_LEVELS=(float("nan"),)), "TP_R_LEVELS")
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_strings(broken, "MUTEX_GROUP")
    assert catalog_floats(patched_settings(TP_R_LEVELS=()), "TP_R_LEVELS") == ()


def test_regime_labels_sources_and_bar_parsers() -> None:
    with pytest.raises(TypeError, match="market_type"):
        pick_series(object(), "XRPUSDT", "4h")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="market_type"):
        classify_symbol(object(), "XRPUSDT", SETTINGS)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="series_type"):
        classify_series(object(), SETTINGS)  # type: ignore[arg-type]
    empty = MarketSnapshot("empty", AS_OF, ("XRPUSDT",), ())
    blank = classify_symbol(empty, "XRPUSDT", SETTINGS)
    assert [item.interval for item in blank] == ["1d", "4h", "1h"]
    assert all(item.label == "UNCLEAR" and item.incomplete for item in blank)
    assert pick_series(empty, "XRPUSDT", "4h") == (None, False)

    left = series("XRPUSDT", "4h", (bar(0, 1, 1, 1, 1),), source="custom")
    right = series("XRPUSDT", "4h", (bar(0, 1, 1, 1, 1),), source="other")
    mixed = MarketSnapshot("mix", AS_OF, ("XRPUSDT",), (left, right))
    assert pick_series(mixed, "XRPUSDT", "4h")[1] is True
    mixed_row = classify_symbol(mixed, "XRPUSDT", SETTINGS)
    four = next(item for item in mixed_row if item.interval == "4h")
    assert four.mixed is True and four.label == "UNCLEAR"

    spot = series("XRPUSDT", "1h", (bar(0, 1, 1, 1, 1),), source="binance_spot")
    unknown = series("XRPUSDT", "1h", (bar(0, 2, 2, 2, 2),), source="custom")
    ranked = MarketSnapshot("rank", AS_OF, ("XRPUSDT",), (unknown, spot))
    chosen, tied = pick_series(ranked, "XRPUSDT", "1h")
    assert tied is False and chosen is not None and chosen.source == "binance_spot"

    stale = series(
        "XRPUSDT",
        "4h",
        tuple(bar(i, 100, 101, 99, 100) for i in range(6)),
        indicators=down_indicators(6),
        stale=True,
    )
    stale_row = classify_series(stale, SETTINGS)
    assert stale_row.stale is True and stale_row.label == "UNCLEAR" and stale_row.adx == 30

    short = series("XRPUSDT", "4h", ())
    assert classify_series(short, SETTINGS).incomplete is True

    skewed = series(
        "XRPUSDT",
        "4h",
        (bar(0, 100, 101, 99, 100),),
        indicators={"ema_fast": (1.0, 2.0)},
    )
    assert classify_series(skewed, SETTINGS).incomplete is True
    assert classify_series(skewed, SETTINGS).close == 100

    bad_close = FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("1"), Decimal("NaN"), Decimal("1"))
    assert bar_close(bad_close) is None
    boom = FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1e10000"), Decimal("1"))
    assert bar_close(boom) is None
    assert bar_ohlc(bad_close) is None
    assert bar_ohlc(boom) is None
    crossed = bar(0, 5, 4, 6, 5)
    assert bar_ohlc(crossed) is None
    negative = FilteredBar(0, 1, Decimal("-1"), Decimal("1"), Decimal("-1"), Decimal("1"), Decimal("1"))
    assert bar_ohlc(negative) is None

    ranged = _measured(
        close=100, ema_fast=100, ema_mid=100, ema_slow=100, adx=10, plus=15, minus=15, slope_from=100
    )
    assert ranged.label == "RANGE" and ranged.tradable is False
    unclear = _measured(
        close=100, ema_fast=100, ema_mid=90, ema_slow=80, adx=22, plus=15, minus=15, slope_from=100
    )
    assert unclear.label == "UNCLEAR"
    explosive = _measured(
        close=100,
        ema_fast=100,
        ema_mid=100,
        ema_slow=100,
        adx=10,
        plus=15,
        minus=15,
        slope_from=100,
        atrs=(1.0, 1.0, 4.0),
        window=2,
    )
    assert explosive.label == "HIGH_VOL" and explosive.high_vol is True
    with_trend = _measured(
        close=90,
        ema_fast=100,
        ema_mid=110,
        ema_slow=120,
        adx=30,
        plus=10,
        minus=28,
        slope_from=120,
        atrs=(1.0, 1.0, 5.0),
        window=2,
    )
    assert with_trend.label == "TREND_DOWN" and with_trend.high_vol is True and with_trend.tradable is True
    no_slow = _measured(
        close=90,
        ema_fast=100,
        ema_mid=110,
        ema_slow=None,
        adx=30,
        plus=10,
        minus=28,
        slope_from=120,
    )
    assert no_slow.label == "TREND_DOWN"
    blocked_slow = _measured(
        close=90,
        ema_fast=100,
        ema_mid=110,
        ema_slow=80,
        adx=30,
        plus=10,
        minus=28,
        slope_from=120,
    )
    assert blocked_slow.label != "TREND_DOWN"
    flat_vol = _measured(
        close=100,
        ema_fast=102,
        ema_mid=108,
        ema_slow=120,
        adx=30,
        plus=10,
        minus=28,
        slope_from=110,
        atrs=(0.0, 0.0, 1.0),
        window=2,
    )
    assert flat_vol.high_vol is False
    negative_atr = _measured(
        close=100,
        ema_fast=102,
        ema_mid=108,
        ema_slow=120,
        adx=30,
        plus=10,
        minus=28,
        slope_from=110,
        atrs=(-1.0, 1.0, 1.0),
        window=2,
    )
    assert negative_atr.high_vol is False
    assert (
        classify_series(
            series("XRPUSDT", "4h", (bar(0, 1, 1, 1, 1),), indicators={"atr": (True,)}),
            SETTINGS,
        ).atr
        is None
    )
    zero_slope = classify_series(
        series(
            "XRPUSDT",
            "4h",
            tuple(bar(i, 100, 101, 99, 100) for i in range(4)),
            indicators={**down_indicators(4), "ema_fast": (0.0, 1.0, 1.0, 1.0)},
        ),
        patched_settings(EMA_SLOPE_BARS=0),
    )
    assert zero_slope.ema_slope is None


def _measured(
    *,
    close: float,
    ema_fast: float,
    ema_mid: float,
    ema_slow: float | None,
    adx: float,
    plus: float,
    minus: float,
    slope_from: float,
    atrs: tuple[float, ...] = (1.0, 1.0, 1.0, 1.0),
    window: int = 50,
) -> TimeframeRegime:
    count = len(atrs)
    bars = tuple(bar(index, close, close + 1, close - 1, close) for index in range(count))
    fast = [ema_fast] * count
    fast[0] = slope_from
    fast[-1] = ema_fast
    slow: tuple[float | None, ...]
    slow = tuple(None for _ in range(count)) if ema_slow is None else tuple(ema_slow for _ in range(count))
    view = series(
        "XRPUSDT",
        "4h",
        bars,
        indicators={
            "ema_fast": tuple(fast),
            "ema_mid": tuple(ema_mid for _ in range(count)),
            "ema_slow": slow,
            "atr": atrs,
            "plus_di": tuple(plus for _ in range(count)),
            "minus_di": tuple(minus for _ in range(count)),
            "adx": tuple(adx for _ in range(count)),
        },
    )
    return classify_series(view, patched_settings(ATR_AVG_WINDOW=window, EMA_SLOPE_BARS=count - 1))


def test_zones_cluster_pullback_retest_and_rejected_bands() -> None:
    assert series_atr(None) is None
    higher = _swing_series("4h", highs={2: 100.6, 7: 100.3}, lows={4: 85.0, 8: 80.0})
    lower = _swing_series("1h", highs={2: 50.0, 7: 40.0}, lows={4: 20.0, 8: 30.0}, pivot="1h")
    down = build_zones(higher, lower, SETTINGS, bias="TREND_DOWN")
    kinds = {zone.kind for zone in down}
    assert {"resistance", "pullback", "retest"} <= kinds
    up_series = _swing_series("4h", highs={2: 100.2, 7: 100.6}, lows={4: 80.0, 8: 80.3})
    up = build_zones(up_series, None, SETTINGS, bias="TREND_UP")
    assert {"pullback", "retest", "support"} <= {zone.kind for zone in up}
    deep = _swing_series("4h", highs={2: 0.6, 7: 0.4}, lows={4: 0.2, 8: 0.15}, close=0.3)
    skipped = build_zones(deep, None, patched_settings(ARM_ATR=5.0), bias="TREND_DOWN")
    assert all(zone.kind == "resistance" or zone.low > 0 for zone in skipped)
    lone = _swing_series("4h", highs={2: 100.0}, lows={})
    assert build_zones(lone, None, SETTINGS, bias="RANGE") == ()
    assert build_zones(None, None, SETTINGS, bias="TREND_UP") == ()
    bad = series("XRPUSDT", "2h", (bar(0, 1, 2, 1, 1),), indicators={"atr": (1.0,)})
    assert build_zones(bad, None, SETTINGS, bias="TREND_UP") == ()
    broken = series(
        "XRPUSDT",
        "4h",
        (FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("2"), Decimal("1"), Decimal("1")),),
        indicators={"atr": (1.0,)},
    )
    assert build_zones(broken, None, SETTINGS, bias="TREND_DOWN") == ()
    assert series_atr(series("XRPUSDT", "4h", (bar(0, 1, 1, 1, 1),), indicators={"atr": ()})) is None
    assert series_atr(series("XRPUSDT", "4h", (bar(0, 1, 1, 1, 1),), indicators={"atr": (0.0,)})) is None
    assert (
        series_atr(series("XRPUSDT", "4h", (bar(0, 1, 1, 1, 1),), indicators={"atr": (float("nan"),)}))
        is None
    )
    with pytest.raises(ValueError, match="bad_zone"):
        PriceZone("gap", 1, 2, 1, "4h")
    with pytest.raises(TypeError, match="bad_zone"):
        PriceZone("support", True, 2, 1, "4h")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bad_zone"):
        PriceZone("support", "1", 2, 1, "4h")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_zone"):
        PriceZone("support", 2, 1, 1, "4h")
    with pytest.raises(ValueError, match="bad_zone"):
        PriceZone("support", 1, 2, True, "4h")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_zone"):
        PriceZone("support", 1, 2, 1, "")


def _swing_series(
    interval: str,
    *,
    highs: dict[int, float],
    lows: dict[int, float],
    close: float = 100.0,
    pivot: str = "4h",
) -> object:
    count = 12 if pivot == "4h" else 12
    bars = []
    for index in range(count):
        high = highs.get(index, close)
        floor = close - 1 if close > 2 else close * 0.5
        low = lows.get(index, min(floor, high))
        if index == count - 1:
            high = max(high, close)
            low = min(low, close)
        price = close if index == count - 1 else low
        bars.append(bar(index, price, high, low, price))
    return series(
        "XRPUSDT",
        interval,
        tuple(bars),
        indicators={"atr": tuple(1.0 for _ in range(count))},
    )


def test_setup_states_chase_and_score() -> None:
    zone = PriceZone("support", 90, 92, 2, "4h")
    resist = PriceZone("resistance", 100, 102, 2, "4h")
    pull = PriceZone("pullback", 95, 96, 1, "4h")
    retest = PriceZone("retest", 94, 95, 1, "4h")
    assert choose_zone((retest, pull, zone, "nope"), "long", 90).kind == "retest"  # type: ignore[union-attr]
    assert choose_zone((resist,), "short", None) == resist
    assert choose_zone((), "flat", 1) is None
    assert choose_zone(("nope",), "long", 1) is None  # type: ignore[arg-type]
    higher = series(
        "XRPUSDT",
        "4h",
        tuple(bar(i, 100, 101, 99, 100) for i in range(4)),
        indicators=down_indicators(4),
    )
    no_bias = evaluate_setup(
        symbol="XRPUSDT",
        bias="RANGE",
        zones=(resist,),
        higher=higher,
        trigger=None,
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert no_bias.state == "NO_SETUP" and no_bias.reason == "no_bias"
    no_zone = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(),
        higher=higher,
        trigger=None,
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert no_zone.reason == "no_zone"
    quiet = series("XRPUSDT", "5m", (bar(0, 1, 1, 1, 1),), complete=False)
    no_price = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=series("XRPUSDT", "4h", ()),
        trigger=quiet,
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert no_price.reason == "no_price"
    armed_inside = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=series("XRPUSDT", "4h", (bar(0, 101, 101, 101, 101),)),
        trigger=None,
        invalidation=None,
        regimes=(_frame("4h", "TREND_DOWN"),),
        settings=SETTINGS,
    )
    assert armed_inside.state == "ARMED"
    outside = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=series("XRPUSDT", "4h", (bar(0, 110, 110, 110, 110),)),
        trigger=None,
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert outside.reason == "no_atr"
    far = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=higher,
        trigger=series("XRPUSDT", "5m", (bar(0, 80, 81, 79, 80),)),
        invalidation=None,
        regimes=(_frame("4h", "TREND_DOWN"), "skip"),  # type: ignore[arg-type]
        settings=SETTINGS,
    )
    assert far.state == "WATCH"
    broken = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_UP",
        zones=(zone,),
        higher=series(
            "XRPUSDT", "4h", tuple(bar(i, 80, 81, 79, 80) for i in range(4)), indicators=up_indicators(4)
        ),
        trigger=series("XRPUSDT", "5m", (bar(0, 80, 81, 79, 80),)),
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert broken.state == "INVALIDATED" and broken.reason == "through_zone"
    inv = series("XRPUSDT", "15m", (bar(0, 110, 111, 109, 110),))
    invalidated = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=higher,
        trigger=series("XRPUSDT", "5m", (bar(0, 101, 101, 101, 101),)),
        invalidation=inv,
        regimes=(),
        settings=SETTINGS,
    )
    assert invalidated.reason == "invalidation"
    long_inv = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_UP",
        zones=(zone,),
        higher=series(
            "XRPUSDT", "4h", tuple(bar(i, 100, 101, 99, 100) for i in range(4)), indicators=up_indicators(4)
        ),
        trigger=series("XRPUSDT", "5m", (bar(0, 91, 93, 89, 92),)),
        invalidation=series("XRPUSDT", "15m", (bar(0, 80, 81, 79, 80),)),
        regimes=(_frame("4h", "TREND_UP"), _frame("1d", "TREND_UP"), _frame("1h", "TREND_UP")),
        settings=SETTINGS,
    )
    assert long_inv.reason == "invalidation"
    long_trigger = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_UP",
        zones=(zone,),
        higher=series(
            "XRPUSDT", "4h", tuple(bar(i, 91, 92, 90, 91) for i in range(4)), indicators=up_indicators(4)
        ),
        trigger=series("XRPUSDT", "5m", (bar(0, 91, 93, 89, 92), bar(1, 91, 91, 91, 91))),
        invalidation=series("XRPUSDT", "15m", ()),
        regimes=(_frame("4h", "TREND_UP", high_vol=True),),
        settings=SETTINGS,
    )
    assert long_trigger.state in {"TRIGGERED", "ARMED", "WATCH"}
    stale_inv = series("XRPUSDT", "15m", (bar(0, 110, 111, 109, 110),), stale=True)
    assert (
        evaluate_setup(
            symbol="XRPUSDT",
            bias="TREND_DOWN",
            zones=(resist,),
            higher=higher,
            trigger=series("XRPUSDT", "1h", (bar(0, 101, 101, 101, 101),)),
            invalidation=stale_inv,
            regimes=(),
            settings=SETTINGS,
        ).reason
        != "invalidation"
    )
    with pytest.raises(ValueError, match="bad_state"):
        SetupView("XRPUSDT", "MAYBE", None, "x", 0, False, False, False, None, None)
    with pytest.raises(ValueError, match="bad_side"):
        SetupView("XRPUSDT", "NO_SETUP", "flat", "x", 0, False, False, False, None, None)
    with pytest.raises(TypeError, match="bad_score"):
        SetupView("XRPUSDT", "NO_SETUP", None, "x", True, False, False, False, None, None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_score"):
        SetupView("XRPUSDT", "NO_SETUP", None, "x", 101, False, False, False, None, None)
    with pytest.raises(TypeError, match="bad_flag"):
        SetupView("XRPUSDT", "NO_SETUP", None, "x", 0, 1, False, False, None, None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bad_flag"):
        SetupView("XRPUSDT", "NO_SETUP", None, "x", 0, False, False, 1, None, None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bad_zone"):
        SetupView("XRPUSDT", "NO_SETUP", None, "x", 0, False, False, False, "zone", None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_index"):
        SetupView("XRPUSDT", "NO_SETUP", None, "x", 0, False, False, False, None, -1)
    with pytest.raises(TypeError, match="setup_type"):
        entry_allowed(object())  # type: ignore[arg-type]
    assert entry_allowed(no_bias) is False
    fresh = _triggered()
    assert apply_chase(fresh, entry=0, stop=1, mark=1, settings=SETTINGS) is fresh
    assert apply_chase(fresh, entry=True, stop=1, mark=1, settings=SETTINGS) is fresh  # type: ignore[arg-type]
    assert apply_chase(fresh, entry=100, stop=100, mark=90, settings=SETTINGS) is fresh
    held = apply_chase(fresh, entry=100, stop=110, mark=99, settings=SETTINGS)
    assert held.state == "TRIGGERED" and held.chase is False
    chased = apply_chase(fresh, entry=100, stop=110, mark=70, settings=SETTINGS)
    assert chased.chase is True and chased.reason == "chase"
    armed = _triggered(state="ARMED", fresh_entry=False, score=80)
    assert apply_chase(armed, entry=100, stop=110, mark=70, settings=SETTINGS).chase is True
    assert apply_chase(no_bias, entry=100, stop=110, mark=70, settings=SETTINGS) is no_bias
    with pytest.raises(TypeError, match="setup_type"):
        apply_chase(object(), entry=1, stop=2, mark=1, settings=SETTINGS)  # type: ignore[arg-type]


def test_plan_models_targets_and_blockers() -> None:
    market = short_market("XRPUSDT")
    zone = PriceZone("resistance", 100, 100.2, 2, "4h")
    higher = next(item for item in market.series if item.interval == "4h")
    lower = next(item for item in market.series if item.interval == "1h")
    with pytest.raises(ValueError, match="bad_side"):
        build_trade_plan(
            symbol="XRPUSDT", side="flat", zone=zone, higher=higher, lower=lower, zones=(), settings=SETTINGS
        )
    with pytest.raises(TypeError, match="plan_input"):
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=object(),  # type: ignore[arg-type]
            higher=higher,
            lower=lower,
            zones=(),
            settings=SETTINGS,
        )
    with pytest.raises(ValueError, match="bad_stop_model"):
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=higher,
            lower=lower,
            zones=(),
            settings=SETTINGS,
            stop_model="fixed",
        )
    with pytest.raises(ValueError, match="bad_stop_model"):
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=higher,
            lower=lower,
            zones=(),
            settings=patched_settings(STOP_MODEL="fixed"),
        )
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=higher,
            lower=lower,
            zones=(),
            settings=patched_settings(ATR_STOP_MULT=0.0),
        )
        is None
    )
    wide = build_trade_plan(
        symbol="XRPUSDT",
        side="long",
        zone=PriceZone("support", 100, 100, 2, "4h"),
        higher=series("XRPUSDT", "4h", higher.bars, indicators={"atr": tuple([80.0] * 12)}),
        lower=lower,
        zones=(),
        settings=SETTINGS,
    )
    assert wide is None
    empty_targets = build_trade_plan(
        symbol="XRPUSDT",
        side="short",
        zone=zone,
        higher=higher,
        lower=lower,
        zones=(),
        settings=patched_settings(TP_R_LEVELS=()),
    )
    assert empty_targets is not None and empty_targets.targets == ()
    deep_target = build_trade_plan(
        symbol="XRPUSDT",
        side="short",
        zone=zone,
        higher=series("XRPUSDT", "4h", higher.bars, indicators={"atr": tuple([40.0] * 12)}),
        lower=lower,
        zones=(),
        settings=patched_settings(TARGET_R=1.0, TP_R_LEVELS=(1.0, 20.0)),
    )
    assert deep_target is None
    support = PriceZone("support", 90, 92, 2, "4h")
    long_plan = build_trade_plan(
        symbol="XRPUSDT",
        side="long",
        zone=support,
        higher=higher,
        lower=lower,
        zones=(PriceZone("resistance", 94, 94, 2, "4h"), PriceZone("pullback", 200, 201, 1, "4h"), "nope"),  # type: ignore[arg-type]
        settings=SETTINGS,
    )
    assert long_plan is not None and long_plan.blocking_prices
    dup = build_trade_plan(
        symbol="XRPUSDT",
        side="short",
        zone=zone,
        higher=higher,
        lower=lower,
        zones=(PriceZone("support", 99, 99, 2, "4h"), PriceZone("support", 99, 99.000000001, 2, "1h")),
        settings=SETTINGS,
    )
    assert dup is not None and len(dup.blocking_prices) == 1
    structured = _swing_series("4h", highs={2: 120.0, 7: 110.0}, lows={4: 80.0, 8: 70.0})
    one = series(
        "XRPUSDT", "1h", tuple(bar(i, 100, 101, 99, 100) for i in range(4)), indicators={"atr": (1, 1, 1, 1)}
    )
    short_stop = build_trade_plan(
        symbol="XRPUSDT",
        side="short",
        zone=zone,
        higher=structured,  # type: ignore[arg-type]
        lower=one,
        zones=(),
        settings=SETTINGS,
        stop_model="structure",
    )
    assert short_stop is not None and short_stop.stop_model == "structure"
    long_stop = build_trade_plan(
        symbol="XRPUSDT",
        side="long",
        zone=support,
        higher=structured,  # type: ignore[arg-type]
        lower=one,
        zones=(),
        settings=SETTINGS,
        stop_model="structure",
    )
    assert long_stop is not None and long_stop.stop < support.low
    capped = build_trade_plan(
        symbol="XRPUSDT",
        side="short",
        zone=zone,
        higher=structured,  # type: ignore[arg-type]
        lower=one,
        zones=(),
        settings=patched_settings(MAX_STOP_ATR1H=0.1, STOP_BUFFER_ATR1H=0.01),
        stop_model="structure",
    )
    assert capped is not None and capped.stop_distance <= 0.1 + 1e-9
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=structured,  # type: ignore[arg-type]
            lower=None,
            zones=(),
            settings=SETTINGS,
            stop_model="structure",
        )
        is None
    )
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=series("XRPUSDT", "2h", higher.bars, indicators={"atr": (1.0,)}),
            lower=one,
            zones=(),
            settings=SETTINGS,
            stop_model="structure",
        )
        is None
    )
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="long",
            zone=support,
            higher=series("XRPUSDT", "4h", (), indicators={"atr": (1.0,)}),
            lower=one,
            zones=(),
            settings=SETTINGS,
            stop_model="structure",
        )
        is None
    )
    no_swing = series(
        "XRPUSDT",
        "4h",
        tuple(bar(i, 100, 100, 100, 100) for i in range(12)),
        indicators={"atr": tuple(1.0 for _ in range(12))},
    )
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="long",
            zone=support,
            higher=no_swing,
            lower=one,
            zones=(),
            settings=SETTINGS,
            stop_model="structure",
        )
        is None
    )
    assert fee_rate_for(SETTINGS) == 0.0006
    assert unit_risk(100, 101, 0.0006) > 1


def test_size_and_portfolio_edges() -> None:
    with pytest.raises(TypeError, match="bad_score"):
        quality_scale(True, SETTINGS)
    with pytest.raises(ValueError, match="bad_score"):
        quality_scale(float("nan"), SETTINGS)
    assert quality_scale(100, patched_settings(RISK_SCALE_MIN=0.0, RISK_SCALE_MAX=2.0)) == 1.0
    assert quality_scale(50, patched_settings(RISK_SCALE_MIN=0.8, RISK_SCALE_MAX=0.2)) == 0.8
    with pytest.raises(TypeError, match="account_type"):
        margin_budget_usdt(object(), SETTINGS)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bad_qty"):
        floor_qty(True)  # type: ignore[arg-type]
    assert floor_qty(float("nan")) == 0
    assert floor_qty(1.234567891) == 1.23456789
    book = _account()
    with pytest.raises(TypeError, match="plan_type"):
        size_position(object(), book, SETTINGS, score=100, now_ms=AS_OF)  # type: ignore[arg-type]
    assert size_position(_plan(), None, SETTINGS, score=100, now_ms=AS_OF).reason == "cannot_recommend_size"
    assert (
        size_position(_plan(entry=float("nan")), book, SETTINGS, score=100, now_ms=AS_OF).reason
        == "bad_prices"
    )
    tight = size_position(_plan(entry=100, stop=100.05), book, SETTINGS, score=100, now_ms=AS_OF)
    assert tight.reason == "fee_max_r"
    tiny = size_position(
        _plan(),
        _account(wallet_usdt=1e-6, available_usdt=1, risk_pct=0.01),
        SETTINGS,
        score=0,
        now_ms=AS_OF,
    )
    assert tiny.reason == "budget"
    negative_fee = size_position(
        _plan(),
        book,
        patched_settings(ASSIST_FEE_BPS_PER_SIDE=-100_000),
        score=100,
        now_ms=AS_OF,
    )
    assert negative_fee.reason == "bad_prices"
    wide = size_position(_plan(entry=100, stop=1000), book, SETTINGS, score=100, now_ms=AS_OF)
    assert wide.reason == "liq_distance"
    no_margin = size_position(_plan(), _account(available_usdt=0), SETTINGS, score=100, now_ms=AS_OF)
    assert no_margin.reason == "margin"
    dust_margin = size_position(_plan(), _account(available_usdt=1e-8), SETTINGS, score=100, now_ms=AS_OF)
    assert dust_margin.reason == "margin"
    sized = size_position(_plan(entry=100, stop=101.5), book, SETTINGS, score=100, now_ms=AS_OF)
    assert sized.reason == "ok" and sized.risk_usdt is not None and sized.gross_risk_usdt is not None
    assert sized.risk_usdt > sized.gross_risk_usdt
    assert sized.leverage == 5

    with pytest.raises(ValueError, match="bad_action"):
        ManagementAction("XRPUSDT", "flatten", "flatten XRPUSDT")
    assert pearson([1, 1], [1, 2]) is None
    assert pearson([1, 1, 1], [1, 2, 3]) is None
    assert pearson([1, 2, 3, 4], [1, 2, 3, 4]) == pytest.approx(1)
    assert closes_to_returns([1, 2], True) == ()  # type: ignore[arg-type]
    assert closes_to_returns([1, 2], 1) == ()
    assert closes_to_returns([1, 0, 2, 3], 3) == ()
    assert closes_to_returns([1, float("nan"), 2, 3], 3) == ()
    assert closes_to_returns([1, 2, 4], 2) == (1.0, 1.0)
    groups = correlation_groups(
        ["XRPUSDT", "DOGEUSDT", "ETHUSDT", "SOLUSDT"],
        {
            "XRPUSDT": (0.01, 0.02, -0.01, 0.03),
            "DOGEUSDT": (0.01, 0.02, -0.01, 0.03),
            "ETHUSDT": (0.01, 0.02, -0.01, 0.03),
            "SOLUSDT": (0.2, -0.2, 0.2, -0.2),
        },
        lookback=4,
        min_abs=0.7,
    )
    assert groups and len(groups[0]) >= 3
    assert pearson([1, 2, 3], [3, 2, 1]) == pytest.approx(-1)
    with pytest.raises(TypeError, match="market_type"):
        returns_from_snapshot(object(), SETTINGS)  # type: ignore[arg-type]
    quiet = MarketSnapshot(
        "quiet",
        AS_OF,
        ("XRPUSDT",),
        (series("XRPUSDT", "15m", (bar(0, 1, 2, 1, 1),), complete=False),),
    )
    assert returns_from_snapshot(quiet, SETTINGS) == {}
    zero_close = MarketSnapshot(
        "zero",
        AS_OF,
        ("XRPUSDT",),
        (
            series(
                "XRPUSDT",
                "15m",
                tuple(bar(i, 1, 2, 0, 0) for i in range(6)),
            ),
        ),
    )
    assert returns_from_snapshot(zero_close, SETTINGS) == {}
    long_only = MarketSnapshot(
        "long",
        AS_OF,
        ("XRPUSDT",),
        (
            series(
                "XRPUSDT",
                "1h",
                tuple(bar(i, 100 + i, 102 + i, 99 + i, 100 + i) for i in range(8)),
            ),
        ),
    )
    assert "XRPUSDT" in returns_from_snapshot(long_only, SETTINGS)
    with pytest.raises(ValueError, match="bad_risk_pct"):
        build_portfolio(None, SETTINGS, returns={}, risk_pct=0)
    empty = build_portfolio(None, SETTINGS, returns={}, risk_pct=1)
    assert empty.unknown_risk is True and empty.wallet_usdt is None
    missing = build_portfolio(
        _account(positions=(_position(stop=None, stop_risk_usdt=None),)),
        SETTINGS,
        returns={},
        risk_pct=1,
    )
    assert missing.unknown_risk is True and missing.open_risk_pct is None
    rich = build_portfolio(
        _account(
            positions=(_position(symbol="BTCUSDT", side="long", qty=2, entry=50, mark=60, stop_risk_usdt=40),)
        ),
        SETTINGS,
        returns={"BTCUSDT": (0.01, -0.02, 0.03, 0.01), "XRPUSDT": (0.01, -0.02, 0.03, 0.01)},
        risk_pct=1,
    )
    assert rich.net_vs_btc_usdt is not None
    assert rich.over_ceiling is True
    other = build_portfolio(
        _account(positions=(_position(stop_risk_usdt=1),)),
        SETTINGS,
        returns={"BTCUSDT": (0.1, 0.2, 0.1), "XRPUSDT": (1, 1, 1)},
        risk_pct=1,
    )
    assert other.net_vs_btc_usdt is None or isinstance(other.net_vs_btc_usdt, float)
    long_hold = _position(side="long", stop=90, mark=120, entry=100)
    actions = suggest_management(
        (long_hold,), {"XRPUSDT": (_frame("4h", "TREND_UP"), _frame("1d", "TREND_UP"))}, SETTINGS
    )
    assert actions[0].action == "tighten_stop"
    not_ready = suggest_management(
        (_position(side="long", stop=90, mark=101, entry=100),),
        {"XRPUSDT": (_frame("4h", "TREND_UP"),)},
        SETTINGS,
    )
    assert not_ready[0].action == "hold"
    no_cover = suggest_management(
        (_position(mark=None),),
        {"XRPUSDT": (_frame("4h", "TREND_DOWN"),)},
        SETTINGS,
    )
    assert no_cover[0].action == "hold"
    same = suggest_management(
        (_position(stop=100, mark=80),),
        {"XRPUSDT": (_frame("4h", "TREND_DOWN"),)},
        SETTINGS,
    )
    assert same[0].action == "hold"
    short_flat = suggest_management(
        (_position(mark=99),),
        {"XRPUSDT": (_frame("4h", "TREND_DOWN"),)},
        SETTINGS,
    )
    assert short_flat[0].action == "hold"
    unusable = suggest_management(
        (_position(),),
        {"XRPUSDT": (_frame("4h", "TREND_DOWN", incomplete=True),)},
        SETTINGS,
    )
    assert unusable == ()
    assert (
        suggest_management((_position(),), {"XRPUSDT": (_frame("4h", "RANGE"),)}, SETTINGS)[0].action
        == "hold"
    )


def test_guard_scale_correlation_and_warnings() -> None:
    market = short_market("DOGEUSDT", "XRPUSDT")
    account = _account(
        wallet_usdt=824.78,
        available_usdt=800,
        risk_pct=3,
        positions=(_position(symbol="ETHUSDT", side="short", qty=1, entry=100, stop_risk_usdt=41.239),),
    )
    result = analyze_market(
        market,
        account=account,
        settings=patched_settings(MUTEX_GROUP=("BTCUSDT",)),
        returns={
            "DOGEUSDT": (0.01, 0.02, -0.01, 0.04),
            "XRPUSDT": (0.01, 0.02, -0.01, 0.04),
            "ETHUSDT": (0.01, 0.02, -0.01, 0.04),
        },
        now_ms=AS_OF,
    )
    admitted = [row for row in result.admissions if row.admitted]
    assert admitted and admitted[0].scaled is True
    refused = [row for row in result.admissions if not row.admitted]
    assert refused

    exhausted = analyze_market(
        short_market("XRPUSDT"),
        account=_account(
            positions=(
                _position(
                    symbol="BTCUSDT",
                    margin_mode="isolated",
                    isolated_margin=500.0,
                    stop_risk_usdt=1,
                ),
            ),
            wallet_usdt=1_000,
            available_usdt=1_000,
        ),
        settings=patched_settings(MUTEX_GROUP=("ETHUSDT",)),
        now_ms=AS_OF,
    )
    assert exhausted.admissions[0].reason == "margin"

    unknown = analyze_market(
        short_market("XRPUSDT"),
        account=_account(wallet_usdt=0, risk_pct=1),
        now_ms=AS_OF,
    )
    assert "unknown_risk" in unknown.warnings
    warned = analyze_market(
        short_market("XRPUSDT"),
        account=_account(
            x4_mode="warn", positions=(_position(stop_risk_usdt=80),), wallet_usdt=1_000, risk_pct=1
        ),
        now_ms=AS_OF,
    )
    assert "x4_warn" in warned.warnings
    assert "over_ceiling" in warned.warnings

    view = analyze_market(short_market("XRPUSDT"), account=_account(), now_ms=AS_OF).symbols[0]
    with pytest.raises(TypeError, match="market_type"):
        apply_risk_guard(object(), (view,), SETTINGS, _account(), now_ms=AS_OF)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="view_type"):
        apply_risk_guard(short_market("XRPUSDT"), (view, "nope"), SETTINGS, _account(), now_ms=AS_OF)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="overlay_type"):
        apply_risk_guard(
            short_market("XRPUSDT"),
            (view,),
            SETTINGS,
            _account(),
            overlay=(object(),),  # type: ignore[arg-type]
            now_ms=AS_OF,
        )
    with pytest.raises(TypeError, match="entry"):
        LevelOverlay("XRPUSDT", True, 1, (1,))  # type: ignore[arg-type]
    bare = SymbolView(
        view.symbol,
        view.regimes,
        view.zones,
        _triggered(state="NO_SETUP", side="short", fresh_entry=False, score=0, passes_score=False),
        view.plan,
        view.solo_size,
    )
    guarded = apply_risk_guard(short_market("XRPUSDT"), (bare,), SETTINGS, _account(), now_ms=AS_OF)
    assert guarded.admissions[0].reason == "no_setup"
    assert math.isfinite(guarded.portfolio.ceiling_pct)


def test_analytics_mark_chase_returns_and_offline_surface() -> None:
    base = short_market("XRPUSDT")
    mark = series(
        "XRPUSDT",
        "5m",
        (bar(0, 90, 91, 89, 90),),
        source="binance_usdm_perp_mark",
        price_kind="mark",
    )
    chased = analyze_market(
        MarketSnapshot(base.snapshot_id, base.as_of_ms, base.symbols, (*base.series, mark)),
        account=_account(),
        now_ms=AS_OF,
    )
    assert chased.symbols[0].setup.chase is True
    assert chased.symbols[0].solo_size.reason == "chase"
    assert chased.admissions[0].reason == "chase"

    other = series(
        "XRPUSDT", "5m", (bar(0, 100.05, 100.2, 100.0, 100.05),), source="binance_spot", price_kind="mark"
    )
    marked = analyze_market(
        MarketSnapshot(base.snapshot_id, base.as_of_ms, base.symbols, (*base.series, other)),
        account=_account(),
        now_ms=AS_OF,
    )
    assert marked.symbols[0].setup.state == "TRIGGERED"

    bad_mark = series(
        "XRPUSDT",
        "5m",
        (FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("1"), Decimal("NaN"), Decimal("1")),),
        source="binance_usdm_perp_mark",
        price_kind="mark",
    )
    fallen = analyze_market(
        MarketSnapshot(base.snapshot_id, base.as_of_ms, base.symbols, (*base.series, bad_mark)),
        account=_account(),
        now_ms=AS_OF,
    )
    assert fallen.symbols[0].plan is not None

    twin_a = series(
        "XRPUSDT",
        "5m",
        (bar(0, 90, 91, 89, 90),),
        source="binance_usdm_perp_mark",
        price_kind="mark",
    )
    twin_b = series(
        "XRPUSDT",
        "5m",
        (bar(1, 91, 92, 90, 91),),
        source="binance_usdm_perp_mark",
        price_kind="mark",
    )
    twins = analyze_market(
        MarketSnapshot(base.snapshot_id, base.as_of_ms, base.symbols, (*base.series, twin_a, twin_b)),
        account=_account(),
        now_ms=AS_OF,
    )
    assert twins.symbols[0].setup.chase is False

    with pytest.raises(TypeError, match="returns_type"):
        analyze_market(base, returns=["nope"], now_ms=AS_OF)  # type: ignore[arg-type]
    merged = analyze_market(
        base,
        account=_account(),
        returns={
            1: (0.1, 0.2, 0.3),  # type: ignore[dict-item]
            "nope": (0.1, 0.2, 0.3),
            "DOGEUSDT": "bad",  # type: ignore[dict-item]
            "ETHUSDT": (0.1, True, 0.2),
            "SOLUSDT": (0.1, float("nan"), 0.2),
            "BNBUSDT": (0.01, -0.02, 0.03, 0.01),
        },
        now_ms=AS_OF,
    )
    assert merged.admissions[0].admitted is True
    picture = analyze_market(base, now_ms=None)
    assert picture.size_status == "cannot_recommend_size"
    assert picture.symbols[0].regimes

    from pathlib import Path

    banned = (
        "redis",
        "jarvise_assist",
        "openrouter",
        "os.environ",
        "socket",
        "httpx",
        "urllib",
        "jarvise.db",
    )
    root = Path("src/jarvise_trader")
    for name in (
        "account.py",
        "analytics.py",
        "plan.py",
        "portfolio.py",
        "read_settings.py",
        "regime.py",
        "risk_guard.py",
        "setup.py",
        "size.py",
        "zones.py",
    ):
        text = (root / name).read_text(encoding="utf-8")
        for token in banned:
            assert token not in text
    import jarvise_trader as trader

    assert trader.analyze_market is analyze_market
    assert EMPTY_STRUCTURE.last_high is None
    assert isinstance(SETTINGS, TraderSettings)


def test_remaining_lines() -> None:
    with pytest.raises(ValueError, match="wallet_usdt"):
        _account(wallet_usdt=-1)
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_floats(patched_settings(TP_R_LEVELS=(True,)), "TP_R_LEVELS")
    with pytest.raises(ValueError, match="bad_setting"):
        catalog_strings(patched_settings(MUTEX_GROUP="BTCUSDT"), "MUTEX_GROUP")
    assert closes_to_returns([1.0, 2.0], 2) == ()

    nasty = FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("1"), object(), Decimal("1"))  # type: ignore[arg-type]
    assert bar_close(nasty) is None
    assert bar_ohlc(nasty) is None
    nan_atr = series(
        "XRPUSDT",
        "4h",
        tuple(bar(i, 100, 101, 99, 100) for i in range(4)),
        indicators={**down_indicators(4), "atr": (float("nan"),) * 4},
    )
    assert classify_series(nan_atr, SETTINGS).atr is None
    negative = series(
        "XRPUSDT",
        "4h",
        tuple(bar(i, 90, 91, 89, 90) for i in range(4)),
        indicators={**down_indicators(4), "atr": (-1.0, -1.0, -1.0, -1.0)},
    )
    assert classify_series(negative, SETTINGS).atr is None
    zero_prev = series(
        "XRPUSDT",
        "4h",
        tuple(bar(i, 90, 91, 89, 90) for i in range(4)),
        indicators={**down_indicators(4), "ema_fast": (0.0, 1.0, 1.0, 102.0)},
    )
    assert classify_series(zero_prev, SETTINGS).ema_slope is None
    up = _measured(close=110, ema_fast=100, ema_mid=90, ema_slow=80, adx=30, plus=28, minus=10, slope_from=90)
    assert up.label == "TREND_UP"

    zone = PriceZone("resistance", 100, 100.2, 2, "4h")
    higher = next(item for item in short_market("XRPUSDT").series if item.interval == "4h")
    lower = next(item for item in short_market("XRPUSDT").series if item.interval == "1h")
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=series("XRPUSDT", "4h", higher.bars, indicators={"atr": ()}),
            lower=lower,
            zones=(),
            settings=SETTINGS,
        )
        is None
    )
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=series("XRPUSDT", "4h", higher.bars, indicators={"atr": tuple([40.0] * 12)}),
            lower=lower,
            zones=(),
            settings=patched_settings(TARGET_R=20.0, TP_R_LEVELS=(1.0,)),
        )
        is None
    )
    high_low = _swing_series("4h", highs={}, lows={4: 95.0, 8: 98.0})
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="long",
            zone=PriceZone("support", 90, 92, 2, "4h"),
            higher=high_low,  # type: ignore[arg-type]
            lower=lower,
            zones=(),
            settings=SETTINGS,
            stop_model="structure",
        )
        is None
    )
    only_lows = _swing_series("4h", highs={}, lows={4: 80.0, 8: 70.0})
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=only_lows,  # type: ignore[arg-type]
            lower=lower,
            zones=(),
            settings=SETTINGS,
            stop_model="structure",
        )
        is None
    )
    low_high = _swing_series("4h", highs={2: 95.0, 7: 98.0}, lows={}, close=90.0)
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=low_high,  # type: ignore[arg-type]
            lower=lower,
            zones=(),
            settings=SETTINGS,
            stop_model="structure",
        )
        is None
    )
    bad_bar = series(
        "XRPUSDT",
        "4h",
        (FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("2"), Decimal("1"), Decimal("1")),),
        indicators={"atr": (1.0,)},
    )
    assert (
        build_trade_plan(
            symbol="XRPUSDT",
            side="short",
            zone=zone,
            higher=bad_bar,
            lower=lower,
            zones=(),
            settings=SETTINGS,
            stop_model="structure",
        )
        is None
    )
    assert (
        build_zones(
            series("XRPUSDT", "4h", (bar(0, 1, 1, 1, 1),), indicators={"atr": ()}),
            None,
            SETTINGS,
            bias="TREND_UP",
        )
        == ()
    )

    resist = PriceZone("resistance", 100, 102, 2, "4h")
    through = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=series(
            "XRPUSDT",
            "4h",
            tuple(bar(i, 120, 121, 119, 120) for i in range(4)),
            indicators=down_indicators(4),
        ),
        trigger=series("XRPUSDT", "5m", (bar(0, 120, 121, 119, 120),)),
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert through.reason == "through_zone"
    nan_inv = series(
        "XRPUSDT",
        "15m",
        (FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("1"), Decimal("NaN"), Decimal("1")),),
    )
    assert (
        evaluate_setup(
            symbol="XRPUSDT",
            bias="TREND_DOWN",
            zones=(resist,),
            higher=series(
                "XRPUSDT",
                "4h",
                tuple(bar(i, 101, 102, 100, 101) for i in range(4)),
                indicators=down_indicators(4),
            ),
            trigger=series("XRPUSDT", "5m", (bar(0, 101, 102, 100, 101),)),
            invalidation=nan_inv,
            regimes=(),
            settings=SETTINGS,
        ).reason
        != "invalidation"
    )
    assert (
        evaluate_setup(
            symbol="XRPUSDT",
            bias="TREND_DOWN",
            zones=(resist,),
            higher=series(
                "XRPUSDT",
                "4h",
                tuple(bar(i, 101, 102, 100, 101) for i in range(4)),
                indicators=down_indicators(4),
            ),
            trigger=series("XRPUSDT", "5m", ()),
            invalidation=None,
            regimes=(),
            settings=SETTINGS,
        ).state
        != "TRIGGERED"
    )
    support = PriceZone("support", 90, 92, 2, "4h")
    late = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_UP",
        zones=(support,),
        higher=series(
            "XRPUSDT", "4h", tuple(bar(i, 91, 92, 90, 91) for i in range(4)), indicators=up_indicators(4)
        ),
        trigger=series(
            "XRPUSDT",
            "5m",
            (bar(0, 91, 93, 89, 92), bar(1, 80, 81, 79, 80)),
        ),
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert late.state != "TRIGGERED"
    odd = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=series(
            "XRPUSDT",
            "4h",
            tuple(bar(i, 101, 102, 100, 101) for i in range(4)),
            indicators=down_indicators(4),
        ),
        trigger=series("XRPUSDT", "5m", (object(), bar(1, 101, 102, 100, 101))),  # type: ignore[arg-type]
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert isinstance(odd, SetupView)
    late_short = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=series(
            "XRPUSDT",
            "4h",
            tuple(bar(i, 101, 102, 100, 101) for i in range(4)),
            indicators=down_indicators(4),
        ),
        trigger=series(
            "XRPUSDT",
            "5m",
            (bar(0, 101, 103, 100, 101), bar(1, 104, 105, 103, 104)),
        ),
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert late_short.state == "INVALIDATED"
    broken_bar = evaluate_setup(
        symbol="XRPUSDT",
        bias="TREND_DOWN",
        zones=(resist,),
        higher=series(
            "XRPUSDT",
            "4h",
            tuple(bar(i, 101, 102, 100, 101) for i in range(4)),
            indicators=down_indicators(4),
        ),
        trigger=series(
            "XRPUSDT",
            "5m",
            (FilteredBar(0, 1, Decimal("5"), Decimal("4"), Decimal("6"), Decimal("5"), Decimal("1")),),
        ),
        invalidation=None,
        regimes=(),
        settings=SETTINGS,
    )
    assert broken_bar.state != "TRIGGERED"

    flat = MarketSnapshot(
        "flat",
        AS_OF,
        ("XRPUSDT",),
        (
            series(
                "XRPUSDT",
                "4h",
                tuple(bar(i, 90, 91, 89, 90) for i in range(12)),
                indicators=down_indicators(12),
            ),
            series(
                "XRPUSDT",
                "1d",
                tuple(bar(i, 90, 91, 89, 90) for i in range(4)),
                indicators=down_indicators(4),
            ),
            series(
                "XRPUSDT",
                "1h",
                tuple(bar(i, 90, 91, 89, 90) for i in range(4)),
                indicators=down_indicators(4),
            ),
        ),
    )
    no_plan = analyze_market(flat, account=_account(), now_ms=AS_OF)
    assert no_plan.symbols[0].solo_size.reason == "no_plan"
    watched = short_market("XRPUSDT")
    far_trigger = series("XRPUSDT", "5m", (bar(0, 80, 81, 79, 80),))
    rows = tuple(item if item.interval != "5m" else far_trigger for item in watched.series)
    watch = analyze_market(
        MarketSnapshot("watch", AS_OF, ("XRPUSDT",), rows), account=_account(), now_ms=AS_OF
    )
    assert watch.symbols[0].solo_size.reason == "not_triggered"
    quiet_trigger = series(
        "XRPUSDT",
        "5m",
        (FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("1"), Decimal("NaN"), Decimal("1")),),
    )
    quiet_rows = tuple(item if item.interval != "5m" else quiet_trigger for item in watched.series)
    quiet = analyze_market(
        MarketSnapshot("quiet", AS_OF, ("XRPUSDT",), quiet_rows), account=_account(), now_ms=AS_OF
    )
    assert quiet.symbols[0].solo_size.reason == "no_setup"
    nan_higher = series(
        "XRPUSDT",
        "4h",
        (FilteredBar(0, 1, Decimal("1"), Decimal("1"), Decimal("1"), Decimal("NaN"), Decimal("1")),),
        indicators={"atr": (1.0,)},
    )
    marked = analyze_market(
        MarketSnapshot("nan", AS_OF, ("XRPUSDT",), (nan_higher,)),
        now_ms=AS_OF,
    )
    assert marked.symbols[0].plan is None

    assert (
        size_position(
            _plan(),
            _account(),
            patched_settings(RISK_SCALE_MIN=0.0, RISK_SCALE_MAX=0.0),
            score=100,
            now_ms=AS_OF,
        ).reason
        == "budget"
    )
    wrong_way = suggest_management(
        (_position(side="long", stop=110, mark=200, entry=100),),
        {"XRPUSDT": (_frame("4h", "TREND_UP"),)},
        SETTINGS,
    )
    assert wrong_way[0].action == "hold"
    short_wrong = suggest_management(
        (_position(side="short", stop=90, mark=50, entry=100),),
        {"XRPUSDT": (_frame("4h", "TREND_DOWN"),)},
        SETTINGS,
    )
    assert short_wrong[0].action == "hold"
    grouped = build_portfolio(
        None,
        SETTINGS,
        returns={
            "XRPUSDT": (0.01, 0.02, -0.01, 0.03),
            "DOGEUSDT": (0.01, 0.02, -0.01, 0.03),
        },
        risk_pct=1,
    )
    assert grouped.groups
    linked = build_portfolio(
        _account(positions=(_position(stop_risk_usdt=1),)),
        SETTINGS,
        returns={
            "BTCUSDT": (0.01, -0.02, 0.03, 0.02),
            "XRPUSDT": (0.01, -0.02, 0.03, 0.02),
        },
        risk_pct=1,
    )
    assert linked.net_vs_btc_usdt is not None
