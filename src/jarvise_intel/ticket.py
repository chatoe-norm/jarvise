"""HMAC ticket for one reviewer attempt. Jobs signs. hermes-ingest verifies.

The payload binds signal_id, claim_id, attempt, attempt_id, bundle_sha256,
model, exp_ms and iat_ms (N2), and the per-run max_tokens (N3). hermes-ingest also spends each attempt_id once. The
shared secret is ``JARVISE_HERMES_REVIEW_TICKET_KEY``. This module does not
read the environment and does not log the key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from typing import Any

_ATTEMPTS = frozenset({"primary", "fallback"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


# Largest integer a JSON double holds exactly. n8n parses JSON as JavaScript.
_SAFE_INT = 2**53


def _canonical(value: Any) -> Any:
    """Every number becomes a float, so n8n's JSON round trip hashes the same.

    JavaScript prints 1.0 as 1. Both ends are Python, and a double survives
    JSON.parse and JSON.stringify unchanged, so float() on both ends agrees.
    JavaScript prints -0 as 0, so negative zero becomes zero. An integer past
    2**53 cannot cross n8n intact and would collide with its neighbours as a
    float, so it is refused.
    """
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        if abs(value) > _SAFE_INT:
            raise ValueError("bundle")
        return float(value) + 0.0
    if isinstance(value, float):
        return value + 0.0
    if isinstance(value, Mapping):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    raise TypeError("bundle")


def bundle_digest(bundle: Mapping[str, Any]) -> str:
    """sha256 hex of the canonical bundle JSON."""
    text = json.dumps(
        _canonical(bundle),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def attempt_id_for(claim_id: str, attempt: str) -> str:
    """One id per claim and attempt. claim_id is a fresh uuid4 per claim."""
    return hashlib.sha256(f"{claim_id}:{attempt}".encode()).hexdigest()


def issue_ticket(
    *,
    key: str,
    signal_id: str,
    claim_id: str,
    attempt: str,
    model: str,
    now_ms: int,
    ttl_s: int,
    bundle_sha256: str,
    max_tokens: int,
) -> str:
    """Return ``body.sig``. A bad attempt, clock, or digest is a programmer error."""
    if attempt not in _ATTEMPTS:
        raise ValueError("attempt")
    if not key or ttl_s < 1 or now_ms < 0:
        raise ValueError("ticket")
    if not _HEX64.fullmatch(bundle_sha256):
        raise ValueError("bundle_sha256")
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise ValueError("max_tokens")
    payload = {
        "attempt": attempt,
        "attempt_id": attempt_id_for(claim_id, attempt),
        "bundle_sha256": bundle_sha256,
        "claim_id": claim_id,
        "exp_ms": now_ms + ttl_s * 1000,
        "iat_ms": now_ms,
        "max_tokens": max_tokens,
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
    attempt_id = payload.get("attempt_id")
    digest = payload.get("bundle_sha256")
    max_tokens = payload.get("max_tokens")
    issued = payload.get("iat_ms")
    if attempt not in _ATTEMPTS:
        return None
    if not isinstance(model, str) or model == "":
        return None
    if not isinstance(signal_id, str) or signal_id == "":
        return None
    if not isinstance(claim_id, str) or claim_id == "":
        return None
    if not isinstance(attempt_id, str) or attempt_id != attempt_id_for(claim_id, attempt):
        return None
    if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
        return None
    if isinstance(exp_ms, bool) or not isinstance(exp_ms, int):
        return None
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        return None
    if isinstance(issued, bool) or not isinstance(issued, int) or issued < 0 or issued > exp_ms:
        return None
    # LOW 10: jobs expires the claim at claimed_at + ttl (now - claimed >= ttl),
    # so the ticket dies at the same millisecond.
    if now_ms >= exp_ms:
        return None
    return {
        "attempt": attempt,
        "attempt_id": attempt_id,
        "bundle_sha256": digest,
        "claim_id": claim_id,
        "exp_ms": exp_ms,
        "iat_ms": issued,
        "max_tokens": max_tokens,
        "model": model,
        "signal_id": signal_id,
    }


def _encode(body: bytes) -> str:
    return base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def _decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)
