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
    finalize_reservation,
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
# Line plus headers, absolute. Idle timeouts still apply inside this window.
DEFAULT_REQUEST_DEADLINE_S = 20
DEFAULT_BODY_DEADLINE_S = 30
DEFAULT_MAX_JSON_DEPTH = 32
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
_STRING_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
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


def _credit_from_token(token: str) -> int | None:
    """A usage number, or None when the token cannot be billed."""
    if token.startswith("-"):
        return None
    try:
        if any(ch in token for ch in ".eE"):
            return _as_credit_int(float(token))
        return _as_credit_int(int(token))
    except (ValueError, OverflowError):
        return None


class _UsageScan:
    """Read usage keys without building scraped objects.

    ``json.loads`` raises ``ValueError`` on a 5,000-digit integer and
    ``RecursionError`` on a deep result. Both happen after Firecrawl has already
    accepted the call. This reads ``creditsUsed`` / ``credits_used`` /
    ``creditUsed`` on the top object, or on a top-level ``data`` object, and
    skips every other value with a depth counter.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.i = 0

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
        if self._peek() != "{":
            raise ValueError("object")
        self.i += 1
        fields: dict[str, int | None] = {}
        nested: dict[str, int | None] = {}
        if self._peek() == "}":
            self.i += 1
            return fields, nested
        while True:
            if self._peek() != '"':
                raise ValueError("key")
            key = self._decode_string()
            if self._peek() != ":":
                raise ValueError("colon")
            self.i += 1
            if key in _CREDIT_KEYS:
                self._store_credit(fields, key)
            elif capture_data and key == "data":
                nested = self._data_fields()
            else:
                self._skip_value()
            ch = self._peek()
            if ch == ",":
                self.i += 1
                if self._peek() == "}":
                    raise ValueError("comma")
                continue
            if ch == "}":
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
        if self._peek() != "{":
            self._skip_value()
            return {}
        fields, _nested = self._object(capture_data=False)
        return fields

    def _parse_usage_value(self) -> int | None | _JsonNull:
        ch = self._peek()
        if ch == '"':
            self._skip_string()
            return None
        if ch in "{[":
            self._skip_container()
            return None
        if ch == "t":
            self._consume("true")
            return None
        if ch == "f":
            self._consume("false")
            return None
        if ch == "n":
            self._consume("null")
            return _JsonNull()
        if ch == "-" or ch.isdigit():
            return _credit_from_token(self._scan_number())
        raise ValueError("value")

    def _skip_value(self) -> None:
        ch = self._peek()
        if ch == '"':
            self._skip_string()
            return
        if ch in "{[":
            self._skip_container()
            return
        if ch == "t":
            self._consume("true")
            return
        if ch == "f":
            self._consume("false")
            return
        if ch == "n":
            self._consume("null")
            return
        if ch == "-" or ch.isdigit():
            self._scan_number()
            return
        raise ValueError("value")

    def _skip_container(self) -> None:
        text = self.text
        i = self.i
        n = self.n
        if i >= n or text[i] not in "{[":
            raise ValueError("container")
        i += 1
        depth = 1
        in_string = False
        escape = False
        while i < n and depth:
            ch = text[i]
            i += 1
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
            elif ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
        if depth != 0:
            raise ValueError("container")
        self.i = i

    def _skip_string(self) -> None:
        text = self.text
        n = self.n
        i = self.i
        if i >= n or text[i] != '"':
            raise ValueError("string")
        i += 1
        while i < n:
            ch = text[i]
            if ch == '"':
                self.i = i + 1
                return
            if ch == "\\":
                if i + 1 >= n:
                    raise ValueError("string")
                esc = text[i + 1]
                if esc == "u":
                    hexdigits = text[i + 2 : i + 6]
                    if len(hexdigits) != 4 or any(item not in "0123456789abcdefABCDEF" for item in hexdigits):
                        raise ValueError("escape")
                    i += 6
                    continue
                if esc not in _STRING_ESCAPES:
                    raise ValueError("escape")
                i += 2
                continue
            if ord(ch) < 0x20:
                raise ValueError("string")
            i += 1
        raise ValueError("string")

    def _decode_string(self) -> str:
        if self._peek() != '"':
            raise ValueError("string")
        self.i += 1
        parts: list[str] = []
        text = self.text
        n = self.n
        while self.i < n:
            ch = text[self.i]
            self.i += 1
            if ch == '"':
                return "".join(parts)
            if ch == "\\":
                if self.i >= n:
                    raise ValueError("escape")
                esc = text[self.i]
                self.i += 1
                mapped = _STRING_ESCAPES.get(esc)
                if mapped is not None:
                    parts.append(mapped)
                    continue
                if esc != "u":
                    raise ValueError("escape")
                parts.append(self._unicode_escape())
                continue
            if ord(ch) < 0x20:
                raise ValueError("string")
            parts.append(ch)
        raise ValueError("string")

    def _unicode_escape(self) -> str:
        code = self._hex4()
        if 0xD800 <= code <= 0xDBFF and self.text.startswith("\\u", self.i):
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
        raw = self.text[self.i : self.i + 4]
        if len(raw) != 4 or any(ch not in "0123456789abcdefABCDEF" for ch in raw):
            raise ValueError("escape")
        self.i += 4
        return int(raw, 16)

    def _scan_number(self) -> str:
        text = self.text
        n = self.n
        i = self.i
        start = i
        if i < n and text[i] == "-":
            i += 1
        if i >= n or not text[i].isdigit():
            raise ValueError("number")
        if text[i] == "0":
            i += 1
        else:
            while i < n and text[i].isdigit():
                i += 1
        if i < n and text[i] == ".":
            i += 1
            frac = i
            while i < n and text[i].isdigit():
                i += 1
            if i == frac:
                raise ValueError("number")
        if i < n and text[i] in "eE":
            i += 1
            if i < n and text[i] in "+-":
                i += 1
            exp = i
            while i < n and text[i].isdigit():
                i += 1
            if i == exp:
                raise ValueError("number")
        if i == start:
            raise ValueError("number")
        self.i = i
        return text[start:i]

    def _consume(self, literal: str) -> None:
        self._skip_ws()
        end = self.i + len(literal)
        if self.text[self.i : end] != literal:
            raise ValueError("literal")
        if end < self.n:
            nxt = self.text[end]
            if nxt.isalnum() or nxt == "_":
                raise ValueError("literal")
        self.i = end

    def _skip_ws(self) -> None:
        text = self.text
        n = self.n
        i = self.i
        while i < n and text[i] in " \t\r\n":
            i += 1
        self.i = i

    def _peek(self) -> str:
        self._skip_ws()
        if self.i >= self.n:
            raise ValueError("truncated")
        return self.text[self.i]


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


def _log_usage_unreadable() -> None:
    logger.warning("firecrawl credit reconcile reason=usage_unreadable")


def _reported_credits(body: bytes, *, max_reported: int) -> int | None:
    """Usage figure, or None when the body has no billable usage field.

    A body that is not one JSON object is logged with a fixed reason and billed
    at the reserved amount by the caller. Scraped content is not parsed.
    """
    try:
        text = body.decode("utf-8")
    except UnicodeError:
        _log_usage_unreadable()
        return None
    try:
        number = _UsageScan(text).credit()
    except (ValueError, RecursionError, TypeError, OverflowError):
        _log_usage_unreadable()
        return None
    if number is None:
        return None
    if number.bit_length() > 40 or number > max_reported:
        return max_reported
    return number


def _bill_success(
    reservation_id: int,
    *,
    reported: int | None,
    max_reported: int,
    db_path: Path,
) -> None:
    """Mark a successful upstream call billed. Never leaves the row ``reserved``."""
    try:
        settled = settle_reservation(
            reservation_id,
            reported=reported,
            max_reported=max_reported,
            db_path=db_path,
        )
    except Exception:
        _log_usage_unreadable()
        settled = False
    if settled:
        return
    try:
        finalize_reservation(reservation_id, db_path=db_path)
    except Exception:
        _log_usage_unreadable()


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
