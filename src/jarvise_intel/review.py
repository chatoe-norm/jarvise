"""POST /review: one Hermes run on the reviewer profile. No ledger and no Telegram."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from jarvise_intel.gateway import GatewayConfig, GatewayError, RunResult, run_research
from jarvise_intel.review_admission import release_review, try_acquire_review
from jarvise_intel.review_settings import ReviewSettings
from jarvise_intel.ticket import verify_ticket

_INSTRUCTIONS = "Read the bundle. Answer with one JSON object and no other text."
_SESSION_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SESSION_TIMEOUT_S = 5.0
# Hermes v0.23.4 GET /api/sessions/{id}. actual_cost_usd is null in this build.
_SESSION_COST_KEYS = ("actual_cost_usd", "estimated_cost_usd")


def cannot_assess(error: str, run_id: str | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "verdict": "cannot_assess",
        "raw": None,
        "run_id": run_id,
        "model": None,
        "usage": {},
        "error": error,
    }


def handle_review(
    settings: ReviewSettings,
    body: dict[str, Any],
    *,
    open_url: Any = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    now_ms: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Verify the jobs ticket, then run that model. Fail closed before Hermes.

    The caller's ``fallback`` bit is ignored. The model and the attempt come
    from the ticket, and the model must be exactly ``REVIEWER_MODEL`` or
    ``REVIEWER_FALLBACK_MODEL`` on this process.
    """
    clock = int(time.time() * 1000) if now_ms is None else now_ms
    if not settings.enabled:
        return 200, cannot_assess("disabled")
    if not settings.ticket_key_usable():
        return 200, cannot_assess("ticket_key")
    ticket = verify_ticket(body.get("ticket"), settings.ticket_key, now_ms=clock)
    if ticket is None:
        return 200, cannot_assess("ticket")
    base = settings.runs_base()
    if base is None or not settings.key_usable():
        return 200, cannot_assess("profile_or_key")
    if settings.tokens_reused():
        return 200, cannot_assess("token_reuse")
    requested = settings.allowed_model(str(ticket["model"]))
    if requested is None:
        return 200, cannot_assess("model")
    if ticket["attempt"] == "fallback" and requested != settings.fallback_model:
        return 200, cannot_assess("model")
    if ticket["attempt"] == "primary" and requested != settings.model:
        return 200, cannot_assess("model")
    raw_bundle = body.get("bundle")
    if isinstance(raw_bundle, dict):
        bundle: dict[str, Any] = raw_bundle
    else:
        bundle = {key: value for key, value in body.items() if key != "ticket"}
    payload = json.dumps(bundle, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    handle = try_acquire_review(settings.max_concurrency)
    if handle is None:
        return 429, cannot_assess("busy")
    gateway = GatewayConfig(
        base_url=base,
        api_key=settings.api_key,
        provider=settings.provider,
        model=requested,
        deadline_s=float(settings.timeout_s),
    )
    accepted: list[str] = []

    def remember(run_id: str) -> None:
        accepted.append(run_id)

    try:
        try:
            kwargs: dict[str, Any] = {
                "instructions": _INSTRUCTIONS,
                "input_text": payload,
                "idempotency_key": _idempotency(str(ticket["claim_id"]), str(ticket["attempt"])),
                "open_url": open_url,
                "deadline_s": float(settings.timeout_s),
                "on_created": remember,
            }
            if sleep is not None:
                kwargs["sleep"] = sleep
            if monotonic is not None:
                kwargs["monotonic"] = monotonic
            result = run_research(gateway, **kwargs)
        except GatewayError as exc:
            return 200, cannot_assess(exc.category, _accepted(accepted))
        except (TimeoutError, OSError):
            return 200, cannot_assess("transport", _accepted(accepted))
        return 200, _success(result, _session_costs(gateway, result.raw, open_url))
    finally:
        release_review(handle)


def _accepted(accepted: list[str]) -> str | None:
    if not accepted:
        return None
    return accepted[-1]


def _default_open(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(request, timeout=timeout)


def _cost_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _session_costs(gateway: GatewayConfig, raw: Any, open_url: Any) -> dict[str, float]:
    """N4: Hermes session dollar fields for the finished run. Empty on any failure.

    /v1/runs usage has tokens and no dollars. The session row has
    ``estimated_cost_usd``. A failed read leaves jobs with the token estimate,
    or with the full reservation when there are no tokens either.
    """
    session_id = raw.get("session_id") if isinstance(raw, dict) else None
    if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
        return {}
    request = urllib.request.Request(
        f"{gateway.base_url.rstrip('/')}/api/sessions/{session_id}",
        headers={"Authorization": f"Bearer {gateway.api_key}", "Accept": "application/json"},
        method="GET",
    )
    opener = open_url or _default_open
    try:
        with opener(request, _SESSION_TIMEOUT_S) as resp:
            if getattr(resp, "status", 200) != 200:
                return {}
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    session = payload.get("session") if isinstance(payload, dict) else None
    if not isinstance(session, dict):
        return {}
    costs: dict[str, float] = {}
    for key in _SESSION_COST_KEYS:
        number = _cost_number(session.get(key))
        if number is not None:
            costs[key] = number
    return costs


def _success(result: RunResult, costs: dict[str, float] | None = None) -> dict[str, Any]:
    usage = dict(result.usage) if isinstance(result.usage, dict) else {}
    for key, number in (costs or {}).items():
        held = _cost_number(usage.get(key))
        usage[key] = number if held is None else max(held, number)
    return {
        "ok": True,
        "raw": result.output,
        "run_id": result.run_id,
        "model": str(result.runtime.get("model") or ""),
        "usage": usage,
    }


def _idempotency(claim_id: str, attempt: str) -> str:
    digest = hashlib.sha256(f"{claim_id}:{attempt}".encode()).hexdigest()
    return digest[:32]
