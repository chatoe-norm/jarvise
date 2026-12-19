"""Result caps, per-tool rate limit, and a stdout audit line.

The audit line never includes a bearer token or an Authorization header.
Every outcome logs known argument names plus type and a length bucket,
never the argument value.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import defaultdict, deque
from typing import Any

from jarvise_context_mcp.constants import MAX_CHARS, MAX_ROWS, PAGE_ROWS, RATE_LIMIT, RATE_WINDOW_S

# Names the context tools accept. The audit line logs only these.
_KNOWN_ARG_NAMES = frozenset({"cursor", "symbol", "tf", "query", "k", "n"})
# Inclusive upper bounds of the length buckets logged instead of a value.
_ARG_LENGTH_BUCKETS = (16, 64, 256)


def compact(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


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
            "args": rejected_args(args),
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


def _cap_rows(rows: list[Any]) -> tuple[list[Any], bool]:
    if len(rows) > MAX_ROWS:
        return rows[:MAX_ROWS], True
    return rows, False


def fit_budget(payload: dict[str, Any]) -> dict[str, Any]:
    """Shorten text, then drop trailing rows, until the whole compact JSON fits."""
    rows = payload.get("rows")
    if not isinstance(rows, list):
        payload["rows"] = []
    payload["rows"], trimmed = _cap_rows(payload["rows"])
    if trimmed:
        payload["truncated"] = True
    for key in ("quick_hits", "orders"):
        extra = payload.get(key)
        if isinstance(extra, list):
            payload[key], extra_trimmed = _cap_rows(extra)
            if extra_trimmed:
                payload["truncated"] = True
    payload.setdefault("truncated", False)
    payload["rows_returned"] = len(payload["rows"])
    while len(compact(payload)) > MAX_CHARS:
        dropped = False
        for key in ("quick_hits", "orders"):
            extra = payload.get(key)
            if isinstance(extra, list) and extra:
                if not _shrink_text(extra[-1]):
                    extra.pop()
                payload["truncated"] = True
                dropped = True
                break
        if dropped:
            payload["rows_returned"] = len(payload["rows"])
            continue
        if payload["rows"]:
            if not _shrink_text(payload["rows"][-1]):
                payload["rows"].pop()
            payload["truncated"] = True
            payload["rows_returned"] = len(payload["rows"])
            continue
        break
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
