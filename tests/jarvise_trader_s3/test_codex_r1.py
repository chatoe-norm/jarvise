"""Codex r1 regressions for the S3 guard. Synthetic bars only."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
from tests.jarvise_trader_s3.builders import AS_OF, patched_settings, series, short_market
from tests.jarvise_trader_s3.test_branches import SETTINGS, _account, _plan, _position
from tests.jarvise_trader_s3.test_golden import _account as f4_account

from jarvise_trader.account import assess_account, position_risk_usdt
from jarvise_trader.analytics import analyze_market
from jarvise_trader.filter import FilteredBar
from jarvise_trader.portfolio import _aligned_corr, _observations, correlation_groups, returns_from_snapshot
from jarvise_trader.risk_guard import SymbolView, _remaining_margin, apply_risk_guard
from jarvise_trader.settings import load_trader_settings
from jarvise_trader.size import SizeResult, floor_qty, margin_budget_usdt, size_position
from jarvise_trader.snapshot import MarketSnapshot, SeriesSnapshot

HOUR = 3_600_000


def _clock_bars(start_ms: int, step: int, closes: list[float]) -> tuple[FilteredBar, ...]:
    bars: list[FilteredBar] = []
    for offset, close in enumerate(closes):
        open_time = start_ms + offset * step
        bars.append(
            FilteredBar(
                open_time=open_time,
                close_time=open_time + step,
                open=Decimal(str(close)),
                high=Decimal(str(close + 1)),
                low=Decimal(str(max(close - 1, 0.1))),
                close=Decimal(str(close)),
                volume=Decimal("1"),
            )
        )
    return tuple(bars)


def _book(rows: tuple[SeriesSnapshot, ...]) -> MarketSnapshot:
    symbols = tuple(sorted({row.symbol for row in rows}))
    return MarketSnapshot("r1", AS_OF, symbols, rows)


def _drop(market: MarketSnapshot, symbol: str, interval: str) -> MarketSnapshot:
    kept = tuple(item for item in market.series if not (item.symbol == symbol and item.interval == interval))
    return MarketSnapshot(market.snapshot_id, market.as_of_ms, market.symbols, kept)


def _edit(market: MarketSnapshot, symbol: str, interval: str, **changes: object) -> MarketSnapshot:
    rows = tuple(
        replace(item, **changes) if item.symbol == symbol and item.interval == interval else item
        for item in market.series
    )
    return MarketSnapshot(market.snapshot_id, market.as_of_ms, market.symbols, rows)


def test_missing_invalidation_does_not_admit_a_fresh_trigger() -> None:
    market = _drop(short_market("XRPUSDT"), "XRPUSDT", "15m")
    result = analyze_market(market, account=_account(), now_ms=AS_OF)
    setup = result.symbols[0].setup
    assert setup.state != "TRIGGERED"
    assert setup.fresh_entry is False
    assert setup.reason == "invalidation_unverified"
    assert result.admissions[0].qty is None
    assert result.symbols[0].solo_size.qty is None
    assert result.symbols[0].solo_size.leverage is None
    assert result.size_status == "cannot_recommend_size"


def test_prebuilt_trigger_without_invalidation_is_refused() -> None:
    full = analyze_market(short_market("XRPUSDT"), account=_account(), now_ms=AS_OF)
    view = full.symbols[0]
    assert view.setup.state == "TRIGGERED"
    guarded = apply_risk_guard(
        _drop(short_market("XRPUSDT"), "XRPUSDT", "15m"),
        (view,),
        SETTINGS,
        _account(),
        now_ms=AS_OF,
    )
    assert guarded.admissions[0].reason == "market_incomplete"
    assert guarded.admissions[0].qty is None
    assert guarded.symbols[0].solo_size.qty is None
    assert guarded.symbols[0].solo_size.leverage is None
    assert guarded.size_status == "cannot_recommend_size"


def test_incomplete_required_frame_refuses_the_triggered_view() -> None:
    market = _edit(short_market("XRPUSDT"), "XRPUSDT", "1d", complete=False)
    result = analyze_market(market, account=_account(), now_ms=AS_OF)
    assert result.symbols[0].setup.state == "TRIGGERED"
    assert result.admissions[0].reason == "market_incomplete"
    assert result.admissions[0].qty is None
    assert result.symbols[0].solo_size.qty is None
    assert result.size_status == "cannot_recommend_size"
    assert "market_incomplete" in result.warnings


def test_later_now_stales_a_snapshot_whose_flags_are_fresh() -> None:
    later = AS_OF + 5 * 60_000 + 1
    held = _position(mark=80, last_seen_ms=AS_OF)
    fresh = analyze_market(
        short_market("XRPUSDT"),
        account=_account(positions=(held,)),
        now_ms=AS_OF,
    )
    assert fresh.management
    assert fresh.management[0].action == "tighten_stop"
    aged_book = _account(
        positions=(_position(mark=80, last_seen_ms=later),),
        as_of_ms=later,
        equity_as_of_ms=later,
    )
    stale = analyze_market(short_market("XRPUSDT"), account=aged_book, now_ms=later)
    assert stale.symbols[0].setup.state == "TRIGGERED"
    assert stale.admissions[0].reason == "market_stale"
    assert stale.admissions[0].qty is None
    assert stale.admissions[0].leverage is None
    assert stale.symbols[0].solo_size.qty is None
    assert stale.symbols[0].solo_size.leverage is None
    assert all(action.action not in {"early_close", "reduce", "tighten_stop"} for action in stale.management)
    assert stale.size_status == "cannot_recommend_size"
    assert "market_stale" in stale.warnings


def test_stored_stale_flag_and_a_future_bar_block_admission() -> None:
    full = analyze_market(short_market("XRPUSDT"), account=_account(), now_ms=AS_OF)
    view = full.symbols[0]
    flagged = apply_risk_guard(
        _edit(short_market("XRPUSDT"), "XRPUSDT", "15m", stale=True),
        (view,),
        SETTINGS,
        _account(),
        now_ms=AS_OF,
    )
    assert flagged.admissions[0].reason == "market_stale"
    market = short_market("XRPUSDT")
    future_rows = []
    for item in market.series:
        if item.interval == "5m":
            bar = item.bars[-1]
            moved = FilteredBar(
                bar.open_time,
                AS_OF + 1,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume,
            )
            future_rows.append(replace(item, bars=(moved,), stale=False))
        else:
            future_rows.append(item)
    future = MarketSnapshot(market.snapshot_id, market.as_of_ms, market.symbols, tuple(future_rows))
    ahead = apply_risk_guard(future, (view,), SETTINGS, _account(), now_ms=AS_OF)
    assert ahead.admissions[0].reason == "market_stale"


def test_ambiguous_frame_and_a_healthy_sibling_keep_one_admission() -> None:
    base = short_market("DOGEUSDT", "XRPUSDT")
    extra = series("XRPUSDT", "1d", base.series[0].bars)
    mixed = MarketSnapshot(base.snapshot_id, base.as_of_ms, base.symbols, (*base.series, extra))
    result = analyze_market(
        mixed,
        account=_account(),
        settings=patched_settings(MUTEX_GROUP=("BTCUSDT",)),
        now_ms=AS_OF,
    )
    rows = {row.symbol: row for row in result.admissions}
    assert rows["DOGEUSDT"].admitted is True
    assert rows["XRPUSDT"].reason == "market_ambiguous"
    assert rows["XRPUSDT"].qty is None
    assert result.size_status == "ok"
    views = {view.symbol: view for view in result.symbols}
    assert views["XRPUSDT"].solo_size.qty is None
    assert views["DOGEUSDT"].solo_size.qty == rows["DOGEUSDT"].qty


def test_returned_views_do_not_keep_a_tampered_or_refused_quantity() -> None:
    market = short_market("XRPUSDT")
    honest = analyze_market(market, account=_account(), now_ms=AS_OF)
    view = honest.symbols[0]
    tampered = SymbolView(
        view.symbol,
        view.regimes,
        view.zones,
        view.setup,
        view.plan,
        SizeResult(reason="ok", qty=9999, leverage=5, risk_usdt=1, risk_pct=1),
    )
    guarded = apply_risk_guard(market, (tampered,), SETTINGS, _account(), now_ms=AS_OF)
    assert guarded.admissions[0].admitted is True
    assert guarded.symbols[0].solo_size.qty == guarded.admissions[0].qty
    assert guarded.symbols[0].solo_size.qty != 9999
    assert guarded.symbols[0].solo_size.leverage == guarded.admissions[0].leverage

    stale = analyze_market(
        market,
        account=_account(as_of_ms=AS_OF - 120_001),
        now_ms=AS_OF,
    )
    assert stale.size_status == "cannot_recommend_size"
    assert all(view.solo_size.qty is None and view.solo_size.leverage is None for view in stale.symbols)
    assert all(row.qty is None and row.leverage is None for row in stale.admissions)
    assert stale.management == ()

    stacked = analyze_market(short_market("DOGEUSDT", "XRPUSDT"), account=f4_account(), now_ms=AS_OF)
    admitted = {row.symbol: row for row in stacked.admissions}
    for view in stacked.symbols:
        decision = admitted[view.symbol]
        if decision.admitted:
            assert view.solo_size.qty == decision.qty
            assert view.solo_size.leverage == decision.leverage
        else:
            assert view.solo_size.qty is None
            assert view.solo_size.leverage is None


def test_partially_invested_account_is_not_double_counted() -> None:
    held = _position(
        symbol="BTCUSDT",
        side="long",
        stop=90,
        mark=100,
        margin_mode="isolated",
        isolated_margin=300,
        liquidation_price=70,
        stop_risk_usdt=10,
    )
    account = _account(wallet_usdt=1000, available_usdt=200, positions=(held,))
    room = _remaining_margin(account, SETTINGS)
    assert room == pytest.approx(min(200 * 0.95, 1000 * 0.5 - 300))
    assert room > 0
    result = analyze_market(
        short_market("XRPUSDT"),
        account=account,
        settings=patched_settings(MUTEX_GROUP=("ETHUSDT",)),
        now_ms=AS_OF,
    )
    assert result.admissions[0].admitted is True
    assert result.admissions[0].reason == "admitted"
    assert result.admissions[0].qty is not None


def test_uncovered_and_incomplete_positions_are_not_sizeable() -> None:
    uncovered = _position(stop_covered=False, stop_risk_usdt=25)
    assert position_risk_usdt(uncovered, fee_bps=6) is None
    assert assess_account(_account(positions=(uncovered,)), SETTINGS, AS_OF).reason == "unknown_risk"

    claimed = _position(stop=None, stop_covered=True, stop_risk_usdt=12)
    assert position_risk_usdt(claimed, fee_bps=0) is None
    assert assess_account(_account(positions=(claimed,)), SETTINGS, AS_OF).reason == "unknown_risk"

    zero = _position(stop=None, stop_covered=False, stop_risk_usdt=0)
    assert position_risk_usdt(zero, fee_bps=6) is None
    assert assess_account(_account(positions=(zero,)), SETTINGS, AS_OF).reason == "unknown_risk"

    covered_zero = _position(stop_risk_usdt=0)
    floor = position_risk_usdt(_position(stop_risk_usdt=None), fee_bps=6)
    assert floor is not None and floor > 0
    assert position_risk_usdt(covered_zero, fee_bps=6) == floor
    assert assess_account(_account(positions=(covered_zero,)), SETTINGS, AS_OF).sizeable is True

    for changes in ({"leverage": None}, {"margin_mode": None}, {"liquidation_price": None}):
        verdict = assess_account(_account(positions=(_position(**changes),)), SETTINGS, AS_OF)
        assert verdict.reason == "unknown_risk"
        assert verdict.sizeable is False

    waived = assess_account(
        _account(complete=False, positions=(_position(stop_covered=False),)),
        SETTINGS,
        AS_OF,
    )
    assert waived.reason == "incomplete"
    assert waived.unknown_risk is True
    assert waived.sizeable is False


def test_floor_qty_never_rounds_up_through_a_boundary() -> None:
    below = 1 - 1e-15
    floored = floor_qty(below)
    assert floored < 1
    assert floored <= below
    assert floor_qty(1.0) == 1.0
    assert floor_qty(1e-8) == pytest.approx(1e-8)
    assert floor_qty(1e-8 - 1e-15) == 0.0
    assert floor_qty(1e-12) == 0.0


def test_liquidation_bound_is_strict_at_the_catalog_multiple() -> None:
    book = _account()
    edge = size_position(_plan(entry=100, stop=90), book, SETTINGS, score=100, now_ms=AS_OF)
    assert edge.reason == "ok"
    assert edge.leverage == 4
    assert edge.qty is not None
    assert edge.risk_usdt is not None
    assert edge.margin_usdt is not None
    assert edge.budget_usdt is not None
    assert edge.risk_usdt <= edge.budget_usdt
    assert edge.margin_usdt <= margin_budget_usdt(book, SETTINGS)
    assert edge.qty <= edge.budget_usdt / abs(100 - 90)
    refused = size_position(_plan(entry=100, stop=50), book, SETTINGS, score=100, now_ms=AS_OF)
    assert refused.reason == "liq_distance"
    assert refused.qty is None
    assert refused.leverage is None


def test_correlation_requires_one_timeframe_and_shared_timestamps() -> None:
    closes = [100, 110, 100, 110, 100, 110]
    hour = series("XRPUSDT", "1h", _clock_bars(0, HOUR, closes), anchor=False)
    other = series("DOGEUSDT", "4h", _clock_bars(0, 4 * HOUR, closes), anchor=False)
    mixed = _book((hour, other))
    mixed_returns = returns_from_snapshot(mixed, SETTINGS)
    assert "XRPUSDT" in mixed_returns
    assert "DOGEUSDT" not in mixed_returns
    assert correlation_groups(("XRPUSDT", "DOGEUSDT"), mixed_returns, lookback=60, min_abs=0.7) == ()

    shifted = _book(
        (
            series("XRPUSDT", "1h", _clock_bars(0, HOUR, closes), anchor=False),
            series("DOGEUSDT", "1h", _clock_bars(10 * HOUR, HOUR, closes), anchor=False),
        )
    )
    shifted_returns = returns_from_snapshot(shifted, SETTINGS)
    assert set(shifted_returns) == {"DOGEUSDT", "XRPUSDT"}
    assert correlation_groups(tuple(shifted_returns), shifted_returns, lookback=60, min_abs=0.7) == ()

    aligned = _book(
        (
            series("XRPUSDT", "1h", _clock_bars(0, HOUR, closes), anchor=False),
            series("DOGEUSDT", "1h", _clock_bars(0, HOUR, closes), anchor=False),
        )
    )
    aligned_returns = returns_from_snapshot(aligned, SETTINGS)
    groups = correlation_groups(tuple(aligned_returns), aligned_returns, lookback=60, min_abs=0.7)
    assert groups == (("DOGEUSDT", "XRPUSDT"),)

    only_four = _book((series("ETHUSDT", "4h", _clock_bars(0, 4 * HOUR, closes), anchor=False),))
    assert "ETHUSDT" in returns_from_snapshot(only_four, SETTINGS)


def test_snapshot_returns_skip_unusable_series() -> None:
    closes = [100, 101, 102, 103, 104, 105]
    good = series("XRPUSDT", "1h", _clock_bars(0, HOUR, closes), anchor=False)
    gapped = _clock_bars(0, HOUR, closes[:3]) + _clock_bars(4 * HOUR, HOUR, closes[3:])
    gap = series("DOGEUSDT", "1h", gapped, anchor=False)
    assert "DOGEUSDT" not in returns_from_snapshot(_book((good, gap)), SETTINGS)

    zero = series("DOGEUSDT", "1h", _clock_bars(0, HOUR, [100, 0, 102, 103, 104, 105]), anchor=False)
    assert "DOGEUSDT" not in returns_from_snapshot(_book((good, zero)), SETTINGS)

    quiet = series("DOGEUSDT", "1h", _clock_bars(0, HOUR, closes), anchor=False, complete=False)
    assert "DOGEUSDT" not in returns_from_snapshot(_book((good, quiet)), SETTINGS)

    aged = series("DOGEUSDT", "1h", _clock_bars(0, HOUR, closes), anchor=False, stale=True)
    assert "DOGEUSDT" not in returns_from_snapshot(_book((good, aged)), SETTINGS)

    twin = series("DOGEUSDT", "1h", _clock_bars(0, HOUR, closes), anchor=False)
    assert "DOGEUSDT" not in returns_from_snapshot(_book((good, twin, twin)), SETTINGS)

    short = series("DOGEUSDT", "1h", _clock_bars(0, HOUR, closes[:2]), anchor=False)
    assert "DOGEUSDT" not in returns_from_snapshot(_book((good, short)), SETTINGS)

    nan_bar = FilteredBar(0, HOUR, Decimal("1"), Decimal("1"), Decimal("1"), Decimal("NaN"), Decimal("1"))
    # Pad so the series is long enough to be selected, then poison one close.
    poisoned = (nan_bar,) + _clock_bars(HOUR, HOUR, closes)
    bad = series("DOGEUSDT", "1h", poisoned, anchor=False)
    assert "DOGEUSDT" not in returns_from_snapshot(_book((good, bad)), SETTINGS)


def test_observation_alignment_rejects_bad_samples_and_long_tails() -> None:
    assert _observations(()) == ()
    assert _observations(((1, 0.1), "bad")) == ()
    assert _observations(((True, 0.1),)) == ()
    assert _observations((("t", 0.1),)) == ()
    assert _observations(((1, True),)) == ()
    assert _observations(((1, "x"),)) == ()
    assert _observations(((1, float("nan")),)) == ()
    assert _observations((True,)) == ()
    assert _observations(("x",)) == ()
    assert _observations((float("nan"),)) == ()
    stamped = _observations((0.1, 0.2, 0.3))
    assert [item[0] for item in stamped] == [-2, -1, 0]
    points = tuple((index, 0.01 * (index + 1)) for index in range(5))
    assert _aligned_corr(points, points, 3) == pytest.approx(1)
    assert load_trader_settings(None).LIQ_MULT == 2
