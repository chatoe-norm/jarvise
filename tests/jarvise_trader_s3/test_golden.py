"""Golden F4 and Risk Guard behavior. Catalog defaults unless a test overrides one key."""

from __future__ import annotations

from decimal import Decimal

from tests.jarvise_trader_s3.builders import AS_OF, patched_settings, short_market

from jarvise_trader.account import AccountContext, AccountPosition, position_risk_usdt
from jarvise_trader.analytics import analyze_market
from jarvise_trader.plan import TargetLevel, TradePlan
from jarvise_trader.risk_guard import LevelOverlay, SymbolView, apply_risk_guard
from jarvise_trader.settings import load_trader_settings
from jarvise_trader.setup import SetupView
from jarvise_trader.size import SizeResult
from jarvise_trader.zones import PriceZone

WALLET = 824.78


def _position(
    symbol: str,
    *,
    stop_risk: float | None = 23.95,
    last_seen_ms: int = AS_OF,
    isolated_margin: float | None = 20.0,
    margin_mode: str | None = "isolated",
    stop: float | None = 32.72,
) -> AccountPosition:
    """Short whose 6 bps fee-inclusive stop risk is exactly 23.95.

    qty 50, entry 32.28, stop 32.72: gross 22 plus fee 1.95. The supplied
    figure matches that floor. A lower figure must not be trusted.
    """
    return AccountPosition(
        symbol=symbol,
        side="short",
        qty=50,
        entry=32.28,
        last_seen_ms=last_seen_ms,
        stop=stop,
        stop_covered=True,
        leverage=5,
        margin_mode=margin_mode,
        isolated_margin=isolated_margin,
        liquidation_price=150.0,
        stop_risk_usdt=stop_risk,
    )


def _account(
    positions: tuple[AccountPosition, ...] = (),
    *,
    wallet: float = WALLET,
    available: float = 800.0,
    as_of_ms: int = AS_OF,
    equity_as_of_ms: int = AS_OF,
    complete: bool = True,
    risk_pct: float | None = 3.0,
    pause_active: bool | None = None,
    x4_mode: str | None = None,
) -> AccountContext:
    return AccountContext(
        wallet_usdt=wallet,
        available_usdt=available,
        as_of_ms=as_of_ms,
        equity_as_of_ms=equity_as_of_ms,
        positions=positions,
        complete=complete,
        risk_pct=risk_pct,
        pause_active=pause_active,
        x4_mode=x4_mode,
        pending_orders=(),
        orders_complete=True,
        maintenance_margin_rate=0.004,
        liquidation_fee_rate=0.0,
        new_margin_mode="isolated",
    )


def _by_symbol(result: object) -> dict[str, object]:
    from jarvise_trader.risk_guard import Admission

    assert hasattr(result, "admissions")
    rows = result.admissions
    assert all(isinstance(row, Admission) for row in rows)
    return {row.symbol: row for row in rows}


def test_f4_empty_book_admits_one_major_short() -> None:
    market = short_market("DOGEUSDT", "XRPUSDT")
    result = analyze_market(market, account=_account(), now_ms=AS_OF)
    rows = _by_symbol(result)
    admitted = [row for row in rows.values() if row.admitted]
    assert len(admitted) == 1
    assert admitted[0].symbol == "DOGEUSDT"
    assert rows["XRPUSDT"].reason == "mutex"
    assert rows["XRPUSDT"].qty is None
    assert rows["XRPUSDT"].leverage is None
    assert admitted[0].risk_usdt is not None
    assert 20 < admitted[0].risk_usdt <= WALLET * 0.03
    assert admitted[0].gross_risk_usdt is not None
    assert admitted[0].gross_risk_usdt < admitted[0].risk_usdt
    assert result.opinion_label == "no_ai_opinion"
    assert result.ai_opinion is False
    assert result.size_status == "ok"
    doge = next(view for view in result.symbols if view.symbol == "DOGEUSDT")
    assert doge.setup.state == "TRIGGERED"
    assert doge.setup.score == 100
    assert doge.plan is not None
    assert doge.plan.stop_model == "atr4h"
    assert admitted[0].entry == doge.plan.entry
    assert admitted[0].stop == doge.plan.stop


def test_f4_stacked_book_shows_5_81_and_refuses_another_major() -> None:
    market = short_market("DOGEUSDT", "XRPUSDT", "ETHUSDT")
    account = _account((_position("XRPUSDT"), _position("DOGEUSDT")))
    result = analyze_market(market, account=account, now_ms=AS_OF)
    book = result.portfolio
    assert position_risk_usdt(_position("XRPUSDT", stop_risk=None), fee_bps=6) == 23.95
    assert position_risk_usdt(_position("XRPUSDT", stop_risk=0), fee_bps=6) == 23.95
    assert book.open_risk_usdt == 47.90
    assert book.open_risk_pct is not None
    assert f"{book.open_risk_pct:.2f}" == "5.81"
    assert book.mutex_exceeded is True
    assert book.over_ceiling is False
    assert book.ceiling_pct == 6
    rows = _by_symbol(result)
    assert rows["XRPUSDT"].reason == "already_open"
    assert rows["DOGEUSDT"].reason == "already_open"
    assert rows["ETHUSDT"].reason == "mutex"
    assert rows["ETHUSDT"].qty is None
    assert all(row.qty is None for row in rows.values())
    assert "mutex_exceeded" in result.warnings


def test_stale_incomplete_account_keeps_the_picture_and_refuses_size() -> None:
    market = short_market("XRPUSDT")
    held = _position("XRPUSDT")
    stale = analyze_market(
        market,
        account=_account(positions=(held,), as_of_ms=AS_OF - 120_001),
        now_ms=AS_OF,
    )
    assert stale.symbols[0].regimes
    assert stale.symbols[0].zones
    assert stale.admissions[0].qty is None
    assert stale.admissions[0].leverage is None
    assert stale.symbols[0].solo_size.qty is None
    assert stale.symbols[0].solo_size.leverage is None
    assert stale.management == ()
    assert stale.size_status == "cannot_recommend_size"
    assert "snapshot_stale" in stale.warnings

    aged = analyze_market(
        market,
        account=_account(positions=(_position("BTCUSDT", last_seen_ms=AS_OF - 900_001),)),
        now_ms=AS_OF,
    )
    assert aged.admissions[0].qty is None
    assert aged.management == ()
    assert "position_stale" in aged.warnings

    incomplete = analyze_market(
        market,
        account=_account(positions=(held,), complete=False),
        now_ms=AS_OF,
    )
    assert incomplete.admissions[0].qty is None
    assert incomplete.management == ()
    assert "incomplete" in incomplete.warnings


def test_exact_age_limits_are_fresh_and_one_millisecond_later_is_stale() -> None:
    market = short_market("XRPUSDT")
    fresh = analyze_market(
        market,
        account=_account(as_of_ms=AS_OF - 120_000, equity_as_of_ms=AS_OF - 360 * 60_000),
        now_ms=AS_OF,
    )
    assert fresh.size_status == "ok"
    stale_equity = analyze_market(
        market,
        account=_account(equity_as_of_ms=AS_OF - 360 * 60_000 - 1),
        now_ms=AS_OF,
    )
    assert stale_equity.size_status == "cannot_recommend_size"
    assert "equity_stale" in stale_equity.warnings


def test_overlay_outside_tolerance_is_replaced_and_c0_still_guards() -> None:
    market = short_market("XRPUSDT")
    account = _account()
    far = analyze_market(
        market,
        account=account,
        overlay=(LevelOverlay("XRPUSDT", 50.0, 40.0, (30.0, 20.0)),),
        now_ms=AS_OF,
    )
    view = far.symbols[0]
    assert view.plan is not None
    assert far.admissions[0].entry == view.plan.entry
    assert far.admissions[0].stop == view.plan.stop
    assert far.opinion_label == "no_ai_opinion"
    assert "overlay_replaced" in far.warnings
    assert far.admissions[0].admitted is True

    plain = analyze_market(market, account=account, now_ms=AS_OF)
    assert plain.opinion_label == "no_ai_opinion"
    assert plain.admissions[0].admitted is True
    assert plain.admissions[0].qty == far.admissions[0].qty


def test_overlay_inside_tolerance_keeps_b_prices() -> None:
    market = short_market("XRPUSDT")
    account = _account()
    preview = analyze_market(market, account=account, now_ms=AS_OF)
    plan = preview.symbols[0].plan
    assert plan is not None
    nudge = 1.0005
    overlay = LevelOverlay(
        "XRPUSDT",
        plan.entry * nudge,
        plan.stop * nudge,
        tuple(level.price * nudge for level in plan.targets),
    )
    result = analyze_market(market, account=account, overlay=(overlay,), now_ms=AS_OF)
    assert result.ai_opinion is True
    assert result.opinion_label == "overlay_within_tolerance"
    assert result.admissions[0].entry == plan.entry
    assert result.admissions[0].stop == plan.stop
    assert abs(result.admissions[0].entry - overlay.entry) > 1e-6


def test_fee_share_above_the_cap_refuses_quantity() -> None:
    market = short_market("XRPUSDT", atr_last=0.45)
    result = analyze_market(market, account=_account(), now_ms=AS_OF)
    plan = result.symbols[0].plan
    assert plan is not None
    assert plan.fee_share_pct > 15
    assert result.admissions[0].qty is None
    assert result.admissions[0].risk_pct is None
    assert result.admissions[0].reason == "fee_max_r"


def test_wide_stop_risk_percent_includes_fees() -> None:
    market = short_market("XRPUSDT")
    result = analyze_market(market, account=_account(risk_pct=1.0), now_ms=AS_OF)
    row = result.admissions[0]
    assert row.admitted
    assert row.risk_usdt is not None and row.gross_risk_usdt is not None
    assert row.fee_usdt is not None and row.fee_usdt > 0
    gross_pct = row.gross_risk_usdt / WALLET * 100
    assert row.risk_pct is not None
    assert row.risk_pct != gross_pct
    assert row.risk_usdt == row.gross_risk_usdt + row.fee_usdt


def test_settings_do_not_read_process_env(monkeypatch: object) -> None:
    monkeypatch.setenv("HERMES_RISK_PCT_SOURCE", "3")
    monkeypatch.setenv("JARVISE_LIVE_TRADING", "true")
    market = short_market("XRPUSDT")
    result = analyze_market(market, account=_account(risk_pct=None), now_ms=AS_OF)
    assert load_trader_settings(None).RISK_PCT_SOURCE == 1.0
    assert result.admissions[0].risk_pct is not None
    assert result.admissions[0].risk_pct < 1.5


def test_guard_recomputes_a_tampered_solo_size() -> None:
    market = short_market("XRPUSDT")
    honest = analyze_market(market, account=_account(), now_ms=AS_OF)
    view = honest.symbols[0]
    tampered = SymbolView(
        symbol=view.symbol,
        regimes=view.regimes,
        zones=view.zones,
        setup=view.setup,
        plan=view.plan,
        solo_size=SizeResult(reason="ok", qty=9999, leverage=5, risk_usdt=1, risk_pct=1),
    )
    guarded = apply_risk_guard(
        market,
        (tampered,),
        load_trader_settings(None),
        _account(),
        now_ms=AS_OF,
    )
    assert guarded.admissions[0].qty is not None
    assert guarded.admissions[0].qty < 100
    assert guarded.admissions[0].qty == honest.admissions[0].qty
    assert guarded.symbols[0].solo_size.qty == guarded.admissions[0].qty
    assert guarded.symbols[0].solo_size.leverage == guarded.admissions[0].leverage
    assert guarded.symbols[0].solo_size.qty != 9999


def test_second_idea_is_refused_when_margin_is_already_used() -> None:
    market = short_market("DOGEUSDT", "XRPUSDT")
    preview = analyze_market(market, account=_account(), settings=patched_settings(MUTEX_GROUP=("BTCUSDT",)))
    solo_margin = preview.symbols[0].solo_size.margin_usdt
    assert solo_margin is not None
    available = (solo_margin + 1e-9) / 0.95
    result = analyze_market(
        market,
        account=_account(available=available),
        settings=patched_settings(MUTEX_GROUP=("BTCUSDT",)),
        now_ms=AS_OF,
    )
    rows = _by_symbol(result)
    assert rows["DOGEUSDT"].admitted is True
    assert rows["XRPUSDT"].reason == "margin"
    assert rows["XRPUSDT"].qty is None
    by_view = {view.symbol: view for view in result.symbols}
    assert by_view["DOGEUSDT"].solo_size.qty == rows["DOGEUSDT"].qty
    assert by_view["XRPUSDT"].solo_size.qty is None
    assert by_view["XRPUSDT"].solo_size.leverage is None


def test_x4_block_and_pause_are_warnings_and_still_admit() -> None:
    market = short_market("XRPUSDT")
    result = analyze_market(
        market,
        account=_account(pause_active=True, x4_mode="block"),
        now_ms=AS_OF,
    )
    assert result.admissions[0].admitted is True
    assert "pause_active" in result.warnings
    assert "x4_block" in result.warnings


def test_caps_refuse_when_the_room_is_already_gone() -> None:
    market = short_market("XRPUSDT")
    account = _account(risk_pct=1.0)
    settings = load_trader_settings(None)
    base = analyze_market(market, account=account, settings=settings, now_ms=AS_OF)
    view = base.symbols[0]

    def once(overrides: dict[str, object]) -> str:
        guarded = apply_risk_guard(
            market,
            (view,),
            patched_settings(**overrides),
            account,
            now_ms=AS_OF,
        )
        return guarded.admissions[0].reason

    assert once({"MAIN_PORT_RISK_CEIL_PCT": 0}) == "risk_cap"
    assert once({"MAIN_SIDE_RISK_CAP_PCT": 0}) == "side_cap"
    assert once({"CORR_GROUP_RISK_CAP_PCT": 0}) == "corr_cap"


def test_guard_pre_reasons_and_overlay_edges() -> None:
    market = short_market("XRPUSDT")
    settings = load_trader_settings(None)
    account = _account()
    base = analyze_market(market, account=account, now_ms=AS_OF)
    view = base.symbols[0]
    assert view.plan is not None
    zone = view.setup.zone
    assert zone is not None

    def setup(**changes: object) -> SetupView:
        fields = {
            "symbol": view.symbol,
            "state": view.setup.state,
            "side": view.setup.side,
            "reason": view.setup.reason,
            "score": view.setup.score,
            "passes_score": view.setup.passes_score,
            "chase": view.setup.chase,
            "fresh_entry": view.setup.fresh_entry,
            "zone": zone,
            "trigger_index": view.setup.trigger_index,
        }
        fields.update(changes)
        return SetupView(**fields)

    def run(symbol_view: SymbolView, *, book: AccountContext | None = account) -> str:
        result = apply_risk_guard(market, (symbol_view,), settings, book, now_ms=AS_OF)
        return result.admissions[0].reason

    no_plan = SymbolView(view.symbol, view.regimes, view.zones, setup(), None, view.solo_size)
    assert run(no_plan) == "no_plan"
    chased = SymbolView(
        view.symbol,
        view.regimes,
        view.zones,
        setup(state="INVALIDATED", chase=True, fresh_entry=False, score=0, passes_score=False),
        view.plan,
        view.solo_size,
    )
    assert run(chased) == "chase"
    watching = SymbolView(
        view.symbol,
        view.regimes,
        view.zones,
        setup(state="WATCH", fresh_entry=False, score=5, passes_score=False),
        view.plan,
        view.solo_size,
    )
    assert run(watching) == "not_triggered"
    empty = SymbolView(
        view.symbol,
        view.regimes,
        view.zones,
        setup(state="NO_SETUP", side=None, fresh_entry=False, score=0, passes_score=False, zone=None),
        None,
        view.solo_size,
    )
    assert run(empty) == "no_plan"
    outsider = SymbolView(
        "PEPEUSDT",
        view.regimes,
        view.zones,
        setup(symbol="PEPEUSDT"),
        TradePlan(
            symbol="PEPEUSDT",
            side=view.plan.side,
            entry=view.plan.entry,
            entry_low=view.plan.entry_low,
            entry_high=view.plan.entry_high,
            stop=view.plan.stop,
            stop_model=view.plan.stop_model,
            stop_distance=view.plan.stop_distance,
            targets=view.plan.targets,
            target_r=view.plan.target_r,
            rr_net=view.plan.rr_net,
            fee_share_pct=view.plan.fee_share_pct,
            fee_blocks_size=view.plan.fee_blocks_size,
            tp1_close_pct=view.plan.tp1_close_pct,
            blocking_prices=view.plan.blocking_prices,
            atr_4h=view.plan.atr_4h,
            atr_1h=view.plan.atr_1h,
        ),
        view.solo_size,
    )
    assert run(outsider) == "not_in_universe"
    assert run(view, book=None) == "cannot_recommend_size"

    odd = TradePlan(
        symbol=view.plan.symbol,
        side="flat",
        entry=view.plan.entry,
        entry_low=view.plan.entry_low,
        entry_high=view.plan.entry_high,
        stop=view.plan.stop,
        stop_model=view.plan.stop_model,
        stop_distance=view.plan.stop_distance,
        targets=view.plan.targets,
        target_r=view.plan.target_r,
        rr_net=view.plan.rr_net,
        fee_share_pct=view.plan.fee_share_pct,
        fee_blocks_size=view.plan.fee_blocks_size,
        tp1_close_pct=view.plan.tp1_close_pct,
        blocking_prices=view.plan.blocking_prices,
        atr_4h=view.plan.atr_4h,
        atr_1h=view.plan.atr_1h,
    )
    assert run(SymbolView(view.symbol, view.regimes, view.zones, setup(), odd, view.solo_size)) == "no_plan"


def test_level_overlay_rejects_bad_prices() -> None:
    import pytest

    with pytest.raises(ValueError, match="bad_symbol"):
        LevelOverlay("nope", 1, 1, (1,))
    with pytest.raises(ValueError, match="entry"):
        LevelOverlay("XRPUSDT", float("nan"), 1, (1,))
    with pytest.raises(TypeError, match="targets"):
        LevelOverlay("XRPUSDT", 1, 1, [1])  # type: ignore[arg-type]
    plan = analyze_market(short_market("XRPUSDT"), account=_account(), now_ms=AS_OF).symbols[0].plan
    assert plan is not None
    short_targets = LevelOverlay("XRPUSDT", plan.entry, plan.stop, (plan.targets[0].price,))
    result = analyze_market(
        short_market("XRPUSDT"),
        account=_account(),
        overlay=(short_targets, LevelOverlay("DOGEUSDT", 1, 1, (1,))),
        now_ms=AS_OF,
    )
    assert result.opinion_label == "no_ai_opinion"
    assert "overlay_replaced" in result.warnings or "overlay_ignored" in result.warnings


def test_duplicate_views_and_bad_inputs() -> None:
    import pytest

    market = short_market("XRPUSDT")
    account = _account()
    view = analyze_market(market, account=account, now_ms=AS_OF).symbols[0]
    settings = load_trader_settings(None)
    with pytest.raises(ValueError, match="duplicate_symbol"):
        apply_risk_guard(market, (view, view), settings, account, now_ms=AS_OF)
    with pytest.raises(TypeError, match="views_type"):
        apply_risk_guard(market, "nope", settings, account, now_ms=AS_OF)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="overlay_type"):
        apply_risk_guard(market, (view,), settings, account, overlay="nope", now_ms=AS_OF)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="overlay_duplicate"):
        overlay = LevelOverlay("XRPUSDT", 1, 1, (1, 1))
        apply_risk_guard(market, (view,), settings, account, overlay=(overlay, overlay), now_ms=AS_OF)
    with pytest.raises(ValueError, match="bad_time"):
        apply_risk_guard(market, (view,), settings, account, now_ms=-1)
    with pytest.raises(TypeError, match="market_type"):
        analyze_market(object())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_time"):
        analyze_market(market, now_ms=True)  # type: ignore[arg-type]


def test_management_text_matches_the_action_and_drops_when_unsizeable() -> None:
    from jarvise_trader.portfolio import suggest_management
    from jarvise_trader.regime import TimeframeRegime

    def frame(interval: str, direction: str, *, high_vol: bool = False) -> TimeframeRegime:
        return TimeframeRegime(
            "XRPUSDT",
            interval,
            direction,
            direction,
            high_vol,
            False,
            False,
            False,
            direction in {"TREND_UP", "TREND_DOWN"},
            30,
            10,
            28,
            -0.1,
            -0.02,
            1,
            0.01,
            100,
            "binance_usdm_perp_trade",
        )

    settings = load_trader_settings(None)
    held = _position("XRPUSDT", stop_risk=10)
    open_orders = AccountPosition(
        symbol="XRPUSDT",
        side="short",
        qty=1,
        entry=100,
        last_seen_ms=AS_OF,
        stop=110,
        stop_covered=True,
        has_resting_entry=True,
        margin_mode="cross",
        stop_risk_usdt=10,
    )
    actions = suggest_management((open_orders,), {"XRPUSDT": (frame("4h", "TREND_DOWN"),)}, settings)
    assert actions[0].action == "hold"
    assert actions[0].text == "hold XRPUSDT"
    early = suggest_management((held,), {"XRPUSDT": (frame("4h", "TREND_UP"),)}, settings)
    assert early[0].action == "early_close"
    assert early[0].text == "early close XRPUSDT"
    reduced = suggest_management(
        (held,),
        {"XRPUSDT": (frame("4h", "TREND_DOWN", high_vol=True), frame("1h", "TREND_DOWN"))},
        settings,
    )
    assert reduced[0].action == "reduce"
    assert reduced[0].text == "reduce XRPUSDT by 50 percent"
    one_hour = suggest_management(
        (held,),
        {"XRPUSDT": (frame("4h", "TREND_DOWN"), frame("1h", "TREND_UP"))},
        settings,
    )
    assert one_hour[0].action == "reduce"
    tight = AccountPosition(
        symbol="XRPUSDT",
        side="short",
        qty=1,
        entry=100,
        last_seen_ms=AS_OF,
        stop=110,
        stop_covered=True,
        mark=80,
        margin_mode="cross",
        stop_risk_usdt=10,
    )
    tightened = suggest_management(
        (tight,),
        {"XRPUSDT": (frame("4h", "TREND_DOWN"), frame("1h", "TREND_DOWN"))},
        settings,
    )
    assert tightened[0].action == "tighten_stop"
    assert tightened[0].stop == 100
    assert tightened[0].text == "tighten stop XRPUSDT to 100.00000000"
    assert "execute" not in tightened[0].text
    skipped = suggest_management(
        (held,),
        {"XRPUSDT": (frame("4h", "TREND_DOWN"),)},
        settings,
        stale_symbols=("XRPUSDT",),
    )
    assert skipped == ()


def test_fee_math_helpers_and_plan_edges() -> None:
    from jarvise_trader.plan import build_trade_plan, fee_share_pct, net_r

    assert fee_share_pct(100, 100, 0.0006) == float("inf")
    assert net_r(100, 101, 98, -1) == 0.0
    market = short_market("XRPUSDT")
    from jarvise_trader.analytics import analyze_market as run

    view = run(market, account=_account(), now_ms=AS_OF).symbols[0]
    assert view.plan is not None
    zone = view.zones[0]
    higher = next(item for item in market.series if item.symbol == "XRPUSDT" and item.interval == "4h")
    lower = next(item for item in market.series if item.symbol == "XRPUSDT" and item.interval == "1h")
    structured = build_trade_plan(
        symbol="XRPUSDT",
        side="short",
        zone=zone,
        higher=higher,
        lower=lower,
        zones=view.zones,
        settings=patched_settings(STOP_MODEL="structure"),
        stop_model="structure",
    )
    assert structured is None or structured.stop_model == "structure"
    assert isinstance(view.plan.targets[0], TargetLevel)
    assert view.plan.targets[0].partial_pct == 50
    assert view.plan.targets[1].partial_pct is None
    assert isinstance(zone, PriceZone)
    assert Decimal("47.90") == Decimal("23.95") + Decimal("23.95")


def test_unsizeable_book_is_blocked_even_if_size_returns_qty(monkeypatch) -> None:
    from jarvise_trader import risk_guard as guard

    def _fake_size(*args: object, **kwargs: object) -> SizeResult:
        return SizeResult(
            reason="ok",
            qty=1.0,
            leverage=5,
            risk_usdt=1.0,
            risk_pct=1.0,
            margin_usdt=20.0,
        )

    monkeypatch.setattr(guard, "size_position", _fake_size)
    result = analyze_market(
        short_market("XRPUSDT"),
        account=_account(complete=False),
        now_ms=AS_OF,
    )
    assert result.size_status == "cannot_recommend_size"
    assert result.admissions[0].qty is None
    assert result.admissions[0].reason == "cannot_recommend_size"
