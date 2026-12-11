"""Point-in-time loader: R6, R11, R14, R17, R22, and insert-or-ignore."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.jarvise_trader_s4.ledger import write_ledger

from jarvise_assist.hermes_eval_export import export_eval
from jarvise_trader.coin_trend_gates import FOUR_H_MS, OhlcBars, closed_before
from jarvise_trader.eval.bounds import catalog_default
from jarvise_trader.eval.cards import (
    CARDS_FILE,
    FUNDING_FILE,
    MANIFEST_FILE,
    OUTCOMES_FILE,
    SPOT_BARS_FILE,
    EvalCard,
    EvalSchemaError,
    FundingRow,
    SpotBar,
    dump_json,
    parse_cards_document,
    parse_funding_document,
    parse_spot_document,
)
from jarvise_trader.eval.history import (
    DAY_MS,
    EvalConfigError,
    EvalDataError,
    assess_coverage,
    fetch_cached_klines,
    funding_at,
    known_at,
    open_eval_store,
    plan_fetch_windows,
    point_in_time,
    prior_card,
    require_chunk_bars,
    require_decision_step,
    resolve_eval_window,
)
from jarvise_trader.eval.outcomes import OutcomeRow, parse_outcomes_document
from jarvise_trader.settings import load_trader_settings
from jarvise_trader.sources import INTERVAL_MS, MAX_BARS, closed_window
from jarvise_trader.startup import StartupCheckError
from jarvise_trader.store import _UPSERT_KLINE, ClosedBar, TraderStoreError, open_trader_store

_SECRET = "do-not-print-this-value"
_STEP_5M = INTERVAL_MS["5m"]
_HOUR = INTERVAL_MS["1h"]


def _card(card_id: str, created: int, *, entry: str = "10", stop: str = "9", target: str = "12") -> EvalCard:
    payload = {
        "schema_version": 1,
        "rows": [
            {
                "id": card_id,
                "analysis_id": None,
                "symbol": "BTCUSDT",
                "side": "long",
                "entry": entry,
                "stop": stop,
                "target": target,
                "leverage": 5,
                "leverage_capped": False,
                "uncapped_leverage": None,
                "created_at_ms": created,
                "expires_at_ms": created + _HOUR,
                "kind": "sent",
                "cohort": "core7_4h_v2",
                "block_reason": None,
                "confidence": "confidence_unknown",
            }
        ],
    }
    return parse_cards_document(payload)[0]


def _spot(open_time: int, *, close: str = "11") -> SpotBar:
    payload = {
        "schema_version": 1,
        "rows": [
            {
                "symbol": "BTCUSDT",
                "interval": "1h",
                "open_time": open_time,
                "open": "10",
                "high": "12",
                "low": "9",
                "close": close,
                "volume": "5",
            }
        ],
    }
    return parse_spot_document(payload)[0]


def _funding(at_ms: int, rate: str) -> FundingRow:
    payload = {"schema_version": 1, "rows": [{"symbol": "BTCUSDT", "at_ms": at_ms, "rate": rate}]}
    return parse_funding_document(payload)[0]


def _outcome(card_id: str, gross: str) -> OutcomeRow:
    payload = {
        "schema_version": 1,
        "rows": [
            {
                "id": card_id,
                "status": "sent",
                "sent_at_ms": 1,
                "exit_at_ms": 2,
                "exit_px": "11",
                "exit_reason": "target",
                "gross_r": gross,
            }
        ],
    }
    return parse_outcomes_document(payload)[0]


def _bar(
    open_time: int,
    *,
    close: str = "10",
    step: int = _HOUR,
    source: str = "binance_spot",
    symbol: str = "BTCUSDT",
    interval: str = "1h",
) -> ClosedBar:
    return ClosedBar(
        source=source,
        symbol=symbol,
        interval=interval,
        open_time=open_time,
        close_time=open_time + step - 1,
        open="10",
        high="12",
        low="9",
        close=close,
        volume="5",
    )


def _pages(calls: list[tuple[str, dict[str, str]]]):
    def transport(url: str, params: dict[str, str]) -> list[list[object]]:
        calls.append((url, dict(params)))
        start = int(params["startTime"])
        limit = int(params["limit"])
        step = INTERVAL_MS[params["interval"]]
        rows: list[list[object]] = []
        for index in range(limit):
            open_time = start + index * step
            rows.append([open_time, "10", "12", "9", "11", "5", open_time + step - 1])
        return rows

    return transport


def test_r17_known_at_matches_closed_before_and_closed_window() -> None:
    decision = 2 * FOUR_H_MS
    opens = (0, FOUR_H_MS, 2 * FOUR_H_MS, 3 * FOUR_H_MS)
    kept = tuple(open_ms for open_ms in opens if known_at(open_ms, FOUR_H_MS, decision))
    bars = OhlcBars(
        high=(1.0, 1.0, 1.0, 1.0),
        low=(1.0, 1.0, 1.0, 1.0),
        close=(1.0, 1.0, 1.0, 1.0),
        open_ms=opens,
    )
    assert closed_before(bars, decision).open_ms == kept
    assert closed_window(decision, "4h", 2) == kept
    step = 60_000
    assert known_at(decision - step, step, decision) is True
    assert known_at(decision - step + 1, step, decision) is False


def test_r14_coverage_percentage_and_interior_gap() -> None:
    step = _HOUR
    count = 100
    end = count * step
    bars = [_bar(index * step) for index in range(count)]
    kept, exclusion = assess_coverage(
        bars[:-1],
        source="binance_spot",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=end,
        min_pct=99.0,
    )
    assert exclusion is None
    assert len(kept) == 99
    assert kept[0] is bars[0]
    missing_two, blocked = assess_coverage(
        bars[:-2],
        source="binance_spot",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=end,
        min_pct=99.0,
    )
    assert missing_two == ()
    assert blocked is not None
    assert blocked.reason == "below_coverage"
    gap_input = [_bar(index * step) for index in range(10) if index != 4]
    before = list(gap_input)
    empty, gap = assess_coverage(
        gap_input,
        source="binance_spot",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=10 * step,
        min_pct=50.0,
    )
    assert empty == ()
    assert gap is not None
    assert gap.reason == "interior_gap"
    assert gap.gap_opens == (4 * step,)
    assert gap_input == before
    none_kept, empty_window = assess_coverage(
        (),
        source="binance_spot",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=0,
        min_pct=99.0,
    )
    assert none_kept == ()
    assert empty_window is not None
    assert empty_window.reason == "empty_window"


def test_r6_future_rows_cannot_change_the_decision_view(tmp_path: Path) -> None:
    decision = 10 * _HOUR
    future_at = decision + _HOUR
    past_bar = _spot(decision - _HOUR, close="11")
    future_bar = _spot(future_at, close="11")
    prior = _card("as_prior", decision - _HOUR)
    current = _card("as_now", decision)
    future = _card("as_future", future_at)
    past_rate = _funding(decision - _HOUR, "0.0625")
    future_rate = _funding(future_at, "0.125")
    original_outcomes = (_outcome("as_prior", "1.5"),)
    changed_outcomes = (_outcome("as_other", "-2"),)
    assert original_outcomes != changed_outcomes
    view = point_in_time(
        cards=(prior, current, future),
        bars=(past_bar, future_bar),
        funding=(past_rate, future_rate),
        symbol="BTCUSDT",
        side="long",
        decision_ts=decision,
    )
    poisoned_bar = replace(future_bar, open="20", high="22", low="19", close="21")
    poisoned_card = replace(future, entry="30", stop="29", target="40", confidence="0.1")
    again = point_in_time(
        cards=(prior, current, poisoned_card),
        bars=(past_bar, poisoned_bar),
        funding=(past_rate, future_rate),
        symbol="BTCUSDT",
        side="long",
        decision_ts=decision,
    )
    assert again == view
    assert view.prior is prior
    assert view.bars == (past_bar,)
    assert view.funding is past_rate
    assert view.funding.rate == "0.0625"
    with pytest.raises(EvalDataError, match="bar_type"):
        point_in_time(
            cards=(prior,),
            bars=("nope",),  # type: ignore[arg-type]
            funding=(),
            symbol="BTCUSDT",
            side="long",
            decision_ts=decision,
        )
    with pytest.raises(EvalDataError, match="card_type"):
        prior_card(["nope"], symbol="BTCUSDT", side="long", decision_ts=decision)  # type: ignore[list-item]
    with pytest.raises(EvalSchemaError, match="bad_ohlc"):
        parse_spot_document(
            {
                "schema_version": 1,
                "rows": [
                    {
                        "symbol": "BTCUSDT",
                        "interval": "1h",
                        "open_time": 0,
                        "open": "10",
                        "high": "9",
                        "low": "12",
                        "close": "11",
                        "volume": "5",
                    }
                ],
            }
        )
    _reexported_outcomes_do_not_change_past_decisions(tmp_path)


def test_coverage_rejects_other_series_and_conflicting_duplicates() -> None:
    step = _HOUR
    end = step
    btc = _bar(0, close="11")
    kept, exclusion = assess_coverage(
        (btc, _bar(0, close="11")),
        source="binance_spot",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=end,
        min_pct=99.0,
    )
    assert exclusion is None
    assert len(kept) == 1
    assert kept[0].close == "11"
    with pytest.raises(EvalDataError, match="duplicate_open"):
        assess_coverage(
            (btc, _bar(0, close="21")),
            source="binance_spot",
            symbol="BTCUSDT",
            interval="1h",
            start_ms=0,
            end_ms=end,
            min_pct=99.0,
        )
    mixed = (
        (_bar(0, symbol="ETHUSDT"), "symbol"),
        (_bar(0, interval="4h"), "interval"),
        (_bar(0, source="binance_usdm_perp_trade"), "source"),
    )
    for bars, _label in mixed:
        with pytest.raises(EvalDataError, match="series_mismatch"):
            assess_coverage(
                (btc, bars),
                source="binance_spot",
                symbol="BTCUSDT",
                interval="1h",
                start_ms=0,
                end_ms=end,
                min_pct=0,
            )
    none_kept, missing = assess_coverage(
        (),
        source="binance_spot",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=end,
        min_pct=0,
    )
    assert none_kept == ()
    assert missing is not None
    assert missing.reason == "no_bars"
    assert missing.symbol == "BTCUSDT"
    assert missing.present == 0
    assert missing.expected == 1


def test_coverage_accepts_only_closed_bar_and_spot_bar() -> None:
    assert catalog_default("EVAL_PRICE_SOURCE_GATES") == "db_spot"
    end = _HOUR
    spot = _spot(0)
    kept, exclusion = assess_coverage(
        (spot,),
        source="db_spot",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=end,
        min_pct=100.0,
    )
    assert exclusion is None
    assert kept == (spot,)
    closed = _bar(0, source="db_spot", close="11")
    closed_kept, closed_exclusion = assess_coverage(
        (closed,),
        source="db_spot",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=end,
        min_pct=100.0,
    )
    assert closed_exclusion is None
    assert closed_kept == (closed,)
    for source in ("binance_usdm_perp_trade", "binance_spot"):
        with pytest.raises(EvalDataError, match="series_mismatch"):
            assess_coverage(
                (spot,),
                source=source,
                symbol="BTCUSDT",
                interval="1h",
                start_ms=0,
                end_ms=end,
                min_pct=0,
            )
    wrong = (
        _bar(0, source="binance_usdm_perp_trade"),
        _bar(0, symbol="ETHUSDT"),
        _bar(0, interval="4h"),
        replace(spot, symbol="ETHUSDT"),
        replace(spot, interval="4h"),
    )
    for bar in wrong:
        with pytest.raises(EvalDataError, match="series_mismatch"):
            assess_coverage(
                (bar,),
                source="db_spot" if isinstance(bar, SpotBar) else "binance_spot",
                symbol="BTCUSDT",
                interval="1h",
                start_ms=0,
                end_ms=end,
                min_pct=0,
            )

    class _Stamp:
        def __init__(self, open_time: int) -> None:
            self.open_time = open_time

    class _Other:
        def __init__(self, open_time: int) -> None:
            self.open_time = open_time
            self.source = "binance_spot"
            self.symbol = "BTCUSDT"
            self.interval = "1h"
            self.close = "11"

    class _Child(ClosedBar):
        pass

    anonymous = (
        _Stamp(0),
        _Other(0),
        _Child(**asdict(_bar(0))),
        {"open_time": 0, "source": "binance_spot", "symbol": "BTCUSDT", "interval": "1h"},
        {"source": "binance_usdm_perp_trade", "symbol": "BTCUSDT", "interval": "1h", "open_time": 0},
        (0,),
        SimpleNamespace(open_time=0, source="binance_spot", symbol="BTCUSDT", interval="1h", close="11"),
        SimpleNamespace(open_time=0),
    )
    for bar in anonymous:
        with pytest.raises(EvalDataError, match="bar_type"):
            assess_coverage(
                (bar,),
                source="binance_spot",
                symbol="BTCUSDT",
                interval="1h",
                start_ms=0,
                end_ms=end,
                min_pct=0,
            )
    none_kept, missing = assess_coverage(
        (),
        source="binance_usdm_perp_trade",
        symbol="BTCUSDT",
        interval="1h",
        start_ms=0,
        end_ms=end,
        min_pct=0,
    )
    assert none_kept == ()
    assert missing is not None
    assert missing.reason == "no_bars"
    assert missing.present == 0
    assert missing.expected == 1


def test_funding_conflict_is_not_swallowed() -> None:
    rows = (_funding(1_000, "0.0625"), _funding(1_000, "-0.0625"))
    with pytest.raises(EvalDataError, match="funding_conflict symbol=BTCUSDT at_ms=1000"):
        funding_at(rows, symbol="BTCUSDT", decision_ts=1_000)


def test_window_and_step_checks_do_not_read_the_clock() -> None:
    defaults = load_trader_settings(None)
    lock = 50 * DAY_MS
    assert resolve_eval_window(defaults, lock_date_ms=lock) == (lock - 45 * DAY_MS, lock)
    with pytest.raises(EvalConfigError, match="window_lock_required"):
        resolve_eval_window(defaults, lock_date_ms=None)
    with pytest.raises(EvalConfigError, match="window_lock_required"):
        resolve_eval_window(defaults, lock_date_ms=True)  # type: ignore[arg-type]
    with pytest.raises(EvalConfigError, match="window_lock_before_lookback"):
        resolve_eval_window(defaults, lock_date_ms=DAY_MS)
    one_side = load_trader_settings({"HERMES_EVAL_WINDOW_START_MS": "1000", "HERMES_EVAL_WINDOW_END_MS": "0"})
    with pytest.raises(EvalConfigError, match="window_incomplete"):
        resolve_eval_window(one_side, lock_date_ms=None)
    backwards = load_trader_settings(
        {"HERMES_EVAL_WINDOW_START_MS": "2000", "HERMES_EVAL_WINDOW_END_MS": "1000"}
    )
    with pytest.raises(EvalConfigError, match="window_order"):
        resolve_eval_window(backwards, lock_date_ms=None)
    both = load_trader_settings({"HERMES_EVAL_WINDOW_START_MS": "1000", "HERMES_EVAL_WINDOW_END_MS": "2000"})
    assert resolve_eval_window(both, lock_date_ms=None) == (1000, 2000)
    assert require_decision_step(15, "5m") == 15
    with pytest.raises(EvalConfigError, match="decision_step_not_multiple"):
        require_decision_step(15, "1h")
    with pytest.raises(EvalConfigError, match="decision_step_not_multiple"):
        require_decision_step(7, "5m")
    with pytest.raises(EvalConfigError, match="sim_tf"):
        require_decision_step(15, "3m")
    assert require_chunk_bars(10_000) == 10_000
    with pytest.raises(EvalConfigError, match="chunk_bounds"):
        require_chunk_bars(10_001)


def test_r22_ninety_day_plan_and_cache(tmp_path: Path) -> None:
    start = 1_700_000_000_000 - (1_700_000_000_000 % _STEP_5M)
    count = 90 * 24 * 60 // 5
    end = start + count * _STEP_5M
    windows = plan_fetch_windows(start, end, "5m", 5000)
    assert len(windows) == 6
    seen: list[int] = []
    for now_ms, limit in windows:
        assert limit <= 5000 <= MAX_BARS
        chunk = closed_window(now_ms, "5m", limit)
        assert len(chunk) == limit
        seen.extend(chunk)
    assert len(seen) == len(set(seen)) == count
    assert windows[0][0] > windows[-1][0]
    settings = load_trader_settings(
        {
            "HERMES_EVAL_FETCH_ON": "true",
            "HERMES_EVAL_FETCH_CHUNK_BARS": "5000",
            "HERMES_EVAL_FETCH_PAUSE_MS": "0",
        }
    )
    calls: list[tuple[str, dict[str, str]]] = []
    slept: list[int] = []
    with open_trader_store(tmp_path / "eval.sqlite") as store:
        first = fetch_cached_klines(
            "binance_spot",
            "BTCUSDT",
            "5m",
            start_ms=start,
            end_ms=end,
            transport=_pages(calls),
            store=store,
            settings=settings,
            sleep=slept.append,
        )
        first_calls = len(calls)
        second = fetch_cached_klines(
            "binance_spot",
            "BTCUSDT",
            "5m",
            start_ms=start,
            end_ms=end,
            transport=_pages(calls),
            store=store,
            settings=settings,
            sleep=slept.append,
        )
    assert first.fetched_windows == 6
    assert len(first.bars) == count
    assert first.windows == windows
    assert first_calls > 0
    assert len(calls) == first_calls
    assert second.fetched_windows == 0
    assert len(second.bars) == count
    assert slept == []


def test_r11_second_run_does_not_call_transport(tmp_path: Path) -> None:
    start = 1_700_000_000_000 - (1_700_000_000_000 % _STEP_5M)
    end = start + 30 * _STEP_5M
    settings = load_trader_settings(
        {
            "HERMES_EVAL_FETCH_ON": "true",
            "HERMES_EVAL_FETCH_CHUNK_BARS": "10",
            "HERMES_EVAL_FETCH_PAUSE_MS": "0",
        }
    )
    calls: list[tuple[str, dict[str, str]]] = []
    with open_trader_store(tmp_path / "eval.sqlite") as store:
        first = fetch_cached_klines(
            "binance_spot",
            "BTCUSDT",
            "5m",
            start_ms=start,
            end_ms=end,
            transport=_pages(calls),
            store=store,
            settings=settings,
            sleep=lambda _ms: (_ for _ in ()).throw(AssertionError("pause")),
        )
        assert len(calls) == 3
        calls.clear()
        second = fetch_cached_klines(
            "binance_spot",
            "BTCUSDT",
            "5m",
            start_ms=start,
            end_ms=end,
            transport=_pages(calls),
            store=store,
            settings=settings,
        )
    assert first.fetched_windows == 3
    assert len(first.bars) == 30
    assert calls == []
    assert second.fetched_windows == 0
    assert len(second.bars) == 30


def test_fetch_pause_between_chunks_only(tmp_path: Path) -> None:
    start = 1_700_000_000_000 - (1_700_000_000_000 % _STEP_5M)
    end = start + 30 * _STEP_5M
    settings = load_trader_settings(
        {
            "HERMES_EVAL_FETCH_ON": "true",
            "HERMES_EVAL_FETCH_CHUNK_BARS": "10",
            "HERMES_EVAL_FETCH_PAUSE_MS": "250",
        }
    )
    slept: list[int] = []
    with open_trader_store(tmp_path / "eval.sqlite") as store:
        fetch_cached_klines(
            "binance_spot",
            "BTCUSDT",
            "5m",
            start_ms=start,
            end_ms=end,
            transport=_pages([]),
            store=store,
            settings=settings,
            sleep=slept.append,
        )
    assert slept == [250, 250]


def test_r12_fetcher_refuses_names_before_transport(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_trader_settings({"HERMES_EVAL_FETCH_ON": "true", "HERMES_EVAL_FETCH_PAUSE_MS": "0"})
    calls: list[int] = []
    monkeypatch.setenv("BINANCE_API_KEY", _SECRET)
    with open_trader_store(tmp_path / "eval.sqlite") as store:
        with pytest.raises(StartupCheckError) as caught:
            fetch_cached_klines(
                "binance_spot",
                "BTCUSDT",
                "5m",
                start_ms=0,
                end_ms=_STEP_5M,
                transport=lambda _url, _params: calls.append(1),
                store=store,
                settings=settings,
            )
    assert "BINANCE_API_KEY" in caught.value.offending_names
    assert _SECRET not in str(caught.value)
    assert calls == []


def test_fetcher_refuses_when_off_or_without_transport(tmp_path: Path) -> None:
    calls: list[int] = []

    def transport(_url: str, _params: dict[str, str]) -> list[object]:
        calls.append(1)
        return []

    off = load_trader_settings({"HERMES_EVAL_FETCH_ON": "false"})
    on = load_trader_settings({"HERMES_EVAL_FETCH_ON": "true"})
    with open_trader_store(tmp_path / "eval.sqlite") as store:
        with pytest.raises(EvalConfigError, match="fetch_off"):
            fetch_cached_klines(
                "binance_spot",
                "BTCUSDT",
                "5m",
                start_ms=0,
                end_ms=_STEP_5M,
                transport=transport,
                store=store,
                settings=off,
            )
        with pytest.raises(EvalConfigError, match="transport_required"):
            fetch_cached_klines(
                "binance_spot",
                "BTCUSDT",
                "5m",
                start_ms=0,
                end_ms=_STEP_5M,
                transport=None,
                store=store,
                settings=on,
            )
    assert calls == []


def test_r22_identical_bar_is_ignored_and_a_different_bar_rolls_back(tmp_path: Path) -> None:
    step = _HOUR
    open_time = 1_699_920_000_000 - (1_699_920_000_000 % step)
    later = open_time + step
    observed = later + step
    original = _bar(open_time)
    changed = replace(original, close="9.87654321")
    fresh = _bar(later)
    with open_trader_store(tmp_path / "eval.sqlite") as store:
        assert store.insert_or_ignore_klines((), observed_ms=observed) == 0
        assert store.insert_or_ignore_klines((original,), observed_ms=observed) == 1
        assert store.insert_or_ignore_klines((original,), observed_ms=observed) == 0
        with pytest.raises(TraderStoreError, match="kline_conflict") as caught:
            store.insert_or_ignore_klines((fresh, changed), observed_ms=observed)
        message = str(caught.value)
        assert "source=binance_spot" in message
        assert "symbol=BTCUSDT" in message
        assert "interval=1h" in message
        assert f"open_time={open_time}" in message
        assert "9.87654321" not in message
        stored = store.get_klines("binance_spot", "BTCUSDT", "1h")
        assert [bar.open_time for bar in stored] == [open_time]
        assert stored[0].close == "10"
        store.upsert_klines((changed,), observed_ms=observed)
        assert store.get_klines("binance_spot", "BTCUSDT", "1h")[0].close == "9.87654321"
    assert "DO UPDATE" in _UPSERT_KLINE


def test_open_eval_store_uses_the_eval_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    store = open_eval_store(load_trader_settings(None))
    try:
        assert store.path == (tmp_path / "data" / "hermes" / "eval.sqlite").resolve()
    finally:
        store.close()
    jarvise = tmp_path / "jarvise.sqlite"
    with pytest.raises(TraderStoreError, match="refusing_jarvise_name"):
        open_eval_store(load_trader_settings({"HERMES_EVAL_STORE_PATH": str(jarvise)}))
    assert not jarvise.exists()
    suffix = tmp_path / "eval.db"
    with pytest.raises(TraderStoreError, match="refusing_db_suffix"):
        open_eval_store(load_trader_settings({"HERMES_EVAL_STORE_PATH": str(suffix)}))
    assert not suffix.exists()


def _reexported_outcomes_do_not_change_past_decisions(tmp_path: Path) -> None:
    """Mutate every outcome field, add future rows, and re-export."""
    four = INTERVAL_MS["4h"]
    one = INTERVAL_MS["1h"]
    origin = 1_700_000_000_000 - (1_700_000_000_000 % four)
    start = origin
    cutoff = origin + 4 * four
    end = origin + 8 * four
    early = cutoff - 3 * four
    blocked_at = cutoff - 2 * four
    mid = cutoff - one
    promoted_at = blocked_at + 1_000
    assert early < blocked_at < promoted_at < mid < cutoff

    def ledger_card(card_id: str, created: int, **overrides: object) -> dict[str, object]:
        body: dict[str, object] = {
            "id": card_id,
            "analysis_id": None,
            "symbol": "BTCUSDT",
            "side": "long",
            "entry": 10.0,
            "stop": 9.0,
            "target": 12.0,
            "leverage": 5,
            "leverage_capped": 0,
            "uncapped_leverage": None,
            "created_at_ms": created,
            "expires_at_ms": created + four,
            "status": "sent",
            "sent_at_ms": created,
            "kind": "sent",
            "cohort": "core7_4h_v2",
            "block_reason": None,
            "exit_at_ms": None,
            "exit_px": None,
            "exit_reason": None,
            "gross_r": None,
            "confidence": None,
        }
        body.update(overrides)
        return body

    cards = [
        ledger_card(
            "as_early",
            early,
            exit_at_ms=early + four,
            exit_px=12.0,
            exit_reason="target",
            gross_r=1.5,
        ),
        ledger_card(
            "as_blocked",
            blocked_at,
            kind="blocked",
            status="blocked",
            sent_at_ms=None,
            block_reason="risk_cap",
        ),
        ledger_card("as_mid", mid),
        ledger_card(
            "as_promoted",
            promoted_at,
            sent_at_ms=promoted_at + four,
            entry=30.0,
            stop=29.0,
            target=40.0,
            status="held",
        ),
    ]
    past_open = early - one
    bars = [
        {
            "symbol": "BTCUSDT",
            "timestamp": past_open,
            "timeframe": "1h",
            "open": 10.0,
            "high": 12.0,
            "low": 9.0,
            "close": 11.0,
            "volume": 5.0,
        }
    ]
    funding = [{"symbol": "BTC", "timestamp": early, "funding_rate": 0.125, "ingested_at": 1}]
    db = tmp_path / "poison.sqlite"
    write_ledger(db, cards=cards, bars=bars, funding=funding)
    settings = load_trader_settings(
        {"HERMES_EVAL_WINDOW_START_MS": str(start), "HERMES_EVAL_WINDOW_END_MS": str(end)}
    )
    first = tmp_path / "first"
    export_eval(db, out=first, settings=settings, generated_at_ms=1)
    conn = sqlite3.connect(db)
    try:
        stored = conn.execute("SELECT id, created_at_ms, sent_at_ms FROM assist_signal").fetchall()
        for card_id, created, sent in stored:
            if sent is None:
                shifted = created
            elif sent > created:
                shifted = sent + four
            else:
                shifted = created - 1
            conn.execute(
                "UPDATE assist_signal SET status = ?, sent_at_ms = ? WHERE id = ?",
                ("replayed", shifted, card_id),
            )
            conn.execute(
                """
                UPDATE assist_track
                SET exit_at_ms = ?, exit_px = ?, exit_reason = ?, gross_r = ?
                WHERE signal_id = ?
                """,
                (created + four + 1, 13.0, "flat_exit", -3.0, card_id),
            )
        conn.execute(
            """
            INSERT INTO assist_signal (
                id, analysis_id, symbol, side, entry, stop, target, leverage, leverage_capped,
                uncapped_leverage, created_at_ms, expires_at_ms, status, sent_at_ms,
                qty, notional, loss_at_stop, balance_usdt, risk_pct, budget_usdt
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "as_future",
                None,
                "BTCUSDT",
                "long",
                50.0,
                40.0,
                80.0,
                5,
                0,
                None,
                cutoff,
                cutoff + four,
                "sent",
                cutoff,
                "q",
                "n",
                "l",
                "b",
                "r",
                "u",
            ),
        )
        conn.execute(
            """
            INSERT INTO assist_track (
                signal_id, kind, cohort, block_reason, exit_at_ms, exit_px, exit_reason, gross_r,
                pnl_usdt, funding_usdt, qty
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("as_future", "sent", "core7_4h_v2", None, None, None, None, None, "p", "f", "q"),
        )
        conn.execute(
            """
            INSERT INTO market_technicals (
                symbol, timestamp, timeframe, open, high, low, close, volume, ema200
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("BTCUSDT", cutoff, "1h", 10.0, 22.0, 9.0, 21.0, 5.0, "ema"),
        )
        conn.commit()
    finally:
        conn.close()
    second = tmp_path / "second"
    export_eval(db, out=second, settings=settings, generated_at_ms=1)

    def document(directory: Path, name: str) -> dict[str, object]:
        return json.loads((directory / name).read_text(encoding="ascii"))

    def past_card_bytes(directory: Path) -> bytes:
        body = document(directory, CARDS_FILE)
        rows = body["rows"]
        assert isinstance(rows, list)
        kept = [row for row in rows if row["created_at_ms"] < cutoff]
        return dump_json(kept)

    assert past_card_bytes(first) == past_card_bytes(second)
    assert (first / CARDS_FILE).read_bytes() != (second / CARDS_FILE).read_bytes()
    first_cards = parse_cards_document(document(first, CARDS_FILE))
    second_cards = parse_cards_document(document(second, CARDS_FILE))
    assert {card.id for card in first_cards} == {"as_early", "as_blocked", "as_mid"}
    assert {card.id for card in second_cards} == {"as_early", "as_blocked", "as_mid", "as_future"}
    assert document(first, MANIFEST_FILE)["excluded"] == {"promoted_later": 1}
    assert document(second, MANIFEST_FILE)["excluded"] == {"promoted_later": 1}
    first_outcomes = {row["id"]: row for row in document(first, OUTCOMES_FILE)["rows"]}  # type: ignore[index]
    second_outcomes = {row["id"]: row for row in document(second, OUTCOMES_FILE)["rows"]}  # type: ignore[index]
    assert "as_promoted" not in first_outcomes
    assert "as_promoted" not in second_outcomes
    assert "as_future" not in first_outcomes
    assert "as_future" in second_outcomes
    for card_id in ("as_early", "as_blocked", "as_mid"):
        before = first_outcomes[card_id]
        after = second_outcomes[card_id]
        assert before["status"] != after["status"]
        assert before["sent_at_ms"] != after["sent_at_ms"]
        assert before["exit_at_ms"] != after["exit_at_ms"]
        assert before["exit_px"] != after["exit_px"]
        assert before["exit_reason"] != after["exit_reason"]
        assert before["gross_r"] != after["gross_r"]
    left_bars = parse_spot_document(document(first, SPOT_BARS_FILE))
    right_bars = parse_spot_document(document(second, SPOT_BARS_FILE))
    left_funding = parse_funding_document(document(first, FUNDING_FILE))
    right_funding = parse_funding_document(document(second, FUNDING_FILE))
    assert any(bar.open_time == cutoff for bar in right_bars)
    assert all(bar.open_time != cutoff for bar in left_bars)
    decisions = sorted(card.created_at_ms for card in first_cards)
    decisions.append(cutoff - 1)
    saw_bar = False
    saw_prior = False
    saw_funding = False
    for decision in decisions:
        assert decision < cutoff
        left_view = point_in_time(
            cards=first_cards,
            bars=left_bars,
            funding=left_funding,
            symbol="BTCUSDT",
            side="long",
            decision_ts=decision,
        )
        right_view = point_in_time(
            cards=second_cards,
            bars=right_bars,
            funding=right_funding,
            symbol="BTCUSDT",
            side="long",
            decision_ts=decision,
        )
        assert left_view == right_view
        assert prior_card(first_cards, symbol="BTCUSDT", side="long", decision_ts=decision) == prior_card(
            second_cards, symbol="BTCUSDT", side="long", decision_ts=decision
        )
        assert funding_at(left_funding, symbol="BTCUSDT", decision_ts=decision) == funding_at(
            right_funding, symbol="BTCUSDT", decision_ts=decision
        )
        saw_bar = saw_bar or bool(left_view.bars)
        saw_prior = saw_prior or left_view.prior is not None
        saw_funding = saw_funding or left_view.funding is not None
    assert saw_bar and saw_prior and saw_funding
