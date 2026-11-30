"""Filtered snapshot: labeled closed bars, no account fields, S1 indicators."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

import pytest
from envguard import strip_forbidden_process_env

from jarvise_trader.filter import (
    FilteredBar,
    FilteredMarket,
    FilteredSeries,
    FilterError,
    accept_filtered_snapshot,
    decimal_text,
    filter_market_payload,
    read_filtered_file,
)
from jarvise_trader.indicators import adx, atr, ema
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.snapshot import (
    SnapshotError,
    build_market_snapshot,
    persist_market_snapshot,
    series_from_bars,
)
from jarvise_trader.store import ClosedBar, open_trader_store
from jarvise_trader.structure import market_structure

SECRET = "super-secret-value-do-not-echo"
STEP = 3_600_000
# 2023-11-14T00:00:00Z. Divisible by 1d, so 1m through 1d opens line up.
START = 1_699_920_000_000


@pytest.fixture(autouse=True)
def _strip_forbidden_env(monkeypatch: pytest.MonkeyPatch) -> None:
    strip_forbidden_process_env(monkeypatch)


def _bar(index: int, *, close: str | None = None, step: int = STEP) -> dict[str, object]:
    open_time = START + index * step
    price = 100 + (index % 7)
    return {
        "open_time": open_time,
        "close_time": open_time + step - 1,
        "open": str(price),
        "high": str(price + 3),
        "low": str(price - 1),
        "close": close if close is not None else str(price + 1),
        "volume": "8",
    }


def _series(
    bars: list[object],
    *,
    source: str = "binance_spot",
    symbol: str = "BTCUSDT",
    interval: str = "1h",
) -> dict[str, object]:
    return {"source": source, "symbol": symbol, "interval": interval, "bars": bars}


def _payload(
    *series: dict[str, object],
    as_of: int | None = None,
    symbols: object = None,
) -> dict[str, object]:
    if as_of is None and series and isinstance(series[-1].get("bars"), list) and series[-1]["bars"]:
        last = series[-1]["bars"][-1]
        as_of = int(last["close_time"]) + 1_000 if isinstance(last, dict) else START
    body: dict[str, object] = {"as_of_ms": START if as_of is None else as_of, "series": list(series)}
    if symbols is not None:
        body["symbols"] = symbols
    return body


def _floats(bars: list[dict[str, object]], key: str) -> list[float]:
    return [float(Decimal(str(bar[key]))) for bar in bars]


def test_indicators_match_s1_and_a_short_series_is_incomplete() -> None:
    bars = [_bar(index) for index in range(40)]
    market = build_market_snapshot(accept_filtered_snapshot(_payload(_series(bars))))
    series = market.series[0]
    highs = _floats(bars, "high")
    lows = _floats(bars, "low")
    closes = _floats(bars, "close")
    assert series.complete is False
    assert series.min_bars == 400
    assert len(series.bars) == 40
    assert series.stale is False
    assert series.venue == "spot"
    assert series.price_kind == "trade"
    assert series.ema_fast == tuple(ema(closes, 20))
    assert series.ema_mid == tuple(ema(closes, 50))
    assert series.ema_slow == tuple(ema(closes, 200))
    assert series.atr == tuple(atr(highs, lows, closes, 14))
    movement = adx(highs, lows, closes, 14)
    assert series.adx == tuple(movement.adx)
    assert series.plus_di == tuple(movement.plus_di)
    assert series.minus_di == tuple(movement.minus_di)
    assert series.structure == market_structure(highs, lows, 3)
    body = market.body()
    assert body["snapshot_id"] == market.snapshot_id
    text = json.dumps(body)
    for word in ("qty", "quantity", "leverage", "positions", "margin", "email"):
        assert word not in text
    again = build_market_snapshot(accept_filtered_snapshot(_payload(_series(bars))))
    assert again.snapshot_id == market.snapshot_id
    changed = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series([*bars[:-1], _bar(39, close="106")])))
    )
    assert changed.snapshot_id != market.snapshot_id


def test_pivot_window_and_completeness_follow_catalog_keys() -> None:
    settings = _small_settings()
    four = [_bar(index, step=14_400_000) for index in range(5)]
    built = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(four, interval="4h"))),
        settings=settings,
    )
    assert built.series[0].complete is True
    assert built.series[0].min_bars == 5
    assert built.series[0].structure == market_structure(_floats(four, "high"), _floats(four, "low"), 2)
    short = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(four[:4], interval="4h"))),
        settings=settings,
    )
    assert short.series[0].complete is False
    assert len(short.series[0].bars) == 4
    daily = [_bar(index, step=86_400_000) for index in range(5)]
    day = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(daily, interval="1d"))),
        settings=settings,
    )
    assert day.series[0].structure == market_structure(_floats(daily, "high"), _floats(daily, "low"), 2)
    lower = [_bar(index, step=900_000) for index in range(5)]
    fifteen = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(lower, interval="15m"))),
        settings=settings,
    )
    assert fifteen.series[0].structure == market_structure(_floats(lower, "high"), _floats(lower, "low"), 3)


def _small_settings() -> TraderSettings:
    return load_trader_settings(
        {
            "HERMES_MIN_BARS_4H": "5",
            "HERMES_LOOKBACK_BARS_4H": "5",
            "HERMES_EMA200_HISTORY_BARS": "5",
            "HERMES_INDICATOR_BACKFILL_PRE_BARS": "5",
            "HERMES_MIN_BARS_1H": "5",
            "HERMES_EMA_SLOW": "5",
            "HERMES_EMA_MID": "4",
            "HERMES_EMA_FAST": "3",
            "HERMES_ADX_PERIOD": "2",
            "HERMES_ATR_PERIOD": "2",
        }
    )


def test_internal_gap_is_incomplete_when_only_the_count_meets_the_floor() -> None:
    settings = _small_settings()
    gapped = [_bar(index) for index in (0, 1, 3, 4, 5)]
    built = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(gapped))),
        settings=settings,
    )
    series = built.series[0]
    tail = gapped[-3:]
    assert len(gapped) >= series.min_bars
    assert series.complete is False
    assert series.stale is False
    assert [bar.open_time for bar in series.bars] == [int(item["open_time"]) for item in tail]
    closes = _floats(tail, "close")
    highs = _floats(tail, "high")
    lows = _floats(tail, "low")
    assert series.ema_fast == tuple(ema(closes, 3))
    assert series.atr == tuple(atr(highs, lows, closes, 2))
    assert series.structure == market_structure(highs, lows, 3)
    assert series.ema_fast != tuple(ema(_floats(gapped, "close"), 3))

    tight = [_bar(index) for index in range(5)]
    for index in (3, 4):
        tight[index]["open_time"] = int(tight[index]["open_time"]) - 1
        tight[index]["close_time"] = int(tight[index]["close_time"]) - 1
    with pytest.raises(FilterError, match="misaligned_open"):
        accept_filtered_snapshot(_payload(_series(tight)))

    long_tail = [_bar(index) for index in (0, 2, 3, 4, 5, 6)]
    complete = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(long_tail))),
        settings=settings,
    ).series[0]
    kept = long_tail[1:]
    assert complete.complete is True
    assert len(complete.bars) == 5
    assert complete.ema_fast == tuple(ema(_floats(kept, "close"), 3))
    assert complete.ema_fast != tuple(ema(_floats(long_tail, "close"), 3))


def test_staleness_uses_as_of_unless_now_is_passed() -> None:
    bars = [_bar(0)]
    close_time = int(bars[0]["close_time"])
    fresh = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(bars), as_of=close_time + STEP)),
        now_ms=close_time + STEP,
    )
    assert fresh.series[0].stale is False
    stale = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(bars), as_of=close_time + 1)),
        now_ms=close_time + STEP + 1,
    )
    assert stale.as_of_ms == close_time + STEP + 1
    assert stale.series[0].stale is True
    default_now = build_market_snapshot(
        accept_filtered_snapshot(_payload(_series(bars), as_of=close_time + 1))
    )
    assert default_now.as_of_ms == close_time + 1
    assert default_now.series[0].stale is False
    with pytest.raises(SnapshotError, match="bad_time"):
        build_market_snapshot(
            accept_filtered_snapshot(_payload(_series(bars), as_of=close_time + 1)),
            now_ms=-1,
        )


def test_spot_and_perp_stay_labeled() -> None:
    payload = _payload(
        _series([_bar(0)], source="binance_spot", symbol="BTCUSDT"),
        _series([_bar(0)], source="binance_usdm_perp_trade", symbol="BTCUSDT"),
        _series(
            [_bar(0, step=300_000)],
            source="binance_usdm_perp_mark",
            symbol="ETHUSDT",
            interval="5m",
        ),
        symbols=["ETHUSDT", "BTCUSDT"],
        as_of=START + STEP,
    )
    payload["series"][0]["venue"] = "spot"  # type: ignore[index]
    payload["series"][0]["price_kind"] = "trade"  # type: ignore[index]
    market = accept_filtered_snapshot(payload)
    assert {(item.source, item.venue, item.price_kind) for item in market.series} == {
        ("binance_spot", "spot", "trade"),
        ("binance_usdm_perp_trade", "usdm_perp", "trade"),
        ("binance_usdm_perp_mark", "usdm_perp", "mark"),
    }
    built = build_market_snapshot(market)
    assert built.symbols == ("BTCUSDT", "ETHUSDT")
    assert len(built.series) == 3


def test_technicals_need_a_spot_label_and_reject_floats() -> None:
    as_of = START + 5 * STEP
    market = filter_market_payload(
        {
            "as_of_ms": as_of,
            "market_technicals": {
                "source": "spot",
                "venue": "spot",
                "price_kind": "trade",
                "rows": [
                    {
                        "symbol": "ETHUSDT",
                        "timeframe": "1h",
                        "timestamp": START + STEP,
                        "open": "2",
                        "high": "3",
                        "low": "1",
                        "close": "2",
                        "volume": 4,
                        "ema_20": None,
                    },
                    {
                        "symbol": "ETHUSDT",
                        "timeframe": "1h",
                        "timestamp": START,
                        "open": "1",
                        "high": "2",
                        "low": "1",
                        "close": "2",
                        "volume": "4",
                    },
                ],
            },
        }
    )
    assert market.symbols == ("ETHUSDT",)
    assert market.series[0].source == "spot"
    assert [bar.open_time for bar in market.series[0].bars] == [START, START + STEP]
    assert market.series[0].bars[0].close_time == START + STEP - 1
    overridden = filter_market_payload(
        {
            "as_of_ms": as_of,
            "series": [],
            "market_technicals": {
                "source": "spot",
                "rows": [
                    {
                        "source": "binance_spot",
                        "symbol": "BTCUSDT",
                        "timeframe": "4h",
                        "timestamp": START,
                        "open": "1",
                        "high": "1",
                        "low": "1",
                        "close": "1",
                        "volume": "1",
                    }
                ],
            },
        }
    )
    assert overridden.series[0].source == "binance_spot"
    assert overridden.series[0].venue == "spot"
    raw = {
        "as_of_ms": as_of,
        "market_technicals": [
            {
                "source": "spot",
                "symbol": "BTCUSDT",
                "timeframe": "4h",
                "timestamp": START,
                "open": 1.25,
                "high": 2,
                "low": 1,
                "close": 1,
                "volume": 1,
            }
        ],
    }
    with pytest.raises(FilterError, match="bad_price") as exc:
        filter_market_payload(raw)
    assert "1.25" not in str(exc.value)


def test_forbidden_payloads_are_rejected_and_not_stored(tmp_path) -> None:
    store = open_trader_store(tmp_path / "market.sqlite")
    unlabeled = _payload(_series([_bar(0)]))
    unlabeled["series"][0].pop("source")  # type: ignore[union-attr]
    with pytest.raises(FilterError, match="unlabeled_source"):
        filter_market_payload(unlabeled)
    partner = _payload(_series([_bar(0)]))
    partner["partner_kyc"] = [{"email": SECRET, "passport": "X123"}]
    with pytest.raises(FilterError, match="forbidden_field:partner_kyc") as exc:
        accept_filtered_snapshot(partner)
    assert SECRET not in str(exc.value)
    assert "X123" not in str(exc.value)
    positions = _payload(_series([_bar(0)]))
    positions["positions"] = [{"symbol": "BTCUSDT", "qty": "1"}]
    with pytest.raises(FilterError, match="forbidden_field:positions"):
        filter_market_payload(positions)
    noted = _payload(_series([{**_bar(0), "note": SECRET}]))
    with pytest.raises(FilterError, match="forbidden_field:note") as note:
        filter_market_payload(noted)
    assert SECRET not in str(note.value)
    coded = _payload(_series([_bar(0)]))
    coded["series"][0]["bars"][0]["volume"] = "partner_kyc"  # type: ignore[index]
    with pytest.raises(FilterError, match="^forbidden_field$") as text:
        filter_market_payload(coded)
    assert "partner_kyc" not in str(text.value)
    assert store.get_klines("binance_spot", "BTCUSDT", "1h") == ()
    assert "partner" not in "".join(store.table_names())
    store.close()


def test_filter_rejects_bad_shapes_without_values() -> None:
    with pytest.raises(FilterError, match="payload_type") as kind:
        filter_market_payload([SECRET])
    assert SECRET not in str(kind.value)
    with pytest.raises(FilterError, match="missing_as_of"):
        filter_market_payload({"series": []})
    with pytest.raises(FilterError, match="missing_market"):
        filter_market_payload({"as_of_ms": 1})
    with pytest.raises(FilterError, match="bad_time"):
        filter_market_payload({"as_of_ms": True, "series": []})
    with pytest.raises(FilterError, match="bad_time"):
        filter_market_payload({"as_of_ms": -1, "series": []})
    with pytest.raises(FilterError, match="series_type"):
        filter_market_payload({"as_of_ms": 10, "series": {}})
    with pytest.raises(FilterError, match="series_type"):
        filter_market_payload({"as_of_ms": 10, "series": ["nope"]})
    with pytest.raises(FilterError, match="empty_series"):
        filter_market_payload(_payload(_series([])))
    with pytest.raises(FilterError, match="technicals_type"):
        filter_market_payload({"as_of_ms": 10, "market_technicals": {"source": "spot"}})
    with pytest.raises(FilterError, match="technicals_type"):
        filter_market_payload({"as_of_ms": 10, "market_technicals": SECRET})
    with pytest.raises(FilterError, match="undeclared_source") as source:
        filter_market_payload(_payload(_series([_bar(0)], source=SECRET)))
    assert SECRET not in str(source.value)
    with pytest.raises(FilterError, match="unlabeled_source"):
        filter_market_payload(_payload(_series([_bar(0)], source="")))
    with pytest.raises(FilterError, match="unlabeled_source"):
        blank = _payload(_series([_bar(0)]))
        blank["series"][0]["source"] = None  # type: ignore[index]
        filter_market_payload(blank)
    with pytest.raises(FilterError, match="undeclared_source"):
        filter_market_payload(
            {
                "as_of_ms": START + 5 * STEP,
                "market_technicals": {
                    "source": "",
                    "rows": [
                        {
                            "symbol": "BTCUSDT",
                            "timeframe": "1h",
                            "timestamp": START,
                            "open": "1",
                            "high": "1",
                            "low": "1",
                            "close": "1",
                            "volume": "1",
                        }
                    ],
                },
            }
        )
    with pytest.raises(FilterError, match="bad_symbol"):
        filter_market_payload(_payload(_series([_bar(0)], symbol="btcusdt")))
    with pytest.raises(FilterError, match="undeclared_interval"):
        filter_market_payload(_payload(_series([_bar(0)], interval="3m")))
    with pytest.raises(FilterError, match="bar_not_closed"):
        late = _bar(0)
        filter_market_payload(_payload(_series([late]), as_of=int(late["close_time"])))
    with pytest.raises(FilterError, match="bad_time"):
        broken = _bar(0)
        broken["close_time"] = broken["open_time"]
        filter_market_payload(_payload(_series([broken])))
    with pytest.raises(FilterError, match="bad_time"):
        flagged = _bar(0)
        flagged["close_time"] = True
        filter_market_payload(_payload(_series([flagged])))
    with pytest.raises(FilterError, match="bad_time"):
        text_time = _bar(0)
        text_time["close_time"] = "12"
        filter_market_payload(_payload(_series([text_time])))
    with pytest.raises(FilterError, match="bad_price"):
        priced = _bar(0)
        priced["low"] = "-1"
        filter_market_payload(_payload(_series([priced])))
    with pytest.raises(FilterError, match="bad_price"):
        wide = _bar(0)
        wide["high"] = "1"
        wide["low"] = "2"
        filter_market_payload(_payload(_series([wide])))
    with pytest.raises(FilterError, match="bad_price") as outside_open:
        opened = _bar(0)
        opened["open"] = "50"
        filter_market_payload(_payload(_series([opened])))
    assert "50" not in str(outside_open.value)
    with pytest.raises(FilterError, match="bad_price") as outside_close:
        closed = _bar(0)
        closed["close"] = "50"
        filter_market_payload(_payload(_series([closed])))
    assert "50" not in str(outside_close.value)
    with pytest.raises(FilterError, match="bad_price"):
        spaced = _bar(0)
        spaced["open"] = " 1"
        filter_market_payload(_payload(_series([spaced])))
    with pytest.raises(FilterError, match="bad_price"):
        filter_market_payload(_payload(_series([{**_bar(0), "open": "nope"}])))
    with pytest.raises(FilterError, match="bad_price"):
        filter_market_payload(_payload(_series([{**_bar(0), "volume": True}])))
    with pytest.raises(FilterError, match="unknown_field:color"):
        colored = _payload(_series([_bar(0)]))
        colored["series"][0]["color"] = "blue"  # type: ignore[index]
        filter_market_payload(colored)
    with pytest.raises(FilterError, match="unknown_field:color"):
        filter_market_payload(_payload(_series([{**_bar(0), "color": "blue"}])))
    with pytest.raises(FilterError, match="^unknown_field$") as unsafe:
        weird = _payload(_series([_bar(0)]))
        weird["leak token !!"] = SECRET
        filter_market_payload(weird)
    assert SECRET not in str(unsafe.value)
    with pytest.raises(FilterError, match="^forbidden_field$") as odd:
        filter_market_payload({1: SECRET, "as_of_ms": 1, "series": []})
    assert SECRET not in str(odd.value)
    with pytest.raises(FilterError, match="source_conflict"):
        conflict = _payload(_series([_bar(0)]))
        conflict["series"][0]["venue"] = "usdm_perp"  # type: ignore[index]
        filter_market_payload(conflict)
    with pytest.raises(FilterError, match="source_conflict"):
        kind = _payload(_series([_bar(0)], source="binance_usdm_perp_mark"))
        kind["series"][0]["price_kind"] = "trade"  # type: ignore[index]
        filter_market_payload(kind)
    with pytest.raises(FilterError, match="duplicate_series"):
        filter_market_payload(_payload(_series([_bar(0)]), _series([_bar(1)])))
    with pytest.raises(FilterError, match="bar_conflict"):
        filter_market_payload(_payload(_series([_bar(0), _bar(0, close="102")])))
    same = filter_market_payload(_payload(_series([_bar(0), _bar(0)])))
    assert len(same.series[0].bars) == 1
    with pytest.raises(FilterError, match="symbol_mismatch"):
        filter_market_payload(_payload(_series([_bar(0)]), symbols=["ETHUSDT"]))
    with pytest.raises(FilterError, match="symbols_type"):
        filter_market_payload(_payload(_series([_bar(0)]), symbols="BTCUSDT"))
    with pytest.raises(FilterError, match="bad_symbol"):
        filter_market_payload(_payload(_series([_bar(0)]), symbols=["btcusdt"]))
    with pytest.raises(FilterError, match="bad_bar"):
        filter_market_payload(_payload(_series(["nope"])))
    empty = filter_market_payload({"as_of_ms": 5, "series": []})
    assert empty.symbols == ()
    assert empty.series == ()
    assert filter_market_payload({"as_of_ms": 5, "market_technicals": []}).series == ()
    zero = _bar(0)
    zero["open"] = zero["high"] = zero["low"] = zero["close"] = zero["volume"] = "0"
    accepted = accept_filtered_snapshot(_payload(_series([zero]), symbols=["BTCUSDT"]))
    assert accepted.series[0].bars[0].open == Decimal("0")
    named = _payload(_series([_bar(0)], symbol="PARTNERUSDT"), symbols=["PARTNERUSDT"])
    assert accept_filtered_snapshot(named).symbols == ("PARTNERUSDT",)
    huge = _bar(0)
    huge["close"] = "1e10000"
    with pytest.raises(FilterError, match="bad_price"):
        filter_market_payload(_payload(_series([huge])))

    class _Boom(Decimal):
        def __float__(self) -> float:
            raise OverflowError("boom")

    with pytest.raises(FilterError, match="bad_price") as overflow:
        decimal_text(_Boom(1))
    assert "boom" not in str(overflow.value)


def test_table_conflicts_depth_and_derived_time(monkeypatch: pytest.MonkeyPatch) -> None:
    as_of = START + 5 * STEP
    row = {
        "symbol": "BTCUSDT",
        "timeframe": "1h",
        "timestamp": START,
        "open": "1",
        "high": "1",
        "low": "1",
        "close": "1",
        "volume": "1",
    }
    with pytest.raises(FilterError, match="source_conflict"):
        filter_market_payload(
            {
                "as_of_ms": as_of,
                "market_technicals": {"source": "spot", "venue": "usdm_perp", "rows": [row]},
            }
        )
    with pytest.raises(FilterError, match="source_conflict"):
        filter_market_payload(
            {
                "as_of_ms": as_of,
                "market_technicals": {"source": "spot", "rows": [{**row, "venue": "usdm_perp"}]},
            }
        )
    with pytest.raises(FilterError, match="bad_time"):
        filter_market_payload(
            {
                "as_of_ms": as_of,
                "market_technicals": [{"source": "spot", **row, "timestamp": True}],
            }
        )
    with pytest.raises(FilterError, match="bad_bar"):
        filter_market_payload({"as_of_ms": as_of, "market_technicals": ["nope"]})
    with pytest.raises(FilterError, match="unknown_field:color"):
        filter_market_payload(
            {"as_of_ms": as_of, "market_technicals": [{**row, "source": "spot", "color": "blue"}]}
        )
    with pytest.raises(FilterError, match="unknown_field:color"):
        filter_market_payload(
            {"as_of_ms": as_of, "market_technicals": {"source": "spot", "rows": [], "color": "blue"}}
        )
    with pytest.raises(FilterError, match="undeclared_interval"):
        filter_market_payload(
            {
                "as_of_ms": as_of,
                "market_technicals": [
                    {"source": "spot", **{key: value for key, value in row.items() if key != "timeframe"}}
                ],
            }
        )
    import jarvise_trader.filter as market_filter

    monkeypatch.setattr(market_filter, "MAX_DEPTH", 2)
    nested: dict[str, object] = {"as_of_ms": 1, "series": []}
    cursor = nested
    for _ in range(4):
        child: dict[str, object] = {}
        cursor["box"] = child
        cursor = child
    cursor["keep"] = SECRET
    with pytest.raises(FilterError, match="payload_too_deep") as deep:
        filter_market_payload(nested)
    assert SECRET not in str(deep.value)
    monkeypatch.setattr(market_filter, "MAX_LIST", 1)
    with pytest.raises(FilterError, match="payload_too_large"):
        filter_market_payload({"as_of_ms": 1, "series": [], "symbols": ["BTCUSDT", "ETHUSDT"]})


def test_caller_file_is_json_not_a_database(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_connect(*args: object, **kwargs: object) -> None:
        raise AssertionError("sqlite opened")

    monkeypatch.setattr(sqlite3, "connect", fail_connect)
    payload = _payload(_series([_bar(0)]))
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    market = accept_filtered_snapshot(path)
    assert market.symbols == ("BTCUSDT",)
    assert accept_filtered_snapshot(str(path)).series[0].symbol == "BTCUSDT"
    database = tmp_path / "jarvise.db"
    database.write_text(SECRET, encoding="utf-8")
    with pytest.raises(FilterError, match="refusing_database") as refused:
        accept_filtered_snapshot(database)
    assert SECRET not in str(refused.value)
    mixed = tmp_path / "Jarvise.DB"
    mixed.write_text(SECRET, encoding="utf-8")
    with pytest.raises(FilterError, match="refusing_database"):
        read_filtered_file(mixed)
    link = tmp_path / "linked.json"
    link.symlink_to(database)
    with pytest.raises(FilterError, match="refusing_database"):
        read_filtered_file(link)
    other = tmp_path / "market.db"
    other.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(FilterError, match="refusing_database") as suffix:
        read_filtered_file(other)
    assert "BTCUSDT" not in str(suffix.value)
    with pytest.raises(FilterError, match="payload_unreadable"):
        read_filtered_file(tmp_path / "missing.json")
    with pytest.raises(FilterError, match="payload_unreadable"):
        read_filtered_file(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(FilterError, match="payload_not_json"):
        read_filtered_file(bad)
    raw = tmp_path / "raw.json"
    raw.write_bytes(b"\xff")
    with pytest.raises(FilterError, match="payload_not_json"):
        read_filtered_file(raw)
    monkeypatch.setattr("jarvise_trader.filter.MAX_PAYLOAD_BYTES", 4)
    with pytest.raises(FilterError, match="payload_too_large") as large:
        read_filtered_file(path)
    assert SECRET not in str(large.value)

    def boom(self: Path) -> bytes:
        raise OSError(SECRET)

    monkeypatch.setattr(Path, "read_bytes", boom)
    small = tmp_path / "soon.json"
    small.write_text("{}", encoding="utf-8")
    with pytest.raises(FilterError, match="payload_unreadable") as unreadable:
        read_filtered_file(small)
    assert SECRET not in str(unreadable.value)


def test_build_merges_klines_and_persists(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_connect(*args: object, **kwargs: object) -> None:
        raise AssertionError("sqlite opened")

    monkeypatch.setattr(sqlite3, "connect", fail_connect)
    market = accept_filtered_snapshot(_payload(_series([_bar(0)], symbol="BTCUSDT")))
    extra = ClosedBar(
        "binance_usdm_perp_trade",
        "ETHUSDT",
        "1h",
        START,
        START + STEP - 1,
        "5",
        "6",
        "4",
        "5",
        "7",
    )
    built = build_market_snapshot(market, klines=(series_from_bars([extra]),))
    assert built.symbols == ("BTCUSDT", "ETHUSDT")
    assert "sqlite opened" not in built.snapshot_id
    monkeypatch.undo()
    store = open_trader_store(tmp_path / "market.sqlite")
    stored_id = persist_market_snapshot(store, built, stored_ms=99)
    loaded = store.load_snapshot(stored_id)
    assert loaded["snapshot_id"] == stored_id
    assert "positions" not in json.dumps(loaded)
    assert store.get_klines("binance_usdm_perp_trade", "ETHUSDT", "1h")[0].close == "5"
    assert persist_market_snapshot(store, built, stored_ms=100) == stored_id
    assert len(store.get_klines("binance_usdm_perp_trade", "ETHUSDT", "1h")) == 1
    empty = build_market_snapshot(FilteredMarket(as_of_ms=1, symbols=(), series=()))
    empty_id = persist_market_snapshot(store, empty, stored_ms=1)
    assert store.load_snapshot(empty_id)["series"] == []
    assert store.table_names() == ("klines", "market_snapshots", "schema_meta")
    store.close()


def test_merge_conflicts_and_edges() -> None:
    market = accept_filtered_snapshot({"as_of_ms": START + STEP, "series": []})
    bar = FilteredBar(
        START,
        START + STEP - 1,
        Decimal("1"),
        Decimal("2"),
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
    )
    later = FilteredBar(
        START,
        START + STEP - 1,
        Decimal("1"),
        Decimal("2"),
        Decimal("1"),
        Decimal("9"),
        Decimal("1"),
    )
    left = FilteredSeries("binance_spot", "spot", "trade", "BTCUSDT", "1h", (bar,))
    right = FilteredSeries("binance_spot", "spot", "trade", "BTCUSDT", "1h", (later,))
    with pytest.raises(SnapshotError, match="bar_conflict"):
        build_market_snapshot(market, klines=(left, right), now_ms=START + STEP)
    same = build_market_snapshot(market, klines=(left, left), now_ms=START + STEP)
    assert len(same.series) == 1
    assert len(same.series[0].bars) == 1
    mismatched = FilteredSeries("binance_spot", "usdm_perp", "trade", "BTCUSDT", "1h", (bar,))
    with pytest.raises(SnapshotError, match="source_conflict"):
        build_market_snapshot(market, klines=(left, mismatched), now_ms=START + STEP)
    alone = FilteredSeries("binance_spot", "usdm_perp", "trade", "BTCUSDT", "1h", (bar,))
    with pytest.raises(SnapshotError, match="source_conflict"):
        build_market_snapshot(market, klines=(alone,), now_ms=START + STEP)
    blank = FilteredSeries("", "spot", "trade", "BTCUSDT", "1h", (bar,))
    with pytest.raises(SnapshotError, match="undeclared_source"):
        build_market_snapshot(market, klines=(blank,), now_ms=START + STEP)
    hidden = FilteredSeries(SECRET, "spot", "trade", "BTCUSDT", "1h", (bar,))
    with pytest.raises(SnapshotError, match="undeclared_source") as unlabeled:
        build_market_snapshot(market, klines=(hidden,), now_ms=START + STEP)
    assert SECRET not in str(unlabeled.value)
    lowercase = FilteredSeries("binance_spot", "spot", "trade", "btcusdt", "1h", (bar,))
    with pytest.raises(SnapshotError, match="bad_symbol"):
        build_market_snapshot(market, klines=(lowercase,), now_ms=START + STEP)
    forming = FilteredBar(
        START + STEP,
        START + 2 * STEP - 1,
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
    )
    opened = FilteredSeries("binance_spot", "spot", "trade", "BTCUSDT", "1h", (forming,))
    with pytest.raises(SnapshotError, match="bar_not_closed"):
        build_market_snapshot(market, klines=(opened,), now_ms=START + STEP)
    wild = FilteredBar(
        START,
        START + 10 * STEP,
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
    )
    with pytest.raises(SnapshotError, match="bad_close_time"):
        build_market_snapshot(
            market,
            klines=(FilteredSeries("binance_spot", "spot", "trade", "BTCUSDT", "1h", (wild,)),),
            now_ms=START + STEP,
        )
    empty = FilteredSeries("binance_spot", "spot", "trade", "BTCUSDT", "1h", ())
    blank = build_market_snapshot(market, klines=(empty,), now_ms=START + STEP)
    assert blank.series[0].complete is False
    assert blank.series[0].stale is True
    assert blank.series[0].ema_fast == ()
    assert blank.body()["series"][0]["structure"]["last_high"] is None  # type: ignore[index]
    with pytest.raises(SnapshotError, match="bad_setting"):
        bad_interval = FilteredSeries("binance_spot", "spot", "trade", "BTCUSDT", "3m", (bar,))
        build_market_snapshot(market, klines=(bad_interval,), now_ms=START + STEP)
    with pytest.raises(SnapshotError, match="bad_setting"):
        build_market_snapshot(
            market,
            klines=(left,),
            settings=TraderSettings(MappingProxyType({"INDICATOR_BACKFILL_TFS": "15m"})),
            now_ms=START + STEP,
        )
    with pytest.raises(SnapshotError, match="market_type"):
        build_market_snapshot(object(), now_ms=1)  # type: ignore[arg-type]
    with pytest.raises(SnapshotError, match="settings_type"):
        build_market_snapshot(market, settings=object(), now_ms=1)  # type: ignore[arg-type]
    with pytest.raises(SnapshotError, match="klines_type") as text:
        build_market_snapshot(market, klines=SECRET, now_ms=1)  # type: ignore[arg-type]
    assert SECRET not in str(text.value)
    with pytest.raises(SnapshotError, match="klines_type"):
        build_market_snapshot(market, klines=[bar], now_ms=1)  # type: ignore[list-item]
    with pytest.raises(SnapshotError, match="bad_time"):
        build_market_snapshot(market, now_ms=True)  # type: ignore[arg-type]
    with pytest.raises(SnapshotError, match="empty_klines"):
        series_from_bars(())
    with pytest.raises(SnapshotError, match="empty_klines"):
        series_from_bars(SECRET)  # type: ignore[arg-type]
    with pytest.raises(SnapshotError, match="klines_type"):
        series_from_bars([object()])  # type: ignore[list-item]
    with pytest.raises(SnapshotError, match="klines_type"):
        series_from_bars(
            [
                ClosedBar("binance_spot", "BTCUSDT", "1h", START, START + 1, "1", "1", "1", "1", "1"),
                object(),  # type: ignore[list-item]
            ]
        )
    mixed = [
        ClosedBar("binance_spot", "BTCUSDT", "1h", START, START + 1, "1", "1", "1", "1", "1"),
        ClosedBar("binance_spot", "ETHUSDT", "1h", START, START + 1, "1", "1", "1", "1", "1"),
    ]
    with pytest.raises(SnapshotError, match="mixed_series"):
        series_from_bars(mixed)
    with pytest.raises(SnapshotError, match="undeclared_source") as unknown:
        series_from_bars([ClosedBar(SECRET, "BTCUSDT", "1h", START, START + 1, "1", "1", "1", "1", "1")])
    assert SECRET not in str(unknown.value)
    spot = series_from_bars(
        [ClosedBar("spot", "BTCUSDT", "1h", START, START + 1, "1.50", "2", "1", "2", "3")]
    )
    assert spot.venue == "spot"
    assert spot.bars[0].open == Decimal("1.50")
    huge = FilteredSeries(
        "binance_spot",
        "spot",
        "trade",
        "BTCUSDT",
        "1h",
        (
            FilteredBar(
                START,
                START + STEP - 1,
                Decimal("1"),
                Decimal("1e10000"),
                Decimal("1"),
                Decimal("1"),
                Decimal("1"),
            ),
        ),
    )
    with pytest.raises(SnapshotError, match="bad_price"):
        build_market_snapshot(market, klines=(huge,), now_ms=START + STEP)
    nan = FilteredSeries(
        "binance_spot",
        "spot",
        "trade",
        "BTCUSDT",
        "1h",
        (
            FilteredBar(
                START,
                START + STEP - 1,
                Decimal("1"),
                Decimal("NaN"),
                Decimal("1"),
                Decimal("1"),
                Decimal("1"),
            ),
        ),
    )
    with pytest.raises(SnapshotError, match="bad_price"):
        build_market_snapshot(market, klines=(nan,), now_ms=START + STEP)
    values = dict(load_trader_settings(None)._values)
    values["DATA_STALE_BARS"] = "x"
    with pytest.raises(SnapshotError, match="bad_setting"):
        build_market_snapshot(
            market,
            klines=(left,),
            settings=TraderSettings(MappingProxyType(values)),
            now_ms=START + STEP,
        )
    with pytest.raises(SnapshotError, match="market_type"):
        persist_market_snapshot(object(), object(), stored_ms=1)  # type: ignore[arg-type]
