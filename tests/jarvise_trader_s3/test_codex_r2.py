"""Codex r2 regressions for S3 account risk, pending exposure, correlation, and leverage."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.jarvise_trader_s3.builders import (
    AS_OF,
    bar,
    down_indicators,
    patched_settings,
    series,
    short_market,
)
from tests.jarvise_trader_s3.test_branches import SETTINGS, _account, _plan, _position
from tests.jarvise_trader_s3.test_golden import (
    test_f4_empty_book_admits_one_major_short,
    test_f4_stacked_book_shows_5_81_and_refuses_another_major,
)

from jarvise_trader.account import PendingExposure, assess_account, pending_risk_usdt, position_risk_usdt
from jarvise_trader.analytics import ReturnSeries, analyze_market
from jarvise_trader.filter import FilteredBar
from jarvise_trader.portfolio import _covers, _merge_returns, correlation_groups, returns_from_snapshot
from jarvise_trader.risk_guard import Admission
from jarvise_trader.size import size_position
from jarvise_trader.snapshot import MarketSnapshot

HOUR = 3_600_000


def _pending(**overrides: object) -> PendingExposure:
    """Verified order. Margin 0 is known and does not consume wallet-cap room."""
    fields: dict[str, object] = {
        "symbol": "XRPUSDT",
        "side": "short",
        "qty": 1.0,
        "entry": 1.0,
        "last_seen_ms": AS_OF,
        "stop": 1.1,
        "stop_covered": True,
        "reduce_only": False,
        "reserved_margin_usdt": 0.0,
    }
    fields.update(overrides)
    return PendingExposure(**fields)  # type: ignore[arg-type]


def _clock_bars(closes: list[float]) -> tuple[FilteredBar, ...]:
    bars: list[FilteredBar] = []
    for offset, close in enumerate(closes):
        open_time = offset * HOUR
        price = Decimal(str(close))
        bars.append(
            FilteredBar(
                open_time=open_time,
                close_time=open_time + HOUR,
                open=price,
                high=price + 1,
                low=max(price - 1, Decimal("0.1")),
                close=price,
                volume=Decimal("1"),
            )
        )
    return tuple(bars)


def _moving_market() -> MarketSnapshot:
    """XRP short setup plus DOGE on the same varying 1h closes."""
    base = short_market("XRPUSDT")
    closes = [100, 110, 100, 110, 100, 110]
    bars = _clock_bars(closes)
    kept = tuple(item for item in base.series if item.interval != "1h")
    indicators = down_indicators(len(bars))
    hour = series("XRPUSDT", "1h", bars, indicators=indicators)
    doge = series("DOGEUSDT", "1h", bars, indicators=indicators)
    return MarketSnapshot(base.snapshot_id, base.as_of_ms, ("XRPUSDT", "DOGEUSDT"), (*kept, hour, doge))


def _xrp(result: object) -> Admission:
    assert hasattr(result, "admissions")
    return next(row for row in result.admissions if row.symbol == "XRPUSDT")


def test_understated_stop_risk_cannot_hide_exposure_or_unlock_a_new_idea() -> None:
    """Fresh covered BTC long, qty 10, entry 100, stop 90. Gross loss is 100 USDT.

    Wallet 1000 and catalog risk 1% put the portfolio ceiling at 20 USDT.
    A supplied risk of 0 or 1 must not make that exposure disappear.
    """
    for supplied in (0, 1):
        held = _position(
            symbol="BTCUSDT",
            side="long",
            qty=10,
            entry=100,
            stop=90,
            stop_risk_usdt=supplied,
            liquidation_price=50,
        )
        account = _account(wallet_usdt=1000, available_usdt=1000, risk_pct=1, positions=(held,))
        result = analyze_market(short_market("XRPUSDT"), account=account, now_ms=AS_OF)
        assert result.portfolio.open_risk_usdt >= 100
        row = _xrp(result)
        assert row.reason == "risk_cap"
        assert row.qty is None
        assert row.leverage is None
    raised = _position(stop_risk_usdt=40)
    assert position_risk_usdt(raised, fee_bps=6) == 40


def test_pending_same_side_major_blocks_a_second_major() -> None:
    account = _account(
        wallet_usdt=100_000,
        available_usdt=100_000,
        risk_pct=1,
        pending_orders=(_pending(), _pending(qty=2)),
    )
    result = analyze_market(short_market("DOGEUSDT"), account=account, now_ms=AS_OF)
    assert result.portfolio.mutex_short == ("XRPUSDT",)
    row = result.admissions[0]
    assert row.symbol == "DOGEUSDT"
    assert row.reason == "mutex"
    assert row.qty is None
    assert row.leverage is None


def test_reduce_only_pending_does_not_take_a_mutex_slot() -> None:
    order = _pending(reduce_only=True, stop=None, stop_covered=False)
    assert pending_risk_usdt(order, fee_bps=6) == 0
    account = _account(wallet_usdt=100_000, available_usdt=100_000, pending_orders=(order,))
    result = analyze_market(short_market("DOGEUSDT"), account=account, now_ms=AS_OF)
    assert result.portfolio.mutex_short == ()
    assert result.admissions[0].admitted is True
    assert result.admissions[0].qty is not None


def test_pending_stop_risk_consumes_ceiling_and_correlation_room() -> None:
    covered = _pending(
        symbol="BTCUSDT",
        side="long",
        qty=10,
        entry=100,
        stop=90,
        stop_covered=True,
        stop_risk_usdt=0,
    )
    assert pending_risk_usdt(covered, fee_bps=6) >= 100
    ceiling = analyze_market(
        short_market("XRPUSDT"),
        account=_account(wallet_usdt=1000, available_usdt=1000, risk_pct=1, pending_orders=(covered,)),
        settings=patched_settings(MUTEX_GROUP=("ETHUSDT",)),
        now_ms=AS_OF,
    )
    assert ceiling.portfolio.open_risk_usdt >= 100
    assert _xrp(ceiling).reason == "risk_cap"
    assert _xrp(ceiling).qty is None

    # 15 USDT is 1.5% of 1000. Corr cap 2% leaves 0.5% if counted once.
    # Counting it twice would fill the 2% cap and refuse the idea.
    reserved = _pending(
        symbol="SOLUSDT",
        side="long",
        qty=1,
        entry=100,
        stop=90,
        stop_covered=True,
        stop_risk_usdt=15,
    )
    capped = analyze_market(
        short_market("XRPUSDT"),
        account=_account(wallet_usdt=1000, available_usdt=1000, risk_pct=3, pending_orders=(reserved,)),
        settings=patched_settings(CORR_GROUP_RISK_CAP_PCT=2, MUTEX_GROUP=("ETHUSDT",)),
        now_ms=AS_OF,
    )
    row = _xrp(capped)
    assert row.admitted is True
    assert row.scaled is True
    assert row.risk_usdt is not None
    assert row.risk_usdt < 10

    # Same 15 USDT inside the DOGE/XRP group. It is reserved once, not twice.
    inside = _pending(
        symbol="DOGEUSDT",
        side="long",
        qty=1,
        entry=100,
        stop=90,
        stop_covered=True,
        stop_risk_usdt=15,
    )
    grouped = analyze_market(
        _moving_market(),
        account=_account(wallet_usdt=1000, available_usdt=1000, risk_pct=3, pending_orders=(inside,)),
        settings=patched_settings(CORR_GROUP_RISK_CAP_PCT=2, MUTEX_GROUP=("ETHUSDT",)),
        now_ms=AS_OF,
    )
    grouped_row = _xrp(grouped)
    assert grouped_row.admitted is True
    assert grouped_row.risk_usdt is not None and grouped_row.risk_usdt < 10


def test_incomplete_pending_inventory_refuses_size_and_management() -> None:
    missing = analyze_market(
        short_market("XRPUSDT"),
        account=_account(orders_complete=False),
        now_ms=AS_OF,
    )
    assert missing.size_status == "cannot_recommend_size"
    assert missing.admissions[0].reason == "cannot_recommend_size"
    assert missing.admissions[0].qty is None
    assert missing.admissions[0].leverage is None
    assert missing.management == ()

    naked = _pending(stop=None, stop_covered=False, stop_risk_usdt=25)
    assert pending_risk_usdt(naked, fee_bps=6) is None
    unknown = analyze_market(
        short_market("XRPUSDT"),
        account=_account(pending_orders=(naked,)),
        now_ms=AS_OF,
    )
    assert unknown.size_status == "cannot_recommend_size"
    assert unknown.admissions[0].qty is None
    assert unknown.admissions[0].leverage is None
    assert unknown.management == ()

    stale = assess_account(
        _account(pending_orders=(_pending(last_seen_ms=AS_OF - 900_001),)),
        SETTINGS,
        AS_OF,
    )
    assert stale.reason == "position_stale"
    assert stale.sizeable is False


def test_complete_empty_pending_inventory_keeps_the_golden_books() -> None:
    test_f4_empty_book_admits_one_major_short()
    test_f4_stacked_book_shows_5_81_and_refuses_another_major()


def test_partial_return_override_does_not_drop_the_correlation_cap() -> None:
    market = _moving_market()
    stamped = returns_from_snapshot(market, SETTINGS)
    assert set(stamped) == {"DOGEUSDT", "XRPUSDT"}
    held = _position(symbol="DOGEUSDT", side="short", qty=1, entry=100, stop=110, stop_risk_usdt=15)
    account = _account(wallet_usdt=1000, available_usdt=1000, risk_pct=3, positions=(held,))
    settings = patched_settings(CORR_GROUP_RISK_CAP_PCT=2, MUTEX_GROUP=("ETHUSDT",))

    def admitted(override: object | None = None) -> Admission:
        result = analyze_market(
            market,
            account=account,
            settings=settings,
            returns=None if override is None else override,  # type: ignore[arg-type]
            now_ms=AS_OF,
        )
        row = _xrp(result)
        assert row.admitted is True
        assert row.risk_usdt is not None and row.risk_usdt < 10
        grouped = result.portfolio.groups
        assert any(set(group.symbols) >= {"DOGEUSDT", "XRPUSDT"} for group in grouped)
        return row

    admitted(None)
    same_values = tuple(value for _stamp, value in stamped["DOGEUSDT"])
    admitted({"DOGEUSDT": same_values})
    admitted({"DOGEUSDT": ReturnSeries("4h", stamped["DOGEUSDT"])})
    admitted({"DOGEUSDT": ReturnSeries("1h", ((1, 0.1), (2, -0.2), (3, 0.3), (4, 0.1)))})
    admitted({"DOGEUSDT": ReturnSeries("1h", stamped["DOGEUSDT"])})

    alone = analyze_market(
        short_market("XRPUSDT"),
        account=account,
        settings=settings,
        now_ms=AS_OF,
    )
    solo = _xrp(alone)
    assert solo.admitted is True
    assert solo.risk_usdt is not None and solo.risk_usdt > 15


def test_float_overrides_align_only_when_the_snapshot_has_no_returns() -> None:
    quiet = MarketSnapshot(
        "quiet",
        AS_OF,
        ("XRPUSDT",),
        (series("XRPUSDT", "15m", (bar(0, 1, 2, 1, 1),), complete=False),),
    )
    floats = {"XRPUSDT": (0.01, 0.02, -0.01), "DOGEUSDT": (0.01, 0.02, -0.01)}
    merged = _merge_returns(quiet, SETTINGS, floats)
    assert correlation_groups(("DOGEUSDT", "XRPUSDT"), merged, lookback=60, min_abs=0.7) == (
        ("DOGEUSDT", "XRPUSDT"),
    )
    disagree = {
        "XRPUSDT": ReturnSeries("1h", ((1, 0.1), (2, 0.2), (3, -0.1))),
        "DOGEUSDT": ReturnSeries("4h", ((1, 0.1), (2, 0.2), (3, -0.1))),
    }
    assert _merge_returns(quiet, SETTINGS, disagree) == {}
    agreed = {
        "XRPUSDT": ReturnSeries("1h", ((1, 0.01), (2, 0.02), (3, -0.01))),
        "DOGEUSDT": ReturnSeries("1h", ((1, 0.01), (2, 0.02), (3, -0.01))),
    }
    agreed_book = _merge_returns(quiet, SETTINGS, agreed)
    assert correlation_groups(("DOGEUSDT", "XRPUSDT"), agreed_book, lookback=60, min_abs=0.7) == (
        ("DOGEUSDT", "XRPUSDT"),
    )
    assert _covers(((1, 0.1), (2, 0.2)), ((1, 0.1), (2, 0.2), (3, 0.3))) is False


def test_near_boundary_stop_is_not_five_times_leverage() -> None:
    """Maintenance 0.4% of entry, liquidation fee 0, isolated or cross.

    Bankruptcy distance at 5× is 100/5 = 20. The approximate liquidation
    distance is 20 - 100 * 0.004 = 19.6. ``LIQ_MULT`` times |100 - 90.001|
    is 19.998. 19.6 is not above 19.998, so 5× is refused and 4× is used
    (25 - 0.4 = 24.6). This is not an exchange maintenance-tier formula.
    """
    isolated = _account(maintenance_margin_rate=0.004, liquidation_fee_rate=0.0, new_margin_mode="isolated")
    near = size_position(_plan(entry=100, stop=90.001), isolated, SETTINGS, score=100, now_ms=AS_OF)
    assert near.reason == "ok"
    assert near.leverage == 4
    assert near.qty is not None
    cross = size_position(
        _plan(entry=100, stop=90.001),
        _account(new_margin_mode="cross"),
        SETTINGS,
        score=100,
        now_ms=AS_OF,
    )
    assert cross.leverage == 4
    for broken in (
        _account(maintenance_margin_rate=None),
        _account(liquidation_fee_rate=None),
        _account(new_margin_mode=None),
    ):
        refused = size_position(_plan(entry=100, stop=99), broken, SETTINGS, score=100, now_ms=AS_OF)
        assert refused.reason == "liq_distance"
        assert refused.qty is None
        assert refused.leverage is None


def test_new_account_fields_reject_bad_values() -> None:
    with pytest.raises(TypeError, match="pending_orders"):
        _account(pending_orders="nope")
    with pytest.raises(TypeError, match="pending_type"):
        _account(pending_orders=(object(),))
    with pytest.raises(TypeError, match="orders_complete"):
        _account(orders_complete="yes")
    with pytest.raises(ValueError, match="maintenance_margin_rate"):
        _account(maintenance_margin_rate=1.1)
    with pytest.raises(ValueError, match="liquidation_fee_rate"):
        _account(liquidation_fee_rate=1.1)
    with pytest.raises(ValueError, match="new_margin_mode"):
        _account(new_margin_mode="weird")
    with pytest.raises(ValueError, match="bad_side"):
        _pending(side="flat")
    with pytest.raises(ValueError, match="bad_symbol"):
        _pending(symbol="nope")
    with pytest.raises(ValueError, match="reserved_margin_usdt"):
        _pending(reserved_margin_usdt=-1)
    with pytest.raises(TypeError, match="reduce_only"):
        _pending(reduce_only=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="pending_type"):
        pending_risk_usdt(object(), fee_bps=6)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_interval"):
        ReturnSeries("2h", ())
    with pytest.raises(TypeError, match="points"):
        ReturnSeries("1h", "nope")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_point"):
        ReturnSeries("1h", (0.1,))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_point"):
        ReturnSeries("1h", ((True, 0.1),))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_point"):
        ReturnSeries("1h", ((1, True),))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_point"):
        ReturnSeries("1h", ((1, float("nan")),))
    kept = ReturnSeries("1h", [(1, 0.1), (2, -0.2)])  # type: ignore[arg-type]
    assert kept.points == ((1, 0.1), (2, -0.2))
