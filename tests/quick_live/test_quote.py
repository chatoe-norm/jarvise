"""Pure quote parser and spread thresholds (PR-4a-3). No socket."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.quick_live.quote import (
    PAXG_SYMBOL,
    QUICK_UNIVERSE,
    Thresholds,
    load_thresholds,
    parse_quotes,
    quote_flags,
    spread_invariant_reasons,
)
from jarvise_assist.quick_live.repo import clear_inert_override, set_inert_override

NOW = 1_700_000_000_000


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def bodies(symbols: tuple[str, ...] = QUICK_UNIVERSE, *, time_ms: int = NOW - 100) -> tuple[list, list, list]:
    book = [
        {"symbol": s, "bidPrice": "100", "bidQty": "1", "askPrice": "100.02", "askQty": "1", "time": time_ms}
        for s in symbols
    ]
    premium = [{"symbol": s, "markPrice": "100.01", "indexPrice": "100", "time": time_ms} for s in symbols]
    price = [{"symbol": s, "price": "100", "time": time_ms} for s in symbols]
    return book, premium, price


def test_universe_is_the_seven_majors_and_paxg() -> None:
    assert QUICK_UNIVERSE == (*ASSIST_SYMBOLS, "PAXGUSDT")
    assert len(QUICK_UNIVERSE) == 8


def test_all_symbol_bodies_give_one_quote_per_universe_symbol() -> None:
    book, premium, price = bodies()
    book.append({"symbol": "LTCUSDT", "bidPrice": "1", "askPrice": "1.1", "time": NOW})
    batch = parse_quotes(book, premium, price, now_ms=NOW, max_age_ms=3000)
    assert batch.errors == 0
    assert tuple(q.symbol for q in batch.quotes) == QUICK_UNIVERSE
    quote = batch.quotes[0]
    assert quote.bid == Decimal("100")
    assert quote.ask == Decimal("100.02")
    assert quote.spread_bps == Decimal("1.9998")
    assert quote.mark_last_dev_pct == Decimal("0.010000")
    assert quote.quote_age_ms == 100
    assert quote.stale is False


def test_single_symbol_objects_parse() -> None:
    book, premium, price = bodies(("ETHUSDT",))
    batch = parse_quotes(book[0], premium[0], price[0], now_ms=NOW, max_age_ms=3000, universe=("ETHUSDT",))
    assert [q.symbol for q in batch.quotes] == ["ETHUSDT"]
    assert batch.errors == 0


def test_stale_quote_is_flagged_not_dropped() -> None:
    book, premium, price = bodies(time_ms=NOW - 5000)
    batch = parse_quotes(book, premium, price, now_ms=NOW, max_age_ms=3000)
    assert len(batch.quotes) == 8
    assert all(q.stale and q.quote_age_ms == 5000 for q in batch.quotes)


def test_unknown_time_is_stale_and_future_time_is_age_zero() -> None:
    book, premium, price = bodies(("BTCUSDT", "ETHUSDT"))
    del book[0]["time"]
    book[1]["time"] = NOW + 500
    batch = parse_quotes(book, premium, price, now_ms=NOW, max_age_ms=3000, universe=("BTCUSDT", "ETHUSDT"))
    by = {q.symbol: q for q in batch.quotes}
    assert by["BTCUSDT"].quote_age_ms is None and by["BTCUSDT"].stale is True
    assert by["ETHUSDT"].quote_age_ms == 0 and by["ETHUSDT"].stale is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("bidPrice", "0"),
        ("bidPrice", "-1"),
        ("askPrice", "abc"),
        ("askPrice", 100.02),
        ("askPrice", "99"),
        ("askPrice", "NaN"),
        ("askPrice", "Infinity"),
    ],
)
def test_malformed_or_crossed_book_row_is_an_error_not_a_row(field: str, value: object) -> None:
    book, premium, price = bodies(("BTCUSDT", "ETHUSDT"))
    book[0][field] = value
    batch = parse_quotes(book, premium, price, now_ms=NOW, max_age_ms=3000, universe=("BTCUSDT", "ETHUSDT"))
    assert [q.symbol for q in batch.quotes] == ["ETHUSDT"]
    assert batch.errors == 1


def test_missing_mark_or_last_row_is_an_error() -> None:
    book, premium, price = bodies(("BTCUSDT", "ETHUSDT"))
    premium.pop(0)
    price[1]["price"] = None
    batch = parse_quotes(book, premium, price, now_ms=NOW, max_age_ms=3000, universe=("BTCUSDT", "ETHUSDT"))
    assert batch.quotes == ()
    assert batch.errors == 2


def test_non_list_body_and_junk_rows_count_errors() -> None:
    book, premium, price = bodies(("BTCUSDT",))
    premium.append("junk")
    premium.append({"symbol": 7})
    batch = parse_quotes(book, premium, None, now_ms=NOW, max_age_ms=3000, universe=("BTCUSDT",))
    assert batch.quotes == ()
    assert batch.errors == 4


def test_duplicate_symbol_row_is_an_error() -> None:
    book, premium, price = bodies(("BTCUSDT",))
    book.append(dict(book[0]))
    batch = parse_quotes(book, premium, price, now_ms=NOW, max_age_ms=3000, universe=("BTCUSDT",))
    assert batch.quotes == ()
    assert batch.errors == 2


def _thresholds() -> Thresholds:
    return Thresholds(
        spread_bps_major=Decimal("3"),
        spread_bps_paxg=Decimal("5"),
        spread_pct_of_stop=Decimal("5"),
        spread_hard_bps=Decimal("10"),
        mark_last_dev_pct=Decimal("0.15"),
        mark_last_dev_pct_paxg=Decimal("0.25"),
        quote_max_age_ms=3000,
    )


def test_flags_use_per_symbol_thresholds() -> None:
    th = _thresholds()
    four = Decimal("4")
    assert quote_flags(
        "BTCUSDT", spread_bps=four, mark_last_dev_pct=Decimal("0.1"), quote_age_ms=10, thresholds=th
    ) == ("spread",)
    assert (
        quote_flags(
            PAXG_SYMBOL, spread_bps=four, mark_last_dev_pct=Decimal("0.2"), quote_age_ms=10, thresholds=th
        )
        == ()
    )
    assert quote_flags(
        "BTCUSDT",
        spread_bps=Decimal("11"),
        mark_last_dev_pct=Decimal("0.2"),
        quote_age_ms=None,
        thresholds=th,
    ) == ("spread", "spread_hard", "mark_last", "stale")
    assert quote_flags(
        PAXG_SYMBOL,
        spread_bps=Decimal("5"),
        mark_last_dev_pct=Decimal("0.26"),
        quote_age_ms=3001,
        thresholds=th,
    ) == ("mark_last", "stale")


def test_thresholds_come_from_the_registry_and_overrides(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        assert load_thresholds(conn) == _thresholds()
        assert set_inert_override(conn, "quick_spread_bps_major", "2.5", NOW).ok
        assert set_inert_override(conn, "quick_mark_last_dev_pct_paxg", "0.3", NOW).ok
        loaded = load_thresholds(conn)
        assert loaded.spread_bps_major == Decimal("2.5")
        assert loaded.mark_last_dev_pct_paxg == Decimal("0.3")
    finally:
        conn.close()


def test_spread_invariant_pure() -> None:
    assert spread_invariant_reasons({}) == ()
    assert spread_invariant_reasons({"quick_spread_hard_bps": "4"}) == ("hard_bps",)
    assert spread_invariant_reasons({"quick_spread_bps_paxg": "12"}) == ("hard_bps",)
    assert spread_invariant_reasons({"quick_spread_bps_major": "10"}) == ()


def test_spread_invariant_refuses_set_and_clear(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        with pytest.raises(ValueError, match="^spread_invariant:hard_bps$"):
            set_inert_override(conn, "quick_spread_hard_bps", "4", NOW)
        with pytest.raises(ValueError, match="^spread_invariant"):
            set_inert_override(conn, "quick_spread_bps_major", "11", NOW)
        assert set_inert_override(conn, "quick_spread_hard_bps", "20", NOW).ok
        assert set_inert_override(conn, "quick_spread_bps_paxg", "15", NOW).ok
        with pytest.raises(ValueError, match="^spread_invariant"):
            clear_inert_override(conn, "quick_spread_hard_bps", NOW)
        rows = dict(conn.execute("SELECT key, value FROM assist_quick_inert_setting").fetchall())
        assert rows == {"quick_spread_hard_bps": "20", "quick_spread_bps_paxg": "15"}
    finally:
        conn.close()


def test_sampling_is_off_and_ranges_follow_spec() -> None:
    from jarvise_assist.quick_live.settings_inert import inert_by_name

    on = inert_by_name("quick_spread_sampling_on")
    assert on is not None and on.default == "off" and on.choices == ("on", "off")
    paxg = inert_by_name("quick_spread_bps_paxg")
    assert paxg is not None and (paxg.decimal_min, paxg.decimal_max, paxg.default) == ("0.5", "20", "5")
