"""POST /review: one Hermes run on the reviewer profile. No ledger and no Telegram."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from jarvise_intel.gateway import GatewayConfig, GatewayError, RunResult, run_research
from jarvise_intel.review_admission import release_review, try_acquire_review
from jarvise_intel.review_settings import ReviewSettings

_INSTRUCTIONS = "Read the bundle. Answer with one JSON object and no other text."


def cannot_assess(error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "verdict": "cannot_assess",
        "raw": None,
        "run_id": None,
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
) -> tuple[int, dict[str, Any]]:
    """Run the requested model, or return cannot_assess without calling Hermes.

    ``fallback`` true selects ``REVIEWER_FALLBACK_MODEL``. Any other request uses
    ``REVIEWER_MODEL``. The client cannot name a third model. Runtime identity
    is checked by ``gateway.finalize_completed`` against the model this call
    requested.
    """
    base = settings.runs_base()
    if base is None or not settings.key_usable():
        return 200, cannot_assess("profile_or_key")
    fallback = body.get("fallback") is True
    requested = settings.requested_model(fallback)
    bundle = body.get("bundle") if isinstance(body.get("bundle"), dict) else body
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
    try:
        try:
            kwargs: dict[str, Any] = {
                "instructions": _INSTRUCTIONS,
                "input_text": payload,
                "idempotency_key": _idempotency(requested, payload),
                "open_url": open_url,
                "deadline_s": float(settings.timeout_s),
            }
            if sleep is not None:
                kwargs["sleep"] = sleep
            if monotonic is not None:
                kwargs["monotonic"] = monotonic
            result = run_research(gateway, **kwargs)
        except GatewayError as exc:
            return 200, cannot_assess(exc.category)
        return 200, _success(result)
    finally:
        release_review(handle)


def _success(result: RunResult) -> dict[str, Any]:
    usage = result.usage if isinstance(result.usage, dict) else {}
    return {
        "ok": True,
        "raw": result.output,
        "run_id": result.run_id,
        "model": str(result.runtime.get("model") or ""),
        "usage": usage,
    }


def _idempotency(model: str, payload: str) -> str:
    digest = hashlib.sha256(f"{model}\n{payload}".encode()).hexdigest()
    return digest[:32]
