"""Bundle verdicts B1–B16 against the Trader fixtures."""

from __future__ import annotations

import copy
import json

import pytest
from tests.review.support import cards_by_id, model_raw, reviewer_settings

from jarvise_review.bundle import (
    H4_MS,
    build_review_bundle,
    close_is_stale,
    gate_params,
    in_mid_range,
    range_position_pct,
)
from jarvise_review.message import PASS_LINE_EN, PASS_LINE_TH, format_owner_message
from jarvise_review.verdict import _number, decide_output, parse_model_verdict

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

CARDS = cards_by_id("cards.json")
PROBES = cards_by_id("cards_probes.json")
PRIMARY = "gpt-6.2-sol"
FALLBACK = "gpt-6.1-sol"


def _bundle(card: dict[str, object], **settings: str):
    loaded = reviewer_settings(**settings) if settings else reviewer_settings()
    return build_review_bundle(card, loaded)


def test_b1_reject_cards_name_every_failing_rule() -> None:
    for card_id in ("R1", "R2", "R3", "R4"):
        card = CARDS[card_id]
        built = _bundle(card)
        assert built["verdict"] == "reject"
        assert built["failing"] == card["expected_failing"]
        assert built["failing"], card_id


def test_b2_pass_cards() -> None:
    for card_id in ("P1", "P2"):
        built = _bundle(CARDS[card_id])
        assert built["verdict"] == "pass"
        assert built["failing"] == []


def test_b3_missing_snapshot_is_cannot_assess() -> None:
    built = _bundle(CARDS["M1"])
    assert built["verdict"] == "cannot_assess"
    assert built["verdict"] != "pass"
    assert built["failing"] == []
    assert any("account_snapshot" in item for item in built["missing"])


def test_b4_every_verdict_message_shows_adx_di_gap_r_btc() -> None:
    samples = (
        (_bundle(CARDS["R1"]), "reject", False),
        (_bundle(CARDS["P1"]), "pass", False),
        (_bundle(CARDS["M1"]), "cannot_assess", False),
    )
    for bundle, verdict, fallback in samples:
        text = format_owner_message(bundle, verdict, fallback_used=fallback, cross_check=False)
        for label in ("adx=", "di_gap=", "r=", "btc="):
            assert label in text


def test_b5_disabling_one_rule_flips_each_probe_to_pass() -> None:
    assert len(PROBES) == 9
    for card in PROBES.values():
        built = _bundle(card)
        check_id = card["mutation"]["disable_check"]
        assert built["verdict"] == "reject"
        assert built["failing"] == [check_id]
        flipped = build_review_bundle(card, reviewer_settings(), disable=(check_id,))
        assert flipped["verdict"] == "pass"
        assert check_id not in flipped["failing"]
        assert flipped["failing"] == []


def test_b6_invalid_timeout_and_error_end_as_cannot_assess() -> None:
    bundle = _bundle(CARDS["P1"])
    invalid = decide_output(
        bundle,
        raw="not json",
        model=PRIMARY,
        fallback=False,
        error=None,
        primary_model=PRIMARY,
        fallback_model=FALLBACK,
        retry_count=0,
        terminal=True,
    )
    assert invalid["action"] == "retry"
    assert invalid["retry_with"] == FALLBACK
    terminal = decide_output(
        bundle,
        raw="{broken",
        model=FALLBACK,
        fallback=True,
        error=None,
        primary_model=PRIMARY,
        fallback_model=FALLBACK,
        retry_count=1,
    )
    assert terminal["verdict"] == "cannot_assess"
    for reason in ("timeout", "error", "hermes_down"):
        failed = decide_output(
            bundle,
            raw=model_raw(bundle),
            model=FALLBACK,
            fallback=True,
            error=reason,
            primary_model=PRIMARY,
            fallback_model=FALLBACK,
            retry_count=1,
        )
        assert failed["verdict"] == "cannot_assess"
        assert failed["send"] is False


def test_b7_model_pass_on_a_reject_bundle_is_flagged() -> None:
    bundle = _bundle(CARDS["R1"])
    assert bundle["verdict"] == "reject"
    flagged = decide_output(
        bundle,
        raw=model_raw(bundle, "pass"),
        model=PRIMARY,
        fallback=False,
        error=None,
        primary_model=PRIMARY,
        fallback_model=FALLBACK,
        retry_count=0,
    )
    assert flagged["verdict"] == "cannot_assess"
    assert flagged["cross_check"] is True
    agreed = decide_output(
        bundle,
        raw=model_raw(bundle, "reject"),
        model=PRIMARY,
        fallback=False,
        error=None,
        primary_model=PRIMARY,
        fallback_model=FALLBACK,
        retry_count=0,
    )
    assert agreed["verdict"] == "reject"
    assert agreed["cross_check"] is False


def test_b8_same_card_builds_the_same_bundle() -> None:
    first = _bundle(CARDS["P2"])
    second = _bundle(CARDS["P2"])
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_b9_adx_min_setting_changes_the_verdict() -> None:
    probe = PROBES["X_adx_min"]
    blocked = _bundle(probe)
    assert blocked["failing"] == ["adx_min"]
    opened = _bundle(probe, REVIEWER_ADX_MIN="0")
    assert "adx_min" not in opened["failing"]
    assert opened["verdict"] == "pass"
    hardened = _bundle(CARDS["P1"], REVIEWER_ADX_MIN="99")
    assert "adx_min" in hardened["failing"]
    assert hardened["verdict"] == "reject"


def test_b10_defaults_atr_swing_source_and_unreadable_majors() -> None:
    params = gate_params(reviewer_settings())
    assert params["atr_period"] == 14
    assert params["adx_period"] == 14
    assert params["range_source"] == "swing_4h"
    assert _bundle(CARDS["M1"])["verdict"] == "cannot_assess"

    class ClosedSource:
        def __getitem__(self, key: str) -> object:
            if key == "REVIEWER_RANGE_SOURCE":
                return "close"
            return reviewer_settings()[key]

    mutated = build_review_bundle(CARDS["P1"], ClosedSource())  # type: ignore[arg-type]
    assert mutated["verdict"] == "cannot_assess"
    assert "range_source" in mutated["missing"]


def test_b11_adx_delta_boundaries_follow_min_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(rows: list[list[float]], n: int = 14, delta: float = 0.0):
        del n
        adx: list[float | None] = [30.0] * len(rows)
        adx[-1] = 30.0
        adx[-4] = 30.0 - delta
        return adx, [20.0] * len(rows), [0.0] * len(rows)

    def install(delta: float) -> None:
        monkeypatch.setattr(
            "jarvise_review.bundle.wilder_adx",
            lambda rows, n=14, delta=delta: fake(rows, n, delta),
        )

    card = CARDS["P1"]
    install(0.1)
    flat = _bundle(card)
    assert "adx_rising" in flat["failing"]
    install(1.0)
    rising = _bundle(card)
    assert "adx_rising" not in rising["failing"]
    install(0.1)
    mutated = _bundle(card, REVIEWER_ADX_RISING_MIN_DELTA="0")
    assert "adx_rising" not in mutated["failing"]


def test_b12_numbers_include_delta_and_range_position() -> None:
    for card_id in ("R1", "R4", "P1", "P2"):
        numbers = _bundle(CARDS[card_id])["numbers"]
        assert "adx_delta3" in numbers
        assert "range_pos" in numbers
        assert isinstance(numbers["range_pos"], float)
    r4 = _bundle(CARDS["R4"])
    assert 33.0 <= r4["numbers"]["range_pos"] <= 67.0
    assert "not_mid_range" in r4["failing"]


def _edge_card(entry: float) -> dict[str, object]:
    start = 10_000_000_000
    bars_4h: list[list[float]] = []
    for index in range(12):
        bars_4h.append([start + index * H4_MS, 145.0, 150.0, 140.0, 145.0, 1.0])
    bars_4h[4][3] = 0.0
    bars_4h[7][2] = 10_000.0
    as_of = bars_4h[-1][0] + H4_MS
    step = 3_600_000
    bars_1h = [[as_of - step * (12 - index), 145.0, 150.0, 140.0, 145.0, 1.0] for index in range(12)]
    return {
        "symbol": "LINKUSDT",
        "side": "long",
        "entry": entry,
        "stop": entry - 100.0,
        "tp": entry + 500.0,
        "as_of_ms": as_of,
        "klines": {
            "symbol_4h": bars_4h,
            "symbol_1h": bars_1h,
            "btc_4h": bars_4h,
            "btc_1h": bars_1h,
        },
        "account_snapshot": None,
    }


def test_b13_mid_range_percent_edges_are_inclusive() -> None:
    settings = dict(
        REVIEWER_MIN_BARS_4H="8",
        REVIEWER_MIN_BARS_1H="8",
        REVIEWER_ADX_PERIOD="2",
        REVIEWER_ATR_PERIOD="2",
        REVIEWER_ADX_RISING_BARS="1",
        REVIEWER_LOCAL_RANGE_BARS="4",
        REVIEWER_BTC_PRESS_LOOKBACK_1H="1",
    )
    seen: dict[float, bool] = {}
    for entry, percent in ((3299.0, 32.99), (3300.0, 33.0), (6700.0, 67.0), (6701.0, 67.01)):
        built = _bundle(_edge_card(entry), **settings)
        assert built["verdict"] != "cannot_assess"
        assert built["numbers"]["range_pos"] == pytest.approx(percent)
        seen[percent] = "not_mid_range" in built["failing"]
    assert seen[32.99] is False
    assert seen[33.0] is True
    assert seen[67.0] is True
    assert seen[67.01] is False
    # A strict (exclusive) band would let both edges through. This test fails if the code does that.
    assert (33.0 < 33.0 < 67.0) is False
    assert seen[33.0] is True


def test_range_pos_one_ten_two_ten_one_forty_three_is_inside() -> None:
    """Binary float of these prices is just under 33. The rounded percent is inside."""
    position = range_position_pct(1.43, 1.10, 2.10, 6)
    assert position is not None
    assert str(position) == "33.000000"
    assert in_mid_range(position, 33.0, 67.0) is True
    raw = 100.0 * (1.43 - 1.10) / (2.10 - 1.10)
    assert raw < 33.0


def test_max_chase_follows_the_setting_and_fixtures_stay_clear() -> None:
    passed = _bundle(CARDS["P1"])
    assert passed["computed"]["chase_r"] == 0.0
    assert "max_chase" not in passed["failing"]
    card = copy.deepcopy(CARDS["P1"])
    last = list(card["klines"]["symbol_4h"][-1])
    risk = float(card["entry"]) - float(card["stop"])
    last[4] = float(card["entry"]) + risk * 0.6
    card["klines"]["symbol_4h"][-1] = last
    over = _bundle(card)
    assert "max_chase" in over["failing"]
    room = _bundle(card, REVIEWER_MAX_CHASE_R="1")
    assert "max_chase" not in room["failing"]


def test_b14_full_failing_set_and_reported_must_fail() -> None:
    for card in CARDS.values():
        built = _bundle(card)
        assert built["failing"] == card["expected_failing"]
        must = card.get("must_fail_user_reported", [])
        assert set(must) <= set(built["failing"])


def _shift_hour(card: dict[str, object], delta_ms: int) -> dict[str, object]:
    moved = copy.deepcopy(card)
    klines = moved["klines"]
    assert isinstance(klines, dict)
    for key in ("symbol_1h", "btc_1h"):
        klines[key][-1][0] += delta_ms
    return moved


def test_b15_staleness_is_measured_from_close_time() -> None:
    card = CARDS["P2"]
    fresh = _bundle(card)
    assert fresh["verdict"] == "pass"
    last_open = card["klines"]["symbol_4h"][-1][0]
    # Open-time staleness would reject this pass: the bar opened a full 4h earlier.
    assert card["as_of_ms"] - last_open >= H4_MS
    close_time = last_open + H4_MS
    assert close_is_stale(close_time + H4_MS - 1, close_time, H4_MS, 1) is False
    assert close_is_stale(close_time + H4_MS, close_time, H4_MS, 1) is True

    just_under = _shift_hour(card, H4_MS - 1)
    just_under["as_of_ms"] = card["as_of_ms"] + H4_MS - 1
    assert _bundle(just_under)["verdict"] == "pass"

    on_the_line = copy.deepcopy(card)
    on_the_line["as_of_ms"] = card["as_of_ms"] + H4_MS
    stale = _bundle(on_the_line)
    assert stale["verdict"] == "cannot_assess"
    assert any("stale" in item for item in stale["missing"])

    held_open = _shift_hour(card, H4_MS)
    held_open["as_of_ms"] = card["as_of_ms"] + H4_MS
    assert _bundle(held_open, REVIEWER_MAX_STALE_BARS="1")["verdict"] == "cannot_assess"
    forgiven = _bundle(held_open, REVIEWER_MAX_STALE_BARS="2")
    assert forgiven["verdict"] != "cannot_assess"


def test_b16_pass_message_contains_the_disclaimer() -> None:
    text = format_owner_message(
        _bundle(CARDS["P1"]),
        "pass",
        fallback_used=False,
        cross_check=False,
    )
    assert PASS_LINE_TH in text
    assert PASS_LINE_EN in text


def test_verdict_rejects_a_list_and_non_finite_numbers() -> None:
    assert parse_model_verdict('{"verdict": ["pass"], "reasons": [], "numbers": {}}') is None
    flagged = (
        '{"verdict":"pass","reasons":["checked"],"numbers":'
        '{"adx":true,"adx_delta3":0,"di_gap":0,"range_pos":0,"r":0,"btc":null}}'
    )
    assert parse_model_verdict(flagged) is None
    assert _number(float("nan")) is False
    assert _number(float("inf")) is False
    assert _number(True) is False
    assert _number(1) is True
