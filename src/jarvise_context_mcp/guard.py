"""Result caps, per-tool rate limit, and a stdout audit line.

The audit line never includes a bearer token or an Authorization header.
A rejected call logs known argument names plus type and a length bucket,
never the argument value.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import defaultdict, deque
from typing import Any

from jarvise_context_mcp.constants import MAX_CHARS, MAX_ROWS, PAGE_ROWS, RATE_LIMIT, RATE_WINDOW_S

_SECRET_MARKERS = ("authorization", "token", "api_key", "bearer", "secret")
# Names the context tools accept. A rejected call logs only these.
_KNOWN_ARG_NAMES = frozenset({"cursor", "symbol", "tf", "query", "k", "n"})
# Inclusive upper bounds of the length buckets logged instead of a value.
_ARG_LENGTH_BUCKETS = (16, 64, 256)


def compact(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def safe_args(args: dict[str, Any]) -> dict[str, Any]:
    secrets = [
        os.environ.get(name, "").strip() for name in ("JARVISE_CONTEXT_MCP_TOKEN", "QDRANT_READ_ONLY_API_KEY")
    ]
    secrets = [item for item in secrets if item]
    cleaned: dict[str, Any] = {}
    for key, value in args.items():
        lowered = key.lower()
        if any(marker in lowered for marker in _SECRET_MARKERS):
            continue
        if isinstance(value, str):
            if any(secret in value for secret in secrets):
                continue
            cleaned[key] = value[:80]
        elif isinstance(value, (int, float, bool)) or value is None:
            cleaned[key] = value
        else:
            cleaned[key] = str(value)[:80]
    return cleaned


def _length_bucket(size: int) -> str:
    previous = 0
    for edge in _ARG_LENGTH_BUCKETS:
        if size <= edge:
            return f"{previous}-{edge}"
        previous = edge + 1
    last = _ARG_LENGTH_BUCKETS[-1]
    return f"{last + 1}+"


def _arg_meta(value: Any) -> dict[str, str]:
    meta = {"type": type(value).__name__}
    if isinstance(value, (str, bytes, list, dict, tuple)):
        meta["len"] = _length_bucket(len(value))
    return meta


def rejected_args(args: dict[str, Any]) -> dict[str, Any]:
    """Known names and scalar metadata. Values, including nested ones, stay out."""
    cleaned: dict[str, Any] = {}
    for key, value in args.items():
        if key not in _KNOWN_ARG_NAMES:
            continue
        cleaned[key] = _arg_meta(value)
    return cleaned


def audit(
    *,
    tool: str,
    args: dict[str, Any],
    latency_ms: int,
    rows: int,
    auth: str,
    outcome: str = "ok",
) -> None:
    line = compact(
        {
            "event": "context_mcp_audit",
            "tool": tool,
            "args": rejected_args(args) if outcome == "rejected" else safe_args(args),
            "latency_ms": latency_ms,
            "rows": rows,
            "auth": auth,
            "outcome": outcome,
        }
    )
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


class RateLimiter:
    def __init__(self, limit: int = RATE_LIMIT, window_s: float = RATE_WINDOW_S) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, tool: str, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits[tool]
            cutoff = moment - self.window_s
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(moment)
            return True


def _shrink_text(row: dict[str, Any]) -> bool:
    changed = False
    for key in ("text", "title", "url"):
        value = row.get(key)
        if isinstance(value, str) and len(value) > 80:
            row[key] = value[:80]
            changed = True
    return changed


def fit_budget(payload: dict[str, Any]) -> dict[str, Any]:
    """Shorten text, then drop trailing rows, until the compact JSON fits."""
    rows = payload.get("rows")
    if not isinstance(rows, list):
        payload["rows"] = []
    if len(payload["rows"]) > MAX_ROWS:
        payload["rows"] = payload["rows"][:MAX_ROWS]
        payload["truncated"] = True
    while len(compact(payload)) > MAX_CHARS and payload["rows"]:
        if not _shrink_text(payload["rows"][-1]):
            payload["rows"].pop()
        payload["truncated"] = True
    payload["rows_returned"] = len(payload["rows"])
    return payload


def page(rows: list[dict[str, Any]], cursor: str) -> tuple[list[dict[str, Any]], str | None]:
    """Return one page and the next cursor. The cursor is a decimal offset."""
    offset = 0
    if cursor:
        if not cursor.isdigit():
            raise ValueError("bad_cursor")
        offset = int(cursor)
    window = rows[offset : offset + PAGE_ROWS]
    nxt = offset + PAGE_ROWS
    next_cursor = str(nxt) if nxt < len(rows) else None
    return window, next_cursor
