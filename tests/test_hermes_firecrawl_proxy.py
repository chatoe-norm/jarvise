"""Hermes Firecrawl proxy. Upstream is a mock transport; no live network."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import httpx
import pytest

from jarvise.hermes import firecrawl_policy as policy
from jarvise.hermes.firecrawl_proxy import proxy_request

_TOKEN = "proxy-bearer-token"
_KEY_A = "fc-key-aaa-UNIQUE"
_KEY_B = "fc-key-bbb-UNIQUE"


def _env(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    monkeypatch.setenv("JARVISE_FIRECRAWL_PROXY_TOKEN", _TOKEN)
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEYS", f"{_KEY_A},{_KEY_B}")
    monkeypatch.delenv("JARVISE_FIRECRAWL_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(db))
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "5")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN", "2")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE", "2")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_KEY_COOLDOWN_S", "3600")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_UPSTREAM_URL", "https://api.firecrawl.dev")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_UPSTREAM_TIMEOUT_S", "60")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REQUEST_BYTES", "1000")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_RESPONSE_BYTES", "2000")


def _post(
    client: httpx.Client,
    *,
    path: str = "/v2/search",
    token: str = _TOKEN,
    body: bytes = b'{"query":"hermes"}',
    headers: dict[str, str] | None = None,
    now_ms: int = 1_767_225_600_000,
) -> tuple[int, bytes]:
    sent = {"Authorization": f"Bearer {token}"}
    if headers:
        sent.update(headers)
    status, _response_headers, payload = proxy_request(
        method="POST",
        target=path,
        headers=sent,
        body=body,
        client=client,
        now_ms=now_ms,
    )
    return status, payload


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_auth_fails_closed_and_does_not_call_upstream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    client = _client(handler)
    missing, missing_body = _post(client, token="")
    wrong, wrong_body = _post(client, token="other-bearer")
    monkeypatch.setenv("JARVISE_FIRECRAWL_PROXY_TOKEN", "")
    unset, unset_body = _post(client, token=_TOKEN)
    assert missing == wrong == unset == 401
    assert missing_body == wrong_body == unset_body
    assert _TOKEN.encode() not in missing_body
    assert calls == []
    health, health_headers, health_body = proxy_request(
        method="GET", target="/healthz", headers={}, body=b"", client=client
    )
    assert health == 200
    assert json.loads(health_body) == {"ok": True}
    assert "Authorization" not in health_headers


def test_search_reserves_then_forwards_only_the_upstream_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    status, body = _post(_client(handler))
    assert status == 200
    assert json.loads(body) == {"data": []}
    assert len(seen) == 1
    assert seen[0].url.path == "/v2/search"
    assert seen[0].headers["Authorization"] == f"Bearer {_KEY_A}"
    assert _TOKEN not in seen[0].headers["Authorization"]
    assert policy.check_credit_budget(db_path=db, now_ms=1_767_225_600_000)["used"] == 1


def test_cap_refuses_without_an_upstream_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "1")
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"data": []})

    client = _client(handler)
    assert _post(client)[0] == 200
    status, body = _post(client)
    assert status == 402
    assert json.loads(body)["reason"] == "monthly_cap"
    assert calls["n"] == 1
    assert policy.check_credit_budget(db_path=db, now_ms=1_767_225_600_000)["used"] == 1


def test_failover_cooldown_and_no_key_in_logs_or_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    auths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers["Authorization"]
        auths.append(auth)
        if auth.endswith(_KEY_A):
            return httpx.Response(402, json={"error": f"Insufficient credits {_KEY_A}"})
        return httpx.Response(200, json={"data": [f"hidden {_KEY_B}"]})

    caplog.set_level(logging.DEBUG, logger="jarvise")
    status, body = _post(_client(handler))
    assert status == 200
    assert _KEY_A.encode() not in body
    assert _KEY_B.encode() not in body
    assert b"[redacted]" in body
    assert auths == [f"Bearer {_KEY_A}", f"Bearer {_KEY_B}"]
    assert policy.check_credit_budget(db_path=db, now_ms=1_767_225_600_000)["used"] == 1
    raw = db.read_bytes()
    assert _KEY_A.encode() not in raw
    assert _KEY_B.encode() not in raw
    assert _TOKEN.encode() not in raw
    fingerprint = policy.key_fingerprint(_KEY_A).encode()
    assert fingerprint not in body
    logged = "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("jarvise"))
    assert _KEY_A not in logged
    assert _KEY_B not in logged
    assert _TOKEN not in logged
    cooled = policy.keys_not_cooling([_KEY_A, _KEY_B], db_path=db, now_ms=1_767_225_600_000)
    assert cooled == [_KEY_B]
    later = 1_767_225_600_000 + 3_600_000
    assert policy.keys_not_cooling([_KEY_A, _KEY_B], db_path=db, now_ms=later) == [_KEY_A, _KEY_B]


def test_all_keys_exhausted_voids_the_reservation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limit"})

    status, body = _post(_client(handler))
    assert status == 429
    payload = json.loads(body)
    assert payload["error"] == "keys_exhausted"
    assert _KEY_A not in body.decode()
    assert policy.check_credit_budget(db_path=db, now_ms=1_767_225_600_000)["used"] == 0


def test_network_error_voids_and_does_not_try_the_next_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("down")

    status, body = _post(_client(handler))
    assert status == 502
    assert json.loads(body)["error"] == "upstream_unreachable"
    assert calls["n"] == 1
    assert policy.check_credit_budget(db_path=db, now_ms=1_767_225_600_000)["used"] == 0


def test_quota_phrase_on_5xx_fails_over(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, json={"error": "Insufficient credits"})
        return httpx.Response(200, json={"data": []})

    status, _body = _post(_client(handler))
    assert status == 200
    assert calls["n"] == 2
    assert policy.check_credit_budget(db_path=db, now_ms=1_767_225_600_000)["used"] == 1


def test_scrape_is_allowed_and_other_paths_are_not(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"data": {}})

    client = _client(handler)
    status, _body = _post(client, path="/v2/scrape", body=b'{"url":"https://example.com"}')
    assert status == 200
    assert paths == ["/v2/scrape"]
    assert policy.check_credit_budget(db_path=db, now_ms=1_767_225_600_000)["used"] == 2
    denied, denied_body = _post(client, path="/v1/crawl")
    assert denied == 404
    assert json.loads(denied_body)["error"] == "not_found"
    assert paths == ["/v2/scrape"]


def test_run_key_cap_applies_only_when_the_header_is_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "4")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    client = _client(handler)
    assert _post(client)[0] == 200
    assert _post(client)[0] == 200
    first, _ = _post(client, headers={"X-Jarvise-Run-Key": "round-1"})
    second, second_body = _post(client, headers={"X-Jarvise-Run-Key": "round-1"})
    assert first == 200
    assert second == 429
    assert json.loads(second_body)["reason"] == "run_cap"


def test_bad_cap_and_zero_budget_do_not_call_upstream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"data": []})

    client = _client(handler)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100O")
    status, body = _post(client)
    assert status == 403
    assert json.loads(body)["reason"] == "non_numeric"
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "0")
    status, body = _post(client)
    assert status == 402
    assert json.loads(body)["reason"] == "hard_stop"
    assert calls["n"] == 0


def test_redirect_is_not_forwarded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://api.firecrawl.dev/v2/search"})

    status, body = _post(_client(handler))
    assert status == 502
    assert json.loads(body)["error"] == "upstream_redirect"
    assert b"Location" not in body
    assert policy.check_credit_budget(db_path=db, now_ms=1_767_225_600_000)["used"] == 0


def test_request_too_large_skips_upstream(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REQUEST_BYTES", "8")

    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("upstream called")

    status, body = _post(_client(handler), body=b'{"query":"too-big"}')
    assert status == 413
    assert json.loads(body)["error"] == "request_too_large"


def test_cooldown_row_stores_the_fingerprint_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    assert policy.mark_key_cooling(_KEY_A, cooldown_s=10, db_path=db, now_ms=1_000) is True
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT fingerprint, cooldown_until_ms FROM key_cooldown").fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == policy.key_fingerprint(_KEY_A)
    assert _KEY_A not in row[0]
    assert row[1] == 11_000
