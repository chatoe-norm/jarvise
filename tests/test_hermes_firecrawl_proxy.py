"""Hermes Firecrawl proxy. Upstream is a mock transport; no live network."""

from __future__ import annotations

import json
import logging
import re
import socket
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from jarvise.hermes import firecrawl_policy as policy
from jarvise.hermes.firecrawl_proxy import (
    PROXY_ROUTES,
    FirecrawlProxyHandler,
    FirecrawlProxyServer,
    load_proxy_limits,
    proxy_request,
)

_TOKEN = "proxy-bearer-token"
_KEY_A = "fc-key-aaa-UNIQUE"
_KEY_B = "fc-key-bbb-UNIQUE"
ROOT = Path(__file__).resolve().parents[1]
_NOW = 1_767_225_600_000
_ISOLATED = (
    "JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S",
    "JARVISE_HERMES_FIRECRAWL_SEARCH_BLOCK_SIZE",
    "JARVISE_HERMES_FIRECRAWL_SEARCH_DEFAULT_LIMIT",
    "JARVISE_HERMES_FIRECRAWL_MAX_SEARCH_LIMIT",
    "JARVISE_HERMES_FIRECRAWL_CREDITS_JSON",
    "JARVISE_HERMES_FIRECRAWL_CREDITS_SCREENSHOT",
    "JARVISE_HERMES_FIRECRAWL_CREDITS_STEALTH",
    "JARVISE_HERMES_FIRECRAWL_CREDITS_PER_ACTION",
    "JARVISE_HERMES_FIRECRAWL_CREDITS_CHANGE_TRACKING",
    "JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS",
    "JARVISE_HERMES_FIRECRAWL_MAX_CONNS",
    "JARVISE_HERMES_FIRECRAWL_HEALTH_RESERVED_CONNS",
    "JARVISE_HERMES_FIRECRAWL_REQUEST_LINE_TIMEOUT_S",
    "JARVISE_HERMES_FIRECRAWL_HEADER_TIMEOUT_S",
    "JARVISE_HERMES_FIRECRAWL_BODY_TIMEOUT_S",
    "JARVISE_HERMES_FIRECRAWL_KEEPALIVE_IDLE_S",
    "JARVISE_HERMES_FIRECRAWL_QUOTA_SCAN_BYTES",
)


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
    for name in _ISOLATED:
        monkeypatch.delenv(name, raising=False)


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


def _used(db: Path) -> int:
    return int(policy.check_credit_budget(db_path=db, now_ms=_NOW)["used"])


def _ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"data": []})


def test_large_limit_reserves_result_blocks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return _ok(request)

    client = _client(handler)
    wide = b'{"query":"hermes","limit":25}'
    narrow = b'{"query":"hermes","limit":11}'
    assert _post(client, body=wide)[0] == 200
    assert _used(db) == 3
    assert _post(client, body=narrow)[0] == 200
    assert _used(db) == 5
    assert seen == [wide, narrow]


def test_search_with_scrape_options_adds_page_cost(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "20")
    client = _client(_ok)
    scraped = b'{"query":"hermes","limit":4,"scrapeOptions":{"formats":["markdown"]}}'
    empty = b'{"query":"hermes","limit":4,"scrapeOptions":{}}'
    assert _post(client, body=scraped)[0] == 200
    assert _used(db) == 9
    assert _post(client, body=empty)[0] == 200
    assert _used(db) == 18


def test_costly_scrape_options_add_each_extra_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "20")
    rates = policy.load_cost_rates()
    assert (rates.json_extra, rates.screenshot_extra, rates.stealth_extra, rates.action_extra) == (
        4,
        1,
        4,
        1,
    )
    body = json.dumps(
        {
            "url": "https://example.com",
            "formats": ["json", "screenshot"],
            "proxy": "stealth",
            "actions": [{"type": "wait"}],
            "jsonOptions": {"prompt": "title", "schema": {"type": "object"}},
            "screenshotOptions": {"fullPage": True},
        }
    ).encode()
    assert _post(_client(_ok), path="/v2/scrape", body=body)[0] == 200
    assert _used(db) == 2 + 4 + 1 + 4 + 1


def test_json_extra_override_changes_the_reservation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_JSON", "0")
    body = b'{"url":"https://example.com","formats":["json"]}'
    assert _post(_client(_ok), path="/v2/scrape", body=body)[0] == 200
    assert _used(db) == 2


def test_reported_cost_above_the_reservation_is_charged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "30")
    marker = "BODYMARKER-do-not-log"

    def handler(request: httpx.Request) -> httpx.Response:
        if b'"limit"' in request.content:
            return httpx.Response(200, json={"creditsUsed": 1, "data": []})
        return httpx.Response(200, json={"creditsUsed": 20, "data": []})

    client = _client(handler)
    assert _post(client, body=b'{"query":"hermes","limit":25}')[0] == 200
    assert _used(db) == 1
    with caplog.at_level(logging.WARNING):
        status, _body = _post(client, body=f'{{"query":"{marker}"}}'.encode())
    assert status == 200
    assert _used(db) == 21
    assert "reason=reported_over_reserved reserved=1 reported=20" in caplog.text
    assert marker not in caplog.text


def test_disallowed_cost_options_are_rejected_without_the_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _ok(_request)

    client = _client(handler)
    cases = (
        (
            "/v2/search",
            b'{"query":"hermes","webhook":"https://hooks.example/secret-value"}',
            "option_rejected",
        ),
        ("/v2/search", b"[]", "invalid_body"),
        ("/v2/scrape", b'{"url":"https://example.com","parsers":["pdf"]}', "option_rejected"),
    )
    for path, body, reason in cases:
        status, payload = _post(client, path=path, body=body)
        assert status == 400
        parsed = json.loads(payload)
        assert parsed == {"ok": False, "error": "bad_request", "reason": reason}
        assert b"webhook" not in payload
        assert b"secret-value" not in payload
        assert b"parsers" not in payload
        assert b"pdf" not in payload
    assert calls["n"] == 0
    assert _used(db) == 0


def test_cap_refuses_when_conservative_cost_exceeds_the_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _ok(_request)

    status, body = _post(_client(handler), body=b'{"query":"hermes","limit":100}')
    assert status == 402
    assert json.loads(body)["reason"] == "monthly_cap"
    assert calls["n"] == 0
    assert _used(db) == 0


def test_quota_phrase_outside_the_scan_window_does_not_fail_over(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_QUOTA_SCAN_BYTES", "32")
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, content=b"x" * 40 + b"quota exceeded")

    status, _body = _post(_client(handler))
    assert status == 500
    assert calls["n"] == 1
    assert _used(db) == 0


def test_gateway_contract_is_static_until_the_pin_can_be_inspected() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    doc = (ROOT / "docs/ops/hermes-stage-a.md").read_text(encoding="utf-8")
    url = "FIRECRAWL_API_URL=http://hermes-firecrawl-proxy:${JARVISE_HERMES_FIRECRAWL_PROXY_PORT:-8096}"
    assert url in compose
    assert "FIRECRAWL_API_KEY=${JARVISE_FIRECRAWL_PROXY_TOKEN:-}" in compose
    assert PROXY_ROUTES == {("POST", "/v2/search"): "search", ("POST", "/v2/scrape"): "scrape"}
    digest = "sha256:3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9"
    assert digest in doc
    assert "Owner post-deploy smoke" in doc
    assert "2026-12-11" in doc
    assert "docker.sock" in doc


def _listen(monkeypatch: pytest.MonkeyPatch, db: Path) -> FirecrawlProxyServer:
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_CONNS", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_HEALTH_RESERVED_CONNS", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_REQUEST_LINE_TIMEOUT_S", "5")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_HEADER_TIMEOUT_S", "5")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_BODY_TIMEOUT_S", "30")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_KEEPALIVE_IDLE_S", "1")
    limits = load_proxy_limits()
    assert limits.error is None
    server = FirecrawlProxyServer(("127.0.0.1", 0), FirecrawlProxyHandler, limits)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return server


def _stop(server: FirecrawlProxyServer, *socks: socket.socket) -> None:
    for sock in socks:
        try:
            sock.close()
        except OSError:
            pass
    server.shutdown()
    server.server_close()


def _stall(server: FirecrawlProxyServer) -> socket.socket:
    sock = socket.create_connection(server.server_address, timeout=1)
    sock.settimeout(None)
    return sock


def _read_http(sock: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return data
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    match = re.search(rb"Content-Length: (\d+)", head)
    need = int(match.group(1)) if match is not None else 0
    while len(rest) < need:
        chunk = sock.recv(4096)
        if not chunk:
            break
        rest += chunk
    return head + b"\r\n\r\n" + rest[:need]


def test_stalled_unauthenticated_body_is_rejected_without_waiting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _listen(monkeypatch, tmp_path / "usage.sqlite")
    sock = socket.create_connection(server.server_address, timeout=1)
    try:
        sock.sendall(b"POST /v2/search HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 1000000\r\n\r\n")
        sock.settimeout(0.5)
        data = sock.recv(4096)
    finally:
        _stop(server, sock)
    assert b"401" in data
    assert b"unauthorized" in data


def test_idle_keepalive_closes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    server = _listen(monkeypatch, tmp_path / "usage.sqlite")
    sock = socket.create_connection(server.server_address, timeout=1)
    try:
        sock.settimeout(2.5)
        sock.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        opened = _read_http(sock)
        assert b"200" in opened
        started = time.monotonic()
        try:
            rest = sock.recv(64)
        except TimeoutError:
            rest = b"still-open"
        elapsed = time.monotonic() - started
    finally:
        _stop(server, sock)
    assert rest == b""
    assert elapsed >= 0.5
    assert elapsed < 2.5


def test_connections_above_the_limit_are_not_served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    server = _listen(monkeypatch, tmp_path / "usage.sqlite")
    first = _stall(server)
    second: socket.socket | None = None
    extra: socket.socket | None = None
    data = b""
    try:
        server.wait_inflight(1, 1.0)
        second = _stall(server)
        server.wait_inflight(2, 1.0)
        extra = socket.create_connection(server.server_address, timeout=1)
        extra.settimeout(0.5)
        try:
            extra.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            data = extra.recv(256)
        except OSError:
            data = b""
    finally:
        live = [sock for sock in (first, second, extra) if sock is not None]
        _stop(server, *live)
    assert b"200" not in data


def test_healthcheck_answers_while_a_worker_is_stalled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _listen(monkeypatch, tmp_path / "usage.sqlite")
    stalled = _stall(server)
    probe = None
    try:
        server.wait_inflight(1, 1.0)
        probe = socket.create_connection(server.server_address, timeout=1)
        probe.settimeout(1)
        probe.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        data = _read_http(probe)
    finally:
        _stop(server, stalled, *([probe] if probe is not None else []))
    assert b"200" in data
    assert b'"ok":true' in data
