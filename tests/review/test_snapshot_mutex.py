"""Majors mutex reads the account snapshot. A missing book stays cannot_assess."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from tests.jarvise_trader_s2b.test_account_snapshot import _issued, _position
from tests.review.support import cards_by_id, enabled_settings, insert_signal, open_review_db

from jarvise_ingest.db import upsert_market_technicals
from jarvise_review.bundle import H4_MS
from jarvise_review.job import prepare_review
from jarvise_trader.account_snapshot import write_account_snapshot

CARDS = cards_by_id("cards.json")


def _clocks(as_of: int) -> dict[str, int]:
    return {
        "balance": as_of,
        "positions": as_of - 2,
        "open_orders": as_of - 4,
        "algo_orders": as_of - 4,
        "symbol_config": as_of,
    }


def _publish(directory: Path, as_of: int, **overrides: object) -> None:
    directory.mkdir()
    built = _issued(
        written_at_ms=as_of,
        fetched_at_ms=_clocks(as_of),
        **overrides,
    )
    assert built.document is not None, built.reason
    write_account_snapshot(built, directory)
    directory.chmod(0o555)


def _settings(directory: Path) -> Any:
    return enabled_settings(
        ACCOUNT_SNAPSHOT_DIR=str(directory),
        ACCOUNT_SNAPSHOT_EXPECTED_UID=str(os.getuid()),
    )


def _load_klines(conn: Any, card: dict[str, Any]) -> None:
    mapping = {
        "symbol_4h": (str(card["symbol"]), "4h"),
        "symbol_1h": (str(card["symbol"]), "1h"),
        "btc_4h": ("BTCUSDT", "4h"),
        "btc_1h": ("BTCUSDT", "1h"),
    }
    rows: list[dict[str, object]] = []
    klines = card["klines"]
    for key, (symbol, timeframe) in mapping.items():
        for bar in klines[key]:
            rows.append(
                {
                    "symbol": symbol,
                    "timestamp": int(bar[0]),
                    "timeframe": timeframe,
                    "open": bar[1],
                    "high": bar[2],
                    "low": bar[3],
                    "close": bar[4],
                    "volume": bar[5],
                }
            )
    as_of = int(card["as_of_ms"])
    rows.append(
        {
            "symbol": str(card["symbol"]),
            "timestamp": as_of,
            "timeframe": "4h",
            "open": card["entry"],
            "high": card["entry"],
            "low": card["entry"],
            "close": card["entry"],
            "volume": 1,
        }
    )
    upsert_market_technicals(conn, rows)


def _signal(conn: Any, card: dict[str, Any]) -> int:
    as_of = int(card["as_of_ms"])
    insert_signal(
        conn,
        "major",
        sent_at_ms=as_of,
        symbol=str(card["symbol"]),
        side=str(card["side"]),
        entry=float(card["entry"]),
        stop=float(card["stop"]),
        target=float(card["tp"]),
    )
    _load_klines(conn, card)
    return as_of


def test_production_shaped_major_passes_with_a_fresh_snapshot(tmp_path: Path) -> None:
    card = CARDS["P1"]
    conn = open_review_db(tmp_path / "pass.db")
    directory = tmp_path / "book"
    try:
        as_of = _signal(conn, card)
        _publish(directory, as_of, position_rows=[], open_order_rows=[])
        prepared = prepare_review(conn, now_ms=as_of, settings=_settings(directory))
        assert prepared is not None
        assert prepared["bundle"]["verdict"] == "pass"
        assert "klines" not in "".join(prepared["bundle"]["missing"])
        last = max(bar[0] for bar in card["klines"]["symbol_4h"])
        assert last + H4_MS <= as_of
    finally:
        directory.chmod(0o755)
        conn.close()


def test_same_side_major_is_a_mutex_reject_not_cannot_assess(tmp_path: Path) -> None:
    card = CARDS["P1"]
    conn = open_review_db(tmp_path / "busy.db")
    directory = tmp_path / "book"
    try:
        as_of = _signal(conn, card)
        _publish(directory, as_of, position_rows=[_position()])
        prepared = prepare_review(conn, now_ms=as_of, settings=_settings(directory))
        assert prepared is not None
        assert prepared["bundle"]["verdict"] == "reject"
        assert "majors_mutex" in prepared["bundle"]["failing"]
    finally:
        directory.chmod(0o755)
        conn.close()


def test_stale_or_missing_snapshot_stays_cannot_assess(tmp_path: Path) -> None:
    card = CARDS["P1"]
    conn = open_review_db(tmp_path / "stale.db")
    directory = tmp_path / "book"
    try:
        as_of = _signal(conn, card)
        _publish(directory, as_of - 121_000, position_rows=[], open_order_rows=[])
        stale = prepare_review(conn, now_ms=as_of, settings=_settings(directory))
        assert stale is not None
        assert stale["bundle"]["verdict"] == "cannot_assess"
        assert any("account_snapshot" in item for item in stale["bundle"]["missing"])
    finally:
        directory.chmod(0o755)
        conn.close()

    bare = open_review_db(tmp_path / "missing.db")
    try:
        sent = int(card["as_of_ms"])
        insert_signal(
            bare,
            "major",
            sent_at_ms=sent,
            symbol=str(card["symbol"]),
            side=str(card["side"]),
            entry=float(card["entry"]),
            stop=float(card["stop"]),
            target=float(card["tp"]),
        )
        _load_klines(bare, card)
        missing = prepare_review(
            bare,
            now_ms=sent,
            settings=_settings(tmp_path / "absent"),
        )
        assert missing is not None
        assert missing["bundle"]["verdict"] == "cannot_assess"
    finally:
        bare.close()
