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
    "JARVISE_HERMES_FIRECRAWL_REQUEST_DEADLINE_S",
    "JARVISE_HERMES_FIRECRAWL_BODY_DEADLINE_S",
    "JARVISE_HERMES_FIRECRAWL_MAX_JSON_DEPTH",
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


def _statuses(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT status FROM reservations ORDER BY id").fetchall()
    finally:
        conn.close()
    return [str(row[0]) for row in rows]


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
    assert [json.loads(item)["limit"] for item in seen] == [25, 11]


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
        payload = json.loads(request.content)
        if payload.get("query") == "hermes":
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


def test_zero_base_price_stops_before_extras(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "50")
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _ok(_request)

    client = _client(handler)
    search_extras = json.dumps(
        {
            "query": "hermes",
            "scrapeOptions": {
                "formats": ["json", "screenshot"],
                "proxy": "stealth",
                "actions": [{"type": "wait"}],
            },
        }
    ).encode()
    scrape_extras = json.dumps(
        {
            "url": "https://example.com",
            "formats": ["json", "screenshot"],
            "proxy": "stealth",
            "actions": [{"type": "wait"}],
        }
    ).encode()

    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH", "0")
    status, body = _post(client, body=search_extras)
    assert status == 402
    assert json.loads(body) == {"ok": False, "error": "credit_cap", "reason": "hard_stop"}
    plain, plain_body = _post(client)
    assert plain == 402
    assert json.loads(plain_body)["reason"] == "hard_stop"

    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE", "0")
    scraped, scraped_body = _post(client, path="/v2/scrape", body=scrape_extras)
    assert scraped == 402
    assert json.loads(scraped_body)["reason"] == "hard_stop"
    embedded, embedded_body = _post(client, body=search_extras)
    assert embedded == 402
    assert json.loads(embedded_body)["reason"] == "hard_stop"

    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH", "0")
    bad, bad_body = _post(client, body=b'{"query":"hermes","scrapeOptions":{"parsers":["pdf"]}}')
    assert bad == 400
    assert json.loads(bad_body) == {"ok": False, "error": "bad_request", "reason": "option_rejected"}
    assert calls["n"] == 0
    assert _used(db) == 0


def test_omitted_limit_is_priced_on_the_forwarded_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SEARCH_DEFAULT_LIMIT", "11")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_SEARCH_LIMIT", "20")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SEARCH_BLOCK_SIZE", "10")
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return _ok(request)

    client = _client(handler)
    omitted = b'{"query":"hermes"}'
    assert b"limit" not in omitted
    assert _post(client, body=omitted)[0] == 200
    forwarded = json.loads(seen[0])
    assert forwarded["limit"] == 11
    blocks = (11 + 10 - 1) // 10
    assert _used(db) == blocks * 1

    scraped = b'{"query":"hermes","scrapeOptions":{"formats":["markdown"]}}'
    assert b'"limit"' not in scraped
    assert _post(client, body=scraped)[0] == 200
    second = json.loads(seen[1])
    assert second["limit"] == 11
    assert second["scrapeOptions"] == {"formats": ["markdown"]}
    assert _used(db) == blocks * 1 + (blocks * 1 + 2 * 11)

    over, over_body = _post(client, body=b'{"query":"hermes","limit":21}')
    assert over == 400
    assert json.loads(over_body)["reason"] == "option_rejected"
    assert len(seen) == 2


def test_duplicate_limit_uses_the_last_value(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return _ok(request)

    status, _body = _post(_client(handler), body=b'{"query":"hermes","limit":1,"limit":10}')
    assert status == 200
    assert json.loads(seen[0])["limit"] == 10
    assert seen[0].count(b'"limit"') == 1
    assert _used(db) == 1


def test_malformed_bodies_are_sanitized_bad_requests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    # Above the 5,000-digit integer, still under the recursion fixture.
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REQUEST_BYTES", "20000")
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _ok(_request)

    client = _client(handler)
    huge = b'{"query":"hermes","limit":' + (b"9" * 5000) + b"}"
    cases = (
        huge,
        b'{"query":"hermes","limit":1.5}',
        b'{"query":"hermes","limit":NaN}',
        b'{"query":"hermes","limit":Infinity}',
        b'{"query":"hermes","limit":-Infinity}',
        b'{"query":"hermes","limit":-1}',
        b'{"query":"hermes","limit":0}',
        b'{"query":"hermes","limit":true}',
        b'{"query":"hermes","timeout":0}',
        b'{"url":"https://example.com","maxAge":0}',
        b'{"url":"https://example.com","waitFor":false}',
        b'{"url":"https://example.com","timeout":1.0}',
        b'{"query":"hermes","sources":[{"type":[]}]}',
        b'{"query":"hermes","sources":[{"type":{}}]}',
    )
    with caplog.at_level(logging.DEBUG):
        for body in cases:
            path = "/v2/scrape" if b'"url"' in body else "/v2/search"
            status, payload = _post(client, path=path, body=body)
            assert status == 400
            parsed = json.loads(payload)
            assert parsed["error"] == "bad_request"
            assert parsed["reason"] in {"invalid_body", "option_rejected"}
            assert b"9" * 20 not in payload
            assert b"NaN" not in payload
            assert b"Infinity" not in payload
            assert b"Traceback" not in payload
    assert "9" * 20 not in caplog.text
    assert calls["n"] == 0
    assert _used(db) == 0

    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_JSON_DEPTH", "3")
    deep = b'{"url":"https://example.com","jsonOptions":{"schema":{"type":{"a":1}}}}'
    status, payload = _post(client, path="/v2/scrape", body=deep)
    assert status == 400
    assert json.loads(payload)["reason"] == "invalid_body"
    flat, _flat_body = _post(client, body=b'{"query":"hermes"}')
    assert flat == 200

    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_JSON_DEPTH", "20000")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REQUEST_BYTES", "100000")
    nest = 10000
    recursive = b"[" * nest + b"1" + b"]" * nest
    status, payload = _post(client, body=recursive)
    assert status == 400
    assert json.loads(payload)["error"] == "bad_request"
    assert b"[" not in payload
    assert calls["n"] == 1


def test_success_with_hostile_usage_finalizes_and_passes_the_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_RESPONSE_BYTES", "200000")
    depth = 10_000
    huge = b'{"creditsUsed":20,"data":{"extracted":' + (b"9" * 5000) + b"}}"
    deep = b'{"creditsUsed":20,"data":' + (b'{"a":' * depth) + b"1" + (b"}" * depth) + b"}"
    broken = b'{"creditsUsed":20, BROKEN-BODY-MARKER'
    bodies = (huge, deep, broken)
    sent = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        raw = bodies[sent["n"]]
        sent["n"] += 1
        return httpx.Response(200, content=raw)

    client = _client(handler)
    with caplog.at_level(logging.DEBUG):
        for raw in bodies:
            status, payload = _post(client)
            assert status == 200
            assert payload == raw
    assert sent["n"] == 3
    assert _statuses(db) == ["billed", "billed", "billed"]
    assert "reserved" not in _statuses(db)
    # Readable creditsUsed is charged; a malformed body keeps the reserved amount.
    assert _used(db) == 20 + 20 + 1
    assert "9" * 20 not in caplog.text
    assert "BROKEN-BODY-MARKER" not in caplog.text
    assert "Traceback" not in caplog.text
    assert "reason=usage_unreadable" in caplog.text
    assert caplog.text.count("reason=usage_unreadable") == 1


def test_exception_after_upstream_success_still_finalizes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    raw = b'{"creditsUsed":20,"data":[]}'

    def boom(_body: bytes, *, max_reported: int) -> int | None:
        raise RuntimeError("secret-usage-marker")

    monkeypatch.setattr("jarvise.hermes.firecrawl_proxy._reported_credits", boom)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, content=raw)

    with caplog.at_level(logging.DEBUG):
        status, payload = _post(_client(handler))
    assert status == 201
    assert payload == raw
    assert _statuses(db) == ["billed"]
    assert _used(db) == 1
    assert "secret-usage-marker" not in caplog.text
    assert "Traceback" not in caplog.text
    assert "reason=usage_unreadable" in caplog.text


def test_reported_usage_ignores_scraped_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    bodies = (
        b'{"creditsUsed":2,"data":{"markdown":"see creditsUsed: 999"}}',
        b'{"data":{"markdown":"creditsUsed: 1","creditsUsed":6}}',
        b'{"\\u0063reditsUsed":8}',
        b'{"credits_used":3,"creditsUsed":4}',
    )

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        return httpx.Response(200, content=bodies[int(payload["query"])])

    client = _client(handler)
    for index, _raw in enumerate(bodies):
        status, payload = _post(client, body=f'{{"query":"{index}"}}'.encode())
        assert status == 200
        assert payload == bodies[index]
    assert _statuses(db) == ["billed", "billed", "billed", "billed"]
    assert _used(db) == 2 + 6 + 8 + 4


def test_non_finite_request_numbers_never_reach_upstream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "1000")
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=request.content)

    client = _client(handler)
    cases = (
        (
            "/v2/scrape",
            b'{"url":"https://example.com","actions":[{"type":"wait","milliseconds":NaN}]}',
        ),
        (
            "/v2/search",
            b'{"query":"hermes","scrapeOptions":{"actions":[{"type":"wait","milliseconds":1e999}]}}',
        ),
        (
            "/v2/search",
            b'{"query":"hermes","scrapeOptions":{"jsonOptions":{"schema":{"minimum":-Infinity}}}}',
        ),
        ("/v2/search", b'{"query":"hermes","timeout":Infinity}'),
    )
    with caplog.at_level(logging.DEBUG):
        for path, body in cases:
            status, payload = _post(client, path=path, body=body)
            assert status == 400
            parsed = json.loads(payload)
            assert parsed == {"ok": False, "error": "bad_request", "reason": "invalid_body"}
            assert b"NaN" not in payload
            assert b"Infinity" not in payload
            assert b"1e999" not in payload
    assert calls["n"] == 0
    assert _used(db) == 0
    assert _statuses(db) == []
    assert "NaN" not in caplog.text
    assert "Infinity" not in caplog.text
    assert "Traceback" not in caplog.text

    finite = b'{"url":"https://example.com","jsonOptions":{"schema":{"minimum":0.5}}}'
    assert _post(client, path="/v2/scrape", body=finite)[0] == 200
    assert calls["n"] == 1


def test_unexpected_body_errors_stay_inside_the_handler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)

    def boom(_value: object) -> bool:
        raise RuntimeError("secret-body-marker")

    monkeypatch.setattr("jarvise.hermes.firecrawl_proxy._sources_ok", boom)
    with caplog.at_level(logging.DEBUG):
        status, payload = _post(_client(_ok), body=b'{"query":"hermes","sources":["web"]}')
    assert status == 400
    assert json.loads(payload) == {"ok": False, "error": "bad_request", "reason": "invalid_body"}
    assert b"secret-body-marker" not in payload
    assert "secret-body-marker" not in caplog.text
    assert "Traceback" not in caplog.text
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


def _listen(
    monkeypatch: pytest.MonkeyPatch,
    db: Path,
    *,
    request_line_s: str = "5",
    header_s: str = "5",
    body_s: str = "30",
    request_deadline_s: str = "20",
    body_deadline_s: str = "30",
) -> FirecrawlProxyServer:
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_CONNS", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_HEALTH_RESERVED_CONNS", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_REQUEST_LINE_TIMEOUT_S", request_line_s)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_HEADER_TIMEOUT_S", header_s)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_BODY_TIMEOUT_S", body_s)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_REQUEST_DEADLINE_S", request_deadline_s)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_BODY_DEADLINE_S", body_deadline_s)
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
        data = _read_http(sock)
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


def test_request_trickle_closes_at_the_absolute_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _listen(
        monkeypatch,
        tmp_path / "usage.sqlite",
        request_deadline_s="1",
        request_line_s="30",
        header_s="30",
    )
    sock = socket.create_connection(server.server_address, timeout=2)
    started = time.monotonic()
    data = b"still-open"
    try:
        sock.settimeout(1)
        while time.monotonic() - started < 4:
            try:
                sock.sendall(b"G")
            except OSError:
                break
            time.sleep(0.05)
        try:
            data = sock.recv(256)
        except OSError:
            data = b""
    finally:
        elapsed = time.monotonic() - started
        _stop(server, sock)
    assert elapsed < 8
    assert b"200" not in data
    assert data != b"still-open"


def test_body_trickle_closes_at_the_absolute_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _listen(
        monkeypatch,
        tmp_path / "usage.sqlite",
        body_deadline_s="1",
        body_s="30",
    )
    sock = socket.create_connection(server.server_address, timeout=2)
    head = (
        "POST /v2/search HTTP/1.1\r\n"
        "Host: 127.0.0.1\r\n"
        f"Authorization: Bearer {_TOKEN}\r\n"
        "Content-Length: 800\r\n"
        "\r\n"
    ).encode()
    started = time.monotonic()
    closed = False
    try:
        sock.settimeout(1)
        sock.sendall(head)
        while time.monotonic() - started < 4:
            try:
                sock.sendall(b"x")
            except OSError:
                closed = True
                break
            time.sleep(0.05)
    finally:
        elapsed = time.monotonic() - started
        _stop(server, sock)
    assert closed
    assert elapsed < 8


def test_health_slot_trickle_does_not_block_the_next_loopback_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _listen(
        monkeypatch,
        tmp_path / "usage.sqlite",
        request_deadline_s="1",
        request_line_s="30",
        header_s="30",
    )
    entered = threading.Event()
    release = threading.Event()

    def block_request(**_kwargs: object) -> tuple[int, dict[str, str], bytes]:
        entered.set()
        release.wait(5)
        return 200, {"Content-Type": "application/json"}, b'{"ok":true}'

    monkeypatch.setattr("jarvise.hermes.firecrawl_proxy.proxy_request", block_request)
    worker = socket.create_connection(server.server_address, timeout=2)
    holder: socket.socket | None = None
    data = b""
    try:
        worker.settimeout(2)
        worker.sendall(
            (
                "POST /v2/search HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n"
                f"Authorization: Bearer {_TOKEN}\r\n"
                "Content-Length: 18\r\n"
                "\r\n"
                '{"query":"hermes"}'
            ).encode()
        )
        assert entered.wait(2)
        holder = socket.create_connection(server.server_address, timeout=2)
        server.wait_inflight(2, 1)
        holder.settimeout(1)
        started = time.monotonic()
        while time.monotonic() - started < 4:
            try:
                holder.sendall(b"G")
            except OSError:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("health trickle stayed open")
        trickle_s = time.monotonic() - started
        for _ in range(20):
            probe = socket.create_connection(server.server_address, timeout=1)
            probe.settimeout(1)
            try:
                probe.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                data = _read_http(probe)
            except OSError:
                data = b""
            finally:
                probe.close()
            if b"200" in data:
                break
            time.sleep(0.05)
    finally:
        release.set()
        live = [worker]
        if holder is not None:
            live.append(holder)
        _stop(server, *live)
    assert trickle_s < 8
    assert b"200" in data
    assert b'"ok":true' in data


def test_non_loopback_cannot_take_the_health_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    server = _listen(monkeypatch, tmp_path / "usage.sqlite", request_deadline_s="1", request_line_s="1")
    held = socket.socket()
    outsider = socket.socket()
    mapped = socket.socket()
    left: socket.socket | None = None
    right: socket.socket | None = None
    probe = socket.socket()
    v6 = socket.socket()
    try:
        assert server._take(held, ("10.0.0.8", 40000))
        assert server._take(outsider, ("10.0.0.8", 40001)) is False
        assert server._take(mapped, ("::ffff:127.0.0.1", 1)) is False
        left, right = socket.socketpair()
        before = server.inflight
        server.process_request(right, ("10.0.0.8", 2))
        time.sleep(0.05)
        assert server.inflight == before
        assert server._take(probe, ("127.0.0.1", 9))
        assert server.health_only(probe)
        server._release(probe)
        assert server._take(v6, ("::1", 9, 0, 0))
        assert server.health_only(v6)
    finally:
        server._release(held)
        server._release(v6)
        for sock in (held, outsider, mapped, left, right, probe, v6):
            if sock is not None:
                sock.close()
        _stop(server)


def test_handler_turns_an_unexpected_body_error_into_bad_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _listen(monkeypatch, tmp_path / "usage.sqlite")

    def boom(**_kwargs: object) -> tuple[int, dict[str, str], bytes]:
        raise RuntimeError("secret-body-marker")

    monkeypatch.setattr("jarvise.hermes.firecrawl_proxy.proxy_request", boom)
    sock = socket.create_connection(server.server_address, timeout=2)
    try:
        sock.settimeout(2)
        sock.sendall(
            (
                "POST /v2/search HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n"
                f"Authorization: Bearer {_TOKEN}\r\n"
                "Content-Length: 18\r\n"
                "Connection: close\r\n"
                "\r\n"
                '{"query":"hermes"}'
            ).encode()
        )
        data = _read_http(sock)
    finally:
        _stop(server, sock)
    assert b"400" in data
    assert b"bad_request" in data
    assert b"secret-body-marker" not in data
    assert b"Traceback" not in data
    assert b"RuntimeError" not in data
