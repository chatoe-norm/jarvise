"""HTTP proxy in front of api.firecrawl.dev.

Hermes sets ``FIRECRAWL_API_URL`` to this service and ``FIRECRAWL_API_KEY`` to
the proxy bearer (``JARVISE_FIRECRAWL_PROXY_TOKEN``). The container does not
receive a Firecrawl key. firecrawl-py 4.53.2 is baked into the Hermes image;
that wheel is not installed in this worktree. The allowlist follows the Hermes
web-tool client: ``web_search`` posts ``/v2/search``, and ``web_extract`` posts
``/v2/scrape``. ``web_extract`` is in the exposed Hermes toolset, so scrape is
forwarded. Other Firecrawl paths are refused and are not sent upstream.

The local Hermes provider builds ``Firecrawl(api_key=..., api_url=...)`` from
those two env vars. Its keyless twin posts ``{api_url}/v2/search`` and
``{api_url}/v2/scrape``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import httpx

from jarvise.hermes.firecrawl_policy import (
    CostRates,
    hermes_key_pool,
    keys_not_cooling,
    load_cost_rates,
    load_credit_settings,
    mark_key_cooling,
    reserve_usage,
    settle_reservation,
    sqlite_timeout_s,
    usage_db_path,
    void_reservation,
)

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8096
DEFAULT_TIMEOUT_S = 60
DEFAULT_MAX_REQUEST_BYTES = 1_000_000
DEFAULT_MAX_RESPONSE_BYTES = 2_000_000
DEFAULT_COOLDOWN_S = 3600
DEFAULT_MAX_CONNS = 16
DEFAULT_HEALTH_RESERVED = 1
DEFAULT_REQUEST_LINE_TIMEOUT_S = 10
DEFAULT_HEADER_TIMEOUT_S = 10
DEFAULT_BODY_TIMEOUT_S = 30
DEFAULT_KEEPALIVE_IDLE_S = 15
DEFAULT_QUOTA_SCAN_BYTES = 500
DEFAULT_UPSTREAM = "https://api.firecrawl.dev"
_UPSTREAM_HOST = "api.firecrawl.dev"

_ENV_TOKEN = "JARVISE_FIRECRAWL_PROXY_TOKEN"
_ENV_PORT = "JARVISE_HERMES_FIRECRAWL_PROXY_PORT"
_ENV_HOST = "JARVISE_HERMES_FIRECRAWL_PROXY_HOST"
_ENV_TIMEOUT = "JARVISE_HERMES_FIRECRAWL_UPSTREAM_TIMEOUT_S"
_ENV_MAX_REQUEST = "JARVISE_HERMES_FIRECRAWL_MAX_REQUEST_BYTES"
_ENV_MAX_RESPONSE = "JARVISE_HERMES_FIRECRAWL_MAX_RESPONSE_BYTES"
_ENV_COOLDOWN = "JARVISE_HERMES_FIRECRAWL_KEY_COOLDOWN_S"
_ENV_UPSTREAM = "JARVISE_HERMES_FIRECRAWL_UPSTREAM_URL"
_ENV_MAX_CONNS = "JARVISE_HERMES_FIRECRAWL_MAX_CONNS"
_ENV_HEALTH_RESERVED = "JARVISE_HERMES_FIRECRAWL_HEALTH_RESERVED_CONNS"
_ENV_REQUEST_LINE_TIMEOUT = "JARVISE_HERMES_FIRECRAWL_REQUEST_LINE_TIMEOUT_S"
_ENV_HEADER_TIMEOUT = "JARVISE_HERMES_FIRECRAWL_HEADER_TIMEOUT_S"
_ENV_BODY_TIMEOUT = "JARVISE_HERMES_FIRECRAWL_BODY_TIMEOUT_S"
_ENV_KEEPALIVE_IDLE = "JARVISE_HERMES_FIRECRAWL_KEEPALIVE_IDLE_S"
_ENV_QUOTA_SCAN = "JARVISE_HERMES_FIRECRAWL_QUOTA_SCAN_BYTES"
_RUN_HEADER = "x-jarvise-run-key"

PROXY_ROUTES = {
    ("POST", "/v2/search"): "search",
    ("POST", "/v2/scrape"): "scrape",
}
_FREE_FORMATS = frozenset({"markdown", "html", "rawHtml", "links"})
_JSON_FORMATS = frozenset({"json"})
_SCREENSHOT_FORMATS = frozenset({"screenshot"})
_CHANGE_FORMATS = frozenset({"changeTracking"})
_KNOWN_FORMATS = _FREE_FORMATS | _JSON_FORMATS | _SCREENSHOT_FORMATS | _CHANGE_FORMATS
_SOURCE_TYPES = frozenset({"web", "news", "images"})
_BASIC_PROXIES = frozenset({"basic"})
_STEALTH_PROXIES = frozenset({"auto", "stealth", "enhanced"})
_SEARCH_KEYS = frozenset(
    {
        "query",
        "sources",
        "tbs",
        "location",
        "country",
        "timeout",
        "ignoreInvalidURLs",
        "lang",
        "origin",
        "integration",
        "limit",
        "scrapeOptions",
    }
)
_SCRAPE_KEYS = frozenset(
    {
        "url",
        "onlyMainContent",
        "includeTags",
        "excludeTags",
        "maxAge",
        "headers",
        "waitFor",
        "mobile",
        "skipTlsVerification",
        "timeout",
        "location",
        "removeBase64Images",
        "blockAds",
        "storeInCache",
        "zeroDataRetention",
        "origin",
        "integration",
        "formats",
        "proxy",
        "actions",
        "jsonOptions",
        "screenshotOptions",
        "changeTrackingOptions",
    }
)
_SCRAPE_OPTION_KEYS = _SCRAPE_KEYS - {"url"}
_STRING_KEYS = frozenset({"query", "url", "tbs", "country", "lang", "origin", "integration"})
_BOOL_KEYS = frozenset(
    {
        "ignoreInvalidURLs",
        "onlyMainContent",
        "mobile",
        "skipTlsVerification",
        "removeBase64Images",
        "blockAds",
        "storeInCache",
        "zeroDataRetention",
    }
)
_INT_KEYS = frozenset({"timeout", "maxAge", "waitFor"})
_CREDIT_KEYS = ("creditsUsed", "credits_used", "creditUsed")
_QUOTA_STATUS = {402, 429}
_QUOTA_PHRASES = (
    "insufficient credit",
    "insufficient credits",
    "quota exceeded",
    "credit balance",
    "payment required",
    "rate limit",
)


@dataclass(frozen=True)
class ProxyLimits:
    timeout_s: int
    max_request_bytes: int
    max_response_bytes: int
    cooldown_s: int
    upstream_url: str
    max_conns: int
    health_reserved: int
    request_line_timeout_s: int
    header_timeout_s: int
    body_timeout_s: int
    keepalive_idle_s: int
    quota_scan_bytes: int
    error: str | None
    error_setting: str | None


def _positive_int(name: str, default: int) -> tuple[int, str | None]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default, None
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("firecrawl setting blocked name=%s reason=non_numeric", name)
        return default, "non_numeric"
    if value <= 0:
        logger.warning("firecrawl setting blocked name=%s reason=non_positive", name)
        return default, "non_positive"
    return value, None


def _cooldown_s() -> tuple[int, str | None]:
    """``0`` means the next request may try the key again. Negative blocks."""
    raw = os.environ.get(_ENV_COOLDOWN)
    if raw is None or not raw.strip():
        return DEFAULT_COOLDOWN_S, None
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("firecrawl setting blocked name=%s reason=non_numeric", _ENV_COOLDOWN)
        return DEFAULT_COOLDOWN_S, "non_numeric"
    if value < 0:
        logger.warning("firecrawl setting blocked name=%s reason=negative", _ENV_COOLDOWN)
        return DEFAULT_COOLDOWN_S, "negative"
    return value, None


def _upstream_url() -> tuple[str, str | None]:
    raw = (os.environ.get(_ENV_UPSTREAM) or "").strip()
    if not raw:
        return DEFAULT_UPSTREAM, None
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host != _UPSTREAM_HOST
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        logger.warning("firecrawl setting blocked name=%s reason=upstream_host", _ENV_UPSTREAM)
        return DEFAULT_UPSTREAM, "upstream_host"
    return DEFAULT_UPSTREAM, None


def load_proxy_limits() -> ProxyLimits:
    checked = (
        (_ENV_TIMEOUT, DEFAULT_TIMEOUT_S),
        (_ENV_MAX_REQUEST, DEFAULT_MAX_REQUEST_BYTES),
        (_ENV_MAX_RESPONSE, DEFAULT_MAX_RESPONSE_BYTES),
        (_ENV_MAX_CONNS, DEFAULT_MAX_CONNS),
        (_ENV_HEALTH_RESERVED, DEFAULT_HEALTH_RESERVED),
        (_ENV_REQUEST_LINE_TIMEOUT, DEFAULT_REQUEST_LINE_TIMEOUT_S),
        (_ENV_HEADER_TIMEOUT, DEFAULT_HEADER_TIMEOUT_S),
        (_ENV_BODY_TIMEOUT, DEFAULT_BODY_TIMEOUT_S),
        (_ENV_KEEPALIVE_IDLE, DEFAULT_KEEPALIVE_IDLE_S),
        (_ENV_QUOTA_SCAN, DEFAULT_QUOTA_SCAN_BYTES),
    )
    values: list[int] = []
    for name, default in checked:
        value, reason = _positive_int(name, default)
        if reason is not None:
            return _limits_error(reason, name)
        values.append(value)
    cooldown_s, cooldown_error = _cooldown_s()
    if cooldown_error is not None:
        return _limits_error(cooldown_error, _ENV_COOLDOWN)
    upstream, upstream_error = _upstream_url()
    if upstream_error is not None:
        return _limits_error(upstream_error, _ENV_UPSTREAM)
    (
        timeout_s,
        max_request,
        max_response,
        max_conns,
        health_reserved,
        request_line_s,
        header_s,
        body_s,
        keepalive_s,
        quota_scan,
    ) = values
    return ProxyLimits(
        timeout_s=timeout_s,
        max_request_bytes=max_request,
        max_response_bytes=max_response,
        cooldown_s=cooldown_s,
        upstream_url=upstream,
        max_conns=max_conns,
        health_reserved=health_reserved,
        request_line_timeout_s=request_line_s,
        header_timeout_s=header_s,
        body_timeout_s=body_s,
        keepalive_idle_s=keepalive_s,
        quota_scan_bytes=quota_scan,
        error=None,
        error_setting=None,
    )


def _limits_error(reason: str, setting: str) -> ProxyLimits:
    return ProxyLimits(
        timeout_s=DEFAULT_TIMEOUT_S,
        max_request_bytes=DEFAULT_MAX_REQUEST_BYTES,
        max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES,
        cooldown_s=DEFAULT_COOLDOWN_S,
        upstream_url=DEFAULT_UPSTREAM,
        max_conns=DEFAULT_MAX_CONNS,
        health_reserved=DEFAULT_HEALTH_RESERVED,
        request_line_timeout_s=DEFAULT_REQUEST_LINE_TIMEOUT_S,
        header_timeout_s=DEFAULT_HEADER_TIMEOUT_S,
        body_timeout_s=DEFAULT_BODY_TIMEOUT_S,
        keepalive_idle_s=DEFAULT_KEEPALIVE_IDLE_S,
        quota_scan_bytes=DEFAULT_QUOTA_SCAN_BYTES,
        error=reason,
        error_setting=setting,
    )


def bearer_matches(expected: str, header: str | None) -> bool:
    """Constant-time bearer check. Unset expected token fails closed."""
    if not expected or header is None:
        return False
    prefix = "bearer "
    if len(header) < len(prefix) or header[: len(prefix)].lower() != prefix:
        return False
    presented = header[len(prefix) :]
    try:
        return secrets.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))
    except (UnicodeError, ValueError):
        return False


def _header_map(headers: Mapping[str, str]) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in headers.items()}


def _run_key_from_headers(headers: Mapping[str, str]) -> tuple[str | None, str | None]:
    lowered = _header_map(headers)
    if _RUN_HEADER not in lowered:
        return None, None
    key = lowered[_RUN_HEADER].strip()
    if not key or len(key) > 128 or any(ord(ch) < 33 or ord(ch) > 126 for ch in key):
        return None, "run_key_rejected"
    return key, None


def _json_body(status: int, payload: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return status, {"Content-Type": "application/json"}, raw


def _scrub(payload: bytes, secrets_to_hide: list[str]) -> bytes:
    try:
        text = payload.decode("utf-8")
    except UnicodeError:
        text = payload.decode("utf-8", errors="replace")
    ordered = sorted((item for item in secrets_to_hide if item), key=len, reverse=True)
    for secret in ordered:
        text = text.replace(secret, "[redacted]")
    return text.encode("utf-8")


def _quota_failure(status: int, body: bytes, *, scan_bytes: int) -> bool:
    if status in _QUOTA_STATUS:
        return True
    if status < 400:
        return False
    snippet = body[:scan_bytes].decode("utf-8", errors="replace").lower()
    return any(phrase in snippet for phrase in _QUOTA_PHRASES)


def _content_type(value: str | None) -> str:
    if not value:
        return "application/json"
    cleaned = value.split(";", 1)[0].strip().lower()
    if cleaned in {"application/json", "text/plain"}:
        return cleaned
    return "application/json"


@dataclass(frozen=True)
class _Upstream:
    kind: str
    status: int
    body: bytes
    content_type: str


def _call_upstream(
    client: httpx.Client,
    *,
    url: str,
    body: bytes,
    upstream_key: str,
    timeout_s: int,
    max_response_bytes: int,
) -> _Upstream:
    headers = {"Authorization": f"Bearer {upstream_key}", "Content-Type": "application/json"}
    try:
        with client.stream("POST", url, content=body, headers=headers, timeout=timeout_s) as response:
            status = response.status_code
            content_type = _content_type(response.headers.get("content-type"))
            buf = bytearray()
            too_big = False
            for chunk in response.iter_bytes():
                if len(buf) + len(chunk) > max_response_bytes:
                    too_big = True
                    break
                buf.extend(chunk)
    except httpx.TimeoutException:
        return _Upstream("timeout", 504, b"", "application/json")
    except httpx.HTTPError:
        return _Upstream("network", 502, b"", "application/json")
    if too_big:
        return _Upstream("too_large", status, b"", content_type)
    return _Upstream("http", status, bytes(buf), content_type)


def _nonneg_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _str_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _str_dict(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


def _sources_ok(value: object) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if isinstance(item, str):
            if item not in _SOURCE_TYPES:
                return False
            continue
        if not isinstance(item, dict) or set(item) != {"type"} or item.get("type") not in _SOURCE_TYPES:
            return False
    return True


def _scrape_location_ok(value: object) -> bool:
    if not isinstance(value, dict) or set(value) - {"country", "languages"}:
        return False
    if "country" in value and not isinstance(value["country"], str):
        return False
    return "languages" not in value or _str_list(value["languages"])


def _neutral_ok(key: str, value: object, *, scrape: bool) -> bool:
    if key == "location":
        return _scrape_location_ok(value) if scrape else isinstance(value, str)
    if key == "sources":
        return _sources_ok(value)
    if key == "headers":
        return _str_dict(value)
    if key in {"includeTags", "excludeTags"}:
        return _str_list(value)
    if key in _STRING_KEYS:
        return isinstance(value, str)
    if key in _BOOL_KEYS:
        return isinstance(value, bool)
    if key in _INT_KEYS:
        return _nonneg_int(value)
    return True


def _format_name(item: object) -> str | None:
    if isinstance(item, str) and item in _KNOWN_FORMATS:
        return item
    if isinstance(item, dict):
        name = item.get("type")
        if isinstance(name, str) and name in _KNOWN_FORMATS:
            return name
    return None


def _page_cost(
    payload: Mapping[str, Any],
    *,
    allowed: frozenset[str],
    scrape: bool,
    page_credits: int,
    rates: CostRates,
) -> tuple[int, str | None]:
    if any(key not in allowed for key in payload):
        return 0, "option_rejected"
    for key, value in payload.items():
        if key in {
            "formats",
            "proxy",
            "actions",
            "jsonOptions",
            "screenshotOptions",
            "changeTrackingOptions",
        }:
            continue
        if not _neutral_ok(key, value, scrape=scrape):
            return 0, "option_rejected"
    json_priced = False
    screenshot_priced = False
    change_priced = False
    stealth = False
    actions = 0
    formats = payload.get("formats")
    if formats is not None:
        if not isinstance(formats, list):
            return 0, "option_rejected"
        for item in formats:
            name = _format_name(item)
            if name is None:
                return 0, "option_rejected"
            json_priced = json_priced or name in _JSON_FORMATS
            screenshot_priced = screenshot_priced or name in _SCREENSHOT_FORMATS
            change_priced = change_priced or name in _CHANGE_FORMATS
    json_options = payload.get("jsonOptions")
    if json_options is not None:
        if not isinstance(json_options, dict) or set(json_options) - {"schema", "prompt"}:
            return 0, "option_rejected"
        if "prompt" in json_options and not isinstance(json_options["prompt"], str):
            return 0, "option_rejected"
        json_priced = True
    if "screenshotOptions" in payload:
        if not isinstance(payload["screenshotOptions"], dict):
            return 0, "option_rejected"
        screenshot_priced = True
    if "changeTrackingOptions" in payload:
        if not isinstance(payload["changeTrackingOptions"], dict):
            return 0, "option_rejected"
        change_priced = True
    proxy_mode = payload.get("proxy")
    if proxy_mode is not None:
        if not isinstance(proxy_mode, str) or proxy_mode not in _BASIC_PROXIES | _STEALTH_PROXIES:
            return 0, "option_rejected"
        stealth = proxy_mode in _STEALTH_PROXIES
    if "actions" in payload:
        action_list = payload["actions"]
        if not isinstance(action_list, list) or any(not isinstance(item, dict) for item in action_list):
            return 0, "option_rejected"
        actions = len(action_list)
    extra = 0
    if json_priced:
        extra += rates.json_extra
    if screenshot_priced:
        extra += rates.screenshot_extra
    if change_priced:
        extra += rates.change_tracking_extra
    if stealth:
        extra += rates.stealth_extra
    extra += actions * rates.action_extra
    return page_credits + extra, None


def _limit_value(payload: Mapping[str, Any], rates: CostRates) -> tuple[int, str | None]:
    if "limit" not in payload:
        return rates.default_limit, None
    raw = payload["limit"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1 or raw > rates.max_limit:
        return 0, "option_rejected"
    return raw, None


def _request_cost(
    kind: str,
    body: bytes,
    *,
    block_credits: int,
    page_credits: int,
    rates: CostRates,
) -> tuple[int, str | None]:
    """Conservative credit cost. The second value is a fixed reject reason."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return 0, "invalid_body"
    if not isinstance(payload, dict):
        return 0, "invalid_body"
    if kind == "search":
        page, reason = _page_cost(
            {key: value for key, value in payload.items() if key != "scrapeOptions"},
            allowed=_SEARCH_KEYS - {"scrapeOptions"},
            scrape=False,
            page_credits=0,
            rates=rates,
        )
        if reason is not None:
            return 0, reason
        limit, limit_reason = _limit_value(payload, rates)
        if limit_reason is not None:
            return 0, limit_reason
        blocks = (limit + rates.block_size - 1) // rates.block_size
        cost = blocks * block_credits + page
        if "scrapeOptions" not in payload:
            return cost, None
        options = payload["scrapeOptions"]
        if not isinstance(options, dict):
            return 0, "option_rejected"
        scrape_cost, scrape_reason = _page_cost(
            options,
            allowed=_SCRAPE_OPTION_KEYS,
            scrape=True,
            page_credits=page_credits,
            rates=rates,
        )
        if scrape_reason is not None:
            return 0, scrape_reason
        return cost + (scrape_cost * limit), None
    cost, reason = _page_cost(
        payload,
        allowed=_SCRAPE_KEYS,
        scrape=True,
        page_credits=page_credits,
        rates=rates,
    )
    return cost, reason


def _credit_field(payload: Mapping[str, Any]) -> object:
    for key in _CREDIT_KEYS:
        if key in payload:
            return payload[key]
    return None


def _as_credit_int(raw: object) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        if raw < 0 or raw.bit_length() > 40:
            return None if raw < 0 else raw
        return raw
    if isinstance(raw, float) and math.isfinite(raw) and raw >= 0:
        return math.ceil(raw)
    return None


def _reported_credits(body: bytes, *, max_reported: int) -> int | None:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    raw = _credit_field(payload)
    data = payload.get("data")
    if raw is None and isinstance(data, dict):
        raw = _credit_field(data)
    number = _as_credit_int(raw)
    if number is None:
        return None
    if number.bit_length() > 40 or number > max_reported:
        return max_reported
    return number


def proxy_request(
    *,
    method: str,
    target: str,
    headers: Mapping[str, str],
    body: bytes,
    client: httpx.Client | None = None,
    now_ms: int | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Handle one proxy request. ``client`` is required for tests; main builds one."""
    if method == "GET" and urlsplit(target).path == "/healthz" and not urlsplit(target).query:
        return _json_body(200, {"ok": True})
    token = (os.environ.get(_ENV_TOKEN) or "").strip()
    lowered = _header_map(headers)
    if not bearer_matches(token, lowered.get("authorization")):
        return _json_body(401, {"ok": False, "error": "unauthorized"})
    parsed = urlsplit(target)
    if parsed.query or parsed.fragment or parsed.scheme or parsed.netloc:
        return _json_body(404, {"ok": False, "error": "not_found"})
    kind = PROXY_ROUTES.get((method, parsed.path))
    if kind is None:
        return _json_body(404, {"ok": False, "error": "not_found"})
    limits = load_proxy_limits()
    if limits.error is not None:
        return _json_body(403, {"ok": False, "error": "settings_blocked", "reason": limits.error})
    if len(body) > limits.max_request_bytes:
        return _json_body(413, {"ok": False, "error": "request_too_large"})
    settings = load_credit_settings()
    if settings.error is not None:
        return _json_body(403, {"ok": False, "error": "settings_blocked", "reason": settings.error})
    _lock_s, lock_error = sqlite_timeout_s()
    if lock_error is not None:
        return _json_body(403, {"ok": False, "error": "settings_blocked", "reason": lock_error})
    rates = load_cost_rates()
    if rates.error is not None:
        return _json_body(403, {"ok": False, "error": "settings_blocked", "reason": rates.error})
    run_key, run_error = _run_key_from_headers(headers)
    if run_error is not None:
        return _json_body(400, {"ok": False, "error": run_error})
    credits, cost_error = _request_cost(
        kind,
        body,
        block_credits=settings.credits_search,
        page_credits=settings.credits_scrape,
        rates=rates,
    )
    if cost_error is not None:
        return _json_body(400, {"ok": False, "error": "bad_request", "reason": cost_error})
    stamp = now_ms if now_ms is not None else int(time.time() * 1000)
    pool = hermes_key_pool()
    if not pool:
        return _json_body(503, {"ok": False, "error": "no_upstream_key"})
    path = usage_db_path()
    available = keys_not_cooling(pool, db_path=path, now_ms=stamp)
    if not available:
        return _json_body(429, {"ok": False, "error": "keys_exhausted"})
    reserved = reserve_usage(run_key, credits=credits, db_path=path, now_ms=stamp)
    if not reserved.get("ok"):
        reason = str(reserved.get("reason") or "credit_cap")
        if reason == "run_cap":
            status = 429
        elif reason in {"non_numeric", "negative", "non_positive", "limit_range"}:
            status = 403
        elif reason == "write_failed":
            status = 503
        else:
            status = 402
        return _json_body(status, {"ok": False, "error": "credit_cap", "reason": reason})
    reservation_id = reserved.get("reservation_id")
    if not isinstance(reservation_id, int):
        return _json_body(503, {"ok": False, "error": "write_failed"})
    http = client or httpx.Client(trust_env=False, follow_redirects=False)
    owns_client = client is None
    secrets_to_hide = [token, *pool]
    try:
        for upstream_key in available:
            outcome = _call_upstream(
                http,
                url=f"{limits.upstream_url}{parsed.path}",
                body=body,
                upstream_key=upstream_key,
                timeout_s=limits.timeout_s,
                max_response_bytes=limits.max_response_bytes,
            )
            if outcome.kind == "too_large" and outcome.status in _QUOTA_STATUS:
                mark_key_cooling(
                    upstream_key,
                    cooldown_s=limits.cooldown_s,
                    db_path=path,
                    now_ms=stamp,
                )
                continue
            if outcome.kind == "too_large":
                if 200 <= outcome.status < 300:
                    settle_reservation(
                        reservation_id,
                        reported=None,
                        max_reported=rates.max_reported,
                        db_path=path,
                    )
                else:
                    void_reservation(reservation_id, db_path=path)
                return _json_body(502, {"ok": False, "error": "response_too_large"})
            if outcome.kind in {"timeout", "network"}:
                void_reservation(reservation_id, db_path=path)
                error = "upstream_timeout" if outcome.kind == "timeout" else "upstream_unreachable"
                return _json_body(502 if outcome.kind == "network" else 504, {"ok": False, "error": error})
            if _quota_failure(outcome.status, outcome.body, scan_bytes=limits.quota_scan_bytes):
                mark_key_cooling(
                    upstream_key,
                    cooldown_s=limits.cooldown_s,
                    db_path=path,
                    now_ms=stamp,
                )
                continue
            if 300 <= outcome.status < 400:
                void_reservation(reservation_id, db_path=path)
                return _json_body(502, {"ok": False, "error": "upstream_redirect"})
            if 200 <= outcome.status < 300:
                reported = _reported_credits(outcome.body, max_reported=rates.max_reported)
                settle_reservation(
                    reservation_id,
                    reported=reported,
                    max_reported=rates.max_reported,
                    db_path=path,
                )
                scrubbed = _scrub(outcome.body, secrets_to_hide)
                return outcome.status, {"Content-Type": outcome.content_type}, scrubbed
            void_reservation(reservation_id, db_path=path)
            scrubbed = _scrub(outcome.body, secrets_to_hide)
            return outcome.status, {"Content-Type": "application/json"}, scrubbed
        void_reservation(reservation_id, db_path=path)
        return _json_body(429, {"ok": False, "error": "keys_exhausted"})
    finally:
        if owns_client:
            http.close()


class FirecrawlProxyServer(ThreadingHTTPServer):
    """At most ``max_conns`` workers, plus a reserved slot that only serves ``/healthz``."""

    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        limits: ProxyLimits,
    ) -> None:
        self.limits = limits
        self.request_queue_size = limits.max_conns + limits.health_reserved
        self._worker_slots = threading.BoundedSemaphore(limits.max_conns)
        self._health_slots = threading.BoundedSemaphore(limits.health_reserved)
        self._conn_role: dict[int, str] = {}
        self.inflight = 0
        self.inflight_cv = threading.Condition()
        super().__init__(server_address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._take(request):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._release(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        with self.inflight_cv:
            self.inflight += 1
            self.inflight_cv.notify_all()
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)
            with self.inflight_cv:
                self.inflight -= 1
                self.inflight_cv.notify_all()

    def wait_inflight(self, count: int, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        with self.inflight_cv:
            while self.inflight < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(self.inflight)
                self.inflight_cv.wait(remaining)

    def health_only(self, request: Any) -> bool:
        return self._conn_role.get(id(request)) == "health"

    def _take(self, request: Any) -> bool:
        key = id(request)
        if self._worker_slots.acquire(blocking=False):
            self._conn_role[key] = "worker"
            return True
        if self._health_slots.acquire(blocking=False):
            self._conn_role[key] = "health"
            return True
        return False

    def _release(self, request: Any) -> None:
        role = self._conn_role.pop(id(request), None)
        if role == "worker":
            self._worker_slots.release()
        elif role == "health":
            self._health_slots.release()


class FirecrawlProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self) -> None:
        self._await_next = False
        if isinstance(self.server, FirecrawlProxyServer) and self.server.health_only(self.connection):
            self.close_connection = True
            try:
                self._health_gate()
            except TimeoutError:
                logger.warning("firecrawl proxy connection closed reason=client_timeout")
            return
        super().handle()

    def handle_one_request(self) -> None:
        limits = load_proxy_limits()
        if getattr(self, "_await_next", False):
            self.connection.settimeout(limits.keepalive_idle_s)
        else:
            self.connection.settimeout(limits.request_line_timeout_s)
        self._await_next = False
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = ""
                self.request_version = ""
                self.command = ""
                self.send_error(HTTPStatus.REQUEST_URI_TOO_LONG)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            self.connection.settimeout(limits.header_timeout_s)
            if not self.parse_request():
                return
            method = getattr(self, f"do_{self.command}", None)
            if method is None:
                self.send_error(HTTPStatus.NOT_IMPLEMENTED)
                return
            method()
            self.wfile.flush()
            if not self.close_connection:
                self._await_next = True
        except TimeoutError:
            logger.warning("firecrawl proxy connection closed reason=client_timeout")
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _health_gate(self) -> None:
        limits = load_proxy_limits()
        self.connection.settimeout(limits.request_line_timeout_s)
        self.raw_requestline = self.rfile.readline(65537)
        if not self.raw_requestline or len(self.raw_requestline) > 65536:
            self._send(*_json_body(503, {"ok": False, "error": "busy"}))
            return
        self.connection.settimeout(limits.header_timeout_s)
        if not self.parse_request():
            return
        parsed = urlsplit(self.path)
        if self.command == "GET" and parsed.path == "/healthz" and not parsed.query:
            self._send(*_json_body(200, {"ok": True}))
            return
        self.close_connection = True
        self._send(*_json_body(503, {"ok": False, "error": "busy"}))

    def _authorized(self) -> bool:
        token = (os.environ.get(_ENV_TOKEN) or "").strip()
        return bearer_matches(token, self.headers.get("Authorization"))

    def _dispatch(self) -> None:
        parsed = urlsplit(self.path)
        if self.command == "GET" and parsed.path == "/healthz" and not parsed.query:
            if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
                self.close_connection = True
            self._send(*proxy_request(method="GET", target=self.path, headers={}, body=b""))
            return
        if not self._authorized():
            self.close_connection = True
            self._send(*_json_body(401, {"ok": False, "error": "unauthorized"}))
            return
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._send(*_json_body(400, {"ok": False, "error": "bad_request"}))
            return
        limits = load_proxy_limits()
        max_bytes = limits.max_request_bytes if limits.error is None else DEFAULT_MAX_REQUEST_BYTES
        body = b""
        length_raw = self.headers.get("Content-Length")
        if length_raw is not None:
            try:
                length = int(length_raw)
            except ValueError:
                self.close_connection = True
                self._send(*_json_body(400, {"ok": False, "error": "bad_request"}))
                return
            if length < 0:
                self.close_connection = True
                self._send(*_json_body(400, {"ok": False, "error": "bad_request"}))
                return
            if length > max_bytes:
                self.close_connection = True
                self._send(*_json_body(413, {"ok": False, "error": "request_too_large"}))
                return
            self.connection.settimeout(limits.body_timeout_s)
            try:
                body = self.rfile.read(length)
            except TimeoutError:
                logger.warning("firecrawl proxy connection closed reason=client_timeout")
                self.close_connection = True
                return
            if len(body) != length:
                self.close_connection = True
                self._send(*_json_body(400, {"ok": False, "error": "bad_request"}))
                return
        status, response_headers, payload = proxy_request(
            method=self.command,
            target=self.path,
            headers={key: value for key, value in self.headers.items()},
            body=body,
        )
        self._send(status, response_headers, payload)

    def _send(self, status: int, response_headers: dict[str, str], payload: bytes) -> None:
        self.send_response(status)
        for key, value in response_headers.items():
            if "\n" in key or "\r" in key or "\n" in value or "\r" in value:
                continue
            if key.lower() == "authorization":
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def listen_port() -> int:
    raw = (os.environ.get(_ENV_PORT) or "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        logger.warning("firecrawl setting blocked name=%s reason=non_numeric", _ENV_PORT)
        raise SystemExit(1) from None
    if port <= 0 or port > 65535:
        logger.warning("firecrawl setting blocked name=%s reason=bad_port", _ENV_PORT)
        raise SystemExit(1)
    return port


def main() -> None:
    host = (os.environ.get(_ENV_HOST) or "0.0.0.0").strip() or "0.0.0.0"
    port = listen_port()
    limits = load_proxy_limits()
    if limits.error is not None:
        logger.warning(
            "firecrawl proxy settings blocked name=%s reason=%s",
            limits.error_setting,
            limits.error,
        )
        raise SystemExit(1)
    if not (os.environ.get(_ENV_TOKEN) or "").strip():
        logger.warning("firecrawl proxy token unset reason=no_proxy_token")
    if not hermes_key_pool():
        logger.warning("firecrawl proxy pool empty reason=no_upstream_key")
    server = FirecrawlProxyServer((host, port), FirecrawlProxyHandler, limits)
    logger.info("firecrawl proxy listening port=%s", port)
    server.serve_forever()


if __name__ == "__main__":
    main()
