"""QM-4 Quick API contract tests. Real QM-1/QM-2 services. No network. No src/ edits."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import ASSIST_SYMBOLS, quick_klines_1h
from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.market_scan import MARKET_SCAN_MAX_AGE_MS
from jarvise_assist.quick_review_ledger import review_key_fingerprint
from jarvise_assist.quick_review_service import REVIEW_MARGIN_HARD_BLOCK_PCT
from jarvise_assist.quick_scan import SHADOW_BARS_1H
from jarvise_ingest.db import open_db
from jarvise_ingest.timeframes import INTERVAL_MS
from jarvise_web import quick_api
from jarvise_web.app import app

_PREVIEW_FIELDS = ("entry", "sl", "tp1", "tp2", "size", "leverage", "margin", "margin_mode", "tif")
_MONEY_FIELDS = ("entry", "sl", "tp1", "size", "margin")
_REVIEW_KEYS = ("decision", "reasons", "freshness", "preview")
_ROUTES = (
    "/api/quick/market",
    "/api/quick/review?symbol=BTCUSDT",
    "/api/quick/preview?symbol=BTCUSDT&side=long",
)
_WRITE_METHODS = ("post", "put", "patch", "delete")
_SYNTH_READ_KEY = "synthetic-review-read-key"
_BKK = ZoneInfo("Asia/Bangkok")
_PREVIEW_URL = "/api/quick/preview?symbol=BTCUSDT&side=long&entry=100&stop=99&leverage=5"
_REVIEW_URL = "/api/quick/review?symbol=BTCUSDT&side=long&entry=100&stop=99&leverage=5"


def _auth_headers() -> dict[str, str]:
    token = base64.b64encode(b"owner:pw").decode()
    return {"Authorization": f"Basic {token}"}


def _clear_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_DEV_OPEN", raising=False)


def _set_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    monkeypatch.delenv("WEB_BASIC_AUTH_DEV_OPEN", raising=False)


def _client() -> TestClient:
    return TestClient(app)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _day_window(now_ms: int) -> tuple[str, int, int]:
    local = datetime.fromtimestamp(now_ms / 1000, tz=_BKK)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return f"{start.strftime('%Y-%m-%d')}@0000", int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _latest_closed_open(now_ms: int, timeframe: str) -> int:
    step = INTERVAL_MS[timeframe]
    return (now_ms // step) * step - step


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
    fail_account: bool = False
    constructed_trade_client: int = 0
    api_key: str | None = _SYNTH_READ_KEY
    read_key_fp: str | None = None
    unrealized: str = "0"
    venue: str | None = None

    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
        if self.fail_account:
            raise RuntimeError("account read failed")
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
        return list(self.algo_orders or [])

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        return [*self.open_orders(symbol=symbol), *self.open_algo_orders(symbol=symbol)]

    def book_ticker(self, symbol: str) -> dict[str, Any]:
        del symbol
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


def _seed_candles(
    conn: sqlite3.Connection,
    symbol: str,
    now_ms: int,
    *,
    include_1h: bool = True,
    bars_1h: int = 80,
) -> None:
    step_4h = INTERVAL_MS["4h"]
    last_4h = _latest_closed_open(now_ms, "4h")
    start_4h = last_4h - 79 * step_4h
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
        step_1h = INTERVAL_MS["1h"]
        last_1h = _latest_closed_open(now_ms, "1h")
        start_1h = last_1h - (bars_1h - 1) * step_1h
        for i in range(bars_1h):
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
        _seed_candles(conn, "BTCUSDT", now_ms, include_1h=True)


def _seed_account(
    conn: sqlite3.Connection, now_ms: int, *, venue: str = "paper", account_fp: str = "fp"
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO assist_quick_account
        (venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp,
         credential_era, rotation_pending, confirmed_by_owner, confirmed_at_ms, updated_at_ms)
        VALUES (?, ?, 'label', 'jvq-acctfp-v1', 't', ?, 0, 0, 1, ?, ?)
        """,
        (venue, account_fp, review_key_fingerprint(venue, _SYNTH_READ_KEY), now_ms, now_ms),
    )


def _seed_day_record(
    conn: sqlite3.Connection,
    now_ms: int,
    *,
    venue: str = "paper",
    account_fp: str = "fp",
    equity: str = "10000",
    risk: str = "0.5",
    unit: str = "50",
) -> None:
    day_id, day_start, day_end = _day_window(now_ms)
    conn.execute(
        """
        INSERT OR REPLACE INTO assist_quick_day_record
        (venue, account_fp, day_id, day_start_ms, day_end_ms, reset_hhmm,
         day_start_equity, risk_pct_frozen, u, frozen_at_ms)
        VALUES (?, ?, ?, ?, ?, '00:00', ?, ?, ?, ?)
        """,
        (venue, account_fp, day_id, day_start, day_end, equity, risk, unit, day_start),
    )


def _seed_analysis(conn: sqlite3.Connection, symbol: str, action: str, now_ms: int) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO analysis_output
        (analysis_id, timestamp, symbol, timeframe, regime_state, confidence_score, action)
        VALUES (?, ?, ?, '4h', 'trend', 0.8, ?)
        """,
        (f"{symbol}-4h", _latest_closed_open(now_ms, "4h"), symbol, action),
    )


def _checkpoint(path: Path) -> None:
    if not path.is_file():
        return
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()


def _db(tmp_path: Path, *, cap: str = "5.0", risk: str = "0.5", bars_1h: int = 80) -> Path:
    now_ms = _now_ms()
    path = tmp_path / "jarvise.db"
    conn = open_db(path)
    try:
        conn.execute(
            "UPDATE assist_quick_settings SET risk_pct=?, cap_pct=? WHERE id=1",
            (float(risk), float(cap)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_max_leverage', '5', ?)",
            (now_ms,),
        )
        _seed_candles(conn, "BTCUSDT", now_ms, bars_1h=bars_1h)
        _seed_account(conn, now_ms)
        _seed_day_record(conn, now_ms)
        _seed_analysis(conn, "BTCUSDT", "long", now_ms)
        conn.commit()
    finally:
        conn.close()
    _checkpoint(path)
    return path


def _raise_live_caps(path: Path) -> None:
    now_ms = _now_ms()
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
                (key, value, now_ms),
            )
        conn.commit()
    finally:
        conn.close()
    _checkpoint(path)


def _insert_closed_bot_loss(
    path: Path,
    intent_id: str,
    *,
    closed_at_ms: int,
    net_usdt: str = "-1",
    venue: str = "paper",
    account_fp: str = "fp",
    trade_base: int = 1,
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent
            (intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms)
            VALUES (?, ?, ?, 'ETHUSDT', 'scan', 'FLAT', 1, ?)
            """,
            (intent_id, venue, account_fp, closed_at_ms),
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
            VALUES (?, ?, 'ETHUSDT', ?, ?, '-0.01', '99', ?, '0', 'USDT', NULL, ?, ?, ?, 'sl', ?)
            """,
            (
                venue,
                account_fp,
                trade_base + 1,
                f"x-{intent_id}",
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
            VALUES (?, ?, 'ETHUSDT', 'generation_flat', ?, ?)
            """,
            (intent_id, venue, json.dumps({"op": "losses_complete"}), closed_at_ms),
        )
        conn.commit()
    finally:
        conn.close()
    _checkpoint(path)


def _seed_scan_candles(path: Path, symbol: str, now_ms: int) -> None:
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
        _seed_candles(conn, symbol, now_ms, include_1h=True)
        conn.commit()
    finally:
        conn.close()
    _checkpoint(scan)


def _seed_scan_run(path: Path, *, finished_ms: int) -> None:
    scan = path.parent / "assist-scan.db"
    conn = sqlite3.connect(scan)
    try:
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
        conn.execute(
            "INSERT INTO scan_run (run_id, started_ms, finished_ms, top_n, status) VALUES (1, ?, ?, 1, 'complete')",
            (finished_ms - 1_000, finished_ms),
        )
        conn.execute(
            """
            INSERT INTO scan_row
            (run_id, rank_by_volume, symbol, quote_volume, bars_4h, action, regime, confidence, analysis_bar_open_ms)
            VALUES (1, 1, 'BTCUSDT', 1000, 80, 'long', 'trend', 0.8, ?)
            """,
            (finished_ms,),
        )
        conn.commit()
    finally:
        conn.close()
    _checkpoint(scan)


def _http_rows(limit: int) -> list[list[object]]:
    step = INTERVAL_MS["1h"]
    now_ms = _now_ms()
    latest = _latest_closed_open(now_ms, "1h")
    start = latest - (limit - 1) * step
    rows: list[list[object]] = []
    for i in range(limit):
        open_ms = start + i * step
        rows.append([open_ms, "100", "101", "99", "100.5", "10", open_ms + step - 1])
    return rows


class _Get:
    def __init__(self, payload: object | None = None, error: BaseException | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, dict[str, object], float]] = []

    def __call__(self, path: str, params: dict[str, object], timeout: float) -> object:
        self.calls.append((path, params, timeout))
        if self.error is not None:
            raise self.error
        return self.payload


def _codes(payload: dict[str, Any]) -> set[str]:
    rows = payload.get("blocks") or payload.get("reasons") or []
    return {str(row["code"]) for row in rows if isinstance(row, dict) and "code" in row}


def _assert_http_ok(resp: Any) -> dict[str, Any]:
    assert resp.status_code != 500, resp.text
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body, dict)
    return body


def _assert_option_b(preview: dict[str, Any]) -> None:
    assert tuple(preview)[:9] == _PREVIEW_FIELDS
    for field in _MONEY_FIELDS:
        value = preview[field]
        assert value is None or isinstance(value, str)
        assert not isinstance(value, float)
    if preview.get("tp2") is not None:
        assert isinstance(preview["tp2"], str)
        assert not isinstance(preview["tp2"], float)
    assert preview["entry_type"] == "MARKET"
    assert preview["tif"] is None


def _ready_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = _db(tmp_path)
    _raise_live_caps(path)
    monkeypatch.setenv("JARVISE_DB", str(path))
    monkeypatch.setattr(quick_api, "reader", FakeReader())
    return path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sidecars(path: Path) -> set[str]:
    names = set()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            names.add(sidecar.name)
    return names


def _wal_path(path: Path) -> Path:
    return Path(str(path) + "-wal")


def _boom_open_db(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("open_db must not run")

    monkeypatch.setattr("jarvise_ingest.db.open_db", boom)
    monkeypatch.setattr("jarvise_web.app.open_db", boom)


def _to_delete_mode(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        mode = str(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
        conn.commit()
    finally:
        conn.close()
    assert mode == "delete"
    probe = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        assert str(probe.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "delete"
    finally:
        probe.close()
    assert _sidecars(path) == set()


@pytest.fixture(autouse=True)
def _reset_hooks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(quick_api, "reader", None)
    monkeypatch.setattr(quick_api, "klines_get", None)
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("JARVISE_PARTNER_PUBLIC_HOST", raising=False)
    monkeypatch.delenv("JARVISE_ASSIST_EXECUTE", raising=False)
    monkeypatch.setenv("JARVISE_LIVE_TRADING", "false")
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "off")
    _set_auth(monkeypatch)
    quick_klines_1h._clear_cache()


def test_option_b_preview_and_review_through_real_services(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ready_db(tmp_path, monkeypatch)
    preview_resp = _client().get(_PREVIEW_URL, headers=_auth_headers())
    preview = _assert_http_ok(preview_resp)
    _assert_option_b(preview)
    assert preview["entry"] is not None
    assert preview["size"] is not None
    assert preview["margin"] is not None
    assert preview["can_submit"] is True

    review_resp = _client().get(_REVIEW_URL, headers=_auth_headers())
    review = _assert_http_ok(review_resp)
    assert tuple(review)[:4] == _REVIEW_KEYS
    nested = review["preview"]
    assert nested is not None
    _assert_option_b(nested)
    assert nested["size"] == preview["size"]
    assert nested["margin"] == preview["margin"]


def test_preview_risk_pct_query_does_not_change_size_or_margin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ready_db(tmp_path, monkeypatch)
    base = _assert_http_ok(_client().get(_PREVIEW_URL, headers=_auth_headers()))
    overridden = _assert_http_ok(_client().get(_PREVIEW_URL + "&risk_pct=1.9", headers=_auth_headers()))
    _assert_option_b(base)
    _assert_option_b(overridden)
    assert overridden["size"] == base["size"]
    assert overridden["margin"] == base["margin"]


def test_venue_mismatch_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _ready_db(tmp_path, monkeypatch)
    reader = FakeReader()
    reader.venue = "live"
    monkeypatch.setattr(quick_api, "reader", reader)
    body = _assert_http_ok(_client().get(_PREVIEW_URL, headers=_auth_headers()))
    _assert_option_b(body)
    assert body["can_submit"] is False
    assert "venue_mismatch" in _codes(body)


def test_account_unavailable_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _ready_db(tmp_path, monkeypatch)
    monkeypatch.setattr(quick_api, "reader", FakeReader(fail_account=True))
    body = _assert_http_ok(_client().get(_PREVIEW_URL, headers=_auth_headers()))
    _assert_option_b(body)
    assert body["can_submit"] is False
    assert "account_unavailable" in _codes(body)


def test_margin_hard_block_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _ready_db(tmp_path, monkeypatch)
    wallet = Decimal("10000")
    base = _assert_http_ok(_client().get(_PREVIEW_URL, headers=_auth_headers()))
    assert base["margin"] is not None
    new_margin = Decimal(str(base["margin"]))
    target = wallet * REVIEW_MARGIN_HARD_BLOCK_PCT / Decimal("100")
    existing_block = target - new_margin + (wallet * Decimal("0.0001"))
    monkeypatch.setattr(
        quick_api,
        "reader",
        FakeReader(
            wallet=wallet,
            available=wallet,
            positions=[_pos("ETHUSDT", margin=existing_block)],
        ),
    )
    body = _assert_http_ok(_client().get(_PREVIEW_URL, headers=_auth_headers()))
    _assert_option_b(body)
    assert body["can_submit"] is False
    assert "margin_hard_block" in _codes(body)


def test_two_closed_bot_losses_streak_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _ready_db(tmp_path, monkeypatch)
    now_ms = _now_ms()
    _day_id, day_start, _day_end = _day_window(now_ms)
    closed_at = max(day_start + 2_000, now_ms - 60_000)
    for i in range(2):
        _insert_closed_bot_loss(
            path,
            f"loss-{i}",
            closed_at_ms=closed_at + i * 1_000,
            trade_base=10 + i * 2,
        )
    body = _assert_http_ok(_client().get(_PREVIEW_URL, headers=_auth_headers()))
    _assert_option_b(body)
    assert body["can_submit"] is False
    assert "streak_lock" in _codes(body)
    sources = {
        str(row.get("source"))
        for row in body.get("blocks") or body.get("reasons") or []
        if isinstance(row, dict) and row.get("code") == "streak_lock"
    }
    assert "quick_max_consec_losses" in sources


def test_universe_linkusdt_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _ready_db(tmp_path, monkeypatch)
    now_ms = _now_ms()
    conn = sqlite3.connect(path)
    try:
        groups = "crypto=ADAUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,LINKUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?, ?, 'test', ?)",
            ("quick_corr_groups", groups, now_ms),
        )
        conn.commit()
    finally:
        conn.close()
    _checkpoint(path)
    _seed_scan_candles(path, "LINKUSDT", now_ms)
    body = _assert_http_ok(
        _client().get(
            "/api/quick/preview?symbol=LINKUSDT&side=long&entry=100&stop=99&leverage=5",
            headers=_auth_headers(),
        )
    )
    _assert_option_b(body)
    assert body["can_submit"] is False
    assert body["refusal"] == "universe" or "universe" in _codes(body)


@pytest.mark.parametrize(
    ("query", "code"),
    (
        ("entry=100&stop=100", "stop_wrong_side"),
        ("entry=100&stop=101", "stop_wrong_side"),
        ("entry=100&stop=79", "stop_far"),
        ("entry=abc&stop=99", None),
        ("entry=100&stop=xyz", None),
    ),
)
def test_stop_and_non_numeric_refusals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, query: str, code: str | None
) -> None:
    _ready_db(tmp_path, monkeypatch)
    body = _assert_http_ok(
        _client().get(
            f"/api/quick/preview?symbol=BTCUSDT&side=long&{query}&leverage=5",
            headers=_auth_headers(),
        )
    )
    _assert_option_b(body)
    assert body["can_submit"] is False
    if code is not None:
        assert code in _codes(body) or body.get("refusal") == code


def test_market_seeded_universe_explore_and_scan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _db(tmp_path)
    now_ms = _now_ms()
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_exec_universe', 'core', ?)",
            (now_ms,),
        )
        conn.execute(
            "INSERT INTO assist_explore_symbols (symbol, added_at_ms) VALUES ('SOLUSDT', ?)",
            (now_ms,),
        )
        conn.commit()
    finally:
        conn.close()
    _checkpoint(path)
    monkeypatch.setenv("JARVISE_DB", str(path))
    _seed_scan_run(path, finished_ms=now_ms)
    body = _assert_http_ok(_client().get("/api/quick/market", headers=_auth_headers()))
    assert body["quick_exec_universe"] == "core"
    assert body["core_symbols"] == list(ASSIST_SYMBOLS)
    assert body["explore_symbols"] == ["SOLUSDT"]
    assert isinstance(body["latest_scan"], dict)
    assert body["latest_scan"]["status"] == "complete"
    assert body["latest_scan"]["rows"][0]["symbol"] == "BTCUSDT"


def test_market_stale_scan_is_null(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _db(tmp_path)
    monkeypatch.setenv("JARVISE_DB", str(path))
    stale_finished = _now_ms() - MARKET_SCAN_MAX_AGE_MS - 1
    _seed_scan_run(path, finished_ms=stale_finished)
    body = _assert_http_ok(_client().get("/api/quick/market", headers=_auth_headers()))
    assert body["latest_scan"] is None


def test_market_klines_sqlite_hit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _db(tmp_path, bars_1h=10)
    monkeypatch.setenv("JARVISE_DB", str(path))
    getter = _Get(_http_rows(10))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    body = _assert_http_ok(
        _client().get("/api/quick/market?symbol=BTCUSDT&limit=10", headers=_auth_headers())
    )
    klines = body["klines"]
    assert klines["ok"] is True
    assert klines["source"] == "sqlite"
    assert len(klines["bars"]) == 10
    assert getter.calls == []


def test_market_klines_http_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _db(tmp_path, bars_1h=3)
    monkeypatch.setenv("JARVISE_DB", str(path))
    getter = _Get(_http_rows(10))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    body = _assert_http_ok(
        _client().get("/api/quick/market?symbol=BTCUSDT&limit=10", headers=_auth_headers())
    )
    klines = body["klines"]
    assert klines["ok"] is True
    assert klines["source"] == "http"
    assert len(klines["bars"]) == 10
    assert getter.calls
    assert getter.calls[0][0] == "/fapi/v1/klines"


def test_market_klines_upstream_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _db(tmp_path, bars_1h=3)
    monkeypatch.setenv("JARVISE_DB", str(path))
    getter = _Get(error=RuntimeError("upstream down"))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    body = _assert_http_ok(
        _client().get("/api/quick/market?symbol=BTCUSDT&limit=10", headers=_auth_headers())
    )
    klines = body["klines"]
    assert klines["ok"] is False
    assert isinstance(klines["reason"], str) and klines["reason"]
    assert klines["bars"] == []


@pytest.mark.parametrize("limit", (1, SHADOW_BARS_1H))
def test_market_limit_bounds_ok(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, limit: int) -> None:
    path = _db(tmp_path, bars_1h=min(limit, 80) if limit < SHADOW_BARS_1H else 80)
    monkeypatch.setenv("JARVISE_DB", str(path))
    getter = _Get(_http_rows(limit))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    body = _assert_http_ok(
        _client().get(
            f"/api/quick/market?symbol=BTCUSDT&limit={limit}",
            headers=_auth_headers(),
        )
    )
    assert body["klines"]["ok"] is True
    assert len(body["klines"]["bars"]) == limit


@pytest.mark.parametrize("limit", (0, SHADOW_BARS_1H + 1))
def test_market_limit_out_of_range_is_422(limit: int) -> None:
    resp = _client().get(f"/api/quick/market?limit={limit}", headers=_auth_headers())
    assert resp.status_code == 422


@pytest.mark.parametrize("path", _ROUTES)
@pytest.mark.parametrize("method", _WRITE_METHODS)
def test_write_methods_are_405(path: str, method: str) -> None:
    resp = getattr(_client(), method)(path, headers=_auth_headers())
    assert resp.status_code == 405


def test_gets_leave_seeded_sqlite_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _ready_db(tmp_path, monkeypatch)
    getter = _Get(_http_rows(10))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    _boom_open_db(monkeypatch)

    before_hash = _file_sha256(path)
    before_mtime = path.stat().st_mtime_ns
    market = _client().get(
        "/api/quick/market?symbol=BTCUSDT&limit=10",
        headers=_auth_headers(),
    )
    review = _client().get(_REVIEW_URL, headers=_auth_headers())
    preview = _client().get(_PREVIEW_URL, headers=_auth_headers())
    wal = _wal_path(path)

    probe = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        before_version = probe.execute("PRAGMA data_version").fetchone()[0]
        again = _client().get(_PREVIEW_URL, headers=_auth_headers())
        after_version = probe.execute("PRAGMA data_version").fetchone()[0]
    finally:
        probe.close()

    assert market.status_code == 200
    assert review.status_code == 200
    assert preview.status_code == 200
    assert again.status_code == 200
    assert _file_sha256(path) == before_hash
    assert path.stat().st_mtime_ns == before_mtime
    assert after_version == before_version
    if wal.exists():
        assert wal.stat().st_size == 0


def test_gets_on_delete_mode_db_create_no_sidecars(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _ready_db(tmp_path, monkeypatch)
    getter = _Get(_http_rows(10))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    _to_delete_mode(path)
    _boom_open_db(monkeypatch)

    before_hash = _file_sha256(path)
    market = _client().get(
        "/api/quick/market?symbol=BTCUSDT&limit=10",
        headers=_auth_headers(),
    )
    review = _client().get(_REVIEW_URL, headers=_auth_headers())
    preview = _client().get(_PREVIEW_URL, headers=_auth_headers())

    assert market.status_code == 200
    assert review.status_code == 200
    assert preview.status_code == 200
    assert _file_sha256(path) == before_hash
    assert _sidecars(path) == set()


def test_missing_db_path_creates_no_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    missing = tmp_path / "no-such.db"
    monkeypatch.setenv("JARVISE_DB", str(missing))
    monkeypatch.setattr(quick_api, "reader", FakeReader())
    getter = _Get(_http_rows(1))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    market = _client().get("/api/quick/market?symbol=BTCUSDT&limit=1", headers=_auth_headers())
    review = _client().get("/api/quick/review?symbol=BTCUSDT", headers=_auth_headers())
    preview = _client().get("/api/quick/preview?symbol=BTCUSDT&side=long", headers=_auth_headers())
    assert market.status_code == 200
    assert review.status_code == 200
    assert preview.status_code == 200
    assert not missing.exists()
    assert _sidecars(missing) == set()


@pytest.mark.parametrize("path", _ROUTES)
def test_partner_public_host_returns_404(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", "partner-api.normfintech.cloud")
    resp = _client().get(
        path,
        headers={"Host": "partner-api.normfintech.cloud", **_auth_headers()},
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}


@pytest.mark.parametrize("path", _ROUTES)
def test_auth_unset_is_503(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    _clear_auth(monkeypatch)
    resp = _client().get(path)
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


@pytest.mark.parametrize("path", _ROUTES)
def test_auth_bad_or_missing_is_401(path: str) -> None:
    missing = _client().get(path)
    assert missing.status_code == 401
    token = base64.b64encode(b"owner:wrong").decode()
    bad = _client().get(path, headers={"Authorization": f"Basic {token}"})
    assert bad.status_code == 401


def test_symbol_normalizes_and_invalid_query_is_422(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _ready_db(tmp_path, monkeypatch)
    getter = _Get(_http_rows(1))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    body = _assert_http_ok(
        _client().get("/api/quick/market?symbol=%20btcusdt%20&limit=1", headers=_auth_headers())
    )
    assert body["klines"]["symbol"] == "BTCUSDT"
    review = _assert_http_ok(_client().get("/api/quick/review?symbol=%20btcusdt%20", headers=_auth_headers()))
    assert tuple(review)[:4] == _REVIEW_KEYS
    bad_symbol = _client().get("/api/quick/review?symbol=ethbtc", headers=_auth_headers())
    bad_leverage = _client().get(
        "/api/quick/preview?symbol=BTCUSDT&side=long&leverage=0",
        headers=_auth_headers(),
    )
    assert bad_symbol.status_code == 422
    assert bad_leverage.status_code == 422
