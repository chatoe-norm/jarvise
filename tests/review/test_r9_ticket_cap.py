"""Round 9 (r8 MED 3): the ticket's token cap is the run's 3-call envelope."""

from __future__ import annotations

from typing import Any

import pytest
from tests.review.support import enabled_settings
from tests.review.test_run_cap import _review

from jarvise_intel.hermes_profile import worst_case_run_tokens, worst_case_run_usd
from jarvise_intel.review_settings import MAX_REVIEW_BODY_BYTES
from jarvise_review.spend import run_token_cap

PRIMARY = "gpt-6.2-sol"
FALLBACK = "gpt-6.1-sol"


def test_r9_the_cap_is_the_envelope_for_both_models() -> None:
    settings = enabled_settings()
    inp, out = worst_case_run_tokens(MAX_REVIEW_BODY_BYTES)
    # input 3 * (32,768 + 16,384) + 3 * 11,700 resent; output 3 * 11,700.
    assert (inp, out) == (182_556, 35_100)
    assert run_token_cap(PRIMARY, 1.0, settings) == inp + out == 217_656
    assert run_token_cap(FALLBACK, 1.0, settings) == 217_656
    # Above the r8 cap (66,666) and the r8 3-call envelope at 12,627 (210,591).
    assert run_token_cap(PRIMARY, 1.0, settings) > 210_591


def test_r9_a_price_whose_worst_case_passes_the_cap_has_no_ticket() -> None:
    settings = enabled_settings(REVIEWER_PRICE_GPT62_OUTPUT_PER_MTOK_USD="16")
    assert worst_case_run_usd(MAX_REVIEW_BODY_BYTES, 2.5, 16.0) > 1.0
    assert run_token_cap(PRIMARY, 1.0, settings) is None


@pytest.mark.parametrize(
    "usage",
    [
        # Codex's r8 mock: a valid 2-call answer the 66,666 cap dropped.
        {"input_tokens": 80_000, "output_tokens": 12_627},
        # The whole envelope.
        {"input_tokens": 182_556, "output_tokens": 35_100},
    ],
)
def test_r9_an_answer_inside_the_envelope_is_delivered(usage: dict[str, int]) -> None:
    posts: list[dict[str, Any]] = []
    body = _review(usage, run_token_cap(PRIMARY, 1.0, enabled_settings()) or 0, posts)
    assert body.get("error") is None
    assert body["raw"] is not None


def test_r9_one_token_past_the_envelope_is_cost_cap() -> None:
    posts: list[dict[str, Any]] = []
    body = _review({"input_tokens": 182_557, "output_tokens": 35_100}, 217_656, posts)
    assert body["error"] == "cost_cap"
