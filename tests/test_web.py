from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from tests.web_csrf import ops_csrf_headers

from jarvise_ingest.db import (
    ensure_paper_account,
    get_paper_position,
    open_db,
    upsert_analysis_output,
    upsert_macro_sentiment,
    upsert_market_technicals,
    upsert_paper_position,
    upsert_pending_approval,
)
from jarvise_ingest.universe import PAPER_CORE, PAPER_LIQUID, preset_members
from jarvise_paper.engine import apply_signal
from jarvise_web.app import app


def test_healthz() -> None:
    client = TestClient(app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["paper_only"] is True
    # Unauthenticated probe must not advertise live-trading state.
    assert "live_trading" not in resp.json()


def test_assets_require_basic_auth_when_configured(monkeypatch) -> None:
    import base64

    from jarvise_web import app as web_app

    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    static = web_app.static_dir()
    if static is None or not (static / "assets").is_dir():
        import pytest

        pytest.skip("no built SPA assets in this checkout")
    client = TestClient(app)
    anon = client.get("/assets/does-not-exist.js")
    assert anon.status_code == 401
    token = base64.b64encode(b"owner:pw").decode()
    authed = client.get("/assets/does-not-exist.js", headers={"Authorization": f"Basic {token}"})
    assert authed.status_code == 404  # authenticated, then normal static 404


def test_basic_header_check() -> None:
    import base64

    from jarvise_web.app import _basic_header_ok

    good = "Basic " + base64.b64encode(b"u:p").decode()
    assert _basic_header_ok(good, "u", "p") is True
    assert _basic_header_ok(good, "u", "x") is False
    assert _basic_header_ok("Bearer abc", "u", "p") is False
    assert _basic_header_ok("Basic ???", "u", "p") is False
    assert _basic_header_ok(None, "u", "p") is False


def _stub_control_deps(monkeypatch) -> None:
    import jarvise_web.app as jarvise_web_app_module

    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    monkeypatch.setenv("JARVISE_JOBS_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(jarvise_web_app_module, "JOBS_URL", "http://127.0.0.1:9")

    def fake_redis_get(key: str):
        return "0"

    def fake_json(key: str):
        return {"ok": True}

    def fake_qdrant():
        return {"exists": True, "points": 0}

    monkeypatch.setattr("jarvise_web.app.redis_get", fake_redis_get)
    monkeypatch.setattr("jarvise_web.app.redis_get_strict", fake_redis_get)
    monkeypatch.setattr("jarvise_web.app.redis_get_json", fake_json)
    monkeypatch.setattr("jarvise_web.app.qdrant_info", fake_qdrant)


def test_kill_switch_unreadable_blocks_approve_and_reports_unknown(monkeypatch, tmp_path: Path) -> None:
    """Redis down must never read as 'kill-switch off'."""
    import base64

    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    monkeypatch.delenv("WEB_BASIC_AUTH_DEV_OPEN", raising=False)
    token = base64.b64encode(b"owner:pw").decode()
    auth = {"Authorization": f"Basic {token}"}

    def boom(key: str):
        raise ConnectionError("redis down")

    monkeypatch.setattr("jarvise_web.app.redis_get_strict", boom)
    monkeypatch.setattr("jarvise_web.app.redis_get_json", lambda key: None)
    monkeypatch.setattr("jarvise_web.app.qdrant_info", lambda: {"exists": False, "points": 0})
    db = tmp_path / "ks.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    upsert_pending_approval(
        conn,
        {
            "id": "ks1",
            "created_at_ms": 1,
            "expires_at_ms": 10**15,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "analysis_id": None,
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.7,
            "invalidation_price": 97.0,
            "size_pct_equity": 1.0,
        },
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)

    status = client.get("/api/status", headers=auth).json()
    assert status["kill_switch"] is True
    assert status["kill_switch_state"]["known"] is False

    resp = client.post(
        "/approvals/approve",
        json={"id": "ks1"},
        headers=ops_csrf_headers({"accept": "application/json", **auth}),
    )
    assert resp.status_code == 503
    body = resp.json()
    assert body["ok"] is False and "unreadable" in body["error"]
    # Nothing was filled.
    conn = open_db(db)
    try:
        from jarvise_ingest.db import get_approval, list_paper_orders

        assert get_approval(conn, "ks1")["status"] == "pending"
        assert list_paper_orders(conn) == []
    finally:
        conn.close()


def test_dashboard_serves_spa(monkeypatch) -> None:
    _stub_control_deps(monkeypatch)
    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Jarvise" in resp.content


def test_analytics_redirects_to_spa_shell(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    missing = tmp_path / "missing.db"
    monkeypatch.setenv("JARVISE_DB", str(missing))
    client = TestClient(app)
    resp = client.get("/analytics")
    assert resp.status_code == 200
    assert b"Jarvise" in resp.content


def test_analytics_and_api_with_rows(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    upsert_analysis_output(
        conn,
        {
            "analysis_id": "x1",
            "timestamp": 1_700_000_000_000,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "regime_state": "trend_up",
            "confidence_score": 0.72,
            "action": "long",
            "invalidation_price": 90.0,
            "size_pct_equity": 1.1,
            "thesis": "paper long",
        },
    )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))

    client = TestClient(app)
    api = client.get("/api/analysis", params={"symbol": "BTCUSDT", "timeframe": "4h"})
    assert api.status_code == 200
    payload = api.json()
    assert payload["ok"] is True
    assert payload["paper_only"] is True
    assert payload["total"] == 1
    assert payload["limit"] == 10
    assert payload["offset"] == 0
    assert len(payload["rows"]) == 1
    assert payload["rows"][0]["action"] == "long"
    assert payload["rows"][0]["timeframe"] == "4h"

    filtered = client.get("/api/analysis", params={"symbol": "ETHUSDT"})
    assert filtered.status_code == 200
    assert filtered.json()["ok"] is True
    assert filtered.json()["rows"] == []
    assert filtered.json()["total"] == 0


def test_api_analysis_pagination(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    for i in range(25):
        upsert_analysis_output(
            conn,
            {
                "analysis_id": f"p{i}",
                "timestamp": 1_700_000_000_000 + i,
                "symbol": "BTCUSDT",
                "timeframe": "4h",
                "regime_state": "trend_up",
                "confidence_score": 0.5,
                "action": "long",
                "invalidation_price": 90.0,
                "size_pct_equity": 1.0,
                "thesis": f"row {i}",
            },
        )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)

    page1 = client.get("/api/analysis", params={"limit": 10, "offset": 0})
    assert page1.status_code == 200
    body1 = page1.json()
    assert body1["ok"] is True
    assert body1["total"] == 25
    assert body1["limit"] == 10
    assert body1["offset"] == 0
    assert len(body1["rows"]) == 10
    assert body1["rows"][0]["analysis_id"] == "p24"

    page2 = client.get("/api/analysis", params={"limit": 10, "offset": 10})
    body2 = page2.json()
    assert len(body2["rows"]) == 10
    assert body2["offset"] == 10
    assert body2["rows"][0]["analysis_id"] == "p14"

    default = client.get("/api/analysis")
    assert default.json()["limit"] == 10
    assert len(default.json()["rows"]) == 10
    assert default.json()["rows"][0]["outcome"]["kind"] == "not_queued"
    assert default.json()["summary"]["by_kind"]["not_queued"] == 25


def test_api_analysis_outcomes(monkeypatch, tmp_path: Path) -> None:
    from jarvise_ingest.db import insert_paper_order, resolve_approval

    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    rows = [
        ("filled-a", "BTCUSDT", "long", 4),
        ("hold-a", "BTCUSDT", "long", 3),
        ("rej-a", "ETHUSDT", "long", 2),
        ("flat-a", "ETHUSDT", "flat", 1),
    ]
    for aid, symbol, action, ts_off in rows:
        upsert_analysis_output(
            conn,
            {
                "analysis_id": aid,
                "timestamp": 1_700_000_000_000 + ts_off,
                "symbol": symbol,
                "timeframe": "4h",
                "regime_state": "trend_up" if action == "long" else "range",
                "confidence_score": 0.75 if action == "long" else 0.1,
                "action": action,
                "invalidation_price": 90.0,
                "size_pct_equity": 1.0 if action == "long" else 0.0,
                "thesis": aid,
            },
        )
    filled = upsert_pending_approval(
        conn,
        {
            "id": "ap-filled",
            "created_at_ms": 1_000,
            "expires_at_ms": 9_000,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "analysis_id": "filled-a",
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.75,
            "size_pct_equity": 1.0,
            "status": "pending",
        },
    )
    insert_paper_order(
        conn,
        {
            "order_id": "ord-fill",
            "ts": 1_100,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "side": "buy",
            "qty": 0.01,
            "price": 100.0,
            "fee_usd": 0.0,
            "fee_bps": 0.0,
            "slip_bps": 0.0,
            "analysis_id": "filled-a",
            "reason": "open_long",
            "approval_id": filled["id"],
            "decision_source": "auto_claude",
        },
    )
    conn.commit()
    resolve_approval(
        conn,
        filled["id"],
        status="approved",
        resolve_reason="auto:claude:approve",
        paper_order_ids_json='["ord-fill"]',
        resolved_at_ms=1_200,
    )
    hold = upsert_pending_approval(
        conn,
        {
            "id": "ap-hold",
            "created_at_ms": 2_000,
            "expires_at_ms": 9_000,
            "symbol": "BTCUSDT",
            "timeframe": "1h",
            "analysis_id": "hold-a",
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.75,
            "size_pct_equity": 1.0,
            "status": "pending",
        },
    )
    resolve_approval(
        conn,
        hold["id"],
        status="approved",
        resolve_reason="auto:rule:same_side_hold",
        resolved_at_ms=2_100,
    )
    rejected = upsert_pending_approval(
        conn,
        {
            "id": "ap-rej",
            "created_at_ms": 3_000,
            "expires_at_ms": 9_000,
            "symbol": "ETHUSDT",
            "timeframe": "4h",
            "analysis_id": "rej-a",
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.65,
            "size_pct_equity": 1.0,
            "status": "pending",
        },
    )
    resolve_approval(conn, rejected["id"], status="rejected", resolve_reason="ui", resolved_at_ms=3_100)
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    payload = client.get("/api/analysis", params={"limit": 10}).json()
    assert payload["ok"] is True
    by_id = {row["analysis_id"]: row["outcome"]["kind"] for row in payload["rows"]}
    assert by_id["filled-a"] == "filled"
    assert by_id["hold-a"] == "hold"
    assert by_id["rej-a"] == "rejected"
    assert by_id["flat-a"] == "not_queued"
    assert payload["summary"]["by_kind"]["filled"] == 1
    assert payload["summary"]["by_kind"]["hold"] == 1
    assert payload["summary"]["by_kind"]["rejected"] == 1
    assert payload["summary"]["by_kind"]["not_queued"] == 1
    assert payload["summary"]["total"] == 4


def test_parse_status_payload_json_and_legacy_text() -> None:
    from jarvise_web.app import format_status_pre, parse_status_payload

    assert parse_status_payload('{"ok": true, "chunks": 3}') == {"ok": True, "chunks": 3}
    legacy = "ok: True\npaper_only: True\nqdrant_url: http://qdrant:6333\nchunks: 4089\n"
    parsed = parse_status_payload(legacy)
    assert parsed["ok"] is True
    assert parsed["paper_only"] is True
    assert parsed["chunks"] == 4089
    assert parsed["qdrant_url"] == "http://qdrant:6333"
    pretty = format_status_pre(parsed)
    assert '"chunks": 4089' in pretty


def test_api_status_includes_paper_keys(monkeypatch) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")

    def fake_json(key: str):
        return {"ok": True, "key": key}

    monkeypatch.setattr("jarvise_web.app.redis_get_json", fake_json)
    monkeypatch.setattr("jarvise_web.app.redis_get", lambda k: "0")
    monkeypatch.setattr("jarvise_web.app.redis_get_strict", lambda k: "0")
    monkeypatch.setattr("jarvise_web.app.qdrant_info", lambda: {"exists": True, "points": 0})
    client = TestClient(app)
    resp = client.get("/api/status")
    assert resp.status_code == 200
    data = resp.json()
    assert "paper" in data
    assert "paper_expire" in data
    assert "risk_monitor" in data
    assert "fear_greed_index" in data
    assert "altcoin_season_index" in data
    assert "risk_caps" in data
    assert "max_notional_per_order" in data["risk_caps"]
    assert data["kill_switch"] is False
    assert data["kill_switch_state"] == {
        "engaged": False,
        "known": True,
        "reason": None,
        "error": None,
    }


def test_api_status_rules_and_freshness(monkeypatch) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    monkeypatch.setenv("JARVISE_PAPER_FEE_BPS", "12")
    monkeypatch.setenv("JARVISE_MARKET_SAFETY_MAX_AGE_MIN", "45")
    monkeypatch.setenv("JARVISE_PAPER_TIMEFRAME", "1h")
    monkeypatch.setattr("jarvise_web.app.redis_get_json", lambda key: {"ok": True, "key": key})
    monkeypatch.setattr("jarvise_web.app.redis_get", lambda k: "0")
    monkeypatch.setattr("jarvise_web.app.redis_get_strict", lambda k: "0")
    monkeypatch.setattr("jarvise_web.app.qdrant_info", lambda: {"exists": True, "points": 0})
    client = TestClient(app)
    data = client.get("/api/status").json()
    rules = data["rules"]
    assert rules["atr_stop_mult"] == 1.5
    assert rules["breakeven_r"] == 0.5
    assert rules["breakeven_buffer_bps"] == 20.0
    assert rules["trail_after_r"] == 1.0
    assert rules["trail_distance_r"] == 1.0
    assert rules["paper_fee_bps"] == 12.0
    assert rules["paper_timeframe"] == "1h"
    assert data["freshness"]["market_safety_max_age_min"] == 45.0
    assert data["freshness"]["paper_timeframe"] == "1h"
    assert data["freshness"]["paper_bar_ms"] == 3_600_000
    assert data["freshness"]["risk_monitor_stale_after_min"] == 35.0


def test_api_universe_preset_sizes(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    monkeypatch.setattr("jarvise_web.app.db_path", lambda: tmp_path / "missing.db")
    client = TestClient(app)
    data = client.get("/api/universe").json()
    assert data["preset_sizes"] == {
        PAPER_CORE: len(preset_members(PAPER_CORE)),
        PAPER_LIQUID: len(preset_members(PAPER_LIQUID)),
    }


def test_api_status_fear_greed_from_macro(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    upsert_macro_sentiment(
        conn,
        {
            "timestamp": 1_700_000_000_000,
            "fear_greed_index": 65,
            "altcoin_season_index": None,
            "btc_dominance_pct": 58.5,
            "exchange_netflow_btc": None,
            "exchange_reserve_btc": None,
            "etf_net_flow_usd": None,
            "global_market_cap_usd": 1.0,
        },
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    data = client.get("/api/status").json()
    assert data["fear_greed_index"] == 65
    assert data["altcoin_season_index"] is None
    assert data["sentiment_note"] is None


def test_api_dashboard_bundle(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    upsert_pending_approval(
        conn,
        {
            "id": "appr-dash-1",
            "created_at_ms": 1_000,
            "expires_at_ms": 3_600_000,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "analysis_id": "a1",
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.7,
            "invalidation_price": 97.0,
            "size_pct_equity": 5.0,
            "status": "pending",
        },
    )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.get("/api/dashboard")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["pending_count"] == 1
    assert data["approvals"][0]["symbol"] == "BTCUSDT"
    assert "status" in data
    assert "paper" in data
    assert "metrics" in data
    assert data["news"]["not_a_trade_signal"] is True
    assert data["news"]["available"] is False


def test_api_dashboard_includes_news_context(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    report = db.parent / "news-reaction" / "latest.json"
    report.parent.mkdir()
    report.write_text(
        '{"not_a_trade_signal": true, "lines": ["บริบทข่าว ไม่ใช่สัญญาณ"], "window_years": 3}',
        encoding="utf-8",
    )
    client = TestClient(app)
    data = client.get("/api/dashboard").json()
    assert data["news"]["available"] is True
    assert data["news"]["lines"][0] == "บริบทข่าว ไม่ใช่สัญญาณ"
    assert data["news"]["not_a_trade_signal"] is True


def test_api_paper_ledger(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    apply_signal(
        conn,
        analysis={
            "analysis_id": "p1",
            "symbol": "BTCUSDT",
            "action": "long",
            "invalidation_price": 97.0,
            "size_pct_equity": 5.0,
            "regime_state": "trend_up",
            "confidence_score": 0.7,
        },
        mid_price=100.0,
        timeframe="4h",
        now_ms=1_700_000_000_000,
    )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))

    client = TestClient(app)
    api = client.get("/api/paper")
    assert api.status_code == 200
    payload = api.json()
    assert payload["ok"] is True
    assert payload["paper_only"] is True
    assert payload["equity"] is not None
    assert any(p["symbol"] == "BTCUSDT" for p in payload["positions"])


def test_api_paper_quotes_newest_close_without_writing(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    apply_signal(
        conn,
        analysis={
            "analysis_id": "p-quote",
            "symbol": "BTCUSDT",
            "action": "long",
            "invalidation_price": 97.0,
            "size_pct_equity": 5.0,
            "regime_state": "trend_up",
            "confidence_score": 0.7,
        },
        mid_price=100.0,
        timeframe="4h",
        now_ms=1_700_000_000_000,
    )
    stored = get_paper_position(conn, "BTCUSDT")
    assert stored is not None
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "BTCUSDT",
                "timestamp": 1_700_000_100_000,
                "timeframe": "1h",
                "open": 110.0,
                "high": 111.0,
                "low": 109.0,
                "close": 110.0,
                "volume": 1.0,
            }
        ],
    )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))

    client = TestClient(app)
    api = client.get("/api/paper")
    assert api.status_code == 200
    row = next(p for p in api.json()["positions"] if p["symbol"] == "BTCUSDT")
    qty = float(stored["qty"])
    entry = float(stored["entry_price"])
    assert row["mark_price"] == 110.0
    assert row["unrealized_pnl"] == round((110.0 - entry) * qty, 8)

    again = open_db(db)
    try:
        kept = get_paper_position(again, "BTCUSDT")
    finally:
        again.close()
    assert kept is not None
    assert kept["unrealized_pnl"] == stored["unrealized_pnl"]


def test_api_paper_metrics_and_persist_json(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    apply_signal(
        conn,
        analysis={
            "analysis_id": "m1",
            "symbol": "BTCUSDT",
            "action": "long",
            "invalidation_price": 97.0,
            "size_pct_equity": 5.0,
            "regime_state": "trend_up",
            "confidence_score": 0.7,
        },
        mid_price=100.0,
        timeframe="4h",
        now_ms=1_700_000_000_000,
    )
    apply_signal(
        conn,
        analysis={
            "analysis_id": "m2",
            "symbol": "BTCUSDT",
            "action": "flat",
            "invalidation_price": 97.0,
            "size_pct_equity": 0.0,
            "regime_state": "range",
            "confidence_score": 0.4,
        },
        mid_price=110.0,
        timeframe="4h",
        now_ms=1_700_000_100_000,
    )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))

    client = TestClient(app)
    api = client.get("/api/paper/metrics")
    assert api.status_code == 200
    payload = api.json()
    assert payload["ok"] is True
    assert payload["closed_trades"] == 1
    assert payload["expected_value_ev"] is not None

    persist = client.post(
        "/paper/metrics/persist",
        json={},
        headers=ops_csrf_headers({"Accept": "application/json"}),
        follow_redirects=False,
    )
    assert persist.status_code == 200
    assert persist.json()["ok"] is True

    legacy = client.post(
        "/paper/metrics/persist",
        json={},
        headers=ops_csrf_headers(),
        follow_redirects=False,
    )
    assert legacy.status_code == 303


def test_api_approvals_pending(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    upsert_pending_approval(
        conn,
        {
            "id": "appr-web-1",
            "created_at_ms": 1_000,
            "expires_at_ms": 3_600_000,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "analysis_id": "a1",
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.7,
            "invalidation_price": 97.0,
            "size_pct_equity": 5.0,
            "status": "pending",
        },
    )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.get("/api/approvals")
    assert resp.status_code == 200
    rows = resp.json()["rows"]
    assert len(rows) == 1
    assert rows[0]["symbol"] == "BTCUSDT"
    assert rows[0]["expires_at_ms"] == 3_600_000


def test_post_approve_json_and_redirect(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "BTCUSDT",
                "timestamp": 1_700_000_000_000,
                "timeframe": "4h",
                "open": 100.0,
                "high": 100.0,
                "low": 100.0,
                "close": 100.0,
                "volume": 1.0,
            }
        ],
    )
    row = upsert_pending_approval(
        conn,
        {
            "id": "appr-web-approve",
            "created_at_ms": 1_000,
            "expires_at_ms": 3_600_000,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "analysis_id": "a1",
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.7,
            "invalidation_price": 97.0,
            "size_pct_equity": 5.0,
            "status": "pending",
        },
    )
    approval_id = row["id"]
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.post(
        "/approvals/approve",
        json={"id": approval_id},
        headers=ops_csrf_headers(),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers.get("location") == "/"


def test_api_ohlcv_404_unknown_id(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.get("/api/approvals/missing/ohlcv")
    assert resp.status_code == 404


def test_api_ohlcv_empty_bars_when_no_technicals(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    upsert_pending_approval(
        conn,
        {
            "id": "ohlcv-empty",
            "created_at_ms": 1_000,
            "expires_at_ms": 3_600_000,
            "symbol": "ETHUSDT",
            "timeframe": "4h",
            "analysis_id": None,
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.7,
            "invalidation_price": 97.0,
            "size_pct_equity": 1.0,
        },
    )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.get("/api/approvals/ohlcv-empty/ohlcv")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["symbol"] == "ETHUSDT"
    assert body["timeframe"] == "4h"
    assert body["bars"] == []
    assert body["invalidation_price"] is None
    assert body["action"] == "long"


def test_api_ohlcv_seeded_closed_bars_in_order(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    candles = []
    for i in range(50):
        ts = 1_700_000_000_000 + i * 14_400_000
        candles.append(
            {
                "symbol": "BTCUSDT",
                "timestamp": ts,
                "timeframe": "4h",
                "open": 100.0 + i,
                "high": 101.0 + i,
                "low": 99.0 + i,
                "close": 100.5 + i,
                "volume": 1.0,
            }
        )
    upsert_market_technicals(conn, candles)
    last_ts = 1_700_000_000_000 + 49 * 14_400_000
    conn.execute(
        """
        UPDATE market_technicals
        SET ema_20=?, ema_200=?
        WHERE symbol=? AND timeframe=? AND timestamp=?
        """,
        (140.2, 100.5, "BTCUSDT", "4h", last_ts),
    )
    conn.commit()
    upsert_analysis_output(
        conn,
        {
            "analysis_id": "an-ohlcv",
            "timestamp": 1_700_000_000_000 + 49 * 14_400_000,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "regime_state": "trend_up",
            "confidence_score": 0.75,
            "action": "long",
            "invalidation_price": 90.5,
            "size_pct_equity": 1.0,
            "thesis": "seed",
        },
    )
    upsert_pending_approval(
        conn,
        {
            "id": "ohlcv-full",
            "created_at_ms": 1_000,
            "expires_at_ms": 3_600_000,
            "symbol": "BTCUSDT",
            "timeframe": "4h",
            "analysis_id": "an-ohlcv",
            "action": "long",
            "regime_state": "trend_up",
            "confidence_score": 0.75,
            "invalidation_price": 97.0,
            "size_pct_equity": 1.0,
        },
    )
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.get("/api/approvals/ohlcv-full/ohlcv")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "BTCUSDT"
    assert body["timeframe"] == "4h"
    assert len(body["bars"]) == 48
    stamps = [b["t"] for b in body["bars"]]
    assert stamps == sorted(stamps)
    assert stamps[-1] == 1_700_000_000_000 + 49 * 14_400_000
    last = body["bars"][-1]
    assert last["o"] == 149.0 and last["c"] == 149.5
    assert last["ema_20"] == 140.2 and last["ema_200"] == 100.5
    assert body["signal_ts"] == 1_700_000_000_000 + 49 * 14_400_000
    assert body["invalidation_price"] == 90.5
    assert body["action"] == "long"


def test_api_analysis_explain_404(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    open_db(db).close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.get("/api/analysis/missing-id/explain")
    assert resp.status_code == 404


def test_api_analysis_explain_ladder(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ts = 1_700_000_000_000
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "ETHUSDT",
                "timestamp": ts,
                "timeframe": "4h",
                "open": 2680.0,
                "high": 2700.0,
                "low": 2670.0,
                "close": 2687.0,
                "volume": 1.0,
            }
        ],
    )
    conn.execute(
        """
        UPDATE market_technicals
        SET atr_14=?, rsi_14=?, ema_20=?, ema_200=?
        WHERE symbol=? AND timeframe=? AND timestamp=?
        """,
        (40.0, 49.0, 2700.0, 2560.0, "ETHUSDT", "4h", ts),
    )
    upsert_analysis_output(
        conn,
        {
            "analysis_id": "an-explain",
            "timestamp": ts,
            "symbol": "ETHUSDT",
            "timeframe": "4h",
            "regime_state": "trend_up",
            "confidence_score": 0.65,
            "action": "long",
            "invalidation_price": 2600.0,
            "size_pct_equity": 0.975,
            "thesis": "Trend up pullback",
        },
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.get("/api/analysis/an-explain/explain")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["analysis_id"] == "an-explain"
    assert body["symbol"] == "ETHUSDT"
    assert body["candle"]["close"] == 2687.0
    assert body["breakdown"]["total"] == 0.65
    assert body["breakdown"]["regime"] == "trend_up"
    assert body["breakdown"]["gates"]["flat_below"] == 0.55
    assert body["breakdown"]["gates"]["doctrine_free_approve"] == 0.70
    assert any(s["delta"] == -0.1 for s in body["breakdown"]["steps"])


def _seed_open_btc(db: Path) -> None:
    conn = open_db(db)
    ensure_paper_account(conn)
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "BTCUSDT",
                "timestamp": 1_000,
                "timeframe": "4h",
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1.0,
            }
        ],
    )
    upsert_paper_position(
        conn,
        {
            "symbol": "BTCUSDT",
            "side": "long",
            "qty": 0.1,
            "entry_price": 100.0,
            "entry_ts": 1_000,
            "unrealized_pnl": 0.0,
            "realized_pnl": 0.0,
            "stop_price": 97.0,
            "stop_source": "analysis",
            "initial_stop_price": 97.0,
        },
    )
    conn.commit()
    conn.close()


def test_paper_close_flattens_open_position(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    monkeypatch.delenv("JARVISE_LIVE_TRADING", raising=False)
    monkeypatch.setenv("JARVISE_MARKET_SAFETY", "0")
    db = tmp_path / "close.db"
    _seed_open_btc(db)
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.post(
        "/paper/close",
        json={"symbol": "BTCUSDT"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["fills"][0]["reason"] == "close_manual"
    conn = open_db(db)
    try:
        assert get_paper_position(conn, "BTCUSDT") is None
    finally:
        conn.close()


def test_paper_close_refuses_when_live(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    monkeypatch.setenv("JARVISE_LIVE_TRADING", "true")
    db = tmp_path / "live.db"
    _seed_open_btc(db)
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.post(
        "/paper/close",
        json={"symbol": "BTCUSDT"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 409
    conn = open_db(db)
    try:
        assert get_paper_position(conn, "BTCUSDT") is not None
    finally:
        conn.close()


def test_paper_close_works_while_kill_switch_engaged(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    monkeypatch.delenv("JARVISE_LIVE_TRADING", raising=False)
    monkeypatch.setenv("JARVISE_MARKET_SAFETY", "0")
    monkeypatch.setattr("jarvise_web.app.redis_get_strict", lambda key: "1")
    db = tmp_path / "kill.db"
    _seed_open_btc(db)
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.post(
        "/paper/close",
        json={"symbol": "BTCUSDT"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    conn = open_db(db)
    try:
        assert get_paper_position(conn, "BTCUSDT") is None
    finally:
        conn.close()


def test_pwa_static_assets(tmp_path: Path, monkeypatch) -> None:
    static_dir = tmp_path / "dist"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    (static_dir / "manifest.webmanifest").write_text('{"name": "Jarvise"}', encoding="utf-8")
    (static_dir / "sw.js").write_text("// sw", encoding="utf-8")
    (static_dir / "icon.svg").write_text("<svg></svg>", encoding="utf-8")
    (static_dir / "icon-192.png").write_bytes(b"\x89PNG")
    (static_dir / "icon-512.png").write_bytes(b"\x89PNG")

    monkeypatch.setenv("JARVISE_WEB_DIST", str(static_dir))
    client = TestClient(app)

    m1 = client.get("/manifest.webmanifest")
    assert m1.status_code == 200
    assert m1.headers["content-type"].startswith("application/manifest+json")
    assert m1.json()["name"] == "Jarvise"

    m2 = client.get("/manifest.json")
    assert m2.status_code == 200

    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert "javascript" in sw.headers["content-type"]

    icon = client.get("/icon.svg")
    assert icon.status_code == 200
    assert "svg" in icon.headers["content-type"]

    i192 = client.get("/icon-192.png")
    assert i192.status_code == 200
    assert "image/png" in i192.headers["content-type"]

    i512 = client.get("/icon-512.png")
    assert i512.status_code == 200
    assert "image/png" in i512.headers["content-type"]


def test_api_universe_endpoints(monkeypatch, tmp_path: Path) -> None:
    from jarvise_ingest.universe import seed_named_universe

    _stub_control_deps(monkeypatch)
    db = tmp_path / "universe.db"
    conn = open_db(db)
    seed_named_universe(conn, "paper_liquid")
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)

    # GET /api/universe
    resp = client.get("/api/universe")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert "BTCUSDT" in data["active_symbols"]

    # POST /api/universe/remove
    resp = client.post(
        "/api/universe/remove",
        json={"symbol": "BNBUSDT"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 200
    assert "BNBUSDT" not in resp.json()["active_symbols"]

    # POST /api/universe/sync with mocked _sync_market_symbols
    monkeypatch.setattr(
        "jarvise_web.app._sync_market_symbols",
        lambda syms, p, tf, htf: {"synced": list(syms), "warnings": [], "failed": []},
    )
    resp = client.post(
        "/api/universe/sync",
        json={"symbol": "BTCUSDT"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["synced_symbols"] == ["BTCUSDT"]


def test_api_rag_sync(monkeypatch) -> None:
    _stub_control_deps(monkeypatch)
    monkeypatch.setattr(
        "jarvise.rag.sync_notebook",
        lambda **kwargs: {"ok": True, "files": ["doc1.md"]},
    )
    monkeypatch.setattr(
        "jarvise.rag.index_sources",
        lambda **kwargs: {"ok": True, "indexed": 10},
    )
    monkeypatch.setattr("jarvise.rag.publish_redis_status", lambda key, payload: None)
    client = TestClient(app)
    resp = client.post(
        "/api/rag/sync",
        json={},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["profile"] == "chatoe"
    assert data["notebook_alias"] == "jarvise"
    assert "notebook_id" not in data and "url" not in data
    assert "@gmail.com" not in resp.text


def test_api_paper_auto_decide_config(monkeypatch) -> None:
    import os

    _stub_control_deps(monkeypatch)
    auto_key = "JARVISE_PAPER_AUTO_DECIDE"
    risk_key = "JARVISE_MAX_RISK_PER_TRADE_PCT"
    auto_before = os.environ.get(auto_key)
    risk_before = os.environ.get(risk_key)
    try:
        monkeypatch.delenv("REDIS_URL", raising=False)
        client = TestClient(app)

        # 1. GET config
        resp = client.get("/api/paper/auto-decide/config")
        assert resp.status_code == 200
        cfg = resp.json()
        assert cfg["ok"] is True
        assert "enabled" in cfg
        assert "max_risk_per_trade_pct" in cfg

        # 2. POST config JSON
        resp = client.post(
            "/api/paper/auto-decide/config",
            json={"enabled": True, "max_risk_per_trade_pct": 0.5},
            headers=ops_csrf_headers({"accept": "application/json"}),
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json()["enabled"] is True
        assert resp.json()["max_risk_per_trade_pct"] == 0.5

        # 3. GET /api/status includes auto_decide_config
        resp = client.get("/api/status")
        assert resp.status_code == 200
        status_data = resp.json()
        assert "auto_decide_config" in status_data
        assert status_data["auto_decide_config"]["enabled"] is True
        assert status_data["auto_decide_config"]["max_risk_per_trade_pct"] == 0.5

        # 4. POST config JSON with clamp (> 1.0 clamped to 1.0). "false" matches the old form string.
        resp = client.post(
            "/api/paper/auto-decide/config",
            json={"enabled": "false", "max_risk_per_trade_pct": 2.5},
            headers=ops_csrf_headers({"accept": "application/json"}),
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json()["enabled"] is False
        assert resp.json()["max_risk_per_trade_pct"] == 1.0
    finally:
        if auto_before is None:
            os.environ.pop(auto_key, None)
        else:
            os.environ[auto_key] = auto_before
        if risk_before is None:
            os.environ.pop(risk_key, None)
        else:
            os.environ[risk_key] = risk_before


def test_api_paper_auto_decide_run(monkeypatch) -> None:
    _stub_control_deps(monkeypatch)
    monkeypatch.setattr(
        "jarvise.jobs.run_paper_auto_decide",
        lambda: (0, {"ok": True, "skipped": False, "approved": []}),
    )
    client = TestClient(app)
    resp = client.post(
        "/api/paper/auto-decide/run",
        json={},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_api_doctrine_query(monkeypatch) -> None:
    _stub_control_deps(monkeypatch)
    monkeypatch.setattr(
        "jarvise.rag.doctrine_snippets",
        lambda q, limit=3: [{"text": "pullback rule", "source": "test.txt", "score": 0.85}],
    )
    client = TestClient(app)
    resp = client.get("/api/doctrine/query?q=pullback&limit=2", headers={"accept": "application/json"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert len(data["hits"]) == 1
    assert data["hits"][0]["text"] == "pullback rule"


def test_api_risk_caps_get_and_save(monkeypatch) -> None:
    import os

    _stub_control_deps(monkeypatch)
    cap_env_keys = (
        "JARVISE_MAX_NOTIONAL_PER_ORDER",
        "JARVISE_MAX_DAILY_LOSS_USD",
        "JARVISE_DRAWDOWN_LOCK_PCT",
        "JARVISE_MAX_OPEN_POSITIONS",
        "JARVISE_MAX_GROSS_NOTIONAL_PCT",
        "JARVISE_MAX_SYMBOL_NOTIONAL_PCT",
        "JARVISE_MAX_CORRELATED_BUCKET_PCT",
        "JARVISE_MAX_RISK_PER_TRADE_PCT",
    )
    cap_env_before = {key: os.environ.get(key) for key in cap_env_keys}
    try:
        monkeypatch.delenv("REDIS_URL", raising=False)
        client = TestClient(app)

        # GET /api/risk/caps
        resp = client.get("/api/risk/caps")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert "max_notional_per_order" in resp.json()["risk_caps"]

        # POST /api/risk/caps JSON
        resp = client.post(
            "/api/risk/caps",
            json={"max_notional_per_order": 2500.0, "drawdown_lock_pct": 6.0},
            headers=ops_csrf_headers({"accept": "application/json"}),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["risk_caps"]["max_notional_per_order"] == 2500.0
        assert data["risk_caps"]["drawdown_lock_pct"] == 6.0
    finally:
        for key, prev in cap_env_before.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


def test_api_risk_caps_rejects_zero_and_negative(monkeypatch) -> None:
    _stub_control_deps(monkeypatch)
    saved: list[tuple[str, float]] = []
    monkeypatch.setattr("jarvise_web.app.set_risk_cap", lambda k, v: saved.append((k, v)) or v)
    client = TestClient(app)
    for bad in (
        {"max_daily_loss_usd": 0},
        {"max_open_positions": -1},
        {"max_open_positions": 2.5},
        {"max_risk_per_trade_pct": 1.5},
        {"drawdown_lock_pct": 150},
        {"max_notional_per_order": "abc"},
    ):
        resp = client.post(
            "/api/risk/caps",
            json=bad,
            headers=ops_csrf_headers({"accept": "application/json"}),
        )
        assert resp.status_code == 400, bad
        body = resp.json()
        assert body["ok"] is False
        assert set(body["field_errors"]) == set(bad)
    # One invalid field blocks the whole save.
    resp = client.post(
        "/api/risk/caps",
        json={"max_notional_per_order": 1500, "max_daily_loss_usd": 0},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 400
    assert saved == []


def test_approve_refused_is_not_reported_as_success(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    client = TestClient(app)
    resp = client.post(
        "/approvals/approve",
        json={"id": "missing"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["ok"] is False
    assert body["error"] == "approval not pending"
    assert body["result"]["ok"] is False

    resp = client.post(
        "/approvals/reject",
        json={"id": "missing"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 409
    assert resp.json()["ok"] is False


def test_jobs_auth_headers_send_jobs_token(monkeypatch) -> None:
    from jarvise_web.app import jobs_auth_headers

    monkeypatch.delenv("JARVISE_JOBS_TOKEN", raising=False)
    assert jobs_auth_headers() == {}
    monkeypatch.setenv("JARVISE_JOBS_TOKEN", "t0k")
    headers = jobs_auth_headers()
    # jobs.py only checks X-Jarvise-Token.
    assert headers["X-Jarvise-Token"] == "t0k"


def test_api_pipeline_run(monkeypatch) -> None:
    _stub_control_deps(monkeypatch)
    monkeypatch.setattr(
        "jarvise.jobs.run_ingest_health",
        lambda: (0, {"ok": True, "timeframe": "4h", "symbols": {}}),
    )
    client = TestClient(app)

    # Valid job run
    resp = client.post(
        "/api/pipeline/run",
        json={"job": "ingest_health"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["job"] == "ingest_health"
    assert "result" in data

    # Invalid job run
    resp = client.post(
        "/api/pipeline/run",
        json={"job": "invalid_job"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 400


def test_api_ingest_health_run(monkeypatch) -> None:
    _stub_control_deps(monkeypatch)
    monkeypatch.setattr(
        "jarvise.jobs.run_ingest_health",
        lambda: (0, {"ok": True, "timeframe": "4h", "symbols": {}}),
    )
    client = TestClient(app)
    resp = client.post(
        "/api/ingest/health/run",
        json={},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_api_observability_preview_and_persist(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "obs.db"
    conn = open_db(db)
    ensure_paper_account(conn)
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))

    client = TestClient(app)
    resp = client.get("/api/observability/preview")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert "gauges" in data
    assert "job_runs" in data
    assert "endpoints" in data
    assert data["endpoints"]["web_metrics"] == "/metrics"

    resp2 = client.post(
        "/api/observability/persist",
        json={},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    assert resp2.status_code == 200
    assert resp2.json()["ok"] is True


def test_api_openclaw_model_routing(monkeypatch) -> None:
    _stub_control_deps(monkeypatch)
    client = TestClient(app)
    resp = client.get("/api/openclaw/model-routing")
    assert resp.status_code == 200
    data = resp.json()
    assert data["totalAgents"] == 5
    assert "DOCTRINE_JUDGE" in data["agents"]
    assert data["agents"]["DOCTRINE_JUDGE"]["primaryModel"] == "anthropic/claude-sonnet-5"
    assert data["agents"]["CONTEXT_DIGEST"]["primaryModel"] == "google/gemini-3.8-flash"


def test_universe_sync_reports_failed_symbols(monkeypatch, tmp_path: Path) -> None:
    _stub_control_deps(monkeypatch)
    db = tmp_path / "sync.db"
    open_db(db).close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    monkeypatch.setattr(
        "jarvise_web.app._sync_market_symbols",
        lambda syms, p, tf, htf: {
            "synced": [],
            "warnings": [],
            "failed": [{"symbol": "FOOUSDT", "step": "ingest 4h", "exit_code": 2}],
        },
    )
    client = TestClient(app)
    resp = client.post(
        "/api/universe/sync",
        json={"symbol": "FOOUSDT"},
        headers=ops_csrf_headers({"accept": "application/json"}),
    )
    body = resp.json()
    assert body["ok"] is False
    assert body["count"] == 0
    assert body["failed"][0]["symbol"] == "FOOUSDT"


def test_run_symbol_sync_classifies_steps(tmp_path: Path) -> None:
    from jarvise_web.app import _run_symbol_sync

    db = tmp_path / "steps.db"
    conn = open_db(db)
    upsert_market_technicals(
        conn,
        [
            {
                "symbol": "BTCUSDT",
                "timeframe": "4h",
                "timestamp": 1_700_000_000_000,
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": 1.0,
            }
        ],
    )
    conn.close()

    report: dict = {"synced": [], "warnings": [], "failed": []}
    # Exit 1 (provider warning) still counts as synced when candles exist.
    _run_symbol_sync(
        "BTCUSDT", [("ingest 4h", lambda a: 1, []), ("analyze", lambda a: 0, [])], db, "4h", report
    )
    assert report["synced"] == ["BTCUSDT"]
    assert report["warnings"] == [{"symbol": "BTCUSDT", "step": "ingest 4h", "exit_code": 1}]

    # Exit 2 stops the symbol and is a failure.
    _run_symbol_sync(
        "ETHUSDT", [("ingest 4h", lambda a: 2, []), ("analyze", lambda a: 0, [])], db, "4h", report
    )
    assert report["failed"][-1] == {"symbol": "ETHUSDT", "step": "ingest 4h", "exit_code": 2}

    # Clean exits but no candles stored is still a failure.
    _run_symbol_sync("SOLUSDT", [("ingest 4h", lambda a: 0, [])], db, "4h", report)
    assert report["failed"][-1]["symbol"] == "SOLUSDT"
    assert report["failed"][-1]["error"] == "no candles stored"

    def boom(_a):
        raise RuntimeError("binance down")

    _run_symbol_sync("XRPUSDT", [("ingest 4h", boom, [])], db, "4h", report)
    assert report["failed"][-1]["error"].startswith("RuntimeError: binance down")
    assert "SOLUSDT" not in report["synced"] and "XRPUSDT" not in report["synced"]
