"""Hand-checked EMA, Wilder ATR, and Wilder ADX fixtures."""

from __future__ import annotations

import math
import sys

import pytest
from locked_defaults import clear_live_env

from jarvise_trader.indicators import DirectionalMovement, adx, atr, ema


@pytest.fixture(autouse=True)
def strip_live_and_binance_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)


def _clean(values: list[float | None]) -> None:
    for value in values:
        assert value is None or math.isfinite(value)


def test_ema_hand_values_and_period_one() -> None:
    assert ema([2, 4, 6, 8, 10], 3) == [None, None, 4.0, 6.0, 8.0]
    period_two = ema([1, 3, 3], 2)
    assert period_two[0] is None
    assert period_two[1] == pytest.approx(2)
    assert period_two[2] == pytest.approx(8 / 3)
    assert ema([7, 8, 9], 1) == [7.0, 8.0, 9.0]
    assert ema([-4, -2], 2) == [None, -3.0]
    assert ema([0], 1) == [0.0]


def test_ema_edges() -> None:
    assert ema([], 1) == []
    assert ema([1, 2], 3) == [None, None]
    assert ema([1.0, float("nan")], 1) == [None, None]
    assert ema([1.0, float("inf")], 1) == [None, None]
    assert ema([1.0, float("-inf")], 1) == [None, None]
    assert ema([True], 1) == [None]
    assert ema(["1"], 1) == [None]
    original = [1, 2, 3]
    assert ema(original, 2) == [None, 1.5, 2.5]
    assert original == [1, 2, 3]
    with pytest.raises(TypeError):
        ema([1, 2, 3], True)
    with pytest.raises(TypeError):
        ema([1, 2, 3], 1.5)
    with pytest.raises(ValueError):
        ema([1, 2, 3], 0)


def test_atr_hand_values() -> None:
    got = atr([10, 13, 13], [8, 8, 12], [9, 12, 13], 1)
    assert got[0] is None
    assert got[1] == pytest.approx(5)
    assert got[2] == pytest.approx(1)
    seeded = atr([10, 12, 11, 13, 12, 15], [8, 9, 8, 9, 10, 11], [9, 11, 10, 12, 11, 14], 3)
    assert seeded[:3] == [None, None, None]
    assert seeded[3] == pytest.approx(10 / 3)
    assert seeded[4] == pytest.approx(26 / 9)
    assert seeded[5] == pytest.approx(88 / 27)
    _clean(seeded)


def test_atr_edges() -> None:
    assert atr([], [], [], 1) == []
    assert atr([1], [1], [1], 1) == [None]
    assert atr([1, 2], [1, 1], [1, 1], 14) == [None, None]
    assert atr([0, 0], [0, 0], [0, 0], 1) == [None, 0.0]
    assert atr([-1, 1], [0, 0], [0, 0], 1) == [None, None]
    assert atr([1, 1], [2, 2], [1, 1], 1) == [None, None]
    assert atr([1, 2], [0, 0], [-1, -1], 1) == [None, None]
    assert atr(["a", "b"], [1, 1], [1, 1], 1) == [None, None]
    assert atr([1.0, float("nan")], [1.0, 1.0], [1.0, 1.0], 1) == [None, None]
    assert atr([1.0, float("inf")], [1.0, 1.0], [1.0, 1.0], 1) == [None, None]
    assert atr([True, 1], [1, 1], [1, 1], 1) == [None, None]
    with pytest.raises(ValueError):
        atr([1, 2], [1], [1, 1], 1)
    with pytest.raises(TypeError):
        atr([1], [1], [1], False)
    with pytest.raises(ValueError):
        atr([1], [1], [1], 0)


def test_adx_period_three_hand_values() -> None:
    high = [10, 12, 11, 13, 12, 15]
    low = [8, 9, 8, 9, 10, 11]
    close = [9, 11, 10, 12, 11, 14]
    got = adx(high, low, close, 3)
    assert isinstance(got, DirectionalMovement)
    assert got.plus_di[:3] == [None, None, None]
    assert got.minus_di[:3] == [None, None, None]
    assert got.dx[:3] == [None, None, None]
    assert got.adx[:5] == [None, None, None, None, None]
    assert got.plus_di[3] == pytest.approx(40)
    assert got.minus_di[3] == pytest.approx(10)
    assert got.dx[3] == pytest.approx(60)
    assert got.dx[4] == pytest.approx(60)
    assert got.dx[5] == pytest.approx(3900 / 47)
    assert got.adx[5] == pytest.approx(3180 / 47)
    _clean(got.plus_di)
    _clean(got.minus_di)
    _clean(got.dx)
    _clean(got.adx)


def test_adx_period_one_exact_and_equal_moves() -> None:
    rising = adx([10, 13], [8, 8], [9, 12], 1)
    assert rising.plus_di[0] is None and rising.adx[0] is None
    assert rising.plus_di[1] == pytest.approx(60)
    assert rising.minus_di[1] == pytest.approx(0)
    assert rising.dx[1] == pytest.approx(100)
    assert rising.adx[1] == pytest.approx(100)
    equal = adx([10, 11], [8, 7], [9, 10], 1)
    assert equal.plus_di[1] == pytest.approx(0)
    assert equal.minus_di[1] == pytest.approx(0)
    assert equal.dx[1] == pytest.approx(0)
    assert equal.adx[1] == pytest.approx(0)


def test_adx_zero_true_range_stays_undefined() -> None:
    flat = adx([1, 1, 1], [1, 1, 1], [1, 1, 1], 1)
    assert flat.plus_di == [None, None, None]
    assert flat.minus_di == [None, None, None]
    assert flat.dx == [None, None, None]
    assert flat.adx == [None, None, None]


def test_adx_trend_direction_after_warmup() -> None:
    def bars(step: int) -> tuple[list[int], list[int], list[int]]:
        high: list[int] = []
        low: list[int] = []
        close: list[int] = []
        for index in range(40):
            base = 100 + step * index
            high.append(base + 2)
            low.append(base)
            close.append(base + 1)
        return high, low, close

    up = adx(*bars(1), 14)
    defined = [value for value in up.adx if value is not None]
    assert defined
    assert defined[0] > 20
    assert defined[-1] >= defined[0]
    assert up.plus_di[-1] is not None and up.minus_di[-1] is not None
    assert up.plus_di[-1] > up.minus_di[-1]
    down = adx(*bars(-1), 14)
    assert down.plus_di[-1] is not None and down.minus_di[-1] is not None
    assert down.minus_di[-1] > down.plus_di[-1]


def test_overflow_results_are_none() -> None:
    assert ema([1e308, 1e308, 1e308], 2) == [None, None, None]
    huge = sys.float_info.max
    half = huge / 2
    poisoned = ema([-half, -half, huge, 1.0], 2)
    assert poisoned[0] is None
    assert poisoned[1] == -half
    assert poisoned[2] is None
    assert poisoned[3] is None
    seeded = atr([0, huge, huge, 1], [0, 0, 0, 0], [0, huge, huge, 1], 2)
    assert seeded == [None, None, None, None]
    updated = atr(
        [0, half, half, huge, 1],
        [0, 0, 0, 0, 0],
        [0, half, half, huge, 1],
        2,
    )
    assert updated[:3] == [None, None, pytest.approx(half)]
    assert updated[3] is None
    assert updated[4] is None
    movement = adx([0, huge, huge], [0, 0, 0], [0, huge, huge], 2)
    assert movement.plus_di == [None, None, None]
    assert movement.minus_di == [None, None, None]
    assert movement.dx == [None, None, None]
    assert movement.adx == [None, None, None]
    _clean(poisoned)
    _clean(seeded)
    _clean(updated)
    _clean(movement.plus_di)
    _clean(movement.minus_di)
    _clean(movement.dx)
    _clean(movement.adx)
    finite = adx([0, half], [0, 0], [0, half], 1)
    assert finite.plus_di[1] == pytest.approx(100)
    assert finite.minus_di[1] == pytest.approx(0)
    assert finite.dx[1] == pytest.approx(100)
    assert finite.adx[1] == pytest.approx(100)
    _clean(finite.plus_di)
    _clean(finite.minus_di)
    _clean(finite.dx)
    _clean(finite.adx)


def test_oversized_integer_inputs_do_not_raise() -> None:
    huge = 10**400
    assert ema([huge], 1) == [None]
    assert ema([1, -huge], 1) == [None, None]
    assert atr([huge, 1], [1, 1], [1, 1], 1) == [None, None]
    assert atr([1, 1], [huge, 1], [1, 1], 1) == [None, None]
    assert atr([1, 1], [1, 1], [1, huge], 1) == [None, None]
    movement = adx([huge, 1], [1, 1], [1, 1], 1)
    assert movement.plus_di == [None, None]
    assert movement.minus_di == [None, None]
    assert movement.dx == [None, None]
    assert movement.adx == [None, None]
    low_side = adx([1, 1], [1, huge], [1, 1], 1)
    assert low_side.adx == [None, None]
    close_side = adx([1, 1], [1, 1], [huge, 1], 1)
    assert close_side.dx == [None, None]


def test_adx_edges() -> None:
    assert adx([], [], [], 1).plus_di == []
    blank = adx([1, 2], [1, 1], [1, 1])
    assert blank.adx == [None, None]
    assert adx([-1, 1, 1], [0, 0, 0], [0, 0, 0], 1).dx == [None, None, None]
    assert adx([1.0, float("nan")], [1.0, 1.0], [1.0, 1.0], 1).adx == [None, None]
    with pytest.raises(ValueError):
        adx([1, 2], [1], [1, 2], 1)
    with pytest.raises(TypeError):
        adx([1], [1], [1], True)
    with pytest.raises(ValueError):
        adx([1], [1], [1], -1)
