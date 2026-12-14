"""N4: the real OpenRouter cost of one reviewer run, from the key's usage delta.

Hermes v0.23.4 reports no dollars and no generation id, and hermes-ingest has
no route to OpenRouter. Jobs does: it reads ``GET /api/v1/key`` (``data.usage``,
all-time USD for the key) at prepare and again at finish, and the difference is
the run's cost. This is valid because reviewer max_concurrency is 1. A key that
also carries other traffic can only overcount, which is the safe direction.

The delta is trusted only when both reads worked and the key's usage moved
for a run that reported tokens. With tokens, any other outcome is untrusted
and settle_cost books the full reservation. Nothing here refunds.
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

KEY_ENV = "JARVISE_REVIEWER_OPENROUTER_KEY"
KEY_URL = "https://openrouter.ai/api/v1/key"
STATUS_FIELD = "openrouter_key_status"
DELTA_FIELD = "openrouter_key_delta_usd"
AFTER_FIELD = "openrouter_key_usage_after_usd"
STATUS_OK = "ok"
# One request, and the whole wait for OpenRouter's usage to update. The n8n
# finish node allows 30 s and Telegram can use 15 s of it.
REQUEST_TIMEOUT_S = 3.0
POLL_DEADLINE_S = 6.0
POLL_INTERVAL_S = 1.0

# Takes a request timeout in seconds. Returns the key's all-time usage in USD, or None.
UsageReader = Callable[[float], float | None]
OpenUrl = Callable[[urllib.request.Request, float], Any]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The Bearer key is never forwarded to another URL."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> urllib.request.Request | None:
        return None


def _default_open(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def reviewer_key() -> str:
    return os.environ.get(KEY_ENV, "").strip()


def read_key_usage(key: str, timeout: float, open_url: OpenUrl | None = None) -> float | None:
    """``data.usage`` from the key endpoint. None on any failure or odd shape."""
    if key == "":
        return None
    request = urllib.request.Request(
        KEY_URL,
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        method="GET",
    )
    opener = open_url or _default_open
    try:
        with opener(request, timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    return _usage_number(data.get("usage") if isinstance(data, dict) else None)


def _usage_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def default_reader() -> UsageReader | None:
    """A reader for the env key, or None when the key is missing."""
    key = reviewer_key()
    if key == "":
        return None
    return lambda timeout: read_key_usage(key, timeout)


def safe_read(read: UsageReader | None, timeout: float = REQUEST_TIMEOUT_S) -> float | None:
    if read is None:
        return None
    try:
        return _usage_number(read(timeout))
    except Exception:
        return None


def run_tokens(usage: Mapping[str, Any]) -> int:
    """The larger of total_tokens and input plus output. Bad values count as 0."""

    def count(name: str) -> int:
        value = usage.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    return max(count("total_tokens"), count("input_tokens") + count("output_tokens"))


def _micro_up(value: float) -> float:
    """Round up to a millionth of a dollar. A real cost is never rounded to less."""
    return math.ceil(round(value * 1_000_000, 4)) / 1_000_000


def observe_run(
    before: float | None,
    read: UsageReader | None,
    tokens: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    deadline_s: float = POLL_DEADLINE_S,
    interval_s: float = POLL_INTERVAL_S,
) -> dict[str, Any]:
    """Fields for the finish body's ``usage``: status, and the delta when trusted.

    With tokens, poll the after-read until the key's usage changes or the
    deadline passes, because OpenRouter's usage can trail the run. A run with
    no tokens is not read: an empty dict leaves settle_cost on its other
    sources, and on the full reservation when it has none.
    """
    if read is None:
        return {STATUS_FIELD: "no_key"}
    if before is None:
        return {STATUS_FIELD: "no_before"}
    if tokens <= 0:
        return {}
    deadline = monotonic() + deadline_s
    while True:
        remaining = deadline - monotonic()
        after = safe_read(read, max(0.5, min(REQUEST_TIMEOUT_S, remaining)))
        if after is None:
            return {STATUS_FIELD: "read_failed"}
        if after != before or monotonic() + interval_s >= deadline:
            break
        sleep(interval_s)
    seen = {AFTER_FIELD: after}
    if after < before:
        return {STATUS_FIELD: "negative", **seen}
    if after == before:
        return {STATUS_FIELD: "no_movement", **seen}
    return {STATUS_FIELD: STATUS_OK, DELTA_FIELD: _micro_up(after - before), **seen}
