"""Public klines: declared hosts, closed bars, cache, no network."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

import pytest
from envguard import strip_forbidden_process_env

from jarvise_trader.klines import KlineError, fetch_closed_klines
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import (
    SourceError,
    assert_public_request,
    bars_required,
    closed_window,
    pivot_n_for,
)
from jarvise_trader.store import open_trader_store

SECRET = "super-secret-value-do-not-echo"
NOW = 1_700_000_000_000


@pytest.fixture(autouse=True)
def _strip_forbidden_env(monkeypatch: pytest.MonkeyPatch) -> None:
    strip_forbidden_process_env(monkeypatch)


class Transport:
    def __init__(self, rows_for) -> None:  # type: ignore[no-untyped-def]
        self.calls: list[tuple[str, dict[str, str]]] = []
        self._rows_for = rows_for

    def __call__(self, url: str, params: Mapping[str, str]) -> object:
        self.calls.append((url, dict(params)))
        return self._rows_for(url, params)


def _step(interval: str) -> int:
    return {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}[
        interval
    ]


def _window(now_ms: int, interval: str, count: int) -> tuple[int, ...]:
    step = _step(interval)
    forming = now_ms - (now_ms % step)
    start = forming - count * step
    return tuple(start + index * step for index in range(count))


def _row(open_time: int, step: int, price: object = "10", close_time: int | None = None) -> list[object]:
    return [
        open_time,
        price,
        price,
        price,
        price,
        "5",
        open_time + step - 1 if close_time is None else close_time,
    ]


def _serve(interval: str, now_ms: int = NOW):  # type: ignore[no-untyped-def]
    step = _step(interval)

    def rows_for(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url
        cursor = int(params["startTime"])
        ask = int(params["limit"])
        return [_row(cursor + index * step, step) for index in range(ask)]

    return Transport(rows_for)


def test_default_fetch_lengths_follow_the_catalog(tmp_path) -> None:
    settings = load_trader_settings(None)
    expected = {"1m": 200, "5m": 200, "15m": 400, "1h": 400, "4h": 400, "1d": 400}
    for interval, count in expected.items():
        assert bars_required(interval, settings) == count
        transport = _serve(interval)
        bars = fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            interval,
            transport=transport,
            now_ms=NOW,
            settings=settings,
        )
        assert len(bars) == count
        assert len(transport.calls) == 1
        assert int(transport.calls[0][1]["limit"]) == count
        assert bars[-1].close_time < NOW


def test_short_timeframes_do_not_use_the_backfill_400(tmp_path) -> None:
    settings = load_trader_settings(
        {
            "HERMES_MIN_BARS_1H": "250",
            "HERMES_LOOKBACK_BARS_4H": "500",
        }
    )
    assert bars_required("5m", settings) == 250
    assert bars_required("1m", settings) == 250
    assert bars_required("4h", settings) == 500
    transport = _serve("5m")
    bars = fetch_closed_klines(
        "binance_usdm_perp_trade",
        "ETHUSDT",
        "5m",
        transport=transport,
        now_ms=NOW,
        settings=settings,
    )
    assert len(bars) == 250
    assert transport.calls[0][0] == "https://fapi.binance.com/fapi/v1/klines"


def test_closed_bar_is_cached_and_open_bar_is_not(tmp_path) -> None:
    step = _step("1h")
    expected = _window(NOW, "1h", 2)
    forming = expected[-1] + step

    def rows_for(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url
        cursor = int(params["startTime"])
        ask = int(params["limit"])
        rows = [_row(cursor + index * step, step) for index in range(ask)]
        rows.append(_row(expected[0] - step, step, price="4"))
        rows.append([forming, "77", "77", "77", "77", "77", forming + step - 1, SECRET])
        rows.append(_row(expected[0], step, price="10"))
        return rows

    transport = Transport(rows_for)
    store = open_trader_store(tmp_path / "market.sqlite")
    first = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        transport=transport,
        now_ms=NOW,
        store=store,
        limit=2,
    )
    assert [bar.open_time for bar in first] == list(expected)
    assert all(bar.open != "77" for bar in first)
    assert SECRET not in repr(first)
    cached = store.get_klines("binance_spot", "BTCUSDT", "1h")
    assert [bar.open_time for bar in cached] == list(expected)
    second = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        transport=transport,
        now_ms=NOW,
        store=store,
        limit=2,
    )
    assert second == first
    assert len(transport.calls) == 1
    store.close()


def test_in_window_row_with_a_short_close_is_rejected(tmp_path) -> None:
    step = _step("1h")
    expected = _window(NOW, "1h", 2)

    def rows_for(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [
            _row(expected[0], step),
            _row(expected[1], step, close_time=NOW),
        ]

    store = open_trader_store(tmp_path / "market.sqlite")
    with pytest.raises(KlineError, match="bad_close_time"):
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=Transport(rows_for),
            now_ms=NOW,
            store=store,
            limit=2,
        )
    assert store.get_klines("binance_spot", "BTCUSDT", "1h") == ()
    store.close()


def test_cache_live_prices_true_still_drops_the_open_candle(tmp_path) -> None:
    settings = load_trader_settings({"HERMES_CACHE_LIVE_PRICES": "true"})
    assert settings.CACHE_LIVE_PRICES is True
    step = _step("1m")
    expected = _window(NOW, "1m", 1)
    forming = expected[-1] + step

    def rows_for(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [_row(expected[0], step), _row(forming, step, price="99")]

    store = open_trader_store(tmp_path / "market.sqlite")
    bars = fetch_closed_klines(
        "binance_usdm_perp_mark",
        "SOLUSDT",
        "1m",
        transport=Transport(rows_for),
        now_ms=NOW,
        store=store,
        settings=settings,
        limit=1,
    )
    assert len(bars) == 1
    assert store.get_klines("binance_usdm_perp_mark", "SOLUSDT", "1m")[0].open_time == expected[0]
    assert bars[0].source == "binance_usdm_perp_mark"
    store.close()


def test_partial_and_unclosed_cache_refetch(tmp_path) -> None:
    step = _step("1h")
    expected = _window(NOW, "1h", 2)
    store = open_trader_store(tmp_path / "market.sqlite")
    from jarvise_trader.store import ClosedBar

    def cached(open_time: int, close_time: int) -> ClosedBar:
        return ClosedBar("binance_spot", "BTCUSDT", "1h", open_time, close_time, "1", "1", "1", "1", "1")

    store.upsert_klines([cached(expected[1], expected[1] + step - 1)], observed_ms=NOW)
    assert store._conn is not None
    store._conn.execute(
        """
        INSERT INTO klines (
            source, symbol, interval, open_time, close_time, open, high, low, close, volume
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("binance_spot", "BTCUSDT", "1h", expected[0], NOW, "1", "1", "1", "1", "1"),
    )
    store._conn.commit()
    transport = _serve("1h")
    bars = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        transport=transport,
        now_ms=NOW,
        store=store,
        limit=2,
    )
    assert len(bars) == 2
    assert len(transport.calls) == 1
    assert all(bar.close_time < NOW for bar in store.get_klines("binance_spot", "BTCUSDT", "1h"))
    assert store._conn is not None
    store._conn.execute("DELETE FROM klines WHERE open_time = ?", (expected[1],))
    store._conn.commit()
    calls_before = len(transport.calls)
    fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        transport=transport,
        now_ms=NOW,
        store=store,
        limit=2,
    )
    assert len(transport.calls) == calls_before + 1
    store.close()


def test_paging_stays_at_or_below_1000(tmp_path) -> None:
    transport = _serve("1m")
    store = open_trader_store(tmp_path / "market.sqlite")
    bars = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1m",
        transport=transport,
        now_ms=NOW,
        store=store,
        limit=1001,
    )
    assert [int(params["limit"]) for _url, params in transport.calls] == [1000, 1]
    assert len(bars) == 1001
    assert len(store.get_klines("binance_spot", "BTCUSDT", "1m")) == 1001
    spot = fetch_closed_klines(
        "binance_usdm_perp_trade",
        "BTCUSDT",
        "1m",
        transport=_serve("1m"),
        now_ms=NOW,
        store=store,
        limit=1,
    )
    assert spot[0].source == "binance_usdm_perp_trade"
    assert store.get_klines("binance_spot", "BTCUSDT", "1m")
    assert store.get_klines("binance_usdm_perp_trade", "BTCUSDT", "1m")
    store.close()


def test_short_or_gapped_series_fails_closed() -> None:
    step = _step("1h")
    expected = _window(NOW, "1h", 3)

    def short(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [_row(expected[0], step), _row(expected[2], step)]

    with pytest.raises(KlineError, match="incomplete_series"):
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=Transport(short),
            now_ms=NOW,
            limit=3,
        )
    partial = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        transport=Transport(short),
        now_ms=NOW,
        limit=3,
        allow_partial=True,
    )
    assert [bar.open_time for bar in partial] == [expected[0], expected[2]]


def test_consecutive_short_series_is_incomplete_unless_partial() -> None:
    """Fewer closed bars than ``limit``, with no hole, is still incomplete."""
    step = _step("1h")
    expected = _window(NOW, "1h", 3)

    def short(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [_row(expected[0], step), _row(expected[1], step)]

    with pytest.raises(KlineError, match="incomplete_series"):
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=Transport(short),
            now_ms=NOW,
            limit=3,
        )
    partial = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        transport=Transport(short),
        now_ms=NOW,
        limit=3,
        allow_partial=True,
    )
    assert [bar.open_time for bar in partial] == [expected[0], expected[1]]


@pytest.mark.parametrize("flag", [1, "yes"])
def test_allow_partial_rejects_a_non_bool_before_transport(flag: object) -> None:
    def boom(url: str, params: Mapping[str, str]) -> object:
        del url, params
        raise AssertionError("transport called")

    transport = Transport(boom)
    with pytest.raises(KlineError, match="bad_setting"):
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=transport,
            now_ms=NOW,
            limit=1,
            allow_partial=flag,  # type: ignore[arg-type]
        )
    assert transport.calls == []


def test_wrong_interval_row_is_rejected_when_partial_is_allowed() -> None:
    """A 1h-shaped row returned for a 4h request is not skipped."""
    hour = _step("1h")
    step = _step("4h")
    open_time = _window(NOW, "4h", 1)[0]

    def rows_for(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        bad = [open_time, "10", "11", "9", "10", "5", open_time + hour - 1]
        return [bad, _row(open_time, step)]

    with pytest.raises(KlineError, match="bad_close_time"):
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "4h",
            transport=Transport(rows_for),
            now_ms=NOW,
            limit=1,
            allow_partial=True,
        )


def test_short_page_empty_page_and_no_store(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    step = _step("1h")
    expected = _window(NOW, "1h", 4)

    def short(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [_row(expected[0], step), _row(expected[1], step, price=10)]

    bars = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        transport=Transport(short),
        now_ms=NOW,
        limit=4,
        allow_partial=True,
    )
    assert len(bars) == 2
    assert bars[1].open == "10"
    assert not (tmp_path / "data").exists()

    def empty(url: str, params: Mapping[str, str]) -> list[object]:
        del url, params
        return []

    store = open_trader_store(tmp_path / "market.sqlite")
    assert (
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=Transport(empty),
            now_ms=NOW,
            store=store,
            limit=2,
            allow_partial=True,
        )
        == ()
    )
    assert store.get_klines("binance_spot", "BTCUSDT", "1h") == ()
    store.close()


def test_duplicate_rows_and_stuck_cursor(tmp_path) -> None:
    step = _step("1h")
    expected = _window(NOW, "1h", 1)
    row = _row(expected[0], step)
    row[2] = "12"
    row[3] = "9"

    def identical(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [row, list(row)]

    bars = fetch_closed_klines(
        "binance_spot",
        "BTCUSDT",
        "1h",
        transport=Transport(identical),
        now_ms=NOW,
        limit=1,
    )
    assert len(bars) == 1
    changed = list(row)
    changed[4] = "11"

    def conflict(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [row, changed]

    with pytest.raises(KlineError, match="duplicate_open") as exc:
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=Transport(conflict),
            now_ms=NOW,
            limit=1,
        )
    assert SECRET not in str(exc.value)

    def stuck(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [[0, "1", "1", "1", "1", "1", step - 1]]

    assert (
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=Transport(stuck),
            now_ms=NOW,
            limit=2,
            allow_partial=True,
        )
        == ()
    )


def test_too_many_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvise_trader.klines.MAX_PAGES", 1)
    step = _step("1m")

    def one(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url
        cursor = int(params["startTime"])
        ask = int(params["limit"])
        # A full page of one closed open, so the window is not filled in one page.
        return [_row(cursor, step) for _ in range(ask)]

    with pytest.raises(KlineError, match="too many kline pages") as exc:
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1m",
            transport=Transport(one),
            now_ms=NOW,
            limit=3,
        )
    assert SECRET not in str(exc.value)


def test_malformed_rows_hide_payloads() -> None:
    def bad(url: str, params: Mapping[str, str]) -> object:
        del url, params
        return {"msg": SECRET}

    with pytest.raises(KlineError, match="malformed kline row") as exc:
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=Transport(bad), now_ms=NOW, limit=1)
    assert SECRET not in str(exc.value)

    def text(url: str, params: Mapping[str, str]) -> str:
        del url, params
        return SECRET

    with pytest.raises(KlineError, match="malformed kline row"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=Transport(text), now_ms=NOW, limit=1)

    def short(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [[1, 2, 3]]

    with pytest.raises(KlineError, match="malformed kline row"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=Transport(short), now_ms=NOW, limit=1)

    step = _step("1h")
    open_time = _window(NOW, "1h", 1)[0]
    close_time = open_time + step - 1

    def priced(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [[open_time, SECRET, "1", "1", "1", "1", close_time]]

    with pytest.raises(KlineError, match="kline price rejected") as price:
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=Transport(priced), now_ms=NOW, limit=1)
    assert SECRET not in str(price.value)

    def inverted(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [[open_time, "2", "1", "2", "2", "1", close_time]]

    with pytest.raises(KlineError, match="bad_price"):
        fetch_closed_klines(
            "binance_spot", "BTCUSDT", "1h", transport=Transport(inverted), now_ms=NOW, limit=1
        )

    def open_outside(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [[open_time, "50", "12", "9", "10", "1", close_time]]

    with pytest.raises(KlineError, match="bad_price") as opened:
        fetch_closed_klines(
            "binance_spot", "BTCUSDT", "1h", transport=Transport(open_outside), now_ms=NOW, limit=1
        )
    assert "50" not in str(opened.value)

    def close_outside(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [[open_time, "10", "12", "9", "50", "1", close_time]]

    with pytest.raises(KlineError, match="bad_price") as closed:
        fetch_closed_klines(
            "binance_spot", "BTCUSDT", "1h", transport=Transport(close_outside), now_ms=NOW, limit=1
        )
    assert "50" not in str(closed.value)

    def flagged(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [[True, "1", "1", "1", "1", "1", 2]]

    with pytest.raises(KlineError, match="bad_time"):
        fetch_closed_klines(
            "binance_spot", "BTCUSDT", "1h", transport=Transport(flagged), now_ms=NOW, limit=1
        )

    def text_time(url: str, params: Mapping[str, str]) -> list[list[object]]:
        del url, params
        return [["12x", "1", "1", "1", "1", "1", "13"]]

    with pytest.raises(KlineError, match="bad_time"):
        fetch_closed_klines(
            "binance_spot", "BTCUSDT", "1h", transport=Transport(text_time), now_ms=NOW, limit=1
        )


def test_transport_errors_drop_the_cause() -> None:
    def boom(url: str, params: Mapping[str, str]) -> object:
        del url, params
        raise RuntimeError(SECRET)

    with pytest.raises(KlineError, match="klines fetch failed") as exc:
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=Transport(boom), now_ms=NOW, limit=1)
    assert SECRET not in str(exc.value)
    assert exc.value.__cause__ is None


def test_fail_closed_before_transport() -> None:
    def boom(url: str, params: Mapping[str, str]) -> object:
        del url, params
        raise AssertionError("transport called")

    transport = Transport(boom)
    with pytest.raises(KlineError, match="undeclared kline source"):
        fetch_closed_klines(SECRET, "BTCUSDT", "1h", transport=transport, now_ms=NOW, limit=1)
    with pytest.raises(KlineError, match="bad_symbol"):
        fetch_closed_klines("binance_spot", "btcusdt", "1h", transport=transport, now_ms=NOW, limit=1)
    with pytest.raises(KlineError, match="undeclared interval"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "3m", transport=transport, now_ms=NOW, limit=1)
    with pytest.raises(KlineError, match="bad_time"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=transport, now_ms=True, limit=1)  # type: ignore[arg-type]
    with pytest.raises(KlineError, match="bad_time"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=transport, now_ms=-1, limit=1)
    with pytest.raises(KlineError, match="bad_time"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=transport, now_ms=1_000, limit=3)
    with pytest.raises(KlineError, match="bad_limit"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=transport, now_ms=NOW, limit=0)
    with pytest.raises(KlineError, match="bad_limit"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=transport, now_ms=NOW, limit=True)  # type: ignore[arg-type]
    with pytest.raises(KlineError, match="bad_limit"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=transport, now_ms=NOW, limit=10_001)
    with pytest.raises(KlineError, match="klines transport rejected"):
        fetch_closed_klines("binance_spot", "BTCUSDT", "1h", transport=SECRET, now_ms=NOW, limit=1)  # type: ignore[arg-type]
    with pytest.raises(KlineError, match="settings_type"):
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=transport,
            now_ms=NOW,
            settings=object(),  # type: ignore[arg-type]
            limit=1,
        )
    bad_flag = TraderSettings(MappingProxyType({"CACHE_LIVE_PRICES": "no"}))
    with pytest.raises(KlineError, match="bad_setting"):
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "1h",
            transport=transport,
            now_ms=NOW,
            settings=bad_flag,
            limit=1,
        )
    bad_rule = TraderSettings(
        MappingProxyType({"CACHE_LIVE_PRICES": False, "INDICATOR_BACKFILL_TFS": "nope"})
    )
    with pytest.raises(KlineError, match="bad_setting"):
        fetch_closed_klines(
            "binance_spot",
            "BTCUSDT",
            "15m",
            transport=transport,
            now_ms=NOW,
            settings=bad_rule,
        )
    assert transport.calls == []


def test_string_timestamps_and_mark_url() -> None:
    step = _step("1h")
    expected = _window(NOW, "1h", 1)

    def rows_for(url: str, params: Mapping[str, str]) -> list[list[object]]:
        assert url == "https://fapi.binance.com/fapi/v1/markPriceKlines"
        assert set(params) <= {"symbol", "interval", "limit", "startTime", "endTime"}
        assert "signature" not in params
        open_time = expected[0]
        return [[str(open_time), "1", "2", "1", "2", "3", str(open_time + step - 1)]]

    bars = fetch_closed_klines(
        "binance_usdm_perp_mark",
        "XRPUSDT",
        "1h",
        transport=Transport(rows_for),
        now_ms=NOW,
        limit=1,
    )
    assert bars[0].open == "1"
    assert bars[0].high == "2"
    assert bars[0].volume == "3"


def test_allowlist_rejects_without_echoing_the_url() -> None:
    valid = {"symbol": "BTCUSDT", "interval": "1h", "limit": "1"}
    with pytest.raises(SourceError, match="klines url rejected"):
        assert_public_request("http://api.binance.com/api/v3/klines", valid)
    with pytest.raises(SourceError, match="klines url rejected") as scheme:
        assert_public_request(f"http://api.binance.com/api/v3/klines?signature={SECRET}", {"limit": "1"})
    assert SECRET not in str(scheme.value)
    with pytest.raises(SourceError, match="klines url rejected") as user:
        assert_public_request(f"https://key:{SECRET}@api.binance.com/api/v3/klines", {"limit": "1"})
    assert SECRET not in str(user.value)
    with pytest.raises(SourceError, match="klines url rejected"):
        assert_public_request("https://api.binance.com/api/v3/klines?symbol=BTCUSDT", {"limit": "1"})
    with pytest.raises(SourceError, match="klines url rejected"):
        assert_public_request("https://api.binance.com/api/v3/klines#frag", {"limit": "1"})
    with pytest.raises(SourceError, match="undeclared klines host or path") as host:
        assert_public_request(f"https://evil.example/{SECRET}", {"limit": "1"})
    assert SECRET not in str(host.value)
    assert "evil.example" not in str(host.value)
    with pytest.raises(SourceError, match="undeclared klines host or path"):
        assert_public_request("https://api.binance.com/fapi/v1/klines", {"limit": "1"})
    with pytest.raises(SourceError, match="undeclared klines parameter") as extra:
        assert_public_request(
            "https://api.binance.com/api/v3/klines",
            {"symbol": "BTCUSDT", "interval": "1h", "limit": "1", "signature": SECRET},
        )
    assert SECRET not in str(extra.value)
    with pytest.raises(SourceError, match="klines limit rejected"):
        assert_public_request(
            "https://api.binance.com/api/v3/klines",
            {"symbol": "BTCUSDT", "interval": "1h", "limit": "1001"},
        )
    with pytest.raises(SourceError, match="klines limit rejected"):
        assert_public_request(
            "https://api.binance.com/api/v3/klines",
            {"symbol": "BTCUSDT", "interval": "1h", "limit": "0"},
        )
    with pytest.raises(SourceError, match="klines limit rejected"):
        assert_public_request(
            "https://api.binance.com/api/v3/klines",
            {"symbol": "BTCUSDT", "interval": "1h"},
        )
    with pytest.raises(SourceError, match="klines time rejected"):
        assert_public_request(
            "https://api.binance.com/api/v3/klines",
            {"symbol": "BTCUSDT", "interval": "1h", "limit": "1", "startTime": "-1"},
        )
    with pytest.raises(SourceError, match="bad_symbol"):
        assert_public_request(
            "https://api.binance.com/api/v3/klines",
            {"interval": "1h", "limit": "1"},
        )
    with pytest.raises(SourceError, match="bad_symbol"):
        assert_public_request(
            "https://api.binance.com/api/v3/klines",
            {"symbol": "btcusdt", "interval": "1h", "limit": "1"},
        )
    with pytest.raises(SourceError, match="undeclared interval"):
        assert_public_request(
            "https://api.binance.com/api/v3/klines",
            {"symbol": "BTCUSDT", "interval": "3m", "limit": "1"},
        )
    with pytest.raises(SourceError, match="klines url rejected"):
        assert_public_request(1, {"limit": "1"})  # type: ignore[arg-type]
    with pytest.raises(SourceError, match="klines url rejected") as port:
        assert_public_request("https://api.binance.com:8443/api/v3/klines", valid)
    assert "8443" not in str(port.value)
    assert "api.binance.com" not in str(port.value)
    with pytest.raises(SourceError, match="klines url rejected") as bad_port:
        assert_public_request("https://api.binance.com:not-a-port/api/v3/klines", valid)
    assert "not-a-port" not in str(bad_port.value)
    assert bad_port.value.__cause__ is None
    assert_public_request("https://api.binance.com:443/api/v3/klines", valid)
    assert_public_request(
        "https://fapi.binance.com/fapi/v1/markPriceKlines",
        {"symbol": "BTCUSDT", "interval": "1h", "limit": "1", "endTime": "10"},
    )


def test_bar_rules_and_pivots() -> None:
    settings = load_trader_settings(None)
    assert pivot_n_for("4h", settings) == 2
    assert pivot_n_for("1d", settings) == 2
    assert pivot_n_for("1h", settings) == 3
    assert pivot_n_for("5m", settings) == 3
    with pytest.raises(SourceError, match="undeclared interval"):
        bars_required("3m", settings)
    with pytest.raises(SourceError, match="settings_type"):
        bars_required("1h", object())  # type: ignore[arg-type]
    with pytest.raises(SourceError, match="settings_type"):
        pivot_n_for("1h", object())  # type: ignore[arg-type]
    with pytest.raises(SourceError, match="bad_time"):
        closed_window(True, "1m", 1)  # type: ignore[arg-type]
    with pytest.raises(SourceError, match="bad_limit"):
        closed_window(NOW, "1m", 0)
    assert bars_required("1h", load_trader_settings({"HERMES_MIN_BARS_1H": "6000"})) == 6000
    assert len(closed_window(NOW, "1h", 6000)) == 6000
    assert len(closed_window(NOW, "1h", 10_000)) == 10_000
    with pytest.raises(SourceError, match="bad_limit"):
        closed_window(NOW, "1h", 10_001)
    bad_list = TraderSettings(MappingProxyType({"INDICATOR_BACKFILL_TFS": "15m"}))
    with pytest.raises(SourceError, match="bad_setting"):
        bars_required("15m", bad_list)
    bad_item = TraderSettings(MappingProxyType({"INDICATOR_BACKFILL_TFS": ("15m", 1)}))
    with pytest.raises(SourceError, match="bad_setting"):
        bars_required("15m", bad_item)
    bad_min = TraderSettings(
        MappingProxyType(
            {
                "INDICATOR_BACKFILL_TFS": ("1d", "4h", "1h", "15m"),
                "EMA_SLOW": 200,
                "ADX_PERIOD": 14,
                "ATR_PERIOD": 14,
                "EMA200_HISTORY_BARS": 400,
                "INDICATOR_BACKFILL_PRE_BARS": 400,
                "MIN_BARS_4H": True,
                "LOOKBACK_BARS_4H": 150,
            }
        )
    )
    with pytest.raises(SourceError, match="bad_setting"):
        bars_required("4h", bad_min)
    with pytest.raises(SourceError, match="bad_setting"):
        pivot_n_for("1m", TraderSettings(MappingProxyType({"PIVOT_N_1H": "3"})))
