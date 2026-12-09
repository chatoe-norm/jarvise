"""Pure seed math. Amounts are Decimal; zero is allowed."""

from __future__ import annotations

import random
from decimal import ROUND_DOWN, Decimal

from jarvise_assist.partner_ledger import Refusal, plan_seed
from jarvise_assist.partner_reset import confirm_phrase, format_seed_amount

UNIT = Decimal("0.00000001")


def test_plan_seed_floor_zero_and_non_one_nav() -> None:
    even = plan_seed(amount=Decimal("100"), nav_seed=Decimal("2"))
    assert not isinstance(even, Refusal)
    assert even.units == Decimal("50")
    assert even.cost == Decimal("100")
    dust = plan_seed(amount=Decimal("1.234567891"), nav_seed=Decimal("1"))
    assert not isinstance(dust, Refusal)
    assert dust.units == Decimal("1.23456789")
    zero = plan_seed(amount=Decimal("0"), nav_seed=Decimal("1"))
    assert not isinstance(zero, Refusal)
    assert zero.units == Decimal("0")
    assert zero.cost == Decimal("0")


def test_plan_seed_refuses_bad_numbers() -> None:
    assert plan_seed(amount=Decimal("-1"), nav_seed=Decimal("1")).reason == "amount_negative"  # type: ignore[union-attr]
    assert plan_seed(amount=Decimal("1"), nav_seed=Decimal("0")).reason == "nav_not_positive"  # type: ignore[union-attr]
    assert plan_seed(amount=Decimal("NaN"), nav_seed=Decimal("1")).reason == "bad_amount"  # type: ignore[union-attr]
    assert plan_seed(amount=Decimal("1"), nav_seed=Decimal("Infinity")).reason == "bad_amount"  # type: ignore[union-attr]


def test_plan_seed_matches_floor_division() -> None:
    rng = random.Random(0)
    for _ in range(40):
        nav = Decimal(rng.randrange(1, 10_000)) / Decimal(100)
        amount = Decimal(rng.randrange(0, 10**10)) / Decimal(10**8)
        planned = plan_seed(amount=amount, nav_seed=nav)
        assert not isinstance(planned, Refusal)
        assert planned.units == (amount / nav).quantize(UNIT, rounding=ROUND_DOWN)
        assert planned.cost == amount
        assert planned.units * nav <= amount


def test_confirm_phrase_strips_zeros_and_counts_retires() -> None:
    assert format_seed_amount(Decimal("150.50")) == "150.5"
    assert format_seed_amount(Decimal("1000")) == "1000"
    assert confirm_phrase("fresh", Decimal("150.5"), 2) == "RESET PARTNER LEDGER fresh 150.5 RETIRE 2"
