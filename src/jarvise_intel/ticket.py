"""HMAC ticket for one reviewer attempt. Jobs signs. hermes-ingest verifies.

The payload binds signal_id, claim_id, attempt, model, and exp_ms. The
shared secret is ``JARVISE_HERMES_REVIEW_TICKET_KEY``. This module does not
read the environment and does not log the key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

_ATTEMPTS = frozenset({"primary", "fallback"})


def issue_ticket(
    *,
    key: str,
    signal_id: str,
    claim_id: str,
    attempt: str,
    model: str,
    now_ms: int,
    ttl_s: int,
) -> str:
    """Return ``body.sig``. A bad attempt or clock is a programmer error."""
    if attempt not in _ATTEMPTS:
        raise ValueError("attempt")
    if not key or ttl_s < 1 or now_ms < 0:
        raise ValueError("ticket")
    payload = {
        "attempt": attempt,
        "claim_id": claim_id,
        "exp_ms": now_ms + ttl_s * 1000,
        "model": model,
        "signal_id": signal_id,
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return _encode(body) + "." + signature


def verify_ticket(token: object, key: str, *, now_ms: int) -> dict[str, Any] | None:
    """Return the payload, or None when the key, signature, shape, or clock fails."""
    if not isinstance(token, str) or not isinstance(key, str) or key == "":
        return None
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
        return None
    encoded, dot, signature = token.partition(".")
    if dot != "." or encoded == "" or signature == "":
        return None
    try:
        body = _decode(encoded)
    except (ValueError, UnicodeError):
        return None
    expected = hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    attempt = payload.get("attempt")
    model = payload.get("model")
    signal_id = payload.get("signal_id")
    claim_id = payload.get("claim_id")
    exp_ms = payload.get("exp_ms")
    if attempt not in _ATTEMPTS:
        return None
    if not isinstance(model, str) or model == "":
        return None
    if not isinstance(signal_id, str) or signal_id == "":
        return None
    if not isinstance(claim_id, str) or claim_id == "":
        return None
    if isinstance(exp_ms, bool) or not isinstance(exp_ms, int):
        return None
    if now_ms > exp_ms:
        return None
    return {
        "attempt": attempt,
        "claim_id": claim_id,
        "exp_ms": exp_ms,
        "model": model,
        "signal_id": signal_id,
    }


def _encode(body: bytes) -> str:
    return base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def _decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)
