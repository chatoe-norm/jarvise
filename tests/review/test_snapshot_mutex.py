"""Majors mutex reads the account snapshot. A missing book stays cannot_assess."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import _issued, _position, _stop
from tests.review.support import (
    cards_by_id,
    enabled_settings,
    insert_signal,
    open_review_db,
    reviewer_settings,
)

from jarvise_ingest.db import upsert_market_technicals
from jarvise_review import snapshot as reviewer_snapshot
from jarvise_review.bundle import H4_MS, build_review_bundle
from jarvise_review.job import card_from_signal, prepare_review
from jarvise_trader import account_snapshot
from jarvise_trader.account import AccountContext, PendingExposure
from jarvise_trader.account_snapshot import AccountLoad, load_and_assess, write_account_snapshot

CARDS = cards_by_id("cards.json")


@pytest.mark.parametrize(
    ("card_id", "order_symbol", "orders_complete", "stale_publish", "mutex_pass"),
    [
        pytest.param("R3", "BNBUSDT", True, False, False, id="same-side-major"),
        pytest.param("P1", "BNBUSDT", True, False, True, id="opposite-side-major"),
        pytest.param("R3", "WLDUSDT", True, False, True, id="non-major"),
        pytest.param("R3", "BNBUSDT", False, False, None, id="incomplete-orders"),
        pytest.param("R3", "BNBUSDT", True, True, None, id="stale-publication"),
    ],
)
def test_unknown_risk_majors_mutex(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    card_id: str,
    order_symbol: str,
    orders_complete: bool,
    stale_publish: bool,
    mutex_pass: bool | None,
) -> None:
    card = CARDS[card_id]
    now = int(card["as_of_ms"])
    context = AccountContext(
        wallet_usdt=1000,
        available_usdt=900,
        as_of_ms=now,
        equity_as_of_ms=now,
        positions=(),
        complete=True,
        pending_orders=(PendingExposure(order_symbol, "short", 1, 100, now, reserved_margin_usdt=20),),
        orders_complete=orders_complete,
    )
    generated_at = now - 121_000 if stale_publish else now
    loaded = AccountLoad(context, "ok", generated_at)
    monkeypatch.setattr(account_snapshot, "load_account_context", lambda *_: loaded)
    monkeypatch.setattr(reviewer_snapshot, "default_snapshot_dir", lambda _: tmp_path)
    settings = reviewer_settings()
    assessment = load_and_assess(tmp_path, settings, now).assessment
    assert assessment.reason == "unknown_risk"
    assert assessment.snapshot_stale is stale_publish

    snapshot = reviewer_snapshot.read_majors_snapshot(settings, now)
    result = build_review_bundle({**card, "account_snapshot": snapshot}, settings)
    if mutex_pass is None:
        assert snapshot is None
        assert result["verdict"] == "cannot_assess"
    else:
        assert snapshot is not None
        assert result["verdict"] != "cannot_assess"
        assert result["checks"]["majors_mutex"]["pass"] is mutex_pass
        if not mutex_pass:
            assert result["verdict"] == "reject"
            assert "majors_mutex" in result["failing"]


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
        assert any(
            item.startswith("account_snapshot (needed for majors mutex): ")
            for item in missing["bundle"]["missing"]
        )
    finally:
        bare.close()


def test_missing_snapshot_file_names_missing_file(tmp_path: Path) -> None:
    card = CARDS["P1"]
    conn = open_review_db(tmp_path / "missing-file.db")
    directory = tmp_path / "empty-book"
    directory.mkdir()
    directory.chmod(0o555)
    try:
        as_of = _signal(conn, card)
        prepared = prepare_review(conn, now_ms=as_of, settings=_settings(directory))
        assert prepared is not None
        assert prepared["bundle"]["verdict"] == "cannot_assess"
        assert "account_snapshot (needed for majors mutex): missing_file" in prepared["bundle"]["missing"]
    finally:
        directory.chmod(0o755)
        conn.close()


def test_incomplete_snapshot_stays_none_and_missing_line_carries_the_code(tmp_path: Path) -> None:
    card = CARDS["P1"]
    conn = open_review_db(tmp_path / "incomplete.db")
    directory = tmp_path / "book"
    try:
        as_of = _signal(conn, card)
        _publish(
            directory,
            as_of,
            position_rows=[_position()],
            open_order_rows=[_stop(type="STOP", stopPrice="49000", price="50000")],
        )
        settings = _settings(directory)
        snapshot, problem = reviewer_snapshot.read_majors_book(settings, as_of)
        assert snapshot is None
        assert reviewer_snapshot.read_majors_snapshot(settings, as_of) is None
        assert problem == "unverified_stop_type"
        row = dict(conn.execute("SELECT * FROM assist_signal WHERE id='major'").fetchone())
        built_card = card_from_signal(conn, row, settings, now_ms=as_of)
        assert built_card["account_snapshot"] is None
        assert built_card["account_snapshot_problem"] == "unverified_stop_type"
        prepared = prepare_review(conn, now_ms=as_of, settings=settings)
        assert prepared is not None
        assert prepared["bundle"]["verdict"] == "cannot_assess"
        assert (
            "account_snapshot (needed for majors mutex): unverified_stop_type"
            in prepared["bundle"]["missing"]
        )
    finally:
        directory.chmod(0o755)
        conn.close()


def test_stale_snapshot_missing_line_names_snapshot_stale(tmp_path: Path) -> None:
    card = CARDS["P1"]
    conn = open_review_db(tmp_path / "stale-code.db")
    directory = tmp_path / "book"
    try:
        as_of = _signal(conn, card)
        _publish(directory, as_of - 121_000, position_rows=[], open_order_rows=[])
        prepared = prepare_review(conn, now_ms=as_of, settings=_settings(directory))
        assert prepared is not None
        assert prepared["bundle"]["verdict"] == "cannot_assess"
        assert "account_snapshot (needed for majors mutex): snapshot_stale" in prepared["bundle"]["missing"]
    finally:
        directory.chmod(0o755)
        conn.close()
