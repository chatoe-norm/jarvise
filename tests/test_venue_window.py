"""Main venue-window gate. Fakes only: no network, no real Redis, no Binance."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.execute import (
    BinanceTradeClient,
    ExecResult,
    VenueWindowRefused,
    run_entry_sequence,
    run_exec_recovery,
)
from jarvise_assist.store import (
    finish_exec_intent,
    insert_exec_intent,
    reset_watch_position,
    upsert_watch_position,
)
from jarvise_assist.venue_window import (
    READ_TIMEOUT_DEFAULT_S,
    READ_TIMEOUT_ENV,
    VENUE_WINDOW_MSG,
    BlockedWrite,
    WindowRead,
    acting_venue,
    blocked_write_allowed,
    classify_signed_write,
    combine_states,
    credential_era,
    db_contribution,
    effective_window_state,
    format_show,
    gate_signed_write,
    probe_allow,
    read_timeout_s,
    redis_contribution,
    row_in_scope,
    set_window_state,
    show_window,
    window_labels,
)
from jarvise_assist.watch import _cleanup_exec_linked_quick_jv
from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_ingest.db import (
    _ASSIST_VENUE_WINDOW_SQL,
    MIGRATIONS,
    SCHEMA_VERSION,
    _migrate_assist_venue_window,
    migrate,
    open_db,
    schema_version,
)
from jarvise_trade.auth import resolve_trade_auth

_RANK = {"closed": 0, "freeze_new": 1, "blocked": 2}
runner = CliRunner()


class _Rec(httpx.BaseTransport):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        params = {k: v for k, v in request.url.params.items() if k not in {"signature", "timestamp"}}
        self.calls.append((request.method.upper(), request.url.path, params))
        return httpx.Response(
            200,
            json={
                "code": 200,
                "msg": "success",
                "orderId": 1,
                "algoId": 1,
                "executedQty": "1",
                "avgPrice": "1",
                "status": "FILLED",
                "leverage": 5,
                "markPrice": "1",
            },
        )


def _client(transport: _Rec) -> BinanceTradeClient:
    http = httpx.Client(transport=transport, base_url="https://demo-fapi.binance.com")
    auth = BinanceAuth(api_key="trade-test", hmac_secret="secret")
    return BinanceTradeClient(auth, client=http, base_url="https://demo-fapi.binance.com")


def _paths(transport: _Rec) -> list[tuple[str, str]]:
    return [(method, path) for method, path, _params in transport.calls]


def _exercise(trade: BinanceTradeClient) -> None:
    trade.signed_get("/fapi/v1/premiumIndex", {"symbol": "BTCUSDT"})
    trade.set_leverage("BTCUSDT", 5)
    trade.set_isolated("BTCUSDT")
    trade.market_order(symbol="BTCUSDT", side="BUY", qty=Decimal("1"), client_id="jv-1-mkt")
    trade.place_algo_stop(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("1"),
        trigger=Decimal("90"),
        order_type="STOP_MARKET",
        client_id="jv-1-sl0",
    )
    trade.market_order(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("1"),
        reduce_only=True,
        client_id="jv-1-cls",
    )
    trade.signed_post(
        "/fapi/v1/order", {"symbol": "BTCUSDT", "side": "SELL", "type": "MARKET", "closePosition": "true"}
    )
    trade.cancel_order(symbol="BTCUSDT", order_id=9)
    trade.cancel_algo(symbol="BTCUSDT", algo_id=8)
    trade.signed_delete("/fapi/v1/batchOrders", {"symbol": "BTCUSDT"})


_CLOSED = [
    ("GET", "/fapi/v1/premiumIndex"),
    ("POST", "/fapi/v1/leverage"),
    ("POST", "/fapi/v1/marginType"),
    ("POST", "/fapi/v1/order"),
    ("POST", "/fapi/v1/algoOrder"),
    ("POST", "/fapi/v1/order"),
    ("POST", "/fapi/v1/order"),
    ("DELETE", "/fapi/v1/order"),
    ("DELETE", "/fapi/v1/algoOrder"),
    ("DELETE", "/fapi/v1/batchOrders"),
]


def _window(conn: sqlite3.Connection, state: str) -> None:
    conn.execute(
        """
        INSERT INTO assist_venue_window (id, state, set_at_ms, set_by, reason)
        VALUES (1, ?, 1, 'test', 'window')
        """,
        (state,),
    )
    conn.commit()


def _point_db(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setenv("JARVISE_DB", str(path))


def test_migration_53_is_idempotent_and_additive(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 53
    assert MIGRATIONS[-1][0] == 53
    assert MIGRATIONS[-1][1] == "assist_venue_window"
    assert MIGRATIONS[-1][3] is True
    blob = "\n".join(_ASSIST_VENUE_WINDOW_SQL).upper()
    assert "ALTER " not in blob
    assert "INSERT " not in blob
    assert "DELETE FROM" not in blob
    for statement in _ASSIST_VENUE_WINDOW_SQL:
        assert "IF NOT EXISTS" in statement

    path = tmp_path / "fresh.db"
    conn = open_db(path)
    try:
        assert schema_version(conn) == 53
        assert conn.execute("SELECT COUNT(*) FROM assist_venue_window").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM assist_main_venue_tag").fetchone()[0] == 0
        changes = conn.total_changes
        _migrate_assist_venue_window(conn)
        conn.commit()
        assert conn.total_changes == changes
        assert migrate(conn) == []
        assert schema_version(conn) == 53
        conn.execute(
            """
            INSERT INTO assist_venue_window_audit (state, set_at_ms, set_by, reason)
            VALUES ('closed', 1, 'test', 'keep')
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE assist_venue_window_audit SET reason = 'no' WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM assist_venue_window_audit WHERE id = 1")
    finally:
        conn.close()


def test_upgrade_from_52_applies_only_53(tmp_path: Path) -> None:
    from jarvise_ingest.db import SCHEMA_SQL

    path = tmp_path / "from52.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA_SQL)
        for version, _name, fn, _repair in MIGRATIONS:
            if version >= 53:
                break
            fn(conn)
            conn.execute(f"PRAGMA user_version = {int(version)}")
        conn.commit()
        assert schema_version(conn) == 52
        applied = migrate(conn)
        assert applied == ["53:assist_venue_window"]
        assert schema_version(conn) == 53
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "assist_venue_window" in names
        assert "assist_main_venue_tag" in names
        assert "assist_venue_window_audit" in names
    finally:
        conn.close()


def test_read_timeout_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(READ_TIMEOUT_ENV, raising=False)
    assert read_timeout_s() == READ_TIMEOUT_DEFAULT_S
    monkeypatch.setenv(READ_TIMEOUT_ENV, "1.5")
    assert read_timeout_s() == 1.5
    monkeypatch.setenv(READ_TIMEOUT_ENV, "0")
    assert read_timeout_s() == READ_TIMEOUT_DEFAULT_S
    monkeypatch.setenv(READ_TIMEOUT_ENV, "nope")
    assert read_timeout_s() == READ_TIMEOUT_DEFAULT_S
    monkeypatch.setenv(READ_TIMEOUT_ENV, "nan")
    assert read_timeout_s() == READ_TIMEOUT_DEFAULT_S
    monkeypatch.setenv(READ_TIMEOUT_ENV, "inf")
    assert read_timeout_s() == READ_TIMEOUT_DEFAULT_S


@pytest.mark.parametrize("db_state", ["closed", "freeze_new", "blocked"])
@pytest.mark.parametrize("redis_state", ["closed", "freeze_new", "blocked"])
def test_effective_state_is_max(db_state: str, redis_state: str) -> None:
    got = combine_states(db_state, redis_state)
    assert got == (db_state if _RANK[db_state] >= _RANK[redis_state] else redis_state)


def test_store_failure_rules() -> None:
    assert db_contribution(WindowRead(kind="missing")) == "closed"
    assert db_contribution(WindowRead(kind="unreadable")) == "blocked"
    assert db_contribution(WindowRead(kind="unknown")) == "blocked"
    assert db_contribution(WindowRead(kind="ok", state="freeze_new")) == "freeze_new"
    assert redis_contribution(WindowRead(kind="missing")) == "closed"
    assert redis_contribution(WindowRead(kind="unset")) == "freeze_new"
    assert redis_contribution(WindowRead(kind="error")) == "freeze_new"
    assert redis_contribution(WindowRead(kind="unknown")) == "freeze_new"
    assert combine_states("freeze_new", "closed") == "freeze_new"


def test_classification() -> None:
    order = "/fapi/v1/order"
    algo = "/fapi/v1/algoOrder"
    assert classify_signed_write("GET", order, {"reduceOnly": "true"}) is None
    assert classify_signed_write("HEAD", order, {"reduceOnly": "TRUE"}) is None
    assert classify_signed_write("DELETE", order, {"symbol": "BTCUSDT"}) == "protective"
    assert classify_signed_write("DELETE", algo, {}) == "protective"
    assert classify_signed_write("DELETE", "/fapi/v1/batchOrders", {}) == "protective"
    assert classify_signed_write("DELETE", "/fapi/v1/allOpenOrders", {}) == "protective"
    assert classify_signed_write("DELETE", "/fapi/v1/leverage", {"reduceOnly": "true"}) == "risk_adding"
    assert classify_signed_write("DELETE", "/api/v3/order", {}) == "risk_adding"
    assert classify_signed_write("POST", order, {"reduceOnly": "true"}) == "protective"
    assert classify_signed_write("POST", order, {"reduceOnly": " TRUE "}) == "protective"
    assert classify_signed_write("POST", order, {"closePosition": True}) == "protective"
    assert classify_signed_write("POST", algo, {"closePosition": "true"}) == "protective"
    assert classify_signed_write("POST", order, {"closePosition": "TRUE"}) == "protective"
    assert classify_signed_write("POST", order, {"reduceOnly": "false"}) == "risk_adding"
    assert classify_signed_write("POST", order, {"reduceOnly": "0"}) == "risk_adding"
    assert classify_signed_write("POST", order, {"reduceOnly": "1"}) == "risk_adding"
    assert classify_signed_write("POST", order, {"closePosition": "false"}) == "risk_adding"
    assert classify_signed_write("POST", order, {"closePosition": False}) == "risk_adding"
    assert classify_signed_write("POST", "/fapi/v1/leverage", {"reduceOnly": "true", "leverage": 5}) == (
        "risk_adding"
    )
    assert classify_signed_write("POST", "/fapi/v1/marginType", {"closePosition": "true"}) == "risk_adding"
    assert classify_signed_write("POST", "/fapi/v1/positionSide/dual", {"reduceOnly": True}) == "risk_adding"
    assert classify_signed_write("POST", "/api/v3/order", {"reduceOnly": "true"}) == "risk_adding"
    assert classify_signed_write("POST", "/fapi/v1/unknown", {"reduceOnly": "true"}) == "risk_adding"
    assert classify_signed_write("PUT", order, {"reduceOnly": "true"}) == "risk_adding"
    members = [{"reduceOnly": "true"}, {"closePosition": "TRUE"}]
    assert classify_signed_write("POST", "/fapi/v1/batchOrders", {"batchOrders": members}) == "protective"
    assert (
        classify_signed_write(
            "POST",
            "/fapi/v1/batchOrders",
            {"batchOrders": json.dumps(members)},
        )
        == "protective"
    )
    mixed = [{"reduceOnly": "true"}, {"side": "BUY"}]
    assert (
        classify_signed_write(
            "POST",
            "/fapi/v1/batchOrders",
            {"batchOrders": mixed, "reduceOnly": "true"},
        )
        == "risk_adding"
    )
    assert (
        classify_signed_write(
            "POST",
            "/fapi/v1/batchOrders",
            {"batchOrders": "not-json", "closePosition": "true"},
        )
        == "risk_adding"
    )
    assert classify_signed_write("POST", "/fapi/v1/batchOrders", {"batchOrders": []}) == "risk_adding"
    assert classify_signed_write("POST", f"{order}?recvWindow=5000", {"reduceOnly": "true"}) == "protective"


def test_allow_list_is_pure() -> None:
    assert blocked_write_allowed(probe_allow()) is True
    ok = BlockedWrite(
        origin="quick",
        venue="demo",
        trade_key_fp="trade-demo",
        read_key_fp="read-demo",
        expected_trade_fp="trade-demo",
        expected_read_fp="read-demo",
    )
    assert blocked_write_allowed(ok) is True
    assert (
        blocked_write_allowed(
            BlockedWrite(
                origin="quick",
                venue="live",
                trade_key_fp="a",
                read_key_fp="b",
                expected_trade_fp="a",
                expected_read_fp="b",
            )
        )
        is False
    )
    assert (
        blocked_write_allowed(
            BlockedWrite(
                origin="main",
                venue="demo",
                trade_key_fp="a",
                read_key_fp="b",
                expected_trade_fp="a",
                expected_read_fp="b",
            )
        )
        is False
    )
    assert (
        blocked_write_allowed(
            BlockedWrite(
                origin="quick",
                venue="demo",
                trade_key_fp="a",
                read_key_fp="",
                expected_trade_fp="a",
                expected_read_fp="b",
            )
        )
        is False
    )
    assert (
        blocked_write_allowed(
            BlockedWrite(
                origin="quick",
                venue="demo",
                trade_key_fp="a",
                read_key_fp="b",
                expected_trade_fp="other",
                expected_read_fp="b",
            )
        )
        is False
    )
    assert blocked_write_allowed(BlockedWrite(probe="quick-demo-probe-extra")) is False


def _migrated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    path = tmp_path / name
    open_db(path).close()
    _point_db(monkeypatch, path)
    return path


def test_closed_window_request_list_matches_today(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _migrated_db(tmp_path, monkeypatch, "empty.db")
    assert effective_window_state() == "closed"
    transport = _Rec()
    _exercise(_client(transport))
    assert _paths(transport) == _CLOSED
    reduce_only = transport.calls[4][2]["reduceOnly"]
    close_flag = transport.calls[5][2]["reduceOnly"]
    close_position = transport.calls[6][2]["closePosition"]
    assert reduce_only == "true"
    assert close_flag == "true"
    assert close_position == "true"


def test_freeze_new_refuses_risk_and_allows_protection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "win.db"
    conn = open_db(path)
    _window(conn, "freeze_new")
    conn.close()
    _point_db(monkeypatch, path)
    assert effective_window_state() == "freeze_new"
    transport = _Rec()
    trade = _client(transport)
    trade.signed_get("/fapi/v3/positionRisk", {"symbol": "BTCUSDT"})
    with pytest.raises(VenueWindowRefused, match=re.escape(VENUE_WINDOW_MSG)):
        trade.set_leverage("BTCUSDT", 5)
    with pytest.raises(VenueWindowRefused):
        trade.set_isolated("BTCUSDT")
    with pytest.raises(VenueWindowRefused):
        trade.market_order(symbol="BTCUSDT", side="BUY", qty=Decimal("1"), client_id="jv-1-mkt")
    trade.place_algo_stop(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("1"),
        trigger=Decimal("90"),
        order_type="STOP_MARKET",
        client_id="jv-1-sl0",
    )
    trade.market_order(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("1"),
        reduce_only=True,
        client_id="jv-1-cls",
    )
    trade.signed_post(
        "/fapi/v1/order",
        {"symbol": "BTCUSDT", "side": "SELL", "type": "MARKET", "closePosition": "true"},
    )
    trade.cancel_order(symbol="BTCUSDT", order_id=9)
    trade.cancel_algo(symbol="BTCUSDT", algo_id=8)
    trade.signed_delete("/fapi/v1/batchOrders", {"symbol": "BTCUSDT"})
    assert _paths(transport) == [
        ("GET", "/fapi/v3/positionRisk"),
        ("POST", "/fapi/v1/algoOrder"),
        ("POST", "/fapi/v1/order"),
        ("POST", "/fapi/v1/order"),
        ("DELETE", "/fapi/v1/order"),
        ("DELETE", "/fapi/v1/algoOrder"),
        ("DELETE", "/fapi/v1/batchOrders"),
    ]


def test_blocked_refuses_every_signed_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "blocked.db"
    conn = open_db(path)
    _window(conn, "blocked")
    conn.close()
    _point_db(monkeypatch, path)
    assert effective_window_state() == "blocked"
    transport = _Rec()
    trade = _client(transport)
    trade.signed_get("/fapi/v1/openOrders", None)
    for call in (
        lambda: trade.place_algo_stop(
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal("1"),
            trigger=Decimal("90"),
            order_type="STOP_MARKET",
            client_id="jv-1-sl0",
        ),
        lambda: trade.cancel_order(symbol="BTCUSDT", order_id=1),
        lambda: trade.market_order(
            symbol="BTCUSDT", side="SELL", qty=Decimal("1"), reduce_only=True, client_id="jv-1-cls"
        ),
    ):
        with pytest.raises(VenueWindowRefused, match=re.escape(VENUE_WINDOW_MSG)):
            call()
    assert _paths(transport) == [("GET", "/fapi/v1/openOrders")]
    # Quick has no signed transport on this client, so the allow-list is not consulted here.
    assert (
        gate_signed_write(
            "POST",
            "/fapi/v1/order",
            {"reduceOnly": "true"},
            allow=probe_allow(),
        )
        is None
    )
    assert gate_signed_write("POST", "/fapi/v1/order", {"reduceOnly": "true"}) == VENUE_WINDOW_MSG


@pytest.mark.venue_window_redis
def test_redis_unset_is_freeze_new(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    _migrated_db(tmp_path, monkeypatch, "empty.db")
    assert effective_window_state() == "freeze_new"
    transport = _Rec()
    trade = _client(transport)
    with pytest.raises(VenueWindowRefused):
        trade.set_leverage("BTCUSDT", 3)
    trade.cancel_order(symbol="BTCUSDT", order_id=1)
    trade.place_algo_stop(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("1"),
        trigger=Decimal("1"),
        order_type="STOP_MARKET",
        client_id="sl",
    )
    assert _paths(transport) == [
        ("DELETE", "/fapi/v1/order"),
        ("POST", "/fapi/v1/algoOrder"),
    ]


@pytest.mark.venue_window_redis
def test_redis_get_failure_is_freeze_new(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:9/0")
    _migrated_db(tmp_path, monkeypatch, "empty.db")

    class _Down:
        def get(self, _key: str) -> str:
            raise RuntimeError("down")

    monkeypatch.setattr("jarvise_assist.venue_window._redis_client", lambda _url: _Down())
    assert effective_window_state() == "freeze_new"
    transport = _Rec()
    with pytest.raises(VenueWindowRefused):
        _client(transport).market_order(symbol="BTCUSDT", side="BUY", qty=Decimal("1"), client_id="m")
    assert transport.calls == []


@pytest.mark.venue_window_redis
def test_db_unreadable_or_unknown_is_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "jarvise_assist.venue_window.read_redis_mirror",
        lambda: WindowRead(kind="ok", state="closed"),
    )
    junk = tmp_path / "junk.db"
    junk.write_text("not a database", encoding="utf-8")
    _point_db(monkeypatch, junk)
    assert effective_window_state() == "blocked"

    unknown = tmp_path / "unknown.db"
    raw = sqlite3.connect(unknown)
    raw.execute(
        """
        CREATE TABLE assist_venue_window (
            id INTEGER PRIMARY KEY,
            state TEXT,
            set_at_ms INTEGER,
            set_by TEXT,
            reason TEXT
        )
        """
    )
    raw.execute("INSERT INTO assist_venue_window VALUES (1, 'nope', 1, 't', 't')")
    raw.commit()
    raw.close()
    _point_db(monkeypatch, unknown)
    assert effective_window_state() == "blocked"
    transport = _Rec()
    with pytest.raises(VenueWindowRefused):
        _client(transport).cancel_order(symbol="BTCUSDT", order_id=1)
    assert transport.calls == []


def test_spot_auth_refused_unless_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("BINANCE_TRADE_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.setenv("BINANCE_TRADE_API_KEY", "spot-key")
    monkeypatch.setenv("BINANCE_TRADE_API_SECRET", "spot-secret")
    _migrated_db(tmp_path, monkeypatch, "empty.db")
    assert resolve_trade_auth() is not None

    path = tmp_path / "spot.db"
    conn = open_db(path)
    _window(conn, "freeze_new")
    conn.close()
    _point_db(monkeypatch, path)
    assert resolve_trade_auth() is None

    conn = open_db(path)
    conn.execute("UPDATE assist_venue_window SET state = 'blocked' WHERE id = 1")
    conn.commit()
    conn.close()
    assert resolve_trade_auth() is None


def _intent(conn: sqlite3.Connection, *, symbol: str = "DOGEUSDT") -> str:
    intent_id = insert_exec_intent(
        conn,
        kind="entry",
        symbol=symbol,
        side="short",
        preview={"qty": "1"},
        created_at_ms=10,
        expires_at_ms=20,
    )
    assert finish_exec_intent(conn, intent_id, status="unknown", result_text="unknown")
    return intent_id


def _account(conn: sqlite3.Connection, venue: str, era: int) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_account (
            venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp,
            credential_era, updated_at_ms
        ) VALUES (?, 'fp', 'label', 'jvq-acctfp-v1', 'tfp', 'rfp', ?, 1)
        """,
        (venue, era),
    )
    conn.commit()


def test_created_rows_are_tagged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "tag.db")
    try:
        _account(conn, "live", 4)
        intent_id = _intent(conn)
        row = conn.execute(
            "SELECT venue, credential_era FROM assist_main_venue_tag WHERE row_kind = 'exec_intent' AND row_id = ?",
            (intent_id,),
        ).fetchone()
        assert row is not None
        assert str(row["venue"]) == "live"
        assert int(row["credential_era"]) == 4
        conn.execute("UPDATE assist_quick_account SET credential_era = 9 WHERE venue = 'live'")
        conn.commit()
        again = conn.execute(
            "SELECT credential_era FROM assist_main_venue_tag WHERE row_id = ?",
            (intent_id,),
        ).fetchone()
        assert again is not None and int(again["credential_era"]) == 4

        monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
        demo_id = _intent(conn, symbol="ETHUSDT")
        demo = conn.execute(
            "SELECT venue, credential_era FROM assist_main_venue_tag WHERE row_id = ?",
            (demo_id,),
        ).fetchone()
        assert demo is not None
        assert str(demo["venue"]) == "demo"
        assert int(demo["credential_era"]) == 0

        monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
        upsert_watch_position(
            conn,
            {
                "symbol": "BTCUSDT",
                "position_side": "BOTH",
                "side": "long",
                "entry": 1.0,
                "qty": 1.0,
                "in_universe": 1,
                "signal_id": None,
                "initial_stop": 0.9,
                "initial_stop_source": "signal",
                "entry_time_ms": 1,
                "no_stop_latched": 0,
                "last_seen_ms": 5,
                "closed_at_ms": None,
            },
        )
        watch = conn.execute(
            """
            SELECT venue, credential_era FROM assist_main_venue_tag
            WHERE row_kind = 'watch_position' AND row_id = 'BTCUSDT|BOTH'
            """
        ).fetchone()
        assert watch is not None
        assert str(watch["venue"]) == "live"
        assert int(watch["credential_era"]) == 9
    finally:
        conn.close()


def _recover(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, object], _Rec]:
    transport = _Rec()
    trade = _client(transport)
    out = run_exec_recovery(conn, trade, 30, send=lambda *_a, **_k: True, sleep=lambda _s: None)
    return out, transport


def _claimed(conn: sqlite3.Connection, intent_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM assist_exec_log WHERE intent_id = ? AND step = 'recover_claim'",
        (intent_id,),
    ).fetchone()
    return row is not None


def test_recovery_claims_untagged_legacy_only_on_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "legacy-live.db")
    try:
        legacy = _intent(conn)
        conn.execute("DELETE FROM assist_main_venue_tag WHERE row_id = ?", (legacy,))
        conn.commit()
        assert row_in_scope(conn, kind="exec_intent", row_id=legacy) is True
        out, _transport = _recover(conn, monkeypatch)
        assert out["claimed"] == 1
        assert _claimed(conn, legacy)
    finally:
        conn.close()

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "legacy-testnet.db")
    try:
        legacy = _intent(conn)
        conn.execute("DELETE FROM assist_main_venue_tag WHERE row_id = ?", (legacy,))
        conn.commit()
        assert row_in_scope(conn, kind="exec_intent", row_id=legacy) is False
        out, _transport = _recover(conn, monkeypatch)
        assert out["claimed"] == 0
        assert _claimed(conn, legacy) is False
    finally:
        conn.close()


def test_recovery_skips_other_venue_and_other_era(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "other-venue.db")
    try:
        demo = _intent(conn)
        monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
        assert row_in_scope(conn, kind="exec_intent", row_id=demo) is False
        out, transport = _recover(conn, monkeypatch)
        assert out["claimed"] == 0
        assert transport.calls == []
        assert _claimed(conn, demo) is False
    finally:
        conn.close()

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "other-era.db")
    try:
        other_era = _intent(conn)
        conn.execute(
            "UPDATE assist_main_venue_tag SET credential_era = 7 WHERE row_id = ?",
            (other_era,),
        )
        conn.commit()
        assert credential_era(conn, "live") == 0
        assert acting_venue() == "live"
        out, transport = _recover(conn, monkeypatch)
        assert out["claimed"] == 0
        assert transport.calls == []
        assert _claimed(conn, other_era) is False
    finally:
        conn.close()


def test_watch_cleanup_skips_other_venue(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "watch.db")
    try:
        intent_id = _intent(conn)
        monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
        calls: list[str] = []

        class _Trade:
            def position_risk(self, symbol: str | None = None) -> list[object]:
                del symbol
                calls.append("pos")
                return []

        monkeypatch.setattr(
            "jarvise_assist.watch.build_trade_client",
            lambda **_k: (_Trade(), None),
        )
        info = {"closed": [{"exec_linked": True, "exec_intent_id": intent_id, "symbol": "DOGEUSDT"}]}
        assert _cleanup_exec_linked_quick_jv(conn, positions=[], quick_info=info, now_ms=10) == []
        assert calls == []

        conn.execute("DELETE FROM assist_main_venue_tag WHERE row_id = ?", (intent_id,))
        assert finish_exec_intent(conn, intent_id, status="done", result_text="done")
        _cleanup_exec_linked_quick_jv(conn, positions=[], quick_info=info, now_ms=10)
        assert calls == ["pos"]
    finally:
        conn.close()


def test_cli_confirm_audit_and_show(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "cli.db"
    _point_db(monkeypatch, path)
    open_db(path).close()
    sets: list[tuple[str, str]] = []

    class _Redis:
        def set(self, key: str, value: str) -> None:
            sets.append((key, value))
            raise RuntimeError("mirror down")

        def get(self, _key: str) -> None:
            return None

    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:9/0")
    monkeypatch.setattr("jarvise_assist.venue_window._redis_client", lambda _url: _Redis())

    refused = runner.invoke(
        app,
        [
            "assist",
            "venue-window",
            "set",
            "freeze_new",
            "--confirm",
            "venue-window:closed",
            "--reason",
            "drain",
        ],
    )
    assert refused.exit_code == 2
    assert sets == []
    conn = open_db(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM assist_venue_window").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM assist_venue_window_audit").fetchone()[0] == 0
    finally:
        conn.close()

    failed = runner.invoke(
        app,
        [
            "assist",
            "venue-window",
            "set",
            "freeze_new",
            "--confirm",
            "venue-window:freeze_new",
            "--reason",
            "drain",
        ],
    )
    assert failed.exit_code == 1
    assert "redis: failed" in failed.stdout
    assert "redis://127.0.0.1" not in failed.stdout
    assert "redis://127.0.0.1" not in failed.stderr
    assert sets == [("jarvise:venue_window", "freeze_new")]
    conn = open_db(path)
    try:
        row = conn.execute("SELECT state, reason FROM assist_venue_window WHERE id = 1").fetchone()
        assert row is not None and str(row["state"]) == "freeze_new"
        audits = conn.execute("SELECT state, reason FROM assist_venue_window_audit").fetchall()
        assert len(audits) == 1
        assert str(audits[0]["state"]) == "freeze_new"
    finally:
        conn.close()

    # No retry: a second failure is a new owner command, and this call already stopped at one SET.
    assert len(sets) == 1

    before = open_db(path)
    try:
        audit_n = before.execute("SELECT COUNT(*) FROM assist_venue_window_audit").fetchone()[0]
    finally:
        before.close()
    shown = runner.invoke(app, ["assist", "venue-window", "show"])
    assert shown.exit_code == 0
    assert "db: freeze_new" in shown.stdout
    assert "effective:" in shown.stdout
    assert "redis://127.0.0.1" not in shown.stdout
    after = open_db(path)
    try:
        assert after.execute("SELECT COUNT(*) FROM assist_venue_window_audit").fetchone()[0] == audit_n
    finally:
        after.close()


def test_cli_redis_ok_reports_effective(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "ok.db"
    _point_db(monkeypatch, path)
    open_db(path).close()
    monkeypatch.setattr("jarvise_assist.venue_window.write_redis_mirror", lambda _state: (True, "ok"))
    result = runner.invoke(
        app,
        ["assist", "venue-window", "set", "blocked", "--confirm", "venue-window:blocked", "--reason", "swap"],
    )
    assert result.exit_code == 0
    assert "redis: ok" in result.stdout
    assert "effective: blocked" in result.stdout
    text = show_window()
    assert text.startswith("db: blocked")


def test_set_refuses_bad_confirm_inside_helper(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "helper.db")
    try:
        outcome = set_window_state(
            conn,
            state="closed",
            confirm="yes",
            reason="nope",
            now_ms=1,
        )
        assert outcome.wrote is False
        assert conn.execute("SELECT COUNT(*) FROM assist_venue_window_audit").fetchone()[0] == 0
    finally:
        conn.close()


def test_refusal_log_has_no_env(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://secret-host.example/0")
    path = tmp_path / "log.db"
    conn = open_db(path)
    _window(conn, "blocked")
    conn.close()
    _point_db(monkeypatch, path)
    with caplog.at_level(logging.ERROR):
        assert resolve_trade_auth() is None
    assert VENUE_WINDOW_MSG in caplog.text
    assert "secret-host" not in caplog.text


def test_show_uses_shared_labels() -> None:
    db = WindowRead(kind="ok", state="freeze_new", set_at_ms=1, set_by="cli", reason="drain")
    redis = WindowRead(kind="ok", state="blocked")
    db_label, redis_label, effective = window_labels(db, redis)
    assert format_show(db, redis).splitlines()[:3] == [
        f"db: {db_label}",
        f"redis: {redis_label}",
        f"effective: {effective}",
    ]


def test_missing_file_or_table_is_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    missing = tmp_path / "absent.db"
    _point_db(monkeypatch, missing)
    assert not missing.exists()
    assert effective_window_state() == "blocked"
    shown = show_window()
    assert "db: unreadable" in shown
    assert "effective: blocked" in shown
    transport = _Rec()
    with pytest.raises(VenueWindowRefused):
        _client(transport).cancel_order(symbol="BTCUSDT", order_id=1)
    assert transport.calls == []

    path = tmp_path / "notable.db"
    conn = open_db(path)
    conn.execute("DROP TABLE assist_venue_window")
    conn.commit()
    conn.close()
    _point_db(monkeypatch, path)
    assert effective_window_state() == "blocked"
    assert "db: unreadable" in show_window()


def test_empty_window_table_is_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _migrated_db(tmp_path, monkeypatch, "empty-row.db")
    assert effective_window_state() == "closed"
    assert show_window().splitlines()[0] == "db: closed"
    transport = _Rec()
    _client(transport).cancel_order(symbol="BTCUSDT", order_id=1)
    assert _paths(transport) == [("DELETE", "/fapi/v1/order")]


def test_nonsqlite_db_error_stays_inside_the_request(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "boom.db"
    path.write_bytes(b"x")
    _point_db(monkeypatch, path)

    def _boom(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        raise RuntimeError("db-secret")

    monkeypatch.setattr("jarvise_assist.venue_window.sqlite3.connect", _boom)
    transport = _Rec()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(VenueWindowRefused, match=re.escape(VENUE_WINDOW_MSG)):
            _client(transport).cancel_order(symbol="BTCUSDT", order_id=1)
    assert transport.calls == []
    assert "RuntimeError" in caplog.text
    assert "db-secret" not in caplog.text


@pytest.mark.venue_window_redis
@pytest.mark.parametrize(
    ("raw", "expected"),
    [("blocked", "blocked"), ("freeze_new", "freeze_new"), ("garbage", "freeze_new")],
)
def test_redis_reader_uses_the_mirror_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str, expected: str
) -> None:
    _migrated_db(tmp_path, monkeypatch, "redis-value.db")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:9/0")

    class _Mirror:
        def get(self, _key: str) -> str:
            return raw

    monkeypatch.setattr("jarvise_assist.venue_window._redis_client", lambda _url: _Mirror())
    assert effective_window_state() == expected


def test_scope_skips_when_tag_or_era_read_fails(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "tag-down.db")
    try:
        intent_id = _intent(conn)
        conn.execute("DROP TABLE assist_main_venue_tag")
        conn.commit()
        caplog.set_level(logging.WARNING)
        assert row_in_scope(conn, kind="exec_intent", row_id=intent_id) is False
        assert "OperationalError" in caplog.text
        assert "assist_main_venue_tag" not in caplog.text
        out, transport = _recover(conn, monkeypatch)
        assert out["claimed"] == 0
        assert transport.calls == []
        assert _claimed(conn, intent_id) is False
    finally:
        conn.close()

    conn = open_db(tmp_path / "era-down.db")
    try:
        intent_id = _intent(conn)

        def _boom(_conn: sqlite3.Connection, _venue: str) -> int:
            raise RuntimeError("era-secret")

        monkeypatch.setattr("jarvise_assist.venue_window.credential_era", _boom)
        caplog.clear()
        assert row_in_scope(conn, kind="exec_intent", row_id=intent_id) is False
        assert "RuntimeError" in caplog.text
        assert "era-secret" not in caplog.text
        out, transport = _recover(conn, monkeypatch)
        assert out["claimed"] == 0
        assert transport.calls == []
        assert _claimed(conn, intent_id) is False
    finally:
        conn.close()


def _watch_row(*, qty: float = 1.0, seen_ms: int = 5) -> dict[str, object]:
    return {
        "symbol": "DOGEUSDT",
        "position_side": "BOTH",
        "side": "short",
        "entry": 0.08,
        "qty": qty,
        "in_universe": 1,
        "signal_id": None,
        "initial_stop": 0.09,
        "initial_stop_source": "signal",
        "entry_time_ms": 1,
        "no_stop_latched": 0,
        "last_seen_ms": seen_ms,
        "closed_at_ms": None,
    }


def _watch_venue(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        """
        SELECT venue FROM assist_main_venue_tag
        WHERE row_kind = 'watch_position' AND row_id = 'DOGEUSDT|BOTH'
        """
    ).fetchone()
    return None if row is None else str(row["venue"])


def test_watch_tag_follows_the_watch_generation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    conn = open_db(tmp_path / "watch-gen.db")
    try:
        upsert_watch_position(conn, _watch_row())
        assert _watch_venue(conn) == "demo"
        monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
        upsert_watch_position(conn, _watch_row(qty=2.0, seen_ms=9))
        assert _watch_venue(conn) == "demo"
        reset_watch_position(conn, "DOGEUSDT", "BOTH")
        assert _watch_venue(conn) is None
        upsert_watch_position(conn, _watch_row(qty=3.0, seen_ms=11))
        assert _watch_venue(conn) == "live"
    finally:
        conn.close()


def test_cli_rejects_before_creating_the_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "never.db"
    _point_db(monkeypatch, path)
    calls = (
        ["nope", "--confirm", "venue-window:nope", "--reason", "because"],
        ["closed", "--confirm", "venue-window:blocked", "--reason", "because"],
        ["closed", "--confirm", "venue-window:closed", "--reason", "   "],
    )
    for args in calls:
        result = runner.invoke(app, ["assist", "venue-window", "set", *args])
        assert result.exit_code == 2
        assert not path.exists()


@pytest.mark.venue_window_redis
def test_cli_set_prints_the_reread_effective_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _migrated_db(tmp_path, monkeypatch, "reread.db")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:9/0")

    class _Mirror:
        def set(self, _key: str, _value: str) -> None:
            raise RuntimeError("set failed")

        def get(self, _key: str) -> str:
            return "blocked"

    monkeypatch.setattr("jarvise_assist.venue_window._redis_client", lambda _url: _Mirror())
    result = runner.invoke(
        app,
        [
            "assist",
            "venue-window",
            "set",
            "closed",
            "--confirm",
            "venue-window:closed",
            "--reason",
            "checklist",
        ],
    )
    assert result.exit_code == 1
    assert "redis: failed" in result.stdout
    assert "db: closed" in result.stdout
    assert "effective: blocked" in result.stdout
    assert "effective: freeze_new" not in result.stdout


def test_blocked_after_fill_refuses_stop_once_and_leaves_the_intent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests.test_assist_execute import (
        RecordingTransport,
        _base_entry_handlers,
        _entry_intent,
        _flat_then_open,
        _open_pos,
    )
    from tests.test_assist_execute import _client as exec_client

    path = tmp_path / "after-fill.db"
    conn = open_db(path)
    _point_db(monkeypatch, path)
    intent_id = _entry_intent(conn)
    handlers = _base_entry_handlers()
    handlers[("GET", "/fapi/v3/positionRisk")] = _flat_then_open([_open_pos()])

    def _entry_then_block(clean: dict[str, str]) -> tuple[int, dict[str, str]]:
        if str(clean.get("reduceOnly") or "").lower() == "true":
            return (200, {"orderId": "2", "executedQty": "100", "avgPrice": "0.08", "status": "FILLED"})
        other = sqlite3.connect(path)
        try:
            other.execute(
                """
                INSERT INTO assist_venue_window (id, state, set_at_ms, set_by, reason)
                VALUES (1, 'blocked', 1, 'test', 'after fill')
                """
            )
            other.commit()
        finally:
            other.close()
        return (200, {"orderId": "1", "executedQty": "100", "avgPrice": "0.08", "status": "FILLED"})

    handlers[("POST", "/fapi/v1/order")] = _entry_then_block
    transport = RecordingTransport(handlers)
    trade = exec_client(transport)
    stops = {"n": 0}
    closes = {"n": 0}
    sleeps = {"n": 0}
    orig_stop = trade.place_algo_stop
    orig_market = trade.market_order

    def _stop(**kwargs: object) -> object:
        stops["n"] += 1
        return orig_stop(**kwargs)  # type: ignore[arg-type]

    def _market(**kwargs: object) -> object:
        if kwargs.get("reduce_only"):
            closes["n"] += 1
        return orig_market(**kwargs)  # type: ignore[arg-type]

    trade.place_algo_stop = _stop  # type: ignore[method-assign]
    trade.market_order = _market  # type: ignore[method-assign]

    def _sleep(_seconds: float) -> None:
        sleeps["n"] += 1

    result = run_entry_sequence(conn, intent_id, trade=trade, sleep=_sleep)
    assert isinstance(result, ExecResult)
    assert result.status == "failed"
    assert "ยังไม่มี stop" in result
    assert stops["n"] == 1
    assert closes["n"] == 1
    assert sleeps["n"] == 0
    assert [call for call in transport.calls if call[0] == "POST" and call[1] == "/fapi/v1/algoOrder"] == []
    row = conn.execute("SELECT status FROM assist_exec_intent WHERE id = ?", (intent_id,)).fetchone()
    assert row is not None and str(row["status"]) == "confirmed"
    steps = [
        str(item[0])
        for item in conn.execute(
            "SELECT step FROM assist_exec_log WHERE intent_id = ?",
            (intent_id,),
        )
    ]
    assert "stop" not in steps
    assert not any(step.startswith("emergency_close") for step in steps)
    conn.close()
