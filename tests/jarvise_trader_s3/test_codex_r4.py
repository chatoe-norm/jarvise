"""Codex r4 regression: cross initial margin stays inside the wallet cap."""

from __future__ import annotations

import pytest
from tests.jarvise_trader_s3.builders import AS_OF, short_market
from tests.jarvise_trader_s3.test_branches import SETTINGS, _account, _position
from tests.jarvise_trader_s3.test_codex_r2 import _pending, _xrp

from jarvise_trader.account import (
    AccountContext,
    AccountPosition,
    assess_account,
    committed_initial_margin,
    position_risk_usdt,
)
from jarvise_trader.analytics import analyze_market
from jarvise_trader.risk_guard import _remaining_margin
from jarvise_trader.size import size_position


def _btc_long(**overrides: object) -> AccountPosition:
    fields: dict[str, object] = {
        "symbol": "BTCUSDT",
        "side": "long",
        "qty": 20,
        "entry": 100,
        "stop": 99,
        "stop_covered": True,
        "leverage": 5,
        "margin_mode": "cross",
        "liquidation_price": 50,
        "mark": 100,
    }
    fields.update(overrides)
    return _position(**fields)


def _book(**overrides: object) -> AccountContext:
    fields: dict[str, object] = {
        "wallet_usdt": 1000,
        "available_usdt": 600,
        "risk_pct": 3,
    }
    fields.update(overrides)
    return _account(**fields)


def test_cross_position_margin_counts_against_the_wallet_cap() -> None:
    """Wallet 1000, available 600, cross BTC initial margin 400.

    The 50% ceiling leaves 100. Available stays 600 * 0.95. The XRP short
    that previously took about 370 of margin now stays inside the remaining
    100, so combined margin stays at or under 500.
    """
    held = _btc_long()
    assert committed_initial_margin(held) == pytest.approx(400)
    assert position_risk_usdt(held, fee_bps=6) == pytest.approx(22.388)
    account = _book(positions=(held,))
    assert assess_account(account, SETTINGS, AS_OF).sizeable is True
    room = _remaining_margin(account, SETTINGS)
    assert room == pytest.approx(100)
    assert room == pytest.approx(min(600 * 0.95, 1000 * 0.5 - 400))
    assert room != pytest.approx((600 - 400) * 0.95)

    # A cross position does not also reserve a supplied isolated figure.
    tagged = _btc_long(isolated_margin=1000)
    assert committed_initial_margin(tagged) == pytest.approx(400)
    assert _remaining_margin(_book(positions=(tagged,)), SETTINGS) == pytest.approx(100)

    wide = _account(
        wallet_usdt=10_000,
        available_usdt=200,
        positions=(
            _position(
                symbol="BTCUSDT",
                side="long",
                qty=5,
                entry=100,
                stop=90,
                leverage=5,
                margin_mode="cross",
                liquidation_price=50,
            ),
        ),
    )
    assert committed_initial_margin(wide.positions[0]) == pytest.approx(100)
    assert _remaining_margin(wide, SETTINGS) == pytest.approx(190)
    assert _remaining_margin(wide, SETTINGS) == pytest.approx(min(200 * 0.95, 10_000 * 0.5 - 100))

    result = analyze_market(short_market("XRPUSDT"), account=account, now_ms=AS_OF)
    assert result.portfolio.open_risk_usdt == pytest.approx(22.388)
    assert result.portfolio.over_ceiling is False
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
        _book(),
        SETTINGS,
        score=result.symbols[0].setup.score,
        now_ms=AS_OF,
    )
    assert solo.margin_usdt is not None and solo.margin_usdt > 300
    assert 400 + solo.margin_usdt > 500
    assert margin < 150


def test_pending_fill_into_cross_keeps_the_same_wallet_room() -> None:
    """A 400 pending reservation and the same filled cross margin both leave 100.

    Holding both, on one symbol or two, keeps both reservations. The room
    is the 500 ceiling minus 800, not the single-reservation room of 100.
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
    held = _btc_long()
    pending_room = _remaining_margin(_book(pending_orders=(pending,)), SETTINGS)
    filled_room = _remaining_margin(_book(positions=(held,)), SETTINGS)
    assert pending_room == pytest.approx(100)
    assert filled_room == pytest.approx(100)
    assert filled_room == pytest.approx(pending_room)

    other = _pending(
        symbol="ETHUSDT",
        side="long",
        qty=20,
        entry=100,
        stop=99,
        stop_covered=True,
        reserved_margin_usdt=400,
    )
    different = _book(positions=(held,), pending_orders=(other,))
    same = _book(positions=(held,), pending_orders=(pending,))
    combined = min(600 * 0.95, 1000 * 0.5 - 800)
    assert _remaining_margin(different, SETTINGS) == pytest.approx(combined)
    assert _remaining_margin(same, SETTINGS) == pytest.approx(combined)
    assert combined < 0
    blocked = analyze_market(short_market("XRPUSDT"), account=same, now_ms=AS_OF)
    row = _xrp(blocked)
    assert row.reason == "margin"
    assert row.qty is None
    assert row.leverage is None


def test_isolated_figure_is_conservative_and_unknown_margin_refuses() -> None:
    """Isolated uses the larger verified figure. Unknown initial margin refuses."""
    rich = _position(
        symbol="ETHUSDT",
        side="long",
        stop=90,
        margin_mode="isolated",
        isolated_margin=50,
        liquidation_price=50,
    )
    thin = _position(
        symbol="ETHUSDT",
        side="long",
        stop=90,
        margin_mode="isolated",
        isolated_margin=10,
        liquidation_price=50,
    )
    assert committed_initial_margin(rich) == pytest.approx(50)
    assert committed_initial_margin(thin) == pytest.approx(20)
    assert _remaining_margin(
        _account(wallet_usdt=1000, available_usdt=1000, positions=(rich,)),
        SETTINGS,
    ) == pytest.approx(min(950, 500 - 50))
    assert _remaining_margin(
        _account(wallet_usdt=1000, available_usdt=1000, positions=(thin,)),
        SETTINGS,
    ) == pytest.approx(min(950, 500 - 20))

    for changes in (
        {"leverage": None},
        {"margin_mode": None},
        {"margin_mode": "isolated", "isolated_margin": None},
    ):
        position = _position(**changes)
        assert committed_initial_margin(position) is None
        book = _account(positions=(position,))
        assert _remaining_margin(book, SETTINGS) == 0
        verdict = assess_account(book, SETTINGS, AS_OF)
        assert verdict.reason == "unknown_risk"
        assert verdict.sizeable is False

    huge = _position(qty=1e308, entry=1e308, leverage=1)
    assert committed_initial_margin(huge) is None
    huge_book = _account(positions=(huge,))
    assert assess_account(huge_book, SETTINGS, AS_OF).reason == "unknown_risk"
    assert _remaining_margin(huge_book, SETTINGS) == 0
    with pytest.raises(TypeError, match="position_type"):
        committed_initial_margin(object())  # type: ignore[arg-type]
