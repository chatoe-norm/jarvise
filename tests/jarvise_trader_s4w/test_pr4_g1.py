"""G1: a 1h trend drives reduce only when that regime is usable. O2 is in fix2."""

from __future__ import annotations

from dataclasses import replace

from tests.jarvise_trader_s3.builders import AS_OF, short_market
from tests.jarvise_trader_s3.test_branches import SETTINGS, _account, _position

from jarvise_trader.analytics import analyze_market
from jarvise_trader.regime import TimeframeRegime
from jarvise_trader.risk_guard import SymbolView, apply_risk_guard


def _book():
    held = _position(mark=100, stop_covered=True, stop=110)
    return _account(positions=(held,))


def _with_1h(one: TimeframeRegime, *, four_high_vol: bool = False) -> tuple[object, SymbolView]:
    market = short_market("XRPUSDT")
    preview = analyze_market(market, account=_account(), now_ms=AS_OF)
    view = preview.symbols[0]
    regimes: list[TimeframeRegime] = []
    for item in view.regimes:
        if item.interval == "4h" and four_high_vol:
            regimes.append(replace(item, high_vol=True))
        elif item.interval == "1h":
            regimes.append(one)
        else:
            regimes.append(item)
    return market, replace(view, regimes=tuple(regimes))


def _opposing_1h(**flags: bool) -> TimeframeRegime:
    market = short_market("XRPUSDT")
    preview = analyze_market(market, account=_account(), now_ms=AS_OF)
    one = next(item for item in preview.symbols[0].regimes if item.interval == "1h")
    usable = not any(flags.values())
    return replace(
        one,
        direction="TREND_UP",
        label="TREND_UP",
        tradable=usable,
        incomplete=flags.get("incomplete", False),
        stale=flags.get("stale", False),
        mixed=flags.get("mixed", False),
    )


def _actions(one: TimeframeRegime, *, four_high_vol: bool = False):
    market, view = _with_1h(one, four_high_vol=four_high_vol)
    result = apply_risk_guard(market, (view,), SETTINGS, _book(), now_ms=AS_OF)
    return result


def test_usable_opposing_1h_still_reduces() -> None:
    result = _actions(_opposing_1h())
    assert [item.action for item in result.management] == ["reduce"]


def test_unusable_1h_cannot_create_reduce() -> None:
    """Stale, incomplete, and mixed 1h suppress the flip. They add no new action."""
    for flags in ({"stale": True}, {"incomplete": True}, {"mixed": True}):
        result = _actions(_opposing_1h(**flags))
        assert [item.action for item in result.management] == ["hold"]


def test_unusable_1h_does_not_remove_a_4h_reduce() -> None:
    result = _actions(_opposing_1h(stale=True), four_high_vol=True)
    assert [item.action for item in result.management] == ["reduce"]


def test_stale_opposing_1h_does_not_tighten_a_profitable_short() -> None:
    """Short 100, stop 110, mark 90 is 1R in favor. A stale opposing 1h stays hold."""
    market, view = _with_1h(_opposing_1h(stale=True))
    held = _position(mark=90, stop=110, entry=100, side="short", stop_covered=True)
    result = apply_risk_guard(
        market,
        (view,),
        SETTINGS,
        _account(positions=(held,)),
        now_ms=AS_OF,
    )
    assert [item.action for item in result.management] == ["hold"]
