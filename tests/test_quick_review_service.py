"""QM-1 read-only Quick review and preview. No writes, no trade client."""

from __future__ import annotations

import ast
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_review_service import (
    REVIEW_MARGIN_HARD_BLOCK_PCT,
    REVIEW_RISK_CAP_PCT,
    REVIEW_STREAK_DEFAULT,
    ReviewPolicy,
    preview_order,
    review_symbol,
)
from jarvise_ingest.db import open_db, schema_version

_SOURCE = Path(__file__).resolve().parents[1] / "src" / "jarvise_assist" / "quick_review_service.py"
# 2026-12-19 12:00:00 UTC
_NOW = 1_766_145_600_000


@dataclass
class FakeReader:
    wallet: Decimal = Decimal("10000")
    available: Decimal = Decimal("10000")
    mark: Decimal = Decimal("100")
    positions: list[Any] | None = None
    orders: list[dict[str, Any]] | None = None
    constructed_trade_client: int = 0

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self.wallet, self.available

    def position_risk(self, *, symbol: str | None = None) -> list[Any]:
        rows = list(self.positions or [])
        if symbol is None:
            return rows
        return [row for row in rows if str(getattr(row, "symbol", "")).upper() == symbol.upper()]

    def mark_price(self, symbol: str) -> Decimal:
        del symbol
        return self.mark

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        del symbol
        return SymbolFilters(
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5"),
            tick_size=Decimal("0.01"),
        )

    def open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        del symbol
        return list(self.orders or [])


def _pos(
    symbol: str,
    *,
    margin: Decimal,
    qty: Decimal = Decimal("1"),
    side: str = "long",
) -> FuturesPosition:
    amt = qty if side == "long" else -qty
    return FuturesPosition(
        symbol=symbol,
        position_side="BOTH",
        position_amt=amt,
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        position_initial_margin=margin,
    )


def _seed_candles(conn: sqlite3.Connection, symbol: str, *, include_1h: bool = True) -> None:
    step_4h = 14_400_000
    step_1h = 3_600_000
    start_4h = _NOW - 80 * step_4h
    for i in range(80):
        ts = start_4h + i * step_4h
        px = 100 + (i % 7)
        conn.execute(
            """
            INSERT OR REPLACE INTO market_technicals
            (symbol, timestamp, timeframe, open, high, low, close, volume)
            VALUES (?, ?, '4h', ?, ?, ?, ?, 10)
            """,
            (symbol, ts, px, px + 1, px - 1, px),
        )
    if include_1h:
        start_1h = _NOW - 80 * step_1h
        for i in range(80):
            ts = start_1h + i * step_1h
            px = 100 + (i % 5)
            conn.execute(
                """
                INSERT OR REPLACE INTO market_technicals
                (symbol, timestamp, timeframe, open, high, low, close, volume)
                VALUES (?, ?, '1h', ?, ?, ?, ?, 10)
                """,
                (symbol, ts, px, px + 1, px - 1, px),
            )
    if symbol != "BTCUSDT":
        _seed_candles(conn, "BTCUSDT", include_1h=True)


def _db(tmp_path: Path, *, cap: str = "5.0", risk: str = "0.5") -> Path:
    path = tmp_path / "jarvise.db"
    conn = open_db(path)
    try:
        conn.execute(
            "UPDATE assist_quick_settings SET risk_pct=?, cap_pct=? WHERE id=1",
            (float(risk), float(cap)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_max_leverage', '5', ?)",
            (_NOW,),
        )
        _seed_candles(conn, "BTCUSDT")
        conn.commit()
    finally:
        conn.close()
    return path


def _raise_live_caps(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE assist_quick_settings SET cap_pct=5.0 WHERE id=1")
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
            ("quick_max_concurrent", "5", _NOW),
        )
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
            ("quick_group_same_dir_cap", "3", _NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_intent(path: Path, intent_id: str, symbol: str, side: str, *, state: str = "OPEN") -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES (?, 'paper', 'fp', ?, 'scan', ?, 0, ?)
            """,
            (intent_id, symbol, state, _NOW),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES (?, 'paper', 'fp', ?, ?, '0.01', '1', '2', 1, '1', 1, ?)
            """,
            (intent_id, symbol, side, _NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _preview(path: Path, **kwargs: Any) -> dict[str, Any]:
    reader = kwargs.pop("reader", FakeReader())
    kwargs.setdefault("leverage", 5)
    return preview_order(
        path,
        kwargs.pop("symbol", "BTCUSDT"),
        kwargs.pop("side", "long"),
        entry=kwargs.pop("entry", Decimal("100")),
        stop=kwargs.pop("stop", Decimal("99")),
        reader=reader,
        now_ms=_NOW,
        **kwargs,
    )


def test_service_does_not_import_quick_live_or_trade_client() -> None:
    text = _SOURCE.read_text(encoding="utf-8")
    assert "jarvise_assist.quick_live" not in text
    assert "from jarvise_assist.execute import" not in text
    assert "open_db(" not in text
    assert "ensure_settings(" not in text
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "quick_live" not in node.module


def test_authorizer_denies_writes_and_user_version_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _db(tmp_path)
    before = sqlite3.connect(path)
    version = schema_version(before)
    before.close()
    writes: list[int] = []

    def authorizer(action: int, *_args: object) -> int:
        denied = {
            sqlite3.SQLITE_INSERT,
            sqlite3.SQLITE_UPDATE,
            sqlite3.SQLITE_DELETE,
            sqlite3.SQLITE_CREATE_TABLE,
            sqlite3.SQLITE_DROP_TABLE,
            sqlite3.SQLITE_ALTER_TABLE,
        }
        if action in denied:
            writes.append(action)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    real_connect = sqlite3.connect

    def wrapped(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        conn.set_authorizer(authorizer)
        return conn

    monkeypatch.setattr(sqlite3, "connect", wrapped)
    trade_calls = {"n": 0}

    def boom(*_a: object, **_k: object) -> None:
        trade_calls["n"] += 1
        raise AssertionError("trade client constructed")

    monkeypatch.setattr("jarvise_assist.execute.build_trade_client", boom, raising=False)
    result = review_symbol(
        path,
        "BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        leverage=5,
        reader=FakeReader(),
        now_ms=_NOW,
    )
    assert writes == []
    assert trade_calls["n"] == 0
    after = real_connect(path)
    try:
        assert schema_version(after) == version
    finally:
        after.close()
    assert result["decision"] in {"pass", "fail", "stale", "unavailable"}
    assert result["preview"] is not None
    assert result["preview"]["margin_mode"] == "ISOLATED"
    assert result["preview"]["tif"] == "GTC"


def test_missing_settings_row_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "empty.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE assist_settings (id INTEGER PRIMARY KEY, risk_pct REAL, enabled INTEGER)")
    conn.commit()
    conn.close()
    result = review_symbol(path, "BTCUSDT", side="long", stop=Decimal("99"), reader=FakeReader(), now_ms=_NOW)
    assert result["decision"] == "unavailable"
    assert result["preview"] is None


def test_review_risk_cap_3_percent_boundary(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_settings SET risk_pct=3.0 WHERE id=1")
    conn.commit()
    conn.close()
    reader = FakeReader(wallet=Decimal("10000"), available=Decimal("10000"))
    base = _preview(path, reader=reader, risk_pct=Decimal("0.5"))
    assert base["can_submit"] is True
    new_risk = abs(Decimal(str(base["entry"])) - Decimal(str(base["sl"]))) * Decimal(str(base["size"]))
    wallet = Decimal("10000")

    def _set_open(risk: Decimal) -> None:
        conn = sqlite3.connect(path)
        conn.execute("DELETE FROM assist_quick_trade WHERE id='t-open'")
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, risk_usdt, status)
            VALUES ('t-open', 'r-open', 'ETHUSDT', 'long', ?, 'open')
            """,
            (float(risk),),
        )
        conn.commit()
        conn.close()

    _set_open(wallet * Decimal("3.00") / Decimal("100") - new_risk)
    at_cap = _preview(path, reader=reader, risk_pct=Decimal("0.5"))
    assert "review_risk_cap" not in {row["code"] for row in at_cap["blocks"]}

    _set_open(wallet * Decimal("3.01") / Decimal("100") - new_risk)
    over = _preview(path, reader=reader, risk_pct=Decimal("0.5"))
    assert over["can_submit"] is False
    assert "review_risk_cap" in {row["code"] for row in over["blocks"]}


def test_custom_review_risk_cap_above_3(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_settings SET risk_pct=3.0 WHERE id=1")
    conn.execute(
        """
        INSERT INTO assist_quick_trade
        (id, registration_id, symbol, side, risk_usdt, status)
        VALUES ('t-open', 'r-open', 'ETHUSDT', 'long', 300, 'open')
        """
    )
    conn.commit()
    conn.close()
    blocked = _preview(path, reader=FakeReader(), risk_pct=Decimal("0.5"))
    assert "review_risk_cap" in {row["code"] for row in blocked["blocks"]}
    allowed = _preview(
        path,
        reader=FakeReader(),
        risk_pct=Decimal("0.5"),
        policy=ReviewPolicy(risk_cap_pct=Decimal("4.0")),
    )
    assert "review_risk_cap" not in {row["code"] for row in allowed["blocks"]}
    assert REVIEW_RISK_CAP_PCT == Decimal("3.0")


def test_portfolio_cap_still_binds_when_review_cap_is_higher(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_settings SET risk_pct=0.5 WHERE id=1")
    conn.commit()
    conn.close()
    # Main 0.5% → portfolio cap 1.0%. A 0.5% new quick plus existing main-sized risk can trip it.
    reader = FakeReader(
        positions=[_pos("ETHUSDT", margin=Decimal("10"), qty=Decimal("2"))],
    )
    result = _preview(
        path,
        reader=reader,
        risk_pct=Decimal("2.0"),
        policy=ReviewPolicy(risk_cap_pct=Decimal("5.0")),
    )
    codes = {row["code"] for row in result["blocks"]}
    assert "portfolio_cap" in codes or result["can_submit"] is False


def test_per_trade_risk_max_2_percent(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(path, risk_pct=Decimal("2.5"), policy=ReviewPolicy(risk_cap_pct=Decimal("5.0")))
    assert result["can_submit"] is False
    assert "per_trade_risk" in {row["code"] for row in result["blocks"]}


def test_margin_hard_block_40_pass_and_40_01(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    wallet = Decimal("10000")
    # Existing margin 4000 → 40.00% before the new order. New order adds more, so
    # use existing 0 and size the new order by choosing wallet vs computed margin.
    base = _preview(path, reader=FakeReader(wallet=wallet, available=wallet), leverage=5)
    assert base["size"] is not None
    new_margin = Decimal(str(base["margin"]))
    # Set existing so existing + new = 40.00% of wallet.
    target = wallet * REVIEW_MARGIN_HARD_BLOCK_PCT / Decimal("100")
    existing_pass = target - new_margin
    existing_block = target - new_margin + (wallet * Decimal("0.0001"))  # +0.01 percentage point
    pass_reader = FakeReader(
        wallet=wallet,
        available=wallet,
        positions=[_pos("ETHUSDT", margin=existing_pass)],
    )
    block_reader = FakeReader(
        wallet=wallet,
        available=wallet,
        positions=[_pos("ETHUSDT", margin=existing_block)],
    )
    passed = _preview(path, reader=pass_reader, leverage=5)
    blocked = _preview(path, reader=block_reader, leverage=5)
    assert passed["size"] == base["size"]
    assert blocked["size"] == base["size"]
    assert "margin_hard_block" not in {row["code"] for row in passed["blocks"]}
    assert "margin_hard_block" in {row["code"] for row in blocked["blocks"]}
    assert blocked["can_submit"] is False


def test_bot_quick_count_two_vs_three_and_ignores_main(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_intent(path, "qi-1", "ETHUSDT", "long")
    _insert_intent(path, "qi-2", "SOLUSDT", "short")
    two = _preview(path, policy=ReviewPolicy(open_position_cap=2))
    assert "open_positions" not in {row["code"] for row in two["blocks"]}
    _insert_intent(path, "qi-3", "BNBUSDT", "long")
    three = _preview(path)
    assert "open_positions" in {row["code"] for row in three["blocks"]}
    # Main/manual position on another symbol is ignored by the Bot Quick count.
    main_dir = tmp_path / "main"
    main_dir.mkdir()
    path2 = _db(main_dir, cap="5.0")
    _raise_live_caps(path2)
    main_only = _preview(
        path2,
        reader=FakeReader(positions=[_pos("ETHUSDT", margin=Decimal("10"))]),
    )
    assert "open_positions" not in {row["code"] for row in main_only["blocks"]}
    assert "max_concurrent" not in {row["code"] for row in main_only["blocks"]}


def test_working_limit_counts_toward_bot_quick_book(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_intent(path, "qi-1", "ETHUSDT", "long")
    _insert_intent(path, "qi-2", "SOLUSDT", "short")
    conn = sqlite3.connect(path)
    conn.execute(
        """
        INSERT INTO assist_quick_intent
        (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
        VALUES ('qi-w', 'paper', 'fp', 'XRPUSDT', 'scan', 'WORKING_LIMIT', 0, ?)
        """,
        (_NOW,),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent_plan
        (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
         planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
        VALUES ('qi-w', 'paper', 'fp', 'XRPUSDT', 'long', '0.01', '1', '2', 1, '1', 1, ?)
        """,
        (_NOW,),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_attempt
        (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
         planned_used, created_at_ms, updated_at_ms)
        VALUES ('at-w', 'qi-w', 'paper', 'fp', 'XRPUSDT', 'limit', 'jv-w', 'SENT', 0, ?, ?)
        """,
        (_NOW, _NOW),
    )
    conn.commit()
    conn.close()
    result = _preview(path)
    assert "open_positions" in {row["code"] for row in result["blocks"]}


def test_opposite_side_counts_in_total_but_not_same_side(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_intent(path, "qi-1", "ETHUSDT", "short")
    _insert_intent(path, "qi-2", "SOLUSDT", "short")
    result = _preview(path, side="long")
    assert "same_side_cap" not in {row["code"] for row in result["blocks"]}
    assert "open_positions" not in {row["code"] for row in result["blocks"]}


def test_streak_review_default_override_and_zero_off(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    day = _NOW - 3_600_000
    for i in range(3):
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, closed_at_ms, net_r, status)
            VALUES (?, ?, 'BTCUSDT', 'long', ?, -1.0, 'closed')
            """,
            (f"c{i}", f"r{i}", day + i),
        )
    conn.commit()
    conn.close()
    assert REVIEW_STREAK_DEFAULT == 3
    blocked = _preview(path)
    assert "streak_lock" in {row["code"] for row in blocked["blocks"]}

    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_max_consec_losses", "4", _NOW),
    )
    conn.commit()
    conn.close()
    override = _preview(path)
    assert "streak_lock" not in {row["code"] for row in override["blocks"]}

    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_max_consec_losses", "0", _NOW),
    )
    conn.commit()
    conn.close()
    off = _preview(path)
    assert "streak_lock" not in {row["code"] for row in off["blocks"]}


def test_existing_streak_lock_still_applies(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        INSERT INTO assist_quick_streak_lock
        (venue, account_fp, locked, locked_at_ms, locked_day_id, reenable_baseline_ms, set_by)
        VALUES ('paper', 'fp', 1, ?, '2026-12-19@0000', 0, 'ledger')
        """,
        (_NOW,),
    )
    conn.commit()
    conn.close()
    result = _preview(path, policy=ReviewPolicy(max_consec_losses=0))
    assert "streak_lock" in {row["code"] for row in result["blocks"]}


def test_missing_1h_on_market_only_is_unavailable(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'any', ?)",
        (_NOW,),
    )
    groups = "crypto=ADAUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    _seed_candles(conn, "LINKUSDT", include_1h=False)
    conn.commit()
    conn.close()
    result = review_symbol(
        path,
        "LINKUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert result["decision"] == "unavailable"
    assert result["preview"] is not None
    assert result["preview"]["entry"] is not None
    codes = {row["code"] for row in result["reasons"]}
    assert "missing_1h" in codes
    # Missing 1h is not an automatic submit block by itself when other gates pass
    # and universe is any; decision stays unavailable rather than a silent pass.
    assert result["decision"] != "pass"


def test_tp2_off_and_tp1_zero_and_hundred(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES ('quick_tp2_r', '0', 'test', ?)",
        (_NOW,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_tp1_close_pct', '0', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    off = _preview(path)
    assert off["tp2"] is None
    assert off["tp1"] is None
    assert off["tp1_refuse"] == "tp1pct_0"

    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_tp1_close_pct', '100', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    full = _preview(path)
    assert full["tp2"] is None
    assert full["tp1"] is not None
    assert full["tp1_refuse"] is None
    assert Decimal(str(full["tp1_qty"])) == Decimal(str(full["size"]))


def test_market_only_universe_refusal_keeps_preview(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    groups = "crypto=ADAUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    _seed_candles(conn, "LINKUSDT", include_1h=True)
    conn.commit()
    conn.close()
    result = review_symbol(
        path,
        "LINKUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert result["preview"] is not None
    assert result["preview"]["can_submit"] is False
    assert result["preview"]["refusal"] == "universe"
    assert result["preview"]["entry"] is not None
    assert result["preview"]["sl"] is not None
    assert result["preview"]["size"] is not None


def test_universe_any_still_refuses_unmapped_symbol(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'any', ?)",
        (_NOW,),
    )
    _seed_candles(conn, "FOOUSDT", include_1h=True)
    conn.commit()
    conn.close()
    result = _preview(path, symbol="FOOUSDT")
    assert result["can_submit"] is False
    assert "unmapped_symbol" in {row["code"] for row in result["blocks"]}
    assert result["refusal"] == "unmapped_symbol"


def test_preview_field_order_and_null_tp2(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(path)
    keys = [
        key
        for key in result
        if key in {"entry", "sl", "tp1", "tp2", "size", "leverage", "margin", "margin_mode", "tif"}
    ]
    assert keys == ["entry", "sl", "tp1", "tp2", "size", "leverage", "margin", "margin_mode", "tif"]
    assert result["units"]["size"] == "qty"
    assert result["units"]["margin"] == "USDT"
