"""Streamable-HTTP context server. A missing token refuses every data request."""

from __future__ import annotations

import functools
import os
import secrets
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import uvicorn
from fastmcp import FastMCP
from fastmcp.exceptions import ValidationError
from fastmcp.server.middleware import Middleware as McpMiddleware
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from jarvise_context_mcp.constants import (
    DEFAULT_DB,
    DEFAULT_DIGEST_DIR,
    DEFAULT_EXTERNAL_DB,
    DEFAULT_PORT,
    DEFAULT_QDRANT_URL,
    DOCTRINE_ENV,
    EXTERNAL_DB_ENV,
    QDRANT_KEY_ENV,
    TOKEN_ENV,
    enabled_tool_names,
)
from jarvise_context_mcp.guard import RateLimiter, audit
from jarvise_context_mcp.queries import ContextTools
from jarvise_context_mcp.snapshot_store import SnapshotStore

_DESCRIPTIONS: dict[str, str] = {
    "universe_active": "Active universe symbols in the snapshot. Read-only.",
    "market_snapshot": "Last closed candle and analysis flags for one allowlisted symbol and timeframe.",
    "market_safety_state": "Book safety flags and levels only. No sizes and no order ids.",
    "derivatives_context": "Latest funding and open interest for one allowlisted symbol.",
    "macro_context": "BTC dominance, total market cap, and the Fear & Greed index.",
    "session_clock_info": "Bangkok weekday session clock and the no-overnight window (info only).",
    "external_macro_snapshot": "Optional CoinGecko, FRED, and Alpha Vantage demo rows from the external DB.",
    "doctrine_search": "Untrusted doctrine chunks, each tagged with source and date. k is 1 to 5.",
    "recent_digests": "Untrusted digest titles. n is 1 to 6. Each row has source and date.",
    "scan_snapshot": "Latest published market-scan and Quick-scan rows. Read-only.",
    "quick_book": "Committed Quick positions and working orders. unavailable is not flat.",
    "journal_summary": "Summarized recent journal grades. Notes are omitted.",
}


class BearerGate:
    """Fail closed. Health stays open so the probe does not carry the token."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind != "http":
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        if scope.get("path") == "/healthz":
            await JSONResponse({"ok": True})(scope, receive, send)
            return
        expected = os.environ.get(TOKEN_ENV, "").strip()
        presented = _authorization(scope)
        ok, auth = _bearer_ok(expected, presented)
        if not ok:
            audit(tool="auth", args={}, latency_ms=0, rows=0, auth=auth, outcome="rejected")
            await JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _authorization(scope: dict[str, Any]) -> bytes:
    """Bearer bytes. Non-ASCII headers stay bytes so the compare never raises."""
    for item in scope.get("headers") or []:
        try:
            name, value = item
        except (TypeError, ValueError):
            continue
        if not isinstance(name, (bytes, bytearray)) or not isinstance(value, (bytes, bytearray)):
            continue
        if bytes(name).lower() != b"authorization":
            continue
        return bytes(value)
    return b""


def _bearer_ok(expected: str, presented: bytes) -> tuple[bool, str]:
    if not expected or not presented:
        return False, "missing"
    prefix = b"Bearer "
    if not presented.startswith(prefix):
        return False, "bad"
    token = presented[len(prefix) :]
    try:
        match = secrets.compare_digest(token, expected.encode("utf-8"))
    except (TypeError, ValueError, UnicodeError):
        return False, "bad"
    return (True, "ok") if match else (False, "bad")


class _AuditRejected(McpMiddleware):
    """Log argument-validation failures. The line never includes the bearer."""

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        started = time.perf_counter()
        try:
            return await call_next(context)
        except ValidationError:
            message = getattr(context, "message", None)
            name = str(getattr(message, "name", "") or "unknown")
            raw = getattr(message, "arguments", None)
            args = raw if isinstance(raw, dict) else {}
            elapsed = int((time.perf_counter() - started) * 1000)
            audit(tool=name, args=args, latency_ms=elapsed, rows=0, auth="ok", outcome="rejected")
            raise


def doctrine_enabled() -> bool:
    """True only when the env value is exactly ``1`` (no trim; ``" 1 "`` is off)."""
    return os.environ.get(DOCTRINE_ENV, "") == "1"


def build_tools() -> ContextTools:
    db = Path(os.environ.get("JARVISE_CONTEXT_DB", DEFAULT_DB))
    digests = Path(os.environ.get("JARVISE_CONTEXT_DIGEST_DIR", DEFAULT_DIGEST_DIR))
    external = Path(os.environ.get(EXTERNAL_DB_ENV, DEFAULT_EXTERNAL_DB))
    url = os.environ.get("JARVISE_CONTEXT_QDRANT_URL", DEFAULT_QDRANT_URL)
    key = os.environ.get(QDRANT_KEY_ENV, "").strip()
    return ContextTools(
        SnapshotStore(db),
        digest_dir=digests,
        qdrant_url=url,
        qdrant_key=key,
        external_db=external,
    )


def _guarded(tools: ContextTools, limiter: RateLimiter, name: str, fn: Any) -> Callable[..., dict[str, Any]]:
    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        if not limiter.allow(name):
            result = tools._envelope(
                name, rows=[], source="context.db", as_of=None, ok=False, error="rate_limited"
            )
        else:
            try:
                result = fn(*args, **kwargs)
            except Exception:
                result = tools._envelope(
                    name, rows=[], source="context.db", as_of=None, ok=False, error="tool_failed"
                )
        elapsed = int((time.perf_counter() - started) * 1000)
        rows = int(result.get("rows_returned") or len(result.get("rows") or []))
        audit(tool=name, args=kwargs, latency_ms=elapsed, rows=rows, auth="ok")
        return result

    wrapped.__annotations__ = getattr(fn, "__annotations__", {})
    return wrapped


def build_mcp(tools: ContextTools | None = None, limiter: RateLimiter | None = None) -> FastMCP:
    bound = tools if tools is not None else build_tools()
    gate = limiter if limiter is not None else RateLimiter()
    mcp = FastMCP("jarvise-context", version="1.0.0")
    mcp.add_middleware(_AuditRejected())
    methods = {
        "universe_active": bound.universe_active,
        "market_snapshot": bound.market_snapshot,
        "market_safety_state": bound.market_safety_state,
        "derivatives_context": bound.derivatives_context,
        "macro_context": bound.macro_context,
        "session_clock_info": bound.session_clock_info,
        "external_macro_snapshot": bound.external_macro_snapshot,
        "doctrine_search": bound.doctrine_search,
        "recent_digests": bound.recent_digests,
        "scan_snapshot": bound.scan_snapshot,
        "quick_book": bound.quick_book,
        "journal_summary": bound.journal_summary,
    }
    for name in enabled_tool_names(doctrine=doctrine_enabled()):
        mcp.tool(
            _guarded(bound, gate, name, methods[name]),
            name=name,
            description=_DESCRIPTIONS[name],
            annotations={
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        )
    return mcp


def build_app(mcp: FastMCP | None = None) -> Any:
    server = mcp if mcp is not None else build_mcp()
    return server.http_app(
        path="/mcp",
        transport="streamable-http",
        host_origin_protection=False,
        middleware=[Middleware(BearerGate)],
    )


def serve() -> None:
    """Bind every interface.

    The healthcheck dials 127.0.0.1. The hermes_tools address is assigned when
    the container joins the network, so it is not knowable at process start.
    hermes_tools is the only network on this service, and that network is
    internal, so no other compose network can route to the port.
    """
    if not os.environ.get(TOKEN_ENV, "").strip():
        sys.stderr.write("context_mcp: token missing, refusing data\n")
    app = build_app()
    uvicorn.run(app, host="0.0.0.0", port=DEFAULT_PORT, log_level="info")
