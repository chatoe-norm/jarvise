"""Dashboard basic auth fails closed unless the dev opt-out is explicit."""

from __future__ import annotations

import base64
import logging

import pytest
from fastapi.testclient import TestClient

from jarvise_web import app as web_app
from jarvise_web.app import app


def _clear_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_DEV_OPEN", raising=False)


def _stub_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvise_web.app.redis_get_json", lambda key: {"ok": True, "key": key})
    monkeypatch.setattr("jarvise_web.app.redis_get", lambda key: "0")
    monkeypatch.setattr("jarvise_web.app.redis_get_strict", lambda key: "0")
    monkeypatch.setattr("jarvise_web.app.qdrant_info", lambda: {"exists": True, "points": 0})


def _asset_client(tmp_path) -> TestClient:
    root = tmp_path / "assets"
    root.mkdir(exist_ok=True)
    (root / "app.js").write_text("ok", encoding="utf-8")
    return TestClient(web_app._AssetsBasicAuth(directory=str(root)))


def test_require_auth_unset_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth(monkeypatch)
    resp = TestClient(app).get("/api/status")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


def test_require_auth_either_credential_missing_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    resp = TestClient(app).get("/api/status")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


@pytest.mark.parametrize("flag", ["1", "true", "YES", "on"])
def test_dev_open_serves_when_auth_unset(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    _clear_auth(monkeypatch)
    _stub_status(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", flag)
    resp = TestClient(app).get("/api/status")
    assert resp.status_code == 200


@pytest.mark.parametrize(
    ("user", "password"),
    [("owner", ""), ("", "pw")],
)
def test_dev_open_half_filled_is_503(monkeypatch: pytest.MonkeyPatch, user: str, password: str) -> None:
    _clear_auth(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", user)
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", password)
    resp = TestClient(app).get("/api/status")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


def test_dev_open_false_stays_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "false")
    resp = TestClient(app).get("/api/status")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


def test_healthz_stays_open_when_auth_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth(monkeypatch)
    resp = TestClient(app).get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_metrics_stays_open_when_auth_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth(monkeypatch)
    resp = TestClient(app).get("/metrics")
    assert resp.status_code == 200


def test_dev_open_does_not_open_owner_api(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    resp = TestClient(app).get("/api/owner/partner")
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "owner_auth_not_configured"


def test_configured_auth_stays_401_when_dev_open(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_status(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    anon = TestClient(app).get("/api/status")
    assert anon.status_code == 401
    token = base64.b64encode(b"owner:pw").decode()
    authed = TestClient(app).get("/api/status", headers={"Authorization": f"Basic {token}"})
    assert authed.status_code == 200


def test_assets_unset_is_503(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _clear_auth(monkeypatch)
    resp = _asset_client(tmp_path).get("/app.js")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


@pytest.mark.parametrize(
    ("user", "password"),
    [("owner", ""), ("", "pw")],
)
def test_assets_dev_open_half_filled_is_503(
    monkeypatch: pytest.MonkeyPatch, tmp_path, user: str, password: str
) -> None:
    _clear_auth(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", user)
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", password)
    resp = _asset_client(tmp_path).get("/app.js")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "auth_not_configured"


def test_assets_dev_open_serves_when_unset(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _clear_auth(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    resp = _asset_client(tmp_path).get("/app.js")
    assert resp.status_code == 200
    assert resp.text == "ok"


def test_assets_configured_stay_401_when_dev_open(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "yes")
    client = _asset_client(tmp_path)
    anon = client.get("/app.js")
    assert anon.status_code == 401
    token = base64.b64encode(b"owner:pw").decode()
    authed = client.get("/app.js", headers={"Authorization": f"Basic {token}"})
    assert authed.status_code == 200


def test_unconfigured_denial_logs_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _clear_auth(monkeypatch)
    monkeypatch.setattr(web_app, "_logged_auth_unconfigured", False)
    client = TestClient(app)
    with caplog.at_level(logging.WARNING, logger="jarvise_web.app"):
        first = client.get("/api/status")
        second = client.get("/api/status")
    assert first.status_code == 503
    assert second.status_code == 503
    notes = [
        rec for rec in caplog.records if rec.name == "jarvise_web.app" and "not configured" in rec.message
    ]
    assert len(notes) == 1
    assert "WEB_BASIC_AUTH_PASSWORD" not in notes[0].message


def test_dev_open_logs_once(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _clear_auth(monkeypatch)
    _stub_status(monkeypatch)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    monkeypatch.setattr(web_app, "_logged_auth_dev_open", False)
    client = TestClient(app)
    with caplog.at_level(logging.WARNING, logger="jarvise_web.app"):
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/status").status_code == 200
    notes = [rec for rec in caplog.records if rec.name == "jarvise_web.app" and "DEV_OPEN" in rec.message]
    assert len(notes) == 1
