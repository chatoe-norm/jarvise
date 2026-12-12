"""Hermes Firecrawl proxy. Upstream is a mock transport; no live network."""

from __future__ import annotations

import json
import logging
import re
import socket
import sqlite3
import threading
import time
import tracemalloc
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from jarvise.hermes import firecrawl_policy as policy
from jarvise.hermes import firecrawl_proxy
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
    "JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS",
    "JARVISE_HERMES_FIRECRAWL_SETTLE_RETRY_MS",
    "JARVISE_HERMES_FIRECRAWL_SETTLE_PENDING_MAX",
    "JARVISE_HERMES_FIRECRAWL_SETTLE_RECONCILE_BATCH",
    "JARVISE_HERMES_FIRECRAWL_SETTLE_RECONCILE_BUDGET_MS",
)


@pytest.fixture(autouse=True)
def _clear_pending_reconcile():
    firecrawl_proxy._reset_pending_reconcile()
    yield
    firecrawl_proxy._reset_pending_reconcile()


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
    sleep: Callable[[float], None] | None = None,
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
        sleep=sleep,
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
    return [status for _rid, status, _credits in _reservation_rows(db)]


def _reservation_rows(db: Path) -> list[tuple[int, str, int]]:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT id, status, credits FROM reservations ORDER BY id").fetchall()
    finally:
        conn.close()
    return [(int(row[0]), str(row[1]), int(row[2])) for row in rows]


def _pending_amount(db: Path, reservation_id: int) -> int | None:
    entry = firecrawl_proxy._pending_reconcile[(firecrawl_proxy._db_key(db), reservation_id)]
    return entry.reported


class _LockedConnection:
    """Real sqlite connection whose billed updates can raise a lock error."""

    def __init__(
        self,
        inner: sqlite3.Connection,
        state: dict[str, int | None],
        *,
        settle_only: bool,
    ) -> None:
        self._inner = inner
        self._state = state
        self._settle_only = settle_only

    def execute(self, sql: str, parameters: object = ()) -> sqlite3.Cursor:
        text = sql if isinstance(sql, str) else ""
        left = self._state["left"]
        matched = "status = 'billed'" in text and (not self._settle_only or "credits" in text)
        if matched and left != 0:
            if left is not None:
                self._state["left"] = left - 1
            raise sqlite3.OperationalError("database is locked")
        return self._inner.execute(sql, parameters)

    def executescript(self, sql: str) -> sqlite3.Cursor:
        return self._inner.executescript(sql)

    def close(self) -> None:
        self._inner.close()


def _fail_billed_updates(
    monkeypatch: pytest.MonkeyPatch,
    *,
    times: int | None,
    settle_only: bool = True,
) -> dict[str, int | None]:
    """Raise ``database is locked`` on billed-status updates.

    ``times`` None fails every match. ``settle_only`` leaves finalize updates alone.
    """
    real = policy._connect
    state: dict[str, int | None] = {"left": times}

    def connect(path: Path, *, timeout_s: float | None = None) -> _LockedConnection:
        if timeout_s is None:
            inner = real(path)
        else:
            inner = real(path, timeout_s=timeout_s)
        return _LockedConnection(inner, state, settle_only=settle_only)

    monkeypatch.setattr(policy, "_connect", connect)
    return state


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


def _spy_finalize(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    seen = {"n": 0}
    real = firecrawl_proxy.finalize_reservation

    def spy(reservation_id: int, *, db_path: Path | None = None) -> bool:
        seen["n"] += 1
        return real(reservation_id, db_path=db_path)

    monkeypatch.setattr(firecrawl_proxy, "finalize_reservation", spy)
    return seen


def _usage_player(bodies: list[bytes]):
    sent = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        raw = bodies[sent["n"]]
        sent["n"] += 1
        return httpx.Response(200, content=raw)

    return handler


def test_transient_settle_retries_the_reported_amount(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    limits = load_proxy_limits()
    assert (
        limits.settle_attempts,
        limits.settle_retry_ms,
        limits.settle_pending_max,
        limits.settle_reconcile_batch,
        limits.settle_reconcile_budget_ms,
    ) == (3, 50, 256, 8, 200)
    state = _fail_billed_updates(monkeypatch, times=1)
    finalized = _spy_finalize(monkeypatch)
    slept: list[float] = []
    raw = b'{"creditsUsed":12,"data":"SECRET-USAGE-MARKER"}'
    client = _client(_usage_player([raw, raw]))
    delay = limits.settle_retry_ms / 1000
    with caplog.at_level(logging.DEBUG):
        status, payload = _post(client, sleep=slept.append)
    assert status == 200
    assert payload == raw
    assert _used(db) == 12
    assert _reservation_rows(db) == [(1, "billed", 12)]
    assert finalized["n"] == 0
    assert slept == [delay]
    assert firecrawl_proxy._pending_reconcile == {}
    assert "SECRET-USAGE-MARKER" not in caplog.text
    assert "Traceback" not in caplog.text

    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", "4")
    state["left"] = 1
    slept.clear()
    status, payload = _post(client, sleep=slept.append)
    assert status == 200
    assert payload == raw
    assert _used(db) == 16
    assert _reservation_rows(db) == [(1, "billed", 12), (2, "billed", 4)]
    assert finalized["n"] == 0
    assert slept == [delay]
    assert "SECRET-USAGE-MARKER" not in caplog.text


def test_persistent_settle_failure_stays_reserved_until_a_later_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    state = _fail_billed_updates(monkeypatch, times=None)
    finalized = _spy_finalize(monkeypatch)
    slept: list[float] = []
    first = b'{"creditsUsed":12,"data":"SECRET-USAGE-MARKER"}'
    second = b'{"creditsUsed":1,"data":[]}'
    client = _client(_usage_player([first, second]))
    delay = load_proxy_limits().settle_retry_ms / 1000
    with caplog.at_level(logging.DEBUG):
        status, payload = _post(client, sleep=slept.append)
    assert status == 200
    assert payload == first
    assert _reservation_rows(db) == [(1, "reserved", 1)]
    assert _used(db) == 1
    assert finalized["n"] == 0
    assert slept == [delay, delay]
    assert _pending_amount(db, 1) == 12
    assert "reason=settle_unresolved" in caplog.text
    assert "SECRET-USAGE-MARKER" not in caplog.text
    assert "Traceback" not in caplog.text
    assert "database is locked" not in caplog.text

    state["left"] = 0
    status, payload = _post(client, sleep=slept.append)
    assert status == 200
    assert payload == second
    assert _reservation_rows(db) == [(1, "billed", 12), (2, "billed", 1)]
    assert _used(db) == 13
    assert finalized["n"] == 0
    assert firecrawl_proxy._pending_reconcile == {}
    assert slept == [delay, delay]


def test_missing_usage_bills_the_reserved_amount_after_a_transient_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    _fail_billed_updates(monkeypatch, times=1)
    finalized = _spy_finalize(monkeypatch)
    slept: list[float] = []
    raw = b'{"data":[]}'
    delay = load_proxy_limits().settle_retry_ms / 1000
    with caplog.at_level(logging.DEBUG):
        status, payload = _post(_client(_usage_player([raw])), sleep=slept.append)
    assert status == 200
    assert payload == raw
    assert _reservation_rows(db) == [(1, "billed", 1)]
    assert _used(db) == 1
    assert finalized["n"] == 0
    assert slept == [delay]
    assert "reason=settle_unresolved" not in caplog.text
    assert "Traceback" not in caplog.text


def test_missing_usage_finalizes_when_settle_keeps_failing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    _fail_billed_updates(monkeypatch, times=None)
    finalized = _spy_finalize(monkeypatch)
    raw = b'{"ok":true}'
    with caplog.at_level(logging.DEBUG):
        status, payload = _post(_client(_usage_player([raw])), sleep=lambda _seconds: None)
    assert status == 200
    assert payload == raw
    assert _reservation_rows(db) == [(1, "billed", 1)]
    assert _used(db) == 1
    assert finalized["n"] == 1
    assert firecrawl_proxy._pending_reconcile == {}
    assert "reason=settle_unresolved" not in caplog.text


def test_missing_usage_logs_when_settle_and_finalize_both_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    _fail_billed_updates(monkeypatch, times=None, settle_only=False)
    finalized = _spy_finalize(monkeypatch)
    raw = b'{"ok":true}'
    with caplog.at_level(logging.DEBUG):
        status, payload = _post(_client(_usage_player([raw])), sleep=lambda _seconds: None)
    assert status == 200
    assert payload == raw
    assert _reservation_rows(db) == [(1, "reserved", 1)]
    assert _used(db) == 1
    assert finalized["n"] == 3
    assert _pending_amount(db, 1) is None
    assert "reason=settle_unresolved" in caplog.text
    assert "Traceback" not in caplog.text


def test_full_pending_map_refuses_before_upstream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "1000")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_PENDING_MAX", "2")
    state = _fail_billed_updates(monkeypatch, times=None)
    finalized = _spy_finalize(monkeypatch)
    bodies = [
        b'{"creditsUsed":12,"data":[]}',
        b'{"creditsUsed":13,"data":[]}',
        b'{"creditsUsed":2,"data":[]}',
    ]
    seen = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        raw = bodies[seen["n"]]
        seen["n"] += 1
        return httpx.Response(200, content=raw)

    client = _client(handler)
    with caplog.at_level(logging.DEBUG):
        for raw in bodies[:2]:
            status, payload = _post(client, sleep=lambda _seconds: None)
            assert status == 200
            assert payload == raw
        assert seen["n"] == 2
        status, payload = _post(client, sleep=lambda _seconds: None)
    assert status == 503
    assert json.loads(payload) == {"ok": False, "error": "settle_backlog_full"}
    assert seen["n"] == 2
    rows = _reservation_rows(db)
    assert [row[1:] for row in rows] == [("reserved", 1), ("reserved", 1)]
    assert _pending_amount(db, rows[0][0]) == 12
    assert _pending_amount(db, rows[1][0]) == 13
    assert len(firecrawl_proxy._pending_reconcile) == 2
    assert caplog.text.count("reason=settle_unresolved") == 2
    assert "reason=settle_pending_full" not in caplog.text
    assert "creditsUsed" not in caplog.text
    assert "Traceback" not in caplog.text
    assert finalized["n"] == 0

    state["left"] = 0
    status, payload = _post(client, sleep=lambda _seconds: None)
    assert status == 200
    assert payload == bodies[2]
    assert seen["n"] == 3
    rows = _reservation_rows(db)
    assert [row[1:] for row in rows] == [("billed", 12), ("billed", 13), ("billed", 2)]
    assert _used(db) == 27
    assert firecrawl_proxy._pending_reconcile == {}
    assert finalized["n"] == 0


def test_oversized_usage_numbers_clamp_to_max_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "1000")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", "9")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_RESPONSE_BYTES", "100000")
    huge = (
        b"9" * 5000,
        b"1e999",
        b"1E+400",
        b"9" * 4300,
        b"9" * 4301,
        b"9" * 4299,
    )
    bodies: list[bytes] = []
    for token in huge:
        bodies.append(b'{"creditsUsed":' + token + b',"data":[]}')
        bodies.append(b'{"data":{"creditsUsed":' + token + b"}}")
    bodies.append(b'{"creditsUsed":50,"data":[]}')
    bodies.append(b'{"data":{"creditsUsed":50}}')
    bodies.append(b'{"creditsUsed":5,"data":[]}')
    bodies.append(b'{"data":{"creditsUsed":5}}')
    expected = [9] * (len(huge) * 2 + 2) + [5, 5]
    client = _client(_usage_player(bodies))
    with caplog.at_level(logging.DEBUG):
        for raw, billed in zip(bodies, expected, strict=True):
            before = _used(db)
            status, payload = _post(client)
            assert status == 200
            assert payload == raw
            assert _used(db) - before == billed
    assert _statuses(db) == ["billed"] * len(bodies)
    assert "Traceback" not in caplog.text
    assert "9" * 20 not in caplog.text


def test_invalid_usage_tokens_keep_the_reserved_credit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    quiet = (
        b'{"creditsUsed":-1e999,"data":[]}',
        b'{"data":{"creditsUsed":-1e999}}',
        b'{"creditsUsed":true,"data":[]}',
        b'{"creditsUsed":false,"data":[]}',
        b'{"data":{"creditsUsed":true}}',
    )
    loud = (
        b'{"creditsUsed":NaN,"data":[]}',
        b'{"creditsUsed":Infinity,"data":[]}',
        b'{"creditsUsed":-Infinity,"data":[]}',
        b'{"data":{"creditsUsed":NaN}}',
    )
    bodies = [*quiet, *loud]
    client = _client(_usage_player(list(bodies)))
    request = b'{"url":"https://example.com"}'
    with caplog.at_level(logging.DEBUG):
        for raw in bodies:
            before = _used(db)
            status, payload = _post(client, path="/v2/scrape", body=request)
            assert status == 200
            assert payload == raw
            assert _used(db) - before == 2
    assert _reservation_rows(db) == [(index, "billed", 2) for index in range(1, len(bodies) + 1)]
    assert caplog.text.count("reason=usage_unreadable") == len(loud)
    assert "NaN" not in caplog.text
    assert "Infinity" not in caplog.text
    assert "-1e999" not in caplog.text
    assert "Traceback" not in caplog.text


def test_malformed_skipped_json_keeps_the_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    malformed = (
        b'{"creditsUsed":0,"data":[BROKEN]}',
        b'{"creditsUsed":0,"data":[}}',
        b'{"creditsUsed":0,"data":[1',
        b'{"creditsUsed":0,"data":[]}{"z":1}',
        b'{"creditsUsed":0,"data":[1,]}',
        b'{"creditsUsed":0,"data":{"a":1,}}',
        b'{"creditsUsed":0,"data":[1 2]}',
        b'{"creditsUsed":0,"data":[,1]}',
        b'{"creditsUsed":0,"data":[}',
        b'{"creditsUsed":0,"data":{]}',
        b'{"creditsUsed":0,"data":["a\x01b"]}',
        '{"creditsUsed":0,"data":[\u0661]}'.encode(),
        '{"creditsUsed":0,"data":{"x":1e\u00b2}}'.encode(),
        '{"creditsUsed":0,"data":[true\u0661]}'.encode(),
        b'{"creditsUsed":0,"data":[01]}',
        b'{"creditsUsed":0,"data":[1.]}',
        b'{"creditsUsed":0,"data":[.5]}',
        b'{"creditsUsed":0,"data":[1e]}',
        b'{"creditsUsed":0,"data":[1e+]}',
        b'{"creditsUsed":0,"data":[-]}',
        b'{"creditsUsed":0,"data":[+1]}',
        b'{"creditsUsed":01,"data":[]}',
        b'{"creditsUsed":1.,"data":[]}',
        b'{"creditsUsed":.5,"data":[]}',
        b'{"creditsUsed":1e,"data":[]}',
        b'{"creditsUsed":1e+,"data":[]}',
        b'{"creditsUsed":-,"data":[]}',
        b'{"creditsUsed":+1,"data":[]}',
    )
    zeros = (
        b'{"creditsUsed":0,"data":[]}',
        b'{"creditsUsed":0,"data":[0,10,1.5,1e2,0.0]}',
        b'{"creditsUsed":0,"data":{"x":1e2}}',
        b'{"creditsUsed":0,"data":["\\u0661"]}',
    )
    nested = b'{"creditsUsed":5,"data":{"a":[1,{"b":"x"}],"c":null}}'
    escapes = b'{"creditsUsed":5,"data":[{"b":"x\\u0041","n":1.25e2,"s":"a\\"b"},true,null,-3]}'
    escaped_credit = b'{"\\u0063reditsUsed":6,"data":[]}'
    long_key = b'{"creditsUsed":3,"' + (b"a" * 80) + b'":[1,2]}'
    billed = (nested, escapes, escaped_credit, long_key, b'{"creditsUsed":4,"data":[true,false,null]}')
    billed_amounts = (5, 5, 6, 3, 4)
    bodies = [*malformed, *zeros, *billed]
    client = _client(_usage_player(list(bodies)))
    with caplog.at_level(logging.DEBUG):
        for raw in malformed:
            before = _used(db)
            status, payload = _post(client)
            assert status == 200, raw
            assert payload == raw
            assert _used(db) - before == 1
        assert caplog.text.count("reason=usage_unreadable") == len(malformed)
        for raw in zeros:
            before = _used(db)
            status, payload = _post(client)
            assert status == 200, raw
            assert payload == raw
            assert _used(db) - before == 0
        for raw, amount in zip(billed, billed_amounts, strict=True):
            before = _used(db)
            status, payload = _post(client)
            assert status == 200, raw
            assert payload == raw
            assert _used(db) - before == amount
    assert caplog.text.count("reason=usage_unreadable") == len(malformed)
    rows = _reservation_rows(db)
    offset = len(malformed)
    assert [row[1:] for row in rows[:offset]] == [("billed", 1)] * offset
    assert [row[1:] for row in rows[offset : offset + len(zeros)]] == [("billed", 0)] * len(zeros)
    assert [row[2] for row in rows[-len(billed) :]] == list(billed_amounts)
    assert "BROKEN" not in caplog.text
    assert "Traceback" not in caplog.text


def test_oversized_success_retries_the_reserved_amount_after_storage_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_RESPONSE_BYTES", "32")
    state = _fail_billed_updates(monkeypatch, times=None, settle_only=False)
    finalized = _spy_finalize(monkeypatch)
    big = b'{"creditsUsed":99,"data":"OVERSIZE-MARKER-VALUE"}'
    small = b'{"creditsUsed":4,"data":[]}'
    assert len(big) > 32
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=big if calls["n"] == 1 else small)

    with caplog.at_level(logging.DEBUG):
        status, payload = _post(_client(handler), sleep=lambda _seconds: None)
    assert status == 502
    assert json.loads(payload) == {"ok": False, "error": "response_too_large"}
    assert calls["n"] == 1
    assert _reservation_rows(db) == [(1, "reserved", 1)]
    assert _used(db) == 1
    assert _pending_amount(db, 1) is None
    assert finalized["n"] == 3
    assert "reason=settle_unresolved" in caplog.text
    assert "OVERSIZE-MARKER-VALUE" not in caplog.text
    assert "Traceback" not in caplog.text

    state["left"] = 0
    status, payload = _post(_client(handler), sleep=lambda _seconds: None)
    assert status == 200
    assert payload == small
    assert _reservation_rows(db) == [(1, "billed", 1), (2, "billed", 4)]
    assert _used(db) == 5
    assert firecrawl_proxy._pending_reconcile == {}
    assert finalized["n"] == 3


def test_pending_map_keeps_the_same_reservation_id_on_two_databases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_a = tmp_path / "a.sqlite"
    db_b = tmp_path / "b.sqlite"
    _env(monkeypatch, db_a)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS", "1")
    state = _fail_billed_updates(monkeypatch, times=None)
    bodies = [
        b'{"creditsUsed":12,"data":[]}',
        b'{"creditsUsed":15,"data":[]}',
        b'{"creditsUsed":1,"data":[]}',
    ]
    seen = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        raw = bodies[seen["n"]]
        seen["n"] += 1
        return httpx.Response(200, content=raw)

    client = _client(handler)
    assert _post(client, sleep=lambda _seconds: None)[0] == 200
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(db_b))
    assert _post(client, sleep=lambda _seconds: None)[0] == 200
    assert _reservation_rows(db_a) == [(1, "reserved", 1)]
    assert _reservation_rows(db_b) == [(1, "reserved", 1)]
    assert _pending_amount(db_a, 1) == 12
    assert _pending_amount(db_b, 1) == 15
    assert len(firecrawl_proxy._pending_reconcile) == 2
    # Admission is capped. Enqueue itself still keeps every reported amount.
    firecrawl_proxy._remember_pending(2, 99, db_a, reserved_credits=1, month_key="2026-01")
    assert len(firecrawl_proxy._pending_reconcile) == 3
    assert _pending_amount(db_a, 1) == 12
    assert _pending_amount(db_b, 1) == 15
    firecrawl_proxy._forget_pending(2, db_a)

    state["left"] = 0
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(db_a))
    status, payload = _post(client, sleep=lambda _seconds: None)
    assert status == 200
    assert payload == bodies[2]
    assert seen["n"] == 3
    assert _reservation_rows(db_a) == [(1, "billed", 12), (2, "billed", 1)]
    assert _reservation_rows(db_b) == [(1, "reserved", 1)]
    assert _pending_amount(db_b, 1) == 15
    assert (firecrawl_proxy._db_key(db_a), 1) not in firecrawl_proxy._pending_reconcile


def test_usage_numbers_ceil_under_the_cap_and_keep_explicit_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    cap = 2_000_000_000_000
    exact = 1_099_511_627_776
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "9000000000000")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE", "5")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", str(cap))
    cases = (
        (b'{"creditsUsed":1e-999,"data":[]}', 1),
        (b'{"data":{"creditsUsed":1e-999}}', 1),
        (b'{"creditsUsed":0,"data":[]}', 0),
        (b'{"creditsUsed":0.0,"data":[]}', 0),
        (b'{"creditsUsed":0e5,"data":[]}', 0),
        (b'{"data":{"creditsUsed":0.0}}', 0),
        (b'{"creditsUsed":1.2,"data":[]}', 2),
        (b'{"creditsUsed":-0.1,"data":[]}', 5),
        (b'{"creditsUsed":1099511627776,"data":[]}', exact),
        (b'{"data":{"creditsUsed":1099511627776}}', exact),
        (b'{"creditsUsed":2000000000001,"data":[]}', cap),
    )
    client = _client(_usage_player([raw for raw, _amount in cases]))
    request = b'{"url":"https://example.com"}'
    with caplog.at_level(logging.DEBUG):
        for raw, amount in cases:
            before = _used(db)
            status, payload = _post(client, path="/v2/scrape", body=request)
            assert status == 200, raw
            assert payload == raw
            assert _used(db) - before == amount
            assert _reservation_rows(db)[-1][1:] == ("billed", amount)
    assert _reservation_rows(db)[8][2] == exact
    assert _reservation_rows(db)[8][2] != cap
    assert "Traceback" not in caplog.text


def test_full_backlog_reconcile_is_one_batch_and_does_not_sleep(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    # Each unsettled report of 12 owes 11 above its reserved credit. The cap
    # has to cover ten of those or admission stops before the backlog does.
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "200")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS", "1")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_PENDING_MAX", "10")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_RECONCILE_BATCH", "4")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_RECONCILE_BUDGET_MS", "5000")
    _fail_billed_updates(monkeypatch, times=None)
    seen = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        seen["n"] += 1
        return httpx.Response(200, content=b'{"creditsUsed":12,"data":[]}')

    client = _client(handler)
    for _ in range(10):
        status, _payload = _post(client, sleep=lambda _seconds: None)
        assert status == 200
    assert seen["n"] == 10
    assert firecrawl_proxy._pending_count(db) == 10

    real = firecrawl_proxy.settle_reservation_outcome
    calls = {"n": 0}

    def wrapped(
        reservation_id: int,
        *,
        reported: int | None,
        max_reported: int,
        db_path: Path | None = None,
        lock_wait_s: float | None = None,
    ) -> policy.SettleOutcome:
        calls["n"] += 1
        return real(
            reservation_id,
            reported=reported,
            max_reported=max_reported,
            db_path=db_path,
            lock_wait_s=lock_wait_s,
        )

    monkeypatch.setattr(firecrawl_proxy, "settle_reservation_outcome", wrapped)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS", "3")
    slept: list[float] = []
    status, payload = _post(client, sleep=slept.append)
    assert status == 503
    assert json.loads(payload) == {"ok": False, "error": "settle_backlog_full"}
    assert seen["n"] == 10
    assert calls["n"] == 4
    assert slept == []
    assert firecrawl_proxy._pending_count(db) == 10
    assert len(_reservation_rows(db)) == 10


def test_reconcile_pass_stops_at_the_time_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_RECONCILE_BATCH", "8")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_RECONCILE_BUDGET_MS", "15")
    limits = load_proxy_limits()
    assert (limits.settle_reconcile_batch, limits.settle_reconcile_budget_ms) == (8, 15)
    for reservation_id in range(1, 6):
        firecrawl_proxy._remember_pending(
            reservation_id,
            10 + reservation_id,
            db,
            reserved_credits=1,
            month_key="2026-01",
        )
    calls = {"n": 0}

    def settle(
        _reservation_id: int,
        *,
        reported: int | None,
        max_reported: int,
        db_path: Path | None = None,
        lock_wait_s: float | None = None,
    ) -> policy.SettleOutcome:
        del reported, max_reported, db_path, lock_wait_s
        calls["n"] += 1
        return policy.SettleOutcome.FAILED

    monkeypatch.setattr(firecrawl_proxy, "settle_reservation_outcome", settle)
    # Read 1 arms the deadline. Read 2 starts the one attempt. The recompute
    # inside that attempt, and the next loop sample, are past the deadline.
    reads = {"n": 0}

    def clock() -> float:
        reads["n"] += 1
        return 0.0 if reads["n"] <= 2 else 5.0

    firecrawl_proxy._retry_pending_settlements(
        db_path=db,
        max_reported=100,
        batch=limits.settle_reconcile_batch,
        budget_ms=limits.settle_reconcile_budget_ms,
        clock=clock,
    )
    assert calls["n"] == 1
    assert firecrawl_proxy._pending_count(db) == 5


def test_reconcile_skips_when_that_database_lock_is_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_a = tmp_path / "a.sqlite"
    db_b = tmp_path / "b.sqlite"
    firecrawl_proxy._remember_pending(1, 12, db_a, reserved_credits=1, month_key="2026-01")
    firecrawl_proxy._remember_pending(1, 15, db_b, reserved_credits=1, month_key="2026-01")
    calls = {"n": 0, "paths": []}

    def settle(
        _reservation_id: int,
        *,
        reported: int | None,
        max_reported: int,
        db_path: Path | None = None,
        lock_wait_s: float | None = None,
    ) -> policy.SettleOutcome:
        del reported, max_reported, lock_wait_s
        calls["n"] += 1
        calls["paths"].append(db_path)
        return policy.SettleOutcome.NOT_RESERVED

    monkeypatch.setattr(firecrawl_proxy, "settle_reservation_outcome", settle)
    lock = firecrawl_proxy._reconcile_lock(firecrawl_proxy._db_key(db_a))
    assert lock.acquire(blocking=False)
    try:
        firecrawl_proxy._retry_pending_settlements(db_path=db_a, max_reported=100, batch=8, budget_ms=200)
        assert calls["n"] == 0
        assert _pending_amount(db_a, 1) == 12
        firecrawl_proxy._retry_pending_settlements(db_path=db_b, max_reported=100, batch=8, budget_ms=200)
        assert calls["n"] == 1
        assert calls["paths"] == [db_b]
        assert (firecrawl_proxy._db_key(db_b), 1) not in firecrawl_proxy._pending_reconcile
        assert _pending_amount(db_a, 1) == 12
    finally:
        lock.release()


def test_deep_valid_usage_scan_allocation_stays_small() -> None:
    """A ~2 MB nested body must not allocate a Python object per level.

    The body is scanned as UTF-8 bytes, not decoded to ``str``. Closers and
    phases are two bytearrays, a little over one byte per level plus allocator
    slack. 8 MiB above the body covers a mistaken full copy and those stacks.
    A tuple per level on this shape was about 26 MiB and would miss the bound.
    """
    prefix = b'{"creditsUsed":20,"data":'
    opener = b'{"k":'
    inner = b"1"
    closer = b"}"
    suffix = b"}"
    target = 1_995_029
    depth = (target - len(prefix) - len(inner) - len(suffix)) // (len(opener) + len(closer))
    body = prefix + (opener * depth) + inner + (closer * depth) + suffix
    assert depth > 300_000
    assert 1_900_000 <= len(body) <= target
    tracemalloc.start()
    try:
        reported = firecrawl_proxy._reported_credits(body, max_reported=1_000_000)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert reported == 20
    assert peak < len(body) + 8 * 1024 * 1024


def test_pending_increase_blocks_a_parallel_request_until_it_is_settled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A paused reconcile must still reserve the unpaid increase.

    Holding this database's reconcile lock is the skip a parallel request
    takes when another pass already owns the lock. Cap 10, one reserved
    credit, and a pending report of 10 leave no room for another credit.
    """
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "10")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS", "1")
    state = _fail_billed_updates(monkeypatch, times=None)
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=b'{"creditsUsed":10,"data":[]}')

    client = _client(handler)
    status, payload = _post(client, sleep=lambda _seconds: None)
    assert status == 200
    assert payload == b'{"creditsUsed":10,"data":[]}'
    assert calls["n"] == 1
    assert _reservation_rows(db) == [(1, "reserved", 1)]
    assert _used(db) == 1
    assert _pending_amount(db, 1) == 10

    lock = firecrawl_proxy._reconcile_lock(firecrawl_proxy._db_key(db))
    assert lock.acquire(blocking=False)
    try:
        status, payload = _post(client, sleep=lambda _seconds: None)
        assert status == 402
        assert json.loads(payload) == {"ok": False, "error": "credit_cap", "reason": "monthly_cap"}
        assert calls["n"] == 1
        assert _reservation_rows(db) == [(1, "reserved", 1)]
        assert _used(db) == 1
    finally:
        lock.release()

    state["left"] = 0
    firecrawl_proxy._retry_pending_settlements(db_path=db, max_reported=1_000_000, batch=8, budget_ms=2000)
    assert _reservation_rows(db) == [(1, "billed", 10)]
    assert _used(db) == 10
    assert firecrawl_proxy._pending_count(db) == 0


def test_pending_increase_under_the_cap_still_admits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Owed 8 plus usage 1 is under cap 10, so one more credit is admitted.

    Counting the whole pending report (9) on top of the reserved credit would
    refuse this request. A pending bill from another month must not count.
    """
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "10")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS", "1")
    state = _fail_billed_updates(monkeypatch, times=None)
    calls = {"n": 0}
    bodies = (b'{"creditsUsed":9,"data":[]}', b'{"creditsUsed":1,"data":[]}')

    def handler(_request: httpx.Request) -> httpx.Response:
        raw = bodies[calls["n"]]
        calls["n"] += 1
        return httpx.Response(200, content=raw)

    client = _client(handler)
    status, payload = _post(client, sleep=lambda _seconds: None)
    assert status == 200
    assert payload == bodies[0]
    assert _used(db) == 1
    assert _pending_amount(db, 1) == 9
    state["left"] = 0

    lock = firecrawl_proxy._reconcile_lock(firecrawl_proxy._db_key(db))
    assert lock.acquire(blocking=False)
    try:
        firecrawl_proxy._remember_pending(99, 100, db, reserved_credits=1, month_key="1999-01")
        status, payload = _post(client, sleep=lambda _seconds: None)
        assert status == 200
        assert payload == bodies[1]
        assert calls["n"] == 2
        assert _reservation_rows(db) == [(1, "reserved", 1), (2, "billed", 1)]
        assert _used(db) == 2
        assert _pending_amount(db, 1) == 9
        assert _pending_amount(db, 99) == 100
    finally:
        lock.release()


def test_reconcile_rotates_a_stuck_head_and_settles_later_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Batch 2 must reach row 3 within ceil(3/2) passes while rows 1 and 2 fail."""
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    reports = (10, 11, 12)
    for reported in reports:
        reserved = policy.reserve_usage(None, credits=1, db_path=db, now_ms=_NOW)
        assert reserved["ok"] is True
        firecrawl_proxy._remember_pending(
            int(reserved["reservation_id"]),
            reported,
            db,
            reserved_credits=1,
            month_key=str(reserved["month"]),
        )
    assert _reservation_rows(db) == [(1, "reserved", 1), (2, "reserved", 1), (3, "reserved", 1)]
    real = firecrawl_proxy.settle_reservation_outcome
    attempted: list[int] = []

    def settle(
        reservation_id: int,
        *,
        reported: int | None,
        max_reported: int,
        db_path: Path | None = None,
        lock_wait_s: float | None = None,
    ) -> policy.SettleOutcome:
        attempted.append(reservation_id)
        if reservation_id == 1:
            raise sqlite3.OperationalError("database is locked")
        if reservation_id == 2:
            return policy.SettleOutcome.FAILED
        return real(
            reservation_id,
            reported=reported,
            max_reported=max_reported,
            db_path=db_path,
            lock_wait_s=lock_wait_s,
        )

    monkeypatch.setattr(firecrawl_proxy, "settle_reservation_outcome", settle)
    kwargs = {"db_path": db, "max_reported": 100, "batch": 2, "budget_ms": 5000}
    firecrawl_proxy._retry_pending_settlements(**kwargs)
    wanted = firecrawl_proxy._db_key(db)
    order = [
        reservation_id for (stored, reservation_id) in firecrawl_proxy._pending_reconcile if stored == wanted
    ]
    assert order == [3, 1, 2]
    assert _reservation_rows(db) == [(1, "reserved", 1), (2, "reserved", 1), (3, "reserved", 1)]

    firecrawl_proxy._retry_pending_settlements(**kwargs)
    assert attempted == [1, 2, 3, 1]
    assert _reservation_rows(db) == [(1, "reserved", 1), (2, "reserved", 1), (3, "billed", 12)]
    assert _used(db) == 14
    order = [
        reservation_id for (stored, reservation_id) in firecrawl_proxy._pending_reconcile if stored == wanted
    ]
    assert order == [2, 1]
    assert 3 not in order


def test_reconcile_lock_wait_stays_inside_the_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A held database lock must not burn the configured 5s timeout."""
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S", "5")
    reserved = policy.reserve_usage(None, credits=1, db_path=db, now_ms=_NOW)
    assert reserved["ok"] is True
    reservation_id = int(reserved["reservation_id"])
    firecrawl_proxy._remember_pending(
        reservation_id,
        10,
        db,
        reserved_credits=1,
        month_key=str(reserved["month"]),
    )
    holder = sqlite3.connect(db, timeout=5, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    budget_ms = 50
    try:
        started = time.monotonic()
        firecrawl_proxy._retry_pending_settlements(
            db_path=db,
            max_reported=100,
            batch=8,
            budget_ms=budget_ms,
        )
        elapsed = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert elapsed < (budget_ms / 1000) * 10, elapsed
    assert _reservation_rows(db) == [(reservation_id, "reserved", 1)]
    assert _pending_amount(db, reservation_id) == 10
    assert _used(db) == 1
    conn = policy._connect(db)
    try:
        timeout_row = conn.execute("PRAGMA busy_timeout").fetchone()
    finally:
        conn.close()
    assert timeout_row is not None
    assert int(timeout_row[0]) == 5000
    firecrawl_proxy._retry_pending_settlements(db_path=db, max_reported=100, batch=8, budget_ms=2000)
    assert _reservation_rows(db) == [(reservation_id, "billed", 10)]
    assert _used(db) == 10
    assert firecrawl_proxy._pending_count(db) == 0


def test_extreme_exponents_bill_one_zero_or_the_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    cap = 7
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "10000")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", str(cap))
    tiny = b"1e-999999999999999999999"
    zero = b"0e999999999999999999999"
    huge = b"1e999999999999999999999"
    cases = []
    for token, amount in ((tiny, 1), (zero, 0), (huge, cap)):
        cases.append((b'{"creditsUsed":' + token + b',"data":[]}', amount))
        cases.append((b'{"data":{"creditsUsed":' + token + b"}}", amount))
    client = _client(_usage_player([raw for raw, _amount in cases]))
    with caplog.at_level(logging.DEBUG):
        for raw, amount in cases:
            before = _used(db)
            status, payload = _post(client)
            assert status == 200, raw
            assert payload == raw
            assert _used(db) - before == amount
            assert _reservation_rows(db)[-1][1:] == ("billed", amount)
    assert [row[2] for row in _reservation_rows(db)] == [1, 1, 0, 0, cap, cap]
    assert b"999999999999999999999".decode() not in caplog.text
    assert "Traceback" not in caplog.text


def test_backoff_registers_owed_credits_before_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A known charge is owed while settlement sleeps between attempts.

    Cap 10, one reserved credit, reported 10. The first write fails and the
    retry sleeps. A second request during that sleep must be refused before
    upstream. After the write recovers, the month is 10 and nothing is pending.
    """
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "10")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS", "3")
    state = _fail_billed_updates(monkeypatch, times=None)
    calls = {"n": 0}
    raw = b'{"creditsUsed":10,"data":[]}'

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=raw)

    client = _client(handler)
    in_backoff = threading.Event()
    release = threading.Event()
    outcome: list[tuple[int, bytes]] = []
    errors: list[BaseException] = []

    def sleeper(_seconds: float) -> None:
        in_backoff.set()
        assert release.wait(timeout=5)

    def first() -> None:
        try:
            outcome.append(_post(client, sleep=sleeper))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=first)
    worker.start()
    try:
        assert in_backoff.wait(timeout=5)
        assert _pending_amount(db, 1) == 10
        assert _reservation_rows(db) == [(1, "reserved", 1)]
        assert _used(db) == 1
        status, payload = _post(client, sleep=lambda _seconds: None)
        assert status == 402
        assert json.loads(payload) == {"ok": False, "error": "credit_cap", "reason": "monthly_cap"}
        assert calls["n"] == 1
        assert _reservation_rows(db) == [(1, "reserved", 1)]
        assert _used(db) == 1
        state["left"] = 0
        release.set()
        worker.join(timeout=5)
    finally:
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert errors == []
    assert outcome[0] == (200, raw)
    assert _reservation_rows(db) == [(1, "billed", 10)]
    assert _used(db) == 10
    assert firecrawl_proxy._pending_reconcile == {}

    control = tmp_path / "control.sqlite"
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(control))
    billed = b'{"creditsUsed":4,"data":[]}'

    def control_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=billed)

    status, payload = _post(_client(control_handler))
    assert status == 200
    assert payload == billed
    assert _reservation_rows(control) == [(1, "billed", 4)]
    assert _used(control) == 4
    assert firecrawl_proxy._pending_count(control) == 0


def test_reconcile_pending_lock_wait_stays_inside_the_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Time waiting on the shared pending lock counts against the budget."""
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    firecrawl_proxy._remember_pending(1, 10, db, reserved_credits=1, month_key="2026-01")
    calls = {"n": 0}

    def settle(
        _reservation_id: int,
        *,
        reported: int | None,
        max_reported: int,
        db_path: Path | None = None,
        lock_wait_s: float | None = None,
    ) -> policy.SettleOutcome:
        del reported, max_reported, db_path, lock_wait_s
        calls["n"] += 1
        return policy.SettleOutcome.FAILED

    monkeypatch.setattr(firecrawl_proxy, "settle_reservation_outcome", settle)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        firecrawl_proxy._pending_lock.acquire()
        held.set()
        release.wait(timeout=2)
        firecrawl_proxy._pending_lock.release()

    worker = threading.Thread(target=hold)
    worker.start()
    assert held.wait(timeout=2)
    budget_ms = 40
    try:
        started = time.monotonic()
        firecrawl_proxy._retry_pending_settlements(
            db_path=db,
            max_reported=100,
            batch=8,
            budget_ms=budget_ms,
        )
        elapsed = time.monotonic() - started
        assert elapsed < (budget_ms / 1000) * 8, elapsed
        assert calls["n"] == 0
        assert _pending_amount(db, 1) == 10

        started = time.monotonic()
        result = firecrawl_proxy._settle_locked(
            1,
            reported=10,
            max_reported=100,
            db_path=db,
            lock_timeout_s=budget_ms / 1000,
            budget_deadline=time.monotonic() + (budget_ms / 1000),
        )
        elapsed = time.monotonic() - started
        assert result is None
        assert elapsed < (budget_ms / 1000) * 8, elapsed
        assert calls["n"] == 0
        assert _pending_amount(db, 1) == 10
    finally:
        release.set()
        worker.join(timeout=3)
    assert not worker.is_alive()


def test_mixed_unicode_usage_scan_allocation_stays_small() -> None:
    """Astral text plus a long usage token must not copy the body or the token.

    One astral character makes a decoded ``str`` use 4 bytes per code point, so
    this ~2 MB body would become several megabytes before scanning. Copying the
    fractional token would add another megabyte. The scanner walks the original
    bytes and keeps at most 24 significant digits, so the scan's own peak stays
    under 256 KiB: room for the compact stack and a short key, and below either
    of those copies. ``1.25`` with a long fraction and an exponent of ``+1`` is
    12.5, which rounds up to 13.
    """
    frac = b"0" * 600_000
    exp = b"0" * 400_000
    token = b"1.25" + frac + b"e+" + exp + b"1"
    assert len(token) > 256 * 1024
    emoji = "😀".encode()
    prefix = b'{"creditsUsed":' + token + b',"data":"'
    suffix = b'"}'
    target = 2_000_000
    filler = target - len(prefix) - len(suffix)
    assert filler > len(emoji)
    note = emoji * (filler // len(emoji)) + b" " * (filler % len(emoji))
    body = prefix + note + suffix
    assert len(body) == target
    assert emoji in note
    tracemalloc.start()
    try:
        reported = firecrawl_proxy._reported_credits(body, max_reported=1_000_000)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert reported == 13
    assert peak < 256 * 1024


def test_max_reported_past_sqlite_integer_blocks_before_upstream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", str(2**63))
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=b'{"creditsUsed":5,"data":[]}')

    status, body = _post(_client(handler))
    assert status == 403
    assert json.loads(body) == {"ok": False, "error": "settings_blocked", "reason": "integer_range"}
    assert calls["n"] == 0
    assert not db.exists()

    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", str(2**63 - 1))
    status, payload = _post(_client(handler))
    assert status == 200
    assert payload == b'{"creditsUsed":5,"data":[]}'
    assert calls["n"] == 1
    assert _reservation_rows(db) == [(1, "billed", 5)]
    assert _used(db) == 5
    assert firecrawl_proxy._pending_reconcile == {}


def test_sqlite_contention_shares_one_admission_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Three admissions behind one writer finish within one SQLite timeout.

    The pending-lock wait and the SQLite wait share that budget. Serialized
    timeouts would take about three seconds; the bound is under two. An
    uncontended request with the same one-second timeout still reserves, calls
    upstream, and bills.
    """
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    timeout_s = 1
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S", str(timeout_s))
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    raw = b'{"creditsUsed":1,"data":[]}'
    calls = {"n": 0}
    gate = threading.Lock()

    def handler(_request: httpx.Request) -> httpx.Response:
        with gate:
            calls["n"] += 1
        return httpx.Response(200, content=raw)

    client = _client(handler)
    status, payload = _post(client)
    assert status == 200
    assert payload == raw
    assert calls["n"] == 1
    assert _reservation_rows(db) == [(1, "billed", 1)]
    assert _used(db) == 1
    assert firecrawl_proxy._pending_reconcile == {}

    holder = sqlite3.connect(db, timeout=5, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    barrier = threading.Barrier(3)
    results: list[tuple[float, tuple[int, bytes]]] = []
    errors: list[BaseException] = []

    def one() -> None:
        try:
            barrier.wait(timeout=5)
            started = time.monotonic()
            result = _post(client, sleep=lambda _seconds: None)
            results.append((time.monotonic() - started, result))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=one) for _ in range(3)]
    wall = time.monotonic()
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
        elapsed = time.monotonic() - wall
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert errors == []
    assert not any(thread.is_alive() for thread in threads)
    assert len(results) == 3
    assert elapsed < timeout_s * 2, elapsed
    for duration, (status, body) in results:
        assert duration < timeout_s * 2, duration
        assert status == 503
        parsed = json.loads(body)
        if parsed["error"] == "settle_busy":
            assert parsed == {"ok": False, "error": "settle_busy"}
        else:
            assert parsed == {"ok": False, "error": "credit_cap", "reason": "write_failed"}
    assert calls["n"] == 1
    assert _reservation_rows(db) == [(1, "billed", 1)]
    assert _used(db) == 1
    assert firecrawl_proxy._pending_count(db) == 0

    status, payload = _post(client)
    assert status == 200
    assert payload == raw
    assert calls["n"] == 2
    assert _reservation_rows(db) == [(1, "billed", 1), (2, "billed", 1)]
    assert _used(db) == 2


def test_captured_bill_is_not_lowered_when_the_cap_drops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A charge captured at cap 20 is still 20 after the cap becomes 1.

    Monthly cap 20, one reserved credit, and a stored bill of 20 leave no room
    for another credit. Using the later cap of 1 would owe nothing and admit
    it. Reconcile is then invoked with that lowered cap and still bills 20.
    """
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "20")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", "20")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS", "1")
    state = _fail_billed_updates(monkeypatch, times=None)
    raw = b'{"creditsUsed":20,"data":[]}'
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=raw)

    client = _client(handler)
    status, payload = _post(client, sleep=lambda _seconds: None)
    assert status == 200
    assert payload == raw
    assert calls["n"] == 1
    assert _reservation_rows(db) == [(1, "reserved", 1)]
    assert _used(db) == 1
    assert _pending_amount(db, 1) == 20

    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", "1")
    assert _pending_amount(db, 1) == 20
    lock = firecrawl_proxy._reconcile_lock(firecrawl_proxy._db_key(db))
    assert lock.acquire(blocking=False)
    try:
        status, payload = _post(client, sleep=lambda _seconds: None)
        assert status == 402
        assert json.loads(payload) == {"ok": False, "error": "credit_cap", "reason": "monthly_cap"}
        assert calls["n"] == 1
        assert _reservation_rows(db) == [(1, "reserved", 1)]
        assert _used(db) == 1
        assert _pending_amount(db, 1) == 20
    finally:
        lock.release()

    state["left"] = 0
    firecrawl_proxy._retry_pending_settlements(db_path=db, max_reported=1, batch=8, budget_ms=2000)
    assert _reservation_rows(db) == [(1, "billed", 20)]
    assert _used(db) == 20
    assert firecrawl_proxy._pending_count(db) == 0


def test_usage_overflow_blocks_that_month_without_filling_the_backlog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An unstorable January total does not occupy the retry cap.

    One credit is already billed. ``1e999`` saturates at ``2**63 - 1`` and
    cannot be added. The row stays reserved, January admission is refused, and
    a February request is admitted while the backlog limit is 1.
    """
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS", str(2**63 - 1))
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_SETTLE_PENDING_MAX", "1")
    bodies = (
        b'{"creditsUsed":1,"data":[]}',
        b'{"creditsUsed":1e999,"data":[]}',
        b'{"creditsUsed":3,"data":[]}',
    )
    seen = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        raw = bodies[seen["n"]]
        seen["n"] += 1
        return httpx.Response(200, content=raw)

    client = _client(handler)
    feb = 1_769_904_000_000
    with caplog.at_level(logging.DEBUG):
        status, payload = _post(client)
        assert status == 200
        assert payload == bodies[0]
        assert _reservation_rows(db) == [(1, "billed", 1)]
        assert _used(db) == 1

        status, payload = _post(client)
        assert status == 200
        assert payload == bodies[1]
        assert seen["n"] == 2
        assert _reservation_rows(db) == [(1, "billed", 1), (2, "reserved", 1)]
        assert _used(db) == 2
        assert firecrawl_proxy._pending_count(db) == 0
        blocked = (firecrawl_proxy._db_key(db), "2026-01")
        assert firecrawl_proxy._blocked_months[blocked] == 2**63 - 1

        status, payload = _post(client)
        assert status == 402
        assert json.loads(payload) == {"ok": False, "error": "credit_cap", "reason": "monthly_cap"}
        assert seen["n"] == 2
        assert _reservation_rows(db) == [(1, "billed", 1), (2, "reserved", 1)]

        status, payload = _post(client, now_ms=feb)
        assert status == 200
        assert payload == bodies[2]
        assert seen["n"] == 3
        assert _reservation_rows(db) == [
            (1, "billed", 1),
            (2, "reserved", 1),
            (3, "billed", 3),
        ]
        assert _used(db) == 2
        assert policy.check_credit_budget(db_path=db, now_ms=feb)["used"] == 3
        assert firecrawl_proxy._pending_count(db) == 0
        assert "settle_backlog_full" not in payload.decode()

        with firecrawl_proxy._pending_lock:
            firecrawl_proxy._block_month_unlocked(db, "2026-01", 1)
            firecrawl_proxy._block_month_unlocked(db, "1999-05", 9)
            firecrawl_proxy._block_month_unlocked(db, "1999-05", 2)
            firecrawl_proxy._block_month_unlocked(db, "1999-05", 40)
        assert firecrawl_proxy._blocked_months[blocked] == 2**63 - 1
        assert firecrawl_proxy._blocked_months[(firecrawl_proxy._db_key(db), "1999-05")] == 40
        assert len(firecrawl_proxy._blocked_months) == 2
        assert firecrawl_proxy._pending_count(db) == 0
    assert caplog.text.count("reason=usage_overflow") == 1
    assert "1e999" not in caplog.text
    assert str(2**63 - 1) not in caplog.text
    assert "Traceback" not in caplog.text


def test_malformed_utf8_keeps_the_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Invalid UTF-8 is passed through and keeps the reserved credit.

    Overlong bytes, a surrogate, an out-of-range code point, a truncated
    sequence, and a lone continuation byte are not a zero bill. A valid astral
    character and valid 2-byte and 3-byte text with ``creditsUsed`` 0 refund
    to 0. Valid UTF-8 with ``creditsUsed`` 5 bills 5.
    """
    db = tmp_path / "usage.sqlite"
    _env(monkeypatch, db)
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "100")
    emoji = "😀".encode()
    two = "é".encode()
    three = "€".encode()
    assert (len(emoji), len(two), len(three)) == (4, 2, 3)
    malformed = (
        b'{"creditsUsed":0,"data":"\xc0\xaf"}',
        b'{"creditsUsed":0,"data":"\xed\xa0\x80"}',
        b'{"creditsUsed":0,"data":"\xf4\x90\x80\x80"}',
        b'{"creditsUsed":0,"data":"\xc2"}',
        b'{"creditsUsed":0,"data":"\xe2\x82',
        b'{"creditsUsed":0,"data":"\xe2\x82","z":1}',
        b'{"creditsUsed":0,"data":"\x80"}',
    )
    zeros = (
        b'{"creditsUsed":0,"data":"' + emoji + b'"}',
        b'{"creditsUsed":0,"data":"' + two + b'"}',
        b'{"creditsUsed":0,"data":"' + three + b'"}',
    )
    billed = b'{"creditsUsed":5,"data":"' + emoji + two + three + b'"}'
    bodies = [*malformed, *zeros, billed]
    client = _client(_usage_player(bodies))
    with caplog.at_level(logging.DEBUG):
        for raw in malformed:
            before = _used(db)
            status, payload = _post(client)
            assert status == 200, raw
            assert payload == raw
            assert _used(db) - before == 1
        assert caplog.text.count("reason=usage_unreadable") == len(malformed)
        for raw in zeros:
            before = _used(db)
            status, payload = _post(client)
            assert status == 200, raw
            assert payload == raw
            assert _used(db) - before == 0
        before = _used(db)
        status, payload = _post(client)
        assert status == 200
        assert payload == billed
        assert _used(db) - before == 5
    rows = _reservation_rows(db)
    offset = len(malformed)
    assert [row[1:] for row in rows[:offset]] == [("billed", 1)] * offset
    assert [row[1:] for row in rows[offset : offset + len(zeros)]] == [("billed", 0)] * len(zeros)
    assert rows[-1][1:] == ("billed", 5)
    assert caplog.text.count("reason=usage_unreadable") == len(malformed)
    assert "Traceback" not in caplog.text
