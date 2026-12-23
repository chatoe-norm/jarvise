"""QM-3 read-only Quick API. Focused auth, host, validation, and payload tests."""

from __future__ import annotations

import base64
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.quick_klines_1h import Klines1h
from jarvise_assist.quick_scan import SHADOW_BARS_1H
from jarvise_ingest.timeframes import INTERVAL_MS
from jarvise_web import quick_api
from jarvise_web.app import app

_PREVIEW_FIELDS = ("entry", "sl", "tp1", "tp2", "size", "leverage", "margin", "margin_mode", "tif")
_ROUTES = (
    "/api/quick/market",
    "/api/quick/review?symbol=BTCUSDT",
    "/api/quick/preview?symbol=BTCUSDT&side=long",
)
_SOURCE = Path(__file__).resolve().parents[1] / "src" / "jarvise_web" / "quick_api.py"
_APP_SOURCE = Path(__file__).resolve().parents[1] / "src" / "jarvise_web" / "app.py"
_BANNED = (
    "jarvise_assist.quick_live",
    "import quick_live",
    "parse_quick_execute_mode",
)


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


@pytest.fixture(autouse=True)
def _reset_hooks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(quick_api, "reader", None)
    monkeypatch.setattr(quick_api, "klines_get", None)
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("JARVISE_PARTNER_PUBLIC_HOST", raising=False)


def _option_b_preview() -> dict[str, Any]:
    return {
        "entry": "100",
        "sl": "99",
        "tp1": "102",
        "tp2": None,
        "size": "0.5",
        "leverage": 5,
        "margin": "10",
        "margin_mode": "ISOLATED",
        "tif": None,
        "entry_type": "MARKET",
        "decision": "pass",
        "reasons": [],
        "freshness": {"account": "ok"},
        "can_submit": False,
    }


def _http_rows(limit: int) -> list[list[object]]:
    step = INTERVAL_MS["1h"]
    now_ms = int(time.time() * 1000)
    latest = (now_ms // step) * step - step
    start = latest - (limit - 1) * step
    rows: list[list[object]] = []
    for i in range(limit):
        open_ms = start + i * step
        rows.append([open_ms, "100", "101", "99", "100.5", "10", open_ms + step - 1])
    return rows


class _Get:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.calls: list[tuple[str, dict[str, object], float]] = []

    def __call__(self, path: str, params: dict[str, object], timeout: float) -> object:
        self.calls.append((path, params, timeout))
        return self.payload


@pytest.mark.parametrize("path", _ROUTES)
def test_auth_unset_is_503(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    _clear_auth(monkeypatch)
    resp = _client().get(path)
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


@pytest.mark.parametrize("path", _ROUTES)
def test_auth_bad_creds_is_401(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    _set_auth(monkeypatch)
    missing = _client().get(path)
    assert missing.status_code == 401
    token = base64.b64encode(b"owner:wrong").decode()
    bad = _client().get(path, headers={"Authorization": f"Basic {token}"})
    assert bad.status_code == 401


@pytest.mark.parametrize("path", _ROUTES)
def test_partner_public_host_returns_404(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    _set_auth(monkeypatch)
    monkeypatch.setenv("JARVISE_PARTNER_PUBLIC_HOST", "partner-api.normfintech.cloud")
    resp = _client().get(
        path,
        headers={"Host": "partner-api.normfintech.cloud", **_auth_headers()},
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}


@pytest.mark.parametrize(
    "path",
    (
        "/api/quick/market?symbol=BTC",
        "/api/quick/review?symbol=ethbtc",
        "/api/quick/preview?symbol=BTC-USDT&side=long",
        "/api/quick/review?symbol=BTCUSDT&leverage=0",
        "/api/quick/preview?symbol=BTCUSDT&side=long&leverage=126",
        "/api/quick/review?symbol=BTCUSDT&leverage=1.5",
        "/api/quick/market?limit=0",
        f"/api/quick/market?limit={SHADOW_BARS_1H + 1}",
    ),
)
def test_invalid_query_is_422(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    _set_auth(monkeypatch)
    resp = _client().get(path, headers=_auth_headers())
    assert resp.status_code == 422


def test_market_without_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_auth(monkeypatch)
    resp = _client().get("/api/quick/market", headers=_auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["quick_exec_universe"] == "core_explore"
    assert body["core_symbols"] == list(ASSIST_SYMBOLS)
    assert body["explore_symbols"] == []
    assert body["latest_scan"] is None
    assert "klines" not in body


def test_market_with_symbol_uses_injected_get(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_auth(monkeypatch)
    getter = _Get(_http_rows(2))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    resp = _client().get("/api/quick/market?symbol=btcusdt&limit=2", headers=_auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    klines = body["klines"]
    assert klines["symbol"] == "BTCUSDT"
    assert klines["ok"] is True
    assert len(klines["bars"]) == 2
    assert klines["reason"] is None
    assert klines["source"] == "http"
    assert isinstance(klines["latest_closed_open_ms"], int)
    assert getter.calls
    assert getter.calls[0][0] == "/fapi/v1/klines"


def test_market_reads_sqlite_without_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _set_auth(monkeypatch)
    db = tmp_path / "jarvise.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE assist_explore_symbols (symbol TEXT, added_at_ms INTEGER)")
        conn.execute("INSERT INTO assist_explore_symbols VALUES ('SOLUSDT', 1)")
        conn.commit()
        before = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
    finally:
        conn.close()
    db.chmod(0o444)
    monkeypatch.setenv("JARVISE_DB", str(db))
    resp = _client().get("/api/quick/market", headers=_auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["explore_symbols"] == ["SOLUSDT"]
    assert body["quick_exec_universe"] == "core_explore"
    after = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        assert after.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == before
        assert after.execute("SELECT symbol FROM assist_explore_symbols").fetchone()[0] == "SOLUSDT"
    finally:
        after.close()
    db.chmod(0o644)


def test_review_and_preview_keep_option_b_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_auth(monkeypatch)
    preview = _option_b_preview()

    def fake_preview(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["entry"] == "100.5"
        assert kwargs["stop"] == "99.25"
        assert kwargs["leverage"] == 5
        assert "risk_pct" not in kwargs
        return dict(preview)

    def fake_review(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "decision": "pass",
            "reasons": [],
            "freshness": {"account": "ok"},
            "preview": dict(preview),
        }

    monkeypatch.setattr(quick_api, "preview_order", fake_preview)
    monkeypatch.setattr(quick_api, "review_symbol", fake_review)
    review = _client().get(
        "/api/quick/review?symbol=BTCUSDT&side=long&entry=100.5&stop=99.25&leverage=5",
        headers=_auth_headers(),
    )
    assert review.status_code == 200
    review_body = review.json()
    assert review_body["decision"] == "pass"
    assert review_body["reasons"] == []
    assert "freshness" in review_body
    nested = review_body["preview"]
    assert tuple(nested)[:9] == _PREVIEW_FIELDS
    for field in ("entry", "sl", "tp1", "size", "margin"):
        assert isinstance(nested[field], str)
    assert nested["tif"] is None
    assert nested["entry_type"] == "MARKET"

    preview_resp = _client().get(
        "/api/quick/preview?symbol=BTCUSDT&side=long&entry=100.5&stop=99.25&leverage=5",
        headers=_auth_headers(),
    )
    assert preview_resp.status_code == 200
    preview_body = preview_resp.json()
    assert tuple(preview_body)[:9] == _PREVIEW_FIELDS
    for field in ("entry", "sl", "tp1", "size", "margin"):
        assert isinstance(preview_body[field], str)
    assert preview_body["tif"] is None
    assert preview_body["entry_type"] == "MARKET"


def test_review_ignores_caller_risk_pct(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_auth(monkeypatch)
    recorded: dict[str, Any] = {}

    def fake_review(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        recorded.update(kwargs)
        return {
            "decision": "unavailable",
            "reasons": [{"code": "settings_missing"}],
            "freshness": {},
            "preview": None,
        }

    monkeypatch.setattr(quick_api, "review_symbol", fake_review)
    resp = _client().get(
        "/api/quick/review?symbol=BTCUSDT&side=long&risk_pct=1.9",
        headers=_auth_headers(),
    )
    assert resp.status_code == 200
    assert "risk_pct" not in recorded


def test_preview_ignores_caller_risk_pct(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_auth(monkeypatch)
    recorded: dict[str, Any] = {}

    def fake_preview(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        recorded.update(kwargs)
        return _option_b_preview()

    monkeypatch.setattr(quick_api, "preview_order", fake_preview)
    resp = _client().get(
        "/api/quick/preview?symbol=BTCUSDT&side=long&risk_pct=1.9",
        headers=_auth_headers(),
    )
    assert resp.status_code == 200
    assert "risk_pct" not in recorded


def test_review_and_preview_fail_closed_on_missing_db(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_auth(monkeypatch)
    review = _client().get("/api/quick/review?symbol=BTCUSDT", headers=_auth_headers())
    assert review.status_code == 200
    review_body = review.json()
    assert review_body["decision"] != "pass"
    assert review_body["reasons"]
    assert review_body["preview"] is None

    preview = _client().get(
        "/api/quick/preview?symbol=BTCUSDT&side=long&stop=99",
        headers=_auth_headers(),
    )
    assert preview.status_code == 200
    preview_body = preview.json()
    assert tuple(preview_body)[:9] == _PREVIEW_FIELDS
    assert preview_body["tif"] is None
    assert preview_body["entry_type"] == "MARKET"
    assert preview_body["decision"] != "pass"
    assert preview_body["reasons"]
    assert preview_body["can_submit"] is False


def test_routes_never_call_open_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _set_auth(monkeypatch)
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    db.chmod(0o444)
    monkeypatch.setenv("JARVISE_DB", str(db))

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("open_db must not run")

    monkeypatch.setattr("jarvise_ingest.db.open_db", boom)
    monkeypatch.setattr("jarvise_web.app.open_db", boom)

    class _Reader:
        def usdt_wallet_and_available(self) -> tuple[str, str]:
            raise RuntimeError("no network")

        def position_risk(self) -> list[Any]:
            raise RuntimeError("no network")

        def all_open_orders(self) -> list[Any]:
            raise RuntimeError("no network")

    monkeypatch.setattr(quick_api, "reader", _Reader())
    getter = _Get(_http_rows(1))
    monkeypatch.setattr(quick_api, "klines_get", getter)
    market = _client().get("/api/quick/market?symbol=BTCUSDT&limit=1", headers=_auth_headers())
    review = _client().get("/api/quick/review?symbol=BTCUSDT", headers=_auth_headers())
    preview = _client().get(
        "/api/quick/preview?symbol=BTCUSDT&side=long",
        headers=_auth_headers(),
    )
    assert market.status_code == 200
    assert review.status_code == 200
    assert preview.status_code == 200
    db.chmod(0o644)


def test_source_pin_has_no_banned_substrings() -> None:
    for path in (_SOURCE, _APP_SOURCE):
        text = path.read_text(encoding="utf-8")
        for banned in _BANNED:
            assert banned not in text, path


def test_injected_klines_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_auth(monkeypatch)

    def fake_load(symbol: str, **_kwargs: Any) -> Klines1h:
        return Klines1h(symbol, False, [], "missing", None, 1)

    monkeypatch.setattr(quick_api, "load_1h_klines", fake_load)
    resp = _client().get("/api/quick/market?symbol=ETHUSDT", headers=_auth_headers())
    assert resp.status_code == 200
    assert resp.json()["klines"]["reason"] == "missing"
