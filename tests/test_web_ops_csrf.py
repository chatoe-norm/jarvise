"""CSRF guard on Ops / Home / Paper write routes. Basic auth stays as it is."""

from __future__ import annotations

import base64
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_ingest.db import open_db
from jarvise_ingest.universe import seed_named_universe
from jarvise_web.app import app

# path, JSON body that is valid for the handler once the guard passes
WRITE_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("/api/paper/ev-gate/reset", {"confirm": False}),
    ("/api/universe/add", {"symbol": "ADAUSDT", "asset_class": "crypto"}),
    ("/api/universe/sync", {"symbol": "BTCUSDT"}),
    ("/api/rag/sync", {}),
    ("/api/universe/remove", {"symbol": "ETHUSDT"}),
    ("/api/universe/reset", {"preset": "paper_core"}),
    ("/api/paper/auto-decide/config", {}),
    ("/api/paper/auto-decide/run", {}),
    ("/api/risk/caps", {}),
    ("/api/pipeline/run", {"job": "ingest_health"}),
    ("/api/ingest/health/run", {}),
    ("/api/ingest/backfill", {"symbols": ["BTCUSDT"], "timeframe": "4h", "since": "2024-01-01"}),
    ("/api/observability/persist", {}),
    ("/kill-switch/prepare", {"state": "on"}),
    ("/kill-switch", {"state": "on"}),
    ("/api/notify/quiet", {"enabled": False}),
    ("/approvals/approve", {"id": "missing"}),
    ("/approvals/reject", {"id": "missing"}),
    ("/paper/close", {"symbol": "BTCUSDT"}),
    ("/paper/metrics/persist", {}),
]

# Handler status once CSRF has passed. Not 403 csrf.
EXPECT_STATUS = {
    "/api/paper/ev-gate/reset": 400,
    "/api/universe/add": 200,
    "/api/universe/sync": 200,
    "/api/rag/sync": 200,
    "/api/universe/remove": 200,
    "/api/universe/reset": 200,
    "/api/paper/auto-decide/config": 200,
    "/api/paper/auto-decide/run": 200,
    "/api/risk/caps": 200,
    "/api/pipeline/run": 200,
    "/api/ingest/health/run": 200,
    "/api/ingest/backfill": 200,
    "/api/observability/persist": 200,
    "/kill-switch/prepare": 200,
    "/kill-switch": 400,
    "/api/notify/quiet": 200,
    "/approvals/approve": 409,
    "/approvals/reject": 409,
    "/paper/close": 400,
    "/paper/metrics/persist": 200,
}


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        del ex
        self.data[key] = value

    def get(self, key: str) -> str | None:
        return self.data.get(key)


class _FakeResp:
    status_code = 200
    text = "{}"

    def json(self) -> dict[str, Any]:
        return {"ok": True, "skipped": False, "approved": []}


class _FakeAsyncClient:
    def __init__(self, *args: object, **kwargs: object) -> None:
        del args, kwargs

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, *args: object) -> bool:
        del args
        return False

    async def post(self, *args: object, **kwargs: object) -> _FakeResp:
        del args, kwargs
        return _FakeResp()


def _auth_header() -> dict[str, str]:
    token = base64.b64encode(b"owner:pw").decode()
    return {"Authorization": f"Basic {token}"}


def _allow_headers(**extra: str) -> dict[str, str]:
    headers = {
        **_auth_header(),
        "X-Jarvise-Admin": "1",
        "Origin": "http://testserver",
        "Accept": "application/json",
    }
    headers.update(extra)
    return headers


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    monkeypatch.delenv("JARVISE_LIVE_TRADING", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    db = tmp_path / "ops.db"
    conn = open_db(db)
    seed_named_universe(conn, "paper_core")
    conn.close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    monkeypatch.setattr("jarvise_web.app._redis", lambda: _Redis())
    monkeypatch.setattr("jarvise_web.app.set_quiet_mode", lambda enabled: None)
    monkeypatch.setattr(
        "jarvise_web.app._sync_market_symbols",
        lambda symbols, path, timeframe, htf: {"synced": list(symbols), "warnings": [], "failed": []},
    )

    def _fake_run(sym: str, steps: object, path: object, timeframe: str, report: dict) -> None:
        del steps, path, timeframe
        report["synced"].append(sym)

    monkeypatch.setattr("jarvise_web.app._run_symbol_sync", _fake_run)
    monkeypatch.setattr("jarvise_web.app.httpx.AsyncClient", _FakeAsyncClient)
    return TestClient(app)


def _assert_csrf(resp) -> None:
    assert resp.status_code == 403
    assert resp.json()["detail"] == "csrf"


@pytest.mark.parametrize(("path", "payload"), WRITE_CALLS, ids=[path for path, _ in WRITE_CALLS])
def test_missing_admin_header_and_origin_is_csrf(client: TestClient, path: str, payload: dict) -> None:
    resp = client.post(path, json=payload, headers=_auth_header())
    _assert_csrf(resp)


@pytest.mark.parametrize(("path", "payload"), WRITE_CALLS, ids=[path for path, _ in WRITE_CALLS])
def test_cross_site_origin_is_csrf(client: TestClient, path: str, payload: dict) -> None:
    headers = _allow_headers(Origin="http://evil.example")
    resp = client.post(path, json=payload, headers=headers)
    _assert_csrf(resp)


@pytest.mark.parametrize(("path", "payload"), WRITE_CALLS, ids=[path for path, _ in WRITE_CALLS])
def test_form_urlencoded_is_csrf(client: TestClient, path: str, payload: dict) -> None:
    del payload
    headers = _allow_headers()
    headers.pop("Accept", None)
    resp = client.post(path, data={"unused": "1"}, headers=headers)
    _assert_csrf(resp)


@pytest.mark.parametrize(("path", "payload"), WRITE_CALLS, ids=[path for path, _ in WRITE_CALLS])
def test_malformed_origin_is_csrf_not_500(client: TestClient, path: str, payload: dict) -> None:
    resp = client.post(path, json=payload, headers=_allow_headers(Origin="http://["))
    _assert_csrf(resp)


@pytest.mark.parametrize(("path", "payload"), WRITE_CALLS, ids=[path for path, _ in WRITE_CALLS])
def test_same_origin_json_passes_csrf(client: TestClient, path: str, payload: dict) -> None:
    resp = client.post(path, json=payload, headers=_allow_headers())
    assert resp.status_code == EXPECT_STATUS[path]
    body = resp.json()
    if isinstance(body, dict):
        assert body.get("detail") != "csrf"


def test_missing_basic_auth_stays_401(client: TestClient) -> None:
    resp = client.post("/paper/metrics/persist", json={})
    assert resp.status_code == 401
    assert resp.json().get("detail") != "csrf"


def test_get_is_not_csrf_gated(client: TestClient) -> None:
    resp = client.get("/api/universe", headers=_auth_header())
    assert resp.status_code == 200


@pytest.mark.parametrize(
    ("path", "field"),
    [
        ("/api/universe/add", "symbol"),
        ("/api/universe/remove", "symbol"),
        ("/kill-switch/prepare", "state"),
        ("/kill-switch", "state"),
        ("/approvals/approve", "id"),
        ("/approvals/reject", "id"),
        ("/paper/close", "symbol"),
    ],
)
def test_missing_required_json_field_is_422(client: TestClient, path: str, field: str) -> None:
    resp = client.post(path, json={}, headers=_allow_headers())
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert any(item.get("loc") == ["body", field] for item in detail)


def test_quiet_accepts_json_bool_and_form_string(client: TestClient) -> None:
    on = client.post("/api/notify/quiet", json={"enabled": True}, headers=_allow_headers())
    assert on.status_code == 200
    assert on.json()["notify_quiet"] is True
    off = client.post("/api/notify/quiet", json={"enabled": "false"}, headers=_allow_headers())
    assert off.status_code == 200
    assert off.json()["notify_quiet"] is False
    default = client.post("/api/notify/quiet", json={}, headers=_allow_headers())
    assert default.status_code == 200
    assert default.json()["notify_quiet"] is False


def test_empty_body_with_json_content_type_is_accepted(client: TestClient) -> None:
    headers = _allow_headers()
    headers["Content-Type"] = "application/json"
    quiet = client.post("/api/notify/quiet", content=b"", headers=headers)
    assert quiet.status_code == 200
    assert quiet.json()["notify_quiet"] is False
    metrics = client.post("/paper/metrics/persist", content=b"", headers=headers)
    assert metrics.status_code == 200
    assert metrics.json()["ok"] is True


def test_invalid_utf8_json_is_422(client: TestClient) -> None:
    headers = _allow_headers()
    headers["Content-Type"] = "application/json"
    resp = client.post("/kill-switch", content=b'{"state":"\xff"}', headers=headers)
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Invalid JSON body"


def test_referer_fallback_when_origin_missing(client: TestClient) -> None:
    headers = _allow_headers()
    del headers["Origin"]
    headers["Referer"] = "http://testserver/ops"
    resp = client.post("/paper/metrics/persist", json={}, headers=headers)
    assert resp.status_code == 200
    assert resp.json().get("detail") != "csrf"


def test_admin_write_sec_fetch_cross_site_is_csrf(client: TestClient) -> None:
    resp = client.post(
        "/api/admin/partner/command",
        json={"cmd": "init"},
        headers=_allow_headers(**{"Sec-Fetch-Site": "cross-site"}),
    )
    _assert_csrf(resp)


def test_sec_fetch_site_cross_site_is_csrf_even_with_matching_origin(client: TestClient) -> None:
    resp = client.post(
        "/paper/metrics/persist",
        json={},
        headers=_allow_headers(**{"Sec-Fetch-Site": "cross-site"}),
    )
    _assert_csrf(resp)


def test_sec_fetch_site_same_origin_with_matching_origin_passes(client: TestClient) -> None:
    resp = client.post(
        "/paper/metrics/persist",
        json={},
        headers=_allow_headers(**{"Sec-Fetch-Site": "same-origin"}),
    )
    assert resp.status_code == 200
    assert resp.json().get("detail") != "csrf"


def test_sec_fetch_site_none_with_matching_origin_passes(client: TestClient) -> None:
    resp = client.post(
        "/paper/metrics/persist",
        json={},
        headers=_allow_headers(**{"Sec-Fetch-Site": "none"}),
    )
    assert resp.status_code == 200
    assert resp.json().get("detail") != "csrf"


def test_sec_fetch_site_absent_with_matching_origin_passes(client: TestClient) -> None:
    resp = client.post("/paper/metrics/persist", json={}, headers=_allow_headers())
    assert resp.status_code == 200
    assert resp.json().get("detail") != "csrf"


@pytest.mark.parametrize("origin", [None, "http://evil.example"])
def test_sec_fetch_site_absent_rejects_missing_or_mismatched_origin(
    client: TestClient, origin: str | None
) -> None:
    headers = _allow_headers()
    headers.pop("Sec-Fetch-Site", None)
    if origin is None:
        del headers["Origin"]
    else:
        headers["Origin"] = origin
    resp = client.post("/paper/metrics/persist", json={}, headers=headers)
    _assert_csrf(resp)


def test_sec_fetch_site_same_site_still_checks_origin(client: TestClient) -> None:
    allowed = client.post(
        "/paper/metrics/persist",
        json={},
        headers=_allow_headers(**{"Sec-Fetch-Site": "same-site"}),
    )
    assert allowed.status_code == 200
    assert allowed.json().get("detail") != "csrf"
    blocked = client.post(
        "/paper/metrics/persist",
        json={},
        headers=_allow_headers(Origin="http://evil.example", **{"Sec-Fetch-Site": "same-site"}),
    )
    _assert_csrf(blocked)
