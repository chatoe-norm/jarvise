"""Codex r3 regressions: pending wallet margin, direct-guard correlation, group sums."""

from __future__ import annotations

import pytest
from tests.jarvise_trader_s3.builders import AS_OF, patched_settings, short_market
from tests.jarvise_trader_s3.test_branches import SETTINGS, _account, _position
from tests.jarvise_trader_s3.test_codex_r2 import _moving_market, _pending, _xrp

from jarvise_trader.account import pending_risk_usdt
from jarvise_trader.analytics import ReturnSeries, analyze_market
from jarvise_trader.portfolio import build_portfolio, returns_from_snapshot
from jarvise_trader.risk_guard import _remaining_margin, apply_risk_guard
from jarvise_trader.size import size_position

_RETURNS = {
    "DOGEUSDT": (0.01, 0.02, -0.01, 0.04),
    "XRPUSDT": (0.01, 0.02, -0.01, 0.04),
}


def _group_risk(groups: object, symbol: str) -> float:
    assert isinstance(groups, tuple)
    group = next(item for item in groups if symbol in item.symbols)
    return float(group.risk_usdt)


def test_pending_margin_reduces_wallet_cap_room_only() -> None:
    """Wallet 1000, pending BTC margin 400, available already net at 600.

    The 50% wallet ceiling leaves 100 after the pending margin. Available
    stays 600 * 0.95. Subtracting the 400 from available again would be a
    different room, and ignoring it would leave the 500 ceiling.
    """
    pending = _pending(
        symbol="BTCUSDT",
        side="long",
        qty=20,
        entry=100,
        stop=99,
        stop_covered=True,
        reserved_margin_usdt=400,
    )
    assert pending_risk_usdt(pending, fee_bps=6) == pytest.approx(22.388)
    account = _account(
        wallet_usdt=1000,
        available_usdt=600,
        risk_pct=3,
        pending_orders=(pending,),
    )
    room = _remaining_margin(account, SETTINGS)
    assert room == pytest.approx(100)
    assert room == pytest.approx(min(600 * 0.95, 1000 * 0.5 - 400))

    held = _position(
        symbol="ETHUSDT",
        side="long",
        margin_mode="isolated",
        isolated_margin=50,
        liquidation_price=50,
    )
    stacked = _account(
        wallet_usdt=1000,
        available_usdt=600,
        risk_pct=3,
        positions=(held,),
        pending_orders=(pending,),
    )
    assert _remaining_margin(stacked, SETTINGS) == pytest.approx(50)

    wide = _account(
        wallet_usdt=10_000,
        available_usdt=200,
        pending_orders=(
            _pending(symbol="BTCUSDT", side="long", qty=1, entry=100, stop=90, reserved_margin_usdt=100),
        ),
    )
    # Available is already net. Deducting the 100 again would leave 95.
    assert _remaining_margin(wide, SETTINGS) == pytest.approx(190)
    assert _remaining_margin(wide, SETTINGS) == pytest.approx(min(200 * 0.95, 10_000 * 0.5 - 100))

    other = _pending(symbol="ETHUSDT", side="long", qty=1, entry=100, stop=90, reserved_margin_usdt=50)
    summed = _account(
        wallet_usdt=1000,
        available_usdt=1000,
        pending_orders=(pending, other),
    )
    assert _remaining_margin(summed, SETTINGS) == pytest.approx(min(950, 500 - 450))

    closing = _pending(reduce_only=True, stop=None, stop_covered=False, reserved_margin_usdt=None)
    assert _remaining_margin(
        _account(available_usdt=200, pending_orders=(closing,)), SETTINGS
    ) == pytest.approx(_remaining_margin(_account(available_usdt=200), SETTINGS))
    reserved_close = _pending(reduce_only=True, stop=None, stop_covered=False, reserved_margin_usdt=400)
    assert _remaining_margin(
        _account(wallet_usdt=1000, available_usdt=1000, pending_orders=(reserved_close,)),
        SETTINGS,
    ) == pytest.approx(min(950, 500 - 400))

    unknown = _account(
        wallet_usdt=1000,
        available_usdt=600,
        risk_pct=3,
        pending_orders=(
            _pending(
                symbol="BTCUSDT",
                side="long",
                qty=20,
                entry=100,
                stop=99,
                stop_covered=True,
                reserved_margin_usdt=None,
            ),
        ),
    )
    assert _remaining_margin(unknown, SETTINGS) == 0

    result = analyze_market(short_market("XRPUSDT"), account=account, now_ms=AS_OF)
    row = _xrp(result)
    assert row.admitted is True
    assert row.reason == "admitted"
    assert row.scaled is True
    assert row.qty is not None and row.entry is not None and row.leverage is not None
    margin = row.qty * row.entry / row.leverage
    assert result.symbols[0].solo_size.margin_usdt == pytest.approx(margin)
    assert 0 < margin <= room + 1e-9
    assert 400 + margin <= 500 + 1e-6
    plan = result.symbols[0].plan
    assert plan is not None
    solo = size_position(
        plan,
        _account(wallet_usdt=1000, available_usdt=600, risk_pct=3),
        SETTINGS,
        score=result.symbols[0].setup.score,
        now_ms=AS_OF,
    )
    assert solo.margin_usdt is not None and solo.margin_usdt > 300
    assert 400 + solo.margin_usdt > 500
    assert margin < 150

    refused = analyze_market(short_market("XRPUSDT"), account=unknown, now_ms=AS_OF)
    blocked = _xrp(refused)
    assert blocked.reason == "margin"
    assert blocked.qty is None
    assert blocked.leverage is None


def test_direct_guard_uses_snapshot_correlation() -> None:
    """Omitting ``returns`` must not drop the snapshot group."""
    market = _moving_market()
    held = _position(symbol="DOGEUSDT", side="short", qty=1, entry=100, stop=110, stop_risk_usdt=15)
    account = _account(wallet_usdt=1000, available_usdt=1000, risk_pct=3, positions=(held,))
    settings = patched_settings(CORR_GROUP_RISK_CAP_PCT=2, MUTEX_GROUP=("ETHUSDT",))
    via_market = analyze_market(market, account=account, settings=settings, now_ms=AS_OF)
    direct = apply_risk_guard(market, via_market.symbols, settings, account, now_ms=AS_OF)
    row = _xrp(direct)
    priced = _xrp(via_market)
    assert row.admitted is True
    assert row.risk_usdt is not None and priced.risk_usdt is not None
    assert row.risk_usdt == pytest.approx(priced.risk_usdt)
    assert row.risk_usdt < 10
    assert any({"DOGEUSDT", "XRPUSDT"} <= set(group.symbols) for group in direct.portfolio.groups)

    stamped = returns_from_snapshot(market, settings)
    same_values = tuple(value for _stamp, value in stamped["DOGEUSDT"])
    partial = apply_risk_guard(
        market,
        via_market.symbols,
        settings,
        account,
        returns={"DOGEUSDT": same_values},
        now_ms=AS_OF,
    )
    wrong_tf = apply_risk_guard(
        market,
        via_market.symbols,
        settings,
        account,
        returns={"DOGEUSDT": ReturnSeries("4h", stamped["DOGEUSDT"])},
        now_ms=AS_OF,
    )
    uncovered = apply_risk_guard(
        market,
        via_market.symbols,
        settings,
        account,
        returns={"DOGEUSDT": ReturnSeries("1h", ((1, 0.1), (2, -0.2), (3, 0.3), (4, 0.1)))},
        now_ms=AS_OF,
    )
    covering = apply_risk_guard(
        market,
        via_market.symbols,
        settings,
        account,
        returns={"DOGEUSDT": ReturnSeries("1h", stamped["DOGEUSDT"])},
        now_ms=AS_OF,
    )
    for guarded in (partial, wrong_tf, uncovered, covering):
        guarded_row = _xrp(guarded)
        assert guarded_row.admitted is True
        assert guarded_row.risk_usdt is not None and guarded_row.risk_usdt < 10
        assert any({"DOGEUSDT", "XRPUSDT"} <= set(group.symbols) for group in guarded.portfolio.groups)
    with pytest.raises(TypeError, match="returns_type"):
        apply_risk_guard(
            market,
            via_market.symbols,
            settings,
            account,
            returns=["nope"],  # type: ignore[arg-type]
            now_ms=AS_OF,
        )


def test_correlation_group_sums_repeated_exposure_rows() -> None:
    first = _pending(
        symbol="DOGEUSDT",
        side="long",
        qty=1,
        entry=100,
        stop=90,
        stop_covered=True,
        stop_risk_usdt=15,
        reserved_margin_usdt=1,
    )
    second = _pending(
        symbol="DOGEUSDT",
        side="long",
        qty=1,
        entry=100,
        stop=90,
        stop_covered=True,
        stop_risk_usdt=20,
        reserved_margin_usdt=1,
    )
    repeated = build_portfolio(
        _account(wallet_usdt=1000, available_usdt=1000, pending_orders=(first, second)),
        SETTINGS,
        returns=_RETURNS,
        risk_pct=1,
    )
    assert repeated.open_risk_usdt == pytest.approx(35)
    assert _group_risk(repeated.groups, "DOGEUSDT") == pytest.approx(35)
    doge = next(group for group in repeated.groups if "DOGEUSDT" in group.symbols)
    assert doge.risk_pct == pytest.approx(3.5)

    held = _position(symbol="DOGEUSDT", side="short", qty=1, entry=100, stop=110, stop_risk_usdt=15)
    pending = _pending(
        symbol="DOGEUSDT",
        side="short",
        qty=1,
        entry=100,
        stop=110,
        stop_covered=True,
        stop_risk_usdt=20,
        reserved_margin_usdt=1,
    )
    mixed = build_portfolio(
        _account(wallet_usdt=1000, positions=(held,), pending_orders=(pending,)),
        SETTINGS,
        returns=_RETURNS,
        risk_pct=1,
    )
    assert mixed.open_risk_usdt == pytest.approx(35)
    assert _group_risk(mixed.groups, "DOGEUSDT") == pytest.approx(35)

    blank = _pending(symbol="DOGEUSDT", side="long", stop=None, stop_covered=False, reserved_margin_usdt=1)
    kept = build_portfolio(
        _account(wallet_usdt=1000, pending_orders=(first, blank)),
        SETTINGS,
        returns=_RETURNS,
        risk_pct=1,
    )
    assert _group_risk(kept.groups, "DOGEUSDT") == pytest.approx(15)
