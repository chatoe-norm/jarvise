"""Model verdict schema and the cross-check against the stored bundle."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

from jarvise_review.bundle import number_keys
from jarvise_review.message import format_owner_message

_VERDICTS = frozenset({"pass", "reject", "cannot_assess"})
# N1/N3: errors after which a fallback may run. Each means Hermes reported
# the primary run finished (failed, cut short, or the wrong model answered),
# so nothing of it is still running. Config, ticket, store, busy, transport,
# cost_cap and unknown_run errors are terminal for the card: either no run
# started, the next run would fail the same way, or the primary may still
# be running and billing.
RETRYABLE_ERRORS = frozenset({"incomplete_run", "provider_mismatch", "model_mismatch", "output_too_large"})


def _number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def parse_model_verdict(raw: object) -> dict[str, Any] | None:
    """Return a schema-valid verdict, or None. One markdown fence is stripped."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text == "":
        return None
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    verdict = payload.get("verdict")
    reasons = payload.get("reasons")
    numbers = payload.get("numbers")
    if not isinstance(verdict, str) or verdict not in _VERDICTS:
        return None
    if not isinstance(reasons, list) or any(not isinstance(item, str) for item in reasons):
        return None
    if not isinstance(numbers, dict):
        return None
    for key in number_keys():
        if key not in numbers:
            return None
    for key in ("adx", "adx_delta3", "di_gap", "range_pos", "r"):
        if not _number(numbers[key]):
            return None
    btc = numbers["btc"]
    if btc is not None and not _number(btc):
        return None
    return {"verdict": verdict, "reasons": list(reasons), "numbers": dict(numbers)}


def cross_check(bundle: Mapping[str, Any], model_verdict: str) -> bool:
    """True when the model verdict matches the bundle's rule verdict."""
    return model_verdict == bundle.get("verdict")


def decide_output(
    bundle: Mapping[str, Any],
    *,
    raw: object,
    model: object,
    fallback: bool,
    error: object,
    primary_model: str,
    fallback_model: str,
    retry_count: int,
    terminal: bool = False,
) -> dict[str, Any]:
    """Choose retry, refuse, or a terminal verdict. Does not send or write.

    The primary is retried on the fallback model only when hermes-ingest
    reported the run ``terminal`` and the error is retryable, or there was no
    error and the output did not parse.
    """
    transport = isinstance(error, str) and error != ""
    parsed = None if transport else parse_model_verdict(raw)
    model_text = model if isinstance(model, str) else ""
    expected = fallback_model if fallback else primary_model
    model_ok = model_text == expected
    if fallback and retry_count < 1:
        return {"action": "refuse", "reason": "fallback_not_armed"}
    if not fallback and retry_count >= 1:
        return {"action": "refuse", "reason": "no_third_try"}
    # A finished primary with a retryable error or unreadable output retries
    # once. A readable output from any other model is cannot_assess and is
    # not retried.
    if transport or parsed is None:
        retry_ok = terminal and (not transport or error in RETRYABLE_ERRORS)
        if not fallback and retry_ok:
            return {"action": "retry", "retry_with": fallback_model}
        text = None
        if not transport:
            text = format_owner_message(bundle, "cannot_assess", fallback_used=fallback, cross_check=False)
        return {
            "action": "terminal",
            "verdict": "cannot_assess",
            "cross_check": False,
            "fallback_used": fallback,
            "send": text is not None,
            "text": text,
            "settle": not transport,
            "model": model_text or None,
        }
    if not model_ok:
        text = format_owner_message(bundle, "cannot_assess", fallback_used=fallback, cross_check=False)
        return {
            "action": "terminal",
            "verdict": "cannot_assess",
            "cross_check": False,
            "fallback_used": fallback,
            "send": True,
            "text": text,
            "settle": True,
            "model": model_text or None,
        }
    assert parsed is not None
    agreed = cross_check(bundle, str(parsed["verdict"]))
    final = str(parsed["verdict"]) if agreed else "cannot_assess"
    text = format_owner_message(bundle, final, fallback_used=fallback, cross_check=not agreed)
    return {
        "action": "terminal",
        "verdict": final,
        "cross_check": not agreed,
        "fallback_used": fallback,
        "send": True,
        "text": text,
        "settle": True,
        "model": model_text,
    }
