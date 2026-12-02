"""G2: one helper gates ATR and passes tick sizes into both coverage paths."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from tests.jarvise_trader_s2b.test_account_snapshot import NOW, _position, _settings, _stop
from tests.jarvise_trader_s3.builders import AS_OF, short_market
from tests.jarvise_trader_s3.test_branches import _account
from tests.jarvise_trader_s4w.test_pr1_library import _folder, _save

from jarvise_trader.account_snapshot import load_and_assess
from jarvise_trader.analytics import analyze_market
from jarvise_trader.risk_guard import apply_risk_guard, gated_coverage_inputs

_TICK = Decimal("500")


def _fresh_view():
    market = short_market("BTCUSDT")
    preview = analyze_market(market, account=_account(), now_ms=AS_OF)
    view = preview.symbols[0]
    regimes = tuple(replace(item, atr=1.0) if item.interval == "1h" else item for item in view.regimes)
    return market, replace(view, regimes=regimes)


def _snapshot(tmp_path: Path) -> Path:
    folder = _folder(tmp_path, "gated")
    _save(
        folder,
        position_rows=[
            _position(
                markPrice="50000",
                liquidationPrice="40000",
                updateTime=NOW,
            )
        ],
        open_order_rows=[_stop(stopPrice="40400")],
    )
    return folder


def test_both_paths_share_the_tick_gated_label(tmp_path: Path) -> None:
    """A tick that fails the floor makes both paths thin. Without it both are covered."""
    market, view = _fresh_view()
    folder = _snapshot(tmp_path)
    settings = _settings()
    raw_ticks = {"BTCUSDT": _TICK}

    atrs, ticks = gated_coverage_inputs(market, (view,), settings, NOW, raw_ticks)
    assert atrs["BTCUSDT"] == 1.0
    assert ticks["BTCUSDT"] == _TICK
    use = load_and_assess(folder, settings, NOW, atrs, ticks)
    guard = apply_risk_guard(
        market,
        (view,),
        settings,
        use.load.context,
        now_ms=NOW,
        tick_size_by_symbol=raw_ticks,
    )
    note = next(item for item in guard.coverage if item.symbol == "BTCUSDT")
    assert use.coverage["BTCUSDT"] == note.label == "thin"
    assert guard.management
    assert guard.management[0].coverage == "thin"

    bare_atr, bare_ticks = gated_coverage_inputs(market, (view,), settings, NOW, None)
    assert bare_ticks == {}
    bare = load_and_assess(folder, settings, NOW, bare_atr, bare_ticks)
    bare_guard = apply_risk_guard(
        market,
        (view,),
        settings,
        bare.load.context,
        now_ms=NOW,
    )
    bare_note = next(item for item in bare_guard.coverage if item.symbol == "BTCUSDT")
    assert bare.coverage["BTCUSDT"] == bare_note.label == "covered"


def test_stale_market_withholds_atr_on_both_paths(tmp_path: Path) -> None:
    market, view = _fresh_view()
    folder = _snapshot(tmp_path)
    settings = _settings()
    later = AS_OF + 5 * 60_000 + 1
    atrs, ticks = gated_coverage_inputs(
        market,
        (view,),
        settings,
        later,
        {"BTCUSDT": _TICK},
    )
    assert atrs == {}
    assert ticks == {}
    use = load_and_assess(folder, settings, later, atrs, ticks)
    guard = apply_risk_guard(
        market,
        (view,),
        settings,
        use.load.context,
        now_ms=later,
        tick_size_by_symbol={"BTCUSDT": _TICK},
    )
    note = next(item for item in guard.coverage if item.symbol == "BTCUSDT")
    assert use.coverage["BTCUSDT"] == note.label == "thin"
    assert "BTCUSDT" not in atrs
