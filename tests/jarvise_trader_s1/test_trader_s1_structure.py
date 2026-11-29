"""N-bar swing confirmation and HH/HL/LH/LL labels."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest
from locked_defaults import clear_live_env

from jarvise_trader.structure import (
    MarketStructure,
    SwingPivot,
    describe_structure,
    market_structure,
    swing_pivots,
)


@pytest.fixture(autouse=True)
def strip_live_and_binance_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)


def test_swing_is_confirmed_only_after_the_right_window() -> None:
    assert swing_pivots([1, 5], [1, 1], 1) == []
    confirmed = swing_pivots([1, 5, 2], [1, 1, 1], 1)
    assert len(confirmed) == 1
    assert confirmed[0].kind == "high"
    assert confirmed[0].index == 1
    assert confirmed[0].confirmed_at == 2
    assert confirmed[0].price == 5.0
    extended = swing_pivots([1, 5, 2, 9], [1, 1, 1, 1], 1)
    assert extended[0].index == 1
    assert extended[0].confirmed_at == 2
    assert all(pivot.index != 3 for pivot in extended)
    peak = swing_pivots([1, 2, 5, 2, 1], [1, 1, 1, 1, 1], 2)
    assert [pivot.index for pivot in peak] == [2]
    assert peak[0].confirmed_at == 4
    assert swing_pivots([1, 2, 5, 2], [1, 1, 1, 1], 2) == []


def test_equal_highs_are_not_a_strict_swing() -> None:
    assert swing_pivots([1, 5, 5, 1], [1, 1, 1, 1], 1) == []
    assert swing_pivots([1, 1, 1, 1], [1, 0, 0, 1], 1) == []


def test_zero_price_and_wide_bar() -> None:
    lows = swing_pivots([1, 1, 1], [1, 0, 1], 1)
    assert len(lows) == 1
    assert lows[0].kind == "low"
    assert lows[0].price == 0.0
    assert lows[0].confirmed_at == lows[0].index + 1
    both = swing_pivots([3, 5, 3], [2, 0, 2], 1)
    assert {pivot.kind for pivot in both} == {"high", "low"}
    assert all(pivot.index == 1 and pivot.confirmed_at == 2 for pivot in both)


def test_invalid_prices_and_window_errors() -> None:
    assert swing_pivots([], [], 1) == []
    assert swing_pivots([-1, 2, -1], [0, 0, 0], 1) == []
    assert swing_pivots([1.0, float("nan"), 1.0], [1.0, 1.0, 1.0], 1) == []
    assert swing_pivots([1.0, float("inf"), 1.0], [1.0, 1.0, 1.0], 1) == []
    assert swing_pivots([True, 2, 1], [1, 1, 1], 1) == []
    assert swing_pivots([1, 2, 1], [2, 3, 2], 1) == []
    assert swing_pivots([1, 2, 3], [1, 1, 1], 3) == []
    with pytest.raises(ValueError):
        swing_pivots([1, 2], [1], 1)
    with pytest.raises(TypeError):
        swing_pivots([1, 5, 2], [1, 1, 1], True)
    with pytest.raises(ValueError):
        swing_pivots([1, 5, 2], [1, 1, 1], 0)


def test_oversized_integer_prices_yield_no_pivots() -> None:
    huge = 10**400
    assert swing_pivots([1, huge, 1], [1, 1, 1], 1) == []
    assert swing_pivots([1, 2, 1], [1, huge, 1], 1) == []
    labeled = market_structure([1, huge, 1], [1, 1, 1], 1)
    assert labeled.last_high is None
    assert labeled.previous_high is None
    assert labeled.last_low is None
    assert labeled.previous_low is None
    assert labeled.high_structure is None
    assert labeled.low_structure is None


def test_structure_labels() -> None:
    higher = market_structure([6, 8, 6, 9, 6], [5, 2, 4, 1, 3], 1)
    assert isinstance(higher, MarketStructure)
    assert higher.high_structure == "HH"
    assert higher.low_structure == "LL"
    assert higher.last_high is not None and higher.previous_high is not None
    assert higher.last_high.price == 9
    assert higher.previous_high.price == 8
    assert higher.last_low is not None and higher.previous_low is not None
    assert higher.last_low.price == 1
    assert higher.previous_low.price == 2
    lower = market_structure([6, 9, 6, 7, 6], [4, 1, 3, 2, 4], 1)
    assert lower.high_structure == "LH"
    assert lower.low_structure == "HL"


def test_describe_sorts_and_leaves_equals_unlabeled() -> None:
    later = SwingPivot("high", 3, 4, 5)
    earlier = SwingPivot("high", 1, 2, 5)
    labeled = describe_structure([later, earlier])
    assert labeled.high_structure is None
    assert labeled.last_high == later
    assert labeled.previous_high == earlier
    assert labeled.last_low is None
    assert labeled.low_structure is None
    one = describe_structure([SwingPivot("low", 1, 2, 1)])
    assert one.low_structure is None
    assert one.last_low is not None
    assert one.previous_low is None
    assert one.last_high is None
    empty = describe_structure([])
    assert empty.last_high is None
    assert empty.previous_high is None
    assert empty.high_structure is None
    assert empty.low_structure is None
    broken = market_structure([1, 2], [2, 1], 1)
    assert broken.last_high is None
    assert broken.high_structure is None


def test_swing_pivot_rejects_bad_fields() -> None:
    good = SwingPivot("high", 1, 2, 5)
    assert good.price == 5.0
    assert isinstance(good.price, float)
    with pytest.raises(FrozenInstanceError):
        good.price = 1.0  # type: ignore[misc]
    with pytest.raises(ValueError, match="kind"):
        SwingPivot("mid", 1, 2, 5)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="index"):
        SwingPivot("high", True, 1, 5)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="confirmed_at"):
        SwingPivot("high", 1, 1.5, 5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="confirmed_at"):
        SwingPivot("high", 2, 1, 5)
    with pytest.raises(TypeError, match="price"):
        SwingPivot("high", 1, 1, "5")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite"):
        SwingPivot("high", 1, 1, float("nan"))
    with pytest.raises(ValueError, match="finite"):
        SwingPivot("low", 1, 1, float("inf"))
