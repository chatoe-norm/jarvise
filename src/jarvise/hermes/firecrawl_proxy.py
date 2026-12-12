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

import io
import json
import logging
import math
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from jarvise.hermes.firecrawl_policy import (
    CostRates,
    SettleOutcome,
    finalize_reservation,
    hermes_key_pool,
    keys_not_cooling,
    load_cost_rates,
    load_credit_settings,
    mark_key_cooling,
    reserve_usage,
    settle_reservation_outcome,
    sqlite_timeout_s,
    usage_db_path,
    usage_month_key,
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
# Line plus headers, absolute. Idle timeouts still apply inside this window.
DEFAULT_REQUEST_DEADLINE_S = 20
DEFAULT_BODY_DEADLINE_S = 30
DEFAULT_MAX_JSON_DEPTH = 32
DEFAULT_SETTLE_ATTEMPTS = 3
DEFAULT_SETTLE_RETRY_MS = 50
DEFAULT_SETTLE_PENDING_MAX = 256
DEFAULT_SETTLE_RECONCILE_BATCH = 8
DEFAULT_SETTLE_RECONCILE_BUDGET_MS = 200
# An exponent with more than 9 significant digits is at least 1_000_000_000.
# That magnitude is past any credit that fits in a SQLite integer.
# Leading zeros are stripped first, and the exponent text is never passed to int().
_HUGE_EXPONENT_DIGITS = 9
# Exact credits need at most 19 digits (SQLite's signed max). Two more detect a
# fractional remainder. A longer token is classified from this prefix plus a
# nonzero tail flag, not from a copy of the token.
_CREDIT_KEEP_DIGITS = 24
_SATURATE_LOG10 = 19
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
_ENV_REQUEST_DEADLINE = "JARVISE_HERMES_FIRECRAWL_REQUEST_DEADLINE_S"
_ENV_BODY_DEADLINE = "JARVISE_HERMES_FIRECRAWL_BODY_DEADLINE_S"
_ENV_MAX_JSON_DEPTH = "JARVISE_HERMES_FIRECRAWL_MAX_JSON_DEPTH"
_ENV_SETTLE_ATTEMPTS = "JARVISE_HERMES_FIRECRAWL_SETTLE_ATTEMPTS"
_ENV_SETTLE_RETRY_MS = "JARVISE_HERMES_FIRECRAWL_SETTLE_RETRY_MS"
_ENV_SETTLE_PENDING_MAX = "JARVISE_HERMES_FIRECRAWL_SETTLE_PENDING_MAX"
_ENV_SETTLE_RECONCILE_BATCH = "JARVISE_HERMES_FIRECRAWL_SETTLE_RECONCILE_BATCH"
_ENV_SETTLE_RECONCILE_BUDGET_MS = "JARVISE_HERMES_FIRECRAWL_SETTLE_RECONCILE_BUDGET_MS"
_RUN_HEADER = "x-jarvise-run-key"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})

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
_CREDIT_KEY_BYTES = tuple((name.encode("ascii"), name) for name in _CREDIT_KEYS)
_DATA_KEY_BYTES = b"data"
# Longest billed key is "credits_used" (12). Each ASCII character encodes in at
# most six raw characters (\u00XX), so a longer span cannot match.
_MAX_INTERESTING_KEY_RAW = 12 * 6
_PHASE_KEY = 0
_PHASE_COLON = 1
_PHASE_VALUE = 2
_PHASE_COMMA = 3
_CLOSE_OBJECT = 125  # ord("}")
_CLOSE_ARRAY = 93  # ord("]")
_STRING_ESCAPES = {
    ord('"'): '"',
    ord("\\"): "\\",
    ord("/"): "/",
    ord("b"): "\b",
    ord("f"): "\f",
    ord("n"): "\n",
    ord("r"): "\r",
    ord("t"): "\t",
}
_JSON_WS = frozenset((9, 10, 13, 32))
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
    request_deadline_s: int
    body_deadline_s: int
    max_json_depth: int
    settle_attempts: int
    settle_retry_ms: int
    settle_pending_max: int
    settle_reconcile_batch: int
    settle_reconcile_budget_ms: int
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
        (_ENV_REQUEST_DEADLINE, DEFAULT_REQUEST_DEADLINE_S),
        (_ENV_BODY_DEADLINE, DEFAULT_BODY_DEADLINE_S),
        (_ENV_MAX_JSON_DEPTH, DEFAULT_MAX_JSON_DEPTH),
        (_ENV_SETTLE_ATTEMPTS, DEFAULT_SETTLE_ATTEMPTS),
        (_ENV_SETTLE_RETRY_MS, DEFAULT_SETTLE_RETRY_MS),
        (_ENV_SETTLE_PENDING_MAX, DEFAULT_SETTLE_PENDING_MAX),
        (_ENV_SETTLE_RECONCILE_BATCH, DEFAULT_SETTLE_RECONCILE_BATCH),
        (_ENV_SETTLE_RECONCILE_BUDGET_MS, DEFAULT_SETTLE_RECONCILE_BUDGET_MS),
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
        request_deadline_s,
        body_deadline_s,
        max_json_depth,
        settle_attempts,
        settle_retry_ms,
        settle_pending_max,
        settle_reconcile_batch,
        settle_reconcile_budget_ms,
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
        request_deadline_s=request_deadline_s,
        body_deadline_s=body_deadline_s,
        max_json_depth=max_json_depth,
        settle_attempts=settle_attempts,
        settle_retry_ms=settle_retry_ms,
        settle_pending_max=settle_pending_max,
        settle_reconcile_batch=settle_reconcile_batch,
        settle_reconcile_budget_ms=settle_reconcile_budget_ms,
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
        request_deadline_s=DEFAULT_REQUEST_DEADLINE_S,
        body_deadline_s=DEFAULT_BODY_DEADLINE_S,
        max_json_depth=DEFAULT_MAX_JSON_DEPTH,
        settle_attempts=DEFAULT_SETTLE_ATTEMPTS,
        settle_retry_ms=DEFAULT_SETTLE_RETRY_MS,
        settle_pending_max=DEFAULT_SETTLE_PENDING_MAX,
        settle_reconcile_batch=DEFAULT_SETTLE_RECONCILE_BATCH,
        settle_reconcile_budget_ms=DEFAULT_SETTLE_RECONCILE_BUDGET_MS,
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
    """Hide secrets. Invalid UTF-8 is redacted on the raw bytes and otherwise unchanged."""
    ordered = sorted((item for item in secrets_to_hide if item), key=len, reverse=True)
    try:
        text = payload.decode("utf-8")
    except UnicodeError:
        redacted = payload
        for secret in ordered:
            redacted = redacted.replace(secret.encode("utf-8"), b"[redacted]")
        return redacted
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


def _positive_json_int(value: object) -> bool:
    """JSON integer above zero. Rejects bool, float, NaN, Infinity, and zero."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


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
        if not isinstance(item, dict) or set(item) != {"type"}:
            return False
        name = item.get("type")
        if not isinstance(name, str) or name not in _SOURCE_TYPES:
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
        return _positive_json_int(value)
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
    stop_on_zero_base: bool = False,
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
    # A zero page price stops before extras. A zero extra stays free when the page price is positive.
    if stop_on_zero_base and page_credits <= 0:
        return 0, None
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


def _depth_within(body: bytes, limit: int) -> bool:
    """Iterative brace depth. Strings and escapes do not count as nesting."""
    try:
        text = body.decode("utf-8")
    except UnicodeError:
        return False
    depth = 0
    in_string = False
    escape = False
    for ch in text:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch in "{[":
            depth += 1
            if depth > limit:
                return False
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                return False
    return True


def _reject_nonstandard_constant(_token: str) -> None:
    """``NaN`` / ``Infinity`` / ``-Infinity`` are not JSON. Reject the request."""
    raise ValueError


def _numbers_finite(value: object) -> bool:
    """Reject infinities from exponent overflow (``1e999``) anywhere in the tree."""
    stack: list[object] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, float):
            if not math.isfinite(current):
                return False
            continue
        if isinstance(current, dict):
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return True


def _parse_object(body: bytes, *, max_depth: int) -> tuple[dict[str, Any] | None, str | None]:
    try:
        if not _depth_within(body, max_depth):
            return None, "invalid_body"
        payload = json.loads(body, parse_constant=_reject_nonstandard_constant)
        if not isinstance(payload, dict) or not _numbers_finite(payload):
            return None, "invalid_body"
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError, OverflowError, TypeError):
        return None, "invalid_body"
    return payload, None


def _dump_object(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _with_explicit_limit(
    payload: Mapping[str, Any], rates: CostRates
) -> tuple[dict[str, Any] | None, str | None]:
    """Copy the object with the validated limit written in. Omitted limit uses the setting."""
    limit, reason = _limit_value(payload, rates)
    if reason is not None:
        return None, reason
    explicit = dict(payload)
    explicit["limit"] = limit
    return explicit, None


def _scrape_options_reason(payload: Mapping[str, Any], rates: CostRates) -> str | None:
    if "scrapeOptions" not in payload:
        return None
    options = payload["scrapeOptions"]
    if not isinstance(options, dict):
        return "option_rejected"
    _cost, reason = _page_cost(
        options,
        allowed=_SCRAPE_OPTION_KEYS,
        scrape=True,
        page_credits=0,
        rates=rates,
        stop_on_zero_base=True,
    )
    return reason


def _search_credits(
    payload: Mapping[str, Any],
    *,
    block_credits: int,
    page_credits: int,
    rates: CostRates,
) -> tuple[int, str | None]:
    """Price a search object whose ``limit`` is already the value that will be forwarded."""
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
    # Zero search price stops before scrapeOptions extras can make the call billable.
    if block_credits <= 0:
        options_reason = _scrape_options_reason(payload, rates)
        if options_reason is not None:
            return 0, options_reason
        return 0, None
    blocks = (limit + rates.block_size - 1) // rates.block_size
    cost = blocks * block_credits + page
    if "scrapeOptions" not in payload:
        return cost, None
    options = payload["scrapeOptions"]
    if not isinstance(options, dict):
        return 0, "option_rejected"
    # Zero page price stops before extras, including scraping embedded in search.
    if page_credits <= 0:
        options_reason = _scrape_options_reason(payload, rates)
        if options_reason is not None:
            return 0, options_reason
        return 0, None
    scrape_cost, scrape_reason = _page_cost(
        options,
        allowed=_SCRAPE_OPTION_KEYS,
        scrape=True,
        page_credits=page_credits,
        rates=rates,
        stop_on_zero_base=True,
    )
    if scrape_reason is not None:
        return 0, scrape_reason
    return cost + (scrape_cost * limit), None


def _request_cost(
    kind: str,
    body: bytes,
    *,
    block_credits: int,
    page_credits: int,
    rates: CostRates,
    max_depth: int,
) -> tuple[bytes, int, str | None]:
    """Forwarded bytes, conservative credits, and a fixed reject reason.

    Search writes the effective ``limit`` into the object, then prices those
    forwarded bytes. A zero base price returns no bytes and zero credits so the
    cap hard-stop runs and extras are not added.
    """
    try:
        return _request_cost_inner(
            kind,
            body,
            block_credits=block_credits,
            page_credits=page_credits,
            rates=rates,
            max_depth=max_depth,
        )
    except Exception as exc:
        logger.warning("firecrawl proxy body rejected type=%s", type(exc).__name__)
        return b"", 0, "invalid_body"


def _request_cost_inner(
    kind: str,
    body: bytes,
    *,
    block_credits: int,
    page_credits: int,
    rates: CostRates,
    max_depth: int,
) -> tuple[bytes, int, str | None]:
    payload, reason = _parse_object(body, max_depth=max_depth)
    if reason is not None or payload is None:
        return b"", 0, reason or "invalid_body"
    if kind == "search":
        explicit, limit_reason = _with_explicit_limit(payload, rates)
        if limit_reason is not None or explicit is None:
            return b"", 0, limit_reason or "option_rejected"
        forwarded = _dump_object(explicit)
        priced, priced_reason = _parse_object(forwarded, max_depth=max_depth)
        if priced_reason is not None or priced is None or priced.get("limit") != explicit["limit"]:
            return b"", 0, priced_reason or "invalid_body"
        cost, cost_reason = _search_credits(
            priced,
            block_credits=block_credits,
            page_credits=page_credits,
            rates=rates,
        )
        if cost_reason is not None or cost <= 0:
            return b"", 0, cost_reason
        return forwarded, cost, None
    cost, cost_reason = _page_cost(
        payload,
        allowed=_SCRAPE_KEYS,
        scrape=True,
        page_credits=page_credits,
        rates=rates,
        stop_on_zero_base=True,
    )
    if cost_reason is not None or page_credits <= 0 or cost <= 0:
        return b"", 0, cost_reason
    return body, cost, None


class _JsonNull:
    """JSON ``null``. Distinct from a present value that is not a credit number."""


def _pick_credit(fields: Mapping[str, int | None]) -> tuple[bool, int | None]:
    for name in _CREDIT_KEYS:
        if name in fields:
            return True, fields[name]
    return False, None


def _ascii_digit(ch: int) -> bool:
    return 48 <= ch <= 57


def _ascii_alnum(ch: int) -> bool:
    return _ascii_digit(ch) or 65 <= ch <= 90 or 97 <= ch <= 122


def _ascii_hex(ch: int) -> bool:
    return _ascii_digit(ch) or 65 <= ch <= 70 or 97 <= ch <= 102


def _is_closer(ch: int, end: int) -> bool:
    if end == _CLOSE_OBJECT:
        return ch == _CLOSE_OBJECT
    return ch == _CLOSE_ARRAY


def _pop_container(closers: bytearray, phases: bytearray) -> None:
    closers.pop()
    phases.pop()
    if phases:
        phases[-1] = _PHASE_COMMA


def _utf8_cp(data: memoryview, i: int, n: int) -> tuple[int, int]:
    """One UTF-8 code point at ``i``. Rejects overlong sequences and surrogates."""
    b0 = data[i]
    if b0 <= 0x7F:
        return b0, i + 1
    if 0xC2 <= b0 <= 0xDF:
        if i + 1 >= n:
            raise ValueError("string")
        b1 = data[i + 1]
        if b1 < 0x80 or b1 > 0xBF:
            raise ValueError("string")
        return ((b0 & 0x1F) << 6) | (b1 & 0x3F), i + 2
    if 0xE0 <= b0 <= 0xEF:
        if i + 2 >= n:
            raise ValueError("string")
        b1 = data[i + 1]
        b2 = data[i + 2]
        if b1 < 0x80 or b1 > 0xBF or b2 < 0x80 or b2 > 0xBF:
            raise ValueError("string")
        if (b0 == 0xE0 and b1 < 0xA0) or (b0 == 0xED and b1 >= 0xA0):
            raise ValueError("string")
        cp = ((b0 & 0x0F) << 12) | ((b1 & 0x3F) << 6) | (b2 & 0x3F)
        return cp, i + 3
    if 0xF0 <= b0 <= 0xF4:
        if i + 3 >= n:
            raise ValueError("string")
        b1 = data[i + 1]
        b2 = data[i + 2]
        b3 = data[i + 3]
        if b1 < 0x80 or b1 > 0xBF or b2 < 0x80 or b2 > 0xBF or b3 < 0x80 or b3 > 0xBF:
            raise ValueError("string")
        if (b0 == 0xF0 and b1 < 0x90) or (b0 == 0xF4 and b1 >= 0x90):
            raise ValueError("string")
        cp = ((b0 & 0x07) << 18) | ((b1 & 0x3F) << 12) | ((b2 & 0x3F) << 6) | (b3 & 0x3F)
        return cp, i + 4
    raise ValueError("string")


def _hex4_ready(data: memoryview, i: int, n: int) -> bool:
    if i + 4 > n:
        return False
    for index in range(i, i + 4):
        if not _ascii_hex(data[index]):
            return False
    return True


def _digits_to_int(digits: bytes | bytearray) -> int:
    value = 0
    for dig in digits:
        value = value * 10 + dig - 48
    return value


def _credit_from_span(data: memoryview, start: int, end: int, *, max_reported: int) -> int | None:
    """Billable credits for one JSON number, or None to keep the reservation.

    ``0``, ``0.0``, and ``0e5`` stay 0, including a zero mantissa with an
    extreme exponent. Any other finite non-negative value rounds up, so a tiny
    positive such as ``1e-999`` bills 1. A value at or above ``max_reported``,
    or a positive magnitude of at least ``10**19``, saturates at
    ``max_reported``. A hugely negative exponent is still a tiny positive and
    bills 1. The exponent's significant digit length is used; that text is not
    passed to ``int()``. Only the first ``_CREDIT_KEEP_DIGITS`` significant
    digits are materialized. A leading minus stays fail-closed.
    """
    if start >= end or data[start] == ord("-"):
        return None
    zero = ord("0")
    i = start
    if i >= end or not _ascii_digit(data[i]):
        return None
    int_start = i
    if data[i] == zero:
        i += 1
        if i < end and _ascii_digit(data[i]):
            return None
    else:
        while i < end and _ascii_digit(data[i]):
            i += 1
    int_end = i
    frac_start = i
    frac_end = i
    if i < end and data[i] == ord("."):
        i += 1
        frac_start = i
        while i < end and _ascii_digit(data[i]):
            i += 1
        frac_end = i
        if frac_end == frac_start:
            return None
    exp_sign = 0
    exp_start = i
    exp_end = i
    if i < end and data[i] in (ord("e"), ord("E")):
        i += 1
        if i < end and data[i] == ord("+"):
            exp_sign = 1
            i += 1
        elif i < end and data[i] == ord("-"):
            exp_sign = -1
            i += 1
        elif i < end and _ascii_digit(data[i]):
            exp_sign = 1
        else:
            return None
        exp_start = i
        while i < end and _ascii_digit(data[i]):
            i += 1
        exp_end = i
        if exp_end == exp_start:
            return None
    if i != end:
        return None

    kept = bytearray()
    n_sig = 0
    tail_nonzero = False
    started = False

    def take(dig: int) -> None:
        nonlocal started, n_sig, tail_nonzero
        if not started:
            if dig == zero:
                return
            started = True
        n_sig += 1
        if len(kept) < _CREDIT_KEEP_DIGITS:
            kept.append(dig)
        elif dig != zero:
            tail_nonzero = True

    for index in range(int_start, int_end):
        take(data[index])
    for index in range(frac_start, frac_end):
        take(data[index])
    if not started:
        return 0

    exponent = 0
    if exp_sign != 0:
        exp_sig = 0
        seen_exp = False
        for index in range(exp_start, exp_end):
            if data[index] != zero:
                seen_exp = True
            if seen_exp:
                exp_sig += 1
                if exp_sig > _HUGE_EXPONENT_DIGITS:
                    if exp_sign < 0:
                        return 1
                    return max_reported
        index = exp_start
        while index < exp_end and data[index] == zero:
            index += 1
        while index < exp_end:
            exponent = exponent * 10 + (data[index] - 48)
            index += 1
        if exp_sign < 0:
            exponent = -exponent

    frac_len = frac_end - frac_start
    scale = exponent - frac_len
    # 10**19 is above SQLite's signed 64-bit max. max_reported above that max
    # is rejected when settings load, so this magnitude saturates.
    if n_sig - 1 + scale < 0:
        return 1
    if n_sig - 1 + scale >= _SATURATE_LOG10:
        return max_reported
    if scale >= 0:
        value = _digits_to_int(kept) * 10**scale
        if value >= max_reported:
            return max_reported
        return value
    int_len = n_sig + scale
    if int_len > len(kept):
        return max_reported
    integer = _digits_to_int(kept[:int_len])
    fractional = tail_nonzero or any(digit != zero for digit in kept[int_len:])
    billed = integer + 1 if fractional else integer
    if billed >= max_reported:
        return max_reported
    if billed < 1:
        return 1
    return billed


class _UsageScan:
    """Read usage keys without building scraped objects.

    ``json.loads`` raises ``ValueError`` on a 5,000-digit integer and
    ``RecursionError`` on a deep result. Both happen after Firecrawl has already
    accepted the call. This walks the response bytes for ``creditsUsed`` /
    ``credits_used`` / ``creditUsed`` on the top object, or on a top-level
    ``data`` object, and validates every other value iteratively. The body is
    not decoded to ``str``. A usage number is not copied whole.
    """

    def __init__(self, body: bytes, *, max_reported: int) -> None:
        self.data = memoryview(body)
        self.n = len(body)
        self.i = 0
        self.max_reported = max_reported

    def credit(self) -> int | None:
        top, nested = self._object(capture_data=True)
        self._skip_ws()
        if self.i != self.n:
            raise ValueError("trailing")
        found, number = _pick_credit(top)
        if found:
            return number
        _found, number = _pick_credit(nested)
        return number

    def _object(self, *, capture_data: bool) -> tuple[dict[str, int | None], dict[str, int | None]]:
        if self._peek() != ord("{"):
            raise ValueError("object")
        self.i += 1
        fields: dict[str, int | None] = {}
        nested: dict[str, int | None] = {}
        if self._peek() == ord("}"):
            self.i += 1
            return fields, nested
        while True:
            key = self._read_interesting_key()
            if self._peek() != ord(":"):
                raise ValueError("colon")
            self.i += 1
            if key in _CREDIT_KEYS:
                self._store_credit(fields, key)
            elif capture_data and key == "data":
                nested = self._data_fields()
            else:
                self._skip_value()
            ch = self._peek()
            if ch == ord(","):
                self.i += 1
                if self._peek() == ord("}"):
                    raise ValueError("comma")
                continue
            if ch == ord("}"):
                self.i += 1
                return fields, nested
            raise ValueError("object")

    def _store_credit(self, fields: dict[str, int | None], key: str) -> None:
        parsed = self._parse_usage_value()
        if isinstance(parsed, _JsonNull):
            fields.pop(key, None)
            return
        fields[key] = parsed

    def _data_fields(self) -> dict[str, int | None]:
        if self._peek() != ord("{"):
            self._skip_value()
            return {}
        fields, _nested = self._object(capture_data=False)
        return fields

    def _parse_usage_value(self) -> int | None | _JsonNull:
        ch = self._peek()
        if ch == ord('"'):
            self._skip_string()
            return None
        if ch in (ord("{"), ord("[")):
            self._skip_container()
            return None
        if ch == ord("t"):
            self._consume(b"true")
            return None
        if ch == ord("f"):
            self._consume(b"false")
            return None
        if ch == ord("n"):
            self._consume(b"null")
            return _JsonNull()
        if ch == ord("-") or _ascii_digit(ch):
            start, end = self._scan_number()
            return _credit_from_span(self.data, start, end, max_reported=self.max_reported)
        raise ValueError("value")

    def _skip_value(self) -> None:
        if self._peek() in (ord("{"), ord("[")):
            self._skip_container()
            return
        self._skip_scalar()

    def _skip_scalar(self) -> None:
        ch = self._peek()
        if ch == ord('"'):
            self._skip_string()
            return
        if ch == ord("t"):
            self._consume(b"true")
            return
        if ch == ord("f"):
            self._consume(b"false")
            return
        if ch == ord("n"):
            self._consume(b"null")
            return
        if ch == ord("-") or _ascii_digit(ch):
            self._scan_number()
            return
        raise ValueError("value")

    def _read_interesting_key(self) -> str | None:
        """A short object key, or None when it cannot name a credit or ``data``.

        The span is validated either way. Only a span short enough to be
        ``credits_used`` or ``data`` is compared, and only an escaped span is
        decoded. Longer keys cannot match and are not copied.
        """
        if self._peek() != ord('"'):
            raise ValueError("key")
        start = self.i
        self._skip_string()
        raw_len = self.i - start - 2
        if raw_len > _MAX_INTERESTING_KEY_RAW:
            return None
        content = start + 1
        content_end = self.i - 1
        data = self.data
        escaped = False
        for index in range(content, content_end):
            if data[index] == ord("\\"):
                escaped = True
                break
        if escaped:
            self.i = start
            return self._decode_string()
        if raw_len == len(_DATA_KEY_BYTES) and self._match_at(content, _DATA_KEY_BYTES):
            return "data"
        for raw, name in _CREDIT_KEY_BYTES:
            if raw_len == len(raw) and self._match_at(content, raw):
                return name
        return None

    def _match_at(self, start: int, literal: bytes) -> bool:
        end = start + len(literal)
        if end > self.n:
            return False
        data = self.data
        for offset, expected in enumerate(literal):
            if data[start + offset] != expected:
                return False
        return True

    def _skip_container(self) -> None:
        """Validate one array or object without building it.

        Closers and phases live in two bytearrays, so a deep body does not
        keep a Python object per nesting level. Keys inside the container are
        validated by ``_skip_string`` and are not decoded. The grammar rejects
        trailing commas, mismatched closers, and bare words.
        """
        opener = self._peek()
        if opener not in (ord("{"), ord("[")):
            raise ValueError("container")
        self.i += 1
        closers = bytearray()
        phases = bytearray()
        if opener == ord("{"):
            closers.append(_CLOSE_OBJECT)
            phases.append(_PHASE_KEY)
        else:
            closers.append(_CLOSE_ARRAY)
            phases.append(_PHASE_VALUE)
        while closers:
            end = closers[-1]
            phase = phases[-1]
            if phase == _PHASE_KEY:
                ch = self._peek()
                if _is_closer(ch, end):
                    self.i += 1
                    _pop_container(closers, phases)
                    continue
                if ch != ord('"'):
                    raise ValueError("key")
                self._skip_string()
                phases[-1] = _PHASE_COLON
                continue
            if phase == _PHASE_COLON:
                if self._peek() != ord(":"):
                    raise ValueError("colon")
                self.i += 1
                phases[-1] = _PHASE_VALUE
                continue
            if phase == _PHASE_VALUE:
                ch = self._peek()
                if end == _CLOSE_ARRAY and ch == ord("]"):
                    self.i += 1
                    _pop_container(closers, phases)
                    continue
                if ch == ord("{"):
                    self.i += 1
                    closers.append(_CLOSE_OBJECT)
                    phases.append(_PHASE_KEY)
                    continue
                if ch == ord("["):
                    self.i += 1
                    closers.append(_CLOSE_ARRAY)
                    phases.append(_PHASE_VALUE)
                    continue
                self._skip_scalar()
                phases[-1] = _PHASE_COMMA
                continue
            ch = self._peek()
            if ch == ord(","):
                self.i += 1
                if _is_closer(self._peek(), end):
                    raise ValueError("comma")
                phases[-1] = _PHASE_KEY if end == _CLOSE_OBJECT else _PHASE_VALUE
                continue
            if _is_closer(ch, end):
                self.i += 1
                _pop_container(closers, phases)
                continue
            raise ValueError("container")

    def _skip_string(self) -> None:
        data = self.data
        n = self.n
        i = self.i
        quote = ord('"')
        if i >= n or data[i] != quote:
            raise ValueError("string")
        i += 1
        while i < n:
            b = data[i]
            if b == quote:
                self.i = i + 1
                return
            if b == ord("\\"):
                if i + 1 >= n:
                    raise ValueError("string")
                esc = data[i + 1]
                if esc == ord("u"):
                    if not _hex4_ready(data, i + 2, n):
                        raise ValueError("escape")
                    i += 6
                    continue
                if esc not in _STRING_ESCAPES:
                    raise ValueError("escape")
                i += 2
                continue
            if b < 0x20:
                raise ValueError("string")
            if b < 0x80:
                i += 1
                continue
            _cp, i = _utf8_cp(data, i, n)
        raise ValueError("string")

    def _decode_string(self) -> str:
        if self._peek() != ord('"'):
            raise ValueError("string")
        self.i += 1
        parts: list[str] = []
        data = self.data
        n = self.n
        while self.i < n:
            b = data[self.i]
            self.i += 1
            if b == ord('"'):
                return "".join(parts)
            if b == ord("\\"):
                if self.i >= n:
                    raise ValueError("escape")
                esc = data[self.i]
                self.i += 1
                mapped = _STRING_ESCAPES.get(esc)
                if mapped is not None:
                    parts.append(mapped)
                    continue
                if esc != ord("u"):
                    raise ValueError("escape")
                parts.append(self._unicode_escape())
                continue
            if b < 0x20:
                raise ValueError("string")
            if b < 0x80:
                parts.append(chr(b))
                continue
            self.i -= 1
            cp, self.i = _utf8_cp(data, self.i, n)
            parts.append(chr(cp))
        raise ValueError("string")

    def _unicode_escape(self) -> str:
        code = self._hex4()
        if 0xD800 <= code <= 0xDBFF and self._match_at(self.i, b"\\u"):
            mark = self.i
            self.i += 2
            try:
                low = self._hex4()
            except ValueError:
                self.i = mark
                return chr(code)
            if 0xDC00 <= low <= 0xDFFF:
                code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                return chr(code)
            self.i = mark
        return chr(code)

    def _hex4(self) -> int:
        data = self.data
        i = self.i
        if i + 4 > self.n:
            raise ValueError("escape")
        value = 0
        for _ in range(4):
            b = data[i]
            if 48 <= b <= 57:
                digit = b - 48
            elif 65 <= b <= 70:
                digit = b - 55
            elif 97 <= b <= 102:
                digit = b - 87
            else:
                raise ValueError("escape")
            value = (value << 4) | digit
            i += 1
        self.i = i
        return value

    def _scan_number(self) -> tuple[int, int]:
        data = self.data
        n = self.n
        i = self.i
        start = i
        if i < n and data[i] == ord("-"):
            i += 1
        if i >= n or not _ascii_digit(data[i]):
            raise ValueError("number")
        if data[i] == ord("0"):
            i += 1
        else:
            while i < n and _ascii_digit(data[i]):
                i += 1
        if i < n and data[i] == ord("."):
            i += 1
            frac = i
            while i < n and _ascii_digit(data[i]):
                i += 1
            if i == frac:
                raise ValueError("number")
        if i < n and data[i] in (ord("e"), ord("E")):
            i += 1
            if i < n and data[i] in (ord("+"), ord("-")):
                i += 1
            exp = i
            while i < n and _ascii_digit(data[i]):
                i += 1
            if i == exp:
                raise ValueError("number")
        if i == start:
            raise ValueError("number")
        self.i = i
        return start, i

    def _consume(self, literal: bytes) -> None:
        self._skip_ws()
        end = self.i + len(literal)
        if end > self.n or not self._match_at(self.i, literal):
            raise ValueError("literal")
        if end < self.n:
            nxt = self.data[end]
            if _ascii_alnum(nxt) or nxt == ord("_"):
                raise ValueError("literal")
        self.i = end

    def _skip_ws(self) -> None:
        data = self.data
        n = self.n
        i = self.i
        while i < n and data[i] in _JSON_WS:
            i += 1
        self.i = i

    def _peek(self) -> int:
        self._skip_ws()
        if self.i >= self.n:
            raise ValueError("truncated")
        return self.data[self.i]


def _log_usage_unreadable() -> None:
    logger.warning("firecrawl credit reconcile reason=usage_unreadable")


def _reported_credits(body: bytes, *, max_reported: int) -> int | None:
    """Usage figure, or None when the body has no billable usage field.

    The body is scanned as UTF-8 bytes. It is not decoded to ``str``, and a
    usage number is not copied whole. A body that is not one JSON object, or
    whose skipped values are not valid JSON, is logged with a fixed reason.
    The caller then keeps the reserved amount. A positive usage number rounds
    up and is clamped to ``max_reported``. Scraped content is not built into
    objects.
    """
    try:
        number = _UsageScan(body, max_reported=max_reported).credit()
    except (ValueError, RecursionError, TypeError, OverflowError):
        _log_usage_unreadable()
        return None
    if number is None:
        return None
    if number > max_reported:
        return max_reported
    return number


@dataclass(frozen=True)
class _PendingBill:
    """Unwritten bill for one reservation.

    ``reported is None`` means the later retry bills the reserved credit.
    A number is the effective bill captured with the cap then in force.
    Admission, immediate retries, and reconcile replay use that stored number,
    so a later lower cap does not reduce it. ``reserved_credits`` is already
    in monthly usage. Admission adds only the positive difference for
    ``month_key``.

    A process restart during an unresolved settlement leaves the row
    ``reserved`` at its reserved credit. That is conservative: no credit leak,
    and only the delta above the reserved credit stays unbilled.
    """

    reported: int | None
    reserved_credits: int
    month_key: str


# Lock order, never inverted:
# 1. per-database reconcile lock (the reconcile pass only; admission does not take it)
# 2. _pending_lock
# 3. SQLite connection and BEGIN IMMEDIATE
#
# Admission and each immediate settlement attempt share one deadline: the
# configured SQLite timeout. The pending lock is acquired with the time left,
# then SQLite waits only for what remains. Admission that misses the deadline
# returns 503 and does not reserve. A settlement that misses it leaves the
# pending entry for reconcile.
#
# The pending lock stays held across that SQLite call. Settlement therefore
# cannot commit and drop an entry between the owed read and reserve_usage, and
# the entry is removed in the same critical section as the commit. The hold
# cannot outlast the deadline. The lock is not held across upstream HTTP or
# retry sleeps. Reconciliation acquires (2) with the time left in its own
# budget; if that wait would pass the deadline, the pass ends.
_pending_lock = threading.Lock()
_pending_reconcile: dict[tuple[str, int], _PendingBill] = {}
# One captured amount per database and month whose total cannot fit in a
# SQLite integer. Retries do not add rows. Admission for that month fails
# closed. Other months do not count the amount, and it is not a pending retry.
_blocked_months: dict[tuple[str, str], int] = {}
_reconcile_guard = threading.Lock()
_reconcile_locks: dict[str, threading.Lock] = {}


def _db_key(db_path: Path) -> str:
    return str(db_path.resolve())


def _reset_pending_reconcile() -> None:
    with _pending_lock:
        _pending_reconcile.clear()
        _blocked_months.clear()
    with _reconcile_guard:
        _reconcile_locks.clear()


def _pending_count_unlocked(db_path: Path) -> int:
    """Pending retries for this database. Caller holds the lock. Blocked months are not included."""
    wanted = _db_key(db_path)
    return sum(1 for stored, _reservation_id in _pending_reconcile if stored == wanted)


def _pending_count(db_path: Path) -> int:
    with _pending_lock:
        return _pending_count_unlocked(db_path)


def _pending_owed_unlocked(db_path: Path, month_key: str) -> int:
    """Sum of known increases for this database and month. Caller holds the lock.

    A missing report owes nothing: the reserved credit is already in the ledger.
    ``reported`` is the effective bill from capture time, so a later lower cap
    is not applied. ``owed = max(0, reported - reserved_credits)``. A month
    blocked for overflow is not included; admission refuses that month itself.
    """
    wanted = _db_key(db_path)
    total = 0
    for (stored, _reservation_id), entry in _pending_reconcile.items():
        if stored != wanted or entry.month_key != month_key or entry.reported is None:
            continue
        increase = entry.reported - entry.reserved_credits
        if increase > 0:
            total += increase
    return total


def _month_blocked_unlocked(db_path: Path, month_key: str) -> bool:
    """True when this month's bill cannot be stored. Caller holds the lock."""
    return (_db_key(db_path), month_key) in _blocked_months


def _block_month_unlocked(db_path: Path, month_key: str, amount: int) -> None:
    """Remember one unrepresentable month. Caller holds the lock.

    One entry per database and month, keeping the larger captured amount.
    The map does not grow when the same month overflows again.
    """
    key = (_db_key(db_path), month_key)
    current = _blocked_months.get(key)
    if current is None or amount > current:
        _blocked_months[key] = amount


def _forget_pending(reservation_id: int, db_path: Path) -> None:
    with _pending_lock:
        _pending_reconcile.pop((_db_key(db_path), reservation_id), None)


def _remember_pending(
    reservation_id: int,
    reported: int | None,
    db_path: Path,
    *,
    reserved_credits: int,
    month_key: str,
) -> None:
    """Remember a bill that could not be written. Always inserts.

    The pending cap gates admission in ``proxy_request``. It does not drop an
    entry here, so requests already in flight can sit above the cap.
    ``_bill_success`` inserts before the first settlement attempt.

    A process restart in the middle of an unresolved settlement leaves the row
    ``reserved`` at its reserved credit. That is conservative: there is no
    credit leak, and only the delta above the reserved credit is unbilled.
    ``reported is None`` means the later retry bills that reserved credit.
    """
    with _pending_lock:
        _pending_reconcile[(_db_key(db_path), reservation_id)] = _PendingBill(
            reported=reported,
            reserved_credits=reserved_credits,
            month_key=month_key,
        )


def _reconcile_lock(db_key: str) -> threading.Lock:
    with _reconcile_guard:
        lock = _reconcile_locks.get(db_key)
        if lock is None:
            lock = threading.Lock()
            _reconcile_locks[db_key] = lock
        return lock


def _sleep_retry(sleep: Callable[[float], None], retry_ms: int) -> None:
    try:
        sleep(retry_ms / 1000.0)
    except Exception:
        logger.warning("firecrawl credit reconcile reason=settle_retry_sleep")


def _settle_locked(
    reservation_id: int,
    *,
    reported: int | None,
    max_reported: int,
    db_path: Path,
    lock_wait_s: float | None = None,
    rotate_on_failure: bool = False,
    pending_retry: bool = False,
    lock_timeout_s: float | None = None,
    budget_deadline: float | None = None,
    clock: Callable[[], float] | None = None,
) -> SettleOutcome | None:
    """Settle one row and drop it under the pending lock when the write is done.

    Caller must not hold ``_pending_lock``. ``None`` means the pending lock was
    not acquired before ``lock_timeout_s``; the reconcile pass ends and the row
    is not rotated. On failure, a reconcile attempt moves the entry to the back
    of the map, including when settle raises. Removal runs in ``finally`` so a
    success is dropped even if a later step raises.
    """
    key = (_db_key(db_path), reservation_id)
    if lock_timeout_s is None:
        _pending_lock.acquire()
    else:
        timeout = 0.0 if lock_timeout_s < 0 else lock_timeout_s
        if not _pending_lock.acquire(timeout=timeout):
            return None
    outcome = SettleOutcome.FAILED
    try:
        if budget_deadline is not None:
            sample = time.monotonic() if clock is None else clock()
            left = budget_deadline - sample
            lock_wait_s = 0.0 if left < 0 else left
        if rotate_on_failure:
            current = _pending_reconcile.get(key)
            if current is None:
                outcome = SettleOutcome.NOT_RESERVED
                return outcome
            reported = current.reported
        # ``reported`` is the effective bill from capture time. A later lower
        # cap must not reduce a charge already queued for retry.
        bill_cap = max_reported
        if reported is not None and reported > bill_cap:
            bill_cap = reported
        try:
            outcome = settle_reservation_outcome(
                reservation_id,
                reported=reported,
                max_reported=bill_cap,
                db_path=db_path,
                lock_wait_s=lock_wait_s,
            )
        except Exception:
            if pending_retry:
                logger.warning("firecrawl credit reconcile reason=settle_pending_retry_failed")
            else:
                logger.warning("firecrawl credit reconcile reason=settle_failed")
            outcome = SettleOutcome.FAILED
        return outcome
    finally:
        try:
            if outcome is SettleOutcome.OVERFLOW:
                current = _pending_reconcile.get(key)
                if current is not None:
                    amount = current.reserved_credits if current.reported is None else current.reported
                    _block_month_unlocked(db_path, current.month_key, amount)
                _pending_reconcile.pop(key, None)
            elif outcome is not SettleOutcome.FAILED:
                _pending_reconcile.pop(key, None)
            elif rotate_on_failure:
                moved = _pending_reconcile.pop(key, None)
                if moved is not None:
                    _pending_reconcile[key] = moved
        finally:
            _pending_lock.release()


def _settle_with_retries(
    reservation_id: int,
    *,
    reported: int | None,
    max_reported: int,
    db_path: Path,
    attempts: int,
    retry_ms: int,
    sleep: Callable[[float], None],
) -> SettleOutcome:
    """Retry one bill. Each attempt has one SQLite-timeout deadline.

    The pending-lock wait and the SQLite wait both come out of that deadline.
    A miss leaves the pending entry in place. ``OVERFLOW`` is not retried.
    """
    last = SettleOutcome.FAILED
    tries = attempts if attempts > 0 else 1
    for attempt in range(tries):
        seconds, reason = sqlite_timeout_s()
        if reason is not None:
            last = SettleOutcome.FAILED
        else:
            deadline = time.monotonic() + float(seconds)
            remaining = deadline - time.monotonic()
            if remaining < 0:
                remaining = 0.0
            result = _settle_locked(
                reservation_id,
                reported=reported,
                max_reported=max_reported,
                db_path=db_path,
                lock_timeout_s=remaining,
                budget_deadline=deadline,
            )
            if result is None or result is SettleOutcome.FAILED:
                last = SettleOutcome.FAILED
            else:
                return result
        if attempt + 1 < tries:
            _sleep_retry(sleep, retry_ms)
    return last


def _finalize_reserved(
    reservation_id: int,
    *,
    db_path: Path,
    attempts: int,
    retry_ms: int,
    sleep: Callable[[float], None],
) -> bool:
    tries = attempts if attempts > 0 else 1
    for attempt in range(tries):
        try:
            if finalize_reservation(reservation_id, db_path=db_path):
                return True
        except Exception:
            logger.warning("firecrawl credit reconcile reason=finalize_failed")
        if attempt + 1 < tries:
            _sleep_retry(sleep, retry_ms)
    return False


def _retry_pending_settlements(
    *,
    db_path: Path,
    max_reported: int,
    batch: int,
    budget_ms: int,
    clock: Callable[[], float] | None = None,
) -> None:
    """Retry unsettled rows for one database. Never sleeps and never raises.

    One pass runs at a time per database; a second caller skips. Each attempted
    entry is tried once. A failure, including an exception, moves that entry
    to the back of this database's order, so a stuck head cannot skip later
    rows. When the time budget allows a full batch, every pending entry is
    attempted within ``ceil(n / batch)`` passes. The pass stops after
    ``batch`` entries or when ``budget_ms`` has elapsed. Waiting for the
    pending lock counts against that budget. If the lock is not acquired in
    time, the pass ends and that row is not rotated. After the lock is held,
    the SQLite wait is the budget still left. ``reported is None`` settles at
    the reserved credit.
    """
    try:
        db_key = _db_key(db_path)
        lock = _reconcile_lock(db_key)
        if not lock.acquire(blocking=False):
            return
        try:
            now = time.monotonic if clock is None else clock
            started = now()
            deadline = started + (budget_ms / 1000.0)
            remaining = deadline - started
            if remaining < 0:
                remaining = 0.0
            if not _pending_lock.acquire(timeout=remaining):
                return
            try:
                pending_ids = [
                    reservation_id for (stored, reservation_id) in _pending_reconcile if stored == db_key
                ]
            finally:
                _pending_lock.release()
            attempted = 0
            for reservation_id in pending_ids:
                if attempted >= batch:
                    break
                current = now()
                if current >= deadline:
                    break
                remaining = deadline - current
                if remaining < 0:
                    remaining = 0.0
                result = _settle_locked(
                    reservation_id,
                    reported=None,
                    max_reported=max_reported,
                    db_path=db_path,
                    rotate_on_failure=True,
                    pending_retry=True,
                    lock_timeout_s=remaining,
                    budget_deadline=deadline,
                    clock=now,
                )
                if result is None:
                    break
                attempted += 1
        finally:
            lock.release()
    except Exception:
        logger.warning("firecrawl credit reconcile reason=settle_pending_retry_failed")


def _bill_success(
    reservation_id: int,
    *,
    reported: int | None,
    max_reported: int,
    db_path: Path,
    attempts: int,
    retry_ms: int,
    sleep: Callable[[float], None],
    reserved_credits: int,
    month_key: str,
) -> None:
    """Bill a successful upstream call.

    The known charge is registered under the pending lock before the first
    settlement attempt, so admission counts it during retry backoff. The stored
    figure is the effective bill at capture: ``reported`` clamped to the
    ``max_reported`` then in force. Admission and later retries use that stored
    figure, so a lower cap in the same process does not reduce it. A missing
    report is stored with nothing owed. The pending cap is an admission gate
    only; this insert may sit above it.

    A transient settle failure is retried with the same reported amount. When
    that amount is missing, the reserved credit is the bill. When the bill
    still cannot be written, including when both settle and finalize fail, the
    row stays ``reserved`` and the entry stays for a later request. An already
    billed or void row is left unchanged. A successful settle drops the entry
    under the same lock as the commit, and again in ``finally`` if a later
    step raises.

    A process restart in the middle of an unresolved settlement leaves the row
    ``reserved`` at its reserved credit. That is conservative: there is no
    credit leak, and only the delta above the reserved credit is unbilled.
    """
    effective = reported
    if effective is not None and effective > max_reported:
        effective = max_reported
    _remember_pending(
        reservation_id,
        effective,
        db_path,
        reserved_credits=reserved_credits,
        month_key=month_key,
    )
    outcome = SettleOutcome.FAILED
    try:
        outcome = _settle_with_retries(
            reservation_id,
            reported=effective,
            max_reported=max_reported,
            db_path=db_path,
            attempts=attempts,
            retry_ms=retry_ms,
            sleep=sleep,
        )
        if outcome is not SettleOutcome.FAILED:
            return
        if reported is None and _finalize_reserved(
            reservation_id,
            db_path=db_path,
            attempts=attempts,
            retry_ms=retry_ms,
            sleep=sleep,
        ):
            outcome = SettleOutcome.SETTLED
            return
        logger.warning("firecrawl credit reconcile reason=settle_unresolved")
    except Exception:
        logger.warning("firecrawl credit reconcile reason=settle_failed")
    finally:
        if outcome is not SettleOutcome.FAILED:
            _forget_pending(reservation_id, db_path)


def proxy_request(
    *,
    method: str,
    target: str,
    headers: Mapping[str, str],
    body: bytes,
    client: httpx.Client | None = None,
    now_ms: int | None = None,
    sleep: Callable[[float], None] | None = None,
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
    sleeper = time.sleep if sleep is None else sleep
    path = usage_db_path()
    _retry_pending_settlements(
        db_path=path,
        max_reported=rates.max_reported,
        batch=limits.settle_reconcile_batch,
        budget_ms=limits.settle_reconcile_budget_ms,
    )
    run_key, run_error = _run_key_from_headers(headers)
    if run_error is not None:
        return _json_body(400, {"ok": False, "error": run_error})
    forwarded, credits, cost_error = _request_cost(
        kind,
        body,
        block_credits=settings.credits_search,
        page_credits=settings.credits_scrape,
        rates=rates,
        max_depth=limits.max_json_depth,
    )
    if cost_error is not None:
        return _json_body(400, {"ok": False, "error": "bad_request", "reason": cost_error})
    if credits > 0 and len(forwarded) > limits.max_request_bytes:
        return _json_body(413, {"ok": False, "error": "request_too_large"})
    stamp = now_ms if now_ms is not None else int(time.time() * 1000)
    pool = hermes_key_pool()
    if not pool:
        return _json_body(503, {"ok": False, "error": "no_upstream_key"})
    available = keys_not_cooling(pool, db_path=path, now_ms=stamp)
    if not available:
        return _json_body(429, {"ok": False, "error": "keys_exhausted"})
    try:
        month = usage_month_key(stamp)
    except (OverflowError, OSError, ValueError):
        month = None
    # One deadline for this admission's pending-lock waits, including the
    # backlog read, and for the SQLite wait. See the note on _pending_lock.
    deadline = time.monotonic() + float(_lock_s)
    remaining = deadline - time.monotonic()
    if remaining < 0:
        remaining = 0.0
    if not _pending_lock.acquire(timeout=remaining):
        return _json_body(503, {"ok": False, "error": "settle_busy"})
    blocked_month = False
    admission_busy = False
    backlog_full = False
    reserved: dict[str, Any] = {"ok": False, "reason": "write_failed"}
    try:
        if _pending_count_unlocked(path) >= limits.settle_pending_max:
            backlog_full = True
        elif month is not None and _month_blocked_unlocked(path, month):
            blocked_month = True
        else:
            left = deadline - time.monotonic()
            if left <= 0:
                admission_busy = True
            else:
                owed = 0 if month is None else _pending_owed_unlocked(path, month)
                reserved = reserve_usage(
                    run_key,
                    credits=credits,
                    db_path=path,
                    now_ms=stamp,
                    pending_owed=owed,
                    lock_wait_s=left,
                )
    finally:
        _pending_lock.release()
    if backlog_full:
        return _json_body(503, {"ok": False, "error": "settle_backlog_full"})
    if blocked_month:
        return _json_body(402, {"ok": False, "error": "credit_cap", "reason": "monthly_cap"})
    if admission_busy:
        return _json_body(503, {"ok": False, "error": "settle_busy"})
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
    reserved_credits = reserved.get("credits")
    reserved_month = reserved.get("month")
    if (
        not isinstance(reservation_id, int)
        or not isinstance(reserved_credits, int)
        or not isinstance(reserved_month, str)
    ):
        if isinstance(reservation_id, int):
            void_reservation(reservation_id, db_path=path)
        return _json_body(503, {"ok": False, "error": "write_failed"})
    http = client or httpx.Client(trust_env=False, follow_redirects=False)
    owns_client = client is None
    secrets_to_hide = [token, *pool]
    try:
        for upstream_key in available:
            outcome = _call_upstream(
                http,
                url=f"{limits.upstream_url}{parsed.path}",
                body=forwarded,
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
                    _bill_success(
                        reservation_id,
                        reported=None,
                        max_reported=rates.max_reported,
                        db_path=path,
                        attempts=limits.settle_attempts,
                        retry_ms=limits.settle_retry_ms,
                        sleep=sleeper,
                        reserved_credits=reserved_credits,
                        month_key=reserved_month,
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
                reported: int | None = None
                try:
                    reported = _reported_credits(outcome.body, max_reported=rates.max_reported)
                except Exception:
                    _log_usage_unreadable()
                    reported = None
                _bill_success(
                    reservation_id,
                    reported=reported,
                    max_reported=rates.max_reported,
                    db_path=path,
                    attempts=limits.settle_attempts,
                    retry_ms=limits.settle_retry_ms,
                    sleep=sleeper,
                    reserved_credits=reserved_credits,
                    month_key=reserved_month,
                )
                try:
                    delivered = _scrub(outcome.body, secrets_to_hide)
                except Exception:
                    _log_usage_unreadable()
                    delivered = outcome.body
                return outcome.status, {"Content-Type": outcome.content_type}, delivered
            void_reservation(reservation_id, db_path=path)
            scrubbed = _scrub(outcome.body, secrets_to_hide)
            return outcome.status, {"Content-Type": "application/json"}, scrubbed
        void_reservation(reservation_id, db_path=path)
        return _json_body(429, {"ok": False, "error": "keys_exhausted"})
    finally:
        if owns_client:
            http.close()


class _ReadBudget:
    """Idle timeout plus an absolute deadline. ``clock`` is injectable for tests."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.deadline: float | None = None
        self.idle_s = float(DEFAULT_REQUEST_LINE_TIMEOUT_S)

    def arm(self, sock: socket.socket) -> None:
        now = float(self.clock())
        if self.deadline is None:
            timeout = self.idle_s
        else:
            remaining = self.deadline - now
            if remaining <= 0:
                raise TimeoutError
            timeout = min(self.idle_s, remaining)
        if timeout <= 0:
            raise TimeoutError
        sock.settimeout(timeout)


class _BudgetSocket:
    """Socket whose reads stop at an absolute deadline, not only on an idle gap."""

    def __init__(self, sock: socket.socket, budget: _ReadBudget) -> None:
        self._sock = sock
        self.budget = budget

    def recv(self, buflen: int, flags: int = 0) -> bytes:
        self.budget.arm(self._sock)
        return self._sock.recv(buflen, flags)

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        self.budget.arm(self._sock)
        return self._sock.recv_into(buffer, nbytes, flags)

    def settimeout(self, value: float | None) -> None:
        if value is not None:
            self.budget.idle_s = float(value)

    def gettimeout(self) -> float | None:
        return self.budget.idle_s

    def makefile(
        self,
        mode: str = "r",
        buffering: int | None = None,
        *,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> Any:
        # Same shape as socket.makefile, but the raw reader is this wrapper so
        # every recv checks the deadline. The real socket's makefile would not.
        if not set(mode) <= {"r", "w", "b"}:
            raise ValueError("invalid mode")
        writing = "w" in mode
        reading = "r" in mode or not writing
        binary = "b" in mode
        rawmode = ""
        if reading:
            rawmode += "r"
        if writing:
            rawmode += "w"
        raw = socket.SocketIO(self, rawmode)  # type: ignore[arg-type]
        if buffering is None:
            buffering = -1
        if buffering < 0:
            buffering = io.DEFAULT_BUFFER_SIZE
        if buffering == 0:
            if not binary:
                raise ValueError("unbuffered streams must be binary")
            return raw
        if reading and writing:
            buffer: Any = io.BufferedRWPair(raw, raw, buffering)
        elif reading:
            buffer = io.BufferedReader(raw, buffering)
        else:
            buffer = io.BufferedWriter(raw, buffering)
        if binary:
            return buffer
        text = io.TextIOWrapper(buffer, encoding, errors, newline)
        return text

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def _loopback_client(client_address: Any) -> bool:
    if not isinstance(client_address, tuple) or not client_address:
        return False
    host = client_address[0]
    return isinstance(host, str) and host in _LOOPBACK_HOSTS


class FirecrawlProxyServer(ThreadingHTTPServer):
    """At most ``max_conns`` workers, plus a loopback-only slot for ``/healthz``."""

    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        limits: ProxyLimits,
    ) -> None:
        self.limits = limits
        self.clock: Callable[[], float] = time.monotonic
        self.request_queue_size = limits.max_conns + limits.health_reserved
        self._worker_slots = threading.BoundedSemaphore(limits.max_conns)
        self._health_slots = threading.BoundedSemaphore(limits.health_reserved)
        self._conn_role: dict[int, str] = {}
        self.inflight = 0
        self.inflight_cv = threading.Condition()
        super().__init__(server_address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        wrapped: Any = request
        if isinstance(request, socket.socket):
            wrapped = _BudgetSocket(request, _ReadBudget(self.clock))
        if not self._take(wrapped, client_address):
            self.shutdown_request(request)
            return
        try:
            super().process_request(wrapped, client_address)
        except Exception:
            self._release(wrapped)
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

    def _take(self, request: Any, client_address: Any) -> bool:
        key = id(request)
        if self._worker_slots.acquire(blocking=False):
            self._conn_role[key] = "worker"
            return True
        # The compose healthcheck connects to 127.0.0.1 inside the container.
        # Any other address stays on the worker cap and cannot hold this slot.
        if _loopback_client(client_address) and self._health_slots.acquire(blocking=False):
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
        self._responded = False
        if isinstance(self.server, FirecrawlProxyServer) and self.server.health_only(self.connection):
            self.close_connection = True
            try:
                self._health_gate()
            except TimeoutError:
                logger.warning("firecrawl proxy connection closed reason=client_timeout")
            except Exception as exc:
                self._fail_closed(exc)
            return
        super().handle()

    def handle_one_request(self) -> None:
        self._responded = False
        limits = load_proxy_limits()
        awaiting = getattr(self, "_await_next", False)
        if awaiting:
            self._arm(idle_s=limits.keepalive_idle_s, deadline_s=limits.keepalive_idle_s)
        else:
            self._arm(idle_s=limits.request_line_timeout_s, deadline_s=limits.request_deadline_s)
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
            if awaiting:
                self._arm(idle_s=limits.header_timeout_s, deadline_s=limits.request_deadline_s)
            else:
                self._arm(idle_s=limits.header_timeout_s, deadline_s=None)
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
        except Exception as exc:
            self._fail_closed(exc)

    def _arm(self, *, idle_s: int, deadline_s: int | None) -> None:
        budget = getattr(self.connection, "budget", None)
        if isinstance(budget, _ReadBudget):
            budget.idle_s = float(idle_s)
            if deadline_s is not None:
                budget.deadline = float(budget.clock()) + float(deadline_s)
            return
        self.connection.settimeout(idle_s)

    def _fail_closed(self, exc: BaseException) -> None:
        """Last resort so a body cannot escape the handler as a traceback."""
        logger.warning("firecrawl proxy handler failed type=%s", type(exc).__name__)
        self.close_connection = True
        if getattr(self, "_responded", False):
            return
        try:
            self._send(*_json_body(400, {"ok": False, "error": "bad_request"}))
        except Exception:
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _health_gate(self) -> None:
        limits = load_proxy_limits()
        self._arm(idle_s=limits.request_line_timeout_s, deadline_s=limits.request_deadline_s)
        self.raw_requestline = self.rfile.readline(65537)
        if not self.raw_requestline or len(self.raw_requestline) > 65536:
            self._send(*_json_body(503, {"ok": False, "error": "busy"}))
            return
        self._arm(idle_s=limits.header_timeout_s, deadline_s=None)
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
            self._arm(idle_s=limits.body_timeout_s, deadline_s=limits.body_deadline_s)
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
        self._responded = True
        raw = getattr(self.connection, "_sock", None)
        if isinstance(raw, socket.socket):
            raw.settimeout(float(load_proxy_limits().body_timeout_s))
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
