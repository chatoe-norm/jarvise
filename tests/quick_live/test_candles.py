"""Closed-candle reader (PR-4a-3, spec §3.5.11). Library only. No socket."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import Clock, connect

from jarvise_assist.quick_live.candles import (
    INTERVAL_MS,
    CandleSettings,
    closed_candles,
    load_candle_settings,
    read_closed_candles,
)
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.transport import DEMO_FAPI_BASE, QuickTransport

SETTINGS = CandleSettings(close_grace_s=2, max_age_mult=2, read_limit=50)
BASE = 1_700_000_000_000 - (1_700_000_000_000 % 14_400_000)


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def kline(open_ms: int, step: int, *, close: str = "101") -> list[Any]:
    return [open_ms, "100", "102", "99", close, "10", open_ms + step - 1, "1000", 5, "1", "100", "0"]


def series(step: int, count: int, *, start: int = BASE) -> list[list[Any]]:
    return [kline(start + i * step, step) for i in range(count)]


def test_supported_intervals_are_exactly_the_six() -> None:
    assert tuple(INTERVAL_MS) == ("1m", "3m", "5m", "15m", "1h", "4h")
    for bad in ("1d", "30m", "2h", ""):
        with pytest.raises(ValueError, match="interval"):
            closed_candles([], bad, server_now_ms=BASE, settings=SETTINGS)


@pytest.mark.parametrize("interval", list(INTERVAL_MS))
def test_every_interval_keeps_closed_bars_only(interval: str) -> None:
    step = INTERVAL_MS[interval]
    body = series(step, 4)
    # The 4th bar is still open: now is inside it.
    now = BASE + 3 * step + step // 2
    out = closed_candles(body, interval, server_now_ms=now, settings=SETTINGS)
    assert out.status == "ok"
    assert [bar.open_ms for bar in out.bars] == [BASE, BASE + step, BASE + 2 * step]


def test_grace_keeps_a_just_closed_bar_out() -> None:
    step = INTERVAL_MS["1m"]
    body = series(step, 3)
    close_of_last = BASE + 3 * step - 1
    inside = closed_candles(body, "1m", server_now_ms=close_of_last + 1_999, settings=SETTINGS)
    assert [bar.open_ms for bar in inside.bars] == [BASE, BASE + step]
    after = closed_candles(body, "1m", server_now_ms=close_of_last + 2_000, settings=SETTINGS)
    assert [bar.open_ms for bar in after.bars] == [BASE, BASE + step, BASE + 2 * step]


def test_missing_bar_is_stale_and_never_filled() -> None:
    step = INTERVAL_MS["5m"]
    body = series(step, 5)
    del body[2]
    out = closed_candles(body, "5m", server_now_ms=BASE + 5 * step + 5_000, settings=SETTINGS)
    assert out.status == "stale" and out.reason == "gap"
    assert len(out.bars) == 4


def test_old_series_is_stale() -> None:
    step = INTERVAL_MS["15m"]
    body = series(step, 3)
    newest_close = BASE + 3 * step - 1
    fresh = closed_candles(body, "15m", server_now_ms=newest_close + 2 * step, settings=SETTINGS)
    assert fresh.status == "ok"
    old = closed_candles(body, "15m", server_now_ms=newest_close + 2 * step + 1, settings=SETTINGS)
    assert old.status == "stale" and old.reason == "old"


def test_no_closed_bar_is_stale() -> None:
    step = INTERVAL_MS["1h"]
    out = closed_candles(series(step, 1), "1h", server_now_ms=BASE + 10, settings=SETTINGS)
    assert out.status == "stale" and out.reason == "no_closed_bar"
    empty = closed_candles([], "1h", server_now_ms=BASE, settings=SETTINGS)
    assert empty.status == "stale"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda row: row.__setitem__(6, row[6] + 1),
        lambda row: row.__setitem__(0, "x"),
        lambda row: row.__setitem__(4, 101.0),
        lambda row: row.__setitem__(2, "98"),
        lambda row: row.__setitem__(5, "-1"),
        lambda row: row.__setitem__(3, "0"),
        lambda row: row.__delitem__(slice(5, None)),
    ],
)
def test_malformed_rows_are_errors(mutate: Any) -> None:
    step = INTERVAL_MS["1m"]
    body = series(step, 3)
    mutate(body[1])
    out = closed_candles(body, "1m", server_now_ms=BASE + 10 * step, settings=SETTINGS)
    assert out.status == "error" and out.bars == ()


def test_out_of_order_and_non_list_are_errors() -> None:
    step = INTERVAL_MS["1m"]
    body = series(step, 3)
    body[1], body[2] = body[2], body[1]
    assert closed_candles(body, "1m", server_now_ms=BASE + 10 * step, settings=SETTINGS).reason == "order"
    assert closed_candles({"code": -1}, "1m", server_now_ms=BASE, settings=SETTINGS).status == "error"


def _transport(handler: Any, tmp_path: Path) -> QuickTransport:
    clock = Clock(BASE, 0)
    return QuickTransport(
        base_url=DEMO_FAPI_BASE,
        client=httpx.Client(transport=httpx.MockTransport(handler), trust_env=False),
        venue="demo",
        conn=connect(tmp_path),
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )


def test_reader_uses_the_futures_path_and_honours_the_limit(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    step = INTERVAL_MS["3m"]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=series(step, 3))

    reader = _transport(handler, tmp_path)
    out = read_closed_candles(
        reader,
        "BTCUSDT",
        "3m",
        server_now_ms=BASE + 3 * step + 5_000,
        settings=CandleSettings(close_grace_s=2, max_age_mult=2, read_limit=7),
    )
    assert out.status == "ok" and len(out.bars) == 3
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/fapi/v1/klines"
    assert "/api/v3" not in str(request.url)
    assert dict(parse_qsl(request.url.query.decode("ascii"))) == {
        "interval": "3m",
        "limit": "7",
        "symbol": "BTCUSDT",
    }
    assert "x-mbx-apikey" not in {k.lower() for k in request.headers}


def test_reader_error_is_an_error_result(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"code": -1000, "msg": "boom"})

    out = read_closed_candles(
        _transport(handler, tmp_path), "ETHUSDT", "1m", server_now_ms=BASE, settings=SETTINGS
    )
    assert out.status == "error" and out.reason.startswith("read:")
    with pytest.raises(ValueError, match="symbol"):
        read_closed_candles(_transport(handler, tmp_path), "eth", "1m", server_now_ms=BASE, settings=SETTINGS)


def test_settings_come_from_the_registry(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        assert load_candle_settings(conn) == SETTINGS
        assert set_inert_override(conn, "quick_candle_read_limit", "120", BASE).ok
        assert load_candle_settings(conn).read_limit == 120
    finally:
        conn.close()


def test_candles_has_one_production_caller() -> None:
    # PR-5b: the time stop and the post-fill ATR are the only readers of closed candles.
    root = Path(__file__).resolve().parents[2] / "src"
    users = [
        path.name
        for path in root.rglob("*.py")
        if path.name != "candles.py" and "quick_live.candles" in path.read_text(encoding="utf-8")
    ]
    assert users == ["protect_manage.py"]


def test_zero_volume_bar_is_kept() -> None:
    step = INTERVAL_MS["1m"]
    body = series(step, 3)
    body[1][5] = "0"
    out = closed_candles(body, "1m", server_now_ms=BASE + 10 * step, settings=SETTINGS)
    assert out.status != "error" and len(out.bars) == 3


@pytest.mark.parametrize("raw", ["1E+999999999", "1" * 41])
def test_huge_candle_value_is_an_error(raw: str) -> None:
    step = INTERVAL_MS["1m"]
    body = series(step, 3)
    body[1][5] = raw
    out = closed_candles(body, "1m", server_now_ms=BASE + 10 * step, settings=SETTINGS)
    assert out.status == "error"
