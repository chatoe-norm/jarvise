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
import os
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import httpx

from jarvise.hermes.firecrawl_policy import (
    finalize_reservation,
    hermes_key_pool,
    keys_not_cooling,
    load_credit_settings,
    mark_key_cooling,
    reserve_usage,
    usage_db_path,
    void_reservation,
)

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8096
DEFAULT_TIMEOUT_S = 60
DEFAULT_MAX_REQUEST_BYTES = 1_000_000
DEFAULT_MAX_RESPONSE_BYTES = 2_000_000
DEFAULT_COOLDOWN_S = 3600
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
_RUN_HEADER = "x-jarvise-run-key"

_ALLOW = {
    ("POST", "/v2/search"): "search",
    ("POST", "/v2/scrape"): "scrape",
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
    timeout_s, timeout_error = _positive_int(_ENV_TIMEOUT, DEFAULT_TIMEOUT_S)
    if timeout_error is not None:
        return _limits_error(timeout_error, _ENV_TIMEOUT)
    max_request, request_error = _positive_int(_ENV_MAX_REQUEST, DEFAULT_MAX_REQUEST_BYTES)
    if request_error is not None:
        return _limits_error(request_error, _ENV_MAX_REQUEST)
    max_response, response_error = _positive_int(_ENV_MAX_RESPONSE, DEFAULT_MAX_RESPONSE_BYTES)
    if response_error is not None:
        return _limits_error(response_error, _ENV_MAX_RESPONSE)
    cooldown_s, cooldown_error = _cooldown_s()
    if cooldown_error is not None:
        return _limits_error(cooldown_error, _ENV_COOLDOWN)
    upstream, upstream_error = _upstream_url()
    if upstream_error is not None:
        return _limits_error(upstream_error, _ENV_UPSTREAM)
    return ProxyLimits(
        timeout_s=timeout_s,
        max_request_bytes=max_request,
        max_response_bytes=max_response,
        cooldown_s=cooldown_s,
        upstream_url=upstream,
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


def _quota_failure(status: int, body: bytes) -> bool:
    if status in _QUOTA_STATUS:
        return True
    if status < 400:
        return False
    snippet = body[:500].decode("utf-8", errors="replace").lower()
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
    kind = _ALLOW.get((method, parsed.path))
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
    run_key, run_error = _run_key_from_headers(headers)
    if run_error is not None:
        return _json_body(400, {"ok": False, "error": run_error})
    stamp = now_ms if now_ms is not None else int(time.time() * 1000)
    pool = hermes_key_pool()
    if not pool:
        return _json_body(503, {"ok": False, "error": "no_upstream_key"})
    path = usage_db_path()
    available = keys_not_cooling(pool, db_path=path, now_ms=stamp)
    if not available:
        return _json_body(429, {"ok": False, "error": "keys_exhausted"})
    credits = settings.credits_search if kind == "search" else settings.credits_scrape
    reserved = reserve_usage(run_key, credits=credits, db_path=path, now_ms=stamp)
    if not reserved.get("ok"):
        reason = str(reserved.get("reason") or "credit_cap")
        if reason == "run_cap":
            status = 429
        elif reason in {"non_numeric", "negative"}:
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
                    finalize_reservation(reservation_id, db_path=path)
                else:
                    void_reservation(reservation_id, db_path=path)
                return _json_body(502, {"ok": False, "error": "response_too_large"})
            if outcome.kind in {"timeout", "network"}:
                void_reservation(reservation_id, db_path=path)
                error = "upstream_timeout" if outcome.kind == "timeout" else "upstream_unreachable"
                return _json_body(502 if outcome.kind == "network" else 504, {"ok": False, "error": error})
            if _quota_failure(outcome.status, outcome.body):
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
                finalize_reservation(reservation_id, db_path=path)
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


class FirecrawlProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _dispatch(self) -> None:
        limits = load_proxy_limits()
        max_bytes = limits.max_request_bytes if limits.error is None else DEFAULT_MAX_REQUEST_BYTES
        length_raw = self.headers.get("Content-Length")
        body = b""
        if length_raw is not None:
            try:
                length = int(length_raw)
            except ValueError:
                self._send(*_json_body(400, {"ok": False, "error": "bad_request"}))
                return
            if length < 0:
                self._send(*_json_body(400, {"ok": False, "error": "bad_request"}))
                return
            if length > max_bytes:
                self._send(*_json_body(413, {"ok": False, "error": "request_too_large"}))
                return
            body = self.rfile.read(length)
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
    if not (os.environ.get(_ENV_TOKEN) or "").strip():
        logger.warning("firecrawl proxy token unset reason=no_proxy_token")
    if not hermes_key_pool():
        logger.warning("firecrawl proxy pool empty reason=no_upstream_key")
    server = ThreadingHTTPServer((host, port), FirecrawlProxyHandler)
    logger.info("firecrawl proxy listening port=%s", port)
    server.serve_forever()


if __name__ == "__main__":
    main()
