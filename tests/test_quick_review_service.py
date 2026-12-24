"""QM-1 read-only Quick review and preview. No writes, no trade client."""

from __future__ import annotations

import ast
import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest

from jarvise_assist.futures import BinanceFuturesClient, FuturesPosition, SymbolFilters
from jarvise_assist.quick_groups import default_corr_groups
from jarvise_assist.quick_live.day_record import _closed_rows, policy_slot
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.ledger import (
    _episodes,
    _settling,
    day_gross_loss_usdt,
    load_ledger_settings,
    net_trade_amount,
    project,
)
from jarvise_assist.quick_live.policy import day_cap_blocks_usdt, group_blocks
from jarvise_assist.quick_review_ledger import load_bot_ledger
from jarvise_assist.quick_review_service import (
    REVIEW_MARGIN_HARD_BLOCK_PCT,
    ReviewPolicy,
    _reason,
    preview_order,
    review_symbol,
)
from jarvise_assist.quick_streak import QUICK_MAX_CONSEC_LOSSES_DEFAULT
from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_ingest.db import open_db, schema_version

_SOURCE = Path(__file__).resolve().parents[1] / "src" / "jarvise_assist" / "quick_review_service.py"
_LEDGER_SOURCE = Path(__file__).resolve().parents[1] / "src" / "jarvise_assist" / "quick_review_ledger.py"
_PREVIEW_FIELDS = ("entry", "sl", "tp1", "tp2", "size", "leverage", "margin", "margin_mode", "tif")
# 2025-12-19 12:00:00 UTC / 19:00 Asia/Bangkok
_NOW = 1_766_145_600_000
_DAY_START = 1_766_077_200_000
_DAY_END = 1_766_163_600_000
_DAY_ID = "2025-12-19@0000"
_ANALYSIS_TS = 1_766_116_800_000
_SYNTH_READ_KEY = "synthetic-review-read-key"
_SYNTH_READ_KEY_OTHER = "synthetic-review-read-key-other"


@dataclass
class FakeReader:
    wallet: Decimal = Decimal("10000")
    available: Decimal = Decimal("10000")
    mark: Decimal = Decimal("100")
    bid: Decimal = Decimal("99.99")
    ask: Decimal = Decimal("100.01")
    positions: list[Any] | None = None
    orders: list[dict[str, Any]] | None = None
    algo_orders: list[dict[str, Any]] | None = None
    fail_algo: bool = False
    fail_book: bool = False
    constructed_trade_client: int = 0
    api_key: str | None = _SYNTH_READ_KEY
    read_key_fp: str | None = None
    unrealized: str = "0"

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        return self.wallet, self.available

    def cached_unrealized_usdt(self) -> str:
        return self.unrealized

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

    def open_algo_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        del symbol
        if self.fail_algo:
            raise RuntimeError("algo read failed")
        return list(self.algo_orders or [])

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return [*self.open_orders(symbol=symbol), *self.open_algo_orders(symbol=symbol)]

    def book_ticker(self, symbol: str) -> dict[str, Any]:
        del symbol
        if self.fail_book:
            raise RuntimeError("book read failed")
        return {"bidPrice": str(self.bid), "askPrice": str(self.ask)}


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
        _seed_account(conn)
        _seed_day_record(conn)
        _seed_analysis(conn, "BTCUSDT", "long")
        conn.commit()
    finally:
        conn.close()
    return path


def _seed_account(conn: sqlite3.Connection, *, venue: str = "paper", account_fp: str = "fp") -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO assist_quick_account
        (venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp,
         credential_era, rotation_pending, confirmed_by_owner, confirmed_at_ms, updated_at_ms)
        VALUES (?, ?, 'label', 'jvq-acctfp-v1', 't', ?, 0, 0, 1, ?, ?)
        """,
        (venue, account_fp, key_fingerprint(venue, _SYNTH_READ_KEY), _NOW, _NOW),
    )


def _seed_day_record(
    conn: sqlite3.Connection,
    *,
    venue: str = "paper",
    account_fp: str = "fp",
    equity: str = "10000",
    risk: str = "0.5",
    unit: str = "50",
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO assist_quick_day_record
        (venue, account_fp, day_id, day_start_ms, day_end_ms, reset_hhmm,
         day_start_equity, risk_pct_frozen, u, frozen_at_ms)
        VALUES (?, ?, ?, ?, ?, '00:00', ?, ?, ?, ?)
        """,
        (venue, account_fp, _DAY_ID, _DAY_START, _DAY_END, equity, risk, unit, _DAY_START),
    )


def _seed_analysis(conn: sqlite3.Connection, symbol: str, action: str) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO analysis_output
        (analysis_id, timestamp, symbol, timeframe, regime_state, confidence_score, action)
        VALUES (?, ?, ?, '4h', 'trend', 0.8, ?)
        """,
        (f"{symbol}-4h", _ANALYSIS_TS, symbol, action),
    )


def _seed_scan_candles(path: Path, symbol: str, *, include_1h: bool = True) -> None:
    scan = path.parent / "assist-scan.db"
    conn = sqlite3.connect(scan)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_technicals (
                symbol TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                timeframe TEXT NOT NULL,
                open REAL, high REAL, low REAL, close REAL, volume REAL,
                PRIMARY KEY (symbol, timestamp, timeframe)
            )
            """
        )
        _seed_candles(conn, symbol, include_1h=include_1h)
        conn.commit()
    finally:
        conn.close()


def _seed_explore_candles(path: Path, symbol: str) -> None:
    explore = path.parent / "assist-explore.db"
    conn = sqlite3.connect(explore)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_technicals (
                symbol TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                timeframe TEXT NOT NULL,
                open REAL, high REAL, low REAL, close REAL, volume REAL,
                PRIMARY KEY (symbol, timestamp, timeframe)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analysis_output (
                analysis_id TEXT NOT NULL PRIMARY KEY,
                timestamp INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL DEFAULT '',
                regime_state TEXT NOT NULL,
                confidence_score REAL NOT NULL,
                action TEXT NOT NULL
            )
            """
        )
        _seed_candles(conn, symbol, include_1h=True)
        _seed_analysis(conn, symbol, "long")
        conn.commit()
    finally:
        conn.close()


def _insert_closed_bot_loss(
    path: Path,
    intent_id: str,
    *,
    closed_at_ms: int,
    net_usdt: str = "-1",
    venue: str = "paper",
    account_fp: str = "fp",
    trade_base: int = 1,
    state: str = "FLAT",
    commission: str = "0",
    commission_asset: str = "USDT",
    asset_price: str | None = None,
    filled: bool = True,
    reducing: bool = True,
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES (?, ?, ?, 'ETHUSDT', 'scan', ?, 1, ?)
            """,
            (intent_id, venue, account_fp, state, closed_at_ms),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES (?, ?, ?, 'ETHUSDT', 'long', '0.01', '1', '2', 1, '1', ?, ?)
            """,
            (intent_id, venue, account_fp, max(1, trade_base - 1), closed_at_ms - 1_000),
        )
        if filled:
            entry_attempt = f"at-{intent_id}"
            conn.execute(
                """
                INSERT INTO assist_quick_attempt
                (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
                 terminal_outcome, planned_used, created_at_ms, updated_at_ms)
                VALUES (?, ?, ?, ?, 'ETHUSDT', 'entry', ?, 'TERMINAL', 'FILLED', 0, ?, ?)
                """,
                (
                    entry_attempt,
                    intent_id,
                    venue,
                    account_fp,
                    f"jv-{intent_id}",
                    closed_at_ms - 500,
                    closed_at_ms - 500,
                ),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_order_ref
                (venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role, created_at_ms)
                VALUES (?, ?, 'ETHUSDT', 'regular', ?, ?, ?, 'created', ?)
                """,
                (venue, account_fp, str(trade_base), entry_attempt, intent_id, closed_at_ms - 500),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_fill
                (venue, account_fp, symbol, trade_id, order_id, qty_signed, price, realized_pnl,
                 commission, commission_asset, asset_price, event_ts_ms, intent_id, attempt_id, leg,
                 first_seen_at_ms)
                VALUES (?, ?, 'ETHUSDT', ?, ?, '0.01', '100', '0', '0', 'USDT', NULL, ?, ?, ?, 'entry', ?)
                """,
                (
                    venue,
                    account_fp,
                    trade_base,
                    f"e-{intent_id}",
                    closed_at_ms - 500,
                    intent_id,
                    entry_attempt,
                    closed_at_ms,
                ),
            )
            if reducing:
                close_attempt = f"at-{intent_id}-x"
                conn.execute(
                    """
                    INSERT INTO assist_quick_attempt
                    (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
                     terminal_outcome, planned_used, created_at_ms, updated_at_ms)
                    VALUES (?, ?, ?, ?, 'ETHUSDT', 'sl', ?, 'TERMINAL', 'FILLED', 0, ?, ?)
                    """,
                    (
                        close_attempt,
                        intent_id,
                        venue,
                        account_fp,
                        f"jv-{intent_id}-x",
                        closed_at_ms,
                        closed_at_ms,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO assist_quick_order_ref
                    (venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role, created_at_ms)
                    VALUES (?, ?, 'ETHUSDT', 'regular', ?, ?, ?, 'created', ?)
                    """,
                    (venue, account_fp, str(trade_base + 1), close_attempt, intent_id, closed_at_ms),
                )
                conn.execute(
                    """
                    INSERT INTO assist_quick_fill
                    (venue, account_fp, symbol, trade_id, order_id, qty_signed, price, realized_pnl,
                     commission, commission_asset, asset_price, event_ts_ms, intent_id, attempt_id, leg,
                     first_seen_at_ms)
                    VALUES (?, ?, 'ETHUSDT', ?, ?, '-0.01', '99', ?, ?, ?, ?, ?, ?, ?, 'sl', ?)
                    """,
                    (
                        venue,
                        account_fp,
                        trade_base + 1,
                        f"x-{intent_id}",
                        net_usdt,
                        commission,
                        commission_asset,
                        asset_price,
                        closed_at_ms,
                        intent_id,
                        close_attempt,
                        closed_at_ms,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO assist_quick_event
                    (intent_id, venue, symbol, kind, detail_json, created_at_ms)
                    VALUES (?, ?, 'ETHUSDT', 'generation_flat', ?, ?)
                    """,
                    (intent_id, venue, json.dumps({"op": "losses_complete"}), closed_at_ms),
                )
        conn.commit()
    finally:
        conn.close()


def _raise_live_caps(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE assist_quick_settings SET cap_pct=5.0 WHERE id=1")
        for key, value in (
            ("quick_max_concurrent", "5"),
            ("quick_group_same_dir_cap", "3"),
            ("quick_day_loss_cap_r", "5"),
            ("quick_day_loss_cap_pct", "2.5"),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
                (key, value, _NOW),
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


_SERVICE_QUICK_LIVE = {
    "jarvise_assist.quick_live.policy": {
        "cap_u",
        "concurrency_blocks",
        "cost_margin_c",
        "day_cap_blocks_usdt",
        "group_blocks",
        "load_policy_settings",
        "validate_invariants",
    },
    "jarvise_assist.quick_live.settings_inert": {"inert_by_name", "inert_default"},
}
_LEDGER_QUICK_LIVE = {
    "jarvise_assist.quick_live.day_record": {"_closed_rows", "policy_slot"},
    "jarvise_assist.quick_live.identity": {"key_fingerprint"},
    "jarvise_assist.quick_live.ledger": {
        "_episodes",
        "_fills",
        "_funding_attributions",
        "_funding_settles",
        "_plan_rows",
        "_settling",
        "build_ledger_settings",
        "day_gross_loss_usdt",
        "fee_signed",
        "load_ledger_settings",
        "net_trade_amount",
        "project",
    },
    "jarvise_assist.quick_live.policy": {"day_window"},
}


def _assert_allowlisted_quick_live(path: Path, allowed: dict[str, set[str]]) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    seen = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "quick_live" not in alias.name
        if isinstance(node, ast.ImportFrom) and node.module and "quick_live" in node.module:
            seen = True
            assert node.module in allowed
            for alias in node.names:
                assert alias.name in allowed[node.module]
    assert seen


def test_service_does_not_import_quick_live_or_trade_client() -> None:
    text = _SOURCE.read_text(encoding="utf-8")
    assert "from jarvise_assist.execute import" not in text
    assert "open_db(" not in text
    assert "ensure_settings(" not in text
    assert "mode=ro" in text
    assert "query_only" in text
    _assert_allowlisted_quick_live(_SOURCE, _SERVICE_QUICK_LIVE)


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
    assert result["preview"]["tif"] is None
    assert result["preview"]["entry_type"] == "MARKET"


def test_missing_settings_row_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "empty.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE assist_settings (id INTEGER PRIMARY KEY, risk_pct REAL, enabled INTEGER)")
    conn.commit()
    conn.close()
    result = review_symbol(path, "BTCUSDT", side="long", stop=Decimal("99"), reader=FakeReader(), now_ms=_NOW)
    assert result["decision"] == "unavailable"
    assert result["preview"] is None


def test_review_risk_cap_live_boundary(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="3.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_settings SET risk_pct=3.0 WHERE id=1")
    conn.execute("UPDATE assist_quick_settings SET cap_pct=3.0 WHERE id=1")
    conn.commit()
    conn.close()
    reader = FakeReader(wallet=Decimal("10000"), available=Decimal("10000"))
    base = _preview(path, reader=reader, risk_pct=Decimal("0.5"))
    assert base["can_submit"] is True
    new_risk = abs(Decimal(str(base["entry"])) - Decimal(str(base["sl"]))) * Decimal(str(base["size"]))
    wallet = Decimal("10000")

    def _set_open(risk: Decimal) -> None:
        conn = sqlite3.connect(path)
        conn.execute(
            "UPDATE assist_quick_intent SET state='CLEANED', position_flat=1 WHERE intent_id LIKE 'qi-open%'"
        )
        intent_id = f"qi-open-{risk}"
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES (?, 'paper', 'fp', 'ETHUSDT', 'scan', 'OPEN', 0, ?)
            """,
            (intent_id, _NOW),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES (?, 'paper', 'fp', 'ETHUSDT', 'long', '0.01', ?, '2', 1, '1', 1, ?)
            """,
            (intent_id, str(risk), _NOW),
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


def test_custom_review_risk_cap_cannot_relax_live_cap(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_settings SET risk_pct=1.0 WHERE id=1")
    conn.execute(
        """
        INSERT INTO assist_quick_intent
        (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
        VALUES ('qi-open', 'paper', 'fp', 'ETHUSDT', 'scan', 'OPEN', 0, ?)
        """,
        (_NOW,),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent_plan
        (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
         planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
        VALUES ('qi-open', 'paper', 'fp', 'ETHUSDT', 'long', '0.01', '300', '2', 1, '1', 1, ?)
        """,
        (_NOW,),
    )
    conn.commit()
    conn.close()
    blocked = _preview(path, reader=FakeReader(), risk_pct=Decimal("0.5"))
    assert "review_risk_cap" in {row["code"] for row in blocked["blocks"]}
    relaxed = _preview(
        path,
        reader=FakeReader(),
        risk_pct=Decimal("0.5"),
        policy=ReviewPolicy(risk_cap_pct=Decimal("4.0")),
    )
    assert "review_risk_cap" in {row["code"] for row in relaxed["blocks"]}
    tightened = _preview(
        path,
        reader=FakeReader(),
        risk_pct=Decimal("0.5"),
        policy=ReviewPolicy(risk_cap_pct=Decimal("1.0")),
    )
    assert "review_risk_cap" in {row["code"] for row in tightened["blocks"]}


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
    one = _preview(path, policy=ReviewPolicy(open_position_cap=2))
    assert "open_positions" not in {row["code"] for row in one["blocks"]}
    _insert_intent(path, "qi-2", "SOLUSDT", "short")
    two = _preview(path, policy=ReviewPolicy(open_position_cap=2))
    assert "open_positions" in {row["code"] for row in two["blocks"]}
    assert two["can_submit"] is False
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
    assert "open_positions" in {row["code"] for row in result["blocks"]}


def test_streak_review_default_override_and_zero_off(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 3_600_000
    for i in range(3):
        _insert_closed_bot_loss(path, f"loss-{i}", closed_at_ms=day + i * 1_000, trade_base=10 + i * 2)
    assert QUICK_MAX_CONSEC_LOSSES_DEFAULT == 2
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
        VALUES ('paper', 'fp', 1, ?, '2025-12-19@0000', 0, 'ledger')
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
    _seed_scan_candles(path, "LINKUSDT", include_1h=False)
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
    assert result["preview"]["entry"] is not None
    codes = {row["code"] for row in result["reasons"]}
    assert "missing_1h" in codes
    assert result["preview"]["can_submit"] is True
    assert result["decision"] == "pass"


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
    _seed_scan_candles(path, "LINKUSDT", include_1h=True)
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
    _seed_scan_candles(path, "FOOUSDT", include_1h=True)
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
    source = _SOURCE.read_text(encoding="utf-8")
    assert result["tif"] is None
    assert result["entry_type"] == "MARKET"
    assert '"tif": "GTC"' not in source
    assert "owner-approved Quick Menu v1" not in source


def test_working_limits_with_concurrent_five_still_hit_open_cap(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    for intent_id, symbol in (("qi-w1", "ETHUSDT"), ("qi-w2", "SOLUSDT")):
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES (?, 'paper', 'fp', ?, 'scan', 'WORKING_LIMIT', 0, ?)
            """,
            (intent_id, symbol, _NOW),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES (?, 'paper', 'fp', ?, 'long', '0.01', '1', '2', 1, '1', 1, ?)
            """,
            (intent_id, symbol, _NOW),
        )
    conn.commit()
    conn.close()
    result = _preview(path)
    assert "max_concurrent" not in {row["code"] for row in result["blocks"]}
    assert "open_positions" in {row["code"] for row in result["blocks"]}


def test_algo_only_owner_order_blocks(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    reader = FakeReader(algo_orders=[{"symbol": "BTCUSDT", "clientAlgoId": "owner-stop", "reduceOnly": True}])
    result = _preview(path, reader=reader)
    assert result["can_submit"] is False
    assert "non_jv_order" in {row["code"] for row in result["blocks"]}


def test_failed_algo_read_is_unavailable(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(path, reader=FakeReader(fail_algo=True))
    assert result["decision"] == "unavailable"
    assert result["can_submit"] is False
    assert "account_unavailable" in {row["code"] for row in result["blocks"]}


def test_missing_bot_tables_fail_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE assist_quick_fill")
    conn.commit()
    conn.close()
    result = _preview(path)
    assert result["decision"] == "unavailable"
    assert result["can_submit"] is False


def test_build_existing_ideas_exception_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)

    def boom(*_a: object, **_k: object) -> list[Any]:
        raise RuntimeError("ideas")

    monkeypatch.setattr("jarvise_assist.quick_review_service.build_existing_ideas", boom)
    result = _preview(path)
    assert result["can_submit"] is False
    assert "account_unavailable" in {row["code"] for row in result["blocks"]}


def test_in_flight_matches_symbol_column_not_preview_substring(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        INSERT INTO assist_exec_intent
        (id, kind, symbol, side, preview_json, created_at_ms, expires_at_ms, status)
        VALUES ('ex-1', 'entry', 'WBTCUSDT', 'long', '{"symbol":"WBTCUSDT"}', ?, ?, 'preview')
        """,
        (_NOW, _NOW + 60_000),
    )
    conn.commit()
    conn.close()
    clear = _preview(path)
    assert "in_flight" not in {row["code"] for row in clear["blocks"]}
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_exec_intent SET symbol='BTCUSDT' WHERE id='ex-1'")
    conn.commit()
    conn.close()
    busy = _preview(path)
    assert "in_flight" in {row["code"] for row in busy["blocks"]}


def test_yesterday_and_other_account_locks_do_not_apply(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        INSERT INTO assist_quick_streak_lock
        (venue, account_fp, locked, locked_at_ms, locked_day_id, reenable_baseline_ms, set_by)
        VALUES ('paper', 'fp', 1, ?, '2025-12-18@0000', 0, 'ledger')
        """,
        (_DAY_START - 1_000,),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_streak_lock
        (venue, account_fp, locked, locked_at_ms, locked_day_id, reenable_baseline_ms, set_by)
        VALUES ('paper', 'other', 1, ?, '2025-12-19@0000', 0, 'ledger')
        """,
        (_NOW,),
    )
    conn.commit()
    conn.close()
    result = _preview(path)
    assert "streak_lock" not in {row["code"] for row in result["blocks"]}


def test_manual_quick_trade_losses_are_ignored(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    for i in range(3):
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, closed_at_ms, net_r, status)
            VALUES (?, ?, 'BTCUSDT', 'long', ?, -1.0, 'closed')
            """,
            (f"m{i}", f"mr{i}", _NOW - 1_000 + i),
        )
    conn.commit()
    conn.close()
    result = _preview(path)
    assert "streak_lock" not in {row["code"] for row in result["blocks"]}
    assert "day_cap" not in {row["code"] for row in result["blocks"]}
    assert "day_loss" not in {row["code"] for row in result["blocks"]}


def test_reenable_baseline_and_zero_min_r(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 3_600_000
    for i in range(3):
        _insert_closed_bot_loss(path, f"old-{i}", closed_at_ms=day + i * 1_000, trade_base=20 + i * 2)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        INSERT INTO assist_quick_streak_lock
        (venue, account_fp, locked, locked_at_ms, locked_day_id, reenable_baseline_ms, set_by)
        VALUES ('paper', 'fp', 0, NULL, NULL, ?, 'owner')
        """,
        (_NOW - 100,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES ('quick_streak_min_r', '0', 'test', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    result = _preview(path)
    assert "streak_lock" not in {row["code"] for row in result["blocks"]}


def test_configured_day_caps_block(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_closed_bot_loss(path, "day-loss", closed_at_ms=_NOW - 1_000, net_usdt="-80", trade_base=40)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES ('quick_day_loss_cap_r', '1', 'test', ?)",
        (_NOW,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES ('quick_day_loss_cap_pct', '0', 'test', ?)",
        (_NOW,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES ('quick_max_concurrent', '1', 'test', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    result = _preview(path)
    assert result["can_submit"] is False
    assert "day_cap" in {row["code"] for row in result["blocks"]} or "day_loss" in {
        row["code"] for row in result["blocks"]
    }


def test_live_default_risk_cap_binds_review(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="1.0")
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_risk_cap_pct', '1.0', ?)",
        (_NOW,),
    )
    conn.execute("UPDATE assist_quick_settings SET cap_pct=1.0 WHERE id=1")
    conn.execute("UPDATE assist_settings SET risk_pct=1.0 WHERE id=1")
    conn.commit()
    conn.close()
    mid = _preview(path, risk_pct=Decimal("1.5"), policy=ReviewPolicy(risk_cap_pct=Decimal("3.0")))
    assert "review_risk_cap" in {row["code"] for row in mid["blocks"]}
    high = _preview(path, risk_pct=Decimal("2.0"), policy=ReviewPolicy(risk_cap_pct=Decimal("3.0")))
    assert "review_risk_cap" in {row["code"] for row in high["blocks"]}


def test_trend_counter_and_unknown_use_counter_risk(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    trend = _preview(path, side="long")
    conn = sqlite3.connect(path)
    _seed_analysis(conn, "BTCUSDT", "short")
    conn.commit()
    conn.close()
    counter = _preview(path, side="long")
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM analysis_output WHERE symbol='BTCUSDT'")
    conn.commit()
    conn.close()
    unknown = _preview(path, side="long")
    assert Decimal(str(counter["risk_pct"])) < Decimal(str(trend["risk_pct"]))
    assert Decimal(str(unknown["risk_pct"])) == Decimal(str(counter["risk_pct"]))


def test_combined_warn_includes_same_side_exposure(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_combined_risk_warn_pct', '1.0', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    alone = _preview(path)
    assert "combined_warn" not in {row["code"] for row in alone["warnings"]}
    reader = FakeReader(positions=[_pos("ETHUSDT", margin=Decimal("10"), qty=Decimal("20"))])
    warned = _preview(path, reader=reader)
    assert "combined_warn" in {row["code"] for row in warned["warnings"]}
    warn = next(row for row in warned["warnings"] if row["code"] == "combined_warn")
    assert Decimal(str(warn["value"])) > Decimal("1.0")


def test_marketable_limits_and_leverage_cap(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_config(path, "quick_entry_types", "limit")
    long_hit = _preview(
        path, entry=Decimal("100.01"), reader=FakeReader(bid=Decimal("99.99"), ask=Decimal("100.01"))
    )
    short_hit = _preview(
        path,
        side="short",
        entry=Decimal("99.99"),
        stop=Decimal("101"),
        reader=FakeReader(bid=Decimal("99.99"), ask=Decimal("100.01")),
    )
    lev = _preview(path, leverage=6)
    assert "marketable" in {row["code"] for row in long_hit["blocks"]}
    assert "marketable" in {row["code"] for row in short_hit["blocks"]}
    assert "leverage_cap" in {row["code"] for row in lev["blocks"]}
    assert lev["can_submit"] is False


def test_market_only_default_universe_missing_1h_keeps_universe_refusal(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    groups = "crypto=ADAUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    conn.commit()
    conn.close()
    _seed_scan_candles(path, "LINKUSDT", include_1h=False)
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
    assert result["preview"]["refusal"] == "universe"
    assert result["decision"] != "unavailable" or result["preview"]["refusal"] == "universe"
    assert "universe" in {row["code"] for row in result["reasons"]}


def test_missing_4h_never_passes(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM market_technicals WHERE symbol='BTCUSDT' AND timeframe='4h'")
    conn.commit()
    conn.close()
    result = review_symbol(
        path,
        "BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert result["decision"] != "pass"
    assert result["preview"] is None or result["preview"]["can_submit"] is False


def test_explore_only_candles(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'any', ?)",
        (_NOW,),
    )
    groups = "crypto=ADAUSDT,AVAXUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    conn.execute(
        "INSERT INTO assist_explore_symbols (symbol, added_at_ms) VALUES ('AVAXUSDT', ?)",
        (_NOW,),
    )
    conn.execute("DELETE FROM market_technicals WHERE symbol='AVAXUSDT'")
    conn.commit()
    conn.close()
    _seed_explore_candles(path, "AVAXUSDT")
    result = review_symbol(
        path,
        "AVAXUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert result["preview"] is not None
    assert result["freshness"]["candles"] == "fresh"


def test_review_symbol_missing_side_or_stop_is_not_pass(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    no_side = review_symbol(path, "BTCUSDT", stop=Decimal("99"), reader=FakeReader(), now_ms=_NOW, leverage=5)
    no_stop = review_symbol(path, "BTCUSDT", side="long", reader=FakeReader(), now_ms=_NOW, leverage=5)
    assert not (no_side["decision"] == "pass" and no_side["preview"] is None)
    assert not (no_stop["decision"] == "pass" and no_stop["preview"] is None)
    assert no_side["decision"] != "pass"
    assert no_stop["decision"] != "pass"


def _codes(result: dict[str, Any], *, key: str = "blocks") -> set[str]:
    rows = result.get(key) or result.get("reasons") or []
    return {str(row["code"]) for row in rows}


def _assert_informational_preview(result: dict[str, Any]) -> None:
    preview = result.get("preview", result)
    assert preview is not None
    for field in _PREVIEW_FIELDS:
        assert field in preview
    assert preview["entry"] is not None
    assert preview["size"] is not None
    assert preview["can_submit"] is False
    assert result.get("decision", preview.get("decision")) != "pass"


def _user_version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(schema_version(conn))
    finally:
        conn.close()


def _deny_writes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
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
    return writes


def _insert_open_trade(
    path: Path,
    *,
    trade_id: str,
    registration_id: str,
    symbol: str,
    side: str,
    risk_usdt: str,
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, risk_usdt, status)
            VALUES (?, ?, ?, ?, ?, 'open')
            """,
            (trade_id, registration_id, symbol, side, float(risk_usdt)),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_open_registration(
    path: Path,
    *,
    registration_id: str,
    symbol: str,
    side: str,
    entry: str = "100",
    stop: str = "99",
    qty: str = "80",
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_registration
            (id, symbol, side, planned_entry, planned_stop, qty, created_at_ms, expires_at_ms, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')
            """,
            (registration_id, symbol, side, float(entry), float(stop), float(qty), _NOW, _NOW + 60_000),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_funding(
    path: Path,
    *,
    source_id: str,
    symbol: str,
    amount: str,
    event_ts_ms: int,
    venue: str = "paper",
    account_fp: str = "fp",
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_ledger_entry
            (venue, account_fp, symbol, resource, source, source_id, entry_kind,
             amount, state, exchange_event_ts_ms, created_at_ms, updated_at_ms)
            VALUES (?, ?, ?, 'risk', 'income', ?, 'realised', ?, 'consumed', ?, ?, ?)
            """,
            (venue, account_fp, symbol, source_id, amount, event_ts_ms, event_ts_ms, event_ts_ms),
        )
        conn.commit()
    finally:
        conn.close()


def _canonical_day_loss(path: Path) -> Decimal:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        settings = load_ledger_settings(conn)
        loss, incomplete = day_gross_loss_usdt(
            conn,
            "paper",
            "fp",
            settings,
            day_start_ms=_DAY_START,
            day_end_ms=_DAY_END,
        )
        assert incomplete is False
        return loss
    finally:
        conn.close()


def _fresh_review_db(tmp_path: Path) -> Path:
    path = tmp_path / "jarvise.db"
    conn = open_db(path)
    try:
        conn.execute(
            "UPDATE assist_quick_settings SET risk_pct=0.5, cap_pct=5.0 WHERE id=1",
        )
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_max_leverage', '5', ?)",
            (_NOW,),
        )
        _seed_candles(conn, "BTCUSDT")
        _seed_analysis(conn, "BTCUSDT", "long")
        conn.commit()
    finally:
        conn.close()
    return path


def test_explore_ro_open_failure_never_calls_writable_open_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'any', ?)",
        (_NOW,),
    )
    groups = "crypto=ADAUSDT,AVAXUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    conn.execute(
        "INSERT INTO assist_explore_symbols (symbol, added_at_ms) VALUES ('AVAXUSDT', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    _seed_explore_candles(path, "AVAXUSDT")
    explore = path.parent / "assist-explore.db"
    before = _user_version(explore)
    writes = _deny_writes(monkeypatch)
    open_db_calls: list[object] = []

    def boom_open_db(*args: object, **kwargs: object) -> sqlite3.Connection:
        open_db_calls.append((args, kwargs))
        raise AssertionError("writable open_db")

    monkeypatch.setattr("jarvise_assist.quick_regime.open_db", boom_open_db)
    real_open_ro = __import__("jarvise_assist.quick_review_service", fromlist=["_open_ro"])._open_ro

    def fail_explore(target: Path) -> sqlite3.Connection | None:
        if Path(target).name == "assist-explore.db":
            return None
        return real_open_ro(target)

    monkeypatch.setattr("jarvise_assist.quick_review_service._open_ro", fail_explore)
    result = review_symbol(
        path,
        "AVAXUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert open_db_calls == []
    assert writes == []
    assert _user_version(explore) == before
    assert result["decision"] == "unavailable"
    assert result["preview"] is None or result["preview"]["can_submit"] is False
    assert result["decision"] != "pass"


def test_open_manual_quick_trade_counts_toward_portfolio_cap(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_open_trade(
        path,
        trade_id="t-manual",
        registration_id="r-manual",
        symbol="ETHUSDT",
        side="long",
        risk_usdt="170",
    )
    result = _preview(path, reader=FakeReader(wallet=Decimal("10000"), available=Decimal("10000")))
    assert result["can_submit"] is False
    assert "portfolio_cap" in _codes(result)
    assert "open_positions" not in _codes(result)


def test_open_manual_quick_trade_counts_toward_same_side_warn(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_combined_risk_warn_pct', '1.0', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    _insert_open_trade(
        path,
        trade_id="t-side",
        registration_id="r-side",
        symbol="ETHUSDT",
        side="long",
        risk_usdt="80",
    )
    result = _preview(path)
    assert "combined_warn" in _codes(result, key="warnings")


def test_linked_trade_and_registration_are_counted_once(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_open_registration(
        path,
        registration_id="r-link",
        symbol="ETHUSDT",
        side="long",
        entry="100",
        stop="99",
        qty="80",
    )
    _insert_open_trade(
        path,
        trade_id="t-link",
        registration_id="r-link",
        symbol="ETHUSDT",
        side="long",
        risk_usdt="80",
    )
    result = _preview(path, reader=FakeReader(wallet=Decimal("10000"), available=Decimal("10000")))
    assert "portfolio_cap" not in _codes(result)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        ledger = load_bot_ledger(conn, now_ms=_NOW)
    finally:
        conn.close()
    assert ledger.ok is True
    assert ledger.open_risk == Decimal("80")


@pytest.mark.parametrize("execute", ["off", "testnet", "live"])
def test_default_mainnet_reader_mismatches_paper_or_demo_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: str
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    venue = {"off": "paper", "testnet": "demo", "live": "live"}[execute]
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM assist_quick_account")
    conn.execute("DELETE FROM assist_quick_day_record")
    _seed_account(conn, venue=venue)
    _seed_day_record(conn, venue=venue)
    conn.commit()
    conn.close()
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", execute)
    monkeypatch.setattr("jarvise_assist.quick_review_service._default_reader", lambda: FakeReader())
    result = preview_order(
        path,
        "BTCUSDT",
        "long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        leverage=5,
        now_ms=_NOW,
    )
    if execute == "live":
        assert "venue_mismatch" not in _codes(result)
    else:
        assert result["can_submit"] is False
        assert result["decision"] != "pass"
        assert "venue_mismatch" in _codes(result)
        _assert_informational_preview(result)


def test_injected_reader_venue_mismatch_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    reader = FakeReader()
    reader.venue = "live"  # type: ignore[attr-defined]
    result = _preview(path, reader=reader)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"
    assert "venue_mismatch" in _codes(result)
    _assert_informational_preview(result)


def test_unconfirmed_and_rotating_account_fail_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_quick_account SET confirmed_by_owner=0 WHERE venue='paper'")
    conn.commit()
    conn.close()
    unconfirmed = review_symbol(
        path,
        "BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert unconfirmed["decision"] != "pass"
    assert unconfirmed["preview"] is not None
    assert unconfirmed["preview"]["can_submit"] is False
    assert "account_missing" in {row["code"] for row in unconfirmed["reasons"]}
    _assert_informational_preview(unconfirmed)

    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE assist_quick_account SET confirmed_by_owner=1, rotation_pending=1 WHERE venue='paper'"
    )
    conn.commit()
    conn.close()
    rotating = review_symbol(
        path,
        "BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert rotating["decision"] != "pass"
    assert rotating["preview"] is not None
    assert rotating["preview"]["can_submit"] is False
    _assert_informational_preview(rotating)


def test_missing_account_or_day_keeps_informational_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _fresh_review_db(tmp_path)
    _raise_live_caps(path)
    before = _user_version(path)
    missing_account = review_symbol(
        path,
        "BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert _user_version(path) == before
    assert missing_account["decision"] != "pass"
    assert missing_account["preview"] is not None
    assert "account_missing" in {row["code"] for row in missing_account["reasons"]}
    _assert_informational_preview(missing_account)

    conn = sqlite3.connect(path)
    _seed_account(conn)
    conn.commit()
    conn.close()
    writes = _deny_writes(monkeypatch)
    missing_day = review_symbol(
        path,
        "BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert writes == []
    assert missing_day["decision"] != "pass"
    assert missing_day["preview"] is not None
    assert "day_record_missing" in {row["code"] for row in missing_day["reasons"]}
    _assert_informational_preview(missing_day)
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_day_record").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_account").fetchone()[0] == 1
    finally:
        conn.close()


def test_counter_and_unknown_risk_never_exceed_aligned_stored_risk(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0", risk="0.10")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_quick_settings SET risk_pct=0.10 WHERE id=1")
    conn.execute(
        "UPDATE assist_quick_day_record SET risk_pct_frozen='0.10', u='10' WHERE venue='paper' AND account_fp='fp'"
    )
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_counter_risk_pct', '0.25', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    aligned = _preview(path, side="long")
    conn = sqlite3.connect(path)
    _seed_analysis(conn, "BTCUSDT", "short")
    conn.commit()
    conn.close()
    counter = _preview(path, side="long")
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM analysis_output WHERE symbol='BTCUSDT'")
    conn.commit()
    conn.close()
    unknown = _preview(path, side="long")
    aligned_risk = Decimal(str(aligned["risk_pct"]))
    assert aligned_risk == Decimal("0.10")
    assert Decimal(str(counter["risk_pct"])) <= aligned_risk
    assert Decimal(str(unknown["risk_pct"])) <= aligned_risk
    assert Decimal(str(counter["risk_pct"])) == Decimal("0.10")
    assert Decimal(str(unknown["risk_pct"])) == Decimal("0.10")


def test_leverage_zero_never_emits_nonsense_margin(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(path, leverage=0)
    assert result["can_submit"] is False
    assert "leverage_cap" in _codes(result)
    assert result["leverage"] in {None, 0} or result.get("size") is None
    if result["leverage"] == 0:
        raise AssertionError("preview must not return leverage 0")
    if result["size"] is not None:
        assert result["leverage"] is None or int(result["leverage"]) > 0


def test_funding_before_first_bot_plan_is_not_day_loss(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    closed_at = _NOW - 1_000
    created = closed_at - 1_000
    _insert_closed_bot_loss(path, "fund-before", closed_at_ms=closed_at, net_usdt="-1", trade_base=50)
    _insert_funding(path, source_id="f-before", symbol="ETHUSDT", amount="-40", event_ts_ms=created - 1)
    canonical = _canonical_day_loss(path)
    result = _preview(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        ledger = load_bot_ledger(conn, now_ms=_NOW)
    finally:
        conn.close()
    assert canonical == Decimal("1")
    assert ledger.day_loss_usdt == canonical
    assert "day_cap" not in _codes(result)


def test_unrelated_symbol_funding_is_not_day_loss(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_closed_bot_loss(path, "fund-other", closed_at_ms=_NOW - 1_000, net_usdt="-1", trade_base=60)
    _insert_funding(path, source_id="f-btc", symbol="BTCUSDT", amount="-40", event_ts_ms=_NOW - 800)
    canonical = _canonical_day_loss(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        ledger = load_bot_ledger(conn, now_ms=_NOW)
    finally:
        conn.close()
    assert canonical == Decimal("1")
    assert ledger.day_loss_usdt == canonical


def test_funding_outside_open_window_is_not_day_loss(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    closed_at = _NOW - 1_000
    _insert_closed_bot_loss(path, "fund-out", closed_at_ms=closed_at, net_usdt="-1", trade_base=70)
    _insert_funding(path, source_id="f-after", symbol="ETHUSDT", amount="-40", event_ts_ms=closed_at + 10)
    canonical = _canonical_day_loss(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        ledger = load_bot_ledger(conn, now_ms=_NOW)
    finally:
        conn.close()
    assert canonical == Decimal("1")
    assert ledger.day_loss_usdt == canonical


def test_two_successive_intents_attribute_funding_once(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    first_close = _NOW - 4_000
    second_close = _NOW - 1_000
    _insert_closed_bot_loss(path, "fund-a", closed_at_ms=first_close, net_usdt="-1", trade_base=80)
    _insert_closed_bot_loss(path, "fund-b", closed_at_ms=second_close, net_usdt="-1", trade_base=90)
    during_first = first_close - 200
    during_second = second_close - 200
    _insert_funding(path, source_id="f-a", symbol="ETHUSDT", amount="-5", event_ts_ms=during_first)
    _insert_funding(path, source_id="f-b", symbol="ETHUSDT", amount="-7", event_ts_ms=during_second)
    canonical = _canonical_day_loss(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        ledger = load_bot_ledger(conn, now_ms=_NOW)
    finally:
        conn.close()
    assert canonical == Decimal("14")
    assert ledger.day_loss_usdt == canonical
    closed = dict(ledger.closed)
    assert closed[first_close] == Decimal("-6")
    assert closed[second_close] == Decimal("-8")


def test_dead_review_helpers_are_removed() -> None:
    text = _SOURCE.read_text(encoding="utf-8")
    for name in (
        "def _bot_quick_book",
        "def _quick_open_risk",
        "def _read_streak_lock",
        "def _closed_quick_trades",
        "def _day_loss_r",
        "def _quick_settings_lock",
        "def _bangkok_day_start_ms",
    ):
        assert name not in text
    ledger = _LEDGER_SOURCE.read_text(encoding="utf-8")
    _assert_allowlisted_quick_live(_LEDGER_SOURCE, _LEDGER_QUICK_LIVE)
    assert "open_db(" not in ledger


def _paper_read_fp(api_key: str = _SYNTH_READ_KEY) -> str:
    return key_fingerprint("paper", api_key)


def _set_read_key_fp(path: Path, fingerprint: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE assist_quick_account SET read_key_fp=? WHERE venue='paper'",
            (fingerprint,),
        )
        conn.commit()
    finally:
        conn.close()


def _payload_text(result: dict[str, Any]) -> str:
    return json.dumps(result, default=str)


def _assert_no_identity_leak(result: dict[str, Any], *secrets: str) -> None:
    blob = _payload_text(result)
    for secret in secrets:
        assert secret not in blob


def _load_review_ledger(path: Path) -> Any:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return load_bot_ledger(conn, now_ms=_NOW)
    finally:
        conn.close()


def _canonical_closed_net_r(path: Path, intent_id: str) -> Decimal:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        plan = conn.execute(
            "SELECT planned_risk_u, unit_usdt FROM assist_quick_intent_plan WHERE intent_id=?",
            (intent_id,),
        ).fetchone()
        planned = Decimal(str(plan["planned_risk_u"])) * Decimal(str(plan["unit_usdt"]))
        net = Decimal("0")
        for fill in conn.execute(
            """
            SELECT realized_pnl, commission, commission_asset, asset_price, leg
            FROM assist_quick_fill WHERE intent_id=?
            """,
            (intent_id,),
        ):
            if fill["leg"] is None:
                continue
            text, other = net_trade_amount(
                str(fill["realized_pnl"] or "0"),
                str(fill["commission"] or "0"),
                str(fill["commission_asset"] or ""),
                None if fill["asset_price"] is None else str(fill["asset_price"]),
            )
            assert other is None and text is not None
            net += Decimal(text)
        return net / planned
    finally:
        conn.close()


def test_three_cleaned_losses_trigger_streak_lock(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 3_600_000
    for i in range(3):
        _insert_closed_bot_loss(
            path,
            f"clean-loss-{i}",
            closed_at_ms=day + i * 1_000,
            trade_base=110 + i * 2,
            state="CLEANED",
        )
    blocked = _preview(path)
    assert "streak_lock" in {row["code"] for row in blocked["blocks"]}
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert len(ledger.closed) == 3


def test_mixed_flat_and_cleaned_history_same_streak(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 3_600_000
    _insert_closed_bot_loss(path, "mix-flat-0", closed_at_ms=day, trade_base=120, state="FLAT")
    _insert_closed_bot_loss(path, "mix-clean-1", closed_at_ms=day + 1_000, trade_base=122, state="CLEANED")
    _insert_closed_bot_loss(path, "mix-flat-2", closed_at_ms=day + 2_000, trade_base=124, state="FLAT")
    mixed = _preview(path)
    assert "streak_lock" in {row["code"] for row in mixed["blocks"]}
    ledger = _load_review_ledger(path)
    assert sorted(item[0] for item in ledger.closed) == [day, day + 1_000, day + 2_000]


def test_unfilled_cleaned_intent_is_not_a_loss(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 3_600_000
    _insert_closed_bot_loss(
        path,
        "filled-clean-0",
        closed_at_ms=day,
        trade_base=130,
        state="CLEANED",
    )
    _insert_closed_bot_loss(
        path,
        "unfilled-clean",
        closed_at_ms=day + 2_000,
        trade_base=140,
        state="CLEANED",
        filled=False,
    )
    result = _preview(path)
    assert "streak_lock" not in {row["code"] for row in result["blocks"]}
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert len(ledger.closed) == 1


def test_cleaned_entry_without_reducing_fill_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    closed_at = _NOW - 1_000
    _insert_closed_bot_loss(
        path,
        "clean-entry-only",
        closed_at_ms=closed_at,
        trade_base=150,
        state="CLEANED",
        reducing=False,
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"


def test_injected_reader_without_identity_never_passes(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_read_key_fp(path, _paper_read_fp())
    reader = FakeReader(api_key=None, read_key_fp=None)
    reader.venue = "paper"  # type: ignore[attr-defined]
    result = _preview(path, reader=reader)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"
    _assert_informational_preview(result)
    _assert_no_identity_leak(result, _SYNTH_READ_KEY, _paper_read_fp())


def test_same_venue_different_reader_identity_never_passes(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    stored = _paper_read_fp(_SYNTH_READ_KEY)
    other = _paper_read_fp(_SYNTH_READ_KEY_OTHER)
    _set_read_key_fp(path, stored)
    reader = FakeReader(api_key=_SYNTH_READ_KEY_OTHER, read_key_fp=other)
    reader.venue = "paper"  # type: ignore[attr-defined]
    result = _preview(path, reader=reader)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"
    _assert_informational_preview(result)
    _assert_no_identity_leak(result, _SYNTH_READ_KEY, _SYNTH_READ_KEY_OTHER, stored, other)


def test_proven_reader_identity_match_can_pass(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    stored = _paper_read_fp()
    _set_read_key_fp(path, stored)
    reader = FakeReader(api_key=_SYNTH_READ_KEY, read_key_fp=stored)
    reader.venue = "paper"  # type: ignore[attr-defined]
    result = _preview(path, reader=reader)
    assert result["can_submit"] is True
    assert result["decision"] == "pass"
    _assert_no_identity_leak(result, _SYNTH_READ_KEY, stored)


def test_independent_manual_eth_counts_beside_bot_eth(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_settings SET risk_pct=1.0 WHERE id=1")
    conn.execute(
        """
        INSERT INTO assist_quick_intent
        (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
        VALUES ('qi-eth-bot', 'paper', 'fp', 'ETHUSDT', 'scan', 'OPEN', 0, ?)
        """,
        (_NOW,),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent_plan
        (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
         planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
        VALUES ('qi-eth-bot', 'paper', 'fp', 'ETHUSDT', 'long', '0.01', '20', '2', 1, '1', 1, ?)
        """,
        (_NOW,),
    )
    conn.commit()
    conn.close()
    _insert_open_trade(
        path,
        trade_id="t-eth-manual",
        registration_id="r-eth-manual",
        symbol="ETHUSDT",
        side="long",
        risk_usdt="160",
    )
    result = _preview(
        path,
        reader=FakeReader(wallet=Decimal("10000"), available=Decimal("10000")),
        risk_pct=Decimal("0.5"),
    )
    ledger = _load_review_ledger(path)
    assert ledger.open_risk == Decimal("180")
    assert result["can_submit"] is False
    assert "portfolio_cap" in _codes(result)


def test_null_manual_risk_usdt_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        INSERT INTO assist_quick_trade
        (id, registration_id, symbol, side, risk_usdt, status)
        VALUES ('t-null-risk', 'r-null-risk', 'ETHUSDT', 'long', NULL, 'open')
        """
    )
    conn.commit()
    conn.close()
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"


def test_independent_manual_same_side_warns_with_bot_symbol(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_combined_risk_warn_pct', '1.0', ?)",
        (_NOW,),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent
        (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
        VALUES ('qi-eth-warn', 'paper', 'fp', 'ETHUSDT', 'scan', 'OPEN', 0, ?)
        """,
        (_NOW,),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_intent_plan
        (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
         planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
        VALUES ('qi-eth-warn', 'paper', 'fp', 'ETHUSDT', 'long', '0.01', '20', '2', 1, '1', 1, ?)
        """,
        (_NOW,),
    )
    conn.commit()
    conn.close()
    _insert_open_trade(
        path,
        trade_id="t-eth-warn",
        registration_id="r-eth-warn",
        symbol="ETHUSDT",
        side="long",
        risk_usdt="160",
    )
    result = _preview(path)
    assert "combined_warn" in _codes(result, key="warnings")


def _explore_unavailable_setup(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'any', ?)",
        (_NOW,),
    )
    groups = "crypto=ADAUSDT,AVAXUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    conn.execute(
        "INSERT INTO assist_explore_symbols (symbol, added_at_ms) VALUES ('AVAXUSDT', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    _seed_explore_candles(path, "AVAXUSDT")


def test_unavailable_explore_db_keeps_main_and_market_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _explore_unavailable_setup(path)
    _seed_scan_candles(path, "LINKUSDT")
    real_open_ro = __import__("jarvise_assist.quick_review_service", fromlist=["_open_ro"])._open_ro

    def fail_explore(target: Path) -> sqlite3.Connection | None:
        if Path(target).name == "assist-explore.db":
            return None
        return real_open_ro(target)

    monkeypatch.setattr("jarvise_assist.quick_review_service._open_ro", fail_explore)
    main = review_symbol(
        path,
        "BTCUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    market = review_symbol(
        path,
        "LINKUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    explore = review_symbol(
        path,
        "AVAXUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert main["preview"] is not None
    assert main["freshness"]["candles"] == "fresh"
    assert main["decision"] == "pass"
    assert market["preview"] is not None
    assert market["freshness"]["candles"] == "fresh"
    assert explore["decision"] != "pass"
    assert explore["preview"] is None or explore["preview"]["can_submit"] is False


def test_explore_file_appearing_after_exists_check_never_opens_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'any', ?)",
        (_NOW,),
    )
    groups = "crypto=ADAUSDT,AVAXUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    conn.execute(
        "INSERT INTO assist_explore_symbols (symbol, added_at_ms) VALUES ('AVAXUSDT', ?)",
        (_NOW,),
    )
    conn.commit()
    conn.close()
    explore = path.parent / "assist-explore.db"
    assert not explore.exists()
    _seed_explore_candles(path, "AVAXUSDT")
    before = _user_version(explore)
    open_db_calls: list[object] = []

    def boom_open_db(*args: object, **kwargs: object) -> sqlite3.Connection:
        open_db_calls.append((args, kwargs))
        raise AssertionError("writable open_db")

    monkeypatch.setattr("jarvise_assist.quick_regime.open_db", boom_open_db)
    real_is_file = Path.is_file

    def hidden(self: Path) -> bool:
        if self.name == "assist-explore.db":
            return False
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", hidden)
    result = review_symbol(
        path,
        "AVAXUSDT",
        side="long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
    )
    assert open_db_calls == []
    assert _user_version(explore) == before
    assert result["decision"] != "pass"
    assert result["preview"] is None or result["preview"]["can_submit"] is False


def test_priced_bnb_commission_matches_canonical_ledger(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    closed_at = _NOW - 1_000
    _insert_closed_bot_loss(
        path,
        "fee-bnb-priced",
        closed_at_ms=closed_at,
        net_usdt="-1",
        trade_base=160,
        commission="0.01",
        commission_asset="BNB",
        asset_price="600",
    )
    canonical = _canonical_day_loss(path)
    expected_r = _canonical_closed_net_r(path, "fee-bnb-priced")
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.day_loss_usdt == canonical
    assert dict(ledger.closed)[closed_at] == expected_r
    assert canonical == Decimal("7")


def test_unpriced_bnb_commission_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_closed_bot_loss(
        path,
        "fee-bnb-unpriced",
        closed_at_ms=_NOW - 1_000,
        net_usdt="-1",
        trade_base=170,
        commission="0.01",
        commission_asset="BNB",
        asset_price=None,
    )
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        settings = load_ledger_settings(conn)
        _loss, incomplete = day_gross_loss_usdt(
            conn,
            "paper",
            "fp",
            settings,
            day_start_ms=_DAY_START,
            day_end_ms=_DAY_END,
        )
    finally:
        conn.close()
    assert incomplete is True
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"


def test_nonzero_fee_without_commission_asset_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_closed_bot_loss(
        path,
        "fee-missing-asset",
        closed_at_ms=_NOW - 1_000,
        net_usdt="-1",
        trade_base=180,
        commission="1",
        commission_asset="",
    )
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        settings = load_ledger_settings(conn)
        _loss, incomplete = day_gross_loss_usdt(
            conn,
            "paper",
            "fp",
            settings,
            day_start_ms=_DAY_START,
            day_end_ms=_DAY_END,
        )
    finally:
        conn.close()
    assert incomplete is True
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"


@pytest.mark.parametrize("asset", ["BNFCR", "USDC", "FDUSD", "BFUSD"])
def test_canonical_pegged_assets_match_ledger(tmp_path: Path, asset: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    closed_at = _NOW - 1_000
    _insert_closed_bot_loss(
        path,
        f"fee-{asset.lower()}",
        closed_at_ms=closed_at,
        net_usdt="-1",
        trade_base=190,
        commission="0.25",
        commission_asset=asset,
    )
    canonical = _canonical_day_loss(path)
    expected_r = _canonical_closed_net_r(path, f"fee-{asset.lower()}")
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.day_loss_usdt == canonical
    assert dict(ledger.closed)[closed_at] == expected_r
    assert canonical == Decimal("1.25")


def _set_main_risk_pct(path: Path, risk_pct: str = "1.0") -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE assist_settings SET risk_pct=? WHERE id=1", (float(risk_pct),))
        conn.commit()
    finally:
        conn.close()


def _disable_day_caps(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        for key in ("quick_day_loss_cap_r", "quick_day_loss_cap_pct"):
            conn.execute(
                "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, '0', 'test', ?)",
                (key, _NOW),
            )
        conn.commit()
    finally:
        conn.close()


def _insert_plan_attempt(
    path: Path,
    intent_id: str,
    symbol: str,
    side: str,
    *,
    planned_risk_u: str,
    with_lifecycle: bool,
    with_plan: bool = True,
    state: str = "WORKING_LIMIT",
) -> None:
    conn = sqlite3.connect(path)
    try:
        if with_lifecycle:
            conn.execute(
                """
                INSERT INTO assist_quick_intent
                (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
                VALUES (?, 'paper', 'fp', ?, 'scan', ?, 0, ?)
                """,
                (intent_id, symbol, state, _NOW),
            )
        if with_plan:
            conn.execute(
                """
                INSERT INTO assist_quick_intent_plan
                (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
                 planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
                VALUES (?, 'paper', 'fp', ?, ?, '0.01', ?, '2', 1, '1', 1, ?)
                """,
                (intent_id, symbol, side, planned_risk_u, _NOW),
            )
        conn.execute(
            """
            INSERT INTO assist_quick_attempt
            (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
             planned_used, created_at_ms, updated_at_ms)
            VALUES (?, ?, 'paper', 'fp', ?, 'limit', ?, 'SENT', 0, ?, ?)
            """,
            (f"at-{intent_id}", intent_id, symbol, f"jv-{intent_id}", _NOW, _NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_closed_bot_qtys(
    path: Path,
    intent_id: str,
    *,
    closed_at_ms: int,
    entry_qty: str | None,
    exit_qty: str | None,
    trade_base: int,
    state: str = "FLAT",
    net_usdt: str = "-1",
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES (?, 'paper', 'fp', 'ETHUSDT', 'scan', ?, 1, ?)
            """,
            (intent_id, state, closed_at_ms),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES (?, 'paper', 'fp', 'ETHUSDT', 'long', '0.01', '1', '2', 1, '1', ?, ?)
            """,
            (intent_id, max(1, trade_base - 1), closed_at_ms - 1_000),
        )
        if entry_qty is not None:
            entry_attempt = f"at-{intent_id}"
            conn.execute(
                """
                INSERT INTO assist_quick_attempt
                (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
                 terminal_outcome, planned_used, created_at_ms, updated_at_ms)
                VALUES (?, ?, 'paper', 'fp', 'ETHUSDT', 'entry', ?, 'TERMINAL', 'FILLED', 0, ?, ?)
                """,
                (entry_attempt, intent_id, f"jv-{intent_id}", closed_at_ms - 500, closed_at_ms - 500),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_order_ref
                (venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role, created_at_ms)
                VALUES ('paper', 'fp', 'ETHUSDT', 'regular', ?, ?, ?, 'created', ?)
                """,
                (str(trade_base), entry_attempt, intent_id, closed_at_ms - 500),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_fill
                (venue, account_fp, symbol, trade_id, order_id, qty_signed, price, realized_pnl,
                 commission, commission_asset, asset_price, event_ts_ms, intent_id, attempt_id, leg, first_seen_at_ms)
                VALUES ('paper', 'fp', 'ETHUSDT', ?, ?, ?, '100', '0', '0', 'USDT', NULL, ?, ?, ?, 'entry', ?)
                """,
                (
                    trade_base,
                    f"e-{intent_id}",
                    entry_qty,
                    closed_at_ms - 500,
                    intent_id,
                    entry_attempt,
                    closed_at_ms,
                ),
            )
        if exit_qty is not None:
            signed = exit_qty if str(exit_qty).startswith("-") else f"-{exit_qty}"
            close_attempt = f"at-{intent_id}-x"
            conn.execute(
                """
                INSERT INTO assist_quick_attempt
                (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
                 terminal_outcome, planned_used, created_at_ms, updated_at_ms)
                VALUES (?, ?, 'paper', 'fp', 'ETHUSDT', 'sl', ?, 'TERMINAL', 'FILLED', 0, ?, ?)
                """,
                (close_attempt, intent_id, f"jv-{intent_id}-x", closed_at_ms, closed_at_ms),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_order_ref
                (venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role, created_at_ms)
                VALUES ('paper', 'fp', 'ETHUSDT', 'regular', ?, ?, ?, 'created', ?)
                """,
                (str(trade_base + 1), close_attempt, intent_id, closed_at_ms),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_fill
                (venue, account_fp, symbol, trade_id, order_id, qty_signed, price, realized_pnl,
                 commission, commission_asset, asset_price, event_ts_ms, intent_id, attempt_id, leg, first_seen_at_ms)
                VALUES ('paper', 'fp', 'ETHUSDT', ?, ?, ?, '99', ?, '0', 'USDT', NULL, ?, ?, ?, 'sl', ?)
                """,
                (
                    trade_base + 1,
                    f"x-{intent_id}",
                    signed,
                    net_usdt,
                    closed_at_ms,
                    intent_id,
                    close_attempt,
                    closed_at_ms,
                ),
            )
            conn.execute(
                """
                INSERT INTO assist_quick_event
                (intent_id, venue, symbol, kind, detail_json, created_at_ms)
                VALUES (?, 'paper', 'ETHUSDT', 'generation_flat', ?, ?)
                """,
                (intent_id, json.dumps({"op": "losses_complete"}), closed_at_ms),
            )
        conn.commit()
    finally:
        conn.close()


def _insert_null_manual_risk(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_trade
            (id, registration_id, symbol, side, risk_usdt, status)
            VALUES ('t-null-risk', 'r-null-risk', 'ETHUSDT', 'long', NULL, 'open')
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_unresolved_limit_attempt_reserves_planned_risk(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_main_risk_pct(path, "1.0")
    _insert_plan_attempt(
        path,
        "qi-limit-only",
        "ETHUSDT",
        "long",
        planned_risk_u="170",
        with_lifecycle=False,
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == 1
    assert ledger.open_risk == Decimal("170")
    result = _preview(
        path,
        reader=FakeReader(wallet=Decimal("10000"), available=Decimal("10000")),
        risk_pct=Decimal("0.5"),
    )
    assert result["can_submit"] is False
    assert result["decision"] != "pass"
    assert "portfolio_cap" in _codes(result)


def test_unresolved_limit_attempt_with_lifecycle_counts_plan_once(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_main_risk_pct(path, "1.0")
    _insert_plan_attempt(
        path,
        "qi-limit-life",
        "ETHUSDT",
        "long",
        planned_risk_u="170",
        with_lifecycle=True,
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == 1
    assert ledger.open_risk == Decimal("170")
    result = _preview(
        path,
        reader=FakeReader(wallet=Decimal("10000"), available=Decimal("10000")),
        risk_pct=Decimal("0.5"),
    )
    assert result["can_submit"] is False
    assert "portfolio_cap" in _codes(result)


def test_counted_attempt_without_plan_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_plan_attempt(
        path,
        "qi-limit-noplan",
        "ETHUSDT",
        "long",
        planned_risk_u="170",
        with_lifecycle=False,
        with_plan=False,
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"


@pytest.mark.parametrize("state", ["FLAT", "CLEANED"])
def test_over_exit_close_fails_closed(tmp_path: Path, state: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_closed_bot_qtys(
        path,
        f"over-{state.lower()}",
        closed_at_ms=_NOW - 1_000,
        entry_qty="0.01",
        exit_qty="0.02",
        trade_base=200,
        state=state,
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    assert ledger.closed == ()
    result = _preview(path)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"


@pytest.mark.parametrize("state", ["FLAT", "CLEANED"])
def test_exit_only_close_fails_closed(tmp_path: Path, state: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_closed_bot_qtys(
        path,
        f"exit-only-{state.lower()}",
        closed_at_ms=_NOW - 1_000,
        entry_qty=None,
        exit_qty="0.01",
        trade_base=210,
        state=state,
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    assert ledger.closed == ()
    result = _preview(path)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"


def test_partial_exit_close_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_closed_bot_qtys(
        path,
        "partial-exit",
        closed_at_ms=_NOW - 1_000,
        entry_qty="0.01",
        exit_qty="0.005",
        trade_base=220,
        state="FLAT",
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"


def test_balanced_close_still_counts(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    closed_at = _NOW - 1_000
    _insert_closed_bot_qtys(
        path,
        "balanced-close",
        closed_at_ms=closed_at,
        entry_qty="0.01",
        exit_qty="0.01",
        trade_base=230,
        state="FLAT",
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert len(ledger.closed) == 1
    assert dict(ledger.closed)[closed_at] == Decimal("-1")


def test_unfilled_cleanup_is_not_a_loss(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_closed_bot_loss(
        path,
        "unfilled-only",
        closed_at_ms=_NOW - 1_000,
        trade_base=240,
        state="CLEANED",
        filled=False,
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.closed == ()
    result = _preview(path)
    assert "streak_lock" not in {row["code"] for row in result["blocks"]}


def test_explore_membership_change_mid_review_stays_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'any', ?)",
        (_NOW,),
    )
    groups = "crypto=ADAUSDT,AVAXUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    conn.commit()
    mode = conn.execute("PRAGMA journal_mode").fetchone()
    conn.close()
    assert str(mode[0]).lower() == "wal"
    _seed_scan_candles(path, "LINKUSDT")
    _seed_explore_candles(path, "LINKUSDT")
    explore = path.parent / "assist-explore.db"
    before = _user_version(explore)
    open_db_calls: list[object] = []

    def boom_open_db(*args: object, **kwargs: object) -> sqlite3.Connection:
        open_db_calls.append((args, kwargs))
        raise AssertionError("writable open_db")

    monkeypatch.setattr("jarvise_assist.quick_regime.open_db", boom_open_db)
    real_trend = __import__("jarvise_assist.quick_review_service", fromlist=["quick_trend_4h"]).quick_trend_4h

    def mutate_then_trend(*args: Any, **kwargs: Any) -> Any:
        writer = sqlite3.connect(path)
        try:
            writer.execute(
                "INSERT INTO assist_explore_symbols (symbol, added_at_ms) VALUES ('LINKUSDT', ?)",
                (_NOW,),
            )
            writer.commit()
        finally:
            writer.close()
        return real_trend(*args, **kwargs)

    monkeypatch.setattr("jarvise_assist.quick_review_service.quick_trend_4h", mutate_then_trend)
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
    assert open_db_calls == []
    assert _user_version(explore) == before
    assert result["freshness"]["candles"] in {"fresh", "unavailable"}
    if result["decision"] == "pass":
        assert result["preview"] is not None
        assert result["preview"]["can_submit"] is True
        assert result["freshness"]["candles"] == "fresh"


def test_bot_ledger_mutation_after_snapshot_keeps_one_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_main_risk_pct(path, "1.0")
    _disable_day_caps(path)
    loads: list[Decimal] = []
    real_load = __import__(
        "jarvise_assist.quick_review_service", fromlist=["load_bot_ledger"]
    ).load_bot_ledger

    def wrapped(conn: sqlite3.Connection, **kwargs: Any) -> Any:
        ledger = real_load(conn, **kwargs)
        loads.append(ledger.open_risk)
        if len(loads) == 1:
            _insert_plan_attempt(
                path,
                "qi-mutated",
                "ETHUSDT",
                "long",
                planned_risk_u="170",
                with_lifecycle=True,
                state="OPEN",
            )
        return ledger

    monkeypatch.setattr("jarvise_assist.quick_review_service.load_bot_ledger", wrapped)
    result = _preview(
        path,
        reader=FakeReader(wallet=Decimal("10000"), available=Decimal("10000")),
        risk_pct=Decimal("0.5"),
    )
    assert loads
    assert len(set(loads)) == 1
    later = _load_review_ledger(path)
    assert later.count == 1
    assert later.open_risk == Decimal("170")
    if loads[0] == Decimal("0"):
        assert result["can_submit"] is True
        assert result["decision"] == "pass"
    else:
        assert result["can_submit"] is False
        assert result["decision"] != "pass"


def test_conflicting_reader_key_and_fingerprint_never_passes(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    stored = _paper_read_fp(_SYNTH_READ_KEY)
    _set_read_key_fp(path, stored)
    reader = FakeReader(api_key=_SYNTH_READ_KEY_OTHER, read_key_fp=stored)
    reader.venue = "paper"  # type: ignore[attr-defined]
    result = _preview(path, reader=reader)
    assert result["can_submit"] is False
    assert result["decision"] != "pass"
    _assert_informational_preview(result)
    _assert_no_identity_leak(result, _SYNTH_READ_KEY, _SYNTH_READ_KEY_OTHER, stored)


@pytest.mark.parametrize("account_state", ["missing", "unconfirmed", "rotating"])
def test_missing_account_null_manual_risk_fails_closed_without_raising(
    tmp_path: Path, account_state: str
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_null_manual_risk(path)
    conn = sqlite3.connect(path)
    try:
        if account_state == "missing":
            conn.execute("DELETE FROM assist_quick_account WHERE venue='paper'")
        elif account_state == "unconfirmed":
            conn.execute("UPDATE assist_quick_account SET confirmed_by_owner=0 WHERE venue='paper'")
        else:
            conn.execute("UPDATE assist_quick_account SET rotation_pending=1 WHERE venue='paper'")
        conn.commit()
    finally:
        conn.close()
    try:
        ledger = _load_review_ledger(path)
        result = review_symbol(
            path,
            "BTCUSDT",
            side="long",
            entry=Decimal("100"),
            stop=Decimal("99"),
            reader=FakeReader(),
            now_ms=_NOW,
            leverage=5,
        )
    except Exception as exc:  # noqa: BLE001
        raise AssertionError("missing account with NULL manual risk must not raise") from exc
    assert ledger.ok is False
    assert ledger.open_risk != Decimal("0") or ledger.reason != "account_missing"
    assert result["decision"] != "pass"
    assert result["preview"] is None or result["preview"]["can_submit"] is False
    assert (
        "account_missing" in {row["code"] for row in result["reasons"]} or result["decision"] == "unavailable"
    )


def test_settings_and_manual_risk_share_one_main_snapshot(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_main_risk_pct(path, "1.0")
    _disable_day_caps(path)
    _insert_open_trade(
        path,
        trade_id="t-snap",
        registration_id="r-snap",
        symbol="ETHUSDT",
        side="long",
        risk_usdt="170",
    )
    conn = sqlite3.connect(path)
    mode = conn.execute("PRAGMA journal_mode").fetchone()
    conn.close()
    assert str(mode[0]).lower() == "wal"

    @dataclass
    class MutatingReader(FakeReader):
        def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
            writer = sqlite3.connect(path)
            try:
                writer.execute("UPDATE assist_settings SET risk_pct=0.5 WHERE id=1")
                writer.execute("UPDATE assist_quick_trade SET risk_usdt=80 WHERE id='t-snap'")
                writer.commit()
            finally:
                writer.close()
            return self.wallet, self.available

    result = _preview(
        path,
        reader=MutatingReader(wallet=Decimal("10000"), available=Decimal("10000")),
        risk_pct=Decimal("0.5"),
    )
    later = sqlite3.connect(path)
    try:
        risk_pct = later.execute("SELECT risk_pct FROM assist_settings WHERE id=1").fetchone()[0]
        manual = later.execute("SELECT risk_usdt FROM assist_quick_trade WHERE id='t-snap'").fetchone()[0]
    finally:
        later.close()
    assert float(risk_pct) == 0.5
    assert float(manual) == 80.0
    assert result["can_submit"] is False
    assert result["decision"] != "pass"
    assert "portfolio_cap" in _codes(result)


def _seed_scan_schema(scan: Path) -> None:
    conn = sqlite3.connect(scan)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scan_run (
                run_id INTEGER PRIMARY KEY,
                started_ms INTEGER NOT NULL,
                finished_ms INTEGER,
                top_n INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS scan_row (
                run_id INTEGER NOT NULL,
                rank_by_volume INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                quote_volume REAL NOT NULL,
                bars_4h INTEGER NOT NULL,
                action TEXT,
                regime TEXT,
                confidence REAL,
                analysis_bar_open_ms INTEGER,
                skip_reason TEXT,
                PRIMARY KEY (run_id, rank_by_volume),
                UNIQUE (run_id, symbol)
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _publish_scan_trend(scan: Path, symbol: str, action: str = "long") -> None:
    conn = sqlite3.connect(scan)
    try:
        conn.execute(
            """
            INSERT INTO scan_run (run_id, started_ms, finished_ms, top_n, status)
            VALUES (1, ?, ?, 10, 'complete')
            """,
            (_NOW - 1_000, _NOW - 500),
        )
        conn.execute(
            """
            INSERT INTO scan_row
            (run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime,
             confidence, analysis_bar_open_ms, skip_reason)
            VALUES (1, 1, ?, 1000, 80, ?, 'trend', 0.8, ?, NULL)
            """,
            (symbol, action, _ANALYSIS_TS),
        )
        conn.commit()
    finally:
        conn.close()


def _market_only_scan_setup(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'any', ?)",
        (_NOW,),
    )
    groups = "crypto=ADAUSDT,AVAXUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
    conn.execute(
        "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
        ("quick_corr_groups", groups, _NOW),
    )
    conn.commit()
    conn.close()
    selected = path.parent / "selected-scan.db"
    conn = sqlite3.connect(selected)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_technicals (
                symbol TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                timeframe TEXT NOT NULL,
                open REAL, high REAL, low REAL, close REAL, volume REAL,
                PRIMARY KEY (symbol, timestamp, timeframe)
            )
            """
        )
        _seed_candles(conn, "LINKUSDT", include_1h=True)
        conn.commit()
    finally:
        conn.close()
    _seed_scan_schema(selected)
    default_scan = path.parent / "assist-scan.db"
    _seed_scan_candles(path, "LINKUSDT")
    _seed_scan_schema(default_scan)
    _publish_scan_trend(default_scan, "LINKUSDT", "long")
    return selected


def test_review_does_not_fallback_to_default_scan_trend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    selected = _market_only_scan_setup(path)
    monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "on")
    latest_calls: list[object] = []
    real_latest = __import__("jarvise_assist.quick_regime", fromlist=["latest_scan"]).latest_scan

    def wrapped_latest(*args: Any, **kwargs: Any) -> Any:
        latest_calls.append((args, kwargs))
        return real_latest(*args, **kwargs)

    monkeypatch.setattr("jarvise_assist.quick_regime.latest_scan", wrapped_latest)
    result = preview_order(
        path,
        "LINKUSDT",
        "long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
        scan_db_path=selected,
    )
    assert latest_calls == []
    assert result["entry"] is not None
    assert result["size"] is not None
    assert Decimal(str(result["risk_pct"])) == Decimal("0.25")


def _set_open_quick_risk(path: Path, risk: Decimal) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE assist_quick_intent SET state='CLEANED', position_flat=1 WHERE intent_id LIKE 'qi-open%'"
        )
        intent_id = f"qi-open-{risk}"
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES (?, 'paper', 'fp', 'ETHUSDT', 'scan', 'OPEN', 0, ?)
            """,
            (intent_id, _NOW),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES (?, 'paper', 'fp', 'ETHUSDT', 'long', '0.01', ?, '2', 1, '1', 1, ?)
            """,
            (intent_id, str(risk), _NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _review_risk_limit(result: dict[str, Any]) -> str | None:
    for row in result["blocks"]:
        if row["code"] == "review_risk_cap":
            return None if row["limit"] is None else str(row["limit"])
    return None


def test_missing_streak_row_two_losses_blocks_submit(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 3_600_000
    for i in range(2):
        _insert_closed_bot_loss(path, f"loss-{i}", closed_at_ms=day + i * 1_000, trade_base=10 + i * 2)
    result = _preview(path)
    assert result["can_submit"] is False
    assert "streak_lock" in {row["code"] for row in result["blocks"]}


def test_assist_risk_one_percent_effective_review_cap_is_two(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_settings SET risk_pct=1.0 WHERE id=1")
    conn.execute("UPDATE assist_quick_settings SET cap_pct=5.0 WHERE id=1")
    conn.commit()
    conn.close()
    reader = FakeReader(wallet=Decimal("10000"), available=Decimal("10000"))
    base = _preview(path, reader=reader, risk_pct=Decimal("0.5"))
    assert base["entry"] is not None and base["size"] is not None
    new_risk = abs(Decimal(str(base["entry"])) - Decimal(str(base["sl"]))) * Decimal(str(base["size"]))
    wallet = Decimal("10000")
    _set_open_quick_risk(path, wallet * Decimal("2.01") / Decimal("100") - new_risk)
    over = _preview(path, reader=reader, risk_pct=Decimal("0.5"))
    assert over["can_submit"] is False
    assert "review_risk_cap" in {row["code"] for row in over["blocks"]}
    assert Decimal(str(_review_risk_limit(over))) == Decimal("2")


def test_review_policy_cannot_relax_live_streak_or_risk_cap(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 3_600_000
    for i in range(2):
        _insert_closed_bot_loss(path, f"loss-{i}", closed_at_ms=day + i * 1_000, trade_base=10 + i * 2)
    relaxed_streak = _preview(path, policy=ReviewPolicy(max_consec_losses=5))
    assert relaxed_streak["can_submit"] is False
    assert "streak_lock" in {row["code"] for row in relaxed_streak["blocks"]}

    tight_dir = tmp_path / "tight-streak"
    tight_dir.mkdir()
    tight_path = _db(tight_dir, cap="5.0")
    _raise_live_caps(tight_path)
    _insert_closed_bot_loss(tight_path, "loss-0", closed_at_ms=day, trade_base=10)
    tightened_streak = _preview(tight_path, policy=ReviewPolicy(max_consec_losses=1))
    assert tightened_streak["can_submit"] is False
    assert "streak_lock" in {row["code"] for row in tightened_streak["blocks"]}

    risk_dir = tmp_path / "risk"
    risk_dir.mkdir()
    risk_path = _db(risk_dir, cap="5.0")
    _raise_live_caps(risk_path)
    conn = sqlite3.connect(risk_path)
    conn.execute("UPDATE assist_settings SET risk_pct=1.0 WHERE id=1")
    conn.commit()
    conn.close()
    reader = FakeReader(wallet=Decimal("10000"), available=Decimal("10000"))
    base = _preview(risk_path, reader=reader, risk_pct=Decimal("0.5"))
    new_risk = abs(Decimal(str(base["entry"])) - Decimal(str(base["sl"]))) * Decimal(str(base["size"]))
    wallet = Decimal("10000")
    _set_open_quick_risk(risk_path, wallet * Decimal("2.01") / Decimal("100") - new_risk)
    relaxed_cap = _preview(
        risk_path,
        reader=reader,
        risk_pct=Decimal("0.5"),
        policy=ReviewPolicy(risk_cap_pct=Decimal("5.0")),
    )
    assert relaxed_cap["can_submit"] is False
    assert "review_risk_cap" in {row["code"] for row in relaxed_cap["blocks"]}
    assert Decimal(str(_review_risk_limit(relaxed_cap))) == Decimal("2")

    _set_open_quick_risk(risk_path, wallet * Decimal("1.50") / Decimal("100") - new_risk)
    tightened_cap = _preview(
        risk_path,
        reader=reader,
        risk_pct=Decimal("0.5"),
        policy=ReviewPolicy(risk_cap_pct=Decimal("1.0")),
    )
    assert tightened_cap["can_submit"] is False
    assert "review_risk_cap" in {row["code"] for row in tightened_cap["blocks"]}
    assert Decimal(str(_review_risk_limit(tightened_cap))) == Decimal("1.0")


def test_preview_tif_follows_quick_entry_types(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    market = _preview(path)
    assert market["tif"] is None
    assert market["entry_type"] == "MARKET"

    _set_config(path, "quick_entry_types", "limit")
    limit = _preview(path)
    assert limit["tif"] == "GTD"
    assert limit["entry_type"] == "LIMIT"


def test_settings_inert_streak_default_parity_pin() -> None:
    from jarvise_assist.quick_live.settings_inert import inert_default
    from jarvise_assist.quick_streak import QUICK_MAX_CONSEC_LOSSES_DEFAULT

    assert QUICK_MAX_CONSEC_LOSSES_DEFAULT == 2
    assert inert_default("quick_max_consec_losses") == QUICK_MAX_CONSEC_LOSSES_DEFAULT
    assert inert_default("quick_max_consec_losses") == 2


def test_scan_run_published_after_snapshot_is_not_consumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    selected = _market_only_scan_setup(path)
    monkeypatch.setenv("JARVISE_ASSIST_MARKET_SCAN", "on")
    latest_calls: list[object] = []
    real_latest = __import__("jarvise_assist.quick_regime", fromlist=["latest_scan"]).latest_scan

    def wrapped_latest(*args: Any, **kwargs: Any) -> Any:
        latest_calls.append((args, kwargs))
        return real_latest(*args, **kwargs)

    monkeypatch.setattr("jarvise_assist.quick_regime.latest_scan", wrapped_latest)
    real_scan_snapshot = __import__(
        "jarvise_assist.quick_review_service", fromlist=["_scan_snapshot"]
    )._scan_snapshot

    def publish_then_snapshot(scan_conn: sqlite3.Connection | None, now_ms: int) -> Any:
        _publish_scan_trend(selected, "LINKUSDT", "long")
        return real_scan_snapshot(scan_conn, now_ms)

    monkeypatch.setattr("jarvise_assist.quick_review_service._scan_snapshot", publish_then_snapshot)
    result = preview_order(
        path,
        "LINKUSDT",
        "long",
        entry=Decimal("100"),
        stop=Decimal("99"),
        reader=FakeReader(),
        now_ms=_NOW,
        leverage=5,
        scan_db_path=selected,
    )
    assert latest_calls == []
    assert result["entry"] is not None
    assert result["size"] is not None
    assert Decimal(str(result["risk_pct"])) == Decimal("0.25")


def _set_inert(path: Path, key: str, value: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
            (key, value, _NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _set_config(path: Path, key: str, value: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES (?, ?, ?)",
            (key, value, _NOW),
        )
        conn.commit()
    finally:
        conn.close()


def test_margin_override_cannot_relax_40_percent_block(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    wallet = Decimal("10000")
    base = _preview(path, reader=FakeReader(wallet=wallet, available=wallet), leverage=5)
    assert base["size"] is not None
    new_margin = Decimal(str(base["margin"]))
    target = wallet * REVIEW_MARGIN_HARD_BLOCK_PCT / Decimal("100")
    existing_pass = target - new_margin
    existing_block = target - new_margin + (wallet * Decimal("0.0001"))
    passed = _preview(
        path,
        reader=FakeReader(
            wallet=wallet,
            available=wallet,
            positions=[_pos("ETHUSDT", margin=existing_pass)],
        ),
        leverage=5,
        policy=ReviewPolicy(margin_hard_block_pct=Decimal("100")),
    )
    blocked = _preview(
        path,
        reader=FakeReader(
            wallet=wallet,
            available=wallet,
            positions=[_pos("ETHUSDT", margin=existing_block)],
        ),
        leverage=5,
        policy=ReviewPolicy(margin_hard_block_pct=Decimal("100")),
    )
    assert "margin_hard_block" not in _codes(passed)
    assert "margin_hard_block" in _codes(blocked)
    assert blocked["can_submit"] is False


def test_open_position_override_cannot_relax_two_position_cap(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_intent(path, "qi-1", "ETHUSDT", "long")
    one = _preview(path, policy=ReviewPolicy(open_position_cap=1))
    assert one["can_submit"] is False
    assert "open_positions" in _codes(one)
    _insert_intent(path, "qi-2", "SOLUSDT", "short")
    two = _preview(path, policy=ReviewPolicy(open_position_cap=5))
    assert two["can_submit"] is False
    assert "open_positions" in _codes(two)


def test_concurrent_five_with_default_day_cap_is_refused(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _set_inert(path, "quick_max_concurrent", "5")
    result = _preview(path)
    assert result["can_submit"] is False
    assert "policy_invalid" in _codes(result) or "settings_missing" in _codes(result)


def test_review_policy_invariants_match_canonical_live_policy() -> None:
    from jarvise_assist.quick_live.policy import load_policy_settings, validate_invariants

    defaults = load_policy_settings()
    assert validate_invariants(defaults, Decimal("0.5"), Decimal("6")) == ()
    review_defaults = load_policy_settings(
        {
            "quick_day_loss_cap_r": "2",
            "quick_day_loss_cap_pct": "1.0",
            "quick_cap_tol_pct": "2",
            "quick_max_concurrent": "2",
            "quick_cost_notional_per_u": "10",
            "quick_funding_horizon_h": "8",
            "quick_funding_est_bps_per_8h": "1",
        }
    )
    assert validate_invariants(review_defaults, Decimal("0.5"), Decimal("6")) == ()

    invalid = load_policy_settings({"quick_max_concurrent": "5"})
    live = validate_invariants(invalid, Decimal("0.5"), Decimal("6"))
    review = validate_invariants(
        load_policy_settings(
            {
                "quick_day_loss_cap_r": "2",
                "quick_day_loss_cap_pct": "1.0",
                "quick_cap_tol_pct": "2",
                "quick_max_concurrent": "5",
                "quick_cost_notional_per_u": "10",
                "quick_funding_horizon_h": "8",
                "quick_funding_est_bps_per_8h": "1",
            }
        ),
        Decimal("0.5"),
        Decimal("6"),
    )
    assert live
    assert review == live


def test_automatic_sizing_respects_frozen_day_budget(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    frozen = _preview(
        path,
        reader=FakeReader(wallet=Decimal("10000"), available=Decimal("10000")),
        leverage=5,
    )
    grown = _preview(
        path,
        reader=FakeReader(wallet=Decimal("15000"), available=Decimal("15000")),
        leverage=5,
    )
    assert frozen["size"] is not None and grown["size"] is not None
    assert grown["size"] == frozen["size"]
    grown_risk = abs(Decimal(str(grown["entry"])) - Decimal(str(grown["sl"]))) * Decimal(str(grown["size"]))
    fee = Decimal(str(grown["size"])) * Decimal(str(grown["entry"])) * Decimal("0.0012")
    assert grown_risk + fee <= Decimal("50")


def test_expected_funding_can_tip_day_cap_from_pass_to_block(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_funding_est_bps_per_8h", "0")
    dry = _preview(path, leverage=5)
    assert dry["size"] is not None
    proposed = abs(Decimal(str(dry["entry"])) - Decimal(str(dry["sl"]))) * Decimal(str(dry["size"]))
    proposed += Decimal(str(dry["size"])) * Decimal(str(dry["entry"])) * Decimal("0.0012")
    room = Decimal("5") * Decimal("50") * Decimal("1.02")
    loss = room - proposed
    assert loss > 0
    _insert_closed_bot_loss(path, "cap-loss", closed_at_ms=_NOW - 1_000, net_usdt=str(-loss), trade_base=80)
    passed = _preview(path, leverage=5)
    assert "day_cap" not in _codes(passed)

    _set_inert(path, "quick_funding_est_bps_per_8h", "1")
    blocked = _preview(path, leverage=5)
    assert blocked["can_submit"] is False
    assert "day_cap" in _codes(blocked)


@pytest.mark.parametrize("raw", ["-1", "21", "nope"])
def test_invalid_stored_streak_fails_closed(tmp_path: Path, raw: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_max_consec_losses", raw)
    result = _preview(path)
    assert result["can_submit"] is False


def test_stored_streak_zero_stays_off_and_missing_defaults_to_two(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 3_600_000
    for i in range(2):
        _insert_closed_bot_loss(path, f"loss-{i}", closed_at_ms=day + i * 1_000, trade_base=10 + i * 2)
    missing = _preview(path)
    assert missing["can_submit"] is False
    assert "streak_lock" in _codes(missing)
    _set_inert(path, "quick_max_consec_losses", "0")
    off = _preview(path)
    assert "streak_lock" not in _codes(off)


@pytest.mark.parametrize("raw", ["10", "61", "nope"])
def test_invalid_limit_ttl_fails_closed(tmp_path: Path, raw: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_config(path, "quick_entry_types", "limit")
    _set_config(path, "quick_limit_ttl_min", raw)
    result = _preview(path)
    assert result["can_submit"] is False


@pytest.mark.parametrize(("raw", "expected"), [("11", 11), ("60", 60)])
def test_valid_limit_ttl_is_kept(tmp_path: Path, raw: str, expected: int) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_config(path, "quick_entry_types", "limit")
    _set_config(path, "quick_limit_ttl_min", raw)
    result = _preview(path)
    assert result["entry_type"] == "LIMIT"
    assert result["tif"] == "GTD"
    assert result["quick_limit_ttl_min"] == expected


def test_missing_limit_ttl_defaults_to_sixty(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_config(path, "quick_entry_types", "limit")
    result = _preview(path)
    assert result["entry_type"] == "LIMIT"
    assert result["tif"] == "GTD"
    assert result["quick_limit_ttl_min"] == 60


def test_invalid_entry_type_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_config(path, "quick_entry_types", "stop")
    result = _preview(path)
    assert result["can_submit"] is False


def test_setting_read_error_cannot_authorize_submit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)

    def boom(*_args: object, **_kwargs: object) -> str | None:
        raise sqlite3.Error("inert read failed")

    monkeypatch.setattr("jarvise_assist.quick_review_service._read_inert_text", boom)
    try:
        result = _preview(path)
    except sqlite3.Error:
        pytest.fail("setting read error must fail closed without raising")
    assert result["can_submit"] is False


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize(
    ("bid", "ask", "entry", "stop"),
    [
        (Decimal("100"), Decimal("100"), Decimal("100"), None),
        (Decimal("99.99"), Decimal("100.01"), Decimal("100.01"), Decimal("99")),
        (Decimal("99.99"), Decimal("100.01"), Decimal("99.99"), Decimal("101")),
    ],
)
def test_market_preview_does_not_refuse_marketable_prices(
    tmp_path: Path,
    side: str,
    bid: Decimal,
    ask: Decimal,
    entry: Decimal,
    stop: Decimal | None,
) -> None:
    if side == "long" and stop is None:
        stop = Decimal("99")
    if side == "short" and stop is None:
        stop = Decimal("101")
    if side == "long" and entry == Decimal("99.99"):
        pytest.skip("long crossing case uses ask")
    if side == "short" and entry == Decimal("100.01"):
        pytest.skip("short crossing case uses bid")
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(
        path,
        side=side,
        entry=entry,
        stop=stop,
        reader=FakeReader(bid=bid, ask=ask),
    )
    assert result["entry_type"] == "MARKET"
    assert result["tif"] is None
    assert "marketable" not in _codes(result)


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize(
    ("bid", "ask", "entry", "stop"),
    [
        (Decimal("100"), Decimal("100"), Decimal("100"), None),
        (Decimal("99.99"), Decimal("100.01"), Decimal("100.01"), Decimal("99")),
        (Decimal("99.99"), Decimal("100.01"), Decimal("99.99"), Decimal("101")),
    ],
)
def test_limit_preview_refuses_marketable_prices(
    tmp_path: Path,
    side: str,
    bid: Decimal,
    ask: Decimal,
    entry: Decimal,
    stop: Decimal | None,
) -> None:
    if side == "long" and stop is None:
        stop = Decimal("99")
    if side == "short" and stop is None:
        stop = Decimal("101")
    if side == "long" and entry == Decimal("99.99"):
        pytest.skip("long crossing case uses ask")
    if side == "short" and entry == Decimal("100.01"):
        pytest.skip("short crossing case uses bid")
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_config(path, "quick_entry_types", "limit")
    result = _preview(
        path,
        side=side,
        entry=entry,
        stop=stop,
        reader=FakeReader(bid=bid, ask=ask),
    )
    assert result["entry_type"] == "LIMIT"
    assert result["tif"] == "GTD"
    assert "marketable" in _codes(result)
    assert result["can_submit"] is False


def test_book_read_failure_stays_fail_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(path, reader=FakeReader(fail_book=True))
    assert result["can_submit"] is False
    assert "book" in _codes(result)


def _ast_number(node: ast.AST) -> object:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Decimal":
        return Decimal(str(ast.literal_eval(node.args[0])))
    if isinstance(node, ast.Name) and node.id == "MAX_CONCURRENT_DEFAULT":
        return 2
    return ast.literal_eval(node)


def _all_in_stop_loss(result: dict[str, Any]) -> Decimal:
    qty = Decimal(str(result["size"]))
    entry = Decimal(str(result["entry"]))
    stop = Decimal(str(result["sl"]))
    return abs(entry - stop) * qty + qty * entry * Decimal("0.0012")


def _update_day_record(path: Path, **fields: object) -> None:
    assignments = ", ".join(f"{key}=?" for key in fields)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            f"UPDATE assist_quick_day_record SET {assignments} WHERE venue='paper' AND account_fp='fp'",
            tuple(fields.values()),
        )
        conn.commit()
    finally:
        conn.close()


def test_explicit_risk_cannot_exceed_frozen_unit_budget(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(path, leverage=5, risk_pct=Decimal("0.75"))
    assert result["size"] is not None
    assert _all_in_stop_loss(result) > Decimal("50")
    assert result["can_submit"] is False


def test_live_equity_includes_unrealized_and_caps_sizing_budget(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(
        path,
        leverage=5,
        reader=FakeReader(
            wallet=Decimal("10000"),
            available=Decimal("10000"),
            unrealized="-2000",
        ),
    )
    assert result["size"] is not None
    assert _all_in_stop_loss(result) <= Decimal("40")


def test_missing_unrealized_evidence_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)

    class SnapshotOnly:
        def __init__(self) -> None:
            self._inner = FakeReader(positions=[_pos("ETHUSDT", margin=Decimal("10"))])

        def __getattr__(self, name: str) -> Any:
            if name == "cached_unrealized_usdt":
                raise AttributeError(name)
            return getattr(self._inner, name)

    try:
        result = _preview(path, reader=SnapshotOnly())
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"missing unrealized evidence must fail closed without raising: {exc}")
    assert result["can_submit"] is False


def test_current_risk_invalidates_day_cap_invariants(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.policy import load_policy_settings, validate_invariants

    path = _db(tmp_path, cap="5.0")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE assist_quick_settings SET risk_pct=1.0 WHERE id=1")
    conn.commit()
    conn.close()
    settings = load_policy_settings({"quick_day_loss_cap_pct": "1.0", "quick_max_concurrent": "2"})
    current = validate_invariants(settings, Decimal("1"), Decimal("6"))
    frozen = validate_invariants(settings, Decimal("0.5"), Decimal("6"))
    assert current
    assert frozen == ()
    assert (
        validate_invariants(
            load_policy_settings(
                {
                    "quick_day_loss_cap_r": "2",
                    "quick_day_loss_cap_pct": "1.0",
                    "quick_cap_tol_pct": "2",
                    "quick_max_concurrent": "2",
                    "quick_cost_notional_per_u": "10",
                    "quick_funding_horizon_h": "8",
                    "quick_funding_est_bps_per_8h": "1",
                }
            ),
            Decimal("1"),
            Decimal("6"),
        )
        == current
    )
    result = _preview(path)
    assert result["can_submit"] is False
    assert "policy_invalid" in _codes(result)


def _registry_call_key(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
        return None
    if node.func.id not in {"inert_default", "inert_by_name", "_inert_int"} or not node.args:
        return None
    if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        return node.args[0].value
    return None


def test_review_service_defaults_and_bounds_match_settings_inert() -> None:
    from jarvise_assist.quick_live.settings_inert import inert_by_name
    from jarvise_assist.quick_review_service import (
        MAX_CONCURRENT_DEFAULT,
        STREAK_MIN_R_DEFAULT,
        TP2_DEFAULT_R,
    )

    assert TP2_DEFAULT_R == Decimal(str(inert_by_name("quick_tp2_r").default))  # type: ignore[union-attr]
    assert STREAK_MIN_R_DEFAULT == Decimal(str(inert_by_name("quick_streak_min_r").default))  # type: ignore[union-attr]
    assert MAX_CONCURRENT_DEFAULT == inert_by_name("quick_max_concurrent").default  # type: ignore[union-attr]

    source = _SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    found: dict[str, tuple[object, object, object]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Name) or func.id not in {"_setting_decimal", "_setting_int"}:
            continue
        if len(node.args) < 3 or not isinstance(node.args[1], ast.Constant):
            continue
        key = str(node.args[1].value)
        default_node = node.args[2]
        registry_key = _registry_call_key(default_node)
        if registry_key is None and isinstance(default_node, ast.Call):
            # Decimal(str(inert_default("key"))) or int(inert_default("key"))
            for child in ast.walk(default_node):
                registry_key = _registry_call_key(child)
                if registry_key is not None:
                    break
        if (
            registry_key is None
            and isinstance(default_node, ast.Name)
            and default_node.id == "MAX_CONCURRENT_DEFAULT"
        ):
            registry_key = "quick_max_concurrent"
        entry = inert_by_name(key)
        assert entry is not None, key
        assert registry_key == key
        keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        minimum = keywords.get("minimum")
        maximum = keywords.get("maximum")
        if entry.kind == "int":
            assert minimum is not None and maximum is not None
            min_key = _registry_call_key(minimum)
            max_key = _registry_call_key(maximum)
            if min_key is None:
                assert _ast_number(minimum) == entry.minimum
            if max_key is None:
                assert _ast_number(maximum) == entry.maximum
        else:
            assert minimum is not None and maximum is not None
            assert Decimal(str(_ast_number(minimum))) == Decimal(str(entry.decimal_min))
            assert Decimal(str(_ast_number(maximum))) == Decimal(str(entry.decimal_max))
        found[key] = (registry_key, minimum, maximum)
    expected_keys = {
        "quick_day_loss_cap_r",
        "quick_day_loss_cap_pct",
        "quick_cap_tol_pct",
        "quick_max_concurrent",
        "quick_cost_notional_per_u",
        "quick_funding_horizon_h",
        "quick_funding_est_bps_per_8h",
    }
    assert expected_keys <= set(found)


@pytest.mark.parametrize(
    "fields",
    [
        {"u": "100"},
        {"frozen_at_ms": _NOW + 1},
        {"reset_hhmm": "7:30"},
        {"u": "0"},
    ],
)
def test_invalid_frozen_day_record_fails_closed(tmp_path: Path, fields: dict[str, object]) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    if fields.get("u") == "100":
        _set_inert(path, "quick_max_concurrent", "1")
    _update_day_record(path, **fields)
    try:
        result = _preview(path)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"invalid day record must fail closed without raising: {exc}")
    assert result["can_submit"] is False


_RESET_0730_START = 1_766_104_200_000
_RESET_0730_END = 1_766_190_600_000
_RESET_0730_ID = "2025-12-19@0730"


def _btc_exchange_info() -> dict[str, Any]:
    return {
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "filters": [
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                ],
            }
        ]
    }


def _open_pos_row(
    symbol: str,
    *,
    unrealized: str | None,
    margin: str = "10",
    amt: str = "0.1",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": symbol,
        "positionSide": "BOTH",
        "positionAmt": amt,
        "entryPrice": "100",
        "markPrice": "100",
        "positionInitialMargin": margin,
        "marginAsset": "USDT",
    }
    if unrealized is not None:
        row["unRealizedProfit"] = unrealized
    return row


class _ProductionReader:
    def __init__(
        self,
        *,
        wallet: str = "10000",
        available: str = "10000",
        positions: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.position_queries: list[str] = []
        rows = list(positions or [])

        def handler(request: httpx.Request) -> httpx.Response:
            path = urlparse(str(request.url)).path
            self.calls.append(path)
            if path == "/fapi/v3/positionRisk":
                self.position_queries.append(str(request.url.query))
                return httpx.Response(200, content=json.dumps(rows))
            if path == "/fapi/v3/balance":
                return httpx.Response(
                    200,
                    content=json.dumps([{"asset": "USDT", "balance": wallet, "availableBalance": available}]),
                )
            if path == "/fapi/v1/openOrders":
                return httpx.Response(200, content=b"[]")
            if path == "/fapi/v1/openAlgoOrders":
                return httpx.Response(200, content=b"[]")
            if path == "/fapi/v1/ticker/bookTicker":
                return httpx.Response(200, content=json.dumps({"bidPrice": "99.99", "askPrice": "100.01"}))
            if path == "/fapi/v1/premiumIndex":
                return httpx.Response(200, content=json.dumps({"markPrice": "100"}))
            if path == "/fapi/v1/exchangeInfo":
                return httpx.Response(200, content=json.dumps(_btc_exchange_info()))
            return httpx.Response(404, content=b"{}")

        self.http = httpx.Client(transport=httpx.MockTransport(handler))
        auth = BinanceAuth(api_key=_SYNTH_READ_KEY, hmac_secret="synthetic-review-hmac")
        self.client = BinanceFuturesClient(auth, client=self.http, base_url="https://fapi.binance.com")

    def close(self) -> None:
        self.http.close()


def _preview_production(path: Path, reader: _ProductionReader, **kwargs: Any) -> dict[str, Any]:
    try:
        return _preview(path, reader=reader.client, **kwargs)
    finally:
        reader.close()


def test_production_reader_unrelated_loss_sizes_on_live_equity(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    reader = _ProductionReader(
        positions=[_open_pos_row("ETHUSDT", unrealized="-2000")],
    )
    try:
        result = _preview(path, reader=reader.client, leverage=5)
    except Exception as exc:  # noqa: BLE001
        reader.close()
        pytest.fail(f"production reader preview must not raise: {exc}")
    reader.close()
    assert result["size"] is not None
    assert result["freshness"]["equity"] == "8000"
    assert _all_in_stop_loss(result) <= Decimal("40")
    assert reader.calls.count("/fapi/v3/positionRisk") == 1
    assert all("symbol=" not in query for query in reader.position_queries)


def test_production_reader_sums_multiple_position_unrealized(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    reader = _ProductionReader(
        positions=[
            _open_pos_row("ETHUSDT", unrealized="-1500"),
            _open_pos_row("SOLUSDT", unrealized="-500", amt="1"),
        ],
    )
    result = _preview_production(path, reader, leverage=5)
    assert result["size"] is not None
    assert result["freshness"]["equity"] == "8000"
    assert _all_in_stop_loss(result) <= Decimal("40")


def test_production_reader_empty_positions_use_wallet_equity(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    reader = _ProductionReader(positions=[])
    result = _preview_production(path, reader, leverage=5)
    assert result["size"] is not None
    assert result["freshness"]["equity"] == "10000"
    assert _all_in_stop_loss(result) <= Decimal("50")


@pytest.mark.parametrize("unrealized", [None, "bad", "NaN"])
def test_production_reader_missing_or_malformed_unrealized_fails_closed(
    tmp_path: Path, unrealized: str | None
) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    reader = _ProductionReader(positions=[_open_pos_row("ETHUSDT", unrealized=unrealized)])
    try:
        result = _preview(path, reader=reader.client, leverage=5)
    except Exception as exc:  # noqa: BLE001
        reader.close()
        pytest.fail(f"missing unrealized evidence must fail closed without raising: {exc}")
    reader.close()
    assert result["can_submit"] is False
    assert result["size"] is None or result["freshness"].get("account") == "unavailable"


@pytest.mark.parametrize(
    ("wallet", "available"),
    [("NaN", "10000"), ("Infinity", "10000"), ("10000", "NaN"), ("10000", "Infinity")],
)
def test_non_finite_wallet_or_available_fails_closed(tmp_path: Path, wallet: str, available: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    reader = _ProductionReader(wallet=wallet, available=available, positions=[])
    try:
        result = _preview(path, reader=reader.client, leverage=5)
    except Exception as exc:  # noqa: BLE001
        reader.close()
        pytest.fail(f"non-finite wallet evidence must fail closed without raising: {exc}")
    reader.close()
    assert result["can_submit"] is False


def test_mid_day_reset_keeps_frozen_midnight_window(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_day_reset_time", "07:30")
    result = _preview(path, leverage=5)
    assert result["size"] is not None
    assert result["can_submit"] is True
    assert _all_in_stop_loss(result) <= Decimal("50")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        ledger = load_bot_ledger(conn, now_ms=_NOW)
    finally:
        conn.close()
    assert ledger.ok is True
    assert ledger.day_id == _DAY_ID
    assert ledger.day_unit == Decimal("50")
    assert ledger.risk_pct_frozen == Decimal("0.5")


def test_overlapping_active_day_windows_fail_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_day_record
            (venue, account_fp, day_id, day_start_ms, day_end_ms, reset_hhmm,
             day_start_equity, risk_pct_frozen, u, frozen_at_ms)
            VALUES ('paper', 'fp', ?, ?, ?, '07:30', '10000', '0.5', '50', ?)
            """,
            (_RESET_0730_ID, _RESET_0730_START, _RESET_0730_END, _RESET_0730_START),
        )
        conn.commit()
    finally:
        conn.close()
    try:
        result = _preview(path, leverage=5)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"overlapping day windows must fail closed without raising: {exc}")
    assert result["can_submit"] is False


@pytest.mark.parametrize("reset", ["", "7:30", "24:00"])
def test_invalid_reset_setting_fails_closed_with_midnight_day(tmp_path: Path, reset: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_day_reset_time", reset)
    try:
        result = _preview(path, leverage=5)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"invalid reset setting must fail closed without raising: {exc}")
    assert result["can_submit"] is False


def test_absent_reset_setting_keeps_midnight_default(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    result = _preview(path, leverage=5)
    assert result["size"] is not None
    assert result["can_submit"] is True


_TTL_MS = 900_000


def _load_review_ledger_at(path: Path, now_ms: int) -> Any:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return load_bot_ledger(conn, now_ms=now_ms)
    finally:
        conn.close()


def _canonical_view(path: Path, *, now_ms: int = _NOW) -> Any:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return project(conn, "paper", "fp", None, now_ms=now_ms)
    finally:
        conn.close()


def _canonical_closed(path: Path, *, now_ms: int = _NOW) -> list[tuple[int, Decimal]]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        view = project(conn, "paper", "fp", None, now_ms=now_ms)
        plans = list(conn.execute("SELECT * FROM assist_quick_intent_plan"))
        fills = list(conn.execute("SELECT * FROM assist_quick_fill"))
        rows = _closed_rows(view.intents, plans, fills, (), now_ms=now_ms)
    finally:
        conn.close()
    assert not isinstance(rows, str)
    return rows


def _canonical_slots(path: Path, *, now_ms: int = _NOW) -> tuple[int, list[tuple[str, str]]]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        view = project(conn, "paper", "fp", None, now_ms=now_ms)
        episodes = _episodes(conn, "paper")
    finally:
        conn.close()
    slots = 0
    positions: list[tuple[str, str]] = []
    for intent in view.intents:
        held = policy_slot(intent)
        if held == 0 and _settling(str(intent.phase), str(intent.intent_id), episodes):
            slots += 1
            continue
        slots += held
        if held > 0:
            positions.append((str(intent.symbol), str(intent.side)))
    return slots, positions


def _insert_review_plan(
    path: Path,
    intent_id: str,
    symbol: str,
    side: str,
    *,
    planned_qty: str,
    planned_risk_u: str,
    unit_usdt: str = "1",
    created_at_ms: int = _NOW,
    venue: str = "paper",
    account_fp: str = "fp",
    state: str | None = "OPEN",
    position_flat: int = 0,
    generation_start_trade_id: int = 1,
) -> None:
    conn = sqlite3.connect(path)
    try:
        if state is not None:
            conn.execute(
                """
                INSERT INTO assist_quick_intent
                (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
                VALUES (?, ?, ?, ?, 'scan', ?, ?, ?)
                """,
                (intent_id, venue, account_fp, symbol, state, position_flat, created_at_ms),
            )
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan
            (intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
             planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, '2', 1, ?, ?, ?)
            """,
            (
                intent_id,
                venue,
                account_fp,
                symbol,
                side,
                planned_qty,
                planned_risk_u,
                unit_usdt,
                generation_start_trade_id,
                created_at_ms,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_review_attempt(
    path: Path,
    intent_id: str,
    symbol: str,
    *,
    attempt_id: str | None = None,
    state: str = "TERMINAL",
    terminal_outcome: str | None = "FILLED",
    leg: str = "entry",
    venue: str = "paper",
    account_fp: str = "fp",
    created_at_ms: int = _NOW,
    dispatch: bool = False,
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_attempt
            (attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id, state,
             terminal_outcome, planned_used, dispatch_signed_ts_ms, created_at_ms, updated_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                attempt_id or f"at-{intent_id}",
                intent_id,
                venue,
                account_fp,
                symbol,
                leg,
                f"jv-{attempt_id or intent_id}",
                state,
                terminal_outcome,
                created_at_ms if dispatch else None,
                created_at_ms,
                created_at_ms,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_review_fill(
    path: Path,
    intent_id: str | None,
    symbol: str,
    *,
    trade_id: int,
    qty_signed: str,
    leg: str | None,
    event_ts_ms: int = _NOW,
    venue: str = "paper",
    account_fp: str = "fp",
    realized_pnl: str = "0",
    attempt_id: str | None = None,
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_fill
            (venue, account_fp, symbol, trade_id, order_id, qty_signed, price, realized_pnl,
             commission, commission_asset, asset_price, event_ts_ms, intent_id, attempt_id, leg,
             first_seen_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, '100', ?, '0', 'USDT', NULL, ?, ?, ?, ?, ?)
            """,
            (
                venue,
                account_fp,
                symbol,
                trade_id,
                f"ord-{trade_id}",
                qty_signed,
                realized_pnl,
                event_ts_ms,
                intent_id,
                attempt_id,
                leg,
                event_ts_ms,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_review_ref(
    path: Path,
    intent_id: str,
    symbol: str,
    *,
    exchange_id: str,
    attempt_id: str,
    venue: str = "paper",
    account_fp: str = "fp",
    created_at_ms: int = _NOW,
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_order_ref
            (venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id, role, created_at_ms)
            VALUES (?, ?, ?, 'regular', ?, ?, ?, 'created', ?)
            """,
            (venue, account_fp, symbol, exchange_id, attempt_id, intent_id, created_at_ms),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_generation_flat(
    path: Path,
    intent_id: str,
    symbol: str,
    *,
    op: str,
    created_at_ms: int = _NOW,
    venue: str = "paper",
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_event
            (intent_id, venue, symbol, kind, detail_json, created_at_ms)
            VALUES (?, ?, ?, 'generation_flat', ?, ?)
            """,
            (intent_id, venue, symbol, json.dumps({"op": op}), created_at_ms),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_symbol(path: Path, symbol: str) -> None:
    conn = sqlite3.connect(path)
    try:
        _seed_candles(conn, symbol)
        _seed_analysis(conn, symbol, "long")
        conn.commit()
    finally:
        conn.close()


def _insert_review_event(
    path: Path,
    *,
    kind: str,
    intent_id: str | None,
    symbol: str,
    detail: dict[str, Any],
    attempt_id: str | None = None,
    created_at_ms: int = _NOW,
    venue: str = "paper",
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_event
            (intent_id, attempt_id, venue, symbol, kind, detail_json, created_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (intent_id, attempt_id, venue, symbol, kind, json.dumps(detail), created_at_ms),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_unresolved_eth(path: Path, *, intent_id: str = "unres-eth") -> None:
    _insert_review_plan(
        path,
        intent_id,
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        created_at_ms=_NOW - 1_000,
        state="WORKING_LIMIT",
    )
    _insert_review_attempt(
        path,
        intent_id,
        "ETHUSDT",
        state="SENT",
        terminal_outcome=None,
        created_at_ms=_NOW - 500,
    )


def _seed_open_bot(
    path: Path,
    intent_id: str,
    symbol: str,
    *,
    planned_qty: str,
    planned_risk_u: str,
    unit_usdt: str,
    entry_qty: str,
    exit_qty: str | None = None,
    trade_base: int = 1,
    created_at_ms: int = _NOW - 1_000,
) -> None:
    _insert_review_plan(
        path,
        intent_id,
        symbol,
        "long",
        planned_qty=planned_qty,
        planned_risk_u=planned_risk_u,
        unit_usdt=unit_usdt,
        created_at_ms=created_at_ms,
        state="OPEN",
    )
    _insert_review_attempt(path, intent_id, symbol, created_at_ms=created_at_ms + 100)
    _insert_review_ref(
        path,
        intent_id,
        symbol,
        exchange_id=str(trade_base),
        attempt_id=f"at-{intent_id}",
        created_at_ms=created_at_ms + 100,
    )
    _insert_review_fill(
        path,
        intent_id,
        symbol,
        trade_id=trade_base,
        qty_signed=entry_qty,
        leg="entry",
        event_ts_ms=created_at_ms + 100,
        attempt_id=f"at-{intent_id}",
    )
    if exit_qty is None:
        return
    _insert_review_attempt(
        path,
        intent_id,
        symbol,
        attempt_id=f"at-{intent_id}-close",
        leg="close",
        created_at_ms=created_at_ms + 200,
    )
    _insert_review_ref(
        path,
        intent_id,
        symbol,
        exchange_id=str(trade_base + 1),
        attempt_id=f"at-{intent_id}-close",
        created_at_ms=created_at_ms + 200,
    )
    signed = exit_qty if str(exit_qty).startswith("-") else f"-{exit_qty}"
    _insert_review_fill(
        path,
        intent_id,
        symbol,
        trade_id=trade_base + 1,
        qty_signed=signed,
        leg="close",
        event_ts_ms=created_at_ms + 200,
        attempt_id=f"at-{intent_id}-close",
    )


def _seed_balanced_flat(path: Path, intent_id: str, *, state: str) -> int:
    closed_at = _NOW - 1_000
    _insert_review_plan(
        path,
        intent_id,
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        created_at_ms=closed_at - 1_000,
        state=state,
        position_flat=1,
    )
    _insert_review_attempt(path, intent_id, "ETHUSDT", created_at_ms=closed_at - 500)
    _insert_review_ref(
        path,
        intent_id,
        "ETHUSDT",
        exchange_id="55",
        attempt_id=f"at-{intent_id}",
        created_at_ms=closed_at - 500,
    )
    _insert_review_attempt(
        path,
        intent_id,
        "ETHUSDT",
        attempt_id=f"at-{intent_id}-close",
        leg="close",
        created_at_ms=closed_at,
    )
    _insert_review_ref(
        path,
        intent_id,
        "ETHUSDT",
        exchange_id="56",
        attempt_id=f"at-{intent_id}-close",
        created_at_ms=closed_at,
    )
    _insert_review_fill(
        path,
        intent_id,
        "ETHUSDT",
        trade_id=1,
        qty_signed="1",
        leg="entry",
        event_ts_ms=closed_at - 500,
        attempt_id=f"at-{intent_id}",
    )
    _insert_review_fill(
        path,
        intent_id,
        "ETHUSDT",
        trade_id=2,
        qty_signed="-1",
        leg="close",
        event_ts_ms=closed_at,
        attempt_id=f"at-{intent_id}-close",
    )
    return closed_at


def _day_cap_ready(path: Path) -> None:
    _raise_live_caps(path)
    _set_inert(path, "quick_max_concurrent", "2")
    _set_inert(path, "quick_day_loss_cap_r", "2")
    _set_inert(path, "quick_day_loss_cap_pct", "1")
    _set_inert(path, "quick_cap_tol_pct", "2")
    _set_inert(path, "quick_funding_est_bps_per_8h", "0")


def _proposed_day_risk(result: dict[str, Any]) -> Decimal:
    assert result["size"] is not None
    price = abs(Decimal(str(result["entry"])) - Decimal(str(result["sl"]))) * Decimal(str(result["size"]))
    fee = Decimal(str(result["size"])) * Decimal(str(result["entry"])) * Decimal("0.0012")
    return price + fee


def test_detached_overfill_reserves_filled_risk(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_review_plan(
        path,
        "overfill-1",
        "ETHUSDT",
        "long",
        planned_qty="4",
        planned_risk_u="4",
        unit_usdt="50",
        state="DETACHED",
    )
    _insert_review_attempt(path, "overfill-1", "ETHUSDT")
    _insert_review_ref(path, "overfill-1", "ETHUSDT", exchange_id="55", attempt_id="at-overfill-1")
    _insert_review_fill(
        path,
        "overfill-1",
        "ETHUSDT",
        trade_id=1,
        qty_signed="8",
        leg="entry",
        attempt_id="at-overfill-1",
    )
    view = _canonical_view(path)
    assert view.quick_exposure == Decimal("8")
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.open_risk >= Decimal("400")
    assert ledger.open_risk == view.quick_exposure * Decimal("50")
    result = _preview(path)
    assert result["can_submit"] is False
    assert "day_cap" in _codes(result)


def test_open_exposure_follows_qty_unless_hold_planned(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_review_plan(
        path,
        "partial-1",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="2",
        state="OPEN",
    )
    _insert_review_attempt(path, "partial-1", "ETHUSDT")
    _insert_review_ref(path, "partial-1", "ETHUSDT", exchange_id="55", attempt_id="at-partial-1")
    _insert_review_fill(
        path,
        "partial-1",
        "ETHUSDT",
        trade_id=9,
        qty_signed="0.25",
        leg="entry",
        attempt_id="at-partial-1",
    )
    view = _canonical_view(path)
    assert view.intents[0].phase == "OPEN"
    assert view.quick_exposure == Decimal("0.5")
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.open_risk == Decimal("0.5")
    _set_inert(path, "quick_ledger_open_exposure", "hold_planned")
    held = _canonical_view(path)
    assert held.quick_exposure == Decimal("2")
    held_ledger = _load_review_ledger(path)
    assert held_ledger.ok is True
    assert held_ledger.open_risk == Decimal("2")


def test_ambiguous_fill_qty_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_review_plan(
        path,
        "bad-qty",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="2",
        state="OPEN",
    )
    _insert_review_attempt(path, "bad-qty", "ETHUSDT")
    _insert_review_ref(path, "bad-qty", "ETHUSDT", exchange_id="55", attempt_id="at-bad-qty")
    _insert_review_fill(
        path,
        "bad-qty",
        "ETHUSDT",
        trade_id=3,
        qty_signed="not-a-qty",
        leg="entry",
        attempt_id="at-bad-qty",
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    assert ledger.reason == "ledger_unreadable"
    result = _preview(path)
    assert result["can_submit"] is False


def test_missing_order_ref_table_is_unavailable(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE assist_quick_order_ref")
    conn.commit()
    conn.close()
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    assert ledger.reason in {"tables_missing", "ledger_unreadable"}
    result = _preview(path)
    assert result["can_submit"] is False


def test_plan_only_reservation_holds_until_ttl(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    created = _NOW - (_TTL_MS - 1)
    _insert_review_plan(
        path,
        "plan-only",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        created_at_ms=created,
        state=None,
    )
    early = _canonical_view(path, now_ms=_NOW)
    assert early.intents[0].phase == "PLANNED"
    assert early.quick_exposure == Decimal("1")
    ledger = _load_review_ledger_at(path, _NOW)
    assert ledger.ok is True
    assert ledger.count == 1
    assert ledger.open_risk == Decimal("1")
    expired_at = created + _TTL_MS
    expired = _canonical_view(path, now_ms=expired_at)
    assert expired.intents[0].phase == "FLAT"
    assert expired.quick_exposure == Decimal("0")
    expired_slots, expired_positions = _canonical_slots(path, now_ms=expired_at)
    assert expired_slots == 1
    assert expired_positions == []
    gone = _load_review_ledger_at(path, expired_at)
    assert gone.ok is True
    assert gone.count == 1
    assert gone.open_risk == Decimal("0")
    _insert_generation_flat(path, "plan-only", "ETHUSDT", op="losses_complete", created_at_ms=expired_at)
    settled_slots, settled_positions = _canonical_slots(path, now_ms=expired_at)
    assert settled_slots == 0
    assert settled_positions == []
    settled = _load_review_ledger_at(path, expired_at)
    assert settled.ok is True
    assert settled.count == 0
    assert settled.open_risk == Decimal("0")


def test_plan_only_attempt_or_fill_blocks_expiry(tmp_path: Path) -> None:
    attempt_dir = tmp_path / "attempt"
    attempt_dir.mkdir()
    attempt_path = _db(attempt_dir, cap="5.0")
    _raise_live_caps(attempt_path)
    created = _NOW - _TTL_MS
    _insert_review_plan(
        attempt_path,
        "plan-attempt",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        created_at_ms=created,
        state=None,
    )
    _insert_review_attempt(
        attempt_path,
        "plan-attempt",
        "ETHUSDT",
        state="SENT",
        terminal_outcome=None,
        created_at_ms=created,
        dispatch=True,
    )
    late = _canonical_view(attempt_path, now_ms=_NOW)
    assert late.intents[0].phase != "FLAT"
    assert late.quick_exposure == Decimal("1")
    ledger = _load_review_ledger_at(attempt_path, _NOW)
    assert ledger.ok is True
    assert ledger.count == 1
    assert ledger.open_risk == Decimal("1")

    fill_dir = tmp_path / "fill"
    fill_dir.mkdir()
    fill_path = _db(fill_dir, cap="5.0")
    _raise_live_caps(fill_path)
    _insert_review_plan(
        fill_path,
        "plan-fill",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        created_at_ms=created,
        state="OPEN",
    )
    _insert_review_fill(
        fill_path,
        "plan-fill",
        "ETHUSDT",
        trade_id=11,
        qty_signed="1",
        leg="entry",
        event_ts_ms=created,
    )
    filled = _canonical_view(fill_path, now_ms=_NOW)
    assert filled.intents[0].phase != "FLAT"
    assert filled.quick_exposure == Decimal("1")
    fill_ledger = _load_review_ledger_at(fill_path, _NOW)
    assert fill_ledger.ok is True
    assert fill_ledger.count == 1
    assert fill_ledger.open_risk == Decimal("1")


def test_plan_only_ignores_other_venue_and_account(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_review_plan(
        path,
        "other-venue",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="9",
        venue="demo",
        account_fp="fp",
        state=None,
    )
    _insert_review_plan(
        path,
        "other-account",
        "SOLUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="9",
        venue="paper",
        account_fp="other",
        state=None,
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == 0
    assert ledger.open_risk == Decimal("0")


def test_invalid_plan_ttl_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_review_plan(
        path,
        "plan-ttl",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        state=None,
    )
    _set_inert(path, "quick_ledger_plan_no_attempt_ttl_s", "0")
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False


@pytest.mark.parametrize("state", ["FLAT", "CLEANED"])
def test_natural_flat_keeps_slot_until_losses_complete(tmp_path: Path, state: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_max_concurrent", "1")
    closed_at = _seed_balanced_flat(path, "flat-1", state=state)
    slots, positions = _canonical_slots(path)
    assert slots == 1
    assert positions == []
    view = _canonical_view(path)
    assert view.intents[0].phase == "FLAT"
    assert view.intents[0].slot == 0
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == 1
    assert dict(ledger.same_side) == {"long": 0, "short": 0}
    assert ledger.rows == ()
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "max_concurrent" in _codes(blocked)
    assert "same_side_cap" not in _codes(blocked)
    _insert_generation_flat(path, "flat-1", "ETHUSDT", op="losses_complete", created_at_ms=closed_at)
    settled_slots, settled_positions = _canonical_slots(path)
    assert settled_slots == 0
    assert settled_positions == []
    settled = _load_review_ledger(path)
    assert settled.ok is True
    assert settled.count == 0
    opened = _preview(path)
    assert "max_concurrent" not in _codes(opened)
    assert opened["can_submit"] is True


def test_settling_slot_does_not_count_as_same_side(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    closed_at = _NOW - 1_000
    _insert_review_plan(
        path,
        "flat-side",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        created_at_ms=closed_at - 1_000,
        state="FLAT",
        position_flat=1,
    )
    _insert_review_attempt(path, "flat-side", "ETHUSDT", created_at_ms=closed_at - 500)
    _insert_review_ref(
        path,
        "flat-side",
        "ETHUSDT",
        exchange_id="55",
        attempt_id="at-flat-side",
        created_at_ms=closed_at - 500,
    )
    _insert_review_attempt(
        path,
        "flat-side",
        "ETHUSDT",
        attempt_id="at-flat-side-close",
        leg="close",
        created_at_ms=closed_at,
    )
    _insert_review_ref(
        path,
        "flat-side",
        "ETHUSDT",
        exchange_id="56",
        attempt_id="at-flat-side-close",
        created_at_ms=closed_at,
    )
    _insert_review_fill(
        path,
        "flat-side",
        "ETHUSDT",
        trade_id=5,
        qty_signed="1",
        leg="entry",
        event_ts_ms=closed_at - 500,
        attempt_id="at-flat-side",
    )
    _insert_review_fill(
        path,
        "flat-side",
        "ETHUSDT",
        trade_id=6,
        qty_signed="-1",
        leg="close",
        event_ts_ms=closed_at,
        attempt_id="at-flat-side-close",
    )
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert dict(ledger.same_side)["long"] == 0
    result = _preview(path, side="long")
    assert "same_side_cap" not in _codes(result)
    assert "group_cap" not in _codes(result)


def test_unresolved_account_scope_blocks_unrelated_preview(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _seed_unresolved_eth(path)
    view = _canonical_view(path)
    assert view.unresolved_symbols == frozenset({"ETHUSDT"})
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.unresolved_symbols == frozenset({"ETHUSDT"})
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "unresolved_attempt" in _codes(blocked)
    eth = _preview(path, symbol="ETHUSDT")
    assert eth["can_submit"] is False
    assert "unresolved_attempt" in _codes(eth)


def test_unresolved_symbol_scope_allows_unrelated_preview(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _set_inert(path, "quick_ledger_unresolved_scope", "symbol")
    _seed_unresolved_eth(path)
    view = _canonical_view(path)
    assert "ETHUSDT" in view.unresolved_symbols
    blocked = _preview(path, symbol="ETHUSDT")
    assert blocked["can_submit"] is False
    assert "unresolved_attempt" in _codes(blocked)
    allowed = _preview(path)
    assert "unresolved_attempt" not in _codes(allowed)
    assert allowed["can_submit"] is True


@pytest.mark.parametrize("detail", [{}, {"op": "clear_unresolved"}])
def test_owner_clear_lifts_unresolved_attempt(tmp_path: Path, detail: dict[str, Any]) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_unresolved_eth(path)
    assert _canonical_view(path).unresolved_symbols == frozenset({"ETHUSDT"})
    _insert_review_event(
        path,
        kind="owner_clear",
        intent_id="unres-eth",
        symbol="ETHUSDT",
        detail=detail,
        attempt_id="at-unres-eth",
    )
    view = _canonical_view(path)
    assert view.unresolved_symbols == frozenset()
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.unresolved_symbols == frozenset()
    opened = _preview(path)
    assert "unresolved_attempt" not in _codes(opened)
    assert opened["can_submit"] is True


def test_resolved_ref_lifts_unresolved_attempt(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_unresolved_eth(path)
    _insert_review_ref(path, "unres-eth", "ETHUSDT", exchange_id="55", attempt_id="at-unres-eth")
    view = _canonical_view(path)
    assert view.unresolved_symbols == frozenset()
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.unresolved_symbols == frozenset()
    opened = _preview(path)
    assert "unresolved_attempt" not in _codes(opened)
    assert opened["can_submit"] is True


def test_invalid_unresolved_scope_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_ledger_unresolved_scope", "nope")
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False


def test_over_reduce_is_contradicted_working_not_flat(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _seed_open_bot(
        path,
        "over-red",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        entry_qty="1",
        exit_qty="2",
    )
    view = _canonical_view(path)
    intent = view.intents[0]
    assert intent.phase == "WORKING"
    assert intent.overfill is True
    assert intent.contradicted is True
    assert view.quick_exposure == Decimal("1")
    assert view.contradicted_symbols == frozenset({"ETHUSDT"})
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.open_exposure_u == view.quick_exposure
    assert ledger.open_risk == view.quick_exposure * Decimal("50")
    assert ledger.contradicted_symbols == view.contradicted_symbols
    assert ledger.rows == (("ETHUSDT", "long"),)
    blocked = _preview(path, symbol="ETHUSDT")
    assert blocked["can_submit"] is False
    assert "exposure_quarantine" in _codes(blocked)
    allowed = _preview(path)
    assert "exposure_quarantine" not in _codes(allowed)
    assert allowed["can_submit"] is True


def test_account_quarantine_scope_blocks_unrelated_preview(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_ledger_quarantine_scope", "account")
    _seed_open_bot(
        path,
        "over-acct",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        entry_qty="1",
        exit_qty="2",
    )
    view = _canonical_view(path)
    assert view.contradicted_symbols == frozenset({"ETHUSDT"})
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "exposure_quarantine" in _codes(blocked)


def test_active_ref_conflict_quarantines_like_canonical(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _seed_open_bot(
        path,
        "ref-own",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        entry_qty="1",
        trade_base=10,
    )
    _insert_review_attempt(
        path,
        "ref-own",
        "ETHUSDT",
        attempt_id="at-ref-claim",
        state="ABORTED",
        terminal_outcome=None,
        created_at_ms=_NOW - 700,
    )
    _insert_review_event(
        path,
        kind="contradiction",
        intent_id="ref-own",
        symbol="ETHUSDT",
        attempt_id="at-ref-claim",
        detail={"op": "ref_conflict", "kind": "regular", "exchange_id": "10", "role": "created"},
    )
    view = _canonical_view(path)
    claimed = view.intents[0]
    assert claimed.ref_conflict is True
    assert claimed.contradicted is True
    assert claimed.phase == "OPEN"
    assert view.unresolved_symbols == frozenset()
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.contradicted_symbols == view.contradicted_symbols
    blocked = _preview(path, symbol="ETHUSDT")
    assert "exposure_quarantine" in _codes(blocked)
    allowed = _preview(path)
    assert "exposure_quarantine" not in _codes(allowed)
    assert allowed["can_submit"] is True


def test_sticky_quarantine_keeps_latch_after_derived_clears(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _set_inert(path, "quick_ledger_quarantine_mode", "sticky")
    _seed_open_bot(
        path,
        "ref-own",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        entry_qty="1",
        trade_base=20,
    )
    _insert_review_attempt(
        path,
        "ref-own",
        "ETHUSDT",
        attempt_id="at-ref-claim",
        state="ABORTED",
        terminal_outcome=None,
        created_at_ms=_NOW - 700,
    )
    _insert_review_event(
        path,
        kind="contradiction",
        intent_id="ref-own",
        symbol="ETHUSDT",
        attempt_id="at-ref-claim",
        detail={"op": "ref_conflict", "kind": "regular", "exchange_id": "20", "role": "created"},
    )
    _insert_review_event(
        path,
        kind="quarantine_on",
        intent_id="ref-own",
        symbol="ETHUSDT",
        detail={"op": "enter"},
    )
    _insert_review_ref(path, "ref-own", "ETHUSDT", exchange_id="21", attempt_id="at-ref-claim")
    view = _canonical_view(path)
    claimed = view.intents[0]
    assert claimed.ref_conflict is False
    assert claimed.derived is False
    assert claimed.latched is True
    assert claimed.contradicted is True
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert "ETHUSDT" in ledger.contradicted_symbols
    blocked = _preview(path, symbol="ETHUSDT")
    assert "exposure_quarantine" in _codes(blocked)


def test_derived_quarantine_clears_when_ref_conflict_clears(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_open_bot(
        path,
        "ref-own",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        entry_qty="1",
        trade_base=30,
    )
    _insert_review_attempt(
        path,
        "ref-own",
        "ETHUSDT",
        attempt_id="at-ref-claim",
        state="ABORTED",
        terminal_outcome=None,
        created_at_ms=_NOW - 700,
    )
    _insert_review_event(
        path,
        kind="contradiction",
        intent_id="ref-own",
        symbol="ETHUSDT",
        attempt_id="at-ref-claim",
        detail={"op": "ref_conflict", "kind": "regular", "exchange_id": "30", "role": "created"},
    )
    _insert_review_event(
        path,
        kind="quarantine_on",
        intent_id="ref-own",
        symbol="ETHUSDT",
        detail={"op": "enter"},
    )
    _insert_review_ref(path, "ref-own", "ETHUSDT", exchange_id="31", attempt_id="at-ref-claim")
    view = _canonical_view(path)
    claimed = view.intents[0]
    assert claimed.ref_conflict is False
    assert claimed.contradicted is False
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.contradicted_symbols == frozenset()
    opened = _preview(path)
    assert "exposure_quarantine" not in _codes(opened)
    assert opened["can_submit"] is True


def test_invalid_quarantine_scope_fails_closed(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_ledger_quarantine_scope", "nope")
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    result = _preview(path)
    assert result["can_submit"] is False


def test_unknown_inert_key_fails_closed_like_live(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_entry_types", "limit")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        with pytest.raises(ValueError):
            load_ledger_settings(conn)
    finally:
        conn.close()
    ledger = _load_review_ledger(path)
    assert ledger.ok is False
    assert ledger.reason == "ledger_unreadable"
    result = _preview(path)
    assert result["can_submit"] is False
    assert _codes(result) & {"settings_missing", "ledger_unreadable"}


def test_cross_day_bot_exposure_uses_frozen_unit_for_day_cap(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _day_cap_ready(path)
    dry = _preview(path)
    proposed = _proposed_day_risk(dry)
    assert abs(proposed - Decimal("50")) < Decimal("0.01")
    _seed_open_bot(
        path,
        "prior-u",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1.2",
        unit_usdt="25",
        entry_qty="1",
    )
    view = _canonical_view(path)
    assert view.quick_exposure == Decimal("1.2")
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.open_exposure_u == Decimal("1.2")
    assert ledger.open_risk == Decimal("30")
    assert ledger.day_unit == Decimal("50")
    total = (view.quick_exposure * ledger.day_unit) + proposed
    room = Decimal("100") * Decimal("1.02")
    assert total > room
    assert ledger.open_risk + proposed < room
    canonical_block = day_cap_blocks_usdt(
        Decimal("0"),
        view.quick_exposure,
        proposed / ledger.day_unit,
        ledger.day_unit,
        ledger.day_equity,
        Decimal("2"),
        Decimal("1"),
        Decimal("2"),
    )
    assert canonical_block is True
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "day_cap" in _codes(blocked)
    assert "policy_invalid" not in _codes(blocked)


def test_reverse_unit_change_prices_day_cap_at_current_frozen_unit(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _day_cap_ready(path)
    conn = sqlite3.connect(path)
    try:
        _seed_day_record(conn, equity="5000", risk="0.5", unit="25")
        conn.commit()
    finally:
        conn.close()
    _set_inert(path, "quick_day_loss_cap_r", "3")
    _set_inert(path, "quick_day_loss_cap_pct", "0")
    dry = _preview(path)
    proposed = _proposed_day_risk(dry)
    _seed_open_bot(
        path,
        "prior-rev",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1.2",
        unit_usdt="50",
        entry_qty="1",
    )
    view = _canonical_view(path)
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.day_unit == Decimal("25")
    assert ledger.open_exposure_u == Decimal("1.2")
    assert ledger.open_risk == Decimal("60")
    canonical_block = day_cap_blocks_usdt(
        Decimal("0"),
        view.quick_exposure,
        proposed / ledger.day_unit,
        ledger.day_unit,
        ledger.day_equity,
        Decimal("3"),
        Decimal("0"),
        Decimal("2"),
    )
    blocked = _preview(path)
    assert ("day_cap" in _codes(blocked)) is canonical_block
    if not canonical_block:
        assert blocked["can_submit"] is True


def test_day_cap_tie_admits_at_frozen_unit(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _day_cap_ready(path)
    dry = _preview(path)
    proposed = _proposed_day_risk(dry)
    assert abs(proposed - Decimal("50")) < Decimal("0.01")
    exposure_u = Decimal("102") / Decimal("50") - proposed / Decimal("50")
    _seed_open_bot(
        path,
        "tie-u",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u=str(exposure_u),
        unit_usdt="50",
        entry_qty="1",
    )
    view = _canonical_view(path)
    ledger = _load_review_ledger(path)
    assert ledger.open_exposure_u == exposure_u
    canonical_block = day_cap_blocks_usdt(
        Decimal("0"),
        view.quick_exposure,
        proposed / ledger.day_unit,
        ledger.day_unit,
        ledger.day_equity,
        Decimal("2"),
        Decimal("1"),
        Decimal("2"),
    )
    assert canonical_block is False
    assert (view.quick_exposure * ledger.day_unit) + proposed == Decimal("102")
    opened = _preview(path)
    assert "day_cap" not in _codes(opened)
    assert opened["can_submit"] is True


def test_unfilled_cleaned_before_ttl_keeps_planned_slot(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_max_concurrent", "1")
    _insert_review_plan(
        path,
        "clean-plan",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        created_at_ms=_NOW - 1_000,
        state="CLEANED",
        position_flat=1,
    )
    view = _canonical_view(path)
    assert view.intents[0].phase == "PLANNED"
    slots, positions = _canonical_slots(path)
    assert slots == 1
    assert positions == [("ETHUSDT", "long")]
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == 1
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "max_concurrent" in _codes(blocked)


def _seed_projected_loss(
    path: Path,
    intent_id: str,
    *,
    closed_at_ms: int,
    trade_base: int,
    generation_start_trade_id: int,
    state: str | None,
) -> None:
    _insert_review_plan(
        path,
        intent_id,
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="1",
        created_at_ms=closed_at_ms - 1_000,
        state=state,
        position_flat=0,
        generation_start_trade_id=generation_start_trade_id,
    )
    _insert_review_attempt(path, intent_id, "ETHUSDT", created_at_ms=closed_at_ms - 500)
    _insert_review_ref(
        path,
        intent_id,
        "ETHUSDT",
        exchange_id=str(trade_base),
        attempt_id=f"at-{intent_id}",
        created_at_ms=closed_at_ms - 500,
    )
    _insert_review_attempt(
        path,
        intent_id,
        "ETHUSDT",
        attempt_id=f"at-{intent_id}-x",
        leg="close",
        created_at_ms=closed_at_ms,
    )
    _insert_review_ref(
        path,
        intent_id,
        "ETHUSDT",
        exchange_id=str(trade_base + 1),
        attempt_id=f"at-{intent_id}-x",
        created_at_ms=closed_at_ms,
    )
    _insert_review_fill(
        path,
        intent_id,
        "ETHUSDT",
        trade_id=trade_base,
        qty_signed="1",
        leg="entry",
        event_ts_ms=closed_at_ms - 500,
        attempt_id=f"at-{intent_id}",
    )
    _insert_review_fill(
        path,
        intent_id,
        "ETHUSDT",
        trade_id=trade_base + 1,
        qty_signed="-1",
        leg="close",
        event_ts_ms=closed_at_ms,
        attempt_id=f"at-{intent_id}-x",
        realized_pnl="-1",
    )
    _insert_generation_flat(path, intent_id, "ETHUSDT", op="losses_complete", created_at_ms=closed_at_ms)


def test_projected_flat_open_lifecycle_counts_toward_streak(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 4_000
    _seed_projected_loss(
        path, "open-loss-a", closed_at_ms=day, trade_base=10, generation_start_trade_id=1, state="OPEN"
    )
    _seed_projected_loss(
        path,
        "open-loss-b",
        closed_at_ms=day + 2_000,
        trade_base=20,
        generation_start_trade_id=11,
        state="OPEN",
    )
    view = _canonical_view(path)
    assert [(item.intent_id, item.phase) for item in view.intents] == [
        ("open-loss-a", "FLAT"),
        ("open-loss-b", "FLAT"),
    ]
    closed = _canonical_closed(path)
    assert [item[1] for item in closed] == [Decimal("-1"), Decimal("-1")]
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.closed == tuple(closed)
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "streak_lock" in _codes(blocked)


def test_projected_flat_missing_lifecycle_counts_toward_streak(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 4_000
    _seed_projected_loss(
        path, "miss-loss-a", closed_at_ms=day, trade_base=10, generation_start_trade_id=1, state=None
    )
    _seed_projected_loss(
        path,
        "miss-loss-b",
        closed_at_ms=day + 2_000,
        trade_base=20,
        generation_start_trade_id=11,
        state=None,
    )
    view = _canonical_view(path)
    assert all(item.phase == "FLAT" for item in view.intents)
    closed = _canonical_closed(path)
    assert len(closed) == 2
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.closed == tuple(closed)
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "streak_lock" in _codes(blocked)


def test_working_generation_is_excluded_from_projected_streak(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    day = _NOW - 4_000
    _seed_projected_loss(
        path, "flat-loss", closed_at_ms=day, trade_base=10, generation_start_trade_id=1, state="OPEN"
    )
    _insert_review_plan(
        path,
        "still-open",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="1",
        created_at_ms=day + 1_500,
        state="OPEN",
        generation_start_trade_id=11,
    )
    _insert_review_attempt(path, "still-open", "ETHUSDT", created_at_ms=day + 1_600)
    _insert_review_ref(
        path,
        "still-open",
        "ETHUSDT",
        exchange_id="20",
        attempt_id="at-still-open",
        created_at_ms=day + 1_600,
    )
    _insert_review_fill(
        path,
        "still-open",
        "ETHUSDT",
        trade_id=20,
        qty_signed="1",
        leg="entry",
        event_ts_ms=day + 1_600,
        attempt_id="at-still-open",
    )
    view = _canonical_view(path)
    phases = {item.intent_id: item.phase for item in view.intents}
    assert phases["flat-loss"] == "FLAT"
    assert phases["still-open"] == "OPEN"
    closed = _canonical_closed(path)
    assert len(closed) == 1
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.closed == tuple(closed)
    result = _preview(path)
    assert "streak_lock" not in _codes(result)


def test_cleared_entry_late_fill_stays_working(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _insert_review_plan(
        path,
        "late",
        "ETHUSDT",
        "long",
        planned_qty="4",
        planned_risk_u="2",
        unit_usdt="50",
        created_at_ms=_NOW - 1_000,
        state="WORKING_LIMIT",
    )
    _insert_review_attempt(
        path, "late", "ETHUSDT", state="SENT", terminal_outcome=None, created_at_ms=_NOW - 800
    )
    _insert_review_event(
        path, kind="owner_clear", intent_id="late", symbol="ETHUSDT", detail={}, attempt_id="at-late"
    )
    _insert_review_fill(
        path,
        "late",
        "ETHUSDT",
        trade_id=1,
        qty_signed="1",
        leg="entry",
        event_ts_ms=_NOW - 100,
        attempt_id="at-late",
    )
    view = _canonical_view(path)
    intent = view.intents[0]
    assert intent.phase == "WORKING"
    assert intent.exposure == Decimal("2")
    slots, positions = _canonical_slots(path)
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == slots
    assert ledger.rows == tuple(positions)
    assert ledger.open_exposure_u == view.quick_exposure
    assert ledger.open_exposure_u == Decimal("2")


def test_cleared_partial_fill_keeps_day_cap_exposure_before_and_after_close(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    path = _db(before, cap="5.0")
    _day_cap_ready(path)
    _insert_review_plan(
        path,
        "cap-before",
        "ETHUSDT",
        "long",
        planned_qty="2",
        planned_risk_u="1.2",
        unit_usdt="50",
        created_at_ms=_NOW - 1_000,
        state="WORKING_LIMIT",
    )
    _insert_review_attempt(
        path, "cap-before", "ETHUSDT", state="SENT", terminal_outcome=None, created_at_ms=_NOW - 800
    )
    _insert_review_event(
        path,
        kind="owner_clear",
        intent_id="cap-before",
        symbol="ETHUSDT",
        detail={},
        attempt_id="at-cap-before",
    )
    _insert_review_fill(
        path,
        "cap-before",
        "ETHUSDT",
        trade_id=1,
        qty_signed="1",
        leg="entry",
        event_ts_ms=_NOW - 100,
        attempt_id="at-cap-before",
    )
    view = _canonical_view(path)
    assert view.intents[0].phase == "WORKING"
    assert view.quick_exposure == Decimal("1.2")
    dry = _preview(path)
    proposed = _proposed_day_risk(dry)
    ledger = _load_review_ledger(path)
    assert ledger.open_exposure_u == view.quick_exposure
    assert day_cap_blocks_usdt(
        Decimal("0"),
        view.quick_exposure,
        proposed / ledger.day_unit,
        ledger.day_unit,
        ledger.day_equity,
        Decimal("2"),
        Decimal("1"),
        Decimal("2"),
    )
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "day_cap" in _codes(blocked)

    after = tmp_path / "after"
    after.mkdir()
    path = _db(after, cap="5.0")
    _day_cap_ready(path)
    _insert_review_plan(
        path,
        "cap-after",
        "ETHUSDT",
        "long",
        planned_qty="2",
        planned_risk_u="1.2",
        unit_usdt="50",
        created_at_ms=_NOW - 1_000,
        state="OPEN",
    )
    _insert_review_attempt(
        path, "cap-after", "ETHUSDT", state="SENT", terminal_outcome=None, created_at_ms=_NOW - 800
    )
    _insert_review_event(
        path,
        kind="owner_clear",
        intent_id="cap-after",
        symbol="ETHUSDT",
        detail={},
        attempt_id="at-cap-after",
    )
    _insert_review_fill(
        path,
        "cap-after",
        "ETHUSDT",
        trade_id=1,
        qty_signed="1",
        leg="entry",
        event_ts_ms=_NOW - 200,
        attempt_id="at-cap-after",
    )
    _insert_review_attempt(
        path, "cap-after", "ETHUSDT", attempt_id="at-cap-after-x", leg="close", created_at_ms=_NOW - 100
    )
    _insert_review_ref(
        path,
        "cap-after",
        "ETHUSDT",
        exchange_id="2",
        attempt_id="at-cap-after-x",
        created_at_ms=_NOW - 100,
    )
    _insert_review_fill(
        path,
        "cap-after",
        "ETHUSDT",
        trade_id=2,
        qty_signed="-1",
        leg="close",
        event_ts_ms=_NOW - 100,
        attempt_id="at-cap-after-x",
    )
    view = _canonical_view(path)
    assert view.intents[0].phase == "WORKING"
    assert view.intents[0].open_qty == Decimal("0")
    assert view.quick_exposure == Decimal("1.2")
    ledger = _load_review_ledger(path)
    assert ledger.open_exposure_u == view.quick_exposure
    assert ledger.closed == ()
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "day_cap" in _codes(blocked)


def test_aborted_zero_fill_is_flat_and_filled_abort_stays_working(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    path = _db(empty, cap="5.0")
    _raise_live_caps(path)
    _insert_review_plan(
        path,
        "ab0",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        created_at_ms=_NOW - 1_000,
        state="WORKING_LIMIT",
    )
    _insert_review_attempt(
        path, "ab0", "ETHUSDT", state="ABORTED", terminal_outcome=None, created_at_ms=_NOW - 800
    )
    view = _canonical_view(path)
    assert view.intents[0].phase == "FLAT"
    assert view.intents[0].exposure == Decimal("0")
    slots, positions = _canonical_slots(path)
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == slots
    assert ledger.rows == tuple(positions)
    assert ledger.open_exposure_u == view.quick_exposure

    filled = tmp_path / "filled"
    filled.mkdir()
    path = _db(filled, cap="5.0")
    _raise_live_caps(path)
    _seed_open_bot(path, "abf", "ETHUSDT", planned_qty="1", planned_risk_u="1", unit_usdt="50", entry_qty="1")
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE assist_quick_attempt SET state='ABORTED', terminal_outcome=NULL WHERE attempt_id='at-abf'"
    )
    conn.commit()
    conn.close()
    view = _canonical_view(path)
    assert view.intents[0].phase == "WORKING"
    slots, positions = _canonical_slots(path)
    ledger = _load_review_ledger(path)
    assert ledger.count == slots
    assert ledger.rows == tuple(positions)
    assert ledger.open_exposure_u == view.quick_exposure


def test_cleared_reducing_attempt_can_finish_flat(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_open_bot(
        path,
        "red",
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        entry_qty="1",
        exit_qty="1",
    )
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE assist_quick_attempt SET state='SENT', terminal_outcome=NULL WHERE attempt_id='at-red-close'"
    )
    conn.commit()
    conn.close()
    _insert_review_event(
        path, kind="owner_clear", intent_id="red", symbol="ETHUSDT", detail={}, attempt_id="at-red-close"
    )
    view = _canonical_view(path)
    assert view.intents[0].phase == "FLAT"
    slots, positions = _canonical_slots(path)
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == slots
    assert ledger.rows == tuple(positions)
    assert ledger.open_exposure_u == view.quick_exposure


def _seed_settled_balanced(path: Path, intent_id: str, *, trade_base: int, known: list[int]) -> None:
    _seed_open_bot(
        path,
        intent_id,
        "ETHUSDT",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        entry_qty="1",
        exit_qty="1",
        trade_base=trade_base,
    )
    _insert_review_event(
        path,
        kind="external_settle",
        intent_id=intent_id,
        symbol="ETHUSDT",
        detail={
            "through_trade_id": trade_base + 1,
            "boundary_ts_ms": _NOW,
            "known_trade_ids": known,
        },
    )


def test_settlement_missing_known_trade_quarantines_like_canonical(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _seed_settled_balanced(path, "set-miss", trade_base=11, known=[11])
    view = _canonical_view(path)
    assert view.intents[0].phase == "FLAT"
    assert view.intents[0].contradicted is True
    assert view.contradicted_symbols == frozenset({"ETHUSDT"})
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.contradicted_symbols == view.contradicted_symbols
    assert ledger.open_exposure_u == view.quick_exposure
    blocked = _preview(path, symbol="ETHUSDT")
    assert blocked["can_submit"] is False
    assert "exposure_quarantine" in _codes(blocked)
    allowed = _preview(path)
    assert "exposure_quarantine" not in _codes(allowed)


def test_settlement_fill_after_cutoff_quarantines_without_reopening(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _seed_settled_balanced(path, "set-after", trade_base=21, known=[21, 22])
    _insert_review_fill(
        path,
        "set-after",
        "ETHUSDT",
        trade_id=23,
        qty_signed="0.5",
        leg="entry",
        event_ts_ms=_NOW,
        attempt_id="at-set-after",
    )
    view = _canonical_view(path)
    intent = view.intents[0]
    assert intent.phase == "FLAT"
    assert intent.open_qty == Decimal("0")
    assert intent.contradicted is True
    assert view.contradicted_symbols == frozenset({"ETHUSDT"})
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.contradicted_symbols == view.contradicted_symbols
    assert ledger.open_exposure_u == view.quick_exposure
    blocked = _preview(path, symbol="ETHUSDT")
    assert blocked["can_submit"] is False
    assert "exposure_quarantine" in _codes(blocked)


@pytest.mark.parametrize("scope", ["symbol", "account"])
def test_settlement_quarantine_scope_matches_canonical(tmp_path: Path, scope: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _set_inert(path, "quick_ledger_quarantine_scope", scope)
    _seed_settled_balanced(path, "set-scope", trade_base=31, known=[31])
    view = _canonical_view(path)
    assert view.contradicted_symbols == frozenset({"ETHUSDT"})
    eth = _preview(path, symbol="ETHUSDT")
    btc = _preview(path)
    assert eth["can_submit"] is False
    assert "exposure_quarantine" in _codes(eth)
    if scope == "account":
        assert btc["can_submit"] is False
        assert "exposure_quarantine" in _codes(btc)
    else:
        assert "exposure_quarantine" not in _codes(btc)


def _seed_settled_late_attempt(path: Path, *, state: str = "SENT") -> None:
    _seed_settled_balanced(path, "set-pend", trade_base=41, known=[41, 42])
    _insert_review_attempt(
        path,
        "set-pend",
        "ETHUSDT",
        attempt_id="at-set-pend-late",
        state=state,
        terminal_outcome=None,
        created_at_ms=_NOW - 50,
    )


def _assert_review_slots_match(path: Path, expected: tuple[int, list[tuple[str, str]]]) -> None:
    slots, positions = _canonical_slots(path)
    assert (slots, positions) == expected
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.count == slots
    assert ledger.rows == tuple(positions)
    long_rows = sum(1 for _symbol, side in positions if side == "long")
    assert dict(ledger.same_side)["long"] == long_rows


def test_permanent_settle_keeps_pending_reservation(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_settled_late_attempt(path)
    view = _canonical_view(path)
    intent = view.intents[0]
    assert intent.phase == "FLAT"
    assert intent.pending is True
    assert intent.exposure == Decimal("1")
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.open_exposure_u == view.quick_exposure
    assert ledger.contradicted_symbols == view.contradicted_symbols
    _assert_review_slots_match(path, (1, [("ETHUSDT", "long")]))
    _insert_generation_flat(path, "set-pend", "ETHUSDT", op="losses_complete", created_at_ms=_NOW - 10)
    _assert_review_slots_match(path, (1, [("ETHUSDT", "long")]))
    assert _load_review_ledger(path).open_exposure_u == _canonical_view(path).quick_exposure


def test_permanent_settle_pending_eth_blocks_btc_group_cap(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _set_inert(path, "quick_ledger_unresolved_scope", "symbol")
    _set_inert(path, "quick_group_same_dir_cap", "1")
    _seed_settled_late_attempt(path)
    _slots, positions = _canonical_slots(path)
    groups = default_corr_groups()
    assert group_blocks(positions, "BTCUSDT", "long", 1, 2, groups) is True
    ledger = _load_review_ledger(path)
    assert group_blocks(list(ledger.rows), "BTCUSDT", "long", 1, 2, groups) is True
    result = _preview(path)
    assert result["can_submit"] is False
    assert "group_cap" in _codes(result)
    assert "unresolved_attempt" not in _codes(result)


def test_permanent_settle_keeps_held_slot(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_settled_late_attempt(path, state="UNKNOWN_HELD")
    view = _canonical_view(path)
    intent = view.intents[0]
    assert intent.phase == "FLAT"
    assert intent.hold is True
    assert intent.slot == 0
    assert _load_review_ledger(path).open_exposure_u == view.quick_exposure
    _assert_review_slots_match(path, (1, [("ETHUSDT", "long")]))
    _insert_generation_flat(path, "set-pend", "ETHUSDT", op="losses_complete", created_at_ms=_NOW - 10)
    _assert_review_slots_match(path, (1, [("ETHUSDT", "long")]))


@pytest.mark.parametrize("resolution", ["ref", "owner_clear"])
def test_permanent_settle_resolved_attempt_releases_slot(tmp_path: Path, resolution: str) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_settled_late_attempt(path)
    if resolution == "ref":
        _insert_review_ref(
            path,
            "set-pend",
            "ETHUSDT",
            exchange_id="99",
            attempt_id="at-set-pend-late",
            created_at_ms=_NOW - 40,
        )
    else:
        _insert_review_event(
            path,
            kind="owner_clear",
            intent_id="set-pend",
            symbol="ETHUSDT",
            detail={},
            attempt_id="at-set-pend-late",
        )
    view = _canonical_view(path)
    assert view.intents[0].pending is False
    assert view.quick_exposure == Decimal("0")
    _assert_review_slots_match(path, (1, []))
    assert _load_review_ledger(path).open_exposure_u == Decimal("0")
    _insert_generation_flat(path, "set-pend", "ETHUSDT", op="losses_complete", created_at_ms=_NOW - 10)
    _assert_review_slots_match(path, (0, []))
    assert _load_review_ledger(path).open_exposure_u == Decimal("0")


def _seed_cross_plan_hit(path: Path) -> None:
    _insert_review_plan(
        path,
        "hit-p1",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        created_at_ms=_NOW - 3_000,
        state="OPEN",
        generation_start_trade_id=1,
    )
    _insert_review_attempt(path, "hit-p1", "ETHUSDT", created_at_ms=_NOW - 2_900)
    _insert_review_ref(
        path, "hit-p1", "ETHUSDT", exchange_id="41", attempt_id="at-hit-p1", created_at_ms=_NOW - 2_900
    )
    _insert_review_fill(
        path,
        "hit-p1",
        "ETHUSDT",
        trade_id=41,
        qty_signed="1",
        leg="entry",
        event_ts_ms=_NOW - 2_900,
        attempt_id="at-hit-p1",
    )
    _insert_review_plan(
        path,
        "hit-p2",
        "ETHUSDT",
        "long",
        planned_qty="1",
        planned_risk_u="1",
        unit_usdt="50",
        created_at_ms=_NOW - 2_000,
        state="OPEN",
        generation_start_trade_id=41,
    )
    _insert_review_attempt(path, "hit-p2", "ETHUSDT", created_at_ms=_NOW - 1_900)
    _insert_review_ref(
        path, "hit-p2", "ETHUSDT", exchange_id="42", attempt_id="at-hit-p2", created_at_ms=_NOW - 1_900
    )
    _insert_review_fill(
        path,
        "hit-p2",
        "ETHUSDT",
        trade_id=42,
        qty_signed="1",
        leg="entry",
        event_ts_ms=_NOW - 1_900,
        attempt_id="at-hit-p2",
    )
    _insert_review_attempt(
        path, "hit-p2", "ETHUSDT", attempt_id="at-hit-p2-x", leg="close", created_at_ms=_NOW - 1_800
    )
    _insert_review_ref(
        path,
        "hit-p2",
        "ETHUSDT",
        exchange_id="43",
        attempt_id="at-hit-p2-x",
        created_at_ms=_NOW - 1_800,
    )
    _insert_review_fill(
        path,
        "hit-p2",
        "ETHUSDT",
        trade_id=43,
        qty_signed="-1",
        leg="close",
        event_ts_ms=_NOW - 1_800,
        attempt_id="at-hit-p2-x",
    )


def test_cross_plan_close_hit_quarantines_account_scope(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _set_inert(path, "quick_ledger_quarantine_scope", "account")
    _seed_cross_plan_hit(path)
    view = _canonical_view(path)
    first = next(item for item in view.intents if item.intent_id == "hit-p1")
    assert first.external is True
    assert first.contradicted is True
    assert view.contradicted_symbols == frozenset({"ETHUSDT"})
    ledger = _load_review_ledger(path)
    assert ledger.ok is True
    assert ledger.contradicted_symbols == view.contradicted_symbols
    blocked = _preview(path)
    assert blocked["can_submit"] is False
    assert "exposure_quarantine" in _codes(blocked)


def test_cross_plan_close_hit_symbol_scope_blocks_eth_only(tmp_path: Path) -> None:
    path = _db(tmp_path, cap="5.0")
    _raise_live_caps(path)
    _seed_symbol(path, "ETHUSDT")
    _set_inert(path, "quick_ledger_quarantine_scope", "symbol")
    _seed_cross_plan_hit(path)
    view = _canonical_view(path)
    assert view.contradicted_symbols == frozenset({"ETHUSDT"})
    ledger = _load_review_ledger(path)
    assert ledger.contradicted_symbols == view.contradicted_symbols
    eth = _preview(path, symbol="ETHUSDT")
    assert eth["can_submit"] is False
    assert "exposure_quarantine" in _codes(eth)
    btc = _preview(path)
    assert "exposure_quarantine" not in _codes(btc)


def test_shadow_reachable_r_warning_keeps_code_and_new_text() -> None:
    reason = _reason(
        "shadow_reachable_r",
        "warn",
        source="shadow_structure_gate",
        value=0.5,
        limit=1.0,
    )
    assert reason["code"] == "shadow_reachable_r"
    assert reason["severity"] == "warn"
    assert reason["limit"] == 1.0
    assert reason["text_th"] == "ที่ว่างก่อนชนแนว 4h ต่ำกว่า 1R (โหมดเงา)"
