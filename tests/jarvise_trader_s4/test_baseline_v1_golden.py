"""Golden pin for coin-trend baseline v1.

Series rows are literal data in ``tests/fixtures/coin_trend_baseline_v1``.
``build_series`` is the recipe those rows were quantized from. Expected
verdicts were produced by one call to ``evaluate_cards`` and then checked
against the rule each case is named for.

Floats in a case file are ``round(value, 6)`` (half to even). The comparison
rounds the live verdict the same way. Codes, ``passed``, structure, slope,
symbol, side, and leverage are exact.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pytest
from tests.jarvise_trader_s1.locked_defaults import clear_live_env

from jarvise_trader.catalog import settings_catalog
from jarvise_trader.coin_trend_gates import (
    ADX_GRAY,
    ADX_SKIP,
    BAD_CARD,
    BAD_SIDE,
    DI_AGAINST,
    FOUR_H_MS,
    INSUFFICIENT,
    LONG_AT_RESISTANCE,
    MUTEX_MAJORS,
    MUTEX_OK,
    REPRICE_ALLOWED,
    REPRICE_KEEP,
    REPRICE_LEVERAGE_CAPPED,
    REPRICE_STOP_INVALID,
    SHORT_AT_SUPPORT,
    SR_BREAK_RETEST_OK,
    SR_OK,
    SR_UNAVAILABLE,
    STRUCTURE_AGAINST,
    STRUCTURE_MISSING,
    GateConfig,
    GateVerdict,
    OhlcBars,
    TrendCard,
    bar_limit,
    evaluate_cards,
    gate_config,
)
from jarvise_trader.indicators import adx
from jarvise_trader.settings import load_trader_settings

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "coin_trend_baseline_v1"
DOC = ROOT / "docs" / "hermes" / "coin-trend-baseline-v1.md"
GATES = ROOT / "src" / "jarvise_trader" / "coin_trend_gates.py"
OPEN_MS_START = 1_704_067_200_000
SHORT_BARS = 10
FLOAT_FIELDS = (
    "score",
    "confidence",
    "adx",
    "plus_di",
    "minus_di",
    "atr",
    "sr_level",
    "ema50",
    "gated_stop",
)
EXACT_FIELDS = (
    "symbol",
    "side",
    "codes",
    "passed",
    "structure",
    "ema_slope",
    "gated_leverage",
)
VERDICT_FIELDS = EXACT_FIELDS + FLOAT_FIELDS
REQUIRED_CODES = frozenset(
    {
        INSUFFICIENT,
        BAD_SIDE,
        BAD_CARD,
        ADX_SKIP,
        ADX_GRAY,
        DI_AGAINST,
        STRUCTURE_AGAINST,
        STRUCTURE_MISSING,
        SHORT_AT_SUPPORT,
        LONG_AT_RESISTANCE,
        SR_OK,
        SR_BREAK_RETEST_OK,
        SR_UNAVAILABLE,
        MUTEX_MAJORS,
        MUTEX_OK,
        REPRICE_KEEP,
        REPRICE_ALLOWED,
        REPRICE_LEVERAGE_CAPPED,
        REPRICE_STOP_INVALID,
    }
)
_BOUND_BLANK = {"", "—", "-"}


@pytest.fixture(autouse=True)
def _strip_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)


def _q(value: float) -> float:
    return round(float(value), 4)


def _full_count() -> int:
    return bar_limit(gate_config(load_trader_settings({})))


def _straight(count: int, *, start: float, step: float) -> tuple[list[float], list[float], list[float]]:
    high: list[float] = []
    low: list[float] = []
    close: list[float] = []
    for index in range(count):
        base = start + index * step
        if step >= 0:
            low.append(_q(base))
            high.append(_q(base + 2.0))
            close.append(_q(base + 1.0))
        else:
            high.append(_q(base))
            low.append(_q(base - 2.0))
            close.append(_q(base - 1.0))
    return high, low, close


def _flat(count: int) -> tuple[list[float], list[float], list[float]]:
    return [_q(101.0)] * count, [_q(99.0)] * count, [_q(100.0)] * count


def _spike(
    high: list[float],
    low: list[float],
    index: int,
    kind: str,
    delta: float,
) -> None:
    if kind == "h":
        high[index] = _q(high[index] + delta)
    else:
        low[index] = _q(low[index] - delta)


def _with_spikes(
    bars: tuple[list[float], list[float], list[float]],
    spikes: tuple[tuple[int, str, float], ...],
) -> tuple[list[float], list[float], list[float]]:
    high, low, close = [list(column) for column in bars]
    count = len(close)
    for offset, kind, delta in spikes:
        _spike(high, low, count + offset, kind, delta)
    return high, low, close


def _gray(count: int) -> tuple[list[float], list[float], list[float]]:
    """Repeating close steps +1, +1, +1, -0.9, -0.9. Bar half-width is 0.2."""
    steps = (1.0, 1.0, 1.0, -0.9, -0.9)
    price = 100.0
    high: list[float] = []
    low: list[float] = []
    close: list[float] = []
    for index in range(count):
        price += steps[index % len(steps)]
        close.append(_q(price))
        high.append(_q(price + 0.2))
        low.append(_q(price - 0.2))
    return high, low, close


def _break_retest(count: int) -> tuple[list[float], list[float], list[float]]:
    """Support at 90, a later close below it, then one bar that tags 90 and closes below."""
    high = [_q(102.0)] * count
    low = [_q(100.0)] * count
    close = [_q(101.0)] * count
    low[count - 50] = _q(90.0)
    for index in range(count - 40, count):
        high[index], low[index], close[index] = _q(80.0), _q(78.0), _q(79.0)
    retest = count - 20
    high[retest], low[retest], close[retest] = _q(90.0), _q(78.0), _q(79.0)
    return high, low, close


def build_series() -> dict[str, tuple[list[float], list[float], list[float]]]:
    """Named synthetic 4h series. Offsets are from the last bar, so the tail stays inside the lookback."""
    count = _full_count()
    up = _straight(count, start=100.0, step=1.0)
    hole_high, hole_low, hole_close = [list(column) for column in up]
    collapsed = hole_close[-2]
    hole_high[-1] = collapsed
    hole_low[-1] = collapsed
    hole_close[-1] = collapsed
    down = _straight(count, start=500.0, step=-1.0)
    up_spikes = ((-20, "h", 30.0), (-16, "l", 30.0), (-10, "h", 40.0), (-6, "l", 20.0))
    mild_spikes = ((-20, "h", 5.0), (-16, "l", 5.0), (-10, "h", 8.0), (-6, "l", 3.0))
    down_spikes = ((-20, "h", 40.0), (-16, "l", 15.0), (-10, "h", 25.0), (-6, "l", 30.0))
    return {
        "strong_up": up,
        "adx_end_hole": (hole_high, hole_low, hole_close),
        "strong_down": down,
        "flat_low_adx": _flat(count),
        "gray_adx": _gray(count),
        "up_structure": _with_spikes(up, up_spikes),
        "up_structure_mild": _with_spikes(up, mild_spikes),
        "down_structure": _with_spikes(down, down_spikes),
        "break_retest": _break_retest(count),
        "short_series": _flat(SHORT_BARS),
    }


def _load_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _series_rows(library: dict[str, object]) -> dict[str, list[list[float]]]:
    raw = library["series"]
    assert isinstance(raw, dict)
    return raw


def _case_paths() -> list[Path]:
    return sorted(FIXTURES.glob("case_*.json"))


def _settings(raw: dict[str, object]) -> object:
    overrides = raw.get("settings") or {}
    assert isinstance(overrides, dict)
    env = {str(key): str(value) for key, value in overrides.items()}
    return load_trader_settings(env)


def _opens(raw: dict[str, object]) -> tuple[tuple[str, str], ...]:
    rows = raw.get("opens") or []
    assert isinstance(rows, list)
    return tuple((str(symbol), str(side)) for symbol, side in rows)


def _bars(rows: list[list[float]]) -> OhlcBars:
    high = tuple(float(row[0]) for row in rows)
    low = tuple(float(row[1]) for row in rows)
    close = tuple(float(row[2]) for row in rows)
    open_ms = tuple(OPEN_MS_START + index * FOUR_H_MS for index in range(len(rows)))
    return OhlcBars(high, low, close, open_ms)


def _cards(raw: dict[str, object], library: dict[str, object]) -> tuple[TrendCard, ...]:
    series = _series_rows(library)
    cards = raw["cards"]
    assert isinstance(cards, list)
    built: list[TrendCard] = []
    for card in cards:
        assert isinstance(card, dict)
        name = str(card["series"])
        side = card["side"]
        built.append(
            TrendCard(
                symbol=str(card["symbol"]),
                side=side,
                entry=float(card["entry"]),
                stop=float(card["stop"]),
                leverage=int(card["leverage"]),
                confidence=float(card["confidence"]),
                bars=_bars(series[name]),
                prior_stop=None if card.get("prior_stop") is None else float(card["prior_stop"]),
                prior_leverage=None if card.get("prior_leverage") is None else int(card["prior_leverage"]),
                prior_score=None if card.get("prior_score") is None else float(card["prior_score"]),
            )
        )
    return tuple(built)


def _round6(value: object) -> float | None:
    if value is None:
        return None
    return round(float(value), 6)


def _pack(verdict: GateVerdict) -> dict[str, object]:
    packed: dict[str, object] = {
        "symbol": verdict.symbol,
        "side": verdict.side,
        "codes": list(verdict.codes),
        "passed": verdict.passed,
        "structure": verdict.structure,
        "ema_slope": verdict.ema_slope,
        "gated_leverage": verdict.gated_leverage,
    }
    for name in FLOAT_FIELDS:
        packed[name] = _round6(getattr(verdict, name))
    return packed


def _run(cards: tuple[TrendCard, ...], raw: dict[str, object]) -> tuple[GateVerdict, ...]:
    return evaluate_cards(cards, _settings(raw), _opens(raw))


def _assert_pack(live: GateVerdict, expected: dict[str, object]) -> None:
    assert set(expected) == set(VERDICT_FIELDS)
    packed = _pack(live)
    for name in EXACT_FIELDS:
        assert packed[name] == expected[name], name
    for name in FLOAT_FIELDS:
        assert packed[name] == expected[name], name
        if expected[name] is not None:
            assert expected[name] == round(float(expected[name]), 6)


def _mutex(verdict: GateVerdict) -> str:
    for code in verdict.codes:
        if code in {MUTEX_OK, MUTEX_MAJORS}:
            return code
    return ""


def _without_mutex(verdict: GateVerdict) -> dict[str, object]:
    packed = _pack(verdict)
    codes = [code for code in verdict.codes if code not in {MUTEX_OK, MUTEX_MAJORS}]
    packed["codes"] = codes
    packed.pop("passed")
    return packed


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _tables(text: str) -> list[list[dict[str, str]]]:
    lines = text.splitlines()
    tables: list[list[dict[str, str]]] = []
    index = 0
    while index < len(lines):
        separator = index + 1 < len(lines) and re.match(r"^\|\s*-+", lines[index + 1]) is not None
        if lines[index].startswith("|") and separator:
            header = _cells(lines[index])
            index += 2
            rows: list[dict[str, str]] = []
            while index < len(lines) and lines[index].startswith("|"):
                cells = _cells(lines[index])
                assert len(cells) == len(header)
                rows.append(dict(zip(header, cells, strict=True)))
                index += 1
            tables.append(rows)
            continue
        index += 1
    return tables


def _field(text: str, name: str) -> str:
    prefix = name + ":"
    for line in text.splitlines():
        if line.startswith(prefix):
            return line.split(":", 1)[1].strip().strip("`")
    raise AssertionError(f"missing {name}")


def _catalog() -> dict[str, object]:
    return {spec.key: spec for spec in settings_catalog()}


def _parse_default(spec: object, cell: str) -> object:
    text = cell.strip().strip("`")
    kind = spec.kind  # type: ignore[attr-defined]
    if kind == "bool":
        return {"true": True, "false": False}[text.lower()]
    if kind == "int":
        return int(text)
    if kind == "float":
        return float(text)
    if kind == "csv_symbol":
        return tuple(part.strip() for part in text.split(","))
    return text


def _parse_bound(cell: str) -> object:
    text = cell.strip().strip("`")
    if text in _BOUND_BLANK:
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return float(text)


def test_series_file_matches_the_recipe() -> None:
    library = _load_json(FIXTURES / "series.json")
    assert library["open_ms_start"] == OPEN_MS_START
    assert library["step_ms"] == FOUR_H_MS
    rows = _series_rows(library)
    built = build_series()
    assert set(rows) == set(built)
    count = _full_count()
    config = gate_config(load_trader_settings({}))
    for name, columns in built.items():
        high, low, close = columns
        assert rows[name] == [[high[i], low[i], close[i]] for i in range(len(close))]
        assert all(bar_high >= bar_low for bar_high, bar_low in zip(high, low, strict=True))
        if name == "short_series":
            assert len(close) == SHORT_BARS
            assert len(close) < 2 * config.adx_period
            assert len(close) < count
        else:
            assert len(close) == count


def test_golden_cases_match_evaluate_cards() -> None:
    library = _load_json(FIXTURES / "series.json")
    env_names = {spec.env for spec in settings_catalog()}
    seen: set[str] = set()
    passed_somewhere = False
    for path in _case_paths():
        raw = _load_json(path)
        assert path.name == f"case_{raw['id']}.json"
        overrides = raw.get("settings") or {}
        assert isinstance(overrides, dict)
        for key in overrides:
            assert key in env_names, f"{path.name} setting {key} is not a catalog env name"
        cards = _cards(raw, library)
        first = _run(cards, raw)
        second = _run(cards, raw)
        expected = raw["expected"]
        assert isinstance(expected, list)
        assert len(first) == len(cards) == len(expected) == len(second)
        illustrates = set(raw["illustrates"])
        found: set[str] = set()
        for live, again, item in zip(first, second, expected, strict=True):
            assert _pack(live) == _pack(again)
            assert isinstance(item, dict)
            _assert_pack(live, item)
            found.update(live.codes)
            passed_somewhere = passed_somewhere or live.passed
        assert illustrates <= found
        if raw.get("require_passed") is True:
            assert any(verdict.passed for verdict in first)
        seen |= found
    assert seen == REQUIRED_CODES
    assert passed_somewhere is True


def test_card_order_does_not_change_verdicts_except_a_full_mutex_tie() -> None:
    """Reversing cards keeps each verdict.

    ``apply_mutex`` sorts by score, confidence, then symbol, and the sort is
    stable. Two eligible majors that tie on all three follow input order.
    That case is marked ``order_sensitive`` and must swap the mutex code.
    """
    library = _load_json(FIXTURES / "series.json")
    sensitive = 0
    for path in _case_paths():
        raw = _load_json(path)
        cards = _cards(raw, library)
        original = _run(cards, raw)
        flipped = _run(tuple(reversed(cards)), raw)
        by_id = {id(card): verdict for card, verdict in zip(cards, original, strict=True)}
        if raw.get("order_sensitive") is True:
            sensitive += 1
            assert len(cards) == 2
            for card, verdict in zip(reversed(cards), flipped, strict=True):
                before = by_id[id(card)]
                assert _without_mutex(verdict) == _without_mutex(before)
                assert _mutex(verdict) != _mutex(before)
                assert {before.passed, verdict.passed} == {True, False}
            continue
        for card, verdict in zip(reversed(cards), flipped, strict=True):
            assert _pack(verdict) == _pack(by_id[id(card)])
    assert sensitive == 1


def test_named_cases_follow_the_rule_they_illustrate() -> None:
    library = _load_json(FIXTURES / "series.json")
    config = gate_config(load_trader_settings({}))
    by_id = {path.stem.removeprefix("case_"): _load_json(path) for path in _case_paths()}

    def verdicts(case_id: str) -> tuple[GateVerdict, ...]:
        raw = by_id[case_id]
        return _run(_cards(raw, library), raw)

    skipped = verdicts("adx_skip")[0]
    assert skipped.adx is not None and skipped.adx < config.adx_skip_below
    assert skipped.codes[0] == ADX_SKIP
    assert skipped.passed is False

    gray = verdicts("adx_gray")[0]
    assert gray.adx is not None
    assert config.adx_skip_below <= gray.adx < config.adx_trend_min
    assert ADX_GRAY in gray.codes
    assert gray.passed is False
    assert by_id["adx_gray"]["settings"] == {}

    against_di = verdicts("di_against")[0]
    assert DI_AGAINST in against_di.codes and against_di.passed is False

    missing = verdicts("structure_missing")[0]
    assert missing.structure == "missing" and STRUCTURE_MISSING in missing.codes

    against_structure = verdicts("structure_against")[0]
    assert against_structure.side == "long"
    assert against_structure.structure == "LH+LL"
    assert against_structure.codes == (STRUCTURE_AGAINST, SR_OK)

    at_support = verdicts("short_at_support")[0]
    assert at_support.side == "short"
    assert at_support.codes == (SHORT_AT_SUPPORT,)
    assert at_support.sr_level is not None

    at_resistance = verdicts("long_at_resistance")[0]
    assert at_resistance.side == "long"
    assert at_resistance.codes == (LONG_AT_RESISTANCE,)
    assert at_resistance.sr_level is not None

    ok = verdicts("sr_ok")[0]
    assert SR_OK in ok.codes and ok.passed is True and ok.sr_level is None

    retest = verdicts("sr_break_retest_ok")[0]
    assert retest.codes == (SR_BREAK_RETEST_OK, MUTEX_OK)
    assert retest.passed is True and retest.sr_level is not None

    unavailable = verdicts("sr_unavailable")[0]
    assert unavailable.codes == (SR_UNAVAILABLE,)
    assert unavailable.atr is None and unavailable.adx is not None
    atr_spec = _catalog()["COIN_TREND_ATR_PERIOD"]
    assert by_id["sr_unavailable"]["settings"]["HERMES_COIN_TREND_ATR_PERIOD"] == str(atr_spec.maximum)

    assert verdicts("insufficient_bars")[0].codes == (INSUFFICIENT,)
    assert verdicts("bad_side")[0].codes == (BAD_SIDE,)
    assert verdicts("bad_card")[0].codes == (BAD_CARD,)
    assert verdicts("passed_all")[0].passed is True
    assert verdicts("passed_all")[0].codes == (SR_OK, MUTEX_OK)


def test_mutex_winner_is_score_then_confidence_then_symbol_then_input_order() -> None:
    library = _load_json(FIXTURES / "series.json")
    by_id = {path.stem.removeprefix("case_"): _load_json(path) for path in _case_paths()}

    def paired(case_id: str) -> tuple[tuple[TrendCard, ...], tuple[GateVerdict, ...]]:
        raw = by_id[case_id]
        cards = _cards(raw, library)
        return cards, _run(cards, raw)

    _cards_score, score_rows = paired("mutex_by_score")
    winner = next(row for row in score_rows if MUTEX_OK in row.codes)
    loser = next(row for row in score_rows if MUTEX_MAJORS in row.codes)
    assert winner.score > loser.score
    assert winner.confidence < loser.confidence
    assert winner.passed is True and loser.passed is False

    _cards_conf, conf_rows = paired("mutex_by_confidence")
    conf_winner = next(row for row in conf_rows if MUTEX_OK in row.codes)
    conf_loser = next(row for row in conf_rows if MUTEX_MAJORS in row.codes)
    assert conf_winner.score == pytest.approx(conf_loser.score)
    assert conf_winner.confidence > conf_loser.confidence

    _cards_name, name_rows = paired("mutex_by_symbol")
    name_winner = next(row for row in name_rows if MUTEX_OK in row.codes)
    name_loser = next(row for row in name_rows if MUTEX_MAJORS in row.codes)
    assert name_winner.score == pytest.approx(name_loser.score)
    assert name_winner.confidence == name_loser.confidence
    assert name_winner.symbol < name_loser.symbol

    order_cards, order_rows = paired("mutex_input_order")
    assert order_cards[0].symbol == order_cards[1].symbol
    assert order_rows[0].score == pytest.approx(order_rows[1].score)
    assert order_rows[0].confidence == order_rows[1].confidence
    assert MUTEX_OK in order_rows[0].codes
    assert MUTEX_MAJORS in order_rows[1].codes

    both = paired("long_and_short")[1]
    assert {row.side for row in both} == {"long", "short"}
    assert {row.symbol for row in both} == {"BTCUSDT"}
    assert all(row.passed and MUTEX_OK in row.codes for row in both)

    opened = paired("mutex_open")[1][0]
    assert by_id["mutex_open"]["opens"] == [["ETHUSDT", "long"]]
    assert MUTEX_MAJORS in opened.codes and opened.passed is False


def test_reprice_cases_keep_tighten_cap_or_reject() -> None:
    library = _load_json(FIXTURES / "series.json")
    by_id = {path.stem.removeprefix("case_"): _load_json(path) for path in _case_paths()}

    def one(case_id: str) -> tuple[dict[str, object], GateVerdict]:
        raw = by_id[case_id]
        cards = raw["cards"]
        assert isinstance(cards, list)
        return cards[0], _run(_cards(raw, library), raw)[0]

    kept_card, kept = one("reprice_keep_original")
    assert REPRICE_KEEP in kept.codes and kept.passed is True
    assert kept.gated_stop == pytest.approx(float(kept_card["prior_stop"]))
    assert kept.gated_leverage == int(kept_card["prior_leverage"])

    allowed_card, allowed = one("reprice_allowed")
    assert REPRICE_ALLOWED in allowed.codes and allowed.passed is True
    assert allowed.gated_stop == pytest.approx(float(allowed_card["stop"]))
    assert allowed.gated_leverage == int(allowed_card["leverage"])
    assert int(allowed_card["leverage"]) < int(allowed_card["prior_leverage"])

    capped_card, capped = one("reprice_leverage_capped")
    assert REPRICE_LEVERAGE_CAPPED in capped.codes and capped.passed is True
    assert capped.gated_leverage == int(capped_card["prior_leverage"])
    assert int(capped_card["leverage"]) > int(capped_card["prior_leverage"])

    rejected_card, rejected = one("reprice_stop_invalid")
    assert rejected.codes[-1] == REPRICE_STOP_INVALID
    assert rejected.passed is False
    assert MUTEX_OK not in rejected.codes
    assert rejected.gated_stop == pytest.approx(float(rejected_card["stop"]))
    assert float(rejected_card["stop"]) > float(rejected_card["entry"])


def test_special_entries_use_the_described_bars() -> None:
    library = _load_json(FIXTURES / "series.json")
    rows = _series_rows(library)
    by_id = {path.stem.removeprefix("case_"): _load_json(path) for path in _case_paths()}
    up = rows["up_structure"]
    down = rows["down_structure"]
    broken = rows["break_retest"]
    count = len(up)
    resistance = by_id["long_at_resistance"]["cards"][0]
    support = by_id["short_at_support"]["cards"][0]
    retest = by_id["sr_break_retest_ok"]["cards"][0]
    assert resistance["entry"] == up[count - 10][0]
    assert support["entry"] == down[count - 6][1]
    assert retest["entry"] == broken[count - 50][1]
    assert broken[count - 20][0] == broken[count - 50][1]
    assert broken[count - 20][2] < broken[count - 50][1]


def test_binance_env_does_not_change_a_golden(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Binance variable in the process must leave the golden verdict unchanged."""
    monkeypatch.setenv("BINANCE_API_KEY", "unused")
    monkeypatch.setenv("BINANCE_API_PRIVATE_KEY_PATH", "unused")
    assert os.environ["BINANCE_API_KEY"] == "unused"
    library = _load_json(FIXTURES / "series.json")
    raw = _load_json(FIXTURES / "case_passed_all.json")
    expected = raw["expected"]
    assert isinstance(expected, list)
    live = _run(_cards(raw, library), raw)
    assert len(live) == len(expected)
    for verdict, item in zip(live, expected, strict=True):
        assert isinstance(item, dict)
        _assert_pack(verdict, item)


def test_boundary_cases_illustrate_the_comparison() -> None:
    """Each boundary case sits on the comparison a one-character edit would flip."""
    library = _load_json(FIXTURES / "series.json")
    by_id = {path.stem.removeprefix("case_"): _load_json(path) for path in _case_paths()}

    def raw(case_id: str) -> dict[str, object]:
        loaded = by_id[case_id]
        assert isinstance(loaded, dict)
        return loaded

    def verdicts(case_id: str) -> tuple[GateVerdict, ...]:
        loaded = raw(case_id)
        return _run(_cards(loaded, library), loaded)

    def only(case_id: str) -> tuple[dict[str, object], GateVerdict]:
        loaded = raw(case_id)
        cards = loaded["cards"]
        assert isinstance(cards, list)
        card = cards[0]
        assert isinstance(card, dict)
        return card, verdicts(case_id)[0]

    def settings_of(case_id: str) -> dict[str, object]:
        overrides = raw(case_id).get("settings") or {}
        assert isinstance(overrides, dict)
        return overrides

    def config_for(case_id: str) -> GateConfig:
        overrides = settings_of(case_id)
        return gate_config(load_trader_settings({str(key): str(value) for key, value in overrides.items()}))

    floor_card, floor = only("adx_exact_skip_floor")
    floor_config = config_for("adx_exact_skip_floor")
    assert floor.adx == 0.0
    assert floor.adx == floor_config.adx_skip_below
    assert floor.adx < floor_config.adx_trend_min
    assert floor.codes[0] == ADX_GRAY
    assert ADX_SKIP not in floor.codes
    assert floor_card["series"] == "flat_low_adx"

    trend_config = config_for("adx_exact_trend_min")
    trend = verdicts("adx_exact_trend_min")[0]
    assert trend.adx == 0.0
    assert trend.adx == trend_config.adx_trend_min == trend_config.adx_skip_below
    assert ADX_SKIP not in trend.codes and ADX_GRAY not in trend.codes
    assert trend.passed is True

    equal_di = verdicts("di_equal")[0]
    assert equal_di.plus_di == equal_di.minus_di == 0.0
    assert DI_AGAINST in equal_di.codes
    assert equal_di.side == "long"

    hole_rows = _series_rows(library)["adx_end_hole"]
    high = [row[0] for row in hole_rows]
    low = [row[1] for row in hole_rows]
    close = [row[2] for row in hole_rows]
    movement = adx(high, low, close, 1)
    assert movement.adx[-1] is None
    assert any(value is not None for value in movement.adx[:-1])
    hole = verdicts("adx_end_hole")[0]
    assert hole.codes == (INSUFFICIENT,)
    assert hole.adx is None
    assert settings_of("adx_end_hole")["HERMES_COIN_TREND_ADX_PERIOD"] == "1"

    gain_card, gain = only("reprice_exact_gain")
    gain_config = config_for("reprice_exact_gain")
    assert float(gain_card["prior_score"]) == 0.0
    assert gain.score == gain_config.reprice_min_gain
    assert not (gain.score < float(gain_card["prior_score"]) + gain_config.reprice_min_gain)
    assert REPRICE_ALLOWED in gain.codes
    assert gain.gated_stop == pytest.approx(float(gain_card["stop"]))
    assert gain.gated_leverage == int(gain_card["leverage"])

    leverage_card, leverage = only("reprice_equal_leverage")
    assert int(leverage_card["leverage"]) == int(leverage_card["prior_leverage"])
    assert REPRICE_ALLOWED in leverage.codes
    assert leverage.gated_leverage == int(leverage_card["leverage"])
    assert leverage.gated_stop == pytest.approx(float(leverage_card["stop"]))

    stop_card, equal_stop = only("reprice_equal_stop")
    entry = float(stop_card["entry"])
    assert abs(entry - float(stop_card["stop"])) == abs(entry - float(stop_card["prior_stop"]))
    assert float(stop_card["stop"]) != float(stop_card["prior_stop"])
    assert equal_stop.gated_stop == pytest.approx(float(stop_card["stop"]))
    assert REPRICE_ALLOWED in equal_stop.codes

    missing_card, missing_prior = only("reprice_prior_score_missing")
    assert missing_card.get("prior_score") is None
    assert missing_card.get("prior_stop") is not None
    assert REPRICE_KEEP in missing_prior.codes
    assert missing_prior.gated_stop == pytest.approx(float(missing_card["prior_stop"]))
    assert missing_prior.gated_leverage == int(missing_card["prior_leverage"])

    invalid_card, invalid_prior = only("reprice_stop_invalid_prior")
    assert invalid_card.get("prior_stop") is not None
    assert invalid_prior.codes[-1] == REPRICE_STOP_INVALID
    assert invalid_prior.passed is False
    assert invalid_prior.gated_stop == pytest.approx(float(invalid_card["stop"]))

    equal_entry_card, equal_entry = only("stop_equals_entry")
    assert float(equal_entry_card["stop"]) == float(equal_entry_card["entry"])
    assert equal_entry_card.get("prior_stop") is None
    assert REPRICE_STOP_INVALID in equal_entry.codes
    assert equal_entry.passed is False

    non_major = raw("non_major")
    assert non_major["opens"] == [["LINKUSDT", "long"]]
    named = {verdict.symbol: verdict for verdict in verdicts("non_major")}
    assert MUTEX_OK not in named["LINKUSDT"].codes and MUTEX_MAJORS not in named["LINKUSDT"].codes
    assert named["LINKUSDT"].passed is True
    assert MUTEX_OK in named["BTCUSDT"].codes and named["BTCUSDT"].passed is True

    deduped = raw("open_deduped")
    assert deduped["opens"] == [["ETHUSDT", "long"], ["ETHUSDT", "long"]]
    assert settings_of("open_deduped")["HERMES_COIN_TREND_MAJORS_MAX_PER_SIDE"] == "2"
    assert MUTEX_OK in verdicts("open_deduped")[0].codes

    edge_card, edge = only("sr_buffer_edge")
    wider_card, wider = only("sr_buffer_wider")
    assert edge_card["entry"] == wider_card["entry"] == 352
    assert edge_card["series"] == wider_card["series"] == "down_structure"
    assert settings_of("sr_buffer_edge") == {}
    wider_buffer = settings_of("sr_buffer_wider")["HERMES_COIN_TREND_SR_BUFFER_ATR"]
    assert wider_buffer == "1.0"
    default_buffer = gate_config(load_trader_settings({})).sr_buffer_atr
    assert float(str(wider_buffer)) > default_buffer
    down_rows = _series_rows(library)["down_structure"]
    support = down_rows[len(down_rows) - 16][1]
    assert edge.atr is not None
    band = default_buffer * edge.atr
    assert support + band < float(edge_card["entry"]) <= support + (2 * band)
    assert SR_OK in edge.codes and SHORT_AT_SUPPORT not in edge.codes
    assert wider.codes[0] == SHORT_AT_SUPPORT


def test_doc_pin_settings_and_line_anchors() -> None:
    text = DOC.read_text(encoding="utf-8")
    source = GATES.read_bytes().replace(b"\r\n", b"\n")
    digest = hashlib.sha256(source).hexdigest()
    assert _field(text, "baseline_version") == "coin-trend-baseline-v1"
    assert _field(text, "pinned_file") == "src/jarvise_trader/coin_trend_gates.py"
    assert _field(text, "pinned_date") == "2026-12-08"
    pinned = _field(text, "pinned_commit")
    short = _field(text, "pinned_commit_short")
    assert re.fullmatch(r"[0-9a-f]{40}", pinned)
    assert re.fullmatch(r"[0-9a-f]{7,}", short)
    assert pinned.startswith(short)
    assert _field(text, "sha256") == digest, (
        "coin_trend_gates.py sha256 does not match docs/hermes/coin-trend-baseline-v1.md. "
        "The digest is sha256 after CRLF bytes are replaced with LF. "
        "If this change alters a golden verdict, bump to coin-trend-baseline-v2 "
        "(new doc, new fixtures directory, changelog, reviewer confirmation). "
        "That rule also covers indicators.py, structure.py, and a COIN_TREND_* "
        "catalog default when the golden output changes. "
        "If every golden verdict stays the same, refresh this sha256 and add a changelog line. "
        "pinned_commit is informational; refresh it in a follow-up. "
        "Also refresh the gate-map line numbers so each symbol is still on its stated line."
    )
    assert "coin-trend-baseline-v2" in text
    assert "hermes-coin-trend-plan-draft.md" in text

    catalog = _catalog()
    gate_body = source.decode().split("def gate_config", 1)[1].split("\ndef ", 1)[0]
    gate_keys = set(re.findall(r"COIN_TREND_[A-Z0-9_]+", gate_body))
    tables = _tables(text)
    settings_rows = next(rows for rows in tables if rows and "Key" in rows[0] and "Default" in rows[0])
    table_keys = set()
    for row in settings_rows:
        key = row["Key"].strip("`")
        table_keys.add(key)
        spec = catalog[key]
        assert _parse_default(spec, row["Default"]) == spec.default
        assert _parse_bound(row["Minimum"]) == spec.minimum
        assert _parse_bound(row["Maximum"]) == spec.maximum
        assert row["Unit"].strip("`") == spec.unit
        assert row["Gate"].strip()
    assert table_keys == gate_keys

    source_lines = source.decode().splitlines()
    anchor_rows = next(rows for rows in tables if rows and "Symbol" in rows[0] and "Line" in rows[0])
    checked = 0
    for row in anchor_rows:
        symbol = row["Symbol"].strip().strip("`")
        line_text = row["Line"].strip().strip("`")
        if not symbol.isidentifier() or not line_text.isdigit():
            continue
        line = int(line_text)
        assert symbol in source_lines[line - 1], f"{symbol} is not on line {line}"
        checked += 1
    assert checked >= 8
